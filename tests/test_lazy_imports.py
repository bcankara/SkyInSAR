# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""A missing heavy dependency must not stop ``--help`` or ``doctor``."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import skyinsar

SRC = str(Path(__file__).resolve().parent.parent / "src")


def _run_blocked(module: str, code: str) -> subprocess.CompletedProcess:
    """Run ``code`` in a fresh interpreter in which ``import <module>`` fails."""
    env = dict(os.environ, PYTHONPATH=SRC, PYTHONDONTWRITEBYTECODE="1")
    prefix = f"import sys; sys.modules[{module!r}] = None\n"
    return subprocess.run(
        [sys.executable, "-c", prefix + code], capture_output=True, text=True, env=env
    )


def _main(*argv: str) -> str:
    return f"from skyinsar.cli import main; main({list(argv)!r})"


@pytest.mark.parametrize("module", ["numpy", "h5py", "rasterio", "pyproj", "shapely", "openeo"])
def test_doctor_reports_the_missing_dependency(module):
    proc = _run_blocked(module, _main("doctor", "--json"))
    assert proc.returncode == 1, proc.stderr
    rows = {c["name"]: c for c in json.loads(proc.stdout)["checks"]}
    row = rows[f"package:{module}"]
    assert row["status"] == "FAIL" and module in row["message"] and row["hint"]


@pytest.mark.parametrize("module", ["numpy", "h5py", "rasterio", "pyproj", "rich"])
def test_help_works_without_dependency(module):
    proc = _run_blocked(module, _main("--help"))
    assert proc.returncode == 0, proc.stderr
    assert "doctor" in proc.stdout


@pytest.mark.parametrize("module", ["rich", "rasterio"])
def test_doctor_text_output_without_dependency(module):
    proc = _run_blocked(module, _main("doctor"))
    assert proc.returncode == 1, proc.stderr
    assert f"package:{module}" in proc.stdout and "Traceback" not in proc.stderr
    assert "failure" in proc.stdout


def test_public_names_and_submodules_still_resolve():
    code = (
        "import skyinsar\n"
        "assert all(getattr(skyinsar, n) is not None for n in skyinsar.__all__)\n"
        "for n in ('acquisitions', 'config', 'dem', 'geometry', 'grid', 'openeo_client',\n"
        "          'orbit', 'provenance', 'quality', 'reference', 'snap_header', 'writer'):\n"
        "    assert getattr(skyinsar, n).__name__ == 'skyinsar.' + n\n"
        "assert set(skyinsar.__all__) <= set(dir(skyinsar))\n"
    )
    proc = _run_blocked("no_such_module", code)
    assert proc.returncode == 0, proc.stderr


def test_unknown_attribute_raises():
    with pytest.raises(AttributeError):
        skyinsar.no_such_name  # noqa: B018
