"""Model metadata only. Transport, credentials and provider scope come from the host."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import re
import tempfile
import threading
import time

from settings import profile_ids, profile_selection

EFFORTS = ("none", "off", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/+-]{0,159}")
TIMEOUT = 12


def levels(values):
    if not isinstance(values, (list, dict)):
        return ["default"]
    return [e for e in EFFORTS if e in values] or ["default"]


def cli_models(settings, work):
    from agent_check import invoke, require_codex, home_problems as codex_problems
    from adapters.cli import (
        CLI,
        CLAUDE_SETTINGS,
        home_problems,
        require_unmanaged_claude,
    )

    kind = settings.adapter
    if kind == "codex":
        from agent import codex_environment

        require_codex(settings)
        env = codex_environment(settings)
        problems = codex_problems(settings.codex_home)
        if problems == {"missing-home"} and not settings.codex_home.exists():
            # A newly configured alternative may not have a login home yet.
            env["CODEX_HOME"] = str(work / "catalog-home")
            Path(env["CODEX_HOME"]).mkdir(mode=0o700)
        elif problems or settings.codex_home.is_symlink():
            raise ValueError("Check the agent home.")
        raw = invoke(
            [settings.codex, "debug", "models"], work, TIMEOUT, environment=env
        )
        for row in json.loads(raw)["models"]:
            if row.get("visibility") == "list":
                yield (
                    row["slug"],
                    levels([v["effort"] for v in row["supported_reasoning_levels"]]),
                )
        return

    cli = CLI(settings)
    cli.require_binary()
    if kind == "claude":
        require_unmanaged_claude()
    if home_problems(settings.agent_home, claude=kind == "claude"):
        raise ValueError("Check the agent home.")
    env = cli.environment()
    if kind == "opencode":
        raw = invoke(
            [cli.binary, "models", "--standalone"], work, TIMEOUT, environment=env
        )
        for line in raw.splitlines():
            yield line.strip(), ["default"]
        return
    if kind == "claude":
        args = [
            "-p",
            "--restricted",
            "--setting-sources",
            "",
            "--settings",
            json.dumps(CLAUDE_SETTINGS),
            "--strict-mcp-config",
            "--mcp-config",
            '{"mcpServers":{}}',
            "--tools",
            "",
            "--disable-slash-commands",
            "--no-session-persistence",
            "--no-chrome",
            "--permission-mode",
            "dontAsk",
            "--permission-prompts",
            "none",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
        ]
        request = dict(
            type="control_request",
            request_id="catalog",
            request=dict(subtype="initialize"),
        )
    else:
        args = [
            "--mode",
            "rpc",
            "--no-session",
            "--no-builtin-tools",
            "--no-extensions",
            "--no-mcp",
            "--no-skills",
            "--no-prompt-templates",
            "--no-themes",
            "--no-context-files",
            "--no-approve",
            "--offline",
        ]
        request = dict(type="get_available_models", id="catalog")
    raw = invoke(
        [cli.binary, *args],
        work,
        TIMEOUT,
        environment=env,
        data=json.dumps(request) + "\n",
    )
    for line in raw.splitlines():
        event = json.loads(line)
        if kind == "claude" and event.get("type") == "control_response":
            reply = event["response"]
            if reply.get("request_id") == "catalog" and reply["subtype"] == "success":
                for row in reply["response"]["models"]:
                    yield (
                        row.get("resolvedModel") or row["value"],
                        levels(row.get("supportedEffortLevels")),
                    )
        elif kind == "pi" and event.get("id") == "catalog" and event.get("success"):
            for row in event["data"]["models"]:
                yield (
                    row["provider"] + "/" + row["id"],
                    levels(row.get("thinkingLevels")),
                )


def api_models(settings):
    import httpx
    from adapters.direct import DirectAPI

    api = DirectAPI(settings)
    headers = api.headers()
    params = {}
    deadline = time.monotonic() + TIMEOUT
    with httpx.Client(
        timeout=TIMEOUT, follow_redirects=False, trust_env=False
    ) as client:
        for _ in range(5):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            url = api.url.rstrip("/") + "/models"
            with client.stream(
                "GET", url, headers=headers, params=params, timeout=remaining
            ) as response:
                response.raise_for_status()
                buf = bytearray()
                for chunk in response.iter_bytes():
                    if time.monotonic() >= deadline:
                        raise TimeoutError
                    buf.extend(chunk)
                    if len(buf) > 2_000_000:
                        raise ValueError("Model list too large")
            result = json.loads(buf)
            for row in result["data"]:
                effort = (row.get("capabilities") or {}).get("effort") or {}
                values = row.get("supported_reasoning_efforts", [])
                if isinstance(effort, dict) and effort.get("supported"):
                    values = [
                        e for e in EFFORTS if (effort.get(e) or {}).get("supported")
                    ]
                yield (
                    row["id"],
                    levels(values if api.options.get("sendEffort", True) else []),
                )
            if not result.get("has_more"):
                break
            params = {"after_id": result["last_id"]}


def provider(p):
    # Multiplexing CLIs can list other accounts. Never expand to another provider.
    if p["adapter"] in ("pi", "opencode"):
        return p["adapter"], p["model"].partition("/")[0]
    return p["adapter"], p["api_options"]


def valid(model, effort, template):
    if (
        not isinstance(model, str)
        or not MODEL.fullmatch(model)
        or effort not in (*EFFORTS, "default")
    ):
        return False
    if template["adapter"] in ("pi", "opencode"):
        return "/" in model and provider(template) == provider(
            dict(template, model=model)
        )
    return True


def discover(settings):
    try:
        template = dict(adapter=settings.adapter, model=settings.model)
        with tempfile.TemporaryDirectory(dir="/tmp") as folder:
            rows = (
                api_models(settings)
                if settings.adapter in ("openai", "anthropic")
                else cli_models(settings, Path(folder))
            )
            return list(
                dict.fromkeys(
                    (m, e)
                    for m, efforts in rows
                    for e in efforts
                    if valid(m, e, template)
                )
            )[:2048]
    except Exception:
        # Errors may contain response bodies, command arguments or operator paths.
        return []


class ModelCatalog:
    """Publish immutable snapshots. Never look up models on the worker or under a ledger lock."""

    def __init__(self, profiles, state):
        self.base = profiles
        self.sources = {}
        for i, profile in enumerate(profiles):
            p = dict(profile)
            if p["adapter"] in (
                "codex",
                "claude",
                "pi",
                "opencode",
                "openai",
                "anthropic",
            ) and (p["adapter"] != "opencode" or p["allow_unisolated"]):
                self.sources.setdefault(provider(p), i)
        scope = hashlib.sha256(json.dumps(profile_ids(profiles)).encode()).hexdigest()
        self.path = state / ("model-catalog-" + scope + ".json")
        self.lock = threading.Lock()
        self.publish = threading.Lock()
        self.until = 0.0
        self.failed = []
        self.entries = {}
        try:
            if self.path.is_file() and not self.path.is_symlink():
                cached = json.loads(self.path.read_text())
                self.entries = {
                    i: [
                        (m, e)
                        for m, e in cached.get(str(i), [])
                        if valid(m, e, dict(profiles[i]))
                    ]
                    for i in self.sources.values()
                }
        except (ValueError, TypeError, AttributeError, OSError):
            self.entries = {}
        self.profiles = self.expand(self.entries)

    def expand(self, entries):
        result = list(self.base)
        templates = [dict(p) for p in self.base]
        seen = {(provider(p), p["model"], p["effort"]) for p in templates}
        for key, i in self.sources.items():
            for model, effort in entries.get(i, []):
                if (key, model, effort) in seen:
                    continue
                seen.add((key, model, effort))
                template = next(
                    (
                        p
                        for p in templates
                        if provider(p) == key and p["model"] == model
                    ),
                    templates[i],
                )
                profile = dict(template, model=model, effort=effort)
                if profile["adapter"] == "codex":
                    profile["restrict_catalog"] = True
                result.append(tuple(profile.items()))
        return tuple(result)

    def refresh(self, settings, force=False):
        with self.lock:
            if not force and time.monotonic() < self.until:
                return
            indices = list(self.sources.values())
            with ThreadPoolExecutor(max_workers=4) as pool:
                updates = dict(
                    zip(
                        indices,
                        pool.map(
                            discover, (settings.approved_profile(i) for i in indices)
                        ),
                        strict=True,
                    )
                )
            with self.publish:
                pair, chains = profile_selection(settings.ledger, self.profiles)
                active = [
                    dict(self.profiles[n])
                    for n in [
                        *(pair or []),
                        *chains.get("add", []),
                        *chains.get("review", []),
                    ]
                ]
                entries = dict(self.entries)
                failed = []
                for key, i in self.sources.items():
                    if not updates[i]:
                        failed.append(key[0])
                        continue
                    # A transient omission must never switch an already selected model.
                    keep = [
                        (p["model"], p["effort"]) for p in active if provider(p) == key
                    ]
                    entries[i] = list(dict.fromkeys(updates[i] + keep))
                if entries != self.entries:
                    self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    with tempfile.NamedTemporaryFile(
                        dir=self.path.parent, mode="w", delete=False
                    ) as f:
                        json.dump(entries, f)
                    Path(f.name).replace(self.path)
                    self.profiles = self.expand(entries)
                    self.entries = entries
                self.failed = sorted(set(failed))
                self.until = time.monotonic() + (60 if failed else 900)
