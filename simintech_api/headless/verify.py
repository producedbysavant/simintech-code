"""Независимая проверка маркера и артефактов headless-операции.

Исполнитель проверяет не только наличие файла-маркера, а свежесть, полноту,
принадлежность проекту и хеш, а затем отдельно разбирает сам артефакт:
`.xprt` проверяется корректным XML-парсером и наличием главной страницы,
`.prt` - признаком zlib-формата, `.xml`/`.json`/`.pak` - своими разборами.
Чтение временно занятого файла (`PermissionError`) повторяется только до
заданного дедлайна; по его истечении файл считается не готовым.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Tuple

import defusedxml.ElementTree as ET

from .workspace import decode_text_bytes

#: Предел размера маркера (он маленький и не должен разрастаться).
MAX_MARKER_BYTES = 64 * 1024
#: Предел размера проверяемого артефакта по умолчанию.
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
#: Предел распакованного `.prt` при проверке формата.
MAX_PRT_INFLATED_BYTES = 256 * 1024 * 1024

_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_TOKEN_VALUE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_XML_DECL_RE = re.compile(r"^\s*<\?xml[^>]*\?>", re.I)
_END_MARKER = "END_MARKER"
_REQUIRED_MARKER_KEYS = (
    "TOKEN", "OPID", "STATUS", "PROJECT", "OUTPUT", "SHA256")


@dataclass(frozen=True)
class MarkerVerification:
    """Результат независимой проверки файла-маркера."""

    ok: bool
    error: str = ""
    token: str = ""
    opid: str = ""
    status: str = ""
    project: str = ""
    output: str = ""
    manifest: str = ""
    sha256: str = ""
    fresh: bool = False
    complete: bool = False
    size: int = 0
    mtime_ns: Optional[int] = None
    fields: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ArtifactVerification:
    """Результат проверки отдельного артефакта: размер, хеш, свежесть."""

    ok: bool
    error: str = ""
    path: str = ""
    role: str = ""
    size: int = 0
    sha256: str = ""
    mtime_ns: Optional[int] = None
    fresh: bool = False


@dataclass(frozen=True)
class FileVerification:
    """Результат смысловой проверки файла результата.

    `ok` - файл прошёл доступные проверки. `verified` - формат и смысл
    доказаны независимым разбором; для неизвестных и неструктурированных
    форматов остаётся `False`, чтобы не выдавать непустой файл за доказанный
    результат.
    """

    ok: bool
    verified: bool = False
    kind: str = ""
    path: str = ""
    size: int = 0
    sha256: str = ""
    mtime_ns: Optional[int] = None
    error: str = ""
    details: Mapping[str, Any] = field(default_factory=dict)


class _ReadFailure(Exception):
    def __init__(self, message: str, *, transient: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.transient = transient


def _is_permission_error(exc: BaseException) -> bool:
    if isinstance(exc, PermissionError):
        return True
    if isinstance(exc, OSError):
        if getattr(exc, "winerror", None) in (32, 33):
            return True
        if exc.errno in (11, 13, 16, 26):
            return True
    return False


def _read_file_with_deadline(
    path: str,
    *,
    deadline_s: float = 0.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    poll_interval_s: float = 0.02,
    max_bytes: int = MAX_ARTIFACT_BYTES,
) -> Tuple[Optional[bytes], Optional[os.stat_result], str]:
    """Прочитать файл, повторяя `PermissionError` до дедлайна."""
    if not path or "\x00" in path:
        return None, None, "пустой или недопустимый путь"
    deadline_at = float(clock()) + max(0.0, float(deadline_s))
    last_error = ""
    while True:
        try:
            if os.path.islink(path):
                return None, None, "проверяемый путь является ссылкой"
            info = os.stat(path)
            if not os.path.isfile(path):
                return None, None, "путь не является файлом"
            if info.st_size > max_bytes:
                return None, None, (
                    f"файл больше предела {max_bytes} байт")
            with open(path, "rb") as handle:
                data = handle.read(max_bytes + 1)
            if len(data) > max_bytes:
                return None, None, (
                    f"файл больше предела {max_bytes} байт")
            return data, info, ""
        except FileNotFoundError:
            return None, None, "файл не найден"
        except OSError as exc:
            if _is_permission_error(exc):
                last_error = (
                    f"файл занят или недоступен: {type(exc).__name__}")
                now = float(clock())
                if now >= deadline_at:
                    return None, None, (
                        f"{last_error}; дедлайн чтения истёк")
                delay = min(
                    max(0.001, float(poll_interval_s)),
                    max(0.0, deadline_at - now))
                sleep(delay)
                continue
            return None, None, f"файл не прочитан: {type(exc).__name__}"
        except Exception as exc:                               # noqa: BLE001
            return None, None, f"файл не прочитан: {type(exc).__name__}"


def _basename_norm(value: str) -> str:
    text = str(value).strip().strip("`'\"").replace("\\", "/")
    if "/" in text:
        text = text.rsplit("/", 1)[-1]
    return text.casefold()


def _path_ref_norm(value: str) -> str:
    text = str(value).strip().replace("\\", "/")
    while len(text) > 1 and text.endswith("/"):
        text = text[:-1]
    return os.path.normcase(text)


def verify_macro_marker(
    marker_path: str,
    *,
    expected_token: str = "",
    expected_opid: str = "",
    expected_project: str = "",
    expected_output: str = "",
    expected_manifest: str = "",
    expected_sha256: str = "",
    not_before_ns: Optional[int] = None,
    deadline_s: float = 0.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    poll_interval_s: float = 0.02,
    max_bytes: int = MAX_MARKER_BYTES,
) -> MarkerVerification:
    """Проверить маркер: свежесть, полноту, токен, проект и хеш."""
    data, info, error = _read_file_with_deadline(
        marker_path, deadline_s=deadline_s, clock=clock, sleep=sleep,
        poll_interval_s=poll_interval_s, max_bytes=max_bytes)
    if data is None:
        return MarkerVerification(ok=False, error=error)
    assert info is not None
    mtime_ns = info.st_mtime_ns
    if not data:
        return MarkerVerification(
            ok=False, error="пустой маркер", size=0, mtime_ns=mtime_ns)
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return MarkerVerification(
            ok=False, error="маркер не в UTF-8", size=len(data),
            mtime_ns=mtime_ns)
    if "\x00" in text:
        return MarkerVerification(
            ok=False, error="маркер содержит NUL", size=len(data),
            mtime_ns=mtime_ns)
    fresh = True
    if not_before_ns is not None and mtime_ns < int(not_before_ns):
        fresh = False
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    while lines and lines[-1] == "":
        lines.pop()
    if not lines or lines[-1].strip() != _END_MARKER:
        return MarkerVerification(
            ok=False, error="маркер оборван: нет завершающей строки",
            fresh=fresh, complete=False, size=len(data), mtime_ns=mtime_ns)
    fields: Dict[str, str] = {}
    parse_error = ""
    for line in lines[:-1]:
        if not line.strip():
            continue
        if "=" not in line:
            parse_error = "строка маркера без '='"
            break
        key, value = line.split("=", 1)
        key = key.strip()
        if not key or key in fields:
            parse_error = f"повтор или пустой ключ маркера: {key!r}"
            break
        fields[key] = value.strip()
    if parse_error:
        return MarkerVerification(
            ok=False, error=parse_error, fresh=fresh, complete=False,
            size=len(data), mtime_ns=mtime_ns, fields=fields)
    missing = [key for key in _REQUIRED_MARKER_KEYS if not fields.get(key)]
    if missing:
        return MarkerVerification(
            ok=False,
            error="маркер неполон: нет " + ", ".join(missing),
            fresh=fresh, complete=False, size=len(data),
            mtime_ns=mtime_ns, fields=fields)
    token = fields["TOKEN"]
    opid = fields["OPID"]
    status = fields["STATUS"]
    project = fields["PROJECT"]
    output = fields["OUTPUT"]
    manifest = fields.get("MANIFEST", "")
    marker_sha = fields["SHA256"].lower()

    def fail(message: str, *, complete: bool = True) -> MarkerVerification:
        return MarkerVerification(
            ok=False, error=message, token=token, opid=opid, status=status,
            project=project, output=output, manifest=manifest,
            sha256=marker_sha, fresh=fresh, complete=complete,
            size=len(data), mtime_ns=mtime_ns, fields=fields)

    if not _TOKEN_VALUE_RE.fullmatch(token):
        return fail("недопустимый формат токена маркера")
    if expected_token and token != expected_token:
        return fail("маркер от другой операции: токен не совпадает")
    if expected_opid and opid != expected_opid:
        return fail("маркер от другой операции: opid не совпадает")
    if not fresh:
        return fail("устаревший маркер: записан до начала операции")
    if status.casefold() != "ok":
        return fail(f"макрос сообщил статус {status!r}")
    if not _HEX64_RE.fullmatch(marker_sha):
        return fail("поле SHA256 маркера не является SHA-256")
    if expected_sha256 and marker_sha != expected_sha256.lower():
        return fail("хеш маркера не совпадает с ожидаемым")
    if expected_project and (
            _basename_norm(project) != _basename_norm(expected_project)):
        return fail("маркер от другого проекта")
    if expected_output and (
            _basename_norm(output) != _basename_norm(expected_output)):
        return fail("маркер указывает другой выходной файл")
    if expected_manifest:
        if not manifest:
            return fail("в маркере нет пути к файлу входов MANIFEST")
        if _path_ref_norm(manifest) != _path_ref_norm(expected_manifest):
            return fail("путь файла входов в маркере не совпадает")
    return MarkerVerification(
        ok=True, token=token, opid=opid, status=status, project=project,
        output=output, manifest=manifest, sha256=marker_sha, fresh=fresh,
        complete=True, size=len(data), mtime_ns=mtime_ns, fields=fields)


def verify_artifact(
    path: str,
    *,
    role: str = "artifact",
    expected_sha256: str = "",
    not_before_ns: Optional[int] = None,
    min_size: int = 1,
    max_size: Optional[int] = None,
    deadline_s: float = 0.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    poll_interval_s: float = 0.02,
) -> ArtifactVerification:
    """Проверить артефакт: наличие, свежесть, размер и SHA-256."""
    limit = max_size if max_size is not None else MAX_ARTIFACT_BYTES
    data, info, error = _read_file_with_deadline(
        path, deadline_s=deadline_s, clock=clock, sleep=sleep,
        poll_interval_s=poll_interval_s, max_bytes=max(limit, 1))
    if data is None:
        return ArtifactVerification(ok=False, error=error, path=path,
                                    role=role)
    assert info is not None
    mtime_ns = info.st_mtime_ns
    fresh = True
    if not_before_ns is not None and mtime_ns < int(not_before_ns):
        fresh = False
    size = len(data)
    digest = hashlib.sha256(data).hexdigest()
    if size < min_size:
        return ArtifactVerification(
            ok=False, error="артефакт пуст или слишком мал", path=path,
            role=role, size=size, sha256=digest, mtime_ns=mtime_ns,
            fresh=fresh)
    if size > limit:
        return ArtifactVerification(
            ok=False, error="артефакт больше предела", path=path,
            role=role, size=size, sha256=digest, mtime_ns=mtime_ns,
            fresh=fresh)
    if not fresh:
        return ArtifactVerification(
            ok=False, error="устаревший артефакт", path=path, role=role,
            size=size, sha256=digest, mtime_ns=mtime_ns, fresh=False)
    if expected_sha256 and digest != expected_sha256.lower():
        return ArtifactVerification(
            ok=False, error="хеш артефакта не совпадает с ожидаемым",
            path=path, role=role, size=size, sha256=digest,
            mtime_ns=mtime_ns, fresh=True)
    return ArtifactVerification(
        ok=True, path=path, role=role, size=size, sha256=digest,
        mtime_ns=mtime_ns, fresh=True)


def _local_tag(tag: Any) -> str:
    if not isinstance(tag, str):
        return ""
    text = tag
    if "}" in text:
        return text.rsplit("}", 1)[-1]
    return text


def _parse_xml_text(raw: bytes) -> Tuple[Optional[ET.Element], str]:
    try:
        text = decode_text_bytes(raw)
    except UnicodeDecodeError as exc:
        return None, f"текст XML не декодирован: {type(exc).__name__}"
    if "\x00" in text:
        return None, "XML содержит NUL"
    stripped = _XML_DECL_RE.sub("", text, count=1)
    try:
        root = ET.fromstring(stripped)
    except Exception as exc:                                   # noqa: BLE001
        return None, f"XML не разобран: {type(exc).__name__}: {exc}"
    if root is None:
        return None, "XML не имеет корня"
    return root, ""


def _verify_xprt(raw: bytes) -> FileVerification:
    root, error = _parse_xml_text(raw)
    if root is None:
        return FileVerification(ok=False, error=f"повреждённый .xprt: {error}")
    root_tag = _local_tag(root.tag).lower()
    if root_tag not in ("header", "project"):
        return FileVerification(
            ok=False,
            error=f"корень .xprt не Header/project: {root_tag!r}")
    pages = 0
    objects = 0
    for element in root.iter():
        tag = _local_tag(element.tag).lower()
        if tag == "page":
            pages += 1
        elif tag == "object" or re.fullmatch(r"object_\d+", tag):
            objects += 1
    if pages < 1:
        return FileVerification(
            ok=False, error="в .xprt нет главной страницы <page>")
    return FileVerification(
        ok=True, verified=True, kind="xprt",
        details={"pages": pages, "objects": objects, "root": root_tag})


def _verify_prt(raw: bytes) -> FileVerification:
    if len(raw) < 2 or raw[0] != 0x78 or raw[1] not in (
            0x01, 0x5E, 0x9C, 0xDA):
        return FileVerification(
            ok=False, error="файл .prt не имеет признака zlib-формата")
    try:
        decompressor = zlib.decompressobj()
        inflated = decompressor.decompress(
            raw, MAX_PRT_INFLATED_BYTES + 1)
        if len(inflated) > MAX_PRT_INFLATED_BYTES:
            return FileVerification(
                ok=False, error="распакованный .prt больше предела")
        tail = decompressor.flush()
        if len(inflated) + len(tail) > MAX_PRT_INFLATED_BYTES:
            return FileVerification(
                ok=False, error="распакованный .prt больше предела")
        inflated += tail
        if not decompressor.eof:
            return FileVerification(
                ok=False, error="поток .prt оборван или не завершён")
    except zlib.error as exc:
        return FileVerification(
            ok=False, error=f"повреждённый .prt: {type(exc).__name__}")
    if not inflated:
        return FileVerification(ok=False, error="распакованный .prt пуст")
    details: Dict[str, Any] = {"inflated_size": len(inflated)}
    try:
        text = decode_text_bytes(inflated)
    except UnicodeDecodeError:
        return FileVerification(
            ok=True, verified=False, kind="prt",
            error="содержимое .prt не подтверждено структурой проекта",
            details={**details, "mode": "binary"})
    if "\x00" in text or "<" not in text or ">" not in text:
        return FileVerification(
            ok=True, verified=False, kind="prt",
            error="содержимое .prt не подтверждено структурой проекта",
            details={**details, "mode": "non-xml"})
    root, parse_error = _parse_xml_text(inflated)
    if root is None:
        return FileVerification(
            ok=True, verified=False, kind="prt",
            error=f"содержимое .prt не разобрано как проект: {parse_error}",
            details={**details, "mode": "broken-xml"})
    root_tag = _local_tag(root.tag).lower()
    if root_tag not in ("header", "project"):
        return FileVerification(
            ok=True, verified=False, kind="prt",
            error=f"корень .prt не Header/project: {root_tag!r}",
            details={**details, "mode": "xml", "root": root_tag})
    pages = 0
    objects = 0
    for element in root.iter():
        tag = _local_tag(element.tag).lower()
        if tag == "page":
            pages += 1
        elif tag == "object" or re.fullmatch(r"object_\d+", tag):
            objects += 1
    if pages < 1:
        return FileVerification(
            ok=True, verified=False, kind="prt",
            error="в .prt нет главной страницы <page>",
            details={**details, "mode": "xml", "root": root_tag})
    return FileVerification(
        ok=True, verified=True, kind="prt",
        details={**details, "mode": "xml", "root": root_tag,
                 "pages": pages, "objects": objects})


def _verify_pak(raw: bytes, path: str) -> FileVerification:
    from simintech_api.exceptions import PackError
    from simintech_api.pak import decode_pack, parse_pack

    text = decode_pack(raw)
    try:
        pack = parse_pack(text, Path(path))
    except PackError as exc:
        return FileVerification(
            ok=False, error=f"повреждённый .pak: {exc}")
    if pack.problems:
        return FileVerification(
            ok=True, verified=False, kind="pak",
            error="пакет с расхождениями: " + "; ".join(pack.problems[:3]),
            details={"projects": pack.project_count})
    return FileVerification(
        ok=True, verified=True, kind="pak",
        details={"projects": pack.project_count})


def verify_result_file(
    path: str,
    *,
    expected_kind: Optional[str] = None,
    expected_text: Optional[str] = None,
    expected_lines: Optional[Sequence[str]] = None,
    not_before_ns: Optional[int] = None,
    min_size: int = 1,
    max_bytes: int = MAX_ARTIFACT_BYTES,
    deadline_s: float = 0.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    poll_interval_s: float = 0.02,
) -> FileVerification:
    """Проверить файл результата независимым разбором его формата."""
    data, info, error = _read_file_with_deadline(
        path, deadline_s=deadline_s, clock=clock, sleep=sleep,
        poll_interval_s=poll_interval_s, max_bytes=max_bytes)
    if data is None:
        return FileVerification(ok=False, path=path, error=error)
    assert info is not None
    mtime_ns = info.st_mtime_ns
    size = len(data)
    digest = hashlib.sha256(data).hexdigest()

    def fail(message: str, kind: str = "") -> FileVerification:
        return FileVerification(
            ok=False, verified=False, kind=kind, path=path, size=size,
            sha256=digest, mtime_ns=mtime_ns, error=message)

    if size < min_size:
        return fail("файл результата пуст или слишком мал")
    if not_before_ns is not None and mtime_ns < int(not_before_ns):
        return fail("устаревший файл результата")
    suffix = os.path.splitext(path)[1].lower().lstrip(".")
    kind = (expected_kind or suffix).lower().lstrip(".")
    if expected_kind and suffix and kind != suffix:
        return fail(
            f"расширение файла .{suffix} не совпадает с ожидаемым "
            f"{kind}")
    base_details: Dict[str, Any] = {"mtime_ns": mtime_ns}
    if kind == "xprt":
        result = _verify_xprt(data)
        if not result.ok:
            return fail(result.error, kind)
        return FileVerification(
            ok=True, verified=result.verified, kind="xprt", path=path,
            size=size, sha256=digest, mtime_ns=mtime_ns,
            details={**base_details, **result.details})
    if kind == "prt":
        result = _verify_prt(data)
        if not result.ok:
            return fail(result.error, kind)
        return FileVerification(
            ok=True, verified=result.verified, kind="prt", path=path,
            size=size, sha256=digest, mtime_ns=mtime_ns,
            error=result.error,
            details={**base_details, **result.details})
    if kind == "xml":
        root, trim_error = _parse_xml_text(data)
        if root is None:
            return fail(f"повреждённый XML: {trim_error}", kind)
        root_tag = _local_tag(root.tag)
        return FileVerification(
            ok=True, verified=True, kind="xml", path=path,
            size=size, sha256=digest, mtime_ns=mtime_ns,
            details={**base_details, "root": root_tag})
    if kind == "pak":
        result = _verify_pak(data, path)
        if result.ok:
            return FileVerification(
                ok=True, verified=result.verified, kind="pak", path=path,
                size=size, sha256=digest, mtime_ns=mtime_ns,
                error=result.error,
                details={**base_details, **result.details})
        return fail(result.error, kind)
    if kind == "json":
        try:
            json.loads(decode_text_bytes(data))
        except (ValueError, UnicodeDecodeError) as exc:
            return fail(f"повреждённый JSON: {type(exc).__name__}", kind)
        return FileVerification(
            ok=True, verified=True, kind="json", path=path, size=size,
            sha256=digest, mtime_ns=mtime_ns, details=base_details)
    if kind in ("txt", "log", "csv", "inc", "table", "md", "tsv"):
        try:
            text = decode_text_bytes(data)
        except UnicodeDecodeError as exc:
            return fail(
                f"текст не декодирован: {type(exc).__name__}", kind)
        lines = text.splitlines()
        if expected_text is not None:
            normalized = text.replace("\r\n", "\n").replace("\r", "\n")
            expected_norm = expected_text.replace(
                "\r\n", "\n").replace("\r", "\n")
            if normalized != expected_norm:
                return fail("содержимое текста не совпадает с ожидаемым",
                            kind)
        if expected_lines is not None:
            if lines != list(expected_lines):
                return fail("строки результата не совпадают с ожидаемыми",
                            kind)
        verified = expected_text is not None or expected_lines is not None
        return FileVerification(
            ok=True, verified=verified, kind=kind, path=path, size=size,
            sha256=digest, mtime_ns=mtime_ns,
            error="" if verified else "содержимое текста не проверено",
            details={**base_details, "lines": len(lines)})
    return FileVerification(
        ok=True, verified=False, kind=kind or "opaque", path=path,
        size=size, sha256=digest, mtime_ns=mtime_ns,
        error="формат не проверен независимым разбором",
        details=base_details)


__all__ = [
    "ArtifactVerification",
    "FileVerification",
    "MAX_ARTIFACT_BYTES",
    "MAX_MARKER_BYTES",
    "MarkerVerification",
    "verify_artifact",
    "verify_macro_marker",
    "verify_result_file",
]
