"""Чистота headless-ядра: без COM, FastMCP, core и лишних subprocess."""

import ast
import os
import pathlib
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

ROOT = pathlib.Path(__file__).resolve().parents[2] / "simintech_api" / "headless"


def _imports_from_source(source: str) -> set:
    """Все импорты, включая канонические формы ``from .. import core``."""
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = "." * node.level + (node.module or "")
            if node.module:
                found.add(module)
                found.update(f"{module}.{alias.name}" for alias in node.names)
            else:
                found.update("." * node.level + alias.name
                             for alias in node.names)
    return found


def _forbidden(found: set) -> set:
    result = set()
    for name in found:
        exact = name.split(".")[0]
        if name in ("comtypes", "fastmcp", "mcp", "simintech_mcp"):
            result.add(name)
        elif exact in ("comtypes", "fastmcp", "mcp", "simintech_mcp"):
            result.add(name)
        elif (
            name == "simintech_api.core"
            or name.startswith("simintech_api.core.")
            or name.endswith(".core")
            or name.startswith("..core")
            or name == ".core"
        ):
            result.add(name)
    return result


def _subprocess_imported(source: str) -> bool:
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            if any(
                alias.name == "subprocess"
                or alias.name.startswith("subprocess.")
                for alias in node.names
            ):
                return True
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module == "subprocess" or module.startswith("subprocess."):
                return True
    return False


@pytest.mark.parametrize("source", [
    "import comtypes",
    "import comtypes.client",
    "import fastmcp",
    "from fastmcp.exceptions import ToolError",
    "import mcp",
    "from mcp import types",
    "import simintech_mcp",
    "from simintech_mcp import cli_engine",
    "from .. import core",
    "from simintech_api import core",
    "from simintech_api.core import project",
])
def test_purity_gate_detects_canonical_forms(source):
    assert _forbidden(_imports_from_source(source)), source


@pytest.mark.parametrize("source", [
    "import subprocess",
    "import subprocess as sp",
    "from subprocess import run",
    "from subprocess import Popen",
])
def test_subprocess_gate_detects_import_forms(source):
    assert _subprocess_imported(source), source


def test_headless_does_not_import_com_fastmcp_or_core():
    files = sorted(ROOT.rglob("*.py"))
    assert files, "headless-модули не найдены"
    for path in files:
        found = _imports_from_source(path.read_text(encoding="utf-8"))
        bad = _forbidden(found)
        assert not bad, f"{path}: {sorted(bad)}"


def test_subprocess_imported_only_in_process_module():
    users = set()
    for path in sorted(ROOT.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if _subprocess_imported(source):
            users.add(path.name)
    assert users == {"process.py"}, sorted(users)


def test_process_module_never_uses_shell_true():
    source = (ROOT / "process.py").read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            for keyword in node.keywords:
                if keyword.arg == "shell":
                    value = keyword.value
                    assert not (
                        isinstance(value, ast.Constant) and value.value is True
                    ), "shell=True запрещён"
