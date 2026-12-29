"""Native wheel status."""

from importlib.metadata import PackageNotFoundError, version


def core_loader():
    try:
        from agentexpense_core import load_snapshot
    except ImportError:
        return None
    return load_snapshot


def core_status(application_version):
    """Describe the wheel this server interpreter uses."""
    from check_version import wheel_version

    try:
        installed = version("agentexpense-core")
    except PackageNotFoundError:
        installed = None
    matches = installed == wheel_version(application_version)
    edition = (
        f"{installed} matches app {application_version}"
        if matches
        else f"{installed} differs from app {application_version}"
        if installed
        else f"wheel unavailable for app {application_version}"
    )
    try:
        from agentexpense_core import format3_identity  # noqa: F401
    except ImportError:
        source, mode = "unavailable", "no backend for the SQLite ledger"
    else:
        source, mode = "format 3 store", "Rust format 3 store"
    return matches, installed, source, f"{edition}. Server uses {mode}."
