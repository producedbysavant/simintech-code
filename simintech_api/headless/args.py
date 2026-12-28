"""Аргументы, пути, кодировки и коды выхода headless-запуска SimInTech.

Модуль не запускает процессы: здесь только чистые проверки значений,
поиск `mmain.exe`, декодирование вывода Windows-кодировок и классификация
кодов возврата (включая NTSTATUS). Проверка существования файлов и платформа
подменяются, чтобы поиск установки был управляемым в тестах.
"""

from __future__ import annotations

import math
import ntpath
import os
import re
import sys
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .errors import CliValidationError, MmainNotFoundError

#: Максимальная длина текста макроса (защита от случайной огромной записи).
MAX_MACRO_BYTES = 256 * 1024

#: Кавычки, которые mmain.exe или оболочка могут понять как синтаксис.
_QUOTES = ("\"", "'", "`")

_SAFE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
_OPID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def is_number(text: str) -> bool:
    """Похоже ли значение на конечное число (включая отрицательное).

    Десятичный разделитель допускается и точкой, и запятой: SimInTech
    принимает оба.
    """
    try:
        value = float(text.replace(",", "."))
    except (TypeError, ValueError):
        return False
    return math.isfinite(value)


def _check_common(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise CliValidationError(f"{name}: ожидается непустая строка")
    for ch in value:
        if ch.isspace() or ord(ch) < 32 or ord(ch) == 127:
            raise CliValidationError(
                f"{name}: пробелы и управляющие символы недопустимы "
                f"для mmain.exe: {value!r}")
        if ch in _QUOTES:
            raise CliValidationError(
                f"{name}: кавычки недопустимы для mmain.exe: {value!r}")
    return value


def validate_arg(value: str, name: str = "arg", *,
                 option_like: bool = False) -> str:
    """Проверить значение аргумента командной строки mmain.exe.

    Пробелы, кавычки и управляющие символы запрещены: mmain.exe разбирает
    собственную командную строку, и такой символ превратил бы значение в
    дополнительные опции. При `option_like=True` запрещены ведущие `/` и
    `-`, кроме чисел (отрицательное число опцией не является).
    """
    text = _check_common(value, name)
    if option_like and text.startswith(("/", "-")) and not is_number(text):
        raise CliValidationError(
            f"{name}: значение не должно начинаться с '/' или '-' "
            f"(будет принято за опцию mmain.exe): {value!r}")
    return text


def validate_path_arg(value: str, name: str = "path") -> str:
    """Проверить путь-аргумент mmain.exe: пробелы и кириллица допустимы.

    mmain.exe получает аргументы списком и сам разбирает командную строку;
    кавычки, переводы строк и управляющие символы запрещены, а обычные
    пробелы и кириллица в именах проектов допустимы.
    """
    if not isinstance(value, str) or not value:
        raise CliValidationError(f"{name}: ожидается непустая строка")
    for ch in value:
        if ord(ch) < 32 or ord(ch) == 127:
            raise CliValidationError(
                f"{name}: управляющие символы недопустимы: {value!r}")
        if ch in _QUOTES:
            raise CliValidationError(
                f"{name}: кавычки недопустимы: {value!r}")
    return value


def validate_name(value: str, name: str = "name") -> str:
    """Проверить безопасное ASCII-имя параметра или проекта."""
    text = _check_common(value, name)
    if not _SAFE_NAME_RE.fullmatch(text):
        raise CliValidationError(
            f"{name}: недопустимое имя {value!r}; разрешены латиница, "
            f"цифры и символы _ . -")
    return text


def validate_opid(opid: object) -> str:
    """Проверить идентификатор операции: безопасные ASCII-символы."""
    if not isinstance(opid, str) or not _OPID_RE.fullmatch(opid):
        raise CliValidationError(
            f"opid: ожидаются латиница, цифры, '_' или '-' (до 64 символов), "
            f"получено {opid!r}")
    return opid


def validate_positive_number(value: Any, name: str = "value") -> float:
    """Проверить конечное положительное число (для timeout и end_time)."""
    if isinstance(value, bool):
        raise CliValidationError(f"{name}: ожидается число, не bool")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise CliValidationError(
            f"{name}: ожидается число, получено {value!r}") from exc
    if not math.isfinite(number) or number <= 0:
        raise CliValidationError(
            f"{name}: ожидается конечное положительное число, "
            f"получено {value!r}")
    return number


def format_number(value: float) -> str:
    """Компактная запись числа для /setparameter без лишних нулей."""
    if float(value).is_integer():
        return str(int(value))
    return repr(float(value))


# ─── Декодирование вывода ─────────────────────────────────────────

_COMMON_TEXT = set(
    "АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ"
    "абвгдеёжзийклмнопрстуфхцчшщъыьэюя"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "abcdefghijklmnopqrstuvwxyz"
    "0123456789 .,:;!?-+*/=()[]{}\"'"
    "\n\r\t"
)


def _decode_score(text: str) -> int:
    return sum(1 for ch in text if ch in _COMMON_TEXT)


def decode_output(data: Any) -> str:
    """Декодировать вывод mmain.exe: UTF-8, затем cp1251 или cp866.

    UTF-8 проверяется первым: многобайтовые последовательности UTF-8 почти
    всегда неверны как cp1251/cp866. Между cp1251 и cp866 выбор идёт по
    правдоподобию текста: обе однобайтовые кодировки декодируют одни и те же
    байты, но неверная даёт редкие знаки вместо букв.
    """
    if data is None:
        return ""
    if isinstance(data, str):
        return data
    raw = bytes(data)
    try:
        return raw.decode("utf-8")
    except (UnicodeDecodeError, LookupError):
        pass
    variants: List[Tuple[int, str]] = []
    for encoding in ("cp1251", "cp866"):
        try:
            text = raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            text = raw.decode(encoding, errors="replace")
        variants.append((_decode_score(text), text))
    # При равном счёте предпочтение отдаётся cp1251 (родная кодировка
    # русской Windows и справки SimInTech).
    if variants[0][0] >= variants[1][0]:
        return variants[0][1]
    return variants[1][1]


# ─── Коды выхода ──────────────────────────────────────────────────

@dataclass(frozen=True)
class ExitCodeInfo:
    """Разобранный код возврата процесса."""

    code: int
    name: str
    description: str
    ok: bool
    crash: bool

    @property
    def is_success(self) -> bool:
        return self.ok

    @property
    def is_crash(self) -> bool:
        return self.crash

    def __str__(self) -> str:
        return self.description


#: Известные коды NTSTATUS и обычные коды возврата.
_EXIT_CODES: Dict[int, Tuple[str, str, bool, bool]] = {
    0x00000000: ("ok", "успешное завершение (0)", True, False),
    0x00000001: ("error", "ошибка общего вида (код 1)", False, False),
    0xC0000005: (
        "access_violation",
        "нарушение доступа (Access Violation, 0xC0000005)",
        False,
        True,
    ),
    0xC000041D: (
        "fatal_callback",
        "фатальное исключение обратного вызова (0xC000041D)",
        False,
        True,
    ),
    0xC0000409: (
        "stack_buffer_overrun",
        "переполнение буфера стека (0xC0000409)",
        False,
        True,
    ),
    0xC000000D: (
        "invalid_parameter",
        "неверный параметр (0xC000000D)",
        False,
        True,
    ),
    0xC000001D: (
        "illegal_instruction",
        "недопустимая инструкция (0xC000001D)",
        False,
        True,
    ),
    0xC0000135: (
        "dll_not_found",
        "не найдена библиотека DLL (0xC0000135)",
        False,
        True,
    ),
    0xC0000142: (
        "dll_init_failed",
        "сбой инициализации DLL (0xC0000142)",
        False,
        True,
    ),
    0x80000003: (
        "breakpoint",
        "аварийная точка останова (0x80000003)",
        False,
        True,
    ),
    0xE0434352: (
        "dotnet_exception",
        "исключение .NET (0xE0434352)",
        False,
        True,
    ),
}


def _normalize_exit_code(returncode: int) -> int:
    """Привести код к unsigned 32 битам (Windows может отдать знаковый)."""
    return int(returncode) & 0xFFFFFFFF


def classify_exit_code(returncode: int) -> ExitCodeInfo:
    """Классифицировать код возврата mmain.exe, включая NTSTATUS-аварии."""
    code = _normalize_exit_code(returncode)
    known = _EXIT_CODES.get(code)
    if known is not None:
        name, description, ok, crash = known
        return ExitCodeInfo(code=code, name=name, description=description,
                            ok=ok, crash=crash)
    if code == 0:
        return ExitCodeInfo(
            code=0, name="ok",
            description="успешное завершение (0)", ok=True, crash=False)
    if code >= 0x80000000:
        return ExitCodeInfo(
            code=code, name=f"ntstatus_{code:08x}",
            description=f"аварийный код NTSTATUS {code:#010x}",
            ok=False, crash=True)
    return ExitCodeInfo(
        code=code, name=f"exit_{code}",
        description=f"ненулевой код возврата {code}",
        ok=False, crash=False)


# ─── Поиск mmain.exe ──────────────────────────────────────────────

def _default_mmain_candidates(platform: Optional[str] = None) -> List[str]:
    current = platform or sys.platform
    if current == "win32":
        return [r"C:\SimInTech64\bin\mmain.exe"]
    return ["/mnt/c/SimInTech64/bin/mmain.exe"]


_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")


def _is_windows_style_path(value: str) -> bool:
    """Похож ли путь на Windows-путь (диск, UNC или обратные слэши)."""
    if not value:
        return False
    return (
        bool(_WINDOWS_DRIVE_RE.match(value))
        or value.startswith("\\\\")
        or "\\" in value
    )


def _join_candidate_path(base: str, *parts: str) -> str:
    if _is_windows_style_path(base):
        return ntpath.join(base, *parts)
    return os.path.join(base, *parts)


def _absolute_path(path: str) -> str:
    if _is_windows_style_path(path):
        return ntpath.abspath(path)
    return os.path.abspath(path)


def _resolve_mmain_candidate(
        value: str,
        exists: Callable[[str], bool],
        isdir: Callable[[str], bool]) -> Optional[str]:
    if not value:
        return None
    if exists(value):
        return value
    if isdir(value):
        for parts in (("mmain.exe",), ("bin", "mmain.exe")):
            candidate = _join_candidate_path(value, *parts)
            if exists(candidate):
                return candidate
    return None


def find_mmain(
        explicit: Optional[str] = None,
        *,
        env: Optional[Mapping[str, str]] = None,
        platform: Optional[str] = None,
        exists: Optional[Callable[[str], bool]] = None,
        isdir: Optional[Callable[[str], bool]] = None,
        candidate_paths: Optional[Sequence[str]] = None,
) -> str:
    """Найти mmain.exe: явный путь, переменные среды, стандартные места.

    Порядок поиска: `explicit`; `SIMINTECH_MMAIN` (файл или каталог);
    `SIMINTECH_PATH` и `SIMINTECH` (корень поставки, `mmain.exe` или
    `bin/mmain.exe`); затем стандартные пути Windows и WSL
    (`/mnt/c/SimInTech64/bin/mmain.exe`). Проверка существования и платформы
    подменяются через `exists`, `isdir` и `platform`.
    """
    is_file = exists or os.path.isfile
    is_dir = isdir or os.path.isdir
    environment: Mapping[str, str] = env if env is not None else os.environ

    if explicit:
        found = _resolve_mmain_candidate(explicit, is_file, is_dir)
        if found is None:
            raise MmainNotFoundError(
                f"mmain.exe не найден по явному пути: {explicit}")
        return _absolute_path(found)

    for variable in ("SIMINTECH_MMAIN", "SIMINTECH_PATH", "SIMINTECH"):
        raw = (environment.get(variable) or "").strip()
        found = _resolve_mmain_candidate(raw, is_file, is_dir)
        if found is not None:
            return _absolute_path(found)

    candidates = list(candidate_paths) if candidate_paths is not None \
        else _default_mmain_candidates(platform)
    for candidate in candidates:
        if is_file(candidate):
            return _absolute_path(candidate)

    checked = ", ".join(candidates) if candidates else "нет кандидатов"
    raise MmainNotFoundError(
        f"mmain.exe не найден. Укажите путь явно или задайте "
        f"SIMINTECH_MMAIN/SIMINTECH_PATH/SIMINTECH. Проверено: {checked}")
