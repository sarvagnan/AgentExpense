"""Exercise settings through the authenticated routes in both ledger formats."""

from copy import deepcopy
from dataclasses import replace
import secrets
from unittest.mock import patch
from support import Fixture, dump, load
from store import entries


class OwnerTests(Fixture):
    def rows(self):
        return entries(load(self.view))

    def view_settings(self, client):
        r = client.post("/api/settings/owner", json={"action": "view"})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def save_setting(self, c, action, **kw):
        b = dict(
            action=action,
            request_id=secrets.token_hex(16),
            version=self.view_settings(c)["version"],
            **kw,
        )
        r = c.post("/api/settings/owner", json=b)
        self.assertEqual(r.status_code, 200, r.text)
        return b

    def test_owner_metadata(self):
        with self.client() as c:
            old = self.save_setting(
                c,
                "account",
                account="Assets:Cash",
                label="Pocket",
                aliases="coins, Coins",
            )
            self.assertEqual(c.post("/api/settings/owner", json=old).status_code, 200)
            old["request_id"] = secrets.token_hex(16)
            self.assertEqual(c.post("/api/settings/owner", json=old).status_code, 409)
            self.save_setting(c, "category", account="Expenses:Food", category="Lunch")
            self.save_setting(c, "locale", locale="en-GB")
            self.save_setting(c, "extension", name="fuel", ask=False)
            self.save_setting(c, "exclude", excluded=["Expenses:Food"])
            v = self.view_settings(c)
            self.assertEqual(v["accounts"]["Assets:Cash"]["aliases"], ["coins"])
            self.assertEqual(v["accounts"]["Expenses:Food"]["category"], "Lunch")
            self.assertFalse(v["extensions"]["fuel"])
            self.assertEqual(v["excluded"], ["Expenses:Food"])
            self.assertEqual(v["locale"], "en-GB")

    def test_accounts(self):
        with self.client() as c:
            self.save_setting(c, "create", kind="bank", label="Willow", currency="INR")
            self.save_setting(c, "create", kind="", account="Expenses:Meals")
            self.save_setting(
                c,
                "create",
                kind="points",
                account="Assets:Points:Local",
                label="Local",
                currency="CLUBPTS",
            )
            added = self.view_settings(c)["accounts"]
            self.assertIn("Expenses:Meals", added)
            self.assertEqual(added["Assets:Points:Local"]["currency"], "CLUBPTS")
            account = "Assets:Bank:Willow"
            self.save_setting(
                c,
                "reader",
                account=account,
                reader="generic-csv",
                identifier="sample-id",
                columns=dict(date="Day", description="What", amount="Value"),
            )
            v = self.view_settings(c)
            self.assertNotIn("sample-id", str(v))
            self.assertEqual(
                v["accounts"][account]["statement"]["columns"]["amount"], "Value"
            )
            self.save_setting(
                c, "opening", start="2024-01-01", amount="24", account=account
            )
            self.assertEqual(self.view_settings(c)["start"], "2024-01-01")

    def test_account_details_share_one_read_until_opening_or_currency_changes(self):
        cash, bank = "Assets:Cash", "Assets:Bank:Willow"
        with self.client() as c:
            self.save_setting(c, "create", kind="bank", label="Willow", currency="INR")

            def details(account, etag=None):
                return c.get(
                    "/api/accounts/details",
                    params={"account": account},
                    headers={"If-None-Match": etag} if etag else {},
                )

            before = self.head(), self.bytes()
            initial = details(bank)
            self.assertEqual(initial.json()["openingBalance"], "0")
            tag = initial.headers["etag"]
            with patch(
                "agentexpense_core.format3_committed_read",
                side_effect=AssertionError("Switching accounts reloaded the ledger"),
            ):
                self.assertEqual(details(cash, tag).json()["account"], cash)
                for invalid in ("Expenses:Food", "Assets:Missing"):
                    refused = details(invalid)
                    self.assertEqual(refused.status_code, 409)
                    self.assertEqual(
                        refused.json()["detail"],
                        "Choose a declared balance-sheet account",
                    )
                self.assertEqual(details(bank, tag).status_code, 304)
                self.assertEqual(details(bank).content, initial.content)
            self.assertEqual((self.head(), self.bytes()), before)

            self.save_setting(
                c, "opening", start="2024-01-01", amount="24", account=bank
            )
            opened = details(bank, tag)
            self.assertEqual(opened.json()["openingBalance"], "24.00")
            saved = c.post(
                "/api/accounts/currency", json=dict(account=bank, currency="USD")
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(details(cash).json()["currency"], "INR")
            changed = details(bank, opened.headers["etag"]).json()
            self.assertEqual(changed["currency"], "USD")
            self.assertEqual(changed["openingBalance"], "24.00")

    def test_fuel(self):
        with self.client() as c:
            plan = c.post("/api/settings/owner", json={"action": "fuel-setup"}).json()
            self.assertTrue(plan["listed"] and plan["log"])
            self.assertIn("litres", plan["fields"])
            self.assertEqual(plan["affected"], 0)
            self.save_setting(
                c,
                "fuel",
                date="2026-01-01",
                payment="Cash",
                cost=100,
                litres=2,
                tripKm=30,
            )
            self.assertEqual(self.view_settings(c)["readings"][0]["tripKm"], 30)

    def test_prices(self):
        with self.client() as c:
            self.save_setting(c, "investments", source="manual")
            self.save_setting(
                c, "fund", commodity="USD", house="X", scheme="A", isin="FUND"
            )
            self.assertEqual(self.view_settings(c)["funds"]["USD"][2], "FUND")
            from unittest.mock import patch

            with patch(
                "owner_settings.request_refresh", return_value={"requested": True}
            ) as job:
                request = {"action": "refresh", "confirm": True}
                self.assertEqual(
                    c.post("/api/settings/owner", json=request).status_code, 409
                )
                self.save_setting(c, "investments", source="mutual-fund-nav")
                self.assertEqual(
                    c.post(
                        "/api/settings/owner", json={"action": "refresh"}
                    ).status_code,
                    409,
                )
                job.assert_not_called()
                self.assertEqual(
                    c.post("/api/settings/owner", json=request).status_code, 200
                )
                job.assert_called_once()

    def test_the_whole_rules_file(self):
        path = self.ledger / "AGENTS.md"
        with self.client() as c:
            old = self.view_settings(c)["rulesFile"]
            self.assertEqual(old, path.read_text())
            new = "# House rules\n\nBe brief.\n\n## Rules for entries\n\nAsk first."
            for text, reason in (
                ("# House rules", "Keep one"),
                (new + "\n\n## Rules for entries\n", "Keep one"),
                (new + "x" * 12000, "12,000"),
            ):
                refused = c.post(
                    "/api/settings/owner",
                    json=dict(action="rules-file", text=text, previous=old),
                )
                self.assertEqual(refused.status_code, 409)
                self.assertIn(reason, refused.json()["detail"])
            self.assertEqual(path.read_text(), old)
            self.save_setting(c, "rules-file", text=new, previous=old)
            self.assertEqual(path.read_text(), new + "\n")
            self.assertEqual(self.view_settings(c)["instructions"], "Ask first.")
            stale = dict(action="rules-file", text=old, previous=old)
            self.assertEqual(c.post("/api/settings/owner", json=stale).status_code, 409)

    def test_opening_balance_rejects_decimal_commas_on_the_cli_and_api(self):
        from setup_ledger import amount_text

        with self.subTest(entry_point="CLI"):
            for amount in ("12,50", "12,34,567,89", "1.234,56"):
                with self.assertRaisesRegex(ValueError, "decimal point"):
                    amount_text(amount, "INR")
            self.assertEqual(amount_text("123,456.00", "INR")[1], "123456.00")
            self.assertEqual(amount_text("-1,00,000.00", "INR")[1], "-100000.00")
        with self.subTest(entry_point="API"), self.client() as c:
            settings = self.view_settings(c)
            account = "Assets:Cash"
            refused = c.post(
                "/api/settings/owner",
                json=dict(
                    action="opening",
                    account=account,
                    amount="12,50",
                    start="2024-01-01",
                    version=settings["version"],
                    request_id=secrets.token_hex(16),
                ),
            )
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertIn("decimal point", refused.json()["detail"])
            self.assertNotIn(account, self.view_settings(c)["openings"])

    def test_opening_balance_correction_in_a_ledger_named_expenses(self):
        original = self.ledger
        self.ledger = original.parent / "data" / "expenses"
        self.ledger.parent.mkdir()
        original.rename(self.ledger)
        self.settings = replace(self.settings, ledger=self.ledger)
        with self.client() as c:
            account = "Assets:Cash"
            self.save_setting(
                c, "opening", account=account, amount="24", start="2024-01-01"
            )
            self.save_setting(
                c, "opening", account=account, amount="30.50", previous="24.00"
            )
            self.assertEqual(self.view_settings(c)["openings"][account], "30.50")

    def test_an_opening_balance_is_corrected(self):
        def row(account):
            return next(
                p
                for e in self.rows()
                for p in e["postings"]
                if p["account"] == account and e["description"].startswith("Opening")
            )

        with self.client() as c:
            for kind, label in (("bank", "Willow"), ("card", "Maple")):
                self.save_setting(c, "create", kind=kind, label=label, currency="INR")
            bank, card = "Assets:Bank:Willow", "Liabilities:Credit Cards:Maple"
            self.assertNotIn(bank, self.view_settings(c)["openings"])
            start = self.view_settings(c)["start"] or "2024-01-01"
            for account in (bank, card):
                self.save_setting(
                    c, "opening", start=start, amount="24", account=account
                )
            before = self.view_settings(c)["openings"]
            self.assertEqual((before[bank], before[card]), ("24.00", "24.00"))
            for account in (bank, card):
                old = self.save_setting(
                    c, "opening", account=account, amount="30.5", previous="24.00"
                )
            self.assertEqual(row(bank)["amount"], "30.50")
            self.assertEqual(row(bank)["assert"]["amount"], "30.50")
            self.assertEqual(row(card)["amount"], "-30.50")
            after = self.view_settings(c)["openings"]
            self.assertEqual((after[bank], after[card]), ("30.50", "30.50"))
            stale = dict(old, request_id=secrets.token_hex(16))
            stale["version"] = self.view_settings(c)["version"]
            refused = c.post("/api/settings/owner", json=stale)
            self.assertEqual(refused.status_code, 409)
            self.assertIn("changed", refused.json()["detail"])

    def test_an_opening_a_later_confirmed_balance_needs_stays(self):
        with self.client() as c:
            self.save_setting(c, "create", kind="bank", label="Willow", currency="INR")
            account = "Assets:Bank:Willow"
            start = self.view_settings(c)["start"] or "2024-01-01"
            self.save_setting(c, "opening", start=start, amount="24", account=account)
        rows = self.rows()
        check = deepcopy(
            next(e for e in rows if any(p["account"] == account for p in e["postings"]))
        )
        check.update(id="f" * 16, date="2026-10-30", description="Willow checked")
        check["postings"] = [
            dict(p, amount="0.00") for p in check["postings"] if p["account"] == account
        ]
        path = self.ledger / "data/expenses/2026.json"
        dump(path, sorted([*self.stored(path), check], key=lambda e: e["date"]))
        self.checkpoint("Confirm the balance")
        with self.client() as c:
            body = dict(
                action="opening",
                request_id=secrets.token_hex(16),
                version=self.view_settings(c)["version"],
                account=account,
                amount="30",
                previous="24.00",
            )
            head = self.head()
            refused = c.post("/api/settings/owner", json=body)
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertIn("later confirmed balance", refused.json()["detail"])
            self.assertEqual(self.head(), head)

    def test_instructions_history_journal(self):
        from ledger_manifest import old_ledger_path

        with self.client() as c:
            v = self.view_settings(c)
            self.save_setting(
                c,
                "instructions",
                text="Ask about shared lunches.",
                previous=v["instructions"],
            )
            self.assertIn(
                "## Rebuild and verify", (self.ledger / "AGENTS.md").read_text()
            )
            self.assertEqual(
                self.view_settings(c)["instructions"], "Ask about shared lunches."
            )
            withdraw = self.save_setting(
                c, "history", allow=False, previouslyDisabled=False
            )
            self.assertEqual(
                c.post(
                    "/api/settings/owner", json={**withdraw, "allow": True}
                ).status_code,
                409,
            )
            self.assertIsNone(old_ledger_path(self.ledger, fallback=self.old))
            from adapters.base import LookupTools
            from ledger_manifest import activated

            tools = LookupTools.for_settings(self.settings, probe=True)
            self.assertNotIn("--old-ledger", tools.command)
            self.assertNotIn(
                "search_old_ledger", {t["name"] for t in tools.definitions}
            )
            if activated(self.ledger):
                from format3_snapshot import publish_snapshot, verify_snapshot

                snapshot = publish_snapshot(self.ledger, self.base / "snapshots")
                verify_snapshot(snapshot)
                self.assertEqual(
                    [p.name for p in (snapshot / "drafts").iterdir()],
                    ["history-disabled"],
                )
                self.assertIsNone(old_ledger_path(snapshot, fallback=self.old))
            self.save_setting(c, "history", allow=True, previouslyDisabled=True)
            self.assertEqual(old_ledger_path(self.ledger, fallback=self.old), self.old)
            self.assertEqual(
                c.post("/api/settings/owner", json=dict(action="journal")).status_code,
                409,
            )
            result = c.post(
                "/api/settings/owner", json=dict(action="journal", confirm=True)
            )
            self.assertIn("account Assets:Cash", result.json()["journal"])
            for action in ("catch-up", "backfill"):
                self.assertEqual(
                    c.post(
                        "/api/settings/owner",
                        json=dict(action="preview", operation=action),
                    ).json()["rules"],
                    [],
                )

    def test_manual_price(self):
        with self.client() as c:
            self.save_setting(c, "investments", source="manual")
            self.save_setting(
                c,
                "price",
                day="2026-01-01",
                commodity="USD",
                currency="INR",
                amount="81.25",
                previous=None,
            )
            self.assertEqual(self.view_settings(c)["latest"]["USD"]["amount"], "81.25")

    def test_read_sample_and_reset(self):
        import base64

        with self.client() as c:
            self.save_setting(c, "create", kind="bank", label="Willow", currency="INR")
            body = dict(
                account="Assets:Bank:Willow",
                reader="generic-csv",
                columns=dict(date="Day", description="Name", amount="Paid"),
            )
            sample = base64.b64encode(
                b"Day,Name,Paid\n2026-11-01,Lunch,-25.25\n"
            ).decode()
            r = c.post(
                "/api/settings/owner",
                json=dict(action="sample", suffix=".csv", content=sample, **body),
            )
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["rows"][0]["amount"], "25.25")
            self.assertIsNone(
                self.view_settings(c)["accounts"][body["account"]]["statement"]
            )
            self.save_setting(c, "reader", **body)
            body["columns"] = {}
            self.save_setting(c, "reader", **body)
            self.assertEqual(
                self.view_settings(c)["accounts"][body["account"]]["statement"][
                    "columns"
                ],
                {},
            )

    def test_profile_checks_exclude_unisolated_review_and_keep_previous_choice(self):
        from unittest.mock import patch
        from settings import parse_profile, selected_profiles

        choices = tuple(
            tuple(parse_profile(p).items())
            for p in (
                dict(model="first"),
                dict(model="second"),
                dict(adapter="opencode"),
                dict(adapter="opencode", allowUnisolated=True),
            )
        )
        with self.client(available_profiles=choices) as c:
            view = self.view_settings(c)
            self.assertEqual(
                [(p["addAllowed"], p["reviewAllowed"]) for p in view["choices"]][-2:],
                [(False, False), (True, False)],
            )
            with patch("agent_gate.AgentGate.require_ready") as gate:
                self.save_setting(
                    c, "agents", add=0, review=1, profileVersion=view["profileVersion"]
                )
                version = self.view_settings(c)["profileVersion"]
                gate.reset_mock()

                def change(add, review):
                    return c.post(
                        "/api/settings/owner",
                        json=dict(
                            action="agents",
                            add=add,
                            review=review,
                            profileVersion=version,
                        ),
                    )

                self.assertEqual(change(2, 1).status_code, 409)
                self.assertEqual(change(1, 3).status_code, 409)
                gate.assert_not_called()
                gate.side_effect = [None, ValueError("private diagnostic")]
                response = change(1, 0)
                self.assertEqual(response.status_code, 409)
                self.assertNotIn("private diagnostic", response.text)
                self.assertEqual(gate.call_count, 2)
                self.assertEqual(selected_profiles(self.ledger, choices), [0, 1])

    def test_fallback_status_identifies_the_same_connection_as_settings(self):
        from unittest.mock import patch
        from adapters.base import AdapterError
        from settings import parse_profile

        profiles = tuple(
            tuple(
                parse_profile(
                    dict(
                        adapter="openai",
                        model="shared",
                        api=dict(baseUrl=f"https://{name}.invalid"),
                    )
                ).items()
            )
            for name in ("one", "two")
        )
        with (
            self.client(
                worker=False, available_profiles=profiles, **dict(profiles[0])
            ) as c,
            patch("agent_gate.AgentGate.require_ready"),
        ):
            self.save_setting(
                c,
                action="agents",
                add=0,
                review=0,
                addFallbacks=[1],
                profileVersion=self.view_settings(c)["profileVersion"],
            )
            pause = c.app.state.worker.pause
            pause.select()
            pause.reject(AdapterError("fictional quota", kind="usage_limit"))
            choices = self.view_settings(c)["choices"]
            response = c.get("/api/agent-status")
            routes = response.json()["routing"]
            self.assertEqual(
                [r.get("connection") for r in routes],
                [p["connection"] for p in choices],
            )
            self.assertIsNotNone(routes[0]["until"])
            self.assertTrue(routes[1]["active"])
            self.assertNotIn(".invalid", response.text)

    def test_fallback_order_approval_shared_limits_and_restart(self):
        from unittest.mock import patch
        from datetime import datetime, timedelta, timezone
        from settings import parse_profile
        from agent_pause import AgentPause
        from adapters.base import AdapterError
        from adapters.failures import event_failure

        profiles = tuple(
            tuple(parse_profile(p).items())
            for p in [
                dict(model=self.settings.model),
                dict(model="second", quotaGroup="shared"),
                dict(model="third", quotaGroup="shared"),
                dict(model="fourth"),
                dict(adapter="opencode", allowUnisolated=True),
            ]
        )
        with (
            self.client(available_profiles=profiles) as c,
            patch("agent_gate.AgentGate.require_ready") as check,
        ):
            worker = c.app.state.worker
            pause = worker.review_pause
            now = datetime.now(timezone.utc)
            pause.clock = lambda: now
            args = dict(
                action="agents",
                add=0,
                review=0,
                profileVersion=self.view_settings(c)["profileVersion"],
            )
            for wrong in ([0], [2, 2], [-1], [True], [4], [9], "2"):
                self.assertEqual(
                    c.post(
                        "/api/settings/owner", json=dict(args, reviewFallbacks=wrong)
                    ).status_code,
                    409,
                )
            check.assert_not_called()
            self.save_setting(c, **args, reviewFallbacks=[1, 2, 3])
            self.assertEqual(self.view_settings(c)["fallbacks"], dict(review=[1, 2, 3]))
            self.assertEqual(c.post("/api/settings/owner", json=args).status_code, 409)
            self.assertEqual(pause.select().model, self.settings.model)
            pause.reject(event_failure([{"message": "HTTP 429 Too many requests"}]))
            self.assertTrue(pause.blocked())
            pause.success()
            pause.reject(event_failure([{"message": "usage limit reached"}]))
            self.assertEqual(pause.select().model, "second")
            status = c.get("/api/agent-status").json()["reviewer"]
            self.assertEqual(status["model"], "second")
            self.assertEqual(status["login_command"], "make agent-login ADAPTER=codex")
            self.assertTrue(status["routing"][1]["active"])
            self.assertIsNone(status["agent_pause"])
            self.assertTrue(worker.pause.blocked())  # Same primary, no Add fallback.
            pause.reject(AdapterError("quota", kind="usage_limit"))
            self.assertEqual(pause.select().model, "fourth")
            pause.reject(
                AdapterError(
                    "quota",
                    kind="usage_limit",
                    reset_at=(now + timedelta(minutes=2)).isoformat(),
                )
            )
            self.assertTrue(pause.blocked())
            reboot = AgentPause(self.ledger, settings=pause.primary, clock=lambda: now)
            self.assertTrue(reboot.blocked())
            now += timedelta(minutes=3)
            self.assertFalse(reboot.blocked())
            fourth = reboot.select()
            self.assertEqual(fourth.model, "fourth")
            reboot.success()
            # Removing approval also revokes a saved batch preference on the
            # next call, even if the previously selected model still works.
            pin = fourth.pause_key()
            args["profileVersion"] = self.view_settings(c)["profileVersion"]
            self.save_setting(c, **args, reviewFallbacks=[])
            self.assertTrue(reboot.blocked())
            self.assertNotEqual(reboot.select(pin).pause_key(), pin)
            now += timedelta(minutes=13)
            self.assertEqual(reboot.select().model, self.settings.model)

    def test_approved_profiles_and_access(self):
        from settings import parse_profile, selected_profiles

        choices = tuple(
            tuple(parse_profile(dict(model=model)).items())
            for model in ("first", "second")
        )
        with self.client(available_profiles=choices) as c:
            v = self.view_settings(c)
            self.assertNotIn("api_options", str(v))
            b = self.save_setting(
                c, "agents", add=1, review=0, profileVersion=v["profileVersion"]
            )
            self.assertEqual(selected_profiles(self.ledger, choices), [1, 0])
            self.assertIsNone(selected_profiles(self.ledger, choices[:1]))
            self.assertEqual(
                c.post("/api/settings/owner", json={**b, "add": 0}).status_code, 409
            )
            b.update(add=-1, profileVersion=self.view_settings(c)["profileVersion"])
            self.assertEqual(c.post("/api/settings/owner", json=b).status_code, 409)
            self.assertEqual(
                c.post(
                    "/api/settings/owner",
                    json={"action": "view"},
                    headers={"Origin": "https://other.invalid"},
                ).status_code,
                403,
            )

    def test_save_applies_both_roles_without_interrupting_the_active_add(self):
        from unittest.mock import patch
        from settings import parse_profile
        from support import ready

        profiles = tuple(
            tuple(parse_profile(dict(model=m)).items())
            for m in (self.settings.model, "new-reviewer", "new-adder")
        )
        answers = [ready(new=False), ready(new=False)]
        answers[1]["entry"]["description"] = "Second fictional purchase"
        self.set_answers(*answers)
        with (
            self.client(available_profiles=profiles) as c,
            self.held_agent() as (started, release, calls),
        ):
            worker = c.app.state.worker
            first = self.create(c)
            self.save(c, first)
            self.assertTrue(started.wait(30))
            second = self.create(c)
            self.save(c, second)
            worker.review_pause.fail("auth")
            with patch("agent_gate.AgentGate.require_ready") as check:
                self.save_setting(
                    c,
                    "agents",
                    add=2,
                    review=1,
                    profileVersion=self.view_settings(c)["profileVersion"],
                )
                self.assertEqual(check.call_count, 2)
            self.assertEqual(
                [p["model"] for p in self.view_settings(c)["agents"]],
                ["new-adder", "new-reviewer"],
            )
            status = c.get("/api/agent-status").json()
            self.assertEqual(
                (status["model"], status["reviewer"]["model"]),
                ("new-adder", "new-reviewer"),
            )
            self.assertFalse(status["reviewer"]["inherited"])
            self.assertIsNone(status["reviewer"]["agent_pause"])
            self.assertEqual(c.get("/api/health").json()["agent"]["state"], "ready")
            self.assertEqual(worker.pause.current.model, self.settings.model)
            release.set()
            for identity, model in [
                (first, self.settings.model),
                (second, "new-adder"),
            ]:
                self.wait(c, identity, "added")
                self.assertEqual(
                    [r["model"] for r in worker.drafts.get(identity)["runs"]], [model]
                )
            self.assertEqual(calls, [first, second])
            # Switching back must check the old startup profile again. A failed
            # probe leaves the currently running pair and its version untouched.
            view = self.view_settings(c)
            with patch(
                "agent_gate.AgentGate.require_ready", side_effect=ValueError("denied")
            ) as check:
                response = c.post(
                    "/api/settings/owner",
                    json=dict(
                        action="agents",
                        add=0,
                        review=1,
                        profileVersion=view["profileVersion"],
                    ),
                )
                self.assertEqual(response.status_code, 409)
                check.assert_called_once()
            self.assertEqual(
                self.view_settings(c)["profileVersion"], view["profileVersion"]
            )
            self.assertEqual(worker.pause.select().model, "new-adder")

    def test_next_start_uses_only_installed_choices(self):
        import json, os
        from unittest.mock import patch
        from settings import Settings

        config = self.base / "local.json"
        config.write_text(
            json.dumps(
                dict(agent={"model": "basic"}, availableAgents=[{"model": "extended"}])
            )
        )
        with (
            patch("settings.APPLICATION", self.base),
            patch.dict(
                os.environ,
                {
                    "LEDGER_DIR": str(self.ledger),
                    **{
                        k: ""
                        for k in (
                            "EXPENSES_AGENT",
                            "ADAPTER",
                            "EXPENSES_AGENT_BINARY",
                            "EXPENSES_AGENT_EFFORT",
                            "EXPENSES_AGENT_MODEL",
                        )
                    },
                    "EXPENSES_STATE_DIR": str(self.base / "scratch-state"),
                },
                clear=False,
            ),
        ):
            initial = Settings.from_env()
            with self.client(available_profiles=initial.available_profiles) as c:
                version = self.view_settings(c)["profileVersion"]
                self.save_setting(c, "agents", add=2, review=0, profileVersion=version)
            self.assertEqual(initial.model, "basic")
            restarted = Settings.from_env()
            self.assertEqual(restarted.model, "extended")
            self.assertEqual(restarted.for_role("review").model, "basic")
            with patch.dict(os.environ, {"EXPENSES_AGENT_MODEL": "operator"}):
                self.assertEqual(Settings.from_env().model, "operator")
            config.write_text(
                json.dumps(
                    dict(agent={"model": "basic"}, availableAgents=[{"model": "other"}])
                )
            )
            self.assertEqual(Settings.from_env().model, "basic")

    def test_backfill_only_selected(self):
        from test_rules import payment_rule, as_entry
        from store import dump, read_json
        from unittest.mock import patch

        path = self.ledger / "data/accounts.json"
        accounts = read_json(path)
        accounts["accounts"]["Expenses:Music"] = {"category": None}
        dump(path, accounts)
        actual = []
        for index, (expense, name) in enumerate(
            [("Food", "Willow club"), ("Music", "River lessons")]
        ):
            rule = payment_rule()
            rule["description"] = name
            rule["postings"][0]["account"] = "Expenses:" + expense
            actual.extend(
                as_entry(
                    rule, id=f"{index * 10 + month:016x}", date=f"2026-{month:02d}-15"
                )
                for month in range(7, 11)
            )
        dump(
            self.ledger / "data/expenses/2026.json",
            sorted(actual, key=lambda entry: entry["date"]),
        )
        self.checkpoint("Two fictional monthly series")
        with (
            self.client() as c,
            patch("rules_service.today", return_value="2026-11-02"),
        ):
            view = dict(action="preview", operation="backfill")
            result = c.post("/api/settings/owner", json=view)
            self.assertEqual(result.status_code, 200, result.text)
            rows = result.json()["rules"]
            self.assertEqual(len(rows), 2)
            b = self.save_setting(
                c, "bulk", operation="backfill", selected=[rows[1]["key"]]
            )
            self.assertEqual(c.post("/api/settings/owner", json=b).status_code, 200)
            remaining = c.post("/api/settings/owner", json=view).json()["rules"]
            self.assertEqual(remaining, [rows[0]])

    def test_checked_bulk(self):
        from test_rules import payment_rule, as_entry
        from store import dump

        rule = payment_rule(day="2026-10-15")
        other = payment_rule(day="2026-10-15", amount="25.00")
        other.update(id="e" * 16, description="River lessons")
        dump(self.ledger / "data/forecast.json", [rule, other])
        dump(
            self.ledger / "data/expenses/2026.json",
            [
                as_entry(rule, id="1" * 16, date="2026-10-15"),
                as_entry(other, id="2" * 16, date="2026-10-15"),
            ],
        )
        self.checkpoint("Fictional paid rule")
        with self.client() as c:
            view = dict(action="preview", operation="catch-up")
            result = c.post("/api/settings/owner", json=view)
            self.assertEqual(result.status_code, 200, result.text)
            rows = result.json()["rules"]
            self.assertEqual(len(rows), 2)
            body = self.save_setting(
                c, "bulk", operation="catch-up", selected=[rows[0]["key"]]
            )
            self.assertEqual(c.post("/api/settings/owner", json=body).status_code, 200)
            body["request_id"] = secrets.token_hex(16)
            self.assertEqual(c.post("/api/settings/owner", json=body).status_code, 409)
            self.assertEqual(
                c.post("/api/settings/owner", json=view).json()["rules"], [rows[1]]
            )
