"""Compare wire responses with and without the optional Rust reader."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from dataclasses import asdict, replace
from datetime import datetime, timezone
from importlib.util import find_spec
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from app import create_app
from audit import records
from ledger_lock import ledger_lock
from lookups import LookupStore
from review_lookup import ReviewLookup, probe_grant
from settings import APPLICATION, Settings
from store import entries, load


PERSONA_SENSITIVE = True
ASHA = APPLICATION / 'fixtures/ledgers/asha'
NOW = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)


@unittest.skipUnless(find_spec('agentexpense_core'), 'optional core wheel unavailable')
class CoreReadsTests(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)

    def copy(self, source, label=None):
        return shutil.copytree(source, self.work / (label or source.name), ignore=shutil.ignore_patterns('.lock', 'drafts'))

    def client(self, root):
        settings = Settings(ledger=root, state_dir=self.work/'state', dashboard_data=self.work/'dashboard',
                            dev=True, ledger_check=False)
        return TestClient(create_app(settings, start_worker=False, agent_clock=lambda: NOW))

    def mcp(self, root, enabled, options, calls):
        requests = ''.join(json.dumps(dict(id=i, method='tools/call', params=dict(name=name, arguments=args))) + '\n'
                           for i, (name, args) in enumerate(calls))
        process = subprocess.run([sys.executable, str(APPLICATION/'review-dashboard/server/lookup_server.py'),
                                  '--ledger', str(root), *options], input=requests.encode(),
                                 capture_output=True, check=True, env={**os.environ, 'EXPENSES_CORE': enabled})
        self.assertEqual(process.stderr, b'')
        self.assertTrue(all(not json.loads(line)['result']['isError'] for line in process.stdout.splitlines()))
        return process.stdout

    def test_fixture_http_and_mcp_response_bytes(self):
        for source in sorted(ASHA.parent.iterdir()):
            if not (source/'ledger.json').is_file():
                continue
            with self.subTest(persona=source.name):
                root = self.copy(source)
                documents = load(root)
                accounts = documents[root/'data/accounts.json']['accounts']
                actual = entries(documents)
                sample = [entry for entry in actual if entry.get('statement')][:1] + actual[:2]
                ids = list(dict.fromkeys([*(entry['id'] for entry in sample), '0'*16]))
                results = []
                for enabled in ('0', '1'):
                    with patch.dict(os.environ, EXPENSES_CORE=enabled), patch(
                            'rules_service.today', return_value=NOW.date().isoformat()), patch(
                            'store.secrets.token_hex', side_effect=lambda n: 'e'*(n*2)):
                        client = self.client(root)
                        responses = [client.get('/api/accounts/details', params={'account': account})
                                     for account, data in accounts.items() if data.get('currency')]
                        responses += [client.get('/api/accounts/details', params={'account': 'Expenses:Unknown'})]
                        responses += [client.get('/api/rules/from-entry/' + identity) for identity in ids]
                        results.append([(response.status_code, response.content) for response in responses])
                self.assertEqual(results[0], results[1])

                scope = ['--cutoff', actual[0]['date'], '--exclude', actual[0]['id']] if actual else []
                calls = [('list_accounts', {}), ('list_accounts', {'contains': 'cash', 'limit': -1})]
                self.assertEqual(self.mcp(root, '0', scope, calls), self.mcp(root, '1', scope, calls))
                pinned = self.copy(root, root.name + '-review')
                audit = records(pinned)
                grant = replace(probe_grant(pinned), lines=tuple(row['id'] for row in audit[:1]))
                config = self.work/'grant.json'
                config.write_text(json.dumps(dict(grant=asdict(grant), visuals={})))
                if actual:
                    calls += [('search_entries', {'query': actual[0]['description'], 'limit': 20}),
                              ('review_entry', {'entry_id': actual[0]['id']})]
                calls += [('review_entry', {'entry_id': '0'*16})]
                options = ['--review-grant', str(config)]
                reply = self.mcp(root, '1', options, calls)
                self.assertEqual(self.mcp(root, '0', options, calls), reply)
                if actual:
                    response = json.loads(reply.splitlines()[-2])['result']['content'][0]['text']
                    self.assertEqual(json.loads(response)['status'], 'available')
                if source == ASHA:
                    identity = audit[0]['entry_id']
                    year = pinned/'data/expenses/2026.json'
                    rows = json.loads(year.read_text())
                    next(row for row in rows if row['id'] == identity)['notes'] = ['Fictional note 🧾 ' * 1200]
                    year.write_text(json.dumps(rows, ensure_ascii=False))
                    call = ('review_entry', {'entry_id': identity})
                    first = self.mcp(root, '1', options, [call])
                    self.assertEqual(first, self.mcp(root, '0', options, [call]))
                    cursor = json.loads(json.loads(first)['result']['content'][0]['text'])['next']
                    self.assertTrue(cursor)
                    second = [('review_entry', {'entry_id': identity, 'cursor': cursor})]
                    self.assertEqual(self.mcp(root, '1', options, second), self.mcp(root, '0', options, second))
                    with patch.dict(os.environ, EXPENSES_CORE='1'):
                        lookup = LookupStore(root, review=ReviewLookup(root, grant))
                        self.assertIsInstance(lookup.call('review_entry', call[1], wire_id='0'), bytes)

    def test_shared_snapshot_and_fallback_wait_for_the_writer(self):
        from agentexpense_core import load_snapshot
        root = self.copy(ASHA)
        account = '/api/accounts/details?account=Assets:Cash'
        rule = '/api/rules/from-entry/0000000000000003'
        declarations = root/'data/accounts.json'
        with patch.dict(os.environ, EXPENSES_CORE='1'), patch('agentexpense_core.load_snapshot', wraps=load_snapshot) as build:
            client = self.client(root)
            with patch('currency_settings.account_details', side_effect=AssertionError('Python response')):
                self.assertEqual(client.get(account).status_code, 200)
            self.assertEqual(build.call_count, 1)
            with ThreadPoolExecutor() as pool:
                with ledger_lock(root):
                    with patch('rules_service.from_entry', side_effect=AssertionError('Python response')):
                        self.assertEqual(pool.submit(client.get, rule).result(timeout=5).status_code, 200)
                    with patch('currency_settings.account_details', side_effect=AssertionError('Python response')):
                        self.assertEqual(pool.submit(client.get, account).result(timeout=5).status_code, 200)
                    self.assertEqual(build.call_count, 1)
                    declarations.write_text(declarations.read_text().replace('"label": "Cash"', '"label": "Pocket cash"'))
                    started = Event()
                    def read():
                        started.set()
                        return client.get(account)
                    cold = pool.submit(read)
                    self.assertTrue(started.wait(5))
                    with self.assertRaises(TimeoutError):
                        cold.result(timeout=.05)
                self.assertEqual(cold.result(timeout=5).json()['label'], 'Pocket cash')
            self.assertEqual(build.call_count, 2)

        with patch.dict(os.environ, EXPENSES_CORE='1'), patch('agentexpense_core.load_snapshot', side_effect=ValueError('fixture refusal')):
            with self.assertLogs('core_reads', level='WARNING') as logged:
                fallback = self.client(root).get(account)
            self.assertEqual(len(logged.records), 1)
            self.assertNotIn('fixture refusal', logged.output[0])
        with patch.dict(os.environ, EXPENSES_CORE='0'):
            python = self.client(root).get(account)
        self.assertEqual((fallback.status_code, fallback.content), (python.status_code, python.content))

    def test_signature_change_during_native_load_falls_back_quietly(self):
        from store import store_signature
        for replacement in ('valid', 'unreadable by Rust', 'invalid manifest'):
            with self.subTest(replacement=replacement), patch.dict(os.environ, EXPENSES_CORE='1'):
                root = self.copy(ASHA, replacement)
                destination = root/('ledger.json' if replacement == 'invalid manifest' else 'data/accounts.json')
                staged = destination.with_suffix('.new')
                staged.write_text(destination.read_text().replace('"label": "Cash"', '"label": "Pocket cash"')
                                  if replacement == 'valid' else '{}')
                client = self.client(root)

                def signature(path):
                    value = store_signature(path)
                    if staged.exists():
                        staged.replace(destination)
                    return value

                with patch('store.store_signature', side_effect=signature), patch(
                        'currency_settings.account_details', return_value={'label': 'Python fallback'}) as fallback:
                    with self.assertNoLogs('core_reads', level='WARNING'):
                        response = client.get('/api/accounts/details?account=Assets:Cash')
                self.assertEqual(response.json(), {'label': 'Python fallback'})
                fallback.assert_called_once()

    def test_aliases_use_python_and_keep_the_scope_captured_before_a_save(self):
        root = self.copy(ASHA)
        with patch.dict(os.environ, EXPENSES_CORE='1'), patch('agentexpense_core.load_snapshot') as build:
            lookup = LookupStore(root)
            declarations = root/'data/accounts.json'
            declarations.write_text(declarations.read_text().replace('"label": "Cash"', '"label": "Pocket cash 🧾"'))
            call = {'contains': 'cash'}
            original = lookup.call('list_accounts', call, wire_id='1')
            latest = LookupStore(root).call('list_accounts', call, wire_id='1')
            review = LookupStore(root, review=ReviewLookup(root, probe_grant(root)))
            self.assertIn('Cash', [account.get('label') for account in original])
            self.assertIn('Pocket cash 🧾', [account.get('label') for account in latest])
            self.assertEqual(review.call('list_accounts', call, wire_id='1'), latest)
            build.assert_not_called()
            request = [('list_accounts', call)]
            self.assertEqual(self.mcp(root, '0', [], request), self.mcp(root, '1', [], request))
