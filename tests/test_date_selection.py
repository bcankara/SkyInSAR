# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Date thinning, long baselines, --require-connected and the per-year table."""

from __future__ import annotations

import json
from datetime import date, timedelta
from unittest.mock import patch

import pytest

from skyinsar import api
from skyinsar.cli import main
from skyinsar.errors import SkyInsarError
from skyinsar.network import add_long_pairs, plan_network, select_dates, yearly_table
from skyinsar.openeo_client import generate_pairs

BBOX = (10.3, 44.8, 10.6, 45.0)


def _burst(d, burst_id=123456, track=1):
    return {
        "BeginningDateTime": f"{d}T15:35:21.0Z",
        "RelativeOrbitNumber": track,
        "BurstId": burst_id,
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


TWO_YEARS = _dates(range(0, 730, 12))  # 61 dates, 12-day cadence over 2024-2025


def _submit(tmp_path, monkeypatch, dates=TWO_YEARS, name="jobs.json", **kw):
    monkeypatch.chdir(tmp_path)
    kwargs = {
        "manifest": tmp_path / name,
        "start": "2024-01-01",
        "end": "2026-01-01",
        "bbox": BBOX,
        "track": 1,
        "burst_id": 123456,
        "sub_swath": "IW2",
        "dry_run": True,
        **kw,
    }
    with patch("skyinsar.openeo_client.query_burst_acquisitions",
               return_value=[_burst(d) for d in dates]):
        return api.submit(**kwargs)


class TestSelectDates:
    def test_defaults_return_input_and_no_record(self):
        sel, rec = select_dates(TWO_YEARS)
        assert sel == TWO_YEARS and rec is None

    def test_months(self):
        sel, rec = select_dates(TWO_YEARS, months=[4, 5, 6])
        assert sel and all(int(d[5:7]) in (4, 5, 6) for d in sel)
        assert rec["months"] == [4, 5, 6] and rec["available_dates"] == len(TWO_YEARS)
        assert rec["selected_dates"] == len(sel)

    def test_min_interval_is_greedy_from_earliest(self):
        dates = _dates([0, 12, 24, 36, 48, 60])
        sel, _ = select_dates(dates, min_interval=30)
        assert sel == [dates[0], dates[3]]  # day 0, then day 36 (>= 30), then 72 > range

    def test_min_interval_exact_boundary_kept(self):
        dates = _dates([0, 12, 24, 36])
        assert select_dates(dates, min_interval=24)[0] == [dates[0], dates[2]]

    def test_date_step_after_month_filter(self):
        sel, rec = select_dates(TWO_YEARS, months=[1, 2], date_step=2)
        filtered = [d for d in TWO_YEARS if int(d[5:7]) in (1, 2)]
        assert sel == filtered[::2] and rec["after_months"] == len(filtered)

    def test_min_interval_and_date_step_conflict(self):
        with pytest.raises(SkyInsarError) as ei:
            select_dates(TWO_YEARS, min_interval=24, date_step=2)
        assert ei.value.code == "INPUT-CONFLICT"

    @pytest.mark.parametrize("kw", [{"months": [0]}, {"months": [13]}, {"months": []},
                                    {"min_interval": 0}, {"date_step": 0}])
    def test_invalid_values(self, kw):
        with pytest.raises(SkyInsarError) as ei:
            select_dates(TWO_YEARS, **kw)
        assert ei.value.code == "USAGE-INVALID"


class TestLongPairs:
    def test_nearest_within_tolerance_tie_goes_to_earlier(self):
        dates = _dates(range(0, 400, 12))
        got = add_long_pairs(dates, [], [90], 6)
        # gaps are multiples of 12: 84 and 96 are both 6 days from 90; the earlier one wins
        first = [p for p in got if p[0] == dates[0]]
        assert first == [(dates[0], dates[7])]  # 7 * 12 = 84 days

    def test_tolerance_excludes_far_dates(self):
        dates = _dates(range(0, 400, 12))
        assert add_long_pairs(dates, [], [90], 5) == []
        assert add_long_pairs(dates, [], [90], 6) != []

    def test_never_duplicates_existing_pairs(self):
        dates = _dates(range(0, 120, 12))
        regular = [tuple(p) for p in generate_pairs(dates, 24, connections=2)]
        assert add_long_pairs(dates, regular, [24], 0) == []  # already regular pairs
        first = add_long_pairs(dates, regular, [60], 0)
        assert first and set(first).isdisjoint(regular)
        assert add_long_pairs(dates, regular + first, [60], 0) == []

    def test_tolerance_required(self):
        with pytest.raises(SkyInsarError) as ei:
            add_long_pairs(TWO_YEARS, [], [90], None)
        assert ei.value.code == "INPUT-LONG-TOLERANCE"

    def test_deterministic_and_target_order_irrelevant(self):
        a = add_long_pairs(TWO_YEARS, [], [365, 90], 12)
        b = add_long_pairs(TWO_YEARS, [], [90, 365], 12)
        assert a == b and a == sorted(a)

    def test_plan_network_records_long_pairs_separately(self):
        regular = generate_pairs(TWO_YEARS, 24, connections=2)
        base = plan_network(TWO_YEARS, regular, max_baseline_days=24)
        plan = plan_network(TWO_YEARS, regular, max_baseline_days=24,
                            long_baselines=[84], long_tolerance=0)
        s = plan["summary"]
        assert plan["long_pairs"] and s["num_long_pairs"] == len(plan["long_pairs"])
        assert s["num_pairs"] == base["summary"]["num_pairs"] + len(plan["long_pairs"])
        assert s["num_bridge_pairs"] == base["summary"]["num_bridge_pairs"]
        assert s["longest_baseline_days"] == 84
        assert not {tuple(p) for p in plan["long_pairs"]} & {tuple(p) for p in plan["bridge_pairs"]}


class TestYearly:
    def test_totals_equal_network_totals(self, tmp_path, monkeypatch):
        res = _submit(tmp_path, monkeypatch, months=[4, 5, 6, 7, 8, 9], long_baselines="84,360",
                      long_tolerance=12)
        plan = res["network_plan"]
        rows = plan["yearly"]
        assert [r["year"] for r in rows] == [2024, 2025]
        assert sum(r["total_pairs"] for r in rows) == plan["num_pairs"]
        assert sum(r["regular_pairs"] for r in rows) == plan["num_regular_pairs"]
        assert sum(r["bridge_pairs"] for r in rows) == plan["num_bridge_pairs"]
        assert sum(r["long_pairs"] for r in rows) == plan["num_long_pairs"]
        assert sum(r["selected_dates"] for r in rows) == plan["num_dates"]
        assert sum(r["available_dates"] for r in rows) == len(TWO_YEARS)
        for r in rows:
            assert r["total_pairs"] == r["regular_pairs"] + r["bridge_pairs"] + r["long_pairs"]

    def test_pair_counts_in_year_of_first_date(self):
        dates = ["2024-12-20", "2025-01-01", "2025-01-13"]
        rows = yearly_table(dates, dates, [["2024-12-20", "2025-01-01"]], [], [])
        assert rows[0]["year"] == 2024 and rows[0]["regular_pairs"] == 1
        assert rows[1]["regular_pairs"] == 0


class TestSubmitIntegration:
    def test_default_path_identical_to_1_0_0_planning(self, tmp_path, monkeypatch):
        res = _submit(tmp_path, monkeypatch)
        regular = generate_pairs(TWO_YEARS, 24, connections=2)
        ref = plan_network(TWO_YEARS, regular, max_baseline_days=24)
        req = json.loads((tmp_path / "jobs.json").read_text())["request"]
        assert req["pairs"] == ref["pairs"] and req["dates"] == TWO_YEARS
        assert "date_selection" not in req
        plan = dict(req["network_plan"])
        assert plan.pop("yearly")
        assert "long_pairs" not in plan and "num_long_pairs" not in plan
        assert plan["bridge_pairs"] == ref["bridge_pairs"]
        assert {k: plan[k] for k in ref["summary"]} == ref["summary"]
        assert res["num_pairs"] == len(ref["pairs"])

    def test_thinning_applied_before_pairs_and_recorded(self, tmp_path, monkeypatch):
        full = _submit(tmp_path, monkeypatch, name="full.json")
        res = _submit(tmp_path, monkeypatch, months=[4, 5, 6], min_interval=24)
        req = json.loads((tmp_path / "jobs.json").read_text())["request"]
        assert all(int(d[5:7]) in (4, 5, 6) for d in req["dates"])
        assert all(_gap(a, b) >= 24 for a, b in zip(req["dates"], req["dates"][1:])
                   if a[:4] == b[:4] and a[5:7] == b[5:7])
        assert {p[0] for p in req["pairs"]} | {p[1] for p in req["pairs"]} <= set(req["dates"])
        ds = req["date_selection"]
        assert ds["months"] == [4, 5, 6] and ds["min_interval"] == 24
        assert ds["available_dates"] == len(TWO_YEARS) and ds["selected_dates"] == len(req["dates"])
        assert res["num_pairs"] < full["num_pairs"]
        # credits follow the thinned network
        assert res["network_plan"]["credits_estimate"] < full["network_plan"]["credits_estimate"]
        assert res["num_dates"] == len(req["dates"])

    def test_conflict_stops_before_any_manifest(self, tmp_path, monkeypatch):
        with pytest.raises(SkyInsarError) as ei:
            _submit(tmp_path, monkeypatch, min_interval=24, date_step=2)
        assert ei.value.code == "INPUT-CONFLICT" and not (tmp_path / "jobs.json").exists()

    def test_long_baselines_need_tolerance(self, tmp_path, monkeypatch):
        with pytest.raises(SkyInsarError) as ei:
            _submit(tmp_path, monkeypatch, long_baselines=[90])
        assert ei.value.code == "INPUT-LONG-TOLERANCE"
        assert not (tmp_path / "jobs.json").exists()

    def test_long_pairs_in_manifest_and_budget(self, tmp_path, monkeypatch):
        base = _submit(tmp_path, monkeypatch, name="base.json")
        res = _submit(tmp_path, monkeypatch, long_baselines=[84], long_tolerance=0)
        plan = res["network_plan"]
        assert plan["long_pairs"] and plan["num_long_pairs"] == len(plan["long_pairs"])
        assert res["num_pairs"] == base["num_pairs"] + plan["num_long_pairs"]
        assert plan["credits_estimate"] > base["network_plan"]["credits_estimate"]
        req = json.loads((tmp_path / "jobs.json").read_text())["request"]
        assert req["date_selection"]["long_baselines"] == [84]
        assert req["date_selection"]["long_tolerance"] == 0
        with pytest.raises(SkyInsarError) as ei:  # --max-credits still works
            _submit(tmp_path, monkeypatch, name="x.json", long_baselines=[84], long_tolerance=0,
                    max_credits=1.0, credits_per_pair=1.0)
        assert ei.value.code == "SUBMIT-OVER-BUDGET"

    def test_require_connected_stops_before_manifest(self, tmp_path, monkeypatch):
        gapped = _dates([0, 12, 24, 120, 132, 144])
        res = _submit(tmp_path, monkeypatch, dates=gapped, name="ok.json")
        assert res["network_plan"]["components"] == 2
        with pytest.raises(SkyInsarError) as ei:
            _submit(tmp_path, monkeypatch, dates=gapped, require_connected=True)
        assert ei.value.code == "SUBMIT-NOT-CONNECTED"
        assert not (tmp_path / "jobs.json").exists()

    def test_too_few_dates_after_thinning(self, tmp_path, monkeypatch):
        with pytest.raises(SkyInsarError) as ei:
            _submit(tmp_path, monkeypatch, months=[2], date_step=100)
        assert ei.value.code == "INPUT-FEW-ACQUISITIONS"

    def test_resume_cannot_change_thinning(self, tmp_path, monkeypatch):
        _submit(tmp_path, monkeypatch, months=[4, 5])
        with pytest.raises(SkyInsarError) as ei:
            api.submit(manifest=tmp_path / "jobs.json", resume=True, months=[1])
        assert ei.value.code == "INPUT-CONFLICT"


def _gap(a, b):
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


class TestSuggestParity:
    def test_suggest_and_submit_give_the_same_plan(self, tmp_path, monkeypatch):
        opts = {"months": [3, 4, 5, 6, 7, 8], "min_interval": 24, "long_baselines": [84],
                "long_tolerance": 6}
        monkeypatch.chdir(tmp_path)
        records = [_burst(d) for d in TWO_YEARS]
        with patch("skyinsar.openeo_client.query_burst_acquisitions", return_value=records):
            sug = api.suggest_submission(start="2024-01-01", end="2026-01-01", bbox=BBOX,
                                         direction="ascending", **opts)
        res = _submit(tmp_path, monkeypatch, **opts)
        plan = sug["plans"][0]
        assert plan["network_plan"] == res["network_plan"]
        assert plan["num_pairs"] == res["num_pairs"]
        assert plan["date_selection"]["selected_dates"] == res["num_dates"]

    def test_suggest_default_has_no_date_selection(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        with patch("skyinsar.openeo_client.query_burst_acquisitions",
                   return_value=[_burst(d) for d in TWO_YEARS]):
            sug = api.suggest_submission(start="2024-01-01", end="2026-01-01", bbox=BBOX,
                                         direction="ascending")
        assert "date_selection" not in sug["plans"][0]

    def test_suggest_validates_options(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        with pytest.raises(SkyInsarError) as ei:
            api.suggest_submission(start="2024-01-01", end="2026-01-01", bbox=BBOX,
                                   min_interval=12, date_step=2)
        assert ei.value.code == "INPUT-CONFLICT"


class TestCli:
    def _argv(self, tmp_path, *extra):
        return ["submit", "--start", "2024-01-01", "--end", "2026-01-01",
                "--bbox", *map(str, BBOX), "--track", "1", "--burst-id", "123456",
                "--sub-swath", "IW2", "--manifest", str(tmp_path / "jobs.json"),
                "--dry-run", *extra]

    def test_dry_run_prints_year_table_and_thins(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        argv = self._argv(tmp_path, "--months", "4,5,6", "--min-interval", "24",
                          "--long-baselines", "84", "--long-tolerance", "0")
        with patch("skyinsar.openeo_client.query_burst_acquisitions",
                   return_value=[_burst(d) for d in TWO_YEARS]):
            main(argv)
        out = capsys.readouterr().out
        assert "Year" in out and "2024" in out and "2025" in out and " long" in out
        req = json.loads((tmp_path / "jobs.json").read_text())["request"]
        assert req["date_selection"]["months"] == [4, 5, 6]

    def test_cli_conflict_is_a_coded_usage_error(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        argv = self._argv(tmp_path, "--min-interval", "24", "--date-step", "2")
        with patch("skyinsar.openeo_client.query_burst_acquisitions",
                   return_value=[_burst(d) for d in TWO_YEARS]):
            with pytest.raises(SystemExit) as ei:
                main(argv)
        assert ei.value.code == 2 and "INPUT-CONFLICT" in capsys.readouterr().err

    def test_cli_long_baselines_without_tolerance(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        with patch("skyinsar.openeo_client.query_burst_acquisitions",
                   return_value=[_burst(d) for d in TWO_YEARS]):
            with pytest.raises(SystemExit):
                main(self._argv(tmp_path, "--long-baselines", "90"))
        assert "INPUT-LONG-TOLERANCE" in capsys.readouterr().err

    def test_cli_require_connected(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        with patch("skyinsar.openeo_client.query_burst_acquisitions",
                   return_value=[_burst(d) for d in _dates([0, 12, 24, 120, 132, 144])]):
            with pytest.raises(SystemExit):
                main(self._argv(tmp_path, "--require-connected"))
        assert "SUBMIT-NOT-CONNECTED" in capsys.readouterr().err
        assert not (tmp_path / "jobs.json").exists()

    def test_cli_resume_rejects_thinning(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "jobs.json").write_text("{}")
        with pytest.raises(SystemExit):
            main(["submit", "--resume", str(tmp_path / "jobs.json"), "--months", "4"])
        assert "INPUT-CONFLICT" in capsys.readouterr().err


def test_cli_suggested_path_passes_thinning_through(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    argv = ["submit", "--start", "2024-01-01", "--end", "2026-01-01",
            "--bbox", *map(str, BBOX), "--manifest", str(tmp_path / "jobs.json"),
            "--direction", "ascending", "--dry-run", "--months", "4,5,6",
            "--min-interval", "24"]
    with patch("skyinsar.openeo_client.query_burst_acquisitions",
               return_value=[_burst(d) for d in TWO_YEARS]):
        main(argv)
    out = capsys.readouterr().out
    assert "Year" in out
    written = list(tmp_path.glob("jobs*.json"))
    assert written
    req = json.loads(written[0].read_text())["request"]
    assert req["date_selection"]["months"] == [4, 5, 6]
    assert all(int(d[5:7]) in (4, 5, 6) for d in req["dates"])
