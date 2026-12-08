# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""
Interferogram network check for ``skyinsar build``.

Compares the pairs that were downloaded with the pairs listed in ``jobs.json`` and
describes the date graph they form: missing pairs, dates without interferograms, dates
with a single interferogram and connected components. A stack whose pairs fall into
more than one group of dates cannot be inverted as one time series, so that case stops
the build unless ``drop_disconnected`` keeps only the largest group.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from skyinsar.errors import coded

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_MAX_BRIDGE_DAYS",
    "analyse_network",
    "check_network",
    "find_manifest",
    "plan_network",
]

#: Longest temporal baseline (days) a bridge pair may span by default: four nominal
#: 12-day Sentinel-1 repeat cycles. Beyond that, temporal decorrelation leaves little
#: coherent signal over most land cover, so a longer pair would cost credits for little.
DEFAULT_MAX_BRIDGE_DAYS = 48

MANIFEST_NAME = "jobs.json"


def _iso(date: str) -> str:
    """Return ``YYYY-MM-DD`` for ``YYYYMMDD`` or ``YYYY-MM-DD`` input."""
    digits = "".join(ch for ch in str(date) if ch.isdigit())
    return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}" if len(digits) == 8 else str(date)


def _pair_key(pair: Sequence[str]) -> tuple[str, str]:
    a, b = _iso(pair[0]), _iso(pair[1])
    return (a, b) if a <= b else (b, a)


def find_manifest(input_dir: str | Path) -> Path | None:
    """Return the ``jobs.json`` next to ``input_dir`` or in its parent, if there is one."""
    here = Path(input_dir).resolve()
    for folder in (here, here.parent):
        cand = folder / MANIFEST_NAME
        if cand.is_file():
            return cand
    return None


def _load_expected(path: Path, *, explicit: bool) -> set[tuple[str, str]] | None:
    """Pairs of the active (not superseded) jobs of a manifest; None if unusable."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        jobs = doc["jobs"]
        pairs = {
            _pair_key(p)
            for entry in jobs
            if not entry.get("superseded_by")
            for p in entry.get("pairs", [])
        }
    except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
        if explicit:
            raise coded("MANIFEST-INVALID", f"Manifest {path} cannot be used: {exc}") from exc
        logger.debug("Ignoring %s for the network check: %s", path, exc)
        return None
    return pairs or None


def _components(pairs: Iterable[tuple[str, str]]) -> list[dict[str, Any]]:
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    pair_list = list(pairs)
    for a, b in pair_list:
        parent.setdefault(a, a)
        parent.setdefault(b, b)
        parent[find(a)] = find(b)
    groups: dict[str, dict[str, Any]] = {}
    for date in parent:
        groups.setdefault(find(date), {"dates": [], "num_pairs": 0})["dates"].append(date)
    for a, _b in pair_list:
        groups[find(a)]["num_pairs"] += 1
    out = []
    for g in groups.values():
        dates = sorted(g["dates"])
        out.append(
            {
                "first": dates[0],
                "last": dates[-1],
                "num_dates": len(dates),
                "num_pairs": g["num_pairs"],
                "dates": dates,
            }
        )
    return sorted(out, key=lambda c: c["first"])


def _single_pair_dates(pairs: Iterable[tuple[str, str]]) -> list[str]:
    degree: dict[str, int] = {}
    for a, b in pairs:
        degree[a] = degree.get(a, 0) + 1
        degree[b] = degree.get(b, 0) + 1
    return sorted(d for d, n in degree.items() if n == 1)


def analyse_network(
    used_pairs: Iterable[Sequence[str]],
    expected_pairs: Iterable[Sequence[str]] | None = None,
) -> dict[str, Any]:
    """Describe the date graph of ``used_pairs``; compare it with ``expected_pairs``.

    Returns a JSON-serialisable dict with ``num_pairs``, ``num_dates``,
    ``expected_pairs`` / ``missing_pairs`` / ``zero_pair_dates`` (None / empty without
    ``expected_pairs``), ``single_pair_dates``, ``components`` and ``warnings`` (about
    missing pairs and dates without pairs; :func:`check_network` adds the rest).
    """
    used = {_pair_key(p) for p in used_pairs}
    used_dates = sorted({d for p in used for d in p})
    comps = _components(used)
    summary: dict[str, Any] = {
        "num_pairs": len(used),
        "num_dates": len(used_dates),
        "expected_pairs": None,
        "missing_pairs": None,
        "zero_pair_dates": [],
        "single_pair_dates": _single_pair_dates(used),
        "components": comps,
        "connected": len(comps) <= 1,
        "dropped": None,
        "warnings": [],
    }
    warnings: list[str] = summary["warnings"]
    if expected_pairs is not None:
        expected = {_pair_key(p) for p in expected_pairs}
        missing = sorted(expected - used)
        expected_dates = {d for p in expected for d in p}
        zero = sorted(expected_dates - set(used_dates))
        summary["expected_pairs"] = len(expected)
        summary["missing_pairs"] = [list(p) for p in missing]
        summary["zero_pair_dates"] = zero
        first, last = (used_dates[0], used_dates[-1]) if used_dates else ("", "")
        for date in zero:
            if date < first:
                effect = f"the time series starts at {first}"
            elif date > last:
                effect = f"the time series ends at {last}"
            else:
                effect = "the time series skips this date"
            warnings.append(f"{date} has no interferograms; {effect}.")
        if missing:
            warnings.append(
                f"{len(missing)} of {len(expected)} pairs listed in jobs.json are missing "
                "(listed under network.missing_pairs with --json)."
            )
    return summary


def _single_warning(singles: list[str]) -> str | None:
    if not singles:
        return None
    return (
        f"{len(singles)} date(s) have only one interferogram (no redundancy): "
        + ", ".join(singles[:8])
        + (" ..." if len(singles) > 8 else "")
    )


def _describe_components(comps: list[dict[str, Any]]) -> str:
    return "\n".join(
        f"  group {i}: {c['first']} to {c['last']} ({c['num_dates']} dates, "
        f"{c['num_pairs']} pairs)"
        for i, c in enumerate(comps, 1)
    )


def check_network(
    pairs: list[Any],
    *,
    input_dir: str | Path,
    manifest: str | Path | None = None,
    drop_disconnected: bool = False,
) -> tuple[list[Any], dict[str, Any]]:
    """Check the pairs of a build; returns ``(pairs_to_use, summary)``.

    ``pairs`` are objects with ``date1`` and ``date2`` (``YYYYMMDD``). ``manifest`` is a
    ``jobs.json``; when None the one in ``input_dir`` or its parent folder is used if
    present (without one, missing pairs and dates without pairs cannot be told).

    Raises ``NETWORK-DISCONNECTED`` when the pairs form more than one group of dates and
    ``drop_disconnected`` is False. With ``drop_disconnected`` the largest group (most
    dates, then most pairs, then the later one) is kept and the others are removed from
    ``pairs_to_use``; the dropped dates are named in the warnings and in the summary.
    """
    manifest_path: Path | None
    if manifest is not None:
        manifest_path = Path(manifest)
        if not manifest_path.is_file():
            raise coded("MANIFEST-MISSING", f"Manifest file not found: {manifest_path}")
    else:
        manifest_path = find_manifest(input_dir)
    expected = (
        _load_expected(manifest_path, explicit=manifest is not None)
        if manifest_path is not None
        else None
    )

    keys = [(_iso(p.date1), _iso(p.date2)) for p in pairs]
    summary = analyse_network(keys, expected)
    summary["manifest"] = str(manifest_path) if manifest_path is not None and expected else None
    comps = summary["components"]
    kept = list(pairs)

    if len(comps) > 1:
        if not drop_disconnected:
            raise coded(
                "NETWORK-DISCONNECTED",
                f"The interferograms form {len(comps)} separate groups of dates:\n"
                f"{_describe_components(comps)}",
            )
        best = max(comps, key=lambda c: (c["num_dates"], c["num_pairs"], c["last"]))
        keep_dates = set(best["dates"])
        kept = [p for p, k in zip(pairs, keys, strict=True) if k[0] in keep_dates]
        dropped_dates = sorted(
            {d for c in comps if c is not best for d in c["dates"]}
        )
        dropped_pairs = [
            list(k) for k in keys if k[0] not in keep_dates
        ]
        kept_keys = [k for k in keys if k[0] in keep_dates]
        summary["dropped"] = {"dates": dropped_dates, "pairs": dropped_pairs}
        summary["num_pairs"] = len(kept_keys)
        summary["num_dates"] = len(keep_dates)
        summary["single_pair_dates"] = _single_pair_dates(kept_keys)
        summary["connected"] = True
        summary["warnings"] = [
            f"--drop-disconnected: kept the largest group ({best['first']} to "
            f"{best['last']}, {best['num_dates']} dates) and left out "
            f"{len(dropped_pairs)} interferogram(s) of {len(dropped_dates)} date(s): "
            + ", ".join(dropped_dates[:8])
            + (" ..." if len(dropped_dates) > 8 else "")
            + ".",
            *summary["warnings"],
        ]

    single = _single_warning(summary["single_pair_dates"])
    if single:
        summary["warnings"].append(single)
    for message in summary["warnings"]:
        logger.warning("%s", message)
    return kept, summary


# ---------------------------------------------------------------------------
# Pre-submission planning
# ---------------------------------------------------------------------------


def _days(a: str, b: str) -> int:
    return abs((datetime.strptime(b, "%Y-%m-%d") - datetime.strptime(a, "%Y-%m-%d")).days)


def plan_network(
    dates: Sequence[str],
    regular_pairs: Sequence[Sequence[str]],
    *,
    bridge: bool = True,
    max_bridge_days: int = DEFAULT_MAX_BRIDGE_DAYS,
    max_baseline_days: int = 0,
) -> dict[str, Any]:
    """Analyse the planned pair graph of ``dates`` and add the bridge pairs it needs.

    ``regular_pairs`` are the pairs of the normal rule (``generate_pairs``). With
    ``bridge=True`` these pairs are added, each at most ``max_bridge_days`` days long
    (exactly that limit; ``max_baseline_days`` never raises it):

    1. one pair across every gap between two groups of dates (components), the shortest
       one, so that the graph becomes connected; then a second, different pair across
       the same cut when one fits the limit (preferring one that shares no date with the
       first), so that a single failed pair does not split the stack again;
    2. for every date with fewer than two pairs, one pair to the nearest date it is not
       yet paired with, where that is possible.

    Gaps wider than the limit stay open and are listed in ``unbridged_gaps``. When
    ``max_bridge_days`` is below ``max_baseline_days`` the limit is still honoured and a
    warning is put in ``summary["warnings"]`` (bridges shorter than the regular baseline
    rarely add anything).

    Returns ``pairs`` (regular and bridge, sorted), ``bridge_pairs`` and ``summary`` (JSON
    serialisable: counts, components, degree statistics, longest baseline, gaps).
    """
    ds = sorted({_iso(d) for d in dates})
    regular = sorted({_pair_key(p) for p in regular_pairs})
    limit = int(max_bridge_days)
    warnings: list[str] = []
    if bridge and max_baseline_days and limit < int(max_baseline_days):
        msg = (
            f"--max-bridge-days {limit} is below --max-temporal-baseline "
            f"{int(max_baseline_days)}; bridge pairs are limited to {limit} days."
        )
        warnings.append(msg)
        logger.warning("%s", msg)
    edges = set(regular)
    added: list[tuple[str, str]] = []
    unbridged: list[dict[str, Any]] = []

    def groups_of() -> list[list[str]]:
        parent = {d: d for d in ds}

        def find(x: str) -> str:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for a, b in edges:
            parent[find(a)] = find(b)
        out: dict[str, list[str]] = {}
        for d in ds:
            out.setdefault(find(d), []).append(d)
        return sorted(out.values(), key=lambda g: g[0])

    def degree() -> dict[str, int]:
        deg = dict.fromkeys(ds, 0)
        for a, b in edges:
            deg[a] += 1
            deg[b] += 1
        return deg

    if bridge and len(ds) > 1:
        # 1. connect the groups: the shortest pair across each gap between neighbours.
        # Each added pair merges two groups, so the groups are recomputed after every one.
        while True:
            groups = groups_of()
            if len(groups) < 2:
                break
            best: tuple[int, str, str] | None = None
            best_cut: tuple[list[str], list[str]] | None = None
            for left, right in zip(groups, groups[1:], strict=False):
                for a in left:
                    for b in right:
                        cand = (_days(a, b), a, b)
                        if cand[0] <= limit and (best is None or cand < best):
                            best = cand
                            best_cut = (left, right)
            if best is None or best_cut is None:
                break
            first_key = _pair_key(best[1:])
            edges.add(first_key)
            added.append(first_key)
            # a second, different pair across the same cut (redundancy: the cut edge has
            # no triplet and its failure would split the stack)
            second = min(
                (
                    (len({a, b} & set(first_key)), _days(a, b), a, b)
                    for a in best_cut[0]
                    for b in best_cut[1]
                    if _pair_key((a, b)) != first_key and _days(a, b) <= limit
                ),
                default=None,
            )
            if second is not None:
                key = _pair_key(second[2:])
                edges.add(key)
                added.append(key)
        # 2. degree completion.
        for d in ds:
            while degree()[d] < 2:
                options = sorted(
                    (_days(d, o), o) for o in ds
                    if o != d and _pair_key((d, o)) not in edges and _days(d, o) <= limit
                )
                if not options:
                    break
                key = _pair_key((d, options[0][1]))
                edges.add(key)
                added.append(key)

    comps = groups_of()
    for left, right in zip(comps, comps[1:], strict=False):
        unbridged.append(
            {"from": left[-1], "to": right[0], "days": _days(left[-1], right[0])}
        )

    deg = degree()
    values = sorted(deg.values())
    median = 0.0
    if values:
        mid = len(values) // 2
        median = float(values[mid]) if len(values) % 2 else (values[mid - 1] + values[mid]) / 2
    all_pairs = sorted(edges)
    summary: dict[str, Any] = {
        "num_dates": len(ds),
        "num_pairs": len(all_pairs),
        "num_regular_pairs": len(regular),
        "num_bridge_pairs": len(added),
        "components": len(comps),
        "min_degree": values[0] if values else 0,
        "median_degree": median,
        "dates_below_degree_2": sum(1 for v in values if v < 2),
        "longest_baseline_days": max((_days(a, b) for a, b in all_pairs), default=0),
        "bridging": bool(bridge),
        "max_bridge_days": int(max_bridge_days),
        "max_baseline_days": int(max_baseline_days),
        "unbridged_gaps": unbridged,
        "warnings": warnings,
    }
    return {
        "pairs": [list(p) for p in all_pairs],
        "bridge_pairs": [list(p) for p in sorted(added)],
        "summary": summary,
    }
