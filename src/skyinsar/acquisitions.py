# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""
Acquisition metadata for openEO Sentinel-1 burst interferograms.

The openEO/ClouDInSAR products carry no SAR metadata apart from the
acquisition start times embedded in their file names. This module turns
those times into a per-date acquisition table by matching them against
the public CDSE burst catalogue (no authentication required), which
records the platform (S1A/B/C/D), orbit direction, relative orbit,
burst azimuth time and parent SLC product of every burst.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from skyinsar.errors import coded
from skyinsar.openeo_client import VALID_PLATFORMS, with_retry

logger = logging.getLogger(__name__)

CDSE_BURSTS_URL = "https://catalogue.dataspace.copernicus.eu/odata/v1/Bursts"

ACQ_PAIR_PATTERN = re.compile(r"(\d{8}T\d{6})_(\d{8}T\d{6})")

# Job parameters that must agree across multiple job-results*.json files in one directory.
_CONSISTENT_PARAMS = (
    "burst_id",
    "sub_swath",
    "polarization",
    "n_rg_looks",
    "n_az_looks",
    "coherence_window_rg",
    "coherence_window_az",
)


def parse_catalogue_time(text: str) -> dt.datetime:
    """Parse an ISO-8601 catalogue timestamp into a naive UTC datetime."""
    s = text.rstrip("Z")
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
        try:
            return dt.datetime.strptime(s, fmt)
        except ValueError:
            continue
    raise ValueError(f"Unrecognised catalogue time: {text!r}")


def parse_acquisition_times(input_dir: str | Path) -> dict[str, dt.datetime]:
    """Collect the acquisition start time of every date in an openEO download.

    openEO file names such as ``phase_coh_20251125T153521_20251201T153418.tif``
    hold the burst start time of the primary and secondary acquisitions.

    Returns
    -------
    dict
        ``{YYYYMMDD: datetime}`` for every date found in the file names.

    Raises
    ------
    ValueError
        If one date appears with two different times.
    """
    times: dict[str, dt.datetime] = {}
    for path in sorted(Path(input_dir).glob("*.tif*")):
        m = ACQ_PAIR_PATTERN.search(path.name)
        if not m:
            continue
        for token in m.groups():
            t = dt.datetime.strptime(token, "%Y%m%dT%H%M%S")
            key = t.strftime("%Y%m%d")
            if key in times and times[key] != t:
                raise coded(
                    "ACQ-TIME-CONFLICT",
                    f"Date {key} appears with two start times: {times[key]} and {t}",
                )
            times[key] = t
    return times


def _extract_context_from_doc(doc: Any) -> dict[str, Any] | None:
    """Extract ClouDInSAR / published CDSE process parameters from one STAC JSON doc."""
    if not isinstance(doc, dict):
        return None
    for provider in doc.get("providers", []):
        if not isinstance(provider, dict):
            continue
        nodes = provider.get("processing:expression", {}).get("expression", {})
        if not isinstance(nodes, dict):
            continue
        for node in nodes.values():
            if not isinstance(node, dict):
                continue
            pid = node.get("process_id")
            if pid == "run_cwl_to_stac":
                return dict(node.get("arguments", {}).get("context", {}))
            if pid == "sentinel1_sar_interferogram":
                return dict(node.get("arguments", {}))
    return None


def _normalize_param_value(key: str, value: Any) -> Any:
    if key in ("sub_swath", "polarization") and value is not None:
        return str(value).upper()
    if key in (
        "burst_id",
        "n_rg_looks",
        "n_az_looks",
        "coherence_window_rg",
        "coherence_window_az",
    ) and value is not None:
        return int(value)
    return value


def read_job_context(input_dir: str | Path) -> dict[str, Any]:
    """Read and cross-check ClouDInSAR job parameters across ``job-results*.json`` files.

    Supports both ``sentinel1_sar_interferogram`` (published CDSE process) and
    legacy ``run_cwl_to_stac`` job-results files. When multiple
    ``job-results*.json`` files reside in ``input_dir``, stack-defining
    parameters (``burst_id``, ``sub_swath``, ``polarization``, looks, and
    coherence window) are verified for consistency.

    Returns
    -------
    dict
        Merged job parameters, or an empty dict when no job-results file is found.

    Raises
    ------
    ValueError
        If two ``job-results*.json`` files in ``input_dir`` disagree on a
        stack-defining parameter.
    """
    directory = Path(input_dir)
    if not directory.is_dir():
        return {}

    candidates = sorted(directory.glob("job-results*.json"))
    if not candidates:
        candidates = sorted(directory.glob("*.json"))

    merged: dict[str, Any] = {}
    sources: dict[str, str] = {}
    all_pairs: list[list[str]] = []

    for path in candidates:
        try:
            with open(path, encoding="utf-8") as f:
                doc = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        ctx = _extract_context_from_doc(doc)
        if ctx is None:
            continue

        for key in _CONSISTENT_PARAMS:
            if key not in ctx or ctx[key] is None:
                continue
            val = _normalize_param_value(key, ctx[key])
            if key in merged and merged[key] != val:
                raise coded(
                    "INPUT-MIXED-BURSTS",
                    f"Conflicting '{key}' across job-results files in {directory}: "
                    f"{sources[key]} has {merged[key]!r}, {path.name} has {val!r}.",
                )
            merged[key] = val
            sources[key] = path.name

        for key, value in ctx.items():
            if key == "InSAR_pairs" and isinstance(value, list):
                for pair in value:
                    if pair not in all_pairs:
                        all_pairs.append(pair)
            elif key not in _CONSISTENT_PARAMS and key not in merged:
                merged[key] = value

    if all_pairs:
        merged["InSAR_pairs"] = all_pairs
    return merged


def query_burst_records(
    burst_id: int,
    sub_swath: str,
    start: dt.datetime,
    end: dt.datetime,
    polarisation: str = "VV",
    timeout: float = 120.0,
    *,
    urlopen: Callable[..., Any] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> list[dict[str, Any]]:
    """Return every catalogue record of one burst between two times (with pagination & retry)."""
    opener = urlopen or urllib.request.urlopen
    query = (
        f"BurstId eq {int(burst_id)} and "
        f"SwathIdentifier eq '{sub_swath.upper()}' and "
        f"PolarisationChannels eq '{polarisation.upper()}' and "
        f"ContentDate/Start ge {start:%Y-%m-%dT%H:%M:%S}.000Z and "
        f"ContentDate/Start le {end:%Y-%m-%dT%H:%M:%S}.000Z"
    )
    records: list[dict[str, Any]] = []
    url: str | None = f"{CDSE_BURSTS_URL}?$filter={urllib.parse.quote(query)}&$top=1000"
    page_num = 0
    while url:
        page_num += 1
        current_url = url

        def _fetch(target: str = current_url) -> dict[str, Any]:
            req = urllib.request.Request(target, headers={"User-Agent": "skyinsar"})
            with opener(req, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))

        page = with_retry(_fetch, sleep=sleep, operation=f"CDSE burst query page {page_num}")
        records.extend(page.get("value", []))
        url = page.get("@odata.nextLink")
    logger.info(
        "CDSE catalogue returned %d records for burst %s %s",
        len(records),
        burst_id,
        sub_swath,
    )
    return records


def match_acquisitions(
    times: dict[str, dt.datetime],
    records: list[dict[str, Any]],
    tolerance_s: float = 2.0,
) -> list[dict[str, Any]]:
    """Pair every acquisition time with its catalogue record (S1A/B/C/D).

    Returns
    -------
    list of dict
        One entry per date, sorted by date, with keys ``date``,
        ``start_time``, ``azimuth_time``, ``platform``, ``orbit_direction``,
        ``relative_orbit``, ``burst_id``, ``sub_swath`` and ``parent_product``.

    Raises
    ------
    LookupError
        If a date has no catalogue record within the tolerance.
    """
    table: list[dict[str, Any]] = []
    for date, t in sorted(times.items()):
        best, best_dt = None, None
        for rec in records:
            serial = str(rec.get("PlatformSerialIdentifier", "")).upper()
            if serial and serial not in VALID_PLATFORMS:
                continue
            begin = rec.get("BeginningDateTime") or rec.get("ContentDate", {}).get("Start")
            if not begin:
                continue
            delta = abs((parse_catalogue_time(begin) - t).total_seconds())
            if delta <= tolerance_s and (best_dt is None or delta < best_dt):
                best, best_dt = rec, delta
        if best is None:
            raise coded(
                "ACQ-NO-MATCH",
                f"No catalogue record within {tolerance_s} s of {t:%Y-%m-%dT%H:%M:%S}",
            )
        serial = str(best["PlatformSerialIdentifier"]).upper()
        table.append(
            {
                "date": date,
                "start_time": parse_catalogue_time(best["BeginningDateTime"]).isoformat(),
                "azimuth_time": parse_catalogue_time(best["AzimuthTime"]).isoformat(),
                "platform": f"S1{serial}",
                "orbit_direction": best["OrbitDirection"].upper(),
                "relative_orbit": int(best["RelativeOrbitNumber"]),
                "burst_id": int(best["BurstId"]),
                "sub_swath": best["SwathIdentifier"],
                "parent_product": best.get("ParentProductName", ""),
            }
        )
    return table


def build_acquisition_table(
    input_dir: str | Path,
    burst_id: int | None = None,
    sub_swath: str | None = None,
    polarisation: str | None = None,
    *,
    urlopen: Callable[..., Any] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> list[dict[str, Any]]:
    """Build the acquisition table for an openEO download directory.

    ``burst_id``, ``sub_swath`` and ``polarisation`` default to the values
    recorded in the directory's ``job-results*.json`` files.

    Raises
    ------
    ValueError
        If the burst cannot be identified, multiple ``job-results*.json`` files
        conflict, or the stack mixes orbit directions.
    """
    context = read_job_context(input_dir)
    burst_id = burst_id if burst_id is not None else context.get("burst_id")
    sub_swath = sub_swath or context.get("sub_swath")
    polarisation = polarisation or context.get("polarization") or "VV"
    if burst_id is None or not sub_swath:
        raise coded(
            "INPUT-BURST-UNKNOWN",
            "Burst id and sub-swath are unknown: pass them explicitly or keep the "
            "openEO job-results*.json next to the downloaded GeoTIFFs.",
        )

    times = parse_acquisition_times(input_dir)
    if not times:
        raise coded(
            "INPUT-NO-TIMES", f"No openEO acquisition times found in file names under {input_dir}"
        )

    margin = dt.timedelta(minutes=5)
    records = query_burst_records(
        burst_id,
        sub_swath,
        min(times.values()) - margin,
        max(times.values()) + margin,
        polarisation=polarisation,
        urlopen=urlopen,
        sleep=sleep,
    )
    table = match_acquisitions(times, records)

    directions = {row["orbit_direction"] for row in table}
    if len(directions) != 1:
        raise coded(
            "INPUT-MIXED-DIRECTIONS", f"Stack mixes orbit directions: {sorted(directions)}"
        )
    return table
