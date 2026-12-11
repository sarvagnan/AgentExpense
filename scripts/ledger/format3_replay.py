"""Replay a format 2 ledger's history through the format 3 SQLite writer, one commit at a time.

Maintenance only. The source is a disposable format 2 copy with its Git history; it is
read with ``git --no-optional-locks`` and never written. Everything else lives in a new
workspace under /tmp. The tool imports the first format 2 commit (or ``--from``) with
the activation import, then turns each later first-parent commit into the plan the
writer receives (whole replacement documents, exact text files, appended audit rows,
evidence operations, receipt, actor, time), applies it with
``SqliteCandidate.replay_plan`` (the same checked ``Format3::apply`` path as the
server's typed commands) and compares the published format 2 projection with the
commit's tree byte for byte.

What a commit becomes:

- Store JSON documents and new reconciliation files are documents. Extension
  definitions, the fuel log and the price files are text files, so the writer keeps
  their exact bytes (its JSON route re-encodes them compactly; no planner writes them).
- An audit file may only grow by whole lines: its new lines are the plan's audit rows.
- Evidence under ``Bills/`` and ``data/trash-files/``: a removed path and an added path
  with the same bytes form a move; other additions are staged under ``drafts/`` and
  copied, as uploads are; other removals are removed.
- Commits that change no file format 3 holds are skipped by category. A commit that
  changes the manifest's format ends the replay.

By-design differences, compared under these rules and nothing looser:

- Audit lines written by format 3 lose ``change_id`` and ``commit`` and gain the
  database ``incarnation`` and ``change_number`` (``history.rs``). Each replayed line is
  expected as the commit's line with exactly that change; imported lines keep their bytes.
- The writer validates replayed audit rows through the read view of older audit lines
  (``audit._older_audit_view``), as the import does: format 3 must keep historical rows
  exactly, and the server only writes current rows.
- Actor, receipt result and the operation ID are synthetic: they live only in the
  database's change and receipt tables, which the projection does not contain.

With ``--legacy`` the replay also covers the history before the first format 2 commit
(format 0 snapshots without ``ledger.json``, and format 1). Each such first-parent commit's
tree is read from the object store into the workspace (never checked out) and migrated to
format 2 in process with the application's own migrations (``upgrade_ledger.migrations``
and ``validate_plan``, no jj, no commits); the migrated tree is that commit's expected tree.
The first snapshot that migrates is imported, each later one is a plan against the last
migrated tree, and the first real format 2 commit is an ordinary plan from the last
migrated tree. A snapshot that does not migrate is skipped as ``legacy-unmigratable``; the
next one that migrates is planned against the last migrated tree, so its plan covers both.
Every snapshot migrates with the same fixed values (``Legacy.options``), so two snapshots
differ only where their files do.

Output is counts only: no paths, contents, descriptions, accounts, amounts, dates or
commit subjects beyond a known operation name.
"""

import argparse
from collections import Counter, defaultdict
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import hashlib
from hashlib import sha256
import io
import json
import os
from pathlib import Path, PurePosixPath
import shutil
from statistics import median
import subprocess
import sys
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from audit import _older_audit_view, line_bytes, records, validate_event
from format3_candidate import create_candidate, inventory
from format3_store import Compatibility, audit_validator
from store import APPLICATION_ROOT, kind_of, load_parsed, read_json

EVIDENCE = ("Bills/", "data/trash-files/")
STORE = {
    "ledger.json",
    "data/accounts.json",
    "data/forecast.json",
    "data/card-statements.json",
    "data/recurring-settings.json",
    "data/trash.json",
}
FUEL, PRICES, PRICE_OPTIONS = (
    "data/fuel-log.json",
    "data/prices/mutual-funds.prices",
    "data/prices/fund-sources.json",
)
GENERATED = {
    "expense_ledger.ledger",
    "ledger-format3.json",
    ".projection-complete",
    ".no-evidence",
}
# The app's operation names. A hand commit's subject is free text, so any other first word prints as "other".
OPERATIONS = {
    "Add",
    "Apply",
    "Change",
    "Declare",
    "Delete",
    "Discard",
    "Edit",
    "Finish",
    "Import",
    "Keep",
    "Link",
    "Make",
    "Mark",
    "Opening",
    "Reconcile",
    "Record",
    "Refuse",
    "Remove",
    "Rename",
    "Restore",
    "Review",
    "Rules",
    "Set",
    "Settings",
    "Update",
    "Upgrade",
}
# Generic verbs older versions of the app (and their owners) began subjects with, printed for legacy commits only.
LEGACY_VERBS = {
    "Add",
    "Correct",
    "Edit",
    "File",
    "Fix",
    "Import",
    "Keep",
    "Match",
    "Merge",
    "Move",
    "Pay",
    "Reconcile",
    "Record",
    "Recurring",
    "Remove",
    "Rename",
    "Review",
    "Split",
    "Update",
    "Weekly",
}
# Writer refusals whose text before any colon names no ledger data.
REFUSALS = (
    "Unsupported document",
    "Unsupported file",
    "This reconciliation file already exists",
    "Manifest UUID cannot change",
    "Evidence destination already exists",
    "Cannot retire changed or cited evidence",
    "New evidence has no citation",
    "Missing evidence",
    "Repeated or invalid evidence operation path",
    "Evidence hash or size changed",
    "Evidence must be a regular file",
    "Invalid encoded audit line",
    "Audit log has an incomplete final line",
    "Missing audit date",
    "Unsafe relative path",
    "The normalized candidate does not match the checked documents",
    "Expected a JSON extension definition",
    "The ledger changed before the write could be applied.",
)


class ReplayError(ValueError):
    """The message is a fixed stage or rule name, safe to print."""


def role(path):
    """What format 3 holds at a ledger-relative path, or None."""
    name = PurePosixPath(path)
    if path.startswith(EVIDENCE):
        return "evidence"
    if (
        len(name.parts) == 3
        and path.startswith("data/additions/")
        and path.endswith(".jsonl")
    ):
        return "audit"
    if path in STORE or (
        len(name.parts) == 3
        and path.startswith("data/expenses/")
        and path.endswith(".json")
    ):
        return "document"
    if (
        len(name.parts) == 3
        and path.startswith("data/statements/")
        and path.endswith(".json")
    ):
        return "document"
    if path in (FUEL, PRICES, PRICE_OPTIONS) or (
        len(name.parts) == 2
        and path.startswith("extensions/")
        and path.endswith(".json")
    ):
        return "text"
    return None


def category(path):
    if path.startswith(EVIDENCE):
        return "evidence"
    if path.startswith("data/additions/"):
        return "audit"
    if path.startswith("data/prices/"):
        return "prices"
    return "store document"


def kind(path):
    if path.startswith("Bills/"):
        return "bills"
    if path.startswith("data/trash-files/"):
        return "trash-files"
    special = {PRICES: "price-book", PRICE_OPTIONS: "price-sources", FUEL: "fuel-log"}
    if path in special:
        return special[path]
    if path.startswith("data/additions/"):
        return "audit-log"
    if path.startswith("extensions/"):
        return "extension"
    if path.startswith("data/statements/"):
        return "reconciliation"
    return kind_of(Path(path)) or "other"


def skipped_as(paths):
    def one(path):
        name = PurePosixPath(path)
        if name.parts[0] in ("readers", "checks", "docs"):
            return name.parts[0]
        if name.name in (".gitignore", ".jjignore", ".gitattributes"):
            return "ignore-files"
        if name.suffix == ".md":
            return "docs"
        if path in GENERATED:
            return "generated"
        return "other"

    found = {one(path) for path in paths}
    return found.pop() if len(found) == 1 else ("empty" if not found else "mixed")


def operation(message, legacy=False):
    words = message.split(maxsplit=1)
    word = words[0].removesuffix(":") if words else ""
    return word if word in OPERATIONS or (legacy and word in LEGACY_VERBS) else "other"


def tree_changes(before, after):
    """(path, old blob or None, new blob or None) between two {path: blob} trees."""
    return [
        (path, before.get(path), after.get(path))
        for path in sorted(before.keys() | after.keys())
        if before.get(path) != after.get(path)
    ]


def refusal(error):
    text = str(error)
    return next((name for name in REFUSALS if text.startswith(name)), "checks or other")


class History:
    """Read-only access to the source repository."""

    def __init__(self, root):
        self.root = root
        self.environment = {
            **os.environ,
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_OPTIONAL_LOCKS": "0",
        }
        self.reader = subprocess.Popen(
            self.command("cat-file", "--batch"),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=self.environment,
        )
        # Migrated files, by the ID Git would give them (unchanged files keep their Git ID); never written to Git.
        self.local = {}
        self.object_format = None

    def command(self, *args):
        return ["git", "--no-optional-locks", "-C", str(self.root), *args]

    def git(self, *args):
        return subprocess.check_output(
            self.command(*args), stderr=subprocess.PIPE, env=self.environment
        )

    def close(self):
        self.reader.stdin.close()
        self.reader.stdout.close()
        self.reader.wait(timeout=30)

    def keep(self, data):
        """A migrated file's ID, held in memory only."""
        if self.object_format is None:
            self.object_format = (
                self.git("rev-parse", "--show-object-format").decode().strip()
            )
        oid = hashlib.new(
            self.object_format, b"blob %d\0" % len(data) + data
        ).hexdigest()
        self.local[oid] = data
        return oid

    def blob(self, name):
        if name in self.local:
            return self.local[name]
        self.reader.stdin.write(name.encode() + b"\n")
        self.reader.stdin.flush()
        header = self.reader.stdout.readline()
        if header.endswith(b" missing\n") or header.endswith(b" ambiguous\n"):
            return None
        _, kind, size = header.split()
        if kind != b"blob":
            raise ReplayError("Expected a file")
        data = self.reader.stdout.read(int(size))
        self.reader.stdout.read(1)
        return data

    def commits(self, head):
        fields = self.git(
            "log", "--first-parent", "--reverse", "--format=%H%x00%cI%x00%B", "-z", head
        )
        fields = fields.decode("utf-8").removesuffix("\0").split("\0")
        return list(zip(fields[::3], fields[1::3], fields[2::3], strict=True))

    def manifest_format(self, commit):
        data = self.blob(f"{commit}:ledger.json")
        if data is None:
            return None
        try:
            return json.loads(data).get("format")
        except (ValueError, AttributeError):
            return None

    def tree(self, commit):
        result = {}
        for node in (
            self.git("ls-tree", "-r", "-z", "--full-tree", commit)
            .decode("utf-8")
            .split("\0")
        ):
            if not node:
                continue
            meta, path = node.split("\t", 1)
            mode, _, oid = meta.split()
            if role(path) is None:
                continue
            if mode not in ("100644", "100755"):
                raise ReplayError("Unsupported file type in the ledger")
            result[path] = oid
        return result

    def changes(self, parent, commit):
        """(path, old blob or None, new blob or None) for every changed path."""
        items = self.git(
            "diff-tree", "-r", "-z", "--no-renames", "--no-commit-id", parent, commit
        )
        items = items.decode("utf-8").split("\0")
        result = []
        for meta, path in zip(items[0::2], items[1::2]):
            old_mode, new_mode, old, new, _ = meta.lstrip(":").split()
            if role(path) is not None and {old_mode, new_mode} - {
                "000000",
                "100644",
                "100755",
            }:
                raise ReplayError("Unsupported file type in the ledger")
            result.append(
                (
                    path,
                    None if set(old) == {"0"} else old,
                    None if set(new) == {"0"} else new,
                )
            )
        return result


def checked_workspace(workspace, source):
    workspace = Path(workspace).absolute()
    tmp = Path("/tmp").resolve()
    if not workspace.parent.resolve().is_relative_to(tmp):
        raise ReplayError("The workspace must be under /tmp")
    if workspace.exists() or workspace.is_symlink():
        raise ReplayError("The workspace must be new")
    workspace = workspace.parent.resolve() / workspace.name
    if workspace.is_relative_to(source) or source.is_relative_to(workspace):
        raise ReplayError("The workspace must be outside the source")
    workspace.mkdir(mode=0o700, parents=True)
    return workspace


class Host(Compatibility):
    """The server's callbacks, with replayed audit rows validated through the older read view."""

    @staticmethod
    def audit_line(row):
        validate_event(audit_validator(), _older_audit_view(deepcopy(row)))
        return line_bytes(row)


class Legacy:
    """Migrates snapshots older than format 2 the same way every time.

    The reference is the first real format 2 commit's ``ledger.json`` and accounts.
    Fixed values, so that snapshots differ only where their files do:

    - ``id``: migration 0001 makes a random UUID; every migrated manifest takes the
      reference's, which the writer requires to stay the same.
    - ``name`` and ``defaultCurrency``: the upgrade's ``--name`` and ``--default-currency``
      options, from the reference (the currency also settles accounts without postings).
      A format 1 snapshot's own values are replaced too.
    - ``locale``, ``startDate`` and ``review.storageKey``: the other upgrade options, from
      the reference when it has them.
    - ``--accounts``: only a balance-sheet account whose kind cannot be inferred from its
      name gets one, its kind from the reference's accounts. Without one in the reference,
      the snapshot does not migrate.
    - The migrations write no times, and read and write in sorted order; their scratch
      folders are under the workspace and their output is discarded.
    """

    TARGET = 2

    def __init__(self, history, workspace, reference):
        self.history = history
        self.scratch = workspace / "legacy"
        self.temporary = workspace / "legacy-tmp"
        manifest = json.loads(history.blob(f"{reference}:ledger.json"))
        accounts = history.blob(f"{reference}:data/accounts.json")
        accounts = (
            json.loads(accounts).get("accounts", {}) if accounts is not None else {}
        )
        self.identity = {
            key: manifest.get(key) for key in ("id", "name", "defaultCurrency")
        }
        self.options = argparse.Namespace(
            dry_run=False,
            name=manifest.get("name"),
            default_currency=manifest.get("defaultCurrency"),
            locale=manifest.get("locale"),
            start_date=manifest.get("startDate"),
            review_storage_key=(manifest.get("review") or {}).get("storageKey"),
            accounts=None,
        )
        self.kinds = {
            name: meta["kind"]
            for name, meta in accounts.items()
            if isinstance(meta, dict) and isinstance(meta.get("kind"), str)
        }
        self.last = (None, None)
        from upgrade_ledger import migrations

        self.steps = migrations()

    def tree(self, commit):
        """The commit's tree migrated to format 2 as {path: blob}, or None when it does not migrate."""
        snapshot = self.history.tree(commit)
        inputs = {
            path: oid
            for path, oid in snapshot.items()
            if role(path) in ("document", "text")
        }
        key = tuple(sorted(inputs.items()))
        if key != self.last[0]:
            self.last = (key, self.migrated(inputs))
        if self.last[1] is None:
            return None
        return {
            **{
                path: oid
                for path, oid in snapshot.items()
                if role(path) in ("evidence", "audit")
            },
            **self.last[1],
        }

    def migrated(self, inputs):
        shutil.rmtree(self.scratch, ignore_errors=True)
        shutil.rmtree(self.temporary, ignore_errors=True)
        self.temporary.mkdir(mode=0o700)
        for path, oid in inputs.items():
            target = self.scratch / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(self.history.blob(oid))
        previous = os.environ.get("EXPENSES_TEST_TMP")
        os.environ["EXPENSES_TEST_TMP"] = str(self.temporary)
        try:
            # A refusal may name ledger data: nothing the migrations say is printed.
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.migrate(self.scratch)
        except Exception:
            return None
        finally:
            if previous is None:
                os.environ.pop("EXPENSES_TEST_TMP", None)
            else:
                os.environ["EXPENSES_TEST_TMP"] = previous
        outputs = {}
        for path in sorted(self.scratch.rglob("*")):
            name = path.relative_to(self.scratch).as_posix()
            if path.is_file() and role(name) in ("document", "text"):
                outputs[name] = self.history.keep(path.read_bytes())
        return outputs

    def migrate(self, root):
        from account_metadata import infer_kind, is_balance_sheet
        from ledger_manifest import read_manifest
        from upgrade_ledger import validate_plan

        version = read_manifest(root, check_format=False)["format"]
        if version >= self.TARGET:
            raise ValueError("Not a legacy snapshot")
        steps = self.steps
        options = argparse.Namespace(**vars(self.options))
        if version == 0:
            declared = json.loads((root / "data/accounts.json").read_bytes())[
                "accounts"
            ]
            overrides = {
                name: {"kind": self.kinds[name]}
                for name in declared
                if is_balance_sheet(name)
                and not infer_kind(name)
                and name in self.kinds
            }
            if overrides:
                options.accounts = self.temporary / "accounts.json"
                options.accounts.write_text(json.dumps(overrides))
        while version < self.TARGET:
            step = steps[version]
            result = step.plan(root, options)
            if step.TARGET_FORMAT == self.TARGET:
                result[0].update(self.identity)
                validate_plan(step, result, root)
            step.apply(root, result)
            version = step.TARGET_FORMAT


class Replay:
    def __init__(self, source, workspace, *, keep_going=False):
        self.source = Path(source).resolve()
        self.workspace = checked_workspace(workspace, self.source)
        self.root = self.workspace / "ledger"
        self.database = self.workspace / "ledger.sqlite3"
        self.exports = self.workspace / "exports"
        self.keep_going = keep_going
        self.history = History(self.source)
        self.tree = {}
        self.audit = {}
        self.verified = {}
        self.diverged = set()
        self.mismatches = []
        self.replayed, self.skipped = Counter(), Counter()
        self.legacy_replayed, self.legacy_skipped = Counter(), Counter()
        self.timings = []

    # Import

    def start(self, tree):
        from agentexpense_core import SqliteCandidate

        self.tree = dict(tree)
        self.root.mkdir(mode=0o700)
        for path, oid in self.tree.items():
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(self.history.blob(oid))
        documents = {
            p.relative_to(self.root).as_posix(): v
            for p, v in load_parsed(self.root)[0].items()
        }
        create_candidate(
            self.database,
            self.root,
            self.root,
            inventory(self.root),
            documents,
            read_json(self.root / "ledger.json"),
            None,
            records(self.root),
        )
        self.candidate = SqliteCandidate(
            self.database, self.root, APPLICATION_ROOT, Host()
        )
        self.candidate.validate()

    # One commit

    def plan(self, index, commit, time, message, changes):
        documents, text_files, rows, findings = {}, {}, [], []
        added, removed = {}, {}
        for path, old, new in sorted(changes):
            match role(path):
                case "evidence":
                    if old and new:
                        findings.append(("evidence", kind(path)))
                        continue
                    (added if new else removed)[path] = new or old
                case "audit":
                    before = self.history.blob(old) if old else b""
                    after = self.history.blob(new) if new else None
                    if (
                        after is None
                        or not after.startswith(before)
                        or (before and not before.endswith(b"\n"))
                    ):
                        findings.append(("audit", "audit-log"))
                        continue
                    try:
                        rows.extend(
                            json.loads(line)
                            for line in after[len(before) :].splitlines()
                        )
                    except ValueError:
                        findings.append(("audit", "audit-log"))
                case "text" if new:
                    text_files[path] = self.history.blob(new).decode("utf-8")
                case "document" if new:
                    documents[path] = json.loads(self.history.blob(new))
                # A removed document has no plan form; the comparison reports it.
        evidence = []
        sources = defaultdict(list)
        for path in sorted(removed):
            sources[removed[path]].append(path)
        staging = f"drafts/replay/{index:06}"
        for position, path in enumerate(sorted(added)):
            if sources[added[path]]:
                source = sources[added[path]].pop(0)
                evidence.append(dict(action="move", source=source, target=path))
                continue
            upload = f"{staging}/{position:04}"
            target = self.root / upload
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(self.history.blob(added[path]))
            evidence.append(dict(action="copy", upload=upload, target=path))
        evidence.extend(
            dict(action="remove", path=path)
            for paths in sources.values()
            for path in paths
        )
        if findings or not (documents or text_files or rows or evidence):
            return None, findings
        primary = next(
            (row for row in rows if row.get("kind") == "statement"),
            rows[0] if rows else None,
        )
        actor = primary.get("actor") if primary else None
        versions, _ = self.candidate.snapshot()
        return dict(
            versions={"ledger": versions["ledger"]},
            documents=documents,
            text_files=text_files,
            audit=rows,
            message=message,
            evidence=evidence,
            receipt=dict(
                operation_id=sha256(f"format3-replay:{commit}".encode()).hexdigest()[
                    :32
                ],
                request_hash=sha256(commit.encode()).hexdigest(),
                result={},
            ),
            actor=actor if actor in ("user", "agent") else "user",
            time=primary["time"] if primary else time,
        ), findings

    def apply(self, plan):
        from agentexpense_core import format3_identity

        start = perf_counter()
        self.candidate.replay_plan(
            json.dumps(plan, ensure_ascii=False, allow_nan=False)
        )
        self.timings.append(perf_counter() - start)
        _, incarnation, number = format3_identity(self.database)
        for row in plan["audit"]:
            expected = dict(row)
            expected.pop("change_id", None)
            expected.pop("commit", None)
            expected.update(incarnation=incarnation, change_number=number)
            self.audit[row["id"]] = line_bytes(expected)

    # Comparison

    def expected_audit(self, data):
        lines = data.splitlines(keepends=True)
        for position, line in enumerate(lines):
            try:
                identity = json.loads(line).get("id")
            except (ValueError, AttributeError):
                continue
            lines[position] = self.audit.get(identity, line)
        return b"".join(lines)

    def same_evidence(self, path, oid):
        stat = path.stat()
        key = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
        if self.verified.get(key) == oid:
            return True
        if path.read_bytes() != self.history.blob(oid):
            return False
        self.verified[key] = oid
        return True

    def publish(self, index):
        """The current format 2 projection; earlier generations are removed."""
        generation = Path(self.candidate.publish(self.exports))
        for old in self.exports.iterdir():
            if old.is_dir() and old != generation and not old.name.startswith("."):
                shutil.rmtree(old)
        return generation

    def compare(self, index):
        generation = self.publish(index)
        projected = {}
        for path in generation.rglob("*"):
            name = path.relative_to(generation).as_posix()
            if (
                path.is_file()
                and name not in GENERATED
                and not name.startswith(".format3/")
            ):
                projected[name] = path
        wrong = []
        for name in sorted(projected.keys() | self.tree.keys()):
            path, oid = projected.get(name), self.tree.get(name)
            if path is None or oid is None:
                wrong.append(name)
            elif name.startswith(EVIDENCE):
                if not self.same_evidence(path, oid):
                    wrong.append(name)
            else:
                expected = self.history.blob(oid)
                if name.startswith("data/additions/"):
                    expected = self.expected_audit(expected)
                if path.read_bytes() != expected:
                    wrong.append(name)
        return wrong

    def report(self, index, found, wrong):
        """A finding or refusal explains the comparison's differences at its commit. A
        difference that persists is reported once, at the commit where it starts."""
        for category_, kind_ in found:
            self.mismatches.append((index, category_, kind_))
        if not found:
            self.mismatches.extend(
                (index, category(path), kind(path))
                for path in wrong
                if path not in self.diverged
            )
        self.diverged = set(wrong)
        return bool(found or wrong)

    def checked(self, index, found):
        try:
            wrong = self.compare(index)
        except Exception:
            found, wrong = [*found, ("export", "publish")], sorted(self.tree)
        return self.report(index, found, wrong)

    # Walk

    def step(self, index, commit, time, message, held, counter, legacy=False):
        """Replay one commit's held changes; true when it did not match."""
        for path, _, new in held:
            if new:
                self.tree[path] = new
            else:
                self.tree.pop(path, None)
        counter[operation(message, legacy)] += 1
        try:
            plan, found = self.plan(index, commit, time, message, held)
            if plan is not None:
                try:
                    self.apply(plan)
                except Exception as error:
                    found.append(("apply", refusal(error)))
        finally:
            shutil.rmtree(self.root / "drafts/replay", ignore_errors=True)
        return self.checked(index, found)

    def run(self, start=None, limit=None, legacy=False):
        head = (
            self.history.git("rev-parse", "--verify", "HEAD^{commit}").decode().strip()
        )
        commits = self.history.commits(head)
        positions = {
            commit: position for position, (commit, _, _) in enumerate(commits)
        }
        if legacy and start is not None:
            raise ReplayError(
                "--legacy starts at the first commit and cannot take --from"
            )
        if start is None:
            first = next(
                (
                    p
                    for p, (c, _, _) in enumerate(commits)
                    if self.history.manifest_format(c) == 2
                ),
                None,
            )
        else:
            resolved = (
                self.history.git("rev-parse", "--verify", f"{start}^{{commit}}")
                .decode()
                .strip()
            )
            first = positions.get(resolved)
            if first is not None and self.history.manifest_format(resolved) != 2:
                first = None
        if first is None:
            raise ReplayError("No format 2 starting commit on the first-parent history")
        migrations = (
            Legacy(self.history, self.workspace, commits[first][0]) if legacy else None
        )
        # (commit, time, message, legacy) in replay order; the first one that imports is the start.
        walk = [
            (*commits[position], position < first)
            for position in range(0 if legacy else first, len(commits))
        ]
        started, stop, index, parent = False, False, 0, None
        migrated = False  # whether the previous legacy snapshot migrated
        expected_migrated = False  # whether the expected tree is a migrated snapshot
        for commit, time, message, old in walk:
            if stop and not self.keep_going:
                break
            if started and limit is not None and index >= limit:
                break
            changes = self.history.changes(parent, commit) if parent else None
            parent = commit
            held = [change for change in changes or () if role(change[0]) is not None]
            if started:
                index += 1
            if old:
                skipped = self.legacy_skipped
                if changes is not None and not held:
                    skipped[
                        skipped_as([path for path, _, _ in changes])
                        if migrated
                        else "legacy-unmigratable"
                    ] += 1
                    continue
                tree = migrations.tree(commit)
                migrated = tree is not None
                if not migrated:
                    skipped["legacy-unmigratable"] += 1
                elif not started:
                    stop = self.begin(tree)
                    started = expected_migrated = True
                elif held := tree_changes(self.tree, tree):
                    stop = self.step(
                        index,
                        commit,
                        time,
                        message,
                        held,
                        self.legacy_replayed,
                        legacy=True,
                    )
                else:
                    skipped["legacy-unchanged"] += 1
                self.history.local = {
                    oid: data
                    for oid, data in self.history.local.items()
                    if oid in self.tree.values()
                    or oid in (migrations.last[1] or {}).values()
                }
                continue
            if not started:
                stop = self.begin(self.history.tree(commit))
                started = True
                continue
            if (
                any(path == "ledger.json" for path, _, _ in held)
                and self.history.manifest_format(commit) != 2
            ):
                self.skipped["format-migration"] += 1
                break
            if expected_migrated:
                # The first format 2 commit after migrated snapshots: a plan from the last migrated tree.
                held = tree_changes(self.tree, self.history.tree(commit))
                expected_migrated = False
            if not held:
                self.skipped[skipped_as([path for path, _, _ in changes])] += 1
                continue
            stop = self.step(index, commit, time, message, held, self.replayed)
        if (
            self.history.git("rev-parse", "--verify", "HEAD^{commit}").decode().strip()
            != head
        ):
            raise ReplayError("The source changed during the replay")

    def begin(self, tree):
        try:
            self.start(tree)
        except Exception as error:
            raise ReplayError(
                "The format 3 import of the starting commit failed"
            ) from error
        return self.checked(0, [])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument(
        "--source",
        required=True,
        type=Path,
        help="a disposable format 2 copy with its Git history",
    )
    parser.add_argument(
        "--workspace", required=True, type=Path, help="a new directory under /tmp"
    )
    parser.add_argument(
        "--from",
        dest="start",
        help="the format 2 commit to import (default: the first)",
    )
    parser.add_argument(
        "--limit", type=int, help="replay at most this many commits after the start"
    )
    parser.add_argument(
        "--keep-going", action="store_true", help="continue after a mismatch"
    )
    parser.add_argument(
        "--legacy",
        action="store_true",
        help="also replay the commits before the first format 2 one, each migrated to format 2",
    )
    args = parser.parse_args(argv)
    try:
        replay = Replay(args.source, args.workspace, keep_going=args.keep_going)
    except ReplayError as error:
        print(f"FAIL · {error}")
        return 2
    try:
        replay.run(args.start, args.limit, legacy=args.legacy)
    except ImportError:
        print("FAIL · SQLite wheel unavailable. Run make core.")
        return 2
    except ReplayError as error:
        print(f"FAIL · {error}")
        return 2
    except Exception as error:
        print(
            f"FAIL · {type(error).__name__} after {sum(replay.replayed.values())} replayed commits"
        )
        return 2
    finally:
        replay.history.close()
    total = sum(replay.replayed.values())
    legacy = (
        (
            f"{sum(replay.legacy_replayed.values())} legacy replayed · "
            f"{sum(replay.legacy_skipped.values())} legacy skipped · "
        )
        if args.legacy
        else ""
    )
    print(
        f"{'FAIL' if replay.mismatches else 'PASS'} · {total} commits replayed · "
        f"{sum(replay.skipped.values())} skipped · {legacy}{len(replay.mismatches)} mismatches"
    )

    def counts(label, counter):
        print(
            f"{label}: "
            + (
                " · ".join(f"{name} {count}" for name, count in sorted(counter.items()))
                or "none"
            )
        )

    counts("replayed", replay.replayed)
    counts("skipped", replay.skipped)
    if args.legacy:
        counts("legacy replayed", replay.legacy_replayed)
        counts("legacy skipped", replay.legacy_skipped)
    if replay.timings:
        print(
            f"apply: median {median(replay.timings) * 1000:.1f} ms · max {max(replay.timings) * 1000:.1f} ms"
        )
    for index, category_, kind_ in replay.mismatches:
        print(f"mismatch · commit {index} · {category_} · {kind_}")
    return 1 if replay.mismatches else 0


if __name__ == "__main__":
    sys.exit(main())
