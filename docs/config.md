# Configuration

Runtime config lives at `~/.config/openchronicle/config.toml`, or `$XDG_CONFIG_HOME/openchronicle/config.toml` when `XDG_CONFIG_HOME` is set. It's created there with sensible defaults the first time you run `openchronicle status`. The config is kept apart from the data folder (`~/.openchronicle`), so it can live in a dotfiles repository without the captures and memory files. When that file does not exist and `~/.openchronicle/config.toml` does, OpenChronicle reads `~/.openchronicle/config.toml` instead; move that file to `~/.config/openchronicle/` to keep the config apart from the data. With `OPENCHRONICLE_ROOT` set, the config is `$OPENCHRONICLE_ROOT/config.toml`.

View the resolved config any time with:

```bash
openchronicle config
```

## `[models.*]` — LLM per stage

Every LLM stage goes through [litellm](https://github.com/BerriAI/litellm), so anything litellm speaks will work: OpenAI, Anthropic, Azure, Bedrock, Gemini, Mistral, Ollama, DeepSeek, any OpenAI-compatible gateway…

```toml
[models.default]
model = "gpt-5.4-nano"
api_key_env = "OPENAI_API_KEY"
# base_url = "https://your-gateway/v1"
# api_key  = "sk-..."        # overrides api_key_env if set
# max_tokens = 16384         # output cap per call; unset = provider/gateway default
# extra_headers = {"X-Custom-Header" = "value"}   # forwarded to every call
# extra_params = {think = false}                  # extra litellm.completion kwargs

[models.timeline]     # short-window normalizer — runs constantly, keep cheap but not weak
# inherits from default

[models.reducer]      # session → event-daily entry
# Consider a stronger model:
# model = "claude-haiku-4-5"
# api_key_env = "ANTHROPIC_API_KEY"

[models.classifier]   # durable-fact extraction via tool calls
# Accuracy-sensitive; a weak model here poisons dedup.

[models.compact]      # file compaction — accuracy matters
# e.g. same as classifier
```

Each stage section **inherits every field** from `[models.default]` and overrides only what it sets. If you want a single model everywhere, set `[models.default]` and leave the rest empty. `extra_headers` and `extra_params` are inherited as whole tables: a stage that sets one replaces the default's table rather than merging into it, so `extra_headers = {}` clears an inherited gateway header.

Stage → purpose:

| Stage | Runs | What it does |
|---|---|---|
| `timeline` | every 60s while captures exist | Normalizes a short (default 1-min) capture window into a list of activity records with authored text preserved verbatim. |
| `reducer` | on session end, on retry after a failure, and in the daily safety net | Turns a session's timeline blocks into one event-daily entry with time-ranged sub_tasks. |
| `classifier` | after each successful reducer run | Reads the just-written entry + context, extracts durable facts into user-/project-/tool-/topic-/person-/org- files via a tool-call loop. |
| `compact` | after commits that flag files | Rewrites a fat file; rejects if >5% noun-phrase loss. |

### API key (`api_key`, `api_key_env`)

Each call resolves its key in this order: `api_key` if set, then the environment variable named by `api_key_env`, then on macOS the login keychain item whose service name is that same variable name and whose account is your user name (the item `security add-generic-password -a "$USER" -s OPENAI_API_KEY -w` creates). Set `api_key_env = ""` to send no key, as a local Ollama model needs.

The keychain fallback matters when the daemon runs from a LaunchAgent: launchd does not load your shell profile, so variables exported there never reach the daemon. Keeping the key in the keychain under the variable's name gives the shell and the daemon one copy of it, and keeps it out of `config.toml`. The daemon reads the keychain once per process, so after changing the keychain value, restart the daemon.

### Output cap (`max_tokens`)

`max_tokens` caps the output tokens of each LLM call in a stage. Like every other field it inherits from `[models.default]`, and a stage section can override it. When it is unset (or 0), OpenChronicle sends no cap and the provider or gateway default applies. That default can be smaller than a stage needs: Claude on Bedrock through an OpenAI-compatible gateway such as Portkey defaults to 4096 output tokens.

A reply that hits the cap stops mid-output with `finish_reason` `"length"`. The JSON stages then log a parse error: `timeline` falls back to its heuristic entries, and a terminal `reducer` call marks the session `failed` and retries it on its backoff (see [writer.md](writer.md#retry--heuristic-fallback)), where the same session is likely to hit the cap again.

Size the cap per stage from its largest output:

| Stage | Output size driver |
|---|---|
| `timeline` | Verbatim authored text from busy one-minute windows. |
| `reducer` | Verbatim-heavy sub_tasks for a whole session or flush window. |
| `classifier` | One tool-call turn, usually short. |
| `compact` | The whole rewritten file, so it scales with `writer.soft_limit_tokens`. |

```toml
[models.reducer]
max_tokens = 16384
```

The cap is a ceiling, not a target. Calls that finish under it cost the same as before; only calls that would have been cut off run longer.

### Fully local with Ollama

OpenChronicle has no hard dependency on a cloud provider — any model litellm can reach works, including a local [Ollama](https://ollama.com/) server. Minimum config:

```toml
[models.default]
model = "ollama/llama3.1:8b"            # any model you've pulled; prefix with ollama/ or ollama_chat/
base_url = "http://localhost:11434"
api_key_env = ""                        # leave blank — Ollama needs no key
```

Tiered assignment is usually worth the trouble — timeline fires every minute, classifier is accuracy-sensitive:

```toml
[models.timeline]
model = "ollama/qwen2.5:7b"             # cheap-but-not-weak; runs constantly

[models.reducer]
model = "ollama/qwen2.5:14b"            # compresses a whole session — precision matters

[models.classifier]
model = "ollama/qwen2.5:14b"            # tool-calling; weak models here poison dedup

[models.compact]
model = "ollama/qwen2.5:14b"            # match classifier or stronger
```

Things to check before trusting a local setup:

- **Tool-calling support is required for the classifier.** It drives `append` / `create` / `supersede` through a function-call loop. `qwen2.5`, `llama3.1`, `mistral-nemo` and `command-r` all work; small Llama-3.2 and Phi variants are unreliable.
- **JSON mode is required for `timeline` and `reducer`.** They pass `response_format={"type":"json_object"}`, which litellm forwards to Ollama as `format: "json"`. If the model ignores it and returns prose, both stages will log parse errors — pick a bigger model.
- **Context window.** Timeline blocks are 1-min, reducer flushes consume ~5 blocks, a 2-hour session can stack ~24 blocks. Set Ollama's `num_ctx` to ≥ 16 k for `timeline`, ≥ 32 k for `reducer` / `classifier`. Tiny defaults (2–4 k) will silently truncate.
- **Leave `api_key_env` empty.** If you keep the default `"OPENAI_API_KEY"` and don't have one exported, litellm complains even though Ollama wouldn't use it.
- **Turn off thinking on thinking models.** Qwen3-family models think before answering by default, which can multiply a call's output tokens and its time. `extra_params = { think = false }` passes Ollama's `think` option through litellm.
- **A stage that switches to Ollama while `[models.default]` points at a gateway** inherits the gateway's `base_url`, `api_key` and `extra_headers`. Set `base_url` to the Ollama server, `api_key = ""`, `api_key_env = ""` and `extra_headers = {}` in that stage.
- **Speed.** The timeline stage gets one call per active minute, so a call has to finish well inside a minute or the timeline falls behind. Time a few real prompts before switching; prompt processing, not output, is usually the bulk of a local call.

### Fallback model (`fallback`)

A model can name another `[models.<name>]` section as its `fallback`. When a call to the model raises (a rejected key, a used-up budget, rate limiting, an unreachable server), the same request goes to the fallback model. A common setup keeps a gateway first and a local Ollama model second:

```toml
[models.timeline]
model = "openai/claude-haiku-4-5"   # through the gateway in [models.default]
fallback = "ollama"

[models.ollama]                     # not a stage; only used as a fallback
model = "ollama_chat/qwen2.5:14b"
base_url = "http://localhost:11434"
api_key = ""
api_key_env = ""
extra_headers = {}
extra_params = { think = false }
start_app = "Ollama"                # open the menu-bar app if its server is down
```

How it behaves:

1. A call goes to the stage's model first. If that call raises, the same request goes to the fallback, and the fallback's answer is returned.
2. After the primary fails, calls for the next 5 minutes skip it and go straight to the fallback. The first call after that tries the primary again, so a hanging gateway delays at most one call every 5 minutes, and recovery is noticed within 5 minutes.
3. If the fallback raises too, the call fails as it would without a fallback, and the stage uses its no-LLM fallback.

`start_app` names a macOS app that runs the model's server, such as the Ollama menu-bar app. When a call to the model fails because nothing accepts connections at its `base_url`, OpenChronicle runs `open -a <start_app>`, waits up to 60 seconds for the server to accept connections, and sends the same request once more. Only a refused connection opens the app: if the server accepts connections, the failure has another cause and the app is left alone. The app is opened at most once every 5 minutes, and calls from several stages at once share one start. The first call after a start also waits for the model to load. The app keeps running afterwards; Ollama unloads an idle model after a few minutes.

The fallback section inherits from `[models.default]` like a stage does, so clear any gateway settings it should not use. Only one level is followed: a fallback's own `fallback` is ignored, as is a fallback that names the primary's own route. A stage without `fallback` never falls back; `fallback = ""` turns off one inherited from the default. Each attempt is reported to `[alerts]`.

## `[capture]`

```toml
[capture]
event_driven = true                  # consume mac-ax-watcher events
heartbeat_minutes = 10               # periodic capture even when nothing happens (0 disables entirely)
debounce_seconds = 3.0               # AXValueChanged bursts collapse to one capture
min_capture_gap_seconds = 2.0        # hard floor between consecutive captures, regardless of event reason
dedup_interval_seconds = 1.0         # same-event-type dedup window
same_window_dedup_seconds = 5.0      # non-focus-change events in the same bundle+window are dropped if within this gap
buffer_retention_hours = 168         # 7 days; stale absorbed captures past this are deleted
screenshot_retention_hours = 24      # after 24h, strip screenshot (77% of bytes) but keep AX+text
buffer_max_mb = 2000                 # hard ceiling (MB); oldest absorbed files evicted first (0 disables)
include_screenshot = true
screenshot_max_width = 1920
screenshot_jpeg_quality = 80
ax_depth = 100                       # Electron apps need deep trees; 8 only reaches chrome
ax_timeout_seconds = 3
```

Tuning notes:

- **`ax_depth`.** Native Cocoa apps are fine at 20. Electron apps (Claude Desktop, VS Code, Slack, Notion) put user content past layer 20 — stay at 100 unless you're CPU-constrained.
- **`debounce_seconds`.** Lower = more captures during typing; higher = fewer near-duplicates.
- **`same_window_dedup_seconds`.** When the user types for a long time in the same document, this is the knob that decides how frequently you re-capture the same (bundle, window) pair. Focus changes always bypass this.
- **`heartbeat_minutes`.** Periodic capture as a safety net. `0` disables it completely (watcher-only). Values `>0` are clamped to a 60s floor.
- **`buffer_retention_hours`.** Whole-JSON deletion cutoff. Default 7 days lets `read_recent_capture` reach back that far — shrink to a few hours if you only care about the current work session, bump if you want longer recall.
- **`screenshot_retention_hours`.** After this many hours the screenshot field is stripped (rest of the JSON stays). Screenshots aren't used by timeline / reducer / classifier today — setting this ≪ `buffer_retention_hours` is what makes long retention cheap. `0` or very large values keep screenshots for the full window.
- **`buffer_max_mb`.** Hard ceiling in MB. When exceeded, the cleanup pass evicts oldest absorbed files until under. Set to `0` to disable (pure time-based retention).

## `[capture.privacy]`

Keeps sensitive screen content out of the buffer. How the filter works, and its limits, are in [capture](capture.md#privacy-filter). Skip patterns are shell-style globs matched case-insensitively against the whole value, so write `*bank*` rather than `bank`. Two lists are not globs: `skip_domains` holds site names, and each one also covers its subdomains, so `bank.example` covers `ib.bank.example` but not `notbank.example`. `skip_paths` holds folders, and each one also covers every folder and file inside it; `~` is expanded and links are followed.

```toml
[capture.privacy]
enabled = true
skip_bundle_ids = ["com.1password.*", "com.agilebits.onepassword*", "com.bitwarden.desktop",
                   "com.apple.keychainaccess", "com.apple.Passwords", "org.keepassxc.keepassxc",
                   "com.lastpass.*", "com.dashlane.*"]
skip_app_names = []
skip_title_patterns = ["*incognito*", "*private browsing*", "*inprivate*",
                       "AutoFill", "AutoFill & Passwords"]
skip_url_patterns = []                  # e.g. ["https://*.mybank.example/*"]
skip_domains = []                       # e.g. ["bank.example"]; subdomains are included
skip_paths = []                         # e.g. ["~/Documents/Private"]; folders inside are included
redact = ["card", "aws_access_key", "github_token", "slack_token", "api_key",
          "jwt", "bearer_token", "private_key", "secret_assignment"]   # "email" is also available
redact_patterns = []                    # extra regular expressions, shown as [REDACTED:custom]
drop_screenshot_when_redacted = true

[capture.privacy.browsers]               # extra browsers to ask for the front tab's address
"com.brave.Browser" = 'tell application id "com.brave.Browser" to return URL of active tab of front window'
```

A setting you write replaces the whole default list for that key, so copy the defaults you still want. `browsers` is the exception: it is a table keyed by bundle ID, and its entries are added to the built-in Safari and Chrome scripts. An unknown name in `redact`, an invalid regex in `redact_patterns` or an unknown `language` in `browsers` makes every capture fail, with an error in `capture.log` that names the setting. To also stop all screenshots, set `include_screenshot = false` in `[capture]`.

Each `browsers` entry is the script that prints the address of the browser's front tab, run through `osascript`. A plain string is AppleScript. For JavaScript for Automation, give a table: `"com.example.Browser" = { language = "JavaScript", script = '...' }`. The script may print several addresses, one per line, and the capture is skipped when any of them matches. An entry for `com.apple.Safari` or `com.google.Chrome` replaces the built-in script, and an empty script stops OpenChronicle from asking that browser. Browsers are asked only while `skip_domains` or `skip_url_patterns` is set.

## `[timeline]`

```toml
[timeline]
window_minutes = 1                # wall-clock aligned (:00/:01/:02/...)
cold_lookback_minutes = 30        # on first run, at most backfill this far
recent_context_blocks = 720       # ~12h of 1-min blocks; consulted by tooling
```

Timeline is always-on and acts as a **verbatim-preserving normalizer** — it de-duplicates snapshots and strips UI chrome but preserves the user's typed text, URLs, titles, and proper nouns unchanged. Real compression happens in the reducer.

`window_minutes` is effectively locked in once blocks exist — changing it later produces new-sized blocks going forward, but old blocks keep their original boundaries (they're keyed by `(start_time, end_time)`). The default 1-min size pairs with the reducer's flush tick (default 5-min) so each flush consumes ~5 blocks. A larger timeline window cuts LLM calls per hour but risks the model sliding from normalization into summarization.

## `[session]`

```toml
[session]
gap_minutes = 5                 # hard cut: idle > 5 min ends the session
soft_cut_minutes = 3            # soft cut: single unrelated app > 3 min
max_session_hours = 2           # forced cut at 2h
tick_seconds = 30               # check_cuts() interval
flush_minutes = 5               # incremental reducer tick inside an active session (min 5)
```

See [session.md](session.md) for what each rule means and how to tune it.

**Flush ticks.** While a session is still active, every `flush_minutes` the reducer wakes up and compresses any new closed timeline blocks into a partial entry in today's `event-YYYY-MM-DD.md`. This makes long sessions visible in near-real-time instead of waiting for the final cut. Minimum effective value is 5 (clamped) to keep LLM cost bounded — at the default 1-min timeline window, a 5-min flush consumes ~5 blocks. The classifier runs on its own separate cadence (see `[classifier] interval_minutes` below) and does not fire per flush.

## `[reducer]`

```toml
[reducer]
enabled = true                   # run S2 reducer on session end + daily safety net
daily_tick_hour = 23             # local-time hour for the daily safety-net tick
daily_tick_minute = 55
```

Setting `enabled = false` disables both the S2 reducer and the classifier. Sessions still close and persist to the `sessions` table, but no event-daily entries or classifier writes land — useful for capture-only debugging.

## `[classifier]`

```toml
[classifier]
interval_minutes = 30           # durable-fact extraction cadence inside active sessions (min 5)
```

While a session is active, the classifier wakes up every `interval_minutes` and extracts durable facts from event-daily entries written since its last pass. The terminal reduce (at session end) runs one more classifier pass over whatever trailing window the tick didn't reach, so nothing is lost between the final tick and the session close. Each pass advances the session's `classified_end` bookmark so entries are never double-classified.

Values `< 5` are clamped to 5 to keep LLM cost bounded. Pair with `[session] flush_minutes`: the reducer flushes at a higher frequency than the classifier, so a classifier tick always has fresh entries to look at.

## `[writer]`

```toml
[writer]
soft_limit_tokens = 20000        # compact trigger on any single file above this
hard_limit_tokens = 50000        # emergency ceiling
dedup_window_hours = 24          # dedup search horizon before appending
cold_start_conservative_hours = 0 # 0 = off
max_tool_iterations = 12         # classifier tool-call loop hard cap
```

The old per-capture trigger knobs are gone — the writer is driven by session boundaries now. See [writer.md](writer.md) for the full trigger model.

## `[memory]`

```toml
[memory]
auto_dormant_days = 30           # files untouched this long are marked dormant in the index
```

Dormant files don't show in `list_memories` by default. Pass `include_dormant=true` from the MCP client to see them. They're never deleted automatically.

## `[search]`

```toml
[search]
default_top_k = 5
filter_superseded_by_default = true
```

Both apply to MCP `search` calls. Superseded entries are still searchable with `include_superseded=true`.

## `[mcp]`

```toml
[mcp]
auto_start = true                 # run an always-on MCP server inside the daemon
transport = "streamable-http"     # "streamable-http" | "sse" (deprecated) | "stdio"
host = "127.0.0.1"                # keep localhost-only
port = 8742
```

- `streamable-http` — default. Served at `http://<host>:<port>/mcp`.
- `sse` — legacy. Still works but deprecated.
- `stdio` — don't set this in the daemon config; stdio is for per-client spawns via `openchronicle mcp`.

## `[alerts]`

```toml
[alerts]
enabled = true          # macOS notification when an LLM route keeps failing
after_minutes = 10      # failing this long with no success before the first alert
repeat_hours = 24       # repeat the alert this often while the failures last
```

When an LLM route fails, OpenChronicle carries on quietly: a stage with a `fallback` uses its fallback model, and a stage without one stores only app names and window titles. `openchronicle status` still reports healthy either way. The alert makes the failure visible.

A route is where calls go: `Portkey` for a Portkey `base_url`, `Ollama` for an `ollama/` or `ollama_chat/` model, otherwise the `base_url` host or the model's provider prefix. Per route:

1. Each attempt in a call reports its outcome. The first failure after a success starts a failure streak.
2. When a failure arrives and the streak has lasted at least `after_minutes`, OpenChronicle shows a macOS notification naming the route, the kind of failure (a used-up budget, a rejected API key, rate limiting, an unreachable server, or the exception type), and for each affected stage either the route that answered its calls instead or that nothing answered them, so that step runs without an LLM.
3. While the streak lasts, the notification repeats at most once every `repeat_hours`. A failing primary with a fallback is retried every 5 minutes, which keeps reporting failures, so the daily repeat arrives even when every call is answered by the fallback.
4. The first success on the route after a notification shows a "working again" notification and ends the streak.

A notification never contains prompt or screen content. Streaks live in memory, so a daemon restart starts afresh, and a CLI command or script that calls the LLM tracks its own. Times are wall-clock, so time asleep counts towards `repeat_hours`.

Notifications are sent by **OpenChronicle Alerts.app** when it is installed in the data folder (`~/.openchronicle/` or `$OPENCHRONICLE_ROOT`), so the banner carries OpenChronicle's name and book-stack icon. Without it, or when it reports an error (for example, notifications not allowed), the same notification is sent with `osascript`, and macOS shows it under Script Editor instead. To install the app:

```bash
bash resources/build-alerts-app.sh
# or sign with a certificate instead of ad hoc:
CODESIGN_IDENTITY="Apple Development: Your Name (TEAMID)" bash resources/build-alerts-app.sh
```

The script compiles `resources/alerts-app/OpenChronicleAlerts.swift`, renders the icon from `resources/alerts-app/AppIcon.svg`, signs the bundle, installs it, and opens it once so macOS asks whether OpenChronicle may send notifications. The app is separate from `OpenChronicle.app`, so building or replacing it never touches the Accessibility permission. If no banner appears, check that OpenChronicle (or Script Editor, without the app) is allowed to send notifications in System Settings → Notifications.

## Environment overrides

- `OPENCHRONICLE_ROOT=/some/path` moves `~/.openchronicle/` entirely, and the config with it: OpenChronicle reads `/some/path/config.toml`. Good for tests, throwaway envs, or separating work and personal memory.
- `XDG_CONFIG_HOME=/some/path` moves the config to `/some/path/openchronicle/config.toml`.
- `OPENAI_API_KEY` (or whichever `api_key_env` you set) — picked up at runtime.

## Validating changes

The daemon reads config once on startup. After editing `config.toml`:

```bash
openchronicle stop && openchronicle start
openchronicle status
```

`status` prints the resolved model for each stage **and probes each stage's provider** with a tiny round-trip (`max_tokens=4`, ~5s timeout). Each row shows one of:

- `gpt-5.4-nano   ✓ 234 ms` — provider answered.
- `claude-haiku-4-5   ✗ AuthenticationError: …` — provider rejected the request. Typos in `model`, missing `api_key_env`, wrong `base_url`, or expired keys all show up here on the first `status` call instead of silently failing inside the writer hours later.

Probes for stages that share an identical `(model, base_url, api_key)` are deduplicated, so the common case (one model for all four stages) makes one network call. Run them in parallel and the whole status command stays under ~5s even if one provider is slow.

To skip the network round-trip — e.g. on a flight, in CI, or just to inspect the resolved config — set the mock env var:

```bash
OPENCHRONICLE_LLM_MOCK=1 openchronicle status
# rows show: ✓ mocked
```

`openchronicle status --no-ping` skips the probes and shows `not checked` in the model rows. `openchronicle status --json` prints the daemon, AX watcher, capture and model state as JSON for scripts and the menu bar app; with `--no-ping` its `models` and `fallbacks` are `null`. A fallback that runs on Ollama is checked by connecting to its server rather than sending it a request, because a request would load the model into memory; a server that is down counts as fine when the model sets `start_app`, since OpenChronicle opens the app when it needs the model.
