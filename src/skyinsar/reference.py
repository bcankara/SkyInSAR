# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""
Reference point for MintPy (``mintpy.reference.lalo``).

By default MintPy picks a random pixel with coherence above 0.85 (``auto``). With
``skyinsar build --ref-lalo LAT LON`` the point is fixed instead:

- :func:`lalo_to_yx` converts it to a pixel of the stack grid with the same rule as
  MintPy (``floor(offset / step + 0.01)``);
- :func:`check_reference_lalo` stops (coded errors) when the point is outside the grid or
  on a pixel without valid phase in every interferogram used; the checks read one pixel of
  every GeoTIFF, nothing else;
- :func:`read_reference_used` returns the point MintPy actually stored (``REF_LAT`` /
  ``REF_LON`` in ``velocity.h5`` or ``inputs/ifgramStack.h5``), for ``skyinsar run``.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import h5py
import numpy as np
import pyproj
import rasterio
from rasterio.windows import Window

from skyinsar.constants import OPENEO_UNW_BAND
from skyinsar.errors import coded
from skyinsar.grid import StackGrid
from skyinsar.quality import read_band_valid

__all__ = [
    "check_reference_lalo",
    "format_reference_line",
    "lalo_to_yx",
    "read_reference_used",
]

def lalo_to_yx(grid: StackGrid, lat: float, lon: float) -> tuple[int, int]:
    """Pixel ``(y, x)`` of ``(lat, lon)`` on ``grid``, may lie outside the grid."""
    if not (math.isfinite(lat) and math.isfinite(lon)):
        raise coded("USAGE-INVALID", "--ref-lalo needs two finite numbers: LAT LON.")
    if abs(lat) > 90 or abs(lon) > 360:
        raise coded(
            "USAGE-INVALID",
            f"--ref-lalo {lat} {lon} is not a latitude/longitude pair (give LAT first, then LON).",
        )
    if grid.is_geographic:
        easting, northing = lon, lat
    else:
        tr = pyproj.Transformer.from_crs("EPSG:4326", grid.crs, always_xy=True)
        easting, northing = tr.transform(lon, lat)
    t = grid.transform
    y = int(math.floor((northing - t.f) / t.e + 0.01))
    x = int(math.floor((easting - t.c) / t.a + 0.01))
    return y, x


def check_reference_lalo(
    grid: StackGrid,
    pairs: Sequence[Any],
    windows: dict[Path, Window],
    lat: float,
    lon: float,
) -> dict[str, Any]:
    """Validate a user reference point and return its record for ``skyinsar_build.json``.

    Raises ``REF-OUTSIDE-GRID`` when the point is not on the stack grid and
    ``REF-INVALID-PIXEL`` unless its pixel has a valid (finite) unwrapped phase in **all**
    of ``pairs``. ``pairs`` are the interferograms used by MintPy (``dropIfgram`` True).

    This is MintPy's own rule: ``reference_point.py`` takes the temporal average of
    ``unwrapPhase`` over the used interferograms and rejects a reference pixel that is NaN
    or 0 in it ("reference y/x have nan value in some dataset"), i.e. a pixel valid in all
    of them (mintpy/reference_point.py, ``mask = ~isnan(stack) & (stack != 0)``). SkyInSAR
    stores no-data as 0, so MintPy's temporal average alone would only catch a pixel with
    no data in any pair; this function therefore checks every pair itself.
    """
    y, x = lalo_to_yx(grid, lat, lon)
    if not (0 <= y < grid.length and 0 <= x < grid.width):
        west, south, east, north = grid.wgs84_bounds()
        raise coded(
            "REF-OUTSIDE-GRID",
            f"Reference point {lat}, {lon} lies outside the stack grid "
            f"(lat {south:.4f} to {north:.4f}, lon {west:.4f} to {east:.4f}).",
        )
    n_valid = 0
    for pair in pairs:
        win = windows[pair.path]
        with rasterio.open(pair.path) as src:
            value = _read_pixel(src, win, y, x)
        if np.isfinite(value):
            n_valid += 1
    n = len(pairs)
    fraction = n_valid / n if n else 0.0
    if n == 0 or n_valid < n:
        raise coded(
            "REF-INVALID-PIXEL",
            f"Reference pixel (y={y}, x={x}) at {lat}, {lon} is valid in {n_valid} of {n} "
            "interferograms; MintPy requires all.",
        )
    lat_c, lon_c = grid.pixel_centers_lonlat(np.array([y]), np.array([x]))
    return {
        "mode": "user",
        "lat": float(lat),
        "lon": float(lon),
        "y": y,
        "x": x,
        "pixel_center_lat": float(lat_c[0, 0]),
        "pixel_center_lon": float(lon_c[0, 0]),
        "valid_pairs": n_valid,
        "total_pairs": n,
        "valid_fraction": round(fraction, 4),
    }


def _read_pixel(src: rasterio.io.DatasetReader, win: Window, y: int, x: int) -> float:
    return float(
        read_band_valid(
            src,
            OPENEO_UNW_BAND,
            Window(col_off=win.col_off + x, row_off=win.row_off, width=1, height=1),
            y,
            y + 1,
        )[0, 0]
    )


def read_reference_used(build_dir: str | Path) -> dict[str, Any] | None:
    """Reference point stored by MintPy: ``velocity.h5`` first, then ``ifgramStack.h5``.

    Returns ``{"lat", "lon", "y", "x", "file"}`` (any missing value None) or None when
    no file carries ``REF_Y``/``REF_X`` or ``REF_LAT``/``REF_LON``.
    """
    root = Path(build_dir)
    for rel in ("velocity.h5", "inputs/ifgramStack.h5"):
        path = root / rel
        if not path.is_file():
            continue
        try:
            with h5py.File(path, "r") as f:
                attrs = {k: _as_str(f.attrs[k]) for k in ("REF_LAT", "REF_LON", "REF_Y", "REF_X")
                         if k in f.attrs}
        except OSError:
            continue
        if not attrs:
            continue

        def num(key: str, cast: Any) -> Any:
            try:
                return cast(float(attrs[key])) if key in attrs else None
            except ValueError:
                return None

        return {
            "lat": num("REF_LAT", float),
            "lon": num("REF_LON", float),
            "y": num("REF_Y", int),
            "x": num("REF_X", int),
            "file": rel,
        }
    return None


def _as_str(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def format_reference_line(ref: dict[str, Any] | None) -> str:
    """One console line for ``skyinsar run``."""
    if ref is None:
        return "Reference point: not found in the MintPy outputs."
    lat, lon = ref.get("lat"), ref.get("lon")
    where = "n/a" if lat is None or lon is None else f"{lat:.5f} N, {lon:.5f} E"
    yx = "" if ref.get("y") is None else f" (y={ref['y']}, x={ref['x']})"
    return f"Reference point used by MintPy: {where}{yx}."
