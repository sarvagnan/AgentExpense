"""Queue/Trash lifecycle through the shared checked transaction and FIFO."""

from collections import OrderedDict
from copy import deepcopy
from contextlib import ExitStack, nullcontext
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import logging
from pathlib import Path
import re
import secrets
from threading import Lock
import time

from audit import event, records
from currency_settings import SettingsRecords
from draft_time import client_context, saved_local
from ledger_lock import (
    REQUEST_LOCK_WAIT,
    LedgerLockTimeout,
    ledger_lock,
    request_deadline,
)
from ledger_manifest import read_manifest
from recurring import occurrence
from replacements import (
    entry_hash,
    require_version,
    safe_evidence,
    cited,
    statement_locked,
)
import format1
from rules_service import (
    policy,
    digest,
    rule_changes,
    ignored_entries,
    combined_payments,
)
from store import activated, load, load_readonly, entries
from transactions import Transaction, LedgerBusy, clean, refresh
from write_commands import plan_settings
from write_format2 import WriteInputs, WriteRefusal, plan_format2

# Server and ledger modules share a name, so load the small common contract explicitly.
from importlib.util import spec_from_file_location, module_from_spec
from settings import APPLICATION

_spec = spec_from_file_location(
    "ledger_retention", APPLICATION / "scripts/ledger/retention.py"
)
_shared = module_from_spec(_spec)
_spec.loader.exec_module(_shared)
limits, AdditionTimes, history_for = (
    _shared.limits,
    _shared.AdditionTimes,
    _shared.history_for,
)


RETENTION_ACTIONS = {
    "settings": "time-limits",
    "delete": "delete",
    "restore": "restore",
    "remove": "remove",
    "queue-discard": "queue-discard",
    "queue-restore": "queue-restore",
}


def utc(clock=None):
    return clock() if clock else datetime.now(timezone.utc)


def planning_context(op_id, now, local):
    return dict(
        time=now.isoformat(),
        **local,
        actor="user",
        operation_id=op_id,
        audit_id=secrets.token_hex(16),
        saved_local=saved_local(dict(created_at=now.isoformat(), **local)),
    )


def history_from_origins(root, origins):
    history = AdditionTimes(root)
    history.initial.update(i for i, first, *_ in origins if first)
    history.times.update((i, at) for i, _, at, _ in origins if at)
    return history


def coverage(documents, root, entry, *, restoring=False):
    accounts = documents[root / "data/accounts.json"]["accounts"]
    if statement_locked(documents, root, entry):
        return "This entry is included in a filed statement."
    payers = {
        p["account"]
        for p in entry["postings"]
        if accounts.get(p["account"], {}).get("kind")
        in ("bank", "card", "cash", "wallet")
        and Decimal(p["amount"]) < 0
    }
    if not payers:
        payers = {
            p["account"]
            for p in entry["postings"]
            if accounts.get(p["account"], {}).get("kind") in ("bank", "card")
        }
    for row in entries(documents):
        if row["date"] >= entry["date"] and any(
            p["account"] in payers
            and accounts.get(p["account"], {}).get("kind") == "bank"
            and p["assert"]
            for p in row["postings"]
        ):
            return (
                "A statement-confirmed balance covers this date for the paying account."
            )
    if restoring:
        for s in documents[root / "data/card-statements.json"]:
            if s["account"] not in payers:
                continue
            start = s["start"]
            if accounts.get(s["account"], {}).get("kind") == "card":
                # A card statement also covers the purchases it billed from
                # before its period, so it covers back to its earliest member.
                members = [m["date"] for m in s.get("members", [])] + [
                    e["date"]
                    for e in entries(documents)
                    if (e["statement"] or {}).get("end") == s["end"]
                    and any(p["account"] == s["account"] for p in e["postings"])
                ]
                start = min([start, *members])
            if start <= entry["date"] <= s["end"]:
                return "A statement filed since removal covers this date without this entry."
    return None


def file_plan(documents, root, entry, reserved=(), *, evidence_root=None):
    owned, kept = [], []
    for source in entry["evidence"]:
        if not source.startswith("Bills/"):
            continue
        safe_evidence(root if evidence_root is None else evidence_root, source)
        others = sum(
            source in e["evidence"]
            for e in entries(documents)
            if e["id"] != entry["id"]
        )
        others += sum(
            source in (r["bill"] or {}).get("evidence", [])
            for r in documents[root / "data/forecast.json"]
        )
        others += sum(
            source in i["entry"]["evidence"]
            for i in documents.get(root / "data/trash.json", [])
        )
        others += source in reserved
        if others:
            kept.append(dict(path=source, citations=others))
        else:
            owned.append(source)
    return owned, kept


def paired_rule(lines, entry):
    if entry.get("rule"):
        pair = combined_payments(lines).get(entry["id"])
        if pair and pair[0] == entry["rule"]:
            return pair[1]
    return None


def payment_links(lines, entry):
    if entry.get("rule"):
        yield entry["rule"]
        if other := paired_rule(lines, entry):
            yield other


def paid_bill(lines, entry_id):
    return format1.bill(
        next(
            (
                r["bill"]
                for r in reversed(lines)
                if r["kind"] == "rule"
                and r.get("rule_action") == "bill-paid"
                and r.get("entry_id") == entry_id
            ),
            None,
        )
    )


def restore_index(rows, entry, index):
    date = entry["date"]
    first = next((i for i, e in enumerate(rows) if e["date"] >= date), len(rows))
    last = next((i for i, e in enumerate(rows) if e["date"] > date), len(rows))
    return max(first, min(index, last))


def path_error(check, *args):
    try:
        check(*args)
    except ValueError as error:
        return str(error)
    return None


class RetentionRecords(SettingsRecords):
    def __init__(self, root):
        super().__init__(root)
        self.root = root / "drafts/retention"
        if self.root.is_symlink():
            raise ValueError("Retention records must stay inside the ledger")
        self.root.mkdir(parents=True, exist_ok=True)


class Retention:
    def __init__(self, settings, drafts, clock=None):
        self.settings, self.drafts, self.clock = settings, drafts, clock
        self.history = history_for(settings.ledger)
        self.history.refresh()
        self.next_sweep = 0
        self.statements = None
        self._eligibility_cache = OrderedDict()
        self._eligibility_lock = Lock()

    def eligibility(self, entry_id):
        from read_cache import ledger_signature

        root = self.settings.ledger
        cached = None
        try:
            self.history.refresh()
            sig = (ledger_signature(root), self.history.head, entry_id)
            with self._eligibility_lock:
                cached = self._eligibility_cache.get(sig)
                if cached is not None:
                    self._eligibility_cache.move_to_end(sig)
        except FileNotFoundError:
            cached = None
        if cached is not None:
            for source in cached["evidence_paths"]:
                safe_evidence(root, source)
            return self._finalize_status(cached)
        with ledger_lock(root):
            self.history.refresh()
            sig = (ledger_signature(root), self.history.head, entry_id)
            docs = load_readonly(root)
            entry = next((e for e in entries(docs) if e["id"] == entry_id), None)
            if not entry:
                raise ValueError("Unknown entry")
            static = self._entry_static_status(docs, entry, records(root))
        with self._eligibility_lock:
            self._eligibility_cache[sig] = static
            self._eligibility_cache.move_to_end(sig)
            while len(self._eligibility_cache) > 64:
                self._eligibility_cache.popitem(last=False)
        return self._finalize_status(static)

    def _entry_static_status(
        self, documents, entry, lines, *, before=None, history=None, evidence_root=None
    ):
        history = self.history if history is None else history
        history.refresh()
        root = self.settings.ledger
        settings = limits(read_manifest(root)) if before is None else before
        added = history.get(entry["id"], lines)
        covered = coverage(documents, root, entry)
        until = (
            (
                datetime.fromisoformat(added) + timedelta(days=settings["delete_days"])
            ).isoformat()
            if added
            else None
        )
        reserved = []
        link = entry.get("rule")
        rule = next(
            (
                r
                for r in documents[root / "data/forecast.json"]
                if r["id"] == (link or {}).get("id")
            ),
            None,
        )
        if rule and not any(
            e["id"] != entry["id"] and e.get("rule") == link for e in entries(documents)
        ):
            bill = paid_bill(lines, entry["id"])
            if bill:
                reserved = [
                    s
                    for s in bill["evidence"]
                    if s not in (rule["bill"] or {}).get("evidence", [])
                ]
        owned, kept = file_plan(
            documents, root, entry, reserved, evidence_root=evidence_root
        )
        return dict(
            entry_id=entry["id"],
            description=entry["description"],
            version=entry_hash(entry),
            covered=covered,
            added_at=added,
            delete_until=until,
            limits=settings,
            files=tuple(owned),
            kept=tuple(kept),
            evidence_paths=tuple((*owned, *(k["path"] for k in kept))),
            rule=entry.get("rule"),
        )

    def _finalize_status(self, static):
        now = utc(self.clock)
        settings = static["limits"]
        added = static["added_at"]
        until = static["delete_until"]
        covered = static["covered"]
        reason = covered
        if not reason and not added:
            reason = "The addition time is unknown. Entries from the first ledger commit cannot be deleted."
        if not reason and now >= datetime.fromisoformat(until):
            reason = "The Delete window has passed."
        return dict(
            entry_id=static["entry_id"],
            description=static["description"],
            version=static["version"],
            offered=reason is None,
            reason=reason,
            lock="statement" if covered else "clock",
            added_at=added,
            delete_until=until,
            restore_until=(now + timedelta(days=settings["trash_days"])).isoformat(),
            limits=settings,
            files=list(static["files"]),
            kept=[dict(k) for k in static["kept"]],
            rule=static["rule"],
        )

    def entry_status(
        self, documents, entry, lines, *, before=None, history=None, evidence_root=None
    ):
        return self._finalize_status(
            self._entry_static_status(
                documents,
                entry,
                lines,
                before=before,
                history=history,
                evidence_root=evidence_root,
            )
        )

    def listing(self, *, documents=None, settings=None, runtime=None):
        root = self.settings.ledger
        settings = settings if settings is not None else limits(read_manifest(root))
        docs = documents if documents is not None else load_readonly(root)
        if runtime is None:
            runtime = (
                self.drafts.all(include_discarded=True),
                self.statements.all() if self.statements else [],
            )
        drafts, statements = runtime
        rows = [
            dict(
                id=item["id"],
                kind="entry",
                description=item["entry"]["description"],
                removed_at=item["removed-at"],
                reason=item["reason"],
                owned_files=[f["original"] for f in item["files"]],
                kept_files=[f["path"] for f in item["kept"]],
                files=[f["original"] for f in item["files"]]
                + [f["path"] for f in item["kept"]],
                entry_id=item["entry"]["id"],
            )
            for item in docs.get(root / "data/trash.json", [])
        ]
        rows += [
            dict(
                id=d["id"],
                kind="queue",
                description=d["text"]
                or (d.get("correction") or {}).get("before", {}).get("description")
                or (d["files"][0]["original_name"] if d["files"] else "Files only"),
                removed_at=d["trashed_at"],
                reason=d.get("trash_reason", "Discarded"),
                files=[f["original_name"] for f in d["files"]],
            )
            for d in drafts
            if d.get("trashed_at")
        ]
        rows += [
            dict(
                id=s["id"],
                kind="statement",
                description=s["original_name"],
                removed_at=s["trashed_at"],
                reason=s.get("trash_reason", "Discarded"),
                files=[s["original_name"]],
            )
            for s in statements
            if s.get("trashed_at")
        ]
        for row in rows:
            row["expires_at"] = (
                datetime.fromisoformat(row["removed_at"])
                + timedelta(days=settings["trash_days"])
            ).isoformat()
        return dict(
            items=sorted(rows, key=lambda x: (x["removed_at"], x["id"]), reverse=True),
            limits=settings,
        )

    def preview(self, values, *, documents=None, lines=None, before=None, history=None):
        self.validate_limits(values)
        root = self.settings.ledger
        before = limits(read_manifest(root)) if before is None else before
        now = utc(self.clock)
        docs = load_readonly(root) if documents is None else documents
        trash, saved, token = self.affected_limits(values, before, docs, now)
        reopened = []
        if values["delete_days"] > before["delete_days"]:
            lines = records(root) if lines is None else lines
            history = self.history if history is None else history
            history.refresh()
            additions = {}
            for line in lines:
                if line["kind"] == "draft" and line.get("outcome") == "added":
                    additions.setdefault(line["entry_id"], line["time"])
            oldest = now - timedelta(days=values["delete_days"])
            newest = now - timedelta(days=before["delete_days"])
            for e in entries(docs):
                identity = e["id"]
                if identity in history.initial:
                    continue
                added = additions.get(identity) or history.times.get(identity)
                if (
                    added
                    and oldest < datetime.fromisoformat(added) <= newest
                    and not coverage(docs, root, e)
                ):
                    reopened.append(dict(id=identity, description=e["description"]))
        return dict(
            before=before,
            after=values,
            remove_now=trash,
            move_to_trash=saved,
            deletable_again=reopened,
            confirmation_token=token,
        )

    def affected_limits(self, values, before, documents, now):
        remove = values["trash_days"] < before["trash_days"]
        discard = values["saved_hours"] < before["saved_hours"]
        if not (remove or discard):
            return [], [], None
        with (
            self.drafts.mutex,
            self.statements.mutex if self.statements else nullcontext(),
        ):
            runtime = (
                self.drafts.all(include_discarded=True, release_expired_claim=False),
                self.statements.all() if self.statements else [],
            )
        trash = (
            [
                item
                for item in self.listing(
                    documents=documents, settings=before, runtime=runtime
                )["items"]
                if datetime.fromisoformat(item["removed_at"])
                + timedelta(days=values["trash_days"])
                <= now
            ]
            if remove
            else []
        )
        saved = (
            self.expired_saved(values["saved_hours"], now, runtime=runtime)
            if discard
            else []
        )
        token = (
            digest(
                [
                    before,
                    values,
                    sorted((i["id"], i["removed_at"]) for i in trash),
                    sorted((i["id"], i["version"]) for i in saved),
                ]
            )
            if trash or saved
            else None
        )
        return trash, saved, token

    def expired_saved(self, hours, now, *, runtime=None):
        if runtime is None:
            runtime = (
                self.drafts.all(),
                self.statements.all() if self.statements else [],
            )
        drafts, statements = runtime
        saved = [
            (d, d["text"])
            for d in drafts
            if d["state"] == "editing"
            and not any(
                d.get(key)
                for key in ("trashed_at", "discarded_until", "intake_complete")
            )
            and (d["text"].strip() or d["files"])
        ]
        saved += [
            (s, s["original_name"])
            for s in statements
            if s["state"] == "saved" and not s.get("trashed_at")
        ]
        items = []
        cutoff = now - timedelta(hours=hours)
        for item, label in saved:
            updated = item.get("updated_at", item["created_at"])
            if datetime.fromisoformat(updated) > cutoff:
                continue
            version = digest([updated, label, item.get("pieces"), item.get("files")])
            items.append(dict(id=item["id"], description=label, version=version))
        return items

    def expiry_body(self, body, docs, limits, now, runtime, expiry):
        if body["action"] == "queue-discard":
            if runtime is None:
                return None
            item = runtime["record"]
            items = ([item], []) if runtime["kind"] == "queue" else ([], [item])
            saved = self.expired_saved(limits["saved_hours"], now, runtime=items)
            return body if saved and saved[0]["version"] == expiry else None
        items = self.listing(documents=docs, settings=limits, runtime=runtime)["items"]
        eligible = self.expired_trash(items, now, expiry)
        return {**body, "items": list(eligible)} if eligible else None

    @staticmethod
    def expired_trash(items, now, versions):
        return {
            i["id"]: i["removed_at"]
            for i in items
            if datetime.fromisoformat(i["expires_at"]) <= now
            and (versions is None or versions.get(i["id"]) == i["removed_at"])
        }

    @staticmethod
    def validate_limits(values):
        # Settings choices let the owner trade a shorter cleanup window for more time to recover.
        if (
            not isinstance(values, dict)
            or set(values) != {"delete_days", "trash_days", "saved_hours"}
            or any(
                type(v) is not int
                or v
                not in ([12, 24, 72, 168] if k == "saved_hours" else [1, 3, 7, 14, 30])
                for k, v in values.items()
            )
        ):
            raise ValueError("Choose one of the offered time limits")

    def recover(self, store):
        for folder in store.root.iterdir():
            path = folder / "record.json"
            if not path.exists():
                continue
            record = json.loads(path.read_text())
            tx = Transaction(self.settings, store, record)
            if tx.journal.exists():
                tx.recover()
            if record.get("committed_result") and record.get("runtime_pending"):
                self.runtime(record["runtime_pending"])
                record.pop("runtime_pending")
                store.put(record)

    def runtime(self, changes):
        with self.drafts.mutex:
            for change in changes:
                if change.get("kind") == "statement":
                    if self.statements:
                        import shutil

                        if change.get("remove"):
                            shutil.rmtree(
                                self.statements.folder(change["id"]), ignore_errors=True
                            )
                        else:
                            with self.statements.mutex:
                                saved = self.statements.get(
                                    change["id"], include_discarded=True
                                )
                                saved.update(change["values"])
                                self.statements.put(saved, force=True)
                    continue
                try:
                    draft = self.drafts.get(change["id"], include_discarded=True)
                except FileNotFoundError:
                    continue
                if change.get("remove"):
                    import shutil

                    shutil.rmtree(self.drafts.folder(draft["id"]))
                else:
                    if change["values"].get("trashed_at"):
                        self.drafts.remove_unlocks(draft)
                        self.drafts.release_claim(draft)
                    for key in change.get("remove_keys", []):
                        draft.pop(key, None)
                    draft.update(change["values"])
                    self.drafts.put(draft)

    def write_runtime(self, body, *, expired=None):
        action = body["action"]

        def read_draft(identity):
            draft = self.drafts.get(
                identity, include_discarded=True, release_expired_claim=False
            )
            if (
                draft.get("claim")
                and datetime.fromisoformat(draft["claim"]["expires_at"])
                <= self.drafts.clock()
            ):
                self.drafts.release_claim(draft)
                if expired is not None:
                    expired.append(identity)
            return draft

        with self.drafts.mutex:
            if action.startswith("queue-"):
                identity = body.get("item_id", "")
                try:
                    return dict(kind="queue", record=read_draft(identity))
                except FileNotFoundError:
                    if self.statements:
                        try:
                            statement = self.statements.get(
                                identity, include_discarded=True
                            )
                            # The published data view can decorate the receipt while
                            # the session record itself is unchanged.
                            statement.pop("result", None)
                            return dict(kind="statement", record=statement)
                        except FileNotFoundError:
                            pass
                return None
            drafts = [
                read_draft(path.parent.name)
                for path in sorted(self.drafts.root.glob("*/draft.json"))
            ]
            if action == "delete":
                return [
                    dict(id=d["id"], receipt_reading=d["receipt_reading"])
                    for d in drafts
                    if d.get("receipt_reading", {}).get("entry_id")
                    == body.get("entry_id")
                ]
            selected = body["items"]
            return (
                [d for d in drafts if d["id"] in selected and d.get("trashed_at")],
                [
                    s
                    for s in self.statements.all()
                    if s["id"] in selected and s.get("trashed_at")
                ]
                if self.statements
                else [],
            )

    def plan_write(
        self,
        docs,
        lines,
        body,
        context,
        now,
        hashed,
        inputs,
        runtime,
        *,
        session=None,
        before=None,
        history=None,
        checks=(),
    ):
        """Project facts from the locked ledger and Queue inputs."""
        root = self.settings.ledger
        action = body["action"]
        command = dict(
            action=action.replace("-", "_"),
            reason=body.get("reason", ""),
            request_hash=hashed,
        )
        if action == "delete":
            command.update(entry_id=body.get("entry_id"), version=body.get("version"))
        elif action == "remove":
            command["items"] = body.get("items")
        else:
            command["item_id"] = body.get("item_id")

        def snapshot():
            if action == "delete":
                facts = self.delete_facts(
                    docs, lines, body, before=before, history=history
                )
                if (
                    facts.get("added_at")
                    and not facts["expired"]
                    and not facts["coverage"]
                    and not any(facts["files"].values())
                ):
                    facts["receipt_readings"] = runtime
            elif action == "restore":
                facts = self.restore_facts(docs, lines, body)
            elif action == "remove":
                facts = self.remove_facts(
                    docs, body, before or limits(read_manifest(root)), runtime
                )
            else:
                days = (before or limits(read_manifest(root)))["trash_days"]
                facts = dict(
                    kind="queue",
                    item=runtime,
                    statements_available=self.statements is not None,
                    discard_until=(now + timedelta(days=days)).isoformat()
                    if action == "queue-discard"
                    else "",
                )
            documents = (
                {}
                if facts["kind"] == "queue"
                else {
                    str(path.relative_to(root)): value for path, value in docs.items()
                }
            )
            versions = session.versions("ledger") if session else inputs.expected
            return dict(versions=versions, documents=documents, retention=facts)

        if session:
            return session.plan(
                "retention", command, snapshot, context, key=hashed, checks=checks
            )
        return plan_format2(
            "retention", command, snapshot, context, lambda _: inputs.read()
        )

    def delete_facts(self, docs, lines, body, *, before=None, history=None):
        root = self.settings.ledger
        entry = next(
            (e for e in entries(docs) if e["id"] == body.get("entry_id")), None
        )
        version = entry_hash(entry) if entry else None
        facts = dict(
            kind="delete",
            current_version=version,
            expired=False,
            files={},
            receipt_readings=[],
        )
        if not entry or version != body.get("version"):
            return facts
        history = history or self.history
        history.refresh()
        added = history.get(entry["id"], lines)
        days = (before or limits(read_manifest(root)))["delete_days"]
        facts.update(
            added_at=added,
            coverage=coverage(docs, root, entry),
            expired=bool(
                added
                and utc(self.clock)
                >= datetime.fromisoformat(added) + timedelta(days=days)
            ),
            files={
                source: path_error(safe_evidence, root, source)
                for source in entry["evidence"]
                if source.startswith("Bills/")
            },
        )
        if (
            facts["coverage"]
            or not added
            or facts["expired"]
            or any(facts["files"].values())
        ):
            return facts
        if entry["rule"]:
            candidate = [e for e in entries(docs) if e["id"] != entry["id"]]
            if not any(e["rule"] == entry["rule"] for e in candidate):
                facts["paid_bill"] = paid_bill(lines, entry["id"])
            facts["paired_rule"] = paired_rule(lines, entry)
            facts["estimate"] = self.estimate_facts(docs, lines, entry, candidate)
        return facts

    def restore_facts(self, docs, lines, body):
        root = self.settings.ledger
        item = next(
            (
                i
                for i in docs.get(root / "data/trash.json", [])
                if i["id"] == body.get("item_id")
            ),
            None,
        )
        facts = dict(kind="restore", files={})
        if item is None:
            return facts
        entry = item["entry"]
        facts["coverage"] = coverage(docs, root, entry, restoring=True)
        if facts["coverage"]:
            return facts
        for file in item["files"]:
            facts["files"][file["stored"]] = path_error(self.trash_file, file["stored"])
            target = root / file["original"]
            facts["files"][file["original"]] = (
                "The original evidence path is occupied; restore cannot replace it"
                if target.exists() or target.is_symlink()
                else path_error(self.safe_target, target)
            )
        for file in item["kept"]:
            facts["files"][file["path"]] = path_error(safe_evidence, root, file["path"])
        if not any(facts["files"].values()) and entry["rule"]:
            path = root / f"data/expenses/{entry['date'][:4]}.json"
            rows = list(docs.get(path, []))
            rows.insert(restore_index(rows, entry, item["index"]), entry)
            facts["paid_bill"] = paid_bill(lines, entry["id"])
            facts["paired_rule"] = paired_rule(lines, entry)
            facts["estimate"] = self.estimate_facts({**docs, path: rows}, lines, entry)
        return facts

    def estimate_facts(self, docs, lines, entry, candidate=None):
        """Use the shared recurring-payment selector and exact decimal estimate."""
        link = entry["rule"]
        root = self.settings.ledger
        rule = next(
            (
                r
                for r in docs[root / "data/forecast.json"]
                if link and r["id"] == link["id"]
            ),
            None,
        )
        if not rule or rule["amount"] != "varies":
            return None
        from recurring import recompute_estimate

        projected = deepcopy(rule)
        ignored = ignored_entries(lines)
        actual = entries(docs) if candidate is None else candidate
        recompute_estimate(
            projected,
            [e for e in actual if e["id"] not in ignored],
            docs[root / "data/accounts.json"]["accounts"],
        )
        return dict(postings=[p["amount"] for p in projected["postings"]])

    def remove_facts(self, docs, body, settings, runtime):
        facts = dict(
            kind="remove",
            selection_valid=runtime is not None,
            listing=[],
            trash_files={},
            bill_files=[],
        )
        if runtime is None:
            return facts
        root = self.settings.ledger
        selected = body["items"]
        listing = self.listing(documents=docs, settings=settings, runtime=runtime)[
            "items"
        ]
        facts["listing"] = [item for item in listing if item["id"] in selected]
        listed = {item["id"]: item for item in facts["listing"]}
        if any(identity not in listed for identity in selected):
            return facts
        for item in docs.get(root / "data/trash.json", []):
            if item["id"] in selected:
                for file in item["files"]:
                    facts["trash_files"][file["stored"]] = path_error(
                        self.trash_file, file["stored"]
                    )
        removed_sources = {
            source
            for identity in selected
            for source in listed[identity]["files"]
            if listed[identity]["kind"] == "entry" and source.startswith("Bills/")
        }
        facts["bill_files"] = [
            dict(path=source, error=path_error(safe_evidence, root, source))
            for source in removed_sources
            if (root / source).is_file()
        ]
        return facts

    @property
    def settle_folder(self):
        return self.drafts.root / "format3-settle"

    def runtime_record(self, change):
        identity = change["id"]
        if change.get("kind") == "statement":
            assert self.statements is not None
            return self.statements.get(identity, include_discarded=True)
        return self.drafts.get(
            identity, include_discarded=True, release_expired_claim=False
        )

    @staticmethod
    def discard_version(draft):
        # The marker prevents a new claim. A poll may still release an expired one.
        return [
            draft.get(key)
            for key in ("state", "updated_at", "trashed_at", "discard_requested")
        ]

    def settle(self, receipts, path=None):
        """With the ledger writer lock held, finish matching runtime effects of durable saves."""
        from format3_activation import sync
        from shutil import rmtree

        for intent in (path,) if path else sorted(self.settle_folder.glob("*.json")):
            if not intent.exists():
                continue
            key, effects = json.loads(intent.read_bytes())
            if any(
                row["kind"] == "format3" and row["request_hash"] == key
                for row in receipts(intent.stem)
            ):
                with (
                    self.drafts.mutex,
                    self.statements.mutex if self.statements else nullcontext(),
                ):
                    for change, expected in effects:
                        parked = intent.with_suffix(f".{change['id']}.removed")
                        if change.get("remove") and parked.exists():
                            rmtree(parked)
                            continue
                        try:
                            current = self.runtime_record(change)
                        except FileNotFoundError:
                            continue
                        version = (
                            self.discard_version(current)
                            if isinstance(expected, list)
                            else digest(current)
                        )
                        if version != expected:
                            if current.get("discard_requested") == intent.stem:
                                current.pop("discard_requested")
                                self.drafts.put(current)
                                sync(self.drafts.folder(current["id"]))
                            continue
                        values = change.get("values", {})
                        if (
                            current["state"] == "added"
                            and values.get("state", "added") != "added"
                        ):
                            continue
                        owner = (
                            self.statements
                            if change.get("kind") == "statement"
                            else self.drafts
                        )
                        assert owner is not None
                        folder = owner.folder(change["id"])
                        if change.get("remove"):
                            folder.rename(parked)
                            sync(folder.parent)
                            sync(parked.parent)
                            rmtree(parked)
                        else:
                            self.runtime([change])
                            sync(folder)
            intent.unlink()
            sync(intent.parent)

    def operate_format3(self, op_id, body, *, claim_token, expiry):
        from format3_activation import atomic_write, sync
        from format3_server import after_commit
        from ledger_writer import LedgerWriter, supported
        from read_cache import committed_inputs

        action = body.get("action")
        if not isinstance(action, str) or not supported(
            RETENTION_ACTIONS.get(action), True
        ):
            raise ValueError("This retention operation needs a format 3 writer.")
        root, hashed = self.settings.ledger, digest(body)
        path = self.settle_folder / (op_id + ".json")

        def settle_saved(result, _revision):
            self.settle(lambda operation: session.store.receipts(operation), path)
            return result

        writer = LedgerWriter(
            root, post_commit=(settle_saved, after_commit(self.settings))
        )
        with writer.session() as session:
            if (prior := session.prior(op_id, hashed)) is not None:
                result = session.committed({**prior, "replayed": True})
                approved = None
                if action == "settings":
                    try:
                        approved = next(
                            row["audit"]["details"]
                            for row in session.store.receipts(op_id)
                            if row["request_hash"] == hashed and row["audit"]
                        )
                    except Exception:
                        logging.getLogger(__name__).exception(
                            "Retention cleanup was deferred"
                        )
                return result, approved
            policy(self.settings)
            now = utc(self.clock)
            local = client_context(body.get("client_time"), body.get("client_zone"))

            docs = (
                session.absolute_documents("ledger.json")
                if action.startswith("queue-")
                else session.absolute_documents()
            )
            before = limits(docs[root / "ledger.json"])
            lines, history = [], None
            if action in ("settings", "delete", "restore"):
                _, _, lines, _, origins = committed_inputs(
                    root, paths=[], audit=True, entry_origins=action != "restore"
                )
                history = history_from_origins(root, origins)

            if action == "settings":
                preview = self.preview(
                    body.get("limits"),
                    documents=docs,
                    lines=lines,
                    before=before,
                    history=history,
                )

                def unchanged(_plan):
                    _, _, token = self.affected_limits(
                        preview["after"], before, docs, utc(self.clock)
                    )
                    if token != preview["confirmation_token"]:
                        raise ValueError(
                            "Confirm the items affected by these time limits before saving."
                        )

                save = session.plan(
                    "retention",
                    dict(
                        action="set_time_limits",
                        limits=body["limits"],
                        reason=body.get("reason", ""),
                        confirmation_token=body.get("confirmation_token"),
                        request_hash=hashed,
                    ),
                    lambda: dict(
                        versions=session.versions("ledger"),
                        documents=session.documents("ledger.json"),
                        retention=preview,
                    ),
                    lambda: planning_context(op_id, now, local),
                    key=hashed,
                    checks=(unchanged,),
                )
                return save(), preview

            selection = body.get("items")
            reads_runtime = action in ("delete", "queue-discard", "queue-restore") or (
                action == "remove"
                and isinstance(selection, list)
                and selection
                and all(isinstance(item, str) for item in selection)
                and len(set(selection)) == len(selection)
            )
            intake = body
            runtime = self.write_runtime(body) if reads_runtime else None
            expected = digest(runtime)
            if action.startswith("queue-") and runtime:
                item = runtime["record"]
                if item.get("discard_requested") not in (None, False, op_id):
                    raise ValueError("This item is already waiting to move to Trash")
                if (
                    action == "queue-restore"
                    and body.get("version") is not None
                    and item.get("trashed_at") != body["version"]
                ):
                    raise ValueError(
                        "The Trash item changed. Open it again before restoring."
                    )
                if claim_token and action == "queue-discard" and item.get("claim"):
                    self.drafts.require_claim(item, claim_token, renew=False)
                    self.drafts.release_claim(item)
            if action == "remove" and "versions" in body:
                seen = body["versions"]
                current = {
                    item["id"]: item["trashed_at"]
                    for group in runtime or ()
                    for item in group
                }
                if not isinstance(seen, dict) or any(
                    current.get(i) != v for i, v in seen.items()
                ):
                    raise ValueError(
                        "A selected Trash item changed. Open it again before removing it."
                    )
            if expiry is not None:
                body = self.expiry_body(body, docs, before, now, runtime, expiry)
                if body is None:
                    return None, None

            reserved = None

            def write_intent(plan):
                nonlocal reserved
                changes = plan.get("runtime", [])
                if not changes:
                    return
                with (
                    self.drafts.mutex,
                    self.statements.mutex if self.statements else nullcontext(),
                ):
                    if digest(self.write_runtime(intake)) != expected:
                        raise ValueError(
                            "The Queue item changed. Open it again before saving."
                        )
                    effects = []
                    for change in changes:
                        current = self.runtime_record(change)
                        if action == "queue-discard" and change.get("kind") == "queue":
                            change.setdefault("remove_keys", []).append(
                                "discard_requested"
                            )
                            if expiry is not None:
                                reserved = current["id"]
                                current["discard_requested"] = op_id
                                self.drafts.put(current)
                            sync(self.drafts.folder(current["id"]))
                            effects.append((change, self.discard_version(current)))
                        else:
                            effects.append((change, digest(current)))
                    self.settle_folder.mkdir(exist_ok=True)
                    sync(self.drafts.root)
                    atomic_write(path, json.dumps((hashed, effects)).encode())

            save = self.plan_write(
                docs,
                lines,
                body,
                lambda: planning_context(op_id, now, local),
                now,
                hashed,
                None,
                runtime,
                session=session,
                before=before,
                history=history,
                checks=(write_intent,),
            )
            try:
                return save(), None
            except Exception:
                if path.exists():
                    path.unlink()
                    sync(path.parent)
                if reserved:
                    with self.drafts.mutex:
                        current = self.drafts.get(reserved, release_expired_claim=False)
                        if current.get("discard_requested") == op_id:
                            current.pop("discard_requested")
                            self.drafts.put(current)
                raise

    def operate(self, op_id, body, *, claim_token="", expiry=None):
        sqlite = activated(self.settings.ledger)
        result, approved = self._operate(
            op_id, body, claim_token=claim_token, expiry=expiry, sqlite=sqlite
        )
        if approved and (approved.get("move_to_trash") or approved.get("remove_now")):
            try:
                self.sweep(force=True, approved=approved)
            except Exception:
                if not sqlite:
                    raise
                logging.getLogger(__name__).exception("Retention cleanup was deferred")
        if not sqlite and result is not None and not result.get("replayed"):
            return refresh(self.settings, result)
        return result

    def _operate(self, op_id, body, *, claim_token, expiry, sqlite):
        if not re.fullmatch("[a-f0-9]{32}", op_id):
            raise ValueError("Use a unique operation id")
        fields = {
            "action",
            "entry_id",
            "version",
            "item_id",
            "items",
            "reason",
            "limits",
            "confirmation_token",
            "client_time",
            "client_zone",
        }
        if sqlite:
            fields.add("versions")
        if not isinstance(body, dict) or set(body) - fields:
            raise ValueError("Unknown retention field")
        if (
            not isinstance(body.get("reason", ""), str)
            or len(body.get("reason", "")) > 10000
        ):
            raise ValueError("Enter a short reason")
        if sqlite:
            return self.operate_format3(
                op_id, body, claim_token=claim_token, expiry=expiry
            )
        root = self.settings.ledger
        store = RetentionRecords(root)
        hashed = digest(body)
        action = body.get("action")
        context = client_context(body.get("client_time"), body.get("client_zone"))
        now = utc(self.clock)
        reason = body.get("reason", "")
        runtime = []
        moves = []
        removals = []
        with ledger_lock(root) as fd, ExitStack() as expiry_locks:
            policy(self.settings)
            self.recover(store)
            operation = dict(id=op_id)
            tx = Transaction(self.settings, store, operation)
            ready = tx.clean()
            lines = records(root)
            prior = next(
                (
                    r
                    for r in lines
                    if r["kind"] == "retention" and r["operation_id"] == op_id
                ),
                None,
            )
            if prior:
                if prior["request_hash"] != hashed:
                    raise ValueError(
                        "This operation id was used for a different action"
                    )
                approved = prior["details"] if action == "settings" else None
                return {**prior["result"], "replayed": True}, approved
            if not ready:
                raise LedgerBusy("Waiting for a clean ledger before changing retention")
            docs = load(root)
            if expiry is not None:
                # Keep runtime edits out until the checked cleanup has been published.
                expiry_locks.enter_context(self.drafts.mutex)
                if self.statements:
                    expiry_locks.enter_context(self.statements.mutex)
                current_limits, now = limits(read_manifest(root)), utc(self.clock)
            runtime_state, runtime_inputs, expired = None, None, []
            selected_items = body.get("items")
            if action in ("delete", "queue-discard", "queue-restore") or (
                action == "remove"
                and isinstance(selected_items, list)
                and selected_items
                and len(set(selected_items)) == len(selected_items)
            ):
                runtime_state = self.write_runtime(body, expired=expired)
                runtime_inputs = WriteInputs(
                    lambda body=body: {
                        "retention_runtime": digest(self.write_runtime(body))
                    },
                    expected={"retention_runtime": digest(runtime_state)},
                )
                if (
                    claim_token
                    and action == "queue-discard"
                    and runtime_state
                    and runtime_state["kind"] == "queue"
                ):
                    draft = runtime_state["record"]
                    if draft.get("claim"):
                        self.drafts.require_claim(draft, claim_token, renew=False)
                    self.drafts.release_claim(
                        draft
                    )  # Project the checked discard in memory.
            inputs = (
                WriteInputs(
                    lambda: tx.inputs.read() | runtime_inputs.read(),
                    expected=tx.inputs.expected | runtime_inputs.expected,
                )
                if runtime_inputs
                else tx.inputs
            )

            def release_expired_claims():
                # Planning projects lease expiry in memory. Persist it after checking the pins.
                for identity in expired:
                    try:
                        self.drafts.get(identity, include_discarded=True)
                    except FileNotFoundError:
                        pass

            if expiry is not None:
                body = self.expiry_body(
                    body, docs, current_limits, now, runtime_state, expiry
                )
                if body is None:
                    return None, None
            before_rules = deepcopy(docs[root / "data/forecast.json"])
            trash = docs.setdefault(root / "data/trash.json", [])
            selected = []
            details = {}
            result = {}
            title = ""
            event_action = action

            try:
                native = (
                    self.plan_write(
                        docs,
                        lines,
                        body,
                        lambda: planning_context(op_id, now, context),
                        now,
                        hashed,
                        inputs,
                        runtime_state,
                    )
                    if action
                    in ("delete", "restore", "remove", "queue-discard", "queue-restore")
                    else None
                )
            except WriteRefusal:
                if action == "remove" or action.startswith("queue-"):
                    release_expired_claims()
                raise
            if native:
                pass  # The checked adapter applies the plan below.
            elif action == "delete":
                entry = next(
                    (e for e in entries(docs) if e["id"] == body.get("entry_id")), None
                )
                require_version(entry, body.get("version"))
                status = self.entry_status(docs, entry, lines)
                if not status["offered"]:
                    raise ValueError(status["reason"])
                selected = [entry["id"]]
                index = docs[root / f"data/expenses/{entry['date'][:4]}.json"].index(
                    entry
                )
                docs[root / f"data/expenses/{entry['date'][:4]}.json"].remove(entry)
                for link in payment_links(lines, entry):
                    rule = next(
                        (
                            r
                            for r in docs[root / "data/forecast.json"]
                            if r["id"] == (link or {}).get("id")
                        ),
                        None,
                    )
                    if rule:
                        others = [e for e in entries(docs) if e.get("rule") == link]
                        if not others:
                            rule["date"] = rule["schedule"]["from"] = min(
                                rule["date"], link["occurrence"]
                            )
                            rule["date"] = rule["schedule"]["from"] = occurrence(rule)
                            bill = paid_bill(lines, entry["id"])
                            if bill:
                                if rule["bill"] and rule["bill"] != bill:
                                    raise ValueError(
                                        "A newer bill is saved; remove it before deleting this payment"
                                    )
                                rule["bill"] = deepcopy(bill)
                                rule["date"] = rule["schedule"]["from"] = bill[
                                    "occurrence"
                                ]
                                if occurrence(rule) != bill["occurrence"]:
                                    rule["schedule"]["anchor-day"] = int(
                                        bill["occurrence"][-2:]
                                    )
                        self.estimate(docs, rule, lines)
                # A restored bill can retain evidence formerly cited by its payment alone.
                owned, kept = file_plan(docs, root, entry)
                files = [
                    dict(
                        original=source,
                        stored=f"data/trash-files/{op_id}/{i}-{Path(source).name}",
                    )
                    for i, source in enumerate(owned)
                ]
                moves = [(root / f["original"], root / f["stored"]) for f in files]
                links = {}
                for other in entries(docs):
                    if any(
                        p["id"] == entry["id"] for p in other["possible-duplicate-of"]
                    ):
                        links[other["id"]] = deepcopy(other["possible-duplicate-of"])
                        other["possible-duplicate-of"] = [
                            p
                            for p in other["possible-duplicate-of"]
                            if p["id"] != entry["id"]
                        ]
                item = {
                    "id": op_id,
                    "entry": deepcopy(entry),
                    "removed-at": now.isoformat(),
                    "added-at": status["added_at"],
                    "reason": reason,
                    "index": index,
                    "files": files,
                    "kept": kept,
                    "rule-changes": rule_changes(
                        before_rules, docs[root / "data/forecast.json"]
                    ),
                    "duplicate-links": links,
                }
                trash.append(item)
                details = deepcopy(item)
                event_action = "deleted"
                title = f"Delete {entry['description']} via dashboard"
                for d in self.drafts.all(include_discarded=True):
                    if d.get("receipt_reading", {}).get("entry_id") == entry["id"]:
                        runtime.append(
                            dict(
                                id=d["id"],
                                values=dict(
                                    receipt_reading={
                                        **d["receipt_reading"],
                                        "state": "cancelled",
                                        "message": "Entry moved to Trash.",
                                    }
                                ),
                            )
                        )
                result = dict(
                    item_id=op_id,
                    entry_id=entry["id"],
                    description=entry["description"],
                )
            elif action == "restore":
                item = next((i for i in trash if i["id"] == body.get("item_id")), None)
                if not item:
                    raise ValueError("This entry is no longer in Trash")
                selected = [item["id"]]
                entry = deepcopy(item["entry"])
                refused = coverage(docs, root, entry, restoring=True)
                if refused:
                    event_action = "restore-refused"
                    details = dict(reason=refused, entry=entry)
                    result = dict(refused=True, reason=refused, item_id=item["id"])
                    title = f"Refuse restore {entry['description']} via dashboard"
                else:
                    if any(e["id"] == entry["id"] for e in entries(docs)):
                        raise ValueError("This entry already exists")
                    for f in item["files"]:
                        old = self.trash_file(f["stored"])
                        target = root / f["original"]
                        if target.exists() or target.is_symlink():
                            raise ValueError(
                                "The original evidence path is occupied; restore cannot replace it"
                            )
                        self.safe_target(target)
                        moves.append((old, target))
                    for f in item["kept"]:
                        safe_evidence(root, f["path"])
                    rows = docs.setdefault(
                        root / f"data/expenses/{entry['date'][:4]}.json", []
                    )
                    # Reinsert at its original same-day position, never after a closing assertion.
                    rows.insert(restore_index(rows, entry, item["index"]), entry)
                    for identity, links in item["duplicate-links"].items():
                        other = next(
                            (e for e in entries(docs) if e["id"] == identity), None
                        )
                        if other:
                            other["possible-duplicate-of"] = sorted(
                                {
                                    p["id"]: p
                                    for p in [*other["possible-duplicate-of"], *links]
                                    if any(e["id"] == p["id"] for e in entries(docs))
                                }.values(),
                                key=lambda p: p["id"],
                            )
                    for link in payment_links(lines, entry):
                        from recurring import advance

                        rule = next(
                            r
                            for r in docs[root / "data/forecast.json"]
                            if r["id"] == link["id"]
                        )
                        bill = paid_bill(lines, entry["id"])
                        if bill and rule["bill"] == bill:
                            rule["bill"] = None
                        through = max(
                            [
                                link["occurrence"],
                                *[
                                    e["rule"]["occurrence"]
                                    for e in entries(docs)
                                    if (e["rule"] or {}).get("id") == rule["id"]
                                ],
                            ]
                        )
                        # An intervening rule edit or newer bill may already put
                        # its next occurrence beyond this restored payment.
                        change = next(
                            (c for c in item["rule-changes"] if c["id"] == rule["id"]),
                            None,
                        )
                        if (
                            change
                            and change["before"]
                            and change["after"]
                            and not rule["bill"]
                            and rule["schedule"] == change["after"]["schedule"]
                        ):
                            rule.update(
                                date=change["before"]["date"],
                                schedule=deepcopy(change["before"]["schedule"]),
                            )
                        elif rule["date"] <= through:
                            rule.update(advance(rule, through))
                        self.estimate(docs, rule, lines)
                    trash.remove(item)
                    details = dict(
                        entry=entry,
                        files_restored=[f["original"] for f in item["files"]],
                        rule_changes=rule_changes(
                            before_rules, docs[root / "data/forecast.json"]
                        ),
                    )
                    event_action = "restored"
                    title = f"Restore {entry['description']} via dashboard"
                    result = dict(
                        entry_id=entry["id"],
                        description=entry["description"],
                        item_id=item["id"],
                    )
            elif action in ("queue-discard", "queue-restore"):
                with self.drafts.mutex:
                    try:
                        d = self.drafts.get(
                            body.get("item_id", ""),
                            include_discarded=True,
                            release_expired_claim=False,
                        )
                        kind = "queue"
                    except FileNotFoundError:
                        if not self.statements:
                            raise ValueError("Unknown Queue item")
                        try:
                            d = self.statements.get(
                                body.get("item_id", ""), include_discarded=True
                            )
                            kind = "statement"
                        except FileNotFoundError:
                            raise ValueError(
                                "This Queue item is no longer available"
                            ) from None
                    if (
                        d["state"] in ("applied", "already_filed")
                        or d["state"] == "added"
                        and not d.get("statement_file")
                        or d.get("intake_complete")
                    ):
                        raise ValueError(
                            "Added entries leave the Queue; use the entry inspector"
                        )
                    if kind == "statement" and (
                        d.get("apply_started") or d["state"] == "applying"
                    ):
                        raise ValueError(
                            "The checked apply has started; wait for it to finish"
                        )
                    if (
                        kind == "queue"
                        and action == "queue-discard"
                        and d.get("correction_save")
                    ):
                        raise ValueError(
                            "Save is in progress; check its result before discarding this item"
                        )
                    if kind == "queue" and (
                        d["state"] == "working"
                        or runtime_state is None
                        or runtime_state["record"].get("claim")
                    ):
                        raise ValueError(
                            "Release the form or wait for the reading to finish"
                        )
                    restore = action == "queue-restore"
                    if restore != bool(d.get("trashed_at")):
                        raise ValueError("The item is not in the expected location")
                    values = (
                        dict(
                            state="editing",
                            updated_at=now.isoformat(),
                            trashed_at=None,
                            discarded_until=None,
                            trash_reason=None,
                            claim=None,
                            proposal=None,
                            usual_payment=None,
                            bill_request=None,
                            hand_form=None,
                            correction=None,
                            refusal=None,
                            waiting=None,
                            error=None,
                            result=None,
                        )
                        if restore
                        else dict(
                            trashed_at=now.isoformat(),
                            discarded_until=(
                                now
                                + timedelta(
                                    days=limits(read_manifest(root))["trash_days"]
                                )
                            ).isoformat(),
                            trash_reason=reason or "Discarded",
                        )
                    )
                    if restore and kind == "queue" and d.get("correction"):
                        # Restore is the exact unsaved edit/proposal, never unsent Add words.
                        values = dict(
                            state="question",
                            updated_at=now.isoformat(),
                            trashed_at=None,
                            discarded_until=None,
                            trash_reason=None,
                            claim=None,
                            error=None,
                            waiting=None,
                        )
                    if (
                        restore
                        and kind == "queue"
                        and d.get("ledger_fix", {}).get("state")
                        in ("queued", "working", "failed")
                    ):
                        values.update(state="failed")
                        if d["ledger_fix"]["state"] in ("queued", "working"):
                            values["ledger_fix"] = {
                                **d["ledger_fix"],
                                "state": "failed",
                                "message": "This proposal was stopped. Retry to ask the agent again, or discard it.",
                            }
                    if kind == "statement":
                        values.update(
                            state="saved" if restore else d["state"],
                            cancelled=True,
                            generation=d.get("generation", 0) + 1,
                        )
                    runtime = [dict(id=d["id"], kind=kind, values=values)]
                    if kind == "queue":
                        runtime[0]["remove_keys"] = ["correction_save"]
                    if restore and kind == "queue" and not d.get("correction"):
                        # A restored item is unsent words, not a replay of its
                        # former checked/hand-finished payment or correction.
                        runtime[0]["remove_keys"] += [
                            "usual_payment",
                            "usual_rule_hash",
                            "usual_request",
                            "bill_request",
                            "finished_by",
                            "account_consent",
                            "intake_result",
                            "intake_receipts",
                            "payment_attachments",
                            "hand_reason",
                            "correction",
                            "refusal",
                        ]
                        for key in runtime[0]["remove_keys"]:
                            values.pop(key, None)
                    if restore and kind == "queue" and d.get("correction"):
                        runtime[0]["remove_keys"] += [
                            "claim",
                            "hand_checks",
                            "account_consent",
                        ]
                        values.pop("claim", None)
                    selected = [d["id"]]
                    details = dict(
                        text=d.get("text", ""),
                        files=[f["original_name"] for f in d["files"]]
                        if kind == "queue"
                        else [d["original_name"]],
                        reason=reason,
                    )
                    event_action = "queue-restored" if restore else "queue-trashed"
                    title = (
                        "Restore" if restore else "Discard"
                    ) + " Queue item via dashboard"
                    result = dict(item_id=d["id"])
            elif action == "remove":
                selected = body.get("items")
                if (
                    not isinstance(selected, list)
                    or not selected
                    or len(set(selected)) != len(selected)
                ):
                    raise ValueError("Choose unique Trash items")
                listed = {i["id"]: i for i in self.listing()["items"]}
                if any(i not in listed for i in selected):
                    raise ValueError("A selected item is no longer in Trash")
                details = dict(items=[listed[i] for i in selected])
                for item in list(trash):
                    if item["id"] not in selected:
                        continue
                    removals.extend(self.trash_file(f["stored"]) for f in item["files"])
                    trash.remove(item)
                    for rule in docs[root / "data/forecast.json"]:
                        for field in ("origin", "removal"):
                            if rule[field]:
                                rule[field]["entry-ids"] = [
                                    i
                                    for i in rule[field]["entry-ids"]
                                    if i != item["entry"]["id"]
                                ]
                # A shared file may have stayed in Bills for another trashed entry.
                # Remove it only when no live or remaining Trash record cites it.
                removed_sources = {
                    source
                    for item in details["items"]
                    if item["kind"] == "entry"
                    for source in item["files"]
                    if source.startswith("Bills/")
                }
                for source in removed_sources:
                    if (root / source).is_file() and not any(
                        cited(value, source) for value in docs.values()
                    ):
                        removals.append(safe_evidence(root, source))
                runtime = [
                    dict(id=i, kind=listed[i]["kind"], remove=True)
                    for i in selected
                    if listed[i]["kind"] != "entry"
                ]
                event_action = "removed-for-good"
                title = f"Remove {len(selected)} entries for good via dashboard"
                result = dict(removed=selected)
            elif action == "settings":
                preview = self.preview(body.get("limits"), documents=docs, lines=lines)
                token = preview["confirmation_token"]
                native = plan_settings(
                    root,
                    "retention",
                    dict(
                        action="set_time_limits",
                        limits=body["limits"],
                        reason=reason,
                        request_hash=hashed,
                        confirmation_token=body.get("confirmation_token"),
                    ),
                    lambda: planning_context(op_id, now, context),
                    lambda _: preview,
                    inputs=tx.inputs,
                )
                preview.pop("confirmation_token")
                if not native:
                    if token and body.get("confirmation_token") != token:
                        raise ValueError(
                            "Confirm the items affected by these time limits before saving."
                        )
                    manifest = __import__("store").read_json(root / "ledger.json")
                    manifest["retention"] = body["limits"]
                    docs[root / "ledger.json"] = manifest
                    details = preview
                    event_action = "settings-changed"
                    title = "Change time limits via dashboard"
                    result = dict(limits=body["limits"])
            else:
                raise ValueError("Unknown retention action")
            # No empty trash file is introduced by record-only outcomes/settings.
            if not trash and not (root / "data/trash.json").exists():
                docs.pop(root / "data/trash.json")

            def persist(record, result, message, *, moves, removals, runtime):
                def prepare():
                    if runtime_inputs:
                        runtime_inputs.check()
                        release_expired_claims()
                    if action == "settings":
                        _, _, current = self.affected_limits(
                            body["limits"], preview["before"], docs, utc(self.clock)
                        )
                        if current != token:
                            raise ValueError(
                                "Confirm the items affected by these time limits before saving."
                            )
                    operation.update(runtime_pending=runtime)
                    store.put(operation)

                result = tx.publish(
                    docs,
                    record,
                    result,
                    fd,
                    message,
                    moves=moves,
                    removals=removals,
                    before_write=prepare,
                )
                self.runtime(runtime)
                operation.pop("runtime_pending", None)
                store.put(operation)
                return result

            if native:

                def apply(plan):
                    if any(
                        e["action"] not in ("move", "remove") for e in plan["evidence"]
                    ):
                        raise RuntimeError("Unsupported retention evidence operation")
                    docs.update(
                        (root / path, value)
                        for path, value in plan["documents"].items()
                    )
                    moves = [
                        (root / e["source"], root / e["target"])
                        for e in plan["evidence"]
                        if e["action"] == "move"
                    ]
                    removals = [
                        root / e["path"]
                        for e in plan["evidence"]
                        if e["action"] == "remove"
                    ]
                    return persist(
                        plan["audit"][0],
                        plan["receipt"]["result"],
                        plan["message"],
                        moves=moves,
                        removals=removals,
                        runtime=plan.get("runtime", []),
                    )

                result = native(apply)
            else:
                details.setdefault("reason", reason)
                record = event(
                    "retention",
                    retention_action=event_action,
                    operation_id=op_id,
                    request_hash=hashed,
                    selected=selected,
                    details=details,
                    result=deepcopy(result),
                    **context,
                )
                record["time"] = now.isoformat()
                local = dict(created_at=now.isoformat(), **context)
                msg = [
                    title,
                    "",
                    "Saved: " + saved_local(local),
                    "Entry: "
                    + (result.get("entry_id") or ", ".join(selected) or "none"),
                    "Reason: " + json.dumps(reason, ensure_ascii=False),
                ]
                if action in ("delete", "restore"):
                    rule = next(
                        (
                            r
                            for r in docs[root / "data/forecast.json"]
                            if r["id"] == (entry.get("rule") or {}).get("id")
                        ),
                        None,
                    )
                    msg += ["Rule: " + (rule["date"] if rule else "none")]
                if action == "delete":
                    msg += [
                        "Files to Trash: "
                        + (
                            ", ".join(f["original"] for f in details["files"]) or "none"
                        ),
                        "Files kept: "
                        + (", ".join(f["path"] for f in details["kept"]) or "none"),
                    ]
                if action == "restore":
                    msg += [
                        "Files restored: "
                        + (", ".join(details.get("files_restored", [])) or "none")
                    ]
                msg += [f"Draft: {op_id}", "Added-by: user (retention)"]
                result = persist(
                    record,
                    result,
                    "\n".join(msg),
                    moves=moves,
                    removals=removals,
                    runtime=runtime,
                )
        return result, preview if action == "settings" else None

    def safe_target(self, target):
        root = self.settings.ledger
        if not target.is_relative_to(root):
            raise ValueError("File escapes ledger")
        for p in [target, *target.parents]:
            if p == root:
                break
            if p.is_symlink():
                raise ValueError("Evidence symlinks are not allowed")

    def trash_file(self, relative):
        if not re.fullmatch(r"data/trash-files/[a-f0-9]{32}/[^/]+", relative) or Path(
            relative
        ).name in (".", ".."):
            raise ValueError("Invalid Trash file")
        path = self.settings.ledger / relative
        self.safe_target(path)
        if not path.is_file():
            raise ValueError("Trash evidence is missing")
        return path

    def estimate(self, docs, rule, lines):
        from recurring import recompute_estimate

        ignored = ignored_entries(lines)
        recompute_estimate(
            rule,
            [e for e in entries(docs) if e["id"] not in ignored],
            docs[self.settings.ledger / "data/accounts.json"]["accounts"],
        )

    def sweep(self, force=False, *, approved=None):
        if not force and time.monotonic() < self.next_sweep:
            return
        self.next_sweep = time.monotonic() + 30
        root = self.settings.ledger
        # Requests keep their remaining lock-wait budget for all cleanup writes.
        deadline = (
            request_deadline.set(time.monotonic() + REQUEST_LOCK_WAIT)
            if approved is not None and request_deadline.get() is None
            else None
        )
        try:
            docs = None
            with ledger_lock(root, blocking=approved is not None):
                if activated(root):
                    from ledger_writer import store
                    from read_cache import committed_inputs

                    if any(self.settle_folder.glob("*.json")):
                        self.settle(lambda operation: store(root).receipts(operation))
                    _, docs, _, _, _ = committed_inputs(
                        root, paths=["ledger.json", "data/trash.json"]
                    )
                    settings = limits(docs[root / "ledger.json"])
                else:
                    self.recover(RetentionRecords(root))
                    if not clean(root):
                        raise LedgerBusy(
                            "Waiting for a clean ledger before sweeping retention"
                        )
            if docs is None:
                settings = limits(read_manifest(root))
            now = utc(self.clock)
            approved_saved = {
                i["id"]: i.get("version")
                for i in (approved or {}).get("move_to_trash", ())
            }
            approved_trash = (
                {i["id"]: i.get("removed_at") for i in approved.get("remove_now", ())}
                if approved is not None
                else None
            )
            for item in self.expired_saved(settings["saved_hours"], now):
                version = item["version"]
                if approved is not None and approved_saved.get(item["id"]) != version:
                    continue
                self.operate(
                    secrets.token_hex(16),
                    dict(
                        action="queue-discard",
                        item_id=item["id"],
                        reason="Saved for later expired",
                    ),
                    expiry=version,
                )
            expired = self.expired_trash(
                self.listing(
                    documents=docs, settings=settings if docs is not None else None
                )["items"],
                now,
                approved_trash,
            )
            if expired:
                self.operate(
                    secrets.token_hex(16),
                    dict(
                        action="remove",
                        items=list(expired),
                        reason="Trash limit expired",
                    ),
                    expiry=expired,
                )
        except (BlockingIOError, LedgerBusy, LedgerLockTimeout) as exc:
            if approved is not None:
                raise ValueError(
                    "The time limits were saved. Cleanup did not finish because the ledger is busy. Try again."
                ) from exc
        finally:
            if deadline is not None:
                request_deadline.reset(deadline)
