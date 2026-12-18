"""Provider metadata, operator boundaries and the authenticated picker."""

from dataclasses import replace
import json
import os
import secrets
from unittest.mock import patch

import httpx
from model_catalog import ModelCatalog, discover
from settings import Settings, parse_profile
from support import Fixture


class CatalogTests(Fixture):
    def test_cli_metadata_only_visible_models_and_reported_efforts(self):
        assert self.settings.codex_home is not None
        self.settings.codex_home.mkdir(parents=True, exist_ok=True)

        def model(name, visibility="list"):
            return dict(
                slug=name,
                visibility=visibility,
                supported_reasoning_levels=[
                    dict(effort=e) for e in ["medium", "ultra", "unexpected"]
                ],
            )

        data = dict(
            models=[
                model("luna"),
                model("sol"),
                model("sol"),
                model("hidden", "hide"),
                model("--bad"),
            ]
        )
        with patch("agent_check.invoke", return_value=json.dumps(data)) as invoke:
            self.assertEqual(
                discover(self.settings),
                [(m, e) for m in ("luna", "sol") for e in ("medium", "ultra")],
            )
            self.assertEqual(invoke.call_args.args[0][1:], ["debug", "models"])
            self.assertNotIn("data", invoke.call_args.kwargs)
        settings = replace(self.settings, adapter="claude", agent_binary=str(self.fake))
        data = dict(
            type="control_response",
            response=dict(
                request_id="catalog",
                subtype="success",
                response=dict(
                    models=[
                        dict(
                            value="fast",
                            resolvedModel="haiku",
                            supportedEffortLevels=["medium", "low"],
                        ),
                        dict(value="sonnet", supportedEffortLevels=["high"]),
                        dict(value="fable"),
                    ]
                ),
            ),
        )
        with (
            patch("agent_check.invoke", return_value=json.dumps(data)) as invoke,
            patch("adapters.cli.require_unmanaged_claude"),
        ):
            self.assertEqual(
                discover(settings),
                [
                    ("haiku", "low"),
                    ("haiku", "medium"),
                    ("sonnet", "high"),
                    ("fable", "default"),
                ],
            )
            self.assertEqual(
                json.loads(invoke.call_args.kwargs["data"])["request"],
                {"subtype": "initialize"},
            )

    def test_only_configured_provider_and_transport(self):
        settings = replace(
            self.settings,
            adapter="pi",
            model="north/primary",
            agent_binary=str(self.fake),
        )
        data = dict(
            id="catalog",
            success=True,
            data=dict(models=[dict(provider=p, id="one") for p in ["north", "south"]]),
        )
        with patch("agent_check.invoke", return_value=json.dumps(data)):
            self.assertEqual(discover(settings), [("north/one", "default")])
        with patch("agent_check.invoke", return_value="south/two\nnorth/two\n"):
            self.assertEqual(
                discover(replace(settings, adapter="opencode", allow_unisolated=True)),
                [("north/two", "default")],
            )

        def handle(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.path, "/v1/models")
            self.assertEqual(request.content, b"")
            if not request.url.query:
                return httpx.Response(
                    200,
                    json=dict(
                        data=[dict(id="one", supported_reasoning_efforts=["high"])],
                        has_more=True,
                        last_id="one",
                    ),
                )
            self.assertEqual(request.url.params["after_id"], "one")
            return httpx.Response(
                200, json=dict(data=[dict(id="two"), dict(id="bad name")])
            )

        client = httpx.Client(transport=httpx.MockTransport(handle))
        api = replace(
            settings,
            adapter="openai",
            api_options=json.dumps(dict(baseUrl="https://fixture.invalid/v1")),
        )
        with (
            patch("adapters.direct.DirectAPI.key", return_value=secrets.token_hex(12)),
            patch("httpx.Client", return_value=client) as create,
        ):
            self.assertEqual(discover(api), [("one", "high"), ("two", "default")])
            self.assertFalse(create.call_args.kwargs["follow_redirects"])
            self.assertFalse(create.call_args.kwargs["trust_env"])

    def test_distinguishes_connections_without_exposing_configuration(self):
        profiles = tuple(
            tuple(
                parse_profile(
                    dict(
                        adapter="openai",
                        model="shared",
                        api=dict(
                            baseUrl="https://" + name + ".invalid",
                            keyEnv="PRIVATE_KEY_NAME",
                        ),
                    )
                ).items()
            )
            for name in ("one", "two")
        )
        catalog = ModelCatalog(profiles, self.settings.state_dir)
        with (
            self.client(available_profiles=profiles, catalog=catalog) as client,
            patch(
                "model_catalog.discover", return_value=[("other", "default")]
            ) as fetch,
        ):
            result = client.post(
                "/api/settings/owner", json=dict(action="view", models="load")
            )
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(
                [p["connection"] for p in result.json()["choices"]], [1, 2, 1, 2]
            )
            for value in (result.text, catalog.path.read_text()):
                self.assertNotIn(".invalid", value)
                self.assertNotIn("PRIVATE_KEY_NAME", value)

    def test_refresh_gate_staleness_fallback_and_restart(self):
        path = "/api/settings/owner"
        profiles = tuple(
            tuple(parse_profile(dict(model=name)).items())
            for name in ("first", "second", "third")
        )
        catalog = ModelCatalog(profiles, self.settings.state_dir)
        with (
            self.client(available_profiles=profiles, catalog=catalog) as client,
            patch(
                "model_catalog.discover",
                return_value=[("new", "low"), ("spare", "high")],
            ) as fetch,
            patch("agent_gate.AgentGate.require_ready") as gate,
        ):

            def view(models=None):
                r = client.post(path, json=dict(action="view", models=models))
                self.assertEqual(r.status_code, 200, r.text)
                return r.json()

            view()
            fetch.assert_not_called()
            v = view("load")
            self.assertTrue(v["discovery"])
            self.assertEqual(len(view("load")["choices"]), 5)
            fetch.assert_called_once()
            gate.assert_not_called()

            def save():
                return client.post(
                    path,
                    json=dict(
                        action="agents",
                        request_id=secrets.token_hex(16),
                        version=v["version"],
                        add=0,
                        review=3,
                        reviewFallbacks=[4],
                        profileVersion=v["profileVersion"],
                    ),
                )

            gate.side_effect = ValueError("private diagnostic")
            failed = save()
            self.assertEqual(failed.status_code, 409)
            self.assertNotIn("private diagnostic", failed.text)
            self.assertIsNone(view()["selected"])
            gate.side_effect = None
            gate.reset_mock()
            result = save()
            self.assertEqual(result.status_code, 200, result.text)
            self.assertGreaterEqual(gate.call_count, 2)
            fetch.return_value = []
            last = view("refresh")
            self.assertEqual(last["unavailable"], ["codex"])
            self.assertEqual(last["selected"], [0, 3])
            v = last
            fetch.return_value = [("replacement", "medium")]
            fresh = view("refresh")
            self.assertEqual(save().status_code, 409)
            self.assertEqual(fresh["agents"][1]["model"], "new")
            self.assertEqual(fresh["fallbacks"], dict(review=[5]))
            self.assertEqual(
                client.get("/api/agent-status").json()["reviewer"]["model"], "new"
            )
            self.assertEqual(
                [s.model for s in client.app.state.worker.review_pause.candidates()],
                ["new", "spare"],
            )
        config = self.base / "local.json"
        config.write_text(
            json.dumps(
                dict(
                    agent=dict(model="first"),
                    reviewAgent=dict(model="second"),
                    availableAgents=[dict(model="third")],
                )
            )
        )
        with (
            patch("settings.APPLICATION", self.base),
            patch.dict(
                os.environ,
                dict(
                    LEDGER_DIR=str(self.ledger),
                    EXPENSES_STATE_DIR=str(self.settings.state_dir),
                    EXPENSES_AGENT="",
                    ADAPTER="",
                    EXPENSES_AGENT_BINARY="",
                    EXPENSES_AGENT_EFFORT="",
                    EXPENSES_AGENT_MODEL="",
                ),
            ),
        ):
            restarted = Settings.from_env().for_role("review")
            self.assertEqual(restarted.model, "new")
            self.assertTrue(restarted.restrict_catalog)
            config.write_text(
                json.dumps(dict(json.loads(config.read_text()), discoverModels=False))
            )
            self.assertEqual(Settings.from_env().for_role("review").model, "second")
