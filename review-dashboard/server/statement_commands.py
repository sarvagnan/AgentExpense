"""Project checked reader facts and save one statement plan under the lock."""

from filecmp import cmp
from functools import cache
from pathlib import Path
import secrets
from unicodedata import normalize

from add_edit_commands import relative_documents
from audit import event, records
from reconcile_statement import foreign_mismatch, reconciliation_path
from rules_commands import ledger_facts
from statement_readers import movement_start
from store import commodities, currency_codes, empty_entry, entries, new_id, validate
from transactions import reserve_evidence_path


def file_version(path):
    try:
        return repr(
            (
                path.resolve(),
                *[
                    (s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
                    for s in (path.lstat(), path.stat())
                ],
            )
        )
    except FileNotFoundError:
        return "missing"


def matched_id(item):
    choice = item["decision"]
    if choice and choice["action"] == "match":
        return choice.get("entry_id")
    if choice and choice["action"] == "conversion" and choice.get("entry_id"):
        return choice["entry_id"]
    return item["entry_id"] if not choice or choice["action"] == "conversion" else None


def confirms_pending(session):
    from statement_rules import MATCH_RULE_VERSION

    return session["plan"].get("match_rule_version") == MATCH_RULE_VERSION


def prior_bank_members(documents, root, account):
    return {
        member["entry-id"]
        for statement in documents[root / "data/card-statements.json"]
        if statement["account"] == account
        for member in (statement.get("members") or [])
        if member["entry-id"]
    }


def confirmation_refusal(entry, item, accounts, currency, prior_members):
    from review import unresolved_category, wait_target

    if foreign_mismatch(entry, item["row"], currency):
        return "The foreign amount differs from the entry."
    if item.get("tiebreak") and (item.get("decision") or {}).get("action") != "match":
        return "Other entries matched equally well."
    if any(unresolved_category(p["account"], accounts) for p in entry["postings"]):
        return "A category still needs to be chosen."
    if wait_target(entry["notes"]) == "receipt":
        return "Waiting for a receipt."
    if entry["id"] in prior_members:
        return "This entry was matched on an earlier statement."
    return None


def conversion_facts(item, entry, account, bank):
    from statement_rules import conversion_allocation

    choice = item["decision"]
    if (
        item["rule"] != "foreign_currency"
        or (choice or {}).get("action") != "conversion"
        and (bank or choice)
    ):
        return item
    if entry is None:
        return item
    try:
        currency, old, shares = conversion_allocation(entry, item["row"], account)
    except ValueError as error:
        return {**item, "entry_id": entry["id"], "conversion": {"error": str(error)}}
    return {
        **item,
        "entry_id": entry["id"],
        "conversion": {
            "shares": shares,
            "prior_amount": f"{abs(old):.2f}",
            "currency": currency,
        },
    }


def statement_target(root, ledger, end, name, upload):
    """Where Apply files a statement: `(target in the export, draft file, already filed)`.

    A file in the period's folder with the statement's bytes is used again, whether it is
    filed or was only put there. Another file with its name leaves it a free name."""
    export, live = (base / "Bills" / end for base in (root, ledger))
    # A PDF is filed as its readable copy; the owner may have filed the file they uploaded.
    drafts = [upload, upload.with_name("original" + upload.suffix)]
    pdf = Path(name).suffix.lower() == ".pdf"

    def citable(path):
        # A statement needs a plain extension, and a PDF exactly this one.
        kind = path.suffix[1:]
        return kind == "pdf" if pdf else kind.isascii() and kind.isalnum()

    def same_file(folder):
        for path in sorted(folder.glob("*"), key=lambda path: path.name != name):
            if citable(path) and path.is_file() and not path.is_symlink():
                for draft in drafts:
                    if draft.is_file() and cmp(path, draft, shallow=False):
                        return path, draft
        return None

    if found := same_file(export):
        return *found, True
    if found := same_file(live):
        return export / found[0].name, found[1], False
    used = {
        normalize("NFC", str(export / path.name).casefold()) for path in live.glob("*")
    }
    chosen = Path(name)
    suffix = ".pdf" if pdf else chosen.suffix
    target = reserve_evidence_path(export, chosen.stem, suffix, used)
    return target, upload, False


def apply_plan(tx, documents, *, account, upload):
    from ledger_manifest import read_manifest
    from rules_service import ignored_entries, not_counted, skipped_facts

    root, session, writer = tx.root, tx.draft, tx.writer
    statement, checklist = session["statement"], session["plan"]["items"]
    bank = statement.get("kind") == "bank"
    metadata = documents[root / "data/accounts.json"]["accounts"][account]
    currency = metadata["currency"]
    label = metadata.get("label") or account.split(":")[-1]
    end = statement["periodEnd"]
    name = session["original_name"]
    target = root / "Bills" / end / name
    if not target.resolve().is_relative_to((root / "Bills").resolve()) or not (
        root / "Bills"
    ).resolve().is_relative_to(root.resolve()):
        raise ValueError("Evidence directory escapes Bills")
    # Under the lock: the folder can change while the owner decides the rows.
    target, upload, filed = statement_target(root, writer.ledger, end, name, upload)
    reconciliation = reconciliation_path(root, end, account, metadata)
    if reconciliation.exists():
        raise ValueError("This reconciliation file already exists")
    tx.pin_targets(target, reconciliation, filed=filed)
    source = str(target.relative_to(root))
    reconciliation_name = str(reconciliation.relative_to(root))
    # The root is an export; the upload stays in the ledger's draft workspace.
    upload_name = str(upload.relative_to(writer.ledger))

    @cache
    def audit_snapshot():
        return records(root)

    def context():
        record = event("statement")
        opening = not any(
            p["account"] == account for e in entries(documents) for p in e["postings"]
        ) and not any(
            s["account"] == account
            for s in documents[root / "data/card-statements.json"]
        )
        used = {e["id"] for e in entries(documents)}
        ids = [new_id(used)] if opening else []
        used.update(
            e["id"]
            for rows in documents.values()
            if isinstance(rows, list)
            for e in rows
            if "id" in e
        )
        new = sum(
            not matched_id(i)
            and not (
                bank
                and (
                    i["rule"] == "pre_start"
                    or i["rule"] == "overlap"
                    and (i["decision"] or {}).get("action") == "pending"
                )
            )
            for i in checklist
        )
        ids.extend(new_id(used) for _ in range(new + (2 if bank else 1)))
        bills = sum(
            rule["bill"] is not None for rule in documents[root / "data/forecast.json"]
        )
        return dict(
            time=record["time"],
            audit_id=record["id"],
            operation_id=session["id"],
            actor="user",
            new_ids={
                "entry": ids,
                "bill_audit": [secrets.token_hex(16) for _ in range(min(new, bills))],
            },
        )

    def snapshot():
        actual = entries(documents)
        by_id = {e["id"]: e for e in actual}
        prepared = []
        allow_confirmation = confirms_pending(session)
        accounts = documents[root / "data/accounts.json"]["accounts"]
        prior_members = prior_bank_members(documents, root, account) if bank else ()
        for item in checklist:
            entry = by_id.get(matched_id(item))
            facts = conversion_facts(item, entry, account, bank)
            if allow_confirmation and entry and entry["status"] == "pending":
                facts = dict(
                    facts,
                    confirmation_refusal=confirmation_refusal(
                        entry, item, accounts, currency, prior_members
                    ),
                )
            prepared.append(facts)
        forms = [
            dict(
                description=i["row"]["description"],
                postings=(i["postings"] or [])
                + (
                    [{"account": i["decision"].get("account")}] if i["decision"] else []
                ),
            )
            for i in checklist
        ]
        lines = audit_snapshot()
        dismissed = not_counted(root, documents, actual, lines)
        payment = ledger_facts(root, documents, actual, dismissed, *forms)
        state = dict(
            statement=statement,
            checklist=prepared,
            allow_confirmation=allow_confirmation,
            counts=session["plan"]["counts"],
            decisions=session["decisions"],
            extraction=session["extraction"],
            runs=session["runs"],
            account=account,
            currency=currency,
            label=label,
            original_name=session["original_name"],
            upload=upload_name,
            source=source,
            filed=filed,
            reconciliation=reconciliation_name,
            opening_day=movement_start(statement, read_manifest(root).get("startDate")),
            entry_template=empty_entry(root),
            known_commodities=sorted(
                commodities(documents[root / "data/accounts.json"])
            ),
            currencies=sorted(currency_codes()),
            learn_mapping=bool(session.get("learn_mapping")),
            ignored=sorted(ignored_entries(lines)),
            dismissed=payment["dismissed"],
            payment_words=payment["words"],
            points=payment["points"],
            skipped=skipped_facts(lines, entries(documents)),
        )
        return dict(
            versions=writer.versions("ledger"),
            documents=relative_documents(root, documents),
            statements=state,
        )

    def checked(plan):
        """Check the final documents before anything is written."""
        planned_documents = {
            root / path: value for path, value in plan["documents"].items()
        }
        result = plan["receipt"]["result"]
        planned_documents.pop(reconciliation)
        if not bank:
            check_card_additions(root, planned_documents, result)
        else:
            validate(planned_documents, root)

    from agentexpense_core import WriteConflict

    try:
        return writer.plan(
            "statements",
            "apply",
            snapshot,
            context,
            key=tx.key,
            checks=(lambda _: tx.check_inputs(), checked),
        )()
    except WriteConflict as error:
        raise tx.stale() from error


def check_card_additions(root, proposed, result):
    """Check each new row and the combined effect on the ledger."""
    from add_entry import check_entry_facts, check_proposed_store

    validate(proposed, root)
    first, count = result["changed"], result["added"]
    added = set(result["entry_ids"][first : first + count])
    for entry in entries(proposed):
        if entry["id"] in added:
            check_entry_facts(
                entry, root, proposed, planned_evidence=(result["source"],)
            )
    check_proposed_store(root, proposed)
