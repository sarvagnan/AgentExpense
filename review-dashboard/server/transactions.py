"""Checked, locked ledger additions with a durable rollback journal."""
from __future__ import annotations

from copy import deepcopy
import base64
from datetime import date
from decimal import Decimal
from hashlib import file_digest, sha256
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata

from draft_time import saved_local
from settings import APPLICATION
import save_timing

sys.path.insert(0, str(APPLICATION / 'scripts/ledger'))
from confirmed_balances import BalanceRefusal
from store import commodities as declared_symbols, copy_settings, dump, empty_entry, load, posting, store_paths, points_codes
from ledger_manifest import read_manifest
from strict_check import account_problem
import account_metadata
from account_metadata import infer_kind, is_balance_sheet
from ledger_lock import ledger_lock, LOCK_FD_ENV
from node_toolchain import node_environment
from dashboard_data import check_source
sys.path.insert(0, str(APPLICATION / 'scripts/receipts'))
from compress_images import compress


class AccountError(ValueError):
    """An account decision requires a person rather than a repair retry."""


class LedgerBusy(ValueError):
    """A checked operation may retry after unrelated ledger work finishes."""


class ProposalError(ValueError):
    """An agent can correct this error; infrastructure errors must not be retried."""
    def __init__(self, message):
        text = str(message)
        if 'cost must be in a different commodity' in text:
            text = 'A cost uses a different currency from its posting. For the same currency, remove the cost.'
        elif 'total cost needs a non-zero amount' in text:
            text = 'A posting with a total cost needs an amount other than zero.'
        elif 'Value error, ' in text:
            text = text.split('Value error, ', 1)[1].split(' [type=', 1)[0]
        elif any(raw in text for raw in ('validation error', 'input_value=', 'https://errors.pydantic', 'String should match pattern')):
            text = 'Please check the entry’s accounts, dates and amounts, then check the entry again.'
        super().__init__(text)


def jj(root, *args):
    # PDF evidence may exceed jj's default 1 MiB limit. Snapshot it, and
    # detect unrelated large files when checking for a clean working copy.
    with save_timing.step('jj'):
        return subprocess.check_output(['jj', '--config', 'snapshot.max-new-file-size=0', '-R', str(root), *args], cwd=root, text=True, stderr=subprocess.PIPE).strip()


def clean(root):
    return check_baseline(root, not jj(root, 'diff', '--summary'))


def check_baseline(root, result):
    if result:
        with save_timing.step('baseline'):
            from save_service import get
            if service := get(root):
                service.before()
    return result


def working_copy(root):
    template = ('json({"working" => current_working_copy, "bookmarks" => local_bookmarks.map(|b| b.name()), '
                '"commit" => commit_id, "change_id" => change_id, "parents" => parents.map(|p| p.commit_id()), '
                '"empty" => empty}) ++ "\\n"')
    rows = [json.loads(line) for line in jj(root, 'log', '-r', '(@ | @- | present(main))',
                                          '--no-graph', '-T', template).splitlines()]
    working, = (row for row in rows if row['working'])
    bookmarks = [row['commit'] for row in rows if 'main' in row['bookmarks']]
    return {**working, 'main': bookmarks[0] if len(bookmarks) == 1 else None}


def command_failure(exc):
    """One line for a failed command: what ran, its status and its last error line."""
    output = exc.stderr if isinstance(exc.stderr, str) and exc.stderr.strip() else exc.output if isinstance(exc.output, str) else ''
    last = output.strip().splitlines()[-1] if output and output.strip() else 'no output'
    command = exc.cmd if isinstance(exc.cmd, (list, tuple)) else [str(exc.cmd)]
    name = ' '.join(str(part) for part in command if str(part) not in ('--config', 'snapshot.max-new-file-size=0'))
    return f'{name} exited {exc.returncode}: {last}'


def reject_invisible(value, field='answer', *, allow='', text_fields=(), strict_lines=False):
    from audit import reject_invisible as check_text
    check_text(value, field, error=ProposalError, allow=allow, text_fields=text_fields, strict_lines=strict_lines)


def to_store(answer, root, file_count, *, documents=None):
    """The format 2 entry an answer or form describes, with the declarations it needs and its new accounts."""
    from answers import check_text, entry_extensions
    answer = deepcopy(answer)
    check_text(answer, error=ProposalError)
    if len(answer['attachment-names']) != file_count:
        raise ProposalError('attachment-names must have one name per attachment')
    a = answer['entry']
    entry = empty_entry(root, date=a['date'], status=a['status'], description=a['description'], references=a['references'],
                        classification=a['classification'], **{'original-amount': a['original-amount']},
                        extensions=entry_extensions(root, a.get('extensions')),
                        notes=[line for note in a['notes'] for line in note.split('\n')],
                        postings=[posting(p['account'], p['amount'], p['commodity'],
                                          cost={**p['cost'], 'per': 'total'} if p['cost'] else None) for p in a['postings']])
    declared = (load(root) if documents is None else documents)[root / 'data/accounts.json']
    existing = set(declared['accounts'])
    new = sorted(set(answer['new-accounts']) - existing)
    for account in new:
        problem = account_problem(account)
        if not all(part.strip() == part and part for part in account.split(':')) or problem:
            raise AccountError(f'Invalid new account: {account}' + (f' ({problem})' if problem else ''))
    accounts = dict(declared['accounts'])
    for account in new:
        metadata = account_metadata.empty(account)
        if is_balance_sheet(account):
            explicit = answer.get('account-metadata', {}).get(account)
            kind = explicit.get('kind') if explicit else infer_kind(account)
            if kind is None:
                raise AccountError(f'Cannot infer kind for new account: {account}; choose a conventional account or declare its metadata in Accounts')
            currencies = {p['commodity'] for p in entry['postings'] if p['account']==account}
            metadata = {**metadata, 'kind': kind, 'currency': explicit['currency'] if explicit else next(iter(currencies)) if len(currencies)==1 else read_manifest(root)['defaultCurrency']}
        accounts[account] = metadata
    points = points_codes(accounts)
    payments = [p for p in entry['postings'] if accounts.get(p['account'], {}).get('currency') and Decimal(p['amount']) < 0
                and (p['commodity'] not in points or p['cost'])]
    funding = next((p for p in payments if accounts[p['account']].get('kind') not in ('investment', 'person', 'points')), payments[0] if payments else None)
    if funding:
        redeemed = funding['commodity'] in points
        currency = funding['cost']['commodity'] if redeemed else accounts[funding['account']]['currency']
        value = funding['cost']['amount'] if redeemed else funding['amount']
        if (entry['original-amount'] or {}).get('commodity') == currency:
            if Decimal(entry['original-amount']['amount']) == abs(Decimal(value)):
                entry['original-amount'] = None
            else:
                raise ProposalError(f'original-amount must differ from the paying account currency {currency}')
        for p in entry['postings']:
            if p['account'].startswith('Expenses:') and p['commodity'] not in points and p['commodity'] != currency:
                if not p['cost'] or p['cost']['commodity'] != currency or Decimal(p['cost']['amount']) <= 0:
                    raise ProposalError(f'Expense in {p["commodity"]} on {funding["account"]} ({currency}) needs the amount charged or a rate as a cost in {currency}; ask the user when neither is known')
    unknown = sorted({p['account'] for p in entry['postings']} - set(accounts))
    if unknown:
        raise AccountError('Declare the proposed accounts: ' + ', '.join(unknown))
    supported = json.loads((APPLICATION / 'schema/currencies.json').read_text())
    for p in entry['postings']:
        unit_holding=accounts[p['account']].get('kind')=='investment' and p['commodity'] not in supported
        expected = accounts[p['account']].get('currency')
        if expected and expected != p['commodity'] and not unit_holding:
            raise AccountError('The posting must use its account currency '+expected+': ' + p['account'])
    commodities = list(declared['commodities'])
    registered = declared_symbols(declared)
    for posting_ in entry['postings']:
        for code in (posting_['commodity'], (posting_['cost'] or {}).get('commodity')):
            if (code in supported or code in points) and code not in registered:
                commodities.append(code)
                registered.add(code)
    return entry, {**declared, 'accounts': accounts, 'commodities': commodities}, new


def check(entry, declarations, root, *, documents=None):
    # Pure in-memory preview; evidence has not been filed. The final locked gate
    # checks its actual paths, audit and membership before a commit can exist.
    from store import new_id
    from replacements import check_documents
    documents = load(root) if documents is None else dict(documents)
    documents[root / 'data/accounts.json'] = declarations
    used = {row['id'] for values in documents.values() if isinstance(values, list) for row in values}
    candidate = {**entry, 'id': new_id(used), 'evidence': []}
    path = root / 'data/expenses' / f"{entry['date'][:4]}.json"
    rows = documents[path] = list(documents.get(path, []))
    index = next((i for i, row in enumerate(rows) if row['date'] > entry['date']), len(rows))
    rows.insert(index, candidate)
    try:
        check_documents(documents, root, candidate=candidate)
    except BalanceRefusal:
        raise
    except (ValueError, TypeError, KeyError) as exc:
        raise ProposalError(str(exc)) from exc
    return candidate, documents


def safe_name(name):
    name = re.sub(r'[^\w-]+', '-', unicodedata.normalize('NFKC', name), flags=re.UNICODE)
    return name.strip('-_')[:140] or 'Evidence'


def evidence_paths(answer, draft, root):
    folder = root / 'Bills' / answer['entry']['date']
    if (root/'Bills').is_symlink() or folder.is_symlink() or not folder.resolve().is_relative_to((root / 'Bills').resolve()):
        raise ValueError('Evidence directory escapes Bills')
    paths, used = [], set()
    for base, file in zip(answer['attachment-names'], draft['files']):
        name, suffix = safe_name(base), file['extension']
        target = folder / (name + suffix)
        number = 2
        while target.exists() or target.is_symlink() or target in used:
            target = folder / f'{name}-{number}{suffix}'
            number += 1
        used.add(target)
        paths.append(target)
    return paths


def file_evidence(source, target):
    with save_timing.step('evidence'):
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        if target.suffix.lower() in ('.jpg', '.jpeg', '.png'):
            size = target.stat().st_size
            size_class = 'small' if size < 256 * 1024 else 'medium' if size < 4 * 1024**2 else 'large'
            with save_timing.step('compression_' + size_class):
                compress(target)
        else:
            compress(target)


def payment_value(posting, *, points=False):
    """Return a payment leg's signed amount and money code for display."""
    amount = Decimal(posting['amount'])
    if not points:
        return posting['commodity'], amount
    cost = posting['cost']
    value = Decimal(cost['amount']) * (abs(amount) if cost['per'] == 'unit' else 1)
    return cost['commodity'], -value if amount < 0 else value


def payment(entry, accounts=None):
    # Allocation/category credits are never payment legs. Refunds and repayments
    # with no outflow name the incoming balance-sheet account once.
    kind = lambda p: accounts.get(p['account'], {}).get('kind') if accounts is not None else infer_kind(p['account'])
    balance = [p for p in entry['postings'] if is_balance_sheet(p['account']) and (
        kind(p) in ('bank', 'card', 'cash', 'wallet', 'loan') or kind(p) == 'points' and p['cost'])]
    postings = [p for p in balance if Decimal(p['amount']) < 0]
    if not postings: postings = [p for p in balance if Decimal(p['amount']) > 0]
    totals = {}
    for p in postings:
        code, amount = payment_value(p, points=kind(p) == 'points')
        totals[code] = totals.get(code, Decimal(0)) + abs(amount)
    accounts_used = postings or [p for p in entry['postings'] if kind(p) == 'points']
    return {'total': ', '.join(f"{value} {code}" for code,value in totals.items()),
            'payment_account': ', '.join(dict.fromkeys(p['account'] for p in accounts_used))}


def message_for(settings, draft, entry, new, answer, *, accounts=None):
    quote = lambda text: json.dumps(text, ensure_ascii=False)
    paid = payment(entry,load(settings.ledger)[settings.ledger/'data/accounts.json']['accounts'] if accounts is None else accounts)
    lines = [f"Add {entry['description']} via dashboard", '', f"Typed: {quote(draft['text'])}",
             f'Saved: {saved_local(draft)}',
             f"Total: {paid['total'] or ('none' if paid['payment_account'] else '')}, {paid['payment_account']}",
             'Evidence: ' + ', '.join(entry['evidence'])]
    lines += [f"Asked: {quote(q['question'])} Answered: {quote(q['answer'])}" for q in draft['questions'] if q.get('answer') is not None]
    # Escape line breaks so review metadata always remains one physical line.
    one_line = lambda text: text.replace('\n', '\\n').replace('\r', '\\r')
    lines += ['Agent doubts: ' + (one_line('; '.join(answer['doubts'])) or 'none'),
              'New accounts: ' + (', '.join(new) or 'none'), f"Draft: {draft['id']}",
              ('Added-by: user (usual payment, rule ' + draft['usual_payment']['rule_id'] + ')' if draft.get('usual_payment') else 'Added-by: user (finished by hand: ' + one_line(draft['finished_by']['reason']) + ')' if draft.get('finished_by') else f'Added-by: dashboard agent ({settings.model}, {settings.effort})')]
    return '\n'.join(lines)


class Transaction:
    def __init__(self, settings, drafts, draft, *, journal=None):
        self.settings, self.drafts, self.draft = settings, drafts, draft
        self.root = settings.ledger
        self.journal = journal or drafts.folder(draft['id']) / 'transaction.json'
        self.marker = 'Draft: ' + draft['id']
        self.data_candidate = None
        self.baseline = None

    def clean(self, *, on_main=False):
        self.baseline = working_copy(self.root)
        return check_baseline(self.root, self.baseline['empty'] and
                              (not on_main or self.baseline['parents'] == [self.baseline['main']]))

    def save_journal(self, journal):
        if not journal.get('change_id'):
            raise ValueError('Transaction journal requires the working change ID')
        tmp = self.journal.with_suffix('.tmp')
        with tmp.open('w') as handle:
            json.dump(journal, handle)
            handle.flush()
            os.fsync(handle.fileno())
        tmp.replace(self.journal)

    def snapshot(self, targets, *, persist=True):
        with save_timing.step('snapshot'):
            return self._snapshot(targets, persist=persist)

    def _snapshot(self, targets, *, persist):
        files = {}
        self.before_digests, self.written, self.audit_bytes = {}, {}, {}
        directories = set()
        for path in targets:
            if path.is_symlink():
                raise ValueError(f'Refusing to replace symlink: {path}')
            info = path.stat() if path.exists() else None
            name = str(path.relative_to(self.root))
            data = path.read_bytes() if info is not None else None
            self.before_digests[name] = sha256(data).hexdigest() if data is not None else None
            files[name] = None if info is None else {
                'bytes': base64.b64encode(data).decode(), 'mode': info.st_mode & 0o7777,
                'atime': info.st_atime_ns, 'mtime': info.st_mtime_ns}
            parent = path.parent
            while not parent.exists():
                directories.add(str(parent.relative_to(self.root)))
                parent = parent.parent
        identity = self.baseline or working_copy(self.root)
        journal = {'files': files, 'directories': sorted(directories),
                   'operation': jj(self.root, 'op', 'log', '--limit', '1', '--no-graph', '-T', 'id'),
                   'parent': identity['parents'][0], 'change_id': identity['change_id'], 'result': None}
        from save_service import get
        if service := get(self.root):
            service.rollback_operation = journal['operation']
            service.checkpoint = service.index
        self.journal_state = journal
        if persist:
            self.save_journal(journal)
        from audit import reset_appends
        reset_appends(self.root, journal['operation'])
        return journal

    def path_digest(self, name):
        path = self.root / name
        if any(p.is_symlink() for p in (path, *path.parents) if p.is_relative_to(self.root)):
            raise ValueError('Unsafe transaction path')
        try:
            with path.open('rb') as content:
                return file_digest(content, 'sha256').hexdigest()
        except FileNotFoundError:
            return None

    def write_documents(self, changes):
        for path, value in changes.items():
            data = dump(path, value)
            if data is not None:
                self.written[str(path.relative_to(self.root))] = sha256(data).hexdigest()

    def file_copy(self, source, target):
        with tempfile.TemporaryDirectory(dir=self.journal.parent) as work:
            staged = Path(work)/target.name
            file_evidence(source, staged)
            digest = self.path_digest(staged.relative_to(self.root))
            target.parent.mkdir(parents=True, exist_ok=True)
            staged.replace(target)
            self.written[str(target.relative_to(self.root))] = digest

    def append_audit(self, record, *, lines=None):
        from audit import append
        if receipt := append(self.root, record, lines=lines):
            name = str(receipt.path.relative_to(self.root))
            if name in self.before_digests:
                original = self.journal_state['files'][name]
                prefix = self.audit_bytes.get(name, base64.b64decode(original['bytes']) if original else b'')
                self.audit_bytes[name] = prefix + receipt.data
                self.written[name] = sha256(self.audit_bytes[name]).hexdigest()

    def seal_journal(self, journal, *, tracked=False):
        """Record the completed writes before the verifier can publish them."""
        journal['written'] = ({**self.before_digests, **self.written} if tracked else
                              {name: self.path_digest(name) for name in journal['files']})
        self.save_journal(journal)

    def record_rendered(self, text):
        journal = self.journal_state
        written = journal['written']
        digest = sha256(text.encode('utf-8')).hexdigest()
        if written['expense_ledger.ledger'] != digest:
            written['expense_ledger.ledger'] = digest
            self.save_journal(journal)

    def rollback(self, journal):
        from commit import rollback_commit
        if not rollback_commit(self.root, journal['operation']):
            from audit_changes import read_jj
            previous = read_jj(self.root, '--at-op=' + journal['operation'], 'log', '-r', 'main', '--no-graph', '-T', 'commit_id').strip()
            jj(self.root, 'bookmark', 'set', 'main', '-r', previous, '--allow-backwards')
            rollback_commit(self.root, journal['operation'])
        for rel, original in journal['files'].items():
            path = self.root / rel
            if original is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(base64.b64decode(original['bytes']))
                os.chmod(path, original['mode'])
                os.utime(path, ns=(original['atime'], original['mtime']))
        for rel in sorted(journal['directories'], key=len, reverse=True):
            path = self.root / rel
            if path.is_dir() and not any(path.iterdir()):
                path.rmdir()
        jj(self.root, 'status')
        from save_service import get
        from data_refresh import get as data_job
        if service := get(self.root): service.rolled_back()
        if data := data_job(self.root): data.rolled_back()
        self.journal.unlink()

    def journal_change_id(self, journal):
        if change_id := journal.get('change_id'):
            return change_id
        if operation := journal.get('operation'):
            from audit_changes import HistoryUnavailable, read_jj
            try:
                return read_jj(self.root, '--at-op='+operation, 'log', '-r', '@', '--no-graph', '-T', 'change_id').strip()
            except HistoryUnavailable:
                pass  # An expired operation may still have a durable commit receipt.
        return None

    def recover(self, *, add=False):
        if not self.journal.exists():
            return None
        journal = json.loads(self.journal.read_text())
        change_id = self.journal_change_id(journal)
        receipt = self.draft.get('committed_result') or journal['result'] or {}
        commit_id = receipt.get('commit_id')
        committed = []
        if journal['result'] and (change_id or commit_id):
            pin = f'change_id({json.dumps(change_id)})' if change_id else f'commit_id({json.dumps(commit_id)})'
            revision = f'description(substring:{json.dumps(self.marker)}) & ancestors(present(main)) & present({pin})'
            committed = jj(self.root, 'log', '-r', revision, '--no-graph', '-T', 'commit_id ++ "\n"').splitlines()
        if len(committed) == 1:
            result = {**journal['result'], 'commit_id': committed[0]}
            self.draft['committed_result'] = result
            self.drafts.put(self.draft)
            if add:
                self.finish_add()
            else:
                self.journal.unlink()
            return result
        if add and self.draft.get('committed_result'):
            raise RuntimeError('Saved Add is missing from main. Preserve transaction.json and reconcile manually.')
        if not journal.get('operation') or committed:
            raise RuntimeError('Cannot identify the interrupted save. Preserve transaction.json and reconcile manually.')
        self.recover_files(journal, 'Interrupted transaction has later human changes; preserve transaction.json and reconcile manually',
                           change_id=change_id)
        return None

    def recover_audit(self, main):
        journal = json.loads(self.journal.read_text())
        refusal = 'Interrupted weekly review has conflicting ledger edits. Preserve transaction.json and reconcile manually.'
        if main != journal['parent']:
            raise RuntimeError(refusal)
        self.recover_files(journal, refusal, audit_only=True)

    def recover_files(self, journal, refusal, *, audit_only=False, change_id=None):
        files = journal['files']
        changed = set(jj(self.root, 'diff', '--from', journal['parent'], '--to', '@', '--name-only').splitlines())
        if changed - files.keys():
            raise RuntimeError(refusal)
        if audit_only and not changed and 'audit_suffix' not in journal:
            self.journal.unlink()  # Legacy preliminary journal, persisted before any writes.
            return
        before = {name: base64.b64decode(original['bytes']) if original else None for name, original in files.items()}
        original = {name: sha256(data).hexdigest() if data is not None else None for name, data in before.items()}
        try:
            actual = {name: self.path_digest(name) for name in files}
        except (OSError, ValueError) as exc:
            raise RuntimeError(refusal) from exc
        if not changed and actual == original:
            self.rollback({**journal, 'files': {}})  # No file needs restoring.
            return
        written = journal.get('written')
        if written is None:
            if audit_only:
                written = self.audit_digests(journal, before, original)
            elif change_id:
                written = self.legacy_digests(change_id, changed, actual, original)
        if actual != written:
            raise RuntimeError(refusal)
        self.rollback(journal)

    def legacy_digests(self, change_id, changed, actual, original):
        """Older non-audit journals can prove the writes from a pinned commit."""
        from audit_changes import read_jj
        selector = f'description(substring:{json.dumps(self.marker)}) & present(change_id({json.dumps(change_id)}))'
        commits = read_jj(self.root, 'log', '-r', selector, '--no-graph', '-T', 'commit_id ++ "\n"').splitlines()
        if len(commits) != 1 or jj(self.root, 'diff', '--from', commits[0], '--to', '@', '--name-only'):
            return None
        written = {**original, **{name: actual[name] for name in changed}}
        if 'expense_ledger.ledger' in actual and actual['expense_ledger.ledger'] != original['expense_ledger.ledger']:
            from generate_ledger import render
            written['expense_ledger.ledger'] = sha256(render(load(self.root), self.root).encode('utf-8')).hexdigest()
        return written

    @staticmethod
    def audit_digests(journal, before, original):
        return {**original, **{name: sha256((before[name] or b'') + suffix.encode()).hexdigest()
                               for name, suffix in journal['audit_suffix'].items()},
                **{name: file['digest'] for name, file in journal.get('audit_files', {}).items()}}

    def publish_audit(self, additions, message, lock_fd, *, uploads=None, lines=None):
        from audit import append, audit_path, line_bytes, records
        uploads = uploads or {}
        suffix = {}
        for row in additions:
            path = str(audit_path(self.root, row).relative_to(self.root))
            suffix[path] = suffix.get(path, '') + line_bytes(row).decode('ascii')
        files = {f['path']: f for row in additions for f in row.get('message_evidence', [])}
        targets = [self.root / name for name in files]
        if files.keys() != uploads.keys() or any(t.exists() or any(
                p.is_symlink() for p in [t, *t.parents] if p.is_relative_to(self.root)) for t in targets):
            raise ValueError('Unsafe review evidence destination')
        if self.baseline is None and not self.clean():
            raise RuntimeError('Working copy changed before the audit append')
        generated = 'expense_ledger.ledger'
        journal = self.snapshot([self.root / path for path in suffix.keys() | files.keys() | {generated}], persist=False)
        before = {self.root / rel: base64.b64decode(original['bytes']) if original else None
                  for rel, original in journal['files'].items() if rel in suffix}
        # Snapshot the current tree again before adopting the append prefixes.
        if (jj(self.root, 'diff', '--from', self.baseline['commit'], '--to', '@', '--name-only') or
                any(path.is_symlink() or (path.read_bytes() if path.exists() else None) != data
                    for path, data in before.items())):
            raise RuntimeError('Working copy changed before the audit append')
        journal['audit_suffix'] = suffix
        journal['audit_files'] = files
        journal['written'] = self.audit_digests(journal, {str(path.relative_to(self.root)): data for path, data in before.items()},
                                                self.before_digests)
        self.save_journal(journal)
        from audit_changes import identity
        directory = os.open(self.journal.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        try:
            staged = self.journal.with_suffix('.upload')
            for name, source in uploads.items():
                target = self.root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with staged.open('wb') as output, source.open('rb') as stream:
                    shutil.copyfileobj(stream, output)
                    output.flush()
                    os.fsync(output.fileno())
                staged.replace(target)
            current = records(self.root) if lines is None else lines
            for row in additions:
                append(self.root, row, lines=current)
            commit = self.verified_commit(lock_fd, message, audit_only=True, snapshot=self.baseline, audit_before=before)
        except Exception:
            self.recover_audit(identity(self.root, 'main')['commit'])
            raise
        finally:
            if uploads:
                staged.unlink(missing_ok=True)
        self.finish_commit()
        return commit, [row['id'] for row in additions]

    def verified_commit(self, lock_fd, message, **audit_options):
        """Caller owns lock and rollback snapshot; strict verification is mandatory."""
        env = {**os.environ, 'LEDGER_DIR': str(self.root), LOCK_FD_ENV: str(lock_fd),
               'EXPENSES_COMMIT_MESSAGE': message}
        completed = save_timing.make_commit(self.settings.application, env, lock_fd, rendered=self.record_rendered, **audit_options)
        if completed.returncode:
            raise RuntimeError('Ledger commit failed verification: ' + (completed.stdout+completed.stderr)[-5000:])
        self.data_candidate = getattr(completed, 'data_candidate', None)
        return completed.stdout.strip()

    def finish_commit(self, completed=None):
        """Remove the recovery journal only after persisting the success receipt."""
        self.journal.unlink()
        from data_refresh import get
        if job := get(self.root):
            job.activate(getattr(completed, 'data_candidate', self.data_candidate))

    def finish_add(self):
        try:
            self.journal.unlink(missing_ok=True)
        except OSError:
            if self.data_candidate is not None:
                self.drafts.add_cleanup_candidates[self.draft['id']] = self.data_candidate
            logging.getLogger(__name__).warning('Saved Add journal cleanup deferred', exc_info=True)
            return
        retry_candidate = self.drafts.add_cleanup_candidates.pop(self.draft['id'], None)
        from data_refresh import get
        if job := get(self.root):
            job.activate(self.data_candidate or retry_candidate)

    def preview_stamp(self):
        from store import file_signature, store_signature
        prices = self.root/'data/prices/mutual-funds.prices'
        try:
            return (store_signature(self.root),
                    file_signature([APPLICATION/'schema/currencies.json', *([prices] if prices.exists() else [])]))
        except OSError:
            return None

    def prepared_add(self, answer, *, person, documents=None, stamp=None, consume=False):
        """Transfer one preview to the worker only if its locked inputs still match."""
        from proposal_consent import proposal_hash
        if stamp is None and documents is None:
            stamp = self.preview_stamp()
        key = (stamp, proposal_hash(answer), person, self.draft['files'])
        with self.drafts.mutex:
            cached = self.drafts.prepared_adds.pop(self.draft['id'], None)
        if stamp is not None and cached and cached[0] == key:
            prepared = cached[1]
        else:
            prepared = self.prepare(answer, person=person, documents=documents)
        if not consume and stamp is not None and stamp == self.preview_stamp():
            with self.drafts.mutex:
                self.drafts.prepared_adds[self.draft['id']] = (key, prepared)
                while len(self.drafts.prepared_adds) > 8:
                    self.drafts.prepared_adds.popitem(last=False)
        return prepared

    def prepare(self, answer, *, person=None, check_source=None, documents=None):
        """Pure preview: schema, conversion, declarations, the JSON strict check in scratch.

        Caller holds the draft mutex when retaining the result. Apply checks it
        under the ledger lock; consent binds the complete wire proposal. ``person`` says
        whether ``answer`` is the person's own form (the hand form, a correction or a
        receipt reading) rather than the agent's answer; by default, whether the person
        finished the draft. Agent answers are always checked with the answer model.
        """
        with save_timing.step('prepare'):
            return self._prepare(answer, bool(self.draft.get('finished_by')) if person is None else person, check_source, documents)

    def _prepare(self, answer, form, check_source, documents):
        from answers import AnswerError, check as check_answer
        from proposal_consent import proposal_hash
        from answers import person_amounts
        if not form and 'account-metadata' in answer:
            raise AccountError('New account metadata belongs to the hand form')
        # The person's whole amounts are written as decimals; the consent hash stays on what they sent.
        checked = person_amounts(answer) if form else answer
        try: check_answer(checked, self.root, form=form)
        except AnswerError as exc:
            raise ProposalError(str(exc)) from None
        if checked['status'] != 'ready' or not checked['entry']:
            raise ProposalError('A complete ready entry is required')
        documents = load(self.root) if documents is None else documents
        entry, declarations, new = to_store(checked, self.root, len(self.draft['files']), documents=documents)
        accounts_path = self.root/'data/accounts.json'
        existing = documents[accounts_path]['accounts']
        declarations_changed = declarations != documents[accounts_path]
        if self.draft.get('correction'):
            from corrections import prepare_replacement, safe_evidence
            replacement = prepare_replacement(self.settings, self.draft, entry, declarations,
                                              documents=documents, check_source=check_source or safe_evidence)
        else:
            entry, documents = check(entry, declarations, self.root, documents=documents)
            replacement = None
        roots = {a.split(':')[0] for a in existing}
        return dict(entry=entry, declarations=declarations, new_accounts=new,
                    new_roots=[a for a in new if a.split(':')[0] not in roots],
                    proposal_hash=proposal_hash(answer), documents=documents,
                    declarations_changed=declarations_changed, replacement=replacement)

    def publish(self, documents, record, result, lock_fd, message, *, copies=(), moves=(), removals=(), audit_lines=None,
                checked_changes=None):
        """Publish a replacement/merge through the same checked recovery boundary."""
        from audit import audit_path
        from replacements import check_documents
        if checked_changes is None:
            with save_timing.step('prepare'):
                check_documents(documents, self.root)
            paths = [*store_paths(self.root), *documents]
        else:
            documents = checked_changes
            paths = list(documents)
        paths += [self.root/'expense_ledger.ledger', audit_path(self.root,record)]
        paths += [p for pair in moves for p in pair] + [target for source,target in copies] + list(removals)
        journal=self.snapshot(list(dict.fromkeys(paths)))
        try:
            for source,target in copies:
                self.file_copy(source,target)
            for source,target in moves:
                target.parent.mkdir(parents=True,exist_ok=True)
                source.rename(target)
                name = str(source.relative_to(self.root))
                self.written[str(target.relative_to(self.root))] = self.written.get(name, self.before_digests[name])
                self.written[name] = None
            for path in removals:
                path.unlink()
                self.written[str(path.relative_to(self.root))] = None
            self.write_documents(documents)
            self.append_audit(record, lines=audit_lines)
            journal['result']=result;self.seal_journal(journal, tracked=True)
            result['commit_id']=self.verified_commit(lock_fd,message)
            self.draft['committed_result']=result;self.drafts.put(self.draft)
            self.finish_commit()
            return result
        except BaseException:
            self.rollback(journal)
            raise

    def apply(self, answer, lock_fd, *, person=None, prepared=None):
        if self.draft.get('correction'): raise ValueError('Save this form through the correction service to keep the entry identity')
        from rules_service import policy
        policy(self.settings)
        prepared = prepared if prepared is not None else self.prepare(answer, person=person)
        entry, declarations, new = prepared['entry'], prepared['declarations'], prepared['new_accounts']
        documents = prepared['documents']
        required = new if self.draft.get('finished_by') else prepared['new_roots']
        consent = self.draft.get('account_consent')
        if required and (not consent or consent['proposal_hash'] != prepared['proposal_hash'] or set(required)-set(consent['accounts'])):
            raise AccountError('Approve the exact proposal before creating these accounts')
        if answer['entry'].get('original-amount') and not entry['original-amount']:
            notes = self.draft['runs'][-1].setdefault('normalisations', []) if self.draft['runs'] else self.draft.setdefault('normalisations', [])
            note = 'Dropped original-amount equal to the payment in the paying account currency'
            if note not in notes: notes.append(note)
        targets = evidence_paths(answer, self.draft, self.root)
        entry['evidence'] = [str(p.relative_to(self.root)) for p in targets]
        from outcomes import draft_event
        from audit import audit_path, records
        audit_lines = records(self.root)
        audit_record = draft_event(self.draft, 'added')
        from rules_service import addition_effects
        expense_path = self.root / 'data/expenses' / (entry['date'][:4] + '.json')
        changes = {expense_path: documents[expense_path]}
        if prepared['declarations_changed']:
            changes[self.root/'data/accounts.json'] = declarations
        identity = entry['id']
        with save_timing.step('rules'):
            recurring = addition_effects(self.root, identity, self.draft, documents=documents, lines=audit_lines,
                                         billing_period=answer.get('billing-period') if targets else None,
                                         update_rule=prepared.get('update_rule', False), persist=False)
        if recurring['rule_changes']:
            changes[self.root/'data/forecast.json'] = documents[self.root/'data/forecast.json']
        journal = self.snapshot([audit_path(self.root, audit_record), *changes, self.root / 'expense_ledger.ledger', *targets])
        try:
            for file, target in zip(self.draft['files'], targets):
                self.file_copy(self.drafts.folder(self.draft['id']) / 'files' / file['name'], target)
            self.write_documents(changes)
            result = dict(outcome='ready', entry_id=identity, description=entry['description'],
                          new_accounts=new, sources=entry['evidence'], **payment(entry,declarations['accounts']))
            if recurring['rule'] or recurring['resume_rules']:
                result.update(recurring, weekly_review_note='The weekly review will look at this payment.')
                result['audit_id'] = audit_record['id']
            if recurring['rule'] or recurring['resume_rules']:
                audit_record['rule_changes'] = recurring['rule_changes']
            if self.draft.get('usual_payment'):
                audit_record['usual_payment'] = deepcopy(self.draft['usual_payment'])
                result['usual_payment'] = deepcopy(self.draft['usual_payment'])
            audit_record['entry_id'] = identity
            audit_record['files'] = [dict(original_name=f['original_name'], **({'filed_path': result['sources'][i]} if i < len(result['sources']) else {})) for i, f in enumerate(self.draft['files'])]
            self.append_audit(audit_record, lines=audit_lines)
            if recurring.get('paid_bill'):
                from audit import event
                from rules_service import digest
                self.append_audit(event('rule',rule_action='bill-paid',rule_id=recurring['rule']['id'],
                    request_id=self.draft['id'],request_hash=digest(dict(draft=self.draft['id'],bill=recurring['paid_bill'])),
                    rule_changes=recurring['rule_changes'],bill=recurring['paid_bill'],text=self.draft['text'],
                    files=audit_record['files'],doubts=audit_record['doubts'],entry_id=identity),lines=audit_lines)
            journal['result'] = result
            self.seal_journal(journal, tracked=True)
            result['commit_id'] = self.verified_commit(lock_fd, message_for(self.settings, self.draft, entry, new, answer, accounts=declarations['accounts']))
            # Persist the receipt before the journal is removed.
            self.draft['committed_result'] = result
            self.drafts.put(self.draft)
        except BaseException:
            self.draft.pop('committed_result', None)
            self.rollback(journal)
            raise
        self.finish_add()
        return result


def refresh(settings, result):
    from data_refresh import get
    if job := get(settings.ledger):
        return job.result(result)
    with save_timing.step('data'):
        return _refresh(settings, result)


def _refresh(settings, result):
    try:
        check_source(settings.dashboard_data, settings.ledger)
        env = node_environment(settings.application)
        env.update(LEDGER_DIR=str(settings.ledger.resolve()), DASHBOARD_DATA_DIR=str(settings.dashboard_data))
        run = subprocess.run(['npm', '--prefix', 'review-dashboard', 'run', 'data'],
                             cwd=settings.application, env=env,
                             text=True, capture_output=True, timeout=120)
        if run.returncode:
            raise RuntimeError((run.stdout + run.stderr)[-3000:])
        result['data_stale'] = False
    except Exception as exc:
        result.update(data_stale=True, refresh_error=str(exc))
    return result
