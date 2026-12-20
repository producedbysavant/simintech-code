"""Проверяемый headless-сценарий записи результата в текстовый файл.

Что показывает:

1. исходный шаблон не открывается и не изменяется: `HeadlessExecutor`
   создаёт изолированную рабочую копию (`stage_project_copy`) и запускает
   типизированный макрос `write_file` уже на копии;
2. результат доказывается независимо: маркер с токеном/opid, манифест входов
   и выходной файл с ожидаемыми строками проверяются до публикации;
3. опубликованный файл читается обратно и сверяется построчно; при
   несовпадении или недоказанном эффекте пример завершается с ошибкой.

Строки соответствуют эталону «Константа 2 -> Усилитель 3 -> В файл»:
на отметках от 0 до 1 с с шагом 0,2 с записывается значение 6.

Запуск (Windows, `mmain.exe` доступен через `SIMINTECH_PATH`):

    python examples/run_to_file.py
    python examples/run_to_file.py --output out.txt --manifest out.json

Явный режим совместимости со старым COM-сценарием (построение модели через
COM и расчёт через `RunTo`, только по флагу `--com`, требует Windows с
зарегистрированным COM-сервером):

    python examples/run_to_file.py --com
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from pathlib import Path
from typing import Optional, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from simintech_api.constants import (  # noqa: E402
    default_output_dir,
    find_model_template,
)
from simintech_api.headless import (  # noqa: E402
    EffectStatus,
    ExecutionLimits,
    HeadlessConfig,
    HeadlessError,
    HeadlessExecutor,
    PublicationStatus,
    TypedMacroRequest,
    WorkspacePolicy,
)

#: Стандартный каталог результатов (`constants.default_output_dir`). То же
#: соглашение использует MCP-сервер: он читает `read_output_file` только
#: оттуда, поэтому файл примера удаётся прочитать и через MCP.
OUT_DIR = default_output_dir()
OUT = os.path.join(OUT_DIR, "simintech_run_to_file.txt")

#: Шаг записи в файл, с
SAMPLE_STEP = 0.2
#: Значение эталона: Константа 2 * Усилитель 3.
SAMPLE_VALUE = 6.0


def expected_lines(
    end_time: float = 1.0,
    step: float = SAMPLE_STEP,
    value: float = SAMPLE_VALUE,
) -> tuple[str, ...]:
    """Ожидаемые строки файла результата на отметках от 0 до `end_time`."""
    if step <= 0:
        raise ValueError("шаг записи должен быть положительным")
    count = int(round(end_time / step))
    lines: list[str] = []
    for index in range(count + 1):
        moment = index * step
        if abs(moment - round(moment)) < 1e-9:
            moment_text = str(int(round(moment)))
        else:
            moment_text = f"{moment:.12g}"
        lines.append(f"{moment_text} {value:.12g}")
    return tuple(lines)


def _same_target(first: Path, second: Path) -> bool:
    try:
        if first.exists() and second.exists() and os.path.samefile(
                first, second):
            return True
    except OSError:
        pass
    return os.path.normcase(os.path.realpath(first)) == os.path.normcase(
        os.path.realpath(second))


def _write_manifest(path: Path, result) -> None:
    manifest = result.public_manifest()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(manifest.to_json(indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except BaseException:
        try:
            os.remove(temp_name)
        except OSError:
            pass
        raise


def _run_headless(
    template: Path,
    output: Path,
    *,
    end_time: float,
    step: float,
    timeout: float,
    manifest: Optional[Path],
    config: Optional[HeadlessConfig],
) -> int:
    """Изолированная копия шаблона + типизированный макрос и проверка строк."""
    lines = expected_lines(end_time, step)
    if config is None:
        engine_config = HeadlessConfig(
            limits=ExecutionLimits(timeout_s=float(timeout)))
    else:
        engine_config = config
    try:
        policy = engine_config.effective_policy()
        policy.validate_target_path(
            str(output),
            forbidden_roots=(str(template.resolve().parent),),
            label="output",
        )
        if manifest is not None:
            policy.validate_target_path(str(manifest), label="manifest")
            if _same_target(manifest, template):
                raise HeadlessError(
                    "manifest совпадает с файлом шаблона: запись запрещена")
            if _same_target(manifest, output):
                raise HeadlessError(
                    "manifest совпадает с выходным файлом: запись запрещена")
    except HeadlessError as exc:
        print("Сценарий не подтверждён:", exc, file=sys.stderr)
        return 1
    output.parent.mkdir(parents=True, exist_ok=True)
    typed = TypedMacroRequest(
        kind="write_file",
        project_path=str(template),
        output_path="simintech_run_to_file.txt",
        marker_path="",
        lines=lines,
    )
    executor = HeadlessExecutor(engine_config)
    result = executor.run_macro(
        source_path=str(template),
        typed=typed,
        output_path=str(output),
        publish=True,
        overwrite=True,
        timeout_s=float(timeout),
    )
    print("шаблон:", template)
    print("opid:", result.opid)
    print("процесс:", result.process_status.value,
          "эффект:", result.effect_status.value,
          "публикация:", result.publication_status.value,
          "очистка:", result.cleanup_status.value)
    if manifest is not None:
        _write_manifest(manifest, result)
    if not result.verified or result.publication_status is not (
            PublicationStatus.PUBLISHED) or result.effect_status is not (
                EffectStatus.VERIFIED):
        detail = result.error or "; ".join(result.warnings) or (
            "результат не подтверждён")
        print("Сценарий не подтверждён:", detail, file=sys.stderr)
        return 1
    if not output.is_file():
        print("Файл результата не создан:", output)
        return 1
    actual = tuple(output.read_text(
        encoding="utf-8", errors="replace").splitlines())
    if actual != lines:
        print("Строки результата не совпали с ожидаемыми:", file=sys.stderr)
        print("ожидалось:", list(lines), file=sys.stderr)
        print("получено:", list(actual), file=sys.stderr)
        return 1
    print(f"\n{output}: строк {len(actual)}")
    for line in actual:
        print("  ", line)
    return 0


def _run_com_compatibility(
    template: Path,
    output: Path,
    *,
    end_time: float,
    step: float,
) -> int:
    """Явный режим совместимости: старый COM-сценарий из шаблона."""
    # Импорт и подключение COM только по явному флагу --com.
    from simintech_api import COMClient, Project

    try:
        WorkspacePolicy().validate_target_path(
            str(output),
            forbidden_roots=(str(template.resolve().parent),),
            label="output",
        )
    except HeadlessError as exc:
        print("Сценарий не подтверждён:", exc, file=sys.stderr)
        return 1
    print("Режим совместимости COM: явное подключение COMClient().connect()")
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        output.unlink()
    client = COMClient().connect()
    try:
        project = Project.from_template(client)
        project.set_calc_end_time(end_time)
        page = project.get_main_page()

        const = page.create_block("Константа", 100.0, 100.0)
        const.set_property("a", 2.0)
        const.init()

        gain = page.create_block("Усилитель", 300.0, 100.0)
        gain.set_property("a", 3.0)
        gain.init()

        sink = page.create_block("В файл", 500.0, 100.0)
        sink.set_property("filename", str(output))
        sink.set_property("count", 1)
        sink.set_property("step", f"[{step}]")
        sink.init()

        const.connect(gain)
        gain.connect(sink)
        print(
            f"схема: {const.get_name()} -> {gain.get_name()} -> "
            f"{sink.get_name()}")

        sim = project.simulation()
        sim.start()
        reached = sim.run_to(end_time)
        print("модельное время:", sim.get_time())
        if not reached:
            print("Расчёт не дошёл до заданной отметки. Частая причина - "
                  "у блока не соединён вход: это молча останавливает расчёт "
                  "всей модели.")
        sim.stop()
        project.close()
    finally:
        client.disconnect()
    if not output.is_file():
        print("Файл результата не создан:", output)
        return 1
    lines = output.read_text(
        encoding="utf-8", errors="replace").splitlines()
    print(f"\n{output}: строк {len(lines)}")
    for line in lines:
        print("  ", line)
    return 0


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    config: Optional[HeadlessConfig] = None,
) -> int:
    parser = argparse.ArgumentParser(
        description="Запись результата расчёта в текстовый файл (headless).")
    parser.add_argument("--template", type=Path, default=None,
                        help="файл шаблона модели")
    parser.add_argument("--output", type=Path, default=Path(OUT),
                        help="выходной текстовый файл")
    parser.add_argument("--end-time", type=float, default=1.0,
                        help="конечное время расчёта, с")
    parser.add_argument("--step", type=float, default=SAMPLE_STEP,
                        help="шаг записи строк, с")
    parser.add_argument("--timeout", type=float, default=300.0,
                        help="тайм-аут операции, с")
    parser.add_argument("--manifest", type=Path, default=None,
                        help="куда записать публичный манифест операции")
    parser.add_argument("--com", action="store_true",
                        help="явный режим совместимости: старый COM-сценарий")
    args = parser.parse_args(argv)

    template_value = (
        str(args.template) if args.template is not None
        else find_model_template()
    )
    if not template_value:
        print("Шаблон модели не найден. Задайте SIMINTECH_TEMPLATE "
              "или SIMINTECH_PATH, либо --template.")
        return 1
    template = Path(template_value)
    if not template.is_file():
        print("Файл шаблона не найден:", template, file=sys.stderr)
        return 1
    if args.com:
        return _run_com_compatibility(
            template, args.output,
            end_time=args.end_time, step=args.step)
    return _run_headless(
        template,
        args.output,
        end_time=args.end_time,
        step=args.step,
        timeout=args.timeout,
        manifest=args.manifest,
        config=config,
    )


if __name__ == "__main__":
    raise SystemExit(main())
