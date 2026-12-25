# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""
Quality control of the interferograms that go into MintPy (no extra CDSE credits).

Everything is computed from the raw 3-band GeoTIFFs of a build (band 1 wrapped phase,
band 2 unwrapped phase, band 3 coherence), in row chunks, so memory stays bounded.

Per pair:
  * ``valid_fraction``: finite unwrapped-phase pixels over all pixels of the common grid;
  * ``coh_mean`` / ``coh_median``: coherence over valid pixels (the median comes from a
    1000-bin histogram, error below 5e-4);
  * ``cong_rms`` / ``cong_median_abs`` / ``cong_p95_abs``: wrapped/unwrapped congruence,
    residual ``r = wrap(unw - wrapped)`` on pixels valid in both bands (RMS of r, median
    and 95th percentile of ``|r|``, all in rad; the percentiles come from a 2000-bin
    histogram of ``|r|`` over ``[0, pi]``). With an ideal unwrapping r is 0; geocoding
    and resampling smear the wrapped phase and show up here. No pixel is classified;
  * ``jump_frac``: fraction of valid neighbouring pixels (row and column differences)
    with ``|dunw| > pi``.

Per triplet ``(d1,d2), (d2,d3), (d1,d3)`` present in the pair network, closure
``c = unw12 + unw23 - unw13`` on pixels valid in all three: median ``|c|`` and the
fraction of pixels with ``round(c / 2 pi) != 0`` (``frac_nonzero``, an integer
unwrapping ambiguity). Because every unwrapped interferogram is only defined up to an
arbitrary constant multiple of 2 pi, the dominant integer ``modal_k`` is reported too and
``frac_off_mode`` is the fraction of pixels that differ from it (a scene-wide constant
offset is not an unwrapping error inside the scene). ``median_abs_closure`` is the median of
``|c - 2 pi * modal_k|`` (the closure left after removing the dominant integer cycle).
The integer cycles are not clipped: the modal ``modal_k`` is found over the actual range
of ``round(c / 2 pi)``.

A pair's ``closure_frac`` is the MINIMUM ``frac_off_mode`` over the triplets it belongs to
(this is also what the optional ``--drop-max-closure-frac`` tests, with a user-supplied
value): a pair is exceeded only when every triplet containing it is. A pair that is in no
triplet has ``closure_frac = None`` and is never dropped for closure. Inherent ambiguity:
closure cannot say *which* pair of a triplet carries the error, so a pair seen in only one
triplet cannot be told apart from the other two pairs of that triplet; only pairs that
also sit in a clean triplet are cleared. ``frac_nonzero`` is reported as well.

Triplet loop-closure check (suspect acquisition dates, suggestion only). Following
Morishita et al. 2020 (Remote Sensing 12(3):424, doi:10.3390/rs12030424), each triplet
gets ``loop_rms_rad``: the RMS of
``c - 2 pi * round(median(c) / 2 pi)`` over the pixels that are valid in all three
interferograms and have coherence >= 0.5 in all three (``c = unw12 + unw23 - unw13``;
the median cycle comes from per-cycle counts of the same pixels and the RMS from running
sums, so memory stays bounded). ``loop_px_frac`` is the share of the all-valid pixels that
passed the coherence mask. A loop is bad when ``loop_rms_rad >= 1.5`` rad. A pair
is ``bad`` when it lies in at least one bad loop and in no good loop, ``good`` when it
lies in a good loop, ``no_loop`` when it lies in no loop (kept). A date is
``suspect`` when every interferogram that touches it is ``bad``. Nothing is dropped: the
dates are only reported. When every date of the stack is suspect no date is listed
(``all_dates_fail``): that points to unwrapping errors throughout the stack.

Validity comes from the GeoTIFF NaN/NoData values *before* any fill, never from
``== 0``.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import logging
import math
from collections.abc import Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import numpy as np
import rasterio
from rasterio.windows import Window

from skyinsar.cache import atomic_write_text
from skyinsar.constants import OPENEO_COH_BAND, OPENEO_UNW_BAND, OPENEO_WRAPPED_BAND
from skyinsar.errors import coded
from skyinsar.network import analyse_network

logger = logging.getLogger(__name__)

__all__ = [
    "QUALITY_JSON_NAME",
    "QUALITY_CSV_NAME",
    "read_band_valid",
    "compute_quality",
    "assess_loop_closure",
    "LOOP_CLOSURE_THRE_RAD",
    "LOOP_CLOSURE_COH_MIN",
    "select_pairs_to_drop",
    "write_quality_files",
    "summarize_quality",
    "format_quality_lines",
]

QUALITY_JSON_NAME = "quality.json"
QUALITY_CSV_NAME = "quality.csv"

TWO_PI = 2.0 * math.pi
# Coherence mask of the loop RMS: Morishita et al. 2020, Remote Sensing 12(3):424,
# doi:10.3390/rs12030424, Sec. 2.2: the interferograms are masked where the phase noise
# coherence estimate is < 0.5.
LOOP_CLOSURE_COH_MIN = 0.5
# Loop-closure threshold on the RMS of the loop phase, 1.5 rad: Morishita et al. 2020,
# Remote Sensing 12(3):424, doi:10.3390/rs12030424. Reference implementation (maintainers
# only): LiCSBAS12_loop_closure.py v1.6.1, line 138 (``loop_thre = 1.5``), line 310 (bad
# when RMS >= threshold), lines 736-749 (loop phase, integer cycle, RMS), 282-284/467
# (no-loop pairs kept), 476-478 (suspect dates); LiCSBAS_lib/LiCSBAS_loop_lib.py:113-123.
LOOP_CLOSURE_THRE_RAD = 1.5


def _loop_rule_text(loop_thre: float, coh_min: float) -> str:
    return (
        "Loop phase c = unw12 + unw23 - unw13; the integer cycle 2*pi*round(median(c)/2*pi) "
    "is removed; loop RMS = sqrt(mean(c^2)) over the pixels with coherence "
        f">= {coh_min:g} in all three interferograms; the loop is bad when "
        f"RMS >= {loop_thre:g} rad. An interferogram is bad "
        "when it is in a bad loop and in no good loop; an interferogram in no loop is kept. "
        "A triplet without such pixels is bad. "
        "A date is suspect when all its interferograms are bad."
    )


LOOP_CLOSURE_RULE_TEXT = _loop_rule_text(LOOP_CLOSURE_THRE_RAD, LOOP_CLOSURE_COH_MIN)
LOOP_CLOSURE_SOURCE = "Morishita et al. 2020, Remote Sensing 12(3):424, doi:10.3390/rs12030424"
GDAL_CACHE_MB = 256  # GDAL block cache of the quality step (default: 5 % of RAM)
_COH_BINS = 1000
_CONG_BINS = 2000  # histogram of |r| over [0, pi] (congruence median / 95th percentile)
_RESID_BINS = 2000  # histogram of the closure remainder r = c - 2 pi k over [-pi, pi]
_MAX_FLAT_BINS = 4_000_000  # largest (k range x _RESID_BINS) joint histogram per chunk

PAIR_CSV_COLUMNS = (
    "date1",
    "date2",
    "valid_fraction",
    "coh_mean",
    "coh_median",
    "cong_rms",
    "cong_median_abs",
    "cong_p95_abs",
    "jump_frac",
    "n_triplets",
    "closure_frac",
    "dropped",
    "drop_reason",
    "loop_status",
)


def read_band_valid(
    src: rasterio.io.DatasetReader,
    band: int,
    window: Window,
    row_start: int,
    row_stop: int,
) -> np.ndarray:
    """Read a row slice of ``band`` (1-based) as float32 with NaN where invalid.

    Invalid means non-finite or equal to the band's NoData value. Nothing is filled,
    so a genuine 0.0 stays a valid value.
    """
    sub_win = Window(
        col_off=window.col_off,
        row_off=window.row_off + row_start,
        width=window.width,
        height=row_stop - row_start,
    )
    data = src.read(band, window=sub_win).astype(np.float32, copy=True)
    nodata = src.nodatavals[band - 1] if band <= len(src.nodatavals) else src.nodata
    if nodata is not None and not np.isnan(nodata):
        data[data == np.float32(nodata)] = np.nan
    data[~np.isfinite(data)] = np.nan
    return data


def _wrap(x: np.ndarray) -> np.ndarray:
    return x - TWO_PI * np.rint(x / TWO_PI)


def _hist_quantile(counts: np.ndarray, lo: float, hi: float, q: float) -> float | None:
    total = int(counts.sum())
    if total == 0:
        return None
    cum = np.cumsum(counts)
    target = total * q
    idx = min(int(np.searchsorted(cum, target)), len(counts) - 1)
    prev = float(cum[idx - 1]) if idx > 0 else 0.0
    in_bin = float(counts[idx])
    width = (hi - lo) / len(counts)
    frac = (target - prev) / in_bin if in_bin > 0 else 0.5
    return float(lo + (idx + min(max(frac, 0.0), 1.0)) * width)


def _hist_median(counts: np.ndarray, lo: float, hi: float) -> float | None:
    return _hist_quantile(counts, lo, hi, 0.5)


def _ratio(num: float, den: float) -> float | None:
    return float(num / den) if den > 0 else None


class _PairAcc:
    def __init__(self) -> None:
        self.n_valid = 0
        self.coh_n = 0
        self.coh_sum = 0.0
        self.coh_hist = np.zeros(_COH_BINS, dtype=np.int64)
        self.cong_n = 0
        self.cong_sumsq = 0.0
        self.cong_hist = np.zeros(_CONG_BINS, dtype=np.int64)
        self.jump_n = 0
        self.jump_bad = 0
        self.prev_row: np.ndarray | None = None

    def add(self, unw: np.ndarray, coh: np.ndarray, wrapped: np.ndarray | None) -> None:
        valid = np.isfinite(unw)
        self.n_valid += int(valid.sum())

        cv = coh[valid]
        cv = cv[np.isfinite(cv)]
        if cv.size:
            self.coh_n += int(cv.size)
            self.coh_sum += float(cv.sum(dtype=np.float64))
            self.coh_hist += np.histogram(np.clip(cv, 0.0, 1.0), bins=_COH_BINS, range=(0, 1))[0]

        if wrapped is not None:
            m = valid & np.isfinite(wrapped)
            if m.any():
                r = _wrap((unw[m] - wrapped[m]).astype(np.float64))
                self.cong_n += int(r.size)
                self.cong_sumsq += float(np.dot(r, r))
                self.cong_hist += np.histogram(np.abs(r), bins=_CONG_BINS, range=(0, math.pi))[0]

        dh = np.abs(unw[:, 1:] - unw[:, :-1])  # NaN propagates, comparisons are False
        okh = np.isfinite(dh)
        self.jump_n += int(okh.sum())
        self.jump_bad += int((dh[okh] > math.pi).sum())
        if self.prev_row is not None:
            dv = np.abs(unw[0] - self.prev_row)
            okv = np.isfinite(dv)
            self.jump_n += int(okv.sum())
            self.jump_bad += int((dv[okv] > math.pi).sum())
        if unw.shape[0] > 1:
            dv = np.abs(unw[1:] - unw[:-1])
            okv = np.isfinite(dv)
            self.jump_n += int(okv.sum())
            self.jump_bad += int((dv[okv] > math.pi).sum())
        self.prev_row = unw[-1].copy()

    def result(self, total_pixels: int, has_wrapped: bool) -> dict[str, Any]:
        return {
            "valid_pixels": self.n_valid,
            "valid_fraction": _ratio(self.n_valid, total_pixels),
            "coh_mean": _ratio(self.coh_sum, self.coh_n),
            "coh_median": _hist_median(self.coh_hist, 0.0, 1.0),
            "cong_rms": (
                math.sqrt(self.cong_sumsq / self.cong_n)
                if has_wrapped and self.cong_n > 0
                else None
            ),
            "cong_median_abs": (
                _hist_quantile(self.cong_hist, 0.0, math.pi, 0.5) if has_wrapped else None
            ),
            "cong_p95_abs": (
                _hist_quantile(self.cong_hist, 0.0, math.pi, 0.95) if has_wrapped else None
            ),
            "jump_frac": _ratio(self.jump_bad, self.jump_n),
        }


class _TripletAcc:
    """Closure accumulator without any clipping of the integer cycle ``k``.

    ``c = 2 pi k + r`` with ``k = round(c / 2 pi)`` and ``r`` in ``[-pi, pi]``. A
    histogram of ``r`` is kept per observed ``k`` (a dict, so ``k`` can have any
    range). The median of ``|c - 2 pi * modal_k|`` follows from these at the end.
    """

    def __init__(self) -> None:
        self.n = 0
        self.loop_n = 0  # coherence-masked pixels (loop RMS)
        self.loop_sum = 0.0
        self.loop_sum2 = 0.0
        self.loop_k: dict[int, int] = {}
        self.hists: dict[int, np.ndarray] = {}

    def _add_hist(self, k: int, counts: np.ndarray) -> None:
        h = self.hists.get(k)
        if h is None:
            self.hists[k] = counts.astype(np.int64, copy=True)
        else:
            h += counts

    def add_loop(self, c: np.ndarray, coh_ok: np.ndarray) -> None:
        """Accumulate the loop-RMS sums over pixels with finite ``c`` and ``coh_ok``."""
        c = c[np.isfinite(c) & coh_ok]
        if not c.size:
            return
        self.loop_n += int(c.size)
        c64 = c.astype(np.float64)
        self.loop_sum += float(c64.sum())
        self.loop_sum2 += float(np.dot(c64, c64))
        ks, cnt = np.unique(np.rint(c64 / TWO_PI).astype(np.int64), return_counts=True)
        for k, m in zip(ks.tolist(), cnt.tolist(), strict=True):
            self.loop_k[k] = self.loop_k.get(k, 0) + m

    def add(self, c: np.ndarray) -> None:
        c = c[np.isfinite(c)]
        if not c.size:
            return
        self.n += int(c.size)
        kf = np.rint(c / TWO_PI)
        k = kf.astype(np.int64)
        r = c - np.float32(TWO_PI) * kf.astype(c.dtype)
        b = np.clip(
            ((r + np.float32(math.pi)) * np.float32(_RESID_BINS / TWO_PI)).astype(np.int64),
            0,
            _RESID_BINS - 1,
        )
        kmin = int(k.min())
        span = int(k.max()) - kmin + 1
        if span * _RESID_BINS <= _MAX_FLAT_BINS:
            flat = np.bincount((k - kmin) * _RESID_BINS + b, minlength=span * _RESID_BINS)
            flat = flat.reshape(span, _RESID_BINS)
            for j in np.flatnonzero(flat.any(axis=1)):
                self._add_hist(kmin + int(j), flat[j])
        else:  # very wide cycle range: one pass per distinct k
            for ku in np.unique(k):
                self._add_hist(int(ku), np.bincount(b[k == ku], minlength=_RESID_BINS))

    def _median_cycle(self) -> int:
        """``round(median(c) / 2 pi)`` over the coherence-masked pixels (per-cycle counts)."""
        cum = 0
        for k in sorted(self.loop_k):
            cum += self.loop_k[k]
            if cum >= self.loop_n / 2.0:
                return k
        return max(self.loop_k)  # pragma: no cover

    def loop_rms(self) -> float | None:
        """Loop RMS in rad (see the module docstring); None without masked pixels."""
        if self.loop_n == 0:
            return None
        a = TWO_PI * self._median_cycle()
        ss = self.loop_sum2 - 2.0 * a * self.loop_sum + self.loop_n * a * a
        return float(math.sqrt(max(ss, 0.0) / self.loop_n))

    def loop_px_frac(self) -> float | None:
        """Share of the all-valid pixels that passed the coherence mask."""
        return float(self.loop_n / self.n) if self.n > 0 else None

    def result(self) -> dict[str, Any]:
        if self.n == 0:
            return {
                "valid_pixels": 0,
                "median_abs_closure": None,
                "frac_nonzero": None,
                "modal_k": None,
                "frac_off_mode": None,
                "k_min": None,
                "k_max": None,
            }
        totals = {k: int(h.sum()) for k, h in self.hists.items()}
        modal = max(totals, key=lambda k: (totals[k], -abs(k)))
        centers = -math.pi + (np.arange(_RESID_BINS) + 0.5) * (TWO_PI / _RESID_BINS)
        vals = np.concatenate([np.abs(centers + TWO_PI * (k - modal)) for k in self.hists])
        cnts = np.concatenate([self.hists[k] for k in self.hists])
        order = np.argsort(vals, kind="stable")
        cum = np.cumsum(cnts[order])
        idx = int(np.searchsorted(cum, self.n / 2.0))
        return {
            "valid_pixels": self.n,
            "median_abs_closure": float(vals[order][min(idx, len(vals) - 1)]),
            "frac_nonzero": float(1.0 - totals.get(0, 0) / self.n),
            "modal_k": modal,
            "frac_off_mode": float(1.0 - totals[modal] / self.n),
            "k_min": min(totals),
            "k_max": max(totals),
        }


def find_triplets(
    keys: Sequence[tuple[str, str]],
) -> list[tuple[tuple[int, int], tuple[int, int], tuple[int, int]]]:
    """Return triplets as ``((i12, s12), (i23, s23), (i13, s13))``.

    ``keys`` are the ``(date1, date2)`` pairs by stack index. ``i`` is the pair index and
    ``s`` is +1 when the pair is stored in date order, -1 when reversed (its phase is
    then negated so that closure always uses date order ``d1 < d2 < d3``).
    """
    lookup: dict[tuple[str, str], tuple[int, int]] = {}
    for i, (a, b) in enumerate(keys):
        if a == b:
            continue
        lookup.setdefault((a, b) if a < b else (b, a), (i, 1 if a < b else -1))
    dates = sorted({d for k in lookup for d in k})
    out = []
    for ia, d1 in enumerate(dates):
        for ib in range(ia + 1, len(dates)):
            d2 = dates[ib]
            p12 = lookup.get((d1, d2))
            if p12 is None:
                continue
            for ic in range(ib + 1, len(dates)):
                d3 = dates[ic]
                p23 = lookup.get((d2, d3))
                p13 = lookup.get((d1, d3))
                if p23 is not None and p13 is not None:
                    out.append((p12, p23, p13))
    return out


def assess_loop_closure(
    pair_rows: list[dict[str, Any]],
    triplet_rows: list[dict[str, Any]],
    triplet_pair_indices: Sequence[Sequence[int]],
    *,
    loop_thre: float = LOOP_CLOSURE_THRE_RAD,
    coh_min: float = LOOP_CLOSURE_COH_MIN,
) -> dict[str, Any]:
    """Bad-interferogram and suspect-date rule from the loop closure (suggestion only).

    Sets ``loop_bad`` on every triplet row and ``loop_status`` (``good`` / ``bad`` /
    ``no_loop``) on every pair row, and returns the ``loop_closure`` block of ``quality.json``.
    A triplet without valid pixels has an infinite RMS and is therefore bad.
    """
    n = len(pair_rows)
    in_loop = [False] * n
    cand_bad = [False] * n  # in at least one bad loop
    in_good = [False] * n  # in at least one good loop
    n_bad_loops = 0
    for trow, idx in zip(triplet_rows, triplet_pair_indices, strict=True):
        rms = trow.get("loop_rms_rad")
        bad = rms is None or rms >= loop_thre
        trow["loop_bad"] = bool(bad)
        n_bad_loops += int(bad)
        for i in idx:
            in_loop[i] = True
            if bad:
                cand_bad[i] = True
            else:
                in_good[i] = True
    bad_pairs: list[list[str]] = []
    n_no_loop = 0
    bad_flags = [False] * n
    for i, row in enumerate(pair_rows):
        if not in_loop[i]:
            status = "no_loop"
            n_no_loop += 1
        elif cand_bad[i] and not in_good[i]:  # identify_bad_ifg: candidates minus good
            status = "bad"
            bad_flags[i] = True
            bad_pairs.append([row["date1"], row["date2"]])
        else:
            status = "good"
        row["loop_status"] = status
    # dates minus dates of kept pairs; no_loop pairs count as good (kept)
    dates = {d for r in pair_rows for d in (r["date1"], r["date2"])}
    dates_with_kept: set[str] = set()
    for row, is_bad in zip(pair_rows, bad_flags, strict=True):
        if not is_bad:
            dates_with_kept.update((row["date1"], row["date2"]))
    suspect = sorted(dates - dates_with_kept)
    all_fail = bool(dates) and len(suspect) == len(dates)
    block: dict[str, Any] = {
        "rule": _loop_rule_text(loop_thre, coh_min),
        "source": LOOP_CLOSURE_SOURCE,
        "loop_thre_rad": loop_thre,
        "coh_min": coh_min,
        "num_loops": len(triplet_rows),
        "num_bad_loops": n_bad_loops,
        "num_pairs_no_loop": n_no_loop,
        "bad_pairs": bad_pairs,
        "suspect_dates": [] if all_fail else suspect,
        "all_dates_fail": all_fail,
    }
    user_set = [
        name
        for name, value, default in (
            ("loop_thre_rad", loop_thre, LOOP_CLOSURE_THRE_RAD),
            ("coh_min", coh_min, LOOP_CLOSURE_COH_MIN),
        )
        if value != default
    ]
    if user_set:  # the source cites the rule; these values were chosen by the user
        block["user_set"] = user_set
    return block


def check_fraction(value: float, option: str) -> None:
    """``USAGE-INVALID`` unless ``value`` is a finite fraction in [0, 1]."""
    if not 0.0 <= value <= 1.0:  # False for NaN and infinities
        raise coded(
            "USAGE-INVALID",
            f"{option} must be a fraction between 0 and 1 (0.40, not 40), got {value:g}.",
        )


def check_loop_threshold(value: float) -> None:
    """``USAGE-INVALID`` unless ``value`` is a finite number above 0."""
    if not (math.isfinite(value) and value > 0.0):
        raise coded(
            "USAGE-INVALID", f"--loop-rms-threshold must be a number > 0 (rad), got {value:g}."
        )


def compute_quality(
    pairs: Sequence[Any],
    windows: dict[Path, Window],
    length: int,
    width: int,
    *,
    row_chunk: int = 256,
    memory_budget_mb: float = 256.0,
    gdal_cache_mb: int = GDAL_CACHE_MB,
    loop_thre: float = LOOP_CLOSURE_THRE_RAD,
    coh_min: float = LOOP_CLOSURE_COH_MIN,
) -> dict[str, Any]:
    """Compute per-pair and per-triplet quality metrics (see module docstring).

    ``pairs`` have ``path``, ``date1``, ``date2``; ``windows`` maps each path to its
    window on the common ``length`` x ``width`` grid. Returns a JSON-serialisable dict
    with ``pairs`` (in stack order), ``triplets`` and the thresholds that were used.
    ``loop_thre`` (rad) and ``coh_min`` change the loop-closure rule; the defaults are
    those of Morishita et al. 2020.
    """
    check_loop_threshold(loop_thre)
    check_fraction(coh_min, "--loop-coh-min")
    n = len(pairs)
    if n == 0:
        raise coded("INPUT-EMPTY", "No interferograms to assess.")
    keys = [(p.date1, p.date2) for p in pairs]
    triplets = find_triplets(keys)
    # Memory: only the files of one triplet (three) are open at a time, read in row
    # chunks, so the working set is a few arrays of rows x width float32 whatever the
    # number of pairs. (Holding all pairs open at once needs one block row of every file
    # in GDAL's cache, which grows with the number of pairs and the grid width, or
    # re-decodes every block several times when the cache is capped.) A file that is part of several
    # triplets is read once per triplet; its pair metrics come from its first read.
    # rows x width x 4 B x ~6 live arrays per chunk must fit memory_budget_mb; the only
    # floor is one row.
    bytes_per_row = max(1, width * 4 * 6)
    rows = int(max(1, min(row_chunk, memory_budget_mb * 1024 * 1024 // bytes_per_row)))
    rows = min(rows, max(1, length))
    if rows * bytes_per_row > memory_budget_mb * 1024 * 1024:
        logger.warning(
            "One row needs %.1f MB, above memory_budget_mb=%g; using 1 row.",
            bytes_per_row / 1024**2,
            memory_budget_mb,
        )

    pair_acc = [_PairAcc() for _ in pairs]
    trip_acc = [_TripletAcc() for _ in triplets]
    has_wrapped = [False] * n
    done = [False] * n

    def process(indices: list[int], closure: Any = None) -> None:
        with ExitStack() as stack_ctx:
            srcs = {
                i: stack_ctx.enter_context(rasterio.open(pairs[i].path)) for i in indices
            }
            for i in indices:
                if not done[i]:
                    has_wrapped[i] = srcs[i].count >= OPENEO_WRAPPED_BAND and srcs[i].count >= 3
            for r0 in range(0, length, rows):
                r1 = min(r0 + rows, length)
                unw_by_index: dict[int, np.ndarray] = {}
                coh_ok: np.ndarray | None = None
                for i in indices:
                    win = windows[pairs[i].path]
                    unw = read_band_valid(srcs[i], OPENEO_UNW_BAND, win, r0, r1)
                    if not done[i] or closure is not None:
                        coh = read_band_valid(srcs[i], OPENEO_COH_BAND, win, r0, r1)
                        if closure is not None:  # NaN coherence compares False: masked out
                            ok = coh >= np.float32(coh_min)
                            coh_ok = ok if coh_ok is None else coh_ok & ok
                    if not done[i]:
                        wrapped = (
                            read_band_valid(srcs[i], OPENEO_WRAPPED_BAND, win, r0, r1)
                            if has_wrapped[i]
                            else None
                        )
                        pair_acc[i].add(unw, coh, wrapped)
                    unw_by_index[i] = unw
                if closure is not None:
                    acc, ((i12, s12), (i23, s23), (i13, s13)) = closure
                    c = (s12 * unw_by_index[i12] + s23 * unw_by_index[i23]
                         - s13 * unw_by_index[i13])
                    acc.add(c)
                    assert coh_ok is not None
                    acc.add_loop(c, coh_ok)
            for i in indices:
                done[i] = True

    # All pairs are not open at once, so a small block cache is enough (a block row of
    # one file is tens of MB for a wide, 3-band float32 product).
    with rasterio.Env(GDAL_CACHEMAX=int(gdal_cache_mb)):
        for acc, ((i12, s12), (i23, s23), (i13, s13)) in zip(trip_acc, triplets, strict=True):
            process(
                [i12, i23, i13],
                (acc, ((i12, s12), (i23, s23), (i13, s13))),
            )
        for i in range(n):
            if not done[i]:
                process([i])

    total_pixels = length * width
    pair_rows: list[dict[str, Any]] = []
    for pair, acc, hw in zip(pairs, pair_acc, has_wrapped, strict=True):
        row: dict[str, Any] = {"date1": pair.date1, "date2": pair.date2}
        row.update(acc.result(total_pixels, hw))
        pair_rows.append(row)

    triplet_rows: list[dict[str, Any]] = []
    per_pair: list[list[dict[str, Any]]] = [[] for _ in pairs]
    for acc, (p12, p23, p13) in zip(trip_acc, triplets, strict=True):
        i12, i23, i13 = p12[0], p23[0], p13[0]
        d1 = pair_rows[i12]["date1"] if p12[1] > 0 else pair_rows[i12]["date2"]
        d2 = pair_rows[i23]["date1"] if p23[1] > 0 else pair_rows[i23]["date2"]
        d3 = pair_rows[i13]["date2"] if p13[1] > 0 else pair_rows[i13]["date1"]
        trow: dict[str, Any] = {"dates": [d1, d2, d3]}
        trow.update(acc.result())
        trow["loop_rms_rad"] = acc.loop_rms()
        trow["loop_px_frac"] = acc.loop_px_frac()
        triplet_rows.append(trow)
        for i in (i12, i23, i13):
            per_pair[i].append(trow)

    for row, trs in zip(pair_rows, per_pair, strict=True):
        fr = [t["frac_off_mode"] for t in trs if t["frac_off_mode"] is not None]
        row["n_triplets"] = len(trs)
        # min: a pair counts as exceeded only if every triplet that contains it is
        row["closure_frac"] = float(min(fr)) if fr else None

    loop_closure = assess_loop_closure(
        pair_rows,
        triplet_rows,
        [[t[0][0], t[1][0], t[2][0]] for t in triplets],
        loop_thre=loop_thre,
        coh_min=coh_min,
    )

    return {
        "version": 1,
        "created_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "grid_shape": [length, width],
        "thresholds": {
            "jump_rad": math.pi,
            "loop_rms_rad": loop_thre,
            "loop_coh_min": coh_min,
        },
        "pairs": pair_rows,
        "triplets": triplet_rows,
        "loop_closure": loop_closure,
        "screening": {"enabled": False, "dropped": [], "kept_for_connectivity": []},
    }


def _network_ok(kept: list[tuple[str, str]], all_dates: set[str]) -> bool:
    summary = analyse_network(kept)
    return bool(summary["connected"]) and summary["num_dates"] == len(all_dates)


def select_pairs_to_drop(
    quality: dict[str, Any],
    *,
    min_coherence: float | None = None,
    max_closure_frac: float | None = None,
) -> np.ndarray:
    """Apply the optional screening; fills ``quality["screening"]``.

    Returns a boolean ``drop_ifgram`` array (True = keep, the MintPy ``dropIfgram``
    convention) in stack order. Pairs failing a criterion are tried worst first and
    dropped only while the remaining pairs still cover every date in one connected
    network; the pairs that failed but were kept for that reason are listed under
    ``screening.kept_for_connectivity``.
    """
    if min_coherence is not None:
        check_fraction(min_coherence, "--drop-min-coherence")
    if max_closure_frac is not None:
        check_fraction(max_closure_frac, "--drop-max-closure-frac")
    rows = quality["pairs"]
    keep = np.ones(len(rows), dtype=bool)
    info: dict[str, Any] = {
        "enabled": min_coherence is not None or max_closure_frac is not None,
        "min_coherence": min_coherence,
        "max_closure_frac": max_closure_frac,
        "dropped": [],
        "kept_for_connectivity": [],
    }
    quality["screening"] = info
    if not info["enabled"]:
        return keep

    failing: list[tuple[float, int, list[str]]] = []
    for i, r in enumerate(rows):
        reasons = []
        severity = 0.0
        coh = r.get("coh_mean")
        if min_coherence is not None and (coh is None or coh < min_coherence):
            reasons.append(
                f"coh_mean {'n/a' if coh is None else f'{coh:.3f}'} < {min_coherence:g}"
            )
            severity = max(severity, 1.0 + (min_coherence - (coh or 0.0)))
        cf = r.get("closure_frac")
        if max_closure_frac is not None and cf is not None and cf > max_closure_frac:
            reasons.append(f"closure_frac {cf:.3f} > {max_closure_frac:g}")
            severity = max(severity, cf)
        if reasons:
            failing.append((severity, i, reasons))

    all_dates = {d for r in rows for d in (r["date1"], r["date2"])}
    # worst first; ties (e.g. pairs of one triplet) go to the lower coherence
    def _order(t: tuple[float, int, list[str]]) -> tuple[float, float, int]:
        coh = rows[t[1]].get("coh_mean")
        return (-t[0], coh if coh is not None else -1.0, t[1])

    for _sev, i, reasons in sorted(failing, key=_order):
        keep[i] = False
        kept_keys = [(r["date1"], r["date2"]) for j, r in enumerate(rows) if keep[j]]
        entry = {"pair": [rows[i]["date1"], rows[i]["date2"]], "reasons": reasons}
        if _network_ok(kept_keys, all_dates):
            info["dropped"].append(entry)
        else:
            keep[i] = True
            info["kept_for_connectivity"].append(entry)
    drop_set = {tuple(d["pair"]) for d in info["dropped"]}
    for r in rows:
        r["dropped"] = (r["date1"], r["date2"]) in drop_set
    reasons_by_pair = {tuple(d["pair"]): "; ".join(d["reasons"]) for d in info["dropped"]}
    for r in rows:
        r["drop_reason"] = reasons_by_pair.get((r["date1"], r["date2"]))
    return keep


def _fmt(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, float):
        return f"{v:.6g}"
    return str(v)


def write_quality_files(quality: dict[str, Any], out_dir: str | Path) -> dict[str, Path]:
    """Write ``quality.json`` and ``quality.csv`` into ``out_dir``."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    for r in quality["pairs"]:
        r.setdefault("dropped", False)
        r.setdefault("drop_reason", None)
    json_path = out / QUALITY_JSON_NAME
    csv_path = out / QUALITY_CSV_NAME
    atomic_write_text(json_path, json.dumps(quality, indent=2) + "\n")
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(PAIR_CSV_COLUMNS)
    for r in quality["pairs"]:
        writer.writerow([_fmt(r.get(c)) for c in PAIR_CSV_COLUMNS])
    atomic_write_text(csv_path, buf.getvalue())
    return {"json": json_path, "csv": csv_path}


def _quantiles(values: list[float]) -> dict[str, float] | None:
    if not values:
        return None
    a = np.asarray(values, dtype=np.float64)
    return {
        "min": float(a.min()),
        "median": float(np.median(a)),
        "max": float(a.max()),
    }


def summarize_quality(quality: dict[str, Any]) -> dict[str, Any]:
    """Short JSON-serialisable summary (also stored in ``skyinsar_build.json``)."""
    pairs = quality["pairs"]
    trips = quality["triplets"]

    def col(name: str) -> list[float]:
        return [r[name] for r in pairs if r.get(name) is not None]

    ranked = sorted(
        (r for r in pairs if r.get("coh_mean") is not None), key=lambda r: r["coh_mean"]
    )
    scr = quality.get("screening", {})
    return {
        "num_pairs": len(pairs),
        "num_triplets": len(trips),
        "num_triplets_constant_offset": sum(1 for t in trips if t.get("modal_k")),
        "frac_off_mode": _quantiles(
            [t["frac_off_mode"] for t in trips if t.get("frac_off_mode") is not None]
        ),
        "valid_fraction": _quantiles(col("valid_fraction")),
        "coh_mean": _quantiles(col("coh_mean")),
        "cong_rms": _quantiles(col("cong_rms")),
        "cong_p95_abs": _quantiles(col("cong_p95_abs")),
        "jump_frac": _quantiles(col("jump_frac")),
        "loop_closure": {
            "loop_thre_rad": quality["loop_closure"]["loop_thre_rad"],
            "coh_min": quality["loop_closure"].get("coh_min"),
            "all_dates_fail": quality["loop_closure"].get("all_dates_fail", False),
            "num_bad_loops": quality["loop_closure"]["num_bad_loops"],
            "bad_pairs": quality["loop_closure"]["bad_pairs"],
            "suspect_dates": quality["loop_closure"]["suspect_dates"],
        },
        "lowest_coherence_pairs": [
            [r["date1"], r["date2"], round(r["coh_mean"], 4)] for r in ranked[:3]
        ],
        "screening": {
            "enabled": bool(scr.get("enabled")),
            "min_coherence": scr.get("min_coherence"),
            "max_closure_frac": scr.get("max_closure_frac"),
            "dropped": scr.get("dropped", []),
            "kept_for_connectivity": scr.get("kept_for_connectivity", []),
        },
    }


def format_quality_lines(summary: dict[str, Any]) -> list[str]:
    """A few console lines for ``skyinsar build``."""

    def rng(q: dict[str, float] | None, fmt: str = ".2f") -> str:
        if not q:
            return "n/a"
        return f"{q['median']:{fmt}} (min {q['min']:{fmt}}, max {q['max']:{fmt}})"

    lines = [
        f"Quality: coherence mean {rng(summary['coh_mean'])}, "
        f"valid pixels {rng(summary['valid_fraction'])}",
        f"  congruence RMS {rng(summary['cong_rms'], '.3f')} rad, "
        f"95th percentile of |residual| {rng(summary.get('cong_p95_abs'), '.3f')} rad, "
        f"phase-jump fraction {rng(summary['jump_frac'], '.4f')}",
        f"  closure: {summary['num_triplets']} triplets, share of pixels off the modal "
        f"integer closure {rng(summary.get('frac_off_mode'), '.4f')} "
        f"({summary['num_triplets_constant_offset']} with a scene-wide 2*pi offset)",
    ]
    lic = summary.get("loop_closure") or {}
    sus = lic.get("suspect_dates") or []
    if lic.get("all_dates_fail"):
        lines.append(
            "WARNING: The triplet loop-closure check fails for every acquisition date "
            f"(RMS >= {lic['loop_thre_rad']:g} rad on pixels with coherence >= "
            f"{lic.get('coh_min', LOOP_CLOSURE_COH_MIN):g} in all loops). This points to "
            "unwrapping errors throughout the stack rather than a corrupted acquisition, "
            "so no date is suggested for exclusion. Inspect numTriNonzeroIntAmbiguity.h5 "
            "after the MintPy run."
        )
    elif sus:
        dates = ",".join(sus)
        subject = "Suspect acquisition date" + ("s" if len(sus) > 1 else "")
        lines.append(
            f"WARNING: {subject}: {dates} - all of "
            f"{'its' if len(sus) == 1 else 'their'} interferograms fail the triplet "
            f"loop-closure check (RMS >= {lic['loop_thre_rad']:g} rad). The acquisition "
            "may be corrupted. Dates at the start or end of the stack enter only one "
            "loop, so a single bad loop is enough to make them suspect; the evidence for "
            "such dates is weaker than for dates in several loops. "
            f"To leave it out: --mintpy-opt network.excludeDate={dates}"
        )
    scr = summary["screening"]
    if scr["enabled"]:
        lines.append(
            f"  screening: dropped {len(scr['dropped'])} pair(s), "
            f"kept {len(scr['kept_for_connectivity'])} failing pair(s) "
            "to keep the network connected"
        )
    return lines
