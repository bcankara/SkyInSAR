# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""`skyinsar doctor` and skyinsar.doctor(): all checks monkeypatched or local, no network."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import skyinsar
from skyinsar import diagnostics as dr
from skyinsar.cli import main

_REAL_CHECK_MINTPY = dr.check_mintpy


def _by_name(result):
    return {c["name"]: c for c in result["checks"]}


@pytest.fixture
def healthy(monkeypatch, tmp_path):
    monkeypatch.setenv("SKYINSAR_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(dr.sys, "platform", "linux")
    monkeypatch.setattr(dr, "check_mintpy", lambda: dr._row("mintpy", dr.OK, "MintPy 1.6"))
    monkeypatch.setattr(
        dr.shutil, "disk_usage", lambda p: SimpleNamespace(total=1, used=0, free=500 * dr.GIB)
    )
    monkeypatch.setattr(dr, "stored_cdse_token_present", lambda data_dir=None: True)
    monkeypatch.setattr(
        dr, "check_tropo_default", lambda: dr._row("tropo-default", dr.OK, "opera ready")
    )


class TestDoctorApi:
    def test_all_ok(self, healthy):
        res = skyinsar.doctor()
        assert res["ok"] is True and res["exit_code"] == 0
        assert res["counts"]["FAIL"] == 0
        names = _by_name(res)
        for n in ("python", "platform", "package:numpy", "package:skyinsar", "cache", "disk"):
            assert names[n]["status"] == "OK", names[n]
        assert names["cdse-auth"]["status"] == "OK"
        assert "cdse-online" not in names

    def test_mintpy_missing_is_warn_exit_0(self, healthy, monkeypatch):
        monkeypatch.setattr(dr, "check_mintpy", _REAL_CHECK_MINTPY)
        monkeypatch.setattr(dr.importlib.util, "find_spec", lambda name: None)
        res = skyinsar.doctor()
        row = _by_name(res)["mintpy"]
        assert row["status"] == "WARN"
        assert 'pip install "skyinsar[mintpy]"' in row["hint"]
        assert res["exit_code"] == 0

    def test_low_disk_fail_exit_1(self, healthy, monkeypatch):
        monkeypatch.setattr(
            dr.shutil, "disk_usage", lambda p: SimpleNamespace(total=1, used=0, free=1 * dr.GIB)
        )
        res = skyinsar.doctor()
        assert _by_name(res)["disk"]["status"] == "FAIL"
        assert res["ok"] is False and res["exit_code"] == 1

    def test_disk_warn_band(self, healthy, monkeypatch):
        monkeypatch.setattr(
            dr.shutil, "disk_usage", lambda p: SimpleNamespace(total=1, used=0, free=10 * dr.GIB)
        )
        res = skyinsar.doctor()
        assert _by_name(res)["disk"]["status"] == "WARN" and res["exit_code"] == 0

    def test_windows_warns(self, healthy, monkeypatch):
        monkeypatch.setattr(dr.sys, "platform", "win32")
        res = skyinsar.doctor()
        row = _by_name(res)["platform"]
        assert row["status"] == "WARN" and "WSL2" in row["hint"]
        assert res["exit_code"] == 0

    def test_old_python_fails(self, healthy, monkeypatch):
        monkeypatch.setattr(dr.sys, "version_info", (3, 8, 0, "final", 0))
        assert _by_name(skyinsar.doctor())["python"]["status"] == "FAIL"

    def test_crashing_check_becomes_fail(self, healthy, monkeypatch):
        def boom():
            raise RuntimeError("x")

        monkeypatch.setattr(dr, "check_cache", boom)
        res = skyinsar.doctor()
        assert _by_name(res)["cache"]["status"] == "FAIL" and res["exit_code"] == 1

    def test_orbit_dir_and_dem(self, healthy, tmp_path, make_geotiff):
        import numpy as np
        from affine import Affine

        orbits = tmp_path / "orb"
        orbits.mkdir()
        (orbits / "S1A_X.EOF").write_text("<x/>", encoding="utf-8")
        dem = make_geotiff(
            tmp_path / "dem.tif", np.ones((4, 4), np.float32),
            transform=Affine(0.1, 0, 10, 0, -0.1, 40),
        )  # fmt: skip
        res = skyinsar.doctor(orbit_dir=orbits, dem=dem)
        names = _by_name(res)
        assert names["orbit-dir"]["status"] == "OK" and "1 .EOF" in names["orbit-dir"]["message"]
        assert names["dem"]["status"] == "OK"
        bad = skyinsar.doctor(orbit_dir=tmp_path / "none", dem=tmp_path / "nodem.tif")
        assert _by_name(bad)["orbit-dir"]["status"] == "FAIL"
        assert _by_name(bad)["dem"]["status"] == "FAIL"
        assert dr.check_dem("glo30")["status"] == "OK"
        empty = tmp_path / "empty"
        empty.mkdir()
        assert dr.check_orbit_dir(empty)["status"] == "WARN"

    def test_cache_not_writable(self, healthy, monkeypatch):
        monkeypatch.setattr(dr.os, "access", lambda *a, **k: False)
        assert _by_name(skyinsar.doctor())["cache"]["status"] == "FAIL"


class TestCdseAuth:
    def test_token_store_detection(self, tmp_path):
        assert dr.stored_cdse_token_present(tmp_path) is False
        store = tmp_path / "refresh-tokens.json"
        store.write_text(json.dumps({"https://other.example/realm": {"c": {"refresh_token": "s"}}}))
        assert dr.stored_cdse_token_present(tmp_path) is False
        store.write_text(
            json.dumps(
                {
                    "https://identity.dataspace.copernicus.eu/auth/realms/CDSE": {
                        "cdse-public": {"date": "2026-01-01", "refresh_token": "SECRET"}
                    }
                }
            )
        )
        assert dr.stored_cdse_token_present(tmp_path) is True
        store.write_text("not json")
        assert dr.stored_cdse_token_present(tmp_path) is None

    def test_secret_never_in_output(self, tmp_path, monkeypatch):
        d = tmp_path / "data"
        d.mkdir()
        (d / "refresh-tokens.json").write_text(
            json.dumps(
                {"https://identity.dataspace.copernicus.eu/r": {"c": {"refresh_token": "SECRET"}}}
            )
        )
        monkeypatch.setattr(dr, "_openeo_data_dir", lambda: d)
        row = dr.check_cdse_auth()
        assert row["status"] == "OK" and "SECRET" not in json.dumps(row)

    def test_absent_is_warn(self, tmp_path, monkeypatch):
        monkeypatch.setattr(dr, "_openeo_data_dir", lambda: tmp_path)
        assert dr.check_cdse_auth()["status"] == "WARN"


class _Conn:
    def __init__(self, refresh_error=None):
        self._err = refresh_error

    def authenticate_oidc_refresh_token(self, **kw):
        if self._err:
            raise self._err


class TestOnline:
    def test_reachable_and_authenticated(self):
        calls = {}

        def connect(url, **kw):
            calls.update(url=url, **kw)
            return _Conn()

        row = dr.check_cdse_online(7, connect_fn=connect)
        assert row["status"] == "OK" and "authenticated" in row["message"]
        assert calls["default_timeout"] == 7 and "copernicus" in calls["url"]

    def test_reachable_not_authenticated_is_warn(self):
        row = dr.check_cdse_online(connect_fn=lambda u, **k: _Conn(ValueError("no token")))
        assert row["status"] == "WARN"

    def test_unreachable_is_fail_with_code(self):
        def connect(url, **kw):
            raise ConnectionError("dns failure")

        row = dr.check_cdse_online(connect_fn=connect)
        assert row["status"] == "FAIL" and "NET-UNREACHABLE" in row["message"] and row["hint"]

    def test_online_flag_in_run(self, healthy, monkeypatch):
        monkeypatch.setattr(
            dr, "check_cdse_online", lambda timeout=15.0, **k: dr._row("cdse-online", dr.FAIL, "x")
        )
        res = skyinsar.doctor(online=True)
        assert _by_name(res)["cdse-online"]["status"] == "FAIL" and res["exit_code"] == 1


class TestDoctorCli:
    def test_json(self, healthy, capsys):
        main(["doctor", "--json"])
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is True and payload["exit_code"] == 0
        assert {c["name"] for c in payload["checks"]} >= {"python", "disk", "cdse-auth"}

    def test_table_and_exit_code(self, healthy, monkeypatch, capsys):
        monkeypatch.setattr(
            dr.shutil, "disk_usage", lambda p: SimpleNamespace(total=1, used=0, free=1 * dr.GIB)
        )
        with pytest.raises(SystemExit) as ei:
            main(["doctor", "--no-color"])
        assert ei.value.code == 1
        out = capsys.readouterr().out
        assert "FAIL" in out and "disk" in out and "1 failure" in out

    def test_warn_only_exits_zero(self, healthy, monkeypatch, capsys):
        monkeypatch.setattr(dr.sys, "platform", "win32")
        main(["doctor"])
        assert "WSL2" in capsys.readouterr().out.replace("\n", " ")

    def test_json_failure_has_ok_false(self, healthy, monkeypatch, capsys):
        monkeypatch.setattr(
            dr.shutil, "disk_usage", lambda p: SimpleNamespace(total=1, used=0, free=1 * dr.GIB)
        )
        with pytest.raises(SystemExit):
            main(["doctor", "--json"])
        assert json.loads(capsys.readouterr().out)["ok"] is False


class TestTropoDefault:
    def test_warn_without_netrc_entry_and_no_secret(self, monkeypatch, tmp_path):
        f = tmp_path / "nrc"
        f.write_text("machine other.org login me password hunter2-secret\n")
        monkeypatch.setenv("NETRC", str(f))
        row = dr.check_tropo_default()
        assert row["status"] == "WARN" and "netrc no (" in row["message"]
        assert "hunter2-secret" not in row["message"] + row["hint"]

    def test_ok_with_entry_and_deps(self, monkeypatch, tmp_path):
        f = tmp_path / "nrc"
        f.write_text("machine urs.earthdata.nasa.gov login me password hunter2-secret\n")
        monkeypatch.setenv("NETRC", str(f))
        monkeypatch.setattr(dr.importlib.util, "find_spec", lambda name: object())
        row = dr.check_tropo_default()
        assert row["status"] == "OK" and "hunter2-secret" not in row["message"]
