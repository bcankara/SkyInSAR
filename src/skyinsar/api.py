# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""
Public Python API for SkyInSAR.

Keyword-argument functions mirroring the command-line subcommands, so a
notebook or script can run the whole workflow without ``argparse``::

    import skyinsar

    found = skyinsar.search(
        bbox=(MIN_LON, MIN_LAT, MAX_LON, MAX_LAT), start="2025-11-20", end="2026-05-20"
    )
    skyinsar.build("raw", "out", dem="glo30")
    skyinsar.run_mintpy("out")

Design rules:

- Functions return plain dictionaries (the same structure as the CLI ``--json`` output).
- Nothing is printed. Progress goes to :mod:`logging`; the only exception is the
  MintPy console stream of :func:`run_mintpy`, which is written to ``sys.stdout`` by default.
- Failures raise exceptions; ``sys.exit`` is never called. The command-line interface
  maps these exceptions to its exit codes (see :mod:`skyinsar.cli`).
"""

from __future__ import annotations

import importlib.util
import logging
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime
from pathlib import Path
from statistics import median
from typing import Any, TextIO

from skyinsar.config import DEFAULT_CONFIG_NAME, effective_config_options, is_unset_value
from skyinsar.constants import EXIT_ERROR, EXIT_OK, EXIT_PENDING
from skyinsar.errors import (
    MintPyError,
    MintPyNotInstalledError,
    SkyInsarError,
    UsageError,
    classify_network_error,
    coded,
)
from skyinsar.network import DEFAULT_MAX_BRIDGE_DAYS, plan_network, select_dates, yearly_table
from skyinsar.selection import (
    DEFAULT_COVERAGE_TIE,
    DEFAULT_MIN_COVERAGE,
    aoi_bounds,
    aoi_wkt,
    credit_scale,
    credits_per_pair,
    direction_label,
    estimate_credits,
    manifest_paths,
    max_gap_days,
    rank_bursts,
    resolve_aoi,
)

logger = logging.getLogger(__name__)

_SHOWN_WARNINGS: ContextVar[frozenset[str]] = ContextVar("_SHOWN_WARNINGS", default=frozenset())


@contextmanager
def warnings_shown(messages: Sequence[str]) -> Iterator[None]:
    """Do not log the planning ``messages`` again that the caller has already printed."""
    token = _SHOWN_WARNINGS.set(frozenset(messages))
    try:
        yield
    finally:
        _SHOWN_WARNINGS.reset(token)

__all__ = [
    "MintPyError",
    "MintPyNotInstalledError",
    "SkyInsarError",
    "UsageError",
    "build",
    "build_selection",
    "connect",
    "doctor",
    "download",
    "rank_bursts",
    "run_mintpy",
    "search",
    "status",
    "submit",
    "suggest_submission",
]

RUN_LOG_NAME = "skyinsar_run.log"
MINTPY_MODULE = "mintpy.cli.smallbaselineApp"


# ---------------------------------------------------------------------------
# Cloud (CDSE openEO)
# ---------------------------------------------------------------------------


@contextmanager
def _remote(what: str) -> Iterator[None]:
    """Translate transport and HTTP failures of a remote call into catalogued errors."""
    try:
        yield
    except SkyInsarError:
        raise
    except Exception as exc:
        mapped = classify_network_error(exc, what=what)
        if mapped is None:
            raise
        raise mapped from exc


def _require_manifest(manifest: str | Path | None) -> Path:
    if not manifest:
        raise coded("MANIFEST-MISSING", "A jobs.json manifest path is required.")
    path = Path(manifest)
    if not path.is_file():
        raise coded("MANIFEST-MISSING", f"Manifest file not found: {path}")
    return path


def connect(*, auth_timeout: float | None = None, url: str | None = None) -> Any:
    """Connect to the CDSE openEO backend and authenticate (stored token, OIDC or device code).

    The returned connection can be passed to :func:`submit`, :func:`status` and
    :func:`download` through their ``connection`` argument so authentication happens once.
    In notebooks and headless shells the device-code instructions are written to ``stderr``.
    """
    from skyinsar import openeo_client as oc

    kwargs: dict[str, Any] = {
        "auth_timeout": oc.DEFAULT_AUTH_TIMEOUT if auth_timeout is None else auth_timeout
    }
    try:
        with _remote("Connecting to the CDSE openEO backend"):
            if url is not None:
                return oc.connect_and_auth(url, **kwargs)
            return oc.connect_and_auth(**kwargs)
    except SkyInsarError:
        raise
    except Exception as exc:
        if type(exc).__module__.split(".")[0] == "openeo":
            raise coded("AUTH-FAILED", f"CDSE authentication failed: {exc}") from exc
        raise


def _connection(connection: Any, auth_timeout: float | None) -> Any:
    return connection if connection is not None else connect(auth_timeout=auth_timeout)


def _check_ranking(coverage_tie: float, min_coverage: float) -> None:
    rank_bursts([], coverage_tie=coverage_tie, min_coverage=min_coverage)


def _run_search(
    *,
    aoi_record: dict[str, Any],
    start: str,
    end: str,
    polarisation: str,
    coverage_tie: float,
    min_coverage: float,
    geojson: str | Path | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    from skyinsar import openeo_client as oc

    wkt = aoi_wkt(aoi_record)
    cat_report: dict[str, Any] = {}
    records = oc.query_burst_acquisitions(start, end, polarisation, wkt, report=cat_report)
    bursts = oc.extract_unique_bursts(records, aoi_wkt=wkt)
    ranked = rank_bursts(bursts, coverage_tie=coverage_tie, min_coverage=min_coverage)

    payload: dict[str, Any] = {
        "total_records": len(records),
        "burst_count": len(ranked),
        "aoi": aoi_record,
        "ranking": {"coverage_tie": float(coverage_tie), "min_coverage": float(min_coverage)},
        "bursts": [{k: v for k, v in b.items() if k != "geofootprint"} for b in ranked],
    }
    if cat_report:
        payload["catalogue"] = cat_report
    if geojson:
        payload["geojson"] = str(oc.export_bursts_geojson(geojson, ranked, aoi_wkt=wkt))
    return payload, records


def search(
    *,
    start: str,
    end: str,
    bbox: Sequence[float] | None = None,
    point: Sequence[float] | None = None,
    aoi: str | Path | None = None,
    polarisation: str = "VV",
    geojson: str | Path | None = None,
    coverage_tie: float = DEFAULT_COVERAGE_TIE,
    min_coverage: float = DEFAULT_MIN_COVERAGE,
) -> dict[str, Any]:
    """List and rank Sentinel-1 bursts covering an AOI and period (public catalogue, no login).

    Parameters
    ----------
    start, end : ``YYYY-MM-DD``.
    bbox, point, aoi : Exactly one area of interest: ``(west, south, east, north)``,
        ``(lon, lat)`` or the path of a Polygon/MultiPolygon GeoJSON file (WGS84).
    polarisation : Polarisation channel, default ``"VV"``.
    geojson : Optional path; AOI and unique burst footprints are written there.
    coverage_tie : Coverages within this many percentage points of the best coverage of a
        direction count as tied in the ranking (default 5, adjustable).
    min_coverage : Coverage in percent below which a burst is flagged ``low_coverage``
        (default 90, adjustable).

    Returns
    -------
    dict
        ``total_records``, ``burst_count``, ``aoi``, ``ranking`` (the two parameters) and
        ``bursts``: dicts with ``track``, ``direction``, ``swath``, ``burst_id``, ``count``,
        ``dates``, ``date_count``, ``coverage_pct``, ``edge_margin_km``, ``max_gap_days``,
        ``rank``, ``best`` and ``low_coverage``, sorted by direction and rank (see
        :func:`rank_bursts`). When ``geojson`` is given, ``geojson`` holds the written path.
        ``catalogue`` reports the completeness of the catalogue retrieval
        (``expected_records``, ``received_records``, ``pages``, ``intervals``, ``complete``;
        ``complete`` is ``None`` when the service gave no count).
    """
    _check_ranking(coverage_tie, min_coverage)
    start, end = check_period(start, end)
    aoi_record = resolve_aoi(bbox=bbox, point=point, aoi=aoi)
    payload, _ = _run_search(
        aoi_record=aoi_record,
        start=start,
        end=end,
        polarisation=polarisation,
        coverage_tie=coverage_tie,
        min_coverage=min_coverage,
        geojson=geojson,
    )
    return payload


def _credit_rate_full(
    credits_per_pair_opt: float | None,
    credit_reference: str | Path | None,
    *,
    search_dirs: Sequence[Path],
    exclude: Sequence[Path] | Path | None = None,
) -> tuple[float | None, float | None, str | None]:
    """Credits per pair, per-job scale and where they came from.

    Order: ``credits_per_pair_opt`` (scale None); the ``credit_reference`` manifest; the most
    recently changed ``jobs*.json`` in ``search_dirs`` that recorded costs (``exclude`` is
    skipped); otherwise ``(None, None, None)``. No number is assumed here; the built-in
    default model is applied by :func:`_plan_pairs`.
    """
    from skyinsar import openeo_client as oc

    if credits_per_pair_opt is not None:
        value = float(credits_per_pair_opt)
        if not math.isfinite(value) or value <= 0:
            raise coded("USAGE-INVALID", "credits-per-pair must be a positive number.")
        return value, None, "option"
    if credit_reference is not None:
        ref_path = _require_manifest(credit_reference)
        ref = oc.load_manifest(ref_path, require_job_ids=False)
        return credits_per_pair(ref), credit_scale(ref), f"reference:{ref_path}"
    if exclude is None:
        excluded: set[Path] = set()
    elif isinstance(exclude, (str, Path)):
        excluded = {Path(exclude).resolve()}
    else:
        excluded = {Path(e).resolve() for e in exclude}
    found: dict[Path, float] = {}
    for folder in search_dirs:
        try:
            candidates = [p for p in Path(folder).glob("jobs*.json") if p.is_file()]
        except OSError:
            continue
        found.update({p.resolve(): p.stat().st_mtime for p in candidates})
    for path in sorted(found, key=lambda p: found[p], reverse=True):
        if path in excluded:
            continue
        try:
            ref = oc.load_manifest(path, require_job_ids=False)
            rate = credits_per_pair(ref)
            scale = credit_scale(ref)
        except (OSError, UnicodeDecodeError, UsageError, ValueError):
            continue
        if rate is not None and rate > 0:
            return rate, scale, f"manifest:{path}"
    return None, None, None


def _credit_rate(
    credits_per_pair_opt: float | None,
    credit_reference: str | Path | None,
    *,
    search_dirs: Sequence[Path],
    exclude: Sequence[Path] | Path | None = None,
) -> tuple[float | None, str | None]:
    """Credits per pair and where it came from (see :func:`_credit_rate_full`)."""
    rate, _, source = _credit_rate_full(
        credits_per_pair_opt, credit_reference, search_dirs=search_dirs, exclude=exclude
    )
    return rate, source


def _discover_rate_full(
    credits_per_pair_opt: float | None,
    credit_reference: str | Path | None,
    manifest: str | Path | None,
) -> tuple[float | None, float | None, str | None]:
    """The one credit-rate lookup for suggested and manual submission.

    Searches the working directory and the folder of ``manifest`` for ``jobs*.json`` with
    recorded costs, never the manifest(s) that this submission will write or overwrite:
    ``manifest`` itself and, for a suggested submission, its per-direction names.
    """
    dirs = [Path.cwd()]
    skip: list[Path] = []
    if manifest is not None:
        base = Path(manifest)
        dirs.append(base.resolve().parent)
        skip = [base, *manifest_paths(base, ["ASCENDING", "DESCENDING"]).values()]
    return _credit_rate_full(credits_per_pair_opt, credit_reference, search_dirs=dirs, exclude=skip)


def _discover_rate(
    credits_per_pair_opt: float | None,
    credit_reference: str | Path | None,
    manifest: str | Path | None,
) -> tuple[float | None, str | None]:
    """Credits per pair and source of :func:`_discover_rate_full`."""
    rate, _, source = _discover_rate_full(credits_per_pair_opt, credit_reference, manifest)
    return rate, source


def _whole(value: Any) -> int:
    """``int(value)`` that refuses booleans and fractions instead of truncating them."""
    number = int(value)
    if type(value).__name__.startswith("bool") or (
        not isinstance(value, str) and number != value
    ):
        raise ValueError(f"not a whole number: {value!r}")
    return number


def _int_list(value: Any, what: str) -> list[int] | None:
    """Accept ``None``, a ``"4,5,6"`` string or a sequence of whole numbers; return ints."""
    if value is None:
        return None
    try:
        if isinstance(value, str):
            return [int(x) for x in value.replace(" ", "").split(",") if x != ""]
        if isinstance(value, (int, float)):
            return [_whole(value)]
        return [_whole(x) for x in value]
    except (TypeError, ValueError, OverflowError):
        raise coded(
            "USAGE-INVALID", f"{what} must be a comma-separated list of whole numbers."
        ) from None


def thin_dates(
    dates: list[str],
    *,
    months: Any = None,
    min_interval: int | None = None,
    date_step: int | None = None,
    long_baselines: Any = None,
    long_tolerance: int | None = None,
) -> tuple[list[str], dict[str, Any] | None, list[int] | None]:
    """The one date-selection step of :func:`submit` and :func:`suggest_submission`.

    Returns ``(selected dates, date_selection record or None, long baselines or None)``. All
    options are validated here, before any pair is planned: ``min_interval`` and
    ``date_step`` exclude each other (``INPUT-CONFLICT``) and ``long_baselines`` needs
    ``long_tolerance`` (``INPUT-LONG-TOLERANCE``). Fractions, booleans and a
    ``long_tolerance`` without ``long_baselines`` are ``USAGE-INVALID``.
    """
    for name, value in (
        ("min-interval", min_interval),
        ("date-step", date_step),
        ("long-tolerance", long_tolerance),
    ):
        if value is None:
            continue
        try:
            _whole(value)
        except (TypeError, ValueError, OverflowError):
            raise coded("USAGE-INVALID", f"{name} must be a whole number.") from None
    longs = _int_list(long_baselines, "long-baselines") or None
    if longs is not None and long_tolerance is None:
        raise coded(
            "INPUT-LONG-TOLERANCE", "long_baselines were given without long_tolerance."
        )
    if longs is None and long_tolerance is not None:
        raise coded(
            "USAGE-INVALID", "long_tolerance has no effect without long_baselines."
        )
    if longs is not None and (any(x < 1 for x in longs) or int(long_tolerance) < 0):  # type: ignore[arg-type]
        raise coded("USAGE-INVALID", "long baselines must be positive and the tolerance >= 0.")
    selected, record = select_dates(
        dates,
        months=_int_list(months, "months"),
        min_interval=min_interval,
        date_step=date_step,
    )
    return selected, record, longs


def _thinned_spacing(
    dates: list[str], date_selection: dict[str, Any] | None
) -> float | None:
    """Median days between the dates thinned by ``min_interval`` or ``date_step``."""
    if not date_selection or len(dates) < 2:
        return None
    if date_selection.get("min_interval") is None and date_selection.get("date_step") is None:
        return None
    days = [date.fromisoformat(d[:10]) for d in sorted(dates)]
    return float(median((b - a).days for a, b in zip(days, days[1:], strict=False)))


def _disconnected_warning(
    plan: dict[str, Any], date_selection: dict[str, Any] | None
) -> str:
    """What a plan with several groups of dates leads to, and how to avoid it."""
    text = (
        f"the network has {plan['components']} separate groups of dates: `skyinsar build` "
        "will stop with NETWORK-DISCONNECTED (or keep only the largest group with "
        "--drop-disconnected, so the credits for the others are wasted). To connect them use "
        "--long-baselines with --long-tolerance or a larger --max-bridge-days"
        + ("" if plan["bridging"] else " without --no-bridge")
        + "; --require-connected stops before submitting."
    )
    yearly_gap = any(g["from"][:4] != g["to"][:4] for g in plan["unbridged_gaps"])
    if date_selection and date_selection.get("months") and yearly_gap:
        text += (
            " For the yearly gap left by --months, for example --long-baselines 365 "
            "--long-tolerance 12 (this adds pairs and credits)."
        )
    return text


def _plan_pairs(
    dates: list[str],
    max_temporal_baseline: int,
    connections: int,
    max_pairs_per_job: int | None,
    *,
    bridge: bool = True,
    max_bridge_days: int = DEFAULT_MAX_BRIDGE_DAYS,
    rate: float | None = None,
    rate_source: str | None = None,
    scale: float | None = None,
    available_dates: Sequence[str] | None = None,
    long_baselines: Sequence[int] | None = None,
    long_tolerance: int | None = None,
    require_connected: bool = False,
    date_selection: dict[str, Any] | None = None,
) -> tuple[list[list[str]], int, list[list[list[str]]], dict[str, Any]]:
    """Pairs, effective max pairs per job, job groups and network plan (suggest and submit).

    ``pairs`` hold the regular pairs plus the bridge pairs of :func:`plan_network` (and the
    long pairs when ``long_baselines`` is given); the network plan (the manifest's
    ``request.network_plan``) adds the credit estimate and the per-year table ``yearly``.
    ``dates`` are the dates already selected; ``available_dates`` (default ``dates``) are
    those before thinning and only feed the table.
    """
    from skyinsar import openeo_client as oc

    regular = oc.generate_pairs(dates, max_temporal_baseline, connections=connections)
    # bridging runs first: dates spaced beyond the baseline but within max_bridge_days
    # still get pairs; only an empty result after bridging is an error
    planned = plan_network(
        dates,
        regular,
        bridge=bridge,
        max_bridge_days=max_bridge_days,
        max_baseline_days=max_temporal_baseline,
        long_baselines=long_baselines,
        long_tolerance=long_tolerance,
    )
    pairs = planned["pairs"]
    spacing = _thinned_spacing(dates, date_selection)
    if not pairs:
        thinned = "" if spacing is None else (
            f" The thinned dates (--min-interval / --date-step) are typically {spacing:g} days "
            f"apart; --max-temporal-baseline is {max_temporal_baseline}"
            + (f" and --max-bridge-days {max_bridge_days}." if bridge else " (--no-bridge).")
        )
        raise coded(
            "INPUT-NO-PAIRS",
            "No pairs generated within the requested temporal baseline"
            + (" or bridge limit." if bridge else ".")
            + thinned,
        )
    plan = dict(planned["summary"])
    plan["bridge_pairs"] = planned["bridge_pairs"]
    if long_baselines:
        plan["long_pairs"] = planned["long_pairs"]
    if require_connected and plan["components"] > 1:
        raise coded(
            "SUBMIT-NOT-CONNECTED",
            f"The planned network has {plan['components']} separate groups of dates and "
            "--require-connected is set.",
        )
    plan["yearly"] = yearly_table(
        dates if available_dates is None else available_dates,
        dates,
        regular,
        planned["bridge_pairs"],
        planned["long_pairs"],
    )
    if spacing is not None and spacing * connections > max_temporal_baseline:
        plan["warnings"].append(
            f"the thinned dates are typically {spacing:g} days apart, so --connections "
            f"{connections} cannot be met within --max-temporal-baseline "
            f"{max_temporal_baseline}: the network has {plan['num_triplets']} closed "
            "triplets (little redundancy for loop-closure checks). Use "
            f"--max-temporal-baseline of at least {math.ceil(spacing * connections)}; this "
            "adds pairs and credits."
        )
    if plan["components"] > 1:
        plan["warnings"].append(_disconnected_warning(plan, date_selection))
    max_pairs = (
        int(max_pairs_per_job) if max_pairs_per_job is not None else oc.DEFAULT_MAX_PAIRS_PER_JOB
    )
    groups = oc.split_pairs_into_groups(pairs, max_pairs_per_job=max_pairs)
    est = estimate_credits([len(g) for g in groups], scale=scale, rate=rate)
    # "credits_per_pair" stays the reference's mean rate; without a reference it is the
    # estimate per pair, and the source says the built-in default was used
    plan["credits_per_pair"] = rate if rate is not None else est["estimate"] / len(pairs)
    plan["credits_source"] = rate_source if rate is not None else "default"
    plan["credits_estimate"] = est["estimate"]
    plan["credits_low"] = est["low"]
    plan["credits_high"] = est["high"]
    plan["credits_model"] = est["model"]
    return pairs, max_pairs, groups, plan


def check_budget(estimate: float | None, max_credits: float | None, what: str = "") -> None:
    """Stop before submitting when the estimate exceeds ``max_credits``."""
    if max_credits is None:
        return
    if not math.isfinite(max_credits) or max_credits <= 0:
        raise coded("USAGE-INVALID", "max-credits must be a positive number.")
    if estimate is None:
        raise coded(
            "USAGE-INVALID",
            "max-credits cannot be checked: credits per pair are unknown. Give "
            "--credits-per-pair or --credit-reference.",
        )
    if estimate > max_credits:
        raise coded(
            "SUBMIT-OVER-BUDGET",
            f"Estimated {estimate:.0f} credits{what} exceed --max-credits {max_credits:g}.",
        )


_RESUME_HINT = (
    "--resume and --retry continue the jobs recorded in the manifest. Run them again "
    "without the other options (they accept --no-start, --start-delay, --auth-timeout, "
    "--wait-for-slot and, for --resume, --max-pairs-per-job); they have no preview and no "
    "credit limit."
)

# in warnings_shown(): the caller has already checked the job limit for all its submissions
JOB_LIMIT_WARNED = "job-limit-warned"


def _known_job_limit(manifest: str | Path) -> dict[str, Any] | None:
    """The newest job limit that a refusal named, as recorded in a manifest, or None.

    Read from ``manifest`` (and its per-direction names) and the ``jobs*.json`` files in
    the working directory and the folder of ``manifest``. Unreadable and foreign files and
    values are skipped.
    """
    from skyinsar import openeo_client as oc

    base = Path(manifest)
    paths = [base, *manifest_paths(base, ["ASCENDING", "DESCENDING"]).values()]
    for locate in (Path.cwd, lambda: base.resolve().parent):
        try:
            paths += locate().glob("jobs*.json")
        except OSError:  # also a working directory that no longer exists
            continue
    best: tuple[datetime, dict[str, Any]] | None = None
    for path in paths:
        try:
            if not path.is_file():
                continue
            record = oc.load_manifest(path, require_job_ids=False)["request"]["job_limit"]
            number = record["max_concurrent"]
            seen = datetime.fromisoformat(record["seen"]).astimezone()
        except Exception:  # noqa: BLE001 - only a hint for a warning
            continue
        if type(number) is int and number > 0 and (best is None or seen > best[0]):
            best = seen, {"max_concurrent": number, "seen": record["seen"]}
    return None if best is None else best[1]


def _warn_job_limit(
    known: dict[str, Any] | None,
    new_jobs: int,
    *,
    manifest: str | Path | None = None,
    connection: Any = None,
    wait_for_slot: bool = False,
    unstarted: Sequence[str] = (),
    preview: bool = False,
) -> None:
    """Warn before anything is created when the jobs will not fit under a known limit.

    ``manifest`` is named in the continue command; None when there is one per direction.
    ``unstarted`` are recorded jobs that are to be started as well. Without ``connection``
    the jobs already queued or running are not counted.
    """
    if known is None or JOB_LIMIT_WARNED in _SHOWN_WARNINGS.get():
        return
    from skyinsar import openeo_client as oc

    states: dict[str, str] = {}
    if connection is not None:
        try:
            rows = connection.list_jobs(limit=oc.JOB_LISTING_LIMIT)
            states = {r["id"]: r["status"] for r in rows if r.get("id") and r.get("status")}
        except Exception as exc:  # noqa: BLE001 - best effort
            logger.debug("Jobs in use unknown (%s).", exc)
    to_start = new_jobs + sum(1 for j in unstarted if states.get(j, "created") == "created")
    in_use = sum(1 for state in states.values() if state in ("queued", "running"))
    limit = known["max_concurrent"]
    if not to_start or to_start + in_use <= limit:
        return
    busy = f" and {in_use} are already queued or running" if in_use else ""
    if wait_for_slot:
        outcome = "wait for free places (--wait-for-slot)"
    else:
        target = "" if manifest is None else (
            f" with `skyinsar submit --resume {oc.shell_path(manifest)}`"
        )
        outcome = f"stop at the limit; it can then be continued{target}"
    logger.warning(
        "The server's limit of jobs at the same time was %d when it last refused a job "
        "(%s). %d job(s) are to be started%s: %s %s.",
        limit,
        known["seen"],
        to_start,
        busy,
        "submitting would" if preview else "this run will",
        outcome,
    )


def _warn_resume_limit(
    connection: Any, manifest_path: Path, max_pairs_per_job: int | None, wait_for_slot: bool
) -> None:
    """:func:`_warn_job_limit` for what a resume is about to start."""
    from skyinsar import openeo_client as oc

    known = _known_job_limit(manifest_path)
    if known is None:
        return
    try:
        manifest = oc.load_manifest(manifest_path)
        request = manifest.get("request", {})
        active = oc.active_jobs(manifest)
        covered = {(p[0], p[1]) for j in active for p in j.get("pairs", [])}
        rest = [p for p in request.get("pairs", []) if (p[0], p[1]) not in covered]
        size = int(
            max_pairs_per_job
            or request.get("max_pairs_per_job")
            or oc.DEFAULT_MAX_PAIRS_PER_JOB
        )
        new_jobs = len(oc.split_pairs_into_groups(rest, max_pairs_per_job=size))
        unstarted = [j["job_id"] for j in active if not j.get("started")]
    except Exception as exc:  # noqa: BLE001 - resume reports a bad manifest itself
        logger.debug("Job limit not checked (%s).", exc)
        return
    _warn_job_limit(
        known,
        new_jobs,
        manifest=manifest_path,
        connection=connection,
        wait_for_slot=wait_for_slot,
        unstarted=unstarted,
    )


@contextmanager
def _job_limit_report(
    manifest_path: Path, *, retry: bool = False, waiting: bool = False
) -> Iterator[None]:
    """Add to ``SUBMIT-JOB-LIMIT`` what was sent and how to continue.

    ``waiting``: the run already waited for free places, so that option is not suggested.
    """
    from skyinsar import openeo_client as oc

    def _entries() -> tuple[dict[str, Any], list[dict[str, Any]]]:
        manifest = oc.load_manifest(manifest_path)
        return manifest.get("request") or {}, oc.active_jobs(manifest)

    before: set[str] = set()
    if retry:
        try:
            before = {j["job_id"] for j in _entries()[1]}
        except Exception as exc:  # noqa: BLE001 - the retry reports a bad manifest itself
            logger.debug("Manifest not read (%s).", exc)
    try:
        yield
    except SkyInsarError as exc:
        if exc.code != "SUBMIT-JOB-LIMIT":
            raise
        counts = ""
        try:
            request, jobs = _entries()
            if retry:  # the states of the other jobs are not known here
                jobs = [j for j in jobs if j["job_id"] not in before]
            started = sum(1 for j in jobs if j.get("started", True))
            if retry:
                counts = (
                    f" This run started {started} replacement job(s) and created "
                    f"{len(jobs) - started} that could not be started."
                )
            else:
                covered = {(p[0], p[1]) for j in jobs for p in j.get("pairs", [])}
                missing = {(p[0], p[1]) for p in request.get("pairs", [])} - covered
                counts = (
                    f" Manifest now: {started} job(s) started, {len(jobs) - started} created "
                    f"but not started, {len(missing)} pair(s) without a job."
                )
        except Exception as load_exc:  # noqa: BLE001 - never hide the refusal
            logger.debug("Manifest not summarised (%s).", load_exc)
        path = oc.shell_path(manifest_path)
        hint = f"Continue later with `skyinsar submit --resume {path}`"
        if retry:
            hint += (
                " (starts what was created), then "
                f"`skyinsar submit --retry {path}` for the other failed jobs"
            )
        hint += "." if waiting else "; add --wait-for-slot to wait for free places."
        raise coded(
            "SUBMIT-JOB-LIMIT", f"{exc.message.rstrip('.')}.{counts}", hint=hint
        ) from exc.__cause__


def _backup_manifest(path: Path) -> None:
    """Copy a manifest that records jobs (or is unreadable) before it is overwritten.

    The job ids are the only local record of paid jobs. The copy is named
    ``<name>.bak-<time>``, which the ``jobs*.json`` credit-rate search does not match.
    """
    from skyinsar import openeo_client as oc

    if not path.is_file():
        return
    try:
        jobs = oc.load_manifest(path).get("jobs", [])
    except ValueError:
        jobs = None
    if jobs is not None and not jobs:
        return
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    backup = path.with_name(f"{path.name}.bak-{stamp}")
    number = 1
    while backup.exists():
        number += 1
        backup = path.with_name(f"{path.name}.bak-{stamp}-{number}")
    shutil.copy2(path, backup)
    logger.warning(
        "%s is being overwritten; it listed %s. Copy saved as %s.",
        path,
        "unreadable content" if jobs is None else f"{len(jobs)} job(s)",
        backup,
    )


def check_period(start: Any, end: Any) -> tuple[str, str]:
    """``(start, end)`` as strict ``YYYY-MM-DD`` with start <= end, else ``USAGE-INVALID``."""
    values = []
    for name, value in (("start", start), ("end", end)):
        text = str(value)
        try:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
                raise ValueError(text)
            date.fromisoformat(text)
        except ValueError:
            raise coded(
                "USAGE-INVALID", f"{name} must be a calendar date YYYY-MM-DD, got {text!r}."
            ) from None
        values.append(text)
    if values[0] > values[1]:
        raise coded("USAGE-INVALID", f"start {values[0]} is after end {values[1]}.")
    return values[0], values[1]


def suggest_submission(
    *,
    start: str,
    end: str,
    bbox: Sequence[float] | None = None,
    point: Sequence[float] | None = None,
    aoi: str | Path | None = None,
    polarisation: str = "VV",
    direction: str = "both",
    max_temporal_baseline: int = 24,
    connections: int = 2,
    max_pairs_per_job: int | None = None,
    coverage_tie: float = DEFAULT_COVERAGE_TIE,
    min_coverage: float = DEFAULT_MIN_COVERAGE,
    credit_reference: str | Path | None = None,
    credits_per_pair: float | None = None,
    bridge: bool = True,
    max_bridge_days: int = DEFAULT_MAX_BRIDGE_DAYS,
    manifest: str | Path | None = None,
    months: Sequence[int] | str | None = None,
    min_interval: int | None = None,
    date_step: int | None = None,
    long_baselines: Sequence[int] | str | None = None,
    long_tolerance: int | None = None,
    require_connected: bool = False,
) -> dict[str, Any]:
    """Search, rank and plan the submission of the suggested burst(s). Submits nothing.

    Uses the same pairing and job grouping as :func:`submit`. Returns a dict with
    ``search`` (the :func:`search` payload), ``direction`` (as requested), ``plans`` (one
    per suggested burst: ``track``, ``direction``, ``swath``, ``burst_id``,
    ``coverage_pct``, ``date_count``, ``max_gap_days``, ``num_pairs``, ``num_jobs``,
    ``group_sizes``, ``low_coverage``, ``num_bridge_pairs``, ``network_plan`` and
    ``credits_estimate`` with ``credits_low`` and ``credits_high`` (a rough range; built-in
    defaults when no rate is known): ``credits_per_pair``,
    ``credit_reference`` or a ``jobs*.json`` with recorded costs in the working directory and,
    with ``manifest``, next to it; the manifest files to be written are never read),
    ``missing_directions``, ``credits_per_pair``, ``credits_source`` and ``credit_reference``.
    The key ``_records`` carries the raw
    catalogue records for :func:`submit` and is not part of the stable contract.

    The optional ``months``, ``min_interval``, ``date_step``, ``long_baselines``,
    ``long_tolerance`` and ``require_connected`` are the same as for :func:`submit` and give
    the same plan; all are off by default.

    Raises
    ------
    UsageError
        Invalid input, or no burst can be suggested (``SUBMIT-NO-CANDIDATE``).
    """
    from skyinsar import openeo_client as oc

    direction = str(direction).lower()
    if direction not in ("ascending", "descending", "both"):
        raise coded("USAGE-INVALID", "direction must be ascending, descending or both.")
    _check_ranking(coverage_tie, min_coverage)
    start, end = check_period(start, end)
    thin_dates([], months=months, min_interval=min_interval, date_step=date_step,
               long_baselines=long_baselines, long_tolerance=long_tolerance)  # validate early
    aoi_record = resolve_aoi(bbox=bbox, point=point, aoi=aoi)

    rate, scale, rate_source = _discover_rate_full(credits_per_pair, credit_reference, manifest)

    found, records = _run_search(
        aoi_record=aoi_record,
        start=start,
        end=end,
        polarisation=polarisation,
        coverage_tie=coverage_tie,
        min_coverage=min_coverage,
    )
    wanted = ["ASCENDING", "DESCENDING"] if direction == "both" else [direction.upper()]
    plans: list[dict[str, Any]] = []
    missing: list[str] = []
    for d in wanted:
        best = next(
            (b for b in found["bursts"] if b["best"] and direction_label(b["direction"]) == d),
            None,
        )
        if best is None:
            missing.append(d)
            continue
        all_dates = oc.filter_bursts(records, best["track"], best["burst_id"], best["swath"])
        dates, date_selection, longs = thin_dates(
            all_dates, months=months, min_interval=min_interval, date_step=date_step,
            long_baselines=long_baselines, long_tolerance=long_tolerance,
        )
        pairs, _, groups, network_plan = _plan_pairs(
            dates,
            max_temporal_baseline,
            connections,
            max_pairs_per_job,
            bridge=bridge,
            max_bridge_days=max_bridge_days,
            rate=rate,
            rate_source=rate_source,
            scale=scale,
            available_dates=all_dates,
            long_baselines=longs,
            long_tolerance=long_tolerance,
            require_connected=require_connected,
            date_selection=date_selection,
        )
        plans.append(
            {
                "track": best["track"],
                "direction": d,
                "swath": best["swath"],
                "burst_id": best["burst_id"],
                "coverage_pct": best.get("coverage_pct"),
                "date_count": len(dates),
                "max_gap_days": (
                    max_gap_days(dates) if date_selection else best.get("max_gap_days")
                ),
                "num_pairs": len(pairs),
                "num_jobs": len(groups),
                "group_sizes": [len(g) for g in groups],
                "low_coverage": bool(best.get("low_coverage")),
                "num_bridge_pairs": network_plan["num_bridge_pairs"],
                "network_plan": network_plan,
                "credits_estimate": network_plan["credits_estimate"],
                "credits_low": network_plan["credits_low"],
                "credits_high": network_plan["credits_high"],
                **({"date_selection": date_selection} if date_selection else {}),
            }
        )
    if not plans:
        raise coded(
            "SUBMIT-NO-CANDIDATE",
            f"No burst can be suggested for direction '{direction}' "
            f"({found['burst_count']} burst(s) found).",
        )
    return {
        "search": found,
        "direction": direction,
        "plans": plans,
        "missing_directions": missing,
        "credits_per_pair": rate,
        "credits_source": rate_source,
        "credit_reference": None if credit_reference is None else str(credit_reference),
        "_records": records,
    }


def build_selection(
    found: dict[str, Any],
    chosen: dict[str, Any],
    *,
    confirmation: str = "none",
    method: str | None = None,
) -> dict[str, Any]:
    """Build the ``selection`` record that :func:`submit` stores in ``jobs.json``.

    Parameters
    ----------
    found : A :func:`search` result (its ``bursts`` become the candidate list).
    chosen : The chosen burst (a row of ``found["bursts"]``, or a dict with ``track``,
        ``burst_id`` and ``swath``).
    confirmation : How the choice was confirmed: ``"interactive"``, ``"yes"``,
        ``"dry-run"``, ``"notebook"`` or ``"none"``.
    method : ``"suggested"`` or ``"manual"``; by default ``"suggested"`` when ``chosen`` is
        the best-ranked burst of its direction.
    """
    swath = str(chosen.get("swath", chosen.get("sub_swath", ""))).upper()
    match = next(
        (
            b
            for b in found.get("bursts", [])
            if b.get("track") == chosen.get("track")
            and b.get("burst_id") == chosen.get("burst_id")
            and str(b.get("swath", "")).upper() == swath
        ),
        None,
    )
    row = match or chosen
    keys = (
        "track", "direction", "swath", "burst_id", "coverage_pct", "edge_margin_km",
        "date_count", "max_gap_days", "rank", "best",
    )
    return {
        "method": method or ("suggested" if match and match.get("best") else "manual"),
        "ranking": found.get("ranking"),
        "candidates": [{k: b.get(k) for k in keys} for b in found.get("bursts", [])],
        "chosen": {k: row.get(k) for k in keys if k != "best"},
        "confirmation": confirmation,
        "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
    }


def prepare_udp_options(
    *,
    udp_params: dict[str, Any] | Sequence[str] | None = None,
    udp_crop_aoi: bool = False,
    job_options: dict[str, Any] | Sequence[str] | None = None,
    rlooks: int | None = None,
    alooks: int | None = None,
    coh_window_rg: int | None = None,
    coh_window_az: int | None = None,
    process_namespace: str | None = None,
    aoi_bbox: Sequence[float] | None = None,
) -> dict[str, Any]:
    """Check the user's UDP parameters and job options; returns the manifest request fields.

    ``udp_params`` and ``job_options`` are dicts or ``["NAME=VALUE", ...]`` lists (values
    parse as JSON, else strings). Raises ``INPUT-CONFLICT`` for parameters SkyInSAR computes
    itself, for a parameter given both by a dedicated option and in ``udp_params`` and for
    ``spatial_extent`` together with ``udp_crop_aoi``; ``USAGE-INVALID`` for names or types
    the process does not accept. The names and types are checked against the parameter list
    of the process JSON; when that cannot be fetched a warning is logged and
    ``udp_params_validated`` is False.
    """
    from skyinsar import openeo_client as oc
    from skyinsar.provenance import fetch_udp_parameters

    user = oc.parse_assignments(udp_params, "--udp-param")
    options = oc.parse_assignments(job_options, "--job-option")
    for name in user:
        if name in oc.RESERVED_UDP_PARAMS:
            raise coded(
                "INPUT-CONFLICT",
                f"--udp-param {name} cannot be set: SkyInSAR computes it; "
                f"use {oc.RESERVED_UDP_PARAMS[name]}.",
            )
    given = {"rlooks": rlooks, "alooks": alooks,
             "coh_window_rg": coh_window_rg, "coh_window_az": coh_window_az}
    for name, (flag, key, _default) in oc.DEDICATED_UDP_PARAMS.items():
        if name in user and given[key] is not None:
            raise coded(
                "INPUT-CONFLICT",
                f"{name} is given by both {flag} and --udp-param; use only one.",
            )
    if udp_crop_aoi and "spatial_extent" in user:
        raise coded(
            "INPUT-CONFLICT",
            "spatial_extent is given by both --udp-crop-aoi and --udp-param; use only one.",
        )

    extra = dict(user)
    if udp_crop_aoi:
        if aoi_bbox is None:
            raise coded("USAGE-INVALID", "--udp-crop-aoi needs an area (--bbox/--point/--aoi).")
        extra["spatial_extent"] = oc.bbox_extent(aoi_bbox)
    validated = False
    reason: str | None = None
    if extra:
        namespace = process_namespace or oc.OFFICIAL_PROCESS_NAMESPACE
        known, reason = fetch_udp_parameters(namespace)
        if known is None:
            logger.warning(
                "Cannot validate the process parameters (%s); %s passed on unvalidated.",
                reason, ", ".join(extra),
            )
        else:
            oc.validate_udp_params(extra, known)
            validated = True

    def _pick(key: str, name: str, default: int) -> int:
        value = given[key]
        if value is None:
            value = user.get(name, default)
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    out: dict[str, Any] = {
        "udp_params_user": user,
        "udp_crop_aoi": bool(udp_crop_aoi),
        "udp_params_validated": validated if extra else None,
        "job_options": options,
    }
    if extra and not validated:
        out["udp_params_validation_note"] = f"not validated: {reason}"
    for name, (_flag, key, default) in oc.DEDICATED_UDP_PARAMS.items():
        out[key] = _pick(key, name, default)
    return out


def submit(
    *,
    manifest: str | Path,
    start: str | None = None,
    end: str | None = None,
    bbox: Sequence[float] | None = None,
    point: Sequence[float] | None = None,
    aoi: str | Path | None = None,
    track: int | None = None,
    burst_id: int | None = None,
    sub_swath: str | None = None,
    polarisation: str = "VV",
    max_temporal_baseline: int = 24,
    connections: int = 2,
    bridge: bool = True,
    max_bridge_days: int = DEFAULT_MAX_BRIDGE_DAYS,
    credits_per_pair: float | None = None,
    credit_reference: str | Path | None = None,
    max_credits: float | None = None,
    max_pairs_per_job: int | None = None,
    rlooks: int | None = None,
    alooks: int | None = None,
    coh_window_rg: int | None = None,
    coh_window_az: int | None = None,
    udp_params: dict[str, Any] | Sequence[str] | None = None,
    udp_crop_aoi: bool = False,
    job_options: dict[str, Any] | Sequence[str] | None = None,
    start_delay: float | None = None,
    auth_timeout: float | None = None,
    process_id: str | None = None,
    process_namespace: str | None = None,
    dry_run: bool = False,
    no_start: bool = False,
    overwrite: bool = False,
    resume: bool = False,
    retry: bool = False,
    connection: Any = None,
    selection: dict[str, Any] | None = None,
    records: list[dict[str, Any]] | None = None,
    months: Sequence[int] | str | None = None,
    min_interval: int | None = None,
    date_step: int | None = None,
    long_baselines: Sequence[int] | str | None = None,
    long_tolerance: int | None = None,
    require_connected: bool = False,
    wait_for_slot: bool = False,
) -> dict[str, Any]:
    """Generate SBAS pairs and submit CDSE openEO batch jobs, or resume/retry a manifest.

    A fresh submission needs ``start``, ``end``, one of ``bbox`` / ``point`` / ``aoi``,
    ``track``, ``burst_id`` and ``sub_swath``. With ``resume=True`` or ``retry=True`` only
    ``manifest`` is needed; options they would not use (``dry_run``, ``max_credits``,
    ``overwrite``, period, area, burst, pairing options, ...) raise ``INPUT-CONFLICT``
    before any login. With ``dry_run=True`` the pairs are written to the manifest and
    nothing is submitted (no login). Use :func:`suggest_submission` to get a suggested
    burst first.

    SkyInSAR does not restrict the process: ``udp_params`` (a dict, or ``["NAME=VALUE"]``)
    sets any parameter of the UDP, ``udp_crop_aoi=True`` passes the AOI bounding box as
    ``spatial_extent`` and ``job_options`` goes to ``create_job(job_options=...)``. The
    values override SkyInSAR's defaults (``rlooks`` 4, ``alooks`` 1, ``coh_window_rg`` 10,
    ``coh_window_az`` 2); ``InSAR_pairs``, ``burst_id``, ``sub_swath`` and ``polarization``
    are computed by SkyInSAR and cannot be set this way, and a parameter given by both a
    dedicated keyword and ``udp_params`` is an ``INPUT-CONFLICT``. What the user gave and
    what was sent are recorded in the manifest (``udp_params_user``,
    ``udp_params_effective``, ``job_options``) and reused by ``resume`` and ``retry``.
    See :func:`prepare_udp_options`.

    ``selection`` is the provenance record stored in the manifest (see
    :func:`build_selection`); without it a ``"manual"`` record is written. ``records``
    optionally supplies already fetched catalogue records and skips the query.

    The pair network is planned before anything is paid for: with ``bridge=True`` (default)
    bridge pairs up to ``max_bridge_days`` connect separate groups of dates and give every
    date two pairs where possible (see :func:`skyinsar.network.plan_network`). The plan,
    with the credit estimate, is stored as ``request.network_plan`` and returned as
    ``network_plan``. ``max_credits`` stops with ``SUBMIT-OVER-BUDGET`` when the estimate
    is higher; the rate comes from ``credits_per_pair``, ``credit_reference`` or a
    ``jobs*.json`` with recorded costs in the working directory or next to ``manifest``.

    Optional date thinning (all off by default) happens before the pairs are generated:
    ``months`` keeps only acquisitions in those calendar months (``[4, 5, 6]`` or
    ``"4,5,6"``); ``min_interval`` keeps the earliest date and then each next date at least
    that many days later; ``date_step`` keeps every Nth date (after the month filter;
    exclusive with ``min_interval``, ``INPUT-CONFLICT``). ``long_baselines`` (days, for
    example ``[90, 365]``) adds, for each selected date and target, a pair to the nearest
    later selected date within ``long_tolerance`` days of the target; ``long_tolerance`` is
    required with it. ``require_connected=True`` stops before the manifest is written when
    the final network has more than one component (``SUBMIT-NOT-CONNECTED``). The used
    thinning is recorded as ``request.date_selection`` and the manifest keeps the selected
    dates and pairs, which ``resume`` and ``retry`` reuse unchanged. The network plan always
    carries a per-year table (``yearly``).

    The backend limits how many jobs of one account run or wait at the same time and names
    the limit only when it refuses a job. By default the refusal ends the call with
    ``SUBMIT-JOB-LIMIT``; the manifest then holds what was sent, and ``resume`` continues.
    ``wait_for_slot=True`` (also with ``resume`` and ``retry``; not with ``no_start``)
    waits for a free place instead and sends the remaining jobs. A named limit is recorded
    as ``request.job_limit`` and used to warn before later submissions. Only one
    submission, resume or retry can work on a manifest at a time (``MANIFEST-BUSY``).

    Returns
    -------
    dict
        ``mode`` is ``"submit"``, ``"dry-run"``, ``"resume"`` or ``"retry"``; the other
        keys equal the CLI ``--json`` payload of that mode (``manifest``, ``num_pairs``,
        ``jobs`` / ``num_jobs`` / ``retried`` / ``new_jobs`` ...).

    Raises
    ------
    UsageError
        Missing or inconsistent input.
    FileExistsError
        ``manifest`` exists on a fresh submission and ``overwrite`` is False.
    """
    from skyinsar import openeo_client as oc

    if resume and retry:
        raise coded("INPUT-CONFLICT", "resume and retry are mutually exclusive.")
    if wait_for_slot and no_start:
        raise coded(
            "INPUT-CONFLICT",
            "wait_for_slot (--wait-for-slot) has nothing to wait for with no_start "
            "(--no-start).",
        )
    thinning_given = (
        months is not None or min_interval is not None or date_step is not None
        or long_baselines is not None or long_tolerance is not None or require_connected
    )
    if (resume or retry) and thinning_given:
        raise coded(
            "INPUT-CONFLICT",
            "resume and retry reuse the dates and pairs recorded in the manifest; date "
            "thinning, long baselines and --require-connected cannot be given here.",
        )
    delay = oc.DEFAULT_START_DELAY if start_delay is None else start_delay

    if resume or retry:
        if (udp_params or job_options or udp_crop_aoi
                or any(v is not None for v in (rlooks, alooks, coh_window_rg, coh_window_az))):
            raise coded(
                "INPUT-CONFLICT",
                "resume and retry reuse the UDP parameters and job options recorded in the "
                "manifest; they cannot be changed here.",
            )
        # Everything else would be silently ignored; refuse it before any login or job.
        ignored = [
            name
            for name, value, default in (
                ("dry_run", dry_run, False),
                ("max_credits", max_credits, None),
                ("overwrite", overwrite, False),
                ("start", start, None),
                ("end", end, None),
                ("bbox", bbox, None),
                ("point", point, None),
                ("aoi", aoi, None),
                ("track", track, None),
                ("burst_id", burst_id, None),
                ("sub_swath", sub_swath, None),
                ("polarisation", polarisation, "VV"),
                ("max_temporal_baseline", max_temporal_baseline, 24),
                ("connections", connections, 2),
                ("bridge", bridge, True),
                ("max_bridge_days", max_bridge_days, DEFAULT_MAX_BRIDGE_DAYS),
                ("credits_per_pair", credits_per_pair, None),
                ("credit_reference", credit_reference, None),
                ("process_id", process_id, None),
                ("process_namespace", process_namespace, None),
                ("selection", selection, None),
                ("records", records, None),
                ("max_pairs_per_job", max_pairs_per_job if retry else None, None),
            )
            if value is not default and value != default
        ]
        # the CLI passes the process defaults explicitly
        if process_id == oc.OFFICIAL_PROCESS_ID and "process_id" in ignored:
            ignored.remove("process_id")
        if process_namespace == oc.OFFICIAL_PROCESS_NAMESPACE and "process_namespace" in ignored:
            ignored.remove("process_namespace")
        if ignored:
            mode = "resume" if resume else "retry"
            raise coded(
                "INPUT-CONFLICT",
                f"{mode} does not use {', '.join(ignored)}; nothing was submitted.",
                hint=_RESUME_HINT,
            )
        manifest_path = _require_manifest(manifest)
        with oc.manifest_lock(manifest_path):
            conn = _connection(connection, auth_timeout)
            if resume:
                if not no_start:
                    _warn_resume_limit(conn, manifest_path, max_pairs_per_job, wait_for_slot)
                with (
                    _job_limit_report(manifest_path, waiting=wait_for_slot),
                    _remote("Resuming jobs"),
                ):
                    res = oc.resume_jobs(
                        conn,
                        manifest_path,
                        start=not no_start,
                        start_delay=delay,
                        max_pairs_per_job=max_pairs_per_job,
                        wait_for_slot=wait_for_slot,
                    )
                return {
                    "mode": "resume",
                    "manifest": res["manifest_path"],
                    "started_existing": res["started_existing"],
                    "created_new": res["created_new"],
                    "total_jobs": len(res["manifest"].get("jobs", [])),
                    **{k: res[k] for k in ("already_started", "not_started") if res.get(k)},
                }
            with (
                _job_limit_report(manifest_path, retry=True, waiting=wait_for_slot),
                _remote("Retrying failed jobs"),
            ):
                res = oc.retry_failed_jobs(
                    conn,
                    manifest_path,
                    start=not no_start,
                    start_delay=delay,
                    wait_for_slot=wait_for_slot,
                )
            return {
                "mode": "retry",
                "manifest": res["manifest_path"],
                "retried": res["retried"],
                "new_jobs": res["new_jobs"],
            }

    required = {
        "start": start,
        "end": end,
        "track": track,
        "burst_id": burst_id,
        "sub_swath": sub_swath,
        "manifest": manifest,
    }
    missing = [name for name, val in required.items() if val is None]
    if bbox is None and point is None and aoi is None:
        missing.insert(2, "bbox/point/aoi")
    if missing:
        raise coded(
            "SUBMIT-ARGS-MISSING",
            f"Missing required argument(s) for fresh submission: {', '.join(missing)}.",
        )
    assert start is not None and end is not None  # for type checkers
    start, end = check_period(start, end)
    assert track is not None and burst_id is not None and sub_swath is not None

    manifest_path = Path(manifest)
    if manifest_path.exists() and not overwrite:
        raise coded(
            "MANIFEST-EXISTS",
            f"Manifest already exists: {manifest_path}. "
            "Pass overwrite=True to replace it, or use resume / retry.",
        )

    thin_dates([], months=months, min_interval=min_interval, date_step=date_step,
               long_baselines=long_baselines, long_tolerance=long_tolerance)  # validate early
    aoi_record = resolve_aoi(bbox=bbox, point=point, aoi=aoi)
    udp_opts = prepare_udp_options(
        udp_params=udp_params,
        udp_crop_aoi=udp_crop_aoi,
        job_options=job_options,
        rlooks=rlooks,
        alooks=alooks,
        coh_window_rg=coh_window_rg,
        coh_window_az=coh_window_az,
        process_namespace=process_namespace,
        aoi_bbox=aoi_bounds(aoi_record),
    )
    cat_report: dict[str, Any] = {}
    if records is None:
        records = oc.query_burst_acquisitions(
            start, end, polarisation, aoi_wkt(aoi_record), report=cat_report
        )
    all_dates = oc.filter_bursts(records, track, burst_id, sub_swath)
    if len(all_dates) < 2:
        raise coded("INPUT-FEW-ACQUISITIONS", "Fewer than two acquisitions found for this burst.")
    dates, date_selection, longs = thin_dates(
        all_dates, months=months, min_interval=min_interval, date_step=date_step,
        long_baselines=long_baselines, long_tolerance=long_tolerance,
    )
    if len(dates) < 2:
        raise coded(
            "INPUT-FEW-ACQUISITIONS",
            f"Fewer than two acquisitions remain after date selection ({len(dates)} of "
            f"{len(all_dates)}).",
        )

    directions = {
        r.get("OrbitDirection")
        for r in records
        if r.get("BurstId") == burst_id and r.get("RelativeOrbitNumber") == track
    }
    direction = (directions.pop() if len(directions) == 1 else "unknown").lower()
    rate, scale, rate_source = _discover_rate_full(
        credits_per_pair, credit_reference, manifest_path
    )
    pairs, max_pairs, groups, network_plan = _plan_pairs(
        dates,
        max_temporal_baseline,
        connections,
        max_pairs_per_job,
        bridge=bridge,
        max_bridge_days=max_bridge_days,
        rate=rate,
        rate_source=rate_source,
        scale=scale,
        available_dates=all_dates,
        long_baselines=longs,
        long_tolerance=long_tolerance,
        require_connected=require_connected,
        date_selection=date_selection,
    )
    check_budget(network_plan["credits_estimate"], max_credits)

    sel = dict(selection) if selection else {
        "method": "manual",
        "ranking": None,
        "candidates": None,
        "confirmation": "none",
        "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    if not sel.get("chosen"):
        sel["chosen"] = {
            "track": int(track),
            "direction": direction.upper(),
            "swath": sub_swath.upper(),
            "burst_id": int(burst_id),
        }

    from skyinsar import __version__

    request = {
        "start": start,
        "end": end,
        "bbox": aoi_bounds(aoi_record),
        "aoi": aoi_record,
        "polarisation": polarisation.upper(),
        "track": int(track),
        "burst_id": int(burst_id),
        "sub_swath": sub_swath.upper(),
        "max_temporal_baseline": int(max_temporal_baseline),
        "connections": int(connections),
        "bridge": bool(bridge),
        "max_bridge_days": int(max_bridge_days),
        "max_pairs_per_job": max_pairs,
        **udp_opts,
        "process_id": process_id or oc.OFFICIAL_PROCESS_ID,
        "process_namespace": process_namespace or oc.OFFICIAL_PROCESS_NAMESPACE,
        "skyinsar_version": __version__,
        "direction": direction,
        "dates": dates,
        "pairs": pairs,
        "network_plan": network_plan,
        "selection": sel,
    }
    if date_selection is not None or longs:
        request["date_selection"] = {
            **(date_selection or {}),
            "long_baselines": longs,
            "long_tolerance": None if longs is None else int(long_tolerance or 0),
        }
    request["udp_params_effective"] = oc.build_udp_params(
        burst_id=burst_id,
        polarisation=request["polarisation"],
        sub_swath=request["sub_swath"],
        group_pairs=None,
        rlooks=request["rlooks"],
        alooks=request["alooks"],
        coh_window_rg=request["coh_window_rg"],
        coh_window_az=request["coh_window_az"],
        extra=oc.request_udp_extra(request),
    )

    known_limit = _known_job_limit(manifest_path)
    if known_limit is not None:
        request["job_limit"] = known_limit

    if dry_run:
        with oc.manifest_lock(manifest_path):  # not under a submission that is waiting
            _backup_manifest(manifest_path)
            oc.save_manifest(manifest_path, [], request)
        if not no_start:
            _warn_job_limit(
                known_limit, len(groups), manifest=manifest_path,
                wait_for_slot=wait_for_slot, preview=True,
            )
        return {
            "mode": "dry-run",
            "manifest": str(manifest_path),
            "direction": direction,
            "num_dates": len(dates),
            "num_pairs": len(pairs),
            "num_jobs": len(groups),
            "group_sizes": [len(g) for g in groups],
            "network_plan": network_plan,
            "udp_params_effective": request["udp_params_effective"],
            "job_options": request["job_options"],
            **({"catalogue": cat_report} if cat_report else {}),
        }

    bridge_set = [list(p) for p in network_plan["bridge_pairs"]]
    long_set = [list(p) for p in network_plan.get("long_pairs", [])]
    for message in network_plan["warnings"]:  # before anything is paid for
        if message not in _SHOWN_WARNINGS.get():
            logger.warning("%s", message)
    with oc.manifest_lock(manifest_path):
        # checked again under the lock: another submission may just have written it
        if manifest_path.exists() and not overwrite:
            raise coded("MANIFEST-EXISTS", f"Manifest already exists: {manifest_path}.")
        conn = _connection(connection, auth_timeout)
        if not no_start:
            _warn_job_limit(
                known_limit, len(groups), manifest=manifest_path,
                connection=conn, wait_for_slot=wait_for_slot,
            )
        _backup_manifest(manifest_path)
        with (
            _job_limit_report(manifest_path, waiting=wait_for_slot),
            _remote("Submitting jobs"),
        ):
            submitted = oc.submit_job_groups(
                conn,
                groups,
                manifest_path=manifest_path,
                request=request,
                start=not no_start,
                start_delay=delay,
                wait_for_slot=wait_for_slot,
                extra_fields=lambda group: {
                    "bridge_pairs": [p for p in group if p in bridge_set],
                    **(
                        {"long_pairs": [p for p in group if p in long_set]}
                        if long_set
                        else {}
                    ),
                },
            )
    return {
        "mode": "submit",
        "manifest": str(manifest_path),
        "direction": direction,
        "num_dates": len(dates),
        "num_pairs": len(pairs),
        "network_plan": network_plan,
        "udp_params_effective": request["udp_params_effective"],
        "job_options": request["job_options"],
        "jobs": submitted,
        **({"catalogue": cat_report} if cat_report else {}),
    }


def status(
    manifest: str | Path,
    *,
    logs: bool = False,
    wait: bool = False,
    poll_seconds: float = 60.0,
    timeout: float | None = None,
    auth_timeout: float | None = None,
    connection: Any = None,
    on_poll: Callable[[Any], None] | None = None,
) -> dict[str, Any]:
    """Status of the active jobs in ``manifest``.

    Jobs on the backend are not changed; the credits and usage it reports are recorded in
    the manifest.

    Returns the report dict: ``manifest_path``, ``jobs`` (one row per active job with
    ``job_id``, ``status``, ``pairs_count``, ``costs`` in credits or None, ``usage``, ...),
    ``counts``, ``total_credits`` (None when the backend reports no costs),
    ``credits_reported`` (number of jobs with costs) and ``exit_code``
    (0 all finished, 1 a job failed, 4 jobs still pending). With ``wait=True`` the
    call polls every ``poll_seconds`` until all jobs reach a terminal state or
    ``timeout`` seconds pass; ``on_poll(progress)`` is then called after each polling round.
    """
    from skyinsar import openeo_client as oc

    manifest_path = _require_manifest(manifest)
    conn = _connection(connection, auth_timeout)
    with _remote("Reading job status"):
        return oc.get_jobs_status(
            conn,
            manifest_path,
            include_logs=logs,
            wait=wait,
            poll_seconds=poll_seconds,
            timeout_seconds=timeout,
            on_poll=on_poll,
        )


def download(
    manifest: str | Path,
    output_dir: str | Path,
    *,
    wait: bool = False,
    poll_seconds: float = 60.0,
    timeout: float | None = None,
    auth_timeout: float | None = None,
    connection: Any = None,
    notify: Callable[[str], None] | None = None,
    progress: Callable[[int, int, str], None] | None = None,
    on_poll: Callable[[Any], None] | None = None,
    max_retries: int | None = None,
) -> dict[str, Any]:
    """Download finished job products idempotently and atomically.

    Jobs that are not finished are skipped (reported through ``notify`` or the log).
    ``progress(done, total, job_id)`` is called after each downloaded job and
    ``on_poll(progress)`` after each polling round with ``wait=True``; ``progress`` is a
    ``skyinsar.openeo_client.JobProgress`` (``counts`` per state, ``done``, ``total``,
    ``elapsed`` seconds).

    With ``wait=True`` a job that fails on the server is re-submitted automatically, at
    most ``max_retries`` times per job lineage (default 1, ``0`` turns it off): its pairs
    go out again as smaller jobs (``superseded_by`` in the manifest) and the replacements
    are waited for and downloaded. Permanent causes (credits, authentication, invalid
    process parameters) are not retried, and neither is a retry that would exceed 25 % of
    the credits of the original submission. ``notify`` receives one line per decision.

    Returns
    -------
    dict
        ``manifest``, ``output_dir``, ``downloaded``, ``skipped``, ``total_credits``,
        ``jobs`` (one row per active job), ``auto_retries`` (jobs re-submitted
        automatically) and ``exit_code`` (0 all finished, 1 a job failed, 4 jobs pending).
    """
    from skyinsar import openeo_client as oc

    manifest_path = _require_manifest(manifest)
    doc = oc.load_manifest(manifest_path)
    job_ids = [j["job_id"] for j in oc.active_jobs(doc)]
    if not job_ids:
        raise coded("MANIFEST-NO-JOBS", "The manifest lists no active jobs.")

    conn = _connection(connection, auth_timeout)
    auto_retries: list[dict[str, Any]] = []
    with _remote("Reading job status"):
        if wait:
            waited = oc.wait_and_retry_jobs(
                conn,
                manifest_path,
                max_retries=oc.DEFAULT_MAX_AUTO_RETRIES if max_retries is None else max_retries,
                poll_seconds=poll_seconds,
                timeout_seconds=timeout,
                on_poll=on_poll,
                notify=notify,
            )
            statuses = waited["statuses"]
            auto_retries = waited["retries"]
            job_ids = [j["job_id"] for j in oc.active_jobs(oc.load_manifest(manifest_path))]
        else:
            statuses = {
                jid: oc.with_retry(
                    lambda j=jid: conn.job(j).status(),
                    operation=f"job.status({jid})",
                )
                for jid in job_ids
            }

    usage = oc.collect_job_usage(conn, manifest_path, job_ids)
    total_downloaded = 0
    total_skipped = 0
    per_job: list[dict[str, Any]] = []
    for jid in job_ids:
        st = statuses.get(jid, "unknown")
        if st != "finished":
            message = f"Skipped {jid}: {st}"
            if notify is not None:
                notify(message)
            else:
                logger.warning(message)
            per_job.append(
                {
                    "job_id": jid,
                    "status": st,
                    "downloaded": 0,
                    "skipped": 0,
                    "costs": (usage.get(jid) or {}).get("costs"),
                }
            )
            continue
        with _remote(f"Downloading results of job {jid}"):
            res = oc.download_job_results(conn, jid, output_dir)
        total_downloaded += res["downloaded"]
        total_skipped += res["skipped"]
        if progress is not None:
            progress(len(per_job) + 1, len(job_ids), jid)
        per_job.append({"status": st, **res, "costs": (usage.get(jid) or {}).get("costs")})

    if any(s in oc.FAILED_STATUSES for s in statuses.values()):
        code = EXIT_ERROR
    elif any(s not in oc.TERMINAL_STATUSES for s in statuses.values()):
        code = EXIT_PENDING
    else:
        code = EXIT_OK

    return {
        "manifest": str(manifest_path),
        "output_dir": str(output_dir),
        "downloaded": total_downloaded,
        "skipped": total_skipped,
        "total_credits": oc.total_credits(
            [{"costs": (usage.get(j) or {}).get("costs")} for j in job_ids]
        )[0],
        "jobs": per_job,
        "auto_retries": auto_retries,
        "exit_code": code,
    }


# ---------------------------------------------------------------------------
# Local (MintPy)
# ---------------------------------------------------------------------------


def build(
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
    command: list[str] | None = None,
    manifest: str | Path | None = None,
    drop_disconnected: bool = False,
    quality: bool = True,
    drop_min_coherence: float | None = None,
    drop_max_closure_frac: float | None = None,
    ref_lalo: Sequence[float] | None = None,
    min_unw_ratio: float | None = None,
    mintpy_options: dict[str, Any] | None = None,
    loop_rms_threshold: float | None = None,
    loop_coh_min: float | None = None,
    max_dem_nan_fraction: float | None = None,
) -> dict[str, Any]:
    """Build ``inputs/ifgramStack.h5``, ``inputs/geometryGeo.h5`` and ``mintpy.cfg``.

    Thin wrapper over :func:`skyinsar.writer.build_stack`. Returns its result dict:
    ``ifgram_stack``, ``geometry_geo``, ``config``, ``build_record`` (paths) and
    ``record`` (step timings, pair/date counts, grid shape, ``network``, ...).

    ``record["network"]`` summarises the interferogram network: pairs missing compared
    with ``manifest`` (the ``jobs.json``; found next to ``input_dir`` or in its parent
    when not given), dates without interferograms, dates with a single one, the connected
    groups of dates, what ``drop_disconnected`` removed, and ``warnings``. Pairs that
    form more than one group of dates raise ``NETWORK-DISCONNECTED`` unless
    ``drop_disconnected=True`` keeps only the largest group.

    ``record["quality"]`` summarises the per-pair and per-triplet quality metrics that are
    also written to ``quality.json`` / ``quality.csv`` (``quality=False`` skips them).
    ``drop_min_coherence`` and ``drop_max_closure_frac`` are an optional, default-off
    screening that sets ``dropIfgram`` to False for failing pairs, never at the cost of
    a connected network. Both values are fractions in [0, 1].

    ``loop_rms_threshold`` (rad, default 1.5) and ``loop_coh_min`` (default 0.5) change the
    loop-closure suggestion of the quality report (not the data); ``max_dem_nan_fraction``
    (default 0.05) is the largest share of valid-phase pixels without a DEM height.

    ``ref_lalo=(lat, lon)`` fixes the MintPy reference point (``mintpy.reference.lalo``);
    it must lie on the stack grid (``REF-OUTSIDE-GRID``) and on a pixel with valid phase in
    all pairs kept in the network (MintPy's own rule; ``REF-INVALID-PIXEL``). The default
    keeps ``auto``. ``record["reference"]`` holds the mode and, for a user point, the pixel
    and its valid pair count.

    ``min_unw_ratio`` is a valid-interferogram count rule (Morishita et al. 2020), off by
    default (0): a pixel is kept only if its number of kept interferograms with valid
    unwrapped phase is greater than ``int(min_unw_ratio * number of dates)``; the others are set to
    no-data in every pair (Morishita et al. 2020 use 1.0 for the inversion and 1.5 for the mask,
    C-band). The numbers are in ``record["unw_count_mask"]``.

    ``mintpy_options`` (``{"networkInversion.minTempCoh": 0.8}``; the ``mintpy.`` prefix is
    optional) sets any MintPy option in ``mintpy.cfg``: the value replaces SkyInSAR's line
    for the same key (``network.excludeDate12`` is merged with the screened pairs). Keys are
    checked against the installed MintPy's
    ``smallbaselineApp.cfg`` (``USAGE-INVALID`` for an unknown key, with close matches).
    ``record["mintpy_options_user"]`` and ``record["mintpy_options_effective"]`` hold what
    was asked and what ``mintpy.cfg`` contains.

    Raises
    ------
    FileExistsError
        Outputs exist and ``overwrite`` is False.
    ValueError, LookupError, FileNotFoundError, RuntimeError
        Input or data problems (for example a DEM NaN fraction above the guard).
    """
    from skyinsar.writer import build_stack

    with _remote("Fetching orbit, DEM or catalogue data"):
        return build_stack(
            input_dir=input_dir,
            output_dir=output_dir,
            dem=dem,
            orbit_dir=orbit_dir,
            cache_dir=cache_dir,
            overwrite=overwrite,
            offline=offline,
            burst_id=burst_id,
            sub_swath=sub_swath,
            polarisation=polarisation,
            ref_date=ref_date,
            dem_datum=dem_datum,
            command=command,
            manifest=manifest,
            drop_disconnected=drop_disconnected,
            quality=quality,
            drop_min_coherence=drop_min_coherence,
            drop_max_closure_frac=drop_max_closure_frac,
            ref_lalo=None if ref_lalo is None else (float(ref_lalo[0]), float(ref_lalo[1])),
            **({} if min_unw_ratio is None else {"min_unw_ratio": min_unw_ratio}),
            mintpy_options=mintpy_options,
            loop_rms_threshold=loop_rms_threshold,
            loop_coh_min=loop_coh_min,
            **(
                {}
                if max_dem_nan_fraction is None
                else {"max_dem_nan_fraction": float(max_dem_nan_fraction)}
            ),
        )


def mintpy_command(
    config_name: str = DEFAULT_CONFIG_NAME,
    *,
    start: str | None = None,
    end: str | None = None,
    dostep: str | None = None,
    python: str | None = None,
) -> list[str]:
    """Return the argument list that runs MintPy's ``smallbaselineApp`` with this interpreter."""
    if dostep and (start or end):
        raise coded("INPUT-CONFLICT", "dostep cannot be combined with start or end.")
    cmd = [python or sys.executable, "-m", MINTPY_MODULE, config_name]
    if dostep:
        cmd += ["--dostep", dostep]
    if start:
        cmd += ["--start", start]
    if end:
        cmd += ["--end", end]
    return cmd


def _mintpy_available() -> bool:
    try:
        return importlib.util.find_spec(MINTPY_MODULE) is not None
    except (ImportError, ValueError):
        return False


def _stop_process(proc: Any) -> None:
    try:
        proc.terminate()
        proc.wait(timeout=10)
    except Exception:  # pragma: no cover - best effort cleanup
        try:
            proc.kill()
        except Exception:
            pass


EARTHDATA_HOST = "urs.earthdata.nasa.gov"


def _netrc_candidates() -> list[Path]:
    """The netrc file MintPy's OPERA download reads: ``~/.netrc`` (``netrc.netrc()`` default)."""
    return [Path.home() / ".netrc"]


def _netrc_has_machine(path: Path, host: str) -> bool:
    """True when ``path`` has a ``machine <host>`` entry. Values are never returned."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    tokens: list[str] = []
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        tokens.extend(line.split())
    return any(
        tok == "machine" and i + 1 < len(tokens) and tokens[i + 1] == host
        for i, tok in enumerate(tokens)
    )


def _check_opera_requirements(config: Path, method: str) -> None:
    """Raise a coded error when the OPERA correction cannot run (no secret is reported)."""
    import importlib.util

    missing = [m for m in ("asf_search", "fsspec") if importlib.util.find_spec(m) is None]
    if missing:
        raise coded(
            "RUN-TROPO-OPERA-DEPS",
            f"{config.name} uses troposphericDelay.method = {method} (NASA OPERA) but the "
            f"Python package(s) {', '.join(missing)} are not installed. Install them with "
            "`pip install asf_search fsspec` or rebuild with "
            "--mintpy-opt troposphericDelay.method=pyaps|no.",
        )
    candidates = _netrc_candidates()
    if any(p.is_file() and _netrc_has_machine(p, EARTHDATA_HOST) for p in candidates):
        return
    where = ", ".join(str(p) for p in candidates)
    raise coded(
        "RUN-TROPO-NO-EARTHDATA",
        f"{config.name} uses troposphericDelay.method = {method} (NASA OPERA) but no "
        f"`machine {EARTHDATA_HOST}` entry was found in the netrc file ({where}). Create a "
        "free Earthdata account at https://urs.earthdata.nasa.gov, add `machine "
        f"{EARTHDATA_HOST} login USER password PASSWORD` to ~/.netrc (chmod 600), or rebuild "
        "with --mintpy-opt troposphericDelay.method=pyaps|no.",
    )


def _check_tropo_credentials(config: Path) -> None:
    """Stop before MintPy when the selected tropospheric method lacks its credentials.

    ``pyaps`` (ERA5) needs Copernicus CDS credentials; ``opera`` needs the ``asf_search``
    and ``fsspec`` packages and a NASA Earthdata entry in the netrc file.
    """
    method = effective_config_options(config).get("mintpy.troposphericDelay.method", "")
    if method.lower() == "opera":
        _check_opera_requirements(config, method)
        return
    if method.lower() not in ("pyaps", "auto"):
        return
    if os.environ.get("CDSAPI_URL") and os.environ.get("CDSAPI_KEY"):
        return
    rc = Path(os.environ.get("CDSAPI_RC", Path.home() / ".cdsapirc"))
    if rc.is_file():
        return
    raise coded(
        "RUN-TROPO-NO-CDS",
        f"{config.name} uses troposphericDelay.method = {method} (ERA5 via PyAPS) but no "
        f"Copernicus CDS credentials were found ({rc} missing, CDSAPI_URL/CDSAPI_KEY unset). "
        "Create ~/.cdsapirc (https://cds.climate.copernicus.eu/how-to-api) or rebuild with "
        "--mintpy-opt troposphericDelay.method=no.",
    )


_MINTPY_STEPS_BEFORE_UNWRAP = (
    "load_data",
    "modify_network",
    "reference_point",
    "quick_overview",
)
_MINTPY_UNWRAP_STEPS = ("correct_unwrap_error", "invert_network")


def _check_unwrap_error_input(
    config: Path, *, start: str | None, end: str | None, dostep: str | None
) -> None:
    """Stop before MintPy when unwrapping-error correction lacks ``connectComponent``."""
    method = effective_config_options(config).get("mintpy.unwrapError.method", "")
    if is_unset_value(method):
        return
    if dostep:
        if dostep not in _MINTPY_UNWRAP_STEPS:
            return
    else:
        early = _MINTPY_STEPS_BEFORE_UNWRAP + _MINTPY_UNWRAP_STEPS
        if end in _MINTPY_STEPS_BEFORE_UNWRAP or (start and start not in early):
            return
    stack = config.parent / "inputs" / "ifgramStack.h5"
    if not stack.is_file():
        return
    import h5py

    with h5py.File(stack, "r") as f:
        if "connectComponent" in f:
            return
    raise coded(
        "USAGE-INVALID",
        f"{config.name} sets unwrapError.method = {method}, but inputs/ifgramStack.h5 has no "
        "connectComponent dataset, which MintPy's unwrapping-error correction reads.",
        hint="Set mintpy.unwrapError.method = no in mintpy.cfg (or rebuild without that "
        "--mintpy-opt).",
    )


def run_mintpy(
    build_dir: str | Path,
    *,
    start: str | None = None,
    end: str | None = None,
    dostep: str | None = None,
    dry_run: bool = False,
    stream: bool | TextIO = True,
    log: bool = True,
) -> dict[str, Any]:
    """Run MintPy's ``smallbaselineApp`` on a directory produced by :func:`build`.

    MintPy is started as ``<python> -m mintpy.cli.smallbaselineApp mintpy.cfg`` with the
    current interpreter and the build directory as working directory. Console output is
    echoed to ``stream`` (``True`` = ``sys.stdout``, ``False`` = silent, or any text
    file object) and appended to ``<build_dir>/skyinsar_run.log`` when ``log`` is true.
    Plotting inside MintPy uses the non-interactive ``Agg`` backend.

    Parameters
    ----------
    build_dir : Directory holding ``mintpy.cfg`` and ``inputs/``.
    start, end : First and last MintPy step (``--start`` / ``--end``), for example
        ``"load_data"`` and ``"modify_network"``.
    dostep : Run a single MintPy step (``--dostep``); exclusive with ``start``/``end``.
    dry_run : Only build and return the command; run nothing and write no log.

    Returns
    -------
    dict
        ``command`` (argument list), ``cwd``, ``dry_run``, ``returncode`` (None for a
        dry run), ``log_file`` (path or None), ``duration_s`` and ``velocity`` (path of
        ``velocity.h5`` if it exists afterwards, else None), ``start_step`` (the first
        MintPy step; ``modify_network`` when ``inputs/ifgramStack.h5`` and
        ``geometryGeo.h5`` exist and no ``start``/``dostep`` was given, so the no-op
        ``load_data`` step and its warnings are skipped) and ``reference`` (the reference
        point MintPy stored, ``{"lat", "lon", "y", "x", "file"}``, or None).

    Raises
    ------
    UsageError
        ``build_dir``, ``mintpy.cfg`` or ``inputs/`` missing, or conflicting step options.
    MintPyNotInstalledError
        MintPy cannot be imported (``pip install "skyinsar[mintpy]"`` or use conda).
    UsageError
        ``unwrapError.method`` is set but the stack has no ``connectComponent`` dataset.
    MintPyError
        MintPy exited with a non-zero status.
    KeyboardInterrupt
        Interrupted; the MintPy child process is terminated first.
    """
    root = Path(build_dir)
    if not root.is_dir():
        raise coded("RUN-DIR-MISSING", f"Build directory not found: {root}")
    config = root / DEFAULT_CONFIG_NAME
    if not config.is_file():
        raise coded(
            "CFG-MISSING",
            f"{DEFAULT_CONFIG_NAME} not found in {root}. Run 'skyinsar build' first "
            "(or pass the build output directory).",
        )
    if not (root / "inputs").is_dir():
        raise coded(
            "RUN-INPUTS-MISSING",
            f"inputs/ directory not found in {root}. Run 'skyinsar build' first.",
        )

    # Inputs built by `skyinsar build` are complete, so MintPy's load_data step has nothing
    # to load; run from modify_network on (load_data would only print "No data files
    # found" warnings because the template carries no load paths). An explicit
    # start/end/dostep is respected.
    prebuilt = (root / "inputs" / "ifgramStack.h5").is_file() and (
        root / "inputs" / "geometryGeo.h5"
    ).is_file()
    auto_start = prebuilt and not dostep and not start and end != "load_data"
    if auto_start:
        start = "modify_network"
    command = mintpy_command(DEFAULT_CONFIG_NAME, start=start, end=end, dostep=dostep)
    result: dict[str, Any] = {
        "command": command,
        "cwd": str(root),
        "dry_run": bool(dry_run),
        "returncode": None,
        "log_file": None,
        "duration_s": 0.0,
        "velocity": None,
        "start_step": start,
        "reference": None,
    }
    if dry_run:
        return result

    if not _mintpy_available():
        raise MintPyNotInstalledError(
            "MintPy is not installed in this Python environment. Install it with "
            "pip install \"skyinsar[mintpy]\" or use a conda environment "
            "(conda install -c conda-forge mintpy)."
        )

    _check_unwrap_error_input(config, start=start, end=end, dostep=dostep)
    _check_tropo_credentials(config)

    out: TextIO | None = sys.stdout if stream is True else (stream or None)
    log_path = root / RUN_LOG_NAME if log else None
    env = dict(os.environ, PYTHONUNBUFFERED="1", MPLBACKEND="Agg")

    t0 = time.monotonic()
    logger.info("Running MintPy: %s (cwd=%s)", shlex.join(command), root)
    log_fh = open(log_path, "a", encoding="utf-8") if log_path else None
    tail: list[str] = []
    try:
        if log_fh:
            stamp = datetime.now().astimezone().isoformat(timespec="seconds")
            log_fh.write(f"# skyinsar run {stamp}\n# {shlex.join(command)}\n")
            log_fh.flush()
        proc = subprocess.Popen(
            command,
            cwd=root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                if log_fh:
                    log_fh.write(line)
                    log_fh.flush()
                if out is not None:
                    out.write(line)
                    out.flush()
                tail.append(line)
                del tail[:-20]
            returncode = proc.wait()
        except BaseException:
            _stop_process(proc)
            raise
        if log_fh:
            log_fh.write(f"# exit code {returncode}\n")
    finally:
        if log_fh:
            log_fh.close()

    result["returncode"] = returncode
    result["log_file"] = str(log_path) if log_path else None
    result["duration_s"] = round(time.monotonic() - t0, 3)
    velocity = root / "velocity.h5"
    result["velocity"] = str(velocity) if velocity.is_file() else None
    if returncode == 0:
        from skyinsar.reference import read_reference_used

        result["reference"] = read_reference_used(root)

    if returncode != 0:
        detail = "" if out is not None or not tail else "\n" + "".join(tail).rstrip()
        raise MintPyError(
            f"MintPy exited with status {returncode}"
            + (f" (see {log_path})" if log_path else "")
            + detail,
            returncode=returncode,
            log_file=log_path,
        )
    return result


# ---------------------------------------------------------------------------
# Environment check
# ---------------------------------------------------------------------------


def doctor(
    *,
    path: str | Path | None = None,
    orbit_dir: str | Path | None = None,
    dem: str | Path | None = None,
    online: bool = False,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Read-only environment check (what ``skyinsar doctor`` runs). Never raises.

    Parameters
    ----------
    path : Directory whose free disk space is checked (default: current directory).
    orbit_dir, dem : Optional orbit directory and DEM source to validate.
    online : Also connect to the CDSE openEO endpoint (bounded by ``timeout`` seconds)
        and try the stored login without starting an interactive one.

    Returns
    -------
    dict
        ``ok`` (no check failed), ``exit_code`` (0 or 1), ``counts`` (``OK``/``WARN``/
        ``FAIL``) and ``checks``: one row per check with ``name``, ``status``,
        ``message`` and ``hint``.
    """
    from skyinsar.diagnostics import run_doctor

    return run_doctor(path=path, orbit_dir=orbit_dir, dem=dem, online=online, timeout=timeout)
