# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Tests for skyinsar.provenance and its use at submission and build time (no network)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from skyinsar import openeo_client as oc
from skyinsar import provenance as prov

UDP_URL = (
    "https://raw.githubusercontent.com/ESA-APEx/apex_algorithms/refs/heads/main/"
    "algorithm_catalog/eurac/sentinel1_sar_interferogram/openeo_udp/"
    "sentinel1_sar_interferogram.json"
)
CWL_URL = (
    "https://raw.githubusercontent.com/cloudinsar/s1-workflows/refs/heads/main/"
    "cwl/sar_interferogram.cwl"
)
UDP_BYTES = json.dumps({"process_graph": {"x": {"url": CWL_URL}}}).encode()


def fake_http(calls: list[str] | None = None, *, fail_api: bool = False, fail_udp: bool = False):
    def get(url: str, timeout: float = 10.0) -> bytes:
        if calls is not None:
            calls.append(url)
        if url == UDP_URL:
            if fail_udp:
                raise OSError("udp down")
            return UDP_BYTES
        if url.startswith("https://api.github.com/"):
            if fail_api:
                raise OSError("rate limited")
            sha = "a" * 40 if "ESA-APEx" in url else "b" * 40
            return json.dumps(
                [{"sha": sha, "commit": {"committer": {"date": "2026-11-20T10:00:00Z"}}}]
            ).encode()
        raise AssertionError(f"unexpected URL {url}")

    return get


def test_parse_raw_github_url():
    info = prov.parse_raw_github_url(CWL_URL)
    assert info == {
        "owner": "cloudinsar",
        "repo": "s1-workflows",
        "branch": "main",
        "path": "cwl/sar_interferogram.cwl",
    }
    assert prov.parse_raw_github_url("https://example.org/a/b/refs/heads/main/c.json") is None
    # standard form without refs/heads
    assert prov.parse_raw_github_url(
        "https://raw.githubusercontent.com/cloudinsar/s1-workflows/main/cwl/sar_interferogram.cwl"
    ) == info
    assert prov.parse_raw_github_url("https://raw.githubusercontent.com/o/r/dev/x.json") == {
        "owner": "o", "repo": "r", "branch": "dev", "path": "x.json",
    }
    # too short, tags, other host, http
    assert prov.parse_raw_github_url("https://raw.githubusercontent.com/o/r/main") is None
    assert prov.parse_raw_github_url("https://raw.githubusercontent.com/o/r/refs/tags/v1/x") is None
    assert prov.parse_raw_github_url("http://raw.githubusercontent.com/o/r/main/x.json") is None


def test_collect_records_hash_commits_and_versions():
    calls: list[str] = []
    block = prov.collect_process_provenance(
        "sentinel1_sar_interferogram", UDP_URL, http_get=fake_http(calls)
    )
    assert block["namespace"] == UDP_URL
    assert block["udp_sha256"] == hashlib.sha256(UDP_BYTES).hexdigest()
    assert block["udp_commit"]["commit_sha"] == "a" * 40
    assert block["udp_commit"]["commit_date"] == "2026-11-20T10:00:00Z"
    assert [c["url"] for c in block["cwl"]] == [CWL_URL]
    assert block["cwl"][0]["commit_sha"] == "b" * 40
    assert block["fetched_utc"].endswith("Z")
    assert block["skyinsar_version"] and "openeo_version" in block
    api_calls = [c for c in calls if c.startswith("https://api.github.com/")]
    assert any(
        "repos/ESA-APEx/apex_algorithms/commits" in c and "sha=main" in c
        and "per_page=1" in c and "path=algorithm_catalog" in c
        for c in api_calls
    )


def test_github_api_failure_is_non_fatal():
    block = prov.collect_process_provenance("p", UDP_URL, http_get=fake_http(fail_api=True))
    assert block["udp_sha256"] == hashlib.sha256(UDP_BYTES).hexdigest()
    assert block["udp_commit"]["commit_sha"] is None
    assert "rate limited" in block["udp_commit"]["reason"]
    assert block["cwl"][0]["commit_sha"] is None


def test_udp_fetch_failure_is_non_fatal():
    block = prov.collect_process_provenance("p", UDP_URL, http_get=fake_http(fail_udp=True))
    assert block["udp_sha256"] is None
    assert "udp down" in block["udp_fetch_reason"]
    assert block["cwl"] == []


def test_non_url_namespace():
    block = prov.collect_process_provenance("p", None, http_get=fake_http())
    assert block["udp_sha256"] is None and block["udp_commit"] is None
    assert "not an http" in block["udp_fetch_reason"]


def test_submission_records_provenance_even_when_network_is_down(tmp_path, monkeypatch):
    """The autouse fixture blocks the network: submission still works, values are null."""

    class Job:
        def __init__(self, jid):
            self.job_id = jid

        def start(self):
            pass

    class Cube:
        def create_job(self, title=None):
            return Job("j-001")

    class Conn:
        def datacube_from_process(self, *a, **k):
            return Cube()

    request: dict[str, Any] = {
        "track": 1, "burst_id": 2, "sub_swath": "IW1", "direction": "ascending",
        "process_namespace": UDP_URL,
    }
    manifest = tmp_path / "jobs.json"
    oc.submit_job_groups(
        Conn(), [[["2025-01-01", "2025-01-13"]]], manifest_path=manifest,
        request=request, start=True, start_delay=0.0, sleep=lambda s: None,
    )
    doc = oc.load_manifest(manifest)
    for block in (doc["request"]["process_provenance"], doc["jobs"][0]["process_provenance"]):
        assert block["namespace"] == UDP_URL
        assert block["udp_sha256"] is None and block["udp_fetch_reason"]
    assert doc["jobs"][0]["started"] is True


def test_submission_records_full_provenance(tmp_path, monkeypatch):
    monkeypatch.setattr("skyinsar.provenance._http_get", fake_http())

    class Job:
        job_id = "j-001"

        def start(self):
            pass

    class Cube:
        def create_job(self, title=None):
            return Job()

    class Conn:
        def datacube_from_process(self, *a, **k):
            return Cube()

    manifest = tmp_path / "jobs.json"
    oc.submit_job_groups(
        Conn(), [[["2025-01-01", "2025-01-13"]]], manifest_path=manifest,
        request={"track": 1, "burst_id": 2, "sub_swath": "IW1", "process_namespace": UDP_URL},
        start=True, start_delay=0.0, sleep=lambda s: None,
    )
    block = oc.load_manifest(manifest)["jobs"][0]["process_provenance"]
    assert block["udp_sha256"] == hashlib.sha256(UDP_BYTES).hexdigest()
    assert block["udp_commit"]["commit_sha"] == "a" * 40


def test_blocks_from_manifest_dedupes_and_ignores_missing(tmp_path: Path):
    block = {"namespace": UDP_URL, "udp_sha256": "x"}
    other = {"namespace": UDP_URL, "udp_sha256": "y"}
    path = tmp_path / "jobs.json"
    path.write_text(
        json.dumps(
            {
                "request": {"process_provenance": block},
                "jobs": [
                    {"process_provenance": block},
                    {"process_provenance": other},
                    {"job_id": "old"},
                ],
            }
        ),
        encoding="utf-8",
    )
    assert prov.blocks_from_manifest(path) == [block, other]
    assert prov.blocks_from_manifest(tmp_path / "missing.json") == []
    path.write_text("{}", encoding="utf-8")
    assert prov.blocks_from_manifest(path) == []
