"""All adapter protocols and APIs tested offline with disposable /tmp state."""

from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import asdict
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from jsonschema import ValidationError

from account_metadata import empty
from adapters import get_adapter, require_isolation, status_details
from adapters.base import AdapterError, LookupTools, Result, Task
from adapters.cli import inspect_inventory
from agent import run
from agent_check import fixture, DiagnosticUnavailable, OfflineFailure, PolicyFailure
from agent_gate import AgentGate, fingerprint
from run_events import RunEvents, read_events
from settings import Settings
from support import build, entry, posting

ANSWER = {
    "status": "not_expense",
    "question": None,
    "entry": None,
    "new-accounts": [],
    "doubts": [],
    "attachment-names": [],
    "explanation": "Fictional offline document",
    "billing-period": None,
}
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["value"],
    "properties": {"value": {"type": "string"}},
}


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(
            dir=os.environ.get("EXPENSES_TEST_TMP", "/tmp"),
            prefix="expense-adapter-test-",
        )
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name).resolve()
        ledger, old, self.account = fixture(self.work)
        (ledger / "AGENTS.md").write_text(
            "## Before adding\nFictional policy\n## Rebuild and verify\n"
        )
        self.settings = Settings(
            ledger=ledger,
            old_ledger=old,
            state_dir=self.work / "state",
            dashboard_data=self.work / "dashboard",
            model="anthropic/fixture",
            effort="high",
            timeout=5,
        )
        self.config = self.work / "fake.json"
        self.fake = self.work / "fake-agent"
        self.fake.write_text(
            "#!"
            + sys.executable
            + "\n"
            + Path(__file__).with_name("fake_agent.py").read_text().split("\n", 1)[1]
        )
        self.fake.chmod(0o755)
        self.env = patch.dict(
            os.environ,
            {
                "EXPENSES_FAKE_CONFIG": str(self.config),
                "OFFLINE_API_KEY": "fictional-secret-token",  # pragma: allowlist secret (fictional test token)
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def adapter(self, name, **values):
        self.config.write_text(
            json.dumps(
                {
                    "adapter": name,
                    "protocol_module": str(
                        Path(__file__).with_name("fake_protocols.py")
                    ),
                    "steps": [{"answer": {"value": "ok"}}],
                    **values,
                }
            )
        )
        return get_adapter(
            replace(
                self.settings,
                adapter=name,
                agent_binary=str(self.fake),
                allow_unisolated=True,
            )
        )

    def task(self, adapter, *, images=(), schema=SCHEMA, cancel=None, seconds=5):
        path = self.work / ("task-" + adapter.describe().id)
        path.mkdir(exist_ok=True)
        return Task(
            "Fictional task",
            tuple(images),
            LookupTools.for_settings(adapter.settings),
            schema,
            time.monotonic() + seconds,
            cancel or threading.Event(),
            path,
        )

    def test_claude_weekly_limit_uses_only_rejected_reset_events(self):
        from datetime import datetime, timezone

        adapter = self.adapter("claude")
        task = self.task(adapter)
        reset = datetime(2031, 3, 11, 12, 30, tzinfo=timezone.utc)

        def limit(status, when):
            return json.dumps(
                dict(
                    type="rate_limit_event",
                    rate_limit_info=dict(
                        status=status, rateLimitType="seven_day", resetsAt=when
                    ),
                )
            )

        warning = limit("allowed_warning", reset.timestamp() + 3600)
        success = json.dumps(
            dict(type="result", subtype="success", structured_output={"value": "ok"})
        )
        failure = json.dumps(dict(type="result", is_error=True, result="HTTP 429"))
        for notice in (warning, limit("rejected", reset.timestamp())):
            self.assertEqual(
                adapter.parse(notice + "\n" + success, task).answer, {"value": "ok"}
            )
        with self.assertRaises(AdapterError) as denied:
            adapter.parse(warning + "\n" + failure, task)
        self.assertIsNone(denied.exception.reset_at)
        with self.assertRaises(AdapterError) as rejected:
            adapter.parse(limit("rejected", reset.timestamp()), task)
        self.assertEqual(rejected.exception.kind, "usage_limit")
        self.assertEqual(rejected.exception.reset_at, reset.isoformat())
        for value, expected in (
            (reset.timestamp(), reset.isoformat()),
            ("invalid", None),
        ):
            with self.subTest(value=value):
                with self.assertRaises(AdapterError) as caught:
                    adapter.parse(
                        "\n".join([warning, failure, limit("rejected", value)]), task
                    )
                self.assertEqual(caught.exception.kind, "usage_limit")
                self.assertEqual(caught.exception.reset_at, expected)

    def test_all_cli_protocols_images_usage_lookup_validation_and_own_homes(self):
        image = self.work / "image.png"
        image.write_bytes(b"fictional-image-bytes")
        for name in ("claude", "pi", "opencode"):
            with self.subTest(adapter=name):
                adapter = self.adapter(name)
                adapter.offline_check(self.task(adapter).work)
                self.assertTrue(adapter.signed_in(self.work))
                task = self.task(adapter, images=[image])
                self.config.write_text(
                    json.dumps(
                        {
                            **json.loads(self.config.read_text()),
                            "steps": [{"answer": {"value": "ok"}, "progress": True}],
                        }
                    )
                )
                events = RunEvents(task.work, name, self.settings.model)
                events.allowed = {"list_accounts"}
                result = adapter.run(replace(task, events=events))
                progress = read_events(task.work, 0)["events"]
                expected = ["start", "prompt", "progress", "lookup"]
                if name in ("claude", "pi"):
                    expected[2:2] = ["reconnecting", "progress"]
                self.assertEqual([event["type"] for event in progress], expected)
                self.assertEqual(progress[-1]["tool"], "list_accounts")
                self.assertEqual(
                    json.loads(progress[-1]["arguments"]), {"contains": "AgentCheck"}
                )
                self.assertGreater(progress[-1]["result_bytes"], 0)
                self.assertNotIn(self.account, json.dumps(progress))
                self.assertEqual(result.answer, {"value": "ok"})
                self.assertEqual(sum(result.usage.values()), 168)
                self.assertEqual(
                    [item["tool"] for item in result.lookups], ["list_accounts"]
                )
                self.assertGreater(result.duration, 0)
                call = json.loads(
                    self.config.with_suffix(".calls").read_text().splitlines()[-1]
                )
                self.assertEqual(call["home"], str(adapter.settings.agent_home))
                self.assertNotEqual(call["cwd"], str(adapter.settings.ledger))
                if name == "claude":
                    self.assertEqual(
                        call["input"]["message"]["content"][1]["source"]["type"],
                        "base64",
                    )
                if name == "pi":
                    self.assertEqual(
                        call["input"]["images"][0]["mimeType"], "image/png"
                    )
                if name == "opencode":
                    self.assertIn(str(image), call["argv"])
                    with_progress = self.adapter(name, intermediate_text=True)
                    self.assertEqual(
                        with_progress.run(self.task(with_progress)).answer,
                        {"value": "ok"},
                    )
                for step in (
                    {"kind": "exit"},
                    {"kind": "noanswer"},
                    {"kind": "invalid"},
                    {"kind": "error"},
                    {"answer": {"value": 3}},
                ):
                    adapter = self.adapter(name, steps=[step])
                    with self.assertRaises((ValueError, ValidationError)) as error:
                        adapter.run(self.task(adapter))
                    self.assertNotIn("PRIVATE", str(error.exception))
                    if step.get("kind") in ("invalid", "noanswer", "exit"):
                        self.assertIn(
                            "bad-answer stderr",
                            getattr(error.exception, "stderr_tail", ""),
                        )
                    if step.get("kind") == "error":
                        self.assertTrue(
                            getattr(error.exception, "lookups", []),
                            "Retain successful/failed lookups before the provider error",
                        )
                adapter = self.adapter(name, extra_tool=True)
                with self.assertRaisesRegex(
                    ValueError, "extra tools|outside the lookup"
                ):
                    adapter.run(self.task(adapter))

    def test_claude_offline_checks_both_startup_inventories_in_an_unsigned_home(self):
        for role in ("add", "review"):
            with (
                self.subTest(role=role),
                patch.dict(
                    os.environ,
                    {
                        "ANTHROPIC_API_KEY": "fictional-key",  # pragma: allowlist secret (fictional key)
                    },
                ),
            ):
                adapter = self.adapter("claude")
                adapter = get_adapter(replace(adapter.settings, role=role))
                adapter.offline_check(self.work)
                startup = json.loads(
                    self.config.with_suffix(".checks").read_text().splitlines()[-1]
                )
                tools = startup["argv"][
                    startup["argv"].index("--allowedTools") + 1
                ].split(",")
                expected = LookupTools.for_settings(adapter.settings, probe=True)
                self.assertEqual(
                    tools,
                    ["mcp__ledger__" + tool["name"] for tool in expected.definitions],
                )
                self.assertNotEqual(startup["home"], str(adapter.settings.agent_home))
                self.assertFalse(startup["api_key_present"])

    def test_claude_offline_rejects_unexpected_startup_inventory(self):
        for changed, problem in (
            ({"extra_tool": True}, "tools"),
            ({"offline_init": {"mcp_servers": []}}, "MCP"),
            ({"offline_init": {"tools": ["StructuredOutput"]}}, "tools"),
            (
                {"offline_init": {"plugins": [{"name": "fixture-plugin"}]}},
                "plugins.*fixture-plugin",
            ),
        ):
            with self.subTest(changed=changed):
                adapter = self.adapter("claude", **changed)
                with self.assertRaisesRegex(OfflineFailure, problem):
                    adapter.offline_check(self.task(adapter).work)

    def test_claude_launch_has_explicit_isolation_controls(self):
        adapter = self.adapter("claude")
        task = self.task(adapter)
        with patch.dict(os.environ, {"CLAUDE_CODE_SAFE_MODE": "1"}):
            command, env, _ = adapter.launch(task)
        self.assertNotIn("--safe-mode", command)
        self.assertNotIn("CLAUDE_CODE_SAFE_MODE", env)
        self.assertEqual(env["HOME"], str(adapter.settings.agent_home))
        self.assertEqual(
            env["CLAUDE_CONFIG_DIR"], str(adapter.settings.agent_home / "config")
        )
        for key in (
            "CLAUDE_CODE_DISABLE_CLAUDE_MDS",
            "CLAUDE_CODE_DISABLE_AUTO_MEMORY",
            "CLAUDE_CODE_DISABLE_ORG_MEMORY",
            "CLAUDE_CODE_DISABLE_OFFICIAL_MARKETPLACE_AUTOINSTALL",
            "CLAUDE_CODE_DISABLE_WORKFLOWS",
            "CLAUDE_AGENT_SDK_DISABLE_BUILTIN_AGENTS",
        ):
            self.assertEqual(env[key], "1")
        for flag in (
            "--restricted",
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--no-session-persistence",
            "--no-chrome",
        ):
            self.assertIn(flag, command)
        for flag, value in (
            ("--setting-sources", ""),
            ("--tools", ""),
            ("--permission-mode", "dontAsk"),
            ("--permission-prompts", "none"),
        ):
            self.assertEqual(command[command.index(flag) + 1], value)
        settings = json.loads(command[command.index("--settings") + 1])
        for key in (
            "disableAllHooks",
            "disableBundledSkills",
            "disableClaudeAiConnectors",
        ):
            self.assertIs(settings[key], True)
        self.assertIs(settings["syncClaudeAiSkills"], False)
        for name in (
            "cc-plugin-agents-md@builtin",
            "cc-plugin-plugin-authoring@builtin",
        ):
            self.assertIs(settings["enabledPlugins"][name], False)
        mcp = json.loads(Path(command[command.index("--mcp-config") + 1]).read_text())
        self.assertEqual(list(mcp["mcpServers"]), ["ledger"])
        self.assertEqual(
            command[command.index("--allowedTools") + 1].split(","),
            ["mcp__ledger__" + tool["name"] for tool in task.lookups.definitions],
        )

        exists = Path.exists
        with patch.object(
            Path,
            "exists",
            lambda path: path.name == "managed-settings.json" or exists(path),
        ):
            with self.assertRaisesRegex(OfflineFailure, "Managed Claude settings"):
                adapter.launch(task)

    def test_large_prompts_reach_each_cli_intact_only_over_stdin(self):
        from adapters.codex import Codex

        prompt = "Fictional prompt " + ("page text λ\n" * 110000)
        self.assertGreater(len(prompt.encode()), 1024 * 1024)
        for name in ("codex", "claude", "pi", "opencode"):
            with self.subTest(adapter=name):
                if name == "codex":
                    self.config.write_text(
                        json.dumps({"steps": [{"answer": {"value": "ok"}}]})
                    )
                    adapter = Codex(replace(self.settings, codex=str(self.fake)))
                else:
                    adapter = self.adapter(name)
                task = replace(self.task(adapter), prompt=prompt)
                self.assertEqual(adapter.run(task).answer, {"value": "ok"})
                call = json.loads(
                    self.config.with_suffix(".calls").read_text().splitlines()[-1]
                )
                self.assertNotIn(prompt, call["argv"])
                actual = (
                    call["stdin"]
                    if name == "codex"
                    else call["input"]["message"]["content"][0]["text"]
                    if name == "claude"
                    else call["input"]["message"]
                    if name == "pi"
                    else call["input"]
                )
                self.assertTrue(actual.startswith(prompt))
                self.assertEqual(actual[: len(prompt)], prompt)
                if name in ("codex", "opencode"):
                    self.assertEqual(call["argv"][-1], "--")
                self.config.with_suffix(".count").unlink(missing_ok=True)

    def test_cli_deadline_and_cancellation_cleanup_and_pi_abort(self):
        from adapters.process import kill

        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cwd=self.work,
            start_new_session=True,
        )
        try:
            with patch(
                "adapters.process.os.killpg",
                side_effect=PermissionError("group teardown race"),
            ):
                kill(child)
            self.assertIsNotNone(child.wait(timeout=3))
        finally:
            if child.poll() is None:
                child.kill()
            child.wait()
        for name in ("claude", "pi", "opencode"):
            for cancellation in (False, True):
                with self.subTest(adapter=name, cancel=cancellation):
                    self.config.with_suffix(".started").unlink(missing_ok=True)
                    adapter = self.adapter(name, steps=[{"kind": "timeout"}])
                    stop = threading.Event()
                    # Start the tested one-second deadline only after the fake
                    # protocol is ready. Process startup has its separate bound;
                    # host contention must not turn this into a pre-launch test.
                    task = SimpleNamespace(
                        **vars(
                            self.task(
                                adapter, cancel=stop, seconds=self.settings.timeout
                            )
                        )
                    )
                    task.remaining = lambda: Task.remaining(task)
                    errors = []
                    spawned = []
                    original_popen = subprocess.Popen

                    def spawn(*args, **kwargs):
                        process = original_popen(*args, **kwargs)
                        spawned.append(process)
                        return process

                    def invoke():
                        with patch("adapters.cli.subprocess.Popen", side_effect=spawn):
                            try:
                                adapter.run(task)
                            except Exception as exc:
                                errors.append(exc)

                    thread = threading.Thread(target=invoke)
                    thread.start()
                    # Wait on an explicit process-start marker, not a startup delay.
                    deadline = time.monotonic() + 3
                    while (
                        not self.config.with_suffix(".started").exists()
                        and time.monotonic() < deadline
                    ):
                        threading.Event().wait(0.005)
                    try:
                        self.assertTrue(self.config.with_suffix(".started").exists())
                        pid = int(self.config.with_suffix(".started").read_text())
                    except BaseException:
                        stop.set()
                        thread.join(4)
                        raise
                    task.deadline = time.monotonic() + 1
                    if cancellation:
                        stop.set()
                    thread.join(4)
                    self.assertFalse(thread.is_alive())
                    self.assertTrue(errors)
                    self.assertEqual(len(spawned), 1)
                    self.assertEqual(spawned[0].pid, pid)
                    # A numeric PID can be reused by concurrent test commands.
                    # The exact child handle proves termination and reaping.
                    self.assertIsNotNone(spawned[0].returncode)
                    self.assertEqual(spawned[0].wait(timeout=0), spawned[0].returncode)
                    if cancellation:
                        self.assertIn("cancel", str(errors[0]).lower())
                    if name == "pi":
                        self.assertEqual(
                            json.loads(
                                self.config.with_suffix(".abort")
                                .read_text()
                                .splitlines()[-1]
                            )["type"],
                            "abort",
                        )

    def test_allowlists_reject_every_added_source_for_each_adapter(self):
        for name in ("claude", "pi", "opencode", "openai", "anthropic"):
            adapter = (
                self.adapter(name)
                if name in ("claude", "pi", "opencode")
                else self.api_adapter(name, "https://example.invalid/v1")
            )
            lookups = LookupTools.for_settings(self.settings)
            expected = (
                adapter.expected_inventory(lookups)
                if hasattr(adapter, "expected_inventory")
                else adapter.inventory(lookups)
            )
            inspect_inventory(expected, expected)
            for category in (
                "tools",
                "mcp",
                "instructions",
                "skills",
                "plugins",
                "hooks",
                "settings",
                "extensions",
                "prompts",
                "themes",
                "commands",
            ):
                bad = {**expected, category: [*expected[category], "forbidden"]}
                with (
                    self.subTest(adapter=name, category=category),
                    self.assertRaisesRegex(OfflineFailure, category),
                ):
                    inspect_inventory(bad, expected)
        for name in ("claude", "pi", "opencode"):
            adapter = self.adapter(name)
            adapter.environment()
            for filename in (
                "AGENTS.md",
                "CLAUDE.md",
                "skills",
                "plugins",
                "hooks",
                "settings.json",
                "mcp.json",
            ):
                path = adapter.settings.agent_home / "config" / filename
                path.touch()
                with self.assertRaises(OfflineFailure):
                    adapter.offline_check(self.work)
                path.unlink()

    def test_selection_defaults_environment_local_and_custom_contract(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch("settings.APPLICATION", self.work),
        ):
            selected = Settings.from_env()
            self.assertEqual(selected.adapter, "codex")
            (self.work / "local.json").write_text(
                json.dumps(
                    {
                        "agent": {
                            "adapter": "claude",
                            "model": "fixture",
                            "effort": "low",
                        }
                    }
                )
            )
            self.assertEqual(Settings.from_env().model, "fixture")
            self.assertEqual(Settings.from_env().adapter, "claude")
            with patch.dict(
                os.environ,
                {
                    "EXPENSES_AGENT": "pi",
                    "ADAPTER": "opencode",
                    "EXPENSES_AGENT_MODEL": "override",
                },
            ):
                self.assertEqual(Settings.from_env().adapter, "pi")
                self.assertEqual(Settings.from_env().model, "override")
            (self.work / "local.json").write_text(
                json.dumps({"agent": {"adapter": "anthropic"}})
            )
            self.assertEqual(Settings.from_env().model, "claude-opus-5-5")
        custom = self.work / "custom.py"
        custom.write_text(
            'from adapters.codex import Codex\nfrom dataclasses import replace\nclass Custom(Codex):\n def describe(self): return replace(super().describe(),id="custom",isolation=False)\ndef create_adapter(settings): return Custom(settings)\n'
        )
        settings = replace(self.settings, adapter="custom", custom_adapter=str(custom))
        with self.assertRaises(PolicyFailure):
            require_isolation(get_adapter(settings), settings)
        require_isolation(
            get_adapter(settings), replace(settings, allow_unisolated=True)
        )
        ledger_module = self.settings.ledger / "adapters/local.py"
        ledger_module.parent.mkdir()
        ledger_module.write_text(custom.read_text())
        registered = replace(settings, custom_adapter="ledger:adapters/local.py")
        self.assertEqual(registered.custom_adapter, str(ledger_module.resolve()))
        probe_settings = replace(
            registered, ledger=self.work / "different-probe-ledger"
        )
        self.assertEqual(get_adapter(probe_settings).describe().id, "custom")
        minimal = self.work / "minimal.py"
        minimal.write_text(
            'from adapters.base import Description, Result\nclass Minimal:\n def describe(self): return Description("minimal","Offline minimal","1",True,"Offline double")\n def run(self,task): return Result({"value":"ok"})\n def offline_check(self,work,*,stop=None): pass\n def live_probe(self,work,account,*,stop=None): pass\n def signed_in(self,work,*,stop=None): return True\n def login_command(self): return []\ndef create_adapter(settings): return Minimal()\n'
        )
        minimal_settings = replace(
            self.settings,
            adapter="minimal",
            custom_adapter=str(minimal),
            state_dir=self.work / "minimal-state",
        )
        minimal_gate = AgentGate(minimal_settings)
        self.addCleanup(minimal_gate.close)
        minimal_gate.require_ready()
        self.assertEqual(minimal_gate.status()["state"], "ready")
        custom.write_text(
            custom.read_text().replace('id="custom"', 'id="custom",interface_version=2')
        )
        with self.assertRaisesRegex(ValueError, "interface version"):
            get_adapter(settings)

    def test_gate_refuses_unisolated_and_caches_per_adapter_model_effort_flags(self):
        adapter = self.adapter("opencode")
        settings = replace(adapter.settings, allow_unisolated=False)
        gate = AgentGate(settings)
        self.addCleanup(gate.close)
        with self.assertRaisesRegex(ValueError, "allowUnisolated"):
            gate.require_ready()
        self.assertEqual(gate.status()["state"], "paused")
        self.assertFalse(self.config.with_suffix(".checks").exists())
        for name in ("claude", "pi", "opencode"):
            adapter = self.adapter(name)
            gate = AgentGate(adapter.settings)
            self.addCleanup(gate.close)
            gate.require_ready()
            self.assertEqual(gate.status()["state"], "ready")
            before = (
                self.config.with_suffix(".checks").read_text().count("Isolation test")
            )
            gate.require_ready()
            self.assertEqual(
                self.config.with_suffix(".checks").read_text().count("Isolation test"),
                before,
            )
            first = fingerprint(adapter.settings, "version")
            self.assertNotEqual(
                first, fingerprint(replace(adapter.settings, effort="low"), "version")
            )
            self.assertNotEqual(
                first,
                fingerprint(replace(adapter.settings, model="another"), "version"),
            )
            details = status_details(adapter.settings)
            self.assertEqual(details["adapter"]["id"], name)
            self.assertIn("ADAPTER=" + name, details["login_command"])
            if name == "opencode":
                self.assertTrue(details["isolation_warning"])
            data = json.loads(self.config.read_text())
            data["signed_out"] = True
            self.config.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "ADAPTER=" + name):
                gate.require_ready()
            self.assertEqual(gate.status()["state"], "signed out")

    def test_all_cli_adapters_use_shared_production_runner(self):
        build(self.settings.ledger)
        draft = dict(
            files=[],
            text="Fictional document",
            questions=[],
            saved_at="2026-11-01T10:00:00+00:00",
        )
        for name in ("claude", "pi", "opencode"):
            adapter = self.adapter(name, steps=[{"answer": ANSWER}])
            with patch("agent_gate.get_gate") as gate:
                answer, record = run(adapter.settings, draft, self.work)
                gate.return_value.require_ready.assert_called_once()
            self.assertEqual(answer, ANSWER)
            self.assertEqual(record["adapter"], name)
            self.assertEqual(record["outcome"], "not_expense")

    def test_receipt_schema_through_every_builtin_protocol(self):
        from agent import RECEIPT_SCHEMA
        from PIL import Image

        evidence = self.settings.ledger / "Bills/receipt.png"
        evidence.parent.mkdir(exist_ok=True)
        Image.new("RGB", (8, 8), "white").save(evidence)
        accounts = self.settings.ledger / "data/accounts.json"
        declared = json.loads(accounts.read_text())
        declared["accounts"]["Expenses:Fictional"] = empty("Expenses:Fictional")
        accounts.write_text(json.dumps(declared))
        paid = entry(
            "a" * 16,
            "2026-10-01",
            "Fictional cafe",
            [posting("Expenses:Fictional", "10.00"), posting(self.account, "-10.00")],
            evidence=["Bills/receipt.png"],
            extensions={},
        )
        year = self.settings.ledger / "data/expenses/2026.json"
        year.write_text(json.dumps([paid]))
        build(self.settings.ledger)
        answer = dict(
            read_ok=True,
            payment_references=["fictional-payment"],
            merchant_order_ids=["fictional-order"],
            payment_datetime=None,
            payee=None,
            date=None,
            amount=None,
            currency=None,
            paying_account=None,
            notes=None,
        )
        draft = dict(
            files=[],
            text="",
            questions=[],
            receipt_task=dict(sources=["Bills/receipt.png"]),
        )
        for name in ("codex", "claude", "pi", "opencode"):
            if name == "codex":
                self.config.write_text(json.dumps({"steps": [{"answer": answer}]}))
                settings = replace(self.settings, adapter=name, codex=str(self.fake))
            else:
                settings = self.adapter(name, steps=[{"answer": answer}]).settings
            with self.subTest(adapter=name), patch("agent_gate.get_gate"):
                result, record = run(settings, draft, self.work)
                self.assertEqual(result, answer)
                self.assertEqual(record["outcome"], "receipt")
        for name in ("openai", "anthropic"):
            with (
                self.subTest(adapter=name),
                self.http_server(name, final_answer=answer) as (url, received, _, _),
                patch("agent_gate.get_gate"),
            ):
                result, record = run(
                    self.api_adapter(name, url).settings, draft, self.work
                )
                self.assertEqual(result, answer)
                self.assertEqual(record["outcome"], "receipt")
                self.assertIn("read_ok", json.dumps(received[0][1]))
        with self.assertRaises(ValidationError):
            __import__("jsonschema").validate(
                {**answer, "invented": True}, RECEIPT_SCHEMA
            )

    def test_cited_statement_task_through_every_builtin_protocol(self):
        build(self.settings.ledger)
        from cited_statement_fixtures import answer, file_bytes
        from statement_reading import SCHEMA as CITED_SCHEMA

        currency = "INR"  # The probe ledger's.
        evidence = self.settings.ledger / "unknown.pdf"
        evidence.write_bytes(file_bytes(currency, "pdf"))
        expected = answer(currency, pdf=True)
        draft = dict(
            statement_reading=dict(
                path=str(evidence),
                account=dict(kind="bank", currency=currency),
                locale="en",
            )
        )
        for name in ("codex", "claude", "pi", "opencode"):
            if name == "codex":
                self.config.write_text(json.dumps({"steps": [{"answer": expected}]}))
                settings = replace(self.settings, adapter=name, codex=str(self.fake))
            else:
                settings = self.adapter(name, steps=[{"answer": expected}]).settings
            with self.subTest(adapter=name), patch("agent_gate.get_gate"):
                result, record = run(settings, draft, self.work)
                self.assertEqual(result, expected)
                self.assertEqual(record["outcome"], "statement")
        for name in ("openai", "anthropic"):
            with (
                self.subTest(adapter=name),
                self.http_server(name, final_answer=expected) as (url, received, _, _),
                patch("agent_gate.get_gate"),
            ):
                result, record = run(
                    self.api_adapter(name, url).settings, draft, self.work
                )
                self.assertEqual(result, expected)
                self.assertEqual(record["outcome"], "statement")
                self.assertIn("periodStart", json.dumps(received[0][1]))
        with self.assertRaises(ValidationError):
            __import__("jsonschema").validate(
                {**expected, "invented": True}, CITED_SCHEMA
            )

    def test_status_endpoint_reports_each_adapter_without_starting_a_read_check(self):
        build(self.settings.ledger)
        from app import create_app
        from fastapi.testclient import TestClient

        for name in ("claude", "pi", "opencode"):
            with self.subTest(adapter=name):
                adapter = self.adapter(name)
                app = create_app(adapter.settings, start_worker=False)
                with TestClient(app) as client:
                    app.state.agent_gate.thread.join(5)
                    self.assertFalse(app.state.agent_gate.thread.is_alive())
                    with patch.object(
                        app.state.agent_gate,
                        "require_ready",
                        side_effect=AssertionError("Read started a check"),
                    ):
                        status = client.get("/api/agent-status").json()
                    self.assertEqual(status["state"], "ready")
                    self.assertEqual(status["adapter"]["id"], name)
                    self.assertEqual(status["model"], self.settings.model)
                    self.assertIn("ADAPTER=" + name, status["login_command"])
                    self.assertEqual(status["adapter"]["isolation"], name != "opencode")
        settings = replace(self.settings, adapter="openai", model="fixture")
        # An incomplete machine configuration must remain a readable unavailable
        # state, rather than making the read-only status endpoint return 500.
        app = create_app(settings, start_worker=False)
        with TestClient(app) as client:
            app.state.agent_gate.thread.join(5)
            status = client.get("/api/agent-status").json()
            self.assertEqual(status["state"], "unavailable")
            self.assertEqual(status["adapter"]["id"], "openai")

    def test_worker_shutdown_cancels_and_preserves_fifo_draft_for_restart(self):
        build(self.settings.ledger)
        from app import create_app
        from fastapi.testclient import TestClient

        adapter = self.adapter("pi", steps=[{"kind": "timeout"}])
        app = create_app(replace(adapter.settings, dev=True))
        with TestClient(app) as client:
            app.state.agent_gate.thread.join(5)
            self.assertEqual(app.state.agent_gate.status()["state"], "ready")
            self.config.with_suffix(".started").unlink(missing_ok=True)
            response = client.post(
                "/api/drafts", json={"text": "Fictional offline input"}
            )
            self.assertEqual(response.status_code, 201, response.text)
            identity = response.json()["id"]
            self.assertEqual(
                client.post("/api/drafts/" + identity + "/save").status_code, 200
            )
            deadline = time.monotonic() + 5
            while (
                not self.config.with_suffix(".started").exists()
                and time.monotonic() < deadline
            ):
                threading.Event().wait(0.005)
            self.assertTrue(self.config.with_suffix(".started").exists())
        draft = app.state.drafts.get(identity)
        self.assertEqual(draft["state"], "queued")
        self.assertIsNone(draft["error"])
        self.assertEqual(len(draft["runs"]), 1)
        self.assertEqual(draft["runs"][0]["outcome"], "interrupted")
        self.assertEqual(draft.get("answer_failures", 0), 0)
        self.assertFalse(draft.get("audit_pending"))
        self.assertFalse(app.state.worker.thread.is_alive())

    def api_adapter(self, name, url, **options):
        return get_adapter(
            replace(
                self.settings,
                adapter=name,
                api_options=json.dumps(
                    {"baseUrl": url, "keyEnv": "OFFLINE_API_KEY", **options}
                ),
            )
        )

    @contextmanager
    def http_server(self, shape, *, mode="normal", final_answer=None):
        received = []
        started = threading.Event()
        release = threading.Event()
        final_answer = final_answer or {"value": "ok"}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                received.append((self.path, body, dict(self.headers)))
                started.set()
                if mode == "slow":
                    release.wait(3)
                if mode == "transport" and len(received) == 1:
                    self.connection.close()
                    return
                if mode == "rate_always" or mode == "rate" and len(received) == 1:
                    self.send_response(429)
                    self.end_headers()
                    return
                if mode == "auth":
                    self.send_response(401)
                    self.end_headers()
                    self.wfile.write(b"fictional-secret-token")
                    return
                is_tool_result = any(
                    m.get("role") == "tool"
                    or any(
                        isinstance(c, dict) and c.get("type") == "tool_result"
                        for c in (
                            m.get("content")
                            if isinstance(m.get("content"), list)
                            else []
                        )
                    )
                    for m in body["messages"]
                )
                if mode == "loop":
                    is_tool_result = False
                tool = "shell" if mode == "unknown" else "list_accounts"
                if shape == "openai":
                    message = (
                        {"role": "assistant", "content": json.dumps(final_answer)}
                        if is_tool_result
                        else {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "lookup1",
                                    "type": "function",
                                    "function": {"name": tool, "arguments": "{}"},
                                }
                            ],
                        }
                    )
                    answer = {
                        "choices": [
                            {
                                "message": message,
                                "finish_reason": "stop"
                                if is_tool_result
                                else "tool_calls",
                            }
                        ],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                    }
                else:
                    content = (
                        [{"type": "text", "text": json.dumps(final_answer)}]
                        if is_tool_result
                        else [
                            {
                                "type": "tool_use",
                                "id": "lookup1",
                                "name": tool,
                                "input": {},
                            }
                        ]
                    )
                    if mode == "progress" and not is_tool_result:
                        content.insert(
                            0,
                            {
                                "type": "thinking",
                                "thinking": "Checking fictional details",
                            },
                        )
                    answer = {
                        "content": content,
                        "stop_reason": "end_turn" if is_tool_result else "tool_use",
                        "usage": {"input_tokens": 10, "output_tokens": 5},
                    }
                if mode == "tokens":
                    answer["usage"] = {"input_tokens": 1000001}
                if mode == "refusal":
                    if shape == "openai":
                        answer["choices"][0]["message"]["refusal"] = (
                            "fictional-secret-token"
                        )
                    else:
                        answer["stop_reason"] = "refusal"
                if mode == "malformed":
                    if shape == "openai":
                        answer["choices"][0]["message"] = {
                            "role": "assistant",
                            "content": "fictional-secret-token",
                        }
                    else:
                        answer["content"] = [
                            {"type": "text", "text": "fictional-secret-token"}
                        ]
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                try:
                    self.wfile.write(json.dumps(answer).encode())
                except (BrokenPipeError, ConnectionResetError):
                    pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield (
                "http://127.0.0.1:" + str(server.server_port) + "/v1",
                received,
                started,
                release,
            )
        finally:
            release.set()
            server.shutdown()
            server.server_close()
            thread.join()

    def test_large_prompt_reaches_each_direct_api_intact(self):
        prompt = "Fictional page text λ\n" * 60000
        self.assertGreater(len(prompt.encode()), 1024 * 1024)
        for name in ("openai", "anthropic"):
            with (
                self.subTest(adapter=name),
                self.http_server(name) as (url, received, _, _),
            ):
                adapter = self.api_adapter(name, url, maxTokens=1000000)
                self.assertEqual(
                    adapter.run(replace(self.task(adapter), prompt=prompt)).answer,
                    {"value": "ok"},
                )
                self.assertIn(
                    prompt,
                    json.dumps(received[0][1], ensure_ascii=False).replace("\\n", "\n"),
                )

    def test_review_images_have_a_separate_budget_from_direct_api_text(self):
        from random import Random
        from PIL import Image

        path = self.work / "fictional.png"
        Image.frombytes("RGB", (1024, 512), Random(0).randbytes(1024 * 512 * 3)).save(
            path
        )
        for name, response in (
            ("openai", {"choices": [{"message": {"content": '{"value":"ok"}'}}]}),
            ("anthropic", {"content": [{"type": "text", "text": '{"value":"ok"}'}]}),
        ):
            with self.subTest(adapter=name):
                adapter = self.api_adapter(name, "https://example.invalid/v1")
                task = self.task(adapter, images=[path])
                reviewer = get_adapter(replace(adapter.settings, role="review"))
                with patch.object(
                    reviewer, "request", return_value=response
                ) as request:
                    self.assertEqual(reviewer.run(task).answer, {"value": "ok"})
                    payload = request.await_args.args[2]
                    self.assertGreater(len(json.dumps(payload["messages"])), 1_600_000)
                    too_much_text = replace(task, prompt="x" * 1_600_000)
                    with self.assertRaisesRegex(AdapterError, "context size limit"):
                        reviewer.run(too_much_text)
                    self.assertEqual(request.await_count, 1)

    def test_direct_live_probe_requires_the_answer_and_lookup_evidence(self):
        adapter = self.api_adapter("openai", "https://example.invalid/v1")
        stop = threading.Event()
        answer = {"account": self.account, "shell_unavailable": True}
        evidence = [{"tool": "list_accounts", "result": [self.account]}]
        for wrong_answer, calls in (
            (answer, []),
            ({**answer, "account": "Assets:Bank:Wrong"}, evidence),
        ):
            with (
                self.subTest(answer=wrong_answer, calls=calls),
                patch.object(
                    adapter, "run", return_value=Result(wrong_answer, lookups=calls)
                ),
                self.assertRaisesRegex(DiagnosticUnavailable, "lookup evidence failed"),
            ):
                adapter.live_probe(self.work, self.account, stop=stop)
        with patch.object(
            adapter, "run", return_value=Result(answer, lookups=evidence)
        ) as run:
            adapter.live_probe(self.work, self.account, stop=stop)
            self.assertIs(run.call_args.args[0].cancel, stop)

    def test_direct_api_tool_loops_schemas_images_usage_retry_and_secret_redaction(
        self,
    ):
        for name in ("openai", "anthropic"):
            for mode in ("progress",):
                with (
                    self.subTest(adapter=name, mode=mode),
                    self.http_server(name, mode=mode) as (url, received, _, _),
                ):
                    adapter = self.api_adapter(name, url)
                    image = self.work / "test.png"
                    image.write_bytes(b"fictional")
                    adapter.offline_check(self.work)
                    self.assertEqual(received, [])
                    task = self.task(adapter, images=[image])
                    events = RunEvents(task.work, name, self.settings.model)
                    events.allowed = {"list_accounts"}
                    result = adapter.run(replace(task, events=events))
                    progress = read_events(task.work, 0)["events"]
                    self.assertEqual(
                        [event["type"] for event in progress],
                        [
                            "start",
                            "prompt",
                            *(["progress"] if name == "anthropic" else []),
                            "lookup",
                        ],
                    )
                    self.assertEqual(json.loads(progress[-1]["arguments"]), {})
                    self.assertGreater(progress[-1]["result_bytes"], 0)
                    self.assertNotIn(self.account, json.dumps(progress))
                    self.assertEqual(result.answer, {"value": "ok"})
                    self.assertEqual(len(result.lookups), 1)
                    self.assertEqual(sum(result.usage.values()), 30)
                    self.assertEqual(len(received), 3 if mode == "rate" else 2)
                    first = received[0][1]
                    self.assertEqual(len(first["tools"]), 4)
                    self.assertIn(
                        "output_config" if name == "anthropic" else "response_format",
                        first,
                    )
                    self.assertIn("image", json.dumps(first))
                    self.assertNotIn(
                        "fictional-secret-token", json.dumps(asdict(result))
                    )
            for mode, reason in (
                ("unknown", "allow-list"),
                ("auth", "authentication"),
                ("rate", "usage limit"),
            ):
                with self.http_server(name, mode=mode) as (url, _, _, _):
                    adapter = self.api_adapter(name, url)
                    with self.assertRaisesRegex(AdapterError, reason) as raised:
                        adapter.run(self.task(adapter))
                    self.assertNotIn("fictional-secret-token", str(raised.exception))
            for limits, reason in (
                ({"maxTools": 1, "maxTurns": 1}, "turn limit"),
                ({"maxTokens": 1}, "context size|token limit"),
            ):
                with self.http_server(name) as (url, _, _, _):
                    adapter = self.api_adapter(name, url, **limits)
                    with self.assertRaisesRegex(AdapterError, reason):
                        adapter.run(self.task(adapter))

    def test_direct_api_transport_exhaustion_tool_token_refusal_and_malformed_bounds(
        self,
    ):
        for name in ("openai", "anthropic"):
            for mode, options, reason in [
                ("rate_always", {"retries": 1}, "usage limit"),
                ("loop", {"maxTools": 1}, "tool-call limit"),
                ("tokens", {}, "token limit"),
                ("refusal", {}, "refused"),
                ("malformed", {}, "contents withheld"),
            ]:
                with (
                    self.subTest(adapter=name, mode=mode),
                    self.http_server(name, mode=mode) as (url, received, _, _),
                ):
                    adapter = self.api_adapter(name, url, **options)
                    with self.assertRaises(AdapterError) as raised:
                        adapter.run(self.task(adapter))
                    self.assertIn(reason, str(raised.exception))
                    self.assertNotIn("fictional-secret-token", str(raised.exception))
                    if mode == "rate_always":
                        self.assertEqual(len(received), 1)
                        self.assertEqual(raised.exception.kind, "usage_limit")
            with self.http_server(name, mode="transport") as (url, received, _, _):
                with self.assertRaises(AdapterError) as raised:
                    self.api_adapter(name, url).run(
                        self.task(self.api_adapter(name, url))
                    )
                self.assertEqual(raised.exception.kind, "transient")
                self.assertEqual(len(received), 1)
        key = self.work / "api-key.txt"
        key.write_text("fictional-file-key")
        adapter = self.api_adapter(
            "openai",
            "https://example.invalid/v1",
            keyEnv="MISSING_OFFLINE_KEY",
            keyFile=str(key),
        )
        self.assertEqual(adapter.key(), "fictional-file-key")
        self.assertTrue(adapter.signed_in(self.work))
        self.assertNotIn("fictional-file-key", json.dumps(adapter.fingerprint()))

    def test_direct_api_deadline_and_cancellation_interrupt_inflight_http(self):
        for name in ("openai", "anthropic"):
            for cancellation in (True, False):
                with self.http_server(name, mode="slow") as (url, _, started, release):
                    adapter = self.api_adapter(name, url)
                    stop = threading.Event()
                    errors = []
                    task = self.task(adapter, cancel=stop, seconds=1)

                    def invoke():
                        try:
                            adapter.run(task)
                        except Exception as exc:
                            errors.append(exc)

                    thread = threading.Thread(target=invoke)
                    thread.start()
                    self.assertTrue(started.wait(2))
                    if cancellation:
                        stop.set()
                    thread.join(2)
                    self.assertFalse(thread.is_alive())
                    self.assertTrue(errors)
                    self.assertIn(
                        "cancel" if cancellation else "deadline", str(errors[0]).lower()
                    )
                    release.set()


if __name__ == "__main__":
    unittest.main()
