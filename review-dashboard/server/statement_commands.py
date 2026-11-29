"""Project checked reader facts and persist one statement plan under the lock."""
from functools import cache
import shutil

from add_edit_commands import relative_documents
from audit import append, audit_path, event, records
from rules_commands import ledger_facts
from statement_readers import movement_start
from store import commodities, commodity_directive, currency_codes, dump, empty_entry, entries, new_id, validate
from write_commands import plan_format2, versions


def file_version(path):
    try:
        return repr((path.resolve(), *[(s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
                                       for s in (path.lstat(), path.stat())]))
    except FileNotFoundError:
        return 'missing'


def matched_id(item):
    choice = item['decision']
    if choice and choice['action'] == 'match':
        return choice.get('entry_id')
    return item['entry_id'] if not choice or choice['action'] == 'conversion' else None


def conversion_facts(item, entry, account, bank):
    from statement_rules import conversion_allocation

    choice = item['decision']
    if item['rule'] != 'foreign_currency' or (choice or {}).get('action') != 'conversion' and (bank or choice):
        return item
    if entry is None:
        return item
    try:
        currency, old, shares = conversion_allocation(entry, item['row'], account)
    except ValueError as error:
        return {**item, 'conversion': {'error': str(error)}}
    return {**item, 'conversion': {'shares': shares, 'prior_amount': f'{abs(old):.2f}', 'currency': currency}}


def apply_plan(tx, documents, lock_fd, *, account, label, currency, upload, upload_version, target, reconciliation):
    from ledger_manifest import read_manifest
    from rules_service import ignored_entries
    from statements import StaleChecklist, fingerprint

    root, session = tx.root, tx.draft
    statement, checklist = session['statement'], session['plan']['items']
    source = str(target.relative_to(root))
    reconciliation_name = str(reconciliation.relative_to(root))
    upload_name = str(upload.relative_to(root))
    bank = statement.get('kind') == 'bank'
    expected = {**versions(root, tx.baseline), 'statement-checklist': session['fingerprint'],
                upload_name: upload_version, source: 'missing', reconciliation_name: 'missing',
                'statement-paths': repr((target.resolve(), reconciliation.resolve()))}

    def current(_=None):
        return {**versions(root), 'statement-checklist': fingerprint(root), upload_name: file_version(upload),
                source: file_version(target), reconciliation_name: file_version(reconciliation),
                'statement-paths': repr((target.resolve(), reconciliation.resolve()))}

    @cache
    def audit_snapshot():
        return records(root)

    def context():
        record = event('statement')
        opening = not any(p['account'] == account for e in entries(documents) for p in e['postings']) and not any(
            s['account'] == account for s in documents[root/'data/card-statements.json'])
        used = {e['id'] for e in entries(documents)}
        ids = [new_id(used)] if opening else []
        used.update(e['id'] for rows in documents.values() if isinstance(rows, list) for e in rows if 'id' in e)
        new = sum(not matched_id(i) and not (bank and (i['rule'] == 'pre_start' or i['rule'] == 'overlap'
                  and (i['decision'] or {}).get('action') == 'pending')) for i in checklist)
        ids.extend(new_id(used) for _ in range(new + (2 if bank else 1)))
        return dict(time=record['time'], audit_id=record['id'], operation_id=session['id'], actor='user',
                    new_ids={'entry': ids})

    def snapshot():
        actual = entries(documents)
        by_id = {e['id']: e for e in actual}
        prepared = [conversion_facts(i, by_id.get(matched_id(i)), account, bank) for i in checklist]
        # W2 provides Python's Unicode tokenization for rule matching.
        forms = [dict(description=i['row']['description'], postings=(i['postings'] or []) +
                      ([{'account': i['decision'].get('account')}] if i['decision'] else [])) for i in checklist]
        payment = ledger_facts(root, documents, actual, *forms)
        state = dict(statement=statement, checklist=prepared, counts=session['plan']['counts'],
                     decisions=session['decisions'], extraction=session['extraction'], runs=session['runs'],
                     account=account, currency=currency, label=label, original_name=session['original_name'],
                     upload=upload_name, source=source, reconciliation=reconciliation_name,
                     opening_day=movement_start(statement, read_manifest(root).get('startDate')),
                     entry_template=empty_entry(root), known_commodities=sorted(commodities(documents[root/'data/accounts.json'])),
                     currencies=sorted(currency_codes()), learn_mapping=bool(session.get('learn_mapping')),
                     ignored=sorted(ignored_entries(audit_snapshot())), payment_words=payment['words'], points=payment['points'])
        return dict(versions=expected, documents=relative_documents(root, documents), statements=state)

    def persist(plan):
        from rules_service import digest

        planned_documents = {root/path: value for path, value in plan['documents'].items()}
        declarations = planned_documents[root/'data/accounts.json']
        if bank:
            first_new = len(documents[root/'data/accounts.json']['commodities'])
            declarations['commodities'][first_new:] = map(commodity_directive, declarations['commodities'][first_new:])
        audits = []
        for row in plan['audit']:
            if not row.get('rule_action'):
                audits.append(row)
                continue
            # The plan determines bill consumption; IDs and the existing canonical
            # request digest use the same providers as the reference transaction.
            row['request_hash'] = digest(dict(statement=session['id'], entry=row['entry_id'], bill=row['bill']))
            audits.append(event('rule', **row))
        audit_lines = audit_snapshot()
        result = plan['receipt']['result']
        planned_reconciliation = planned_documents.pop(reconciliation)
        if not bank:
            check_card_additions(root, documents, planned_documents, result)
        else:
            validate(planned_documents, root)
        # Validation may be slow. Pin the clean revision from the start of the
        # operation through the last read-only check before the rollback snapshot.
        if current() != expected:
            raise StaleChecklist('The ledger changed. Upload this statement again to rebuild the checklist.')
        intent, = plan['evidence']
        filed = root/intent['target']
        journal = tx.snapshot([*planned_documents, root/'expense_ledger.ledger', filed, reconciliation,
                               *(audit_path(root, row) for row in audits)])
        try:
            filed.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root/intent['upload'], filed)
            for path, document in planned_documents.items():
                dump(path, document)
            dump(reconciliation, planned_reconciliation)
            for row in audits:
                append(root, row, lines=audit_lines)
            tx.commit_statement(lock_fd, journal, result, plan['message'])
        except BaseException:
            tx.rollback(journal)
            raise
        tx.finish_saved()
        return result

    planned = plan_format2('statements', 'apply', snapshot, context, current)
    if planned is None:
        if current() != expected:
            raise StaleChecklist('The ledger changed. Upload this statement again to rebuild the checklist.')
        return None
    from agentexpense_core import WriteConflict
    try:
        return planned(persist)
    except WriteConflict as error:
        raise StaleChecklist('The ledger changed. Upload this statement again to rebuild the checklist.') from error


def check_card_additions(root, previous, proposed, result):
    """Preserve the staged helper's prefix validations without staging an entry."""
    from add_entry import check_entry

    first, count = result['changed'], result['added']
    if not count:
        return
    order = result['entry_ids'][first:first + count]
    original_links = {e['id']: e['possible-duplicate-of'] for e in entries(previous)}
    added = {}
    prefix = {**proposed, root/'data/forecast.json': previous[root/'data/forecast.json']}
    existing_years = {p for p in previous if p.parent.name == 'expenses'}
    for path, items in proposed.items():
        if path.parent.name != 'expenses':
            continue
        prefix[path] = []
        for entry in items:
            identity = entry['id']
            if identity in order:
                added[identity] = {**entry, 'rule': None, 'possible-duplicate-of': [],
                                   'evidence': [result['source']]}
            else:
                prefix[path].append({**entry, 'possible-duplicate-of': original_links.get(identity, [])})
        if not prefix[path] and path not in existing_years:
            del prefix[path]
    for identity in order:
        entry = added[identity]
        path = root/'data/expenses'/f"{entry['date'][:4]}.json"
        items = prefix.setdefault(path, [])
        index = next((i for i, row in enumerate(items) if row['date'] > entry['date']), len(items))
        items.insert(index, entry)
        # The file has been pinned and will be copied by this same plan.
        check_entry(entry, root, prefix, planned_evidence=(result['source'],))
