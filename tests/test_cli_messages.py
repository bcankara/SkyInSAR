# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Wording of CLI help and errors, and the failure document of uncatalogued errors."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from skyinsar import api, errors
from skyinsar.cli import build_parser, main
from skyinsar.constants import EXIT_ERROR, EXIT_EXISTS

SEARCH = ["search", "--start", "2025-01-01", "--end", "2025-02-01", "--bbox", "1", "2", "3", "4"]


@pytest.mark.parametrize(
    ("raised", "code", "exit_code"),
    [(KeyError("job_id"), "UNEXPECTED", EXIT_ERROR),
     (FileExistsError("there"), "OUTPUT-EXISTS", EXIT_EXISTS)],
)  # fmt: skip
def test_uncatalogued_error_writes_failure_document(
    raised, code, exit_code, capsys, monkeypatch
):
    def boom(*a, **k):
        raise raised

    monkeypatch.setattr(api, "search", boom)
    with pytest.raises(SystemExit) as ei:
        main([*SEARCH, "--json"])
    assert ei.value.code == exit_code
    cap = capsys.readouterr()
    doc = json.loads(cap.out)
    assert doc["ok"] is False and doc["error"]["code"] == code
    assert doc["error"]["exit_code"] == exit_code
    assert type(raised).__name__ in doc["error"]["message"]
    assert type(raised).__name__ in cap.err and "--debug" in cap.err


@pytest.mark.parametrize("jobs", [[{"job_id": "a"}, {"title": "x"}], ["a"], {"a": 1}, None])
@pytest.mark.parametrize("command", ["download", "status"])
def test_damaged_job_entry_is_manifest_invalid(command, jobs, tmp_path, capsys, monkeypatch):
    from skyinsar import openeo_client as oc

    monkeypatch.setattr(oc, "connect_and_auth", lambda *a, **k: object())
    manifest = tmp_path / "jobs.json"
    manifest.write_text(json.dumps({"request": {}, "jobs": jobs}), encoding="utf-8")
    with pytest.raises(SystemExit) as ei:
        output = ["-o", str(tmp_path / "raw")] if command == "download" else []
        main([command, str(manifest), *output, "--json"])
    assert ei.value.code == EXIT_ERROR
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "MANIFEST-INVALID"
    if isinstance(jobs, list):
        assert f"entry {len(jobs)}" in error["message"]


def test_input_conflict_hint_is_neutral():
    hint = errors.REGISTRY["INPUT-CONFLICT"].hint
    assert "--help-all" in hint and "--dostep" not in hint


def test_dem_nan_hint_names_the_option():
    assert "--max-dem-nan-fraction" in errors.REGISTRY["DEM-NAN-FRACTION"].hint


def test_short_submit_help_lists_credit_cap_and_burst(capsys):
    with pytest.raises(SystemExit):
        build_parser().parse_args(["submit", "--help"])
    out = capsys.readouterr().out
    for option in ("--max-credits", "--track", "--burst-id", "--sub-swath"):
        assert option in out


def test_pytest_uses_the_checkout():
    text = (Path(__file__).resolve().parent.parent / "pyproject.toml").read_text(encoding="utf-8")
    assert 'pythonpath = ["src", "."]' in text
