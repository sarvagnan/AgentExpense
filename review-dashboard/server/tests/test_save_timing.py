"""Save validation, working-copy commits, and startup recovery on disposable ledgers."""

from support import Fixture


class SaveTimingTests(Fixture):
    def test_hand_preview_rechecks_changed_validation_inputs_under_lock(self):
        from drafts import Drafts
        from ledger_lock import ledger_lock
        from store import dump
        from support import ready
        from transactions import ProposalError, Transaction

        drafts = Drafts(self.ledger)
        tx = Transaction(self.settings, drafts, drafts.create())
        form = ready(new=False)
        form["attachment-names"] = []
        preview = tx.prepared_add(form, person=True)
        with ledger_lock(self.ledger):
            self.assertIs(tx.prepared_add(form, person=True, consume=True), preview)
            tx.prepared_add(form, person=True)
        accounts = self.stored("data/accounts.json")
        accounts["accounts"]["Assets:Cash"]["currency"] = "USD"
        dump(self.ledger / "data/accounts.json", accounts)
        self.checkpoint("Change the fictional account's currency")
        with ledger_lock(self.ledger):
            with self.assertRaisesRegex(ProposalError, "needs the amount charged"):
                tx.prepared_add(form, person=True, consume=True)
