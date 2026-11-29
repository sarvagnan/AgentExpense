"""Select the pure planner before entering a checked format 2 write."""
from functools import partial
from hashlib import sha256
import logging
import os

from store import read_json

log = logging.getLogger(__name__)


class WriteRefusal(ValueError):
    def __init__(self, refusal):
        super().__init__(refusal['message'])
        self.code = refusal['code']
        self.details = refusal['details']


def versions(root, revision=None):
    from transactions import working_copy

    revision = revision or working_copy(root)
    return {'working_copy': revision['commit'], 'main': revision['main'] or '',
            'ledger.json': sha256((root / 'ledger.json').read_bytes()).hexdigest()}


def plan_format2(family, command, snapshot, context, read_versions):
    """Return an apply callable or select the Python path while still read-only."""
    if os.environ.get('EXPENSES_CORE') == '0':
        return None
    try:
        from agentexpense_core import plan_write
    except ImportError:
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


def plan_settings(root, family, command, context, facts, *, revision=None):
    def snapshot():
        expected = versions(root, revision)
        manifest = read_json(root / 'ledger.json')
        return dict(versions=expected, documents={'ledger.json': manifest}, **{family: facts(manifest)})

    return plan_format2(family, command, snapshot, context, lambda _: versions(root))
