"""Coalesced dashboard builds from locked snapshots; whole generations publish last.

Lock order: ledger lock -> this condition (a leaf). The builder never holds the
condition while taking a ledger/draft/statement lock. Publication reads no working
copy. Its durable record is written before committing, so a killed server repairs
an unfinished build on its next start.
"""

from __future__ import annotations

from contextlib import suppress
import json
import hashlib
import logging
import os
import re
from pathlib import Path
import secrets
import shutil
import subprocess
import threading
import time

from dashboard_data import check_source, public_data, write_source
from ledger_lock import ledger_lock
from node_toolchain import node_environment
from second_check import committed as current_commit

_active = {}
LOG = logging.getLogger(__name__)
_REAL_WHICH = shutil.which
_REAL_COPYFILE = shutil.copyfile
_REAL_READ_BYTES = Path.read_bytes
_REAL_CHECK_OUTPUT = subprocess.check_output
_REAL_RUN = subprocess.run
_BUILDER_CACHE_LOCK = threading.Lock()
_BUILDER_CACHE = {}
_RUNTIME_CACHE_LOCK = threading.Lock()
_RUNTIME_CACHE = {}
_RUNTIME_ENV_KEYS = (
    "LC_ALL",
    "LC_COLLATE",
    "LC_CTYPE",
    "LC_MESSAGES",
    "LC_NUMERIC",
    "LC_TIME",
    "LANG",
    "LANGUAGE",
    "TZ",
    "NODE_ICU_DATA",
    "NODE_OPTIONS",
)
BUILDERS = (
    "copy-fuel-log",
    "build-dashboard-data",
    "build-review-data",
    "build-add-patterns",
)
AUDIT_DIR = "data/additions/"
RUNTIME_REPORT = "dashboard-runtime "


def rename_inputs(source, inputs, previous, changed, reuse):
    """Prove the only changes are the name and appended hand-change audit rows."""
    manifest = json.loads((source / "ledger.json").read_bytes())
    manifest.pop("name", None)
    signature = hashlib.sha256(json.dumps(manifest).encode()).hexdigest()
    sizes = {
        name: (source / name).stat().st_size
        for name in inputs
        if name.startswith(AUDIT_DIR)
    }
    current = dict(manifest=signature, audit_sizes=sizes)
    if (
        not isinstance(reuse, dict)
        or "ledger.json" not in changed
        or signature != reuse.get("manifest")
    ):
        return current, False
    old_sizes = reuse.get("audit_sizes")
    if not isinstance(old_sizes, dict):
        return current, False
    for name in changed - {"ledger.json"}:
        if name not in sizes:
            return current, False
        raw = (source / name).read_bytes()
        size = old_sizes.get(name) if name in previous else 0
        if type(size) is not int or not 0 <= size <= len(raw):
            return current, False
        if (
            name in previous
            and hashlib.sha256(raw[:size]).hexdigest() != previous[name]
        ):
            return current, False
        try:
            if any(
                json.loads(line).get("kind") != "change"
                for line in raw[size:].split(b"\n")
                if line
            ):
                return current, False
        except (ValueError, AttributeError):
            return current, False
    return current, True


def plain_output_digests(folder):
    return {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in folder.iterdir()
        if not path.name.startswith(".")
    }


def newer(wanted, revision):
    """Format 3 revisions ('<incarnation>-<number>') only move forward within one incarnation."""
    if wanted and revision and wanted[:-21] == revision[:-21]:
        return max(wanted, revision)
    return revision


def get(root):
    return _active.get(Path(root).resolve())


class DataRefresh:
    def __init__(self, settings):
        self.settings = settings
        self.root = settings.ledger.resolve()
        self.record = self.root / "drafts/data-refresh.json"
        self.folder = settings.dashboard_data / ".live-data"
        self.snapshot_folder = self.root / "drafts/dashboard-inputs"
        self.condition = threading.Condition()
        self.thread = None
        self.pending = self.prepared = None
        self.running = self.closed = False
        self.ready = self.wanted = None
        self.generation = None
        self.error = None
        self.runs = 0
        self.version = 0
        self.epoch = secrets.token_hex(16)
        self.committed_at = None
        self.fresh_seconds = None
        self.build_seconds = None
        self.stale = True
        self.runner = self.build
        self.on_publication = lambda: None
        self.warm_rules = lambda: None
        self.inputs = {}
        self.provenance = {}
        self.force_version = self.satisfied_force = 0
        from daily_refresh import local_today

        self.today = local_today
        self.builder = None
        self.runtime = None
        # Format 3 publishes through one preparer thread (request); format 2 prepares under the save's lock.
        from ledger_manifest import sqlite_identity

        self.format3 = bool(sqlite_identity(self.root))
        # Format 3: the one desired request (revision, force version, day) and the request the queued
        # or running candidate serves. Every preparer and builder outcome is compared with `desired`.
        self.preparer = self.desired = self.scheduled = None
        self._spawned = threading.Event()
        self._spawned.set()

    def builder_identity(self):
        application = self.settings.application
        files = []
        folders = (
            (application / "scripts", True),
            (application / "review-dashboard/scripts", False),
            (application / "schema", False),
            (application / "extensions", False),
        )
        for folder, mjs_only in folders:
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        if mjs_only and not entry.name.endswith(".mjs"):
                            continue
                        try:
                            info = entry.stat()
                        except OSError:
                            continue
                        if not os.path.isfile(entry.path):
                            continue
                        path = Path(entry.path)
                        files.append(
                            (
                                path,
                                str(path.relative_to(application)),
                                (
                                    info.st_dev,
                                    info.st_ino,
                                    info.st_mtime_ns,
                                    info.st_ctime_ns,
                                    info.st_size,
                                ),
                            )
                        )
            except OSError:
                continue
        files.sort(key=lambda item: item[0])
        cacheable = Path.read_bytes is _REAL_READ_BYTES
        cache_key = (
            str(application),
            tuple((rel, stat_key) for _, rel, stat_key in files),
        )
        if cacheable:
            with _BUILDER_CACHE_LOCK:
                cached = _BUILDER_CACHE.get(cache_key)
            if cached is not None:
                return cached
        digest = hashlib.sha256()
        for path, rel, _ in files:
            digest.update(rel.encode() + b"\0")
            digest.update(path.read_bytes())
        result = digest.hexdigest()
        if cacheable:
            with _BUILDER_CACHE_LOCK:
                if len(_BUILDER_CACHE) >= 32:
                    _BUILDER_CACHE.clear()
                _BUILDER_CACHE[cache_key] = result
        return result

    def build_identity(self, env=None):
        application = self.settings.application
        if env is None:
            env = node_environment(application)
        cache_key = None
        if (
            subprocess.check_output is _REAL_CHECK_OUTPUT
            and shutil.which is _REAL_WHICH
        ):
            node_bin = shutil.which("node", path=env.get("PATH"))
            toolchain = application / "scripts/node-toolchain.mjs"
            if node_bin:
                try:
                    node_lstat = os.lstat(node_bin)
                    node_stat = os.stat(node_bin)
                    tool_stat = os.stat(toolchain)
                    cache_key = (
                        node_bin,
                        os.path.realpath(node_bin),
                        (
                            node_lstat.st_dev,
                            node_lstat.st_ino,
                            node_lstat.st_mtime_ns,
                            node_lstat.st_ctime_ns,
                            node_lstat.st_size,
                        ),
                        (
                            node_stat.st_dev,
                            node_stat.st_ino,
                            node_stat.st_mtime_ns,
                            node_stat.st_ctime_ns,
                            node_stat.st_size,
                        ),
                        (
                            tool_stat.st_dev,
                            tool_stat.st_ino,
                            tool_stat.st_mtime_ns,
                            tool_stat.st_ctime_ns,
                            tool_stat.st_size,
                        ),
                        tuple(env.get(k) for k in _RUNTIME_ENV_KEYS),
                    )
                except OSError:
                    cache_key = None
        if cache_key is not None:
            with _RUNTIME_CACHE_LOCK:
                cached_runtime = _RUNTIME_CACHE.get(cache_key)
            if cached_runtime is not None:
                return dict(
                    builder=self.builder_identity(), runtime=dict(cached_runtime)
                )
        runtime = subprocess.check_output(
            [
                "node",
                "--input-type=module",
                "-e",
                "import { nodeRuntime } from './scripts/node-toolchain.mjs'; console.log(JSON.stringify(nodeRuntime()))",
            ],
            cwd=application,
            env=env,
            text=True,
            timeout=10,
        )
        parsed = json.loads(runtime)
        if cache_key is not None:
            with _RUNTIME_CACHE_LOCK:
                if len(_RUNTIME_CACHE) >= 32:
                    _RUNTIME_CACHE.clear()
                _RUNTIME_CACHE[cache_key] = dict(parsed)
        return dict(builder=self.builder_identity(), runtime=parsed)

    def write(self):
        self.record.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.record.with_suffix(".tmp")
        with temporary.open("w") as handle:
            json.dump(
                dict(
                    wanted=self.wanted,
                    ready=self.ready,
                    generation=self.generation,
                    stale=self.stale,
                    error=self.error,
                    builder=self.provenance.get("builder"),
                    day=self.provenance.get("day"),
                    force=self.force_version > self.satisfied_force,
                ),
                handle,
            )
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(self.record)
        self.changed()

    def changed(self):
        self.version += 1
        self.condition.notify_all()
        if not self.stale or self.error:
            with suppress(Exception):
                self.on_publication()

    def status(self):
        with self.condition:
            return dict(
                version=self.version,
                epoch=self.epoch,
                commit=self.wanted,
                ready=self.ready,
                generation=self.generation,
                data_stale=self.stale,
                updating=bool(
                    self.running or self.pending or self.prepared or self.preparer
                ),
                refresh_error=self.error,
                seconds=self.fresh_seconds,
            )

    def start(self):
        _active[self.root] = self
        try:
            self.start_reading()
        except BlockingIOError:
            # Keep intake available during another writer without touching its
            # in-progress stale marker. A later save/maintenance can retry.
            self.stale = True
        except Exception as exc:
            with self.condition:
                self.error, self.stale = str(exc), True
                self.safe_write()
            LOG.warning("Dashboard startup refresh deferred", exc_info=True)

    def start_reading(self):
        check_source(self.settings.dashboard_data, self.root)
        self.folder.mkdir(parents=True, exist_ok=True)
        record = {}
        try:
            record = json.loads(self.record.read_text())
            if not isinstance(record, dict):
                record = {}
            generation = record.get("generation")
            if (
                isinstance(generation, str)
                and len(generation) == 32
                and all(c in "0123456789abcdef" for c in generation)
                and (
                    self.folder / generation / "public/data/dashboard.json.gz"
                ).is_file()
            ):
                self.generation, self.ready = generation, record.get("ready")
                try:
                    self.inputs = json.loads(
                        (self.folder / generation / "inputs.json").read_text()
                    )
                except (OSError, ValueError):
                    pass
                if not isinstance(self.inputs, dict):
                    self.inputs = {}
                try:
                    self.provenance = json.loads(
                        (self.folder / generation / "provenance.json").read_text()
                    )
                except (OSError, ValueError):
                    pass
                if not isinstance(self.provenance, dict):
                    self.provenance = {}
            if record.get("force"):
                self.force_version = 1
        except (OSError, ValueError, TypeError):
            pass
        # An interrupted transaction keeps its old generation stale. A mismatch also
        # catches terminal commits made while the server was stopped.
        with ledger_lock(self.root, blocking=False):
            self.start_locked(record)

    def start_locked(self, record):
        identity = current_commit(self.root)
        if identity is None:
            # Read-only fixture hosts can expose health/static views without
            # repository history. A write still requires the normal jj gate.
            self.stale = False
            return
        provenance = dict(self.build_identity(), day=self.today())
        with self.condition:
            self.builder = provenance["builder"]
            self.runtime = provenance["runtime"]
            self.wanted = identity
        self.stale = (
            self.ready != identity
            or record.get("stale", False)
            or self.provenance != provenance
            or self.force_version > self.satisfied_force
        )
        if self.stale and not self.dirty():
            self.prepare_current()

    def dirty(self):
        from ledger_manifest import sqlite_identity

        return (
            not sqlite_identity(self.root)
            and subprocess.check_output(
                [
                    "jj",
                    "--config",
                    "snapshot.max-new-file-size=0",
                    "-R",
                    str(self.root),
                    "diff",
                    "--summary",
                ],
                text=True,
            ).strip()
        )

    def prepare_current(self, **options):
        if self.format3:
            return self.request(current_commit(self.root), **options)
        pinned = self.prepare(**options)
        self.activate(self.committed(pinned or current_commit(self.root)))

    def close(self):
        with self.condition:
            self.closed = True
            self._spawned.set()
            self.condition.notify_all()
            self.condition.wait_for(lambda: self.preparer is None, 130)
        if self.thread and self.thread.ident is not None:
            self.thread.join(timeout=130)
        if _active.get(self.root) is self:
            _active.pop(self.root, None)

    def prepare(self, *, force=False, day=None):
        """Caller owns ledger lock. Snapshot only builder inputs, never evidence/auth."""
        candidate = self.snapshot(force=force, day=day)
        with self.condition:
            self.prepared = candidate
            self.error = None
            self.stale = True
            self.write()  # durable before jj commit
        return candidate.pop("revision")

    def snapshot(self, *, force=False, day=None):
        """A candidate from committed inputs, pinned to one SQLite revision on format 3."""
        check_source(self.settings.dashboard_data, self.root)
        builder = self.builder_identity()
        with self.condition:
            self.builder = builder
            # The launch checks the runtime again. Staging can run under the ledger lock.
            provenance = dict(
                builder=builder, runtime=self.runtime, day=day or self.today()
            )
            previous_generation, previous_inputs = self.generation, dict(self.inputs)
            if force:
                self.force_version += 1
            force_version = self.force_version
            full = force_version > self.satisfied_force or provenance != self.provenance
        identity = secrets.token_hex(16)
        work = self.folder / identity
        # Raw financial documents belong to the ledger, even when the generated
        # dashboard output root uses its application-directory default.
        source = self.snapshot_folder / identity
        from format3_store import connect
        from ledger_manifest import sqlite_identity

        active_sqlite = bool(sqlite_identity(self.root))
        work.mkdir(parents=True)
        source.mkdir(parents=True, mode=0o700)
        revision = None
        if active_sqlite:
            try:
                revision = connect(self.root).dashboard_inputs(source)
            except Exception:
                shutil.rmtree(source, ignore_errors=True)
                shutil.rmtree(work, ignore_errors=True)
                raise
            inputs = {
                str(path.relative_to(source)): hashlib.sha256(
                    path.read_bytes()
                ).hexdigest()
                for path in source.rglob("*")
                if path.is_file()
            }
        else:
            base = self.root
            inputs = {}

            def copy_and_hash(src, rel):
                dst = source / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                if shutil.copyfile is _REAL_COPYFILE:
                    data = src.read_bytes()
                    dst.write_bytes(data)
                else:
                    shutil.copyfile(src, dst)
                    data = dst.read_bytes()
                inputs[rel] = hashlib.sha256(data).hexdigest()

            copy_and_hash(base / "ledger.json", "ledger.json")
            (source / "data").mkdir(exist_ok=True)
            for path in (base / "data").glob("*.json"):
                copy_and_hash(path, f"data/{path.name}")
            for name in ("expenses", "prices", "additions"):
                folder = base / "data" / name
                if folder.exists():
                    (source / "data" / name).mkdir(parents=True, exist_ok=True)
                    for path in folder.rglob("*"):
                        if path.is_file():
                            copy_and_hash(
                                path,
                                f"data/{name}/{path.relative_to(folder).as_posix()}",
                            )
            ext_folder = base / "extensions"
            if ext_folder.exists():
                (source / "extensions").mkdir(parents=True, exist_ok=True)
                for path in ext_folder.rglob("*"):
                    if path.is_file():
                        copy_and_hash(
                            path,
                            f"extensions/{path.relative_to(ext_folder).as_posix()}",
                        )
        changed = {
            name
            for name in inputs.keys() | previous_inputs.keys()
            if inputs.get(name) != previous_inputs.get(name)
        }
        builders = list(BUILDERS)
        rename_only = False
        reuse = {}
        carried = work / "app/data"
        previous = self.folder / previous_generation if previous_generation else None
        if (
            previous
            and previous_inputs
            and not full
            and (previous / "app/data").is_dir()
        ):
            shutil.copytree(
                previous / "app/data", carried, ignore=shutil.ignore_patterns(".*")
            )
            try:
                reuse = json.loads((previous / "rename-inputs.json").read_bytes())
            except (OSError, ValueError):
                pass
            common = any(
                name == "ledger.json"
                or name.startswith(("extensions/", "@extensions/", "data/expenses/"))
                or name == "data/accounts.json"
                for name in changed
            )
            builders = []
            if common or "data/fuel-log.json" in changed:
                builders.append("copy-fuel-log")
            if common or any(
                name in ("data/forecast.json", "data/card-statements.json")
                or name.startswith("data/prices/")
                for name in changed
            ):
                builders.append("build-dashboard-data")
            if common:
                builders.append("build-review-data")
            if common or any(
                name in ("data/forecast.json", "data/recurring-settings.json")
                or name.startswith("data/additions/")
                for name in changed
            ):
                builders.append("build-add-patterns")
        reusable, rename_only = rename_inputs(
            source, inputs, previous_inputs, changed, reuse
        )
        if rename_only:
            try:
                expected = reuse.get("outputs")
                rename_only = (
                    bool(expected) and plain_output_digests(carried) == expected
                )
            except OSError:
                rename_only = False
            if rename_only:
                builders = []
            else:
                shutil.rmtree(carried)
                builders = list(BUILDERS)
        (work / "inputs.json").write_text(json.dumps(inputs))
        return dict(
            id=identity,
            work=work,
            source=source,
            inputs=inputs,
            builders=builders,
            provenance=provenance,
            force_version=force_version,
            full=full,
            revision=revision,
            rename_only=rename_only,
            rename_inputs=reusable,
        )

    def committed(self, identity, *, at=None):
        with self.condition:
            self.wanted = identity
            self.committed_at = time.perf_counter() if at is None else at
            candidate = self.prepared
            self.prepared = None
            if candidate is None:
                self.latest_candidate = None
                self.stale = True
                self.write()
                return
            candidate.update(commit=identity, at=self.committed_at, eligible=False)
            self.latest_candidate = candidate["id"]
            # At most one run and one waiting snapshot. Drop superseded inputs.
            if self.pending:
                shutil.rmtree(self.pending["source"], ignore_errors=True)
                shutil.rmtree(self.pending["work"])
            self.pending = candidate
            self.write()
            return candidate["id"]

    def request(self, revision, *, force=False, day=None):
        """Format 3, after a commit (and for Retry, startup and the day change): publish this revision.

        One preparer thread snapshots the current revision into its own candidate and hands it to the
        builder only if it still matches the desired request; otherwise, also after a failure, it
        continues with the desired one."""
        try:
            with self.condition:
                if self.closed:
                    return
                if force:
                    self.force_version += 1
                revision = newer(self.desired and self.desired[0], revision)
                self.desired = revision, self.force_version, day
                if (
                    not force
                    and self.ready == revision
                    and not self.stale
                    and (day is None or self.provenance.get("day") == day)
                ):
                    return  # Already fresh: nothing to schedule.
                self.wanted, self.committed_at, self.error, self.stale = (
                    revision,
                    time.perf_counter(),
                    None,
                    True,
                )
                self.safe_write()
                if self.preparer is None:
                    self._spawned.clear()
                    self.preparer = threading.Thread(
                        target=self.prepare_requests,
                        name="dashboard-request",
                        daemon=True,
                    )
                    try:
                        self.preparer.start()
                    except Exception as exc:
                        self.preparer, self.error = None, str(exc)
                        self._spawned.set()
                        self.safe_write()
                        LOG.warning("Dashboard data request deferred", exc_info=True)
        finally:
            self.warm_rules()

    def prepare_requests(self):
        try:
            self.serve_requests()
        except (
            Exception
        ) as exc:  # Never leave waiters or close() behind an unexpected error.
            with self.condition:
                self.preparer, self.error, self.stale = None, str(exc), True
                self.safe_write()
            LOG.warning("Dashboard data request stopped", exc_info=True)
        finally:
            with self.condition:
                if not self.running:
                    self._spawned.set()

    def serve_requests(self):
        while True:
            with self.condition:
                # A schedule counts only while its candidate is queued or building.
                if (
                    self.closed
                    or self.scheduled == self.desired
                    and (self.pending or self.running)
                ):
                    self.preparer = None
                    self.condition.notify_all()
                    return
                request, at = self.desired, self.committed_at
            try:
                candidate = self.snapshot(day=request[2])
            except Exception as exc:
                with self.condition:
                    if (
                        self.desired == request or self.closed
                    ):  # Nothing newer to continue with.
                        self.preparer, self.error, self.stale = None, str(exc), True
                        self.safe_write()
                        LOG.warning("Dashboard data request deferred", exc_info=True)
                        return
                continue
            superseded, failed_launch = None, False
            with self.condition:
                revision, (_, force, day) = candidate.pop("revision"), self.desired
                # The current revision serves the desired one when it is the same or newer.
                installed = (
                    not self.closed
                    and candidate["force_version"] == force
                    and (day is None or candidate["provenance"]["day"] == day)
                    and newer(self.desired[0], revision) == revision
                )
                if installed:
                    self.desired = self.scheduled = revision, force, day
                    self.wanted = revision
                    candidate.update(commit=revision, at=at, eligible=True)
                    superseded, self.pending, self.latest_candidate = (
                        self.pending,
                        candidate,
                        candidate["id"],
                    )
                    self.safe_write()
                    self.start_builder()
                    if (
                        failed_launch := not self.running
                    ):  # Its error stands; a later request starts anew.
                        self.preparer = None
                        self.condition.notify_all()
            for unused in (superseded,) if installed else (candidate,):
                if unused:
                    self.discard(unused)
            if failed_launch:
                return

    def discard(self, candidate):
        shutil.rmtree(candidate["work"], ignore_errors=True)
        self.cleanup(candidate)

    def activate(self, candidate_id):
        """Acknowledge exactly this candidate after its durable receipt boundary."""
        with self.condition:
            if self.pending is not None and self.pending["id"] == candidate_id:
                self.pending["eligible"] = True
                self.start_builder()
        self.warm_rules()

    def wait_before_warm(self, timeout=0.5):
        """Let the dashboard builder spawn Node before CPU-bound rules warmup competes for the GIL."""
        with self.condition:
            if self.closed or self.runner != self.build:
                return
        self._spawned.wait(timeout)

    def safe_write(self):
        """Background status I/O cannot strand the worker or undo a saved receipt."""
        try:
            self.write()
        except Exception:
            LOG.exception("Dashboard refresh status could not be persisted")
            self.changed()

    def start_builder(self):
        # Caller owns the condition. Eligibility is specific to the candidate;
        # even a running thread cannot consume an unacknowledged replacement.
        if (
            self.running
            or self.closed
            or not self.pending
            or not self.pending["eligible"]
        ):
            return
        self.running = True
        if self.runner == self.build:
            self._spawned.clear()
        self.thread = threading.Thread(
            target=self.loop, name="dashboard-data", daemon=True
        )
        try:
            self.thread.start()
        except Exception as exc:
            candidate, self.pending = self.pending, None
            self.running = False
            self._spawned.set()
            self.error, self.stale = str(exc), True
            self.safe_write()
            (self.discard if self.format3 else self.cleanup)(candidate)

    def failed_prepare(self, error):
        with self.condition:
            self.prepared = None
            self.error = error
            self.stale = True
            self.write()

    def rolled_back(self):
        identity = current_commit(self.root)
        with self.condition:
            if self.prepared:
                shutil.rmtree(self.prepared["source"], ignore_errors=True)
                shutil.rmtree(self.prepared["work"])
                self.prepared = None
            if self.pending:
                shutil.rmtree(self.pending["source"], ignore_errors=True)
                shutil.rmtree(self.pending["work"])
                self.pending = None
            self.wanted = identity
            self.latest_candidate = None
            self.stale = self.wanted != self.ready
            self.write()
        if self.stale and identity is not None:
            self.prepare()
            self.activate(self.committed(identity))

    def result(self, result):
        # Read routes may ask about an older result while another save is still
        # recording its receipt. Only that save's completed transaction may
        # activate its pending candidate.
        status = self.status()
        result = {
            key: value
            for key, value in result.items()
            if key not in ("data_stale", "data_pending", "refresh_error")
        }
        return {
            **result,
            "data_stale": status["data_stale"],
            "data_pending": status["updating"],
            **(
                {"refresh_error": status["refresh_error"]}
                if status["refresh_error"]
                else {}
            ),
        }

    def wait_idle(self, timeout=130):
        with self.condition:
            return self.condition.wait_for(
                lambda: not self.running and not self.pending and self.preparer is None,
                timeout,
            )

    def retry(self):
        # No draft/statement mutex is held by this endpoint.
        with ledger_lock(self.root):
            if self.dirty():
                raise ValueError("Finish the ledger changes before refreshing views")
            self.prepare_current(force=True)
        return self.status()

    def tick(self):
        identity = current_commit(self.root)
        with self.condition:
            if (
                self.error
                or identity == self.wanted
                and (
                    not self.stale
                    or self.running
                    or self.pending
                    or self.prepared
                    or self.preparer
                )
            ):
                return
        try:
            with ledger_lock(self.root, blocking=False):
                if self.dirty():
                    return
                self.prepare_current()
        except BlockingIOError:
            return

    def build(self, candidate):
        env = node_environment(self.settings.application)
        env.update(
            LEDGER_DIR=str(candidate["source"]),
            DASHBOARD_DATA_DIR=str(candidate["work"]),
            EXPENSES_PINNED_EXTENSIONS="1" if self.format3 else "0",
            EXPENSES_BUILD_SNAPSHOT="1",
            EXPENSES_DATA_REPORT_RUNTIME="1",
        )
        identity = self.build_identity(env)
        with self.condition:
            self.runtime = identity["runtime"]
        provenance = candidate["provenance"]
        if identity != {key: provenance.get(key) for key in identity}:
            # A waiting candidate may have carried files from a different builder.
            carried = candidate["work"] / "app/data"
            if carried.is_dir():
                shutil.rmtree(carried)
            provenance.update(identity)
            candidate.update(builders=list(BUILDERS), rename_only=False)
        env.update(
            EXPENSES_DATA_RENAME_ONLY="1" if candidate.get("rename_only") else "0",
            EXPENSES_DATA_BUILDERS=json.dumps(candidate["builders"]),
        )

        def run_build():
            command = ["node", "review-dashboard/scripts/build-data.mjs"]
            if subprocess.run is _REAL_RUN:
                proc = subprocess.Popen(
                    command,
                    cwd=self.settings.application,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                self._spawned.set()
                try:
                    stdout, stderr = proc.communicate(timeout=120)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.communicate()
                    raise
                completed = subprocess.CompletedProcess(
                    command, proc.returncode, stdout, stderr
                )
            else:
                self._spawned.set()
                completed = subprocess.run(
                    command,
                    cwd=self.settings.application,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
            report = next(
                (
                    line.removeprefix(RUNTIME_REPORT)
                    for line in completed.stdout.splitlines()
                    if line.startswith(RUNTIME_REPORT)
                ),
                None,
            )
            if report is None:
                if not completed.returncode:
                    raise RuntimeError(
                        "Dashboard builder did not report its Node runtime"
                    )
            elif json.loads(report) != identity["runtime"]:
                raise RuntimeError(
                    "Dashboard Node runtime changed between preflight and build"
                )
            return completed

        completed = run_build()
        if completed.returncode and candidate.get("rename_only"):
            reason = re.search(
                r"^\w*Error(?: \[[^\n]+\])?:[^\n]*", completed.stderr, re.MULTILINE
            )
            LOG.warning(
                "Dashboard rename build failed; rerunning all builders (%s)",
                reason[0] if reason else f"Node exit {completed.returncode}",
            )
            env.update(
                EXPENSES_DATA_RENAME_ONLY="0",
                EXPENSES_DATA_BUILDERS=json.dumps(BUILDERS),
            )
            completed = run_build()
        if completed.returncode:
            raise RuntimeError((completed.stdout + completed.stderr)[-3000:])
        if identity["builder"] != self.builder_identity():
            raise RuntimeError("Dashboard builder files changed during the build")
        # A full derivation or a proved rename establishes the next reuse baseline.
        baseline = candidate.get("rename_inputs")
        if baseline and (
            candidate.get("rename_only") or tuple(candidate["builders"]) == BUILDERS
        ):
            work = candidate["work"]
            baseline = dict(baseline, outputs=plain_output_digests(work / "app/data"))
            (work / "rename-inputs.json").write_text(json.dumps(baseline))

    def loop(self):
        try:
            self.build_loop()
        except Exception as exc:
            with self.condition:
                self.error, self.stale = str(exc), True
                self.safe_write()
            LOG.exception("Dashboard builder stopped unexpectedly")
        finally:
            with self.condition:
                self.running = False
                self._spawned.set()
                self.condition.notify_all()
                # An activation racing the previous thread's exit must not be
                # lost. An unreceipted pending candidate remains paused.
                self.start_builder()

    def build_loop(self):
        while True:
            with self.condition:
                candidate = self.pending
                if candidate is None or not candidate["eligible"] or self.closed:
                    return
                self.pending = None
            try:
                started = time.perf_counter()
                self.runner(candidate)
                with self.condition:
                    self.runs += 1
                    if (
                        candidate["eligible"]
                        and not self.closed
                        and candidate["id"] == self.latest_candidate
                        and not self.prepared
                        and candidate["force_version"] == self.force_version
                        and self.serves_desired(candidate)
                    ):
                        (candidate["work"] / "provenance.json").write_text(
                            json.dumps(candidate["provenance"])
                        )
                        if self.generation and self.generation != candidate["id"]:
                            # Give a reader the full retention window starting
                            # when its previously current generation is replaced.
                            superseded = time.time()
                            os.utime(
                                self.folder / self.generation, (superseded, superseded)
                            )
                        self.ready = candidate["commit"]
                        self.generation = candidate["id"]
                        self.inputs = candidate["inputs"]
                        self.provenance = candidate["provenance"]
                        if candidate["full"]:
                            self.satisfied_force = candidate["force_version"]
                        self.error = None
                        self.stale = False
                        self.build_seconds = time.perf_counter() - started
                        self.fresh_seconds = time.perf_counter() - candidate["at"]
                        self.write()
                # Compatibility output for terminal readers. Each file is replaced
                # whole; browsers pin the immutable generation via data-status.
                if self.generation == candidate["id"]:
                    for folder in ("app/data", "public/data"):
                        target = self.settings.dashboard_data / folder
                        target.mkdir(parents=True, exist_ok=True)
                        for path in (candidate["work"] / folder).glob("*"):
                            if path.name.startswith("."):
                                continue
                            temp = target / (path.name + ".refresh-tmp")
                            shutil.copyfile(path, temp)
                            temp.replace(target / path.name)
                    write_source(self.settings.dashboard_data, self.root)
                LOG.info(
                    "data-timing %s",
                    json.dumps(
                        dict(
                            commit=candidate["commit"],
                            build=round(time.perf_counter() - started, 4),
                            fresh=self.fresh_seconds,
                        )
                    ),
                )
            except Exception as exc:
                with self.condition:
                    if candidate["id"] == self.latest_candidate and self.serves_desired(
                        candidate
                    ):
                        self.error = str(exc)
                        self.stale = True
                        if self.format3:
                            self.scheduled = None  # A later request for this revision builds it again.
                        self.safe_write()
            finally:
                self.cleanup(candidate)

    def serves_desired(self, candidate):
        """Caller owns the condition. A format 3 build counts only for the desired revision, force and day."""
        if not self.format3:
            return True
        revision, force, day = self.desired or (None, None, None)
        return (candidate["commit"], candidate["force_version"]) == (
            revision,
            force,
        ) and (day is None or candidate["provenance"]["day"] == day)

    def cleanup(self, candidate):
        # Neither input cleanup nor pruning may kill the background thread.
        try:
            if candidate["source"].exists():
                shutil.rmtree(candidate["source"])
        except Exception:
            LOG.warning("Dashboard input cleanup deferred", exc_info=True)
        try:
            with self.condition:
                retained = {
                    self.generation,
                    (self.pending or {}).get("id"),
                    (self.prepared or {}).get("id"),
                }
            for folder in (self.folder, self.snapshot_folder):
                if not folder.exists():
                    continue
                for path in folder.iterdir():
                    if (
                        re.fullmatch(r"[0-9a-f]{32}", path.name)
                        and path.name not in retained
                        and path.is_dir()
                        and not path.is_symlink()
                        and time.time() - path.stat().st_mtime > 600
                    ):
                        shutil.rmtree(path)
        except Exception:
            LOG.warning("Dashboard generation pruning deferred", exc_info=True)
