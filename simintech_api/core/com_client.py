"""COM-клиент: низкоуровневый доступ к серверу SimInTech (IMVTU_Server).

Работает только на Windows (COM). Обёртка над comtypes; TDataDescriptor
передаётся структурой (VT_RECORD), поэтому pywin32 не подходит.
"""

from __future__ import annotations

import sys
import threading
import time
import warnings
from enum import Enum
from typing import Any, Iterable, List, Optional, Tuple

from ..exceptions import ComCallError, ComConnectionError, PackError
from ..headless.errors import CleanupError, OwnershipUnknownError
from ..headless.process import ProcessIdentity
from ..headless.profile import ProfileLease
from ..model import TDataDescriptor
from ..utils import job_object
from ..utils.job_object import close_handle, is_process_alive
from ..utils.processes import (get_mmain_pids,
                               normalize_executable_path, process_identity,
                               terminate_owned_process)

#: Сколько ждать самоухода процесса сессии после release, прежде чем бить kill.
_GRACE_TIMEOUT = 5.0

#: Сколько ждать подтверждения снятия после kill и закрытия job'а.
#: Короткая перепроверка живости: исход обязан быть фактом, а не допущением.
_KILL_CONFIRM_TIMEOUT = 2.0

#: Интервал поллинга живости PID при ожидании (`OpenProcess` — дёшево).
_PID_POLL_INTERVAL = 0.1

#: Допуск на разрешение часов при сравнении времени создания процесса с
#: началом активации: FILETIME округляется до 100 нс, а часы Windows могут
#: разойтись на доли секунды.
_OWNERSHIP_CLOCK_TOLERANCE = 0.05

#: Код диагностики отказа назначения job: идентичность процесса не
#: подтверждена или не совпала с зафиксированной при connect.
_ERROR_INVALID_DATA = 13

#: Код диагностики неожиданного отказа при назначении в job.
_ERROR_JOB_ATTACH_FAILED = 1

#: Допуск сравнения времени создания процесса при проверке идентичности
#: (совпадает с `ProcessIdentity` в headless-ядре).
_IDENTITY_TIME_TOLERANCE = 0.001


def _existed_before(created_at: Optional[float], started_at: float) -> bool:
    """Процесс создан до начала активации, значит, он не может быть нашим.

    Снимки процессов читают таблицу не мгновенно и могут не увидеть уже
    живой `mmain.exe`. Время создания отвечает на вопрос напрямую и не даёт
    принять чужой GUI-экземпляр за OWNED.
    """
    return (created_at is not None
            and created_at < started_at - _OWNERSHIP_CLOCK_TOLERANCE)


def _identity_has_proof(identity: Optional[ProcessIdentity]) -> bool:
    """Доказана ли идентичность временем создания процесса.

    Одного пути исполняемого файла (`mmain.exe`) недостаточно: чужой процесс
    с тем же именем и тем же PID после переиспользования совпал бы по пути.
    Без времени создания идентичность считается неподтверждённой.
    """
    return identity is not None and identity.created_at is not None


def _lookup_process_identity(
        pid: int) -> Optional[Tuple[Optional[float], str]]:
    """Снять время создания и путь процесса; ошибка чтения даёт None.

    Функция читает глобальное имя `process_identity`, чтобы тесты могли
    подменить источник идентичности на время проверки.
    """
    if pid <= 0:
        return None
    try:
        return process_identity(pid)
    except Exception:                                          # noqa: BLE001
        return None


def _identity_relation(
        expected: ProcessIdentity,
        info: Optional[Tuple[Optional[float], str]]) -> str:
    """Сравнить ожидаемую идентичность с текущими данными процесса.

    Возвращает `alive` при подтверждённом совпадении, `gone` только при
    доказанном расхождении (PID переиспользован другим процессом) и `unknown`,
    если нужное поле не читается: отсутствие времени создания или пути не
    доказывает, что наш процесс исчез. Расхождение считается доказанным,
    только когда поле есть с обеих сторон и значения различаются.
    """
    if expected.created_at is None or info is None:
        return "unknown"
    created_at, executable = info
    executable = executable or ""
    if created_at is None:
        if (expected.executable and executable
                and normalize_executable_path(expected.executable)
                != normalize_executable_path(executable)):
            return "gone"
        return "unknown"
    if abs(float(expected.created_at) - float(created_at)) > (
            _IDENTITY_TIME_TOLERANCE):
        return "gone"
    if expected.executable:
        if not executable:
            return "unknown"
        if (normalize_executable_path(expected.executable)
                != normalize_executable_path(executable)):
            return "gone"
    return "alive"


def _owned_state(identity: Optional[ProcessIdentity]) -> str:
    """Состояние собственного процесса: `alive`, `gone` или `unknown`.

    `gone` означает, что процесса с зафиксированной идентичностью больше нет,
    в том числе когда PID уже переиспользован чужим процессом: сверяются
    время создания и путь исполняемого файла, а не один PID. `unknown` -
    процесс с этим PID жив, но идентичность не читается или не зафиксирована:
    завершать его нельзя, и подтвердить его исчезновение тоже нельзя.
    """
    if identity is None or identity.pid <= 0:
        return "gone"
    pid = identity.pid
    if not is_process_alive(pid):
        return "gone"
    if not _identity_has_proof(identity):
        return "unknown"
    info = _lookup_process_identity(pid)
    if info is None:
        return "unknown"
    return _identity_relation(identity, info)


def _wait_owned_gone(identity: ProcessIdentity, timeout: float) -> bool:
    """Ждать исчезновения именно своего процесса, а не PID.

    PID, переиспользованный чужим процессом, считается исчезнувшим: наша
    идентичность с ним не совпадает. Нечитаемая идентичность живого процесса
    исчезновением не считается.
    """
    deadline = time.monotonic() + timeout
    while True:
        if _owned_state(identity) == "gone":
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_PID_POLL_INTERVAL)


def _assign_owned_job(
        pid: int, identity: Optional[ProcessIdentity]
        ) -> Tuple[Optional[int], int]:
    """Назначить в job с `KILL_ON_JOB_CLOSE` только подтверждённый процесс.

    Использует расширенный `job_object`: процесс открывается хэндлом и
    сверяется с зафиксированной идентичностью до назначения, поэтому чужой
    процесс с тем же PID в job не попадает.
    """
    if not _identity_has_proof(identity):
        return None, _ERROR_INVALID_DATA
    if sys.platform != "win32":
        return None, 0
    assert identity is not None
    access = (job_object._PROCESS_SET_QUOTA
              | job_object._PROCESS_TERMINATE
              | job_object._PROCESS_QUERY_LIMITED_INFORMATION)
    process_handle, error = job_object.open_process_handle(pid, access)
    if not process_handle:
        return None, error or _ERROR_INVALID_DATA
    try:
        info = job_object.process_identity_handle(process_handle)
        if info is None:
            return None, _ERROR_INVALID_DATA
        current = ProcessIdentity(
            pid=pid, created_at=info[0], executable=info[1] or "")
        if not identity.matches(current):
            return None, _ERROR_INVALID_DATA
        job_handle, job_error = job_object.create_kill_on_close_job()
        if not job_handle:
            return None, job_error or _ERROR_JOB_ATTACH_FAILED
        assigned, assign_error = job_object.assign_process_handle(
            job_handle, process_handle)
        if not assigned:
            job_object.close_handle(job_handle)
            return None, assign_error or _ERROR_JOB_ATTACH_FAILED
        return job_handle, 0
    finally:
        job_object.close_handle(process_handle)


class SessionOwnership(str, Enum):
    """Lifecycle ownership of the process behind the current COM session."""

    UNKNOWN = "unknown"
    OWNED = "owned"
    EXTERNAL = "external"


class COMClient:
    """Подключение к SimInTech через COM и выполнение методов IMVTU_Server.

    Args:
        silent_mode: запустить SimInTech в скрытом режиме (без UI).
        com_progid: ProgID COM-объекта. Если None — пробуются стандартные
            ProgID и CLSID (mmain.MVTU_Server, MVTU.Server,
            {ACE730D7-1712-4C70-87C8-7E4C55622E91}).
    """

    # Реально зарегистрированные идентификаторы кокласса MVTU_Server
    # (библиотека mmain, см. mmain_TLB.pas / mmain.ridl):
    CLSID_MVTU_SERVER = "{ACE730D7-1712-4C70-87C8-7E4C55622E91}"
    DEFAULT_PROGIDS = (
        "mmain.MVTU_Server",   # стандартный ProgID (library.coclass)
        "MVTU.Server",         # псевдоним из simintech-connector
    )

    def __init__(self, silent_mode: bool = True,
                 com_progid: Optional[str] = None, *,
                 lease: Optional[ProfileLease] = None):
        self._server: Any = None
        self._connected = False
        self._silent_mode = silent_mode
        self._com_progid = com_progid
        # PID COM-сервера текущей сессии. Наличие PID само по себе не
        # доказывает, что процесс был запущен этим клиентом.
        self._session_pid: Optional[int] = None
        self._ownership = SessionOwnership.UNKNOWN
        # Создавался ли COM-объект в этом подключении: освобождение последней
        # ссылки не гарантирует завершение mmain, поэтому при неизвестном PID
        # профиль нельзя отпускать как подтверждённо очищенный.
        self._server_created = False
        # Идентичность процесса сессии (PID, время создания, путь), снятая
        # при connect: по ней подтверждается владение при назначении в job и
        # завершении, и по ней же отличается свой процесс от чужого с тем же
        # PID после переиспользования.
        self._session_identity: Optional[ProcessIdentity] = None
        # Хэндл job-объекта, удерживающего процесс OWNED-сессии
        # (`KILL_ON_JOB_CLOSE`): смерть этого процесса-клиента закрывает
        # хэндл, и ядро снимает сервер. None — защиты нет (сессия не OWNED,
        # назначение отказало — код в `job_error`, — или не Windows).
        self._job_handle: Optional[int] = None
        self._job_pid: Optional[int] = None
        self._job_identity: Optional[ProcessIdentity] = None
        self._job_error = 0
        # Аренда общего профиля SimInTech: берётся до CreateObject и
        # отпускается в том же потоке только после подтверждённой очистки.
        # `lease` можно подставить в тестах; иначе создаётся на connect.
        self._lease: Optional[ProfileLease] = lease
        self._lease_held = False
        self._lease_warnings: Tuple[str, ...] = ()
        self._lease_blocked_reason = ""
        self._lease_thread: Optional[int] = None

    # ─── Жизненный цикл ─────────────────────────────────────────────

    @property
    def is_available(self) -> bool:
        """COM доступен только на Windows."""
        return sys.platform == "win32"

    @property
    def connected(self) -> bool:
        """True, если клиент подключён к серверу."""
        return self._connected

    @property
    def session_identity(self) -> Optional[ProcessIdentity]:
        """Идентичность процесса последней сессии (PID, время, путь)."""
        return self._session_identity

    @property
    def profile_lease(self) -> Optional[ProfileLease]:
        """Аренда профиля, используемая клиентом (None до connect)."""
        return self._lease

    @property
    def lease_diagnostic_error(self) -> str:
        """Диагностика неотпущенной аренды профиля (пусто - аренда свободна)."""
        return self._lease_blocked_reason

    def _ensure_lease(self) -> ProfileLease:
        if self._lease is None:
            self._lease = ProfileLease(owner_kind="com")
        return self._lease

    def _refuse_if_lease_blocked(self) -> None:
        if self._lease_blocked_reason:
            raise OwnershipUnknownError(
                "Профиль SimInTech остаётся зарезервированным: "
                f"{self._lease_blocked_reason}")
        if self._lease_held and not self._connected:
            raise OwnershipUnknownError(
                "Аренда профиля SimInTech ещё удерживается незавершённой "
                "сессией этого клиента; вызовите shutdown() и подтвердите "
                "завершение процесса перед новым подключением.")

    def _report_new_lease_warnings(self, lease: ProfileLease) -> None:
        raw = tuple(getattr(lease, "warnings", ()) or ())
        previous = self._lease_warnings
        if raw[:len(previous)] == previous:
            new = raw[len(previous):]
        else:
            new = raw
        for text in new:
            warnings.warn(str(text), UserWarning, stacklevel=2)
        # Запоминается только после успешного предупреждения: если фильтр
        # warnings-as-errors прервал connect, повторная попытка снова обязана
        # донести предупреждение, а не промолчать о нём.
        self._lease_warnings = raw

    def connect(self) -> "COMClient":
        """Подключиться к COM-серверу SimInTech.

        Вызывает mmain.exe (out-of-proc). Требует зарегистрированного
        COM-объекта: `bin/mmain.exe /regserver`.

        Перед `CreateObject` берётся аренда общего профиля SimInTech
        (`ProfileLease`, тот же замок, что у headless-исполнителя). Занятый
        профиль даёт немедленный `ProfileBusyError` со сведениями о держателе
        и не подключается к чужой GUI-сессии. Аренда отпускается в том же
        потоке и только после подтверждённого завершения своего процесса;
        предупреждение аренды (`WAIT_ABANDONED`) выдаётся через `warnings`.

        Для OWNED-сессии процесс дополнительно назначается в job-объект с
        `KILL_ON_JOB_CLOSE` (`job_handle`): смерть процесса-клиента снимает
        сервер силами ядра. Отказ назначения сессию не ломает (`job_error`).
        Назначение сверяет зафиксированную идентичность процесса с открытым
        хэндлом, поэтому чужой процесс с тем же PID в job не попадает.

        Владение доказывается `GetProcessID` и временем создания процесса:
        процесс, созданный до начала активации, считается EXTERNAL, даже
        если снимок процессов его не увидел. Снимки остаются запасным
        критерием на случай, когда время создания недоступно. Повторный
        вызов при уже открытом соединении идемпотентен.
        """
        if not self.is_available:
            raise ComConnectionError(
                "COM API SimInTech работает только на Windows. "
                "Текущая платформа: " + sys.platform
            )
        if self._connected:
            return self

        try:
            import comtypes.client
        except ImportError as exc:  # pragma: no cover - только Windows
            raise ComConnectionError(
                "Библиотека comtypes не установлена. Установите "
                "необязательную группу COM: pip install "
                "\"simintech-api[com]\""
            ) from exc

        # COM инициализируется ПО ПОТОКАМ. comtypes вызывает CoInitializeEx
        # при импорте, но только для импортировавшего потока. Асинхронные
        # серверы (например, MCP/FastMCP) выполняют синхронные инструменты в
        # рабочих потоках — там COM не инициализирован, и CreateObject падает
        # с «Не был произведён вызов CoInitialize» (CO_E_NOTINITIALIZED).
        _ensure_com_initialized()

        self._refuse_if_lease_blocked()
        lease = self._ensure_lease()
        server_created = False
        lease_acquired = False
        self._server_created = False
        try:
            lease.acquire()
            lease_acquired = True
            self._lease_held = True
            self._lease_thread = threading.get_ident()
            self._lease_blocked_reason = ""
            # Предупреждение аренды (WAIT_ABANDONED) может стать исключением
            # при фильтре warnings-as-errors: оно обязано пройти внутри
            # защищённого блока, иначе аренда осталась бы занятой без сервера.
            self._report_new_lease_warnings(lease)

            # Snapshot до COM-активации нужен, чтобы не принять
            # уже существующий GUI-экземпляр за управляемый процесс.
            before_pids = get_mmain_pids()

            # Момент начала активации. Процесс, созданный раньше, существовал
            # до нас, даже если снимок его не увидел: такого владельцем считать
            # нельзя, иначе job-объект снял бы чужой GUI-экземпляр.
            activation_started = time.time()

            # Список идентификаторов для перебора
            if self._com_progid:
                candidates = [self._com_progid]
            else:
                candidates = list(self.DEFAULT_PROGIDS) + [
                    self.CLSID_MVTU_SERVER]

            last_error = None
            for ident in candidates:
                try:
                    self._server = comtypes.client.CreateObject(ident)
                    self._com_progid = ident
                    break
                except Exception as exc:
                    last_error = exc
                    self._server = None

            if self._server is None:
                raise ComConnectionError(
                    f"Не удалось создать COM-объект SimInTech "
                    f"(пробовали: {', '.join(map(str, candidates))}). "
                    f"Последняя ошибка: {last_error}. Убедитесь, что SimInTech "
                    f"установлен и выполнен: bin\\mmain.exe /regserver"
                ) from last_error
            server_created = True
            self._server_created = True

            # PID нужен до любых session-wide настроек. При attach к GUI мы не
            # меняем Silent/NoClose: подключённая пользователем сессия не является
            # нашим управляемым процессом.
            self._session_pid = None
            self._ownership = SessionOwnership.UNKNOWN
            self._session_identity = None
            try:
                self._session_pid = _as_int(self._server.GetProcessID())
            except Exception:
                self._session_pid = None

            info = (
                _lookup_process_identity(self._session_pid)
                if self._session_pid is not None and self._session_pid > 0
                else None)
            created_at = info[0] if info is not None else None
            executable = (info[1] or "") if info is not None else ""
            if self._session_pid is not None and self._session_pid > 0:
                self._session_identity = ProcessIdentity(
                    pid=self._session_pid,
                    created_at=created_at,
                    executable=executable)
            existed_before = _existed_before(created_at, activation_started)

            after_pids = get_mmain_pids()
            if (self._session_pid is not None and self._session_pid > 0
                    and self._session_pid not in before_pids
                    and not existed_before
                    and self._session_pid not in after_pids):
                # Свежий процесс мог не попасть в снимок: сканеры (wmic/
                # tasklist/powershell) читают таблицу процессов не мгновенно.
                # Одна перепроверка снимает ложный UNKNOWN, не меняя критерий:
                # процесс создан позже начала активации (время создания) и
                # присутствует после; снимок «до» остаётся первым фильтром.
                # Перепроверяется только «после» (находка ревью simintech-mcp#41:
                # ложный UNKNOWN оставлял жить свой процесс и отказывал в работе).
                after_pids = get_mmain_pids()
            if self._session_pid is not None and self._session_pid > 0:
                if self._session_pid in before_pids:
                    self._ownership = SessionOwnership.EXTERNAL
                elif existed_before:
                    # Снимок «до» промахнулся, но время создания доказывает:
                    # процесс жил до нашей активации.
                    self._ownership = SessionOwnership.EXTERNAL
                elif self._session_pid in after_pids:
                    self._ownership = SessionOwnership.OWNED
                else:
                    self._ownership = SessionOwnership.UNKNOWN

            # Для управляемой сессии сохраняем прежнюю защиту от автозавершения
            # и скрытый режим. Для external/unknown COM-сессию не перенастраиваем.
            if self._ownership is SessionOwnership.OWNED:
                self._safe_call("SetNoCloseAppFlag", 1)
                if self._silent_mode:
                    self._safe_call("SetSilentMode", 1)
                self._attach_job_guard()

            self._connected = True
            return self
        except BaseException:
            self._connected = False
            self._server = None
            if server_created:
                try:
                    self.disconnect()
                except BaseException:                          # noqa: BLE001
                    pass
            elif lease_acquired:
                self._release_lease(cleanup_confirmed=True)
            raise

    @property
    def session_pid(self) -> Optional[int]:
        """PID COM-сервера текущей/последней сессии."""
        return self._session_pid

    @property
    def ownership(self) -> SessionOwnership:
        """Ownership текущей/последней COM-сессии."""
        return self._ownership

    @property
    def job_handle(self) -> Optional[int]:
        """Хэндл job-объекта, защищающего процесс OWNED-сессии (None — нет).

        Живой хэндл означает: умрёт процесс этого клиента — ядро снимет
        процесс сессии, в том числе при аварии клиента. None — защиты нет:
        сессия не OWNED, назначение отказало (код — `job_error`) или
        платформа не Windows.
        """
        return self._job_handle

    @property
    def job_error(self) -> int:
        """Код отказа последнего назначения в job (0 — отказа не было).

        Отказ не является отказом сессии: клиент работает без гарантии
        уборки, а код остаётся для диагностики (`OpenProcess`,
        `AssignProcessToJobObject`).
        """
        return self._job_error

    def disconnect(self) -> None:
        """Отсоединиться от сервера, не управляя процессом.

        `disconnect` — не завершение: отпущенный, но живой процесс сессии не
        трогается. Хэндл job-объекта закрывается, только если процесс уже
        завершился; у живого он остаётся у клиента — и это механизм уборки:
        умрёт процесс-клиент, и ядро снимет отпущенный процесс.

        Аренда профиля отпускается только тогда, когда за собственным
        процессом больше нет обязательств: живой OWNED-процесс и UNKNOWN с
        живым процессом оставляют аренду у клиента до `shutdown()`. Для
        EXTERNAL и подтверждённо завершившегося процесса аренда отпускается.
        Освобождение аренды из чужого потока поднимает `OwnershipUnknownError`.
        """
        self._server = None
        self._connected = False
        self._release_job_if_process_dead()
        self._release_lease_on_disconnect()

    def _release_lease_on_disconnect(self) -> None:
        if not self._lease_held:
            return
        if self._lease_blocked_reason:
            # Очистка уже признана недоказанной: профиль остаётся
            # зарезервированным до сверки, disconnect его не выдаёт.
            return
        ownership = self._ownership
        pid = self._session_pid
        identity = self._session_identity
        if ownership is SessionOwnership.EXTERNAL:
            self._release_lease(cleanup_confirmed=True)
            return
        if ownership is SessionOwnership.OWNED:
            if identity is not None and _owned_state(identity) == "gone":
                self._release_lease(cleanup_confirmed=True)
            return
        # UNKNOWN: без подтверждения владение неизвестно. Если процесс
        # подтверждённо исчез, освобождать нечего; живой/нечитаемый процесс
        # оставляет профиль зарезервированным до сверки (fail-closed).
        if pid is None or pid <= 0:
            if self._server_created:
                # COM-объект создан, а PID получить не удалось: отпускание
                # последней COM-ссылки не гарантирует завершение mmain
                # (automation/com-api.md), поэтому очистка не подтверждена и
                # аренда профиля остаётся удержанной до сверки.
                reason = (
                    "COM-сервер создан, но PID процесса не получен: "
                    "завершение не подтверждено; аренда профиля оставлена "
                    "до сверки")
                self._lease_blocked_reason = reason
                self._release_lease(cleanup_confirmed=False,
                                    cleanup_error=reason)
                return
            self._release_lease(cleanup_confirmed=True)
            return
        if identity is not None and _owned_state(identity) == "gone":
            self._release_lease(cleanup_confirmed=True)
            return
        self._lease_blocked_reason = (
            f"процесс PID {pid} не подтверждён как завершённый "
            "(владение неизвестно); аренда профиля оставлена до сверки")
        self._release_lease(cleanup_confirmed=False,
                            cleanup_error=self._lease_blocked_reason)

    def _release_lease(self, *, cleanup_confirmed: bool,
                       cleanup_error: str = "") -> bool:
        """Отпустить аренду профиля в потоке-владельце или оставить её.

        При недоказанной очистке аренда остаётся удержанной с диагностикой
        (`ProfileLease.release(cleanup_confirmed=False)`), а метод возвращает
        False: профиль не выдаётся следующему клиенту. `OwnershipUnknownError`
        (чужой поток) не глотается - замок должен быть снят владельцем.
        """
        if self._lease is None or not self._lease_held:
            return True
        if cleanup_confirmed and self._lease_blocked_reason:
            return False
        lease = self._lease
        if not cleanup_confirmed:
            message = cleanup_error or "очистка не подтверждена"
            self._lease_blocked_reason = message
            try:
                lease.release(cleanup_confirmed=False, cleanup_error=message)
            except OwnershipUnknownError:
                raise
            except CleanupError:
                diagnostic = getattr(lease, "diagnostic_error", "") or message
                self._lease_blocked_reason = diagnostic
                return False
            if getattr(lease, "is_held", lambda: False)():
                return False
            self._lease_held = False
            return True
        try:
            lease.release()
        except OwnershipUnknownError:
            raise
        except CleanupError as exc:
            self._lease_blocked_reason = (
                str(exc) or "освобождение аренды профиля не подтверждено")
            return False
        self._lease_held = False
        self._lease_thread = None
        self._lease_blocked_reason = ""
        return True

    def shutdown(self, kill_pids: Optional[Iterable[int]] = None) -> bool:
        """Закрыть управляемую COM-сессию и подтвердить очистку процесса.

        Для OWNED-сессии выполняется:
            disconnect -> ожидание исчезновения своего процесса по
            идентичности -> завершение по подтверждённому хэндлу -> закрытие
            job'а -> повторная проверка по идентичности.

        EXTERNAL и UNKNOWN-сессии процесс не завершают никогда. Проверка
        исчезновения и завершение идут по `ProcessIdentity` (PID, время
        создания, путь), зафиксированной при `connect`: PID, переиспользованный
        чужим процессом, не принимается за свой и не завершается. При
        несовпадении или неизвестности идентичности завершение не выполняется.

        Аренда профиля освобождается только после подтверждённого исчезновения
        собственного процесса. Если очистка не подтверждена, аренда остаётся
        с диагностикой (`lease_diagnostic_error`), а результат - False.

        ``kill_pids`` сохранён для обратной совместимости сигнатуры, но
        произвольный список PID больше не принимается: завершить можно только
        собственный OWNED-процесс с зафиксированной и совпадающей
        идентичностью. Любой другой PID даёт False без `taskkill` и без
        закрытия сессии.

        Args:
            kill_pids: необязательная итерация PID'ов. Допустима только пара
                с подтверждённым OWNED PID сессии; иначе False без завершения.

        Returns:
            True - обязанностей по очистке не было (EXTERNAL, не-Windows,
            процесс уже исчез) либо собственный процесс подтверждённо
            завершён и аренда освобождена. False - очистка или освобождение
            аренды не подтверждены, либо запрошен недоказанный PID.
        """
        pid = self._session_pid
        ownership = self._ownership
        identity = self._session_identity

        requested: Optional[List[int]] = None
        if kill_pids is not None:
            requested = [int(one) for one in kill_pids]
            if requested and not self._requested_pids_allowed(
                    requested, pid, ownership, identity):
                return False

        # disconnect попутно закрывает хэндл job'а, если процесс уже мёртв,
        # и отпускает аренду, только если за процессом не осталось долга.
        self.disconnect()

        if sys.platform != "win32":
            released = self._release_lease(cleanup_confirmed=True)
            self._reset_session_state()
            return released

        if ownership is not SessionOwnership.OWNED or not pid or pid <= 0:
            if self._lease_held:
                # UNKNOWN с живым или нечитаемым процессом: не завершаем его и
                # не выдаём профиль следующему клиенту до сверки.
                self._release_lease(
                    cleanup_confirmed=False,
                    cleanup_error=self._lease_blocked_reason
                    or ("владение процессом не подтверждено; "
                        "аренда профиля оставлена до сверки"))
                self._reset_session_state()
                return False
            self._reset_session_state()
            return True

        # OWNED: сначала проверяем, не исчез ли уже именно наш процесс.
        state = (_owned_state(identity) if identity is not None
                 else ("gone" if not is_process_alive(pid) else "unknown"))
        if state == "gone":
            # Процесса с зафиксированной идентичностью нет (или PID занят
            # чужим процессом - его не трогаем).
            self._close_job()
            released = self._release_lease(cleanup_confirmed=True)
            self._reset_session_state()
            return released
        if not _identity_has_proof(identity):
            self._close_job()
            self._release_lease(
                cleanup_confirmed=False,
                cleanup_error=(
                    f"идентичность процесса PID {pid} не подтверждена - "
                    "завершение не выполнялось; аренда профиля оставлена "
                    "до сверки"))
            self._reset_session_state()
            return False
        assert identity is not None

        if not _wait_owned_gone(identity, _GRACE_TIMEOUT):
            state = _owned_state(identity)
            if state == "alive":
                try:
                    terminate_owned_process(
                        pid, identity.created_at, identity.executable,
                        timeout_s=_KILL_CONFIRM_TIMEOUT, exit_code=1)
                except Exception:                                  # noqa: BLE001
                    pass
            # state == gone: PID переиспользован чужим процессом - не трогаем.
            # state == unknown: идентичность не читается - не завершаем.

        # Закрытие job'а - последняя мера (KILL_ON_JOB_CLOSE); job назначен
        # только подтверждённому процессу. Исход подтверждается проверкой
        # идентичности, а не допущением.
        self._close_job()
        confirmed = _wait_owned_gone(identity, _KILL_CONFIRM_TIMEOUT)
        if not confirmed:
            self._release_lease(
                cleanup_confirmed=False,
                cleanup_error=(
                    f"процесс PID {pid} после попыток снятия не подтверждён "
                    "завершённым; аренда профиля оставлена до сверки"))
            self._reset_session_state()
            return False
        released = self._release_lease(cleanup_confirmed=True)
        self._reset_session_state()
        return released

    @staticmethod
    def _requested_pids_allowed(
            requested: List[int], pid: Optional[int],
            ownership: SessionOwnership,
            identity: Optional[ProcessIdentity]) -> bool:
        """Допустим ли явный список `kill_pids`: только свой живой процесс."""
        if ownership is not SessionOwnership.OWNED:
            return False
        if pid is None or pid <= 0 or identity is None:
            return False
        if not _identity_has_proof(identity):
            return False
        if any(one != pid for one in requested):
            return False
        return _owned_state(identity) == "alive"

    def _reset_session_state(self) -> None:
        """Сбросить идентичность завершённой COM-сессии."""
        self._session_pid = None
        self._ownership = SessionOwnership.UNKNOWN
        self._session_identity = None
        self._server_created = False

    # ─── Уборка процесса (job-объект) ───────────────────────────────

    def _attach_job_guard(self) -> None:
        """Назначить процесс OWNED-сессии в job с `KILL_ON_JOB_CLOSE`.

        Отказ назначения не является отказом сессии: клиент продолжает
        работать без гарантии уборки, а код отказа виден в `job_error`.
        Назначение идёт через расширенный `job_object` с проверкой
        зафиксированной идентичности на открытом хэндле процесса: чужой
        процесс с тем же PID в job не попадает.

        Хэндл сессии, отпущенной живой, остаётся открытым до конца процесса
        клиента: закрыть его — значит завершить тот процесс, чего
        `disconnect` не делает.
        """
        self._release_job_if_process_dead()
        self._job_error = 0
        pid = self._session_pid
        if pid is None or pid <= 0:
            self._job_error = _ERROR_INVALID_DATA
            return
        identity = self._session_identity
        if not _identity_has_proof(identity):
            self._job_error = _ERROR_INVALID_DATA
            return
        try:
            handle, error = _assign_owned_job(pid, identity)
        except Exception:                                      # noqa: BLE001
            handle, error = None, _ERROR_JOB_ATTACH_FAILED
        self._job_handle = handle
        self._job_pid = pid if handle is not None else None
        self._job_identity = identity if handle is not None else None
        self._job_error = error

    def _release_job_if_process_dead(self) -> None:
        """Закрыть хэндл job'а, если его процесс подтверждённо завершился.

        Закрытие последнего хэндла с `KILL_ON_JOB_CLOSE` завершает процессы
        job'а - поэтому живой (или с нечитаемой идентичностью) процесс не
        трогаем (`disconnect` не является завершением), а подтверждённо
        исчезнувший закрываем, чтобы хэндл не копился. Учитывается
        идентичность, а не только PID: переиспользованный PID не делает
        исчезнувший процесс живым и не мешает закрыть пустой job.
        """
        if self._job_handle is None:
            return
        identity = self._job_identity
        if identity is not None:
            if _owned_state(identity) != "gone":
                return
        else:
            pid = self._job_pid
            if pid and is_process_alive(pid):
                return
        self._close_job()

    def _close_job(self) -> None:
        """Закрыть хэндл job'а и забыть его.

        Вызывается, когда процессы job'а завершены: тогда закрытие хэндла —
        чистка, а не завершение.
        """
        if self._job_handle is not None:
            close_handle(self._job_handle)
        self._job_handle = None
        self._job_pid = None
        self._job_identity = None

    # ─── Низкоуровневые вызовы ──────────────────────────────────────

    def call(self, method: str, *args: Any) -> Any:
        """Вызвать метод IMVTU_Server и вернуть результат.

        В comtypes [out]-параметры возвращаются в порядке объявления;
        [in]-параметры передаются как обычные аргументы.
        """
        if not self._connected or self._server is None:
            raise ComConnectionError(
                "COM-сервер не подключён. Вызовите connect() первым."
            )
        func = getattr(self._server, method, None)
        if func is None:
            raise ComCallError(
                method, message="метод не найден в интерфейсе IMVTU_Server")
        try:
            return func(*args)
        except Exception as exc:
            hr = getattr(exc, "hresult", None) or getattr(exc, "hr", None)
            raise ComCallError(method, hr=hr, message=str(exc)) from exc

    def _safe_call(self, method: str, *args: Any) -> Any:
        """Вызов без строгой обработки ошибок (для необязательных настроек)."""
        if self._server is None:
            return None
        func = getattr(self._server, method, None)
        if func is None:
            return None
        try:
            return func(*args)
        except Exception:
            return None

    # ─── Типизированные вспомогательные методы ──────────────────────

    def open_project(self, path: str) -> int:
        """Открыть проект (.prt/.xprt), вернуть ProjectId (i64)."""
        project_id = self.call("OpenProject", path)
        return _as_int(project_id)

    def new_project(self) -> int:
        """Создать новый проект, вернуть ProjectId.

        Проект получается **пустым**: без моделирующего слоя и настроек расчёта,
        поэтому он не считает. Для работоспособной модели используйте
        `open_template()` (см. `Project.from_template`).

        Живой замер 02.11.2026: `get_opened_file_name` у такого проекта
        возвращает `Noname.prt`, а не пустую строку.
        """
        project_id = self.call("NewProject")
        return _as_int(project_id)

    def open_template(self, template: str) -> int:
        """Открыть файл шаблона SimInTech как проект, вернуть ProjectId.

        Шаблоны лежат в `<корень SimInTech>\\bin\\Template\\*.prt`; имя файла
        обязательно должно быть полным путём: по короткому имени (без пути)
        метод возвращает 0 и проект не создаётся.

        Копирования шаблона нет: среда загружает переданный файл как открытый
        проект и ставит внутренний признак «загружен шаблон». Поэтому
        `get_opened_file_name` возвращает имя шаблона, а не имя будущего файла
        пользователя. Живой замер 02.11.2026: `Схема модели общего вида.prt`
        остаётся именем и после `SaveProjectBinary`/`SaveProjectXML` в другой
        файл.
        """
        return _as_int(self.call("OpenTemplate", template))

    def open_pack(self, path: str) -> int:
        """Открыть пакет проектов (`.pak`), вернуть PackId.

        Пакет — несколько связанных проектов с общим модельным временем:
        оно равно минимуму времён проектов, а обмен идёт через общую базу
        сигналов. Состав дают `Pack.project_ids()`. Возвращает 0, если пакет
        открыть не удалось.

        Повторное открытие **того же файла** создаёт второй пакет, а не
        возвращает прежний (живой замер 01.10.2026): один файл в двух
        пакетах — это два независимых состава, и закрывать надо оба.
        """
        return _as_int(self.call("OpenPack", path))

    def close_pack(self, pack_id: int) -> None:
        """Закрыть пакет.

        Идентификатор должен быть **положительным**: `ClosePack(-1)` роняет
        `mmain.exe` (Access violation, живой замер 01.10.2026), а `-1` —
        достижимое значение (`GetPackIdByFileName` для неоткрытого пакета).

        Отказ стоит **здесь**, а не только этажом выше (`Pack.close`): через
        этот метод проходит каждый путь закрытия пакета, и защита обязана
        стоять там, где id попадает в COM, — докстринг не защищает
        (ревью code#23).
        """
        if pack_id <= 0:
            raise PackError(
                f"ClosePack: идентификатор пакета {pack_id} недействителен — "
                f"неположительный id роняет mmain.exe (Access violation, замер "
                f"01.10.2026). Проверьте источник id: у неоткрытого пакета "
                f"`GetPackIdByFileName` возвращает -1.")
        self.call("ClosePack", pack_id)

    def get_pack_count(self) -> int:
        """Сколько пакетов открыто."""
        return _as_int(self.call("GetPackCount"))

    def set_layer_prop(self, project_id: int, layer_no: int,
                       name: str, value: Any) -> int:
        """Установить свойство расчётного слоя проекта, вернуть handle.

        Свойства слоя — это настройки расчёта из секции «Основные параметры»:
        `endtime`, `starttime`, `hmin`, `hmax`, `intmet` и т. п. Работает
        только у проекта с настоящим расчётным слоем (шаблон, а не `NewProject`);
        у пустого проекта возвращает 0 и ничего не меняет (проверено).
        """
        return _as_int(self.call("SetLayerProp", project_id, layer_no,
                                 name, str(value)))

    def get_process_id(self) -> int:
        """Вернуть PID процесса mmain.exe."""
        return _as_int(self.call("GetProcessID"))

    # ─── Перечисление открытых проектов ─────────────────────────────
    #
    # Группа адресуется номером или именем файла проекта, а не объектом:
    # она и нужна затем, чтобы получить ProjectId, когда объекта ещё нет.
    # Поэтому методы живут на клиенте, а не на `Project`.
    #
    # Ни один из них не проверен на живом SimInTech: по RIDL каждый отдаёт
    # единственный [out]-параметр, и значение берётся из кортежа-результата
    # (`_out_values`). Если в сборке сигнатура другая, обёртка откажет с
    # понятным сообщением, а не разберёт результат наугад.

    def get_project_count(self) -> int:
        """Сколько проектов открыто (COM `GetProjectCount`).

        На живом SimInTech не проверено. Ноль означает, что открытых проектов
        нет, а не ошибку.
        """
        return _as_int(_out_values(
            self.call("GetProjectCount"), "GetProjectCount")[0])

    def get_project_id_by_number(self, number: int) -> int:
        """Идентификатор проекта по его номеру среди открытых.

        COM `GetProjectIdByNumber`; нумерация, судя по `Pack`, с нуля.
        Возвращает 0, если проекта с таким номером нет. Нумерация и поведение
        на живом SimInTech не подтверждены.
        """
        return _as_int(_out_values(
            self.call("GetProjectIdByNumber", int(number)),
            "GetProjectIdByNumber")[0])

    def get_project_id_by_file_name(self, file_name: str) -> int:
        """Идентификатор проекта по имени файла (COM `GetProjectIdByFileName`).

        Возвращает 0, если проект с таким именем не открыт. Живой замер
        02.11.2026 на проекте из шаблона: короткое имя шаблона
        (`Схема модели общего вида.prt`) находит проект, а полный путь
        шаблона и путь сохранённого через `SaveProjectBinary` файла дают -1.
        Сопоставление по полному пути, регистру и для файловых проектов
        по-прежнему не подтверждено.
        """
        return _as_int(_out_values(
            self.call("GetProjectIdByFileName", file_name),
            "GetProjectIdByFileName")[0])

    def get_active_project(self) -> int:
        """Идентификатор активного проекта (COM `GetActiveProject`).

        Возвращает 0, если активного проекта нет. Что делает проект активным
        (последний открытый, последняя активированная страница) — на живом
        SimInTech не подтверждено.
        """
        return _as_int(_out_values(
            self.call("GetActiveProject"), "GetActiveProject")[0])

    def get_opened_file_name(self, project_id: int) -> str:
        """Имя файла, из которого открыт проект (`GetOpenedFileName`).

        Для файловых проектов и участников пакета это **полный путь**
        (живой замер 01.10.2026). Для проекта из шаблона это **короткое имя
        шаблона** `Схема модели общего вида.prt`: `open_template` загружает
        файл шаблона как проект и имя не очищает. `NewProject` даёт
        `Noname.prt`. Пустой строки в этих случаях нет.

        `SaveProjectBinary` и `SaveProjectXML` имя открытого файла не
        переприсваивают (живой замер 02.11.2026): после сохранения в другой
        файл `get_opened_file_name` по-прежнему возвращает имя шаблона.
        """
        return _as_str(_out_values(
            self.call("GetOpenedFileName", int(project_id)),
            "GetOpenedFileName")[0])

    def find_signal(self, name: str, project_id: int) -> Any:
        """Найти сигнал по имени в проекте; вернуть дескриптор.

        Возвращается дескриптор comtypes как есть — его нельзя подменять
        нашей одноимённой структурой (см. `_to_descriptor`).
        """
        return _to_descriptor(self.call("FindSignalData", name, project_id))


# RPC_E_CHANGED_MODE: поток уже инициализирован COM в другом режиме.
# Это не ошибка — работать можно, просто режим другой.
_RPC_E_CHANGED_MODE = -2147417850


def _ensure_com_initialized() -> None:
    """Инициализировать COM для ТЕКУЩЕГО потока (идемпотентно).

    COM инициализируется по потокам. `comtypes` вызывает `CoInitializeEx`
    при импорте, но только для импортировавшего потока. Серверы, выполняющие
    синхронные обработчики в пуле потоков (MCP/FastMCP, любые async-обёртки),
    попадают в поток без инициализации — `CreateObject` там падает с
    `CO_E_NOTINITIALIZED` («Не был произведён вызов CoInitialize»).

    Повторный вызов на уже инициализированном потоке безопасен: `CoInitializeEx`
    увеличивает счётчик и не переключает режим. `CoUninitialize` намеренно не
    вызывается — потоки пула переиспользуются, и разбалансировка счётчика
    опаснее, чем неизрасходованный ресурс на время жизни процесса.
    """
    try:
        import comtypes
    except ImportError:  # pragma: no cover — только Windows
        return
    try:
        comtypes.CoInitializeEx(comtypes.COINIT_APARTMENTTHREADED)
    except OSError as exc:
        winerror = getattr(exc, "winerror", None)
        if winerror is None:
            winerror = getattr(exc, "args", [None])[0]
        if winerror != _RPC_E_CHANGED_MODE:
            raise


def _as_int(value: Any) -> int:
    """Привести результат COM-вызова к int (comtypes ctypes-значения)."""
    if value is None:
        return 0
    if hasattr(value, "value"):
        return int(value.value)
    return int(value)


def _as_str(value: Any) -> str:
    """Привести результат COM-вызова к str (BSTR, VARIANT или None)."""
    if value is None:
        return ""
    if hasattr(value, "value"):
        return str(value.value)
    return str(value)


def _out_values(result: Any, method: str, count: int = 1) -> List[Any]:
    """Разобрать результат COM-вызова на [out]-значения.

    comtypes отдаёт [out]-параметры одним кортежем в порядке объявления (для
    одного параметра — кортежем из одного элемента). Разбирать результат
    «наугад» нельзя: у метода, которого в этой сборке нет или у которого
    другая сигнатура, результат будет `None` или пустым, и `TypeError` из
    распаковки ничего не объясняет. Поэтому такой результат превращается в
    `ComCallError` с именем метода — иначе неверная сигнатура выглядела бы
    как ошибка в коде вызывающего.

    Args:
        result: то, что вернул `COMClient.call`.
        method: имя COM-метода — попадает в сообщение об отказе.
        count: сколько [out]-значений ожидается по RIDL.

    Raises:
        ComCallError: результат пуст (`None`) или значений не столько, сколько
            объявлено.
    """
    if result is None:
        raise ComCallError(method, message=(
            f"метод не вернул [out]-значений (получено None), а по RIDL "
            f"ожидалось {count}. Проверьте сигнатуру метода в этой сборке "
            f"SimInTech."))
    # Значение без кортежа — это [out, retval]: comtypes отдаёт его напрямую,
    # и отличить его от одиночного [out] по результату нельзя.
    values = list(result) if isinstance(result, (tuple, list)) else [result]
    if len(values) != count:
        raise ComCallError(method, message=(
            f"метод вернул {len(values)} значений вместо {count} ожидаемых "
            f"по RIDL. Проверьте сигнатуру метода в этой сборке SimInTech."))
    return values


def _to_descriptor(value: Any) -> Any:
    """Нормализовать дескриптор из результата comtypes-вызова.

    Родной дескриптор comtypes возвращается как есть — см.
    `utils.converters._to_descriptor`: подмена его нашим одноимённым классом
    ломает Read*/Write* («expected TDataDescriptor instance instead of
    TDataDescriptor»).
    """
    from ..utils.converters import is_descriptor

    if value is None:
        return TDataDescriptor()
    if is_descriptor(value):
        return value
    if isinstance(value, (tuple, list)):
        data_id = value[0] if len(value) > 0 else 0
        data_type = value[1] if len(value) > 1 else 0
        return TDataDescriptor(_as_int(data_id), _as_int(data_type))
    return TDataDescriptor()
