"""Единый headless-исполнитель SimInTech без COM.

Исполнитель на каждое задание берёт аренду профиля в одном потоке, проверяет
ревизию исходника под блокировкой, создаёт изолированную рабочую копию,
запускает собственный процесс через `ProcessRunner`/Job Object, пишет
намерение и итог в журнал, независимо проверяет результат и только затем
публикует его (если публикация запрошена). Своя копия и свой процесс
очищаются, статус очистки фиксируется в результате и журнале.

Для тестов предусмотрены швы: фабрика процессов `ProcessFactory`, вызов
`run_callable`, подменяемые часы и генераторы идентификаторов. Реальный
`subprocess` используется только внутри `headless.process`.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sys
import time
from dataclasses import dataclass, field, replace
from dataclasses import fields as dataclass_fields, is_dataclass
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
)

from .args import (
    ExitCodeInfo,
    classify_exit_code,
    find_mmain,
    validate_opid,
    validate_path_arg,
    validate_positive_number,
)
from .commands import (
    build_macro_command,
    build_run_project_command,
    build_save_as_command,
)
from .errors import (
    CleanupError,
    CliValidationError,
    HeadlessError,
    JournalError,
    OwnershipUnknownError,
    ProfileBusyError,
    ReconciliationRequiredError,
    cleanup_failure_info,
)
from .journal import JournalRecord, OperationIntent, OperationJournal
from .macros import (
    MacroToken,
    TypedMacroRequest,
    build_typed_macro,
    encode_macro_text,
)
from .process import (
    Kernel32Api,
    ProcessFactory,
    ProcessOutcome,
    ProcessRunner,
    SpawnRequest,
)
from .profile import (
    MutexBackend,
    ProfileLease,
    check_profile_context,
    check_profile_processes,
)
from .protocol import (
    ArtifactRecord,
    CleanupStatus,
    EffectStatus,
    OperationResult,
    PhaseTimings,
    ProcessStatus,
    PublicationStatus,
)
from .verify import (
    TEXT_RESULT_KINDS,
    FileVerification,
    verify_artifact,
    verify_macro_marker,
    verify_result_file,
)
from .workspace import (
    Fingerprint,
    OperationWorkspace,
    PathPolicyError,
    PublicationConflictError,
    PublicationError,
    SourceChangedError,
    StagedTree,
    WorkspaceError,
    WorkspacePolicy,
    audit_macro_outputs,
    compute_fingerprint,
    default_transaction_root,
    fingerprint_optional,
    is_absolute_path,
    is_network_path,
    is_within,
    publish_file,
)

Clock = Callable[[], float]
RunCallable = Callable[[SpawnRequest], ProcessOutcome]
OutputValidator = Callable[[str], bool]

ALLOWED_PROJECT_OUTPUT_SUFFIXES: Tuple[str, ...] = (".prt", ".xprt")


def default_artifacts_dir(
    env: Optional[Mapping[str, str]] = None,
) -> str:
    """Каталог архивных артефактов операций вне исходного дерева.

    По умолчанию лежит рядом с каталогом транзакций:
    `%LOCALAPPDATA%/simintech-mcp/artifacts`. Переменная
    `SIMINTECH_ARTIFACTS_DIR` переопределяет путь.
    """
    environment = env if env is not None else os.environ
    override = (environment.get("SIMINTECH_ARTIFACTS_DIR") or "").strip()
    if override:
        return os.path.abspath(override)
    txn_root = default_transaction_root(environment)
    return os.path.join(os.path.dirname(txn_root), "artifacts")


def generate_opid(
    prefix: str = "op",
    *,
    clock: Callable[[], float] = time.time,
    nonce: Optional[str] = None,
) -> str:
    """Сгенерировать безопасный уникальный opid операции."""
    if not prefix or any(
            ch not in "abcdefghijklmnopqrstuvwxyz"
            "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_" for ch in prefix):
        raise CliValidationError(
            "generate_opid: префикс содержит недопустимые символы")
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(float(clock())))
    suffix = nonce if nonce is not None else secrets.token_hex(4)
    if any(ch not in "abcdefghijklmnopqrstuvwxyz"
           "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for ch in suffix):
        raise CliValidationError("generate_opid: недопустимый nonce")
    value = f"{prefix}-{stamp}-{suffix}"
    if len(value) > 64:
        value = f"{prefix[:12]}-{suffix}"[:64]
    return validate_opid(value)


@dataclass(frozen=True)
class ExecutionLimits:
    """Общий дедлайн, пределы фаз и лимиты чтения результатов."""

    timeout_s: float = 300.0
    ready_timeout_s: float = 30.0
    run_timeout_s: Optional[float] = None
    save_timeout_s: float = 60.0
    exit_timeout_s: float = 30.0
    terminate_grace_s: float = 5.0
    artifact_read_timeout_s: float = 2.0
    poll_interval_s: float = 0.01
    artifact_poll_interval_s: float = 0.02
    max_artifact_bytes: int = 64 * 1024 * 1024
    max_macro_file_bytes: int = 256 * 1024
    stdout_limit_bytes: int = 1024 * 1024
    stderr_limit_bytes: int = 1024 * 1024

    def __post_init__(self) -> None:
        validate_positive_number(self.timeout_s, "timeout_s")
        for name in (
            "ready_timeout_s", "save_timeout_s", "exit_timeout_s",
            "terminate_grace_s", "artifact_read_timeout_s", "poll_interval_s",
            "artifact_poll_interval_s",
        ):
            value = float(getattr(self, name))
            if not (value >= 0.0) or value == float("inf"):
                raise CliValidationError(
                    f"{name}: ожидается конечное неотрицательное число")
        if self.run_timeout_s is not None:
            validate_positive_number(self.run_timeout_s, "run_timeout_s")
        for name in ("max_artifact_bytes", "max_macro_file_bytes",
                     "stdout_limit_bytes", "stderr_limit_bytes"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or (
                    value <= 0):
                raise CliValidationError(
                    f"{name}: ожидается положительное целое")


@dataclass(frozen=True)
class HeadlessConfig:
    """Настройки исполнителя, журнала, рабочей копии и процесса."""

    mmain_path: Optional[str] = None
    artifacts_dir: Optional[str] = None
    txn_root: Optional[str] = None
    journal_root: Optional[str] = None
    workspace_policy: WorkspacePolicy = field(default_factory=WorkspacePolicy)
    limits: ExecutionLimits = field(default_factory=ExecutionLimits)
    env: Optional[Mapping[str, str]] = None
    owner_kind: str = "cli"
    build: str = ""
    keep_staged: bool = False
    overwrite: bool = False
    mutex_backend: Optional[MutexBackend] = None
    wait_timeout_ms: int = 0
    profile_owner_file: Optional[str] = None
    profile_state_file: Optional[str] = None
    platform: Optional[str] = None
    kernel32: Optional[Kernel32Api] = None
    process_factory: Optional[ProcessFactory] = None
    run_callable: Optional[RunCallable] = None
    identity_provider: Optional[
        Callable[[int], Optional[Tuple[Optional[float], str]]]
    ] = None
    process_lister: Optional[Callable[[], Sequence[int]]] = None
    group_kill: Optional[Callable[[int, int], None]] = None
    group_alive: Optional[Callable[[int], bool]] = None
    clock: Clock = time.monotonic
    wall_clock: Clock = time.time
    time_ns: Callable[[], int] = time.time_ns
    sleep: Callable[[float], None] = time.sleep
    opid_factory: Optional[Callable[[], str]] = None
    token_factory: Optional[Callable[[], str]] = None

    def effective_policy(self) -> WorkspacePolicy:
        policy = self.workspace_policy
        changes: Dict[str, Any] = {}
        if self.txn_root:
            changes["txn_root"] = self.txn_root
        if self.artifacts_dir:
            changes["artifacts_root"] = self.artifacts_dir
        return replace(policy, **changes) if changes else policy

    def journal_directory(self) -> str:
        return (
            self.journal_root
            or self.txn_root
            or self.workspace_policy.txn_root
            or default_transaction_root()
        )


@dataclass(frozen=True)
class ConvertProjectRequest:
    """Преобразование `.prt`/`.xprt` через `/saveas` на копии и публикацию."""

    source_path: str
    target_path: str
    request_id: str = ""
    opid: str = ""
    timeout_s: Optional[float] = None
    publish: bool = True
    overwrite: bool = False
    keep_staged: bool = False
    env: Optional[Mapping[str, str]] = None
    cancel: Optional[Any] = None
    expected_source_sha256: str = ""


@dataclass(frozen=True)
class SaveAsRequest:
    """Низкоуровневое `/saveas` на копии с независимой проверкой."""

    source_path: str
    output_path: str
    request_id: str = ""
    opid: str = ""
    timeout_s: Optional[float] = None
    publish: bool = True
    overwrite: bool = False
    keep_staged: bool = False
    env: Optional[Mapping[str, str]] = None
    cancel: Optional[Any] = None
    expected_source_sha256: str = ""


@dataclass(frozen=True)
class RunMacroRequest:
    """Запуск типизированного макроса или произвольного экспертного."""

    source_path: str
    macro_text: str = ""
    macro_path: str = ""
    typed: Optional[TypedMacroRequest] = None
    marker_path: str = ""
    output_path: str = ""
    marker_token: str = ""
    expected_sha256: str = ""
    request_id: str = ""
    opid: str = ""
    timeout_s: Optional[float] = None
    publish: bool = False
    overwrite: bool = False
    keep_staged: bool = False
    env: Optional[Mapping[str, str]] = None
    cancel: Optional[Any] = None
    validator: Optional[OutputValidator] = None


@dataclass(frozen=True)
class RunProjectRequest:
    """Запуск проекта до заданного времени с проверкой сохранённых выходов."""

    source_path: str
    end_time: Optional[float] = None
    output_paths: Tuple[str, ...] = ()
    expected_text: Optional[str] = None
    expected_lines: Optional[Tuple[str, ...]] = None
    request_id: str = ""
    opid: str = ""
    timeout_s: Optional[float] = None
    keep_staged: bool = False
    env: Optional[Mapping[str, str]] = None
    cancel: Optional[Any] = None
    validator: Optional[OutputValidator] = None
    expected_source_sha256: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "output_paths",
            tuple(str(item) for item in self.output_paths))
        if self.expected_lines is not None:
            object.__setattr__(
                self, "expected_lines",
                tuple(str(item) for item in self.expected_lines))


@dataclass(frozen=True)
class ExportSignalDbRequest:
    """Заготовка экспорта базы сигналов типизированным макросом."""

    source_path: str
    output_path: str
    pack_member_index: Optional[int] = None
    request_id: str = ""
    opid: str = ""
    timeout_s: Optional[float] = None
    publish: bool = True
    overwrite: bool = False
    keep_staged: bool = False
    env: Optional[Mapping[str, str]] = None
    cancel: Optional[Any] = None
    expected_source_sha256: str = ""


Request = Union[
    ConvertProjectRequest, SaveAsRequest, RunMacroRequest, RunProjectRequest,
    ExportSignalDbRequest]


@dataclass
class _ExecState:
    opid: str
    request_id: str
    method: str
    context: str
    build: str
    revision_before: str
    mono_started: float
    workspace: Optional[OperationWorkspace] = None
    staged: Optional[StagedTree] = None
    outcome: Optional[ProcessOutcome] = None
    process_cleanup_status: Optional[CleanupStatus] = None
    process_cleanup_error: str = ""
    keep_staged: bool = False
    workspace_cleanup_status: CleanupStatus = CleanupStatus.NOT_REQUIRED
    workspace_cleanup_error: str = ""
    workspace_cleanup_done: bool = False
    workspace_cleanup_seconds: float = 0.0
    prepare_seconds: float = 0.0
    extra_warnings: List[str] = field(default_factory=list)
    extra_errors: List[str] = field(default_factory=list)
    published: bool = False
    publication_attempted: bool = False
    publish_requested: bool = False
    revision_after: str = ""


def _fingerprint_value(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        result: Dict[str, Any] = {}
        for item in dataclass_fields(value):
            if item.name in ("opid", "request_id", "cancel", "validator"):
                continue
            result[item.name] = _fingerprint_value(getattr(value, item.name))
        return result
    if isinstance(value, Mapping):
        return {
            str(key): _fingerprint_value(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, (list, tuple)):
        return [_fingerprint_value(item) for item in value]
    if isinstance(value, (bytes, bytearray)):
        return {"bytes_sha256": hashlib.sha256(bytes(value)).hexdigest()}
    if isinstance(value, str) and len(value) > 512:
        return {"text_sha256": hashlib.sha256(
            value.encode("utf-8", "replace")).hexdigest()}
    if callable(value):
        return "<callable>"
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def _request_fingerprint(request: Request) -> str:
    payload = _fingerprint_value(request)
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _result_from_record(record: JournalRecord) -> OperationResult:
    """Собрать результат повтора из сохранённого публичного манифеста."""
    manifest = record.manifest
    artifacts: List[ArtifactRecord] = []
    for item in record.artifacts:
        if not isinstance(item, dict):
            continue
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
    expected: List[ArtifactRecord] = []
    for item in record.expected_artifacts:
        if not isinstance(item, dict):
            continue
        expected.append(ArtifactRecord(
            path=str(item.get("path", "")),
            role=str(item.get("role", "")),
            size=int(item.get("size", 0) or 0),
            sha256=str(item.get("sha256", "")),
            fresh=bool(item.get("fresh", False)),
            mtime_ns=(
                int(item["mtime_ns"])
                if item.get("mtime_ns") is not None else None),
        ))

    def enum_value(enum_cls: Any, raw: Any, default: Any) -> Any:
        try:
            return enum_cls(str(raw)) if raw else default
        except ValueError:
            return default

    timings_raw = manifest.get("timings") if isinstance(
        manifest, Mapping) else {}
    timings_dict = timings_raw if isinstance(timings_raw, Mapping) else {}
    timings = PhaseTimings(
        prepare_s=float(timings_dict.get("prepare_s", 0.0) or 0.0),
        ready_s=float(timings_dict.get("ready_s", 0.0) or 0.0),
        run_s=float(timings_dict.get("run_s", 0.0) or 0.0),
        save_s=float(timings_dict.get("save_s", 0.0) or 0.0),
        exit_s=float(timings_dict.get("exit_s", 0.0) or 0.0),
        cleanup_s=float(timings_dict.get("cleanup_s", 0.0) or 0.0),
        total_s=float(timings_dict.get("total_s", 0.0) or 0.0),
    )
    warnings = list(record.warnings)
    warnings.append(
        "повтор request_id: возвращён результат предыдущей операции "
        f"{record.opid}")
    return OperationResult(
        opid=record.opid,
        request_id=record.request_id,
        revision_before=record.revision_before,
        revision_after=record.revision_after,
        method=record.method,
        context=record.context,
        build=record.build,
        process_status=enum_value(
            ProcessStatus, record.process_status, ProcessStatus.NOT_STARTED),
        effect_status=enum_value(
            EffectStatus, record.effect_status, EffectStatus.UNVERIFIED),
        publication_status=enum_value(
            PublicationStatus, record.publication_status,
            PublicationStatus.NOT_REQUESTED),
        cleanup_status=enum_value(
            CleanupStatus, record.cleanup_status, CleanupStatus.NOT_REQUIRED),
        pid=record.pid,
        returncode=record.returncode,
        timings=timings,
        expected_artifacts=tuple(expected),
        artifacts=tuple(artifacts),
        confirmed_actions=record.confirmed_actions,
        error=record.error,
        warnings=tuple(warnings),
    )


def _request_common(
    request: Request,
) -> Tuple[
    str, str, str, Optional[float], bool, Optional[Mapping[str, str]],
    Optional[Any],
]:
    if isinstance(request, ConvertProjectRequest):
        return (
            request.source_path, request.opid, request.request_id,
            request.timeout_s, request.keep_staged, request.env,
            request.cancel)
    if isinstance(request, SaveAsRequest):
        return (
            request.source_path, request.opid, request.request_id,
            request.timeout_s, request.keep_staged, request.env,
            request.cancel)
    if isinstance(request, RunMacroRequest):
        return (
            request.source_path, request.opid, request.request_id,
            request.timeout_s, request.keep_staged, request.env,
            request.cancel)
    if isinstance(request, RunProjectRequest):
        return (
            request.source_path, request.opid, request.request_id,
            request.timeout_s, request.keep_staged, request.env,
            request.cancel)
    if isinstance(request, ExportSignalDbRequest):
        return (
            request.source_path, request.opid, request.request_id,
            request.timeout_s, request.keep_staged, request.env,
            request.cancel)
    raise CliValidationError(
        f"неизвестный тип запроса исполнителя: {type(request).__name__}")


def _request_publish(request: Request) -> bool:
    if isinstance(request, (ConvertProjectRequest, SaveAsRequest,
                            ExportSignalDbRequest)):
        return bool(request.publish)
    if isinstance(request, RunMacroRequest):
        return bool(request.publish)
    return False


def _method_name(request: Request) -> str:
    if isinstance(request, ConvertProjectRequest):
        return "convert_project"
    if isinstance(request, SaveAsRequest):
        return "save_as"
    if isinstance(request, RunMacroRequest):
        return "run_macro"
    if isinstance(request, RunProjectRequest):
        return "run_project_file"
    return "export_signal_db"


def _request_expected_names(request: Request) -> Tuple[str, str]:
    source = ""
    target = ""
    if isinstance(request, (ConvertProjectRequest,)):
        source, target = request.source_path, request.target_path
    elif isinstance(request, SaveAsRequest):
        source, target = request.source_path, request.output_path
    elif isinstance(request, RunMacroRequest):
        source = request.source_path
        if request.output_path:
            target = request.output_path
        elif request.typed is not None:
            target = request.typed.output_path
    elif isinstance(request, RunProjectRequest):
        source = request.source_path
        if request.output_paths:
            target = request.output_paths[0]
    elif isinstance(request, ExportSignalDbRequest):
        source, target = request.source_path, request.output_path
    return source, target


def _request_expected_artifacts(request: Request) -> Tuple[ArtifactRecord, ...]:
    records: List[ArtifactRecord] = []
    if isinstance(request, ConvertProjectRequest):
        records.append(ArtifactRecord(
            path=request.target_path, role="converted_output"))
    elif isinstance(request, SaveAsRequest):
        records.append(ArtifactRecord(
            path=request.output_path, role="save_as_output"))
    elif isinstance(request, ExportSignalDbRequest):
        records.append(ArtifactRecord(
            path=request.output_path, role="signal_db_xml"))
    elif isinstance(request, RunMacroRequest):
        if request.typed is not None:
            if request.typed.output_path:
                records.append(ArtifactRecord(
                    path=request.typed.output_path, role="macro_output"))
            records.append(ArtifactRecord(
                path=request.typed.marker_path, role="marker"))
        elif request.marker_path:
            records.append(ArtifactRecord(
                path=request.marker_path, role="marker"))
        if request.output_path:
            records.append(ArtifactRecord(
                path=request.output_path, role="macro_output"))
    elif isinstance(request, RunProjectRequest):
        for path in request.output_paths:
            records.append(ArtifactRecord(path=path, role="run_output"))
    return tuple(records)


def _request_macro_digest(
    request: Request,
) -> Tuple[str, int]:
    if not isinstance(request, RunMacroRequest):
        return "", 0
    if request.macro_text:
        data = request.macro_text.encode("utf-8", errors="replace")
        return hashlib.sha256(data).hexdigest(), len(data)
    if request.macro_path:
        try:
            with open(request.macro_path, "rb") as handle:
                raw = handle.read(1024 * 1024)
        except OSError:
            return "", 0
        return hashlib.sha256(raw).hexdigest(), len(raw)
    return "", 0


def _safe_relative(path: str, label: str) -> str:
    if not path or "\x00" in path:
        raise CliValidationError(f"{label}: пустой или недопустимый путь")
    if is_network_path(path):
        raise PathPolicyError(f"{label}: сетевой путь запрещён")
    if is_absolute_path(path) or path.startswith(('/', "\\")):
        raise PathPolicyError(
            f"{label}: абсолютный путь недопустим в изолированном задании")
    normalized = path.replace("\\", "/").strip("/")
    parts = [part for part in normalized.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        raise PathPolicyError(
            f"{label}: относительный путь выходит за каталог")
    return "/".join(parts)


def _write_bytes_private(path: str, data: bytes) -> None:
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    tmp_path = os.path.join(
        directory,
        f".{os.path.basename(path)}.{os.getpid()}.{secrets.token_hex(4)}.tmp",
    )
    try:
        with open(tmp_path, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise


class HeadlessExecutor:
    """Единственный headless-исполнитель операций SimInTech."""

    def __init__(self, config: Optional[HeadlessConfig] = None) -> None:
        self.config = config if config is not None else HeadlessConfig()
        self.policy = self.config.effective_policy()
        self.journal = OperationJournal(
            self.config.journal_directory(),
            clock=self.config.wall_clock,
        )
        self.runner = ProcessRunner(
            platform=self.config.platform,
            kernel32=self.config.kernel32,
            process_factory=self.config.process_factory,
            clock=self.config.clock,
            sleep=self.config.sleep,
            identity_provider=self.config.identity_provider,
            group_kill=self.config.group_kill,
            group_alive=self.config.group_alive,
        )

    # ── Публичные методы ──────────────────────────────────────────

    def _check_duplicate_request(
        self, intent: OperationIntent
    ) -> Optional[OperationResult]:
        if not intent.request_id:
            return None
        found = self.journal.find_request(intent.request_id)
        if found is None:
            return None
        previous, record = found
        if previous.request_fingerprint != intent.request_fingerprint:
            raise CliValidationError(
                "request_id уже использован с другими параметрами "
                f"(операция {previous.opid}); измените request_id")
        if record is None:
            raise ReconciliationRequiredError(
                "операция с этим request_id уже начата и не завершена: "
                "нужна сверка журнала",
                opid=previous.opid,
                reason="повтор request_id без итога предыдущей операции")
        if record.blocks_new_writes:
            raise ReconciliationRequiredError(
                "предыдущая операция с этим request_id заблокировала новые "
                "записи до сверки журнала",
                opid=previous.opid,
                reason=record.error or "статус предыдущей операции")
        return _result_from_record(record)

    def run(self, request: Request) -> OperationResult:
        """Выполнить запрос под арендой профиля и журналом."""
        if not isinstance(request, (
                ConvertProjectRequest, SaveAsRequest, RunMacroRequest,
                RunProjectRequest, ExportSignalDbRequest)):
            raise CliValidationError(
                f"неизвестный тип запроса: {type(request).__name__}")
        source, requested_opid, request_id, timeout_s, keep_staged, env, \
            cancel = _request_common(request)
        del env, cancel
        opid = self._resolve_opid(requested_opid)
        method = _method_name(request)
        source_name = os.path.basename(source) if source else ""
        _, target_name = _request_expected_names(request)
        revision_before = self._pre_revision(source)
        macro_sha, macro_bytes = _request_macro_digest(request)
        request_fingerprint = _request_fingerprint(request)
        context_name = f"{method}:{source_name}" if source_name else method
        intent = OperationIntent(
            opid=opid,
            request_id=request_id,
            method=method,
            context=context_name,
            revision_before=revision_before,
            build=self.config.build,
            started_at=float(self.config.wall_clock()),
            owner_pid=os.getpid(),
            workspace_id=opid,
            source_name=source_name,
            target_name=os.path.basename(target_name) if target_name else "",
            modifying=True,
            macro_sha256=macro_sha,
            macro_bytes=macro_bytes,
            request_fingerprint=request_fingerprint,
            expected_artifacts=_request_expected_artifacts(request),
            parameters=self._intent_parameters(request),
        )
        replay = self._check_duplicate_request(intent)
        if replay is not None:
            return replay
        state = _ExecState(
            opid=opid,
            request_id=request_id,
            method=method,
            context=context_name,
            build=self.config.build,
            revision_before=revision_before,
            mono_started=float(self.config.clock()),
            keep_staged=bool(keep_staged or self.config.keep_staged),
            publish_requested=_request_publish(request),
        )
        lease = ProfileLease(
            owner_kind=self.config.owner_kind,
            opid=opid,
            backend=self.config.mutex_backend,
            wait_timeout_ms=self.config.wait_timeout_ms,
            owner_file=self.config.profile_owner_file,
            state_file=self.config.profile_state_file,
        )
        self.journal.begin(intent)
        result: Optional[OperationResult] = None
        pending: Optional[BaseException] = None
        lease_acquired = False
        try:
            try:
                check_profile_context(
                    owner_file=self.config.profile_owner_file,
                    state_file=self.config.profile_state_file,
                )
                lease.acquire()
                lease_acquired = True
                for warning in lease.warnings:
                    if warning not in state.extra_warnings:
                        state.extra_warnings.append(warning)
                check_profile_processes(
                    process_lister=self.config.process_lister,
                    platform=self._effective_platform(),
                )
                result = self._dispatch(request, state, timeout_s)
            except ProfileBusyError:
                raise
            except OwnershipUnknownError:
                raise
            except ReconciliationRequiredError:
                raise
            except HeadlessError as exc:
                result = self._failure_result(state, str(exc))
            except BaseException as exc:
                pending = exc
                result = self._failure_result(
                    state, f"{type(exc).__name__}: {exc}")
                raise
        except BaseException as exc:
            if pending is None:
                pending = exc
                if result is None:
                    if isinstance(exc, ProfileBusyError):
                        result = self._failure_result(state, str(exc))
                    elif not isinstance(exc, ReconciliationRequiredError):
                        result = self._failure_result(
                            state, f"{type(exc).__name__}: {exc}")
        finally:
            if result is not None and not isinstance(
                    pending, ReconciliationRequiredError):
                try:
                    result = self._apply_final_cleanup(state, result)
                except Exception as exc:                       # noqa: BLE001
                    result = replace(
                        result,
                        cleanup_status=CleanupStatus.INCOMPLETE,
                        warnings=tuple(result.warnings) + (
                            "сбой финализации очистки: "
                            f"{type(exc).__name__}: {exc}",),
                    )
                if lease_acquired:
                    try:
                        result = self._release_lease(lease, result)
                    except Exception as exc:                   # noqa: BLE001
                        publication = result.publication_status
                        if publication is PublicationStatus.PUBLISHED:
                            publication = (
                                PublicationStatus.PUBLISHED_CLEANUP_FAILED)
                        result = replace(
                            result,
                            cleanup_status=CleanupStatus.UNKNOWN,
                            publication_status=publication,
                            warnings=tuple(result.warnings) + (
                                "сбой освобождения аренды профиля: "
                                f"{type(exc).__name__}: {exc}",),
                        )
                try:
                    self.journal.finish(result, intent=intent)
                except JournalError:
                    if pending is None:
                        raise
        if pending is not None:
            raise pending
        if result is None:
            raise JournalError(
                "исполнитель не сформировал результат операции")
        return result

    def convert_project(
        self,
        source_path: str,
        target_path: str,
        *,
        request_id: str = "",
        opid: str = "",
        timeout_s: Optional[float] = None,
        publish: bool = True,
        overwrite: Optional[bool] = None,
        keep_staged: Optional[bool] = None,
        env: Optional[Mapping[str, str]] = None,
        cancel: Optional[Any] = None,
        expected_source_sha256: str = "",
    ) -> OperationResult:
        return self.run(ConvertProjectRequest(
            source_path=source_path,
            target_path=target_path,
            request_id=request_id,
            opid=opid,
            timeout_s=timeout_s,
            publish=publish,
            overwrite=(self.config.overwrite if overwrite is None
                       else overwrite),
            keep_staged=(self.config.keep_staged if keep_staged is None
                         else keep_staged),
            env=env,
            cancel=cancel,
            expected_source_sha256=expected_source_sha256,
        ))

    def save_as(
        self,
        source_path: str,
        output_path: str,
        *,
        request_id: str = "",
        opid: str = "",
        timeout_s: Optional[float] = None,
        publish: bool = True,
        overwrite: Optional[bool] = None,
        keep_staged: Optional[bool] = None,
        env: Optional[Mapping[str, str]] = None,
        cancel: Optional[Any] = None,
    ) -> OperationResult:
        return self.run(SaveAsRequest(
            source_path=source_path,
            output_path=output_path,
            request_id=request_id,
            opid=opid,
            timeout_s=timeout_s,
            publish=publish,
            overwrite=(self.config.overwrite if overwrite is None
                       else overwrite),
            keep_staged=(self.config.keep_staged if keep_staged is None
                         else keep_staged),
            env=env,
            cancel=cancel,
        ))

    def run_macro(
        self,
        source_path: str,
        macro_text: Optional[str] = None,
        *,
        macro_path: str = "",
        typed: Optional[TypedMacroRequest] = None,
        marker_path: str = "",
        output_path: str = "",
        marker_token: str = "",
        expected_sha256: str = "",
        request_id: str = "",
        opid: str = "",
        timeout_s: Optional[float] = None,
        publish: bool = False,
        overwrite: Optional[bool] = None,
        keep_staged: Optional[bool] = None,
        env: Optional[Mapping[str, str]] = None,
        cancel: Optional[Any] = None,
        validator: Optional[OutputValidator] = None,
    ) -> OperationResult:
        return self.run(RunMacroRequest(
            source_path=source_path,
            macro_text=macro_text or "",
            macro_path=macro_path,
            typed=typed,
            marker_path=marker_path,
            output_path=output_path,
            marker_token=marker_token,
            expected_sha256=expected_sha256,
            request_id=request_id,
            opid=opid,
            timeout_s=timeout_s,
            publish=publish,
            overwrite=(self.config.overwrite if overwrite is None
                       else overwrite),
            keep_staged=(self.config.keep_staged if keep_staged is None
                         else keep_staged),
            env=env,
            cancel=cancel,
            validator=validator,
        ))

    def run_project_file(
        self,
        source_path: str,
        end_time: Optional[float] = None,
        *,
        output_paths: Sequence[str] = (),
        expected_text: Optional[str] = None,
        expected_lines: Optional[Sequence[str]] = None,
        request_id: str = "",
        opid: str = "",
        timeout_s: Optional[float] = None,
        keep_staged: Optional[bool] = None,
        env: Optional[Mapping[str, str]] = None,
        cancel: Optional[Any] = None,
        validator: Optional[OutputValidator] = None,
        expected_source_sha256: str = "",
    ) -> OperationResult:
        return self.run(RunProjectRequest(
            source_path=source_path,
            end_time=end_time,
            output_paths=tuple(output_paths),
            expected_text=expected_text,
            expected_lines=(
                tuple(expected_lines)
                if expected_lines is not None else None),
            request_id=request_id,
            opid=opid,
            timeout_s=timeout_s,
            keep_staged=(self.config.keep_staged if keep_staged is None
                         else keep_staged),
            env=env,
            cancel=cancel,
            validator=validator,
            expected_source_sha256=expected_source_sha256,
        ))

    def stage_project_copy(
        self,
        source_path: str,
        *,
        opid: str = "",
        require_isolation: bool = True,
    ) -> StagedTree:
        """Создать рабочую копию без запуска процесса (публичный метод)."""
        chosen_opid = self._resolve_opid(opid)
        workspace = OperationWorkspace.create(
            chosen_opid,
            policy=self.policy,
            token_factory=self.config.token_factory,
            source_paths=(source_path,),
        )
        try:
            return workspace.stage(
                source_path, require_isolation=require_isolation)
        except BaseException:
            try:
                workspace.cleanup()
            except CleanupError:
                pass
            raise

    def cleanup_staged(self, staged: StagedTree) -> None:
        """Удалить только собственный каталог ранее созданной копии."""
        cleanup_staged(staged)

    # ── Внутренние помощники ──────────────────────────────────────

    def _effective_platform(self) -> str:
        if self.config.platform is not None:
            return self.config.platform
        return "win32" if self.config.kernel32 is not None else sys.platform

    def _resolve_opid(self, requested: str) -> str:
        if requested:
            return validate_opid(requested)
        if self.config.opid_factory is not None:
            generated = self.config.opid_factory()
            return validate_opid(generated)
        return generate_opid(clock=self.config.wall_clock)

    def _pre_revision(self, source_path: str) -> str:
        if not source_path:
            return ""
        try:
            fp = compute_fingerprint(source_path)
        except (HeadlessError, OSError):
            return ""
        return fp.sha256

    def _intent_parameters(self, request: Request) -> Dict[str, str]:
        params: Dict[str, str] = {}
        if isinstance(request, ConvertProjectRequest):
            params["target"] = os.path.basename(request.target_path)
            params["publish"] = "1" if request.publish else "0"
        elif isinstance(request, SaveAsRequest):
            params["output"] = os.path.basename(request.output_path)
            params["publish"] = "1" if request.publish else "0"
        elif isinstance(request, RunMacroRequest):
            params["mode"] = "typed" if request.typed is not None else "expert"
            if request.typed is not None:
                params["kind"] = request.typed.kind
            params["publish"] = "1" if request.publish else "0"
        elif isinstance(request, RunProjectRequest):
            if request.end_time is not None:
                params["end_time"] = str(request.end_time)
            params["outputs"] = str(len(request.output_paths))
        elif isinstance(request, ExportSignalDbRequest):
            params["output"] = os.path.basename(request.output_path)
            if request.pack_member_index is not None:
                params["pack_member_index"] = str(
                    request.pack_member_index)
        return params

    def _dispatch(
        self,
        request: Request,
        state: _ExecState,
        timeout_s: Optional[float],
    ) -> OperationResult:
        if isinstance(request, ConvertProjectRequest):
            return self._run_save_as(
                state, request.source_path, request.target_path,
                timeout_s=timeout_s,
                publish=request.publish,
                overwrite=request.overwrite or self.config.overwrite,
                env=request.env,
                cancel=request.cancel,
                expected_source_sha256=request.expected_source_sha256,
                method="convert_project",
                role="converted_output")
        if isinstance(request, SaveAsRequest):
            return self._run_save_as(
                state, request.source_path, request.output_path,
                timeout_s=timeout_s,
                publish=request.publish,
                overwrite=request.overwrite or self.config.overwrite,
                env=request.env,
                cancel=request.cancel,
                expected_source_sha256=request.expected_source_sha256,
                method="save_as",
                role="save_as_output")
        if isinstance(request, RunMacroRequest):
            return self._run_macro(
                state, request, timeout_s=timeout_s)
        if isinstance(request, RunProjectRequest):
            return self._run_project(
                state, request, timeout_s=timeout_s)
        if isinstance(request, ExportSignalDbRequest):
            typed = TypedMacroRequest(
                kind="db_export",
                project_path=request.source_path,
                output_path=request.output_path,
                marker_path="",
                pack_member_index=request.pack_member_index,
            )
            wrapped = RunMacroRequest(
                source_path=request.source_path,
                typed=typed,
                output_path=request.output_path,
                request_id=request.request_id,
                opid=state.opid,
                timeout_s=timeout_s,
                publish=request.publish,
                overwrite=request.overwrite or self.config.overwrite,
                keep_staged=request.keep_staged,
                env=request.env,
                cancel=request.cancel,
            )
            return self._run_macro(state, wrapped, timeout_s=timeout_s)
        raise CliValidationError("неизвестный запрос исполнителя")

    def _resolve_mmain(self) -> str:
        if self.config.mmain_path:
            return validate_path_arg(
                self.config.mmain_path, "mmain_path")
        return find_mmain(env=self.config.env)

    def _timeout_for(self, timeout_s: Optional[float]) -> float:
        limit = float(self.config.limits.timeout_s)
        if timeout_s is None:
            return limit
        requested = validate_positive_number(timeout_s, "timeout_s")
        return min(limit, requested)

    def _stage(
        self, state: _ExecState, source_path: str, *, keep_staged: bool = False
    ) -> StagedTree:
        workspace = OperationWorkspace.create(
            state.opid,
            policy=self.policy,
            token_factory=self.config.token_factory,
            source_paths=(source_path,),
        )
        state.workspace = workspace
        state.keep_staged = state.keep_staged or keep_staged
        staged = workspace.stage(source_path)
        state.staged = staged
        state.revision_before = staged.main_fingerprint.sha256
        return staged

    def _check_source(
        self,
        state: _ExecState,
        *,
        expected_source_sha256: str = "",
    ) -> None:
        if state.workspace is None or state.staged is None:
            raise WorkspaceError("рабочая копия не создана")
        state.workspace.assert_source_unchanged(state.staged)
        if expected_source_sha256:
            current = state.staged.main_fingerprint.sha256
            if current != expected_source_sha256.lower():
                raise SourceChangedError(
                    "ревизия исходника не совпадает с ожидаемой")

    def _audit_staged_project(self, state: _ExecState) -> None:
        if state.workspace is None or state.staged is None:
            return
        findings = state.workspace.audit_project_outputs(state.staged)
        if findings:
            first = findings[0]
            raise PathPolicyError(
                f"до запуска найден недопустимый путь ({first.kind}): "
                f"{first.detail}")

    def _build_env(
        self,
        state: _ExecState,
        request_env: Optional[Mapping[str, str]],
    ) -> Dict[str, str]:
        base = dict(
            self.config.env if self.config.env is not None else os.environ)
        if request_env:
            base.update({str(k): str(v) for k, v in request_env.items()})
        if state.workspace is not None:
            out_dir = os.path.join(state.workspace.root, "out")
            os.makedirs(out_dir, exist_ok=True)
            base["SIMINTECH_OUTPUT_DIR"] = out_dir
        return base

    def _spawn(
        self,
        state: _ExecState,
        command: Sequence[str],
        *,
        cwd: str,
        env: Mapping[str, str],
        timeout_s: Optional[float],
        cancel: Optional[Any],
    ) -> ProcessOutcome:
        timeout = self._timeout_for(timeout_s)
        phase_timeouts: Dict[str, float] = {}
        if self.config.limits.run_timeout_s is not None:
            phase_timeouts["run"] = float(
                self.config.limits.run_timeout_s)
        spawn_request = SpawnRequest(
            argv=tuple(command),
            cwd=cwd,
            env=env,
            timeout_s=timeout,
            terminate_grace_s=self.config.limits.terminate_grace_s,
            stdout_limit_bytes=self.config.limits.stdout_limit_bytes,
            stderr_limit_bytes=self.config.limits.stderr_limit_bytes,
            poll_interval_s=self.config.limits.poll_interval_s,
            phase_timeouts=phase_timeouts,
        )
        state.prepare_seconds = max(
            0.0, float(self.config.clock()) - state.mono_started)
        try:
            if self.config.run_callable is not None:
                outcome = self.config.run_callable(spawn_request)
                if not isinstance(outcome, ProcessOutcome):
                    raise CliValidationError(
                        "run_callable должен вернуть ProcessOutcome")
            else:
                outcome = self.runner.run(spawn_request, cancel=cancel)
        except BaseException as exc:
            info = cleanup_failure_info(exc)
            if info is not None:
                state.process_cleanup_status, state.process_cleanup_error = (
                    info)
            raise
        state.outcome = outcome
        return outcome

    def _prepare_target(
        self,
        target_path: str,
        source_path: str,
        *,
        overwrite: bool,
        label: str,
    ) -> Optional[Fingerprint]:
        if not target_path:
            raise CliValidationError(f"{label}: пустой путь")
        if is_network_path(target_path):
            raise PathPolicyError(f"{label}: сетевой путь запрещён")
        source_abs = self.policy.validate_read_path(
            source_path, "source_path")
        validated = self.policy.validate_target_path(
            target_path,
            forbidden_roots=(os.path.dirname(source_abs),),
            label=label,
        )
        if os.path.exists(source_abs) and os.path.exists(validated):
            from .workspace import same_file
            if same_file(source_abs, validated):
                raise PublicationConflictError(
                    f"{label}: цель совпадает с исходником")
        snapshot = fingerprint_optional(validated)
        if snapshot is not None:
            if not overwrite:
                raise PublicationConflictError(
                    f"{label}: целевой файл уже существует: перезапись "
                    f"не запрошена")
            if not os.path.isfile(validated):
                raise PublicationConflictError(
                    f"{label}: цель не является файлом")
        return snapshot

    def _recheck_target(
        self, target_path: str, snapshot: Optional[Fingerprint]
    ) -> None:
        current = fingerprint_optional(target_path)
        if snapshot is None:
            if current is not None:
                raise PublicationConflictError(
                    "целевой файл создан конкурентно во время операции")
            return
        if current is None:
            raise PublicationConflictError(
                "целевой файл исчез во время операции")
        if not current.content_matches(snapshot) or (
                current.size != snapshot.size):
            raise PublicationConflictError(
                "целевой файл изменён конкурентно во время операции")

    def _publish(
        self,
        state: _ExecState,
        source_path: str,
        target_path: str,
        snapshot: Optional[Fingerprint],
        *,
        overwrite: bool,
        original_source: str,
        expected_size: Optional[int] = None,
        expected_sha256: str = "",
    ) -> Tuple[PublicationStatus, str, Dict[str, Any]]:
        state.publication_attempted = True
        if state.outcome is not None and not state.outcome.cleanup_confirmed:
            state.keep_staged = True
            return (
                PublicationStatus.NOT_PUBLISHED,
                "очистка процесса не подтверждена: публикация отменена, "
                "рабочая копия сохранена для сверки",
                {"error": "cleanup_unconfirmed"},
            )
        try:
            self._recheck_target(target_path, snapshot)
            source_abs = self.policy.validate_read_path(
                original_source, "source_path")
            published = publish_file(
                source_path,
                target_path,
                expected_target=snapshot,
                overwrite=overwrite or snapshot is not None,
                forbidden_roots=(os.path.dirname(source_abs),),
                allowed_roots=self.policy.allowed_roots,
                expected_size=expected_size,
                expected_sha256=expected_sha256,
            )
        except (PublicationError, PathPolicyError, HeadlessError) as exc:
            return (
                PublicationStatus.FAILED,
                str(exc),
                {"error": str(exc)},
            )
        except OSError as exc:
            return (
                PublicationStatus.FAILED,
                f"публикация не выполнена: {type(exc).__name__}",
                {"error": f"{type(exc).__name__}: {exc}"},
            )
        state.published = True
        return (
            PublicationStatus.PUBLISHED,
            "",
            {
                "path": published.path,
                "sha256": published.fingerprint.sha256,
                "size": published.fingerprint.size,
                "mtime_ns": published.fingerprint.mtime_ns,
            },
        )

    def _artifacts_root(self) -> str:
        return (
            self.config.artifacts_dir
            or self.policy.artifacts_root
            or default_artifacts_dir()
        )

    def _archive_artifact(
        self,
        state: _ExecState,
        source_path: str,
        relative_name: str,
        *,
        expected_size: Optional[int] = None,
        expected_sha256: str = "",
    ) -> Optional[Fingerprint]:
        if state.outcome is not None and not state.outcome.cleanup_confirmed:
            state.keep_staged = True
            state.extra_warnings.append(
                "артефакт не сохранён в архив: очистка процесса не "
                "подтверждена; рабочая копия сохранена для сверки")
            return None
        try:
            safe = _safe_relative(relative_name, "artifact_name")
            target = os.path.join(
                self._artifacts_root(), state.opid, *safe.split("/"))
            published = publish_file(
                source_path, target, overwrite=True,
                expected_size=expected_size,
                expected_sha256=expected_sha256)
            return published.fingerprint
        except (HeadlessError, OSError) as exc:
            state.keep_staged = True
            state.extra_warnings.append(
                f"артефакт не сохранён в архив: {type(exc).__name__}; "
                "рабочая копия сохранена для восстановления")
            return None

    def _process_status(self, outcome: ProcessOutcome) -> ProcessStatus:
        if outcome.timed_out:
            return ProcessStatus.TIMED_OUT
        if outcome.cancelled:
            return ProcessStatus.CANCELLED
        if outcome.returncode is None:
            return ProcessStatus.FAILED
        info = classify_exit_code(outcome.returncode)
        if info.crash:
            return ProcessStatus.CRASHED
        if info.ok:
            return ProcessStatus.COMPLETED
        return ProcessStatus.FAILED

    def _apply_final_cleanup(
        self, state: _ExecState, result: OperationResult
    ) -> OperationResult:
        if state.workspace is not None and not state.workspace_cleanup_done:
            self._cleanup_workspace(state)
        if state.outcome is not None:
            proc_status = state.outcome.cleanup_status
            proc_error = state.outcome.cleanup_error
        elif state.process_cleanup_status is not None:
            proc_status = state.process_cleanup_status
            proc_error = state.process_cleanup_error
        else:
            proc_status = CleanupStatus.NOT_REQUIRED
            proc_error = ""
        ws_status = state.workspace_cleanup_status
        ws_error = state.workspace_cleanup_error
        statuses = (proc_status, ws_status)
        if CleanupStatus.UNKNOWN in statuses:
            overall = CleanupStatus.UNKNOWN
        elif CleanupStatus.INCOMPLETE in statuses:
            overall = CleanupStatus.INCOMPLETE
        elif CleanupStatus.CONFIRMED in statuses:
            overall = CleanupStatus.CONFIRMED
        else:
            overall = CleanupStatus.NOT_REQUIRED
        warnings = list(result.warnings)
        error = result.error
        if CleanupStatus.INCOMPLETE in statuses or (
                CleanupStatus.UNKNOWN in statuses):
            cleanup_error = "; ".join(
                item for item in (proc_error, ws_error) if item)
            if cleanup_error:
                warnings.append(
                    f"очистка не подтверждена: {cleanup_error}")
        publication = result.publication_status
        if (publication is PublicationStatus.PUBLISHED
                and overall not in (
                    CleanupStatus.CONFIRMED, CleanupStatus.NOT_REQUIRED)):
            publication = PublicationStatus.PUBLISHED_CLEANUP_FAILED
            warnings.append(
                "результат опубликован, но очистка не удалась: повторная "
                "запись не выполняется до сверки")
        artifacts = result.artifacts
        if artifacts:
            root_abs = (
                os.path.normcase(os.path.abspath(state.workspace.root))
                if state.workspace is not None else "")
            kept_records = []
            dropped = 0
            for item in artifacts:
                available = os.path.exists(item.path)
                in_workspace = False
                if root_abs:
                    item_abs = os.path.normcase(os.path.abspath(item.path))
                    try:
                        in_workspace = os.path.commonpath(
                            [item_abs, root_abs]) == root_abs
                    except ValueError:
                        in_workspace = False
                if not available:
                    dropped += 1
                elif (in_workspace and not state.keep_staged
                        and state.workspace_cleanup_status
                        is CleanupStatus.CONFIRMED):
                    dropped += 1
                else:
                    kept_records.append(item)
            if dropped:
                warnings.append(
                    "артефакты недоступны после очистки: "
                    f"{dropped}")
                artifacts = tuple(kept_records)
        timings = replace(
            result.timings,
            prepare_s=state.prepare_seconds,
            cleanup_s=state.workspace_cleanup_seconds,
            total_s=max(
                0.0, float(self.config.clock()) - state.mono_started),
        )
        return replace(
            result,
            cleanup_status=overall,
            publication_status=publication,
            timings=timings,
            artifacts=artifacts,
            warnings=tuple(warnings),
            error=error,
            revision_after=state.revision_after or result.revision_after,
        )

    def _cleanup_workspace(self, state: _ExecState) -> None:
        if state.workspace_cleanup_done:
            return
        started = float(self.config.clock())
        if state.workspace is None:
            state.workspace_cleanup_status = CleanupStatus.NOT_REQUIRED
            state.workspace_cleanup_done = True
            return
        if state.outcome is not None and not state.outcome.cleanup_confirmed:
            state.keep_staged = True
            state.extra_warnings.append(
                "очистка процесса не подтверждена: рабочая копия сохранена "
                "для сверки")
            state.workspace_cleanup_status = CleanupStatus.NOT_REQUIRED
            state.workspace_cleanup_done = True
            state.workspace_cleanup_seconds = max(
                0.0, float(self.config.clock()) - started)
            return
        if state.keep_staged:
            state.workspace_cleanup_status = CleanupStatus.NOT_REQUIRED
            state.workspace_cleanup_done = True
            state.workspace_cleanup_seconds = max(
                0.0, float(self.config.clock()) - started)
            return
        try:
            state.workspace.cleanup()
            state.workspace_cleanup_status = CleanupStatus.CONFIRMED
        except CleanupError as exc:
            state.workspace_cleanup_status = CleanupStatus.INCOMPLETE
            state.workspace_cleanup_error = str(exc)
        except Exception as exc:                               # noqa: BLE001
            state.workspace_cleanup_status = CleanupStatus.INCOMPLETE
            state.workspace_cleanup_error = (
                f"очистка копии: {type(exc).__name__}: {exc}")
        state.workspace_cleanup_done = True
        state.workspace_cleanup_seconds = max(
            0.0, float(self.config.clock()) - started)

    def _release_lease(
        self, lease: ProfileLease, result: OperationResult
    ) -> OperationResult:
        confirmed = result.cleanup_status in (
            CleanupStatus.CONFIRMED, CleanupStatus.NOT_REQUIRED)
        warnings = list(result.warnings)
        try:
            if confirmed:
                lease.release()
            else:
                lease.release(
                    cleanup_confirmed=False,
                    cleanup_error="очистка не подтверждена",
                )
        except CleanupError as exc:
            warnings.append(f"аренда профиля: {exc}")
            publication = result.publication_status
            if publication is PublicationStatus.PUBLISHED:
                publication = PublicationStatus.PUBLISHED_CLEANUP_FAILED
            return replace(
                result,
                cleanup_status=CleanupStatus.UNKNOWN,
                publication_status=publication,
                warnings=tuple(warnings),
            )
        return result

    def _failure_result(
        self,
        state: _ExecState,
        message: str,
        *,
        process_status: Optional[ProcessStatus] = None,
        effect_status: EffectStatus = EffectStatus.FAILED,
        publication_status: Optional[PublicationStatus] = None,
        cleanup_status: Optional[CleanupStatus] = None,
    ) -> OperationResult:
        if process_status is None:
            if state.outcome is not None:
                process_status = self._process_status(state.outcome)
            elif state.process_cleanup_status is not None:
                # Исключение после запуска: процесс мог работать, но исход
                # неизвестен; `not_started` здесь был бы неверным.
                process_status = ProcessStatus.UNKNOWN
            else:
                process_status = ProcessStatus.NOT_STARTED
        if publication_status is None:
            publication_status = (
                PublicationStatus.NOT_PUBLISHED
                if state.publish_requested
                else PublicationStatus.NOT_REQUESTED)
        now = float(self.config.clock())
        timings = PhaseTimings(
            prepare_s=max(0.0, now - state.mono_started),
            total_s=max(0.0, now - state.mono_started),
        )
        return OperationResult(
            opid=state.opid,
            request_id=state.request_id,
            revision_before=state.revision_before,
            revision_after=state.revision_after,
            method=state.method,
            context=state.context,
            build=state.build,
            process_status=process_status,
            effect_status=effect_status,
            publication_status=publication_status,
            cleanup_status=(
                cleanup_status if cleanup_status is not None
                else (state.process_cleanup_status
                      if state.process_cleanup_status is not None
                      else CleanupStatus.NOT_REQUIRED)),
            timings=timings,
            error=message,
            warnings=tuple(state.extra_warnings),
        )

    def _complete_result(
        self,
        state: _ExecState,
        *,
        process_status: ProcessStatus,
        effect_status: EffectStatus,
        publication_status: PublicationStatus,
        error: str,
        warnings: Sequence[str],
        expected_artifacts: Sequence[ArtifactRecord],
        artifacts: Sequence[ArtifactRecord],
        confirmed_actions: Sequence[str],
    ) -> OperationResult:
        outcome = state.outcome
        returncode: Optional[int] = None
        exit_info: Optional[ExitCodeInfo] = None
        pid: Optional[int] = None
        start_time: Optional[float] = None
        job_id: Optional[str] = None
        run_s = 0.0
        exit_s = 0.0
        if outcome is not None:
            returncode = outcome.returncode
            if returncode is not None:
                exit_info = classify_exit_code(returncode)
            if outcome.identity is not None:
                pid = outcome.identity.pid
                start_time = outcome.identity.created_at
                job_id = outcome.identity.job_id
            run_s = outcome.timings.run_s
            exit_s = outcome.timings.exit_s
        now = float(self.config.clock())
        timings = PhaseTimings(
            prepare_s=state.prepare_seconds,
            ready_s=0.0,
            run_s=run_s,
            save_s=0.0,
            exit_s=exit_s,
            cleanup_s=state.workspace_cleanup_seconds,
            total_s=max(0.0, now - state.mono_started),
        )
        all_warnings = list(warnings) + list(state.extra_warnings)
        if outcome is not None:
            all_warnings.extend(outcome.warnings)
        all_error = error
        if state.extra_errors:
            extra = "; ".join(state.extra_errors)
            all_error = f"{all_error}; {extra}" if all_error else extra
        cleanup_status = (
            outcome.cleanup_status if outcome is not None
            else CleanupStatus.NOT_REQUIRED)
        return OperationResult(
            opid=state.opid,
            request_id=state.request_id,
            revision_before=state.revision_before,
            revision_after=state.revision_after,
            method=state.method,
            context=state.context,
            build=state.build,
            process_status=process_status,
            effect_status=effect_status,
            publication_status=publication_status,
            cleanup_status=cleanup_status,
            pid=pid,
            start_time=start_time,
            job_id=job_id,
            returncode=returncode,
            exit_info=exit_info,
            timings=timings,
            expected_artifacts=tuple(expected_artifacts),
            artifacts=tuple(artifacts),
            confirmed_actions=tuple(confirmed_actions),
            error=all_error,
            warnings=tuple(all_warnings),
        )

    def _artifact_record(
        self,
        path: str,
        role: str,
        *,
        size: int = 0,
        sha256: str = "",
        mtime_ns: Optional[int] = None,
        fresh: bool = False,
    ) -> ArtifactRecord:
        return ArtifactRecord(
            path=path, role=role, size=size, sha256=sha256,
            fresh=fresh, mtime_ns=mtime_ns)

    # ── Convert / save_as ─────────────────────────────────────────

    def _run_save_as(
        self,
        state: _ExecState,
        source_path: str,
        target_path: str,
        *,
        timeout_s: Optional[float],
        publish: bool,
        overwrite: bool,
        env: Optional[Mapping[str, str]],
        cancel: Optional[Any],
        expected_source_sha256: str,
        method: str,
        role: str,
    ) -> OperationResult:
        suffix = os.path.splitext(target_path)[1].lower()
        if suffix not in ALLOWED_PROJECT_OUTPUT_SUFFIXES:
            raise CliValidationError(
                f"цель преобразования должна быть .prt или .xprt: {suffix}")
        mmain = self._resolve_mmain()
        source_abs = self.policy.validate_read_path(
            source_path, "source_path")
        snapshot = self._prepare_target(
            target_path, source_abs, overwrite=overwrite, label="target")
        staged = self._stage(state, source_abs)
        self._check_source(
            state, expected_source_sha256=expected_source_sha256)
        self._audit_staged_project(state)
        assert state.workspace is not None
        out_dir = os.path.join(state.workspace.root, "out")
        os.makedirs(out_dir, exist_ok=True)
        staged_output = os.path.join(out_dir, os.path.basename(target_path))
        if os.path.exists(staged_output):
            raise WorkspaceError("временное назначение уже существует")
        command = build_save_as_command(
            mmain, staged.project_path, staged_output)
        env_map = self._build_env(state, env)
        not_before_ns = int(self.config.time_ns())
        outcome = self._spawn(
            state, command,
            cwd=os.path.dirname(staged.project_path),
            env=env_map, timeout_s=timeout_s, cancel=cancel)
        process_status = self._process_status(outcome)
        source_changed = ""
        try:
            self._check_source(state)
        except SourceChangedError as exc:
            source_changed = str(exc)
        self._update_revision_after(state)
        verification = verify_result_file(
            staged_output,
            expected_kind=suffix.lstrip("."),
            not_before_ns=not_before_ns,
            max_bytes=self.config.limits.max_artifact_bytes,
            deadline_s=self.config.limits.artifact_read_timeout_s,
            clock=self.config.clock, sleep=self.config.sleep,
            poll_interval_s=self.config.limits.artifact_poll_interval_s,
        )
        warnings: List[str] = []
        error = ""
        effect = EffectStatus.UNVERIFIED
        publication = PublicationStatus.NOT_REQUESTED
        artifacts: List[ArtifactRecord] = []
        expected = [
            self._artifact_record(target_path, role),
        ]
        actions: List[str] = []
        output_path = staged_output
        if verification.ok:
            artifacts.append(self._artifact_record(
                staged_output, role, size=verification.size,
                sha256=verification.sha256,
                mtime_ns=verification.mtime_ns,
                fresh=verification.verified))
            if verification.verified:
                actions.append(f"{method}:output_verified")
        if source_changed:
            effect = (
                EffectStatus.PARTIAL if verification.ok
                and verification.verified else EffectStatus.FAILED)
            error = source_changed
            publication = (
                PublicationStatus.NOT_PUBLISHED if publish
                else PublicationStatus.NOT_REQUESTED)
        elif process_status is ProcessStatus.COMPLETED:
            if verification.ok and verification.verified:
                effect = EffectStatus.VERIFIED
            elif verification.ok:
                effect = EffectStatus.UNVERIFIED
                error = verification.error or "эффект не доказан"
            else:
                exists = os.path.exists(staged_output)
                effect = (
                    EffectStatus.FAILED if exists
                    else EffectStatus.UNVERIFIED)
                error = verification.error or "результат не создан"
        else:
            if verification.ok and verification.verified:
                effect = EffectStatus.PARTIAL
                error = f"процесс завершился без успеха: {process_status.value}"
            elif verification.ok:
                effect = EffectStatus.UNVERIFIED
                error = verification.error or (
                    f"процесс завершился без успеха: {process_status.value}")
            else:
                effect = (
                    EffectStatus.FAILED
                    if process_status in (
                        ProcessStatus.FAILED, ProcessStatus.CRASHED)
                    else EffectStatus.UNVERIFIED)
                error = verification.error or (
                    f"процесс завершился без успеха: {process_status.value}")
        if publish:
            if not source_changed and effect is EffectStatus.VERIFIED and (
                    process_status is ProcessStatus.COMPLETED):
                try:
                    self._check_source(state)
                except SourceChangedError as exc:
                    source_changed = str(exc)
                    effect = (
                        EffectStatus.PARTIAL if verification.ok
                        and verification.verified else EffectStatus.FAILED)
                    error = source_changed
            if not source_changed and effect is EffectStatus.VERIFIED and (
                    process_status is ProcessStatus.COMPLETED):
                pub_status, pub_error, pub_info = self._publish(
                    state, staged_output, target_path, snapshot,
                    overwrite=overwrite,
                    original_source=source_abs,
                    expected_size=verification.size,
                    expected_sha256=verification.sha256)
                publication = pub_status
                if pub_error:
                    error = f"{error}; {pub_error}" if error else pub_error
                elif publication is PublicationStatus.PUBLISHED:
                    output_path = str(pub_info.get("path", target_path))
                    artifacts = [
                        self._artifact_record(
                            output_path, role,
                            size=int(pub_info.get("size", 0) or 0),
                            sha256=str(pub_info.get("sha256", "")),
                            mtime_ns=pub_info.get("mtime_ns"),
                            fresh=True)
                    ]
                    actions.append(f"{method}:published")
            else:
                publication = PublicationStatus.NOT_PUBLISHED
                warnings.append(
                    "публикация не выполнена: результат не подтверждён")
        else:
            publication = PublicationStatus.NOT_REQUESTED
            if effect is EffectStatus.VERIFIED:
                archived = self._archive_artifact(
                    state, staged_output,
                    os.path.basename(target_path),
                    expected_size=verification.size,
                    expected_sha256=verification.sha256)
                if archived is not None:
                    output_path = archived.path
                    artifacts = [
                        self._artifact_record(
                            output_path, role, size=archived.size,
                            sha256=archived.sha256,
                            mtime_ns=archived.mtime_ns, fresh=True)
                    ]
        if process_status is ProcessStatus.COMPLETED and (
                effect is EffectStatus.VERIFIED):
            actions.append(f"{method}:process_completed")
        return self._complete_result(
            state,
            process_status=process_status,
            effect_status=effect,
            publication_status=publication,
            error=error,
            warnings=warnings,
            expected_artifacts=expected,
            artifacts=artifacts,
            confirmed_actions=actions,
        )

    def _update_revision_after(self, state: _ExecState) -> None:
        if state.staged is None:
            return
        try:
            fp = fingerprint_optional(state.staged.project_path)
        except HeadlessError:
            fp = None
        if fp is not None:
            state.revision_after = fp.sha256

    # ── run_macro ─────────────────────────────────────────────────

    def _run_macro(
        self,
        state: _ExecState,
        request: RunMacroRequest,
        *,
        timeout_s: Optional[float],
    ) -> OperationResult:
        mmain = self._resolve_mmain()
        source_abs = self.policy.validate_read_path(
            request.source_path, "source_path")
        staged = self._stage(state, source_abs)
        self._check_source(state)
        self._audit_staged_project(state)
        assert state.workspace is not None
        if request.typed is not None:
            if request.macro_text or request.macro_path:
                raise CliValidationError(
                    "нельзя одновременно задать typed и экспертный макрос")
            return self._run_typed_macro(state, request, staged, mmain,
                                         timeout_s=timeout_s)
        return self._run_expert_macro(state, request, staged, mmain,
                                      timeout_s=timeout_s)

    def _typed_output_layout(
        self,
        state: _ExecState,
        request: RunMacroRequest,
        staged: StagedTree,
    ) -> Tuple[str, str, Optional[str]]:
        assert request.typed is not None
        assert state.workspace is not None
        typed = request.typed
        if typed.project_path:
            try:
                same = os.path.exists(typed.project_path) and (
                    os.path.samefile(typed.project_path, staged.project_path)
                    or os.path.samefile(
                        os.path.abspath(typed.project_path),
                        os.path.abspath(request.source_path))
                )
            except OSError:
                same = (
                    os.path.normcase(os.path.abspath(typed.project_path))
                    == os.path.normcase(os.path.abspath(
                        request.source_path)))
            if not same:
                raise CliValidationError(
                    "проект типизированного макроса не совпадает с "
                    "исходником запроса")
        default_name = (
            "signals.xml" if typed.kind == "db_export" else "result.txt")
        typed_output = typed.output_path
        publish_target = request.output_path
        if typed_output and is_network_path(typed_output):
            raise PathPolicyError("output_path: сетевой путь запрещён")
        if typed_output and is_absolute_path(typed_output):
            output_name = os.path.basename(typed_output)
            if not output_name:
                raise CliValidationError("output_path: нет имени файла")
            if not publish_target and request.publish:
                publish_target = typed_output
        elif typed_output:
            safe = _safe_relative(typed_output, "output_path")
            output_name = safe
        else:
            output_name = default_name
        if is_absolute_path(typed_output) and typed_output and (
                request.publish and not publish_target):
            publish_target = typed_output
        workspace_output = os.path.join(
            state.workspace.root, "out", *output_name.split("/"))
        if not is_within(workspace_output, state.workspace.root):
            raise PathPolicyError("выход макроса вне каталога задания")
        if request.publish and not publish_target:
            raise CliValidationError(
                "publish=True требует целевой output_path")
        return workspace_output, output_name, (publish_target or None)

    def _run_typed_macro(
        self,
        state: _ExecState,
        request: RunMacroRequest,
        staged: StagedTree,
        mmain: str,
        *,
        timeout_s: Optional[float],
    ) -> OperationResult:
        assert request.typed is not None
        assert state.workspace is not None
        workspace_output, _output_name, publish_target = (
            self._typed_output_layout(state, request, staged))
        overwrite = request.overwrite or self.config.overwrite
        snapshot: Optional[Fingerprint] = None
        if publish_target:
            snapshot = self._prepare_target(
                publish_target, os.path.abspath(request.source_path),
                overwrite=overwrite, label="output_path")
        meta_dir = os.path.join(state.workspace.root, "meta")
        os.makedirs(meta_dir, exist_ok=True)
        workspace_marker = os.path.join(meta_dir, "marker.txt")
        workspace_manifest = os.path.join(meta_dir, "inputs.json")
        os.makedirs(os.path.dirname(workspace_output), exist_ok=True)
        if os.path.exists(workspace_output):
            raise WorkspaceError("выход макроса уже существует в задании")
        nonce = (
            self.config.token_factory()
            if self.config.token_factory is not None else None)
        token = MacroToken.generate(
            state.opid, nonce=nonce,
            issued_at=float(self.config.wall_clock()))
        effective = replace(
            request.typed,
            project_path=staged.project_path,
            output_path=workspace_output,
            marker_path=workspace_marker,
            manifest_path=workspace_manifest,
            token=token,
            opid=state.opid,
            allowed_roots=(state.workspace.root,),
        )
        built = build_typed_macro(
            effective, token=token, clock=self.config.wall_clock)
        built.write_inputs_manifest()
        macro_file = os.path.join(state.workspace.root, "macro.txt")
        built.write_macro(macro_file)
        findings = audit_macro_outputs(
            built.text, allowed_roots=(state.workspace.root,))
        if findings:
            raise PathPolicyError(
                f"макрос содержит недопустимый путь: {findings[0].detail}")
        command = build_macro_command(mmain, macro_file)
        env_map = self._build_env(state, request.env)
        not_before_ns = int(self.config.time_ns())
        outcome = self._spawn(
            state, command,
            cwd=staged.tree_root, env=env_map,
            timeout_s=timeout_s, cancel=request.cancel)
        process_status = self._process_status(outcome)
        source_changed = ""
        try:
            self._check_source(state)
        except SourceChangedError as exc:
            source_changed = str(exc)
        self._update_revision_after(state)
        marker_check = verify_macro_marker(
            workspace_marker,
            expected_token=token.token,
            expected_opid=state.opid,
            expected_project=staged.project_path,
            expected_output=workspace_output,
            expected_manifest=workspace_manifest,
            expected_sha256=built.expected_sha256,
            not_before_ns=not_before_ns,
            deadline_s=self.config.limits.artifact_read_timeout_s,
            clock=self.config.clock, sleep=self.config.sleep,
            poll_interval_s=self.config.limits.artifact_poll_interval_s,
        )
        manifest_check = verify_artifact(
            workspace_manifest, role="inputs_manifest",
            expected_sha256=built.inputs_manifest_sha256)
        artifact_check = verify_result_file(
            workspace_output,
            expected_lines=built.expected_lines,
            not_before_ns=not_before_ns,
            max_bytes=self.config.limits.max_artifact_bytes,
            deadline_s=self.config.limits.artifact_read_timeout_s,
            clock=self.config.clock, sleep=self.config.sleep,
            poll_interval_s=self.config.limits.artifact_poll_interval_s,
        )
        warnings: List[str] = []
        error = ""
        actions: List[str] = []
        publication = PublicationStatus.NOT_REQUESTED
        artifacts: List[ArtifactRecord] = []
        expected = [
            self._artifact_record(workspace_output, "macro_output"),
            self._artifact_record(workspace_marker, "marker"),
            self._artifact_record(workspace_manifest, "inputs_manifest"),
        ]
        if marker_check.ok and manifest_check.ok:
            actions.append("run_macro:marker_verified")
        if manifest_check.ok:
            actions.append("run_macro:manifest_verified")
        if artifact_check.ok and artifact_check.verified:
            actions.append("run_macro:output_verified")
        marker_fp = fingerprint_optional(workspace_marker)
        if marker_fp is not None:
            artifacts.append(self._artifact_record(
                workspace_marker, "marker", size=marker_fp.size,
                sha256=marker_fp.sha256, mtime_ns=marker_fp.mtime_ns,
                fresh=marker_check.ok))
        if artifact_check.ok:
            artifacts.append(self._artifact_record(
                workspace_output, "macro_output",
                size=artifact_check.size, sha256=artifact_check.sha256,
                mtime_ns=artifact_check.mtime_ns,
                fresh=artifact_check.verified))
        effect = EffectStatus.UNVERIFIED
        if source_changed:
            effect = (
                EffectStatus.PARTIAL if (
                    marker_check.ok and manifest_check.ok
                    and artifact_check.ok and artifact_check.verified)
                else EffectStatus.FAILED)
            error = source_changed
            publication = (
                PublicationStatus.NOT_PUBLISHED if request.publish
                else PublicationStatus.NOT_REQUESTED)
        elif process_status is ProcessStatus.COMPLETED:
            if not marker_check.ok:
                marker_present = os.path.exists(workspace_marker)
                effect = (
                    EffectStatus.FAILED if marker_present
                    else EffectStatus.UNVERIFIED)
                error = marker_check.error or "маркер не подтверждён"
            elif not manifest_check.ok:
                manifest_present = os.path.exists(workspace_manifest)
                effect = (
                    EffectStatus.FAILED if manifest_present
                    else EffectStatus.UNVERIFIED)
                error = manifest_check.error or "манифест входов не подтверждён"
            elif not artifact_check.ok:
                artifact_present = os.path.exists(workspace_output)
                effect = (
                    EffectStatus.FAILED if artifact_present
                    else EffectStatus.UNVERIFIED)
                error = artifact_check.error or "артефакт не подтверждён"
            elif not artifact_check.verified:
                effect = EffectStatus.UNVERIFIED
                error = artifact_check.error or "эффект не доказан"
            else:
                effect = EffectStatus.VERIFIED
        else:
            valid_evidence = (
                marker_check.ok and manifest_check.ok and artifact_check.ok
                and artifact_check.verified)
            if valid_evidence:
                effect = EffectStatus.PARTIAL
                error = (
                    f"процесс завершился без успеха: {process_status.value}")
            elif not marker_check.ok and os.path.exists(workspace_marker):
                effect = EffectStatus.FAILED
                error = marker_check.error or "маркер не подтверждён"
            else:
                effect = (
                    EffectStatus.FAILED
                    if process_status in (
                        ProcessStatus.FAILED, ProcessStatus.CRASHED)
                    else EffectStatus.UNVERIFIED)
                error = marker_check.error or artifact_check.error or (
                    f"процесс завершился без успеха: {process_status.value}")
        output_path = workspace_output
        if request.publish and publish_target:
            if (not source_changed and effect is EffectStatus.VERIFIED
                    and process_status is ProcessStatus.COMPLETED):
                try:
                    self._check_source(state)
                except SourceChangedError as exc:
                    source_changed = str(exc)
                    effect = (
                        EffectStatus.PARTIAL if (
                            marker_check.ok and manifest_check.ok
                            and artifact_check.ok
                            and artifact_check.verified)
                        else EffectStatus.FAILED)
                    error = source_changed
            if (not source_changed and effect is EffectStatus.VERIFIED
                    and process_status is ProcessStatus.COMPLETED):
                pub_status, pub_error, pub_info = self._publish(
                    state, workspace_output, publish_target, snapshot,
                    overwrite=overwrite,
                    original_source=os.path.abspath(request.source_path),
                    expected_size=artifact_check.size,
                    expected_sha256=artifact_check.sha256)
                publication = pub_status
                if pub_error:
                    error = f"{error}; {pub_error}" if error else pub_error
                elif publication is PublicationStatus.PUBLISHED:
                    output_path = str(pub_info.get("path", publish_target))
                    artifacts = [
                        item for item in artifacts
                        if item.role != "macro_output"
                    ] + [
                        self._artifact_record(
                            output_path, "macro_output",
                            size=int(pub_info.get("size", 0) or 0),
                            sha256=str(pub_info.get("sha256", "")),
                            mtime_ns=pub_info.get("mtime_ns"),
                            fresh=True)
                    ]
                    actions.append("run_macro:published")
            else:
                publication = PublicationStatus.NOT_PUBLISHED
                warnings.append(
                    "публикация не выполнена: результат не подтверждён")
        elif request.publish:
            publication = PublicationStatus.NOT_PUBLISHED
            warnings.append(
                "публикация не выполнена: целевой путь не задан")
        else:
            publication = PublicationStatus.NOT_REQUESTED
            if effect is EffectStatus.VERIFIED and artifact_check.ok:
                archived = self._archive_artifact(
                    state, workspace_output, workspace_output.split(
                        os.sep)[-1],
                    expected_size=artifact_check.size,
                    expected_sha256=artifact_check.sha256)
                if archived is not None:
                    output_path = archived.path
                    artifacts = [
                        item for item in artifacts
                        if item.role != "macro_output"
                    ] + [
                        self._artifact_record(
                            output_path, "macro_output",
                            size=archived.size, sha256=archived.sha256,
                            mtime_ns=archived.mtime_ns, fresh=True)
                    ]
        if marker_fp is not None:
            marker_name = "marker.txt"
            if os.path.basename(output_path) == marker_name:
                marker_name = "meta-marker.txt"
            archived_marker = self._archive_artifact(
                state, workspace_marker, marker_name,
                expected_size=marker_check.size,
                expected_sha256=marker_check.sha256)
            if archived_marker is not None:
                artifacts = [
                    item for item in artifacts if item.role != "marker"
                ] + [self._artifact_record(
                    archived_marker.path, "marker",
                    size=archived_marker.size,
                    sha256=archived_marker.sha256,
                    mtime_ns=archived_marker.mtime_ns,
                    fresh=marker_check.ok)]
            if manifest_check.ok:
                manifest_name = "inputs.json"
                if os.path.basename(output_path) == manifest_name:
                    manifest_name = "meta-inputs.json"
                archived_manifest = self._archive_artifact(
                    state, workspace_manifest, manifest_name,
                    expected_size=manifest_check.size,
                    expected_sha256=manifest_check.sha256)
                if archived_manifest is not None:
                    artifacts = [
                        item for item in artifacts
                        if item.role != "inputs_manifest"
                    ] + [self._artifact_record(
                        archived_manifest.path, "inputs_manifest",
                        size=archived_manifest.size,
                        sha256=archived_manifest.sha256,
                        mtime_ns=archived_manifest.mtime_ns,
                        fresh=True)]
        if process_status is ProcessStatus.COMPLETED and (
                effect is EffectStatus.VERIFIED):
            actions.append("run_macro:process_completed")
        del built, marker_check, manifest_check, artifact_check
        del not_before_ns, marker_fp
        return self._complete_result(
            state,
            process_status=process_status,
            effect_status=effect,
            publication_status=publication,
            error=error,
            warnings=warnings,
            expected_artifacts=expected,
            artifacts=artifacts,
            confirmed_actions=actions,
        )

    def _resolve_expert_path(
        self, state: _ExecState, path: str, label: str
    ) -> str:
        if not path:
            raise CliValidationError(f"{label}: пустой путь")
        if is_network_path(path):
            raise PathPolicyError(f"{label}: сетевой путь запрещён")
        if state.staged is None:
            raise WorkspaceError("рабочая копия не создана")
        if is_absolute_path(path):
            if state.workspace is None or not is_within(
                    path, state.workspace.root):
                raise PathPolicyError(
                    f"{label}: абсолютный путь вне каталога задания")
            return os.path.abspath(path)
        safe = _safe_relative(path, label)
        return os.path.join(
            state.staged.tree_root, *safe.split("/"))

    def _run_expert_macro(
        self,
        state: _ExecState,
        request: RunMacroRequest,
        staged: StagedTree,
        mmain: str,
        *,
        timeout_s: Optional[float],
    ) -> OperationResult:
        assert state.workspace is not None
        if request.publish:
            raise CliValidationError(
                "экспертный макрос не публикует результат автоматически; "
                "используйте типизированный запрос")
        if request.macro_text and request.macro_path:
            raise CliValidationError(
                "указаны одновременно macro_text и macro_path")
        if not request.macro_text and not request.macro_path:
            raise CliValidationError(
                "не задан ни типизированный, ни экспертный макрос")
        if request.macro_path:
            try:
                with open(request.macro_path, "rb") as handle:
                    macro_bytes = handle.read(
                        self.config.limits.max_macro_file_bytes + 1)
            except OSError as exc:
                raise CliValidationError(
                    f"файл макроса не прочитан: {type(exc).__name__}") \
                    from exc
            if len(macro_bytes) > self.config.limits.max_macro_file_bytes:
                raise CliValidationError(
                    "файл макроса больше лимита")
            if macro_bytes.startswith(b"\xef\xbb\xbf"):
                macro_bytes = macro_bytes[3:]
        else:
            macro_bytes, _encoding = encode_macro_text(
                request.macro_text,
                max_bytes=self.config.limits.max_macro_file_bytes)
        if not macro_bytes:
            raise CliValidationError("текст макроса пуст")
        if b"\x00" in macro_bytes:
            raise CliValidationError("макрос содержит NUL-символ")
        try:
            macro_source_text = macro_bytes.decode("utf-8")
        except UnicodeDecodeError:
            macro_source_text = macro_bytes.decode(
                "cp1251", errors="replace")
        findings = audit_macro_outputs(
            macro_source_text,
            allowed_roots=(state.workspace.root, staged.tree_root))
        if findings:
            raise PathPolicyError(
                f"макрос содержит недопустимый путь: {findings[0].detail}")
        macro_file = os.path.join(state.workspace.root, "macro.txt")
        _write_bytes_private(macro_file, macro_bytes)
        command = build_macro_command(mmain, macro_file)
        env_map = self._build_env(state, request.env)
        not_before_ns = int(self.config.time_ns())
        outcome = self._spawn(
            state, command,
            cwd=staged.tree_root, env=env_map,
            timeout_s=timeout_s, cancel=request.cancel)
        process_status = self._process_status(outcome)
        source_changed = ""
        try:
            self._check_source(state)
        except SourceChangedError as exc:
            source_changed = str(exc)
        self._update_revision_after(state)
        warnings: List[str] = []
        error = ""
        actions: List[str] = []
        artifacts: List[ArtifactRecord] = []
        expected = list(_request_expected_artifacts(request))
        marker_ok = True
        marker_error = ""
        marker_path = ""
        if request.marker_path:
            marker_path = self._resolve_expert_path(
                state, request.marker_path, "marker_path")
            if not request.marker_token:
                marker_ok = False
                marker_error = (
                    "маркер экспертного макроса без токена не принимается")
                warnings.append(marker_error)
            else:
                marker_check = verify_macro_marker(
                    marker_path,
                    expected_token=request.marker_token,
                    expected_opid=state.opid,
                    expected_project=staged.project_path,
                    expected_output=request.output_path,
                    expected_sha256=request.expected_sha256,
                    not_before_ns=not_before_ns,
                    deadline_s=self.config.limits.artifact_read_timeout_s,
                    clock=self.config.clock, sleep=self.config.sleep,
                    poll_interval_s=(
                        self.config.limits.artifact_poll_interval_s),
                )
                marker_ok = marker_check.ok
                marker_error = marker_check.error
            marker_fp = fingerprint_optional(marker_path)
            if marker_fp is not None:
                artifacts.append(self._artifact_record(
                    marker_path, "marker", size=marker_fp.size,
                    sha256=marker_fp.sha256,
                    mtime_ns=marker_fp.mtime_ns,
                    fresh=marker_ok))
        artifact_ok = True
        artifact_error = ""
        output_path = ""
        artifact_verified = False
        if request.output_path:
            output_path = self._resolve_expert_path(
                state, request.output_path, "output_path")
            artifact_check: FileVerification = verify_result_file(
                output_path,
                not_before_ns=not_before_ns,
                max_bytes=self.config.limits.max_artifact_bytes,
                deadline_s=self.config.limits.artifact_read_timeout_s,
                clock=self.config.clock, sleep=self.config.sleep,
                poll_interval_s=(
                    self.config.limits.artifact_poll_interval_s),
            )
            artifact_ok = artifact_check.ok
            artifact_error = artifact_check.error
            artifact_verified = artifact_check.verified
            if artifact_ok:
                artifacts.append(self._artifact_record(
                    output_path, "macro_output",
                    size=artifact_check.size,
                    sha256=artifact_check.sha256,
                    mtime_ns=artifact_check.mtime_ns,
                    fresh=True))
            if request.validator is not None:
                try:
                    validated = bool(request.validator(output_path))
                except Exception as exc:                       # noqa: BLE001
                    validated = False
                    artifact_error = (
                        f"валидатор завершился ошибкой: "
                        f"{type(exc).__name__}")
                if validated and artifact_ok:
                    actions.append("run_macro:validator_confirmed")
                    artifact_verified = True
                    artifact_error = ""
                elif not validated:
                    artifact_verified = False
                    if not artifact_error:
                        artifact_error = "валидатор не подтвердил результат"
        has_declared_proof = bool(
            request.marker_path
            or (request.output_path and request.validator is not None))
        proof = has_declared_proof and marker_ok and artifact_ok and (
            artifact_verified if request.output_path else True)
        if not has_declared_proof:
            warnings.append(
                "экспертный запуск: эффект не доказан без объявленного "
                "маркера или валидатора")
        effect = EffectStatus.UNVERIFIED
        if source_changed:
            effect = (
                EffectStatus.PARTIAL if proof else EffectStatus.FAILED)
            error = source_changed
        elif process_status is ProcessStatus.COMPLETED:
            if proof:
                effect = EffectStatus.VERIFIED
            elif request.marker_path and not marker_ok:
                effect = EffectStatus.FAILED
                error = marker_error
            else:
                effect = EffectStatus.UNVERIFIED
                error = (
                    artifact_error or marker_error
                    or "эффект экспертного макроса не доказан")
        else:
            effect = (
                EffectStatus.PARTIAL if proof
                else EffectStatus.FAILED
                if process_status in (
                    ProcessStatus.FAILED, ProcessStatus.CRASHED)
                else EffectStatus.UNVERIFIED)
            error = marker_error or artifact_error or (
                f"процесс завершился без успеха: {process_status.value}")
        if effect is EffectStatus.VERIFIED and output_path:
            archived = self._archive_artifact(
                state, output_path, os.path.basename(output_path),
                expected_size=artifact_check.size,
                expected_sha256=artifact_check.sha256)
            if archived is not None:
                output_path = archived.path
                artifacts = [
                    item for item in artifacts
                    if not (item.role == "macro_output")
                ] + [self._artifact_record(
                    output_path, "macro_output", size=archived.size,
                    sha256=archived.sha256, mtime_ns=archived.mtime_ns,
                    fresh=True)]
        if process_status is ProcessStatus.COMPLETED and (
                effect is EffectStatus.VERIFIED):
            actions.append("run_macro:process_completed")
        return self._complete_result(
            state,
            process_status=process_status,
            effect_status=effect,
            publication_status=PublicationStatus.NOT_REQUESTED,
            error=error,
            warnings=warnings,
            expected_artifacts=expected,
            artifacts=artifacts,
            confirmed_actions=actions,
        )

    # ── run_project_file ──────────────────────────────────────────

    def _run_project(
        self,
        state: _ExecState,
        request: RunProjectRequest,
        *,
        timeout_s: Optional[float],
    ) -> OperationResult:
        mmain = self._resolve_mmain()
        source_abs = self.policy.validate_read_path(
            request.source_path, "source_path")
        if request.end_time is not None:
            validate_positive_number(request.end_time, "end_time")
        staged = self._stage(state, source_abs)
        self._check_source(
            state, expected_source_sha256=request.expected_source_sha256)
        self._audit_staged_project(state)
        assert state.workspace is not None
        project_dir = os.path.dirname(staged.project_path)
        resolved_outputs: List[Tuple[str, str]] = []
        for rel in request.output_paths:
            safe = _safe_relative(rel, "output_paths")
            target = os.path.join(project_dir, *safe.split("/"))
            if not is_within(target, staged.tree_root):
                raise PathPolicyError(
                    "output_paths: путь выходит за рабочую копию")
            resolved_outputs.append((safe, target))
        if request.expected_text is not None or (
                request.expected_lines is not None):
            if len(resolved_outputs) != 1:
                raise CliValidationError(
                    "expected_text/expected_lines требуют ровно одного "
                    "output_paths")
            output_kind = os.path.splitext(
                resolved_outputs[0][0])[1].lower().lstrip(".")
            if output_kind not in TEXT_RESULT_KINDS:
                raise CliValidationError(
                    "expected_text/expected_lines допустимы только для "
                    f"текстового выхода, получено .{output_kind or 'unknown'}")
        command = build_run_project_command(
            mmain, staged.project_path, request.end_time)
        env_map = self._build_env(state, request.env)
        not_before_ns = int(self.config.time_ns())
        outcome = self._spawn(
            state, command,
            cwd=project_dir, env=env_map,
            timeout_s=timeout_s, cancel=request.cancel)
        process_status = self._process_status(outcome)
        source_changed = ""
        try:
            self._check_source(state)
        except SourceChangedError as exc:
            source_changed = str(exc)
        self._update_revision_after(state)
        warnings: List[str] = []
        errors: List[str] = []
        actions: List[str] = []
        expected = [
            self._artifact_record(path, "run_output")
            for _, path in resolved_outputs
        ]
        artifacts: List[ArtifactRecord] = []
        output_checks: List[FileVerification] = []
        verified_outputs = 0
        single_output = len(resolved_outputs) == 1
        for rel, target in resolved_outputs:
            check = verify_result_file(
                target,
                expected_text=(
                    request.expected_text if single_output else None),
                expected_lines=(
                    request.expected_lines if single_output else None),
                not_before_ns=not_before_ns,
                max_bytes=self.config.limits.max_artifact_bytes,
                deadline_s=self.config.limits.artifact_read_timeout_s,
                clock=self.config.clock, sleep=self.config.sleep,
                poll_interval_s=self.config.limits.artifact_poll_interval_s,
            )
            output_checks.append(check)
            if check.ok and check.verified:
                verified_outputs += 1
                actions.append("run_project_file:output_verified")
                archived = self._archive_artifact(
                    state, target, rel,
                    expected_size=check.size,
                    expected_sha256=check.sha256)
                artifact_path = target
                size = check.size
                sha = check.sha256
                mtime = check.mtime_ns
                if archived is not None:
                    artifact_path = archived.path
                    size = archived.size
                    sha = archived.sha256
                    mtime = archived.mtime_ns
                artifacts.append(self._artifact_record(
                    artifact_path, "run_output", size=size, sha256=sha,
                    mtime_ns=mtime, fresh=True))
            elif check.error:
                errors.append(f"{rel}: {check.error}")
            else:
                errors.append(f"{rel}: результат не подтверждён")
        validator = request.validator
        validator_declared = validator is not None
        validator_confirmed = False
        validator_failed = False
        if validator is not None:
            probe_path = (
                resolved_outputs[0][1] if resolved_outputs
                else staged.project_path)
            try:
                validated = bool(validator(probe_path))
            except Exception as exc:                           # noqa: BLE001
                validated = False
                errors.append(
                    f"валидатор завершился ошибкой: {type(exc).__name__}")
            if validated:
                validator_confirmed = True
                actions.append("run_project_file:validator_confirmed")
            else:
                validator_failed = True
                if not any("валидатор" in item for item in errors):
                    errors.append("валидатор не подтвердил результат")
        expected_outputs = len(resolved_outputs)
        all_outputs_verified = (
            expected_outputs > 0
            and verified_outputs == expected_outputs)
        partial_outputs = (
            0 < verified_outputs < expected_outputs)
        time_required = request.end_time is not None
        if time_required and not validator_confirmed and not validator_failed:
            errors.append(
                "достигнутое время не подтверждено: для расчёта с end_time "
                "нужен валидатор или итоговый маркер модели")
        declared_checks_ok = (
            (expected_outputs == 0 or all_outputs_verified)
            and (not validator_declared or validator_confirmed)
            and (not time_required or validator_confirmed)
        )
        has_declared_evidence = expected_outputs > 0 or validator_declared
        proof = declared_checks_ok and has_declared_evidence
        partial_proof = partial_outputs and not validator_failed
        partial_evidence = (
            (partial_outputs or all_outputs_verified)
            and not validator_failed)
        error = "; ".join(errors)
        effect = EffectStatus.UNVERIFIED
        if source_changed:
            effect = (
                EffectStatus.PARTIAL if (proof or partial_evidence)
                else EffectStatus.FAILED)
            error = source_changed
        elif process_status is ProcessStatus.COMPLETED:
            if proof:
                effect = EffectStatus.VERIFIED
            elif partial_proof:
                effect = EffectStatus.PARTIAL
            else:
                effect = EffectStatus.UNVERIFIED
                if not error:
                    error = (
                        "результат расчёта не подтверждён: нужен свежий "
                        "сохранённый выход или объявленный валидатор")
        elif process_status in (
                ProcessStatus.FAILED, ProcessStatus.CRASHED):
            effect = (
                EffectStatus.PARTIAL if partial_evidence
                else EffectStatus.FAILED)
            if not error:
                error = (
                    f"процесс завершился без успеха: {process_status.value}")
        else:
            effect = (
                EffectStatus.PARTIAL if (proof or partial_proof)
                else EffectStatus.UNVERIFIED)
            if not error:
                error = (
                    f"процесс завершился без успеха: {process_status.value}")
        del not_before_ns, output_checks
        if process_status is ProcessStatus.COMPLETED and (
                effect is EffectStatus.VERIFIED):
            actions.append("run_project_file:process_completed")
        return self._complete_result(
            state,
            process_status=process_status,
            effect_status=effect,
            publication_status=PublicationStatus.NOT_REQUESTED,
            error=error,
            warnings=warnings,
            expected_artifacts=expected,
            artifacts=artifacts,
            confirmed_actions=actions,
        )


def stage_project_copy(
    source_path: str,
    *,
    opid: str = "",
    policy: Optional[WorkspacePolicy] = None,
    token_factory: Optional[Callable[[], str]] = None,
    require_isolation: bool = True,
    clock: Callable[[], float] = time.time,
) -> StagedTree:
    """Создать рабочую копию проекта вне исходного дерева."""
    chosen_opid = opid or generate_opid(clock=clock)
    chosen_policy = policy if policy is not None else WorkspacePolicy()
    workspace = OperationWorkspace.create(
        chosen_opid,
        policy=chosen_policy,
        token_factory=token_factory,
        source_paths=(source_path,),
    )
    try:
        return workspace.stage(
            source_path, require_isolation=require_isolation)
    except BaseException:
        try:
            workspace.cleanup()
        except CleanupError:
            pass
        raise


def cleanup_staged(staged: StagedTree) -> None:
    """Удалить только собственный каталог ранее созданной рабочей копии."""
    workspace = OperationWorkspace(
        opid=staged.workspace_id,
        token=staged.token,
        root=staged.root,
        policy=WorkspacePolicy(),
        manifest_path=staged.manifest_path,
        isolated=staged.isolated,
    )
    workspace.cleanup()


def run(
    request: Request,
    *,
    config: Optional[HeadlessConfig] = None,
    executor: Optional[HeadlessExecutor] = None,
) -> OperationResult:
    """Выполнить запрос через исполнителя (модульная обёртка)."""
    engine = executor if executor is not None else HeadlessExecutor(config)
    return engine.run(request)


def convert_project(
    source_path: str,
    target_path: str,
    *,
    config: Optional[HeadlessConfig] = None,
    **kwargs: Any,
) -> OperationResult:
    return HeadlessExecutor(config).convert_project(
        source_path, target_path, **kwargs)


def save_as(
    source_path: str,
    output_path: str,
    *,
    config: Optional[HeadlessConfig] = None,
    **kwargs: Any,
) -> OperationResult:
    return HeadlessExecutor(config).save_as(
        source_path, output_path, **kwargs)


def run_macro(
    source_path: str,
    macro_text: Optional[str] = None,
    *,
    config: Optional[HeadlessConfig] = None,
    **kwargs: Any,
) -> OperationResult:
    return HeadlessExecutor(config).run_macro(
        source_path, macro_text, **kwargs)


def run_project_file(
    source_path: str,
    end_time: Optional[float] = None,
    *,
    config: Optional[HeadlessConfig] = None,
    **kwargs: Any,
) -> OperationResult:
    return HeadlessExecutor(config).run_project_file(
        source_path, end_time, **kwargs)


__all__ = [
    "ALLOWED_PROJECT_OUTPUT_SUFFIXES",
    "ConvertProjectRequest",
    "ExecutionLimits",
    "ExportSignalDbRequest",
    "HeadlessConfig",
    "HeadlessExecutor",
    "RunMacroRequest",
    "RunProjectRequest",
    "SaveAsRequest",
    "cleanup_staged",
    "convert_project",
    "default_artifacts_dir",
    "generate_opid",
    "run",
    "run_macro",
    "run_project_file",
    "save_as",
    "stage_project_copy",
]
