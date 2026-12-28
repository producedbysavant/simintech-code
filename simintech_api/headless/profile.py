"""Аренда общего профиля SimInTech (`ProfileLease` и `ProfileMutex`).

Профиль `%LOCALAPPDATA%\\DCAD` общий у всех экземпляров SimInTech, поэтому
CLI и COM не должны работать одновременно. Межпроцессный замок - именованный
мьютекс `Local\\sitECRT-com-session`, совместимый с раннером sitECRT и
прежним COM-замком MCP. Рядом лежат файл владельца
`%TEMP%\\sitECRT-com-session.owner` (PID) и state json с видом владельца,
PID, временем захвата и opid.

Внутри процесса аренды сериализуются отдельно (CLI с CLI и CLI с COM):
одновременно держать профиль может только один владелец. Захват и
освобождение выполняются в одном потоке: Windows отпускает мьютекс только из
потока-владельца. Занято - немедленный `ProfileBusyError` со сведениями о
держателе (без ожидания 120 с). `WAIT_ABANDONED` даёт предупреждение.
Освобождение из чужого потока - `OwnershipUnknownError`, замок и файлы при
этом остаются. При недоказанной очистке профиль остаётся заблокированным с
диагностикой.
"""

from __future__ import annotations

import importlib
import json
import os
import sys
import tempfile
import threading
import time
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Optional,
    Protocol,
    Sequence,
    Tuple,
    cast,
)

from .args import validate_opid
from .errors import (
    CleanupError,
    CliValidationError,
    HeadlessError,
    OwnershipUnknownError,
    ProfileBusyError,
)

#: Имя замка: ровно эта строка, общая с раннером sitECRT и COM-замком MCP.
MUTEX_NAME = "Local\\sitECRT-com-session"

#: Файл с PID держателя: его читает и раннер, и наш отказ.
OWNER_FILE = os.path.join(
    tempfile.gettempdir(), "sitECRT-com-session.owner")

#: Соседний state json с видом владельца, PID, временем и opid.
STATE_FILE = os.path.join(
    tempfile.gettempdir(), "sitECRT-com-session.state.json")

#: Файл блокировки POSIX-бэкенда (там нет именованных мьютексов Win32).
LOCK_FILE = os.path.join(
    tempfile.gettempdir(), "sitECRT-com-session.lock")

WAIT_OBJECT_0 = 0x0
WAIT_ABANDONED = 0x80
WAIT_TIMEOUT = 0x102


class MutexBackend(Protocol):
    """Подменяемый межпроцессный бэкенд замка профиля."""

    def supported(self) -> bool:
        ...

    def create(self, name: str) -> Optional[int]:
        ...

    def wait(self, handle: int, timeout_ms: int) -> int:
        ...

    def release(self, handle: int) -> bool:
        ...

    def close(self, handle: int) -> None:
        ...


class Win32MutexBackend:
    """Бэкенд именованного мьютекса Win32 (kernel32 подменяется в тестах)."""

    def __init__(
        self,
        kernel32: Optional[Any] = None,
        *,
        platform: Optional[str] = None,
    ) -> None:
        self._platform = platform or sys.platform
        self._kernel32 = kernel32

    def supported(self) -> bool:
        return self._platform == "win32"

    def _api(self) -> Any:
        if self._kernel32 is not None:
            return self._kernel32
        import ctypes

        windll = getattr(ctypes, "windll", None)
        if windll is None:
            raise HeadlessError("Win32: библиотека kernel32 недоступна")
        api = windll.kernel32
        api.CreateMutexW.restype = ctypes.c_void_p
        api.CreateMutexW.argtypes = (
            ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p)
        api.WaitForSingleObject.restype = ctypes.c_uint32
        api.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
        api.ReleaseMutex.restype = ctypes.c_int
        api.ReleaseMutex.argtypes = (ctypes.c_void_p,)
        api.CloseHandle.restype = ctypes.c_int
        api.CloseHandle.argtypes = (ctypes.c_void_p,)
        self._kernel32 = api
        return api

    def create(self, name: str) -> Optional[int]:
        handle: Any = self._api().CreateMutexW(None, False, name)
        if not handle:
            return None
        return int(handle)

    def wait(self, handle: int, timeout_ms: int) -> int:
        return int(self._api().WaitForSingleObject(
            handle, max(0, int(timeout_ms))))

    def release(self, handle: int) -> bool:
        return bool(self._api().ReleaseMutex(handle))

    def close(self, handle: int) -> None:
        self._api().CloseHandle(handle)


class PosixFileMutexBackend:
    """Бэкенд `flock` для POSIX: межпроцессная сериализация без Win32."""

    def __init__(self, lock_file: Optional[str] = None) -> None:
        self._lock_file = lock_file

    @staticmethod
    def _fcntl() -> Any:
        return cast(Any, importlib.import_module("fcntl"))

    def supported(self) -> bool:
        try:
            self._fcntl()
        except ImportError:
            return False
        return True

    def _path(self) -> str:
        return self._lock_file or LOCK_FILE

    def create(self, name: str) -> Optional[int]:
        del name
        try:
            return os.open(self._path(), os.O_CREAT | os.O_RDWR, 0o600)
        except OSError:
            return None

    def wait(self, handle: int, timeout_ms: int) -> int:
        fcntl_mod = self._fcntl()
        deadline = time.monotonic() + max(0, int(timeout_ms)) / 1000.0
        while True:
            try:
                fcntl_mod.flock(
                    handle, fcntl_mod.LOCK_EX | fcntl_mod.LOCK_NB)
                return WAIT_OBJECT_0
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return WAIT_TIMEOUT
                time.sleep(0.01)
            except OSError:
                return WAIT_TIMEOUT

    def release(self, handle: int) -> bool:
        fcntl_mod = self._fcntl()
        try:
            fcntl_mod.flock(handle, fcntl_mod.LOCK_UN)
            return True
        except OSError:
            return False

    def close(self, handle: int) -> None:
        try:
            os.close(handle)
        except OSError:
            pass


def _default_backend() -> MutexBackend:
    if sys.platform == "win32":
        return Win32MutexBackend()
    return PosixFileMutexBackend()


def _atomic_write_text(path: str, text: str, *, encoding: str) -> None:
    directory = os.path.dirname(path) or "."
    tmp_path = os.path.join(
        directory,
        f".{os.path.basename(path)}.{os.getpid()}."
        f"{threading.get_ident()}.tmp",
    )
    try:
        with open(tmp_path, "w", encoding=encoding) as handle:
            handle.write(text)
        os.replace(tmp_path, path)
    except OSError:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise


def _read_owner_pid(path: str) -> Optional[int]:
    try:
        with open(path, encoding="ascii") as handle:
            return int(handle.read().strip())
    except (OSError, ValueError):
        return None


def _read_state_json(path: str) -> Dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return data


def read_owner_state(
    owner_file: Optional[str] = None,
    state_file: Optional[str] = None,
) -> Dict[str, Any]:
    """Прочитать сведения о держателе из файла владельца и state json.

    Возвращает словарь с ключами `holder_pid`, `holder_kind`, `holder_opid`,
    `holder_acquired_at`, `state`. Отсутствующие данные дают `None` или
    пустой словарь: занятость при этом всё равно повод для отказа.
    """
    owner_path = owner_file or OWNER_FILE
    state_path = state_file or STATE_FILE
    pid = _read_owner_pid(owner_path)
    state = _read_state_json(state_path)
    kind = state.get("owner_kind")
    opid = state.get("opid")
    acquired_at = state.get("acquired_at")
    if pid is None and isinstance(state.get("pid"), int):
        pid = int(state["pid"])
    try:
        acquired_float = (
            float(acquired_at) if acquired_at is not None else None)
    except (TypeError, ValueError):
        acquired_float = None
    return {
        "holder_pid": pid,
        "holder_kind": kind if isinstance(kind, str) else None,
        "holder_opid": opid if isinstance(opid, str) else None,
        "holder_acquired_at": acquired_float,
        "state": state,
    }


def holder_pid(owner_file: Optional[str] = None) -> Optional[int]:
    """PID держателя из файла владельца (или из state json), если читается."""
    value: Any = read_owner_state(owner_file=owner_file)["holder_pid"]
    return cast(Optional[int], value)


def check_profile_context(
    *,
    owner_file: Optional[str] = None,
    state_file: Optional[str] = None,
) -> None:
    """Проверить файлы владельца профиля до взятия замка.

    Диагностический `unknown`/`incomplete` после недоказанной очистки
    блокирует новый запуск до сверки: замок и файлы могли остаться от
    прерванного клиента, чей процесс ещё жив.
    """
    info = read_owner_state(owner_file=owner_file, state_file=state_file)
    state = info["state"]
    status = state.get("cleanup_status")
    if status in ("unknown", "incomplete"):
        pid = info["holder_pid"]
        raise OwnershipUnknownError(
            "Владение профилем SimInTech не подтверждено: файлы владельца "
            f"(PID {pid if pid is not None else 'неизвестен'}) указывают "
            f"незавершённую очистку ({status}). Новый запуск заблокирован "
            "до сверки; чужой процесс не тронут.")
    del state, status


def _default_process_lister(platform: str) -> Tuple[int, ...]:
    """PID запущенных mmain.exe через штатный сканер библиотеки (Windows)."""
    if platform != "win32":
        return ()
    try:
        from simintech_api.utils import processes as _processes

        raw = _processes.get_mmain_pids_strict()
    except HeadlessError:
        raise
    except Exception as exc:                                   # noqa: BLE001
        raise OwnershipUnknownError(
            "Не удалось проверить запущенные процессы mmain.exe: "
            f"{type(exc).__name__}: {exc}; владение профилем не "
            "подтверждено") from exc
    if raw is None:
        raise OwnershipUnknownError(
            "Проверка запущенных процессов mmain.exe не дала результата: "
            "владение профилем не подтверждено")
    try:
        return tuple(sorted({int(pid) for pid in raw}))
    except (TypeError, ValueError) as exc:
        raise OwnershipUnknownError(
            "Список процессов mmain.exe не разобран: владение профилем не "
            "подтверждено") from exc


def check_profile_processes(
    *,
    process_lister: Optional[Callable[[], Sequence[int]]] = None,
    platform: Optional[str] = None,
) -> Tuple[int, ...]:
    """Отказать при уже запущенном чужом mmain.exe до старта нового.

    Именованный мьютекс не охватывает запущенный вручную GUI или сироту
    упавшего держателя, поэтому профиль проверяется отдельно. Чужой процесс
    не завершается и не подключается: конфликт даёт `ProfileBusyError`, а
    невозможность проверки: `OwnershipUnknownError`.
    """
    effective_platform = platform if platform is not None else sys.platform
    if process_lister is None:
        try:
            pids = _default_process_lister(effective_platform)
        except OwnershipUnknownError:
            raise
    else:
        try:
            raw = process_lister()
        except HeadlessError:
            raise
        except Exception as exc:                               # noqa: BLE001
            raise OwnershipUnknownError(
                "Не удалось проверить запущенные процессы mmain.exe: "
                f"{type(exc).__name__}: {exc}; владение профилем не "
                "подтверждено") from exc
        if raw is None:
            raise OwnershipUnknownError(
                "Проверка запущенных процессов mmain.exe не дала "
                "результата: владение профилем не подтверждено")
        try:
            pids = tuple(sorted({int(pid) for pid in raw}))
        except (TypeError, ValueError) as exc:
            raise OwnershipUnknownError(
                "Список процессов mmain.exe не разобран: владение профилем "
                "не подтверждено") from exc
    if pids:
        listed = ", ".join(str(pid) for pid in pids)
        raise ProfileBusyError(
            f"Профиль SimInTech занят: уже запущен процесс mmain.exe "
            f"(PID {listed}); новый запуск отвергнут, чужой процесс не "
            "тронут.",
            holder_pid=pids[0],
            holder_kind="process",
            mutex_name=MUTEX_NAME,
            details={"pids": list(pids)},
        )
    return pids


_process_state_lock = threading.Lock()
_process_owner: Optional["ProfileMutex"] = None


def _validate_owner_kind(value: str) -> str:
    if not isinstance(value, str) or not value:
        raise CliValidationError("owner_kind: ожидается непустая строка")
    allowed = set(
        "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")
    if len(value) > 32 or any(ch not in allowed for ch in value):
        raise CliValidationError(
            f"owner_kind: недопустимое значение {value!r}; разрешены "
            f"латиница, цифры, '_' и '-'")
    return value


class ProfileMutex:
    """Межпроцессный и внутрипроцессный замок профиля SimInTech."""

    def __init__(
        self,
        *,
        backend: Optional[MutexBackend] = None,
        owner_kind: str = "cli",
        opid: str = "",
        wait_timeout_ms: int = 0,
        owner_file: Optional[str] = None,
        state_file: Optional[str] = None,
    ) -> None:
        self._backend: MutexBackend = (
            backend if backend is not None else _default_backend())
        self.owner_kind = _validate_owner_kind(owner_kind)
        self.opid = validate_opid(opid) if opid else ""
        if isinstance(wait_timeout_ms, bool) or int(wait_timeout_ms) < 0:
            raise CliValidationError(
                f"wait_timeout_ms: ожидается неотрицательное целое, "
                f"получено {wait_timeout_ms!r}")
        self._wait_timeout_ms = int(wait_timeout_ms)
        self._owner_file_override = owner_file
        self._state_file_override = state_file
        self._handle: Optional[int] = None
        self._owner_thread: Optional[int] = None
        self._acquired = False
        self._acquired_at: Optional[float] = None
        self._warnings: List[str] = []
        self._diagnostic_error = ""

    def _owner_path(self) -> str:
        return self._owner_file_override or OWNER_FILE

    def _state_path(self) -> str:
        return self._state_file_override or STATE_FILE

    @property
    def acquired(self) -> bool:
        return self._acquired

    @property
    def acquired_at(self) -> Optional[float]:
        return self._acquired_at

    @property
    def warnings(self) -> Tuple[str, ...]:
        return tuple(self._warnings)

    @property
    def diagnostic_error(self) -> str:
        return self._diagnostic_error

    @property
    def mutex_name(self) -> str:
        return MUTEX_NAME

    def is_held(self) -> bool:
        return self._acquired or self._handle is not None

    def owner_thread(self) -> Optional[int]:
        return self._owner_thread

    def acquire(self) -> "ProfileMutex":
        """Взять профиль; занято - `ProfileBusyError` без ожидания 120 с.

        Повторный вызов тем же владельцем идемпотентен: второй хэндл не
        создаётся. Вызов из другого потока для уже удерживаемого замка даёт
        `OwnershipUnknownError`.
        """
        tid = threading.get_ident()
        if self._acquired or self._handle is not None:
            if self._owner_thread == tid:
                return self
            raise OwnershipUnknownError(
                "Замок профиля удерживается другим потоком этого процесса; "
                "владение мьютексом Windows привязано к потоку-владельцу, "
                "и захват из чужого потока не выдаётся за успех.")
        global _process_owner
        with _process_state_lock:
            if _process_owner is not None and _process_owner is not self:
                other = _process_owner
                raise self._local_busy_error(other)
            _process_owner = self
        handle: Optional[int] = None
        warnings: List[str] = []
        try:
            if not self._backend.supported():
                raise OwnershipUnknownError(
                    "Межпроцессный замок профиля недоступен: бэкенд не "
                    "поддерживает именованный мьютекс или межпроцессную "
                    "блокировку. Аренда не выдаётся, чтобы не выдать "
                    "локальную сериализацию за владение общим профилем.")
            handle = self._backend.create(MUTEX_NAME)
            if handle is None:
                raise HeadlessError(
                    "не удалось создать мьютекс профиля SimInTech: "
                    "система не дала дескриптор")
            result = int(self._backend.wait(handle, self._wait_timeout_ms))
            if result == WAIT_OBJECT_0:
                pass
            elif result == WAIT_ABANDONED:
                warnings.append(
                    "WAIT_ABANDONED: прежний держатель замка профиля "
                    "завершился аварийно; замок взят, состояние прежнего "
                    "владельца не подтверждено")
            elif result == WAIT_TIMEOUT:
                self._backend.close(handle)
                handle = None
                raise self._remote_busy_error()
            else:
                self._backend.close(handle)
                handle = None
                raise OwnershipUnknownError(
                    f"WaitForSingleObject вернул {result:#x}: владение "
                    f"замком профиля не подтверждено")
            self._handle = handle
            self._owner_thread = tid
            self._acquired = True
            self._acquired_at = time.time()
            self._diagnostic_error = ""
            self._warnings.extend(warnings)
            self._write_diagnostic_files(cleanup_status="active")
            return self
        except BaseException:
            with _process_state_lock:
                if _process_owner is self:
                    _process_owner = None
            if handle is not None:
                try:
                    self._backend.close(handle)
                except Exception:                              # noqa: BLE001
                    pass
            raise

    def _local_busy_error(self, other: "ProfileMutex") -> ProfileBusyError:
        details = {
            "owner_kind": other.owner_kind,
            "pid": os.getpid(),
            "acquired_at": other.acquired_at,
            "opid": other.opid,
            "thread_id": other.owner_thread(),
        }
        message = (
            f"Профиль SimInTech занят другим клиентом (PID держателя "
            f"{os.getpid()}): замок «{MUTEX_NAME}» уже удерживается в этом "
            f"процессе владельцем {other.owner_kind}"
            + (f", opid {other.opid}" if other.opid else "")
            + ". Чужой процесс и его замок не тронуты."
        )
        if other.diagnostic_error:
            message += (
                f" Диагностика: {other.diagnostic_error}")
        return ProfileBusyError(
            message,
            holder_pid=os.getpid(),
            holder_kind=other.owner_kind,
            holder_opid=other.opid or None,
            holder_acquired_at=other.acquired_at,
            mutex_name=MUTEX_NAME,
            details=details,
        )

    def _remote_busy_error(self) -> ProfileBusyError:
        info = read_owner_state(
            self._owner_path(), self._state_path())
        state = info["state"]
        message = ""
        diag = state.get("cleanup_error")
        if diag:
            message = (
                f"Профиль SimInTech заблокирован диагностически: "
                f"{diag}. Замок «{MUTEX_NAME}» не отпущен до сверки.")
        error = ProfileBusyError(
            message,
            holder_pid=info["holder_pid"],
            holder_kind=info["holder_kind"],
            holder_opid=info["holder_opid"],
            holder_acquired_at=info["holder_acquired_at"],
            mutex_name=MUTEX_NAME,
            details=state,
        )
        return error

    def _write_diagnostic_files(self, *, cleanup_status: str) -> None:
        owner_path = self._owner_path()
        state_path = self._state_path()
        try:
            _atomic_write_text(
                owner_path, str(os.getpid()), encoding="ascii")
        except OSError:
            self._warnings.append(
                "не удалось записать файл владельца профиля")
        state: Dict[str, Any] = {
            "owner_kind": self.owner_kind,
            "pid": os.getpid(),
            "acquired_at": self._acquired_at,
            "opid": self.opid,
            "thread_id": self._owner_thread,
            "mutex_name": MUTEX_NAME,
            "cleanup_status": cleanup_status,
        }
        if self._diagnostic_error:
            state["cleanup_error"] = self._diagnostic_error
        try:
            _atomic_write_text(
                state_path,
                json.dumps(state, ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError:
            self._warnings.append(
                "не удалось записать state json владельца профиля")

    def _remove_own_files(self) -> None:
        owner_path = self._owner_path()
        state_path = self._state_path()
        if _read_owner_pid(owner_path) == os.getpid():
            try:
                os.remove(owner_path)
            except OSError:
                pass
        state = _read_state_json(state_path)
        if state.get("pid") == os.getpid():
            if not self.opid or state.get("opid") == self.opid:
                try:
                    os.remove(state_path)
                except OSError:
                    pass

    def release(
        self,
        *,
        cleanup_confirmed: bool = True,
        cleanup_error: str = "",
    ) -> None:
        """Отпустить замок в том же потоке-владельце.

        `cleanup_confirmed=False` оставляет замок и диагностические файлы:
        профиль заблокирован до сверки, поднимается `CleanupError`.
        Освобождение из чужого потока даёт `OwnershipUnknownError`.
        """
        if not self._acquired and self._handle is None:
            return
        tid = threading.get_ident()
        if self._owner_thread != tid:
            raise OwnershipUnknownError(
                "Освобождение замка профиля из чужого потока запрещено: "
                "Windows отпускает мьютекс только из потока-владельца. "
                "Замок и файлы владельца сохранены, состояние не сброшено.")
        if not cleanup_confirmed:
            self._mark_unconfirmed(
                cleanup_error or "очистка не подтверждена")
            raise CleanupError(
                "Профиль остаётся заблокированным: очистка не подтверждена "
                f"({self._diagnostic_error})")
        if self._handle is not None:
            if not self._backend.release(self._handle):
                self._diagnostic_error = (
                    "ReleaseMutex вернул отказ: замок не отпущен")
                self._write_diagnostic_files(cleanup_status="unknown")
                raise CleanupError(
                    "Не удалось отпустить замок профиля: мьютекс и файлы "
                    "владельца оставлены для повтора.")
            self._backend.close(self._handle)
            self._handle = None
        global _process_owner
        with _process_state_lock:
            if _process_owner is self:
                _process_owner = None
        self._acquired = False
        self._owner_thread = None
        self._acquired_at = None
        self._diagnostic_error = ""
        self._remove_own_files()

    def _mark_unconfirmed(self, error: str) -> None:
        """Оставить замок удержанным с диагностическим состоянием."""
        self._diagnostic_error = error
        self._write_diagnostic_files(cleanup_status="unknown")

    def __enter__(self) -> "ProfileMutex":
        return self.acquire()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if not self._acquired and self._handle is None:
            return
        if exc_type is not None:
            if not self._diagnostic_error:
                detail = f"аренда профиля завершилась исключением {exc_type.__name__}"
                if exc is not None:
                    detail += f": {exc}"
                self._mark_unconfirmed(detail[:512])
            return
        if self._diagnostic_error:
            return
        self.release()


class ProfileLease:
    """Аренда профиля SimInTech на время задания (контекстный менеджер)."""

    def __init__(
        self,
        *,
        mutex: Optional[ProfileMutex] = None,
        owner_kind: str = "cli",
        opid: str = "",
        backend: Optional[MutexBackend] = None,
        wait_timeout_ms: int = 0,
        owner_file: Optional[str] = None,
        state_file: Optional[str] = None,
    ) -> None:
        self._mutex = (
            mutex
            if mutex is not None
            else ProfileMutex(
                backend=backend,
                owner_kind=owner_kind,
                opid=opid,
                wait_timeout_ms=wait_timeout_ms,
                owner_file=owner_file,
                state_file=state_file,
            )
        )

    @property
    def owner_kind(self) -> str:
        return self._mutex.owner_kind

    @property
    def opid(self) -> str:
        return self._mutex.opid

    @property
    def acquired(self) -> bool:
        return self._mutex.acquired

    @property
    def acquired_at(self) -> Optional[float]:
        return self._mutex.acquired_at

    @property
    def warnings(self) -> Tuple[str, ...]:
        return self._mutex.warnings

    @property
    def diagnostic_error(self) -> str:
        return self._mutex.diagnostic_error

    @property
    def mutex_name(self) -> str:
        return self._mutex.mutex_name

    def is_held(self) -> bool:
        return self._mutex.is_held()

    def acquire(self) -> "ProfileLease":
        self._mutex.acquire()
        return self

    def release(
        self,
        *,
        cleanup_confirmed: bool = True,
        cleanup_error: str = "",
    ) -> None:
        self._mutex.release(
            cleanup_confirmed=cleanup_confirmed,
            cleanup_error=cleanup_error,
        )

    def __enter__(self) -> "ProfileLease":
        return self.acquire()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._mutex.__exit__(exc_type, exc, tb)
