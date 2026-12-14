# OpenChronicle (fork)

This repository is a fork of Einsia/OpenChronicle. The README's install steps, star history and contributor list describe upstream. Notes that only apply to one person's machine go in `CLAUDE.local.md`, which git ignores.

## Getting a change into the running daemon

The daemon runs from `~/.openchronicle/venv`, a regular (not editable) install of this checkout, started by the LaunchAgent `io.openchronicle.daemon` through `~/.openchronicle/OpenChronicle.app`. A code change reaches the daemon only after a reinstall and a restart:

1. Run `openchronicle stop`, then wait until `pgrep -f "openchronicle start"` prints nothing. `openchronicle status` can report "stopped" while the old process is still finishing an LLM call, and a start issued during that time does nothing.
2. Install the locked dependencies, then the package, into the daemon's virtualenv:

   ```bash
   req="$(mktemp)"
   uv export --locked --no-dev --no-emit-project --quiet --output-file "$req"
   uv pip install --python ~/.openchronicle/venv/bin/python --requirements "$req"
   uv pip install --python ~/.openchronicle/venv/bin/python --reinstall-package openchronicle --no-deps .
   rm -f "$req"
   ```

3. Build the AX helpers into the new install, as `install.sh` does: `~/.openchronicle/venv/bin/python -c "from openchronicle.capture.ax_capture import _resolve_helper_path as h; from openchronicle.capture.watcher import _resolve_watcher_path as w; assert h() and w()"`.
4. Run `launchctl kickstart -k gui/$(id -u)/io.openchronicle.daemon`, which restarts `OpenChronicle.app`, and the app starts the daemon. Without `-k` the command does nothing while the app is still running. Clicking Start in the app's menu works too. The restart is done when `~/.openchronicle/logs/daemon.log` shows `MCP HTTP server:` with no `mcp server crashed` after it.

These steps leave `OpenChronicle.app` as it is. That app is the menu bar app that runs the daemon as its child, posts its alerts, and is the identity macOS grants Accessibility to. A full `bash install.sh` also rebuilds it when its sources in `resources/agent-app/` changed; see `resources/build-openchronicle-agent.sh` for when a rebuild keeps the grant.

## Dependencies

Every install uses the exact versions in `uv.lock`, and `install.sh` stops when the lock is out of date, so run `uv lock` after changing dependencies in `pyproject.toml`. `mcp` stays below version 2, because the MCP server is built on `mcp.server.fastmcp`, which version 2 removed.

## Tests

Run `.venv/bin/python -m pytest -q`, and `.venv/bin/ruff check` on the files you change. Tests that touch storage take the `ac_root` fixture from `tests/conftest.py`, which points `OPENCHRONICLE_ROOT` at a temporary folder so the real `~/.openchronicle` is never read or written.

## The user's own data

On a machine running OpenChronicle, `~/.openchronicle` holds the user's real captures, memory files and `index.db`, and `~/.config/openchronicle/config.toml` is the live config, including personal `[capture.privacy]` rules. When inspecting that data, print counts, field names and shapes rather than captured text, titles or URLs.

The code stays general: a setting that only fits one person (a browser, folders, sites, model routes) goes in the config, not in the source. Examples in code, tests and docs use made-up values, such as `bank.example` for a site and `~/Documents/Private` for a folder.

## Privacy filter

The filter's behaviour is documented in `docs/capture.md` (Privacy filter) and `docs/config.md` (`[capture.privacy]`); a change to the filter updates both. A browser that keeps its address bar out of the AX tree records no `url`, so site rules reach it only through an entry in `[capture.privacy.browsers]`.
