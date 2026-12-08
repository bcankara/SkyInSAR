# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Credit usage recording: costs/usage keys of openEO job metadata (mocked, no network)."""

from __future__ import annotations

import json

import pytest

import skyinsar
from skyinsar import openeo_client as oc
from skyinsar.cli import main


class _Job:
    def __init__(self, meta):
        self._meta = meta

    def describe(self):
        if isinstance(self._meta, Exception):
            raise self._meta
        return self._meta

    def status(self):
        return self.describe().get("status", "N/A")


class _Conn:
    def __init__(self, metas):
        self.metas = metas

    def job(self, jid):
        return _Job(self.metas[jid])


def _manifest(tmp_path, ids=("j1", "j2", "j3"), **extra):
    path = tmp_path / "jobs.json"
    jobs = [{"job_id": j, "title": f"t{j}", "pairs": [["a", "b"]], **extra} for j in ids]
    path.write_text(json.dumps({"request": {"dates": [], "pairs": []}, "jobs": jobs}))
    return path


CPU = {"cpu": {"unit": "cpu-seconds", "value": 1234.5}}


class TestCollect:
    def test_costs_recorded_in_manifest(self, tmp_path):
        mf = _manifest(tmp_path, ids=("j1",))
        conn = _Conn({"j1": {"id": "j1", "status": "finished", "costs": 12.5, "usage": CPU}})
        found = oc.collect_job_usage(conn, mf, ["j1"], sleep=lambda s: None)
        assert found == {"j1": {"costs": 12.5, "usage": CPU}}
        job = json.loads(mf.read_text())["jobs"][0]
        assert job["costs"] == 12.5 and job["usage"] == CPU and job["usage_read_at"]

    def test_absent_costs_writes_nothing(self, tmp_path):
        mf = _manifest(tmp_path, ids=("j1",))
        before = mf.read_text()
        conn = _Conn({"j1": {"id": "j1", "status": "running"}})
        assert oc.collect_job_usage(conn, mf, ["j1"]) == {}
        assert mf.read_text() == before

    def test_partial_and_unreadable(self, tmp_path):
        mf = _manifest(tmp_path)
        conn = _Conn(
            {
                "j1": {"status": "finished", "costs": 3},
                "j2": {"status": "finished", "usage": CPU},  # usage but no costs
                "j3": RuntimeError("backend hiccup"),
            }
        )
        found = oc.collect_job_usage(conn, mf, ["j1", "j2", "j3"])
        assert set(found) == {"j1", "j2"}
        assert found["j2"]["costs"] is None
        jobs = {j["job_id"]: j for j in json.loads(mf.read_text())["jobs"]}
        assert jobs["j1"]["costs"] == 3.0 and "costs" not in jobs["j3"]

    def test_non_numeric_costs_ignored(self):
        assert oc._numeric_costs("12") is None and oc._numeric_costs(True) is None
        assert oc._numeric_costs(float("nan")) is None and oc._numeric_costs(2) == 2.0

    def test_totals(self):
        assert oc.total_credits([{}, {"costs": None}]) == (None, 0)
        assert oc.total_credits([{"costs": 1}, {"costs": 2.5}, {}]) == (3.5, 2)


class TestStatus:
    def test_report_has_costs_and_total(self, tmp_path):
        mf = _manifest(tmp_path)
        conn = _Conn(
            {
                "j1": {"status": "finished", "costs": 10, "usage": CPU},
                "j2": {"status": "finished", "costs": 5.5},
                "j3": {"status": "running"},
            }
        )
        rep = skyinsar.status(mf, connection=conn)
        rows = {r["job_id"]: r for r in rep["jobs"]}
        assert rows["j1"]["costs"] == 10.0 and rows["j1"]["usage"] == CPU
        assert rows["j3"]["costs"] is None
        assert rep["total_credits"] == 15.5 and rep["credits_reported"] == 2
        assert rep["exit_code"] == 4

    def test_no_costs_at_all(self, tmp_path):
        mf = _manifest(tmp_path, ids=("j1",))
        rep = skyinsar.status(mf, connection=_Conn({"j1": {"status": "finished"}}))
        assert rep["total_credits"] is None and rep["credits_reported"] == 0
        assert rep["jobs"][0]["costs"] is None

    def test_stored_costs_used_when_metadata_lacks_them(self, tmp_path):
        mf = _manifest(tmp_path, ids=("j1",), costs=7.0)
        rep = skyinsar.status(mf, connection=_Conn({"j1": {"status": "finished"}}))
        assert rep["total_credits"] == 7.0

    def test_superseded_jobs_excluded(self, tmp_path):
        mf = _manifest(tmp_path, ids=("j1", "j2"))
        doc = json.loads(mf.read_text())
        doc["jobs"][1]["superseded_by"] = "j9"
        doc["jobs"][1]["costs"] = 100
        mf.write_text(json.dumps(doc))
        rep = skyinsar.status(
            mf,
            connection=_Conn(
                {"j1": {"status": "finished", "costs": 1}, "j2": {"status": "error"}}
            ),
        )
        assert rep["total_credits"] == 1.0


class TestCli:
    def _conn(self, monkeypatch, metas):
        monkeypatch.setattr(oc, "connect_and_auth", lambda *a, **k: _Conn(metas))

    def test_table_column_and_total(self, tmp_path, monkeypatch, capsys):
        mf = _manifest(tmp_path, ids=("j1", "j2"))
        self._conn(
            monkeypatch,
            {"j1": {"status": "finished", "costs": 4}, "j2": {"status": "finished"}},
        )
        main(["status", str(mf)])
        out = capsys.readouterr().out
        assert "Credits" in out
        assert "Credits: 4 (1 of 2 jobs)" in out
        assert "n/a" in out

    def test_table_without_any_costs(self, tmp_path, monkeypatch, capsys):
        mf = _manifest(tmp_path, ids=("j1",))
        self._conn(monkeypatch, {"j1": {"status": "finished"}})
        main(["status", str(mf)])
        assert "Credits: not reported by the backend" in capsys.readouterr().out

    def test_json_total_credits(self, tmp_path, monkeypatch, capsys):
        mf = _manifest(tmp_path, ids=("j1", "j2"))
        self._conn(
            monkeypatch,
            {"j1": {"status": "finished", "costs": 1.5}, "j2": {"status": "finished", "costs": 2}},
        )
        main(["status", str(mf), "--json"])
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is True and payload["total_credits"] == 3.5

    def test_json_total_null_when_unreported(self, tmp_path, monkeypatch, capsys):
        mf = _manifest(tmp_path, ids=("j1",))
        self._conn(monkeypatch, {"j1": {"status": "finished"}})
        main(["status", str(mf), "--json"])
        assert json.loads(capsys.readouterr().out)["total_credits"] is None

    def test_info_shows_total_after_status(self, tmp_path, monkeypatch, capsys):
        mf = _manifest(tmp_path, ids=("j1", "j2"))
        self._conn(monkeypatch, {"j1": {"status": "finished", "costs": 6}, "j2": {"status": "x"}})
        with pytest.raises(SystemExit) as ei:  # one job still pending -> exit 4
            main(["status", str(mf), "--json"])
        assert ei.value.code == 4
        capsys.readouterr()
        main(["info", str(mf)])
        assert "Credits        : 6 (1 of 2 jobs)" in capsys.readouterr().out
        main(["info", str(mf), "--json"])
        info = json.loads(capsys.readouterr().out)
        assert info["total_credits"] == 6.0 and info["credits_reported"] == 1

    def test_info_without_costs(self, tmp_path, capsys):
        mf = _manifest(tmp_path)
        main(["info", str(mf)])
        assert "Credits        : none reported yet" in capsys.readouterr().out


class TestDownload:
    def test_download_records_costs(self, tmp_path, monkeypatch):
        mf = _manifest(tmp_path, ids=("j1", "j2"))
        conn = _Conn(
            {"j1": {"status": "finished", "costs": 2.0}, "j2": {"status": "running"}}
        )
        monkeypatch.setattr(
            oc,
            "download_job_results",
            lambda c, jid, out: {"job_id": jid, "downloaded": 1, "skipped": 0},
        )
        res = skyinsar.download(mf, tmp_path / "out", connection=conn)
        assert res["total_credits"] == 2.0
        rows = {r["job_id"]: r for r in res["jobs"]}
        assert rows["j1"]["costs"] == 2.0 and rows["j2"]["costs"] is None
        assert json.loads(mf.read_text())["jobs"][0]["costs"] == 2.0


def test_unwritable_manifest_does_not_fail(tmp_path, monkeypatch):
    mf = _manifest(tmp_path, ids=("j1",))

    def boom(*a, **k):
        raise OSError("read-only")

    monkeypatch.setattr(oc, "atomic_write_text", boom)
    conn = _Conn({"j1": {"status": "finished", "costs": 1}})
    assert oc.collect_job_usage(conn, mf, ["j1"])["j1"]["costs"] == 1.0


@pytest.mark.parametrize("bad", [None, [], "x"])
def test_non_dict_metadata_ignored(tmp_path, bad):
    mf = _manifest(tmp_path, ids=("j1",))
    assert oc.collect_job_usage(_Conn({"j1": bad}), mf, ["j1"]) == {}
