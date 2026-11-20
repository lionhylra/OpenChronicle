"""litellm wrapper with per-stage model resolution."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from ..config import Config, ModelConfig, resolve_api_key
from ..logger import get
from . import alerts

logger = get("openchronicle.writer")


def _base_litellm_kwargs(model_cfg) -> dict[str, Any]:
    kwargs: dict[str, Any] = {"model": model_cfg.model}
    if model_cfg.base_url:
        kwargs["api_base"] = model_cfg.base_url
    api_key = resolve_api_key(model_cfg)
    if api_key:
        kwargs["api_key"] = api_key
    if model_cfg.extra_headers:
        kwargs["extra_headers"] = dict(model_cfg.extra_headers)
    if model_cfg.extra_params:
        kwargs.update(model_cfg.extra_params)
    return kwargs


def route_label(model_cfg: ModelConfig) -> str:
    """Where a model's calls go, as named in alerts: Portkey, Ollama or a host."""
    if model_cfg.model.startswith(("ollama/", "ollama_chat/")):
        return "Ollama"
    host = urlparse(model_cfg.base_url).netloc if model_cfg.base_url else ""
    if "portkey" in host:
        return "Portkey"
    if host:
        return host
    return model_cfg.model.split("/", 1)[0]


# While a stage's primary route is failing and the stage has a fallback,
# calls skip the primary and go straight to the fallback, retrying the
# primary once this many minutes have passed since its last failure. A
# hanging gateway then delays at most one call in that time, and the
# retries are what notice the primary has recovered.
_PRIMARY_RETRY_MINUTES = 5
_primary_down_until: dict[str, float] = {}

# A model with ``start_app`` whose server refuses connections gets its app
# opened, at most once per _APP_START_RETRY_MINUTES, and the call waits up
# to _APP_START_WAIT_SECONDS for the server to accept connections.
_APP_START_WAIT_SECONDS = 60
_APP_START_RETRY_MINUTES = 5
_app_start_lock = threading.Lock()
_app_started_at: dict[str, float] = {}


def _server_accepts(base_url: str, timeout: float = 1.0) -> bool:
    """True if something accepts TCP connections at ``base_url``'s host and port."""
    parsed = urlparse(base_url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        with socket.create_connection((parsed.hostname or "localhost", port), timeout=timeout):
            return True
    except OSError:
        return False


def _start_app_and_wait(model_cfg: ModelConfig) -> bool:
    """Open ``start_app`` if its server is down. True when a retry is worth it.

    Returns True when the server accepts connections after this call or
    another thread just opened the app; False when the server was already
    up (so the failure has another cause), the app was opened too recently,
    or the server did not come up in time.
    """
    app, url = model_cfg.start_app, model_cfg.base_url
    with _app_start_lock:
        if _server_accepts(url):
            started = _app_started_at.get(app)
            return started is not None and time.time() - started < _APP_START_WAIT_SECONDS + 5
        started = _app_started_at.get(app)
        if started is not None and time.time() - started < _APP_START_RETRY_MINUTES * 60:
            return False
        _app_started_at[app] = time.time()
        logger.warning("llm: %s refuses connections, opening the %s app", url, app)
        try:
            subprocess.run(["open", "-a", app], capture_output=True, timeout=15, check=False)
        except Exception as exc:  # noqa: BLE001
            logger.warning("llm: opening %s failed: %s", app, exc)
            return False
        deadline = time.monotonic() + _APP_START_WAIT_SECONDS
        while time.monotonic() < deadline:
            if _server_accepts(url):
                logger.info("llm: %s accepts connections again", url)
                return True
            time.sleep(1)
        logger.warning("llm: %s still refuses connections %ds after opening %s",
                       url, _APP_START_WAIT_SECONDS, app)
        return False


@dataclass
class PingResult:
    stage: str
    model: str
    ok: bool
    latency_ms: int | None
    error: str | None
    mocked: bool = False


def call_llm(
    cfg: Config,
    stage: str,
    *,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    json_mode: bool = False,
) -> Any:
    """Invoke litellm for the given stage. Returns the raw ModelResponse.

    If the stage's model sets ``fallback`` and its call raises, the same
    request goes to the ``[models.<fallback>]`` model; while the primary
    keeps failing it is skipped and retried every
    ``_PRIMARY_RETRY_MINUTES``. Every attempt's outcome goes to ``alerts``.
    Raises the last error when no model answers.

    Respects OPENCHRONICLE_LLM_MOCK=1 for tests: returns a minimal stub.
    """
    if os.environ.get("OPENCHRONICLE_LLM_MOCK") == "1":
        return _mock_response(stage, messages, tools, json_mode)

    primary = cfg.model_for(stage)
    fallback = cfg.models.get(primary.fallback) if primary.fallback else None
    if fallback is not None and route_label(fallback) == route_label(primary):
        fallback = None
    chain = [primary] + ([fallback] if fallback else [])

    primary_route = route_label(primary)
    if fallback and time.time() < _primary_down_until.get(primary_route, 0.0):
        chain = [fallback]

    attempts: list[tuple[str, BaseException | None]] = []
    error: BaseException | None = None
    try:
        for model_cfg in chain:
            route = route_label(model_cfg)
            try:
                resp = _call_starting_app(model_cfg, stage, messages=messages, tools=tools, json_mode=json_mode)
            except Exception as exc:  # noqa: BLE001
                attempts.append((route, exc))
                error = exc
                if model_cfg is primary and fallback is not None:
                    _primary_down_until[route] = time.time() + _PRIMARY_RETRY_MINUTES * 60
                    logger.warning(
                        "llm stage=%s: %s failed (%s), trying %s",
                        stage, route, type(exc).__name__, route_label(fallback),
                    )
                continue
            attempts.append((route, None))
            if model_cfg is primary:
                _primary_down_until.pop(route, None)
            return resp
    finally:
        alerts.report(cfg, stage, attempts)
    assert error is not None
    raise error


def _call_starting_app(
    model_cfg: ModelConfig,
    stage: str,
    *,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    json_mode: bool,
) -> Any:
    """``_call_model``, opening ``start_app`` and retrying once if its server is down."""
    try:
        return _call_model(model_cfg, stage, messages=messages, tools=tools, json_mode=json_mode)
    except Exception as exc:  # noqa: BLE001
        if not (
            model_cfg.start_app and model_cfg.base_url
            and alerts.describe(exc) == alerts.UNREACHABLE
            and _start_app_and_wait(model_cfg)
        ):
            raise
    return _call_model(model_cfg, stage, messages=messages, tools=tools, json_mode=json_mode)


def _call_model(
    model_cfg: ModelConfig,
    stage: str,
    *,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    json_mode: bool,
) -> Any:
    import litellm  # imported lazily to keep CLI startup fast

    kwargs = _base_litellm_kwargs(model_cfg)
    kwargs["messages"] = messages
    if tools:
        kwargs["tools"] = tools
        kwargs["tool_choice"] = "auto"
    if json_mode:
        kwargs["response_format"] = {"type": "json_object"}
    if model_cfg.max_tokens:
        kwargs["max_tokens"] = model_cfg.max_tokens

    logger.debug("llm call stage=%s model=%s", stage, model_cfg.model)
    return litellm.completion(**kwargs)


def _mock_response(stage: str, messages, tools, json_mode):
    """Minimal stub for offline tests. Customize via OPENCHRONICLE_LLM_MOCK_JSON."""
    override = os.environ.get("OPENCHRONICLE_LLM_MOCK_JSON")
    content = override if override else '{"worth_writing": false, "brief_reason": "mock"}'

    class _Msg:
        def __init__(self, content, tool_calls=None):
            self.content = content
            self.tool_calls = tool_calls

    class _Choice:
        def __init__(self, msg):
            self.message = msg
            self.finish_reason = "stop"

    class _Resp:
        def __init__(self, choices):
            self.choices = choices

    return _Resp([_Choice(_Msg(content))])


def extract_text(response: Any) -> str:
    try:
        return response.choices[0].message.content or ""
    except (AttributeError, IndexError):
        return ""


def ping_stage(cfg: Config, stage: str, *, timeout: float = 5.0) -> PingResult:
    """Send a tiny round-trip request to the stage's configured model.

    Returns a PingResult with success, latency, and a short error label on
    failure. Honors OPENCHRONICLE_LLM_MOCK=1 by returning a mocked-ok result
    without touching the network. Never raises — `status` and similar
    informational callers must remain non-fatal.
    """
    model_cfg = cfg.model_for(stage)
    if os.environ.get("OPENCHRONICLE_LLM_MOCK") == "1":
        return PingResult(
            stage=stage, model=model_cfg.model, ok=True,
            latency_ms=0, error=None, mocked=True,
        )

    try:
        import litellm  # lazy import — keeps CLI startup fast
    except ImportError as exc:
        return PingResult(
            stage=stage, model=model_cfg.model, ok=False,
            latency_ms=None, error=f"ImportError: {exc}",
        )

    kwargs = _base_litellm_kwargs(model_cfg)
    kwargs["messages"] = [{"role": "user", "content": "Reply with 'ok'."}]
    kwargs["max_tokens"] = 4
    kwargs["timeout"] = timeout

    start = time.monotonic()
    try:
        litellm.completion(**kwargs)
    except Exception as exc:  # noqa: BLE001
        label = type(exc).__name__
        msg = str(exc).strip().splitlines()[0] if str(exc).strip() else ""
        if msg:
            label = f"{label}: {msg[:60]}"
        return PingResult(
            stage=stage, model=model_cfg.model, ok=False,
            latency_ms=None, error=label[:80],
        )
    latency_ms = int((time.monotonic() - start) * 1000)
    return PingResult(
        stage=stage, model=model_cfg.model, ok=True,
        latency_ms=latency_ms, error=None,
    )


def extract_tool_calls(response: Any) -> list[dict[str, Any]]:
    try:
        calls = response.choices[0].message.tool_calls or []
    except (AttributeError, IndexError):
        return []
    out: list[dict[str, Any]] = []
    for c in calls:
        fn = getattr(c, "function", None) or c.get("function", {})
        args_raw = getattr(fn, "arguments", None) if hasattr(fn, "arguments") else fn.get("arguments")
        name = getattr(fn, "name", None) if hasattr(fn, "name") else fn.get("name")
        try:
            args = json.loads(args_raw) if isinstance(args_raw, str) else (args_raw or {})
        except json.JSONDecodeError:
            args = {}
        out.append(
            {
                "id": getattr(c, "id", None) or c.get("id"),
                "name": name,
                "arguments": args,
            }
        )
    return out
