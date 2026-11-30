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

Output is counts only: no paths, contents, descriptions, accounts, amounts, dates or
commit subjects beyond a known operation name.
"""
import argparse
from collections import Counter, defaultdict
from copy import deepcopy
from hashlib import sha256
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

EVIDENCE = ('Bills/', 'data/trash-files/')
STORE = {'ledger.json', 'data/accounts.json', 'data/forecast.json', 'data/card-statements.json',
         'data/recurring-settings.json', 'data/trash.json'}
FUEL, PRICES, PRICE_OPTIONS = 'data/fuel-log.json', 'data/prices/mutual-funds.prices', 'data/prices/fund-sources.json'
GENERATED = {'expense_ledger.ledger', 'ledger-format3.json'}
# The app's operation names. A hand commit's subject is free text, so any other first word prints as "other".
OPERATIONS = {
    'Add', 'Apply', 'Change', 'Declare', 'Delete', 'Discard', 'Edit', 'Finish', 'Import', 'Keep', 'Link', 'Make',
    'Mark', 'Opening', 'Reconcile', 'Record', 'Refuse', 'Remove', 'Rename', 'Restore', 'Review', 'Rules', 'Set',
    'Settings', 'Update', 'Upgrade',
}
# Writer refusals whose text before any colon names no ledger data.
REFUSALS = (
    'Unsupported document', 'Unsupported file', 'This reconciliation file already exists',
    'Manifest UUID cannot change', 'Evidence destination already exists', 'Cannot retire changed or cited evidence',
    'New evidence has no citation', 'Missing evidence', 'Repeated or invalid evidence operation path',
    'Evidence hash or size changed', 'Evidence must be a regular file', 'Invalid encoded audit line',
    'Audit log has an incomplete final line', 'Missing audit date', 'Unsafe relative path',
    'The normalized candidate does not match the checked documents', 'Expected a JSON extension definition',
    'The ledger changed before the write could be applied.',
)


class ReplayError(ValueError):
    """The message is a fixed stage or rule name, safe to print."""


def role(path):
    """What format 3 holds at a ledger-relative path, or None."""
    name = PurePosixPath(path)
    if path.startswith(EVIDENCE):
        return 'evidence'
    if len(name.parts) == 3 and path.startswith('data/additions/') and path.endswith('.jsonl'):
        return 'audit'
    if path in STORE or (len(name.parts) == 3 and path.startswith('data/expenses/') and path.endswith('.json')):
        return 'document'
    if len(name.parts) == 3 and path.startswith('data/statements/') and path.endswith('.json'):
        return 'document'
    if path in (FUEL, PRICES, PRICE_OPTIONS) or (len(name.parts) == 2 and path.startswith('extensions/')
                                                 and path.endswith('.json')):
        return 'text'
    return None


def category(path):
    if path.startswith(EVIDENCE):
        return 'evidence'
    if path.startswith('data/additions/'):
        return 'audit'
    if path.startswith('data/prices/'):
        return 'prices'
    return 'store document'


def kind(path):
    if path.startswith('Bills/'):
        return 'bills'
    if path.startswith('data/trash-files/'):
        return 'trash-files'
    special = {PRICES: 'price-book', PRICE_OPTIONS: 'price-sources', FUEL: 'fuel-log'}
    if path in special:
        return special[path]
    if path.startswith('data/additions/'):
        return 'audit-log'
    if path.startswith('extensions/'):
        return 'extension'
    if path.startswith('data/statements/'):
        return 'reconciliation'
    return kind_of(Path(path)) or 'other'


def skipped_as(paths):
    def one(path):
        name = PurePosixPath(path)
        if name.parts[0] in ('readers', 'checks', 'docs'):
            return name.parts[0]
        if name.name in ('.gitignore', '.jjignore', '.gitattributes'):
            return 'ignore-files'
        if name.suffix == '.md':
            return 'docs'
        if path in GENERATED:
            return 'generated'
        return 'other'
    found = {one(path) for path in paths}
    return found.pop() if len(found) == 1 else ('empty' if not found else 'mixed')


def operation(message):
    words = message.split(maxsplit=1)
    word = words[0].removesuffix(':') if words else ''
    return word if word in OPERATIONS else 'other'


def refusal(error):
    text = str(error)
    return next((name for name in REFUSALS if text.startswith(name)), 'checks or other')


class History:
    """Read-only access to the source repository."""

    def __init__(self, root):
        self.root = root
        self.environment = {**os.environ, 'GIT_NO_LAZY_FETCH': '1', 'GIT_OPTIONAL_LOCKS': '0'}
        self.reader = subprocess.Popen(self.command('cat-file', '--batch'), stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=self.environment)

    def command(self, *args):
        return ['git', '--no-optional-locks', '-C', str(self.root), *args]

    def git(self, *args):
        return subprocess.check_output(self.command(*args), stderr=subprocess.PIPE, env=self.environment)

    def close(self):
        self.reader.stdin.close()
        self.reader.stdout.close()
        self.reader.wait(timeout=30)

    def blob(self, name):
        self.reader.stdin.write(name.encode() + b'\n')
        self.reader.stdin.flush()
        header = self.reader.stdout.readline()
        if header.endswith(b' missing\n') or header.endswith(b' ambiguous\n'):
            return None
        _, kind, size = header.split()
        if kind != b'blob':
            raise ReplayError('Expected a file')
        data = self.reader.stdout.read(int(size))
        self.reader.stdout.read(1)
        return data

    def commits(self, head):
        fields = self.git('log', '--first-parent', '--reverse', '--format=%H%x00%cI%x00%B', '-z', head)
        fields = fields.decode('utf-8').removesuffix('\0').split('\0')
        return list(zip(fields[::3], fields[1::3], fields[2::3], strict=True))

    def manifest_format(self, commit):
        data = self.blob(f'{commit}:ledger.json')
        if data is None:
            return None
        try:
            return json.loads(data).get('format')
        except (ValueError, AttributeError):
            return None

    def tree(self, commit):
        result = {}
        for node in self.git('ls-tree', '-r', '-z', '--full-tree', commit).decode('utf-8').split('\0'):
            if not node:
                continue
            meta, path = node.split('\t', 1)
            mode, _, oid = meta.split()
            if role(path) is None:
                continue
            if mode not in ('100644', '100755'):
                raise ReplayError('Unsupported file type in the ledger')
            result[path] = oid
        return result

    def changes(self, parent, commit):
        """(path, old blob or None, new blob or None) for every changed path."""
        items = self.git('diff-tree', '-r', '-z', '--no-renames', '--no-commit-id', parent, commit)
        items = items.decode('utf-8').split('\0')
        result = []
        for meta, path in zip(items[0::2], items[1::2]):
            old_mode, new_mode, old, new, _ = meta.lstrip(':').split()
            if role(path) is not None and {old_mode, new_mode} - {'000000', '100644', '100755'}:
                raise ReplayError('Unsupported file type in the ledger')
            result.append((path, None if set(old) == {'0'} else old, None if set(new) == {'0'} else new))
        return result


def checked_workspace(workspace, source):
    workspace = Path(workspace).absolute()
    tmp = Path('/tmp').resolve()
    if not workspace.parent.resolve().is_relative_to(tmp):
        raise ReplayError('The workspace must be under /tmp')
    if workspace.exists() or workspace.is_symlink():
        raise ReplayError('The workspace must be new')
    workspace = workspace.parent.resolve() / workspace.name
    if workspace.is_relative_to(source) or source.is_relative_to(workspace):
        raise ReplayError('The workspace must be outside the source')
    workspace.mkdir(mode=0o700, parents=True)
    return workspace


class Host(Compatibility):
    """The server's callbacks, with replayed audit rows validated through the older read view."""

    @staticmethod
    def audit_line(row):
        validate_event(audit_validator(), _older_audit_view(deepcopy(row)))
        return line_bytes(row)


class Replay:
    def __init__(self, source, workspace, *, keep_going=False):
        self.source = Path(source).resolve()
        self.workspace = checked_workspace(workspace, self.source)
        self.root = self.workspace / 'ledger'
        self.database = self.workspace / 'ledger.sqlite3'
        self.exports = self.workspace / 'exports'
        self.keep_going = keep_going
        self.history = History(self.source)
        self.tree = {}
        self.audit = {}
        self.verified = {}
        self.diverged = set()
        self.mismatches = []
        self.replayed, self.skipped = Counter(), Counter()
        self.timings = []

    # Import

    def start(self, start):
        from agentexpense_core import SqliteCandidate

        self.tree = self.history.tree(start)
        self.root.mkdir(mode=0o700)
        for path, oid in self.tree.items():
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(self.history.blob(oid))
        documents = {p.relative_to(self.root).as_posix(): v for p, v in load_parsed(self.root)[0].items()}
        create_candidate(self.database, self.root, self.root, inventory(self.root), documents,
                         read_json(self.root / 'ledger.json'), None, records(self.root))
        self.candidate = SqliteCandidate(self.database, self.root, APPLICATION_ROOT, Host())
        self.candidate.validate()

    # One commit

    def plan(self, index, commit, time, message, changes):
        documents, text_files, rows, findings = {}, {}, [], []
        added, removed = {}, {}
        for path, old, new in sorted(changes):
            match role(path):
                case 'evidence':
                    if old and new:
                        findings.append(('evidence', kind(path)))
                        continue
                    (added if new else removed)[path] = new or old
                case 'audit':
                    before = self.history.blob(old) if old else b''
                    after = self.history.blob(new) if new else None
                    if after is None or not after.startswith(before) or (before and not before.endswith(b'\n')):
                        findings.append(('audit', 'audit-log'))
                        continue
                    try:
                        rows.extend(json.loads(line) for line in after[len(before):].splitlines())
                    except ValueError:
                        findings.append(('audit', 'audit-log'))
                case 'text' if new:
                    text_files[path] = self.history.blob(new).decode('utf-8')
                case 'document' if new:
                    documents[path] = json.loads(self.history.blob(new))
                # A removed document has no plan form; the comparison reports it.
        evidence = []
        sources = defaultdict(list)
        for path in sorted(removed):
            sources[removed[path]].append(path)
        staging = f'drafts/replay/{index:06}'
        for position, path in enumerate(sorted(added)):
            if sources[added[path]]:
                source = sources[added[path]].pop(0)
                evidence.append(dict(action='move', source=source, target=path))
                continue
            upload = f'{staging}/{position:04}'
            target = self.root / upload
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(self.history.blob(added[path]))
            evidence.append(dict(action='copy', upload=upload, target=path))
        evidence.extend(dict(action='remove', path=path) for paths in sources.values() for path in paths)
        if findings or not (documents or text_files or rows or evidence):
            return None, findings
        primary = next((row for row in rows if row.get('kind') == 'statement'), rows[0] if rows else None)
        actor = primary.get('actor') if primary else None
        versions, _ = self.candidate.snapshot()
        return dict(
            versions={'ledger': versions['ledger']}, documents=documents, text_files=text_files, audit=rows,
            message=message, evidence=evidence,
            receipt=dict(operation_id=sha256(f'format3-replay:{commit}'.encode()).hexdigest()[:32],
                         request_hash=sha256(commit.encode()).hexdigest(), result={}),
            actor=actor if actor in ('user', 'agent') else 'user',
            time=primary['time'] if primary else time,
        ), findings

    def apply(self, plan):
        from agentexpense_core import format3_identity
        start = perf_counter()
        self.candidate.replay_plan(json.dumps(plan, ensure_ascii=False, allow_nan=False))
        self.timings.append(perf_counter() - start)
        _, incarnation, number = format3_identity(self.database)
        for row in plan['audit']:
            expected = dict(row)
            expected.pop('change_id', None)
            expected.pop('commit', None)
            expected.update(incarnation=incarnation, change_number=number)
            self.audit[row['id']] = line_bytes(expected)

    # Comparison

    def expected_audit(self, data):
        lines = data.splitlines(keepends=True)
        for position, line in enumerate(lines):
            try:
                identity = json.loads(line).get('id')
            except (ValueError, AttributeError):
                continue
            lines[position] = self.audit.get(identity, line)
        return b''.join(lines)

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
            if old.is_dir() and old != generation and not old.name.startswith('.'):
                shutil.rmtree(old)
        return generation

    def compare(self, index):
        generation = self.publish(index)
        projected = {}
        for path in generation.rglob('*'):
            name = path.relative_to(generation).as_posix()
            if path.is_file() and name not in GENERATED and not name.startswith('.format3/'):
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
                if name.startswith('data/additions/'):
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
            self.mismatches.extend((index, category(path), kind(path)) for path in wrong
                                   if path not in self.diverged)
        self.diverged = set(wrong)
        return bool(found or wrong)

    def checked(self, index, found):
        try:
            wrong = self.compare(index)
        except Exception:
            found, wrong = [*found, ('export', 'publish')], sorted(self.tree)
        return self.report(index, found, wrong)

    # Walk

    def run(self, start=None, limit=None):
        head = self.history.git('rev-parse', '--verify', 'HEAD^{commit}').decode().strip()
        commits = self.history.commits(head)
        positions = {commit: position for position, (commit, _, _) in enumerate(commits)}
        if start is None:
            first = next((p for p, (c, _, _) in enumerate(commits) if self.history.manifest_format(c) == 2), None)
        else:
            resolved = self.history.git('rev-parse', '--verify', f'{start}^{{commit}}').decode().strip()
            first = positions.get(resolved)
            if first is not None and self.history.manifest_format(resolved) != 2:
                first = None
        if first is None:
            raise ReplayError('No format 2 starting commit on the first-parent history')
        try:
            self.start(commits[first][0])
        except Exception as error:
            raise ReplayError('The format 3 import of the starting commit failed') from error
        stop = self.checked(0, [])
        later = commits[first + 1:]
        if limit is not None:
            later = later[:limit]
        parent = commits[first][0]
        for index, (commit, time, message) in enumerate(later, 1):
            if stop and not self.keep_going:
                break
            changes = self.history.changes(parent, commit)
            parent = commit
            held = [change for change in changes if role(change[0]) is not None]
            if any(path == 'ledger.json' for path, _, _ in held) and self.history.manifest_format(commit) != 2:
                self.skipped['format-migration'] += 1
                break
            if not held:
                self.skipped[skipped_as([path for path, _, _ in changes])] += 1
                continue
            for path, _, new in held:
                if new:
                    self.tree[path] = new
                else:
                    self.tree.pop(path, None)
            self.replayed[operation(message)] += 1
            try:
                plan, found = self.plan(index, commit, time, message, held)
                if plan is not None:
                    try:
                        self.apply(plan)
                    except Exception as error:
                        found.append(('apply', refusal(error)))
            finally:
                shutil.rmtree(self.root / 'drafts/replay', ignore_errors=True)
            stop = self.checked(index, found)
        if self.history.git('rev-parse', '--verify', 'HEAD^{commit}').decode().strip() != head:
            raise ReplayError('The source changed during the replay')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n', 1)[0])
    parser.add_argument('--source', required=True, type=Path, help='a disposable format 2 copy with its Git history')
    parser.add_argument('--workspace', required=True, type=Path, help='a new directory under /tmp')
    parser.add_argument('--from', dest='start', help='the format 2 commit to import (default: the first)')
    parser.add_argument('--limit', type=int, help='replay at most this many commits after the start')
    parser.add_argument('--keep-going', action='store_true', help='continue after a mismatch')
    args = parser.parse_args(argv)
    try:
        replay = Replay(args.source, args.workspace, keep_going=args.keep_going)
    except ReplayError as error:
        print(f'FAIL · {error}')
        return 2
    try:
        replay.run(args.start, args.limit)
    except ImportError:
        print('FAIL · SQLite wheel unavailable. Run make core.')
        return 2
    except ReplayError as error:
        print(f'FAIL · {error}')
        return 2
    except Exception as error:
        print(f'FAIL · {type(error).__name__} after {sum(replay.replayed.values())} replayed commits')
        return 2
    finally:
        replay.history.close()
    total = sum(replay.replayed.values())
    print(f'{"FAIL" if replay.mismatches else "PASS"} · {total} commits replayed · '
          f'{sum(replay.skipped.values())} skipped · {len(replay.mismatches)} mismatches')
    print('replayed: ' + (' · '.join(f'{name} {count}' for name, count in sorted(replay.replayed.items())) or 'none'))
    print('skipped: ' + (' · '.join(f'{name} {count}' for name, count in sorted(replay.skipped.items())) or 'none'))
    if replay.timings:
        print(f'apply: median {median(replay.timings) * 1000:.1f} ms · max {max(replay.timings) * 1000:.1f} ms')
    for index, category_, kind_ in replay.mismatches:
        print(f'mismatch · commit {index} · {category_} · {kind_}')
    return 1 if replay.mismatches else 0


if __name__ == '__main__':
    sys.exit(main())
