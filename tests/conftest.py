"""Shared pytest fixtures. All tests operate on a tmp OPENCHRONICLE_ROOT."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture
def ac_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "openchronicle"
    root.mkdir()
    monkeypatch.setenv("OPENCHRONICLE_ROOT", str(root))
    # Import paths after env var is set; also reset any cached modules
    from openchronicle import paths

    paths.ensure_dirs()
    return root


@pytest.fixture(autouse=True)
def isolated_config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point $XDG_CONFIG_HOME at a temporary folder so the user's config is never read."""
    xdg = tmp_path / "xdg-config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    return xdg


@pytest.fixture(autouse=True)
def no_keychain(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep resolve_api_key's keychain fallback away from the real keychain."""
    from openchronicle import config

    monkeypatch.setattr(config, "_keychain_secret", lambda service: None)
