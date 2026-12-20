"""Фасад запуска SimInTech через командную строку (`mmain.exe`).

Собственного запуска процессов здесь нет: команда собирается раздельными
элементами через `simintech_api.headless.commands`, а исполнение идёт через
`headless` (ProcessRunner/Job Object, аренда профиля, журнал операций,
фабрика процессов). Вывод `mmain.exe` декодируется `headless.args.decode_output`
(UTF-8, затем cp1251/cp866).

Переходная семантика `CLIResult`:

* `success` сохранён для совместимости со старыми вызовами: это признак
  успешного завершения процесса (код 0) при подтверждённой очистке. Нулевой
  код без проверенного артефакта НЕ означает доказанного эффекта;
* `result` содержит честный `OperationResult`: для произвольной команды или
  макроса без маркера/валидатора `effect_status` равен `unverified`, а
  `result.verified` - `False`;
* `data` по-прежнему содержит `{"stdout": ..., "stderr": ...}`;
* `opid`, `artifacts`, `warnings` добавлены со значениями по умолчанию.

Перенесено из репозитория `simintech-connector` (заархивирован 2026-09-10).
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence, Tuple

from .headless import (
    ArtifactRecord,
    CleanupStatus,
    EffectStatus,
    HeadlessConfig,
    HeadlessError,
    JournalError,
    OperationIntent,
    OperationJournal,
    OperationResult,
    PhaseTimings,
    ProcessFactory,
    ProcessOutcome,
    ProcessRunner,
    ProcessStatus,
    ProfileBusyError,
    ProfileLease,
    PublicationStatus,
    SILENT_MODE,
    SpawnRequest,
    build_generate_code_command,
    build_load_restart_command,
    build_macro_command,
    build_open_project_command,
    build_project_macro_command,
    build_run_project_command,
    build_run_step_command,
    build_save_as_command,
    build_save_restart_command,
    check_profile_context,
    check_profile_processes,
    classify_exit_code,
    decode_output,
    encode_macro_text,
    generate_opid,
    validate_arg,
    validate_opid,
    validate_path_arg,
    validate_positive_number,
    verify_artifact,
    verify_result_file,
    compute_fingerprint,
    PROJMACROS_WARNING,
)
from .headless.errors import cleanup_failure_info

#: Явный режим совместимости для mstarter: процесс не в нашей Job, исход
#: макроса по коду возврата не доказывается.
MSTARTER_COMPAT_WARNING = (
    "Режим совместимости: mstarter не даёт владения процессом и не "
    "доказывает эффект макроса (код возврата отражает только запуск). "
    "Штатно используйте run_macro_file или headless-исполнитель."
)


@dataclass
class CLIResult:
    """Результат запуска mmain.exe через командную строку.

    Args:
        success: процесс завершился с кодом 0 (и очистка подтверждена).
            Не равно `verified`: для проверенного эффекта смотрите
            `result.effect_status`/`result.verified`.
        message: описание результата.
        data: ``{"stdout": ..., "stderr": ...}`` при наличии запуска.
        result: честный итог headless-операции.
        opid: идентификатор операции в журнале.
        artifacts: артефакты операции.
        warnings: предупреждения операции и режима совместимости.
    """

    success: bool
    message: str = ""
    data: Optional[Any] = None
    result: OperationResult = field(default_factory=OperationResult)
    opid: str = ""
    artifacts: Tuple[ArtifactRecord, ...] = ()
    warnings: Tuple[str, ...] = ()

    @property
    def verified(self) -> bool:
        """Доказан ли эффект операции (делегировано `OperationResult`)."""
        return bool(self.result.verified)


#: Путь по умолчанию для окружения WSL. Вынесен в константу, чтобы его
#: можно было подменить в тестах: на машине с установленным SimInTech этот
#: файл существует, и проверка «mmain.exe не найден» иначе недостижима.
DEFAULT_MMAIN_PATH = Path("/mnt/c/SimInTech64/bin/mmain.exe")


class CLIAdapter:
    """Адаптер для управления SimInTech через командную строку.

    Дополнительные keyword-аргументы `config`, `process_factory`,
    `run_callable` и `cancel` - тестовый шов: позволяют подменить фабрику
    процессов/исполнителя и передать токен отмены, не запуская `mmain.exe`.
    """

    def __init__(
        self,
        mmain_path: Optional[str] = None,
        silent: bool = True,
        *,
        config: Optional[HeadlessConfig] = None,
        process_factory: Optional[ProcessFactory] = None,
        run_callable: Optional[Any] = None,
        cancel: Optional[Any] = None,
    ) -> None:
        if mmain_path is not None:
            resolved = self._resolve_mmain_path(mmain_path)
        elif config is not None and (
            config.mmain_path
            or config.process_factory is not None
            or config.run_callable is not None
        ):
            resolved = config.mmain_path or "mmain.exe"
        else:
            resolved = self._resolve_mmain_path(None)
        self.mmain_path = resolved
        self.silent = silent
        self.cancel = cancel
        self._project_path: Optional[str] = None
        if config is None:
            self._config = HeadlessConfig(
                mmain_path=self.mmain_path,
                process_factory=process_factory,
                run_callable=run_callable,
                owner_kind="cli",
            )
        else:
            changes: dict[str, Any] = {}
            if not config.mmain_path:
                changes["mmain_path"] = self.mmain_path
            if process_factory is not None:
                changes["process_factory"] = process_factory
            if run_callable is not None:
                changes["run_callable"] = run_callable
            self._config = replace(config, **changes) if changes else config
            if self._config.mmain_path:
                self.mmain_path = self._config.mmain_path

    @staticmethod
    def _resolve_mmain_path(custom_path: Optional[str]) -> str:
        """Найти `mmain.exe`: явный путь, переменные среды, стандартный путь."""
        from .headless import MmainNotFoundError, find_mmain

        candidates = [str(DEFAULT_MMAIN_PATH)]
        try:
            return find_mmain(
                explicit=custom_path,
                env=os.environ,
                candidate_paths=candidates,
            )
        except MmainNotFoundError as exc:
            if custom_path:
                raise FileNotFoundError(
                    f"mmain.exe не найден по пути: {custom_path}") from exc
            raise FileNotFoundError(str(exc)) from exc

    @staticmethod
    def _decode(data: bytes) -> str:
        """Декодировать вывод mmain.exe (UTF-8, cp1251 или cp866)."""
        return decode_output(data)

    @property
    def is_available(self) -> bool:
        """Проверить, доступен ли mmain.exe."""
        return Path(self.mmain_path).exists()

    def build_cmd(self, *args: str) -> list[str]:
        """Собрать команду запуска mmain.exe раздельными элементами.

        Склеенные формы вида ``"/saveas путь"`` отклоняются: опция и её
        значение должны быть отдельными элементами argv.
        """
        glued = (
            "/saveas ", "/setparameter ", "/macros ", "/cgsetoutdir ",
            "/saverestart ", "/loadrestart ", "/projmacros ",
            "/packmacros ",
        )
        for item in args:
            if not isinstance(item, str) or not item:
                raise ValueError("аргумент команды: ожидается непустая строка")
            if item.startswith(glued):
                raise ValueError(
                    "склеенная опция и значение недопустимы: передайте их "
                    f"раздельными элементами argv: {item!r}")
        cmd = [self.mmain_path]
        if self.silent:
            cmd.append(SILENT_MODE)
        cmd.extend(args)
        return cmd

    # ── Запуск через headless ──────────────────────────────────────

    def _builder_args(self, argv: Sequence[str]) -> Tuple[str, ...]:
        """Хвост argv из `headless.commands` для передачи в `run_sync`."""
        rest = list(argv[1:])
        if rest and rest[0] == SILENT_MODE:
            rest = rest[1:]
        return tuple(rest)

    def _is_real_launch(self) -> bool:
        return (
            self._config.process_factory is None
            and self._config.run_callable is None
        )

    def _effective_platform(self) -> str:
        if self._config.platform is not None:
            return self._config.platform
        return "win32" if self._config.kernel32 is not None else sys.platform

    def _resolve_opid(self) -> str:
        factory = self._config.opid_factory
        if factory is not None:
            return validate_opid(factory())
        return generate_opid(clock=self._config.wall_clock)

    @staticmethod
    def _infer_method(args: Sequence[str]) -> str:
        items = list(args)
        if "/saveas" in items:
            return "save_as"
        if "/saverestart" in items:
            return "save_restart"
        if "/loadrestart" in items:
            return "load_restart"
        if "/gencode" in items:
            return "generate_code"
        if "/macros" in items:
            return "run_macro"
        if "/projmacros" in items:
            return "project_macro"
        if "/setparameter" in items:
            return "set_parameter"
        if "/runstep" in items:
            return "run_step"
        if "/start" in items and "/run" in items:
            return "run_project"
        return "open_project"

    def _spawn_request(
        self,
        argv: Sequence[str],
        timeout_s: float,
        *,
        env: Optional[Mapping[str, str]] = None,
        cwd: Optional[str] = None,
    ) -> SpawnRequest:
        base: dict[str, str] = dict(
            self._config.env
            if self._config.env is not None
            else os.environ
        )
        if env:
            base.update({str(key): str(value) for key, value in env.items()})
        limits = self._config.limits
        phase_timeouts: dict[str, float] = {}
        if limits.run_timeout_s is not None:
            phase_timeouts["run"] = float(limits.run_timeout_s)
        return SpawnRequest(
            argv=tuple(argv),
            cwd=cwd,
            env=base,
            timeout_s=timeout_s,
            terminate_grace_s=limits.terminate_grace_s,
            stdout_limit_bytes=limits.stdout_limit_bytes,
            stderr_limit_bytes=limits.stderr_limit_bytes,
            poll_interval_s=limits.poll_interval_s,
            phase_timeouts=phase_timeouts,
        )

    def _not_started_result(
        self,
        opid: str,
        method: str,
        context: str,
        message: str,
        *,
        effect: EffectStatus = EffectStatus.FAILED,
        warnings: Sequence[str] = (),
        cleanup: CleanupStatus = CleanupStatus.NOT_REQUIRED,
        started: Optional[float] = None,
    ) -> OperationResult:
        now = float(self._config.clock())
        elapsed = max(0.0, now - started) if started is not None else 0.0
        return OperationResult(
            opid=opid,
            method=method,
            context=context,
            build=self._config.build,
            process_status=ProcessStatus.NOT_STARTED,
            effect_status=effect,
            publication_status=PublicationStatus.NOT_REQUESTED,
            cleanup_status=cleanup,
            timings=PhaseTimings(prepare_s=elapsed, total_s=elapsed),
            error=message,
            warnings=tuple(warnings),
        )

    def _operation_from_outcome(
        self,
        outcome: ProcessOutcome,
        opid: str,
        method: str,
        context: str,
        timeout_s: float,
        *,
        warnings: Sequence[str],
        exit_message: str,
        timeout_message: str,
        missing_message: str,
    ) -> OperationResult:
        if outcome.timed_out:
            process_status = ProcessStatus.TIMED_OUT
        elif outcome.cancelled:
            process_status = ProcessStatus.CANCELLED
        elif outcome.returncode is None:
            process_status = ProcessStatus.FAILED
        else:
            info = classify_exit_code(outcome.returncode)
            if info.crash:
                process_status = ProcessStatus.CRASHED
            elif info.ok:
                process_status = ProcessStatus.COMPLETED
            else:
                process_status = ProcessStatus.FAILED
        error = ""
        if process_status is ProcessStatus.COMPLETED:
            # Произвольная команда без объявленного артефакта не доказывает
            # эффект: честный статус unverified, verified=False.
            effect = EffectStatus.UNVERIFIED
        elif process_status is ProcessStatus.TIMED_OUT:
            effect = EffectStatus.UNVERIFIED
            error = timeout_message
        elif process_status is ProcessStatus.CANCELLED:
            effect = EffectStatus.UNVERIFIED
            error = "Запуск отменён"
        elif process_status is ProcessStatus.CRASHED:
            effect = EffectStatus.FAILED
            error = (
                exit_message.format(code=outcome.returncode)
                if outcome.returncode is not None else missing_message
            )
        else:
            effect = EffectStatus.FAILED
            error = (
                exit_message.format(code=outcome.returncode)
                if outcome.returncode is not None else missing_message
            )
        exit_info = (
            classify_exit_code(outcome.returncode)
            if outcome.returncode is not None else None
        )
        identity = outcome.identity
        all_warnings = list(warnings) + list(outcome.warnings)
        return OperationResult(
            opid=opid,
            method=method,
            context=context,
            build=self._config.build,
            process_status=process_status,
            effect_status=effect,
            publication_status=PublicationStatus.NOT_REQUESTED,
            cleanup_status=outcome.cleanup_status,
            pid=identity.pid if identity is not None else None,
            start_time=(
                identity.created_at if identity is not None else None),
            job_id=identity.job_id if identity is not None else None,
            returncode=outcome.returncode,
            exit_info=exit_info,
            timings=outcome.timings,
            error=error,
            warnings=tuple(all_warnings),
        )

    @staticmethod
    def _message_for(
        result: OperationResult,
        *,
        success_message: str,
        exit_message: str,
        timeout_message: str,
        missing_message: str,
    ) -> str:
        status = result.process_status
        if status is ProcessStatus.COMPLETED:
            if result.cleanup_status in (
                    CleanupStatus.CONFIRMED, CleanupStatus.NOT_REQUIRED):
                return success_message
            return result.error or "очистка не подтверждена"
        if status is ProcessStatus.TIMED_OUT:
            return timeout_message
        if status is ProcessStatus.CANCELLED:
            return result.error or "Запуск отменён"
        if status in (ProcessStatus.FAILED, ProcessStatus.CRASHED):
            if result.returncode is not None:
                return exit_message.format(code=result.returncode)
            return result.error or missing_message
        return result.error or missing_message

    def _execute_argv(
        self,
        argv: Sequence[str],
        *,
        timeout: float,
        method: str,
        context: str = "",
        source_name: str = "",
        target_name: str = "",
        cancel: Optional[Any] = None,
        env: Optional[Mapping[str, str]] = None,
        cwd: Optional[str] = None,
        warnings: Sequence[str] = (),
        preflight_path: Optional[str] = None,
        artifact_specs: Sequence[Tuple[str, str]] = (),
        success_message: str = "Команда выполнена успешно",
        exit_message: str = "mmain.exe завершился с кодом {code}",
        timeout_message: Optional[str] = None,
        missing_message: Optional[str] = None,
        label: str = "mmain.exe",
    ) -> CLIResult:
        config = self._config
        timeout_s = validate_positive_number(timeout, "timeout")
        if timeout_message is None:
            timeout_message = (
                f"Тайм-аут ({timeout_s:g}с): {label} не завершился вовремя")
        if missing_message is None:
            missing_message = (
                f"{label} не найден: {preflight_path or argv[0]}")
        opid = self._resolve_opid()
        started = float(config.clock())
        journal = OperationJournal(
            config.journal_directory(), clock=config.wall_clock)
        intent = OperationIntent(
            opid=opid,
            method=method,
            context=context or method,
            build=config.build,
            started_at=float(config.wall_clock()),
            owner_pid=os.getpid(),
            workspace_id=opid,
            source_name=source_name,
            target_name=target_name,
            modifying=True,
            parameters={"silent": "1" if self.silent else "0"},
        )
        try:
            journal.begin(intent)
        except HeadlessError as exc:
            operation = self._not_started_result(
                opid, method, context or method, str(exc),
                warnings=warnings, started=started)
            return CLIResult(
                success=False,
                message=str(exc),
                result=operation,
                opid=opid,
                artifacts=operation.artifacts,
                warnings=operation.warnings,
            )

        lease = ProfileLease(
            owner_kind=config.owner_kind,
            opid=opid,
            backend=config.mutex_backend,
            wait_timeout_ms=config.wait_timeout_ms,
            owner_file=config.profile_owner_file,
            state_file=config.profile_state_file,
        )
        result: Optional[OperationResult] = None
        outcome: Optional[ProcessOutcome] = None
        pending: Optional[BaseException] = None
        lease_acquired = False
        pre_artifacts: dict[str, Tuple[int, str]] = {}
        try:
            try:
                check_profile_context(
                    owner_file=config.profile_owner_file,
                    state_file=config.profile_state_file,
                )
                lease.acquire()
                lease_acquired = True
                check_profile_processes(
                    process_lister=config.process_lister,
                    platform=self._effective_platform(),
                )
                refused_target = ""
                for artifact_path, _role in artifact_specs:
                    if not os.path.exists(artifact_path):
                        continue
                    if not config.overwrite:
                        refused_target = artifact_path
                        break
                    fp = compute_fingerprint(artifact_path)
                    pre_artifacts[artifact_path] = (fp.size, fp.sha256)
                if refused_target:
                    result = self._not_started_result(
                        opid, method, context or method,
                        "целевой файл уже существует: перезапись не "
                        f"запрошена ({os.path.basename(refused_target)})",
                        warnings=warnings, started=started)
                elif (
                    preflight_path is not None
                    and self._is_real_launch()
                    and not Path(preflight_path).exists()
                ):
                    result = self._not_started_result(
                        opid, method, context or method, missing_message,
                        warnings=warnings, started=started)
                else:
                    not_before_ns = int(config.time_ns())
                    request = self._spawn_request(
                        argv, timeout_s, env=env, cwd=cwd)
                    if config.run_callable is not None:
                        outcome = config.run_callable(request)
                        if not isinstance(outcome, ProcessOutcome):
                            raise HeadlessError(
                                "run_callable должен вернуть ProcessOutcome")
                    else:
                        runner = ProcessRunner(
                            platform=config.platform,
                            kernel32=config.kernel32,
                            process_factory=config.process_factory,
                            clock=config.clock,
                            sleep=config.sleep,
                            identity_provider=config.identity_provider,
                            group_kill=config.group_kill,
                            group_alive=config.group_alive,
                        )
                        outcome = runner.run(
                            request,
                            cancel=(
                                cancel if cancel is not None else self.cancel),
                        )
                    result = self._operation_from_outcome(
                        outcome, opid, method, context or method, timeout_s,
                        warnings=warnings,
                        exit_message=exit_message,
                        timeout_message=timeout_message,
                        missing_message=missing_message,
                    )
                    if (
                        result.process_status is ProcessStatus.COMPLETED
                        and artifact_specs
                    ):
                        records: list[ArtifactRecord] = []
                        extra_warnings: list[str] = []
                        for artifact_path, role in artifact_specs:
                            suffix = os.path.splitext(
                                artifact_path)[1].lower().lstrip(".")
                            previous = pre_artifacts.get(artifact_path)
                            if role == "restart_file":
                                check_ok = True
                                check_size = 0
                                check_sha = ""
                                check_mtime = None
                                check_error = ""
                                artifact_check = verify_artifact(
                                    artifact_path,
                                    role=role,
                                    not_before_ns=int(not_before_ns),
                                    deadline_s=(
                                        config.limits.artifact_read_timeout_s),
                                    clock=config.clock,
                                    sleep=config.sleep,
                                    poll_interval_s=(
                                        config.limits.artifact_poll_interval_s),
                                )
                                if artifact_check.ok and artifact_check.fresh:
                                    if previous is not None and (
                                            previous[0] == artifact_check.size
                                            and previous[1]
                                            == artifact_check.sha256):
                                        check_ok = False
                                        check_error = (
                                            "файл рестарта не изменился")
                                    else:
                                        check_size = artifact_check.size
                                        check_sha = artifact_check.sha256
                                        check_mtime = artifact_check.mtime_ns
                                else:
                                    check_ok = False
                                    check_error = artifact_check.error or (
                                        "устаревший файл рестарта")
                            else:
                                file_check = verify_result_file(
                                    artifact_path,
                                    expected_kind=suffix or None,
                                    not_before_ns=int(not_before_ns),
                                    max_bytes=(
                                        config.limits.max_artifact_bytes),
                                    deadline_s=(
                                        config.limits.artifact_read_timeout_s),
                                    clock=config.clock,
                                    sleep=config.sleep,
                                    poll_interval_s=(
                                        config.limits.artifact_poll_interval_s),
                                )
                                check_ok = file_check.ok and (
                                    file_check.verified)
                                check_size = file_check.size
                                check_sha = file_check.sha256
                                check_mtime = file_check.mtime_ns
                                check_error = file_check.error
                                if check_ok and previous is not None and (
                                        previous[0] == check_size
                                        and previous[1] == check_sha):
                                    check_ok = False
                                    check_error = (
                                        "целевой файл не изменился")
                            if check_ok:
                                records.append(ArtifactRecord(
                                    path=artifact_path,
                                    role=role,
                                    size=check_size,
                                    sha256=check_sha,
                                    fresh=True,
                                    mtime_ns=check_mtime,
                                ))
                            else:
                                extra_warnings.append(
                                    f"артефакт не подтверждён ({role}): "
                                    f"{check_error or 'устаревший'}")
                        if extra_warnings:
                            result = replace(
                                result,
                                warnings=tuple(result.warnings) + tuple(
                                    extra_warnings),
                            )
                        if len(records) == len(artifact_specs):
                            result = replace(
                                result,
                                effect_status=EffectStatus.VERIFIED,
                                artifacts=tuple(records),
                            )
            except ProfileBusyError as exc:
                info = cleanup_failure_info(exc)
                result = self._not_started_result(
                    opid, method, context or method, str(exc),
                    warnings=warnings, started=started,
                    cleanup=info[0] if info is not None else (
                        CleanupStatus.NOT_REQUIRED))
            except HeadlessError as exc:
                info = cleanup_failure_info(exc)
                result = self._not_started_result(
                    opid, method, context or method, str(exc),
                    warnings=warnings, started=started,
                    cleanup=info[0] if info is not None else (
                        CleanupStatus.NOT_REQUIRED))
            except BaseException as exc:                           # noqa: BLE001
                pending = exc
                info = cleanup_failure_info(exc)
                result = self._not_started_result(
                    opid, method, context or method,
                    f"{type(exc).__name__}: {exc}",
                    warnings=warnings, started=started,
                    cleanup=info[0] if info is not None else (
                        CleanupStatus.NOT_REQUIRED))
        finally:
            if result is None:
                result = self._not_started_result(
                    opid, method, context or method,
                    "операция не сформировала результат",
                    warnings=warnings, started=started)
            if lease_acquired:
                confirmed = result.cleanup_status in (
                    CleanupStatus.CONFIRMED, CleanupStatus.NOT_REQUIRED)
                try:
                    if confirmed:
                        lease.release()
                    else:
                        lease.release(
                            cleanup_confirmed=False,
                            cleanup_error="очистка не подтверждена",
                        )
                except HeadlessError as exc:
                    result = replace(
                        result,
                        cleanup_status=CleanupStatus.UNKNOWN,
                        warnings=tuple(result.warnings) + (
                            f"аренда профиля: {exc}",),
                    )
            if lease.warnings:
                result = replace(
                    result,
                    warnings=tuple(result.warnings) + tuple(lease.warnings),
                )
            try:
                journal.finish(result, intent=intent)
            except JournalError:
                if pending is None:
                    raise
        if pending is not None:
            raise pending

        message = self._message_for(
            result,
            success_message=success_message,
            exit_message=exit_message,
            timeout_message=timeout_message,
            missing_message=missing_message,
        )
        success = (
            result.process_status is ProcessStatus.COMPLETED
            and result.cleanup_status in (
                CleanupStatus.CONFIRMED, CleanupStatus.NOT_REQUIRED)
        )
        data: Optional[dict[str, str]] = None
        if outcome is not None:
            data = {"stdout": outcome.stdout, "stderr": outcome.stderr}
        return CLIResult(
            success=success,
            message=message,
            data=data,
            result=result,
            opid=result.opid,
            artifacts=result.artifacts,
            warnings=result.warnings,
        )

    @staticmethod
    def _with_warnings(
        cli_result: CLIResult, warnings: Sequence[str]
    ) -> CLIResult:
        if not warnings:
            return cli_result
        merged = tuple(cli_result.warnings) + tuple(warnings)
        operation = replace(
            cli_result.result,
            warnings=tuple(cli_result.result.warnings) + tuple(warnings),
        )
        return replace(
            cli_result,
            result=operation,
            warnings=merged,
        )

    @staticmethod
    def _artifact_specs_for(
        args: Sequence[str]
    ) -> Tuple[Tuple[str, str], ...]:
        items = list(args)
        for option, role in (
            ("/saveas", "save_as_output"),
            ("/saverestart", "restart_file"),
        ):
            if option in items:
                index = items.index(option)
                if index + 1 < len(items):
                    return ((items[index + 1], role),)
        return ()

    def run_sync(self, *args: str, timeout: int = 300) -> CLIResult:
        """Запустить mmain.exe с опциями раздельными элементами и дождаться конца."""
        cmd = self.build_cmd(*args)
        method = self._infer_method(args)
        source_name = ""
        for item in args:
            if not item.startswith(("/", "-")):
                source_name = item
                break
        return self._execute_argv(
            cmd,
            timeout=timeout,
            method=method,
            context=f"{method}:{Path(source_name).name}" if source_name
            else method,
            source_name=source_name,
            preflight_path=self.mmain_path,
            artifact_specs=self._artifact_specs_for(args),
        )

    def open_and_run(self, project_path: str, timeout: int = 300) -> CLIResult:
        """Открыть проект и запустить расчёт."""
        argv = build_run_project_command(self.mmain_path, project_path)
        return self.run_sync(*self._builder_args(argv), timeout=timeout)

    def open_project(self, project_path: str, timeout: int = 30) -> CLIResult:
        """Открыть проект без запуска расчёта."""
        argv = build_open_project_command(self.mmain_path, project_path)
        return self.run_sync(*self._builder_args(argv), timeout=timeout)

    def run_project(self, project_path: str, timeout: int = 300) -> CLIResult:
        """Открыть проект, запустить расчёт, дождаться останова."""
        return self.open_and_run(project_path, timeout=timeout)

    def run_step(self, project_path: str, timeout: int = 60) -> CLIResult:
        """Выполнить один шаг синхронизации."""
        argv = build_run_step_command(self.mmain_path, project_path)
        return self.run_sync(*self._builder_args(argv), timeout=timeout)

    def save_as(self, project_path: str, output_path: str,
                timeout: int = 30) -> CLIResult:
        """Открыть проект и сохранить в другом формате."""
        argv = build_save_as_command(
            self.mmain_path, project_path, output_path)
        return self.run_sync(*self._builder_args(argv), timeout=timeout)

    def set_parameter(self, project_path: str, param: str, value: str,
                      timeout: int = 30) -> CLIResult:
        """Установить параметр проекта из командной строки."""
        project_path = validate_path_arg(project_path, "project_path")
        param = validate_arg(param, "param", option_like=True)
        value = validate_arg(value, "value", option_like=True)
        return self.run_sync(
            project_path,
            "/setparameter",
            param,
            value,
            "/close",
            "/exit",
            timeout=timeout,
        )

    # ─── Точки рестарта из командной строки ────────────────────────

    def save_restart(self, project_path: str, restart_path: str,
                     timeout: int = 300) -> CLIResult:
        """Открыть проект и сохранить точку рестарта (`/saverestart`).

        Порядок опций справка не задаёт. Берётся тот же, что у `/saveas`:
        файл проекта, затем опция с путём, затем закрытие. Поведение на живом
        SimInTech не проверено - справка не описывает ни формат файла
        рестарта, ни совместимость с обычным прогоном.
        """
        argv = build_save_restart_command(
            self.mmain_path, project_path, restart_path)
        return self.run_sync(*self._builder_args(argv), timeout=timeout)

    def load_restart(self, project_path: str, restart_path: str,
                     timeout: int = 300) -> CLIResult:
        """Открыть проект с готовой точкой рестарта (`/loadrestart`).

        Смысл - продолжить расчёт с сохранённого состояния, не пересобирая
        модель. На живом SimInTech не проверено.
        """
        argv = build_load_restart_command(
            self.mmain_path, project_path, restart_path)
        return self.run_sync(*self._builder_args(argv), timeout=timeout)

    # ─── Кодогенерация ─────────────────────────────────────────────

    def generate_code(self, project_path: str,
                      output_dir: Optional[str] = None,
                      timeout: int = 600) -> CLIResult:
        """Сгенерировать программу для проекта (`/gencode`, `/cgsetoutdir`).

        Аргументов у `/gencode` и группы `/cg*` справка не описывает вовсе -
        известны только имена опций. Поэтому собирается минимальный набор:
        каталог вывода, если он задан, и сам запуск генерации; порядок взят
        из порядка строк таблицы справки (`cgsetoutdir` идёт до `cggenerate`).

        Требуется ли лицензия на кодогенерацию: без неё среда сообщит об отказе,
        и это отказ среды, а не ошибка вызова.

        Args:
            project_path: файл проекта.
            output_dir: куда положить сгенерированный код (`/cgsetoutdir`).
            timeout: больше обычного: сборка конфигурации долгая.
        """
        argv = build_generate_code_command(
            self.mmain_path, project_path, output_dir)
        return self.run_sync(*self._builder_args(argv), timeout=timeout)

    def project_macro(self, macro_path: str, timeout: int = 300) -> CLIResult:
        """Явный совместимый запуск макроса формы `/projmacros`.

        **Форма не работает на живом SimInTech** (замер 06.10.2026, проба H):
        макрос не исполнился (файл-маркер не появился), а процесс `mmain.exe`
        остался живым - воспроизведён таймаут, ради которого заведён issue
        #13. Статус формы - `unverified`; результат не выдаётся за
        проверенный, к ответу добавляется предупреждение. Рабочие формы:
        `run_macro_file` (`/macros`) и headless-исполнитель.
        """
        macro_abs = str(Path(macro_path).absolute())
        argv = build_project_macro_command(self.mmain_path, macro_abs)
        result = self.run_sync(*self._builder_args(argv), timeout=timeout)
        return self._with_warnings(result, (PROJMACROS_WARNING,))

    # ─── Работа с макросами ────────────────────────────────────────

    def run_macro_file(self, macro_path: str, timeout: int = 300) -> CLIResult:
        """Запустить файл макроса SimInTech (`/macros`).

        Форма подтверждена замером 06.10.2026 (проба F): макрос исполнился,
        процесс `mmain.exe` поднят и остался жить (завершает его сам макрос -
        `closeapp` - или вызывающий). Headless-фасад держит процесс в своей
        Job/группе и подтверждает очистку дерева.
        """
        macro_abs = str(Path(macro_path).absolute())
        argv = build_macro_command(self.mmain_path, macro_abs)
        return self.run_sync(*self._builder_args(argv), timeout=timeout)

    def run_macro(self, macro_content: str, timeout: int = 300) -> CLIResult:
        """Запустить произвольный макрос (создаёт временный файл)."""
        data, _encoding = encode_macro_text(macro_content)
        fd, tmp_path = tempfile.mkstemp(suffix=".txt")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            return self.run_macro_file(tmp_path, timeout=timeout)
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    def _resolve_starter_path(self) -> str:
        """Путь к `mstarter.exe` - соседу `mmain.exe` в поставке.

        Отдельного env-поиска нет: mstarter двигается вместе с поставкой, а
        чужой каталог смешал бы версии инструментов из разных сборок.
        """
        candidate = Path(self.mmain_path).parent / "mstarter.exe"
        if candidate.exists():
            return str(candidate)
        raise FileNotFoundError(
            f"mstarter.exe не найден рядом с mmain.exe: {candidate}")

    def run_macro_via_starter(self, macro_path: str,
                              timeout: int = 300) -> CLIResult:
        """Совместимый режим: передать макрос через `mstarter` (форма #13).

        Команда - `mstarter.exe macros "<файл>"`: mstarter передаёт
        `mmain.exe "macros" "<файл>"` и завершается сразу (замер 06.10.2026,
        поставка 2.26.6.23: возврат за 0.06 с, rc=0), а макрос исполняется в
        поднятом экземпляре.

        Границы формы:

        * **не «в уже работающий экземпляр»**: при живом COM-экземпляре
          запуск поднял второй процесс `mmain.exe` (проба G);
        * **`rc` - не исход макроса**: mstarter завершается до исполнения, и
          ошибка в макросе снаружи не видна (проба C: rc=0, файла нет);
        * **процесс остаётся жить** после макроса; завершает его сам макрос
          (`closeapp`) или вызывающий.

        Поэтому метод возвращает предупреждение и `unverified` в `result`:
        mstarter не даёт владения деревом процессов и не доказывает эффект.
        Штатный путь - `run_macro_file`/headless-исполнитель.
        """
        macro_abs = str(Path(macro_path).absolute())
        validate_path_arg(macro_abs, "macro_path")
        try:
            starter = self._resolve_starter_path()
        except FileNotFoundError as exc:
            operation = OperationResult(
                method="run_macro_via_starter",
                effect_status=EffectStatus.FAILED,
                error=str(exc),
                warnings=(MSTARTER_COMPAT_WARNING,),
            )
            return CLIResult(
                success=False,
                message=str(exc),
                result=operation,
                warnings=operation.warnings,
            )
        return self._execute_argv(
            [starter, "macros", macro_abs],
            timeout=timeout,
            method="run_macro_via_starter",
            context=f"run_macro_via_starter:{Path(macro_abs).name}",
            source_name=macro_abs,
            warnings=(MSTARTER_COMPAT_WARNING,),
            preflight_path=starter,
            success_message="Задание передано (исход макроса - по его эффектам)",
            exit_message="mstarter завершился с кодом {code}",
            timeout_message=(
                f"Тайм-аут ({timeout:g}с): mstarter не завершился вовремя"),
            missing_message=f"mstarter.exe не найден: {starter}",
            label="mstarter",
        )

    # ─── Работа с Linux/Wine ────────────────────────────────────────

    def run_with_wine(self, *args: str, timeout: int = 300) -> CLIResult:
        """Запустить mmain.exe через Wine (для Linux без WSL)."""
        cmd = ["wine", self.mmain_path]
        if self.silent:
            cmd.append(SILENT_MODE)
        cmd.extend(args)
        if self._is_real_launch() and shutil.which("wine") is None:
            message = (
                "Wine не найден. Установите wine для запуска "
                "mmain.exe под Linux."
            )
            operation = OperationResult(
                method="run_with_wine",
                effect_status=EffectStatus.FAILED,
                error=message,
            )
            return CLIResult(success=False, message=message, result=operation)
        return self._execute_argv(
            cmd,
            timeout=timeout,
            method="run_with_wine",
            context="run_with_wine",
            env={"WINEDLLOVERRIDES": "winemenubuilder.exe=d"},
            success_message="Wine mmain.exe завершился с кодом 0",
            exit_message="Wine mmain.exe завершился с кодом {code}",
            timeout_message=f"Тайм-аут Wine ({timeout:g}с)",
            missing_message=(
                "Wine не найден. Установите wine для запуска "
                "mmain.exe под Linux."
            ),
            label="Wine mmain.exe",
        )
