"""Disposable tests for the explicit SQLite cutover and its sealed recovery copies."""
from argparse import Namespace
from contextlib import closing
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from test_store_parity import APPLICATION, FIXTURES, generate_large, rust_module
from audit import event, line_bytes, records
from format3_activation import activate, CandidateError, quiesced
from format3_review import parent_diff, source as historical_source
from format3_snapshot import publish_snapshot, verify_snapshot
from format3_store import connect, publish, revision
from ledger_manifest import REVIEW_OBJECTS, read_manifest, sqlite_identity
from settings import Settings
from test_format3_writer import Compatibility as CrashHost, request_for, require_tools
from update import Updater


CASE = str(Path(__file__).resolve())


def copy_fixture(name, root):
    shutil.copytree(FIXTURES / name, root, ignore=shutil.ignore_patterns('.lock', 'drafts', 'expense_ledger.ledger'))
    return root


def kill_at(point, action):
    action(lambda step: os._exit(91) if point == step else None)


class Activation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        rust_module()

    def setUp(self):
        require_tools(self)
        self.work = Path(self.enterContext(TemporaryDirectory(prefix='agentexpense-activation-'))).resolve()

    def child(self, operation, point, root):
        result = subprocess.run([sys.executable, CASE, operation, point, str(root)],
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 91, result.stderr)

    def test_activate_all_fixtures_and_generated(self):
        roots = [copy_fixture(p.name, self.work / p.name) for p in sorted(FIXTURES.iterdir()) if p.is_dir()]
        roots.append(generate_large(['--dir', str(self.work / 'generated'), '--entries', '2000', '--no-repository']))
        for root in roots:
            with self.subTest(ledger=root.name):
                raw = (root / 'ledger.json').read_bytes()
                activate(root)
                before = sqlite_identity(root)
                self.assertEqual(before[2], 1)
                self.assertEqual((root / '.format3/recovery/ledger.json').read_bytes(), raw)
                self.assertEqual(publish(root).name, revision(root))
                activate(root)
                self.assertEqual(sqlite_identity(root), before)

    def test_process_death_and_activation_recovery(self):
        for point in ('prepared', 'database', 'exports', 'marker', 'smoke', 'complete'):
            with self.subTest(point=point):
                root = copy_fixture('empty', self.work / point)
                marker = (root / 'ledger.json').read_bytes()
                self.child('activate', point, root)
                if point == 'complete':
                    self.assertEqual(sqlite_identity(root)[2], 1)
                    continue
                with self.assertRaisesRegex(ValueError, 'incomplete'):
                    sqlite_identity(root)
                with self.assertRaisesRegex(CandidateError, 'Incomplete activation'):
                    activate(root)
                if point == 'exports':
                    activate(root, resume=True)
                    self.assertEqual(sqlite_identity(root)[2], 1)
                else:
                    activate(root, rollback=True)
                    self.assertEqual((root / 'ledger.json').read_bytes(), marker)
                    self.assertIsNone(sqlite_identity(root))
                    self.assertFalse((root / '.format3').exists())

    def test_process_death_during_rollback(self):
        for point in ('rollback_marker', 'rollback_database'):
            with self.subTest(point=point):
                root = copy_fixture('empty', self.work / point)
                self.child('activate', 'marker', root)
                self.child('rollback', point, root)
                with self.assertRaisesRegex(ValueError, 'incomplete'):
                    sqlite_identity(root)
                activate(root, rollback=True)
                self.assertEqual(read_manifest(root)['format'], 2)

    def test_smoke_failure_restores_source(self):
        root = copy_fixture('asha', self.work / 'failed')
        marker = (root / 'ledger.json').read_bytes()
        with patch('format3_activation.smoke', side_effect=ValueError('Fictional private test value')):
            with self.assertRaisesRegex(CandidateError, 'checkpoint was restored'):
                activate(root)
        self.assertEqual((root / 'ledger.json').read_bytes(), marker)
        self.assertIsNone(sqlite_identity(root))
        self.assertFalse((root / '.format3').exists())

    def test_header_agreement_and_worker_lease(self):
        root = copy_fixture('empty', self.work / 'header')
        with quiesced(root):
            with self.assertRaisesRegex(CandidateError, 'Stop the dashboard server'):
                activate(root)
        marker = (root / 'ledger.json').read_bytes()
        activate(root)
        active = (root / 'ledger.json').read_bytes()
        (root / 'ledger.json').write_bytes(marker)
        with self.assertRaisesRegex(ValueError, 'disagree'):
            sqlite_identity(root)
        (root / 'ledger.json').write_text(json.dumps(dict(format=3, id='00000000-0000-0000-0000-000000000000')))
        with self.assertRaisesRegex(ValueError, 'disagree'):
            sqlite_identity(root)
        (root / 'ledger.json').write_bytes(active)
        (root / 'ledger.sqlite3').rename(root / 'missing.sqlite')
        with self.assertRaisesRegex(ValueError, 'disagree'):
            sqlite_identity(root)

    def test_process_death_during_export_keeps_complete_generations(self):
        root = copy_fixture('empty', self.work / 'export')
        activate(root)
        for point in ('export_staged', 'export_published'):
            with self.subTest(point=point):
                output = root / point
                self.child('publish', point, root)
                complete = output / revision(root)
                self.assertEqual(complete.is_dir(), point == 'export_published')
                self.assertEqual(Path(connect(root).publish(output)), complete)
                self.assertTrue((complete / 'expense_ledger.ledger').is_file())
                self.assertEqual(list(output.glob('.stage-*')), [])

    def test_process_death_drops_backup_pins_and_staging_on_retry(self):
        root = copy_fixture('asha', self.work / 'pinned')
        activate(root)
        output = root / 'backup_pinned'
        self.child('backup', 'backup_pinned', root)
        with closing(sqlite3.connect(root / 'ledger.sqlite3')) as db:
            self.assertGreater(db.execute('SELECT count(*) FROM backup_pins').fetchone()[0], 0)
        self.assertTrue(list(output.glob('.stage-*')))
        store = connect(root)
        store.recover_evidence()
        self.assertTrue((Path(store.backup(output)) / 'ledger.sqlite3').is_file())
        self.assertEqual(list(output.glob('.stage-*')), [])

    def test_pre_cutover_open_issue_keeps_diff_and_evidence_without_jj(self):
        from audit_changes import identity
        from review_lookup import ReviewLookup, issue_grant

        root = copy_fixture('empty', self.work / 'archive')
        config = self.work / 'jj.toml'
        config.write_text('[user]\nname="Offline Test"\nemail="test@example.invalid"\n')
        archive = root / 'Bills/archived.txt'
        archive.parent.mkdir(exist_ok=True)
        original = b'Original fictional evidence\n'
        archive.write_bytes(original)
        archive.with_name('same-bytes.txt').write_bytes(original)
        oversize = archive.with_name('oversized.txt')
        with oversize.open('wb') as stream:
            stream.truncate(25 * 1024 * 1024 + 1)
        (root / '.gitignore').write_text('/drafts/\n/.lock\n')

        def jj(*args):
            subprocess.run(['jj', '--config', 'snapshot.max-new-file-size=0', *args],
                           cwd=root, capture_output=True, check=True)

        with patch.dict(os.environ, JJ_CONFIG=str(config)):
            jj('git', 'init', '--colocate')
            jj('commit', '-m', 'Fictional baseline')
            archive.write_bytes(b'Second fictional evidence\n')
            jj('commit', '-m', 'Change fictional evidence')
            changed = identity(root, '@-')
            line = event('change', actor='user', message='Change fictional evidence', entries=[], rules=[],
                         paths=[dict(path='Bills/archived.txt', status='modified')],
                         change_id=changed['change_id'], commit=changed['commit'])
            ref = dict(id='a'*32, path='Bills/archived.txt', revision=changed['parents'][0])
            issue = event('review', line_id=line['id'], verdict='issue', note='Check fictional evidence',
                          reviewer='offline', run_id='b'*32, batch=1, decide='Check the old copy.',
                          suggestion={'kind': 'question-only'}, evidence=[ref['id']], evidence_refs=[ref])
            audit_dir = root / 'data/additions'
            audit_dir.mkdir(exist_ok=True)
            (audit_dir / (line['time'][:4] + '.jsonl')).write_bytes(line_bytes(line) + line_bytes(issue))
            jj('commit', '-m', 'Record fictional review')
            jj('bookmark', 'set', 'main', '-r', '@-')
            head = identity(root, '@-')['commit']
            activate(root)
        (root / '.jj').rename(self.work / 'removed-jj')
        (root / '.git').rename(self.work / 'removed-git')
        diff = parent_diff(root, line['id'], 0)
        self.assertIn('Second fictional evidence', diff)
        self.assertEqual(historical_source(root, ref['revision'], ref['path']), original)
        self.assertIsNone(historical_source(root, head, oversize.relative_to(root).as_posix()))
        work = self.work / 'grant'
        work.mkdir()
        grant = issue_grant(root, work, revision(root), [line['id']], {ref['id']: ref})
        lookup = ReviewLookup(root, grant)
        self.assertIn('Second fictional evidence', json.dumps(lookup.revision(line['id'])))
        self.assertIn('Original fictional evidence', json.dumps(lookup.evidence(ref['id'])))
        self.assertEqual(lookup.evidence('f'*32), {'status': 'outside_grant'})
        with closing(sqlite3.connect(root / 'ledger.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM review_objects').fetchone(), (2,))
            self.assertEqual(db.execute('SELECT count(*) FROM review_evidence WHERE sha256=?',
                                        (sha256(original).hexdigest(),)).fetchone(), (2,))
        relative = Path(REVIEW_OBJECTS) / sha256(original).hexdigest()
        self.assertEqual((publish(root) / relative).read_bytes(), original)
        snapshot = publish_snapshot(root, self.work / 'archive-backup')
        self.assertEqual((snapshot / relative).read_bytes(), original)
        restored = self.work / 'archive-restored'
        subprocess.run([sys.executable, str(APPLICATION / 'scripts/ledger/format3_snapshot.py'),
                        'restore', '--root', str(snapshot), '--destination', str(restored)],
                       capture_output=True, text=True, check=True)
        self.assertEqual(historical_source(restored, ref['revision'], ref['path']), original)

        # Same length rules out a check based only on the stored size.
        (root / relative).write_bytes(b'x' * len(original))
        with self.assertRaisesRegex(ValueError, 'evidence_unavailable'):
            historical_source(root, ref['revision'], ref['path'])
        with self.assertRaisesRegex(ValueError, 'Review evidence digest differs'):
            connect(root).validate()

    def test_release_rollback_restores_database_and_evidence(self):
        from format3_server import change_name
        from update import Ledger
        root = copy_fixture('asha', self.work / 'release')
        activate(root)
        before = sqlite_identity(root)
        dashboard = root / 'drafts/data-refresh.json'
        previous_view = json.dumps(dict(generation='c' * 32, ready=revision(root)))
        dashboard.write_text(previous_view)
        backup = publish_snapshot(root, self.work / 'backups', release=True)
        self.assertEqual(verify_snapshot(backup), list(before))
        with closing(sqlite3.connect(backup / 'ledger.sqlite3')) as db:
            self.assertEqual(db.execute('PRAGMA journal_mode').fetchone(), ('delete',))
        evidence = next(p for p in (root / 'Bills').rglob('*') if p.is_file())
        original = evidence.read_bytes()
        native = Settings(ledger=root, dashboard_data=self.work / 'views')
        change_name(native, 'Changed before rollback')
        evidence.write_bytes(b'changed during update')
        dashboard.write_text('{}')
        from types import SimpleNamespace
        updater = Updater(Namespace(), out=io.StringIO())
        ledger = Ledger(root)
        checkpoint = dict(commit=backup.name, snapshot=backup)
        with patch.object(updater, 'make'), patch.object(updater, 'sqlite_checks'):
            self.assertTrue(updater.rollback(SimpleNamespace(restore=lambda _: None),
                                             dict(commit='a' * 40, branch=None), ledger, checkpoint,
                                             dict(step='Checking the installation'), None, 'old', 'new', 'test failure'))
        restored = sqlite_identity(root)
        self.assertEqual(restored[::2], before[::2])
        self.assertNotEqual(restored[1], before[1])
        self.assertEqual(evidence.read_bytes(), original)
        self.assertEqual(dashboard.read_text(), previous_view)
        self.assertEqual(read_manifest(publish(root))['name'], read_manifest(root / '.format3/recovery')['name'])
        corrupt = backup / evidence.relative_to(root)
        corrupt.write_bytes(b'wrong bytes')
        with self.assertRaisesRegex(CandidateError, 'hashes differ'):
            verify_snapshot(backup)

    def test_sealed_checkpoint_fences_writers_and_restores_to_a_new_root(self):
        root = copy_fixture('empty', self.work / 'sealed')
        activate(root)
        backups = root / 'drafts' / 'backups'
        cli = [sys.executable, str(APPLICATION / 'scripts/ledger/format3_snapshot.py')]
        result = subprocess.check_output([*cli, 'publish-update', '--root', str(root),
                                          '--destination', str(backups)], text=True)
        backup = Path(result.strip())
        store = connect(root)
        versions, documents = store.snapshot()
        from store import read_json
        with self.assertRaisesRegex(ValueError, 'maintenance'):
            store.apply(*request_for(backup, versions))
        new = self.work / 'restored'
        subprocess.run([*cli, 'restore', '--root', str(backup), '--destination', str(new)],
                       capture_output=True, text=True, check=True)
        self.assertEqual(sqlite_identity(new)[::2], sqlite_identity(root)[::2])
        self.assertNotEqual(sqlite_identity(new)[1], sqlite_identity(root)[1])
        self.assertEqual(read_json(publish(new) / 'ledger.json'), documents['ledger.json'])

    def test_saved_payment_and_receipt_projection_replay_once(self):
        from drafts import Drafts
        from format3_server import finish_drafts
        from types import SimpleNamespace

        drafts = Drafts(self.work)
        draft = drafts.create('Fictional queued payment')
        operation = 'a' * 32
        draft.update(state='working', receipt_reading={'state': 'ready', 'operation_id': operation})
        drafts.put(draft)
        saved = {'entry_id': '1' * 16, 'sources': []}
        incarnation = '00000000-0000-4000-8000-000000000001'
        payment = dict(kind='draft', outcome='added', incarnation=incarnation, change_number=2)
        receipt = dict(kind='correction', receipt={'choice': 'keep'})
        rows = {draft['id']: [(payment, saved)], operation: [(receipt, saved)]}
        store = SimpleNamespace(receipts=lambda identity: rows.get(identity, []))
        finish_drafts(store, drafts)
        after = drafts.get(draft['id'])
        self.assertEqual(after['state'], 'added')
        self.assertEqual(after['result']['commit_id'], f'{incarnation}-{2:020}')
        self.assertEqual(after['receipt_reading']['state'], 'done')
        self.assertEqual(after['receipt_reading']['choice'], 'keep')
        finish_drafts(store, drafts)
        self.assertEqual(drafts.get(draft['id']), after)

    def test_server_starts_and_serves_committed_sqlite_even_without_live_repository(self):
        from app import create_app
        from fastapi.testclient import TestClient

        root = copy_fixture('asha', self.work / 'server')
        activate(root)
        settings = Settings(ledger=root, dashboard_data=self.work / 'views',
                            state_dir=self.work / 'state', dev=True)
        with TestClient(create_app(settings)) as client:
            app = client.app
            self.assertTrue(app.state.data_refresh.wait_idle(35))
            self.assertTrue(app.state.ledger_check.wait_idle(35))
            self.assertEqual(app.state.ledger_check.read()['outcome'], 'pass')
            self.assertEqual(client.get('/api/data-status').json()['ready'], revision(root))
            response = client.post('/api/settings/name', json={'name': 'Renamed from SQLite'})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(client.get('/api/settings').json()['name'], 'Renamed from SQLite')
            response = client.post('/api/retention/operations/' + 'e' * 32,
                                   json={'action': 'settings', 'limits': dict(delete_days=30, trash_days=30, saved_hours=168)})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(client.get('/api/settings/retention').json()['delete_days'], 30)
            self.assertEqual(client.post('/api/settings/default-currency', json={'currency': 'USD'}).status_code, 409)
            self.assertEqual(client.get('/api/review/weekly').status_code, 200)
            self.assertEqual(client.get('/api/statements').status_code, 200)
            self.assertTrue(app.state.data_refresh.wait_idle(35))
            self.assertTrue(app.state.ledger_check.wait_idle(35))
            self.assertEqual(client.get('/api/data-status').json()['ready'], revision(root))
            self.assertEqual(app.state.ledger_check.read()['commit'], revision(root))
            self.assertEqual(app.state.ledger_check.read()['outcome'], 'pass')
            row = records(publish(root))[-1]
            self.assertEqual((row['incarnation'], row['change_number']), sqlite_identity(root)[1:])
            self.assertNotIn('change_id', row)

    def test_time_limit_save_checks_expiry_at_sqlite_apply(self):
        from datetime import datetime, timedelta, timezone
        from drafts import Drafts
        from format3_server import set_time_limits
        from retention_service import Retention
        from unittest.mock import Mock

        root = copy_fixture('empty', self.work / 'limits')
        activate(root)
        before = revision(root)
        clock = datetime(2026, 11, 25, 12, tzinfo=timezone.utc)
        settings = Settings(ledger=root, state_dir=self.work / 'state')
        drafts = Drafts(root, clock=lambda: clock - timedelta(hours=12, seconds=-1))
        draft = drafts.create('Fictional saved work')
        service = Retention(settings, drafts, lambda: clock)
        store = connect(root)
        held = Mock(wraps=store)

        def release(*args, **kwargs):
            nonlocal clock
            clock += timedelta(seconds=2)
            return store.apply(*args, **kwargs)

        held.apply.side_effect = release
        with (patch('format3_server.write_store', return_value=held),
              self.assertRaisesRegex(ValueError, 'need format 3 Queue and Trash cleanup')):
            set_time_limits(settings, service, 'a' * 32,
                            dict(action='settings', limits=dict(delete_days=1, trash_days=7, saved_hours=12)))
        self.assertEqual(revision(root), before)
        self.assertEqual(drafts.get(draft['id']), draft)


if __name__ == '__main__':
    mode, point, path = sys.argv[1:]
    root = Path(path)
    if mode in ('publish', 'backup'):
        getattr(connect(root, callbacks=CrashHost(point)), mode)(root / point)
    else:
        kill_at(point, lambda fault: activate(root, rollback=mode == 'rollback', fault=fault))
