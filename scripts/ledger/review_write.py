"""Save one review decision through the ledger writer."""


def audit_key(row):
    return {key: row[key] for key in ("id", "time")}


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
    """One review save, replayed by its intake key (`ledger_writer`)."""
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
