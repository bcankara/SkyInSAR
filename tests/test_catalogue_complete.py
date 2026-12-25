# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""When a catalogue retrieval counts as complete (fake OData service)."""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import urllib.parse

from skyinsar.catalogue import fetch_catalogue, format_ts

T0 = dt.datetime(2020, 1, 1)


class _Resp:
    def __init__(self, payload):
        self._data = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return None


def _service(n, *, root_lie=0, withheld=()):
    """``n`` records 1 s apart; ``root_lie`` is added to the first count, ``withheld``
    records are counted but never delivered."""
    stamps = {i: T0 + dt.timedelta(seconds=i) for i in range(n)}
    calls = []

    def opener(req, timeout=120.0):
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(req.full_url).query)
        lo, op, hi = re.match(r"(\S+) (\S+) (\S+)", query["$filter"][0]).groups()
        inside = [
            i for i, t in stamps.items()
            if format_ts(t) >= lo and (format_ts(t) < hi or (op == "le" and format_ts(t) == hi))
        ]
        calls.append(req.full_url)
        return _Resp(
            {
                "value": [{"Id": f"id{i}"} for i in inside if i not in withheld],
                "@odata.count": len(inside) + (root_lie if len(calls) == 1 else 0),
            }
        )

    return opener


def _fetch(service):
    report: dict = {}
    records = fetch_catalogue(
        "https://example.invalid/Bursts",
        lambda a, b, inclusive: f"{format_ts(a)} {'le' if inclusive else 'lt'} {format_ts(b)}",
        T0,
        T0 + dt.timedelta(seconds=63),
        urlopen=service,
        sleep=lambda _: None,
        report=report,
    )
    return records, report


def test_more_records_than_first_advertised_is_complete(caplog):
    records, report = _fetch(_service(40, root_lie=-5))
    assert len(records) == 40 and report["expected_records"] == 35
    assert report["complete"] is True
    assert "incomplete" not in caplog.text


def test_a_lost_record_is_not_hidden_by_a_low_first_count(monkeypatch):
    # a small paging limit forces the time splitting of large catalogues
    monkeypatch.setattr("skyinsar.catalogue.MAX_DELIVERABLE", 10)
    records, report = _fetch(_service(20, root_lie=-5, withheld=(3, 4)))
    assert len(records) == 18 and report["expected_records"] == 15
    assert report["complete"] is False


def test_an_interval_that_stays_short_is_split_until_it_cannot(caplog):
    caplog.set_level(logging.WARNING, logger="skyinsar")
    records, report = _fetch(_service(8, withheld=(5,)))
    assert len(records) == 7 and report["complete"] is False
    assert report["intervals"] > 3
    assert "cannot be split further" in caplog.text
