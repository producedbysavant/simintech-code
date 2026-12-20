"""Запуск макроса SimInTech через headless-фасад с логом и отменой.

Пример::

    python examples/run_macro.py macros.txt
    python examples/run_macro.py macros.txt --log mmain_run.log
    python examples/run_macro.py macros.txt --manifest result.json

Требуется Windows-версия SimInTech и путь к `mmain.exe`: переменная окружения
`SIMINTECH_PATH` либо путь по умолчанию (см. `simintech_api.cli_runner`).
Процесс запускается через headless ProcessRunner (Job Object/группа), аренду
профиля и журнал операций; Ctrl+C выставляет токен отмены исполнителя, а не
убивает только процесс-обёртку.
"""
from __future__ import annotations

import argparse
import signal
import sys
import threading
from pathlib import Path
from typing import Optional, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from simintech_api.cli_runner import CLIAdapter  # noqa: E402
from simintech_api.headless import HeadlessConfig, ProcessStatus  # noqa: E402


def _write_manifest(path: Path, result) -> None:
    """Записать ограниченный публичный манифест операции."""
    manifest = result.public_manifest()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(manifest.to_json(indent=2) + "\n", encoding="utf-8")


def _emit_lines(stdout: str, stderr: str, log) -> None:
    """Вывести и сохранить захваченные потоки процесса."""
    for line in stdout.splitlines():
        print(line, flush=True)
        if log is not None:
            log.write(line + "\n")
            log.flush()
    for line in stderr.splitlines():
        print(line, file=sys.stderr, flush=True)
        if log is not None:
            log.write(line + "\n")
            log.flush()


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    config: Optional[HeadlessConfig] = None,
) -> int:
    """Запустить макрос и вывести его вывод построчно."""
    parser = argparse.ArgumentParser(description="Запуск макроса SimInTech.")
    parser.add_argument("macro", type=Path, help="файл макроса")
    parser.add_argument("--log", type=Path, default=None,
                        help="куда дублировать вывод")
    parser.add_argument("--manifest", type=Path, default=None,
                        help="куда записать публичный манифест операции")
    parser.add_argument("--timeout", type=int, default=600,
                        help="тайм-аут в секундах")
    args = parser.parse_args(argv)

    if not args.macro.is_file():
        print(f"Файл макроса не найден: {args.macro}", file=sys.stderr)
        return 2

    cancel = threading.Event()
    previous_handler = None
    handler_installed = False
    try:
        try:
            previous_handler = signal.getsignal(signal.SIGINT)

            def _on_sigint(_signum, _frame):
                cancel.set()

            signal.signal(signal.SIGINT, _on_sigint)
            handler_installed = True
        except (ValueError, OSError):
            handler_installed = False

        try:
            if config is None:
                cli = CLIAdapter(cancel=cancel)
            else:
                cli = CLIAdapter(config=config, cancel=cancel)
        except FileNotFoundError as exc:
            print(str(exc), file=sys.stderr)
            return 2

        macro_path = str(args.macro.resolve())
        cmd = cli.build_cmd("/macros", macro_path)
        print("Запуск:", " ".join(cmd), flush=True)

        log = None
        try:
            log = args.log.open("w", encoding="utf-8") if args.log else None
            result = cli.run_macro_file(macro_path, timeout=args.timeout)
            data = result.data if isinstance(result.data, dict) else {}
            stdout = str(data.get("stdout", ""))
            stderr = str(data.get("stderr", ""))
            _emit_lines(stdout, stderr, log)
            manifest_path = args.manifest
            if manifest_path is None and args.log is not None:
                manifest_path = args.log.with_name(
                    args.log.name + ".manifest.json")
            if manifest_path is not None:
                _write_manifest(manifest_path, result.result)
            if result.result.process_status is ProcessStatus.CANCELLED:
                print("\nПрервано пользователем", file=sys.stderr)
                return 130
            if result.message and result.result.process_status is not (
                    ProcessStatus.COMPLETED) and not result.success:
                print(result.message, file=sys.stderr)
            code = result.result.returncode
            if code is None:
                code = 0 if result.success else 1
            print(f"\nЗавершён с кодом {code}")
            return int(code)
        except KeyboardInterrupt:
            cancel.set()
            print("\nПрервано пользователем", file=sys.stderr)
            return 130
        finally:
            if log is not None:
                log.close()
    finally:
        if handler_installed:
            try:
                signal.signal(signal.SIGINT, previous_handler)
            except (ValueError, OSError):
                pass


if __name__ == "__main__":
    raise SystemExit(main())
