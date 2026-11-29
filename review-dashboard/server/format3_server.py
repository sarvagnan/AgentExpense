"""The server's explicit SQLite adapter and post-commit Queue projection."""
from contextlib import ExitStack, contextmanager
from dataclasses import replace
import secrets
from threading import local

from format3_store import connect, pinned_export, revision
from ledger_lock import ledger_lock
from ledger_manifest import ACTIVATION

_thread = local()


def write_store(root):
    if (root / ACTIVATION / 'update').exists():
        raise ValueError('The ledger is in maintenance during a release update.')
    cached = getattr(_thread, 'backend', None)
    return cached[1] if cached and cached[0] == root else connect(root)


def initialize(root, drafts, *, retain=False):
    with ledger_lock(root):
        store = connect(root)
        store.recover_evidence()
        store.validate()
        finish_drafts(store, drafts)
        if retain:
            _thread.backend = root, store


@contextmanager
def read_settings(settings):
    with pinned_export(settings.ledger) as generation:
        yield replace(settings, ledger=generation)


def committed(settings):
    from ledger_check import committed as check
    from data_refresh import get
    result = {}
    if refresh := get(settings.ledger):
        try:
            refresh.tick()
        except Exception:
            # The receipt has committed. The worker can retry the publication.
            import logging
            logging.getLogger(__name__).exception('SQLite data publication deferred')
        result = refresh.result({})
    check(settings.ledger)
    return result


def change_name(settings, name):
    from audit import stamp
    with ledger_lock(settings.ledger):
        store = write_store(settings.ledger)
        versions, documents = store.snapshot()
        result = store.apply(dict(family='setup', command=dict(action='change_name', name=name)),
                             dict(versions={'ledger': versions['ledger']}, documents=documents,
                                  setup=dict(change_id='', canonical_manifest=True)),
                             dict(time=stamp(), actor='user', operation_id=secrets.token_hex(16),
                                  audit_id=secrets.token_hex(16)))
        identity = revision(settings.ledger)
    return {**result, 'commit_id': identity, **committed(settings)}


def finish_drafts(store, drafts):
    """Replay only durable results suited to the draft or receipt being recovered."""
    for draft in drafts.all(include_discarded=True):
        if draft.get('trashed_at') or draft.get('intake_complete'):
            continue
        saved = next(((row, result) for row, result in store.receipts(draft['id'])
                      if (row.get('kind') == 'draft' and row.get('outcome') == 'added')
                      or (row.get('kind') == 'rule' and result.get('entry_id'))), None)
        reading = draft.get('receipt_reading', {})
        receipt = next(((row['receipt'], result) for row, result in store.receipts(reading['operation_id'])
                        if row.get('kind') == 'correction' and row.get('receipt')), None) if reading.get('operation_id') else None
        with drafts.mutex:
            latest = drafts.get(draft['id'], include_discarded=True)
            if saved is not None and latest['state'] != 'added':
                row, result = saved
                if row.get('incarnation'):
                    result = {**result, 'commit_id': f'{row["incarnation"]}-{row["change_number"]:020}'}
                drafts.completed(latest, result)
            if receipt and latest.get('receipt_reading', {}).get('state') in ('reading', 'ready', 'question', 'queued'):
                details, result = receipt
                choice = details['choice']
                latest['receipt_reading'].update(
                    state='done', choice=choice, result=result,
                    message='Entry kept. Receipt notes saved.' if choice == 'keep' else 'Receipt details saved.')
                drafts.put(latest)


@contextmanager
def retention_reader(retention, settings):
    import json
    from retention_service import Retention

    with read_settings(settings) as reader:
        service = Retention(reader, retention.drafts, retention.clock)
        service.statements = retention.statements
        rows = json.loads((reader.ledger / 'ledger-format3.json').read_bytes())['tables']['entry_origins']
        service.history.initial.update(row['entry_id'] for row in rows if row['first_root'])
        service.history.times.update((row['entry_id'], row['addition_time']) for row in rows if row['addition_time'])
        yield service


def set_time_limits(settings, retention, operation, body):
    from draft_time import client_context, saved_local
    from retention_service import digest, utc

    allowed = {'action', 'reason', 'limits', 'confirmation_token', 'client_time', 'client_zone'}
    if body.get('action') != 'settings' or set(body) - allowed:
        raise ValueError('This retention operation needs a format 3 writer.')
    reason = body.get('reason', '')
    if not isinstance(reason, str) or len(reason) > 10000:
        raise ValueError('Enter a short reason')
    request_hash = digest(body)
    when = utc(retention.clock).isoformat()
    local = client_context(body.get('client_time'), body.get('client_zone'))
    with ledger_lock(settings.ledger), ExitStack() as reader_lease:
        store = write_store(settings.ledger)
        for event, result in store.receipts(operation):
            if event.get('retention_action') == 'settings-changed' and event.get('request_hash') == request_hash:
                return {**result, 'replayed': True}
            raise ValueError('This operation id was used for a different action')
        versions, documents = store.snapshot()
        reader = reader_lease.enter_context(retention_reader(retention, settings))
        key = versions['ledger'].split('/')
        if reader.settings.ledger.name != f'{key[1]}-{int(key[-1]):020}':
            raise ValueError('The ledger changed before the time limits could be applied.')
        projection = {reader.settings.ledger / path: value for path, value in documents.items()}
        preview = reader.preview(body.get('limits'), documents=projection)
        if preview['move_to_trash'] or preview['remove_now']:
            raise ValueError('These time limits need format 3 Queue and Trash cleanup.')

        def check_expiry():
            _, _, token = reader.affected_limits(preview['after'], preview['before'], projection, utc(reader.clock))
            if token != preview['confirmation_token']:
                raise ValueError('These time limits need format 3 Queue and Trash cleanup.')

        command = dict(action='set_time_limits', limits=body['limits'], reason=reason,
                       confirmation_token=body.get('confirmation_token'), request_hash=request_hash)
        result = store.apply(dict(family='retention', command=command),
                             dict(versions={'ledger': versions['ledger']}, documents=documents, retention=preview),
                             dict(time=when, **local, actor='user', operation_id=operation,
                                  audit_id=secrets.token_hex(16), saved_local=saved_local(dict(created_at=when, **local))),
                             before_apply=check_expiry)
    return {**result, **committed(settings)}
