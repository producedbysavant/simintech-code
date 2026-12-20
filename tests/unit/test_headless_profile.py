"""Аренда профиля SimInTech: mutex, owner/state, busy, abandoned, потоки."""

import json
import os
import sys
import tempfile
import threading

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

import pytest  # noqa: E402

from simintech_api.headless import profile  # noqa: E402
from simintech_api.headless.errors import (  # noqa: E402
    CleanupError,
    HeadlessError,
    OwnershipUnknownError,
    ProfileBusyError,
)


class FakeBackend:
    def __init__(self, *, supported=True):
        self.is_supported = supported
        self.holder = None
        self.next_handle = 100
        self.wait_results = []
        self.create_fails = False
        self.release_ok = True
        self.created = []
        self.waits = []
        self.releases = []
        self.closed = []

    def supported(self):
        return self.is_supported

    def create(self, name):
        if self.create_fails:
            return None
        handle = self.next_handle
        self.next_handle += 1
        self.created.append((name, handle))
        return handle

    def wait(self, handle, timeout_ms):
        self.waits.append((handle, timeout_ms))
        if self.wait_results:
            result = self.wait_results.pop(0)
            if result == profile.WAIT_ABANDONED:
                self.holder = handle
            return result
        if self.holder is None:
            self.holder = handle
            return profile.WAIT_OBJECT_0
        return profile.WAIT_TIMEOUT

    def release(self, handle):
        self.releases.append(handle)
        if not self.release_ok:
            return False
        if self.holder == handle:
            self.holder = None
        return True

    def close(self, handle):
        self.closed.append(handle)


@pytest.fixture
def profile_files(monkeypatch, tmp_path):
    monkeypatch.setattr(
        profile, "OWNER_FILE",
        str(tmp_path / "sitECRT-com-session.owner"))
    monkeypatch.setattr(
        profile, "STATE_FILE",
        str(tmp_path / "sitECRT-com-session.state.json"))
    monkeypatch.setattr(profile, "_process_owner", None)
    return tmp_path


def _write_owner_files(tmp_path, pid, state):
    (tmp_path / "sitECRT-com-session.owner").write_text(
        str(pid), encoding="ascii")
    (tmp_path / "sitECRT-com-session.state.json").write_text(
        json.dumps(state), encoding="utf-8")


def test_mutex_name_and_owner_file_defaults():
    assert profile.MUTEX_NAME == "Local\\sitECRT-com-session"
    assert os.path.basename(profile.OWNER_FILE) == (
        "sitECRT-com-session.owner")
    assert os.path.dirname(profile.OWNER_FILE) == tempfile.gettempdir()
    assert os.path.dirname(profile.STATE_FILE) == tempfile.gettempdir()
    assert os.path.basename(profile.STATE_FILE) == (
        "sitECRT-com-session.state.json")


def test_acquire_writes_owner_and_state_and_release_removes(profile_files):
    backend = FakeBackend()
    lease = profile.ProfileLease(
        owner_kind="cli", opid="op-1", backend=backend)
    with lease:
        assert lease.acquired is True
        assert lease.is_held() is True
        assert backend.created == [(profile.MUTEX_NAME, 100)]
        assert backend.waits == [(100, 0)]
        owner = profile_files / "sitECRT-com-session.owner"
        state_path = profile_files / "sitECRT-com-session.state.json"
        assert owner.read_text(encoding="ascii") == str(os.getpid())
        state = json.loads(state_path.read_text(encoding="utf-8"))
        assert state["owner_kind"] == "cli"
        assert state["pid"] == os.getpid()
        assert state["opid"] == "op-1"
        assert state["mutex_name"] == profile.MUTEX_NAME
        assert isinstance(state["acquired_at"], float)
        assert state["cleanup_status"] == "active"
        assert profile.holder_pid() == os.getpid()
        info = profile.read_owner_state()
        assert info["holder_pid"] == os.getpid()
        assert info["holder_kind"] == "cli"
        assert info["holder_opid"] == "op-1"
        assert info["holder_acquired_at"] == state["acquired_at"]

    assert lease.acquired is False
    assert lease.is_held() is False
    assert backend.releases == [100]
    assert backend.closed == [100]
    assert not (profile_files / "sitECRT-com-session.owner").exists()
    assert not (profile_files / "sitECRT-com-session.state.json").exists()
    # Повторный release безопасен.
    lease.release()
    assert backend.releases == [100]


def test_busy_in_process_cli_vs_cli_reports_holder(profile_files):
    backend = FakeBackend()
    first = profile.ProfileLease(
        owner_kind="cli", opid="op-first", backend=backend)
    first.acquire()
    try:
        second = profile.ProfileLease(
            owner_kind="cli", opid="op-second", backend=backend)
        with pytest.raises(ProfileBusyError) as exc:
            second.acquire()
        error = exc.value
        assert error.holder_pid == os.getpid()
        assert error.holder_kind == "cli"
        assert error.holder_opid == "op-first"
        assert error.holder_acquired_at is not None
        assert "op-first" in str(error)
        assert len(backend.waits) == 1
        assert backend.holder == 100
        assert not second.acquired
    finally:
        first.release()


def test_busy_in_process_from_foreign_thread_does_not_block(profile_files):
    backend = FakeBackend()
    first = profile.ProfileLease(
        owner_kind="com", opid="op-com", backend=backend)
    first.acquire()
    result = {}
    started = threading.Event()

    def worker():
        started.set()
        second = profile.ProfileLease(
            owner_kind="cli", opid="op-cli", backend=backend)
        try:
            second.acquire()
        except ProfileBusyError as exc:
            result["error"] = exc

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    try:
        started.wait(2.0)
        thread.join(timeout=2.0)
        assert not thread.is_alive()
        error = result.get("error")
        assert error is not None
        assert error.holder_kind == "com"
        assert error.holder_opid == "op-com"
        assert len(backend.waits) == 1
    finally:
        first.release()


def test_busy_with_external_com_owner_reports_pid_and_state(profile_files):
    backend = FakeBackend()
    backend.holder = 999
    _write_owner_files(profile_files, 4242, {
        "owner_kind": "com",
        "pid": 4242,
        "acquired_at": 1234.5,
        "opid": "com-op-7",
        "cleanup_status": "active",
    })
    lease = profile.ProfileLease(
        owner_kind="cli", opid="op-cli", backend=backend)
    with pytest.raises(ProfileBusyError) as exc:
        lease.acquire()

    error = exc.value
    assert error.holder_pid == 4242
    assert error.holder_kind == "com"
    assert error.holder_opid == "com-op-7"
    assert error.holder_acquired_at == 1234.5
    assert "4242" in str(error)
    assert "com-op-7" in str(error)
    assert backend.waits == [(100, 0)], "ожидание 120 с не допускается"
    assert 100 in backend.closed
    assert backend.holder == 999, "чужой держатель не тронут"
    assert not lease.acquired


def test_busy_without_owner_file_names_unknown(profile_files):
    backend = FakeBackend()
    backend.holder = 999
    lease = profile.ProfileLease(backend=backend)
    with pytest.raises(ProfileBusyError) as exc:
        lease.acquire()
    assert exc.value.holder_pid is None
    assert "PID держателя неизвестен" in str(exc.value)
    assert backend.holder == 999


def test_wait_abandoned_is_acquired_with_warning(profile_files):
    backend = FakeBackend()
    backend.wait_results = [profile.WAIT_ABANDONED]
    lease = profile.ProfileLease(
        owner_kind="cli", opid="op-a", backend=backend)
    lease.acquire()
    try:
        assert lease.acquired is True
        assert any(
            "WAIT_ABANDONED" in warning for warning in lease.warnings)
        assert any("аварийно" in warning for warning in lease.warnings)
        assert backend.holder == 100
    finally:
        lease.release()


def test_repeated_acquire_by_owner_is_idempotent(profile_files):
    backend = FakeBackend()
    lease = profile.ProfileLease(
        owner_kind="cli", opid="op-1", backend=backend)
    lease.acquire()
    acquired_at = lease.acquired_at
    try:
        again = lease.acquire()
        assert again is lease
        assert len(backend.created) == 1
        assert len(backend.waits) == 1
        assert lease.acquired_at == acquired_at
    finally:
        lease.release()


def test_acquire_from_foreign_thread_on_held_lease_refused(profile_files):
    backend = FakeBackend()
    lease = profile.ProfileLease(backend=backend)
    lease.acquire()
    errors = []

    def worker():
        try:
            lease.acquire()
        except BaseException as exc:                           # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(timeout=2.0)
    try:
        assert len(errors) == 1
        assert isinstance(errors[0], OwnershipUnknownError)
        assert lease.acquired is True
        assert len(backend.created) == 1
    finally:
        lease.release()


def test_release_from_foreign_thread_keeps_lock_and_files(profile_files):
    backend = FakeBackend()
    lease = profile.ProfileLease(
        owner_kind="cli", opid="op-1", backend=backend)
    lease.acquire()
    errors = []

    def worker():
        try:
            lease.release()
        except BaseException as exc:                           # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(timeout=2.0)
    try:
        assert len(errors) == 1
        assert isinstance(errors[0], OwnershipUnknownError)
        assert "чужого потока" in str(errors[0])
        assert lease.is_held() is True
        assert backend.releases == []
        assert backend.holder == 100
        assert (profile_files / "sitECRT-com-session.owner").exists()
        assert (profile_files / "sitECRT-com-session.state.json").exists()
    finally:
        lease.release()
    assert lease.is_held() is False


def test_unconfirmed_cleanup_keeps_profile_locked_and_diagnostic(
        profile_files):
    backend = FakeBackend()
    lease = profile.ProfileLease(
        owner_kind="cli", opid="op-1", backend=backend)
    lease.acquire()
    with pytest.raises(CleanupError):
        lease.release(
            cleanup_confirmed=False, cleanup_error="процесс остался жив")
    assert lease.acquired is True
    assert lease.is_held() is True
    assert lease.diagnostic_error == "процесс остался жив"
    assert backend.releases == []
    assert backend.holder == 100
    state = json.loads(
        (profile_files / "sitECRT-com-session.state.json").read_text(
            encoding="utf-8"))
    assert state["cleanup_status"] == "unknown"
    assert state["cleanup_error"] == "процесс остался жив"

    other = profile.ProfileLease(
        owner_kind="cli", opid="op-2", backend=FakeBackend())
    with pytest.raises(ProfileBusyError) as busy:
        other.acquire()
    assert "заблокирован" in str(busy.value) or "Диагностика" in str(
        busy.value)
    assert "процесс остался жив" in str(busy.value)

    # После сверки владелец в своём потоке отпускает замок штатно.
    lease.release()
    assert lease.is_held() is False
    assert backend.releases == [100]
    assert not (profile_files / "sitECRT-com-session.owner").exists()
    assert not (profile_files / "sitECRT-com-session.state.json").exists()

    fresh = profile.ProfileLease(
        owner_kind="cli", opid="op-3", backend=FakeBackend())
    with fresh:
        assert fresh.acquired is True


def test_release_failure_keeps_lock_for_retry(profile_files):
    backend = FakeBackend()
    backend.release_ok = False
    lease = profile.ProfileLease(
        owner_kind="cli", opid="op-1", backend=backend)
    lease.acquire()
    with pytest.raises(CleanupError):
        lease.release()
    assert lease.is_held() is True
    assert backend.closed == []
    assert (profile_files / "sitECRT-com-session.owner").exists()
    state = json.loads(
        (profile_files / "sitECRT-com-session.state.json").read_text(
            encoding="utf-8"))
    assert state["cleanup_status"] == "unknown"

    backend.release_ok = True
    lease.release()
    assert lease.is_held() is False
    assert backend.releases == [100, 100]
    assert backend.closed == [100]
    assert not (profile_files / "sitECRT-com-session.owner").exists()


def test_create_failure_clears_process_owner(profile_files):
    backend = FakeBackend()
    backend.create_fails = True
    lease = profile.ProfileLease(backend=backend)
    with pytest.raises(HeadlessError):
        lease.acquire()
    assert not lease.acquired

    backend.create_fails = False
    retry = profile.ProfileLease(backend=backend)
    with retry:
        assert retry.acquired is True


def test_unsupported_backend_refuses_acquisition(profile_files):
    backend = FakeBackend(supported=False)
    lease = profile.ProfileLease(owner_kind="cli", backend=backend)
    with pytest.raises(OwnershipUnknownError) as exc:
        lease.acquire()
    assert "недоступен" in str(exc.value)
    assert lease.acquired is False
    assert lease.is_held() is False
    assert backend.created == []
    assert backend.waits == []
    assert not (profile_files / "sitECRT-com-session.owner").exists()
    assert not (profile_files / "sitECRT-com-session.state.json").exists()
    assert profile._process_owner is None

    good = FakeBackend()
    with profile.ProfileLease(backend=good) as fresh:
        assert fresh.acquired is True
    assert good.holder is None


def test_context_manager_releases_on_exit(profile_files):
    backend = FakeBackend()
    lease = profile.ProfileLease(
        owner_kind="com", opid="op-ctx", backend=backend)
    with lease as entered:
        assert entered is lease
        assert lease.acquired is True
        assert (profile_files / "sitECRT-com-session.owner").exists()
    assert lease.acquired is False
    assert backend.holder is None
    assert not (profile_files / "sitECRT-com-session.owner").exists()


def test_release_unconfirmed_inside_with_keeps_lock_diagnostic(profile_files):
    backend = FakeBackend()
    lease = profile.ProfileLease(
        owner_kind="cli", opid="op-with", backend=backend)
    with pytest.raises(CleanupError) as exc:
        with lease:
            lease.release(
                cleanup_confirmed=False, cleanup_error="процесс жив")
    assert "процесс жив" in str(exc.value)
    assert lease.acquired is True
    assert lease.is_held() is True
    assert backend.releases == []
    assert backend.holder == 100
    owner = profile_files / "sitECRT-com-session.owner"
    state_path = profile_files / "sitECRT-com-session.state.json"
    assert owner.exists()
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["cleanup_status"] == "unknown"
    assert state["cleanup_error"] == "процесс жив"
    lease.release()
    assert lease.is_held() is False
    assert backend.releases == [100]
    assert not owner.exists()


def test_caught_unconfirmed_release_inside_with_still_keeps_lock(
        profile_files):
    backend = FakeBackend()
    lease = profile.ProfileLease(
        owner_kind="cli", opid="op-caught", backend=backend)
    with lease:
        with pytest.raises(CleanupError):
            lease.release(
                cleanup_confirmed=False, cleanup_error="не проверить очистку")
    assert lease.is_held() is True
    assert backend.releases == []
    assert backend.holder == 100
    state = json.loads(
        (profile_files / "sitECRT-com-session.state.json").read_text(
            encoding="utf-8"))
    assert state["cleanup_status"] == "unknown"
    assert state["cleanup_error"] == "не проверить очистку"
    lease.release()
    assert lease.is_held() is False
    assert backend.releases == [100]


def test_exception_escaping_with_keeps_profile_locked(profile_files):
    backend = FakeBackend()
    lease = profile.ProfileLease(
        owner_kind="cli", opid="op-exc", backend=backend)
    with pytest.raises(RuntimeError, match="сбой внутри"):
        with lease:
            assert lease.acquired is True
            raise RuntimeError("сбой внутри")

    assert lease.acquired is True
    assert lease.is_held() is True
    assert backend.releases == []
    assert backend.holder == 100
    owner = profile_files / "sitECRT-com-session.owner"
    state_path = profile_files / "sitECRT-com-session.state.json"
    assert owner.exists()
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["cleanup_status"] == "unknown"
    assert "RuntimeError" in state["cleanup_error"]
    assert "сбой внутри" in state["cleanup_error"]
    assert "RuntimeError" in lease.diagnostic_error
    lease.release()
    assert lease.is_held() is False
    assert backend.releases == [100]
    assert not owner.exists()
    assert not state_path.exists()


def test_win32_mutex_backend_uses_shared_name_through_kernel32():
    calls = []

    class RawKernel32:
        def CreateMutexW(self, attrs, initial, name):
            calls.append(("CreateMutexW", attrs, initial, name))
            return 123

        def WaitForSingleObject(self, handle, timeout_ms):
            calls.append(("WaitForSingleObject", handle, timeout_ms))
            return profile.WAIT_OBJECT_0

        def ReleaseMutex(self, handle):
            calls.append(("ReleaseMutex", handle))
            return 1

        def CloseHandle(self, handle):
            calls.append(("CloseHandle", handle))
            return 1

    backend = profile.Win32MutexBackend(
        kernel32=RawKernel32(), platform="win32")
    assert backend.supported() is True
    handle = backend.create(profile.MUTEX_NAME)
    assert handle == 123
    assert backend.wait(handle, 0) == profile.WAIT_OBJECT_0
    assert backend.release(handle) is True
    backend.close(handle)
    assert calls == [
        ("CreateMutexW", None, False, "Local\\sitECRT-com-session"),
        ("WaitForSingleObject", 123, 0),
        ("ReleaseMutex", 123),
        ("CloseHandle", 123),
    ]
    assert profile.Win32MutexBackend(platform="linux").supported() is False


def test_default_process_lister_refuses_failed_scan(monkeypatch):
    from simintech_api.utils import processes as processes_mod

    def fail_scan():
        raise RuntimeError("все сканеры недоступны")

    monkeypatch.setattr(processes_mod, "get_mmain_pids_strict", fail_scan)
    with pytest.raises(OwnershipUnknownError) as exc:
        profile._default_process_lister("win32")
    assert "не подтверждено" in str(exc.value)
