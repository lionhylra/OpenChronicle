"""Single source of truth for on-disk locations: data under ~/.openchronicle/, config under ~/.config/openchronicle/."""

from __future__ import annotations

import os
from pathlib import Path


def root() -> Path:
    override = os.environ.get("OPENCHRONICLE_ROOT")
    if override:
        return Path(override).expanduser().resolve()
    return Path.home() / ".openchronicle"


def memory_dir() -> Path:
    return root() / "memory"


def capture_buffer_dir() -> Path:
    return root() / "capture-buffer"


def logs_dir() -> Path:
    return root() / "logs"


def config_dir() -> Path:
    """$XDG_CONFIG_HOME/openchronicle, which is ~/.config/openchronicle by default."""
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base).expanduser() / "openchronicle"


def config_file() -> Path:
    """The config file to read, and where a new default one is written.

    With OPENCHRONICLE_ROOT set, the config sits in that data folder, so a
    separate data folder never reads the user's own config. Otherwise it is
    config.toml in config_dir(), and ~/.openchronicle/config.toml is read
    instead when only that one exists.
    """
    if os.environ.get("OPENCHRONICLE_ROOT"):
        return root() / "config.toml"
    preferred = config_dir() / "config.toml"
    in_data_folder = root() / "config.toml"
    if not preferred.exists() and in_data_folder.exists():
        return in_data_folder
    return preferred


def index_db() -> Path:
    return root() / "index.db"


def pid_file() -> Path:
    return root() / ".pid"


def paused_flag() -> Path:
    return root() / ".paused"


def writer_state() -> Path:
    """Tracks last-commit timestamp and processed capture files."""
    return root() / ".writer-state.json"


def ensure_dirs() -> None:
    for d in (root(), memory_dir(), capture_buffer_dir(), logs_dir()):
        d.mkdir(parents=True, exist_ok=True)
