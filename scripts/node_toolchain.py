"""Use the project's installed fnm Node; never install or fetch a runtime."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
from threading import Lock
from project_paths import APPLICATION_ROOT

_warned = False
_REAL_WHICH = shutil.which
_REAL_RUN = subprocess.run
_FNM_CACHE_LOCK = Lock()
_FNM_CACHE = {}


def _stat_key(path):
    try:
        info = os.stat(path)
    except OSError:
        return None
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)


def node_environment(application=APPLICATION_ROOT, environment=None):
    global _warned
    env = dict(os.environ if environment is None else environment)
    env["npm_config_update_notifier"] = "false"
    env.setdefault("FNM_DIR", str(Path.home() / ".local/share/fnm"))
    version_file = application / ".node-version"
    version = version_file.read_text().strip()
    fnm = shutil.which("fnm", path=env.get("PATH"))
    if fnm:
        cacheable = shutil.which is _REAL_WHICH and subprocess.run is _REAL_RUN
        cache_key = None
        if cacheable:
            v_stat = _stat_key(version_file)
            fnm_stat = _stat_key(fnm)
            if v_stat is not None and fnm_stat is not None:
                cache_key = (
                    str(version_file.resolve()),
                    v_stat,
                    version,
                    fnm,
                    fnm_stat,
                    env.get("FNM_DIR", ""),
                    env.get("FNM_MULTISHELL_PATH", ""),
                    env.get("PATH", ""),
                )
                with _FNM_CACHE_LOCK:
                    cached = _FNM_CACHE.get(cache_key)
                if cached is not None:
                    cached_dir, expected_node_stat = cached
                    if _stat_key(Path(cached_dir) / "node") == expected_node_stat:
                        env["PATH"] = cached_dir + os.pathsep + env.get("PATH", "")
                        return env
        result = subprocess.run(
            [
                "fnm",
                "exec",
                "--using=" + str(version_file),
                "--",
                "node",
                "-p",
                'require("path").dirname(process.execPath)',
            ],
            env=env,
            text=True,
            capture_output=True,
        )
        if result.returncode:
            raise ValueError(
                f"Node selected by {version_file} is unavailable; run fnm install {version}.\n{result.stderr.strip()}"
            )
        binary_dir = result.stdout.strip()
        if cache_key is not None:
            node_stat = _stat_key(Path(binary_dir) / "node")
            if node_stat is not None:
                with _FNM_CACHE_LOCK:
                    if len(_FNM_CACHE) >= 16:
                        _FNM_CACHE.clear()
                    _FNM_CACHE[cache_key] = (binary_dir, node_stat)
    else:
        node = shutil.which("node", path=env.get("PATH"))
        if not node:
            raise ValueError(
                f"No Node on PATH; install fnm and run fnm install {version} for {version_file}."
            )
        binary_dir = str(Path(node).parent)
        if not _warned:
            print(
                f"fnm unavailable; using Node on PATH instead of {version_file}",
                file=sys.stderr,
            )
            _warned = True
    env["PATH"] = binary_dir + os.pathsep + env.get("PATH", "")
    return env


if __name__ == "__main__":
    print(node_environment()["PATH"].split(os.pathsep)[0])
