from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from openchronicle import config as config_mod
from openchronicle.store import fts
from openchronicle.timeline import aggregator
from openchronicle.timeline import store as timeline_store
from openchronicle.timeline import tick as timeline_tick


_EST = timezone(timedelta(hours=-5))
_EDT = timezone(timedelta(hours=-4))


@pytest.fixture
def new_york_tz(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_run_once_uses_current_offset_after_dst_change(
    ac_root: Path, new_york_tz, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Latest block was written before daylight saving began (EST, -05:00).
    # New York moves to EDT (-04:00) at 2026-03-08 02:00 local.
    last_start = datetime(2026, 3, 8, 1, 58, tzinfo=_EST)
    with fts.cursor() as conn:
        timeline_store.insert(
            conn,
            timeline_store.TimelineBlock(
                start_time=last_start,
                end_time=last_start + timedelta(minutes=1),
                entries=["[Cursor] editing"],
                apps_used=["Cursor"],
                capture_count=1,
            ),
        )

    windows: list[tuple[datetime, datetime]] = []

    def _record(cfg, conn, *, start, end):
        windows.append((start, end))
        return None

    monkeypatch.setattr(aggregator, "produce_block_for_window", _record)
    monkeypatch.setattr(
        timeline_tick, "_now",
        lambda: datetime(2026, 3, 8, 3, 2, 30, tzinfo=_EDT),
    )

    cfg = config_mod.load(ac_root / "config.toml")
    timeline_tick._run_once(cfg)

    starts = [s.isoformat() for s, _ in windows]
    assert starts == [
        "2026-03-08T01:59:00-05:00",
        "2026-03-08T03:00:00-04:00",
        "2026-03-08T03:01:00-04:00",
    ]
    assert windows[-1][1].isoformat() == "2026-03-08T03:02:00-04:00"
