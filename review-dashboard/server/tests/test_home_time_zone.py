"""The ledger's home time zone decides "today" for rule status and the daily refresh."""

from datetime import datetime, timezone
import os
from unittest.mock import patch

from starlette.testclient import TestClient

from support import Fixture
from app import create_app
from currency_settings import update_time_zone
from dashboard_data import home_time, ledger_today
from store import read_json

# The evening of 1 November in UTC: already the 2nd in Kolkata, still the 1st in New York.
EVENING = datetime(2026, 11, 1, 20, 0, tzinfo=timezone.utc)
# Early on 2 November in UTC: the 2nd in Kolkata, still the 1st in New York.
NIGHT = datetime(2026, 11, 2, 3, 0, tzinfo=timezone.utc)


class HomeTimeZoneTests(Fixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, {"DASHBOARD_TODAY": ""}))

    def manifest(self):
        return read_json(self.view / "ledger.json")

    def zone(self, name):
        self.activate_format3()
        update_time_zone(self.settings, name)

    def rules_day(self, at):
        app = create_app(self.settings, start_worker=False, agent_clock=lambda: at)
        with TestClient(app, base_url="http://localhost") as client:
            with patch("rules_service._snapshot", return_value={}) as built:
                response = client.get("/api/rules")
                self.assertEqual(response.status_code, 200, response.text)
            return built.call_args.args[1]

    def test_midnight_in_two_zones_decides_the_rules_day(self):
        for name, at, day in (
            ("Asia/Kolkata", EVENING, "2026-11-02"),
            ("America/New_York", EVENING, "2026-11-01"),
            ("Asia/Kolkata", NIGHT, "2026-11-02"),
            ("America/New_York", NIGHT, "2026-11-01"),
        ):
            with self.subTest(zone=name, at=at):
                self.zone(name)
                self.assertEqual(self.rules_day(at), day)

    def test_a_ledger_without_the_field_keeps_the_servers_day(self):
        self.assertNotIn("timeZone", self.manifest())
        self.assertEqual(self.rules_day(NIGHT), "2026-11-02")
        self.assertIs(home_time({}, NIGHT), NIGHT)
        with patch("dashboard_data.datetime") as clock:
            clock.now.return_value.astimezone.return_value = NIGHT
            self.assertEqual(ledger_today(self.ledger), "2026-11-02")

    def test_the_daily_refresh_and_every_build_follow_the_home_day(self):
        self.zone("America/New_York")
        with self.client() as client:
            worker = client.app.state.worker
            refresh = client.app.state.data_refresh
            with patch("dashboard_data.datetime") as clock:
                clock.now.return_value.astimezone.return_value = NIGHT
                self.assertEqual(worker.daily_refresh.today(), "2026-11-01")
                self.assertEqual(refresh.today(), "2026-11-01")
            # A test's pinned day still wins.
            with patch.dict(os.environ, {"DASHBOARD_TODAY": "2026-10-05"}):
                self.assertEqual(refresh.today(), "2026-10-05")

    def test_a_zone_this_server_does_not_know_falls_back_to_its_own(self):
        with self.assertLogs("dashboard_data", "WARNING"):
            self.assertIs(home_time({"timeZone": "Mars/Olympus"}, NIGHT), NIGHT)

    def test_settings_save_change_and_clear_it_with_an_audit_line(self):
        path = "/api/settings/time-zone"
        with self.client(worker=False) as client:
            before = self.manifest()
            for given, stored in (
                ("Asia/Calcutta", "Asia/Kolkata"),  # Browsers send the older name.
                ("Europe/Lisbon", "Europe/Lisbon"),
            ):
                saved = client.post(path, json={"timeZone": given})
                self.assertEqual(saved.status_code, 200, saved.text)
                self.assertEqual(saved.json()["timeZone"], stored)
                self.assertEqual(self.manifest(), before | {"timeZone": stored})
                self.assertIn(f"Change home time zone to {stored}", self.last_change())
                self.assertEqual(client.get("/api/settings").json()["timeZone"], stored)
            head = self.head()
            for wrong in ("Mars/Olympus", "", "../etc/localtime"):
                refused = client.post(path, json={"timeZone": wrong})
                self.assertIn(refused.status_code, (409, 422), wrong)
            # The current value saves nothing.
            client.post(path, json={"timeZone": "Europe/Lisbon"})
            self.assertEqual(self.head(), head)
            cleared = client.post(path, json={"timeZone": None})
            self.assertEqual(cleared.status_code, 200, cleared.text)
            self.assertEqual(self.manifest(), before)
            self.assertIn("the server’s", self.last_change())
