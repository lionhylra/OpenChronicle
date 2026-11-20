"""Find out what the front window shows: the folder in Finder, the page in a browser.

The privacy skip rules use these answers before the screen is read. Each lookup asks
the app through AppleScript or JavaScript for Automation, so macOS asks once for
permission to control that app (System Settings > Privacy & Security > Automation).
A lookup that fails returns None, and the caller treats that as "cannot tell".
"""

from __future__ import annotations

import subprocess
from urllib.parse import unquote, urlsplit

from ..config import BrowserScript
from ..logger import get

logger = get("openchronicle.capture")

FINDER = "com.apple.finder"

# The desktop and windows without a folder (Recents, AirDrop, a search) give "".
_FINDER_SCRIPT = """
tell application id "com.apple.finder"
    if (count of Finder windows) is 0 then return ""
    try
        return POSIX path of (target of front Finder window as alias)
    on error
        return ""
    end try
end tell
"""

# Browsers asked without any config. [capture.privacy.browsers] adds others and
# can replace these.
BUILTIN_BROWSERS: dict[str, BrowserScript] = {
    "com.apple.Safari": BrowserScript("""
tell application id "com.apple.Safari"
    if (count of documents) is 0 then return ""
    return URL of front document
end tell
"""),
    "com.google.Chrome": BrowserScript("""
tell application id "com.google.Chrome"
    if (count of windows) is 0 then return ""
    return URL of active tab of front window
end tell
"""),
}

LANGUAGES = ("AppleScript", "JavaScript")


def _run(script: str, language: str = "AppleScript") -> str | None:
    try:
        proc = subprocess.run(
            ["osascript", "-l", language, "-e", script],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        logger.debug("osascript failed: %s", exc)
        return None
    if proc.returncode != 0:
        logger.debug("osascript rc=%d stderr=%s", proc.returncode, proc.stderr.strip()[:200])
        return None
    return proc.stdout.strip()


def finder_folder() -> str | None:
    """The folder shown in Finder's front window, "" when there is none."""
    return _run(_FINDER_SCRIPT)


def browser_urls(browser: BrowserScript) -> list[str] | None:
    """The page addresses the browser's script prints, one per line."""
    out = _run(browser.script, browser.language)
    if out is None:
        return None
    lines = (line.strip() for line in out.splitlines())
    return [line for line in lines if line and line != "missing value"]


def document_path(document: str) -> str:
    """Turn the file:// URL an app reports for its front window into a path."""
    if document.startswith("file://"):
        return unquote(urlsplit(document).path)
    return document
