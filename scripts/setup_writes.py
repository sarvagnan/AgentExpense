"""Project facts for the locked W6 format 2 planners."""

import secrets

from write_format2 import plan_format2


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


def plan_setup(
    root,
    action,
    documents=None,
    *,
    paths=(),
    versions=None,
    expected=None,
    context=None,
    inputs=None,
    session=None,
    **fields,
):
    """Plan from a pinned snapshot. The caller still owns locking and persistence."""

    def snapshot():
        return dict(
            versions=expected,
            documents={
                str(
                    path.relative_to(root) if path.is_relative_to(root) else path
                ): value
                for path, value in (documents or {}).items()
            },
        )

    command = dict(action=action, **fields)
    context = context or (
        lambda: dict(time="", actor="user", operation_id="", audit_id="")
    )
    if session is not None:
        expected = session.versions("ledger")
        computed = session.compute("setup", command, snapshot, context)
        return lambda consume: consume(computed)
    if inputs is not None:
        versions, expected = inputs.read, inputs.expected
    if versions is None:

        def versions():
            return file_versions(paths)

    if expected is None:
        expected = versions()
    return plan_format2("setup", command, snapshot, context, lambda _: versions())


def documents_at(root, plan):
    return {root / path: value for path, value in plan["documents"].items()}


def change_context(actor, time, operation_id=""):
    return dict(
        actor=actor,
        time=time,
        operation_id=operation_id,
        audit_id=secrets.token_hex(16),
    )
