"""Job-объект: платформенные стражи без Windows.

Настоящий Win32-путь (назначение процесса, `GetExitCodeProcess`) исполним
только на Windows и проверен живьём (проба `probe_job_object_owner_death`,
замер 02.10.2026); здешние тесты держат контракт «вне Windows — тихий
отказ», от которого зависит импортируемость модуля на Linux.
"""

import os
import sys

import pytest

sys.path.insert(
    0,
    os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")),
)

from simintech_api.utils import job_object


def test_assign_skips_outside_windows(monkeypatch):
    """Вне Windows назначение не выполняется и не является ошибкой."""
    monkeypatch.setattr(sys, "platform", "linux")

    assert job_object.assign_kill_on_close(1234) == (None, 0)


def test_assign_skips_nonpositive_pid(monkeypatch):
    """Неположительный PID отвергается до обращения к kernel32."""
    monkeypatch.setattr(sys, "platform", "win32")

    assert job_object.assign_kill_on_close(0) == (None, 0)
    assert job_object.assign_kill_on_close(-1) == (None, 0)


def test_is_process_alive_false_outside_windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")

    assert job_object.is_process_alive(1234) is False


def test_is_process_alive_false_for_nonpositive_pid(monkeypatch):
    """pid <= 0 отвергается до обращения к kernel32."""
    monkeypatch.setattr(sys, "platform", "win32")

    assert job_object.is_process_alive(0) is False


def test_process_start_time_none_outside_windows(monkeypatch):
    """Время создания процесса вне Windows недоступно."""
    monkeypatch.setattr(sys, "platform", "linux")

    assert job_object.process_start_time(1234) is None


def test_process_start_time_rejects_nonpositive_pid(monkeypatch):
    """Неположительный PID отвергается до обращения к kernel32."""
    monkeypatch.setattr(sys, "platform", "win32")

    assert job_object.process_start_time(0) is None
    assert job_object.process_start_time(-1) is None


def test_close_handle_is_noop_outside_windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")

    job_object.close_handle(4321)  # не должно бросить
    job_object.close_handle(0)


def test_close_handle_zero_is_noop_on_windows(monkeypatch):
    """Нулевой хэндл не доходит до kernel32 (страх до WinDLL)."""
    monkeypatch.setattr(sys, "platform", "win32")

    job_object.close_handle(0)


# ─── Расширенные функции Job/процесса через фейковый kernel32 ─────

class _FakeKernel32:
    def __init__(self):
        self.calls = []
        self.job_handle = 777
        self.set_info_ok = True
        self.assign_ok = True
        self.terminate_job_ok = True
        self.open_ok = True
        self.terminate_ok = True
        self.wait_result = 0
        self.active_processes = 0
        self.query_ok = True
        self.alive = True
        self.created_seconds = 1700000000.0
        self.executable = "C:\\SimInTech64\\bin\\mmain.exe"
        self.limit_flags = None
        self.threads = [(999, 55), (111, 66)]
        self._thread_index = 0
        self.resumed = []

    def CreateJobObjectW(self, attrs, name):
        del attrs, name
        self.calls.append("CreateJobObjectW")
        return self.job_handle

    def SetInformationJobObject(self, job, cls, ptr, size):
        del job, cls, size
        self.calls.append("SetInformationJobObject")
        if not self.set_info_ok:
            return 0
        limits = getattr(ptr, "_obj", ptr)
        self.limit_flags = (
            limits.BasicLimitInformation.LimitFlags)
        return 1

    def CloseHandle(self, handle):
        self.calls.append(("CloseHandle", handle))
        return 1

    def AssignProcessToJobObject(self, job, process):
        self.calls.append(("AssignProcessToJobObject", job, process))
        return 1 if self.assign_ok else 0

    def OpenProcess(self, access, inherit, pid):
        del inherit
        self.calls.append(("OpenProcess", access, pid))
        if not self.open_ok or pid <= 0:
            return 0
        return 500 + pid

    def TerminateJobObject(self, job, exit_code):
        self.calls.append(("TerminateJobObject", job, exit_code))
        return 1 if self.terminate_job_ok else 0

    def TerminateProcess(self, handle, exit_code):
        self.calls.append(("TerminateProcess", handle, exit_code))
        if not self.terminate_ok:
            return 0
        self.alive = False
        return 1

    def WaitForSingleObject(self, handle, timeout_ms):
        self.calls.append(("WaitForSingleObject", handle, timeout_ms))
        return self.wait_result

    def QueryInformationJobObject(self, job, info_class, ptr, size, ret):
        del size, ret
        self.calls.append(("QueryInformationJobObject", job, info_class))
        if not self.query_ok:
            return 0
        info = getattr(ptr, "_obj", ptr)
        info.ActiveProcesses = int(self.active_processes)
        return 1

    def GetExitCodeProcess(self, handle, ptr):
        del handle
        ptr._obj.value = 259 if self.alive else 0
        return 1

    def GetProcessTimes(self, handle, created, exited, kernel, user):
        del handle, exited, kernel, user
        if self.created_seconds is None:
            return 0
        ticks = int((
            self.created_seconds + job_object._FILETIME_EPOCH_OFFSET) * 10 ** 7)
        ft = created._obj
        ft.dwLowDateTime = ticks & 0xFFFFFFFF
        ft.dwHighDateTime = ticks >> 32
        return 1

    def QueryFullProcessImageNameW(self, handle, flags, buf, size_ptr):
        del handle, flags
        buf.value = self.executable
        size_ptr._obj.value = len(self.executable)
        return 1

    def CreateToolhelp32Snapshot(self, flags, pid):
        self.calls.append(("CreateToolhelp32Snapshot", flags, pid))
        return 888

    def Thread32First(self, snapshot, entry_ptr):
        del snapshot
        self._thread_index = 0
        return self._fill_thread(entry_ptr)

    def Thread32Next(self, snapshot, entry_ptr):
        del snapshot
        return self._fill_thread(entry_ptr)

    def _fill_thread(self, entry_ptr):
        if self._thread_index >= len(self.threads):
            return 0
        owner, tid = self.threads[self._thread_index]
        self._thread_index += 1
        entry = entry_ptr._obj
        entry.th32OwnerProcessID = owner
        entry.th32ThreadID = tid
        return 1

    def OpenThread(self, access, inherit, tid):
        self.calls.append(("OpenThread", access, tid))
        return 800 + tid

    def ResumeThread(self, thread):
        self.calls.append(("ResumeThread", thread))
        self.resumed.append(thread)
        return 1


def _win_job(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    fake = _FakeKernel32()
    monkeypatch.setattr(job_object, "_kernel32", lambda: fake)
    return fake


def test_new_job_functions_guard_outside_windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    assert job_object.create_kill_on_close_job() == (None, 0)
    assert job_object.assign_process_handle(1, 2) == (False, 0)
    assert job_object.terminate_job(1) == (False, 0)
    assert job_object.wait_for_job_empty(1, 1.0) is False
    assert job_object.open_process_handle(123) == (None, 0)
    assert job_object.process_identity_handle(1) is None
    assert job_object.is_handle_alive(1) is False
    assert job_object.terminate_process_handle(1) == (False, 0)
    assert job_object.wait_for_handle(1, 1.0) is False
    assert job_object.resume_process(123) == (False, 0)


def test_create_kill_on_close_job_sets_flag(monkeypatch):
    fake = _win_job(monkeypatch)
    handle, error = job_object.create_kill_on_close_job()
    assert (handle, error) == (777, 0)
    assert fake.limit_flags == job_object._JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    assert fake.calls == ["CreateJobObjectW", "SetInformationJobObject"]


def test_create_kill_on_close_job_failure_closes_handle(monkeypatch):
    fake = _win_job(monkeypatch)
    fake.set_info_ok = False
    monkeypatch.setattr(job_object, "_last_error", lambda: 42)
    handle, error = job_object.create_kill_on_close_job()
    assert (handle, error) == (None, 42)
    assert ("CloseHandle", 777) in fake.calls


def test_assign_terminate_and_wait_job(monkeypatch):
    fake = _win_job(monkeypatch)
    assert job_object.assign_process_handle(777, 901) == (True, 0)
    assert ("AssignProcessToJobObject", 777, 901) in fake.calls
    fake.assign_ok = False
    monkeypatch.setattr(job_object, "_last_error", lambda: 5)
    assert job_object.assign_process_handle(777, 901) == (False, 5)
    assert job_object.assign_process_handle(0, 0) == (False, 0)

    assert job_object.terminate_job(777, 3) == (True, 0)
    assert ("TerminateJobObject", 777, 3) in fake.calls
    fake.terminate_job_ok = False
    assert job_object.terminate_job(777) == (False, 5)
    assert job_object.terminate_job(0) == (False, 0)

    fake.wait_result = 0
    fake.active_processes = 0
    assert job_object.wait_for_job_empty(777, 1.5) is True
    assert ("QueryInformationJobObject", 777, 1) in fake.calls
    fake.active_processes = 1
    assert job_object.wait_for_job_empty(777, 0.0) is False
    fake.active_processes = 0
    fake.query_ok = False
    assert job_object.wait_for_job_empty(777, 0.0) is False
    fake.query_ok = True
    assert job_object.wait_for_job_empty(0, 1.0) is False


def test_open_identity_and_alive_by_handle(monkeypatch):
    fake = _win_job(monkeypatch)
    handle, error = job_object.open_process_handle(123)
    assert (handle, error) == (623, 0)
    assert ("OpenProcess", job_object._PROCESS_TERMINATE
            | job_object._PROCESS_QUERY_LIMITED_INFORMATION, 123) in fake.calls
    assert job_object.open_process_handle(0) == (None, 0)

    info = job_object.process_identity_handle(handle)
    assert info is not None
    assert info[0] == pytest.approx(1700000000.0, abs=1e-3)
    assert info[1] == fake.executable

    assert job_object.is_handle_alive(handle) is True
    fake.alive = False
    assert job_object.is_handle_alive(handle) is False
    assert job_object.is_handle_alive(0) is False


def test_terminate_process_handle_and_wait(monkeypatch):
    fake = _win_job(monkeypatch)
    assert job_object.terminate_process_handle(901, 2) == (True, 0)
    assert ("TerminateProcess", 901, 2) in fake.calls
    fake.terminate_ok = False
    monkeypatch.setattr(job_object, "_last_error", lambda: 6)
    assert job_object.terminate_process_handle(901) == (False, 6)
    assert job_object.terminate_process_handle(0) == (False, 0)

    fake.wait_result = 0
    assert job_object.wait_for_handle(901, 0.5) is True
    assert ("WaitForSingleObject", 901, 500) in fake.calls
    fake.wait_result = 0x102
    assert job_object.wait_for_handle(901, 0.0) is False
    assert job_object.wait_for_handle(0, 1.0) is False


def test_resume_process_resumes_only_owner_threads(monkeypatch):
    fake = _win_job(monkeypatch)
    ok, error = job_object.resume_process(999)
    assert (ok, error) == (True, 0)
    assert fake.resumed == [855]
    assert ("OpenThread", job_object._THREAD_SUSPEND_RESUME, 55) in fake.calls
    assert ("CloseHandle", 888) in fake.calls
    assert not any(tid == 66 for _, tid in (
        call[1:] for call in fake.calls if call[0] == "OpenThread"))
    assert job_object.resume_process(0) == (False, 0)

    fake.threads = []
    ok, _ = job_object.resume_process(999)
    assert ok is False
