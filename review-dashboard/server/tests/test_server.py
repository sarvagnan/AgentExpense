from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import gzip
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from unittest.mock import patch

from PIL import Image

from support import (
    FORMAT3,
    Fixture,
    ready,
    png,
    external_locks,
    fake_oxipng,
    format2_only,
    metadata,
)
from agent import command_for, prompt_for, prepare
from transactions import ledger_lock, Transaction, clean, jj


@format2_only("r2-add")
class LifecycleTests(Fixture):
    def test_add_compress_commit_refresh_and_purge(self):
        optimized = io.BytesIO()
        with Image.open(io.BytesIO(png())) as receipt:
            receipt.save(optimized, format="PNG")
        fake_oxipng(self.base, optimized.getvalue())
        self.enterContext(
            patch.dict(
                os.environ, {"PATH": str(self.base) + os.pathsep + os.environ["PATH"]}
            )
        )
        with self.client() as client:
            identity = self.create(client, 'lunch "100"; $(touch nope)')
            self.save(client, identity)
            draft = self.wait(client, identity, "added")
            result = draft["result"]
            self.assertIn("data_pending", result)
            self.assertTrue(client.app.state.data_refresh.wait_idle(30))
            self.assertFalse(client.app.state.data_refresh.status()["data_stale"])
            entries = json.loads((self.ledger / "data/expenses/2026.json").read_text())
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["id"], result["entry_id"])
            self.assertEqual(entries[0]["postings"][0]["amount"], "100.00")
            filed = self.ledger / result["sources"][0]
            self.assertEqual(filed.name, "Cafe-Receipt.png")
            self.assertLess(filed.stat().st_size, len(png()))
            with Image.open(filed) as a, Image.open(io.BytesIO(png())) as b:
                self.assertEqual(
                    a.convert("RGBA").tobytes(), b.convert("RGBA").tobytes()
                )
            self.assertIn(
                "Expenses:Food:Cafe",
                json.loads((self.ledger / "data/accounts.json").read_text())[
                    "accounts"
                ],
            )
            message = self.jj("log", "-r", "@-", "--no-graph", "-T", "description")
            self.assertTrue(
                message.startswith("Add Cafe — lunch — cash via dashboard\n\nTyped: ")
            )
            for line in [
                "Saved:",
                draft["client_zone"],
                "Total: 100.00 INR, Assets:Cash",
                "Evidence: Bills/2026-10-29/Cafe-Receipt.png",
                "Agent doubts: No bank reference supplied",
                "New accounts: Expenses:Food:Cafe",
                f"Draft: {identity}",
                "Added-by: dashboard agent (gpt-6.1-terra, xhigh)",
            ]:
                self.assertIn(line, message)
            self.assertNotIn("Asked:", message)
            self.assertEqual(
                self.jj("log", "-r", "main", "--no-graph", "-T", "commit_id"),
                result["commit_id"],
            )
            from audit import records

            audit_line = records(self.ledger)[0]
            self.assertEqual(
                (audit_line["outcome"], audit_line["entry_id"]),
                ("added", result["entry_id"]),
            )
            self.assertEqual(audit_line["text"], 'lunch "100"; $(touch nope)')
            self.assertIn(
                "data/additions/" + audit_line["time"][:4] + ".jsonl",
                self.jj("diff", "-r", "@-", "--name-only").splitlines(),
            )
            self.assertTrue(clean(self.ledger))
            self.assertFalse((self.ledger / "drafts" / identity / "files").exists())
            self.assertEqual(client.get("/api/drafts").json(), [])
            self.assertEqual(
                len(client.get("/api/drafts?include_added=true").json()), 1
            )
            dashboard = gzip.decompress(
                (
                    self.application / "review-dashboard/public/data/dashboard.json.gz"
                ).read_bytes()
            )
            self.assertIn(result["entry_id"].encode(), dashboard)
            check = subprocess.run(
                ["make", "verify"],
                cwd=self.application,
                env={**os.environ, "LEDGER_DIR": str(self.ledger)},
                capture_output=True,
                text=True,
            )
            self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
            self.assertEqual(draft["runs"][0]["usage"]["input_tokens"], 123)
            self.assertEqual(draft["runs"][0]["lookups"][0]["tool"], "entries_near")
            app_drafts = client.app.state.drafts
            app_drafts.purge(datetime.now(timezone.utc) + timedelta(hours=23))
            self.assertTrue(app_drafts.folder(identity).exists())
            app_drafts.purge(datetime.now(timezone.utc) + timedelta(hours=25))
            self.assertEqual(client.get(f"/api/drafts/{identity}").status_code, 404)

    def test_question_answer_then_added(self):
        question = ready()
        question.update(status="question", question="Which account paid?", entry=None)
        self.set_answers(question, ready())
        with self.client() as client:
            identity = self.create(client)
            self.save(client, identity)
            self.wait(client, identity, "question")
            response = client.post(
                f"/api/drafts/{identity}/answer", json={"answer": "Cash"}
            )
            self.assertEqual(response.status_code, 200)
            draft = self.wait(client, identity, "added")
            self.assertEqual(len(draft["runs"]), 2)
            self.assertEqual(draft["questions"][0]["answer"], "Cash")
            prompt = self.calls()[1]["stdin"]
            self.assertIn("Which account paid?", prompt)
            self.assertIn("Cash", prompt)
            self.assertIn(
                'Asked: "Which account paid?" Answered: "Cash"',
                self.jj("log", "-r", "@-", "--no-graph", "-T", "description"),
            )

    def test_not_expense_record_only_commit_changes_only_audit(self):
        answer = ready()
        answer.update(
            status="not_expense",
            entry=None,
            explanation="A card statement; no single expense",
        )
        self.set_answers(answer)
        before = self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id")
        with self.client() as client:
            identity = self.create(client)
            self.save(client, identity)
            draft = self.wait(client, identity, "added")
            self.assertEqual(draft["result"]["outcome"], "not_expense")
            self.wait_condition(client, identity, lambda d: not d.get("audit_pending"))
            self.assertFalse(client.app.state.drafts.get(identity).get("audit_pending"))
            self.assertNotEqual(
                self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"), before
            )
            from audit import records

            line = records(self.ledger)[0]
            self.assertEqual(
                (line["kind"], line["outcome"], line["draft_id"]),
                ("draft", "not_expense", identity),
            )
            self.assertEqual(
                self.jj("diff", "-r", "@-", "--name-only").splitlines(),
                ["data/additions/" + line["time"][:4] + ".jsonl"],
            )
            self.assertEqual(
                json.loads((self.ledger / "data/expenses/2026.json").read_text()), []
            )

    def test_failure_modes_retry_once_then_explicit_retry(self):
        for kind in ("exit", "noanswer", "invalid"):
            with self.subTest(kind=kind):
                self.set_answers({"kind": kind})

                # Gate/login/probe use the ordinary generous fixture deadline.
                # The agent timeout itself is triggered only after the fake process
                # has recorded its invocation and reached its explicit sync point.
                def synchronized_communicate(process, timeout, data=None):
                    if (
                        kind != "timeout"
                        or json.loads(self.config.read_text())["steps"][0].get("kind")
                        != "timeout"
                    ):
                        return process.communicate(input=data)
                    process.stdin.write(data)
                    process.stdin.close()
                    process.stdin = None
                    while True:
                        line = process.stdout.readline()
                        if line.strip() == "FAKE_TIMEOUT_READY":
                            raise subprocess.TimeoutExpired(process.args, timeout)
                        if not line:
                            self.fail(
                                "Fake agent exited before its timeout synchronization point"
                            )

                with (
                    patch("agent.communicate", side_effect=synchronized_communicate),
                    self.client(timeout=20) as client,
                ):
                    identity = self.create(client)
                    self.save(client, identity)
                    draft = self.wait(client, identity, "failed")
                    self.assertEqual(len(draft["runs"]), 2)
                    self.assertEqual(len(self.calls()), 2)
                    self.assertTrue(all(r["end"] and r["error"] for r in draft["runs"]))
                    self.set_answers(ready())
                    self.assertEqual(
                        client.post(f"/api/drafts/{identity}/retry").status_code, 200
                    )
                    self.wait(client, identity, "added")
                    self.assertEqual(
                        client.delete(f"/api/drafts/{identity}").status_code, 409
                    )
                    self.assertFalse(
                        client.app.state.drafts.get(identity).get("trashed_at")
                    )

    def test_server_checks_correct_once_then_fail(self):
        for defect in ("invisible", "unbalanced", "text_control", "missing_names"):
            with self.subTest(defect=defect):
                answer = ready()
                if defect == "invisible":
                    answer["entry"]["postings"][0]["account"] += "\u200b"
                if defect == "inr_original":
                    answer["entry"]["original-amount"] = dict(
                        amount="100.00", commodity="INR"
                    )
                if defect == "unknown_parent":
                    answer["new-accounts"] = ["Unknown:Merchant"]
                    answer["entry"]["postings"][0]["account"] = "Unknown:Merchant"
                if defect == "unbalanced":
                    answer["entry"]["postings"][0]["amount"] = "99.00"
                if defect == "text_control":
                    answer["entry"]["notes"] = ["control\x01text"]
                if defect == "missing_names":
                    answer["attachment-names"] = []
                self.set_answers(answer)
                before = self.bytes()
                with self.client() as client:
                    identity = self.create(client)
                    self.save(client, identity)
                    draft = self.wait(client, identity, "failed")
                    self.assertEqual(len(draft["check_errors"]), 2)
                    self.assertEqual(len(draft["runs"]), 2)
                    self.assertIn(
                        json.dumps(draft["check_errors"][0], ensure_ascii=False),
                        self.calls()[1]["stdin"],
                    )
                    self.wait_condition(
                        client, identity, lambda d: not d.get("audit_pending")
                    )
                    self.assertFalse(
                        client.app.state.drafts.get(identity).get("audit_pending")
                    )
                    after = self.bytes()
                    accounting = lambda snapshot: {
                        k: v
                        for k, v in snapshot.items()
                        if not k.startswith("data/additions/")
                        and k != "expense_ledger.ledger"
                    }
                    self.assertEqual(accounting(after), accounting(before))
                    from audit import records

                    line = next(
                        r for r in records(self.ledger) if r.get("draft_id") == identity
                    )
                    self.assertEqual(line["outcome"], "failed")
                    self.assertEqual(len(line["check_errors"]), 2)
                    self.assertEqual(line["check_errors"], draft["check_errors"])
                    self.assertEqual(
                        self.jj("diff", "-r", "@-", "--name-only").splitlines(),
                        ["data/additions/" + line["time"][:4] + ".jsonl"],
                    )

    def test_check_failure_can_be_corrected(self):
        bad = ready()
        bad["entry"]["postings"][0]["amount"] = "99.00"
        self.set_answers(bad, ready())
        with self.client() as client:
            identity = self.create(client)
            self.save(client, identity)
            draft = self.wait(client, identity, "added")
            self.assertEqual(len(draft["check_errors"]), 1)

    def test_uploadless_typed_expense(self):
        answer = ready()
        answer["attachment-names"] = []
        self.set_answers(answer)
        with self.client() as client:
            identity = self.create(client, upload=False)
            self.save(client, identity)
            self.wait(client, identity, "added")


class SafetyTests(Fixture):
    @format2_only("format2-transaction")
    def test_dirty_ledger_waits_and_fifo_blocks_later_drafts(self):
        dirty = self.ledger / "human.txt"
        dirty.write_bytes(
            b"Someone is editing\n" * 100000
        )  # exceeds jj's default new-file limit
        with self.client() as client:
            first, second = self.create(client), self.create(client)
            self.save(client, first)
            self.save(client, second)
            draft = self.wait_condition(client, first, lambda d: bool(d["waiting"]))
            self.assertIn("clean ledger", draft["waiting"])
            self.assertEqual(
                client.get(f"/api/drafts/{second}").json()["state"], "queued"
            )
            self.assertEqual(client.delete(f"/api/drafts/{first}").status_code, 409)
            self.assertEqual(
                json.loads((self.ledger / "data/expenses/2026.json").read_text()), []
            )
            dirty.unlink()
            self.wait(client, first, "added")
            self.wait(client, second, "added")
            descriptions = self.jj(
                "log", "-r", "ancestors(@, 3)", "--no-graph", "-T", "description"
            )
            self.assertLess(descriptions.index(second), descriptions.index(first))

    @format2_only("format2-transaction")
    def test_failure_after_changes_restores_exact_bytes_and_history(self):
        before = self.bytes()
        parent = self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id")
        import transactions

        original_dump = transactions.dump

        def fail_after_write(path, value):
            original_dump(path, value)
            if path.parent.name == "expenses":
                raise RuntimeError(
                    "injected failure after filing and writing the expense"
                )

        rollback = Transaction.rollback

        def assert_exact_rollback(transaction, journal):
            rollback(transaction, journal)
            self.assertEqual(self.bytes(), before)
            self.assertEqual(
                self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"), parent
            )

        with (
            patch("transactions.Transaction.rollback", new=assert_exact_rollback),
            patch("transactions.dump", side_effect=fail_after_write),
        ):
            with self.client() as client:
                identity = self.create(client)
                self.save(client, identity)
                draft = self.wait(client, identity, "failed")
                self.assertIn("injected failure", draft["error"])
                self.wait_condition(
                    client, identity, lambda d: not d.get("audit_pending")
                )
                self.assertFalse(
                    client.app.state.drafts.get(identity).get("audit_pending")
                )
        accounting = lambda snapshot: {
            k: v
            for k, v in snapshot.items()
            if not k.startswith("data/additions/") and k != "expense_ledger.ledger"
        }
        self.assertEqual(accounting(self.bytes()), accounting(before))
        self.assertTrue(clean(self.ledger))
        self.assertEqual(
            self.jj("log", "-r", "@--", "--no-graph", "-T", "commit_id"), parent
        )
        from audit import records

        line = records(self.ledger)[0]
        self.assertEqual((line["outcome"], line["draft_id"]), ("failed", identity))
        self.assertIn("injected failure", line["error"])
        self.assertEqual(
            self.jj("diff", "-r", "@-", "--name-only").splitlines(),
            ["data/additions/" + line["time"][:4] + ".jsonl"],
        )

    @format2_only("format2-transaction")
    def test_commit_failure_restores_files(self):
        before = self.bytes()
        with (
            patch("commit.verify", side_effect=ValueError("injected failure")),
            self.client() as client,
        ):
            identity = self.create(client)
            self.save(client, identity)
            draft = self.wait(client, identity, "failed")
            self.assertIn("Ledger commit failed", draft["error"])
        self.assertEqual(self.bytes(), before)
        self.assertTrue(clean(self.ledger))

    @format2_only("format2-tooling")
    def test_shared_lock_blocks_make_commit_and_worker(self):
        env = {
            **os.environ,
            "LEDGER_DIR": str(self.ledger),
            "EXPENSES_COMMIT_MESSAGE": "Human commit",
        }
        with ledger_lock(self.ledger) as fd:
            process = subprocess.Popen(
                ["make", "commit"],
                cwd=self.application,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            with self.client() as client:
                identity = self.create(client)
                self.save(client, identity)
                self.wait(client, identity, "working")
                self.assertIsNone(process.poll())
                self.assertEqual(
                    client.get(f"/api/drafts/{identity}").json()["state"], "working"
                )
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
                self.wait(client, identity, "added")
        out, err = process.communicate(timeout=20)
        self.assertEqual(process.returncode, 0, out + err)

    @format2_only("r2-add")
    def test_refresh_failure_keeps_commit(self):
        with self.client() as client:
            job = client.app.state.data_refresh
            self.assertTrue(job.wait_idle(30))
            job.runner = lambda candidate: (_ for _ in ()).throw(
                RuntimeError("injected refresh failure")
            )
            identity = self.create(client)
            self.save(client, identity)
            draft = self.wait(client, identity, "added")
            self.assertTrue(job.wait_idle(30))
            draft = client.get(f"/api/drafts/{identity}").json()
            self.assertTrue(draft["result"]["data_stale"])
            self.assertIn("injected refresh failure", draft["result"]["refresh_error"])
            self.assertEqual(
                len(json.loads((self.ledger / "data/expenses/2026.json").read_text())),
                1,
            )

    @format2_only("format2-transaction")
    def test_bookmark_failure_undoes_commit_and_files(self):
        import commit

        original = commit.jj

        def fail(root, *args):
            if args[:2] == ("bookmark", "set"):
                raise RuntimeError("injected bookmark failure")
            return original(root, *args)

        before = self.bytes()
        parent = self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id")
        with patch("commit.jj", side_effect=fail), self.client() as client:
            identity = self.create(client)
            self.save(client, identity)
            draft = self.wait(client, identity, "failed")
            self.assertIn("bookmark failure", draft["error"])
        self.assertEqual(self.bytes(), before)
        self.assertTrue(clean(self.ledger))
        self.assertEqual(
            self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"), parent
        )

    @format2_only("r2-add")
    def test_restart_resumes_queued_and_working(self):
        with self.client(worker=False) as client:
            first, second = self.create(client), self.create(client)
            self.save(client, first)
            self.save(client, second)
            drafts = client.app.state.drafts
            draft = drafts.get(first)
            draft["state"] = "working"
            draft["runs"] = [
                dict(
                    start="2026-10-29T00:00:00+00:00",
                    end=None,
                    model=self.settings.model,
                    effort=self.settings.effort,
                    outcome=None,
                    question=None,
                    doubts=[],
                    error=None,
                    duration=None,
                    usage={},
                    lookups=[],
                )
            ]
            drafts.put(draft)
        with self.client() as client:
            added = self.wait(client, first, "added")
            self.wait(client, second, "added")
            self.assertEqual(added["runs"][0]["outcome"], "interrupted")

    @format2_only("format2-transaction")
    def test_journal_recovers_uncommitted_changes(self):
        with self.client(worker=False) as client:
            identity = self.create(client)
            self.save(client, identity)
            draft = client.app.state.drafts.get(identity)
            transaction = Transaction(self.settings, client.app.state.drafts, draft)
            before = (self.ledger / "data/accounts.json").read_bytes()
            with ledger_lock(self.ledger):
                clean(self.ledger)
                transaction.snapshot([self.ledger / "data/accounts.json"])
                (self.ledger / "data/accounts.json").write_text("{}")
                self.assertIsNone(transaction.recover())
            self.assertEqual((self.ledger / "data/accounts.json").read_bytes(), before)

    @format2_only("format2-transaction")
    def test_add_receipt_survives_journal_cleanup_failure_and_retries_cleanup(self):
        from audit import records

        with self.client(worker=False) as client:
            identity = self.create(client)
            self.save(client, identity)
            drafts = client.app.state.drafts
            worker = client.app.state.worker
            draft = drafts.get(identity)
            draft.update(state="working", proposal=ready())
            drafts.put(draft)
            folder = drafts.folder(identity)
            journal = folder / "transaction.json"
            upload = folder / "files" / draft["files"][0]["name"]
            main = self.jj("log", "-r", "main", "--no-graph", "-T", "commit_id")
            unlink = Path.unlink
            attempts = []

            def fail_cleanup(path, *args, **kwargs):
                if path == journal and not attempts:
                    attempts.append(path)
                    raise OSError("Injected Add journal cleanup failure")
                return unlink(path, *args, **kwargs)

            with patch.object(Path, "unlink", fail_cleanup):
                try:
                    worker.process(draft)
                except OSError:
                    pass  # Check the persisted state even if cleanup escaped.
                self.assertNotEqual(
                    self.jj("log", "-r", "main", "--no-graph", "-T", "commit_id"), main
                )
                saved = drafts.get(identity)
                self.assertEqual(saved["state"], "added")
                self.assertEqual(
                    saved["result"]["commit_id"],
                    self.jj("log", "-r", "main", "--no-graph", "-T", "commit_id"),
                )
                evidence = self.ledger / saved["result"]["sources"][0]
                self.assertTrue(evidence.is_file())
                self.assertEqual(attempts, [journal])
                self.assertTrue(journal.exists())
                drafts.purge(datetime.now(timezone.utc) + timedelta(hours=25))
                self.assertTrue(upload.is_file())
                worker.cleanup_saved_journals()
                self.assertFalse(journal.exists())
            drafts.purge()
            self.assertFalse(upload.exists())
            self.assertTrue(evidence.is_file())
            self.assertEqual(
                [r["entry_id"] for r in records(self.ledger) if r["kind"] == "draft"],
                [saved["result"]["entry_id"]],
            )
            data = client.app.state.data_refresh
            self.assertTrue(data.wait_idle(30))
            self.assertFalse(data.status()["data_stale"])

    @format2_only("format2-transaction")
    def test_interrupted_journal_preserves_later_human_work(self):
        with self.client(worker=False) as client:
            identity = self.create(client)
            self.save(client, identity)
            draft = client.app.state.drafts.get(identity)
            transaction = Transaction(self.settings, client.app.state.drafts, draft)
            with ledger_lock(self.ledger):
                clean(self.ledger)
                transaction.snapshot([self.ledger / "data/accounts.json"])
                human = self.ledger / "human.txt"
                human.write_text("Keep this work")
                with self.assertRaisesRegex(RuntimeError, "later human changes"):
                    transaction.recover()
                self.assertEqual(human.read_text(), "Keep this work")
                self.assertTrue(transaction.journal.exists())
                self.jj("commit", "-m", "Human change after server interruption")
                with self.assertRaisesRegex(RuntimeError, "later human changes"):
                    transaction.recover()
                self.assertIn(
                    "Human change",
                    self.jj("log", "-r", "@-", "--no-graph", "-T", "description"),
                )

    @format2_only("r2-add")
    def test_committed_result_restart_does_not_duplicate(self):
        with self.client() as client:
            identity = self.create(client)
            self.save(client, identity)
            self.wait(client, identity, "added")
            drafts = client.app.state.drafts
            draft = drafts.get(identity)
            draft["state"] = "working"
            drafts.put(draft)
        with self.client() as client:
            self.wait(client, identity, "added")
            self.assertEqual(
                len(json.loads((self.ledger / "data/expenses/2026.json").read_text())),
                1,
            )
            self.assertEqual(len(self.calls()), 1)

    @format2_only("format2-transaction")
    def test_restart_between_add_receipt_and_journal_cleanup(self):
        from audit import records

        with self.client(worker=False) as client:
            identity = self.create(client)
            self.save(client, identity)
            drafts = client.app.state.drafts
            draft = drafts.get(identity)
            draft.update(state="working", proposal=ready(new=False))
            drafts.put(draft)
            tx = Transaction(self.settings, drafts, draft)
            with ledger_lock(self.ledger) as fd:
                self.assertTrue(tx.clean())
                with (
                    patch.object(tx, "finish_saved", side_effect=KeyboardInterrupt),
                    self.assertRaises(KeyboardInterrupt),
                ):
                    tx.apply(draft["proposal"], fd)
            saved = drafts.get(identity)["committed_result"]
            self.assertTrue(tx.journal.is_file())
            self.assertTrue((drafts.folder(identity) / "files").is_dir())

        with self.client() as client:
            recovered = self.wait(client, identity, "added")["result"]
            self.assertEqual(recovered["entry_id"], saved["entry_id"])
            self.assertEqual(
                self.jj("log", "-r", "main", "--no-graph", "-T", "commit_id"),
                saved["commit_id"],
            )
            self.assertFalse(tx.journal.exists())
            self.assertFalse((drafts.folder(identity) / "files").exists())
            self.assertTrue((self.ledger / saved["sources"][0]).is_file())
            self.assertEqual(
                [r["entry_id"] for r in records(self.ledger) if r["kind"] == "draft"],
                [saved["entry_id"]],
            )
            self.assertEqual(self.calls(), [])


class ApiTests(Fixture):
    def test_external_ledger_lock_keeps_health_and_static_available(self):
        import fcntl
        from app import API_READ_SLOTS
        from audit import records
        from ledger_lock import request_deadline

        waiting, flock = threading.Event(), fcntl.flock
        shared_misses = []

        def observe(fd, mode):
            try:
                return flock(fd, mode)
            except BlockingIOError:
                if request_deadline.get() is not None:
                    waiting.set()
                    if mode & fcntl.LOCK_SH:
                        shared_misses.append(fd)
                raise

        dash = self.application / "review-dashboard" / "dist"
        dash.mkdir()
        (dash / "index.html").write_text("<html>Fixture</html>")
        schedule = {"enabled": False, "day": "Friday", "request_id": "1" * 32}
        with (
            self.client() as client,
            ThreadPoolExecutor(max_workers=55) as pool,
            ExitStack() as cleanup,
            patch("app.LOCK_WARNING_SECONDS", 1),
            patch("fcntl.flock", side_effect=observe),
        ):
            self.assertEqual(client.get("/api/statements").status_code, 200)
            self.assertTrue(client.app.state.data_refresh.wait_idle(30))
            generation = client.get("/api/data-status").json()["generation"]
            before = self.head(), records(self.view)
            started, release = threading.Event(), threading.Event()
            cleanup.callback(release.set)

            def hold_fifo():
                started.set()
                self.assertTrue(release.wait(25))

            blocker = pool.submit(client.app.state.worker.call, hold_fifo)
            self.assertTrue(started.wait(5))
            locks = [self.ledger / ".lock"] + (
                [self.ledger / ".format3/export.lock"] if FORMAT3 else []
            )
            with external_locks(*locks):
                try:
                    if FORMAT3:
                        from format3_store import export_lock

                        cold = "/api/settings"
                        observe_target, observe_method, observe_call = (
                            "format3_store",
                            "export_lock",
                            export_lock,
                        )
                    else:
                        cold = "/api/statements"
                        self.assertEqual(client.get(cold).status_code, 200)
                        os.utime(self.ledger / "data/accounts.json", None)
                        observe_target, observe_method, observe_call = (
                            client.app.state.statements,
                            "purge",
                            client.app.state.statements.purge,
                        )
                    admitted, slots_full = set(), threading.Event()

                    def observe_admission(*args, **kwargs):
                        if request_deadline.get() is not None:
                            admitted.add(threading.get_ident())
                            if len(admitted) == API_READ_SLOTS:
                                slots_full.set()
                        return observe_call(*args, **kwargs)

                    cleanup.enter_context(
                        patch(
                            f"{observe_target}.{observe_method}",
                            side_effect=observe_admission,
                        )
                        if isinstance(observe_target, str)
                        else patch.object(
                            observe_target,
                            observe_method,
                            side_effect=observe_admission,
                        )
                    )
                    barrier = threading.Barrier(51)

                    def poll():
                        barrier.wait(timeout=5)
                        return client.get(cold)

                    polls = [pool.submit(poll) for _ in range(50)]
                    barrier.wait(timeout=5)
                    self.assertTrue(
                        waiting.wait(2) and slots_full.wait(2),
                        "All read slots reached the held ledger",
                    )
                    probes = {
                        path: pool.submit(client.get, path)
                        for path in (
                            "/api/health",
                            "/",
                            "/api/data-status",
                            f"/api/data/{generation}/dashboard.json.gz",
                            *(("/api/statements",) if FORMAT3 else ()),
                        )
                    }
                    for future in probes.values():
                        self.assertEqual(future.result(timeout=2).status_code, 200)
                    self.assertEqual(probes["/"].result().text, "<html>Fixture</html>")
                    for future in polls:
                        response = future.result(timeout=5)
                        self.assertEqual(response.status_code, 503, response.text)
                        self.assertEqual(
                            response.json()["detail"],
                            "The ledger is busy; this page will retry.",
                        )
                        self.assertGreater(int(response.headers["Retry-After"]), 0)
                    self.assertGreaterEqual(
                        client.get("/api/health").json()["ledger_lock"]["held_seconds"],
                        1,
                    )
                    write = pool.submit(
                        client.post, "/api/settings/weekly-review", json=schedule
                    )
                    self.assertEqual(write.result(timeout=6).status_code, 409)
                    self.assertEqual(len(shared_misses), 2)
                finally:
                    release.set()
            blocker.result(timeout=5)
            self.assertEqual((self.head(), records(self.view)), before)
            self.assertEqual(client.get(cold).status_code, 200)
            self.assertEqual(
                client.post("/api/settings/weekly-review", json=schedule).status_code,
                200,
            )

    def test_fifo_wait_ignores_a_server_held_ledger_lock(self):
        from ledger_lock import ledger_contended

        sampled, release = threading.Event(), threading.Event()
        samples = []

        def probe(root, **kwargs):
            result = ledger_contended(root, **kwargs)
            samples.append(result)
            sampled.set()
            return result

        with self.client() as client, ThreadPoolExecutor(2) as pool:
            started = threading.Event()

            def finish_reading():
                started.set()
                self.assertTrue(release.wait(10))

            blocker = pool.submit(client.app.state.worker.call, finish_reading)
            try:
                self.assertTrue(started.wait(5))
                with (
                    ledger_lock(self.ledger),
                    patch("app.REQUEST_LOCK_WAIT", 0.2),
                    patch("worker.ledger_contended", side_effect=probe),
                ):
                    save = pool.submit(
                        client.post,
                        "/api/settings/weekly-review",
                        json=dict(enabled=False, day="Friday", request_id="2" * 32),
                    )
                    self.assertTrue(sampled.wait(3))
                    self.assertFalse(samples[0])
                    with self.assertRaises(TimeoutError):
                        save.result(timeout=1)
            finally:
                release.set()
            blocker.result(timeout=5)
            self.assertEqual(save.result(timeout=15).status_code, 200)

    def test_queue_read_has_capacity_while_sixteen_writes_wait(self):
        import asyncio
        from save_timing import request_started

        started, release, all_writes = (
            threading.Event(),
            threading.Event(),
            threading.Event(),
        )
        acquire = asyncio.Semaphore.acquire
        attempts = 0

        async def observe(semaphore):
            nonlocal attempts
            if request_started.get() is not None:
                attempts += 1
                if attempts == 16:
                    all_writes.set()
            return await acquire(semaphore)

        def finish_reading():
            started.set()
            self.assertTrue(release.wait(10))

        with self.client() as client, ThreadPoolExecutor(18) as pool:
            blocker = pool.submit(client.app.state.worker.call, finish_reading)
            with (
                patch.object(asyncio.Semaphore, "acquire", observe),
                patch("currency_settings.update_weekly_review", return_value={}),
            ):
                try:
                    self.assertTrue(started.wait(5))
                    writes = [
                        pool.submit(
                            client.post,
                            "/api/settings/weekly-review",
                            json=dict(
                                enabled=False, day="Friday", request_id=f"{i:032x}"
                            ),
                        )
                        for i in range(16)
                    ]
                    self.assertTrue(all_writes.wait(5))
                    self.assertEqual(
                        pool.submit(client.get, "/api/drafts")
                        .result(timeout=2)
                        .status_code,
                        200,
                    )
                finally:
                    release.set()
                self.assertTrue(
                    all(write.result(timeout=5).status_code == 200 for write in writes)
                )
            blocker.result(timeout=5)

    def test_add_typing_requests_keep_capacity_during_a_waiting_save(self):
        entered, release = threading.Event(), threading.Event()

        def save_settings(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(10))
            return {}

        schedule = dict(enabled=False, day="Friday", request_id="3" * 32)
        with (
            patch("app.API_WRITE_SLOTS", 1),
            patch("app.REQUEST_LOCK_WAIT", 0.3),
            patch("currency_settings.update_weekly_review", side_effect=save_settings),
            self.client() as client,
            ThreadPoolExecutor(1) as pool,
        ):
            first = pool.submit(
                client.post, "/api/settings/weekly-review", json=schedule
            )
            try:
                self.assertTrue(entered.wait(5))
                response = client.post(
                    "/api/settings/weekly-review",
                    json={**schedule, "request_id": "4" * 32},
                )
                self.assertEqual(response.status_code, 409, response.text)
                self.assertIn("Too many actions", response.json()["detail"])
                words = {"text": "Hearth Energy 125.25 INR"}
                response = client.post("/api/add/interpret", json=words)
                self.assertEqual(response.status_code, 200, response.text)
                if not FORMAT3:
                    response = client.post("/api/drafts", json=words)
                    self.assertEqual(response.status_code, 201, response.text)
                    path = "/api/drafts/" + response.json()["id"]
                    response = client.patch(
                        path, json={"text": "Hearth Energy 126.25 INR"}
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(
                        client.get(path).json()["text"], "Hearth Energy 126.25 INR"
                    )
            finally:
                release.set()
            self.assertEqual(first.result(timeout=5).status_code, 200)

    @format2_only("r2-add")
    def test_upload_types_names_remove_and_limits(self):
        with self.client(worker=False) as client:
            identity = self.create(client)
            draft = client.get(f"/api/drafts/{identity}").json()
            file = draft["files"][0]
            self.assertEqual(file["original_name"], "../../outside.exe")
            self.assertTrue(file["name"].endswith(".png"))
            self.assertNotIn("..", file["name"])
            path = f"/api/drafts/{identity}/files/{file['id']}"
            self.assertEqual(client.get(path).content, png())
            self.assertEqual(client.delete(path).status_code, 200)
            self.assertEqual(client.get(path).status_code, 404)
            for fmt in ("JPEG", "WEBP"):
                out = io.BytesIO()
                Image.new("RGB", (16, 16), "blue").save(out, format=fmt)
                response = client.post(
                    f"/api/drafts/{identity}/files",
                    files={"files": ("x.txt", out.getvalue())},
                )
                self.assertEqual(response.status_code, 201)
            response = client.post(
                f"/api/drafts/{identity}/files",
                files={"files": ("image.png", b"not an image")},
            )
            self.assertEqual(response.status_code, 415)
            response = client.post(
                f"/api/drafts/{identity}/files",
                files={"files": ("large.png", b"x" * (25 * 1024 * 1024 + 1))},
            )
            self.assertEqual(response.status_code, 413)
            response = client.post(
                f"/api/drafts/{identity}/files",
                files=[("files", ("f.png", png()))] * 11,
            )
            self.assertEqual(response.status_code, 413)
            self.assertIn("10 files per upload request", response.json()["detail"])
            self.assertEqual(
                len(client.get(f"/api/drafts/{identity}").json()["files"]), 2
            )
            for count in (10, 10, 10, 10, 8):
                response = client.post(
                    f"/api/drafts/{identity}/files",
                    files=[("files", ("f.png", png()))] * count,
                )
                self.assertEqual(response.status_code, 201, response.text)
            self.assertEqual(len(response.json()["files"]), 50)
            response = client.post(
                f"/api/drafts/{identity}/files", files={"files": ("f.png", png())}
            )
            self.assertEqual(response.status_code, 413)
            self.assertEqual(response.json()["detail"], "At most 50 files per item")

    def test_access_identity_origin_and_host(self):
        accepted = 409 if FORMAT3 else 201
        with self.client(
            worker=False,
            dev=False,
            allowed_logins=("allowed@example.com",),
            allowed_hosts=("tail.test",),
        ) as client:
            self.assertEqual(client.post("/api/drafts").status_code, 403)
            headers = {"Tailscale-User-Login": "allowed@example.com"}
            self.assertEqual(
                client.post("/api/drafts", headers=headers).status_code, accepted
            )
            self.assertEqual(
                client.post(
                    "/api/drafts", headers={**headers, "Origin": "https://evil.test"}
                ).status_code,
                403,
            )
            self.assertEqual(
                client.post(
                    "/api/drafts", headers={**headers, "Origin": "https://tail.test"}
                ).status_code,
                accepted,
            )
            self.assertEqual(
                client.post(
                    "/api/drafts",
                    headers={**headers, "Origin": "https://tail.test@evil.test"},
                ).status_code,
                403,
            )
            self.assertEqual(client.get("/api/drafts").status_code, 200)
            self.assertEqual(
                client.get("/api/health", headers={"Host": "evil.test"}).status_code,
                400,
            )
        with self.client(worker=False) as client:
            self.assertEqual(client.post("/api/drafts").status_code, accepted)
            self.assertEqual(
                client.post("/api/drafts", headers={"Origin": "null"}).status_code, 403
            )

    @format2_only("r4-retention")
    def test_states_edit_discard_and_startup_purge(self):
        with self.client(worker=False) as client:
            identity = self.create(client)
            self.assertEqual(
                client.patch(
                    f"/api/drafts/{identity}", json={"text": "changed"}
                ).status_code,
                200,
            )
            self.assertEqual(
                client.get(f"/api/drafts/{identity}").json()["pieces"],
                {"category": "food"},
            )
            self.save(client, identity)
            self.assertEqual(
                client.patch(
                    f"/api/drafts/{identity}", json={"text": "late"}
                ).status_code,
                409,
            )
            self.assertEqual(
                client.post(f"/api/drafts/{identity}/save").status_code, 409
            )
            self.assertEqual(client.delete(f"/api/drafts/{identity}").status_code, 204)
            self.assertTrue(client.get(f"/api/drafts/{identity}").json()["trashed_at"])
            identity = self.create(client)
            drafts = client.app.state.drafts
            draft = drafts.get(identity)
            draft.update(
                state="added",
                completed_at=(
                    datetime.now(timezone.utc) - timedelta(hours=25)
                ).isoformat(),
            )
            drafts.put(draft)
        with self.client(worker=False) as client:
            self.assertEqual(client.get(f"/api/drafts/{identity}").status_code, 404)

    def test_static_fresh_data_symlinks_base_and_traversal(self):
        dash = self.application / "review-dashboard"
        dist = dash / "dist"
        for view in (
            "",
            "explorer",
            "atlas",
            "journal",
            "forecast",
            "review",
            "account-summary",
            "add",
            "drafts",
            "statements",
        ):
            (dist / view).mkdir(parents=True, exist_ok=True)
            (dist / view / "index.html").write_text("<html>view</html>")
        (dash / "public/data").mkdir(parents=True)
        (dist / "data").mkdir()
        (dist / "data/dashboard.json.gz").write_bytes(b"old")
        fresh = dash / "public/data/dashboard.json.gz"
        fresh.write_bytes(b"fresh")
        (self.ledger / "Bills/receipt.png").write_bytes(png())
        (dist / "bills").symlink_to(os.path.relpath(self.ledger / "Bills", dist))
        (self.ledger / "Bank.xlsx").write_bytes(b"workbook")
        (dist / "statements").mkdir(exist_ok=True)
        (dist / "statements/Bank.xlsx").symlink_to(
            os.path.relpath(self.ledger / "Bank.xlsx", dist / "statements")
        )
        # Activation refuses to import a symlink, so format 3 meets the planted links in its live tree.
        self.activate_format3()
        secret = self.base / "secret"
        secret.write_text("secret")
        (dist / "leak").symlink_to(secret)
        (self.ledger / "Bills/leak").symlink_to(secret)
        (dash / "public/data/leak").symlink_to(secret)
        with self.client(worker=False, base_path="/expenses/") as client:
            self.assertEqual(client.get("/expenses/api/health").status_code, 200)
            for view in (
                "",
                "explorer",
                "atlas",
                "journal",
                "forecast",
                "review",
                "account-summary",
                "add",
                "drafts",
                "statements",
            ):
                self.assertEqual(client.get("/" + view).text, "<html>view</html>")
                self.assertEqual(
                    client.get("/expenses/" + view + ("/" if view else "")).text,
                    "<html>view</html>",
                )
            self.assertEqual(
                client.get("/expenses/data/dashboard.json.gz").content, b"fresh"
            )
            fresh.write_bytes(b"newer")
            self.assertEqual(client.get("/data/dashboard.json.gz").content, b"newer")
            self.assertNotIn(
                "content-encoding", client.get("/data/dashboard.json.gz").headers
            )
            self.assertEqual(client.get("/bills/receipt.png").content, png())
            self.assertEqual(client.get("/statements/Bank.xlsx").content, b"workbook")
            for path in (
                "/leak",
                "/bills/leak",
                "/data/leak",
                "/statements/../secret",
                "/%2e%2e/secret",
                "/bills/%252e%252e/AGENTS.md",
                "/bills/%5c..%5csecret",
                "/.git/config",
            ):
                self.assertIn(client.get(path).status_code, (400, 404), path)

    def test_default_base_path_is_the_builds_and_accepts_stripped_paths(self):
        from settings import Settings

        with patch.dict(os.environ, {"EXPENSES_BASE_PATH": ""}):
            os.environ.pop("EXPENSES_BASE_PATH")
            self.assertEqual(
                (Settings().base_path, Settings.from_env().base_path),
                ("/expenses/", "/expenses/"),
            )
        with patch.dict(os.environ, {"EXPENSES_BASE_PATH": "/"}):
            self.assertEqual(Settings.from_env().base_path, "/")
        with self.client(worker=False, base_path=Settings().base_path) as client:
            for path in ("/expenses/api/health", "/api/health"):
                self.assertEqual(client.get(path).status_code, 200, path)
            self.assertEqual(
                client.get("/expenses/api/health").json()["base_path"], "/expenses/"
            )


class ManifestIntegrationTests(Fixture):
    @format2_only("migration")
    def test_format_checked_at_startup_and_again_per_request(self):
        from store import dump

        path = self.ledger / "ledger.json"
        original = path.read_bytes()
        path.unlink()
        with self.assertRaisesRegex(
            ValueError, "This ledger uses format 0; run make upgrade-ledger."
        ):
            from app import create_app

            create_app(self.settings, start_worker=False)
        path.write_bytes(original)
        with self.client(worker=False) as client:
            from ledger_manifest import CURRENT_FORMAT

            dump(path, {"format": 3})
            response = client.get("/api/statements")
            self.assertEqual(response.status_code, 409)
            self.assertEqual(
                response.json()["detail"],
                "The ledger format marker and SQLite database disagree.",
            )
            future_format = 4
            dump(path, {"format": future_format})
            response = client.get("/api/statements")
            self.assertEqual(response.status_code, 409)
            self.assertEqual(
                response.json()["detail"],
                f"This app reads format {CURRENT_FORMAT}; this ledger uses format {future_format}; a newer AgentExpense is needed.",
            )
        path.write_bytes(original)

    def test_proposed_balance_sheet_account_gets_metadata_without_reordering(self):
        from store import dump, load
        from transactions import to_store

        path = self.ledger / "ledger.json"
        manifest = json.loads(path.read_text())
        manifest["defaultCurrency"] = "USD"
        dump(path, manifest)
        accounts_path = self.ledger / "data/accounts.json"
        document = load(self.ledger)[accounts_path]
        document["accounts"]["Assets:Bank:Example Checking"] = metadata(
            "Assets", kind="bank", currency="INR"
        )
        document["accounts"]["Dev Sen:Accounts Payable:Opening"] = metadata(
            "Assets", kind="person", currency="INR"
        )
        document["accounts"]["Dev Sen:Balances:Accounts Receivable:Opening"] = metadata(
            "Assets", kind="person", currency="INR"
        )
        dump(accounts_path, document)
        answer = ready()
        answer["new-accounts"] = [
            "Assets:Bank:Example Savings",
            "Expenses:Food:Cafe",
            "Dev Sen:Accounts Payable:Asha",
            "Dev Sen:Balances:Accounts Receivable:Asha",
        ]
        _, result, new = to_store(answer, self.ledger, 1)
        self.assertEqual(
            list(result["accounts"])[: len(document["accounts"])],
            list(document["accounts"]),
        )
        self.assertEqual(
            result["accounts"]["Assets:Bank:Example Savings"],
            metadata("Assets", kind="bank", currency="USD"),
        )
        self.assertEqual(result["accounts"]["Expenses:Food:Cafe"], {"category": None})
        for name in answer["new-accounts"][2:]:
            self.assertEqual(
                result["accounts"][name],
                metadata("Assets", kind="person", currency="USD"),
            )
        answer["new-accounts"] = ["Dev Sen:Other:Asha"]
        from transactions import AccountError

        with self.assertRaisesRegex(AccountError, "Cannot infer kind"):
            to_store(answer, self.ledger, 1)
