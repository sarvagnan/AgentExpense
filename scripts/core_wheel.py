"""Install the release's Rust wheel without adding packages to uv.lock.

Also finds, downloads and checks release assets for release_page.py."""

from __future__ import annotations

from hashlib import file_digest
from http.client import HTTPException
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from check_version import git, release_checkout, wheel_version
from local_settings import read_local, update_settings

APPLICATION = Path(__file__).resolve().parents[1]
DEV = "agentexpense-core-dev"
RELEASE = "agentexpense-core-release"
HOOKS = {name: name.replace("-", "_") + ".pth" for name in (DEV, RELEASE)}
PLATFORMS = {
    ("Linux", "x86_64"): "manylinux_2_28_x86_64",
    ("Darwin", "arm64"): "macosx_11_0_arm64",
}
SUMS = "SHA256SUMS"


def wheel_name(version):
    platform_tag = PLATFORMS.get((platform.system(), platform.machine()))
    if platform_tag is None:
        raise ValueError("no release wheel for this platform")
    return f"agentexpense_core-{wheel_version(version)}-cp314-abi3-{platform_tag}.whl"


def server_python(application):
    return Path(application) / "review-dashboard/server/.venv/bin/python"


def site_packages(application, environ):
    return Path(
        subprocess.check_output(
            [
                server_python(application),
                "-I",
                "-c",
                'import sysconfig; print(sysconfig.get_path("platlib"))',
            ],
            env=environ,
            text=True,
        ).strip()
    )


def activate(application, site, version, installed):
    # Scope the hook to VERSION so a rollback from before wheel support also
    # re-exposes its development wheel. The development hook runs first.
    version_file = str((application / "VERSION").resolve())
    native_path = [str(site / RELEASE)] if installed else []
    hook = site / HOOKS[RELEASE]
    with tempfile.NamedTemporaryFile(mode="w", dir=site, delete=False) as staged:
        staged.write(
            f"import pathlib, sys; release_version = pathlib.Path({version_file!r}); "
            f"sys.path[:] = [p for p in sys.path if p != {str(site / DEV)!r}] + {native_path!r} "
            f"if release_version.is_file() and release_version.read_text().strip() == {version!r} "
            "else sys.path\n"
        )
    os.replace(staged.name, hook)


def checkpoint(application, destination, environ):
    """Keep the previous installation even if uv replaces the whole environment."""
    site = site_packages(application, environ)
    for directory, filename in HOOKS.items():
        hook = site / filename
        if hook.is_file():
            shutil.copy2(hook, destination / filename)
            if (site / directory).is_dir():
                shutil.copytree(
                    site / directory, destination / directory, symlinks=True
                )


def restore(application, source, environ):
    site = site_packages(application, environ)
    for directory, filename in HOOKS.items():
        (site / filename).unlink(missing_ok=True)
        if (site / directory).exists():
            shutil.rmtree(site / directory)
        if (source / directory).is_dir():
            shutil.copytree(source / directory, site / directory, symlinks=True)
        if (source / filename).is_file():
            shutil.copy2(source / filename, site / filename)


def github_repo(application, environ):
    remote = (
        environ.get("AGENTEXPENSE_CORE_REMOTE")
        or update_settings(read_local(application))["remote"]
    )
    url = git(application, "remote", "get-url", remote)
    match = re.fullmatch(
        r"(?:https://github\.com/|(?:ssh://)?git@github\.com[:/])([\w.-]+/[\w.-]+)", url
    )
    if not match:
        raise ValueError(f"remote {remote} needs a GitHub URL for release assets")
    return match[1].removesuffix(".git")


def github_request(url, accept, environ):
    request = Request(
        url,
        headers={
            "Accept": accept,
            "User-Agent": "AgentExpense release installer",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    if token := environ.get("GH_TOKEN"):
        request.add_unredirected_header("Authorization", f"Bearer {token}")
    return urlopen(request, timeout=30)


def digest(path):
    with path.open("rb") as asset:
        return file_digest(asset, "sha256").hexdigest()


def verify(path, expected):
    if digest(path) != expected:
        raise ValueError(f"SHA-256 mismatch for {path.name}")


def expected_sum(manifest, name):
    matches = [
        value
        for value, filename in re.findall(
            r"(?m)^([0-9a-f]{64}) [ *]([^\r\n]+)\r?$", manifest.read_text()
        )
        if filename == name
    ]
    if len(matches) != 1:
        raise ValueError(f"{SUMS} needs exactly one SHA-256 for {name}")
    return matches[0]


def fetch_release(application, tag, commit, target, environ):
    """Download one asset of the checked-out release, and SHA256SUMS beside it."""
    repo = github_repo(application, environ)
    api = f"https://api.github.com/repos/{repo}"

    def metadata(endpoint):
        with github_request(
            api + endpoint, "application/vnd.github+json", environ
        ) as response:
            return json.load(response)

    try:
        release = metadata(f"/releases/tags/{tag}")
    except HTTPError as exc:
        if exc.code != 404:
            raise
        raise ValueError(
            f"GitHub has no published release {tag}; it may still be building, and a "
            "private repository needs GH_TOKEN"
        ) from exc
    if (
        release.get("immutable") is not True
        or release.get("tag_name") != tag
        or release.get("draft")
    ):
        raise ValueError(f"{tag} has no published immutable GitHub release")
    if metadata(f"/commits/{tag}").get("sha") != commit:
        raise ValueError(f"GitHub release {tag} points at a different commit")
    assets = {asset["name"]: asset for asset in release.get("assets", [])}
    for path in (target.with_name(SUMS), target):
        asset = assets.get(path.name)
        if not asset:
            raise ValueError(f"the GitHub release {tag} has no file {path.name}")
        if not re.fullmatch("sha256:[0-9a-f]{64}", asset.get("digest") or ""):
            raise ValueError(f"{tag} has no published asset digest for {path.name}")
        download = (
            f"{api}/releases/assets/{int(asset['id'])}"
            if environ.get("GH_TOKEN")
            else f"https://github.com/{repo}/releases/download/{tag}/{path.name}"
        )
        with github_request(download, "application/octet-stream", environ) as response:
            with path.open("wb") as file:
                shutil.copyfileobj(response, file)
        verify(path, asset["digest"].removeprefix("sha256:"))


def obtain(release, name, variable, folder, application, environ):
    """A release asset in `folder`, checked against SHA256SUMS: downloaded, or copied from
    the file that the environment variable names."""
    _, tag, commit = release
    asset = Path(folder) / name
    manifest = asset.with_name(SUMS)
    if local := environ.get(variable):
        source = Path(local).expanduser()
        if source.name != name:
            raise ValueError(f"expected {name}, got {source.name}")
        shutil.copy2(source.with_name(SUMS), manifest)
        shutil.copy2(source, asset)
    elif environ.get("UV_OFFLINE", "").lower() in ("1", "true", "yes"):
        raise ValueError(
            f"offline install needs {variable} and an adjacent trusted SHA256SUMS"
        )
    else:
        fetch_release(application, tag, commit, asset, environ)
    verify(asset, expected_sum(manifest, name))
    return asset


def probe(python, target, version, environ):
    result = subprocess.run(
        [
            python,
            "-I",
            "-S",
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "from agentexpense_core import load_snapshot, plan_write; "
            "from importlib.metadata import version; "
            'print(version("agentexpense-core") if callable(load_snapshot) and callable(plan_write) else "")',
            str(target),
        ],
        env=environ,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0 and result.stdout.strip() == wheel_version(version)


def install(application=APPLICATION, environ=None):
    """Activate the wheel for a tagged checkout, or leave its Python path usable."""
    application = Path(application).resolve()
    environ = os.environ if environ is None else environ
    if environ.get("AGENTEXPENSE_RESTORE_CORE") == "1":
        return
    try:
        release = release_checkout(application)
        if not release:
            return
        version = release[0]
        python = server_python(application)
        site = site_packages(application, environ)
        target = site / RELEASE
        # The installed release is already verified. Test that it still imports.
        if (
            not environ.get("CORE_WHEEL")
            and target.is_dir()
            and probe(python, target, version, environ)
        ):
            activate(application, site, version, installed=True)
            return
        activate(application, site, version, installed=False)
        if target.exists():
            shutil.rmtree(target)
        with tempfile.TemporaryDirectory(prefix="core-wheel-", dir=site) as folder:
            wheel = obtain(
                release,
                wheel_name(version),
                "CORE_WHEEL",
                folder,
                application,
                environ,
            )
            staged = Path(folder) / RELEASE
            subprocess.run(
                [
                    "uv",
                    "pip",
                    "install",
                    "--offline",
                    "--no-cache",
                    "--no-deps",
                    "--python",
                    str(python),
                    "--target",
                    str(staged),
                    str(wheel),
                ],
                env=environ,
                check=True,
            )
            if not probe(python, staged, version, environ):
                raise ValueError(
                    "the installed wheel did not import with the expected version and API"
                )
            staged.rename(target)
        activate(application, site, version, installed=True)
        print(
            f"Installed Rust core {wheel_version(version)} from {wheel.name}.",
            flush=True,
        )
    except (
        OSError,
        HTTPException,
        subprocess.SubprocessError,
        ValueError,
        KeyError,
    ) as exc:
        print(
            f"Could not install the Rust core ({exc}). The server needs it. "
            "Retry make install with a verified CORE_WHEEL if needed.",
            file=sys.stderr,
            flush=True,
        )


if __name__ == "__main__":
    install()
