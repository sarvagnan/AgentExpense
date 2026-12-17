"""Checked, locked ledger additions with a durable rollback journal."""

from __future__ import annotations

from copy import deepcopy
import base64
from datetime import date
from decimal import Decimal
import json
import logging
import os
from pathlib import Path
import re
from hashlib import file_digest
import shutil
import subprocess
import sys
import tempfile
import unicodedata

from draft_time import saved_local
from settings import APPLICATION
import save_timing

sys.path.insert(0, str(APPLICATION / "scripts/ledger"))
from confirmed_balances import BalanceRefusal
from store import (
    activated,
    commodities as declared_symbols,
    copy_settings,
    dump,
    empty_entry,
    load,
    posting,
    store_paths,
    points_codes,
)
from ledger_manifest import read_manifest
from strict_check import account_problem
import account_metadata
from account_metadata import infer_kind, is_balance_sheet
from ledger_lock import LedgerBusy, ledger_lock, LOCK_FD_ENV
from node_toolchain import node_environment
from dashboard_data import check_source
from write_format2 import WriteInputs

sys.path.insert(0, str(APPLICATION / "scripts/receipts"))
from compress_images import compress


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


def jj(root, *args):
    from store import require_jj_history

    require_jj_history(root)
    # PDF evidence may exceed jj's default 1 MiB limit. Snapshot it, and
    # detect unrelated large files when checking for a clean working copy.
    with save_timing.step("jj"):
        return subprocess.check_output(
            ["jj", "--config", "snapshot.max-new-file-size=0", "-R", str(root), *args],
            cwd=root,
            text=True,
            stderr=subprocess.PIPE,
        ).strip()


_REAL_JJ = jj
_OP_ID_RE = re.compile(r"^[0-9a-f]{32,256}$")
_SIDECAR_MIN_BYTES = 16 * 1024


def _fast_op_id(root):
    if jj is not _REAL_JJ:
        return None
    from store import require_jj_history

    require_jj_history(root)
    jj_dir = root / ".jj"
    op_heads = jj_dir / "repo/op_heads/heads"
    if jj_dir.is_symlink() or not op_heads.is_dir():
        return None
    try:
        heads = os.listdir(op_heads)
    except OSError:
        return None
    if len(heads) == 1 and _OP_ID_RE.match(heads[0]):
        return heads[0]
    return None


def clean(root):
    return check_baseline(root, not jj(root, "diff", "--summary"))


def check_baseline(root, result):
    if result:
        with save_timing.step("baseline"):
            from save_service import get

            if service := get(root):
                service.before()
    return result


def working_copy(root):
    from write_commands import working_copy as read

    return read(root, jj)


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
        if target.suffix.lower() in (".jpg", ".jpeg", ".png"):
            size = target.stat().st_size
            size_class = (
                "small"
                if size < 256 * 1024
                else "medium"
                if size < 4 * 1024**2
                else "large"
            )
            with save_timing.step("compression_" + size_class):
                compress(target)
        else:
            compress(target)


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


def message_for(settings, draft, entry, new, answer, *, accounts=None):
    quote = lambda text: json.dumps(text, ensure_ascii=False)
    paid = payment(
        entry,
        load(settings.ledger)[settings.ledger / "data/accounts.json"]["accounts"]
        if accounts is None
        else accounts,
    )
    author = (draft.get("runs") or [{}])[-1]
    lines = [
        f"Add {entry['description']} via dashboard",
        "",
        f"Typed: {quote(draft['text'])}",
        f"Saved: {saved_local(draft)}",
        f"Total: {paid['total'] or ('none' if paid['payment_account'] else '')}, {paid['payment_account']}",
        "Evidence: " + ", ".join(entry["evidence"]),
    ]
    lines += [
        f"Asked: {quote(q['question'])} Answered: {quote(q['answer'])}"
        for q in draft["questions"]
        if q.get("answer") is not None
    ]
    # Escape line breaks so review metadata always remains one physical line.
    one_line = lambda text: text.replace("\n", "\\n").replace("\r", "\\r")
    lines += [
        "Agent doubts: " + (one_line("; ".join(answer["doubts"])) or "none"),
        "New accounts: " + (", ".join(new) or "none"),
        f"Draft: {draft['id']}",
        (
            "Added-by: user (usual payment, rule "
            + draft["usual_payment"]["rule_id"]
            + ")"
            if draft.get("usual_payment")
            else "Added-by: user (finished by hand: "
            + one_line(draft["finished_by"]["reason"])
            + ")"
            if draft.get("finished_by")
            else f"Added-by: dashboard agent ({author.get('model', settings.model)}, {author.get('effort', settings.effort)})"
        ),
    ]
    return "\n".join(lines)


class Transaction:
    def __init__(self, settings, drafts, draft, *, journal=None):
        self.settings, self.drafts, self.draft = settings, drafts, draft
        self.root = settings.ledger
        self.journal = journal or drafts.folder(draft["id"]) / "transaction.json"
        self.marker = "Draft: " + draft["id"]
        self.data_candidate = None
        self.baseline = None
        self.inputs = None
        self.upload_inputs = None
        self.payment_uploads = {}

    def clean(self, *, on_main=False):
        from write_commands import pin_ledger

        self.baseline = working_copy(self.root)
        ready = self.baseline["empty"] and (
            not on_main or self.baseline["parents"] == [self.baseline["main"]]
        )
        self.upload_inputs = None
        self.payment_uploads = {}
        self.inputs = pin_ledger(self.root, self.baseline) if ready else None
        return check_baseline(self.root, ready)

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
        if self.inputs:
            self.inputs.check()
        if self.upload_inputs:
            self.upload_inputs.check()

    def save_journal(self, journal):
        tmp = self.journal.with_suffix(".tmp")
        with tmp.open("w") as handle:
            json.dump(journal, handle)
            handle.flush()
            os.fsync(handle.fileno())
        tmp.replace(self.journal)

    def _read_backup(self, original):
        if "backup" in original:
            return (self.journal.parent / original["backup"]).read_bytes()
        return base64.b64decode(original["bytes"])

    def _cleanup_backups(self, journal=None):
        parent = self.journal.parent
        if not parent.is_dir():
            return
        prefix = f"{self.journal.stem}.bak."
        if isinstance(journal, dict) and isinstance(journal.get("files"), dict):
            for original in journal["files"].values():
                if isinstance(original, dict) and isinstance(
                    backup := original.get("backup"), str
                ):
                    if (
                        backup
                        and Path(backup).name == backup
                        and backup.startswith(prefix)
                    ):
                        (parent / backup).unlink(missing_ok=True)
        for path in parent.iterdir():
            if path.name.startswith(prefix):
                path.unlink(missing_ok=True)

    def snapshot(self, targets, *, persist=True, before_write=None, inline_paths=()):
        with save_timing.step("snapshot"):
            return self._snapshot(
                targets,
                persist=persist,
                before_write=before_write,
                inline_paths=inline_paths,
            )

    def _snapshot(self, targets, *, persist, before_write=None, inline_paths=()):
        for path in targets:
            if path.is_symlink():
                raise ValueError(f"Refusing to replace symlink: {path}")
        if persist:
            self.check_inputs()
        if before_write:
            before_write()
        inline = set(inline_paths)
        files = {}
        directories = set()
        sidecars = []
        try:
            for index, path in enumerate(targets):
                if path.is_symlink():
                    raise ValueError(f"Refusing to replace symlink: {path}")
                info = path.stat() if path.exists() else None
                rel = str(path.relative_to(self.root))
                if info is None:
                    files[rel] = None
                elif info.st_size >= _SIDECAR_MIN_BYTES and path not in inline:
                    self.journal.parent.mkdir(parents=True, exist_ok=True)
                    sidecar = self.journal.parent / f"{self.journal.stem}.bak.{index}"
                    shutil.copyfile(path, sidecar)
                    with sidecar.open("r+b") as handle:
                        os.fsync(handle.fileno())
                    sidecars.append(sidecar)
                    files[rel] = {
                        "backup": sidecar.name,
                        "mode": info.st_mode & 0o7777,
                        "atime": info.st_atime_ns,
                        "mtime": info.st_mtime_ns,
                    }
                else:
                    files[rel] = {
                        "bytes": base64.b64encode(path.read_bytes()).decode(),
                        "mode": info.st_mode & 0o7777,
                        "atime": info.st_atime_ns,
                        "mtime": info.st_mtime_ns,
                    }
                parent = path.parent
                while not parent.exists():
                    directories.add(str(parent.relative_to(self.root)))
                    parent = parent.parent
            identity = self.baseline or working_copy(self.root)
            operation = _fast_op_id(self.root) or jj(
                self.root, "op", "log", "--limit", "1", "--no-graph", "-T", "id"
            )
            journal = {
                "files": files,
                "directories": sorted(directories),
                "operation": operation,
                "parent": identity["parents"][0],
                "change_id": identity["change_id"],
                "result": None,
            }
            from save_service import get

            if service := get(self.root):
                service.rollback_operation = journal["operation"]
                service.checkpoint = service.index
            if persist:
                self.save_journal(journal)
            from audit import reset_appends

            reset_appends(self.root, journal["operation"])
            return journal
        except BaseException:
            for sidecar in sidecars:
                sidecar.unlink(missing_ok=True)
            raise

    def rollback(self, journal):
        from commit import rollback_commit

        if not rollback_commit(self.root, journal["operation"]):
            from audit_changes import read_jj

            previous = read_jj(
                self.root,
                "--at-op=" + journal["operation"],
                "log",
                "-r",
                "main",
                "--no-graph",
                "-T",
                "commit_id",
            ).strip()
            jj(
                self.root,
                "bookmark",
                "set",
                "main",
                "-r",
                previous,
                "--allow-backwards",
            )
            rollback_commit(self.root, journal["operation"])
        for rel, original in journal["files"].items():
            path = self.root / rel
            if original is None:
                path.unlink(missing_ok=True)
            else:
                if "backup" in original:
                    shutil.copyfile(self.journal.parent / original["backup"], path)
                else:
                    path.write_bytes(base64.b64decode(original["bytes"]))
                os.chmod(path, original["mode"])
                os.utime(path, ns=(original["atime"], original["mtime"]))
        for rel in sorted(journal["directories"], key=len, reverse=True):
            path = self.root / rel
            if path.is_dir() and not any(path.iterdir()):
                path.rmdir()
        jj(self.root, "status")
        from save_service import get
        from data_refresh import get as data_job

        if service := get(self.root):
            service.rolled_back()
        if data := data_job(self.root):
            data.rolled_back()
        self.journal.unlink()
        self._cleanup_backups()

    def recover(self, *, defer_cleanup=False):
        if not self.journal.exists():
            return None
        # A durable receipt only needs journal cleanup.
        if defer_cleanup and (result := self.draft.get("committed_result")):
            self.finish_saved()
            return result
        journal = json.loads(self.journal.read_text())
        revision = (
            "description(substring:" + json.dumps(self.marker) + ") & ancestors(@)"
        )
        committed = jj(
            self.root, "log", "-r", revision, "--no-graph", "-T", 'commit_id ++ "\n"'
        ).splitlines()
        if journal["result"] and committed:
            result = {**journal["result"], "commit_id": committed[0]}
            self.save_result(result)
            if defer_cleanup:
                self.finish_saved()
            else:
                self._cleanup_backups(journal)
                self.journal.unlink()
            return result
        parent = jj(self.root, "log", "-r", "@-", "--no-graph", "-T", "commit_id")
        changed = jj(self.root, "diff", "--name-only").splitlines()
        if parent != journal["parent"] or set(changed) - journal["files"].keys():
            raise RuntimeError(
                "Interrupted transaction has later human changes; preserve transaction.json and reconcile manually"
            )
        self.rollback(journal)
        return None

    def recover_audit(self, main):
        """Roll back append-only work after verifying that its bytes are still ours."""
        journal = json.loads(self.journal.read_text())
        refusal = "Interrupted weekly review has conflicting ledger edits. Preserve transaction.json and reconcile manually."
        from audit_changes import identity

        working = identity(self.root, "@")
        parent = identity(self.root, "@-")
        if (
            main != journal["parent"]
            or (
                working["change_id"] != journal["change_id"]
                and parent["change_id"] != journal["change_id"]
            )
            or set(
                jj(
                    self.root, "diff", "--from", main, "--to", "@", "--name-only"
                ).splitlines()
            )
            - journal["files"].keys()
        ):
            raise RuntimeError(refusal)
        for rel, original in journal["files"].items():
            path = self.root / rel
            if rel in journal.get("audit_files", {}):
                from check_store import check_review_file

                if path.exists() or path.is_symlink():
                    check_review_file(self.root, journal["audit_files"][rel])
                continue
            before = self._read_backup(original) if original else b""
            suffix = journal.get("audit_suffix", {}).get(rel, "").encode()
            actual = (
                path.read_bytes() if path.is_file() and not path.is_symlink() else b""
            )
            if (
                path.is_symlink()
                or not actual.startswith(before)
                or not suffix.startswith(actual[len(before) :])
            ):
                raise RuntimeError(refusal)
        self.rollback(journal)

    def publish_audit(self, additions, message, lock_fd, *, uploads=None, lines=None):
        from audit import append, audit_path, line_bytes, records

        uploads = uploads or {}
        suffix = {}
        for row in additions:
            path = str(audit_path(self.root, row).relative_to(self.root))
            suffix[path] = suffix.get(path, "") + line_bytes(row).decode("ascii")
        files = {
            f["path"]: f for row in additions for f in row.get("message_evidence", [])
        }
        targets = [self.root / name for name in files]
        if files.keys() != uploads.keys() or any(
            t.exists()
            or any(
                p.is_symlink() for p in [t, *t.parents] if p.is_relative_to(self.root)
            )
            for t in targets
        ):
            raise ValueError("Unsafe review evidence destination")
        if self.baseline is None and not self.clean():
            raise RuntimeError("Working copy changed before the audit append")
        assert self.baseline is not None
        journal = self.snapshot(
            [self.root / path for path in suffix.keys() | files.keys()], persist=False
        )
        try:
            before = {
                self.root / rel: self._read_backup(original) if original else None
                for rel, original in journal["files"].items()
                if rel in suffix
            }
            # Pin the journal and append prefixes to the same clean revision.
            current_revision = working_copy(self.root)
            if any(
                current_revision[key] != self.baseline[key]
                for key in ("commit", "main")
            ) or any(
                path.is_symlink()
                or (path.read_bytes() if path.exists() else None) != data
                for path, data in before.items()
            ):
                raise RuntimeError("Working copy changed before the audit append")
            self.check_inputs()
            journal["audit_suffix"] = suffix
            journal["audit_files"] = files
            self.save_journal(journal)
        except BaseException:
            self._cleanup_backups()
            raise
        from audit_changes import identity

        directory = os.open(self.journal.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        try:
            staged = self.journal.with_suffix(".upload")
            for name, source in uploads.items():
                target = self.root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with staged.open("wb") as output, source.open("rb") as stream:
                    shutil.copyfileobj(stream, output)
                    output.flush()
                    os.fsync(output.fileno())
                staged.replace(target)
            current = records(self.root) if lines is None else lines
            for row in additions:
                append(self.root, row, lines=current)
            commit = self.verified_commit(
                lock_fd,
                message,
                audit_only=True,
                snapshot=self.baseline,
                audit_before=before,
            )
        except Exception:
            self.recover_audit(identity(self.root, "main")["commit"])
            raise
        finally:
            if uploads:
                staged.unlink(missing_ok=True)
        self.finish_commit()
        return commit, [row["id"] for row in additions]

    def verified_commit(self, lock_fd, message, **audit_options):
        """Caller owns lock and rollback snapshot; strict verification is mandatory."""
        env = {
            **os.environ,
            "LEDGER_DIR": str(self.root),
            LOCK_FD_ENV: str(lock_fd),
            "EXPENSES_COMMIT_MESSAGE": message,
        }
        completed = save_timing.make_commit(
            self.settings.application, env, lock_fd, **audit_options
        )
        if completed.returncode:
            raise RuntimeError(
                "Ledger commit failed verification: "
                + (completed.stdout + completed.stderr)[-5000:]
            )
        self.data_candidate = getattr(completed, "data_candidate", None)
        return completed.stdout.strip()

    def finish_commit(self, completed=None):
        """Remove the recovery journal only after persisting the success receipt."""
        self._cleanup_backups()
        self.journal.unlink()
        from data_refresh import get

        if job := get(self.root):
            job.activate(getattr(completed, "data_candidate", self.data_candidate))

    def save_result(self, result):
        self.draft["committed_result"] = result
        try:
            self.drafts.put(self.draft)
        except BaseException:
            self.draft.pop("committed_result", None)
            raise

    def finish_saved(self, completed=None):
        candidate = getattr(completed, "data_candidate", self.data_candidate)
        try:
            self._cleanup_backups()
            self.journal.unlink(missing_ok=True)
        except OSError:
            if candidate is not None:
                self.drafts.cleanup_candidates[self.draft["id"]] = candidate
            logging.getLogger(__name__).warning(
                "Saved transaction journal cleanup deferred", exc_info=True
            )
            return
        retry_candidate = self.drafts.cleanup_candidates.pop(self.draft["id"], None)
        from data_refresh import get

        if job := get(self.root):
            job.activate(candidate or retry_candidate)

    def preview_stamp(self):
        from store import file_signature, store_signature

        if activated(self.root):
            from format3_store import revision

            return revision(self.root)
        prices = self.root / "data/prices/mutual-funds.prices"
        try:
            return (
                store_signature(self.root),
                file_signature(
                    [
                        APPLICATION / "schema/currencies.json",
                        *([prices] if prices.exists() else []),
                    ]
                ),
            )
        except OSError:
            return None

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
            if activated(self.root):
                from read_cache import committed_inputs

                documents = committed_inputs(self.root)[1]
            else:
                from store import load_readonly

                documents = dict(load_readonly(self.root))
                forecast_path = self.root / "data/forecast.json"
                if forecast_path in documents:
                    documents[forecast_path] = deepcopy(documents[forecast_path])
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

    def publish(
        self,
        documents,
        record,
        result,
        lock_fd,
        message,
        *,
        copies=(),
        moves=(),
        removals=(),
        audit_lines=None,
        checked_changes=None,
        before_write=None,
    ):
        """Publish a replacement/merge through the same checked recovery boundary."""
        from audit import append, audit_path
        from replacements import check_documents

        if checked_changes is None:
            with save_timing.step("prepare"):
                check_documents(documents, self.root)
            paths = [*store_paths(self.root), *documents]
        else:
            documents = checked_changes
            paths = list(documents)
        paths += [self.root / "expense_ledger.ledger", audit_path(self.root, record)]
        paths += (
            [p for pair in moves for p in pair]
            + [target for source, target in copies]
            + list(removals)
        )
        journal = self.snapshot(list(dict.fromkeys(paths)), before_write=before_write)
        try:
            for source, target in copies:
                file_evidence(source, target)
            for source, target in moves:
                target.parent.mkdir(parents=True, exist_ok=True)
                source.rename(target)
            for path in removals:
                path.unlink()
            for path, value in documents.items():
                dump(path, value)
            append(self.root, record, lines=audit_lines)
            journal["result"] = result
            self.save_journal(journal)
            result["commit_id"] = self.verified_commit(lock_fd, message)
            self.draft["committed_result"] = result
            self.drafts.put(self.draft)
            self.finish_commit()
            return result
        except BaseException:
            self.rollback(journal)
            raise

    def apply(self, answer, lock_fd, *, person=None, prepared=None, session=None):
        if self.draft.get("correction"):
            raise ValueError(
                "Save this form through the correction service to keep the entry identity"
            )
        if session is None and self.inputs is None and not self.clean():
            raise LedgerBusy("Waiting for a clean ledger before adding this entry")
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
        from add_edit_commands import copy_facts, evidence_for, plan_save
        from proposal_consent import proposal_hash
        from write_format2 import WriteRefusal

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
            if not usual and session is None:
                try:
                    # Consent is checked before evidence or rule effects are prepared.
                    plan_save(
                        self,
                        {"add": command},
                        lambda: dict(
                            time="",
                            audit_id="",
                            operation_id=self.draft["id"],
                            actor="user",
                        ),
                    )
                except WriteRefusal as refusal:
                    if refusal.code == "account_consent":
                        raise AccountError(str(refusal)) from None
                    raise ProposalError(str(refusal)) from None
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
        from audit import records

        if session:
            from read_cache import committed_inputs

            audit_lines = committed_inputs(self.root, paths=[], audit=True)[2]
        else:
            audit_lines = records(self.root)
        audit_record = draft_event(self.draft, "added")
        from rules_commands import core_enabled
        from rules_service import addition_effects

        rust_rules = core_enabled()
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

        # A wheel built before the rule planner still supports the W1 saves.
        if session:
            from add_edit_commands import relative_documents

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
        if not usual or rust_rules:
            try:
                planned = plan_save(
                    self,
                    {"add": command},
                    context,
                    state=state,
                    documents=plan_documents,
                )
            except WriteRefusal as refusal:
                raise ProposalError(str(refusal)) from None
            if planned:

                def publish(plan):
                    planned_copies, _ = evidence_for(self.root, plan)
                    return self.publish_add(
                        {
                            self.root / path: value
                            for path, value in plan["documents"].items()
                        },
                        planned_copies,
                        plan["audit"],
                        audit_lines,
                        lock_fd,
                        plan["receipt"]["result"],
                        plan["message"],
                    )

                return planned(publish)

        result = dict(
            outcome="ready",
            entry_id=identity,
            description=entry["description"],
            new_accounts=new,
            sources=entry["evidence"],
            **payment(entry, declarations["accounts"]),
        )
        if recurring["rule"] or recurring["resume_rules"]:
            result.update(
                recurring,
                weekly_review_note="The weekly review will look at this payment.",
            )
            result["audit_id"] = audit_record["id"]
            audit_record["rule_changes"] = recurring["rule_changes"]
        if usual:
            audit_record["usual_payment"] = deepcopy(usual)
            result["usual_payment"] = deepcopy(usual)
        audit_record["entry_id"] = identity
        audit_record["files"] = [
            dict(
                original_name=f["original_name"],
                **(
                    {"filed_path": result["sources"][i]}
                    if i < len(result["sources"])
                    else {}
                ),
            )
            for i, f in enumerate(self.draft["files"])
        ]
        rows = [audit_record]
        if bill:
            bill["files"] = audit_record["files"]
            rows.append(bill)
        return self.publish_add(
            changes,
            copies,
            rows,
            audit_lines,
            lock_fd,
            result,
            message_for(
                self.settings,
                self.draft,
                entry,
                new,
                answer,
                accounts=declarations["accounts"],
            ),
        )

    def publish_add(
        self, changes, copies, planned_rows, audit_lines, lock_fd, result, message
    ):
        """Use the Add journal and one-way success receipt with either planner."""
        from audit import append, audit_path

        paths = [audit_path(self.root, row) for row in planned_rows]
        journal = self.snapshot(
            list(
                dict.fromkeys(
                    [
                        *paths,
                        *changes,
                        self.root / "expense_ledger.ledger",
                        *(target for _, target in copies),
                    ]
                )
            )
        )
        try:
            for source, target in copies:
                self.file_upload(source, target)
            for path, value in changes.items():
                dump(path, value)
            for row in planned_rows:
                append(self.root, row, lines=audit_lines)
            journal["result"] = result
            self.save_journal(journal)
            result["commit_id"] = self.verified_commit(lock_fd, message)
            # Persist the receipt before the journal is removed.
            self.save_result(result)
        except BaseException:
            self.rollback(journal)
            raise
        self.finish_saved()
        return result


def refresh(settings, result):
    from data_refresh import get

    if job := get(settings.ledger):
        return job.result(result)
    with save_timing.step("data"):
        return _refresh(settings, result)


def _refresh(settings, result):
    try:
        check_source(settings.dashboard_data, settings.ledger)
        env = node_environment(settings.application)
        env.update(
            LEDGER_DIR=str(settings.ledger.resolve()),
            DASHBOARD_DATA_DIR=str(settings.dashboard_data),
        )
        run = subprocess.run(
            ["npm", "--prefix", "review-dashboard", "run", "data"],
            cwd=settings.application,
            env=env,
            text=True,
            capture_output=True,
            timeout=120,
        )
        if run.returncode:
            raise RuntimeError((run.stdout + run.stderr)[-3000:])
        result["data_stale"] = False
    except Exception as exc:
        result.update(data_stale=True, refresh_error=str(exc))
    return result
