"""Project locked save inputs onto their Rust write commands."""


def relative_documents(root, documents):
    return {str(path.relative_to(root)): value for path, value in documents.items()}


def copy_facts(root, copies):
    return [
        dict(upload=str(upload.relative_to(root)), target=str(target.relative_to(root)))
        for upload, target in copies
    ]
