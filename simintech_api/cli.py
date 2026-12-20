"""CLI-интерфейс simintech-api.

Позволяет выполнять команды ИИ-агента из консоли или скриптов:

    simintech-cli "create project \"Model\"" "add block \"Константа\" as k1 with a=5"

Запуск в интерактивном режиме без аргументов:
    simintech-cli

Аргументы и текст команд разбираются до выбора среды. Справка
(`simintech-cli --help`, `simintech-cli help`) и локальные команды не требуют
Windows, COM и comtypes: COMClient создаётся только для COM-маршрута
(COM-команда или интерактивный режим). Явный выбор среды: `--backend` или
переменная SIMINTECH_CLI_BACKEND (`auto`, `com`, `cli`, `file`); `file` и
`cli` безопасно отказывают COM-команде до создания клиента.
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Any, List, Optional

from .agent import SimInTechAgent, command_needs_com

_BACKENDS = ("auto", "com", "cli", "file")


def __getattr__(name: str) -> Any:
    """Ленивый доступ к `cli.COMClient` для подмены в тестах."""
    if name == "COMClient":
        from . import COMClient
        return COMClient
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _resolve_com_client() -> Any:
    if "COMClient" in globals():
        return globals()["COMClient"]
    from . import COMClient
    return COMClient


def _create_com_client(silent_mode: bool) -> Any:
    return _resolve_com_client()(silent_mode=silent_mode).connect()


def _build_com_agent(silent_mode: bool) -> SimInTechAgent:
    client = _create_com_client(silent_mode)
    return SimInTechAgent(client=client, auto_connect=False)


def _refuse_backend(backend: str) -> int:
    if backend == "file":
        print("simintech-cli: исполнитель 'file' работает только с локальными "
              "операциями и не запускает SimInTech/COM.", file=sys.stderr)
    else:
        print("simintech-cli: исполнитель 'cli' (командная строка SimInTech) "
              "ещё не подключён к этой точке входа; COM-команды не "
              "выполняются.", file=sys.stderr)
    return 2


def main(argv: Optional[List[str]] = None) -> int:
    """Точка входа CLI."""
    parser = argparse.ArgumentParser(
        prog="simintech-cli",
        description="Управление SimInTech через COM API текстовыми командами.",
    )
    parser.add_argument(
        "commands", nargs="*",
        help="одна или несколько команд (выполняются последовательно); "
             "без команд: интерактивный режим",
    )
    parser.add_argument(
        "--no-silent", action="store_true",
        help="не скрывать UI SimInTech",
    )
    parser.add_argument(
        "--backend", default=None,
        help="исполнитель: auto (по умолчанию), com, cli или file; "
             "также задаётся переменной SIMINTECH_CLI_BACKEND",
    )
    args = parser.parse_args(argv)

    backend_raw = args.backend
    if backend_raw is None:
        backend_raw = os.environ.get("SIMINTECH_CLI_BACKEND", "auto")
    backend = (backend_raw or "auto").strip().lower()
    if backend not in _BACKENDS:
        print(f"simintech-cli: неизвестный исполнитель '{backend_raw}'. "
              f"Допустимы: {', '.join(_BACKENDS)}.", file=sys.stderr)
        return 2

    commands = list(args.commands or [])
    needs_com = (not commands) or any(
        command_needs_com(cmd) for cmd in commands)

    if not needs_com:
        # Локальные команды (help и нераспознанный текст) выполняются без COM
        # на любой платформе: клиент не создаётся, mmain.exe не запускается.
        agent = SimInTechAgent(client=None, auto_connect=False,
                               backend=backend)
        return _run_batch(agent, commands)

    if backend in ("file", "cli"):
        return _refuse_backend(backend)

    if sys.platform != "win32":
        print("simintech-cli работает только на Windows (COM API SimInTech).",
              file=sys.stderr)
        return 2

    # Клиент создаётся явно и передаётся агенту: свойства `set_silent_mode`
    # у COMClient нет, режим задаётся при создании клиента, а `--no-silent`
    # не должен подменяться автоподключением агента.
    if commands:
        return _run_batch(_build_com_agent(not args.no_silent), commands)
    return _run_interactive(_build_com_agent(not args.no_silent))


def _run_batch(agent: SimInTechAgent, commands: List[str]) -> int:
    for cmd in commands:
        result = agent.execute(cmd)
        print(result)
        if not result.ok:
            return 1
    return 0


def _run_interactive(agent: SimInTechAgent) -> int:
    print("simintech-cli: интерактивный режим. Наберите 'help' или 'exit'.")
    while True:
        try:
            line = input("sit> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            continue
        if line.lower() in ("exit", "quit", "выход"):
            break
        result = agent.execute(line)
        print(result)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
