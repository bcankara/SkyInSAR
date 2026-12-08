# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""User-supplied UDP parameters and batch-job options (mocked openEO, no network)."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import pytest

import skyinsar
from skyinsar import api
from skyinsar import openeo_client as oc
from skyinsar.cli import main
from skyinsar.errors import SkyInsarError

BBOX = (10.3, 44.8, 10.6, 45.0)
DATES = ("2025-11-25", "2025-12-07", "2025-12-19", "2026-01-24")
NAMESPACE = oc.OFFICIAL_PROCESS_NAMESPACE

_BBOX_SCHEMA = [{"type": "object", "subtype": "bounding-box"}, {"type": "null"}]
UDP_PARAMETERS = [
    {"name": "InSAR_pairs", "schema": {"type": "array"}},
    {"name": "burst_id", "schema": {"type": "integer"}},
    {"name": "coherence_window_rg", "schema": {"type": "integer"}, "default": 10},
    {"name": "coherence_window_az", "schema": {"type": "integer"}, "default": 2},
    {"name": "n_rg_looks", "schema": {"type": "integer"}, "default": 4},
    {"name": "n_az_looks", "schema": {"type": "integer"}, "default": 1},
    {"name": "polarization", "schema": {"type": "string", "enum": ["VV", "VH"]}},
    {"name": "sub_swath", "schema": {"type": "string", "enum": ["IW1", "IW2", "IW3"]}},
    {"name": "spatial_extent", "schema": _BBOX_SCHEMA},
    {"name": "temporal_baseline", "schema": {"type": "integer"}},
    {"name": "temporal_extent", "schema": {"type": "array", "subtype": "temporal-interval"}},
]


def _burst(date: str) -> dict:
    return {
        "BeginningDateTime": f"{date}T15:35:21.0Z",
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


class _Job:
    def __init__(self, jid: str):
        self.job_id = jid
        self.started = False

    def start(self) -> None:
        self.started = True


class _Cube:
    def __init__(self, conn: _Conn, params: dict[str, Any]):
        self.conn, self.params = conn, params

    def create_job(self, title: str, **kwargs: Any) -> _Job:
        self.conn.n += 1
        job = _Job(f"j-{self.conn.n:03d}")
        self.conn.created.append({"title": title, "params": self.params, "kwargs": kwargs})
        return job


class _Conn:
    def __init__(self) -> None:
        self.n = 0
        self.created: list[dict[str, Any]] = []

    def datacube_from_process(self, process_id: str, namespace: str | None = None, **kw: Any):
        return _Cube(self, kw)

    def job(self, jid: str):  # used by retry
        return _Job(jid)


@pytest.fixture
def udp_json():
    with patch(
        "skyinsar.provenance.fetch_udp_parameters", return_value=(UDP_PARAMETERS, None)
    ) as m:
        yield m


@pytest.fixture
def no_provenance():
    with patch("skyinsar.openeo_client._process_provenance", return_value={"udp_sha256": None}):
        yield


def _kwargs(manifest) -> dict[str, Any]:
    return {
        "manifest": manifest,
        "start": "2025-11-20",
        "end": "2026-02-01",
        "bbox": BBOX,
        "track": 1,
        "burst_id": 123456,
        "sub_swath": "IW2",
        "max_pairs_per_job": 2,
    }


def _submit(tmp_path, conn=None, **extra):
    records = [_burst(d) for d in DATES]
    with patch("skyinsar.openeo_client.query_burst_acquisitions", return_value=records):
        return api.submit(connection=conn, **_kwargs(tmp_path / "jobs.json"), **extra)


class TestParsing:
    def test_json_values_else_text(self):
        got = oc.parse_assignments(
            ["n_rg_looks=8", 'x=[1,2]', 'o={"a":1}', "s=VV", "t=true", "e="], "--udp-param"
        )
        assert got == {"n_rg_looks": 8, "x": [1, 2], "o": {"a": 1}, "s": "VV", "t": True, "e": ""}

    def test_value_keeps_equals_sign(self):
        assert oc.parse_assignments(["k=a=b"], "--job-option") == {"k": "a=b"}

    @pytest.mark.parametrize("bad", ["novalue", "=3"])
    def test_bad_form(self, bad):
        with pytest.raises(SkyInsarError, match="NAME=VALUE"):
            oc.parse_assignments([bad], "--udp-param")

    def test_duplicate_name(self):
        with pytest.raises(SkyInsarError, match="more than once"):
            oc.parse_assignments(["a=1", "a=2"], "--udp-param")


class TestValidation:
    def test_unknown_name(self):
        with pytest.raises(SkyInsarError, match="no parameter 'bogus'"):
            oc.validate_udp_params({"bogus": 1}, UDP_PARAMETERS)

    @pytest.mark.parametrize(
        "params",
        [{"n_rg_looks": "eight"}, {"n_rg_looks": 2.5}, {"n_rg_looks": True},
         {"spatial_extent": [1, 2]}, {"temporal_extent": "2025"}],
    )
    def test_wrong_type(self, params):
        with pytest.raises(SkyInsarError, match="does not match"):
            oc.validate_udp_params(params, UDP_PARAMETERS)

    def test_accepts_valid(self):
        oc.validate_udp_params(
            {"n_rg_looks": 8, "spatial_extent": {"west": 1, "south": 2, "east": 3, "north": 4},
             "temporal_extent": ["2025-01-01", "2025-02-01"]},
            UDP_PARAMETERS,
        )
        oc.validate_udp_params({"spatial_extent": None}, UDP_PARAMETERS)


class TestPrepare:
    def test_defaults_without_user_input(self):
        out = api.prepare_udp_options()
        assert out["udp_params_user"] == {} and out["job_options"] == {}
        assert out["udp_params_validated"] is None
        assert (out["rlooks"], out["alooks"], out["coh_window_rg"], out["coh_window_az"]) == (
            4, 1, 10, 2)

    @pytest.mark.parametrize(
        "name,flag", [("InSAR_pairs", "date"), ("burst_id", "--burst-id"),
                      ("sub_swath", "--sub-swath"), ("polarization", "--polarisation")]
    )
    def test_reserved_names(self, name, flag, udp_json):
        with pytest.raises(SkyInsarError, match=flag) as exc:
            api.prepare_udp_options(udp_params=[f"{name}=1"])
        assert exc.value.code == "INPUT-CONFLICT"

    def test_dedicated_flag_and_udp_param_conflict(self, udp_json):
        with pytest.raises(SkyInsarError) as exc:
            api.prepare_udp_options(udp_params=["n_rg_looks=8"], rlooks=4)
        assert exc.value.code == "INPUT-CONFLICT" and "--rlooks" in str(exc.value)

    def test_udp_param_alone_overrides_default(self, udp_json):
        out = api.prepare_udp_options(udp_params=["n_rg_looks=8"])
        assert out["rlooks"] == 8 and out["udp_params_user"] == {"n_rg_looks": 8}
        assert out["udp_params_validated"] is True

    def test_crop_aoi_and_spatial_extent_conflict(self, udp_json):
        with pytest.raises(SkyInsarError) as exc:
            api.prepare_udp_options(
                udp_params=["spatial_extent=null"], udp_crop_aoi=True, aoi_bbox=BBOX
            )
        assert exc.value.code == "INPUT-CONFLICT"

    def test_offline_fetch_warns_and_records_unvalidated(self, caplog):
        with patch("skyinsar.provenance.fetch_udp_parameters", return_value=(None, "OSError: x")):
            out = api.prepare_udp_options(udp_params=["anything=1"])
        assert out["udp_params_validated"] is False
        assert "not validated" in out["udp_params_validation_note"]
        assert "unvalidated" in caplog.text

    def test_fetch_udp_parameters_never_raises(self):
        from skyinsar.provenance import fetch_udp_parameters

        def boom(url, timeout):
            raise OSError("down")

        params, reason = fetch_udp_parameters(NAMESPACE, http_get=boom)
        assert params is None and "down" in reason
        ok = json.dumps({"parameters": UDP_PARAMETERS}).encode()
        assert fetch_udp_parameters(NAMESPACE, http_get=lambda u, t: ok)[0] == UDP_PARAMETERS


class TestSubmitFlow:
    def test_dry_run_shows_effective_params(self, tmp_path, udp_json):
        res = _submit(
            tmp_path, dry_run=True, udp_params=["temporal_baseline=24"],
            udp_crop_aoi=True, job_options=["executor-memory=4G"],
        )
        eff = res["udp_params_effective"]
        assert "InSAR_pairs" not in eff
        assert eff["temporal_baseline"] == 24
        assert eff["spatial_extent"] == {
            "west": 10.3, "south": 44.8, "east": 10.6, "north": 45.0, "crs": "EPSG:4326"}
        assert eff["n_rg_looks"] == 4 and eff["burst_id"] == 123456
        req = json.loads((tmp_path / "jobs.json").read_text())["request"]
        assert req["udp_params_user"] == {"temporal_baseline": 24}
        assert req["udp_crop_aoi"] is True
        assert req["udp_params_effective"] == eff
        assert req["job_options"] == {"executor-memory": "4G"}

    def test_default_run_sends_no_extra_parameters(self, tmp_path, no_provenance):
        conn = _Conn()
        _submit(tmp_path, conn)
        sent = conn.created[0]
        assert set(sent["params"]) == {
            "burst_id", "polarization", "sub_swath", "InSAR_pairs", "coherence_window_rg",
            "coherence_window_az", "n_rg_looks", "n_az_looks"}
        assert sent["kwargs"] == {}

    def test_submit_sends_user_values_and_job_options(self, tmp_path, udp_json, no_provenance):
        conn = _Conn()
        _submit(
            tmp_path, conn, udp_params={"n_rg_looks": 8, "temporal_baseline": 24},
            udp_crop_aoi=True, job_options=["executor-memory=4G"],
        )
        for sent in conn.created:
            assert sent["params"]["n_rg_looks"] == 8
            assert sent["params"]["temporal_baseline"] == 24
            assert sent["params"]["spatial_extent"]["crs"] == "EPSG:4326"
            assert sent["kwargs"] == {"job_options": {"executor-memory": "4G"}}
        doc = json.loads((tmp_path / "jobs.json").read_text())
        assert doc["jobs"][0]["n_rg_looks"] == 8
        assert doc["jobs"][0]["job_options"] == {"executor-memory": "4G"}
        assert doc["jobs"][0]["udp_params_effective"]["temporal_baseline"] == 24

    def test_resume_and_retry_reuse_manifest_values(self, tmp_path, udp_json, no_provenance):
        conn = _Conn()
        _submit(
            tmp_path, conn, udp_params={"n_rg_looks": 8}, udp_crop_aoi=True,
            job_options={"executor-memory": "4G"},
        )
        path = tmp_path / "jobs.json"
        doc = json.loads(path.read_text())
        # drop the last job and mark another failed: resume re-creates, retry replaces
        doc["jobs"] = doc["jobs"][:-1]
        path.write_text(json.dumps(doc))
        n_before = len(conn.created)
        api.submit(manifest=path, resume=True, connection=conn, start_delay=0.0)
        resumed = conn.created[n_before:]
        assert resumed and all(
            c["params"]["n_rg_looks"] == 8 and "spatial_extent" in c["params"]
            and c["kwargs"] == {"job_options": {"executor-memory": "4G"}}
            for c in resumed
        )

        class _Failed(_Job):
            def status(self) -> str:
                return "error"

        conn.job = lambda jid: _Failed(jid)  # type: ignore[method-assign]
        n_before = len(conn.created)
        with patch("skyinsar.openeo_client.time.sleep"):
            api.submit(manifest=path, retry=True, connection=conn, start_delay=0.0)
        retried = conn.created[n_before:]
        assert retried and all(
            c["params"]["n_rg_looks"] == 8 and "spatial_extent" in c["params"]
            and c["kwargs"] == {"job_options": {"executor-memory": "4G"}}
            for c in retried
        )

    def test_resume_rejects_new_values(self, tmp_path):
        with pytest.raises(SkyInsarError) as exc:
            api.submit(manifest=tmp_path / "x.json", resume=True, udp_params=["a=1"])
        assert exc.value.code == "INPUT-CONFLICT"

    def test_conflict_stops_before_search(self, tmp_path, udp_json):
        with patch("skyinsar.openeo_client.query_burst_acquisitions") as q:
            with pytest.raises(SkyInsarError) as exc:
                api.submit(
                    udp_params=["n_az_looks=2"], alooks=1,
                    **_kwargs(tmp_path / "jobs.json"),
                )
        assert exc.value.code == "INPUT-CONFLICT"
        q.assert_not_called()


class TestCli:
    def test_dry_run_prints_effective_parameters(self, tmp_path, udp_json, capsys):
        records = [_burst(d) for d in DATES]
        manifest = tmp_path / "jobs.json"
        with patch("skyinsar.openeo_client.query_burst_acquisitions", return_value=records):
            main([
                "submit", "--bbox", *map(str, BBOX), "--start", "2025-11-20",
                "--end", "2026-02-01", "--track", "1", "--burst-id", "123456",
                "--sub-swath", "IW2", "-m", str(manifest), "--dry-run",
                "--udp-param", "n_rg_looks=8", "--udp-param", "temporal_baseline=24",
                "--udp-crop-aoi", "--job-option", "executor-memory=4G",
            ])
        out = capsys.readouterr().out
        assert '"n_rg_looks": 8' in out and '"spatial_extent"' in out
        assert 'Job options: {"executor-memory": "4G"}' in out

    def test_cli_conflict_exit_code(self, tmp_path, udp_json, capsys):
        with pytest.raises(SystemExit) as stop:
            main([
                "submit", "--bbox", *map(str, BBOX), "--start", "2025-11-20",
                "--end", "2026-02-01", "--track", "1", "--burst-id", "123456",
                "--sub-swath", "IW2", "-m", str(tmp_path / "j.json"), "--dry-run",
                "--rlooks", "4", "--udp-param", "n_rg_looks=8",
            ])
        assert stop.value.code == 2
        assert "INPUT-CONFLICT" in capsys.readouterr().err

    def test_public_import(self):
        assert callable(skyinsar.submit) and callable(api.prepare_udp_options)
