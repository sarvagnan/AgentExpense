-- Shared by complete expense documents and single-entry correction reads.
SELECT e.id, e.path, e.position,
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
    ) AS body
FROM entries e
