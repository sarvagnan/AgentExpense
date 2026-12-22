"""Run every offline test with isolated workers and optional per-test timings."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import redirect_stderr, redirect_stdout
import faulthandler
import inspect
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
from threading import Event
import time
from typing import Any
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
from test_run import ensure_root, signal_group

ensure_root()

SERVER = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(SERVER / "tests"), str(SERVER)]
# Save timing lines stay out of test output; test_save_timing attaches its own handler.
os.environ.setdefault("EXPENSES_TIMING_LOG", "0")
from persona_guard import (
    check_marks,
    is_persona_sensitive,
    install,
    activate,
    deactivate,
)


class Output(io.StringIO):
    def writeln(self, value=""):
        self.write(value + "\n")


class TimedResult(unittest.TextTestResult):
    def __init__(self, *args, watch, **kwargs):
        super().__init__(*args, **kwargs)
        self.timings = []
        self.watch = watch

    def startTest(self, test):
        self.watch(test.id(), active=True)
        self.started = time.perf_counter()
        activate(test)
        super().startTest(test)

    def stopTest(self, test):
        self.timings.append(
            {"test": test.id(), "seconds": time.perf_counter() - self.started}
        )
        violations = deactivate()
        if violations:
            try:
                raise AssertionError("\n".join(dict.fromkeys(violations)))
            except AssertionError:
                self.addFailure(test, sys.exc_info())
        super().stopTest(test)
        self.watch(f"fixtures after {test.id()}")


def cases(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from cases(item)
        else:
            yield item


def batches(suite):
    """Keep whole classes together, and whole modules with module fixtures."""
    groups = {}
    for test in cases(suite):
        module = sys.modules[type(test).__module__]
        fixtures = any(
            hasattr(module, name) for name in ("setUpModule", "tearDownModule")
        )
        key = type(test).__module__ if fixtures else test.id().rsplit(".", 1)[0]
        groups.setdefault(key, []).append(test.id())
    # Start larger batches first; no test, fixture or assertion is omitted.
    return sorted(groups.values(), key=len, reverse=True)


COUNTS = dict(
    tests=0, failures=0, errors=0, skipped=0, expectedFailures=0, unexpectedSuccesses=0
)


def register_detached_groups(registry):
    """Persist child groups before a worker can exit or lose their parent links."""
    key = "AGENTEXPENSE_TEST_GROUP_REGISTRIES"
    root = Path(os.environ["AGENTEXPENSE_TEST_ROOT"]).resolve()
    ancestors = [
        Path(path).resolve()
        for path in os.environ.get(key, "").split(os.pathsep)
        if path
    ]
    registries = [path for path in ancestors if path.is_relative_to(root)] + [registry]
    os.environ[key] = os.pathsep.join(map(str, registries))
    signature = inspect.signature(subprocess.Popen)

    class RegisteredProcess(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            self.registrations = []
            options = signature.bind(*args, **kwargs).arguments
            super().__init__(*args, **kwargs)
            if options.get("start_new_session") or options.get("process_group") == 0:
                try:
                    for path in registries:
                        registration = path / str(self.pid)
                        registration.touch()
                        self.registrations.append(registration)
                except OSError:
                    signal_group(self.pid, signal.SIGKILL)
                    raise

        def forget_exited_group(self, status):
            if (
                status is not None
                and self.registrations
                and not signal_group(self.pid, 0)
            ):
                for path in self.registrations:
                    path.unlink(missing_ok=True)
                self.registrations.clear()
            return status

        def poll(self):
            return self.forget_exited_group(super().poll())

        def wait(self, timeout=None):
            return self.forget_exited_group(super().wait(timeout))

    patch.object(subprocess, "Popen", RegisteredProcess).start()


def run_batch(folder):
    job = json.loads((folder / "job.json").read_text())
    identities = job["identities"]
    sys.path[:] = job["path"]
    install(os.environ.get("LEDGER_DIR"))
    output = Output()
    status_path = folder / "status.json"

    def watch(phase, *, active=False, finished=False):
        # Keep completed outcomes outside the worker so a timeout can resume at the next test.
        counts = {key: len(getattr(result, key)) for key in COUNTS if key != "tests"}
        state = dict(
            phase=phase,
            active=active,
            finished=finished,
            at=time.monotonic(),
            tests=result.testsRun,
            **counts,
            successful=result.wasSuccessful(),
            timings=result.timings,
            output=output.getvalue(),
            problems=[]
            if finished
            else [message for _, message in result.failures + result.errors],
        )
        status_path.with_suffix(".tmp").write_text(json.dumps(state))
        status_path.with_suffix(".tmp").replace(status_path)

    result = TimedResult(output, descriptions=True, verbosity=2, watch=watch)
    register_detached_groups(folder / "groups")
    # Keep the trace descriptor open through interpreter shutdown, including thread joins.
    trace = os.open(folder / "trace", os.O_WRONLY | os.O_CREAT, 0o600)
    faulthandler.register(signal.SIGUSR1, file=trace)
    with redirect_stdout(output), redirect_stderr(output):
        watch(f"fixture setup for {identities[0]}")
        suite = unittest.defaultTestLoader.loadTestsFromNames(identities)
        result.startTestRun()
        try:
            suite.run(result)
        finally:
            result.stopTestRun()
        result.printErrors()
        watch(f"worker shutdown after {identities[-1]}", finished=True)


def stop_worker(child, registry):
    errors = []
    try:
        if child.poll() is None:
            # Fake adapters may start a session of their own. Collect those
            # descendants before the worker exits and they are reparented.
            rows = subprocess.check_output(
                ["ps", "-axo", "pid=,ppid=,pgid="], text=True, timeout=5
            )
            processes = [
                tuple(map(int, row.split())) for row in rows.splitlines() if row.strip()
            ]
            owned = {child.pid}
            while (
                new := {pid for pid, parent, _ in processes if parent in owned} - owned
            ):
                owned.update(new)
            for pid, _, group in processes:
                if pid in owned and group != child.pid:
                    if group == pid:
                        signal_group(group, signal.SIGKILL)
                    else:
                        try:
                            os.kill(pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
    except (OSError, subprocess.SubprocessError) as exc:
        errors.append(f"Could not inspect or stop detached test children: {exc}\n")
    finally:
        signal_group(child.pid, signal.SIGKILL)
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            errors.append(f"Test worker {child.pid} did not exit after SIGKILL\n")
        for registration in registry.iterdir():
            try:
                signal_group(int(registration.name), signal.SIGKILL)
            except OSError as exc:
                errors.append(
                    f"Could not stop registered test group {registration.name}: {exc}\n"
                )
            registration.unlink(missing_ok=True)
    return "".join(errors)


def supervise(folder, timeout, stopped) -> tuple[dict[str, Any], bool, int | None, str]:
    """Own a worker's process group, including any nested make, Node or agent processes."""
    status_path = folder / "status.json"
    status_path.unlink(missing_ok=True)
    trace = folder / "trace"
    trace.unlink(missing_ok=True)
    registry = folder / "groups"
    registry.mkdir(exist_ok=True)
    started = time.monotonic()
    with (folder / "stderr").open("w") as stderr:
        child = subprocess.Popen(
            [sys.executable, __file__, "--batch", str(folder)],
            start_new_session=True,
            stdout=stderr,
            stderr=stderr,
        )
        timed_out = False
        try:
            while not stopped.is_set():
                try:
                    child.wait(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    state = (
                        json.loads(status_path.read_text())
                        if status_path.exists()
                        else {}
                    )
                    limit = min(timeout, 30) if state.get("finished") else timeout
                    if time.monotonic() - state.get("at", started) >= limit:
                        timed_out = True
                        if status_path.exists() and child.poll() is None:
                            child.send_signal(signal.SIGUSR1)
                            try:
                                child.wait(timeout=0.2)
                            except subprocess.TimeoutExpired:
                                pass
                        break
        finally:
            cleanup_error = stop_worker(child, registry)
    state = json.loads(status_path.read_text()) if status_path.exists() else {}
    diagnostics = "".join(
        path.read_text(errors="replace")
        for path in (trace, folder / "stderr")
        if path.exists()
    )
    return state, timed_out, child.returncode, diagnostics + cleanup_error


def complete_batch(identities, folder, timeout, stopped):
    folder.mkdir()
    results = []
    while identities and not stopped.is_set():
        (folder / "job.json").write_text(
            json.dumps(dict(identities=identities, path=sys.path))
        )
        result: dict[str, Any]
        result, timed_out, returncode, diagnostics = supervise(folder, timeout, stopped)
        if result.get("finished") and not timed_out and returncode == 0:
            if diagnostics:
                print(diagnostics, end="", file=sys.stderr, flush=True)
            results.append(result)
            break
        if not result:
            result = dict(
                COUNTS,
                phase=f"worker startup for {identities[0]}",
                active=False,
                timings=[],
                output="",
                problems=[],
            )
        completed = {item["test"] for item in result["timings"]}
        identities = [identity for identity in identities if identity not in completed]
        reason = "stalled" if timed_out else f"exited with status {returncode}"
        print(
            f"Server test {reason}: {result['phase']}\n{diagnostics}",
            end="",
            file=sys.stderr,
            flush=True,
        )
        result["output"] += "".join(result["problems"])
        result.update(
            tests=len(completed), errors=result["errors"] + 1, successful=False
        )
        if result["active"] and result["phase"] in identities:
            blocked = [result["phase"]]
            identities.remove(result["phase"])
        else:
            blocked, identities = identities, []
        for index, identity in enumerate(blocked):
            result["timings"].append(
                {
                    "test": identity,
                    "seconds": timeout if timed_out and index == 0 else 0,
                }
            )
        result["tests"] += len(blocked)
        results.append(result)
    return results


def run_batches(groups, workers):
    expected = Counter(identity for group in groups for identity in group)
    totals = COUNTS.copy()
    successful, timings = True, []
    timeout = int(os.environ.get("EXPENSES_TEST_TIMEOUT", "3600"))
    if timeout < 1:
        raise ValueError("EXPENSES_TEST_TIMEOUT must be positive")
    stopped = Event()
    with (
        tempfile.TemporaryDirectory(prefix="expense-server-worker-") as directory,
        ThreadPoolExecutor(workers) as executor,
    ):
        futures = [
            executor.submit(
                complete_batch, group, Path(directory) / str(index), timeout, stopped
            )
            for index, group in enumerate(groups)
        ]
        try:
            for future in as_completed(futures):
                for result in future.result():
                    print(result["output"], end="", flush=True)
                    for key in totals:
                        totals[key] += result[key]
                    successful &= result["successful"]
                    timings.extend(result["timings"])
        finally:
            stopped.set()
    actual = Counter(item["test"] for item in timings)
    if actual != expected:
        successful = False
        totals["errors"] += 1
        print(
            "ERROR: executed test inventory differs from complete discovery",
            file=sys.stderr,
        )
    return dict(**totals, successful=bool(successful), timings=timings)


def main():
    destination = os.environ.get("EXPENSES_TEST_TIMINGS")
    ledger = Path(os.environ.get("LEDGER_DIR", "ledger")).resolve()
    if destination:
        target = Path(destination.replace("{persona}", ledger.name)).resolve()
        if not target.is_relative_to(Path("/tmp").resolve()):
            raise ValueError("Test timing artifacts must stay under /tmp")
    workers = int(os.environ.get("EXPENSES_TEST_WORKERS", "2"))
    if workers < 1:
        raise ValueError("EXPENSES_TEST_WORKERS must be positive")
    started = time.perf_counter()
    suite = unittest.defaultTestLoader.discover(str(SERVER / "tests"))
    check_marks(SERVER / "tests")
    discovered = list(cases(suite))
    mode = os.environ.get("SERVER_TESTS", "all")
    if mode not in ("all", "persona"):
        raise ValueError("SERVER_TESTS must be all or persona")
    chosen = (
        discovered
        if mode == "all"
        else [test for test in discovered if is_persona_sensitive(test)]
    )
    if not chosen:
        raise ValueError("The selected server test inventory is empty")
    suite = unittest.TestSuite(chosen)
    groups = batches(suite)
    # EXPENSES_TEST_SHARD=2/4 runs the second quarter, to split the suite between machines.
    if shard := os.environ.get("EXPENSES_TEST_SHARD"):
        part, parts = map(int, shard.split("/"))
        if not 1 <= part <= parts:
            raise ValueError("EXPENSES_TEST_SHARD must be K/N with 1 <= K <= N")
        groups = groups[part - 1 :: parts]
    # Scheduler contracts create their own two-worker pools. Run them only after
    # the ordinary pool closes, keeping the number of active tests bounded.
    contracts = [group for group in groups if group[0].startswith("test_runner.")]
    groups = [group for group in groups if group not in contracts]
    workers = min(workers, max(1, len(groups)))
    print(
        f"Running {mode} offline inventory: {len(chosen)} of {len(discovered)} tests in {workers} isolated worker processes",
        flush=True,
    )
    result = run_batches(groups, workers)
    if contracts:
        contract_result = run_batches(contracts, 1)
        for key in (
            "tests",
            "failures",
            "errors",
            "skipped",
            "expectedFailures",
            "unexpectedSuccesses",
        ):
            result[key] += contract_result[key]
        result["successful"] &= contract_result["successful"]
        result["timings"].extend(contract_result["timings"])
    result.update(
        persona=ledger.name,
        mode=mode,
        discovered=len(discovered),
        seconds=time.perf_counter() - started,
        workers=workers,
    )
    print(f"\nRan {result['tests']} tests in {result['seconds']:.3f}s\n")
    details = ", ".join(
        f"{name}={result[name]}"
        for name in (
            "failures",
            "errors",
            "skipped",
            "expectedFailures",
            "unexpectedSuccesses",
        )
        if result[name]
    )
    print(
        ("OK" if result["successful"] else "FAILED")
        + (f" ({details})" if details else "")
    )
    if destination:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(result, indent=2) + "\n")
    return not result["successful"]


if __name__ == "__main__":
    if sys.argv[1:2] == ["--batch"]:
        run_batch(Path(sys.argv[2]))
    else:
        sys.exit(main())
