# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Invalid periods and areas stop with a code before any query (no network)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

import skyinsar
from skyinsar import api, provenance, wizard
from skyinsar import openeo_client as oc
from skyinsar.cli import main
from skyinsar.errors import REGISTRY
from skyinsar.selection import resolve_aoi

BBOX = (10.0, 44.0, 10.1, 44.1)
BAD_PERIODS = [
    ("2026-13-01", "2026-12-01", "start"),
    ("abc", "2026-12-01", "start"),
    ("20260101", "2026-12-01", "start"),
    ("2026-01-01", "2026-02-30", "end"),
    ("2026-03-01", "2026-01-01", "start"),
]


@pytest.fixture(autouse=True)
def _no_query(monkeypatch):
    def query(*args, **kwargs):
        raise AssertionError("catalogue queried")

    monkeypatch.setattr("skyinsar.openeo_client.query_burst_acquisitions", query)


@pytest.mark.parametrize(("start", "end", "name"), BAD_PERIODS)
def test_bad_periods(tmp_path, start, end, name):
    calls = [
        lambda: api.search(start=start, end=end, bbox=BBOX),
        lambda: api.suggest_submission(start=start, end=end, bbox=BBOX),
        lambda: api.submit(
            manifest=tmp_path / "jobs.json", start=start, end=end, bbox=BBOX, track=1,
            burst_id=1, sub_swath="IW2", dry_run=True,
        ),
    ]
    for call in calls:
        with pytest.raises(skyinsar.UsageError, match=name) as exc:
            call()
        assert exc.value.code == "USAGE-INVALID"


def test_cli_exit_code_for_a_bad_date(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["search", "--bbox", *map(str, BBOX), "--start", "2026-13-01",
              "--end", "2026-12-31"])
    assert exc.value.code == 2 and "USAGE-INVALID" in capsys.readouterr().err


def test_one_day_period_is_allowed(monkeypatch):
    seen = []
    monkeypatch.setattr(
        "skyinsar.openeo_client.query_burst_acquisitions",
        lambda start, end, *a, **k: seen.append((start, end)) or [],
    )
    api.search(start="2026-01-01", end="2026-01-01", bbox=BBOX)
    assert seen == [("2026-01-01", "2026-01-01")]


@pytest.mark.parametrize(
    "bbox", [(200, 2, 300, 4), (1, -95, 2, 4), (1, 2, 181, 4), (1, 2, 3, 91)]
)
def test_bbox_outside_lon_lat(bbox):
    with pytest.raises(skyinsar.UsageError) as exc:
        resolve_aoi(bbox=bbox)
    assert exc.value.code == "INPUT-BBOX"


def test_projected_geojson_is_refused(tmp_path):
    ring = [[500000, 4900000], [501000, 4900000], [501000, 4901000], [500000, 4900000]]
    path = tmp_path / "utm.geojson"
    path.write_text(json.dumps({"type": "Polygon", "coordinates": [ring]}), encoding="utf-8")
    with pytest.raises(skyinsar.UsageError, match="WGS84") as exc:
        resolve_aoi(aoi=path)
    assert exc.value.code == "INPUT-AOI"


@pytest.mark.parametrize(
    "answers", [["2026-13-01", "2026-12-31", "10 44 11 45", ""],
                ["2026-01-01", "2026-12-31", "200 2 300 4", ""]]
)
def test_wizard_refuses_bad_input(answers):
    questionary = MagicMock()
    questionary.text.return_value.ask.side_effect = answers
    questionary.select.return_value.ask.return_value = "VV"
    assert wizard._wizard_search(questionary, MagicMock()) == 2


def test_geojson_and_manifest_with_a_utf8_bom(tmp_path):
    ring = [[10, 44], [10.1, 44], [10.1, 44.1], [10, 44]]
    path = tmp_path / "bom.geojson"
    path.write_text(json.dumps({"type": "Polygon", "coordinates": [ring]}), encoding="utf-8-sig")
    assert resolve_aoi(aoi=path)["type"] == "geojson"
    manifest = tmp_path / "jobs.json"
    manifest.write_text(json.dumps({"request": {}, "jobs": []}), encoding="utf-8-sig")
    assert oc.load_manifest(manifest) == {"request": {}, "jobs": []}


def test_rate_limit_hint_does_not_change_the_network():
    hint = REGISTRY["NET-RATE-LIMIT"].hint
    assert "--connections" not in hint and "--resume" in hint


def test_info_and_provenance_read_a_manifest_with_bom(tmp_path, capsys):
    block = {"process_id": "p", "namespace": "n"}
    manifest = tmp_path / "jobs.json"
    doc = {"request": {"process_provenance": block}, "jobs": []}
    manifest.write_text(json.dumps(doc), encoding="utf-8-sig")
    for target in (manifest, tmp_path):
        main(["info", str(target), "--json"])
        assert json.loads(capsys.readouterr().out)
    assert provenance.blocks_from_manifest(manifest) == [block]
