# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Planning warnings, input validation and catalogue completeness (all services faked)."""

from __future__ import annotations

import logging
from datetime import date, timedelta
from unittest.mock import patch

import pytest

import skyinsar
from skyinsar import api
from skyinsar import openeo_client as oc
from skyinsar.cli import main

BBOX = (10.3, 44.8, 10.6, 45.0)


def _burst(d):
    return {
        "BeginningDateTime": f"{d}T15:35:21.0Z",
        "RelativeOrbitNumber": 1,
        "BurstId": 123456,
        "SwathIdentifier": "IW2",
        "PlatformSerialIdentifier": "A",
        "OrbitDirection": "ASCENDING",
        "GeoFootprint": {
            "type": "Polygon",
            "coordinates": [
                [[10.0, 44.5], [11.0, 44.5], [11.0, 45.2], [10.0, 45.2], [10.0, 44.5]]
            ],
        },
    }


def _dates(offsets, first="2024-01-03"):
    d0 = date.fromisoformat(first)
    return [(d0 + timedelta(days=o)).isoformat() for o in offsets]


TWO_YEARS = _dates(range(0, 730, 12))
COMMON = {"start": "2024-01-01", "end": "2026-01-01", "bbox": BBOX}


def _records(dates=TWO_YEARS):
    return patch(
        "skyinsar.openeo_client.query_burst_acquisitions",
        return_value=[_burst(d) for d in dates],
    )


def _submit(tmp_path, monkeypatch, dates=TWO_YEARS, **kw):
    monkeypatch.chdir(tmp_path)
    kwargs = {
        "manifest": tmp_path / "jobs.json", **COMMON, "track": 1, "burst_id": 123456,
        "sub_swath": "IW2", "dry_run": True, "overwrite": True, **kw,
    }
    with _records(dates):
        return api.submit(**kwargs)


def _warnings(res):
    return "\n".join(res["network_plan"]["warnings"])


# --- thinning versus --max-temporal-baseline -------------------------------------


@pytest.mark.parametrize(("interval", "needed"), [(24, 48), (36, 72), (48, 96)])
def test_thinning_that_defeats_connections_warns(tmp_path, monkeypatch, interval, needed):
    res = _submit(tmp_path, monkeypatch, min_interval=interval)
    text = _warnings(res)
    assert f"--max-temporal-baseline of at least {needed}" in text
    assert "--connections 2" in text and "credits" in text


def test_num_triplets_is_in_the_plan(tmp_path, monkeypatch):
    plan = _submit(tmp_path, monkeypatch)["network_plan"]
    assert plan["num_triplets"] == 59 and plan["warnings"] == []
    plan = _submit(tmp_path, monkeypatch, min_interval=48)["network_plan"]
    assert plan["num_triplets"] == 0


@pytest.mark.parametrize(
    "options", [{"min_interval": 24, "max_temporal_baseline": 48}, {"months": [1, 2, 3]}]
)
def test_no_thinning_warning_when_connections_fit(tmp_path, monkeypatch, options):
    res = _submit(tmp_path, monkeypatch, **options)
    assert "--max-temporal-baseline of at least" not in _warnings(res)


def test_no_pairs_message_names_thinning(tmp_path, monkeypatch):
    with pytest.raises(skyinsar.UsageError, match="(?s)thinn.*--max-bridge-days 48"):
        _submit(tmp_path, monkeypatch, min_interval=60)


# --- max gap of a thinned suggestion ----------------------------------------------


def _suggest(**kw):
    with _records():
        return api.suggest_submission(**COMMON, **kw)


def test_suggested_max_gap_follows_the_selected_dates():
    assert _suggest()["plans"][0]["max_gap_days"] == 12
    assert _suggest(min_interval=36)["plans"][0]["max_gap_days"] == 36


# --- disconnected networks -------------------------------------------------------


def test_disconnected_plan_says_build_will_refuse_it(tmp_path, monkeypatch, caplog):
    res = _submit(tmp_path, monkeypatch, months=[4, 5, 6])
    text = _warnings(res)
    assert "NETWORK-DISCONNECTED" in text and "--drop-disconnected" in text
    assert "--long-baselines 365" in text and "credits" in text
    assert "NETWORK-DISCONNECTED" not in caplog.text  # nothing is paid in a dry run


def test_disconnected_plan_is_reported_before_submitting(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="skyinsar")  # CLI tests change the level
    seen = []

    def submit_job_groups(*args, **kwargs):
        seen.append("NETWORK-DISCONNECTED" in caplog.text)
        return []

    monkeypatch.setattr(oc, "submit_job_groups", submit_job_groups)
    _submit(tmp_path, monkeypatch, months=[4, 5, 6], dry_run=False, connection=object())
    assert seen == [True]


def test_connected_plan_has_no_disconnection_warning(tmp_path, monkeypatch):
    assert _warnings(_submit(tmp_path, monkeypatch)) == ""


def test_confirmation_prompt_repeats_the_warning(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("skyinsar.cli._stdin_is_tty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *a: "n")
    with _records():
        main(["submit", "--bbox", *map(str, BBOX), "--start", "2024-01-01",
              "--end", "2026-01-01", "--months", "4,5,6", "-m", "jobs.json"])
    err = capsys.readouterr().err
    assert "build will refuse" in err.split("Submit? [y/N]")[0].splitlines()[-1]


# --- thinning values ------------------------------------------------------------


def test_long_tolerance_alone_is_refused(tmp_path, monkeypatch):
    with pytest.raises(skyinsar.UsageError, match="long_baselines") as exc:
        _submit(tmp_path, monkeypatch, long_tolerance=12)
    assert exc.value.code == "USAGE-INVALID"
    assert not (tmp_path / "jobs.json").exists()


@pytest.mark.parametrize(
    "options",
    [
        {"months": [4.9]},
        {"months": True},
        {"min_interval": 24.5},
        {"date_step": True},
        {"date_step": 2.5},
        {"long_baselines": [90.5], "long_tolerance": 12},
        {"long_baselines": [90], "long_tolerance": 1.5},
    ],
)
def test_fractions_and_booleans_are_refused(options):
    with pytest.raises(skyinsar.UsageError) as exc:
        api.thin_dates(TWO_YEARS, **options)
    assert exc.value.code == "USAGE-INVALID"


def test_whole_floats_are_accepted():
    _, record, longs = api.thin_dates(
        TWO_YEARS, months=[4.0], min_interval=24.0, long_baselines=[90.0], long_tolerance=12.0
    )
    assert record["months"] == [4] and record["min_interval"] == 24 and longs == [90]


# --- each planning warning is shown once ------------------------------------------

_GAP_TEXT = "separate groups of dates"
_SUBMIT_ARGS = ["submit", "--bbox", *map(str, BBOX), "--start", "2024-01-01",
                "--end", "2026-01-01", "--months", "4,5,6", "-m", "jobs.json"]


@pytest.mark.parametrize(
    "extra",
    [["--track", "1", "--burst-id", "123456", "--sub-swath", "IW2"], ["--yes"], []],
    ids=["manual", "suggested-yes", "suggested-prompt"],
)
def test_disconnected_warning_is_shown_once_on_submit(tmp_path, monkeypatch, capsys, extra):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(oc, "connect_and_auth", lambda *a, **k: object())
    monkeypatch.setattr(oc, "submit_job_groups", lambda *a, **k: [])
    monkeypatch.setattr("skyinsar.cli._stdin_is_tty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *a: "y")
    with _records():
        main([*_SUBMIT_ARGS, *extra])
    out, err = capsys.readouterr()
    assert (out + err).count(_GAP_TEXT) == 1


def test_quiet_submit_still_prints_the_warning(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(oc, "connect_and_auth", lambda *a, **k: object())
    monkeypatch.setattr(oc, "submit_job_groups", lambda *a, **k: [])
    with _records():
        main(["--quiet", *_SUBMIT_ARGS, "--track", "1", "--burst-id", "123456",
              "--sub-swath", "IW2"])
    out, err = capsys.readouterr()
    assert (out + err).count(_GAP_TEXT) == 1
