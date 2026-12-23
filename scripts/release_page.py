"""The dashboard page that a release ships: built once by the release workflow, checked like the Rust wheel.

On a release checkout this puts the release's page in review-dashboard/dist and never runs
npm. The old page stays until the new one is downloaded and checked. Any other checkout,
or one with changes under review-dashboard/, builds the page here.

`release_page.py` provides the page (`make build-frontend`); `release_page.py pack FOLDER`
writes the asset that the release workflow publishes. Standard library only.
"""

from contextlib import contextmanager
from http.client import HTTPException
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

from check_version import frontend_problem, read_version, shipped_page
from core_wheel import obtain
from dependencies import install_npm
from node_toolchain import node_environment

APPLICATION = Path(__file__).resolve().parents[1]
DIST = "review-dashboard/dist"
MARKER = (
    ".release-page"  # The commit whose shipped page dist holds; a local build has none.
)


def page_name(version):
    return f"agentexpense-page-{version}.zip"


@contextmanager
def replacing(application):
    """A folder for the next page, which becomes dist unless preparing it fails."""
    dist = Path(application) / DIST
    scratch = Path(application) / "tmp"  # Ignored, and on dist's file system.
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="page-", dir=scratch) as folder:
        staged, previous = Path(folder) / DIST, Path(folder) / "previous"
        staged.mkdir(parents=True)
        yield Path(folder), staged
        try:
            if dist.exists():
                dist.rename(previous)
            staged.rename(dist)
        except BaseException:
            if previous.exists() and not dist.exists():
                previous.rename(dist)
            raise


def installed(application=APPLICATION):
    """Whether dist is the page that this release checkout ships."""
    release = shipped_page(application)
    marker = Path(application) / DIST / MARKER
    return bool(
        release
        and marker.is_file()
        and marker.read_text().strip() == release[2]
        and not frontend_problem(release[0], application)
    )


def install(application=APPLICATION, environ=None):
    """Put a release's page in dist; False on a checkout that builds its own."""
    environ = os.environ if environ is None else environ
    # During a rollback make update puts the previous page back itself.
    if environ.get("AGENTEXPENSE_RESTORE_CORE") == "1":
        return False
    release = shipped_page(application)
    if not release:
        return False
    if installed(application):
        return True
    version, tag, commit = release
    name = page_name(version)
    try:
        with replacing(application) as (folder, staged):
            archive = obtain(
                release, name, "RELEASE_PAGE", folder, application, environ
            )
            with ZipFile(archive) as page:
                page.extractall(staged)
            if problem := frontend_problem(version, folder):
                raise ValueError(problem)
            (staged / MARKER).write_text(commit + "\n")
    except (OSError, HTTPException, ValueError, KeyError, BadZipFile) as exc:
        raise ValueError(
            f"Could not install the dashboard page of {tag}: {exc}. Nothing was replaced. "
            "Run make install again once the release is complete, or set RELEASE_PAGE to a "
            f"downloaded {name} with the release's SHA256SUMS beside it."
        ) from exc
    print(f"Installed the dashboard page from {name}.", flush=True)
    return True


def build(application=APPLICATION):
    os.environ.update(node_environment(Path(application)))
    install_npm(application)
    subprocess.run(
        [
            "npm",
            "--prefix",
            str(Path(application) / "review-dashboard"),
            "run",
            "build",
        ],
        check=True,
    )


def pack(destination, application=APPLICATION):
    """The built page as a release asset; it must hold no ledger's data or links."""
    version = read_version(application)
    if problem := frontend_problem(version, application):
        raise ValueError(problem)
    dist = Path(application) / DIST
    files = sorted(dist.rglob("*"))
    if (dist / "data").exists() or any(path.is_symlink() for path in files):
        raise ValueError(
            "The built page holds a ledger's files. Build it with no ledger selected."
        )
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    asset = destination / page_name(version)
    with ZipFile(asset, "w", ZIP_DEFLATED) as page:
        for path in files:
            if path.is_file() and path != dist / MARKER:
                page.write(path, path.relative_to(dist))
    return asset


def checkpoint(application, destination):
    """Keep the page that is served now for a rollback, unless it is stale."""
    if not frontend_problem(read_version(application), application):
        shutil.copytree(
            Path(application) / DIST, Path(destination) / "dist", symlinks=True
        )


def restore(application, source):
    with replacing(application) as (_, staged):
        shutil.copytree(
            Path(source) / "dist", staged, symlinks=True, dirs_exist_ok=True
        )


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        if len(argv) == 2 and argv[0] == "pack":
            print(pack(argv[1]))
        elif argv:
            sys.exit("usage: release_page.py [pack FOLDER]")
        elif not install():
            build()
    except subprocess.CalledProcessError as exc:
        sys.exit(f"{exc.cmd[0]} failed with exit status {exc.returncode}.")
    except ValueError as exc:
        sys.exit(str(exc))
    return 0


if __name__ == "__main__":
    sys.exit(main())
