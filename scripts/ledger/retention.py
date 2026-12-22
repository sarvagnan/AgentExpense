"""Ledger time limits, and when each entry was added."""

# A week to act and recover; one day keeps unfinished work available overnight.
DEFAULTS = dict(delete_days=7, trash_days=7, saved_hours=24)


def limits(manifest):
    return {**DEFAULTS, **manifest.get("retention", {})}


class AdditionTimes:
    """When entries were added: `initial` holds IDs from setup or import, which stay protected,
    and `times` the store's times for entries without an audit line."""

    def __init__(self):
        self.initial: set[str] = set()
        self.times: dict[str, str] = {}

    def get(self, identity, lines):
        if identity in self.initial:
            return None
        added = next(
            (
                r["time"]
                for r in lines
                if r["kind"] == "draft"
                and r.get("outcome") == "added"
                and r.get("entry_id") == identity
            ),
            None,
        )
        return added or self.times.get(identity)
