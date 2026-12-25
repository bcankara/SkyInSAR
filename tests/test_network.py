# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Tests for the interferogram network check of ``skyinsar build``."""

from __future__ import annotations

import json
import logging
import shutil
from types import SimpleNamespace

import pytest

from skyinsar import errors
from skyinsar.network import analyse_network, check_network, find_manifest
from skyinsar.writer import build_stack
from tests.test_writer import _setup_synthetic_stack


def _p(d1, d2):
    return SimpleNamespace(date1=d1.replace("-", ""), date2=d2.replace("-", ""))


def _manifest(path, pairs, *, superseded=()):
    jobs = [{"job_id": "a", "pairs": [list(p) for p in pairs]}]
    jobs += [{"job_id": "old", "pairs": [list(p) for p in superseded], "superseded_by": ["a"]}]
    path.write_text(json.dumps({"request": {}, "jobs": jobs}), encoding="utf-8")
    return path


CHAIN = [
    ("2026-05-02", "2026-05-08"),
    ("2026-05-08", "2026-05-14"),
    ("2026-05-14", "2026-05-20"),
    ("2026-05-02", "2026-05-14"),
    ("2026-05-08", "2026-05-20"),
]


class TestAnalyse:
    def test_connected_network_is_clean(self):
        s = analyse_network(CHAIN, CHAIN)
        assert s["connected"] and len(s["components"]) == 1
        assert s["missing_pairs"] == [] and s["zero_pair_dates"] == []
        assert s["single_pair_dates"] == [] and s["warnings"] == []

    def test_zero_pair_date_at_start(self):
        used = CHAIN[1:3] + CHAIN[4:]
        expected = [*CHAIN, ("2026-04-26", "2026-05-02")]
        # 05-02 loses all pairs, 04-26 has none either
        s = analyse_network([p for p in used if "2026-05-02" not in p], expected)
        assert s["zero_pair_dates"] == ["2026-04-26", "2026-05-02"]
        assert "2026-05-02 has no interferograms; the time series starts at 2026-05-08." in (
            s["warnings"]
        )
        assert any("pairs listed in jobs.json are missing" in w for w in s["warnings"])

    def test_zero_pair_date_in_the_middle_and_end(self):
        expected = [*CHAIN, ("2026-05-20", "2026-05-26")]
        used = [("2026-05-02", "2026-05-08"), ("2026-05-14", "2026-05-20")]
        s = analyse_network(used, expected)
        assert s["zero_pair_dates"] == ["2026-05-26"]
        assert "2026-05-26 has no interferograms; the time series ends at 2026-05-20." in (
            s["warnings"]
        )
        s = analyse_network(
            [("2026-05-02", "2026-05-08"), ("2026-05-14", "2026-05-26")],
            [("2026-05-02", "2026-05-08"), ("2026-05-08", "2026-05-14"),
             ("2026-05-14", "2026-05-26"), ("2026-05-20", "2026-05-26")],
        )
        assert "2026-05-20 has no interferograms; the time series skips this date." in (
            s["warnings"]
        )

    def test_single_pair_dates(self):
        s = analyse_network([("2026-05-02", "2026-05-08"), ("2026-05-08", "2026-05-14")])
        assert s["single_pair_dates"] == ["2026-05-02", "2026-05-14"]
        assert s["expected_pairs"] is None and s["missing_pairs"] is None

    def test_components(self):
        s = analyse_network([("2026-01-01", "2026-01-07"), ("2026-03-01", "2026-03-07"),
                             ("2026-03-07", "2026-03-13")])
        assert not s["connected"]
        assert [(c["first"], c["last"], c["num_dates"]) for c in s["components"]] == [
            ("2026-01-01", "2026-01-07", 2),
            ("2026-03-01", "2026-03-13", 3),
        ]


class TestCheckNetwork:
    def test_missing_pairs_one_component_warns_and_continues(self, tmp_path, caplog):
        mpath = _manifest(tmp_path / "jobs.json", CHAIN, superseded=[("2025-01-01", "2025-01-07")])
        pairs = [_p(*p) for p in CHAIN[:4]]
        with caplog.at_level(logging.WARNING):
            kept, s = check_network(pairs, input_dir=tmp_path, manifest=mpath)
        assert kept == pairs
        assert s["missing_pairs"] == [["2026-05-08", "2026-05-20"]]  # superseded ones ignored
        assert s["connected"] and s["dropped"] is None
        assert any("1 of 5 pairs" in r.message for r in caplog.records)

    def test_disconnected_stops_with_coded_error(self, tmp_path):
        pairs = [_p("2026-01-01", "2026-01-07"), _p("2026-03-01", "2026-03-07"),
                 _p("2026-03-07", "2026-03-13")]
        with pytest.raises(errors.SkyInsarError) as exc:
            check_network(pairs, input_dir=tmp_path)
        assert exc.value.code == "NETWORK-DISCONNECTED"
        msg = str(exc.value)
        assert "2026-01-01 to 2026-01-07 (2 dates" in msg
        assert "2026-03-01 to 2026-03-13 (3 dates" in msg
        assert "submit --retry" in exc.value.hint

    def test_drop_disconnected_keeps_largest(self, tmp_path):
        pairs = [_p("2026-01-01", "2026-01-07"), _p("2026-03-01", "2026-03-07"),
                 _p("2026-03-07", "2026-03-13")]
        kept, s = check_network(pairs, input_dir=tmp_path, drop_disconnected=True)
        assert [(p.date1, p.date2) for p in kept] == [("20260301", "20260307"),
                                                      ("20260307", "20260313")]
        assert s["dropped"] == {
            "dates": ["2026-01-01", "2026-01-07"],
            "pairs": [["2026-01-01", "2026-01-07"]],
        }
        assert s["num_dates"] == 3 and s["connected"]
        assert "2026-01-01" in s["warnings"][0] and "--drop-disconnected" in s["warnings"][0]

    def test_drop_tie_prefers_more_pairs_then_later(self, tmp_path):
        a = [_p("2026-01-01", "2026-01-07"), _p("2026-01-07", "2026-01-13"),
             _p("2026-01-01", "2026-01-13")]
        b = [_p("2026-03-01", "2026-03-07"), _p("2026-03-07", "2026-03-13")]
        kept, _ = check_network([*a, *b], input_dir=tmp_path, drop_disconnected=True)
        assert kept == a  # same dates, more pairs
        c = [_p("2026-05-01", "2026-05-07")]
        d = [_p("2026-02-01", "2026-02-07")]
        kept, _ = check_network([*d, *c], input_dir=tmp_path, drop_disconnected=True)
        assert kept == c  # tie on dates and pairs: the later group

    def test_manifest_discovery(self, tmp_path):
        raw = tmp_path / "raw"
        raw.mkdir()
        assert find_manifest(raw) is None
        m = _manifest(tmp_path / "jobs.json", CHAIN)
        assert find_manifest(raw) == m.resolve()
        _, s = check_network([_p(*p) for p in CHAIN[:3]], input_dir=raw)
        assert len(s["missing_pairs"]) == 2 and s["manifest"] == str(m.resolve())

    def test_explicit_manifest_missing(self, tmp_path):
        with pytest.raises(errors.SkyInsarError) as exc:
            check_network([_p(*CHAIN[0])], input_dir=tmp_path, manifest=tmp_path / "no.json")
        assert exc.value.code == "MANIFEST-MISSING"


def test_build_stack_records_network_and_stops_when_disconnected(
    tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
):
    raw, orbit_dir, dem, _ = _setup_synthetic_stack(
        tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof, crs="EPSG:4326"
    )
    _manifest(
        tmp_path / "jobs.json",
        [("2025-11-25", "2025-12-01"), ("2025-11-25", "2025-12-07"),
         ("2025-12-01", "2025-12-07"), ("2025-12-07", "2025-12-13")],
    )
    out = tmp_path / "out"
    res = build_stack(raw, out, dem=dem, orbit_dir=orbit_dir, offline=True)
    net = res["record"]["network"]
    assert net["missing_pairs"] == [["2025-12-07", "2025-12-13"]]
    assert net["zero_pair_dates"] == ["2025-12-13"]
    assert net["connected"] and net["num_pairs"] == 3
    on_disk = json.loads((out / "skyinsar_build.json").read_text(encoding="utf-8"))
    assert on_disk["network"] == net

    extra = next(raw.glob("phase_coh_20251125*_20251201*.tif"))
    shutil.copy(extra, raw / "phase_coh_20260101T153521_20260107T153418.tif")
    with pytest.raises(errors.SkyInsarError) as exc:
        build_stack(raw, tmp_path / "out2", dem=dem, orbit_dir=orbit_dir, offline=True)
    assert exc.value.code == "NETWORK-DISCONNECTED"
    assert not (tmp_path / "out2" / "inputs" / "ifgramStack.h5").exists()
