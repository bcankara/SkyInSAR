# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Pre-submission pair-network planning: bridges, degree completion, credits, budget."""

from __future__ import annotations

import json
from datetime import date, timedelta
from unittest.mock import patch

import pytest

from skyinsar import api
from skyinsar.cli import main
from skyinsar.errors import SkyInsarError
from skyinsar.network import DEFAULT_MAX_BRIDGE_DAYS, plan_network
from skyinsar.openeo_client import generate_pairs

BBOX = (10.3, 44.8, 10.6, 45.0)


def _dates(offsets, first="2026-01-01"):
    d0 = date.fromisoformat(first)
    return [(d0 + timedelta(days=o)).isoformat() for o in offsets]


def _plan(offsets, *, connections=2, max_baseline=24, **kw):
    dates = _dates(offsets)
    regular = generate_pairs(dates, max_baseline, connections=connections)
    return dates, regular, plan_network(dates, regular, max_baseline_days=max_baseline, **kw)


def _min_degree(plan, dates):
    deg = dict.fromkeys(dates, 0)
    for a, b in plan["pairs"]:
        deg[a] += 1
        deg[b] += 1
    return min(deg.values())


class TestBridging:
    def test_dense_series_needs_no_bridge(self):
        dates, regular, plan = _plan(range(0, 72, 12))
        assert plan["bridge_pairs"] == []
        assert plan["summary"]["components"] == 1
        assert plan["summary"]["num_pairs"] == len(regular)
        assert plan["summary"]["min_degree"] >= 1

    def test_gap_is_bridged_with_shortest_pair(self):
        # 12-day cadence, then a 36-day hole (> 24) and 12-day cadence again.
        dates, regular, plan = _plan([0, 12, 24, 60, 72, 84])
        assert plan["summary"]["components"] == 1
        assert ["2026-01-25", "2026-03-02"] in plan["bridge_pairs"]  # last | first across gap
        assert plan["summary"]["unbridged_gaps"] == []
        assert plan["summary"]["longest_baseline_days"] <= DEFAULT_MAX_BRIDGE_DAYS

    def test_gap_beyond_limit_stays_open(self):
        dates, regular, plan = _plan([0, 12, 24, 120, 132, 144])
        s = plan["summary"]
        assert s["components"] == 2 and s["num_bridge_pairs"] == 0
        assert s["unbridged_gaps"] == [{"from": "2026-01-25", "to": "2026-05-01", "days": 96}]

    def test_max_bridge_days_is_respected(self):
        _, _, plan = _plan([0, 12, 24, 60, 72, 84], max_bridge_days=30)
        assert plan["summary"]["components"] == 2

    def test_isolated_date_between_gaps_gets_two_bridges(self):
        dates, _, plan = _plan([0, 12, 24, 60, 96, 108, 120])
        assert plan["summary"]["components"] == 1
        assert _min_degree(plan, dates) >= 2

    def test_degree_two_completion_at_chain_end(self):
        # connections=1 gives a chain whose two end dates have a single pair.
        dates, regular, plan = _plan(range(0, 60, 12), connections=1, bridge=False)
        assert plan["summary"]["dates_below_degree_2"] == 2 and plan["bridge_pairs"] == []
        dates, regular, plan = _plan(range(0, 60, 12), connections=1)
        assert _min_degree(plan, dates) >= 2
        assert plan["summary"]["num_bridge_pairs"] == 2
        assert all(p not in [list(r) for r in regular] for p in plan["bridge_pairs"])

    def test_no_bridge_keeps_regular_pairs_only(self):
        dates, regular, plan = _plan([0, 12, 24, 60, 72, 84], bridge=False)
        assert plan["bridge_pairs"] == []
        assert plan["pairs"] == [list(p) for p in sorted(map(tuple, regular))]
        assert plan["summary"]["components"] == 2
        assert plan["summary"]["bridging"] is False
        assert plan["summary"]["unbridged_gaps"][0]["days"] == 36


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


GAPPED = _dates([0, 12, 24, 60, 72, 84])


def _submit(tmp_path, monkeypatch, **kw):
    monkeypatch.chdir(tmp_path)
    kwargs = {
        "manifest": tmp_path / "jobs.json",
        "start": "2026-01-01",
        "end": "2026-04-01",
        "bbox": BBOX,
        "track": 1,
        "burst_id": 123456,
        "sub_swath": "IW2",
        "dry_run": True,
        **kw,
    }
    records = [_burst(d) for d in GAPPED]
    with patch("skyinsar.openeo_client.query_burst_acquisitions", return_value=records):
        return api.submit(**kwargs)


class TestManifestAndCredits:
    def test_manifest_has_network_plan_without_credit_rate(self, tmp_path, monkeypatch):
        res = _submit(tmp_path, monkeypatch)
        plan = json.loads((tmp_path / "jobs.json").read_text())["request"]["network_plan"]
        assert plan == res["network_plan"]
        assert plan["num_dates"] == 6 and plan["components"] == 1
        assert plan["num_pairs"] == plan["num_regular_pairs"] + plan["num_bridge_pairs"]
        assert plan["num_bridge_pairs"] >= 1 and plan["bridge_pairs"]
        assert {"min_degree", "median_degree", "longest_baseline_days"} <= plan.keys()
        # no reference: the built-in default model gives a rough range, flagged as default
        assert plan["credits_source"] == "default" and plan["credits_model"] == "default"
        assert plan["credits_low"] < plan["credits_estimate"] < plan["credits_high"]
        req = json.loads((tmp_path / "jobs.json").read_text())["request"]
        assert req["bridge"] is True and req["max_bridge_days"] == DEFAULT_MAX_BRIDGE_DAYS
        assert len(req["pairs"]) == plan["num_pairs"]

    def test_no_bridge_in_submit(self, tmp_path, monkeypatch):
        res = _submit(tmp_path, monkeypatch, bridge=False)
        plan = res["network_plan"]
        assert plan["num_bridge_pairs"] == 0 and plan["components"] == 2
        assert plan["bridging"] is False

    def test_rate_from_option(self, tmp_path, monkeypatch):
        res = _submit(tmp_path, monkeypatch, credits_per_pair=2.5)
        plan = res["network_plan"]
        assert plan["credits_source"] == "option"
        assert plan["credits_estimate"] == pytest.approx(2.5 * plan["num_pairs"])

    def test_rate_from_manifest_in_working_directory(self, tmp_path, monkeypatch):
        (tmp_path / "jobs_old.json").write_text(
            json.dumps({"request": {}, "jobs": [{"pairs_count": 4, "costs": 10.0}]}),
            encoding="utf-8",
        )
        res = _submit(tmp_path, monkeypatch)
        plan = res["network_plan"]
        assert plan["credits_per_pair"] == 2.5
        assert plan["credits_source"].startswith("manifest:") and "jobs_old.json" in (
            plan["credits_source"]
        )

    def test_manifest_without_costs_falls_back_to_default(self, tmp_path, monkeypatch):
        (tmp_path / "jobs_old.json").write_text(
            json.dumps({"request": {}, "jobs": [{"pairs_count": 4}]}), encoding="utf-8"
        )
        plan = _submit(tmp_path, monkeypatch)["network_plan"]
        assert plan["credits_source"] == "default" and plan["credits_estimate"] > 0

    def test_explicit_reference_beats_discovered_manifest(self, tmp_path, monkeypatch):
        for name, cost in (("jobs_old.json", 40.0), ("ref.json", 8.0)):
            (tmp_path / name).write_text(
                json.dumps({"request": {}, "jobs": [{"pairs_count": 4, "costs": cost}]}),
                encoding="utf-8",
            )
        res = _submit(tmp_path, monkeypatch, credit_reference=tmp_path / "ref.json")
        assert res["network_plan"]["credits_per_pair"] == 2.0

    def test_option_beats_reference(self, tmp_path, monkeypatch):
        res = _submit(tmp_path, monkeypatch, credits_per_pair=1.0)
        assert res["network_plan"]["credits_per_pair"] == 1.0


class TestMaxCredits:
    def test_over_budget_stops_before_writing(self, tmp_path, monkeypatch):
        with pytest.raises(SkyInsarError) as ei:
            _submit(tmp_path, monkeypatch, credits_per_pair=10.0, max_credits=20)
        assert ei.value.code == "SUBMIT-OVER-BUDGET"
        assert not (tmp_path / "jobs.json").exists()

    def test_within_budget_passes(self, tmp_path, monkeypatch):
        res = _submit(tmp_path, monkeypatch, credits_per_pair=1.0, max_credits=1000)
        assert res["mode"] == "dry-run"

    def test_default_estimate_is_checked_against_the_budget(self, tmp_path, monkeypatch):
        with pytest.raises(SkyInsarError) as ei:
            _submit(tmp_path, monkeypatch, max_credits=1)
        assert ei.value.code == "SUBMIT-OVER-BUDGET"
        assert _submit(tmp_path, monkeypatch, max_credits=10000)["mode"] == "dry-run"

    def test_cli_exit_code_and_output(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        argv = [
            "submit", "--start", "2026-01-01", "--end", "2026-04-01",
            "--bbox", *map(str, BBOX), "--track", "1", "--burst-id", "123456",
            "--sub-swath", "IW2", "--manifest", str(tmp_path / "jobs.json"), "--dry-run",
            "--credits-per-pair", "10",
        ]
        records = [_burst(d) for d in GAPPED]
        with patch("skyinsar.openeo_client.query_burst_acquisitions", return_value=records):
            with pytest.raises(SystemExit) as ei:
                main([*argv, "--max-credits", "20"])
            assert ei.value.code == 2
            assert "Error [SUBMIT-OVER-BUDGET]" in capsys.readouterr().err
            main(argv)
        out = capsys.readouterr().out
        assert "Network: 6 dates" in out and "bridge" in out and "1 group" in out
        assert "Credits: about" in out and "10.00 per pair, from --credits-per-pair" in out
        assert "rough, range " in out

    def test_cli_no_bridge_warns_about_open_gap(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        argv = [
            "submit", "--start", "2026-01-01", "--end", "2026-04-01",
            "--bbox", *map(str, BBOX), "--track", "1", "--burst-id", "123456",
            "--sub-swath", "IW2", "--manifest", str(tmp_path / "jobs.json"), "--dry-run",
            "--no-bridge",
        ]
        with patch("skyinsar.openeo_client.query_burst_acquisitions",
                   return_value=[_burst(d) for d in GAPPED]):
            main(argv)
        out = capsys.readouterr().out
        assert "2 groups" in out and "is not bridged (--no-bridge)" in out
        assert "Credits: about" in out and "built-in defaults" in out and "range" in out


class TestReviewFixes:
    def test_second_distinct_bridge_across_the_cut(self):
        dates, _, plan = _plan([0, 12, 24, 60, 72, 84], max_bridge_days=48)
        d = _dates([0, 12, 24, 60, 72, 84])
        cut = [
            p for p in plan["bridge_pairs"] if p[0] in d[:3] and p[1] in d[3:]
        ]
        assert [d[2], d[3]] in cut and len(cut) == 2  # (24,60) plus a 48-day one
        assert all(_days_between(a, b) <= 48 for a, b in cut)

    def test_single_pair_cut_when_second_does_not_fit(self):
        _, _, plan = _plan([0, 12, 24, 60, 72, 84], max_bridge_days=36)
        cut = [p for p in plan["bridge_pairs"] if p[0] <= "2026-01-25" < p[1]]
        assert len(cut) == 1

    def test_bridge_limit_is_not_raised_by_baseline(self):
        # baseline 36 would admit a 36-day bridge, but --max-bridge-days 24 must hold
        _, _, plan = _plan([0, 12, 24, 60, 72, 84], max_baseline=36, max_bridge_days=24)
        s = plan["summary"]
        assert s["max_bridge_days"] == 24 and s["max_baseline_days"] == 36
        assert all(_days_between(a, b) <= 24 for a, b in plan["bridge_pairs"])
        assert any("below --max-temporal-baseline" in w for w in s["warnings"])

    def test_no_warning_when_bridge_limit_covers_baseline(self):
        _, _, plan = _plan([0, 12, 24, 60, 72, 84])
        assert plan["summary"]["warnings"] == []

    def test_plan_pairs_bridges_before_no_pairs_error(self):
        # 36-day spacing, baseline 24: no regular pair, bridging connects all three
        dates = ["2026-01-01", "2026-02-06", "2026-03-14"]
        pairs, _, _, plan = api._plan_pairs(
            dates, 24, 2, None, bridge=True, max_bridge_days=48
        )
        assert len(pairs) >= 2 and plan["components"] == 1
        assert plan["num_regular_pairs"] == 0
        with pytest.raises(SkyInsarError) as ei:
            api._plan_pairs(dates, 24, 2, None, bridge=False)
        assert ei.value.code == "INPUT-NO-PAIRS"
        with pytest.raises(SkyInsarError) as ei:
            api._plan_pairs(dates, 24, 2, None, bridge=True, max_bridge_days=30)
        assert ei.value.code == "INPUT-NO-PAIRS"


def _days_between(a, b):
    return abs((date.fromisoformat(b) - date.fromisoformat(a)).days)


def _write_costs(path, cost, pairs=4):
    path.write_text(
        json.dumps({"request": {}, "jobs": [{"pairs_count": pairs, "costs": cost}]}),
        encoding="utf-8",
    )


class TestZeroRateAndDiscovery:
    def test_zero_cost_manifest_is_unknown_not_zero(self, tmp_path, monkeypatch):
        from skyinsar.selection import credits_per_pair

        assert credits_per_pair({"jobs": [{"pairs_count": 4, "costs": 0.0}]}) is None
        # a zero-cost job is skipped, the others still give a rate
        mixed = {"jobs": [{"pairs_count": 4, "costs": 0.0}, {"pairs_count": 2, "costs": 6.0}]}
        assert credits_per_pair(mixed) == 3.0
        _write_costs(tmp_path / "jobs_queued.json", 0.0)
        res = _submit(tmp_path, monkeypatch)
        # a 0.0 manifest is no reference: the default model applies, never an estimate of 0
        assert res["network_plan"]["credits_source"] == "default"
        assert res["network_plan"]["credits_estimate"] > 0

    def test_zero_manifest_is_skipped_for_the_next_one(self, tmp_path):
        import os

        _write_costs(tmp_path / "jobs_a.json", 8.0)
        _write_costs(tmp_path / "jobs_b.json", 0.0)  # newer, but unusable
        os.utime(tmp_path / "jobs_a.json", (1, 1))
        rate, src = api._credit_rate(None, None, search_dirs=[tmp_path])
        assert rate == 2.0 and "jobs_a.json" in src

    def test_suggest_and_submit_discover_the_same_rate(self, tmp_path, monkeypatch):
        sub = tmp_path / "sub"
        sub.mkdir()
        _write_costs(sub / "jobs_hist.json", 20.0)  # history only next to the manifest
        monkeypatch.chdir(tmp_path)
        manifest = sub / "jobs.json"
        assert api._discover_rate(None, None, manifest) == (
            5.0, f"manifest:{(sub / 'jobs_hist.json').resolve()}"
        )
        # the manifest being overwritten is never the source
        _write_costs(manifest, 100.0)
        rate, src = api._discover_rate(None, None, manifest)
        assert rate == 5.0 and "jobs_hist.json" in src
        # per-direction files of a suggested submission are excluded too
        _write_costs(sub / "jobs_asc.json", 500.0)
        rate, _ = api._discover_rate(None, None, manifest)
        assert rate == 5.0
        # no manifest: working directory only
        assert api._discover_rate(None, None, None) == (None, None)

    def test_suggest_submission_uses_manifest_folder(self, tmp_path, monkeypatch):
        sub = tmp_path / "sub"
        sub.mkdir()
        _write_costs(sub / "jobs_hist.json", 20.0)
        monkeypatch.chdir(tmp_path)
        records = [_burst(d) for d in GAPPED]
        with patch("skyinsar.openeo_client.query_burst_acquisitions", return_value=records):
            prop = api.suggest_submission(
                bbox=BBOX, start="2026-01-01", end="2026-04-01", direction="ascending",
                manifest=sub / "jobs.json",
            )
        assert prop["credits_per_pair"] == 5.0
        plan = prop["plans"][0]
        assert plan["credits_estimate"] == pytest.approx(
            _per_job_estimate(5.0, 4, plan["group_sizes"])
        )
        assert plan["credits_low"] < plan["credits_estimate"] < plan["credits_high"]


def _per_job_estimate(rate, ref_pairs, group_sizes):
    """Per-job estimate from a one-job reference of ``ref_pairs`` pairs at ``rate`` per pair."""
    from skyinsar.selection import CREDIT_JOB_OVERHEAD

    scale = rate * ref_pairs / (CREDIT_JOB_OVERHEAD + ref_pairs)
    return scale * sum(CREDIT_JOB_OVERHEAD + n for n in group_sizes)


class TestCreditModel:
    """Per-job credit model on synthetic manifests."""

    @staticmethod
    def _jobs(sizes, scale):
        from skyinsar.selection import CREDIT_JOB_OVERHEAD

        return {"jobs": [
            {"pairs_count": n, "costs": scale * (CREDIT_JOB_OVERHEAD + n)} for n in sizes
        ]}

    def test_scale_recovered_and_failed_jobs_skipped(self):
        from skyinsar.selection import credit_scale

        m = self._jobs([6, 6, 3], 2.0)
        m["jobs"].append({"pairs_count": 6, "costs": 500.0, "superseded_by": ["x"]})
        m["jobs"].append({"pairs_count": 6, "costs": 0.0})
        m["jobs"].append({"pairs_count": 6})
        assert credit_scale(m) == pytest.approx(2.0)
        assert credit_scale({"jobs": [{"pairs_count": 4, "costs": 0.0}]}) is None

    def test_few_pair_job_costs_more_per_pair(self):
        from skyinsar.selection import estimate_credits

        one = estimate_credits([12], scale=2.0)["estimate"]
        two = estimate_credits([6, 6], scale=2.0)["estimate"]
        assert two > one

    def test_models_and_ranges(self):
        from skyinsar.selection import (
            CREDIT_DEFAULT_RANGE,
            CREDIT_DEFAULT_SCALE,
            CREDIT_JOB_OVERHEAD,
            CREDIT_REFERENCE_RANGE,
            estimate_credits,
        )

        ref = estimate_credits([6, 5], scale=2.0)
        assert ref["model"] == "per-job"
        assert ref["estimate"] == pytest.approx(2.0 * (2 * CREDIT_JOB_OVERHEAD + 11))
        assert ref["low"] == pytest.approx(ref["estimate"] * CREDIT_REFERENCE_RANGE[0])
        assert ref["high"] == pytest.approx(ref["estimate"] * CREDIT_REFERENCE_RANGE[1])
        flat = estimate_credits([6, 5], rate=3.0)
        assert flat["model"] == "per-pair" and flat["estimate"] == pytest.approx(33.0)
        dflt = estimate_credits([6, 5])
        assert dflt["model"] == "default"
        assert dflt["estimate"] == pytest.approx(
            CREDIT_DEFAULT_SCALE * (2 * CREDIT_JOB_OVERHEAD + 11)
        )
        assert dflt["low"] == pytest.approx(dflt["estimate"] * CREDIT_DEFAULT_RANGE[0])
        assert dflt["high"] == pytest.approx(dflt["estimate"] * CREDIT_DEFAULT_RANGE[1])

    def test_submit_with_reference_uses_per_job_form(self, tmp_path, monkeypatch):
        ref = tmp_path / "ref.json"
        ref.write_text(json.dumps({"request": {}, **self._jobs([6, 6, 5], 1.5)}), encoding="utf-8")
        plan = _submit(tmp_path, monkeypatch, credit_reference=ref)["network_plan"]
        assert plan["credits_model"] == "per-job"
        assert plan["credits_source"] == f"reference:{ref.resolve()}" or "ref.json" in (
            plan["credits_source"]
        )
        assert plan["credits_low"] < plan["credits_estimate"] < plan["credits_high"]
