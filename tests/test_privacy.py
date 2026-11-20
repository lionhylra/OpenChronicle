"""capture/privacy.py: skip rules, redaction, scheduler hook, and the scrub command."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from openchronicle import config as config_mod
from openchronicle.capture import privacy, privacy_scrub
from openchronicle.capture import scheduler as scheduler_mod
from openchronicle.cli import app
from openchronicle.config import PrivacyConfig
from openchronicle.store import fts

VALID_CARD = "4111 1111 1111 1111"
INVALID_CARD = "4111 1111 1111 1112"
AWS_KEY = "AKIAIOSFODNN7EXAMPLE"


def _filter(**kw) -> privacy.PrivacyFilter:
    return privacy.get_filter(PrivacyConfig(**kw))


def _capture(**kw) -> dict:
    base = {
        "timestamp": "2026-04-22T14:00:00+08:00",
        "schema_version": 2,
        "trigger": {"event_type": "manual"},
        "window_meta": {"app_name": "Notes", "title": "todo", "bundle_id": "com.apple.Notes"},
        "focused_element": {"role": "AXTextArea", "title": "", "value": "", "value_length": 0},
        "visible_text": "nothing special",
        "url": None,
        "screenshot": {"image_base64": "AAAA", "mime_type": "image/jpeg", "width": 1, "height": 1},
    }
    base.update(kw)
    return base


def test_card_number_needs_a_valid_luhn_checksum() -> None:
    f = _filter()
    assert f.redact_text(f"pay {VALID_CARD} now") == "pay [REDACTED:card] now"
    assert f.redact_text(f"order {INVALID_CARD}") == f"order {INVALID_CARD}"
    assert f.redact_text("built 2026-04-22 at 14:00") == "built 2026-04-22 at 14:00"
    assert f.redact_text("4111-1111-1111-1111") == "[REDACTED:card]"
    assert f.redact_text("378282246310005") == "[REDACTED:card]"
    assert f.redact_text("3782 822463 10005") == "[REDACTED:card]"


def test_card_followed_by_more_digits_is_still_masked() -> None:
    f = _filter()
    assert f.redact_text(f"{VALID_CARD} 123") == "[REDACTED:card] 123"
    assert f.redact_text(f"{VALID_CARD} 12/27") == "[REDACTED:card] 12/27"
    assert f.redact_text("4111111111111111 123") == "[REDACTED:card] 123"
    assert f.redact_text(f"{INVALID_CARD} 123") == f"{INVALID_CARD} 123"


def test_ids_that_only_pass_the_checksum_are_not_cards() -> None:
    f = _filter()
    for text in ("20260618-1648-158531", "1794195326147069", "20260909-1815-87259"):
        assert f.redact_text(text) == text


def test_token_kinds_are_masked() -> None:
    f = _filter()
    assert f.redact_text(f"key {AWS_KEY}") == "key [REDACTED:aws_access_key]"
    assert "[REDACTED:github_token]" in f.redact_text("ghp_" + "a" * 36)
    assert "[REDACTED:api_key]" in f.redact_text("sk-ant-" + "x" * 30)
    assert "[REDACTED:jwt]" in f.redact_text("eyJhbGciOiJI.eyJzdWIiOiIx.c2lnbmF0dXJl")
    assert f.redact_text("Authorization: Bearer abcdefghij0123456789") == (
        "Authorization: Bearer [REDACTED:bearer_token]"
    )
    key = "-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----"
    assert f.redact_text(f"a {key} b") == "a [REDACTED:private_key] b"


def test_secret_assignment_keeps_the_name() -> None:
    f = _filter()
    assert f.redact_text("Password:  [value omitted]") == "Password:  [value omitted]"
    assert f.redact_text("password = hunter2hunter2") == "password = [REDACTED:secret_assignment]"


def test_secret_assignment_matches_names_with_a_prefix() -> None:
    f = _filter()
    for name in ("client_secret", "AWS_SECRET_ACCESS_KEY", "OPENAI_API_KEY", "DB_PASSWORD"):
        assert f.redact_text(f"export {name}=abc123def456") == (
            f"export {name}=[REDACTED:secret_assignment]"
        )
    assert f.redact_text("max_tokens=4096000") == "max_tokens=4096000"


def test_email_is_off_by_default_and_available_on_request() -> None:
    text = "mail me at jo@example.com"
    assert _filter().redact_text(text) == text
    assert _filter(redact=("email",)).redact_text(text) == "mail me at [REDACTED:email]"


def test_custom_pattern_and_bad_config_errors() -> None:
    f = _filter(redact_patterns=(r"ACME-\d{4}",))
    assert f.redact_text("ref ACME-1234") == "ref [REDACTED:custom]"
    with pytest.raises(ValueError, match="unknown redactor"):
        privacy.PrivacyFilter(PrivacyConfig(redact=("nope",)))
    with pytest.raises(ValueError, match="invalid regex"):
        privacy.PrivacyFilter(PrivacyConfig(redact_patterns=("(",)))


def test_skip_rules_match_globs_case_insensitively() -> None:
    f = _filter(skip_app_names=("*Bank*",), skip_url_patterns=("https://*.mybank.com/*",))
    assert f.skip_reason(bundle_id="com.1password.1password") == "skip_bundle_ids"
    assert f.skip_reason(app_name="My BANK App") == "skip_app_names"
    assert f.skip_reason(title="Google - Incognito") == "skip_title_patterns"
    assert f.skip_reason(url="https://www.MyBank.com/login") == "skip_url_patterns"
    assert f.skip_reason(bundle_id="com.apple.Notes", title="todo") is None


def test_disabled_filter_does_nothing() -> None:
    f = _filter(enabled=False)
    cap = _capture(visible_text=VALID_CARD)
    assert f.apply(cap) is None
    assert cap["visible_text"] == VALID_CARD


def test_apply_redacts_every_field_and_drops_the_screenshot() -> None:
    cap = _capture(
        visible_text=f"card {VALID_CARD}",
        url=f"https://x.test/?k={AWS_KEY}",
        ax_tree={"apps": [{"bundle_id": "com.apple.Notes", "windows": [{"value": AWS_KEY}]}]},
    )
    cap["focused_element"]["value"] = VALID_CARD
    cap["window_meta"]["title"] = f"note {VALID_CARD}"
    assert _filter().apply(cap) is None
    dump = json.dumps(cap)
    assert VALID_CARD not in dump and AWS_KEY not in dump
    assert cap["privacy"]["redacted"]["card"] == 3
    assert "screenshot" not in cap


def test_screenshot_kept_when_nothing_was_redacted_or_option_off() -> None:
    cap = _capture()
    _filter().apply(cap)
    assert "screenshot" in cap and "privacy" not in cap
    cap = _capture(visible_text=VALID_CARD)
    _filter(drop_screenshot_when_redacted=False).apply(cap)
    assert "screenshot" in cap


def test_apply_drops_skipped_apps_from_the_ax_tree() -> None:
    cap = _capture(
        ax_tree={
            "apps": [
                {"bundle_id": "com.apple.Notes", "name": "Notes"},
                {"bundle_id": "com.bitwarden.desktop", "name": "Bitwarden"},
            ]
        }
    )
    assert _filter().apply(cap) is None
    assert [a["name"] for a in cap["ax_tree"]["apps"]] == ["Notes"]


def test_apply_skips_on_url_found_after_enrichment() -> None:
    cap = _capture(url="https://secure.bank.test/account")
    assert _filter(skip_url_patterns=("*bank*",)).apply(cap) == "skip_url_patterns"


class _Provider:
    available = False


def test_build_capture_skips_before_reading_the_screen(
    ac_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openchronicle.capture import window_meta

    monkeypatch.setattr(
        window_meta,
        "active_window",
        lambda: window_meta.WindowMeta(
            app_name="1Password", title="Vault", bundle_id="com.1password.1password"
        ),
    )

    def boom(**_kw):
        raise AssertionError("screenshot must not be taken for a skipped app")

    monkeypatch.setattr(scheduler_mod.screenshot, "grab", boom)
    assert scheduler_mod._build_capture(config_mod.CaptureConfig(), _Provider(), None) is None


def test_load_reads_the_privacy_section(tmp_path: Path) -> None:
    p = tmp_path / "config.toml"
    p.write_text(
        "[capture]\nheartbeat_minutes = 5\n"
        '[capture.privacy]\nskip_app_names = ["Bank"]\nredact = ["card"]\n'
    )
    cfg = config_mod.load(p)
    assert cfg.capture.heartbeat_minutes == 5
    assert cfg.capture.privacy.skip_app_names == ("Bank",)
    assert cfg.capture.privacy.redact == ("card",)
    assert config_mod.load(tmp_path / "missing.toml").capture.privacy.enabled


# --- scrub of data recorded earlier -------------------------------------------------


def _seed() -> None:
    from openchronicle import paths

    buf = paths.capture_buffer_dir()
    clean = _capture()
    dirty = _capture(timestamp="2026-04-22T14:01:00+08:00", visible_text=f"card {VALID_CARD}")
    vault = _capture(timestamp="2026-04-22T14:02:00+08:00")
    vault["window_meta"]["bundle_id"] = "com.1password.1password"
    for cap in (clean, dirty, vault):
        path = buf / f"{scheduler_mod._safe_filename(cap['timestamp'])}.json"
        path.write_text(json.dumps(cap))
        scheduler_mod._index_capture(path.stem, cap)

    with fts.cursor() as conn:
        conn.execute(
            "INSERT INTO timeline_blocks (id, start_time, end_time, timezone, entries,"
            " apps_used, capture_count, created_at) VALUES (?,?,?,?,?,?,?,?)",
            ("b1", "t0", "t1", "UTC", json.dumps([f"typed {VALID_CARD}"]), "[]", 1, "t1"),
        )
    (paths.memory_dir() / "event-2026-04-22.md").write_text(f"- used {AWS_KEY}\n")


def test_scrub_dry_run_changes_nothing_and_apply_cleans_everything(ac_root: Path) -> None:
    from openchronicle import paths

    runner = CliRunner()
    _seed()
    before = sorted(p.name for p in paths.capture_buffer_dir().iterdir())

    dry = runner.invoke(app, ["scrub"])
    assert dry.exit_code == 0, dry.output
    assert "Would change: 1 captures deleted, 1 captures rewritten" in dry.output
    assert sorted(p.name for p in paths.capture_buffer_dir().iterdir()) == before

    done = runner.invoke(app, ["scrub", "--apply", "--yes"])
    assert done.exit_code == 0, done.output
    assert len(list(paths.capture_buffer_dir().iterdir())) == 2
    blob = "".join(p.read_text() for p in paths.capture_buffer_dir().iterdir())
    assert VALID_CARD not in blob
    with fts.cursor() as conn:
        assert conn.execute("SELECT COUNT(*) FROM captures").fetchone()[0] == 2
        assert VALID_CARD not in conn.execute("SELECT entries FROM timeline_blocks").fetchone()[0]
        assert not conn.execute(
            "SELECT 1 FROM captures WHERE visible_text LIKE '%4111%'"
        ).fetchall()
    assert AWS_KEY not in (paths.memory_dir() / "event-2026-04-22.md").read_text()

    again = runner.invoke(app, ["scrub", "--apply", "--yes"])
    assert "Nothing to scrub" in again.output


def test_scrub_apply_refuses_while_the_daemon_runs(
    ac_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openchronicle import cli, paths

    _seed()
    before = sorted(p.name for p in paths.capture_buffer_dir().iterdir())
    monkeypatch.setattr(cli, "_read_pid", lambda: 4242)
    result = CliRunner().invoke(app, ["scrub", "--apply", "--yes"])
    assert result.exit_code == 1
    assert "daemon is running" in result.output
    assert sorted(p.name for p in paths.capture_buffer_dir().iterdir()) == before
    assert CliRunner().invoke(app, ["scrub"]).exit_code == 0


def test_scrub_replaces_files_in_one_step(ac_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from openchronicle.store import files as files_mod

    written: list[str] = []
    real = files_mod.atomic_write_text
    monkeypatch.setattr(
        files_mod, "atomic_write_text", lambda p, text: (written.append(p.name), real(p, text))
    )
    _seed()
    privacy_scrub.run(privacy.get_filter(PrivacyConfig()), apply=True)
    assert "event-2026-04-22.md" in written
    assert any(name.endswith(".json") for name in written)


def test_scrub_removes_replaced_text_from_the_database_file(ac_root: Path) -> None:
    from openchronicle import paths

    # The search index stores each word in lower case, apart from the original text.
    buf = paths.capture_buffer_dir()
    for i in range(30):
        cap = _capture(
            timestamp=f"2026-04-22T15:{i:02d}:00+08:00",
            visible_text=f"key {AWS_KEY} line {i} " * 40,
        )
        path = buf / f"{scheduler_mod._safe_filename(cap['timestamp'])}.json"
        path.write_text(json.dumps(cap))
        scheduler_mod._index_capture(path.stem, cap)
    db = paths.index_db()
    wal = db.with_name(db.name + "-wal")

    def leftovers() -> int:
        with fts.cursor() as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        blob = db.read_bytes() + (wal.read_bytes() if wal.exists() else b"")
        return blob.lower().count(AWS_KEY.lower().encode())

    assert leftovers() > 0
    privacy_scrub.run(privacy.get_filter(PrivacyConfig()), apply=True)
    assert leftovers() == 0


def test_scrub_keeps_the_age_of_rewritten_captures(ac_root: Path) -> None:
    from openchronicle import paths

    _seed()
    target = next(p for p in paths.capture_buffer_dir().iterdir() if "14-01" in p.name)
    os.utime(target, (1_000_000_000, 1_000_000_000))
    privacy_scrub.run(privacy.get_filter(PrivacyConfig()), apply=True)
    assert int(target.stat().st_mtime) == 1_000_000_000


# --- folders, sites and windows that are never captured ------------------------------


def test_default_skip_covers_password_managers_and_autofill_settings() -> None:
    f = _filter()
    assert f.skip_reason(bundle_id="com.1password.1password") == "skip_bundle_ids"
    assert f.skip_reason(bundle_id="com.apple.Passwords") == "skip_bundle_ids"
    assert f.skip_reason(title="AutoFill") == "skip_title_patterns"
    assert f.skip_reason(title="AutoFill & Passwords") == "skip_title_patterns"
    assert f.skip_reason(title="AutoFill tips - Notes") is None


def test_skip_domains_cover_subdomains_only() -> None:
    f = _filter(skip_domains=("bank.example", "otherbank.example"))
    assert f.skip_reason(url="https://ib.bank.example/login") == "skip_domains"
    assert f.skip_reason(url="bank.example") == "skip_domains"
    assert f.skip_reason(url="https://www.otherbank.example/au/") == "skip_domains"
    assert f.skip_reason(url="https://notbank.example/") is None
    assert f.skip_reason(url="https://otherbank.example.evil.test/") is None


def test_skip_paths_cover_the_folder_and_everything_inside(tmp_path: Path) -> None:
    private = tmp_path / "Private"
    (private / "tax").mkdir(parents=True)
    (tmp_path / "Private2").mkdir()
    link = tmp_path / "shortcut"
    link.symlink_to(private)
    f = _filter(skip_paths=(str(private),))
    assert f.skip_reason(path=str(private) + "/") == "skip_paths"
    assert f.skip_reason(path=str(private / "tax" / "return.pdf")) == "skip_paths"
    assert f.skip_reason(path=str(link / "tax")) == "skip_paths"
    assert f.skip_reason(path=str(private).upper()) == "skip_paths"
    assert f.skip_reason(path=str(tmp_path / "Private2")) is None


def test_load_reads_domains_and_paths(tmp_path: Path) -> None:
    p = tmp_path / "config.toml"
    p.write_text(
        '[capture.privacy]\nskip_domains = ["bank.example"]\nskip_paths = ["~/Private"]\n'
    )
    cfg = config_mod.load(p)
    assert cfg.capture.privacy.skip_domains == ("bank.example",)
    assert cfg.capture.privacy.skip_paths == ("~/Private",)


def _meta(**kw):
    from openchronicle.capture import window_meta

    return window_meta.WindowMeta(**kw)


def test_finder_showing_a_private_folder_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openchronicle.capture import front_location

    private = tmp_path / "Private"
    private.mkdir()
    f = _filter(skip_paths=(str(private),))
    finder = _meta(app_name="Finder", title="Private", bundle_id="com.apple.finder")

    monkeypatch.setattr(front_location, "finder_folder", lambda: f"{private}/")
    assert scheduler_mod._location_skip_reason(f, finder) == "skip_paths"
    monkeypatch.setattr(front_location, "finder_folder", lambda: str(tmp_path))
    assert scheduler_mod._location_skip_reason(f, finder) is None
    monkeypatch.setattr(front_location, "finder_folder", lambda: "")
    assert scheduler_mod._location_skip_reason(f, finder) is None
    monkeypatch.setattr(front_location, "finder_folder", lambda: None)
    assert scheduler_mod._location_skip_reason(f, finder) == "skip_paths (unknown)"


def test_a_file_from_a_private_folder_is_skipped_in_any_app(tmp_path: Path) -> None:
    private = tmp_path / "my docs"
    private.mkdir()
    f = _filter(skip_paths=(str(private),))
    doc = _meta(
        app_name="Preview",
        bundle_id="com.apple.Preview",
        document=(private / "tax return.pdf").as_uri(),
    )
    assert scheduler_mod._location_skip_reason(f, doc) == "skip_paths"


BRAVE = "com.brave.Browser"


def test_browser_page_on_a_skipped_domain_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    from openchronicle.capture import front_location

    f = _filter(skip_domains=("thirdbank.example",))
    monkeypatch.setattr(front_location, "_run", lambda *a: "https://my.thirdbank.example/x")
    for bundle in ("com.apple.Safari", "com.google.Chrome"):
        assert scheduler_mod._location_skip_reason(f, _meta(bundle_id=bundle)) == "skip_domains"
    monkeypatch.setattr(front_location, "_run", lambda *a: "missing value")
    assert scheduler_mod._location_skip_reason(f, _meta(bundle_id="com.apple.Safari")) is None
    monkeypatch.setattr(front_location, "_run", lambda *a: None)
    safari = _meta(app_name="Safari", bundle_id="com.apple.Safari")
    assert scheduler_mod._location_skip_reason(f, safari) == "skip_domains (unknown)"


def test_a_configured_browser_is_asked_with_its_own_script(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openchronicle.capture import front_location

    calls: list[tuple[str, str]] = []
    pages = "https://example.com/\nhttps://netbank.thirdbank.example/"

    def run(script: str, language: str = "AppleScript") -> str:
        calls.append((script, language))
        return pages

    monkeypatch.setattr(front_location, "_run", run)
    browser = _meta(app_name="Brave", bundle_id=BRAVE)
    assert scheduler_mod._location_skip_reason(_filter(skip_domains=("thirdbank.example",)), browser) is None

    f = _filter(
        skip_domains=("thirdbank.example",),
        browsers={BRAVE: {"script": "tabs()", "language": "JavaScript"}},
    )
    assert scheduler_mod._location_skip_reason(f, browser) == "skip_domains"
    assert calls == [("tabs()", "JavaScript")]
    pages = "https://example.com/"
    assert scheduler_mod._location_skip_reason(f, browser) is None


def test_browsers_replace_or_remove_a_builtin_script() -> None:
    f = _filter(browsers={"com.apple.Safari": "safari()", "com.google.Chrome": ""})
    assert f.browsers["com.apple.Safari"].script == "safari()"
    assert f.browsers["com.apple.Safari"].language == "AppleScript"
    assert "com.google.Chrome" not in f.browsers


def test_an_unknown_browser_language_names_the_setting() -> None:
    with pytest.raises(ValueError, match="capture.privacy.browsers"):
        _filter(browsers={BRAVE: {"script": "x", "language": "Python"}})


def test_load_reads_browsers(tmp_path: Path) -> None:
    p = tmp_path / "config.toml"
    p.write_text(
        "[capture.privacy.browsers]\n"
        f'"{BRAVE}" = "brave()"\n'
        '"com.example.Other" = { script = "other()", language = "JavaScript" }\n'
    )
    browsers = dict(config_mod.load(p).capture.privacy.browsers)
    assert browsers[BRAVE] == config_mod.BrowserScript("brave()")
    assert browsers["com.example.Other"] == config_mod.BrowserScript("other()", "JavaScript")


def test_apps_are_not_asked_when_no_rule_needs_it(monkeypatch: pytest.MonkeyPatch) -> None:
    from openchronicle.capture import front_location

    def boom(*args: str) -> str:
        raise AssertionError("no lookup expected")

    monkeypatch.setattr(front_location, "_run", boom)
    f = _filter()
    for bundle in ("com.apple.finder", "com.google.Chrome", "com.apple.Safari"):
        assert scheduler_mod._location_skip_reason(f, _meta(bundle_id=bundle)) is None
