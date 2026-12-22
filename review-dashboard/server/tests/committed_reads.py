"""The retention service with the reads the app's routes make."""

from format3_store import pinned_export
from read_cache import committed_inputs
from retention_service import Retention, history_from_origins, limits
from store import entries


class CommittedReads(Retention):
    """The service with the reads the app's routes make, for a test with its own clock."""

    def committed(self):
        root = self.settings.ledger
        _, documents, lines, _, origins = committed_inputs(
            root, audit=True, entry_origins=True
        )
        return dict(
            documents=documents,
            lines=lines,
            history=history_from_origins(root, origins),
            before=limits(documents[root / "ledger.json"]),
        )

    def committed_status(self, entry_id):
        inputs = self.committed()
        entry = next(e for e in entries(inputs["documents"]) if e["id"] == entry_id)
        with pinned_export(self.settings.ledger) as evidence:
            return self.entry_status(entry=entry, evidence_root=evidence, **inputs)

    def committed_preview(self, values):
        return self.preview(values, **self.committed())

    def committed_listing(self):
        inputs = self.committed()
        return self.listing(documents=inputs["documents"], settings=inputs["before"])
