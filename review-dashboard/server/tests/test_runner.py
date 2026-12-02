"""Worker scheduling preserves discovery, fixtures and unittest failure outcomes."""

from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
import importlib
import io
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

from run_tests import batches, run_batches


class RunnerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(
            prefix="expense-runner-test-",
            dir=os.environ.get("EXPENSES_TEST_TMP", "/tmp"),
        )
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        sys.path.insert(0, str(self.root))
        self.addCleanup(sys.path.remove, str(self.root))

    def module(self, source):
        name = "fictional_runner_" + uuid.uuid4().hex
        (self.root / (name + ".py")).write_text(source)
        importlib.invalidate_caches()
        module = importlib.import_module(name)
        self.addCleanup(sys.modules.pop, name, None)
        return module

    def test_workers_keep_complete_classes_module_fixtures_and_every_test(self):
        log = self.root / "fixtures.jsonl"
        common = f"""import json, os, unittest
from unittest.mock import patch

def record(event):
    with open({str(log)!r}, 'a') as out:
        out.write(json.dumps(dict(event=event, pid=os.getpid())) + '\\n')
"""
        first = self.module(
            common
            + """
def setUpModule(): record('module start')
def tearDownModule(): record('module end')
class First(unittest.TestCase):
    @classmethod
    def setUpClass(cls): record('class start')
    @classmethod
    def tearDownClass(cls): record('class end')
    def test_one(self):
        record('one')
        with patch.dict(os.environ, {'EXPENSES_RUNNER_FIXTURE': 'first'}):
            self.assertEqual(os.environ['EXPENSES_RUNNER_FIXTURE'], 'first')
    def test_two(self):
        record('two')
        for value in range(3):
            with self.subTest(value=value): self.assertLess(value, 3)
class Second(unittest.TestCase):
    def test_three(self): record('three')
"""
        )
        second = self.module(
            common
            + """
class Third(unittest.TestCase):
    def test_four(self):
        record('four')
        with patch.dict(os.environ, {'EXPENSES_RUNNER_FIXTURE': 'second'}):
            self.assertEqual(os.environ['EXPENSES_RUNNER_FIXTURE'], 'second')
    def test_five(self): record('five')
"""
        )
        suite = unittest.TestSuite(
            unittest.defaultTestLoader.loadTestsFromModule(module)
            for module in (first, second)
        )
        groups = batches(suite)
        self.assertEqual(
            sorted(map(len, groups)),
            [2, 3],
            "Module fixtures keep both classes in one worker batch",
        )
        with redirect_stdout(io.StringIO()):
            result = run_batches(groups, 2)
        self.assertTrue(result["successful"], result)
        self.assertEqual(result["tests"], 5)
        self.assertEqual(
            Counter(item["test"] for item in result["timings"]),
            Counter(identity for group in groups for identity in group),
        )
        import json

        events = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(
            Counter(event["event"] for event in events),
            Counter(
                [
                    "module start",
                    "module end",
                    "class start",
                    "class end",
                    "one",
                    "two",
                    "three",
                    "four",
                    "five",
                ]
            ),
        )
        self.assertTrue(all(event["pid"] != os.getpid() for event in events))

    def test_failures_errors_subtests_skips_and_expected_failures_are_preserved(self):
        module = self.module("""import unittest
class Outcomes(unittest.TestCase):
    def test_failure(self): self.fail('Fictional failure')
    def test_error(self): raise ValueError('Fictional error')
    def test_subtest(self):
        with self.subTest(value=1): self.assertEqual(1, 2)
    @unittest.skip('Fictional skip')
    def test_skip(self): pass
    @unittest.expectedFailure
    def test_expected_failure(self): self.fail('Fictional expected failure')
    @unittest.expectedFailure
    def test_unexpected_success(self): self.assertTrue(True)
""")
        groups = batches(unittest.defaultTestLoader.loadTestsFromModule(module))
        output = io.StringIO()
        with redirect_stdout(output):
            result = run_batches(groups, 2)
        self.assertFalse(result["successful"])
        self.assertEqual(result["tests"], 6)
        self.assertEqual(
            (
                result["failures"],
                result["errors"],
                result["skipped"],
                result["expectedFailures"],
            ),
            (2, 1, 1, 1),
        )
        self.assertEqual(result["unexpectedSuccesses"], 1)
        self.assertEqual(len(result["timings"]), 6)
        for message in (
            "Fictional failure",
            "Fictional error",
            "value=1",
            "Fictional skip",
            "expected failure",
        ):
            self.assertIn(message, output.getvalue())

    def test_stalled_worker_fails_one_test_and_runs_the_remaining_inventory(self):
        from unittest.mock import patch

        child_pid = self.root / "child.pid"
        completed = self.root / "completed"
        module = self.module(f"""import subprocess, sys, threading, unittest
from pathlib import Path
class Stalled(unittest.TestCase):
    def test_first(self):
        with Path({str(completed)!r}).open('a') as stream:
            stream.write('first\\n')
    def test_second(self):
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)
        Path({str(child_pid)!r}).write_text(str(child.pid))
        threading.Event().wait(30)
    def test_third(self): pass
""")
        sibling = self.module("""import time, unittest
class Sibling(unittest.TestCase):
    def test_first(self): time.sleep(2)
    def test_second(self): time.sleep(2)
""")
        suite = unittest.TestSuite(
            unittest.defaultTestLoader.loadTestsFromModule(item)
            for item in (module, sibling)
        )
        groups = batches(suite)
        errors = io.StringIO()
        with (
            patch.dict(os.environ, EXPENSES_TEST_TIMEOUT="3"),
            redirect_stderr(errors),
            redirect_stdout(io.StringIO()),
        ):
            result = run_batches(groups, 2)
        self.assertFalse(result["successful"])
        self.assertEqual(result["errors"], 1)
        self.assertEqual(result["tests"], 5)
        self.assertEqual(completed.read_text(), "first\n")
        self.assertEqual(
            Counter(item["test"] for item in result["timings"]),
            Counter(identity for group in groups for identity in group),
        )
        self.assertIn(
            f"Server test stalled: {module.__name__}.Stalled.test_second",
            errors.getvalue(),
        )
        self.assert_child_stopped(child_pid)

    def assert_child_stopped(self, child_pid):
        pid = child_pid.read_text()
        for _ in range(20):
            status = subprocess.run(
                ["ps", "-o", "stat=", "-p", pid], capture_output=True, text=True
            ).stdout.strip()
            if not status or status.startswith("Z"):
                break
            time.sleep(0.05)
        else:
            os.kill(int(pid), signal.SIGKILL)
            self.fail("The worker left its child running")

    def test_stalled_class_fixture_is_reported_once_and_other_batches_run(self):
        from unittest.mock import patch

        stalled = self.module("""import threading, unittest
def setUpModule(): pass
class Earlier(unittest.TestCase):
    def test_runs(self): print('Earlier class completed')
class Stalled(unittest.TestCase):
    @classmethod
    def setUpClass(cls): threading.Event().wait(30)
    def test_first(self): pass
    def test_second(self): pass
    def test_third(self): pass
""")
        sibling = self.module("""import unittest
class Sibling(unittest.TestCase):
    def test_runs(self): print('Sibling completed')
""")
        suite = unittest.TestSuite(
            unittest.defaultTestLoader.loadTestsFromModule(item)
            for item in (stalled, sibling)
        )
        groups = batches(suite)
        errors, output = io.StringIO(), io.StringIO()
        with (
            patch.dict(os.environ, EXPENSES_TEST_TIMEOUT="3"),
            redirect_stderr(errors),
            redirect_stdout(output),
        ):
            result = run_batches(groups, 1)
        self.assertFalse(result["successful"])
        self.assertEqual(result["errors"], 1)
        self.assertEqual(result["tests"], 5)
        self.assertEqual(errors.getvalue().count("Server test stalled:"), 1)
        self.assertIn("setUpClass", errors.getvalue())
        self.assertIn("Earlier class completed", output.getvalue())
        self.assertIn("Sibling completed", output.getvalue())

    def test_detached_child_is_cleaned_up_on_normal_and_abrupt_worker_exit(self):
        for abrupt in (False, True):
            with self.subTest(abrupt=abrupt):
                child_pid = self.root / f"child-{abrupt}.pid"
                module = self.module(f"""import os, subprocess, sys, unittest
from pathlib import Path
class Exiting(unittest.TestCase):
    def test_first(self):
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)
        Path({str(child_pid)!r}).write_text(str(child.pid))
        if {abrupt!r}: os._exit(70)
    def test_second(self): print('Later test completed')
""")
                groups = batches(unittest.defaultTestLoader.loadTestsFromModule(module))
                output = io.StringIO()
                with redirect_stderr(io.StringIO()), redirect_stdout(output):
                    result = run_batches(groups, 1)
                self.assert_child_stopped(child_pid)
                self.assertEqual(result["successful"], not abrupt)
                self.assertEqual(result["errors"], int(abrupt))
                self.assertEqual(result["tests"], 2)
                self.assertIn("Later test completed", output.getvalue())

    def test_worker_shutdown_is_bounded_after_the_last_test(self):
        from unittest.mock import patch

        module = self.module("""import threading, unittest
class Stalled(unittest.TestCase):
    def test_leaks_thread(self): threading.Thread(target=threading.Event().wait, args=(30,)).start()
""")
        groups = batches(unittest.defaultTestLoader.loadTestsFromModule(module))
        errors = io.StringIO()
        with (
            patch.dict(os.environ, EXPENSES_TEST_TIMEOUT="3"),
            redirect_stderr(errors),
            redirect_stdout(io.StringIO()),
        ):
            result = run_batches(groups, 2)
        self.assertFalse(result["successful"])
        self.assertEqual(result["errors"], 1)
        self.assertEqual(result["tests"], 1)
        self.assertIn(
            f"worker shutdown after {module.__name__}.Stalled.test_leaks_thread",
            errors.getvalue(),
        )
