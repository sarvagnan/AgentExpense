"""Durable statement sessions and one checked, rollback-capable ledger change."""

from contextlib import contextmanager, suppress
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import io
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
from pypdf import PdfReader, PdfWriter
import agent_timeouts
from agent import now
from draft_time import client_context, ensure_context
from settings import APPLICATION
from transactions import Transaction, jj, refresh
from write_format2 import WriteInputs
from ledger_lock import ledger_lock, LOCK_FD_ENV
from ledger_writer import StoreBusy
from save_progress import observe_lock
from store import (
    commodities,
    load,
    entries,
    dump,
    empty_entry,
    new_id,
    posting as store_posting,
    read_bytes,
    store_paths,
)
from add_entry import check_entry
from audit import event, append, audit_path, records

sys.path.insert(0, str(APPLICATION / "scripts/statements"))
from statement_pdf import (
    extract_text,
    recognised,
    card_identifier,
    printed_currency,
    account_currency,
)
from statement_rules import MATCH_RULE_VERSION, plan, convert, saved_choices
from statement_commands import (
    confirmation_summary,
    confirm_match,
    confirms_pending,
    matched_id,
)
from first_run import is_fresh
from reconcile_statement import select_account, reconciliation_path
from statement_readers import (
    Registry,
    RowDateError,
    check_statement,
    signed,
    money_text,
    continuity_entries,
    movement_start,
)
from ledger_manifest import activated, read_manifest

# What a checklist reads on format 3; audit-only saves and prices leave it current, as on format 2.
CHECKLIST_DOMAINS = ("accounts", "entries", "rules", "statements")


class _ReplanSession(dict):
    """Private working copy: reader publications are deferred until replanning ends."""


def fingerprint(root):
    """The ledger a checklist was built from: format 2's store files, or format 3's incarnation and
    the change numbers of the checklist domains."""
    if activated(root):
        from ledger_writer import store

        versions = store(root).snapshot([])[0]
        return sha256(
            json.dumps([versions[d] for d in CHECKLIST_DOMAINS]).encode()
        ).hexdigest()
    return sha256(
        b"".join(
            str(p.relative_to(root)).encode() + b"\0" + read_bytes(p)
            for p in [root / "ledger.json", *store_paths(root)]
        )
    ).hexdigest()


def apply_key(session):
    """Format 3 finds an Apply again by its session and generation."""
    return sha256(
        json.dumps([session["id"], session.get("generation", 0)]).encode()
    ).hexdigest()


def checklist_revision(session):
    if "plan" not in session:
        return None
    return sha256(
        json.dumps(
            [session.get("fingerprint"), session["plan"]], sort_keys=True
        ).encode()
    ).hexdigest()


def statement_opening(documents, root, statement):
    """A first statement can establish an unused account's printed starting balance.

    This proposal lives only in the session until the user explicitly applies it.
    Existing activity must have its original opening/statement chain.
    """
    account = statement["account"]
    if any(p["account"] == account for e in entries(documents) for p in e["postings"]):
        return None
    if any(
        s["account"] == account for s in documents[root / "data/card-statements.json"]
    ):
        return None
    currency = statement["currency"]
    balance = (
        Decimal(statement["openingBalance"])
        if statement.get("kind") == "bank"
        else -Decimal(statement["previousBalance"])
    )
    opening_date = movement_start(statement, read_manifest(root).get("startDate"))
    if statement.get("kind") == "bank":
        balance += sum(
            (signed(r) for r in statement["rows"] if r["date"] < opening_date),
            Decimal(0),
        )
    path = root / "data/expenses" / f"{opening_date[:4]}.json"
    used = {e["id"] for e in entries(documents)}
    row = empty_entry(
        root,
        id=new_id(used),
        date=opening_date,
        status="confirmed",
        description="Statement starting balance",
        postings=[
            store_posting(
                account,
                money_text(balance),
                currency,
                assertion=dict(amount=money_text(balance), commodity=currency),
            ),
            store_posting("Equity:Opening Balances", money_text(-balance), currency),
        ],
    )
    documents[root / "data/accounts.json"]["accounts"].setdefault(
        "Equity:Opening Balances", {}
    )
    documents.setdefault(path, []).append(row)
    return row


def still_allowed(choices, fresh, declared, statement_account):
    """The saved choices a fresh checklist still offers, keyed by row serial.

    A row the current ledger now settles by itself drops its choice unless the
    choice was that same match. A match or conversion must still be one of the
    row's candidates; an account must still be declared."""
    rows = {item["row"]["serial"]: item for item in fresh["items"]}
    kept = {}
    for serial, old in choices.items():
        item, choice = rows.get(serial), old["decision"]
        if not item:
            continue
        if not item["needs_user"]:
            if (
                choice["action"] == "match"
                and choice.get("entry_id") == item["entry_id"]
            ):
                kept[serial] = dict(item, decision=choice)
            continue
        action = choice["action"]
        if action in ("match", "conversion"):
            allowed = {
                c["entryId"]
                for c in item["candidates"]
                if bool(c.get("conversion")) == (action == "conversion")
            }
            ok = choice.get("entry_id") in allowed
        elif action == "account":
            account = choice.get("account")
            ok = (
                account in declared
                and account != statement_account
                and not account.startswith("Equity:")
            )
        else:
            ok = action == "pending"
        if ok:
            kept[serial] = dict(item, decision=choice)
    return kept


class StaleChecklist(ValueError):
    pass


RECOVERY_HOURS = 24


def write_unlocked_pdf(reader, destination):
    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as handle:
        pending = Path(handle.name)
        try:
            writer.write(handle)
            handle.close()
            pending.replace(destination)
        finally:
            pending.unlink(missing_ok=True)


class Statements:
    def __init__(self, settings):
        self.settings = settings
        self.root = settings.ledger / "drafts/statements"
        self._view = threading.local()
        self.root.mkdir(parents=True, exist_ok=True)
        # Server order: ledger lock → drafts.mutex → statements.mutex. Never
        # acquire the ledger lock or drafts.mutex while holding this mutex.
        self.mutex = threading.RLock()
        # The worker's test: True when an agent reading must move to its agent lane.
        self.defer_agent = None
        self.changed = threading.Condition(self.mutex)
        self.save_progress = None
        self.in_flight = set()
        self.discard_pending = set()
        self.cleanup_candidates = {}

    @property
    def ledger(self):
        """Where documents are read: the ledger, or the export `committed` pinned for this thread."""
        return getattr(self._view, "root", None) or self.settings.ledger

    @contextmanager
    def committed(self, *, fresh=False):
        """Format 3 reads a pinned export; its checklist pin is taken first, so never newer.

        An inner use keeps the outer export, unless it asks for a fresh one."""
        outer = getattr(self._view, "root", None), getattr(self._view, "pin", None)
        if (outer[0] and not fresh) or not activated(self.settings.ledger):
            yield
            return
        from format3_store import pinned_export

        pin = fingerprint(self.settings.ledger)
        with pinned_export(self.settings.ledger) as export:
            self._view.root, self._view.pin = export, pin
            try:
                yield
            finally:
                self._view.root, self._view.pin = outer

    def current_fingerprint(self):
        return getattr(self._view, "pin", None) or fingerprint(self.settings.ledger)

    def documents(self, *paths):
        """Committed documents keyed by ledger path (format 3 reads the store)."""
        if not activated(self.settings.ledger):
            return load(self.ledger)
        from read_cache import committed_inputs

        return committed_inputs(self.settings.ledger, list(paths) or None)[1]

    @contextmanager
    def locked(self):
        """Apply's ledger lock; format 3 takes it in the seam's session."""
        if not activated(self.settings.ledger):
            with ledger_lock(self.settings.ledger) as fd:
                yield fd, None
            return
        from format3_server import after_commit
        from ledger_writer import LedgerWriter

        writer = LedgerWriter(
            self.settings.ledger, post_commit=(after_commit(self.settings),)
        )
        with writer.session() as session:
            yield session.fd, session

    def folder(self, identity):
        if not re.fullmatch("[a-f0-9]{32}", identity):
            raise FileNotFoundError("Unknown statement session")
        path = self.root / identity
        if path.is_symlink():
            raise FileNotFoundError("Invalid statement session")
        return path

    def put(self, session, *, force=False):
        if isinstance(session, _ReplanSession):
            return
        with self.mutex:
            folder = self.folder(session["id"])
            folder.mkdir(exist_ok=True)
            current = folder / "session.json"
            if current.exists() and not force:
                prior = json.loads(current.read_text())
                if (
                    prior.get("generation", 0) != session.get("generation", 0)
                    or prior.get("cancelled")
                    and not session.get("cancelled")
                ):
                    return
                # A reader may finish after a handover extension. Preserve its
                # recovery metadata rather than replacing it with an old snapshot.
                if prior.get("handover_until", "") > session.get("handover_until", ""):
                    session["handover_until"] = prior["handover_until"]
                    session["handover_draft"] = prior["handover_draft"]
            session["updated_at"] = now()
            if "plan" in session:
                session["checklist_revision"] = checklist_revision(session)
            else:
                session.pop("checklist_revision", None)
            temporary = folder / "session.tmp"
            with temporary.open("w") as handle:
                json.dump(
                    session, handle, ensure_ascii=False, allow_nan=False, indent=2
                )
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(folder / "session.json")
            self.changed.notify_all()
            if self.save_progress:
                self.save_progress.notify("statements/" + session["id"])

    def get(self, identity, *, include_discarded=False):
        with self.mutex:
            session = json.loads((self.folder(identity) / "session.json").read_text())
            if session.get("discarded_until") and not include_discarded:
                raise FileNotFoundError("Discarded statement session")
            if "plan" in session and "checklist_revision" not in session:
                session["checklist_revision"] = checklist_revision(session)
            if (session.get("result") or {}).get("commit_id"):
                from data_refresh import get

                if job := get(self.settings.ledger):
                    session["result"] = job.result(session["result"])
            return ensure_context(session)

    def all(self):
        with self.mutex:
            return [json.loads(p.read_text()) for p in self.root.glob("*/session.json")]

    def needs_replan(self, session):
        """A pending checklist made under an older matching rule or over an older ledger.

        The ledger comparison uses a cached fingerprint keyed by file metadata; it only
        decides whether to rebuild. Rebuilding and Apply compare the real fingerprint."""
        if not (
            session["state"] in ("found", "review", "failed")
            and not session.get("discarded_until")
            and not session.get("apply_started")
            and not session.get("committed_result")
            and session.get("failure_reason") != "predates_filed"
            and "rows" in session.get("statement", {})
            and "items" in session.get("plan", {})
        ):
            return False
        if session["plan"].get("match_rule_version", 0) < MATCH_RULE_VERSION:
            return True
        try:
            current = self.cached_fingerprint()
        except OSError:
            return False
        return current != session.get("fingerprint") and current != session.get(
            "replan_kept"
        )

    def cached_fingerprint(self):
        if activated(self.settings.ledger):
            return fingerprint(self.settings.ledger)
        paths = [self.ledger / "ledger.json", *store_paths(self.ledger)]
        key = tuple(
            (str(p), st.st_ino, st.st_size, st.st_mtime_ns)
            for p in paths
            for st in [p.stat()]
        )
        cached = getattr(self, "_fingerprint", None)
        if not cached or cached[0] != key:
            self._fingerprint = cached = (key, fingerprint(self.ledger))
        return cached[1]

    def replan_pending(self, session, *, blocking=True):
        """Rebuild a pending checklist from its stored rows against the current ledger.

        Saved choices the current ledger still allows are kept; the others are reset
        and those rows are asked again. Apply still checks everything when it saves."""
        if not self.needs_replan(session):
            return session
        identity = session["id"]
        filed = None
        with (
            ledger_lock(self.settings.ledger, blocking=blocking),
            self.committed(),
            self.mutex,
        ):
            session = self.get(identity, include_discarded=True)
            if (
                not self.needs_replan(session)
                or (self.folder(identity) / "transaction.json").exists()
            ):
                return session
            current = self.current_fingerprint()
            changed = current != session.get("fingerprint")
            documents = load(self.ledger)
            statement = session["statement"]
            account = statement["account"]
            on_account = [
                f
                for f in documents[self.ledger / "data/card-statements.json"]
                if f["account"] == account
            ]
            filed = next(
                (f for f in on_account if f["end"] == statement["periodEnd"]), None
            )
            if filed:
                session.update(
                    state="already_filed",
                    filed=filed,
                    error=None,
                    failure_reason=None,
                    fingerprint=current,
                )
            elif on_account and statement["periodEnd"] <= max(
                f["end"] for f in on_account
            ):
                session.update(
                    state="failed",
                    failure_reason="predates_filed",
                    fingerprint=current,
                    error="This statement predates the latest filed statement. Resolve the missing history before applying it.",
                )
            elif session["plan"].get(
                "match_rule_version", 0
            ) >= MATCH_RULE_VERSION and is_fresh(self.ledger, documents):
                # Setup reads its files again itself when it imports them.
                session["replan_kept"] = current
            else:
                choices = saved_choices(session)
                try:
                    fresh = plan(documents, statement, self.ledger)
                    kept = still_allowed(
                        choices,
                        fresh,
                        documents[self.ledger / "data/accounts.json"]["accounts"],
                        account,
                    )
                    checklist = (
                        plan(documents, statement, self.ledger, fixed=kept)
                        if kept
                        else fresh
                    )
                    opening = statement_opening(documents, self.ledger, statement)
                except (KeyError, ValueError) as error:
                    # Only a fresh reading can plan it (for example a first-run file read
                    # before its account existed); keep the session as it is and do not
                    # try again until the ledger changes once more.
                    logging.getLogger(__name__).info(
                        "Pending statement checklist kept: %s", type(error).__name__
                    )
                    session["replan_kept"] = current
                    self.put(session)
                    return session
                session.pop("replan_kept", None)
                session.update(plan=checklist, fingerprint=current, opening=opening)
                for serial in sorted(set(choices) - set(kept)):
                    session["decisions"].append(
                        dict(
                            serial=serial,
                            time=now(),
                            action="reset",
                            by="ledger changed",
                        )
                    )
                if changed:
                    session["replanned"] = dict(
                        time=now(), reset=len(choices) - len(kept)
                    )
                if session.get("failure_reason") == "stale_checklist":
                    session.update(state="review", error=None, failure_reason=None)
            self.put(session)
        if filed:
            self.remove_files(session)
        return session

    def purge(self):
        with self.mutex:
            for s in self.all():
                completed = s["state"] in (
                    "applied",
                    "already_filed",
                ) and datetime.fromisoformat(
                    s.get("updated_at", s["created_at"])
                ) <= datetime.now(timezone.utc) - timedelta(hours=RECOVERY_HOURS)
                discarded = s.get("discarded_until") and datetime.fromisoformat(
                    s["discarded_until"]
                ) <= datetime.now(timezone.utc)
                if s.get("trashed_at") or s.get("audit_pending"):
                    continue
                if s["id"] not in self.in_flight and (completed or discarded):
                    folder = self.folder(s["id"])
                    if not (folder / "transaction.json").exists():
                        shutil.rmtree(folder)

    def create(
        self, data, original_name, upload_id=None, *, client_time=None, client_zone=None
    ):
        context = client_context(client_time, client_zone)
        name = Path((original_name or "Statement.pdf").replace("\\", "/")).name
        name = re.sub(r"[\x00-\x1f\x7f]", "", name)[:200]
        suffix = Path(name).suffix.lower()
        supported = {
            extension
            for reader in Registry(self.ledger).readers.values()
            for extension in reader.extensions
        }
        if suffix not in supported:
            raise ValueError(
                "Choose a supported statement file: PDF, CSV, XLSX or XLS."
            )
        locked = False
        if suffix == ".pdf":
            if not data.startswith(b"%PDF-"):
                raise ValueError(
                    "This PDF could not be opened. Choose a valid statement PDF."
                )
            try:
                reader = PdfReader(io.BytesIO(data))
                locked = reader.is_encrypted and not reader.decrypt("")
                if not locked and not len(reader.pages):
                    raise ValueError()
            except Exception:
                raise ValueError(
                    "This PDF could not be opened. Choose a valid statement PDF."
                ) from None
        session = dict(
            id=secrets.token_hex(16),
            state="locked" if locked else "reading",
            original_name=name,
            created_at=now(),
            queued_at=now(),
            decisions=[],
            result=None,
            error=None,
            waiting=None,
            runs=[],
            upload_id=upload_id,
            pdf_hash=sha256(data).hexdigest(),
            file_suffix=suffix,
            **context,
        )
        with self.mutex:
            if upload_id and self.upload_marker(upload_id).exists():
                raise ValueError(
                    "This upload was cancelled. Choose the file again to start a new upload."
                )
            self.put(session)
            (self.folder(session["id"]) / ("original" + suffix)).write_bytes(data)
            if suffix != ".pdf":
                (self.folder(session["id"]) / ("read" + suffix)).write_bytes(data)
            elif not locked:
                self.open_pdf(session, reader)
        return session

    def remove_files(self, session):
        folder = self.folder(session["id"])
        if (folder / "transaction.json").exists():
            return
        suffix = session.get("file_suffix", ".pdf")
        for prefix in ("original", "read"):
            (folder / (prefix + suffix)).unlink(missing_ok=True)

    def upload_marker(self, token):
        if not re.fullmatch("[a-f0-9]{32}", token):
            raise ValueError("Invalid upload token")
        folder = self.root / ".cancelled-uploads"
        folder.mkdir(exist_ok=True)
        return folder / token

    def cancel_upload(self, token):
        with self.mutex:
            self.upload_marker(token).touch()
            for s in self.all():
                if s.get("upload_id") == token and not s.get("discarded_until"):
                    self.discard(s["id"])

    def discard(self, identity):
        with self.mutex:
            s = self.get(identity)
            if (
                s.get("apply_started")
                or (self.folder(identity) / "transaction.json").exists()
                or s["state"] == "applying"
                and s.get("committed_result")
            ):
                raise ValueError(
                    "The checked apply has started. It will finish or roll back safely."
                )
            if s["state"] == "applying":
                s.update(state="review", waiting=None)
            s.update(
                cancelled=True,
                generation=s.get("generation", 0) + 1,
                discarded_until=(
                    datetime.now(timezone.utc) + timedelta(hours=RECOVERY_HOURS)
                ).isoformat(),
            )
            self.put(s, force=True)
            return s

    def restore(self, identity):
        with self.mutex:
            self.purge()
            s = self.get(identity, include_discarded=True)
            if not s.pop("discarded_until", None):
                raise ValueError("This session is not discarded.")
            s.update(cancelled=False, generation=s.get("generation", 0) + 1)
            self.put(s, force=True)
            return s

    def cancel_apply(self, identity):
        with self.mutex:
            s = self.get(identity)
            if (
                s["state"] != "applying"
                or s.get("apply_started")
                or (self.folder(identity) / "transaction.json").exists()
                or s.get("committed_result")
            ):
                raise ValueError(
                    "The checked apply has started or already finished. It cannot be cancelled."
                )
            s.update(
                state="review", waiting=None, generation=s.get("generation", 0) + 1
            )
            self.put(s, force=True)
            return s

    def open_pdf(self, session, reader):
        # A password never enters metadata, logs, responses, a subprocess or disk.
        write_unlocked_pdf(reader, self.folder(session["id"]) / "read.pdf")
        session.update(state="reading", queued_at=now(), error=None)
        self.put(session)

    def unlock(self, identity, password):
        with self.mutex:
            session = self.get(identity)
            if session["state"] != "locked":
                raise ValueError("This statement is not waiting for a password.")
            try:
                reader = PdfReader(self.folder(identity) / "original.pdf")
                if not reader.decrypt(password):
                    raise ValueError()
                self.open_pdf(session, reader)
            except Exception:
                raise ValueError(
                    "That password didn't open the file. Try again."
                ) from None
            return session

    def current_generation(self, session):
        try:
            latest = self.get(session["id"], include_discarded=True)
        except FileNotFoundError:
            return False
        return not latest.get("cancelled") and latest.get(
            "generation", 0
        ) == session.get("generation", 0)

    def read(self, session, *, cancel=None):
        with self.committed():
            self._read(session, cancel)

    def _read(self, session, cancel):
        if not self.current_generation(session):
            return
        suffix = session.get("file_suffix", ".pdf")
        path = self.folder(session["id"]) / ("read" + suffix)
        from statement_reading import safe_source

        safe_source(self.settings.ledger, path)
        registry = Registry(self.settings.ledger)
        metadata = load(self.ledger)[self.ledger / "data/accounts.json"]["accounts"]
        assigned = session.get("assigned_account")
        if assigned and session.get("reader_config"):
            config = deepcopy(session["reader_config"])
            expected = (metadata[assigned].get("statement") or {}).get("identifier")
            if expected:
                config["identifier"] = expected
            metadata[assigned] = {**metadata[assigned], "statement": config}
        if session.get("agent_requested"):
            return self.read_agent(session, cancel=cancel)
        if suffix == ".pdf" and (
            not assigned
            or (metadata[assigned].get("statement") or {}).get(
                "reader", "example-card-pdf"
            )
            == "example-card-pdf"
        ):
            # Keep the example PDF's identifier and mismatch behavior. Personal
            # PDF readers take precedence only when configured and recognised.
            configured = {
                (m.get("statement") or {}).get("reader") for m in metadata.values()
            }
            personal = [
                r
                for r in registry.readers.values()
                if not assigned
                and r.personal
                and r.id in configured
                and r.recognise(path)["confidence"] > 0
            ]
            if not personal:
                return self.read_card(session, cancel=cancel)
        documents = load(self.ledger)
        candidates = []
        for account, meta in metadata.items():
            config = meta.get("statement") or {}
            if not config.get("reader") or assigned and account != assigned:
                continue
            reader = registry.get(config["reader"])
            if suffix not in reader.extensions or meta.get("kind") not in reader.kinds:
                continue
            recognised_file = reader.recognise(path)
            if recognised_file["confidence"]:
                candidates.append((account, reader, recognised_file))
        if not candidates:
            if session.get("recognised_reader"):
                raise ValueError(
                    "The recognised reader needs a compatible account mapping; nothing was read by the agent"
                )
            return self.read_agent(session, cancel=cancel)
        if len(candidates) > 1:
            identified = []
            for candidate, candidate_reader, recognition in candidates:
                try:
                    parsed = candidate_reader.read(path, metadata[candidate])
                    printed = parsed.get("identifier", parsed.get("card_last4"))
                    printed_currency = parsed.get("currency")
                    if (
                        (
                            printed
                            and printed
                            == (metadata[candidate].get("statement") or {}).get(
                                "identifier"
                            )
                        )
                        or printed_currency
                    ) and (
                        not printed_currency
                        or printed_currency == metadata[candidate]["currency"]
                    ):
                        identified.append((candidate, candidate_reader, recognition))
                except (ValueError, KeyError, TypeError, OSError):
                    continue
            if len(identified) == 1:
                candidates = identified
        if len(candidates) != 1:
            session.update(
                state="account_needed",
                candidate_accounts=[a for a, _, _ in candidates],
                error="Choose the account for this statement.",
            )
            self.put(session)
            return
        account, reader, recognition = candidates[0]
        meta = metadata[account]
        statement = reader.read(path, meta)
        identifier = statement.get("identifier", statement.get("card_last4"))
        if identifier and (meta.get("statement") or {}).get("identifier") not in (
            None,
            identifier,
        ):
            raise ValueError(
                "The printed identifier does not match the selected account"
            )
        statement.update(
            account=account,
            accountLabel=meta.get("label") or account.split(":")[-1],
            accountAssigned=bool(assigned),
            readerConfig=deepcopy(meta["statement"]),
        )
        session.update(
            reader=reader.id,
            reader_name=reader.name,
            recognition=recognition,
            reader_config=deepcopy(meta["statement"]),
        )
        if statement.get("currency") and statement["currency"] != meta["currency"]:
            session.update(
                state="currency_mismatch",
                file_currency=statement["currency"],
                suggested_account=account,
                error="Choose an account in the statement currency before continuing.",
            )
            self.put(session)
            return
        self.finish_read(session, statement, account, documents, meta)

    def finish_read(self, session, statement, account, documents, meta):
        statements = documents[self.ledger / "data/card-statements.json"]
        filed = next(
            (
                s
                for s in statements
                if s["account"] == account and s["end"] == statement["periodEnd"]
            ),
            None,
        )
        if filed:
            session.update(state="already_filed", statement=statement, filed=filed)
            self.put(session)
            self.remove_files(session)
            return
        previous = [s for s in statements if s["account"] == account]
        previous = max(previous, key=lambda s: s["end"]) if previous else None
        if previous and statement["periodEnd"] <= previous["end"]:
            raise ValueError("This statement predates the latest filed statement.")
        start_date = read_manifest(self.ledger).get("startDate")
        effective, prior = continuity_entries(entries(documents), statement, start_date)
        opening = (
            dict(
                date=effective,
                balance=str(
                    sum(
                        (
                            Decimal(p["amount"])
                            for e in prior
                            for p in e["postings"]
                            if p["account"] == account
                        ),
                        Decimal(0),
                    )
                ),
            )
            if any(p["account"] == account for e in prior for p in e["postings"])
            else None
        )
        initial_checks = []
        previous_balance = (
            previous["closing-balance"]
            if previous and "closing-balance" in previous
            else money_text(-Decimal(previous["total-due"]))
            if previous
            else None
        )
        if statement.get("kind") != "bank":
            initial_checks = check_statement(
                statement,
                account=meta,
                previous=dict(balance=money_text(-Decimal(previous_balance)))
                if previous_balance is not None
                else None,
            )
            statement.update(
                kind="bank",
                sourceBalanceStyle="debt",
                openingBalance=money_text(-Decimal(statement["previousBalance"])),
                closingBalance=money_text(-Decimal(statement["totalDue"])),
                debits=statement["purchasesCharges"],
                credits=statement["paymentsCredits"],
            )
        tested = initial_checks + check_statement(
            statement,
            account=meta,
            previous=dict(end=previous["end"], balance=previous_balance)
            if previous
            else None,
            start_date=start_date,
            opening=opening,
        )
        if statement.get("kind") == "bank":
            statement.update(
                previousBalance=statement["openingBalance"],
                totalDue=statement["closingBalance"],
                purchasesCharges=statement["debits"],
                paymentsCredits=statement["credits"],
            )
        opening_entry = statement_opening(documents, self.ledger, statement)
        checklist = plan(documents, statement, self.ledger)
        session.update(
            state="found",
            statement=statement,
            checks=tested,
            extraction="agent" if session.get("agent_verified") else "reader",
            parser_error=None,
            opening=opening_entry,
            plan=checklist,
            fingerprint=self.current_fingerprint(),
        )
        duplicates = [
            other
            for other in self.all()
            if other["id"] != session["id"]
            and not other.get("discarded_until")
            and other["state"] in ("found", "review")
            and other.get("statement", {}).get("account") == account
            and other["statement"]["periodEnd"] == statement["periodEnd"]
        ]
        if duplicates:
            session["duplicate_of"] = min(duplicates, key=lambda s: s["created_at"])[
                "id"
            ]
        self.put(session)

    def read_agent(self, session, *, cancel=None):
        """Unknown formats use the same FIFO/pause, with no parser repair fallback."""
        import agent

        if session.get("no_agent"):
            raise ValueError(
                "This statement needs a new reading. Remove it and add the file again."
            )
        session["agent_requested"] = True
        from statement_reading import verify, learn_mapping

        documents = load(self.ledger)
        metadata = documents[self.ledger / "data/accounts.json"]["accounts"]
        account = session.get("assigned_account")
        candidates = [
            a for a, m in metadata.items() if m.get("kind") in ("bank", "card")
        ]
        if not account:
            session.update(
                state="account_needed",
                candidate_accounts=candidates,
                error="Choose the account before the agent reads this statement.",
            )
            self.put(session)
            return
        meta = metadata.get(account, {})
        if meta.get("kind") not in ("bank", "card"):
            raise ValueError("Choose a bank or card account for this statement")
        path = self.folder(session["id"]) / (
            "read" + session.get("file_suffix", ".pdf")
        )
        locale = meta.get("locale") or read_manifest(self.ledger).get("locale", "en")
        task = dict(
            statement_reading=dict(
                path=str(path), account=meta, locale=locale, currency_check=False
            )
        )
        source_hash = sha256(path.read_bytes()).hexdigest()
        saved = (
            session.get("agent_answer")
            if session.get("source_hash") == source_hash
            else None
        )
        if saved is not None:
            # The same file for another account: check the saved, cited answer
            # against the file again rather than asking the agent twice.
            import tempfile
            from statement_reading import extract

            with tempfile.TemporaryDirectory(
                dir=os.environ.get("EXPENSES_TEST_TMP", "/tmp"),
                prefix="expense-statement-reuse-",
            ) as temporary:
                task["_statement_source"] = extract(
                    path,
                    Path(temporary),
                    (meta.get("statement") or {}).get("options"),
                    render_images=False,
                )
            answer = saved
        else:
            if getattr(self, "agent_pause", None) and self.agent_pause.blocked():
                session.update(state="agent_waiting")
                self.put(session)
                return
            if self.defer_agent and self.defer_agent():
                self.put(session)  # agent_requested: the worker's agent lane reads it.
                return
            pause = getattr(self, "agent_pause", None)
            selected = (pause.select() or self.settings) if pause else self.settings
            session["reading_run"] = dict(
                start=now(),
                end=None,
                model=selected.model,
                effort=selected.effort,
                outcome=None,
                question=None,
                doubts=[],
                error=None,
                duration=None,
                usage={},
                lookups=[],
            )
            self.put(session)
            try:
                answer, record = agent.run(
                    selected, task, self.folder(session["id"]), cancel=cancel
                )
            except agent.AgentFailure as exc:
                session.pop("reading_run", None)
                session["runs"].append(exc.record)
                if cancel is not None and cancel.is_set():
                    agent_timeouts.reset(session)
                    session["runs"][-1].update(
                        outcome="interrupted", error="Server stopped during agent run"
                    )
                    session.update(state="reading")
                    self.put(session)
                    return
                if exc.kind == "timeout":
                    if agent_timeouts.failed(session, exc.kind):
                        session.update(
                            state="couldnt_read",
                            error=agent_timeouts.reason(
                                self.settings.timeout, statement=True
                            ),
                            failure_reason="timeout",
                        )
                        from outcomes import draft_event

                        snapshot = dict(
                            session,
                            text="",
                            saved_at=session["created_at"],
                            questions=[],
                            check_errors=[],
                            files=[dict(original_name=session["original_name"])],
                        )
                        session.setdefault("audit_pending", []).append(
                            draft_event(snapshot, "failed")
                        )
                    else:
                        session.update(state="reading")
                    self.put(session)
                    return
                agent_timeouts.reset(session)
                if exc.kind not in ("bad_answer", "invalid_schema") and pause:
                    pause.reject(exc)
                    session.update(state="agent_waiting")
                    self.put(session)
                    return
                self.put(session)
                raise ValueError(
                    "The agent could not verify this statement. " + str(exc)
                ) from None
            session.pop("reading_run", None)
            if not self.current_generation(session):
                return
            agent_timeouts.reset(session)
            if getattr(self, "agent_pause", None):
                self.agent_pause.success()
            session["runs"].append(record)
        statement = verify(
            answer, task["_statement_source"], meta, locale, currency_check=False
        )
        if statement.get("currency") and statement["currency"] != meta["currency"]:
            # Keep the checked reading; another account in the file's currency reuses it.
            session.update(
                state="currency_mismatch",
                file_currency=statement["currency"],
                suggested_account=account,
                agent_answer=answer,
                source_hash=source_hash,
                error="Choose an account in the statement currency before continuing.",
            )
            self.put(session)
            return
        # A model reading can outlast a cooperating CLI/price writer. Match a
        # fresh snapshot and bind its fingerprint under the same ledger lock;
        # never bless an old checklist with the new store's fingerprint.
        with ledger_lock(self.settings.ledger), self.committed(fresh=True):
            if not self.current_generation(session):
                return
            documents = load(self.ledger)
            current = documents[self.ledger / "data/accounts.json"]["accounts"].get(
                account
            )
            current_locale = (current or {}).get("locale") or read_manifest(
                self.ledger
            ).get("locale", "en")
            if current != meta or current_locale != locale:
                raise ValueError(
                    "The statement account or locale changed during the reading. Read this file again before continuing."
                )
            mapping = learn_mapping(
                answer, task["_statement_source"], statement, current, locale
            )
            statement.update(
                account=account,
                accountLabel=current.get("label") or account.split(":")[-1],
                accountAssigned=True,
            )
            session.update(
                agent_requested=True,
                agent_verified=True,
                agent_answer=answer,
                source_hash=sha256(path.read_bytes()).hexdigest(),
                learning=mapping,
                learn_mapping=False,
                reader="agent",
                reader_name="the agent",
            )
            self.finish_read(session, statement, account, documents, current)

    def learn(self, identity, enabled):
        with self.mutex:
            session = self.get(identity)
            if (
                session["state"] not in ("found", "review")
                or not session.get("agent_verified")
                or not session.get("learning")
            ):
                raise ValueError("This statement has no verified reusable mapping")
            if type(enabled) is not bool:
                raise ValueError("Choose whether to save this mapping")
            session["learn_mapping"] = enabled
            self.put(session)
            return session

    def read_card(self, session, *, cancel=None):
        if not self.current_generation(session):
            return
        path = self.folder(session["id"]) / "read.pdf"
        extraction_error = None
        try:
            text = extract_text(path)
        except Exception as exc:
            text, extraction_error = None, str(exc)
        if not self.current_generation(session):
            return
        if (
            text is not None
            and not recognised(text)
            and not session.get("agent_requested")
        ):
            return self.read_agent(session, cancel=cancel)
        documents = load(self.ledger)
        statements = documents[self.ledger / "data/card-statements.json"]
        account = session.get("assigned_account")
        if text is not None and not account:
            try:
                identifier = card_identifier(text)
            except ValueError:
                identifier = None
            try:
                account = select_account(documents, self.ledger, identifier)
            except ValueError:
                if not printed_currency(text):
                    raise
                account = None
            session["printed_identifier"] = identifier
        currency = printed_currency(text) if text is not None else None
        metadata = documents[self.ledger / "data/accounts.json"]["accounts"]
        if text is not None and (
            not account or currency and currency != metadata[account]["currency"]
        ):
            session.update(
                state="currency_mismatch",
                file_currency=currency,
                suggested_account=account,
                error="Choose an account in the statement currency before continuing.",
            )
            self.put(session)
            return
        parser_error = None
        parsed = False
        try:
            if extraction_error:
                raise ValueError("PDF text extraction failed: " + extraction_error)
            statement = (
                Registry(self.settings.ledger)
                .get("example-card-pdf")
                .read(path, metadata[account])
            )
            account = session.get("assigned_account") or select_account(
                documents, self.ledger, statement.get("card_last4"), account
            )
            metadata = documents[self.ledger / "data/accounts.json"]["accounts"][
                account
            ]
            account_currency(statement, metadata["currency"])
            statement.update(
                account=account,
                accountLabel=metadata.get("label") or account.split(":")[-1],
                **(
                    {"accountAssigned": True} if session.get("assigned_account") else {}
                ),
            )
            earlier = [
                s
                for s in statements
                if s["account"] == account and s["end"] < statement["periodEnd"]
            ]
            prior = max(earlier, key=lambda s: s["end"]) if earlier else None
            previous = (
                (
                    prior["total-due"]
                    if "total-due" in prior
                    else money_text(-Decimal(prior["closing-balance"]))
                )
                if prior
                else None
            )
            parsed = True
            tested = check_statement(
                statement,
                account=metadata,
                previous=dict(balance=previous) if previous is not None else None,
            )
            if not all(c["ok"] for c in tested):
                raise ValueError("; ".join(c["text"] for c in tested if not c["ok"]))
            method = "parser"
        except ValueError as exc:
            if parsed:
                problem = (
                    "A row's date doesn't fit this statement, so nothing was saved. "
                    if isinstance(exc, RowDateError)
                    else "The printed totals don't add up, so nothing was saved. "
                )
                session.update(
                    state="couldnt_read",
                    error=problem + str(exc),
                    failure_reason="check_failed",
                )
                self.put(session)
                return
            session.update(
                state="couldnt_read",
                error="The recognised reader could not read this statement. "
                + str(exc),
                failure_reason="read_failed",
            )
            self.put(session)
            return
        if "reader" not in statement:
            statement.update(
                reader="example-card-pdf",
                readerName="Example card PDF",
                readerPersonal=False,
                declaredChecks=["printed_totals"],
            )
        filed = next(
            (
                s
                for s in statements
                if s["account"] == account and s["end"] == statement["periodEnd"]
            ),
            None,
        )
        start_date = read_manifest(self.ledger).get("startDate")
        # An opening balance already covers pre-start card rows. Use explicit
        # balance-style membership for this import and its subsequent statements;
        # previously filed card summaries and journal comments remain untouched.
        if not filed and (
            (start_date and any(r["date"] < start_date for r in statement["rows"]))
            or any(
                s.get("kind") == "bank" and s["account"] == account for s in statements
            )
        ):
            statement.update(
                kind="bank",
                sourceBalanceStyle="debt",
                openingBalance=money_text(-Decimal(statement["previousBalance"])),
                closingBalance=money_text(-Decimal(statement["totalDue"])),
                debits=statement["purchasesCharges"],
                credits=statement["paymentsCredits"],
            )
            for row in statement["rows"]:
                row.setdefault("reference", row["serial"])
            effective, prior_entries = continuity_entries(
                entries(documents), statement, start_date
            )
            opening_anchor = (
                dict(
                    date=effective,
                    balance=money_text(
                        sum(
                            (
                                Decimal(p["amount"])
                                for e in prior_entries
                                for p in e["postings"]
                                if p["account"] == account
                            ),
                            Decimal(0),
                        )
                    ),
                )
                if any(
                    p["account"] == account
                    for e in prior_entries
                    for p in e["postings"]
                )
                else None
            )
            earlier = [
                s
                for s in statements
                if s["account"] == account and s["end"] < statement["periodEnd"]
            ]
            prior = max(earlier, key=lambda s: s["end"]) if earlier else None
            tested.extend(
                check_statement(
                    statement,
                    account=metadata,
                    start_date=start_date,
                    opening=opening_anchor,
                    previous=dict(
                        end=prior["end"],
                        balance=prior["closing-balance"]
                        if "closing-balance" in prior
                        else money_text(-Decimal(prior["total-due"])),
                    )
                    if prior
                    else None,
                )
            )
            statement.update(
                previousBalance=statement["openingBalance"],
                totalDue=statement["closingBalance"],
            )
        session.update(
            statement=statement,
            checks=tested,
            extraction=method,
            parser_error=parser_error,
        )
        if filed:
            session.update(state="already_filed", filed=filed)
        else:
            earlier_filed = [s for s in statements if s["account"] == account]
            if earlier_filed and statement["periodEnd"] <= max(
                s["end"] for s in earlier_filed
            ):
                raise ValueError(
                    "This statement predates the latest filed statement. Resolve the missing history before applying it."
                )
            opening = statement_opening(documents, self.ledger, statement)
            checklist = plan(documents, statement, self.ledger)
            session.update(
                state="found",
                opening=opening,
                plan=checklist,
                fingerprint=self.current_fingerprint(),
            )
            duplicates = sorted(
                (
                    other
                    for other in self.all()
                    if other["id"] != session["id"]
                    and not other.get("discarded_until")
                    and other["state"] in ("found", "review", "failed")
                    and other.get("fingerprint") == session["fingerprint"]
                    and other.get("failure_reason") != "stale_checklist"
                    and other.get("statement", {}).get("account") == account
                    and other.get("statement", {}).get("periodEnd")
                    == statement["periodEnd"]
                ),
                key=lambda other: (other["created_at"], other["id"]),
            )
            if duplicates:
                session["duplicate_of"] = duplicates[0]["id"]
        self.put(session)
        if filed:
            self.remove_files(session)

    def assign(self, identity, account, *, first_run=False):
        with self.mutex:
            session = self.get(identity)
            # The first-run screen lets a person move a read or unread file to
            # another account before anything is saved; it is read again.
            waiting = ("currency_mismatch", "account_needed") + (
                ("found", "review", "couldnt_read", "wrong_file") if first_run else ()
            )
            if session["state"] not in waiting:
                raise ValueError("This statement is not waiting for an account")
            if (
                first_run
                and session.get("assigned_account") == account
                and session["state"] in ("found", "review")
            ):
                return session
            if first_run:
                session = {
                    key: value
                    for key, value in session.items()
                    if key
                    not in (
                        "statement",
                        "plan",
                        "checks",
                        "opening",
                        "fingerprint",
                        "reader_config",
                        "candidate_accounts",
                        "suggested_account",
                        "duplicate_of",
                        "failure_reason",
                        "agent_verified",
                        "learning",
                    )
                }
                session.update(
                    generation=session.get("generation", 0) + 1, decisions=[]
                )
            metadata = self.documents("data/accounts.json")[
                self.ledger / "data/accounts.json"
            ]["accounts"].get(account, {})
            if (
                metadata.get("kind") not in ("bank", "card")
                or (
                    session.get("file_currency")
                    and metadata.get("currency") != session["file_currency"]
                )
                or (
                    session.get("candidate_accounts")
                    and account not in session["candidate_accounts"]
                )
            ):
                raise ValueError(
                    "Choose a bank or card account in the statement currency"
                )
            session.update(
                assigned_account=account, state="reading", queued_at=now(), error=None
            )
            self.put(session, force=first_run)
            return session

    def first_run_import(self, identities):
        """Queue every read first-run statement for one checked apply each, in date order.

        Rows nobody decided go in as pending entries for Review, as the first-run
        screen says. Each apply rebuilds a later statement's checklist first (see work)."""
        with self.mutex:
            if not identities or len(set(identities)) != len(identities):
                raise ValueError("Choose the read statements to import.")
            sessions = [self.get(identity) for identity in identities]
            for s in sessions:
                if (
                    s["state"] not in ("found", "review")
                    or "plan" not in s
                    or s.get("duplicate_of")
                ):
                    raise ValueError(f"{s['original_name']} is not ready to import.")
                self.refuse_while_ledger_check(
                    (s.get("statement") or {}).get("account")
                )
            ordered = sorted(
                sessions,
                key=lambda s: (
                    s["statement"]["periodEnd"],
                    s["statement"]["account"],
                    s["created_at"],
                    s["id"],
                ),
            )
            start = datetime.now().astimezone()
            for index, s in enumerate(ordered):
                self.first_run_pending(s)
                s.update(
                    state="applying",
                    first_run=True,
                    queued_at=(start + timedelta(microseconds=index)).isoformat(),
                    error=None,
                    waiting=None,
                )
                self.put(s)
            return ordered

    @staticmethod
    def first_run_pending(s):
        for item in s["plan"]["items"]:
            if item["needs_user"] and not item["decision"]:
                item["decision"] = dict(
                    action="pending", account="Expenses:Uncategorized"
                )
                s["decisions"].append(
                    dict(
                        serial=item["row"]["serial"],
                        time=now(),
                        action="pending",
                        account="Expenses:Uncategorized",
                        by="first run",
                    )
                )

    def first_run_replan(self, s):
        """Rebuild a first-run checklist after an earlier statement changed the ledger.

        A built-in reader reads the file again. An agent's reading is checked again
        from its saved, cited answer; the agent is never asked a second time."""
        s = _ReplanSession(deepcopy(s))
        account = s["statement"]["account"]
        s["no_agent"] = True
        try:
            if s.get("agent_verified"):
                import tempfile
                from statement_reading import safe_source, extract, verify

                path = safe_source(
                    self.settings.ledger,
                    self.folder(s["id"]) / ("read" + s.get("file_suffix", ".pdf")),
                )

                def current():
                    documents = load(self.ledger)
                    meta = documents[self.ledger / "data/accounts.json"]["accounts"][
                        account
                    ]
                    locale = meta.get("locale") or read_manifest(self.ledger).get(
                        "locale", "en"
                    )
                    return documents, meta, locale

                with (
                    self.committed(),
                    tempfile.TemporaryDirectory(
                        dir=os.environ.get("EXPENSES_TEST_TMP", "/tmp"),
                        prefix="expense-statement-replan-",
                    ) as temporary,
                ):
                    _, meta, locale = current()
                    source = extract(
                        path,
                        Path(temporary),
                        (meta.get("statement") or {}).get("options"),
                        render_images=False,
                    )
                    statement = verify(s["agent_answer"], source, meta, locale)
                statement.update(
                    account=account,
                    accountLabel=meta.get("label") or account.split(":")[-1],
                    accountAssigned=True,
                )
                with ledger_lock(self.settings.ledger), self.committed(fresh=True):
                    documents, *latest = current()
                    if latest != [meta, locale]:
                        raise ValueError(
                            "The statement account or locale changed during the reading. Read this file again before continuing."
                        )
                    self.finish_read(s, statement, account, documents, meta)
            else:
                self.read(s)
        finally:
            s.pop("no_agent", None)
        latest = self.get(s["id"], include_discarded=True)
        if latest.get("generation", 0) != s.get("generation", 0) or latest.get(
            "discarded_until"
        ):
            return
        latest = s
        if latest["state"] in ("found", "review") and "plan" in latest:
            self.first_run_pending(latest)
            latest.update(state="applying", error=None, waiting=None)
        elif latest["state"] not in ("already_filed",):
            latest.update(
                state="failed" if "plan" in latest else "couldnt_read",
                error=latest.get("error")
                or "This statement could not be checked again after the one before it.",
            )
        latest.pop("no_agent", None)
        self.put(dict(latest))

    def decide(self, identity, serial, body):
        with self.mutex:
            s = self.get(identity)
            if s["state"] not in ("found", "review", "failed") or "plan" not in s:
                raise ValueError("This statement is not ready for decisions.")
            item = next(
                (i for i in s["plan"]["items"] if i["row"]["serial"] == serial), None
            )
            if not item:
                raise ValueError("Unknown statement row")
            action = body.get("action")
            decision = None
            if action == "conversion":
                candidates = {
                    c["entryId"] for c in item["candidates"] if c.get("conversion")
                }
                if item.get("conversion") and item.get("entry_id"):
                    candidates.add(item["entry_id"])  # old checklist
                selected = body.get("entry_id") or (
                    next(iter(candidates)) if len(candidates) == 1 else None
                )
                if not isinstance(selected, str) or selected not in candidates:
                    raise ValueError("Choose a currency estimate to replace.")
                decision = dict(action=action, entry_id=selected)
            elif action == "match":
                selected = body.get("entry_id")
                if selected not in [
                    c["entryId"] for c in item["candidates"] if not c.get("conversion")
                ]:
                    raise ValueError("Choose one of this row’s candidate entries.")
                decision = dict(action=action, entry_id=selected)
            elif action in ("pending", "account"):
                account = (
                    "Expenses:Uncategorized"
                    if action == "pending"
                    else body.get("account")
                )
                declared = self.documents("data/accounts.json")[
                    self.ledger / "data/accounts.json"
                ]["accounts"]
                if action == "account" and (
                    not isinstance(account, str)
                    or account not in declared
                    or account == s["statement"]["account"]
                    or account.startswith("Equity:")
                ):
                    raise ValueError(
                        "Choose a declared expense, asset, income or person account."
                    )
                decision = dict(action=action, account=account)
            elif action != "reset":
                raise ValueError("Choose match, account or pending.")
            selected = matched_id({**item, "decision": decision})
            if selected and any(
                i is not item and matched_id(i) == selected for i in s["plan"]["items"]
            ):
                raise ValueError("That entry is already assigned to another row.")
            item["decision"] = decision
            s["decisions"].append(
                dict(serial=serial, time=now(), **(decision or {"action": "reset"}))
            )
            s.pop("replanned", None)
            s.update(state="review", error=None)
            self.put(s)
            return s

    def refuse_while_ledger_check(self, account):
        """Apply files a statement and confirms a balance: it waits while the second
        ledger check (hledger) has an open problem involving this account."""
        check = getattr(self, "ledger_check", None)
        reason = check.blocked(account) if check else None
        if reason:
            raise ValueError(reason)

    def queue_apply(self, identity, *, revision=None):
        with self.mutex:
            s = self.get(identity)
            if revision is not None and revision != s.get("checklist_revision"):
                raise ValueError(
                    "The checklist changed. Review it again before applying."
                )
            if s["state"] not in ("found", "review", "failed") or "plan" not in s:
                raise ValueError("This statement is not ready to apply.")
            if s.get("failure_reason") == "stale_checklist":
                raise ValueError(
                    "The ledger changed. Open this statement again to rebuild its checklist."
                    if "rows" in s.get("statement", {})
                    else "Upload this statement again to rebuild the checklist."
                )
            if any(i["needs_user"] and not i["decision"] for i in s["plan"]["items"]):
                raise ValueError("Decide every row that needs you before applying.")
            if s["plan"]["items"] and all(
                i["rule"] == "pre_start" for i in s["plan"]["items"]
            ):
                raise ValueError(
                    "All rows are covered by opening balances; no financial changes should be applied."
                )
            self.refuse_while_ledger_check((s.get("statement") or {}).get("account"))
            s.update(state="applying", queued_at=now(), error=None)
            self.put(s)
            return s

    def recover_work(self):
        for s in self.all():
            try:
                self.replan_pending(s, blocking=False)
            except BlockingIOError:
                pass  # A later open can upgrade the checklist after the writer finishes.
            except (OSError, ValueError):
                logging.getLogger(__name__).exception(
                    "Pending statement checklist could not be refreshed"
                )
            if s["state"] == "reading" and s.get("reading_run"):
                run = s.pop("reading_run")
                run.update(
                    end=now(),
                    outcome="interrupted",
                    error="Server restarted during statement reading",
                )
                s["runs"].append(run)
                agent_timeouts.reset(s)
                self.put(s)
            if s["state"] == "applying":
                s["waiting"] = None
                s["apply_started"] = bool(
                    s.get("apply_started")
                    or s.get("committed_result")
                    or (self.folder(s["id"]) / "transaction.json").exists()
                )
                self.put(s)

    def cleanup_saved(self):
        for journal in self.root.glob("*/transaction.json"):
            try:
                with ledger_lock(self.ledger, blocking=False):
                    session = self.get(journal.parent.name)
                    if session["state"] == "applied" and session.get(
                        "committed_result"
                    ):
                        StatementTransaction(
                            self.settings, self, session
                        ).finish_saved()
                        self.remove_files(session)
            except BlockingIOError:
                return
            except FileNotFoundError:
                continue
            except Exception:
                logging.getLogger(__name__).exception(
                    "Saved statement journal recovery deferred"
                )

    def work(self, stop_event, before=None, lane=None):
        """`lane`: "agent" takes agent readings only, "line" everything else."""
        self.cleanup_saved()
        with self.mutex:
            self.purge()
            sessions = self.all()
            for waiting in sessions:
                if (
                    waiting["state"] == "agent_waiting"
                    and not waiting.get("discarded_until")
                    and not self.agent_pause.blocked()
                ):
                    waiting["state"] = "reading"
                    self.put(waiting)

            def prior_import(s):
                # A later statement's replan needs this account's earlier import
                # committed, even while that earlier Apply waits for its check.
                return s.get("first_run") and any(
                    other.get("first_run")
                    and other["state"] == "applying"
                    and not other.get("discarded_until")
                    and (other.get("statement") or {}).get("account")
                    == (s.get("statement") or {}).get("account")
                    and (other["queued_at"], other["id"]) < (s["queued_at"], s["id"])
                    for other in sessions
                )

            available = [
                s
                for s in sessions
                if not s.get("discarded_until")
                and s["id"] not in self.discard_pending
                and not prior_import(s)
                and lane
                != (
                    "line"
                    if s["state"] == "reading" and s.get("agent_requested")
                    else "agent"
                )
            ]
            queued = sorted(
                (
                    s
                    for s in available
                    if s["state"] in ("reading", "applying") and not s.get("waiting")
                ),
                key=lambda s: (s["queued_at"], s["id"]),
            )
            # Waiting sessions periodically rejoin; they must not block other work.
            if not queued:
                queued = sorted(
                    (
                        s
                        for s in available
                        if s["state"] == "applying" and s.get("waiting")
                    ),
                    key=lambda s: (s["queued_at"], s["id"]),
                )
                waiting_for_check = (
                    queued
                    and queued[0].get("waiting")
                    == "Waiting for the ledger check of the latest save."
                    and (check := getattr(self, "ledger_check", None)) is not None
                    and not check.running
                )
                if (
                    queued
                    and not waiting_for_check
                    and datetime.now(timezone.utc).timestamp()
                    - queued[0].get("last_check", 0)
                    < 0.5
                ):
                    return False
            if not queued or before is not None and queued[0]["queued_at"] > before:
                return False
            s = queued[0]
            self.in_flight.add(s["id"])
        try:
            if s["state"] == "reading":
                self.read(s, cancel=stop_event)
            elif (
                s.get("first_run")
                and not s.get("apply_started")
                and not s.get("committed_result")
                and fingerprint(self.ledger) != s.get("fingerprint")
            ):
                self.first_run_replan(s)
            else:
                from save_timing import operation

                target = f"statements/{s['id']}@{s['queued_at']}"
                with (
                    observe_lock(self.save_progress, target),
                    operation("statement-apply", queued_at=s.get("queued_at")),
                    self.locked() as (fd, writer),
                ):
                    with self.mutex:
                        latest = self.get(s["id"], include_discarded=True)
                        if (
                            latest.get("discarded_until")
                            or latest["state"] != "applying"
                            or latest.get("generation", 0) != s.get("generation", 0)
                        ):
                            return True
                        s = latest
                    transaction = StatementTransaction(self.settings, self, s, writer)
                    recovered = transaction.replayed() or s.get("committed_result")
                    check = getattr(self, "ledger_check", None)
                    refused, pending = (
                        (None, False)
                        if recovered or not check
                        else check.apply_guard(
                            (s.get("statement") or {}).get("account")
                        )
                    )
                    if recovered:
                        s.update(
                            state="applied",
                            result=recovered
                            if writer
                            else refresh(self.settings, recovered),
                            waiting=None,
                            apply_started=False,
                        )
                        self.put(s)
                    elif refused:
                        # The second check failed for this account after Apply was queued: nothing is
                        # filed or confirmed. The session goes back with the reason; Apply again later.
                        s.update(
                            state="failed" if s.get("first_run") else "review",
                            error=refused,
                            waiting=None,
                            apply_started=False,
                            failure_reason="ledger_check",
                        )
                        self.put(s)
                    elif pending:
                        s.update(
                            waiting="Waiting for the ledger check of the latest save.",
                            last_check=datetime.now(timezone.utc).timestamp(),
                        )
                        self.put(s)
                    elif writer is None and not transaction.clean():
                        s.update(
                            waiting="Waiting for other ledger changes to finish.",
                            last_check=datetime.now(timezone.utc).timestamp(),
                        )
                        self.put(s)
                    else:
                        with self.mutex:
                            latest = self.get(s["id"], include_discarded=True)
                            if (
                                latest.get("discarded_until")
                                or latest["state"] != "applying"
                                or latest.get("generation", 0) != s.get("generation", 0)
                            ):
                                return True
                            s = transaction.draft = latest
                            s.update(apply_started=True)
                            self.put(s)
                        result = transaction.apply_statement(fd)
                        s.update(
                            state="applied",
                            result=result if writer else refresh(self.settings, result),
                            waiting=None,
                            apply_started=False,
                        )
                        self.put(s)
                if s["state"] == "applied":
                    self.file_others(s)
        except StoreBusy:
            # Format 3: evidence stayed busy; the Apply waits and runs again.
            s.update(
                apply_started=False,
                waiting="Waiting for other ledger changes to finish.",
                last_check=datetime.now(timezone.utc).timestamp(),
            )
            self.put(s)
        except Exception as exc:
            if stop_event.is_set() and s["state"] == "reading":
                s.update(error=None, waiting=None)
                self.put(s)
                return True
            if (
                isinstance(exc, StaleChecklist)
                and s.get("first_run")
                and s.get("first_run_attempts", 0) < 3
            ):
                # The worker will rebuild only a checklist whose ledger fingerprint changed.
                # A replaced upload or session with the same fingerprint needs a fresh upload.
                replan = False
                with suppress(OSError):
                    replan = fingerprint(self.ledger) != s.get("fingerprint")
                if replan:
                    s.update(
                        state="applying",
                        waiting=None,
                        apply_started=False,
                        first_run_attempts=s.get("first_run_attempts", 0) + 1,
                    )
                    self.put(s)
                    return True
            s.update(
                state="failed" if "plan" in s else "couldnt_read",
                error=str(exc),
                waiting=None,
                apply_started=False,
                failure_reason="stale_checklist"
                if isinstance(exc, StaleChecklist)
                else "apply_failed"
                if "plan" in s
                else "read_failed",
            )
            self.put(s)
        finally:
            self.in_flight.discard(s["id"])
        return True

    def file_others(self, s):
        """Other attempts at an applied period are history too. Only after a commit, never from an
        uncommitted summary a list request might see; format 3 recovery repeats it from the store."""
        with self.mutex:
            summary = next(
                (
                    item
                    for item in self.documents("data/card-statements.json")[
                        self.ledger / "data/card-statements.json"
                    ]
                    if item["account"] == s["statement"]["account"]
                    and item["end"] == s["statement"]["periodEnd"]
                ),
                None,
            )
            for other in self.all():
                if (
                    summary
                    and other["id"] != s["id"]
                    and not other.get("discarded_until")
                    and other["state"] not in ("applied", "already_filed")
                    and other.get("statement", {}).get("account")
                    == s["statement"]["account"]
                    and other.get("statement", {}).get("periodEnd")
                    == s["statement"]["periodEnd"]
                ):
                    other.update(
                        state="already_filed",
                        filed=summary,
                        apply_started=False,
                        waiting=None,
                        generation=other.get("generation", 0) + 1,
                    )
                    self.put(other, force=True)
                    self.remove_files(other)
        self.remove_files(s)


class StatementTransaction(Transaction):
    def __init__(self, settings, sessions, session, writer=None):
        super().__init__(settings, sessions, session)
        self.marker = "Statement: " + session["id"]
        self.session_inputs = self.target_inputs = None
        # Format 3 plans from the session's export and saves through the seam.
        self.writer, self.key = writer, apply_key(session)
        if writer:
            self.root = writer.export()

    def replayed(self):
        """A saved Apply: format 3's receipt for this session and generation, or format 2's journal."""
        if self.writer is None:
            return self.recover(defer_cleanup=True)
        saved = self.writer.prior(self.draft["id"], self.key)
        return saved and self.writer.committed(saved)

    def apply_versions(self, *, expected=False):
        return {
            key: value
            for pin in (self.inputs, self.session_inputs, self.target_inputs)
            if pin
            for key, value in (pin.expected if expected else pin.read()).items()
        }

    def check_inputs(self):
        try:
            super().check_inputs()
            for pin in (self.session_inputs, self.target_inputs):
                if pin:
                    pin.check()
        except ValueError as error:
            raise StaleChecklist(
                "The ledger changed. Upload this statement again to rebuild the checklist."
            ) from error

    def pin_targets(self, target, reconciliation):
        from statement_commands import file_version

        def current():
            return {
                str(path): file_version(path) for path in (target, reconciliation)
            } | {"statement-paths": repr((target.resolve(), reconciliation.resolve()))}

        expected = {str(path): "missing" for path in (target, reconciliation)}
        expected["statement-paths"] = repr((target.resolve(), reconciliation.resolve()))
        self.target_inputs = WriteInputs(current, expected=expected)

    def publish_statement(
        self, lock_fd, documents, audits, lines, result, message, *, upload, target
    ):
        journal = self.snapshot(
            [
                *documents,
                self.root / "expense_ledger.ledger",
                target,
                *(audit_path(self.root, row) for row in audits),
            ]
        )
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(upload, target)
            for path, value in documents.items():
                dump(path, value)
            for row in audits:
                append(self.root, row, lines=lines)
            self.commit_statement(lock_fd, journal, result, message)
        except BaseException:
            self.rollback(journal)
            raise
        self.finish_saved()
        return result

    def commit_statement(self, lock_fd, journal, result, message):
        journal["result"] = result
        self.save_journal(journal)
        env = {
            **os.environ,
            "LEDGER_DIR": str(self.root),
            LOCK_FD_ENV: str(lock_fd),
            "EXPENSES_COMMIT_MESSAGE": message,
        }
        from save_timing import make_commit

        completed = make_commit(self.settings.application, env, lock_fd)
        if completed.returncode:
            raise RuntimeError(
                "The checked statement change failed; nothing was applied. "
                + (completed.stdout + completed.stderr)[-4000:]
            )
        result["commit_id"] = completed.stdout.strip()
        self.data_candidate = getattr(completed, "data_candidate", None)
        self.save_result(result)

    def apply_statement(self, lock_fd):
        from statement_commands import apply_plan, file_version

        if self.writer is None and self.inputs is None and not self.clean():
            raise ValueError("Waiting for other ledger changes to finish.")
        s = self.draft
        folder = self.drafts.folder(s["id"])
        session_file = folder / "session.json"
        suffix = (
            s["file_suffix"]
            if (s.get("statement") or {}).get("kind") == "bank"
            else ".pdf"
        )
        upload = folder / ("read" + suffix)

        def current():
            with self.drafts.mutex:
                try:
                    latest = json.loads(
                        (self.drafts.folder(s["id"]) / "session.json").read_text()
                    )
                except FileNotFoundError:
                    generation = "missing"
                else:
                    generation = str(latest.get("generation", 0))
                return {
                    "statement-generation": generation,
                    "statement-session": file_version(session_file),
                    "statement-uploads": file_version(upload),
                    "statement-checklist": fingerprint(self.settings.ledger),
                }

        with self.drafts.mutex:
            expected = {
                "statement-generation": str(s.get("generation", 0)),
                "statement-session": file_version(session_file),
                "statement-uploads": file_version(upload),
                "statement-checklist": s["fingerprint"],
            }
        self.session_inputs = WriteInputs(current, expected=expected)
        try:
            self.session_inputs.check()
        except ValueError as error:
            raise StaleChecklist(
                "The ledger changed. Upload this statement again to rebuild the checklist."
            ) from error
        statement, checklist = s["statement"], s["plan"]["items"]
        import bookkeeping_policy

        bookkeeping_policy.read(self.settings)
        documents = load(self.root)
        if s.get("agent_verified"):
            import tempfile
            from statement_reading import safe_source, extract, verify

            path = safe_source(
                self.settings.ledger,
                self.drafts.folder(s["id"]) / ("read" + s.get("file_suffix", ".pdf")),
            )
            if sha256(path.read_bytes()).hexdigest() != s["source_hash"]:
                raise ValueError(
                    "The statement source changed; read it again before applying"
                )
            meta = documents[self.root / "data/accounts.json"]["accounts"][
                statement["account"]
            ]
            with tempfile.TemporaryDirectory(
                dir=os.environ.get("EXPENSES_TEST_TMP", "/tmp"),
                prefix="expense-statement-check-",
            ) as temporary:
                source = extract(
                    path,
                    Path(temporary),
                    (meta.get("statement") or {}).get("options"),
                    render_images=False,
                )
                verified = verify(
                    s["agent_answer"],
                    source,
                    meta,
                    meta.get("locale") or read_manifest(self.root).get("locale", "en"),
                )
            for key in (
                "rows",
                "periodStart",
                "periodEnd",
                "currency",
                "openingBalance",
                "closingBalance",
                "debits",
                "credits",
            ):
                if verified[key] != statement[key]:
                    raise ValueError(
                        "The verified statement changed; read it again before applying"
                    )
            if s.get("learn_mapping"):
                statement["readerConfig"] = deepcopy(s["learning"])
        if statement.get("kind") == "bank":
            from bank_statements import apply_bank

            return apply_bank(self, documents, lock_fd, upload=upload)
        account = select_account(
            documents,
            self.root,
            None if statement.get("accountAssigned") else statement.get("card_last4"),
            statement["account"],
        )
        metadata = documents[self.root / "data/accounts.json"]["accounts"][account]
        currency = metadata["currency"]
        account_currency(statement, currency)
        label = metadata.get("label") or account.split(":")[-1]
        if any(i["needs_user"] and not i["decision"] for i in checklist):
            raise ValueError("There are undecided statement rows")
        target = self.root / "Bills" / statement["periodEnd"] / s["original_name"]
        if not target.resolve().is_relative_to((self.root / "Bills").resolve()) or not (
            self.root / "Bills"
        ).resolve().is_relative_to(self.root.resolve()):
            raise ValueError("Evidence directory escapes Bills")
        if target.exists() or target.is_symlink():
            raise ValueError(
                "A PDF with this name is already filed. Check the existing evidence first."
            )
        source = str(target.relative_to(self.root))
        reconciliation = reconciliation_path(
            self.root, statement["periodEnd"], account, metadata
        )
        if reconciliation.exists():
            raise ValueError("This reconciliation file already exists")
        self.pin_targets(target, reconciliation)
        result = apply_plan(
            self,
            documents,
            lock_fd,
            account=account,
            label=label,
            currency=currency,
            upload=upload,
            target=target,
            reconciliation=reconciliation,
        )
        if result is not None:
            return result
        opening = statement_opening(documents, self.root, statement)
        if opening:
            opening["evidence"] = [source]
        record = event(
            "statement",
            statement={**statement, "source": source},
            counts=s["plan"]["counts"],
            decisions=s["decisions"],
            entry_ids=[],
            extraction=s["extraction"],
            runs=s["runs"],
        )
        actuals = {e["id"]: e for e in entries(documents)}
        changed, added, confirmed, pending, used = [], [], [], [], set()
        accounts = documents[self.root / "data/accounts.json"]["accounts"]
        new_entries = []
        uncertain = []
        allow_confirmation = confirms_pending(s)
        for item in checklist:
            row, decision = item["row"], item["decision"]
            identity = matched_id(item)
            if identity:
                if identity in used:
                    raise ValueError("An entry was assigned more than once")
                used.add(identity)
                entry = actuals[identity]
                if allow_confirmation:
                    confirm_match(entry, item, accounts, currency, confirmed, pending)
                if item["rule"] == "foreign_currency" and (
                    not decision or decision["action"] == "conversion"
                ):
                    convert(entry, row, account)
                if entry["date"] != row["date"]:
                    entry["notes"].append(
                        f"statement printed date: {row['date']}; replaces recorded date {entry['date']}"
                    )
                    entry["date"] = row["date"]
                changed.append(identity)
            else:
                if decision:
                    amount = Decimal(row["amount"]) * (
                        1 if row["direction"] == "Debit" else -1
                    )
                    line = store_posting(decision["account"], f"{amount:.2f}", currency)
                    if row.get("foreignAmount"):
                        original = Decimal(row["foreignAmount"]) * (
                            1 if row["direction"] == "Debit" else -1
                        )
                        line.update(
                            amount=f"{original:.2f}",
                            commodity=row["foreignCurrency"],
                            cost=dict(
                                amount=row["amount"], commodity=currency, per="total"
                            ),
                        )
                    postings = [
                        line,
                        store_posting(account, f"{-amount:.2f}", currency),
                    ]
                else:
                    postings = deepcopy(item["postings"])
                if not postings:
                    raise ValueError("New row has no approved postings")
                entry = empty_entry(
                    self.root,
                    date=row["date"],
                    status="pending"
                    if decision and decision["action"] == "pending"
                    else "confirmed",
                    description=row["description"],
                    postings=postings,
                )
                if row.get("foreignAmount"):
                    entry["original-amount"] = dict(
                        amount=f"{Decimal(row['foreignAmount']):.2f}",
                        commodity=row["foreignCurrency"],
                    )
                new_entries.append(entry)
                if (
                    decision
                    and decision["action"] == "pending"
                    and item.get("candidates")
                ):
                    uncertain.append((entry, item["candidates"]))
            entry["statement"] = {
                **(entry["statement"] or {"source-page": None, "source-row": None}),
                "end": statement["periodEnd"],
                "serial": row["serial"],
                "page": row["page"],
            }
            entry["statement"] = {
                key: entry["statement"][key]
                for key in ("end", "serial", "page", "source-page", "source-row")
            }
            if source not in entry["evidence"]:
                entry["evidence"].append(source)
            entry["notes"].extend(
                [
                    "statement merchant: " + row["description"],
                    f"statement charge: {row['amount']} {currency} ({row['direction']})",
                ]
            )
        # Re-sort all years after printed-date corrections; preserve IDs and
        # relocate a cross-year match rather than leaving it in the old file.
        actual = list(actuals.values())
        for path, document in documents.items():
            if path.parent.name == "expenses":
                documents[path] = sorted(
                    (e for e in actual if e["date"][:4] == path.stem),
                    key=lambda e: e["date"],
                )
        for year in {e["date"][:4] for e in actual}:
            path = self.root / f"data/expenses/{year}.json"
            if path not in documents:
                documents[path] = sorted(
                    (e for e in actual if e["date"][:4] == year),
                    key=lambda e: e["date"],
                )
        declared = documents[self.root / "data/accounts.json"]
        if any(
            p["account"] == "Expenses:Uncategorized"
            for e in new_entries
            for p in e["postings"]
        ):
            declared["accounts"].setdefault(
                "Expenses:Uncategorized", {"category": None}
            )
        supported = json.loads((APPLICATION / "schema/currencies.json").read_text())
        registered = commodities(declared)
        for entry in new_entries:
            for posting in entry["postings"]:
                for code in (
                    posting["commodity"],
                    (posting.get("cost") or {}).get("commodity"),
                ):
                    if code in supported and code not in registered:
                        declared["commodities"].append(code)
                        registered.add(code)
        used_ids = {
            e["id"]
            for items in documents.values()
            if isinstance(items, list)
            for e in items
            if "id" in e
        }
        advances = (
            statement["cashAdvances"]
            if Decimal(statement.get("cashAdvances") or "0")
            else None
        )
        summary = dict(
            kind="card",
            id=new_id(used_ids),
            account=account,
            start=statement["periodStart"],
            end=statement["periodEnd"],
            source=source,
            **{
                "previous-balance": statement["previousBalance"],
                "purchases": statement["purchasesCharges"],
                "cash-advances": advances,
                "credits": statement["paymentsCredits"],
                "total-due": statement["totalDue"],
                "rows": len(statement["rows"]),
            },
        )
        documents[self.root / "data/card-statements.json"].append(summary)
        for entry in new_entries:
            identity = entry["id"] = new_id(used_ids)
            path = self.root / "data/expenses" / f"{entry['date'][:4]}.json"
            items = documents.setdefault(path, [])
            index = next(
                (i for i, row in enumerate(items) if row["date"] > entry["date"]),
                len(items),
            )
            items.insert(index, entry)
            check_entry(entry, self.root, documents, planned_evidence=(source,))
            added.append(identity)
        if uncertain:
            from review import link_pair

            linked = {e["id"]: e for e in entries(documents)}
            for proposed, candidates in uncertain:
                identity = added[new_entries.index(proposed)]
                reason = (
                    "several-candidates"
                    if len(candidates) > 1
                    else "amount-date-gap"
                    if candidates[0]["dayDistance"] > 3
                    else "dissimilar-name"
                )
                for candidate in candidates:
                    link_pair(linked, identity, candidate["entryId"], reason)
        record["entry_ids"] = changed + added + ([opening["id"]] if opening else [])
        from rules_service import statement_effects

        audit_lines = records(self.root)
        audits = []
        changes = statement_effects(
            self.root,
            added,
            s,
            documents=documents,
            lines=audit_lines,
            use_core=False,
            prepared_audit=audits,
        )
        if changes:
            record["rule_changes"] = changes
        audits.append(record)
        result = dict(
            entry_ids=record["entry_ids"],
            changed=len(changed),
            added=len(added),
            converted=sum(
                i["rule"] == "foreign_currency"
                and (not i["decision"] or i["decision"]["action"] == "conversion")
                for i in checklist
            ),
            source=source,
            end=statement["periodEnd"],
            audit_id=record["id"],
        )
        confirmed_ids = confirmation_summary(record, result, confirmed, pending)
        message = f"Reconcile {label} statement ending {statement['periodEnd']}\n\nMatched {len(changed)} entries; converted {result['converted']}; added {len(added)}.\nConfirmed: {confirmed_ids}\nSource: {source}\n{self.marker}\nAdded-by: dashboard statements ({s['extraction']})"
        documents[reconciliation] = {
            key: statement[key]
            for key in (
                "account",
                "accountLabel",
                "currency",
                "card_last4",
                "periodStart",
                "periodEnd",
                "previousBalance",
                "purchasesCharges",
                "paymentsCredits",
                "totalDue",
                "rows",
            )
        } | {"source": source}
        return self.publish_statement(
            lock_fd,
            documents,
            audits,
            audit_lines,
            result,
            message,
            upload=upload,
            target=target,
        )
