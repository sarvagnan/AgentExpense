"""Refresh and serving obey the same private provenance boundary as builders."""

from dataclasses import replace
import json
import os
from pathlib import Path
from unittest.mock import patch
from support import Fixture


class DataOutputTests(Fixture):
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
        with self.client(worker=False, dashboard_data=output) as client:
            job = client.app.state.data_refresh
            self.assertTrue(job.wait_idle(60))
            result = job.result({})
            self.assertTrue(result["data_stale"])
            self.assertIn("DASHBOARD_DATA_REPLACE=1", result["refresh_error"])
            self.assertEqual({p: p.read_bytes() for p in before}, before)
            self.assertEqual(client.get("/data/dashboard.json.gz").content, b"existing")
            self.assertEqual(client.get("/data/.source-ledger.json").status_code, 404)

    def test_first_refresh_removes_retired_pending_exports(self):
        self.activate_format3()
        output = self.base / "upgrade-output"
        paths = [
            output / "app/data/pending-transactions.json",
            output / "public/data/pending-transactions.json.gz",
            output / "public/data/pending-transactions.json.br",
        ]
        for path in paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"stale pending rows")
        with self.client(worker=False, dashboard_data=output) as client:
            refresh = client.app.state.data_refresh
            self.assertTrue(refresh.wait_idle(60))
            self.assertFalse(refresh.status()["data_stale"], refresh.status())
            for path in paths:
                with self.subTest(path=path.name):
                    self.assertFalse(path.exists())
            for suffix in ("", ".gz", ".br"):
                with self.subTest(suffix=suffix):
                    self.assertEqual(
                        client.get(
                            "/data/pending-transactions.json" + suffix
                        ).status_code,
                        404,
                    )
            self.assertEqual(client.get("/data/dashboard.json.gz").status_code, 200)

    def test_data_file_replaced_while_served_is_sent_whole(self):
        # A save's data rebuild can replace a published file between the size check and
        # the read. The response must be one whole version with a matching length.
        import starlette.responses

        real_open = starlette.responses.anyio.open_file
        rebuilt = b"rebuilt version"

        async def replace_then_open(path, *args, **kwargs):
            if str(path).endswith("dashboard.json.gz"):
                fresh = Path(path).with_suffix(".tmp")
                fresh.write_bytes(rebuilt)
                os.replace(fresh, path)
            return await real_open(path, *args, **kwargs)

        with self.client(
            worker=False, dashboard_data=self.base / "served-output"
        ) as client:
            self.assertTrue(client.app.state.data_refresh.wait_idle(60))
            previous = client.get("/data/dashboard.json.gz").content
            # Serving reads one opened version; FileResponse's stat-then-open would not.
            with patch.object(
                starlette.responses.anyio, "open_file", replace_then_open
            ):
                response = client.get("/data/dashboard.json.gz")
        self.assertEqual(response.status_code, 200)
        self.assertIn(response.content, (previous, rebuilt))
        self.assertEqual(int(response.headers["content-length"]), len(response.content))
        self.assertEqual(response.headers["cache-control"], "no-store")

    def test_dashboard_data_dir_selects_the_output_root(self):
        with patch.dict(
            os.environ, {"DASHBOARD_DATA_DIR": str(self.base / "redirected")}
        ):
            settings = replace(self.settings, dashboard_data=None)
        self.assertEqual(settings.dashboard_data, self.base / "redirected")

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
