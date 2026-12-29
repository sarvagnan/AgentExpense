"""Durable draft outcome snapshots and their record-only commits."""

from copy import deepcopy
from transactions import Transaction
from audit import event
from draft_time import ensure_context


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

    def apply_sqlite(self, session):
        identity = self.record["id"]
        if prior := session.prior(identity, identity):
            return session.committed(prior)
        outcome = self.record["outcome"]
        draft = self.draft["id"]
        message = (
            f"Record dashboard draft outcome: {outcome}\n\nAudit: {identity}"
            f"\nDraft: {draft}\nAdded-by: dashboard audit recorder"
        )
        return session.plan(
            "review",
            dict(
                action="decided",
                documents={},
                record=self.record,
                message=message,
                result=dict(audit_id=identity),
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
