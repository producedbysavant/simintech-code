"""Тесты консольного входа simintech-cli (граница COM и выбор среды).

Точка входа разбирает аргументы и команды до выбора среды: `--help` и
локальная команда `help` работают вне Windows, без COM и без comtypes, не
создавая COMClient. COMClient создаётся только для COM-маршрута (COM-команда
или интерактивный режим на Windows), а `--no-silent` доходит до клиента.
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

import pytest  # noqa: E402

import simintech_api  # noqa: E402
from simintech_api import cli  # noqa: E402


class _BombClient:
    """COMClient, который обязан не создаваться в локальном маршруте."""

    created = 0

    def __init__(self, *args, **kwargs):
        type(self).created += 1
        raise AssertionError("COMClient не должен создаваться")


def _install_fake_com(monkeypatch):
    """Подменить COMClient фейком и запомнить все экземпляры."""

    class _FakeClient:
        instances = []

        def __init__(self, silent_mode=True, com_progid=None):
            self.silent_mode = silent_mode
            self.com_progid = com_progid
            self.connected = False
            self.connect_calls = 0
            type(self).instances.append(self)

        def connect(self):
            self.connected = True
            self.connect_calls += 1
            return self

    monkeypatch.setattr(simintech_api, "COMClient", _FakeClient)
    return _FakeClient


def _capture_batch(monkeypatch):
    seen = {}

    def fake_batch(agent, commands):
        seen["agent"] = agent
        seen["commands"] = list(commands)
        seen["client"] = agent.client
        return 0

    monkeypatch.setattr(cli, "_run_batch", fake_batch)
    return seen


def test_help_option_works_without_com(monkeypatch, capsys):
    """`simintech-cli --help` работает вне Windows и не создаёт COMClient."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(simintech_api, "COMClient", _BombClient)
    _BombClient.created = 0

    with pytest.raises(SystemExit) as exc_info:
        cli.main(["--help"])

    assert exc_info.value.code == 0
    assert "usage: simintech-cli" in capsys.readouterr().out
    assert _BombClient.created == 0


def test_local_help_command_works_without_com(monkeypatch, capsys):
    """Локальная команда `help` выполняется вне Windows без COMClient."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(simintech_api, "COMClient", _BombClient)
    _BombClient.created = 0

    assert cli.main(["help"]) == 0

    out = capsys.readouterr().out
    assert "Доступные команды" in out
    assert _BombClient.created == 0


def test_local_list_blocks_works_without_com(monkeypatch, capsys):
    """Локальная команда `list blocks` не требует проекта и COM."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(simintech_api, "COMClient", _BombClient)
    _BombClient.created = 0

    assert cli.main(["list blocks"]) == 0

    assert "Нет созданных блоков" in capsys.readouterr().out
    assert _BombClient.created == 0


def test_local_help_does_not_create_com_on_windows(monkeypatch, capsys):
    """На Windows локальная справка тоже не создаёт COM-клиента."""
    monkeypatch.setattr(sys, "platform", "win32")
    fake = _install_fake_com(monkeypatch)

    assert cli.main(["help"]) == 0

    assert "Доступные команды" in capsys.readouterr().out
    assert fake.instances == []


def test_com_command_refuses_off_windows_before_com(monkeypatch, capsys):
    """Вне Windows COM-команда отказывает кодом 2 до создания клиента."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(simintech_api, "COMClient", _BombClient)
    _BombClient.created = 0

    assert cli.main([]) == 2
    assert "Windows" in capsys.readouterr().err
    assert cli.main(['create project "Demo"']) == 2
    assert "Windows" in capsys.readouterr().err
    assert _BombClient.created == 0


def test_unknown_command_is_local_parse_error_off_windows(monkeypatch, capsys):
    """Нераспознанная команда разбирается локально, без COM и без Windows."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(simintech_api, "COMClient", _BombClient)
    _BombClient.created = 0

    assert cli.main(["фывапрокд"]) == 1
    assert "Не распознана" in capsys.readouterr().out
    assert _BombClient.created == 0


def test_main_builds_silent_client_by_default(monkeypatch):
    """На Windows COM-маршрут создаёт подключённый скрытый COMClient."""
    monkeypatch.setattr(sys, "platform", "win32")
    fake = _install_fake_com(monkeypatch)
    seen = _capture_batch(monkeypatch)

    assert cli.main(['create project "Demo"']) == 0

    assert len(fake.instances) == 1
    client = seen["client"]
    assert client is fake.instances[0]
    assert client.silent_mode is True
    assert client.connected is True
    assert seen["commands"] == ['create project "Demo"']


def test_main_no_silent_builds_visible_client(monkeypatch):
    """`--no-silent` доходит до клиента: режим не подменяется автоподключением."""
    monkeypatch.setattr(sys, "platform", "win32")
    fake = _install_fake_com(monkeypatch)
    seen = _capture_batch(monkeypatch)

    assert cli.main(["--no-silent", 'create project "Demo"']) == 0

    assert len(fake.instances) == 1
    assert seen["client"].silent_mode is False
    assert seen["client"] is fake.instances[0]


def test_positional_commands_list_is_preserved(monkeypatch):
    """Позиционный список команд и флаг не ломаются."""
    monkeypatch.setattr(sys, "platform", "win32")
    _install_fake_com(monkeypatch)
    seen = _capture_batch(monkeypatch)

    commands = ['create project "Demo"', "step 1", "stop"]
    assert cli.main(["--no-silent", *commands]) == 0

    assert seen["commands"] == commands


@pytest.mark.parametrize("backend", ["file", "cli"])
def test_file_and_cli_backends_refuse_com_command(monkeypatch, capsys,
                                                  backend):
    """Явные `file`/`cli` безопасно отказывают COM-команде до COM."""
    monkeypatch.setattr(sys, "platform", "win32")
    fake = _install_fake_com(monkeypatch)

    assert cli.main(["--backend", backend, 'create project "Demo"']) == 2

    assert backend in capsys.readouterr().err
    assert fake.instances == []


def test_backend_env_refuses_com_command(monkeypatch, capsys):
    """SIMINTECH_CLI_BACKEND=file действует так же, как --backend file."""
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("SIMINTECH_CLI_BACKEND", "file")
    fake = _install_fake_com(monkeypatch)

    assert cli.main(['create project "Demo"']) == 2

    assert "file" in capsys.readouterr().err
    assert fake.instances == []


def test_unknown_backend_refused(monkeypatch, capsys):
    """Неизвестный backend отклоняется кодом 2 без создания COM."""
    monkeypatch.setattr(sys, "platform", "win32")
    fake = _install_fake_com(monkeypatch)

    assert cli.main(["--backend", "bogus", "help"]) == 2

    assert "bogus" in capsys.readouterr().err
    assert fake.instances == []
