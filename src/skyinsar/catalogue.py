"""Complete retrieval from the CDSE OData Bursts catalogue.

The catalogue pages with ``$top`` <= 1000 and refuses ``$skip`` > 10000 (HTTP 422); the page at
``$skip=10000`` carries no ``@odata.nextLink``. A single query therefore delivers at most 11 000
records and a naive next-link loop stops there without any error. This module asks for
``$count=true`` on the first request and, when the advertised count exceeds what paging can
deliver (or what was received), bisects the time range into half-open UTC sub-intervals that
together cover exactly the requested range, fetches each completely, deduplicates by record
``Id`` and verifies the total against the advertised count.

When the service returns no count the behaviour is the classic next-link loop.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

PAGE_SIZE = 1000
#: Highest ``$skip`` the service accepts; one more page is delivered at that skip.
SKIP_CEILING = 10000
#: Records one query can deliver by paging (skip 0..10000 in steps of PAGE_SIZE).
MAX_DELIVERABLE = SKIP_CEILING + PAGE_SIZE
#: Bound on the recursion depth of the time bisection (2**depth sub-intervals at most).
MAX_SPLIT_DEPTH = 14

_TS = "%Y-%m-%dT%H:%M:%S.000Z"
#: Stable sort order for ``$skip`` paging. Without it the service returns pages in an
#: unstable order: on 2026-12-15 a 4533-record query delivered 4533 rows but only 3830
#: distinct ``Id`` values (records repeated across pages and others never returned).
ORDER_BY = "ContentDate/Start asc,Id asc"

# Builds the OData $filter for [lo, hi) (hi_inclusive False) or [lo, hi] (True).
FilterBuilder = Callable[[dt.datetime, dt.datetime, bool], str]


def format_ts(value: dt.datetime) -> str:
    """Format a naive-UTC datetime as the catalogue's ``YYYY-MM-DDTHH:MM:SS.000Z``."""
    return value.strftime(_TS)


def _record_key(rec: dict[str, Any]) -> Any:
    return rec.get("Id") if isinstance(rec, dict) else None


def _dedupe(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop repeated records (same ``Id``), keeping the first occurrence and the order."""
    seen: set[Any] = set()
    out: list[dict[str, Any]] = []
    for rec in records:
        key = _record_key(rec)
        if key is not None:
            if key in seen:
                continue
            seen.add(key)
        out.append(rec)
    return out


def fetch_catalogue(
    base_url: str,
    build_filter: FilterBuilder,
    lo: dt.datetime,
    hi: dt.datetime,
    *,
    urlopen: Callable[..., Any] | None = None,
    timeout: float = 120.0,
    sleep: Callable[[float], None] | None = None,
    report: dict[str, Any] | None = None,
    max_depth: int = MAX_SPLIT_DEPTH,
    operation: str = "CDSE OData page",
) -> list[dict[str, Any]]:
    """Fetch all catalogue records with ``lo <= ContentDate/Start <= hi``.

    ``build_filter(a, b, b_inclusive)`` must return the complete ``$filter`` expression for the
    interval; it is called with ``(lo, hi, True)`` for the whole range. Every request goes
    through :func:`skyinsar.openeo_client.with_retry` (429/5xx backoff).

    ``report``, when given, is filled with ``expected_records`` (advertised count or ``None``),
    ``received_records``, ``pages``, ``intervals`` and ``complete`` (``None`` when the service
    returned no count).
    """
    from skyinsar.openeo_client import with_retry

    opener = urlopen or urllib.request.urlopen
    state = {"pages": 0, "intervals": 0, "incomplete": 0}

    def _get(url: str) -> dict[str, Any]:
        state["pages"] += 1
        label = f"{operation} {state['pages']}"

        def _fetch(target: str = url) -> dict[str, Any]:
            req = urllib.request.Request(target, headers={"User-Agent": "skyinsar"})
            with opener(req, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))

        return with_retry(_fetch, sleep=sleep, operation=label)

    def _url(a: dt.datetime, b: dt.datetime, b_inclusive: bool) -> str:
        flt = urllib.parse.quote(build_filter(a, b, b_inclusive))
        order = urllib.parse.quote(ORDER_BY)
        return f"{base_url}?$filter={flt}&$top={PAGE_SIZE}&$count=true&$orderby={order}"

    def _walk(
        a: dt.datetime, b: dt.datetime, b_inclusive: bool, depth: int
    ) -> tuple[list[dict[str, Any]], Any]:
        state["intervals"] += 1
        first_url = _url(a, b, b_inclusive)
        data = _get(first_url)
        count = data.get("@odata.count")
        recs = list(data.get("value", []))
        if not isinstance(count, int) or isinstance(count, bool):
            # Legacy path: no usable count, just follow the links.
            url = data.get("@odata.nextLink")
            while url:
                page = _get(url)
                recs.extend(page.get("value", []))
                url = page.get("@odata.nextLink")
            return _dedupe(recs), None

        splittable = depth < max_depth and (b - a) >= dt.timedelta(seconds=2)
        if count > MAX_DELIVERABLE and splittable:
            return _split(a, b, b_inclusive, depth, count)

        url = data.get("@odata.nextLink")
        while url:
            page = _get(url)
            recs.extend(page.get("value", []))
            url = page.get("@odata.nextLink")
        recs = _dedupe(recs)
        if len(recs) < count and splittable:
            return _split(a, b, b_inclusive, depth, count)
        if len(recs) < count:
            state["incomplete"] += 1
            logger.warning(
                "CDSE catalogue interval %s .. %s delivered %d of %d records and cannot be "
                "split further.",
                format_ts(a),
                format_ts(b),
                len(recs),
                count,
            )
        return recs, count

    def _split(
        a: dt.datetime, b: dt.datetime, b_inclusive: bool, depth: int, count: int
    ) -> tuple[list[dict[str, Any]], Any]:
        half = (b - a) / 2
        mid = (a + half).replace(microsecond=0)
        if mid <= a:
            mid = a + dt.timedelta(seconds=1)
        logger.info(
            "CDSE catalogue interval holds %d records; splitting at %s (depth %d).",
            count,
            format_ts(mid),
            depth + 1,
        )
        left, _ = _walk(a, mid, False, depth + 1)
        right, _ = _walk(mid, b, b_inclusive, depth + 1)
        merged: list[dict[str, Any]] = []
        seen: set[Any] = set()
        for rec in left + right:
            key = _record_key(rec)
            if key is not None:
                if key in seen:
                    continue
                seen.add(key)
            merged.append(rec)
        return merged, count

    records, expected = _walk(lo, hi, True, 0)

    complete: bool | None
    if expected is None:
        complete = None
    else:
        # More records than first counted is no loss (new ones can be published while
        # paging); an interval that stayed short is, whatever the total says.
        complete = len(records) >= expected and state["incomplete"] == 0
        if not complete:
            logger.warning(
                "CDSE catalogue is incomplete: %d record(s) retrieved, %d advertised.",
                len(records),
                expected,
            )
    if report is not None:
        report.update(
            {
                "expected_records": expected,
                "received_records": len(records),
                "pages": state["pages"],
                "intervals": state["intervals"],
                "complete": complete,
            }
        )
    return records
