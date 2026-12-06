"""Project locked review inputs to the shared checked format 2 adapter."""

from write_format2 import plan_format2


def audit_key(row):
    return {key: row[key] for key in ("id", "time")}


def plan_review(
    command,
    *,
    inputs,
    key=None,
    state=None,
    documents=None,
    operation="",
    actor="reviewer",
):
    return plan_format2(
        "review",
        command,
        lambda: dict(
            versions=inputs.expected,
            documents=documents or {},
            review=state() if state else {},
        ),
        lambda: dict(
            time=key["time"] if key else "",
            audit_id=key["id"] if key else "",
            actor=actor,
            operation_id=operation,
        ),
        lambda _: inputs.read(),
    )


def save_format3(
    session,
    command,
    *,
    key,
    operation,
    row=None,
    actor="reviewer",
    state=None,
    documents=None,
    checks=(),
    mismatch="This operation id was used for a different payload",
    imported=None,
):
    """Format 3: one review save through the seam, replayed by its intake key (`ledger_writer`)."""
    if prior := session.prior(
        operation, key, mismatch=mismatch, imported_match=imported
    ):
        return dict(session.committed(prior), replayed=True)
    return session.plan(
        "review",
        command,
        lambda: dict(
            versions=session.versions("ledger"),
            documents=documents or {},
            review=state() if state else {},
        ),
        lambda: dict(
            time=row["time"] if row else "",
            audit_id=row["id"] if row else "",
            actor=actor,
            operation_id=operation,
        ),
        key=key,
        checks=checks,
    )()
