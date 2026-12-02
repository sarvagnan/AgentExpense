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
