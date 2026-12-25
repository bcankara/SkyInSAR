# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Tests for the orthometric -> ellipsoidal height conversion (dem.py / geometry.py)."""

from __future__ import annotations

import os

import numpy as np
import pyproj
import pytest
from affine import Affine

from skyinsar.dem import (
    DemHeights,
    HeightConverter,
    make_height_converter,
    normalise_vertical_datum,
    prepare_dem,
)
from skyinsar.errors import SkyInsarError
from skyinsar.geometry import compute_stack_geometry
from skyinsar.grid import read_grid

UNDULATION = 45.0


class _FakeTransformer:
    """Stands in for a pyproj transformer: ``h = H + N`` or a no-op (grid missing)."""

    def __init__(self, n: float) -> None:
        self.n = n

    def transform(self, x, y, z):
        return x, y, np.asarray(z, dtype=np.float64) + self.n


def _patch_from_crs(monkeypatch, n: float, seen: list | None = None):
    def fake(crs_from, crs_to, always_xy=True):
        if seen is not None:
            seen.append((crs_from, crs_to))
        return _FakeTransformer(n)

    monkeypatch.setattr(pyproj.Transformer, "from_crs", staticmethod(fake))


class TestVerticalDatumLabels:
    @pytest.mark.parametrize(
        "label,expected",
        [
            ("EGM2008", "EGM2008"),
            ("egm08 height", "EGM2008"),
            ("EGM96", "EGM96"),
            ("ellipsoid", "ellipsoid"),
            ("WGS84 ellipsoidal", "ellipsoid"),
            ("unknown", "unknown"),
            (None, "unknown"),
        ],
    )
    def test_normalise(self, label, expected):
        assert normalise_vertical_datum(label) == expected


class TestMakeHeightConverter:
    def test_egm2008_applies_undulation_with_correct_vertical_crs(self, monkeypatch):
        seen: list = []
        _patch_from_crs(monkeypatch, UNDULATION, seen)
        conv = make_height_converter("EGM2008", offline=True)
        assert conv.applied and conv.model == "EGM2008"
        assert seen[0] == ("EPSG:4326+3855", "EPSG:4979")
        lat = np.array([40.0, 40.1])
        out = conv(lat, np.array([15.0, 15.1]), np.array([10.0, np.nan]))
        assert out[0] == pytest.approx(10.0 + UNDULATION)
        assert np.isnan(out[1])

    def test_egm96_uses_egm96_vertical_crs(self, monkeypatch):
        seen: list = []
        _patch_from_crs(monkeypatch, UNDULATION, seen)
        make_height_converter("EGM96", offline=True)
        assert seen[0][0] == "EPSG:4326+5773"

    def test_missing_grid_raises_coded_error(self, monkeypatch):
        _patch_from_crs(monkeypatch, 0.0)  # PROJ ballpark no-op
        with pytest.raises(SkyInsarError) as exc:
            make_height_converter("EGM2008", offline=True)
        assert exc.value.code == "GEOID-UNAVAILABLE"

    def test_network_state_is_restored(self, monkeypatch):
        _patch_from_crs(monkeypatch, UNDULATION)
        before = pyproj.network.is_network_enabled()
        conv = make_height_converter("EGM2008", offline=False)
        conv(np.array(40.0), np.array(15.0), np.array(1.0))
        assert pyproj.network.is_network_enabled() == before

    @pytest.mark.parametrize("env_on", [True, False])
    def test_offline_disables_proj_network_even_when_env_enabled(self, monkeypatch, env_on):
        """PROJ_NETWORK=ON semantics: offline must still switch the network off."""
        state = {"on": env_on}
        seen: dict = {}

        class _Probe(_FakeTransformer):
            def transform(self, x, y, z):
                seen.setdefault("during", []).append(state["on"])
                return super().transform(x, y, z)

        monkeypatch.setattr(pyproj.network, "is_network_enabled", lambda: state["on"])
        monkeypatch.setattr(
            pyproj.network, "set_network_enabled", lambda active=None: state.update(on=active)
        )
        monkeypatch.setattr(
            pyproj.Transformer, "from_crs", staticmethod(lambda *a, **k: _Probe(UNDULATION))
        )
        conv = make_height_converter("EGM2008", offline=True)
        conv(np.array(40.0), np.array(15.0), np.array(1.0))
        assert seen["during"] == [False, False]  # probe and the real lookup
        assert state["on"] is env_on  # previous state restored afterwards

        state["on"] = False
        conv = make_height_converter("EGM2008", offline=False)
        conv(np.array(40.0), np.array(15.0), np.array(1.0))
        assert seen["during"][2:] == [True, True]
        assert state["on"] is False

    def test_ellipsoid_unknown_and_opt_out_are_recorded_not_applied(self, caplog):
        conv = make_height_converter("ellipsoid")
        assert not conv.applied and "not needed" in conv.correction
        conv = make_height_converter("unknown")
        assert not conv.applied and "unknown" in conv.correction
        conv = make_height_converter("EGM2008", apply_geoid=False)
        assert not conv.applied and "disabled" in conv.correction
        h = np.array([3.0])
        assert conv(np.array([1.0]), np.array([1.0]), h)[0] == 3.0

    @pytest.mark.skipif(
        os.environ.get("SKYINSAR_TEST_GEOID_NETWORK") != "1",
        reason="set SKYINSAR_TEST_GEOID_NETWORK=1 to fetch the real EGM2008 grid via PROJ",
    )
    def test_real_egm2008_grid_lookup(self):  # pragma: no cover
        conv = make_height_converter("EGM2008")
        n = conv(np.array(45.0), np.array(10.0), np.array(0.0))
        assert abs(float(n)) > 5.0  # generic land point, large undulation


class TestPrepareDemKeepsOrthometric:
    def test_height_unchanged_and_datum_carried(self, tmp_path, make_geotiff):
        grid_tif = make_geotiff(
            tmp_path / "grid.tif",
            np.zeros((20, 20), dtype=np.float32),
            transform=Affine(0.002, 0.0, 10.95, 0.0, -0.002, 45.05),
            crs="EPSG:4326",
        )
        grid = read_grid(grid_tif)
        tile = make_geotiff(
            tmp_path / "Copernicus_DSM_COG_10_N45_00_E010_00_DEM.tif",
            np.full((100, 100), 123.0, dtype=np.float32),
            transform=Affine(0.001, 0.0, 10.9, 0.0, -0.001, 45.1),
            crs="EPSG:4326",
        )
        dem, datum, _ = prepare_dem(grid, tile)
        assert datum == "EGM2008"
        assert isinstance(dem, DemHeights) and dem.vertical_datum == "EGM2008"
        assert dem[5:10, 5:10] == pytest.approx(123.0)  # no geoid added to the output
        assert np.asarray(dem[2:4]).dtype == np.float32


class TestGeometryUsesEllipsoidalHeights:
    def _setup(self, tmp_path, circular_orbit, make_geotiff):
        grid_tif = make_geotiff(
            tmp_path / "grid.tif",
            np.zeros((12, 16), dtype=np.float32),
            transform=Affine(0.0005, 0.0, 0.0, 0.0, -0.0005, 0.01),
            crs="EPSG:4326",
        )
        grid = read_grid(grid_tif)
        ref_orbit, _, epoch, _ = circular_orbit(radius=7_070_000.0)
        sec_orbit, *_ = circular_orbit(radius=7_070_100.0)
        common = {
            "orbit_direction": "ASCENDING",
            "platform": "S1A",
            "burst_id": 1,
            "sub_swath": "IW2",
            "relative_orbit": 1,
            "start_time": epoch.isoformat(),
            "azimuth_time": epoch.isoformat(),
            "parent_product": "",
        }
        table = [dict(common, date="20251125"), dict(common, date="20251201")]
        orbits = {"20251125": (ref_orbit, "ref.EOF"), "20251201": (sec_orbit, "sec.EOF")}
        return grid, table, orbits

    def test_orthometric_plus_geoid_equals_ellipsoidal_input(
        self, tmp_path, circular_orbit, make_geotiff, monkeypatch
    ):
        grid, table, orbits = self._setup(tmp_path, circular_orbit, make_geotiff)
        _patch_from_crs(monkeypatch, UNDULATION)
        dem_ortho = np.full((12, 16), 100.0, dtype=np.float32)
        kw = dict(row_chunk=5, baseline_step=4)

        corrected = compute_stack_geometry(
            grid, dem_ortho.copy(), table, orbits, dem_datum="EGM2008", offline=True, **kw
        )
        expected = compute_stack_geometry(
            grid, dem_ortho + np.float32(UNDULATION), table, orbits, dem_datum="ellipsoid", **kw
        )
        uncorrected = compute_stack_geometry(
            grid, dem_ortho.copy(), table, orbits, dem_datum="ellipsoid", **kw
        )

        for key in ("slant_range", "incidence", "azimuth"):
            assert np.allclose(corrected[key], expected[key], atol=1e-3, equal_nan=True)
        # The ground point moves up by N, so the slant range shrinks by ~N*cos(inc).
        d_range = uncorrected["slant_range"] - corrected["slant_range"]
        inc = np.radians(corrected["incidence"])
        assert np.allclose(d_range, UNDULATION * np.cos(inc), atol=0.5)
        for a_c, a_e in zip(corrected["acquisitions"], expected["acquisitions"]):
            assert a_c["bperp_mean"] == pytest.approx(a_e["bperp_mean"], abs=1e-3)

        assert corrected["geoid"]["model"] == "EGM2008"
        assert corrected["scene"]["GEOID_MODEL"] == "EGM2008"
        assert "applied" in corrected["scene"]["GEOID_CORRECTION"]
        assert uncorrected["scene"]["GEOID_MODEL"] == "none"

    def test_datum_taken_from_prepare_dem_array_and_input_not_modified(
        self, tmp_path, circular_orbit, make_geotiff, monkeypatch
    ):
        grid, table, orbits = self._setup(tmp_path, circular_orbit, make_geotiff)
        _patch_from_crs(monkeypatch, UNDULATION)
        dem = np.full((12, 16), 100.0, dtype=np.float32).view(DemHeights).with_datum("EGM2008")
        res = compute_stack_geometry(grid, dem, table, orbits, offline=True, baseline_step=4)
        assert res["geoid"]["model"] == "EGM2008"
        assert np.all(np.asarray(dem) == 100.0)

    def test_missing_grid_stops_geometry(
        self, tmp_path, circular_orbit, make_geotiff, monkeypatch
    ):
        grid, table, orbits = self._setup(tmp_path, circular_orbit, make_geotiff)
        _patch_from_crs(monkeypatch, 0.0)
        with pytest.raises(SkyInsarError) as exc:
            compute_stack_geometry(
                grid,
                np.full((12, 16), 100.0, dtype=np.float32),
                table,
                orbits,
                dem_datum="EGM2008",
                offline=True,
            )
        assert exc.value.code == "GEOID-UNAVAILABLE"

    def test_explicit_converter_is_used(self, tmp_path, circular_orbit, make_geotiff):
        grid, table, orbits = self._setup(tmp_path, circular_orbit, make_geotiff)
        conv = HeightConverter("EGM2008", "applied (test)", _FakeTransformer(UNDULATION))
        res = compute_stack_geometry(
            grid,
            np.full((12, 16), 100.0, dtype=np.float32),
            table,
            orbits,
            height_converter=conv,
            baseline_step=4,
        )
        assert res["scene"]["GEOID_CORRECTION"] == "applied (test)"
