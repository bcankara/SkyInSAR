# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""
Pure h5py + numpy direct MintPy HDF5 stack writer and ``build`` orchestrator.

Reads raw 3-band CDSE openEO GeoTIFFs directly in row chunks (Band 2 = unwrapped
phase, Band 3 = coherence) and writes MintPy-compatible:
  - ``<out>/inputs/ifgramStack.h5``
  - ``<out>/inputs/geometryGeo.h5``
  - ``<out>/mintpy.cfg``
  - ``<out>/skyinsar_build.json`` (wall-clock timing & peak memory run record)

No intermediate GeoTIFF splitting, ``.rsc`` sidecars, or MintPy import is needed.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import math
import os
import re
import sys
import time
import tracemalloc
from pathlib import Path

import h5py
import numpy as np
import rasterio
from rasterio.windows import Window

from skyinsar.acquisitions import (
    build_acquisition_table,
    parse_acquisition_times,
    read_job_context,
)
from skyinsar.cache import atomic_part_path, atomic_write_text, get_catalogue_cache_dir
from skyinsar.config import (
    DEFAULT_CONFIG_NAME,
    EXCLUDE_DATE12_KEY,
    effective_config_options,
    is_unset_value,
    normalize_mintpy_options,
    parse_exclude_date12,
    write_mintpy_config,
)
from skyinsar.constants import (
    DEFAULT_ANTENNA_SIDE,
    DEFAULT_MAX_DEM_NAN_FRACTION,
    DEFAULT_PLATFORM,
    HDF5_PROCESSOR,
    OPENEO_COH_BAND,
    OPENEO_UNW_BAND,
    S1_AZIMUTH_PIXEL_SIZE,
    S1_RANGE_PIXEL_SIZE,
)
from skyinsar.dem import check_dem_nan, check_geoid_grid, prepare_dem
from skyinsar.errors import coded
from skyinsar.geometry import compute_ncorrlooks, compute_stack_geometry, load_orbits
from skyinsar.grid import (
    PairProduct,
    StackGrid,
    compute_common_grid,
    describe_common_area,
    discover_pair_tiffs,
    format_common_area,
)
from skyinsar.network import analyse_network, check_network, find_manifest
from skyinsar.provenance import blocks_from_manifest
from skyinsar.quality import (
    LOOP_CLOSURE_COH_MIN,
    LOOP_CLOSURE_THRE_RAD,
    QUALITY_CSV_NAME,
    QUALITY_JSON_NAME,
    check_fraction,
    check_loop_threshold,
    compute_quality,
    format_quality_lines,
    read_band_valid,
    select_pairs_to_drop,
    summarize_quality,
    write_quality_files,
)
from skyinsar.reference import check_reference_lalo
from skyinsar.snap_header import crosscheck_baselines

logger = logging.getLogger(__name__)


def _beam_swath_digit(sub_swath: str | None) -> str:
    """Extract the numeric swath index (e.g. 'IW2' -> '2') expected by MintPy HDF-EOS5."""
    if not sub_swath:
        return "0"
    digits = "".join(re.findall(r"\d+", str(sub_swath)))
    return digits or "0"


def _corner_ref_attrs(grid: StackGrid, orbit_direction: str) -> dict[str, str]:
    """Build LAT_REF1..4 and LON_REF1..4 in the grid's native coordinates.

    Matches MintPy's ``prep_hyp3`` / ``save_hdfeos5`` convention: ascending
    starts at the southern edge (SW, SE, NW, NE) and descending starts at
    the northern edge (NE, NW, SE, SW), expressed in native grid units
    (degrees for EPSG:4326, metres for UTM).
    """
    west = float(grid.transform.c)
    north = float(grid.transform.f)
    east = west + float(grid.transform.a) * grid.width
    south = north + float(grid.transform.e) * grid.length

    if orbit_direction.upper().startswith("ASC"):
        return {
            "LAT_REF1": repr(south),
            "LAT_REF2": repr(south),
            "LAT_REF3": repr(north),
            "LAT_REF4": repr(north),
            "LON_REF1": repr(west),
            "LON_REF2": repr(east),
            "LON_REF3": repr(west),
            "LON_REF4": repr(east),
        }
    return {
        "LAT_REF1": repr(north),
        "LAT_REF2": repr(north),
        "LAT_REF3": repr(south),
        "LAT_REF4": repr(south),
        "LON_REF1": repr(east),
        "LON_REF2": repr(west),
        "LON_REF3": repr(east),
        "LON_REF4": repr(west),
    }


def build_root_attributes(
    grid: StackGrid,
    geom_result: dict,
    *,
    rlooks: int,
    alooks: int,
    sub_swath: str,
    relative_orbit: int,
    polarisation: str,
    dem_vertical_datum: str,
    file_type: str,
    unit: str,
    start_date: str,
    end_date: str,
) -> dict[str, str]:
    """Assemble MintPy-compatible UTF-8 string root attributes for HDF5 outputs."""
    scene = geom_result["scene"]
    acquisitions = geom_result["acquisitions"]
    platforms = ",".join(sorted({str(a["platform"]) for a in acquisitions if a.get("platform")}))
    ncorrlooks = compute_ncorrlooks(rlooks, alooks, sub_swath=sub_swath)
    orbit_dir = str(scene["ORBIT_DIRECTION"]).upper()

    attrs: dict[str, str] = {
        "FILE_TYPE": file_type,
        "PROCESSOR": HDF5_PROCESSOR,
        "INSAR_PROCESSOR": HDF5_PROCESSOR,
        "WIDTH": str(grid.width),
        "LENGTH": str(grid.length),
        "FILE_LENGTH": str(grid.length),
        "XMIN": "0",
        "XMAX": str(grid.width - 1),
        "YMIN": "0",
        "YMAX": str(grid.length - 1),
        "DATA_TYPE": "float32",
        "UNIT": unit,
        "X_FIRST": repr(float(grid.transform.c)),
        "Y_FIRST": repr(float(grid.transform.f)),
        "X_STEP": repr(float(grid.transform.a)),
        "Y_STEP": repr(float(grid.transform.e)),
        "X_UNIT": grid.x_unit,
        "Y_UNIT": grid.y_unit,
        "PLATFORM": DEFAULT_PLATFORM,
        "PLATFORMS": platforms or DEFAULT_PLATFORM,
        "ORBIT_DIRECTION": orbit_dir,
        "HEADING": repr(float(scene["HEADING"])),
        "CENTER_LINE_UTC": repr(float(scene["CENTER_LINE_UTC"])),
        "STARTING_RANGE": repr(float(scene["STARTING_RANGE"])),
        "SLANT_RANGE_DISTANCE": repr(float(scene["SLANT_RANGE_DISTANCE"])),
        "INCIDENCE_ANGLE": repr(float(scene["INCIDENCE_ANGLE"])),
        "CENTER_INCIDENCE_ANGLE": repr(float(scene["CENTER_INCIDENCE_ANGLE"])),
        "EARTH_RADIUS": repr(float(scene["EARTH_RADIUS"])),
        "HEIGHT": repr(float(scene["HEIGHT"])),
        "WAVELENGTH": repr(float(scene["WAVELENGTH"])),
        "PRF": repr(float(scene["PRF"])),
        "ANTENNA_SIDE": str(DEFAULT_ANTENNA_SIDE),
        "RANGE_PIXEL_SIZE": repr(float(S1_RANGE_PIXEL_SIZE * int(rlooks))),
        "AZIMUTH_PIXEL_SIZE": repr(float(S1_AZIMUTH_PIXEL_SIZE * int(alooks))),
        "RLOOKS": str(int(rlooks)),
        "ALOOKS": str(int(alooks)),
        "NCORRLOOKS": repr(float(ncorrlooks)),
        "START_DATE": str(start_date),
        "END_DATE": str(end_date),
        "REF_DATE": str(geom_result["reference_date"]),
        "beam_mode": "IW",
        "beam_swath": _beam_swath_digit(sub_swath),
        "relative_orbit": str(int(relative_orbit)),
        "POLARIZATION": str(polarisation).upper(),
        "DEM_VERTICAL_DATUM": str(dem_vertical_datum),
    }
    for key in ("GEOID_MODEL", "GEOID_CORRECTION"):
        if scene.get(key) is not None:
            attrs[key] = str(scene[key])

    if grid.epsg is not None:
        attrs["EPSG"] = str(grid.epsg)
    # UTM_ZONE is only written for UTM CRS (never for geographic grids).
    if grid.utm_zone is not None:
        attrs["UTM_ZONE"] = str(grid.utm_zone)

    attrs.update(_corner_ref_attrs(grid, orbit_dir))
    return attrs


def _write_root_attrs(h5file: h5py.File, attrs: dict[str, str]) -> None:
    for key, value in attrs.items():
        h5file.attrs[key] = str(value)


def write_ifgram_stack_h5(
    output_path: str | Path,
    pairs: list[PairProduct],
    grid: StackGrid,
    windows: dict[Path, Window],
    bperp_by_date: dict[str, float] | None = None,
    root_attrs: dict[str, str] | None = None,
    *,
    row_chunk: int = 256,
    keep_ifgram: np.ndarray | None = None,
    valid_count: np.ndarray | None = None,
) -> np.ndarray:
    """Write ``ifgramStack.h5`` in row chunks from raw 3-band openEO GeoTIFFs.

    Returns a boolean ``valid_phase_mask`` of shape ``(grid.length, grid.width)``
    marking pixels with at least one finite (not NaN/NoData) unwrapped phase value in
    the raw GeoTIFFs; the mask comes from the data before the fill, so a genuine 0.0
    phase counts as valid. In the HDF5 file NaN/NoData are stored as 0.0 (the layout
    MintPy expects), so a genuine 0.0 phase is indistinguishable from NoData *inside*
    MintPy; this is a property of the file format and has a probability near zero for
    float32 phase.

    ``keep_ifgram`` is the optional boolean ``dropIfgram`` array (True = keep); the
    default keeps every pair. ``valid_count``, an optional integer array of shape
    ``(grid.length, grid.width)``, is incremented for every *kept* pair (``keep_ifgram``
    True) with a finite unwrapped phase at the pixel (input of :func:`mask_by_unw_count`).
    """
    dest = Path(output_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    num_pairs = len(pairs)
    length, width = grid.length, grid.width
    valid_phase_mask = np.zeros((length, width), dtype=bool)
    if keep_ifgram is not None and np.asarray(keep_ifgram).shape != (num_pairs,):
        raise ValueError("keep_ifgram must have one entry per pair.")
    counted = (
        np.ones(num_pairs, dtype=bool)
        if keep_ifgram is None
        else np.asarray(keep_ifgram, dtype=bool)
    )

    tmp = atomic_part_path(dest)
    try:
        with h5py.File(tmp, "w") as f:
            ds_unw = f.create_dataset(
                "unwrapPhase",
                shape=(num_pairs, length, width),
                maxshape=(None, length, width),
                dtype=np.float32,
                chunks=True,
                compression=None,
            )
            ds_cor = f.create_dataset(
                "coherence",
                shape=(num_pairs, length, width),
                maxshape=(None, length, width),
                dtype=np.float32,
                chunks=True,
                compression=None,
            )

            for idx, pair in enumerate(pairs):
                win = windows[pair.path]
                with rasterio.open(pair.path) as src:
                    for r0 in range(0, length, row_chunk):
                        r1 = min(r0 + row_chunk, length)
                        unw_raw = read_band_valid(src, OPENEO_UNW_BAND, win, r0, r1)
                        cor_raw = read_band_valid(src, OPENEO_COH_BAND, win, r0, r1)
                        unw_ok = np.isfinite(unw_raw)
                        ds_unw[idx, r0:r1, :] = np.where(unw_ok, unw_raw, np.float32(0.0))
                        ds_cor[idx, r0:r1, :] = np.where(
                            np.isfinite(cor_raw), cor_raw, np.float32(0.0)
                        )
                        valid_phase_mask[r0:r1, :] |= unw_ok
                        if valid_count is not None and counted[idx]:
                            valid_count[r0:r1, :] += unw_ok

            now_str = str(time.time())
            ds_unw.attrs["UNIT"] = "radian"
            ds_unw.attrs["MODIFICATION_TIME"] = now_str
            ds_cor.attrs["UNIT"] = "1"
            ds_cor.attrs["MODIFICATION_TIME"] = now_str

            dates_arr = np.array(
                [(p.date1.encode("ascii"), p.date2.encode("ascii")) for p in pairs],
                dtype=np.dtype("S8"),
            )
            f.create_dataset("date", data=dates_arr)

            if bperp_by_date is not None:
                bperp_vals = np.array(
                    [float(bperp_by_date[p.date2] - bperp_by_date[p.date1]) for p in pairs],
                    dtype=np.float32,
                )
                if not np.all(np.isfinite(bperp_vals)):
                    raise coded(
                        "GEOM-NONFINITE", "Non-finite pair perpendicular baseline encountered."
                    )
            else:
                bperp_vals = np.zeros(num_pairs, dtype=np.float32)
            ds_bperp = f.create_dataset("bperp", data=bperp_vals, dtype=np.float32)
            ds_bperp.attrs["UNIT"] = "m"

            if keep_ifgram is None:
                keep_arr = np.ones(num_pairs, dtype=np.bool_)
            else:
                keep_arr = np.asarray(keep_ifgram, dtype=np.bool_)
                if keep_arr.shape != (num_pairs,):
                    raise ValueError("keep_ifgram must have one entry per pair.")
            f.create_dataset("dropIfgram", data=keep_arr)

            if root_attrs:
                _write_root_attrs(f, root_attrs)

        os.replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise

    return valid_phase_mask


UNW_COUNT_SOURCE = "Morishita et al. 2020, Remote Sensing 12(3):424, doi:10.3390/rs12030424"


def mask_by_unw_count(
    h5_path: str | Path,
    unw_count: np.ndarray,
    min_unw_ratio: float,
    n_dates: int,
    *,
    row_chunk: int = 64,
) -> dict:
    """Set pixels with too few valid interferograms to no-data (0) in every pair.

    Rule of Morishita et al. 2020 (Remote Sens. 12(3):424, doi:10.3390/rs12030424;
    reference implementation, maintainers only: LiCSBAS13_sb_inv.py ``n_unw_thre =
    int(n_unw_r_thre * n_im)``, a pixel is kept if ``np.sum(~np.isnan(unwpatch), axis=1) >
    n_unw_thre``). ``unw_count`` holds, per pixel,
    the number of kept interferograms with a finite unwrapped phase; ``n_dates`` is the
    number of acquisition dates of those interferograms. A pixel is kept only when
    ``count > int(min_unw_ratio * n_dates)``; the others are written as 0 in
    ``unwrapPhase`` and ``coherence`` of all pairs (the no-data value MintPy reads). Pixels
    that never had data (count 0) are left as they are and not counted as changed.
    ``min_unw_ratio`` 0 disables the step (off by default).

    Returns the record that goes into ``skyinsar_build.json`` (``unw_count_mask``).
    """
    threshold = int(min_unw_ratio * n_dates) if min_unw_ratio > 0 else 0
    with_data = unw_count > 0
    bad = with_data & (unw_count <= threshold) if min_unw_ratio > 0 else np.zeros_like(with_data)
    record = {
        "rule": "pixel kept only if its number of interferograms with valid unwrapped phase "
        "> int(R x number of acquisition dates); failing pixels are set to no-data in all "
        "interferograms",
        "min_unw_ratio": float(min_unw_ratio),
        "n_dates": int(n_dates),
        "threshold_count": threshold,
        "pixels_with_data": int(with_data.sum()),
        "pixels_set_to_nodata": int(bad.sum()),
        "source": UNW_COUNT_SOURCE,
    }
    if not bad.any():
        return record
    with h5py.File(h5_path, "r+") as f:
        for name in ("unwrapPhase", "coherence"):
            ds = f[name]
            for r0 in range(0, bad.shape[0], row_chunk):
                r1 = min(r0 + row_chunk, bad.shape[0])
                sel = bad[r0:r1]
                if not sel.any():
                    continue
                rows = np.flatnonzero(sel.any(axis=1))
                lo, hi = r0 + int(rows[0]), r0 + int(rows[-1]) + 1
                block = ds[:, lo:hi, :]
                block[:, bad[lo:hi]] = 0.0
                ds[:, lo:hi, :] = block
    return record


def _finalize_ifgram_stack_h5(
    h5_path: Path,
    pairs: list[PairProduct],
    bperp_by_date: dict[str, float],
    root_attrs: dict[str, str],
) -> None:
    """Populate pair ``bperp`` values and root attributes in a staged stack HDF5."""
    bperp_vals = np.array(
        [float(bperp_by_date[p.date2] - bperp_by_date[p.date1]) for p in pairs],
        dtype=np.float32,
    )
    if not np.all(np.isfinite(bperp_vals)):
        raise coded("GEOM-NONFINITE", "Non-finite pair perpendicular baseline encountered.")
    with h5py.File(h5_path, "r+") as f:
        f["bperp"][:] = bperp_vals
        _write_root_attrs(f, root_attrs)


def write_geometry_geo_h5(
    output_path: str | Path,
    *,
    height: np.ndarray,
    incidence: np.ndarray,
    azimuth: np.ndarray,
    slant_range: np.ndarray,
    root_attrs: dict[str, str],
) -> Path:
    """Write ``geometryGeo.h5`` with LZF-compressed float32 2D geometry datasets."""
    dest = Path(output_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    datasets = (
        ("height", np.asarray(height, dtype=np.float32), "m"),
        ("incidenceAngle", np.asarray(incidence, dtype=np.float32), "degree"),
        ("azimuthAngle", np.asarray(azimuth, dtype=np.float32), "degree"),
        ("slantRangeDistance", np.asarray(slant_range, dtype=np.float32), "m"),
    )

    tmp = atomic_part_path(dest)
    try:
        with h5py.File(tmp, "w") as f:
            for name, data, unit in datasets:
                ds = f.create_dataset(
                    name,
                    data=data,
                    dtype=np.float32,
                    chunks=True,
                    compression="lzf",
                )
                ds.attrs["UNIT"] = unit
            _write_root_attrs(f, root_attrs)
        os.replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise

    return dest


def _resolve_acquisitions(
    input_dir: Path,
    pair_dates: set[str],
    *,
    acquisitions: list[dict] | None,
    burst_id: int | None,
    sub_swath: str | None,
    polarisation: str | None,
    cache_dir: str | Path | None,
    offline: bool,
) -> list[dict]:
    """Resolve the acquisition table, using cache or explicit input in ``--offline`` mode."""
    if acquisitions is not None:
        table = [dict(row) for row in acquisitions]
    else:
        context = read_job_context(input_dir)
        eff_burst = burst_id if burst_id is not None else context.get("burst_id")
        eff_swath = sub_swath or context.get("sub_swath")
        eff_pol = (polarisation or context.get("polarization") or "VV").upper()

        local_candidates = [input_dir / "acquisitions.json"]
        if eff_burst is not None and eff_swath:
            cat_dir = get_catalogue_cache_dir(cache_dir)
            local_candidates.append(
                cat_dir / f"acquisitions_{int(eff_burst)}_{str(eff_swath).upper()}_{eff_pol}.json"
            )

        cached_table: list[dict] | None = None
        for cand in local_candidates:
            if cand.is_file():
                try:
                    loaded = json.loads(cand.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if isinstance(loaded, list) and pair_dates.issubset(
                    {str(r.get("date")) for r in loaded}
                ):
                    cached_table = [r for r in loaded if str(r.get("date")) in pair_dates]
                    logger.debug("Loaded acquisition metadata from %s", cand)
                    break

        if cached_table is not None:
            table = cached_table
        elif offline:
            raise coded(
                "ACQ-METADATA-OFFLINE",
                "Offline mode: acquisition metadata covering all pair dates was not found "
                f"in {input_dir / 'acquisitions.json'} or the XDG catalogue cache.",
            )
        else:
            table = build_acquisition_table(
                input_dir,
                burst_id=burst_id,
                sub_swath=sub_swath,
                polarisation=polarisation,
            )
            if eff_burst is not None and eff_swath:
                cat_path = (
                    get_catalogue_cache_dir(cache_dir)
                    / f"acquisitions_{int(eff_burst)}_{str(eff_swath).upper()}_{eff_pol}.json"
                )
                atomic_write_text(cat_path, json.dumps(table, indent=2))

    # Every pair date must have acquisition metadata
    present_dates = {str(row["date"]) for row in table}
    missing = sorted(pair_dates - present_dates)
    if missing:
        raise coded(
            "ACQ-METADATA-MISSING",
            f"Acquisition metadata is missing for pair date(s): {', '.join(missing)}.",
        )
    for row in table:
        if not row.get("azimuth_time"):
            raise coded(
                "ACQ-METADATA-MISSING",
                f"Missing azimuth_time for acquisition date {row['date']}.",
            )

    # Also verify filename timestamps are internally consistent when present
    parse_acquisition_times(input_dir)

    return sorted(
        [row for row in table if str(row["date"]) in pair_dates],
        key=lambda r: str(r["date"]),
    )


def _peak_memory_mb() -> tuple[float, str]:
    """Return ``(peak_mb, metric_name)`` using ``resource`` on POSIX or ``tracemalloc``."""
    try:
        import resource

        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        if sys.platform == "darwin":
            return round(rss / (1024.0 * 1024.0), 3), "ru_maxrss"
        return round(rss / 1024.0, 3), "ru_maxrss"
    except ImportError:
        if tracemalloc.is_tracing():
            _, peak = tracemalloc.get_traced_memory()
            return round(peak / (1024.0 * 1024.0), 3), "tracemalloc"
        return 0.0, "unavailable"


def _remove_stale_quality_files(out_dir: Path) -> None:
    """Delete the quality report of an earlier build; warn for a file that cannot go."""
    for name in (QUALITY_JSON_NAME, QUALITY_CSV_NAME):
        path = out_dir / name
        if not path.is_file():
            continue
        try:
            path.unlink()
        except OSError as exc:  # e.g. open in a spreadsheet on Windows
            logger.warning(
                "Could not delete %s: %s. It belongs to an earlier build, not to this stack.",
                path,
                exc,
            )
        else:
            logger.info("Removed the quality report of an earlier build: %s", name)


def _mintpy_option_warnings(options: dict[str, str]) -> list[str]:
    """Warnings for user MintPy options that the pre-built inputs cannot honour."""
    out = [
        f"{key} has no effect: inputs are pre-built and load_data is skipped."
        for key, value in options.items()
        if key.startswith(("mintpy.subset.", "mintpy.load.")) and not is_unset_value(value)
    ]
    key = "mintpy.unwrapError.method"
    if not is_unset_value(options.get(key, "")):
        out.append(
            f"{key} = {options[key]}: ifgramStack.h5 has no connectComponent dataset, which "
            "MintPy's unwrapping-error correction reads; 'skyinsar run' stops unless it is added."
        )
    return out


def _check_reference_options(options: dict[str, str], lalo: tuple[float, float]) -> None:
    """``INPUT-CONFLICT`` when ``mintpy.reference.lalo`` contradicts ``--ref-lalo``."""
    value = options.get("mintpy.reference.lalo")
    if value is None:
        return
    try:
        given = [float(v) for v in value.split(",")]
    except ValueError:
        given = []
    if given != [float(lalo[0]), float(lalo[1])]:
        raise coded(
            "INPUT-CONFLICT",
            f"--ref-lalo {lalo[0]!r} {lalo[1]!r} contradicts --mintpy-opt "
            f"reference.lalo={value}.",
            hint="Give the reference point once.",
        )


def _check_reference_yx(options: dict[str, str], record: dict) -> None:
    """``INPUT-CONFLICT`` when ``mintpy.reference.yx`` is not the ``--ref-lalo`` pixel."""
    value = options.get("mintpy.reference.yx", "auto")
    if is_unset_value(value):
        return
    try:
        given = [int(v) for v in value.split(",")]
    except ValueError:
        given = []
    if given != [record["y"], record["x"]]:
        raise coded(
            "INPUT-CONFLICT",
            f"--mintpy-opt reference.yx={value} contradicts --ref-lalo, which is pixel "
            f"y={record['y']}, x={record['x']}; MintPy would use --ref-lalo.",
            hint="Give the reference point once.",
        )


def build_stack(
    input_dir: str | Path,
    output_dir: str | Path,
    *,
    dem: str | Path,
    orbit_dir: str | Path | None = None,
    cache_dir: str | Path | None = None,
    overwrite: bool = False,
    offline: bool = False,
    burst_id: int | None = None,
    sub_swath: str | None = None,
    polarisation: str | None = None,
    ref_date: str | None = None,
    dem_datum: str | None = None,
    max_dem_nan_fraction: float = DEFAULT_MAX_DEM_NAN_FRACTION,
    row_chunk: int = 256,
    acquisitions: list[dict] | None = None,
    command: list[str] | None = None,
    manifest: str | Path | None = None,
    drop_disconnected: bool = False,
    quality: bool = True,
    drop_min_coherence: float | None = None,
    drop_max_closure_frac: float | None = None,
    ref_lalo: tuple[float, float] | None = None,
    min_unw_ratio: float = 0.0,
    mintpy_options: dict[str, object] | None = None,
    loop_rms_threshold: float | None = None,
    loop_coh_min: float | None = None,
) -> dict:
    """Build MintPy HDF5 inputs, ``mintpy.cfg`` and ``skyinsar_build.json``.

    Parameters
    ----------
    input_dir : str or Path
        Directory containing raw 3-band CDSE openEO GeoTIFFs.
    output_dir : str or Path
        MintPy working directory to populate with ``inputs/ifgramStack.h5``,
        ``inputs/geometryGeo.h5``, ``mintpy.cfg`` and ``skyinsar_build.json``.
    dem : str or Path
        Local DEM path (file, directory, or zip) or ``"glo30"``.
    orbit_dir : str or Path, optional
        Explicit orbit cache directory override (default: XDG cache).
    cache_dir : str or Path, optional
        Root XDG cache directory override.
    overwrite : bool, default False
        If False, raise ``FileExistsError`` when target outputs already exist.
    offline : bool, default False
        If True, perform zero network calls and fail if any required input is uncached.
    acquisitions : list of dict, optional
        Pre-built acquisition table (skips CDSE catalogue lookup; useful for tests).
    command : list of str, optional
        Command-line invocation recorded in ``skyinsar_build.json``.
    manifest : str or Path, optional
        ``jobs.json`` used by the network check (default: the one in ``input_dir`` or its
        parent folder, if present). Without a manifest only the date graph of the
        downloaded pairs is checked.
    drop_disconnected : bool, default False
        When the pairs form more than one group of dates, keep only the largest group
        (the build otherwise stops with ``NETWORK-DISCONNECTED``).
    quality : bool, default True
        Compute the per-pair and per-triplet quality metrics (``quality.json``,
        ``quality.csv``; see :mod:`skyinsar.quality`). Reads the GeoTIFFs once more,
        no network access.
    drop_min_coherence, drop_max_closure_frac : float, optional
        Screening, off by default: pairs with mean coherence below the first value or
        closure fraction (the minimum over their triplets of the share of pixels off the
        modal integer closure) above the second get ``dropIfgram = False``,
        unless dropping them would disconnect the network or leave a date uncovered.
        Both are fractions in [0, 1]. Needs ``quality=True``.
    ref_lalo : (float, float), optional
        Reference point ``(lat, lon)`` written as ``mintpy.reference.lalo``. It must lie on
        the stack grid (``REF-OUTSIDE-GRID``) and on a pixel with valid phase in all the
        pairs kept in the network (MintPy's own rule; ``REF-INVALID-PIXEL``). Default None
        keeps ``auto`` (MintPy picks the pixel). Recorded as ``reference`` in the build record.
    min_unw_ratio : float, default 0
        Valid-interferogram count rule, off by default (Morishita et al. 2020): a pixel is kept
        only if its number of kept interferograms with valid unwrapped phase is greater than
        ``int(min_unw_ratio * number of dates)``; the others are set to no-data in all pairs
        (:func:`mask_by_unw_count`). The build stops if this would remove every pixel with
        data. Morishita et al. 2020 use 1.0 for the inversion
        and 1.5 for the mask (C-band). Recorded as ``unw_count_mask`` in the build record.
    mintpy_options : dict, optional
        MintPy options (key with or without ``mintpy.``) that replace the template line of
        the same key in ``mintpy.cfg`` or are appended; keys are checked against the
        installed MintPy. Recorded as ``mintpy_options_user`` / ``mintpy_options_effective``.
        A ``network.excludeDate12`` value is merged with the pairs dropped by screening.
    loop_rms_threshold, loop_coh_min : float, optional
        Loop-closure RMS threshold (rad, default 1.5) and the coherence a pixel needs in all
        three interferograms (default 0.5), Morishita et al. 2020. They only change the
        suggestions in the quality report. Need ``quality=True``.
    max_dem_nan_fraction : float, default 0.05
        Largest share of pixels with valid phase that may have no DEM height.

    Returns
    -------
    dict
        Summary dictionary including paths to generated files and timing/memory record.
    """
    from skyinsar import __version__

    screening_requested = drop_min_coherence is not None or drop_max_closure_frac is not None
    if screening_requested and not quality:
        raise coded(
            "INPUT-CONFLICT",
            "--drop-min-coherence / --drop-max-closure-frac need the quality metrics "
            "(do not combine them with --no-quality).",
        )
    loop_requested = loop_rms_threshold is not None or loop_coh_min is not None
    if loop_requested and not quality:
        raise coded(
            "INPUT-CONFLICT",
            "--loop-rms-threshold / --loop-coh-min need the quality metrics "
            "(do not combine them with --no-quality).",
        )
    loop_thre = LOOP_CLOSURE_THRE_RAD if loop_rms_threshold is None else float(loop_rms_threshold)
    coh_min = LOOP_CLOSURE_COH_MIN if loop_coh_min is None else float(loop_coh_min)
    check_loop_threshold(loop_thre)
    check_fraction(coh_min, "--loop-coh-min")
    check_fraction(max_dem_nan_fraction, "--max-dem-nan-fraction")
    if drop_min_coherence is not None:
        check_fraction(drop_min_coherence, "--drop-min-coherence")
    if drop_max_closure_frac is not None:
        check_fraction(drop_max_closure_frac, "--drop-max-closure-frac")
    if not (math.isfinite(min_unw_ratio) and min_unw_ratio >= 0.0):
        raise coded("USAGE-INVALID", "--min-unw-ratio must be a number >= 0 (0 = off).")
    user_mintpy_options = normalize_mintpy_options(mintpy_options)
    if ref_lalo is not None:
        _check_reference_options(user_mintpy_options, ref_lalo)
    option_warnings = _mintpy_option_warnings(user_mintpy_options)
    for warning in option_warnings:
        logger.warning("%s", warning)
    in_dir = Path(input_dir).resolve()
    out_dir = Path(output_dir).resolve()
    if in_dir == out_dir:
        raise coded(
            "BUILD-SAME-DIR",
            "Output directory must be different from the raw input directory "
            f"({out_dir}).",
        )

    inputs_dir = out_dir / "inputs"
    stack_h5 = inputs_dir / "ifgramStack.h5"
    geom_h5 = inputs_dir / "geometryGeo.h5"
    cfg_path = out_dir / DEFAULT_CONFIG_NAME
    record_path = out_dir / "skyinsar_build.json"

    if not overwrite:
        existing = [p for p in (stack_h5, geom_h5, cfg_path) if p.exists()]
        if existing:
            names = ", ".join(str(p) for p in existing)
            raise coded(
                "OUTPUT-EXISTS",
                f"Output file(s) already exist: {names}. Pass --overwrite to replace them.",
            )

    started_tm = False
    if sys.platform == "win32" and not tracemalloc.is_tracing():
        tracemalloc.start()
        started_tm = True

    t_total_start = time.perf_counter()
    step_durations: dict[str, float] = {}
    staged_stack = atomic_part_path(stack_h5)
    staged_geom = atomic_part_path(geom_h5)

    try:
        # 1. Discover raw 3-band pair GeoTIFFs
        t0 = time.perf_counter()
        pairs = discover_pair_tiffs(in_dir)
        pairs, network = check_network(
            pairs, input_dir=in_dir, manifest=manifest, drop_disconnected=drop_disconnected
        )
        step_durations["discover_pairs"] = round(time.perf_counter() - t0, 4)

        # 2. Compute common intersection grid and enforce CRS/lattice consistency
        t0 = time.perf_counter()
        stack_grid, windows = compute_common_grid(
            [p.path for p in pairs],
            require_common_lattice=True,
            min_bands=3,
        )
        common_area = describe_common_area([p.path for p in pairs], stack_grid)
        area_line = format_common_area(common_area)
        if area_line:
            logger.info("%s", area_line)
        step_durations["compute_grid"] = round(time.perf_counter() - t0, 4)

        # A missing geoid grid would stop the build only after the quality and stack steps
        # (minutes on a full stack), so look for it first when the DEM datum is known.
        check_geoid_grid(dem, dem_datum, offline=offline)

        # 2b. Quality metrics and optional screening (no network, no credits); done before the
        # reference check, which uses the pairs kept in the network
        quality_doc: dict | None = None
        quality_summary: dict | None = None
        keep_ifgram: np.ndarray | None = None
        if quality:
            t0 = time.perf_counter()
            quality_doc = compute_quality(
                pairs,
                windows,
                stack_grid.length,
                stack_grid.width,
                row_chunk=row_chunk,
                loop_thre=loop_thre,
                coh_min=coh_min,
            )
            keep_ifgram = select_pairs_to_drop(
                quality_doc,
                min_coherence=drop_min_coherence,
                max_closure_frac=drop_max_closure_frac,
            )
            quality_summary = summarize_quality(quality_doc)
            step_durations["quality"] = round(time.perf_counter() - t0, 4)

        # A user excludeDate12 is added to the screened pairs: check it before writing, and
        # warn when the two lists together disconnect the network (screening alone cannot).
        user_exclude = user_mintpy_options.get(EXCLUDE_DATE12_KEY)
        if user_exclude is not None and keep_ifgram is not None and not keep_ifgram.all():
            excluded = set(parse_exclude_date12(user_exclude))
            remaining = [
                (p.date1, p.date2)
                for p, keep in zip(pairs, keep_ifgram, strict=True)
                if keep and f"{p.date1}_{p.date2}" not in excluded
            ]
            summary = analyse_network(remaining)
            all_dates = {d for p in pairs for d in (p.date1, p.date2)}
            if not summary["connected"] or summary["num_dates"] != len(all_dates):
                logger.warning(
                    "The screened pairs together with %s disconnect the network or leave a "
                    "date without interferograms.",
                    EXCLUDE_DATE12_KEY,
                )

        reference_record: dict = {"mode": "auto"}
        if ref_lalo is not None:
            kept_pairs = (
                pairs
                if keep_ifgram is None
                else [p for p, keep in zip(pairs, keep_ifgram, strict=True) if keep]
            )
            reference_record = check_reference_lalo(
                stack_grid,
                kept_pairs,
                windows,
                float(ref_lalo[0]),
                float(ref_lalo[1]),
            )
            _check_reference_yx(user_mintpy_options, reference_record)
            if reference_record["valid_pairs"] < reference_record["total_pairs"]:
                logger.warning(
                    "Reference pixel has data in %d of %d interferograms.",
                    reference_record["valid_pairs"],
                    reference_record["total_pairs"],
                )

        # 3. Resolve acquisitions
        t0 = time.perf_counter()
        pair_dates = {d for p in pairs for d in (p.date1, p.date2)}
        table = _resolve_acquisitions(
            in_dir,
            pair_dates,
            acquisitions=acquisitions,
            burst_id=burst_id,
            sub_swath=sub_swath,
            polarisation=polarisation,
            cache_dir=cache_dir,
            offline=offline,
        )
        step_durations["acquisitions"] = round(time.perf_counter() - t0, 4)

        # 4. Resolve and read orbits (XDG cache, --offline)
        t0 = time.perf_counter()
        orbits = load_orbits(
            table,
            cache_dir=cache_dir,
            orbit_dir=orbit_dir,
            offline=offline,
        )
        step_durations["orbits"] = round(time.perf_counter() - t0, 4)

        # 5. Prepare DEM onto stack grid
        t0 = time.perf_counter()
        dem_height, dem_vertical_datum, dem_tiles = prepare_dem(
            stack_grid,
            dem,
            cache_dir=cache_dir,
            offline=offline,
            dem_datum=dem_datum,
        )
        step_durations["dem"] = round(time.perf_counter() - t0, 4)

        # 6. Stream Band 2 & Band 3 into staged ifgramStack.h5 and build valid_phase_mask
        t0 = time.perf_counter()
        inputs_dir.mkdir(parents=True, exist_ok=True)
        valid_count = np.zeros((stack_grid.length, stack_grid.width), dtype=np.int16)
        valid_phase_mask = write_ifgram_stack_h5(
            staged_stack,
            pairs,
            stack_grid,
            windows,
            bperp_by_date=None,
            root_attrs=None,
            row_chunk=row_chunk,
            keep_ifgram=keep_ifgram,
            valid_count=valid_count,
        )
        kept_for_count = (
            pairs if keep_ifgram is None
            else [p for p, keep in zip(pairs, keep_ifgram, strict=True) if keep]
        )
        n_unw_dates = len({d for p in kept_for_count for d in (p.date1, p.date2)})
        unw_count_record = mask_by_unw_count(
            staged_stack,
            valid_count,
            min_unw_ratio,
            n_unw_dates,
            row_chunk=max(1, row_chunk // 4),
        )
        wiped = unw_count_record["pixels_set_to_nodata"]
        if wiped and wiped == unw_count_record["pixels_with_data"]:
            raise coded(
                "USAGE-INVALID",
                f"--min-unw-ratio {min_unw_ratio:g} would set every pixel with data to "
                f"no-data: a pixel needs more than {unw_count_record['threshold_count']} valid "
                f"interferograms (int({min_unw_ratio:g} x {n_unw_dates} dates)) and "
                f"{len(kept_for_count)} pair(s) are kept.",
                hint="Use R below (kept pairs / dates), or 0 to switch the rule off.",
            )
        if min_unw_ratio > 0:
            valid_phase_mask &= ~(
                (valid_count > 0) & (valid_count <= unw_count_record["threshold_count"])
            )
        step_durations["ifgram_stack"] = round(time.perf_counter() - t0, 4)
        if unw_count_record["pixels_set_to_nodata"]:
            logger.info(
                "Set %d pixels with at most %d valid interferograms (min_unw_ratio %g x %d "
                "dates) to no-data.",
                unw_count_record["pixels_set_to_nodata"],
                unw_count_record["threshold_count"],
                min_unw_ratio,
                n_unw_dates,
            )

        # 7. Enforce DEM NaN guard on valid phase mask
        t0 = time.perf_counter()
        dem_nan_frac = check_dem_nan(
            dem_height,
            valid_mask=valid_phase_mask,
            max_nan_fraction=max_dem_nan_fraction,
        )
        step_durations["dem_check"] = round(time.perf_counter() - t0, 4)

        # 8. Compute pixelwise geometry, slantRangeDistance, and baselines
        t0 = time.perf_counter()
        geom_result = compute_stack_geometry(
            stack_grid,
            dem_height,
            table,
            orbits,
            ref_date=ref_date,
            row_chunk=row_chunk,
            dem_datum=dem_vertical_datum,
            offline=offline,
        )
        step_durations["geometry"] = round(time.perf_counter() - t0, 4)

        # 9. Finalize staged HDF5 files and atomically commit them
        t0 = time.perf_counter()
        context = read_job_context(in_dir)
        looks: dict[str, int] = {}
        looks_source: dict[str, str] = {}
        for name, param, default in (("rlooks", "n_rg_looks", 4), ("alooks", "n_az_looks", 1)):
            known = context.get(param) is not None
            looks[name] = int(context[param]) if known else default
            looks_source[name] = "job-results" if known else "assumed"
        rlooks, alooks = looks["rlooks"], looks["alooks"]
        if "assumed" in looks_source.values():
            logger.warning(
                "Looks not found in job-results*.json: assuming %s. They set NCORRLOOKS and "
                "the pixel sizes; keep the job-results files next to the GeoTIFFs.",
                ", ".join(f"{k}={looks[k]}" for k, v in looks_source.items() if v == "assumed"),
            )
        first_acq = geom_result["acquisitions"][0]
        eff_swath = str(sub_swath or first_acq.get("sub_swath") or "IW2")
        eff_rel_orbit = int(first_acq.get("relative_orbit", 0))
        eff_pol = str(polarisation or context.get("polarization") or "VV").upper()
        sorted_dates = sorted(pair_dates)

        bperp_by_date = {
            str(a["date"]): float(a["bperp_mean"]) for a in geom_result["acquisitions"]
        }

        common_kwargs = dict(
            rlooks=rlooks,
            alooks=alooks,
            sub_swath=eff_swath,
            relative_orbit=eff_rel_orbit,
            polarisation=eff_pol,
            dem_vertical_datum=dem_vertical_datum,
            start_date=sorted_dates[0],
            end_date=sorted_dates[-1],
        )
        stack_attrs = build_root_attributes(
            stack_grid,
            geom_result,
            file_type="ifgramStack",
            unit="radian",
            **common_kwargs,
        )
        geom_attrs = build_root_attributes(
            stack_grid,
            geom_result,
            file_type="geometry",
            unit="m",
            **common_kwargs,
        )

        _finalize_ifgram_stack_h5(staged_stack, pairs, bperp_by_date, stack_attrs)
        write_geometry_geo_h5(
            staged_geom,
            height=dem_height,
            incidence=geom_result["incidence"],
            azimuth=geom_result["azimuth"],
            slant_range=geom_result["slant_range"],
            root_attrs=geom_attrs,
        )
        os.replace(staged_stack, stack_h5)
        os.replace(staged_geom, geom_h5)
        step_durations["write_geometry_and_commit"] = round(time.perf_counter() - t0, 4)

        # 10. Write mintpy.cfg
        t0 = time.perf_counter()
        dropped_pairs = (
            [tuple(d["pair"]) for d in quality_doc["screening"]["dropped"]]
            if quality_doc is not None
            else []
        )
        write_mintpy_config(
            out_dir,
            overwrite=overwrite,
            exclude_date12=dropped_pairs,
            reference_lalo=(
                f"{reference_record['lat']!r}, {reference_record['lon']!r}"
                if reference_record["mode"] == "user"
                else "auto"
            ),
            custom_options=user_mintpy_options,
        )
        step_durations["config"] = round(time.perf_counter() - t0, 4)

        # 11. Optional SNAP header baseline crosscheck (with 99999 guard)
        snap_check: dict | None = None
        try:
            snap_check = crosscheck_baselines(in_dir, geom_result["acquisitions"])
        except (OSError, ValueError, KeyError, SyntaxError) as exc:
            logger.warning("SNAP baseline cross-check skipped: %s", exc)

        # 12. Write wall-clock timing & peak memory run record
        step_durations["total"] = round(time.perf_counter() - t_total_start, 4)
        peak_mb, memory_metric = _peak_memory_mb()

        orbit_files = {
            str(a["date"]): str(a["orbit_file"]) for a in geom_result["acquisitions"]
        }
        build_record = {
            "version": __version__,
            "command": list(command) if command is not None else list(sys.argv),
            "created_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "input_dir": str(in_dir),
            "output_dir": str(out_dir),
            "step_durations_s": step_durations,
            "peak_memory_mb": peak_mb,
            "memory_metric": memory_metric,
            "num_pairs": len(pairs),
            "num_dates": len(sorted_dates),
            "grid_shape": [stack_grid.length, stack_grid.width],
            "common_area": common_area,
            **looks,
            "looks_source": looks_source,
            "crs": str(stack_grid.crs),
            "dem_source": str(dem),
            "dem_tiles": dem_tiles,
            "dem_vertical_datum": dem_vertical_datum,
            "dem_nan_fraction": round(dem_nan_frac, 6),
            "max_dem_nan_fraction": float(max_dem_nan_fraction),
            "reference_date": geom_result["reference_date"],
            "orbit_files": orbit_files,
            "network": network,
            "reference": reference_record,
            "unw_count_mask": unw_count_record,
            "mintpy_options_user": user_mintpy_options,
            "mintpy_options_effective": effective_config_options(cfg_path),
        }
        if option_warnings:
            build_record["mintpy_option_warnings"] = option_warnings
        if quality_summary is not None and quality_doc is not None:
            quality_doc["thresholds"]["max_dem_nan_fraction"] = float(max_dem_nan_fraction)
            quality_files = write_quality_files(quality_doc, out_dir)
            build_record["quality"] = {
                **quality_summary,
                "files": {k: str(v) for k, v in quality_files.items()},
            }
            for line in format_quality_lines(quality_summary):
                logger.info("%s", line)
        if geom_result.get("geoid") is not None:
            build_record["geoid"] = geom_result["geoid"]
        if snap_check is not None:
            build_record["snap_crosscheck"] = snap_check
        manifest_file = Path(manifest) if manifest is not None else find_manifest(in_dir)
        provenance = blocks_from_manifest(manifest_file) if manifest_file is not None else []
        if provenance:
            build_record["process_provenance"] = provenance

        atomic_write_text(record_path, json.dumps(build_record, indent=2) + "\n")
        if overwrite and not quality:  # an earlier build's report describes another stack
            _remove_stale_quality_files(out_dir)

        for step_name, elapsed in step_durations.items():
            logger.debug("Step %-26s: %.4f s", step_name, elapsed)
        logger.debug("Peak memory (%s): %.2f MiB", memory_metric, peak_mb)

        return {
            "ifgram_stack": stack_h5,
            "geometry_geo": geom_h5,
            "config": cfg_path,
            "build_record": record_path,
            "record": build_record,
            "quality_lines": (
                format_quality_lines(quality_summary) if quality_summary is not None else []
            ),
        }
    except BaseException:
        staged_stack.unlink(missing_ok=True)
        staged_geom.unlink(missing_ok=True)
        raise
    finally:
        if started_tm:
            tracemalloc.stop()
