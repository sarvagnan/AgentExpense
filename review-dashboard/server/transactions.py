"""Check an answer or a form and save it as one ledger addition."""

from __future__ import annotations

from contextlib import nullcontext
from copy import deepcopy
from decimal import Decimal
import json
import re
from hashlib import file_digest
import shutil
import sys
from subprocess import CalledProcessError
import unicodedata

from draft_time import saved_local
from settings import APPLICATION
import save_timing

sys.path.insert(0, str(APPLICATION / "scripts/ledger"))
from confirmed_balances import BalanceRefusal
from store import (
    commodities as declared_symbols,
    empty_entry,
    load,
    posting,
    points_codes,
)
from ledger_manifest import read_manifest
from strict_check import account_problem
import account_metadata
from account_metadata import infer_kind, is_balance_sheet
from write_plan import WriteInputs

sys.path.insert(0, str(APPLICATION / "scripts/receipts"))
from compress_images import CompressionError, compress


class AccountError(ValueError):
    """An account decision requires a person rather than a repair retry."""

    def __init__(self, message, *, field=None):
        super().__init__(message)
        self.field = field


class ProposalError(ValueError):
    """An agent can correct this error; infrastructure errors must not be retried."""

    def __init__(self, message, *, field=None):
        self.field = field
        text = str(message)
        if "cost must be in a different commodity" in text:
            text = "A cost uses a different currency from its posting. For the same currency, remove the cost."
        elif "total cost needs a non-zero amount" in text:
            text = "A posting with a total cost needs an amount other than zero."
        elif "Value error, " in text:
            text = text.split("Value error, ", 1)[1].split(" [type=", 1)[0]
        elif any(
            raw in text
            for raw in (
                "validation error",
                "input_value=",
                "https://errors.pydantic",
                "String should match pattern",
            )
        ):
            text = "Please check the entry’s accounts, dates and amounts, then check the entry again."
        super().__init__(text)


def command_failure(exc):
    """One line for a failed command: what ran, its status and its last error line."""
    output = (
        exc.stderr
        if isinstance(exc.stderr, str) and exc.stderr.strip()
        else exc.output
        if isinstance(exc.output, str)
        else ""
    )
    last = output.strip().splitlines()[-1] if output and output.strip() else "no output"
    command = exc.cmd if isinstance(exc.cmd, (list, tuple)) else [str(exc.cmd)]
    name = " ".join(
        str(part)
        for part in command
        if str(part) not in ("--config", "snapshot.max-new-file-size=0")
    )
    return f"{name} exited {exc.returncode}: {last}"


def reject_invisible(
    value, field="answer", *, allow="", text_fields=(), strict_lines=False
):
    from audit import reject_invisible as check_text

    check_text(
        value,
        field,
        error=ProposalError,
        allow=allow,
        text_fields=text_fields,
        strict_lines=strict_lines,
    )


def to_store(answer, root, file_count, *, documents=None):
    """The format 2 entry an answer or form describes, with the declarations it needs and its new accounts."""
    from answers import check_text, entry_extensions

    answer = deepcopy(answer)
    check_text(answer, error=ProposalError)
    if len(answer["attachment-names"]) != file_count:
        raise ProposalError("attachment-names must have one name per attachment")
    a = answer["entry"]
    entry = empty_entry(
        root,
        date=a["date"],
        status=a["status"],
        description=a["description"],
        references=a["references"],
        classification=a["classification"],
        **{"original-amount": a["original-amount"]},
        extensions=entry_extensions(root, a.get("extensions")),
        notes=[line for note in a["notes"] for line in note.split("\n")],
        postings=[
            posting(
                p["account"],
                p["amount"],
                p["commodity"],
                cost={**p["cost"], "per": "total"} if p["cost"] else None,
            )
            for p in a["postings"]
        ],
    )
    documents = load(root) if documents is None else documents
    declared = documents[root / "data/accounts.json"]
    existing = set(declared["accounts"])
    new = sorted(set(answer["new-accounts"]) - existing)
    for account in new:
        problem = account_problem(account)
        if (
            not all(part.strip() == part and part for part in account.split(":"))
            or problem
        ):
            index = next(
                (i for i, p in enumerate(entry["postings"]) if p["account"] == account),
                None,
            )
            raise AccountError(
                f"Invalid new account: {account}"
                + (f" ({problem})" if problem else ""),
                field=f"entry.postings.{index}.account" if index is not None else None,
            )
    accounts = dict(declared["accounts"])
    for account in new:
        metadata = account_metadata.empty(account)
        if is_balance_sheet(account):
            explicit = answer.get("account-metadata", {}).get(account)
            kind = explicit.get("kind") if explicit else infer_kind(account)
            if kind is None:
                raise AccountError(
                    f"Cannot infer kind for new account: {account}; choose a conventional account or declare its metadata in Accounts",
                    field=f"account-metadata.{account}.kind",
                )
            currencies = {
                p["commodity"] for p in entry["postings"] if p["account"] == account
            }
            metadata = {
                **metadata,
                "kind": kind,
                "currency": explicit["currency"]
                if explicit
                else next(iter(currencies))
                if len(currencies) == 1
                else (documents.get(root / "ledger.json") or read_manifest(root))[
                    "defaultCurrency"
                ],
            }
        accounts[account] = metadata
    points = points_codes(accounts)
    payments = [
        p
        for p in entry["postings"]
        if accounts.get(p["account"], {}).get("currency")
        and Decimal(p["amount"]) < 0
        and (p["commodity"] not in points or p["cost"])
    ]
    funding = next(
        (
            p
            for p in payments
            if accounts[p["account"]].get("kind")
            not in ("investment", "person", "points")
        ),
        payments[0] if payments else None,
    )
    if funding:
        redeemed = funding["commodity"] in points
        currency = (
            funding["cost"]["commodity"]
            if redeemed
            else accounts[funding["account"]]["currency"]
        )
        value = funding["cost"]["amount"] if redeemed else funding["amount"]
        if (entry["original-amount"] or {}).get("commodity") == currency:
            if Decimal(entry["original-amount"]["amount"]) == abs(Decimal(value)):
                entry["original-amount"] = None
            else:
                raise ProposalError(
                    f"original-amount must differ from the paying account currency {currency}"
                )
        for index, p in enumerate(entry["postings"]):
            if (
                p["account"].startswith("Expenses:")
                and p["commodity"] not in points
                and p["commodity"] != currency
            ):
                if (
                    not p["cost"]
                    or p["cost"]["commodity"] != currency
                    or Decimal(p["cost"]["amount"]) <= 0
                ):
                    raise ProposalError(
                        f"Expense in {p['commodity']} on {funding['account']} ({currency}) needs the amount charged or a rate as a cost in {currency}; ask the user when neither is known",
                        field=f"entry.postings.{index}.cost"
                        + (".commodity" if p["cost"] else ""),
                    )
    unknown = sorted({p["account"] for p in entry["postings"]} - set(accounts))
    if unknown:
        raise AccountError("Declare the proposed accounts: " + ", ".join(unknown))
    supported = json.loads((APPLICATION / "schema/currencies.json").read_text())
    for index, p in enumerate(entry["postings"]):
        unit_holding = (
            accounts[p["account"]].get("kind") == "investment"
            and p["commodity"] not in supported
        )
        expected = accounts[p["account"]].get("currency")
        if expected and expected != p["commodity"] and not unit_holding:
            raise AccountError(
                "The posting must use its account currency "
                + expected
                + ": "
                + p["account"],
                field=f"entry.postings.{index}.commodity",
            )
    commodities = list(declared["commodities"])
    registered = declared_symbols(declared)
    for posting_ in entry["postings"]:
        for code in (posting_["commodity"], (posting_["cost"] or {}).get("commodity")):
            if (code in supported or code in points) and code not in registered:
                commodities.append(code)
                registered.add(code)
    return entry, {**declared, "accounts": accounts, "commodities": commodities}, new


def check(entry, declarations, root, *, documents=None):
    # Pure in-memory preview; evidence has not been filed. The final locked gate
    # checks its actual paths, audit and membership before a commit can exist.
    from store import new_id
    from replacements import check_documents

    documents = load(root) if documents is None else dict(documents)
    documents[root / "data/accounts.json"] = declarations
    used = {
        row["id"]
        for values in documents.values()
        if isinstance(values, list)
        for row in values
    }
    candidate = {**entry, "id": new_id(used), "evidence": []}
    path = root / "data/expenses" / f"{entry['date'][:4]}.json"
    rows = documents[path] = list(documents.get(path, []))
    index = next(
        (i for i, row in enumerate(rows) if row["date"] > entry["date"]), len(rows)
    )
    rows.insert(index, candidate)
    try:
        if manifest := documents.get(root / "ledger.json"):
            check_documents(documents, root, candidate=candidate, manifest=manifest)
        else:
            check_documents(documents, root, candidate=candidate)
    except BalanceRefusal:
        raise
    except (ValueError, TypeError, KeyError) as exc:
        raise ProposalError(str(exc)) from exc
    return candidate, documents


def safe_name(name):
    name = re.sub(
        r"[^\w-]+", "-", unicodedata.normalize("NFKC", name), flags=re.UNICODE
    )
    return name.strip("-_")[:140] or "Evidence"


def evidence_paths(answer, draft, root):
    folder = root / "Bills" / answer["entry"]["date"]
    if (
        (root / "Bills").is_symlink()
        or folder.is_symlink()
        or not folder.resolve().is_relative_to((root / "Bills").resolve())
    ):
        raise ValueError("Evidence directory escapes Bills")
    paths, used = [], set()
    for base, file in zip(answer["attachment-names"], draft["files"]):
        name, suffix = safe_name(base), file["extension"]
        target = folder / (name + suffix)
        number = 2
        while target.exists() or target.is_symlink() or target in used:
            target = folder / f"{name}-{number}{suffix}"
            number += 1
        used.add(target)
        paths.append(target)
    return paths


def file_evidence(source, target, *, expected_hash=None):
    with save_timing.step("evidence"):
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        if expected_hash is not None:
            from drafts import PAYMENT_FILES_CHANGED

            with target.open("rb") as handle:
                if file_digest(handle, "sha256").hexdigest() != expected_hash:
                    raise ValueError(PAYMENT_FILES_CHANGED)
        timing = nullcontext()
        if target.suffix.lower() in (".jpg", ".jpeg", ".png"):
            size = target.stat().st_size
            size_class = (
                "small"
                if size < 256 * 1024
                else "medium"
                if size < 4 * 1024**2
                else "large"
            )
            timing = save_timing.step("compression_" + size_class)
        with timing:
            try:
                compress(target)
            except (CompressionError, CalledProcessError):
                pass  # The copied original is already in place.


def payment_value(posting, *, points=False):
    """Return a payment leg's signed amount and money code for display."""
    amount = Decimal(posting["amount"])
    if not points:
        return posting["commodity"], amount
    cost = posting["cost"]
    value = Decimal(cost["amount"]) * (abs(amount) if cost["per"] == "unit" else 1)
    return cost["commodity"], -value if amount < 0 else value


def payment_details(entry, accounts=None):
    # Allocation/category credits are never payment legs. Refunds and repayments
    # with no outflow name the incoming balance-sheet account once.
    kind = lambda p: (
        accounts.get(p["account"], {}).get("kind")
        if accounts is not None
        else infer_kind(p["account"])
    )
    balance = [
        p
        for p in entry["postings"]
        if is_balance_sheet(p["account"])
        and (
            kind(p) in ("bank", "card", "cash", "wallet", "loan")
            or kind(p) == "points"
            and p["cost"]
        )
    ]
    postings = [p for p in balance if Decimal(p["amount"]) < 0]
    if not postings:
        postings = [p for p in balance if Decimal(p["amount"]) > 0]
    totals = {}
    for p in postings:
        code, amount = payment_value(p, points=kind(p) == "points")
        totals[code] = totals.get(code, Decimal(0)) + abs(amount)
    accounts_used = postings or [p for p in entry["postings"] if kind(p) == "points"]
    return totals, list(dict.fromkeys(p["account"] for p in accounts_used))


def payment(entry, accounts=None):
    totals, accounts_used = payment_details(entry, accounts)
    return {
        "total": ", ".join(f"{value} {code}" for code, value in totals.items()),
        "payment_account": ", ".join(accounts_used),
    }


class Transaction:
    def __init__(self, settings, drafts, draft):
        self.settings, self.drafts, self.draft = settings, drafts, draft
        self.root = settings.ledger
        self.upload_inputs = None
        self.payment_uploads = {}

    def pin_uploads(self, paths):
        from setup_writes import file_versions

        if paths and self.upload_inputs is None:
            self.upload_inputs = WriteInputs(lambda: file_versions(paths))

    def pin_payment_uploads(self, drafts, draft):
        from add_intake import validate_payment_files
        from drafts import PAYMENT_FILES_CHANGED

        paths = drafts.payment_paths(draft)
        self.pin_uploads(list(paths.values()))
        hashes = draft.get("payment_attachments")
        if hashes is None:
            hashes = validate_payment_files(self.settings, drafts, draft)
        else:
            drafts.check_payment_files(draft)
        if self.upload_inputs:
            self.upload_inputs.check(PAYMENT_FILES_CHANGED)
        self.payment_uploads = {
            path: hashes[file_id] for file_id, path in paths.items()
        }

    def file_upload(self, source, target):
        if source in self.payment_uploads:
            file_evidence(source, target, expected_hash=self.payment_uploads[source])
        else:
            file_evidence(source, target)

    def check_inputs(self):
        if self.upload_inputs:
            self.upload_inputs.check()

    def preview_stamp(self):
        from format3_store import revision

        return revision(self.root)

    def prepared_add(
        self, answer, *, person, documents=None, stamp=None, consume=False
    ):
        """Transfer one preview to the worker only if its locked inputs still match."""
        from proposal_consent import proposal_hash

        if consume:
            self.pin_add_uploads()
        if stamp is None and documents is None:
            stamp = self.preview_stamp()
        key = (stamp, proposal_hash(answer), person, self.draft["files"])
        with self.drafts.mutex:
            cached = self.drafts.prepared_adds.pop(self.draft["id"], None)
        if stamp is not None and cached and cached[0] == key:
            prepared = cached[1]
        else:
            prepared = self.prepare(answer, person=person, documents=documents)
        if not consume and stamp is not None and stamp == self.preview_stamp():
            with self.drafts.mutex:
                self.drafts.prepared_adds[self.draft["id"]] = (key, prepared)
                while len(self.drafts.prepared_adds) > 8:
                    self.drafts.prepared_adds.popitem(last=False)
        return prepared

    def pin_add_uploads(self):
        if self.draft.get("usual_payment") or self.draft.get("selected_choice"):
            self.pin_payment_uploads(self.drafts, self.draft)
            return
        self.pin_uploads(
            [
                self.drafts.folder(self.draft["id"]) / "files" / file["name"]
                for file in self.draft["files"]
            ]
        )

    def prepare(self, answer, *, person=None, check_source=None, documents=None):
        """Pure preview: schema, conversion, declarations, the JSON strict check in scratch.

        Caller holds the draft mutex when retaining the result. Apply checks it
        under the ledger lock; consent binds the complete wire proposal. ``person`` says
        whether ``answer`` is the person's own form (the hand form, a correction or a
        receipt reading) rather than the agent's answer; by default, whether the person
        finished the draft. Agent answers are always checked with the answer model.
        """
        with save_timing.step("prepare"):
            return self._prepare(
                answer,
                bool(self.draft.get("finished_by")) if person is None else person,
                check_source,
                documents,
            )

    def _prepare(self, answer, form, check_source, documents):
        from answers import AnswerError, check as check_answer
        from proposal_consent import proposal_hash
        from answers import person_amounts

        if not form and "account-metadata" in answer:
            raise AccountError("New account metadata belongs to the hand form")
        # The person's whole amounts are written as decimals; the consent hash stays on what they sent.
        checked = person_amounts(answer) if form else answer
        try:
            check_answer(checked, self.root, form=form)
        except AnswerError as exc:
            raise ProposalError(str(exc), field=exc.field) from None
        if checked["status"] != "ready" or not checked["entry"]:
            raise ProposalError("A complete ready entry is required")
        if documents is None:
            from read_cache import committed_inputs

            documents = committed_inputs(self.root)[1]
        entry, declarations, new = to_store(
            checked, self.root, len(self.draft["files"]), documents=documents
        )
        accounts_path = self.root / "data/accounts.json"
        existing = documents[accounts_path]["accounts"]
        declarations_changed = declarations != documents[accounts_path]
        if self.draft.get("correction"):
            from corrections import prepare_replacement, safe_evidence

            replacement = prepare_replacement(
                self.settings,
                self.draft,
                entry,
                declarations,
                documents=documents,
                check_source=check_source or safe_evidence,
            )
        else:
            entry, documents = check(
                entry, declarations, self.root, documents=documents
            )
            replacement = None
        roots = {a.split(":")[0] for a in existing}
        return dict(
            entry=entry,
            declarations=declarations,
            new_accounts=new,
            accounts_requiring_consent=[
                a
                for a in new
                if a.split(":")[0] not in roots
                or declarations["accounts"][a].get("kind") == "points"
            ],
            proposal_hash=proposal_hash(answer),
            documents=documents,
            declarations_changed=declarations_changed,
            replacement=replacement,
        )

    def apply(self, answer, session, *, person=None, prepared=None):
        if self.draft.get("correction"):
            raise ValueError(
                "Save this form through the correction service to keep the entry identity"
            )
        from rules_service import policy

        policy(self.settings)
        if self.upload_inputs is None:
            self.pin_add_uploads()
        prepared = (
            prepared if prepared is not None else self.prepare(answer, person=person)
        )
        entry, declarations, new = (
            prepared["entry"],
            prepared["declarations"],
            prepared["new_accounts"],
        )
        documents = prepared["documents"]
        required = (
            new
            if self.draft.get("finished_by")
            else prepared["accounts_requiring_consent"]
        )
        consent = self.draft.get("account_consent")
        from add_edit_commands import copy_facts, relative_documents
        from proposal_consent import proposal_hash
        from write_plan import WriteRefusal

        command = dict(
            proposal_hash=proposal_hash(answer),
            prepared_hash=prepared["proposal_hash"],
            new_accounts=new,
            required_accounts=required,
            consent=consent,
        )
        usual = self.draft.get("usual_payment")

        def context():
            return dict(
                time=audit_record["time"],
                audit_id=audit_record["id"],
                operation_id=self.draft["id"],
                actor="user" if usual or self.draft.get("finished_by") else "agent",
                saved_local=saved_local(self.draft),
                client_time=audit_record["client_time"],
                client_zone=audit_record["client_zone"],
            )

        if required and (
            not consent
            or consent["proposal_hash"] != prepared["proposal_hash"]
            or set(required) - set(consent["accounts"])
        ):
            raise AccountError(
                "Approve the exact proposal before creating these accounts"
            )
        if answer["entry"].get("original-amount") and not entry["original-amount"]:
            notes = (
                self.draft["runs"][-1].setdefault("normalisations", [])
                if self.draft["runs"]
                else self.draft.setdefault("normalisations", [])
            )
            note = "Dropped original-amount equal to the payment in the paying account currency"
            if note not in notes:
                notes.append(note)
        targets = evidence_paths(answer, self.draft, self.root)
        entry["evidence"] = [str(p.relative_to(self.root)) for p in targets]
        from outcomes import draft_event
        from read_cache import committed_inputs

        audit_lines = committed_inputs(self.root, paths=[], audit=True)[2]
        audit_record = draft_event(self.draft, "added")
        from rules_service import addition_effects

        expense_path = self.root / "data/expenses" / (entry["date"][:4] + ".json")
        changes = {expense_path: documents[expense_path]}
        if prepared["declarations_changed"]:
            changes[self.root / "data/accounts.json"] = declarations
        identity = entry["id"]
        with save_timing.step("rules"):
            recurring = addition_effects(
                self.root,
                identity,
                self.draft,
                documents=documents,
                lines=audit_lines,
                billing_period=answer.get("billing-period") if targets else None,
                update_rule=prepared.get("update_rule", False),
                persist=False,
            )
        if recurring["rule_changes"]:
            changes[self.root / "data/forecast.json"] = documents[
                self.root / "data/forecast.json"
            ]
        copies = [
            (self.drafts.folder(self.draft["id"]) / "files" / file["name"], target)
            for file, target in zip(self.draft["files"], targets)
        ]

        def bill_event(files):
            from audit import event
            from rules_service import digest

            return event(
                "rule",
                rule_action="bill-paid",
                rule_id=recurring["rule"]["id"],
                request_id=self.draft["id"],
                request_hash=digest(
                    dict(draft=self.draft["id"], bill=recurring["paid_bill"])
                ),
                rule_changes=recurring["rule_changes"],
                bill=recurring["paid_bill"],
                text=self.draft["text"],
                files=files,
                doubts=audit_record["doubts"],
                entry_id=identity,
            )

        bill = bill_event(None) if recurring.get("paid_bill") else None

        def state():
            return {
                "add": dict(
                    entry=entry,
                    audit=audit_record,
                    payment=payment(entry, declarations["accounts"]),
                    copies=copy_facts(self.root, copies),
                    declarations_changed=prepared["declarations_changed"],
                    questions=[
                        q
                        for q in self.draft["questions"]
                        if q.get("answer") is not None
                    ],
                    doubts=answer["doubts"],
                    model=(self.draft.get("runs") or [{}])[-1].get(
                        "model", self.settings.model
                    ),
                    effort=(self.draft.get("runs") or [{}])[-1].get(
                        "effort", self.settings.effort
                    ),
                    recurring=dict(result=recurring, bill_event=bill),
                )
            }

        def plan_documents():
            return {
                **changes,
                expense_path: [
                    row for row in changes[expense_path] if row["id"] != identity
                ],
            }

        with session.stage(
            self.draft["id"], copies, self.file_upload, self.check_inputs
        ) as staged:
            copies = staged
            try:
                planned = session.plan(
                    "add_edit",
                    {"add": command},
                    lambda: dict(
                        versions=session.versions("ledger"),
                        documents=relative_documents(self.root, plan_documents()),
                        add_edit=state(),
                    ),
                    context,
                    key=self.draft["id"],
                )
            except WriteRefusal as refusal:
                raise ProposalError(str(refusal)) from None
            return planned()
