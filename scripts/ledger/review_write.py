"""Project locked review inputs to the shared checked format 2 adapter."""
from hashlib import sha256
import json
from pathlib import Path
import subprocess

from audit_changes import require_repository
from write_commands import plan_format2


def audit_key(row):
    return {key: row[key] for key in ('id', 'time')}


def versions(root):
    require_repository(root)
    template = ('json({"working" => current_working_copy, "commit" => commit_id, '
                '"bookmarks" => local_bookmarks.map(|b| b.name())}) ++ "\\n"')
    output = subprocess.check_output([
        'jj', '--config', 'snapshot.max-new-file-size=0', '-R', str(root), 'log', '-r',
        '(@ | present(main))', '--no-graph', '-T', template,
    ], cwd=root, text=True, stderr=subprocess.PIPE)
    rows = [json.loads(line) for line in output.splitlines()]
    working, = (row['commit'] for row in rows if row['working'])
    bookmarks = [row['commit'] for row in rows if 'main' in row['bookmarks']]
    return {'working_copy': working, 'main': bookmarks[0] if len(bookmarks) == 1 else '',
            'ledger.json': sha256((root / 'ledger.json').read_bytes()).hexdigest()}


def plan_review(root, command, *, key=None, state=None, documents=None, operation='', actor='reviewer'):
    root = Path(root).resolve()
    return plan_format2(
        'review', command,
        lambda: dict(versions=versions(root), documents=documents or {}, review=state() if state else {}),
        lambda: dict(time=key['time'] if key else '', audit_id=key['id'] if key else '',
                     actor=actor, operation_id=operation),
        lambda _: versions(root))
