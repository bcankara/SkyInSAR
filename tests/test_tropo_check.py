# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Pre-check of CDS credentials when MintPy's ERA5 (pyaps) correction is selected."""
import importlib.util
from pathlib import Path

import pytest

from skyinsar import api
from skyinsar.config import write_mintpy_config
from skyinsar.errors import SkyInsarError


def _cfg(tmp_path: Path, method: str | None) -> Path:
    opts = None if method is None else {"mintpy.troposphericDelay.method": method}
    return write_mintpy_config(tmp_path, custom_options=opts)


@pytest.fixture
def no_cds(monkeypatch, tmp_path):
    monkeypatch.delenv("CDSAPI_URL", raising=False)
    monkeypatch.delenv("CDSAPI_KEY", raising=False)
    monkeypatch.setenv("CDSAPI_RC", str(tmp_path / "missing.cdsapirc"))


def test_default_is_opera(tmp_path):
    assert "mintpy.troposphericDelay.method      = opera" in _cfg(tmp_path, None).read_text()


def test_mintpy_opt_overrides_default(tmp_path):
    text = _cfg(tmp_path, "pyaps").read_text()
    assert "mintpy.troposphericDelay.method      = pyaps" in text
    assert "troposphericDelay.method      = opera" not in text


def test_pyaps_without_credentials_stops(tmp_path, no_cds):
    with pytest.raises(SkyInsarError) as exc:
        api._check_tropo_credentials(_cfg(tmp_path, "pyaps"))
    assert exc.value.code == "RUN-TROPO-NO-CDS"


def test_off_needs_no_credentials(tmp_path, no_cds):
    api._check_tropo_credentials(_cfg(tmp_path, "no"))


def test_rc_file_is_enough(tmp_path, monkeypatch, no_cds):
    rc = tmp_path / "cds.rc"
    rc.write_text("url: x\nkey: y\n")
    monkeypatch.setenv("CDSAPI_RC", str(rc))
    api._check_tropo_credentials(_cfg(tmp_path, "pyaps"))


def test_env_vars_are_enough(tmp_path, monkeypatch, no_cds):
    monkeypatch.setenv("CDSAPI_URL", "x")
    monkeypatch.setenv("CDSAPI_KEY", "y")
    api._check_tropo_credentials(_cfg(tmp_path, "pyaps"))


# --- opera (SkyInSAR default) ------------------------------------------------

SECRET = "s3cr3t-pa55word-xyz"


@pytest.fixture
def deps_present(monkeypatch):
    real = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name, *a, **k: object() if name in ("asf_search", "fsspec") else real(name, *a, **k),
    )


def _netrc(tmp_path, monkeypatch, text: str):
    f = tmp_path / "netrc_file"
    f.write_text(text)
    monkeypatch.setenv("NETRC", str(f))
    return f


def test_opera_with_netrc_entry_passes(tmp_path, monkeypatch, deps_present):
    _netrc(tmp_path, monkeypatch, f"machine urs.earthdata.nasa.gov login me password {SECRET}\n")
    api._check_tropo_credentials(_cfg(tmp_path, None))


def test_opera_netrc_multiline_entry_passes(tmp_path, monkeypatch, deps_present):
    _netrc(
        tmp_path,
        monkeypatch,
        "machine example.org login a password b\nmachine urs.earthdata.nasa.gov\n"
        f"  login me\n  password {SECRET}\n",
    )
    api._check_tropo_credentials(_cfg(tmp_path, None))


def test_opera_netrc_without_machine_stops_and_hides_password(tmp_path, monkeypatch, deps_present):
    f = _netrc(tmp_path, monkeypatch, f"machine example.org login me password {SECRET}\n")
    with pytest.raises(SkyInsarError) as exc:
        api._check_tropo_credentials(_cfg(tmp_path, None))
    assert exc.value.code == "RUN-TROPO-NO-EARTHDATA"
    msg = str(exc.value)
    assert SECRET not in msg and str(f) in msg


def test_opera_commented_entry_does_not_count(tmp_path, monkeypatch, deps_present):
    _netrc(tmp_path, monkeypatch, f"# machine urs.earthdata.nasa.gov login me password {SECRET}\n")
    with pytest.raises(SkyInsarError) as exc:
        api._check_tropo_credentials(_cfg(tmp_path, None))
    assert exc.value.code == "RUN-TROPO-NO-EARTHDATA" and SECRET not in str(exc.value)


def test_opera_missing_netrc_file_stops(tmp_path, monkeypatch, deps_present):
    monkeypatch.setenv("NETRC", str(tmp_path / "absent"))
    with pytest.raises(SkyInsarError) as exc:
        api._check_tropo_credentials(_cfg(tmp_path, "opera"))
    assert exc.value.code == "RUN-TROPO-NO-EARTHDATA"


def test_opera_home_netrc_used_without_env(tmp_path, monkeypatch, deps_present):
    monkeypatch.delenv("NETRC", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    (tmp_path / ".netrc").write_text(f"machine urs.earthdata.nasa.gov login a password {SECRET}\n")
    api._check_tropo_credentials(_cfg(tmp_path, None))


def test_opera_missing_deps_stops(tmp_path, monkeypatch):
    real = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name, *a, **k: None if name == "asf_search" else real(name, *a, **k),
    )
    _netrc(tmp_path, monkeypatch, f"machine urs.earthdata.nasa.gov login me password {SECRET}\n")
    with pytest.raises(SkyInsarError) as exc:
        api._check_tropo_credentials(_cfg(tmp_path, None))
    assert exc.value.code == "RUN-TROPO-OPERA-DEPS"
    assert "asf_search" in str(exc.value) and SECRET not in str(exc.value)


def test_other_methods_skip_opera_check(tmp_path, monkeypatch):
    monkeypatch.setenv("NETRC", str(tmp_path / "absent"))
    for method in ("no", "gacos", "height_correlation"):
        (tmp_path / method).mkdir()
        api._check_tropo_credentials(_cfg(tmp_path / method, method))
