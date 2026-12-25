# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""
Imaging geometry and perpendicular baselines of an openEO burst stack.

Given the stack grid, the DEM resampled onto it (orthometric heights are
converted to WGS84 ellipsoidal heights with the EGM2008/EGM96 geoid before the
ground points are placed), the acquisition table, and the precise orbits, this
module computes the per-pixel incidence angle, LOS azimuth angle, and
zero-Doppler slant range distance, together
with the scene heading, centre-line UTC time, ellipsoidal Earth radius and
satellite height, and per-acquisition perpendicular baselines relative to
the reference date.
"""

from __future__ import annotations

import datetime as dt
import logging
from pathlib import Path

import numpy as np
import pyproj
import rasterio

from skyinsar.constants import (
    S1_AZIMUTH_PIXEL_SIZE,
    S1_IW_RESOLUTION,
    S1_PRF,
    S1_RANGE_PIXEL_SIZE,
    S1_WAVELENGTH,
    WGS84_A,
    WGS84_E2,
)
from skyinsar.dem import HeightConverter, make_height_converter
from skyinsar.errors import coded
from skyinsar.grid import StackGrid, read_grid
from skyinsar.orbit import Orbit, resolve_orbit_file

logger = logging.getLogger(__name__)

ORBIT_WINDOW = dt.timedelta(minutes=10)


def llh_to_ecef(lat: np.ndarray, lon: np.ndarray, h: np.ndarray) -> np.ndarray:
    """Convert geodetic WGS84 coordinates (degrees, metres) to ECEF metres."""
    lat_r, lon_r = np.radians(lat), np.radians(lon)
    n = WGS84_A / np.sqrt(1.0 - WGS84_E2 * np.sin(lat_r) ** 2)
    return np.stack(
        [
            (n + h) * np.cos(lat_r) * np.cos(lon_r),
            (n + h) * np.cos(lat_r) * np.sin(lon_r),
            (n * (1.0 - WGS84_E2) + h) * np.sin(lat_r),
        ],
        axis=-1,
    )


def ecef_to_llh(xyz: np.ndarray) -> tuple[float, float, float]:
    """Convert a single ECEF position (m) to WGS84 geodetic (lat_deg, lon_deg, h_m)."""
    x, y, z = float(xyz[0]), float(xyz[1]), float(xyz[2])
    lon = np.arctan2(y, x)
    p = np.hypot(x, y)
    lat = np.arctan2(z, p * (1.0 - WGS84_E2))
    for _ in range(12):
        sin_lat = np.sin(lat)
        n = WGS84_A / np.sqrt(1.0 - WGS84_E2 * sin_lat**2)
        lat_new = np.arctan2(z + WGS84_E2 * n * sin_lat, p)
        if abs(lat_new - lat) < 1e-13:
            lat = lat_new
            break
        lat = lat_new
    sin_lat, cos_lat = np.sin(lat), np.cos(lat)
    n = WGS84_A / np.sqrt(1.0 - WGS84_E2 * sin_lat**2)
    if abs(cos_lat) > 1e-10:
        h = p / cos_lat - n
    else:
        h = abs(z) / abs(sin_lat) - n * (1.0 - WGS84_E2)
    return float(np.degrees(lat)), float(np.degrees(lon)), float(h)


def ellipsoid_radius_at_lat(lat_deg: float) -> float:
    """Return the geocentric radius (m) of the WGS84 ellipsoid at h=0 for ``lat_deg``."""
    p0 = llh_to_ecef(np.array(lat_deg), np.array(0.0), np.array(0.0))
    return float(np.linalg.norm(p0))


def enu_basis(lat: np.ndarray, lon: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return the local east, north and up unit vectors in ECEF."""
    lat_r, lon_r = np.radians(lat), np.radians(lon)
    east = np.stack([-np.sin(lon_r), np.cos(lon_r), np.zeros_like(lon_r)], axis=-1)
    north = np.stack(
        [-np.sin(lat_r) * np.cos(lon_r), -np.sin(lat_r) * np.sin(lon_r), np.cos(lat_r)],
        axis=-1,
    )
    up = np.stack(
        [np.cos(lat_r) * np.cos(lon_r), np.cos(lat_r) * np.sin(lon_r), np.sin(lat_r)],
        axis=-1,
    )
    return east, north, up


def los_angles(
    target: np.ndarray,
    sat: np.ndarray,
    lat: np.ndarray,
    lon: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Incidence and azimuth angles of the ground-to-satellite line of sight.

    The incidence angle is measured from the WGS84 ellipsoid normal; the
    azimuth angle follows the MintPy convention (from north,
    anti-clockwise positive), both in degrees.
    """
    los = sat - target
    los /= np.linalg.norm(los, axis=-1, keepdims=True)
    east, north, up = enu_basis(lat, lon)
    inc = np.degrees(np.arccos(np.clip(np.einsum("...i,...i", los, up), -1.0, 1.0)))
    az = np.degrees(
        np.arctan2(-np.einsum("...i,...i", los, east), np.einsum("...i,...i", los, north))
    )
    return inc, az


def perpendicular_baseline(
    target: np.ndarray,
    ref_pos: np.ndarray,
    ref_vel: np.ndarray,
    sec_pos: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Perpendicular (cross-track) and parallel baselines of a secondary acquisition.

    Definition
    ----------
    With ``L_hat`` the unit vector from the reference satellite to the target,
    ``v_hat`` the unit reference velocity and ``B = sec_pos - ref_pos``,

        n_perp = (L_hat x v_hat) / |L_hat x v_hat|,   Bperp = B . n_perp,
        Bpar   = B . L_hat.

    This is the linear projection of ``B`` on the cross-track direction
    perpendicular to the look vector. It is NOT ``sqrt(|B|^2 - Bpar^2)``: that
    expression also contains the along-track component ``B . v_hat`` (up to
    ~40-50 m between Sentinel-1 zero-Doppler positions), which does not change
    the topographic phase sensitivity ``Bperp / (R sin(theta))`` and biases
    MintPy's DEM-error estimate (a synthetic ray-trace with B = [30, 40, 60] m
    recovers 8.28 m instead of 10 m with the sqrt value, exactly 10 m with the
    projection). SNAP's DIMAP ``Baselines`` report ``sign(Bperp) *
    hypot(Bperp, B_along)``; see ``along_track_baseline`` and
    ``snap_header.crosscheck_baselines``.

    Sign convention (single source of truth)
    ----------------------------------------
    ``Bperp = +B_geom`` with ``B_geom = (sec_pos - ref_pos) . n_perp``, where
    ``n_perp`` is the unit vector perpendicular to the reference look direction,
    in the plane spanned by the look direction and local up, pointing away from
    the ground (towards increasing height). Implemented as

        sign = -sgn(((target - ref_pos) x (sec_pos - ref_pos)) . ref_vel)

    The parallel component is the projection of ``sec_pos - ref_pos`` onto
    the reference look unit vector ``(target - ref_pos) / ||target - ref_pos||``.
    The sign of ``L_hat x v_hat`` equals the sign of the former
    ``-sgn((L x B) . v)`` form, so the sign convention is unchanged.
    Pair baselines are formed downstream as ``B(d2) - B(d1)`` without any secondary sign flip.

    Why this sign (derived, not assumed): MintPy models the topographic
    residual as ``d_LOS = Bperp / (R sin(theta)) * dz``
    (``mintpy/dem_error.py:372``, ``G_geom = pbase / (range_dist *
    sin_inc_angle)``; ``ts_cor = ts0 - G0[:, 0] * delta_z`` at line 267) with
    LOS displacement ``d = -(R2 - R1)``, positive towards the satellite
    (``mintpy/ifgram_inversion.py:910-911``, ``phase2range = -wavelength /
    (4 pi)``), and ``dz = true height - DEM height``
    (``mintpy/cli/dem_error.py:31-34``: ``add.py demErr_msk.h5 dem.h5 -o
    demNew.h5``). A target raised by ``dz`` moves by ``dz / sin(theta)`` along
    ``n_perp``, so ``R2 - R1`` changes by ``-dz * B_geom / (R sin(theta))``,
    i.e. ``d = +dz * B_geom / (R sin(theta))``. MintPy therefore recovers
    ``+dz`` only if ``Bperp = +B_geom``.

    Verification: SNAP's DIMAP baselines (tag 65000) have this sign (see
    ``snap_header.py``), and a ray-trace with real precise orbits recovers a
    ``+50 m`` iso-range height error with the same sign and size.
    """
    look = target - ref_pos
    unit = look / np.linalg.norm(look, axis=-1, keepdims=True)
    base = sec_pos - ref_pos
    v_hat = ref_vel / np.linalg.norm(ref_vel, axis=-1, keepdims=True)
    n_perp = np.cross(unit, v_hat)
    norm = np.linalg.norm(n_perp, axis=-1, keepdims=True)
    n_perp = n_perp / np.where(norm > 0.0, norm, 1.0)
    bpar = np.einsum("...i,...i", base, unit)
    bperp = np.einsum("...i,...i", base, n_perp)
    return bperp, bpar


def along_track_baseline(
    ref_vel: np.ndarray,
    ref_pos: np.ndarray,
    sec_pos: np.ndarray,
) -> np.ndarray:
    """Along-track baseline ``B . v_hat`` (metres) of a secondary acquisition.

    Not used by MintPy (it does not change topographic phase); recorded to
    reproduce SNAP's ``hypot(Bperp, B_along)`` baseline in the cross-check.
    """
    v_hat = ref_vel / np.linalg.norm(ref_vel, axis=-1, keepdims=True)
    return np.einsum("...i,...i", sec_pos - ref_pos, v_hat)


def heading_at(pos: np.ndarray, vel: np.ndarray) -> float:
    """Ground-track heading (degrees clockwise from north) at a satellite ECEF state.

    Uses WGS84 geodetic latitude/longitude (not geocentric) for the local ENU frame.
    """
    lat, lon, _ = ecef_to_llh(pos)
    east, north, _ = enu_basis(np.array(lat), np.array(lon))
    return float(np.degrees(np.arctan2(vel @ east, vel @ north)))


def compute_ncorrlooks(rlooks: int, alooks: int, sub_swath: str = "IW2") -> float:
    """Compute MintPy ``NCORRLOOKS`` (independent looks) for Sentinel-1 IW mode.

    Formula: ``max(1.0, (RLOOKS * ALOOKS) / (f_rg(swath) * f_az(swath)))``,
    where ``f_rg = range_resolution / S1_RANGE_PIXEL_SIZE`` and
    ``f_az = azimuth_resolution / S1_AZIMUTH_PIXEL_SIZE``.
    """
    swath_key = (sub_swath or "IW2").upper()
    res = S1_IW_RESOLUTION.get(swath_key, S1_IW_RESOLUTION["IW2"])
    f_rg = res["range_resolution"] / S1_RANGE_PIXEL_SIZE
    f_az = res["azimuth_resolution"] / S1_AZIMUTH_PIXEL_SIZE
    return float(max(1.0, (int(rlooks) * int(alooks)) / (f_rg * f_az)))


def read_dem_on_grid(dem_path: str | Path, grid: StackGrid) -> np.ndarray:
    """Read a DEM raster that already matches ``grid`` as float32 (NaN for invalid)."""
    path = Path(dem_path)
    with rasterio.open(path) as src:
        if (src.width, src.height) != (grid.width, grid.length):
            raise coded(
                "DEM-GRID-MISMATCH",
                f"DEM size {src.width}x{src.height} differs from the stack grid "
                f"{grid.width}x{grid.length}.",
            )
        if src.crs is None or pyproj.CRS.from_user_input(src.crs) != pyproj.CRS.from_user_input(
            grid.crs
        ):
            raise coded(
                "DEM-GRID-MISMATCH",
                f"DEM CRS {src.crs} differs from the stack grid CRS {grid.crs}.",
            )
        src_gt = (
            src.transform.c,
            src.transform.a,
            src.transform.b,
            src.transform.f,
            src.transform.d,
            src.transform.e,
        )
        if not np.allclose(src_gt, grid.geotransform, rtol=0.0, atol=1e-9):
            raise coded("DEM-GRID-MISMATCH", "DEM geotransform differs from the stack grid.")
        dem = src.read(1).astype(np.float32)
        nodata = src.nodata
    invalid = ~np.isfinite(dem)
    if nodata is not None and not np.isnan(nodata):
        invalid |= dem == np.float32(nodata)
    if np.any(invalid):
        dem = dem.copy()
        dem[invalid] = np.nan
    return dem


def load_orbits(
    table: list[dict],
    cache_dir: str | Path | None = None,
    *,
    orbit_dir: str | Path | None = None,
    offline: bool = False,
) -> dict[str, tuple[Orbit, str]]:
    """Resolve and read the precise orbit of every acquisition in ``table``."""
    orbits: dict[str, tuple[Orbit, str]] = {}
    for row in table:
        t = dt.datetime.fromisoformat(row["azimuth_time"])
        path, orbit_name = resolve_orbit_file(
            row["platform"],
            t,
            orbit_dir=orbit_dir,
            cache_dir=cache_dir,
            offline=offline,
        )
        orbits[row["date"]] = (
            Orbit.from_eof(path, t - ORBIT_WINDOW, t + ORBIT_WINDOW),
            orbit_name,
        )
    return orbits


def compute_stack_geometry(
    grid: StackGrid | str | Path,
    dem: np.ndarray | str | Path,
    table: list[dict],
    orbits: dict[str, tuple[Orbit, str]],
    ref_date: str | None = None,
    baseline_step: int = 50,
    row_chunk: int = 128,
    *,
    dem_datum: str | None = None,
    offline: bool = False,
    apply_geoid: bool = True,
    height_converter: HeightConverter | None = None,
) -> dict:
    """Compute per-pixel angles, slant range, per-date baselines and scene metadata.

    Supports both geographic (EPSG:4326) and projected (e.g. UTM) grids via
    :meth:`StackGrid.pixel_centers_lonlat`. Zero-Doppler Newton iteration is
    evaluated only on finite DEM pixels; NaN DEM pixels yield NaN outputs.
    ``bperp_top`` and ``bperp_bottom`` are taken from the earliest and latest
    zero-Doppler azimuth-time rows, not geographic north/south.
    Baseline averages skip pixels at exactly 0 m (open sea) unless there is no other pixel.

    ``dem`` holds heights in their source vertical datum. ``dem_datum`` (or the
    ``vertical_datum`` attribute of the array returned by
    :func:`skyinsar.dem.prepare_dem`) selects the geoid conversion
    ``h = H + N`` (EGM2008, EGM96) applied only to the ground-point positions;
    the DEM array itself is not modified. A missing geoid grid raises
    ``GEOID-UNAVAILABLE``; ``apply_geoid=False`` is the explicit opt-out and an
    unknown datum is not corrected (both are recorded in ``GEOID_CORRECTION``).
    ``offline`` forbids the PROJ network lookup of the grid.

    Returns
    -------
    dict
        Keys: ``grid``, ``reference_date``, ``incidence``, ``azimuth``,
        ``slant_range`` (float32 arrays on ``grid``), ``acquisitions``
        (table extended with baselines, zero-Doppler time and orbit file),
        ``scene`` (MintPy attributes, plus ``GEOID_MODEL`` / ``GEOID_CORRECTION``)
        and ``geoid`` (``{"model", "correction"}``).
    """
    if dem_datum is None:
        dem_datum = getattr(dem, "vertical_datum", None)
    stack_grid = grid if isinstance(grid, StackGrid) else read_grid(grid)
    dem_arr = (
        np.asarray(dem, dtype=np.float32)
        if isinstance(dem, np.ndarray)
        else read_dem_on_grid(dem, stack_grid)
    )
    if dem_arr.shape != (stack_grid.length, stack_grid.width):
        raise coded(
            "DEM-GRID-MISMATCH",
            f"DEM shape {dem_arr.shape} differs from the stack grid "
            f"{(stack_grid.length, stack_grid.width)}.",
        )
    if not np.any(np.isfinite(dem_arr)):
        raise coded("DEM-EMPTY", "DEM contains no finite elevation values on the stack grid.")

    to_ellipsoidal = height_converter or make_height_converter(
        dem_datum, offline=offline, apply_geoid=apply_geoid
    )

    rows = {row["date"]: row for row in table}
    ref_date = ref_date or min(rows)
    if ref_date not in rows:
        raise coded(
            "GEOM-REF-DATE", f"Reference date {ref_date} is not in the acquisition table."
        )
    for date in rows:
        if date not in orbits:
            raise ValueError(f"Missing orbit for acquisition date {date}.")

    ref_orbit = orbits[ref_date][0]
    ref_t0 = ref_orbit.seconds(dt.datetime.fromisoformat(rows[ref_date]["azimuth_time"]))
    length, width = stack_grid.length, stack_grid.width

    incidence = np.full((length, width), np.nan, dtype=np.float32)
    azimuth = np.full((length, width), np.nan, dtype=np.float32)
    slant_range = np.full((length, width), np.nan, dtype=np.float32)

    for r0 in range(0, length, row_chunk):
        r1 = min(r0 + row_chunk, length)
        dem_chunk = dem_arr[r0:r1]
        valid = np.isfinite(dem_chunk)
        if not np.any(valid):
            continue
        lat, lon = stack_grid.pixel_centers_lonlat(slice(r0, r1), slice(0, width))
        lat_v = lat[valid]
        lon_v = lon[valid]
        xyz = llh_to_ecef(
            lat_v, lon_v, to_ellipsoidal(lat_v, lon_v, dem_chunk[valid].astype(np.float64))
        )
        _, rng, pos, _ = ref_orbit.geo2rdr(xyz, ref_t0)
        inc, az = los_angles(xyz, pos, lat_v, lon_v)

        if not (np.all(np.isfinite(inc)) and np.all(np.isfinite(az)) and np.all(np.isfinite(rng))):
            raise coded(
                "GEOM-NONFINITE", "Non-finite incidence, azimuth, or slant range value encountered."
            )

        incidence[r0:r1][valid] = inc.astype(np.float32)
        azimuth[r0:r1][valid] = az.astype(np.float32)
        slant_range[r0:r1][valid] = rng.astype(np.float32)

    # Centre-pixel zero-Doppler state for scene-level scalar attributes
    rc, cc = length // 2, width // 2
    lat_c_arr, lon_c_arr = stack_grid.pixel_centers_lonlat(np.array([rc]), np.array([cc]))
    lat_c = float(lat_c_arr[0, 0])
    lon_c = float(lon_c_arr[0, 0])
    h_c = float(dem_arr[rc, cc]) if np.isfinite(dem_arr[rc, cc]) else float(np.nanmedian(dem_arr))
    h_c_ell = to_ellipsoidal(np.array(lat_c), np.array(lon_c), np.array(h_c))
    centre = llh_to_ecef(np.array(lat_c), np.array(lon_c), h_c_ell)[None, :]
    t_c, rng_c, pos_c, vel_c = ref_orbit.geo2rdr(centre, ref_t0)
    centre_time = ref_orbit.epoch + dt.timedelta(seconds=float(t_c[0]))
    midnight = dt.datetime.combine(centre_time.date(), dt.time.min)
    inc_c = (
        float(incidence[rc, cc])
        if np.isfinite(incidence[rc, cc])
        else float(los_angles(centre[0], pos_c[0], np.array(lat_c), np.array(lon_c))[0])
    )

    # Subsampled grid for perpendicular baselines and azimuth-time row ordering
    sub_r = np.unique(np.r_[np.arange(0, length, baseline_step), length - 1])
    sub_c = np.unique(np.r_[np.arange(0, width, baseline_step), width - 1])
    lat_s, lon_s = stack_grid.pixel_centers_lonlat(sub_r, sub_c)
    dem_s = dem_arr[np.ix_(sub_r, sub_c)]
    # Heights of exactly 0 m are open sea in the global DEMs. They get per-pixel geometry, but
    # they must not pull the scene-mean baselines away from the land that is measured.
    valid_s = np.isfinite(dem_s) & (dem_s != 0.0)
    if not np.any(valid_s):
        valid_s = np.isfinite(dem_s)
    if not np.any(valid_s):
        # Fallback to finite median height on the subsample grid if all subsamples hit NaN
        dem_s = np.full_like(dem_s, float(np.nanmedian(dem_arr)), dtype=np.float32)
        valid_s = np.ones(dem_s.shape, dtype=bool)

    xyz_s = llh_to_ecef(
        lat_s[valid_s],
        lon_s[valid_s],
        to_ellipsoidal(lat_s[valid_s], lon_s[valid_s], dem_s[valid_s].astype(np.float64)),
    )
    t_ref_v, _, ref_pos, ref_vel = ref_orbit.geo2rdr(xyz_s, ref_t0)

    # Order TOP/BOTTOM rows by earliest and latest zero-Doppler azimuth time
    t_ref_2d = np.full(dem_s.shape, np.nan, dtype=np.float64)
    t_ref_2d[valid_s] = t_ref_v
    row_mean_t = np.full(len(sub_r), np.nan, dtype=np.float64)
    for idx_r in range(len(sub_r)):
        if np.any(np.isfinite(t_ref_2d[idx_r])):
            row_mean_t[idx_r] = float(np.nanmean(t_ref_2d[idx_r]))
    valid_row_indices = np.where(np.isfinite(row_mean_t))[0]
    first_az_row = int(valid_row_indices[int(np.argmin(row_mean_t[valid_row_indices]))])
    last_az_row = int(valid_row_indices[int(np.argmax(row_mean_t[valid_row_indices]))])

    acquisitions: list[dict] = []
    for date in sorted(rows):
        orbit, orbit_name = orbits[date]
        t_guess = orbit.seconds(dt.datetime.fromisoformat(rows[date]["azimuth_time"]))
        _, _, sec_pos, _ = orbit.geo2rdr(xyz_s, t_guess)
        bperp_v, bpar_v = perpendicular_baseline(xyz_s, ref_pos, ref_vel, sec_pos)
        balong_v = along_track_baseline(ref_vel, ref_pos, sec_pos)
        if not (np.all(np.isfinite(bperp_v)) and np.all(np.isfinite(bpar_v))):
            raise coded(
                "GEOM-NONFINITE", f"Non-finite baseline computed for acquisition date {date}."
            )

        bperp_2d = np.full(dem_s.shape, np.nan, dtype=np.float64)
        bperp_2d[valid_s] = bperp_v
        t_zd, *_ = orbit.geo2rdr(centre, t_guess)

        entry = dict(rows[date])
        entry.update(
            {
                "orbit_file": orbit_name,
                "zero_doppler_time_centre": (
                    orbit.epoch + dt.timedelta(seconds=float(t_zd[0]))
                ).isoformat(),
                "bperp_top": float(np.nanmean(bperp_2d[first_az_row])),
                "bperp_bottom": float(np.nanmean(bperp_2d[last_az_row])),
                "bperp_mean": float(np.mean(bperp_v)),
                "bperp_min": float(np.min(bperp_v)),
                "bperp_max": float(np.max(bperp_v)),
                "bpar_mean": float(np.mean(bpar_v)),
                "balong_mean": float(np.mean(balong_v)),
            }
        )
        acquisitions.append(entry)
        logger.info("Baseline %s: %.2f m (mean perpendicular)", date, entry["bperp_mean"])

    # EARTH_RADIUS and HEIGHT evaluated on the h=0 WGS84 ellipsoid
    lat_sat, _, sat_height = ecef_to_llh(pos_c[0])
    earth_radius = ellipsoid_radius_at_lat(lat_sat)

    scene = {
        "ORBIT_DIRECTION": rows[ref_date]["orbit_direction"],
        "HEADING": heading_at(pos_c[0], vel_c[0]),
        "CENTER_LINE_UTC": (centre_time - midnight).total_seconds(),
        "STARTING_RANGE": float(np.nanmin(slant_range)),
        "SLANT_RANGE_DISTANCE": float(rng_c[0]),
        "INCIDENCE_ANGLE": inc_c,
        "CENTER_INCIDENCE_ANGLE": inc_c,
        "EARTH_RADIUS": earth_radius,
        "HEIGHT": sat_height,
        "WAVELENGTH": S1_WAVELENGTH,
        "PRF": S1_PRF,
        "GEOID_MODEL": to_ellipsoidal.model,
        "GEOID_CORRECTION": to_ellipsoidal.correction,
    }
    for key, val in scene.items():
        if isinstance(val, float) and not np.isfinite(val):
            raise coded(
                "GEOM-NONFINITE", f"Non-finite scene geometry attribute {key}={val!r}."
            )

    return {
        "grid": stack_grid,
        "reference_date": ref_date,
        "incidence": incidence,
        "azimuth": azimuth,
        "slant_range": slant_range,
        "acquisitions": acquisitions,
        "scene": scene,
        "geoid": {"model": to_ellipsoidal.model, "correction": to_ellipsoidal.correction},
    }
