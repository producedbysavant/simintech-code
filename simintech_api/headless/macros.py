"""Типизированные макросы SimInTech с токеном, манифестом и маркером.

Генерируемый макрос собирается из типизированных полей запроса, а не
переписыванием произвольного текста подстроками. Он получает уникальный
токен и opid, путь копии проекта, путь входов и ожидаемых выходов, проверяет
фактический проект, пишет данные, закрывает файлы и последним пишет маркер с
токеном, статусом и хешем манифеста. Имена, числа и строки проверяются до
вставки, а размер макроса проверяется после кодирования: cp1251, при
невозможности - UTF-8 без BOM.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import tempfile
import time
from dataclasses import dataclass, field
from typing import (
    Any,
    Callable,
    Dict,
    Mapping,
    Optional,
    Tuple,
)

from .args import (
    MAX_MACRO_BYTES,
    validate_arg,
    validate_opid,
    validate_path_arg,
)
from .errors import CliValidationError
from .workspace import (
    is_absolute_path,
    is_network_path,
    is_within,
    normalize_macro_path,
    quote_macro_string,
)

#: Регулярное выражение токена: безопасные ASCII-символы.
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{8,80}$")
_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_MAX_LINE_CHARS = 64 * 1024
_MAX_PARAM_CHARS = 1024
_BOM_CHAR = "\ufeff"


@dataclass(frozen=True)
class MacroToken:
    """Уникальный токен одной операции типизированного макроса."""

    token: str
    opid: str = ""
    issued_at: float = 0.0

    def __post_init__(self) -> None:
        if not isinstance(self.token, str) or not _TOKEN_RE.fullmatch(
                self.token):
            raise CliValidationError(
                "MacroToken: ожидается строка из латиницы, цифр, '_' и '-' "
                "длиной 8..80")
        if self.opid:
            validate_opid(self.opid)

    @property
    def value(self) -> str:
        return self.token

    @classmethod
    def generate(
        cls,
        opid: str = "",
        *,
        token: Optional[str] = None,
        issued_at: float = 0.0,
        nonce: Optional[str] = None,
    ) -> "MacroToken":
        """Создать уникальный токен для операции."""
        if opid:
            validate_opid(opid)
        if token is not None:
            return cls(token=token, opid=opid, issued_at=issued_at)
        suffix = nonce if nonce is not None else secrets.token_hex(8)
        if opid and len(opid) + 1 + len(suffix) <= 80:
            value = f"{opid}-{suffix}"
        else:
            value = f"tok-{suffix}"
        return cls(token=value, opid=opid, issued_at=issued_at)


@dataclass(frozen=True)
class MacroSpec:
    """Описание вида типизированного макроса и его допустимых полей."""

    kind: str
    description: str = ""
    required_fields: Tuple[str, ...] = ()
    optional_fields: Tuple[str, ...] = ()
    output_suffixes: Tuple[str, ...] = ()
    max_bytes: int = MAX_MACRO_BYTES


TYPED_MACRO_SPECS: Mapping[str, MacroSpec] = {
    "db_export": MacroSpec(
        kind="db_export",
        description=(
            "Выгрузка базы сигналов проекта или пакета в XML через "
            "dbexporttoxml на копии"),
        required_fields=("project_path", "output_path", "marker_path"),
        optional_fields=("pack_member_index",),
        output_suffixes=(".xml",),
    ),
    "write_file": MacroSpec(
        kind="write_file",
        description=(
            "Запись проверенных строк в файл на копии проекта с маркером"),
        required_fields=("project_path", "output_path", "marker_path"),
        optional_fields=("lines",),
    ),
}


@dataclass(frozen=True)
class TypedMacroRequest:
    """Типизированный запрос на генерацию макроса."""

    kind: str
    project_path: str
    output_path: str
    marker_path: str
    manifest_path: str = ""
    token: Optional[MacroToken] = None
    opid: str = ""
    pack_member_index: Optional[int] = None
    lines: Tuple[str, ...] = ()
    parameters: Mapping[str, str] = field(default_factory=dict)
    allowed_roots: Tuple[str, ...] = ()
    max_bytes: int = MAX_MACRO_BYTES

    def __post_init__(self) -> None:
        if not isinstance(self.lines, (tuple, list)):
            raise CliValidationError("lines: ожидается последовательность")
        object.__setattr__(self, "lines", tuple(str(item) for item in self.lines))


@dataclass(frozen=True)
class BuiltMacro:
    """Собранный типизированный макрос, его кодировка и манифест."""

    text: str
    data: bytes
    encoding: str
    token: MacroToken
    kind: str
    project_path: str
    output_path: str
    marker_path: str
    manifest_path: str
    project_name: str
    output_name: str
    sha256: str
    inputs_manifest: Mapping[str, Any]
    manifest_bytes: bytes
    inputs_manifest_sha256: str
    expected_sha256: str = ""
    expected_lines: Optional[Tuple[str, ...]] = None

    def write_inputs_manifest(self) -> str:
        """Записать файл входов и ожидаемых выходов атомарно с `fsync`."""
        return _write_bytes_atomic(self.manifest_path, self.manifest_bytes)

    def write_macro(self, macro_path: Optional[str] = None) -> str:
        """Записать текст макроса в файл байтами выбранной кодировки."""
        target = macro_path or self.manifest_path
        if not macro_path:
            raise CliValidationError(
                "write_macro: нужен отдельный путь файла макроса")
        return _write_bytes_atomic(target, self.data)


def _write_bytes_atomic(path: str, data: bytes) -> str:
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{os.path.basename(path)}.", suffix=".tmp",
        dir=directory)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        if os.name != "nt":
            try:
                dir_fd = os.open(directory, os.O_RDONLY)
            except OSError:
                dir_fd = -1
            if dir_fd >= 0:
                try:
                    os.fsync(dir_fd)
                except OSError:
                    pass
                finally:
                    os.close(dir_fd)
    except BaseException:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise
    return path


def validate_macro_identifier(value: str, label: str = "name") -> str:
    """Проверить безопасное имя (ASCII-идентификатор) для макроса."""
    if not isinstance(value, str) or not _IDENTIFIER_RE.fullmatch(value):
        raise CliValidationError(
            f"{label}: недопустимое имя {value!r}; разрешены латиница, "
            f"цифры и '_'")
    return validate_arg(value, label)


def validate_macro_number(value: Any, label: str = "number") -> str:
    """Проверить конечное число и вернуть его запись для макроса."""
    if isinstance(value, bool):
        raise CliValidationError(f"{label}: ожидается число, не bool")
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise CliValidationError(f"{label}: пустое число")
        try:
            number = float(text.replace(",", "."))
        except ValueError as exc:
            raise CliValidationError(
                f"{label}: ожидается число, получено {value!r}") from exc
    else:
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise CliValidationError(
                f"{label}: ожидается число, получено {value!r}") from exc
    if not math.isfinite(number):
        raise CliValidationError(f"{label}: число должно быть конечным")
    if number.is_integer():
        return str(int(number))
    return repr(number)


def validate_macro_string(
    value: str,
    label: str = "string",
    *,
    max_chars: int = _MAX_LINE_CHARS,
) -> str:
    """Проверить строку для строкового литерала макроса."""
    if not isinstance(value, str):
        raise CliValidationError(f"{label}: ожидается строка")
    if len(value) > max_chars:
        raise CliValidationError(
            f"{label}: длина больше {max_chars} символов")
    if _BOM_CHAR in value:
        raise CliValidationError(f"{label}: BOM-символ недопустим")
    for ch in value:
        code = ord(ch)
        if ch in ("\r", "\n") or code == 0 or (
                code < 32 and ch != "\t"):
            raise CliValidationError(
                f"{label}: перевод строки и управляющие символы недопустимы")
    return value


def encode_macro_text(
    text: str,
    *,
    max_bytes: int = MAX_MACRO_BYTES,
) -> Tuple[bytes, str]:
    """Закодировать текст макроса: cp1251 с откатом на UTF-8 без BOM.

    Размер проверяется по байтам выбранной кодировки; после кодирования
    проверяется обратимость декодирования. BOM-символ в начале или внутри
    текста отвергается, BOM в байты не добавляется.
    """
    if not isinstance(text, str):
        raise CliValidationError("macro_text: ожидается строка")
    if not text:
        raise CliValidationError("macro_text: пустой текст макроса")
    if "\x00" in text:
        raise CliValidationError("macro_text: NUL-символ недопустим")
    if _BOM_CHAR in text:
        raise CliValidationError("macro_text: BOM-символ недопустим")
    if isinstance(max_bytes, bool) or int(max_bytes) <= 0:
        raise CliValidationError("max_bytes: ожидается положительное целое")
    limit = int(max_bytes)
    encoding = "cp1251"
    try:
        data = text.encode("cp1251")
    except UnicodeEncodeError:
        encoding = "utf-8"
        try:
            data = text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise CliValidationError(
                f"macro_text: текст не кодируется ни cp1251, ни UTF-8: "
                f"{exc}") from exc
    if data.startswith(b"\xef\xbb\xbf"):
        raise CliValidationError("macro_text: BOM в закодированных байтах")
    if len(data) > limit:
        raise CliValidationError(
            f"macro_text: длина после кодирования {len(data)} байт больше "
            f"лимита {limit} байт")
    try:
        restored = data.decode(encoding)
    except UnicodeDecodeError as exc:
        raise CliValidationError(
            f"macro_text: обратное декодирование не удалось: {exc}") from exc
    if restored != text:
        raise CliValidationError(
            "macro_text: текст не совпал после кодирования и декодирования")
    return data, encoding


def _macro_path_literal(
    path: str, label: str, allowed_roots: Tuple[str, ...]
) -> str:
    validate_path_arg(path, label)
    if is_network_path(path):
        raise CliValidationError(f"{label}: сетевой путь запрещён")
    if _BOM_CHAR in path:
        raise CliValidationError(f"{label}: BOM-символ в пути недопустим")
    if not is_absolute_path(path):
        raise CliValidationError(
            f"{label}: ожидается абсолютный путь копии/выхода")
    if allowed_roots and not any(
            is_within(path, root) for root in allowed_roots):
        raise CliValidationError(
            f"{label}: путь вне разрешённого каталога задания")
    return normalize_macro_path(path)


def _encode_manifest(payload: Mapping[str, Any]) -> Tuple[bytes, str]:
    data = json.dumps(
        payload, ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode("utf-8")
    return data, hashlib.sha256(data).hexdigest()


def _validate_parameters(parameters: Mapping[str, str]) -> Dict[str, str]:
    result: Dict[str, str] = {}
    for key, value in parameters.items():
        name = validate_macro_identifier(str(key), "parameters.name")
        text = validate_macro_string(
            str(value), f"parameters[{name}]",
            max_chars=_MAX_PARAM_CHARS)
        result[name] = text
    return result


def _macro_literal(value: str) -> str:
    return '"' + quote_macro_string(value) + '"'


def build_typed_macro(
    request: TypedMacroRequest,
    *,
    spec: Optional[MacroSpec] = None,
    token: Optional[MacroToken] = None,
    clock: Callable[[], float] = time.time,
) -> BuiltMacro:
    """Собрать типизированный макрос, его манифест и кодированные байты."""
    chosen_spec = spec if spec is not None else TYPED_MACRO_SPECS.get(
        request.kind)
    if chosen_spec is None:
        raise CliValidationError(
            f"неизвестный вид типизированного макроса: {request.kind!r}")
    if request.kind not in ("db_export", "write_file"):
        raise CliValidationError(
            f"вид типизированного макроса не поддержан: {request.kind!r}")
    if not isinstance(request.allowed_roots, tuple):
        roots = tuple(request.allowed_roots)
    else:
        roots = request.allowed_roots
    chosen_token = token if token is not None else request.token
    opid = request.opid or (chosen_token.opid if chosen_token else "")
    if opid:
        validate_opid(opid)
    if chosen_token is None:
        chosen_token = MacroToken.generate(opid, issued_at=float(clock()))
    if opid and chosen_token.opid and chosen_token.opid != opid:
        raise CliValidationError(
            "opid запроса и токена не совпадают")
    if not opid and chosen_token.opid:
        opid = chosen_token.opid
    project_literal = _macro_path_literal(
        request.project_path, "project_path", roots)
    output_literal = _macro_path_literal(
        request.output_path, "output_path", roots)
    marker_literal = _macro_path_literal(
        request.marker_path, "marker_path", roots)
    manifest_path = request.manifest_path or os.path.join(
        os.path.dirname(request.marker_path), "inputs.json")
    manifest_literal = _macro_path_literal(
        manifest_path, "manifest_path", roots)
    project_name = os.path.basename(request.project_path)
    output_name = os.path.basename(request.output_path)
    if _BOM_CHAR in project_name or _BOM_CHAR in output_name:
        raise CliValidationError("BOM-символ в имени файла недопустим")
    validate_macro_string(project_name, "project_name", max_chars=512)
    validate_macro_string(output_name, "output_name", max_chars=512)
    params = _validate_parameters(request.parameters)

    project_suffix = os.path.splitext(request.project_path)[1].lower()
    output_suffix = os.path.splitext(request.output_path)[1].lower()
    lines: Tuple[str, ...] = ()
    pack_index_str = ""
    optional_constraints: Dict[str, Any] = {}

    if request.kind == "db_export":
        if project_suffix not in (".prt", ".xprt", ".pak"):
            raise CliValidationError(
                "db_export: проект должен быть .prt, .xprt или .pak")
        if chosen_spec.output_suffixes and output_suffix not in (
                chosen_spec.output_suffixes):
            raise CliValidationError(
                f"db_export: выход должен быть "
                f"{', '.join(chosen_spec.output_suffixes)}")
        if request.lines:
            raise CliValidationError("db_export: lines не используются")
        if project_suffix == ".pak":
            index = request.pack_member_index
            if index is None:
                raise CliValidationError(
                    "db_export для .pak требует pack_member_index")
            if isinstance(index, bool) or not isinstance(index, int) or (
                    index < 0):
                raise CliValidationError(
                    "pack_member_index: ожидается неотрицательное целое")
            pack_index_str = validate_macro_number(index, "pack_member_index")
            optional_constraints["pack_member_index"] = index
        elif request.pack_member_index is not None:
            raise CliValidationError(
                "pack_member_index допустим только для .pak")
    elif request.kind == "write_file":
        if project_suffix not in (".prt", ".xprt"):
            raise CliValidationError(
                "write_file: проект должен быть .prt или .xprt")
        if not request.lines:
            raise CliValidationError(
                "write_file: нужна хотя бы одна строка lines")
        if request.pack_member_index is not None:
            raise CliValidationError(
                "write_file: pack_member_index не используется")
        validated_lines = tuple(
            validate_macro_string(line, f"lines[{index}]")
            for index, line in enumerate(request.lines))
        lines = validated_lines
        optional_constraints["lines"] = list(lines)

    expected_outputs = [output_name]
    manifest_payload: Dict[str, Any] = {
        "format": "simintech-headless-macro-inputs/1",
        "kind": request.kind,
        "opid": opid,
        "token": chosen_token.token,
        "project": project_name,
        "output": output_name,
        "expected_outputs": expected_outputs,
        "parameters": params,
        "constraints": optional_constraints,
    }
    if request.kind == "write_file":
        manifest_payload["expected_lines"] = list(lines)
    manifest_bytes, manifest_sha = _encode_manifest(manifest_payload)

    body: list[str] = []
    body.append("initialization")
    body.append('  hl_status = "ok";')
    body.append(f"  hl_manifest = {_macro_literal(manifest_literal)};")
    if request.kind == "db_export" and project_suffix == ".pak":
        body.append(
            f"  hl_pack = openpack({_macro_literal(project_literal)}, 0);")
        body.append('  if hl_pack = 0 then hl_status = "error:openpack";')
        body.append("  if hl_pack <> 0 then begin")
        body.append("    initpack(hl_pack, 0);")
        body.append(
            f"    hl_prj = getpackprojectid(hl_pack, {pack_index_str});")
        body.append(
            '    if hl_prj = 0 then hl_status = "error:getpackprojectid";')
        body.append("    if hl_prj <> 0 then begin")
        body.append(
            f"      dbexporttoxml(hl_prj, {_macro_literal(output_literal)});")
        body.append("      closeproject(hl_prj, 0);")
        body.append("    end;")
        body.append("    closepack(hl_pack, 0);")
        body.append("  end;")
    else:
        body.append(
            f"  hl_prj = openproject({_macro_literal(project_literal)}, 0);")
        body.append('  if hl_prj = 0 then hl_status = "error:openproject";')
        body.append("  if hl_prj <> 0 then begin")
        body.append("    initproject(hl_prj, 0);")
        if request.kind == "db_export":
            body.append(
                f"    dbexporttoxml(hl_prj, {_macro_literal(output_literal)});")
        else:
            body.append(
                f"    hl_fid = createfile({_macro_literal(output_literal)}, -1);")
            for line in lines:
                body.append(
                    f"    writelnutf8(hl_fid, {_macro_literal(line)});")
            body.append("    freeobject(hl_fid);")
        body.append("    closeproject(hl_prj, 0);")
        body.append("  end;")
    body.append(
        f"  hl_fid = createfile({_macro_literal(marker_literal)}, -1);")
    body.append(
        f"  writelnutf8(hl_fid, {_macro_literal('TOKEN=' + chosen_token.token)});")
    body.append(
        f"  writelnutf8(hl_fid, {_macro_literal('OPID=' + opid)});")
    body.append('  writelnutf8(hl_fid, "STATUS=" + hl_status);')
    body.append(
        f"  writelnutf8(hl_fid, {_macro_literal('PROJECT=' + project_name)});")
    body.append(
        f"  writelnutf8(hl_fid, {_macro_literal('OUTPUT=' + output_name)});")
    body.append('  writelnutf8(hl_fid, "MANIFEST=" + hl_manifest);')
    body.append(
        f"  writelnutf8(hl_fid, {_macro_literal('SHA256=' + manifest_sha)});")
    body.append(
        f"  writelnutf8(hl_fid, "
        f"{_macro_literal('INPUTS_SHA256=' + manifest_sha)});")
    body.append('  writelnutf8(hl_fid, "END_MARKER");')
    body.append("  freeobject(hl_fid);")
    body.append("  closeapp;")
    body.append("end;")
    macro_text = "\n".join(body) + "\n"
    limit = min(
        int(request.max_bytes), int(chosen_spec.max_bytes),
        MAX_MACRO_BYTES)
    macro_bytes, encoding = encode_macro_text(macro_text, max_bytes=limit)
    decoded = macro_bytes.decode(encoding)
    if decoded != macro_text:
        raise CliValidationError(
            "макрос: текст изменился после кодирования")
    expected_snippets = [
        chosen_token.token,
        manifest_sha,
        project_literal,
        output_literal,
        manifest_literal,
        "MANIFEST=",
    ]
    if opid:
        expected_snippets.append(opid)
    if pack_index_str:
        expected_snippets.append(
            f"getpackprojectid(hl_pack, {pack_index_str})")
    for line in lines:
        expected_snippets.append(_macro_literal(line))
    for snippet in expected_snippets:
        if snippet not in decoded:
            raise CliValidationError(
                "макрос: проверяемое значение не пережило кодирование")
    return BuiltMacro(
        text=macro_text,
        data=macro_bytes,
        encoding=encoding,
        token=chosen_token,
        kind=request.kind,
        project_path=request.project_path,
        output_path=request.output_path,
        marker_path=request.marker_path,
        manifest_path=manifest_path,
        project_name=project_name,
        output_name=output_name,
        sha256=hashlib.sha256(macro_bytes).hexdigest(),
        inputs_manifest=manifest_payload,
        manifest_bytes=manifest_bytes,
        inputs_manifest_sha256=manifest_sha,
        expected_sha256=manifest_sha,
        expected_lines=lines if request.kind == "write_file" else None,
    )


__all__ = [
    "BuiltMacro",
    "MacroSpec",
    "MacroToken",
    "TYPED_MACRO_SPECS",
    "TypedMacroRequest",
    "build_typed_macro",
    "encode_macro_text",
    "validate_macro_identifier",
    "validate_macro_number",
    "validate_macro_string",
]
