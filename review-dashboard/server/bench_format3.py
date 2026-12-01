"""Time format 3 saves on an activated disposable ledger (the R0 cost budget).

Activates a copy of the asha fixture, or a generated large fictional ledger, in /tmp and
times, through the real server and its worker: startup (recovery and validation), the
first export (cold) and a repeated one (warm), the first save after startup, saves with
the publication keeping up (save p50/p95, lock wait, commit to fresh view), and rapid saves
while publication is slowed (coalescing). Format 3 saves only rename and time limits so far,
so every save is a rename. Fictional data only; nothing touches the network.

    uv run --locked --offline --project review-dashboard/server python review-dashboard/server/bench_format3.py \\
        [--fixture asha|large] [--entries N] [--saves 20] [--slow 1.0]
"""
import argparse
from contextlib import ExitStack, redirect_stdout
import io
import json
import logging
import math
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

SERVER = Path(__file__).resolve().parent
APPLICATION = SERVER.parents[1]
sys.path[:0] = [str(SERVER), str(APPLICATION / 'scripts'), str(APPLICATION / 'scripts/ledger'), str(APPLICATION / 'scripts/fixtures')]


def percentile(values, fraction):
    ordered = sorted(values)
    return ordered[max(math.ceil(fraction * len(ordered)) - 1, 0)]


def summary(values):
    return f'{statistics.median(values) * 1000:.0f} / {percentile(values, .95) * 1000:.0f} ms'


def ledger(root, fixture, entries):
    target = root / 'ledger'
    if fixture == 'large':
        import generate_large
        with redirect_stdout(io.StringIO()):
            return generate_large.main(['--dir', str(target), *(['--entries', str(entries)] if entries else [])])
    shutil.copytree(APPLICATION / 'fixtures/ledgers' / fixture, target, ignore=shutil.ignore_patterns('expense_ledger.ledger'))
    (target / '.gitignore').write_text('/drafts/\n/.lock\n/expense_ledger.ledger\n')
    jj = ['jj', '--config', 'user.name="Bench"', '--config', 'user.email="bench@example.invalid"']
    subprocess.run([*jj, 'git', 'init', '--colocate', str(target)], check=True, capture_output=True)
    subprocess.run([*jj, '-R', str(target), 'commit', '-m', 'Fixture'], check=True, capture_output=True)
    subprocess.run([*jj, '-R', str(target), 'bookmark', 'set', 'main', '-r', '@-'], check=True, capture_output=True)
    return target


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--fixture', choices=('asha', 'large'), default='asha')
    parser.add_argument('--entries', type=int)
    parser.add_argument('--saves', type=int, default=20)
    parser.add_argument('--slow', type=float, default=1.0, help='seconds added to each publication build')
    args = parser.parse_args(argv)
    os.environ.update(PYTHONDONTWRITEBYTECODE='1', npm_config_update_notifier='false', EXPENSES_TIMING_LOG='0')
    root = Path(tempfile.mkdtemp(prefix='agentexpense-bench-format3-', dir='/tmp'))
    lines, rows = [], []
    try:
        from format3_activation import activate
        from format3_store import pinned_export
        target = ledger(root, args.fixture, args.entries)
        started = time.perf_counter()
        with redirect_stdout(io.StringIO()):
            activate(target)
        rows.append(('Activation', f'{time.perf_counter() - started:.2f} s'))
        from audit import stamp
        from ledger_writer import LedgerWriter
        import secrets
        with LedgerWriter(target).session() as session:  # A new revision, so the first export is cold.
            started = time.perf_counter()
            session.plan('setup', dict(action='change_name', name='Bench cold'),
                         lambda: dict(versions=session.versions('ledger'), documents=session.documents(),
                                      setup=dict(change_id='', canonical_manifest=True)),
                         lambda: dict(time=stamp(), actor='user', operation_id=secrets.token_hex(16),
                                      audit_id=secrets.token_hex(16)), key='bench')()
            rows.append(('Save without the server (cold handle, no publication)', f'{(time.perf_counter() - started) * 1000:.0f} ms'))
        for label in ('Export, cold', 'Export, warm'):
            started = time.perf_counter()
            with pinned_export(target):
                pass
            rows.append((label, f'{(time.perf_counter() - started) * 1000:.0f} ms'))
        os.environ['DASHBOARD_DATA_DIR'] = str(root / 'dashboard')
        from fastapi.testclient import TestClient
        from app import create_app
        from settings import Settings
        import save_timing

        class Capture(logging.Handler):
            def emit(self, record):
                lines.append(record.save_timing)
        handler = Capture(logging.INFO)
        save_timing.LOG.addHandler(handler)
        settings = Settings(application=APPLICATION, ledger=target, dashboard_data=root / 'dashboard',
                            state_dir=root / 'state', dev=True, old_ledger=None, ledger_check=False)
        with ExitStack() as stack:
            started = time.perf_counter()
            client = stack.enter_context(TestClient(create_app(settings, start_worker=True)))
            rows.append(('Server startup (recovery, validation)', f'{time.perf_counter() - started:.2f} s'))
            refresh = client.app.state.data_refresh

            def idle(revision=None):
                status = refresh.wait_idle(600) and refresh.status()
                if not status or revision and (status['ready'] != revision or status['data_stale']):
                    raise RuntimeError('The saved revision was not published')

            def save(name):
                started = time.perf_counter()
                response = client.post('/api/settings/name', json={'name': name})
                if response.status_code != 200:
                    raise RuntimeError(f'{response.status_code} {response.text[:300]}')
                return time.perf_counter() - started, response.json()['commit_id']
            idle()
            elapsed, saved = save('Bench first')
            rows.append(('First save after startup', f'{elapsed * 1000:.0f} ms'))
            idle(saved)
            saves, fresh, waits = [], [], []
            for index in range(args.saves):
                elapsed, saved = save(f'Bench {index}')
                idle(saved)  # Commit to fresh view of exactly this save.
                saves.append(elapsed)
                fresh.append(refresh.fresh_seconds)
                waits.append(lines[-1]['steps'].get('lock_wait', 0.0))
            rows += [('Save, publication keeping up (p50 / p95)', summary(saves)),
                     ('Lock wait (p50 / p95)', summary(waits)),
                     ('Commit to fresh view (p50 / p95)', summary(fresh))]
            original, builds = refresh.runner, []

            def slow(candidate):
                builds.append(candidate['commit'])
                time.sleep(args.slow)
                original(candidate)
            refresh.runner = slow
            rapid = [save(f'Rapid {index}') for index in range(args.saves)]
            started = time.perf_counter()
            idle(rapid[-1][1])
            rows += [(f'Rapid saves, publication +{args.slow:g} s (p50 / p95)', summary([e for e, _ in rapid])),
                     ('Rapid saves: builds for saves', f'{len(builds)} for {args.saves}'),
                     ('Rapid saves: last commit to fresh view', f'{refresh.fresh_seconds:.2f} s'),
                     ('Rapid saves: drain after the last save', f'{time.perf_counter() - started:.2f} s')]
        save_timing.LOG.removeHandler(handler)
        print(f'# Format 3 save cost ({args.fixture}{f", {args.entries} entries" if args.entries else ""}, {args.saves} saves)\n')
        print('| Measure | Value |\n|---|---|')
        for label, value in rows:
            print(f'| {label} | {value} |')
        print('\nMilliseconds are median / 95th percentile (nearest rank). Every save is a rename through the seam.')
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == '__main__':
    main()
