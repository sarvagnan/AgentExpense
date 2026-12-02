"""Run the same write and observe both real format 2 commits on cloned fixtures."""

from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timezone
from itertools import count
import json
import os
import shutil
import unittest
from unittest.mock import patch

from support import Fixture, format2_only
from transactions import clean, jj

NOW = datetime(2026, 11, 25, 12, tzinfo=timezone.utc)
OPERATION = "a" * 32
CLIENT = dict(client_time=NOW.isoformat(), client_zone="UTC")


def files(root):
    return {
        str(path.relative_to(root)): path.read_bytes()
        for name in ("ledger.json", "data", "Bills", "Trash", "expense_ledger.ledger")
        for path in (
            (root / name).rglob("*") if (root / name).is_dir() else [root / name]
        )
        if path.is_file()
    }


@format2_only("parity")
class WriteParity(Fixture):
    # Skip per test, not per class: the server runner counts executed tests
    # against discovery, and a class-level skip leaves its tests uncounted.
    def setUp(self):
        try:
            import agentexpense_core
        except ModuleNotFoundError as error:
            if (
                error.name != "agentexpense_core"
                or os.environ.get("AGENTEXPENSE_REQUIRE_CORE") == "1"
            ):
                raise
            self.skipTest("Rust wheel is missing. Run make core.")
        self.core = agentexpense_core
        super().setUp()

    def compare_write(
        self,
        run,
        *,
        refusals=None,
        plans=1,
        recover=None,
        expect_clean=True,
        first_id=1,
    ):
        """Run a deterministic caller. Map legacy error messages to wire refusal codes."""
        observations = []
        jj_config = self.base / "parity-jj.toml"
        jj_config.write_text(
            '[user]\nname = "Offline Test"\nemail = "test@example.invalid"\n'
        )
        for enabled in ("0", "1"):
            root = self.base / f"ledger-parity-{enabled}"
            shutil.copytree(self.ledger, root, symlinks=True)
            settings = replace(self.settings, ledger=root)
            request_ids = defaultdict(lambda: count(first_id))
            before = jj(root, "log", "-r", "main", "--no-graph", "-T", "commit_id")
            with (
                patch.dict(os.environ, EXPENSES_CORE=enabled, JJ_CONFIG=str(jj_config)),
                patch(
                    "secrets.token_hex",
                    side_effect=lambda n: f"{next(request_ids[n]):0{n * 2}x}",
                ),
                patch("audit.stamp", return_value=NOW.isoformat()),
                patch(
                    "transactions._refresh",
                    side_effect=lambda _, result: {**result, "data_stale": False},
                ),
                patch.object(
                    self.core, "plan_write", wraps=self.core.plan_write
                ) as planner,
                patch("write_commands.log.warning") as fallback,
            ):
                try:
                    result = run(settings)
                    fault = None
                except (ValueError, RuntimeError) as error:
                    fault = (
                        getattr(
                            error,
                            "code",
                            (refusals or {}).get(str(error), type(error).__name__),
                        ),
                        str(error),
                        getattr(error, "details", None),
                    )
                    result = None
                self.assertEqual(planner.call_count, plans if enabled == "1" else 0)
                fallback.assert_not_called()
                if recover:
                    recover(settings)
            self.assertEqual(clean(root), expect_clean)
            self.assertEqual(list((root / "drafts").rglob("transaction.json")), [])
            commits = [
                json.loads(line)
                for line in jj(
                    root,
                    "log",
                    "-r",
                    f"{before}..main",
                    "--no-graph",
                    "-T",
                    'json({"id" => commit_id, "message" => description}) ++ "\\n"',
                ).splitlines()
            ]
            if result and "commit_id" in result:
                # Sweep commits may follow a settings receipt. Match the
                # receipt to its position on main without jj's own clock.
                positions = {
                    commit["id"]: index for index, commit in enumerate(commits)
                }
                positions[before] = -1
                self.assertIn(result["commit_id"], positions)
                result = {**result, "commit_id": positions[result["commit_id"]]}
            messages = [commit["message"] for commit in commits]
            persisted = files(root)
            audit = {
                path: data
                for path, data in persisted.items()
                if path.startswith("data/additions/")
            }
            observations.append(
                dict(
                    files=persisted,
                    audit=audit,
                    messages=messages,
                    result=result,
                    refusal=fault,
                )
            )
        # Stop at the differing field so binary evidence does not obscure the cause.
        python, rust = observations
        for field in ("refusal", "result", "messages", "audit", "files"):
            self.assertEqual(python[field], rust[field], field)
        return rust
