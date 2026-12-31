# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""
Copernicus Data Space Ecosystem (CDSE) openEO client for Sentinel-1 InSAR jobs.

Provides resilient OData burst catalogue queries (with ``@odata.nextLink``
pagination, S1A/B/C/D support, AOI coverage percentage and GeoJSON export),
HTTP 429/5xx exponential backoff, orphan-safe batch job submission with
atomic ``jobs.json`` manifests, status inspection that leaves remote jobs unchanged, ``--resume`` /
``--retry`` recovery, and idempotent atomic result downloads.
"""

from __future__ import annotations

import errno
import hashlib
import inspect
import json
import logging
import math
import os
import platform
import re
import shlex
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from skyinsar.cache import atomic_part_path, atomic_write_text
from skyinsar.constants import EXIT_ERROR, EXIT_OK, EXIT_PENDING
from skyinsar.errors import (
    SkyInsarError,
    classify_network_error,
    coded,
    is_job_limit,
    job_limit_value,
)
from skyinsar.selection import edge_margin_km

logger = logging.getLogger(__name__)

DEFAULT_BACKEND = "https://openeo.dataspace.copernicus.eu"
CDSE_BURSTS_URL = "https://catalogue.dataspace.copernicus.eu/odata/v1/Bursts"

# Published CDSE process (ESA APEx catalogue); runs the official ClouDInSAR
# workflow whose products carry SNAP's DIMAP header in TIFF tag 65000.
OFFICIAL_PROCESS_ID = "sentinel1_sar_interferogram"
OFFICIAL_PROCESS_NAMESPACE = (
    "https://raw.githubusercontent.com/ESA-APEx/apex_algorithms/refs/heads/main/"
    "algorithm_catalog/eurac/sentinel1_sar_interferogram/openeo_udp/"
    "sentinel1_sar_interferogram.json"
)

VALID_PLATFORMS = ("A", "B", "C", "D")
DEFAULT_MAX_PAIRS_PER_JOB = 6
DEFAULT_START_DELAY = 5.0
DEFAULT_AUTH_TIMEOUT = 600.0

TERMINAL_STATUSES = ("finished", "error", "canceled")
FAILED_STATUSES = ("error", "canceled")


def _extract_http_error_info(exc: BaseException) -> tuple[int | None, float | None]:
    """Return ``(status_code, retry_after_seconds)`` from an HTTP or openEO error."""
    code: int | None = None
    retry_after: float | None = None
    headers: Any = None

    if isinstance(exc, urllib.error.HTTPError):
        code = int(exc.code)
        headers = exc.headers
    else:
        for attr in ("http_status_code", "status_code"):
            val = getattr(exc, attr, None)
            if isinstance(val, int):
                code = val
                break
        resp = getattr(exc, "response", None)
        if code is None and resp is not None:
            sc = getattr(resp, "status_code", None)
            if isinstance(sc, int):
                code = sc
        headers = getattr(exc, "headers", None)
        if headers is None and resp is not None:
            headers = getattr(resp, "headers", None)

    if headers is not None and hasattr(headers, "get"):
        raw_ra = headers.get("Retry-After") or headers.get("retry-after")
        if raw_ra is not None:
            try:
                parsed = float(str(raw_ra).strip())
                if math.isfinite(parsed) and parsed > 0:
                    retry_after = parsed
            except ValueError:
                pass

    return code, retry_after


def _is_retryable_error(
    exc: BaseException, *, idempotent: bool = True
) -> tuple[bool, float | None]:
    """Return ``(should_retry, retry_after_seconds)`` for transient HTTP/openEO failures.

    With ``idempotent=False`` (a request that creates something) a network error counts
    only when the request cannot have reached the server (``requests`` ConnectTimeout).
    """
    code, retry_after = _extract_http_error_info(exc)
    if code is not None:
        return (code == 429 or 500 <= code < 600), retry_after
    # requests (used by openeo) does not derive from the builtin network errors
    import requests

    errors = requests.exceptions
    if not idempotent:
        return isinstance(exc, errors.ConnectTimeout), None
    transient = (
        urllib.error.URLError,
        TimeoutError,
        ConnectionError,
        errors.ConnectionError,
        errors.Timeout,
        errors.ChunkedEncodingError,
        errors.ContentDecodingError,
        errors.RetryError,  # openeo's session gave up on 429/502/503/504
    )
    return isinstance(exc, transient), None


def with_retry(
    func: Callable[[], Any],
    *,
    max_retries: int = 5,
    base_delay: float = 2.0,
    max_delay: float = 60.0,
    sleep: Callable[[float], None] | None = None,
    operation: str = "request",
    idempotent: bool = True,
) -> Any:
    """Execute ``func`` with exponential backoff on HTTP 429/5xx and network errors.

    Pass ``idempotent=False`` for requests that must not be repeated when their outcome
    is unknown (see :func:`_is_retryable_error`).
    """
    sleep_fn = sleep or time.sleep
    for attempt in range(max_retries + 1):
        try:
            return func()
        except Exception as exc:
            retryable, retry_after = _is_retryable_error(exc, idempotent=idempotent)
            if not retryable or attempt >= max_retries:
                raise
            delay = (
                min(max_delay, retry_after)
                if retry_after is not None
                else min(max_delay, base_delay * (2**attempt))
            )
            logger.warning(
                "Transient error during %s (%s); retrying in %.1f s (attempt %d/%d).",
                operation,
                exc,
                delay,
                attempt + 1,
                max_retries,
            )
            sleep_fn(delay)
    raise AssertionError("unreachable")  # pragma: no cover


def is_headless_or_wsl() -> bool:
    """Detect if running in a WSL or headless Linux environment."""
    if "WSL_DISTRO_NAME" in os.environ or "WSL_INTEROP" in os.environ:
        return True

    if platform.system() == "Linux":
        try:
            with open("/proc/version", encoding="utf-8") as f:
                if "microsoft" in f.read().lower():
                    return True
        except OSError:
            pass

    if (
        platform.system() == "Linux"
        and not os.environ.get("DISPLAY")
        and not os.environ.get("WAYLAND_DISPLAY")
    ):
        return True

    return False


class _LoginDisplay:
    """Minimal device-code login screen, used as the ``display`` hook of the openeo library.

    ``OidcDeviceAuthenticator`` (openeo/rest/auth/oidc.py) calls ``display`` once with the
    instructions line ("Visit <url> to authenticate."), then repeatedly with a progress bar
    line and ``end="\r"``, and finally with an empty line. Only the link, a waiting line and
    the success line are printed, to stderr so stdout stays clean.
    """

    _INSTRUCTIONS = re.compile(r"^Visit (?P<rest>.+?) to authenticate\.$")

    def __init__(self, stream: Any = None) -> None:
        self._stream = stream
        self._done = False

    def _print(self, text: str) -> None:
        print(text, file=self._stream or sys.stderr, flush=True)

    def __call__(self, message: str = "", end: str = "\n", **_: Any) -> None:
        text = str(message).strip()
        if not text:
            return
        if end == "\r":  # progress line of the polling loop
            if "Authorized successfully" in text and not self._done:
                self._done = True
                self._print("Logged in.")
            return
        match = self._INSTRUCTIONS.match(text)
        self._print("CDSE login: open this link and approve access")
        self._print(f"  {match.group('rest') if match else text}")
        self._print("Waiting for approval...")


def _call_device_auth(
    connection: Any,
    *,
    display: Callable[[str], None],
    auth_timeout: float,
) -> None:
    """Invoke ``connection.authenticate_oidc_device`` passing supported kwargs."""
    method = connection.authenticate_oidc_device
    kwargs: dict[str, Any] = {"store_refresh_token": True, "display": display}
    try:
        sig = inspect.signature(method)
        params = sig.parameters
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if "max_poll_time" in params or accepts_var_kw:
            kwargs["max_poll_time"] = auth_timeout
        if "display" not in params and not accepts_var_kw:
            kwargs.pop("display", None)
        if "store_refresh_token" not in params and not accepts_var_kw:
            kwargs.pop("store_refresh_token", None)
    except (TypeError, ValueError):
        pass
    method(**kwargs)


def connect_and_auth(
    url: str = DEFAULT_BACKEND,
    display: Callable[[str], None] | None = None,
    *,
    auth_timeout: float = DEFAULT_AUTH_TIMEOUT,
    connect_fn: Callable[[str], Any] | None = None,
) -> Any:
    """Connect to the openEO backend and authenticate via OIDC.

    Attempts stored refresh-token authentication first, then standard OIDC or
    Device Code flow (always writing device-code prompts to ``stderr`` unless
    a custom ``display`` callable is provided).
    """
    if connect_fn is None:
        import openeo

        connect_fn = openeo.connect

    display_fn = display or _LoginDisplay()
    logger.info("Connecting to openEO backend at %s", url)
    connection = connect_fn(url)

    # 1. Try stored refresh token silently first when supported by the client
    refresh_auth = getattr(connection, "authenticate_oidc_refresh_token", None)
    if callable(refresh_auth):
        try:
            refresh_auth()
            logger.info("Using stored CDSE login.")
            return connection
        except Exception as exc:
            logger.debug("Stored OIDC refresh token unavailable (%s); falling back.", exc)

    # 2. Headless/WSL uses Device Code directly; desktop tries standard OIDC then Device Code
    if is_headless_or_wsl():
        logger.info("Headless/WSL environment detected. Initiating OIDC Device Code flow...")
        _call_device_auth(connection, display=display_fn, auth_timeout=auth_timeout)
    else:
        logger.info("Authenticating via OIDC...")
        try:
            connection.authenticate_oidc(store_refresh_token=True)
        except Exception as exc:
            logger.warning(
                "OIDC authentication failed (%s); falling back to Device Code flow...",
                exc,
            )
            _call_device_auth(connection, display=display_fn, auth_timeout=auth_timeout)

    logger.info("Authentication successful.")
    return connection


def query_burst_acquisitions(
    start_date: str,
    end_date: str,
    polarisation: str,
    aoi_wkt: str,
    *,
    urlopen: Callable[..., Any] | None = None,
    timeout: float = 120.0,
    sleep: Callable[[float], None] | None = None,
    report: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Query the public CDSE OData Bursts catalogue completely (pagination plus time splitting).

    Parameters
    ----------
    start_date, end_date : str
        Inclusive date range in ``YYYY-MM-DD`` format.
    polarisation : str
        Polarisation channel, e.g. ``"VV"``.
    aoi_wkt : str
        WKT polygon representation of the Area of Interest (EPSG:4326).
    urlopen : callable, optional
        Injectable HTTP opener (defaults to :func:`urllib.request.urlopen`).
    timeout : float, default 120.0
        Per-request timeout in seconds.
    sleep : callable, optional
        Injectable sleep function for backoff retries.
    report : dict, optional
        Filled with ``expected_records``, ``received_records``, ``pages``, ``intervals`` and
        ``complete`` (see :func:`skyinsar.catalogue.fetch_catalogue`).
    """
    from skyinsar.catalogue import fetch_catalogue, format_ts

    pol = polarisation.upper()

    def _build(lo: datetime, hi: datetime, hi_inclusive: bool) -> str:
        # For the whole range this is byte-identical to the 1.0.0 filter.
        return (
            f"ContentDate/Start ge {format_ts(lo)} and "
            f"ContentDate/Start {'le' if hi_inclusive else 'lt'} {format_ts(hi)} and "
            f"PolarisationChannels eq '{pol}' and "
            f"OData.CSC.Intersects(area=geography'SRID=4326;{aoi_wkt}')"
        )

    whole_lo = datetime.fromisoformat(f"{start_date}T00:00:00")
    whole_hi = datetime.fromisoformat(f"{end_date}T23:59:59")
    logger.info("Querying CDSE Catalogue: %s", _build(whole_lo, whole_hi, True))

    try:
        records = fetch_catalogue(
            CDSE_BURSTS_URL,
            _build,
            whole_lo,
            whole_hi,
            urlopen=urlopen,
            timeout=timeout,
            sleep=sleep,
            report=report,
        )
    except Exception as exc:
        logger.error("Error querying CDSE catalogue: %s", exc)
        mapped = classify_network_error(exc, what="CDSE catalogue query")
        if mapped is not None and mapped.code == "NET-RATE-LIMIT":
            raise mapped from exc
        raise coded("NET-CATALOGUE", f"Failed to query CDSE catalogue: {exc}") from exc

    logger.info("CDSE catalogue returned %d burst records.", len(records))
    return records


def compute_coverage_pct(
    geofootprint: dict[str, Any] | None,
    aoi_wkt: str | None,
) -> float | None:
    """Compute the percentage of ``aoi_wkt`` covered by ``geofootprint`` using Shapely.

    For a ``POINT`` AOI the result is ``100.0`` when the footprint contains the point and
    ``0.0`` otherwise.
    """
    if not geofootprint or not aoi_wkt:
        return None
    try:
        from shapely import wkt as shapely_wkt
        from shapely.geometry import shape

        aoi = shapely_wkt.loads(aoi_wkt)
        if aoi.is_empty:
            return None
        burst_geom = shape(geofootprint)
        if aoi.geom_type == "Point":
            # A point has no area: coverage is all or nothing.
            return 100.0 if (not burst_geom.is_empty and burst_geom.intersects(aoi)) else 0.0
        if aoi.area <= 0.0:
            return None
        if burst_geom.is_empty:
            return 0.0
        pct = 100.0 * (aoi.intersection(burst_geom).area / aoi.area)
        return round(min(100.0, max(0.0, float(pct))), 1)
    except Exception as exc:
        logger.debug("Could not compute AOI coverage percentage: %s", exc)
        return None


def filter_bursts(
    bursts: list[dict[str, Any]],
    track: int,
    burst_id: int,
    sub_swath: str,
) -> list[str]:
    """Filter burst acquisitions by track, burst_id, sub_swath, and Sentinel-1 A/B/C/D.

    Returns a sorted list of unique acquisition dates (``YYYY-MM-DD``).
    """
    dates: set[str] = set()
    target_swath = sub_swath.upper()
    for b in bursts:
        b_track = b.get("RelativeOrbitNumber")
        b_burst_id = b.get("BurstId")
        b_swath = str(b.get("SwathIdentifier", "")).upper()
        plat = str(b.get("PlatformSerialIdentifier", "")).upper()
        date_str = str(b.get("BeginningDateTime", b.get("ContentDate", {}).get("Start", "")))[:10]

        if not date_str or plat not in VALID_PLATFORMS:
            continue

        if b_track == track and b_burst_id == burst_id and b_swath == target_swath:
            dates.add(date_str)

    return sorted(dates)


def _record_date(record: dict[str, Any]) -> str:
    """Return the ``YYYY-MM-DD`` acquisition date of a catalogue record ("" if absent)."""
    return str(
        record.get("BeginningDateTime", record.get("ContentDate", {}).get("Start", ""))
    )[:10]


def extract_unique_bursts(
    bursts: list[dict[str, Any]],
    *,
    aoi_wkt: str | None = None,
) -> list[dict[str, Any]]:
    """Extract unique ``(Track, Direction, Swath, BurstId)`` combinations for S1A/B/C/D.

    Returns a sorted list of dicts with keys ``track``, ``direction``, ``swath``,
    ``burst_id``, ``count``, ``platforms``, ``dates`` (sorted unique acquisition dates),
    ``date_count``, ``coverage_pct``, ``edge_margin_km`` and ``geofootprint``.
    """
    combos: dict[tuple[Any, ...], dict[str, Any]] = {}
    for b in bursts:
        plat = str(b.get("PlatformSerialIdentifier", "")).upper()
        if plat not in VALID_PLATFORMS:
            continue
        key = (
            b.get("RelativeOrbitNumber"),
            b.get("OrbitDirection", "UNKNOWN"),
            b.get("SwathIdentifier", "UNKNOWN"),
            b.get("BurstId"),
        )
        if key not in combos:
            footprint = b.get("GeoFootprint")
            combos[key] = {
                "track": key[0],
                "direction": key[1],
                "swath": key[2],
                "burst_id": key[3],
                "count": 0,
                "platforms": set(),
                "dates": set(),
                "coverage_pct": compute_coverage_pct(footprint, aoi_wkt),
                "edge_margin_km": edge_margin_km(footprint, aoi_wkt),
                "geofootprint": footprint,
            }
        combos[key]["count"] += 1
        combos[key]["platforms"].add(f"S1{plat}")
        date_str = _record_date(b)
        if date_str:
            combos[key]["dates"].add(date_str)
        if combos[key]["geofootprint"] is None and b.get("GeoFootprint") is not None:
            combos[key]["geofootprint"] = b.get("GeoFootprint")
            combos[key]["coverage_pct"] = compute_coverage_pct(b.get("GeoFootprint"), aoi_wkt)
            combos[key]["edge_margin_km"] = edge_margin_km(b.get("GeoFootprint"), aoi_wkt)

    results: list[dict[str, Any]] = []
    for key in sorted(combos.keys()):
        item = dict(combos[key])
        item["platforms"] = sorted(item["platforms"])
        item["dates"] = sorted(item["dates"])
        item["date_count"] = len(item["dates"])
        results.append(item)
    return results


def export_bursts_geojson(
    path: str | Path,
    bursts: list[dict[str, Any]],
    *,
    aoi_wkt: str | None = None,
) -> Path:
    """Write AOI and unique burst footprints to a standard GeoJSON FeatureCollection."""
    features: list[dict[str, Any]] = []
    if aoi_wkt:
        from shapely import wkt as shapely_wkt
        from shapely.geometry import mapping

        features.append(
            {
                "type": "Feature",
                "properties": {"role": "aoi"},
                "geometry": mapping(shapely_wkt.loads(aoi_wkt)),
            }
        )
    for b in bursts:
        geom = b.get("geofootprint")
        if not geom:
            continue
        features.append(
            {
                "type": "Feature",
                "properties": {
                    "role": "burst",
                    "track": b.get("track"),
                    "direction": b.get("direction"),
                    "swath": b.get("swath"),
                    "burst_id": b.get("burst_id"),
                    "count": b.get("count"),
                    "platforms": b.get("platforms", []),
                    "coverage_pct": b.get("coverage_pct"),
                    "edge_margin_km": b.get("edge_margin_km"),
                    "date_count": b.get("date_count"),
                    "max_gap_days": b.get("max_gap_days"),
                    "rank": b.get("rank"),
                    "best": b.get("best"),
                },
                "geometry": geom,
            }
        )
    fc = {"type": "FeatureCollection", "features": features}
    return atomic_write_text(path, json.dumps(fc, indent=2) + "\n")


def generate_pairs(
    dates: list[str],
    max_baseline_days: int = 24,
    *,
    connections: int = 2,
) -> list[list[str]]:
    """Generate chronological SBAS InSAR pairs from sorted dates (``YYYY-MM-DD``).

    Connects each acquisition ``i`` to ``i + 1 .. i + connections`` whenever
    the temporal baseline is within ``max_baseline_days``.
    """
    if connections < 1:
        raise ValueError(f"connections must be >= 1, got {connections}")
    if max_baseline_days < 1:
        raise ValueError(f"max_baseline_days must be >= 1, got {max_baseline_days}")

    dt_dates = [datetime.strptime(d, "%Y-%m-%d") for d in dates]
    pairs: list[list[str]] = []
    n = len(dates)
    for i in range(n):
        for step in range(1, connections + 1):
            if i + step < n:
                delta = (dt_dates[i + step] - dt_dates[i]).days
                if delta <= max_baseline_days:
                    pairs.append([dates[i], dates[i + step]])
    return pairs


def split_pairs_into_groups(
    pairs: list[list[str]],
    max_pairs_per_job: int = DEFAULT_MAX_PAIRS_PER_JOB,
) -> list[list[list[str]]]:
    """Split ``pairs`` into job batches.

    Two rules hold in every batch:

    * no primary (first) date occurs twice, because some CDSE workflow
      branches reject jobs with a duplicate primary date;
    * at most ``max_pairs_per_job`` pairs.

    Pairs are taken in chronological order; each goes to the least-filled
    batch that satisfies both rules, so batch sizes stay as even as the
    primary-date rule allows. A new batch is opened only when no batch fits.
    """
    if max_pairs_per_job < 1:
        raise ValueError(f"max_pairs_per_job must be >= 1, got {max_pairs_per_job}")
    if not pairs:
        return []
    ordered = sorted((list(p) for p in pairs), key=lambda p: (p[0], p[1]))
    n_jobs = math.ceil(len(ordered) / max_pairs_per_job)
    groups: list[list[list[str]]] = [[] for _ in range(n_jobs)]
    for pair in ordered:
        fits = [
            g for g in groups
            if len(g) < max_pairs_per_job and all(p[0] != pair[0] for p in g)
        ]
        if fits:
            min(fits, key=len).append(pair)
        else:
            groups.append([pair])
    return [g for g in groups if g]


# --- user-supplied UDP parameters and batch-job options -------------------------------

# UDP parameters SkyInSAR computes itself; --udp-param cannot set them.
RESERVED_UDP_PARAMS = {
    "InSAR_pairs": "the pairs come from the acquisition dates "
    "(--max-temporal-baseline, --connections, --max-bridge-days)",
    "burst_id": "--burst-id",
    "sub_swath": "--sub-swath",
    "polarization": "--polarisation",
}
# UDP parameter -> (dedicated CLI flag, API keyword, default)
DEDICATED_UDP_PARAMS = {
    "n_rg_looks": ("--rlooks", "rlooks", 4),
    "n_az_looks": ("--alooks", "alooks", 1),
    "coherence_window_rg": ("--coh-window-rg", "coh_window_rg", 10),
    "coherence_window_az": ("--coh-window-az", "coh_window_az", 2),
}


def parse_assignments(items: Any, flag: str) -> dict[str, Any]:
    """``["NAME=VALUE", ...]`` (or a dict) to ``{NAME: value}``; values parse as JSON else str."""
    if not items:
        return {}
    if isinstance(items, dict):
        return {str(k): v for k, v in items.items()}
    out: dict[str, Any] = {}
    for item in items:
        name, sep, raw = str(item).partition("=")
        name = name.strip()
        if not sep or not name:
            raise coded("USAGE-INVALID", f"{flag} expects NAME=VALUE, got {item!r}.")
        if name in out:
            raise coded("USAGE-INVALID", f"{flag} {name} is given more than once.")
        try:
            out[name] = json.loads(raw)
        except ValueError:
            out[name] = raw
    return out


def _json_type_ok(value: Any, type_name: str) -> bool:
    if type_name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if type_name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return {
        "string": isinstance(value, str),
        "boolean": isinstance(value, bool),
        "array": isinstance(value, list),
        "object": isinstance(value, dict),
        "null": value is None,
    }.get(type_name, True)


def _schema_accepts(schema: Any, value: Any) -> bool:
    """Basic check of ``value`` against an openEO parameter schema (type and enum only)."""
    alternatives = schema if isinstance(schema, list) else [schema]
    for alt in alternatives:
        if not isinstance(alt, dict):
            return True
        types = alt.get("type")
        if types is not None:
            names = [types] if isinstance(types, str) else list(types)
            if not any(_json_type_ok(value, str(t)) for t in names):
                continue
        enum = alt.get("enum")
        if isinstance(enum, list) and value not in enum:
            continue
        return True
    return False


def validate_udp_params(
    params: dict[str, Any], udp_parameters: list[dict[str, Any]]
) -> None:
    """Check names and basic types of ``params`` against the UDP's parameter list."""
    known = {p["name"]: p for p in udp_parameters}
    for name, value in params.items():
        if name not in known:
            raise coded(
                "USAGE-INVALID",
                f"The process has no parameter {name!r}. "
                f"Accepted: {', '.join(sorted(known))}.",
            )
        schema = known[name].get("schema")
        if schema is not None and not _schema_accepts(schema, value):
            raise coded(
                "USAGE-INVALID",
                f"Parameter {name!r}: value {json.dumps(value)} does not match the process "
                f"schema {json.dumps(schema)}.",
            )


def bbox_extent(bbox: Any) -> dict[str, Any]:
    """openEO bounding-box object for ``[west, south, east, north]`` (EPSG:4326)."""
    west, south, east, north = (float(v) for v in bbox)
    return {"west": west, "south": south, "east": east, "north": north, "crs": "EPSG:4326"}


def request_udp_extra(request: dict[str, Any]) -> dict[str, Any]:
    """User-chosen UDP parameters of a manifest request (``--udp-param``, ``--udp-crop-aoi``)."""
    extra = dict(request.get("udp_params_user") or {})
    if request.get("udp_crop_aoi"):
        extra["spatial_extent"] = bbox_extent(request["bbox"])
    return extra


def build_udp_params(
    *,
    burst_id: int,
    polarisation: str,
    sub_swath: str,
    group_pairs: list[list[str]] | None,
    rlooks: int = 4,
    alooks: int = 1,
    coh_window_rg: int = 10,
    coh_window_az: int = 2,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The UDP arguments of one job: SkyInSAR's values, overridden by ``extra``.

    ``InSAR_pairs`` is left out when ``group_pairs`` is None (the per-job part).
    """
    params: dict[str, Any] = {
        "burst_id": int(burst_id),
        "polarization": str(polarisation).upper(),
        "sub_swath": str(sub_swath).upper(),
    }
    if group_pairs is not None:
        params["InSAR_pairs"] = [list(p) for p in group_pairs]
    params.update(
        {
            "coherence_window_rg": int(coh_window_rg),
            "coherence_window_az": int(coh_window_az),
            "n_rg_looks": int(rlooks),
            "n_az_looks": int(alooks),
        }
    )
    params.update(extra or {})
    return params


ACCEPTED_STATUSES = ("queued", "running", "finished")


SLOT_POLL_SECONDS = 120.0
"""Pause between two tries to start a job that was refused at the job limit. The server
repeats its dry run for every start request, so it is not asked more often."""


def shell_path(path: str | Path) -> str:
    """``path`` quoted, where needed, for a command shown to the user."""
    text = str(path)
    if os.name == "nt":
        return f'"{text}"' if re.search(r"[\s&()^;,]", text) else text
    return shlex.quote(text)


def _take_over(manifest_path: str | Path, jobs: list[dict[str, Any]]) -> None:
    """Bring into ``jobs`` what another process wrote to the manifest during a wait.

    ``skyinsar status`` records credit usage; callers hold references to the entries, so
    they are updated in place. Entries with an unknown job id are appended.
    """
    try:
        disk = load_manifest(manifest_path).get("jobs", [])
    except Exception as exc:  # noqa: BLE001 - the ids in memory must still be saved
        logger.warning("Could not re-read %s (%s).", manifest_path, exc)
        return
    known = {entry.get("job_id"): entry for entry in jobs}
    for other in disk:
        entry = known.get(other.get("job_id"))
        if entry is None:
            jobs.append(other)
            continue
        for key in ("costs", "usage", "usage_read_at"):
            if key in other:
                entry[key] = other[key]


class _Slots:
    """How one operation treats the job limit, and whether it has waited for a place."""

    def __init__(self, wait: bool = False, continue_with: str | None = None) -> None:
        self.wait = wait
        self.continue_with = continue_with
        self.waited = False

    def save(
        self, manifest_path: str | Path, jobs: list[dict[str, Any]], request: dict[str, Any]
    ) -> None:
        """:func:`save_manifest`, keeping what others wrote once this run has waited."""
        if self.waited:
            _take_over(manifest_path, jobs)
        save_manifest(manifest_path, jobs, request)

    def handler(
        self, title: str, record: Callable[[int], None] | None = None
    ) -> Callable[[int | None], bool]:
        """``on_limit`` of :func:`_start_job` for the job ``title``."""
        announced = False

        def _refused(limit: int | None) -> bool:
            nonlocal announced
            if limit is not None and record is not None:
                record(limit)
            if not self.wait:
                return False
            if announced:
                logger.info("Still no free place for %s.", title)
            else:
                announced = True
                safe = (
                    f" Ctrl+C is safe; continue later with {self.continue_with}."
                    if self.continue_with
                    else ""
                )
                logger.warning(
                    "The server's limit of jobs at the same time%s is reached; waiting to "
                    "start %s, trying every %.0f s.%s",
                    "" if limit is None else f" ({limit})",
                    title,
                    SLOT_POLL_SECONDS,
                    safe,
                )
            self.waited = True
            return True

        return _refused


def _note_job_limit(
    slots: _Slots,
    manifest_path: str | Path,
    jobs: list[dict[str, Any]],
    request: dict[str, Any],
    limit: int,
) -> None:
    """Remember in the manifest the limit that a refusal named; never raises."""
    try:
        request["job_limit"] = {
            "max_concurrent": limit,
            "seen": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        slots.save(manifest_path, jobs, request)
    except Exception as exc:  # noqa: BLE001 - must not hide the refusal
        logger.warning("Could not record the job limit in %s: %s", manifest_path, exc)


def _lock_dir() -> Path:
    """Folder of the lock files: the home directory, the same for a shell and a cron job.

    Not the temporary directory or the configurable cache directory, which can differ
    between two processes of one user (``TMPDIR``, ``SKYINSAR_CACHE_DIR``).
    """
    return Path.home() / ".cache" / "skyinsar" / "locks"


@contextmanager
def manifest_lock(path: str | Path) -> Iterator[None]:
    """Keep a second process from submitting the pairs of the same manifest.

    An exclusive, non-blocking OS lock on a file in :func:`_lock_dir`, released by
    the system when the process ends. Held elsewhere: ``MANIFEST-BUSY``. A lock that
    cannot be set up at all is skipped. The empty file is left in place, because removing
    it would let another process lock a second file of the same name. Not re-entrant.
    """
    key = os.path.normcase(str(Path(path).resolve()))
    name = f"skyinsar-{hashlib.sha256(os.fsencode(key)).hexdigest()[:24]}.lock"
    handle = None
    try:
        folder = _lock_dir()
        folder.mkdir(parents=True, exist_ok=True)
        handle = open(folder / name, "a+b")  # noqa: SIM115
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        busy = handle is not None and exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK)
        if handle is not None:
            handle.close()
            handle = None
        if busy:
            raise coded(
                "MANIFEST-BUSY",
                f"Another `skyinsar submit` is working on {path}; nothing was submitted.",
            ) from None
        logger.debug("No lock for %s (%s).", path, exc)
    except RuntimeError as exc:  # no home directory
        logger.debug("No lock for %s (%s).", path, exc)
    try:
        yield
    finally:
        if handle is not None:
            handle.close()  # closing releases the lock


def _start_job(
    job: Any,
    job_id: str,
    *,
    sleep: Callable[[float], None] | None = None,
    max_retries: int = 5,
    on_limit: Callable[[int | None], bool] | None = None,
) -> None:
    """``job.start()`` that never starts a job twice.

    After a transient error the outcome is unknown, so the status is read first: start is
    called again only while the job is still ``created``; ``queued``, ``running`` or
    ``finished`` means the first call was accepted. Otherwise the error is raised.

    A refusal at the job limit leaves the job ``created``. ``on_limit(limit)`` is told
    about it; if it returns True, the call is repeated every :data:`SLOT_POLL_SECONDS`
    (after a status read), else the refusal is raised.
    """
    sleep_fn = sleep or time.sleep
    attempt = 0  # transient errors since the last refusal
    while True:
        try:
            job.start()
            return
        except Exception as exc:
            refused = is_job_limit(exc)
            if refused:
                if on_limit is None or not on_limit(job_limit_value(exc)):
                    raise
                attempt = 0
                delay = SLOT_POLL_SECONDS
            else:
                retryable, retry_after = _is_retryable_error(exc)
                if not retryable:
                    raise
                delay = min(60.0, retry_after if retry_after is not None else 2.0 * 2**attempt)
                logger.warning(
                    "Transient error during job.start(%s) (%s); checking the job in %.1f s.",
                    job_id,
                    exc,
                    delay,
                )
            sleep_fn(delay)
            try:
                status = with_retry(
                    job.status, sleep=sleep_fn, operation=f"job.status({job_id})"
                )
            except Exception as status_exc:
                logger.warning("Could not read the status of %s: %s", job_id, status_exc)
                raise exc from None
            if status in ACCEPTED_STATUSES:
                return
            if status != "created":
                logger.warning("Job %s is %s; not started.", job_id, status)
                if refused:
                    raise coded(
                        "JOB-FAILED",
                        f"Job {job_id} is {status}; it ended while it waited for a free "
                        "place and was not started.",
                        hint="Send the remaining jobs with `skyinsar submit --resume "
                        "jobs.json`, then this one again with `skyinsar submit --retry "
                        "jobs.json`.",
                    ) from exc
                raise
            if not refused:
                if attempt >= max_retries:
                    raise
                attempt += 1


def submit_insar_job(
    connection: Any,
    track: int,
    direction: str,
    burst_id: int,
    sub_swath: str,
    group_pairs: list[list[str]],
    part_num: int,
    total_parts: int,
    *,
    polarisation: str = "VV",
    rlooks: int = 4,
    alooks: int = 1,
    coh_window_rg: int = 10,
    coh_window_az: int = 2,
    udp_params: dict[str, Any] | None = None,
    job_options: dict[str, Any] | None = None,
    process_id: str = OFFICIAL_PROCESS_ID,
    process_namespace: str | None = OFFICIAL_PROCESS_NAMESPACE,
    test_only: bool = False,
    start: bool = True,
    on_created: Callable[[dict[str, Any]], None] | None = None,
    sleep: Callable[[float], None] | None = None,
    wait_for_slot: bool = False,
    slots: _Slots | None = None,
    record_limit: Callable[[int], None] | None = None,
) -> dict[str, Any]:
    """Create a single openEO InSAR batch job and optionally start it (two-phase safe).

    When ``on_created`` is supplied, it is called immediately after ``create_job``
    with ``started=False`` so callers can atomically persist the job ID before
    calling ``job.start()``.

    ``udp_params`` are extra UDP arguments that override SkyInSAR's own values;
    ``job_options`` go to ``create_job(job_options=...)``.

    ``wait_for_slot`` waits instead of failing when the server's job limit is reached;
    ``slots`` (which then decides) and ``record_limit`` are used by callers that keep a
    manifest.
    """
    params = build_udp_params(
        burst_id=burst_id,
        polarisation=polarisation,
        sub_swath=sub_swath,
        group_pairs=group_pairs,
        rlooks=rlooks,
        alooks=alooks,
        coh_window_rg=coh_window_rg,
        coh_window_az=coh_window_az,
        extra=udp_params,
    )

    job_title = f"InSAR_T{track}_{direction}_MintPy_Part{part_num}"
    if test_only:
        job_title += "_TEST"

    logger.info("Calling process %s for Part %d/%d...", process_id, part_num, total_parts)
    cube = connection.datacube_from_process(
        process_id,
        namespace=process_namespace,
        **params,
    )
    logger.info("Creating batch job: '%s'...", job_title)
    create_kwargs: dict[str, Any] = {"title": job_title}
    if job_options:
        create_kwargs["job_options"] = dict(job_options)
    try:
        job = with_retry(
            lambda: cube.create_job(**create_kwargs),
            sleep=sleep,
            operation=f"create_job({job_title})",
            idempotent=False,
        )
    except Exception as exc:
        if _extract_http_error_info(exc)[0] is None and _is_retryable_error(exc)[0]:
            logger.warning(
                "The answer to create_job(%s) was lost; the job may exist on the server "
                "without being started or recorded here. Check the openEO web editor.",
                job_title,
            )
        raise
    logger.info("Created Job ID: %s", job.job_id)

    record: dict[str, Any] = {
        "job_id": job.job_id,
        "track": int(track),
        "direction": direction,
        "burst_id": int(burst_id),
        "sub_swath": str(sub_swath).upper(),
        "polarization": str(polarisation).upper(),
        "pairs": [list(p) for p in group_pairs],
        "pairs_count": len(group_pairs),
        "title": job_title,
        "part": part_num,
        "total_parts": total_parts,
        "process_id": process_id,
        "process_namespace": process_namespace,
        "n_rg_looks": params["n_rg_looks"],
        "n_az_looks": params["n_az_looks"],
        "coherence_window_rg": params["coherence_window_rg"],
        "coherence_window_az": params["coherence_window_az"],
        "udp_params_effective": {k: v for k, v in params.items() if k != "InSAR_pairs"},
        "started": False,
    }
    if job_options:
        record["job_options"] = dict(job_options)
    if on_created is not None:
        on_created(record)

    if start:
        on_limit = (slots or _Slots(wait_for_slot)).handler(job_title, record_limit)
        _start_job(job, job.job_id, sleep=sleep, on_limit=on_limit)
        record["started"] = True
        logger.info("Started Job ID: %s", job.job_id)

    return record


def _process_provenance(request: dict[str, Any]) -> dict[str, Any]:
    """``process_provenance`` block for the namespace of ``request`` (see provenance.py)."""
    from skyinsar.provenance import collect_process_provenance

    process_id = str(request.get("process_id", OFFICIAL_PROCESS_ID))
    namespace = request.get("process_namespace", OFFICIAL_PROCESS_NAMESPACE)
    try:
        return collect_process_provenance(process_id, namespace)
    except Exception as exc:  # noqa: BLE001 - provenance must never block a submission
        logger.warning("Process provenance could not be recorded: %s", exc)
        return {
            "process_id": process_id,
            "namespace": namespace,
            "udp_sha256": None,
            "udp_fetch_reason": f"{type(exc).__name__}: {exc}"[:200],
        }


def submit_job_groups(
    connection: Any,
    groups: list[list[list[str]]],
    *,
    manifest_path: str | Path,
    request: dict[str, Any],
    existing_jobs: list[dict[str, Any]] | None = None,
    start: bool = True,
    start_delay: float = DEFAULT_START_DELAY,
    sleep: Callable[[float], None] | None = None,
    retry_of: str | None = None,
    extra_fields: Callable[[list[list[str]]], dict[str, Any]] | None = None,
    wait_for_slot: bool = False,
    slots: _Slots | None = None,
) -> list[dict[str, Any]]:
    """Submit a sequence of pair groups with atomic ``started: false -> true`` saves.

    ``extra_fields(group)`` may return additional manifest fields for the job created
    for ``group``; they are written together with the job id.

    ``wait_for_slot`` waits for a free place when the server's job limit is reached
    instead of raising; ``slots`` shares that state with a calling operation.
    """
    sleep_fn = sleep or time.sleep
    jobs = list(existing_jobs) if existing_jobs is not None else []
    if slots is None:
        command = f"`skyinsar submit --resume {shell_path(manifest_path)}`"
        slots = _Slots(wait_for_slot, command)
    new_records: list[dict[str, Any]] = []
    # Provenance of the (moving) process definition at submission time; never fatal.
    provenance = _process_provenance(request)
    request["process_provenance"] = provenance
    start_part = len(jobs) + 1
    total_parts = len(jobs) + len(groups)

    for offset, group in enumerate(groups):
        part_num = start_part + offset
        if slots.waited:
            # hours may have passed: leave out pairs that a run on another computer, which
            # the lock does not reach, has submitted meanwhile
            _take_over(manifest_path, jobs)
            held = {
                (p[0], p[1])
                for j in jobs
                if not j.get("superseded_by") and j.get("job_id") != retry_of
                for p in j.get("pairs", [])
            }
            group = [p for p in group if (p[0], p[1]) not in held]
            if not group:
                continue

        def _persist_created(rec: dict[str, Any], group: list[list[str]] = group) -> None:
            if retry_of is not None:
                rec["retry_of"] = retry_of
            if extra_fields is not None:
                rec.update(extra_fields(group))
            rec["process_provenance"] = provenance
            jobs.append(rec)
            slots.save(manifest_path, jobs, request)

        rec = submit_insar_job(
            connection,
            track=int(request["track"]),
            direction=str(request.get("direction", "unknown")),
            burst_id=int(request["burst_id"]),
            sub_swath=str(request["sub_swath"]),
            group_pairs=group,
            part_num=part_num,
            total_parts=total_parts,
            polarisation=str(request.get("polarisation", "VV")),
            rlooks=int(request.get("rlooks", 4)),
            alooks=int(request.get("alooks", 1)),
            coh_window_rg=int(request.get("coh_window_rg", 10)),
            coh_window_az=int(request.get("coh_window_az", 2)),
            udp_params=request_udp_extra(request),
            job_options=request.get("job_options") or None,
            process_id=str(request.get("process_id", OFFICIAL_PROCESS_ID)),
            process_namespace=request.get("process_namespace", OFFICIAL_PROCESS_NAMESPACE),
            start=start,
            on_created=_persist_created,
            sleep=sleep_fn,
            slots=slots,
            record_limit=lambda n: _note_job_limit(slots, manifest_path, jobs, request, n),
        )
        # Update manifest with started=True after job.start() succeeds
        slots.save(manifest_path, jobs, request)
        new_records.append(rec)

        if start and start_delay > 0 and offset + 1 < len(groups):
            sleep_fn(start_delay)

    return new_records


def active_jobs(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """Return job entries from ``manifest`` that have not been superseded by a retry."""
    return [j for j in manifest.get("jobs", []) if not j.get("superseded_by")]


def resume_jobs(
    connection: Any,
    manifest_path: str | Path,
    *,
    start: bool = True,
    start_delay: float = DEFAULT_START_DELAY,
    max_pairs_per_job: int | None = None,
    sleep: Callable[[float], None] | None = None,
    wait_for_slot: bool = False,
) -> dict[str, Any]:
    """Resume an incomplete ``jobs.json`` manifest.

    1. Reads the status of every active job recorded with ``started: false`` and starts
       those that are ``created``. ``queued``, ``running`` and ``finished`` ones are only
       marked started (``already_started``); ``error`` and ``canceled`` ones are left to
       ``--retry`` (``not_started``).
    2. Submits any remaining pairs from ``request["pairs"]`` not yet assigned
       to an active job, using atomic ``started: false -> true`` checkpoints.

    ``wait_for_slot`` waits for a free place when the server's job limit is reached.
    """
    sleep_fn = sleep or time.sleep
    manifest = load_manifest(manifest_path)
    request = manifest.get("request", {})
    jobs = manifest.get("jobs", [])
    slots = _Slots(wait_for_slot, f"`skyinsar submit --resume {shell_path(manifest_path)}`")

    started_existing: list[str] = []
    already_started: list[str] = []
    not_started: list[str] = []
    unstarted = [j for j in jobs if not j.get("superseded_by") and not j.get("started")]
    if start:
        for idx, entry in enumerate(unstarted):
            jid = entry["job_id"]
            status = with_retry(
                lambda j=jid: connection.job(j).status(),
                sleep=sleep_fn,
                operation=f"job.status({jid})",
            )
            if status in ACCEPTED_STATUSES:
                already_started.append(jid)
            elif status == "created":
                on_limit = slots.handler(
                    str(entry.get("title") or jid),
                    lambda n: _note_job_limit(slots, manifest_path, jobs, request, n),
                )
                _start_job(connection.job(jid), jid, sleep=sleep_fn, on_limit=on_limit)
                started_existing.append(jid)
            else:
                logger.warning("Job %s is %s; not started.", jid, status)
                not_started.append(jid)
                continue
            entry["started"] = True
            slots.save(manifest_path, jobs, request)
            if status == "created" and start_delay > 0 and idx + 1 < len(unstarted):
                sleep_fn(start_delay)

    covered = {
        (p[0], p[1])
        for entry in jobs
        if not entry.get("superseded_by")
        for p in entry.get("pairs", [])
    }
    remaining_pairs = [
        list(p) for p in request.get("pairs", []) if (p[0], p[1]) not in covered
    ]

    created_new: list[dict[str, Any]] = []
    if remaining_pairs:
        eff_max = int(
            max_pairs_per_job
            or request.get("max_pairs_per_job")
            or DEFAULT_MAX_PAIRS_PER_JOB
        )
        groups = split_pairs_into_groups(remaining_pairs, max_pairs_per_job=eff_max)
        if start and started_existing and start_delay > 0:
            sleep_fn(start_delay)
        created_new = submit_job_groups(
            connection,
            groups,
            manifest_path=manifest_path,
            request=request,
            existing_jobs=jobs,
            start=start,
            start_delay=start_delay,
            sleep=sleep_fn,
            slots=slots,
        )

    return {
        "manifest_path": str(manifest_path),
        "started_existing": started_existing,
        "already_started": already_started,
        "not_started": not_started,
        "created_new": [r["job_id"] for r in created_new],
        "manifest": load_manifest(manifest_path),
    }


def retry_chunk_groups(pairs: list[list[str]]) -> tuple[int, list[list[list[str]]]]:
    """Split the pairs of a failed job into smaller groups; returns ``(chunk_size, groups)``."""
    chunk_size = 1 if len(pairs) <= 1 else min(5, max(2, len(pairs) // 2))
    return chunk_size, split_pairs_into_groups(pairs, max_pairs_per_job=chunk_size)


def uncovered_pairs(
    entry: dict[str, Any], jobs: list[dict[str, Any]]
) -> tuple[list[list[str]], list[str]]:
    """Pairs of ``entry`` that no other active job holds, and the ids of the jobs holding some.

    A partly failed retry leaves the old entry active next to the replacements that were
    created; only the returned pairs may be submitted again.
    """
    own = [list(p) for p in entry.get("pairs", [])]
    wanted = {(p[0], p[1]) for p in own}
    held: set[tuple[str, str]] = set()
    holders: list[str] = []
    for other in jobs:
        if other is entry or other.get("superseded_by"):
            continue
        shared = wanted & {(p[0], p[1]) for p in other.get("pairs", [])}
        if shared:
            held |= shared
            holders.append(other["job_id"])
    return [p for p in own if (p[0], p[1]) not in held], holders


def retry_failed_jobs(
    connection: Any,
    manifest_path: str | Path,
    *,
    start: bool = True,
    start_delay: float = DEFAULT_START_DELAY,
    sleep: Callable[[float], None] | None = None,
    only: list[str] | None = None,
    auto: dict[str, Any] | None = None,
    wait_for_slot: bool = False,
) -> dict[str, Any]:
    """Re-submit failed or canceled jobs with smaller pair chunks and mark ``superseded_by``.

    Failed jobs with ``N`` pairs are split using ``max(2, N // 2)`` capped at 5
    (or 1 when ``N == 1``). Old job entries are preserved in ``jobs.json`` and
    tagged with ``superseded_by: [new_job_ids...]`` via atomic writes. Pairs that another
    active job already holds (left by an earlier, partly failed retry) are not submitted
    again; that job is listed in ``superseded_by`` too.

    ``only`` limits the retry to these job ids. ``auto`` marks an automatic retry
    (see :func:`wait_and_retry_jobs`): ``{"attempt": n, "reason": str,
    "cost_per_pair": float | None}``; the replacements then carry ``auto_retry``,
    ``retry_attempt``, ``retry_reason``, ``retry_at`` and ``retry_cost_estimate``.
    ``wait_for_slot`` waits for a free place when the server's job limit is reached.
    """
    sleep_fn = sleep or time.sleep
    manifest = load_manifest(manifest_path)
    request = manifest.get("request", {})
    jobs = manifest.get("jobs", [])
    quoted = shell_path(manifest_path)
    slots = _Slots(
        wait_for_slot,
        f"`skyinsar submit --resume {quoted}`, then `skyinsar submit --retry {quoted}`",
    )

    retried: list[dict[str, Any]] = []
    new_jobs_all: list[dict[str, Any]] = []

    for entry in list(jobs):
        if entry.get("superseded_by"):
            continue
        jid = entry["job_id"]
        if only is not None and jid not in only:
            continue
        status = with_retry(
            lambda j=jid: connection.job(j).status(),
            sleep=sleep_fn,
            operation=f"job.status({jid})",
        )
        if status not in FAILED_STATUSES:
            continue

        if not entry.get("pairs"):
            continue
        # recomputed for every entry: the loop itself adds and supersedes jobs
        failed_pairs, holders = uncovered_pairs(entry, jobs)
        chunk_size, sub_groups = retry_chunk_groups(failed_pairs) if failed_pairs else (0, [])
        stamp = datetime.now().astimezone().isoformat(timespec="seconds")

        def _auto_fields(group: list[list[str]]) -> dict[str, Any]:
            if auto is None:
                return {}
            fields: dict[str, Any] = {
                "auto_retry": True,
                "retry_attempt": int(auto["attempt"]),
                "retry_reason": str(auto["reason"]),
                "retry_at": stamp,
            }
            if auto.get("cost_per_pair") is not None:
                fields["retry_cost_estimate"] = float(auto["cost_per_pair"]) * len(group)
            return fields

        # Build job-level request defaults falling back to entry fields
        job_req = dict(request)
        for key in (
            "track",
            "direction",
            "burst_id",
            "sub_swath",
            "process_id",
            "process_namespace",
        ):
            if key not in job_req and key in entry:
                job_req[key] = entry[key]
        if "polarisation" not in job_req and "polarization" in entry:
            job_req["polarisation"] = entry["polarization"]

        try:
            replacements = [] if not sub_groups else submit_job_groups(
                connection,
                sub_groups,
                manifest_path=manifest_path,
                request=job_req,
                existing_jobs=jobs,
                start=start,
                start_delay=start_delay,
                sleep=sleep_fn,
                retry_of=jid,
                extra_fields=_auto_fields,
                slots=slots,
            )
        finally:
            if "job_limit" in job_req:
                request["job_limit"] = job_req["job_limit"]
        if auto is not None:
            entry["failure_reason"] = str(auto["reason"])
        # Keep original request object in manifest while syncing updated jobs list
        jobs.extend(replacements)
        replacement_ids = [r["job_id"] for r in replacements]
        entry["superseded_by"] = [*holders, *replacement_ids]
        slots.save(manifest_path, jobs, request)

        retried.append(
            {
                "failed_job_id": jid,
                "previous_status": status,
                "chunk_size": chunk_size,
                "superseded_by": entry["superseded_by"],
            }
        )
        new_jobs_all.extend(replacements)

    return {
        "manifest_path": str(manifest_path),
        "retried": retried,
        "new_jobs": [r["job_id"] for r in new_jobs_all],
        "manifest": load_manifest(manifest_path),
    }


DEFAULT_MAX_AUTO_RETRIES = 1
AUTO_RETRY_CREDIT_FRACTION = 0.25

# (pattern, retryable, label). Checked in order; the first match wins, so the causes
# that a retry cannot fix come first.
_FAILURE_CAUSES: tuple[tuple[re.Pattern[str], bool, str], ...] = tuple(
    (re.compile(pattern, re.IGNORECASE), retryable, label)
    for pattern, retryable, label in (
        (
            r"insufficient (?:credits?|funds|balance)|not enough credits?|out of credits?"
            r"|payment required|\bHTTP\s*402\b|\b402\s+payment",
            False,
            "insufficient credits",
        ),
        (
            r"\b(?:HTTP|status(?: code)?|error)\s*:?\s*(?:401|403)\b|\b(?:401|403)\s+"
            r"(?:client error|unauthori[sz]ed|forbidden)|unauthori[sz]ed|forbidden"
            r"|authentication (?:failed|required)",
            False,
            "authentication or authorization problem",
        ),
        (
            r"ProcessParameterInvalid|ProcessParameterRequired|ProcessGraphInvalid"
            r"|ProcessGraphMissing|ProcessUnsupported|NamespaceInvalid|ProcessNotFound"
            r"|process\b.{0,60}\bnot found|invalid process parameter",
            False,
            "invalid process parameters",
        ),
        (r"No space left on device", True, "No space left on device"),
        (r"RemoteProcessFailure", True, "RemoteProcessFailure"),
        (
            r"canceling outstanding futures|queued exception|timed? ?out",
            True,
            "canceled by the backend after a timeout",
        ),
    )
)


def classify_job_failure(
    connection: Any,
    job_id: str,
    *,
    sleep: Callable[[float], None] | None = None,
) -> tuple[bool, str]:
    """Decide from the error-level job logs whether a failed job is worth re-submitting.

    Returns ``(retryable, reason)``. Credit shortage, authentication or authorization
    failures and invalid process parameters are never retryable; known transient
    server-side causes and unknown causes are. ``reason`` is a short phrase for display.
    """
    retryable, reason, _ = _diagnose_job(connection, job_id, sleep=sleep)
    return retryable, reason


def _diagnose_job(
    connection: Any,
    job_id: str,
    *,
    sleep: Callable[[float], None] | None = None,
) -> tuple[bool, str, bool]:
    """:func:`classify_job_failure` plus whether the logs matched a known cause."""
    try:
        raw = with_retry(
            lambda: connection.job(job_id).logs(),
            sleep=sleep or time.sleep,
            operation=f"job.logs({job_id})",
        )
        logs = _normalize_logs(raw)
    except Exception as exc:
        logger.debug("Logs of %s unavailable (%s).", job_id, exc)
        logs = []
    messages = [
        m["message"] for m in logs if m["level"].strip().lower() in ("error", "critical")
    ]
    text = "\n".join(messages)
    for pattern, retryable, label in _FAILURE_CAUSES:
        if pattern.search(text):
            return retryable, label, True
    last = next((m.strip() for m in reversed(messages) if m.strip()), "")
    if not last:
        return True, "unknown cause", False
    last = " ".join(last.split())
    return True, last if len(last) <= 70 else last[:67] + "...", False


def auto_retry_allowed(
    manifest: dict[str, Any],
    statuses: dict[str, str],
    n_pairs: int,
) -> tuple[bool, float | None, str]:
    """Apply the credit cap to one automatic retry of ``n_pairs`` pairs.

    The cost is estimated as credits per pair of the finished jobs that reported costs
    times ``n_pairs``. The retry is refused when the cumulative estimate of all automatic
    retries of this manifest would exceed :data:`AUTO_RETRY_CREDIT_FRACTION` of the cost of
    the original submission (the larger of the credits reported so far and the same rate
    applied to all pairs of the request). Without credit data the retry is allowed.

    Returns ``(allowed, cost_per_pair, note)``.
    """
    jobs = manifest.get("jobs", [])
    done_credits = 0.0
    done_pairs = 0
    for entry in jobs:
        cost = _numeric_costs(entry.get("costs"))
        n = entry.get("pairs_count", len(entry.get("pairs", [])))
        if statuses.get(entry.get("job_id")) != "finished" or cost is None:
            continue
        if isinstance(n, int) and n > 0:
            done_credits += cost
            done_pairs += n
    if done_pairs == 0:
        return True, None, "no credit data yet"
    per_pair = done_credits / done_pairs
    estimate = per_pair * n_pairs

    request_pairs = manifest.get("request", {}).get("pairs")
    if isinstance(request_pairs, list) and request_pairs:
        original_pairs = len(request_pairs)
    else:
        original_pairs = sum(
            int(e.get("pairs_count", len(e.get("pairs", []))) or 0)
            for e in jobs
            if not e.get("retry_of")
        )
    reported = sum(
        c
        for c in (_numeric_costs(e.get("costs")) for e in jobs if not e.get("auto_retry"))
        if c is not None
    )
    baseline = max(per_pair * original_pairs, reported)
    spent = sum(
        c
        for c in (_numeric_costs(e.get("retry_cost_estimate")) for e in jobs)
        if c is not None
    )
    limit = AUTO_RETRY_CREDIT_FRACTION * baseline
    if spent + estimate > limit:
        return (
            False,
            per_pair,
            f"estimated retry cost {spent + estimate:g} credits exceeds "
            f"{AUTO_RETRY_CREDIT_FRACTION:.0%} of the submission ({limit:g})",
        )
    return True, per_pair, "within the credit cap"


def _job_label(entry: dict[str, Any]) -> str:
    part = entry.get("part")
    return f"Part{part}" if part is not None else str(entry.get("job_id"))


def wait_and_retry_jobs(
    connection: Any,
    manifest_path: str | Path,
    *,
    max_retries: int = DEFAULT_MAX_AUTO_RETRIES,
    poll_seconds: float = 60.0,
    timeout_seconds: float | None = None,
    sleep: Callable[[float], None] | None = None,
    on_poll: Callable[[JobProgress], None] | None = None,
    clock: Callable[[], float] | None = None,
    notify: Callable[[str], None] | None = None,
    start_delay: float = DEFAULT_START_DELAY,
) -> dict[str, Any]:
    """Wait for the active jobs of a manifest and re-submit server-side failures once.

    A job that ends in ``error``, or in ``canceled`` with a recognised backend cause in its
    error log (timeout, no space left, remote process failure), is re-submitted with
    :func:`retry_failed_jobs` (smaller chunks, ``superseded_by`` on the old entry) when
    all hold: its lineage used fewer than ``max_retries`` automatic attempts
    (``retry_attempt`` in the manifest, so the limit survives restarts), the cause is not
    clearly permanent (:func:`classify_job_failure`) and the credit cap allows it
    (:func:`auto_retry_allowed`). The replacements are then waited for as well. Nothing
    is ever asked of the user; one line per decision goes to ``notify``.

    Returns ``{"statuses": {job_id: status} for the final active jobs, "retries": [...]}``.
    """
    sleep_fn = sleep or time.sleep
    say = notify or (lambda message: logger.warning("%s", message))
    clock_fn = clock or time.monotonic
    started = clock_fn()

    def _remaining() -> float | None:
        if timeout_seconds is None:
            return None
        return max(0.0, timeout_seconds - (clock_fn() - started))

    manifest = load_manifest(manifest_path)
    ids = [j["job_id"] for j in active_jobs(manifest)]
    unstarted = unstarted_ids(manifest)
    statuses = wait_for_jobs(
        connection,
        ids,
        poll_seconds=poll_seconds,
        timeout_seconds=_remaining(),
        sleep=sleep_fn,
        on_poll=on_poll,
        clock=clock_fn,
        started=started,
        unstarted=unstarted,
    )
    note = _unstarted_note(statuses, unstarted, manifest_path)
    if note:
        say(note)
    retries: list[dict[str, Any]] = []
    declined: set[str] = set()

    while max_retries > 0:
        failed = [
            jid
            for jid, st in statuses.items()
            if st in FAILED_STATUSES and jid not in declined
        ]
        if not failed:
            break
        manifest = load_manifest(manifest_path)
        by_id = {e["job_id"]: e for e in manifest.get("jobs", [])}
        finished = [jid for jid, st in statuses.items() if st == "finished"]
        if finished:
            collect_job_usage(connection, manifest_path, finished, sleep=sleep_fn)
            manifest = load_manifest(manifest_path)
            by_id = {e["job_id"]: e for e in manifest.get("jobs", [])}

        new_ids: list[str] = []
        for jid in failed:
            declined.add(jid)
            entry = by_id.get(jid)
            if entry is None or not entry.get("pairs"):
                continue
            label = _job_label(entry)
            remaining_pairs, _ = uncovered_pairs(entry, manifest.get("jobs", []))
            if not remaining_pairs:  # nothing to submit, only the old entry to close
                try:
                    with manifest_lock(manifest_path):
                        retry_failed_jobs(
                            connection, manifest_path, sleep=sleep_fn, only=[jid]
                        )
                except SkyInsarError as exc:
                    if exc.code != "MANIFEST-BUSY":
                        raise
                    continue  # the other process is working on it
                statuses.pop(jid, None)
                continue
            attempt = int(entry.get("retry_attempt") or 0)
            if attempt >= max_retries:
                continue
            retryable, reason, known = _diagnose_job(connection, jid, sleep=sleep_fn)
            # A user may have canceled the job on purpose: only a recognised backend
            # cause justifies sending a canceled job again.
            if statuses.get(jid) == "canceled" and not (known and retryable):
                say(
                    f"Job {label} was canceled; not re-submitted. Use `skyinsar submit "
                    f"--retry {shell_path(manifest_path)}` to send it again."
                )
                continue
            if not retryable:
                say(f"Job {label} failed on the server ({reason}); not re-submitted.")
                continue
            n_pairs = len(remaining_pairs)
            allowed, per_pair, note = auto_retry_allowed(manifest, statuses, n_pairs)
            if not allowed:
                say(
                    f"Job {label} failed on the server ({reason}); not re-submitted "
                    f"automatically: {note}."
                )
                continue
            _, groups = retry_chunk_groups(remaining_pairs)
            say(
                f"Job {label} failed on the server ({reason}); re-submitting its "
                f"{_plural(n_pairs, 'pair')} as {_plural(len(groups), 'smaller job')} "
                f"(automatic retry {attempt + 1} of {max_retries})."
            )
            try:
                with manifest_lock(manifest_path):
                    res = retry_failed_jobs(
                        connection,
                        manifest_path,
                        start_delay=start_delay,
                        sleep=sleep_fn,
                        only=[jid],
                        auto={
                            "attempt": attempt + 1,
                            "reason": reason,
                            "cost_per_pair": per_pair,
                        },
                    )
            except Exception as exc:
                say(f"Job {label}: the automatic retry could not be submitted ({exc}).")
                # wait for the replacements that were created before the failure; their
                # estimated cost counts against the cap of the next retry
                manifest = load_manifest(manifest_path)
                by_id = {e["job_id"]: e for e in manifest.get("jobs", [])}
                new_ids.extend(
                    e["job_id"]
                    for e in active_jobs(manifest)
                    if e.get("retry_of") == jid and e["job_id"] not in statuses
                )
                continue
            for item in res["retried"]:
                retries.append({**item, "reason": reason, "attempt": attempt + 1})
                statuses.pop(item["failed_job_id"], None)
            new_ids.extend(res["new_jobs"])
            manifest = load_manifest(manifest_path)
            by_id = {e["job_id"]: e for e in manifest.get("jobs", [])}

        if not new_ids:
            break
        remaining = _remaining()
        if remaining is not None and remaining <= 0:
            statuses.update({jid: "queued" for jid in new_ids})
            break
        prior = {jid: st for jid, st in statuses.items() if st in TERMINAL_STATUSES}
        total = len(statuses) + len(new_ids)

        def _merged(p: JobProgress, prior: dict[str, str] = prior, total: int = total) -> None:
            counts = dict(p.counts)
            for st in prior.values():
                counts[st] = counts.get(st, 0) + 1
            assert on_poll is not None
            on_poll(JobProgress(counts, len(prior) + p.done, total, p.elapsed))

        statuses.update(
            wait_for_jobs(
                connection,
                new_ids,
                poll_seconds=poll_seconds,
                timeout_seconds=remaining,
                sleep=sleep_fn,
                on_poll=_merged if on_poll else None,
                clock=clock_fn,
                started=started,
                unstarted=unstarted_ids(load_manifest(manifest_path)),
            )
        )
        note = _unstarted_note(
            statuses, unstarted_ids(load_manifest(manifest_path)) & set(new_ids), manifest_path
        )
        if note:
            say(note)
    return {"statuses": statuses, "retries": retries}


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def bbox_to_wkt(west: float, south: float, east: float, north: float) -> str:
    """Return a WKT polygon for a longitude/latitude bounding box."""
    if west >= east or south >= north:
        raise ValueError("Bounding box must satisfy west < east and south < north.")
    return (
        f"POLYGON(({west} {south},{east} {south},{east} {north},"
        f"{west} {north},{west} {south}))"
    )


def save_manifest(path: str | Path, jobs: list[dict[str, Any]], request: dict[str, Any]) -> Path:
    """Atomically write the submitted jobs and the request that produced them to JSON."""
    payload = json.dumps({"request": request, "jobs": jobs}, indent=2) + "\n"
    return atomic_write_text(path, payload)


def load_manifest(path: str | Path, *, require_job_ids: bool = True) -> dict[str, Any]:
    """Read a job manifest written by :func:`save_manifest`.

    ``require_job_ids=False`` is for manifests read only for their pair counts and costs.
    """
    try:
        with open(path, encoding="utf-8-sig") as f:  # Windows editors may add a BOM
            doc = json.load(f)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise coded("MANIFEST-INVALID", f"Manifest {path} is not valid JSON: {exc}") from exc
    if not isinstance(doc, dict):
        raise coded(
            "MANIFEST-INVALID", f"Manifest {path} must hold a JSON object with a 'jobs' list."
        )
    jobs = doc.get("jobs", [])
    if not isinstance(jobs, list):
        raise coded("MANIFEST-INVALID", f"Manifest {path}: 'jobs' must be a list.")
    for number, entry in enumerate(jobs, start=1):
        job_id = entry.get("job_id") if isinstance(entry, dict) else None
        if not isinstance(entry, dict) or (
            require_job_ids and (not isinstance(job_id, str) or not job_id)
        ):
            raise coded("MANIFEST-INVALID", f"Manifest {path}: jobs entry {number} has no job_id.")
    return doc


JOB_LISTING_LIMIT = 500
"""``limit`` passed to ``connection.list_jobs``; one request covers all pending jobs."""

_COUNT_KEYS = ("queued", "created", "running", "finished", "error", "canceled")


@dataclass(frozen=True)
class JobProgress:
    """State counts after one polling round (display only).

    ``counts`` maps each state (``queued``, ``created``, ``running``, ``finished``,
    ``error``, ``canceled``, plus any other state the server reports) to a number of jobs;
    ``done`` is the number of jobs in a terminal state, ``total`` all jobs waited for and
    ``elapsed`` the seconds since waiting started.
    """

    counts: dict[str, int]
    done: int
    total: int
    elapsed: float

    @property
    def pending(self) -> int:
        return self.total - self.done


def _state_counts(statuses: dict[str, str], job_ids: list[str]) -> dict[str, int]:
    counts = dict.fromkeys(_COUNT_KEYS, 0)
    for jid in job_ids:
        st = statuses.get(jid)
        if st is not None:
            counts[st] = counts.get(st, 0) + 1
    return counts


def _poll_round(
    connection: Any,
    pending: list[str],
    statuses: dict[str, str],
    sleep_fn: Callable[[float], None],
) -> None:
    """Fill ``statuses`` for ``pending``: one ``list_jobs`` request, per-job fallback."""
    seen: set[str] = set()
    listing = getattr(connection, "list_jobs", None)
    if listing is not None:
        wanted = set(pending)
        rows = with_retry(
            lambda: listing(limit=JOB_LISTING_LIMIT),
            sleep=sleep_fn,
            operation="list_jobs",
        )
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            jid = row.get("id")
            if jid in wanted and row.get("status"):
                statuses[jid] = row["status"]
                seen.add(jid)
    for jid in pending:
        if jid not in seen:
            statuses[jid] = with_retry(
                lambda j=jid: connection.job(j).status(),
                sleep=sleep_fn,
                operation=f"job.status({jid})",
            )


def wait_for_jobs(
    connection: Any,
    job_ids: list[str],
    poll_seconds: float = 60.0,
    timeout_seconds: float | None = None,
    sleep: Callable[[float], None] | None = None,
    on_poll: Callable[[JobProgress], None] | None = None,
    clock: Callable[[], float] | None = None,
    started: float | None = None,
    unstarted: set[str] | None = None,
) -> dict[str, str]:
    """Poll batch jobs until each is finished, failed, or canceled.

    Each round is one ``connection.list_jobs`` request (statuses of all pending jobs at
    once); ids the listing does not contain are asked individually. Requests are retried
    with backoff on HTTP 429/5xx and network errors (:func:`with_retry`). If a round still
    fails with such a transient error, a warning is logged and waiting continues after
    the normal poll interval (``timeout_seconds`` still applies); other errors
    (authentication, 404) raise.

    ``on_poll(JobProgress)`` is called after every successful round (display only).
    ``clock`` and ``started`` (monotonic seconds) set the elapsed time it reports.
    ``unstarted`` are job ids that were never started (:func:`unstarted_ids`); one that
    the server still reports as ``created`` would never end and is not waited for.
    """
    sleep_fn = sleep or time.sleep
    clock_fn = clock or time.monotonic
    t0 = clock_fn() if started is None else started
    pending = list(job_ids)
    statuses: dict[str, str] = {}
    waited = 0.0
    while pending:
        try:
            _poll_round(connection, pending, statuses, sleep_fn)
        except Exception as exc:
            if not _is_retryable_error(exc)[0]:
                raise
            logger.warning(
                "Could not read job status (%s); will try again in %.0f s.", exc, poll_seconds
            )
        else:
            for jid in list(pending):
                if jid in (unstarted or ()) and statuses.get(jid) == "created":
                    pending.remove(jid)
                elif statuses.get(jid) in TERMINAL_STATUSES:
                    logger.info("Job %s: %s", jid, statuses[jid])
                    pending.remove(jid)
            if on_poll is not None:
                on_poll(
                    JobProgress(
                        counts=_state_counts(statuses, job_ids),
                        done=len(job_ids) - len(pending),
                        total=len(job_ids),
                        elapsed=clock_fn() - t0,
                    )
                )
            if not pending:
                break
        if timeout_seconds is not None and waited >= timeout_seconds:
            logger.warning(
                "Stopped waiting after %.0f s; %d job(s) pending.", waited, len(pending)
            )
            break
        sleep_fn(poll_seconds)
        waited += poll_seconds
    return statuses


def unstarted_ids(manifest: dict[str, Any]) -> set[str]:
    """Active jobs the manifest records as ``started: false``."""
    return {j["job_id"] for j in active_jobs(manifest) if j.get("started", True) is False}


def _unstarted_note(
    statuses: dict[str, str], unstarted: set[str], manifest_path: str | Path
) -> str | None:
    """One line about the jobs that were not waited for, or None."""
    n = sum(1 for jid in unstarted if statuses.get(jid) == "created")
    if not n:
        return None
    return (
        f"{_plural(n, 'job')} never started, not waited for. Start with "
        f"`skyinsar submit --resume {shell_path(manifest_path)}`."
    )


def get_jobs_status(
    connection: Any,
    manifest_path: str | Path,
    *,
    include_logs: bool = False,
    wait: bool = False,
    poll_seconds: float = 60.0,
    timeout_seconds: float | None = None,
    sleep: Callable[[float], None] | None = None,
    on_poll: Callable[[JobProgress], None] | None = None,
) -> dict[str, Any]:
    """Inspect active jobs in ``manifest_path``.

    Job state is never changed on the backend. The only write is the credit usage that
    the backend reports (see :func:`collect_job_usage`), recorded in the manifest.

    Exit-code classification:
      - ``EXIT_ERROR`` (1) if any active job is ``error`` or ``canceled``.
      - ``EXIT_PENDING`` (4) if no job failed, but at least one is not yet ``finished``.
      - ``EXIT_OK`` (0) when every active job is ``finished``.
    """
    sleep_fn = sleep or time.sleep
    manifest = load_manifest(manifest_path)
    all_entries = manifest.get("jobs", [])
    act = [j for j in all_entries if not j.get("superseded_by")]
    superseded_count = len(all_entries) - len(act)

    job_ids = [j["job_id"] for j in act]
    if wait and job_ids:
        unstarted = unstarted_ids(manifest)
        statuses = wait_for_jobs(
            connection,
            job_ids,
            poll_seconds=poll_seconds,
            timeout_seconds=timeout_seconds,
            sleep=sleep_fn,
            on_poll=on_poll,
            unstarted=unstarted,
        )
        note = _unstarted_note(statuses, unstarted, manifest_path)
        if note:
            logger.warning("%s", note)
    else:
        statuses = {
            jid: with_retry(
                lambda j=jid: connection.job(j).status(),
                sleep=sleep_fn,
                operation=f"job.status({jid})",
            )
            for jid in job_ids
        }

    usage = collect_job_usage(connection, manifest_path, job_ids, sleep=sleep_fn)

    rows: list[dict[str, Any]] = []
    counts = {"finished": 0, "failed": 0, "pending": 0, "superseded": superseded_count}
    for entry in act:
        jid = entry["job_id"]
        st = statuses.get(jid, "unknown")
        if st == "finished":
            counts["finished"] += 1
        elif st in FAILED_STATUSES:
            counts["failed"] += 1
        else:
            counts["pending"] += 1

        row: dict[str, Any] = {
            "job_id": jid,
            "title": entry.get("title", ""),
            "status": st,
            "pairs_count": entry.get("pairs_count", len(entry.get("pairs", []))),
            "started": bool(entry.get("started", True)),
        }
        if entry.get("retry_of"):
            row["retry_of"] = entry["retry_of"]
        fresh = usage.get(jid)
        row["costs"] = _numeric_costs(
            fresh["costs"] if fresh is not None else entry.get("costs")
        )
        row["usage"] = fresh["usage"] if fresh is not None else entry.get("usage")
        if include_logs:
            logs_raw = with_retry(
                lambda j=jid: connection.job(j).logs(),
                sleep=sleep_fn,
                operation=f"job.logs({jid})",
            )
            row["logs"] = _normalize_logs(logs_raw)
        rows.append(row)

    if counts["failed"] > 0:
        exit_code = EXIT_ERROR
    elif counts["pending"] > 0:
        exit_code = EXIT_PENDING
    else:
        exit_code = EXIT_OK

    total, n_reporting = total_credits(rows)
    return {
        "manifest_path": str(manifest_path),
        "jobs": rows,
        "counts": {**counts, "total_active": len(act)},
        "total_credits": total,
        "credits_reported": n_reporting,
        "exit_code": exit_code,
    }


def _numeric_costs(value: Any) -> float | None:
    """Return ``value`` as a float credit amount, or None if it is absent or not a number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def total_credits(entries: list[dict[str, Any]]) -> tuple[float | None, int]:
    """Sum the ``costs`` (credits) stored on job entries.

    Returns ``(total, n_reporting)``; ``total`` is None when no job reports costs.
    """
    values = [c for c in (_numeric_costs(e.get("costs")) for e in entries) if c is not None]
    return (sum(values) if values else None), len(values)


def collect_job_usage(
    connection: Any,
    manifest_path: str | Path,
    job_ids: list[str],
    *,
    sleep: Callable[[float], None] | None = None,
) -> dict[str, dict[str, Any]]:
    """Read openEO credit usage of jobs and record it in the manifest.

    The openEO job metadata (``BatchJob.describe()``, ``GET /jobs/{id}``) may contain
    ``costs`` (a number of credits) and ``usage`` (a mapping such as
    ``{"cpu": {"unit": "cpu-seconds", "value": 1234.5}}``). Both are optional; a backend
    that reports neither simply yields no entry for that job. For each job that reports
    something, ``costs``, ``usage`` and ``usage_read_at`` (UTC, ISO 8601) are stored on the
    job entry of the manifest when ``costs`` or ``usage`` changed. Failures to read metadata
    or to write the manifest are logged and never raised.

    Returns ``{job_id: {"costs": float | None, "usage": dict | None}}`` for every job that
    reported ``costs`` or ``usage`` in this call.
    """
    sleep_fn = sleep or time.sleep
    found: dict[str, dict[str, Any]] = {}
    for jid in job_ids:
        try:
            meta = with_retry(
                lambda j=jid: connection.job(j).describe(),
                sleep=sleep_fn,
                operation=f"job.describe({jid})",
            )
        except Exception as exc:
            logger.debug("Job metadata of %s unavailable (%s).", jid, exc)
            continue
        if not isinstance(meta, dict):
            continue
        costs = _numeric_costs(meta.get("costs"))
        usage = meta.get("usage") if isinstance(meta.get("usage"), dict) else None
        if costs is None and usage is None:
            continue
        found[jid] = {"costs": costs, "usage": usage}
    if not found:
        return found

    try:
        manifest = load_manifest(manifest_path)
        changed = False
        stamp = datetime.now().astimezone().isoformat(timespec="seconds")
        for entry in manifest.get("jobs", []):
            rec = found.get(entry.get("job_id"))
            if rec is None:
                continue
            if entry.get("costs") != rec["costs"] or entry.get("usage") != rec["usage"]:
                entry["costs"] = rec["costs"]
                entry["usage"] = rec["usage"]
                entry["usage_read_at"] = stamp
                changed = True
        if changed:
            atomic_write_text(manifest_path, json.dumps(manifest, indent=2) + "\n")
    except Exception as exc:
        logger.warning("Could not record job usage in %s: %s", manifest_path, exc)
    return found


def _normalize_logs(logs_raw: Any) -> list[dict[str, Any]]:
    """Convert openEO log entries (objects or dicts) into JSON-serializable dicts."""
    out: list[dict[str, Any]] = []
    if not logs_raw:
        return out
    for item in logs_raw:
        if isinstance(item, dict):
            out.append(
                {
                    "level": str(item.get("level", "")),
                    "message": str(item.get("message", "")),
                }
            )
        else:
            out.append(
                {
                    "level": str(getattr(item, "level", "")),
                    "message": str(getattr(item, "message", str(item))),
                }
            )
    return out


def _is_valid_existing_file(path: Path) -> bool:
    """Return True if ``path`` exists, is non-empty, and (for TIFFs) has TIFF magic bytes."""
    if not path.is_file() or path.stat().st_size == 0:
        return False
    if path.suffix.lower() in (".tif", ".tiff"):
        try:
            with open(path, "rb") as f:
                magic = f.read(2)
            return magic in (b"II", b"MM")
        except OSError:
            return False
    return True


def _write_asset_atomically(asset: Any, target: Path, *, sleep: Callable[[float], None]) -> None:
    """Download one openEO asset via a PID-tagged sibling ``.part`` file and ``os.replace``."""
    tmp = atomic_part_path(target)
    try:
        with_retry(
            lambda: asset.download(target=tmp),
            sleep=sleep,
            operation=f"asset.download({target.name})",
        )
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def download_job_results(
    connection: Any,
    job_id: str,
    output_dir: str | Path,
    *,
    sleep: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Download results of a completed batch job idempotently and atomically.

    - Writes per-job metadata as ``job-results_<job_id>.json`` so multiple jobs
      in the same output directory never overwrite one another.
    - Skips valid existing files without re-downloading.
    - Writes every downloaded file through a PID-tagged ``.part`` file and
      ``os.replace`` so interrupted transfers never corrupt outputs.
    """
    sleep_fn = sleep or time.sleep
    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)

    logger.info("Retrieving job %s results...", job_id)
    job = connection.job(job_id)
    results = with_retry(job.get_results, sleep=sleep_fn, operation=f"job.get_results({job_id})")

    metadata_file: Path | None = None
    meta_target = output_path / f"job-results_{job_id}.json"
    get_metadata = getattr(results, "get_metadata", None)
    if callable(get_metadata):
        metadata = with_retry(
            get_metadata, sleep=sleep_fn, operation=f"results.get_metadata({job_id})"
        )
        if isinstance(metadata, dict):
            atomic_write_text(meta_target, json.dumps(metadata, indent=2) + "\n")
            metadata_file = meta_target

    downloaded: list[str] = []
    skipped: list[str] = []

    get_assets = getattr(results, "get_assets", None)
    if callable(get_assets):
        assets = with_retry(get_assets, sleep=sleep_fn, operation=f"results.get_assets({job_id})")
        for asset in assets:
            # openeo >= 0.51 renamed ResultAsset.name to .key (name now warns);
            # read key first and fall back to name for older clients.
            key = getattr(asset, "key", None) or getattr(asset, "name", "")
            name = Path(str(key or "")).name
            if not name:
                href = str(getattr(asset, "href", ""))
                name = Path(urllib.parse.urlparse(href).path).name
            if not name or name == "job-results.json":
                continue
            target = output_path / name
            if _is_valid_existing_file(target):
                logger.info("Skipping existing file: %s", target.name)
                skipped.append(target.name)
                continue
            _write_asset_atomically(asset, target, sleep=sleep_fn)
            downloaded.append(target.name)
    else:
        # Fallback for result objects exposing only download_files(target=...)
        with tempfile.TemporaryDirectory(prefix=f"skyinsar_dl_{os.getpid()}_") as staging:
            staging_dir = Path(staging)
            with_retry(
                lambda: results.download_files(target=str(staging_dir)),
                sleep=sleep_fn,
                operation=f"results.download_files({job_id})",
            )
            for item in sorted(staging_dir.iterdir()):
                if not item.is_file():
                    continue
                if item.name == "job-results.json":
                    if metadata_file is None:
                        atomic_write_text(meta_target, item.read_text(encoding="utf-8"))
                        metadata_file = meta_target
                    continue
                target = output_path / item.name
                if _is_valid_existing_file(target):
                    skipped.append(target.name)
                    continue
                tmp = atomic_part_path(target)
                try:
                    tmp.write_bytes(item.read_bytes())
                    os.replace(tmp, target)
                except BaseException:
                    tmp.unlink(missing_ok=True)
                    raise
                downloaded.append(target.name)

    logger.info(
        "Job %s: downloaded %d file(s), skipped %d existing.",
        job_id,
        len(downloaded),
        len(skipped),
    )
    return {
        "job_id": job_id,
        "downloaded": len(downloaded),
        "skipped": len(skipped),
        "files": downloaded,
        "skipped_files": skipped,
        "metadata_file": str(metadata_file) if metadata_file is not None else None,
    }
