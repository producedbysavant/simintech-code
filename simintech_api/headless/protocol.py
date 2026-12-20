"""Протокол результата headless-операции и редактированный манифест.

`OperationResult` разделяет исход процесса, доказанность эффекта, публикацию
и очистку. `verified` выставляется только при доказанном эффекте и
подтверждённой очистке. Нулевой код возврата без доказательства эффекта даёт
`unverified`. Статусы `partial`/`unknown` и недоказанная очистка блокируют
новые записи до сверки.

Публичный манифест ограничен по размеру, не содержит полного текста модели
или макроса и частных путей: каталоги путей заменяются, строки очищаются.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

from .args import ExitCodeInfo

#: Версия протокола headless-результата.
PROTOCOL_VERSION = "simintech-headless/1"
HEADLESS_PROTOCOL_VERSION = PROTOCOL_VERSION

#: Предел размера публичного манифеста в байтах UTF-8.
MAX_PUBLIC_MANIFEST_BYTES = 16 * 1024


class ProcessStatus(str, Enum):
    """Исход собственного процесса."""

    NOT_STARTED = "not_started"
    UNKNOWN = "unknown"
    COMPLETED = "completed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    CRASHED = "crashed"


class EffectStatus(str, Enum):
    """Доказанность объявленного эффекта операции."""

    NONE = "none"
    VERIFIED = "verified"
    UNVERIFIED = "unverified"
    PARTIAL = "partial"
    UNKNOWN = "unknown"
    FAILED = "failed"


class PublicationStatus(str, Enum):
    """Исход публикации результата в целевой путь."""

    NOT_REQUESTED = "not_requested"
    NOT_PUBLISHED = "not_published"
    PUBLISHED = "published"
    PUBLISHED_CLEANUP_FAILED = "published_cleanup_failed"
    FAILED = "failed"
    UNKNOWN = "unknown"


class CleanupStatus(str, Enum):
    """Подтверждённость очистки процессов и временных данных."""

    NOT_REQUIRED = "not_required"
    NOT_STARTED = "not_started"
    CONFIRMED = "confirmed"
    COMPLETE = "confirmed"
    INCOMPLETE = "incomplete"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ArtifactRecord:
    """Артефакт операции с размером, хешем и признаком свежести."""

    path: str
    role: str
    size: int = 0
    sha256: str = ""
    fresh: bool = False
    mtime_ns: Optional[int] = None

    def redacted(self) -> "ArtifactRecord":
        """Копия с обезличенным путём (только имя файла)."""
        return replace(self, path=redact_path(self.path))


@dataclass(frozen=True)
class PhaseTimings:
    """Времена фаз операции в секундах (монотонные измерения)."""

    prepare_s: float = 0.0
    ready_s: float = 0.0
    run_s: float = 0.0
    save_s: float = 0.0
    exit_s: float = 0.0
    cleanup_s: float = 0.0
    total_s: float = 0.0

    def as_dict(self) -> Dict[str, float]:
        return {
            "prepare_s": round(float(self.prepare_s), 6),
            "ready_s": round(float(self.ready_s), 6),
            "run_s": round(float(self.run_s), 6),
            "save_s": round(float(self.save_s), 6),
            "exit_s": round(float(self.exit_s), 6),
            "cleanup_s": round(float(self.cleanup_s), 6),
            "total_s": round(float(self.total_s), 6),
        }


#: Шаблоны путей, которые нельзя отдавать в публичный манифест.
_WIN_PATH_RE = re.compile(r"(?i)\b[A-Za-z]:\\[^\s\"'<>|,;)]*")
_UNC_PATH_RE = re.compile(r"\\\\[^\s\"'<>|,;)]+")
_POSIX_PATH_RE = re.compile(
    r"(?<![\w])/(?:[^\s\"'<>|,;)/]+/)+[^\s\"'<>|,;)]*")
_HOME_PATH_RE = re.compile(r"~/[^\s\"'<>|,;)]+")
_SEPARATOR_RE = re.compile(r"[\\/]+")


def redact_path(path: str) -> str:
    """Оставить от пути только последний компонент (имя файла)."""
    if not path:
        return ""
    parts = [part for part in _SEPARATOR_RE.split(path.strip()) if part]
    if not parts:
        return "<path>"
    return parts[-1]


def redact_text(text: str) -> str:
    """Убрать из текста абсолютные и домашние пути."""
    if not text:
        return text
    cleaned = _UNC_PATH_RE.sub("<path>", text)
    cleaned = _WIN_PATH_RE.sub("<path>", cleaned)
    cleaned = _POSIX_PATH_RE.sub("<path>", cleaned)
    cleaned = _HOME_PATH_RE.sub("<path>", cleaned)
    return cleaned


def _limit_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[:limit - 1] + "…"


_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def sanitize_request_id(value: str) -> str:
    """Обезличить и ограничить `request_id` для журнала и манифеста.

    Идентификатор считается непрозрачным: пропускаются только безопасные
    символы `[A-Za-z0-9._-]` длиной до 128. Всё остальное (пути, пробелы,
    двоеточия, обратные слэши, длинные строки) заменяется стабильным
    хешем без раскрытия исходного значения.
    """
    text = str(value)
    if not text:
        return ""
    if _SAFE_REQUEST_ID_RE.match(text):
        return text
    digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:32]
    return f"req-{digest}"


def _public_artifacts(
    artifacts: Tuple[ArtifactRecord, ...]
) -> Tuple[Dict[str, Any], ...]:
    result: List[Dict[str, Any]] = []
    for item in artifacts:
        result.append({
            "path": redact_path(item.path),
            "role": item.role,
            "size": int(item.size),
            "sha256": item.sha256,
            "fresh": bool(item.fresh),
            "mtime_ns": item.mtime_ns,
        })
    return tuple(result)


@dataclass(frozen=True)
class OperationResult:
    """Итог headless-операции по протоколу `simintech-headless/1`."""

    opid: str = ""
    request_id: str = ""
    revision_before: str = ""
    revision_after: str = ""
    method: str = ""
    context: str = ""
    build: str = ""
    process_status: ProcessStatus = ProcessStatus.NOT_STARTED
    effect_status: EffectStatus = EffectStatus.UNVERIFIED
    publication_status: PublicationStatus = PublicationStatus.NOT_REQUESTED
    cleanup_status: CleanupStatus = CleanupStatus.NOT_REQUIRED
    pid: Optional[int] = None
    start_time: Optional[float] = None
    job_id: Optional[str] = None
    returncode: Optional[int] = None
    exit_info: Optional[ExitCodeInfo] = None
    timings: PhaseTimings = field(default_factory=PhaseTimings)
    expected_artifacts: Tuple[ArtifactRecord, ...] = ()
    artifacts: Tuple[ArtifactRecord, ...] = ()
    confirmed_actions: Tuple[str, ...] = ()
    error: str = ""
    warnings: Tuple[str, ...] = ()

    @property
    def verified(self) -> bool:
        """Доказан эффект и подтверждена очистка (и нет провала публикации)."""
        return (
            self.effect_status is EffectStatus.VERIFIED
            and self.cleanup_status in (
                CleanupStatus.CONFIRMED, CleanupStatus.NOT_REQUIRED)
            and self.publication_status in (
                PublicationStatus.NOT_REQUESTED,
                PublicationStatus.NOT_PUBLISHED,
                PublicationStatus.PUBLISHED,
            )
        )

    @property
    def published_with_cleanup_failure(self) -> bool:
        """Результат опубликован, но очистка не удалась (не повторять запись)."""
        return (
            self.publication_status is PublicationStatus.PUBLISHED_CLEANUP_FAILED
        )

    @property
    def blocks_new_writes(self) -> bool:
        """Нужна сверка: новые записи до неё запрещены."""
        return (
            self.effect_status in (
                EffectStatus.PARTIAL, EffectStatus.UNKNOWN)
            or self.publication_status in (
                PublicationStatus.UNKNOWN,
                PublicationStatus.PUBLISHED_CLEANUP_FAILED,
            )
            or self.cleanup_status in (
                CleanupStatus.INCOMPLETE, CleanupStatus.UNKNOWN)
        )

    def public_manifest(
        self, *, max_bytes: int = MAX_PUBLIC_MANIFEST_BYTES
    ) -> "OperationManifest":
        """Собрать ограниченный и обезличенный публичный манифест."""
        return OperationManifest.from_result(self, max_bytes=max_bytes)


@dataclass(frozen=True)
class OperationManifest:
    """Публичный манифест операции: без текста модели/макроса и путей."""

    protocol_version: str = PROTOCOL_VERSION
    opid: str = ""
    request_id: str = ""
    revision_before: str = ""
    revision_after: str = ""
    method: str = ""
    context: str = ""
    build: str = ""
    process_status: str = ProcessStatus.NOT_STARTED.value
    effect_status: str = EffectStatus.UNVERIFIED.value
    publication_status: str = PublicationStatus.NOT_REQUESTED.value
    cleanup_status: str = CleanupStatus.NOT_REQUIRED.value
    verified: bool = False
    blocks_new_writes: bool = False
    published_with_cleanup_failure: bool = False
    pid: Optional[int] = None
    start_time: Optional[float] = None
    job_id: Optional[str] = None
    returncode: Optional[int] = None
    exit_code: Optional[int] = None
    exit_name: Optional[str] = None
    exit_description: Optional[str] = None
    exit_ok: Optional[bool] = None
    exit_crash: Optional[bool] = None
    timings: Dict[str, float] = field(default_factory=dict)
    expected_artifacts: Tuple[Dict[str, Any], ...] = ()
    artifacts: Tuple[Dict[str, Any], ...] = ()
    confirmed_actions: Tuple[str, ...] = ()
    error: str = ""
    warnings: Tuple[str, ...] = ()
    truncated: bool = False

    @classmethod
    def from_result(
        cls,
        result: OperationResult,
        *,
        max_bytes: int = MAX_PUBLIC_MANIFEST_BYTES,
    ) -> "OperationManifest":
        info = result.exit_info
        manifest = cls(
            protocol_version=PROTOCOL_VERSION,
            opid=_limit_text(result.opid, 128),
            request_id=sanitize_request_id(result.request_id),
            revision_before=_limit_text(result.revision_before, 128),
            revision_after=_limit_text(result.revision_after, 128),
            method=_limit_text(result.method, 64),
            context=_limit_text(redact_text(result.context), 128),
            build=_limit_text(result.build, 128),
            process_status=result.process_status.value,
            effect_status=result.effect_status.value,
            publication_status=result.publication_status.value,
            cleanup_status=result.cleanup_status.value,
            verified=result.verified,
            blocks_new_writes=result.blocks_new_writes,
            published_with_cleanup_failure=(
                result.published_with_cleanup_failure),
            pid=result.pid,
            start_time=result.start_time,
            job_id=_limit_text(result.job_id, 128) if result.job_id else None,
            returncode=result.returncode,
            exit_code=info.code if info is not None else None,
            exit_name=info.name if info is not None else None,
            exit_description=info.description if info is not None else None,
            exit_ok=info.ok if info is not None else None,
            exit_crash=info.crash if info is not None else None,
            timings=result.timings.as_dict(),
            expected_artifacts=_public_artifacts(result.expected_artifacts),
            artifacts=_public_artifacts(result.artifacts),
            confirmed_actions=tuple(
                _limit_text(redact_text(item), 512)
                for item in result.confirmed_actions
            ),
            error=_limit_text(redact_text(result.error), 4096),
            warnings=tuple(
                _limit_text(redact_text(item), 512)
                for item in result.warnings
            ),
        )
        return _bounded(manifest, max_bytes)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "protocol_version": self.protocol_version,
            "opid": self.opid,
            "request_id": self.request_id,
            "revision_before": self.revision_before,
            "revision_after": self.revision_after,
            "method": self.method,
            "context": self.context,
            "build": self.build,
            "process_status": self.process_status,
            "effect_status": self.effect_status,
            "publication_status": self.publication_status,
            "cleanup_status": self.cleanup_status,
            "verified": self.verified,
            "blocks_new_writes": self.blocks_new_writes,
            "published_with_cleanup_failure": (
                self.published_with_cleanup_failure),
            "pid": self.pid,
            "start_time": self.start_time,
            "job_id": self.job_id,
            "returncode": self.returncode,
            "exit_code": self.exit_code,
            "exit_name": self.exit_name,
            "exit_description": self.exit_description,
            "exit_ok": self.exit_ok,
            "exit_crash": self.exit_crash,
            "timings": dict(self.timings),
            "expected_artifacts": [
                dict(item) for item in self.expected_artifacts],
            "artifacts": [dict(item) for item in self.artifacts],
            "confirmed_actions": list(self.confirmed_actions),
            "error": self.error,
            "warnings": list(self.warnings),
            "truncated": self.truncated,
        }

    def as_dict(self) -> Dict[str, Any]:
        return self.to_dict()

    def to_json(self, *, indent: Optional[int] = None) -> str:
        return json.dumps(
            self.to_dict(), ensure_ascii=False, indent=indent,
            separators=None if indent is not None else (",", ":"))


def _json_size(payload: Dict[str, Any]) -> int:
    return len(json.dumps(
        payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _bounded(
    manifest: OperationManifest, max_bytes: int
) -> OperationManifest:
    """Ужать манифест до предела байт, сохранив обязательные поля."""
    if max_bytes <= 0:
        max_bytes = 1
    current = manifest
    while _json_size(current.to_dict()) > max_bytes:
        if current.warnings:
            current = replace(
                current, warnings=current.warnings[:-1], truncated=True)
            continue
        if current.confirmed_actions:
            current = replace(
                current, confirmed_actions=current.confirmed_actions[:-1],
                truncated=True)
            continue
        if current.artifacts:
            current = replace(
                current, artifacts=current.artifacts[:-1], truncated=True)
            continue
        if current.expected_artifacts:
            current = replace(
                current, expected_artifacts=current.expected_artifacts[:-1],
                truncated=True)
            continue
        if current.error:
            current = replace(
                current, error=current.error[:max(0, len(current.error) // 2)],
                truncated=True)
            continue
        if current.exit_description:
            current = replace(
                current, exit_description=None, truncated=True)
            continue
        if current.timings:
            current = replace(current, timings={}, truncated=True)
            continue
        if current.exit_name:
            current = replace(current, exit_name=None, truncated=True)
            continue
        if current.exit_code is not None:
            current = replace(
                current, exit_code=None, exit_ok=None, exit_crash=None,
                truncated=True)
            continue
        if current.build:
            current = replace(current, build="", truncated=True)
            continue
        if current.context:
            current = replace(current, context="", truncated=True)
            continue
        if current.method:
            current = replace(current, method="", truncated=True)
            continue
        if current.job_id:
            current = replace(current, job_id=None, truncated=True)
            continue
        if current.error == "" and current.warnings == () \
                and current.confirmed_actions == () \
                and current.artifacts == () \
                and current.expected_artifacts == () \
                and current.exit_description is None \
                and current.build == "" and current.context == "" \
                and current.method == "" and current.job_id is None \
                and not current.timings and current.exit_name is None \
                and current.exit_code is None:
            # Минимальный набор полей не помещается в заданный предел.
            break
    return current
