"""Project locked save inputs onto their Rust write commands."""
from write_commands import plan_format2, versions


def relative_documents(root, documents):
    return {str(path.relative_to(root)): value for path, value in documents.items()}


def copy_facts(root, copies):
    return [dict(upload=str(upload.relative_to(root)), target=str(target.relative_to(root)))
            for upload, target in copies]


def plan_save(transaction, command, context, *, state=None, documents=dict, uploads=(), family='add_edit'):
    root = transaction.root

    def dependencies(revision=None):
        expected = versions(root, revision)
        for path in uploads:
            try:
                info = path.lstat()
            except FileNotFoundError:
                expected[str(path.relative_to(root))] = 'missing'
            else:
                expected[str(path.relative_to(root))] = repr(
                    (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
        return expected

    def snapshot():
        return dict(versions=dependencies(transaction.baseline), documents=relative_documents(root, documents()),
                    **{family: state() if state else None})

    return plan_format2(family, command, snapshot, context, lambda _: dependencies())


def evidence_for(root, plan):
    copies, moves = [], []
    for intent in plan['evidence']:
        if intent['action'] == 'copy':
            copies.append((root / intent['upload'], root / intent['target']))
        elif intent['action'] == 'move':
            moves.append((root / intent['source'], root / intent['target']))
    return copies, moves
