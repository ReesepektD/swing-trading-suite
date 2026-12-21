"""
Where the sorter keeps its files.

Follows the XDG base directory spec rather than hard-coding ``~/.config``,
because that is what makes a container's ``XDG_CONFIG_HOME=/config`` actually
do something — the difference between credentials and undo journals landing on
a mounted volume and landing in a layer that vanishes when the container is
recreated.
"""

from __future__ import annotations

import os
from pathlib import Path

APP_NAME = "video_sorter"


def _xdg(variable: str, fallback: str) -> Path:
    """An XDG directory, honouring the environment when it names an absolute path.

    The spec says a relative value is invalid and must be ignored, which also
    protects against a stray value resolving somewhere unexpected.
    """
    value = os.environ.get(variable, "").strip()
    if value:
        candidate = Path(value)
        if candidate.is_absolute():
            return candidate / APP_NAME
    return Path.home() / fallback / APP_NAME


def config_dir() -> Path:
    """Credentials live here."""
    return _xdg("XDG_CONFIG_HOME", ".config")


def cache_dir() -> Path:
    """The ffprobe cache lives here. Safe to delete; costs only a rescan."""
    return _xdg("XDG_CACHE_HOME", ".cache")


def data_dir() -> Path:
    """Undo journals live here. Deleting these loses the ability to undo."""
    return _xdg("XDG_DATA_HOME", ".local/share")
