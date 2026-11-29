"""Select the pure planner before entering a checked format 2 write."""
from hashlib import sha256

from store import read_json
from write_plan import WriteRefusal, log, plan_format2


def versions(root, revision=None):
    from transactions import working_copy

    revision = revision or working_copy(root)
    return {'working_copy': revision['commit'], 'main': revision['main'] or '',
            'ledger.json': sha256((root / 'ledger.json').read_bytes()).hexdigest()}


def plan_settings(root, family, command, context, facts, *, revision=None):
    def snapshot():
        expected = versions(root, revision)
        manifest = read_json(root / 'ledger.json')
        return dict(versions=expected, documents={'ledger.json': manifest}, **{family: facts(manifest)})

    return plan_format2(family, command, snapshot, context, lambda _: versions(root))
