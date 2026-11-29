"""Checked format 2 review writes on cloned fictional ledgers."""
from datetime import datetime
import os
import secrets
import shutil
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

from support import APPLICATION, entry, metadata, png, posting, rule

import audit
from audit_changes import identity
from drafts import Drafts
from ledger_lock import ledger_lock
from outcomes import OutcomeTransaction, draft_event
from review import apply, snapshot
from review_decisions import attribute, keep, owner_transaction
from review_followup import owner_message, pending, reply_id, turn
from store import dump, read_json
from transactions import Transaction
from weekly_review_service import WeeklyReview
from write_parity import CLIENT, NOW, OPERATION, WriteParity, files


class ReviewWriteParity(WriteParity):
    def setUp(self):
        super().setUp()
        persona = os.environ.get('W5_FIXTURE', 'asha')
        source = APPLICATION / 'fixtures/ledgers' / persona
        for path in self.ledger.iterdir():
            if path.name in ('data', 'Bills'):
                shutil.rmtree(path)
        for name in ('data', 'Bills', 'extensions', 'readers'):
            if (source / name).is_dir():
                shutil.copytree(source / name, self.ledger / name)
        for name in ('ledger.json', 'AGENTS.md'):
            shutil.copyfile(source / name, self.ledger / name)
        self.checkpoint('Start from the fictional persona')
        self.addCleanup(self.remove_parity_copies)

    def remove_parity_copies(self):
        for path in self.base.glob('ledger-parity-*'):
            shutil.rmtree(path)

    def compare_case(self, run, *, code=None, message=None, plans=1, fault=False, recover=None):
        def allocate(settings):
            # Checked-in ledgers can already use the harness's smallest IDs.
            allocate_id = secrets.token_hex
            with patch('secrets.token_hex', side_effect=lambda size: 'c' + allocate_id(size)[1:]):
                return run(settings)

        try:
            found = self.compare_write(allocate, refusals={message: code} if code else None,
                                       plans=plans, recover=recover)
            if message:
                self.assertEqual(found['refusal'][1], message)
                self.assertEqual(found['messages'], [])
            elif fault:
                self.assertIn('Injected', found['refusal'][1])
                self.assertEqual(found['messages'], [])
            else:
                self.assertIsNone(found['refusal'])
            return found
        finally:
            self.remove_parity_copies()

    def seed(self, *, issue=True, line_count=1):
        existing = audit.records(self.ledger)
        lines = [f'{10**18 + index:032x}' for index in range(line_count)]
        for line in lines:
            row = audit.event('draft', draft_id='e' * 32, outcome='failed', text='Fictional expense',
                              saved_at=None, pieces=None, files=[], questions=[], runs=[], proposal=None,
                              doubts=[], check_errors=[], error=None, entry_id=None)
            audit.append(self.ledger, dict(row, id=line, time=NOW.isoformat()), lines=existing)
        issue_id = 'd' * 32
        if issue:
            row = audit.event('review', line_id=lines[0], verdict='issue', note='Check the source',
                              reviewer='Offline reviewer')
            audit.append(self.ledger, dict(row, id=issue_id, time=NOW.isoformat()), lines=existing)
        self.checkpoint('Seed fictional audit sources')
        return issue_id, lines

    def entry(self, *, pending=False, doubt=False, recurring=False):
        root = self.ledger
        day = NOW.date().isoformat()
        currency = read_json(root / 'ledger.json')['defaultCurrency']
        path = root / 'data/accounts.json'
        accounts = read_json(path)
        cash, food = 'Assets:Cash Box', 'Expenses:Workshop'
        accounts['accounts'].update({cash: metadata(cash, kind='cash', currency=currency), food: {'category': None}})
        dump(path, accounts)
        postings = [posting(food, '10.00', currency), posting(cash, '-10.00', currency)]
        entry_id = 'aa' * 8
        path = root / f'data/expenses/{day[:4]}.json'
        rows = read_json(path) if path.exists() else []
        row = entry(entry_id, day, 'Willow Workshop', postings, status='pending' if pending else 'confirmed',
                    extensions={name: None for name in read_json(root / 'ledger.json')['extensions']})
        dump(path, sorted([*rows, row], key=lambda value: value['date']))
        if recurring:
            path = root / 'data/forecast.json'
            scheduled = rule('fa' * 8, day, 'Willow Workshops', postings)
            dump(path, [*read_json(path), scheduled])
        if doubt:
            row = audit.event('draft', draft_id='e' * 32, outcome='added', text='Willow Workshop',
                              saved_at=None, pieces=None, files=[], questions=[], runs=[], proposal=None,
                              doubts=['Check the category'], check_errors=[], error=None, entry_id=entry_id)
            audit.append(root, dict(row, id='ee' * 16, time=NOW.isoformat()))
        self.checkpoint('Seed fictional review entry')
        return entry_id

    def test_keep_then_replay(self):
        issue, _ = self.seed()

        def run(settings):
            saved = keep(settings, issue, OPERATION, '  Source checked.\nAll fine.  ')
            replay = keep(settings, issue, OPERATION, 'Source checked.\nAll fine.')
            self.assertEqual(replay, dict(saved, replayed=True))
            with self.assertRaisesRegex(ValueError, 'different payload'):
                keep(settings, issue, OPERATION, 'Changed the note')
            return saved

        found = self.compare_case(run)
        self.assertEqual(found['messages'], ['Keep as is after weekly review\n'])

    def test_keep_refusals(self):
        issue, _ = self.seed(issue=False)
        self.compare_case(lambda settings: keep(settings, issue, OPERATION, ''),
                          code='closed_issue', message='This review issue is already closed or unavailable')
        self.compare_case(lambda settings: keep(settings, issue, 'invalid', ''), plans=0,
                          message='Supply an operation ID and a note of up to 2,000 characters')

    def test_keep_interrupted_append_recovers_the_suffix(self):
        issue, _ = self.seed()

        def run(settings):
            with patch.object(Transaction, 'verified_commit', side_effect=SystemExit('Injected interruption')):
                with self.assertRaisesRegex(SystemExit, 'Injected interruption'):
                    keep(settings, issue, OPERATION, '')
            self.assertTrue(owner_transaction(settings).journal.is_file())
            raise RuntimeError('Injected interruption')

        def recover(settings):
            from review_decisions import recover_owner
            with ledger_lock(settings.ledger):
                tx = owner_transaction(settings)
                recover_owner(tx)
                self.assertFalse(tx.journal.exists())

        found = self.compare_case(run, fault=True, recover=recover)
        self.assertEqual(found['files'], files(self.ledger))

    def acknowledge(self, settings, entry_id, versions, **extra):
        with patch('review.datetime', wraps=datetime) as clock:
            clock.now.return_value = NOW
            return apply(settings, dict(action='acknowledge', request_id=OPERATION,
                                        entry_id=entry_id, versions=versions, **extra), clock=lambda: NOW)

    def test_acknowledge_and_stale_pin(self):
        entry_id = self.entry(doubt=True)
        versions = {entry_id: snapshot(self.ledger, clock=lambda: NOW)['entries'][entry_id]['version']}
        self.compare_case(lambda settings: self.acknowledge(settings, entry_id, versions))
        self.compare_case(lambda settings: self.acknowledge(settings, entry_id, {}),
                          code='stale_entries',
                          message='These entries changed since you loaded Review. Reload and check them again.')
        self.compare_case(lambda settings: self.acknowledge(settings, entry_id, versions, statement_id='ff' * 8),
                          code='stale_overlap', message='This overlapping row is no longer waiting for review')

        def failure(settings):
            with patch.object(Transaction, 'verified_commit', side_effect=RuntimeError('Injected failure')):
                return self.acknowledge(settings, entry_id, versions)

        found = self.compare_case(failure, fault=True)
        self.assertEqual(found['files'], files(self.ledger))

    def test_acknowledge_pending_refusal(self):
        entry_id = self.entry(pending=True)
        versions = {entry_id: snapshot(self.ledger, clock=lambda: NOW)['entries'][entry_id]['version']}
        self.compare_case(lambda settings: self.acknowledge(settings, entry_id, versions),
                          code='pending_entry', message='Choose a category to resolve this pending entry')

    def test_acknowledge_bank_overlap_links_statement_evidence(self):
        entry_id = self.entry()
        root = self.ledger
        account = 'Assets:Cash Box'
        accounts = read_json(root / 'data/accounts.json')
        currency = accounts['accounts'][account]['currency']
        accounts['accounts'][account] = metadata(account, kind='bank', currency=currency)
        dump(root / 'data/accounts.json', accounts)
        (root / 'Bills').mkdir(exist_ok=True)
        sources = ['Bills/earlier.csv', 'Bills/later.csv']
        for source in sources:
            (root / source).write_text('Fictional bank statement')
        path = root / 'data/expenses/2026.json'
        entries = read_json(path)
        expense = next(row for row in entries if row['id'] == entry_id)
        expense['evidence'] = [sources[0]]
        day = expense['date']
        members = dict(date=day, serial='1', description='Willow Workshop', amount='10.00',
                       direction='Debit', citation=dict(page=1, line=1), reference=None, balance=None)
        path_to_statements = root / 'data/card-statements.json'
        statements = read_json(path_to_statements)
        for index, (end, identity, assertion, source) in enumerate(zip(
                ('2026-11-26', '2026-11-27'), ('bb' * 8, 'bc' * 8), ('bd' * 8, 'be' * 8), sources)):
            row = dict(members, disposition='recorded' if index == 0 else 'overlap-pending', **{
                'entry-id': entry_id if index == 0 else None, 'review-candidates': [entry_id] if index else []})
            statements.append(dict(id=identity, kind='bank', account=account, start=day, end=end, source=source,
                                   rows=1, members=[row], reader='fictional-csv', **{
                                       'source-balance-style': None, 'opening-balance': '0.00',
                                       'closing-balance': '-10.00', 'debits': '10.00', 'credits': '0.00',
                                       'assertion-id': assertion}))
            entries.append(entry(assertion, end, 'Statement closing balance',
                                 [posting(account, '0.00', currency, **{
                                     'assert': dict(amount='-10.00', commodity=currency)})],
                                 evidence=[source], extensions=expense['extensions']))
        dump(path, sorted(entries, key=lambda row: row['date']))
        dump(path_to_statements, sorted(statements, key=lambda row: row['end']))
        self.checkpoint('Seed the two fictional overlapping statements')
        versions = {entry_id: snapshot(root, clock=lambda: NOW)['entries'][entry_id]['version']}
        result = self.compare_case(lambda settings: self.acknowledge(
            settings, entry_id, versions, statement_id='bc' * 8, row_serial='1'))
        self.assertNotEqual(result['files']['data/card-statements.json'], path_to_statements.read_bytes())
        self.assertEqual(result['result']['changes'][0]['reason'], 'overlapping-statements')

    def send(self, settings, issue, *, attachment=False, text='The receipt is final.\r\nIt includes delivery.'):
        drafts = Drafts(settings.ledger, clock=lambda: NOW)
        draft_id = None
        if attachment:
            draft = drafts.create(client_time=CLIENT['client_time'], client_zone=CLIENT['client_zone'])
            draft_id = draft['id']
            upload = drafts.folder(draft_id) / 'files' / ('f' * 32 + '.png')
            upload.write_bytes(png())
            draft['files'] = [dict(name=upload.name, original_name='confirmation.png')]
            drafts.put(draft)
        result = owner_message(settings, drafts, issue, OPERATION, 'answer', text, draft_id)
        replay = owner_message(settings, drafts, issue, OPERATION, 'answer', text, draft_id)
        self.assertEqual(replay, dict(result, replayed=True))
        return result

    def test_owner_message_evidence_replay_and_empty_refusal(self):
        issue, _ = self.seed()
        result = self.compare_case(lambda settings: self.send(settings, issue, attachment=True))
        evidence = f'Bills/Reviews/{issue}/{result["result"]["audit_id"]}/' + 'f' * 32 + '.png'
        self.assertEqual(result['files'][evidence], png())
        self.compare_case(lambda settings: self.send(settings, issue, text=' '),
                          code='empty_message', message='Supply an answer or an attachment')

        def failure(settings):
            with patch.object(Transaction, 'verified_commit', side_effect=RuntimeError('Injected failure')):
                return self.send(settings, issue, attachment=True)

        self.assertEqual(self.compare_case(failure, fault=True)['files'], files(self.ledger))

    def test_reviewer_reply_stale_and_failed_turn(self):
        issue, _ = self.seed()
        owner = audit.event('review-message', actor='user', review_issue_id=issue, operation_id=OPERATION,
                            reply_to=issue, text='It includes delivery.', request_hash='f' * 64)
        audit.append(self.ledger, dict(owner, time=NOW.isoformat()))
        self.checkpoint('Fictional owner question')

        def reply(settings, *, stale=False):
            revision = identity(settings.ledger, 'main')['commit']
            rows = audit.records(settings.ledger)
            owner = pending(rows)[issue]
            weekly = SimpleNamespace(settings=settings, root=settings.ledger, profile='offline',
                                     today=lambda: NOW.date().isoformat(), write=Mock())
            job = dict(id=reply_id(owner), answer=dict(text='That resolves the question.', suggestion=None),
                       revision=revision, profile='stale' if stale else weekly.profile)
            state = dict(followups={issue: job})
            self.assertTrue(turn(weekly, state, revision, rows, owner))
            return state

        found = self.compare_case(reply)
        self.assertEqual(found['messages'], ['Record weekly reviewer reply\n'])
        self.assertEqual(self.compare_case(lambda settings: reply(settings, stale=True), plans=0)['messages'], [])

        def failure(settings):
            with patch.object(Transaction, 'verified_commit', side_effect=RuntimeError('Injected failure')):
                result = reply(settings)
                self.assertEqual(result['followups'][issue]['error'], 'The reviewer reply could not be saved.')
                return result

        with self.assertLogs(level='ERROR'):
            self.assertEqual(self.compare_case(failure)['files'], files(self.ledger))

    def batch(self, settings, lines, issue, rule_id):
        root = settings.ledger
        with ledger_lock(root) as fd:
            tx = owner_transaction(settings)
            tx.journal.parent.mkdir(parents=True, exist_ok=True)
            marker = audit.event('weekly-review-run', run_id='b' * 32, trigger='manual', slot=None,
                                 started=NOW.isoformat(), batch=1, status='batch', ended=NOW.isoformat(),
                                 adapter='fake', model='offline', effort='high', period=[NOW.isoformat(), NOW.isoformat()],
                                 checked=2, issues=1)
            carry = audit.event('review-carry-over', run_id=marker['run_id'], review_issue_id=issue,
                                decide='Check the earlier source.', prior_turns=[])
            verdicts = [dict(line=lines[0], verdict='covered', issue_line=lines[1]),
                        dict(line=lines[1], verdict='issue', note='Check these entries', title='Check the source',
                             points=['The audit needs an answer'], decide='Is this correct?', evidence=[], evidence_refs=[],
                             choices=['Keep', 'Check'], suggestion=dict(kind='question-only')),
                        dict(rule=rule_id, verdict='propose-removal', reason='Check the renewal')]
            _, ids = audit.review(root, verdicts, 'fake/offline', 'Weekly review batch', lock_fd=fd,
                                  marker=marker, rule_sources={rule_id: [lines[1]]}, carry=[carry],
                                  publish=tx.publish_audit)
            return dict(audit_ids=ids)

    def test_weekly_batch_covered_rule_carry_and_failure(self):
        issue, lines = self.seed(line_count=3)
        self.entry(recurring=True)
        rule_id = 'fa' * 8
        found = self.compare_case(lambda settings: self.batch(settings, lines[1:], issue, rule_id))
        self.assertEqual(len(found['result']['audit_ids']), 5)

        def failure(settings):
            with patch.object(Transaction, 'verified_commit', side_effect=RuntimeError('Injected failure')):
                return self.batch(settings, lines[1:], issue, rule_id)

        self.assertEqual(self.compare_case(failure, fault=True)['files'], files(self.ledger))

    def test_weekly_finish_and_fault(self):
        def finish(settings):
            weekly = WeeklyReview(settings, Mock(), threading.Event(), clock=lambda: NOW)
            run = dict(run_id='b' * 32, trigger='manual', slot=None, started=NOW.isoformat(), **weekly.reviewer)
            revision = identity(settings.ledger, 'main')['commit']
            report = dict(fine=[], decisions=[], patterns=[])
            return dict(ok=weekly.finish(run, audit.records(settings.ledger), revision, report))

        self.assertEqual(self.compare_case(finish)['messages'], ['Finish weekly review\n'])

        def failure(settings):
            with patch.object(Transaction, 'verified_commit', side_effect=RuntimeError('Injected failure')):
                return finish(settings)

        self.assertEqual(self.compare_case(failure, fault=True)['files'], files(self.ledger))

    def test_terminal_review_and_refusals(self):
        _, (one, two) = self.seed(line_count=2)
        verdict = dict(line=two, verdict='ok', note='Checked')

        def review(settings, verdicts):
            _, ids = audit.review(settings.ledger, verdicts, 'Offline reviewer', 'Fictional terminal review')
            return dict(audit_ids=ids)

        self.compare_case(lambda settings: review(settings, [verdict]))
        cases = [
            ([verdict, verdict], 'duplicate_verdict', f'A line has a verdict more than once: {two}'),
            ([dict(verdict, line=one)], None, 'The audit line already has a verdict'),
            ([dict(verdict, line='bad')], 'missing_line',
             '--line must identify a draft or statement audit line, or a rule operation: bad'),
            ([dict(verdict, verdict='covered')], 'invalid_verdict', 'A verdict must be ok or issue'),
            ([dict(verdict, note=' ')], 'missing_note', 'Each verdict needs a note'),
            ([dict(verdict, extra='unexpected')], 'invalid_verdict_shape',
             'Each outcome verdict needs exactly line, verdict and note; a rule verdict needs rule, verdict and reason'),
            ([dict(rule='af' * 8, verdict='confirm', reason='Checked')], 'missing_rule',
             'A rule verdict must identify an existing rule'),
        ]
        for verdicts, code, message in cases:
            with self.subTest(message=message):
                self.compare_case(lambda settings: review(settings, verdicts), code=code, message=message)

        def failure(settings):
            with patch('commit.verify', side_effect=ValueError('Injected failure')):
                return review(settings, [verdict])

        self.assertEqual(self.compare_case(failure, fault=True)['files'], files(self.ledger))

    def seed_hand_change(self):
        path = self.ledger / 'ledger.json'
        manifest = read_json(path)
        manifest['auditStart'] = {'after': identity(self.ledger, 'main')['commit']}
        dump(path, manifest)
        self.checkpoint('Start tracking fictional hand changes')
        self.entry()
        return identity(self.ledger, 'main')['commit']

    def test_attribution_and_terminal_record(self):
        commit = self.seed_hand_change()

        def terminal(settings):
            _, ids = audit.record(settings.ledger, [dict(commit=commit, actor='agent', note='Fictional note')])
            with self.assertRaisesRegex(ValueError, 'already recorded'):
                audit.record(settings.ledger, [dict(commit=commit, actor='user')])
            return dict(audit_ids=ids)

        result = self.compare_case(terminal)
        self.assertEqual(result['messages'], ['Record earlier hand changes in the audit log\n'])

        def owner(settings):
            saved = attribute(settings, commit, 'agent')
            self.assertEqual(attribute(settings, commit, 'user'), dict(saved, replayed=True))
            return saved

        self.compare_case(owner)
        self.compare_case(lambda settings: attribute(settings, commit, 'reviewer'), plans=0,
                          message='This commit is no longer waiting for attribution')

        def failure(settings):
            with patch('commit.verify', side_effect=ValueError('Injected failure')):
                return terminal(settings)

        self.assertEqual(self.compare_case(failure, fault=True)['files'], files(self.ledger))

    def test_outcome_replay_collision_and_failure(self):
        def record(settings, outcome, *, conflict=False):
            drafts = Drafts(settings.ledger, clock=lambda: NOW)
            draft = drafts.create(text='Fictional expense', **CLIENT)
            row = draft_event(draft, outcome)
            with ledger_lock(settings.ledger) as fd:
                tx = OutcomeTransaction(settings, drafts, draft, row)
                tx.apply_record(fd)
                tx.apply_record(fd)
                if conflict:
                    with self.assertRaisesRegex(ValueError, 'Audit ID already contains a different record'):
                        OutcomeTransaction(settings, drafts, draft, dict(row, text='Different')).apply_record(fd)
            return dict(audit_id=row['id'])

        for outcome in ('failed', 'not_expense', 'discarded'):
            with self.subTest(outcome=outcome):
                self.compare_case(lambda settings: record(settings, outcome, conflict=True))

        def failure(settings):
            with patch('save_timing.make_commit', return_value=SimpleNamespace(
                    returncode=1, stdout='', stderr='Injected failure')):
                return record(settings, 'failed')

        self.assertEqual(self.compare_case(failure, fault=True)['files'], files(self.ledger))

    def test_worker_outcome_defers_dirty_ledger_and_refuses_malformed_record(self):
        from worker import Worker

        def flush(settings):
            root = settings.ledger
            drafts = Drafts(root, clock=lambda: NOW)
            draft = drafts.create(text='Fictional expense', **CLIENT)
            row = dict(draft_event(draft, 'failed'), version=0)
            draft['audit_pending'] = [row]
            drafts.put(draft)
            worker = Worker(settings, drafts)
            dirty = root / 'unfinished'
            dirty.write_text('Fictional pending work')
            try:
                worker.flush_store_audits(drafts, [draft])
                self.assertEqual(drafts.get(draft['id'])['audit_pending'], [row])
                self.assertNotIn('audit_error', drafts.get(draft['id']))
            finally:
                dirty.unlink()
            worker.flush_store_audits(drafts, [draft])
            current = drafts.get(draft['id'])
            self.assertEqual(current['audit_pending'], [row])
            self.assertIn('1 was expected', current['audit_error'])
            self.assertEqual(list(drafts.folder(draft['id']).glob('audit-*.json')), [])
            return dict(pending=current['audit_pending'])

        self.assertEqual(self.compare_case(flush)['files'], files(self.ledger))
