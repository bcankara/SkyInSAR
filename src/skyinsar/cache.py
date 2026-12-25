# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""
XDG-compliant cache path resolution and atomic file writing utilities.

Cache directory precedence:
    1. Explicit ``cache_dir`` argument (e.g. ``--cache-dir``)
    2. ``SKYINSAR_CACHE_DIR`` environment variable
    3. ``$XDG_CACHE_HOME/skyinsar``
    4. ``~/.cache/skyinsar``
"""

from __future__ import annotations

import os
import secrets
from pathlib import Path

CACHE_ENV_VAR = "SKYINSAR_CACHE_DIR"
APP_CACHE_NAME = "skyinsar"


def get_cache_dir(cache_dir: str | Path | None = None) -> Path:
    """Return the root cache directory for skyinsar."""
    if cache_dir is not None:
        return Path(cache_dir).expanduser()
    env_override = os.environ.get(CACHE_ENV_VAR, "").strip()
    if env_override:
        return Path(env_override).expanduser()
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / APP_CACHE_NAME
    return Path.home() / ".cache" / APP_CACHE_NAME


def get_orbit_cache_dir(
    orbit_dir: str | Path | None = None,
    cache_dir: str | Path | None = None,
) -> Path:
    """Return the directory used to cache Sentinel-1 orbit (.EOF) files."""
    if orbit_dir is not None:
        return Path(orbit_dir).expanduser()
    return get_cache_dir(cache_dir) / "orbits"


def get_dem_cache_dir(cache_dir: str | Path | None = None) -> Path:
    """Return the directory used to cache downloaded DEM tiles."""
    return get_cache_dir(cache_dir) / "dem"


def get_catalogue_cache_dir(cache_dir: str | Path | None = None) -> Path:
    """Return the directory used to cache CDSE burst catalogue lookups."""
    return get_cache_dir(cache_dir) / "catalogue"


def atomic_part_path(target: Path) -> Path:
    """Return a unique sibling staging path for race-free atomic replacement."""
    token = secrets.token_hex(4)
    return target.with_name(f"{target.name}.part.{os.getpid()}.{token}")


def atomic_write_bytes(target: str | Path, data: bytes) -> Path:
    """Write ``data`` to ``target`` via a PID-tagged sibling file and ``os.replace``."""
    dest = Path(target)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = atomic_part_path(dest)
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return dest


def atomic_write_text(target: str | Path, text: str, encoding: str = "utf-8") -> Path:
    """Write UTF-8 text to ``target`` atomically."""
    return atomic_write_bytes(target, text.encode(encoding))
