"""paths.config_file: where the config is read from and where a new one is written."""

from __future__ import annotations

from pathlib import Path

import pytest

from openchronicle import config, paths


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("OPENCHRONICLE_ROOT", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    return home


def test_config_defaults_to_the_config_folder(home: Path) -> None:
    assert paths.config_file() == home / ".config" / "openchronicle" / "config.toml"


def test_config_follows_xdg_config_home(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "xdg"))
    assert paths.config_file() == home / "xdg" / "openchronicle" / "config.toml"


def test_config_in_the_data_folder_is_read_when_it_is_the_only_one(home: Path) -> None:
    in_data_folder = home / ".openchronicle" / "config.toml"
    in_data_folder.parent.mkdir()
    in_data_folder.write_text("")
    assert paths.config_file() == in_data_folder

    preferred = home / ".config" / "openchronicle" / "config.toml"
    preferred.parent.mkdir(parents=True)
    preferred.write_text("")
    assert paths.config_file() == preferred


def test_a_separate_data_folder_keeps_its_own_config(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (home / ".config" / "openchronicle").mkdir(parents=True)
    (home / ".config" / "openchronicle" / "config.toml").write_text("")
    monkeypatch.setenv("OPENCHRONICLE_ROOT", str(home / "scratch"))
    assert paths.config_file() == (home / "scratch").resolve() / "config.toml"


def test_a_new_default_config_is_written_to_the_config_folder(home: Path) -> None:
    assert config.write_default_if_missing() is True
    assert (home / ".config" / "openchronicle" / "config.toml").read_text().startswith(
        "# OpenChronicle configuration"
    )
