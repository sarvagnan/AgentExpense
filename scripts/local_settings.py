"""Machine settings in the application's ignored local.json: updates, the server service
and format 3 sync snapshots.

```json
{"updates": {"remote": "origin", "notice": true},
 "service": {"systemd": "expense-dashboard.service"},
 "snapshots": {"folder": "/path/to/sync/expenses", "delay": 60}}
```

`service` names either a `systemd --user` unit (`{"systemd": "<unit>"}`) or a launchd
label (`{"launchd": "<label>"}`). Without it, make update never touches a service.
`updates.notice` turns on the dashboard's update notice (off by default); `remote`
names the git remote that make update and the notice read tags from, and `pre` (off by
default) includes pre-releases, for an installation that tests them.
`snapshots` asks the server to keep one checked snapshot of a format 3 ledger in `folder`,
taken `delay` seconds (default 60) after saves go quiet (docs/deploy/snapshots.md).
Standard library only; the agent settings in the same file are read by the server, and
`agentPrograms` by agent_programs.py.
"""

from __future__ import annotations
import json
from pathlib import Path
import re

APPLICATION = Path(__file__).resolve().parents[1]
REMOTE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
UNIT = re.compile(r"[A-Za-z0-9][A-Za-z0-9:_.@-]*")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def read_local(application=APPLICATION):
    path = Path(application) / "local.json"
    if not path.exists():
        return {}
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise ValueError("local.json must contain an object")
    return value


def update_settings(local):
    """`{'remote': str, 'notice': bool, 'pre': bool}` from local.json's optional updates object."""
    value = local.get("updates", {})
    if not isinstance(value, dict) or set(value) - {"remote", "notice", "pre"}:
        raise ValueError("local.json updates accepts only remote, notice and pre")
    remote = value.get("remote", "origin")
    if not isinstance(remote, str) or not REMOTE.fullmatch(remote):
        raise ValueError("local.json updates.remote must name a git remote")
    flags = {name: value.get(name, False) for name in ("notice", "pre")}
    for name, flag in flags.items():
        if type(flag) is not bool:
            raise ValueError(f"local.json updates.{name} must be true or false")
    return {"remote": remote, **flags}


def service_settings(local):
    """`None`, `('systemd', unit)` or `('launchd', label)` from local.json's service object."""
    if "service" not in local:
        return None
    value = local["service"]
    if (
        not isinstance(value, dict)
        or len(value) != 1
        or set(value) - {"systemd", "launchd"}
    ):
        raise ValueError(
            'local.json service must be {"systemd": "<unit>"} or {"launchd": "<label>"}'
        )
    ((kind, name),) = value.items()
    if not isinstance(name, str) or not (
        UNIT if kind == "systemd" else LABEL
    ).fullmatch(name):
        raise ValueError(
            f"local.json service.{kind} is not a valid {'unit name' if kind == 'systemd' else 'launchd label'}"
        )
    return kind, name


def snapshot_settings(local):
    """`None` or `(folder, delay)` from local.json's optional snapshots object."""
    if "snapshots" not in local:
        return None
    value = local["snapshots"]
    if (
        not isinstance(value, dict)
        or "folder" not in value
        or set(value) - {"folder", "delay"}
    ):
        raise ValueError(
            'local.json snapshots must be {"folder": "/absolute/path", "delay": seconds}'
        )
    folder, delay = value["folder"], value.get("delay", 60)
    if not isinstance(folder, str) or not Path(folder).is_absolute():
        raise ValueError("local.json snapshots.folder must be an absolute path")
    if type(delay) not in (int, float) or not 0 <= delay <= 3600:
        raise ValueError("local.json snapshots.delay must be seconds from 0 to 3600")
    return folder, float(delay)
