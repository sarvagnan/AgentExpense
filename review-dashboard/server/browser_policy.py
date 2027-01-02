"""Response headers that limit what a browser does with the page and the ledger's files."""

import base64
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
import re

from starlette.datastructures import MutableHeaders

INLINE_SCRIPT = re.compile(rb"<script>(.*?)</script>", re.DOTALL)
# Browsers show these without running scripts from the app's address. Chromium shows no
# PDF under `sandbox`, so they go without it.
SHOWN = ("application/pdf", "image/jpeg", "image/png", "image/webp", "image/heic")
COMMON = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}
# Evidence and API answers are data: nothing in them may run or load anything.
DATA = "default-src 'none'; frame-ancestors 'none'; sandbox"
VIEWED = "frame-ancestors 'none'"


@lru_cache(maxsize=4)
def _inline_scripts(path, _modified, _size):
    """The page's own inline scripts as CSP hashes, so no other inline script runs."""
    return tuple(
        "'sha256-" + base64.b64encode(sha256(script).digest()).decode() + "'"
        for script in INLINE_SCRIPT.findall(Path(path).read_bytes())
    )


def page_policy(index):
    try:
        stat = index.stat()
        scripts = _inline_scripts(str(index), stat.st_mtime_ns, stat.st_size)
    except OSError:
        scripts = ()
    return "; ".join(
        (
            "default-src 'self'",
            " ".join(("script-src 'self'", *scripts)),
            # Styles can't run code, and everything they could load is limited below.
            "style-src 'self' 'unsafe-inline'",
            "img-src 'self' data: blob:",
            "object-src 'none'",
            "base-uri 'none'",
            "form-action 'self'",
            "frame-ancestors 'none'",
        )
    )


def is_page(path):
    """Everything except the API, the page's data and the ledger's files."""
    first = path.lstrip("/").split("/", 1)[0]
    if first == "statements":
        return path.rstrip("/").endswith("/statements") or path.endswith("/index.html")
    return first not in ("api", "data", "bills")


class BrowserPolicyMiddleware:
    """Outermost, so refusals and errors carry the headers too."""

    def __init__(self, app, *, index, base_path):
        self.app = app
        self.index = index
        self.base = base_path.rstrip("/")

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # Read before the access check strips the base path from the scope.
        path = scope["path"]
        if self.base and path.startswith(self.base + "/"):
            path = path[len(self.base) :]

        async def protected(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in COMMON.items():
                    headers[name] = value
                kind = headers.get("content-type", "").split(";")[0].strip().lower()
                if is_page(path):
                    policy = page_policy(self.index)
                else:
                    policy = VIEWED if kind in SHOWN else DATA
                headers["Content-Security-Policy"] = policy
            await send(message)

        await self.app(scope, receive, protected)
