# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Tests for the automatic retry of server-side job failures (download --wait)."""

from __future__ import annotations

import pytest

import skyinsar
from skyinsar import openeo_client as oc
from skyinsar.constants import EXIT_ERROR, EXIT_OK

NO_SPACE = [{"level": "error", "message": "OSError: [Errno 28] No space left on device"}]
NO_CREDITS = [{"level": "error", "message": "402 Payment Required: insufficient credits"}]
FORBIDDEN = [{"level": "error", "message": "HTTP 403 Forbidden"}]
BAD_PARAMS = [{"level": "error", "message": "ProcessParameterInvalid: burst_id"}]


class FakeJob:
    def __init__(self, job_id, status, logs=None, costs=None):
        self.job_id = job_id
        self._status = status
        self._logs = logs or []
        self._costs = costs

    def status(self):
        return self._status

    def logs(self):
        return list(self._logs)

    def describe(self):
        return {} if self._costs is None else {"costs": self._costs}

    def start(self):
        return None


class FakeCube:
    def __init__(self, conn):
        self.conn = conn

    def create_job(self, title):
        self.conn.counter += 1
        jid = f"new-{self.conn.counter}"
        job = FakeJob(jid, self.conn.new_status, costs=self.conn.new_costs)
        self.conn.jobs[jid] = job
        return job


class FakeConn:
    def __init__(self, jobs, new_status="finished", new_costs=None):
        self.jobs = {j.job_id: j for j in jobs}
        self.counter = 0
        self.new_status = new_status
        self.new_costs = new_costs

    def datacube_from_process(self, *args, **kwargs):
        return FakeCube(self)

    def job(self, job_id):
        return self.jobs[job_id]


def _pairs(n, start=1):
    return [[f"2026-01-{i:02d}", f"2026-01-{i + 1:02d}"] for i in range(start, start + n)]


def _write(tmp_path, entries, n_request_pairs=None):
    request = {
        "track": 1,
        "direction": "ascending",
        "burst_id": 1,
        "sub_swath": "IW2",
        "pairs": _pairs(n_request_pairs or sum(len(e["pairs"]) for e in entries)),
    }
    path = tmp_path / "jobs.json"
    oc.save_manifest(path, entries, request)
    return path


def _entry(jid, pairs, part, **extra):
    return {
        "job_id": jid,
        "pairs": pairs,
        "pairs_count": len(pairs),
        "part": part,
        "title": f"p{part}",
        "started": True,
        **extra,
    }


def _run(conn, path, **kw):
    notes: list[str] = []
    kw.setdefault("start_delay", 0.0)
    res = oc.wait_and_retry_jobs(
        conn, path, sleep=lambda _: None, notify=notes.append, **kw
    )
    return res, notes


class TestClassification:
    @pytest.mark.parametrize(
        ("logs", "retryable", "text"),
        [
            (NO_SPACE, True, "No space left on device"),
            ([{"level": "error", "message": "RemoteProcessFailure: x"}], True, "RemoteProcess"),
            (
                [{"level": "error", "message": "Found a queued exception, canceling "
                  "outstanding futures"}],
                True,
                "timeout",
            ),
            (NO_CREDITS, False, "credits"),
            (FORBIDDEN, False, "authorization"),
            (BAD_PARAMS, False, "invalid process"),
            ([], True, "unknown"),
            ([{"level": "error", "message": "something odd"}], True, "something odd"),
            # only error-level lines count
            ([{"level": "info", "message": "HTTP 403 Forbidden"}], True, "unknown"),
        ],
    )
    def test_reasons(self, logs, retryable, text):
        conn = FakeConn([FakeJob("j", "error", logs)])
        ok, reason = oc.classify_job_failure(conn, "j")
        assert ok is retryable
        assert text in reason

    def test_unreadable_logs_are_unknown(self):
        class Broken:
            def job(self, _):
                raise RuntimeError("down")

        ok, reason = oc.classify_job_failure(Broken(), "j", sleep=lambda _: None)
        assert ok and reason == "unknown cause"


class TestWaitAndRetry:
    def test_retries_once_and_downloads_replacements(self, tmp_path):
        p1 = _pairs(6)
        path = _write(tmp_path, [_entry("a", p1, 1)])
        conn = FakeConn([FakeJob("a", "error", NO_SPACE)])
        res, notes = _run(conn, path)
        assert len(res["retries"]) == 1
        assert list(res["statuses"]) == ["new-1", "new-2"]
        assert set(res["statuses"].values()) == {"finished"}
        assert notes == [
            "Job Part1 failed on the server (No space left on device); re-submitting its "
            "6 pairs as 2 smaller jobs (automatic retry 1 of 1)."
        ]
        doc = oc.load_manifest(path)
        by = {e["job_id"]: e for e in doc["jobs"]}
        assert by["a"]["superseded_by"] == ["new-1", "new-2"]
        assert by["a"]["failure_reason"] == "No space left on device"
        for jid in ("new-1", "new-2"):
            e = by[jid]
            assert e["auto_retry"] is True and e["retry_attempt"] == 1
            assert e["retry_of"] == "a" and e["retry_reason"] == "No space left on device"
            assert e["retry_at"]

    def test_replacements_failing_end_without_second_retry(self, tmp_path):
        path = _write(tmp_path, [_entry("a", _pairs(6), 1)])
        conn = FakeConn([FakeJob("a", "error", NO_SPACE)], new_status="error")
        res, notes = _run(conn, path)
        assert len(notes) == 1
        assert set(res["statuses"].values()) == {"error"}
        assert len(oc.active_jobs(oc.load_manifest(path))) == 2

    def test_lineage_limit_survives_restart(self, tmp_path):
        path = _write(tmp_path, [_entry("a", _pairs(2), 1, retry_attempt=1, auto_retry=True)])
        conn = FakeConn([FakeJob("a", "error", NO_SPACE)])
        res, notes = _run(conn, path)
        assert res["retries"] == [] and notes == []
        assert conn.counter == 0

    def test_max_retries_two_allows_second_attempt(self, tmp_path):
        path = _write(tmp_path, [_entry("a", _pairs(2), 1, retry_attempt=1)])
        conn = FakeConn([FakeJob("a", "error", NO_SPACE)])
        res, _ = _run(conn, path, max_retries=2)
        assert res["retries"][0]["attempt"] == 2

    def test_zero_disables(self, tmp_path):
        path = _write(tmp_path, [_entry("a", _pairs(2), 1)])
        conn = FakeConn([FakeJob("a", "error", NO_SPACE)])
        res, notes = _run(conn, path, max_retries=0)
        assert res["retries"] == [] and notes == [] and conn.counter == 0
        assert res["statuses"] == {"a": "error"}

    @pytest.mark.parametrize("logs", [NO_CREDITS, FORBIDDEN, BAD_PARAMS])
    def test_permanent_causes_not_retried(self, tmp_path, logs):
        path = _write(tmp_path, [_entry("a", _pairs(2), 1)])
        conn = FakeConn([FakeJob("a", "error", logs)])
        res, notes = _run(conn, path)
        assert conn.counter == 0 and res["retries"] == []
        assert len(notes) == 1 and "not re-submitted" in notes[0]

    def test_canceled_job_is_not_retried(self, tmp_path):
        path = _write(tmp_path, [_entry("a", _pairs(1), 1)])
        conn = FakeConn([FakeJob("a", "canceled", [])])
        res, notes = _run(conn, path)
        assert res["retries"] == [] and conn.counter == 0
        assert "was canceled; not re-submitted" in notes[0]

    def test_credit_cap_blocks_expensive_retry(self, tmp_path):
        # 3 finished jobs of 6 pairs (10 credits each) and one failed job of 6 pairs:
        # 24 pairs in the request; retry cost 10 vs 25 % of 40 = 10 -> allowed ...
        ok1 = _entry("ok1", _pairs(6), 1, costs=10.0)
        ok2 = _entry("ok2", _pairs(6, 7), 2, costs=10.0)
        ok3 = _entry("ok3", _pairs(6, 13), 3, costs=10.0)
        bad = _entry("bad", _pairs(6, 19), 4)
        path = _write(tmp_path, [ok1, ok2, ok3, bad])
        jobs = [FakeJob(j, "finished", costs=10.0) for j in ("ok1", "ok2", "ok3")]
        conn = FakeConn([*jobs, FakeJob("bad", "error", NO_SPACE)])
        res, _ = _run(conn, path)
        assert len(res["retries"]) == 1

        # ... but with only 2 finished of 12 pairs the same retry is 50 % -> blocked
        path2 = tmp_path / "second"
        path2.mkdir()
        p = _write(path2, [_entry("x", _pairs(6), 1, costs=10.0), _entry("y", _pairs(6, 7), 2)])
        conn2 = FakeConn([FakeJob("x", "finished", costs=10.0), FakeJob("y", "error", NO_SPACE)])
        res2, notes = _run(conn2, p)
        assert res2["retries"] == [] and conn2.counter == 0
        assert "not re-submitted automatically" in notes[0] and "credit" in notes[0]

    def test_no_credit_data_allows_attempt(self, tmp_path):
        path = _write(tmp_path, [_entry("x", _pairs(2), 1), _entry("y", _pairs(2, 3), 2)])
        conn = FakeConn([FakeJob("x", "finished"), FakeJob("y", "error", NO_SPACE)])
        res, _ = _run(conn, path)
        assert len(res["retries"]) == 1

    def test_cumulative_cap_counts_earlier_automatic_retries(self):
        manifest = {
            "request": {"pairs": _pairs(24)},
            "jobs": [
                {"job_id": f"f{i}", "pairs_count": 6, "costs": 10.0} for i in range(3)
            ]
            + [{"job_id": "r", "pairs_count": 6, "auto_retry": True, "retry_cost_estimate": 8.0}],
        }
        statuses = {f"f{i}": "finished" for i in range(3)}
        ok, per_pair, _ = oc.auto_retry_allowed(manifest, statuses, 6)
        assert not ok and per_pair == pytest.approx(10 / 6)
        manifest["jobs"][-1]["retry_cost_estimate"] = 0.0
        assert oc.auto_retry_allowed(manifest, statuses, 6)[0]


class TestApiDownload:
    def _manifest(self, tmp_path):
        return _write(tmp_path, [_entry("a", _pairs(4), 1)])

    def test_download_wait_retries_and_downloads_replacements(self, tmp_path, monkeypatch):
        path = self._manifest(tmp_path)
        conn = FakeConn([FakeJob("a", "error", NO_SPACE)])
        got: list[str] = []
        monkeypatch.setattr(
            oc,
            "download_job_results",
            lambda c, jid, out: got.append(jid) or {"downloaded": 1, "skipped": 0, "job_id": jid},
        )
        notes: list[str] = []
        res = skyinsar.download(
            path, tmp_path / "raw", wait=True, connection=conn, notify=notes.append
        )
        assert res["exit_code"] == EXIT_OK
        assert got == ["new-1", "new-2"]
        assert len(res["auto_retries"]) == 1 and len(notes) == 1

    def test_download_wait_no_retry(self, tmp_path):
        path = self._manifest(tmp_path)
        conn = FakeConn([FakeJob("a", "error", NO_SPACE)])
        res = skyinsar.download(
            path, tmp_path / "raw", wait=True, connection=conn, max_retries=0,
            notify=lambda m: None,
        )
        assert res["exit_code"] == EXIT_ERROR and res["auto_retries"] == []

    def test_download_without_wait_never_retries(self, tmp_path):
        path = self._manifest(tmp_path)
        conn = FakeConn([FakeJob("a", "error", NO_SPACE)])
        res = skyinsar.download(path, tmp_path / "raw", connection=conn, notify=lambda m: None)
        assert res["exit_code"] == EXIT_ERROR and conn.counter == 0


def test_cli_flags(tmp_path):
    from skyinsar import cli

    parser = cli.build_parser()
    ns = parser.parse_args(["download", "j.json", "-o", "raw", "--no-retry"])
    assert ns.no_retry is True and ns.max_retries == 1
    ns = parser.parse_args(["download", "j.json", "-o", "raw", "--max-retries", "3"])
    assert ns.max_retries == 3
    assert "--no-retry" not in _help(parser, "download")
    assert "--no-retry" in _help(cli.build_parser(show_all=True), "download")


def _help(parser, sub):
    import argparse

    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action.choices[sub].format_help()
    raise AssertionError("no subparsers")


