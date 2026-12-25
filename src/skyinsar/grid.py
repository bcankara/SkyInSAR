# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""
Raster grid, pair discovery, and CRS utilities powered by rasterio and pyproj.

All input openEO 3-band GeoTIFFs are inspected without modifying them on disk,
checked for CRS and lattice consistency, and read by exact integer pixel windows.
"""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pyproj
import rasterio
from affine import Affine
from rasterio.crs import CRS
from rasterio.warp import transform_bounds
from rasterio.windows import Window

from skyinsar.errors import coded

logger = logging.getLogger(__name__)

# Matches both YYYYMMDDTHHMMSS_YYYYMMDDTHHMMSS and YYYYMMDD_YYYYMMDD
DATE_PAIR_PATTERN = re.compile(r"(\d{8})(?:T\d{6})?_(\d{8})(?:T\d{6})?")


@dataclass(frozen=True)
class PairProduct:
    """One raw 3-band openEO interferogram GeoTIFF and its ordered date pair."""

    path: Path
    date1: str
    date2: str

    @property
    def date12(self) -> str:
        return f"{self.date1}_{self.date2}"


@dataclass
class StackGrid:
    """Georeferenced pixel grid shared by the stack and geometry HDF5 outputs."""

    width: int
    length: int
    transform: Affine
    crs: CRS
    bounds: tuple[float, float, float, float]  # (xmin, ymin, xmax, ymax)
    common_lattice: bool = True
    _pyproj_crs: pyproj.CRS = field(init=False, repr=False, compare=False)
    _to_wgs84: pyproj.Transformer | None = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        self._pyproj_crs = pyproj.CRS.from_user_input(self.crs)
        if self._pyproj_crs.is_geographic:
            self._to_wgs84 = None
        else:
            self._to_wgs84 = pyproj.Transformer.from_crs(
                self._pyproj_crs, "EPSG:4326", always_xy=True
            )

    @property
    def is_geographic(self) -> bool:
        return bool(self._pyproj_crs.is_geographic)

    @property
    def epsg(self) -> int | None:
        return self._pyproj_crs.to_epsg()

    @property
    def utm_zone(self) -> str | None:
        """Return UTM zone string (e.g. '36N') for UTM CRS, or None for geographic."""
        if self.is_geographic:
            return None
        return self._pyproj_crs.utm_zone

    @property
    def x_unit(self) -> str:
        return "degrees" if self.is_geographic else "meters"

    @property
    def y_unit(self) -> str:
        return "degrees" if self.is_geographic else "meters"

    @property
    def geotransform(self) -> tuple[float, float, float, float, float, float]:
        """GDAL-order 6-element geotransform (x_origin, x_step, 0, y_origin, 0, y_step)."""
        t = self.transform
        return (float(t.c), float(t.a), float(t.b), float(t.f), float(t.d), float(t.e))

    def wgs84_bounds(self) -> tuple[float, float, float, float]:
        """Return (west, south, east, north) bounding box in WGS84 degrees."""
        if self.is_geographic:
            return self.bounds
        west, south, east, north = transform_bounds(self.crs, "EPSG:4326", *self.bounds)
        return (float(west), float(south), float(east), float(north))

    def pixel_centers_lonlat(
        self,
        rows: np.ndarray | slice | None = None,
        cols: np.ndarray | slice | None = None,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Return 2D WGS84 (lat, lon) arrays in degrees at the requested pixel centres.

        For projected grids (e.g. UTM), pixel centres are transformed on the fly
        from the grid CRS to EPSG:4326 via pyproj.
        """
        if rows is None:
            row_idx = np.arange(self.length, dtype=np.float64)
        elif isinstance(rows, slice):
            row_idx = np.arange(*rows.indices(self.length), dtype=np.float64)
        else:
            row_idx = np.asarray(rows, dtype=np.float64)

        if cols is None:
            col_idx = np.arange(self.width, dtype=np.float64)
        elif isinstance(cols, slice):
            col_idx = np.arange(*cols.indices(self.width), dtype=np.float64)
        else:
            col_idx = np.asarray(cols, dtype=np.float64)

        xs = self.transform.c + (col_idx + 0.5) * self.transform.a
        ys = self.transform.f + (row_idx + 0.5) * self.transform.e
        y2d, x2d = np.meshgrid(ys, xs, indexing="ij")

        if self._to_wgs84 is None:
            return y2d, x2d

        lon, lat = self._to_wgs84.transform(x2d, y2d)
        return np.asarray(lat, dtype=np.float64), np.asarray(lon, dtype=np.float64)


def extract_dates_from_filename(filename: str) -> tuple[str, str] | None:
    """Extract (date1, date2) in YYYYMMDD format from an openEO/MintPy filename."""
    match = DATE_PAIR_PATTERN.search(filename)
    if match:
        return match.group(1), match.group(2)
    return None


def discover_pair_tiffs(input_dir: str | Path) -> list[PairProduct]:
    """Discover raw openEO GeoTIFF pair files in ``input_dir``.

    Validates that every pair has ``date1 < date2`` and that no duplicate
    ``(date1, date2)`` pairs exist. Results are sorted by ``(date1, date2)``.
    """
    directory = Path(input_dir)
    if not directory.is_dir():
        raise coded("INPUT-DIR-MISSING", f"Input directory does not exist: {directory}")

    # Deduplicate case-insensitively on Windows while keeping deterministic order.
    candidates: dict[str, Path] = {}
    for pattern in ("*.tif", "*.tiff", "*.TIF", "*.TIFF"):
        for path in directory.glob(pattern):
            if path.is_file():
                candidates[str(path.resolve())] = path

    pairs: list[PairProduct] = []
    seen: dict[tuple[str, str], Path] = {}
    for path in sorted(candidates.values(), key=lambda p: p.name):
        dates = extract_dates_from_filename(path.name)
        if not dates:
            continue
        date1, date2 = dates
        if date1 >= date2:
            raise coded(
                "INPUT-PAIR-ORDER",
                f"Invalid pair date order in {path.name}: {date1} >= {date2} "
                "(expected date1 < date2).",
            )
        key = (date1, date2)
        if key in seen:
            raise coded(
                "INPUT-PAIR-DUPLICATE",
                f"Duplicate interferogram pair {date1}_{date2}: {seen[key].name} and {path.name}.",
            )
        seen[key] = path
        pairs.append(PairProduct(path=path, date1=date1, date2=date2))

    if not pairs:
        raise coded("INPUT-EMPTY", f"No openEO pair GeoTIFFs found in {directory}")

    pairs.sort(key=lambda p: (p.date1, p.date2))
    return pairs


def read_grid(tif_path: str | Path) -> StackGrid:
    """Read the georeference and CRS of a single geocoded GeoTIFF."""
    path = Path(tif_path)
    if not path.is_file():
        raise FileNotFoundError(f"GeoTIFF not found: {path}")

    with rasterio.open(path) as src:
        if src.crs is None:
            raise coded(
                "RASTER-UNSUPPORTED",
                f"{path.name}: raster has no CRS (geocoded product required).",
            )
        t = src.transform
        if t.b != 0.0 or t.d != 0.0:
            raise coded(
                "RASTER-UNSUPPORTED", f"{path.name}: rotated geotransforms are not supported."
            )
        if t == Affine.identity():
            raise coded(
                "RASTER-UNSUPPORTED", f"{path.name}: identity geotransform (not geocoded)."
            )
        if t.a <= 0 or t.e >= 0:
            raise coded(
                "RASTER-UNSUPPORTED",
                f"{path.name}: expected north-up raster with x_step > 0 and y_step < 0 "
                f"(got x_step={t.a}, y_step={t.e}).",
            )
        xmin = float(t.c)
        xmax = float(t.c + t.a * src.width)
        ymax = float(t.f)
        ymin = float(t.f + t.e * src.height)
        return StackGrid(
            width=int(src.width),
            length=int(src.height),
            transform=t,
            crs=src.crs,
            bounds=(xmin, ymin, xmax, ymax),
        )


def _same_crs(crs_a: CRS, crs_b: CRS) -> bool:
    return pyproj.CRS.from_user_input(crs_a) == pyproj.CRS.from_user_input(crs_b)


def on_common_lattice(grids: list[StackGrid], tol_px: float = 1e-6) -> bool:
    """Return True when all grids share CRS, pixel size, and integer pixel offsets."""
    if not grids:
        return True
    ref = grids[0]
    ref_xres = ref.transform.a
    ref_yres = ref.transform.e
    for g in grids[1:]:
        if not _same_crs(ref.crs, g.crs):
            return False
        if abs(g.transform.a - ref_xres) > abs(ref_xres) * 1e-9:
            return False
        if abs(g.transform.e - ref_yres) > abs(ref_yres) * 1e-9:
            return False
        dx = (g.transform.c - ref.transform.c) / ref_xres
        dy = (g.transform.f - ref.transform.f) / ref_yres
        if abs(dx - round(dx)) > tol_px or abs(dy - round(dy)) > tol_px:
            return False
    return True


def compute_common_grid(
    paths: list[Path],
    *,
    require_common_lattice: bool = True,
    min_bands: int = 3,
) -> tuple[StackGrid, dict[Path, Window]]:
    """Compute the spatial intersection grid and exact read windows for a stack.

    Parameters
    ----------
    paths : list of Path
        Input GeoTIFF files.
    require_common_lattice : bool, default True
        If True, raise ``ValueError`` when rasters differ in resolution or have
        sub-pixel offsets (enforces zero-resampling grid consistency).
    min_bands : int, default 3
        Minimum number of raster bands required in every input file.

    Returns
    -------
    (StackGrid, dict[Path, Window])
        The common intersection grid and the exact integer ``Window`` for each
        input file.
    """
    if not paths:
        raise ValueError("No raster paths provided to compute_common_grid.")

    grids: dict[Path, StackGrid] = {}
    for path in paths:
        with rasterio.open(path) as src:
            if min_bands > 0 and src.count < min_bands:
                raise coded(
                    "INPUT-BANDS",
                    f"{path.name}: expected at least {min_bands} bands, found {src.count}.",
                )
        grids[path] = read_grid(path)

    glist = list(grids.values())
    ref = glist[0]

    # Every pair in the stack must share the same CRS.
    for path, g in grids.items():
        if not _same_crs(ref.crs, g.crs):
            raise coded(
                "GRID-MISMATCH",
                f"CRS mismatch in stack: {path.name} has {g.crs}, expected {ref.crs}.",
            )

    inter_xmin = max(g.bounds[0] for g in glist)
    inter_ymin = max(g.bounds[1] for g in glist)
    inter_xmax = min(g.bounds[2] for g in glist)
    inter_ymax = min(g.bounds[3] for g in glist)

    if inter_xmin >= inter_xmax or inter_ymin >= inter_ymax:
        raise coded(
            "GRID-NO-OVERLAP",
            "Stack rasters have no spatial overlap: "
            f"X=[{inter_xmin}, {inter_xmax}], Y=[{inter_ymin}, {inter_ymax}].",
        )

    common = on_common_lattice(glist)
    if require_common_lattice and not common:
        raise coded(
            "GRID-MISMATCH",
            "Stack rasters do not share a common pixel grid (different pixel spacing "
            "or sub-pixel origin offset).",
        )

    xres = ref.transform.a
    yres = ref.transform.e
    target_w = int(round((inter_xmax - inter_xmin) / xres))
    target_h = int(round((inter_ymax - inter_ymin) / abs(yres)))
    if target_w <= 0 or target_h <= 0:
        raise coded(
            "GRID-NO-OVERLAP", f"Intersection grid has empty shape: ({target_h}, {target_w})."
        )

    target_transform = Affine(xres, 0.0, inter_xmin, 0.0, yres, inter_ymax)
    target_grid = StackGrid(
        width=target_w,
        length=target_h,
        transform=target_transform,
        crs=ref.crs,
        bounds=(
            inter_xmin,
            inter_ymax + yres * target_h,
            inter_xmin + xres * target_w,
            inter_ymax,
        ),
        common_lattice=common,
    )

    windows: dict[Path, Window] = {}
    if common:
        for path, g in grids.items():
            col_off = int(round((inter_xmin - g.transform.c) / g.transform.a))
            row_off = int(round((g.transform.f - inter_ymax) / abs(g.transform.e)))
            windows[path] = Window(
                col_off=col_off,
                row_off=row_off,
                width=target_w,
                height=target_h,
            )

    logger.debug(
        "Common grid: %dx%d, CRS=%s, common_lattice=%s",
        target_w,
        target_h,
        target_grid.crs,
        common,
    )
    return target_grid, windows


def describe_common_area(paths: list[Path], grid: StackGrid) -> dict:
    """How much of the largest input the common grid keeps, and which files limit it.

    ``limited_by`` names, for each edge on which the inputs differ, the first file that
    sets the common edge (edges shared by all inputs are left out).
    """
    grids = {Path(p): read_grid(Path(p)) for p in paths}
    largest = max(grids.values(), key=lambda g: g.width * g.length)
    limited_by: dict[str, str] = {}
    half_px = (abs(grid.transform.a) / 2.0, abs(grid.transform.e) / 2.0)
    # edge name, index into bounds (xmin, ymin, xmax, ymax), +1 if the largest value wins
    for name, k, sign in (("west", 0, 1), ("south", 1, 1), ("east", 2, -1), ("north", 3, -1)):
        values = {path: sign * g.bounds[k] for path, g in grids.items()}
        worst = max(values.values())
        if worst - min(values.values()) > half_px[k % 2]:
            limited_by[name] = next(
                path.name for path, v in values.items() if worst - v <= half_px[k % 2]
            )
    return {
        "common_shape": [grid.length, grid.width],
        "largest_input_shape": [largest.length, largest.width],
        "share_of_largest": (grid.length * grid.width) / (largest.length * largest.width),
        "limited_by": limited_by,
    }


def format_common_area(area: dict) -> str | None:
    """One console line, or None when the common grid is as large as the largest input."""
    share = area["share_of_largest"]
    if share >= 1.0:
        return None
    percent = math.floor(share * 1000.0) / 10.0  # round down: never print 100 % here
    files = ", ".join(dict.fromkeys(area["limited_by"].values()))
    limit = f" (limited by {files})" if files else ""
    return f"Common area: {percent:.1f}% of the largest interferogram{limit}"


def read_band_chunk(
    src: rasterio.io.DatasetReader,
    band: int,
    window: Window,
    row_start: int,
    row_stop: int,
    *,
    nodata_fill: float = 0.0,
) -> np.ndarray:
    """Read a row slice of ``band`` (1-based) within ``window`` as float32.

    Non-finite and NoData pixels are replaced with ``nodata_fill`` (0.0 for
    MintPy ``unwrapPhase`` and ``coherence`` datasets).
    """
    sub_win = Window(
        col_off=window.col_off,
        row_off=window.row_off + row_start,
        width=window.width,
        height=row_stop - row_start,
    )
    data = src.read(band, window=sub_win).astype(np.float32, copy=False)
    invalid = ~np.isfinite(data)
    nodata = src.nodatavals[band - 1] if band <= len(src.nodatavals) else src.nodata
    if nodata is not None and not np.isnan(nodata):
        invalid |= data == np.float32(nodata)
    if np.any(invalid):
        data = data.copy()
        data[invalid] = np.float32(nodata_fill)
    return data
