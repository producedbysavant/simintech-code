"""Тесты process helpers без запуска SimInTech."""

import os
import sys

sys.path.insert(
    0,
    os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")),
)

from simintech_api.utils.processes import wait_for_pid_exit


def test_wait_for_pid_exit_returns_true_when_pid_is_absent(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        "simintech_api.utils.processes.get_mmain_pids",
        lambda: set(),
    )

    assert wait_for_pid_exit(12345, timeout=1.0) is True


def test_wait_for_pid_exit_returns_false_at_timeout(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        "simintech_api.utils.processes.get_mmain_pids",
        lambda: {12345},
    )

    assert wait_for_pid_exit(12345, timeout=0.0) is False


# ─── Идентичность и owned-завершение через фейковый kernel32 ───────

import pytest  # noqa: E402

from simintech_api.utils import job_object  # noqa: E402
from simintech_api.utils import processes  # noqa: E402


class _FakeProcKernel:
    def __init__(self):
        self.processes = {}
        self.handles = {}
        self.calls = []
        self.next_handle = 500
        self.open_ok = True
        self.terminate_ok = True
        self.wait_ok = True

    def OpenProcess(self, access, inherit, pid):
        del inherit
        self.calls.append(("OpenProcess", access, pid))
        if not self.open_ok or pid not in self.processes:
            return 0
        handle = self.next_handle
        self.next_handle += 1
        self.handles[handle] = pid
        return handle

    def _proc(self, handle):
        return self.processes[self.handles[handle]]

    def GetProcessTimes(self, handle, created, exited, kernel, user):
        del exited, kernel, user
        info = self._proc(handle)
        if info.get("created") is None:
            return 0
        ticks = int((
            info["created"] + job_object._FILETIME_EPOCH_OFFSET) * 10 ** 7)
        ft = created._obj
        ft.dwLowDateTime = ticks & 0xFFFFFFFF
        ft.dwHighDateTime = ticks >> 32
        return 1

    def QueryFullProcessImageNameW(self, handle, flags, buf, size_ptr):
        del flags
        exe = self._proc(handle).get("exe", "")
        buf.value = exe
        size_ptr._obj.value = len(exe)
        return 1

    def GetExitCodeProcess(self, handle, ptr):
        ptr._obj.value = 259 if self._proc(handle)["alive"] else 0
        return 1

    def TerminateProcess(self, handle, exit_code):
        pid = self.handles[handle]
        self.calls.append(("TerminateProcess", pid, exit_code))
        if not self.terminate_ok:
            return 0
        self.processes[pid]["alive"] = False
        return 1

    def WaitForSingleObject(self, handle, timeout_ms):
        del handle, timeout_ms
        return 0 if self.wait_ok else 0x102

    def CloseHandle(self, handle):
        self.calls.append(("CloseHandle", self.handles.get(handle, handle)))
        return 1


def _fake_processes(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    fake = _FakeProcKernel()
    monkeypatch.setattr(job_object, "_kernel32", lambda: fake)
    return fake


def test_identity_matches_time_and_executable():
    assert processes.identity_matches(
        10.0, "C:\\SimInTech64\\bin\\mmain.exe",
        10.0005, "c:\\simintech64\\bin\\MMAIN.EXE") is True
    assert processes.identity_matches(
        10.0, "C:\\SimInTech64\\bin\\mmain.exe",
        20.0, "C:\\SimInTech64\\bin\\mmain.exe") is False
    assert processes.identity_matches(
        10.0, "C:\\SimInTech64\\bin\\mmain.exe",
        10.0, "C:\\Other\\mmain.exe") is False
    assert processes.identity_matches(
        10.0, "C:\\SimInTech64\\bin\\mmain.exe", None,
        "C:\\SimInTech64\\bin\\mmain.exe") is False
    assert processes.identity_matches(None, "", None, "") is False


def test_process_identity_and_executable_path(monkeypatch):
    fake = _fake_processes(monkeypatch)
    exe = "C:\\SimInTech64\\bin\\mmain.exe"
    fake.processes[123] = {"created": 1700000000.0, "exe": exe, "alive": True}

    info = processes.process_identity(123)
    assert info is not None
    assert info[0] == pytest.approx(1700000000.0, abs=1e-3)
    assert info[1] == exe
    assert processes.process_executable_path(123) == exe
    assert processes.process_identity(999) is None

    monkeypatch.setattr(sys, "platform", "linux")
    assert processes.process_identity(123) is None
    assert processes.process_executable_path(123) is None
    monkeypatch.setattr(sys, "platform", "win32")
    assert processes.process_identity(0) is None


def test_owned_process_alive_checks_identity_not_only_pid(monkeypatch):
    fake = _fake_processes(monkeypatch)
    exe = "C:\\SimInTech64\\bin\\mmain.exe"
    fake.processes[123] = {"created": 10.0, "exe": exe, "alive": True}

    assert processes.owned_process_alive(123, 10.0, exe) is True
    # PID переиспользован другим процессом с тем же именем.
    assert processes.owned_process_alive(123, 20.0, exe) is False
    assert processes.owned_process_alive(123, 10.0, "C:\\Other\\mmain.exe") is False
    assert processes.owned_process_alive(123, None, exe) is True
    fake.processes[123]["alive"] = False
    assert processes.owned_process_alive(123, 10.0, exe) is False
    fake.processes[123]["alive"] = True
    fake.open_ok = False
    assert processes.owned_process_alive(123, 10.0, exe) is False
    fake.open_ok = True
    assert processes.owned_process_alive(999, 10.0, exe) is False

    monkeypatch.setattr(sys, "platform", "linux")
    assert processes.owned_process_alive(123, 10.0, exe) is False


def test_terminate_owned_process_never_touches_foreign_pid(monkeypatch):
    fake = _fake_processes(monkeypatch)
    exe = "C:\\SimInTech64\\bin\\mmain.exe"
    fake.processes[123] = {"created": 10.0, "exe": exe, "alive": True}

    assert processes.terminate_owned_process(123, 20.0, exe) is False
    assert processes.terminate_owned_process(
        123, 10.0, "C:\\Other\\mmain.exe") is False
    assert not any(
        call[0] == "TerminateProcess" for call in fake.calls)
    assert fake.processes[123]["alive"] is True


def test_terminate_owned_process_confirms_exit(monkeypatch):
    fake = _fake_processes(monkeypatch)
    exe = "C:\\SimInTech64\\bin\\mmain.exe"
    fake.processes[123] = {"created": 10.0, "exe": exe, "alive": True}

    assert processes.terminate_owned_process(
        123, 10.0, exe, timeout_s=1.0, exit_code=3) is True
    assert ("TerminateProcess", 123, 3) in fake.calls
    assert fake.processes[123]["alive"] is False

    fake.processes[124] = {"created": 10.0, "exe": exe, "alive": True}
    fake.wait_ok = False
    assert processes.terminate_owned_process(124, 10.0, exe) is False
    fake.wait_ok = True

    # Уже мёртвый процесс с совпавшей идентичностью считается завершённым.
    fake.processes[125] = {"created": 10.0, "exe": exe, "alive": False}
    assert processes.terminate_owned_process(125, 10.0, exe) is True
    assert not any(call[1] == 125 for call in fake.calls
                   if call[0] == "TerminateProcess")

    monkeypatch.setattr(sys, "platform", "linux")
    assert processes.terminate_owned_process(123, 10.0, exe) is False


def test_get_mmain_pids_strict_fails_closed_when_all_scanners_fail(
        monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(processes, "_scan_wmic", lambda: None)
    monkeypatch.setattr(processes, "_scan_tasklist", lambda: None)
    monkeypatch.setattr(processes, "_scan_powershell", lambda: None)
    with pytest.raises(RuntimeError):
        processes.get_mmain_pids_strict()


def test_get_mmain_pids_strict_uses_successful_scans(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(processes, "_scan_wmic", lambda: None)
    monkeypatch.setattr(processes, "_scan_tasklist", lambda: set())
    monkeypatch.setattr(
        processes, "_scan_powershell", lambda: {101, 202})
    assert processes.get_mmain_pids_strict() == {101, 202}
    monkeypatch.setattr(processes, "_scan_powershell", lambda: None)
    assert processes.get_mmain_pids_strict() == set()
