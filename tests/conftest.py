# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Shared test fixtures and rasterio synthetic data helpers for skyinsar tests."""

from __future__ import annotations

import datetime as dt
import os
from pathlib import Path

import numpy as np
import pytest
import rasterio
from affine import Affine
from rasterio.crs import CRS

GM = 3.986004418e14


@pytest.fixture(autouse=True)
def _isolate_netrc(monkeypatch, tmp_path_factory):
    """Never let a test read the real ~/.netrc.

    The code reads only ``~/.netrc`` (as MintPy does); in the tests ``NETRC`` names the
    fake file to use instead, and without it ``~/.netrc`` under the test's ``HOME`` is read.
    """
    import skyinsar.api as _api

    original = _api._netrc_candidates
    monkeypatch.setenv("NETRC", str(tmp_path_factory.getbasetemp() / "no-such-netrc"))
    monkeypatch.setattr(
        _api,
        "_netrc_candidates",
        lambda: [Path(os.environ["NETRC"])] if "NETRC" in os.environ else original(),
    )


@pytest.fixture(autouse=True)
def _isolate_locks(monkeypatch, tmp_path_factory):
    """Manifest locks go to the test's temporary directory, not to the user's home."""
    import skyinsar.openeo_client as _oc

    monkeypatch.setattr(_oc, "_lock_dir", lambda: tmp_path_factory.getbasetemp() / "locks")


EOF_TEMPLATE = """<?xml version="1.0" ?>
<Earth_Explorer_File>
  <Data_Block type="xml">
    <List_of_OSVs count="{n}">
{osvs}
    </List_of_OSVs>
  </Data_Block>
</Earth_Explorer_File>
"""

OSV_TEMPLATE = """      <OSV>
        <TAI>TAI={tai}</TAI>
        <UTC>UTC={utc}</UTC>
        <X unit="m">{x}</X><Y unit="m">{y}</Y><Z unit="m">{z}</Z>
        <VX unit="m/s">{vx}</VX><VY unit="m/s">{vy}</VY><VZ unit="m/s">{vz}</VZ>
        <Quality>NOMINAL</Quality>
      </OSV>"""


def write_geotiff(
    path: str | Path,
    data: np.ndarray,
    *,
    transform: Affine,
    crs: str | CRS = "EPSG:4326",
    nodata: float | None = None,
) -> Path:
    """Write a 2D or 3D (bands, height, width) GeoTIFF via rasterio."""
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    arr = np.asarray(data)
    if arr.ndim == 2:
        arr = arr[None, :, :]
    count, height, width = arr.shape
    with rasterio.open(
        dest,
        "w",
        driver="GTiff",
        height=height,
        width=width,
        count=count,
        dtype=arr.dtype,
        crs=CRS.from_user_input(crs),
        transform=transform,
        nodata=nodata,
    ) as dst:
        dst.write(arr)
    return dest


def write_3band_openeo_tif(
    path: str | Path,
    unw: np.ndarray,
    coh: np.ndarray,
    *,
    transform: Affine,
    crs: str | CRS = "EPSG:4326",
    nodata: float | None = None,
) -> Path:
    """Write a synthetic 3-band CDSE openEO GeoTIFF (band 1=wrapped, 2=unw, 3=coh)."""
    unw_f32 = np.asarray(unw, dtype=np.float32)
    coh_f32 = np.asarray(coh, dtype=np.float32)
    wrapped = np.angle(np.exp(1j * np.nan_to_num(unw_f32, nan=0.0))).astype(np.float32)
    stack = np.stack([wrapped, unw_f32, coh_f32], axis=0)
    return write_geotiff(path, stack, transform=transform, crs=crs, nodata=nodata)


def write_eof_file(path: str | Path, orbit) -> Path:
    """Write an ``Orbit`` object to an ESA Earth Explorer XML ``.EOF`` file."""
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    osvs = []
    for i, t in enumerate(orbit.t):
        utc = (orbit.epoch + dt.timedelta(seconds=float(t))).strftime("%Y-%m-%dT%H:%M:%S.%f")
        p, v = orbit.pos[i], orbit.vel[i]
        osvs.append(
            OSV_TEMPLATE.format(
                tai=utc,
                utc=utc,
                x=p[0],
                y=p[1],
                z=p[2],
                vx=v[0],
                vy=v[1],
                vz=v[2],
            )
        )
    dest.write_text(EOF_TEMPLATE.format(n=len(osvs), osvs="\n".join(osvs)), encoding="utf-8")
    return dest


@pytest.fixture
def make_geotiff():
    return write_geotiff


@pytest.fixture
def make_3band_tif():
    return write_3band_openeo_tif


@pytest.fixture
def make_eof():
    return write_eof_file


@pytest.fixture
def circular_orbit():
    """Factory for an analytic circular orbit sampled like a POEORB file.

    By default (``descending=False``), the satellite crosses the equator at
    longitude ``-beta_deg`` flying north (ascending, right-looking for targets
    east of the ground track). With ``descending=True``, it crosses the equator
    at longitude ``+beta_deg`` flying south (descending, right-looking for
    targets west of the ground track).
    """

    def make(
        radius: float = 7_070_000.0,
        beta_deg: float = 5.0,
        span_s: float = 600.0,
        step_s: float = 10.0,
        epoch: dt.datetime = dt.datetime(2025, 11, 25, 15, 30, 0),
        descending: bool = False,
        radial_rate: float = 0.0,
    ):
        from skyinsar.orbit import Orbit

        w = np.sqrt(GM / radius**3)
        sign_dir = -1.0 if descending else 1.0
        lon_plane = np.radians(beta_deg if descending else -beta_deg)
        t = np.arange(-span_s, span_s + step_s / 2, step_s)
        th = sign_dir * w * t
        r_t = radius + radial_rate * t

        cos_l, sin_l = np.cos(lon_plane), np.sin(lon_plane)
        unit_r = np.stack([np.cos(th) * cos_l, np.cos(th) * sin_l, np.sin(th)], 1)
        unit_th = np.stack([-np.sin(th) * cos_l, -np.sin(th) * sin_l, np.cos(th)], 1)
        pos = r_t[:, None] * unit_r
        vel = radial_rate * unit_r + (r_t * sign_dir * w)[:, None] * unit_th
        times = [epoch + dt.timedelta(seconds=float(s)) for s in t]

        def truth(ts):
            ts_arr = np.atleast_1d(np.asarray(ts, dtype=np.float64))
            thq = sign_dir * w * ts_arr
            rq = radius + radial_rate * ts_arr
            return rq[:, None] * np.stack(
                [np.cos(thq) * cos_l, np.cos(thq) * sin_l, np.sin(thq)], 1
            )

        return Orbit(times, pos, vel), truth, epoch, w

    return make


@pytest.fixture(autouse=True)
def _no_provenance_network(monkeypatch):
    """The process provenance fetch must never reach the network in tests."""

    def refuse(url, timeout=10.0):
        raise OSError("network disabled in tests")

    monkeypatch.setattr("skyinsar.provenance._http_get", refuse)
