"""Тесты COMClient с фейковым сервером (без реального COM).

comtypes на Linux падает при импорте (COM доступен только на Windows),
поэтому модуль comtypes и comtypes.client подменяются фейками в sys.modules.
Проверяется логика клиента: connect, open_project, find_signal, обработка
ошибок, диспетчеризация Read/Write по DataType.
"""

import os
import sys
import threading
import time
import types
import warnings

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

import pytest

from simintech_api.core import com_client as cc
from simintech_api.core.com_client import SessionOwnership
from simintech_api.exceptions import (ComCallError, ComConnectionError,
                                      PackError)
from simintech_api.headless.errors import (CleanupError, OwnershipUnknownError,
                                           ProfileBusyError)
from simintech_api.headless.profile import ProfileLease
from simintech_api.model import TDataDescriptor

#: Идентичность «своего» процесса по умолчанию: создан далеко в будущем
#: относительно реальных часов, путь - штатный mmain.exe.
FAKE_CREATED_AT = 9999999999.0
FAKE_EXECUTABLE = r"C:\SimInTech\bin\mmain.exe"


class FakeLease:
    """Подменная аренда профиля: поток-владелец, busy, предупреждения."""

    def __init__(self, *, warnings=(), busy=False):
        self._warnings = tuple(warnings)
        self.busy = busy
        self.acquired = False
        self.acquire_calls = 0
        self.release_calls = []
        self.diagnostic_error = ""
        self._owner_thread = None

    @property
    def warnings(self):
        return self._warnings

    def acquire(self):
        self.acquire_calls += 1
        if self.busy:
            raise ProfileBusyError(
                "Профиль SimInTech занят другим клиентом (PID 4242)",
                holder_pid=4242,
                holder_kind="cli",
                mutex_name="Local\\sitECRT-com-session")
        if (self.acquired
                and self._owner_thread != threading.get_ident()):
            raise OwnershipUnknownError(
                "Замок удерживается другим потоком этого процесса")
        self.acquired = True
        self._owner_thread = threading.get_ident()
        return self

    def release(self, *, cleanup_confirmed=True, cleanup_error=""):
        self.release_calls.append((cleanup_confirmed, cleanup_error))
        if (self._owner_thread is not None
                and self._owner_thread != threading.get_ident()):
            raise OwnershipUnknownError(
                "Освобождение замка профиля из чужого потока запрещено")
        if not cleanup_confirmed:
            self.diagnostic_error = cleanup_error or "очистка не подтверждена"
            raise CleanupError(
                "Профиль остаётся заблокированным: "
                + self.diagnostic_error)
        self.acquired = False
        self._owner_thread = None
        return None

    def is_held(self):
        return self.acquired


class FakeServer:
    """Фейковый IMVTU_Server с минимальным набором методов."""

    def __init__(self):
        self.calls = []
        self._project_id = 42
        self._next_signal_id = 1000

    def SetNoCloseAppFlag(self, v):
        self.calls.append(("SetNoCloseAppFlag", v))

    def SetSilentMode(self, v):
        self.calls.append(("SetSilentMode", v))

    def GetProcessID(self):
        self.calls.append(("GetProcessID",))
        return 12345

    def OpenProject(self, path):
        self.calls.append(("OpenProject", path))
        return self._project_id

    def NewProject(self):
        self.calls.append(("NewProject",))
        return self._project_id

    def FindSignalData(self, name, project_id):
        self.calls.append(("FindSignalData", name, project_id))
        desc = TDataDescriptor()
        desc.DataId = self._next_signal_id
        desc.DataType = 0  # double
        return desc

    def ReadAsFloat(self, desc):
        self.calls.append(("ReadAsFloat", desc.DataId, desc.DataType))
        return 7.5

    def WriteAsFloat(self, desc, value):
        self.calls.append(("WriteAsFloat", desc.DataId, desc.DataType, value))

    def CloseProject(self, project_id):
        self.calls.append(("CloseProject", project_id))

    def ClosePack(self, pack_id):
        self.calls.append(("ClosePack", pack_id))

    def OpenTemplate(self, template):
        self.calls.append(("OpenTemplate", template))
        return self._project_id

    def SetLayerProp(self, project_id, layer_no, name, value):
        self.calls.append(("SetLayerProp", project_id, layer_no, name, value))
        return 777

    # Перечисление проектов: [out]-параметры comtypes отдаёт кортежем.
    def GetProjectCount(self):
        self.calls.append(("GetProjectCount",))
        return (2,)

    def GetProjectIdByNumber(self, number):
        self.calls.append(("GetProjectIdByNumber", number))
        return (42,)

    def GetProjectIdByFileName(self, file_name):
        self.calls.append(("GetProjectIdByFileName", file_name))
        return (43,)

    def GetActiveProject(self):
        self.calls.append(("GetActiveProject",))
        return (42,)

    def GetOpenedFileName(self, project_id):
        self.calls.append(("GetOpenedFileName", project_id))
        return (FakeVariant(r"C:\models\m.prt"),)


class FakeVariant:
    """VARIANT-значение comtypes: настоящий ответ приходит обёрнутым в `.value`."""

    def __init__(self, value):
        self.value = value


def test_connect_initializes_com_for_current_thread(monkeypatch):
    """connect() инициализирует COM в текущем потоке.

    COM привязан к потоку. Серверы, выполняющие обработчики в пуле потоков
    (MCP/FastMCP), без этого падают с CO_E_NOTINITIALIZED («Не был произведён
    вызов CoInitialize»). Проверено на реальном SimInTech.
    """
    fake = FakeServer()
    calls = []
    client = _make_client(monkeypatch, fake)
    fake_comtypes = sys.modules["comtypes"]
    fake_comtypes.CoInitializeEx = lambda mode: calls.append(mode)

    client.connect()

    assert calls == [fake_comtypes.COINIT_APARTMENTTHREADED]


def test_connect_tolerates_changed_apartment_mode(monkeypatch):
    """RPC_E_CHANGED_MODE не считается ошибкой: поток уже инициализирован."""
    fake = FakeServer()
    _install_fake_comtypes(monkeypatch, fake)

    def raise_changed_mode(mode):
        exc = OSError("changed mode")
        exc.winerror = -2147417850
        raise exc

    sys.modules["comtypes"].CoInitializeEx = raise_changed_mode

    client = _make_client(monkeypatch, fake)
    client.connect()  # не должно бросить

    assert client.connected


def _install_fake_comtypes(monkeypatch, fake: FakeServer):
    """Подменить comtypes и comtypes.client в sys.modules фейками."""
    fake_comtypes = types.ModuleType("comtypes")
    fake_client = types.ModuleType("comtypes.client")
    fake_client.CreateObject = lambda progid: fake
    fake_comtypes.client = fake_client
    # Структуры для TDataDescriptor (model.py импортирует их из comtypes)
    from simintech_api import model as _model

    class FakeStructure:
        _fields_ = [("DataId", "int"), ("DataType", "int")]

        def __init__(self, data_id=0, data_type=0):
            self.DataId = data_id
            self.DataType = data_type

    fake_comtypes.Structure = FakeStructure
    fake_comtypes.c_int64 = "int"
    fake_comtypes.c_long = "int"
    # COM инициализируется по потокам; connect() вызывает CoInitializeEx.
    fake_comtypes.COINIT_APARTMENTTHREADED = 2
    fake_comtypes.COINIT_MULTITHREADED = 0
    fake_comtypes.CoInitializeEx = lambda mode: None

    monkeypatch.setitem(sys.modules, "comtypes", fake_comtypes)
    monkeypatch.setitem(sys.modules, "comtypes.client", fake_client)

    # Пересоздаём TDataDescriptor с фейковой структурой
    _model.TDataDescriptor = type("TDataDescriptor", (FakeStructure,), {})


def _make_client(monkeypatch, fake: FakeServer, *, lease=None):

    _install_fake_comtypes(monkeypatch, fake)
    monkeypatch.setattr(sys, "platform", "win32")
    # Идентичность процесса: Win32-вызов; по умолчанию «наш» процесс снят
    # с временем создания и путём, чтобы назначение в job и завершение
    # проходили проверку ProcessIdentity. Тесты подменяют источник сами.
    monkeypatch.setattr(
        cc, "process_identity",
        lambda pid: (FAKE_CREATED_AT, FAKE_EXECUTABLE))
    monkeypatch.setattr(cc, "is_process_alive", lambda pid: False)
    # Расширенный job_object - Win32-путь: на Linux настоящие вызовы
    # недоступны, поэтому по умолчанию подменяются феками («назначение
    # удалось, процесс мёртв»). Хэндл процесса изображается равным PID.
    monkeypatch.setattr(cc.job_object, "open_process_handle",
                        lambda pid, access: (pid, 0))
    monkeypatch.setattr(cc.job_object, "process_identity_handle",
                        lambda handle: cc.process_identity(handle))
    monkeypatch.setattr(cc.job_object, "create_kill_on_close_job",
                        lambda: (777, 0))
    monkeypatch.setattr(cc.job_object, "assign_process_handle",
                        lambda job, proc: (True, 0))
    monkeypatch.setattr(cc.job_object, "close_handle", lambda handle: None)
    monkeypatch.setattr(cc, "close_handle", lambda handle: None)
    monkeypatch.setattr(cc, "terminate_owned_process",
                        lambda *args, **kwargs: False)
    if lease is None:
        lease = FakeLease()
    return cc.COMClient(silent_mode=True, lease=lease)


# ─── Тесты ─────────────────────────────────────────────────────────


def test_connect_success(monkeypatch):
    fake = FakeServer()
    client = _make_client(monkeypatch, fake)

    snapshots = [set(), {12345}]
    monkeypatch.setattr(
        "simintech_api.core.com_client.get_mmain_pids",
        lambda: snapshots.pop(0),
    )

    client.connect()
    assert client.connected
    assert ("SetNoCloseAppFlag", 1) in fake.calls
    assert ("SetSilentMode", 1) in fake.calls


def test_connect_platform_restricted(monkeypatch):
    from simintech_api.core.com_client import COMClient

    monkeypatch.setattr(sys, "platform", "linux")
    client = COMClient()
    with pytest.raises(ComConnectionError):
        client.connect()


def test_close_pack_refuses_invalid_id(monkeypatch):
    """`ClosePack` с id ≤ 0 не доходит до COM: он роняет mmain (замер 01.10.2026).

    `-1` — достижимое значение: столько возвращает `GetPackIdByFileName` для
    неоткрытого пакета. Защита стоит здесь, где id попадает в COM (ревью
    code#23), а не только этажом выше, в `Pack.close`.
    """
    fake = FakeServer()
    client = _make_client(monkeypatch, fake)
    client.connect()

    with pytest.raises(PackError):
        client.close_pack(-1)
    with pytest.raises(PackError):
        client.close_pack(0)

    assert ("ClosePack", -1) not in fake.calls
    assert ("ClosePack", 0) not in fake.calls


def test_close_pack_passes_valid_id(monkeypatch):
    """Положительный id уходит в COM как есть."""
    fake = FakeServer()
    client = _make_client(monkeypatch, fake)
    client.connect()

    client.close_pack(42)

    assert ("ClosePack", 42) in fake.calls


def test_open_project(monkeypatch):
    fake = FakeServer()
    client = _make_client(monkeypatch, fake)
    client.connect()
    pid = client.open_project("model.prt")
    assert pid == 42
    assert ("OpenProject", "model.prt") in fake.calls


def test_new_project(monkeypatch):
    fake = FakeServer()
    client = _make_client(monkeypatch, fake)
    client.connect()
    assert client.new_project() == 42


def test_get_process_id(monkeypatch):
    fake = FakeServer()
    client = _make_client(monkeypatch, fake)
    client.connect()
    assert client.get_process_id() == 12345


def test_find_signal_returns_descriptor(monkeypatch):
    fake = FakeServer()
    client = _make_client(monkeypatch, fake)
    client.connect()
    desc = client.find_signal("sig", 42)
    assert isinstance(desc, TDataDescriptor)
    assert desc.DataId == 1000
    assert desc.DataType == 0
    assert desc.is_valid


def test_call_before_connect_raises(monkeypatch):
    fake = FakeServer()
    client = _make_client(monkeypatch, fake)
    with pytest.raises(ComConnectionError):
        client.call("OpenProject", "x.prt")


def test_call_missing_method_raises(monkeypatch):
    fake = FakeServer()
    client = _make_client(monkeypatch, fake)
    client.connect()
    # Метода нет в фейковом сервере
    fake.__class__.__delattr__  # noqa — гарантируем отсутствие метода
    with pytest.raises(ComCallError):
        client.call("MissingMethod")


def test_typed_read_write_via_signal(monkeypatch):
    """Диспетчеризация Read/Write по DataType через Signal."""
    fake = FakeServer()
    client = _make_client(monkeypatch, fake)
    client.connect()

    from simintech_api import Project, Signal
    prj = Project(client, 42)
    desc = client.find_signal("sig", 42)
    sig = Signal(prj, desc, "sig")
    assert sig.read() == 7.5
    sig.write(3.0)
    assert ("ReadAsFloat", 1000, 0) in fake.calls
    assert ("WriteAsFloat", 1000, 0, 3.0) in fake.calls


def test_connect_classifies_new_pid_as_owned(monkeypatch):
    """PID, появившийся между snapshots, классифицируется как owned."""
    from simintech_api.core.com_client import SessionOwnership

    fake = FakeServer()
    client = _make_client(monkeypatch, fake)

    snapshots = [set(), {12345}]
    monkeypatch.setattr(
        "simintech_api.core.com_client.get_mmain_pids",
        lambda: snapshots.pop(0),
    )

    client.connect()

    assert client.session_pid == 12345
    assert client.ownership is SessionOwnership.OWNED


def test_connect_classifies_preexisting_pid_as_external(monkeypatch):
    """PID, существовавший до connect, не может быть убит клиентом."""
    from simintech_api.core.com_client import SessionOwnership

    fake = FakeServer()
    client = _make_client(monkeypatch, fake)

    snapshots = [{12345}, {12345}]
    monkeypatch.setattr(
        "simintech_api.core.com_client.get_mmain_pids",
        lambda: snapshots.pop(0),
    )

    client.connect()

    assert client.session_pid == 12345
    assert client.ownership is SessionOwnership.EXTERNAL
    assert ("SetNoCloseAppFlag", 1) not in fake.calls
    assert ("SetSilentMode", 1) not in fake.calls


def test_connect_classifies_unobserved_pid_as_unknown(monkeypatch):
    """Без подтверждения снимками (после перепроверки) владение неизвестно."""
    from simintech_api.core.com_client import SessionOwnership

    fake = FakeServer()
    client = _make_client(monkeypatch, fake)

    # Третий снимок — перепроверка после промаха первого (см. connect):
    # все три пусты, подтверждения нет.
    snapshots = [set(), set(), set()]
    monkeypatch.setattr(
        "simintech_api.core.com_client.get_mmain_pids",
        lambda: snapshots.pop(0),
    )

    client.connect()

    assert client.session_pid == 12345
    assert client.ownership is SessionOwnership.UNKNOWN


def test_connect_retries_snapshot_for_fresh_pid(monkeypatch):
    """Промах снимка «после» перепроверяется — без ложного UNKNOWN.

    Сканеры процессов читают таблицу не мгновенно, и свежий экземпляр мог
    не попасть в первый снимок. Перепроверка не меняет критерий: отсутствие
    PID ДО подключения и присутствие ПОСЛЕ (находка ревью simintech-mcp#41).
    """
    from simintech_api.core.com_client import SessionOwnership

    fake = FakeServer()
    client = _make_client(monkeypatch, fake)

    snapshots = [set(), set(), {12345}]
    monkeypatch.setattr(cc, "get_mmain_pids", lambda: snapshots.pop(0))

    client.connect()

    assert client.session_pid == 12345
    assert client.ownership is SessionOwnership.OWNED


def test_connect_existing_process_missed_by_snapshot_is_external(monkeypatch):
    """Процесс, созданный до активации, не наш даже при промахе снимка.

    Снимки процессов читают таблицу не мгновенно. Если живой GUI-экземпляр
    не попал в снимок «до», признак OWNED сделал бы его целью kill job'а.
    Время создания отвечает на вопрос напрямую.
    """
    from simintech_api.core.com_client import SessionOwnership

    fake = FakeServer()
    client = _make_client(monkeypatch, fake)
    monkeypatch.setattr(
        cc, "process_identity", lambda pid: (0.0, FAKE_EXECUTABLE))

    snapshots = [set(), {12345}]
    monkeypatch.setattr(cc, "get_mmain_pids", lambda: snapshots.pop(0))

    client.connect()

    assert client.session_pid == 12345
    assert client.ownership is SessionOwnership.EXTERNAL
    assert client.job_handle is None
    assert ("SetNoCloseAppFlag", 1) not in fake.calls
    assert ("SetSilentMode", 1) not in fake.calls


def test_connect_new_process_is_owned_by_creation_time(monkeypatch):
    """Процесс, созданный после начала активации, это наша сессия."""
    from simintech_api.core.com_client import SessionOwnership

    fake = FakeServer()
    client = _make_client(monkeypatch, fake)
    monkeypatch.setattr(
        cc, "process_identity", lambda pid: (time.time() + 1000.0, FAKE_EXECUTABLE))

    snapshots = [set(), {12345}]
    monkeypatch.setattr(cc, "get_mmain_pids", lambda: snapshots.pop(0))

    client.connect()

    assert client.session_pid == 12345
    assert client.ownership is SessionOwnership.OWNED
    assert client.job_handle == 777


def test_connect_clock_tolerance_keeps_fresh_process_owned(monkeypatch):
    """Допуск часов не превращает свежий процесс в EXTERNAL.

    FILETIME и `time.time()` квантуются: созданный сразу после активации
    процесс может выглядеть на доли секунды старше. Допуск покрывает это,
    но не настолько, чтобы пропустить процесс, живший до активации.
    """
    from simintech_api.core.com_client import SessionOwnership

    class _FakeTime:
        @staticmethod
        def time():
            return 1000.0

    fake = FakeServer()
    client = _make_client(monkeypatch, fake)
    monkeypatch.setattr(cc, "time", _FakeTime)
    monkeypatch.setattr(
        cc, "process_identity", lambda pid: (999.99, FAKE_EXECUTABLE))

    snapshots = [set(), {12345}]
    monkeypatch.setattr(cc, "get_mmain_pids", lambda: snapshots.pop(0))

    client.connect()

    assert client.ownership is SessionOwnership.OWNED


def _owned_client(monkeypatch, fake, *, lease=None):
    """Клиент с OWNED-сессией PID 12345 и подменными снимками процессов."""
    client = _make_client(monkeypatch, fake, lease=lease)
    snapshots = [set(), {12345}]
    monkeypatch.setattr(cc, "get_mmain_pids", lambda: snapshots.pop(0))
    return client


def test_shutdown_owned_session_waits_then_terminates_owned_process(monkeypatch):
    """Managed shutdown ждёт свой процесс и завершает его по идентичности.

    После неудачных попыток исход - False, а аренда профиля остаётся
    удержанной с диагностикой (fail-closed), а не отпускается догадкой.
    """

    fake = FakeServer()
    lease = FakeLease()
    client = _owned_client(monkeypatch, fake, lease=lease)
    monkeypatch.setattr(cc, "is_process_alive", lambda pid: True)
    waited = []
    monkeypatch.setattr(
        cc, "_wait_owned_gone",
        lambda identity, timeout: (
            waited.append((identity.pid, timeout)) or False))
    terminated = []
    monkeypatch.setattr(
        cc, "terminate_owned_process",
        lambda pid, created, exe, timeout_s=0, exit_code=0: (
            terminated.append((pid, created, exe, timeout_s, exit_code))
            or False))
    closed = []
    monkeypatch.setattr(cc, "close_handle",
                        lambda handle: closed.append(handle))

    client.connect()
    assert client.ownership is SessionOwnership.OWNED
    result = client.shutdown()

    assert result is False
    assert waited == [(12345, cc._GRACE_TIMEOUT),
                      (12345, cc._KILL_CONFIRM_TIMEOUT)]
    assert terminated == [(
        12345, FAKE_CREATED_AT, FAKE_EXECUTABLE,
        cc._KILL_CONFIRM_TIMEOUT, 1)]
    assert closed == [777]
    assert not client.connected
    assert lease.acquired is True
    assert lease.release_calls[-1][0] is False
    assert lease.diagnostic_error
    calls_before = len(lease.release_calls)
    client.disconnect()
    assert lease.acquired is True
    assert len(lease.release_calls) == calls_before


def test_shutdown_owned_session_does_not_kill_after_graceful_exit(monkeypatch):
    """Если свой процесс ушёл сам после release, terminate не вызывается."""
    fake = FakeServer()
    lease = FakeLease()
    client = _owned_client(monkeypatch, fake, lease=lease)
    monkeypatch.setattr(cc, "is_process_alive", lambda pid: False)
    terminated = []
    monkeypatch.setattr(cc, "terminate_owned_process",
                        lambda *args, **kwargs: terminated.append(args))

    client.connect()
    assert client.ownership is SessionOwnership.OWNED

    assert client.shutdown() is True
    assert terminated == []
    assert lease.acquired is False
    assert lease.release_calls == [(True, "")]


def test_shutdown_reports_true_when_termination_confirmed(monkeypatch):
    """Завершение подтверждено проверкой идентичности - True и аренда снята."""

    fake = FakeServer()
    lease = FakeLease()
    client = _owned_client(monkeypatch, fake, lease=lease)
    monkeypatch.setattr(cc, "is_process_alive", lambda pid: True)
    results = [False, True]
    waited = []
    monkeypatch.setattr(
        cc, "_wait_owned_gone",
        lambda identity, timeout: waited.append(identity.pid) or results.pop(0))
    terminated = []
    monkeypatch.setattr(
        cc, "terminate_owned_process",
        lambda pid, created, exe, timeout_s=0, exit_code=0: (
            terminated.append((pid, created, exe, timeout_s, exit_code))
            or True))

    client.connect()
    assert client.shutdown() is True

    assert terminated == [(
        12345, FAKE_CREATED_AT, FAKE_EXECUTABLE,
        cc._KILL_CONFIRM_TIMEOUT, 1)]
    assert waited == [12345, 12345]
    assert lease.acquired is False
    assert lease.release_calls == [(True, "")]


def test_shutdown_external_session_never_kills(monkeypatch):
    """Attached/external session не завершается managed shutdown."""
    fake = FakeServer()
    lease = FakeLease()
    client = _make_client(monkeypatch, fake, lease=lease)
    snapshots = [{12345}, {12345}]
    monkeypatch.setattr(cc, "get_mmain_pids", lambda: snapshots.pop(0))
    waited = []
    monkeypatch.setattr(
        cc, "_wait_owned_gone",
        lambda identity, timeout: waited.append(identity) or False)
    terminated = []
    monkeypatch.setattr(cc, "terminate_owned_process",
                        lambda *args, **kwargs: terminated.append(args))

    client.connect()
    assert client.ownership is SessionOwnership.EXTERNAL

    assert client.shutdown() is True
    assert waited == []
    assert terminated == []
    assert not client.connected
    assert lease.acquired is False


def test_shutdown_unknown_session_gone_is_not_killed(monkeypatch):
    """UNKNOWN-сессия не даёт shutdown права завершать процесс."""
    fake = FakeServer()
    lease = FakeLease()
    client = _make_client(monkeypatch, fake, lease=lease)
    snapshots = [set(), set(), set()]
    monkeypatch.setattr(cc, "get_mmain_pids", lambda: snapshots.pop(0))
    terminated = []
    monkeypatch.setattr(cc, "terminate_owned_process",
                        lambda *args, **kwargs: terminated.append(args))

    client.connect()
    assert client.ownership is SessionOwnership.UNKNOWN

    assert client.shutdown() is True
    assert terminated == []
    assert lease.acquired is False


def test_shutdown_unknown_alive_keeps_profile_and_does_not_kill(monkeypatch):
    """UNKNOWN с живым процессом: чужой/недоказанный не убиваем, профиль держим."""
    fake = FakeServer()
    lease = FakeLease()
    client = _make_client(monkeypatch, fake, lease=lease)
    snapshots = [set(), set(), set()]
    monkeypatch.setattr(cc, "get_mmain_pids", lambda: snapshots.pop(0))
    monkeypatch.setattr(cc, "is_process_alive", lambda pid: True)
    terminated = []
    monkeypatch.setattr(cc, "terminate_owned_process",
                        lambda *args, **kwargs: terminated.append(args))

    client.connect()
    assert client.ownership is SessionOwnership.UNKNOWN

    assert client.shutdown() is False
    assert terminated == []
    assert lease.acquired is True
    assert lease.release_calls[-1][0] is False
    assert lease.diagnostic_error
    assert not client.connected


def test_shutdown_refuses_unproven_kill_pids(monkeypatch):
    """Произвольный kill_pids отвергается без taskkill и без закрытия сессии."""
    fake = FakeServer()
    lease = FakeLease()
    client = _owned_client(monkeypatch, fake, lease=lease)
    monkeypatch.setattr(cc, "is_process_alive", lambda pid: True)
    terminated = []
    monkeypatch.setattr(cc, "terminate_owned_process",
                        lambda *args, **kwargs: terminated.append(args))

    client.connect()
    assert client.shutdown(kill_pids=[999, 888]) is False
    assert client.shutdown(kill_pids=[999, 12345]) is False

    assert terminated == []
    assert lease.acquired is True
    assert lease.release_calls == []
    assert client.connected is True


def test_shutdown_allows_own_confirmed_pid_in_kill_pids(monkeypatch):
    """Собственный подтверждённый PID сессии в kill_pids допустим."""
    fake = FakeServer()
    lease = FakeLease()
    client = _owned_client(monkeypatch, fake, lease=lease)
    monkeypatch.setattr(cc, "is_process_alive", lambda pid: True)
    monkeypatch.setattr(cc, "_GRACE_TIMEOUT", 0.0)
    monkeypatch.setattr(cc, "_KILL_CONFIRM_TIMEOUT", 0.0)
    terminated = []
    monkeypatch.setattr(cc, "terminate_owned_process",
                        lambda *args, **kwargs: terminated.append(args))

    client.connect()
    assert client.shutdown(kill_pids=[12345]) is False
    assert len(terminated) == 1
    assert terminated[0][0] == 12345


@pytest.mark.parametrize("current", [
    (FAKE_CREATED_AT + 10.0, FAKE_EXECUTABLE),
    (FAKE_CREATED_AT, r"C:\Other\mmain.exe"),
], ids=["creation-time", "executable-path"])
def test_shutdown_does_not_touch_reused_pid(monkeypatch, current):
    """Чужой процесс с тем же PID (другая идентичность) не завершается."""
    fake = FakeServer()
    lease = FakeLease()
    client = _owned_client(monkeypatch, fake, lease=lease)
    monkeypatch.setattr(cc, "is_process_alive", lambda pid: True)
    terminated = []
    monkeypatch.setattr(cc, "terminate_owned_process",
                        lambda *args, **kwargs: terminated.append(args))

    client.connect()
    assert client.ownership is SessionOwnership.OWNED
    # После connect PID занят уже другим процессом (другая идентичность).
    monkeypatch.setattr(cc, "process_identity", lambda pid: current)

    # Свой процесс уже исчез, PID занят чужим: завершения нет, а очистка
    # собственного процесса подтверждена исчезновением его идентичности.
    assert client.shutdown() is True
    assert terminated == []
    assert lease.acquired is False


def test_shutdown_unknown_identity_does_not_kill_or_release(monkeypatch):
    """Нечитаемая идентичность живого процесса - отказ без завершения."""
    fake = FakeServer()
    lease = FakeLease()
    client = _owned_client(monkeypatch, fake, lease=lease)
    monkeypatch.setattr(cc, "is_process_alive", lambda pid: True)
    monkeypatch.setattr(cc, "_GRACE_TIMEOUT", 0.0)
    monkeypatch.setattr(cc, "_KILL_CONFIRM_TIMEOUT", 0.0)
    terminated = []
    monkeypatch.setattr(cc, "terminate_owned_process",
                        lambda *args, **kwargs: terminated.append(args))

    client.connect()
    # После connect идентичность живого процесса стала нечитаемой.
    monkeypatch.setattr(cc, "process_identity", lambda pid: None)
    assert client.shutdown() is False

    assert terminated == []
    assert lease.acquired is True
    assert lease.release_calls[-1][0] is False
    assert lease.diagnostic_error


def test_shutdown_unproven_identity_at_connect_does_not_kill(monkeypatch):
    """Без зафиксированной идентичности job и завершение не трогают процесс."""

    fake = FakeServer()
    lease = FakeLease()
    client = _owned_client(monkeypatch, fake, lease=lease)
    monkeypatch.setattr(cc, "process_identity", lambda pid: None)
    monkeypatch.setattr(cc, "is_process_alive", lambda pid: True)
    monkeypatch.setattr(cc, "_GRACE_TIMEOUT", 0.0)
    monkeypatch.setattr(cc, "_KILL_CONFIRM_TIMEOUT", 0.0)
    assigned = []
    monkeypatch.setattr(cc.job_object, "assign_process_handle",
                        lambda job, proc: assigned.append(proc) or (True, 0))
    terminated = []
    monkeypatch.setattr(cc, "terminate_owned_process",
                        lambda *args, **kwargs: terminated.append(args))

    client.connect()

    assert client.ownership is SessionOwnership.OWNED
    assert client.job_handle is None
    assert client.job_error != 0
    assert assigned == []

    assert client.shutdown() is False
    assert terminated == []
    assert lease.acquired is True


# ─── Аренда профиля: та же, что у headless-исполнителя ─────────────


def test_connect_takes_profile_lease_before_create_object(monkeypatch):
    """Аренда берётся до CreateObject: busy-профиль не создаёт COM-объект."""
    fake = FakeServer()
    lease = FakeLease()
    client = _owned_client(monkeypatch, fake, lease=lease)
    seen = []
    monkeypatch.setattr(
        sys.modules["comtypes.client"], "CreateObject",
        lambda progid: seen.append(("create", lease.acquired)) or fake)

    client.connect()

    assert seen == [("create", True)]
    assert lease.acquire_calls == 1
    assert client.connected


def test_connect_busy_profile_refused_before_create_object(monkeypatch):
    """Занятый профиль - явный ProfileBusyError до CreateObject."""
    fake = FakeServer()
    lease = FakeLease(busy=True)
    client = _owned_client(monkeypatch, fake, lease=lease)
    created = []
    monkeypatch.setattr(
        sys.modules["comtypes.client"], "CreateObject",
        lambda progid: created.append(progid) or fake)

    with pytest.raises(ProfileBusyError) as exc:
        client.connect()

    assert created == []
    assert exc.value.holder_pid == 4242
    assert exc.value.holder_kind == "cli"
    assert lease.release_calls == []
    assert client.connected is False


def test_connect_repeat_is_idempotent(monkeypatch):
    """Повторный connect не перехватывает аренду и не создаёт новый объект."""
    fake = FakeServer()
    lease = FakeLease()
    client = _owned_client(monkeypatch, fake, lease=lease)
    created = []
    monkeypatch.setattr(
        sys.modules["comtypes.client"], "CreateObject",
        lambda progid: created.append(progid) or fake)

    assert client.connect() is client
    assert client.connect() is client

    assert created == ["mmain.MVTU_Server"]
    assert lease.acquire_calls == 1
    assert lease.acquired is True


def test_connect_again_after_confirmed_shutdown_reacquires_lease(monkeypatch):
    """После подтверждённого shutdown аренда отпущена и берётся заново."""
    fake = FakeServer()
    lease = FakeLease()
    client = _owned_client(monkeypatch, fake, lease=lease)

    client.connect()
    assert client.shutdown() is True
    assert lease.acquired is False

    snapshots = [set(), {12345}]
    monkeypatch.setattr(cc, "get_mmain_pids", lambda: snapshots.pop(0))
    client.connect()

    assert lease.acquire_calls == 2
    assert lease.acquired is True


def test_connect_warns_on_abandoned_profile_lease(monkeypatch):
    """WAIT_ABANDONED от аренды доходит до вызывающего предупреждением."""
    fake = FakeServer()
    lease = FakeLease(warnings=(
        "WAIT_ABANDONED: прежний держатель замка профиля завершился аварийно",
    ))
    client = _owned_client(monkeypatch, fake, lease=lease)

    with pytest.warns(UserWarning, match="WAIT_ABANDONED"):
        client.connect()

    assert client.connected
    assert lease.acquired is True


def test_disconnect_release_from_foreign_thread_raises(monkeypatch):
    """Освобождение аренды из чужого потока - OwnershipUnknownError."""
    fake = FakeServer()
    lease = FakeLease()
    client = _owned_client(monkeypatch, fake, lease=lease)
    client.connect()

    errors = []

    def worker():
        try:
            client.disconnect()
        except BaseException as exc:                          # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()

    assert len(errors) == 1
    assert isinstance(errors[0], OwnershipUnknownError)
    assert lease.acquired is True


def test_failed_connect_releases_lease_when_no_server_created(monkeypatch):
    """Отказ CreateObject до сервера releases аренду подтверждённо."""
    fake = FakeServer()
    lease = FakeLease()
    client = _owned_client(monkeypatch, fake, lease=lease)

    def fail_create(progid):
        raise RuntimeError("COM недоступен")

    monkeypatch.setattr(
        sys.modules["comtypes.client"], "CreateObject", fail_create)

    with pytest.raises(ComConnectionError):
        client.connect()

    assert lease.acquired is False
    assert lease.release_calls == [(True, "")]
    assert client.connected is False


def test_disconnect_keeps_lease_while_owned_process_alive(monkeypatch):
    """disconnect не отпускает аренду при живом OWNED-процессе."""
    fake = FakeServer()
    lease = FakeLease()
    client = _owned_client(monkeypatch, fake, lease=lease)
    monkeypatch.setattr(cc, "is_process_alive", lambda pid: True)
    client.connect()

    client.disconnect()

    assert lease.acquired is True
    assert lease.release_calls == []
    with pytest.raises(OwnershipUnknownError):
        client.connect()


def test_connect_joins_shared_profile_lock(monkeypatch, tmp_path):
    """COM-клиент делит аренду профиля с headless-исполнителем."""
    from simintech_api.headless import profile as headless_profile
    from simintech_api.headless.profile import ProfileMutex

    class FakeBackend:
        def __init__(self):
            self.holder = None

        def supported(self):
            return True

        def create(self, name):
            return 100

        def wait(self, handle, timeout_ms):
            if self.holder is None:
                self.holder = handle
                return headless_profile.WAIT_OBJECT_0
            return headless_profile.WAIT_TIMEOUT

        def release(self, handle):
            if self.holder == handle:
                self.holder = None
            return True

        def close(self, handle):
            pass

    monkeypatch.setattr(headless_profile, "_process_owner", None)
    backend = FakeBackend()
    owner_file = str(tmp_path / "sitECRT-com-session.owner")
    state_file = str(tmp_path / "sitECRT-com-session.state.json")
    lease1 = ProfileLease(
        mutex=ProfileMutex(backend=backend, owner_kind="com",
                           owner_file=owner_file, state_file=state_file))
    client1 = _owned_client(monkeypatch, FakeServer(), lease=lease1)
    client1.connect()
    try:
        assert lease1.acquired
        # Повторный захват владельцем идемпотентен.
        lease1.acquire()
        assert lease1.acquired

        lease2 = ProfileLease(
            mutex=ProfileMutex(backend=backend, owner_kind="cli",
                               owner_file=owner_file, state_file=state_file))
        client2 = _make_client(monkeypatch, FakeServer(), lease=lease2)
        created = []
        monkeypatch.setattr(
            sys.modules["comtypes.client"], "CreateObject",
            lambda progid: created.append(progid) or FakeServer())
        with pytest.raises(ProfileBusyError) as exc:
            client2.connect()
        assert created == []
        assert exc.value.holder_pid == os.getpid()
    finally:
        if lease1.is_held():
            try:
                lease1.release()
            except Exception:                                      # noqa: BLE001
                pass


def test_process_scanners_survive_undecodable_output(monkeypatch):
    """Скан процессов переживает недекодируемый вывод (cp866 под PYTHONUTF8).

    Живой случай 01.10.2026: под `PYTHONUTF8=1` текстовый режим `subprocess`
    декодирует вывод как UTF-8, а `tasklist`/`wmic` на русской консоли пишут
    в cp866 — поток-читатель падал `UnicodeDecodeError`, и фикстура владения
    процессами срывалась в setup. Лечение — `errors="replace"` у всех трёх
    сканеров; тест держит флаг (находка ревью: ветка была без сторожа).
    """
    import sys

    from simintech_api.utils import processes as proc

    monkeypatch.setattr(sys, "platform", "win32")
    seen = []

    def fake_run(argv, **kwargs):
        seen.append(kwargs)
        payload = "Имя образа: mmain.exe 1234\r\n".encode("cp866")
        # Строгий декодер на этом выводе падает — как падал поток-читатель.
        text = payload.decode(kwargs.get("encoding") or "utf-8",
                              errors=kwargs.get("errors", "strict"))

        class _Completed:
            stdout = text
            returncode = 0

        return _Completed()

    monkeypatch.setattr(proc.subprocess, "run", fake_run)
    pids = proc.get_mmain_pids()

    assert len(seen) == 3, "опрошены не все три сканера"
    assert pids == set(), (
        "подделка не изображает mmain — проверяется только устойчивость кода")


def test_open_template_passes_path_and_returns_id(monkeypatch):
    """open_template() — тонкая обёртка: путь уходит в COM как есть."""
    fake = FakeServer()
    client = _make_client(monkeypatch, fake)
    client.connect()

    assert client.open_template(r"C:\TPL\Схема.prt") == 42
    assert ("OpenTemplate", r"C:\TPL\Схема.prt") in fake.calls


def test_set_layer_prop_stringifies_value(monkeypatch):
    """Значение свойства слоя уходит строкой: COM ждёт BSTR.

    Число без преобразования comtypes отверг бы, поэтому контракт «строка»
    надо удерживать явно.
    """
    fake = FakeServer()
    client = _make_client(monkeypatch, fake)
    client.connect()

    handle = client.set_layer_prop(42, 0, "endtime", 2.5)

    assert handle == 777
    assert ("SetLayerProp", 42, 0, "endtime", "2.5") in fake.calls


def test_set_layer_prop_reports_zero_when_layer_rejects(monkeypatch):
    """Возврат 0 означает, что свойство не принято (нет расчётного слоя)."""
    fake = FakeServer()
    client = _make_client(monkeypatch, fake)
    client.connect()
    monkeypatch.setattr(fake, "SetLayerProp", lambda *a: 0)

    assert client.set_layer_prop(42, 0, "endtime", "1") == 0


# ─── Перечисление открытых проектов ────────────────────────────────
#
# Методы адресуются номером или именем файла проекта, а не объектом, и живут
# на клиенте. На живом SimInTech не проверены: тесты фиксируют имя метода,
# порядок аргументов и разбор [out]-результата.


def test_get_project_count_reads_out_value(monkeypatch):
    fake = FakeServer()
    client = _make_client(monkeypatch, fake)
    client.connect()

    assert client.get_project_count() == 2
    assert ("GetProjectCount",) in fake.calls


def test_get_project_id_by_number_passes_number(monkeypatch):
    fake = FakeServer()
    client = _make_client(monkeypatch, fake)
    client.connect()

    assert client.get_project_id_by_number(1) == 42
    assert ("GetProjectIdByNumber", 1) in fake.calls


def test_get_project_id_by_file_name_passes_name(monkeypatch):
    fake = FakeServer()
    client = _make_client(monkeypatch, fake)
    client.connect()

    assert client.get_project_id_by_file_name("model.prt") == 43
    assert ("GetProjectIdByFileName", "model.prt") in fake.calls


def test_get_active_project_reads_out_value(monkeypatch):
    fake = FakeServer()
    client = _make_client(monkeypatch, fake)
    client.connect()

    assert client.get_active_project() == 42
    assert ("GetActiveProject",) in fake.calls


def test_get_opened_file_name_unwraps_variant(monkeypatch):
    """`[out] VARIANT*` приходит обёрнутым в `.value` — разворачиваем."""
    fake = FakeServer()
    client = _make_client(monkeypatch, fake)
    client.connect()

    assert client.get_opened_file_name(42) == r"C:\models\m.prt"
    assert ("GetOpenedFileName", 42) in fake.calls


def test_get_opened_file_name_returns_empty_string_for_none(monkeypatch):
    """`None` в VARIANT — пустая строка: проект не связан с файлом."""
    fake = FakeServer()
    client = _make_client(monkeypatch, fake)
    client.connect()
    monkeypatch.setattr(fake, "GetOpenedFileName", lambda *a: (None,))

    assert client.get_opened_file_name(42) == ""


@pytest.mark.parametrize("method,attr", [
    ("get_project_count", "GetProjectCount"),
    ("get_active_project", "GetActiveProject"),
])
@pytest.mark.parametrize("answer", [None, ()])
def test_project_enumeration_refuses_without_out_value(monkeypatch, method, attr,
                                                       answer):
    """Пустой результат — понятный отказ с именем метода, а не TypeError."""
    fake = FakeServer()
    client = _make_client(monkeypatch, fake)
    client.connect()
    monkeypatch.setattr(fake, attr, lambda *a: answer)

    with pytest.raises(ComCallError) as exc:
        getattr(client, method)()

    assert attr in str(exc.value)


# ─── Job-объект: уборка процесса OWNED-сессии ──────────────────────
#
# Процесс OWNED-сессии назначается в job с KILL_ON_JOB_CLOSE (живой замер
# 02.10.2026: назначение существующего -Embedding-процесса и снятие ядром
# при смерти держателя, n=2). Контракт клиента: OWNED защищается,
# EXTERNAL/UNKNOWN — никогда; отказ назначения не ломает сессию;
# disconnect живой процесс не убивает (закрывает хэндл только у мёртвого).


def test_connect_owned_assigns_kill_on_close_job(monkeypatch):
    """OWNED-сессия назначается в job сразу при connect."""

    fake = FakeServer()
    client = _make_client(monkeypatch, fake)
    snapshots = [set(), {12345}]
    monkeypatch.setattr(cc, "get_mmain_pids", lambda: snapshots.pop(0))
    assigned = []
    monkeypatch.setattr(cc.job_object, "assign_process_handle",
                        lambda job, proc: (assigned.append(proc)
                                           or (True, 0)))

    client.connect()

    assert assigned == [12345]
    assert client.job_handle == 777
    assert client.job_error == 0


def test_connect_external_session_never_assigns_job(monkeypatch):
    """Чужой (EXTERNAL) процесс в job не назначается никогда."""

    fake = FakeServer()
    client = _make_client(monkeypatch, fake)
    snapshots = [{12345}, {12345}]
    monkeypatch.setattr(cc, "get_mmain_pids", lambda: snapshots.pop(0))
    assigned = []
    monkeypatch.setattr(cc.job_object, "assign_process_handle",
                        lambda job, proc: (assigned.append(proc)
                                           or (True, 0)))

    client.connect()

    assert assigned == []
    assert client.job_handle is None


def test_connect_survives_job_refusal(monkeypatch):
    """Отказ назначения не является отказом сессии (работа без уборки)."""

    fake = FakeServer()
    client = _make_client(monkeypatch, fake)
    snapshots = [set(), {12345}]
    monkeypatch.setattr(cc, "get_mmain_pids", lambda: snapshots.pop(0))
    monkeypatch.setattr(cc.job_object, "create_kill_on_close_job",
                        lambda: (None, 5))

    client.connect()

    assert client.connected
    assert client.job_handle is None
    assert client.job_error == 5


def test_disconnect_keeps_job_while_process_alive(monkeypatch):
    """disconnect не завершает живой процесс: хэндл job'а — у клиента."""
    fake = FakeServer()
    client = _make_client(monkeypatch, fake)
    snapshots = [set(), {12345}]
    monkeypatch.setattr(cc, "get_mmain_pids", lambda: snapshots.pop(0))
    closed = []
    monkeypatch.setattr(cc, "close_handle",
                        lambda handle: closed.append(handle))
    monkeypatch.setattr(cc, "is_process_alive", lambda pid: True)

    client.connect()
    client.disconnect()

    assert closed == []
    assert client.job_handle == 777


def test_disconnect_closes_job_when_process_dead(monkeypatch):
    """Мёртвый процесс: хэндл job'а закрывается (закрытие ничего не завершает)."""
    fake = FakeServer()
    client = _make_client(monkeypatch, fake)
    snapshots = [set(), {12345}]
    monkeypatch.setattr(cc, "get_mmain_pids", lambda: snapshots.pop(0))
    closed = []
    monkeypatch.setattr(cc, "close_handle",
                        lambda handle: closed.append(handle))
    monkeypatch.setattr(cc, "is_process_alive", lambda pid: False)

    client.connect()
    client.disconnect()

    assert closed == [777]
    assert client.job_handle is None


def test_shutdown_closes_job_after_termination(monkeypatch):
    """После завершения процесса сессии хэндл job'а закрывается."""
    fake = FakeServer()
    client = _make_client(monkeypatch, fake)
    snapshots = [set(), {12345}]
    monkeypatch.setattr(cc, "get_mmain_pids", lambda: snapshots.pop(0))
    killed = []
    monkeypatch.setattr(cc, "terminate_owned_process",
                        lambda *args, **kwargs: killed.append(args))
    closed = []
    monkeypatch.setattr(cc, "close_handle",
                        lambda handle: closed.append(handle))
    monkeypatch.setattr(cc, "is_process_alive", lambda pid: False)

    client.connect()
    client.shutdown()

    assert killed == []
    assert closed == [777]
    assert client.job_handle is None


def test_job_guard_refuses_foreign_process_with_same_pid(monkeypatch):
    """Расширенный job_object сверяет идентичность и чужой PID не берёт."""

    fake = FakeServer()
    client = _make_client(monkeypatch, fake)
    snapshots = [set(), {12345}]
    monkeypatch.setattr(cc, "get_mmain_pids", lambda: snapshots.pop(0))
    monkeypatch.setattr(
        cc.job_object, "process_identity_handle",
        lambda handle: (FAKE_CREATED_AT + 10.0, FAKE_EXECUTABLE))
    assigned = []
    monkeypatch.setattr(cc.job_object, "assign_process_handle",
                        lambda job, proc: assigned.append(proc) or (True, 0))

    client.connect()

    assert client.connected
    assert assigned == []
    assert client.job_handle is None
    assert client.job_error != 0


def test_connect_path_only_identity_is_not_ownership_proof(monkeypatch):
    """Путь mmain.exe без времени создания не доказывает тот же процесс."""
    fake = FakeServer()
    lease = FakeLease()
    client = _owned_client(monkeypatch, fake, lease=lease)
    monkeypatch.setattr(
        cc, "process_identity", lambda pid: (None, FAKE_EXECUTABLE))
    monkeypatch.setattr(cc, "is_process_alive", lambda pid: True)
    monkeypatch.setattr(cc, "_GRACE_TIMEOUT", 0.0)
    monkeypatch.setattr(cc, "_KILL_CONFIRM_TIMEOUT", 0.0)
    assigned = []
    monkeypatch.setattr(cc.job_object, "assign_process_handle",
                        lambda job, proc: assigned.append(proc) or (True, 0))
    terminated = []
    monkeypatch.setattr(cc, "terminate_owned_process",
                        lambda *args, **kwargs: terminated.append(args))

    client.connect()

    assert client.ownership is SessionOwnership.OWNED
    assert client.session_identity is not None
    assert client.session_identity.created_at is None
    assert assigned == []
    assert client.job_handle is None
    assert client.job_error != 0

    assert client.shutdown() is False
    assert terminated == []
    assert lease.acquired is True
    assert lease.release_calls[-1][0] is False


@pytest.mark.parametrize("current", [
    (None, FAKE_EXECUTABLE),
    (FAKE_CREATED_AT, ""),
], ids=["missing-creation-time", "missing-executable"])
def test_identity_missing_field_is_unknown_not_gone(monkeypatch, current):
    """Нечитаемое поле идентичности живого процесса - unknown, не исчезновение.

    Ни отсутствие времени создания, ни отсутствие пути у текущего чтения не
    доказывают, что свой процесс умер: disconnect не отпускает аренду, а
    shutdown не завершает процесс и возвращает False.
    """
    fake = FakeServer()
    lease = FakeLease()
    client = _owned_client(monkeypatch, fake, lease=lease)
    monkeypatch.setattr(cc, "is_process_alive", lambda pid: True)
    monkeypatch.setattr(cc, "_GRACE_TIMEOUT", 0.0)
    monkeypatch.setattr(cc, "_KILL_CONFIRM_TIMEOUT", 0.0)
    terminated = []
    monkeypatch.setattr(cc, "terminate_owned_process",
                        lambda *args, **kwargs: terminated.append(args))

    client.connect()
    # После connect текущее чтение идентичности теряет одно поле.
    monkeypatch.setattr(cc, "process_identity", lambda pid: current)

    client.disconnect()
    assert lease.acquired is True
    assert lease.release_calls == []

    assert client.shutdown() is False
    assert terminated == []
    assert lease.acquired is True
    assert lease.release_calls[-1][0] is False
    assert lease.diagnostic_error


@pytest.mark.parametrize("getpid", ["raises", "zero"], ids=["raises", "zero"])
def test_connect_server_without_pid_keeps_lease_blocked(monkeypatch, getpid):
    """Созданный сервер без PID: очистка не подтверждена, аренда не снята."""
    fake = FakeServer()
    lease = FakeLease()
    client = _owned_client(monkeypatch, fake, lease=lease)
    if getpid == "raises":
        def fail_pid():
            raise RuntimeError("GetProcessID недоступен")
        monkeypatch.setattr(fake, "GetProcessID", fail_pid)
    else:
        monkeypatch.setattr(fake, "GetProcessID", lambda: 0)
    created = []
    monkeypatch.setattr(
        sys.modules["comtypes.client"], "CreateObject",
        lambda progid: created.append(progid) or fake)

    client.connect()

    assert created == ["mmain.MVTU_Server"]
    assert client.ownership is SessionOwnership.UNKNOWN
    assert client.session_pid in (None, 0)
    assert client._server_created is True

    client.disconnect()
    assert lease.acquired is True
    assert lease.release_calls
    assert all(confirmed is False
               for confirmed, _ in lease.release_calls)
    assert lease.diagnostic_error

    assert client.shutdown() is False
    assert lease.acquired is True
    assert all(confirmed is False
               for confirmed, _ in lease.release_calls)


def test_connect_warning_as_error_releases_lease_without_server(monkeypatch):
    """warnings-as-errors на WAIT_ABANDONED не оставляет аренду без сервера."""
    fake = FakeServer()
    lease = FakeLease(warnings=(
        "WAIT_ABANDONED: прежний держатель замка профиля завершился аварийно",
    ))
    client = _owned_client(monkeypatch, fake, lease=lease)
    created = []
    monkeypatch.setattr(
        sys.modules["comtypes.client"], "CreateObject",
        lambda progid: created.append(progid) or fake)

    with warnings.catch_warnings():
        warnings.simplefilter("error", UserWarning)
        with pytest.raises(UserWarning):
            client.connect()

    assert created == []
    assert client.connected is False
    assert lease.acquired is False
    assert lease.release_calls == [(True, "")]


def test_connect_broken_lease_warnings_releases_lease_without_server(monkeypatch):
    """Сбой чтения warnings аренды освобождает аренду до CreateObject."""
    class BrokenWarningsLease(FakeLease):
        @property
        def warnings(self):
            raise RuntimeError("warnings недоступны")

    fake = FakeServer()
    lease = BrokenWarningsLease()
    client = _owned_client(monkeypatch, fake, lease=lease)
    created = []
    monkeypatch.setattr(
        sys.modules["comtypes.client"], "CreateObject",
        lambda progid: created.append(progid) or fake)

    with pytest.raises(RuntimeError, match="warnings"):
        client.connect()

    assert created == []
    assert client.connected is False
    assert lease.acquired is False
    assert lease.release_calls == [(True, "")]
