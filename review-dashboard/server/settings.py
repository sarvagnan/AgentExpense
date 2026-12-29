"""Environment settings. Ledger selection is shared with the application CLIs."""

from dataclasses import dataclass, field, replace
import os
import hashlib
import re
import json
import math
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from model_catalog import ModelCatalog
import sys

APPLICATION = Path(__file__).resolve().parents[2]
# Every server module that imports the ledger code relies on this path.
sys.path[:0] = [str(APPLICATION / "scripts"), str(APPLICATION / "scripts/ledger")]
import agent_programs
from project_paths import ledger_root
from dashboard_data import dashboard_data_root

# The reviewer reads up to the same cap as receipt and statement uploads.
UPLOAD_FILE_BYTES = 25 * 1024 * 1024
# Each task attempt has a fixed end, even if the agent never responds.
AGENT_TIMEOUT_SECONDS = 600


def state_directory():
    if value := os.getenv("EXPENSES_STATE_DIR"):
        return Path(value)
    return (
        Path(os.getenv("XDG_STATE_HOME") or Path.home() / ".local/state")
        / "agentexpense"
    )


@dataclass(frozen=True)
class Settings:
    application: Path = APPLICATION
    ledger: Path = field(default_factory=ledger_root)
    dashboard_data: Path | None = None
    port: int = 8701
    # The dashboard build loads its files from /expenses/ (`base` in vite.config.ts).
    # Requests whose prefix a proxy removed are accepted too.
    base_path: str = "/expenses/"
    allowed_hosts: tuple[str, ...] = ()
    allowed_logins: tuple[str, ...] = ()
    dev: bool = False
    # Offline doubles for tests and the demo only; deployments use agent_programs.
    codex: str | None = None
    state_dir: Path = field(default_factory=state_directory)
    codex_home: Path | None = None
    model: str = "gpt-6.1-terra"
    effort: str = "xhigh"
    timeout: float = AGENT_TIMEOUT_SECONDS
    old_ledger: Path | None = None
    adapter: str = "codex"
    agent_binary: str | None = None  # The same double for the other adapters.
    programs: tuple[tuple[str, str], ...] = ()  # local.json agentPrograms
    allow_unisolated: bool = False
    custom_adapter: str | None = None
    api_options: str = (
        "{}"  # Canonical JSON keeps Settings hashable; never contains a key.
    )
    quota_group: str = ""
    role: str = "add"
    probe_format: str | None = field(default=None, repr=False)
    review_profile: tuple | None = field(default=None, compare=False, repr=False)
    catalog: "ModelCatalog | None" = field(default=None, compare=False, repr=False)
    restrict_catalog: bool = False
    available_profiles: tuple = field(default=(), compare=False, repr=False)
    update_notice: bool = False  # local.json updates.notice; off unless turned on.
    update_remote: str = "origin"
    update_pre: bool = False  # local.json updates.pre
    # local.json snapshots: a format 3 sync folder and the quiet time before each snapshot.
    snapshot_folder: str | None = None
    snapshot_delay: float = 60.0
    # hledger's background second check of each commit (ledger_check.py); it runs only when
    # hledger is installed. The offline tests turn it on where they test it.
    ledger_check: bool = True

    def for_role(self, role):
        if role == self.role:
            return self
        if role != "review":
            raise ValueError("ROLE must be add or review")
        return replace(
            self,
            role=role,
            **(
                {
                    "quota_group": "",
                    "restrict_catalog": False,
                    **dict(self.review_profile),
                }
                if self.review_profile
                else {}
            ),
        )

    def profile_snapshot(self):
        if self.catalog is None:
            return self
        return replace(self, catalog=None, available_profiles=self.catalog.profiles)

    def approved_profile(self, index):
        return replace(
            self,
            **{
                "quota_group": "",
                "restrict_catalog": False,
                **dict(self.available_profiles[index]),
            },
        )

    def chosen_primary(self, pair):
        """Resolve one role from the same atomic selection as its fallback list."""
        if not pair:
            return self
        return self.approved_profile(pair[1 if self.role == "review" else 0])

    def active_primary(self):
        snapshot = self.profile_snapshot()
        return snapshot.chosen_primary(
            selected_profiles(self.ledger, snapshot.available_profiles)
        )

    def pause_key(self):
        values = (
            self.role,
            self.adapter,
            self.model,
            self.effort,
            self.allow_unisolated,
            self.custom_adapter,
            self.api_options,
            str(self.agent_home),
        )
        return hashlib.sha256(json.dumps(values).encode()).hexdigest()

    @property
    def agent_home(self):
        return (
            self.codex_home
            if self.adapter == "codex"
            else self.state_dir / (self.adapter + "-home")
        )

    def program(self, adapter=None):
        """The agent program to run, found on each use: updates and installs need no restart."""
        adapter = adapter or self.adapter
        double = self.codex if adapter == "codex" else self.agent_binary
        if double:
            if not agent_programs.runnable(double):
                raise agent_programs.missing(adapter)
            return double
        return agent_programs.find(adapter, dict(self.programs).get(adapter))

    @property
    def api(self):
        return json.loads(self.api_options)

    def __post_init__(self):
        object.__setattr__(
            self,
            "dashboard_data",
            (self.dashboard_data or dashboard_data_root(self.application))
            .expanduser()
            .resolve(),
        )
        object.__setattr__(self, "state_dir", self.state_dir.expanduser().resolve())
        object.__setattr__(
            self,
            "codex_home",
            (self.codex_home or self.state_dir / "codex-home").expanduser().resolve(),
        )
        # Anchor operator modules before the gate replaces the data ledger with
        # its fictional probe ledger. Never discover code inside the probe.
        if self.custom_adapter:
            raw = self.custom_adapter
            path = (
                self.ledger / raw.removeprefix("ledger:")
                if raw.startswith("ledger:")
                else Path(raw).expanduser()
            )
            if not path.is_absolute():
                path = self.application / path
            object.__setattr__(self, "custom_adapter", str(path.resolve()))

    @property
    def hosts(self):
        return ("127.0.0.1", "localhost", "testserver", *self.allowed_hosts)

    @classmethod
    def from_env(cls):
        def items(name):
            return tuple(x.strip() for x in os.getenv(name, "").split(",") if x.strip())

        base = "/" + os.getenv("EXPENSES_BASE_PATH", cls.base_path).strip("/")
        if base != "/":
            base += "/"
        local_path = APPLICATION / "local.json"
        local = json.loads(local_path.read_text()) if local_path.exists() else {}
        if not isinstance(local, dict) or not isinstance(local.get("agent", {}), dict):
            raise ValueError("local.json must contain an agent object")
        agent = local.get("agent", {})
        from local_settings import snapshot_settings, update_settings

        updates = update_settings(local)
        snapshots = snapshot_settings(local) or (None, cls.snapshot_delay)
        review = parse_profile(local["reviewAgent"]) if "reviewAgent" in local else None
        add = parse_profile(agent, environ=os.environ)
        catalog = None
        choices = local.get("availableAgents", [])
        if not isinstance(choices, list):
            raise ValueError("availableAgents must be a list of agent profiles")
        profiles = tuple(
            tuple(p.items())
            for p in [add, review or add, *(parse_profile(item) for item in choices)]
        )
        if choices and not any(
            os.getenv(k)
            for k in (
                "ADAPTER",
                "EXPENSES_AGENT",
                "EXPENSES_AGENT_BINARY",
                "EXPENSES_AGENT_MODEL",
                "EXPENSES_AGENT_EFFORT",
            )
        ):
            # Only the machine can supply a transport, credential or endpoint.
            installed = profiles
            if local.get("discoverModels", True) is True:
                from model_catalog import ModelCatalog

                catalog = ModelCatalog(profiles, state_directory())
                installed = catalog.profiles
            selected = selected_profiles(ledger_root(), installed)
            if selected:
                add, review = (dict(installed[i]) for i in selected)
        else:
            profiles = ()
        port = int(os.getenv("EXPENSES_PORT", "8701"))
        timeout = float(os.getenv("EXPENSES_AGENT_TIMEOUT", AGENT_TIMEOUT_SECONDS))
        if not 1 <= port <= 65535 or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Invalid server port or agent timeout")
        return cls(
            port=port,
            base_path=base,
            allowed_hosts=items("EXPENSES_ALLOWED_HOSTS"),
            allowed_logins=items("EXPENSES_ALLOWED_LOGINS"),
            dev=os.getenv("EXPENSES_DEV", "").lower() in ("1", "true", "yes", "on"),
            codex=os.getenv("EXPENSES_CODEX"),
            state_dir=state_directory(),
            codex_home=(
                Path(os.environ["EXPENSES_CODEX_HOME"]).expanduser().resolve()
                if os.getenv("EXPENSES_CODEX_HOME")
                else None
            ),
            timeout=timeout,
            agent_binary=os.getenv("EXPENSES_AGENT_BINARY"),
            programs=agent_programs.configured_programs(local),
            review_profile=tuple(review.items()) if review else None,
            available_profiles=profiles,
            catalog=catalog,
            **add,
            update_notice=updates["notice"],
            update_remote=updates["remote"],
            update_pre=updates["pre"],
            snapshot_folder=snapshots[0],
            snapshot_delay=snapshots[1],
        )


def parse_profile(agent, *, environ=None):
    environ = environ or {}
    if not isinstance(agent, dict):
        raise ValueError("Agent profile must be an object")
    adapter = (
        environ.get("EXPENSES_AGENT")
        or environ.get("ADAPTER")
        or agent.get("adapter", "codex")
    )
    if not isinstance(adapter, str) or not re.fullmatch(r"[a-z][a-z0-9-]*", adapter):
        raise ValueError("Invalid agent adapter id")
    defaults = {
        "codex": "gpt-6.1-terra",
        "claude": "claude-opus-5-5",
        "pi": "anthropic/claude-opus-5-5",
        "opencode": "anthropic/claude-opus-5-5",
        "anthropic": "claude-opus-5-5",
    }
    if set(agent) - {
        "adapter",
        "model",
        "effort",
        "allowUnisolated",
        "module",
        "api",
        "quotaGroup",
    }:
        raise ValueError("Unknown agent machine setting")
    if any(
        key in agent and (not isinstance(agent[key], str) or not agent[key].strip())
        for key in ("model", "effort", "module", "quotaGroup")
    ):
        raise ValueError(
            "Agent model, effort, module and quotaGroup must be nonblank strings"
        )
    api = agent.get("api", {})
    if not isinstance(api, dict) or set(api) - {
        "baseUrl",
        "keyEnv",
        "keyFile",
        "structuredOutput",
        "sendEffort",
        "maxTurns",
        "maxTools",
        "maxTokens",
        "maxOutputTokens",
        "retries",
    }:
        raise ValueError(
            "Invalid agent API settings (keys belong in an environment variable or key file)"
        )
    if "allowUnisolated" in agent and type(agent["allowUnisolated"]) is not bool:
        raise ValueError("agent.allowUnisolated must be boolean")
    return dict(
        adapter=adapter,
        model=environ.get("EXPENSES_AGENT_MODEL")
        or agent.get("model")
        or defaults.get(adapter, ""),
        effort=environ.get("EXPENSES_AGENT_EFFORT")
        or agent.get("effort")
        or ("xhigh" if adapter == "codex" else "high"),
        allow_unisolated=agent.get("allowUnisolated", False),
        custom_adapter=agent.get("module"),
        api_options=json.dumps(api, sort_keys=True),
        **({"quota_group": agent["quotaGroup"]} if "quotaGroup" in agent else {}),
    )


def profile_display(profiles):
    # Two accounts on the same API can offer identical model names. Never send
    # endpoint URLs, credential selectors or any transport configuration to the page.
    connections = {}
    for profile in profiles:
        p = dict(profile)
        if p["adapter"] in ("openai", "anthropic"):
            group = connections.setdefault(p["adapter"], {})
            group.setdefault(p["api_options"], len(group) + 1)

    def display(p):
        result = {k: p[k] for k in ("adapter", "model", "effort")}
        group = connections.get(p["adapter"], {})
        if len(group) > 1 and p["api_options"] in group:
            result["connection"] = group[p["api_options"]]
        return result

    return display


def profile_ids(profiles):
    return [
        hashlib.sha256(json.dumps(p, sort_keys=True).encode()).hexdigest()
        for p in profiles
    ]


def profile_selection(root, profiles):
    path = root / "drafts/agent-selection.json"
    if profiles and path.is_file() and not path.is_symlink():
        ids = profile_ids(profiles)
        try:
            selected = json.loads(path.read_text())
            pair = [ids.index(selected[k]) for k in ("add", "review")]
            chains = {}
            for role, primary in zip(("add", "review"), pair, strict=True):
                if not profile_allowed(dict(profiles[primary]), role):
                    return None, {}
                saved = selected.get(role + "Fallbacks", [])
                if not isinstance(saved, list) or len(saved) > len(ids):
                    continue
                chain = []
                for key in saved:
                    if key not in ids or key == ids[primary]:
                        break
                    index = ids.index(key)
                    if index in chain or not profile_allowed(
                        dict(profiles[index]), role
                    ):
                        break
                    chain.append(index)
                else:
                    if chain:
                        chains[role] = chain
            return pair, chains
        except (ValueError, KeyError, TypeError, OSError):
            pass
    return None, {}


def selected_profiles(root, profiles):
    return profile_selection(root, profiles)[0]


def command_settings():
    role = os.getenv("ROLE") or "add"
    if role == "review" and os.getenv("ADAPTER"):
        raise ValueError("ROLE=review cannot be combined with ADAPTER")
    return Settings.from_env().for_role(role)


def profile_allowed(profile, role):
    adapter = profile["adapter"]
    if adapter == "opencode":
        return role == "add" and profile["allow_unisolated"]
    return adapter in (*agent_programs.PROGRAMS, "openai", "anthropic")
