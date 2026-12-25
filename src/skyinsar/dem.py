# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""
DEM preparation for SkyInSAR (local files/tiles and Copernicus GLO-30).

Key guarantees:
  - Pure rasterio + pyproj (no ``osgeo.gdal``).
  - Explicit DEM selection: either a local path (file, directory, or ``.zip``
    archive with original ``.hgt`` filenames preserved) or ``"glo30"`` for the
    public AWS Copernicus GLO-30 COG bucket.
  - Coastal / ocean 404 protection using the official ``tileList.txt`` index:
    tiles absent from ``tileList.txt`` are skipped cleanly (ocean/void), while
    download failures on tiles listed in ``tileList.txt`` raise an error.
  - Multi-tile DEMs are merged via ``rasterio.merge.merge`` followed by a
    single bilinear ``rasterio.warp.reproject`` into ``float32`` with
    ``np.nan`` for invalid/uncovered pixels.
  - Orthometric heights are preserved on the output grid (what MintPy/PyAPS
    expect) and the vertical datum is recorded via ``DEM_VERTICAL_DATUM``.
    The geometry code converts them to WGS84 ellipsoidal heights with the PROJ
    geoid grids (:class:`HeightConverter`) before locating ground points.
  - ``--offline`` performs zero network calls and raises a clear error if a
    required tile or index is missing from the local cache.
"""

from __future__ import annotations

import logging
import math
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import numpy as np
import pyproj
import rasterio
from rasterio.enums import Resampling
from rasterio.merge import merge
from rasterio.warp import reproject, transform_bounds

from skyinsar.cache import atomic_write_bytes, get_dem_cache_dir
from skyinsar.constants import DEFAULT_MAX_DEM_NAN_FRACTION
from skyinsar.errors import coded
from skyinsar.grid import StackGrid

logger = logging.getLogger(__name__)

GLO30_BUCKET_URL = "https://copernicus-dem-30m.s3.eu-central-1.amazonaws.com"
GLO30_TILE_LIST_URL = f"{GLO30_BUCKET_URL}/tileList.txt"
_LOCAL_DEM_EXTS = {".tif", ".tiff", ".hgt", ".dem"}


def glo30_tile_id(lat_floor: int, lon_floor: int) -> str:
    """Return the Copernicus GLO-30 1-degree tile identifier for integer (lat, lon)."""
    ns = "N" if lat_floor >= 0 else "S"
    ew = "E" if lon_floor >= 0 else "W"
    return f"Copernicus_DSM_COG_10_{ns}{abs(lat_floor):02d}_00_{ew}{abs(lon_floor):03d}_00_DEM"


def required_glo30_tiles(bounds_wgs84: tuple[float, float, float, float]) -> list[str]:
    """Return sorted Copernicus GLO-30 tile IDs covering (west, south, east, north)."""
    west, south, east, north = bounds_wgs84
    lat_start = math.floor(south)
    lat_end = max(lat_start, math.ceil(north) - 1) if north > south else lat_start
    lon_start = math.floor(west)
    lon_end = max(lon_start, math.ceil(east) - 1) if east > west else lon_start

    tiles = [
        glo30_tile_id(lat, lon)
        for lat in range(lat_start, lat_end + 1)
        for lon in range(lon_start, lon_end + 1)
    ]
    return sorted(tiles)


def load_glo30_tile_list(
    cache_dir: str | Path | None = None,
    *,
    offline: bool = False,
    timeout: float = 60.0,
) -> set[str]:
    """Load the official Copernicus GLO-30 ``tileList.txt`` index (with caching)."""
    glo30_dir = get_dem_cache_dir(cache_dir) / "glo30"
    index_path = glo30_dir / "tileList.txt"

    if index_path.is_file() and index_path.stat().st_size > 0:
        raw = index_path.read_text(encoding="utf-8")
    elif offline:
        raise coded(
            "DEM-OFFLINE",
            "Offline mode: Copernicus GLO-30 tileList.txt not found in cache "
            f"({index_path}).",
        )
    else:
        logger.info("Downloading Copernicus GLO-30 tile index: %s", GLO30_TILE_LIST_URL)
        req = urllib.request.Request(
            GLO30_TILE_LIST_URL, headers={"User-Agent": "skyinsar"}
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
        except (urllib.error.URLError, OSError) as exc:
            raise coded(
                "DEM-DOWNLOAD", f"Failed to download Copernicus GLO-30 tileList.txt: {exc}"
            ) from exc
        atomic_write_bytes(index_path, data)
        raw = data.decode("utf-8")

    return {line.strip().rstrip("/") for line in raw.splitlines() if line.strip()}


def fetch_glo30_tiles(
    bounds_wgs84: tuple[float, float, float, float],
    *,
    cache_dir: str | Path | None = None,
    offline: bool = False,
    timeout: float = 180.0,
) -> tuple[list[Path], list[str]]:
    """Fetch (or read from cache) Copernicus GLO-30 tiles covering ``bounds_wgs84``.

    Tiles absent from ``tileList.txt`` are treated as ocean/void and skipped.
    Tiles present in ``tileList.txt`` that fail to download raise an error.

    Returns
    -------
    (list[Path], list[str])
        Local paths to the required land tiles and the list of skipped ocean tile IDs.
    """
    available = load_glo30_tile_list(cache_dir=cache_dir, offline=offline)
    glo30_dir = get_dem_cache_dir(cache_dir) / "glo30"
    needed = required_glo30_tiles(bounds_wgs84)

    local_paths: list[Path] = []
    skipped_ocean: list[str] = []

    for tile_id in needed:
        if tile_id not in available:
            logger.info("Skipping ocean/void GLO-30 tile absent from tileList.txt: %s", tile_id)
            skipped_ocean.append(tile_id)
            continue

        target = glo30_dir / f"{tile_id}.tif"
        if target.is_file() and target.stat().st_size > 0:
            local_paths.append(target)
            continue

        if offline:
            raise coded(
                "DEM-OFFLINE",
                f"Offline mode: Copernicus GLO-30 tile {tile_id} is not cached at {target}.",
            )

        url = f"{GLO30_BUCKET_URL}/{tile_id}/{tile_id}.tif"
        logger.info("Downloading Copernicus GLO-30 tile %s", tile_id)
        req = urllib.request.Request(url, headers={"User-Agent": "skyinsar"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
        except (urllib.error.URLError, OSError) as exc:
            raise coded(
                "DEM-DOWNLOAD",
                f"Failed to download Copernicus GLO-30 tile {tile_id} from {url}: {exc}",
            ) from exc
        if not data:
            raise coded("DEM-DOWNLOAD", f"Downloaded empty Copernicus GLO-30 tile: {tile_id}")
        atomic_write_bytes(target, data)
        local_paths.append(target)

    if not local_paths:
        raise coded(
            "DEM-COVERAGE",
            "No Copernicus GLO-30 land tiles cover the stack footprint "
            f"(skipped ocean tiles: {skipped_ocean}).",
        )
    return local_paths, skipped_ocean


def collect_local_dem_tiles(dem_source: str | Path, extract_dir: Path) -> list[Path]:
    """Collect local DEM raster files (direct files or extracted from ``.zip``).

    Preserves original ``.hgt`` / ``.dem`` filenames when extracting from zip
    archives so rasterio's SRTMHGT driver can infer tile georeferencing.
    """
    src = Path(dem_source)
    if not src.exists():
        raise coded("DEM-MISSING", f"DEM source does not exist: {src}")

    tiles: list[Path] = []
    zip_files: list[Path] = []

    if src.is_file():
        if src.suffix.lower() == ".zip":
            zip_files.append(src)
        else:
            tiles.append(src)
    else:
        for item in sorted(src.iterdir()):
            if not item.is_file():
                continue
            ext = item.suffix.lower()
            if ext in _LOCAL_DEM_EXTS:
                tiles.append(item)
            elif ext == ".zip":
                zip_files.append(item)

    for zpath in zip_files:
        with zipfile.ZipFile(zpath, "r") as zf:
            for member in zf.namelist():
                base = Path(member).name
                if not base or Path(base).suffix.lower() not in _LOCAL_DEM_EXTS:
                    continue
                dest = extract_dir / base
                with zf.open(member) as src_f, open(dest, "wb") as dst_f:
                    dst_f.write(src_f.read())
                tiles.append(dest)

    # Deduplicate by resolved path
    unique = sorted({p.resolve(): p for p in tiles}.values(), key=lambda p: p.name)
    if not unique:
        raise coded(
            "DEM-MISSING", f"No DEM tiles (.tif, .hgt, .dem, or .zip) found at {dem_source}"
        )
    return unique


def detect_dem_vertical_datum(
    dem_source: str | Path,
    tile_paths: list[Path],
    override: str | None = None,
) -> str:
    """Infer the DEM vertical datum label written to ``DEM_VERTICAL_DATUM``.

    Resolution order:
      1. Explicit ``override`` (unless ``None`` or ``"auto"``).
      2. ``dem_source == "glo30"`` -> ``"EGM2008"``.
      3. Raster CRS WKT / TIFF metadata tags (EGM2008, EGM96, ellipsoid).
      4. Known filename conventions on tile paths or source path:
         Copernicus GLO-30 (``Copernicus_DSM*`` / ``GLO30``) -> ``"EGM2008"``,
         NASADEM / SRTM (``NASADEM`` / ``SRTM`` / ``.hgt``) -> ``"EGM96"``.
      5. Fallback: ``"unknown"``.
    """
    if override and str(override).strip().lower() != "auto":
        return str(override)
    src_text = str(dem_source).strip()
    if src_text.lower() == "glo30":
        return "EGM2008"

    for path in tile_paths:
        try:
            with rasterio.open(path) as src:
                wkt = src.crs.to_wkt().upper() if src.crs else ""
                tags = " ".join(f"{k}={v}" for k, v in src.tags().items()).upper()
        except rasterio.errors.RasterioError:
            continue
        combined = f"{wkt} {tags}"
        if "EGM2008" in combined or "EGM08" in combined:
            return "EGM2008"
        if "EGM96" in combined:
            return "EGM96"
        if "ELLIPSOID" in combined:
            return "ellipsoid"

    name_tokens = [p.name.upper() for p in tile_paths]
    name_tokens.append(Path(src_text).name.upper())
    for token in name_tokens:
        if (
            "COPERNICUS_DSM" in token
            or "GLO30" in token
            or "GLO-30" in token
            or "GLO_30" in token
            or "COP30" in token
        ):
            return "EGM2008"
    for path in tile_paths:
        upper = path.name.upper()
        if path.suffix.lower() == ".hgt" or "NASADEM" in upper or "SRTM" in upper:
            return "EGM96"
    if "NASADEM" in Path(src_text).name.upper() or "SRTM" in Path(src_text).name.upper():
        return "EGM96"

    return "unknown"


GEOID_GRIDS: dict[str, tuple[str, str]] = {
    "EGM2008": ("EPSG:3855", "us_nga_egm08_25.tif"),
    "EGM96": ("EPSG:5773", "us_nga_egm96_15.tif"),
}
# Where the EGM2008/EGM96 undulation is far from zero; used to detect that PROJ
# silently fell back to a no-op "ballpark" transformation (grid missing).
_GEOID_PROBE_LONLAT = (10.0, 45.0)
_GEOID_PROBE_MIN_M = 5.0


class DemHeights(np.ndarray):
    """float32 DEM array that remembers its vertical datum (``.vertical_datum``)."""

    vertical_datum: str | None = None

    def __array_finalize__(self, obj) -> None:
        self.vertical_datum = getattr(obj, "vertical_datum", None)

    def with_datum(self, datum: str | None) -> DemHeights:
        self.vertical_datum = datum
        return self


def normalise_vertical_datum(label: str | None) -> str:
    """Map a ``DEM_VERTICAL_DATUM`` label to ``EGM2008``/``EGM96``/``ellipsoid``/``unknown``."""
    text = str(label or "").strip().upper()
    if "EGM2008" in text or "EGM08" in text:
        return "EGM2008"
    if "EGM96" in text:
        return "EGM96"
    if "ELLIPS" in text or "WGS84" in text:
        return "ellipsoid"
    return "unknown"


class HeightConverter:
    """Convert DEM heights to WGS84 ellipsoidal heights (``h = H + N``).

    ``model`` is the geoid model applied (``"EGM2008"``, ``"EGM96"``) or ``"none"``;
    ``correction`` is a short human-readable status recorded in the metadata
    (``GEOID_CORRECTION``).
    """

    def __init__(self, model: str, correction: str, transformer=None) -> None:
        self.model = model
        self.correction = correction
        self._transformer = transformer

    @property
    def applied(self) -> bool:
        return self._transformer is not None

    def __call__(self, lat, lon, height) -> np.ndarray:
        """Ellipsoidal heights (float64) for geodetic ``lat``/``lon`` degrees and DEM ``height``."""
        h = np.asarray(height, dtype=np.float64)
        if self._transformer is None:
            return h
        lat_a, lon_a, h_a = np.broadcast_arrays(
            np.asarray(lat, dtype=np.float64), np.asarray(lon, dtype=np.float64), h
        )
        shape = h_a.shape
        _, _, h_out = self._transformer.transform(
            lon_a.ravel(), lat_a.ravel(), h_a.ravel()
        )
        out = np.asarray(h_out, dtype=np.float64).reshape(shape)
        bad = np.isfinite(h_a) & ~np.isfinite(out)
        if np.any(bad):
            raise coded(
                "GEOID-UNAVAILABLE",
                f"The {self.model} geoid grid returned no value for {int(bad.sum())} DEM pixels.",
            )
        return out


def make_height_converter(
    vertical_datum: str | None,
    *,
    offline: bool = False,
    apply_geoid: bool = True,
) -> HeightConverter:
    """Build the orthometric -> ellipsoidal height converter for a DEM datum.

    - ``EGM2008`` / ``EGM96``: ``h = H + N`` with the PROJ grid
      (``us_nga_egm08_25.tif`` / ``us_nga_egm96_15.tif``). Unless ``offline`` the
      PROJ network is enabled for the lookup (grid tiles are cached by PROJ);
      with ``offline`` only a locally installed grid is used. If the grid cannot
      be found the function raises ``GEOID-UNAVAILABLE``; it never falls back to
      uncorrected heights silently.
    - ``ellipsoid``: heights are already ellipsoidal, nothing to do.
    - ``unknown``: nothing is applied; a warning is logged and the metadata says so.
    - ``apply_geoid=False``: explicit opt-out, recorded as such.
    """
    datum = normalise_vertical_datum(vertical_datum)
    if not apply_geoid:
        logger.warning("Geoid correction disabled by the caller: DEM heights used as ellipsoidal.")
        return HeightConverter("none", "not applied (disabled by caller)")
    if datum == "ellipsoid":
        return HeightConverter("none", "not needed (DEM heights are ellipsoidal)")
    if datum == "unknown":
        logger.warning(
            "DEM vertical datum is unknown: no geoid correction applied "
            "(pass --dem-datum EGM2008|EGM96|ellipsoid)."
        )
        return HeightConverter("none", "not applied (DEM vertical datum unknown)")

    vcrs, grid_name = GEOID_GRIDS[datum]
    was_enabled = pyproj.network.is_network_enabled()
    try:
        # explicit both ways: offline must also switch off PROJ_NETWORK=ON from the
        # environment, not just leave it alone
        pyproj.network.set_network_enabled(not offline)
        try:
            transformer = pyproj.Transformer.from_crs(
                f"EPSG:4326+{vcrs.split(':')[1]}", "EPSG:4979", always_xy=True
            )
            probe_lon, probe_lat = _GEOID_PROBE_LONLAT
            _, _, h_probe = transformer.transform(probe_lon, probe_lat, 0.0)
        except Exception as exc:  # pyproj.exceptions.ProjError and network errors
            raise coded(
                "GEOID-UNAVAILABLE",
                f"Cannot evaluate the {datum} geoid ({grid_name}): {exc}",
            ) from exc
    finally:
        pyproj.network.set_network_enabled(was_enabled)
    if not np.isfinite(h_probe) or abs(h_probe) < _GEOID_PROBE_MIN_M:
        where = "locally (offline)" if offline else "locally or through the PROJ network"
        raise coded(
            "GEOID-UNAVAILABLE",
            f"The {datum} geoid grid {grid_name} was not found {where}; the DEM heights "
            "cannot be converted to ellipsoidal heights.",
        )
    # Keep the network on for the actual lookups (PROJ fetches grid tiles lazily).
    return HeightConverter(
        datum,
        f"applied ({datum}, h = H + N)",
        _NetworkTransformer(transformer, enable_network=not offline),
    )


def check_geoid_grid(
    dem_source: str | Path | None,
    dem_datum: str | None = None,
    *,
    offline: bool = False,
) -> None:
    """Raise ``GEOID-UNAVAILABLE`` early if the geoid grid the DEM needs cannot be found.

    Only for a datum known before the DEM is opened (``glo30`` or an explicit
    ``dem_datum``); other sources are checked when the geometry is computed.
    """
    is_glo30 = str(dem_source or "").strip().lower() == "glo30"
    explicit = bool(dem_datum) and str(dem_datum).strip().lower() != "auto"
    if not (is_glo30 or explicit):
        return
    datum = dem_datum if explicit else "EGM2008"
    if normalise_vertical_datum(datum) in GEOID_GRIDS:
        make_height_converter(datum, offline=offline)


class _NetworkTransformer:
    """Wrap a pyproj transformer so lookups run with the PROJ network enabled if allowed."""

    def __init__(self, transformer, *, enable_network: bool) -> None:
        self._transformer = transformer
        self._enable_network = enable_network

    def transform(self, x, y, z):
        was_enabled = pyproj.network.is_network_enabled()
        try:
            pyproj.network.set_network_enabled(bool(self._enable_network))
            return self._transformer.transform(x, y, z)
        finally:
            pyproj.network.set_network_enabled(was_enabled)


def check_dem_nan(
    dem: np.ndarray,
    *,
    valid_mask: np.ndarray | None = None,
    max_nan_fraction: float = DEFAULT_MAX_DEM_NAN_FRACTION,
) -> float:
    """Validate the fraction of non-finite DEM pixels on the stack grid.

    Raises ``ValueError`` when the NaN fraction exceeds ``max_nan_fraction``
    (default 5%). Logs a warning when any valid pixel has a NaN height.
    """
    if valid_mask is not None and np.any(valid_mask):
        sample = dem[valid_mask]
    else:
        sample = dem.ravel()

    if sample.size == 0:
        return 0.0

    nan_frac = float(np.mean(~np.isfinite(sample)))
    if nan_frac > max_nan_fraction:
        raise coded(
            "DEM-NAN-FRACTION",
            f"DEM NaN fraction is {nan_frac * 100.0:.2f}% on the stack grid, "
            f"exceeding the {max_nan_fraction * 100.0:.1f}% limit. "
            "Check that the DEM covers the stack footprint.",
        )
    if nan_frac > 0.0:
        logger.warning(
            "DEM contains %.2f%% NaN pixels on the stack grid (kept as NaN).",
            nan_frac * 100.0,
        )
    return nan_frac


def _snap_to_lattice(
    bounds: tuple[float, float, float, float], transform
) -> tuple[float, float, float, float]:
    """Expand ``(west, south, east, north)`` to the pixel edges of a north-up ``transform``."""
    west, south, east, north = bounds
    xres, yres = abs(transform.a), abs(transform.e)
    x0, y0 = transform.c, transform.f
    tol = 1e-6  # pixels: an edge already on the lattice must not gain a pixel
    return (
        x0 + math.floor((west - x0) / xres + tol) * xres,
        y0 - math.ceil((y0 - south) / yres - tol) * yres,
        x0 + math.ceil((east - x0) / xres - tol) * xres,
        y0 - math.floor((y0 - north) / yres + tol) * yres,
    )


def prepare_dem(
    grid: StackGrid,
    dem_source: str | Path,
    *,
    cache_dir: str | Path | None = None,
    offline: bool = False,
    dem_datum: str | None = None,
) -> tuple[np.ndarray, str, list[str]]:
    """Mosaic and reproject a DEM onto ``grid`` as float32 orthometric heights.

    Parameters
    ----------
    grid : StackGrid
        Target stack grid.
    dem_source : str or Path
        ``"glo30"`` for Copernicus GLO-30 COG tiles from AWS, or a local DEM
        file / directory / zip archive.
    cache_dir : str or Path, optional
        Root cache directory override for GLO-30 downloads.
    offline : bool, default False
        If True, forbid all network calls.
    dem_datum : str, optional
        Explicit vertical datum string override for ``DEM_VERTICAL_DATUM``.

    Returns
    -------
    (height, vertical_datum, tile_names)
        ``height`` is a float32 array of shape ``(grid.length, grid.width)``
        with ``np.nan`` for invalid/uncovered pixels. Heights stay in their
        source vertical datum (orthometric for GLO-30); no geoid conversion is
        applied here. The array is a :class:`DemHeights` view that carries the
        datum as ``.vertical_datum`` so :func:`skyinsar.geometry.compute_stack_geometry`
        can convert to ellipsoidal heights for the geometry only.
    """
    if dem_source is None or str(dem_source).strip() == "":
        raise coded("DEM-REQUIRED", "A DEM source is required: pass a local DEM path or 'glo30'.")

    is_glo30 = str(dem_source).strip().lower() == "glo30"
    tmp_ctx = None
    try:
        if is_glo30:
            tile_paths, _ = fetch_glo30_tiles(
                grid.wgs84_bounds(),
                cache_dir=cache_dir,
                offline=offline,
            )
        else:
            tmp_ctx = tempfile.TemporaryDirectory(prefix="skyinsar_dem_")
            tile_paths = collect_local_dem_tiles(dem_source, Path(tmp_ctx.name))

        vertical_datum = detect_dem_vertical_datum(dem_source, tile_paths, override=dem_datum)
        tile_names = [p.name for p in tile_paths]

        datasets: list[rasterio.io.DatasetReader] = []
        try:
            for p in tile_paths:
                datasets.append(rasterio.open(p))

            src_crs = datasets[0].crs
            if src_crs is None:
                raise coded("DEM-CRS", f"DEM tile {tile_paths[0].name} has no CRS.")
            ref_pyproj = pyproj.CRS.from_user_input(src_crs)
            for ds, p in zip(datasets[1:], tile_paths[1:]):
                if ds.crs is None or pyproj.CRS.from_user_input(ds.crs) != ref_pyproj:
                    raise coded(
                        "DEM-CRS",
                        f"DEM tile CRS mismatch: {p.name} has {ds.crs}, expected {src_crs}.",
                    )

            # Transform target bounds into the DEM CRS and pad by +2 source pixels
            if pyproj.CRS.from_user_input(grid.crs) == ref_pyproj:
                req_w, req_s, req_e, req_n = grid.bounds
            else:
                req_w, req_s, req_e, req_n = transform_bounds(
                    grid.crs, src_crs, *grid.bounds
                )

            xres = abs(datasets[0].transform.a)
            yres = abs(datasets[0].transform.e)
            pad_w = req_w - 2.0 * xres
            pad_s = req_s - 2.0 * yres
            pad_e = req_e + 2.0 * xres
            pad_n = req_n + 2.0 * yres

            # Clamp to the union of source tile extents to avoid artificial NaN halos
            union_w = min(ds.bounds.left for ds in datasets)
            union_s = min(ds.bounds.bottom for ds in datasets)
            union_e = max(ds.bounds.right for ds in datasets)
            union_n = max(ds.bounds.top for ds in datasets)

            crop_w = max(pad_w, union_w)
            crop_s = max(pad_s, union_s)
            crop_e = min(pad_e, union_e)
            crop_n = min(pad_n, union_n)

            if crop_w >= crop_e or crop_s >= crop_n:
                raise coded(
                    "DEM-COVERAGE",
                    "DEM tiles do not overlap the stack footprint: "
                    f"DEM union=({union_w}, {union_s}, {union_e}, {union_n}), "
                    f"stack=({req_w}, {req_s}, {req_e}, {req_n}).",
                )

            # merge() samples the sources with nearest neighbour, so bounds off
            # their pixel lattice would shift the mosaic by up to half a pixel.
            merge_bounds = _snap_to_lattice(
                (crop_w, crop_s, crop_e, crop_n), datasets[0].transform
            )
            # Without a declared nodata value merge() falls back to 0, which would
            # erase real 0 m heights (GLO-30 tiles carry no nodata tag).
            fill: dict = {}
            if datasets[0].nodata is None:
                fill = {"nodata": np.nan, "dtype": "float32"}
            mosaic, mosaic_transform = merge(
                datasets,
                bounds=merge_bounds,
                masked=True,
                **fill,
            )
            band0 = mosaic[0]
            mosaic_f32 = np.ma.filled(band0.astype(np.float32), np.nan)

            # An untagged local DEM may also use 0 for voids or collars. Such a 0
            # must not hide the height of an overlapping tile, so 0 is kept only
            # where no tile has another value.
            if fill and not is_glo30:
                nonzero, _ = merge(datasets, bounds=merge_bounds, masked=True, nodata=0)
                nonzero_f32 = np.ma.filled(nonzero[0].astype(np.float32), np.nan)
                mosaic_f32 = np.where(np.isfinite(nonzero_f32), nonzero_f32, mosaic_f32)
                zeros = np.count_nonzero(mosaic_f32 == 0)
                if zeros:
                    logger.warning(
                        "The local DEM declares no nodata value and %.2f%% of the DEM mosaic "
                        "pixels are exactly 0 m. They are used as real heights; if 0 means "
                        "void or collar, set a nodata tag on the DEM files.",
                        100.0 * zeros / np.count_nonzero(np.isfinite(mosaic_f32)),
                    )

            # Guard SRTM/NASADEM -32768 void values even if untagged
            if any(p.suffix.lower() == ".hgt" for p in tile_paths):
                mosaic_f32[mosaic_f32 <= -32767.5] = np.nan

            dst = np.full((grid.length, grid.width), np.nan, dtype=np.float32)
            reproject(
                source=mosaic_f32,
                destination=dst,
                src_transform=mosaic_transform,
                src_crs=src_crs,
                src_nodata=np.nan,
                dst_transform=grid.transform,
                dst_crs=grid.crs,
                dst_nodata=np.nan,
                resampling=Resampling.bilinear,
            )
        finally:
            for ds in datasets:
                ds.close()

        return dst.view(DemHeights).with_datum(vertical_datum), vertical_datum, tile_names
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()
