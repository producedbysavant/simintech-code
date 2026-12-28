"""Контракт необязательной зависимости comtypes и чистых точек входа.

Локальные модули и `simintech-cli --help`/`help` работают без comtypes и без
COM: импорт не должен требовать пакет comtypes или создавать COMClient.
Отсутствие comtypes при явном COM-подключении даёт ComConnectionError с
подсказкой установить extra `[com]`.
"""

import os
import pathlib
import subprocess
import sys
import tomllib

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

import pytest  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[2]

_BLOCK_COMTYPES = r'''
import importlib.abc
import sys


class _BlockComtypes(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "comtypes" or fullname.startswith("comtypes."):
            raise ImportError("comtypes заблокирован тестом контракта")
        return None


sys.meta_path.insert(0, _BlockComtypes())
for _name in list(sys.modules):
    if _name == "comtypes" or _name.startswith("comtypes."):
        del sys.modules[_name]
'''


def _run_with_blocked_comtypes(code: str) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run(
        [sys.executable, "-c", _BLOCK_COMTYPES + "\n" + code],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=60,
    )


def _pyproject() -> dict:
    with (ROOT / "pyproject.toml").open("rb") as stream:
        return tomllib.load(stream)


def test_pyproject_moves_comtypes_to_optional_com_group():
    """comtypes необязателен; defusedxml остаётся обязательным."""
    project = _pyproject()["project"]
    deps = project["dependencies"]
    assert not any(dep.startswith("comtypes") for dep in deps)
    assert any(dep.startswith("defusedxml") for dep in deps)

    com_extra = project["optional-dependencies"]["com"]
    assert any(dep.startswith("comtypes") for dep in com_extra)
    assert any("sys_platform == 'win32'" in dep for dep in com_extra)


def test_pure_modules_and_agent_import_without_comtypes():
    """Чистые модули и агент импортируются при заблокированном comtypes."""
    result = _run_with_blocked_comtypes(
        """
import sys
import simintech_api
import simintech_api.cli
import simintech_api.agent
import simintech_api.catalog_tool
import simintech_api.catalog
import simintech_api.sdb
import simintech_api.topology
import simintech_api.script_probe
import simintech_api.model_ir
from simintech_api.agent import SimInTechAgent

assert "comtypes" not in sys.modules
assert not any(name.startswith("simintech_api.core")
               for name in sys.modules)
assert "COMClient" in simintech_api.__all__
assert hasattr(simintech_api, "COMClient")
from simintech_api import COMClient
assert COMClient.__name__ == "COMClient"
assert "comtypes" not in sys.modules
# Обращение к агенту не подключает COM и не тянет comtypes.
agent = SimInTechAgent(auto_connect=True)
assert agent.execute("help").ok
assert not agent.execute("неизвестная команда").ok
assert agent._client is None
assert "comtypes" not in sys.modules
print("OK")
"""
    )

    assert result.returncode == 0, (result.stdout, result.stderr)
    assert "OK" in result.stdout


def test_cli_help_and_local_help_without_comtypes():
    """`simintech-cli --help` и `help` не требуют comtypes и COM."""
    result = _run_with_blocked_comtypes(
        """
import sys
from simintech_api.cli import main

try:
    main(["--help"])
except SystemExit as exc:
    assert exc.code == 0, exc.code
else:
    raise AssertionError("--help должен завершиться через SystemExit(0)")

assert main(["help"]) == 0
assert "comtypes" not in sys.modules
assert "simintech_api.core.com_client" not in sys.modules
assert "simintech_api.core.project" not in sys.modules
print("OK")
"""
    )

    assert result.returncode == 0, (result.stdout, result.stderr)
    assert "usage: simintech-cli" in result.stdout
    assert "Доступные команды" in result.stdout
    assert "OK" in result.stdout


def test_com_client_missing_comtypes_gives_com_hint(monkeypatch):
    """COMClient.connect без comtypes даёт ComConnectionError с `[com]`."""
    from simintech_api.core.com_client import COMClient
    from simintech_api.exceptions import ComConnectionError

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "comtypes", None)
    monkeypatch.delitem(sys.modules, "comtypes.client", raising=False)

    client = COMClient(silent_mode=True)
    with pytest.raises(ComConnectionError) as exc_info:
        client.connect()

    message = str(exc_info.value)
    assert "[com]" in message
    assert "pip install" in message
    assert chr(0x2014) not in message
