# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Tests for skyinsar.cache."""

from __future__ import annotations

import os
from pathlib import Path

from skyinsar.cache import (
    CACHE_ENV_VAR,
    atomic_part_path,
    atomic_write_bytes,
    atomic_write_text,
    get_cache_dir,
    get_dem_cache_dir,
    get_orbit_cache_dir,
)


def test_cache_dir_precedence(tmp_path, monkeypatch):
    monkeypatch.delenv(CACHE_ENV_VAR, raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)

    # 4. Default ~/.cache/skyinsar
    assert get_cache_dir() == Path.home() / ".cache" / "skyinsar"

    # 3. XDG_CACHE_HOME
    xdg_dir = tmp_path / "xdg"
    monkeypatch.setenv("XDG_CACHE_HOME", str(xdg_dir))
    assert get_cache_dir() == xdg_dir / "skyinsar"

    # 2. SKYINSAR_CACHE_DIR overrides XDG_CACHE_HOME
    env_dir = tmp_path / "env_cache"
    monkeypatch.setenv(CACHE_ENV_VAR, str(env_dir))
    assert get_cache_dir() == env_dir

    # 1. Explicit override wins over env var
    explicit = tmp_path / "explicit"
    assert get_cache_dir(explicit) == explicit


def test_sub_cache_dirs(tmp_path, monkeypatch):
    monkeypatch.setenv(CACHE_ENV_VAR, str(tmp_path))
    assert get_orbit_cache_dir() == tmp_path / "orbits"
    assert get_orbit_cache_dir(orbit_dir=tmp_path / "custom_orb") == tmp_path / "custom_orb"
    assert get_dem_cache_dir() == tmp_path / "dem"


def test_atomic_write_and_pid_part_path(tmp_path):
    target = tmp_path / "sub" / "file.bin"
    p1 = atomic_part_path(target)
    p2 = atomic_part_path(target)
    assert p1 != p2
    assert f".part.{os.getpid()}." in p1.name

    atomic_write_bytes(target, b"hello")
    assert target.read_bytes() == b"hello"
    # No stray .part files left behind
    assert list(target.parent.glob("*.part.*")) == []

    atomic_write_text(target, "updated")
    assert target.read_text(encoding="utf-8") == "updated"
