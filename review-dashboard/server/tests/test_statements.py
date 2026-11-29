"""Synthetic checked statement applications; no model or source writes."""
from collections import Counter
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import threading
import time
from unittest.mock import patch
from pypdf import PdfReader, PdfWriter
from support import Fixture, APPLICATION, ready, meta, entry as store_entry, posting
from statements import Statements, StatementTransaction
from statement_pdf import parse_text
from statement_fixtures import TEXT, statement_pdf, statement_answer
CARD = 'Liabilities:Plastic:Main'
from store import load, entries
from audit import records
from transactions import clean

class StatementTests(Fixture):
    def wait_statement(self, client, identity, states):
        sessions = client.app.state.statements
        with sessions.changed:
            reached = sessions.changed.wait_for(lambda: sessions.get(identity).get('state') in states, timeout=180)
            last = sessions.get(identity)
        self.assertTrue(reached, last)
        return client.get('/api/statements/' + identity).json()

    def test_two_cards_without_identifiers_stop_before_any_agent(self):
        from store import dump
        declarations=load(self.ledger)[self.ledger/'data/accounts.json']
        declarations['accounts'].update({name:meta(kind='card',currency='INR',statement=dict(reader='example-card-pdf')) for name in (CARD,'Borrowed:Travel')})
        dump(self.ledger/'data/accounts.json',declarations)
        sessions=Statements(self.settings)
        session=sessions.create(statement_pdf(),'Statement.pdf')
        with patch('agent.run') as run:
            with self.assertRaisesRegex(ValueError,'Set statement.identifier on the card accounts'):
                sessions.read(session)
            run.assert_not_called()

    def test_printed_identifier_selects_one_of_two_unconventional_cards(self):
        from store import dump
        declarations=load(self.ledger)[self.ledger/'data/accounts.json']
        declarations['accounts'].update({CARD:meta(kind='card',currency='INR',label='Travel',statement=dict(reader='example-card-pdf',identifier='5678')),
                                         'Borrowed:Other':meta(kind='card',currency='INR',label='Other',statement=dict(reader='example-card-pdf',identifier='1234')),
                                         'Equity:Opening Balances':{}})
        dump(self.ledger/'data/accounts.json',declarations)
        dump(self.ledger/'data/expenses/2026.json',[store_entry('a'*16,'2026-01-01','Opening',[posting(CARD,'0.00'),posting('Equity:Opening Balances','0.00')])])
        sessions=Statements(self.settings)
        session=sessions.create(statement_pdf(),'Statement.pdf')
        with patch('agent.run') as run:
            sessions.read(session)
            run.assert_not_called()
        result=sessions.get(session['id'])
        self.assertEqual(result['statement']['account'],CARD)
        self.assertEqual(result['statement']['accountLabel'],'Travel')
        self.assertEqual(result['state'],'found')

    def test_new_pending_foreign_row_preserves_currency_and_billed_cost(self):
        from store import dump
        from statements import fingerprint
        declarations=load(self.ledger)[self.ledger/'data/accounts.json']
        declarations['accounts'].update({CARD: meta(kind='card', currency='INR', label='Test Card', statement=dict(reader='example-card-pdf', identifier='5678')), 'Equity:Opening Balances': {}})
        dump(self.ledger/'data/accounts.json',declarations)
        dump(self.ledger/'data/expenses/2026.json',[store_entry('a'*16,'2026-09-01','Fixture card opening',[posting(CARD,'0.00'),posting('Equity:Opening Balances','0.00')])])
        self.checkpoint('Foreign row fixture baseline')
        sessions=Statements(self.settings)
        writer=PdfWriter();writer.add_blank_page(width=100,height=100);output=io.BytesIO();writer.write(output)
        s=sessions.create(output.getvalue(),'synthetic-statement.pdf')
        text=TEXT.replace('2026-01-01 to 2026-01-28', '2026-09-29 to 2026-10-28').replace('2026-01-02', '2026-10-01').replace('120.00', '900.00').replace('Credits: 30.00', 'Credits: 0.00').replace('Total due: 90.00', 'Total due: 900.00').replace('2.00 | USD', '10.00 | USD').split('2026-01-03 |')[0]
        statement=parse_text(text)
        statement.update(account=CARD, accountLabel='Test Card')
        row=statement['rows'][0]
        s.update(state='review',fingerprint=fingerprint(self.ledger),extraction='parser',statement=statement,plan=dict(items=[dict(row=row,rule='needs_you',entry_id=None,postings=None,needs_user=True,decision=dict(action='pending',account='Expenses:Uncategorized'))],counts=dict(needs_you=1)))
        sessions.put(s);sessions.queue_apply(s['id']);sessions.work(threading.Event())
        self.assertEqual(sessions.get(s['id'])['state'],'applied',sessions.get(s['id']).get('error'))
        added=next(e for e in entries(load(self.ledger)) if (e['statement'] or {}).get('serial')==row['serial'])
        self.assertEqual(added['status'],'pending');self.assertEqual(added['original-amount'],dict(amount='10.00',commodity='USD'))
        self.assertEqual(added['postings'][0],posting('Expenses:Uncategorized','10.00','USD',cost=dict(amount='900.00',commodity='INR',per='total')))
        self.assertEqual(added['postings'][1]['amount'],'-900.00')
        self.assertTrue(clean(self.ledger))

    def test_agent_statement_answer_preserves_file_for_handover(self):
        writer=PdfWriter();writer.add_blank_page(width=100,height=100);output=io.BytesIO();writer.write(output)
        answer=ready();answer.update(status='not_expense',entry=None,explanation='This is a card statement, not one expense.')
        self.set_answers(answer)
        with self.client() as client:
            identity=self.create(client,'Unclear scanned document',upload=False)
            r=client.post(f'/api/drafts/{identity}/files',files={'files':('scan.pdf',output.getvalue(),'application/pdf')})
            self.assertEqual(r.status_code,201)
            self.save(client,identity);draft=self.wait(client,identity,'added')
            self.assertEqual(len(self.calls()),1);self.assertTrue(draft['statement_file'])
            self.assertTrue((client.app.state.drafts.folder(identity)/'files').is_dir())
            response=client.post(f'/api/drafts/{identity}/statements')
            self.assertEqual(response.status_code,201,response.text)
            self.assertEqual(response.json()['handover_draft'],identity)
            self.assertEqual(client.get(f'/api/drafts/{identity}').json()['handover_session'],response.json()['id'])
            self.assertEqual(json.loads((self.ledger/'data/expenses/2026.json').read_text()),[])


    def setup_card(self):
        from store import dump
        declarations=load(self.ledger)[self.ledger/'data/accounts.json']
        declarations['accounts'].update({CARD: meta(kind='card', currency='INR', label='Test Card', statement=dict(reader='example-card-pdf', identifier='5678')), 'Assets:Bank:Savings Account': meta(kind='bank', currency='INR'), 'Equity:Opening Balances': {}})
        dump(self.ledger/'data/accounts.json', declarations)
        dump(self.ledger/'data/expenses/2026.json', [store_entry('a'*16, '2026-01-01', 'Example opening', [posting(CARD,'0.00'),posting('Equity:Opening Balances','0.00')])])
        self.checkpoint('Example card baseline')

    def queue_card(self, sessions):
        pdf = statement_pdf()
        session = sessions.create(pdf, 'Example.pdf')
        identity = session['id']
        sessions.read(session)
        sessions.decide(identity, 'EX-001', dict(action='account', account='Expenses:Food'))
        sessions.decide(identity, 'EX-002', dict(action='account', account='Assets:Bank:Savings Account'))
        sessions.queue_apply(identity)
        return identity, pdf

    def test_card_apply_receipt_survives_journal_cleanup_failure(self):
        self.setup_card()
        before = self.jj('log', '-r', 'main', '--no-graph', '-T', 'commit_id')
        with self.client(worker=False) as client:
            sessions = client.app.state.statements
            identity, pdf = self.queue_card(sessions)
            folder = sessions.folder(identity)
            journal = folder / 'transaction.json'
            filed_pdf = (folder / 'read.pdf').read_bytes()
            unlink = Path.unlink

            def fail_cleanup(path, *args, **kwargs):
                if path == journal and sessions.get(identity).get('committed_result'):
                    raise OSError('Injected statement journal cleanup failure')
                return unlink(path, *args, **kwargs)

            with patch.object(Path, 'unlink', fail_cleanup):
                sessions.work(threading.Event())
                commit = self.jj('log', '-r', 'main', '--no-graph', '-T', 'commit_id')
                self.assertNotEqual(commit, before)
                saved = sessions.get(identity)
                self.assertEqual(saved['state'], 'applied', saved.get('error'))
                self.assertEqual(saved['result']['commit_id'], commit)
                evidence = self.ledger / saved['result']['source']
                self.assertEqual(evidence.read_bytes(), filed_pdf)
                with patch('statements.datetime', wraps=datetime) as clock:
                    clock.now.return_value = datetime.now(timezone.utc) + timedelta(hours=25)
                    sessions.purge()
                self.assertEqual((folder / 'original.pdf').read_bytes(), pdf)
                self.assertEqual((folder / 'read.pdf').read_bytes(), filed_pdf)
                self.assertTrue(journal.exists())

            client.app.state.worker.cleanup_saved_journals()
            self.assertFalse(journal.exists())
            self.assertFalse((folder / 'original.pdf').exists())
            self.assertFalse((folder / 'read.pdf').exists())
            self.assertEqual(evidence.read_bytes(), filed_pdf)
            self.assertEqual(self.jj('log', '-r', 'main', '--no-graph', '-T', 'commit_id'), commit)
            self.assertEqual([r['id'] for r in records(self.ledger)], [saved['result']['audit_id']])
            data = client.app.state.data_refresh
            self.assertTrue(data.wait_idle(30))
            self.assertFalse(data.status()['data_stale'])

    def test_card_apply_stages_new_rows_without_invoking_the_add_planner(self):
        try:
            import agentexpense_core
        except ModuleNotFoundError:
            if os.environ.get('AGENTEXPENSE_REQUIRE_CORE') == '1':
                raise
            self.skipTest('Rust wheel is missing')

        self.setup_card()
        sessions = Statements(self.settings)
        identity, _ = self.queue_card(sessions)
        planner = agentexpense_core.plan_write
        staged = []

        def fault(command, *args):
            if command['family'] == 'add_edit':
                staged.append(command)
                raise RuntimeError('injected staged-entry planner fault')
            return planner(command, *args)

        with (patch.dict(os.environ, EXPENSES_CORE='1'),
              patch.object(agentexpense_core, 'plan_write', side_effect=fault),
              patch('transactions._refresh', side_effect=lambda _, result: result)):
            sessions.work(threading.Event())
        saved = sessions.get(identity)
        self.assertEqual(saved['state'], 'applied', saved.get('error'))
        self.assertEqual(len(records(self.ledger)[-1]['entry_ids']), 2)
        self.assertEqual(staged, [])

    def test_card_apply_receipt_write_failure_rolls_back_and_can_retry(self):
        self.setup_card()
        sessions = Statements(self.settings)
        identity, pdf = self.queue_card(sessions)
        before = self.bytes()
        main = self.jj('log', '-r', 'main', '--no-graph', '-T', 'commit_id')
        put = sessions.put

        def fail_receipt(session, **kwargs):
            if session.get('committed_result') and session['state'] == 'applying':
                raise OSError('Injected statement receipt write failure')
            return put(session, **kwargs)

        with patch.object(sessions, 'put', fail_receipt):
            sessions.work(threading.Event())
        saved = sessions.get(identity)
        self.assertEqual(saved['state'], 'failed')
        self.assertIn('Injected statement receipt write failure', saved['error'])
        self.assertNotIn('committed_result', saved)
        self.assertEqual(self.jj('log', '-r', 'main', '--no-graph', '-T', 'commit_id'), main)
        self.assertEqual(self.bytes(), before)
        self.assertTrue(clean(self.ledger))
        self.assertEqual((sessions.folder(identity) / 'original.pdf').read_bytes(), pdf)
        self.assertFalse((sessions.folder(identity) / 'transaction.json').exists())

        sessions.queue_apply(identity)
        sessions.work(threading.Event())
        saved = sessions.get(identity)
        self.assertEqual(saved['state'], 'applied', saved.get('error'))
        self.assertEqual(saved['result']['commit_id'], self.jj('log', '-r', 'main', '--no-graph', '-T', 'commit_id'))
        self.assertEqual([r['id'] for r in records(self.ledger)], [saved['result']['audit_id']])

    def test_locked_example_pdf_is_checked_decided_filed_and_audited(self):
        self.setup_card()
        sessions=Statements(self.settings)
        pdf=statement_pdf(password='invented-test-password')
        s=sessions.create(pdf, 'CardStatement-2026-01-28.pdf')
        self.assertEqual(s['state'], 'locked')
        with self.assertRaisesRegex(ValueError, 'password'):
            sessions.unlock(s['id'], 'incorrect')
        s=sessions.unlock(s['id'], 'invented-test-password')
        with patch('agent.run') as run:
            sessions.read(s)
            run.assert_not_called()
        s=sessions.get(s['id'])
        self.assertEqual(s['state'], 'found', s.get('error'))
        self.assertTrue(all(c['ok'] for c in s['checks']))
        expected = {**parse_text(TEXT), 'currency':'INR', 'account':CARD, 'accountLabel':'Test Card', 'reader':'example-card-pdf', 'readerName':'Example card PDF', 'readerPersonal':False, 'declaredChecks':['printed_totals']}
        for line, row in enumerate(expected['rows'], 12):
            row['citation'] = dict(page=1, line=line)
        self.assertEqual(s['statement'], expected)
        sessions.decide(s['id'], 'EX-001', dict(action='account', account='Expenses:Food'))
        sessions.decide(s['id'], 'EX-002', dict(action='account', account='Assets:Bank:Savings Account'))
        sessions.queue_apply(s['id']);sessions.work(threading.Event())
        s=sessions.get(s['id'])
        self.assertEqual(s['state'], 'applied', s.get('error'))
        self.assertTrue((self.ledger/s['result']['source']).exists())
        docs=load(self.ledger)
        self.assertEqual(docs[self.ledger/'data/card-statements.json'][0]['account'], CARD)
        self.assertEqual(len([e for e in entries(docs) if (e['statement'] or {}).get('end')=='2026-01-28']), 2)
        from reconcile_statement import reconciliation_path
        self.assertTrue(reconciliation_path(self.ledger,'2026-01-28',CARD,{'label':'Test Card'}).exists())
        self.assertEqual(records(self.ledger)[0]['kind'], 'statement')
        self.assertIn('Reconcile Test Card statement', self.jj('log', '-r', '@-', '--no-graph', '-T', 'description'))
        self.assertNotIn('invented-test-password', json.dumps(s))
        self.assertTrue(clean(self.ledger))

    def test_totals_failure_cannot_reach_reconciliation_rules(self):
        from store import dump
        declarations=load(self.ledger)[self.ledger/'data/accounts.json']
        declarations['accounts'][CARD] = meta(kind='card',currency='INR',statement=dict(reader='example-card-pdf',identifier='5678'))
        dump(self.ledger/'data/accounts.json',declarations)
        sessions=Statements(self.settings)
        s=sessions.create(statement_pdf(TEXT.replace('Purchases: 120.00','Purchases: 121.00')), 'CardStatement-2026-01-28.pdf')
        answer=statement_answer();answer['purchases']='121.00'
        with patch('agent.run', return_value=(answer, dict(model='fake',effort='offline'))) as agent, patch('statements.plan') as rules:
            sessions.read(s)
            self.assertEqual(sessions.get(s['id'])['state'],'couldnt_read')
            self.assertIn("The printed totals don't add up, so nothing was saved",sessions.get(s['id'])['error'])
            agent.assert_not_called()
            rules.assert_not_called()
        self.assertEqual(load(self.ledger)[self.ledger/'data/expenses/2026.json'], [])
