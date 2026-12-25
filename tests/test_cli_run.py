# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Tests for the ``skyinsar run`` subcommand (MintPy itself is never started here)."""

from __future__ import annotations

import json
import logging

import pytest

from skyinsar import api
from skyinsar.cli import main
from skyinsar.constants import EXIT_ERROR, EXIT_INTERRUPT, EXIT_OK, EXIT_USAGE


@pytest.fixture(autouse=True)
def _restore_logging_after_cli_test():
    yield
    logging.getLogger("skyinsar").setLevel(logging.NOTSET)
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "_skyinsar_cli_handler", False):
            root.removeHandler(handler)


@pytest.fixture
def build_dir(tmp_path):
    d = tmp_path / "out"
    (d / "inputs").mkdir(parents=True)
    (d / "mintpy.cfg").write_text("mintpy.project.name = x\n", encoding="utf-8")
    return d


def _fake_popen(lines, returncode=0, raise_in_iter=None):
    class FakePopen:
        terminated = False

        def __init__(self, cmd, **kwargs):
            self.cmd = cmd

            def gen():
                yield from lines
                if raise_in_iter is not None:
                    raise raise_in_iter

            self.stdout = gen()

        def wait(self, timeout=None):
            return returncode

        def terminate(self):
            FakePopen.terminated = True

    return FakePopen


def test_run_in_help_and_listing(capsys):
    with pytest.raises(SystemExit) as exc_info:
        main(["run", "--help"])
    assert exc_info.value.code == EXIT_OK
    out = capsys.readouterr().out
    assert "--start" in out and "build_dir" in out and "--help-all" in out
    assert "--dostep" not in out
    with pytest.raises(SystemExit) as exc_all:
        main(["run", "--help-all"])
    assert exc_all.value.code == EXIT_OK
    out_all = capsys.readouterr().out
    assert "--dostep" in out_all and "--dry-run" in out_all
    with pytest.raises(SystemExit):
        main([])
    assert "run" in capsys.readouterr().out


def test_dry_run_prints_command_only(build_dir, capsys, monkeypatch):
    monkeypatch.setattr(api.subprocess, "Popen", pytest.fail)
    main(["run", str(build_dir), "--dry-run", "--start", "load_data", "--end", "modify_network"])
    cap = capsys.readouterr()
    lines = cap.out.strip().splitlines()
    assert len(lines) == 1
    assert "-m mintpy.cli.smallbaselineApp mintpy.cfg" in lines[0]
    assert lines[0].endswith("--start load_data --end modify_network")
    assert not (build_dir / "skyinsar_run.log").exists()


def test_dry_run_json(build_dir, capsys):
    main(["run", str(build_dir), "--dry-run", "--dostep", "velocity", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["command"][-2:] == ["--dostep", "velocity"]


def test_missing_config_exits_2(tmp_path, capsys):
    (tmp_path / "inputs").mkdir()
    with pytest.raises(SystemExit) as exc_info:
        main(["run", str(tmp_path), "--dry-run"])
    assert exc_info.value.code == EXIT_USAGE
    assert "mintpy.cfg" in capsys.readouterr().err


def test_missing_directory_exits_2(tmp_path):
    with pytest.raises(SystemExit) as exc_info:
        main(["run", str(tmp_path / "nope")])
    assert exc_info.value.code == EXIT_USAGE


def test_dostep_with_start_exits_2(build_dir):
    with pytest.raises(SystemExit) as exc_info:
        main(["run", str(build_dir), "--dry-run", "--dostep", "velocity", "--start", "load_data"])
    assert exc_info.value.code == EXIT_USAGE


def test_mintpy_not_installed_exits_1_with_hint(build_dir, capsys, monkeypatch):
    monkeypatch.setattr(api, "_mintpy_available", lambda: False)
    with pytest.raises(SystemExit) as exc_info:
        main(["run", str(build_dir)])
    assert exc_info.value.code == EXIT_ERROR
    err = capsys.readouterr().err
    assert 'pip install "skyinsar[mintpy]"' in err and "conda" in err


def test_success_streams_and_logs(build_dir, capsys, monkeypatch):
    monkeypatch.setattr(api, "_mintpy_available", lambda: True)
    monkeypatch.setattr(api.subprocess, "Popen", _fake_popen(["hello\n", "world\n"]))
    main(["run", str(build_dir), "--end", "modify_network"])
    out = capsys.readouterr().out
    assert "hello\nworld\n" in out
    assert "skyinsar_run.log" in out
    assert "hello\nworld\n" in (build_dir / "skyinsar_run.log").read_text(encoding="utf-8")


def test_quiet_does_not_stream_but_logs(build_dir, capsys, monkeypatch):
    monkeypatch.setattr(api, "_mintpy_available", lambda: True)
    monkeypatch.setattr(api.subprocess, "Popen", _fake_popen(["hello\n"]))
    main(["run", str(build_dir), "-q"])
    assert "hello" not in capsys.readouterr().out
    assert "hello" in (build_dir / "skyinsar_run.log").read_text(encoding="utf-8")


def test_json_keeps_stdout_pure(build_dir, capsys, monkeypatch):
    monkeypatch.setattr(api, "_mintpy_available", lambda: True)
    monkeypatch.setattr(api.subprocess, "Popen", _fake_popen(["hello\n"]))
    main(["run", str(build_dir), "--json"])
    cap = capsys.readouterr()
    payload = json.loads(cap.out)
    assert payload["returncode"] == 0
    assert "hello" in cap.err


def test_nonzero_exit_maps_to_exit_error(build_dir, capsys, monkeypatch):
    monkeypatch.setattr(api, "_mintpy_available", lambda: True)
    monkeypatch.setattr(api.subprocess, "Popen", _fake_popen(["bad\n"], returncode=2))
    with pytest.raises(SystemExit) as exc_info:
        main(["run", str(build_dir)])
    assert exc_info.value.code == EXIT_ERROR
    assert "status 2" in capsys.readouterr().err


def test_keyboard_interrupt_terminates_child_and_exits_130(build_dir, monkeypatch):
    monkeypatch.setattr(api, "_mintpy_available", lambda: True)
    fake = _fake_popen(["a\n"], raise_in_iter=KeyboardInterrupt())
    monkeypatch.setattr(api.subprocess, "Popen", fake)
    with pytest.raises(SystemExit) as exc_info:
        main(["run", str(build_dir)])
    assert exc_info.value.code == EXIT_INTERRUPT
    assert fake.terminated is True


def _prebuilt(build_dir):
    (build_dir / "inputs" / "ifgramStack.h5").write_bytes(b"x")
    (build_dir / "inputs" / "geometryGeo.h5").write_bytes(b"x")


def test_prebuilt_inputs_start_at_modify_network(build_dir, capsys):
    _prebuilt(build_dir)
    main(["run", str(build_dir), "--dry-run"])
    assert capsys.readouterr().out.strip().endswith("--start modify_network")
    main(["run", str(build_dir), "--dry-run", "--end", "velocity"])
    assert capsys.readouterr().out.strip().endswith("--start modify_network --end velocity")


def test_explicit_steps_and_missing_inputs_keep_load_data(build_dir, capsys):
    main(["run", str(build_dir), "--dry-run"])  # inputs/ has no stack: MintPy decides
    assert "--start" not in capsys.readouterr().out
    _prebuilt(build_dir)
    main(["run", str(build_dir), "--dry-run", "--start", "load_data"])
    assert capsys.readouterr().out.strip().endswith("--start load_data")
    main(["run", str(build_dir), "--dry-run", "--dostep", "velocity"])
    assert "--start" not in capsys.readouterr().out
    main(["run", str(build_dir), "--dry-run", "--end", "load_data"])
    assert "--start" not in capsys.readouterr().out


def test_run_prints_reference_point_used(build_dir, capsys, monkeypatch):
    import h5py

    _prebuilt(build_dir)
    with h5py.File(build_dir / "velocity.h5", "w") as f:
        f.attrs.update({"REF_LAT": "40.0000", "REF_LON": "15.0000", "REF_Y": "10",
                        "REF_X": "20"})
    monkeypatch.setattr(api, "_mintpy_available", lambda: True)
    monkeypatch.setattr(api.subprocess, "Popen", _fake_popen(["ok\n"]))
    main(["run", str(build_dir)])
    out = capsys.readouterr().out
    assert "Reference point used by MintPy: 40.00000 N, 15.00000 E (y=10, x=20)." in out

    res = api.run_mintpy(build_dir, stream=False)
    assert res["reference"]["y"] == 10 and res["start_step"] == "modify_network"


def test_read_reference_used_falls_back_to_stack_and_handles_none(build_dir):
    import h5py

    from skyinsar.reference import read_reference_used

    assert read_reference_used(build_dir) is None
    with h5py.File(build_dir / "inputs" / "ifgramStack.h5", "w") as f:
        f.attrs["REF_LAT"] = b"1.5"
        f.attrs["REF_LON"] = "2.5"
    ref = read_reference_used(build_dir)
    assert ref["lat"] == 1.5 and ref["lon"] == 2.5 and ref["file"] == "inputs/ifgramStack.h5"
