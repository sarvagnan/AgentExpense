"""W6 parity through the existing settings transaction."""
import json
import os
from unittest.mock import patch

from write_parity import WriteParity, files
from currency_settings import SettingsRecords, update_name
from ledger_lock import ledger_lock
from transactions import Transaction
from write_commands import versions


class NameWriteParity(WriteParity):
    def test_name_and_audit_bytes(self):
        observed = self.compare_write(lambda settings: update_name(settings, '  Île Ledger  '))
        self.assertEqual(observed['result']['name'], 'Île Ledger')
        self.assertTrue(observed['messages'][0].startswith('Change ledger name\n\nDraft: '))
        self.assertEqual(len(observed['audit']), 1)

    def test_same_name_is_an_audit_only_change(self):
        observed = self.compare_write(lambda settings: update_name(settings, 'Offline fixture'))
        row = json.loads(next(iter(observed['audit'].values())))
        self.assertEqual(row['paths'], [])

    def test_name_input_refusal(self):
        observed = self.compare_write(lambda settings: update_name(settings, 'One\nTwo'), plans=0)
        self.assertEqual(observed['refusal'], ('ValueError', 'Enter a name on one line', None))
        self.assertEqual(observed['messages'], [])

    def test_fault_after_audit_append_rolls_back(self):
        def run(settings):
            with patch('commit.verify', side_effect=ValueError('injected verification failure')):
                return update_name(settings, 'River Ledger')

        observed = self.compare_write(run)
        self.assertIn('injected verification failure', observed['refusal'][1])
        self.assertEqual(observed['files'], files(self.ledger))
        self.assertEqual(observed['messages'], [])

    def test_recovery_after_interruption_uses_the_same_before_images(self):
        def run(settings):
            with (
                patch('commit.verify', side_effect=ValueError('injected verification failure')),
                patch.object(Transaction, 'rollback', side_effect=RuntimeError('interrupted before rollback')),
            ):
                return update_name(settings, 'River Ledger')

        def recover(settings):
            store = SettingsRecords(settings.ledger)
            journal, = store.root.glob('*/transaction.json')
            row = json.loads((journal.parent / 'record.json').read_text())
            self.assertNotEqual(files(settings.ledger), files(self.ledger))
            with ledger_lock(settings.ledger):
                self.assertIsNone(Transaction(settings, store, row).recover())

        observed = self.compare_write(run, recover=recover)
        self.assertEqual(observed['files'], files(self.ledger))
        self.assertEqual(observed['messages'], [])

    def test_native_failure_falls_back_before_apply(self):
        with patch.dict(os.environ, EXPENSES_CORE='1'), patch.object(self.core, 'plan_write', side_effect=RuntimeError('planner unavailable')), self.assertLogs('write_commands', 'WARNING'):
            result = update_name(self.settings, 'River Ledger')
        self.assertEqual(result['name'], 'River Ledger')

    def test_dependency_change_refuses_before_the_commit_callback(self):
        before = files(self.ledger)

        def changed(root, revision=None):
            current = versions(root, revision)
            if revision is None:
                current['working_copy'] = 'another revision'
            return current

        with (
            patch.dict(os.environ, EXPENSES_CORE='1'),
            patch('write_commands.versions', side_effect=changed),
            patch('currency_settings.commit_settings') as persist,
            self.assertRaisesRegex(self.core.WriteConflict, 'changed before the write'),
        ):
            update_name(self.settings, 'River Ledger')
        persist.assert_not_called()
        self.assertEqual(files(self.ledger), before)
