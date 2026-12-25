# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Tests for the quality report (per-pair metrics, triplet closure, screening)."""

from __future__ import annotations

import csv
import json
import math

import numpy as np
import pytest
from affine import Affine

from skyinsar.errors import SkyInsarError
from skyinsar.grid import compute_common_grid, discover_pair_tiffs
from skyinsar.quality import (
    QUALITY_CSV_NAME,
    QUALITY_JSON_NAME,
    compute_quality,
    find_triplets,
    format_quality_lines,
    select_pairs_to_drop,
    summarize_quality,
    write_quality_files,
)
from skyinsar.writer import build_stack
from tests.test_writer import _setup_synthetic_stack

TRANSFORM = Affine(0.001, 0.0, 0.2, 0.0, -0.001, 0.02)
H, W = 20, 24


def _field(seed_phase: float) -> np.ndarray:
    """Smooth, jump-free phase field (a ramp)."""
    y, x = np.mgrid[0:H, 0:W].astype(np.float32)
    return (0.05 * x + 0.03 * y + seed_phase).astype(np.float32)


def _write_stack(tmp_path, unw_by_pair, coh_by_pair=None, wrapped_by_pair=None, nodata=None):
    from tests.conftest import write_geotiff

    raw = tmp_path / "raw"
    raw.mkdir(exist_ok=True)
    for (d1, d2), unw in unw_by_pair.items():
        coh = (coh_by_pair or {}).get((d1, d2), np.full((H, W), 0.8, dtype=np.float32))
        wrapped = (wrapped_by_pair or {}).get((d1, d2))
        if wrapped is None:
            wrapped = np.angle(np.exp(1j * np.nan_to_num(unw))).astype(np.float32)
        stack = np.stack([wrapped, unw, coh]).astype(np.float32)
        write_geotiff(
            raw / f"phase_coh_{d1}T000000_{d2}T000000.tif",
            stack,
            transform=TRANSFORM,
            nodata=nodata,
        )
    pairs = discover_pair_tiffs(raw)
    grid, windows = compute_common_grid(
        [p.path for p in pairs], require_common_lattice=True, min_bands=3
    )
    return pairs, grid, windows


def _consistent(dates=("20260101", "20260107", "20260113")):
    """Phases phi_d so that unw_ij = phi_j - phi_i (zero closure)."""
    phi = {d: _field(0.7 * i) * (1 + i) for i, d in enumerate(dates)}
    out = {}
    for i, a in enumerate(dates):
        for b in dates[i + 1 :]:
            out[(a, b)] = (phi[b] - phi[a]).astype(np.float32)
    return out


def test_find_triplets_only_complete_triangles():
    keys = [("a", "b"), ("b", "c"), ("a", "c"), ("c", "d")]
    trips = find_triplets(keys)
    assert trips == [((0, 1), (1, 1), (2, 1))]


def test_clean_stack_metrics(tmp_path):
    unw = _consistent()
    pairs, grid, windows = _write_stack(tmp_path, unw)
    q = compute_quality(pairs, windows, grid.length, grid.width, row_chunk=7)
    assert len(q["triplets"]) == 1
    t = q["triplets"][0]
    assert t["dates"] == ["20260101", "20260107", "20260113"]
    assert t["frac_nonzero"] == 0.0 and t["frac_off_mode"] == 0.0 and t["modal_k"] == 0
    assert t["median_abs_closure"] < 0.02  # histogram resolution only
    for p in q["pairs"]:
        assert p["valid_fraction"] == 1.0
        assert p["coh_mean"] == pytest.approx(0.8, abs=1e-5)
        assert p["coh_median"] == pytest.approx(0.8, abs=2e-3)
        assert p["cong_rms"] < 1e-3 and p["cong_p95_abs"] < 1e-2
        assert p["jump_frac"] == 0.0
        assert p["n_triplets"] == 1 and "n_triplets_failing" not in p


def test_chunking_does_not_change_results(tmp_path):
    unw = _consistent()
    unw[("20260101", "20260107")][8:12, 5:9] += 2 * math.pi
    pairs, grid, windows = _write_stack(tmp_path, unw)
    a = compute_quality(pairs, windows, grid.length, grid.width, row_chunk=256)
    b = compute_quality(pairs, windows, grid.length, grid.width, row_chunk=3)
    for key in ("pairs", "triplets"):
        for ra, rb in zip(a[key], b[key], strict=True):
            for k, v in ra.items():
                if isinstance(v, float):
                    assert rb[k] == pytest.approx(v, rel=1e-9, abs=1e-12), k
                else:
                    assert rb[k] == v, k


def test_nan_nodata_and_genuine_zero_validity(tmp_path):
    unw = _consistent()
    first = unw[("20260101", "20260107")]
    first[0, 0] = np.nan
    first[0, 1] = -9999.0  # NoData value
    first[5, 5] = 0.0  # genuine zero phase: valid
    pairs, grid, windows = _write_stack(tmp_path, unw, nodata=-9999.0)
    q = compute_quality(pairs, windows, grid.length, grid.width)
    p0 = q["pairs"][0]
    assert p0["valid_pixels"] == H * W - 2
    assert q["pairs"][1]["valid_pixels"] == H * W


def test_integer_ambiguity_and_constant_offset(tmp_path):
    unw = _consistent()
    unw[("20260101", "20260113")][0:5, :] += 2 * math.pi  # 5 of 20 rows
    pairs, grid, windows = _write_stack(tmp_path, unw)
    t = compute_quality(pairs, windows, grid.length, grid.width)["triplets"][0]
    # closure = u12 + u23 - u13: -1 cycle on the shifted rows
    assert t["frac_nonzero"] == pytest.approx(0.25)
    assert t["modal_k"] == 0 and t["frac_off_mode"] == pytest.approx(0.25)
    assert "failing" not in t

    unw2 = _consistent()
    unw2[("20260101", "20260113")] += 2 * math.pi  # whole scene, arbitrary constant
    tmp2 = tmp_path / "second"
    tmp2.mkdir()
    pairs, grid, windows = _write_stack(tmp2, unw2)
    t2 = compute_quality(pairs, windows, grid.length, grid.width)["triplets"][0]
    assert t2["frac_nonzero"] == 1.0
    assert t2["modal_k"] == -1 and t2["frac_off_mode"] == 0.0


def test_jump_and_congruence_metrics(tmp_path):
    unw = _consistent()
    jumped = unw[("20260101", "20260107")]
    jumped[:, 12:] += 4.0  # one vertical edge: H neighbours cross it
    bad_wrapped = {
        ("20260107", "20260113"): (
            np.angle(np.exp(1j * (unw[("20260107", "20260113")] + 1.0)))
        ).astype(np.float32)
    }
    pairs, grid, windows = _write_stack(tmp_path, unw, wrapped_by_pair=bad_wrapped)
    q = compute_quality(pairs, windows, grid.length, grid.width)
    by = {(p["date1"], p["date2"]): p for p in q["pairs"]}
    n_h = H * (W - 1)
    n_v = (H - 1) * W
    assert by[("20260101", "20260107")]["jump_frac"] == pytest.approx(H / (n_h + n_v))
    bad = by[("20260107", "20260113")]
    assert bad["cong_rms"] == pytest.approx(1.0, abs=1e-3)
    # constant residual of 1 rad: median and 95th percentile (histogram resolution pi/2000)
    assert bad["cong_median_abs"] == pytest.approx(1.0, abs=2e-3)
    assert bad["cong_p95_abs"] == pytest.approx(1.0, abs=2e-3)
    assert "cong_frac_gt05" not in bad


def test_write_files_and_summary(tmp_path):
    pairs, grid, windows = _write_stack(tmp_path, _consistent())
    q = compute_quality(pairs, windows, grid.length, grid.width)
    select_pairs_to_drop(q)
    files = write_quality_files(q, tmp_path / "out")
    assert files["json"].name == QUALITY_JSON_NAME and files["csv"].name == QUALITY_CSV_NAME
    doc = json.loads(files["json"].read_text(encoding="utf-8"))
    assert set(doc) >= {"pairs", "triplets", "thresholds", "screening"}
    rows = list(csv.DictReader(files["csv"].open(encoding="utf-8")))
    assert len(rows) == 3 and rows[0]["date1"] == "20260101" and rows[0]["dropped"] == "False"
    summary = summarize_quality(q)
    assert summary["num_triplets"] == 1 and "num_triplets_failing" not in summary
    assert "closure_failing_fraction" not in doc["thresholds"]
    assert "congruence_residual_rad" not in doc["thresholds"]
    assert 1 <= len(format_quality_lines(summary)) <= 5


def _quality_rows(coh, keys):
    return {
        "thresholds": {},
        "pairs": [
            {"date1": a, "date2": b, "coh_mean": c, "closure_frac": f}
            for (a, b), (c, f) in zip(keys, coh, strict=True)
        ],
        "triplets": [],
    }


def test_screening_drops_but_keeps_network_connected():
    # chain a-b, b-c plus shortcut a-c. Pair a-b and b-c are weak but each is needed
    # for covering b once the other is gone.
    keys = [("a", "b"), ("b", "c"), ("a", "c")]
    q = _quality_rows([(0.2, 0.0), (0.1, 0.0), (0.9, 0.0)], keys)
    keep = select_pairs_to_drop(q, min_coherence=0.5)
    # worst (b-c, 0.1) goes first; dropping a-b too would orphan b -> kept
    assert keep.tolist() == [True, False, True]
    info = q["screening"]
    assert [d["pair"] for d in info["dropped"]] == [["b", "c"]]
    assert [d["pair"] for d in info["kept_for_connectivity"]] == [["a", "b"]]
    assert "coh_mean" in info["dropped"][0]["reasons"][0]
    assert q["pairs"][1]["dropped"] is True and q["pairs"][0]["dropped"] is False


def test_screening_off_by_default_and_by_closure():
    keys = [("a", "b"), ("b", "c"), ("a", "c")]
    q = _quality_rows([(0.2, 0.9), (0.9, 0.0), (0.9, 0.0)], keys)
    assert select_pairs_to_drop(q).all()
    assert q["screening"]["enabled"] is False
    keep = select_pairs_to_drop(q, max_closure_frac=0.5)
    assert keep.tolist() == [False, True, True]


@pytest.fixture
def synthetic(tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof):
    return _setup_synthetic_stack(
        tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
    )


def test_build_writes_quality_and_records_summary(tmp_path, synthetic):
    raw_dir, orbit_dir, dem_tif, _ = synthetic
    out = tmp_path / "out"
    res = build_stack(raw_dir, out, dem=dem_tif, orbit_dir=orbit_dir, offline=True)
    assert (out / "quality.json").is_file() and (out / "quality.csv").is_file()
    rec = json.loads((out / "skyinsar_build.json").read_text(encoding="utf-8"))
    assert rec["quality"]["num_pairs"] == 3 and rec["quality"]["num_triplets"] == 1
    assert rec["quality"]["files"]["json"].endswith("quality.json")
    assert rec["quality"]["screening"]["enabled"] is False
    assert res["quality_lines"]
    import h5py

    with h5py.File(out / "inputs" / "ifgramStack.h5", "r") as f:
        assert f["dropIfgram"][:].all()


def test_build_screening_sets_dropifgram(tmp_path, synthetic):
    raw_dir, orbit_dir, dem_tif, _ = synthetic
    out = tmp_path / "out"
    # pair coherences are 0.85, 0.72, 0.90; drop the weakest one (0.72)
    build_stack(
        raw_dir, out, dem=dem_tif, orbit_dir=orbit_dir, offline=True, drop_min_coherence=0.8
    )
    import h5py

    with h5py.File(out / "inputs" / "ifgramStack.h5", "r") as f:
        assert f["dropIfgram"][:].tolist() == [True, False, True]
    rec = json.loads((out / "skyinsar_build.json").read_text(encoding="utf-8"))
    assert rec["quality"]["screening"]["dropped"][0]["pair"] == ["20251125", "20251207"]
    # MintPy's modify_network would reset dropIfgram unless the template lists the pairs
    cfg = (out / "mintpy.cfg").read_text(encoding="utf-8")
    assert "mintpy.network.excludeDate12" in cfg
    assert "= 20251125_20251207" in cfg


def test_build_without_screening_writes_no_exclude_list(tmp_path, synthetic):
    raw_dir, orbit_dir, dem_tif, _ = synthetic
    out = tmp_path / "out"
    build_stack(raw_dir, out, dem=dem_tif, orbit_dir=orbit_dir, offline=True)
    assert "excludeDate12" not in (out / "mintpy.cfg").read_text(encoding="utf-8")


def test_build_no_quality_and_conflicting_options(tmp_path, synthetic):
    raw_dir, orbit_dir, dem_tif, _ = synthetic
    out = tmp_path / "out"
    res = build_stack(raw_dir, out, dem=dem_tif, orbit_dir=orbit_dir, offline=True, quality=False)
    assert not (out / "quality.json").exists() and "quality" not in res["record"]
    with pytest.raises(ValueError):
        build_stack(
            raw_dir, tmp_path / "o2", dem=dem_tif, orbit_dir=orbit_dir, offline=True,
            quality=False, drop_min_coherence=0.5,
        )


def test_build_records_geoid_and_passes_offline(tmp_path, synthetic):
    import h5py

    from skyinsar import writer

    raw_dir, orbit_dir, dem_tif, _ = synthetic
    out = tmp_path / "out"
    seen = {}
    real = writer.compute_stack_geometry

    def spy(*args, **kwargs):
        seen.update(kwargs)
        return real(*args, **kwargs)

    from unittest.mock import patch

    with patch.object(writer, "compute_stack_geometry", spy):
        res = build_stack(raw_dir, out, dem=dem_tif, orbit_dir=orbit_dir, offline=True)
    assert seen["offline"] is True
    assert seen["dem_datum"] == "unknown"
    geoid = res["record"]["geoid"]
    assert set(geoid) == {"model", "correction"}
    with h5py.File(out / "inputs" / "ifgramStack.h5", "r") as f:
        assert f.attrs["GEOID_MODEL"] == geoid["model"]
        assert f.attrs["GEOID_CORRECTION"] == geoid["correction"]
    with h5py.File(out / "inputs" / "geometryGeo.h5", "r") as f:
        assert f.attrs["GEOID_MODEL"] == geoid["model"]
    on_disk = json.loads((out / "skyinsar_build.json").read_text(encoding="utf-8"))
    assert on_disk["geoid"] == geoid


@pytest.mark.parametrize("dem, datum", [("glo30", None), ("glo30", "auto"), ("local", "EGM96")])
def test_missing_geoid_grid_stops_before_the_long_steps(
    synthetic, tmp_path, monkeypatch, dem, datum
):
    from skyinsar import dem as dem_module
    from skyinsar import writer

    raw_dir, orbit_dir, dem_tif, _ = synthetic

    class NoGrid:
        def transform(self, x, y, z):
            return x, y, z  # PROJ's silent no-op when the grid is missing

    monkeypatch.setattr(
        dem_module.pyproj.Transformer, "from_crs", lambda *a, **k: NoGrid()
    )

    def too_late(*args, **kwargs):
        raise AssertionError("quality step started before the geoid check")

    monkeypatch.setattr(writer, "compute_quality", too_late)
    with pytest.raises(SkyInsarError) as exc:
        build_stack(
            raw_dir,
            tmp_path / "out",
            dem=dem_tif if dem == "local" else dem,
            dem_datum=datum,
            orbit_dir=orbit_dir,
            offline=True,
        )
    assert exc.value.code == "GEOID-UNAVAILABLE"


# ---- review fixes: integer cycles beyond +-10, closure attribution, memory ----


def test_closure_cycles_beyond_ten_are_not_clipped(tmp_path):
    unw = _consistent()
    # closure c = u12 + u23 - u13: +12 cycles on 12 of 20 rows, +15 on the other 8
    unw[("20260101", "20260113")][:12, :] -= 12 * 2 * math.pi
    unw[("20260101", "20260113")][12:, :] -= 15 * 2 * math.pi
    pairs, grid, windows = _write_stack(tmp_path, unw)
    t = compute_quality(pairs, windows, grid.length, grid.width)["triplets"][0]
    assert t["modal_k"] == 12
    assert t["frac_off_mode"] == pytest.approx(0.4)
    assert (t["k_min"], t["k_max"]) == (12, 15)
    # remainder after removing the modal cycle, not a saturated 20 rad
    assert t["median_abs_closure"] < 0.02

    unw2 = _consistent()
    unw2[("20260101", "20260113")] += 20 * 2 * math.pi  # constant -20 cycles
    tmp2 = tmp_path / "second"
    tmp2.mkdir()
    pairs, grid, windows = _write_stack(tmp2, unw2)
    t2 = compute_quality(pairs, windows, grid.length, grid.width)["triplets"][0]
    assert t2["modal_k"] == -20 and t2["frac_off_mode"] == 0.0
    assert t2["median_abs_closure"] < 0.02


def test_pair_closure_is_min_over_triplets(tmp_path):
    d = ("20260101", "20260107", "20260113", "20260119")
    phi = {x: _field(0.7 * i) * (1 + i) for i, x in enumerate(d)}
    keys = [(d[0], d[1]), (d[0], d[2]), (d[1], d[2]), (d[1], d[3]), (d[2], d[3])]
    unw = {k: (phi[k[1]] - phi[k[0]]).astype(np.float32) for k in keys}
    unw[(d[0], d[2])][:6, :] += 2 * math.pi  # 6 of 20 rows = 30 % corrupted
    pairs, grid, windows = _write_stack(tmp_path, unw)
    q = compute_quality(pairs, windows, grid.length, grid.width)
    by = {(p["date1"], p["date2"]): p for p in q["pairs"]}
    # (1,3) and (1,2) are only in the off-mode triplet 123: inherently ambiguous
    assert by[(d[0], d[2])]["closure_frac"] == pytest.approx(0.30)
    assert by[(d[0], d[1])]["closure_frac"] == pytest.approx(0.30)
    # (2,3) is also in the clean triplet 234 -> cleared; so are (2,4) and (3,4)
    assert by[(d[1], d[2])]["closure_frac"] == 0.0 and by[(d[1], d[2])]["n_triplets"] == 2
    assert by[(d[1], d[3])]["closure_frac"] == 0.0
    assert by[(d[2], d[3])]["closure_frac"] == 0.0
    keep = select_pairs_to_drop(q, max_closure_frac=0.05)
    # clean (2,3), (2,4), (3,4) are never dropped. (1,2) and (1,3) tie (ambiguity); one
    # of them goes and the other is kept so that date 1 stays connected.
    assert keep[2] and keep[3] and keep[4]
    assert keep[:2].sum() == 1
    assert len(q["screening"]["kept_for_connectivity"]) == 1


def test_pair_in_no_triplet_has_no_closure_and_is_not_dropped():
    keys = [("a", "b"), ("c", "d")]
    q = _quality_rows([(0.9, None), (0.9, None)], keys)
    assert select_pairs_to_drop(q, max_closure_frac=0.0).all()


def test_row_chunk_is_honoured_and_handles_closed_on_error(tmp_path, monkeypatch):
    from skyinsar import quality as qmod

    pairs, grid, windows = _write_stack(tmp_path, _consistent())
    spans = []
    real = qmod.read_band_valid

    def spy(src, band, window, r0, r1):
        spans.append(r1 - r0)
        return real(src, band, window, r0, r1)

    monkeypatch.setattr(qmod, "read_band_valid", spy)
    compute_quality(pairs, windows, grid.length, grid.width, row_chunk=3)
    assert max(spans) == 3  # was silently raised to 8

    monkeypatch.setattr(qmod, "read_band_valid", real)
    opened = []
    real_open = qmod.rasterio.open

    def flaky(path, *a, **k):
        if len(opened) == 2:
            raise OSError("boom")
        ds = real_open(path, *a, **k)
        opened.append(ds)
        return ds

    monkeypatch.setattr(qmod.rasterio, "open", flaky)
    with pytest.raises(OSError):
        compute_quality(pairs, windows, grid.length, grid.width)
    assert len(opened) == 2 and all(ds.closed for ds in opened)


def test_memory_budget_limits_rows_without_floor_of_eight(tmp_path, monkeypatch):
    from skyinsar import quality as qmod

    pairs, grid, windows = _write_stack(tmp_path, _consistent())
    spans = []
    real = qmod.read_band_valid
    monkeypatch.setattr(
        qmod, "read_band_valid", lambda *a: (spans.append(a[4] - a[3]), real(*a))[1]
    )
    # 24 cols x 4 B x 6 live arrays = 576 B per row; 2 KB budget -> 3 rows
    compute_quality(
        pairs, windows, grid.length, grid.width, row_chunk=256, memory_budget_mb=2048 / 1024**2
    )
    assert max(spans) == 3


def test_compute_quality_keeps_at_most_three_files_open_and_caps_gdal_cache(
    tmp_path, monkeypatch
):
    """Only the files of one triplet are open at a time and GDAL's cache is capped.

    Holding every pair of a large stack open at once needs GDAL's default block cache
    (5 % of RAM) and a high peak memory; capping that cache alone makes the step much
    slower (every block is decoded several times).
    """
    import rasterio

    from skyinsar import quality as quality_mod

    pairs, grid, windows = _write_stack(tmp_path, _consistent())
    seen = []
    real_env = rasterio.Env

    def spy(*args, **kwargs):
        seen.append(kwargs.get("GDAL_CACHEMAX"))
        return real_env(*args, **kwargs)

    open_now, max_open = [0], [0]
    real_open = rasterio.open

    class Tracked:
        def __init__(self, ds):
            self.ds = ds

        def __getattr__(self, name):
            return getattr(self.ds, name)

        def __enter__(self):
            open_now[0] += 1
            max_open[0] = max(max_open[0], open_now[0])
            self.ds.__enter__()
            return self

        def __exit__(self, *exc):
            open_now[0] -= 1
            return self.ds.__exit__(*exc)

    monkeypatch.setattr(quality_mod.rasterio, "Env", spy)
    monkeypatch.setattr(quality_mod.rasterio, "open", lambda *a, **k: Tracked(real_open(*a, **k)))
    capped = compute_quality(pairs, windows, grid.length, grid.width, gdal_cache_mb=8)
    monkeypatch.undo()
    default = compute_quality(pairs, windows, grid.length, grid.width)
    assert seen == [8]
    assert quality_mod.GDAL_CACHE_MB <= 512
    assert max_open[0] <= 3
    assert capped["pairs"] == default["pairs"] and capped["triplets"] == default["triplets"]


# --- Loop-closure rule (suspect acquisition dates, suggestion only) -------------

_DATES5 = ("20260101", "20260107", "20260113", "20260119", "20260125")


def _noisy_pairs_of(unw, date, sigma=3.0, seed=7):
    """Large, pair-specific phase errors on every pair that contains ``date``.

    (A per-date constant error would cancel in every closure, so each pair gets its own.)
    """
    rng = np.random.default_rng(seed)
    for key in unw:
        if date in key:
            unw[key] = (unw[key] + rng.normal(0.0, sigma, (H, W))).astype(np.float32)


def test_loop_closure_loop_rms_matches_reference_formula(tmp_path):
    from skyinsar.quality import LOOP_CLOSURE_THRE_RAD

    assert LOOP_CLOSURE_THRE_RAD == 1.5
    unw = _consistent()
    rng = np.random.default_rng(3)
    err = rng.normal(0.0, 1.0, (H, W)).astype(np.float32)
    err[:, :6] += 2 * math.pi * 2  # a whole block two cycles off
    unw[("20260101", "20260113")] = (unw[("20260101", "20260113")] + err).astype(np.float32)
    pairs, grid, windows = _write_stack(tmp_path, unw)
    t = compute_quality(pairs, windows, grid.length, grid.width, row_chunk=7)["triplets"][0]
    c = (
        unw[("20260101", "20260107")].astype(np.float64)
        + unw[("20260107", "20260113")]
        - unw[("20260101", "20260113")]
    )
    ref = c - 2 * math.pi * np.round(np.median(c) / (2 * math.pi))
    assert t["loop_rms_rad"] == pytest.approx(float(np.sqrt(np.mean(ref**2))), rel=1e-4)


def test_loop_closure_constant_cycle_offset_has_zero_rms(tmp_path):
    unw = _consistent()
    unw[("20260101", "20260113")] += 4 * math.pi
    pairs, grid, windows = _write_stack(tmp_path, unw)
    q = compute_quality(pairs, windows, grid.length, grid.width)
    assert q["triplets"][0]["loop_rms_rad"] < 0.02
    assert q["loop_closure"]["suspect_dates"] == []


def test_loop_closure_one_corrupted_date_is_the_only_suspect(tmp_path):
    unw = _consistent(_DATES5)
    _noisy_pairs_of(unw, "20260113")
    pairs, grid, windows = _write_stack(tmp_path, unw)
    q = compute_quality(pairs, windows, grid.length, grid.width, row_chunk=6)
    lic = q["loop_closure"]
    assert lic["loop_thre_rad"] == 1.5
    assert q["thresholds"]["loop_rms_rad"] == 1.5
    assert lic["suspect_dates"] == ["20260113"]
    assert len(lic["bad_pairs"]) == 4 and all("20260113" in p for p in lic["bad_pairs"])
    status = {(r["date1"], r["date2"]): r["loop_status"] for r in q["pairs"]}
    for (a, b), st in status.items():
        assert st == ("bad" if "20260113" in (a, b) else "good")
    for t in q["triplets"]:
        assert t["loop_bad"] == ("20260113" in t["dates"])
        assert (t["loop_rms_rad"] >= 1.5) == t["loop_bad"]
    # a clean pair that also sits in a bad loop is rescued by its good loop
    assert status[("20260107", "20260119")] == "good"
    # the report only suggests: no screening, nothing dropped
    assert q["screening"]["dropped"] == [] and not q["screening"]["enabled"]
    lines = format_quality_lines(summarize_quality(q))
    warn = [x for x in lines if "Suspect acquisition date" in x]
    assert len(warn) == 1
    assert "20260113" in warn[0] and "--mintpy-opt network.excludeDate=20260113" in warn[0]
    assert "may be corrupted" in warn[0]
    assert "enter only one loop" in warn[0]
    assert "weaker than for dates in several loops" in warn[0]


def test_loop_closure_clean_stack_has_no_suspect_date_and_no_warning(tmp_path):
    pairs, grid, windows = _write_stack(tmp_path, _consistent(_DATES5))
    q = compute_quality(pairs, windows, grid.length, grid.width)
    assert q["loop_closure"]["suspect_dates"] == [] and q["loop_closure"]["bad_pairs"] == []
    assert all(r["loop_status"] == "good" for r in q["pairs"])
    assert not any("Suspect" in x for x in format_quality_lines(summarize_quality(q)))


def test_loop_closure_pair_in_bad_and_good_loop_is_good_and_no_loop_pairs_are_kept():
    from skyinsar.quality import assess_loop_closure

    pair_rows = [
        {"date1": "a", "date2": "b"},  # 0
        {"date1": "b", "date2": "c"},  # 1
        {"date1": "a", "date2": "c"},  # 2
        {"date1": "c", "date2": "d"},  # 3
        {"date1": "b", "date2": "d"},  # 4
        {"date1": "d", "date2": "e"},  # 5  in no loop
    ]
    triplets = [{"loop_rms_rad": 5.0}, {"loop_rms_rad": 0.1}]
    idx = [[0, 1, 2], [1, 3, 4]]  # (a,b,c) bad; (b,c,d) good
    lic = assess_loop_closure(pair_rows, triplets, idx)
    st = [r["loop_status"] for r in pair_rows]
    assert st == ["bad", "good", "bad", "good", "good", "no_loop"]
    assert lic["bad_pairs"] == [["a", "b"], ["a", "c"]]
    # a: every pair bad -> suspect; b, c are rescued by (b,c,d); e: its only pair is
    # no_loop, which are kept
    assert lic["suspect_dates"] == ["a"]
    assert triplets[0]["loop_bad"] and not triplets[1]["loop_bad"]
    # a loop without valid pixels has an infinite RMS: bad
    t2 = [{"loop_rms_rad": None}]
    rows2 = [{"date1": "a", "date2": "b"}, {"date1": "b", "date2": "c"},
             {"date1": "a", "date2": "c"}]
    lic2 = assess_loop_closure(rows2, t2, [[0, 1, 2]])
    # every date of the stack fails: no date is listed
    assert lic2["suspect_dates"] == [] and lic2["all_dates_fail"] is True
    assert lic["all_dates_fail"] is False


def test_loop_closure_coherence_mask_excludes_low_coherence_pixels(tmp_path):
    from skyinsar.quality import LOOP_CLOSURE_COH_MIN

    assert LOOP_CLOSURE_COH_MIN == 0.5
    unw = _consistent()
    rng = np.random.default_rng(5)
    err = rng.normal(0.0, 4.0, (H, W)).astype(np.float32)
    err[:, 12:] = 0.0  # right half is clean
    unw[("20260101", "20260113")] = (unw[("20260101", "20260113")] + err).astype(np.float32)
    coh = {k: np.full((H, W), 0.8, dtype=np.float32) for k in unw}
    coh[("20260101", "20260113")][:, :12] = 0.3  # the noisy half is incoherent
    pairs, grid, windows = _write_stack(tmp_path, unw, coh_by_pair=coh)
    q = compute_quality(pairs, windows, grid.length, grid.width, row_chunk=7)
    t = q["triplets"][0]
    assert t["loop_rms_rad"] < 0.02
    assert t["loop_px_frac"] == pytest.approx(0.5)
    assert q["loop_closure"]["suspect_dates"] == []
    # the other closure statistics still use every valid pixel
    assert t["valid_pixels"] == H * W
    # with high coherence everywhere the same errors fail the loop
    (tmp_path / "hi").mkdir()
    pairs, grid, windows = _write_stack(tmp_path / "hi", unw)
    q2 = compute_quality(pairs, windows, grid.length, grid.width)
    assert q2["triplets"][0]["loop_rms_rad"] > 1.5
    # a triplet with no pixel above the coherence limit has no RMS and is bad
    coh_all = {k: np.full((H, W), 0.4, dtype=np.float32) for k in unw}
    (tmp_path / "low").mkdir()
    pairs, grid, windows = _write_stack(tmp_path / "low", unw, coh_by_pair=coh_all)
    q3 = compute_quality(pairs, windows, grid.length, grid.width)
    assert q3["triplets"][0]["loop_rms_rad"] is None
    assert q3["triplets"][0]["loop_px_frac"] == 0.0
    assert q3["triplets"][0]["loop_bad"] is True


def test_loop_closure_all_dates_fail_lists_no_date_and_no_exclude_hint(tmp_path):
    unw = _consistent()
    _noisy_pairs_of(unw, "20260101")
    _noisy_pairs_of(unw, "20260113", seed=11)
    pairs, grid, windows = _write_stack(tmp_path, unw)
    q = compute_quality(pairs, windows, grid.length, grid.width)
    lic = q["loop_closure"]
    assert lic["num_bad_loops"] == 1 and len(lic["bad_pairs"]) == 3
    assert lic["suspect_dates"] == [] and lic["all_dates_fail"] is True
    lines = format_quality_lines(summarize_quality(q))
    warn = [x for x in lines if x.startswith("WARNING")]
    assert len(warn) == 1
    assert "every acquisition date" in warn[0] and "numTriNonzeroIntAmbiguity.h5" in warn[0]
    assert "excludeDate" not in warn[0] and "20260101" not in warn[0]
    assert not any("Suspect acquisition date" in x for x in lines)


def test_loop_closure_json_keys(tmp_path):
    pairs, grid, windows = _write_stack(tmp_path, _consistent(_DATES5))
    q = compute_quality(pairs, windows, grid.length, grid.width)
    lic = q["loop_closure"]
    assert lic["coh_min"] == 0.5 and lic["all_dates_fail"] is False
    assert q["thresholds"]["loop_coh_min"] == 0.5
    assert "coherence >= 0.5" in lic["rule"]
    assert all(t["loop_px_frac"] == pytest.approx(1.0) for t in q["triplets"])
    s = summarize_quality(q)["loop_closure"]
    assert s["coh_min"] == 0.5 and s["all_dates_fail"] is False
