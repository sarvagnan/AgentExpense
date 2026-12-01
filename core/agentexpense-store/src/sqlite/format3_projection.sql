-- Assemble the compatibility documents from the normalized rows. Replacing
-- null placeholders preserves the original field order in each object.
WITH wanted(path) AS (SELECT value FROM json_each(?1))
SELECT 'ledger.json', json_set(body,'$.extensions',json((
    SELECT json_group_object(name,json_object('ask',json(iif(ask,'true','false'))) ORDER BY position)
    FROM extensions
))) FROM ledger_settings WHERE ?1 IS NULL OR 'ledger.json' IN wanted
UNION ALL
SELECT 'data/accounts.json', json_object(
    'commodities',json((SELECT json_group_array(directive ORDER BY position) FROM commodity_directives)),
    'accounts',json((SELECT json_group_object(a.name,json(
        CASE WHEN json_type(a.body,'$.aliases') IS NULL THEN a.body ELSE json_set(a.body,'$.aliases',json((
            SELECT json_group_array(alias ORDER BY position) FROM account_aliases WHERE account_id=a.id
        ))) END
    ) ORDER BY a.position) FROM accounts a))
) WHERE ?1 IS NULL OR 'data/accounts.json' IN wanted
UNION ALL
SELECT d.path, (SELECT json_group_array(json(
    json_set(
        CASE WHEN json_type(e.body,'$.references')='object' THEN json_set(e.body,'$.references."order-id"',json((
            SELECT json_group_array(value ORDER BY position) FROM entry_order_ids WHERE entry_id=e.id
        ))) ELSE e.body END,
        '$.notes',json((SELECT json_group_array(note ORDER BY position) FROM entry_notes WHERE entry_id=e.id)),
        '$.evidence',json((SELECT json_group_array(source ORDER BY position) FROM evidence_citations WHERE entry_id=e.id)),
        '$.postings',json((SELECT json_group_array(json(json_set(p.body,'$.account',a.name)) ORDER BY p.position)
            FROM entry_postings p JOIN accounts a ON a.id=p.account_id WHERE p.entry_id=e.id)),
        '$.extensions',json((SELECT json_group_object(x.name,json(v.body) ORDER BY x.position)
            FROM extensions x LEFT JOIN entry_extensions v ON v.name=x.name AND v.entry_id=e.id)),
        '$."possible-duplicate-of"',json((SELECT json_group_array(json_object('id',other_id,'reason',reason) ORDER BY position)
            FROM duplicate_links WHERE entry_id=e.id))
    )
) ORDER BY e.position) FROM entries e WHERE e.path=d.path)
FROM documents d WHERE d.path GLOB 'data/expenses/*.json' AND (?1 IS NULL OR d.path IN wanted)
UNION ALL
SELECT 'data/forecast.json', (SELECT json_group_array(json(
    json_set(
        CASE WHEN json_type(r.body,'$.references')='object' THEN json_set(r.body,'$.references."order-id"',json((
            SELECT json_group_array(value ORDER BY position) FROM rule_order_ids WHERE rule_id=r.id
        ))) ELSE r.body END,
        '$.notes',json((SELECT json_group_array(note ORDER BY position) FROM rule_notes WHERE rule_id=r.id)),
        '$.evidence',json((SELECT json_group_array(source ORDER BY position) FROM evidence_citations WHERE rule_id=r.id)),
        '$.postings',json((SELECT json_group_array(json(json_set(p.body,'$.account',a.name)) ORDER BY p.position)
            FROM rule_postings p JOIN accounts a ON a.id=p.account_id WHERE p.rule_id=r.id)),
        '$.bill',json((SELECT json_set(b.body,'$.evidence',json((
            SELECT json_group_array(source ORDER BY position) FROM evidence_citations WHERE bill_id=r.id
        ))) FROM rule_bills b WHERE b.rule_id=r.id)),
        '$.origin',json((SELECT json_set(r.body -> '$.origin','$."entry-ids"',json((
            SELECT json_group_array(entry_id ORDER BY position) FROM rule_origin_entries WHERE rule_id=r.id
        ))) WHERE json_type(r.body,'$.origin')='object')),
        '$.removal',json((SELECT json_set(r.body -> '$.removal','$."entry-ids"',json((
            SELECT json_group_array(entry_id ORDER BY position) FROM rule_removal_entries WHERE rule_id=r.id
        ))) WHERE json_type(r.body,'$.removal')='object'))
    )
) ORDER BY r.position) FROM rules r)
WHERE ?1 IS NULL OR 'data/forecast.json' IN wanted
UNION ALL
SELECT 'data/card-statements.json', (SELECT json_group_array(json(
    json_set(
        CASE WHEN s.kind='bank' THEN json_set(s.body,'$.members',json((
            SELECT json_group_array(json(json_set(m.body,'$."review-candidates"',json((
                SELECT json_group_array(entry_id ORDER BY position) FROM statement_review_candidates
                WHERE statement_id=s.id AND row_position=m.position
            )))) ORDER BY m.position) FROM balance_statement_rows m WHERE m.statement_id=s.id
        ))) ELSE s.body END,
        '$.source',(SELECT source FROM evidence_citations WHERE statement_id=s.id),'$.account',a.name
    )
) ORDER BY s.position) FROM statements s JOIN accounts a ON s.account_id=a.id)
WHERE ?1 IS NULL OR 'data/card-statements.json' IN wanted
UNION ALL
SELECT path, json_object('never-automatic',json((
    SELECT json_group_array(prefix ORDER BY position) FROM never_automatic
))) FROM documents WHERE path='data/recurring-settings.json' AND (?1 IS NULL OR path IN wanted)
UNION ALL
SELECT path, (SELECT json_group_array(json(body) ORDER BY position) FROM trash)
FROM documents WHERE path='data/trash.json' AND (?1 IS NULL OR path IN wanted)
ORDER BY 1
