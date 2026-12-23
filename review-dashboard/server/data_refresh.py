"""Coalesced dashboard builds from committed revisions; whole generations publish last.

Lock order: ledger lock -> this condition (a leaf). The builder never holds the
condition while taking a ledger/draft/statement lock. A killed server repairs an
unfinished build on its next start.
"""

from __future__ import annotations

from contextlib import suppress
import functools
import json
import hashlib
import logging
import os
import re
from pathlib import Path
import secrets
import shutil
import threading
import time

import agentexpense_core
from build_dashboard_data import build_data
from dashboard_data import check_source, local_today, write_source
from ledger_lock import ledger_lock
from second_check import committed as current_commit

_active = {}
LOG = logging.getLogger(__name__)


@functools.cache
def builder_identity(application):
    """What a build depends on besides the ledger and the day. It is fixed while the server
    runs: an update restarts it."""
    digest = hashlib.sha256()
    package = Path(agentexpense_core.__file__).parent
    for path in sorted(
        [*package.glob("*.so"), *(application / "schema").glob("*.json")]
    ):
        digest.update(path.name.encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()


def newer(wanted, revision):
    """Store revisions ('<incarnation>-<number>') only move forward within one incarnation."""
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
        self.pending = None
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
        self.provenance = {}
        self.force_version = self.satisfied_force = 0
        self.today = local_today
        # The one desired request (revision, force version, day) and the request the queued
        # or running candidate serves. Every preparer and builder outcome is compared with `desired`.
        self.preparer = self.desired = self.scheduled = None

    def provenance_on(self, day):
        return dict(builder=builder_identity(self.settings.application), day=day)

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
                updating=bool(self.running or self.pending or self.preparer),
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
            # Without a ledger there is nothing to build; health and static views still work.
            self.stale = False
            return
        provenance = self.provenance_on(self.today())
        with self.condition:
            self.wanted = identity
        self.stale = (
            self.ready != identity
            or record.get("stale", False)
            or self.provenance != provenance
            or self.force_version > self.satisfied_force
        )
        if self.stale:
            self.prepare_current()

    def prepare_current(self, **options):
        return self.request(current_commit(self.root), **options)

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify_all()
            self.condition.wait_for(lambda: self.preparer is None, 130)
        if self.thread and self.thread.ident is not None:
            self.thread.join(timeout=130)
        if _active.get(self.root) is self:
            _active.pop(self.root, None)

    def snapshot(self, *, force=False, day=None):
        """A candidate from committed inputs, pinned to one store revision."""
        check_source(self.settings.dashboard_data, self.root)
        provenance = self.provenance_on(day or self.today())
        with self.condition:
            if force:
                self.force_version += 1
            force_version = self.force_version
        identity = secrets.token_hex(16)
        work = self.folder / identity
        # Raw financial documents belong to the ledger, even when the generated
        # dashboard output root uses its application-directory default.
        source = self.snapshot_folder / identity
        from format3_store import connect

        work.mkdir(parents=True)
        source.mkdir(parents=True, mode=0o700)
        revision = None
        try:
            revision = connect(self.root).dashboard_inputs(source)
        except Exception:
            shutil.rmtree(source, ignore_errors=True)
            shutil.rmtree(work, ignore_errors=True)
            raise
        return dict(
            id=identity,
            work=work,
            source=source,
            provenance=provenance,
            force_version=force_version,
            revision=revision,
        )

    def request(self, revision, *, force=False, day=None):
        """After a commit (and for Retry, startup and the day change): publish this revision.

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
                    self.preparer = threading.Thread(
                        target=self.prepare_requests,
                        name="dashboard-request",
                        daemon=True,
                    )
                    try:
                        self.preparer.start()
                    except Exception as exc:
                        self.preparer, self.error = None, str(exc)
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
            superseded = None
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
                    candidate.update(commit=revision, at=at)
                    superseded, self.pending, self.latest_candidate = (
                        self.pending,
                        candidate,
                        candidate["id"],
                    )
                    self.safe_write()
                    self.start_builder()
                    # Done: a later request starts anew. Looking again could find this build
                    # already failed and start it a second time.
                    self.preparer = None
                    self.condition.notify_all()
            for unused in (superseded,) if installed else (candidate,):
                if unused:
                    self.discard(unused)
            if installed:
                return

    def discard(self, candidate):
        shutil.rmtree(candidate["work"], ignore_errors=True)
        self.cleanup(candidate)

    def safe_write(self):
        """Background status I/O cannot strand the worker or undo a saved receipt."""
        try:
            self.write()
        except Exception:
            LOG.exception("Dashboard refresh status could not be persisted")
            self.changed()

    def start_builder(self):
        # Caller owns the condition.
        if self.running or self.closed or not self.pending:
            return
        self.running = True
        self.thread = threading.Thread(
            target=self.loop, name="dashboard-data", daemon=True
        )
        try:
            self.thread.start()
        except Exception as exc:
            candidate, self.pending = self.pending, None
            self.running = False
            self.error, self.stale = str(exc), True
            self.safe_write()
            self.discard(candidate)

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
            self.prepare_current(force=True)
        return self.status()

    def tick(self):
        identity = current_commit(self.root)
        with self.condition:
            if (
                self.error
                or identity == self.wanted
                and (not self.stale or self.running or self.pending or self.preparer)
            ):
                return
        try:
            with ledger_lock(self.root, blocking=False):
                self.prepare_current()
        except BlockingIOError:
            return

    def build(self, candidate):
        build_data(
            candidate["source"],
            candidate["work"],
            candidate["provenance"]["day"],
            self.settings.application,
        )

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
                self.condition.notify_all()
                # An activation racing the previous thread's exit must not be
                # lost. An unreceipted pending candidate remains paused.
                self.start_builder()

    def build_loop(self):
        while True:
            with self.condition:
                candidate = self.pending
                if candidate is None or self.closed:
                    return
                self.pending = None
            try:
                started = time.perf_counter()
                self.runner(candidate)
                with self.condition:
                    self.runs += 1
                    if (
                        not self.closed
                        and candidate["id"] == self.latest_candidate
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
                        self.provenance = candidate["provenance"]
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
            except (
                BaseException
            ) as exc:  # A panic in the Rust core is not an Exception.
                with self.condition:
                    if candidate["id"] == self.latest_candidate and self.serves_desired(
                        candidate
                    ):
                        self.error = str(exc)
                        self.stale = True
                        self.scheduled = (
                            None  # A later request for this revision builds it again.
                        )
                        self.safe_write()
            finally:
                self.cleanup(candidate)

    def serves_desired(self, candidate):
        """Caller owns the condition. A build counts only for the desired revision, force and day."""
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
