# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Error catalogue: registry consistency, CLI formatting, JSON failure payloads, docs sync."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

import skyinsar
from skyinsar import api, errors
from skyinsar.cli import main
from skyinsar.constants import EXIT_ERROR, EXIT_EXISTS, EXIT_USAGE

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "skyinsar"


class TestRegistry:
    def test_codes_unique_and_complete(self):
        specs = errors._specs()
        codes = [s.code for s in specs]
        assert len(codes) == len(set(codes))
        for s in specs:
            assert s.code == s.code.upper() and " " not in s.code
            assert s.hint.strip(), s.code
            assert s.title.strip(), s.code
            assert s.exit_code in (EXIT_ERROR, EXIT_USAGE, EXIT_EXISTS), s.code
            assert s.kind in errors._KIND_CLASSES, s.code

    def test_every_literal_code_used_in_source_is_registered(self):
        used: set[str] = set()
        for py in SRC.glob("*.py"):
            tree = ast.parse(py.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and getattr(node.func, "id", None) == "coded"
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                ):
                    used.add(node.args[0].value)
        assert used, "no coded() call sites found"
        assert used <= set(errors.REGISTRY), used - set(errors.REGISTRY)

    def test_backward_compatible_names_and_bases(self):
        assert skyinsar.SkyInsarError is errors.SkyInsarError
        assert issubclass(skyinsar.UsageError, (skyinsar.SkyInsarError, ValueError))
        assert issubclass(skyinsar.MintPyNotInstalledError, ImportError)
        assert issubclass(skyinsar.MintPyError, RuntimeError)
        exc = errors.coded("OUTPUT-EXISTS", "x")
        assert isinstance(exc, FileExistsError) and exc.code == "OUTPUT-EXISTS"
        assert exc.exit_code == EXIT_EXISTS and exc.hint
        nf = errors.coded("DEM-MISSING", "gone")
        assert isinstance(nf, FileNotFoundError) and str(nf) == "gone"
        assert isinstance(errors.coded("ORBIT-MISSING", "x"), LookupError)

    def test_classify_network_error(self):
        class HttpFailureError(Exception):
            http_status_code = 429

        assert errors.classify_network_error(HttpFailureError("x")).code == "NET-RATE-LIMIT"
        HttpFailureError.http_status_code = 401
        assert errors.classify_network_error(HttpFailureError("x")).code == "AUTH-FAILED"
        assert errors.classify_network_error(ConnectionError("x")).code == "NET-UNREACHABLE"
        assert errors.classify_network_error(KeyError("x")) is None


class TestDocsSync:
    def test_committed_errors_md_equals_generated(self):
        committed = (ROOT / "docs" / "errors.md").read_text(encoding="utf-8")
        assert committed == errors.markdown_table()

    def test_one_row_per_code(self):
        text = errors.markdown_table()
        for code in errors.REGISTRY:
            assert f"| `{code}` |" in text


class TestCliErrors:
    def test_missing_manifest(self, tmp_path, capsys):
        with pytest.raises(SystemExit) as ei:
            main(["status", str(tmp_path / "nope.json")])
        assert ei.value.code == EXIT_USAGE
        err = capsys.readouterr().err
        assert "Error [MANIFEST-MISSING]:" in err and "Hint: " in err

    def test_missing_manifest_json(self, tmp_path, capsys):
        with pytest.raises(SystemExit) as ei:
            main(["status", str(tmp_path / "nope.json"), "--json"])
        assert ei.value.code == EXIT_USAGE
        cap = capsys.readouterr()
        payload = json.loads(cap.out)
        assert payload["ok"] is False
        assert payload["error"]["code"] == "MANIFEST-MISSING"
        assert payload["error"]["exit_code"] == EXIT_USAGE
        assert payload["error"]["hint"] and payload["error"]["message"]

    def test_missing_mintpy_cfg(self, tmp_path, capsys):
        (tmp_path / "inputs").mkdir()
        with pytest.raises(SystemExit) as ei:
            main(["run", str(tmp_path), "--json"])
        assert ei.value.code == EXIT_USAGE
        cap = capsys.readouterr()
        assert "Error [CFG-MISSING]:" in cap.err
        assert json.loads(cap.out)["error"]["code"] == "CFG-MISSING"

    def test_output_exists_exit_3(self, tmp_path, capsys):
        manifest = tmp_path / "jobs.json"
        manifest.write_text("{}", encoding="utf-8")
        with pytest.raises(SystemExit) as ei:
            main(
                [
                    "submit", "--start", "2025-01-01", "--end", "2025-02-01",
                    "--bbox", "1", "2", "3", "4", "--track", "1", "--burst-id", "2",
                    "--sub-swath", "IW1", "-m", str(manifest), "--json",
                ]
            )  # fmt: skip
        assert ei.value.code == EXIT_EXISTS
        cap = capsys.readouterr()
        assert json.loads(cap.out)["error"]["code"] == "MANIFEST-EXISTS"
        assert "Error [MANIFEST-EXISTS]:" in cap.err

    def test_mintpy_missing(self, tmp_path, capsys, monkeypatch):
        (tmp_path / "inputs").mkdir()
        (tmp_path / "mintpy.cfg").write_text("x = 1\n", encoding="utf-8")
        monkeypatch.setattr(api, "_mintpy_available", lambda: False)
        with pytest.raises(SystemExit) as ei:
            main(["run", str(tmp_path), "--json"])
        assert ei.value.code == EXIT_ERROR
        cap = capsys.readouterr()
        assert "Error [MINTPY-MISSING]:" in cap.err
        err = json.loads(cap.out)["error"]
        assert err["code"] == "MINTPY-MISSING" and "skyinsar[mintpy]" in err["hint"]

    def test_invalid_manifest_json(self, tmp_path, capsys):
        manifest = tmp_path / "jobs.json"
        manifest.write_text("{not json", encoding="utf-8")
        from unittest.mock import patch

        with patch("skyinsar.openeo_client.connect_and_auth", return_value=object()):
            with pytest.raises(SystemExit) as ei:
                main(["status", str(manifest)])
        assert ei.value.code == EXIT_ERROR
        assert "Error [MANIFEST-INVALID]:" in capsys.readouterr().err

    def test_unexpected_exception_keeps_plain_format(self, tmp_path, capsys, monkeypatch):
        def boom(*a, **k):
            raise RuntimeError("kaput")

        monkeypatch.setattr(api, "search", boom)
        with pytest.raises(SystemExit) as ei:
            main(["search", "--start", "2025-01-01", "--end", "2025-02-01",
                  "--bbox", "1", "2", "3", "4"])  # fmt: skip
        assert ei.value.code == EXIT_ERROR
        err = capsys.readouterr().err
        assert "ERROR: kaput" in err and "Error [" not in err

    def test_data_error_in_build_is_coded(self, tmp_path, capsys):
        raw = tmp_path / "raw"
        raw.mkdir()
        with pytest.raises(SystemExit) as ei:
            main(["build", str(raw), "-o", str(tmp_path / "o"), "--dem", "glo30", "--offline"])
        assert ei.value.code == EXIT_ERROR
        assert "Error [INPUT-EMPTY]:" in capsys.readouterr().err

    def test_job_failed_reported_in_json(self, tmp_path, capsys):
        from unittest.mock import patch

        manifest = tmp_path / "jobs.json"
        manifest.write_text(json.dumps({"request": {}, "jobs": []}), encoding="utf-8")
        report = {
            "manifest_path": str(manifest),
            "jobs": [{"job_id": "j", "title": "t", "status": "error", "pairs_count": 1}],
            "counts": {"finished": 0, "failed": 1, "pending": 0, "superseded": 0,
                       "total_active": 1},
            "exit_code": EXIT_ERROR,
        }  # fmt: skip
        with (
            patch("skyinsar.openeo_client.connect_and_auth", return_value=object()),
            patch("skyinsar.openeo_client.get_jobs_status", return_value=report),
        ):
            with pytest.raises(SystemExit) as ei:
                main(["status", str(manifest), "--json"])
        assert ei.value.code == EXIT_ERROR
        cap = capsys.readouterr()
        payload = json.loads(cap.out)
        assert payload["ok"] is False and payload["error"]["code"] == "JOB-FAILED"
        assert "Error [JOB-FAILED]:" in cap.err


class TestJsonOnEveryCommand:
    def test_info_has_ok(self, tmp_path, capsys):
        jobs = tmp_path / "jobs.json"
        jobs.write_text(
            json.dumps({"request": {"dates": [], "pairs": []}, "jobs": []}), encoding="utf-8"
        )
        main(["info", str(jobs), "--json"])
        assert json.loads(capsys.readouterr().out)["ok"] is True

    def test_download_json_ok(self, tmp_path, capsys):
        from unittest.mock import patch

        manifest = tmp_path / "jobs.json"
        manifest.write_text(
            json.dumps({"request": {}, "jobs": [{"job_id": "j-1"}]}), encoding="utf-8"
        )
        res = {"manifest": str(manifest), "output_dir": "o", "downloaded": 0, "skipped": 0,
               "total_credits": None, "jobs": [], "exit_code": 0}  # fmt: skip
        with patch("skyinsar.api.download", return_value=res):
            main(["download", str(manifest), "-o", str(tmp_path / "o"), "--json"])
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is True and payload["downloaded"] == 0

    def test_build_json_ok(self, tmp_path, capsys):
        from unittest.mock import patch

        rec = {"num_pairs": 1, "num_dates": 2, "grid_shape": [3, 4]}
        res = {"ifgram_stack": "a", "geometry_geo": "b", "config": "c", "build_record": "d",
               "record": rec}  # fmt: skip
        with patch("skyinsar.api.build", return_value=res):
            main(["build", str(tmp_path), "-o", str(tmp_path / "o"), "--dem", "glo30", "--json"])
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is True and payload["record"] == rec
