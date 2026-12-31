# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""The backend's limit of jobs at the same time (all backends are fakes, nothing sleeps)."""

from __future__ import annotations

import json
import logging
import os
import shlex
from datetime import date, timedelta

import pytest
import requests
from openeo.rest import OpenEoApiError

import skyinsar
from skyinsar import api
from skyinsar import openeo_client as oc
from skyinsar.cli import main
from skyinsar.errors import classify_network_error, is_job_limit, job_limit_value

MESSAGE = "Job was not started because concurrent job limit ({}) is reached."


def api_error(status, code, message, ref="r-1"):
    return OpenEoApiError(http_status_code=status, code=code, message=message, id=ref)


def refusal(limit=2, message=None):
    text = MESSAGE.format(limit) if message is None else message
    return api_error(400, "ConcurrentJobLimit", text, "r-2601-400")


class Job:
    def __init__(self, server, job_id, title="", status="created"):
        self.server, self.job_id, self.title, self.state = server, job_id, title, status
        self.tries = self.accepted = 0

    def status(self):
        if self.server.status_errors:
            raise self.server.status_errors.pop(0)
        return self.state

    def describe(self):
        return {}

    def logs(self):
        return []

    def start(self):
        self.tries += 1
        assert self.state == "created", f"{self.job_id} started while {self.state}"
        if self.server.start_errors:
            raise self.server.start_errors.pop(0)
        if self.server.in_use() >= self.server.places:
            raise refusal(self.server.places)
        self.accepted += 1
        self.state = "queued"


class Cube:
    def __init__(self, server, params):
        self.server, self.params = server, params

    def create_job(self, title, **_):
        jid = f"j{len(self.server.jobs) + 1}"
        job = self.server.jobs[jid] = Job(self.server, jid, title)
        job.pairs = self.params["InSAR_pairs"]
        return job


class Server:
    """``places`` jobs may be queued or running; ``others`` are jobs of other work."""

    def __init__(self, places=2, others=0):
        self.places, self.others = places, others
        self.jobs: dict[str, Job] = {}
        self.start_errors: list[Exception] = []
        self.status_errors: list[Exception] = []
        self.listings = 0

    def datacube_from_process(self, _process, namespace=None, **params):
        return Cube(self, params)

    def job(self, job_id):
        return self.jobs[job_id]

    def in_use(self):
        return self.others + sum(j.state in ("queued", "running") for j in self.jobs.values())

    def list_jobs(self, limit=None):
        self.listings += 1
        rows = [{"id": j.job_id, "status": j.state} for j in self.jobs.values()]
        return rows + [{"id": f"other{i}", "status": "running"} for i in range(self.others)]

    def finish_one(self):
        for job in self.jobs.values():
            if job.state == "queued":
                job.state = "finished"
                return
        self.others = max(0, self.others - 1)


@pytest.fixture(autouse=True)
def _in_tmp(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def sleeps(monkeypatch):
    """Record every pause; ``sleeps.during`` runs inside each wait for a free place."""

    class Sleeps(list):
        during = None

        def __call__(self, seconds):
            self.append(seconds)
            assert len(self) < 500, "endless wait"
            if seconds == oc.SLOT_POLL_SECONDS and self.during:
                self.during()

    fake = Sleeps()
    monkeypatch.setattr(oc.time, "sleep", fake)
    return fake


def days(n, step=12):
    return [(date(2026, 1, 1) + timedelta(days=step * i)).isoformat() for i in range(n)]


def records(n=7, directions=(("ASCENDING", 1, 10),)):
    ring = [[29, 39], [31, 39], [31, 41], [29, 41], [29, 39]]
    return [
        {
            "RelativeOrbitNumber": track,
            "BurstId": burst,
            "SwathIdentifier": "IW2",
            "PlatformSerialIdentifier": "A",
            "OrbitDirection": direction,
            "BeginningDateTime": f"{d}T03:00:00Z",
            "GeoFootprint": {"type": "Polygon", "coordinates": [ring]},
        }
        for direction, track, burst in directions
        for d in days(n)
    ]


def submit(conn, path="jobs.json", n=7, **kwargs):
    """Six consecutive pairs, one job each."""
    args = dict(
        manifest=path, start="2026-01-01", end="2026-06-30", bbox=(29.9, 39.9, 30.1, 40.1),
        track=1, burst_id=10, sub_swath="IW2", connections=1, max_pairs_per_job=1,
        start_delay=0, connection=conn, records=records(n), bridge=False,
    )
    return api.submit(**{**args, **kwargs})


def resume(conn, path="jobs.json", **kwargs):
    return api.submit(manifest=path, resume=True, start_delay=0, connection=conn, **kwargs)


def doc(path="jobs.json"):
    return json.loads(open(path, encoding="utf-8").read())


def assert_complete(conn, path="jobs.json"):
    manifest = doc(path)
    jobs = oc.active_jobs(manifest)
    held = sorted(tuple(p) for j in jobs for p in j["pairs"])
    assert held == sorted(tuple(p) for p in manifest["request"]["pairs"])
    assert all(j["started"] for j in jobs)
    assert all(conn.jobs[j["job_id"]].accepted == 1 for j in jobs)
    assert set(conn.jobs) == {j["job_id"] for j in manifest["jobs"]}


# --- detection -----------------------------------------------------------------


def test_refusal_is_recognised():
    exc = refusal(30)
    assert is_job_limit(exc) and job_limit_value(exc) == 30
    assert classify_network_error(exc).code == "SUBMIT-JOB-LIMIT"
    assert "ConcurrentJobLimit" in classify_network_error(exc).message


@pytest.mark.parametrize(
    "message, value",
    [
        ("concurrent job limit of 7 is reached", 7),
        ("concurrent job limit: 12", 12),
        ("Too many jobs.", None),
        ("concurrent job limit (0) is reached", None),
    ],
)
def test_limit_number(message, value):
    exc = refusal(message=message)
    assert is_job_limit(exc) and job_limit_value(exc) == value


def test_status_code_and_ref_are_not_taken_as_the_limit():
    exc = api_error(400, "ConcurrentJobLimit", "ConcurrentJobLimit", "r-400123")
    assert job_limit_value(exc) is None
    other = api_error(400, "ProcessGraphInvalid", "bad graph")
    assert not is_job_limit(other)
    assert classify_network_error(other).code == "NET-UNREACHABLE"


# --- default: stop ---------------------------------------------------------------


def test_stop_then_resume(sleeps, capsys):
    conn = Server(places=2)
    with pytest.raises(skyinsar.SkyInsarError) as info:
        submit(conn)
    err = info.value
    assert (err.code, err.exit_code) == ("SUBMIT-JOB-LIMIT", 1)
    assert "ConcurrentJobLimit" in err.message
    assert "2 job(s) started, 1 created but not started, 3 pair(s) without" in err.message
    assert "skyinsar submit --resume jobs.json" in err.hint and "--wait-for-slot" in err.hint
    assert [j["started"] for j in doc()["jobs"]] == [True, True, False]
    assert doc()["request"]["job_limit"]["max_concurrent"] == 2
    assert oc.SLOT_POLL_SECONDS not in sleeps

    conn.places = 100
    resume(conn)
    assert_complete(conn)


def test_shown_command_quotes_the_path(sleeps, tmp_path):
    folder = tmp_path / "my jobs"
    folder.mkdir()
    path = folder / "jobs.json"
    with pytest.raises(skyinsar.SkyInsarError) as info:
        submit(Server(places=1), path=path)
    command = info.value.hint.split("`")[1]
    assert (f'"{path}"' if os.name == "nt" else shlex.quote(str(path))) in command


def test_recording_the_limit_never_hides_the_refusal(sleeps):
    conn = Server(places=0)
    conn.jobs["j1"] = Job(conn, "j1")
    entry = {"job_id": "j1", "pairs": [["2026-01-01", "2026-01-13"]], "started": False}
    oc.save_manifest("jobs.json", [entry], None)
    with pytest.raises(OpenEoApiError, match="ConcurrentJobLimit"):
        oc.resume_jobs(conn, "jobs.json")


@pytest.mark.skipif(os.name == "nt", reason="Windows keeps the working directory in use")
def test_resume_without_a_working_directory(sleeps, tmp_path, monkeypatch):
    conn = Server(places=1)
    with pytest.raises(skyinsar.SkyInsarError):
        submit(conn)
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    conn.places = 100
    resume(conn, tmp_path / "jobs.json")
    monkeypatch.chdir(tmp_path)
    assert_complete(conn)


def test_cli_stop_exit_code_and_text(sleeps, capsys, monkeypatch):
    conn = Server(places=1)
    with pytest.raises(skyinsar.SkyInsarError):
        submit(conn)
    monkeypatch.setattr(api, "connect", lambda **_: conn)
    with pytest.raises(SystemExit) as exit_info:
        main(["submit", "--resume", "jobs.json", "--start-delay", "0"])
    assert exit_info.value.code == 1
    err = capsys.readouterr().err
    assert "Error [SUBMIT-JOB-LIMIT]" in err and "ConcurrentJobLimit" in err


# --- waiting mode ------------------------------------------------------------------


def test_wait_sends_every_job_once(sleeps, caplog):
    conn = Server(places=2)
    peak = []

    def free():
        peak.append(conn.in_use())
        conn.finish_one()

    sleeps.during = free
    with caplog.at_level(logging.INFO, logger="skyinsar"):
        submit(conn, wait_for_slot=True)
    assert_complete(conn)
    assert max(peak) == 2 and conn.in_use() <= 2
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    waiting = [w for w in warnings if "waiting to start" in w]
    assert len(waiting) == 4  # one per waiting job
    assert "Ctrl+C is safe" in waiting[0] and "--resume jobs.json" in waiting[0]


def test_many_rounds_do_not_use_up_the_retries(sleeps):
    conn = Server(places=1, others=1)

    def free():
        if sleeps.count(oc.SLOT_POLL_SECONDS) > 12:
            conn.finish_one()

    sleeps.during = free
    submit(conn, wait_for_slot=True, n=3)
    assert_complete(conn)


def test_job_started_elsewhere_during_the_wait(sleeps):
    conn = Server(places=1, others=1)

    def free():
        conn.jobs["j1"].state = "running"
        conn.jobs["j1"].accepted += 1
        conn.others, conn.places = 0, 100

    sleeps.during = free
    submit(conn, wait_for_slot=True, n=3)
    assert_complete(conn)
    assert conn.jobs["j1"].tries == 1


def test_job_canceled_during_the_wait(sleeps):
    conn = Server(places=1, others=1)
    sleeps.during = lambda: setattr(conn.jobs["j1"], "state", "canceled")
    with pytest.raises(skyinsar.SkyInsarError) as info:
        submit(conn, wait_for_slot=True, n=3)
    assert info.value.code == "JOB-FAILED" and "j1 is canceled" in info.value.message
    assert "--resume" in info.value.hint and "--retry" in info.value.hint
    assert conn.jobs["j1"].tries == 1 and len(conn.jobs) == 1


def test_one_warning_per_job_over_many_rounds(sleeps, caplog):
    conn = Server(places=1, others=1)

    def free():
        if sleeps.count(oc.SLOT_POLL_SECONDS) % 4 == 0:
            conn.finish_one()

    sleeps.during = free
    submit(conn, wait_for_slot=True, n=3)
    assert_complete(conn)
    messages = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len([m for m in messages if "waiting to start" in m]) == 2
    assert sleeps.count(oc.SLOT_POLL_SECONDS) == 8


def test_status_unreadable_during_the_wait(sleeps):
    conn = Server(places=1, others=1)
    sleeps.during = lambda: conn.status_errors.extend([api_error(503, "Internal", "x")] * 6)
    with pytest.raises(skyinsar.SkyInsarError) as info:
        submit(conn, wait_for_slot=True, n=3)
    assert info.value.code == "SUBMIT-JOB-LIMIT"
    assert "--resume jobs.json" in info.value.hint and "--wait-for-slot" not in info.value.hint


def test_pairs_submitted_from_another_computer_are_left_out(sleeps):
    """The lock does not reach there; the shared manifest shows its job after the wait."""
    conn = Server(places=1, others=1)

    def elsewhere():
        manifest = doc()
        if len(manifest["jobs"]) == 1:
            pair = manifest["request"]["pairs"][1]
            job = Cube(conn, {"InSAR_pairs": [pair]}).create_job("elsewhere")
            job.state, job.accepted = "queued", 1
            manifest["jobs"].append({"job_id": job.job_id, "pairs": [pair], "started": True})
            oc.save_manifest("jobs.json", manifest["jobs"], manifest["request"])
        conn.places = 100

    sleeps.during = elsewhere
    submit(conn, wait_for_slot=True, n=4)
    assert_complete(conn)
    assert len(conn.jobs) == 3


def test_503_during_the_wait(sleeps):
    conn = Server(places=1, others=1)

    def free():
        if sleeps.count(oc.SLOT_POLL_SECONDS) == 1:
            conn.start_errors.append(api_error(503, "Internal", "unavailable"))
            conn.status_errors.append(requests.exceptions.ConnectionError("down"))
        conn.finish_one()

    sleeps.during = free
    submit(conn, wait_for_slot=True, n=3)
    assert_complete(conn)


def test_ctrl_c_during_the_wait_then_resume(sleeps):
    conn = Server(places=2)

    def stop():
        raise KeyboardInterrupt

    sleeps.during = stop
    with pytest.raises(KeyboardInterrupt):
        submit(conn, wait_for_slot=True)
    assert [j["started"] for j in doc()["jobs"]] == [True, True, False]
    conn.places = 100
    sleeps.during = None
    resume(conn)  # the lock of the interrupted run is free again
    assert_complete(conn)


def test_resume_can_wait(sleeps):
    conn = Server(places=2)
    with pytest.raises(skyinsar.SkyInsarError):
        submit(conn)
    sleeps.during = conn.finish_one
    resume(conn, wait_for_slot=True)
    assert_complete(conn)


def test_costs_written_by_another_process_survive(sleeps):
    conn = Server(places=2)
    extra = {"job_id": "elsewhere", "pairs": [], "title": "x", "started": True}

    def status_in_another_shell():
        if sleeps.count(oc.SLOT_POLL_SECONDS) == 1:
            manifest = doc()
            manifest["jobs"][0].update(costs=7.5, usage={"cpu": 1}, usage_read_at="t")
            manifest["jobs"].append(extra)
            with open("jobs.json", "w", encoding="utf-8") as f:
                json.dump(manifest, f)
        conn.finish_one()

    sleeps.during = status_in_another_shell
    submit(conn, wait_for_slot=True)
    jobs = doc()["jobs"]
    assert jobs[0]["costs"] == 7.5 and jobs[0]["usage_read_at"] == "t"
    assert [j["job_id"] for j in jobs].count("elsewhere") == 1
    assert len(jobs) == 7 and all(j["started"] for j in jobs)


def test_overwrite_does_not_merge_the_old_file(sleeps):
    old = {"job_id": "old", "pairs": [], "title": "old", "started": True, "costs": 1.0}
    oc.save_manifest("jobs.json", [old], {"pairs": []})
    conn = Server(places=2)
    sleeps.during = conn.finish_one
    submit(conn, wait_for_slot=True, overwrite=True)
    assert "old" not in {j["job_id"] for j in doc()["jobs"]}
    assert_complete(conn)


# --- retry ---------------------------------------------------------------------------


def failed_manifest(conn, pairs_per_job=6, n_jobs=2):
    dates = days(pairs_per_job * n_jobs + 1)
    pairs = [[a, b] for a, b in zip(dates, dates[1:], strict=False)]
    entries = []
    for i in range(n_jobs):
        jid = f"j{i + 1}"
        conn.jobs[jid] = Job(conn, jid, status="error")
        chunk = pairs[i * pairs_per_job : (i + 1) * pairs_per_job]
        entries.append({"job_id": jid, "pairs": chunk, "title": jid, "started": True})
    request = {"track": 1, "burst_id": 10, "sub_swath": "IW2", "pairs": pairs}
    oc.save_manifest("jobs.json", entries, request)


def retry(conn, **kwargs):
    return api.submit(
        manifest="jobs.json", retry=True, start_delay=0, connection=conn, **kwargs
    )


def test_retry_stopped_half_way_then_resume_and_retry(sleeps):
    conn = Server(places=1)
    failed_manifest(conn)
    with pytest.raises(skyinsar.SkyInsarError) as info:
        retry(conn)
    assert info.value.code == "SUBMIT-JOB-LIMIT"
    assert info.value.hint.index("--resume jobs.json") < info.value.hint.index("--retry")
    assert "started 1 replacement job(s) and created 1 that could not" in info.value.message
    assert doc()["request"]["job_limit"]["max_concurrent"] == 1
    conn.places = 100
    resume(conn)
    retry(conn)
    manifest = doc()
    active = oc.active_jobs(manifest)
    held = sorted(tuple(p) for j in active for p in j["pairs"])
    assert held == sorted(tuple(p) for p in manifest["request"]["pairs"])
    assert all(conn.jobs[j["job_id"]].accepted == 1 for j in active)


def test_retry_can_wait(sleeps):
    conn = Server(places=1)
    failed_manifest(conn)
    sleeps.during = conn.finish_one
    retry(conn, wait_for_slot=True)
    manifest = doc()
    active = oc.active_jobs(manifest)
    held = sorted(tuple(p) for j in active for p in j["pairs"])
    assert held == sorted(tuple(p) for p in manifest["request"]["pairs"])
    assert len(manifest["jobs"]) == len({j["job_id"] for j in manifest["jobs"]})
    assert all(j["superseded_by"] for j in manifest["jobs"][:2])
    assert manifest["request"]["job_limit"]["max_concurrent"] == 1


# --- learned limit and the warning -----------------------------------------------------


def learned(path, limit, seen="2026-05-01T10:00:00+00:00"):
    oc.save_manifest(path, [], {"job_limit": {"max_concurrent": limit, "seen": seen}})


def test_newest_record_wins_and_bad_ones_are_ignored(tmp_path):
    learned("jobs_a.json", 5)
    learned("jobs_b.json", 9, "2026-06-01T10:00:00+00:00")
    learned("jobs_c.json", "many", "2026-07-01T10:00:00+00:00")
    learned("jobs_d.json", 3, "yesterday")
    (tmp_path / "jobs_e.json").write_text("not json", encoding="utf-8")
    (tmp_path / "jobs_f.json").write_text('{"request": 3, "jobs": []}', encoding="utf-8")
    assert api._known_job_limit("jobs.json")["max_concurrent"] == 9


def limit_warnings(caplog):
    return [r.getMessage() for r in caplog.records if "when it last refused" in r.getMessage()]


def test_record_is_carried_over_and_warned_before_submitting(sleeps, caplog):
    learned("jobs.json", 3)
    conn = Server(places=100, others=2)
    submit(conn, overwrite=True)
    assert doc()["request"]["job_limit"]["max_concurrent"] == 3
    (message,) = limit_warnings(caplog)
    assert "6 job(s) are to be started and 2 are already queued or running" in message
    assert "continued with `skyinsar submit --resume jobs.json`" in message


def test_in_use_jobs_push_over_the_limit(sleeps, caplog):
    learned("jobs_old.json", 7)
    submit(Server(places=100, others=2), wait_for_slot=True)
    assert "wait for free places" in limit_warnings(caplog)[0]


@pytest.mark.parametrize("known, kwargs", [(100, {}), (None, {}), (2, {"no_start": True})])
def test_no_warning(sleeps, caplog, known, kwargs):
    if known:
        learned("jobs_old.json", known)
    conn = Server(places=100)
    submit(conn, **kwargs)
    assert not limit_warnings(caplog)
    assert conn.listings == (1 if known == 100 else 0)


@pytest.mark.parametrize("others, warned", [(1, False), (2, True)])
def test_exactly_full_is_not_too_much(sleeps, caplog, others, warned):
    learned("jobs_old.json", 7)
    submit(Server(places=100, others=others))
    assert bool(limit_warnings(caplog)) is warned


def test_unreadable_job_list_does_not_stop_a_submission(sleeps, caplog, monkeypatch):
    learned("jobs_old.json", 2)
    conn = Server(places=100)
    monkeypatch.setattr(conn, "list_jobs", lambda limit=None: 1 / 0, raising=False)
    submit(conn)
    assert_complete(conn)
    assert "6 job(s) are to be started:" in limit_warnings(caplog)[0]


@pytest.mark.parametrize("name", ["run/jobs.json", "run/jobs_other.json", "run/my_asc.json"])
def test_record_is_found_next_to_the_manifest(tmp_path, name):
    (tmp_path / "run").mkdir()
    learned(name, 4)
    base = "run/my.json" if "my" in name else "run/jobs.json"
    assert api._known_job_limit(base)["max_concurrent"] == 4


def test_dry_run_warns_without_login(caplog, monkeypatch):
    learned("jobs_old.json", 2)
    monkeypatch.setattr(api, "connect", lambda **_: pytest.fail("login"))
    submit(None, dry_run=True)
    assert "submitting would" in limit_warnings(caplog)[0]


def test_resume_warns(sleeps, caplog):
    conn = Server(places=2)
    with pytest.raises(skyinsar.SkyInsarError):
        submit(conn)
    caplog.clear()
    conn.places = 100
    resume(conn)
    assert "4 job(s) are to be started and 2 are already" in limit_warnings(caplog)[0]


# --- lock ------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["submit", "resume", "retry"])
def test_busy_manifest_creates_nothing(mode, monkeypatch):
    conn = Server()
    if mode != "submit":
        failed_manifest(conn)
    before = set(conn.jobs)
    monkeypatch.setattr(api, "connect", lambda **_: pytest.fail("login"))
    run = {"submit": submit, "resume": resume, "retry": retry}[mode]
    with oc.manifest_lock("jobs.json"):
        with pytest.raises(skyinsar.SkyInsarError) as info:
            run(None)
    assert info.value.code == "MANIFEST-BUSY"
    assert set(conn.jobs) == before


def test_dry_run_does_not_overwrite_a_manifest_in_use():
    failed_manifest(Server())
    before = doc()
    with oc.manifest_lock("jobs.json"), pytest.raises(skyinsar.SkyInsarError) as info:
        submit(None, dry_run=True, overwrite=True)
    assert info.value.code == "MANIFEST-BUSY" and doc() == before


def test_lock_does_not_depend_on_the_environment(monkeypatch, tmp_path):
    monkeypatch.undo()
    first = oc._lock_dir()
    for name in ("TMPDIR", "TEMP", "XDG_CACHE_HOME", "SKYINSAR_CACHE_DIR"):
        monkeypatch.setenv(name, str(tmp_path))
    assert oc._lock_dir() == first


def test_lock_that_cannot_be_set_up_is_skipped(monkeypatch, tmp_path):
    (tmp_path / "file").write_text("", encoding="utf-8")
    monkeypatch.setattr(oc, "_lock_dir", lambda: tmp_path / "file" / "locks")
    with oc.manifest_lock("jobs.json"):
        pass


def test_lock_released_after_success_and_error(sleeps):
    conn = Server(places=1)
    with pytest.raises(skyinsar.SkyInsarError):
        submit(conn, n=3)
    with oc.manifest_lock("jobs.json"):
        pass
    conn.places = 100
    resume(conn)
    with oc.manifest_lock("jobs.json"):
        pass


def test_automatic_retry_skips_a_busy_manifest(sleeps):
    conn = Server()
    failed_manifest(conn, n_jobs=1)
    said = []
    with oc.manifest_lock("jobs.json"):
        oc.wait_and_retry_jobs(conn, "jobs.json", notify=said.append)
    assert len(conn.jobs) == 1
    assert any("could not be submitted" in s for s in said)


# --- command line --------------------------------------------------------------------


TWO = (("ASCENDING", 1, 10), ("DESCENDING", 2, 20))

SUGGEST = [
    "submit", "--start", "2026-01-01", "--end", "2026-06-30", "--bbox", "29.9", "39.9",
    "30.1", "40.1", "-m", "jobs.json", "--connections", "1", "--max-pairs-per-job", "1",
    "--start-delay", "0", "--no-bridge",
]


@pytest.fixture
def suggested(monkeypatch):
    conn = Server(places=2)
    monkeypatch.setattr(oc, "query_burst_acquisitions", lambda *a, **k: records(4, TWO))
    monkeypatch.setattr(api, "connect", lambda **_: conn)
    monkeypatch.setattr("skyinsar.cli._stdin_is_tty", lambda: True)
    return conn


def test_suggested_flow_warns_the_total_before_the_question(
    suggested, sleeps, caplog, monkeypatch
):
    learned("jobs_old.json", 4)

    def answer():
        assert len(limit_warnings(caplog)) == 1
        assert "6 job(s) are to be started" in limit_warnings(caplog)[0]
        return "y"

    monkeypatch.setattr("builtins.input", answer)
    suggested.places = 100
    main(SUGGEST)  # success: no SystemExit
    assert len(limit_warnings(caplog)) == 1
    assert len(suggested.jobs) == 6


def test_suggested_flow_names_the_direction_not_submitted(suggested, sleeps, capsys):
    with pytest.raises(SystemExit) as info:
        main([*SUGGEST, "--yes"])
    assert info.value.code == 1
    err = capsys.readouterr().err
    assert "Descending was not submitted at all" in err
    assert "--track 2 --burst-id 20 --sub-swath IW2 -m jobs_dsc.json" in err
    assert "Error [SUBMIT-JOB-LIMIT]" in err


@pytest.mark.parametrize("flags", [["--yes"], ["--dry-run"]])
def test_suggested_flow_warns_without_a_question(suggested, sleeps, caplog, flags):
    learned("jobs_old.json", 4)
    suggested.places = 100
    main([*SUGGEST, *flags])
    (message,) = limit_warnings(caplog)
    assert "6 job(s) are to be started" in message


def test_ctrl_c_names_the_direction_not_submitted(suggested, sleeps, capsys):
    def stop():
        raise KeyboardInterrupt

    sleeps.during = stop
    with pytest.raises(SystemExit) as info:
        main([*SUGGEST, "--yes", "--wait-for-slot"])
    assert info.value.code == 130
    assert "Descending was not submitted at all" in capsys.readouterr().err


def test_wait_with_no_start_is_a_conflict(monkeypatch, capsys):
    monkeypatch.setattr(oc, "query_burst_acquisitions", lambda *a, **k: pytest.fail("search"))
    with pytest.raises(skyinsar.SkyInsarError) as info:
        submit(None, wait_for_slot=True, no_start=True)
    assert info.value.code == "INPUT-CONFLICT"
    with pytest.raises(SystemExit) as exit_info:
        main([*SUGGEST, "--wait-for-slot", "--no-start"])
    assert exit_info.value.code == 2


@pytest.mark.parametrize("mode", ["submit", "resume", "retry"])
def test_flag_reaches_the_api(mode, monkeypatch):
    seen = {}

    def fake(**kwargs):
        seen.update(kwargs)
        raise skyinsar.UsageError("stop here")

    monkeypatch.setattr(api, "submit", fake)
    oc.save_manifest("old.json", [], {})
    args = {
        "submit": [*SUGGEST, "--track", "1", "--burst-id", "10", "--sub-swath", "IW2"],
        "resume": ["submit", "--resume", "old.json"],
        "retry": ["submit", "--retry", "old.json"],
    }[mode]
    with pytest.raises(SystemExit):
        main([*args, "--wait-for-slot"])
    assert seen["wait_for_slot"] is True
