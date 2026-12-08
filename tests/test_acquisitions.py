# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Tests for skyinsar.acquisitions (multi-job consistency, S1A-D, pagination)."""

from __future__ import annotations

import datetime as dt
import io
import json
import urllib.error
from email.message import Message
from unittest.mock import patch

import pytest

from skyinsar.acquisitions import (
    build_acquisition_table,
    match_acquisitions,
    parse_acquisition_times,
    query_burst_records,
    read_job_context,
)


def _record(start: str, platform: str = "A", direction: str = "ASCENDING") -> dict:
    return {
        "BeginningDateTime": start,
        "AzimuthTime": start.replace(":21.", ":20."),
        "PlatformSerialIdentifier": platform,
        "OrbitDirection": direction,
        "RelativeOrbitNumber": 1,
        "BurstId": 123456,
        "SwathIdentifier": "IW2",
        "ParentProductName": f"S1{platform}_IW_SLC__1SDV_X.SAFE",
    }


def _published_job_doc(
    *,
    burst_id: int = 123456,
    sub_swath: str = "IW2",
    polarization: str = "VV",
    n_rg_looks: int = 4,
    n_az_looks: int = 1,
    pairs: list[list[str]] | None = None,
) -> dict:
    return {
        "providers": [
            {
                "processing:expression": {
                    "format": "openeo",
                    "expression": {
                        "saveresult1": {
                            "process_id": "save_result",
                            "result": True,
                            "arguments": {"data": {"from_node": "s1"}, "format": "GTiff"},
                        },
                        "s1": {
                            "process_id": "sentinel1_sar_interferogram",
                            "arguments": {
                                "InSAR_pairs": pairs or [["2025-11-25", "2025-12-01"]],
                                "burst_id": burst_id,
                                "coherence_window_az": 2,
                                "coherence_window_rg": 10,
                                "n_az_looks": n_az_looks,
                                "n_rg_looks": n_rg_looks,
                                "polarization": polarization,
                                "sub_swath": sub_swath,
                            },
                        },
                    },
                }
            }
        ]
    }


@pytest.fixture
def raw_dir(tmp_path):
    for name in (
        "phase_coh_20251125T153521_20251201T153418.tif",
        "phase_coh_20251125T153521_20251207T153520.tif",
    ):
        (tmp_path / name).write_bytes(b"x")
    job = {
        "providers": [
            {
                "processing:expression": {
                    "expression": {
                        "runcwltostac1": {
                            "process_id": "run_cwl_to_stac",
                            "arguments": {
                                "context": {
                                    "burst_id": 123456,
                                    "sub_swath": "IW2",
                                    "polarization": "vv",
                                    "n_rg_looks": 4,
                                }
                            },
                        },
                        "export": {"process_id": "export_workspace", "arguments": {}},
                    }
                }
            }
        ]
    }
    (tmp_path / "job-results.json").write_text(json.dumps(job), encoding="utf-8")
    return tmp_path


class TestParsing:
    def test_times_from_file_names(self, raw_dir):
        times = parse_acquisition_times(raw_dir)
        assert times == {
            "20251125": dt.datetime(2025, 11, 25, 15, 35, 21),
            "20251201": dt.datetime(2025, 12, 1, 15, 34, 18),
            "20251207": dt.datetime(2025, 12, 7, 15, 35, 20),
        }

    def test_conflicting_times_raise(self, raw_dir):
        (raw_dir / "phase_coh_20251125T153530_20251213T153418.tif").write_bytes(b"x")
        with pytest.raises(ValueError, match="two start times"):
            parse_acquisition_times(raw_dir)

    def test_job_context_legacy_cwl(self, raw_dir):
        ctx = read_job_context(raw_dir)
        assert ctx["burst_id"] == 123456
        assert ctx["sub_swath"] == "IW2"
        assert ctx["polarization"] == "VV"

    def test_job_context_missing(self, tmp_path):
        assert read_job_context(tmp_path) == {}

    def test_job_context_published_process_and_multi_job_merge(self, tmp_path):
        (tmp_path / "job-metadata.json").write_text(json.dumps([1, 2]), encoding="utf-8")
        (tmp_path / "job-results_j1.json").write_text(
            json.dumps(_published_job_doc(pairs=[["2025-11-25", "2025-12-01"]])),
            encoding="utf-8",
        )
        (tmp_path / "job-results_j2.json").write_text(
            json.dumps(_published_job_doc(pairs=[["2025-12-01", "2025-12-07"]])),
            encoding="utf-8",
        )
        ctx = read_job_context(tmp_path)
        assert ctx["burst_id"] == 123456
        assert ctx["sub_swath"] == "IW2"
        assert ctx["polarization"] == "VV"
        assert ctx["n_rg_looks"] == 4
        assert len(ctx["InSAR_pairs"]) == 2

    def test_multi_job_results_conflict_raises(self, tmp_path):
        (tmp_path / "job-results_j1.json").write_text(
            json.dumps(_published_job_doc(burst_id=123456, n_rg_looks=4)),
            encoding="utf-8",
        )
        (tmp_path / "job-results_j2.json").write_text(
            json.dumps(_published_job_doc(burst_id=123457, n_rg_looks=4)),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="Conflicting 'burst_id'"):
            read_job_context(tmp_path)

        # Also catch look mismatch across multiple jobs
        d2 = tmp_path / "looks_conflict"
        d2.mkdir()
        (d2 / "job-results_j1.json").write_text(
            json.dumps(_published_job_doc(n_rg_looks=4)), encoding="utf-8"
        )
        (d2 / "job-results_j2.json").write_text(
            json.dumps(_published_job_doc(n_rg_looks=8)), encoding="utf-8"
        )
        with pytest.raises(ValueError, match="Conflicting 'n_rg_looks'"):
            read_job_context(d2)


class TestMatchingAndPagination:
    def test_match_supports_s1a_s1b_s1c_s1d(self):
        times = {
            "20180601": dt.datetime(2018, 6, 1, 15, 35, 21),
            "20251125": dt.datetime(2025, 11, 25, 15, 35, 21),
            "20251201": dt.datetime(2025, 12, 1, 15, 35, 21),
        }
        records = [
            _record("2018-06-01T15:35:21.1Z", platform="B"),
            _record("2025-11-25T15:35:21.2Z", platform="A"),
            _record("2025-12-01T15:35:21.3Z", platform="D"),
        ]
        table = match_acquisitions(times, records)
        assert [r["platform"] for r in table] == ["S1B", "S1A", "S1D"]

    def test_missing_record_raises(self):
        times = {"20251125": dt.datetime(2025, 11, 25, 15, 35, 21)}
        with pytest.raises(LookupError):
            match_acquisitions(times, [_record("2025-11-25T15:40:00.0Z")])

    def test_query_burst_records_pagination_and_429_retry(self):
        slept: list[float] = []
        calls = {"n": 0}

        class _Resp:
            def __init__(self, body: dict):
                self._b = json.dumps(body).encode("utf-8")

            def read(self) -> bytes:
                return self._b

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

        def fake_urlopen(req, timeout=120.0):
            calls["n"] += 1
            if calls["n"] == 1:
                hdrs = Message()
                hdrs["Retry-After"] = "1"
                raise urllib.error.HTTPError(
                    req.full_url, 429, "Too Many Requests", hdrs, io.BytesIO(b"")
                )
            if calls["n"] == 2:
                next_url = "https://catalogue.dataspace.copernicus.eu/odata/v1/Bursts?$skip=1"
                return _Resp(
                    {
                        "value": [_record("2025-11-25T15:35:21.0Z", platform="B")],
                        "@odata.nextLink": next_url,
                    }
                )
            return _Resp({"value": [_record("2025-12-01T15:35:21.0Z", platform="A")]})

        recs = query_burst_records(
            123456,
            "IW2",
            dt.datetime(2025, 11, 20),
            dt.datetime(2025, 12, 5),
            urlopen=fake_urlopen,
            sleep=slept.append,
        )
        assert len(recs) == 2
        assert slept == [1.0]


class TestBuildTable:
    def test_uses_job_context(self, raw_dir):
        records = [
            _record("2025-11-25T15:35:21.2Z"),
            _record("2025-12-01T15:34:18.6Z", platform="C"),
            _record("2025-12-07T15:35:20.1Z"),
        ]
        with patch("skyinsar.acquisitions.query_burst_records", return_value=records) as q:
            table = build_acquisition_table(raw_dir)
        assert q.call_args.args[:2] == (123456, "IW2")
        assert [r["platform"] for r in table] == ["S1A", "S1C", "S1A"]

    def test_mixed_directions_raise(self, raw_dir):
        records = [
            _record("2025-11-25T15:35:21.2Z"),
            _record("2025-12-01T15:34:18.6Z", direction="DESCENDING"),
            _record("2025-12-07T15:35:20.1Z"),
        ]
        with patch("skyinsar.acquisitions.query_burst_records", return_value=records):
            with pytest.raises(ValueError, match="mixes orbit directions"):
                build_acquisition_table(raw_dir)

    def test_unknown_burst_raises(self, tmp_path):
        (tmp_path / "phase_coh_20251125T153521_20251201T153418.tif").write_bytes(b"x")
        with pytest.raises(ValueError, match="Burst id"):
            build_acquisition_table(tmp_path)
