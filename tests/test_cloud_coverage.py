# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Long pairs in the submitted jobs and the wizard's incomplete-catalogue warning."""

from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import MagicMock, patch

import pytest

from skyinsar import api, wizard
from skyinsar import openeo_client as oc


class _Job:
    def __init__(self, number):
        self.job_id = f"j{number}"

    def start(self):
        return None


class _Conn:
    def __init__(self):
        self.count = 0

    def datacube_from_process(self, *args, **kwargs):
        conn = self

        class Cube:
            def create_job(self, title):
                conn.count += 1
                return _Job(conn.count)

        return Cube()


def test_submitted_jobs_record_their_long_pairs(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    records = [
        {
            "BeginningDateTime": f"{date(2024, 1, 3) + timedelta(days=d)}T15:35:21.0Z",
            "RelativeOrbitNumber": 1,
            "BurstId": 1,
            "SwathIdentifier": "IW2",
            "PlatformSerialIdentifier": "A",
            "OrbitDirection": "ASCENDING",
        }
        for d in range(0, 240, 12)
    ]
    res = api.submit(
        manifest=tmp_path / "jobs.json", start="2024-01-01", end="2024-12-31",
        bbox=(10.0, 44.0, 10.1, 44.1), track=1, burst_id=1, sub_swath="IW2",
        records=records, long_baselines=[96], long_tolerance=12, start_delay=0.0,
        connection=_Conn(),
    )
    jobs = oc.load_manifest(tmp_path / "jobs.json")["jobs"]
    planned = res["network_plan"]["long_pairs"]
    recorded = [p for job in jobs for p in job["long_pairs"]]
    assert planned and sorted(recorded) == sorted(planned)
    assert all(p in job["pairs"] for job in jobs for p in job["long_pairs"])


@pytest.mark.parametrize(
    ("expected", "received", "message"),
    [
        (9, 7, "incomplete: 7 of 9 records"),
        (10, 12, "incomplete: some time intervals returned fewer records than advertised"),
    ],
)
def test_wizard_search_warns_about_an_incomplete_catalogue(expected, received, message):
    def query(start, end, pol, wkt, report=None):
        report.update(
            {"complete": False, "expected_records": expected, "received_records": received}
        )
        return []

    questionary = MagicMock()
    questionary.text.return_value.ask.side_effect = [
        "2024-01-01", "2024-02-01", "10 44 10.1 44.1", "",
    ]
    questionary.select.return_value.ask.return_value = "VV"
    console = MagicMock()
    with patch("skyinsar.openeo_client.query_burst_acquisitions", query):
        wizard._wizard_search(questionary, console)
    printed = " ".join(str(c.args[0]) for c in console.print.call_args_list if c.args)
    assert message in printed
