# Troubleshooting

Work from symptoms to cause. Each section links to the relevant log file under `~/.openchronicle/logs/`.

## Daemon won't start

Symptom: `openchronicle start` returns `Already running (pid N)` but the process is dead.

Check:

```bash
ps -p $(cat ~/.openchronicle/.pid) || rm ~/.openchronicle/.pid
openchronicle start
```

A stale PID file is the typical cause; `stop` removes it cleanly, crashes don't.

Symptom: foreground start immediately exits without error.

```bash
openchronicle start --foreground
```

Read the console output. Common culprits:

- `OSError: [Errno 48] Address already in use` → another process holds port 8742. `lsof -i :8742` to find it.
- Missing `OPENAI_API_KEY` → set it or put `api_key = "..."` in `[models.default]`.
- `mac-ax-helper` / `mac-ax-watcher` binary missing → run `bash resources/build-mac-ax-helper.sh && bash resources/build-mac-ax-watcher.sh`.

## Captures are empty / tree has no content

Start with `openchronicle status`. The **Accessibility** row reads `ok` when a recent capture carried an AX tree, and turns red when the last five captures in a row did not. A blind daemon still writes captures on schedule and still reports a recent `Last Capture`, so this row is the only status field that catches a lost grant.

```bash
openchronicle status
grep 'ax=False' ~/.openchronicle/logs/capture.log | tail
```

Most common cause: **Accessibility permission not granted** to whatever launched the daemon.

Two more `status` rows show whether the grant can reach the daemon. **Launched by** reads `OpenChronicle.app` when the daemon runs under the agent, and turns red when something else started it, such as `openchronicle start` typed in a terminal without the grant or launchd running Python directly. **AX watcher** turns red when event-driven capture is on but the daemon has no `mac-ax-watcher` child. The watcher gives up for good when it is refused Accessibility at start, and from then on only heartbeat captures land (one every `heartbeat_minutes`), which open no sessions and so write no event-daily entries. Health then reads `degraded (AX watcher not running, heartbeat captures only)`. Restart the daemon through its LaunchAgent to fix both: `launchctl kickstart -k gui/$(id -u)/io.openchronicle.daemon`.

Do not diagnose this with `capture-once` run from a terminal. macOS attributes Accessibility to the process tree's *responsible process*, which children inherit, so a `capture-once` you type yourself borrows your terminal's grant and reports `ax=True` even while the background daemon is completely blind. It proves the helper works, not that the daemon can see.

Grant the permission to whatever sits at the top of the daemon's process tree:

| How you run it | Grant this |
| --- | --- |
| `openchronicle start` from a terminal | your terminal app (Terminal, iTerm2, Ghostty, VS Code…) |
| At login, via a LaunchAgent | `~/.openchronicle/OpenChronicle.app` |

**Never grant Python itself.** A framework Python re-execs into `<prefix>/<version>/…/Resources/Python.app/Contents/MacOS/Python`, which is ad-hoc signed, so macOS pins the grant to both a versioned path and a cdhash. Any interpreter upgrade, including one Homebrew performs as an unrelated dependency bump, silently voids it. `OpenChronicle.app` exists precisely to hold the grant somewhere stable; see [Running at login](#running-at-login).

After granting, restart the daemon. It stops retrying the AX watcher once it sees a denial (`watcher won't restart` in `capture.log`), so a restart is required rather than optional.

Second most common cause: **`ax_depth` too shallow for Electron apps.** See [capture.md](capture.md#ax-depth-the-1-footgun).

## Running at login

`install.sh` builds `~/.openchronicle/OpenChronicle.app`, a menu bar app that runs `openchronicle start --foreground` as its child. The app stays at the top of the process tree, so the whole tree inherits its grant, and Python underneath can be upgraded freely.

Point a LaunchAgent at it, in `~/Library/LaunchAgents/io.openchronicle.daemon.plist`, so it opens at login:

```xml
<key>ProgramArguments</key>
<array>
    <string>/Users/YOU/.openchronicle/OpenChronicle.app/Contents/MacOS/openchronicle-agent</string>
</array>
<key>RunAtLoad</key>
<true/>
<key>KeepAlive</key>
<false/>
```

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/io.openchronicle.daemon.plist
launchctl kickstart -k gui/$(id -u)/io.openchronicle.daemon
```

Then add `~/.openchronicle/OpenChronicle.app` under Accessibility (use ⌘⇧G in the file picker to reach the hidden folder), and Screen Recording too if you capture screenshots. The app also asks once whether OpenChronicle may send notifications.

macOS pins the grant to the app's code signature. Build with `CODESIGN_IDENTITY` set to a signing certificate (an Apple Development certificate works) and the grant follows the certificate, so later rebuilds keep it. Built ad hoc, the grant is pinned to that exact binary and every rebuild revokes it; `build-openchronicle-agent.sh` skips the build when the app is newer than its sources, so a plain reinstall is safe, and `FORCE=1` rebuilds anyway. After a rebuild that changes the signature, re-add the app under Accessibility.

macOS also records the LaunchAgent as a background item tied to the signature it had when first loaded. After the app's signing identity changes (from ad hoc to a certificate, or to another team), launchd kills the app at launch: `launchctl print gui/$(id -u)/io.openchronicle.daemon` shows `last exit reason = OS_REASON_CODESIGNING`, and the crash report names a `Launch Constraint Violation`. Reload the LaunchAgent so macOS records the new signature:

```bash
launchctl bootout gui/$(id -u)/io.openchronicle.daemon
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/io.openchronicle.daemon.plist
```

### The menu bar icon

The app shows a book-stack icon in the menu bar: plain while capture is healthy, outlined and dimmed while the daemon is stopped, with an orange dot for a warning (stale or paused capture, a model that did not answer) and a red dot for a fault (no AX watcher, no accessibility data, a daemon not started by `OpenChronicle.app`, or a daemon that exited with an error).

Its menu lists the daemon, launcher, AX watcher, last capture and accessibility state, refreshed every 15 seconds from `openchronicle status --json --no-ping`, which makes no model calls. Opening the menu checks the models with `openchronicle status --json`, at most once every 5 minutes, and the menu shows when the last check ran. Each check sends one tiny request per distinct model, so a paid gateway is charged for a few tokens per check.

On launch the app starts the daemon, unless a daemon is already running. **Start** starts it as the app's child. **Stop** sends it SIGTERM and waits up to 90 seconds for it to exit, because a daemon finishing an LLM call can take a while; a daemon that something else started is stopped with `openchronicle stop`. **Restart** does both in turn, which is also how to move a daemon started elsewhere under the app's grant. **Quit OpenChronicle** stops the daemon and closes the app, as do `launchctl stop` and logging out. Only one copy runs at a time: a second launch finds `OpenChronicle.lock` held and exits.

## No event-daily entries appearing

Entries land in `~/.openchronicle/memory/event-YYYY-MM-DD.md` at session boundaries. Silence usually means one of three things.

### 1. No sessions are closing

Check `session.log`:

```bash
tail -30 ~/.openchronicle/logs/session.log
```

If there's a single `session started` line but no `session ended`, the cutter thinks you're still in one session. Normal during continuous work. Force a boundary for debugging by pausing briefly (`openchronicle pause`, wait > `session.gap_minutes`, `resume`).

### 2. Timeline is empty for the session's window

Check `timeline.log`:

```bash
tail -30 ~/.openchronicle/logs/timeline.log
```

If you see window scans but no production, it's usually one of:

- **No captures in the window.** The timeline skips empty windows. Confirm captures exist: `ls ~/.openchronicle/capture-buffer/ | wc -l`.
- **LLM call failing.** Look for `timeline aggregator failed`. Check `[models.timeline]` config.

The reducer handles empty timelines gracefully — it marks the session `reduced` with no entry. If *all* your sessions end up with empty timelines, the aggregator is the root cause.

### 3. Reducer is failing

Check `writer.log`:

```bash
tail -50 ~/.openchronicle/logs/writer.log
```

Look for `reducer failed (retry N/5)` lines, each with the time of the next attempt, and `retrying reduce (attempt N/5)` when the daemon's retry tick picks the session up again. After 5 failed attempts the reducer writes a heuristic entry tagged `heuristic` and marks the session `reduced` — you should *never* see a permanently-stuck session.

Force a catch-up pass:

```bash
openchronicle writer run
```

This runs the same code path the daily 23:55 cron uses.

## Classifier never writes durable facts

This is often correct behavior — the classifier's default action is an empty commit. It should only write when it sees a fact that would still matter in six months.

Signs it's misbehaving rather than doing its job:

- `classifier ended without commit at iter N` in `writer.log` — the model bailed without calling `commit`. Usually means the stage model is too weak to follow the tool-call protocol. Try a stronger `[models.classifier]`.
- `forbidden: classifier cannot write to event-*` — the classifier tried to write back to an event-daily file. This is always rejected. If every session triggers it, the classifier prompt isn't landing; check that `classifier.md` exists under `src/openchronicle/prompts/`.
- Classifier writes duplicates every session — the stage model is skipping its `search_memory` dedup check. Upgrade the model, don't add code.

## Timeline blocks not appearing

Check `timeline.log`:

```bash
tail -30 ~/.openchronicle/logs/timeline.log
```

If you see window scans but no production, the aggregator window is empty. The fallback heuristic still produces *something*, so total silence means the tick itself isn't firing.

Force a scan:

```bash
openchronicle timeline tick
openchronicle timeline list -n 5
```

## MCP client can't connect

Symptom: Claude Code / Cursor reports the server unreachable.

1. Is the daemon running?

   ```bash
   openchronicle status
   curl -s http://127.0.0.1:8742/mcp -XPOST -H 'Content-Type: application/json' -d '{}' | head -5
   ```

2. Is `mcp.auto_start = true` and `mcp.transport` ∈ {`sse`, `streamable-http`}?

   ```bash
   openchronicle config | grep -A3 '\[mcp\]'
   ```

3. Did `install claude-code` actually add the entry?

   ```bash
   claude mcp list | grep openchronicle
   ```

If `mcp.auto_start = false`, the daemon intentionally won't host a server; use stdio instead.

## ChatGPT Desktop can't see the server

Symptom: you pasted `http://127.0.0.1:8742/mcp` into ChatGPT's Create Connector dialog and got "could not reach server" or "invalid URL."

ChatGPT's MCP client runs in OpenAI's cloud, not on your Mac — **localhost is unreachable from its side**. You need a public HTTPS URL via a tunnel (ngrok / Cloudflare Tunnel). See [mcp.md → ChatGPT Desktop](mcp.md#chatgpt-desktop) for the full setup, including the data-egress trade-offs. No amount of local config can make this work directly; the tunnel is mandatory. If you want a ChatGPT-style client that speaks to the local endpoint, Codex CLI works natively.

## MCP client connects but doesn't use the memory

Symptom: Claude Code / Cursor / ChatGPT is attached, but when you ask *"when is my interview?"* it says "I don't know" instead of calling `search` or `list_memories`.

Two levers:

1. **Restart the client.** MCP `instructions` and tool descriptions are only re-read on reconnect. After updating OpenChronicle, restart the client session.
2. **Nudge once.** Tell the client explicitly: *"check openchronicle for my interview time."* A single prompt usually anchors subsequent turns.

## MCP client answers from compressed memory without drilling into raw captures

Symptom: ask *"what code did I write in main.py at 14:30?"* and the agent paraphrases from the event-daily sub_task (`"edited main.py"`) instead of reading the actual code.

Cause: the agent isn't reaching for the raw-capture layer. Either it stopped at `search` / `read_memory` (compressed), or its session pre-dates the drill-down surface.

Fixes:

1. **Check the reducer is emitting breadcrumbs.** Every sub_task should end with ` — raw: read_recent_capture(at="HH:MM", app_name="…")`. Open today's `event-YYYY-MM-DD.md` and verify. If a line has no breadcrumb, the reducer's output didn't match the canonical `[HH:MM-HH:MM, <app>]` prefix — check `logs/writer.log` for the reduced entry text.
2. **Try `search_captures` directly.** Ask the agent *"search captures for <keyword>"* or *"what's in current_context"*. If those work, the FTS index is healthy and the issue is tool-selection, not retrieval.
3. **Rebuild the captures index if it's empty or out of date.** Run `openchronicle rebuild-captures-index`. Compare `SELECT COUNT(*) FROM captures` against `ls ~/.openchronicle/capture-buffer | wc -l` — they should match modulo one active capture.
4. **Restart the client** after updating OpenChronicle — server-level `instructions` (which teach the two-layer model) are only read on reconnect.

## Long session got chopped in half

Symptom: a real 3-hour focused-work session produced two event-daily entries with a mid-session boundary.

Cause: `session.max_session_hours` (default 2) force-cut it. Raise to 4 in `[session]` if this is routine for you. Keep it finite — a runaway session is worse than a clean split.

## Session cuts every few minutes during real work

Symptom: event-daily has many short entries for what was clearly one focused stretch.

Two likely causes:

1. **`session.soft_cut_minutes` too aggressive.** You're single-apping for >3 min (say, a long read in the browser). Raise to 5–10.
2. **`session.gap_minutes` too short.** Idle stretches during thinking are ending sessions. Raise to 8–10.

The frequent-switching exception (≥2 distinct apps in the last 2 min) already defuses the soft cut for multi-app work — if you're still seeing cuts, one of the above two is the knob.

## High CPU / disk from capture

Symptom: laptop fan spinning during capture activity.

Tuning levers, in order:

1. `same_window_dedup_seconds = 15.0` (up from 5.0) — cuts re-capture rate during long typing in a single document.
2. `debounce_seconds = 5.0` (up from 3.0) — batches more keystroke events.
3. `min_capture_gap_seconds = 5.0` — hard-limits capture rate.
4. `include_screenshot = false` — screenshots are the heaviest single cost per capture.
5. `ax_depth = 50` — if you don't need deep Electron content.

Restart the daemon after any `[capture]` change.

## FTS search returns nothing but files exist

Cause: the index drifted from disk (manual edits without `rebuild-index`, power loss mid-write, bug).

Fix:

```bash
openchronicle rebuild-index
```

Rewrites `entries`, `files`, and `entries_fts` from the Markdown on disk. Idempotent.

## Resetting

Start from scratch without reinstalling:

```bash
openchronicle stop
openchronicle clean all -y        # keeps config.toml
openchronicle start
```

Full nuke including config:

```bash
openchronicle stop
rm -rf ~/.openchronicle ~/.config/openchronicle
openchronicle start                # recreates config.toml with defaults
```

## Getting more signal

```bash
tail -F ~/.openchronicle/logs/*.log
```

All sinks in one terminal. When in doubt, run `start --foreground` and keep this tail open in another pane.
