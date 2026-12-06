-- Format 3, SQLite schema version 3. Imports use a private database and one transaction.
PRAGMA application_id = 0x41455833; -- AEX3
PRAGMA user_version = 3;

CREATE TABLE changes (
    number INTEGER PRIMARY KEY CHECK (number > 0),
    incarnation TEXT NOT NULL,
    time TEXT NOT NULL, local_time TEXT, local_zone TEXT,
    actor TEXT NOT NULL, kind TEXT NOT NULL, message TEXT NOT NULL,
    operation_id TEXT, checkpoint TEXT REFERENCES legacy_revisions
) STRICT;
CREATE TABLE ledger_state (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    uuid TEXT NOT NULL, incarnation TEXT NOT NULL, format INTEGER NOT NULL CHECK (format = 3),
    schema_version INTEGER NOT NULL CHECK (schema_version = 3),
    change_number INTEGER NOT NULL REFERENCES changes
) STRICT;
CREATE TABLE domain_versions (
    domain TEXT PRIMARY KEY, change_number INTEGER NOT NULL REFERENCES changes
) STRICT;
CREATE TRIGGER baseline_domains AFTER INSERT ON ledger_state BEGIN
    INSERT INTO domain_versions VALUES
        ('accounts',NEW.change_number),('extensions',NEW.change_number),
        ('entries',NEW.change_number),('rules',NEW.change_number),
        ('statements',NEW.change_number),('audit',NEW.change_number),
        ('prices',NEW.change_number),('evidence',NEW.change_number);
END;
CREATE TABLE ledger_settings (
    singleton INTEGER PRIMARY KEY REFERENCES ledger_state,
    body TEXT NOT NULL CHECK (json_type(body) = 'object'),
    name TEXT GENERATED ALWAYS AS (body ->> '$.name') STORED NOT NULL,
    default_currency TEXT GENERATED ALWAYS AS (body ->> '$.defaultCurrency') STORED NOT NULL,
    locale TEXT GENERATED ALWAYS AS (body ->> '$.locale') STORED,
    start_date TEXT GENERATED ALWAYS AS (body ->> '$.startDate') STORED,
    review_storage_key TEXT GENERATED ALWAYS AS (body ->> '$.review.storageKey') STORED,
    history_path TEXT GENERATED ALWAYS AS (body ->> '$.modules.history.oldLedger') STORED,
    investments_enabled INTEGER GENERATED ALWAYS AS (coalesce(json_type(body, '$.modules.investments') <> 'false', 1)) STORED,
    price_source TEXT GENERATED ALWAYS AS (body ->> '$.modules.investments.prices') STORED,
    weekly_review INTEGER GENERATED ALWAYS AS (body ->> '$.modules.weeklyReview') STORED,
    weekly_review_day TEXT GENERATED ALWAYS AS (body ->> '$.modules.weeklyReviewDay') STORED,
    weekly_review_enabled_on TEXT GENERATED ALWAYS AS (body ->> '$.modules.weeklyReviewEnabledOn') STORED,
    delete_days INTEGER GENERATED ALWAYS AS (body ->> '$.retention.delete_days') STORED,
    trash_days INTEGER GENERATED ALWAYS AS (body ->> '$.retention.trash_days') STORED,
    saved_hours INTEGER GENERATED ALWAYS AS (body ->> '$.retention.saved_hours') STORED,
    audit_after TEXT GENERATED ALWAYS AS (body ->> '$.auditStart.after') STORED
) STRICT;
CREATE TABLE documents (path TEXT PRIMARY KEY) STRICT;
CREATE TABLE never_automatic (
    position INTEGER PRIMARY KEY, prefix TEXT NOT NULL UNIQUE
) STRICT;
CREATE TABLE commodities (symbol TEXT PRIMARY KEY) STRICT;
CREATE TABLE commodity_directives (
    position INTEGER PRIMARY KEY, directive TEXT NOT NULL UNIQUE, symbol TEXT NOT NULL REFERENCES commodities
) STRICT;
CREATE TABLE accounts (
    id INTEGER PRIMARY KEY, position INTEGER NOT NULL UNIQUE, name TEXT NOT NULL UNIQUE,
    body TEXT NOT NULL CHECK (json_type(body) = 'object'),
    kind TEXT GENERATED ALWAYS AS (body ->> '$.kind') STORED,
    currency TEXT GENERATED ALWAYS AS (body ->> '$.currency') STORED REFERENCES commodities,
    label TEXT GENERATED ALWAYS AS (body ->> '$.label') STORED,
    category TEXT GENERATED ALWAYS AS (body ->> '$.category') STORED,
    reader TEXT GENERATED ALWAYS AS (body ->> '$.statement.reader') STORED,
    identifier TEXT GENERATED ALWAYS AS (body ->> '$.statement.identifier') STORED
) STRICT;
CREATE TABLE account_aliases (
    account_id INTEGER REFERENCES accounts, position INTEGER, alias TEXT NOT NULL,
    PRIMARY KEY (account_id, position), UNIQUE (account_id, alias)
) STRICT;

CREATE TABLE object_ids (
    id TEXT PRIMARY KEY CHECK (length(id) = 16 AND id NOT GLOB '*[^0-9a-f]*'),
    kind TEXT NOT NULL CHECK (kind IN ('entry','rule','statement','trash','retired')),
    UNIQUE (id, kind)
) STRICT;
CREATE TABLE rules (
    id TEXT PRIMARY KEY, position INTEGER NOT NULL UNIQUE,
    body TEXT NOT NULL CHECK (json_type(body) = 'object'),
    kind TEXT GENERATED ALWAYS AS ('rule') STORED,
    next_date TEXT GENERATED ALWAYS AS (body ->> '$.date') STORED NOT NULL,
    status TEXT GENERATED ALWAYS AS (body ->> '$.status') STORED NOT NULL,
    description TEXT GENERATED ALWAYS AS (body ->> '$.description') STORED NOT NULL,
    lifecycle TEXT GENERATED ALWAYS AS (body ->> '$.lifecycle') STORED NOT NULL,
    amount_mode TEXT GENERATED ALWAYS AS (body ->> '$.amount') STORED NOT NULL,
    cadence TEXT GENERATED ALWAYS AS (body ->> '$.schedule.every') STORED NOT NULL,
    interval INTEGER GENERATED ALWAYS AS (body ->> '$.schedule.interval') STORED NOT NULL,
    anchor_day INTEGER GENERATED ALWAYS AS (body ->> '$.schedule."anchor-day"') STORED,
    origin_kind TEXT GENERATED ALWAYS AS (body ->> '$.origin.kind') STORED,
    origin_words TEXT GENERATED ALWAYS AS (body ->> '$.origin.words') STORED,
    came_back INTEGER GENERATED ALWAYS AS (body ->> '$.origin."came-back"') STORED,
    created TEXT GENERATED ALWAYS AS (body ->> '$.created') STORED,
    removed TEXT GENERATED ALWAYS AS (body ->> '$.removal.date') STORED,
    classification TEXT GENERATED ALWAYS AS (body ->> '$.classification') STORED,
    payment_reference TEXT GENERATED ALWAYS AS (body ->> '$.references.reference') STORED,
    original_amount TEXT GENERATED ALWAYS AS (body ->> '$."original-amount".amount') STORED,
    original_commodity TEXT GENERATED ALWAYS AS (body ->> '$."original-amount".commodity') STORED,
    reimbursement_group TEXT GENERATED ALWAYS AS (body ->> '$.reimbursement.group') STORED,
    reimbursement_label TEXT GENERATED ALWAYS AS (body ->> '$.reimbursement.label') STORED,
    estimate_exclusion TEXT GENERATED ALWAYS AS (body ->> '$."excluded-from-estimate".reason') STORED,
    CHECK (body ->> '$.id' IS id),
    FOREIGN KEY (id, kind) REFERENCES object_ids(id, kind)
) STRICT;
CREATE TABLE entries (
    id TEXT PRIMARY KEY, path TEXT NOT NULL REFERENCES documents, position INTEGER NOT NULL,
    day_position INTEGER NOT NULL, body TEXT NOT NULL CHECK (json_type(body) = 'object'),
    kind TEXT GENERATED ALWAYS AS ('entry') STORED,
    day TEXT GENERATED ALWAYS AS (body ->> '$.date') STORED NOT NULL,
    status TEXT GENERATED ALWAYS AS (body ->> '$.status') STORED NOT NULL,
    description TEXT GENERATED ALWAYS AS (body ->> '$.description') STORED NOT NULL,
    classification TEXT GENERATED ALWAYS AS (body ->> '$.classification') STORED,
    statement_end TEXT GENERATED ALWAYS AS (body ->> '$.statement.end') STORED,
    statement_serial TEXT GENERATED ALWAYS AS (body ->> '$.statement.serial') STORED,
    statement_page INTEGER GENERATED ALWAYS AS (body ->> '$.statement.page') STORED,
    source_page INTEGER GENERATED ALWAYS AS (body ->> '$.statement."source-page"') STORED,
    source_row INTEGER GENERATED ALWAYS AS (body ->> '$.statement."source-row"') STORED,
    payment_reference TEXT GENERATED ALWAYS AS (body ->> '$.references.reference') STORED,
    original_amount TEXT GENERATED ALWAYS AS (body ->> '$."original-amount".amount') STORED,
    original_commodity TEXT GENERATED ALWAYS AS (body ->> '$."original-amount".commodity') STORED,
    reimbursement_group TEXT GENERATED ALWAYS AS (body ->> '$.reimbursement.group') STORED,
    reimbursement_label TEXT GENERATED ALWAYS AS (body ->> '$.reimbursement.label') STORED,
    estimate_exclusion TEXT GENERATED ALWAYS AS (body ->> '$."excluded-from-estimate".reason') STORED,
    rule_id TEXT GENERATED ALWAYS AS (body ->> '$.rule.id') STORED REFERENCES rules,
    occurrence TEXT GENERATED ALWAYS AS (body ->> '$.rule.occurrence') STORED,
    UNIQUE (path, position), UNIQUE (day, day_position),
    CHECK (body ->> '$.id' IS id),
    FOREIGN KEY (id, kind) REFERENCES object_ids(id, kind)
) STRICT;
CREATE INDEX entry_rule_payment ON entries(rule_id, occurrence);
CREATE INDEX entry_statement ON entries(statement_end) WHERE statement_end IS NOT NULL;
CREATE TABLE entry_postings (
    entry_id TEXT REFERENCES entries, position INTEGER, account_id INTEGER NOT NULL REFERENCES accounts,
    body TEXT NOT NULL CHECK (json_type(body) = 'object'),
    commodity TEXT GENERATED ALWAYS AS (body ->> '$.commodity') STORED NOT NULL REFERENCES commodities,
    amount TEXT GENERATED ALWAYS AS (body ->> '$.amount') STORED NOT NULL,
    cost_amount TEXT GENERATED ALWAYS AS (body ->> '$.cost.amount') STORED,
    cost_commodity TEXT GENERATED ALWAYS AS (body ->> '$.cost.commodity') STORED REFERENCES commodities,
    cost_kind TEXT GENERATED ALWAYS AS (body ->> '$.cost.per') STORED,
    assertion_amount TEXT GENERATED ALWAYS AS (body ->> '$.assert.amount') STORED,
    assertion_commodity TEXT GENERATED ALWAYS AS (body ->> '$.assert.commodity') STORED REFERENCES commodities,
    PRIMARY KEY (entry_id, position)
) STRICT;
CREATE INDEX entry_posting_account ON entry_postings(account_id, commodity, entry_id);
CREATE INDEX entry_assertion_account ON entry_postings(account_id, assertion_commodity, entry_id)
    WHERE assertion_amount IS NOT NULL;
CREATE TABLE rule_postings (
    rule_id TEXT REFERENCES rules, position INTEGER, account_id INTEGER NOT NULL REFERENCES accounts,
    body TEXT NOT NULL CHECK (json_type(body) = 'object' AND json_type(body, '$.assert') IS 'null'),
    commodity TEXT GENERATED ALWAYS AS (body ->> '$.commodity') STORED NOT NULL REFERENCES commodities,
    amount TEXT GENERATED ALWAYS AS (body ->> '$.amount') STORED NOT NULL,
    cost_amount TEXT GENERATED ALWAYS AS (body ->> '$.cost.amount') STORED,
    cost_commodity TEXT GENERATED ALWAYS AS (body ->> '$.cost.commodity') STORED REFERENCES commodities,
    cost_kind TEXT GENERATED ALWAYS AS (body ->> '$.cost.per') STORED,
    PRIMARY KEY (rule_id, position)
) STRICT;
CREATE INDEX rule_posting_account ON rule_postings(account_id, commodity, rule_id);
CREATE TABLE entry_notes (
    entry_id TEXT REFERENCES entries, position INTEGER, note TEXT NOT NULL, PRIMARY KEY (entry_id, position)
) STRICT;
CREATE TABLE rule_notes (
    rule_id TEXT REFERENCES rules, position INTEGER, note TEXT NOT NULL, PRIMARY KEY (rule_id, position)
) STRICT;
CREATE TABLE entry_order_ids (
    entry_id TEXT REFERENCES entries, position INTEGER, value TEXT NOT NULL, PRIMARY KEY (entry_id, position)
) STRICT;
CREATE TABLE rule_order_ids (
    rule_id TEXT REFERENCES rules, position INTEGER, value TEXT NOT NULL, PRIMARY KEY (rule_id, position)
) STRICT;
CREATE TABLE duplicate_links (
    entry_id TEXT REFERENCES entries, position INTEGER, other_id TEXT NOT NULL REFERENCES entries,
    reason TEXT NOT NULL, PRIMARY KEY (entry_id, position), UNIQUE (entry_id, other_id), CHECK (entry_id < other_id)
) STRICT;
CREATE TABLE rule_origin_entries (
    rule_id TEXT REFERENCES rules, position INTEGER, entry_id TEXT NOT NULL REFERENCES object_ids,
    PRIMARY KEY (rule_id, position), UNIQUE (rule_id, entry_id)
) STRICT;
CREATE TABLE rule_removal_entries (
    rule_id TEXT REFERENCES rules, position INTEGER, entry_id TEXT NOT NULL REFERENCES object_ids,
    PRIMARY KEY (rule_id, position), UNIQUE (rule_id, entry_id)
) STRICT;
CREATE TABLE rule_bills (
    rule_id TEXT PRIMARY KEY REFERENCES rules, body TEXT NOT NULL CHECK (json_type(body) = 'object'),
    amount TEXT GENERATED ALWAYS AS (body ->> '$.amount') STORED NOT NULL,
    received TEXT GENERATED ALWAYS AS (body ->> '$.received') STORED NOT NULL,
    pay_by TEXT GENERATED ALWAYS AS (body ->> '$."pay-by"') STORED,
    occurrence TEXT GENERATED ALWAYS AS (body ->> '$.occurrence') STORED NOT NULL
) STRICT;
CREATE TABLE statements (
    id TEXT PRIMARY KEY, position INTEGER NOT NULL UNIQUE, account_id INTEGER NOT NULL REFERENCES accounts,
    body TEXT NOT NULL CHECK (json_type(body) = 'object'),
    object_kind TEXT GENERATED ALWAYS AS ('statement') STORED,
    kind TEXT GENERATED ALWAYS AS (body ->> '$.kind') STORED NOT NULL CHECK (kind IN ('card','bank')),
    start TEXT GENERATED ALWAYS AS (body ->> '$.start') STORED NOT NULL,
    end TEXT GENERATED ALWAYS AS (body ->> '$.end') STORED NOT NULL,
    row_count INTEGER GENERATED ALWAYS AS (body ->> '$.rows') STORED NOT NULL,
    assertion_id TEXT GENERATED ALWAYS AS (body ->> '$."assertion-id"') STORED REFERENCES entries,
    previous_balance TEXT GENERATED ALWAYS AS (body ->> '$."previous-balance"') STORED,
    purchases TEXT GENERATED ALWAYS AS (body ->> '$.purchases') STORED,
    cash_advances TEXT GENERATED ALWAYS AS (body ->> '$."cash-advances"') STORED,
    credits TEXT GENERATED ALWAYS AS (body ->> '$.credits') STORED NOT NULL,
    total_due TEXT GENERATED ALWAYS AS (body ->> '$."total-due"') STORED,
    opening_balance TEXT GENERATED ALWAYS AS (body ->> '$."opening-balance"') STORED,
    closing_balance TEXT GENERATED ALWAYS AS (body ->> '$."closing-balance"') STORED,
    debits TEXT GENERATED ALWAYS AS (body ->> '$.debits') STORED,
    balance_style TEXT GENERATED ALWAYS AS (body ->> '$."source-balance-style"') STORED,
    reader TEXT GENERATED ALWAYS AS (body ->> '$.reader') STORED,
    filed_revision TEXT REFERENCES legacy_revisions,
    filed_audit_id TEXT REFERENCES audit_events,
    CHECK (body ->> '$.id' IS id),
    FOREIGN KEY (id, object_kind) REFERENCES object_ids(id, kind)
) STRICT;
CREATE INDEX statements_account_period ON statements(account_id, end, start);
CREATE TABLE card_statement_rows (
    statement_id TEXT REFERENCES statements, position INTEGER, entry_id TEXT NOT NULL REFERENCES entries,
    PRIMARY KEY (statement_id, position), UNIQUE (statement_id, entry_id)
) STRICT;
CREATE INDEX card_rows_entry ON card_statement_rows(entry_id, statement_id);
CREATE TABLE balance_statement_rows (
    statement_id TEXT REFERENCES statements, position INTEGER,
    body TEXT NOT NULL CHECK (json_type(body) = 'object'),
    serial TEXT GENERATED ALWAYS AS (body ->> '$.serial') STORED NOT NULL,
    day TEXT GENERATED ALWAYS AS (body ->> '$.date') STORED NOT NULL,
    description TEXT GENERATED ALWAYS AS (body ->> '$.description') STORED NOT NULL,
    amount TEXT GENERATED ALWAYS AS (body ->> '$.amount') STORED NOT NULL,
    direction TEXT GENERATED ALWAYS AS (body ->> '$.direction') STORED NOT NULL,
    balance TEXT GENERATED ALWAYS AS (body ->> '$.balance') STORED,
    reference TEXT GENERATED ALWAYS AS (body ->> '$.reference') STORED,
    citation_page INTEGER GENERATED ALWAYS AS (body ->> '$.citation.page') STORED,
    citation_line INTEGER GENERATED ALWAYS AS (body ->> '$.citation.line') STORED,
    citation_sheet TEXT GENERATED ALWAYS AS (body ->> '$.citation.sheet') STORED,
    citation_row INTEGER GENERATED ALWAYS AS (body ->> '$.citation.row') STORED,
    entry_id TEXT GENERATED ALWAYS AS (body ->> '$."entry-id"') STORED REFERENCES entries,
    disposition TEXT GENERATED ALWAYS AS (body ->> '$.disposition') STORED NOT NULL,
    PRIMARY KEY (statement_id, position)
) STRICT;
CREATE INDEX balance_rows_entry ON balance_statement_rows(entry_id, statement_id);
CREATE TABLE statement_review_candidates (
    statement_id TEXT, row_position INTEGER, position INTEGER, entry_id TEXT NOT NULL REFERENCES entries,
    PRIMARY KEY (statement_id, row_position, position),
    FOREIGN KEY (statement_id, row_position) REFERENCES balance_statement_rows
) STRICT;
CREATE TABLE trash (
    operation_id TEXT PRIMARY KEY CHECK (length(operation_id) = 32 AND operation_id NOT GLOB '*[^0-9a-f]*'),
    position INTEGER NOT NULL UNIQUE, entry_id TEXT NOT NULL UNIQUE,
    kind TEXT GENERATED ALWAYS AS ('trash') STORED,
    body TEXT NOT NULL CHECK (json_type(body) = 'object'),
    original_index INTEGER GENERATED ALWAYS AS (body ->> '$.index') STORED NOT NULL,
    added_at TEXT GENERATED ALWAYS AS (body ->> '$."added-at"') STORED,
    removed_at TEXT GENERATED ALWAYS AS (body ->> '$."removed-at"') STORED NOT NULL,
    reason TEXT GENERATED ALWAYS AS (body ->> '$.reason') STORED NOT NULL,
    removal_change INTEGER REFERENCES changes,
    removal_revision TEXT REFERENCES legacy_revisions,
    removal_audit_id TEXT REFERENCES audit_events,
    CHECK (body ->> '$.id' IS operation_id AND body ->> '$.entry.id' IS entry_id),
    FOREIGN KEY (entry_id, kind) REFERENCES object_ids(id, kind)
) STRICT;

CREATE TABLE extension_documents (path TEXT PRIMARY KEY, raw BLOB NOT NULL) STRICT;
CREATE TABLE extensions (
    name TEXT PRIMARY KEY, position INTEGER NOT NULL UNIQUE, ask INTEGER NOT NULL CHECK (ask IN (0,1)),
    definition_path TEXT NOT NULL UNIQUE REFERENCES extension_documents,
    definition_sha256 TEXT NOT NULL CHECK (length(definition_sha256) = 64 AND definition_sha256 NOT GLOB '*[^0-9a-f]*')
) STRICT;
CREATE TABLE extension_fields (
    extension TEXT REFERENCES extensions, position INTEGER, name TEXT NOT NULL,
    body TEXT NOT NULL CHECK (json_type(body) = 'object'),
    PRIMARY KEY (extension, position), UNIQUE (extension, name)
) STRICT;
CREATE TABLE entry_extensions (
    entry_id TEXT REFERENCES entries, name TEXT REFERENCES extensions,
    body TEXT NOT NULL CHECK (json_type(body) = 'object'), PRIMARY KEY (entry_id, name)
) STRICT;
CREATE TABLE auxiliary (path TEXT PRIMARY KEY, raw BLOB NOT NULL CHECK (json_valid(CAST(raw AS TEXT)))) STRICT;
CREATE TABLE price_source_options (path TEXT PRIMARY KEY, raw BLOB NOT NULL CHECK (json_type(CAST(raw AS TEXT)) = 'object')) STRICT;
CREATE TABLE price_book (path TEXT PRIMARY KEY) STRICT;
CREATE TABLE price_lines (
    path TEXT REFERENCES price_book, position INTEGER, raw BLOB NOT NULL,
    day TEXT, instrument TEXT, quote TEXT, amount TEXT, PRIMARY KEY (path, position),
    CHECK ((day IS NULL AND instrument IS NULL AND quote IS NULL AND amount IS NULL)
        OR (day IS NOT NULL AND instrument IS NOT NULL AND quote IS NOT NULL AND amount IS NOT NULL))
) STRICT;
CREATE INDEX price_history ON price_lines(instrument, quote, day) WHERE day IS NOT NULL;

CREATE TABLE evidence_files (
    id INTEGER PRIMARY KEY, path TEXT NOT NULL,
    sha256 TEXT NOT NULL CHECK (length(sha256) = 64 AND sha256 NOT GLOB '*[^0-9a-f]*'),
    byte_size INTEGER NOT NULL CHECK (byte_size >= 0),
    lifecycle TEXT NOT NULL CHECK (lifecycle IN ('live','trash','retired')),
    -- A revision token '<incarnation>-<number>' sees the rows live in [created_change, retired_change).
    created_change INTEGER NOT NULL REFERENCES changes, retired_change INTEGER REFERENCES changes,
    CHECK ((lifecycle = 'retired') = (retired_change IS NOT NULL))
) STRICT;
CREATE UNIQUE INDEX evidence_current_path ON evidence_files(path) WHERE lifecycle!='retired';
-- Each citation has exactly one typed owner. Source keeps the literal label.
CREATE TABLE evidence_citations (
    id INTEGER PRIMARY KEY, position INTEGER NOT NULL, source TEXT NOT NULL,
    file_id INTEGER REFERENCES evidence_files,
    entry_id TEXT REFERENCES entries, rule_id TEXT REFERENCES rules, bill_id TEXT REFERENCES rule_bills,
    statement_id TEXT REFERENCES statements, trash_id TEXT REFERENCES trash, audit_id TEXT REFERENCES audit_events,
    trash_role TEXT CHECK (trash_role IN ('entry','original','kept')),
    CHECK ((entry_id IS NOT NULL) + (rule_id IS NOT NULL) + (bill_id IS NOT NULL) +
           (statement_id IS NOT NULL) + (trash_id IS NOT NULL) + (audit_id IS NOT NULL) = 1),
    CHECK ((trash_id IS NULL) = (trash_role IS NULL)),
    UNIQUE (entry_id, position), UNIQUE (rule_id, position), UNIQUE (bill_id, position),
    UNIQUE (statement_id, position), UNIQUE (trash_id, trash_role, position), UNIQUE (audit_id, position)
) STRICT;
CREATE INDEX cited_file ON evidence_citations(file_id);
CREATE TABLE evidence_operations (
    id TEXT PRIMARY KEY, file_id INTEGER REFERENCES evidence_files, old_path TEXT, new_path TEXT,
    anticipated_sha256 TEXT NOT NULL, byte_size INTEGER NOT NULL, state TEXT NOT NULL
        CHECK (state IN ('intent','switched','finished','cancelled')),
    change_number INTEGER REFERENCES changes
) STRICT;
CREATE TABLE backup_pins (
    job TEXT, path TEXT, sha256 TEXT,
    PRIMARY KEY (job, path)
) STRICT;
CREATE INDEX backup_pin_lookup ON backup_pins(path, sha256);

CREATE TABLE legacy_revisions (
    commit_id TEXT PRIMARY KEY, position INTEGER NOT NULL UNIQUE, change_id TEXT,
    time TEXT NOT NULL, message TEXT NOT NULL, is_root INTEGER NOT NULL CHECK (is_root IN (0,1))
) STRICT;
CREATE INDEX legacy_change ON legacy_revisions(change_id) WHERE change_id IS NOT NULL;
CREATE TABLE legacy_parents (
    commit_id TEXT REFERENCES legacy_revisions, position INTEGER, parent_id TEXT NOT NULL REFERENCES legacy_revisions,
    PRIMARY KEY (commit_id, position)
) STRICT;
CREATE TABLE unrecorded_revisions (commit_id TEXT PRIMARY KEY REFERENCES legacy_revisions) STRICT;
CREATE TABLE change_items (
    change_number INTEGER REFERENCES changes, position INTEGER, object_kind TEXT NOT NULL, object_id TEXT,
    path TEXT, before TEXT CHECK (json_valid(before)), after TEXT CHECK (json_valid(after)),
    PRIMARY KEY (change_number, position)
) STRICT;
CREATE TABLE legacy_audit (
    year INTEGER PRIMARY KEY CHECK (year BETWEEN 0 AND 9999)
) STRICT;
CREATE TABLE audit_events (
    id TEXT PRIMARY KEY, legacy_year INTEGER REFERENCES legacy_audit, legacy_position INTEGER, raw BLOB,
    body TEXT NOT NULL CHECK (json_type(body) = 'object'), change_number INTEGER NOT NULL REFERENCES changes,
    kind TEXT GENERATED ALWAYS AS (body ->> '$.kind') STORED NOT NULL,
    time TEXT GENERATED ALWAYS AS (body ->> '$.time') STORED NOT NULL,
    actor TEXT GENERATED ALWAYS AS (coalesce(body ->> '$.actor', body ->> '$.reviewer', body ->> '$.finished_by.actor')) STORED,
    entry_id TEXT GENERATED ALWAYS AS (body ->> '$.entry_id') STORED,
    rule_id TEXT GENERATED ALWAYS AS (body ->> '$.rule_id') STORED,
    statement_id TEXT GENERATED ALWAYS AS (body ->> '$.statement.id') STORED,
    statement_source TEXT GENERATED ALWAYS AS (body ->> '$.statement.source') STORED,
    verdict_for TEXT GENERATED ALWAYS AS (body ->> '$.line_id') STORED,
    review_issue_id TEXT GENERATED ALWAYS AS (body ->> '$.review_issue_id') STORED,
    reply_to TEXT GENERATED ALWAYS AS (body ->> '$.reply_to') STORED,
    operation_id TEXT GENERATED ALWAYS AS (coalesce(body ->> '$.operation_id', body ->> '$.request_id', body ->> '$.draft_id')) STORED,
    recorded_change_id TEXT GENERATED ALWAYS AS (coalesce(body ->> '$.change_id', body ->> '$.baseline.change_id')) STORED,
    recorded_commit_id TEXT GENERATED ALWAYS AS (coalesce(body ->> '$.commit', body ->> '$.baseline.checkpoint')) STORED,
    resolved_revision TEXT REFERENCES legacy_revisions,
    CHECK (body ->> '$.id' IS id),
    UNIQUE (legacy_year, legacy_position),
    CHECK ((legacy_year IS NULL AND legacy_position IS NULL AND raw IS NULL)
        OR (legacy_year IS NOT NULL AND legacy_position IS NOT NULL AND raw IS NOT NULL))
) STRICT;
CREATE INDEX audit_entry ON audit_events(entry_id, kind, legacy_year, legacy_position);
CREATE INDEX audit_rule ON audit_events(rule_id, kind);
CREATE INDEX audit_statement_source ON audit_events(statement_source) WHERE kind='statement';
CREATE INDEX audit_verdict ON audit_events(verdict_for);
CREATE INDEX audit_review ON audit_events(review_issue_id, legacy_year, legacy_position);
CREATE INDEX audit_actor ON audit_events(actor, legacy_year, legacy_position);
CREATE INDEX audit_operation ON audit_events(kind, operation_id);
CREATE TABLE review_diffs (
    audit_id TEXT REFERENCES audit_events, parent_position INTEGER, patch TEXT,
    PRIMARY KEY (audit_id, parent_position)
) STRICT;
CREATE TABLE review_objects (
    sha256 TEXT PRIMARY KEY CHECK (length(sha256)=64 AND sha256 NOT GLOB '*[^0-9a-f]*'),
    byte_size INTEGER NOT NULL CHECK (byte_size BETWEEN 0 AND 26214400)
) STRICT;
CREATE TABLE review_evidence (
    revision TEXT REFERENCES legacy_revisions, path TEXT, sha256 TEXT REFERENCES review_objects,
    status TEXT NOT NULL CHECK (status IN ('available','oversized','unavailable')),
    CHECK ((status='available') = (sha256 IS NOT NULL)),
    PRIMARY KEY (revision, path)
) STRICT;
CREATE TABLE audit_subjects (
    audit_id TEXT REFERENCES audit_events, role TEXT, position INTEGER, subject TEXT NOT NULL,
    PRIMARY KEY (audit_id, role, position)
) STRICT;
CREATE INDEX audit_subject ON audit_subjects(subject, role);
CREATE TABLE operation_receipts (
    kind TEXT, operation_id TEXT, audit_id TEXT UNIQUE REFERENCES audit_events,
    request_hash TEXT, result TEXT NOT NULL CHECK (json_type(result) = 'object'),
    PRIMARY KEY (kind, operation_id)
) STRICT;
CREATE TABLE entry_origins (
    entry_id TEXT PRIMARY KEY REFERENCES object_ids,
    first_root INTEGER NOT NULL CHECK (first_root IN (0,1)),
    first_revision TEXT REFERENCES legacy_revisions, addition_time TEXT,
    addition_audit_id TEXT REFERENCES audit_events, addition_change INTEGER REFERENCES changes,
    CHECK (first_root = 0 OR (first_revision IS NOT NULL AND addition_time IS NULL))
) STRICT;

CREATE TRIGGER changes_immutable BEFORE UPDATE ON changes BEGIN SELECT raise(ABORT, 'Immutable history'); END;
CREATE TRIGGER changes_retained BEFORE DELETE ON changes BEGIN SELECT raise(ABORT, 'Immutable history'); END;
CREATE TRIGGER change_items_immutable BEFORE UPDATE ON change_items BEGIN SELECT raise(ABORT, 'Immutable history'); END;
CREATE TRIGGER change_items_retained BEFORE DELETE ON change_items BEGIN SELECT raise(ABORT, 'Immutable history'); END;
CREATE TRIGGER audit_events_immutable BEFORE UPDATE ON audit_events BEGIN SELECT raise(ABORT, 'Immutable history'); END;
CREATE TRIGGER audit_events_retained BEFORE DELETE ON audit_events BEGIN SELECT raise(ABORT, 'Immutable history'); END;

CREATE TRIGGER receipts_immutable BEFORE UPDATE ON operation_receipts BEGIN SELECT raise(ABORT, 'Immutable receipt'); END;
CREATE TRIGGER receipts_retained BEFORE DELETE ON operation_receipts BEGIN SELECT raise(ABORT, 'Immutable receipt'); END;
