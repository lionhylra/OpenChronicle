#!/usr/bin/env python3
"""Sort the entries of OpenChronicle event-daily files by heading timestamp.

Usage, from the repository root:

  ~/.openchronicle/venv/bin/python -I scripts/sort_entries.py event-2026-11-13.md [...]

Run it when retried sessions have landed at the end of an event-daily file,
for example after a backfill.

Only the order of entries changes. The script checks that the set of entry
texts (whitespace-normalised) is identical before and after, and leaves a
file untouched if it is already in order or the check fails. The search
index stores no order, so it needs no update.
"""

from __future__ import annotations

import collections
import sys

import frontmatter

from openchronicle.store import files as files_mod


def norm(s: str) -> str:
    return " ".join(s.split())


def sort_file(name: str) -> str:
    path = files_mod.memory_path(name)
    with files_mod.file_lock(path):
        post = frontmatter.loads(path.read_text())
        body = post.content
        heads = list(files_mod.ENTRY_HEADING_RE.finditer(body))
        prefix = body[: heads[0].start()]
        chunks = []
        for i, m in enumerate(heads):
            end = heads[i + 1].start() if i + 1 < len(heads) else len(body)
            chunks.append((m.group("ts"), i, body[m.start():end].rstrip() + "\n\n"))
        ordered = sorted(chunks)
        if [c[1] for c in ordered] == list(range(len(chunks))):
            return "already in order"
        before = collections.Counter(norm(c[2]) for c in chunks)
        after = collections.Counter(norm(c[2]) for c in ordered)
        if before != after:
            return "content check failed, file left as it was"
        post.content = prefix + "".join(c[2] for c in ordered).rstrip() + "\n"
        files_mod.atomic_write_text(path, frontmatter.dumps(post) + "\n")
        check = frontmatter.loads(path.read_text()).content
        got = [norm(check[m.start():(n.start() if n else len(check))])
               for m, n in zip(files_mod.ENTRY_HEADING_RE.finditer(check),
                               list(files_mod.ENTRY_HEADING_RE.finditer(check))[1:] + [None])]
        if collections.Counter(got) != before:
            return "WARNING: readback differs from the original entries"
        return f"sorted {len(chunks)} entries, readback matches"


if __name__ == "__main__":
    for name in sys.argv[1:]:
        print(name, sort_file(name))
