# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Static checks of examples/skyinsar_colab.ipynb (no execution, no network)."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest

NOTEBOOK = Path(__file__).resolve().parents[1] / "examples" / "skyinsar_colab.ipynb"


@pytest.fixture(scope="module")
def notebook() -> dict:
    return json.loads(NOTEBOOK.read_text(encoding="utf-8"))


def _source(cell: dict) -> str:
    src = cell["source"]
    return "".join(src) if isinstance(src, list) else src


def test_notebook_is_valid_nbformat4_without_outputs(notebook):
    assert notebook["nbformat"] == 4
    assert notebook["nbformat_minor"] >= 0
    assert "metadata" in notebook
    assert notebook["cells"]
    for cell in notebook["cells"]:
        assert cell["cell_type"] in {"markdown", "code"}
        assert isinstance(cell["metadata"], dict)
        if cell["cell_type"] == "code":
            assert cell["outputs"] == []
            assert cell["execution_count"] is None


def test_code_cells_compile(notebook):
    n_code = 0
    for i, cell in enumerate(notebook["cells"]):
        if cell["cell_type"] != "code":
            continue
        n_code += 1
        lines = [
            ln for ln in _source(cell).splitlines() if not ln.lstrip().startswith(("!", "%"))
        ]
        compile("\n".join(lines), f"cell {i}", "exec")
    assert n_code >= 8


def test_notebook_uses_only_existing_api(notebook):
    import ast
    import inspect

    import skyinsar
    from skyinsar import api

    calls: list[ast.Call] = []
    for cell in notebook["cells"]:
        if cell["cell_type"] != "code":
            continue
        lines = [
            ln for ln in _source(cell).splitlines() if not ln.lstrip().startswith(("!", "%"))
        ]
        source = "\n".join(lines)
        for node in ast.walk(ast.parse(source)):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "skyinsar"
            ):
                calls.append(node)

    names = {c.func.attr for c in calls}
    assert {"search", "submit", "status", "download", "build", "run_mintpy"} <= names
    for call in calls:
        name = call.func.attr
        assert hasattr(skyinsar, name), name
        params = set(inspect.signature(getattr(api, name)).parameters)
        for kw in call.keywords:
            assert kw.arg in params, f"{name}() has no parameter {kw.arg!r}"


def test_notebook_states_requirements(notebook):
    text = "\n".join(_source(c) for c in notebook["cells"] if c["cell_type"] == "markdown")
    assert "CDSE account" in text
    assert "Colab" in text
    assert "2014" not in "\n".join(_source(c) for c in notebook["cells"])  # no em dashes


# --- the manifest safety of the plan and submit cells, run with a fake ``skyinsar`` ---


def _cell(notebook: dict, cell_id: str) -> str:
    return _source(next(c for c in notebook["cells"] if c.get("id") == cell_id))


@pytest.fixture
def session(notebook, tmp_path, monkeypatch):
    """Namespace after the parameter cell, with a fake ``skyinsar`` that records submits."""
    calls: list[dict] = []
    fake = types.ModuleType("skyinsar")

    def submit(**kwargs):
        calls.append(kwargs)
        return {"num_dates": 2, "num_pairs": 1, "num_jobs": 1, "jobs": [{}],
                "manifest": kwargs["manifest"]}

    fake.submit = submit
    fake.build_selection = lambda *args, **kwargs: {}
    monkeypatch.setitem(sys.modules, "skyinsar", fake)
    monkeypatch.chdir(tmp_path)
    conn = types.SimpleNamespace(account=[])
    conn.list_jobs = lambda limit=100: list(conn.account)
    ns: dict = {"found": {}, "conn": conn,
                "BURST": {"track": 1, "burst_id": 2, "swath": "IW2"}}
    exec(_cell(notebook, "sel-02"), ns)
    ns["calls"] = calls
    ns["skyinsar"] = fake
    return ns


def _submit_source(notebook: dict, confirm: bool) -> str:
    source = _cell(notebook, "sel-14")
    assert source.count("CONFIRM_SUBMIT = False") == 1
    return source.replace("CONFIRM_SUBMIT = False", f"CONFIRM_SUBMIT = {confirm}")


def _write_jobs(path: str, jobs: list) -> str:
    text = json.dumps({"request": {"burst_id": 2}, "jobs": jobs})
    Path(path).write_text(text, encoding="utf-8")
    return text


def test_plan_cell_never_writes_the_manifest(notebook, session):
    before = _write_jobs("jobs.json", [{"job_id": "j-1"}])
    exec(_cell(notebook, "sel-12"), session)
    assert [c["manifest"] for c in session["calls"]] == [session["PLAN"]]
    assert session["PLAN"] != session["MANIFEST"]
    assert Path("jobs.json").read_text(encoding="utf-8") == before


def test_plan_cell_refuses_a_plan_file_that_lists_jobs(notebook, session):
    _write_jobs("plan.json", [{"job_id": "j-1"}])
    with pytest.raises(ValueError):
        exec(_cell(notebook, "sel-12"), session)
    assert session["calls"] == []


@pytest.mark.parametrize("confirm", [False, True])
def test_submit_cell_keeps_a_manifest_with_job_ids(notebook, session, confirm):
    before = _write_jobs("jobs.json", [{"job_id": "j-1"}])
    exec(_submit_source(notebook, confirm), session)
    assert session["calls"] == []
    assert Path("jobs.json").read_text(encoding="utf-8") == before


def test_submit_cell_needs_confirmation(notebook, session):
    with pytest.raises(RuntimeError, match="CONFIRM_SUBMIT"):
        exec(_submit_source(notebook, False), session)
    assert session["calls"] == []


def test_submit_cell_does_not_replace_an_unreadable_manifest(notebook, session):
    Path("jobs.json").write_text("{", encoding="utf-8")
    with pytest.raises(ValueError):
        exec(_submit_source(notebook, True), session)
    assert session["calls"] == []


@pytest.mark.parametrize("jobs", [None, []])
def test_submit_cell_submits_when_no_job_is_recorded(notebook, session, jobs):
    if jobs is not None:
        _write_jobs("jobs.json", jobs)
    exec(_submit_source(notebook, True), session)
    (call,) = session["calls"]
    assert call["manifest"] == session["MANIFEST"]
    assert call["overwrite"] is (jobs is not None)
    assert not call.get("dry_run")


@pytest.mark.parametrize("components", [1, 2])
def test_plan_cell_shows_credits_and_a_disconnected_network(notebook, session, capsys,
                                                            components):
    plan = {"num_dates": 4, "num_pairs": 2, "num_jobs": 1,
            "network_plan": {"credits_estimate": 120.4, "credits_low": 66.2,
                             "credits_high": 216.0, "components": components}}
    session["skyinsar"].submit = lambda **kwargs: plan
    exec(_cell(notebook, "sel-12"), session)
    out = capsys.readouterr().out
    assert "estimated credits: 120" in out and "66-216" in out
    assert ("WARNING" in out and "2 separate groups" in out) is (components == 2)


def _status_report(exit_code: int, status: str) -> dict:
    return {"exit_code": exit_code, "counts": {"finished": 1, "pending": 0, "failed": 1},
            "jobs": [{"job_id": "j-bad", "status": status}]}


@pytest.mark.parametrize(
    "exit_code, status, message", [(1, "error", "j-bad"), (4, "created", "never started")]
)
def test_wait_cell_stops_unless_every_job_finished(notebook, session, exit_code, status, message):
    _write_jobs("jobs.json", [{"job_id": "j-bad"}])
    session["skyinsar"].status = lambda *a, **k: _status_report(exit_code, status)
    with pytest.raises(RuntimeError, match=message):
        exec(_cell(notebook, "cell-27"), session)


PAIRS = [["2025-01-01", "2025-01-13"], ["2025-01-13", "2025-01-25"],
         ["2025-01-25", "2025-02-06"]]


def _write_partial(jobs: list) -> None:
    text = json.dumps({"request": {"burst_id": 2, "pairs": PAIRS}, "jobs": jobs})
    Path("jobs.json").write_text(text, encoding="utf-8")


@pytest.mark.parametrize(
    "jobs",
    [
        [{"job_id": "j-1", "pairs": PAIRS[:1]}],
        [{"job_id": "j-1", "pairs": PAIRS[:1]},
         {"job_id": "j-2", "pairs": PAIRS[1:], "superseded_by": ["j-3"]}],
    ],
)
def test_wait_cell_refuses_a_partly_submitted_request(notebook, session, jobs):
    _write_partial(jobs)
    session["skyinsar"].status = lambda *a, **k: _status_report(0, "finished")
    with pytest.raises(RuntimeError, match=r"2 planned pair\(s\).*resume=True"):
        exec(_cell(notebook, "cell-27"), session)


def test_wait_cell_accepts_a_fully_submitted_request(notebook, session):
    _write_partial([{"job_id": "j-1", "pairs": PAIRS[:1]}, {"job_id": "j-2", "pairs": PAIRS[1:]}])
    session["skyinsar"].status = lambda *a, **k: _status_report(0, "finished")
    exec(_cell(notebook, "cell-27"), session)


def test_submit_cell_reports_the_missing_pairs(notebook, session, capsys):
    _write_partial([{"job_id": "j-1", "pairs": PAIRS[:1]}])
    exec(_submit_source(notebook, True), session)
    out = capsys.readouterr().out
    assert "2 planned pair(s)" in out and "resume=True" in out
    assert session["calls"] == []


def _fake_jobs(session: dict, statuses: dict) -> None:
    session["conn"].job = lambda job_id: types.SimpleNamespace(status=lambda: statuses[job_id])


@pytest.mark.parametrize("cell", ["sel-14", "cell-27"])
def test_resume_is_suggested_only_after_accepted_jobs_are_marked_started(notebook, session, cell):
    """SkyInSAR 1.0.0 starts every job recorded as not started, whatever its status."""
    statuses = {"j-done": "finished", "j-run": "running", "j-bad": "error", "j-new": "created"}
    _write_partial([{"job_id": i, "pairs": [], "started": False} for i in statuses])
    _fake_jobs(session, statuses)
    if cell == "sel-14":
        exec(_submit_source(notebook, True), session)
    else:
        with pytest.raises(RuntimeError, match="resume=True"):
            exec(_cell(notebook, cell), session)
    doc = json.loads(Path("jobs.json").read_text(encoding="utf-8"))
    started = {job["job_id"]: job["started"] for job in doc["jobs"]}
    assert started == {"j-done": True, "j-run": True, "j-bad": True, "j-new": False}
    assert doc["request"]["pairs"] == PAIRS


def _account_job(title: str, status: str) -> dict:
    return {"id": "j-old", "title": title, "status": status}


@pytest.mark.parametrize("status", ["created", "queued", "running", "finished"])
def test_submit_cell_stops_when_the_account_already_has_jobs(notebook, session, status):
    """A recycled runtime has no manifest; the account still lists the first submission."""
    session["conn"].account = [_account_job("InSAR_T1_ascending_MintPy_Part1", status)]
    with pytest.raises(RuntimeError, match="ALLOW_SECOND_SUBMISSION"):
        exec(_submit_source(notebook, True), session)
    assert session["calls"] == []


@pytest.mark.parametrize(
    "title, status",
    [
        ("InSAR_T1_ascending_MintPy_Part1", "error"),
        ("InSAR_T1_ascending_MintPy_Part1", "canceled"),
        ("InSAR_T12_ascending_MintPy_Part1", "finished"),
        (None, "finished"),
    ],
)
def test_submit_cell_ignores_failed_and_unrelated_jobs(notebook, session, title, status):
    session["conn"].account = [_account_job(title, status)]
    exec(_submit_source(notebook, True), session)
    assert len(session["calls"]) == 1


def test_submit_cell_second_submission_can_be_allowed(notebook, session):
    session["conn"].account = [_account_job("InSAR_T1_ascending_MintPy_Part1", "finished")]
    source = _submit_source(notebook, True)
    assert source.count("ALLOW_SECOND_SUBMISSION = False") == 1
    exec(source.replace("ALLOW_SECOND_SUBMISSION = False", "ALLOW_SECOND_SUBMISSION = True"),
         session)
    assert len(session["calls"]) == 1


def test_submit_section_says_how_long_the_manifest_protects(notebook):
    text = _cell(notebook, "sel-13")
    assert "recycled" in text and "Drive" in text and "CONFIRM_SUBMIT = False" in text
    assert "safe to run again" not in text


def test_map_cell_displays_the_map(notebook):
    assert "display(fmap)" in _cell(notebook, "sel-07")


def test_notebook_shows_margin_quality_lines_and_masked_velocity(notebook):
    assert 'b.get("edge_margin_km")' in _cell(notebook, "sel-05")
    assert 'built.get("quality_lines", [])' in _cell(notebook, "cell-31")
    plot = _cell(notebook, "cell-06")
    assert "maskTempCoh.h5" in plot
    assert "[0.5, 99.5]" in plot and "vmin=-limit" not in plot
