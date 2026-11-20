import getpass
import subprocess
from pathlib import Path

from openchronicle import config

# Captured at import, before the autouse no_keychain fixture replaces it.
_REAL_KEYCHAIN_SECRET = config._keychain_secret


def test_defaults_when_no_file(tmp_path: Path) -> None:
    cfg = config.load(tmp_path / "missing.toml")
    assert cfg.capture.interval_minutes == 10
    assert cfg.session.gap_minutes == 5
    assert cfg.reducer.enabled is True
    default = cfg.model_for("reducer")
    assert default.model == "gpt-5.4-nano"


def test_stage_override_merges(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        """
[models.default]
model = "gpt-5.4-nano"
api_key_env = "OPENAI_API_KEY"

[models.classifier]
model = "claude-haiku-4-5"
api_key_env = "ANTHROPIC_API_KEY"
"""
    )
    cfg = config.load(path)
    default = cfg.model_for("default")
    classifier = cfg.model_for("classifier")
    assert default.model == "gpt-5.4-nano"
    assert default.api_key_env == "OPENAI_API_KEY"
    assert classifier.model == "claude-haiku-4-5"
    assert classifier.api_key_env == "ANTHROPIC_API_KEY"


def test_write_default_creates_file(tmp_path: Path) -> None:
    p = tmp_path / "config.toml"
    assert config.write_default_if_missing(p)
    assert p.exists()
    assert "[models.default]" in p.read_text()
    # idempotent
    assert not config.write_default_if_missing(p)


def test_api_key_precedence(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ENV_KEY", "from-env")
    cfg = config.ModelConfig(api_key="direct", api_key_env="ENV_KEY")
    assert config.resolve_api_key(cfg) == "direct"
    cfg2 = config.ModelConfig(api_key="", api_key_env="ENV_KEY")
    assert config.resolve_api_key(cfg2) == "from-env"


def test_api_key_falls_back_to_keychain(monkeypatch) -> None:
    monkeypatch.delenv("ENV_KEY", raising=False)
    monkeypatch.setattr(config, "_keychain_secret", {"ENV_KEY": "from-keychain"}.get)
    cfg = config.ModelConfig(api_key="", api_key_env="ENV_KEY")
    assert config.resolve_api_key(cfg) == "from-keychain"
    monkeypatch.setenv("ENV_KEY", "from-env")
    assert config.resolve_api_key(cfg) == "from-env"
    assert config.resolve_api_key(config.ModelConfig(api_key="", api_key_env="")) is None


def test_keychain_secret_runs_security(monkeypatch) -> None:
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        found = argv[argv.index("-s") + 1] == "MY_KEY"
        return subprocess.CompletedProcess(
            argv, 0 if found else 44, "secret\n" if found else "", ""
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(getpass, "getuser", lambda: "someone")
    _REAL_KEYCHAIN_SECRET.cache_clear()
    try:
        assert _REAL_KEYCHAIN_SECRET("MY_KEY") == "secret"
        assert _REAL_KEYCHAIN_SECRET("MY_KEY") == "secret"
        assert _REAL_KEYCHAIN_SECRET("MISSING") is None
    finally:
        _REAL_KEYCHAIN_SECRET.cache_clear()
    assert calls == [
        ["security", "find-generic-password", "-a", "someone", "-s", "MY_KEY", "-w"],
        ["security", "find-generic-password", "-a", "someone", "-s", "MISSING", "-w"],
    ]


def test_keychain_secret_without_security_binary(monkeypatch) -> None:
    def missing(argv, **kwargs):
        raise FileNotFoundError(argv[0])

    monkeypatch.setattr(subprocess, "run", missing)
    _REAL_KEYCHAIN_SECRET.cache_clear()
    try:
        assert _REAL_KEYCHAIN_SECRET("MY_KEY") is None
    finally:
        _REAL_KEYCHAIN_SECRET.cache_clear()


def test_extra_headers_loaded_from_toml(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        """
[models.default]
model = "gpt-5.4-nano"

[models.default.extra_headers]
X-Custom-Header = "my-value"
"""
    )
    cfg = config.load(path)
    default = cfg.model_for("default")
    assert default.extra_headers == {"X-Custom-Header": "my-value"}


def test_extra_headers_inherited_by_stage(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        """
[models.default]
model = "gpt-5.4-nano"

[models.default.extra_headers]
X-Shared = "shared"

[models.reducer]
model = "claude-haiku-4-5"
"""
    )
    cfg = config.load(path)
    reducer = cfg.model_for("reducer")
    assert reducer.extra_headers == {"X-Shared": "shared"}


def test_extra_headers_stage_override(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        """
[models.default]
model = "gpt-5.4-nano"

[models.default.extra_headers]
X-Shared = "shared"

[models.classifier]
model = "claude-haiku-4-5"

[models.classifier.extra_headers]
X-Shared = "overridden"
X-Extra = "extra"
"""
    )
    cfg = config.load(path)
    classifier = cfg.model_for("classifier")
    assert classifier.extra_headers == {"X-Shared": "overridden", "X-Extra": "extra"}


def test_extra_params_inherited_and_replaced_by_stage(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        """
[models.default]
model = "ollama_chat/qwen"
extra_params = { think = false }

[models.reducer]
model = "ollama_chat/qwen-big"

[models.timeline]
model = "ollama_chat/qwen"
extra_params = { num_ctx = 32768 }

[models.classifier]
model = "gpt-5.4-nano"
extra_params = {}
"""
    )
    cfg = config.load(path)
    assert cfg.model_for("reducer").extra_params == {"think": False}
    assert cfg.model_for("timeline").extra_params == {"num_ctx": 32768}
    assert cfg.model_for("classifier").extra_params == {}


def test_alerts_section_loaded(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text("[alerts]\nenabled = false\nafter_minutes = 20\n")
    cfg = config.load(path)
    assert cfg.alerts.enabled is False
    assert cfg.alerts.after_minutes == 20
    assert config.load(tmp_path / "missing.toml").alerts.after_minutes == 10


def test_extra_headers_defaults_to_empty(tmp_path: Path) -> None:
    cfg = config.load(tmp_path / "missing.toml")
    assert cfg.model_for("default").extra_headers == {}
