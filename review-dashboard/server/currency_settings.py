"""Locked, recoverable settings writes through the ledger's verified commit path."""

import json
import os
import secrets
import re
import subprocess
from pathlib import Path
import sys
from settings import APPLICATION
from transactions import Transaction, clean, jj, refresh
from ledger_lock import ledger_lock, LOCK_FD_ENV
from ledger_manifest import activated

sys.path.insert(0, str(APPLICATION / "scripts/ledger"))
# The shared module uses a distinct name to avoid importing this API module again.
from account_currency import can_skip_currency_change, currency_changes
from store import commodities, commodity_directive, dump, read_json
from setup_writes import change_context, documents_at, plan_setup
from write_format2 import planner

SETUP_REQUEST_CHANGED = (
    "This setup request changed. Check the saved accounts before starting again."
)


class SettingsRecords:
    def __init__(self, root):
        self.root = root / "drafts/settings"
        if self.root.is_symlink() or self.root.parent.is_symlink():
            raise ValueError(
                "Settings records must remain inside the ledger drafts directory"
            )
        self.root.mkdir(parents=True, exist_ok=True)

    def folder(self, identity):
        if not re.fullmatch(r"[0-9a-f]{32}", identity):
            raise ValueError("Invalid settings record identity")
        folder = self.root / identity
        if folder.is_symlink():
            raise ValueError("Settings record must not be a symlink")
        return folder

    def put(self, draft):
        folder = self.folder(draft["id"])
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "record.json"
        temporary = path.with_suffix(".tmp")
        with temporary.open("w") as handle:
            json.dump(draft, handle, ensure_ascii=False, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)


def current_settings(settings, account=None):
    """Committed metadata for an uncertain-response retry; never expose a candidate."""
    from ledger_manifest import read_manifest

    with ledger_lock(settings.ledger):
        if not clean(settings.ledger):
            raise ValueError(
                "The ledger has uncommitted changes; finish them before checking the saved settings"
            )
        manifest = read_manifest(settings.ledger)
        result = dict(
            name=manifest["name"],
            currency=manifest["defaultCurrency"],
            commit_id=jj(
                settings.ledger, "log", "-r", "@-", "--no-graph", "-T", "commit_id"
            ),
        )
        if account:
            details = account_details(settings, account)
            result.update(account=account, account_currency=details["currency"])
        return result


def update_currency(settings, code, account=None):
    def changes(inputs, session=None, *, skip_unchanged=False):
        return currency_changes(
            settings.ledger,
            code,
            account,
            inputs=inputs,
            session=session,
            skip_unchanged=skip_unchanged,
        )

    return update_settings(
        settings,
        changes,
        dict(currency=code, account=account),
        f"Change {'account ' + account if account else 'default'} currency to {code}",
        check_unchanged=True,
    )


def update_name(settings, name):
    trimmed = name.strip()
    if not trimmed or any(char in trimmed for char in "\r\n"):
        raise ValueError("Enter a name on one line")
    root = settings.ledger
    from ledger_manifest import sqlite_identity

    if sqlite_identity(root):
        return rename_format3(settings, name, trimmed)
    path = root / "ledger.json"

    def changes(_):
        manifest = read_json(path)
        manifest["name"] = trimmed
        return {path: manifest}

    def plan(transaction):
        from audit import stamp
        from store import serialize
        from write_commands import plan_settings

        return plan_settings(
            root,
            "setup",
            dict(action="change_name", name=name),
            lambda: dict(
                time=stamp(),
                actor="user",
                operation_id=transaction.draft["id"],
                audit_id=secrets.token_hex(16),
            ),
            lambda manifest: dict(
                change_id=transaction.baseline["change_id"],
                canonical_manifest=serialize(path, manifest).encode("utf-8")
                == path.read_bytes(),
            ),
            inputs=transaction.inputs,
        )

    return update_settings(
        settings, changes, dict(name=trimmed), "Change ledger name", plan=plan
    )


def rename_format3(settings, name, trimmed):
    """The setter is state-idempotent: each request is its own operation, and the current name saves nothing."""
    from audit import stamp
    from format3_server import after_commit
    from ledger_writer import LedgerWriter

    with LedgerWriter(
        settings.ledger, post_commit=(after_commit(settings),)
    ).session() as session:
        documents = session.documents("ledger.json")
        if documents["ledger.json"]["name"] == trimmed:
            return session.committed(dict(name=trimmed, commit_id=session.revision))
        operation = secrets.token_hex(16)
        save = session.plan(
            "setup",
            dict(action="change_name", name=name),
            lambda: dict(
                versions=session.versions("ledger"),
                documents=documents,
                setup=dict(change_id="", canonical_manifest=True),
            ),
            lambda: dict(
                time=stamp(),
                actor="user",
                operation_id=operation,
                audit_id=secrets.token_hex(16),
            ),
            key=operation,
        )
        return save()


def update_weekly_review(settings, enabled, day, operation_id, today):
    from ledger_manifest import manifest_schema, validate_manifest

    path = settings.ledger / "ledger.json"

    def changes(inputs, session=None):
        from copy import deepcopy

        manifest = (
            deepcopy(session.documents("ledger.json")["ledger.json"])
            if session
            else read_json(path)
        )
        modules = manifest.setdefault("modules", {})
        activating = enabled and not modules.get("weeklyReview")
        enabled_on = today() if activating else None
        if (
            (session or planner())
            and isinstance(enabled, bool)
            and isinstance(day, str)
            and (not activating or isinstance(enabled_on, str))
        ):
            native = plan_setup(
                settings.ledger,
                "schedule",
                {path: manifest},
                inputs=inputs,
                session=session,
                enabled=enabled,
                day=day,
                enabled_on=enabled_on,
            )
            if native:

                def checked(plan):
                    documents = documents_at(settings.ledger, plan)
                    validate_manifest(documents[path], manifest_schema())
                    return documents

                return native(checked)
        if activating:
            modules["weeklyReviewEnabledOn"] = enabled_on
        if not enabled:
            modules.pop("weeklyReviewEnabledOn", None)
        modules.update(weeklyReview=enabled, weeklyReviewDay=day)
        validate_manifest(manifest, manifest_schema())
        return {path: manifest}

    return update_settings(
        settings,
        changes,
        dict(enabled=enabled, day=day),
        "Change weekly review schedule",
        operation_id,
        json.dumps(["weekly-review", enabled, day]),
    )


def account_details(settings, account, *, documents=None):
    from store import load, entries

    supplied = documents
    documents = load(settings.ledger) if supplied is None else supplied
    metadata = documents[settings.ledger / "data/accounts.json"]["accounts"].get(
        account
    )
    if not metadata or not metadata.get("currency"):
        raise ValueError("Choose a declared balance-sheet account")
    reason = None
    try:
        # Use the write path's exact opening/forecast/statement rules, without writing.
        currency_changes(
            settings.ledger,
            metadata["currency"],
            account,
            native=False,
            documents=supplied,
        )
    except ValueError as exc:
        reason = str(exc)
    from decimal import Decimal

    opening = sum(
        (
            Decimal(p["amount"])
            for entry in entries(documents)
            for p in entry["postings"]
            if p["account"] == account and p["commodity"] == metadata["currency"]
        ),
        Decimal(0),
    )
    return dict(
        account=account,
        **metadata,
        currencyEditable=reason is None,
        reason=reason,
        openingBalance=format(opening, "f") if reason is None else None,
    )


def update_settings(
    settings,
    get_changes,
    result,
    description,
    operation_id=None,
    request_hash=None,
    *,
    plan=None,
    check_unchanged=False,
):
    from save_timing import operation

    with operation("settings"):
        if activated(settings.ledger):
            return update_settings_format3(
                settings, get_changes, result, description, operation_id, request_hash
            )
        return _update_settings(
            settings,
            get_changes,
            result,
            description,
            operation_id,
            request_hash,
            plan,
            check_unchanged,
        )


def update_settings_format3(
    settings, get_changes, result, description, operation_id, request_hash
):
    from audit import stamp
    from format3_server import after_commit
    from ledger_writer import LedgerWriter

    if operation_id and (
        not isinstance(operation_id, str)
        or not re.fullmatch(r"[0-9a-f]{32}", operation_id)
    ):
        raise ValueError("Invalid settings record identity")
    operation = operation_id or secrets.token_hex(16)
    key = request_hash or operation
    with LedgerWriter(
        settings.ledger, post_commit=(after_commit(settings),)
    ).session() as session:
        if (
            operation_id
            and (
                previous := session.prior(
                    operation, key, mismatch=SETUP_REQUEST_CHANGED
                )
            )
            is not None
        ):
            return session.committed(previous)
        changes = get_changes(None, session)
        if not changes:
            current = session.revision
            return session.committed(dict(result, commit_id=current), current=current)
        documents = {
            path.relative_to(settings.ledger).as_posix(): value
            for path, value in changes.items()
        }
        save = session.plan(
            "setup",
            dict(
                action="commit_settings",
                description=description,
                result=result,
                documents=documents,
            ),
            lambda: dict(
                versions=session.versions("ledger"),
                documents=session.documents(*documents),
            ),
            lambda: change_context("user", stamp(), operation),
            key=key,
        )
        return save()


def _update_settings(
    settings,
    get_changes,
    result,
    description,
    operation_id,
    request_hash,
    plan,
    check_unchanged,
):
    records = SettingsRecords(settings.ledger)
    with ledger_lock(settings.ledger) as fd:
        for folder in records.root.iterdir():
            if (folder / "transaction.json").exists():
                draft = json.loads((folder / "record.json").read_text())
                Transaction(settings, records, draft).recover()
        if operation_id:
            path = records.folder(operation_id) / "record.json"
            if path.exists():
                previous = json.loads(path.read_text())
                if previous.get("request_hash") != request_hash:
                    raise ValueError(SETUP_REQUEST_CHANGED)
                if previous.get("committed_result"):
                    return refresh(settings, previous["committed_result"])
        draft = dict(id=operation_id or secrets.token_hex(16))
        transaction = Transaction(settings, records, draft)
        if not transaction.clean():
            raise ValueError(
                "The ledger has uncommitted changes; finish them before changing settings"
            )
        native = plan(transaction) if plan else None
        if native:

            def persist(plan):
                changes = {
                    settings.ledger / path: value
                    for path, value in plan["documents"].items()
                }
                return commit_settings(
                    transaction,
                    fd,
                    changes,
                    plan["receipt"]["result"],
                    plan["message"],
                    audit_row=plan["audit"][0],
                )

            result = native(persist)
        else:
            if check_unchanged and can_skip_currency_change(
                settings.ledger, transaction.baseline
            ):
                changes = get_changes(transaction.inputs, skip_unchanged=True)
            else:
                changes = get_changes(transaction.inputs)
            if changes is None:
                transaction.check_inputs()
                result = dict(result, commit_id=transaction.baseline["main"])
            else:
                if operation_id:
                    draft["request_hash"] = request_hash
                result = commit_settings(
                    transaction,
                    fd,
                    changes,
                    result,
                    f"{description}\n\n{transaction.marker}",
                )
    return refresh(settings, result)


def commit_settings(transaction, fd, changes, result, message, *, audit_row=None):
    from audit import append, audit_path, stamp
    from audit_changes import document_change
    from save_timing import make_commit

    settings, draft, records = (
        transaction.settings,
        transaction.draft,
        transaction.drafts,
    )
    root = settings.ledger
    transaction.check_inputs()
    audit_time = audit_row["time"] if audit_row else stamp()
    if audit_row is None and planner():
        from audit_changes import document_facts

        facts = document_facts(root, changes)
        native = plan_setup(
            root,
            "change_audit",
            versions=transaction.inputs.read,
            expected=transaction.inputs.expected,
            context=lambda: change_context("user", audit_time, draft["id"]),
            message=message,
            change_id=transaction.baseline["change_id"],
            entries=facts[0],
            rules=facts[1],
            paths_changed=facts[2],
            note="Settings via dashboard",
        )
        if native:
            return native(
                lambda plan: commit_settings(
                    transaction,
                    fd,
                    changes,
                    result,
                    plan["message"],
                    audit_row=plan["audit"][0],
                )
            )
    records.put(draft)
    journal = transaction.snapshot(
        [
            *changes,
            root / "expense_ledger.ledger",
            audit_path(root, {"time": audit_time}),
        ]
    )
    try:
        for path, value in changes.items():
            dump(path, value)
        journal["result"] = result
        transaction.save_journal(journal)
        append(
            root,
            audit_row or document_change(root, changes, journal, message, audit_time),
        )
        run = make_commit(
            settings.application,
            {
                **os.environ,
                "LEDGER_DIR": str(root),
                LOCK_FD_ENV: str(fd),
                "EXPENSES_COMMIT_MESSAGE": message,
            },
            fd,
        )
        if run.returncode:
            raise RuntimeError(
                "Settings change failed verification: "
                + (run.stdout + run.stderr)[-4000:]
            )
        result["commit_id"] = run.stdout.strip()
        draft["committed_result"] = result
        records.put(draft)
        transaction.finish_commit(run)
    except BaseException:
        transaction.rollback(journal)
        raise
    return result


def create_account(settings, kind, name, currency, *, intake=None):
    from transactions import reject_invisible

    reject_invisible(name)
    name = name.strip()
    if not name or ":" in name or len(name) > 100:
        raise ValueError("Enter an account name without a colon")
    if currency not in json.loads((APPLICATION / "schema/currencies.json").read_text()):
        raise ValueError("Choose a supported currency")
    parents = dict(
        bank="Assets:Bank",
        card="Liabilities:Credit Cards",
        cash="Assets:Cash",
        wallet="Assets:Wallet",
        loan="Liabilities:Loans",
        investment="Assets:Investments",
        person="Assets:People",
    )
    if kind not in parents:
        raise ValueError("Choose an account kind")
    account = parents[kind] + ":" + name

    def changes(inputs, session=None):
        path = settings.ledger / "data/accounts.json"
        declared = (
            session.documents("data/accounts.json")["data/accounts.json"]
            if session
            else read_json(path)
        )
        metadata = dict(
            kind=kind,
            currency=currency,
            label=name,
            aliases=[name.lower()],
            statement=None,
        )
        if session or planner():
            directive = (
                commodity_directive(currency)
                if currency not in commodities(declared)
                else None
            )
            native = plan_setup(
                settings.ledger,
                "declare",
                {path: declared},
                inputs=inputs,
                session=session,
                account=account,
                metadata=metadata,
                directive=directive,
                mode="dashboard",
            )
            if native:
                return native(lambda plan: documents_at(settings.ledger, plan))
        if account in declared["accounts"]:
            raise ValueError("An account with this name already exists")
        declared["accounts"][account] = metadata
        if currency not in commodities(declared):
            declared["commodities"].append(commodity_directive(currency))
        return {path: declared}

    identity = key = None
    if intake is not None and activated(settings.ledger):
        from rules_service import digest

        intake_digest = digest([*intake, "account"])
        identity = intake_digest[:32]  # Native operation IDs are 32 hex characters.
        key = digest([intake_digest, kind, name, currency])
    return update_settings(
        settings,
        changes,
        dict(account=account, currency=currency),
        f"Add {name} account ({currency})",
        identity,
        key,
    )


def setup_operation(settings, identity):
    """Read or recover an identified opening transaction without resubmitting it."""
    if activated(settings.ledger):
        from format3_server import after_commit
        from ledger_writer import LedgerWriter, receipt_result

        if not re.fullmatch(r"[0-9a-f]{32}", identity):
            raise ValueError("Invalid settings record identity")
        with LedgerWriter(
            settings.ledger, post_commit=(after_commit(settings),)
        ).session() as session:
            for row in session.store.receipts(identity):
                if (
                    row["kind"] == "format3"
                    and "start" in row["result"]
                    and "accounts" in row["result"]
                ):
                    return session.committed(receipt_result(row))
        return None
    records = SettingsRecords(settings.ledger)
    with ledger_lock(settings.ledger):
        path = records.folder(identity) / "record.json"
        if not path.exists():
            return None
        draft = json.loads(path.read_text())
        if "request_hash" not in draft:
            return None
        transaction = Transaction(settings, records, draft)
        if transaction.journal.exists():
            transaction.recover()
        return draft.get("committed_result")
