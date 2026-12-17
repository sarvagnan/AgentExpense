"""Force second-check completion at the boundaries where people can act concurrently."""

from dataclasses import replace
import threading
from types import SimpleNamespace
from unittest.mock import patch

from support import Fixture
import agent
import ledger_check
from agent_pause import AgentPause
from ledger_check import LedgerCheck
from store import dump
from test_ledger_check import lunch


class LedgerCheckRaces(Fixture):
    def checker(self):
        self.settings = replace(self.settings, ledger_check=True)
        check = LedgerCheck(self.settings, hledger="fictional-hledger")
        check.drafts = self.drafts
        self.addCleanup(check.close)
        self.failure = dict(
            commit="b" * 40,
            checked_at="2026-11-01T00:00:00+00:00",
            outcome="fail",
            failure=dict(
                finding=dict(
                    kind="account",
                    title="An account isn’t declared",
                    summary="Fictional finding",
                    entry_id="1" * 16,
                    accounts=["Assets:Cash"],
                ),
                changed=[],
                app_problem=False,
            ),
        )
        check.write(self.failure)
        return check

    def proposal(self):
        from drafts import Drafts

        self.drafts = Drafts(self.ledger)
        dump(self.ledger / "data/expenses/2026.json", [lunch("1" * 16)])
        check = self.checker()
        worker = SimpleNamespace(
            settings=self.settings,
            drafts=self.drafts,
            wake=threading.Event(),
            stop_event=threading.Event(),
            pause=AgentPause(self.ledger, settings=self.settings),
        )
        return check, worker

    def test_question_failure_and_retry_preserve_a_pass_while_the_agent_works(self):
        for outcome in (
            "question",
            "usage_limit",
            "transient",
            "bad_answer",
            "timeout",
        ):
            with self.subTest(outcome=outcome):
                check, worker = self.proposal()
                draft = check.fix(self.drafts, worker)

                def run(*args, **kwargs):
                    check.resolve_fixes()
                    if outcome == "question":
                        return dict(
                            status="question", question="Which entry?", explanation=None
                        ), {}
                    raise agent.AgentFailure(
                        "Fictional failure", dict(failure_kind=outcome)
                    )

                with patch("agent.run", run):
                    ledger_check.propose(worker, draft)
                self.assertEqual(
                    self.drafts.get(draft["id"])["ledger_fix"]["state"], "resolved"
                )
                self.assertEqual(self.drafts.get(draft["id"])["state"], "question")

    def test_timeout_preserves_a_concurrent_discard_request(self):
        check, worker = self.proposal()
        draft = check.fix(self.drafts, worker)

        def run(*args, **kwargs):
            latest = self.drafts.get(draft["id"])
            latest["discard_requested"] = True
            self.drafts.put(latest)
            raise agent.AgentFailure("Local deadline", dict(failure_kind="timeout"))

        with patch("agent.run", run):
            ledger_check.propose(worker, draft)
        current = self.drafts.get(draft["id"])
        self.assertTrue(current["discard_requested"])
        self.assertEqual(current["state"], "question")

    def test_pass_after_three_timeouts_refuses_retry_and_allows_discard(self):
        check, worker = self.proposal()
        draft = check.fix(self.drafts, worker)
        draft.update(state="failed", error="Old timeout", consecutive_timeouts=3)
        draft["ledger_fix"].update(state="failed", message="Retry the old timeout")
        self.drafts.put(draft)
        check.resolve_fixes()
        current = self.drafts.get(draft["id"])
        self.assertEqual(current["state"], "question")
        self.assertIsNone(current["error"])
        self.assertNotIn("message", current["ledger_fix"])
        with self.client(worker=False) as client:
            response = client.post("/api/drafts/" + draft["id"] + "/retry")
            self.assertEqual(response.status_code, 409)
            self.assertIn("now passes", response.text)
            with patch(
                "retention_service.Retention.operate", return_value={}
            ) as discard:
                response = client.delete("/api/drafts/" + draft["id"])
                self.assertEqual(response.status_code, 204, response.text)
                self.assertEqual(discard.call_count, 1)

    def test_check_again_remembers_a_missing_last_good_commit_until_a_pass(self):
        check, _ = self.proposal()
        check.write(dict(outcome="pass", good=dict(commit="a" * 40)))
        bases = []

        def runner(root, commit, base):
            bases.append(base)
            return dict(
                ok=False,
                finding=self.failure["failure"]["finding"],
                changed=None,
                base_missing=bool(base),
            )

        check.runner = runner
        with patch("second_check.committed", return_value="b" * 40):
            check.check_once()
            self.assertEqual(check.item()["changes"], "missing")
            check.check_once()
            self.assertEqual(check.item()["changes"], "missing")
            check.runner = lambda *args: dict(ok=True)
            check.check_once()
            self.assertIsNone(check.item())
            check.runner = runner
            check.check_once()
            self.assertEqual(bases[-1], "b" * 40)
