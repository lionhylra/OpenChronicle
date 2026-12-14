"""macOS notifications when an LLM route keeps failing.

A route is where a call goes: Portkey, Ollama, or another host, named by
``llm.route_label``. When a route fails, a call can still be answered by a
stage's fallback model, or, when nothing answers, OpenChronicle drops to
its no-LLM fallback (entries that carry only app names and window titles).
Either way ``openchronicle status`` still reports healthy, so a rejected
key or a used-up gateway budget can go unnoticed for days.

``call_llm`` reports the outcome of every attempt here. Per route:

* The first failure after a success starts a failure streak.
* Once a streak has lasted ``alerts.after_minutes``, the next failure
  shows a notification naming the route, the kind of failure, and either
  the route that answered instead or that summaries fall back to app names.
* While the streak lasts, the notification repeats at most once every
  ``alerts.repeat_hours``.
* The first success on the route after a notification shows a recovery
  notification and ends the streak.

Notifications go through OpenChronicle.app in the data folder when it is
installed (``resources/build-openchronicle-agent.sh``), launched in its
``--notify`` mode, so they carry OpenChronicle's name and icon; otherwise,
or when the app reports an error, they are sent with osascript and appear
under Script Editor.

A notification never contains prompt or screen content. Streaks live in
memory, so each process (the daemon, a CLI command, a backfill script)
tracks its own, and a daemon restart starts afresh. Times are wall-clock,
so time asleep counts towards ``repeat_hours``.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .. import paths
from ..config import Config
from ..logger import get

logger = get("openchronicle.writer")

_TITLE = "OpenChronicle"


@dataclass
class _Streak:
    started: float
    failures: int = 0
    kind: str = ""
    # Per stage that hit this route: the route that answered its latest
    # failed call instead, or None when nothing answered it.
    stages: dict[str, str | None] = field(default_factory=dict)
    last_alert: float | None = None


_lock = threading.Lock()
_streaks: dict[str, _Streak] = {}


UNREACHABLE = "the server can't be reached"


def describe(exc: BaseException) -> str:
    """A short, content-free description of why an LLM call failed."""
    text = f"{type(exc).__name__}: {exc}".lower()
    if "usage limit" in text or "usage_limits" in text or "budget" in text:
        return "the usage budget is used up"
    if (
        "invalid api key" in text or "authenticationerror" in text
        or "unauthorized" in text or "401" in text
    ):
        return "the API key was rejected"
    if "ratelimit" in text or "too many requests" in text or "429" in text:
        return "the provider is rate limiting calls"
    if "connection" in text or "timed out" in text or "timeout" in text:
        return UNREACHABLE
    return f"calls fail with {type(exc).__name__}"


ALERTS_APP = "OpenChronicle.app"


def _alerts_app() -> Path | None:
    """The installed OpenChronicle.app, if any (see resources/build-openchronicle-agent.sh)."""
    app = paths.root() / ALERTS_APP
    return app if (app / "Contents" / "MacOS" / "openchronicle-agent").exists() else None


def _post_with_app(app: Path, title: str, message: str) -> bool:
    """Post through OpenChronicle.app, so the banner carries OpenChronicle's name and icon.

    ``open -n`` starts a separate, short-lived instance in ``--notify`` mode,
    which leaves the running menu bar instance and its daemon alone.

    Waits for the app to finish and returns False if it reported an error,
    such as notifications not being allowed for OpenChronicle.
    """
    fd, err_name = tempfile.mkstemp(prefix="openchronicle-alert-", suffix=".err")
    os.close(fd)
    err = Path(err_name)
    try:
        proc = subprocess.run(
            ["open", "-n", "-g", "-W", "-a", str(app), "--stderr", str(err), "--args", "--notify", title, message],
            capture_output=True, timeout=45, check=False,
        )
        error = err.read_text(errors="replace").strip()
    finally:
        err.unlink(missing_ok=True)
    if proc.returncode == 0 and not error:
        return True
    logger.warning(
        "alerts: %s could not post (%s); sending with osascript instead",
        app.name, error or f"open exit {proc.returncode}",
    )
    return False


def _post_with_osascript(title: str, message: str) -> None:
    """Post with osascript; macOS shows the banner under Script Editor."""
    subprocess.run(
        [
            "osascript",
            "-e", "on run argv",
            "-e", "display notification (item 2 of argv) with title (item 1 of argv)",
            "-e", "end run",
            title, message,
        ],
        capture_output=True, timeout=15, check=False,
    )


def _deliver(title: str, message: str) -> None:
    try:
        app = _alerts_app()
        if app is not None and _post_with_app(app, title.removeprefix(f"{_TITLE}: "), message):
            return
        _post_with_osascript(title, message)
    except Exception as exc:  # noqa: BLE001
        logger.warning("alerts: notification failed: %s", exc)


def _notify(title: str, message: str) -> None:
    """Show a macOS notification without blocking the caller.

    Uses OpenChronicle.app when it is installed in the data folder, and
    osascript when it is not or when it reports an error.
    """
    threading.Thread(target=_deliver, args=(title, message), name="openchronicle-alert", daemon=True).start()


def _duration(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours} h {minutes} min"
    return f"{hours // 24} days"


def _outcome(stages: dict[str, str | None]) -> str:
    """What happens to each affected stage's calls, grouped by outcome."""
    by_route: dict[str, list[str]] = {}
    unanswered: list[str] = []
    for stage, served_by in sorted(stages.items()):
        if served_by:
            by_route.setdefault(served_by, []).append(stage)
        else:
            unanswered.append(stage)
    parts = [
        f"Calls for {', '.join(names)} go to {route} instead."
        for route, names in sorted(by_route.items())
    ]
    if unanswered:
        parts.append(
            f"Calls for {', '.join(unanswered)} fail with nothing to answer them, "
            "so those steps run without an LLM (summaries keep only app names)."
        )
    return " ".join(parts)


def _failure(cfg: Config, route: str, stage: str, exc: BaseException, served_by: str | None) -> None:
    now = time.time()
    with _lock:
        streak = _streaks.get(route)
        if streak is None:
            streak = _streaks[route] = _Streak(started=now)
        streak.failures += 1
        streak.kind = describe(exc)
        streak.stages[stage] = served_by
        if now - streak.started < cfg.alerts.after_minutes * 60:
            return
        repeat = streak.last_alert is not None
        if repeat and now - streak.last_alert < cfg.alerts.repeat_hours * 3600:
            return
        streak.last_alert = now
        since = datetime.fromtimestamp(streak.started).strftime("%a %d %b %H:%M")
        title = f"{_TITLE}: {route} {'still ' if repeat else ''}unavailable"
        message = (
            f"Failing since {since} ({_duration(now - streak.started)}): {streak.kind}. "
            + _outcome(streak.stages)
        )
    logger.warning("alerts: %s: %s", title, message)
    _notify(title, message)


def _success(cfg: Config, route: str) -> None:
    with _lock:
        streak = _streaks.pop(route, None)
    if streak is None or streak.last_alert is None:
        return
    title = f"{_TITLE}: {route} working again"
    message = f"Calls to {route} succeed again after {_duration(time.time() - streak.started)} of failures."
    logger.info("alerts: %s: %s", title, message)
    _notify(title, message)


def report(cfg: Config, stage: str, attempts: list[tuple[str, BaseException | None]]) -> None:
    """Record one ``call_llm`` call: each attempted route and its outcome.

    ``attempts`` is in call order; an outcome of ``None`` means the route
    answered. A failed route is reported together with the route that
    answered in its place, if any.
    """
    if not cfg.alerts.enabled:
        return
    served_by = next((route for route, exc in attempts if exc is None), None)
    for route, exc in attempts:
        if exc is None:
            _success(cfg, route)
        else:
            _failure(cfg, route, stage, exc, served_by)


def reset() -> None:
    """Forget every streak (for tests)."""
    with _lock:
        _streaks.clear()
