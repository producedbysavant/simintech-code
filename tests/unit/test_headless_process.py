"""Headless-процесс: Job/группа, лимиты логов, отмена и очистка (без mmain)."""

import io
import os
import sys
import threading

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

import pytest  # noqa: E402

from simintech_api.headless import profile  # noqa: E402
from simintech_api.headless.errors import (  # noqa: E402
    CleanupError,
    CliValidationError,
    ProcessLaunchError,
)
from simintech_api.headless.process import CtypesKernel32  # noqa: E402
from simintech_api.utils import job_object  # noqa: E402
from simintech_api.headless.process import (  # noqa: E402
    BoundedStreamPump,
    JobObject,
    MonotonicDeadline,
    ProcessIdentity,
    ProcessRunner,
    SpawnRequest,
)
from simintech_api.headless.protocol import CleanupStatus  # noqa: E402

EXE = "C:\\SimInTech64\\bin\\mmain.exe"


class FakeClock:
    def __init__(self, start=0.0):
        self.now = float(start)

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(0.0, float(seconds))


class FakeProcess:
    def __init__(
        self,
        pid=4242,
        stdout=b"",
        stderr=b"",
        native_handle=901,
        exit_code=None,
    ):
        self.pid = int(pid)
        self.native_handle = native_handle
        self.stdout = io.BytesIO(stdout)
        self.stderr = io.BytesIO(stderr)
        self.returncode = exit_code
        self.closed = False
        self.terminate_suspended_calls = 0

    def terminate_suspended(self):
        self.terminate_suspended_calls += 1
        self.finish(1)

    def finish(self, code=0):
        self.returncode = int(code)

    def poll(self):
        return self.returncode

    def close(self):
        self.closed = True
        for stream in (self.stdout, self.stderr):
            try:
                stream.close()
            except Exception:
                pass


class FakeFactory:
    def __init__(self, process=None, *, error=None, events=None):
        self.process = process
        self.error = error
        self.events = events if events is not None else []
        self.calls = []

    def spawn(self, request, *, suspended):
        self.calls.append({
            "argv": request.argv,
            "suspended": suspended,
            "cwd": request.cwd,
            "env": request.env,
        })
        self.events.append("spawn" if not suspended else "spawn:suspended")
        if self.error is not None:
            raise self.error
        assert self.process is not None
        return self.process


class FakeKernel32:
    def __init__(self, events=None):
        self.events = events if events is not None else []
        self.calls = []
        self.job_handle = 100
        self.create_fails = False
        self.create_error = 0
        self.assign_ok = True
        self.assign_error = 0
        self.resume_ok = True
        self.resume_error = 0
        self.terminate_job_ok = True
        self.terminate_job_error = 0
        self.terminate_process_ok = True
        self.terminate_process_error = 0
        self.wait_job_empty_results = []
        self.default_wait_job_empty = True
        self.open_process_result = (700, 0)
        self.identity = (12345.0, EXE)
        self.alive = set()
        self.on_terminate_job = None
        self.on_terminate_process = None
        self.closed = []

    def create_job(self):
        self.calls.append(("create_job",))
        self.events.append("create_job")
        if self.create_fails:
            return None, self.create_error or 5
        return self.job_handle, 0

    def assign_process(self, job_handle, process_handle):
        self.calls.append(("assign_process", job_handle, process_handle))
        self.events.append("assign_process")
        if not self.assign_ok:
            return False, self.assign_error or 5
        return True, 0

    def resume_process(self, pid):
        self.calls.append(("resume_process", pid))
        self.events.append("resume_process")
        if not self.resume_ok:
            return False, self.resume_error or 9
        return True, 0

    def terminate_job(self, job_handle, exit_code=1):
        self.calls.append(("terminate_job", job_handle, exit_code))
        self.events.append("terminate_job")
        if not self.terminate_job_ok:
            return False, self.terminate_job_error or 7
        if self.on_terminate_job is not None:
            self.on_terminate_job()
        return True, 0

    def wait_job_empty(self, job_handle, timeout_s):
        self.calls.append(("wait_job_empty", job_handle, timeout_s))
        self.events.append("wait_job_empty")
        if self.wait_job_empty_results:
            return bool(self.wait_job_empty_results.pop(0))
        return self.default_wait_job_empty

    def open_process(self, pid):
        self.calls.append(("open_process", pid))
        self.events.append("open_process")
        return self.open_process_result

    def terminate_process_handle(self, process_handle, exit_code=1):
        self.calls.append((
            "terminate_process_handle", process_handle, exit_code))
        self.events.append("terminate_process_handle")
        if not self.terminate_process_ok:
            return False, self.terminate_process_error or 11
        if self.on_terminate_process is not None:
            self.on_terminate_process()
        return True, 0

    def process_identity(self, pid):
        self.calls.append(("process_identity", pid))
        return self.identity

    def is_process_alive(self, pid):
        self.calls.append(("is_process_alive", pid))
        return pid in self.alive

    def close_handle(self, handle):
        self.calls.append(("close_handle", handle))
        self.events.append("close_handle")
        self.closed.append(handle)


def _windows_runner(kernel, factory, clock):
    return ProcessRunner(
        platform="win32",
        kernel32=kernel,
        process_factory=factory,
        clock=clock,
        sleep=clock.sleep,
    )


def _request(**kwargs):
    base = {
        "argv": (EXE, "/silentmode", "/macros", "macro.txt"),
        "timeout_s": 2.0,
        "poll_interval_s": 0.5,
        "terminate_grace_s": 1.0,
    }
    base.update(kwargs)
    return SpawnRequest(**base)


# ─── Идентичность, запрос и дедлайн ───────────────────────────────

def test_process_identity_matches_and_detects_pid_reuse():
    first = ProcessIdentity(100, 10.0, EXE, "job:1")
    same = ProcessIdentity(100, 10.0001, EXE, "job:2")
    reused = ProcessIdentity(100, 20.0, EXE, "job:1")
    other_exe = ProcessIdentity(100, 10.0, "C:\\Other\\mmain.exe", "job:1")
    other_pid = ProcessIdentity(101, 10.0, EXE, "job:1")
    empty = ProcessIdentity(100, None, "", "job:1")
    assert first.matches(same) is True
    assert first.matches(reused) is False
    assert first.matches(other_exe) is False
    assert first.matches(other_pid) is False
    assert empty.matches(empty) is False
    path_only = ProcessIdentity(100, None, EXE, "job:1")
    assert path_only.matches(path_only) is False
    assert first.matches(path_only) is False
    assert path_only.matches(first) is False
    assert ProcessIdentity(100, 10.0, "").matches(
        ProcessIdentity(100, 10.0, "")) is True


def test_spawn_request_validates_values():
    request = _request(argv=["mmain", "/exit"])
    assert request.argv == ("mmain", "/exit")
    for bad in (
        {"argv": ()},
        {"argv": ("",)},
        {"timeout_s": 0},
        {"timeout_s": -1},
        {"poll_interval_s": 0},
        {"terminate_grace_s": -1},
        {"stdout_limit_bytes": -1},
        {"phase_timeouts": {"run": -0.1}},
    ):
        with pytest.raises(CliValidationError):
            _request(**bad)


def test_monotonic_deadline_and_phase_limits():
    clock = FakeClock(100.0)
    deadline = MonotonicDeadline(5.0, clock=clock)
    assert deadline.remaining() == 5.0
    assert deadline.expired() is False
    assert deadline.phase_remaining(2.0) == 2.0
    clock.sleep(3.0)
    assert deadline.phase_remaining(2.0) == 2.0
    clock.sleep(2.5)
    assert deadline.expired() is True
    assert deadline.remaining() == 0.0
    assert deadline.phase_remaining(2.0) == 0.0
    with pytest.raises(CliValidationError):
        MonotonicDeadline(-1.0, clock=clock)


# ─── Windows-ветка с фейковым kernel32 ────────────────────────────

def test_normal_exit_creates_job_before_spawn_and_resumes_after_assign():
    events = []
    clock = FakeClock()
    kernel = FakeKernel32(events)
    process = FakeProcess(exit_code=0, stdout=b"out", stderr=b"err")
    factory = FakeFactory(process, events=events)
    runner = _windows_runner(kernel, factory, clock)
    request = _request(cwd="C:\\Models", env={"A": "1"})
    outcome = runner.run(request)

    assert events[:4] == [
        "create_job", "spawn:suspended", "assign_process", "resume_process"]
    assert factory.calls[0]["suspended"] is True
    assert factory.calls[0]["argv"] == request.argv
    assert factory.calls[0]["cwd"] == "C:\\Models"
    assert factory.calls[0]["env"] == {"A": "1"}
    assert ("assign_process", 100, 901) in kernel.calls
    assert ("resume_process", 4242) in kernel.calls
    assert outcome.returncode == 0
    assert outcome.stdout == "out"
    assert outcome.stderr == "err"
    assert outcome.timed_out is False
    assert outcome.cancelled is False
    assert outcome.cleanup_status is CleanupStatus.CONFIRMED
    assert outcome.cleanup_confirmed is True
    assert outcome.cleanup_error == ""
    assert outcome.identity == ProcessIdentity(
        4242, 12345.0, EXE, "job:0x64")
    assert 100 in kernel.closed
    assert process.closed is True
    assert not any(
        call[0] in ("terminate_job", "terminate_process_handle")
        for call in kernel.calls)
    assert not any(call[0] == "is_process_alive" for call in kernel.calls)


def test_windows_identity_is_captured_while_suspended_before_resume():
    clock = FakeClock()
    kernel = FakeKernel32()
    order = []
    original_identity = kernel.process_identity
    original_resume = kernel.resume_process

    def identity(pid):
        order.append("identity")
        return original_identity(pid)

    def resume(pid):
        order.append("resume")
        return original_resume(pid)

    kernel.process_identity = identity  # type: ignore[assignment]
    kernel.resume_process = resume  # type: ignore[assignment]
    process = FakeProcess(exit_code=0)
    runner = _windows_runner(kernel, FakeFactory(process), clock)
    outcome = runner.run(_request())

    assert outcome.identity == ProcessIdentity(
        4242, 12345.0, EXE, "job:0x64")
    assert order == ["identity", "resume"]


def test_unexpected_exception_after_spawn_marks_cleanup_unknown():
    clock = FakeClock()
    kernel = FakeKernel32()
    process = FakeProcess(native_handle=901)
    kernel.on_terminate_job = lambda: process.finish(1)

    def failing_identity(pid):
        del pid
        raise RuntimeError("сбой чтения идентичности")

    runner = ProcessRunner(
        platform="win32",
        kernel32=kernel,
        process_factory=FakeFactory(process),
        identity_provider=failing_identity,
        clock=clock,
        sleep=clock.sleep,
    )
    with pytest.raises(RuntimeError) as exc:
        runner.run(_request())

    from simintech_api.headless.errors import cleanup_failure_info

    info = cleanup_failure_info(exc.value)
    assert info is not None
    assert info[0] is CleanupStatus.UNKNOWN
    assert info[1]


def test_timeout_terminates_own_job_and_confirms_cleanup():
    clock = FakeClock()
    kernel = FakeKernel32()
    process = FakeProcess()
    kernel.on_terminate_job = lambda: process.finish(1)
    factory = FakeFactory(process)
    runner = _windows_runner(kernel, factory, clock)
    outcome = runner.run(_request(timeout_s=2.0, poll_interval_s=0.5))

    assert outcome.timed_out is True
    assert outcome.cancelled is False
    assert outcome.returncode == 1
    assert outcome.cleanup_status is CleanupStatus.CONFIRMED
    assert outcome.duration_s >= 2.0
    assert any("тайм-аут" in w for w in outcome.warnings)
    assert ("terminate_job", 100, 1) in kernel.calls
    assert not any(
        call[0] == "terminate_process_handle" for call in kernel.calls)
    assert 100 in kernel.closed


def test_process_without_closeapp_hangs_then_times_out():
    clock = FakeClock()
    kernel = FakeKernel32()
    process = FakeProcess()
    kernel.on_terminate_job = lambda: process.finish(1)
    runner = _windows_runner(kernel, FakeFactory(process), clock)
    outcome = runner.run(_request(timeout_s=1.0, poll_interval_s=0.5))

    assert outcome.timed_out is True
    assert outcome.cleanup_confirmed is True
    assert ("terminate_job", 100, 1) in kernel.calls
    assert process.closed is True


def test_phase_timeout_is_shorter_than_global_deadline():
    clock = FakeClock()
    kernel = FakeKernel32()
    process = FakeProcess()
    kernel.on_terminate_job = lambda: process.finish(1)
    runner = _windows_runner(kernel, FakeFactory(process), clock)
    outcome = runner.run(_request(
        timeout_s=30.0,
        poll_interval_s=0.25,
        phase_timeouts={"run": 1.0},
    ))
    assert outcome.timed_out is True
    assert outcome.duration_s < 3.0
    assert outcome.cleanup_confirmed is True


def test_cancel_terminates_own_job():
    clock = FakeClock()
    kernel = FakeKernel32()
    process = FakeProcess()
    kernel.on_terminate_job = lambda: process.finish(1)
    cancel = threading.Event()
    cancel.set()
    runner = _windows_runner(kernel, FakeFactory(process), clock)
    outcome = runner.run(_request(timeout_s=30.0), cancel=cancel)

    assert outcome.cancelled is True
    assert outcome.timed_out is False
    assert outcome.cleanup_status is CleanupStatus.CONFIRMED
    assert any("отменён" in w for w in outcome.warnings)
    assert ("terminate_job", 100, 1) in kernel.calls


def test_job_creation_failure_refuses_before_spawn():
    clock = FakeClock()
    kernel = FakeKernel32()
    kernel.create_fails = True
    kernel.create_error = 123
    factory = FakeFactory(FakeProcess())
    runner = _windows_runner(kernel, factory, clock)

    with pytest.raises(ProcessLaunchError) as exc:
        runner.run(_request())

    assert "Job" in str(exc.value)
    assert factory.calls == []


def test_job_assignment_failure_terminates_only_own_suspended_process():
    clock = FakeClock()
    kernel = FakeKernel32()
    kernel.assign_ok = False
    kernel.assign_error = 5
    process = FakeProcess(native_handle=901)
    kernel.on_terminate_process = lambda: process.finish(1)
    factory = FakeFactory(process)
    runner = _windows_runner(kernel, factory, clock)

    with pytest.raises(ProcessLaunchError) as exc:
        runner.run(_request())

    assert "Job" in str(exc.value)
    assert factory.calls[0]["suspended"] is True
    assert ("assign_process", 100, 901) in kernel.calls
    assert ("terminate_process_handle", 901, 1) in kernel.calls
    assert not any(call[0] == "resume_process" for call in kernel.calls)
    assert not any(call[0] == "terminate_job" for call in kernel.calls)
    assert not any(call[0] == "open_process" for call in kernel.calls)
    assert 100 in kernel.closed
    assert process.closed is True


def test_job_assignment_uses_opened_handle_when_native_missing():
    clock = FakeClock()
    kernel = FakeKernel32()
    kernel.open_process_result = (700, 0)
    process = FakeProcess(native_handle=None, exit_code=0)
    factory = FakeFactory(process)
    runner = _windows_runner(kernel, factory, clock)
    outcome = runner.run(_request())

    assert ("open_process", 4242) in kernel.calls
    assert ("assign_process", 100, 700) in kernel.calls
    assert 700 in kernel.closed
    assert outcome.cleanup_confirmed is True


def test_resume_failure_terminates_own_job():
    clock = FakeClock()
    kernel = FakeKernel32()
    kernel.resume_ok = False
    kernel.resume_error = 9
    process = FakeProcess()
    kernel.on_terminate_job = lambda: process.finish(1)
    runner = _windows_runner(kernel, FakeFactory(process), clock)

    with pytest.raises(ProcessLaunchError) as exc:
        runner.run(_request())

    assert "возобновить" in str(exc.value)
    assert ("terminate_job", 100, 1) in kernel.calls
    assert ("wait_job_empty", 100, 1.0) in kernel.calls
    assert not any(
        call[0] == "terminate_process_handle" for call in kernel.calls)
    assert 100 in kernel.closed
    assert process.closed is True


def test_live_descendant_after_parent_exit_triggers_own_job_termination():
    clock = FakeClock()
    kernel = FakeKernel32()
    kernel.wait_job_empty_results = [False, True]
    process = FakeProcess(exit_code=0)
    runner = _windows_runner(kernel, FakeFactory(process), clock)
    outcome = runner.run(_request())

    assert outcome.returncode == 0
    assert outcome.cleanup_status is CleanupStatus.CONFIRMED
    assert ("terminate_job", 100, 1) in kernel.calls
    assert any("остались живые процессы" in w for w in outcome.warnings)


def test_unconfirmed_cleanup_is_reported_unknown():
    clock = FakeClock()
    kernel = FakeKernel32()
    kernel.wait_job_empty_results = [False, False]
    process = FakeProcess(exit_code=0)
    runner = _windows_runner(kernel, FakeFactory(process), clock)
    outcome = runner.run(_request())

    assert outcome.cleanup_status is CleanupStatus.UNKNOWN
    assert outcome.cleanup_confirmed is False
    assert "не подтверждено" in outcome.cleanup_error
    assert ("terminate_job", 100, 1) in kernel.calls
    assert 100 in kernel.closed


def test_stream_limits_are_applied_and_logs_stay_separate():
    clock = FakeClock()
    kernel = FakeKernel32()
    process = FakeProcess(
        exit_code=0, stdout=b"O" * 50, stderr=b"E" * 20)
    runner = _windows_runner(kernel, FakeFactory(process), clock)
    outcome = runner.run(_request(
        stdout_limit_bytes=10, stderr_limit_bytes=5))

    assert outcome.stdout == "O" * 10
    assert outcome.stderr == "E" * 5
    assert outcome.stdout_truncated is True
    assert outcome.stderr_truncated is True


def test_factory_launch_error_wraps_and_closes_job():
    clock = FakeClock()
    kernel = FakeKernel32()
    factory = FakeFactory(error=OSError("не запустить"))
    runner = _windows_runner(kernel, factory, clock)

    with pytest.raises(ProcessLaunchError) as exc:
        runner.run(_request())

    assert "не запустить" in str(exc.value)
    assert 100 in kernel.closed


def test_bounded_stream_pump_reads_large_streams_without_deadlock():
    out_r, out_w = os.pipe()
    err_r, err_w = os.pipe()
    out_stream = os.fdopen(out_r, "rb")
    err_stream = os.fdopen(err_r, "rb")
    pump = BoundedStreamPump(
        out_stream, err_stream,
        stdout_limit_bytes=4096, stderr_limit_bytes=2048)

    def writer(fd, data):
        try:
            view = memoryview(data)
            while view:
                written = os.write(fd, view[:65536])
                view = view[written:]
        finally:
            os.close(fd)

    out_data = b"O" * 300_000
    err_data = b"E" * 250_000
    out_thread = threading.Thread(target=writer, args=(out_w, out_data))
    err_thread = threading.Thread(target=writer, args=(err_w, err_data))
    pump.start()
    out_thread.start()
    err_thread.start()
    try:
        out_thread.join(timeout=10)
        err_thread.join(timeout=10)
        assert not out_thread.is_alive()
        assert not err_thread.is_alive()
        result = pump.wait(timeout=10.0)
        assert result.finished is True
        assert result.stdout == b"O" * 4096
        assert result.stderr == b"E" * 2048
        assert result.stdout_truncated is True
        assert result.stderr_truncated is True
        assert result.stdout_total_bytes == len(out_data)
        assert result.stderr_total_bytes == len(err_data)
    finally:
        out_stream.close()
        err_stream.close()


# ─── POSIX-ветка с фейковой группой процессов ─────────────────────

SIGTERM = 15
SIGKILL = 9


class PosixEnv:
    def __init__(self, process, *, identity=None):
        self.process = process
        self.alive = False
        self.kills = []
        self.identity = identity
        self.identity_calls = []

    def kill(self, pgid, sig):
        self.kills.append((pgid, sig))
        if sig in (SIGKILL, SIGTERM):
            self.alive = False
            self.process.finish(128 + sig)

    def group_alive(self, pgid):
        del pgid
        return self.alive

    def identity_provider(self, pid):
        self.identity_calls.append(pid)
        if callable(self.identity):
            return self.identity(pid)
        return self.identity

    def runner(self, clock, cancel=None, **kwargs):
        del cancel
        return ProcessRunner(
            platform="linux",
            process_factory=FakeFactory(self.process),
            clock=clock,
            sleep=clock.sleep,
            identity_provider=self.identity_provider,
            group_kill=self.kill,
            group_alive=self.group_alive,
            **kwargs,
        )


def test_posix_normal_exit_confirms_group_gone():
    clock = FakeClock()
    process = FakeProcess(pid=5555, exit_code=0, stdout=b"ok")
    env = PosixEnv(process, identity=(100.0, "/opt/mmain.exe"))
    outcome = env.runner(clock).run(_request(timeout_s=5.0))

    assert outcome.returncode == 0
    assert outcome.stdout == "ok"
    assert outcome.cleanup_status is CleanupStatus.CONFIRMED
    assert outcome.identity == ProcessIdentity(
        5555, 100.0, "/opt/mmain.exe", "pgid:5555")
    assert env.kills == []


def test_posix_timeout_uses_process_group_sigterm_then_confirms():
    clock = FakeClock()
    process = FakeProcess(pid=5555)
    env = PosixEnv(process, identity=(100.0, "/opt/mmain.exe"))
    env.alive = True
    outcome = env.runner(clock).run(_request(
        timeout_s=1.0, poll_interval_s=0.5, terminate_grace_s=0.5))

    assert outcome.timed_out is True
    assert outcome.cleanup_status is CleanupStatus.CONFIRMED
    assert env.kills == [(5555, SIGTERM)]
    assert process.closed is True


def test_posix_term_ignored_escalates_to_sigkill():
    clock = FakeClock()
    process = FakeProcess(pid=5555)
    env = PosixEnv(process, identity=(100.0, "/opt/mmain.exe"))
    env.alive = True

    def kill(pgid, sig):
        env.kills.append((pgid, sig))
        if sig == SIGKILL:
            env.alive = False
            process.finish(137)

    env.kill = kill
    outcome = env.runner(clock).run(_request(
        timeout_s=1.0, poll_interval_s=0.25, terminate_grace_s=0.3))

    assert outcome.timed_out is True
    assert outcome.cleanup_status is CleanupStatus.CONFIRMED
    assert [sig for _, sig in env.kills] == [
        SIGTERM, SIGKILL]


def test_posix_cancel_terminates_group():
    clock = FakeClock()
    process = FakeProcess(pid=5555)
    env = PosixEnv(process, identity=(100.0, "/opt/mmain.exe"))
    env.alive = True
    cancel = threading.Event()
    cancel.set()
    outcome = env.runner(clock).run(
        _request(timeout_s=30.0, terminate_grace_s=0.2), cancel=cancel)

    assert outcome.cancelled is True
    assert outcome.timed_out is False
    assert outcome.cleanup_status is CleanupStatus.CONFIRMED
    assert env.kills and env.kills[0] == (5555, SIGTERM)


def test_posix_pid_reuse_does_not_signal_foreign_group():
    clock = FakeClock()
    process = FakeProcess(pid=5555)
    env = PosixEnv(process, identity=(100.0, "/opt/mmain.exe"))
    env.alive = True
    calls = {"count": 0}

    def identity(pid):
        del pid
        calls["count"] += 1
        if calls["count"] == 1:
            return (100.0, "/opt/mmain.exe")
        return (200.0, "/opt/other.exe")

    env.identity = identity
    outcome = env.runner(clock).run(_request(
        timeout_s=1.0, poll_interval_s=0.25, terminate_grace_s=0.2))

    assert outcome.timed_out is True
    assert env.kills == []
    assert outcome.cleanup_status is CleanupStatus.UNKNOWN
    assert "переиспользован" in outcome.cleanup_error
    assert any("чужой процесс не тронут" in w for w in outcome.warnings)
    assert env.alive is True


def test_posix_foreign_group_after_parent_exit_is_not_signalled():
    clock = FakeClock()
    process = FakeProcess(pid=5555, exit_code=0)
    env = PosixEnv(process, identity=(100.0, "/opt/mmain.exe"))
    env.alive = True
    calls = {"count": 0}

    def identity(pid):
        del pid
        calls["count"] += 1
        if calls["count"] == 1:
            return (100.0, "/opt/mmain.exe")
        return (200.0, "/opt/other.exe")

    env.identity = identity
    outcome = env.runner(clock).run(_request(
        timeout_s=5.0, terminate_grace_s=0.1))

    assert env.kills == []
    assert outcome.cleanup_status is CleanupStatus.UNKNOWN
    assert "переиспользован" in outcome.cleanup_error


# ─── Повторная доступность профиля после подтверждённой очистки ───

class _SimpleBackend:
    def __init__(self):
        self.holder = None
        self.closed = []

    def supported(self):
        return True

    def create(self, name):
        del name
        return 1

    def wait(self, handle, timeout_ms):
        del timeout_ms
        if self.holder is None:
            self.holder = handle
            return 0x0
        return 0x102

    def release(self, handle):
        if self.holder == handle:
            self.holder = None
        return True

    def close(self, handle):
        self.closed.append(handle)


def test_profile_available_again_after_confirmed_process_cleanup(
        monkeypatch, tmp_path):
    monkeypatch.setattr(
        profile, "OWNER_FILE", str(tmp_path / "owner.txt"))
    monkeypatch.setattr(
        profile, "STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setattr(profile, "_process_owner", None)
    backend = _SimpleBackend()
    clock = FakeClock()
    kernel = FakeKernel32()
    process = FakeProcess()
    kernel.on_terminate_job = lambda: process.finish(1)
    runner = _windows_runner(kernel, FakeFactory(process), clock)

    lease = profile.ProfileLease(
        owner_kind="cli", opid="op-run", backend=backend)
    with lease:
        outcome = runner.run(_request(timeout_s=1.0, poll_interval_s=0.5))
        assert outcome.timed_out is True
        assert outcome.cleanup_confirmed is True
        lease.release(cleanup_confirmed=outcome.cleanup_confirmed)

    assert lease.acquired is False
    second = profile.ProfileLease(
        owner_kind="cli", opid="op-next", backend=backend)
    with second:
        assert second.acquired is True
    assert backend.holder is None


def test_job_object_wraps_create_assign_terminate_wait_close():
    kernel = FakeKernel32()
    job = JobObject(kernel)
    assert job.handle is None
    assert job.job_id is None
    assert job.wait_empty(1.0) is False
    assert job.assign(901) == (False, 0)
    assert job.terminate(1) == (False, 0)

    handle, error = job.create()
    assert (handle, error) == (100, 0)
    assert job.handle == 100
    assert job.job_id == "job:0x64"
    again, error = job.create()
    assert (again, error) == (100, 0)
    assert sum(1 for call in kernel.calls if call[0] == "create_job") == 1

    assert job.assign(901) == (True, 0)
    assert ("assign_process", 100, 901) in kernel.calls
    assert job.resume(4242) == (True, 0)
    assert ("resume_process", 4242) in kernel.calls
    assert job.terminate(2) == (True, 0)
    assert ("terminate_job", 100, 2) in kernel.calls
    assert job.wait_empty(0.5) is True
    assert ("wait_job_empty", 100, 0.5) in kernel.calls

    job.close()
    assert 100 in kernel.closed
    assert job.handle is None
    job.close()
    assert kernel.closed.count(100) == 1


def test_job_object_create_failure_reports_error():
    kernel = FakeKernel32()
    kernel.create_fails = True
    kernel.create_error = 77
    job = JobObject(kernel)
    handle, error = job.create()
    assert (handle, error) == (None, 77)
    assert job.handle is None
    assert job.assign(901) == (False, 77)
    assert job.terminate() == (False, 77)


def test_pump_survives_broken_stream_after_partial_data():
    class BrokenStream:
        def __init__(self):
            self.sent = False

        def read(self, size):
            del size
            if not self.sent:
                self.sent = True
                return b"partial"
            raise OSError("канал оборван")

    pump = BoundedStreamPump(
        BrokenStream(), io.BytesIO(b"errors"),
        stdout_limit_bytes=100, stderr_limit_bytes=100)
    pump.start()
    result = pump.wait(timeout=2.0)
    assert result.finished is True
    assert result.stdout == b"partial"
    assert result.stderr == b"errors"
    assert result.stdout_truncated is False


def test_process_returns_output_when_stdio_breaks():
    class BrokenStdout:
        def __init__(self):
            self.sent = False

        def read(self, size):
            del size
            if not self.sent:
                self.sent = True
                return b"partial"
            raise ValueError("поток закрыт")

    clock = FakeClock()
    kernel = FakeKernel32()
    process = FakeProcess(exit_code=0)
    process.stdout = BrokenStdout()
    runner = _windows_runner(kernel, FakeFactory(process), clock)
    outcome = runner.run(_request())
    assert outcome.returncode == 0
    assert outcome.stdout == "partial"
    assert outcome.cleanup_confirmed is True


def test_job_assignment_failure_reports_cleanup_error_if_kill_fails():
    clock = FakeClock()
    kernel = FakeKernel32()
    kernel.assign_ok = False
    kernel.assign_error = 5
    kernel.terminate_process_ok = False
    kernel.terminate_process_error = 11
    process = FakeProcess(native_handle=901)
    runner = _windows_runner(kernel, FakeFactory(process), clock)

    with pytest.raises(CleanupError) as exc:
        runner.run(_request())

    assert "11" in str(exc.value)
    assert 100 in kernel.closed
    assert process.closed is True


def test_ctypes_kernel32_create_job_uses_kill_on_close_helper(monkeypatch):
    calls = []

    def fake_create():
        calls.append("create")
        return 55, 0

    monkeypatch.setattr(
        job_object, "create_kill_on_close_job", fake_create)
    kernel = CtypesKernel32()
    assert kernel.create_job() == (55, 0)
    assert calls == ["create"]


def test_assign_failure_warning_not_returned_but_refusal_reported():
    clock = FakeClock()
    kernel = FakeKernel32()
    kernel.assign_ok = False
    kernel.assign_error = 5
    process = FakeProcess(native_handle=901)
    kernel.on_terminate_process = lambda: process.finish(1)
    runner = _windows_runner(kernel, FakeFactory(process), clock)
    with pytest.raises(ProcessLaunchError):
        runner.run(_request())
    assert process.closed is True


def test_identity_provider_exception_cleans_own_windows_job():
    clock = FakeClock()
    kernel = FakeKernel32()
    process = FakeProcess()
    kernel.on_terminate_job = lambda: process.finish(1)

    def failing_identity(pid):
        del pid
        raise RuntimeError("идентичность недоступна")

    runner = ProcessRunner(
        platform="win32",
        kernel32=kernel,
        process_factory=FakeFactory(process),
        identity_provider=failing_identity,
        clock=clock,
        sleep=clock.sleep,
    )
    with pytest.raises(RuntimeError):
        runner.run(_request())

    assert ("terminate_job", 100, 1) in kernel.calls
    assert 100 in kernel.closed
    assert process.closed is True


def test_posix_identity_provider_exception_kills_own_group():
    clock = FakeClock()
    process = FakeProcess(pid=5555)
    env = PosixEnv(process)
    env.alive = True

    def failing_identity(pid):
        del pid
        raise RuntimeError("идентичность недоступна")

    env.identity = failing_identity
    runner = env.runner(clock)
    with pytest.raises(RuntimeError):
        runner.run(_request(timeout_s=5.0, terminate_grace_s=0.2))

    assert env.kills == [(5555, SIGKILL)]
    assert process.closed is True


def test_posix_sigkill_sent_to_children_after_leader_exited():
    clock = FakeClock()
    process = FakeProcess(pid=5555)
    env = PosixEnv(process)
    env.alive = True
    calls = {"count": 0}

    def identity(pid):
        del pid
        calls["count"] += 1
        if calls["count"] <= 2:
            return (100.0, "/opt/mmain.exe")
        return None

    def kill(pgid, sig):
        env.kills.append((pgid, sig))
        if sig == SIGTERM:
            process.finish(143)
        elif sig == SIGKILL:
            env.alive = False
            process.finish(137)

    env.identity = identity
    env.kill = kill
    outcome = env.runner(clock).run(_request(
        timeout_s=1.0, poll_interval_s=0.25, terminate_grace_s=0.2))

    assert outcome.timed_out is True
    assert outcome.cleanup_status is CleanupStatus.CONFIRMED
    assert [sig for _, sig in env.kills] == [SIGTERM, SIGKILL]


def test_open_process_failure_terminates_own_suspended_process():
    clock = FakeClock()
    kernel = FakeKernel32()
    kernel.open_process_result = (None, 5)
    process = FakeProcess(native_handle=None)
    runner = _windows_runner(kernel, FakeFactory(process), clock)

    with pytest.raises(ProcessLaunchError) as exc:
        runner.run(_request())

    assert "открыть" in str(exc.value)
    assert process.terminate_suspended_calls == 1
    assert process.returncode == 1
    assert not any(
        call[0] in ("assign_process", "resume_process")
        for call in kernel.calls)
    assert not any(call[0] == "terminate_job" for call in kernel.calls)
    assert 100 in kernel.closed
    assert process.closed is True


def test_open_process_failure_without_termination_reports_cleanup_error():
    clock = FakeClock()
    kernel = FakeKernel32()
    kernel.open_process_result = (None, 5)
    process = FakeProcess(native_handle=None)
    process.terminate_suspended = None  # type: ignore[assignment]
    runner = _windows_runner(kernel, FakeFactory(process), clock)

    with pytest.raises(CleanupError) as exc:
        runner.run(_request())

    assert "очистка не подтверждена" in str(exc.value)
    assert 100 in kernel.closed
    assert process.closed is True


def test_unexpected_pre_prepare_exception_terminates_own_suspended():
    clock = FakeClock()
    kernel = FakeKernel32()
    process = FakeProcess(native_handle=901)
    kernel.on_terminate_process = lambda: process.finish(1)

    def broken_assign(job_handle, process_handle):
        kernel.calls.append(("assign_process", job_handle, process_handle))
        raise RuntimeError("сбой назначения")

    kernel.assign_process = broken_assign  # type: ignore[assignment]
    runner = _windows_runner(kernel, FakeFactory(process), clock)

    with pytest.raises(RuntimeError, match="сбой назначения"):
        runner.run(_request())

    assert ("terminate_process_handle", 901, 1) in kernel.calls
    assert not any(call[0] == "resume_process" for call in kernel.calls)
    assert not any(call[0] == "terminate_job" for call in kernel.calls)
    assert 100 in kernel.closed
    assert process.closed is True


def test_unexpected_exception_after_assign_terminates_own_job():
    clock = FakeClock()
    kernel = FakeKernel32()
    process = FakeProcess(native_handle=901)
    kernel.on_terminate_job = lambda: process.finish(1)

    def broken_resume(pid):
        kernel.calls.append(("resume_process", pid))
        raise RuntimeError("сбой возобновления")

    kernel.resume_process = broken_resume  # type: ignore[assignment]
    runner = _windows_runner(kernel, FakeFactory(process), clock)

    with pytest.raises(RuntimeError, match="сбой возобновления"):
        runner.run(_request())

    assert ("assign_process", 100, 901) in kernel.calls
    assert ("terminate_job", 100, 1) in kernel.calls
    assert 100 in kernel.closed
    assert process.closed is True


@pytest.mark.skipif(sys.platform != "linux", reason="POSIX pipes test")
def test_posix_timeout_does_not_block_on_descendant_holding_pipe(tmp_path):
    import pathlib
    import signal
    import time as _time

    pid_file = tmp_path / "grandchild.pid"
    script = (
        "import pathlib, subprocess, sys\n"
        "child = subprocess.Popen([sys.executable, '-c', "
        "'import time; time.sleep(20)'], start_new_session=True)\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))\n"
    )
    runner = ProcessRunner(platform="linux")
    started = _time.monotonic()
    try:
        outcome = runner.run(SpawnRequest(
            argv=(sys.executable, "-c", script),
            timeout_s=0.35,
            poll_interval_s=0.02,
            terminate_grace_s=0.08,
        ))
    finally:
        try:
            pid = int(pathlib.Path(pid_file).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pid = 0
        if pid > 0:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    elapsed = _time.monotonic() - started
    assert elapsed < 1.2
    assert outcome.cleanup_status is CleanupStatus.CONFIRMED
    assert outcome.stdout_truncated is True
    assert any("не завершилось" in item for item in outcome.warnings)
