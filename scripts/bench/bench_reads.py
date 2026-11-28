"""Time live HTTP and lookup reads on fictional ledgers with and without Rust."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from math import ceil
import os
from pathlib import Path
import shutil
from statistics import median
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time

from bench_core import APPLICATION, DEFAULT_ENTRIES, generate_large
from fastapi.testclient import TestClient

from app import create_app
from audit import records
from core_reads import core_loader
from ledger_lock import ledger_lock
from lookups import LookupStore
from review_lookup import ReviewLookup, probe_grant
from settings import Settings
from store import ModelMemo, _model_memos, entries, load


def timings(setup, repeats, warm, save):
    samples = []
    for _ in range(repeats):
        request = setup()
        if warm:
            request()
        start = time.perf_counter()
        if save:
            samples.append(save(request))
        else:
            request()
            samples.append(time.perf_counter() - start)
    samples.sort()
    return median(samples) * 1000, samples[ceil(.95 * len(samples)) - 1] * 1000


def locked_read(root, request, hold):
    """Issue the read while a writer holds the real ledger lock before a file replacement."""
    started = Event()

    def read():
        now = time.perf_counter()
        started.set()
        request()
        return time.perf_counter() - now

    path = root/'data/accounts.json'
    staged = path.with_suffix('.bench')
    staged.write_bytes(path.read_bytes())
    with ThreadPoolExecutor(max_workers=1) as pool:
        with ledger_lock(root):
            response = pool.submit(read)
            if not started.wait(5):
                raise RuntimeError('The benchmark read did not start')
            time.sleep(hold)
            staged.replace(path)
        return response.result()


def cases(root, pinned, work):
    docs = load(root)
    actual = entries(docs)
    line = next(row for row in records(pinned) if row.get('entry_id'))
    identity = line['entry_id']
    account = next(name for name, meta in docs[root/'data/accounts.json']['accounts'].items() if meta.get('kind') == 'bank')
    settings = Settings(ledger=root, dev=True, ledger_check=False, state_dir=work/'state', dashboard_data=work/'dashboard')

    def http(method, path, **opts):
        def setup():
            # The live SaveService installs this memo for Python store reads.
            _model_memos[root.resolve()] = ModelMemo()
            client = TestClient(create_app(settings, start_worker=False))
            def request():
                response = client.request(method, path, **opts)
                response.raise_for_status()
                return response.content
            return request
        return setup

    def tool(name, arguments, *, review=False):
        def setup():
            def request():
                nonlocal lookup
                if lookup is None:
                    reviewer = None
                    if review:
                        grant = replace(probe_grant(pinned), lines=(line['id'],))
                        reviewer = ReviewLookup(root, grant)
                    lookup = LookupStore(root, cutoff=actual[-1]['date'], exclude=(actual[-1]['id'],), review=reviewer)
                result = lookup.call(name, arguments, wire_id='1')
                if isinstance(result, bytes):
                    return result
                reply = dict(jsonrpc='2.0', id=1, result=dict(
                    content=[dict(type='text', text=json.dumps(result, ensure_ascii=False))], isError=False))
                return (json.dumps(reply) + '\n').encode()
            lookup = None
            return request
        return setup

    return len(actual), {
        'Account details': http('GET', '/api/accounts/details', params={'account': account}),
        'Rule from entry': http('GET', f'/api/rules/from-entry/{identity}'),
        'Add account aliases': tool('list_accounts', {'contains': 'bank'}),
        'Review account aliases': tool('list_accounts', {'contains': 'bank'}, review=True),
        'Review entry': tool('review_entry', {'entry_id': identity}, review=True),
    }


def describe(root, work, args):
    pinned = shutil.copytree(root, work/'pinned', ignore=shutil.ignore_patterns('.lock', 'drafts'))
    size, reads = cases(root, pinned, work)
    print(f'\n{root.name} · {size} entries · {args.repeats} repetitions · {args.hold_ms:g} ms writer hold', flush=True)
    print('Each cell is p50/p95 ms. Lookup timings use the in-process tool transport.')
    phases = [('cold', False, False), ('warm', True, False), ('save cold', False, True), ('save warm', True, True)]
    for label, warm, held in phases:
        print(f'\n{label:<24} {"Core off":>18} {"Core on":>18}', flush=True)
        for endpoint, setup in reads.items():
            reported = []
            for mode in ('0', '1'):
                os.environ['EXPENSES_CORE'] = mode
                save = (lambda read: locked_read(root, read, args.hold_ms / 1000)) if held else None
                p50, p95 = timings(setup, args.repeats, warm, save)
                reported.append(f'{p50:8.3f}/{p95:<8.3f}')
            print(f'{endpoint:<24} ' + ' '.join(reported), flush=True)
    _model_memos.pop(root.resolve(), None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixture', choices=('asha', 'large', 'both'), default='both')
    parser.add_argument('--entries', type=int, default=DEFAULT_ENTRIES)
    parser.add_argument('--repeats', type=int, default=20)
    parser.add_argument('--hold-ms', type=float, default=30)
    args = parser.parse_args()
    if args.repeats < 2 or args.hold_ms <= 0:
        parser.error('Use at least two repeats and a positive writer hold.')
    os.environ['EXPENSES_CORE'] = '1'
    if not core_loader():
        parser.error('The comparison needs the development wheel. Run make core.')
    for name in ('asha', 'large') if args.fixture == 'both' else (args.fixture,):
        with TemporaryDirectory(prefix='agentexpense-bench-reads-') as temp:
            work = Path(temp)
            root = work/name
            if name == 'asha':
                shutil.copytree(APPLICATION/'fixtures/ledgers/asha', root, ignore=shutil.ignore_patterns('.lock', 'drafts'))
            else:
                generate_large(['--dir', str(root), '--entries', str(args.entries), '--no-repository'])
            describe(root, work, args)


if __name__ == '__main__':
    main()
