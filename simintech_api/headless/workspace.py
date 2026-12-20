"""Рабочая копия, проверка путей и явная публикация для headless-операций.

Модуль создаёт уникальный каталог задания с исключительным созданием, копирует
в него относительное дерево проекта (сам проект, sidecar-файлы `.mgr`/`.db`,
конфигурации `.dbconf`/`.dblocalconf`, относительные субмодели, таблицы и
участников `.pak`), считает отпечаток основы как SHA-256 содержимого и
манифеста зависимостей и проверяет пути до запуска.

Копия рядом с исходником допустима только для относительных ссылок и не
считается изоляцией общей базы: признак `isolated` у такой копии `False`, а
изменяющий запуск с требованием изоляции отвергается.

Публикация выполняется только явно запрошенным вызовом `publish_file` или
`publish_directory`: временный файл создаётся на том же томе, сбрасывается на
диск и заменяет цель атомарным `os.replace` после повторной проверки основы и
цели. Для набора файлов создаётся новая версия каталога с манифестом и
атомарно переключается файл-указатель. Очистка касается только собственного
каталога операции, опознанного по строгому шаблону имени и маркеру.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import sys
import tempfile
import zlib
from dataclasses import dataclass, field
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

import defusedxml.ElementTree as ET

from .args import validate_opid, validate_path_arg
from .errors import CliValidationError, CleanupError

#: Расширения проектов, которые принимаются рабочей копией.
PROJECT_SUFFIXES: Tuple[str, ...] = (".prt", ".xprt", ".pak")

#: Sidecar-файлы проекта: графика и база сигналов.
SIDECAR_SUFFIXES: Tuple[str, ...] = (".mgr", ".db")

#: Файлы настроек базы, лежащие рядом с проектом или базой.
CONFIG_SUFFIXES: Tuple[str, ...] = (".dbconf", ".dblocalconf")

#: Расширения относительных зависимостей, которые переносятся в копию.
DEPENDENCY_SUFFIXES: Tuple[str, ...] = (
    ".prt", ".xprt", ".mgr", ".db", ".dbconf", ".dblocalconf", ".pak",
    ".tbl", ".dat", ".alt", ".inc", ".table", ".txt", ".xml", ".json",
)

#: Предел размера сканируемого текста проекта.
_MAX_SCAN_BYTES = 16 * 1024 * 1024
#: Предел глубины обхода дерева задания и каталога публикации.
MAX_TREE_DEPTH = 256
_CHUNK = 1024 * 1024

_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_WIN_ROOT_RE = re.compile(r"^[\\/](?![\\/])")
_UNC_PREFIX = "\\\\"
_UNC_DEVICE_PREFIX = "\\\\?\\UNC\\"
_WORKSPACE_NAME_RE = re.compile(
    r"^(?:\.simintech-op-)?([A-Za-z0-9_-]+)-([A-Za-z0-9_-]{8,80})$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{8,80}$")
_SAFE_REL_PART_RE = re.compile(r"^[^\\/:*?\"<>|\x00-\x1f]+$")
_DEP_RE = re.compile(
    r"[^\s<>`'\"=;,()\[\]]+\.(?:"
    + "|".join(ext.lstrip(".") for ext in DEPENDENCY_SUFFIXES)
    + r")",
    re.IGNORECASE,
)
_EMBEDDED_WIN_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s<>`'\"]+")
_EMBEDDED_UNC_RE = re.compile(r"\\\\[^\s<>`'\"]+")
_EMBEDDED_POSIX_RE = re.compile(
    r"(?<![\w:/])/(?:[^\s<>`'\"]+/)+[^\s<>`'\"]+")
_TEXT_TOKEN_RE = re.compile(r"[^\s<>`'\"=;,()\[\]]+")


class WorkspaceError(CliValidationError):
    """Ошибка рабочей копии, проверки путей или публикации."""


class PathPolicyError(WorkspaceError):
    """Путь нарушает политику изоляции или разрешённых корней."""


class SourceChangedError(WorkspaceError):
    """Исходник или зависимость изменились во время операции."""


class PublicationError(WorkspaceError):
    """Публикация результата не выполнена."""


class PublicationConflictError(PublicationError):
    """Цель публикации существует или изменилась конкурентно."""


class ProjectAuditError(WorkspaceError):
    """Внешние пути проекта проверить не удалось: запуск запрещён."""


#: Итоги анализа внешних путей проекта.
AUDIT_VERIFIED = "verified"
AUDIT_FORBIDDEN = "forbidden"
AUDIT_UNVERIFIABLE = "unverifiable"


@dataclass(frozen=True)
class ProjectAuditResult:
    """Результат анализа внешних путей: проверено, запрещено или неизвестно."""

    status: str
    findings: Tuple["OutputFinding", ...] = ()
    reason: str = ""


def default_transaction_root(
    env: Optional[Mapping[str, str]] = None,
) -> str:
    """Каталог транзакций: `%LOCALAPPDATA%/simintech-mcp/txn` или аналог.

    На Windows это `%LOCALAPPDATA%\\simintech-mcp\\txn`; на Linux без
    `LOCALAPPDATA` используется `$XDG_STATE_HOME/simintech-mcp/txn` или
    `~/.local/state/simintech-mcp/txn`. Переменная `SIMINTECH_TXN_ROOT`
    переопределяет каталог (нужна тестам и явной настройке).
    """
    environment = env if env is not None else os.environ
    override = (environment.get("SIMINTECH_TXN_ROOT") or "").strip()
    if override:
        return os.path.abspath(override)
    local = (environment.get("LOCALAPPDATA") or "").strip()
    if local:
        return os.path.join(local, "simintech-mcp", "txn")
    xdg = (environment.get("XDG_STATE_HOME") or "").strip()
    if xdg:
        return os.path.join(xdg, "simintech-mcp", "txn")
    home = os.path.expanduser("~")
    if home and home != "~":
        return os.path.join(
            home, ".local", "state", "simintech-mcp", "txn")
    return os.path.join(tempfile.gettempdir(), "simintech-mcp", "txn")


def is_network_path(path: str) -> bool:
    """Похож ли путь на сетевой (UNC или `//host/share`)."""
    if not isinstance(path, str):
        return False
    text = path.strip()
    if not text:
        return False
    if text.startswith(_UNC_DEVICE_PREFIX) or text.upper().startswith(
            _UNC_DEVICE_PREFIX.upper()):
        return True
    return text.startswith(_UNC_PREFIX) or text.startswith("//")


def is_absolute_path(path: str) -> bool:
    """Абсолютный ли путь с точки зрения Windows или текущей ОС.

    Распознаются диск Windows (`C:\\...`, `C:/...`), drive-relative пути
    (`C:...`), UNC, корневые пути с ведущим слэшем и обычные абсолютные пути
    текущей платформы.
    """
    if not isinstance(path, str):
        return False
    text = path.strip()
    if not text:
        return False
    if _WIN_DRIVE_RE.match(text) or is_network_path(text):
        return True
    if text.startswith(("\\", "/")):
        return True
    return os.path.isabs(text)


def _path_key(path: str) -> str:
    """Нормализованный ключ пути для сравнения на текущей платформе."""
    value = os.path.abspath(path)
    return os.path.normcase(os.path.realpath(value))


def _windows_style(path: str) -> bool:
    return (
        path.startswith(_UNC_PREFIX)
        or (len(path) >= 2 and path[1] == ":")
        or "\\" in path
    )


def is_within(child: str, root: str) -> bool:
    """Лежит ли `child` внутри `root` или равен ему (после разрешения ссылок)."""
    child_key = _path_key(child)
    root_key = _path_key(root)
    if child_key == root_key:
        return True
    try:
        base = os.path.commonpath([child_key, root_key])
    except ValueError:
        return False
    return base == root_key and len(child_key) > len(root_key)


def same_file(first: str, second: str) -> bool:
    """Указывают ли пути на один файл (алиасы, ссылки, жёсткие ссылки)."""
    if not first or not second:
        return False
    try:
        if os.path.exists(first) and os.path.exists(second):
            if os.path.samefile(first, second):
                return True
    except OSError:
        pass
    return _path_key(first) == _path_key(second)


def _is_reparse_or_link(path: str) -> bool:
    """Symlink, junction или иная точка повторной сборки Windows."""
    try:
        if os.path.islink(path):
            return True
    except OSError:
        return False
    if sys.platform == "win32":
        try:
            st = os.lstat(path)
        except OSError:
            return False
        attrs = getattr(st, "st_file_attributes", 0)
        flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        if attrs & flag:
            return True
        isjunction = getattr(os.path, "isjunction", None)
        if callable(isjunction):
            try:
                if bool(isjunction(path)):
                    return True
            except OSError:
                return False
    return False


def _lexically_within(path: str, root: str) -> bool:
    """Лежит ли путь внутри каталога без разрешения ссылок."""
    try:
        child = os.path.normcase(os.path.abspath(path))
        base = os.path.normcase(os.path.abspath(root))
        return os.path.commonpath([child, base]) == base
    except ValueError:
        return False


def _has_symlink_component(path: str) -> bool:
    """Есть ли symlink или junction среди существующих компонент пути."""
    absolute = os.path.abspath(path)
    drive, rest = os.path.splitdrive(absolute)
    parts = [part for part in rest.replace("\\", "/").split("/") if part]
    current = drive + os.sep if drive else os.sep
    for part in parts:
        current = os.path.join(current, part)
        if not os.path.exists(current) and not _is_reparse_or_link(current):
            break
        if _is_reparse_or_link(current):
            return True
        try:
            resolved = os.path.realpath(current)
            if os.path.normcase(os.path.abspath(current)) != os.path.normcase(
                    resolved):
                return True
        except OSError:
            return True
    return False


def _make_writable(path: str) -> None:
    """Снять признак только для чтения у обычного файла копии.

    Ссылки и точки повторной сборки не трогаются: `chmod` по такому пути
    изменил бы права цели вне каталога задания. Жёсткие ссылки тоже
    пропускаются, чтобы не ослаблять права файла за пределами копии.
    """
    try:
        info = os.lstat(path)
    except OSError:
        return
    if not stat.S_ISREG(info.st_mode):
        return
    if getattr(info, "st_nlink", 1) != 1:
        return
    if _is_reparse_or_link(path):
        return
    mode = info.st_mode
    if mode & stat.S_IWRITE:
        return
    try:
        os.chmod(path, mode | stat.S_IWRITE | stat.S_IWUSR)
    except OSError:
        pass


def _strip_value(value: str) -> str:
    text = value.strip()
    while len(text) >= 2 and text[0] in "`'\"" and text[-1] == text[0]:
        text = text[1:-1].strip()
    return text


def decode_text_bytes(raw: bytes) -> str:
    """Декодировать текстовый файл проекта: UTF-8 с BOM, UTF-8, cp1251.

    Строгая UTF-8 при наличии BOM: испорченный байт не маскируется.
    """
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1251")


def _looks_like_absolute_reference(value: str) -> bool:
    text = _strip_value(value)
    if not text or "\n" in text:
        return False
    return is_absolute_path(text)


def _windows_canonical_part(part: str) -> str:
    """Канонизировать компонент пути по правилам Win32.

    Win32 отбрасывает завершающие пробелы и точки в компоненте, поэтому
    `.. `, `.. .` и `..` указывают на родительский каталог. Пустой после
    очистки компонент (`...`, `. `) ведёт себя как текущий каталог.
    """
    if part in (".", ".."):
        return part
    trimmed = part.rstrip(" .")
    if trimmed in (".", ".."):
        return trimmed
    return trimmed or "."


def _looks_like_relative_escape(value: str) -> bool:
    """Относительный путь с `..`, выходящий выше корня копии проекта.

    Учитываются правила Windows: drive-relative (`C:...`) считается
    абсолютной ссылкой, NUL и двоеточие в компоненте отвергаются, а
    завершающие точки и пробелы компонентов (`.. `, `.. .`) снимаются до
    подсчёта глубины. Длина строки не делает проверку мягче.
    """
    text = _strip_value(value)
    if not text or "\n" in text:
        return False
    if "\x00" in text:
        return True
    if is_network_path(text) or is_absolute_path(text):
        return False
    normalized = text.replace("\\", "/")
    has_separator = "/" in normalized
    depth = 0
    for raw_part in normalized.split("/"):
        if ":" in raw_part:
            head = raw_part.split(":", 1)[0].rstrip(" .")
            if has_separator or head in (".", ".."):
                return True
        part = _windows_canonical_part(raw_part)
        if part in ("", "."):
            continue
        if part == "..":
            if depth == 0:
                return True
            depth -= 1
        else:
            depth += 1
    return False


def _embedded_relative_escapes(text: str) -> Tuple[str, ...]:
    """Найти относительные выходы `..` внутри произвольного текста."""
    found: List[str] = []
    seen: set[str] = set()
    for match in _TEXT_TOKEN_RE.finditer(text):
        token = match.group(0).strip("`'\"")
        if token and _looks_like_relative_escape(token) \
                and token not in seen:
            seen.add(token)
            found.append(token)
    return tuple(found)


def _path_in_any(path: str, roots: Sequence[str]) -> bool:
    return any(is_within(path, root) for root in roots if root)


def _canonical_roots(roots: Sequence[str]) -> Tuple[str, ...]:
    return tuple(_path_key(root) for root in roots if root)


def _is_within_keys(child_key: str, root_keys: Sequence[str]) -> bool:
    for root_key in root_keys:
        if child_key == root_key:
            return True
        try:
            if os.path.commonpath([child_key, root_key]) == root_key:
                return True
        except ValueError:
            continue
    return False


@dataclass(frozen=True)
class Fingerprint:
    """Отпечаток файла: SHA-256 содержимого и подсказка mtime/size."""

    path: str
    relative_path: str = ""
    role: str = "file"
    size: int = 0
    mtime_ns: Optional[int] = None
    sha256: str = ""

    def same_hint(self, other: "Fingerprint") -> bool:
        """Совпадает ли подсказка `mtime_ns + size` (не доказательство)."""
        return self.size == other.size and self.mtime_ns == other.mtime_ns

    def content_matches(self, other: "Fingerprint") -> bool:
        """Доказанное сравнение по SHA-256 содержимого."""
        return bool(self.sha256) and self.sha256 == other.sha256

    def to_manifest_dict(self) -> Dict[str, Any]:
        return {
            "relative_path": self.relative_path,
            "role": self.role,
            "size": int(self.size),
            "mtime_ns": self.mtime_ns,
            "sha256": self.sha256,
        }


def compute_fingerprint(
    path: str,
    *,
    relative_path: str = "",
    role: str = "file",
    max_bytes: Optional[int] = None,
) -> Fingerprint:
    """Посчитать SHA-256 содержимого файла и подсказку mtime/size."""
    if not path:
        raise WorkspaceError("пустой путь отпечатка")
    if is_network_path(path):
        raise PathPolicyError(f"сетевой путь запрещён: {path}")
    try:
        info = os.stat(path)
    except OSError as exc:
        raise WorkspaceError(
            f"файл отпечатка недоступен: {os.path.basename(path)}: "
            f"{type(exc).__name__}") from exc
    if not os.path.isfile(path):
        raise WorkspaceError(
            f"отпечаток ожидает файл: {os.path.basename(path)}")
    if max_bytes is not None and info.st_size > max_bytes:
        raise WorkspaceError(
            f"файл {os.path.basename(path)} больше предела {max_bytes} байт")
    digest = hashlib.sha256()
    size = 0
    try:
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(_CHUNK)
                if not chunk:
                    break
                size += len(chunk)
                digest.update(chunk)
    except OSError as exc:
        raise WorkspaceError(
            f"файл не прочитан для отпечатка: {os.path.basename(path)}: "
            f"{type(exc).__name__}") from exc
    return Fingerprint(
        path=path,
        relative_path=relative_path or os.path.basename(path),
        role=role,
        size=size,
        mtime_ns=info.st_mtime_ns,
        sha256=digest.hexdigest(),
    )


def fingerprint_optional(
    path: str, *, relative_path: str = "", role: str = "file"
) -> Optional[Fingerprint]:
    """Отпечаток существующего файла или `None`, если файла нет."""
    if not path or not os.path.exists(path):
        return None
    return compute_fingerprint(path, relative_path=relative_path, role=role)


@dataclass(frozen=True)
class OutputFinding:
    """Найденная абсолютная или сетевая ссылка в свойствах или макросе."""

    path: str
    kind: str
    value: str
    detail: str = ""


def find_absolute_references(text: str) -> Tuple[str, ...]:
    """Найти в тексте значения, похожие на абсолютные или сетевые пути."""
    found: List[str] = []
    seen: set[str] = set()
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        candidate = _strip_value(line)
        if not candidate or len(candidate) > 4096:
            continue
        if _looks_like_absolute_reference(candidate):
            if candidate not in seen:
                seen.add(candidate)
                found.append(candidate)
    return tuple(found)


def audit_macro_outputs(
    macro_text: str,
    *,
    allowed_roots: Sequence[str] = (),
) -> Tuple[OutputFinding, ...]:
    """Проверить строковые литералы макроса на абсолютные и сетевые пути.

    Ссылки внутри разрешённых корней (каталог задания) допустимы: они
    проверяемы и направлены в копию. Всё остальное требует отказа до запуска.
    """
    allowed_keys = _canonical_roots(allowed_roots)
    findings: List[OutputFinding] = []
    for match in re.finditer(r'"((?:[^"]|"")*)"', macro_text):
        raw = match.group(1).replace('""', '"')
        if not raw:
            continue
        candidates: List[str] = []
        if _looks_like_absolute_reference(raw):
            candidates.append(raw)
        else:
            candidates.extend(_embedded_absolute_refs(raw))
        for candidate in candidates:
            if is_network_path(candidate):
                findings.append(OutputFinding(
                    path="", kind="network", value=candidate,
                    detail="сетевая ссылка в макросе запрещена"))
                continue
            key = _path_key(candidate) if (
                os.path.exists(candidate) or os.path.isabs(candidate)
            ) else os.path.normcase(os.path.normpath(candidate))
            if allowed_keys and _is_within_keys(key, allowed_keys):
                continue
            findings.append(OutputFinding(
                path="", kind="absolute", value=candidate,
                detail="абсолютный путь вне разрешённого каталога задания"))
        relative_values: List[str] = []
        if _looks_like_relative_escape(raw):
            relative_values.append(raw)
        for token in _embedded_relative_escapes(raw):
            if token not in relative_values:
                relative_values.append(token)
        for value in relative_values:
            findings.append(OutputFinding(
                path="", kind="traversal", value=value,
                detail="относительный путь выходит за разрешённый каталог "
                       "задания"))
    return tuple(findings)


def _embedded_absolute_refs(text: str) -> Tuple[str, ...]:
    """Найти абсолютные и сетевые пути внутри произвольного текста."""
    found: List[str] = []
    seen: set[str] = set()
    for regex in (_EMBEDDED_WIN_RE, _EMBEDDED_UNC_RE, _EMBEDDED_POSIX_RE):
        for match in regex.finditer(text):
            value = match.group(0).strip().strip("`'\"")
            if value and value not in seen:
                seen.add(value)
                found.append(value)
    return tuple(found)


_XML_DECL_RE = re.compile(r"^\s*<\?xml[^>]*\?>", re.IGNORECASE)


def _xml_candidate_values(candidate: str) -> Tuple[str, ...]:
    cleaned = _strip_value(candidate)
    if not cleaned:
        return ()
    values: List[str] = []
    if _looks_like_absolute_reference(cleaned):
        values.append(cleaned)
    elif _looks_like_relative_escape(cleaned):
        values.append(cleaned)
    else:
        values.extend(_embedded_absolute_refs(cleaned))
        values.extend(_embedded_relative_escapes(cleaned))
    return tuple(values)


def _text_values_from_xml(text: str) -> Tuple[Tuple[str, ...], bool]:
    """Потоково собрать значения XML; второй элемент: разобран ли XML."""
    values: List[str] = []
    stripped = _XML_DECL_RE.sub("", text, count=1)
    try:
        for _event, element in ET.iterparse(
                io.StringIO(stripped), events=("end",)):
            candidates: List[str] = []
            if isinstance(element.tag, str):
                candidates.append(element.tag)
            if element.text:
                candidates.append(element.text)
            if element.tail:
                candidates.append(element.tail)
            candidates.extend(element.attrib.values())
            for candidate in candidates:
                values.extend(_xml_candidate_values(candidate))
            element.clear()
    except Exception:                                          # noqa: BLE001
        if "\x00" in text:
            return (), False
        values = []
        values.extend(find_absolute_references(text))
        values.extend(_embedded_absolute_refs(text))
        values.extend(_embedded_relative_escapes(text))
        return tuple(dict.fromkeys(values)), False
    return tuple(dict.fromkeys(values)), True


def _inflate_prt_bounded(
    raw: bytes, limit: int
) -> Tuple[Optional[bytes], str]:
    if len(raw) < 2 or raw[0] != 0x78 or raw[1] not in (
            0x01, 0x5E, 0x9C, 0xDA):
        return None, "файл .prt не имеет признака zlib-формата"
    decompressor = zlib.decompressobj()
    chunks: List[bytes] = []
    total = 0
    pos = 0
    pending = b""
    chunk_size = 64 * 1024
    while True:
        if pending:
            chunk = pending
            pending = b""
        elif pos < len(raw):
            chunk = raw[pos:pos + chunk_size]
            pos += len(chunk)
        else:
            break
        try:
            out = decompressor.decompress(chunk, chunk_size)
        except zlib.error as exc:
            return None, f"повреждённый .prt: {type(exc).__name__}"
        total += len(out)
        if total > limit:
            return None, f"распакованный .prt больше предела анализа {limit}"
        if out:
            chunks.append(out)
        pending = decompressor.unconsumed_tail
        if decompressor.eof:
            break
    try:
        tail = decompressor.flush()
    except zlib.error as exc:
        return None, f"повреждённый .prt: {type(exc).__name__}"
    total += len(tail)
    if total > limit:
        return None, f"распакованный .prt больше предела анализа {limit}"
    if tail:
        chunks.append(tail)
    if not decompressor.eof:
        return None, "поток .prt оборван или не завершён"
    trailing = len(decompressor.unused_data) + len(pending) + (
        len(raw) - pos)
    if trailing:
        return None, "после zlib-потока .prt есть лишние данные"
    return b"".join(chunks), ""


def _read_project_text_result(
    path: str, max_bytes: Optional[int]
) -> Tuple[Optional[str], str]:
    """Прочитать проект как текст или назвать причину, почему нельзя."""
    try:
        info = os.stat(path)
    except OSError as exc:
        return None, f"файл проекта не прочитан: {type(exc).__name__}"
    limit = max_bytes if max_bytes is not None else _MAX_SCAN_BYTES
    if info.st_size > limit:
        return None, (
            f"размер проекта {info.st_size} больше предела анализа {limit}")
    try:
        with open(path, "rb") as handle:
            raw = handle.read(limit + 1)
    except OSError as exc:
        return None, f"файл проекта не прочитан: {type(exc).__name__}"
    if len(raw) > limit:
        return None, f"размер проекта больше предела анализа {limit}"
    suffix = os.path.splitext(path)[1].lower()
    if suffix in (".xprt", ".xml", ".pak", ".tbl", ".txt"):
        try:
            return decode_text_bytes(raw), ""
        except UnicodeDecodeError as exc:
            return None, f"текст проекта не декодирован: {type(exc).__name__}"
    if suffix == ".prt":
        inflated, reason = _inflate_prt_bounded(raw, limit)
        if inflated is None:
            return None, reason
        if len(inflated) < 9:
            return None, "распакованный .prt короче шапки"
        declared = int.from_bytes(inflated[:4], "little")
        if not (16 <= declared <= 0xFFFF) or declared > len(inflated):
            return None, (
                "шапка .prt вне допустимого диапазона или длиннее файла")
        header_text = inflated[:declared].replace(
            b"\x00", b" ").decode("latin-1")
        if (find_absolute_references(header_text)
                or _embedded_absolute_refs(header_text)
                or _embedded_relative_escapes(header_text)):
            return None, "в шапке .prt найдены ссылки на пути"
        body = inflated[declared:]
        try:
            text = decode_text_bytes(body)
        except UnicodeDecodeError as exc:
            return None, (
                f"текст .prt не декодирован: {type(exc).__name__}")
        if "<" not in text or ">" not in text or "\x00" in text:
            return None, "из .prt не извлечён XML-текст для анализа путей"
        return text, ""
    return None, f"формат {suffix or 'без расширения'} не анализируется"


def _read_project_text(path: str, max_bytes: Optional[int]) -> Optional[str]:
    """Прочитать проект как текст, если формат это позволяет."""
    text, _reason = _read_project_text_result(path, max_bytes)
    return text


def _audit_pak_paths(
    project_path: str,
    *,
    allowed_roots: Sequence[str] = (),
    max_bytes: Optional[int] = None,
    seen: Optional[set[str]] = None,
) -> ProjectAuditResult:
    from simintech_api.exceptions import PackError
    from simintech_api.pak import load_pack

    try:
        pack = load_pack(Path(project_path))
    except (PackError, OSError) as exc:
        return ProjectAuditResult(
            AUDIT_UNVERIFIABLE, (),
            f"пакет не разобран для анализа путей: {type(exc).__name__}")
    findings: List[OutputFinding] = []
    resolved_members: List[Path] = []
    pack_root = os.path.realpath(
        os.path.dirname(os.path.abspath(project_path)))
    for project in pack.projects:
        name = str(project.name)
        resolved = pack.resolve(project)
        if is_network_path(name):
            findings.append(OutputFinding(
                path=project_path, kind="network", value=name,
                detail="сетевая ссылка участника пакета запрещена"))
        elif is_absolute_path(name) or resolved is None \
                or _looks_like_relative_escape(name):
            findings.append(OutputFinding(
                path=project_path, kind="absolute", value=name,
                detail="участник пакета вне разрешённого каталога"))
        elif _is_reparse_or_link(str(resolved)) or _has_symlink_component(
                str(resolved)):
            findings.append(OutputFinding(
                path=project_path, kind="absolute", value=name,
                detail="участник пакета содержит ссылку или junction"))
        else:
            resolved_real = os.path.realpath(str(resolved))
            try:
                inside = os.path.commonpath(
                    [resolved_real, pack_root]) == pack_root
            except ValueError:
                inside = False
            if not inside:
                findings.append(OutputFinding(
                    path=project_path, kind="absolute", value=name,
                    detail="участник пакета вне разрешённого каталога "
                           "(символьная ссылка)"))
            else:
                resolved_members.append(resolved)
    if findings:
        return ProjectAuditResult(
            AUDIT_FORBIDDEN, tuple(findings), "найдены недопустимые пути")
    visited = set(seen or ())
    visited.add(_path_key(project_path))
    for member in resolved_members:
        key = _path_key(str(member))
        if key in visited:
            return ProjectAuditResult(
                AUDIT_UNVERIFIABLE, (),
                "циклическая ссылка участников пакета не проверена")
        child = _audit_project_path(
            str(member), allowed_roots=allowed_roots,
            max_bytes=max_bytes, seen=visited)
        if child.status == AUDIT_FORBIDDEN:
            return child
        if child.status == AUDIT_UNVERIFIABLE:
            return child
    return ProjectAuditResult(AUDIT_VERIFIED, (), "")


def _audit_project_path(
    project_path: str,
    *,
    allowed_roots: Sequence[str],
    max_bytes: Optional[int],
    seen: set[str],
) -> ProjectAuditResult:
    if os.path.splitext(project_path)[1].lower() == ".pak":
        return _audit_pak_paths(
            project_path, allowed_roots=allowed_roots,
            max_bytes=max_bytes, seen=seen)
    text, reason = _read_project_text_result(project_path, max_bytes)
    if text is None:
        return ProjectAuditResult(AUDIT_UNVERIFIABLE, (), reason)
    values, parsed = _text_values_from_xml(text)
    allowed_keys = _canonical_roots(allowed_roots)
    findings: List[OutputFinding] = []
    for value in values:
        if is_network_path(value):
            findings.append(OutputFinding(
                path=project_path, kind="network", value=value,
                detail="сетевая ссылка в свойствах проекта запрещена"))
            continue
        if is_absolute_path(value):
            key = _path_key(value) if os.path.isabs(value) \
                else os.path.normcase(os.path.normpath(value))
            if allowed_keys and _is_within_keys(key, allowed_keys):
                continue
            findings.append(OutputFinding(
                path=project_path, kind="absolute", value=value,
                detail="абсолютный путь в свойствах проекта вне задания"))
            continue
        if _looks_like_relative_escape(value):
            findings.append(OutputFinding(
                path=project_path, kind="traversal", value=value,
                detail="относительный путь в свойствах проекта выходит за "
                       "каталог задания"))
    if findings:
        return ProjectAuditResult(
            AUDIT_FORBIDDEN, tuple(findings), "найдены недопустимые пути")
    if not parsed:
        return ProjectAuditResult(
            AUDIT_UNVERIFIABLE, (),
            "XML проекта не разобран для потокового анализа путей")
    return ProjectAuditResult(AUDIT_VERIFIED, (), "")


def audit_project_outputs_result(
    project_path: str,
    *,
    allowed_roots: Sequence[str] = (),
    max_bytes: Optional[int] = None,
) -> ProjectAuditResult:
    """Проверить внешние пути проекта: verified, forbidden или unverifiable."""
    return _audit_project_path(
        project_path, allowed_roots=allowed_roots,
        max_bytes=max_bytes, seen=set())


def audit_project_outputs(
    project_path: str,
    *,
    allowed_roots: Sequence[str] = (),
    max_bytes: Optional[int] = None,
) -> Tuple[OutputFinding, ...]:
    """Найти абсолютные и сетевые выходы в свойствах проекта до запуска.

    Нечитаемый, слишком большой или неразбираемый проект даёт
    `ProjectAuditError`: неизвестный исход не считается разрешением.
    """
    result = audit_project_outputs_result(
        project_path, allowed_roots=allowed_roots, max_bytes=max_bytes)
    if result.status == AUDIT_UNVERIFIABLE:
        raise ProjectAuditError(
            f"внешние пути проекта проверить не удалось: {result.reason}")
    return result.findings


@dataclass(frozen=True)
class WorkspacePolicy:
    """Политика рабочей копии, разрешённых корней и изоляции.

    `allowed_roots` ограничивает чтение исходников, txn root и публикацию,
    если список непуст. `local_copy` разрешает копию рядом с исходником
    только для относительных ссылок и не делает её изоляцией. `require_isolation`
    отвергает изменяющий запуск на неизолированной копии.
    """

    txn_root: Optional[str] = None
    allowed_roots: Tuple[str, ...] = ()
    local_copy: bool = False
    require_isolation: bool = True
    allow_absolute_refs: bool = False
    max_staged_bytes: Optional[int] = None
    max_file_bytes: Optional[int] = None
    artifacts_root: Optional[str] = None

    def root(self) -> str:
        return self.txn_root or default_transaction_root()

    def validate_read_path(self, path: str, label: str = "path") -> str:
        """Нормализовать и проверить путь чтения."""
        if not isinstance(path, str) or not path:
            raise PathPolicyError(f"{label}: пустой путь")
        if "\x00" in path:
            raise PathPolicyError(f"{label}: NUL-символ в пути недопустим")
        if is_network_path(path):
            raise PathPolicyError(f"{label}: сетевой путь запрещён")
        if _has_symlink_component(path):
            raise PathPolicyError(
                f"{label}: symlink или junction в пути запрещён")
        if self.allowed_roots and not _path_in_any(
                path, self.allowed_roots):
            raise PathPolicyError(
                f"{label}: путь вне разрешённых корней")
        return os.path.abspath(path)

    def validate_target_path(
        self,
        target: str,
        *,
        forbidden_roots: Sequence[str] = (),
        allowed_roots: Optional[Sequence[str]] = None,
        label: str = "target",
    ) -> str:
        """Проверить путь публикации: не сеть, не ссылка, не исходное дерево."""
        if not isinstance(target, str) or not target:
            raise PathPolicyError(f"{label}: пустой путь")
        if "\x00" in target:
            raise PathPolicyError(f"{label}: NUL-символ в пути недопустим")
        if is_network_path(target):
            raise PathPolicyError(f"{label}: запись по сетевому пути запрещена")
        if _has_symlink_component(target):
            raise PathPolicyError(
                f"{label}: запись через symlink или junction запрещена")
        roots = self.allowed_roots if allowed_roots is None else tuple(
            allowed_roots)
        if roots and not _path_in_any(target, roots):
            raise PathPolicyError(f"{label}: путь вне разрешённых корней")
        for root in forbidden_roots:
            if root and is_within(target, root):
                raise PathPolicyError(
                    f"{label}: запись в исходное дерево запрещена")
        return os.path.abspath(target)

    def validate_txn_root(
        self, root: str, *, source_paths: Sequence[str] = ()
    ) -> str:
        """Проверить каталог задания: вне исходного дерева и без сети."""
        if is_network_path(root):
            raise PathPolicyError("txn root: сетевой путь запрещён")
        if _has_symlink_component(root):
            raise PathPolicyError(
                "txn root: symlink или junction в пути запрещён")
        if self.allowed_roots and not _path_in_any(root, self.allowed_roots):
            raise PathPolicyError("txn root: путь вне разрешённых корней")
        for source in source_paths:
            if source and is_within(root, os.path.dirname(
                    os.path.abspath(source))):
                raise PathPolicyError(
                    "txn root: каталог задания не должен лежать в исходном "
                    "дереве")
        return os.path.abspath(root)


@dataclass(frozen=True)
class StagedTree:
    """Описание перенесённого дерева: что скопировано и отпечатки основы."""

    workspace_id: str
    token: str
    root: str
    tree_root: str
    project_path: str
    source_path: str
    relative_project_path: str
    isolated: bool
    copied: Tuple[str, ...]
    fingerprints: Tuple[Fingerprint, ...]
    main_fingerprint: Fingerprint
    dependency_manifest_sha256: str
    base_revision: str
    manifest_path: str
    warnings: Tuple[str, ...] = ()

    def relative_files(self) -> Tuple[str, ...]:
        return tuple(item.relative_path for item in self.fingerprints)

    def entries_by_role(self, role: str) -> Tuple[Fingerprint, ...]:
        return tuple(item for item in self.fingerprints if item.role == role)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "format": "simintech-headless-staged/1",
            "workspace_id": self.workspace_id,
            "token": self.token,
            "project_relative_path": self.relative_project_path,
            "isolated": self.isolated,
            "copied": list(self.copied),
            "fingerprints": [
                item.to_manifest_dict() for item in self.fingerprints],
            "dependency_manifest_sha256": self.dependency_manifest_sha256,
            "base_revision": self.base_revision,
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class PublicationResult:
    """Итог публикации одного файла или версии каталога."""

    path: str
    fingerprint: Fingerprint
    replaced: bool = False
    version_path: str = ""
    pointer_path: str = ""
    manifest_sha256: str = ""


def _atomic_write_json(path: str, payload: Mapping[str, Any]) -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        prefix=f".{os.path.basename(path)}.", suffix=".tmp", dir=directory)
    try:
        data = json.dumps(
            payload, ensure_ascii=False, sort_keys=True,
            separators=(",", ":")).encode("utf-8")
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        _fsync_directory(directory)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _fsync_directory(directory: str) -> None:
    if sys.platform == "win32":
        return
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _safe_relative_parts(relative_path: str) -> Tuple[str, ...]:
    if not relative_path or "\x00" in relative_path:
        raise PathPolicyError("пустое или недопустимое относительное имя")
    normalized = relative_path.replace("\\", "/").strip("/")
    if not normalized:
        raise PathPolicyError("пустое относительное имя")
    if is_absolute_path(relative_path):
        raise PathPolicyError(
            f"ожидался относительный путь: {relative_path}")
    parts = tuple(part for part in normalized.split("/") if part not in (
        "", "."))
    if not parts or any(part == ".." for part in parts):
        raise PathPolicyError(
            f"относительный путь выходит за каталог: {relative_path}")
    for part in parts:
        if not _SAFE_REL_PART_RE.match(part):
            raise PathPolicyError(
                f"недопустимое имя в относительном пути: {part!r}")
    return parts


def _clean_relative_ref(value: str) -> str:
    text = _strip_value(value).replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    return text


def _extract_candidates(text: str) -> Tuple[str, ...]:
    """Значения свойств, похожие на ссылки на файлы проекта."""
    found: List[str] = []
    seen: set[str] = set()

    def add(candidate: str) -> None:
        text_value = _strip_value(candidate)
        if not text_value or "\n" in text_value and len(text_value) > 512:
            return
        lines = text_value.replace("\r\n", "\n").replace(
            "\r", "\n").split("\n")
        for line in lines:
            cleaned = _strip_value(line)
            if not cleaned:
                continue
            if is_absolute_path(cleaned) or is_network_path(cleaned):
                if cleaned not in seen:
                    seen.add(cleaned)
                    found.append(cleaned)
                continue
            if _DEP_RE.fullmatch(cleaned) or (
                    "/" in cleaned or "\\" in cleaned) and _DEP_RE.search(
                        cleaned):
                rel = _clean_relative_ref(cleaned)
                if rel and rel not in seen:
                    seen.add(rel)
                    found.append(rel)

    try:
        root = ET.fromstring(text)
    except Exception:                                          # noqa: BLE001
        root = None
    if root is not None:
        for element in root.iter():
            if element.text:
                add(element.text)
            if element.tail:
                add(element.tail)
            for attr_value in element.attrib.values():
                add(attr_value)
    else:
        for line in text.replace("\r\n", "\n").split("\n"):
            for match in _DEP_RE.finditer(line):
                add(match.group(0))
    return tuple(found)


@dataclass
class _PlanEntry:
    source: str
    relative_path: str
    role: str
    warnings: List[str] = field(default_factory=list)


class OperationWorkspace:
    """Уникальный каталог операции с исключительным созданием и манифестом."""

    MANIFEST_NAME = ".workspace-manifest.json"

    def __init__(
        self,
        *,
        opid: str,
        token: str,
        root: str,
        policy: WorkspacePolicy,
        manifest_path: str,
        isolated: bool,
    ) -> None:
        self.opid = opid
        self.token = token
        self.root = root
        self.policy = policy
        self.manifest_path = manifest_path
        self.isolated = isolated
        self.staged: Optional[StagedTree] = None
        self._cleaned = False
        self._owns_root = True

    @classmethod
    def create(
        cls,
        opid: str,
        *,
        policy: Optional[WorkspacePolicy] = None,
        token: Optional[str] = None,
        token_factory: Optional[Callable[[], str]] = None,
        source_paths: Sequence[str] = (),
    ) -> "OperationWorkspace":
        """Создать уникальный каталог операции с исключительным `mkdir`."""
        validate_opid(opid)
        chosen_policy = policy if policy is not None else WorkspacePolicy()
        resolved_sources = tuple(
            item for item in source_paths if item)
        if chosen_policy.local_copy:
            if len(resolved_sources) != 1:
                raise WorkspaceError(
                    "локальная копия рядом с исходником требует ровно один "
                    "исходный файл")
            source = chosen_policy.validate_read_path(
                resolved_sources[0], "source_path")
            parent = os.path.dirname(source) or "."
            isolated = False
        else:
            base_root = chosen_policy.validate_txn_root(
                chosen_policy.root(), source_paths=resolved_sources)
            parent = os.path.join(base_root, "workspaces")
            chosen_policy.validate_txn_root(
                parent, source_paths=resolved_sources)
            isolated = True
        generator = token_factory or (lambda: secrets.token_hex(8))
        last_error: Optional[Exception] = None
        root = ""
        used_token = ""
        for attempt in range(8):
            candidate_token = token if token is not None and attempt == 0 \
                else generator()
            if not _TOKEN_RE.fullmatch(candidate_token):
                raise WorkspaceError(
                    f"недопустимый токен операции: {candidate_token!r}")
            name = f"{opid}-{candidate_token}"
            if not isolated:
                name = f".simintech-op-{name}"
            candidate_root = os.path.join(parent, name)
            if chosen_policy.allowed_roots and not _path_in_any(
                    candidate_root, chosen_policy.allowed_roots):
                raise PathPolicyError(
                    "каталог задания вне разрешённых корней")
            try:
                os.makedirs(parent, exist_ok=True)
                os.mkdir(candidate_root, 0o700)
            except FileExistsError as exc:
                last_error = exc
                if token is not None and attempt == 0:
                    raise WorkspaceError(
                        f"каталог операции уже существует: {name}") from exc
                continue
            except OSError as exc:
                raise WorkspaceError(
                    f"каталог задания не создан: {type(exc).__name__}") \
                    from exc
            root = candidate_root
            used_token = candidate_token
            break
        if not root:
            raise WorkspaceError(
                f"не удалось исключительно создать каталог операции: "
                f"{last_error}")
        manifest_path = os.path.join(root, cls.MANIFEST_NAME)
        _atomic_write_json(manifest_path, {
            "format": "simintech-headless-workspace/1",
            "opid": opid,
            "token": used_token,
            "isolated": isolated,
            "root_name": os.path.basename(root),
        })
        return cls(
            opid=opid,
            token=used_token,
            root=root,
            policy=chosen_policy,
            manifest_path=manifest_path,
            isolated=isolated,
        )

    @property
    def cleaned(self) -> bool:
        return self._cleaned

    @property
    def tree_root(self) -> str:
        return os.path.join(self.root, "tree")

    def _plan_tree(self, source_path: str) -> Tuple[List[_PlanEntry], List[str]]:
        policy = self.policy
        source = policy.validate_read_path(source_path, "source_path")
        if not os.path.isfile(source):
            raise WorkspaceError(
                f"исходный проект не найден: {os.path.basename(source)}")
        suffix = os.path.splitext(source)[1].lower()
        if suffix not in PROJECT_SUFFIXES:
            raise WorkspaceError(
                f"формат проекта не поддержан рабочей копией: {suffix}")
        source_dir = os.path.dirname(source)
        entries: List[_PlanEntry] = []
        by_rel: Dict[str, _PlanEntry] = {}
        warnings: List[str] = []
        total_bytes = 0

        def add_entry(abs_path: str, relative_path: str, role: str,
                      *, required: bool) -> bool:
            nonlocal total_bytes
            canonical_ref = _path_key(abs_path)
            parts = _safe_relative_parts(relative_path)
            rel = "/".join(parts)
            if rel in by_rel:
                if by_rel[rel].role == "project" and role != "project":
                    return True
                return False
            if not os.path.exists(abs_path):
                if required:
                    raise WorkspaceError(
                        f"зависимость не найдена: {rel}")
                return False
            if not os.path.isfile(abs_path):
                raise WorkspaceError(f"зависимость не файл: {rel}")
            if _is_reparse_or_link(abs_path):
                resolved = os.path.realpath(abs_path)
                if not is_within(resolved, source_dir):
                    raise PathPolicyError(
                        f"ссылка выводит за исходное дерево: {rel}")
            if not is_within(abs_path, source_dir):
                raise PathPolicyError(
                    f"путь вне исходного дерева: {rel}")
            del canonical_ref
            try:
                size = os.path.getsize(abs_path)
            except OSError as exc:
                raise WorkspaceError(
                    f"размер зависимости не прочитан: {rel}") from exc
            if policy.max_file_bytes is not None and size > policy.max_file_bytes:
                raise WorkspaceError(
                    f"файл {rel} больше предела {policy.max_file_bytes} байт")
            total_bytes += size
            if (policy.max_staged_bytes is not None
                    and total_bytes > policy.max_staged_bytes):
                raise WorkspaceError(
                    f"размер копии больше предела "
                    f"{policy.max_staged_bytes} байт")
            entry = _PlanEntry(source=abs_path, relative_path=rel, role=role)
            entries.append(entry)
            by_rel[rel] = entry
            return True

        main_rel = os.path.basename(source)
        add_entry(source, main_rel, "project", required=True)
        queue: List[Tuple[str, str]] = [(source, main_rel)]
        visited: set[str] = {_path_key(source)}

        while queue:
            current_path, current_rel = queue.pop(0)
            suffix = os.path.splitext(current_path)[1].lower()

            def add_related(candidate: str, role: str, *, required: bool) -> None:
                if not os.path.isfile(candidate):
                    if required:
                        raise WorkspaceError(
                            f"ожидаемый файл не найден: "
                            f"{os.path.basename(candidate)}")
                    return
                rel_path = os.path.relpath(candidate, source_dir).replace(
                    "\\", "/")
                if rel_path.startswith("../") or rel_path == "..":
                    raise PathPolicyError(
                        f"путь вне исходного дерева: {rel_path}")
                if add_entry(candidate, rel_path, role, required=required):
                    if _path_key(candidate) not in visited:
                        visited.add(_path_key(candidate))
                        if os.path.splitext(candidate)[1].lower() in (
                                ".prt", ".xprt"):
                            queue.append((candidate, rel_path))

            if suffix in (".prt", ".xprt"):
                stem = os.path.splitext(current_path)[0]
                for sidecar in SIDECAR_SUFFIXES:
                    add_related(stem + sidecar, "sidecar", required=False)
                for config in CONFIG_SUFFIXES:
                    add_related(stem + config, "config", required=False)
            elif suffix == ".db":
                stem = os.path.splitext(current_path)[0]
                for config in CONFIG_SUFFIXES:
                    add_related(stem + config, "config", required=False)

            if suffix == ".pak":
                from simintech_api.exceptions import PackError
                from simintech_api.pak import load_pack

                try:
                    pack = load_pack(Path(current_path))
                except (PackError, OSError) as exc:
                    raise WorkspaceError(
                        f"пакет не разобран: {type(exc).__name__}: {exc}") \
                        from exc
                for project in pack.projects:
                    if project.absolute:
                        raise PathPolicyError(
                            f"участник пакета задан абсолютным путём и не "
                            f"может быть изолирован: {project.name}")
                    resolved = pack.resolve(project)
                    if resolved is None:
                        raise PathPolicyError(
                            f"участник пакета выходит за каталог: "
                            f"{project.name}")
                    resolved_str = str(resolved)
                    if not is_within(resolved_str, source_dir):
                        raise PathPolicyError(
                            f"участник пакета вне исходного дерева: "
                            f"{project.name}")
                    rel_path = os.path.relpath(
                        resolved_str, source_dir).replace("\\", "/")
                    if not add_entry(
                            resolved_str, rel_path, "pack_member",
                            required=True):
                        continue
                    if _path_key(resolved_str) not in visited:
                        visited.add(_path_key(resolved_str))
                        if os.path.splitext(resolved_str)[1].lower() in (
                                ".prt", ".xprt"):
                            queue.append((resolved_str, rel_path))
                continue

            if suffix in (".xprt", ".prt"):
                text = _read_project_text(current_path, policy.max_file_bytes)
                if text is None:
                    continue
                for candidate in _extract_candidates(text):
                    if is_network_path(candidate):
                        raise PathPolicyError(
                            f"сетевая ссылка в проекте запрещена: "
                            f"{os.path.basename(candidate)}")
                    if is_absolute_path(candidate):
                        if not policy.allow_absolute_refs:
                            raise PathPolicyError(
                                f"абсолютная ссылка в проекте не может быть "
                                f"изолирована: {os.path.basename(candidate)}")
                        continue
                    rel_candidate = _clean_relative_ref(candidate)
                    if not rel_candidate:
                        continue
                    normalized = rel_candidate.replace("\\", "/")
                    candidate_path = os.path.abspath(os.path.join(
                        source_dir, normalized))
                    if not is_within(candidate_path, source_dir):
                        raise PathPolicyError(
                            f"относительная ссылка выводит за дерево: "
                            f"{normalized}")
                    if not os.path.isfile(candidate_path):
                        warnings.append(
                            f"ссылка на отсутствующий файл: {normalized}")
                        continue
                    rel_path = os.path.relpath(
                        candidate_path, source_dir).replace("\\", "/")
                    dep_suffix = os.path.splitext(candidate_path)[1].lower()
                    role = "submodel" if dep_suffix in (
                        ".prt", ".xprt") else "dependency"
                    if add_entry(candidate_path, rel_path, role,
                                 required=False):
                        if _path_key(candidate_path) not in visited:
                            visited.add(_path_key(candidate_path))
                            queue.append((candidate_path, rel_path))
        return entries, warnings

    def stage(
        self,
        source_path: str,
        *,
        require_isolation: Optional[bool] = None,
    ) -> StagedTree:
        """Перенести относительное дерево проекта в каталог задания."""
        if self.staged is not None:
            raise WorkspaceError("рабочая копия уже создана")
        if not self.isolated:
            if require_isolation is None:
                require_isolation = self.policy.require_isolation
            if require_isolation:
                raise WorkspaceError(
                    "копия рядом с исходником не изолирует общую базу и не "
                    "допускается для изменяющего запуска")
        entries, warnings = self._plan_tree(source_path)
        resolved_source = self.policy.validate_read_path(
            source_path, "source_path")
        os.makedirs(self.tree_root, exist_ok=False)
        fingerprints: List[Fingerprint] = []
        copied: List[str] = []
        main_fingerprint: Optional[Fingerprint] = None
        main_rel = os.path.basename(resolved_source)
        for entry in entries:
            source_fp = compute_fingerprint(
                entry.source, relative_path=entry.relative_path,
                role=entry.role, max_bytes=self.policy.max_file_bytes)
            parts = _safe_relative_parts(entry.relative_path)
            target = os.path.join(self.tree_root, *parts)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            digest = hashlib.sha256()
            written = 0
            try:
                with open(entry.source, "rb") as src_handle, open(
                        target, "xb") as dst_handle:
                    while True:
                        chunk = src_handle.read(_CHUNK)
                        if not chunk:
                            break
                        dst_handle.write(chunk)
                        digest.update(chunk)
                        written += len(chunk)
                    dst_handle.flush()
                    os.fsync(dst_handle.fileno())
            except OSError as exc:
                raise WorkspaceError(
                    f"файл не скопирован в задание: {entry.relative_path}: "
                    f"{type(exc).__name__}") from exc
            copied_sha = digest.hexdigest()
            if written != source_fp.size or copied_sha != source_fp.sha256:
                raise SourceChangedError(
                    f"исходник изменился во время копирования: "
                    f"{entry.relative_path}")
            current = compute_fingerprint(
                entry.source, relative_path=entry.relative_path,
                role=entry.role, max_bytes=self.policy.max_file_bytes)
            if not source_fp.content_matches(current):
                raise SourceChangedError(
                    f"исходник изменился во время копирования: "
                    f"{entry.relative_path}")
            try:
                shutil.copystat(entry.source, target)
            except OSError:
                pass
            _make_writable(target)
            fingerprints.append(source_fp)
            copied.append(entry.relative_path)
            if entry.role == "project" and (
                    main_fingerprint is None
                    or entry.relative_path == main_rel):
                main_fingerprint = source_fp
        if main_fingerprint is None:
            raise WorkspaceError("главный проект не попал в рабочую копию")
        ordered = tuple(sorted(
            fingerprints, key=lambda item: item.relative_path))
        deps = [
            item.to_manifest_dict() for item in ordered
            if item.relative_path != main_fingerprint.relative_path]
        deps_payload = json.dumps(
            deps, ensure_ascii=False, sort_keys=True,
            separators=(",", ":")).encode("utf-8")
        deps_sha = hashlib.sha256(deps_payload).hexdigest()
        base_revision = hashlib.sha256(
            f"{main_fingerprint.sha256}:{deps_sha}".encode("ascii")
        ).hexdigest()
        staged_project = os.path.join(
            self.tree_root, *_safe_relative_parts(main_fingerprint.relative_path))
        staged = StagedTree(
            workspace_id=self.opid,
            token=self.token,
            root=self.root,
            tree_root=self.tree_root,
            project_path=staged_project,
            source_path=resolved_source,
            relative_project_path=main_fingerprint.relative_path,
            isolated=self.isolated,
            copied=tuple(copied),
            fingerprints=ordered,
            main_fingerprint=main_fingerprint,
            dependency_manifest_sha256=deps_sha,
            base_revision=base_revision,
            manifest_path=self.manifest_path,
            warnings=tuple(warnings),
        )
        self.staged = staged
        _atomic_write_json(self.manifest_path, {
            "format": "simintech-headless-workspace/1",
            "opid": self.opid,
            "token": self.token,
            "isolated": self.isolated,
            "root_name": os.path.basename(self.root),
            "staged": staged.to_dict(),
        })
        return staged

    def source_changes(
        self, staged: Optional[StagedTree] = None
    ) -> Tuple[str, ...]:
        """Список изменившихся или пропавших файлов исходного дерева."""
        tree = staged if staged is not None else self.staged
        if tree is None:
            raise WorkspaceError("рабочая копия ещё не создана")
        changed: List[str] = []
        for item in tree.fingerprints:
            try:
                current = compute_fingerprint(
                    item.path, relative_path=item.relative_path,
                    role=item.role, max_bytes=self.policy.max_file_bytes)
            except WorkspaceError:
                changed.append(item.relative_path)
                continue
            if not item.content_matches(current) or item.size != current.size:
                changed.append(item.relative_path)
        return tuple(changed)

    def assert_source_unchanged(
        self, staged: Optional[StagedTree] = None
    ) -> None:
        changed = self.source_changes(staged)
        if changed:
            raise SourceChangedError(
                "исходник или зависимости изменились: "
                + ", ".join(changed))

    def audit_project_outputs(
        self,
        staged: Optional[StagedTree] = None,
        *,
        allowed_roots: Optional[Sequence[str]] = None,
    ) -> Tuple[OutputFinding, ...]:
        """Найти абсолютные и сетевые выходы в свойствах копии проекта."""
        tree = staged if staged is not None else self.staged
        if tree is None:
            raise WorkspaceError("рабочая копия ещё не создана")
        roots = tuple(allowed_roots) if allowed_roots is not None \
            else (self.root,)
        findings: List[OutputFinding] = []
        for item in tree.fingerprints:
            if item.role not in ("project", "sidecar", "config", "submodel",
                                 "pack_member", "dependency"):
                continue
            staged_path = os.path.join(
                tree.tree_root,
                *_safe_relative_parts(item.relative_path))
            suffix = os.path.splitext(staged_path)[1].lower()
            if suffix not in (".prt", ".xprt", ".xml", ".pak", ".tbl"):
                continue
            findings.extend(audit_project_outputs(
                staged_path, allowed_roots=roots,
                max_bytes=self.policy.max_file_bytes))
        return tuple(findings)

    def cleanup(self) -> None:
        """Удалить только собственный каталог задания по шаблону и маркеру."""
        if self._cleaned:
            return
        if not self._owns_root:
            raise CleanupError("каталог задания не принадлежит операции")
        root = self.root
        if is_network_path(root):
            raise CleanupError("очистка сетевого пути запрещена")
        if _is_reparse_or_link(root):
            raise CleanupError(
                "корень задания подменён ссылкой или junction: очистка "
                "отменена")
        if not os.path.isdir(root):
            if not os.path.exists(root):
                self._cleaned = True
                return
            raise CleanupError("корень задания не является каталогом")
        if os.path.normcase(os.path.dirname(os.path.abspath(
                self.manifest_path))) != os.path.normcase(os.path.abspath(root)):
            raise CleanupError("манифест задания вне каталога задания")
        match = _WORKSPACE_NAME_RE.fullmatch(os.path.basename(root))
        if match is None or match.group(1) != self.opid or (
                match.group(2) != self.token):
            raise CleanupError(
                "имя каталога задания не соответствует строгому шаблону")
        if _is_reparse_or_link(self.manifest_path):
            raise CleanupError("маркер задания подменён ссылкой")
        try:
            with open(self.manifest_path, encoding="utf-8") as handle:
                marker = json.load(handle)
        except (OSError, ValueError) as exc:
            raise CleanupError(
                "маркер каталога задания не прочитан: "
                f"{type(exc).__name__}") from exc
        if not isinstance(marker, dict) or marker.get("opid") != self.opid or (
                marker.get("token") != self.token):
            raise CleanupError("маркер каталога задания чужой")
        errors: List[str] = []
        root_abs = os.path.abspath(root)

        def remove_reparse(path: str) -> None:
            name = os.path.basename(path)
            try:
                os.rmdir(path)
                return
            except OSError:
                pass
            try:
                os.unlink(path)
            except OSError as exc:
                errors.append(f"{name}: {type(exc).__name__}")

        stack: List[Tuple[str, int, bool]] = [(root_abs, 0, False)]
        while stack:
            path, depth, postorder = stack.pop()
            if not _lexically_within(path, root_abs):
                errors.append("путь вне каталога задания: удаление отменено")
                continue
            if postorder:
                if _is_reparse_or_link(path):
                    remove_reparse(path)
                else:
                    try:
                        os.rmdir(path)
                    except OSError as exc:
                        errors.append(
                            f"{os.path.basename(path)}: "
                            f"{type(exc).__name__}")
                continue
            if depth > MAX_TREE_DEPTH:
                errors.append(
                    f"глубина дерева больше предела {MAX_TREE_DEPTH}")
                continue
            if _is_reparse_or_link(path):
                remove_reparse(path)
                continue
            try:
                path_stat = os.lstat(path)
            except OSError as exc:
                errors.append(
                    f"{os.path.basename(path)}: {type(exc).__name__}")
                continue
            if stat.S_ISDIR(path_stat.st_mode):
                try:
                    with os.scandir(path) as entries:
                        children = sorted(
                            (entry.path for entry in entries))
                except OSError as exc:
                    errors.append(
                        f"{os.path.basename(path)}: {type(exc).__name__}")
                    continue
                stack.append((path, depth, True))
                for child in reversed(children):
                    stack.append((child, depth + 1, False))
            else:
                _make_writable(path)
                try:
                    os.remove(path)
                except OSError as exc:
                    errors.append(
                        f"{os.path.basename(path)}: {type(exc).__name__}")
        if errors:
            raise CleanupError(
                "очистка задания не завершена: " + "; ".join(errors[:5]))
        self._cleaned = True


def _copy_file_atomic(
    source_path: str,
    target_path: str,
    *,
    expected_current: Optional[Fingerprint] = None,
    expected_size: Optional[int] = None,
    expected_sha256: Optional[str] = None,
) -> Fingerprint:
    """Скопировать файл через временный файл на том же томе и `os.replace`.

    Если проверка до публикации передала ожидаемые размер и SHA-256, они
    сверяются с источником до копирования и с реально записанными байтами
    временного файла до `os.replace`: подмена между проверкой и публикацией
    не меняет цель.
    """
    if not os.path.isfile(source_path):
        raise PublicationError(
            f"источник публикации не файл: {os.path.basename(source_path)}")
    if _is_reparse_or_link(source_path):
        raise PublicationError("источник публикации является ссылкой")
    source_fp = compute_fingerprint(source_path)
    if source_fp.size <= 0:
        raise PublicationError("источник публикации пуст")
    if expected_size is not None and source_fp.size != int(expected_size):
        raise SourceChangedError(
            "источник публикации не совпадает с проверенным размером")
    if expected_sha256 and source_fp.sha256 != expected_sha256.lower():
        raise SourceChangedError(
            "источник публикации не совпадает с проверенным SHA-256")
    target_dir = os.path.dirname(os.path.abspath(target_path)) or "."
    os.makedirs(target_dir, exist_ok=True)
    if _has_symlink_component(target_dir):
        raise PathPolicyError(
            "каталог цели публикации содержит symlink или junction")
    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{os.path.basename(target_path)}.",
        suffix=".tmp",
        dir=target_dir,
    )
    try:
        digest = hashlib.sha256()
        written = 0
        with open(source_path, "rb") as src_handle, os.fdopen(
                fd, "wb") as dst_handle:
            while True:
                chunk = src_handle.read(_CHUNK)
                if not chunk:
                    break
                dst_handle.write(chunk)
                digest.update(chunk)
                written += len(chunk)
            dst_handle.flush()
            os.fsync(dst_handle.fileno())
        if written != source_fp.size or digest.hexdigest() != source_fp.sha256:
            raise SourceChangedError(
                "источник публикации изменился во время копирования")
        if expected_size is not None and written != int(expected_size):
            raise SourceChangedError(
                "записанные байты не совпадают с проверенным размером")
        if expected_sha256 and digest.hexdigest() != expected_sha256.lower():
            raise SourceChangedError(
                "записанные байты не совпадают с проверенным SHA-256")
        try:
            shutil.copystat(source_path, tmp_path)
        except OSError:
            pass
        current = compute_fingerprint(source_path)
        if not source_fp.content_matches(current):
            raise SourceChangedError(
                "источник публикации изменился перед заменой")
        latest_target = fingerprint_optional(target_path)
        if expected_current is None:
            if latest_target is not None:
                raise PublicationConflictError(
                    "целевой файл создан конкурентно перед заменой")
        elif latest_target is None or not latest_target.content_matches(
                expected_current) or latest_target.size != expected_current.size:
            raise PublicationConflictError(
                "целевой файл изменён конкурентно перед заменой")
        os.replace(tmp_path, target_path)
        _fsync_directory(target_dir)
    except BaseException:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise
    return compute_fingerprint(
        target_path, relative_path=os.path.basename(target_path),
        role="published")


def publish_file(
    source_path: str,
    target_path: str,
    *,
    expected_target: Optional[Fingerprint] = None,
    overwrite: bool = False,
    forbidden_roots: Sequence[str] = (),
    allowed_roots: Sequence[str] = (),
    expected_size: Optional[int] = None,
    expected_sha256: Optional[str] = None,
) -> PublicationResult:
    """Опубликовать один проверенный файл атомарной заменой.

    Если цель уже существует, требуется `overwrite=True`; при переданном
    `expected_target` проверяется, что цель не изменилась с момента снимка.
    Временный файл создаётся в каталоге цели (тот же том), сбрасывается на
    диск и заменяет цель через `os.replace`. Исходник при неудаче не тронут.
    """
    policy = WorkspacePolicy(allowed_roots=tuple(allowed_roots))
    validated_target = policy.validate_target_path(
        target_path, forbidden_roots=forbidden_roots)
    if not os.path.isfile(source_path):
        raise PublicationError(
            f"источник публикации не файл: {os.path.basename(source_path)}")
    if same_file(source_path, validated_target):
        raise PublicationConflictError(
            "источник и цель публикации совпадают")
    current = fingerprint_optional(validated_target)
    if current is not None:
        if not overwrite:
            raise PublicationConflictError(
                "целевой файл уже существует: перезапись не запрошена")
        if expected_target is not None:
            if not current.content_matches(expected_target) or (
                    current.size != expected_target.size):
                raise PublicationConflictError(
                    "целевой файл изменился конкурентно")
    elif expected_target is not None:
        raise PublicationConflictError(
            "целевой файл исчез с момента снимка")
    if _has_symlink_component(validated_target):
        raise PathPolicyError("цель публикации содержит ссылку или junction")
    replaced = current is not None
    published = _copy_file_atomic(
        source_path, validated_target, expected_current=current,
        expected_size=expected_size, expected_sha256=expected_sha256)
    return PublicationResult(
        path=validated_target,
        fingerprint=published,
        replaced=replaced,
    )


def _directory_manifest(root: str) -> Tuple[bytes, Tuple[str, ...]]:
    entries: List[Dict[str, Any]] = []
    seen_folded: set[str] = set()
    root_abs = os.path.abspath(root)
    if _is_reparse_or_link(root_abs):
        raise PublicationError(
            "каталог для публикации является ссылкой или junction")

    stack: List[Tuple[str, int]] = [(root_abs, 0)]
    while stack:
        current, depth = stack.pop()
        if depth > MAX_TREE_DEPTH:
            raise PublicationError(
                f"глубина каталога публикации больше предела "
                f"{MAX_TREE_DEPTH}")
        if not _lexically_within(current, root_abs):
            raise PublicationError(
                "элемент каталога публикации вне его корня")
        if _is_reparse_or_link(current):
            raise PublicationError(
                "каталог для публикации содержит ссылку или junction")
        try:
            with os.scandir(current) as iterator:
                items = sorted(iterator, key=lambda entry: entry.name)
        except OSError as exc:
            raise PublicationError(
                f"каталог публикации не прочитан: "
                f"{type(exc).__name__}") from exc
        for entry in items:
            path = entry.path
            if not _lexically_within(path, root_abs):
                raise PublicationError(
                    "элемент каталога публикации вне его корня")
            if _is_reparse_or_link(path):
                raise PublicationError(
                    "каталог для публикации содержит ссылку или junction")
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
                is_file = entry.is_file(follow_symlinks=False)
            except OSError as exc:
                raise PublicationError(
                    f"элемент каталога не проверен: "
                    f"{type(exc).__name__}") from exc
            if is_dir:
                rel_dir = os.path.relpath(path, root_abs).replace("\\", "/")
                folded_dir = rel_dir.casefold()
                if (folded_dir == ".publish-manifest.json"
                        or folded_dir.startswith(".publish-manifest.json/")):
                    raise PublicationError(
                        "каталог содержит зарезервированное имя "
                        ".publish-manifest.json")
                if folded_dir in seen_folded:
                    raise PublicationError(
                        "имена каталога различаются только регистром: "
                        f"{rel_dir}")
                seen_folded.add(folded_dir)
                stack.append((path, depth + 1))
            elif is_file:
                rel = os.path.relpath(path, root_abs).replace("\\", "/")
                folded = rel.casefold()
                if (folded == ".publish-manifest.json"
                        or folded.startswith(".publish-manifest.json/")):
                    raise PublicationError(
                        "источник публикации содержит зарезервированное имя "
                        ".publish-manifest.json")
                if folded in seen_folded:
                    raise PublicationError(
                        "имена файлов различаются только регистром: "
                        f"{rel}")
                seen_folded.add(folded)
                fp = compute_fingerprint(path, relative_path=rel)
                entries.append({
                    "relative_path": rel,
                    "size": fp.size,
                    "sha256": fp.sha256,
                })
            else:
                raise PublicationError(
                    "каталог для публикации содержит необычный элемент")
    entries.sort(key=lambda item: str(item["relative_path"]))
    payload = json.dumps(
        {"format": "simintech-headless-publish-dir/1", "files": entries},
        ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode("utf-8")
    return payload, tuple(str(item["relative_path"]) for item in entries)


def publish_directory(
    source_dir: str,
    target_dir: str,
    *,
    expected_target: Optional[Fingerprint] = None,
    overwrite: bool = False,
    forbidden_roots: Sequence[str] = (),
    allowed_roots: Sequence[str] = (),
    token: Optional[str] = None,
) -> PublicationResult:
    """Опубликовать набор файлов новой версией каталога с манифестом.

    Серия замен не имитируется одним атомарным шагом. Рядом с целевым
    каталогом создаётся новая версия `<target>.v<token>` с манифестом
    `.publish-manifest.json`, затем атомарно заменяется файл-указатель
    `<target>.current.json` с именем версии и хешем манифеста.
    """
    if not os.path.isdir(source_dir):
        raise PublicationError("источник публикации не каталог")
    policy = WorkspacePolicy(allowed_roots=tuple(allowed_roots))
    validated_target = policy.validate_target_path(
        target_dir, forbidden_roots=forbidden_roots)
    pointer_path = validated_target + ".current.json"
    pointer_current = fingerprint_optional(pointer_path)
    if pointer_current is not None:
        if not overwrite:
            raise PublicationConflictError(
                "указатель публикации уже существует")
        if expected_target is not None and not (
                pointer_current.content_matches(expected_target)):
            raise PublicationConflictError(
                "указатель публикации изменился конкурентно")
    elif expected_target is not None:
        raise PublicationConflictError(
            "указатель публикации исчез с момента снимка")
    if os.path.exists(validated_target):
        if not overwrite:
            raise PublicationConflictError("целевой каталог уже существует")
    manifest_payload, rel_files = _directory_manifest(source_dir)
    manifest_entries = json.loads(
        manifest_payload.decode("utf-8")).get("files", [])
    expected_hashes = {
        str(item["relative_path"]): str(item["sha256"])
        for item in manifest_entries if isinstance(item, dict)
    }
    manifest_sha = hashlib.sha256(manifest_payload).hexdigest()
    parent = os.path.dirname(validated_target) or "."
    os.makedirs(parent, exist_ok=True)
    base_name = os.path.basename(validated_target)
    version_token = token or secrets.token_hex(8)
    if not _TOKEN_RE.fullmatch(version_token):
        raise PublicationError("недопустимый токен версии публикации")
    version_path = os.path.join(
        parent, f"{base_name}.v{version_token}")
    try:
        os.mkdir(version_path, 0o700)
    except FileExistsError as exc:
        raise PublicationConflictError(
            "версия публикации уже существует") from exc
    except OSError as exc:
        raise PublicationError(
            f"версия публикации не создана: {type(exc).__name__}") from exc
    try:
        for rel in rel_files:
            parts = _safe_relative_parts(rel)
            src = os.path.join(
                source_dir, *rel.replace("\\", "/").split("/"))
            if _is_reparse_or_link(src):
                raise PublicationError(
                    "источник каталога подменён ссылкой или junction")
            dst = os.path.join(version_path, *parts)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            digest = hashlib.sha256()
            with open(src, "rb") as src_handle, open(dst, "xb") as dst_handle:
                while True:
                    chunk = src_handle.read(_CHUNK)
                    if not chunk:
                        break
                    digest.update(chunk)
                    dst_handle.write(chunk)
                dst_handle.flush()
                os.fsync(dst_handle.fileno())
            if digest.hexdigest() != expected_hashes.get(rel):
                raise SourceChangedError(
                    f"файл каталога изменился при публикации: {rel}")
        manifest_path = os.path.join(version_path, ".publish-manifest.json")
        with open(manifest_path, "wb") as handle:
            handle.write(manifest_payload)
            handle.flush()
            os.fsync(handle.fileno())
        actual_files: set[str] = set()
        for dirpath, _dirnames, filenames in os.walk(version_path):
            for name in filenames:
                rel_actual = os.path.relpath(
                    os.path.join(dirpath, name), version_path).replace(
                        "\\", "/")
                actual_files.add(rel_actual)
        expected_files = set(rel_files) | {".publish-manifest.json"}
        if actual_files != expected_files:
            raise PublicationError(
                "комплект опубликованного каталога не совпал с финальным "
                "манифестом")
        pointer_payload = json.dumps({
            "format": "simintech-headless-publish-pointer/1",
            "version": os.path.basename(version_path),
            "manifest_sha256": manifest_sha,
            "files": list(rel_files),
        }, ensure_ascii=False, sort_keys=True,
            separators=(",", ":")).encode("utf-8")
        fd, tmp = tempfile.mkstemp(
            prefix=f".{os.path.basename(pointer_path)}.",
            suffix=".tmp", dir=parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(pointer_payload)
                handle.flush()
                os.fsync(handle.fileno())
            latest_pointer = fingerprint_optional(pointer_path)
            if pointer_current is None:
                if latest_pointer is not None:
                    raise PublicationConflictError(
                        "указатель публикации создан конкурентно")
            elif latest_pointer is None or not (
                    latest_pointer.content_matches(pointer_current)):
                raise PublicationConflictError(
                    "указатель публикации изменён конкурентно")
            os.replace(tmp, pointer_path)
            _fsync_directory(parent)
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
    except BaseException:
        try:
            shutil.rmtree(version_path)
        except OSError:
            pass
        raise
    final_fp = compute_fingerprint(
        pointer_path, relative_path=os.path.basename(pointer_path),
        role="publish_pointer")
    return PublicationResult(
        path=pointer_path,
        fingerprint=final_fp,
        replaced=pointer_current is not None,
        version_path=version_path,
        pointer_path=pointer_path,
        manifest_sha256=manifest_sha,
    )


def validate_macro_paths(
    project_path: str,
    *other_paths: str,
    allowed_roots: Sequence[str],
    label: str = "macro",
) -> None:
    """Проверить, что все пути типизированного макроса внутри задания."""
    for path in (project_path,) + other_paths:
        if not path:
            continue
        if is_network_path(path):
            raise PathPolicyError(f"{label}: сетевой путь запрещён")
        if not is_absolute_path(path):
            continue
        if not _path_in_any(path, allowed_roots):
            raise PathPolicyError(
                f"{label}: путь вне каталога задания")
        validate_path_arg(path, label)


def quote_macro_string(value: str) -> str:
    """Экранировать строку для литерала макроязыка (кавычка удваивается)."""
    return value.replace('"', '""')


def normalize_macro_path(path: str) -> str:
    """Путь для литерала макроязыка: прямые слэши без изменения смысла."""
    return path.replace("\\", "/")


__all__ = [
    "CONFIG_SUFFIXES",
    "MAX_TREE_DEPTH",
    "DEPENDENCY_SUFFIXES",
    "Fingerprint",
    "OperationWorkspace",
    "OutputFinding",
    "PROJECT_SUFFIXES",
    "PathPolicyError",
    "ProjectAuditError",
    "ProjectAuditResult",
    "PublicationConflictError",
    "PublicationError",
    "PublicationResult",
    "SIDECAR_SUFFIXES",
    "SourceChangedError",
    "StagedTree",
    "WorkspaceError",
    "WorkspacePolicy",
    "audit_macro_outputs",
    "audit_project_outputs",
    "audit_project_outputs_result",
    "compute_fingerprint",
    "decode_text_bytes",
    "default_transaction_root",
    "find_absolute_references",
    "fingerprint_optional",
    "is_absolute_path",
    "is_network_path",
    "is_within",
    "normalize_macro_path",
    "publish_directory",
    "publish_file",
    "quote_macro_string",
    "same_file",
    "validate_macro_paths",
]
