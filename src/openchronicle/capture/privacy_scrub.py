"""Apply the privacy rules to data that was stored before they existed.

``scan`` only counts what would change. ``scrub`` changes it. Both cover the
capture buffer and its search index, the timeline blocks, and the memory files
with their search index. Skip rules apply to captures only, because timeline
blocks and memory entries are summaries that carry no window identity.
"""

from __future__ import annotations

import json
import os
from collections import Counter
from dataclasses import dataclass, field

from .. import paths
from ..store import entries as entries_mod
from ..store import files as files_mod
from ..store import fts, index_md
from .privacy import PrivacyFilter, scrub_capture


@dataclass
class ScrubReport:
    applied: bool
    captures_scanned: int = 0
    captures_deleted: int = 0
    captures_rewritten: int = 0
    captures_unreadable: int = 0
    timeline_blocks_changed: int = 0
    memory_files_changed: int = 0
    redactions: Counter[str] = field(default_factory=Counter)

    @property
    def changed_anything(self) -> bool:
        return bool(
            self.captures_deleted
            or self.captures_rewritten
            or self.timeline_blocks_changed
            or self.memory_files_changed
        )


def _scrub_captures(filt: PrivacyFilter, report: ScrubReport) -> None:
    buf = paths.capture_buffer_dir()
    if not buf.exists():
        return
    deleted: list[str] = []
    rewritten: list[tuple[str, dict]] = []
    for p in sorted(buf.glob("*.json")):
        report.captures_scanned += 1
        try:
            data = json.loads(p.read_text())
        except (OSError, json.JSONDecodeError):
            report.captures_unreadable += 1
            continue
        verdict = scrub_capture(filt, data)
        if verdict == "clean":
            continue
        if verdict == "delete":
            report.captures_deleted += 1
            deleted.append(p.stem)
            if report.applied:
                p.unlink()
            continue
        report.captures_rewritten += 1
        report.redactions.update((data.get("privacy") or {}).get("redacted") or {})
        if report.applied:
            stat = p.stat()
            files_mod.atomic_write_text(p, json.dumps(data, ensure_ascii=False))
            # Keep the file's age: buffer retention counts from the original capture.
            os.utime(p, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            rewritten.append((p.stem, data))

    if not report.applied or not (deleted or rewritten):
        return
    with fts.cursor() as conn:
        for stem in deleted:
            fts.delete_capture(conn, stem)
        for stem, data in rewritten:
            meta = data.get("window_meta") or {}
            focused = data.get("focused_element") or {}
            fts.insert_capture(
                conn,
                id=stem,
                timestamp=data.get("timestamp", ""),
                app_name=meta.get("app_name") or "",
                bundle_id=meta.get("bundle_id") or "",
                window_title=meta.get("title") or "",
                focused_role=focused.get("role") or "",
                focused_value=focused.get("value") or "",
                visible_text=data.get("visible_text") or "",
                url=data.get("url") or "",
            )


def _scrub_timeline(filt: PrivacyFilter, report: ScrubReport) -> None:
    with fts.cursor() as conn:
        rows = conn.execute("SELECT id, entries, apps_used FROM timeline_blocks").fetchall()
        for row in rows:
            counts: Counter[str] = Counter()
            new = {}
            for col in ("entries", "apps_used"):
                try:
                    new[col] = json.dumps(
                        filt.redact_obj(json.loads(row[col]), counts), ensure_ascii=False
                    )
                except json.JSONDecodeError:
                    new[col] = filt.redact_text(row[col], counts)
            if not counts:
                continue
            report.timeline_blocks_changed += 1
            report.redactions.update(counts)
            if report.applied:
                conn.execute(
                    "UPDATE timeline_blocks SET entries=?, apps_used=? WHERE id=?",
                    (new["entries"], new["apps_used"], row["id"]),
                )


def _scrub_memory(filt: PrivacyFilter, report: ScrubReport) -> None:
    mem = paths.memory_dir()
    if not mem.exists():
        return
    changed = 0
    for p in sorted(mem.rglob("*.md")):
        if not p.is_file():
            continue
        text = p.read_text()
        counts: Counter[str] = Counter()
        new = filt.redact_text(text, counts)
        if not counts:
            continue
        changed += 1
        report.redactions.update(counts)
        if report.applied:
            files_mod.atomic_write_text(p, new)
    report.memory_files_changed = changed
    if report.applied and changed:
        with fts.cursor() as conn:
            entries_mod.rebuild_index(conn)
            index_md.rebuild(conn)


def _purge_replaced_text() -> None:
    """Remove replaced text from the database file, not only from search results.

    An update or delete leaves the old text in the full-text index segments and in
    free pages of ``index.db``. Merging the index segments drops the deleted terms,
    VACUUM rewrites the file without free pages, and the checkpoint empties the
    write-ahead log.
    """
    with fts.cursor() as conn:
        conn.execute("INSERT INTO captures_fts(captures_fts) VALUES('optimize')")
        conn.execute("INSERT INTO entries(entries) VALUES('optimize')")
        conn.execute("VACUUM")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def run(filt: PrivacyFilter, *, apply: bool) -> ScrubReport:
    report = ScrubReport(applied=apply)
    _scrub_captures(filt, report)
    _scrub_timeline(filt, report)
    _scrub_memory(filt, report)
    if apply and report.changed_anything:
        _purge_replaced_text()
    return report
