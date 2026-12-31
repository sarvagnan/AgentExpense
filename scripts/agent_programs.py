"""Find the agent programs a person installed: Codex, Claude Code, Pi and OpenCode.

The application installs none of them. `find` looks at `agentPrograms` in local.json, then
PATH, then the usual install folders, because a background service has a short PATH. It
returns the native program, never a Node launcher, and refuses what cannot be checked.
`tested` lists the versions whose isolation check passed; any other version is used only
when the same check passes on this computer (review-dashboard/server/agent_gate.py).
Standard library only: the server and make doctor share it.
"""

from __future__ import annotations
import json
import os
from pathlib import Path
import platform
import re
import shutil
from typing import NamedTuple


class Program(NamedTuple):
    name: str
    binary: str
    package: str
    tested: tuple[str, ...]  # oldest first
    install: str
    native: str = ""  # the native program inside the npm platform package


PROGRAMS = {
    "codex": Program(
        "Codex",
        "codex",
        "@openai/codex",
        ("0.166.0", "0.179.0", "0.180.0"),
        "curl -fsSL https://chatgpt.com/codex/install.sh | sh",
        "vendor/{triple}/bin/codex",
    ),
    "claude": Program(
        "Claude Code",
        "claude",
        "@anthropic-ai/claude-code",
        ("2.1.316", "2.1.355", "2.1.357"),
        "curl -fsSL https://claude.ai/install.sh | bash",
        "claude",
    ),
    "pi": Program(
        "Pi",
        "pi",
        "@earendil-works/pi-coding-agent",
        ("1.6.0",),
        "npm install -g @earendil-works/pi-coding-agent",
    ),
    "opencode": Program(
        "OpenCode",
        "opencode",
        "@opencode/cli",
        ("2.2.5",),
        "npm install -g @opencode/cli",
        "bin/opencode",
    ),
}
USUAL_FOLDERS = (
    "~/.local/bin",
    "/opt/homebrew/bin",
    "/usr/local/bin",
    "/home/linuxbrew/.linuxbrew/bin",
    "~/.npm-global/bin",
    "~/.bun/bin",
    "~/.opencode/bin",
    "/usr/bin",
)
# ELF, and Mach-O for one or several architectures.
NATIVE = (b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf")


class ProgramUnavailable(ValueError):
    """The program is missing or refused. The message says what to do and holds no path."""


def configured_programs(local):
    """`((adapter, absolute path), …)` from local.json's optional agentPrograms object."""
    value = local.get("agentPrograms", {})
    if not isinstance(value, dict) or set(value) - set(PROGRAMS):
        raise ValueError(
            "local.json agentPrograms accepts only " + ", ".join(sorted(PROGRAMS))
        )
    for adapter, path in value.items():
        if not isinstance(path, str) or not Path(path).is_absolute():
            raise ValueError(
                f"local.json agentPrograms.{adapter} must be an absolute path"
            )
    return tuple(sorted(value.items()))


def runnable(path):
    return Path(path).is_file() and os.access(path, os.X_OK)


def missing(adapter, *, configured=False):
    program = PROGRAMS[adapter]
    return ProgramUnavailable(
        f"{program.name} is not at the path set in local.json under agentPrograms.{adapter}. "
        "Correct that path, or remove it to search the usual places."
        if configured
        else f"{program.name} is not installed where AgentExpense looks. Install it "
        f"({program.install}), or set agentPrograms.{adapter} in local.json to its full path."
    )


def find(adapter, configured=None, *, search=None):
    """The program to run for this adapter, as an absolute path."""
    program = PROGRAMS[adapter]
    if configured:
        if not runnable(configured):
            raise missing(adapter, configured=True)
        return checked(adapter, Path(configured), search)
    folders = (os.environ.get("PATH", "") if search is None else search).split(
        os.pathsep
    )
    for folder in (*folders, *USUAL_FOLDERS):
        path = Path(folder).expanduser() / program.binary
        if path.is_absolute() and runnable(path):
            return checked(adapter, path, search)
    raise missing(adapter)


def checked(adapter, path, search=None):
    program = PROGRAMS[adapter]
    if adapter == "pi":
        # Its isolation check imports Pi's npm package in Node; no other build can be checked.
        if npm_package(adapter, path) is None:
            raise ProgramUnavailable(
                "This Pi is a standalone build. AgentExpense can check what Pi is able to do "
                "only in its npm package, so it does not run this one. Install that package "
                f"({program.install}), or choose Codex or Claude Code."
            )
        if not shutil.which("node", path=search):
            raise ProgramUnavailable(
                "Pi needs Node, which is not on the server's PATH. Install Node, or choose "
                "Codex or Claude Code."
            )
        return str(path)
    with open(path, "rb") as handle:
        if handle.read(4) in NATIVE:
            return str(path)
    # npm's launcher is a Node script, or a placeholder when install scripts were off.
    root = npm_package(adapter, path)
    machine = {"x86_64": "x64", "aarch64": "arm64"}.get(
        platform.machine(), platform.machine()
    )
    system = platform.system().lower()
    triple = {"x64": "x86_64", "arm64": "aarch64"}.get(machine, machine) + (
        "-apple-darwin" if system == "darwin" else "-unknown-linux-musl"
    )
    inner = program.native.format(triple=triple)
    if root:
        modules = [
            root / "node_modules",
            *(p for p in root.parents if p.name == "node_modules"),
        ]
        for native in (
            *(m / f"{program.package}-{system}-{machine}" / inner for m in modules),
            root / inner,
        ):
            if runnable(native):
                return str(native)
    raise ProgramUnavailable(
        f"The {program.name} found on this computer is a script, and the native program it "
        f"should start was not found. Install {program.name} ({program.install}), or set "
        f"agentPrograms.{adapter} in local.json to the native program."
    )


def npm_package(adapter, path):
    """The npm package folder that holds this program, or None."""
    for parent in Path(path).resolve().parents:
        try:
            manifest = json.loads((parent / "package.json").read_text())
        except (OSError, ValueError):
            continue
        if (
            isinstance(manifest, dict)
            and manifest.get("name") == PROGRAMS[adapter].package
        ):
            return parent
    return None


def identity(path):
    """What distinguishes this installed program from the one an update puts in its place."""
    info = os.stat(path)
    return str(Path(path).resolve()), info.st_size, info.st_mtime_ns


def version_in(text):
    found = re.search(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?", text or "")
    return found[0] if found else None
