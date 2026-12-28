"""Управляемый запуск собственного процесса SimInTech.

Единственный модуль headless-ядра, импортирующий `subprocess` и запускающий
процессы. На Windows процесс создаётся приостановленным (`CREATE_SUSPENDED`),
включается в Job Object с `KILL_ON_JOB_CLOSE` до возобновления и только
затем возобновляется. При отказе включения в Job завершается лишь
собственный приостановленный процесс, а запуск отвергается. На POSIX аналог
Job - отдельная группа процессов (`start_new_session`).

Управление деревом идёт только через собственный хэндл Job (или группу
процессов) и никогда по имени `mmain.exe`, одному PID или совпадению
командной строки. Штатный выход дополняется ограниченным ожиданием,
завершением своей Job при живом потомке и подтверждением исчезновения
дерева. Внешние вызовы Windows (kernel32) и фабрика процессов подменяются
в тестах.
"""

from __future__ import annotations

import math
import ntpath
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Mapping,
    Optional,
    Protocol,
    Tuple,
    cast,
)

from simintech_api.utils import job_object

from .args import decode_output
from .errors import CliValidationError, CleanupError, ProcessLaunchError
from .protocol import CleanupStatus, PhaseTimings

#: Флаг Win32: создать процесс приостановленным до включения в Job.
CREATE_SUSPENDED = 0x00000004
#: Флаг Win32: своя группа процессов (совместимо с прежним движком).
CREATE_NEW_PROCESS_GROUP = 0x00000200
DEFAULT_STREAM_LIMIT_BYTES = 1024 * 1024
DEFAULT_POLL_INTERVAL_S = 0.01
_POSIX_SIGTERM = int(getattr(signal, "SIGTERM", 15))
_POSIX_SIGKILL = int(getattr(signal, "SIGKILL", 9))
_IDENTITY_TIME_TOLERANCE = 0.001

_ERROR_MODE_SET = False


class MonotonicDeadline:
    """Общий монотонный дедлайн операции и пределы отдельных фаз."""

    def __init__(
        self,
        timeout_s: float,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        value = float(timeout_s)
        if not math.isfinite(value) or value < 0:
            raise CliValidationError(
                f"timeout_s: ожидается конечное неотрицательное число, "
                f"получено {timeout_s!r}")
        self.timeout_s = value
        self.clock = clock
        self.started_at = float(clock())
        self.deadline_at = self.started_at + value

    def remaining(self) -> float:
        return max(0.0, self.deadline_at - float(self.clock()))

    def expired(self) -> bool:
        return float(self.clock()) >= self.deadline_at

    def phase_remaining(self, phase_limit_s: Optional[float]) -> float:
        """Остаток до общего дедлайна с учётом предела фазы."""
        remaining = self.remaining()
        if phase_limit_s is None:
            return remaining
        limit = float(phase_limit_s)
        if not math.isfinite(limit) or limit < 0:
            raise CliValidationError(
                f"phase_limit_s: ожидается конечное неотрицательное число, "
                f"получено {phase_limit_s!r}")
        return min(remaining, limit)


def _normalize_executable(path: str) -> str:
    """Нормализация пути исполняемого файла без привязки к хосту."""
    windows_style = (
        path.startswith("\\\\")
        or (len(path) >= 2 and path[1] == ":")
        or "\\" in path
    )
    if sys.platform == "win32" or windows_style:
        return ntpath.normcase(path)
    return os.path.normcase(path)


@dataclass(frozen=True)
class ProcessIdentity:
    """Идентичность собственного процесса для диагностики и сверки."""

    pid: int
    created_at: Optional[float]
    executable: str = ""
    job_id: Optional[str] = None

    def matches(self, other: "ProcessIdentity") -> bool:
        """Тот ли это процесс (PID мог быть переиспользован ОС).

        Доказательством служит время создания процесса: без него совпадение
        одного PID или пути к `mmain.exe` не отличает свой процесс от чужого,
        переиспользовавшего PID. Путь, если он задан у ожидаемой
        идентичности, сравнивается дополнительно.
        """
        if self.pid != other.pid:
            return False
        if self.created_at is None or other.created_at is None:
            return False
        if abs(float(self.created_at) - float(other.created_at)) > (
                _IDENTITY_TIME_TOLERANCE):
            return False
        if self.executable:
            if not other.executable:
                return False
            if _normalize_executable(
                    self.executable) != _normalize_executable(
                        other.executable):
                return False
        return True


@dataclass(frozen=True)
class SpawnRequest:
    """Параметры одного запуска собственного процесса."""

    argv: Tuple[str, ...]
    cwd: Optional[str] = None
    env: Optional[Mapping[str, str]] = None
    timeout_s: float = 300.0
    terminate_grace_s: float = 5.0
    stdout_limit_bytes: int = DEFAULT_STREAM_LIMIT_BYTES
    stderr_limit_bytes: int = DEFAULT_STREAM_LIMIT_BYTES
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S
    phase_timeouts: Mapping[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        argv = tuple(self.argv)
        if not argv:
            raise CliValidationError("argv: пустой список аргументов")
        for item in argv:
            if not isinstance(item, str) or not item:
                raise CliValidationError(
                    f"argv: ожидаются непустые строки, получено {item!r}")
        object.__setattr__(self, "argv", argv)
        for name in ("timeout_s", "poll_interval_s"):
            value = float(getattr(self, name))
            if not math.isfinite(value) or value <= 0:
                raise CliValidationError(
                    f"{name}: ожидается конечное положительное число, "
                    f"получено {getattr(self, name)!r}")
        value = float(self.terminate_grace_s)
        if not math.isfinite(value) or value < 0:
            raise CliValidationError(
                f"terminate_grace_s: ожидается конечное неотрицательное "
                f"число, получено {self.terminate_grace_s!r}")
        for name in ("stdout_limit_bytes", "stderr_limit_bytes"):
            value_int = int(getattr(self, name))
            if value_int < 0:
                raise CliValidationError(
                    f"{name}: отрицательный лимит {value_int}")
        for phase, limit in self.phase_timeouts.items():
            number = float(limit)
            if not math.isfinite(number) or number < 0:
                raise CliValidationError(
                    f"phase_timeouts[{phase!r}]: ожидается конечное "
                    f"неотрицательное число, получено {limit!r}")


@dataclass(frozen=True)
class PumpResult:
    """Собранные ограниченные потоки stdout/stderr."""

    stdout: bytes = b""
    stderr: bytes = b""
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    stdout_total_bytes: int = 0
    stderr_total_bytes: int = 0
    finished: bool = True


class _Channel:
    """Накопитель одного потока с лимитом и подсчётом отброшенного."""

    def __init__(self, limit: int, chunk_size: int) -> None:
        self.limit = limit
        self.chunk_size = chunk_size
        self.buffer = bytearray()
        self.truncated = False
        self.total = 0

    def feed(self, data: bytes) -> None:
        self.total += len(data)
        if len(self.buffer) >= self.limit:
            self.truncated = True
            return
        room = self.limit - len(self.buffer)
        if len(data) <= room:
            self.buffer.extend(data)
        else:
            self.buffer.extend(data[:room])
            self.truncated = True


class BoundedStreamPump:
    """Параллельное чтение stdout/stderr с лимитами и раздельными логами.

    Потоки читаются в отдельных потоках одновременно: заполненный канал не
    останавливает процесс и не даёт дедлока. После достижения лимита данные
    продолжают вычитываться и отбрасываться до EOF.
    """

    def __init__(
        self,
        stdout: Optional[Any],
        stderr: Optional[Any],
        *,
        stdout_limit_bytes: int = DEFAULT_STREAM_LIMIT_BYTES,
        stderr_limit_bytes: int = DEFAULT_STREAM_LIMIT_BYTES,
        chunk_size: int = 65536,
    ) -> None:
        if stdout_limit_bytes < 0 or stderr_limit_bytes < 0:
            raise ValueError("лимит потока не может быть отрицательным")
        if chunk_size <= 0:
            raise ValueError("размер порции должен быть положительным")
        self._channels: Dict[str, _Channel] = {
            "stdout": _Channel(stdout_limit_bytes, chunk_size),
            "stderr": _Channel(stderr_limit_bytes, chunk_size),
        }
        self._streams: Dict[str, Optional[Any]] = {
            "stdout": stdout,
            "stderr": stderr,
        }
        self._threads: List[threading.Thread] = []
        self._lock = threading.Lock()
        self._started = False
        self._chunk_size = chunk_size

    def start(self) -> "BoundedStreamPump":
        if self._started:
            return self
        self._started = True
        for name in ("stdout", "stderr"):
            stream = self._streams[name]
            if stream is None:
                continue
            thread = threading.Thread(
                target=self._pump,
                args=(name, stream),
                name=f"headless-pump-{name}",
                daemon=True,
            )
            self._threads.append(thread)
            thread.start()
        return self

    def _pump(self, name: str, stream: Any) -> None:
        channel = self._channels[name]
        while True:
            try:
                chunk = stream.read(channel.chunk_size)
            except (OSError, ValueError, EOFError):
                break
            except Exception:                                  # noqa: BLE001
                break
            if not chunk:
                break
            if isinstance(chunk, str):
                data = chunk.encode("utf-8", errors="replace")
            else:
                data = bytes(chunk)
            if not data:
                break
            with self._lock:
                channel.feed(data)

    def wait(self, timeout: Optional[float] = None) -> PumpResult:
        """Дождаться EOF потоков и вернуть результат чтения."""
        if not self._started:
            return self.result()
        if timeout is None:
            for thread in self._threads:
                thread.join()
        else:
            deadline = time.monotonic() + max(0.0, float(timeout))
            for thread in self._threads:
                thread.join(max(0.0, deadline - time.monotonic()))
        finished = all(not thread.is_alive() for thread in self._threads)
        return self.result(finished=finished)

    def result(self, *, finished: Optional[bool] = None) -> PumpResult:
        with self._lock:
            stdout = bytes(self._channels["stdout"].buffer)
            stderr = bytes(self._channels["stderr"].buffer)
            out_truncated = self._channels["stdout"].truncated
            err_truncated = self._channels["stderr"].truncated
            out_total = self._channels["stdout"].total
            err_total = self._channels["stderr"].total
        if finished is None:
            finished = all(not thread.is_alive() for thread in self._threads)
        return PumpResult(
            stdout=stdout,
            stderr=stderr,
            stdout_truncated=out_truncated,
            stderr_truncated=err_truncated,
            stdout_total_bytes=out_total,
            stderr_total_bytes=err_total,
            finished=finished,
        )


class RawProcess(Protocol):
    """Сырой процесс, созданный фабрикой (подменяемой в тестах)."""

    pid: int
    native_handle: Optional[int]
    stdout: Optional[Any]
    stderr: Optional[Any]

    def poll(self) -> Optional[int]:
        ...

    def close(self) -> None:
        ...


class ProcessFactory(Protocol):
    """Фабрика запуска сырого процесса."""

    def spawn(self, request: SpawnRequest, *, suspended: bool) -> RawProcess:
        ...


class _PopenRawProcess:
    """Адаптер `subprocess.Popen` к `RawProcess`."""

    def __init__(self, proc: "subprocess.Popen[bytes]", platform: str) -> None:
        self._proc = proc
        self.pid = int(proc.pid)
        self._platform = platform
        handle = getattr(proc, "_handle", None) if platform == "win32" else None
        self.native_handle = int(handle) if handle else None
        self.stdout = proc.stdout
        self.stderr = proc.stderr

    def poll(self) -> Optional[int]:
        code = self._proc.poll()
        return None if code is None else int(code)

    def terminate_suspended(self) -> None:
        """Завершить собственный только что созданный процесс по его Popen."""
        self._proc.kill()

    def close(self) -> None:
        self._close(close_streams=True)

    def close_detached(self) -> None:
        """Закрыть процесс, не блокируясь на буферизованных потоках.

        Используется, когда читатель потока ещё ждёт EOF от потомка,
        удерживающего канал: `BufferedReader.close()` из управляющего
        потока ждал бы конца чтения и растягивал бы тайм-аут.
        """
        self._close(close_streams=False)

    def _close(self, *, close_streams: bool) -> None:
        if close_streams:
            for stream in (self.stdout, self.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:                              # noqa: BLE001
                        pass
        if self._proc.returncode is None:
            try:
                self._proc.wait(timeout=0.1)
            except Exception:                                  # noqa: BLE001
                pass


class SubprocessProcessFactory:
    """Реальная фабрика: `Popen` списком без оболочки."""

    def __init__(self, *, platform: Optional[str] = None) -> None:
        self.platform = platform or sys.platform

    def spawn(self, request: SpawnRequest, *, suspended: bool) -> RawProcess:
        if self.platform == "win32":
            _set_windows_error_mode()
        kwargs: Dict[str, Any] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "stdin": subprocess.DEVNULL,
            "cwd": request.cwd,
        }
        if request.env is not None:
            kwargs["env"] = dict(request.env)
        if self.platform == "win32":
            flags = CREATE_NEW_PROCESS_GROUP
            if suspended:
                flags |= CREATE_SUSPENDED
            kwargs["creationflags"] = flags
        else:
            kwargs["start_new_session"] = True
        try:
            proc = cast(
                "subprocess.Popen[bytes]",
                subprocess.Popen(list(request.argv), **kwargs))
        except OSError as exc:
            raise ProcessLaunchError(
                f"не удалось запустить {request.argv[0]!r}: "
                f"{type(exc).__name__}: {exc}") from exc
        return _PopenRawProcess(proc, self.platform)


def _set_windows_error_mode() -> None:
    """Подавить окна WER и критические ошибки для дочерних процессов."""
    global _ERROR_MODE_SET
    if sys.platform != "win32" or _ERROR_MODE_SET:
        return
    try:
        import ctypes

        windll: Any = getattr(ctypes, "windll", None)
        if windll is None:
            return
        windll.kernel32.SetErrorMode(0x0001 | 0x0002 | 0x8000)
        _ERROR_MODE_SET = True
    except Exception:                                          # noqa: BLE001
        pass


class Kernel32Api(Protocol):
    """Подменяемый фасад Win32-операций над Job и процессом."""

    def create_job(self) -> Tuple[Optional[int], int]:
        ...

    def assign_process(
        self, job_handle: int, process_handle: int
    ) -> Tuple[bool, int]:
        ...

    def resume_process(self, pid: int) -> Tuple[bool, int]:
        ...

    def terminate_job(
        self, job_handle: int, exit_code: int = 1
    ) -> Tuple[bool, int]:
        ...

    def wait_job_empty(self, job_handle: int, timeout_s: float) -> bool:
        ...

    def open_process(self, pid: int) -> Tuple[Optional[int], int]:
        ...

    def terminate_process_handle(
        self, process_handle: int, exit_code: int = 1
    ) -> Tuple[bool, int]:
        ...

    def process_identity(
        self, pid: int
    ) -> Optional[Tuple[Optional[float], str]]:
        ...

    def is_process_alive(self, pid: int) -> bool:
        ...

    def close_handle(self, handle: int) -> None:
        ...


class CtypesKernel32:
    """Реальный адаптер Win32-вызовов через `utils.job_object`."""

    def create_job(self) -> Tuple[Optional[int], int]:
        return job_object.create_kill_on_close_job()

    def assign_process(
        self, job_handle: int, process_handle: int
    ) -> Tuple[bool, int]:
        return job_object.assign_process_handle(job_handle, process_handle)

    def resume_process(self, pid: int) -> Tuple[bool, int]:
        return job_object.resume_process(pid)

    def terminate_job(
        self, job_handle: int, exit_code: int = 1
    ) -> Tuple[bool, int]:
        return job_object.terminate_job(job_handle, exit_code)

    def wait_job_empty(self, job_handle: int, timeout_s: float) -> bool:
        return job_object.wait_for_job_empty(job_handle, timeout_s)

    def open_process(self, pid: int) -> Tuple[Optional[int], int]:
        access = (job_object._PROCESS_SET_QUOTA
                  | job_object._PROCESS_TERMINATE
                  | job_object._PROCESS_QUERY_LIMITED_INFORMATION)
        return job_object.open_process_handle(pid, access)

    def terminate_process_handle(
        self, process_handle: int, exit_code: int = 1
    ) -> Tuple[bool, int]:
        return job_object.terminate_process_handle(process_handle, exit_code)

    def process_identity(
        self, pid: int
    ) -> Optional[Tuple[Optional[float], str]]:
        handle, _ = job_object.open_process_handle(
            pid, job_object._PROCESS_QUERY_LIMITED_INFORMATION)
        if not handle:
            return None
        try:
            return job_object.process_identity_handle(handle)
        finally:
            job_object.close_handle(handle)

    def is_process_alive(self, pid: int) -> bool:
        return job_object.is_process_alive(pid)

    def close_handle(self, handle: int) -> None:
        job_object.close_handle(handle)


class JobObject:
    """Обёртка над Job Object с `KILL_ON_JOB_CLOSE` до запуска процесса.

    Создаётся до старта процесса, включает собственный (приостановленный)
    процесс, завершает и ждёт исчезновения только своего дерева. Хэндл
    закрывается после подтверждения исчезновения (или при отказе запуска).
    """

    def __init__(self, kernel32: Optional[Kernel32Api] = None) -> None:
        self._kernel32: Kernel32Api = (
            kernel32 if kernel32 is not None else CtypesKernel32())
        self._handle: Optional[int] = None
        self._create_error = 0

    @property
    def handle(self) -> Optional[int]:
        return self._handle

    @property
    def job_id(self) -> Optional[str]:
        if self._handle is None:
            return None
        return f"job:{int(self._handle):#x}"

    def create(self) -> Tuple[Optional[int], int]:
        if self._handle is not None:
            return self._handle, 0
        handle, error = self._kernel32.create_job()
        self._handle = handle
        self._create_error = error
        return handle, error

    def assign(self, process_handle: int) -> Tuple[bool, int]:
        if self._handle is None:
            return False, self._create_error
        return self._kernel32.assign_process(self._handle, process_handle)

    def resume(self, pid: int) -> Tuple[bool, int]:
        return self._kernel32.resume_process(pid)

    def terminate(self, exit_code: int = 1) -> Tuple[bool, int]:
        if self._handle is None:
            return False, self._create_error
        return self._kernel32.terminate_job(self._handle, exit_code)

    def wait_empty(self, timeout_s: float) -> bool:
        if self._handle is None:
            return False
        return bool(self._kernel32.wait_job_empty(self._handle, timeout_s))

    def close(self) -> None:
        if self._handle is not None:
            handle = self._handle
            self._handle = None
            self._kernel32.close_handle(handle)


@dataclass(frozen=True)
class ProcessOutcome:
    """Итог запуска собственного процесса и его очистки."""

    identity: Optional[ProcessIdentity] = None
    returncode: Optional[int] = None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    cancelled: bool = False
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    cleanup_status: CleanupStatus = CleanupStatus.NOT_REQUIRED
    cleanup_error: str = ""
    duration_s: float = 0.0
    timings: PhaseTimings = field(default_factory=PhaseTimings)
    warnings: Tuple[str, ...] = ()

    @property
    def cleanup_confirmed(self) -> bool:
        return self.cleanup_status in (
            CleanupStatus.CONFIRMED, CleanupStatus.NOT_REQUIRED)


def _mark_cleanup_unknown(exc: BaseException, message: str) -> None:
    """Отметить исключение после запуска как недоказанную очистку."""
    try:
        setattr(exc, "cleanup_status", CleanupStatus.UNKNOWN)
        setattr(exc, "cleanup_error", message)
        setattr(exc, "process_started", True)
    except Exception:                                          # noqa: BLE001
        pass


def _is_cancelled(token: Optional[Any]) -> bool:
    if token is None:
        return False
    checker = getattr(token, "is_set", None)
    if callable(checker):
        return bool(checker())
    if callable(token):
        return bool(token())
    return bool(token)


def _posix_process_identity(
    pid: int,
) -> Optional[Tuple[Optional[float], str]]:
    """Идентичность процесса из `/proc` (POSIX): время старта и путь."""
    executable = ""
    try:
        executable = os.readlink(f"/proc/{pid}/exe")
    except OSError:
        executable = ""
    created_at: Optional[float] = None
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8",
                  errors="replace") as handle:
            stat_text = handle.read()
        tail = stat_text.rsplit(")", 1)[1].split()
        start_ticks = float(tail[19])
        sysconf = getattr(os, "sysconf", None)
        if sysconf is None:
            raise OSError("/proc недоступен")
        clock_ticks = float(sysconf("SC_CLK_TCK"))
        boot_time = 0.0
        with open("/proc/stat", encoding="utf-8",
                  errors="replace") as handle:
            for line in handle:
                if line.startswith("btime "):
                    boot_time = float(line.split()[1])
                    break
        created_at = boot_time + start_ticks / clock_ticks
    except (OSError, ValueError, IndexError):
        created_at = None
    if created_at is None and not executable:
        return None
    return created_at, executable


class ProcessRunner:
    """Запуск процесса с Job/группой, ограниченными логами и очисткой."""

    def __init__(
        self,
        *,
        platform: Optional[str] = None,
        kernel32: Optional[Kernel32Api] = None,
        process_factory: Optional[ProcessFactory] = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        identity_provider: Optional[
            Callable[[int], Optional[Tuple[Optional[float], str]]]
        ] = None,
        group_kill: Optional[Callable[[int, int], None]] = None,
        group_alive: Optional[Callable[[int], bool]] = None,
    ) -> None:
        if platform is None:
            platform = "win32" if kernel32 is not None else sys.platform
        self.platform = platform
        self.is_windows = platform == "win32"
        if self.is_windows and kernel32 is None:
            kernel32 = CtypesKernel32()
        self.kernel32: Optional[Kernel32Api] = kernel32
        self.process_factory: ProcessFactory = (
            process_factory
            if process_factory is not None
            else SubprocessProcessFactory(platform=platform)
        )
        self._clock = clock
        self._sleep = sleep
        self._identity_provider = (
            identity_provider
            if identity_provider is not None
            else self._default_identity
        )
        self._group_kill = group_kill or self._default_group_kill
        self._group_alive = group_alive or self._default_group_alive

    def _default_identity(
        self, pid: int
    ) -> Optional[Tuple[Optional[float], str]]:
        if self.is_windows:
            if self.kernel32 is None:
                return None
            return self.kernel32.process_identity(pid)
        return _posix_process_identity(pid)

    @staticmethod
    def _default_group_kill(pgid: int, sig: int) -> None:
        killer = getattr(os, "killpg", None)
        if killer is None:
            raise ProcessLaunchError(
                "групповое завершение доступно только на POSIX")
        killer(pgid, sig)

    def _default_group_alive(self, pgid: int) -> bool:
        probe = getattr(os, "killpg", None)
        if probe is None:
            return False
        try:
            probe(pgid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
        return True

    def run(
        self,
        request: SpawnRequest,
        *,
        cancel: Optional[Any] = None,
        deadline: Optional[MonotonicDeadline] = None,
    ) -> ProcessOutcome:
        """Запустить процесс и вернуть итог с подтверждённой очисткой.

        Тайм-аут и отмена не исключение, а поля исхода (`timed_out`,
        `cancelled`): вызывающий обязан записать итог в журнал. Отказ
        подготовки Job/возобновления поднимает `ProcessLaunchError`, при этом
        собственный приостановленный процесс завершается до отказа.
        """
        started = float(self._clock())
        deadline_obj = (
            deadline
            if deadline is not None
            else MonotonicDeadline(request.timeout_s, clock=self._clock)
        )
        warnings: List[str] = []
        job: Optional[JobObject] = None
        raw: Optional[RawProcess] = None
        pump: Optional[BoundedStreamPump] = None
        pump_finished = True
        identity: Optional[ProcessIdentity] = None
        state: Dict[str, bool] = {
            "spawned": False,
            "assigned": False,
            "handled": False,
        }
        settled = False
        cleanup_status = CleanupStatus.NOT_STARTED
        cleanup_error = ""
        prepare_start = self._clock()
        timings = PhaseTimings()
        if self.is_windows:
            if self.kernel32 is None:
                raise ProcessLaunchError("kernel32 не задан для Windows")
            job = JobObject(self.kernel32)
            handle, job_error = job.create()
            if not handle:
                raise ProcessLaunchError(
                    f"не удалось создать Job Object с KILL_ON_JOB_CLOSE "
                    f"(код {job_error})")
        prepare_s = float(self._clock()) - float(prepare_start)
        try:
            try:
                raw = self.process_factory.spawn(
                    request, suspended=self.is_windows)
            except ProcessLaunchError:
                raise
            except Exception as exc:                           # noqa: BLE001
                raise ProcessLaunchError(
                    f"не удалось запустить {request.argv[0]!r}: "
                    f"{type(exc).__name__}: {exc}") from exc
            state["spawned"] = True
            job_id: Optional[str] = None
            if self.is_windows:
                assert self.kernel32 is not None
                assert job is not None
                assert job.handle is not None
                job_id = job.job_id
                self._assign_windows_process(
                    raw, job, request, warnings, state)
                # Идентичность читается, пока собственный процесс ещё
                # приостановлен и не успел завершиться или отдать PID
                # другому процессу.
                identity = self._capture_identity(raw.pid, job_id)
                self._resume_windows_process(
                    raw, job, request, warnings, state)
            else:
                job_id = f"pgid:{int(raw.pid)}"
                identity = self._capture_identity(raw.pid, job_id)
            pump = BoundedStreamPump(
                raw.stdout,
                raw.stderr,
                stdout_limit_bytes=request.stdout_limit_bytes,
                stderr_limit_bytes=request.stderr_limit_bytes,
            ).start()
            run_start = self._clock()
            run_limit = request.phase_timeouts.get("run")
            timed_out = False
            cancelled = False
            returncode: Optional[int] = None
            while True:
                returncode = raw.poll()
                if returncode is not None:
                    break
                if _is_cancelled(cancel):
                    cancelled = True
                    break
                if deadline_obj.expired():
                    timed_out = True
                    break
                if run_limit is not None:
                    if (float(self._clock()) - float(run_start)) >= float(
                            run_limit):
                        timed_out = True
                        break
                remaining = deadline_obj.remaining()
                if run_limit is not None:
                    elapsed = float(self._clock()) - float(run_start)
                    remaining = min(remaining, max(
                        0.0, float(run_limit) - elapsed))
                if remaining <= 0:
                    timed_out = True
                    break
                self._sleep(min(request.poll_interval_s, remaining))
            run_s = float(self._clock()) - float(run_start)
            exit_start = self._clock()
            if timed_out or cancelled:
                if timed_out:
                    warnings.append(
                        f"тайм-аут {request.timeout_s:g} с: процесс не "
                        f"завершился за отведённое время")
                if cancelled:
                    warnings.append("запуск отменён: процесс завершён")
                cleanup_status, cleanup_error = self._terminate_tree(
                    raw, job, identity, request, warnings)
                returncode = raw.poll()
            else:
                cleanup_status, cleanup_error = self._confirm_or_cleanup_tree(
                    raw, job, identity, request, warnings)
            exit_s = float(self._clock()) - float(exit_start)
            cleanup_start = self._clock()
            pump_result = self._finish_pump(
                pump, raw, request, warnings)
            pump_finished = bool(pump_result.finished)
            cleanup_s = float(self._clock()) - float(cleanup_start)
            if cleanup_status is CleanupStatus.NOT_STARTED:
                cleanup_status = CleanupStatus.CONFIRMED
            duration_s = float(self._clock()) - float(started)
            timings = PhaseTimings(
                prepare_s=prepare_s,
                ready_s=0.0,
                run_s=run_s,
                save_s=0.0,
                exit_s=exit_s,
                cleanup_s=cleanup_s,
                total_s=duration_s,
            )
            outcome = ProcessOutcome(
                identity=identity,
                returncode=returncode,
                stdout=decode_output(pump_result.stdout),
                stderr=decode_output(pump_result.stderr),
                timed_out=timed_out,
                cancelled=cancelled,
                stdout_truncated=(
                    pump_result.stdout_truncated or not pump_finished),
                stderr_truncated=(
                    pump_result.stderr_truncated or not pump_finished),
                cleanup_status=cleanup_status,
                cleanup_error=cleanup_error,
                duration_s=duration_s,
                timings=timings,
                warnings=tuple(warnings),
            )
            settled = True
            return outcome
        except BaseException as exc:
            if not settled and state["spawned"]:
                if (raw is not None and not state["handled"]):
                    self._emergency_cleanup(
                        raw, job, identity, request, warnings,
                        assigned=state["assigned"])
                if not isinstance(exc, (CleanupError, ProcessLaunchError)):
                    _mark_cleanup_unknown(
                        exc,
                        "исключение после запуска процесса: очистка не "
                        f"подтверждена ({type(exc).__name__})")
            raise
        finally:
            if pump is not None:
                final_pump = pump.wait(timeout=0.1)
                pump_finished = bool(final_pump.finished)
            if raw is not None:
                try:
                    if pump is not None and not pump_finished:
                        detacher = getattr(raw, "close_detached", None)
                        if callable(detacher):
                            detacher()
                        else:
                            raw.close()
                    else:
                        raw.close()
                except Exception:                              # noqa: BLE001
                    pass
            if job is not None:
                try:
                    job.close()
                except Exception:                              # noqa: BLE001
                    pass

    def _emergency_cleanup(
        self,
        raw: RawProcess,
        job: Optional[JobObject],
        identity: Optional[ProcessIdentity],
        request: SpawnRequest,
        warnings: List[str],
        *,
        assigned: bool,
    ) -> None:
        """Убрать своё дерево при исключении после старта процесса."""
        if self.is_windows:
            if assigned and job is not None and job.handle is not None:
                try:
                    job.terminate(1)
                    job.wait_empty(request.terminate_grace_s)
                except Exception:                              # noqa: BLE001
                    pass
            else:
                self._terminate_own_suspended(raw, request)
            return
        try:
            if not self._group_alive(raw.pid):
                return
            allowed = True
            if identity is not None:
                allowed, reason = self._posix_signal_allowed(raw, identity)
                if not allowed:
                    warnings.append(f"аварийная очистка: {reason}")
            if allowed:
                self._group_kill(raw.pid, _POSIX_SIGKILL)
                self._wait_posix_gone(
                    raw, raw.pid, request.terminate_grace_s)
        except Exception:                                  # noqa: BLE001
            pass

    def _terminate_own_suspended(
        self, raw: RawProcess, request: SpawnRequest
    ) -> bool:
        """Завершить собственный приостановленный процесс без чужого PID."""
        if self.kernel32 is None:
            return False
        terminated = False
        if raw.native_handle is not None:
            ok, _ = self.kernel32.terminate_process_handle(
                raw.native_handle, 1)
            terminated = bool(ok)
        if not terminated:
            terminator = getattr(raw, "terminate_suspended", None)
            if not callable(terminator):
                terminator = getattr(raw, "kill", None)
            if callable(terminator):
                try:
                    terminator()
                    terminated = True
                except Exception:                              # noqa: BLE001
                    terminated = False
        if not terminated:
            return False
        return self._wait_own_suspended_exit(raw, request.terminate_grace_s)

    def _assign_windows_process(
        self,
        raw: RawProcess,
        job: JobObject,
        request: SpawnRequest,
        warnings: List[str],
        state: Dict[str, bool],
    ) -> None:
        assert self.kernel32 is not None
        process_handle = raw.native_handle
        opened_handle = False
        if process_handle is None:
            process_handle, open_error = self.kernel32.open_process(raw.pid)
            if not process_handle:
                state["handled"] = True
                if self._terminate_own_suspended(raw, request):
                    raise ProcessLaunchError(
                        f"не удалось открыть собственный процесс PID "
                        f"{raw.pid} для включения в Job (код {open_error}); "
                        f"запуск отвергнут, собственный приостановленный "
                        f"процесс завершён")
                raise CleanupError(
                    f"не удалось открыть собственный процесс PID {raw.pid} "
                    f"для включения в Job (код {open_error}) и завершить "
                    f"его; очистка не подтверждена",
                    cleanup_status=CleanupStatus.UNKNOWN)
            opened_handle = True
        try:
            assigned, assign_error = job.assign(process_handle)
            if not assigned:
                state["handled"] = True
                terminated, term_error = (
                    self.kernel32.terminate_process_handle(
                        process_handle, 1))
                exited = self._wait_own_suspended_exit(
                    raw, request.terminate_grace_s)
                if not terminated:
                    raise CleanupError(
                        f"не удалось включить процесс в Job Object "
                        f"(код {assign_error}) и завершить собственный "
                        f"приостановленный процесс (код {term_error})",
                        cleanup_status=CleanupStatus.UNKNOWN)
                if not exited:
                    raise CleanupError(
                        f"не удалось включить процесс в Job Object "
                        f"(код {assign_error}); завершение собственного "
                        f"приостановленного процесса не подтверждено",
                        cleanup_status=CleanupStatus.UNKNOWN)
                warnings.append(
                    "процесс не включён в Job; собственный приостановленный "
                    "процесс завершён, запуск отвергнут")
                raise ProcessLaunchError(
                    f"не удалось включить процесс в Job Object "
                    f"(код {assign_error}); запуск отвергнут, собственный "
                    f"приостановленный процесс завершён")
            state["assigned"] = True
        finally:
            if opened_handle:
                self.kernel32.close_handle(process_handle)

    def _resume_windows_process(
        self,
        raw: RawProcess,
        job: JobObject,
        request: SpawnRequest,
        warnings: List[str],
        state: Dict[str, bool],
    ) -> None:
        resumed, resume_error = job.resume(raw.pid)
        if not resumed:
            state["handled"] = True
            _terminated, term_error = job.terminate(1)
            empty = job.wait_empty(request.terminate_grace_s)
            if not empty:
                raise CleanupError(
                    f"процесс не возобновлён (код {resume_error}), а "
                    f"подтвердить исчезновение своей Job не удалось "
                    f"(код завершения {term_error})",
                    cleanup_status=CleanupStatus.UNKNOWN)
            raise ProcessLaunchError(
                f"не удалось возобновить процесс после включения в Job "
                f"(код {resume_error}); собственная Job завершена")

    def _wait_own_suspended_exit(
        self, raw: RawProcess, grace_s: float
    ) -> bool:
        deadline = float(self._clock()) + max(0.0, float(grace_s))
        while raw.poll() is None and float(self._clock()) < deadline:
            self._sleep(0.01)
        return raw.poll() is not None

    def _capture_identity(
        self, pid: int, job_id: Optional[str]
    ) -> ProcessIdentity:
        info = self._identity_provider(pid)
        if info is None:
            return ProcessIdentity(
                pid=pid, created_at=None, executable="", job_id=job_id)
        return ProcessIdentity(
            pid=pid,
            created_at=info[0],
            executable=info[1],
            job_id=job_id,
        )

    def _wait_windows_job_empty(
        self, job: Optional[JobObject], timeout_s: float
    ) -> bool:
        if job is None:
            return False
        return job.wait_empty(timeout_s)

    def _confirm_or_cleanup_tree(
        self,
        raw: RawProcess,
        job: Optional[JobObject],
        identity: ProcessIdentity,
        request: SpawnRequest,
        warnings: List[str],
    ) -> Tuple[CleanupStatus, str]:
        if self.is_windows:
            if self._wait_windows_job_empty(
                    job, request.terminate_grace_s):
                return CleanupStatus.CONFIRMED, ""
            warnings.append(
                "родительский процесс завершился, но в Job остались живые "
                "процессы: завершение своей Job")
            return self._terminate_tree(
                raw, job, identity, request, warnings)
        return self._confirm_or_cleanup_posix(
            raw, identity, request, warnings)

    def _confirm_or_cleanup_posix(
        self,
        raw: RawProcess,
        identity: ProcessIdentity,
        request: SpawnRequest,
        warnings: List[str],
    ) -> Tuple[CleanupStatus, str]:
        pgid = raw.pid
        if not self._group_alive(pgid):
            return CleanupStatus.CONFIRMED, ""
        deadline = float(self._clock()) + max(0.0, request.terminate_grace_s)
        while self._group_alive(pgid) and float(self._clock()) < deadline:
            self._sleep(min(request.poll_interval_s, 0.05))
        if not self._group_alive(pgid):
            return CleanupStatus.CONFIRMED, ""
        warnings.append(
            "родительский процесс завершился, но в группе остались живые "
            "процессы: завершение своей группы")
        return self._terminate_tree(
            raw, None, identity, request, warnings)

    def _terminate_tree(
        self,
        raw: RawProcess,
        job: Optional[JobObject],
        identity: ProcessIdentity,
        request: SpawnRequest,
        warnings: List[str],
    ) -> Tuple[CleanupStatus, str]:
        if self.is_windows:
            if job is None or job.handle is None:
                return CleanupStatus.UNKNOWN, "нет хэндла Job для завершения"
            terminated, error = job.terminate(1)
            if not terminated:
                warnings.append(
                    f"TerminateJobObject вернул отказ (код {error})")
            if self._wait_windows_job_empty(
                    job, request.terminate_grace_s):
                return CleanupStatus.CONFIRMED, ""
            return (
                CleanupStatus.UNKNOWN,
                f"исчезновение процессов Job не подтверждено (код {error})",
            )
        return self._terminate_posix_tree(
            raw, identity, request, warnings)

    def _terminate_posix_tree(
        self,
        raw: RawProcess,
        identity: ProcessIdentity,
        request: SpawnRequest,
        warnings: List[str],
    ) -> Tuple[CleanupStatus, str]:
        pgid = raw.pid
        if not self._group_alive(pgid):
            return CleanupStatus.CONFIRMED, ""
        allowed, reason = self._posix_signal_allowed(raw, identity)
        if not allowed:
            warnings.append(f"сигнал группе не отправлен: {reason}")
            return (
                CleanupStatus.UNKNOWN,
                f"группа процессов не завершена: {reason}",
            )
        try:
            self._group_kill(pgid, _POSIX_SIGTERM)
        except OSError as exc:
            warnings.append(
                f"не удалось послать SIGTERM группе: {type(exc).__name__}")
        if self._wait_posix_gone(raw, pgid, request.terminate_grace_s):
            return CleanupStatus.CONFIRMED, ""
        allowed, reason = self._posix_signal_allowed(raw, identity)
        if not allowed:
            warnings.append(f"SIGKILL группе не отправлен: {reason}")
            return (
                CleanupStatus.UNKNOWN,
                f"группа процессов не завершена: {reason}",
            )
        try:
            self._group_kill(pgid, _POSIX_SIGKILL)
        except OSError as exc:
            return (
                CleanupStatus.UNKNOWN,
                f"не удалось послать SIGKILL группе: {type(exc).__name__}",
            )
        if self._wait_posix_gone(raw, pgid, request.terminate_grace_s):
            return CleanupStatus.CONFIRMED, ""
        return (
            CleanupStatus.UNKNOWN,
            "группа процессов не исчезла после сигнала завершения",
        )

    def _wait_posix_gone(
        self, raw: RawProcess, pgid: int, grace_s: float
    ) -> bool:
        deadline = float(self._clock()) + max(0.0, float(grace_s))
        while True:
            if raw.poll() is not None and not self._group_alive(pgid):
                return True
            if float(self._clock()) >= deadline:
                return False
            self._sleep(min(0.01, max(0.0, deadline - float(self._clock()))))

    def _posix_signal_allowed(
        self, raw: RawProcess, identity: ProcessIdentity
    ) -> Tuple[bool, str]:
        pid = raw.pid
        has_expected = (
            identity.created_at is not None or bool(identity.executable))
        if not has_expected and not self._group_alive(pid):
            return False, "группа процессов уже исчезла"
        current = self._identity_provider(pid)
        if current is not None:
            if has_expected:
                current_identity = ProcessIdentity(
                    pid=pid, created_at=current[0], executable=current[1])
                if not identity.matches(current_identity):
                    return (
                        False,
                        "PID переиспользован другим процессом; чужой "
                        "процесс не тронут",
                    )
            return True, ""
        if raw.poll() is not None:
            # Лидер уже завершился (мы это знаем по своему процессу), а в
            # группе остались его потомки: группа всё ещё наша.
            if not self._group_alive(pid):
                return False, "группа процессов уже исчезла"
            return True, ""
        if has_expected:
            if not self._group_alive(pid):
                return False, "группа процессов уже исчезла"
            return False, "идентичность процесса не читается"
        return True, ""

    def _finish_pump(
        self,
        pump: BoundedStreamPump,
        raw: RawProcess,
        request: SpawnRequest,
        warnings: List[str],
    ) -> PumpResult:
        del raw
        result = pump.wait(timeout=request.terminate_grace_s)
        if not result.finished:
            warnings.append(
                "чтение stdout/stderr не завершилось после очистки: "
                "сохранена прочитанная часть логов")
        return result
