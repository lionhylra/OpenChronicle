"""TOML config loader with defaults and per-stage LLM resolution."""

from __future__ import annotations

import functools
import getpass
import os
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import paths


@dataclass
class ModelConfig:
    model: str = "gpt-5.4-nano"
    base_url: str = ""
    api_key: str = ""
    api_key_env: str = "OPENAI_API_KEY"
    max_tokens: int | None = None
    extra_headers: dict[str, str] = field(default_factory=dict)
    # Extra keyword arguments for litellm.completion, e.g. {"think": False}
    # to turn off an Ollama model's thinking. Like extra_headers, a stage
    # that sets it replaces the default's dict rather than merging.
    extra_params: dict[str, Any] = field(default_factory=dict)
    # Name of another [models.<name>] section to call when a call to this
    # model raises. One level only: the fallback's own fallback is ignored.
    fallback: str = ""
    # macOS app to open (`open -a <app>`) when a call fails because nothing
    # accepts connections at base_url, e.g. "Ollama" for the menu-bar app.
    # The call is retried once after the server starts accepting them.
    start_app: str = ""


def _as_tuple(value: Any) -> tuple:
    if isinstance(value, str):
        return (value,)
    return tuple(value or ())


@dataclass(frozen=True)
class BrowserScript:
    """A script that prints the address of a browser's front tab.

    It runs through ``osascript -l <language>``. A script may print several
    addresses, one per line, when the browser cannot say which window is in front.
    """

    script: str
    # "AppleScript" or "JavaScript" (JavaScript for Automation).
    language: str = "AppleScript"


def _as_browsers(value: Any) -> tuple[tuple[str, BrowserScript], ...]:
    """Read the [capture.privacy.browsers] table: bundle ID -> script or {script, language}."""
    if not isinstance(value, dict):
        return tuple(value or ())
    out: list[tuple[str, BrowserScript]] = []
    for bundle_id, entry in value.items():
        if isinstance(entry, BrowserScript):
            out.append((bundle_id, entry))
        elif isinstance(entry, str):
            out.append((bundle_id, BrowserScript(entry)))
        elif isinstance(entry, dict):
            out.append((
                bundle_id,
                BrowserScript(
                    script=str(entry.get("script", "")),
                    language=str(entry.get("language", "AppleScript")),
                ),
            ))
        else:
            raise ValueError(
                f"[capture.privacy.browsers].{bundle_id!r} must be a script or a table "
                "with script and language"
            )
    return tuple(sorted(out))


@dataclass(frozen=True)
class PrivacyConfig:
    """Rules that keep sensitive screen content out of the capture buffer.

    Skip rules drop a whole capture before anything is stored. Redaction
    replaces matching text inside the capture that is kept. Patterns in the
    ``skip_*`` lists, apart from ``skip_domains`` and ``skip_paths``, are
    shell-style globs matched case-insensitively against the whole value, so
    write ``*bank*`` rather than ``bank``. Lists are stored as
    tuples so the config stays hashable and the compiled rules can be cached.
    """

    enabled: bool = True
    # Password managers and similar apps are never captured.
    skip_bundle_ids: tuple[str, ...] = (
        "com.1password.*",
        "com.agilebits.onepassword*",
        "com.bitwarden.desktop",
        "com.apple.keychainaccess",
        "com.apple.Passwords",
        "org.keepassxc.keepassxc",
        "com.lastpass.*",
        "com.dashlane.*",
    )
    skip_app_names: tuple[str, ...] = ()
    # Private browsing windows and the AutoFill settings (Safari's AutoFill
    # pane, System Settings' AutoFill & Passwords) are never captured.
    skip_title_patterns: tuple[str, ...] = (
        "*incognito*",
        "*private browsing*",
        "*inprivate*",
        "AutoFill",
        "AutoFill & Passwords",
    )
    skip_url_patterns: tuple[str, ...] = ()
    # Sites whose pages are never captured. A domain also covers its subdomains,
    # so "bank.example" covers "ib.bank.example".
    skip_domains: tuple[str, ...] = ()
    # Folders that are never captured: Finder showing the folder or one inside
    # it, or any app whose front window has a file from it open.
    skip_paths: tuple[str, ...] = ()
    # Browsers to ask for the address of the front tab, by bundle ID, on top of
    # the built-in Safari and Chrome scripts (capture/front_location.py). An
    # entry replaces the built-in script for its bundle ID, and an empty script
    # stops that browser from being asked.
    browsers: tuple[tuple[str, BrowserScript], ...] = ()
    # Built-in redactors to apply (see capture/privacy.py for the names).
    # `email` is available but off by default because names and addresses
    # are often exactly what a work memory needs.
    redact: tuple[str, ...] = (
        "card",
        "aws_access_key",
        "github_token",
        "slack_token",
        "api_key",
        "jwt",
        "bearer_token",
        "private_key",
        "secret_assignment",
    )
    # Extra regular expressions; each match becomes `[REDACTED:custom]`.
    redact_patterns: tuple[str, ...] = ()
    # A screenshot cannot be checked for text, so it is dropped from any
    # capture that needed redaction.
    drop_screenshot_when_redacted: bool = True

    def __post_init__(self) -> None:
        for name in (
            "skip_bundle_ids",
            "skip_app_names",
            "skip_title_patterns",
            "skip_url_patterns",
            "skip_domains",
            "skip_paths",
            "redact",
            "redact_patterns",
        ):
            object.__setattr__(self, name, _as_tuple(getattr(self, name)))
        object.__setattr__(self, "browsers", _as_browsers(self.browsers))


@dataclass
class CaptureConfig:
    # Event-driven capture knobs
    event_driven: bool = True  # consume mac-ax-watcher events
    heartbeat_minutes: int = 10  # periodic capture even without events
    debounce_seconds: float = 3.0  # for AXValueChanged bursts
    min_capture_gap_seconds: float = 2.0  # between consecutive captures
    dedup_interval_seconds: float = 1.0  # per-event-type dedup window
    same_window_dedup_seconds: float = 5.0  # skip repeat non-focus capture in same window within this window
    # Legacy timer knob (kept for back-compat; also treated as a floor on heartbeat)
    interval_minutes: int = 10
    # Tiered buffer retention:
    #   * whole JSON is deleted once older than `buffer_retention_hours`
    #     AND already absorbed by a timeline block
    #   * screenshot (base64) is stripped from JSONs older than
    #     `screenshot_retention_hours` — it's 77% of the bytes and nothing
    #     downstream currently consumes it
    #   * `buffer_max_mb` is a hard ceiling; when exceeded the oldest
    #     already-absorbed files are deleted first (0 disables the cap)
    buffer_retention_hours: int = 168
    screenshot_retention_hours: int = 24
    buffer_max_mb: int = 2000
    include_screenshot: bool = True
    screenshot_max_width: int = 1920
    screenshot_jpeg_quality: int = 80
    ax_depth: int = 100
    ax_timeout_seconds: int = 3
    privacy: PrivacyConfig = field(default_factory=PrivacyConfig)


@dataclass
class TimelineConfig:
    # Wall-clock window length for each aggregator block. 1-min blocks
    # keep timeline entries close to verbatim — the reducer (which runs
    # every flush_minutes ≥5m) is the stage that does real compression.
    window_minutes: int = 1
    cold_lookback_minutes: int = 30
    # Wall-clock horizon of blocks kept warm for tooling / context.
    # 720 × 1-min ≈ 12h.
    recent_context_blocks: int = 720


@dataclass
class WriterConfig:
    soft_limit_tokens: int = 20_000
    hard_limit_tokens: int = 50_000
    dedup_window_hours: int = 24
    cold_start_conservative_hours: int = 0
    max_tool_iterations: int = 12


@dataclass
class SessionConfig:
    # Hard cut: no capture-worthy events for this many minutes
    gap_minutes: int = 5
    # Soft cut: single unrelated app focused for this many minutes
    soft_cut_minutes: int = 3
    # Forced cut once a session crosses this many hours
    max_session_hours: int = 2
    # Wall-clock interval between check_cuts() ticks
    tick_seconds: int = 30
    # Incremental flush inside an active session: every flush_minutes, the
    # reducer runs over any newly-closed timeline blocks since the last flush
    # and appends a partial entry to event-YYYY-MM-DD.md. The terminal
    # reduce at session-end covers only the trailing window since the last
    # flush. Minimum effective interval is 5 minutes — anything smaller is
    # clamped up, to keep LLM cost bounded. (Timeline blocks themselves are
    # 1-min wide, so a 5-min flush consumes ~5 blocks.)
    flush_minutes: int = 5


@dataclass
class ReducerConfig:
    # Enable S2 session reduction (on session end + daily safety net)
    enabled: bool = True
    # Local wall-clock time for the daily safety-net tick. 23:55 gives the
    # current open session a chance to close on its own but still catches
    # anything unfinished before the date rolls over.
    daily_tick_hour: int = 23
    daily_tick_minute: int = 55


@dataclass
class ClassifierConfig:
    # How often to fire the classifier inside an active session. The
    # terminal classifier still runs at session end over any trailing
    # window that this tick hasn't covered. Clamped to >= 5 minutes.
    interval_minutes: int = 30


@dataclass
class MemoryConfig:
    auto_dormant_days: int = 30


@dataclass
class SearchConfig:
    default_top_k: int = 5
    filter_superseded_by_default: bool = True


@dataclass
class MCPConfig:
    auto_start: bool = True               # run an in-daemon MCP server
    transport: str = "streamable-http"    # "streamable-http" | "sse" (deprecated 2026-04-01) | "stdio"
    host: str = "127.0.0.1"
    port: int = 8742


@dataclass
class AlertsConfig:
    # Show a macOS notification once calls to an LLM route (Portkey, Ollama,
    # another host) have kept failing for after_minutes with no success in
    # between, repeat it every repeat_hours while the failures last, and
    # show another when the route works again.
    enabled: bool = True
    after_minutes: int = 10
    repeat_hours: int = 24


@dataclass
class Config:
    models: dict[str, ModelConfig] = field(default_factory=dict)
    capture: CaptureConfig = field(default_factory=CaptureConfig)
    timeline: TimelineConfig = field(default_factory=TimelineConfig)
    session: SessionConfig = field(default_factory=SessionConfig)
    reducer: ReducerConfig = field(default_factory=ReducerConfig)
    classifier: ClassifierConfig = field(default_factory=ClassifierConfig)
    writer: WriterConfig = field(default_factory=WriterConfig)
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    search: SearchConfig = field(default_factory=SearchConfig)
    mcp: MCPConfig = field(default_factory=MCPConfig)
    alerts: AlertsConfig = field(default_factory=AlertsConfig)

    def model_for(self, stage: str) -> ModelConfig:
        """Return stage config (already inherited from default at build time)."""
        return self.models.get(stage) or self.models.get("default") or ModelConfig()


@functools.cache
def _keychain_secret(service: str) -> str | None:
    """Read a generic password from the macOS login keychain, or None.

    The item is looked up by service name and the current user's account
    name, the layout `security add-generic-password -a "$USER" -s <service>`
    creates. The result is cached for the life of the process, because
    resolve_api_key runs on every LLM call; a changed keychain value takes
    effect on the next daemon start.
    """
    try:
        proc = subprocess.run(
            ["security", "find-generic-password", "-a", getpass.getuser(), "-s", service, "-w"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    value = proc.stdout.strip()
    return value if proc.returncode == 0 and value else None


def resolve_api_key(cfg: ModelConfig) -> str | None:
    """Return the API key for a model: api_key, then $api_key_env, then the keychain.

    The keychain fallback reads the login keychain item whose service name is
    api_key_env. It lets a LaunchAgent-started daemon, which does not inherit
    shell-exported variables, use the same secret the shell exports.
    """
    if cfg.api_key:
        return cfg.api_key
    if cfg.api_key_env:
        return os.environ.get(cfg.api_key_env) or _keychain_secret(cfg.api_key_env)
    return None


def _as_dict(section: Any) -> dict:
    return section if isinstance(section, dict) else {}


def _build_models(raw: dict) -> dict[str, ModelConfig]:
    # Build default first so stage sections can inherit only its explicitly-set values.
    default_data = _as_dict(raw.get("default", {}))
    default_allowed = {k: v for k, v in default_data.items() if k in ModelConfig.__dataclass_fields__}
    default = ModelConfig(**default_allowed)
    models = {"default": default}
    for name, section in raw.items():
        if name == "default":
            continue
        data = _as_dict(section)
        allowed = {k: v for k, v in data.items() if k in ModelConfig.__dataclass_fields__}
        merged = {**default.__dict__, **allowed}
        if "extra_headers" not in allowed:
            merged["extra_headers"] = dict(default.extra_headers)
        if "extra_params" not in allowed:
            merged["extra_params"] = dict(default.extra_params)
        models[name] = ModelConfig(**merged)
    return models


def _build_dataclass(cls, raw: dict):
    allowed = {k: v for k, v in raw.items() if k in cls.__dataclass_fields__}
    return cls(**allowed)


def _build_capture_config(raw: dict) -> CaptureConfig:
    raw = dict(raw)
    privacy = _build_dataclass(PrivacyConfig, _as_dict(raw.pop("privacy", None)))
    cfg = _build_dataclass(CaptureConfig, raw)
    cfg.privacy = privacy
    return cfg


def load(path: Path | None = None) -> Config:
    path = path or paths.config_file()
    raw: dict = {}
    if path.exists():
        with open(path, "rb") as f:
            raw = tomllib.load(f)

    return Config(
        models=_build_models(_as_dict(raw.get("models"))),
        capture=_build_capture_config(_as_dict(raw.get("capture"))),
        timeline=_build_dataclass(TimelineConfig, _as_dict(raw.get("timeline"))),
        session=_build_dataclass(SessionConfig, _as_dict(raw.get("session"))),
        reducer=_build_dataclass(ReducerConfig, _as_dict(raw.get("reducer"))),
        classifier=_build_dataclass(ClassifierConfig, _as_dict(raw.get("classifier"))),
        writer=_build_dataclass(WriterConfig, _as_dict(raw.get("writer"))),
        memory=_build_dataclass(MemoryConfig, _as_dict(raw.get("memory"))),
        search=_build_dataclass(SearchConfig, _as_dict(raw.get("search"))),
        mcp=_build_dataclass(MCPConfig, _as_dict(raw.get("mcp"))),
        alerts=_build_dataclass(AlertsConfig, _as_dict(raw.get("alerts"))),
    )


DEFAULT_CONFIG_TEMPLATE = """# OpenChronicle configuration
# All LLM stages go through litellm. Each stage inherits from [models.default].

[models.default]
model = "gpt-5.4-nano"
api_key_env = "OPENAI_API_KEY"
# base_url = ""
# api_key = ""          # overrides api_key_env if set
# extra_headers = {"X-Custom-Header" = "value"}  # forwarded to every litellm call
# extra_params = {think = false}                  # extra litellm.completion kwargs
# fallback = "local"    # [models.local] answers a call when this model's call raises
# start_app = "Ollama"  # macOS app to open when nothing accepts connections at base_url

[models.compact]
# Accuracy-sensitive — match or exceed the default.

[models.timeline]
# 1-minute activity normalisation (verbatim-preserving). The reducer,
# which runs every flush_minutes ≥ 5m, is the stage that does real
# compression — timeline only cleans up, de-duplicates, and separates
# independent conversations. A small model is fine: the prompt is short
# and the output is a bounded JSON list.

[models.reducer]
# Session-level S2 reduce-from-blocks. Prompt is short (blocks are already
# compressed) but output quality matters — consider a stronger model here.

[models.classifier]
# Extracts classifiable long-term facts from the day's event-daily entries
# into user-/project-/topic-/tool-/person-/org- files via tool calls.
# Accuracy-sensitive — pick a capable model.

[capture]
event_driven = true           # capture on window/app/typing events via mac-ax-watcher
heartbeat_minutes = 10        # periodic capture even when nothing happens
debounce_seconds = 3.0        # for AXValueChanged bursts
min_capture_gap_seconds = 2.0 # minimum gap between consecutive captures
dedup_interval_seconds = 1.0  # per-event-type dedup window
same_window_dedup_seconds = 5.0  # don't re-capture the same bundle+window unless 5s have passed (or it's a focus change)
buffer_retention_hours = 168           # 7 days; stale absorbed captures past this are deleted
screenshot_retention_hours = 24        # after 24h, strip screenshot (77% of bytes) but keep AX+text
buffer_max_mb = 2000                   # hard ceiling; oldest absorbed files evicted first (0 to disable)
include_screenshot = true
screenshot_max_width = 1920
screenshot_jpeg_quality = 80
ax_depth = 100                # Electron apps (Claude Desktop, VS Code, Slack) have deep DOM; 8 only reaches the chrome
ax_timeout_seconds = 3

[capture.privacy]
# Skip rules drop a whole capture; redaction masks matching text in the rest.
# See docs/config.md for every field.
enabled = true

[timeline]
window_minutes = 1             # length of each aggregator block (verbatim-preserving normalizer)
cold_lookback_minutes = 30
recent_context_blocks = 720    # ~12h of 1-min blocks

[writer]
soft_limit_tokens = 20000
hard_limit_tokens = 50000
dedup_window_hours = 24
cold_start_conservative_hours = 0

[session]
gap_minutes = 5            # hard cut: idle > 5 min ends the session
soft_cut_minutes = 3       # soft cut: single unrelated app > 3 min
max_session_hours = 2      # forced cut at 2h
tick_seconds = 30          # check_cuts() interval
flush_minutes = 5          # incremental reduce tick inside active sessions (min 5)

[reducer]
enabled = true             # run S2 reducer on session end + daily safety net
daily_tick_hour = 23       # local-time hour for the daily safety-net tick
daily_tick_minute = 55     # local-time minute for the daily safety-net tick

[classifier]
interval_minutes = 30      # durable-fact extraction cadence inside active sessions (min 5)

[memory]
auto_dormant_days = 30

[search]
default_top_k = 5
filter_superseded_by_default = true

[mcp]
auto_start = true                 # run an always-on MCP server inside the daemon
transport = "streamable-http"     # "streamable-http" | "sse" (deprecated 2026-04-01) | "stdio"
host = "127.0.0.1"                # bind address; keep localhost-only by default
port = 8742

[alerts]
enabled = true                    # macOS notification when an LLM route keeps failing
after_minutes = 10                # failing this long with no success before the first alert
repeat_hours = 24                 # repeat the alert this often while the failures last
"""


def write_default_if_missing(path: Path | None = None) -> bool:
    path = path or paths.config_file()
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(DEFAULT_CONFIG_TEMPLATE)
    return True
