"""Refresh and serving obey the same private provenance boundary as builders."""

from dataclasses import replace
import hashlib
import json
import os
from unittest.mock import patch
from support import Fixture
from transactions import refresh


class DataOutputTests(Fixture):
    def test_name_only_reuse_refuses_relevant_or_rewritten_audit(self):
        from data_refresh import rename_inputs

        root = self.ledger
        name = "data/additions/2026.jsonl"
        audit = root / name
        audit.parent.mkdir(exist_ok=True)
        original = b'{"kind":"change"}\n'
        audit.write_bytes(original)
        previous = {name: hashlib.sha256(original).hexdigest()}
        reuse, _ = rename_inputs(root, previous, {}, set(), {})
        manifest = root / "ledger.json"
        manifest.write_text(
            json.dumps(dict(json.loads(manifest.read_bytes()), name="New fixture name"))
        )
        for raw, expected in (
            (original + b'{"kind":"change"}\n', True),
            (original + b'{"kind":"draft"}\n', False),
            (b'{"kind":"draft"}\n' + original, False),
        ):
            with self.subTest(raw=raw):
                audit.write_bytes(raw)
                _, allowed = rename_inputs(
                    root, previous, previous, {"ledger.json", name}, reuse
                )
                self.assertEqual(allowed, expected)

        audit.write_bytes(original + b'{"kind":"change"}\n')
        changed = {"ledger.json", name}
        price_name = "data/prices/fictional.json"
        price = root / price_name
        price.parent.mkdir(exist_ok=True)
        price.write_bytes(b'{"kind":"change"}\n')
        inputs = {
            **previous,
            price_name: hashlib.sha256(price.read_bytes()).hexdigest(),
        }
        _, allowed = rename_inputs(
            root, inputs, previous, changed | {price_name}, reuse
        )
        self.assertFalse(allowed, "A changed price file requires a rebuild")
        manifest.write_text(
            json.dumps(dict(json.loads(manifest.read_bytes()), locale="sv-SE"))
        )
        _, allowed = rename_inputs(root, previous, previous, changed, reuse)
        self.assertFalse(
            allowed, "A change to any other manifest field requires a rebuild"
        )

    def test_refresh_refusal_changes_no_output_and_reports_failure(self):
        self.activate_format3()  # Refresh reads the store.
        settings = replace(self.settings, dashboard_data=self.base / "published-output")
        output = settings.dashboard_data
        stamp = output / "app/data/.source-ledger.json"
        stamp.parent.mkdir(parents=True)
        stamp.write_text(
            json.dumps(dict(format=1, ledger=str(self.base / "another-ledger")))
        )
        published = output / "public/data/dashboard.json.gz"
        published.parent.mkdir(parents=True)
        published.write_bytes(b"existing")
        before = {p: p.read_bytes() for p in output.rglob("*") if p.is_file()}
        with patch("transactions.subprocess.run") as run:
            result = refresh(settings, {})
        run.assert_not_called()
        self.assertTrue(result["data_stale"])
        self.assertIn("DASHBOARD_DATA_REPLACE=1", result["refresh_error"])
        self.assertEqual(
            {p: p.read_bytes() for p in output.rglob("*") if p.is_file()}, before
        )
        with self.client(worker=False, dashboard_data=output) as client:
            self.assertEqual(client.get("/data/dashboard.json.gz").content, b"existing")
            self.assertEqual(client.get("/data/.source-ledger.json").status_code, 404)

    def test_data_file_replaced_while_served_is_sent_whole(self):
        # A save's data rebuild can replace a published file between the size check and
        # the read. The response must be one whole version with a matching length.
        output = self.base / "served-output"
        published = output / "public/data/dashboard.json.gz"
        published.parent.mkdir(parents=True)
        published.write_bytes(b"previous version")
        import starlette.responses

        real_open = starlette.responses.anyio.open_file

        async def replace_then_open(path, *args, **kwargs):
            if str(path) == str(published):
                fresh = published.with_suffix(".tmp")
                fresh.write_bytes(b"rebuilt version, which is longer")
                os.replace(fresh, published)
            return await real_open(path, *args, **kwargs)

        # Serving reads one opened version; FileResponse's stat-then-open would not.
        with (
            self.client(worker=False, dashboard_data=output) as client,
            patch.object(starlette.responses.anyio, "open_file", replace_then_open),
        ):
            response = client.get("/data/dashboard.json.gz")
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            response.content, (b"previous version", b"rebuilt version, which is longer")
        )
        self.assertEqual(int(response.headers["content-length"]), len(response.content))
        self.assertEqual(response.headers["cache-control"], "no-store")

    def test_refresh_sets_explicit_paths_pinned_node_and_offline_npm_environment(self):
        with patch.dict(
            os.environ, {"DASHBOARD_DATA_DIR": str(self.base / "redirected")}
        ):
            settings = replace(self.settings, dashboard_data=None)
        self.assertEqual(settings.dashboard_data, self.base / "redirected")
        with (
            patch("transactions.subprocess.run") as run,
            patch(
                "transactions.node_environment",
                return_value={**os.environ, "npm_config_update_notifier": "false"},
            ),
        ):
            run.return_value.returncode = 0
            self.assertFalse(refresh(settings, {})["data_stale"])
        env = run.call_args.kwargs["env"]
        self.assertEqual(env["npm_config_update_notifier"], "false")
        self.assertEqual(env["DASHBOARD_DATA_DIR"], str(settings.dashboard_data))
        self.assertEqual(env["LEDGER_DIR"], str(self.ledger.resolve()))
        self.assertEqual(os.environ["npm_config_update_notifier"], "false")

    def test_server_refresh_override_replaces_the_other_source(self):
        # The server's background build, which reads the store.
        output = self.base / "server-replace-output"
        stamp = output / "app/data/.source-ledger.json"
        stamp.parent.mkdir(parents=True)
        stamp.write_text(json.dumps(dict(format=1, ledger=str(self.base / "another"))))
        with (
            patch.dict(os.environ, {"DASHBOARD_DATA_REPLACE": "1"}),
            self.client(worker=False, dashboard_data=output) as client,
        ):
            refresh = client.app.state.data_refresh
            self.assertTrue(refresh.wait_idle(60))
            self.assertFalse(refresh.status()["data_stale"], refresh.status())
            self.assertEqual(client.get("/data/dashboard.json.gz").status_code, 200)
        self.assertEqual(
            json.loads(stamp.read_text()),
            dict(format=1, ledger=str(self.ledger.resolve())),
        )
