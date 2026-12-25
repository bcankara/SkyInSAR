# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Tests for skyinsar.dem."""

from __future__ import annotations

import logging
import urllib.error
import zipfile
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from affine import Affine

from skyinsar.dem import (
    check_dem_nan,
    fetch_glo30_tiles,
    glo30_tile_id,
    prepare_dem,
    required_glo30_tiles,
)
from skyinsar.grid import read_grid


def _make_grid(
    tmp_path, make_geotiff, x0=10.95, y0=45.05, res=0.002, width=50, height=50, crs="EPSG:4326"
):
    tif = make_geotiff(
        tmp_path / "grid_ref.tif",
        np.zeros((height, width), dtype=np.float32),
        transform=Affine(res, 0.0, x0, 0.0, -res, y0),
        crs=crs,
    )
    return read_grid(tif)


class TestGlo30Naming:
    def test_tile_ids_all_hemispheres(self):
        assert glo30_tile_id(44, 10) == "Copernicus_DSM_COG_10_N44_00_E010_00_DEM"
        assert glo30_tile_id(-12, -77) == "Copernicus_DSM_COG_10_S12_00_W077_00_DEM"

    def test_required_tiles_across_boundary(self):
        tiles = required_glo30_tiles((10.8, 44.8, 11.2, 45.2))
        assert tiles == [
            "Copernicus_DSM_COG_10_N44_00_E010_00_DEM",
            "Copernicus_DSM_COG_10_N44_00_E011_00_DEM",
            "Copernicus_DSM_COG_10_N45_00_E010_00_DEM",
            "Copernicus_DSM_COG_10_N45_00_E011_00_DEM",
        ]


class TestMultiTileMosaic:
    def test_merge_and_single_reproject_has_zero_seam_artifacts(self, tmp_path, make_geotiff):
        grid = _make_grid(
            tmp_path, make_geotiff, x0=10.98, y0=44.52, res=0.001, width=40, height=20
        )
        tile_dir = tmp_path / "dem_tiles"
        tile_dir.mkdir()

        src_res = 0.0005
        for name, lon0 in (("west.tif", 10.95), ("east.tif", 11.00)):
            w, h = 100, 100
            xs = lon0 + (np.arange(w) + 0.5) * src_res
            ys = 44.54 - (np.arange(h) + 0.5) * src_res
            yy, xx = np.meshgrid(ys, xs, indexing="ij")
            ramp = np.rint(500.0 + 1000.0 * (xx - 10.95) + 500.0 * (44.54 - yy)).astype(np.int16)
            make_geotiff(
                tile_dir / name,
                ramp,
                transform=Affine(src_res, 0.0, lon0, 0.0, -src_res, 44.54),
                crs="EPSG:4326",
                nodata=-32768,
            )

        dem, datum, names = prepare_dem(grid, tile_dir)
        assert dem.dtype == np.float32
        assert dem.shape == (grid.length, grid.width)
        assert datum == "unknown"
        assert set(names) == {"west.tif", "east.tif"}
        assert np.all(np.isfinite(dem))
        assert np.any(np.abs(dem - np.rint(dem)) > 1e-3)

    def test_zip_archive_extraction(self, tmp_path, make_geotiff):
        grid = _make_grid(tmp_path, make_geotiff, x0=10.1, y0=44.5, res=0.001, width=10, height=10)
        raw_tif = make_geotiff(
            tmp_path / "staging" / "tile_a.tif",
            np.full((30, 30), 250.5, dtype=np.float32),
            transform=Affine(0.001, 0.0, 10.09, 0.0, -0.001, 44.51),
            crs="EPSG:4326",
        )
        zpath = tmp_path / "dem_archive.zip"
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.write(raw_tif, arcname="nested/tile_a.tif")

        dem, _, names = prepare_dem(grid, zpath)
        assert names == ["tile_a.tif"]
        assert np.allclose(dem, 250.5, atol=1e-4)

    def test_local_copernicus_and_nasadem_datum_detection(self, tmp_path, make_geotiff):
        grid = _make_grid(tmp_path, make_geotiff, x0=10.1, y0=44.5, res=0.001, width=10, height=10)
        cop_path = make_geotiff(
            tmp_path / "cop" / "Copernicus_DSM_COG_10_N44_00_E010_00_DEM.tif",
            np.full((30, 30), 300.0, dtype=np.float32),
            transform=Affine(0.001, 0.0, 10.09, 0.0, -0.001, 44.51),
            crs="EPSG:4326",
        )
        _, datum_cop, _ = prepare_dem(grid, cop_path)
        assert datum_cop == "EGM2008"

        nasa_path = make_geotiff(
            tmp_path / "nasa" / "NASADEM_HGT_n40e035.tif",
            np.full((30, 30), 300.0, dtype=np.float32),
            transform=Affine(0.001, 0.0, 10.09, 0.0, -0.001, 44.51),
            crs="EPSG:4326",
        )
        _, datum_nasa, _ = prepare_dem(grid, nasa_path)
        assert datum_nasa == "EGM96"

        generic_path = make_geotiff(
            tmp_path / "other" / "custom_dem.tif",
            np.full((30, 30), 300.0, dtype=np.float32),
            transform=Affine(0.001, 0.0, 10.09, 0.0, -0.001, 44.51),
            crs="EPSG:4326",
        )
        _, datum_generic, _ = prepare_dem(grid, generic_path)
        assert datum_generic == "unknown"


class TestGlo30CoastalAndOffline:
    def test_coastal_ocean_tile_skipped_and_listed_tile_failure_raises(
        self, tmp_path, make_geotiff
    ):
        land_id = glo30_tile_id(44, 10)
        ocean_id = glo30_tile_id(44, 11)
        cache_root = tmp_path / "cache"

        land_tif = make_geotiff(
            tmp_path / "src_land.tif",
            np.full((20, 20), 120.0, dtype=np.float32),
            transform=Affine(0.005, 0.0, 10.9, 0.0, -0.005, 44.6),
            crs="EPSG:4326",
        )
        land_bytes = land_tif.read_bytes()

        def fake_urlopen(req, timeout=60.0):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            cm = MagicMock()
            if url.endswith("tileList.txt"):
                cm.__enter__.return_value.read.return_value = f"{land_id}\n".encode()
                return cm
            if land_id in url:
                cm.__enter__.return_value.read.return_value = land_bytes
                return cm
            raise AssertionError(f"Unexpected URL requested (ocean tile should be skipped): {url}")

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            paths, skipped = fetch_glo30_tiles(
                (10.95, 44.52, 11.05, 44.58),
                cache_dir=cache_root,
                offline=False,
            )

        assert [p.name for p in paths] == [f"{land_id}.tif"]
        assert skipped == [ocean_id]

        cache_root2 = tmp_path / "cache2"
        glo_dir = cache_root2 / "dem" / "glo30"
        glo_dir.mkdir(parents=True)
        (glo_dir / "tileList.txt").write_text(f"{land_id}\n", encoding="utf-8")

        with patch(
            "urllib.request.urlopen",
            side_effect=urllib.error.URLError("simulated outage"),
        ):
            with pytest.raises(RuntimeError, match="Failed to download Copernicus GLO-30"):
                fetch_glo30_tiles((10.95, 44.52, 10.98, 44.58), cache_dir=cache_root2)

    def test_offline_forbids_network_and_uses_cache(self, tmp_path, make_geotiff):
        grid = _make_grid(tmp_path, make_geotiff, x0=10.1, y0=44.5, res=0.001, width=10, height=10)
        tile_id = glo30_tile_id(44, 10)
        cache_root = tmp_path / "cache"

        with patch("urllib.request.urlopen") as mock_open:
            with pytest.raises(FileNotFoundError, match="Offline mode"):
                prepare_dem(grid, "glo30", cache_dir=cache_root, offline=True)
            mock_open.assert_not_called()

        glo_dir = cache_root / "dem" / "glo30"
        glo_dir.mkdir(parents=True)
        (glo_dir / "tileList.txt").write_text(f"{tile_id}\n", encoding="utf-8")
        make_geotiff(
            glo_dir / f"{tile_id}.tif",
            np.full((30, 30), 333.0, dtype=np.float32),
            transform=Affine(0.001, 0.0, 10.09, 0.0, -0.001, 44.51),
            crs="EPSG:4326",
        )
        with patch("urllib.request.urlopen") as mock_open:
            dem, datum, _ = prepare_dem(grid, "glo30", cache_dir=cache_root, offline=True)
            mock_open.assert_not_called()

        assert datum == "EGM2008"
        assert np.allclose(dem, 333.0, atol=1e-4)


class TestDemNanGuard:
    def test_nan_below_threshold_warns_and_preserves_nan(self, caplog):
        dem = np.full((10, 10), 100.0, dtype=np.float32)
        dem[0, :3] = np.nan
        with caplog.at_level(logging.WARNING):
            frac = check_dem_nan(dem, max_nan_fraction=0.05)
        assert frac == pytest.approx(0.03)
        assert "NaN" in caplog.text
        assert np.isnan(dem[0, 0])

    def test_nan_above_threshold_raises(self):
        dem = np.full((10, 10), 100.0, dtype=np.float32)
        dem[0, :6] = np.nan
        with pytest.raises(ValueError, match="exceeding the 5.0% limit"):
            check_dem_nan(dem, max_nan_fraction=0.05)

    def test_valid_mask_ignores_ocean_nans(self):
        dem = np.full((10, 10), 100.0, dtype=np.float32)
        dem[:4, :] = np.nan
        valid_phase = np.ones((10, 10), dtype=bool)
        valid_phase[:4, :] = False
        assert check_dem_nan(dem, valid_mask=valid_phase, max_nan_fraction=0.05) == 0.0


class TestMosaicLatticeAlignment:
    @pytest.mark.parametrize("offset", [0.0, 0.25, 0.5, 0.75])
    def test_ramp_is_not_shifted_when_stack_is_off_the_dem_lattice(
        self, tmp_path, make_geotiff, offset
    ):
        src_res = 1.0 / 3600.0

        def ramp(lon, lat):
            return 500.0 + 100000.0 * (lon - 10.0) + 50000.0 * (45.0 - lat)

        lon = 10.0 + (np.arange(200) + 0.5) * src_res
        lat = 45.0 - (np.arange(200) + 0.5) * src_res
        xx, yy = np.meshgrid(lon, lat)
        tile = make_geotiff(
            tmp_path / "ramp.tif",
            ramp(xx, yy).astype(np.float32),
            transform=Affine(src_res, 0.0, 10.0, 0.0, -src_res, 45.0),
            crs="EPSG:4326",
        )
        grid = _make_grid(
            tmp_path,
            make_geotiff,
            x0=10.0 + (40 + offset) * src_res,
            y0=45.0 - (40 + offset) * src_res,
            res=2.0 * src_res,
            width=20,
            height=20,
        )

        dem, _, _ = prepare_dem(grid, tile)

        glon = grid.transform.c + (np.arange(grid.width) + 0.5) * grid.transform.a
        glat = grid.transform.f + (np.arange(grid.length) + 0.5) * grid.transform.e
        gx, gy = np.meshgrid(glon, glat)
        assert np.max(np.abs(dem - ramp(gx, gy))) < 0.05


class TestZeroMetreHeights:
    @pytest.mark.parametrize("dtype", [np.float32, np.int16])
    def test_zero_metre_heights_survive_when_tiles_declare_no_nodata(
        self, tmp_path, make_geotiff, dtype
    ):
        heights = np.zeros((40, 40), dtype=dtype)
        heights[:, 20:] = 100
        tile = make_geotiff(
            tmp_path / "coast.tif",
            heights,
            transform=Affine(0.001, 0.0, 10.09, 0.0, -0.001, 44.51),
            crs="EPSG:4326",
        )
        grid = _make_grid(tmp_path, make_geotiff, x0=10.1, y0=44.5, res=0.001, width=20, height=20)

        dem, _, _ = prepare_dem(grid, tile)

        assert np.all(np.isfinite(dem))
        assert np.all(dem[:, :9] == 0.0)
        assert np.all(dem[:, 11:] == 100.0)

    def test_area_between_tiles_stays_nan(self, tmp_path, make_geotiff):
        tile_dir = tmp_path / "tiles"
        tile_dir.mkdir()
        for name, west in (("a.tif", 10.09), ("b.tif", 10.13)):
            make_geotiff(
                tile_dir / name,
                np.zeros((40, 20), dtype=np.float32),
                transform=Affine(0.001, 0.0, west, 0.0, -0.001, 44.51),
                crs="EPSG:4326",
            )
        grid = _make_grid(tmp_path, make_geotiff, x0=10.1, y0=44.5, res=0.001, width=40, height=20)

        dem, _, _ = prepare_dem(grid, tile_dir)

        assert np.all(dem[:, :9] == 0.0)
        assert np.all(np.isnan(dem[:, 11:29]))
        assert np.all(dem[:, 31:] == 0.0)

    @pytest.mark.parametrize("collar_first", [True, False])
    def test_zero_collar_does_not_hide_the_overlapping_tile(
        self, tmp_path, make_geotiff, collar_first
    ):
        tile_dir = tmp_path / "tiles"
        tile_dir.mkdir()
        # two untagged tiles that overlap in 10.11-10.13; one has a 0 collar there
        names = ("a.tif", "b.tif") if collar_first else ("b.tif", "a.tif")
        for name, west, collar in zip(names, (10.09, 10.11), (slice(20, 40), None)):
            heights = np.full((40, 40), 800, dtype=np.float32)
            if collar:
                heights[:, collar] = 0
            make_geotiff(
                tile_dir / name,
                heights,
                transform=Affine(0.001, 0.0, west, 0.0, -0.001, 44.51),
                crs="EPSG:4326",
            )
        grid = _make_grid(tmp_path, make_geotiff, x0=10.1, y0=44.5, res=0.001, width=40, height=20)

        dem, _, _ = prepare_dem(grid, tile_dir)

        assert np.all(dem == 800.0)

    def test_untagged_local_dem_with_zeros_warns(self, tmp_path, make_geotiff, caplog):
        heights = np.full((40, 40), 800, dtype=np.float32)
        heights[:, 20:] = 0
        tile = make_geotiff(
            tmp_path / "void.tif",
            heights,
            transform=Affine(0.001, 0.0, 10.09, 0.0, -0.001, 44.51),
            crs="EPSG:4326",
        )
        grid = _make_grid(tmp_path, make_geotiff, x0=10.1, y0=44.5, res=0.001, width=20, height=20)

        with caplog.at_level(logging.WARNING, logger="skyinsar.dem"):
            prepare_dem(grid, tile)

        assert "exactly 0 m" in caplog.text
        assert "% of the DEM mosaic" in caplog.text
        assert "nodata" in caplog.text

    def test_tagged_local_dem_with_zeros_does_not_warn(self, tmp_path, make_geotiff, caplog):
        tile = make_geotiff(
            tmp_path / "sea.tif",
            np.zeros((40, 40), dtype=np.float32),
            transform=Affine(0.001, 0.0, 10.09, 0.0, -0.001, 44.51),
            crs="EPSG:4326",
            nodata=-9999,
        )
        grid = _make_grid(tmp_path, make_geotiff, x0=10.1, y0=44.5, res=0.001, width=20, height=20)

        with caplog.at_level(logging.WARNING, logger="skyinsar.dem"):
            dem, _, _ = prepare_dem(grid, tile)

        assert np.all(dem == 0.0)
        assert "exactly 0 m" not in caplog.text
