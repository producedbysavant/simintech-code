"""Журнал headless-операций: намерение до старта, итог в `finally`.

Запись хранится в `%LOCALAPPDATA%/simintech-mcp/txn/<opid>` (на Linux и в
тестах корень настраивается). До запуска процесса атомарно с `fsync`
пишется намерение об операции, а итог фиксируется при любом исходе, включая
ошибку подготовки, тайм-аут, отмену и смерть процесса. Намерение без итога
или итог со статусами `partial`/`unknown`, недоказанной очисткой либо
публикацией с неудачной очисткой блокируют новые записи до явной сверки.

Неизвестный результат запрещает автоматический повтор. Публичный манифест
в записи ограничен по размеру и очищен от частных путей и полного текста
модели или макроса.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field, replace
from typing import (
    Any,
    Callable,
    Dict,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

from .args import validate_opid
from .errors import (
    CliValidationError,
    JournalError,
    ReconciliationRequiredError,
)
from .protocol import (
    ArtifactRecord,
    OperationResult,
    redact_path,
    redact_text,
    sanitize_request_id,
)
from .workspace import default_transaction_root

#: Версия формата журнала.
JOURNAL_FORMAT = "simintech-headless-journal/1"

_INTENT_NAME = "intent.json"
_RESULT_NAME = "result.json"
_RECONCILE_NAME = "reconciliation.json"


def default_journal_root() -> str:
    """Корень журнала: `%LOCALAPPDATA%/simintech-mcp/txn` или аналог."""
    return default_transaction_root()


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


def _json_bytes(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode("utf-8")


def _atomic_write_json(path: str, payload: Mapping[str, Any], *,
                       do_fsync: bool = True) -> None:
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{os.path.basename(path)}.",
        suffix=".tmp",
        dir=directory,
    )
    try:
        data = _json_bytes(payload)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            if do_fsync:
                os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        if do_fsync:
            _fsync_directory(directory)
    except BaseException:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise


@contextlib.contextmanager
def _journal_process_lock(root: str) -> Iterator[None]:
    """Межпроцессная блокировка проверки журнала и резервирования opid."""
    os.makedirs(root, exist_ok=True)
    lock_path = os.path.join(root, ".journal.lock")
    handle = open(lock_path, "a+b")
    try:
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if sys.platform == "win32":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def _write_exclusive_json(
    path: str, payload: Mapping[str, Any], *, do_fsync: bool = True
) -> None:
    """Записать новый JSON один раз, не заменяя существующий файл."""
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{os.path.basename(path)}.",
        suffix=".tmp",
        dir=directory,
    )
    try:
        data = _json_bytes(payload)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            if do_fsync:
                os.fsync(handle.fileno())
        try:
            os.link(tmp_path, path)
        except FileExistsError as exc:
            raise JournalError("запись уже создана конкурентно") from exc
        except OSError:
            try:
                exclusive_fd = os.open(
                    path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError as exc:
                raise JournalError(
                    "запись уже создана конкурентно") from exc
            with os.fdopen(exclusive_fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                if do_fsync:
                    os.fsync(handle.fileno())
        if do_fsync:
            _fsync_directory(directory)
    except BaseException:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise
    else:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def _read_json(path: str) -> Optional[Dict[str, Any]]:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def _as_tuple_dicts(value: Any) -> Tuple[Dict[str, Any], ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    result: List[Dict[str, Any]] = []
    for item in value:
        if isinstance(item, dict):
            result.append(dict(item))
    return tuple(result)


def _as_tuple_str(value: Any) -> Tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(str(item) for item in value)


def _artifact_dicts(
    artifacts: Sequence[ArtifactRecord],
) -> Tuple[Dict[str, Any], ...]:
    result: List[Dict[str, Any]] = []
    for item in artifacts:
        redacted = item.redacted()
        result.append({
            "path": redacted.path,
            "role": redacted.role,
            "size": int(redacted.size),
            "sha256": redacted.sha256,
            "fresh": bool(redacted.fresh),
            "mtime_ns": redacted.mtime_ns,
        })
    return tuple(result)


@dataclass(frozen=True)
class OperationIntent:
    """Намерение операции, записываемое до старта процесса."""

    opid: str
    request_id: str = ""
    method: str = ""
    context: str = ""
    revision_before: str = ""
    build: str = ""
    started_at: float = 0.0
    owner_pid: int = 0
    workspace_id: str = ""
    source_name: str = ""
    target_name: str = ""
    modifying: bool = True
    macro_sha256: str = ""
    macro_bytes: int = 0
    request_fingerprint: str = ""
    expected_artifacts: Tuple[ArtifactRecord, ...] = ()
    parameters: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        validate_opid(self.opid)
        object.__setattr__(
            self, "request_id", sanitize_request_id(self.request_id))
        sanitized: Dict[str, str] = {}
        for key, value in self.parameters.items():
            key_text = str(key)[:64]
            value_text = redact_text(str(value))[:256]
            sanitized[key_text] = value_text
        object.__setattr__(self, "parameters", sanitized)
        object.__setattr__(
            self, "source_name", redact_path(self.source_name))
        object.__setattr__(
            self, "target_name", redact_path(self.target_name))
        object.__setattr__(self, "context", redact_text(self.context)[:512])

    def to_dict(self) -> Dict[str, Any]:
        return {
            "format": JOURNAL_FORMAT,
            "kind": "intent",
            "opid": self.opid,
            "request_id": self.request_id,
            "method": self.method,
            "context": self.context,
            "revision_before": self.revision_before,
            "build": self.build,
            "started_at": self.started_at,
            "owner_pid": self.owner_pid,
            "workspace_id": self.workspace_id,
            "source_name": self.source_name,
            "target_name": self.target_name,
            "modifying": bool(self.modifying),
            "macro_sha256": self.macro_sha256,
            "macro_bytes": int(self.macro_bytes),
            "request_fingerprint": self.request_fingerprint,
            "expected_artifacts": [
                dict(item) for item in _artifact_dicts(
                    self.expected_artifacts)],
            "parameters": dict(self.parameters),
        }

    def digest(self) -> str:
        return hashlib.sha256(_json_bytes(self.to_dict())).hexdigest()

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "OperationIntent":
        artifacts: List[ArtifactRecord] = []
        for item in _as_tuple_dicts(data.get("expected_artifacts")):
            artifacts.append(ArtifactRecord(
                path=str(item.get("path", "")),
                role=str(item.get("role", "")),
                size=int(item.get("size", 0) or 0),
                sha256=str(item.get("sha256", "")),
                fresh=bool(item.get("fresh", False)),
                mtime_ns=(
                    int(item["mtime_ns"])
                    if item.get("mtime_ns") is not None else None),
            ))
        parameters: Dict[str, str] = {}
        raw_params = data.get("parameters")
        if isinstance(raw_params, dict):
            for key, value in raw_params.items():
                parameters[str(key)] = str(value)
        return cls(
            opid=str(data.get("opid", "")),
            request_id=str(data.get("request_id", "")),
            method=str(data.get("method", "")),
            context=str(data.get("context", "")),
            revision_before=str(data.get("revision_before", "")),
            build=str(data.get("build", "")),
            started_at=float(data.get("started_at", 0.0) or 0.0),
            owner_pid=int(data.get("owner_pid", 0) or 0),
            workspace_id=str(data.get("workspace_id", "")),
            source_name=str(data.get("source_name", "")),
            target_name=str(data.get("target_name", "")),
            modifying=bool(data.get("modifying", True)),
            macro_sha256=str(data.get("macro_sha256", "")),
            macro_bytes=int(data.get("macro_bytes", 0) or 0),
            request_fingerprint=str(data.get("request_fingerprint", "")),
            expected_artifacts=tuple(artifacts),
            parameters=parameters,
        )


@dataclass(frozen=True)
class JournalRecord:
    """Итог операции в журнале, привязанный к `OperationManifest`."""

    opid: str
    request_id: str = ""
    revision_before: str = ""
    revision_after: str = ""
    method: str = ""
    context: str = ""
    build: str = ""
    process_status: str = "not_started"
    effect_status: str = "unverified"
    publication_status: str = "not_requested"
    cleanup_status: str = "not_required"
    verified: bool = False
    blocks_new_writes: bool = False
    published_with_cleanup_failure: bool = False
    pid: Optional[int] = None
    returncode: Optional[int] = None
    timings: Mapping[str, float] = field(default_factory=dict)
    expected_artifacts: Tuple[Dict[str, Any], ...] = ()
    artifacts: Tuple[Dict[str, Any], ...] = ()
    confirmed_actions: Tuple[str, ...] = ()
    error: str = ""
    warnings: Tuple[str, ...] = ()
    manifest: Mapping[str, Any] = field(default_factory=dict)
    completed: bool = True
    intent_sha256: str = ""
    reconciled: bool = False
    reconciliation: Optional[Mapping[str, Any]] = None

    def __post_init__(self) -> None:
        validate_opid(self.opid)
        object.__setattr__(
            self, "request_id", sanitize_request_id(self.request_id))

    @classmethod
    def from_result(
        cls,
        result: OperationResult,
        *,
        intent: Optional[OperationIntent] = None,
        intent_sha256: str = "",
    ) -> "JournalRecord":
        """Собрать запись из `OperationResult` и его публичного манифеста."""
        manifest = result.public_manifest()
        payload = manifest.to_dict()
        digest = intent_sha256
        if intent is not None:
            digest = intent.digest()
        return cls(
            opid=manifest.opid,
            request_id=manifest.request_id,
            revision_before=manifest.revision_before,
            revision_after=manifest.revision_after,
            method=manifest.method,
            context=manifest.context,
            build=manifest.build,
            process_status=manifest.process_status,
            effect_status=manifest.effect_status,
            publication_status=manifest.publication_status,
            cleanup_status=manifest.cleanup_status,
            verified=manifest.verified,
            blocks_new_writes=manifest.blocks_new_writes,
            published_with_cleanup_failure=(
                manifest.published_with_cleanup_failure),
            pid=manifest.pid,
            returncode=manifest.returncode,
            timings=dict(manifest.timings),
            expected_artifacts=tuple(
                dict(item) for item in manifest.expected_artifacts),
            artifacts=tuple(dict(item) for item in manifest.artifacts),
            confirmed_actions=tuple(manifest.confirmed_actions),
            error=manifest.error,
            warnings=tuple(manifest.warnings),
            manifest=payload,
            completed=True,
            intent_sha256=digest,
            reconciled=False,
            reconciliation=None,
        )

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "format": JOURNAL_FORMAT,
            "kind": "result",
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
            "verified": bool(self.verified),
            "blocks_new_writes": bool(self.blocks_new_writes),
            "published_with_cleanup_failure": bool(
                self.published_with_cleanup_failure),
            "pid": self.pid,
            "returncode": self.returncode,
            "timings": dict(self.timings),
            "expected_artifacts": [
                dict(item) for item in self.expected_artifacts],
            "artifacts": [dict(item) for item in self.artifacts],
            "confirmed_actions": list(self.confirmed_actions),
            "error": self.error,
            "warnings": list(self.warnings),
            "manifest": dict(self.manifest),
            "completed": bool(self.completed),
            "intent_sha256": self.intent_sha256,
            "reconciled": bool(self.reconciled),
            "reconciliation": (
                dict(self.reconciliation)
                if self.reconciliation is not None else None),
        }
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "JournalRecord":
        manifest = data.get("manifest")
        timings_raw = data.get("timings")
        timings: Dict[str, float] = {}
        if isinstance(timings_raw, dict):
            for key, value in timings_raw.items():
                try:
                    timings[str(key)] = float(value)
                except (TypeError, ValueError):
                    continue
        recon = data.get("reconciliation")
        pid_raw = data.get("pid")
        rc_raw = data.get("returncode")
        return cls(
            opid=str(data.get("opid", "")),
            request_id=str(data.get("request_id", "")),
            revision_before=str(data.get("revision_before", "")),
            revision_after=str(data.get("revision_after", "")),
            method=str(data.get("method", "")),
            context=str(data.get("context", "")),
            build=str(data.get("build", "")),
            process_status=str(data.get("process_status", "not_started")),
            effect_status=str(data.get("effect_status", "unverified")),
            publication_status=str(
                data.get("publication_status", "not_requested")),
            cleanup_status=str(
                data.get("cleanup_status", "not_required")),
            verified=bool(data.get("verified", False)),
            blocks_new_writes=bool(data.get("blocks_new_writes", False)),
            published_with_cleanup_failure=bool(
                data.get("published_with_cleanup_failure", False)),
            pid=int(pid_raw) if isinstance(pid_raw, int) else None,
            returncode=int(rc_raw) if isinstance(rc_raw, int) else None,
            timings=timings,
            expected_artifacts=_as_tuple_dicts(
                data.get("expected_artifacts")),
            artifacts=_as_tuple_dicts(data.get("artifacts")),
            confirmed_actions=_as_tuple_str(data.get("confirmed_actions")),
            error=str(data.get("error", "")),
            warnings=_as_tuple_str(data.get("warnings")),
            manifest=dict(manifest) if isinstance(manifest, dict) else {},
            completed=bool(data.get("completed", True)),
            intent_sha256=str(data.get("intent_sha256", "")),
            reconciled=bool(data.get("reconciled", False)),
            reconciliation=dict(recon) if isinstance(recon, dict) else None,
        )


def _record_status_flags(
    record: JournalRecord,
) -> Tuple[bool, bool, bool]:
    """Флаги блокировки, неизвестности и публикации без очистки.

    Блокировка вычисляется из самих статусов протокола, а не только из
    сохранённого поля `blocks_new_writes`: повреждённая или устаревшая запись
    с `partial`/`unknown` обязана блокировать новые записи.
    """
    published_failed = (
        bool(record.published_with_cleanup_failure)
        or record.publication_status == "published_cleanup_failed")
    status_unknown = (
        record.effect_status in ("partial", "unknown")
        or record.publication_status in (
            "unknown", "published_cleanup_failed")
        or record.cleanup_status in ("incomplete", "unknown")
        or not record.completed)
    blocking = status_unknown or bool(record.blocks_new_writes) or (
        published_failed)
    return blocking, status_unknown, published_failed


@dataclass(frozen=True)
class ReconciliationState:
    """Состояние сверки журнала перед новой записью."""

    required: bool = False
    state: str = "clean"
    reason: str = ""
    incomplete_opids: Tuple[str, ...] = ()
    blocked_opids: Tuple[str, ...] = ()
    published_with_cleanup_failure: Tuple[str, ...] = ()
    unknown_outcomes: Tuple[str, ...] = ()
    auto_retry_allowed: bool = True
    blocks_new_writes: bool = False
    details: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "required": bool(self.required),
            "state": self.state,
            "reason": self.reason,
            "incomplete_opids": list(self.incomplete_opids),
            "blocked_opids": list(self.blocked_opids),
            "published_with_cleanup_failure": list(
                self.published_with_cleanup_failure),
            "unknown_outcomes": list(self.unknown_outcomes),
            "auto_retry_allowed": bool(self.auto_retry_allowed),
            "blocks_new_writes": bool(self.blocks_new_writes),
            "details": dict(self.details),
        }


class OperationJournal:
    """Файловый журнал операций с атомарной записью и сверкой."""

    def __init__(
        self,
        root: Optional[str] = None,
        *,
        clock: Callable[[], float] = time.time,
        do_fsync: bool = True,
    ) -> None:
        self.root = os.path.abspath(root) if root else default_journal_root()
        self._clock = clock
        self._fsync = do_fsync
        self._lock = threading.Lock()

    def operation_dir(self, opid: str) -> str:
        validate_opid(opid)
        return os.path.join(self.root, opid)

    def intent_path(self, opid: str) -> str:
        return os.path.join(self.operation_dir(opid), _INTENT_NAME)

    def result_path(self, opid: str) -> str:
        return os.path.join(self.operation_dir(opid), _RESULT_NAME)

    def reconciliation_path(self, opid: str) -> str:
        return os.path.join(self.operation_dir(opid), _RECONCILE_NAME)

    def list_opids(self) -> Tuple[str, ...]:
        if not os.path.isdir(self.root):
            return ()
        result: List[str] = []
        try:
            names = sorted(os.listdir(self.root))
        except OSError as exc:
            raise JournalError(
                f"корень журнала не прочитан: {type(exc).__name__}") \
                from exc
        for name in names:
            path = os.path.join(self.root, name)
            if not os.path.isdir(path) or os.path.islink(path):
                continue
            result.append(name)
        return tuple(result)

    def _write_intent_locked(
        self,
        intent: OperationIntent,
        *,
        check_reconciliation: bool = True,
    ) -> str:
        if check_reconciliation and intent.modifying:
            state = self.reconciliation_state()
            if state.blocks_new_writes:
                first_opid = (
                    state.blocked_opids[0]
                    if state.blocked_opids
                    else state.incomplete_opids[0]
                    if state.incomplete_opids
                    else state.unknown_outcomes[0]
                    if state.unknown_outcomes
                    else None)
                raise ReconciliationRequiredError(
                    f"новые записи заблокированы до сверки журнала: "
                    f"{state.reason}",
                    opid=first_opid,
                    reason=state.reason,
                )
        intent_path = self.intent_path(intent.opid)
        if os.path.exists(intent_path):
            raise JournalError(
                f"намерение операции {intent.opid} уже записано")
        try:
            _write_exclusive_json(
                intent_path, intent.to_dict(), do_fsync=self._fsync)
        except JournalError:
            raise
        except OSError as exc:
            raise JournalError(
                f"намерение не записано: {type(exc).__name__}") from exc
        return intent_path

    def write_intent(
        self,
        intent: OperationIntent,
        *,
        check_reconciliation: bool = True,
    ) -> str:
        """Атомарно записать намерение до старта процесса."""
        validate_opid(intent.opid)
        with self._lock:
            with _journal_process_lock(self.root):
                return self._write_intent_locked(
                    intent, check_reconciliation=check_reconciliation)

    def begin_or_replay(
        self,
        intent: OperationIntent,
        *,
        check_reconciliation: bool = True,
    ) -> Tuple[str, Optional[JournalRecord]]:
        """Атомарно зарезервировать opid или вернуть прежний итог request_id.

        Проверка `request_id` и запись намерения выполняются в одной
        межпроцессной критической секции: два одновременных запроса с одним
        ключом не создадут две операции.
        """
        validate_opid(intent.opid)
        with self._lock:
            with _journal_process_lock(self.root):
                if intent.request_id:
                    found = self.find_request(intent.request_id)
                    if found is not None:
                        previous, record = found
                        if (previous.request_fingerprint
                                != intent.request_fingerprint):
                            raise CliValidationError(
                                "request_id уже использован с другими "
                                f"параметрами (операция {previous.opid}); "
                                "измените request_id")
                        if record is None:
                            raise ReconciliationRequiredError(
                                "операция с этим request_id уже начата и не "
                                "завершена: нужна сверка журнала",
                                opid=previous.opid,
                                reason="повтор request_id без итога "
                                       "предыдущей операции")
                        if record.blocks_new_writes:
                            raise ReconciliationRequiredError(
                                "предыдущая операция с этим request_id "
                                "заблокировала новые записи до сверки "
                                "журнала",
                                opid=previous.opid,
                                reason=record.error or
                                "статус предыдущей операции")
                        return "", record
                path = self._write_intent_locked(
                    intent, check_reconciliation=check_reconciliation)
                return path, None

    def begin(self, intent: OperationIntent, *,
              check_reconciliation: bool = True) -> str:
        """Псевдоним `write_intent` для явного начала операции."""
        return self.write_intent(
            intent, check_reconciliation=check_reconciliation)

    def write_record(
        self,
        record: JournalRecord,
        *,
        check_intent: bool = True,
    ) -> str:
        """Атомарно записать итог операции."""
        validate_opid(record.opid)
        with self._lock:
            with _journal_process_lock(self.root):
                intent_path = self.intent_path(record.opid)
                if check_intent and not os.path.exists(intent_path):
                    raise JournalError(
                        f"итог операции {record.opid} записывается без "
                        "намерения")
                result_path = self.result_path(record.opid)
                try:
                    _atomic_write_json(
                        result_path, record.to_dict(), do_fsync=self._fsync)
                except OSError as exc:
                    raise JournalError(
                        f"итог не записан: {type(exc).__name__}") from exc
                return result_path

    def finish(
        self,
        result: OperationResult,
        *,
        intent: Optional[OperationIntent] = None,
    ) -> JournalRecord:
        """Записать итог в `finally`, сохранив связь с намерением."""
        with self._lock:
            intent_sha = ""
            loaded: Optional[OperationIntent] = intent
            if loaded is None:
                loaded = self.load_intent(result.opid)
            if loaded is not None:
                intent_sha = loaded.digest()
            record = JournalRecord.from_result(
                result, intent=loaded, intent_sha256=intent_sha)
            return_record = record
        self.write_record(return_record)
        return return_record

    def find_request(
        self, request_id: str
    ) -> Optional[Tuple[OperationIntent, Optional[JournalRecord]]]:
        """Найти прежнюю операцию по обезличенному `request_id`."""
        wanted = sanitize_request_id(request_id)
        if not wanted:
            return None
        for opid in self.list_opids():
            intent_path = self.intent_path(opid)
            if not os.path.exists(intent_path):
                continue
            intent = self.load_intent(opid)
            if intent is None or intent.request_id != wanted:
                continue
            record: Optional[JournalRecord] = None
            if os.path.exists(self.result_path(opid)):
                record = self.load_record(opid)
            return intent, record
        return None

    def load_intent(self, opid: str) -> Optional[OperationIntent]:
        path = self.intent_path(opid)
        data = _read_json(path)
        if data is None:
            if os.path.exists(path):
                raise JournalError(f"намерение операции {opid} повреждено")
            return None
        if data.get("opid") != opid or data.get("kind") != "intent":
            raise JournalError(f"намерение операции {opid} повреждено")
        try:
            return OperationIntent.from_dict(data)
        except (TypeError, ValueError) as exc:
            raise JournalError(
                f"намерение операции {opid} не разобрано") from exc

    def load_record(self, opid: str) -> Optional[JournalRecord]:
        path = self.result_path(opid)
        data = _read_json(path)
        if data is None:
            if os.path.exists(path):
                raise JournalError(f"итог операции {opid} повреждён")
            return None
        if data.get("opid") != opid or data.get("kind") != "result":
            raise JournalError(f"итог операции {opid} повреждён")
        try:
            return JournalRecord.from_dict(data)
        except (TypeError, ValueError) as exc:
            raise JournalError(
                f"итог операции {opid} не разобран") from exc

    def _reconciliation_resolved(self, opid: str) -> bool:
        data = _read_json(self.reconciliation_path(opid))
        return bool(
            data is not None
            and data.get("opid") == opid
            and data.get("state") == "resolved"
            and str(data.get("resolution", "")).strip())

    def pending_opids(self) -> Tuple[str, ...]:
        pending: List[str] = []
        for opid in self.list_opids():
            has_intent = os.path.exists(self.intent_path(opid))
            has_result = os.path.exists(self.result_path(opid))
            if has_intent and not has_result:
                pending.append(opid)
        return tuple(pending)

    def reconciliation_state(self) -> ReconciliationState:
        """Сводное состояние: незавершённые и заблокированные операции."""
        incomplete: List[str] = []
        blocked: List[str] = []
        published_failed: List[str] = []
        unknown: List[str] = []
        reasons: List[str] = []
        details: Dict[str, Any] = {}
        for opid in self.list_opids():
            if self._reconciliation_resolved(opid):
                continue
            intent_exists = os.path.exists(self.intent_path(opid))
            result_exists = os.path.exists(self.result_path(opid))
            if intent_exists and not result_exists:
                incomplete.append(opid)
                unknown.append(opid)
                reasons.append(
                    f"{opid}: намерение без итога, требуется сверка владения "
                    f"и файлов")
                details[opid] = {"state": "incomplete"}
                continue
            if result_exists:
                try:
                    record = self.load_record(opid)
                except JournalError:
                    record = None
                if record is None:
                    unknown.append(opid)
                    blocked.append(opid)
                    reasons.append(
                        f"{opid}: итог не прочитан, результат неизвестен")
                    details[opid] = {"state": "corrupt_result"}
                    continue
                if record.reconciled:
                    continue
                blocking, is_unknown, pub_failed = _record_status_flags(
                    record)
                if pub_failed:
                    published_failed.append(opid)
                if is_unknown:
                    unknown.append(opid)
                if blocking:
                    blocked.append(opid)
                    reasons.append(
                        f"{opid}: статус блокирует новые записи "
                        f"(effect={record.effect_status}, "
                        f"publication={record.publication_status}, "
                        f"cleanup={record.cleanup_status})")
                    details[opid] = {
                        "state": "blocked",
                        "effect_status": record.effect_status,
                        "publication_status": record.publication_status,
                        "cleanup_status": record.cleanup_status,
                    }
            elif not intent_exists:
                details[opid] = {"state": "unknown_dir"}
        blocks = bool(incomplete or blocked)
        auto_retry = not (
            unknown or published_failed or incomplete)
        required = bool(blocks or published_failed)
        return ReconciliationState(
            required=required,
            state="required" if required else "clean",
            reason="; ".join(reasons),
            incomplete_opids=tuple(incomplete),
            blocked_opids=tuple(blocked),
            published_with_cleanup_failure=tuple(published_failed),
            unknown_outcomes=tuple(unknown),
            auto_retry_allowed=auto_retry,
            blocks_new_writes=blocks,
            details=details,
        )

    def can_auto_retry(self, opid: str) -> bool:
        """Можно ли автоматически повторить операцию с тем же opid."""
        validate_opid(opid)
        if self._reconciliation_resolved(opid):
            return True
        if os.path.exists(self.intent_path(opid)) and not os.path.exists(
                self.result_path(opid)):
            return False
        if os.path.exists(self.result_path(opid)):
            try:
                record = self.load_record(opid)
            except JournalError:
                return False
            if record is None:
                return False
            if record.reconciled:
                return True
            blocking, is_unknown, pub_failed = _record_status_flags(record)
            if blocking or is_unknown or pub_failed:
                return False
        state = self.reconciliation_state()
        if state.blocks_new_writes:
            return False
        return state.auto_retry_allowed

    def reconcile(
        self,
        opid: str,
        *,
        resolution: str,
        ownership_verified: bool = False,
        checked_paths: Sequence[str] = (),
        note: str = "",
    ) -> ReconciliationState:
        """Отметить сверку операции с проверкой владения или файлов."""
        validate_opid(opid)
        text = str(resolution).strip()
        if not text:
            raise JournalError("сверка требует непустого описания")
        if not ownership_verified and not checked_paths:
            raise ReconciliationRequiredError(
                "сверка требует подтверждения владения процессом или "
                "проверенных путей файлов",
                opid=opid,
                reason="нет доказательства сверки")
        with self._lock:
            reconciled_at = float(self._clock())
            payload: Dict[str, Any] = {
                "format": JOURNAL_FORMAT,
                "kind": "reconciliation",
                "opid": opid,
                "state": "resolved",
                "resolution": redact_text(text)[:512],
                "note": redact_text(note)[:512],
                "ownership_verified": bool(ownership_verified),
                "checked_paths": [
                    redact_path(str(item)) for item in checked_paths],
                "reconciled_at": reconciled_at,
            }
            reconcile_path = self.reconciliation_path(opid)
            try:
                _atomic_write_json(
                    reconcile_path, payload, do_fsync=self._fsync)
            except OSError as exc:
                raise JournalError(
                    f"сверка не записана: {type(exc).__name__}") from exc
            record: Optional[JournalRecord] = None
            try:
                record = self.load_record(opid)
            except JournalError:
                record = None
            if record is not None:
                updated = replace(
                    record,
                    reconciled=True,
                    reconciliation=payload,
                )
                try:
                    _atomic_write_json(
                        self.result_path(opid), updated.to_dict(),
                        do_fsync=self._fsync)
                except OSError as exc:
                    raise JournalError(
                        f"обновлённый итог не записан: "
                        f"{type(exc).__name__}") from exc
        return self.reconciliation_state()

    def public_manifest(self, opid: str) -> Optional[Dict[str, Any]]:
        """Публичный ограниченный манифест операции из журнала."""
        record = self.load_record(opid)
        if record is None:
            return None
        return dict(record.manifest)


__all__ = [
    "JOURNAL_FORMAT",
    "JournalRecord",
    "OperationIntent",
    "OperationJournal",
    "ReconciliationState",
    "default_journal_root",
]
