"""Check the application version and the Node and server Python pins, and tell a release checkout.

Standard library only, so `make doctor` can use it before dependencies exist.
"""

from __future__ import annotations
import json
from pathlib import Path
import re
import subprocess
import sys

APPLICATION = Path(__file__).resolve().parents[1]
SEMVER = re.compile(
    r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
)
SERVER_PACKAGE = "expense-dashboard-server"
CORE_PACKAGES = (
    "agentexpense-core",
    "agentexpense-dashboard",
    "agentexpense-py",
    "agentexpense-store",
)


def read_version(application=APPLICATION):
    value = (Path(application) / "VERSION").read_text().strip()
    if not SEMVER.fullmatch(value):
        raise ValueError(f"VERSION is not a semantic version: {value!r}")
    return value


def git(application, *args):
    try:
        result = subprocess.run(
            ["git", *args], cwd=application, capture_output=True, text=True
        )
    except OSError:
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def release_checkout(application=APPLICATION):
    """(version, tag, commit) when HEAD is the release tag of VERSION, else None."""
    try:
        version = read_version(application)
    except (OSError, ValueError):
        return None
    tag = "v" + version
    commit = git(application, "rev-parse", "--verify", "HEAD")
    if not commit or commit != git(
        application, "rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}"
    ):
        return None
    return version, tag, commit


def shipped_page(application=APPLICATION):
    """The release whose built page this checkout uses, or None where npm builds it.

    A changed file under review-dashboard/ needs a build of its own."""
    release = release_checkout(application)
    if release and git(application, "status", "--porcelain", "--", "review-dashboard"):
        return None
    return release


def frontend_problem(version, application=APPLICATION):
    dist = Path(application) / "review-dashboard/dist"
    try:
        built = (
            (dist / ".app-version").read_text().strip()
            if (dist / "index.html").is_file()
            else ""
        )
    except (OSError, UnicodeError):
        built = ""
    if not SEMVER.fullmatch(built):
        return f"Built frontend version stamp is missing or invalid (application {version})."
    if built != version:
        return f"Built frontend version {built} differs from application {version}."
    return None


def wheel_version(version):
    """Python wheel spelling of the release versions we publish."""
    return re.sub(r"-rc\.(\d+)$", r"rc\1", version)


def python_pin(server):
    try:
        return (server / ".python-version").read_text().strip()
    except FileNotFoundError:
        return ""


def parse_version(text):
    """Release numbers of a full or partial version (missing parts are zero)."""
    match = re.fullmatch(
        r"v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:-[0-9A-Za-z.-]+)?", text.strip()
    )
    if not match:
        raise ValueError(f"Not a version: {text!r}")
    return tuple(int(part or 0) for part in match.groups())


def satisfies(version, expression):
    """The subset of npm ranges that engines fields use: comparators, ^, ~, || and exact versions."""
    target = parse_version(version)
    alternatives = [part.split() for part in expression.split("||")]
    if not any(alternatives):
        raise ValueError("Empty version range")

    def matches(comparator):
        match = re.fullmatch(
            r"(>=|<=|>|<|=|\^|~)?(v?\d+(?:\.\d+){0,2}(?:-[0-9A-Za-z.-]+)?)", comparator
        )
        if not match:
            raise ValueError(f"Unsupported version range: {expression!r}")
        operator, value = match.group(1) or "=", match.group(2)
        bound = parse_version(value)
        if operator == "^":
            index = next((i for i, part in enumerate(bound) if part), 2)
            upper = tuple(
                part + 1 if i == index else (part if i < index else 0)
                for i, part in enumerate(bound)
            )
            return bound <= target < upper
        if operator == "~":
            upper = (
                (bound[0], bound[1] + 1, 0) if "." in value else (bound[0] + 1, 0, 0)
            )
            return bound <= target < upper
        return {
            ">=": target >= bound,
            "<=": target <= bound,
            ">": target > bound,
            "<": target < bound,
            "=": target == bound,
        }[operator]

    return any(
        alternative and all(matches(item) for item in alternative)
        for alternative in alternatives
    )


def _toml_version(text, *, table=None, package=None):
    """Read one version without tomllib, which Python 3.10 and older lack."""
    try:
        import tomllib
    except ImportError:
        tomllib = None
    if tomllib:
        document = tomllib.loads(text)
        if table:
            for part in table.split("."):
                document = document.get(part, {})
            return document.get("version")
        return next(
            (
                item.get("version")
                for item in document.get("package", [])
                if item.get("name") == package
            ),
            None,
        )
    blocks = re.split(r"(?m)^\[", text)
    for block in blocks:
        header, _, body = block.partition("\n")
        if (
            table
            and header.strip() == table + "]"
            or package
            and header.strip() == "[package]]"
            and re.search(r'(?m)^name = "' + re.escape(package) + '"$', body)
        ):
            found = re.search(r'(?m)^version = "([^"]+)"$', body)
            return found.group(1) if found else None
    return None


def problems(application=APPLICATION):
    """Every disagreement, as short sentences naming the file to change."""
    application = Path(application)
    found = []
    try:
        version = read_version(application)
    except (OSError, ValueError) as exc:
        return [f"VERSION: {exc}"]

    def expect(label, value):
        if value != version:
            found.append(f"{label} has version {value!r}; VERSION has {version!r}.")

    dashboard = application / "review-dashboard"
    package = json.loads((dashboard / "package.json").read_text())
    expect("review-dashboard/package.json", package.get("version"))
    lock = json.loads((dashboard / "package-lock.json").read_text())
    expect("review-dashboard/package-lock.json", lock.get("version"))
    expect(
        "review-dashboard/package-lock.json (root package)",
        lock.get("packages", {}).get("", {}).get("version"),
    )
    server = application / "review-dashboard/server"
    project = (server / "pyproject.toml").read_text()
    expect(
        "review-dashboard/server/pyproject.toml",
        _toml_version(project, table="project"),
    )
    expect(
        "review-dashboard/server/uv.lock",
        _toml_version((server / "uv.lock").read_text(), package=SERVER_PACKAGE),
    )
    core = application / "core"
    if core.is_dir():
        workspace = (core / "Cargo.toml").read_text()
        lock = (core / "Cargo.lock").read_text()
        expect(
            "core/Cargo.toml (workspace package)",
            _toml_version(workspace, table="workspace.package"),
        )
        for name in CORE_PACKAGES:
            expect(f"core/Cargo.lock ({name})", _toml_version(lock, package=name))
        fuzz = core / "fuzz/Cargo.lock"
        if fuzz.is_file():
            expect(
                "core/fuzz/Cargo.lock (agentexpense-core)",
                _toml_version(fuzz.read_text(), package="agentexpense-core"),
            )
    pin = python_pin(server)
    requirement = re.search(r"""(?m)^requires-python\s*=\s*["']([^"']+)["']""", project)
    if (
        not re.fullmatch(r"\d+\.\d+", pin)
        or not requirement
        or requirement[1] != ">=" + pin
    ):
        found.append(
            "review-dashboard/server/.python-version must pin the minor version in pyproject.toml requires-python."
        )
    found.extend(node_pin_problems(application, package))
    return found


def node_pin_problems(application=APPLICATION, package=None):
    application = Path(application)
    if package is None:
        package = json.loads(
            (application / "review-dashboard/package.json").read_text()
        )
    try:
        pin = (application / ".node-version").read_text().strip()
        parse_version(pin)
    except (OSError, ValueError) as exc:
        return [f".node-version: {exc}"]
    engines = package.get("engines", {}).get("node")
    if not engines:
        return ["review-dashboard/package.json has no engines.node range."]
    try:
        if not satisfies(pin, engines):
            return [
                f".node-version {pin} is outside review-dashboard/package.json engines.node {engines!r}."
            ]
    except ValueError as exc:
        return [f"review-dashboard/package.json engines.node: {exc}"]
    return []


def main():
    if sys.argv[1:] == ["--frontend"]:
        version = read_version()
        if problem := frontend_problem(version):
            print(problem, file=sys.stderr)
            return 1
        print(f"Built frontend matches application {version}.")
        return 0
    found = problems()
    if found:
        print("Version check failed:", *found, sep="\n  ", file=sys.stderr)
        return 1
    print(
        f"Versions agree: {read_version()}; Node pin {(APPLICATION / '.node-version').read_text().strip()} is within engines."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
