"""Instance-scoped read-only lookups shared by MCP and direct API adapters."""

import json
import re
from datetime import date, timedelta
from functools import cached_property
from pathlib import Path
from ledger_manifest import read_manifest, old_ledger_path, require_live

TOKEN_RE = re.compile(r"[a-z0-9]{2,}")


def read(path):
    """A store document, refused when it is a frozen format 3 root file."""
    require_live(path)
    return json.loads(path.read_text())


class LookupStore:
    def __init__(
        self,
        ledger,
        old=None,
        cutoff="9999-12-31",
        exclude=(),
        *,
        review=None,
        resolve_history=True,
        records=False,
    ):
        self.review = review
        # Fix in words names saved records: give their IDs, whole notes and longer lists.
        self.records, self.most = records, 100 if records else 20
        self.ledger = review.ledger if review else ledger
        self.manifest = read_manifest(self.ledger)
        # A path given here is already resolved; an export can't resolve one relative to the ledger.
        self.old_path = (
            old if review or old or not resolve_history else old_ledger_path(ledger)
        )
        self.cutoff, self.excluded = cutoff, tuple(exclude)
        _ = self.ACCOUNTS  # Capture the scope at construction.
        self.AGENT_FIELDS = self.agent_fields()
        try:
            self.OLD = self.old_path.read_text().splitlines() if self.old_path else []
        except OSError:
            self.old_path, self.OLD = None, []
        self.tools = {
            "search_entries": (
                self.search_entries,
                "Search store entries by words: merchant, item, person, account words, order id or amount. Best matches first.",
                {"query": {"type": "string"}, "limit": {"type": "integer"}},
                ["query"],
            ),
            "entries_near": (
                self.entries_near,
                "Store entries within some days of a date, optionally only those with a posting of this amount. Use it to check for duplicates.",
                {
                    "day": {"type": "string", "description": "YYYY-MM-DD"},
                    "amount": {"type": "string"},
                    "days": {"type": "integer"},
                },
                ["day"],
            ),
            "list_accounts": (
                self.list_accounts,
                "Declared ledger accounts, optionally only those containing some text.",
                {"contains": {"type": "string"}, "limit": {"type": "integer"}},
                [],
            ),
            "search_old_ledger": (
                self.search_old_ledger,
                "Search the user's older hand-kept ledger for lines containing all the words; returns each hit with nearby lines.",
                {"query": {"type": "string"}, "limit": {"type": "integer"}},
                ["query"],
            ),
        }

        if not self.old_path:
            del self.tools["search_old_ledger"]
        if review:
            self.tools.update(review.registry())

    @cached_property
    def ALL(self):
        return [
            e
            for f in sorted((self.ledger / "data/expenses").glob("*.json"))
            for e in read(f)
        ]

    @cached_property
    def VISIBLE(self):
        if self.cutoff == "9999-12-31" and not self.excluded:
            return self.ALL
        excluded = set(self.excluded)
        cutoff = self.cutoff
        return [e for e in self.ALL if e["date"] <= cutoff and e["id"] not in excluded]

    @cached_property
    def DECLARED(self):
        return read(self.ledger / "data/accounts.json")["accounts"]

    @cached_property
    def ACCOUNTS(self):
        if self.cutoff == "9999-12-31" and not self.excluded:
            return list(self.DECLARED)
        used = set()
        visible = set()
        excluded = set(self.excluded)
        cutoff = self.cutoff
        for e in self.ALL:
            is_vis = e["date"] <= cutoff and e["id"] not in excluded
            for p in e["postings"]:
                acc = p["account"]
                used.add(acc)
                if is_vis:
                    visible.add(acc)
        for rule in read(self.ledger / "data/forecast.json"):
            visible.update(p["account"] for p in rule.get("postings", []))
        return [a for a in self.DECLARED if a in visible or a not in used]

    def agent_fields(self):
        """The agent's fields of each extension ledger.json asks for (lookups show only those)."""
        result = {}
        for name, settings in (self.manifest.get("extensions") or {}).items():
            if not settings.get("ask"):
                continue
            built_in = (
                Path(__file__).resolve().parents[2] / "extensions" / f"{name}.json"
            )
            path = (
                built_in
                if built_in.is_file() and name == "fuel"
                else self.ledger / "extensions" / f"{name}.json"
            )
            require_live(path)
            try:
                fields = json.loads(path.read_text())["fields"]
            except (OSError, ValueError, KeyError):
                continue
            result[name] = [
                key
                for key, field in fields.items()
                if field.get("filled-by") == "agent"
            ]
        return result

    def posting_text(self, p):
        text = (
            f"{p['account']}  {p.get('amount', '')} {p.get('commodity', '')}".rstrip()
        )
        if p.get("cost"):
            text += f" @@ {p['cost']['amount']} {p['cost']['commodity']}"
        return text

    def compact(self, e):
        out = {
            "date": e["date"],
            "status": e["status"],
            "description": e["description"],
            "postings": [self.posting_text(p) for p in e["postings"]],
        }
        if self.review or self.records:
            out["id"] = e["id"]
        for k in ("references", "classification", "original-amount"):
            if e.get(k) is not None:
                out[k] = e[k]
        extensions = {}
        for name, fields in self.AGENT_FIELDS.items():
            group = (e.get("extensions") or {}).get(name) or {}
            values = {key: group[key] for key in fields if group.get(key) is not None}
            if values:
                extensions[name] = values
        if extensions:
            out["extensions"] = extensions
        if e.get("notes"):
            out["notes"] = (
                e["notes"] if self.records else [n[:200] for n in e["notes"][:6]]
            )
        return out

    def tokens(self, text):
        return set(TOKEN_RE.findall(text.lower()))

    def haystack(self, e):
        references = e.get("references") or {}
        parts = [
            e["description"],
            e.get("classification") or "",
            references.get("reference") or "",
            *references.get("order-id", []),
            *e.get("notes", []),
            *(p["account"] for p in e["postings"]),
            *(p.get("amount", "") for p in e["postings"]),
        ]
        return self.tokens(" ".join(parts))

    @cached_property
    def _search_index(self):
        index = {}
        for idx, entry in enumerate(self.VISIBLE):
            for tok in self.haystack(entry):
                bucket = index.get(tok)
                if bucket is None:
                    index[tok] = [idx]
                else:
                    bucket.append(idx)
        return index

    def search_entries(self, query, limit=8, *, candidates=None):
        wanted = self.tokens(query)
        if candidates is None:
            if not wanted:
                return []
            index = self._search_index
            counts = {}
            for tok in wanted:
                for idx in index.get(tok, ()):
                    counts[idx] = counts.get(idx, 0) + 1
            visible = self.VISIBLE
            hits = sorted(
                counts.items(),
                key=lambda pair: (pair[1], visible[pair[0]]["date"], -pair[0]),
                reverse=True,
            )
            if limit is not None:
                hits = hits[: min(int(limit), self.most)]
            return [self.compact(visible[idx]) for idx, _ in hits]
        scored = [(len(wanted & self.haystack(e)), e["date"], e) for e in candidates]
        hits = sorted(
            scored,
            key=lambda s: (s[0], s[1]),
            reverse=True,
        )
        if limit is not None:
            hits = hits[: min(int(limit), self.most)]
        return [self.compact(e) for _, _, e in hits]

    def entries_near(self, day, amount=None, days=3):
        centre = date.fromisoformat(day)
        lo, hi = (
            (centre - timedelta(days=int(days))).isoformat(),
            (centre + timedelta(days=int(days))).isoformat(),
        )
        hits = [e for e in self.VISIBLE if lo <= e["date"] <= hi]
        if amount:
            want = abs(float(amount))
            hits = [
                e
                for e in hits
                if any(
                    abs(abs(float(p.get("amount") or 0)) - want) < 0.005
                    for p in e["postings"]
                )
            ]
        return [self.compact(e) for e in hits[-max(30, self.most) :]]

    def list_accounts(self, contains="", limit=150):
        needle = contains.lower()
        return [
            dict(
                account=a,
                **{
                    k: self.DECLARED[a][k]
                    for k in ("kind", "currency", "label", "aliases")
                    if self.DECLARED[a].get(k) not in (None, [])
                },
            )
            for a in self.ACCOUNTS
            if needle
            in " ".join(
                [
                    a,
                    self.DECLARED[a].get("label") or "",
                    *(self.DECLARED[a].get("aliases") or []),
                ]
            ).lower()
        ][: min(int(limit), 400)]

    def search_old_ledger(self, query, limit=10):
        if not self.old_path:
            return ["Old ledger unavailable; no historical search performed"]
        wanted = self.tokens(query)
        hits = []
        for i, line in enumerate(self.OLD):
            if wanted and wanted <= self.tokens(line) | self.tokens(
                self.OLD[i - 1] if i else ""
            ):
                hits.append("\n".join(self.OLD[max(0, i - 2) : i + 4]))
                if len(hits) >= min(int(limit), 20):
                    break
        return hits or ["no match; try fewer or different words"]

    def definitions(self):
        return [
            {
                "name": name,
                "description": desc,
                "inputSchema": {
                    "type": "object",
                    "properties": props,
                    "required": req,
                    "additionalProperties": False,
                },
                "annotations": {
                    "readOnlyHint": True,
                    "destructiveHint": False,
                    "openWorldHint": False,
                },
            }
            for name, (_, desc, props, req) in self.tools.items()
        ]

    def call(self, name, arguments, *, wire_id=None):
        if name not in self.tools:
            raise ValueError("Tool outside lookup allow-list")
        method, _, properties, required = self.tools[name]
        types = {"integer": int, "string": str}
        if (
            not isinstance(arguments, dict)
            or not set(required) <= arguments.keys() <= properties.keys()
            or any(
                type(v) is not types[properties[k]["type"]]
                for k, v in arguments.items()
            )
        ):
            raise ValueError("Invalid lookup arguments")
        if not self.review:
            read_manifest(self.ledger)
            return method(**arguments)
        from review_lookup import PAGE

        if error := self.review.check():
            return error
        try:
            if wire_id is not None and name == "review_entry":
                if wire := self.review.entry_reply(wire_id, **arguments):
                    return wire
            result = (
                method(self, **arguments)
                if name in ("review_precedent", "review_period_checks")
                else method(**arguments)
            )
            if isinstance(result, list):
                bounded = []
                for item in result:
                    if len(json.dumps([*bounded, item]).encode()) > PAGE:
                        break
                    bounded.append(item)
                self.review.discovered.update(
                    item["id"]
                    for item in bounded
                    if isinstance(item, dict) and "id" in item
                )
                return bounded
            return result
        except (ValueError, OSError, KeyError, OverflowError, TypeError):
            return {"status": "source_unavailable"}
