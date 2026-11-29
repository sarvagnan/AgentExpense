"""W4 parity for retention settings, including affected-item confirmation."""
from datetime import timedelta
from functools import partial
from unittest.mock import patch

from write_parity import CLIENT, NOW, OPERATION, WriteParity, files
from draft_time import client_context
from drafts import Drafts
from retention_service import Retention

# An order different from the UI's tests that canonical manifest and audit
# encoding preserve the original order of the nested settings object.
LIMITS = dict(saved_hours=12, trash_days=1, delete_days=14)
CONFIRM = 'Confirm the items affected by these time limits before saving.'


class RetentionWriteParity(WriteParity):
    def setUp(self):
        super().setUp()
        drafts = Drafts(self.ledger, clock=lambda: NOW - timedelta(days=2))
        self.old_trash = drafts.create('Expired fictional item')
        self.old_trash.update(trashed_at=(NOW - timedelta(days=2)).isoformat(),
                              discarded_until=(NOW + timedelta(days=5)).isoformat())
        drafts.put(self.old_trash)
        self.saved = drafts.create('Expired saved work')

    def run_settings(self, settings, *, approve=False, token=None):
        service = Retention(settings, Drafts(settings.ledger, clock=lambda: NOW), lambda: NOW)
        body = dict(action='settings', limits=LIMITS, reason='Review "limits"\nnow', **CLIENT)
        if approve:
            preview = service.preview(LIMITS)
            self.assertEqual([item['id'] for item in preview['remove_now']], [self.old_trash['id']])
            self.assertEqual([item['id'] for item in preview['move_to_trash']], [self.saved['id']])
            body['confirmation_token'] = preview['confirmation_token']
        elif token:
            body['confirmation_token'] = token
        result = service.operate(OPERATION, body)
        if approve:
            self.assertEqual([item['id'] for item in service.listing()['items']], [self.saved['id']])
            self.assertTrue(service.operate(OPERATION, body)['replayed'])
        return result

    def test_confirm_time_limits_and_apply_only_approved_effects(self):
        with patch('retention_service.client_context', side_effect=partial(client_context, at=NOW)):
            observed = self.compare_write(lambda settings: self.run_settings(settings, approve=True))
        self.assertEqual(observed['result']['limits'], LIMITS)
        self.assertEqual(len(observed['messages']), 3)

    def test_missing_confirmation(self):
        observed = self.compare_write(self.run_settings, refusals={CONFIRM: 'confirmation_required'})
        self.assertEqual(observed['refusal'], ('confirmation_required', CONFIRM, None))
        self.assertEqual(observed['files'], files(self.ledger))

    def test_stale_confirmation(self):
        observed = self.compare_write(
            lambda settings: self.run_settings(settings, token='old-token'),
            refusals={CONFIRM: 'confirmation_required'})
        self.assertEqual(observed['refusal'], ('confirmation_required', CONFIRM, None))
        self.assertEqual(observed['files'], files(self.ledger))

    def test_apply_failure_does_not_retry_or_sweep(self):
        def run(settings):
            with patch('commit.verify', side_effect=ValueError('injected verification failure')) as verify:
                try:
                    return self.run_settings(settings, approve=True)
                finally:
                    self.assertEqual(verify.call_count, 1)

        observed = self.compare_write(run)
        self.assertIn('injected verification failure', observed['refusal'][1])
        self.assertEqual(observed['files'], files(self.ledger))
        self.assertEqual(observed['messages'], [])
