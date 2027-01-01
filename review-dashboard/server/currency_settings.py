"""Settings writes through the one save path."""

import json
import os
import secrets
import re
from settings import APPLICATION  # noqa: F401 - sets the ledger import path

# The shared module uses a distinct name to avoid importing this API module again.
from account_currency import can_change_currency, currency_changes
from store import commodities, commodity_directive, is_expense_year
from setup_writes import change_context, documents_at, plan_setup
from save_timing import operation
from format3_server import writer

SETUP_REQUEST_CHANGED = (
    "This setup request changed. Check the saved accounts before starting again."
)
BALANCE_ACCOUNT_REQUIRED = "Choose a declared balance-sheet account"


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


def update_currency(settings, code, account=None):
    def changes(session):
        return currency_changes(settings.ledger, code, account, session=session)

    return update_settings(
        settings,
        changes,
        dict(currency=code, account=account),
        f"Change {'account ' + account if account else 'default'} currency to {code}",
    )


def update_name(settings, name):
    trimmed = name.strip()
    if not trimmed or any(char in trimmed for char in "\r\n"):
        raise ValueError("Enter a name on one line")
    # Each request is its own operation, and the current name saves nothing.
    from audit import stamp

    with writer(settings).session() as session:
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


def known_zone(name):
    """The current IANA name of a zone a browser reports."""
    from draft_time import client_zone_name

    try:
        return client_zone_name(name)
    except ValueError:
        raise ValueError("Choose a time zone from the list.") from None


def update_time_zone(settings, name):
    """Set the ledger's home time zone; None goes back to the server's."""
    zone = None if name is None else known_zone(name)

    def changes(session):
        manifest = session.documents("ledger.json")["ledger.json"]
        if manifest.get("timeZone") == zone:
            return {}
        rest = {key: value for key, value in manifest.items() if key != "timeZone"}
        return {
            settings.ledger / "ledger.json": rest | ({"timeZone": zone} if zone else {})
        }

    return update_settings(
        settings,
        changes,
        dict(timeZone=zone),
        f"Change home time zone to {zone or 'the server’s'}",
    )


def update_weekly_review(settings, enabled, day, operation_id, today):
    from ledger_manifest import manifest_schema, validate_manifest

    path = settings.ledger / "ledger.json"

    def changes(session):
        from copy import deepcopy

        manifest = deepcopy(session.documents("ledger.json")["ledger.json"])
        modules = manifest.setdefault("modules", {})
        activating = enabled and not modules.get("weeklyReview")
        if activating:
            modules["weeklyReviewEnabledOn"] = today()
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


def account_details_index(settings, documents):
    """Group references for one revision, retaining only the final account details."""
    root = settings.ledger
    accounts = root / "data/accounts.json"
    manifest = root / "ledger.json"
    statements = root / "data/card-statements.json"
    relevant = {
        account: {
            accounts: documents[accounts],
            manifest: documents[manifest],
            statements: [],
        }
        for account, metadata in documents[accounts]["accounts"].items()
        if metadata.get("currency")
    }
    for statement in documents[statements]:
        if statement["account"] in relevant:
            relevant[statement["account"]][statements].append(statement)

    # Preserve the first blocking transaction in document and row order. Keep
    # whole rows for the equity checks, once even for multiple matching postings.
    for path, rows in documents.items():
        if path.name == "forecast.json" or is_expense_year(path):
            for row in rows:
                for account in {p["account"] for p in row["postings"]}:
                    if account in relevant:
                        relevant[account].setdefault(path, []).append(row)
    return {
        account: account_details(settings, account, documents=subset)
        for account, subset in relevant.items()
    }


def account_details(settings, account, *, documents):
    from decimal import Decimal
    from store import entries

    metadata = documents[settings.ledger / "data/accounts.json"]["accounts"].get(
        account
    )
    if not metadata or not metadata.get("currency"):
        raise ValueError(BALANCE_ACCOUNT_REQUIRED)
    editable, reason = can_change_currency(documents, settings.ledger, account)
    opening = (
        sum(
            (
                Decimal(p["amount"])
                for entry in entries(documents)
                for p in entry["postings"]
                if p["account"] == account and p["commodity"] == metadata["currency"]
            ),
            Decimal(0),
        )
        if editable
        else None
    )
    return dict(
        account=account,
        **metadata,
        currencyEditable=editable,
        reason=reason,
        openingBalance=format(opening, "f") if editable else None,
    )


@operation("settings")
def update_settings(
    settings,
    get_changes,
    result,
    description,
    operation_id=None,
    request_hash=None,
):
    from audit import stamp

    if operation_id and (
        not isinstance(operation_id, str)
        or not re.fullmatch(r"[0-9a-f]{32}", operation_id)
    ):
        raise ValueError("Invalid settings record identity")
    operation = operation_id or secrets.token_hex(16)
    key = request_hash or operation
    with writer(settings).session() as session:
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
        changes = get_changes(session)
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

    def changes(session):
        path = settings.ledger / "data/accounts.json"
        declared = session.documents("data/accounts.json")["data/accounts.json"]
        metadata = dict(
            kind=kind,
            currency=currency,
            label=name,
            aliases=[name.lower()],
            statement=None,
        )
        directive = (
            commodity_directive(currency)
            if currency not in commodities(declared)
            else None
        )
        plan = plan_setup(
            settings.ledger,
            "declare",
            {path: declared},
            session=session,
            account=account,
            metadata=metadata,
            directive=directive,
            mode="dashboard",
        )
        return documents_at(settings.ledger, plan)

    identity = key = None
    if intake is not None:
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
    from ledger_writer import receipt_result

    if not re.fullmatch(r"[0-9a-f]{32}", identity):
        raise ValueError("Invalid settings record identity")
    with writer(settings).session() as session:
        for row in session.store.receipts(identity):
            if (
                row["kind"] == "format3"
                and "start" in row["result"]
                and "accounts" in row["result"]
            ):
                return session.committed(receipt_result(row))
    return None
