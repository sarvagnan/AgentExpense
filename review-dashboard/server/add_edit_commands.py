"""Project locked save inputs onto their Rust write commands."""

from write_format2 import plan_format2


def relative_documents(root, documents):
    return {str(path.relative_to(root)): value for path, value in documents.items()}


def copy_facts(root, copies):
    return [
        dict(upload=str(upload.relative_to(root)), target=str(target.relative_to(root)))
        for upload, target in copies
    ]


def plan_save(
    transaction, command, context, *, state=None, documents=dict, family="add_edit"
):
    root = transaction.root

    def dependencies(*, expected):
        pins = (transaction.inputs, transaction.upload_inputs)
        return {
            key: value
            for pin in pins
            if pin
            for key, value in (pin.expected if expected else pin.read()).items()
        }

    def snapshot():
        return dict(
            versions=dependencies(expected=True),
            documents=relative_documents(root, documents()),
            **{family: state() if state else None},
        )

    return plan_format2(
        family, command, snapshot, context, lambda _: dependencies(expected=False)
    )


def evidence_for(root, plan):
    copies, moves = [], []
    for intent in plan["evidence"]:
        if intent["action"] == "copy":
            copies.append((root / intent["upload"], root / intent["target"]))
        elif intent["action"] == "move":
            moves.append((root / intent["source"], root / intent["target"]))
    return copies, moves
