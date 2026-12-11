"""Held offline task results exercise per-item deadline counts without wall-clock races."""

from unittest.mock import patch

from support import Fixture
import agent
import agent_timeouts


def timeout():
    return agent.AgentFailure(
        "Offline deadline",
        dict(
            failure_kind="timeout",
            start=agent.now(),
            end=agent.now(),
            model="fictional",
            effort="high",
            outcome="failed",
            error="Offline deadline",
            usage={},
            lookups=[],
            doubts=[],
        ),
    )


class AttachmentTimeoutTests(Fixture):
    def test_two_timeouts_then_success_and_non_timeout_reset(self):
        original = agent.run
        attempts = []

        def held(*args, **kwargs):
            attempts.append(1)
            if len(attempts) < 3:
                raise timeout()
            return original(*args, **kwargs)

        with patch("agent.run", side_effect=held), self.client() as client:
            identity = self.create(client)
            self.save(client, identity)
            draft = self.wait(client, identity, "added")
            self.assertEqual(len(draft["runs"]), 3)
            self.assertEqual(draft["consecutive_timeouts"], 0)
            self.assertFalse(client.app.state.worker.pause.blocked())
        item = {}
        self.assertFalse(agent_timeouts.failed(item, "timeout"))
        self.assertFalse(agent_timeouts.failed(item, "timeout"))
        self.assertFalse(agent_timeouts.failed(item, "transient"))
        self.assertEqual(item["consecutive_timeouts"], 0)
        self.assertFalse(agent_timeouts.failed(item, "timeout"))
        self.assertEqual(
            agent_timeouts.reason(600),
            "This took too long to read (three tries of 10 minutes). Nothing was saved. Try fewer pages or files.",
        )

    def test_shutdown_interrupts_without_incrementing_timeout_count(self):
        with self.client(worker=False) as client:
            worker = client.app.state.worker
            drafts = client.app.state.drafts
            draft = drafts.create("Interrupted fictional task")
            draft.update(
                state="queued",
                queued_at=agent.now(),
                saved_at=agent.now(),
                consecutive_timeouts=2,
            )
            drafts.put(draft)

            def interrupted(*args, **kwargs):
                worker.stop_event.set()
                raise timeout()

            with patch("agent.run", side_effect=interrupted):
                worker.start()
                worker.thread.join(5)
            result = drafts.get(draft["id"])
            self.assertEqual(result["state"], "queued")
            self.assertEqual(result.get("consecutive_timeouts", 0), 0)
            self.assertEqual(result["runs"][-1]["outcome"], "interrupted")
            worker.close()
