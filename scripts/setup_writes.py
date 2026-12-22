"""Project setup and settings facts to the native write planner."""

import secrets

from write_plan import make_plan


def file_versions(paths):
    versions = {}
    for path in paths:
        try:
            stat = path.lstat()
        except FileNotFoundError:
            versions[str(path)] = "absent"
        else:
            versions[str(path)] = (
                f"{stat.st_dev}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}:{stat.st_ctime_ns}"
            )
    return versions


def plan_setup(root, action, documents, *, session=None, **fields):
    """The computed plan as plain values; the caller saves its documents.

    Without a session (a hand edit's folder) the plan has no store versions."""
    snapshot = dict(
        versions=session.versions("ledger") if session else {},
        documents={
            str(path.relative_to(root) if path.is_relative_to(root) else path): value
            for path, value in documents.items()
        },
    )
    context = dict(time="", actor="user", operation_id="", audit_id="")
    return make_plan(
        "setup", dict(action=action, **fields), snapshot, context
    ).inspect()


def documents_at(root, plan):
    return {root / path: value for path, value in plan["documents"].items()}


def change_context(actor, time, operation_id=""):
    return dict(
        actor=actor,
        time=time,
        operation_id=operation_id,
        audit_id=secrets.token_hex(16),
    )
