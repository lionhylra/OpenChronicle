#!/usr/bin/env python3
"""Rebuild OpenChronicle summaries that were written by the no-LLM fallback.

When every LLM call fails, OpenChronicle still stores a timeline block per
minute and an event entry per session, but both carry only app names and
window titles ("Used Slack, Obsidian."). This script redoes them with the
LLM, reusing OpenChronicle's own prompts and reducer, in two stages:

  timeline  For each app-name-only timeline block in [--from, --until),
            load that minute's raw captures (from --snapshot and the live
            capture buffer), run the timeline prompt, and update the block
            in place. A block is changed only when the LLM returns entries.

  sessions  For each ended session that started in [--from, --until):
            park it (status 'reduced') so the daemon's retry and safety-net
            passes leave it alone, remove its existing entries from its
            event-daily file and the search index, then reduce it again
            over its full window. The new entry is stamped with the
            session's end time, as the daemon would have stamped it.

Run the timeline stage first: the sessions stage summarises the blocks.
Both stages are safe to rerun; the sessions stage records finished sessions
in backfill-sessions-done.txt in the data folder and skips them on a rerun.
Delete that file before backfilling a different outage.

Run with the OpenChronicle venv python, from the repository root:

  ~/.openchronicle/venv/bin/python -I scripts/backfill.py timeline --from ... --until ...
  ~/.openchronicle/venv/bin/python -I scripts/backfill.py sessions --from ... --until ...

Add --snapshot DIR to the timeline stage to read captures from a copy of
the capture buffer as well as the live one.

Set OPENCHRONICLE_ROOT to run against a copy of the data folder.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

import frontmatter

from openchronicle import config, paths
from openchronicle.store import entries as entries_mod
from openchronicle.store import files as files_mod
from openchronicle.store import fts
from openchronicle.timeline import aggregator
from openchronicle.writer import llm as llm_mod
from openchronicle.writer import session_reducer

APP_NAME_ONLY = re.compile(r"^\[[^\]]+\] (active|worked in window '.*'), involving —$")
STATE_FILE = paths.root() / "backfill-sessions-done.txt"
MAX_CONSECUTIVE_FAILURES = 10


def log(msg: str) -> None:
    print(f"{datetime.now():%H:%M:%S} {msg}", flush=True)


def is_app_name_only(entries: list[str]) -> bool:
    return not entries or all(APP_NAME_ONLY.match(e) for e in entries)


# ─── timeline stage ────────────────────────────────────────────────────────

def _minute_key(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc).replace(second=0, microsecond=0)


def capture_index(snapshot: Path | None) -> dict[datetime, list[Path]]:
    """Capture files from the snapshot and the live buffer, one per name,
    grouped by the UTC minute they were taken in."""
    by_name: dict[str, Path] = {}
    for d in [snapshot, paths.capture_buffer_dir()]:
        if d and d.exists():
            for p in d.iterdir():
                if p.suffix == ".json" and p.is_file():
                    by_name.setdefault(p.name, p)
    by_minute: dict[datetime, list[Path]] = {}
    for p in sorted(by_name.values()):
        dt = aggregator._stem_to_dt(p.stem)
        if dt is not None:
            by_minute.setdefault(_minute_key(dt), []).append(p)
    return by_minute


def captures_for(index: dict[datetime, list[Path]], start: datetime, end: datetime) -> list[Path]:
    files: list[Path] = []
    minute = _minute_key(start)
    while minute < end:
        files.extend(p for p in index.get(minute, [])
                     if aggregator._capture_stem_in_window(p.stem, start, end))
        minute += timedelta(minutes=1)
    return files


def rebuild_block(cfg, start: datetime, end: datetime, files: list[Path]):
    parsed = aggregator._load_captures(files)
    if not parsed:
        return None, "no readable captures"
    events_text, apps_used = aggregator._format_events(parsed)
    prompt = aggregator.load_prompt("timeline_block.md").format(
        start_time=aggregator._format_window(start),
        end_time=aggregator._format_window(end),
        capture_count=len(parsed),
        events_text=events_text,
    )
    try:
        resp = llm_mod.call_llm(
            cfg, "timeline",
            messages=[{"role": "user", "content": prompt}],
            json_mode=True,
        )
        text = llm_mod.extract_text(resp).strip()
        data = json.loads(text) if text else {}
    except Exception as exc:  # noqa: BLE001
        return None, f"{type(exc).__name__}: {str(exc)[:200]}"
    raw = data.get("entries") if isinstance(data, dict) else None
    entries = [str(e).strip() for e in raw or [] if str(e).strip()]
    if not entries:
        return None, "LLM returned no entries"
    return (entries, apps_used, len(parsed)), None


def stage_timeline(cfg, args) -> int:
    with fts.cursor() as conn:
        rows = conn.execute(
            "SELECT id, start_time, end_time, entries FROM timeline_blocks"
            " WHERE start_time >= ? AND start_time < ? ORDER BY start_time",
            (args.since.isoformat(), args.until.isoformat()),
        ).fetchall()
    todo = [r for r in rows if is_app_name_only(json.loads(r["entries"] or "[]"))]
    if args.limit:
        todo = todo[: args.limit]
    captures = capture_index(args.snapshot)
    log(f"timeline: {len(rows)} blocks in range, {len(todo)} app-name-only to rebuild, "
        f"{sum(len(v) for v in captures.values())} capture files available")

    jobs = []
    no_captures = 0
    for r in todo:
        start = datetime.fromisoformat(r["start_time"])
        end = datetime.fromisoformat(r["end_time"])
        files = captures_for(captures, start, end)
        if not files:
            no_captures += 1
            continue
        jobs.append((r["id"], start, end, files))
    log(f"timeline: {len(jobs)} blocks have captures, {no_captures} have none and stay as they are")
    if args.dry_run:
        return 0

    done = failed = consecutive = 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool, fts.cursor() as conn:
        futures = {pool.submit(rebuild_block, cfg, s, e, f): bid for bid, s, e, f in jobs}
        for fut in as_completed(futures):
            bid = futures[fut]
            result, error = fut.result()
            if error:
                failed += 1
                consecutive += 1
                log(f"timeline: {bid} failed: {error}")
                if consecutive >= MAX_CONSECUTIVE_FAILURES:
                    log("timeline: too many consecutive failures, stopping")
                    for f in futures:
                        f.cancel()
                    break
                continue
            consecutive = 0
            entries, apps_used, count = result
            conn.execute(
                "UPDATE timeline_blocks SET entries=?, apps_used=?, capture_count=? WHERE id=?",
                (json.dumps(entries, ensure_ascii=False),
                 json.dumps(apps_used, ensure_ascii=False), count, bid),
            )
            conn.commit()
            done += 1
            if done % 50 == 0:
                log(f"timeline: {done} rebuilt, {failed} failed, of {len(jobs)}")
    log(f"timeline: finished, {done} rebuilt, {failed} failed, of {len(jobs)}")
    return 0 if failed == 0 else 1


# ─── sessions stage ────────────────────────────────────────────────────────

def remove_session_entries(conn, name: str, session_ids: set[str]) -> int:
    """Delete every entry tagged with one of ``session_ids`` from ``name``."""
    path = files_mod.memory_path(name)
    if not path.exists():
        return 0
    with files_mod.file_lock(path):
        post = frontmatter.loads(path.read_text())
        body = post.content
        heads = list(files_mod.ENTRY_HEADING_RE.finditer(body))
        if not heads:
            return 0
        kept = [body[: heads[0].start()]]
        removed: list[str] = []
        for i, m in enumerate(heads):
            chunk_end = heads[i + 1].start() if i + 1 < len(heads) else len(body)
            sid = re.search(r"#sid:(\S+)", m.group("tags"))
            if sid and sid.group(1) in session_ids:
                removed.append(m.group("id"))
            else:
                kept.append(body[m.start():chunk_end])
        if not removed:
            return 0
        post.content = "".join(kept).rstrip() + "\n"
        post.metadata["entry_count"] = len(heads) - len(removed)
        post.metadata["updated"] = files_mod.today()
        files_mod.atomic_write_text(path, frontmatter.dumps(post) + "\n")
        conn.executemany("DELETE FROM entries WHERE id=?", [(i,) for i in removed])
        fts.upsert_file(
            conn,
            fts.FileRow(
                path=path.name,
                prefix=files_mod.validate_prefix(path.name),
                description=str(post.metadata.get("description", "")),
                tags=" ".join(post.metadata.get("tags", []) or []),
                status=str(post.metadata.get("status", "active")),
                entry_count=int(post.metadata["entry_count"]),
                created=str(post.metadata.get("created", "")),
                updated=str(post.metadata.get("updated", "")),
                needs_compact=1 if post.metadata.get("needs_compact") else 0,
            ),
        )
        conn.commit()
    return len(removed)


def stage_sessions(cfg, args) -> int:
    done_ids = set(STATE_FILE.read_text().split()) if STATE_FILE.exists() else set()
    with fts.cursor() as conn:
        rows = conn.execute(
            "SELECT id, start_time, end_time, status FROM sessions"
            " WHERE start_time >= ? AND start_time < ? AND end_time IS NOT NULL"
            " AND status != 'active' ORDER BY start_time",
            (args.since.isoformat(), args.until.isoformat()),
        ).fetchall()
    todo = [r for r in rows if r["id"] not in done_ids]
    if args.limit:
        todo = todo[: args.limit]
    by_day: dict[str, list] = {}
    for r in todo:
        by_day.setdefault(
            session_reducer._event_daily_name(datetime.fromisoformat(r["start_time"])), []
        ).append(r)
    log(f"sessions: {len(rows)} in range, {len(done_ids & {r['id'] for r in rows})} already done, "
        f"{len(todo)} to reduce across {len(by_day)} event files")
    if args.dry_run:
        for name, rs in by_day.items():
            log(f"  {name}: {len(rs)} sessions")
        return 0

    ids = [r["id"] for r in todo]
    with fts.cursor() as conn:
        conn.executemany("UPDATE sessions SET status='reduced' WHERE id=?", [(i,) for i in ids])
        conn.commit()
    log(f"sessions: parked {len(ids)} sessions")

    original_now = entries_mod._now_iso_minute
    # Sessions left without an entry if the run stops early: those whose old
    # entries were removed, and those that never had a final entry.
    entryless = {r["id"] for r in todo if r["status"] != "reduced"}
    ok = failed = consecutive = 0
    try:
        for name, rs in by_day.items():
            with fts.cursor() as conn:
                n = remove_session_entries(conn, name, {r["id"] for r in rs})
            entryless.update(r["id"] for r in rs)
            log(f"sessions: {name}: removed {n} old entries, reducing {len(rs)} sessions")
            for r in rs:
                start = datetime.fromisoformat(r["start_time"])
                end = datetime.fromisoformat(r["end_time"])
                with fts.cursor() as conn:
                    conn.execute(
                        "UPDATE sessions SET status='ended', retry_count=0, next_retry_at=NULL,"
                        " last_error=NULL, flush_end=NULL, classified_end=NULL WHERE id=?",
                        (r["id"],),
                    )
                    conn.commit()
                stamp = end.astimezone().strftime("%Y-%m-%dT%H:%M")
                entries_mod._now_iso_minute = lambda stamp=stamp: stamp
                result = session_reducer.reduce_session(
                    cfg, session_id=r["id"], start_time=start, end_time=end,
                )
                entries_mod._now_iso_minute = original_now
                if result.succeeded:
                    ok += 1
                    consecutive = 0
                    with STATE_FILE.open("a") as fh:
                        fh.write(r["id"] + "\n")
                else:
                    failed += 1
                    consecutive += 1
                    log(f"sessions: {r['id']} failed; the daemon's retry pass will pick it up")
                    if consecutive >= 3:
                        log("sessions: 3 consecutive failures, stopping")
                        return 1
            log(f"sessions: {name} done ({ok} ok, {failed} failed so far)")
    finally:
        entries_mod._now_iso_minute = original_now
        # Parked sessions that now have no entry go back to 'ended', so the
        # daemon's 23:55 safety net reduces them. Parked sessions whose old
        # entries are untouched stay 'reduced', so they are not duplicated;
        # a rerun of this stage picks them up.
        finished = set(STATE_FILE.read_text().split()) if STATE_FILE.exists() else set()
        with fts.cursor() as conn:
            conn.executemany(
                "UPDATE sessions SET status='ended' WHERE id=? AND status='reduced'",
                [(i,) for i in entryless - finished],
            )
            conn.commit()
    log(f"sessions: finished, {ok} reduced, {failed} failed")
    return 0 if failed == 0 else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("stage", choices=["timeline", "sessions"])
    ap.add_argument("--from", dest="since", required=True, type=datetime.fromisoformat)
    ap.add_argument("--until", required=True, type=datetime.fromisoformat)
    ap.add_argument("--snapshot", type=Path, help="extra folder of capture JSON files")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--limit", type=int, default=0, help="process at most this many items")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    cfg = config.load()
    log(f"root {paths.root()}, timeline model {cfg.model_for('timeline').model}, "
        f"reducer model {cfg.model_for('reducer').model}")
    if args.stage == "timeline":
        return stage_timeline(cfg, args)
    return stage_sessions(cfg, args)


if __name__ == "__main__":
    sys.exit(main())
