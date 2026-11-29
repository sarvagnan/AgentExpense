"""Select the pure planner before entering a checked format 2 write."""
from functools import partial
import logging
import os

log = logging.getLogger('write_commands')


class WriteRefusal(ValueError):
    def __init__(self, refusal):
        super().__init__(refusal['message'])
        self.code = refusal['code']
        self.details = refusal['details']


def planner():
    if os.environ.get('EXPENSES_CORE') == '0':
        return None
    try:
        from agentexpense_core import plan_write
    except ImportError:
        return None
    return plan_write


def plan_format2(family, command, snapshot, context, read_versions):
    """Return an apply callable or select the Python path while still read-only."""
    if (plan_write := planner()) is None:
        return None
    try:
        plan, refusal = plan_write(dict(family=family, command=command), snapshot(), context())
        if refusal and refusal['code'] == 'missing_facts':
            raise RuntimeError(refusal['message'])
    except Exception as error:
        log.warning('Rust write planning fell back to Python (%s)', type(error).__name__)
        return None
    if refusal:
        raise WriteRefusal(refusal)
    return partial(plan.apply_format2, read_versions)
