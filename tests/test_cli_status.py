"""Tests for `openchronicle status` — particularly the per-stage LLM probes."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from openchronicle import __version__, cli, paths
from openchronicle.writer import llm as llm_mod


def test_status_renders_mocked_pings(ac_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """OPENCHRONICLE_LLM_MOCK=1 short-circuits each stage probe to '✓ mocked'."""
    monkeypatch.setenv("OPENCHRONICLE_LLM_MOCK", "1")
    runner = CliRunner()
    result = runner.invoke(cli.app, ["status"])
    assert result.exit_code == 0, result.output
    out = result.output
    assert "Model (timeline)" in out
    assert "Model (reducer)" in out
    assert "Model (classifier)" in out
    assert "Model (compact)" in out
    # All four stages share the default model, so they all show the mocked tick.
    assert out.count("mocked") >= 4


def test_ping_stages_dedups_identical_configs(
    ac_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stages with identical (model, base_url, api_key) only ping the network once.

    The default config gives every stage the same model, so a four-stage
    status call should invoke ping_stage exactly once and reuse the result
    via dataclasses.replace for the other three.
    """
    monkeypatch.delenv("OPENCHRONICLE_LLM_MOCK", raising=False)
    call_count = {"n": 0}

    def counting_ping(cfg, stage, *, timeout=5.0):  # noqa: ARG001
        call_count["n"] += 1
        return llm_mod.PingResult(
            stage=stage,
            model=cfg.model_for(stage).model,
            ok=True,
            latency_ms=42,
            error=None,
        )

    monkeypatch.setattr(llm_mod, "ping_stage", counting_ping)

    runner = CliRunner()
    result = runner.invoke(cli.app, ["status"])

    assert result.exit_code == 0, result.output
    # All four stages share the default model, so dedup collapses to one network call.
    assert call_count["n"] == 1, f"expected 1 ping_stage call, got {call_count['n']}"
    # …but every stage row still shows a tick — the result was replicated, not skipped.
    assert result.output.count("42 ms") == 4


def test_status_renders_probe_failure(ac_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When ping_stage raises, status shows ✗ <ErrorClass> and still exits 0."""
    # Make sure mock-mode is OFF so the real ping_stage path runs.
    monkeypatch.delenv("OPENCHRONICLE_LLM_MOCK", raising=False)

    def boom(cfg, stage, *, timeout=5.0):  # noqa: ARG001
        return llm_mod.PingResult(
            stage=stage,
            model=cfg.model_for(stage).model,
            ok=False,
            latency_ms=None,
            error="AuthenticationError",
        )

    monkeypatch.setattr(llm_mod, "ping_stage", boom)

    runner = CliRunner()
    result = runner.invoke(cli.app, ["status"])
    assert result.exit_code == 0, result.output
    assert "AuthenticationError" in result.output
    assert "✗" in result.output

# ═══════════════════════════════════════════════════════════════════
#  Status helper unit tests
# ═══════════════════════════════════════════════════════════════════


def test_daemon_uptime_stopped_when_no_pid(ac_root: Path) -> None:
    """Returns "stopped" when the daemon is not running."""
    assert cli._daemon_uptime() == "stopped"


def test_daemon_uptime_running(ac_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Returns a human-readable uptime when PID file exists."""
    paths.pid_file().write_text("99999")
    monkeypatch.setattr(cli, "_read_pid", lambda: 99999)

    uptime = cli._daemon_uptime()

    assert uptime != "stopped"
    assert "m" in uptime  # recently created PID file → minutes-level uptime


def test_health_stopped() -> None:
    """(None, None) → "stopped", "red"."""
    label, style = cli._health_status(None, None)
    assert label == "stopped"
    assert style == "red"


def test_health_running_no_captures() -> None:
    """PID exists but no last timestamp → "running (no captures yet)", "yellow"."""
    label, style = cli._health_status(9999, None)
    assert "no captures" in label
    assert style == "yellow"


def test_health_healthy() -> None:
    """Timestamp within 5 minutes → "healthy", "green"."""
    label, style = cli._health_status(9999, datetime.now().isoformat())
    assert label == "healthy"
    assert style == "green"


def test_health_stale() -> None:
    """Timestamp older than 5 minutes → "stale", "yellow"."""
    old = (datetime.now() - timedelta(minutes=10)).isoformat()
    label, style = cli._health_status(9999, old)
    assert "stale" in label
    assert style == "yellow"


def test_health_tz_aware_timestamp() -> None:
    """Offset-aware timestamps don't cause TypeError in subtraction."""
    label, style = cli._health_status(9999, "2026-04-22T14:00:00+08:00")
    assert label in ("healthy", "stale (no captures in >5m)")
    assert "red" not in style  # not stopped


def test_health_malformed_timestamp() -> None:
    """Unparseable timestamps are handled gracefully."""
    label, style = cli._health_status(9999, "not-a-timestamp")
    assert label == "running"
    assert style == "green"


def test_last_capture_none_when_dir_missing(ac_root: Path) -> None:
    """No capture-buffer dir → (None, None)."""
    ts, app = cli._last_capture_info()
    assert ts is None
    assert app is None


def test_last_capture_finds_newest(ac_root: Path) -> None:
    """Returns timestamp and app_name from the most recent buffer file."""
    buf = paths.capture_buffer_dir()
    buf.mkdir(parents=True, exist_ok=True)
    (buf / "c1.json").write_text(json.dumps({
        "timestamp": "2026-04-22T14:00:00+08:00",
        "window_meta": {"app_name": "Cursor"},
    }))
    (buf / "c2.json").write_text(json.dumps({
        "timestamp": "2026-04-22T14:05:00+08:00",
        "window_meta": {"app_name": "Safari"},
    }))

    ts, app = cli._last_capture_info()
    assert ts == "2026-04-22T14:05:00+08:00", f"got ts={ts!r}"
    assert app == "Safari", f"got app={app!r}"


def test_last_capture_handles_corrupted_json(ac_root: Path) -> None:
    """Corrupted JSON returns the filename stem as timestamp, None for app."""
    buf = paths.capture_buffer_dir()
    buf.mkdir(parents=True, exist_ok=True)
    (buf / "bad.json").write_text("{not valid json")

    ts, app = cli._last_capture_info()
    assert ts == "bad"
    assert app is None


# ═══════════════════════════════════════════════════════════════════
#  Accessibility health — captures written without an AX grant
# ═══════════════════════════════════════════════════════════════════


def _write_captures(*, ax_flags: list[bool]) -> None:
    """Write one capture per flag, in order; True means it carries an ax_tree."""
    buf = paths.capture_buffer_dir()
    buf.mkdir(parents=True, exist_ok=True)
    for i, has_ax in enumerate(ax_flags):
        data: dict = {"timestamp": f"2026-04-22T14:{i:02d}:00+08:00", "screenshot": {}}
        if has_ax:
            data["ax_tree"] = {"apps": []}
        (buf / f"c{i:02d}.json").write_text(json.dumps(data))


def test_ax_state_unknown_when_too_few_captures(ac_root: Path) -> None:
    """Fewer than _AX_SAMPLE captures is not enough to call it blind."""
    _write_captures(ax_flags=[False] * (cli._AX_SAMPLE - 1))
    assert cli._ax_state() == "unknown"


def test_ax_state_blind_on_full_run_without_ax(ac_root: Path) -> None:
    """An unbroken run of captures with no ax_tree means the grant is gone."""
    _write_captures(ax_flags=[False] * cli._AX_SAMPLE)
    assert cli._ax_state() == "blind"


def test_ax_state_ok_when_any_recent_capture_has_ax(ac_root: Path) -> None:
    """A single AX capture in the window clears it — lone misses are benign."""
    _write_captures(ax_flags=[False] * (cli._AX_SAMPLE - 1) + [True])
    assert cli._ax_state() == "ok"


def test_ax_state_only_considers_the_recent_window(ac_root: Path) -> None:
    """An old healthy capture must not mask a daemon that is blind right now."""
    _write_captures(ax_flags=[True] + [False] * cli._AX_SAMPLE)
    assert cli._ax_state() == "blind"


def test_ax_state_unknown_on_corrupted_json(ac_root: Path) -> None:
    """Unreadable captures report unknown rather than a false alarm."""
    buf = paths.capture_buffer_dir()
    buf.mkdir(parents=True, exist_ok=True)
    for i in range(cli._AX_SAMPLE):
        (buf / f"c{i:02d}.json").write_text("{not valid json")
    assert cli._ax_state() == "unknown"


def test_health_blind_outranks_healthy() -> None:
    """A recent capture is not healthy when it carries no accessibility data."""
    label, style = cli._health_status(9999, datetime.now().isoformat(), ax_blind=True)
    assert "blind" in label
    assert style == "red"


def test_health_stale_outranks_blind() -> None:
    """With no recent captures at all, staleness is the more accurate report."""
    old = (datetime.now() - timedelta(minutes=10)).isoformat()
    label, _ = cli._health_status(9999, old, ax_blind=True)
    assert "stale" in label


def test_status_renders_accessibility_row(ac_root: Path) -> None:
    """Status surfaces the blind state instead of reporting a healthy daemon."""
    _write_captures(ax_flags=[False] * cli._AX_SAMPLE)
    runner = CliRunner()
    result = runner.invoke(cli.app, ["status"])
    assert result.exit_code == 0, result.output
    assert "Accessibility" in result.output
    assert "no accessibility data" in result.output


# ═══════════════════════════════════════════════════════════════════
#  Status command integration tests
# ═══════════════════════════════════════════════════════════════════


def test_status_renders_new_fields(ac_root: Path) -> None:
    """Status output includes Version, Uptime, Health, and Last Capture."""
    runner = CliRunner()
    result = runner.invoke(cli.app, ["status"])
    assert result.exit_code == 0, result.output
    assert "Version" in result.output
    assert "Uptime" in result.output
    assert "Health" in result.output
    assert "Last Capture" in result.output


def test_status_shows_version(ac_root: Path) -> None:
    """Status table includes the installed version string."""
    runner = CliRunner()
    result = runner.invoke(cli.app, ["status"])
    assert result.exit_code == 0
    assert __version__ in result.output


# ═══════════════════════════════════════════════════════════════════
#  Process tree: launcher and AX watcher
# ═══════════════════════════════════════════════════════════════════

_AGENT = "/opt/oc/OpenChronicle.app/Contents/MacOS/openchronicle-agent"
_PYTHON = "/usr/local/bin/python3"
_WATCHER = "/opt/oc/venv/lib/site-packages/openchronicle/_bundled/mac-ax-watcher"


def test_daemon_tree_under_app_with_watcher() -> None:
    procs = {10: (1, _AGENT), 11: (10, _PYTHON), 12: (11, _WATCHER), 13: (1, _WATCHER)}
    assert cli._daemon_tree(11, procs) == ("app", 12)


def test_daemon_tree_outside_app_without_watcher() -> None:
    """A daemon launchd or a terminal started directly is not covered by the app's grant."""
    procs = {11: (1, _PYTHON), 13: (1, _WATCHER)}
    assert cli._daemon_tree(11, procs) == ("other", None)


def test_daemon_tree_unknown_when_not_running() -> None:
    assert cli._daemon_tree(None, {}) == (None, None)
    assert cli._daemon_tree(11, {}) == (None, None)


def test_health_watcher_down_outranks_stale() -> None:
    """Heartbeat-only capture is reported as a missing watcher, its real cause."""
    old = (datetime.now() - timedelta(minutes=8)).isoformat()
    label, style = cli._health_status(9999, old, watcher_down=True)
    assert "watcher" in label
    assert style == "red"


def test_status_json_without_ping(ac_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """--no-ping makes no model calls and leaves models null."""
    def no_call(*_a, **_k):
        raise AssertionError("ping_stage must not run with --no-ping")

    monkeypatch.setattr(llm_mod, "ping_stage", no_call)
    result = CliRunner().invoke(cli.app, ["status", "--json", "--no-ping"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["daemon"]["running"] is False
    assert data["health"]["label"] == "stopped"
    assert data["models"] is None
    assert data["fallbacks"] is None


def test_status_json_reports_watcher(ac_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_read_pid", lambda: 11)
    monkeypatch.setattr(cli, "_process_table", lambda: {10: (1, _AGENT), 11: (10, _PYTHON)})
    result = CliRunner().invoke(cli.app, ["status", "--json", "--no-ping"])
    data = json.loads(result.stdout)
    assert data["daemon"]["launcher"] == "app"
    assert data["watcher"] == {"enabled": True, "running": False, "pid": None}


def test_status_json_with_mocked_ping(ac_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENCHRONICLE_LLM_MOCK", "1")
    result = CliRunner().invoke(cli.app, ["status", "--json"])
    data = json.loads(result.stdout)
    assert [m["stage"] for m in data["models"]] == ["timeline", "reducer", "classifier", "compact"]
    assert all(m["ok"] for m in data["models"])
    assert data["fallbacks"] == []


def test_ollama_fallback_checked_without_a_request(
    ac_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A local fallback is checked by connecting to its server, which loads no model."""
    from openchronicle import config as config_mod

    cfg = config_mod.load()
    cfg.models["timeline"] = config_mod.ModelConfig(model="openai/example", fallback="local")
    cfg.models["local"] = config_mod.ModelConfig(model="ollama_chat/example", start_app="Ollama")
    monkeypatch.setattr(llm_mod, "_server_accepts", lambda *_a, **_k: False)

    def no_call(*_a, **_k):
        raise AssertionError("an Ollama fallback must not be sent a request")

    monkeypatch.setattr(llm_mod, "ping_stage", no_call)
    [fb] = cli._check_fallbacks(cfg)
    assert fb["name"] == "local"
    assert fb["used_by"] == ["timeline"]
    assert fb["ok"] is True
    assert "Ollama is opened when needed" in fb["detail"]
