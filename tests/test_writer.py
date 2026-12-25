# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""End-to-end tests for skyinsar.writer (HDF5 contract, UTM, DEM NaN guard, --offline)."""

from __future__ import annotations

import datetime as dt
import json
from unittest.mock import patch

import h5py
import numpy as np
import pyproj
import pytest
from affine import Affine

from skyinsar import __version__
from skyinsar.writer import build_stack

MINTPY_REQUIRED_ROOT_ATTRS = (
    "FILE_TYPE",
    "PROCESSOR",
    "INSAR_PROCESSOR",
    "WIDTH",
    "LENGTH",
    "FILE_LENGTH",
    "XMIN",
    "XMAX",
    "YMIN",
    "YMAX",
    "DATA_TYPE",
    "UNIT",
    "X_FIRST",
    "Y_FIRST",
    "X_STEP",
    "Y_STEP",
    "X_UNIT",
    "Y_UNIT",
    "EPSG",
    "PLATFORM",
    "PLATFORMS",
    "ORBIT_DIRECTION",
    "HEADING",
    "CENTER_LINE_UTC",
    "STARTING_RANGE",
    "SLANT_RANGE_DISTANCE",
    "INCIDENCE_ANGLE",
    "CENTER_INCIDENCE_ANGLE",
    "EARTH_RADIUS",
    "HEIGHT",
    "WAVELENGTH",
    "PRF",
    "ANTENNA_SIDE",
    "RANGE_PIXEL_SIZE",
    "AZIMUTH_PIXEL_SIZE",
    "RLOOKS",
    "ALOOKS",
    "NCORRLOOKS",
    "START_DATE",
    "END_DATE",
    "REF_DATE",
    "LAT_REF1",
    "LAT_REF2",
    "LAT_REF3",
    "LAT_REF4",
    "LON_REF1",
    "LON_REF2",
    "LON_REF3",
    "LON_REF4",
    "beam_mode",
    "beam_swath",
    "relative_orbit",
    "POLARIZATION",
    "DEM_VERTICAL_DATUM",
)


def _setup_synthetic_stack(
    tmp_path,
    circular_orbit,
    make_3band_tif,
    make_geotiff,
    make_eof,
    *,
    crs="EPSG:4326",
    dem_nan_fraction=0.0,
):
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    orbit_dir = tmp_path / "orbits"
    orbit_dir.mkdir()

    if crs == "EPSG:4326":
        transform = Affine(0.001, 0.0, 0.2, 0.0, -0.001, 0.02)
        dem_transform = Affine(0.001, 0.0, 0.195, 0.0, -0.001, 0.025)
    else:
        to_utm = pyproj.Transformer.from_crs("EPSG:4326", crs, always_xy=True)
        e0, n0 = to_utm.transform(0.2, 0.02)
        transform = Affine(100.0, 0.0, e0, 0.0, -100.0, n0)
        dem_transform = Affine(100.0, 0.0, e0 - 500.0, 0.0, -100.0, n0 + 500.0)

    # Three dates -> three pairs forming a closed triangle (d1-d2, d1-d3, d2-d3)
    dates_info = [
        ("20251125", "S1A", dt.datetime(2025, 11, 25, 15, 35, 21), 7_070_000.0),
        ("20251201", "S1C", dt.datetime(2025, 12, 1, 15, 34, 18), 7_070_080.0),
        ("20251207", "S1A", dt.datetime(2025, 12, 7, 15, 35, 20), 7_069_940.0),
    ]
    acquisitions = []
    for date_str, platform, epoch, radius in dates_info:
        orb, *_ = circular_orbit(radius=radius, beta_deg=5.0, epoch=epoch)
        v0 = (epoch - dt.timedelta(hours=1)).strftime("%Y%m%dT%H%M%S")
        v1 = (epoch + dt.timedelta(hours=1)).strftime("%Y%m%dT%H%M%S")
        eof_name = f"{platform}_OPER_AUX_POEORB_OPOD_20251228T070000_V{v0}_{v1}.EOF"
        make_eof(orbit_dir / eof_name, orb)
        acquisitions.append(
            {
                "date": date_str,
                "start_time": epoch.isoformat(),
                "azimuth_time": epoch.isoformat(),
                "platform": platform,
                "orbit_direction": "ASCENDING",
                "relative_orbit": 1,
                "burst_id": 123456,
                "sub_swath": "IW2",
                "parent_product": f"{platform}_IW_SLC__1SDV_{date_str}.SAFE",
            }
        )

    # Write job-results.json + acquisitions.json for offline support
    job = {
        "providers": [
            {
                "processing:expression": {
                    "expression": {
                        "s1": {
                            "process_id": "sentinel1_sar_interferogram",
                            "arguments": {
                                "burst_id": 123456,
                                "sub_swath": "IW2",
                                "polarization": "VV",
                                "n_rg_looks": 4,
                                "n_az_looks": 1,
                            },
                        }
                    }
                }
            }
        ]
    }
    (raw_dir / "job-results.json").write_text(json.dumps(job), encoding="utf-8")
    (raw_dir / "acquisitions.json").write_text(json.dumps(acquisitions), encoding="utf-8")

    # Write 3-band GeoTIFFs with one NaN pixel and one NoData pixel in Band 2 & Band 3
    pair_specs = [
        ("20251125T153521", "20251201T153418", 1.25, 0.85),
        ("20251125T153521", "20251207T153520", 2.50, 0.72),
        ("20251201T153418", "20251207T153520", 1.25, 0.90),
    ]
    for t1, t2, unw_val, coh_val in pair_specs:
        unw = np.full((16, 20), unw_val, dtype=np.float32)
        coh = np.full((16, 20), coh_val, dtype=np.float32)
        unw[0, 0] = np.nan
        unw[0, 1] = -9999.0
        coh[0, 0] = np.nan
        make_3band_tif(
            raw_dir / f"phase_coh_{t1}_{t2}.tif",
            unw,
            coh,
            transform=transform,
            crs=crs,
            nodata=-9999.0,
        )

    # Local DEM covering the grid (with optional NaN patch)
    dem_arr = np.full((26, 30), 420.0, dtype=np.float32)
    if dem_nan_fraction > 0.0:
        # Place NaN patch right over the stack grid rows [5:21], cols [5:25]
        n_rows_nan = max(1, int(np.ceil(16 * dem_nan_fraction)))
        dem_arr[5 : 5 + n_rows_nan, 5:25] = np.nan
    dem_tif = make_geotiff(
        tmp_path / "dem_local.tif",
        dem_arr,
        transform=dem_transform,
        crs=crs,
    )
    return raw_dir, orbit_dir, dem_tif, acquisitions


def test_build_stack_hdf5_contract_and_build_record(
    tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
):
    raw_dir, orbit_dir, dem_tif, _ = _setup_synthetic_stack(
        tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof, crs="EPSG:4326"
    )
    out_dir = tmp_path / "mintpy_out"

    with patch("urllib.request.urlopen") as mock_net:
        res = build_stack(
            raw_dir,
            out_dir,
            dem=dem_tif,
            orbit_dir=orbit_dir,
            offline=True,
            command=["skyinsar", "build", str(raw_dir), "--out", str(out_dir)],
        )
        mock_net.assert_not_called()

    stack_h5 = out_dir / "inputs" / "ifgramStack.h5"
    geom_h5 = out_dir / "inputs" / "geometryGeo.h5"
    cfg_path = out_dir / "mintpy.cfg"
    rec_path = out_dir / "skyinsar_build.json"
    assert stack_h5.is_file()
    assert geom_h5.is_file()
    assert cfg_path.is_file()
    assert rec_path.is_file()

    # --- Verify ifgramStack.h5 MintPy contract ---
    with h5py.File(stack_h5, "r") as f:
        assert set(f.keys()) == {"unwrapPhase", "coherence", "date", "bperp", "dropIfgram"}
        assert f["unwrapPhase"].shape == (3, 16, 20)
        assert f["unwrapPhase"].dtype == np.float32
        assert f["unwrapPhase"].compression is None
        assert f["unwrapPhase"].chunks is not None
        assert f["unwrapPhase"].attrs["UNIT"] == "radian"
        assert float(f["unwrapPhase"].attrs["MODIFICATION_TIME"]) > 0.0

        assert f["coherence"].shape == (3, 16, 20)
        assert f["coherence"].dtype == np.float32
        assert f["coherence"].attrs["UNIT"] == "1"
        assert float(f["coherence"].attrs["MODIFICATION_TIME"]) > 0.0

        # NaN and NoData pixels converted to 0.0
        assert f["unwrapPhase"][0, 0, 0] == 0.0
        assert f["unwrapPhase"][0, 0, 1] == 0.0
        assert f["unwrapPhase"][0, 5, 5] == pytest.approx(1.25)
        assert f["coherence"][0, 0, 0] == 0.0
        assert f["coherence"][0, 5, 5] == pytest.approx(0.85)

        dates = f["date"][:]
        assert dates.shape == (3, 2)
        assert dates.dtype == np.dtype("S8")
        decoded = [(a.decode("ascii"), b.decode("ascii")) for a, b in dates]
        assert decoded == [
            ("20251125", "20251201"),
            ("20251125", "20251207"),
            ("20251201", "20251207"),
        ]
        assert all(d1 < d2 for d1, d2 in decoded)

        bperp = f["bperp"][:]
        assert bperp.shape == (3,)
        assert bperp.dtype == np.float32
        assert np.all(np.isfinite(bperp))
        # Exact triangle closure: B(1,2) + B(2,3) - B(1,3) == 0
        assert abs(float(bperp[0] + bperp[2] - bperp[1])) < 1e-4

        drop = f["dropIfgram"][:]
        assert drop.shape == (3,)
        assert drop.dtype == np.bool_
        assert np.all(drop)

        # Every MintPy-required root attribute present and UTF-8 string
        for key in MINTPY_REQUIRED_ROOT_ATTRS:
            assert key in f.attrs, f"Missing required root attribute {key}"
            assert isinstance(f.attrs[key], str), f"Attribute {key} must be str"

        assert f.attrs["FILE_TYPE"] == "ifgramStack"
        assert f.attrs["PROCESSOR"] == "isce"
        assert f.attrs["PLATFORM"] == "Sen"
        assert f.attrs["PLATFORMS"] == "S1A,S1C"
        assert f.attrs["X_UNIT"] == "degrees"
        assert f.attrs["Y_UNIT"] == "degrees"
        assert f.attrs["EPSG"] == "4326"
        assert "UTM_ZONE" not in f.attrs  # never set on geographic grids
        assert f.attrs["beam_swath"] == "2"
        assert f.attrs["DEM_VERTICAL_DATUM"] == "unknown"
        assert float(f.attrs["NCORRLOOKS"]) >= 1.0

    # --- Verify geometryGeo.h5 MintPy contract ---
    with h5py.File(geom_h5, "r") as f:
        assert set(f.keys()) == {"height", "incidenceAngle", "azimuthAngle", "slantRangeDistance"}
        assert "bperp" not in f.keys()  # 3D bperp is not written
        for name in ("height", "incidenceAngle", "azimuthAngle", "slantRangeDistance"):
            ds = f[name]
            assert ds.shape == (16, 20)
            assert ds.dtype == np.float32
            assert ds.compression == "lzf"
            assert ds.chunks is not None
            assert np.all(np.isfinite(ds[:]))
        assert f["slantRangeDistance"].attrs["UNIT"] == "m"
        assert 700_000.0 < float(np.mean(f["slantRangeDistance"][:])) < 1_100_000.0
        assert np.allclose(f["height"][:], 420.0, atol=1e-3)
        assert f.attrs["FILE_TYPE"] == "geometry"
        assert f.attrs["PROCESSOR"] == "isce"

    # --- Verify build run record ---
    rec = json.loads(rec_path.read_text(encoding="utf-8"))
    assert rec["version"] == __version__
    assert rec["num_pairs"] == 3
    assert rec["num_dates"] == 3
    assert rec["grid_shape"] == [16, 20]
    assert "total" in rec["step_durations_s"]
    assert rec["peak_memory_mb"] >= 0.0
    assert len(rec["orbit_files"]) == 3
    assert res["record"]["num_pairs"] == 3


def test_build_stack_utm_input(
    tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
):
    raw_dir, orbit_dir, dem_tif, _ = _setup_synthetic_stack(
        tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof, crs="EPSG:32631"
    )
    out_dir = tmp_path / "mintpy_utm"
    build_stack(raw_dir, out_dir, dem=dem_tif, orbit_dir=orbit_dir, offline=True)

    with h5py.File(out_dir / "inputs" / "ifgramStack.h5", "r") as f:
        assert f.attrs["EPSG"] == "32631"
        assert f.attrs["UTM_ZONE"] == "31N"
        assert f.attrs["X_UNIT"] == "meters"
        assert f.attrs["Y_UNIT"] == "meters"
        assert np.all(np.isfinite(f["bperp"][:]))

    with h5py.File(out_dir / "inputs" / "geometryGeo.h5", "r") as f:
        assert f.attrs["UTM_ZONE"] == "31N"
        assert np.all(np.isfinite(f["incidenceAngle"][:]))
        assert np.all(np.isfinite(f["slantRangeDistance"][:]))


def test_build_stack_dem_nan_guard_aborts_cleanly(
    tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
):
    raw_dir, orbit_dir, dem_tif, _ = _setup_synthetic_stack(
        tmp_path,
        circular_orbit,
        make_3band_tif,
        make_geotiff,
        make_eof,
        dem_nan_fraction=0.25,
    )
    out_dir = tmp_path / "mintpy_bad_dem"
    with pytest.raises(ValueError, match="exceeding the 5.0% limit"):
        build_stack(raw_dir, out_dir, dem=dem_tif, orbit_dir=orbit_dir, offline=True)

    # No committed HDF5 files or stray temp files left behind
    assert not (out_dir / "inputs" / "ifgramStack.h5").exists()
    assert not (out_dir / "inputs" / "geometryGeo.h5").exists()
    assert list((out_dir / "inputs").glob("*.part.*")) == []


def test_build_stack_overwrite_and_same_dir_guards(
    tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
):
    raw_dir, orbit_dir, dem_tif, _ = _setup_synthetic_stack(
        tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
    )
    with pytest.raises(ValueError, match="different from the raw input directory"):
        build_stack(raw_dir, raw_dir, dem=dem_tif, orbit_dir=orbit_dir, offline=True)

    out_dir = tmp_path / "mintpy_out"
    build_stack(raw_dir, out_dir, dem=dem_tif, orbit_dir=orbit_dir, offline=True)
    with pytest.raises(FileExistsError, match="--overwrite"):
        build_stack(raw_dir, out_dir, dem=dem_tif, orbit_dir=orbit_dir, offline=True)

    # Succeeds with overwrite=True
    build_stack(raw_dir, out_dir, dem=dem_tif, orbit_dir=orbit_dir, offline=True, overwrite=True)


def test_build_stack_offline_fails_without_network_when_uncached(
    tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
):
    raw_dir, _, dem_tif, _ = _setup_synthetic_stack(
        tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
    )
    empty_orbits = tmp_path / "empty_orbits"
    empty_orbits.mkdir()
    with patch("urllib.request.urlopen") as mock_net:
        with pytest.raises(LookupError, match="Offline mode"):
            build_stack(
                raw_dir,
                tmp_path / "out_offline",
                dem=dem_tif,
                orbit_dir=empty_orbits,
                offline=True,
            )
        mock_net.assert_not_called()


def test_build_record_carries_process_provenance_of_manifest(
    tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
):
    raw_dir, orbit_dir, dem_tif, _ = _setup_synthetic_stack(
        tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
    )
    block = {"namespace": "https://example.org/udp.json", "udp_sha256": "ab" * 32}
    manifest = tmp_path / "jobs.json"
    manifest.write_text(
        json.dumps({"request": {"process_provenance": block}, "jobs": []}), encoding="utf-8"
    )
    out_dir = tmp_path / "mintpy_prov"
    res = build_stack(
        raw_dir, out_dir, dem=dem_tif, orbit_dir=orbit_dir, offline=True, manifest=manifest
    )
    assert res["record"]["process_provenance"] == [block]
    on_disk = json.loads((out_dir / "skyinsar_build.json").read_text(encoding="utf-8"))
    assert on_disk["process_provenance"] == [block]

    out_plain = tmp_path / "mintpy_noprov"
    plain_manifest = tmp_path / "plain.json"
    plain_manifest.write_text(json.dumps({"request": {}, "jobs": []}), encoding="utf-8")
    res2 = build_stack(
        raw_dir, out_plain, dem=dem_tif, orbit_dir=orbit_dir, offline=True,
        manifest=plain_manifest,
    )
    assert "process_provenance" not in res2["record"]


# ---------------------------------------------------------------------------
# Reference point (--ref-lalo) and valid-count mask (--min-unw-ratio), --mintpy-opt
# ---------------------------------------------------------------------------


def _build(tmp_path, stack, name, **kw):
    raw_dir, orbit_dir, dem_tif, _ = stack
    out_dir = tmp_path / name
    res = build_stack(raw_dir, out_dir, dem=dem_tif, orbit_dir=orbit_dir, offline=True, **kw)
    return out_dir, res


def test_build_ref_lalo_is_written_validated_and_recorded(
    tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
):
    stack = _setup_synthetic_stack(
        tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
    )
    out_dir, res = _build(tmp_path, stack, "ref_ok", ref_lalo=(0.0105, 0.2105))
    ref = res["record"]["reference"]
    assert ref["mode"] == "user"
    assert (ref["y"], ref["x"]) == (9, 10)
    assert (ref["valid_pairs"], ref["total_pairs"]) == (3, 3)
    assert ref["pixel_center_lat"] == pytest.approx(0.0105)
    cfg = (out_dir / "mintpy.cfg").read_text(encoding="utf-8")
    assert "mintpy.reference.lalo                = 0.0105, 0.2105" in cfg
    assert json.loads((out_dir / "skyinsar_build.json").read_text())["reference"]["x"] == 10

    # default stays auto
    out2, res2 = _build(tmp_path, stack, "ref_auto")
    assert res2["record"]["reference"] == {"mode": "auto"}
    assert "mintpy.reference.lalo                = auto" in (out2 / "mintpy.cfg").read_text()


def test_build_ref_lalo_outside_grid_and_invalid_pixel_are_coded_errors(
    tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
):
    from skyinsar.errors import SkyInsarError

    stack = _setup_synthetic_stack(
        tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
    )
    with pytest.raises(SkyInsarError) as out:
        _build(tmp_path, stack, "ref_out", ref_lalo=(1.0, 0.2105))
    assert out.value.code == "REF-OUTSIDE-GRID"
    # pixel (0, 0) is NaN in every pair
    with pytest.raises(SkyInsarError) as bad:
        _build(tmp_path, stack, "ref_bad", ref_lalo=(0.0195, 0.2005))
    assert bad.value.code == "REF-INVALID-PIXEL"
    assert not (tmp_path / "ref_bad" / "inputs" / "ifgramStack.h5").exists()


def _punch_first_pair(stack, make_3band_tif):
    from affine import Affine

    raw_dir = stack[0]
    first = sorted(raw_dir.glob("phase_coh_*.tif"))[0]
    unw = np.full((16, 20), 1.25, dtype=np.float32)
    coh = np.full((16, 20), 0.85, dtype=np.float32)
    unw[0, 0] = np.nan
    unw[0, 1] = -9999.0
    unw[5, 5] = np.nan  # valid in only 2 of 3 pairs
    unw[8, 8:] = np.nan  # whole tail of a row
    make_3band_tif(first, unw, coh, transform=Affine(0.001, 0.0, 0.2, 0.0, -0.001, 0.02),
                   crs="EPSG:4326", nodata=-9999.0)


def test_build_unw_count_mask_is_off_by_default(
    tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
):
    stack = _setup_synthetic_stack(
        tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
    )
    _punch_first_pair(stack, make_3band_tif)
    out_dir, res = _build(tmp_path, stack, "unmasked")
    um = res["record"]["unw_count_mask"]
    assert um["min_unw_ratio"] == 0.0 and um["pixels_set_to_nodata"] == 0
    assert "valid_mask" not in res["record"]
    with h5py.File(out_dir / "inputs" / "ifgramStack.h5") as f:
        assert f["unwrapPhase"][0, 5, 5] == 0.0  # NaN written as 0 in the pair that lacks it
        assert f["unwrapPhase"][1, 5, 5] == pytest.approx(2.5)


def test_build_min_unw_ratio_masks_pixels_and_records(
    tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
):
    stack = _setup_synthetic_stack(
        tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
    )
    _punch_first_pair(stack, make_3band_tif)
    # 3 dates, R = 0.7: threshold int(0.7 * 3) = 2, so a pixel needs count > 2 (all 3 pairs)
    out_dir, res = _build(tmp_path, stack, "masked", min_unw_ratio=0.7)
    um = res["record"]["unw_count_mask"]
    assert um["min_unw_ratio"] == 0.7 and um["n_dates"] == 3 and um["threshold_count"] == 2
    assert um["pixels_set_to_nodata"] == 1 + 12  # (5,5) and (8,8:20)
    assert um["source"].startswith("Morishita et al. 2020")
    assert "Morishita" in um["source"] and um["rule"]
    with h5py.File(out_dir / "inputs" / "ifgramStack.h5") as f:
        assert np.all(f["unwrapPhase"][:, 5, 5] == 0.0)
        assert np.all(f["coherence"][:, 5, 5] == 0.0)
        assert np.all(f["unwrapPhase"][:, 8, 8:] == 0.0)
        assert np.all(f["unwrapPhase"][:, 6, 6] != 0.0)  # fully valid pixel untouched
    on_disk = json.loads((out_dir / "skyinsar_build.json").read_text())
    assert on_disk["unw_count_mask"]["pixels_set_to_nodata"] == 13


def test_build_min_unw_ratio_counts_only_pairs_kept_in_the_network(
    tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
):
    stack = _setup_synthetic_stack(
        tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
    )
    _punch_first_pair(stack, make_3band_tif)
    # pair coherences 0.85, 0.72, 0.90: drop_min_coherence=0.8 drops the middle pair;
    # threshold int(0.4 * 3) = 1. A pixel that is missing in the first pair has one kept
    # interferogram (two if the dropped pair were counted) -> no-data.
    out_dir, res = _build(tmp_path, stack, "kept", drop_min_coherence=0.8, min_unw_ratio=0.4)
    um = res["record"]["unw_count_mask"]
    assert um["n_dates"] == 3 and um["threshold_count"] == 1
    assert um["pixels_set_to_nodata"] == 1 + 12  # (5,5) and (8,8:20)
    assert um["pixels_with_data"] > um["pixels_set_to_nodata"]
    with h5py.File(out_dir / "inputs" / "ifgramStack.h5") as f:
        assert f["dropIfgram"][:].tolist() == [True, False, True]
        assert np.all(f["unwrapPhase"][:, 5, 5] == 0.0)
        assert np.all(f["unwrapPhase"][:, 6, 6] != 0.0)


def test_build_rejects_negative_min_unw_ratio(
    tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
):
    from skyinsar.errors import SkyInsarError

    stack = _setup_synthetic_stack(
        tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
    )
    with pytest.raises(SkyInsarError) as out:
        _build(tmp_path, stack, "neg", min_unw_ratio=-1.0)
    assert out.value.code == "USAGE-INVALID"


def test_mask_by_unw_count_boundary(tmp_path):
    from skyinsar.writer import mask_by_unw_count

    path = tmp_path / "s.h5"
    with h5py.File(path, "w") as f:
        f.create_dataset("unwrapPhase", data=np.ones((10, 4, 4), dtype=np.float32))
        f.create_dataset("coherence", data=np.ones((10, 4, 4), dtype=np.float32))
    # n_dates 10, R 0.5 -> threshold int(5.0) = 5: count 5 dropped, count 6 kept, 0 untouched
    count = np.array([[5, 6, 0, 4]] * 4, dtype=np.int16)
    rec = mask_by_unw_count(path, count, 0.5, 10, row_chunk=3)
    assert rec["threshold_count"] == 5
    assert rec["pixels_set_to_nodata"] == 8 and rec["pixels_with_data"] == 12
    with h5py.File(path) as f:
        u = f["unwrapPhase"][()]
        c = f["coherence"][()]
    assert np.all(u[:, :, 0] == 0) and np.all(u[:, :, 1] == 1)
    assert np.all(u[:, :, 2] == 1) and np.all(u[:, :, 3] == 0)
    assert np.all(c[:, :, 0] == 0) and np.all(c[:, :, 1] == 1)


def test_mask_by_unw_count_int_truncation_and_off(tmp_path):
    from skyinsar.writer import mask_by_unw_count

    path = tmp_path / "s.h5"
    with h5py.File(path, "w") as f:
        f.create_dataset("unwrapPhase", data=np.ones((10, 2, 2), dtype=np.float32))
        f.create_dataset("coherence", data=np.ones((10, 2, 2), dtype=np.float32))
    count = np.array([[5, 6], [5, 6]], dtype=np.int16)
    # R 0.55 * 10 = 5.5 -> int() = 5 (int() truncation): count 5 dropped, 6 kept
    assert mask_by_unw_count(path, count.copy(), 0.55, 10)["threshold_count"] == 5
    with h5py.File(path) as f:
        assert np.all(f["unwrapPhase"][:, :, 0] == 0) and np.all(f["unwrapPhase"][:, :, 1] == 1)
    # R = 0 is a no-op even on a fresh file
    with h5py.File(path, "w") as f:
        f.create_dataset("unwrapPhase", data=np.ones((10, 2, 2), dtype=np.float32))
        f.create_dataset("coherence", data=np.ones((10, 2, 2), dtype=np.float32))
    rec = mask_by_unw_count(path, count.copy(), 0.0, 10)
    assert rec["pixels_set_to_nodata"] == 0 and rec["threshold_count"] == 0
    with h5py.File(path) as f:
        assert np.all(f["unwrapPhase"][()] == 1)


def test_build_mintpy_opt_replaces_template_line_and_is_recorded(
    tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
):
    stack = _setup_synthetic_stack(
        tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
    )
    out_dir, res = _build(
        tmp_path,
        stack,
        "opt",
        mintpy_options={
            "networkInversion.minTempCoh": 0.8,
            "mintpy.networkInversion.minRedundancy": 2,
        },
    )
    cfg = (out_dir / "mintpy.cfg").read_text(encoding="utf-8")
    assert cfg.count("mintpy.networkInversion.minTempCoh") == 1
    assert cfg.count("mintpy.networkInversion.minRedundancy") == 1
    rec = res["record"]
    assert rec["mintpy_options_user"] == {
        "mintpy.networkInversion.minTempCoh": "0.8",
        "mintpy.networkInversion.minRedundancy": "2",
    }
    eff = rec["mintpy_options_effective"]
    assert eff["mintpy.networkInversion.minTempCoh"] == "0.8"
    assert eff["mintpy.networkInversion.minRedundancy"] == "2"
    assert eff["mintpy.networkInversion.weightFunc"] == "var"
    on_disk = json.loads((out_dir / "skyinsar_build.json").read_text())
    assert on_disk["mintpy_options_user"]["mintpy.networkInversion.minTempCoh"] == "0.8"

    # defaults: nothing user-set, minTempCoh is MintPy's 0.7
    _, res0 = _build(tmp_path, stack, "opt_default")
    assert res0["record"]["mintpy_options_user"] == {}
    assert res0["record"]["mintpy_options_effective"]["mintpy.networkInversion.minTempCoh"] == "0.7"


def test_build_unknown_mintpy_opt_is_usage_invalid_before_any_work(
    tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
):
    from skyinsar.config import mintpy_default_keys
    from skyinsar.errors import SkyInsarError

    if mintpy_default_keys() is None:
        pytest.skip("needs an installed MintPy (keys are checked against its smallbaselineApp.cfg)")
    stack = _setup_synthetic_stack(
        tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
    )
    with pytest.raises(SkyInsarError) as out:
        _build(tmp_path, stack, "badopt", mintpy_options={"networkInversion.minTempCohh": 0.8})
    assert out.value.code == "USAGE-INVALID"
    assert "mintpy.networkInversion.minTempCoh" in out.value.message
    assert not (tmp_path / "badopt" / "inputs").exists()


def test_reference_pixel_must_be_valid_in_all_pairs_used(
    tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
):
    from skyinsar.errors import SkyInsarError

    stack = _setup_synthetic_stack(
        tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
    )
    _punch_first_pair(stack, make_3band_tif)  # pixel (5, 5) is NaN in the first pair only
    lat, lon = 0.02 - 0.001 * 5.5, 0.2 + 0.001 * 5.5
    with pytest.raises(SkyInsarError) as out:
        _build(tmp_path, stack, "ref_two_of_three", ref_lalo=(lat, lon))
    assert out.value.code == "REF-INVALID-PIXEL"
    assert "valid in 2 of 3 interferograms; MintPy requires all" in out.value.message
    # a pixel valid in all three pairs is accepted
    _, res = _build(tmp_path, stack, "ref_all", ref_lalo=(0.02 - 0.001 * 6.5, 0.2 + 0.001 * 6.5))
    assert res["record"]["reference"]["valid_pairs"] == res["record"]["reference"]["total_pairs"]


def test_reference_check_uses_only_pairs_kept_in_the_network(
    tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
):
    stack = _setup_synthetic_stack(
        tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
    )
    # the weakest pair (0.72, sorted second) is dropped by screening; make pixel (5, 5) NaN
    # in that pair only: the reference there is valid in both pairs MintPy uses
    second = sorted(stack[0].glob("phase_coh_*.tif"))[1]
    unw = np.full((16, 20), 2.5, dtype=np.float32)
    coh = np.full((16, 20), 0.72, dtype=np.float32)
    unw[5, 5] = np.nan
    make_3band_tif(second, unw, coh, transform=Affine(0.001, 0.0, 0.2, 0.0, -0.001, 0.02),
                   crs="EPSG:4326", nodata=-9999.0)
    _, res = _build(
        tmp_path, stack, "ref_kept", drop_min_coherence=0.8,
        ref_lalo=(0.02 - 0.001 * 5.5, 0.2 + 0.001 * 5.5),
    )
    ref = res["record"]["reference"]
    assert (ref["valid_pairs"], ref["total_pairs"]) == (2, 2)
