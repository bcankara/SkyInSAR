# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""
Area-of-interest inputs and burst ranking ("suggest + confirm").

Pure functions, no network and no printing:

- :func:`resolve_aoi` turns exactly one of a bounding box, a point or a GeoJSON file into
  an AOI record (``type`` + WGS84 ``geometry``) and :func:`aoi_wkt` gives the WKT used for
  the catalogue query and the coverage computation.
- :func:`rank_bursts` ranks the unique bursts of a search separately per orbit direction.
- :func:`manifest_paths` and :func:`credits_per_pair` support the submit confirmation.

Ranking rule (all numbers are adjustable parameters):

1. Coverage first, but coverages within ``coverage_tie`` percentage points of the best
   coverage of the direction count as tied (default 5).
2. Among the tied bursts a larger edge margin wins: the minimum distance in km from the AOI
   boundary to the footprint boundary (:func:`edge_margin_km`; 0 when the AOI is not fully
   inside the footprint). A burst that covers the AOI 100 % but with the AOI on its edge is
   thus ranked below one that has the AOI well inside. Margins within ``edge_margin_tie``
   km (default 1) of the best margin count as tied.
3. Among those a smaller maximum gap between consecutive acquisition dates wins.
4. Then more acquisition dates win.

Only IW1, IW2 and IW3 bursts with at least two dates are ranked and can be suggested; other
records (for example EW mode) are listed but never suggested.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Sequence
from datetime import date
from pathlib import Path
from typing import Any

from skyinsar.errors import coded

__all__ = [
    "DEFAULT_COVERAGE_TIE",
    "DEFAULT_EDGE_MARGIN_TIE",
    "edge_margin_km",
    "DEFAULT_MIN_COVERAGE",
    "IW_SWATHS",
    "aoi_bounds",
    "aoi_wkt",
    "credit_scale",
    "credits_per_pair",
    "direction_label",
    "estimate_credits",
    "manifest_paths",
    "max_gap_days",
    "rank_bursts",
    "resolve_aoi",
]

IW_SWATHS = ("IW1", "IW2", "IW3")
DEFAULT_COVERAGE_TIE = 5.0
DEFAULT_MIN_COVERAGE = 90.0
DEFAULT_EDGE_MARGIN_TIE = 1.0  # km

_DIRECTION_ORDER = {"ASCENDING": 0, "DESCENDING": 1}
_DIRECTION_SUFFIX = {"ASCENDING": "asc", "DESCENDING": "dsc"}


# ---------------------------------------------------------------------------
# AOI
# ---------------------------------------------------------------------------


def _geojson_dict(geom: Any) -> dict[str, Any]:
    import shapely

    return json.loads(shapely.to_geojson(geom))  # type: ignore[no-any-return]


def _read_polygons(path: Path) -> Any:
    """Return one valid, counter-clockwise (Multi)Polygon from a GeoJSON file."""
    from shapely.geometry import MultiPolygon, shape
    from shapely.geometry.polygon import orient
    from shapely.ops import unary_union
    from shapely.validation import make_valid

    try:
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise coded("INPUT-AOI", f"AOI file not readable: {path} ({exc})") from exc
    except ValueError as exc:
        raise coded("INPUT-AOI", f"AOI file is not valid JSON: {path} ({exc})") from exc

    geoms: list[Any] = []

    def collect(node: Any) -> None:
        if not isinstance(node, dict):
            raise coded("INPUT-AOI", f"{path}: unexpected GeoJSON content.")
        kind = node.get("type")
        if kind == "FeatureCollection":
            for feat in node.get("features") or []:
                collect(feat)
        elif kind == "Feature":
            if node.get("geometry") is None:
                return
            collect(node["geometry"])
        elif kind in ("Polygon", "MultiPolygon"):
            try:
                geoms.append(shape(node))
            except Exception as exc:  # shapely raises several types on bad coordinates
                raise coded("INPUT-AOI", f"{path}: invalid {kind}: {exc}") from exc
        else:
            raise coded(
                "INPUT-AOI",
                f"{path}: only Polygon and MultiPolygon geometries are accepted, got {kind!r}.",
            )

    collect(doc)
    if not geoms:
        raise coded("INPUT-AOI", f"{path}: no Polygon or MultiPolygon found.")
    merged = unary_union([make_valid(g) for g in geoms])
    polys = [p for p in getattr(merged, "geoms", [merged]) if p.geom_type == "Polygon"]
    if not polys or merged.is_empty:
        raise coded("INPUT-AOI", f"{path}: the polygons have no area.")
    polys = [orient(p, 1.0) for p in polys]
    return polys[0] if len(polys) == 1 else MultiPolygon(polys)


def _check_lonlat(code: str, what: str, bounds: Sequence[float]) -> None:
    """``(west, south, east, north)`` must lie in lon -180..180 and lat -90..90."""
    west, south, east, north = bounds
    if west < -180 or east > 180 or south < -90 or north > 90:
        raise coded(
            code, f"{what}: {west}, {south}, {east}, {north} is outside lon -180..180, "
            "lat -90..90."
        )


def resolve_aoi(
    *,
    bbox: Sequence[float] | None = None,
    point: Sequence[float] | None = None,
    aoi: str | Path | None = None,
) -> dict[str, Any]:
    """Validate exactly one AOI input and return ``{"type", "geometry", ...}``.

    ``bbox`` is ``(west, south, east, north)``, ``point`` is ``(lon, lat)`` and ``aoi`` is
    the path of a GeoJSON file (Polygon or MultiPolygon, as geometry, Feature or
    FeatureCollection) in WGS84. The record has ``type`` (``"bbox"``, ``"point"`` or
    ``"geojson"``), ``geometry`` (GeoJSON geometry dict) and the original input
    (``bbox``, ``point`` or ``file``).
    """
    given = [
        name for name, val in (("bbox", bbox), ("point", point), ("aoi", aoi)) if val is not None
    ]
    if len(given) != 1:
        raise coded(
            "INPUT-AOI",
            "Give exactly one area of interest: bbox, point or aoi "
            + ("(none was given)." if not given else f"(got {', '.join(given)})."),
        )

    if bbox is not None:
        try:
            west, south, east, north = (float(v) for v in bbox)
        except (TypeError, ValueError) as exc:
            raise coded(
                "INPUT-BBOX", "bbox must be four numbers: (west, south, east, north)."
            ) from exc
        if not all(math.isfinite(v) for v in (west, south, east, north)):
            raise coded("INPUT-BBOX", "bbox values must be finite numbers.")
        if west >= east or south >= north:
            raise coded("INPUT-BBOX", "Bounding box must satisfy west < east and south < north.")
        _check_lonlat("INPUT-BBOX", "bbox", (west, south, east, north))
        ring = [[west, south], [east, south], [east, north], [west, north], [west, south]]
        return {
            "type": "bbox",
            "bbox": [west, south, east, north],
            "geometry": {"type": "Polygon", "coordinates": [ring]},
        }

    if point is not None:
        try:
            lon, lat = (float(v) for v in point)
        except (TypeError, ValueError) as exc:
            raise coded("INPUT-AOI", "point must be two numbers: (lon, lat).") from exc
        if not (math.isfinite(lon) and math.isfinite(lat)) or abs(lon) > 180 or abs(lat) > 90:
            raise coded(
                "INPUT-AOI", f"point ({lon}, {lat}) is outside lon -180..180, lat -90..90."
            )
        return {
            "type": "point",
            "point": [lon, lat],
            "geometry": {"type": "Point", "coordinates": [lon, lat]},
        }

    path = Path(str(aoi))
    geom = _read_polygons(path)
    _check_lonlat("INPUT-AOI", f"{path} (coordinates must be WGS84 lon/lat)", geom.bounds)
    return {"type": "geojson", "file": str(path), "geometry": _geojson_dict(geom)}


def aoi_wkt(aoi: dict[str, Any]) -> str:
    """WKT (EPSG:4326) of an AOI record, as used for the catalogue query."""
    if aoi["type"] == "bbox":
        from skyinsar import openeo_client as oc

        return oc.bbox_to_wkt(*aoi["bbox"])
    import shapely
    from shapely.geometry import shape

    return str(
        shapely.to_wkt(
            shape(aoi["geometry"]), rounding_precision=7, trim=True, output_dimension=2
        )
    )


def aoi_bounds(aoi: dict[str, Any]) -> list[float]:
    """``[west, south, east, north]`` of an AOI record."""
    if aoi["type"] == "bbox":
        return [float(v) for v in aoi["bbox"]]
    from shapely.geometry import shape

    return [float(v) for v in shape(aoi["geometry"]).bounds]


# ---------------------------------------------------------------------------
# Ranking
# ---------------------------------------------------------------------------


def max_gap_days(dates: Iterable[str]) -> int | None:
    """Largest gap in days between consecutive unique ``YYYY-MM-DD`` dates (None if < 2)."""
    days = sorted({date.fromisoformat(str(d)[:10]) for d in dates})
    if len(days) < 2:
        return None
    return max((b - a).days for a, b in zip(days, days[1:], strict=False))


def direction_label(direction: Any) -> str:
    """Upper-case orbit direction (``"UNKNOWN"`` when absent)."""
    return str(direction or "UNKNOWN").upper()


def edge_margin_km(footprint: dict[str, Any] | None, aoi_wkt_text: str | None) -> float | None:
    """Minimum distance (km) from the AOI boundary to the burst footprint boundary.

    Both geometries are projected to an azimuthal equidistant projection centred on the AOI
    (WGS84 ellipsoid), so distances are metric. The margin is 0.0 when the AOI is not
    completely inside the footprint (the boundaries cross or the AOI is outside); for a
    point AOI it is the distance from the point to the footprint boundary. ``None`` when
    the footprint or the AOI is missing or unusable.
    """
    if not footprint or not aoi_wkt_text:
        return None
    try:
        import numpy as np
        import pyproj
        import shapely
        from shapely import wkt as shapely_wkt
        from shapely.geometry import shape

        aoi = shapely_wkt.loads(aoi_wkt_text)
        burst = shape(footprint)
        if aoi.is_empty or burst.is_empty:
            return None
        c = aoi.centroid
        proj = pyproj.Transformer.from_crs(
            "EPSG:4326",
            pyproj.CRS.from_proj4(
                f"+proj=aeqd +lat_0={c.y} +lon_0={c.x} +datum=WGS84 +units=m +no_defs"
            ),
            always_xy=True,
        )

        def to_metres(coords: Any) -> Any:
            x, y = proj.transform(coords[:, 0], coords[:, 1])
            return np.column_stack([x, y])

        aoi_m = shapely.transform(aoi, to_metres)
        burst_m = shapely.transform(burst, to_metres)
        if not burst_m.contains(aoi_m):
            return 0.0
        edge = aoi_m if aoi_m.geom_type in ("Point", "MultiPoint") else aoi_m.boundary
        return round(float(edge.distance(burst_m.boundary)) / 1000.0, 3)
    except Exception:
        return None


def _margin(b: dict[str, Any]) -> float | None:
    v = b.get("edge_margin_km")
    return float(v) if isinstance(v, (int, float)) and math.isfinite(v) else None


def _cov(b: dict[str, Any]) -> float:
    v = b.get("coverage_pct")
    return float(v) if isinstance(v, (int, float)) else 0.0


def _num(v: Any) -> float:
    return float(v) if isinstance(v, (int, float)) else math.inf


def rank_bursts(
    bursts: Sequence[dict[str, Any]],
    *,
    coverage_tie: float = DEFAULT_COVERAGE_TIE,
    min_coverage: float = DEFAULT_MIN_COVERAGE,
    edge_margin_tie: float = DEFAULT_EDGE_MARGIN_TIE,
) -> list[dict[str, Any]]:
    """Rank unique bursts per orbit direction and mark the suggested one.

    Parameters
    ----------
    bursts : Burst dicts as returned by :func:`skyinsar.search` (``track``, ``direction``,
        ``swath``, ``burst_id``, ``coverage_pct`` and ``dates`` or ``date_count``).
    coverage_tie : Coverages within this many percentage points of the best coverage of the
        direction count as tied (default 5, adjustable).
    min_coverage : Coverage in percent below which a burst is flagged ``low_coverage``
        (default 90, adjustable).
    edge_margin_tie : Among the coverage-tied bursts, edge margins (``edge_margin_km`` of
        the input dicts, see :func:`edge_margin_km`) within this many km of the best margin
        count as tied and go on to the gap criterion (default 1, adjustable). Bursts
        without a margin are treated as equal; if none has one the criterion is skipped.

    Returns
    -------
    list of dict
        Copies of the input sorted by direction (ascending first), then rank. Each gets
        ``date_count``, ``max_gap_days``, ``rank`` (1-based per direction, None when the
        burst is not rankable), ``best`` (True for rank 1) and ``low_coverage``. Only IW
        sub-swaths with at least two dates are ranked; EW-mode and other records get
        ``rank`` None and are never marked best.
    """
    if coverage_tie < 0:
        raise coded("USAGE-INVALID", "coverage_tie must be zero or positive.")
    if not 0 <= min_coverage <= 100:
        raise coded("USAGE-INVALID", "min_coverage must be between 0 and 100.")
    if edge_margin_tie < 0:
        raise coded("USAGE-INVALID", "edge_margin_tie must be zero or positive.")

    enriched: list[dict[str, Any]] = []
    for b in bursts:
        item = dict(b)
        dates = item.get("dates")
        item["date_count"] = len(dates) if dates is not None else int(item.get("count") or 0)
        item["max_gap_days"] = max_gap_days(dates) if dates else None
        item["rank"] = None
        item["best"] = False
        item["low_coverage"] = _cov(item) < min_coverage
        enriched.append(item)

    def rankable(b: dict[str, Any]) -> bool:
        return str(b.get("swath", "")).upper() in IW_SWATHS and b["date_count"] >= 2

    def order_key(b: dict[str, Any]) -> tuple[Any, ...]:
        gap = b["max_gap_days"]
        return (
            math.inf if gap is None else gap,
            -b["date_count"],
            -_cov(b),
            _num(b.get("track")),
            _num(b.get("burst_id")),
        )

    directions = sorted({direction_label(b.get("direction")) for b in enriched},
                        key=lambda d: (_DIRECTION_ORDER.get(d, 2), d))
    result: list[dict[str, Any]] = []
    for direction in directions:
        group = [b for b in enriched if direction_label(b.get("direction")) == direction]
        ranked = [b for b in group if rankable(b)]
        others = [b for b in group if not rankable(b)]
        if ranked:
            best_cov = max(_cov(b) for b in ranked)
            tied = [b for b in ranked if _cov(b) >= best_cov - coverage_tie]
            rest = [b for b in ranked if _cov(b) < best_cov - coverage_tie]
            margins = [m for m in (_margin(b) for b in tied) if m is not None]
            if margins and len(tied) > 1:
                best_m = max(margins)
                close = [
                    b for b in tied
                    if (_margin(b) if _margin(b) is not None else -math.inf)
                    >= best_m - edge_margin_tie
                ]
                far = [b for b in tied if b not in close]
                close.sort(key=order_key)
                far.sort(key=lambda b: (-(_margin(b) or 0.0), *order_key(b)))
                tied = close + far
            else:
                tied.sort(key=order_key)
            rest.sort(key=lambda b: (-_cov(b), *order_key(b)))
            for i, b in enumerate(tied + rest, start=1):
                b["rank"] = i
                b["best"] = i == 1
                result.append(b)
        others.sort(key=lambda b: (-_cov(b), _num(b.get("track")), _num(b.get("burst_id"))))
        result.extend(others)
    return result


# ---------------------------------------------------------------------------
# Submit helpers
# ---------------------------------------------------------------------------


def manifest_paths(base: str | Path, directions: Sequence[str]) -> dict[str, Path]:
    """Manifest path per direction for a suggested submission.

    A single direction uses ``base`` unchanged. With several directions each manifest gets
    a suffix before the extension: ``jobs.json`` becomes ``jobs_asc.json`` and
    ``jobs_dsc.json``.
    """
    base_path = Path(base)
    labels = [direction_label(d) for d in directions]
    if len(labels) <= 1:
        return {d: base_path for d in labels}
    out: dict[str, Path] = {}
    for d in labels:
        suffix = _DIRECTION_SUFFIX.get(d, d.lower())
        out[d] = base_path.with_name(f"{base_path.stem}_{suffix}{base_path.suffix}")
    return out


def credits_per_pair(manifest: dict[str, Any]) -> float | None:
    """Mean credits per pair over the active jobs of a manifest that recorded costs.

    A job that recorded a cost of 0 (queued or failed jobs report 0) carries no
    information and is skipped; a rate that is not positive is "unknown" (None), never 0.
    """
    credits = 0.0
    pairs = 0
    for job in manifest.get("jobs", []):
        if job.get("superseded_by"):
            continue
        cost = job.get("costs")
        n = job.get("pairs_count")
        if isinstance(cost, bool) or not isinstance(cost, (int, float)) or not math.isfinite(cost):
            continue
        if not isinstance(n, int) or n <= 0 or cost <= 0:
            continue
        credits += float(cost)
        pairs += n
    rate = credits / pairs if pairs else None
    return rate if rate is not None and rate > 0 else None


# Credit model: one job costs ``scale x (CREDIT_JOB_OVERHEAD + pairs)`` credits, so a job with
# few pairs costs more per pair. The overhead is in pair-equivalents.
# Calibrated on measured CDSE credit use of three 6-month Sentinel-1 burst stacks (2026);
# rough guide only. ``scale`` differs between stacks by up to about 1.8x and is not
# explained by pairs, dates, span or sub-swath, so every estimate is reported as a range.
CREDIT_JOB_OVERHEAD = 2.25
CREDIT_DEFAULT_SCALE = 2.65  # credits per pair-equivalent, mean of the three stacks
CREDIT_DEFAULT_RANGE = (0.65, 1.25)  # low, high factor of the point estimate, no reference
CREDIT_REFERENCE_RANGE = (0.55, 1.8)  # low, high factor when the scale comes from one reference


def credit_scale(manifest: dict[str, Any]) -> float | None:
    """Credits per pair-equivalent of a manifest that recorded costs, per planned job.

    Same job filter as :func:`credits_per_pair` (superseded jobs and jobs without a positive
    cost are skipped). ``scale`` is total credits over the sum of ``overhead + pairs`` of
    the jobs; ``None`` when no job qualifies.
    """
    credits = 0.0
    weight = 0.0
    for job in manifest.get("jobs", []):
        if job.get("superseded_by"):
            continue
        cost = job.get("costs")
        n = job.get("pairs_count")
        if isinstance(cost, bool) or not isinstance(cost, (int, float)) or not math.isfinite(cost):
            continue
        if not isinstance(n, int) or n <= 0 or cost <= 0:
            continue
        credits += float(cost)
        weight += CREDIT_JOB_OVERHEAD + n
    scale = credits / weight if weight else None
    return scale if scale is not None and scale > 0 else None


def estimate_credits(
    group_sizes: list[int], *, scale: float | None = None, rate: float | None = None
) -> dict[str, Any]:
    """Rough credit estimate (point, low, high) for planned jobs of the given pair counts.

    ``scale`` (from a reference manifest) gives the per-job form; ``rate`` (credits per
    pair, from ``--credits-per-pair``) the flat ``rate x pairs``; with neither, the built-in
    default scale is used. ``model`` names which one applied.
    """
    pairs = sum(group_sizes)
    if scale is not None:
        point = scale * sum(CREDIT_JOB_OVERHEAD + n for n in group_sizes)
        model, factors = "per-job", CREDIT_REFERENCE_RANGE
    elif rate is not None:
        point = rate * pairs
        model, factors = "per-pair", CREDIT_REFERENCE_RANGE
    else:
        point = CREDIT_DEFAULT_SCALE * sum(CREDIT_JOB_OVERHEAD + n for n in group_sizes)
        model, factors = "default", CREDIT_DEFAULT_RANGE
    return {
        "estimate": point,
        "low": point * factors[0],
        "high": point * factors[1],
        "model": model,
    }
