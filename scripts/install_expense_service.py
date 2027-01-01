"""Install the tracked user unit for this installation and ledger, and restart it."""

import os
from pathlib import Path
import shutil
import subprocess

from local_settings import read_local, service_settings
from project_paths import ledger_root

APPLICATION = Path(__file__).resolve().parents[1]
UNIT = "expense-dashboard.service"


def unit_text(source: Path, ledger: Path, uv: str, path: str) -> bytes:
    """The tracked template with this installation's paths; machine settings stay in drop-ins."""
    content = (
        source.read_text()
        .replace("@APPLICATION@", str(APPLICATION))
        .replace("@LEDGER_DIR@", str(ledger))
        .replace("@UV@", uv)
    )
    return content.replace(
        "[Service]", '[Service]\nEnvironment="PATH=' + path + '"'
    ).encode()


def configured_unit():
    """The unit that local.json names for this installation, as make update reads it, or None."""
    kind, name = service_settings(read_local(APPLICATION)) or ("systemd", None)
    if kind != "systemd":
        raise ValueError(
            f"local.json names the launchd service {name}; make service installs only systemd units"
        )
    return name if not name or name.endswith(".service") else name + ".service"


def running_folder(systemctl, target):
    """The folder the default unit runs from: what systemd loaded, else its file; None without a unit."""
    shown = subprocess.run(
        [systemctl, "--user", "show", "-p", "WorkingDirectory", "--value", UNIT],
        capture_output=True,
        text=True,
    ).stdout.strip()
    if shown:
        return shown.lstrip("!")
    if not target.exists():
        return None
    lines = [
        line.partition("=")[2].strip().lstrip("-")
        for line in target.read_text().splitlines()
        if line.startswith("WorkingDirectory=")
    ]
    return lines[-1] if lines else "an unknown folder"


def install():
    systemctl = shutil.which("systemctl")
    if (
        not systemctl
        or subprocess.run(
            [systemctl, "--user", "show-environment"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode
    ):
        raise ValueError(
            "systemctl --user is unavailable; run make service on the server host"
        )
    ledger = ledger_root()
    if not (ledger / "ledger.json").is_file():
        raise ValueError(
            f"No ledger at {ledger}; set LEDGER_DIR to your ledger before make service"
        )
    uv = shutil.which("uv")
    if not uv:
        raise ValueError("uv is not on PATH; run make doctor")
    source = APPLICATION / "review-dashboard/server" / UNIT
    config = Path(os.getenv("XDG_CONFIG_HOME", "~/.config")).expanduser()
    unit = configured_unit()
    target = config / "systemd/user" / (unit or UNIT)
    if not unit:
        folder = running_folder(systemctl, target)
        if folder and Path(folder).resolve() != source.parent:
            raise ValueError(
                f"{UNIT} already runs from {folder}, not from {APPLICATION}. Nothing was changed. "
                f"Name this installation's own unit in {APPLICATION / 'local.json'}, for example "
                '{"service": {"systemd": "expenses-next.service"}}, then run make service again. '
                f"To move {UNIT} here instead, name {UNIT} there."
            )
    content = unit_text(source, ledger, str(Path(uv).resolve()), os.environ["PATH"])
    if not target.exists() or target.read_bytes() != content:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        print(f"Installed {target.name}")
    subprocess.run([systemctl, "--user", "daemon-reload"], check=True)
    subprocess.run([systemctl, "--user", "restart", target.name], check=True)


if __name__ == "__main__":
    try:
        install()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise SystemExit(str(exc))
