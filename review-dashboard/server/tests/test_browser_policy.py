"""The headers that limit what a browser runs, loads and embeds."""

import base64
from hashlib import sha256

from support import Fixture, png

SCRIPT = "document.documentElement.dataset.theme = 'dark';"


class BrowserPolicy(Fixture):
    def setUp(self):
        super().setUp()
        self.dist = self.settings.application / "review-dashboard/dist"
        for folder in (self.dist, self.dist / "statements"):
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "index.html").write_text(
                f"<html><script>{SCRIPT}</script></html>"
            )
        bills = self.ledger / "Bills/2026-01-01"
        bills.mkdir(parents=True, exist_ok=True)
        (bills / "receipt.png").write_bytes(png())
        (bills / "receipt.pdf").write_bytes(b"%PDF-1.4 fictional")
        (bills / "receipt.html").write_text("<script>alert(1)</script>")
        (bills / "receipt.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>")
        (bills / "note.md").write_text("A fictional note")

    def policy(self, client, path, status=200):
        response = client.get(path)
        self.assertEqual(response.status_code, status, path)
        headers = response.headers
        self.assertEqual(headers["x-content-type-options"], "nosniff", path)
        self.assertEqual(headers["x-frame-options"], "DENY", path)
        self.assertEqual(headers["cross-origin-resource-policy"], "same-origin", path)
        self.assertEqual(headers["referrer-policy"], "same-origin", path)
        policy = headers["content-security-policy"]
        self.assertIn("frame-ancestors 'none'", policy, path)
        return policy

    def test_the_page_runs_only_its_own_scripts(self):
        known = base64.b64encode(sha256(SCRIPT.encode()).digest()).decode()
        with self.client(worker=False) as client:
            for path in ("/", "/expenses/", "/expenses/statements/"):
                policy = self.policy(client, path)
                self.assertIn(f"script-src 'self' 'sha256-{known}';", policy, path)
                self.assertIn("default-src 'self'", policy, path)
                self.assertIn("object-src 'none'", policy, path)
                self.assertNotIn("sandbox", policy, path)
            (self.dist / "index.html").write_text("<html><script>1</script></html>")
            self.assertNotIn(known, self.policy(client, "/"))

    def test_ledger_files_and_answers_run_nothing(self):
        with self.client(worker=False) as client:
            for name in ("receipt.html", "receipt.svg", "note.md"):
                for base in ("", "/expenses"):
                    policy = self.policy(client, f"{base}/bills/2026-01-01/{name}")
                    self.assertIn("sandbox", policy, name)
                    self.assertIn("default-src 'none'", policy, name)
            for name in ("receipt.png", "receipt.pdf"):
                policy = self.policy(client, f"/bills/2026-01-01/{name}")
                self.assertEqual(policy, "frame-ancestors 'none'", name)
            self.assertIn("sandbox", self.policy(client, "/api/health"))

    def test_refusals_carry_the_headers(self):
        with self.client(worker=False) as client:
            self.policy(client, "/bills/2026-01-01/missing.html", 404)
            self.policy(client, "/a/%252e%252e/b", 400)
            client.headers["host"] = "elsewhere.example"
            self.policy(client, "/", 400)
