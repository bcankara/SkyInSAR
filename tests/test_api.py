# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Tests for the public Python API (no network): mocks mirror those used by the CLI tests."""

from __future__ import annotations

import io
import json
from unittest.mock import MagicMock, patch

import pytest

import skyinsar
from skyinsar import api
from skyinsar.constants import EXIT_ERROR, EXIT_OK, EXIT_PENDING

BBOX = (10.3, 44.8, 10.6, 45.0)


def _burst(date: str, burst_id: int = 123456, track: int = 1, swath: str = "IW2") -> dict:
    return {
        "BeginningDateTime": f"{date}T15:35:21.0Z",
        "RelativeOrbitNumber": track,
        "BurstId": burst_id,
        "SwathIdentifier": swath,
        "PlatformSerialIdentifier": "A",
        "OrbitDirection": "ASCENDING",
        "GeoFootprint": {
            "type": "Polygon",
            "coordinates": [
                [[10.0, 44.5], [11.0, 44.5], [11.0, 45.2], [10.0, 45.2], [10.0, 44.5]]
            ],
        },
    }


DATES = ("2025-11-25", "2025-12-07", "2025-12-19", "2026-01-24")


def test_public_exports():
    for name in ("search", "submit", "status", "download", "build", "run_mintpy", "connect"):
        assert name in skyinsar.__all__
        assert callable(getattr(skyinsar, name))
    # Existing exports are kept.
    for name in ("build_stack", "compute_stack_geometry", "prepare_dem", "write_mintpy_config"):
        assert name in skyinsar.__all__
    assert skyinsar.__license__ == "GPL-3.0-or-later"


class TestSearch:
    def test_returns_dict_and_writes_geojson(self, tmp_path, capsys):
        records = [_burst("2025-11-25"), _burst("2025-12-07"), _burst("2025-11-25", burst_id=1)]
        geo = tmp_path / "bursts.geojson"
        with patch("skyinsar.openeo_client.query_burst_acquisitions", return_value=records):
            res = skyinsar.search(bbox=BBOX, start="2025-11-20", end="2026-02-01", geojson=geo)
        assert res["total_records"] == 3
        assert res["burst_count"] == 2
        assert all("geofootprint" not in b for b in res["bursts"])
        assert res["geojson"] == str(geo) and geo.is_file()
        json.dumps(res)  # plain data
        assert capsys.readouterr().out == ""  # the API never prints

    def test_bad_bbox_is_usage_error(self):
        with pytest.raises(api.UsageError):
            skyinsar.search(bbox=(10.0, 5.0, 9.0, 6.0), start="2025-01-01", end="2025-02-01")
        with pytest.raises(ValueError):  # UsageError is a ValueError
            skyinsar.search(bbox=(1, 2, 3), start="2025-01-01", end="2025-02-01")


class TestSubmit:
    def _kwargs(self, manifest):
        return {
            "manifest": manifest,
            "start": "2025-11-20",
            "end": "2026-02-01",
            "bbox": BBOX,
            "track": 1,
            "burst_id": 123456,
            "sub_swath": "IW2",
            "max_pairs_per_job": 6,
        }

    def test_dry_run_then_exists_then_overwrite(self, tmp_path):
        manifest = tmp_path / "jobs.json"
        records = [_burst(d) for d in DATES]
        with (
            patch("skyinsar.openeo_client.query_burst_acquisitions", return_value=records),
            patch("skyinsar.openeo_client.connect_and_auth") as auth,
        ):
            res = skyinsar.submit(dry_run=True, **self._kwargs(manifest))
            auth.assert_not_called()
            assert res["mode"] == "dry-run"
            assert res["num_pairs"] == 5 and res["direction"] == "ascending"
            assert res["network_plan"]["num_bridge_pairs"] == 2
            assert manifest.is_file()
            with pytest.raises(FileExistsError):
                skyinsar.submit(dry_run=True, **self._kwargs(manifest))
            res2 = skyinsar.submit(dry_run=True, overwrite=True, **self._kwargs(manifest))
            assert res2["mode"] == "dry-run"

    def test_missing_arguments_and_too_few_dates(self, tmp_path):
        with pytest.raises(api.UsageError, match="start"):
            skyinsar.submit(manifest=tmp_path / "jobs.json")
        with patch(
            "skyinsar.openeo_client.query_burst_acquisitions", return_value=[_burst(DATES[0])]
        ):
            with pytest.raises(api.UsageError, match="Fewer than two"):
                skyinsar.submit(dry_run=True, **self._kwargs(tmp_path / "jobs.json"))

    def test_fresh_submit_uses_supplied_connection(self, tmp_path):
        records = [_burst(d) for d in DATES]
        conn = object()
        with (
            patch("skyinsar.openeo_client.query_burst_acquisitions", return_value=records),
            patch("skyinsar.openeo_client.connect_and_auth") as auth,
            patch(
                "skyinsar.openeo_client.submit_job_groups", return_value=[{"job_id": "j-1"}]
            ) as sub,
        ):
            res = skyinsar.submit(connection=conn, **self._kwargs(tmp_path / "jobs.json"))
        auth.assert_not_called()
        assert sub.call_args.args[0] is conn
        assert res["mode"] == "submit" and res["jobs"] == [{"job_id": "j-1"}]

    def test_resume_and_retry_require_existing_manifest(self, tmp_path):
        with pytest.raises(api.UsageError, match="not found"):
            skyinsar.submit(manifest=tmp_path / "nope.json", resume=True)
        with pytest.raises(api.UsageError):
            skyinsar.submit(manifest=tmp_path / "nope.json", resume=True, retry=True)

    def test_resume_payload(self, tmp_path):
        manifest = tmp_path / "jobs.json"
        manifest.write_text("{}", encoding="utf-8")
        fake = {
            "manifest_path": str(manifest),
            "started_existing": ["a"],
            "created_new": [],
            "manifest": {"jobs": [{}, {}]},
        }
        with patch("skyinsar.openeo_client.resume_jobs", return_value=fake):
            res = skyinsar.submit(manifest=manifest, resume=True, connection=object())
        assert res == {
            "mode": "resume",
            "manifest": str(manifest),
            "started_existing": ["a"],
            "created_new": [],
            "total_jobs": 2,
        }


class TestStatusAndDownload:
    def _manifest(self, tmp_path):
        manifest = tmp_path / "jobs.json"
        manifest.write_text(
            json.dumps({"request": {}, "jobs": [{"job_id": "j-1", "title": "p1", "pairs": []}]}),
            encoding="utf-8",
        )
        return manifest

    def test_status_returns_report(self, tmp_path):
        manifest = self._manifest(tmp_path)
        report = {"jobs": [], "counts": {}, "exit_code": EXIT_PENDING}
        with (
            patch("skyinsar.openeo_client.connect_and_auth", return_value=object()) as auth,
            patch("skyinsar.openeo_client.get_jobs_status", return_value=report) as get,
        ):
            assert skyinsar.status(manifest, wait=True, timeout=5.0) is report
        auth.assert_called_once()
        assert get.call_args.kwargs["wait"] is True
        assert get.call_args.kwargs["timeout_seconds"] == 5.0

    def test_status_missing_manifest(self, tmp_path):
        with pytest.raises(api.UsageError):
            skyinsar.status(tmp_path / "missing.json")

    def test_download_skips_unfinished_jobs(self, tmp_path):
        manifest = self._manifest(tmp_path)
        conn = MagicMock()
        conn.job.return_value.status.return_value = "running"
        notes: list[str] = []
        res = skyinsar.download(manifest, tmp_path / "raw", connection=conn, notify=notes.append)
        assert res["exit_code"] == EXIT_PENDING
        assert res["downloaded"] == 0
        assert res["jobs"][0]["status"] == "running"
        assert notes and "j-1" in notes[0]

    def test_download_finished_job(self, tmp_path):
        manifest = self._manifest(tmp_path)
        conn = MagicMock()
        conn.job.return_value.status.return_value = "finished"
        with patch(
            "skyinsar.openeo_client.download_job_results",
            return_value={"job_id": "j-1", "downloaded": 2, "skipped": 1},
        ):
            res = skyinsar.download(manifest, tmp_path / "raw", connection=conn)
        assert res["exit_code"] == EXIT_OK
        assert (res["downloaded"], res["skipped"]) == (2, 1)

    def test_download_failed_job_exit_code(self, tmp_path):
        manifest = self._manifest(tmp_path)
        conn = MagicMock()
        conn.job.return_value.status.return_value = "error"
        res = skyinsar.download(manifest, tmp_path / "raw", connection=conn, notify=lambda m: None)
        assert res["exit_code"] == EXIT_ERROR

    def test_download_empty_manifest(self, tmp_path):
        manifest = tmp_path / "jobs.json"
        manifest.write_text(json.dumps({"request": {}, "jobs": []}), encoding="utf-8")
        with pytest.raises(api.UsageError, match="no active jobs"):
            skyinsar.download(manifest, tmp_path / "raw", connection=object())


class TestRunMintpyApi:
    def _build_dir(self, tmp_path):
        d = tmp_path / "out"
        (d / "inputs").mkdir(parents=True)
        (d / "mintpy.cfg").write_text("mintpy.project.name = x\n", encoding="utf-8")
        return d

    def test_command_uses_current_interpreter(self):
        import sys

        cmd = api.mintpy_command(start="load_data", end="modify_network")
        assert cmd[:3] == [sys.executable, "-m", "mintpy.cli.smallbaselineApp"]
        assert cmd[3] == "mintpy.cfg"
        assert cmd[4:] == ["--start", "load_data", "--end", "modify_network"]
        assert api.mintpy_command(dostep="velocity")[4:] == ["--dostep", "velocity"]
        with pytest.raises(api.UsageError):
            api.mintpy_command(dostep="velocity", start="load_data")

    def test_dry_run_runs_nothing(self, tmp_path):
        d = self._build_dir(tmp_path)
        with patch("skyinsar.api.subprocess.Popen") as popen:
            res = skyinsar.run_mintpy(d, dry_run=True)
        popen.assert_not_called()
        assert res["dry_run"] is True and res["returncode"] is None
        assert not (d / api.RUN_LOG_NAME).exists()

    def test_missing_inputs_cfg_and_directory(self, tmp_path):
        with pytest.raises(api.UsageError, match="not found"):
            skyinsar.run_mintpy(tmp_path / "nope")
        empty = tmp_path / "empty"
        empty.mkdir()
        with pytest.raises(api.UsageError, match="mintpy.cfg"):
            skyinsar.run_mintpy(empty)
        (empty / "mintpy.cfg").write_text("x = 1\n", encoding="utf-8")
        with pytest.raises(api.UsageError, match="inputs"):
            skyinsar.run_mintpy(empty)

    def test_mintpy_missing(self, tmp_path, monkeypatch):
        d = self._build_dir(tmp_path)
        monkeypatch.setattr(api, "_mintpy_available", lambda: False)
        with pytest.raises(api.MintPyNotInstalledError, match=r"skyinsar\[mintpy\]"):
            skyinsar.run_mintpy(d)

    def test_streams_and_logs_output(self, tmp_path, monkeypatch):
        d = self._build_dir(tmp_path)
        monkeypatch.setattr(api, "_mintpy_available", lambda: True)
        seen = {}

        class FakePopen:
            def __init__(self, cmd, **kwargs):
                seen["cmd"], seen["kwargs"] = cmd, kwargs
                self.stdout = iter(["line one\n", "line two\n"])
                self.returncode = 0

            def wait(self, timeout=None):
                return 0

        monkeypatch.setattr(api.subprocess, "Popen", FakePopen)
        buf = io.StringIO()
        res = skyinsar.run_mintpy(d, dostep="load_data", stream=buf)
        assert buf.getvalue() == "line one\nline two\n"
        log = (d / api.RUN_LOG_NAME).read_text(encoding="utf-8")
        assert "line one\nline two\n" in log and "--dostep load_data" in log
        assert res["returncode"] == 0 and res["log_file"] == str(d / api.RUN_LOG_NAME)
        assert seen["kwargs"]["cwd"] == d
        assert seen["kwargs"]["env"]["MPLBACKEND"] == "Agg"
        assert seen["cmd"][-2:] == ["--dostep", "load_data"]

    def test_nonzero_exit_raises(self, tmp_path, monkeypatch):
        d = self._build_dir(tmp_path)
        monkeypatch.setattr(api, "_mintpy_available", lambda: True)

        class FakePopen:
            def __init__(self, cmd, **kwargs):
                self.stdout = iter(["boom\n"])

            def wait(self, timeout=None):
                return 3

        monkeypatch.setattr(api.subprocess, "Popen", FakePopen)
        with pytest.raises(api.MintPyError) as exc_info:
            skyinsar.run_mintpy(d, stream=False)
        assert exc_info.value.returncode == 3
        assert "boom" in str(exc_info.value)  # tail shown when nothing was streamed
        assert "# exit code 3" in (d / api.RUN_LOG_NAME).read_text(encoding="utf-8")


@pytest.fixture
def api_build(tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof):
    from test_cli import _make_cli_stack

    raw_dir, orbit_dir, dem_tif = _make_cli_stack(
        tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
    )
    out_dir = tmp_path / "mintpy"
    result = skyinsar.build(raw_dir, out_dir, dem=dem_tif, orbit_dir=orbit_dir, offline=True)
    return {"raw_dir": raw_dir, "dem": dem_tif, "orbit_dir": orbit_dir}, out_dir, result


def test_build_returns_paths_and_record(api_build, capsys):
    info, out_dir, result = api_build
    assert result["record"]["num_pairs"] == 1
    assert (out_dir / "inputs" / "ifgramStack.h5").is_file()
    assert (out_dir / "mintpy.cfg").is_file()
    with pytest.raises(FileExistsError):
        skyinsar.build(info["raw_dir"], out_dir, dem=info["dem"], orbit_dir=info["orbit_dir"],
                       offline=True)
    # A dry run of run_mintpy works on a real build directory without MintPy.
    res = skyinsar.run_mintpy(out_dir, start="load_data", end="modify_network", dry_run=True)
    assert res["command"][-4:] == ["--start", "load_data", "--end", "modify_network"]
