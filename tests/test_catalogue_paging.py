# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Complete CDSE catalogue retrieval: the $skip ceiling, time splitting, dedup, legacy path."""

from __future__ import annotations

import datetime as dt
import io
import json
import re
import urllib.error
import urllib.parse
from email.message import Message

import pytest

from skyinsar import acquisitions as acq
from skyinsar import api
from skyinsar import openeo_client as oc
from skyinsar.catalogue import MAX_DELIVERABLE

BASE = "https://catalogue.dataspace.copernicus.eu/odata/v1/Bursts"
T0 = dt.datetime(2020, 1, 1)
AOI = oc.bbox_to_wkt(10.3, 44.8, 10.6, 45.0)


class _Resp:
    def __init__(self, payload):
        self._data = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return None


def _ts(text: str) -> dt.datetime:
    return dt.datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.000Z")


class FakeCatalogue:
    """OData service: $top <= 1000, 422 above $skip 10000, no nextLink at the ceiling."""

    def __init__(self, n, *, with_count=True, strict_lt=True, step=1, count_lie_root=0,
                 fail_on_call=None):
        self.records = [
            {"Id": f"id{i}", "ContentDate": {"Start": (T0 + dt.timedelta(seconds=i * step))
                                             .strftime("%Y-%m-%dT%H:%M:%S.000Z")}}
            for i in range(n)
        ]
        self.with_count = with_count
        self.strict_lt = strict_lt
        self.count_lie_root = count_lie_root
        self.fail_on_call = fail_on_call
        self.calls: list[str] = []

    def _select(self, flt: str):
        lo = _ts(re.search(r"ContentDate/Start ge (\S+)", flt).group(1))
        m = re.search(r"ContentDate/Start (le|lt) (\S+)", flt)
        hi = _ts(m.group(2))
        inclusive = m.group(1) == "le" or not self.strict_lt
        return [
            r for r in self.records
            if lo <= _ts(r["ContentDate"]["Start"]) and (
                _ts(r["ContentDate"]["Start"]) < hi
                or (inclusive and _ts(r["ContentDate"]["Start"]) == hi))
        ]

    def __call__(self, req, timeout=120.0):
        url = req.full_url
        self.calls.append(url)
        if self.fail_on_call is not None and len(self.calls) == self.fail_on_call:
            hdrs = Message()
            hdrs["Retry-After"] = "3"
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", hdrs, io.BytesIO(b""))
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query, keep_blank_values=True)
        skip = int(query.get("$skip", ["0"])[0])
        top = int(query["$top"][0])
        assert top <= 1000
        if skip > 10000:
            raise urllib.error.HTTPError(url, 422, "skip too large", Message(), io.BytesIO(b""))
        selected = self._select(query["$filter"][0])
        out = {"value": selected[skip: skip + top]}
        if "$count" in query and self.with_count:
            first_call = len(self.calls) == 1
            out["@odata.count"] = len(selected) + (self.count_lie_root if first_call else 0)
        if skip + top < len(selected) and skip + top <= 10000:
            sep = "&" if "?" in url else "?"
            base = re.sub(r"&\$skip=\d+", "", url)
            out["@odata.nextLink"] = f"{base}{sep}$skip={skip + top}"
        return _Resp(out)


def _query(service, **kw):
    report: dict = {}
    recs = oc.query_burst_acquisitions(
        "2020-01-01", "2020-01-01", "VV", AOI, urlopen=service, sleep=lambda s: None,
        report=report, **kw,
    )
    return recs, report


class TestSkipCeiling:
    def test_truncation_is_fixed_by_splitting(self):
        service = FakeCatalogue(12000)
        recs, rep = _query(service)
        assert len(recs) == 12000 and len({r["Id"] for r in recs}) == 12000
        assert rep["expected_records"] == 12000 and rep["received_records"] == 12000
        assert rep["complete"] is True and rep["intervals"] > 1 and rep["pages"] > 2

    def test_without_count_old_behaviour_stops_at_11000(self):
        service = FakeCatalogue(12000, with_count=False)
        recs, rep = _query(service)
        assert len(recs) == MAX_DELIVERABLE == 11000
        assert len(service.calls) == 11  # eleven pages, as in 1.0.0
        assert rep["expected_records"] is None and rep["complete"] is None
        assert rep["intervals"] == 1

    def test_exactly_11000_needs_no_split(self):
        service = FakeCatalogue(11000)
        recs, rep = _query(service)
        assert len(recs) == 11000
        assert rep["complete"] is True and rep["intervals"] == 1 and rep["pages"] == 11

    def test_small_query_first_request_matches_1_0_0_filter(self):
        service = FakeCatalogue(5)
        recs, rep = _query(service)
        assert len(recs) == 5 and rep["pages"] == 1 and rep["intervals"] == 1
        flt = urllib.parse.parse_qs(urllib.parse.urlsplit(service.calls[0]).query)["$filter"][0]
        assert flt == (
            "ContentDate/Start ge 2020-01-01T00:00:00.000Z and "
            "ContentDate/Start le 2020-01-01T23:59:59.000Z and "
            "PolarisationChannels eq 'VV' and "
            f"OData.CSC.Intersects(area=geography'SRID=4326;{AOI}')"
        )

    def test_records_deduplicated_by_id_when_boundaries_overlap(self):
        # a service that treats the exclusive upper bound as inclusive returns the record
        # on every split boundary twice; the result must still be unique
        service = FakeCatalogue(12000, strict_lt=False)
        recs, rep = _query(service)
        assert len(recs) == 12000 and len({r["Id"] for r in recs}) == 12000
        assert rep["complete"] is True

    def test_mismatch_is_reported_not_silent(self, caplog):
        service = FakeCatalogue(40, count_lie_root=10)
        with caplog.at_level("WARNING"):
            recs, rep = _query(service)
        assert len(recs) == 40
        assert rep["expected_records"] == 50 and rep["complete"] is False
        assert any("incomplete" in m for m in caplog.messages)

    def test_rate_limit_backoff_applies_to_sub_interval_requests(self):
        slept: list[float] = []
        service = FakeCatalogue(12000, fail_on_call=4)
        report: dict = {}
        recs = oc.query_burst_acquisitions(
            "2020-01-01", "2020-01-01", "VV", AOI, urlopen=service, sleep=slept.append,
            report=report,
        )
        assert len(recs) == 12000 and slept == [3.0] and report["complete"] is True

    def test_burst_records_query_uses_same_helper(self):
        service = FakeCatalogue(12000)
        report: dict = {}
        recs = acq.query_burst_records(
            1, "IW2", T0, T0 + dt.timedelta(hours=23, minutes=59, seconds=59),
            urlopen=service, sleep=lambda s: None, report=report,
        )
        assert len(recs) == 12000 and report["complete"] is True


class TestSearchPayload:
    def test_search_reports_catalogue_block(self, monkeypatch):
        def fake(start, end, pol, wkt, *, report=None, **kw):
            report.update({"expected_records": 3, "received_records": 3, "pages": 1,
                           "intervals": 1, "complete": True})
            return []

        monkeypatch.setattr(oc, "query_burst_acquisitions", fake)
        payload = api.search(start="2020-01-01", end="2020-02-01", bbox=(10.3, 44.8, 10.6, 45.0))
        assert payload["catalogue"]["complete"] is True
        assert {"total_records", "burst_count", "bursts", "aoi", "ranking"} <= payload.keys()

    def test_cli_warns_when_incomplete(self, monkeypatch, capsys):
        from skyinsar.cli import main

        def fake(start, end, pol, wkt, *, report=None, **kw):
            report.update({"expected_records": 9, "received_records": 4, "pages": 1,
                           "intervals": 1, "complete": False})
            return []

        monkeypatch.setattr(oc, "query_burst_acquisitions", fake)
        main(["search", "--start", "2020-01-01", "--end", "2020-02-01",
              "--bbox", "10.3", "44.8", "10.6", "45.0"])
        assert "incomplete" in capsys.readouterr().err

    def test_search_without_report_has_no_catalogue_key(self, monkeypatch):
        monkeypatch.setattr(oc, "query_burst_acquisitions", lambda *a, **k: [])
        payload = api.search(start="2020-01-01", end="2020-02-01", bbox=(10.3, 44.8, 10.6, 45.0))
        assert "catalogue" not in payload


@pytest.mark.parametrize("n", [0, 1, 1000, 1001])
def test_below_ceiling_results_identical_to_plain_paging(n):
    service = FakeCatalogue(n)
    recs, rep = _query(service)
    assert [r["Id"] for r in recs] == [f"id{i}" for i in range(n)]
    assert rep["intervals"] == 1 and rep["complete"] is True


def test_every_request_asks_for_a_stable_order_and_repeats_are_dropped():
    """Without $orderby the live service repeats and skips records across pages."""
    pages = [
        {"value": [{"Id": "a"}, {"Id": "b"}], "@odata.nextLink": BASE + "?page=2"},
        {"value": [{"Id": "b"}, {"Id": "c"}]},
    ]
    urls: list[str] = []

    def opener(req, timeout=None):
        urls.append(req.full_url)
        return _Resp(pages[len(urls) - 1])

    recs = oc.query_burst_acquisitions("2020-01-01", "2020-01-31", "VV", AOI, urlopen=opener)
    assert "$orderby=" in urllib.parse.unquote(urls[0])
    assert "ContentDate/Start asc,Id asc" in urllib.parse.unquote(urls[0])
    assert [r["Id"] for r in recs] == ["a", "b", "c"]


def test_per_burst_dates_survive_repeated_records_across_pages():
    """Repeated rows across pages must not change the dates found for a burst."""

    def rec(i, burst, date):
        return {"Id": f"r{i}", "RelativeOrbitNumber": 14, "BurstId": burst,
                "SwathIdentifier": "IW2", "PlatformSerialIdentifier": "A",
                "BeginningDateTime": f"{date}T03:50:00.000Z"}

    full = [rec(i, 28163 if i % 2 else 28164, f"2020-01-{1 + i:02d}") for i in range(8)]
    pages = [
        {"value": full[:4], "@odata.nextLink": BASE + "?page=2"},
        {"value": full[2:6], "@odata.nextLink": BASE + "?page=3"},
        {"value": full[6:]},
    ]
    calls: list[str] = []

    def opener(req, timeout=None):
        calls.append(req.full_url)
        return _Resp(pages[len(calls) - 1])

    recs = oc.query_burst_acquisitions("2020-01-01", "2020-01-31", "VV", AOI, urlopen=opener)
    assert len(recs) == len(full)
    for burst in (28163, 28164):
        expected = sorted(r["BeginningDateTime"][:10] for r in full if r["BurstId"] == burst)
        assert oc.filter_bursts(recs, 14, burst, "IW2") == expected
