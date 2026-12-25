# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Build a small synthetic stack and run real MintPy on it up to the velocity step."""

from __future__ import annotations

from pathlib import Path

import h5py
import numpy as np
import pytest
import rasterio

from skyinsar.api import run_mintpy
from skyinsar.writer import build_stack
from tests.test_writer import _setup_synthetic_stack

pytest.importorskip("mintpy", reason="MintPy is not installed")


def test_build_then_mintpy_velocity(
    tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
):
    raw_dir, orbit_dir, dem_tif, _ = _setup_synthetic_stack(
        tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
    )
    # Keep the chain d1-d2, d2-d3 only. MintPy 1.6 quick_overview fails on a stack with a
    # single interferogram triplet (empty closure histogram); without a triplet it is skipped.
    sorted(raw_dir.glob("*.tif"))[1].unlink()
    # The fixture's phase is constant in space, which is all zero after referencing and so
    # leaves MintPy nothing to invert: add a ramp.
    for path in raw_dir.glob("*.tif"):
        with rasterio.open(path, "r+") as tif:
            unw = tif.read(2)
            valid = np.isfinite(unw) & (unw != tif.nodata)
            ramp = np.arange(unw.size, dtype=np.float32).reshape(unw.shape) * 0.01
            tif.write(np.where(valid, unw + ramp, unw), 2)

    out_dir = tmp_path / "mintpy_out"
    build_stack(
        raw_dir,
        out_dir,
        dem=dem_tif,
        orbit_dir=orbit_dir,
        offline=True,
        # the synthetic coherence (mean below 0.9) is below MintPy's automatic reference limit
        ref_lalo=(0.0145, 0.2055),
        # no troposphere: the default (opera) needs an Earthdata login and a download
        mintpy_options={"troposphericDelay.method": "no"},
    )

    result = run_mintpy(out_dir, end="velocity", stream=False)

    assert result["returncode"] == 0
    assert result["velocity"] is not None
    with h5py.File(Path(result["velocity"]), "r") as f:
        velocity = f["velocity"][:]
    assert velocity.shape == (16, 20)
    assert np.isfinite(velocity).all()
    assert np.count_nonzero(velocity) > 300  # the ramp was inverted, not masked away
