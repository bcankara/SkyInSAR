# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Tests for skyinsar.geometry (frames, LOS angles, baselines, slant range, UTM, DEM NaN)."""

from __future__ import annotations

import numpy as np
import pyproj
import pytest
from affine import Affine

from skyinsar.constants import WGS84_A, WGS84_E2
from skyinsar.geometry import (
    along_track_baseline,
    compute_ncorrlooks,
    compute_stack_geometry,
    ecef_to_llh,
    ellipsoid_radius_at_lat,
    heading_at,
    llh_to_ecef,
    los_angles,
    perpendicular_baseline,
)
from skyinsar.grid import read_grid


def mintpy_azimuth_from_heading(heading: float) -> float:
    """MintPy's heading2azimuth_angle for right-looking sensors."""
    az = (heading - 90.0) * -1.0
    return float(az - np.round(az / 360.0) * 360.0)


class TestFramesAndGeodesy:
    def test_equator_pole_and_ecef_roundtrip(self):
        p_eq = llh_to_ecef(np.array(0.0), np.array(0.0), np.array(0.0))
        assert np.allclose(p_eq, [WGS84_A, 0.0, 0.0])
        b = WGS84_A * np.sqrt(1 - WGS84_E2)
        assert np.allclose(
            llh_to_ecef(np.array(90.0), np.array(0.0), np.array(0.0)),
            [0.0, 0.0, b],
            atol=1e-6,
        )

        # Roundtrip at mid-latitude satellite altitude
        p_sat = llh_to_ecef(np.array(45.07), np.array(10.46), np.array(695_000.0))
        lat, lon, h = ecef_to_llh(p_sat)
        assert lat == pytest.approx(45.07, abs=1e-9)
        assert lon == pytest.approx(10.46, abs=1e-9)
        assert h == pytest.approx(695_000.0, abs=1e-4)

    def test_heading_north_and_geodetic_mid_latitude(self):
        pos_eq = np.array([7.0e6, 0.0, 0.0])
        assert heading_at(pos_eq, np.array([0.0, 0.0, 7500.0])) == pytest.approx(0.0, abs=1e-9)
        assert heading_at(pos_eq, np.array([0.0, 0.0, -7500.0])) == pytest.approx(180.0)

        # At 45 deg geodetic latitude, a velocity purely along the geodetic north
        # tangent must yield heading == 0 deg (geocentric latitude would deviate).
        pos_mid = llh_to_ecef(np.array(45.0), np.array(10.0), np.array(700_000.0))
        lat_r, lon_r = np.radians(45.0), np.radians(10.0)
        geodetic_north = np.array(
            [-np.sin(lat_r) * np.cos(lon_r), -np.sin(lat_r) * np.sin(lon_r), np.cos(lat_r)]
        )
        assert heading_at(pos_mid, 7500.0 * geodetic_north) == pytest.approx(0.0, abs=1e-9)

    def test_ncorrlooks(self):
        n_iw2 = compute_ncorrlooks(4, 1, "IW2")
        assert 1.5 < n_iw2 < 2.2
        assert compute_ncorrlooks(1, 1, "IW2") == pytest.approx(1.0)
        assert compute_ncorrlooks(4, 1, "IW1") > compute_ncorrlooks(4, 1, "IW3")


class TestLosAngles:
    def _target(self):
        return llh_to_ecef(np.array(0.0), np.array(0.0), np.array(0.0))

    def test_ascending_right_looking(self):
        target = self._target()
        east, up = np.array([0.0, 1.0, 0.0]), np.array([1.0, 0.0, 0.0])
        sat = target + 700e3 * up - 500e3 * east
        inc, az = los_angles(target, sat, np.array(0.0), np.array(0.0))
        assert inc == pytest.approx(np.degrees(np.arctan2(500.0, 700.0)))
        assert az == pytest.approx(90.0)
        assert az == pytest.approx(mintpy_azimuth_from_heading(0.0))

    def test_descending_right_looking(self):
        target = self._target()
        east, up = np.array([0.0, 1.0, 0.0]), np.array([1.0, 0.0, 0.0])
        sat = target + 700e3 * up + 500e3 * east
        _, az = los_angles(target, sat, np.array(0.0), np.array(0.0))
        assert az == pytest.approx(-90.0)
        assert az == pytest.approx(mintpy_azimuth_from_heading(180.0))


class TestPerpendicularBaselineSignConvention:
    """Lock the MintPy DEM-error sign convention (Bperp = +B_geom) with synthetic tests."""

    def test_mintpy_sign_convention(self):
        target = np.array([0.0, 0.0, 0.0])
        ref = np.array([0.0, 0.0, 1000.0])
        sec = ref + np.array([10.0, 0.0, 5.0])
        bperp, bpar = perpendicular_baseline(target, ref, np.array([0.0, 1.0, 0.0]), sec)
        assert bpar == pytest.approx(-5.0)
        assert bperp == pytest.approx(10.0)
        bperp_rev, _ = perpendicular_baseline(target, ref, np.array([0.0, -1.0, 0.0]), sec)
        assert bperp_rev == pytest.approx(-10.0)

    @pytest.mark.parametrize(
        "base", [[30.0, 0.0, 60.0], [30.0, 40.0, 60.0], [0.0, 40.0, 1.0]]
    )
    def test_along_track_component_does_not_bias_dem_error(self, base):
        """Ray-trace with a non-zero along-track baseline.

        MintPy's model dz_hat = d * R * sin(theta) / Bperp must recover dz = 10 m.
        The previous sqrt(|B|^2 - Bpar^2) value contains the along-track part and
        does not (8.28 m for [30, 40, 60], 0.14 m for [0, 40, 1]).
        """
        th = np.radians(35.0)
        rng = 850e3
        p0 = np.zeros(3)
        look_dir = np.array([np.sin(th), 0.0, -np.cos(th)])  # satellite -> ground
        s1 = p0 - rng * look_dir
        v1 = np.array([0.0, 7500.0, 0.0])  # along-track = +y
        b = np.array(base)
        s2 = s1 + b
        dz = 10.0
        lhat = -look_dir
        up = np.array([0.0, 0.0, 1.0])
        nperp = up - (up @ lhat) * lhat
        nperp /= np.linalg.norm(nperp)
        p = p0 + dz / np.sin(th) * nperp
        res = (np.linalg.norm(s2 - p) - np.linalg.norm(s1 - p)) - (
            np.linalg.norm(s2 - p0) - np.linalg.norm(s1 - p0)
        )
        d = -res
        bperp, bpar = perpendicular_baseline(p0, s1, v1, s2)
        assert d * rng * np.sin(th) / float(bperp) == pytest.approx(dz, abs=1e-3)
        # old definition: includes the along-track part, so it is biased
        old = np.sqrt(max(b @ b - float(bpar) ** 2, 0.0)) * np.sign(bperp)
        if b[1] != 0.0:
            assert abs(d * rng * np.sin(th) / old - dz) > 0.1
        assert float(along_track_baseline(v1, s1, s2)) == pytest.approx(b[1])

    def test_zero_for_identical_positions(self):
        target = np.array([0.0, 0.0, 0.0])
        ref = np.array([0.0, 0.0, 1000.0])
        bperp, bpar = perpendicular_baseline(target, ref, np.array([0.0, 1.0, 0.0]), ref)
        assert bperp == 0.0
        assert bpar == 0.0

    @pytest.mark.parametrize(
        "displacement,expected_bgeom,expected_code_bperp",
        [
            (
                [0.0, 0.0, 100.0],
                +100.0 * np.sin(np.radians(35.0)),
                +100.0 * np.sin(np.radians(35.0)),
            ),
            (
                [100.0, 0.0, 0.0],
                +100.0 * np.cos(np.radians(35.0)),
                +100.0 * np.cos(np.radians(35.0)),
            ),
            (
                [-100.0, 0.0, 0.0],
                -100.0 * np.cos(np.radians(35.0)),
                -100.0 * np.cos(np.radians(35.0)),
            ),
            (
                [0.0, 0.0, -100.0],
                -100.0 * np.sin(np.radians(35.0)),
                -100.0 * np.sin(np.radians(35.0)),
            ),
        ],
    )
    def test_flat_frame_isorange_sign_lock(
        self, displacement, expected_bgeom, expected_code_bperp
    ):
        """Flat-frame iso-range sign check at H=700 km, theta=35 deg."""
        h_sat = 700e3
        theta = np.radians(35.0)
        p0 = np.array([h_sat * np.tan(theta), 0.0, 0.0])
        s1 = np.array([0.0, 0.0, h_sat])
        vel = np.array([0.0, 7500.0, 0.0])
        rng = np.linalg.norm(s1 - p0)
        dz = 10.0

        lhat = (s1 - p0) / rng
        up = np.array([0.0, 0.0, 1.0])
        nperp = up - (up @ lhat) * lhat
        nperp /= np.linalg.norm(nperp)
        # Iso-range scatterer raised by dz = +10 m
        p_raised = p0 + (dz / np.sin(theta)) * nperp

        b_vec = np.array(displacement, dtype=np.float64)
        s2 = s1 + b_vec
        bgeom = float(b_vec @ nperp)
        code_bperp, _ = perpendicular_baseline(p0, s1, vel, s2)

        assert bgeom == pytest.approx(expected_bgeom, abs=1e-6)
        assert float(code_bperp) == pytest.approx(expected_code_bperp, abs=1e-6)
        # Lock exact relation: code_bperp == +B_geom (MintPy DEM-error convention)
        assert float(code_bperp) == pytest.approx(bgeom, abs=1e-6)

        # Residual range difference under iso-range model -> MintPy recovers dz_hat == +dz
        res = (np.linalg.norm(s2 - p_raised) - np.linalg.norm(s1 - p_raised)) - (
            np.linalg.norm(s2 - p0) - np.linalg.norm(s1 - p0)
        )
        d_mintpy = -res
        dz_hat = d_mintpy * rng * np.sin(theta) / float(code_bperp)
        assert dz_hat == pytest.approx(dz, abs=0.05)


class TestStackGeometry:
    def test_compute_slant_range_h0_height_and_dem_nan(
        self, tmp_path, circular_orbit, make_geotiff
    ):
        gt = Affine(0.0005, 0.0, 0.0, 0.0, -0.0005, 0.01)
        grid_tif = make_geotiff(
            tmp_path / "grid.tif",
            np.zeros((20, 40), dtype=np.float32),
            transform=gt,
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

        dem0 = np.full((20, 40), 0.0, dtype=np.float32)
        dem1000 = np.full((20, 40), 1000.0, dtype=np.float32)
        dem1000[0, 0] = np.nan  # NaN pixel must stay NaN

        res0 = compute_stack_geometry(grid, dem0, table, orbits, row_chunk=7, baseline_step=10)
        res1 = compute_stack_geometry(grid, dem1000, table, orbits, row_chunk=7, baseline_step=10)

        # slant_range array is returned and physically valid (~800-950 km)
        assert res1["slant_range"].shape == (20, 40)
        assert res1["slant_range"].dtype == np.float32
        assert np.isnan(res1["slant_range"][0, 0])
        assert np.isnan(res1["incidence"][0, 0])
        assert np.isnan(res1["azimuth"][0, 0])
        assert np.all(np.isfinite(res1["slant_range"][1:, :]))
        assert 700_000.0 < float(np.nanmean(res1["slant_range"])) < 1_100_000.0

        # EARTH_RADIUS and HEIGHT evaluated on h=0 ellipsoid must NOT shift by 1000 m DEM!
        assert res1["scene"]["EARTH_RADIUS"] == pytest.approx(
            res0["scene"]["EARTH_RADIUS"], abs=1.0
        )
        assert res1["scene"]["HEIGHT"] == pytest.approx(res0["scene"]["HEIGHT"], abs=1.0)
        assert res0["scene"]["EARTH_RADIUS"] == pytest.approx(
            ellipsoid_radius_at_lat(0.0), abs=50.0
        )

    def test_open_sea_gets_geometry_but_does_not_move_the_scene_baseline(
        self, tmp_path, circular_orbit, make_geotiff
    ):
        """Pixels at exactly 0 m are finite, but baselines are averaged over the land."""
        grid = read_grid(
            make_geotiff(
                tmp_path / "grid.tif",
                np.zeros((20, 400), dtype=np.float32),
                transform=Affine(0.005, 0.0, 0.0, 0.0, -0.0005, 0.01),
                crs="EPSG:4326",
            )
        )
        ref_orbit, _, epoch, _ = circular_orbit(radius=7_070_000.0)
        sec_orbit, *_ = circular_orbit(radius=7_070_100.0)
        row = {
            "orbit_direction": "ASCENDING",
            "platform": "S1A",
            "burst_id": 1,
            "sub_swath": "IW2",
            "relative_orbit": 1,
            "start_time": epoch.isoformat(),
            "azimuth_time": epoch.isoformat(),
            "parent_product": "",
        }
        table = [dict(row, date="20251125"), dict(row, date="20251201")]
        orbits = {"20251125": (ref_orbit, "ref.EOF"), "20251201": (sec_orbit, "sec.EOF")}

        def run(sea):
            dem = np.full((20, 400), 50.0, dtype=np.float32)
            dem[:, 100:] = sea
            return compute_stack_geometry(grid, dem, table, orbits, baseline_step=10)

        with_sea, land_only = run(0.0), run(np.nan)
        assert np.all(np.isfinite(with_sea["slant_range"]))
        for key in ("bperp_mean", "bperp_min", "bperp_max", "bpar_mean", "balong_mean"):
            assert with_sea["acquisitions"][1][key] == land_only["acquisitions"][1][key]
        # The check has power: land and the whole scene have different mean baselines.
        everywhere = run(1.0)["acquisitions"][1]["bperp_mean"]
        assert abs(everywhere - land_only["acquisitions"][1]["bperp_mean"]) > 0.5

    def test_top_bottom_ordered_by_azimuth_time_asc_and_dsc(
        self, tmp_path, circular_orbit, make_geotiff
    ):
        """TOP/BOTTOM baselines come from earliest/latest azimuth-time rows."""
        # Grid spans 0.4 deg in latitude so azimuth-time progression is clear
        gt = Affine(0.005, 0.0, 0.0, 0.0, -0.02, 0.2)  # lat from +0.2 (north) to -0.2 (south)
        grid_tif = make_geotiff(
            tmp_path / "grid.tif",
            np.zeros((20, 10), dtype=np.float32),
            transform=gt,
            crs="EPSG:4326",
        )
        grid = read_grid(grid_tif)
        dem = np.full((20, 10), 100.0, dtype=np.float32)
        baseline_step = 5
        sub_r = np.unique(np.r_[np.arange(0, grid.length, baseline_step), grid.length - 1])
        sub_c = np.unique(np.r_[np.arange(0, grid.width, baseline_step), grid.width - 1])
        lat_s, lon_s = grid.pixel_centers_lonlat(sub_r, sub_c)
        dem_s = dem[np.ix_(sub_r, sub_c)].astype(np.float64)

        def row_times_and_bperp(ref_orb, sec_orb, ep):
            row_t = np.empty(len(sub_r), dtype=np.float64)
            row_bp = np.empty(len(sub_r), dtype=np.float64)
            for idx_r in range(len(sub_r)):
                xyz_r = llh_to_ecef(lat_s[idx_r], lon_s[idx_r], dem_s[idx_r])
                t_r, _, rp, rv = ref_orb.geo2rdr(xyz_r, ref_orb.seconds(ep))
                _, _, sp, _ = sec_orb.geo2rdr(xyz_r, sec_orb.seconds(ep))
                bp_r, _ = perpendicular_baseline(xyz_r, rp, rv, sp)
                row_t[idx_r] = float(t_r.mean())
                row_bp[idx_r] = float(bp_r.mean())
            return row_t, row_bp

        # Ascending pass: flies south -> north; earliest azimuth row is south (last row index)
        ref_asc, _, epoch, _ = circular_orbit(radius=7_070_000.0, beta_deg=5.0, descending=False)
        sec_asc, *_ = circular_orbit(
            radius=7_070_200.0, beta_deg=5.0, descending=False, radial_rate=20.0
        )
        common_asc = {
            "orbit_direction": "ASCENDING",
            "platform": "S1A",
            "burst_id": 1,
            "sub_swath": "IW2",
            "relative_orbit": 1,
            "start_time": epoch.isoformat(),
            "azimuth_time": epoch.isoformat(),
            "parent_product": "",
        }
        table_asc = [dict(common_asc, date="20251125"), dict(common_asc, date="20251201")]
        orbits_asc = {"20251125": (ref_asc, "r.EOF"), "20251201": (sec_asc, "s.EOF")}
        res_asc = compute_stack_geometry(
            grid, dem, table_asc, orbits_asc, baseline_step=baseline_step
        )
        sec_entry_asc = {a["date"]: a for a in res_asc["acquisitions"]}["20251201"]

        t_rows_asc, bp_rows_asc = row_times_and_bperp(ref_asc, sec_asc, epoch)
        first_asc = int(np.argmin(t_rows_asc))
        last_asc = int(np.argmax(t_rows_asc))
        assert first_asc == len(sub_r) - 1  # Ascending images south BEFORE north
        assert last_asc == 0
        assert sec_entry_asc["bperp_top"] == pytest.approx(bp_rows_asc[first_asc], abs=1e-6)
        assert sec_entry_asc["bperp_bottom"] == pytest.approx(bp_rows_asc[last_asc], abs=1e-6)
        assert abs(sec_entry_asc["bperp_top"] - sec_entry_asc["bperp_bottom"]) > 1.0

        # Descending pass: flies north -> south; earliest azimuth row is north (row index 0)
        ref_dsc, _, epoch_d, _ = circular_orbit(radius=7_070_000.0, beta_deg=5.0, descending=True)
        sec_dsc, *_ = circular_orbit(
            radius=7_070_200.0, beta_deg=5.0, descending=True, radial_rate=20.0
        )
        common_dsc = dict(common_asc, orbit_direction="DESCENDING")
        table_dsc = [dict(common_dsc, date="20251125"), dict(common_dsc, date="20251201")]
        orbits_dsc = {"20251125": (ref_dsc, "r.EOF"), "20251201": (sec_dsc, "s.EOF")}
        res_dsc = compute_stack_geometry(
            grid, dem, table_dsc, orbits_dsc, baseline_step=baseline_step
        )
        sec_entry_dsc = {a["date"]: a for a in res_dsc["acquisitions"]}["20251201"]

        t_rows_dsc, bp_rows_dsc = row_times_and_bperp(ref_dsc, sec_dsc, epoch_d)
        first_dsc = int(np.argmin(t_rows_dsc))
        last_dsc = int(np.argmax(t_rows_dsc))
        assert first_dsc == 0  # Descending images north BEFORE south
        assert last_dsc == len(sub_r) - 1
        assert sec_entry_dsc["bperp_top"] == pytest.approx(bp_rows_dsc[first_dsc], abs=1e-6)
        assert sec_entry_dsc["bperp_bottom"] == pytest.approx(bp_rows_dsc[last_dsc], abs=1e-6)
        assert abs(sec_entry_dsc["bperp_top"] - sec_entry_dsc["bperp_bottom"]) > 1.0

    def test_utm_grid_matches_wgs84_geometry(self, tmp_path, circular_orbit, make_geotiff):
        """Projected UTM grid produces the same LOS geometry as WGS84."""
        # Build a small UTM 31N grid near (lon=0.5, lat=0.05) east of beta=-5 deg orbit
        to_utm = pyproj.Transformer.from_crs("EPSG:4326", "EPSG:32631", always_xy=True)
        e0, n0 = to_utm.transform(0.5, 0.05)
        utm_tif = make_geotiff(
            tmp_path / "utm.tif",
            np.zeros((10, 10), dtype=np.float32),
            transform=Affine(50.0, 0.0, e0, 0.0, -50.0, n0),
            crs="EPSG:32631",
        )
        utm_grid = read_grid(utm_tif)
        lat_c, lon_c = utm_grid.pixel_centers_lonlat(np.array([5]), np.array([5]))

        # Matching WGS84 grid centred on the exact same (lat_c, lon_c)
        deg_step = 50.0 / 111_320.0
        geo_tif = make_geotiff(
            tmp_path / "geo.tif",
            np.zeros((10, 10), dtype=np.float32),
            transform=Affine(
                deg_step,
                0.0,
                float(lon_c[0, 0]) - 5.5 * deg_step,
                0.0,
                -deg_step,
                float(lat_c[0, 0]) + 5.5 * deg_step,
            ),
            crs="EPSG:4326",
        )
        geo_grid = read_grid(geo_tif)

        ref_orbit, _, epoch, _ = circular_orbit(radius=7_070_000.0, beta_deg=5.0)
        sec_orbit, *_ = circular_orbit(radius=7_070_120.0, beta_deg=5.0)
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
        orbits = {"20251125": (ref_orbit, "r.EOF"), "20251201": (sec_orbit, "s.EOF")}
        dem = np.full((10, 10), 200.0, dtype=np.float32)

        res_utm = compute_stack_geometry(utm_grid, dem, table, orbits, baseline_step=5)
        res_geo = compute_stack_geometry(geo_grid, dem, table, orbits, baseline_step=5)

        assert res_utm["scene"]["INCIDENCE_ANGLE"] == pytest.approx(
            res_geo["scene"]["INCIDENCE_ANGLE"], abs=1e-3
        )
        assert res_utm["scene"]["SLANT_RANGE_DISTANCE"] == pytest.approx(
            res_geo["scene"]["SLANT_RANGE_DISTANCE"], abs=1.0
        )
        assert res_utm["acquisitions"][1]["bperp_mean"] == pytest.approx(
            res_geo["acquisitions"][1]["bperp_mean"], abs=0.05
        )
