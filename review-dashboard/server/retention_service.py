"""Queue/Trash lifecycle through the shared checked transaction and FIFO."""

from copy import deepcopy
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import logging
from pathlib import Path
import re
import secrets
import time

from audit import older_bill, records
from draft_time import client_context, saved_local
from format3_store import pinned_export
from ledger_lock import (
    REQUEST_LOCK_WAIT,
    LedgerLockTimeout,
    ledger_lock,
    request_deadline,
)
from ledger_manifest import read_manifest
from read_cache import committed_inputs
from replacements import entry_hash, safe_evidence, statement_locked
from rules_service import (
    chosen_links,
    combined_payments,
    digest,
    ignored_entries,
    policy,
    released_due,
)
from retention import AdditionTimes, limits
from store import load_readonly, entries
from ledger_lock import LedgerBusy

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


def history_from_origins(origins):
    history = AdditionTimes()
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


def _preview_coverage(documents, root, rows):
    """Index Delete coverage for this preview only. Saves recheck with coverage()."""
    kinds = {
        name: account.get("kind")
        for name, account in documents[root / "data/accounts.json"]["accounts"].items()
    }
    claimed = set()
    for statement in documents[root / "data/card-statements.json"]:
        claimed.add(statement.get("assertion-id"))
        claimed.update(m.get("entry-id") for m in statement.get("members", []))

    # entries() is chronological. Even an ineligible row can cover earlier payments.
    bank_through = {}
    for row in rows:
        for posting in row["postings"]:
            account = posting["account"]
            if posting["assert"] and kinds.get(account) == "bank":
                bank_through[account] = row["date"]

    def covered(entry):
        if (entry["statement"] or {}).get("end") or entry["id"] in claimed:
            return True
        payers = {
            p["account"]
            for p in entry["postings"]
            if kinds.get(p["account"]) in ("bank", "card", "cash", "wallet")
            and Decimal(p["amount"]) < 0
        }
        if not payers:
            payers = {
                p["account"]
                for p in entry["postings"]
                if kinds.get(p["account"]) in ("bank", "card")
            }
        return any(bank_through.get(account, "") >= entry["date"] for account in payers)

    return covered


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
            (source in r["evidence"])
            + (source in (r["bill"] or {}).get("evidence", []))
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


def paid_bill(lines, entry_id):
    return older_bill(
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


class Retention:
    def __init__(self, settings, drafts, clock=None):
        self.settings, self.drafts, self.clock = settings, drafts, clock
        self.history = AdditionTimes()
        self.next_sweep = 0
        self.statements = None

    def committed(self):
        """What the app's routes read, for one call without their caches."""
        root = self.settings.ledger
        _, documents, lines, _, origins = committed_inputs(
            root, audit=True, entry_origins=True
        )
        return dict(
            documents=documents,
            lines=lines,
            history=history_from_origins(origins),
            before=limits(documents[root / "ledger.json"]),
        )

    def committed_status(self, entry_id):
        inputs = self.committed()
        entry = next(
            (e for e in entries(inputs["documents"]) if e["id"] == entry_id), None
        )
        if entry is None:
            raise ValueError("Unknown entry")
        with pinned_export(self.settings.ledger) as evidence:
            return self.entry_status(entry=entry, evidence_root=evidence, **inputs)

    def committed_preview(self, values):
        return self.preview(values, **self.committed())

    def committed_listing(self):
        inputs = self.committed()
        return self.listing(documents=inputs["documents"], settings=inputs["before"])

    def entry_status(
        self, documents, entry, lines, *, before=None, history=None, evidence_root=None
    ):
        history = self.history if history is None else history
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
        now = utc(self.clock)
        reason = covered
        if not reason and not added:
            reason = "The addition time is unknown. Entries from the first ledger commit cannot be deleted."
        if not reason and until and now >= datetime.fromisoformat(until):
            reason = "The Delete window has passed."
        return dict(
            entry_id=entry["id"],
            description=entry["description"],
            version=entry_hash(entry),
            offered=reason is None,
            reason=reason,
            lock="statement" if covered else "clock",
            added_at=added,
            delete_until=until,
            restore_until=(now + timedelta(days=settings["trash_days"])).isoformat(),
            limits=settings,
            files=owned,
            kept=kept,
            rule=entry.get("rule"),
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
            additions = {}
            for line in lines:
                if line["kind"] == "draft" and line.get("outcome") == "added":
                    additions.setdefault(line["entry_id"], line["time"])
            oldest = now - timedelta(days=values["delete_days"])
            newest = now - timedelta(days=before["delete_days"])
            rows = entries(docs)
            covered = _preview_coverage(docs, root, rows)
            for e in rows:
                identity = e["id"]
                if identity in history.initial:
                    continue
                added = additions.get(identity) or history.times.get(identity)
                if (
                    added
                    and oldest < datetime.fromisoformat(added) <= newest
                    and not covered(e)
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
        runtime,
        *,
        session,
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
            return dict(
                versions=session.versions("ledger"),
                documents=documents,
                retention=facts,
            )

        return session.plan(
            "retention", command, snapshot, context, key=hashed, checks=checks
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
            rule = next(
                (
                    r
                    for r in docs[root / "data/forecast.json"]
                    if r["id"] == entry["rule"]["id"]
                ),
                None,
            )
            if rule:
                facts["due"] = released_due(entry, rule, chosen_links(lines))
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
        from format3_store import sync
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
        from format3_store import atomic_write, sync
        from format3_server import after_commit
        from ledger_writer import LedgerWriter

        action = body.get("action")
        if not isinstance(action, str) or action not in RETENTION_ACTIONS:
            raise ValueError("Choose a known retention operation.")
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
                history = history_from_origins(origins)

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
        result, approved = self._operate(
            op_id, body, claim_token=claim_token, expiry=expiry, sqlite=True
        )
        if approved and (approved.get("move_to_trash") or approved.get("remove_now")):
            try:
                self.sweep(force=True, approved=approved)
            except Exception:
                logging.getLogger(__name__).exception("Retention cleanup was deferred")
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
        fields.add("versions")
        if not isinstance(body, dict) or set(body) - fields:
            raise ValueError("Unknown retention field")
        if (
            not isinstance(body.get("reason", ""), str)
            or len(body.get("reason", "")) > 10000
        ):
            raise ValueError("Enter a short reason")
        return self.operate_format3(op_id, body, claim_token=claim_token, expiry=expiry)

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
                from ledger_writer import store

                if any(self.settle_folder.glob("*.json")):
                    self.settle(lambda operation: store(root).receipts(operation))
                _, docs, _, _, _ = committed_inputs(
                    root, paths=["ledger.json", "data/trash.json"]
                )
                settings = limits(docs[root / "ledger.json"])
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
