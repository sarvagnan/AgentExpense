"""The save seam on format 3, and the oracle comparing one request sequence on both formats.

Every test activates its own disposable ledger, so the module runs the same in both test modes."""
from contextlib import ExitStack, closing, redirect_stdout
from dataclasses import replace
from importlib.util import find_spec
import io
import json
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import threading
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from support import Fixture, entry, ledger_files, posting
from app import create_app
from audit import stamp
from ledger_lock import LedgerBusy
from ledger_writer import ACTIONS, LedgerWriter, Session, StoreBusy, activation_gate, revision
from store import FrozenFile, dump, read_json

# Every test here activates a format 3 ledger, which needs the optional Rust core.
needs_core = unittest.skipUnless(find_spec('agentexpense_core'), 'optional core wheel unavailable')


class WriterFixture(Fixture):
    def activate_any(self):
        """Activate this test's ledger in either test mode; later checkpoints seed through the writer."""
        if self.format3_files is not None:
            return
        from format3_activation import activate
        if self.jj('diff', '--summary'):
            self.checkpoint('Fixture setup before format 3 activation')
        with redirect_stdout(io.StringIO()):
            activate(self.ledger)
        self.format3_files = ledger_files(self.ledger)
        self.format3_leases = ExitStack()
        self.addCleanup(self.format3_leases.close)

    def file_evidence(self, identity, day, name):
        path = f'Bills/{day}/{name}'
        (self.ledger / path).parent.mkdir(parents=True, exist_ok=True)
        (self.ledger / path).write_bytes(f'Fictional receipt {identity}\n'.encode())
        rows = read_json(self.ledger / 'data/expenses/2026.json') if self.format3_files is None else []
        if self.format3_files is not None:
            self.freeze(0o644)
            rows = read_json(self.view / 'data/expenses/2026.json')
        rows.append(entry(identity, day, 'Fictional cafe', [posting('Expenses:Food', '100.00'), posting('Assets:Cash', '-100.00')],
                          evidence=[path]))
        if self.format3_files is None:
            dump(self.ledger / 'data/expenses/2026.json', rows)
        else:  # Raw JSON: after activation the root manifest is the marker, which lists no extensions.
            (self.ledger / 'data/expenses/2026.json').write_text(json.dumps(rows))

    def rename(self, session, name, operation, key):
        return session.plan(
            'setup', dict(action='change_name', name=name),
            lambda: dict(versions=session.versions('ledger'), documents=session.documents(),
                         setup=dict(change_id='', canonical_manifest=True)),
            lambda: dict(time=stamp(), actor='user', operation_id=operation, audit_id=secrets.token_hex(16)),
            key=key)


@needs_core
class LedgerWriterTests(WriterFixture):
    def test_replay_by_intake_key_and_refusal_of_another_request(self):
        self.activate_any()
        writer, operation = LedgerWriter(self.ledger), secrets.token_hex(16)
        with writer.session() as session:
            self.assertIsNone(session.prior(operation, 'first key'))
            saved = self.rename(session, 'River Ledger', operation, 'first key')()
        self.assertEqual(saved['commit_id'], revision(self.ledger))
        with writer.session() as session:
            self.assertEqual(session.prior(operation, 'first key'), saved)
            with self.assertRaisesRegex(ValueError, 'used for a different action'):
                session.prior(operation, 'another key')
            # The native recheck refuses the same operation with another key, with nothing written.
            with self.assertRaisesRegex(ValueError, 'different request'):
                self.rename(session, 'Other Ledger', operation, 'another key')()
        self.assertEqual(read_json(self.view / 'ledger.json')['name'], 'River Ledger')

    def test_imported_receipts_match_in_python_and_never_block_a_native_write(self):
        self.activate_any()
        with closing(sqlite3.connect(self.ledger / 'ledger.sqlite3')) as db, db:
            db.execute('INSERT INTO operation_receipts VALUES (?,?,?,?,?)', ('rule', 'a' * 32, None, None, '{"kept":true}'))
            db.execute('INSERT INTO operation_receipts VALUES (?,?,?,?,?)', ('retention', 'a' * 32, None, 'body digest', '{"limits":{}}'))
        writer = LedgerWriter(self.ledger)
        with writer.session() as session:
            self.assertEqual(session.prior('a' * 32, 'body digest'), {'limits': {}})
            with self.assertRaisesRegex(ValueError, 'used for a different action'):
                session.prior('a' * 32, 'another digest')
            # Two imported kinds and a null hash: Rust rechecks native rows only.
            saved = self.rename(session, 'River Ledger', 'a' * 32, 'native key')()
        with writer.session() as session:
            kinds = sorted(row['kind'] for row in session.store.receipts('a' * 32))
            self.assertEqual(kinds, ['format3', 'retention', 'rule'])
            self.assertEqual(session.saved('a' * 32, 'native key'), saved)

    def test_an_error_after_the_commit_finds_the_receipt(self):
        self.activate_any()
        from format3_store import Compatibility

        def fault(point):
            if point == 'committed':
                raise RuntimeError('Injected failure after the commit')
        with patch.object(Compatibility, 'fault', staticmethod(fault), create=True), \
                LedgerWriter(self.ledger).session() as session:
            saved = self.rename(session, 'River Ledger', secrets.token_hex(16), 'key')()
        self.assertEqual(saved['commit_id'], revision(self.ledger))
        self.assertEqual(read_json(self.view / 'ledger.json')['name'], 'River Ledger')

    def test_a_write_waits_for_an_export_holding_the_evidence_guard_without_the_gil(self):
        self.file_evidence('0000000000000a01', '2026-10-29', 'first.txt')
        self.activate_any()
        from format3_store import Compatibility, connect
        holding, release = threading.Event(), threading.Event()

        class Holding(Compatibility):
            @staticmethod
            def file_sha256(path):
                if not holding.is_set():
                    holding.set()
                    release.wait(20)
                return Compatibility.file_sha256(path)
        output = self.base / 'held-exports'
        output.mkdir()
        def export():
            store = connect(self.ledger, callbacks=Holding())
            try:
                store.publish(output)
            finally:
                del store  # The handle belongs to this thread.
        exporter = threading.Thread(target=export)
        exporter.start()
        self.assertTrue(holding.wait(20))
        # The timer needs the GIL while this thread's write waits for the guard inside Rust.
        threading.Timer(.4, release.set).start()
        self.file_evidence('0000000000000a02', '2026-10-30', 'second.txt')
        started = time.monotonic()
        self.checkpoint('File a copy while an export holds the evidence guard')
        waited = time.monotonic() - started
        exporter.join(20)
        self.assertGreater(waited, .3)
        self.assertLess(waited, 9)
        self.assertTrue((self.view / 'Bills/2026-10-30/second.txt').is_file())

    def test_busy_evidence_is_a_retryable_store_busy(self):
        self.activate_any()
        from agentexpense_core import EvidenceBusy

        class Busy:
            def apply_format3(self, *args):
                raise EvidenceBusy('Evidence files are busy.')
        with patch.object(Session, '_plan', return_value=(Busy(), secrets.token_hex(16))), \
                LedgerWriter(self.ledger).session() as session:
            save = self.rename(session, 'River Ledger', 'unused', 'key')
            with self.assertRaises(StoreBusy) as raised:
                save()
        self.assertIsInstance(raised.exception, LedgerBusy)

    def test_a_committed_save_survives_a_failing_revision_read_and_busy_evidence_after_the_commit(self):
        self.activate_any()
        from agentexpense_core import EvidenceBusy
        seen, planned = [], Session._plan

        class BusyAfterTheCommit:
            def __init__(self, plan):
                self.plan = plan

            def apply_format3(self, *args):
                self.plan.apply_format3(*args)
                raise EvidenceBusy('Evidence files are busy.')

        def plan_then_busy(*args):
            plan, operation = planned(*args)
            return BusyAfterTheCommit(plan), operation
        writer = LedgerWriter(self.ledger, post_commit=(lambda result, current: seen.append(current) or result,))
        with patch('ledger_writer.revision', side_effect=OSError('Fictional read failure')), writer.session() as session:
            saved = self.rename(session, 'River Ledger', secrets.token_hex(16), 'key')()
        with patch.object(Session, '_plan', plan_then_busy), writer.session() as session:
            busy = self.rename(session, 'Willow Ledger', secrets.token_hex(16), 'key')()
        self.assertEqual(seen, [saved['commit_id'], busy['commit_id']])
        self.assertEqual(busy['commit_id'], revision(self.ledger))
        self.assertEqual(read_json(self.view / 'ledger.json')['name'], 'Willow Ledger')

    def test_frozen_files_refuse_also_through_a_link_and_exports_pass(self):
        self.activate_any()
        self.freeze(0o644)  # The guard refuses before any file access.
        (self.ledger / 'extensions').mkdir(exist_ok=True)
        (self.ledger / 'extensions/fictional.json').write_text('{}')
        (self.ledger / 'Bills/alias.json').symlink_to(self.ledger / 'data/accounts.json')
        for path in ('ledger.json', 'data/accounts.json', 'extensions/fictional.json', 'Bills/alias.json'):
            with self.subTest(path=path), self.assertRaises(FrozenFile):
                read_json(self.ledger / path)
        from audit import records
        with self.assertRaises(FrozenFile):
            records(self.ledger)
        (self.ledger / 'Bills/plain.json').write_text('{"fictional": true}')
        (self.ledger / 'drafts').mkdir(exist_ok=True)
        (self.ledger / 'drafts/note.json').write_text('{"fictional": true}')
        for path in ('Bills/plain.json', 'drafts/note.json'):
            self.assertEqual(read_json(self.ledger / path), {'fictional': True})
        self.assertEqual(read_json(self.view / 'data/accounts.json')['commodities'], ['INR', 'USD'])
        self.assertEqual(records(self.view), [])

    def test_a_failing_post_commit_step_never_refuses_and_a_replay_keeps_its_own_commit(self):
        self.activate_any()
        seen = []

        def failing(result, current):
            seen.append(current)
            raise RuntimeError('Injected post-commit failure')
        writer, first = LedgerWriter(self.ledger, post_commit=(failing,)), secrets.token_hex(16)
        with writer.session() as session, self.assertLogs('ledger_writer', 'ERROR'):
            saved = self.rename(session, 'River Ledger', first, 'first key')()
        with writer.session() as session, self.assertLogs('ledger_writer', 'ERROR'):
            later = self.rename(session, 'Willow Ledger', secrets.token_hex(16), 'second key')()
        with writer.session() as session, self.assertLogs('ledger_writer', 'ERROR'):
            replayed = self.rename(session, 'River Ledger', first, 'first key')()
        self.assertEqual(replayed, saved)
        self.assertNotEqual(saved['commit_id'], later['commit_id'])
        self.assertEqual(seen, [saved['commit_id'], later['commit_id'], later['commit_id']])
        self.assertEqual(read_json(self.view / 'ledger.json')['name'], 'Willow Ledger')

    def test_the_add_hint_reads_the_committed_store(self):
        self.activate_any()
        with self.client(worker=False) as client:
            response = client.post('/api/add/interpret', json={'text': 'Fictional lunch 120 cash'})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()['kind'], 'expense')

    def test_a_same_name_rename_saves_nothing(self):
        self.activate_any()
        with self.client(worker=False) as client:
            first = client.post('/api/settings/name', json={'name': 'River Ledger'}).json()
            again = client.post('/api/settings/name', json={'name': '  River Ledger '})
            self.assertEqual(again.status_code, 200, again.text)
            self.assertEqual((again.json()['name'], again.json()['commit_id']), ('River Ledger', first['commit_id']))
            self.assertEqual(revision(self.ledger), first['commit_id'])
            self.assertTrue(client.app.state.data_refresh.wait_idle(60))

    def test_the_queue_review_read_keeps_its_revision_through_a_save_and_prune(self):
        self.activate_any()
        import review_followup
        from format3_store import pinned_export
        original = review_followup.queue

        def during(*args):
            with LedgerWriter(self.ledger).session() as session:
                self.rename(session, 'River Ledger', secrets.token_hex(16), 'key')()
            with pinned_export(self.ledger):
                pass  # Publishes the new revision and prunes every generation no reader holds.
            return original(*args)
        with self.client(worker=False) as client, patch.object(review_followup, 'queue', during):
            response = client.get('/api/drafts?include_review=true')
            self.assertEqual(response.status_code, 200, response.text)
            self.assertNotEqual(response.json()['review']['revision'], revision(self.ledger))
            self.assertTrue(client.app.state.data_refresh.wait_idle(60))

    def test_activation_waits_for_every_action(self):
        self.assertTrue(activation_gate())
        self.assertFalse(set(activation_gate()) & ACTIONS)

    def test_publication_installs_only_the_newest_request(self):
        """Preparation of save A is held while B saves or Retry runs; A then finishes or fails."""
        self.activate_any()
        with self.client(worker=False) as client:
            refresh = client.app.state.data_refresh
            self.assertTrue(refresh.wait_idle(60))
            original = refresh.snapshot
            for outcome in ('finishes', 'fails', 'retry', 'fails-retry'):
                with self.subTest(outcome=outcome):
                    entered, release, calls = threading.Event(), threading.Event(), []

                    def held(**options):
                        calls.append(options)
                        if len(calls) > 1:
                            return original(**options)
                        candidate = original(**options)
                        entered.set()
                        release.wait(30)
                        if outcome.startswith('fails'):
                            raise OSError('Fictional preparation failure')
                        return candidate
                    refresh.error = 'Earlier fictional failure'
                    with patch.object(refresh, 'snapshot', held):
                        older = client.post('/api/settings/name', json={'name': f'Older {outcome}'}).json()
                        self.assertTrue(entered.wait(30))
                        # The reply while preparation is held: saved, with data on its way.
                        self.assertEqual((older['data_stale'], older['data_pending']), (True, True))
                        if outcome.endswith('retry'):
                            self.assertEqual(client.post('/api/data-refresh').status_code, 200)
                            newest = older['commit_id']
                        else:
                            newest = client.post('/api/settings/name', json={'name': f'Newer {outcome}'}).json()['commit_id']
                        release.set()
                        self.assertTrue(refresh.wait_idle(60))
                    status = refresh.status()
                    self.assertEqual((status['ready'], status['refresh_error'], status['data_stale']), (newest, None, False))
                    self.assertEqual(len(calls), 2)
                    if outcome.endswith('retry'):
                        self.assertEqual(refresh.satisfied_force, refresh.force_version)

    def test_a_superseded_build_failure_stays_hidden_and_a_failed_status_write_still_builds(self):
        self.activate_any()
        with self.client(worker=False) as client:
            refresh = client.app.state.data_refresh
            self.assertTrue(refresh.wait_idle(60))
            builds, snapshots, building, release, seen = [], [], threading.Event(), threading.Event(), []
            runner, snapshot, write = refresh.runner, refresh.snapshot, refresh.write

            def failing_first(candidate):
                builds.append(candidate['commit'])
                if len(builds) == 1:
                    building.set()
                    release.wait(30)
                    raise OSError('Fictional build failure')
                runner(candidate)

            def held_until_the_older_build_fails(**options):
                snapshots.append(options)
                if len(snapshots) == 1:
                    release.set()
                    with refresh.condition:
                        refresh.condition.wait_for(lambda: not refresh.running, 30)
                    seen.append(refresh.status())
                return snapshot(**options)

            def write_fails_at_the_handoff():
                if snapshots and not seen[1:]:
                    seen.append('write')
                    raise OSError('Fictional status write failure')
                write()
            with patch.object(refresh, 'runner', failing_first):
                older = client.post('/api/settings/name', json={'name': 'Older Ledger'}).json()
                self.assertTrue(building.wait(30))
                with patch.object(refresh, 'snapshot', held_until_the_older_build_fails), \
                        patch.object(refresh, 'write', write_fails_at_the_handoff), self.assertLogs('data_refresh', 'ERROR'):
                    newer = client.post('/api/settings/name', json={'name': 'Newer Ledger'}).json()
                    self.assertTrue(refresh.wait_idle(60))
            self.assertEqual(builds, [older['commit_id'], newer['commit_id']])
            self.assertEqual((seen[0]['refresh_error'], seen[0]['updating']), (None, True))
            self.assertEqual(seen[1], 'write')
            status = refresh.status()
            self.assertEqual((status['ready'], status['refresh_error'], status['data_stale']), (newer['commit_id'], None, False))
            refresh.request(newer['commit_id'])  # Already fresh: nothing is scheduled.
            self.assertEqual((refresh.preparer, refresh.status()['data_stale']), (None, False))

    def test_a_failed_builder_start_is_retried_by_a_replay(self):
        self.activate_any()
        body = dict(action='settings', limits=dict(delete_days=30, trash_days=30, saved_hours=168))
        path, starts, start = '/api/retention/operations/' + secrets.token_hex(16), [], threading.Thread.start

        def first_builder_fails(thread):
            if thread.name == 'dashboard-data':
                starts.append(thread)
                if len(starts) == 1:
                    raise RuntimeError('Fictional thread start failure')
            return start(thread)
        with self.client(worker=False) as client:
            refresh = client.app.state.data_refresh
            self.assertTrue(refresh.wait_idle(60))
            with patch.object(threading.Thread, 'start', first_builder_fails):
                saved = client.post(path, json=body).json()
                self.assertTrue(refresh.wait_idle(60))
                self.assertEqual(refresh.status()['refresh_error'], 'Fictional thread start failure')
                replayed = client.post(path, json=body).json()
                self.assertEqual(replayed['commit_id'], saved['commit_id'])
                self.assertTrue(refresh.wait_idle(60))
            status = refresh.status()
            self.assertEqual((status['ready'], status['refresh_error'], status['data_stale']), (saved['commit_id'], None, False))
            self.assertEqual(len(starts), 2)

    def test_a_failed_build_rebuilds_when_its_revision_is_requested_during_cleanup(self):
        self.activate_any()
        with self.client(worker=False) as client:
            refresh = client.app.state.data_refresh
            self.assertTrue(refresh.wait_idle(60))
            builds, runner, cleanup = [], refresh.runner, refresh.cleanup

            def first_fails(candidate):
                builds.append(candidate['commit'])
                if len(builds) == 1:
                    raise OSError('Fictional build failure')
                runner(candidate)

            def request_again(candidate):
                cleanup(candidate)
                if len(builds) == 1 and candidate.get('commit') == builds[0]:
                    refresh.request(builds[0])  # The failed build still counts as running here.
                    with refresh.condition:  # Let the preparer decide before this build finishes.
                        refresh.condition.wait_for(lambda: refresh.preparer is None, 30)
            with patch.object(refresh, 'runner', first_fails), patch.object(refresh, 'cleanup', request_again):
                saved = client.post('/api/settings/name', json={'name': 'River Ledger'}).json()
                self.assertTrue(refresh.wait_idle(60))
            self.assertEqual(builds, [saved['commit_id']] * 2)
            status = refresh.status()
            self.assertEqual((status['ready'], status['refresh_error'], status['data_stale']), (saved['commit_id'], None, False))

    def test_teardown_right_after_a_save_stops_the_preparer_and_builder(self):
        """What close() guarantees; unused folders stay for the 10-minute prune, as in format 2."""
        self.activate_any()
        with self.client(worker=False) as client:
            refresh = client.app.state.data_refresh
            self.assertEqual(client.post('/api/settings/name', json={'name': 'River Ledger'}).status_code, 200)
            preparer = refresh.preparer
        self.assertTrue(refresh.closed)
        self.assertIsNone(refresh.preparer)
        self.assertFalse(preparer is not None and preparer.is_alive())
        self.assertFalse(refresh.thread is not None and refresh.thread.is_alive())
        self.assertFalse(refresh.running)

    def test_a_retried_time_limits_save_asks_again_to_publish(self):
        self.activate_any()
        from data_refresh import DataRefresh
        body = dict(action='settings', limits=dict(delete_days=30, trash_days=30, saved_hours=168))
        path, requests = '/api/retention/operations/' + secrets.token_hex(16), []
        original = DataRefresh.request

        def first_fails(refresh, revision, **options):
            requests.append(revision)
            if len(requests) == 1:
                raise RuntimeError('Fictional publication failure')
            return original(refresh, revision, **options)
        with self.client(worker=False) as client, patch.object(DataRefresh, 'request', first_fails):
            refresh = client.app.state.data_refresh
            self.assertTrue(refresh.wait_idle(60))
            with self.assertLogs('ledger_writer', 'ERROR'):
                saved = client.post(path, json=body)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertNotEqual(refresh.status()['ready'], saved.json()['commit_id'])
            replayed = client.post(path, json=body).json()
            self.assertEqual((replayed['replayed'], replayed['commit_id']), (True, saved.json()['commit_id']))
            self.assertTrue(refresh.wait_idle(60))
            self.assertEqual(refresh.status()['ready'], revision(self.ledger))


@needs_core
class Format3OracleTests(WriterFixture):
    """One request sequence on a format 2 ledger and on its activated twin: the same public results,
    documents, audit rows, save messages and Queue after a restart, apart from these representations."""
    # IDs, clock times, the jj or store revision and data publication state. Format 3 lists hand-change
    # history diagnostics from its activation cutover, so the Queue comparison leaves those items out.
    REPRESENTATION = {'id', 'time', 'audit_id', 'change_id', 'commit', 'commit_id', 'incarnation', 'change_number',
                      'operation_id', 'revision', 'data_stale', 'data_pending', 'refresh_error'}
    maxDiff = None
    HEX = re.compile(r'\b[0-9a-f]{32}\b')

    def strip(self, value):
        if isinstance(value, dict):
            return {key: self.strip(item) for key, item in value.items() if key not in self.REPRESENTATION}
        if isinstance(value, list):
            return [self.strip(item) for item in value]
        return self.HEX.sub('<operation>', value) if isinstance(value, str) else value

    def run_format(self, root, requests):
        settings = replace(self.settings, ledger=root, dashboard_data=root.parent / f'{root.name}-dashboard',
                           state_dir=root.parent / f'{root.name}-state')
        settings.dashboard_data.mkdir()
        with TestClient(create_app(settings, start_worker=False)) as client:
            responses = [[response.status_code, response.json()] for response in
                         (client.post(path, json=body) for path, body in requests)]
        with TestClient(create_app(settings, start_worker=False)) as client:  # Queue state after a restart
            after = {path: client.get(path).json() for path in ('/api/drafts?include_review=true', '/api/settings', '/api/settings/retention')}
        review = after['/api/drafts?include_review=true']['review']
        history = [item for item in review['items'] if item['kind'] == 'history-diagnostic']
        review.update(items=[item for item in review['items'] if item not in history], needs_you=review['needs_you'] - len(history))
        return self.strip(responses), self.strip(after)

    def effects(self, files, messages, baseline):
        documents = {path: data for path, data in files.items()
                     if path == 'ledger.json' or path.startswith('data/') and not path.startswith('data/additions/')}
        audit = [self.strip(json.loads(line)) for path, data in sorted(files.items()) if path.startswith('data/additions/')
                 for line in data.decode().splitlines()][baseline:]
        return documents, audit, [self.HEX.sub('<operation>', message) for message in messages]

    def test_rename_and_time_limits_match_on_both_formats(self):
        twin = self.base / 'format3-twin'
        if self.jj('diff', '--summary'):
            self.checkpoint('Fixture setup before the oracle')
        shutil.copytree(self.ledger, twin, symlinks=True)
        from format3_activation import activate
        with redirect_stdout(io.StringIO()):
            activate(twin)
        operation, limits = secrets.token_hex(16), dict(delete_days=30, trash_days=30, saved_hours=168)
        body = dict(action='settings', limits=limits, reason='Fictional "limits"', client_time='2026-11-07T10:00:00+05:30',
                    client_zone='Asia/Kolkata')
        requests = [('/api/settings/name', {'name': '  River Ledger  '}),
                    ('/api/retention/operations/' + operation, body),
                    ('/api/retention/operations/' + operation, body),
                    ('/api/retention/operations/' + operation, {**body, 'reason': 'Another fictional reason'})]
        audit_before = len(read_json_lines(self.ledger))
        old = self.run_format(self.ledger, requests)
        new = self.run_format(twin, requests)
        self.assertEqual(new, old)
        self.assertEqual([status for status, _ in old[0]], [200, 200, 200, 409])
        log = self.jj('log', '-r', 'main--..main', '--no-graph', '--reversed', '-T', 'description ++ "\\0"')
        format2 = self.effects(ledger_files(self.ledger), [m.strip() for m in log.split('\0') if m.strip()], audit_before)
        from format3_store import pinned_export
        with pinned_export(twin) as export:
            changes = json.loads((export / 'ledger-format3.json').read_bytes())['tables']['changes'][1:]
            format3 = self.effects(ledger_files(export), [change['message'].strip() for change in changes], audit_before)
        self.assertEqual(format3[0], format2[0])
        self.assertEqual(format3[1], format2[1])
        self.assertEqual(format3[2], format2[2])


def read_json_lines(root):
    return [line for path in sorted((root / 'data/additions').glob('*.jsonl')) for line in path.read_text().splitlines()]
