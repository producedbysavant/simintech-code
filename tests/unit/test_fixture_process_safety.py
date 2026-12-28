"""Безопасность тестовых фикстур: чужой mmain.exe не получает kill/команду.

Проверяются три вещи:

* в ``tests/conftest.py`` и интеграционных тестах нет автоматического
  завершения процессов по имени или по разности PID (вызовов kill,
  taskkill, режима массового завершения из окружения, autouse-уборки);
* COM-фикстура отказывает при чужом (``EXTERNAL``) и неподтверждённом
  (``UNKNOWN``) процессе, вызывая только ``disconnect`` и никогда
  ``shutdown``/kill;
* маркеры и фикстуры CLI отделены от COM, а CLI-фикстура не создаёт COM.
"""

import ast
import importlib.util
import os
import pathlib
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

import pytest  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[2]
CONFTEST_PATH = ROOT / "tests" / "conftest.py"
INTEGRATION_DIR = ROOT / "tests" / "integration"


def _load_conftest():
    spec = importlib.util.spec_from_file_location(
        "simintech_test_conftest_safety", CONFTEST_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _imported_and_called_names(tree: ast.AST) -> set:
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name.split(".")[-1])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                names.add(alias.name)
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                names.add(func.id)
            elif isinstance(func, ast.Attribute):
                names.add(func.attr)
    return names


def _integration_test_files():
    return sorted(INTEGRATION_DIR.glob("*.py"))


def test_tests_have_no_kill_by_name_or_pid_difference():
    """Ни conftest, ни интеграционные тесты не убивают процессы."""
    files = [CONFTEST_PATH, *_integration_test_files()]
    assert len(files) > 1, "интеграционные тесты не найдены"
    for path in files:
        source = path.read_text(encoding="utf-8")
        assert ("SIMINTECH_" + "KILL_ALL_MMAIN") not in source, path
        tree = ast.parse(source)
        names = _imported_and_called_names(tree)
        assert "kill_pids" not in names, f"{path}: найден kill_pids"
        assert "taskkill" not in source.lower(), f"{path}: найден taskkill"


def _fixture_marker(value):
    """Маркер фикстуры pytest 7 (`_pytestfixturefunction`) или 9+."""
    return (getattr(value, "_pytestfixturefunction", None)
            or getattr(value, "_fixture_function_marker", None))


def test_conftest_has_no_autouse_cleanup():
    """Autouse-уборки процессов и опасной очистки в conftest нет."""
    source = CONFTEST_PATH.read_text(encoding="utf-8")
    assert ("_cleanup_" + "mmain_processes") not in source
    assert ("SIMINTECH_" + "KILL_ALL_MMAIN") not in source

    conftest = _load_conftest()
    inspected = []
    for name, value in vars(conftest).items():
        marker = _fixture_marker(value)
        if marker is not None:
            inspected.append(name)
            assert not getattr(marker, "autouse", False), (
                f"фикстура {name} не должна быть autouse")
    expected = {
        "simintech_available",
        "simintech_cli_available",
        "mmain_baseline_pids",
        "client",
    }
    assert expected <= set(inspected), (
        f"не проверены фикстуры conftest: {sorted(expected - set(inspected))}; "
        f"осмотрены: {sorted(inspected)}")


def test_cli_and_com_markers_and_fixtures_are_separated():
    """CLI-маркер объявлен отдельно, а CLI-фикстура не ссылается на COM."""
    conftest = _load_conftest()

    class _Config:
        def __init__(self):
            self.lines = []

        def addinivalue_line(self, name, line):
            self.lines.append((name, line))

    config = _Config()
    conftest.pytest_configure(config)
    markers = [line for name, line in config.lines if name == "markers"]
    assert any(line.startswith("cli:") for line in markers)
    assert any(line.startswith("integration:") for line in markers)

    source = CONFTEST_PATH.read_text(encoding="utf-8")
    start = source.index("def simintech_cli_available")
    end = source.index("def mmain_baseline_pids", start)
    cli_fixture_source = source[start:end]
    assert "COMClient" not in cli_fixture_source
    # Пассивный снимок тоже не должен вызывать завершение процессов.
    snapshot_source = source[
        end:source.index("class _UnownedSessionError", end)]
    assert "kill_pids(" not in snapshot_source
    assert "shutdown(" not in snapshot_source


def _install_fake_client(monkeypatch, ownership):
    import simintech_api

    created = []

    class _FakeClient:
        def __init__(self, silent_mode=True):
            self.silent_mode = silent_mode
            self.connected = False
            self.disconnected = False
            self.shutdown_calls = 0
            created.append(self)

        def connect(self):
            self.connected = True
            return self

        def get_process_id(self):
            return 4242

        @property
        def ownership(self):
            return ownership

        def disconnect(self):
            self.disconnected = True
            self.connected = False

        def shutdown(self, *args, **kwargs):
            self.shutdown_calls += 1
            raise AssertionError(
                "shutdown вызван для чужого/неподтверждённого PID")

    monkeypatch.setattr(simintech_api, "COMClient", _FakeClient)
    return created


def test_foreign_client_is_disconnected_not_killed(monkeypatch):
    """Чужой EXTERNAL процесс: только disconnect, без shutdown/kill."""
    from simintech_api.core.com_client import SessionOwnership

    conftest = _load_conftest()
    created = _install_fake_client(monkeypatch, SessionOwnership.EXTERNAL)

    with pytest.raises(conftest._UnownedSessionError) as exc_info:
        conftest._open_owned_com_client()

    assert exc_info.value.ownership == "external"
    assert len(created) == 1
    assert created[0].disconnected is True
    assert created[0].shutdown_calls == 0


def test_unknown_client_is_disconnected_not_killed(monkeypatch):
    """Неподтверждённый UNKNOWN процесс не получает shutdown/kill."""
    from simintech_api.core.com_client import SessionOwnership

    conftest = _load_conftest()
    created = _install_fake_client(monkeypatch, SessionOwnership.UNKNOWN)

    with pytest.raises(conftest._UnownedSessionError) as exc_info:
        conftest._open_owned_com_client()

    assert exc_info.value.ownership == "unknown"
    assert created[0].disconnected is True
    assert created[0].shutdown_calls == 0


def test_preexisting_baseline_pid_is_refused_passively(monkeypatch):
    """PID из пассивного снимка до прогона не завершается даже при OWNED."""
    from simintech_api.core.com_client import SessionOwnership

    conftest = _load_conftest()
    created = _install_fake_client(monkeypatch, SessionOwnership.OWNED)

    with pytest.raises(conftest._UnownedSessionError) as exc_info:
        conftest._open_owned_com_client(baseline_pids={4242})

    assert exc_info.value.ownership == "preexisting"
    assert created[0].disconnected is True
    assert created[0].shutdown_calls == 0


def test_owned_client_is_returned_for_managed_shutdown(monkeypatch):
    """Подтверждённый OWNED PID возвращается фикстуре без раннего kill."""
    from simintech_api.core.com_client import SessionOwnership

    conftest = _load_conftest()
    created = _install_fake_client(monkeypatch, SessionOwnership.OWNED)

    client = conftest._open_owned_com_client(baseline_pids=())

    assert client is created[0]
    assert client.connected is True
    assert client.disconnected is False
    assert client.shutdown_calls == 0
