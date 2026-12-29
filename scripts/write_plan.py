"""Plan a write with the native core, and keep the inputs it was planned from."""

from collections.abc import Callable
import logging

log = logging.getLogger("write_commands")


class WriteRefusal(ValueError):
    def __init__(self, refusal):
        super().__init__(refusal["message"])
        self.code = refusal["code"]
        self.details = refusal["details"]


class NativePlanningError(ValueError):
    def __init__(self):
        super().__init__("This was not saved. You can try again.")


class WriteInputs:
    """Keep the original dependencies through planning and the write callback."""

    def __init__(self, read: Callable, *, expected=None):
        self.read = read
        self.expected = read() if expected is None else expected

    def check(self, message="The ledger changed before the write could be applied."):
        if self.read() != self.expected:
            from agentexpense_core import WriteConflict

            raise WriteConflict(message)


def make_plan(family, command, snapshot, context):
    """The native plan, not yet applied; a refusal raises WriteRefusal."""
    from agentexpense_core import EvidenceBusy, WriteConflict
    from ledger_lock import LedgerBusy, LedgerLockTimeout

    try:
        from agentexpense_core import plan_write

        plan, refusal = plan_write(
            dict(family=family, command=command), snapshot, context
        )
    except (EvidenceBusy, LedgerBusy, LedgerLockTimeout, WriteConflict):
        raise
    except Exception as error:
        log.error("Rust %s planning failed (%s)", family, type(error).__name__)
        raise NativePlanningError from None
    if refusal:
        if refusal["code"] == "missing_facts":
            log.error("Rust %s planning failed (missing_facts)", family)
            raise NativePlanningError
        raise WriteRefusal(refusal)
    return plan
