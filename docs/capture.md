# Capture

Capture is the only layer that touches the outside world. It produces one JSON file per observation into `~/.openchronicle/capture-buffer/`; nothing above it ever talks to macOS directly.

## Two signal sources

**`mac-ax-watcher`** (primary, event-driven). A vendored Swift binary that subscribes to AX notifications across all running apps: window focus, value changes (typing), title changes, app activation. It emits one JSON object per event on stdout. The Python side reads that stream line-by-line in `capture/watcher.py` → `capture/event_dispatcher.py`.

**Heartbeat timer** (fallback). Every `heartbeat_minutes` (default 10), the scheduler fires a capture even if no event arrived — so long idle periods leave a trail. Set `heartbeat_minutes = 0` to disable entirely (watcher-only); values `>0` are clamped to a 60-second floor.

Both funnel into `capture_once` in `capture/scheduler.py`, which runs:

1. `ax_capture.capture_frontmost(focused_window_only=True)` — one-shot invocation of `mac-ax-helper` for the current window, pruned to `ax_depth` layers.
2. `s1_parser.enrich()` — extracts `focused_element`, `visible_text`, and `url` from the AX tree (see [S1 fields](#s1-fields) below).
3. `screenshot.grab()` — unless `include_screenshot = false`.
4. `window_meta.active_window()` — app name, title, bundle_id via `NSRunningApplication`.
5. Write `{iso8601_safe}.json` to the buffer.

The filename is ISO-8601 with `:` → `-` and `+` → `p` / `-` → `m` for the TZ offset. Example: `2026-04-21T17-07-32p08-00.json`.

The same capture scheduler also invokes `SessionManager.on_event` (wired as a `pre_capture_hook` in `daemon.py`), so the session cutter sees every capture-worthy event without a separate subscription path.

## Debounce / dedup / gap

Four time-based knobs throttle the event firehose (`capture/event_dispatcher.py`):

| Knob | Default | What it does |
|---|---|---|
| `debounce_seconds` | 3.0 | `AXValueChanged` events within this window collapse — only the last triggers a capture. Prevents one-capture-per-keystroke during typing. |
| `dedup_interval_seconds` | 1.0 | Same `(event_type, app)` pair within this window is dropped outright. |
| `min_capture_gap_seconds` | 2.0 | Hard floor between consecutive `capture_once` calls, regardless of event reason. |
| `same_window_dedup_seconds` | 5.0 | Non-focus-change events in the same `(bundle_id, title)` pair collapse within this window. Focus changes always bypass it. |

Tune these if you see `capture.log` flooded; the defaults produce a few hundred captures per work-day, comfortably under the buffer retention.

### Content dedup (no time window)

On top of the time-based knobs, the scheduler compares each built capture against the previous one by a content fingerprint (`hash(bundle + title + focused_element.value + visible_text + url)`, in `capture/scheduler.py`). If the fingerprint matches, the capture is **not** written and the session manager's `pre_capture_hook` is **not** fired.

This catches the case the time knobs can't: a screen that doesn't change (lock screen overnight, a paused video, an idle IDE) keeps generating AX events with the same content indefinitely. Without content-dedup those would both fill the buffer and keep the current session from ever idling out. Timestamps, triggers, and screenshots are excluded from the fingerprint so only meaningful changes count.

## AX depth — the #1 footgun

AX Trees for native Cocoa apps are shallow (5–15 layers). Electron apps (Claude Desktop, VS Code, Slack, Notion) nest user content 20–60 layers deep under chrome.

**Default `ax_depth = 100`** was chosen after diagnosing silent capture misses: a 90-second Claude Desktop conversation about an interview at 18:00 was producing captures where "18:00" appeared at character 5639 of the tree — past any reasonable prune limit. At depth 8, the tree contained only window chrome and sidebar headers; at depth 100, the full conversation was there.

If you're running on limited hardware and only care about native apps, lowering to 30 is safe. Don't go below 20.

Diagnostic:

```bash
./resources/mac-ax-helper --app-name Claude --depth 30 --raw | wc -c
# vs.
./resources/mac-ax-helper --app-name Claude --depth 100 --raw | wc -c
```

A 10×+ ratio means there's content past depth 30 you'd miss.

## What's in a capture file

```json
{
  "timestamp": "2026-04-21T17:07:32+08:00",
  "schema_version": 2,
  "trigger": { "event_type": "window_focus_changed", "app": "Claude", ... },
  "window_meta": {
    "app_name": "Claude",
    "bundle_id": "com.anthropic.claudefordesktop",
    "title": "New conversation — Claude"
  },
  "focused_element": {
    "role": "AXTextArea",
    "title": "Message composer",
    "value": "I have an interview at 18:00",
    "is_editable": true,
    "value_length": 30
  },
  "visible_text": "### New conversation — Claude\n...",
  "url": null,
  "ax_tree": { ... pruned tree with roles, titles, values ... },
  "ax_metadata": { ... },
  "screenshot": {
    "image_base64": "iVBORw0KGgoAAAANS...",
    "mime_type": "image/jpeg",
    "width": 1920,
    "height": 1200
  }
}
```

`trigger` is `{"event_type": "heartbeat"}` for timer captures and `{"event_type": "manual"}` for `capture-once`. Screenshot is omitted entirely when `include_screenshot = false`.

Secure fields (password inputs) are replaced with `"[REDACTED]"` at the helper level — the Python side never sees them.

## S1 fields

Ported from Einsia-Partner's `s1_collector`. These are what downstream LLM stages consume — the raw `ax_tree` is kept only for future vision-model support and debugging.

- **`focused_element`** — `{role, title, value, is_editable, value_length}` for the currently focused AX element. This is the user's cursor context: what they're typing into, which sidebar row is selected, etc.
- **`visible_text`** — a length-capped markdown rendering of the AX tree (up to ~10 k chars). What the user is currently reading on screen.
- **`url`** — regex-extracted from `visible_text` when present; `null` otherwise.

Screenshots live in the capture JSON but are **not** passed to the timeline / reducer / classifier prompts. They exist for future vision-model paths and for debugging.

## Buffer hygiene — tiered retention

Captures are pruned by the timeline tick, not the writer. After each timeline scan, `capture_scheduler.cleanup_buffer` applies three passes (oldest-safe-first), all gated on "this file has already been absorbed by a closed timeline block" so un-absorbed trailing captures are never touched:

| Pass | Condition | Action |
|---|---|---|
| **Delete** | mtime older than `buffer_retention_hours` (default **168** = 7 days) | Whole JSON removed |
| **Strip screenshot** | mtime older than `screenshot_retention_hours` (default **24**) | Rewrite JSON without `screenshot` field; sets `screenshot_stripped: true`. The AX tree, `visible_text`, `focused_element`, and `url` stay |
| **Evict by size** | Total buffer > `buffer_max_mb` (default **2000**, i.e. 2 GB; `0` disables) | Delete oldest absorbed files until under the cap |

Why tiered: the screenshot base64 is ~77% of each capture's bytes but nothing downstream consumes it today (it's kept for future vision stages + debugging). Stripping it at 24h drops each stale capture to ~20% of its original size, which is what makes a 7-day window affordable. Typical steady-state footprint is in the 100s of MB.

To wipe manually:

```bash
openchronicle clean captures
```

## Search index — `captures_fts`

Every successful capture write is also indexed into an FTS5 virtual table (`captures_fts`, backed by a `captures` content table — see `src/openchronicle/store/fts.py`). This is what powers the MCP `search_captures` and `current_context` tools, which let LLM clients reach the raw screen content directly without having to scan JSON files on disk.

**Lifecycle.**

| Event | Effect on index |
|---|---|
| `_write_capture` (write-through) | Upsert one row into `captures` (`INSERT OR REPLACE` on the file stem). Triggers keep `captures_fts` in sync. |
| `cleanup_buffer` time-based delete | Each removed JSON file → `delete_capture(stem)` → trigger drops the FTS row. |
| `cleanup_buffer` size-based eviction | Same — each evicted file is also removed from FTS. |
| Screenshot strip | **Untouched.** Strip only removes the base64 image; the indexed text (`visible_text`, `focused_value`, `window_title`, `app_name`, `url`) is unchanged. |
| `openchronicle rebuild-captures-index` | Backfill from `~/.openchronicle/capture-buffer/*.json`. Idempotent (`INSERT OR REPLACE`). Run once after upgrading onto a populated buffer, or any time the index drifts. |

**Indexed columns.** Only the searchable text is in FTS: `app_name`, `window_title`, `focused_value`, `visible_text`, `url`. Filterable metadata (timestamp, bundle_id, focused_role) lives on the `captures` table for `WHERE`-clause filtering. Screenshots are deliberately not duplicated — the JSON file on disk stays the authoritative copy of the raw image bytes.

**Tokenizer.** `unicode61 remove_diacritics 2` — case-insensitive, accent-folded, Unicode-aware. Same setup as the compressed-memory `entries` index.

If `captures_fts` falls out of sync (e.g. capture worker crashed mid-write, or the daemon was killed during cleanup), the index is recoverable in one shot:

```bash
openchronicle rebuild-captures-index
```

## Privacy filter

Every capture passes through a filter before it is written, so sensitive text never reaches the buffer file, the search index, the LLM prompts or the memory files. The filter is configured in `[capture.privacy]` (see [config](config.md#captureprivacy)) and has two layers.

**Skip rules** drop the whole capture. The scheduler checks the window's bundle ID, app name and title right after reading the window identity, before the AX tree is read and before any screenshot is taken. It checks again after parsing, this time including the page URL. A skipped capture leaves nothing behind except a log line that names the rule, never the matched value. By default, password managers (1Password, Bitwarden, Keychain Access, Passwords, KeePassXC, LastPass, Dashlane), private browsing windows (a title containing "incognito", "private browsing" or "inprivate") and the AutoFill settings (Safari's AutoFill pane and the AutoFill & Passwords pane of System Settings) are skipped.

**Folder and site rules** also run before the screen is read, and only when `skip_paths` or `skip_domains` (or `skip_url_patterns`) is set:

1. For any app, the scheduler reads the file the front window has open, which the app reports through accessibility. Preview and TextEdit report the open document, and Ghostty reports the current directory. The capture is skipped when that file is in a `skip_paths` folder.
2. When Finder is in front, the scheduler asks Finder which folder its front window shows. The capture is skipped when that folder is a `skip_paths` folder or one inside it.
3. When a browser that OpenChronicle can ask is in front, the scheduler runs that browser's script to read the address of the front tab, and checks it against `skip_domains` and `skip_url_patterns`. Safari and Chrome are built in, and `browsers` in `[capture.privacy]` adds others (see [config](config.md#captureprivacy)). A script can print several addresses, one per line, for a browser that cannot say which of its windows is in front; the capture is skipped when any of them matches.

Asking Finder or a browser uses AppleScript or JavaScript for Automation, so macOS asks once whether OpenChronicle may control that app. When the answer cannot be read (permission refused, or the app does not respond within 5 seconds), the capture is skipped, because a rule might have matched, and `capture.log` gets one warning per app that explains how to allow it in System Settings > Privacy & Security > Automation.

**Redaction** replaces text that looks like a secret with `[REDACTED:<kind>]` in every string of the capture that is kept: the window title, the focused element, `visible_text`, the URL and the whole `ax_tree`. The built-in kinds are `card` (13 to 19 digits that pass the Luhn check), `aws_access_key`, `github_token`, `slack_token`, `api_key` (`sk-...`), `jwt`, `bearer_token`, `private_key`, `secret_assignment` (a value after `password=`, `token:`, `OPENAI_API_KEY=`, `client_secret:` and similar, with the name kept) and `email`. All are on by default except `email`. A capture that needed redaction gets a `privacy.redacted` field with the count per kind, and its screenshot is removed because an image cannot be checked for text.

Skipped apps are also removed from the `apps` list of the AX tree when they are open but not in front.

### Limits

Redaction finds text with a fixed shape. It cannot find a name, an address or a medical detail written in a sentence; use skip rules for the apps and sites where those appear. The filter only sees what is on screen as text, so it does not read text inside an image. Log files are not filtered, except that a skipped capture never logs its window title.

A Finder window that shows no folder (Recents, AirDrop, a search) cannot be matched to a `skip_paths` folder, and neither can an Open or Save dialog inside another app. A browser without a script is checked only after parsing, from the address bar text in the AX tree, so a browser that keeps its address bar out of the AX tree needs a script for `skip_domains` and `skip_url_patterns` to apply to it.

### Cleaning data that was recorded earlier

`openchronicle scrub` applies the same rules to what is already stored: the capture buffer and its search index, the timeline blocks and the memory files. Captures that match a skip rule are deleted, and matching text elsewhere is masked. Captures do not record the folder that Finder showed, so `skip_paths` cannot find older Finder captures, and `skip_domains` finds only captures that recorded a URL, which a browser that keeps its address bar out of the AX tree never does. It is a dry run unless you pass `--apply`, and it asks for confirmation before changing anything. Rewritten captures keep their file age, so buffer retention is not restarted. After the changes, `index.db` is rewritten so the replaced text is gone from the database file and not only from search results. `--apply` refuses to run while the daemon is running, because the daemon writes the same files; stop it first with `openchronicle stop`. Each file is replaced in one step, so an interrupted scrub never leaves a half-written file.

```bash
openchronicle scrub            # report what would change
openchronicle scrub --apply    # change it
```

## Pause

```bash
openchronicle pause
```

Drops a `~/.openchronicle/.paused` sentinel. The watcher keeps streaming but `capture_once` short-circuits on sentinel presence. `resume` removes the sentinel.

## Smoke test

```bash
openchronicle capture-once
```

Writes one capture immediately, prints its path. Good for confirming Accessibility permission is granted and the helper compiled correctly.
