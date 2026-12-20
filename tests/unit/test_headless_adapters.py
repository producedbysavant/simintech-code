"""Общие проверки адаптеров CLIAdapter и headless-исполнителя, примеров."""

import ast
import hashlib
import io
import json
import os
import signal
import subprocess
import sys
import time
import zlib
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

import pytest  # noqa: E402

from simintech_api import cli_runner  # noqa: E402
from simintech_api.cli_runner import (  # noqa: E402
    DEFAULT_MMAIN_PATH,
    CLIAdapter,
    CLIResult,
)
from simintech_api.headless import (  # noqa: E402
    CleanupStatus,
    EffectStatus,
    ExecutionLimits,
    HeadlessConfig,
    HeadlessExecutor,
    OperationJournal,
    ProcessOutcome,
    ProcessStatus,
    RunProjectRequest,
    WorkspacePolicy,
    build_macro_command,
    build_run_project_command,
)
from simintech_api.headless import profile as profile_mod  # noqa: E402
from simintech_api.headless.commands import (  # noqa: E402
    build_save_as_command,
)


class FakeBackend:
    def __init__(self):
        self.is_supported = True
        self.holder = None
        self.next_handle = 100
        self.created = []
        self.releases = []

    def supported(self):
        return self.is_supported

    def create(self, name):
        handle = self.next_handle
        self.next_handle += 1
        self.created.append((name, handle))
        return handle

    def wait(self, handle, timeout_ms):
        if self.holder is not None:
            return profile_mod.WAIT_TIMEOUT
        self.holder = handle
        return profile_mod.WAIT_OBJECT_0

    def release(self, handle):
        self.releases.append(handle)
        if self.holder == handle:
            self.holder = None
        return True

    def close(self, handle):
        return None


class FakeProcess:
    def __init__(self, returncode=0, stdout=b"", stderr=b"", pid=4242):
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

    def spawn(self, request, *, suspended):
        self.calls.append(request)
        if self.on_spawn is not None:
            self.on_spawn(request)
        return self.process


@pytest.fixture(autouse=True)
def _reset_profile(monkeypatch):
    monkeypatch.setattr(profile_mod, "_process_owner", None)
    yield
    monkeypatch.setattr(profile_mod, "_process_owner", None)


def _config(tmp_path, factory=None, *, run_callable=None, mmain_path=None,
            backend=None):
    policy = WorkspacePolicy(txn_root=str(tmp_path / "txn"))
    limits = ExecutionLimits(
        timeout_s=5.0, terminate_grace_s=0.05, poll_interval_s=0.001,
        artifact_read_timeout_s=0.2, artifact_poll_interval_s=0.001)
    return HeadlessConfig(
        mmain_path=(
            mmain_path if mmain_path is not None
            else str(tmp_path / "mmain.exe")),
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
        clock=time.monotonic,
        sleep=time.sleep,
        wall_clock=time.time,
    )


def _binary_prt() -> bytes:
    header = bytearray(135)
    header[0:4] = (135).to_bytes(4, "little")
    header[6:8] = b"\x01\x01"
    header[8] = 1
    return zlib.compress(
        bytes(header) + b"<Header><project><page/></project></Header>", 9)


def _make_source(tmp_path, name="model.prt"):
    src = tmp_path / "src"
    src.mkdir(parents=True, exist_ok=True)
    path = src / name
    path.write_bytes(_binary_prt())
    return path


def _typed_macro_writer(request, *, lines=None):
    """Сымитировать типизированный write_file / db_export по манифесту."""
    argv = list(request.argv)
    macro_path = argv[argv.index("/macros") + 1]
    workspace_root = os.path.dirname(macro_path)
    meta_dir = os.path.join(workspace_root, "meta")
    inputs_path = os.path.join(meta_dir, "inputs.json")
    manifest_bytes = Path(inputs_path).read_bytes()
    manifest = json.loads(manifest_bytes.decode("utf-8"))
    out_dir = os.path.join(workspace_root, "out")
    os.makedirs(out_dir, exist_ok=True)
    output_path = os.path.join(out_dir, manifest["output"])
    if "expected_lines" in manifest:
        data = "\n".join(lines if lines is not None
                         else manifest["expected_lines"]) + "\n"
    else:
        data = "<database><category/></database>"
    Path(output_path).write_text(data, encoding="utf-8")
    marker_sha = hashlib.sha256(manifest_bytes).hexdigest()
    Path(meta_dir, "marker.txt").write_text(
        f"TOKEN={manifest['token']}\n"
        f"OPID={manifest['opid']}\n"
        "STATUS=ok\n"
        f"PROJECT={manifest['project']}\n"
        f"OUTPUT={manifest['output']}\n"
        f"MANIFEST={inputs_path}\n"
        f"SHA256={marker_sha}\n"
        f"INPUTS_SHA256={marker_sha}\n"
        "END_MARKER\n",
        encoding="utf-8")


# ─── Публичная поверхность адаптера ───────────────────────────────

def test_cli_adapter_public_names_and_fields_live():
    assert CLIAdapter is not None
    assert CLIResult is not None
    assert isinstance(DEFAULT_MMAIN_PATH, Path)
    for name in (
        "build_cmd", "is_available", "run_sync", "open_and_run",
        "open_project", "run_project", "run_step", "save_as",
        "set_parameter", "save_restart", "load_restart", "generate_code",
        "project_macro", "run_macro_file", "run_macro",
        "run_macro_via_starter", "run_with_wine",
    ):
        assert hasattr(CLIAdapter, name), name
    result = CLIResult(success=True, message="ok")
    assert result.data is None
    assert result.result.verified is False
    assert result.opid == ""
    assert result.artifacts == ()
    assert result.warnings == ()


def test_cli_runner_has_no_direct_subprocess_imports():
    source = Path(cli_runner.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(alias.name != "subprocess"
                       for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert (node.module or "") != "subprocess"
    assert "subprocess.Popen" not in source
    assert "subprocess.run" not in source


# ─── Одинаковые argv, статусы и поля результата ───────────────────

def test_adapter_argv_equals_headless_builders(tmp_path):
    mmain = str(tmp_path / "mmain.exe")
    macro = str(tmp_path / "macro.txt")

    cases = [
        ("save_as", lambda cli: cli.save_as("model.prt", "out.xprt"),
         build_save_as_command(mmain, "model.prt", "out.xprt")),
        ("run_project", lambda cli: cli.run_project("model.prt"),
         build_run_project_command(mmain, "model.prt")),
        ("run_macro_file", lambda cli: cli.run_macro_file(macro),
         build_macro_command(mmain, macro)),
    ]
    for name, call, expected in cases:
        factory = FakeFactory()
        adapter = CLIAdapter(
            config=_config(tmp_path / name, factory, mmain_path=mmain))
        call(adapter)
        assert list(factory.calls[0].argv) == expected, name


def test_adapter_result_mirrors_operation_result_fields(tmp_path):
    factory = FakeFactory(FakeProcess(returncode=0, stdout=b"ok"))
    config = _config(tmp_path, factory)
    cli = CLIAdapter(config=config)

    result = cli.save_as("model.prt", "out.xprt")

    assert result.opid == result.result.opid
    assert result.artifacts == result.result.artifacts
    assert result.warnings == result.result.warnings
    assert result.result.process_status is ProcessStatus.COMPLETED
    assert result.result.effect_status is EffectStatus.UNVERIFIED
    assert result.success is True
    assert result.verified is False


def test_adapter_save_as_verifies_fresh_artifact(tmp_path):
    out = tmp_path / "out.xprt"

    def on_spawn(_request):
        out.write_text(
            "<Header><project><page/></project></Header>", encoding="utf-8")

    factory = FakeFactory(on_spawn=on_spawn)
    cli = CLIAdapter(config=_config(tmp_path, factory))

    result = cli.save_as("model.prt", str(out))

    assert result.success is True
    assert result.result.effect_status is EffectStatus.VERIFIED
    assert result.verified is True
    assert len(result.artifacts) == 1
    artifact = result.artifacts[0]
    assert artifact.path == str(out)
    assert artifact.role == "save_as_output"
    assert artifact.fresh is True
    assert artifact.size > 0
    assert result.artifacts == result.result.artifacts


def test_adapter_save_as_without_fresh_artifact_stays_unverified(tmp_path):
    out = tmp_path / "out.xprt"
    factory = FakeFactory()
    cli = CLIAdapter(config=_config(tmp_path, factory))

    result = cli.save_as("model.prt", str(out))

    assert result.success is True
    assert result.result.effect_status is EffectStatus.UNVERIFIED
    assert result.verified is False
    assert result.artifacts == ()
    assert any("артефакт не подтверждён" in item
               for item in result.warnings)


def test_adapter_and_executor_share_crash_status(tmp_path):
    source = _make_source(tmp_path)
    config = _config(tmp_path, FakeFactory(
        FakeProcess(returncode=0xC0000005)))
    cli = CLIAdapter(config=config)

    adapter_result = cli.run_sync(str(source), timeout=5)

    factory2 = FakeFactory(FakeProcess(returncode=0xC0000005))
    executor = HeadlessExecutor(_config(tmp_path / "exec", factory2))
    executor_result = executor.run(RunProjectRequest(
        source_path=str(source), opid="op-crash"))

    assert adapter_result.result.process_status is ProcessStatus.CRASHED
    assert executor_result.process_status is ProcessStatus.CRASHED
    assert adapter_result.result.exit_info is not None
    assert adapter_result.result.exit_info.name == "access_violation"
    assert executor_result.exit_info is not None
    assert executor_result.exit_info.name == "access_violation"
    assert adapter_result.verified is False
    assert executor_result.verified is False


def test_adapter_runs_through_headless_journal_and_lease(tmp_path):
    backend = FakeBackend()
    factory = FakeFactory(FakeProcess(returncode=0))
    config = _config(tmp_path, factory, backend=backend)
    cli = CLIAdapter(config=config)

    result = cli.open_and_run("model.prt")

    assert factory.calls
    assert factory.calls[0].argv == (
        config.mmain_path, "/silentmode", "model.prt",
        "/start", "/run", "/exitonstop")
    record = OperationJournal(str(tmp_path / "journal")).load_record(
        result.opid)
    assert record is not None
    assert record.verified is False
    assert backend.created
    assert backend.releases


def test_adapter_with_cancel_token_reports_cancelled(tmp_path):
    import threading

    cancel = threading.Event()

    def on_spawn(_request):
        cancel.set()

    process = FakeProcess(returncode=None)
    factory = FakeFactory(process, on_spawn=on_spawn)
    cli = CLIAdapter(
        config=_config(tmp_path, factory), cancel=cancel)

    result = cli.run_sync("/exit", timeout=5)

    assert result.success is False
    assert result.result.process_status is ProcessStatus.CANCELLED
    assert result.verified is False
    assert process.closed is True


# ─── Примеры: фейковая фабрика процессов вместо реального запуска ─

def _block_subprocess(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("прямой запуск процесса запрещён в тесте")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(subprocess, "run", forbidden)


def _example_module(name):
    return __import__(f"examples.{name}", fromlist=[name])


def test_example_run_macro_uses_factory_log_and_manifest(
        tmp_path, monkeypatch):
    _block_subprocess(monkeypatch)
    module = _example_module("run_macro")
    macro = tmp_path / "macro.txt"
    macro.write_text("initialization\nend;\n", encoding="utf-8")
    log = tmp_path / "run.log"
    manifest = tmp_path / "run.manifest.json"
    process = FakeProcess(returncode=0, stdout=b"line one\nline two\n")
    factory = FakeFactory(process)
    config = _config(tmp_path, factory)

    code = module.main(
        [str(macro), "--log", str(log), "--manifest", str(manifest),
         "--timeout", "5"],
        config=config,
    )

    assert code == 0
    assert log.read_text(encoding="utf-8") == "line one\nline two\n"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    assert data["verified"] is False
    assert data["cleanup_status"] == "confirmed"
    assert data["method"] == "run_macro"
    assert factory.calls[0].argv == (
        config.mmain_path, "/silentmode", "/macros", str(macro.resolve()))
    assert process.closed is True


def test_example_run_macro_cancel_returns_130(tmp_path, monkeypatch):
    module = _example_module("run_macro")
    macro = tmp_path / "macro.txt"
    macro.write_text("initialization\nend;\n", encoding="utf-8")
    manifest = tmp_path / "run.manifest.json"
    handlers = {}

    def fake_signal(signum, handler):
        handlers[signum] = handler
        return None

    monkeypatch.setattr(module.signal, "signal", fake_signal)

    def on_spawn(_request):
        handler = handlers.get(signal.SIGINT)
        if handler is not None:
            handler(signal.SIGINT, None)

    process = FakeProcess(returncode=None)
    factory = FakeFactory(process, on_spawn=on_spawn)
    config = _config(tmp_path, factory)

    code = module.main(
        [str(macro), "--manifest", str(manifest), "--timeout", "5"],
        config=config,
    )

    assert code == 130
    data = json.loads(manifest.read_text(encoding="utf-8"))
    assert data["process_status"] == "cancelled"
    assert data["verified"] is False
    assert process.closed is True


def test_example_run_pak_uses_factory_and_canonical_argv(
        tmp_path, monkeypatch):
    _block_subprocess(monkeypatch)
    module = _example_module("run_pak")
    pak = tmp_path / "model.pak"
    pak.write_text("[Files]\n", encoding="utf-8")
    log = tmp_path / "pak.log"
    manifest = tmp_path / "pak.manifest.json"
    process = FakeProcess(returncode=0, stdout=b"done\n")
    factory = FakeFactory(process)
    config = _config(tmp_path, factory)

    code = module.main(
        [str(pak), "--log", str(log), "--manifest", str(manifest),
         "--timeout", "5"],
        config=config,
    )

    assert code == 0
    assert log.read_text(encoding="utf-8") == "done\n"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    assert data["method"] == "run_project"
    assert data["verified"] is False
    assert factory.calls[0].argv == tuple(
        build_run_project_command(config.mmain_path, str(pak.resolve())))
    assert process.closed is True


def test_example_run_to_file_headless_typed_macro_verifies_lines(
        tmp_path, monkeypatch):
    _block_subprocess(monkeypatch)
    module = _example_module("run_to_file")
    source = _make_source(tmp_path, "template.prt")
    original = source.read_bytes()
    output = tmp_path / "out" / "result.txt"
    manifest = tmp_path / "result.manifest.json"
    seen = {}

    def on_spawn(request):
        argv = list(request.argv)
        macro_path = argv[argv.index("/macros") + 1]
        seen["macro_path"] = macro_path
        seen["macro_text"] = Path(macro_path).read_bytes().decode(
            "cp1251", errors="replace")
        _typed_macro_writer(request)

    factory = FakeFactory(on_spawn=on_spawn)
    config = _config(tmp_path, factory)

    code = module.main(
        ["--template", str(source), "--output", str(output),
         "--timeout", "5", "--manifest", str(manifest)],
        config=config,
    )

    assert code == 0
    assert source.read_bytes() == original
    expected = module.expected_lines(1.0, 0.2, 6.0)
    assert tuple(output.read_text(encoding="utf-8").splitlines()) == expected
    assert len(expected) == 6
    data = json.loads(manifest.read_text(encoding="utf-8"))
    assert data["verified"] is True
    assert data["method"] == "run_macro"
    assert data["effect_status"] == "verified"
    assert data["publication_status"] == "published"
    argv = list(factory.calls[0].argv)
    assert argv == [config.mmain_path, "/silentmode", "/macros",
                    seen["macro_path"]]
    assert str(source) not in seen["macro_text"]
    assert seen["macro_path"].endswith("macro.txt")


def test_example_run_to_file_rejects_wrong_lines(tmp_path, monkeypatch):
    _block_subprocess(monkeypatch)
    module = _example_module("run_to_file")
    source = _make_source(tmp_path, "template.prt")
    output = tmp_path / "out" / "result.txt"
    factory = FakeFactory(on_spawn=lambda req: _typed_macro_writer(
        req, lines=("не та строка",)))
    config = _config(tmp_path, factory)

    code = module.main(
        ["--template", str(source), "--output", str(output),
         "--timeout", "5"],
        config=config,
    )

    assert code == 1
    assert not output.exists()


@pytest.mark.parametrize(
    "module_name, filename",
    [("run_macro", "macro.txt"), ("run_pak", "model.pak")],
)
def test_examples_restore_signal_handler_on_adapter_error(
        tmp_path, monkeypatch, module_name, filename):
    module = _example_module(module_name)
    target_file = tmp_path / filename
    target_file.write_text("[Files]\n", encoding="utf-8")
    previous_handler = object()
    installed = []

    def fake_getsignal(signum):
        return previous_handler

    def fake_signal(signum, handler):
        installed.append((signum, handler))
        return previous_handler

    monkeypatch.setattr(module.signal, "getsignal", fake_getsignal)
    monkeypatch.setattr(module.signal, "signal", fake_signal)

    class FailingAdapter:
        def __init__(self, *args, **kwargs):
            raise FileNotFoundError("mmain.exe не найден")

    monkeypatch.setattr(module, "CLIAdapter", FailingAdapter)

    code = module.main([str(target_file)])

    assert code == 2
    assert len(installed) == 2
    assert installed[-1] == (signal.SIGINT, previous_handler)


def test_examples_have_no_direct_subprocess_or_implicit_com():
    for name in ("run_macro", "run_pak", "run_to_file"):
        module = _example_module(name)
        source = Path(module.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name != "subprocess"
                           for alias in node.names), name
            elif isinstance(node, ast.ImportFrom):
                assert (node.module or "") != "subprocess", name
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Attribute):
                    assert node.func.attr not in (
                        "Popen", "kill", "terminate"), name
        if name == "run_to_file":
            top_imports = []
            for node in tree.body:
                if isinstance(node, ast.ImportFrom):
                    top_imports.extend(alias.name for alias in node.names)
            assert "COMClient" not in top_imports
            assert "Project" not in top_imports


def test_example_run_to_file_headless_does_not_import_com(
        tmp_path, monkeypatch):
    module = _example_module("run_to_file")
    source = _make_source(tmp_path, "template.prt")
    output = tmp_path / "out" / "result.txt"
    factory = FakeFactory(on_spawn=_typed_macro_writer)
    config = _config(tmp_path, factory)
    before = "simintech_api.core.com_client" in sys.modules

    code = module.main(
        ["--template", str(source), "--output", str(output),
         "--timeout", "5"],
        config=config,
    )

    assert code == 0
    if not before:
        assert "simintech_api.core.com_client" not in sys.modules


def test_example_run_to_file_refuses_template_as_output(
        tmp_path, monkeypatch):
    _block_subprocess(monkeypatch)
    module = _example_module("run_to_file")
    source = _make_source(tmp_path, "template.prt")
    original = source.read_bytes()
    factory = FakeFactory()
    config = _config(tmp_path, factory)

    code = module.main(
        ["--template", str(source), "--output", str(source),
         "--timeout", "5"],
        config=config,
    )

    assert code == 1
    assert source.read_bytes() == original
    assert factory.calls == []


def test_example_run_to_file_keeps_existing_output_on_failed_proof(
        tmp_path, monkeypatch):
    _block_subprocess(monkeypatch)
    module = _example_module("run_to_file")
    source = _make_source(tmp_path, "template.prt")
    output = tmp_path / "out" / "result.txt"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("прежний результат\n", encoding="utf-8")
    factory = FakeFactory(
        on_spawn=lambda req: _typed_macro_writer(req, lines=("ЧУЖАЯ",)))
    config = _config(tmp_path, factory)

    code = module.main(
        ["--template", str(source), "--output", str(output),
         "--timeout", "5"],
        config=config,
    )

    assert code == 1
    assert output.read_text(encoding="utf-8") == "прежний результат\n"


@pytest.mark.parametrize(
    "module_name, filename",
    [("run_macro", "macro.txt"), ("run_pak", "model.pak")],
)
def test_examples_return_nonzero_when_cleanup_unconfirmed(
        tmp_path, capsys, module_name, filename):
    module = _example_module(module_name)
    target = tmp_path / filename
    target.write_text(
        "initialization\nend;\n" if module_name == "run_macro" else "[Files]\n",
        encoding="utf-8")

    def unconfirmed(_request):
        return ProcessOutcome(
            returncode=0, cleanup_status=CleanupStatus.UNKNOWN,
            cleanup_error="очистка не подтверждена")

    config = _config(tmp_path, run_callable=unconfirmed)
    code = module.main([str(target), "--timeout", "5"], config=config)

    captured = capsys.readouterr()
    assert code == 1
    assert "очистка не подтверждена" in captured.err.lower() or (
        "очистк" in captured.err.lower())
    assert "очистк" in captured.err.lower()


def test_adapter_save_as_refuses_preexisting_future_target(tmp_path):
    out = tmp_path / "out.xprt"
    out.write_text("broken", encoding="utf-8")
    future = time.time_ns() + 3600 * 1_000_000_000
    os.utime(out, ns=(future, future))
    factory = FakeFactory()
    cli = CLIAdapter(config=_config(tmp_path, factory))

    result = cli.save_as("model.prt", str(out))

    assert factory.calls == []
    assert result.success is False
    assert result.result.process_status is ProcessStatus.NOT_STARTED
    assert result.verified is False
    assert out.read_text(encoding="utf-8") == "broken"


def test_adapter_save_as_overwrite_does_not_trust_future_mtime(tmp_path):
    out = tmp_path / "out.xprt"
    out.write_text("broken", encoding="utf-8")
    future = time.time_ns() + 3600 * 1_000_000_000
    os.utime(out, ns=(future, future))
    factory = FakeFactory()
    config = _config(tmp_path, factory)
    from dataclasses import replace

    cli = CLIAdapter(config=replace(config, overwrite=True))
    result = cli.save_as("model.prt", str(out))

    assert result.verified is False
    assert result.result.effect_status is EffectStatus.UNVERIFIED
    assert out.read_text(encoding="utf-8") == "broken"


def test_example_run_to_file_refuses_manifest_equal_to_template(
        tmp_path, monkeypatch):
    _block_subprocess(monkeypatch)
    module = _example_module("run_to_file")
    source = _make_source(tmp_path, "template.prt")
    before = source.read_bytes()
    factory = FakeFactory()
    code = module.main(
        ["--template", str(source), "--manifest", str(source),
         "--output", str(tmp_path / "out" / "result.txt")],
        config=_config(tmp_path, factory),
    )
    assert code == 1
    assert source.read_bytes() == before
    assert factory.calls == []


def test_example_run_macro_refuses_log_equal_to_macro(tmp_path, capsys):
    module = _example_module("run_macro")
    macro = tmp_path / "macro.txt"
    original = "initialization\nend;\n"
    macro.write_text(original, encoding="utf-8")
    code = module.main(
        [str(macro), "--log", str(macro)],
        config=_config(tmp_path, run_callable=lambda request: None),
    )
    assert code == 2
    assert macro.read_text(encoding="utf-8") == original
    assert "отклонены" in capsys.readouterr().err
