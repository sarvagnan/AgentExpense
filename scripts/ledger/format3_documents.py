"""Import and reassemble Format 2 documents using the Format 3 table layout."""

from collections import defaultdict
from copy import deepcopy
from datetime import date
from hashlib import file_digest, sha256
import json
from pathlib import PurePosixPath

from ledger_manifest import module_settings
from store import canonical_text, commodity_symbol, extensions_of, read_json
from strict_check import PRICE_DATE, PRICE_NUMBER, TOKEN


ACCOUNTS = "data/accounts.json"
RULES = "data/forecast.json"
STATEMENTS = "data/card-statements.json"
SETTINGS = "data/recurring-settings.json"
TRASH = "data/trash.json"
FUEL = "data/fuel-log.json"
PRICES = "data/prices/mutual-funds.prices"
PRICE_OPTIONS = "data/prices/fund-sources.json"
BUILTIN = "@extensions/fuel.json"

COMMON_LISTS = (
    ("notes", "notes", "note"),
    ("order_ids", "references.order-id", "value"),
    ("postings", "postings", "body"),
)
RULE_LISTS = COMMON_LISTS + (
    ("origin_entries", "origin.entry-ids", "entry_id"),
    ("removal_entries", "removal.entry-ids", "entry_id"),
)


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def field(row, path):
    parent, _, key = path.rpartition(".")
    return row.get(parent) if parent else row, key


def put(row, path, value):
    target, key = field(row, path)
    if target is not None:
        target[key] = value


def listed(row, path):
    target, key = field(row, path)
    return target[key] if target is not None else ()


def insert_json(db, table, source, paths):
    for path in paths:
        data = (source / path).read_bytes()
        read_json(source / path)
        db.execute(f"INSERT INTO {table} VALUES (?,?)", (path, data))


def import_documents(db, source, documents, manifest, paths, application):
    db.executemany("INSERT INTO documents VALUES (?)", ((path,) for path in documents))
    declarations = documents[ACCOUNTS]
    directives = [
        (number, raw, commodity_symbol(raw))
        for number, raw in enumerate(declarations["commodities"])
    ]
    db.executemany(
        "INSERT INTO commodities VALUES (?)",
        ((symbol,) for symbol in sorted({r[2] for r in directives})),
    )
    db.executemany("INSERT INTO commodity_directives VALUES (?,?,?)", directives)
    accounts = {}
    for position, (name, body) in enumerate(declarations["accounts"].items()):
        accounts[name] = position + 1
        parent = {**body, "aliases": None} if "aliases" in body else body
        db.execute(
            "INSERT INTO accounts(id,position,name,body) VALUES (?,?,?,?)",
            (accounts[name], position, name, encode(parent)),
        )
        db.executemany(
            "INSERT INTO account_aliases VALUES (?,?,?)",
            (
                (accounts[name], i, alias)
                for i, alias in enumerate(body.get("aliases", ()))
            ),
        )

    db.executemany(
        "INSERT INTO never_automatic VALUES (?,?)",
        enumerate(documents.get(SETTINGS, {}).get("never-automatic", ())),
    )
    db.execute(
        "INSERT INTO ledger_settings(singleton,body) VALUES (1,?)",
        (encode({**manifest, "extensions": None}),),
    )
    db.executemany(
        "INSERT INTO extension_documents VALUES (?,?)",
        (
            (path, (source / path).read_bytes())
            for path in paths
            if path.startswith("extensions/")
        ),
    )
    if "fuel" in manifest["extensions"]:
        db.execute(
            "INSERT INTO extension_documents VALUES (?,?)",
            (BUILTIN, (application / BUILTIN[1:]).read_bytes()),
        )
    for position, extension in enumerate(extensions_of(source)):
        name = extension.name
        path = BUILTIN if name == "fuel" else f"extensions/{name}.json"
        (raw,) = db.execute(
            "SELECT raw FROM extension_documents WHERE path=?", (path,)
        ).fetchone()
        db.execute(
            "INSERT INTO extensions VALUES (?,?,?,?,?)",
            (name, position, extension.ask, path, sha256(raw).hexdigest()),
        )
        db.executemany(
            "INSERT INTO extension_fields VALUES (?,?,?,?)",
            (
                (
                    name,
                    index,
                    field_name,
                    encode(definition.model_dump(mode="json", by_alias=True)),
                )
                for index, (field_name, definition) in enumerate(
                    extension.definition.fields.items()
                )
            ),
        )
    for path, body in documents.items():
        if path.startswith("data/expenses/"):
            kind = "entry"
        elif path in (RULES, STATEMENTS, TRASH):
            kind = {RULES: "rule", STATEMENTS: "statement", TRASH: "trash"}[path]
        else:
            continue
        db.executemany(
            "INSERT INTO object_ids VALUES (?,?)",
            (
                (row["entry"]["id"] if kind == "trash" else row["id"], kind)
                for row in body
            ),
        )

    # Links may point to an object that comes later in the source; check them on commit.
    import_rows(db, documents, accounts)
    auxiliary = [path for path in paths if path.startswith("data/statements/")]
    if FUEL in paths:
        fuel = read_json(source / FUEL)
        if not isinstance(fuel, dict) or not isinstance(fuel.get("entries"), list):
            raise ValueError("Invalid auxiliary fuel document")
        auxiliary.append(FUEL)
    insert_json(db, "auxiliary", source, auxiliary)
    if PRICE_OPTIONS in paths:
        insert_json(db, "price_source_options", source, [PRICE_OPTIONS])
    if PRICES in paths:
        read_prices(db, source, module_settings(manifest)["investments"] is not False)


def import_lists(db, kind, row, parent, account_ids):
    for table, path, column in RULE_LISTS if kind == "rule" else COMMON_LISTS:
        put(parent, path, None)
        for position, value in enumerate(listed(row, path)):
            if table == "postings":
                db.execute(
                    f"INSERT INTO {kind}_postings({kind}_id,position,account_id,body) VALUES (?,?,?,?)",
                    (
                        row["id"],
                        position,
                        account_ids[value["account"]],
                        encode({**value, "account": None}),
                    ),
                )
            else:
                db.execute(
                    f"INSERT INTO {kind}_{table}({kind}_id,position,{column}) VALUES (?,?,?)",
                    (row["id"], position, value),
                )


def import_rows(db, documents, accounts):
    for position, row in enumerate(documents[RULES]):
        body = {**deepcopy(row), "evidence": None, "bill": None}
        import_lists(db, "rule", row, body, accounts)
        db.execute(
            "INSERT INTO rules(id,position,body) VALUES (?,?,?)",
            (row["id"], position, encode(body)),
        )
        if row["bill"]:
            db.execute(
                "INSERT INTO rule_bills(rule_id,body) VALUES (?,?)",
                (row["id"], encode({**row["bill"], "evidence": None})),
            )

    day_positions = defaultdict(int)
    for path, rows in documents.items():
        if not path.startswith("data/expenses/"):
            continue
        for position, row in enumerate(rows):
            identity, day = row["id"], row["date"]
            body = {
                **deepcopy(row),
                "evidence": None,
                "extensions": None,
                "possible-duplicate-of": None,
            }
            import_lists(db, "entry", row, body, accounts)
            db.execute(
                "INSERT INTO entries(id,path,position,day_position,body) VALUES (?,?,?,?,?)",
                (identity, path, position, day_positions[day], encode(body)),
            )
            day_positions[day] += 1
            db.executemany(
                "INSERT INTO entry_extensions VALUES (?,?,?)",
                (
                    (identity, name, encode(values))
                    for name, values in row["extensions"].items()
                    if values is not None
                ),
            )
            db.executemany(
                "INSERT INTO duplicate_links VALUES (?,?,?,?)",
                (
                    (identity, i, link["id"], link["reason"])
                    for i, link in enumerate(row["possible-duplicate-of"])
                ),
            )

    for position, row in enumerate(documents[STATEMENTS]):
        body = {**row, "source": None, "account": None}
        if row["kind"] == "bank":
            body["members"] = None
        db.execute(
            "INSERT INTO statements(id,position,account_id,body) VALUES (?,?,?,?)",
            (row["id"], position, accounts[row["account"]], encode(body)),
        )
        for i, member in enumerate(row.get("members", ())):
            db.execute(
                "INSERT INTO balance_statement_rows(statement_id,position,body) VALUES (?,?,?)",
                (row["id"], i, encode({**member, "review-candidates": None})),
            )
            db.executemany(
                "INSERT INTO statement_review_candidates VALUES (?,?,?,?)",
                (
                    (row["id"], i, j, identity)
                    for j, identity in enumerate(member["review-candidates"])
                ),
            )
    db.execute("""
        INSERT INTO card_statement_rows
        SELECT s.id, row_number() OVER (PARTITION BY s.id ORDER BY e.day, e.day_position)-1, e.id
        FROM statements s JOIN entries e ON e.statement_end=s.end
        WHERE s.kind='card' AND EXISTS (
            SELECT 1 FROM entry_postings p WHERE p.entry_id=e.id AND p.account_id=s.account_id)
    """)
    for position, row in enumerate(documents.get(TRASH, ())):
        db.execute(
            "INSERT INTO trash(operation_id,position,entry_id,body) VALUES (?,?,?,?)",
            (row["id"], position, row["entry"]["id"], encode(row)),
        )


def price_facts(line, active):
    if not line or line.startswith((";", "#", "*")):
        return (None,) * 4
    tokens = TOKEN.findall(line)
    if (
        len(tokens) == 5
        and tokens[0] == ("", "P")
        and (day := PRICE_DATE.fullmatch(tokens[1][1]))
    ):
        instrument, first, second = tokens[2:]
        for amount, quote in ((first, second), (second, first)):
            if not amount[0] and PRICE_NUMBER.fullmatch(amount[1]):
                return (
                    date(int(day[1]), int(day[3]), int(day[4])).isoformat(),
                    instrument[0] or instrument[1],
                    quote[0] or quote[1],
                    amount[1],
                )
    if active:
        raise ValueError("Unsupported active price directive")
    return (None,) * 4


def read_prices(db, source, active):
    db.execute("INSERT INTO price_book VALUES (?)", (PRICES,))
    for position, raw in enumerate(
        (source / PRICES).read_bytes().splitlines(keepends=True)
    ):
        try:
            facts = price_facts(raw.decode("utf-8").strip(), active)
        except (UnicodeError, ValueError):
            if active:
                raise
            facts = (None,) * 4
        db.execute(
            "INSERT INTO price_lines VALUES (?,?,?,?,?,?,?)",
            (PRICES, position, raw, *facts),
        )


def file_identity(path):
    with path.open("rb") as stream:
        digest = file_digest(stream, "sha256").hexdigest()
    return digest, path.stat().st_size


def import_evidence(db, source, paths, documents, events):
    evidence = {}
    for path in paths:
        if path.startswith(("Bills/", "data/trash-files/")):
            digest, size = file_identity(source / path)
            cursor = db.execute(
                # Change 1 is the cutover baseline.
                "INSERT INTO evidence_files(path,sha256,byte_size,lifecycle,created_change) VALUES (?,?,?,?,1)",
                (path, digest, size, "live" if path.startswith("Bills/") else "trash"),
            )
            evidence[path] = cursor.lastrowid

    def cite(kind, owner, sources, *, physical=None, role=None):
        physical = physical if physical is not None else sources
        for position, (label, target) in enumerate(zip(sources, physical, strict=True)):
            file_id = None
            if target.startswith(("Bills/", "data/trash-files/")):
                normalized = PurePosixPath(target)
                if ".." in normalized.parts or normalized.as_posix() not in evidence:
                    raise ValueError("Missing or unsafe evidence citation")
                file_id = evidence[normalized.as_posix()]
            db.execute(
                f"INSERT INTO evidence_citations({kind}_id,position,source,file_id,trash_role) VALUES (?,?,?,?,?)",
                (owner, position, label, file_id, role),
            )

    for path, rows in documents.items():
        if path.startswith("data/expenses/"):
            for row in rows:
                cite("entry", row["id"], row["evidence"])
    for rule in documents[RULES]:
        cite("rule", rule["id"], rule["evidence"])
        if rule["bill"]:
            cite("bill", rule["id"], rule["bill"]["evidence"])
    for statement in documents[STATEMENTS]:
        cite("statement", statement["id"], [statement["source"]])
    for item in documents.get(TRASH, ()):
        moved = {file["original"]: file["stored"] for file in item["files"]}
        labels = item["entry"]["evidence"]
        cite(
            "trash",
            item["id"],
            labels,
            physical=[moved.get(label, label) for label in labels],
            role="entry",
        )
        cite("trash", item["id"], moved, physical=moved.values(), role="original")
        cite("trash", item["id"], [file["path"] for file in item["kept"]], role="kept")
    for event in events:
        cite(
            "audit",
            event["id"],
            [file["path"] for file in event.get("message_evidence", ())],
        )
    db.execute("""
        UPDATE statements SET filed_audit_id=(
            SELECT e.id FROM evidence_citations c
            JOIN audit_events e ON e.statement_source=c.source AND e.kind='statement'
            WHERE c.statement_id=statements.id AND
                e.body ->> '$.statement.periodStart'=statements.start AND
                e.body ->> '$.statement.periodEnd'=statements.end
            ORDER BY e.legacy_year, e.legacy_position LIMIT 1)
    """)


def grouped(db, sql, *, body=False):
    result = defaultdict(list)
    for owner, value in db.execute(sql):
        result[owner].append(json.loads(value) if body else value)
    return result


def project_lists(db, kind):
    children = {}
    for table, path, column in RULE_LISTS if kind == "rule" else COMMON_LISTS:
        if table == "postings":
            children[path] = grouped(
                db,
                f"""
                SELECT p.{kind}_id, json_set(p.body, '$.account', a.name)
                FROM {kind}_postings p JOIN accounts a ON a.id=p.account_id
                ORDER BY p.{kind}_id,p.position
            """,
                body=True,
            )
        else:
            children[path] = grouped(
                db,
                f"SELECT {kind}_id,{column} FROM {kind}_{table} ORDER BY {kind}_id,position",
            )
    return children


def project_documents(db):
    extensions = {
        name: {"ask": bool(ask)}
        for name, ask in db.execute("SELECT name,ask FROM extensions ORDER BY position")
    }
    manifest = json.loads(db.execute("SELECT body FROM ledger_settings").fetchone()[0])
    manifest["extensions"] = extensions
    yield "ledger.json", canonical_text(manifest, flat=False).encode()

    aliases = grouped(
        db, "SELECT account_id,alias FROM account_aliases ORDER BY account_id,position"
    )
    accounts = {}
    for account_id, name, raw in db.execute(
        "SELECT id,name,body FROM accounts ORDER BY position"
    ):
        metadata = json.loads(raw)
        if "aliases" in metadata:
            metadata["aliases"] = aliases[account_id]
        accounts[name] = metadata
    commodities = [
        row[0]
        for row in db.execute(
            "SELECT directive FROM commodity_directives ORDER BY position"
        )
    ]
    yield (
        ACCOUNTS,
        canonical_text(dict(commodities=commodities, accounts=accounts)).encode(),
    )

    def citations(kind):
        return grouped(
            db,
            f"SELECT {kind}_id,source FROM evidence_citations WHERE {kind}_id IS NOT NULL ORDER BY {kind}_id,position",
        )

    def assembled(kind, rows):
        children = project_lists(db, kind)
        children["evidence"] = citations(kind)
        for identity, parent, raw in rows:
            row = json.loads(raw)
            for field_path, values in children.items():
                put(row, field_path, values[identity])
            yield identity, parent, row

    paths = {row[0] for row in db.execute("SELECT path FROM documents")}
    years = {path: [] for path in sorted(paths) if path.startswith("data/expenses/")}
    active_values = defaultdict(dict)
    for identity, name, body in db.execute(
        "SELECT entry_id,name,body FROM entry_extensions"
    ):
        active_values[identity][name] = json.loads(body)
    duplicates = defaultdict(list)
    for identity, other, reason in db.execute(
        "SELECT entry_id,other_id,reason FROM duplicate_links ORDER BY entry_id,position"
    ):
        duplicates[identity].append({"id": other, "reason": reason})
    for identity, path, row in assembled(
        "entry",
        db.execute("SELECT id,path,body FROM entries ORDER BY day,day_position"),
    ):
        row["extensions"] = {
            name: active_values[identity].get(name) for name in extensions
        }
        row["possible-duplicate-of"] = duplicates[identity]
        years[path].append(row)
    for path, rows in years.items():
        yield path, canonical_text(rows).encode()

    bills = {
        identity: json.loads(body)
        for identity, body in db.execute("SELECT rule_id,body FROM rule_bills")
    }
    bill_sources = citations("bill")
    for identity, bill in bills.items():
        bill["evidence"] = bill_sources[identity]
    rules = []
    for identity, _, row in assembled(
        "rule", db.execute("SELECT id,NULL,body FROM rules ORDER BY position")
    ):
        row["bill"] = bills.get(identity)
        rules.append(row)
    yield RULES, canonical_text(rules).encode()

    candidates = defaultdict(list)
    for identity, position, candidate in db.execute(
        "SELECT statement_id,row_position,entry_id FROM statement_review_candidates ORDER BY statement_id,row_position,position"
    ):
        candidates[identity, position].append(candidate)
    members = defaultdict(list)
    for identity, position, body in db.execute(
        "SELECT statement_id,position,body FROM balance_statement_rows ORDER BY statement_id,position"
    ):
        member = json.loads(body)
        member["review-candidates"] = candidates[identity, position]
        members[identity].append(member)
    statements = []
    sources = citations("statement")
    for identity, body, account in db.execute(
        "SELECT s.id,s.body,a.name FROM statements s JOIN accounts a ON a.id=s.account_id ORDER BY s.position"
    ):
        row = json.loads(body)
        (row["source"],) = sources[identity]
        row["account"] = account
        if row["kind"] == "bank":
            row["members"] = members[identity]
        statements.append(row)
    yield STATEMENTS, canonical_text(statements).encode()

    if SETTINGS in paths:
        prefixes = [
            row[0]
            for row in db.execute(
                "SELECT prefix FROM never_automatic ORDER BY position"
            )
        ]
        yield SETTINGS, canonical_text({"never-automatic": prefixes}).encode()
    if TRASH in paths:
        rows = [
            json.loads(row[0])
            for row in db.execute("SELECT body FROM trash ORDER BY position")
        ]
        yield TRASH, canonical_text(rows).encode()
    for table in ("extension_documents", "auxiliary", "price_source_options"):
        yield from db.execute(
            f"SELECT path,raw FROM {table} WHERE path NOT GLOB '@*' ORDER BY path"
        )
    for (path,) in db.execute("SELECT path FROM price_book ORDER BY path"):
        yield (
            path,
            b"".join(
                row[0]
                for row in db.execute(
                    "SELECT raw FROM price_lines WHERE path=? ORDER BY position",
                    (path,),
                )
            ),
        )
    for (year,) in db.execute("SELECT year FROM legacy_audit ORDER BY year"):
        yield (
            f"data/additions/{year:04}.jsonl",
            b"".join(
                row[0]
                for row in db.execute(
                    "SELECT raw FROM audit_events WHERE legacy_year=? ORDER BY legacy_position",
                    (year,),
                )
            ),
        )
