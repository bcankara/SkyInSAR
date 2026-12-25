# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Tests for skyinsar.openeo_client."""

from __future__ import annotations

import io
import json
import urllib.error
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

from skyinsar import openeo_client as oc
from skyinsar.constants import EXIT_ERROR, EXIT_OK, EXIT_PENDING


def _http_error(code: int, retry_after: str | None = None) -> urllib.error.HTTPError:
    hdrs = Message()
    if retry_after is not None:
        hdrs["Retry-After"] = retry_after
    return urllib.error.HTTPError(
        url="https://example.org/odata",
        code=code,
        msg=f"HTTP {code}",
        hdrs=hdrs,
        fp=io.BytesIO(b"rate limited"),
    )


class _FakeResponse:
    def __init__(self, payload: dict[str, Any]):
        self._data = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class _FakeAsset:
    def __init__(self, name: str, content: bytes):
        self.name = name
        self._content = content
        self.download_calls = 0

    def download(self, target: str | Path) -> Path:
        self.download_calls += 1
        Path(target).write_bytes(self._content)
        return Path(target)


class _FakeResults:
    def __init__(self, metadata: dict[str, Any], assets: list[_FakeAsset]):
        self._metadata = metadata
        self._assets = assets

    def get_metadata(self) -> dict[str, Any]:
        return self._metadata

    def get_assets(self) -> list[_FakeAsset]:
        return self._assets


class _FakeJob:
    def __init__(
        self,
        job_id: str,
        *,
        status: str = "created",
        status_seq: list[str] | None = None,
        fail_start_times: int = 0,
        start_error: Exception | None = None,
        logs: list[dict[str, str]] | None = None,
        results: _FakeResults | None = None,
    ):
        self.job_id = job_id
        self._status = status
        self._status_seq = list(status_seq) if status_seq else []
        self._fail_start_times = fail_start_times
        self._start_error = start_error
        self._logs = logs or []
        self._results = results
        self.started_calls = 0

    def start(self) -> None:
        self.started_calls += 1
        if self._start_error is not None:
            raise self._start_error
        if self._fail_start_times > 0:
            self._fail_start_times -= 1
            raise _FakeApiError(429, retry_after="3")
        self._status = "queued"

    def status(self) -> str:
        if self._status_seq:
            self._status = self._status_seq.pop(0)
        return self._status

    def logs(self) -> list[dict[str, str]]:
        return list(self._logs)

    def get_results(self) -> _FakeResults:
        assert self._results is not None
        return self._results


class _FakeApiError(Exception):
    def __init__(self, status_code: int, retry_after: str | None = None):
        super().__init__(f"API error {status_code}")
        self.http_status_code = status_code
        self.headers = {"Retry-After": retry_after} if retry_after else {}


class _FakeCube:
    def __init__(self, conn: _FakeConnection, params: dict[str, Any]):
        self._conn = conn
        self._params = params

    def create_job(self, title: str) -> _FakeJob:
        if self._conn.create_failures > 0:
            self._conn.create_failures -= 1
            raise _FakeApiError(429, retry_after="4")
        self._conn.counter += 1
        jid = f"j-{self._conn.counter:03d}"
        start_err = (
            self._conn.start_error_on_job.pop(jid, None)
            if jid in self._conn.start_error_on_job
            else None
        )
        job = _FakeJob(jid, status="created", start_error=start_err)
        self._conn.jobs[jid] = job
        self._conn.created_params[jid] = {"title": title, **self._params}
        return job


class _FakeConnection:
    def __init__(self, jobs: dict[str, _FakeJob] | None = None):
        self.jobs: dict[str, _FakeJob] = dict(jobs or {})
        self.counter = len(self.jobs)
        self.created_params: dict[str, dict[str, Any]] = {}
        self.create_failures = 0
        self.start_error_on_job: dict[str, Exception] = {}

    def datacube_from_process(
        self, process_id: str, namespace: str | None = None, **kwargs: Any
    ) -> _FakeCube:
        return _FakeCube(
            self,
            {"process_id": process_id, "namespace": namespace, **kwargs},
        )

    def job(self, job_id: str) -> _FakeJob:
        return self.jobs[job_id]


def _burst(
    date: str,
    *,
    platform: str = "A",
    track: int = 1,
    burst_id: int = 123456,
    swath: str = "IW2",
    direction: str = "ASCENDING",
    footprint: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "BeginningDateTime": f"{date}T15:35:21.000Z",
        "RelativeOrbitNumber": track,
        "BurstId": burst_id,
        "SwathIdentifier": swath,
        "PlatformSerialIdentifier": platform,
        "OrbitDirection": direction,
        "GeoFootprint": footprint,
    }


class TestRetryBackoff:
    def test_429_retry_after_and_exponential_backoff(self):
        slept: list[float] = []
        attempts = {"n": 0}

        def flaky() -> str:
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise _http_error(429, retry_after="7")
            if attempts["n"] == 2:
                raise _http_error(503)
            return "ok"

        out = oc.with_retry(flaky, base_delay=2.0, sleep=slept.append)
        assert out == "ok"
        assert attempts["n"] == 3
        assert slept == [7.0, 4.0]

    def test_non_retryable_404_raises_immediately(self):
        slept: list[float] = []

        def not_found() -> None:
            raise _http_error(404)

        with pytest.raises(urllib.error.HTTPError):
            oc.with_retry(not_found, sleep=slept.append)
        assert slept == []


class TestODataAndBursts:
    def test_odata_pagination_and_429_recovery(self):
        page1_url_seen: list[str] = []
        slept: list[float] = []
        calls = {"n": 0}

        def fake_urlopen(req, timeout=120.0):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            calls["n"] += 1
            if calls["n"] == 1:
                page1_url_seen.append(url)
                next_link = (
                    "https://catalogue.dataspace.copernicus.eu/odata/v1/Bursts?$skip=1000"
                )
                return _FakeResponse(
                    {
                        "value": [_burst("2018-06-01", platform="B")],
                        "@odata.nextLink": next_link,
                    }
                )
            if calls["n"] == 2:
                raise _http_error(429, retry_after="2")
            return _FakeResponse(
                {
                    "value": [
                        _burst("2018-06-07", platform="A"),
                        _burst("2025-11-25", platform="C"),
                        _burst("2026-01-10", platform="D"),
                    ]
                }
            )

        records = oc.query_burst_acquisitions(
            "2018-06-01",
            "2026-01-31",
            "VV",
            oc.bbox_to_wkt(10.3, 44.8, 10.6, 45.0),
            urlopen=fake_urlopen,
            sleep=slept.append,
        )
        assert len(records) == 4
        assert len(page1_url_seen) == 1
        assert slept == [2.0]
        dates = oc.filter_bursts(records, 1, 123456, "IW2")
        assert dates == ["2018-06-01", "2018-06-07", "2025-11-25", "2026-01-10"]

    def test_s1b_coverage_pct_and_geojson_export(self, tmp_path):
        aoi = oc.bbox_to_wkt(10.0, 44.0, 11.0, 45.0)
        half_poly = {
            "type": "Polygon",
            "coordinates": [
                [[10.0, 44.0], [10.5, 44.0], [10.5, 45.0], [10.0, 45.0], [10.0, 44.0]]
            ],
        }
        full_poly = {
            "type": "Polygon",
            "coordinates": [
                [[9.5, 43.5], [11.5, 43.5], [11.5, 45.5], [9.5, 45.5], [9.5, 43.5]]
            ],
        }
        records = [
            _burst("2019-05-01", platform="B", burst_id=100, footprint=half_poly),
            _burst("2019-05-07", platform="A", burst_id=100, footprint=half_poly),
            _burst("2019-05-01", platform="B", burst_id=200, footprint=full_poly),
        ]
        bursts = oc.extract_unique_bursts(records, aoi_wkt=aoi)
        by_id = {b["burst_id"]: b for b in bursts}
        assert by_id[100]["platforms"] == ["S1A", "S1B"]
        assert by_id[100]["coverage_pct"] == pytest.approx(50.0, abs=0.1)
        assert by_id[200]["coverage_pct"] == pytest.approx(100.0, abs=0.1)

        out_geojson = oc.export_bursts_geojson(tmp_path / "bursts.geojson", bursts, aoi_wkt=aoi)
        fc = json.loads(out_geojson.read_text(encoding="utf-8"))
        assert fc["type"] == "FeatureCollection"
        roles = [f["properties"]["role"] for f in fc["features"]]
        assert roles == ["aoi", "burst", "burst"]


class TestPairsAndGrouping:
    def test_connections_and_balanced_splitting(self):
        dates = [f"2025-01-{d:02d}" for d in range(1, 20, 3)]
        pairs_c1 = oc.generate_pairs(dates, max_baseline_days=12, connections=1)
        pairs_c3 = oc.generate_pairs(dates, max_baseline_days=12, connections=3)
        assert len(pairs_c1) == len(dates) - 1
        assert len(pairs_c3) > len(pairs_c1)

        # 13 pairs with default max 6 -> [5, 4, 4] chronologically balanced
        thirteen = [[f"2025-01-{i:02d}", f"2025-01-{i + 1:02d}"] for i in range(1, 14)]
        groups = oc.split_pairs_into_groups(thirteen)
        assert [len(g) for g in groups] == [5, 4, 4]
        assert sorted(p for g in groups for p in g) == thirteen

    def test_split_pairs_no_duplicate_primary_in_a_job(self):
        # Connections 1-3 from 10 dates: every date is primary of up to 3 pairs.
        dates = [f"2025-02-{d:02d}" for d in range(1, 11)]
        pairs = [[dates[i], dates[j]] for i in range(10) for j in range(i + 1, min(i + 4, 10))]
        groups = oc.split_pairs_into_groups(pairs, max_pairs_per_job=6)
        for g in groups:
            primaries = [p[0] for p in g]
            assert len(primaries) == len(set(primaries))
            assert len(g) <= 6
        assert sorted(p for g in groups for p in g) == sorted(pairs)


class TestSubmitResumeRetryStatusDownload:
    def _base_request(self, pairs: list[list[str]]) -> dict[str, Any]:
        return {
            "track": 1,
            "direction": "ascending",
            "burst_id": 123456,
            "sub_swath": "IW2",
            "polarisation": "VV",
            "rlooks": 4,
            "alooks": 1,
            "coh_window_rg": 10,
            "coh_window_az": 2,
            "max_pairs_per_job": 2,
            "pairs": pairs,
        }

    def test_orphan_protection_and_resume_incomplete_manifest(self, tmp_path):
        pairs = [
            ["2025-01-01", "2025-01-07"],
            ["2025-01-07", "2025-01-13"],
            ["2025-01-13", "2025-01-19"],
            ["2025-01-19", "2025-01-25"],
        ]
        manifest_path = tmp_path / "jobs.json"
        req = self._base_request(pairs)
        groups = oc.split_pairs_into_groups(pairs, max_pairs_per_job=2)

        # Simulate fatal error on starting job 2 after create_job already succeeded
        conn = _FakeConnection()
        conn.start_error_on_job["j-002"] = RuntimeError("simulated network drop")
        slept: list[float] = []

        with pytest.raises(RuntimeError, match="simulated network drop"):
            oc.submit_job_groups(
                conn,
                groups,
                manifest_path=manifest_path,
                request=req,
                start=True,
                start_delay=1.0,
                sleep=slept.append,
            )

        # Manifest must have recorded BOTH jobs, with j-001 started=True and j-002 started=False
        mid = oc.load_manifest(manifest_path)
        assert [(j["job_id"], j["started"]) for j in mid["jobs"]] == [
            ("j-001", True),
            ("j-002", False),
        ]

        # Now add an extra uncovered pair to request and run resume_jobs
        mid["request"]["pairs"].append(["2025-01-25", "2025-01-31"])
        oc.save_manifest(manifest_path, mid["jobs"], mid["request"])
        conn.jobs["j-002"]._start_error = None

        res = oc.resume_jobs(conn, manifest_path, start=True, start_delay=0.0, sleep=slept.append)
        assert res["started_existing"] == ["j-002"]
        assert res["created_new"] == ["j-003"]
        final = oc.load_manifest(manifest_path)
        assert all(j["started"] is True for j in final["jobs"])
        assert len(final["jobs"]) == 3

    def test_retry_marks_superseded_by_and_halves_chunk_size(self, tmp_path):
        pairs = [[f"2025-01-{i:02d}", f"2025-01-{i + 1:02d}"] for i in range(1, 7)]
        manifest_path = tmp_path / "jobs.json"
        req = self._base_request(pairs)
        req["max_pairs_per_job"] = 6
        conn = _FakeConnection(
            {
                "j-ok": _FakeJob("j-ok", status="finished"),
                "j-fail": _FakeJob("j-fail", status="error"),
            }
        )
        oc.save_manifest(
            manifest_path,
            [
                {
                    "job_id": "j-ok",
                    "title": "ok",
                    # its own pair: pairs held by another active job are not re-submitted
                    "pairs": [["2024-12-01", "2024-12-07"]],
                    "pairs_count": 1,
                    "started": True,
                },
                {
                    "job_id": "j-fail",
                    "title": "fail",
                    "pairs": pairs,  # 6 pairs -> max(2, 6 // 2) = 3 -> 2 replacement jobs [3, 3]
                    "pairs_count": 6,
                    "started": True,
                },
            ],
            req,
        )

        res = oc.retry_failed_jobs(
            conn, manifest_path, start=True, start_delay=0.0, sleep=lambda _: None
        )
        assert len(res["retried"]) == 1
        assert res["retried"][0]["failed_job_id"] == "j-fail"
        assert res["retried"][0]["chunk_size"] == 3
        assert len(res["new_jobs"]) == 2

        doc = oc.load_manifest(manifest_path)
        by_id = {j["job_id"]: j for j in doc["jobs"]}
        assert by_id["j-fail"]["superseded_by"] == res["new_jobs"]
        assert "superseded_by" not in by_id["j-ok"]
        for new_id in res["new_jobs"]:
            assert by_id[new_id]["retry_of"] == "j-fail"
            assert by_id[new_id]["pairs_count"] == 3
            assert by_id[new_id]["started"] is True

    def test_status_read_only_exit_codes_and_logs(self, tmp_path):
        manifest_path = tmp_path / "jobs.json"
        oc.save_manifest(
            manifest_path,
            [
                {"job_id": "j-old", "title": "old", "pairs": [], "superseded_by": ["j-1"]},
                {"job_id": "j-1", "title": "part1", "pairs": [["a", "b"]], "pairs_count": 1},
                {"job_id": "j-2", "title": "part2", "pairs": [["b", "c"]], "pairs_count": 1},
            ],
            {"track": 1},
        )
        raw_before = manifest_path.read_text(encoding="utf-8")

        # Pending job -> EXIT_PENDING (4)
        conn_pending = _FakeConnection(
            {
                "j-1": _FakeJob("j-1", status="finished"),
                "j-2": _FakeJob("j-2", status="running"),
            }
        )
        rep = oc.get_jobs_status(conn_pending, manifest_path, sleep=lambda _: None)
        assert rep["exit_code"] == EXIT_PENDING
        assert rep["counts"] == {
            "finished": 1,
            "failed": 0,
            "pending": 1,
            "superseded": 1,
            "total_active": 2,
        }
        assert manifest_path.read_text(encoding="utf-8") == raw_before

        # Failed job -> EXIT_ERROR (1) with logs
        conn_failed = _FakeConnection(
            {
                "j-1": _FakeJob("j-1", status="finished"),
                "j-2": _FakeJob(
                    "j-2", status="error", logs=[{"level": "error", "message": "OOM killed"}]
                ),
            }
        )
        rep_fail = oc.get_jobs_status(
            conn_failed, manifest_path, include_logs=True, sleep=lambda _: None
        )
        assert rep_fail["exit_code"] == EXIT_ERROR
        assert rep_fail["jobs"][1]["logs"][0]["message"] == "OOM killed"

        # Wait until finished -> EXIT_OK (0)
        conn_wait = _FakeConnection(
            {
                "j-1": _FakeJob("j-1", status="finished"),
                "j-2": _FakeJob("j-2", status_seq=["running", "finished"]),
            }
        )
        rep_ok = oc.get_jobs_status(
            conn_wait, manifest_path, wait=True, poll_seconds=1.0, sleep=lambda _: None
        )
        assert rep_ok["exit_code"] == EXIT_OK

    def test_download_idempotent_atomic_and_per_job_metadata(self, tmp_path):
        tif_bytes = b"II\x2a\x00dummy-tiff-payload"
        asset1 = _FakeAsset("phase_coh_20251125T153521_20251201T153418.tif", tif_bytes)
        meta1 = {"id": "j-101", "providers": []}
        conn = _FakeConnection(
            {"j-101": _FakeJob("j-101", status="finished", results=_FakeResults(meta1, [asset1]))}
        )
        out_dir = tmp_path / "dl"

        first = oc.download_job_results(conn, "j-101", out_dir, sleep=lambda _: None)
        assert first["downloaded"] == 1
        assert first["skipped"] == 0
        assert (out_dir / "job-results_j-101.json").is_file()
        assert (out_dir / asset1.name).read_bytes() == tif_bytes
        assert list(out_dir.glob("*.part.*")) == []

        # Second call skips valid existing GeoTIFF without re-downloading
        second = oc.download_job_results(conn, "j-101", out_dir, sleep=lambda _: None)
        assert second["downloaded"] == 0
        assert second["skipped"] == 1
        assert asset1.download_calls == 1
