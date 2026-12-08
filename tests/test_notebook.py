# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Static checks of examples/skyinsar_colab.ipynb (no execution, no network)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

NOTEBOOK = Path(__file__).resolve().parents[1] / "examples" / "skyinsar_colab.ipynb"


@pytest.fixture(scope="module")
def notebook() -> dict:
    return json.loads(NOTEBOOK.read_text(encoding="utf-8"))


def _source(cell: dict) -> str:
    src = cell["source"]
    return "".join(src) if isinstance(src, list) else src


def test_notebook_is_valid_nbformat4_without_outputs(notebook):
    assert notebook["nbformat"] == 4
    assert notebook["nbformat_minor"] >= 0
    assert "metadata" in notebook
    assert notebook["cells"]
    for cell in notebook["cells"]:
        assert cell["cell_type"] in {"markdown", "code"}
        assert isinstance(cell["metadata"], dict)
        if cell["cell_type"] == "code":
            assert cell["outputs"] == []
            assert cell["execution_count"] is None


def test_code_cells_compile(notebook):
    n_code = 0
    for i, cell in enumerate(notebook["cells"]):
        if cell["cell_type"] != "code":
            continue
        n_code += 1
        lines = [
            ln for ln in _source(cell).splitlines() if not ln.lstrip().startswith(("!", "%"))
        ]
        compile("\n".join(lines), f"cell {i}", "exec")
    assert n_code >= 8


def test_notebook_uses_only_existing_api(notebook):
    import ast
    import inspect

    import skyinsar
    from skyinsar import api

    calls: list[ast.Call] = []
    for cell in notebook["cells"]:
        if cell["cell_type"] != "code":
            continue
        lines = [
            ln for ln in _source(cell).splitlines() if not ln.lstrip().startswith(("!", "%"))
        ]
        source = "\n".join(lines)
        for node in ast.walk(ast.parse(source)):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "skyinsar"
            ):
                calls.append(node)

    names = {c.func.attr for c in calls}
    assert {"search", "submit", "status", "download", "build", "run_mintpy"} <= names
    for call in calls:
        name = call.func.attr
        assert hasattr(skyinsar, name), name
        params = set(inspect.signature(getattr(api, name)).parameters)
        for kw in call.keywords:
            assert kw.arg in params, f"{name}() has no parameter {kw.arg!r}"


def test_notebook_states_requirements(notebook):
    text = "\n".join(_source(c) for c in notebook["cells"] if c["cell_type"] == "markdown")
    assert "CDSE account" in text
    assert "Colab" in text
    assert "2014" not in "\n".join(_source(c) for c in notebook["cells"])  # no em dashes
