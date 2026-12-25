# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Tests for wait_for_jobs: one list_jobs request per round, state counts, resilience."""

from __future__ import annotations

import urllib.error
from types import SimpleNamespace

import pytest

from skyinsar import openeo_client as oc
from skyinsar.cli import _DownloadProgress


def _http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://x/jobs", code, "err", {}, None)  # type: ignore[arg-type]


class Conn:
    """Mock connection. ``rounds`` is a list of {job_id: status} (or an Exception) per round."""

    def __init__(self, rounds, listed_extra=None, single=None):
        self.rounds = list(rounds)
        self.list_calls = 0
        self.job_calls: list[str] = []
        self.single = single or {}
        self.limits: list = []

    def list_jobs(self, limit=100):
        self.limits.append(limit)
        item = self.rounds[min(self.list_calls, len(self.rounds) - 1)]
        self.list_calls += 1
        if isinstance(item, Exception):
            raise item
        return [{"id": k, "status": v} for k, v in item.items()]

    def job(self, jid):
        self.job_calls.append(jid)
        return SimpleNamespace(status=lambda: self.single[jid])


def _wait(conn, ids, **kw):
    polls: list[oc.JobProgress] = []
    kw.setdefault("sleep", lambda _: None)
    res = oc.wait_for_jobs(conn, ids, on_poll=polls.append, **kw)
    return res, polls


def test_one_list_jobs_call_per_round():
    conn = Conn(
        [
            {"a": "queued", "b": "queued", "c": "queued"},
            {"a": "running", "b": "finished", "c": "queued"},
            {"a": "finished", "b": "finished", "c": "error"},
        ]
    )
    res, polls = _wait(conn, ["a", "b", "c"])
    assert conn.list_calls == 3
    assert conn.job_calls == []
    assert conn.limits == [oc.JOB_LISTING_LIMIT] * 3
    assert res == {"a": "finished", "b": "finished", "c": "error"}
    assert len(polls) == 3


def test_missing_ids_fall_back_to_single_status():
    conn = Conn([{"a": "finished"}], single={"b": "finished"})
    res, _ = _wait(conn, ["a", "b"])
    assert res == {"a": "finished", "b": "finished"}
    assert conn.job_calls == ["b"]


def test_state_counts_in_progress():
    conn = Conn(
        [
            {"a": "queued", "b": "queued", "c": "created"},
            {"a": "running", "b": "finished", "c": "canceled"},
            {"a": "finished", "b": "finished", "c": "canceled"},
        ]
    )
    ticks = iter([0.0, 10.0, 20.0, 30.0])
    _, polls = _wait(conn, ["a", "b", "c"], clock=lambda: next(ticks))
    first, second, third = polls
    assert first.counts["queued"] == 2 and first.counts["created"] == 1
    assert first.done == 0 and first.total == 3 and first.pending == 3
    assert second.counts["running"] == 1 and second.counts["finished"] == 1
    assert second.counts["canceled"] == 1 and second.done == 2
    assert third.done == 3 and third.elapsed == 30.0


def test_persistent_429_does_not_abort_and_resumes():
    errors = [_http_error(429)] * 6  # 1 + max_retries(5): the first round fails
    conn = Conn([*errors, {"a": "finished"}])
    sleeps: list[float] = []
    res, polls = _wait(conn, ["a"], poll_seconds=7.0, sleep=sleeps.append)
    assert res == {"a": "finished"}
    assert len(polls) == 1
    assert 7.0 in sleeps  # waited the normal interval after failed rounds


def test_persistent_429_respects_timeout():
    conn = Conn([_http_error(429)])
    res, polls = _wait(conn, ["a"], poll_seconds=60.0, timeout_seconds=120.0)
    assert res == {} and polls == []
    assert conn.list_calls > 1  # kept trying


def test_non_retryable_error_raises():
    conn = Conn([_http_error(401)])
    with pytest.raises(urllib.error.HTTPError):
        _wait(conn, ["a"])
    assert conn.list_calls == 1


def test_timeout_with_pending_jobs():
    conn = Conn([{"a": "queued"}])
    res, polls = _wait(conn, ["a"], poll_seconds=60.0, timeout_seconds=180.0)
    assert res == {"a": "queued"}
    assert len(polls) == 4  # rounds at 0, 60, 120, 180 s


def test_connection_without_list_jobs_uses_single_status():
    class Old:
        def job(self, jid):
            return SimpleNamespace(status=lambda: "finished")

    res, _ = _wait(Old(), ["a", "b"])
    assert res == {"a": "finished", "b": "finished"}


class TestProgressLine:
    def _progress(self, monkeypatch):
        monkeypatch.setattr("sys.stderr", SimpleNamespace(isatty=lambda: False))
        now = [0.0]
        p = _DownloadProgress(enabled=True, clock=lambda: now[0])
        lines: list[str] = []
        monkeypatch.setattr("builtins.print", lambda *a, **k: lines.append(" ".join(map(str, a))))
        return p, now, lines

    @staticmethod
    def _poll(elapsed, **counts):
        total = sum(counts.values())
        done = counts.get("finished", 0) + counts.get("error", 0) + counts.get("canceled", 0)
        return oc.JobProgress(counts, done, total, elapsed)

    def test_prints_on_change_and_every_ten_minutes(self, monkeypatch):
        p, now, lines = self._progress(monkeypatch)
        p.waiting(self._poll(60, queued=11))
        now[0] = 120
        p.waiting(self._poll(120, queued=11))  # unchanged, < 10 min
        now[0] = 599
        p.waiting(self._poll(599, queued=11))  # unchanged, still < 10 min after print
        assert lines == ["Jobs: 11 queued (of 11) - waiting 1 min"]
        now[0] = 660
        p.waiting(self._poll(660, queued=11))  # 10 min since last print
        assert lines[-1] == "Jobs: 11 queued (of 11) - waiting 11 min"
        now[0] = 700
        p.waiting(self._poll(700, queued=8, running=2, finished=1))
        assert lines[-1] == "Jobs: 8 queued, 2 running, 1 finished (of 11) - waiting 11 min"
        assert len(lines) == 3

    def test_queue_note_once_after_an_hour(self, monkeypatch):
        p, now, lines = self._progress(monkeypatch)
        p.waiting(self._poll(0, queued=3, finished=1))
        p.waiting(self._poll(3600, queued=3, finished=1))  # exactly 60 min: not yet
        assert not any("server-side" in x for x in lines)
        p.waiting(self._poll(3700, queued=3, finished=1))
        p.waiting(self._poll(3800, queued=3, finished=1))
        notes = [x for x in lines if "server-side queue" in x]
        assert notes == [_DownloadProgress.QUEUE_NOTE]

    def test_no_queue_note_when_a_job_runs(self, monkeypatch):
        p, now, lines = self._progress(monkeypatch)
        p.waiting(self._poll(0, queued=3))
        p.waiting(self._poll(4000, queued=2, running=1))
        assert not any("server-side" in x for x in lines)
