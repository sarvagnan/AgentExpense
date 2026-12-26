"""Owner actions. The browser chooses an operation, never a file or executable."""

from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import subprocess
import base64
import threading
from datetime import date
from hashlib import sha256
import json
import re
import secrets

from fastapi import HTTPException, Response

from bookkeeping_policy import entry_rules
from currency_settings import update_settings
from format3_store import ACCOUNTS, FUEL, PRICE_OPTIONS, PRICES, SETTINGS
from ledger_manifest import manifest_schema, validate_manifest
from setup_ledger import (
    account_changes,
    correct_opening,
    opening_changes,
    opening_entries,
    opening_text,
)
from statement_readers import Registry
from settings import APPLICATION
from store import commodity_symbol, read_json, write_text, load
from ledger_lock import ledger_lock
from ledger_manifest import old_ledger_path, module_settings, price_source
from settings import profile_ids, profile_selection, profile_allowed
from prices.fetch_fund_navs import parse_directives, publish_download

MANIFEST = "ledger.json"
GENERIC = {"generic-csv", "generic-sheet"}
COLUMNS = {
    "date",
    "description",
    "debit",
    "credit",
    "amount",
    "balance",
    "reference",
    "identifier",
    "direction",
    "foreign_amount",
    "foreign_currency",
    "currency",
}


def fingerprint(value):
    return sha256(
        json.dumps(value, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()


def safe(root, name):
    path = root / name
    if path.resolve() != root.resolve() / name:
        raise ValueError("Settings cannot use linked files.")
    return path


def documents(root):
    docs = {}
    for name in (MANIFEST, ACCOUNTS, SETTINGS, FUEL, PRICE_OPTIONS):
        p = safe(root, name)
        if p.exists():
            docs[name] = read_json(p)
    return docs


def line(value, limit=140):
    if (
        not isinstance(value, str)
        or len(value) > limit
        or any(not c.isprintable() for c in value)
    ):
        raise ValueError("Use a short, single line of text.")
    return value.strip()


def aliases(text):
    return list(dict.fromkeys(line(s).lower() for s in text.split(",") if s.strip()))


def account_view(meta):
    result = deepcopy(meta)
    if statement := result.get("statement"):
        ident = statement.get("identifier") or ""
        options = statement.pop("options") or {}
        statement["identifier"] = (
            "••••" + (ident[-3:] if len(ident) > 4 else "") if ident else ""
        )
        if statement["reader"] in GENERIC:
            statement["columns"] = {
                k: v for k, v in options.get("columns", {}).items() if k in COLUMNS
            }
            statement["date_format"] = options.get("date_format", "%Y-%m-%d")
            statement["header_row"] = options.get("header_row", 1)
    return result


def overview(settings, root):
    docs = documents(root)
    ledger = docs[MANIFEST]
    modules = module_settings(ledger)
    instructions = safe(settings.ledger, "AGENTS.md")
    rules = entry_rules(instructions.read_text()) if instructions.exists() else None
    accounts = docs[ACCOUNTS]
    return dict(
        version=fingerprint(docs),
        instructions=rules,
        rulesFile=instructions.read_bytes().decode() if instructions.exists() else None,
        openings=openings(root, accounts["accounts"]),
        accounts={k: account_view(v) for k, v in accounts["accounts"].items()},
        commodities=[commodity_symbol(c) for c in accounts["commodities"]],
        readers=Registry(settings.ledger).describe(),
        currency=ledger["defaultCurrency"],
        start=ledger.get("startDate"),
        locale=ledger.get("locale", ""),
        excluded=docs.get(SETTINGS, {}).get("never-automatic", []),
        investments=modules.get("investments", False),
        funds=docs.get(PRICE_OPTIONS, {}),
        extensions={k: v["ask"] for k, v in ledger.get("extensions", {}).items()},
        readings=docs.get(FUEL, {}).get("entries"),
        **service_view(settings, root, ledger),
    )


def openings(root, accounts):
    """The opening balance of each account that has one, as its owner writes it."""
    return {
        account: opening_text(entry, account, accounts[account])
        for account, entry in opening_entries(load(root), accounts).items()
    }


def configure_reader(settings, meta, b):
    selected = line(b["reader"])
    old = meta.get("statement") or {}
    if not selected:
        meta["statement"] = None
        return
    if meta.get("kind") not in Registry(settings.ledger).get(selected).kinds:
        raise ValueError("Choose a reader compatible with this account.")
    same = selected == old.get("reader")
    identifier = line(b.get("identifier", ""))
    if not identifier and same and not b.get("forget"):
        identifier = old.get("identifier")
    options = deepcopy(old.get("options")) if same else None
    if selected in GENERIC and "columns" in b:
        columns = b["columns"]
        if not isinstance(columns, dict) or set(columns) - COLUMNS:
            raise ValueError("Use the listed columns.")
        mapped = {
            k: line(v) if isinstance(v, str) else v
            for k, v in columns.items()
            if v != ""
        }
        if mapped:
            mapped.update(
                {
                    k: v
                    for k, v in (options or {}).get("columns", {}).items()
                    if k not in COLUMNS
                }
            )
            if (
                not {"date", "description"} <= mapped.keys()
                or ("amount" in mapped) == bool({"debit", "credit"} & mapped.keys())
                or any(
                    not ((type(v) is int and v >= 1) or (isinstance(v, str) and v))
                    for v in mapped.values()
                )
                or len(set(mapped.values())) != len(mapped)
            ):
                raise ValueError(
                    "Map distinct columns for date, description and either amount or debit and credit."
                )
            fmt = line(b.get("date_format", "%Y-%m-%d"), 40)
            header = int(b.get("header_row", 1))
            if not 1 <= header <= 10000 or not re.fullmatch(
                r"(?:%[dmyYbB]|[-. /])+", fmt
            ):
                raise ValueError("Check the header row and date format.")
            options = dict(
                options or {}, columns=mapped, date_format=fmt, header_row=header
            )
        else:
            options = None
    meta["statement"] = dict(
        reader=selected, identifier=identifier or None, options=options
    )


def change(settings, b, session):
    root = settings.ledger
    docs = documents(session.export())
    if fingerprint(docs) != b.get("version"):
        raise ValueError("Settings changed. Reload and check your choices.")
    action = b["action"]
    ledger = deepcopy(session.documents(MANIFEST)[MANIFEST])
    account = b.get("account", "")
    accounts = docs[ACCOUNTS]["accounts"]
    if action in ("create", "opening"):
        kwargs = dict(
            session=session,
            manifest=ledger,
            documents=session.absolute_documents(),
        )
        if action == "opening" and b.get("previous"):
            return correct_opening(
                root,
                account,
                b["previous"],
                line(b["amount"]),
                documents=kwargs["documents"],
                session=session,
            )
        if action == "opening":
            if date.fromisoformat(b["start"]) > date.fromisoformat(
                b.get("localDay", date.today().isoformat())
            ):
                raise ValueError("Choose today or an earlier date.")
            return opening_changes(
                root, b["start"], [(account, line(b["amount"]))], **kwargs
            )
        return account_changes(
            root,
            kind=b["kind"] or None,
            account=account or None,
            label=line(b.get("label", "")) or None,
            currency=b.get("currency") or None,
            aliases=aliases(b.get("aliases", "")),
            **kwargs,
        )[0]
    if action in ("account", "category", "reader"):
        meta = accounts[account]
        if action == "category":
            if not account.startswith("Expenses:"):
                raise ValueError("Choose an expense category.")
            meta["category"] = line(b["category"]) or None
        elif not meta.get("kind"):
            raise ValueError("Choose a payment account.")
        elif action == "account":
            meta.update(label=line(b["label"]) or None, aliases=aliases(b["aliases"]))
        else:
            configure_reader(settings, meta, b)
        return {root / ACCOUNTS: docs[ACCOUNTS]}
    if action == "exclude":
        names = b["excluded"]
        if not isinstance(names, list) or any(
            n not in accounts or not n.startswith("Expenses:") for n in names
        ):
            raise ValueError("Select existing expense categories.")
        return {root / SETTINGS: {"never-automatic": sorted(set(names))}}
    if action == "locale":
        if locale := line(b["locale"], 64):
            ledger["locale"] = locale
        else:
            ledger.pop("locale", None)
    elif action == "investments":
        source = b["source"]
        if source not in ("off", "manual", "mutual-fund-nav"):
            raise ValueError("Select an installed source.")
        ledger.setdefault("modules", {})["investments"] = (
            False
            if source == "off"
            else dict(prices=None if source == "manual" else source)
        )
    elif action == "extension":
        ext = ledger["extensions"][b["name"]]
        if type(b["ask"]) is not bool:
            raise ValueError("Choose whether Add should ask.")
        ext["ask"] = b["ask"]
    elif action == "fund":
        commodity = line(b["commodity"])
        if commodity not in map(commodity_symbol, docs[ACCOUNTS]["commodities"]):
            raise ValueError("Select a declared holding.")
        mapping = docs.get(PRICE_OPTIONS, {})
        if b.get("remove") is True:
            mapping.pop(commodity, None)
        else:
            values = [line(b[k], 40) for k in ("house", "scheme", "isin")]
            if not all(re.fullmatch("[A-Za-z0-9_-]+", v) for v in values):
                raise ValueError(
                    "Enter the fund house, scheme code and security identifier."
                )
            mapping[commodity] = values
        return {root / PRICE_OPTIONS: mapping}
    elif action == "fuel":
        fuel = docs[FUEL]
        if "fuel" not in ledger["extensions"]:
            raise ValueError("Enable fuel tracking first.")
        entries = fuel["entries"]
        if b.get("id"):
            row = next((x for x in entries if x["id"] == b["id"]), None)
            if not row or row.get("entryId") or row["ledgerStatus"] != "Unlinked":
                raise ValueError("Edit a linked reading from its expense.")
        else:
            row: dict = dict(id=secrets.token_hex(8), ledgerStatus="Unlinked")
            entries.append(row)
        row.update(
            date=date.fromisoformat(b["date"]).isoformat(), payment=line(b["payment"])
        )
        for field in ("litres", "tripKm", "cost"):
            n = float(b[field])
            if not 0 < n < 1e10:
                raise ValueError("Enter positive readings.")
            row[field] = n
        return {root / FUEL: fuel}
    else:
        raise ValueError("Unknown setting.")
    validate_manifest(ledger, manifest_schema())
    return {root / MANIFEST: ledger}


def save(settings, b):
    if not re.fullmatch("[a-f0-9]{32}", b["request_id"]):
        raise ValueError("Missing request ID.")
    return update_settings(
        settings,
        lambda session: change(settings, b, session),
        {"saved": True},
        "Change owner settings via dashboard",
        b["request_id"],
        fingerprint(b),
    )


def service_view(settings, root, ledger):
    from format3_snapshot import MIRRORED
    from format3_store import revision

    folder = settings.snapshot_folder
    last = None
    if folder:
        try:
            last = json.loads(safe(Path(folder), MIRRORED).read_text())
        except (OSError, ValueError):
            pass
    catalog = settings.catalog
    settings = settings.profile_snapshot()
    profiles = settings.available_profiles
    chosen, chains = profile_selection(settings.ledger, profiles)
    # Two accounts on the same API can offer identical model names. Never send
    # endpoint URLs, credential selectors or any transport configuration to the page.
    connections = {}
    for profile in profiles:
        p = dict(profile)
        if p["adapter"] in ("openai", "anthropic"):
            group = connections.setdefault(p["adapter"], {})
            group.setdefault(p["api_options"], len(group) + 1)

    def display(p):
        result = {k: p[k] for k in ("adapter", "model", "effort")}
        group = connections.get(p["adapter"], {})
        if len(group) > 1:
            result["connection"] = group[p["api_options"]]
        return result

    choices = [
        dict(
            index=i,
            addAllowed=profile_allowed(p, "add"),
            reviewAllowed=profile_allowed(p, "review"),
            **display(p),
        )
        for i, p in enumerate(map(dict, profiles))
    ]
    agents = []
    for role in ("add", "review"):
        primary = settings.for_role(role).chosen_primary(chosen)
        agents.append(display(vars(primary)))
    disabled = safe(settings.ledger, "drafts/history-disabled").exists()
    source = old_ledger_path(
        settings.ledger, manifest_root=root, fallback=settings.old_ledger
    )
    path = safe(root, PRICES)
    prices = parse_directives(path.read_text()) if path.exists() else {}
    latest = {}
    for (day, item, currency), amount in sorted(prices.items()):
        latest[item] = dict(date=day, amount=amount, currency=currency)
    with price_lock:
        refresh = price_jobs.get(settings.ledger)
    return dict(
        appVersion=(APPLICATION / "VERSION").read_text().strip(),
        format=3,
        priceStatus=refresh,
        latest=latest,
        history="off" if disabled else "on" if source else "missing",
        choices=choices,
        discovery=bool(catalog and catalog.sources),
        unavailable=catalog.failed if catalog else [],
        profileVersion=fingerprint([profile_ids(profiles), chosen, chains]),
        fallbacks=chains,
        agents=agents,
        selected=chosen,
        snapshot=bool(folder),
        lastSnapshot=last.get("mirrored_at") if isinstance(last, dict) else None,
        currentSnapshot=bool(
            folder
            and isinstance(last, dict)
            and last.get("revision") == revision(settings.ledger)
        ),
        updates=settings.update_notice,
        fuelReady="fuel" in ledger.get("extensions", {}) and (root / FUEL).is_file(),
    )


def approved_selection(settings, body):
    profiles = settings.available_profiles
    ids = profile_ids(profiles)
    if not ids or fingerprint(
        [ids, *profile_selection(settings.ledger, profiles)]
    ) != body.get("profileVersion"):
        raise ValueError("Reload the list of approved profiles.")
    selection = {}
    for role in ("add", "review"):
        index = body.get(role)
        if (
            type(index) is not int
            or not 0 <= index < len(ids)
            or not profile_allowed(dict(profiles[index]), role)
        ):
            raise ValueError("Choose an approved profile with the required isolation.")
        selection[role] = ids[index]
        key = role + "Fallbacks"
        chain = body.get(key, [])
        if not isinstance(chain, list) or len(chain) > len(ids):
            raise ValueError("Choose an ordered list of approved fallbacks.")
        used = {ids[index]}
        for n in chain:
            if (
                type(n) is not int
                or not 0 <= n < len(ids)
                or ids[n] in used
                or not profile_allowed(dict(profiles[n]), role)
            ):
                raise ValueError(
                    "Choose distinct approved models with the required isolation."
                )
            used.add(ids[n])
        if chain:
            selection[key] = [ids[n] for n in chain]
    return selection


def check_profiles(settings, body, reader):
    """No model runs under a ledger lock or on the FIFO writer."""
    from agent_gate import AgentGate
    from agent_check import compatibility_schema

    settings = settings.profile_snapshot()
    approved_selection(settings, body)
    chosen, saved = profile_selection(settings.ledger, settings.available_profiles)
    checked = []
    for role, index in (
        (key, i)
        for key in ("add", "review")
        for i in [body[key], *body.get(key + "Fallbacks", [])]
    ):
        if index != body[role] and index in saved.get(role, []):
            continue
        primary = settings.for_role(role).chosen_primary(chosen)
        candidate = primary.approved_profile(index)
        if candidate.pause_key() == primary.pause_key():
            continue
        with reader() as current:
            schema = compatibility_schema(candidate, current.ledger)
        gate = AgentGate(replace(candidate, probe_format=json.dumps(schema)))
        # Never overwrite the active agent's readiness result, even on failure.
        settings.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with TemporaryDirectory(dir=settings.state_dir) as scratch:
            gate.cache_path = Path(scratch) / "check.json"
            try:
                gate.require_ready()
                checked.append(candidate)
            except ValueError:
                label = "Add" if role == "add" else "Weekly review"
                raise ValueError(
                    f"{label} profile check failed. Check sign-in, model access, isolation and response format support. The previous selection is unchanged."
                ) from None
            finally:
                gate.close()
    return checked


def preferences(settings, b):
    from bookkeeping_policy import ENTRY_RULES_HEADING, ENTRY_RULES_SECTION

    root = settings.ledger
    with ledger_lock(root):
        if b["action"] == "instructions":
            path = safe(root, "AGENTS.md")
            old = path.read_bytes().decode()
            text = b["text"].strip()
            if len(text) > 12000 or re.search(r"(?m)^#{1,2}(?:\s|$)|\r|\x00", text):
                raise ValueError(
                    "Use up to 12,000 characters and leave the section headings unchanged."
                )
            matches = list(ENTRY_RULES_SECTION.finditer(old))
            if len(matches) != 1 or entry_rules(old) != b["previous"]:
                raise ValueError(
                    "Check the Rules for entries section with the operator before saving."
                )
            match = matches[0]
            new = (
                old[: match.start(1)].rstrip()
                + "\n\n"
                + text
                + "\n\n"
                + old[match.end(1) :]
            )
            if new != old:
                write_text(path, new)
        elif b["action"] == "rules-file":
            path = safe(root, "AGENTS.md")
            old, text = path.read_bytes().decode(), b["text"].strip() + "\n"
            if old != b["previous"]:
                raise ValueError("The rules file changed. Reload before saving.")
            if len(text) > 100000 or re.search(r"[\r\x00]", text):
                raise ValueError("Use up to 100,000 characters of plain text.")
            # Add gets only this section, so its heading must stay, once.
            if len(ENTRY_RULES_SECTION.findall(text)) != 1:
                raise ValueError(
                    f"Keep one “{ENTRY_RULES_HEADING}” heading in the file."
                )
            if len(entry_rules(text) or "") > 12000:
                raise ValueError("Use up to 12,000 characters in Rules for entries.")
            if text != old:
                write_text(path, text)
        elif b["action"] == "history":
            path = safe(root, "drafts/history-disabled")
            if b.get("previouslyDisabled") is not path.exists():
                raise ValueError("History access changed. Reload settings.")
            if b["allow"] is True:
                path.unlink(missing_ok=True)
            elif b["allow"] is False:
                write_text(path, "disabled\n")
            else:
                raise ValueError("Choose whether to allow older history.")
        elif b["action"] == "agents":
            # Recheck the selection under the writer lock after the probe.
            with settings.catalog.publish if settings.catalog else nullcontext():
                write_text(
                    safe(root, "drafts/agent-selection.json"),
                    json.dumps(approved_selection(settings.profile_snapshot(), b)),
                )
    if b["action"] in ("history", "instructions", "rules-file"):
        from format3_server import sync_snapshot

        sync_snapshot(settings, retry=True)
    return {"saved": True}


def sample(settings, root, b):
    meta = read_json(safe(root, ACCOUNTS))["accounts"][b["account"]]
    configure_reader(settings, meta, b)
    reader = Registry(settings.ledger).get(b["reader"])
    suffix = b["suffix"]
    if (
        suffix not in (".csv", ".xls", ".xlsx", ".pdf")
        or suffix not in reader.extensions
    ):
        raise ValueError("Choose a supported sample file.")
    if len(b["content"]) > 2800000:
        raise ValueError("Choose a sample smaller than 2 MB.")
    with TemporaryDirectory() as folder:
        path = Path(folder) / ("sample" + suffix)
        path.write_bytes(base64.b64decode(b["content"], validate=True))
        try:
            rows = reader.read(path, meta)["rows"]
        except Exception:
            raise ValueError(
                "Could not read the sample. Check the reader, header row, date format and columns."
            ) from None
        return dict(
            rows=[
                dict(
                    number=i,
                    **{
                        k: r.get(k)
                        for k in ("date", "amount", "direction", "description")
                    },
                )
                for i, r in enumerate(rows[:5], 1)
            ]
        )


price_lock = threading.Lock()
price_jobs = {}


def request_refresh(settings):
    root = settings.ledger

    def refresh():
        status = "Failed. Ask the operator to check the price job."
        try:
            result = subprocess.run(
                ["/bin/sh", str(APPLICATION / "scripts/prices/update_fund_prices.sh")],
                cwd=APPLICATION,
                env={**os.environ, "LEDGER_DIR": str(root)},
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
            )
            if result.returncode == 0:
                status = "Finished. Check the last price dates."
        finally:
            with price_lock:
                price_jobs[root] = status

    with price_lock:
        if price_jobs.get(root) != "Checking":
            price_jobs[root] = "Checking"
            threading.Thread(target=refresh, daemon=True).start()
    return {"requested": True}


def price_input(root, b):
    if module_settings(read_json(root / MANIFEST))["investments"] is False:
        raise ValueError("Enable investments first.")
    amounts = read_json(root / ACCOUNTS)["commodities"]
    key = (
        date.fromisoformat(b["day"]).isoformat(),
        line(b["commodity"]),
        line(b["currency"]),
    )
    day, item, currency = key
    if (
        not re.fullmatch(r"[A-Za-z0-9_.-]+", item)
        or item not in map(commodity_symbol, amounts)
        or not re.fullmatch("[A-Z]{3}", currency)
        or currency not in map(commodity_symbol, amounts)
        or item == currency
    ):
        raise ValueError("Choose a declared commodity and a different currency.")
    value = line(b["amount"], 32)
    if not re.fullmatch(r"\d+(?:\.\d+)?", value):
        raise ValueError("Enter a positive decimal amount.")
    path = safe(root, PRICES)
    previous = parse_directives(path.read_text()) if path.exists() else {}
    return (
        previous,
        parse_directives(f'P {day} "{item}" {value} {currency}'),
        previous.get(key),
    )


def save_price(settings, b):
    from format3_server import after_commit, read_settings

    root = settings.ledger
    with read_settings(settings) as current:
        previous, fetched, old = price_input(current.ledger, b)
    if old != b["previous"]:
        raise ValueError("This price changed. Preview it again.")
    if old != b["amount"] and not publish_download(
        root,
        ("manual", previous, fetched),
        scheduled=True,
        manual=True,
        post_commit=after_commit(settings),
    ):
        raise ValueError("Check the saved price before retrying.")
    return {"saved": True}


def bulk_save(settings, b):
    from rules_service import operate

    if b["operation"] not in ("catch-up", "backfill") or not b.get("selected"):
        raise ValueError("Select the rules to save.")
    return operate(
        settings, b["request_id"], dict(action=b["operation"], selected=b["selected"])
    )


def install(app, settings, reader, write):
    @app.post("/api/settings/owner")
    def owner(body: dict, response: Response):
        response.headers["Cache-Control"] = "private, no-store"
        try:
            action = body["action"]
            if (
                action == "view"
                and settings.catalog
                and body.get("models") in ("load", "refresh")
            ):
                settings.catalog.refresh(settings, force=body["models"] == "refresh")
            if action in (
                "view",
                "sample",
                "journal",
                "preview",
                "preview-price",
                "fuel-setup",
                "refresh",
            ):
                with (
                    nullcontext(),
                    reader() as current,
                ):
                    root = current.ledger
                    if action == "view":
                        return overview(settings, root)
                    if action == "fuel-setup":
                        from store import entries

                        fields = read_json(APPLICATION / "extensions/fuel.json")[
                            "fields"
                        ]
                        return dict(
                            fields=list(fields),
                            listed="fuel"
                            in read_json(root / MANIFEST).get("extensions", {}),
                            log=safe(root, FUEL).is_file(),
                            affected=sum(
                                "fuel" not in entry["extensions"]
                                for entry in entries(load(root))
                            ),
                        )
                    if action == "sample":
                        return sample(settings, root, body)
                    if action == "preview-price":
                        return dict(previous=price_input(root, body)[2])
                    if action == "preview":
                        from rules_service import preview_bulk

                        return {"rules": preview_bulk(root, body["operation"])}
                    if (
                        action == "refresh"
                        and body.get("confirm") is True
                        and price_source(read_json(root / MANIFEST))
                        == "mutual-fund-nav"
                    ):
                        return request_refresh(settings)
                    if action == "journal" and body.get("confirm") is True:
                        from generate_ledger import render

                        journal = render(load(root), root)
                        include = "include " + PRICES
                        if include in journal.splitlines():
                            journal = journal.replace(
                                "\n" + include + "\n",
                                "\n" + safe(root, PRICES).read_text() + "\n",
                            )
                        return {"journal": journal}
                    raise ValueError("Confirm this operation first.")
            if action == "snapshot" and settings.snapshot_folder:
                from format3_server import sync_snapshot

                sync_snapshot(settings, retry=True)
                return {"requested": True}
            if action == "agents":
                from agent_gate import get_gate

                checked = check_profiles(settings, body, reader)
                result = write(preferences, body)
                # Publish the successful probe only after both roles were saved.
                # The normal run-time isolation check still runs on the next call.
                for candidate in checked:
                    get_gate(candidate).set_state("ready")
                app.state.worker.weekly.reschedule()
                app.state.worker.wake.set()
                return result
            if action in ("instructions", "rules-file", "history"):
                return write(preferences, body)
            if action == "price":
                return write(save_price, body)
            if action == "bulk":
                return write(bulk_save, body)
            return write(save, body)
        except (
            ValueError,
            KeyError,
            TypeError,
            OSError,
            OverflowError,
            AttributeError,
        ) as exc:
            message = (
                str(exc)
                if type(exc) is ValueError and len(str(exc)) < 180
                else "Check the selected setting and reload before trying again."
            )
            raise HTTPException(409, message) from None
