"""Keep sensitive screen content out of the capture buffer.

Two layers, both driven by ``[capture.privacy]`` in the config:

* Skip rules decide that a whole capture must not be stored (a password
  manager, a private browsing window, a URL on the user's own list).
* Redaction replaces text that looks like a secret or a card number with
  ``[REDACTED:<kind>]`` in every string of the capture that is kept.

The filter runs inside ``capture/scheduler.py`` before a capture is written, so
the JSON file, the search index, the LLM prompts and the memory files never see
the original text. ``scrub_capture`` applies the same rules to a capture that is
already on disk.
"""

from __future__ import annotations

import fnmatch
import functools
import json
import os
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from ..config import PrivacyConfig
from . import front_location

_Validator = Callable[[str], bool]


def _luhn_ok(candidate: str) -> bool:
    digits = [int(c) for c in candidate if c.isdigit()]
    if not 13 <= len(digits) <= 19:
        return False
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


_CARD_GROUPS = (
    re.compile(r"\d{13,19}"),
    re.compile(r"\d{4}([ -])\d{4}(?:\1\d{4}){1,2}(?:\1\d{1,4})?"),
    re.compile(r"\d{4}([ -])\d{6}\1\d{4,5}"),
)


def _card_ok(candidate: str) -> bool:
    """A card number has a real network prefix, card-style grouping and a valid checksum.

    The prefix and grouping checks keep dates, order numbers and long IDs that
    only pass the checksum by chance (about one in ten) from being masked.
    """
    if not any(g.fullmatch(candidate) for g in _CARD_GROUPS):
        return False
    digits = re.sub(r"\D", "", candidate)
    if digits[0] not in "23456":
        return False
    if digits[0] == "2" and not 2221 <= int(digits[:4]) <= 2720:
        return False
    return _luhn_ok(digits)


# name -> (regex, validator). A regex may name a group `keep`: that part of the
# match is preserved and only the rest is replaced.
_BUILTINS: dict[str, tuple[str, _Validator | None]] = {
    "card": (r"(?<![\d-])(?:\d[ -]?){12,18}\d(?![\d-])", _card_ok),
    "aws_access_key": (r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b", None),
    "github_token": (
        r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})\b",
        None,
    ),
    "slack_token": (r"\bxox[abprs]-[A-Za-z0-9-]{10,}", None),
    "api_key": (r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}", None),
    "jwt": (r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}", None),
    "bearer_token": (r"(?i)\b(?P<keep>bearer\s+)[A-Za-z0-9._~+/=-]{16,}", None),
    "private_key": (
        r"(?s)-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
        None,
    ),
    "secret_assignment": (
        # The name may carry a prefix, as in OPENAI_API_KEY or client_secret.
        r"(?i)(?<![A-Za-z0-9])(?P<keep>[A-Za-z0-9_.-]*?(?:api[_-]?key|access[_-]?key"
        r"|secret(?:[_-]?key)?|access[_-]?token|auth[_-]?token|token|password|passwd|pwd)"
        r"[\"']?\s*[:=]\s*[\"']?)(?!\[)[^\s\"',;]{6,}",
        None,
    ),
    "email": (r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", None),
}

BUILTIN_NAMES = tuple(_BUILTINS)


@dataclass(frozen=True)
class _Rule:
    name: str
    pattern: re.Pattern[str]
    validator: _Validator | None = None

    def sub(self, text: str, counts: Counter[str]) -> str:
        def replace(m: re.Match[str]) -> str:
            found = m.group(0)
            hit = found
            # A match can run on into the next number (a card followed by its
            # security code or expiry). When the whole match fails the check,
            # drop the last separated group and try again.
            while self.validator is not None and not self.validator(hit):
                cut = max(hit.rfind(" "), hit.rfind("-"))
                if cut <= 0:
                    return found
                hit = hit[:cut]
            counts[self.name] += 1
            keep = m.groupdict().get("keep") or ""
            return f"{keep}[REDACTED:{self.name}]{found[len(hit):]}"

        return self.pattern.sub(replace, text)


class PrivacyFilter:
    """Compiled form of a ``PrivacyConfig``. Build it with ``get_filter``."""

    def __init__(self, cfg: PrivacyConfig) -> None:
        self.cfg = cfg
        rules: list[_Rule] = []
        for name in cfg.redact:
            if name not in _BUILTINS:
                raise ValueError(
                    f"unknown redactor {name!r} in [capture.privacy].redact; "
                    f"choose from {', '.join(BUILTIN_NAMES)}"
                )
            regex, validator = _BUILTINS[name]
            rules.append(_Rule(name, re.compile(regex), validator))
        for i, regex in enumerate(cfg.redact_patterns):
            try:
                rules.append(_Rule("custom", re.compile(regex)))
            except re.error as exc:
                raise ValueError(
                    f"invalid regex #{i + 1} in [capture.privacy].redact_patterns: {exc}"
                ) from exc
        self._rules = tuple(rules)
        self._domains = tuple(d.lower().lstrip("*.") for d in cfg.skip_domains if d.strip())
        self._paths = tuple(_folder_key(p) for p in cfg.skip_paths if p.strip())
        browsers = {**front_location.BUILTIN_BROWSERS, **dict(cfg.browsers)}
        for bundle_id, browser in browsers.items():
            if browser.language not in front_location.LANGUAGES:
                raise ValueError(
                    f"unknown language {browser.language!r} for {bundle_id!r} in "
                    f"[capture.privacy.browsers]; choose from "
                    f"{', '.join(front_location.LANGUAGES)}"
                )
        # Bundle ID -> script that reads the address of the front tab.
        self.browsers = {b: s for b, s in browsers.items() if s.script.strip()}

    # Skip rules -----------------------------------------------------------

    @staticmethod
    def _matches(value: str | None, patterns: tuple[str, ...]) -> bool:
        if not value:
            return False
        v = value.lower()
        return any(fnmatch.fnmatchcase(v, p.lower()) for p in patterns)

    def _on_skip_domain(self, url: str | None) -> bool:
        if not url or not self._domains:
            return False
        host = (urlsplit(url if "://" in url else f"https://{url}").hostname or "").lower()
        return any(host == d or host.endswith(f".{d}") for d in self._domains)

    def _in_skip_folder(self, path: str | None) -> bool:
        if not path or not self._paths:
            return False
        key = _folder_key(path)
        return any(key == root or key.startswith(f"{root}/") for root in self._paths)

    def skip_reason(
        self,
        *,
        bundle_id: str | None = None,
        app_name: str | None = None,
        title: str | None = None,
        url: str | None = None,
        path: str | None = None,
    ) -> str | None:
        """Name the rule that forbids capturing this window, or None.

        The reason names the rule, never the matched value, so it is safe to log.
        """
        c = self.cfg
        if not c.enabled:
            return None
        if self._matches(bundle_id, c.skip_bundle_ids):
            return "skip_bundle_ids"
        if self._matches(app_name, c.skip_app_names):
            return "skip_app_names"
        if self._matches(title, c.skip_title_patterns):
            return "skip_title_patterns"
        if self._matches(url, c.skip_url_patterns):
            return "skip_url_patterns"
        if self._on_skip_domain(url):
            return "skip_domains"
        if self._in_skip_folder(path):
            return "skip_paths"
        return None

    # Redaction ------------------------------------------------------------

    def redact_text(self, text: str, counts: Counter[str] | None = None) -> str:
        if not self.cfg.enabled or not text:
            return text
        counts = counts if counts is not None else Counter()
        for rule in self._rules:
            text = rule.sub(text, counts)
        return text

    def redact_obj(self, obj: Any, counts: Counter[str]) -> Any:
        """Redact every string inside nested dicts and lists. Keys are left alone."""
        if isinstance(obj, str):
            return self.redact_text(obj, counts)
        if isinstance(obj, dict):
            return {k: self.redact_obj(v, counts) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.redact_obj(v, counts) for v in obj]
        return obj

    def apply(self, capture: dict[str, Any]) -> str | None:
        """Filter a built capture in place.

        Returns the skip reason when the capture must be dropped, otherwise None.
        When text was redacted the capture gains ``privacy.redacted`` (kind -> count),
        and its screenshot is removed if the config says so.
        """
        if not self.cfg.enabled:
            return None
        meta = capture.get("window_meta") or {}
        reason = self.skip_reason(
            bundle_id=meta.get("bundle_id"),
            app_name=meta.get("app_name"),
            title=meta.get("title"),
            url=capture.get("url"),
        )
        if reason:
            return reason

        tree = capture.get("ax_tree")
        if isinstance(tree, dict) and isinstance(tree.get("apps"), list):
            tree["apps"] = [
                a
                for a in tree["apps"]
                if not (
                    isinstance(a, dict)
                    and self.skip_reason(bundle_id=a.get("bundle_id"), app_name=a.get("name"))
                )
            ]

        counts: Counter[str] = Counter()
        for key in list(capture):
            if key in ("screenshot", "privacy"):
                continue
            capture[key] = self.redact_obj(capture[key], counts)
        if counts:
            capture["privacy"] = {"redacted": dict(counts)}
            if self.cfg.drop_screenshot_when_redacted:
                capture.pop("screenshot", None)
        return None


def _folder_key(path: str) -> str:
    """Compare paths after following links, ignoring case as macOS volumes do."""
    return os.path.realpath(os.path.expanduser(path.strip())).rstrip("/").casefold()


@functools.lru_cache(maxsize=8)
def get_filter(cfg: PrivacyConfig) -> PrivacyFilter:
    return PrivacyFilter(cfg)


def scrub_capture(filt: PrivacyFilter, capture: dict[str, Any]) -> str:
    """Apply the filter to a capture loaded from disk.

    Returns ``"delete"`` when a skip rule matches, ``"rewrite"`` when the capture
    changed (the caller must save it), or ``"clean"``.
    """
    before = json.dumps(capture, sort_keys=True)
    if filt.apply(capture):
        return "delete"
    return "rewrite" if json.dumps(capture, sort_keys=True) != before else "clean"
