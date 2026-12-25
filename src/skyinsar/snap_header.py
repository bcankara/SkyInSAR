# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""SNAP metadata embedded in openEO/ClouDInSAR GeoTIFFs.

ESA SNAP writes the DIMAP header of a product into private TIFF tag 65000.
Products of the earlier ``keep_snap_metadata`` workflow branch do not carry
this tag; products of the current CDSE process do. When it is present, the
``Baselines`` element gives SNAP's perpendicular baseline of every pair and
``geolocationGridPoint`` carries tie-point incidence angles.

SNAP signs the baseline of secondary date ``d2`` against reference date
``d1`` (element ``Ref_<d1>/Secondary_<d2>``) with the same sign as skyinsar's
``Bperp = +B_geom`` convention (see ``geometry.perpendicular_baseline``), so
the reconstructed pair baseline ``B(d2) - B(d1)`` is compared with the SNAP
value without negation.

SNAP's value is ``sign(Bperp) * hypot(Bperp, B_along)``: it includes the
along-track separation of the zero-Doppler positions. SkyInSAR passes
only the pure cross-track ``Bperp`` (linear projection) to MintPy, so the
cross-check compares SNAP with ``copysign(hypot(bperp_pair, balong_pair),
bperp_pair)``. Pair values are ``B(d2) - B(d1)`` for both components; both are
linear projections of the orbit separation vector on fixed reference vectors,
so they are additive in the same way. The reconstructed pair baseline equals
``+SNAP`` (not ``-SNAP``), and MintPy's DEM-error model requires
``Bperp = +B_geom``.
"""

from __future__ import annotations

import datetime as dt
import logging
import math
import re
import struct
import xml.etree.ElementTree as ET
from pathlib import Path

logger = logging.getLogger(__name__)

SNAP_TAG = 65000
SNAP_PLACEHOLDER_THRESHOLD = 99998.5
_TYPE_SIZE = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8, 16: 8}
_PAIR = re.compile(r"(\d{8})T\d{6}_(\d{8})T\d{6}")


def _is_placeholder(val: float) -> bool:
    """Return True if ``val`` is non-finite or SNAP's ``99999`` sentinel."""
    return (not math.isfinite(val)) or abs(val) >= SNAP_PLACEHOLDER_THRESHOLD


def read_tiff_tag(path: str | Path, tag: int) -> bytes | None:
    """Return the raw value of ``tag`` in the first IFD of a TIFF or BigTIFF file."""
    with open(path, "rb") as f:
        order = f.read(2)
        if order not in (b"II", b"MM"):
            raise ValueError(f"{path}: not a TIFF file")
        e = "<" if order == b"II" else ">"
        magic = struct.unpack(e + "H", f.read(2))[0]
        if magic == 42:
            f.seek(struct.unpack(e + "I", f.read(4))[0])
            count = struct.unpack(e + "H", f.read(2))[0]
            fmt, entry, offset_fmt = "HHI4s", 12, "I"
        elif magic == 43:
            f.read(4)
            f.seek(struct.unpack(e + "Q", f.read(8))[0])
            count = struct.unpack(e + "Q", f.read(8))[0]
            fmt, entry, offset_fmt = "HHQ8s", 20, "Q"
        else:
            raise ValueError(f"{path}: unknown TIFF version {magic}")
        entries = [struct.unpack(e + fmt, f.read(entry)) for _ in range(count)]
        for t, typ, n, raw in entries:
            if t != tag:
                continue
            size = _TYPE_SIZE.get(typ, 1) * n
            if size <= len(raw):
                return raw[:size]
            f.seek(struct.unpack(e + offset_fmt, raw)[0])
            return f.read(size)
    return None


def read_dimap_header(path: str | Path) -> ET.Element | None:
    """Parse the SNAP DIMAP header of a GeoTIFF, or return None when it has none."""
    raw = read_tiff_tag(path, SNAP_TAG)
    if raw is None:
        return None
    # Bytes, so that the encoding declared by SNAP (ISO-8859-1) is honoured.
    return ET.fromstring(raw.rstrip(b"\0"))


_MONTHS = {
    m: i
    for i, m in enumerate(
        ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"),
        start=1,
    )
}


def _snap_date(name: str) -> str:
    """'Ref_25Nov2025' or 'Secondary_01Dec2025' -> '20251125' (independent of the locale)."""
    m = re.fullmatch(r"(\d{2})([A-Za-z]{3})(\d{4})", name.split("_", 1)[1])
    if not m:
        raise ValueError(f"unexpected SNAP date label: {name}")
    day, month, year = m.groups()
    return dt.date(int(year), _MONTHS[month.upper()], int(day)).strftime("%Y%m%d")


def snap_pair_baselines(root: ET.Element) -> dict[tuple[str, str], float]:
    """Return SNAP's perpendicular baselines keyed by (reference date, secondary date).

    Skips ``99999`` placeholder or non-finite values with a warning.
    """
    out: dict[tuple[str, str], float] = {}
    for element in root.iter("MDElem"):
        if element.get("name") != "Baselines":
            continue
        for ref in element.findall("MDElem"):
            for sec in ref.findall("MDElem"):
                value = sec.find("MDATTR[@name='Perp Baseline']")
                if value is not None and value.text:
                    key = (_snap_date(ref.get("name") or ""), _snap_date(sec.get("name") or ""))
                    try:
                        val = float(value.text)
                    except ValueError:
                        logger.warning(
                            "Ignoring non-numeric SNAP Perp Baseline (%r) for %s_%s.",
                            value.text,
                            key[0],
                            key[1],
                        )
                        continue
                    if _is_placeholder(val):
                        logger.warning(
                            "Ignoring SNAP placeholder Perp Baseline (%s) for %s_%s.",
                            value.text,
                            key[0],
                            key[1],
                        )
                        continue
                    out[key] = val
        break
    return out


def snap_geolocation_grid(root: ET.Element) -> list[dict[str, float]]:
    """Read tie points from SNAP ``geolocationGridPoint`` elements (skipping 99999 sentinels).

    Returns a list of dicts with ``latitude``, ``longitude``, ``incidence_angle``,
    and (when present) ``slant_range_time``.
    """
    points: list[dict[str, float]] = []
    for elem in root.iter("MDElem"):
        if elem.get("name") != "geolocationGridPoint":
            continue
        attrs = {a.get("name"): a.text for a in elem.findall("MDATTR") if a.text is not None}
        raw_lat = attrs.get("latitude")
        raw_lon = attrs.get("longitude")
        raw_inc = attrs.get("incidenceAngle")
        if raw_lat is None or raw_lon is None or raw_inc is None:
            continue
        try:
            lat = float(raw_lat)
            lon = float(raw_lon)
            inc = float(raw_inc)
        except ValueError:
            continue
        if _is_placeholder(lat) or _is_placeholder(lon) or _is_placeholder(inc):
            logger.warning(
                "Ignoring SNAP geolocationGridPoint with placeholder value "
                "(lat=%s, lon=%s, inc=%s).",
                raw_lat,
                raw_lon,
                raw_inc,
            )
            continue
        point: dict[str, float] = {
            "latitude": lat,
            "longitude": lon,
            "incidence_angle": inc,
        }
        if attrs.get("slantRangeTime") is not None:
            try:
                srt = float(attrs["slantRangeTime"])
                if not _is_placeholder(srt):
                    point["slant_range_time"] = srt
            except ValueError:
                pass
        points.append(point)
    return points


# Tolerance of the baseline cross-check. SNAP reports one Bperp per product (computed
# for its own reference point), skyinsar the mean over the pixels of the grid, so the two
# differ by an offset of a few metres that does not grow with the baseline, plus a scale
# difference of a few per cent. A tolerance of max(2 m, 3 % of |Bperp|) lets both pass
# and flags only larger deviations.
SNAP_SCALE_NOTE = (
    "SNAP's Bperp belongs to its own reference point (the scene centre at zero height, "
    "which may lie over the sea at a smaller incidence angle), while skyinsar's "
    "bperp_mean averages over the valid DEM pixels of the grid; a scale difference of a "
    "few per cent between the two is therefore expected. SNAP's value also includes the "
    "along-track separation (sign(Bperp) * hypot(Bperp, B_along)); SkyInSAR passes the "
    "pure cross-track Bperp to MintPy, and the comparison adds the along-track part."
)
DEFAULT_TOLERANCE_ABS_M = 2.0
DEFAULT_TOLERANCE_REL = 0.03


def pair_tolerance_m(
    baseline_m: float,
    tolerance_abs_m: float = DEFAULT_TOLERANCE_ABS_M,
    tolerance_rel: float = DEFAULT_TOLERANCE_REL,
) -> float:
    """Combined tolerance of one pair: ``max(tolerance_abs_m, tolerance_rel * |baseline|)``."""
    return max(float(tolerance_abs_m), float(tolerance_rel) * abs(float(baseline_m)))


def crosscheck_baselines(
    input_dir: str | Path,
    acquisitions: list[dict],
    tolerance_abs_m: float = DEFAULT_TOLERANCE_ABS_M,
    tolerance_rel: float = DEFAULT_TOLERANCE_REL,
) -> dict:
    """Compare reconstructed pair baselines with SNAP's, where the products carry them.

    Parameters
    ----------
    input_dir : str or Path
        Directory of the three-band openEO GeoTIFFs.
    acquisitions : list of dict
        Acquisition records with ``date``, ``bperp_mean`` and (optional, 0 if
        missing) ``balong_mean`` (relative to the stack reference,
        ``Bperp = +B_geom`` sign convention).
    tolerance_abs_m, tolerance_rel : float
        A pair is outside the tolerance when ``|difference|`` is above
        ``max(tolerance_abs_m, tolerance_rel * |reconstructed|)``. Only those pairs are
        warned about. Every pair is recorded either way (``difference_m``,
        ``tolerance_m``, ``within_tolerance``), together with ``ratio_median`` /
        ``ratio_min`` / ``ratio_max`` of SNAP over reconstructed baselines (pairs with
        ``|reconstructed| >= 20 m``) so that a systematic scale difference is visible.
    """
    bperp = {a["date"]: float(a["bperp_mean"]) for a in acquisitions}
    balong = {a["date"]: float(a.get("balong_mean", 0.0)) for a in acquisitions}
    files = sorted(Path(input_dir).glob("*.tif"))
    pairs = []
    with_header = 0
    for path in files:
        m = _PAIR.search(path.name)
        if not m:
            continue
        root = read_dimap_header(path)
        if root is None:
            continue
        with_header += 1
        d1, d2 = m.groups()
        snap = snap_pair_baselines(root).get((d1, d2))
        if snap is None or d1 not in bperp or d2 not in bperp:
            continue
        rec_perp = bperp[d2] - bperp[d1]
        rec_along = balong[d2] - balong[d1]
        reconstructed = math.copysign(math.hypot(rec_perp, rec_along), rec_perp)
        tol = pair_tolerance_m(reconstructed, tolerance_abs_m, tolerance_rel)
        diff = reconstructed - snap
        pairs.append(
            {
                "pair": f"{d1}_{d2}",
                "reconstructed_bperp_m": rec_perp,
                "reconstructed_balong_m": rec_along,
                "reconstructed_snap_equivalent_m": reconstructed,
                "reconstructed_m": reconstructed,
                "snap_m": snap,
                "difference_m": diff,
                "tolerance_m": tol,
                "within_tolerance": abs(diff) <= tol,
            }
        )
    summary = {
        "products": len(files),
        "products_with_snap_header": with_header,
        "pairs_compared": len(pairs),
        "tolerance_abs_m": tolerance_abs_m,
        "tolerance_rel": tolerance_rel,
        "note": SNAP_SCALE_NOTE,
        "pairs": pairs,
    }
    if pairs:
        diffs = [abs(p["difference_m"]) for p in pairs]
        summary["max_abs_difference_m"] = max(diffs)
        summary["rms_difference_m"] = (sum(d * d for d in diffs) / len(diffs)) ** 0.5
        outside = [p for p in pairs if not p["within_tolerance"]]
        summary["pairs_outside_tolerance"] = len(outside)
        ratios = sorted(
            p["snap_m"] / p["reconstructed_m"]
            for p in pairs
            if abs(p["reconstructed_m"]) >= 20.0
        )
        if ratios:
            mid = len(ratios) // 2
            median = ratios[mid] if len(ratios) % 2 else 0.5 * (ratios[mid - 1] + ratios[mid])
            summary["ratio_median"] = median
            summary["ratio_min"] = ratios[0]
            summary["ratio_max"] = ratios[-1]
            summary["ratio_pairs"] = len(ratios)
        if outside:
            worst = max(outside, key=lambda p: abs(p["difference_m"]))
            logger.warning(
                "%d of %d pairs: reconstructed and SNAP baselines differ by more than "
                "max(%.1f m, %.0f %% of |Bperp|); worst %s (%.2f m, tolerance %.2f m).",
                len(outside),
                len(pairs),
                tolerance_abs_m,
                100.0 * tolerance_rel,
                worst["pair"],
                abs(worst["difference_m"]),
                worst["tolerance_m"],
            )
        else:
            logger.info(
                "Reconstructed baselines agree with SNAP's within max(%.1f m, %.0f %%) "
                "over %d pairs (largest difference %.2f m).",
                tolerance_abs_m,
                100.0 * tolerance_rel,
                len(pairs),
                summary["max_abs_difference_m"],
            )
    return summary
