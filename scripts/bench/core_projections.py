"""Python reference for the snapshot in the format 2 benchmark and parity tests."""

from store import entries, load


class PythonProjections:
    def __init__(self, root):
        self.documents = load(root)
        self.rules = self.documents[root / "data/forecast.json"]

    def entries(self):
        return entries(self.documents)

    def entry(self, identity):
        return next(
            (entry for entry in self.entries() if entry["id"] == identity), None
        )
