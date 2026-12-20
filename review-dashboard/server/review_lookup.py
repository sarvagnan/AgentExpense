"""Server-issued capability for a committed review batch."""

from contextlib import closing
from dataclasses import dataclass, field, replace
from functools import cached_property
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import re
import secrets
import select
import stat
import subprocess
import time

from settings import APPLICATION, UPLOAD_FILE_BYTES  # Install shared script paths.
import sys

sys.path.insert(0, str(APPLICATION / "scripts/ledger"))
from audit import records, reject_invisible
from audit_changes import (
    HistoryUnavailable,
    IDENTITY,
    bounded_read,
    read_deadline,
    read_jj,
    require_repository,
)
from read_cache import main_commit
from store import entries, load_readonly
import format3_review as archive
from core_reads import PinnedCore, SqliteReads, prepare_review_shadow, sqlite_backend

PAGE, HISTORY_BYTES, PIXELS = 24 * 1024, 16 * 1024 * 1024, 4_000_000
SOURCE = UPLOAD_FILE_BYTES
# Bound each model request by both prepared bytes and image count.
VISUAL_BYTES = 16 * 1024 * 1024
VISUAL_LIMIT = 20
TEXT_EXTENSIONS = {".csv", ".md", ".txt"}
WORKBOOK_EXTENSIONS = {".xls", ".xlsx"}
COMMIT = r"[0-9a-f]{40}"
SQLITE_REVISION = r"[0-9a-fA-F-]{36}-[0-9]{20}"
TOOLS = {
    "pending": (
        "List the selected audit lines, rule obligations and carry-over questions",
        None,
        "limit",
    ),
    "audit_line": ("Read a selected audit record", "line_id", None),
    "entry": ("Read a linked or discovered entry", "entry_id", None),
    "rule": ("Read a linked rule and payment history", "rule_id", None),
    "statement": ("Read a linked filed statement", "statement_id", None),
    "revision": (
        "Inspect a selected audit revision and parent diff",
        "line_id",
        "parent_index",
    ),
    "evidence": ("Read evidence by its issued ID", "evidence_id", "page"),
    "precedent": (
        "Find earlier payee or account examples and owner decisions",
        None,
        None,
    ),
    "period_checks": (
        "Check duplicates, balances and statements for the pinned period",
        None,
        None,
    ),
    "run_facts": (
        "Read the current run verdicts, decisions, counts and period checks for its summary",
        None,
        None,
    ),
}
NAMES = {"review_" + name for name in TOOLS}


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def lookup_calls(calls):
    return [
        dict(tool="review_" + name, arguments=dict(zip(TOOLS[name][1:], args)))
        for name, args in calls
    ]


def git(root, *args, limit=HISTORY_BYTES):
    require_repository(root)
    return bounded_read(
        ["git", "--git-dir=" + str(root / ".git"), "--literal-pathspecs", *args],
        root,
        limit,
    )


def _git_cat_blobs_chunk(root, command, chunk_oids, remaining_budget, *, deadline):
    query = "".join(oid + "\n" for oid in chunk_oids).encode()
    blobs = []
    with subprocess.Popen(
        command,
        cwd=root,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
    ) as process:
        try:
            assert process.stdin is not None and process.stdout is not None
            stdin = process.stdin
            stdin_fd = stdin.fileno()
            stdout_fd = process.stdout.fileno()
            os.set_blocking(stdin_fd, False)
            os.set_blocking(stdout_fd, False)
            write_pos = 0
            stdin_open = True
            buf = bytearray()

            def close_stdin():
                nonlocal stdin_open
                if stdin_open:
                    stdin_open = False
                    stdin.close()

            def pump():
                nonlocal write_pos
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise HistoryUnavailable("history_limit")
                wlist = [stdin_fd] if stdin_open else []
                readable, writable, _ = select.select([stdout_fd], wlist, [], remaining)
                if not readable and not writable:
                    raise HistoryUnavailable("history_limit")
                if writable:
                    try:
                        written = os.write(
                            stdin_fd, memoryview(query)[write_pos : write_pos + 4096]
                        )
                    except BlockingIOError:
                        written = 0
                    except BrokenPipeError:
                        close_stdin()
                    else:
                        write_pos += written
                        if write_pos >= len(query):
                            close_stdin()
                if readable:
                    try:
                        block = os.read(stdout_fd, 65536)
                    except BlockingIOError:
                        return True
                    if not block:
                        return False
                    buf.extend(block)
                return True

            def fill(need):
                while len(buf) < need:
                    if not pump():
                        raise HistoryUnavailable("history_unavailable")

            def read_line():
                while True:
                    nl = buf.find(b"\n")
                    if nl != -1:
                        line = bytes(buf[:nl])
                        del buf[: nl + 1]
                        return line
                    if len(buf) > 4096:
                        raise HistoryUnavailable("history_unavailable")
                    if not pump():
                        raise HistoryUnavailable("history_unavailable")

            for _ in chunk_oids:
                header = read_line().split()
                if len(header) != 3 or header[1] != b"blob":
                    raise HistoryUnavailable("history_unavailable")
                size = int(header[2])
                if size < 0 or size > remaining_budget:
                    raise HistoryUnavailable("history_limit")
                fill(size + 1)
                data = bytes(buf[:size])
                if buf[size : size + 1] != b"\n":
                    raise HistoryUnavailable("history_unavailable")
                del buf[: size + 1]
                remaining_budget -= size
                blobs.append(data)
            close_stdin()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise HistoryUnavailable("history_limit")
            if process.wait(timeout=remaining) != 0:
                raise HistoryUnavailable("history_unavailable")
        except subprocess.TimeoutExpired:
            raise HistoryUnavailable("history_limit") from None
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
    return blobs, remaining_budget


def git_cat_blobs(root, oids, *, budget=128 * 1024 * 1024):
    """Read multiple git blob OIDs via `git cat-file --batch`."""
    if not oids:
        return []
    require_repository(root)
    deadline = min(time.monotonic() + 12, read_deadline.get())
    command = [
        "git",
        "--git-dir=" + str(root / ".git"),
        "--literal-pathspecs",
        "cat-file",
        "--batch",
    ]
    blobs = []
    remaining_budget = budget
    for start in range(0, len(oids), 500):
        chunk, remaining_budget = _git_cat_blobs_chunk(
            root,
            command,
            oids[start : start + 500],
            remaining_budget,
            deadline=deadline,
        )
        blobs.extend(chunk)
    return blobs


def committed_snapshot(root, work, revision, *, audit_only=False):
    target = work / "snapshot"
    if archive.activated(root):
        from format3_store import pinned_export
        from shutil import copyfile, copytree, ignore_patterns

        if not re.fullmatch(SQLITE_REVISION, revision):
            raise ValueError("invalid_revision")
        with pinned_export(root, revision) as sealed:
            copytree(
                sealed,
                target,
                ignore=ignore_patterns("Bills", "trash-files", "ledger-format3.json"),
            )
        # The personal rules stay a live root file on format 3; reviewer prompts read them.
        if (root / "AGENTS.md").is_file() and not (target / "AGENTS.md").exists():
            copyfile(root / "AGENTS.md", target / "AGENTS.md")
        return target
    is_main = False
    if re.fullmatch(COMMIT, revision):
        try:
            is_main = main_commit(root) == revision
        except (ValueError, HistoryUnavailable):
            is_main = False
    if not is_main:
        info = read_jj(
            root,
            "log",
            "-r",
            revision + " & ::main",
            "--no-graph",
            "-T",
            "commit_id",
            limit=256,
        )
        if info != revision:
            raise ValueError("revision_unavailable")
    target.mkdir()
    budget = 128 * 1024 * 1024
    paths = ("--", "data/additions", "ledger.json") if audit_only else ()
    selected = []
    for row in git(root, "ls-tree", "-rz", revision, *paths).split(b"\0"):
        metadata, _, name = row.partition(b"\t")
        if not metadata.startswith((b"100644 blob ", b"100755 blob ")):
            continue
        path = name.decode()
        if path not in (
            "ledger.json",
            "AGENTS.md",
            "data/prices/mutual-funds.prices",
        ) and not re.fullmatch(
            r"(?:data/(?:expenses/|statements/)?[^/]+|extensions/[^/]+)\.json|data/additions/\d{4}\.jsonl",
            path,
        ):
            continue
        selected.append((path, metadata.split()[2].decode()))
    blobs = git_cat_blobs(root, [oid for _, oid in selected], budget=budget)
    for (path, _), data in zip(selected, blobs, strict=True):
        destination = target / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
    if not (target / "ledger.json").is_file():
        raise ValueError("snapshot_unavailable")
    return target


@dataclass(frozen=True)
class ReviewGrant:
    snapshot: str
    revision: str
    lines: tuple[str, ...]
    rules: tuple[str, ...]
    evidence: dict
    expires: float
    key: str
    carry: tuple = ()
    report: dict | None = None
    required: dict = field(default_factory=dict)
    rule_sources: dict = field(default_factory=dict)
    # Final passes already require every full audit record via audit_line.
    link_changes: bool = False


def issue_grant(
    root,
    work,
    revision,
    lines,
    evidence=None,
    *,
    rules=(),
    timeout=180,
    snapshot=None,
    documents=None,
    line_limit=3,
):
    if not re.fullmatch(COMMIT, revision) and not (
        archive.activated(root) and re.fullmatch(SQLITE_REVISION, revision)
    ):
        raise ValueError("invalid_revision")
    if len(lines) > line_limit or len(rules) > 3:
        raise ValueError("batch_limit")
    expires = time.time() + min(timeout, 180)
    snapshot = snapshot or committed_snapshot(root, work, revision)
    evidence = json.loads(encode(evidence or {}))
    scoped = {row["id"]: row for row in records(snapshot) if row["id"] in lines}
    if len(scoped) != len(lines):
        raise ValueError("invalid_batch_lines")
    linked = {identity: line_entry_ids(row) for identity, row in scoped.items()}
    entry_ids = set().union(*linked.values())
    cited, alternate, statement_entries = {}, [], {}
    if entry_ids:
        documents = load_readonly(snapshot) if documents is None else documents
        statements = documents[snapshot / "data/card-statements.json"]
        for entry in entries(documents):
            identity = entry["id"]
            if identity not in entry_ids:
                continue
            cited[identity] = list(entry["evidence"])
            for summary, _ in entry_statements(entry, statements):
                path = summary["source"]
                cited[identity].append(path)
                statement_entries.setdefault(path, set()).add(identity)
    for identity, row in scoped.items():
        current_paths = {
            path
            for entry_id in linked[identity]
            for path in cited.get(entry_id, ())
            if path.startswith("Bills/")
        }
        paths = evidence_paths(row) | current_paths
        sources = {path: revision for path in sorted(paths)}
        if row["kind"] == "change" and (info := recorded_revision(root, revision, row)):
            for change in row["paths"]:
                if change["path"].startswith("Bills/"):
                    sources[change["path"]] = (
                        info["parents"][0]
                        if change["status"] == "removed"
                        else info["commit"]
                    )
                if change.get("source", "").startswith("Bills/"):
                    sources[change["source"]] = info["parents"][0]
        # A hand change can have a historical version of the same file.
        current = [
            (path, revision)
            for path in sorted(current_paths)
            if sources[path] != revision
        ]
        for path, commit in [*sources.items(), *current]:
            key = [identity, path]
            handle = hashlib.sha256(encode(key).encode()).hexdigest()[:32]
            if (
                handle in evidence
                and evidence[handle].get("revision", revision) != commit
            ):
                previous = handle
                handle = hashlib.sha256(encode([*key, commit]).encode()).hexdigest()[
                    :32
                ]
                if handle not in evidence:
                    alternate.append((previous, handle))
            source = evidence.setdefault(
                handle, {"path": path, "line": identity, "revision": commit}
            )
            if commit == revision and (
                associated := statement_entries.get(path, set()) & linked[identity]
            ):
                source["entry_ids"] = sorted(associated)
    validate_evidence(root, revision, evidence.values())
    for previous, handle in alternate:
        source = evidence[previous]
        original = source.get("revision", revision)
        current = evidence[handle]["revision"]
        if archive.activated(root):
            lookup = ReviewLookup(
                root, ReviewGrant(str(snapshot), revision, (), (), {}, expires, "")
            )
            try:
                blob = lookup.source(source["path"], original) if original else None
                identical = blob is not None and blob == lookup.source(
                    source["path"], current
                )
            except (OSError, ValueError):
                identical = False
        else:
            identical = (
                original
                and (blob := git(root, "ls-tree", "-z", original, "--", source["path"]))
                and blob == git(root, "ls-tree", "-z", current, "--", source["path"])
            )
        if identical:
            # Preserve the existing handle and visual order when the file is identical.
            if current == revision:
                source["revision"] = current
            if "entry_ids" in evidence[handle]:
                source["entry_ids"] = evidence[handle]["entry_ids"]
            del evidence[handle]
    prepare_review_shadow(snapshot)
    return ReviewGrant(
        str(snapshot),
        revision,
        tuple(lines),
        tuple(rules),
        evidence,
        expires,
        secrets.token_hex(32),
    )


def validate_evidence(root, revision, sources):
    active = archive.activated(root)
    revisions = None
    ancestors = set()
    for source in sources:
        evidence_path(source["path"])
        historical = source.get("revision", revision)
        if active:
            if historical and re.fullmatch(SQLITE_REVISION, historical):
                # A native token sees the evidence live at its change, retired or not (archive.source).
                if historical[37:] > revision[37:]:
                    raise ValueError("invalid_evidence_revision")
                if historical[:36] != revision[:36] and historical not in ancestors:
                    # Restore rotates the current incarnation. Check the exact
                    # original token against this snapshot's retained changes.
                    change = archive.connect(root).change(int(historical[37:]))
                    if not change or change["incarnation"] != historical[:36]:
                        raise ValueError("invalid_evidence_revision")
                    ancestors.add(historical)
            elif historical and historical != revision:
                if revisions is None:
                    revisions = set(archive.revisions(root))
                if historical not in revisions:
                    raise ValueError("invalid_evidence_revision")
        elif historical and (
            not re.fullmatch(COMMIT, historical)
            or read_jj(
                root,
                "log",
                "-r",
                f"{historical} & ::{revision}",
                "--no-graph",
                "-T",
                "commit_id",
                limit=256,
            )
            != historical
        ):
            raise ValueError("invalid_evidence_revision")


def probe_grant(root):
    return ReviewGrant(
        str(root), "", (), (), {}, time.time() + 180, secrets.token_hex(32)
    )


def evidence_path(value):
    parts = value.split("/")
    if (
        len(parts) < 2
        or parts[0] != "Bills"
        or any(p in ("", ".", "..") or "\\" in p or "\0" in p for p in parts)
    ):
        raise ValueError("invalid_evidence_path")
    return Path(*parts)


def source_records(line):
    fields = (
        "files",
        "statement",
        "before",
        "after",
        "bill",
        "rule_changes",
        "entries",
        "rules",
        "details",
    )
    return [line[key] for key in fields if key in line]


def evidence_paths(row):
    value = source_records(row)
    return {
        path
        for key, many in [
            ("filed_path", False),
            ("source", False),
            ("evidence", True),
            ("sources", True),
        ]
        for path in identifiers(value, key, many=many)
        if path.startswith("Bills/")
    }


def line_entry_ids(row):
    from review_decisions import targets

    related = targets(row)[0] | set(identifiers(source_records(row), "entry-id"))
    if row.get("kind") == "review-action":
        related.update(change["entry_id"] for change in row.get("changes", []))
    return related


def entry_statements(entry, statements):
    """Filed membership and the printed rows for an entry, independent of its current date."""
    accounts = {p["account"] for p in entry["postings"]}
    membership = entry.get("statement") or {}
    for summary in statements:
        if summary.get("kind") == "bank":
            rows = [m for m in summary["members"] if m.get("entry-id") == entry["id"]]
            if rows or summary.get("assertion-id") == entry["id"]:
                yield summary, rows
        elif summary["end"] == membership.get("end") and summary["account"] in accounts:
            yield summary, [membership]


def identifiers(value, key, *, many=False):
    if isinstance(value, dict):
        for name, child in value.items():
            if name == key and isinstance(child, str):
                yield child
            elif many and name == key and isinstance(child, list):
                yield from (part for part in child if isinstance(part, str))
            elif isinstance(child, (dict, list)):
                yield from identifiers(child, key, many=many)
    elif isinstance(value, list):
        for child in value:
            yield from identifiers(child, key, many=many)


class ReviewLookup:
    def __init__(
        self,
        root,
        grant,
        visuals=None,
        receipts=None,
        *,
        omitted=None,
        sqlite_enabled=None,
    ):
        self.root, self.grant = root, grant
        self.ledger = Path(grant.snapshot)
        self.visuals = visuals or {}
        self.omitted = omitted or {}
        self.discovered = set()
        self.receipts = receipts
        self.version = None
        self._workbook = None
        self._revision_page = None
        self.sqlite_enabled = sqlite_enabled

    def uses_sqlite(self):
        return sqlite_backend(self.sqlite_enabled) is not None

    @cached_property
    def core(self):
        return PinnedCore(self.ledger)

    @cached_property
    def sqlite(self):
        return SqliteReads(self.ledger)

    @cached_property
    def audit_rows(self):
        return records(self.ledger)

    @cached_property
    def lines(self):
        if not self.grant.lines:
            return {}
        index = {row["id"]: row for row in self.audit_rows}
        return {identity: index[identity] for identity in self.grant.lines}

    @cached_property
    def documents(self):
        return load_readonly(self.ledger)

    @cached_property
    def entries_by_id(self):
        return {e["id"]: e for e in entries(self.documents)}

    @cached_property
    def source_entries(self):
        return set().union(*(line_entry_ids(line) for line in self.lines.values()))

    def registry(self):
        tools = {}
        for name, (description, identity, option) in TOOLS.items():
            args = {"cursor": {"type": "string"}}
            if identity:
                args[identity] = {"type": "string"}
            if option:
                args[option] = {"type": "integer"}
            if name == "precedent":
                args.update(
                    {
                        key: {"type": "string"}
                        for key in ("entry_id", "payee", "account")
                    }
                )
            tools["review_" + name] = (
                getattr(self, name),
                description,
                args,
                [identity] if identity else [],
            )
        return tools

    def precedent(self, store, entry_id=None, payee=None, account=None, cursor=None):
        from review_decisions import entry_issues

        def normalized(name):
            return re.sub(r"[^\w]+", " ", name.casefold()).strip()

        def merchant(entry):
            return re.split(r"\s+[—–·]\s+", entry["description"], maxsplit=1)[0]

        if entry_id and entry_id not in self.source_entries | self.discovered:
            return {"status": "outside_grant"}
        actual = {e["id"]: e for e in store.VISIBLE}
        entry_id = entry_id or (
            next(iter(self.source_entries)) if len(self.source_entries) == 1 else None
        )
        anchor = actual.get(entry_id)
        if not payee and not account and anchor:
            payee = merchant(anchor)
        if not (payee or account) or account and account not in store.DECLARED:
            return {"status": "invalid_arguments"}
        candidates = [
            e
            for e in actual.values()
            if e["id"] != entry_id
            and (not anchor or e["date"] <= anchor["date"])
            and (not payee or normalized(merchant(e)) == normalized(payee))
            and (not account or any(p["account"] == account for p in e["postings"]))
        ]
        ranked = store.search_entries(
            " ".join(filter(None, [payee, account])), limit=None, candidates=candidates
        )
        rows = self.audit_rows
        by_entry, outcomes, matches, evidence = entry_issues(rows), {}, [], {}
        for row in rows:
            if "review_issue_id" in row:
                outcomes.setdefault(row["review_issue_id"], []).append(row)
        for entry in ranked:
            history = []
            related = (
                r
                for issue in by_entry.get(entry["id"], ())
                for r in outcomes.get(issue, ())
            )
            for row in sorted(related, key=lambda r: (r["time"], r["id"])):
                if row["kind"] == "review-message" and row["actor"] != "user":
                    continue
                item = {
                    k: row[k]
                    for k in (
                        "id",
                        "kind",
                        "time",
                        "text",
                        "note",
                        "entry_id",
                        "rule_id",
                    )
                    if k in row
                }
                if question := self.answered_questions.get(row["id"]):
                    item["in_reply_to"] = question
                item["evidence_ids"] = []
                for file in row.get("message_evidence", []):
                    handle = hashlib.sha256(file["path"].encode()).hexdigest()[:32]
                    evidence[handle] = file
                    item["evidence_ids"].append(handle)
                history.append(item)
            matches.append(dict(entry=entry, history=history))
        days = [e["date"] for e in ranked]
        result = self.page(
            "precedent",
            [entry_id, payee, account],
            dict(
                matches=matches,
                oldest=min(days, default=None),
                newest=max(days, default=None),
            ),
            cursor,
        )
        if result["status"] == "available":
            self.discovered.update(e["id"] for e in ranked)
            self.grant.evidence.update(evidence)
        return result

    def period_checks(self, store, cursor=None):
        report = self.period_report(store)
        return (
            self.page("period_checks", [], report, cursor)
            if report is not None
            else {"status": "outside_grant"}
        )

    def period_report(self, store):
        from check_store import check_card_statements
        from review import snapshot
        from strict_check import StrictCheckError, check

        if not self.lines:
            return None
        if not hasattr(self, "_period_report"):
            selected = [e for e in store.VISIBLE if e["id"] in self.source_entries]
            days = [e["date"] for e in selected] + [
                row["statement"]["periodEnd"]
                for row in self.lines.values()
                if row["kind"] == "statement"
                and (row.get("statement") or {}).get("periodEnd")
            ]
            days = days or [row["time"][:10] for row in self.lines.values()]
            start, end = min(days), max(days)
            mismatches, duplicates = [], {}

            def failure(kind, day, **details):
                where = (
                    "period"
                    if day and start <= day <= end
                    else "outside_period"
                    if day
                    else "unknown"
                )
                mismatches.append(dict(check=kind, scope=where, date=day, **details))

            try:
                check(self.documents, self.ledger)
            except StrictCheckError as exc:
                failure(exc.kind, (exc.refusal or {}).get("date"), balance=exc.refusal)
            try:
                statements = check_card_statements(self.documents, self.ledger)[
                    "statements"
                ]
            except ValueError as exc:
                days_in_error = re.findall(r"\b\d{4}-\d{2}-\d{2}\b", str(exc))
                failure(
                    "statement_membership_or_balance", next(iter(days_in_error), None)
                )
                statements = []
            state = snapshot(
                self.ledger, documents=self.documents, lines=self.audit_rows
            )
            for pair in state["items"]:
                if pair["kind"] == "duplicate" and any(
                    start <= e["date"] <= end for e in pair["entries"]
                ):
                    ids = tuple(sorted(e["id"] for e in pair["entries"]))
                    duplicates[ids] = pair["machineReason"]
            for entry in selected:
                amount = state["entries"][entry["id"]]["amount"]
                for other in store.entries_near(entry["date"], amount=amount):
                    if other["id"] != entry["id"]:
                        same_ref = bool(
                            entry["references"]
                            and entry["references"] == other.get("references")
                        )
                        duplicates.setdefault(
                            tuple(sorted((entry["id"], other["id"]))),
                            "matching_reference"
                            if same_ref
                            else "matching_amount_near_date",
                        )
            self._period_report = dict(
                period=[start, end],
                mismatches=mismatches,
                statements=statements,
                suspected_duplicates=[
                    dict(entries=ids, reason=why)
                    for ids, why in sorted(duplicates.items())
                ],
            )
        return self._period_report

    def check(self):
        return (
            {"status": "expired_grant"} if time.time() >= self.grant.expires else None
        )

    def continuation(self, tool, args, raw, cursor):
        digest = hashlib.sha256(raw.encode()).hexdigest()
        binding = encode([tool, args, digest])

        def token(offset):
            mac = hmac.digest(
                bytes.fromhex(self.grant.key),
                (str(offset) + binding).encode(),
                "sha256",
            ).hex()
            return f"{offset:x}.{mac}"

        if cursor is None:
            return 0, token
        if re.fullmatch(r"[0-9a-f]{1,12}\.[0-9a-f]{64}", cursor):
            offset = int(cursor.split(".")[0], 16)
            if hmac.compare_digest(cursor, token(offset)):
                return offset, token
        raise ValueError("invalid_cursor")

    def page(self, tool, args, value, cursor=None):
        return self.serialized_page(tool, args, encode(value), cursor)

    def serialized_page(self, tool, args, raw, cursor):
        result = self.page_slice(tool, args, raw, cursor)
        if result is None:
            return {"status": "invalid_cursor"}
        data, following = result
        return {"status": "available", "data": data, "next": following}

    def page_slice(self, tool, args, raw, cursor=None):
        # Chunk serialized JSON so even an oversized individual field can be read.
        self.version = hashlib.sha256(raw.encode()).hexdigest()
        try:
            offset, token = self.continuation(tool, args, raw, cursor)
        except ValueError:
            return None
        # A final review can have many pages of audit and revision history.
        # Use the available wire budget, still checking JSON escaping below.
        history = self.grant.link_changes and tool in ("audit_line", "revision")
        end = min(len(raw), offset + (PAGE - 256 if history else PAGE // 2))
        while len(json.dumps(raw[offset:end]).encode()) > PAGE - 256:
            end = offset + (end - offset) * 3 // 4
        if self.receipts and end == len(raw):
            with self.receipts.open("a") as output:
                output.write(encode([tool, args]) + "\n")
        return raw[offset:end], token(end) if end < len(raw) else None

    def pending(self, cursor=None, limit=3):
        if error := self.check():
            return error
        if not 1 <= limit <= 3:
            return {"status": "invalid_arguments"}
        rows = [
            {
                k: row[k]
                for k in (
                    "id",
                    "time",
                    "kind",
                    "outcome",
                    "entry_id",
                    "entry_ids",
                    "rule_id",
                )
                if k in row
            }
            for row in self.lines.values()
        ]
        for item in rows:
            source = self.lines[item["id"]]
            item["evidence_ids"] = list(self.line_evidence(item["id"]))
            if item["id"] in self.grant.required:
                item["required"] = lookup_calls(self.grant.required[item["id"]])
            if source["kind"] == "statement":
                item["statement_id"] = next(
                    (
                        s["id"]
                        for s in self.documents[
                            self.ledger / "data/card-statements.json"
                        ]
                        if statement_matches(source, s)
                    ),
                    None,
                )
        try:
            offset, token = self.continuation("pending", [limit], encode(rows), cursor)
        except ValueError:
            return {"status": "invalid_cursor"}
        end = offset + limit
        result = {
            "items": rows[offset:end],
            "rules": list(self.grant.rules),
            "next": token(end) if end < len(rows) else None,
        }
        if self.grant.rule_sources:
            result["rule_requirements"] = {
                rule: dict(required=lookup_calls([("rule", [rule])]), sources=sources)
                for rule, sources in self.grant.rule_sources.items()
            }
        if self.grant.carry:
            result["carry"] = list(self.grant.carry)
        if len(encode(result).encode()) > PAGE:
            return {
                "status": "page_limit",
                "note": "Read individual audit lines for source handles and required calls.",
                **result,
                "items": [{"id": row["id"]} for row in rows[offset:end]],
            }
        return result

    def run_facts(self, cursor=None):
        if self.grant.report is None:
            return {"status": "outside_grant"}
        return self.page("run_facts", [], self.grant.report, cursor)

    def line_evidence(self, line_id):
        # A shared path has a distinct citation ID for each audit line.
        return self.evidence_handles_text(line_id, None)

    def evidence_handles(self, value):
        return self.evidence_handles_text(value.get("id"), encode(value))

    def evidence_handles_text(self, identity, raw):
        return {
            handle: dict(
                label=source.get("label") or Path(source["path"]).name,
                pages=source.get("pages"),
                **(
                    {"too_many_pages": self.omitted[handle]}
                    if handle in self.omitted
                    else {}
                ),
            )
            for handle, source in self.grant.evidence.items()
            if ("line" in source and source["line"] == identity)
            or (
                raw is not None
                and (
                    identity in source.get("entry_ids", ())
                    or encode(source["path"]) in raw
                )
            )
        }

    def audit_line(self, line_id, cursor=None):
        if line_id not in self.lines:
            return {"status": "outside_grant"}
        value = dict(
            record=self.lines[line_id],
            evidence=self.line_evidence(line_id),
        )
        if line_id in self.grant.required:
            value["required"] = lookup_calls(self.grant.required[line_id])
        return self.page("audit_line", [line_id], value, cursor)

    def entry_changes(self, entry_id):
        if entry_id not in self.source_entries | self.discovered:
            return None
        if self.grant.link_changes:
            return [
                {"audit_line": line["id"], "kind": line["kind"]}
                for line in self.lines.values()
                if entry_id in line_entry_ids(line)
            ]
        changes = [
            change
            for line in self.lines.values()
            for change in (
                line.get("changes", [])
                if line["kind"] == "review-action"
                else [line, *line.get("entries", [])]
            )
            if change.get("entry_id", change.get("id")) == entry_id
        ]
        return changes

    @cached_property
    def answered_questions(self):
        """Keep a short answer with the exact earlier turn it answers, within one issue."""
        prompts, answers = {}, {}
        for row in self.audit_rows:
            kind = row["kind"]
            if kind == "review" and row.get("verdict") == "issue":
                prompts[row["id"]] = (row["id"], row.get("decide"))
            elif kind == "review-carry-over":
                prompts[row["id"]] = (row["review_issue_id"], row["decide"])
            elif kind == "review-message":
                issue = row["review_issue_id"]
                if row["actor"] == "reviewer":
                    prompts[row["id"]] = (issue, row["text"])
                elif row["actor"] == "user" and row.get("reply_to") in prompts:
                    parent, text = prompts[row["reply_to"]]
                    if issue == parent and text:
                        answers[row["id"]] = text
        return answers

    def owner_decisions(self, entry_id):
        """All committed owner decisions for this entry, independent of batch selection.

        Project multi-entry actions onto this entry. Context never issues edit or
        evidence grants for siblings, and is paged with the rest of the entry.
        """
        from review_decisions import entry_issues

        from review_checks import confirmations, still_applies

        issues = entry_issues(self.audit_rows).get(entry_id, set())
        decisions = {
            r["id"]: (fact, question)
            for r, fact, question in confirmations(self.audit_rows)
            if entry_id in (fact["target"], fact["purchase"])
        }
        result = []
        for row in self.audit_rows:
            kind = row["kind"]
            direct = kind in (
                "correction",
                "review-action",
            ) and entry_id in line_entry_ids(row)
            linked = row.get("review_issue_id") in issues
            direct = direct or row["id"] in decisions
            if not (
                direct
                or (
                    linked
                    and (
                        kind == "review-resolution"
                        or kind == "review-message"
                        and row.get("actor") == "user"
                    )
                )
            ):
                continue
            item = {
                key: row[key]
                for key in (
                    "id",
                    "kind",
                    "time",
                    "actor",
                    "action",
                    "entry_id",
                    "review_issue_id",
                    "reason",
                    "note",
                    "text",
                    "before",
                    "after",
                    "decision",
                    "changed_fields",
                )
                if key in row
            }
            if question := self.answered_questions.get(row["id"]):
                item["in_reply_to"] = question
            if row["id"] in decisions:
                fact, question = decisions[row["id"]]
                item["confirmed_fact"] = dict(
                    field=fact["field"],
                    payment=fact["target"],
                    purchase=fact["purchase"],
                    meaning=fact["note"],
                    question=question,
                    still_applies=still_applies(fact, self.entries_by_id),
                )
            if kind == "review-action":
                item["changes"] = [
                    {key: value for key, value in change.items() if key != "other_id"}
                    for change in row["changes"]
                    if change["entry_id"] == entry_id
                ]
            result.append(item)
        return result

    def entry_cycle(self, item):
        """Read-only cycle and cutoff facts; membership absence at cutoff is inconclusive."""
        from recurring import period_for, same_payment

        if not item:
            return dict(recurring=[], statement_cutoffs=[])
        documents = self.documents
        accounts = documents[self.ledger / "data/accounts.json"]["accounts"]
        linked = item.get("rule") or {}
        statements = documents[self.ledger / "data/card-statements.json"]
        recurring = []
        for rule in documents[self.ledger / "data/forecast.json"]:
            if rule["id"] != linked.get("id"):
                continue
            payments = []
            for other in entries(documents):
                link = other.get("rule") or {}
                if link.get("id") == rule["id"] or same_payment(other, rule, accounts):
                    payments.append(
                        dict(
                            date=other["date"],
                            status=other["status"],
                            period=link.get("occurrence")
                            or period_for(rule, other["date"]),
                            linked=link.get("id") == rule["id"],
                            statement_ids=[
                                s["id"] for s, _ in entry_statements(other, statements)
                            ],
                        )
                    )
            recurring.append(
                dict(
                    rule_id=rule["id"],
                    schedule=rule["schedule"],
                    next_date=rule["date"],
                    period=linked.get("occurrence") or period_for(rule, item["date"]),
                    payments=sorted(payments, key=lambda p: p["date"]),
                )
            )
        used = {p["account"] for p in item["postings"]}
        membership = {s["id"] for s, _ in entry_statements(item, statements)}
        cutoffs = [
            dict(
                statement_id=s["id"],
                account=s["account"],
                start=s["start"],
                end=s["end"],
                member=s["id"] in membership,
                on_closing_date=item["date"] == s["end"],
                membership_conclusion=(
                    "filed"
                    if s["id"] in membership
                    else "inconclusive_at_cutoff"
                    if item["date"] == s["end"]
                    else "not_filed"
                ),
            )
            for s in statements
            if s["account"] in used and s["start"] <= item["date"] <= s["end"]
        ]
        return dict(recurring=recurring, statement_cutoffs=cutoffs)

    def entry_context_text(self, raw, entry_id):
        item = json.loads(raw) if raw else None
        return encode(
            dict(
                owner_decisions=self.owner_decisions(entry_id),
                repayment_matches=self.repayment_matches(item),
                **(
                    {"settled_reimbursement": settlement}
                    if (settlement := self.settlement(item))
                    else {}
                ),
                cycle=self.entry_cycle(item),
            )
        )[1:-1]

    def entry_reply(self, wire_id, entry_id, cursor=None):
        changes = self.entry_changes(entry_id)
        if changes is None:
            return None
        if backend := sqlite_backend(self.sqlite_enabled):

            def sqlite_query(view):
                raw, statements, accounts = self.sqlite.review(view, entry_id)
                handles = self.evidence_handles_text(
                    entry_id if raw is not None else None, raw or "{}"
                )
                body = (
                    f'{{"entry":{raw or "null"},"changes":{encode(changes)},'
                    f'"statements":{statements},"evidence":{encode(handles)},"accounts":{accounts},'
                    f"{self.entry_context_text(raw, entry_id)}}}"
                )
                page = self.page_slice("entry", [entry_id], body, cursor)
                return backend.review_reply(wire_id, *(page or (None, None)))

            return self.sqlite.read(backend, sqlite_query, lambda: None, sealed=True)

        def query(snapshot):
            raw = snapshot.entry_text(entry_id)
            handles = self.evidence_handles_text(
                entry_id if raw is not None else None, raw or "{}"
            )
            body = snapshot.review_entry_text(
                entry_id, encode(changes), encode(handles)
            )
            body = body[:-1] + "," + self.entry_context_text(raw, entry_id) + "}"
            page = self.page_slice("entry", [entry_id], body, cursor)
            return snapshot.review_reply(wire_id, *(page or (None, None)))

        return self.core.read(query, lambda: None)

    def settlement(self, item):
        from review_checks import settled_group

        return settled_group(
            item,
            self.entries_by_id.values(),
            self.documents[self.ledger / "data/accounts.json"]["accounts"],
        )

    def repayment_matches(self, item):
        from review_checks import available, possible_duplicates, share

        accounts = self.documents[self.ledger / "data/accounts.json"]["accounts"]
        if not item or not (person := share(item, accounts)) or person[2] >= 0:
            return []
        paired = possible_duplicates(
            self.entries_by_id.values(),
            self.documents[self.ledger / "data/card-statements.json"],
        )
        return [
            dict(id=e["id"], date=e["date"], description=e["description"])
            for e in available(
                item, self.entries_by_id, accounts, self.audit_rows, paired
            )[:10]
        ]

    def entry(self, entry_id, cursor=None):
        changes = self.entry_changes(entry_id)
        if changes is None:
            return {"status": "outside_grant"}
        item = self.entries_by_id.get(entry_id)
        accounts = self.documents[self.ledger / "data/accounts.json"]["accounts"]
        memberships = (
            [
                summary
                for summary, _ in entry_statements(
                    item, self.documents[self.ledger / "data/card-statements.json"]
                )
            ]
            if item
            else []
        )
        return self.page(
            "entry",
            [entry_id],
            dict(
                entry=item,
                changes=changes,
                statements=memberships,
                evidence=self.evidence_handles(item or {}),
                accounts={
                    p["account"]: accounts[p["account"]] for p in item["postings"]
                }
                if item
                else {},
                owner_decisions=self.owner_decisions(entry_id),
                repayment_matches=self.repayment_matches(item),
                **(
                    {"settled_reimbursement": settlement}
                    if (settlement := self.settlement(item))
                    else {}
                ),
                cycle=self.entry_cycle(item),
            ),
            cursor,
        )

    def rule(self, rule_id, cursor=None):
        from recurring import (
            payment_history,
            recompute_estimate,
            read_only_pass,
            same_payment,
            varying_details,
        )
        from rules_service import digest, ignored_entries

        if rule_id not in self.grant.rules and not any(
            rule_id == line.get("rule_id")
            or any(x["id"] == rule_id for x in line.get("rule_changes", []))
            for line in self.lines.values()
        ):
            return {"status": "outside_grant"}
        rule = next(
            (
                r
                for r in self.documents[self.ledger / "data/forecast.json"]
                if r["id"] == rule_id
            ),
            None,
        )
        accounts = self.documents[self.ledger / "data/accounts.json"]["accounts"]
        lines = self.audit_rows
        ignored = ignored_entries(lines)
        actual = [e for e in entries(self.documents) if e["id"] not in ignored]
        history = [
            line
            for line in lines
            if rule_id == line.get("rule_id")
            or any(x["id"] == rule_id for x in line.get("rule_changes", []))
        ]
        with read_only_pass():
            paid = (
                []
                if rule is None
                else payment_history(rule, actual, accounts)
                if rule["amount"] == "varies"
                else [
                    e
                    for e in actual
                    if (e.get("rule") or {}).get("id") == rule_id
                    or same_payment(e, rule, accounts)
                ]
            )
            details = varying_details(rule, actual, accounts, paid=paid) if rule else {}
            if "varying" in details:
                from copy import deepcopy
                from recurring import paying

                projected = deepcopy(rule)
                recompute_estimate(projected, actual, accounts)
                debit = paying(projected, accounts)
                details["varying"].update(
                    estimate_on_save=debit["amount"].removeprefix("-"),
                    currency=debit["commodity"],
                    sample_size=min(3, len(paid)),
                )
        return self.page(
            "rule",
            [rule_id],
            dict(
                rule=rule,
                history=history,
                evidence=self.evidence_handles(rule or {}),
                settings=self.documents.get(
                    self.ledger / "data/recurring-settings.json", {}
                ),
                **(
                    dict(
                        version=digest(rule),
                        payments=paid,
                        **details,
                    )
                    if rule
                    else {}
                ),
            ),
            cursor,
        )

    def statement_allowed(self, summary):
        return any(
            source["path"] == summary["source"] and source.get("entry_ids")
            for source in self.grant.evidence.values()
        ) or any(statement_matches(line, summary) for line in self.lines.values())

    @cached_property
    def statement_credits(self):
        """Keep filed credit rows independent of the reviewer's short page notes."""
        from decimal import Decimal
        from reconcile_statement import filed_details, validate_rows

        facts = []
        for summary in self.documents[self.ledger / "data/card-statements.json"]:
            if summary["kind"] != "card" or not self.statement_allowed(summary):
                continue
            handles = [
                handle
                for handle, source in self.grant.evidence.items()
                if source["path"] == summary["source"]
                and source.get("revision") == self.grant.revision
                and not source.get("pages")
            ]
            if not handles:
                continue
            try:
                rows = validate_rows(
                    filed_details(self.ledger, self.documents, summary)["rows"]
                )
            except (ValueError, KeyError, OSError, TypeError):
                # Supplemental only. The regular statement lookup and its
                # required receipts still handle unreadable reconciliations.
                continue
            credits = [r for r in rows if r["direction"] == "Credit"]
            total = sum((Decimal(r["amount"]) for r in credits), Decimal(0))
            fact = dict(
                evidence=handles,
                statement_id=summary["id"],
                printed_credits=summary["credits"],
                filed_credit_sum=str(total),
                credit_count=len(credits),
                all_rows_present=len(rows) == summary["rows"],
            )
            # Large statements can still be read in full with review_statement.
            if len(credits) <= 50:
                fact["credits"] = [
                    dict(page=r["page"], date=r["date"], amount=r["amount"])
                    for r in credits
                ]
            facts.append(fact)
        return facts

    def statement(self, statement_id, cursor=None):
        from reconcile_statement import filed_details

        summaries = self.documents[self.ledger / "data/card-statements.json"]
        summary = next((s for s in summaries if s["id"] == statement_id), None)
        if not summary or not self.statement_allowed(summary):
            return {"status": "outside_grant"}
        result = filed_details(self.ledger, self.documents, summary)
        result["evidence"] = self.evidence_handles(summary)
        result["decisions"] = [
            line.get("decisions")
            for line in self.lines.values()
            if statement_matches(line, summary)
        ]
        result["chain"] = [s for s in summaries if s["account"] == summary["account"]]
        self.discovered.update(identifiers(result, "entry_id"))
        return self.page("statement", [statement_id], result, cursor)

    def revision(self, line_id, parent_index=0, cursor=None):
        line = self.lines.get(line_id)
        if not line:
            return {"status": "outside_grant"}
        if line["kind"] == "baseline":
            return self.page("revision", [line_id, parent_index], line, cursor)
        # Only retain one in-flight diff, scoped to this lookup. Each page still
        # authenticates its cursor and only the last page earns a receipt.
        key = (self.grant.revision, line_id, parent_index)
        if cursor and self._revision_page and self._revision_page[0] == key:
            result = self.serialized_page(
                "revision", [line_id, parent_index], self._revision_page[1], cursor
            )
            if result.get("status") == "available" and not result["next"]:
                self._revision_page = None
            return result
        info = recorded_revision(self.root, self.grant.revision, line)
        if not info:
            return {"status": "revision_unavailable"}
        if not 0 <= parent_index < len(info["parents"]):
            return {"status": "invalid_parent"}
        if "native_changes" in info:
            patch = encode(info.pop("native_changes"))
            if len(patch.encode()) > HISTORY_BYTES:
                return {"status": "history_limit"}
        elif archive.activated(self.root):
            patch = archive.parent_diff(self.root, line_id, parent_index)
            if patch is None:
                return {"status": "revision_unavailable"}
        else:
            patch = read_jj(
                self.root,
                "diff",
                "--from",
                info["parents"][parent_index],
                "--to",
                info["commit"],
                "--git",
                archive.diff_files(line),
                limit=HISTORY_BYTES,
            )
        details = dict(info, diff=patch)
        if self.grant.link_changes:
            # The final pass must also read this exact record through audit_line.
            # Keep the full parent diff here without repeating the recorded changes.
            details["audit_line"] = line_id
        else:
            details.update(
                paths=line.get("paths"),
                entries=line.get("entries"),
                rules=line.get("rules"),
            )
        # Keep the ordinary response byte-identical for checkpoint signatures.
        details["moved"] = bool(line.get("commit") and line["commit"] != info["commit"])
        raw = encode(details)
        result = self.serialized_page("revision", [line_id, parent_index], raw, cursor)
        if self.receipts and result.get("next"):
            self._revision_page = (key, raw)
        return result

    def source(self, path, revision):
        relative = evidence_path(path)
        root = self.root
        if archive.activated(root):
            # Live or archived bytes by revision token: a save during the turn cannot remove them.
            revision = revision or self.grant.revision
            if not re.fullmatch(f"{COMMIT}|{SQLITE_REVISION}", revision):
                raise ValueError("invalid_revision")
            data = archive.source(root, revision, path)
            return data if data is not None and len(data) <= SOURCE else None
        if not revision:
            directory = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                for part in relative.parts[:-1]:
                    child = os.open(
                        part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
                    )
                    os.close(directory)
                    directory = child
                with os.fdopen(
                    os.open(
                        relative.name, os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory
                    ),
                    "rb",
                ) as stream:
                    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                        raise ValueError("evidence_unavailable")
                    data = stream.read(SOURCE + 1)
            finally:
                os.close(directory)
        else:
            if not re.fullmatch(COMMIT, revision):
                raise ValueError("invalid_revision")
            listed = git(
                self.root, "ls-tree", "-rz", "-l", revision, "--", path
            ).rstrip(b"\0")
            metadata, _, name = listed.partition(b"\t")
            row = metadata.split()
            if (
                name != path.encode()
                or len(row) != 4
                or row[0] not in (b"100644", b"100755")
            ):
                raise ValueError("evidence_unavailable")
            data = (
                git(self.root, "cat-file", "blob", row[2].decode(), limit=SOURCE)
                if int(row[3]) <= SOURCE
                else None
            )
        return data if data is not None and len(data) <= SOURCE else None

    def statement_export(self, path):
        if Path(path).suffix.lower() in WORKBOOK_EXTENSIONS:
            return next(
                (
                    s["id"]
                    for s in self.documents[self.ledger / "data/card-statements.json"]
                    if s["kind"] == "bank" and s["source"] == path
                ),
                None,
            )

    def _text(self, data, path):
        # Reuse just the last workbook within this lookup. Each cursor still
        # checks the grant and reads the source before using previously parsed cells.
        suffix = Path(path).suffix.lower()
        if suffix not in WORKBOOK_EXTENSIONS:
            return evidence_text(data)
        key = (suffix, hashlib.sha256(data).digest())
        if self._workbook is None or self._workbook[0] != key:
            self._workbook = (key, evidence_text(data, path))
        return self._workbook[1]

    def evidence_pages(self, identity):
        """Pages requiring a lookup, or None for a source that could not be read."""
        import pypdfium2 as pdfium

        source = self.grant.evidence[identity]
        visuals = {v["page"] for v in self.visuals.get(identity, [])}
        omitted = self.omitted.get(identity, {})
        try:
            data = self.source(
                source["path"], source.get("revision", self.grant.revision)
            )
            if data is None:
                return None
            if self.statement_export(source["path"]):
                return set()
            if (
                Path(source["path"]).suffix.lower()
                in TEXT_EXTENSIONS | WORKBOOK_EXTENSIONS
            ):
                self._text(data, source["path"])
                return {1}
            if data.startswith(b"%PDF"):
                with pdfium.PdfDocument(data) as pdf:
                    pages = source.get("pages", range(1, len(pdf) + 1))
                    if not 0 < len(pdf) <= 100 or not pages:
                        return None
                    skipped = {
                        i
                        for start, end in omitted.get("ranges", [])
                        for i in range(start, end + 1)
                    }
                    required = set(pages) - visuals - skipped
                    for index in required:
                        if not 1 <= index <= len(pdf):
                            return None
                        with (
                            closing(pdf[index - 1]) as item,
                            closing(item.get_textpage()) as text,
                        ):
                            if not text.get_text_bounded().strip():
                                return None
                    return required
            if len(visuals) > 1 or omitted:
                return visuals
            return set() if visuals else None
        except (OSError, ValueError, pdfium.PdfiumError):
            return None

    def evidence(self, evidence_id, page=1, cursor=None):
        result = self._evidence(evidence_id, page, cursor)
        if result.get("status") in {
            "too_many_pages",
            "oversized",
            "visual_unavailable",
            "unsupported",
            "password_required",
            "evidence_unavailable",
        }:
            call = encode(["evidence", [evidence_id, page]])
            if self.receipts:
                with self.receipts.with_suffix(".outcomes.jsonl").open("a") as output:
                    output.write(call + "\n")
        return result

    def _evidence(self, evidence_id, page=1, cursor=None):
        if evidence_id not in self.grant.evidence:
            return {"status": "outside_grant"}
        import pypdfium2 as pdfium
        from PIL import Image, UnidentifiedImageError

        source = self.grant.evidence[evidence_id]
        path = source["path"]
        label = source.get("label", Path(path).name)
        omitted = self.omitted.get(evidence_id, {})
        if omitted and not 1 <= page <= omitted["pages"]:
            return {"status": "invalid_page"}
        if any(first <= page <= last for first, last in omitted.get("ranges", [])):
            return dict(
                status="too_many_pages", label=label, page=page, pages=omitted["pages"]
            )
        try:
            data = self.source(path, source.get("revision", self.grant.revision))
            if data is None:
                return {"status": "oversized", "label": label}
            result = dict(
                label=label,
                required=source.get("pages", "all"),
                visuals=self.visuals.get(evidence_id, []),
            )
            if (
                Path(path).suffix.lower() in TEXT_EXTENSIONS | WORKBOOK_EXTENSIONS
                and not self.statement_export(path)
            ):
                text = self._text(data, path)
                size = source.get("text_page_chars", max(1, len(text)))
                count = max(1, (len(text) + size - 1) // size)
                if not 1 <= page <= count:
                    return {"status": "invalid_page"}
                result.update(
                    page=page, pages=count, text=text[(page - 1) * size : page * size]
                )
            elif statement_id := self.statement_export(path):
                return dict(
                    status="statement_export",
                    label=label,
                    statement_id=statement_id,
                    note="Bank statement export reconciled by Statements. Check the filed statement record.",
                )
            elif data.startswith(b"%PDF"):
                with pdfium.PdfDocument(data) as pdf:
                    if not 0 < len(pdf) <= 100:
                        return {"status": "oversized", "label": label}
                    if not 1 <= page <= len(pdf):
                        return {"status": "invalid_page"}
                    with (
                        closing(pdf[page - 1]) as item,
                        closing(item.get_textpage()) as text,
                    ):
                        result.update(
                            page=page, pages=len(pdf), text=text.get_text_bounded()
                        )
                        if not result["text"].strip() and not any(
                            v["page"] == page for v in result["visuals"]
                        ):
                            return {
                                "status": "visual_unavailable",
                                "label": label,
                                "page": page,
                                "pages": len(pdf),
                            }
            elif result["visuals"]:
                visual = next((v for v in result["visuals"] if v["page"] == page), None)
                if visual is None:
                    return {"status": "invalid_page"}
                result.update(
                    page=page,
                    pages=omitted.get(
                        "pages", max(v["page"] for v in result["visuals"])
                    ),
                    visuals=[visual],
                )
            else:
                with Image.open(
                    io.BytesIO(data), formats=["PNG", "JPEG", "WEBP"]
                ) as image:
                    # Large images that fit the attachment budget already have a visual.
                    status = (
                        "oversized"
                        if image.width * image.height > PIXELS
                        else "visual_unavailable"
                    )
                return {"status": status, "label": label}
        except Image.DecompressionBombError:
            return {"status": "oversized", "label": label}
        except (UnidentifiedImageError, UnsupportedWorkbook):
            return {"status": "unsupported", "label": label}
        except pdfium.PdfiumError as exc:
            return {
                "status": "password_required"
                if exc.err_code == 4
                else "evidence_unavailable",
                "label": label,
            }
        except (OSError, ValueError):
            return {"status": "evidence_unavailable", "label": label}
        return self.page("evidence", [evidence_id, page], result, cursor)

    def images(self, work):
        import pypdfium2 as pdfium
        from PIL import Image, ImageOps

        images, total, prepared = [], 0, {}

        def attach(page, prepare, *args):
            nonlocal total
            if len(images) >= VISUAL_LIMIT:
                return False
            content, suffix = prepare(*args)
            if total + len(content) > VISUAL_BYTES:
                return False
            target = work / f"review-image-{len(images) + 1}.{suffix}"
            target.write_bytes(content)
            total += len(content)
            images.append(target)
            self.visuals.setdefault(identity, []).append(
                dict(page=page, image=len(images))
            )
            return True

        def omit(first, last, count):
            self.omitted.setdefault(identity, dict(pages=count, ranges=[]))[
                "ranges"
            ].append((first, last))

        for identity, source in self.grant.evidence.items():
            if self.check():
                break
            if (
                Path(source["path"]).suffix.lower()
                in TEXT_EXTENSIONS | WORKBOOK_EXTENSIONS
            ):
                continue
            revision = source.get("revision", self.grant.revision)
            key = (source["path"], revision, tuple(source.get("pages") or ()))
            if key in prepared:
                previous = prepared[key]
                if previous in self.visuals:
                    self.visuals[identity] = self.visuals[previous]
                if previous in self.omitted:
                    self.omitted[identity] = self.omitted[previous]
                continue
            prepared[key] = identity
            try:
                data = self.source(source["path"], revision)
                if not data:
                    continue
                if data.startswith(b"%PDF"):
                    with pdfium.PdfDocument(data) as pdf:
                        if not 0 < len(pdf) <= 100:
                            continue
                        explicit = source.get("pages")
                        pages = (
                            explicit if explicit is not None else range(1, len(pdf) + 1)
                        )
                        for i in pages:
                            if self.check():
                                break
                            if 1 <= i <= len(pdf):
                                with (
                                    closing(pdf[i - 1]) as item,
                                    closing(item.get_textpage()) as text,
                                ):
                                    scan = not text.get_text_bounded().strip()
                                render_page = scan or i == 1 or explicit is not None
                                if (
                                    render_page
                                    and not attach(i, render, pdf, i)
                                    and scan
                                ):
                                    omit(i, i, len(pdf))
                else:
                    with Image.open(
                        io.BytesIO(data), formats=["PNG", "JPEG", "WEBP"]
                    ) as image:
                        count, _ = receipt_tiles(image)
                        resize = count > 1 or image.width * image.height > PIXELS
                        image_format = image.format
                        image.verify()
                    if len(images) >= VISUAL_LIMIT:
                        omit(1, count, count)
                    elif resize:
                        with Image.open(
                            io.BytesIO(data), formats=[image_format]
                        ) as image:
                            ImageOps.exif_transpose(image, in_place=True)
                            _, tiles = receipt_tiles(image)
                            for page, box in enumerate(tiles, 1):
                                if (
                                    source.get("pages") is not None
                                    and page not in source["pages"]
                                ):
                                    continue
                                if self.check() or not attach(
                                    page, resize_receipt, image, box
                                ):
                                    omit(page, count, count)
                                    break
                    else:
                        suffix = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp"}[
                            image_format
                        ]
                        if not attach(1, lambda: (data, suffix)):
                            omit(1, 1, 1)
            except (
                ValueError,
                OSError,
                SyntaxError,
                pdfium.PdfiumError,
                Image.DecompressionBombError,
            ):
                # A render failure leaves the source unavailable, even if some tiles were written.
                self.omitted.pop(identity, None)
                for _ in self.visuals.pop(identity, ()):
                    target = images.pop()
                    total -= target.stat().st_size
                    target.unlink()
                continue
        return tuple(images)


def recorded_revision(root, pinned, line):
    if archive.activated(root):
        legacy = archive.revision_info(root, line["id"])
        if legacy or not re.fullmatch(SQLITE_REVISION, pinned):
            return legacy
        return archive.native_revision(root, pinned, line)
    for candidate, pattern in (
        (line.get("commit"), COMMIT),
        (line.get("change_id"), "[k-z]{32}"),
    ):
        if candidate and re.fullmatch(pattern, candidate):
            result = read_jj(
                root,
                "log",
                "-r",
                f"{candidate} & ::{pinned}",
                "--no-graph",
                "-T",
                IDENTITY,
                limit=HISTORY_BYTES,
            )
            if result:
                return json.loads(result)
    return None


def statement_matches(line, summary):
    source = line.get("statement") or {}
    return line["kind"] == "statement" and (
        source.get("periodEnd"),
        source.get("account"),
    ) == (summary["end"], summary["account"])


def render(pdf, index):
    with closing(pdf[index - 1]) as page:
        width, height = page.get_size()
        scale = min(2, int(PIXELS**0.5) / max(width, height))
        with closing(page.render(scale=scale)) as bitmap:
            output = io.BytesIO()
            bitmap.to_pil().save(output, format="PNG")
    return output.getvalue(), "png"


class UnsupportedWorkbook(ValueError):
    pass


def evidence_text(data, path=""):
    suffix = Path(path).suffix.lower()
    if suffix in WORKBOOK_EXTENSIONS:
        from statement_reading import extract
        from zipfile import ZipFile

        # Only use the bytes returned by the pinned evidence grant. Retain
        # addresses so a reviewer can distinguish repeated values across sheets.
        try:
            if suffix == ".xlsx":
                with ZipFile(io.BytesIO(data)) as archive:
                    if sum(i.file_size for i in archive.infolist()) > SOURCE * 2:
                        raise UnsupportedWorkbook
            elif not data.startswith(bytes.fromhex("d0cf11e0a1b11ae1")):
                raise UnsupportedWorkbook
            cells = extract(Path(path), None, workbook_data=data)["units"]
        except Exception:
            # Reader errors can contain private cell contents and file names.
            raise UnsupportedWorkbook from None
        reject_invisible(cells, "evidence", allow="\n\r\t")
        return encode(cells)
    text = data.decode("utf-8")
    # Markdown can use tabs and either Unix or Windows line endings.
    reject_invisible(text.translate({9: None, 10: None, 13: None}), "evidence")
    return text


def receipt_tiles(image):
    short_side, long_side = sorted(image.size)
    if long_side <= 2 * short_side:
        return 1, (None,)
    target = short_side * 3 // 2
    step = max(1, target * 9 // 10)
    count = 1 + (long_side - target + step - 1) // step
    # Equal lengths keep the final tile readable while preserving about 10% overlap.
    length = (10 * long_side + 9 * count) // (9 * count + 1)
    starts = ((long_side - length) * i // (count - 1) for i in range(count))
    if image.height > image.width:
        boxes = ((0, start, short_side, start + length) for start in starts)
    else:
        boxes = ((start, 0, start + length, short_side) for start in starts)
    return count, boxes


def resize_receipt(image, box):
    from PIL import Image

    image = image.crop(box) if box else image
    scale = min(1, (PIXELS / (image.width * image.height)) ** 0.5)
    width = max(1, min(PIXELS, int(image.width * scale)))
    height = max(1, min(PIXELS // width, int(image.height * scale)))
    transparent = image.has_transparency_data
    resized = image.convert("RGBA" if transparent else "RGB").resize(
        (width, height), Image.Resampling.LANCZOS
    )
    output = io.BytesIO()
    if transparent:
        resized.save(output, format="PNG")
        return output.getvalue(), "png"
    resized.save(output, format="JPEG", quality=85)
    return output.getvalue(), "jpg"


def review_schema_limit(keyword, value):
    if keyword == "uniqueItems":
        return "must have unique items" if value else ""
    if keyword in ("minItems", "maxItems"):
        bound = "at least" if keyword == "minItems" else "at most"
        return f"must have {bound} {value} " + ("item" if value == 1 else "items")
    template = {
        "minLength": "must be at least {} characters",
        "maxLength": "must be at most {} characters",
        "minimum": "must be at least {}",
        "maximum": "must be at most {}",
        "exclusiveMinimum": "must be greater than {}",
        "exclusiveMaximum": "must be less than {}",
        "multipleOf": "must be a multiple of {}",
        "not": "must not contain record IDs or ledger file paths",
    }.get(keyword)
    return template.format(value) if template else ""


def review_wire_schema(schema):
    """Send provider-supported structure and describe limits checked by the server."""
    from store_models import WIRE_DROPPED

    def project(node):
        if "$ref" in node and len(node) > 1:
            # Summary line and citation lists apply tighter bounds to reviewRefs.
            definition = schema["$defs"][node["$ref"].removeprefix("#/$defs/")]
            node = {**definition, **{k: v for k, v in node.items() if k != "$ref"}}
        dropped = WIRE_DROPPED | {"not", "maxItems"}
        result = {key: value for key, value in node.items() if key not in dropped}
        # Structured output providers require an explicit scalar type. A
        # constant object must also declare its closed set of properties.
        if isinstance(result.get("const"), dict):
            fields = result.pop("const")
            result.update(
                type="object",
                additionalProperties=False,
                required=list(fields),
                properties={k: {"const": v} for k, v in fields.items()},
            )
        if isinstance(result.get("const"), str) or (
            result.get("enum") and all(isinstance(v, str) for v in result["enum"])
        ):
            result.setdefault("type", "string")
        limits = [
            review_schema_limit(key, value)
            for key, value in node.items()
            if key in dropped or (key == "minItems" and value > 1)
        ]
        if result.get("minItems", 0) > 1:
            result["minItems"] = 1
        if limits:
            result["description"] = " ".join(
                filter(
                    None,
                    [
                        node.get("description"),
                        *(f"Value {limit}." for limit in limits if limit),
                    ],
                )
            )
        for key in ("properties", "$defs"):
            if key in result:
                result[key] = {
                    name: project(value) for name, value in result[key].items()
                }
        for key in ("anyOf", "allOf", "oneOf"):
            if key in result:
                result[key] = [project(value) for value in result[key]]
        if "items" in result:
            result["items"] = project(result["items"])
        return result

    return project(schema)


def review_task(
    settings, work, grant, prompt, schema, deadline, *, prepared=None, **options
):
    from adapters import get_adapter, require_isolation
    from adapters.base import LookupTools, Task
    from bookkeeping_policy import review_policy
    from ledger_manifest import read_manifest

    reviewer = settings.for_role("review")
    require_isolation(get_adapter(reviewer), reviewer)
    lookups = LookupTools.for_settings(
        reviewer, grant=grant, work=work, prepared=prepared
    )
    snapshot = Path(grant.snapshot)
    policy = review_policy(
        replace(reviewer, ledger=snapshot),
        fuel="fuel" in read_manifest(snapshot).get("extensions", {}),
    )
    from agent import history_guidance

    history = history_guidance({tool["name"] for tool in lookups.definitions})
    return Task(
        "\n\n".join((prompt, *policy, history)),
        lookups.images,
        lookups,
        review_wire_schema(schema),
        deadline,
        work=work,
        **options,
    )
