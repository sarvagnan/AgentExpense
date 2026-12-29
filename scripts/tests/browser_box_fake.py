"""Executable Incus boundary double: local files only, no containers/network."""

import fcntl
import io
import json
import os
from pathlib import Path
import re
import sys
import tarfile


def archive_payload(code):
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w:gz") as archive:
        for name, data in [
            ("exit", (str(code) + "\n").encode()),
            ("run.log", b"fake case completed\n"),
            ("server.log", b"fixture server log\n"),
            ("artifacts/failure-partial.zip", b"partial trace"),
            ("collection.json", b'{"partial": false, "skipped": []}'),
        ]:
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return payload.getvalue()


root = Path(os.environ["BOX_FAKE_HOME"])
args = sys.argv[1:]
assert args[:2] == ["--project", "agentexpense-ci"], args
args = args[2:]
assert any(arg.startswith("configured:") for arg in args), args
operation = " ".join(args[:2]) if args[0] in ("file", "project", "image") else args[0]
if args[0] == "exec" and "/opt/browser-box/guest_case.py" in args:
    operation = args[args.index("/opt/browser-box/guest_case.py") + 1]
with (root / "lock").open("a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    store = root / "instances.json"
    instances = json.loads(store.read_text()) if store.exists() else {}

    def save():
        temporary = store.with_suffix(".next")
        temporary.write_text(json.dumps(instances))
        temporary.replace(store)

    response = ""
    if args[:2] == ["project", "show"]:
        response = "name: agentexpense-ci"
    elif args[:2] == ["project", "get"]:
        response = {
            "features.images": "true",
            "features.profiles": "true",
            "limits.cpu": "4",
            "limits.memory": "6GiB",
            "limits.containers": "2",
        }[args[-1]]
    elif args[:2] == ["image", "list"]:
        alias = args[3]
        response = json.dumps(
            [
                {
                    "fingerprint": alias,
                    "aliases": [{"name": alias}],
                    "properties": {
                        "user.browser-box.hash": alias.removeprefix("browser-box-")
                    },
                }
            ]
        )
    elif args[0] == "list":
        selected = list(instances.values())
        if len(args) > 2 and args[2].startswith("^"):
            selected = [row for row in selected if re.match(args[2], row["name"])]
        response = json.dumps(selected)
    elif args[0] == "launch":
        # Global Incus launch, distinct from guest launch below.
        spec = json.load(sys.stdin)
        name = args[2].split(":", 1)[1]
        instances[name] = {
            "name": name,
            "status": "Running",
            "config": spec["config"],
            "expanded_devices": spec["devices"],
        }
    elif args[0] in ("stop", "delete"):
        instances.pop(args[1].split(":", 1)[1], None)
    elif args[0] == "exec":
        name = args[1].split(":", 1)[1]
        if name not in instances:
            save()
            print("Error: Instance not found", file=sys.stderr)
            sys.exit(1)
        item = instances[name]
        if operation == "launch":
            if not item.get("guest"):
                item["guest"] = {"state": "running"}
                marker = root / "entered.json"
                temporary = marker.with_suffix(".next")
                temporary.write_text(
                    json.dumps({"pid": os.getpid(), "container": args[1]})
                )
                temporary.replace(marker)
            response = json.dumps({"started": True})
        elif operation == "status":
            response = json.dumps(item.get("guest", {"state": "missing"}))
        elif operation == "stop":
            if item.get("guest", {}).get("state") not in ("finished", "collecting"):
                item["guest"] = {"state": "finished", "exit": 130, "outcome": "stopped"}
            response = json.dumps({"stop_requested": True})
    elif args[:2] == ["file", "pull"]:
        name = args[2].split(":", 1)[1].split("/", 1)[0]
        if name not in instances:
            save()
            print("Error: Instance not found", file=sys.stderr)
            sys.exit(1)
        code = instances[name].get("guest", {}).get("exit", 125)
        Path(args[-1]).write_bytes(archive_payload(code))
    elif args[:2] == ["file", "push"]:
        pass
    else:
        raise AssertionError(args)
    save()
print(response)
