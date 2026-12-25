# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""AOI inputs, burst ranking and the suggest + confirm submit flow (no network)."""

from __future__ import annotations

import io
import json
from datetime import date, timedelta
from unittest.mock import patch

import pytest

import skyinsar
from skyinsar import selection
from skyinsar.cli import main
from skyinsar.constants import EXIT_USAGE

BBOX = ("10.3", "44.8", "10.6", "45.0")  # 0.3 x 0.2 degrees


def _fp(w=10.0, s=44.5, e=11.0, n=45.2):
    return {
        "type": "Polygon",
        "coordinates": [[[w, s], [e, s], [e, n], [w, n], [w, s]]],
    }


def _dates(step: int, n: int = 6, first: str = "2025-11-25") -> list[str]:
    d0 = date.fromisoformat(first)
    return [(d0 + timedelta(days=step * i)).isoformat() for i in range(n)]


def _records(burst_id, dates, *, track=1, swath="IW2", direction="ASCENDING", fp=None):
    return [
        {
            "BeginningDateTime": f"{d}T15:35:21.0Z",
            "RelativeOrbitNumber": track,
            "BurstId": burst_id,
            "SwathIdentifier": swath,
            "PlatformSerialIdentifier": "A",
            "OrbitDirection": direction,
            "GeoFootprint": fp or _fp(),
        }
        for d in dates
    ]


def _three_ascending():
    """100% cov / gap 24, 96% cov / gap 12, 80% cov / gap 6."""
    return (
        _records(101, _dates(24), fp=_fp(10.0, 44.5, 11.0, 45.001))  # AOI on its north edge
        + _records(102, _dates(12), fp=_fp(10.0, 44.5, 11.0, 44.992))
        + _records(103, _dates(6), fp=_fp(10.0, 44.5, 11.0, 44.96))
    )


def _search_args(*extra):
    return ["search", "--start", "2025-11-20", "--end", "2026-05-20", "--bbox", *BBOX, *extra]


def _burst(**kw):
    base = {"track": 1, "direction": "ASCENDING", "swath": "IW2", "burst_id": 1,
            "coverage_pct": 100.0, "dates": _dates(12)}
    base.update(kw)
    return base


@pytest.fixture
def catalogue():
    def use(records):
        return patch("skyinsar.openeo_client.query_burst_acquisitions", return_value=records)

    return use


# --------------------------------------------------------------------------- ranking


class TestRanking:
    def test_max_gap_days(self):
        assert selection.max_gap_days(["2025-01-01", "2025-01-13", "2025-02-06"]) == 24
        assert selection.max_gap_days(["2025-01-01"]) is None
        assert selection.max_gap_days(["2025-01-01", "2025-01-01"]) is None

    def test_coverage_tie_window_prefers_smaller_gap(self):
        bursts = [
            _burst(burst_id=1, coverage_pct=100.0, dates=_dates(24)),
            _burst(burst_id=2, coverage_pct=96.0, dates=_dates(12)),
            _burst(burst_id=3, coverage_pct=80.0, dates=_dates(6)),
        ]
        ranked = skyinsar.rank_bursts(bursts)  # default tie window: 5 points
        assert [b["burst_id"] for b in ranked] == [2, 1, 3]
        assert [b["rank"] for b in ranked] == [1, 2, 3]
        assert [b["best"] for b in ranked] == [True, False, False]
        assert ranked[0]["max_gap_days"] == 12 and ranked[0]["date_count"] == 6

    def test_tie_window_is_adjustable(self):
        bursts = [
            _burst(burst_id=1, coverage_pct=100.0, dates=_dates(24)),
            _burst(burst_id=2, coverage_pct=96.0, dates=_dates(12)),
        ]
        assert skyinsar.rank_bursts(bursts, coverage_tie=3)[0]["burst_id"] == 1
        assert skyinsar.rank_bursts(bursts, coverage_tie=4)[0]["burst_id"] == 2
        with pytest.raises(skyinsar.UsageError):
            skyinsar.rank_bursts(bursts, coverage_tie=-1)
        with pytest.raises(skyinsar.UsageError):
            skyinsar.rank_bursts(bursts, min_coverage=101)

    def test_more_dates_breaks_equal_gaps(self):
        bursts = [
            _burst(burst_id=1, dates=_dates(12, n=4)),
            _burst(burst_id=2, dates=_dates(12, n=8)),
        ]
        assert skyinsar.rank_bursts(bursts)[0]["burst_id"] == 2

    def test_ew_and_single_date_are_listed_but_never_suggested(self):
        bursts = [
            _burst(burst_id=1, swath="EW1", dates=_dates(6)),
            _burst(burst_id=2, swath="IW1", coverage_pct=60.0, dates=_dates(24)),
            _burst(burst_id=3, swath="IW3", dates=_dates(12, n=1)),
        ]
        ranked = skyinsar.rank_bursts(bursts)
        by_id = {b["burst_id"]: b for b in ranked}
        assert by_id[2]["best"] and by_id[2]["rank"] == 1
        assert by_id[1]["rank"] is None and not by_id[1]["best"]
        assert by_id[3]["rank"] is None and not by_id[3]["best"]
        assert len(ranked) == 3  # still listed
        only_ew = skyinsar.rank_bursts([_burst(swath="EW2")])
        assert not any(b["best"] for b in only_ew)

    def test_directions_are_ranked_separately(self):
        bursts = [
            _burst(burst_id=1, direction="DESCENDING", coverage_pct=70.0),
            _burst(burst_id=2, direction="ASCENDING", coverage_pct=90.0),
            _burst(burst_id=3, direction="DESCENDING", coverage_pct=90.0, dates=_dates(24)),
        ]
        ranked = skyinsar.rank_bursts(bursts)
        assert [b["direction"] for b in ranked] == ["ASCENDING", "DESCENDING", "DESCENDING"]
        assert [b["burst_id"] for b in ranked if b["best"]] == [2, 3]
        assert [b["rank"] for b in ranked] == [1, 1, 2]

    def test_low_coverage_flag_uses_min_coverage(self):
        ranked = skyinsar.rank_bursts([_burst(coverage_pct=84.0)])
        assert ranked[0]["low_coverage"] is True
        ranked = skyinsar.rank_bursts([_burst(coverage_pct=84.0)], min_coverage=80)
        assert ranked[0]["low_coverage"] is False

    def test_manifest_paths(self):
        assert selection.manifest_paths("a/jobs.json", ["ASCENDING"])["ASCENDING"].name == (
            "jobs.json"
        )
        both = selection.manifest_paths("jobs.json", ["ASCENDING", "DESCENDING"])
        assert both["ASCENDING"].name == "jobs_asc.json"
        assert both["DESCENDING"].name == "jobs_dsc.json"


# --------------------------------------------------------------------------- AOI inputs


class TestAoi:
    def test_exactly_one_input(self):
        with pytest.raises(skyinsar.UsageError) as none:
            selection.resolve_aoi()
        assert none.value.code == "INPUT-AOI"
        with pytest.raises(skyinsar.UsageError) as two:
            selection.resolve_aoi(bbox=(1, 2, 3, 4), point=(1, 2))
        assert two.value.code == "INPUT-AOI"
        with pytest.raises(skyinsar.UsageError) as bad_bbox:
            selection.resolve_aoi(bbox=(10, 5, 9, 6))
        assert bad_bbox.value.code == "INPUT-BBOX"
        with pytest.raises(skyinsar.UsageError):
            selection.resolve_aoi(point=(200, 0))

    def test_point_coverage_is_all_or_nothing(self, catalogue):
        inside = _records(1, _dates(12))
        outside = _records(2, _dates(12), fp=_fp(20.0, 50.0, 21.0, 51.0))
        with catalogue(inside + outside):
            res = skyinsar.search(point=(10.4, 44.9), start="2025-11-20", end="2026-05-20")
        cov = {b["burst_id"]: b["coverage_pct"] for b in res["bursts"]}
        assert cov == {1: 100.0, 2: 0.0}
        assert res["aoi"]["type"] == "point" and res["aoi"]["point"] == [10.4, 44.9]
        assert [b["burst_id"] for b in res["bursts"] if b["best"]] == [1]

    def test_point_wkt_is_a_point(self):
        aoi = selection.resolve_aoi(point=(10.4, 44.9))
        assert selection.aoi_wkt(aoi).upper().startswith("POINT")

    def test_geojson_polygon_feature_collection(self, tmp_path, catalogue):
        poly = {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "properties": {},
                    "geometry": {
                        "type": "Polygon",
                        # clockwise on purpose: orientation is normalised
                        "coordinates": [
                            [[10.3, 44.8], [10.3, 45.0], [10.6, 45.0], [10.6, 44.8], [10.3, 44.8]]
                        ],
                    },
                }
            ],
        }
        path = tmp_path / "aoi.geojson"
        path.write_text(json.dumps(poly), encoding="utf-8")
        half = _records(1, _dates(12), fp=_fp(10.0, 44.5, 10.45, 45.2))  # west half
        with catalogue(half):
            res = skyinsar.search(aoi=path, start="2025-11-20", end="2026-05-20")
        assert res["bursts"][0]["coverage_pct"] == pytest.approx(50.0, abs=0.1)
        assert res["aoi"]["type"] == "geojson" and res["aoi"]["file"] == str(path)
        assert res["aoi"]["geometry"]["type"] == "Polygon"

    def test_geojson_multipolygon_bare_geometry_and_rejections(self, tmp_path):
        multi = {
            "type": "MultiPolygon",
            "coordinates": [
                [[[10.0, 44.0], [10.1, 44.0], [10.1, 44.1], [10.0, 44.1], [10.0, 44.0]]],
                [[[11.0, 44.0], [11.1, 44.0], [11.1, 44.1], [11.0, 44.1], [11.0, 44.0]]],
            ],
        }
        ok = tmp_path / "m.geojson"
        ok.write_text(json.dumps(multi), encoding="utf-8")
        rec = selection.resolve_aoi(aoi=ok)
        assert rec["geometry"]["type"] == "MultiPolygon"
        assert "MULTIPOLYGON" in selection.aoi_wkt(rec).upper()

        pt = tmp_path / "p.geojson"
        pt.write_text(json.dumps({"type": "Point", "coordinates": [1, 2]}), encoding="utf-8")
        for bad in (pt, tmp_path / "missing.geojson"):
            with pytest.raises(skyinsar.UsageError) as exc:
                selection.resolve_aoi(aoi=bad)
            assert exc.value.code == "INPUT-AOI"
        broken = tmp_path / "b.geojson"
        broken.write_text("{nope", encoding="utf-8")
        with pytest.raises(skyinsar.UsageError):
            selection.resolve_aoi(aoi=broken)


# --------------------------------------------------------------------------- search output


class TestSearchOutput:
    def test_table_marks_best_and_prints_commands(self, catalogue, capsys):
        records = _three_ascending() + _records(
            201, _dates(12), track=2, direction="DESCENDING"
        )
        with catalogue(records):
            main(_search_args())
        out = capsys.readouterr().out
        lines = out.splitlines()
        header = next(ln for ln in lines if "BurstId" in ln)
        assert header.split()[0] == "Best" and "MaxGap" in header and "Cov%" in header
        h = lines.index(header)
        note = next(i for i, ln in enumerate(lines) if ln.startswith("* suggested burst"))
        rows = lines[h + 1 : note]
        starred = [ln for ln in rows if ln.split()[0] == "*"]
        assert len(starred) == 2  # one per direction
        assert "102" in starred[0] and "201" in starred[1]
        # rows sorted by direction, then rank
        assert [int(ln.split()[-5]) for ln in rows] == [102, 101, 103, 201]
        nxt = [ln for ln in lines if ln.startswith("Next: ")]
        assert len(nxt) == 1
        assert nxt[0].startswith("Next: skyinsar submit --bbox 10.3 44.8 10.6 45.0")
        assert "--start 2025-11-20 --end 2026-05-20 -m jobs.json" in nxt[0]
        assert "--burst-id" not in out
        assert "best coverage, then edge margin, then shortest gap" in lines[note]

    def test_single_direction_uses_plain_manifest_name(self, catalogue, capsys):
        with catalogue(_three_ascending()):
            main(_search_args())
        out = capsys.readouterr().out
        assert "-m jobs.json" in out and "jobs_asc.json" not in out

    def test_json_has_rank_best_and_gap(self, catalogue, capsys, tmp_path):
        geo = tmp_path / "b.geojson"
        with catalogue(_three_ascending()):
            main(_search_args("--json", "--geojson", str(geo)))
        payload = json.loads(capsys.readouterr().out)
        bursts = payload["bursts"]
        assert [b["burst_id"] for b in bursts] == [102, 101, 103]
        assert [b["rank"] for b in bursts] == [1, 2, 3]
        assert [b["best"] for b in bursts] == [True, False, False]
        assert [b["max_gap_days"] for b in bursts] == [12, 24, 6]
        assert payload["ranking"] == {"coverage_tie": 5.0, "min_coverage": 90.0}
        assert payload["aoi"]["type"] == "bbox"
        props = [
            f["properties"] for f in json.loads(geo.read_text())["features"]
            if f["properties"]["role"] == "burst"
        ]
        assert {p["burst_id"]: p["best"] for p in props}[102] is True

    def test_ranking_options_change_the_suggestion(self, catalogue, capsys):
        with catalogue(_three_ascending()):
            main(_search_args("--json", "--coverage-tie", "3"))
        best = [b for b in json.loads(capsys.readouterr().out)["bursts"] if b["best"]]
        assert [b["burst_id"] for b in best] == [101]

    def test_point_and_aoi_options_reach_search(self, catalogue, capsys):
        with catalogue(_records(1, _dates(12))):
            main(["search", "--start", "2025-11-20", "--end", "2026-05-20",
                  "--point", "10.4", "44.9"])
        out = capsys.readouterr().out
        assert "100%" in out and "--point 10.4 44.9" in out
        with pytest.raises(SystemExit) as exc:
            main(["search", "--start", "2025-11-20", "--end", "2026-05-20",
                  "--point", "10.4", "44.9", "--bbox", *BBOX])
        assert exc.value.code == EXIT_USAGE
        with pytest.raises(SystemExit) as exc2:
            main(["search", "--start", "2025-11-20", "--end", "2026-05-20"])
        assert exc2.value.code == EXIT_USAGE

    def test_api_search_result(self, catalogue):
        with catalogue(_three_ascending()):
            res = skyinsar.search(bbox=[float(v) for v in BBOX], start="2025-11-20",
                                  end="2026-05-20", coverage_tie=3, min_coverage=95)
        assert res["ranking"] == {"coverage_tie": 3.0, "min_coverage": 95.0}
        assert [b["burst_id"] for b in res["bursts"] if b["best"]] == [101]
        assert all("geofootprint" not in b for b in res["bursts"])
        json.dumps(res)


# --------------------------------------------------------------------------- submit flow


def _submit_args(manifest, *extra, aoi=("--bbox", *BBOX)):
    return ["submit", "--start", "2025-11-20", "--end", "2026-05-20", *aoi,
            "--manifest", str(manifest), *extra]


class _FakeStdin(io.StringIO):
    def __init__(self, tty: bool):
        super().__init__("")
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


@pytest.fixture
def backend():
    """Patch login and job creation; yields the mock of submit_job_groups."""
    with (
        patch("skyinsar.openeo_client.connect_and_auth") as auth,
        patch(
            "skyinsar.openeo_client.submit_job_groups", return_value=[{"job_id": "j-1"}]
        ) as sub,
    ):
        sub.auth = auth
        yield sub


class TestSuggestedSubmit:
    def test_yes_submits_suggested_burst_and_records_selection(
        self, catalogue, backend, tmp_path, capsys
    ):
        manifest = tmp_path / "jobs.json"
        with catalogue(_three_ascending()):
            main(_submit_args(manifest, "--yes", "--min-coverage", "90"))
        out = capsys.readouterr().out
        assert "Ascending: track 1, IW2, burst 102 (coverage 96%, 6 dates, max gap 12 days)" in out
        assert "9 pairs in 2 jobs -> " in out
        assert "Credits: about" in out and "built-in defaults" in out and "range" in out
        assert "BurstId" not in out  # the table is not repeated
        assert "Submitted 1 job (9 pairs) -> " in out
        backend.assert_called_once()
        kwargs = backend.call_args.kwargs
        request = kwargs["request"]
        assert request["burst_id"] == 102 and request["sub_swath"] == "IW2"
        sel = request["selection"]
        assert sel["method"] == "suggested" and sel["confirmation"] == "yes"
        assert sel["ranking"] == {"coverage_tie": 5.0, "min_coverage": 90.0}
        assert sel["chosen"]["burst_id"] == 102 and sel["chosen"]["max_gap_days"] == 12
        assert [c["burst_id"] for c in sel["candidates"]] == [102, 101, 103]
        assert sel["timestamp"]
        # pairs come from the same code as a manual submission
        assert len(request["pairs"]) == 5 + 4  # connections=2 over 6 dates, baseline 24
        assert kwargs["manifest_path"] == manifest

    def test_dry_run_writes_manifest_with_all_parameters(self, catalogue, tmp_path, capsys):
        manifest = tmp_path / "jobs.json"
        with catalogue(_three_ascending()):
            main(_submit_args(manifest, "--dry-run", "--rlooks", "3", "--connections", "1",
                              "--max-pairs-per-job", "4", "--max-temporal-baseline", "30"))
        assert "Dry run" in capsys.readouterr().out
        doc = json.loads(manifest.read_text())
        req = doc["request"]
        for key in ("start", "end", "bbox", "aoi", "polarisation", "track", "burst_id",
                    "sub_swath", "max_temporal_baseline", "connections", "max_pairs_per_job",
                    "rlooks", "alooks", "coh_window_rg", "coh_window_az", "process_id",
                    "process_namespace", "skyinsar_version", "selection"):
            assert key in req, key
        assert req["rlooks"] == 3 and req["connections"] == 1 and req["max_pairs_per_job"] == 4
        assert req["skyinsar_version"] == skyinsar.__version__
        assert req["aoi"]["type"] == "bbox" and req["aoi"]["bbox"] == [10.3, 44.8, 10.6, 45.0]
        assert req["selection"]["confirmation"] == "dry-run"
        assert req["selection"]["method"] == "suggested"

    def test_low_coverage_refuses_yes_alone(self, catalogue, backend, tmp_path, capsys):
        records = _records(1, _dates(12), fp=_fp(10.0, 44.5, 11.0, 44.96))  # 80%
        manifest = tmp_path / "jobs.json"
        with catalogue(records):
            with pytest.raises(SystemExit) as exc:
                main(_submit_args(manifest, "--yes"))
        assert exc.value.code == EXIT_USAGE
        err = capsys.readouterr().err
        assert "SUBMIT-LOW-COVERAGE" in err and "--min-coverage" in err
        backend.assert_not_called()
        backend.auth.assert_not_called()
        assert not manifest.exists()

        with catalogue(records):  # lowering the threshold explicitly is accepted
            main(_submit_args(manifest, "--yes", "--min-coverage", "75"))
        backend.assert_called_once()

    def test_low_coverage_does_not_block_manual_burst_or_dry_run(
        self, catalogue, backend, tmp_path
    ):
        records = _records(1, _dates(12), fp=_fp(10.0, 44.5, 11.0, 44.96))
        with catalogue(records):
            main(_submit_args(tmp_path / "a.json", "--dry-run"))
            main(_submit_args(tmp_path / "b.json", "--track", "1", "--burst-id", "1",
                              "--sub-swath", "IW2"))
        backend.assert_called_once()

    def test_non_tty_without_yes_is_refused(self, catalogue, backend, tmp_path, capsys,
                                            monkeypatch):
        monkeypatch.setattr("sys.stdin", _FakeStdin(tty=False))
        with catalogue(_three_ascending()):
            with pytest.raises(SystemExit) as exc:
                main(_submit_args(tmp_path / "jobs.json"))
        assert exc.value.code == EXIT_USAGE
        err = capsys.readouterr().err
        assert "SUBMIT-CONFIRM-REQUIRED" in err and "--yes" in err and "--dry-run" in err
        backend.assert_not_called()

    @pytest.mark.parametrize("answer,expected", [("y", True), ("yes", True), ("", False),
                                                 ("n", False), ("anything", False)])
    def test_interactive_prompt(self, catalogue, backend, tmp_path, capsys, monkeypatch,
                                answer, expected):
        monkeypatch.setattr("sys.stdin", _FakeStdin(tty=True))
        monkeypatch.setattr("builtins.input", lambda *a: answer)
        manifest = tmp_path / "jobs.json"
        with catalogue(_three_ascending()):
            code = None
            try:
                main(_submit_args(manifest))
            except SystemExit as exc:  # pragma: no cover - EXIT_OK does not exit
                code = exc.code
        assert code is None
        captured = capsys.readouterr()
        assert "Submit? [y/N]" in captured.err
        if expected:
            backend.assert_called_once()
            sel = backend.call_args.kwargs["request"]["selection"]
            assert sel["confirmation"] == "interactive"
        else:
            backend.assert_not_called()
            backend.auth.assert_not_called()
            assert "Nothing submitted" in captured.out

    def test_direction_both_uses_suffixed_manifests(self, catalogue, tmp_path, capsys):
        records = _three_ascending() + _records(
            201, _dates(12), track=2, direction="DESCENDING"
        )
        manifest = tmp_path / "jobs.json"
        with catalogue(records):
            main(_submit_args(manifest, "--dry-run"))
        out = capsys.readouterr().out
        assert "Ascending: track 1" in out and "Descending: track 2" in out
        assert not manifest.exists()
        asc = json.loads((tmp_path / "jobs_asc.json").read_text())["request"]
        dsc = json.loads((tmp_path / "jobs_dsc.json").read_text())["request"]
        assert asc["burst_id"] == 102 and asc["direction"] == "ascending"
        assert dsc["burst_id"] == 201 and dsc["direction"] == "descending"

    def test_single_direction_and_only_available_direction_keep_plain_name(
        self, catalogue, tmp_path
    ):
        records = _three_ascending() + _records(
            201, _dates(12), track=2, direction="DESCENDING"
        )
        with catalogue(records):
            main(_submit_args(tmp_path / "d.json", "--dry-run", "--direction", "descending"))
        assert json.loads((tmp_path / "d.json").read_text())["request"]["burst_id"] == 201
        with catalogue(_three_ascending()):  # both requested, only ascending exists
            main(_submit_args(tmp_path / "e.json", "--dry-run"))
        assert (tmp_path / "e.json").is_file()

    def test_existing_manifest_needs_overwrite(self, catalogue, tmp_path):
        manifest = tmp_path / "jobs.json"
        manifest.write_text("{}", encoding="utf-8")
        with catalogue(_three_ascending()):
            with pytest.raises(SystemExit) as exc:
                main(_submit_args(manifest, "--dry-run"))
            assert exc.value.code == 3
            main(_submit_args(manifest, "--dry-run", "--overwrite"))

    def test_no_candidate_and_missing_options(self, catalogue, tmp_path, capsys):
        with catalogue(_records(1, _dates(12), swath="EW1")):
            with pytest.raises(SystemExit) as exc:
                main(_submit_args(tmp_path / "jobs.json", "--dry-run"))
        assert exc.value.code == EXIT_USAGE
        assert "SUBMIT-NO-CANDIDATE" in capsys.readouterr().err
        with pytest.raises(SystemExit) as exc2:  # partial manual selection
            main(_submit_args(tmp_path / "jobs.json", "--track", "1"))
        assert exc2.value.code == EXIT_USAGE
        assert "SUBMIT-ARGS-MISSING" in capsys.readouterr().err
        with pytest.raises(SystemExit) as exc3:  # --direction with a manual burst
            main(_submit_args(tmp_path / "jobs.json", "--track", "1", "--burst-id", "1",
                              "--sub-swath", "IW2", "--direction", "ascending"))
        assert exc3.value.code == EXIT_USAGE

    def test_many_rows_show_only_suggested_with_hint(self, catalogue, tmp_path, capsys):
        records = _three_ascending()
        for i in range(20):
            records += _records(300 + i, _dates(12, n=3), fp=_fp(10.0, 44.5, 11.0, 44.9))
        with catalogue(records):
            main(_submit_args(tmp_path / "jobs.json", "--dry-run"))
        out = capsys.readouterr().out
        assert "All bursts: skyinsar search" in out
        assert "  303 " not in out and "BurstId" not in out

    def test_credit_reference_gives_an_estimate(self, catalogue, tmp_path, capsys):
        ref = tmp_path / "ref.json"
        ref.write_text(json.dumps({"request": {}, "jobs": [
            {"job_id": "a", "pairs_count": 4, "costs": 8.0},
            {"job_id": "b", "pairs_count": 6, "costs": 12.0},
            {"job_id": "c", "pairs_count": 6},  # no costs: ignored
            {"job_id": "d", "pairs_count": 6, "costs": 99.0, "superseded_by": "e"},
        ]}), encoding="utf-8")
        with catalogue(_three_ascending()):
            main(_submit_args(tmp_path / "jobs.json", "--dry-run",
                              "--credit-reference", str(ref)))
        out = capsys.readouterr().out
        # scale 20 / (2.25 + 4 + 2.25 + 6) per pair-equivalent, jobs of 5 and 4 pairs
        assert "Credits: about 19 (rough, range " in out and "2.00 per pair" in out
        assert "ref.json" in out

    def test_json_output_is_pure_stdout(self, catalogue, backend, tmp_path, capsys):
        with catalogue(_three_ascending()):
            main(_submit_args(tmp_path / "jobs.json", "--yes", "--json"))
        captured = capsys.readouterr()
        payload = json.loads(captured.out)
        assert payload["ok"] and payload["mode"] == "suggested" and payload["submitted"]
        assert payload["confirmation"] == "yes"
        assert payload["plans"][0]["burst_id"] == 102
        assert "Ascending: track 1" in captured.err

    def test_point_aoi_submit_dry_run(self, catalogue, tmp_path):
        with catalogue(_records(1, _dates(12))):
            main(_submit_args(tmp_path / "jobs.json", "--dry-run", aoi=("--point", "10.4", "44.9")))
        req = json.loads((tmp_path / "jobs.json").read_text())["request"]
        assert req["aoi"]["type"] == "point" and req["aoi"]["point"] == [10.4, 44.9]


class TestManualPathUnchanged:
    def test_manual_submission_has_no_prompt_and_records_manual_selection(
        self, catalogue, backend, tmp_path, monkeypatch
    ):
        monkeypatch.setattr("sys.stdin", _FakeStdin(tty=False))
        monkeypatch.setattr(
            "builtins.input", lambda *a: pytest.fail("manual path must not prompt")
        )
        with catalogue(_three_ascending()):
            code = main(_submit_args(tmp_path / "jobs.json", "--track", "1", "--burst-id",
                                     "101", "--sub-swath", "IW2"))
        assert code is None
        sel = backend.call_args.kwargs["request"]["selection"]
        assert sel["method"] == "manual" and sel["confirmation"] == "none"
        assert sel["chosen"]["burst_id"] == 101 and sel["candidates"] is None

    def test_api_submit_with_built_selection(self, catalogue, tmp_path):
        with catalogue(_three_ascending()):
            found = skyinsar.search(bbox=[float(v) for v in BBOX], start="2025-11-20",
                                    end="2026-05-20")
            sel = skyinsar.build_selection(found, found["bursts"][1], confirmation="notebook")
            assert sel["method"] == "manual"  # rank 2 is not the suggested burst
            best = skyinsar.build_selection(found, found["bursts"][0], confirmation="notebook")
            assert best["method"] == "suggested"
            skyinsar.submit(
                manifest=tmp_path / "jobs.json", start="2025-11-20", end="2026-05-20",
                bbox=[float(v) for v in BBOX], track=1, burst_id=102, sub_swath="IW2",
                dry_run=True, selection=best,
            )
        saved = json.loads((tmp_path / "jobs.json").read_text())["request"]["selection"]
        assert saved["confirmation"] == "notebook" and saved["chosen"]["rank"] == 1

    def test_suggest_submission_api(self, catalogue):
        with catalogue(_three_ascending()):
            prop = skyinsar.suggest_submission(
                bbox=[float(v) for v in BBOX], start="2025-11-20", end="2026-05-20",
                direction="ascending",
            )
        plan = prop["plans"][0]
        assert plan["burst_id"] == 102 and plan["num_pairs"] == 9 and plan["num_jobs"] == 2
        assert plan["credits_estimate"] > 0 and prop["missing_directions"] == []
        with catalogue(_three_ascending()):
            with pytest.raises(skyinsar.UsageError) as exc:
                skyinsar.suggest_submission(
                    bbox=[float(v) for v in BBOX], start="2025-11-20", end="2026-05-20",
                    direction="descending",
                )
        assert exc.value.code == "SUBMIT-NO-CANDIDATE"


# ---------------------------------------------------------------------------
# Edge margin
# ---------------------------------------------------------------------------

_AOI_WKT = "POLYGON((10.3 44.8, 10.6 44.8, 10.6 45.0, 10.3 45.0, 10.3 44.8))"


def test_edge_margin_km_distance_to_nearest_boundary():
    # AOI north edge 45.0, footprint north edge 45.04: about 4.4 km (1 deg lat = 111.2 km)
    m = selection.edge_margin_km(_fp(w=10.0, s=44.0, e=11.0, n=45.04), _AOI_WKT)
    assert m == pytest.approx(0.04 * 111.2, abs=0.1)


def test_edge_margin_km_is_zero_when_not_fully_inside():
    assert selection.edge_margin_km(_fp(w=10.0, s=44.0, e=11.0, n=44.95), _AOI_WKT) == 0.0
    assert selection.edge_margin_km(_fp(w=20.0, s=44.0, e=21.0, n=45.5), _AOI_WKT) == 0.0


def test_edge_margin_km_point_and_missing_inputs():
    m = selection.edge_margin_km(_fp(w=10.0, s=44.0, e=11.0, n=45.0), "POINT(10.5 44.5)")
    assert m == pytest.approx(0.5 * 111.3 * 0.713, abs=1.0)  # west side: 0.5 deg of lon at 44.5N
    assert selection.edge_margin_km(None, _AOI_WKT) is None
    assert selection.edge_margin_km(_fp(), None) is None


def _b(burst_id, margin, gap_dates, cov=100.0):
    return {
        "track": 1, "direction": "ASCENDING", "swath": "IW2", "burst_id": burst_id,
        "coverage_pct": cov, "edge_margin_km": margin, "dates": gap_dates, "count": len(gap_dates),
    }


def test_rank_edge_margin_beats_gap_among_coverage_ties():
    centred = _b(1, 6.0, _dates(12))  # larger gaps, AOI well inside
    on_edge = _b(2, 0.5, _dates(6))   # smaller gaps, AOI near the edge
    ranked = selection.rank_bursts([on_edge, centred])
    assert [b["burst_id"] for b in ranked] == [1, 2]
    assert ranked[0]["best"] is True


def test_rank_margins_within_tie_fall_through_to_gap():
    a = _b(1, 5.2, _dates(12))
    b = _b(2, 4.6, _dates(6))  # 0.6 km less margin, within the 1 km tie
    ranked = selection.rank_bursts([a, b])
    assert [x["burst_id"] for x in ranked] == [2, 1]
    # a zero tie makes the margin decisive again
    ranked = selection.rank_bursts([a, b], edge_margin_tie=0.0)
    assert [x["burst_id"] for x in ranked] == [1, 2]


def test_rank_margin_does_not_override_coverage():
    low_cov = _b(1, 20.0, _dates(6), cov=80.0)
    full = _b(2, 0.2, _dates(12), cov=100.0)
    ranked = selection.rank_bursts([low_cov, full])
    assert ranked[0]["burst_id"] == 2


def test_rank_without_margins_is_unchanged():
    a = _b(1, None, _dates(12))
    b = _b(2, None, _dates(6))
    ranked = selection.rank_bursts([a, b])
    assert [x["burst_id"] for x in ranked] == [2, 1]
    with pytest.raises(Exception):
        selection.rank_bursts([a], edge_margin_tie=-1.0)


def test_extract_unique_bursts_records_edge_margin():
    from skyinsar import openeo_client as oc

    recs = _records(7, _dates(6, n=3), fp=_fp(w=10.0, s=44.0, e=11.0, n=45.04))
    out = oc.extract_unique_bursts(recs, aoi_wkt=_AOI_WKT)
    assert out[0]["edge_margin_km"] == pytest.approx(4.5, abs=0.2)
