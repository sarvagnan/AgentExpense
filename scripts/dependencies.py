"""Installed dependencies against the lockfiles; install only what differs.

`python3 scripts/dependencies.py npm` runs `npm ci` when the installed packages differ
from `review-dashboard/package-lock.json`; `uv` runs `uv sync --locked` when the server
environment differs from `uv.lock`; `install` does both. On a release checkout it installs
the release's Rust wheel and built page instead of the npm packages, and needs no Node.
The comparisons read installed package versions.
Standard library only.
"""

from __future__ import annotations
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from check_version import python_pin, shipped_page

APPLICATION = Path(__file__).resolve().parents[1]


def npm_differences(application=APPLICATION):
    """Package names whose installed version differs from package-lock.json, or None when nothing is installed.

    Optional packages for other platforms may be absent.
    """
    dashboard = Path(application) / "review-dashboard"
    hidden = dashboard / "node_modules/.package-lock.json"
    if not hidden.is_file():
        return None
    locked = json.loads((dashboard / "package-lock.json").read_text()).get(
        "packages", {}
    )
    installed = json.loads(hidden.read_text()).get("packages", {})
    different = [
        name
        for name, item in locked.items()
        if name
        and not (item.get("optional") and name not in installed)
        and installed.get(name, {}).get("version") != item.get("version")
    ]
    different += [name for name in installed if name and name not in locked]
    return different


def server_python_version(server, environ):
    """Report the installed interpreter directly, without letting uv select a replacement."""
    try:
        result = subprocess.run(
            [str(server / ".venv/bin/python"), "--version"],
            env=environ,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return (
        result.stdout.strip().removeprefix("Python ") if result.returncode == 0 else ""
    )


def python_matches(application=APPLICATION, environ=None):
    """Whether the server environment matches uv.lock, checked offline."""
    environ = dict(os.environ if environ is None else environ)
    uv = shutil.which("uv", path=environ.get("PATH"))
    server = Path(application) / "review-dashboard/server"
    if not uv or not server_python_version(server, environ).startswith(
        python_pin(server) + "."
    ):
        return False
    result = subprocess.run(
        [uv, "sync", "--locked", "--check", "--offline", "--directory", str(server)],
        env=environ,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def install_npm(application=APPLICATION, run=subprocess.run):
    different = npm_differences(application)
    if different == []:
        return False
    print(
        "npm packages are not installed; running npm ci."
        if different is None
        else f"{len(different)} npm packages differ from package-lock.json; running npm ci.",
        flush=True,
    )
    run(
        ["npm", "--prefix", str(Path(application) / "review-dashboard"), "ci"],
        check=True,
    )
    return True


def install_python(application=APPLICATION, run=subprocess.run, matches=python_matches):
    if matches(application):
        return False
    print(
        "The server environment differs from uv.lock; running uv sync --locked.",
        flush=True,
    )
    environ = dict(os.environ)
    environ.setdefault("UV_PYTHON_DOWNLOADS", "automatic")
    run(
        [
            "uv",
            "sync",
            "--locked",
            "--directory",
            str(Path(application) / "review-dashboard/server"),
        ],
        check=True,
        env=environ,
    )
    return True


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv not in (["npm"], ["uv"], ["install"]):
        sys.exit("usage: dependencies.py npm|uv|install")
    try:
        if argv[0] == "install" and not shipped_page():
            from node_toolchain import node_environment

            os.environ.update(node_environment(APPLICATION))
            install_npm()
        if argv[0] == "npm":  # make puts the project's Node on PATH.
            install_npm()
        if argv[0] in ("uv", "install"):
            install_python()
        if argv[0] == "install":
            import core_wheel
            import release_page

            core_wheel.install()
            release_page.install()
    except subprocess.CalledProcessError as exc:
        sys.exit(f"{exc.cmd[0]} failed with exit status {exc.returncode}.")
    except ValueError as exc:
        sys.exit(str(exc))
    return 0


if __name__ == "__main__":
    sys.exit(main())
