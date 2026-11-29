CREATE TABLE IF NOT EXISTS ledger (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    uuid TEXT NOT NULL, incarnation TEXT NOT NULL, schema_version INTEGER NOT NULL,
    core_version TEXT NOT NULL, change_number INTEGER NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS domain_changes (
    domain TEXT PRIMARY KEY, change_number INTEGER NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS source_files (
    path TEXT PRIMARY KEY, signature TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS ledger_settings (
    path TEXT PRIMARY KEY REFERENCES source_files ON DELETE CASCADE, body TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS commodities (
    path TEXT NOT NULL REFERENCES source_files ON DELETE CASCADE, symbol TEXT PRIMARY KEY
) STRICT;
CREATE TABLE IF NOT EXISTS commodity_directives (
    path TEXT NOT NULL REFERENCES source_files ON DELETE CASCADE,
    position INTEGER PRIMARY KEY, directive TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS accounts (
    path TEXT NOT NULL REFERENCES source_files ON DELETE CASCADE,
    position INTEGER UNIQUE NOT NULL, name TEXT PRIMARY KEY, body TEXT NOT NULL,
    kind TEXT GENERATED ALWAYS AS (body ->> '$.kind') STORED,
    currency TEXT GENERATED ALWAYS AS (body ->> '$.currency') STORED
) STRICT;
CREATE INDEX IF NOT EXISTS points_commodities ON accounts(currency) WHERE kind='points';
CREATE TABLE IF NOT EXISTS account_aliases (
    name TEXT REFERENCES accounts ON DELETE CASCADE,
    position INTEGER, alias TEXT NOT NULL, PRIMARY KEY (name, position)
) STRICT;
CREATE TABLE IF NOT EXISTS entries (
    path TEXT NOT NULL REFERENCES source_files ON DELETE CASCADE,
    position INTEGER NOT NULL, id TEXT PRIMARY KEY, body TEXT NOT NULL,
    day TEXT GENERATED ALWAYS AS (body ->> '$.date') STORED,
    statement_end TEXT GENERATED ALWAYS AS (body ->> '$.statement.end') STORED,
    rule_id TEXT GENERATED ALWAYS AS (body ->> '$.rule.id') STORED,
    occurrence TEXT GENERATED ALWAYS AS (body ->> '$.rule.occurrence') STORED,
    UNIQUE (path, position)
) STRICT;
CREATE INDEX IF NOT EXISTS entries_date ON entries(day, position);
CREATE INDEX IF NOT EXISTS entries_rule ON entries(rule_id, occurrence);
CREATE TABLE IF NOT EXISTS entry_postings (
    entry_id TEXT REFERENCES entries ON DELETE CASCADE,
    position INTEGER, body TEXT NOT NULL,
    account TEXT GENERATED ALWAYS AS (body ->> '$.account') STORED,
    commodity TEXT GENERATED ALWAYS AS (body ->> '$.commodity') STORED,
    amount TEXT GENERATED ALWAYS AS (body ->> '$.amount') STORED,
    assertion TEXT GENERATED ALWAYS AS (body ->> '$.assert.amount') STORED,
    PRIMARY KEY (entry_id, position)
) STRICT;
CREATE INDEX IF NOT EXISTS postings_account ON entry_postings(account, commodity, entry_id);
CREATE TABLE IF NOT EXISTS entry_extensions (
    entry_id TEXT REFERENCES entries ON DELETE CASCADE,
    position INTEGER, name TEXT NOT NULL, body TEXT NOT NULL,
    PRIMARY KEY (entry_id, position)
) STRICT;
CREATE TABLE IF NOT EXISTS rules (
    path TEXT NOT NULL REFERENCES source_files ON DELETE CASCADE,
    position INTEGER UNIQUE NOT NULL, id TEXT PRIMARY KEY, body TEXT NOT NULL,
    next_date TEXT GENERATED ALWAYS AS (body ->> '$.date') STORED
) STRICT;
CREATE TABLE IF NOT EXISTS rule_postings (
    rule_id TEXT REFERENCES rules ON DELETE CASCADE,
    position INTEGER, body TEXT NOT NULL,
    account TEXT GENERATED ALWAYS AS (body ->> '$.account') STORED,
    PRIMARY KEY (rule_id, position)
) STRICT;
CREATE INDEX IF NOT EXISTS rule_postings_account ON rule_postings(account);
CREATE TABLE IF NOT EXISTS rule_bills (
    rule_id TEXT PRIMARY KEY REFERENCES rules ON DELETE CASCADE, body TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS statements (
    path TEXT NOT NULL REFERENCES source_files ON DELETE CASCADE,
    position INTEGER UNIQUE NOT NULL, id TEXT PRIMARY KEY, body TEXT NOT NULL,
    kind TEXT GENERATED ALWAYS AS (body ->> '$.kind') STORED,
    account TEXT GENERATED ALWAYS AS (body ->> '$.account') STORED,
    start TEXT GENERATED ALWAYS AS (body ->> '$.start') STORED,
    end TEXT GENERATED ALWAYS AS (body ->> '$.end') STORED
) STRICT;
CREATE INDEX IF NOT EXISTS statements_period ON statements(account, end, start);
CREATE TABLE IF NOT EXISTS statement_memberships (
    statement_id TEXT REFERENCES statements ON DELETE CASCADE,
    position INTEGER, body TEXT NOT NULL,
    entry_id TEXT GENERATED ALWAYS AS (body ->> '$."entry-id"') STORED,
    PRIMARY KEY (statement_id, position)
) STRICT;
CREATE INDEX IF NOT EXISTS members_entry ON statement_memberships(entry_id, statement_id);
CREATE VIEW IF NOT EXISTS card_statement_rows AS
    SELECT DISTINCT s.id AS statement_id, e.id AS entry_id
    FROM statements s JOIN entry_postings p ON p.account = s.account
    JOIN entries e ON e.id = p.entry_id AND e.statement_end = s.end
    WHERE s.kind = 'card';
CREATE TABLE IF NOT EXISTS trash (
    path TEXT NOT NULL REFERENCES source_files ON DELETE CASCADE,
    position INTEGER UNIQUE NOT NULL, id TEXT PRIMARY KEY, body TEXT NOT NULL,
    entry_id TEXT GENERATED ALWAYS AS (body ->> '$.entry.id') STORED UNIQUE
) STRICT;
CREATE VIEW IF NOT EXISTS object_ids AS
    SELECT id FROM entries UNION ALL SELECT id FROM rules UNION ALL
    SELECT id FROM statements UNION ALL SELECT id FROM trash;
CREATE TABLE IF NOT EXISTS extensions (
    path TEXT PRIMARY KEY REFERENCES source_files ON DELETE CASCADE, body TEXT NOT NULL
) STRICT;
CREATE VIEW IF NOT EXISTS active_extensions AS
    SELECT j.key AS name, row_number() OVER (ORDER BY j.id)-1 AS position, j.value ->> '$.ask' AS ask,
        e.body AS definition FROM ledger_settings s, json_each(s.body,'$.extensions') j
    JOIN extensions e ON e.path = CASE j.key WHEN 'fuel' THEN '@extensions/fuel.json'
        ELSE 'extensions/' || j.key || '.json' END WHERE s.path='ledger.json';
CREATE TABLE IF NOT EXISTS auxiliary (
    path TEXT PRIMARY KEY REFERENCES source_files ON DELETE CASCADE, body TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS price_book (
    path TEXT PRIMARY KEY REFERENCES source_files ON DELETE CASCADE
) STRICT;
CREATE TABLE IF NOT EXISTS price_lines (
    path TEXT REFERENCES price_book ON DELETE CASCADE,
    position INTEGER, raw BLOB NOT NULL, day TEXT, instrument TEXT, quote TEXT, amount TEXT,
    PRIMARY KEY (path, position)
) STRICT;
CREATE INDEX IF NOT EXISTS prices_instrument ON price_lines(instrument, quote, day);
CREATE TABLE IF NOT EXISTS price_source_options (
    path TEXT PRIMARY KEY REFERENCES source_files ON DELETE CASCADE, body TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS audit_events (
    path TEXT REFERENCES source_files ON DELETE CASCADE, position INTEGER,
    raw BLOB NOT NULL, id TEXT,
    PRIMARY KEY (path, position)
) STRICT;
CREATE INDEX IF NOT EXISTS audit_id ON audit_events(id);
CREATE TABLE IF NOT EXISTS evidence_files (
    path TEXT PRIMARY KEY REFERENCES source_files ON DELETE CASCADE,
    byte_size INTEGER NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS account_details (
    name TEXT PRIMARY KEY, reason TEXT, balance TEXT
) STRICT;

CREATE TABLE IF NOT EXISTS never_automatic (
    path TEXT REFERENCES source_files ON DELETE CASCADE, position INTEGER,
    prefix TEXT NOT NULL, PRIMARY KEY (path, position)
) STRICT;
CREATE TABLE IF NOT EXISTS entry_lists (
    entry_id TEXT REFERENCES entries ON DELETE CASCADE, path TEXT, position INTEGER,
    value TEXT NOT NULL, PRIMARY KEY (entry_id, path, position)
) STRICT;
CREATE TABLE IF NOT EXISTS rule_lists (
    rule_id TEXT REFERENCES rules ON DELETE CASCADE, path TEXT, position INTEGER,
    value TEXT NOT NULL, PRIMARY KEY (rule_id, path, position)
) STRICT;
CREATE VIEW IF NOT EXISTS list_fields(owner, path) AS VALUES
    ('entry', '$.notes'), ('entry', '$.evidence'), ('entry', '$.references."order-id"'),
    ('rule', '$.notes'), ('rule', '$.evidence'), ('rule', '$.references."order-id"'),
    ('rule', '$.origin."entry-ids"'), ('rule', '$.removal."entry-ids"');
CREATE TABLE IF NOT EXISTS duplicate_links (
    entry_id TEXT REFERENCES entries ON DELETE CASCADE, position INTEGER,
    other_id TEXT NOT NULL, reason TEXT NOT NULL, PRIMARY KEY (entry_id, position),
    UNIQUE (entry_id, other_id), CHECK (entry_id < other_id)
) STRICT;
CREATE TABLE IF NOT EXISTS statement_review_candidates (
    statement_id TEXT, member_position INTEGER, position INTEGER, entry_id TEXT NOT NULL,
    PRIMARY KEY (statement_id, member_position, position),
    FOREIGN KEY (statement_id, member_position) REFERENCES statement_memberships ON DELETE CASCADE
) STRICT;
CREATE VIEW IF NOT EXISTS evidence_citations AS
    SELECT entry_id AS owner, value AS source, position FROM entry_lists WHERE path='$.evidence'
    UNION ALL SELECT rule_id, value, position FROM rule_lists WHERE path='$.evidence'
    UNION ALL SELECT rule_id, j.value, j.key FROM rule_bills, json_each(body,'$.evidence') j
    UNION ALL SELECT id, body ->> '$.source', 0 FROM statements;
CREATE VIEW IF NOT EXISTS member_documents AS
    SELECT m.*, json_set(m.body, '$."review-candidates"', json((SELECT json_group_array(entry_id ORDER BY position)
        FROM statement_review_candidates WHERE statement_id=m.statement_id AND member_position=m.position))) AS document
    FROM statement_memberships m;

-- Reassemble in source order. Keep empty slots in the parent JSON to preserve key order.
CREATE VIEW IF NOT EXISTS account_documents AS
    SELECT a.*, CASE WHEN a.body -> '$.aliases' IS NULL THEN a.body ELSE
        json_set(a.body, '$.aliases', json((SELECT json_group_array(alias ORDER BY position)
            FROM account_aliases WHERE name = a.name))) END AS document
    FROM accounts a;
CREATE VIEW IF NOT EXISTS entry_documents AS
    SELECT e.*, json_set(e.body,
        '$.references."order-id"', json((SELECT json_group_array(value ORDER BY position)
            FROM entry_lists WHERE entry_id=e.id AND path='$.references."order-id"')),
        '$.notes', json((SELECT json_group_array(value ORDER BY position) FROM entry_lists WHERE entry_id=e.id AND path='$.notes')),
        '$.evidence', json((SELECT json_group_array(value ORDER BY position) FROM entry_lists WHERE entry_id=e.id AND path='$.evidence')),
        '$."possible-duplicate-of"', json((SELECT json_group_array(json_object('id',other_id,'reason',reason) ORDER BY position)
            FROM duplicate_links WHERE entry_id=e.id)),
        '$.postings', json((SELECT json_group_array(json(body) ORDER BY position)
            FROM entry_postings WHERE entry_id = e.id)),
        '$.extensions', json((SELECT json_group_object(name, json(body) ORDER BY position)
            FROM entry_extensions WHERE entry_id = e.id))) AS document
    FROM entries e;
CREATE VIEW IF NOT EXISTS rule_documents AS
    SELECT r.*, json_set(r.body,
        '$.references."order-id"', json((SELECT json_group_array(value ORDER BY position)
            FROM rule_lists WHERE rule_id=r.id AND path='$.references."order-id"')),
        '$.origin."entry-ids"', json((SELECT json_group_array(value ORDER BY position)
            FROM rule_lists WHERE rule_id=r.id AND path='$.origin."entry-ids"')),
        '$.removal."entry-ids"', json((SELECT json_group_array(value ORDER BY position)
            FROM rule_lists WHERE rule_id=r.id AND path='$.removal."entry-ids"')),
        '$.notes', json((SELECT json_group_array(value ORDER BY position) FROM rule_lists WHERE rule_id=r.id AND path='$.notes')),
        '$.evidence', json((SELECT json_group_array(value ORDER BY position) FROM rule_lists WHERE rule_id=r.id AND path='$.evidence')),
        '$.postings', json((SELECT json_group_array(json(body) ORDER BY position)
            FROM rule_postings WHERE rule_id = r.id)),
        '$.bill', json((SELECT body FROM rule_bills WHERE rule_id = r.id))) AS document
    FROM rules r;
CREATE VIEW IF NOT EXISTS statement_documents AS
    SELECT s.*, CASE WHEN kind = 'bank' THEN
        json_set(s.body, '$.members', json((SELECT json_group_array(json(document) ORDER BY position)
            FROM member_documents WHERE statement_id = s.id))) ELSE s.body END AS document
    FROM statements s;
