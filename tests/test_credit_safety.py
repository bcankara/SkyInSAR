# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""No job is created or started that the user did not ask for (all backends are fakes)."""

from __future__ import annotations

import logging

import pytest
import requests

import skyinsar
from skyinsar import openeo_client as oc
from skyinsar.cli import main


class Job:
    def __init__(self, conn, job_id, status="created", logs=None):
        self.conn, self.job_id, self.state = conn, job_id, status
        self.log_entries = logs or []
        self.starts = 0

    def status(self):
        return self.state

    def logs(self):
        return list(self.log_entries)

    def describe(self):
        return {}

    def start(self):
        self.starts += 1
        self.state = "queued"


class Cube:
    def __init__(self, conn):
        self.conn = conn

    def create_job(self, title, **_):
        self.conn.create_calls += 1
        error = self.conn.create_errors.pop(self.conn.create_calls, None)
        if error is not None:
            raise error
        self.conn.counter += 1
        jid = f"new{self.conn.counter}"
        job = self.conn.jobs[jid] = Job(self.conn, jid)
        return job


class Conn:
    def __init__(self, **jobs):
        self.counter = 0
        self.create_calls = 0
        self.create_errors: dict[int, Exception] = {}
        self.jobs: dict[str, Job] = {}
        for jid, status in jobs.items():
            self.jobs[jid] = Job(self, jid, status)

    def datacube_from_process(self, *args, **kwargs):
        return Cube(self)

    def job(self, job_id):
        return self.jobs[job_id]

    @property
    def total_starts(self):
        return sum(j.starts for j in self.jobs.values())


def pairs(n, start=1):
    return [[f"2026-01-{i:02d}", f"2026-01-{i + 1:02d}"] for i in range(start, start + n)]


def entry(jid, job_pairs, started=True, **extra):
    return {
        "job_id": jid,
        "pairs": job_pairs,
        "pairs_count": len(job_pairs),
        "title": jid,
        "started": started,
        **extra,
    }


def write(tmp_path, entries, request_pairs=None, name="jobs.json"):
    if request_pairs is None:
        request_pairs = [p for e in entries for p in e["pairs"]]
    request = {
        "track": 1,
        "direction": "ascending",
        "burst_id": 1,
        "sub_swath": "IW2",
        "pairs": request_pairs,
    }
    path = tmp_path / name
    oc.save_manifest(path, entries, request)
    return path


# --- resume / retry refuse options they would silently ignore --------------------


@pytest.mark.parametrize("mode", ["resume", "retry"])
@pytest.mark.parametrize(
    "options",
    [
        {"dry_run": True},
        {"max_credits": 1.0},
        {"overwrite": True},
        {"credits_per_pair": 100.0},
        {"connections": 5},
        {"max_temporal_baseline": 48},
        {"bridge": False},
        {"start": "2026-01-01"},
        {"bbox": (1, 2, 3, 4)},
        {"burst_id": 7},
        {"polarisation": "VH"},
    ],
)
def test_api_resume_retry_reject_ignored_options(tmp_path, mode, options):
    path = write(tmp_path, [entry("a", pairs(2), started=False)], pairs(4))
    before = path.read_text(encoding="utf-8")
    conn = Conn(a="error" if mode == "retry" else "created")
    with pytest.raises(skyinsar.UsageError) as exc:
        skyinsar.submit(manifest=path, connection=conn, **{mode: True}, **options)
    assert exc.value.code == "INPUT-CONFLICT"
    assert conn.create_calls == 0 and conn.total_starts == 0
    assert path.read_text(encoding="utf-8") == before


def test_api_retry_rejects_max_pairs_per_job(tmp_path):
    path = write(tmp_path, [entry("a", pairs(4))])
    conn = Conn(a="error")
    with pytest.raises(skyinsar.UsageError, match="max.pairs.per.job"):
        skyinsar.submit(manifest=path, retry=True, max_pairs_per_job=1, connection=conn)
    assert conn.create_calls == 0


@pytest.mark.parametrize("mode", ["--resume", "--retry"])
@pytest.mark.parametrize(
    "flags",
    [
        ["--dry-run"],
        ["--max-credits", "1"],
        ["--overwrite"],
        ["--connections", "5"],
        ["--rlooks", "8"],
        ["--no-bridge"],
        ["--burst-id", "3"],
    ],
)
def test_cli_resume_retry_reject_ignored_options(tmp_path, monkeypatch, capsys, mode, flags):
    path = write(tmp_path, [entry("a", pairs(2), started=False)], pairs(4))

    def no_login(*args, **kwargs):
        raise AssertionError("logged in")

    monkeypatch.setattr(oc, "connect_and_auth", no_login)
    with pytest.raises(SystemExit) as exc:
        main(["submit", mode, str(path), *flags])
    assert exc.value.code == 2
    assert "INPUT-CONFLICT" in capsys.readouterr().err


def test_cli_resume_keeps_its_own_options(tmp_path, monkeypatch):
    path = write(tmp_path, [entry("a", pairs(2), started=False)], pairs(4))
    conn = Conn(a="created")
    monkeypatch.setattr(oc, "connect_and_auth", lambda *a, **k: conn)
    main([
        "submit", "--resume", "-m", str(path), "--start-delay", "0", "--auth-timeout", "5",
        "--max-pairs-per-job", "1", "--yes", "--json",
    ])
    assert conn.create_calls == 2 and conn.total_starts == 3


# --- a partly failed retry never submits the same pairs twice --------------------


def _active_pairs(path):
    return [
        tuple(p) for e in oc.active_jobs(oc.load_manifest(path)) for p in e["pairs"]
    ]


def _partly_failed_retry(tmp_path):
    """One failed job of 8 pairs; the second replacement cannot be created."""
    path = write(tmp_path, [entry("old", pairs(8))])
    conn = Conn(old="error")
    conn.create_errors[2] = RuntimeError("out of credits")
    with pytest.raises(RuntimeError):
        oc.retry_failed_jobs(conn, path, start_delay=0.0)
    return path, conn


def test_second_retry_submits_only_the_uncovered_pairs(tmp_path):
    path, conn = _partly_failed_retry(tmp_path)
    res = oc.retry_failed_jobs(conn, path, start_delay=0.0)
    active = _active_pairs(path)
    assert len(active) == len(set(active)) == 8
    doc = oc.load_manifest(path)
    old = doc["jobs"][0]
    assert old["superseded_by"] == ["new1", *res["new_jobs"]]
    assert sum(e["pairs_count"] for e in doc["jobs"][2:]) == 4


def test_second_retry_with_failed_replacement(tmp_path):
    path, conn = _partly_failed_retry(tmp_path)
    conn.jobs["new1"].state = "error"
    oc.retry_failed_jobs(conn, path, start_delay=0.0)
    active = _active_pairs(path)
    assert len(active) == len(set(active)) == 8


def test_overlapping_failed_entries_are_not_both_dropped(tmp_path):
    path = write(tmp_path, [entry("a", pairs(2)), entry("b", pairs(2))], pairs(2))
    conn = Conn(a="error", b="error")
    oc.retry_failed_jobs(conn, path, start_delay=0.0)
    active = _active_pairs(path)
    assert sorted(active) == [tuple(p) for p in pairs(2)]


def test_second_automatic_run_submits_only_the_uncovered_pairs(tmp_path):
    path = write(tmp_path, [entry("old", pairs(8))])
    conn = Conn(old="error")
    conn.create_errors[2] = RuntimeError("connection dropped")
    notes: list[str] = []

    def run():
        return oc.wait_and_retry_jobs(
            conn, path, start_delay=0.0, sleep=_finish(conn), notify=notes.append
        )

    first = run()
    # the replacement that did start is waited for in the same run
    assert first["statuses"] == {"old": "error", "new1": "finished"}
    assert any("could not be submitted" in n for n in notes)
    notes.clear()
    run()
    active = _active_pairs(path)
    assert len(active) == len(set(active)) == 8
    assert "4 pairs" in notes[0]


def _finish(conn):
    """A ``sleep`` that lets every queued job finish."""

    def sleep(_):
        for job in conn.jobs.values():
            if job.state == "queued":
                job.state = "finished"

    return sleep


# --- jobs canceled on purpose are not re-submitted by download --wait ------------


def test_canceled_job_without_known_cause_is_not_retried(tmp_path):
    path = write(tmp_path, [entry("a", pairs(4))])
    conn = Conn(a="canceled")
    notes: list[str] = []
    res = oc.wait_and_retry_jobs(
        conn, path, start_delay=0.0, sleep=_finish(conn), notify=notes.append
    )
    assert conn.create_calls == 0 and res["retries"] == []
    assert res["statuses"] == {"a": "canceled"}
    assert len(notes) == 1 and "canceled" in notes[0] and "submit --retry" in notes[0]


def test_canceled_job_with_unrecognised_error_is_not_retried(tmp_path):
    path = write(tmp_path, [entry("a", pairs(4))])
    conn = Conn(a="canceled")
    conn.jobs["a"].log_entries = [{"level": "error", "message": "something odd"}]
    oc.wait_and_retry_jobs(
        conn, path, start_delay=0.0, sleep=_finish(conn), notify=lambda _: None
    )
    assert conn.create_calls == 0


def test_job_canceled_by_a_backend_timeout_is_retried(tmp_path):
    path = write(tmp_path, [entry("a", pairs(4))])
    conn = Conn(a="canceled")
    conn.jobs["a"].log_entries = [
        {"level": "error", "message": "queued exception, canceling outstanding futures"}
    ]
    res = oc.wait_and_retry_jobs(
        conn, path, start_delay=0.0, sleep=_finish(conn), notify=lambda _: None
    )
    assert len(res["retries"]) == 1


# --- requests network errors ----------------------------------------------------

READ_ERRORS = [
    requests.exceptions.ConnectionError("Connection reset by peer"),
    requests.exceptions.ConnectTimeout("connect timed out"),
    requests.exceptions.ReadTimeout("read timed out"),
    requests.exceptions.ChunkedEncodingError("stream cut"),
    requests.exceptions.ContentDecodingError("bad gzip"),
    requests.exceptions.RetryError("too many 503 error responses"),
]


def _raising(errors, result="ok"):
    calls = []

    def func():
        calls.append(1)
        if errors:
            raise errors.pop(0)
        return result

    return func, calls


@pytest.mark.parametrize("error", READ_ERRORS, ids=lambda e: type(e).__name__)
def test_reads_retry_requests_errors(error):
    func, calls = _raising([error])
    assert oc.with_retry(func, sleep=lambda _: None) == "ok"
    assert len(calls) == 2


def test_wait_survives_a_connection_error():
    conn = Conn(a="finished")
    errors = [requests.exceptions.ConnectionError("reset")] * 7
    real = conn.jobs["a"].status

    def status():
        if errors:
            raise errors.pop()
        return real()

    conn.jobs["a"].status = status
    assert oc.wait_for_jobs(conn, ["a"], sleep=lambda _: None) == {"a": "finished"}


def test_wait_survives_an_exhausted_http_retry_of_the_job_listing():
    conn = Conn(a="finished")
    errors = [requests.exceptions.RetryError("too many 503 error responses")] * 7

    def list_jobs(limit=None):
        if errors:
            raise errors.pop()
        return [{"id": "a", "status": "finished"}]

    conn.list_jobs = list_jobs
    assert oc.wait_for_jobs(conn, ["a"], sleep=lambda _: None) == {"a": "finished"}
    assert not errors


@pytest.mark.parametrize(
    "error",
    [requests.exceptions.ReadTimeout("t"), requests.exceptions.ConnectionError("reset"),
     ConnectionResetError("reset")],
    ids=lambda e: type(e).__name__,
)
def test_create_job_is_not_repeated_after_an_ambiguous_error(tmp_path, error):
    conn = Conn()
    conn.create_errors[1] = error
    with pytest.raises(type(error)):
        oc.submit_job_groups(
            conn, [pairs(2)], manifest_path=tmp_path / "jobs.json",
            request={"track": 1, "burst_id": 1, "sub_swath": "IW2"}, sleep=lambda _: None,
        )
    assert conn.create_calls == 1


def test_create_job_is_repeated_after_a_connect_timeout(tmp_path):
    conn = Conn()
    conn.create_errors[1] = requests.exceptions.ConnectTimeout("t")
    oc.submit_job_groups(
        conn, [pairs(2)], manifest_path=tmp_path / "jobs.json",
        request={"track": 1, "burst_id": 1, "sub_swath": "IW2"}, sleep=lambda _: None,
    )
    assert conn.create_calls == 2 and conn.total_starts == 1


@pytest.mark.parametrize(
    ("status_after_error", "starts"), [("queued", 1), ("running", 1), ("created", 2)]
)
def test_start_is_repeated_only_while_the_job_is_still_created(
    tmp_path, status_after_error, starts
):
    conn = Conn()
    calls = []

    def flaky_start(job):
        calls.append(1)
        if len(calls) == 1:
            job.state = status_after_error
            raise requests.exceptions.ReadTimeout("t")
        job.state = "queued"

    original = Job.start
    Job.start = flaky_start
    try:
        records = oc.submit_job_groups(
            conn, [pairs(2)], manifest_path=tmp_path / "jobs.json",
            request={"track": 1, "burst_id": 1, "sub_swath": "IW2"}, sleep=lambda _: None,
        )
    finally:
        Job.start = original
    assert len(calls) == starts and records[0]["started"] is True


# --- resume reads the status before starting ------------------------------------


@pytest.mark.parametrize("status", ["queued", "running", "finished"])
def test_resume_does_not_start_an_accepted_job_again(tmp_path, status):
    path = write(tmp_path, [entry("a", pairs(2), started=False)], pairs(4))
    conn = Conn(a=status)
    res = oc.resume_jobs(conn, path, start_delay=0.0)
    assert conn.jobs["a"].starts == 0
    assert res["started_existing"] == [] and res["already_started"] == ["a"]
    assert len(res["created_new"]) == 1
    assert oc.load_manifest(path)["jobs"][0]["started"] is True


@pytest.mark.parametrize("status", ["error", "canceled"])
def test_resume_leaves_failed_jobs_to_retry(tmp_path, capsys, monkeypatch, status):
    path = write(tmp_path, [entry("a", pairs(2), started=False)])
    conn = Conn(a=status)
    monkeypatch.setattr(oc, "connect_and_auth", lambda *a, **k: conn)
    main(["submit", "--resume", str(path)])
    assert conn.total_starts == 0 and conn.create_calls == 0
    out = capsys.readouterr()
    assert "0 started, 0 created" in out.out and "--retry" in out.err


def test_resume_stops_when_the_status_cannot_be_read(tmp_path):
    path = write(tmp_path, [entry("a", pairs(2), started=False)], pairs(4))
    conn = Conn(a="created")

    def status():
        raise RuntimeError("lookup failed")

    conn.jobs["a"].status = status
    with pytest.raises(RuntimeError, match="lookup failed"):
        oc.resume_jobs(conn, path, start_delay=0.0)
    assert conn.total_starts == 0 and conn.create_calls == 0


# --- --overwrite keeps a copy of the job ids ------------------------------------


def _fresh(path, **kw):
    records = [
        {
            "BeginningDateTime": f"{d}T15:35:21.0Z",
            "RelativeOrbitNumber": 1,
            "BurstId": 1,
            "SwathIdentifier": "IW2",
            "PlatformSerialIdentifier": "A",
            "OrbitDirection": "ASCENDING",
        }
        for d in ("2026-01-01", "2026-01-13", "2026-01-25")
    ]
    kwargs = {
        "manifest": path, "start": "2026-01-01", "end": "2026-02-01",
        "bbox": (10.0, 44.0, 10.1, 44.1), "track": 1, "burst_id": 1, "sub_swath": "IW2",
        "records": records, "overwrite": True, "start_delay": 0.0,
    }
    return skyinsar.submit(**{**kwargs, **kw})


def _backups(tmp_path):
    return sorted(tmp_path.glob("jobs.json.bak-*"))


@pytest.mark.parametrize("dry_run", [True, False])
def test_overwrite_backs_up_a_manifest_with_jobs(tmp_path, caplog, dry_run):
    caplog.set_level(logging.WARNING, logger="skyinsar")  # CLI tests change the level
    path = write(tmp_path, [entry("running-1", pairs(2))])
    old = path.read_bytes()
    _fresh(path, dry_run=dry_run, connection=Conn())
    _fresh(path, dry_run=True)
    backups = _backups(tmp_path)
    assert backups and backups[0].read_bytes() == old
    assert "1 job" in caplog.text and str(backups[0]) in caplog.text
    assert list(tmp_path.glob("jobs*.json")) == [path]


def test_overwrite_backs_up_an_unreadable_manifest(tmp_path):
    path = tmp_path / "jobs.json"
    path.write_text("{broken", encoding="utf-8")
    _fresh(path, dry_run=True)
    assert [b.read_text(encoding="utf-8") for b in _backups(tmp_path)] == ["{broken"]


def test_overwrite_without_jobs_or_over_budget_makes_no_backup(tmp_path):
    path = write(tmp_path, [])
    _fresh(path, dry_run=True)
    assert _backups(tmp_path) == []
    path = write(tmp_path, [entry("running-1", pairs(2))])
    with pytest.raises(skyinsar.UsageError):
        _fresh(path, max_credits=0.001, connection=Conn())
    assert _backups(tmp_path) == []


# --- waiting on jobs that were never started ------------------------------------


def _bounded():
    """A ``sleep`` that fails instead of letting a wait run for ever."""
    calls = []

    def sleep(_):
        calls.append(1)
        assert len(calls) < 20, "still waiting"

    return sleep


def test_wait_does_not_hang_on_an_unstarted_job(tmp_path, capsys, monkeypatch):
    path = write(tmp_path, [entry("a", pairs(2), started=False)])
    conn = Conn(a="created")
    notes: list[str] = []
    res = oc.wait_and_retry_jobs(conn, path, sleep=_bounded(), notify=notes.append)
    assert res["statuses"] == {"a": "created"} and conn.total_starts == 0
    assert len(notes) == 1 and f"skyinsar submit --resume {path}" in notes[0]


@pytest.mark.parametrize("command", [["status"], ["download", "-o", "raw"]])
def test_cli_wait_with_unstarted_job_exits_pending(tmp_path, monkeypatch, capsys, command):
    monkeypatch.chdir(tmp_path)
    path = write(tmp_path, [entry("a", pairs(2), started=False)])
    conn = Conn(a="created")
    monkeypatch.setattr(oc, "connect_and_auth", lambda *a, **k: conn)
    monkeypatch.setattr(oc.time, "sleep", _bounded())
    with pytest.raises(SystemExit) as exc:
        main([command[0], str(path), *command[1:], "--wait"])
    assert exc.value.code == 4 and conn.total_starts == 0
    assert "submit --resume" in capsys.readouterr().err


@pytest.mark.parametrize(("started", "status"), [(True, "created"), (False, "queued")])
def test_wait_still_waits_for_jobs_started_here_or_elsewhere(tmp_path, started, status):
    path = write(tmp_path, [entry("a", pairs(2), started=started)])
    conn = Conn(a=status)

    def sleep(_):
        conn.jobs["a"].state = "finished"

    res = oc.wait_and_retry_jobs(conn, path, sleep=sleep, notify=lambda _: None)
    assert res["statuses"] == {"a": "finished"}


# --- status --wait shows progress ------------------------------------------------


@pytest.mark.parametrize(("flags", "shown"), [([], True), (["--quiet"], False)])
def test_status_wait_prints_progress_on_stderr(tmp_path, monkeypatch, capsys, flags, shown):
    path = write(tmp_path, [entry("a", pairs(2))])
    conn = Conn(a="running")
    monkeypatch.setattr(oc, "connect_and_auth", lambda *a, **k: conn)
    monkeypatch.setattr(oc.time, "sleep", _to_finished(conn))
    main(["status", str(path), "--wait", *flags])
    out = capsys.readouterr()
    assert ("1 running (of 1) - waiting" in out.err) is shown
    assert "waiting" not in out.out


def _to_finished(conn):
    def sleep(_):
        for job in conn.jobs.values():
            job.state = "finished"

    return sleep


def test_partly_failed_automatic_retry_counts_against_the_credit_cap(tmp_path):
    """The replacements that did start use up the cap for the next failed job."""
    entries = [
        entry("ok", pairs(12), costs=12.0),
        entry("a", pairs(4, start=13)),
        entry("b", pairs(4, start=17)),
    ]
    path = write(tmp_path, entries)  # 20 pairs at 1 credit: the cap is 5 credits
    conn = Conn(ok="finished", a="error", b="error")
    conn.create_errors[2] = RuntimeError("connection dropped")
    notes: list[str] = []
    res = oc.wait_and_retry_jobs(
        conn, path, start_delay=0.0, sleep=_finish(conn), notify=notes.append
    )
    assert conn.create_calls == 2 and conn.total_starts == 1
    assert res["statuses"]["b"] == "error"
    assert any("Job b" in n and "exceeds 25%" in n for n in notes)
