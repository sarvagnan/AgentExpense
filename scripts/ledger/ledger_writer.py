"""One complete save (docs/SAVES.md, "The save path").

A save plans eagerly from the store snapshot, checks runtime pins and the family's checks on the inspected plan
just before the native write, and applies with the GIL released; SQLite is the final
judge. A save is found again by its intake key: the key is the receipt's request hash.
"""

from contextlib import ExitStack, contextmanager
from functools import cached_property
import logging
from pathlib import Path
from shutil import rmtree
from threading import local
import time

from ledger_lock import LedgerBusy, ledger_lock, lock_progress
from ledger_manifest import ACTIVATION, require_sqlite
from step_timings import commit_observer
from write_plan import make_plan


def evidence_progress(stage):
    if progress := lock_progress.get():
        progress(stage)


# Every user action that saves. A route whose action is not listed refuses before any
# side effect. ledger-fix: a Ledger check fix proposal saved through Edit.
# review-suggestion: an Edit or rule save that applies a reviewer suggestion.
ACTIONS = frozenset(
    {
        "owner-settings",
        "rename",
        "time-limits",
        "first-run",
        "currency",
        "add-account",
        "weekly-schedule",
        "payment-match",
        "change-set",
        "fix-in-words",
        "add",
        "hand-add",
        "usual",
        "continue",
        "outcome",
        "edit",
        "receipt-details",
        "cancel-edit",
        "delete",
        "restore",
        "remove",
        "queue-discard",
        "queue-restore",
        "retention-sweep",
        "time-limits-cleanup",
        "rules",
        "bill",
        "statement-apply",
        "review-action",
        "keep",
        "owner-message",
        "reviewer-turn",
        "weekly-review",
        "attribute",
        "ledger-fix",
        "review-suggestion",
    }
)
NEEDS_WRITER = "This operation is not available."


class StoreBusy(LedgerBusy):
    """Evidence files stayed busy past the store's bounded wait. Retry the save."""


def revision(root):
    """The committed revision: the store's '<incarnation>-<number>'."""
    from format3_store import revision as store_revision

    return store_revision(Path(root))


_thread = local()


def store(root):
    """This thread's validated handle (the worker keeps one), or a new connection."""
    if (root / ACTIVATION / "update").exists():
        raise ValueError("The ledger is in maintenance during a release update.")
    cached = getattr(_thread, "backend", None)
    if cached and cached[0] == root:
        return cached[1]
    from format3_store import connect

    return connect(root)


def retain(root, handle):
    _thread.backend = root, handle


class Pins:
    """Runtime inputs outside the store domains, read again just before the write."""

    def __init__(self):
        self.reads = {}

    def add(self, name, read):
        self.reads[name] = read, read()

    def check(self):
        for read, expected in self.reads.values():
            if read() != expected:
                from agentexpense_core import WriteConflict

                raise WriteConflict(
                    "The ledger changed before the write could be applied."
                )


class LedgerWriter:
    def __init__(self, root, *, post_commit=()):
        self.root = Path(root)
        require_sqlite(self.root)
        self.post_commit = tuple(post_commit)

    @contextmanager
    def session(self, held=None, *, blocking=True):
        """Take the ledger lock once per entry point; nested code passes the held session."""
        if held is not None:
            yield held
            return
        with ledger_lock(self.root, blocking=blocking) as fd, ExitStack() as leases:
            session = Session(self, fd, leases)
            try:
                yield session
            finally:
                # The handle is thread-bound: free it here, not in a later collection on another thread.
                session.store = None


def receipt_result(row):
    """The saved result with the revision of its own native change."""
    result = dict(row["result"])
    if row["kind"] == "format3":
        result["commit_id"] = f"{row['incarnation']}-{row['change_number']:020}"
    elif row["kind"] == "correction":
        result["audit_id"] = row["audit"]["id"]
    return result


class Session:
    def __init__(self, writer, fd, leases):
        self.writer, self.fd, self.ledger, self.leases = writer, fd, writer.root, leases
        self.pins = Pins()
        self.store = store(self.ledger)
        self._snapshots = {}
        self._versions = self._export = None
        self._data_version = None

    @cached_property
    def revision(self):
        """The committed revision under the session's lock."""
        return revision(self.ledger)

    def snapshot(self, *paths):
        """Read a planner's document paths and their tokens at the session's pinned revision."""
        if paths not in self._snapshots:
            if paths and () in self._snapshots:
                versions, documents = self._snapshots[()]
                documents = {
                    path: documents[path] for path in paths if path in documents
                }
            else:
                versions, documents = self._read_snapshot(
                    list(paths) if paths else None
                )
            self._snapshots[paths] = versions, documents
        return self._snapshots[paths]

    def _read_snapshot(self, paths):
        return self._pin_snapshot(
            *self.store.snapshot(paths, include_data_version=True)
        )

    def correction_documents(self, entry_id):
        """Partial expense years for the form only. Never cache as a planner snapshot."""
        _, documents = self._pin_snapshot(*self.store.correction_snapshot(entry_id))
        return {self.ledger / path: value for path, value in documents.items()}

    def _pin_snapshot(self, versions, documents, data_version):
        if self._versions is not None and (
            self._versions["ledger"] != versions["ledger"]
            or self._data_version != data_version
        ):
            from agentexpense_core import WriteConflict

            raise WriteConflict("The ledger changed before the write could be applied.")
        self._versions, self._data_version = versions, data_version
        return versions, documents

    def versions(self, *names):
        """Store domain tokens for a plan's versions."""
        if self._versions is None:
            self._read_snapshot([])
        return {name: self._versions[name] for name in names}

    def documents(self, *paths):
        """Store documents by ledger-relative path."""
        return self.snapshot(*paths)[1]

    def absolute_documents(self, *paths):
        return {
            self.ledger / path: value for path, value in self.documents(*paths).items()
        }

    def export(self):
        """The session revision as JSON files, leased until the session ends."""
        if self._export is None:
            from format3_store import pinned_export

            self._export = self.leases.enter_context(
                pinned_export(self.ledger, self.revision)
            )
        return self._export

    def audit_lines(self):
        """The audit lines committed at the session's revision."""
        from agentexpense_core import WriteConflict, format3_committed_read
        from audit import decode_record
        from ledger_manifest import SQLITE_DATABASE

        current, _, lines, *_ = format3_committed_read(
            self.ledger / SQLITE_DATABASE, [], True, False, False
        )
        if current != self.revision:
            raise WriteConflict("The ledger changed before the write could be applied.")
        return [decode_record(line) for line in lines]

    @contextmanager
    def stage(self, operation, copies, file_upload, check_sources):
        """Stage final bytes under the ledger lock. The working draft owns its uploads."""
        from format3_store import Compatibility

        folder = self.ledger / "drafts/format3-stage" / operation
        try:
            staged = []
            for index, (source, target) in enumerate(copies):
                path = folder / f"{index}{target.suffix}"
                file_upload(source, path)
                staged.append((path, target))
            check_sources()

            if staged:
                self.pins.add(
                    "evidence",
                    lambda: [Compatibility.file_sha256(path) for path, _ in staged],
                )
            yield staged
        finally:
            rmtree(folder, ignore_errors=True)

    def prior(
        self,
        operation,
        key,
        *,
        mismatch="This operation id was used for a different action",
        imported_match=None,
    ):
        """The one replay predicate: the saved result for (operation, key), None, or a refusal.

        Native receipts record the intake key; imported receipts keep the older request hash,
        which is the same body digest for the families that use one."""
        rows = self.store.receipts(operation)
        for row in rows:
            if (key is not None and row["request_hash"] == key) or (
                row["kind"] != "format3" and imported_match and imported_match(row)
            ):
                return receipt_result(row)
        if rows:
            raise ValueError(mismatch)
        return None

    def plan(
        self,
        family,
        command,
        snapshot,
        context,
        *,
        key,
        checks=(),
        no_op=None,
    ):
        """Plan eagerly (a refusal raises WriteRefusal here) and return the apply callable.

        A plan with no message may save its own sidecar (`no_op`)."""
        plan, operation = self._plan(family, command, snapshot(), context())
        if no_op is not None and (inspected := plan.inspect())["message"] is None:
            return lambda: no_op(inspected)
        data_version = self._data_version

        def before_apply(inspected):
            self.pins.check()
            for check in checks:
                check(inspected)

        def apply():
            from agentexpense_core import EvidenceBusy

            observe_commit = commit_observer.get()
            started, fresh = time.perf_counter(), False
            try:
                # The receipt with the revision of its own change, also when this replays an earlier save.
                saved, fresh = plan.apply_format3(
                    self.store, key, before_apply, data_version
                )
            except Exception as exc:
                # Look for the receipt before classifying the error: a receipt means the save committed.
                try:
                    saved = self.saved(operation, key)
                except Exception:
                    saved = None
                if saved is None:
                    if isinstance(exc, EvidenceBusy):
                        raise StoreBusy(str(exc)) from exc
                    raise
                fresh = False
            finally:
                if observe_commit is not None:
                    observe_commit(started, fresh)
            # A fresh save is the current revision; a replay or recovered receipt asks for the current one.
            return self.committed(saved, current=saved["commit_id"] if fresh else None)

        return apply

    def compute(self, family, command, snapshot, context):
        """Compute one part of a save without applying it."""
        plan, _ = self._plan(family, command, snapshot(), context())
        return plan.inspect()

    def validate_documents(self, documents):
        """Validate candidate documents with the active store's manifest and models."""
        from store import snapshot_models, validate

        manifest = self.documents("ledger.json")["ledger.json"]
        listed = manifest["extensions"]
        try:
            models = snapshot_models(manifest, self.store)
        except KeyError as missing:
            raise ValueError(
                f"The ledger store is missing the extension definition {missing.args[0]}."
            ) from None
        if listed:
            self._read_snapshot(
                []
            )  # Keep the definitions on the manifest's snapshot pin.
        return validate(documents, self.ledger, manifest=manifest, models=models)

    def _plan(self, family, command, snapshot, context):
        return make_plan(family, command, snapshot, context), context["operation_id"]

    def saved(self, operation, key):
        """The native receipt this writer recorded for (operation, key), with its commit."""
        for row in self.store.receipts(operation):
            if row["kind"] == "format3" and row["request_hash"] == key:
                return receipt_result(row)
        return None

    def committed(self, result, current=None):
        """Best effort after the durable receipt: nothing here can refuse the save. Hooks get the current
        revision (a replay asks to publish it) and startup recovers what they miss."""
        if not self.writer.post_commit:
            return result
        if current is None:
            try:
                current = revision(self.ledger)
            except Exception:
                current = result.get("commit_id")
        for hook in self.writer.post_commit:
            try:
                result = hook(result, current)
            except Exception:
                logging.getLogger(__name__).exception("A post-commit step was deferred")
        return result
