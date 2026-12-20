"""Единый headless-исполнитель: аренда, процесс, журнал, проверка и очистка."""

import ast
import hashlib
import io
import json
import os
import pathlib
import shutil
import sys
import threading
import time
import zlib

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

import pytest  # noqa: E402

from simintech_api.headless import profile as profile_mod  # noqa: E402
from simintech_api.headless.errors import (  # noqa: E402
    CleanupError,
    CliValidationError,
    OwnershipUnknownError,
    ProfileBusyError,
    ReconciliationRequiredError,
)
from simintech_api.headless.executor import (  # noqa: E402
    ConvertProjectRequest,
    ExecutionLimits,
    ExportSignalDbRequest,
    HeadlessConfig,
    HeadlessExecutor,
    RunMacroRequest,
    RunProjectRequest,
    SaveAsRequest,
    cleanup_staged,
    default_artifacts_dir,
    generate_opid,
    stage_project_copy,
)
from simintech_api.headless.journal import (  # noqa: E402
    OperationIntent,
    OperationJournal,
)
from simintech_api.headless.macros import TypedMacroRequest  # noqa: E402
from simintech_api.headless.process import (  # noqa: E402
    ProcessOutcome,
    SpawnRequest,
)
from simintech_api.headless.protocol import (  # noqa: E402
    CleanupStatus,
    EffectStatus,
    ProcessStatus,
    PublicationStatus,
)
from simintech_api.headless.workspace import (  # noqa: E402
    OperationWorkspace,
    WorkspacePolicy,
)
from simintech_api.headless import workspace as workspace_mod  # noqa: E402

MMAIN = "mmain.exe"
VALID_XPRT = (
    "<Header><project><page><object>"
    "<class_name>`Усилитель`</class_name>"
    "</object></page></project></Header>"
)


def _binary_prt(visible=1,
                payload=b"<Header><project><page/></project></Header>",
                *, declared=135, variant=(1, 1)):
    """Двоичный .prt: zlib-поток с шапкой проекта и признаком окна в байте 8."""
    header = bytearray(declared)
    header[0:4] = declared.to_bytes(4, "little")
    header[4] = 0
    header[5] = 0
    header[6] = variant[0]
    header[7] = variant[1]
    header[8] = visible
    return zlib.compress(bytes(header) + payload, 9)


VALID_PRT = _binary_prt()


class FakeBackend:
    def __init__(self, *, busy=False, supported=True):
        self.is_supported = supported
        self.busy = busy
        self.holder = None
        self.next_handle = 100
        self.created = []
        self.waits = []
        self.releases = []
        self.closed = []

    def supported(self):
        return self.is_supported

    def create(self, name):
        handle = self.next_handle
        self.next_handle += 1
        self.created.append((name, handle))
        return handle

    def wait(self, handle, timeout_ms):
        self.waits.append((handle, timeout_ms))
        if self.busy or self.holder is not None:
            return profile_mod.WAIT_TIMEOUT
        self.holder = handle
        return profile_mod.WAIT_OBJECT_0

    def release(self, handle):
        self.releases.append(handle)
        if self.holder == handle:
            self.holder = None
        return True

    def close(self, handle):
        self.closed.append(handle)


class FakeClock:
    def __init__(self, start=0.0):
        self.now = float(start)

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(0.0, float(seconds))


class FakeProcess:
    def __init__(self, pid=4242, returncode=0, stdout=b"", stderr=b""):
        self.pid = int(pid)
        self.native_handle = 901
        self.stdout = io.BytesIO(stdout)
        self.stderr = io.BytesIO(stderr)
        self.returncode = returncode
        self.closed = False

    def poll(self):
        return self.returncode

    def finish(self, code):
        self.returncode = int(code)

    def terminate_suspended(self):
        self.returncode = 1

    def close(self):
        self.closed = True
        for stream in (self.stdout, self.stderr):
            try:
                stream.close()
            except Exception:
                pass


class FakeFactory:
    def __init__(self, process=None, *, on_spawn=None):
        self.process = process if process is not None else FakeProcess()
        self.on_spawn = on_spawn
        self.calls = []
        self.events = []

    def spawn(self, request, *, suspended):
        self.calls.append(request)
        self.events.append("spawn")
        if self.on_spawn is not None:
            self.on_spawn(request)
        return self.process


@pytest.fixture(autouse=True)
def _reset_profile(monkeypatch):
    monkeypatch.setattr(profile_mod, "_process_owner", None)
    yield
    monkeypatch.setattr(profile_mod, "_process_owner", None)


def _make_source(tmp_path, name="model.prt", *, body=VALID_PRT, sidecars=False):
    src = tmp_path / "src"
    src.mkdir(parents=True, exist_ok=True)
    path = src / name
    if isinstance(body, str):
        path.write_text(body, encoding="utf-8")
    else:
        path.write_bytes(body)
    if sidecars:
        (src / (os.path.splitext(name)[0] + ".mgr")).write_bytes(b"MGR")
        (src / (os.path.splitext(name)[0] + ".db")).write_bytes(b"DB")
        (src / (os.path.splitext(name)[0] + ".dbconf")).write_text(
            "<Header><dbconfig/></Header>", encoding="utf-8")
    return path


def _token_factory():
    counter = getattr(_token_factory, "counter", 0) + 1
    _token_factory.counter = counter
    return f"{counter:016x}"


def _config(tmp_path, *, factory=None, run_callable=None, backend=None,
            clock=None, sleep=None, **kwargs):
    policy = WorkspacePolicy(txn_root=str(tmp_path / "txn"))
    limits = kwargs.pop("limits", ExecutionLimits(
        timeout_s=5.0, terminate_grace_s=0.05, poll_interval_s=0.001,
        artifact_read_timeout_s=0.2, artifact_poll_interval_s=0.001))
    data = dict(
        mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "artifacts"),
        journal_root=str(tmp_path / "journal"),
        workspace_policy=policy,
        limits=limits,
        env={"BASE": "1"},
        platform="linux",
        process_factory=factory,
        run_callable=run_callable,
        identity_provider=lambda pid: (1000.0, "mmain.exe"),
        group_kill=lambda pgid, sig: None,
        group_alive=lambda pgid: False,
        mutex_backend=backend if backend is not None else FakeBackend(),
        profile_owner_file=str(tmp_path / "owner"),
        profile_state_file=str(tmp_path / "state.json"),
        clock=clock if clock is not None else time.monotonic,
        sleep=sleep if sleep is not None else time.sleep,
        wall_clock=lambda: time.time(),
        token_factory=_token_factory,
    )
    data.update(kwargs)
    return HeadlessConfig(**data)


def _write_macro_results(request):
    """Сымитировать типизированный макрос по его файлу и манифесту."""
    argv = list(request.argv)
    macro_path = argv[argv.index("/macros") + 1]
    workspace_root = os.path.dirname(macro_path)
    meta_dir = os.path.join(workspace_root, "meta")
    inputs_path = os.path.join(meta_dir, "inputs.json")
    with open(inputs_path, "rb") as handle:
        manifest_bytes = handle.read()
    manifest = json.loads(manifest_bytes.decode("utf-8"))
    output_name = manifest["output"]
    out_dir = os.path.join(workspace_root, "out")
    output_path = os.path.join(out_dir, output_name)
    if not os.path.isdir(out_dir):
        os.makedirs(out_dir, exist_ok=True)
    if "expected_lines" in manifest:
        content = ("\n".join(manifest["expected_lines"]) + "\n").encode(
            "utf-8")
    else:
        content = b"<database><category/></database>"
    with open(output_path, "wb") as handle:
        handle.write(content)
    marker_sha = hashlib.sha256(manifest_bytes).hexdigest()
    marker = os.path.join(meta_dir, "marker.txt")
    with open(marker, "w", encoding="utf-8") as handle:
        handle.write(
            f"TOKEN={manifest['token']}\n"
            f"OPID={manifest['opid']}\n"
            "STATUS=ok\n"
            f"PROJECT={manifest['project']}\n"
            f"OUTPUT={manifest['output']}\n"
            f"MANIFEST={inputs_path}\n"
            f"SHA256={marker_sha}\n"
            "END_MARKER\n")


# ── convert_project / save_as ────────────────────────────────────

def test_convert_project_publishes_verifies_and_cleans(tmp_path):
    source = _make_source(tmp_path, sidecars=True)
    original_sha = hashlib.sha256(source.read_bytes()).hexdigest()
    target = tmp_path / "out" / "converted.xprt"
    journal = OperationJournal(str(tmp_path / "journal"))
    seen = {}

    def on_spawn(request):
        assert os.path.isfile(journal.intent_path("op-conv-1"))
        assert not os.path.exists(journal.result_path("op-conv-1"))
        argv = list(request.argv)
        seen["argv"] = argv
        seen["cwd"] = request.cwd
        seen["env"] = dict(request.env or {})
        seen["staged_copy"] = argv[2]
        seen["staged_out"] = argv[argv.index("/saveas") + 1]
        seen["copy_bytes"] = pathlib.Path(argv[2]).read_bytes()
        assert argv[0] == str(tmp_path / "mmain.exe")
        assert argv[1] == "/silentmode"
        assert argv[3:] == ["/saveas", seen["staged_out"], "/close", "/exit"]
        assert str(source) not in argv
        assert str(target) not in argv
        assert argv[2] != str(source)
        assert seen["staged_out"].endswith(".xprt")
        assert (tmp_path / "txn") in pathlib.Path(seen["staged_out"]).parents
        assert request.cwd == os.path.dirname(argv[2])
        assert "SIMINTECH_OUTPUT_DIR" in seen["env"]
        assert str(tmp_path / "txn") in seen["env"]["SIMINTECH_OUTPUT_DIR"]
        with open(seen["staged_out"], "w", encoding="utf-8") as handle:
            handle.write(VALID_XPRT)

    factory = FakeFactory(on_spawn=on_spawn)
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    result = executor.run(ConvertProjectRequest(
        source_path=str(source),
        target_path=str(target),
        opid="op-conv-1",
        request_id="req-1",
        publish=True,
    ))
    assert result.process_status is ProcessStatus.COMPLETED
    assert result.effect_status is EffectStatus.VERIFIED
    assert result.publication_status is PublicationStatus.PUBLISHED
    assert result.cleanup_status is CleanupStatus.CONFIRMED
    assert result.verified is True
    assert result.returncode == 0
    assert result.pid == 4242
    assert result.confirmed_actions
    assert target.read_text(encoding="utf-8") == VALID_XPRT
    assert hashlib.sha256(source.read_bytes()).hexdigest() == original_sha
    assert (tmp_path / "src" / "model.mgr").read_bytes() == b"MGR"
    assert result.artifacts
    assert result.artifacts[0].path == str(target)
    assert result.artifacts[0].sha256 == hashlib.sha256(
        target.read_bytes()).hexdigest()
    assert not list((tmp_path / "txn").rglob("workspaces/*"))
    assert seen["copy_bytes"] == source.read_bytes()
    record = journal.load_record("op-conv-1")
    assert record is not None
    assert record.verified is True
    assert record.process_status == "completed"
    assert record.intent_sha256


def test_convert_wrong_returncode_not_published(tmp_path):
    source = _make_source(tmp_path)
    target = tmp_path / "out" / "converted.xprt"

    def on_spawn(request):
        argv = list(request.argv)
        staged_out = argv[argv.index("/saveas") + 1]
        with open(staged_out, "w", encoding="utf-8") as handle:
            handle.write(VALID_XPRT)

    factory = FakeFactory(FakeProcess(returncode=1), on_spawn=on_spawn)
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    result = executor.run(ConvertProjectRequest(
        source_path=str(source), target_path=str(target),
        opid="op-conv-rc", publish=True))
    assert result.process_status is ProcessStatus.FAILED
    assert result.effect_status is EffectStatus.PARTIAL
    assert result.publication_status is PublicationStatus.NOT_PUBLISHED
    assert result.verified is False
    assert not target.exists()


def test_convert_corrupt_xml_fails_and_no_output_unverified(tmp_path):
    source = _make_source(tmp_path)
    target = tmp_path / "out" / "converted.xprt"

    def write_corrupt(request):
        argv = list(request.argv)
        staged_out = argv[argv.index("/saveas") + 1]
        with open(staged_out, "w", encoding="utf-8") as handle:
            handle.write("<Header><project><page>")

    factory = FakeFactory(FakeProcess(returncode=0),
                          on_spawn=write_corrupt)
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    result = executor.run(ConvertProjectRequest(
        source_path=str(source), target_path=str(target),
        opid="op-conv-corrupt", publish=True))
    assert result.process_status is ProcessStatus.COMPLETED
    assert result.effect_status is EffectStatus.FAILED
    assert result.publication_status is PublicationStatus.NOT_PUBLISHED
    assert result.verified is False
    assert "XML" in result.error
    assert not target.exists()

    factory2 = FakeFactory(FakeProcess(returncode=0))
    executor2 = HeadlessExecutor(_config(tmp_path, factory=factory2))
    result2 = executor2.run(ConvertProjectRequest(
        source_path=str(source), target_path=str(target),
        opid="op-conv-empty", publish=True))
    assert result2.effect_status is EffectStatus.UNVERIFIED
    assert result2.verified is False
    assert result2.publication_status is PublicationStatus.NOT_PUBLISHED
    assert not target.exists()


def test_convert_crash_after_write_keeps_diagnostics(tmp_path):
    source = _make_source(tmp_path)
    target = tmp_path / "out" / "converted.xprt"

    def on_spawn(request):
        argv = list(request.argv)
        staged_out = argv[argv.index("/saveas") + 1]
        with open(staged_out, "w", encoding="utf-8") as handle:
            handle.write(VALID_XPRT)

    factory = FakeFactory(
        FakeProcess(returncode=0xC0000005), on_spawn=on_spawn)
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    result = executor.run(ConvertProjectRequest(
        source_path=str(source), target_path=str(target),
        opid="op-conv-crash", publish=True))
    assert result.process_status is ProcessStatus.CRASHED
    assert result.exit_info is not None
    assert result.exit_info.crash is True
    assert result.effect_status is EffectStatus.PARTIAL
    assert result.publication_status is PublicationStatus.NOT_PUBLISHED
    assert result.verified is False
    assert not target.exists()


def test_convert_target_exists_needs_overwrite_and_guards_change(tmp_path):
    source = _make_source(tmp_path)
    target = tmp_path / "out" / "converted.xprt"
    target.parent.mkdir(parents=True)
    target.write_text("OLD", encoding="utf-8")

    factory = FakeFactory()
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    result = executor.run(ConvertProjectRequest(
        source_path=str(source), target_path=str(target),
        opid="op-conv-exists", publish=True, overwrite=False))
    assert result.process_status is ProcessStatus.NOT_STARTED
    assert result.verified is False
    assert factory.calls == []
    assert target.read_text(encoding="utf-8") == "OLD"

    def change_target_and_write(request):
        target.write_text("CONCURRENT", encoding="utf-8")
        argv = list(request.argv)
        staged_out = argv[argv.index("/saveas") + 1]
        with open(staged_out, "w", encoding="utf-8") as handle:
            handle.write(VALID_XPRT)

    factory2 = FakeFactory(on_spawn=change_target_and_write)
    executor2 = HeadlessExecutor(_config(tmp_path, factory=factory2))
    result2 = executor2.run(ConvertProjectRequest(
        source_path=str(source), target_path=str(target),
        opid="op-conv-race", publish=True, overwrite=True))
    assert result2.effect_status is EffectStatus.VERIFIED
    assert result2.publication_status is PublicationStatus.FAILED
    assert result2.verified is False
    assert target.read_text(encoding="utf-8") == "CONCURRENT"


def test_convert_source_change_during_run_blocks_publication(tmp_path):
    source = _make_source(tmp_path)
    original = source.read_bytes()
    target = tmp_path / "out" / "converted.xprt"

    def on_spawn(request):
        argv = list(request.argv)
        staged_out = argv[argv.index("/saveas") + 1]
        with open(staged_out, "w", encoding="utf-8") as handle:
            handle.write(VALID_XPRT)
        stat = source.stat()
        source.write_bytes(b"X" * len(original))
        os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    factory = FakeFactory(on_spawn=on_spawn)
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    result = executor.run(ConvertProjectRequest(
        source_path=str(source), target_path=str(target),
        opid="op-conv-src", publish=True))
    assert result.verified is False
    assert result.publication_status is PublicationStatus.NOT_PUBLISHED
    assert "изменил" in result.error or "изменились" in result.error
    assert not target.exists()


def test_convert_refuses_target_in_source_tree_and_network(tmp_path):
    source = _make_source(tmp_path)
    factory = FakeFactory()
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    inside = tmp_path / "src" / "copy.xprt"
    result = executor.run(ConvertProjectRequest(
        source_path=str(source), target_path=str(inside),
        opid="op-conv-inside", publish=True))
    assert result.verified is False
    assert result.process_status is ProcessStatus.NOT_STARTED
    assert result.publication_status is PublicationStatus.NOT_PUBLISHED
    assert factory.calls == []
    assert not inside.exists()
    network = "\\\\" + "srv" + "\\" + "share" + "\\out.xprt"
    result2 = executor.run(ConvertProjectRequest(
        source_path=str(source), target_path=network,
        opid="op-conv-net", publish=True))
    assert result2.verified is False
    assert factory.calls == []


def test_convert_refuses_absolute_output_in_project(tmp_path):
    xprt = _make_source(
        tmp_path, "model.xprt",
        body="<Header><project><page><object>"
             "<property><name>FileName</name>"
             "<value>`C:/Temp/out.txt`</value></property>"
             "</object></page></project></Header>")
    target = tmp_path / "out" / "converted.prt"
    factory = FakeFactory()
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    result = executor.run(ConvertProjectRequest(
        source_path=str(xprt), target_path=str(target),
        opid="op-conv-abs", publish=True))
    assert result.verified is False
    assert result.process_status is ProcessStatus.NOT_STARTED
    assert factory.calls == []
    assert not target.exists()


def test_save_as_publish_false_archives_verified_artifact(tmp_path):
    source = _make_source(tmp_path)

    def on_spawn(request):
        argv = list(request.argv)
        staged_out = argv[argv.index("/saveas") + 1]
        assert staged_out.endswith(".prt")
        with open(staged_out, "wb") as handle:
            handle.write(VALID_PRT)

    factory = FakeFactory(on_spawn=on_spawn)
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    result = executor.run(SaveAsRequest(
        source_path=str(source),
        output_path=str(tmp_path / "out" / "saved.prt"),
        opid="op-saveas-1",
        request_id="r1",
        publish=False,
    ))
    assert result.method == "save_as"
    assert result.process_status is ProcessStatus.COMPLETED
    assert result.effect_status is EffectStatus.VERIFIED
    assert result.publication_status is PublicationStatus.NOT_REQUESTED
    assert result.verified is True
    assert result.artifacts
    archived = pathlib.Path(result.artifacts[0].path)
    assert archived.is_file()
    assert archived.read_bytes() == VALID_PRT
    assert str(tmp_path / "artifacts") in str(archived)
    assert not (tmp_path / "out" / "saved.prt").exists()


def test_run_callable_seam_is_used(tmp_path):
    source = _make_source(tmp_path)
    target = tmp_path / "out" / "converted.xprt"
    seen = {}

    def run_callable(request):
        seen["request"] = request
        argv = list(request.argv)
        staged_out = argv[argv.index("/saveas") + 1]
        with open(staged_out, "w", encoding="utf-8") as handle:
            handle.write(VALID_XPRT)
        return ProcessOutcome(
            returncode=0, cleanup_status=CleanupStatus.CONFIRMED)

    executor = HeadlessExecutor(_config(tmp_path, run_callable=run_callable))
    result = executor.convert_project(
        str(source), str(target), opid="op-callable")
    assert isinstance(seen["request"], SpawnRequest)
    assert seen["request"].argv[1] == "/silentmode"
    assert result.verified is True
    assert target.read_text(encoding="utf-8") == VALID_XPRT


# ── тайм-аут, отмена, сбой запуска, профиль, журнал ──────────────

def test_timeout_and_cancel_write_journal_and_cleanup(tmp_path):
    source = _make_source(tmp_path)
    target = tmp_path / "out" / "converted.xprt"
    clock = FakeClock()
    process = FakeProcess(returncode=None)

    class NeverEnds(FakeProcess):
        def poll(self):
            return None

    never = NeverEnds()
    factory = FakeFactory(never)
    executor = HeadlessExecutor(_config(
        tmp_path, factory=factory, clock=clock, sleep=clock.sleep,
        limits=ExecutionLimits(
            timeout_s=0.05, terminate_grace_s=0.01,
            poll_interval_s=0.01, artifact_read_timeout_s=0.05,
            artifact_poll_interval_s=0.001)))
    result = executor.run(ConvertProjectRequest(
        source_path=str(source), target_path=str(target),
        opid="op-timeout", publish=True))
    assert result.process_status is ProcessStatus.TIMED_OUT
    assert result.verified is False
    assert result.publication_status is PublicationStatus.NOT_PUBLISHED
    assert result.cleanup_status in (
        CleanupStatus.CONFIRMED, CleanupStatus.NOT_REQUIRED)
    record = OperationJournal(str(tmp_path / "journal")).load_record(
        "op-timeout")
    assert record is not None
    assert record.process_status == "timed_out"
    assert not (tmp_path / "out" / "converted.xprt").exists()
    del process

    cancel = threading.Event()
    clock2 = FakeClock()

    class CancelFactory(FakeFactory):
        def spawn(self, request, *, suspended):
            result_process = NeverEnds()
            cancel.set()
            self.calls.append(request)
            return result_process

    factory2 = CancelFactory()
    executor2 = HeadlessExecutor(_config(
        tmp_path / "second", factory=factory2, clock=clock2,
        sleep=clock2.sleep,
        limits=ExecutionLimits(
            timeout_s=1.0, terminate_grace_s=0.01,
            poll_interval_s=0.01, artifact_read_timeout_s=0.05,
            artifact_poll_interval_s=0.001)))
    source2 = _make_source(tmp_path / "second")
    result2 = executor2.run(ConvertProjectRequest(
        source_path=str(source2),
        target_path=str(tmp_path / "second" / "out" / "c.xprt"),
        opid="op-cancel", publish=True, cancel=cancel))
    assert result2.process_status is ProcessStatus.CANCELLED
    assert result2.verified is False
    record2 = OperationJournal(
        str(tmp_path / "second" / "journal")).load_record("op-cancel")
    assert record2 is not None
    assert record2.process_status == "cancelled"


def test_launch_failure_writes_result_and_cleans_copy(tmp_path):
    source = _make_source(tmp_path)
    target = tmp_path / "out" / "converted.xprt"

    class BoomFactory:
        def __init__(self):
            self.calls = 0

        def spawn(self, request, *, suspended):
            self.calls += 1
            raise OSError("spawn failed")

    factory = BoomFactory()
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    result = executor.run(ConvertProjectRequest(
        source_path=str(source), target_path=str(target),
        opid="op-launch-fail", publish=True))
    assert result.process_status is ProcessStatus.NOT_STARTED
    assert result.effect_status is EffectStatus.FAILED
    assert result.verified is False
    assert "spawn failed" in result.error
    assert result.cleanup_status is CleanupStatus.CONFIRMED
    assert factory.calls == 1
    assert not list((tmp_path / "txn").rglob("workspaces/*"))
    record = OperationJournal(str(tmp_path / "journal")).load_record(
        "op-launch-fail")
    assert record is not None
    assert record.effect_status == "failed"


def test_profile_busy_raises_without_spawn_and_journals(tmp_path):
    source = _make_source(tmp_path)
    target = tmp_path / "out" / "converted.xprt"
    factory = FakeFactory()
    backend = FakeBackend(busy=True)
    executor = HeadlessExecutor(_config(
        tmp_path, factory=factory, backend=backend))
    with pytest.raises(ProfileBusyError):
        executor.run(ConvertProjectRequest(
            source_path=str(source), target_path=str(target),
            opid="op-busy", publish=True))
    assert factory.calls == []
    assert not target.exists()
    record = OperationJournal(str(tmp_path / "journal")).load_record(
        "op-busy")
    assert record is not None
    assert record.verified is False
    assert "занят" in record.error
    assert record.publication_status == "not_published"


def test_journal_reconciliation_blocks_new_execution(tmp_path):
    journal = OperationJournal(str(tmp_path / "journal"))
    journal.write_intent(OperationIntent(
        opid="op-stuck", method="convert_project", modifying=True))
    source = _make_source(tmp_path)
    target = tmp_path / "out" / "converted.xprt"
    factory = FakeFactory()
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    with pytest.raises(ReconciliationRequiredError):
        executor.convert_project(
            str(source), str(target), opid="op-next")
    assert factory.calls == []
    assert sorted(journal.list_opids()) == ["op-stuck"]


def test_cleanup_failure_marks_published_cleanup_failed(tmp_path,
                                                        monkeypatch):
    source = _make_source(tmp_path)
    target = tmp_path / "out" / "converted.xprt"

    def on_spawn(request):
        argv = list(request.argv)
        staged_out = argv[argv.index("/saveas") + 1]
        with open(staged_out, "w", encoding="utf-8") as handle:
            handle.write(VALID_XPRT)

    def fail_cleanup(self):
        raise CleanupError("каталог занят")

    monkeypatch.setattr(OperationWorkspace, "cleanup", fail_cleanup)
    factory = FakeFactory(on_spawn=on_spawn)
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    result = executor.run(ConvertProjectRequest(
        source_path=str(source), target_path=str(target),
        opid="op-cleanfail", publish=True))
    assert result.publication_status is (
        PublicationStatus.PUBLISHED_CLEANUP_FAILED)
    assert result.published_with_cleanup_failure is True
    assert result.cleanup_status in (
        CleanupStatus.INCOMPLETE, CleanupStatus.UNKNOWN)
    assert result.blocks_new_writes is True
    assert result.verified is False
    assert target.exists()
    record = OperationJournal(str(tmp_path / "journal")).load_record(
        "op-cleanfail")
    assert record is not None
    assert record.published_with_cleanup_failure is True
    state = OperationJournal(
        str(tmp_path / "journal")).reconciliation_state()
    assert state.blocks_new_writes is True
    assert state.published_with_cleanup_failure == ("op-cleanfail",)


# ── run_macro: типизированный ────────────────────────────────────

def test_typed_write_file_macro_verified_and_published(tmp_path):
    source = _make_source(tmp_path)
    target = tmp_path / "out" / "result.txt"
    seen = {}

    def on_spawn(request):
        argv = list(request.argv)
        macro_path = argv[argv.index("/macros") + 1]
        raw = pathlib.Path(macro_path).read_bytes()
        seen["macro_bytes"] = raw
        assert not raw.startswith(b"\xef\xbb\xbf")
        text = raw.decode("cp1251" if b"\xcc" in raw and b"\xd0" not in raw
                          else "utf-8", errors="replace")
        seen["macro_text"] = text
        assert "hl_status = \"ok\";" in text
        assert "openproject(" in text
        assert "writelnutf8(hl_fid," in text
        assert "END_MARKER" in text
        assert text.index("freeobject(hl_fid);") < text.rindex(
            "hl_fid = createfile(")
        assert "closeapp;" in text
        assert str(source) not in text
        assert "result.txt" in text
        _write_macro_results(request)

    factory = FakeFactory(on_spawn=on_spawn)
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    typed = TypedMacroRequest(
        kind="write_file",
        project_path=str(source),
        output_path="result.txt",
        marker_path=str(tmp_path / "unused-marker.txt"),
        lines=("первая строка", 'кавычка "два"', "42"),
    )
    result = executor.run(RunMacroRequest(
        source_path=str(source),
        typed=typed,
        output_path=str(target),
        publish=True,
        opid="op-macro-write",
        request_id="req-m",
    ))
    assert result.method == "run_macro"
    assert result.process_status is ProcessStatus.COMPLETED
    assert result.effect_status is EffectStatus.VERIFIED
    assert result.publication_status is PublicationStatus.PUBLISHED
    assert result.verified is True
    assert target.read_text(encoding="utf-8") == (
        "первая строка\nкавычка \"два\"\n42\n")
    assert len(seen["macro_bytes"]) <= 256 * 1024


def test_typed_macro_without_publish_archives_artifact(tmp_path):
    source = _make_source(tmp_path)

    def on_spawn(request):
        _write_macro_results(request)

    factory = FakeFactory(on_spawn=on_spawn)
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    typed = TypedMacroRequest(
        kind="write_file",
        project_path=str(source),
        output_path="",
        marker_path="",
        lines=("только в архиве",),
    )
    result = executor.run(RunMacroRequest(
        source_path=str(source), typed=typed, publish=False,
        opid="op-macro-archive"))
    assert result.effect_status is EffectStatus.VERIFIED
    assert result.publication_status is PublicationStatus.NOT_REQUESTED
    assert result.verified is True
    outputs = [item for item in result.artifacts
               if item.role == "macro_output"]
    assert outputs
    stored = pathlib.Path(outputs[0].path)
    assert stored.is_file()
    assert stored.read_text(encoding="utf-8") == "только в архиве\n"


def test_typed_db_export_prt_and_pak(tmp_path):
    source = _make_source(tmp_path)

    def on_spawn(request):
        _write_macro_results(request)

    factory = FakeFactory(on_spawn=on_spawn)
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    target = tmp_path / "out" / "signals.xml"
    typed = TypedMacroRequest(
        kind="db_export",
        project_path=str(source),
        output_path=str(target),
        marker_path="",
    )
    result = executor.run(RunMacroRequest(
        source_path=str(source), typed=typed, publish=True,
        opid="op-db-prt"))
    assert result.effect_status is EffectStatus.VERIFIED
    assert result.publication_status is PublicationStatus.PUBLISHED
    assert result.verified is True
    assert target.read_text(encoding="utf-8").startswith("<database")

    pak_dir = tmp_path / "pak"
    pak_dir.mkdir()
    prt = pak_dir / "one.prt"
    prt.write_bytes(VALID_PRT)
    pak = pak_dir / "pack.pak"
    pak.write_text(
        "[Form]\nRect.L=0\n[Common]\nRelativePath=1\n"
        "[Files]\nCount=1\n0=one.prt\n[Active]\n0=1\n[TimeSync]\n0=1\n",
        encoding="utf-8-sig")
    factory2 = FakeFactory(on_spawn=on_spawn)
    executor2 = HeadlessExecutor(_config(
        tmp_path / "pakrun", factory=factory2))
    target2 = tmp_path / "pakrun" / "out" / "signals.xml"
    typed2 = TypedMacroRequest(
        kind="db_export",
        project_path=str(pak),
        output_path=str(target2),
        marker_path="",
        pack_member_index=0,
    )
    result2 = executor2.run(RunMacroRequest(
        source_path=str(pak), typed=typed2, publish=True,
        opid="op-db-pak"))
    assert result2.verified is True
    assert target2.is_file()
    macro_calls = factory2.calls
    assert macro_calls
    del macro_calls

    factory3 = FakeFactory()
    executor3 = HeadlessExecutor(_config(tmp_path / "pakerr",
                                         factory=factory3))
    typed_bad = TypedMacroRequest(
        kind="db_export",
        project_path=str(pak),
        output_path=str(tmp_path / "pakerr" / "signals.xml"),
        marker_path="",
    )
    result3 = executor3.run(RunMacroRequest(
        source_path=str(pak), typed=typed_bad, publish=True,
        opid="op-db-pak-bad"))
    assert result3.verified is False
    assert result3.process_status is ProcessStatus.NOT_STARTED
    assert factory3.calls == []


def test_typed_macro_failures_rc0_without_effect_and_invalid_marker(
        tmp_path):
    source = _make_source(tmp_path)
    target = tmp_path / "out" / "signals.xml"

    factory = FakeFactory()  # rc=0, ничего не создано
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    typed = TypedMacroRequest(
        kind="db_export", project_path=str(source),
        output_path=str(target), marker_path="")
    result = executor.run(RunMacroRequest(
        source_path=str(source), typed=typed, publish=True,
        opid="op-macro-noeffect"))
    assert result.process_status is ProcessStatus.COMPLETED
    assert result.effect_status is EffectStatus.UNVERIFIED
    assert result.verified is False
    assert result.publication_status is PublicationStatus.NOT_PUBLISHED
    assert not target.exists()

    def wrong_marker(request):
        _write_macro_results(request)
        argv = list(request.argv)
        workspace_root = os.path.dirname(
            argv[argv.index("/macros") + 1])
        marker = os.path.join(workspace_root, "meta", "marker.txt")
        text = pathlib.Path(marker).read_text(encoding="utf-8")
        pathlib.Path(marker).write_text(
            text.replace("TOKEN=", "TOKEN=alien-", 1), encoding="utf-8")

    factory2 = FakeFactory(on_spawn=wrong_marker)
    executor2 = HeadlessExecutor(_config(
        tmp_path / "wrong", factory=factory2))
    source2 = _make_source(tmp_path / "wrong")
    typed2 = TypedMacroRequest(
        kind="db_export", project_path=str(source2),
        output_path=str(tmp_path / "wrong" / "out.xml"), marker_path="")
    result2 = executor2.run(RunMacroRequest(
        source_path=str(source2), typed=typed2, publish=True,
        opid="op-macro-alien"))
    assert result2.process_status is ProcessStatus.COMPLETED
    assert result2.effect_status is EffectStatus.FAILED
    assert result2.verified is False
    assert "токен" in result2.error


def test_typed_macro_corrupt_output_and_stale_output(tmp_path):
    source = _make_source(tmp_path)
    target = tmp_path / "out" / "signals.xml"

    def corrupt(request):
        _write_macro_results(request)
        argv = list(request.argv)
        workspace_root = os.path.dirname(
            argv[argv.index("/macros") + 1])
        output = os.path.join(workspace_root, "out", "signals.xml")
        pathlib.Path(output).write_text("<database><broken", encoding="utf-8")

    factory = FakeFactory(on_spawn=corrupt)
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    typed = TypedMacroRequest(
        kind="db_export", project_path=str(source),
        output_path=str(target), marker_path="")
    result = executor.run(RunMacroRequest(
        source_path=str(source), typed=typed, publish=True,
        opid="op-macro-corrupt"))
    assert result.effect_status is EffectStatus.FAILED
    assert result.verified is False
    assert not target.exists()

    def stale(request):
        _write_macro_results(request)
        argv = list(request.argv)
        workspace_root = os.path.dirname(
            argv[argv.index("/macros") + 1])
        output = os.path.join(workspace_root, "out", "out.xml")
        old = time.time_ns() - 10_000_000_000
        os.utime(output, ns=(old, old))

    factory2 = FakeFactory(on_spawn=stale)
    executor2 = HeadlessExecutor(_config(
        tmp_path / "stale", factory=factory2))
    source2 = _make_source(tmp_path / "stale")
    typed2 = TypedMacroRequest(
        kind="db_export", project_path=str(source2),
        output_path=str(tmp_path / "stale" / "out.xml"), marker_path="")
    result2 = executor2.run(RunMacroRequest(
        source_path=str(source2), typed=typed2, publish=True,
        opid="op-macro-stale"))
    assert result2.effect_status is EffectStatus.FAILED
    assert result2.verified is False
    assert "устарев" in result2.error


def test_typed_macro_rc_failure_with_valid_artifacts_is_partial(tmp_path):
    source = _make_source(tmp_path)
    target = tmp_path / "out" / "result.txt"

    def on_spawn(request):
        _write_macro_results(request)

    factory = FakeFactory(
        FakeProcess(returncode=1), on_spawn=on_spawn)
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    typed = TypedMacroRequest(
        kind="write_file", project_path=str(source),
        output_path="", marker_path="", lines=("строка",))
    result = executor.run(RunMacroRequest(
        source_path=str(source), typed=typed,
        output_path=str(target), publish=True, opid="op-macro-rcfail"))
    assert result.process_status is ProcessStatus.FAILED
    assert result.effect_status is EffectStatus.PARTIAL
    assert result.publication_status is PublicationStatus.NOT_PUBLISHED
    assert result.verified is False
    assert not target.exists()


# ── run_macro: экспертный ────────────────────────────────────────

def test_expert_macro_honest_unverified_and_not_rewritten(tmp_path):
    source = _make_source(tmp_path)
    macro_text = (
        "initialization\n"
        "  // closeapp; только комментарий\n"
        '  x = "{project}";\n'
        "end;\n"
    )
    seen = {}

    def on_spawn(request):
        argv = list(request.argv)
        macro_path = argv[argv.index("/macros") + 1]
        seen["bytes"] = pathlib.Path(macro_path).read_bytes()
        seen["cwd"] = request.cwd

    factory = FakeFactory(on_spawn=on_spawn)
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    result = executor.run(RunMacroRequest(
        source_path=str(source), macro_text=macro_text,
        opid="op-expert-plain"))
    assert result.process_status is ProcessStatus.COMPLETED
    assert result.effect_status is EffectStatus.UNVERIFIED
    assert result.verified is False
    assert any("экспертный" in item for item in result.warnings)
    decoded = seen["bytes"].decode("cp1251")
    assert decoded == macro_text
    assert "closeapp;" in decoded  # только из комментария
    assert decoded.count("closeapp;") == 1
    assert "{project}" in decoded
    assert seen["cwd"] == str(
        pathlib.Path(factory.calls[0].cwd))


def test_expert_macro_with_marker_token_is_verified(tmp_path):
    source = _make_source(tmp_path)
    token = "expert-token-0123456789"

    def on_spawn(request):
        cwd = pathlib.Path(request.cwd)
        (cwd / "out.bin").write_bytes(b"expert-output")
        marker = cwd / "marker.txt"
        marker.write_text(
            f"TOKEN={token}\n"
            "OPID=op-expert-marker\n"
            "STATUS=ok\n"
            "PROJECT=model.prt\n"
            "OUTPUT=out.bin\n"
            f"SHA256={'c' * 64}\n"
            "END_MARKER\n", encoding="utf-8")

    macro = (
        "initialization\n"
        '  fid = createfile("marker.txt", -1);\n'
        "end;\n"
    )
    factory = FakeFactory(on_spawn=on_spawn)
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    result = executor.run(RunMacroRequest(
        source_path=str(source), macro_text=macro,
        marker_path="marker.txt",
        marker_token=token,
        expected_sha256="c" * 64,
        opid="op-expert-marker"))
    assert result.effect_status is EffectStatus.VERIFIED
    assert result.verified is True


def test_expert_macro_validator_and_rejections(tmp_path):
    source = _make_source(tmp_path)
    checked = {}

    def on_spawn(request):
        cwd = pathlib.Path(request.cwd)
        (cwd / "result.dat").write_bytes(b"good-data")

    def validator(path):
        checked["path"] = path
        return pathlib.Path(path).read_bytes() == b"good-data"

    factory = FakeFactory(on_spawn=on_spawn)
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    result = executor.run(RunMacroRequest(
        source_path=str(source),
        macro_text="initialization\nend;\n",
        output_path="result.dat",
        validator=validator,
        opid="op-expert-val"))
    assert result.effect_status is EffectStatus.VERIFIED
    assert result.verified is True
    assert checked["path"].endswith("result.dat")

    factory2 = FakeFactory()
    executor2 = HeadlessExecutor(_config(
        tmp_path / "outside", factory=factory2))
    source2 = _make_source(tmp_path / "outside")
    result2 = executor2.run(RunMacroRequest(
        source_path=str(source2),
        macro_text=(
            "initialization\n"
            '  f = createfile("C:/Temp/outside.out", -1);\n'
            "end;\n"),
        opid="op-expert-abs"))
    assert result2.verified is False
    assert result2.process_status is ProcessStatus.NOT_STARTED
    assert factory2.calls == []

    result3 = executor2.run(RunMacroRequest(
        source_path=str(source2), macro_text="initialization\nend;\n",
        marker_path="marker.txt", opid="op-expert-notoken"))
    assert result3.verified is False


# ── run_project_file ─────────────────────────────────────────────

def test_run_project_file_command_and_unverified_without_proof(tmp_path):
    source = _make_source(tmp_path)
    seen = {}

    def on_spawn(request):
        seen["argv"] = list(request.argv)
        seen["cwd"] = request.cwd

    factory = FakeFactory(on_spawn=on_spawn)
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    result = executor.run(RunProjectRequest(
        source_path=str(source), end_time=10,
        opid="op-run-unverified"))
    argv = seen["argv"]
    assert argv == [
        str(tmp_path / "mmain.exe"), "/silentmode", argv[2],
        "/setparameter", "endtime", "10", "/start", "/run",
        "/exitonstop"]
    assert argv[2] != str(source)
    assert (tmp_path / "txn") in pathlib.Path(argv[2]).parents
    assert result.process_status is ProcessStatus.COMPLETED
    assert result.effect_status is EffectStatus.UNVERIFIED
    assert result.verified is False
    assert "не подтвержд" in result.error
    assert result.publication_status is PublicationStatus.NOT_REQUESTED
    assert result.cleanup_status is CleanupStatus.CONFIRMED


def test_run_project_file_with_saved_output_is_verified(tmp_path):
    source = _make_source(tmp_path)

    def on_spawn(request):
        cwd = pathlib.Path(request.cwd)
        (cwd / "out.txt").write_text("t=0 y=1\nt=10 y=2\n",
                                     encoding="utf-8")

    factory = FakeFactory(on_spawn=on_spawn)
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    result = executor.run(RunProjectRequest(
        source_path=str(source), end_time=10,
        output_paths=("out.txt",),
        expected_lines=("t=0 y=1", "t=10 y=2"),
        opid="op-run-output"))
    assert result.effect_status is EffectStatus.UNVERIFIED
    assert result.verified is False
    assert "время" in result.error

    result_confirmed = executor.run(RunProjectRequest(
        source_path=str(source), end_time=10,
        output_paths=("out.txt",),
        expected_lines=("t=0 y=1", "t=10 y=2"),
        validator=lambda path: "y=2" in pathlib.Path(path).read_text(
            encoding="utf-8"),
        opid="op-run-output-confirmed"))
    assert result_confirmed.effect_status is EffectStatus.VERIFIED
    assert result_confirmed.verified is True
    assert result_confirmed.artifacts
    stored = pathlib.Path(result_confirmed.artifacts[0].path)
    assert stored.is_file()
    assert "y=2" in stored.read_text(encoding="utf-8")
    assert str(tmp_path / "artifacts") in str(stored)


def test_run_project_file_stale_or_corrupt_output_not_verified(tmp_path):
    source = _make_source(tmp_path)

    def stale(request):
        cwd = pathlib.Path(request.cwd)
        output = cwd / "out.txt"
        output.write_text("old\n", encoding="utf-8")
        old = time.time_ns() - 10_000_000_000
        os.utime(output, ns=(old, old))

    factory = FakeFactory(on_spawn=stale)
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    result = executor.run(RunProjectRequest(
        source_path=str(source), end_time=10,
        output_paths=("out.txt",), opid="op-run-stale"))
    assert result.effect_status is EffectStatus.UNVERIFIED
    assert result.verified is False
    assert "устарев" in result.error

    def corrupt(request):
        cwd = pathlib.Path(request.cwd)
        (cwd / "out.xprt").write_text("<Header><project><page>",
                                      encoding="utf-8")

    factory2 = FakeFactory(on_spawn=corrupt)
    executor2 = HeadlessExecutor(_config(
        tmp_path / "corrupt", factory=factory2))
    source2 = _make_source(tmp_path / "corrupt")
    result2 = executor2.run(RunProjectRequest(
        source_path=str(source2), end_time=10,
        output_paths=("out.xprt",), opid="op-run-corrupt"))
    assert result2.verified is False
    assert result2.effect_status is EffectStatus.UNVERIFIED


def test_run_project_validator_and_failed_process(tmp_path):
    source = _make_source(tmp_path)
    seen = {}

    def validator(path):
        seen["path"] = path
        return pathlib.Path(path).is_file()

    factory = FakeFactory()
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    result = executor.run(RunProjectRequest(
        source_path=str(source), end_time=5,
        validator=validator, opid="op-run-validator"))
    assert result.effect_status is EffectStatus.VERIFIED
    assert result.verified is True
    assert seen["path"].endswith("model.prt")

    result_false = executor.run(RunProjectRequest(
        source_path=str(source), end_time=5,
        validator=lambda path: False, opid="op-run-validator-false"))
    assert result_false.effect_status is EffectStatus.UNVERIFIED
    assert result_false.verified is False
    assert "валидатор" in result_false.error

    def broken_validator(path):
        raise RuntimeError("validator failure")

    result_broken = executor.run(RunProjectRequest(
        source_path=str(source), end_time=5,
        validator=broken_validator, opid="op-run-validator-broken"))
    assert result_broken.effect_status is EffectStatus.UNVERIFIED
    assert result_broken.verified is False
    assert "валидатор" in result_broken.error

    def write_output(request):
        cwd = pathlib.Path(request.cwd)
        (cwd / "out.txt").write_text("data\n", encoding="utf-8")

    factory2 = FakeFactory(
        FakeProcess(returncode=1), on_spawn=write_output)
    executor2 = HeadlessExecutor(_config(
        tmp_path / "fail", factory=factory2))
    source2 = _make_source(tmp_path / "fail")
    result2 = executor2.run(RunProjectRequest(
        source_path=str(source2), end_time=5,
        output_paths=("out.txt",), expected_lines=("data",),
        opid="op-run-fail"))
    assert result2.process_status is ProcessStatus.FAILED
    assert result2.effect_status is EffectStatus.PARTIAL
    assert result2.verified is False


def test_lease_validation_error_leaves_no_dangling_intent(tmp_path):
    for index, bad in enumerate((
            {"owner_kind": "bad kind"},
            {"wait_timeout_ms": -1})):
        base = tmp_path / f"lease-{index}"
        base.mkdir()
        source = _make_source(base)

        def on_spawn(request):
            argv = list(request.argv)
            staged_out = argv[argv.index("/saveas") + 1]
            with open(staged_out, "w", encoding="utf-8") as handle:
                handle.write(VALID_XPRT)

        factory = FakeFactory(on_spawn=on_spawn)
        bad_executor = HeadlessExecutor(_config(
            base, factory=factory, **bad))
        with pytest.raises(CliValidationError):
            bad_executor.convert_project(
                str(source), str(base / "out" / "x.xprt"),
                opid="op-lease-bad")
        journal = OperationJournal(str(base / "journal"))
        assert journal.list_opids() == ()
        assert journal.reconciliation_state().blocks_new_writes is False
        assert factory.calls == []
        good_executor = HeadlessExecutor(_config(base, factory=factory))
        result = good_executor.convert_project(
            str(source), str(base / "out" / "x.xprt"),
            opid="op-lease-good")
        assert result.verified is True


def test_run_project_unverified_for_text_and_unknown_format(tmp_path):
    source = _make_source(tmp_path)

    def write_plain(request):
        cwd = pathlib.Path(request.cwd)
        (cwd / "out.txt").write_text("t=0 y=1\nt=10 y=2\n",
                                     encoding="utf-8")
        (cwd / "out.bin").write_bytes(b"fresh but unknown bytes")

    factory = FakeFactory(on_spawn=write_plain)
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    result = executor.run(RunProjectRequest(
        source_path=str(source), end_time=10,
        output_paths=("out.txt",), opid="op-run-text"))
    assert result.process_status is ProcessStatus.COMPLETED
    assert result.effect_status is EffectStatus.UNVERIFIED
    assert result.verified is False
    assert "не проверено" in result.error
    assert result.artifacts == ()

    result_bin = executor.run(RunProjectRequest(
        source_path=str(source), end_time=10,
        output_paths=("out.bin",), opid="op-run-bin"))
    assert result_bin.effect_status is EffectStatus.UNVERIFIED
    assert result_bin.verified is False
    assert "не проверен" in result_bin.error
    assert result_bin.artifacts == ()

    result_bad_lines = executor.run(RunProjectRequest(
        source_path=str(source), end_time=10,
        output_paths=("out.txt",),
        expected_lines=("t=0 y=1", "t=10 y=3"),
        opid="op-run-badlines"))
    assert result_bad_lines.effect_status is EffectStatus.UNVERIFIED
    assert result_bad_lines.verified is False
    assert "не совпадают" in result_bad_lines.error


def test_archive_failure_drops_deleted_workspace_artifacts(tmp_path):
    source = _make_source(tmp_path)
    blocker = tmp_path / "artifacts-blocker"
    blocker.write_bytes(b"file")
    seen = {}

    def on_spawn(request):
        argv = list(request.argv)
        staged_out = argv[argv.index("/saveas") + 1]
        seen["workspace_out"] = staged_out
        with open(staged_out, "wb") as handle:
            handle.write(VALID_PRT)

    factory = FakeFactory(on_spawn=on_spawn)
    executor = HeadlessExecutor(_config(
        tmp_path, factory=factory,
        artifacts_dir=str(blocker)))
    result = executor.run(SaveAsRequest(
        source_path=str(source),
        output_path=str(tmp_path / "out" / "saved.prt"),
        opid="op-archive-fail", publish=False))
    assert result.process_status is ProcessStatus.COMPLETED
    assert result.effect_status is EffectStatus.VERIFIED
    assert result.cleanup_status is CleanupStatus.CONFIRMED
    txn_root = os.path.normcase(os.path.abspath(str(tmp_path / "txn")))
    assert os.path.exists(seen["workspace_out"])
    assert result.artifacts
    for item in result.artifacts:
        assert os.path.exists(item.path)
        item_abs = os.path.normcase(os.path.abspath(item.path))
        if os.path.commonpath([item_abs, txn_root]) == txn_root:
            continue
    assert any("не сохранён" in item for item in result.warnings)
    assert any("сохранена для восстановления" in item
               for item in result.warnings)


def test_save_as_and_convert_prt_binary_publication(tmp_path):
    source = _make_source(tmp_path, "model.xprt", body=VALID_XPRT)
    target = tmp_path / "out" / "saved.prt"

    def on_spawn(request):
        argv = list(request.argv)
        staged_out = argv[argv.index("/saveas") + 1]
        assert staged_out.endswith(".prt")
        with open(staged_out, "wb") as handle:
            handle.write(VALID_PRT)

    factory = FakeFactory(on_spawn=on_spawn)
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    result = executor.run(SaveAsRequest(
        source_path=str(source), output_path=str(target),
        opid="op-prt-saveas", publish=True))
    assert result.effect_status is EffectStatus.VERIFIED
    assert result.publication_status is PublicationStatus.PUBLISHED
    assert result.verified is True
    assert target.read_bytes() == VALID_PRT

    convert_target = tmp_path / "out2" / "converted.prt"
    variant_output = _binary_prt(1, b"payload", declared=135, variant=(1, 0))

    def on_spawn_variant(request):
        argv = list(request.argv)
        staged_out = argv[argv.index("/saveas") + 1]
        with open(staged_out, "wb") as handle:
            handle.write(variant_output)

    factory2 = FakeFactory(on_spawn=on_spawn_variant)
    executor2 = HeadlessExecutor(_config(
        tmp_path / "conv", factory=factory2))
    source2 = _make_source(tmp_path / "conv", "model.prt", body=VALID_PRT)
    result2 = executor2.run(ConvertProjectRequest(
        source_path=str(source2), target_path=str(convert_target),
        opid="op-prt-convert", publish=True))
    assert result2.effect_status is EffectStatus.VERIFIED
    assert result2.publication_status is PublicationStatus.PUBLISHED
    assert result2.verified is True
    assert convert_target.read_bytes() == variant_output


def test_prt_garbage_zlib_not_verified_or_published(tmp_path):
    source = _make_source(tmp_path, "model.xprt", body=VALID_XPRT)
    target = tmp_path / "out" / "saved.prt"
    garbage = zlib.compress(b"garbage bytes, not a project")

    def on_spawn(request):
        argv = list(request.argv)
        staged_out = argv[argv.index("/saveas") + 1]
        with open(staged_out, "wb") as handle:
            handle.write(garbage)

    factory = FakeFactory(on_spawn=on_spawn)
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    result = executor.run(SaveAsRequest(
        source_path=str(source), output_path=str(target),
        opid="op-prt-garbage", publish=True))
    assert result.process_status is ProcessStatus.COMPLETED
    assert result.effect_status is EffectStatus.UNVERIFIED
    assert result.publication_status is PublicationStatus.NOT_PUBLISHED
    assert result.verified is False
    assert "шапк" in result.error
    assert not target.exists()

    convert_target = tmp_path / "out-conv" / "converted.prt"
    factory2 = FakeFactory(on_spawn=on_spawn)
    executor2 = HeadlessExecutor(_config(
        tmp_path / "conv-garbage", factory=factory2))
    source2 = _make_source(
        tmp_path / "conv-garbage", "model.prt", body=VALID_PRT)
    result2 = executor2.run(ConvertProjectRequest(
        source_path=str(source2), target_path=str(convert_target),
        opid="op-prt-conv-garbage", publish=True))
    assert result2.effect_status is EffectStatus.UNVERIFIED
    assert result2.publication_status is PublicationStatus.NOT_PUBLISHED
    assert result2.verified is False
    assert not convert_target.exists()


def test_run_project_expectations_rejected_for_non_text_output(tmp_path):
    source = _make_source(tmp_path)
    factory = FakeFactory()
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    result = executor.run(RunProjectRequest(
        source_path=str(source), end_time=10,
        output_paths=("out.xprt",),
        expected_lines=("x",), opid="op-run-expect-xprt"))
    assert result.verified is False
    assert result.process_status is ProcessStatus.NOT_STARTED
    assert result.effect_status is EffectStatus.FAILED
    assert "текстов" in result.error
    assert factory.calls == []

    result2 = executor.run(RunProjectRequest(
        source_path=str(source), end_time=10,
        output_paths=("out.json",),
        expected_text="{}", opid="op-run-expect-json"))
    assert result2.verified is False
    assert result2.process_status is ProcessStatus.NOT_STARTED
    assert factory.calls == []


def test_process_cleanup_error_keeps_lease_and_blocks_journal(tmp_path):
    source = _make_source(tmp_path)
    target = tmp_path / "out" / "converted.prt"
    backend = FakeBackend()

    def fail_callable(_request):
        raise CleanupError("процесс остался жив")

    executor = HeadlessExecutor(_config(
        tmp_path, run_callable=fail_callable, backend=backend))
    result = executor.run(ConvertProjectRequest(
        source_path=str(source), target_path=str(target),
        opid="op-proc-cleanup", publish=True))

    assert result.process_status is ProcessStatus.UNKNOWN
    assert result.effect_status is EffectStatus.FAILED
    assert result.cleanup_status in (
        CleanupStatus.UNKNOWN, CleanupStatus.INCOMPLETE)
    assert result.verified is False
    assert result.blocks_new_writes is True
    assert backend.releases == [], "аренда профиля не должна отпускаться"
    journal = OperationJournal(str(tmp_path / "journal"))
    record = journal.load_record("op-proc-cleanup")
    assert record is not None
    assert record.cleanup_status in ("unknown", "incomplete")
    assert record.blocks_new_writes is True
    assert journal.reconciliation_state().blocks_new_writes is True
    with pytest.raises(ReconciliationRequiredError):
        executor.convert_project(
            str(source), str(target), opid="op-proc-cleanup-next")


def test_unexpected_exception_after_spawn_keeps_cleanup_unknown(tmp_path):
    source = _make_source(tmp_path)
    target = tmp_path / "out" / "converted.prt"
    backend = FakeBackend()

    def crash_callable(_request):
        exc = RuntimeError("сбой после запуска")
        from simintech_api.headless.errors import cleanup_failure_info
        from simintech_api.headless.process import _mark_cleanup_unknown

        _mark_cleanup_unknown(exc, "очистка не подтверждена")
        assert cleanup_failure_info(exc) is not None
        raise exc

    executor = HeadlessExecutor(_config(
        tmp_path, run_callable=crash_callable, backend=backend))
    with pytest.raises(RuntimeError, match="сбой после запуска"):
        executor.run(ConvertProjectRequest(
            source_path=str(source), target_path=str(target),
            opid="op-unexpected-after-spawn", publish=True))
    assert backend.releases == []
    journal = OperationJournal(str(tmp_path / "journal"))
    record = journal.load_record("op-unexpected-after-spawn")
    assert record is not None
    assert record.cleanup_status in ("unknown", "incomplete")
    assert journal.reconciliation_state().blocks_new_writes is True


def test_run_project_requires_all_declared_outputs(tmp_path):
    source = _make_source(tmp_path)
    executor = HeadlessExecutor(_config(tmp_path, factory=FakeFactory(
        on_spawn=lambda req: (
            pathlib.Path(req.cwd, "a.xprt").write_text(
                VALID_XPRT, encoding="utf-8")))))
    result = executor.run(RunProjectRequest(
        source_path=str(source), end_time=10,
        output_paths=("a.xprt", "b.xprt"), opid="op-run-partial-outputs"))
    assert result.process_status is ProcessStatus.COMPLETED
    assert result.effect_status is EffectStatus.PARTIAL
    assert result.verified is False
    assert "b.xprt" in result.error
    assert result.blocks_new_writes is True

    executor2 = HeadlessExecutor(_config(tmp_path / "all", factory=FakeFactory(
        on_spawn=lambda req: (
            pathlib.Path(req.cwd, "a.xprt").write_text(
                VALID_XPRT, encoding="utf-8"),
            pathlib.Path(req.cwd, "b.xprt").write_text(
                VALID_XPRT, encoding="utf-8")))))
    source2 = _make_source(tmp_path / "all")
    result2 = executor2.run(RunProjectRequest(
        source_path=str(source2), end_time=10,
        output_paths=("a.xprt", "b.xprt"),
        validator=lambda path: True, opid="op-run-all-outputs"))
    assert result2.effect_status is EffectStatus.VERIFIED
    assert result2.verified is True


def test_preflight_refuses_foreign_mmain_process(tmp_path):
    source = _make_source(tmp_path)
    target = tmp_path / "out" / "converted.prt"
    factory = FakeFactory()
    executor = HeadlessExecutor(_config(
        tmp_path, factory=factory,
        process_lister=lambda: (4321,)))
    with pytest.raises(ProfileBusyError) as exc:
        executor.run(ConvertProjectRequest(
            source_path=str(source), target_path=str(target),
            opid="op-foreign-mmain", publish=True))
    assert exc.value.holder_pid == 4321
    assert "чужой процесс не тронут" in str(exc.value)
    assert factory.calls == []
    assert not target.exists()


def test_preflight_unknown_process_scan_raises_ownership_unknown(tmp_path):
    source = _make_source(tmp_path)
    target = tmp_path / "out" / "converted.prt"
    factory = FakeFactory()

    def broken_lister():
        raise RuntimeError("сканер сломан")

    executor = HeadlessExecutor(_config(
        tmp_path, factory=factory, process_lister=broken_lister))
    with pytest.raises(OwnershipUnknownError) as exc:
        executor.run(ConvertProjectRequest(
            source_path=str(source), target_path=str(target),
            opid="op-scan-unknown", publish=True))
    assert "не подтверждено" in str(exc.value)
    assert factory.calls == []


def test_preflight_refuses_diagnostic_cleanup_state(tmp_path):
    source = _make_source(tmp_path)
    target = tmp_path / "out" / "converted.prt"
    state = tmp_path / "state.json"
    state.write_text(
        '{"owner_kind": "cli", "pid": 99991, "opid": "op-old", '
        '"cleanup_status": "unknown", "cleanup_error": "процесс жив"}',
        encoding="utf-8")
    factory = FakeFactory()
    executor = HeadlessExecutor(_config(
        tmp_path, factory=factory, process_lister=lambda: ()))
    with pytest.raises(OwnershipUnknownError):
        executor.run(ConvertProjectRequest(
            source_path=str(source), target_path=str(target),
            opid="op-diag-state", publish=True))
    assert factory.calls == []


def test_executor_propagates_lease_warnings(tmp_path):
    source = _make_source(tmp_path)
    target = tmp_path / "out" / "converted.xprt"

    class AbandonedBackend(FakeBackend):
        def wait(self, handle, timeout_ms):
            self.waits.append((handle, timeout_ms))
            self.holder = handle
            return profile_mod.WAIT_ABANDONED

    backend = AbandonedBackend()

    def on_spawn(request):
        argv = list(request.argv)
        staged_out = argv[argv.index("/saveas") + 1]
        with open(staged_out, "w", encoding="utf-8") as handle:
            handle.write(VALID_XPRT)

    factory = FakeFactory(on_spawn=on_spawn)
    executor = HeadlessExecutor(_config(
        tmp_path, factory=factory, backend=backend))
    result = executor.run(ConvertProjectRequest(
        source_path=str(source), target_path=str(target),
        opid="op-abandoned", publish=True))
    assert result.effect_status is EffectStatus.VERIFIED
    assert any("WAIT_ABANDONED" in item for item in result.warnings)
    record = OperationJournal(str(tmp_path / "journal")).load_record(
        "op-abandoned")
    assert record is not None
    assert any("WAIT_ABANDONED" in item for item in record.warnings)


def test_cleanup_unexpected_exception_keeps_journal_and_status(tmp_path,
                                                               monkeypatch):
    source = _make_source(tmp_path)
    target = tmp_path / "out" / "converted.xprt"

    def on_spawn(request):
        argv = list(request.argv)
        staged_out = argv[argv.index("/saveas") + 1]
        with open(staged_out, "w", encoding="utf-8") as handle:
            handle.write(VALID_XPRT)

    def boom_cleanup(self):
        raise RuntimeError("cleanup exploded")

    monkeypatch.setattr(OperationWorkspace, "cleanup", boom_cleanup)
    factory = FakeFactory(on_spawn=on_spawn)
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    result = executor.run(ConvertProjectRequest(
        source_path=str(source), target_path=str(target),
        opid="op-cleanup-boom", publish=True))
    assert result.publication_status is (
        PublicationStatus.PUBLISHED_CLEANUP_FAILED)
    assert result.cleanup_status in (
        CleanupStatus.INCOMPLETE, CleanupStatus.UNKNOWN)
    assert result.blocks_new_writes is True
    assert result.verified is False
    assert any("RuntimeError" in item for item in result.warnings)
    record = OperationJournal(str(tmp_path / "journal")).load_record(
        "op-cleanup-boom")
    assert record is not None
    assert record.published_with_cleanup_failure is True


def test_workspace_depth_limit_is_cleanup_error(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace_mod, "MAX_TREE_DEPTH", 2)
    ws = OperationWorkspace.create(
        "op-depth",
        policy=WorkspacePolicy(txn_root=str(tmp_path / "txn")))
    nested = ws.root
    for name in ("a", "b", "c"):
        nested = os.path.join(nested, name)
        os.makedirs(nested)
    try:
        with pytest.raises(Exception) as excinfo:
            ws.cleanup()
        assert "глуб" in str(excinfo.value)
    finally:
        shutil.rmtree(ws.root, ignore_errors=True)


# ── вспомогательные API ──────────────────────────────────────────

def test_stage_project_copy_and_cleanup_staged(tmp_path):
    source = _make_source(tmp_path)
    staged = stage_project_copy(
        str(source), opid="op-stage-module",
        policy=WorkspacePolicy(txn_root=str(tmp_path / "txn")),
        token_factory=lambda: "abcdef0123456789")
    assert staged.isolated is True
    assert os.path.isfile(staged.project_path)
    assert staged.project_path != str(source)
    cleanup_staged(staged)
    assert not os.path.exists(staged.root)
    assert source.is_file()

    executor = HeadlessExecutor(_config(tmp_path))
    staged2 = executor.stage_project_copy(str(source), opid="op-stage-method")
    assert os.path.isfile(staged2.project_path)
    executor.cleanup_staged(staged2)
    assert not os.path.exists(staged2.root)


def test_generate_opid_and_default_artifacts_dir(tmp_path, monkeypatch):
    opid1 = generate_opid("conv", clock=lambda: 1_700_000_000.0,
                          nonce="aaaa")
    opid2 = generate_opid("conv", clock=lambda: 1_700_000_000.0,
                          nonce="bbbb")
    assert opid1 != opid2
    assert opid1.startswith("conv-")
    assert all(ch.isalnum() or ch in "_-" for ch in opid1)
    with pytest.raises(Exception):
        generate_opid("bad prefix")
    env = {"LOCALAPPDATA": str(tmp_path / "Local")}
    assert default_artifacts_dir(env) == str(
        tmp_path / "Local" / "simintech-mcp" / "artifacts")
    env["SIMINTECH_ARTIFACTS_DIR"] = str(tmp_path / "custom")
    assert default_artifacts_dir(env) == str(tmp_path / "custom")
    monkeypatch.delenv("SIMINTECH_ARTIFACTS_DIR", raising=False)


def test_export_signal_db_request_placeholder(tmp_path):
    source = _make_source(tmp_path)
    target = tmp_path / "out" / "signals.xml"

    def on_spawn(request):
        _write_macro_results(request)

    factory = FakeFactory(on_spawn=on_spawn)
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    result = executor.run(ExportSignalDbRequest(
        source_path=str(source), output_path=str(target),
        opid="op-export-db", publish=True))
    assert result.effect_status is EffectStatus.VERIFIED
    assert result.publication_status is PublicationStatus.PUBLISHED
    assert result.verified is True
    assert target.is_file()


def test_package_exports_and_protocol_version():
    import simintech_api.headless as headless

    assert headless.HEADLESS_PROTOCOL_VERSION == "simintech-headless/1"
    for name in (
            "Fingerprint", "WorkspacePolicy", "OperationWorkspace",
            "StagedTree", "publish_file", "publish_directory",
            "OperationJournal", "OperationIntent", "JournalRecord",
            "ReconciliationState", "MacroSpec", "TypedMacroRequest",
            "MacroToken", "build_typed_macro", "verify_artifact",
            "verify_macro_marker", "verify_result_file", "HeadlessExecutor",
            "HeadlessConfig", "ExecutionLimits", "ConvertProjectRequest",
            "SaveAsRequest", "RunMacroRequest", "RunProjectRequest",
            "stage_project_copy", "cleanup_staged", "generate_opid",
            "default_artifacts_dir"):
        assert hasattr(headless, name), name


def test_new_headless_modules_do_not_import_subprocess_directly():
    root = (pathlib.Path(__file__).resolve().parents[2] / "simintech_api"
            / "headless")
    for name in ("workspace.py", "journal.py", "macros.py", "verify.py",
                 "executor.py", "__init__.py"):
        source = (root / name).read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(
                    alias.name != "subprocess"
                    and not alias.name.startswith("subprocess.")
                    for alias in node.names), name
            elif isinstance(node, ast.ImportFrom):
                assert (node.module or "") != "subprocess", name


def test_publication_rejects_swap_between_verification_and_publish(
        tmp_path, monkeypatch):
    from simintech_api.headless import executor as executor_mod

    source = _make_source(tmp_path, "model.xprt", body=VALID_XPRT)
    target = tmp_path / "out" / "converted.xprt"

    def on_spawn(request):
        argv = list(request.argv)
        staged_out = argv[argv.index("/saveas") + 1]
        with open(staged_out, "w", encoding="utf-8") as handle:
            handle.write(VALID_XPRT)

    real_publish = executor_mod.publish_file

    def swapping_publish(source_path, target_path, **kwargs):
        pathlib.Path(source_path).write_text("broken", encoding="utf-8")
        return real_publish(source_path, target_path, **kwargs)

    monkeypatch.setattr(executor_mod, "publish_file", swapping_publish)
    factory = FakeFactory(on_spawn=on_spawn)
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    result = executor.run(ConvertProjectRequest(
        source_path=str(source), target_path=str(target),
        opid="op-swap-publish", publish=True))
    assert result.publication_status is PublicationStatus.FAILED
    assert result.verified is False
    assert not target.exists()


def test_request_id_idempotency_replays_and_rejects_conflict(tmp_path):
    source = _make_source(tmp_path, "model.xprt", body=VALID_XPRT)
    target = tmp_path / "out" / "converted.xprt"
    calls = []

    def on_spawn(request):
        calls.append(request)
        argv = list(request.argv)
        staged_out = argv[argv.index("/saveas") + 1]
        with open(staged_out, "w", encoding="utf-8") as handle:
            handle.write(VALID_XPRT)

    factory = FakeFactory(on_spawn=on_spawn)
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    first = executor.run(ConvertProjectRequest(
        source_path=str(source), target_path=str(target),
        request_id="req-idem", opid="op-idem-1", publish=True))
    assert first.verified is True
    assert len(calls) == 1
    second = executor.run(ConvertProjectRequest(
        source_path=str(source), target_path=str(target),
        request_id="req-idem", opid="op-idem-2", publish=True))
    assert len(calls) == 1
    assert second.opid == "op-idem-1"
    assert any("повтор request_id" in item for item in second.warnings)
    with pytest.raises(CliValidationError, match="request_id"):
        executor.run(ConvertProjectRequest(
            source_path=str(source),
            target_path=str(tmp_path / "out" / "other.xprt"),
            request_id="req-idem", opid="op-idem-3", publish=True))
    assert len(calls) == 1


def test_audit_unverifiable_project_refuses_before_spawn(tmp_path):
    source = tmp_path / "src" / "broken.xprt"
    source.parent.mkdir(parents=True)
    source.write_text("<Header><project>", encoding="utf-8")
    target = tmp_path / "out" / "converted.xprt"
    factory = FakeFactory()
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    result = executor.run(ConvertProjectRequest(
        source_path=str(source), target_path=str(target),
        opid="op-audit-broken", publish=True))
    assert factory.calls == []
    assert result.process_status is ProcessStatus.NOT_STARTED
    assert result.verified is False
    assert "проверить не удалось" in result.error


def test_run_project_json_early_stop_not_verified(tmp_path):
    source = _make_source(tmp_path, "model.xprt", body=VALID_XPRT)

    def early_stop(request):
        cwd = pathlib.Path(request.cwd)
        (cwd / "out.json").write_text(
            json.dumps({"t": 0, "error": "stopped"}), encoding="utf-8")

    factory = FakeFactory(on_spawn=early_stop)
    executor = HeadlessExecutor(_config(tmp_path, factory=factory))
    result = executor.run(RunProjectRequest(
        source_path=str(source), end_time=10,
        output_paths=("out.json",), opid="op-run-json-early"))
    assert result.verified is False
    assert result.effect_status is EffectStatus.UNVERIFIED

    result_false = executor.run(RunProjectRequest(
        source_path=str(source), end_time=10,
        output_paths=("out.json",),
        validator=lambda path: False, opid="op-run-json-false"))
    assert result_false.verified is False
    assert "валидатор" in result_false.error
