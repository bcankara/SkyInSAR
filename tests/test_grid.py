# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Tests for skyinsar.grid."""

from __future__ import annotations

import numpy as np
import pyproj
import pytest
import rasterio
from affine import Affine

from skyinsar.grid import (
    compute_common_grid,
    discover_pair_tiffs,
    extract_dates_from_filename,
    on_common_lattice,
    read_band_chunk,
    read_grid,
)

RES = 0.0002


class TestDateDiscovery:
    def test_extract_dates_variants(self):
        assert extract_dates_from_filename(
            "phase_coh_20251124T035010_20251130T034907.tif"
        ) == ("20251124", "20251130")
        assert extract_dates_from_filename("20251124_20251130.tif") == ("20251124", "20251130")
        assert extract_dates_from_filename("dem.tif") is None

    def test_discover_pair_tiffs_sorts_and_validates(self, tmp_path):
        for name in (
            "phase_coh_20251201T153418_20251207T153520.tif",
            "phase_coh_20251125T153521_20251201T153418.tif",
            "unrelated.tif",
        ):
            (tmp_path / name).write_bytes(b"x")
        pairs = discover_pair_tiffs(tmp_path)
        assert [(p.date1, p.date2) for p in pairs] == [
            ("20251125", "20251201"),
            ("20251201", "20251207"),
        ]

    def test_reversed_dates_raise(self, tmp_path):
        (tmp_path / "phase_coh_20251207T153520_20251125T153521.tif").write_bytes(b"x")
        with pytest.raises(ValueError, match="Invalid pair date order"):
            discover_pair_tiffs(tmp_path)

    def test_duplicate_pair_raises(self, tmp_path):
        (tmp_path / "a_20251125_20251201.tif").write_bytes(b"x")
        (tmp_path / "b_20251125_20251201.tif").write_bytes(b"x")
        with pytest.raises(ValueError, match="Duplicate interferogram pair"):
            discover_pair_tiffs(tmp_path)


class TestGridAndCrs:
    def test_geographic_and_utm_properties(self, tmp_path, make_geotiff):
        geo_tif = make_geotiff(
            tmp_path / "geo.tif",
            np.zeros((10, 12), dtype=np.float32),
            transform=Affine(RES, 0.0, 10.4, 0.0, -RES, 44.9),
            crs="EPSG:4326",
        )
        g = read_grid(geo_tif)
        assert g.is_geographic is True
        assert g.epsg == 4326
        assert g.utm_zone is None
        assert g.x_unit == "degrees"
        assert g.y_unit == "degrees"

        utm_tif = make_geotiff(
            tmp_path / "utm.tif",
            np.zeros((10, 12), dtype=np.float32),
            transform=Affine(20.0, 0.0, 700_000.0, 0.0, -20.0, 4_530_000.0),
            crs="EPSG:32636",
        )
        u = read_grid(utm_tif)
        assert u.is_geographic is False
        assert u.epsg == 32636
        assert u.utm_zone == "36N"
        assert u.x_unit == "meters"
        assert u.y_unit == "meters"

        lat, lon = u.pixel_centers_lonlat()
        assert lat.shape == (10, 12)
        assert lon.shape == (10, 12)
        xform = pyproj.Transformer.from_crs("EPSG:32636", "EPSG:4326", always_xy=True)
        exp_lon, exp_lat = xform.transform(700_010.0, 4_529_990.0)
        assert lat[0, 0] == pytest.approx(exp_lat, abs=1e-9)
        assert lon[0, 0] == pytest.approx(exp_lon, abs=1e-9)

    def test_common_grid_value_preserving_intersection(self, tmp_path, make_3band_tif):
        rng = np.random.default_rng(7)
        full_unw = rng.normal(size=(30, 40)).astype(np.float32)
        full_coh = rng.uniform(0.1, 0.9, size=(30, 40)).astype(np.float32)
        x0, y0 = 10.0, 45.0
        cuts = {
            "20251125_20251201": (0, 0, 30, 36),
            "20251125_20251207": (2, 4, 28, 40),
        }
        paths = []
        for name, (r0, c0, r1, c1) in cuts.items():
            p = make_3band_tif(
                tmp_path / f"{name}.tif",
                full_unw[r0:r1, c0:c1],
                full_coh[r0:r1, c0:c1],
                transform=Affine(RES, 0.0, x0 + c0 * RES, 0.0, -RES, y0 - r0 * RES),
                crs="EPSG:4326",
            )
            paths.append(p)

        grid, windows = compute_common_grid(paths)
        assert grid.common_lattice is True
        assert (grid.length, grid.width) == (26, 32)
        for p in paths:
            with rasterio.open(p) as src:
                unw = read_band_chunk(src, 2, windows[p], 0, grid.length)
                coh = read_band_chunk(src, 3, windows[p], 0, grid.length)
            np.testing.assert_array_equal(unw, full_unw[2:28, 4:36])
            np.testing.assert_array_equal(coh, full_coh[2:28, 4:36])

    def test_crs_mismatch_raises(self, tmp_path, make_3band_tif):
        a = np.ones((10, 10), dtype=np.float32)
        p1 = make_3band_tif(
            tmp_path / "20251125_20251201.tif",
            a,
            a,
            transform=Affine(RES, 0.0, 10.0, 0.0, -RES, 45.0),
            crs="EPSG:4326",
        )
        p2 = make_3band_tif(
            tmp_path / "20251201_20251207.tif",
            a,
            a,
            transform=Affine(20.0, 0.0, 700_000.0, 0.0, -20.0, 4_530_000.0),
            crs="EPSG:32636",
        )
        with pytest.raises(ValueError, match="CRS mismatch"):
            compute_common_grid([p1, p2])

    def test_subpixel_shift_rejected_by_default(self, tmp_path, make_3band_tif):
        a = np.ones((10, 10), dtype=np.float32)
        p1 = make_3band_tif(
            tmp_path / "20251125_20251201.tif",
            a,
            a,
            transform=Affine(RES, 0.0, 10.0, 0.0, -RES, 45.0),
            crs="EPSG:4326",
        )
        p2 = make_3band_tif(
            tmp_path / "20251201_20251207.tif",
            a,
            a,
            transform=Affine(RES, 0.0, 10.0 + 0.5 * RES, 0.0, -RES, 45.0),
            crs="EPSG:4326",
        )
        assert not on_common_lattice([read_grid(p1), read_grid(p2)])
        with pytest.raises(ValueError, match="common pixel grid"):
            compute_common_grid([p1, p2], require_common_lattice=True)

    def test_fewer_than_three_bands_raises(self, tmp_path, make_geotiff):
        p = make_geotiff(
            tmp_path / "20251125_20251201.tif",
            np.ones((10, 10), dtype=np.float32),
            transform=Affine(RES, 0.0, 10.0, 0.0, -RES, 45.0),
            crs="EPSG:4326",
        )
        with pytest.raises(ValueError, match="at least 3 bands"):
            compute_common_grid([p], min_bands=3)
