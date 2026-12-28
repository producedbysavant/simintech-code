"""Единственное место сборки argv для mmain.exe.

Команда всегда собирается как список раздельных элементов, без оболочки и
без склеенных строк вида `"/saveas путь"`: mmain.exe получает argv списком,
где опция и её значение стоят отдельными элементами.

Часть форм (`/packmacros`, `/projmacros`) не подтверждена на живой
поставке. Они собраны отдельными функциями с явными предупреждениями, чтобы
вызывающий не принял их за проверенный штатный путь.
"""

from __future__ import annotations

from typing import List, Optional

from .args import (
    MAX_MACRO_BYTES,
    format_number,
    validate_path_arg,
    validate_positive_number,
)
from .errors import CliValidationError

SILENT_MODE = "/silentmode"

#: `/packmacros` известен по наблюдениям библиотеки, но не подтверждён на
#: живой поставке: кандидат, работоспособность не обещается.
PACKMACROS_STATUS = "candidate_unverified"
PACKMACROS_WARNING = (
    "Форма /packmacros не подтверждена на живой поставке: это кандидат, "
    "а не проверенный штатный путь; результат проверяйте по эффекту."
)

#: `/projmacros` в замере 06.10.2026 не исполнил макрос и оставил процесс
#: живым. Функция оставлена только как явный совместимый метод.
PROJMACROS_STATUS = "unverified"
PROJMACROS_WARNING = (
    "Форма /projmacros не подтверждена на живой поставке (замер 06.10.2026: "
    "макрос не исполнился, процесс остался жив); используйте только как "
    "явный совместимый режим."
)


def _validated_mmain(mmain_path: str) -> str:
    return validate_path_arg(mmain_path, "mmain_path")


def build_macro_command(mmain_path: str, macro_path: str) -> List[str]:
    """`mmain.exe /silentmode /macros <path>` раздельными элементами."""
    return [
        _validated_mmain(mmain_path),
        SILENT_MODE,
        "/macros",
        validate_path_arg(macro_path, "macro_path"),
    ]


def build_save_as_command(
    mmain_path: str, project_path: str, output_path: str
) -> List[str]:
    """`/silentmode <project> /saveas <output> /close /exit`."""
    return [
        _validated_mmain(mmain_path),
        SILENT_MODE,
        validate_path_arg(project_path, "project_path"),
        "/saveas",
        validate_path_arg(output_path, "output_path"),
        "/close",
        "/exit",
    ]


def build_open_project_command(
    mmain_path: str, project_path: str
) -> List[str]:
    """`/silentmode <project>` без запуска расчёта."""
    return [
        _validated_mmain(mmain_path),
        SILENT_MODE,
        validate_path_arg(project_path, "project_path"),
    ]


def build_run_project_command(
    mmain_path: str,
    project_path: str,
    end_time: Optional[float] = None,
) -> List[str]:
    """`/silentmode <project> [/setparameter endtime <value>]` и запуск."""
    command = [
        _validated_mmain(mmain_path),
        SILENT_MODE,
        validate_path_arg(project_path, "project_path"),
    ]
    if end_time is not None:
        number = validate_positive_number(end_time, "end_time")
        command.extend(["/setparameter", "endtime", format_number(number)])
    command.extend(["/start", "/run", "/exitonstop"])
    return command


def build_run_step_command(
    mmain_path: str, project_path: str
) -> List[str]:
    """`/silentmode <project> /start /runstep /exitonstop`."""
    return [
        _validated_mmain(mmain_path),
        SILENT_MODE,
        validate_path_arg(project_path, "project_path"),
        "/start",
        "/runstep",
        "/exitonstop",
    ]


def build_save_restart_command(
    mmain_path: str, project_path: str, restart_path: str
) -> List[str]:
    """`/silentmode <project> /saverestart <path> /close /exit`."""
    return [
        _validated_mmain(mmain_path),
        SILENT_MODE,
        validate_path_arg(project_path, "project_path"),
        "/saverestart",
        validate_path_arg(restart_path, "restart_path"),
        "/close",
        "/exit",
    ]


def build_load_restart_command(
    mmain_path: str, project_path: str, restart_path: str
) -> List[str]:
    """`/silentmode <project> /loadrestart <path> /close /exit`."""
    return [
        _validated_mmain(mmain_path),
        SILENT_MODE,
        validate_path_arg(project_path, "project_path"),
        "/loadrestart",
        validate_path_arg(restart_path, "restart_path"),
        "/close",
        "/exit",
    ]


def build_generate_code_command(
    mmain_path: str,
    project_path: str,
    output_dir: Optional[str] = None,
) -> List[str]:
    """`/silentmode <project> [/cgsetoutdir <dir>] /gencode /close /exit`."""
    command = [
        _validated_mmain(mmain_path),
        SILENT_MODE,
        validate_path_arg(project_path, "project_path"),
    ]
    if output_dir is not None:
        command.extend([
            "/cgsetoutdir",
            validate_path_arg(output_dir, "output_dir"),
        ])
    command.extend(["/gencode", "/close", "/exit"])
    return command


def build_pack_macro_command(
    mmain_path: str,
    pack_path: str,
    macro_path: str,
    *,
    close_after: bool = True,
) -> List[str]:
    """Кандидатная форма `/silentmode <pack> /packmacros <macro>`.

    `PACKMACROS_STATUS` и `PACKMACROS_WARNING` явно говорят, что форма не
    подтверждена: не обещайте по ней результат до живой пробы.
    """
    command = [
        _validated_mmain(mmain_path),
        SILENT_MODE,
        validate_path_arg(pack_path, "pack_path"),
        "/packmacros",
        validate_path_arg(macro_path, "macro_path"),
    ]
    if close_after:
        command.extend(["/close", "/exit"])
    return command


def build_project_macro_command(
    mmain_path: str,
    macro_path: str,
    *,
    project_path: Optional[str] = None,
    close_after: bool = True,
) -> List[str]:
    """Явный совместимый метод для `/projmacros` с предупреждением.

    Форма не работает на живой поставке (замер 06.10.2026) и оставлена только
    для воспроизведения проб; проект может быть указан до опции.
    """
    command = [_validated_mmain(mmain_path), SILENT_MODE]
    if project_path is not None:
        command.append(validate_path_arg(project_path, "project_path"))
    command.extend(["/projmacros", validate_path_arg(macro_path, "macro_path")])
    if close_after:
        command.extend(["/close", "/exit"])
    return command


def validate_macro_text(
        macro_text: str, max_bytes: int = MAX_MACRO_BYTES) -> str:
    """Проверить текст макроса: строка без NUL и в пределах лимита байт."""
    if not isinstance(macro_text, str):
        raise CliValidationError("macro_text: ожидается строка")
    if "\x00" in macro_text:
        raise CliValidationError("macro_text: NUL-символ недопустим")
    if len(macro_text.encode("utf-8")) > max_bytes:
        raise CliValidationError(
            f"macro_text: длина больше {max_bytes} байт")
    return macro_text
