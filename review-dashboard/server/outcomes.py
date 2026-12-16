"""Durable draft outcome snapshots; record-only commits use the same journal."""

from copy import deepcopy
from datetime import datetime, timezone
import json
import os
import subprocess
from transactions import Transaction, jj
from audit import append, audit_path, event, records
from ledger_lock import LOCK_FD_ENV
from draft_time import ensure_context
from review_write import audit_key, plan_review


def draft_event(draft, outcome, result=None):
    draft = ensure_context(dict(draft))
    result = result or draft.get("result") or {}
    sources = result.get("sources", [])
    proposal = deepcopy(draft.get("proposal"))
    if outcome == "added" and proposal and (checks := draft.get("review_checks")):
        from review import digest

        if checks["proposal"] == digest(proposal):
            proposal["review-checks"] = checks["checks"]
    return event(
        "draft",
        draft_id=draft["id"],
        outcome=outcome,
        text=draft["text"],
        saved_at=draft["saved_at"],
        client_time=draft["client_time"],
        client_zone=draft["client_zone"],
        **{
            key: deepcopy(draft[key])
            for key in ("finished_by", "account_consent", "usual_payment", "refusal")
            if key in draft
        },
        pieces=deepcopy(draft.get("pieces")),
        files=[
            dict(
                original_name=f["original_name"],
                **({"filed_path": sources[i]} if i < len(sources) else {}),
            )
            for i, f in enumerate(draft["files"])
        ],
        questions=deepcopy(draft["questions"]),
        runs=deepcopy(draft["runs"]),
        proposal=proposal,
        doubts=list(
            dict.fromkeys(
                [
                    *(x for r in draft["runs"] for x in r.get("doubts", [])),
                    *(draft.get("proposal") or {}).get("doubts", []),
                ]
            )
        ),
        check_errors=list(draft["check_errors"]),
        error=draft.get("error"),
        entry_id=result.get("entry_id"),
    )


def queue_outcome(draft, outcome):
    pending = draft.setdefault("audit_pending", [])
    pending.append(draft_event(draft, outcome))


class OutcomeTransaction(Transaction):
    def __init__(self, settings, drafts, draft, record):
        super().__init__(settings, drafts, draft)
        self.record = record
        self.marker = "Audit: " + record["id"]
        self.journal = drafts.folder(draft["id"]) / ("audit-" + record["id"] + ".json")

    def apply_sqlite(self, session):
        identity = self.record["id"]
        if prior := session.prior(identity, identity):
            return session.committed(prior)
        return session.plan(
            "review",
            dict(
                action="outcome",
                draft=self.draft["id"],
                outcome=self.record["outcome"],
                record=self.record,
            ),
            lambda: dict(versions=session.versions("ledger"), documents={}, review={}),
            lambda: dict(
                time=self.record["time"],
                actor="agent",
                operation_id=identity,
                audit_id=identity,
            ),
            key=identity,
        )()

    def recover_record(self):
        if self.journal.exists():
            journal = json.loads(self.journal.read_text())
            committed = jj(
                self.root,
                "log",
                "-r",
                "description(substring:" + json.dumps(self.marker) + ") & ancestors(@)",
                "--no-graph",
                "-T",
                "commit_id",
            )
            if committed:
                self._cleanup_backups(journal)
                self.journal.unlink()
                return
            self.recover()

    def apply_record(self, lock_fd):
        self.recover_record()
        if not self.clean():
            from transactions import LedgerBusy

            raise LedgerBusy(
                "Waiting for a clean ledger before recording the draft outcome"
            )
        if any(r["id"] == self.record["id"] for r in records(self.root)):
            append(self.root, self.record)  # check equality without rewriting
            return
        outcome = self.record["outcome"]
        command = dict(
            action="outcome",
            draft=self.draft["id"],
            outcome=outcome,
            record=self.record,
        )
        if planned := plan_review(
            command,
            inputs=self.inputs,
            key=audit_key(self.record),
            operation=self.draft["id"],
            actor="agent",
        ):
            return planned(
                lambda plan: self.commit_record(
                    lock_fd, plan["audit"][0], plan["message"]
                )
            )
        message = f"Record dashboard draft outcome: {outcome}\n\n{self.marker}\nDraft: {self.draft['id']}\nAdded-by: dashboard audit recorder"
        return self.commit_record(lock_fd, self.record, message)

    def commit_record(self, lock_fd, record, message):
        journal = self.snapshot(
            [audit_path(self.root, record), self.root / "expense_ledger.ledger"]
        )
        try:
            append(self.root, record)
            env = {
                **os.environ,
                "LEDGER_DIR": str(self.root),
                LOCK_FD_ENV: str(lock_fd),
                "EXPENSES_COMMIT_MESSAGE": message,
            }
            from save_timing import make_commit

            result = make_commit(self.settings.application, env, lock_fd)
            if result.returncode:
                raise RuntimeError(
                    "Could not commit the audit record: "
                    + (result.stdout + result.stderr)[-3000:]
                )
            self.finish_commit(result)
        except BaseException:
            self.rollback(journal)
            raise
