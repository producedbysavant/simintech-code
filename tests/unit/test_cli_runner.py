"""Тесты CLI-фасада над mmain.exe (без запуска SimInTech)."""

import ast
import io
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

import pytest  # noqa: E402

from simintech_api import cli_runner  # noqa: E402
from simintech_api.cli_runner import (  # noqa: E402
    MSTARTER_COMPAT_WARNING,
    CLIAdapter,
    CLIResult,
)
from simintech_api.headless import (  # noqa: E402
    CleanupStatus,
    EffectStatus,
    ExecutionLimits,
    HeadlessConfig,
    OperationJournal,
    ProcessOutcome,
    ProcessStatus,
    PublicationStatus,
    WorkspacePolicy,
    build_generate_code_command,
    build_load_restart_command,
    build_macro_command,
    build_open_project_command,
    build_project_macro_command,
    build_run_project_command,
    build_run_step_command,
    build_save_as_command,
    build_save_restart_command,
)
from simintech_api.headless import profile as profile_mod  # noqa: E402
from simintech_api.headless.errors import CleanupError  # noqa: E402


class FakeBackend:
    def __init__(self):
        self.is_supported = True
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
        self.closed.append(handle)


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


def _adapter(tmp_path, factory=None, *, run_callable=None, mmain_path=None,
             backend=None, silent=True):
    config = _config(
        tmp_path, factory, run_callable=run_callable,
        mmain_path=mmain_path, backend=backend)
    return CLIAdapter(config=config, silent=silent)


@pytest.fixture()
def no_mmain(monkeypatch, tmp_path):
    """Сделать так, чтобы mmain.exe не нашёлся нигде."""
    monkeypatch.delenv("SIMINTECH_MMAIN", raising=False)
    monkeypatch.delenv("SIMINTECH_PATH", raising=False)
    monkeypatch.delenv("SIMINTECH", raising=False)
    monkeypatch.setattr(cli_runner, "DEFAULT_MMAIN_PATH",
                        tmp_path / "нет" / "mmain.exe")
    return tmp_path / "нет" / "mmain.exe"


# ─── Декодирование и поиск установки ──────────────────────────────

def test_decode_handles_cp1251():
    """Вывод mmain.exe приходит в cp1251 - русский текст читается."""
    raw = "Ошибка расчёта".encode("cp1251")

    assert CLIAdapter._decode(raw) == "Ошибка расчёта"


def test_decode_falls_back_to_utf8():
    assert CLIAdapter._decode("OK".encode("utf-8")) == "OK"


def test_decode_survives_broken_bytes():
    """Битый вывод не должен ронять разбор."""
    assert isinstance(CLIAdapter._decode(b"\xff\xfe\xfd\x00"), str)


def test_build_cmd_adds_silentmode():
    cli = CLIAdapter(mmain_path=__file__)

    cmd = cli.build_cmd("/start", "/run")

    assert cmd[0] == str(Path(__file__).absolute())
    assert cmd[1] == "/silentmode"
    assert cmd[2:] == ["/start", "/run"]


def test_build_cmd_without_silentmode():
    cli = CLIAdapter(mmain_path=__file__, silent=False)

    assert cli.build_cmd("/exit") == [str(Path(__file__).absolute()), "/exit"]


def test_build_cmd_rejects_glued_option_and_value():
    cli = CLIAdapter(mmain_path=__file__)

    with pytest.raises(ValueError, match="раздельными"):
        cli.build_cmd("/saveas out.xprt")
    with pytest.raises(ValueError, match="раздельными"):
        cli.build_cmd("/macros macro.txt")


def test_resolve_mmain_path_accepts_directory(tmp_path):
    """Если передан каталог - ищется mmain.exe внутри."""
    (tmp_path / "mmain.exe").write_bytes(b"")

    cli = CLIAdapter(mmain_path=str(tmp_path))

    assert cli.mmain_path.endswith("mmain.exe")


def test_resolve_mmain_path_uses_env(monkeypatch, tmp_path):
    """Переменная SIMINTECH_PATH имеет приоритет над путём по умолчанию."""
    (tmp_path / "mmain.exe").write_bytes(b"")
    monkeypatch.setenv("SIMINTECH_PATH", str(tmp_path))

    cli = CLIAdapter()

    assert cli.mmain_path.endswith("mmain.exe")


def test_resolve_mmain_path_raises_when_missing(no_mmain):
    with pytest.raises(FileNotFoundError, match="mmain.exe не найден"):
        CLIAdapter()


def test_run_sync_reports_missing_binary(tmp_path):
    """Несуществующий бинарник - результат с success=False, не исключение."""
    cli = _adapter(tmp_path, mmain_path=str(tmp_path / "нет" / "mmain.exe"))

    result = cli.run_sync("/exit", timeout=5)

    assert isinstance(result, CLIResult)
    assert result.success is False
    assert "не найден" in result.message
    assert result.result.process_status is ProcessStatus.NOT_STARTED
    assert result.result.effect_status is EffectStatus.FAILED
    assert result.verified is False


def test_missing_binary_uses_journal_and_lease(tmp_path):
    backend = FakeBackend()
    cli = _adapter(
        tmp_path, backend=backend,
        mmain_path=str(tmp_path / "нет" / "mmain.exe"))

    result = cli.run_sync("/exit", timeout=5)

    assert result.opid
    record = OperationJournal(str(tmp_path / "journal")).load_record(
        result.opid)
    assert record is not None
    assert record.verified is False
    assert backend.created
    assert backend.releases


# ─── Переходная семантика CLIResult ───────────────────────────────

def test_cli_result_new_fields_have_honest_defaults():
    result = CLIResult(success=True)

    assert result.opid == ""
    assert result.artifacts == ()
    assert result.warnings == ()
    assert result.result.effect_status is EffectStatus.UNVERIFIED
    assert result.result.verified is False
    assert result.verified is False


def test_run_sync_rc0_without_artifact_is_not_verified(tmp_path):
    backend = FakeBackend()
    factory = FakeFactory(FakeProcess(
        returncode=0, stdout="готово".encode("cp1251"), stderr=b"warn"))
    cli = _adapter(tmp_path, factory=factory, backend=backend)

    result = cli.run_sync("/exit", timeout=5)

    assert result.success is True
    assert result.message == "Команда выполнена успешно"
    assert result.data == {"stdout": "готово", "stderr": "warn"}
    assert result.result.process_status is ProcessStatus.COMPLETED
    assert result.result.effect_status is EffectStatus.UNVERIFIED
    assert result.result.publication_status is PublicationStatus.NOT_REQUESTED
    assert result.result.cleanup_status is CleanupStatus.CONFIRMED
    assert result.verified is False
    assert result.opid == result.result.opid
    assert result.opid
    assert factory.calls[0].argv == (
        str(tmp_path / "mmain.exe"), "/silentmode", "/exit")
    record = OperationJournal(str(tmp_path / "journal")).load_record(
        result.opid)
    assert record is not None
    assert record.verified is False
    assert backend.created and backend.releases


def test_run_sync_nonzero_code_is_failure_with_stdout_preserved(tmp_path):
    factory = FakeFactory(FakeProcess(
        returncode=7, stdout=b"out", stderr=b"err"))
    cli = _adapter(tmp_path, factory=factory)

    result = cli.run_sync("/exit", timeout=5)

    assert result.success is False
    assert "кодом 7" in result.message
    assert result.data == {"stdout": "out", "stderr": "err"}
    assert result.result.process_status is ProcessStatus.FAILED
    assert result.result.effect_status is EffectStatus.FAILED
    assert result.verified is False


def test_run_sync_timeout_is_reported(tmp_path):
    def timed_out(_request):
        return ProcessOutcome(
            returncode=None, timed_out=True,
            cleanup_status=CleanupStatus.CONFIRMED,
            warnings=("тайм-аут",))

    cli = _adapter(tmp_path, run_callable=timed_out)

    result = cli.run_sync("/exit", timeout=3)

    assert result.success is False
    assert "Тайм-аут (3с)" in result.message
    assert result.result.process_status is ProcessStatus.TIMED_OUT
    assert result.result.effect_status is EffectStatus.UNVERIFIED
    assert result.verified is False


def test_run_sync_respects_reconciliation_block(tmp_path):
    journal = OperationJournal(str(tmp_path / "journal"))
    from simintech_api.headless import OperationIntent

    journal.begin(OperationIntent(
        opid="op-pending", method="run_sync", context="run_sync"))
    factory = FakeFactory()
    cli = _adapter(tmp_path, factory=factory)

    result = cli.run_sync("/exit", timeout=5)

    assert result.success is False
    assert factory.calls == []
    assert "сверк" in result.message


# ─── Защита от подстановки лишних опций ───────────────────────────

def _cli(tmp_path):
    return _adapter(tmp_path)


def test_set_parameter_rejects_whitespace_in_value(tmp_path):
    """Пробел в значении породил бы лишние опции mmain.exe.

    Опции передаются раздельными элементами, но mmain.exe разбирает
    командную строку сам - пробел внутри значения всё ещё недопустим.
    """
    with pytest.raises(ValueError, match="пробел"):
        _cli(tmp_path).set_parameter("model.prt", "Kp", "1.5 /close /exit")


def test_set_parameter_rejects_option_like_param(tmp_path):
    with pytest.raises(ValueError):
        _cli(tmp_path).set_parameter("model.prt", "/exit", "1")


def test_set_parameter_rejects_option_like_value(tmp_path):
    with pytest.raises(ValueError):
        _cli(tmp_path).set_parameter("model.prt", "Kp", "/exit")


def test_set_parameter_rejects_non_numeric_option_like(tmp_path):
    for value in ("-exit", "/exit", "--force", "/close"):
        with pytest.raises(ValueError):
            _cli(tmp_path).set_parameter("model.prt", "Kp", value)


def test_param_name_rejects_option_like(tmp_path):
    for param in ("/exit", "-exit", "/close"):
        with pytest.raises(ValueError):
            _cli(tmp_path).set_parameter("model.prt", param, "5")


def test_set_parameter_rejects_control_characters(tmp_path):
    with pytest.raises(ValueError):
        _cli(tmp_path).set_parameter("model.prt", "Kp", "1\n/exit")


@pytest.mark.parametrize("value", ["-1.5", "-3", "-0.5", "-1,5", "-1e-3"])
def test_set_parameter_allows_negative_numbers(tmp_path, value):
    """Уставка бывает отрицательной: '-1.5' - значение, а не опция."""
    factory = FakeFactory()
    cli = _adapter(tmp_path, factory=factory)

    cli.set_parameter("model.prt", "Kp", value)

    assert factory.calls[0].argv == (
        str(tmp_path / "mmain.exe"), "/silentmode", "model.prt",
        "/setparameter", "Kp", value, "/close", "/exit")


def test_paths_with_spaces_are_single_separate_arguments(tmp_path):
    """Пробел в пути более не разделитель: элементы argv раздельные."""
    factory = FakeFactory()
    cli = _adapter(tmp_path, factory=factory)

    cli.save_as("Мои проекты/Модель 1.prt", "Мои выходы/out 1.xprt")

    assert factory.calls[0].argv == (
        str(tmp_path / "mmain.exe"), "/silentmode",
        "Мои проекты/Модель 1.prt", "/saveas", "Мои выходы/out 1.xprt",
        "/close", "/exit")


def test_save_as_rejects_quotes_and_control_in_path(tmp_path):
    with pytest.raises(ValueError):
        _cli(tmp_path).save_as("model.prt", 'out"x.xprt')
    with pytest.raises(ValueError):
        _cli(tmp_path).save_as("model.prt", "out\n.xprt")


def test_restart_rejects_quotes_in_path(tmp_path):
    with pytest.raises(ValueError):
        _cli(tmp_path).save_restart("model.prt", 'rst"x.rst')
    with pytest.raises(ValueError):
        _cli(tmp_path).load_restart("model.prt", "rst\n.rst")


def test_run_macro_file_rejects_quotes_in_path(tmp_path):
    with pytest.raises(ValueError):
        _cli(tmp_path).run_macro_file('/tmp/macro"x.txt /exit')


def test_project_macro_rejects_quotes_in_path(tmp_path):
    with pytest.raises(ValueError):
        _cli(tmp_path).project_macro('/tmp/macro"x.txt')


# ─── Сравнение argv фасада с headless.commands ────────────────────

def test_builders_table_matches_headless_commands(tmp_path):
    mmain = str(tmp_path / "mmain.exe")
    project = "model.prt"
    output = "out.xprt"
    restart = "model.rst"
    outdir = "gen"
    macro = str(tmp_path / "macro.txt")
    table = [
        ("open_project", lambda cli: cli.open_project(project),
         build_open_project_command(mmain, project)),
        ("open_and_run", lambda cli: cli.open_and_run(project),
         build_run_project_command(mmain, project)),
        ("run_project", lambda cli: cli.run_project(project),
         build_run_project_command(mmain, project)),
        ("run_step", lambda cli: cli.run_step(project),
         build_run_step_command(mmain, project)),
        ("save_as", lambda cli: cli.save_as(project, output),
         build_save_as_command(mmain, project, output)),
        ("save_restart", lambda cli: cli.save_restart(project, restart),
         build_save_restart_command(mmain, project, restart)),
        ("load_restart", lambda cli: cli.load_restart(project, restart),
         build_load_restart_command(mmain, project, restart)),
        ("generate_code", lambda cli: cli.generate_code(project, outdir),
         build_generate_code_command(mmain, project, outdir)),
        ("generate_code_no_outdir",
         lambda cli: cli.generate_code(project),
         build_generate_code_command(mmain, project)),
        ("run_macro_file", lambda cli: cli.run_macro_file(macro),
         build_macro_command(mmain, str(Path(macro).absolute()))),
        ("project_macro", lambda cli: cli.project_macro(macro),
         build_project_macro_command(
             mmain, str(Path(macro).absolute()))),
    ]
    for name, call, expected in table:
        factory = FakeFactory()
        cli = _adapter(tmp_path, factory=factory)
        call(cli)
        assert list(factory.calls[0].argv) == expected, name


def test_set_parameter_argv_is_separate_elements(tmp_path):
    factory = FakeFactory()
    cli = _adapter(tmp_path, factory=factory)

    cli.set_parameter("model.prt", "endtime", "10")

    assert list(factory.calls[0].argv) == [
        str(tmp_path / "mmain.exe"), "/silentmode", "model.prt",
        "/setparameter", "endtime", "10", "/close", "/exit"]


def test_all_builder_argv_never_glue_option_and_value(tmp_path):
    mmain = str(tmp_path / "mmain.exe")
    argv_list = [
        build_open_project_command(mmain, "model.prt"),
        build_run_project_command(mmain, "model.prt", 10.0),
        build_run_step_command(mmain, "model.prt"),
        build_save_as_command(mmain, "model.prt", "out.xprt"),
        build_save_restart_command(mmain, "model.prt", "model.rst"),
        build_load_restart_command(mmain, "model.prt", "model.rst"),
        build_generate_code_command(mmain, "model.prt", "gen"),
        build_macro_command(mmain, str(tmp_path / "macro.txt")),
    ]
    glued = (
        "/saveas ", "/setparameter ", "/macros ", "/cgsetoutdir ",
        "/saverestart ", "/loadrestart ", "/projmacros ", "/packmacros ",
    )
    for argv in argv_list:
        for item in argv:
            assert not item.startswith(glued), (argv, item)


def test_generate_code_waits_longer_than_usual(tmp_path):
    """Тайм-аут по умолчанию для кодогенерации больше обычного."""
    factory = FakeFactory()
    cli = _adapter(tmp_path, factory=factory)

    cli.generate_code("model.prt")

    assert factory.calls[0].timeout_s > 300


# ─── Запуск макроса через mstarter (форма вендора, #13) ───────────

def _starter_adapter(tmp_path, **kwargs):
    (tmp_path / "mmain.exe").write_bytes(b"")
    (tmp_path / "mstarter.exe").write_bytes(b"")
    return _adapter(tmp_path, **kwargs)


def test_run_macro_via_starter_builds_vendor_command(tmp_path):
    """Форма вендора - `mstarter.exe macros "<файл>"`, без `/silentmode`.

    Режим оставлен явным совместимым: mstarter не даёт владения и не
    доказывает эффект, поэтому результат несёт предупреждение и unverified.
    """
    factory = FakeFactory(FakeProcess(returncode=0))
    cli = _starter_adapter(tmp_path, factory=factory)
    macro = str(tmp_path / "probe.txt")

    result = cli.run_macro_via_starter(macro)

    assert result.success is True
    assert list(factory.calls[0].argv) == [
        str(tmp_path / "mstarter.exe"), "macros",
        str(Path(macro).absolute())]
    assert "/silentmode" not in factory.calls[0].argv
    assert MSTARTER_COMPAT_WARNING in result.warnings
    assert result.result.effect_status is EffectStatus.UNVERIFIED
    assert result.verified is False


def test_run_macro_via_starter_reports_missing_starter(tmp_path):
    """Без mstarter.exe рядом с mmain.exe - отказ, а не исключение."""
    (tmp_path / "mmain.exe").write_bytes(b"")
    cli = _adapter(tmp_path)

    result = cli.run_macro_via_starter(str(tmp_path / "probe.txt"))

    assert result.success is False
    assert "mstarter.exe не найден" in result.message
    assert MSTARTER_COMPAT_WARNING in result.warnings


def test_run_macro_via_starter_reports_timeout(tmp_path):
    """Зависший mstarter не должен вешать адаптер."""

    def timed_out(_request):
        return ProcessOutcome(
            returncode=None, timed_out=True,
            cleanup_status=CleanupStatus.CONFIRMED)

    cli = _starter_adapter(tmp_path, run_callable=timed_out)

    result = cli.run_macro_via_starter(str(tmp_path / "probe.txt"),
                                       timeout=3)

    assert result.success is False
    assert "Тайм-аут" in result.message
    assert result.result.process_status is ProcessStatus.TIMED_OUT


def test_run_macro_via_starter_rejects_quotes_in_path(tmp_path):
    """Кавычка в пути породила бы лишние аргументы командной строки."""
    cli = _starter_adapter(tmp_path)

    with pytest.raises(ValueError):
        cli.run_macro_via_starter('/tmp/macro"x.txt /exit')


# ─── project_macro: статус unverified и предупреждение ────────────

def test_project_macro_keeps_warning_and_unverified_status(tmp_path):
    factory = FakeFactory()
    cli = _adapter(tmp_path, factory=factory)
    macro = str(tmp_path / "macro.txt")

    result = cli.project_macro(macro)

    assert result.success is True
    assert result.result.effect_status is EffectStatus.UNVERIFIED
    assert result.verified is False
    assert result.warnings
    assert any("projmacros" in item for item in result.warnings)
    assert list(factory.calls[0].argv)[2:4] == [
        "/projmacros", str(Path(macro).absolute())]


# ─── run_macro: временный файл кодируется и удаляется ─────────────

def test_run_macro_writes_encoded_file_and_cleans_it(tmp_path):
    seen = {}

    def on_spawn(request):
        macro_path = request.argv[request.argv.index("/macros") + 1]
        seen["path"] = macro_path
        seen["bytes"] = Path(macro_path).read_bytes()

    factory = FakeFactory(on_spawn=on_spawn)
    cli = _adapter(tmp_path, factory=factory)

    result = cli.run_macro("initialization\n  x = 1;\nend;\n")

    assert result.success is True
    assert b"initialization" in seen["bytes"]
    assert not Path(seen["path"]).exists()


# ─── Wine ─────────────────────────────────────────────────────────

def test_run_with_wine_builds_command_and_uses_headless(tmp_path):
    factory = FakeFactory(FakeProcess(returncode=0, stdout=b"ok"))
    cli = _adapter(tmp_path, factory=factory)

    result = cli.run_with_wine("/exit")

    assert result.success is True
    assert list(factory.calls[0].argv) == [
        "wine", str(tmp_path / "mmain.exe"), "/silentmode", "/exit"]
    assert factory.calls[0].env["WINEDLLOVERRIDES"] == (
        "winemenubuilder.exe=d")


def test_run_with_wine_reports_missing_wine(tmp_path, monkeypatch):
    monkeypatch.setattr(cli_runner.shutil, "which", lambda name: None)
    cli = _adapter(tmp_path)

    result = cli.run_with_wine("/exit")

    assert result.success is False
    assert "Wine не найден" in result.message


# ─── Адаптер не запускает subprocess сам ──────────────────────────

def test_adapter_process_cleanup_error_keeps_lease_and_blocks_journal(tmp_path):
    backend = FakeBackend()

    def fail(_request):
        raise CleanupError("процесс остался жив")

    cli = _adapter(tmp_path, run_callable=fail, backend=backend)
    result = cli.run_sync("/exit", timeout=5)

    assert result.success is False
    assert result.result.cleanup_status in (
        CleanupStatus.UNKNOWN, CleanupStatus.INCOMPLETE)
    assert result.result.blocks_new_writes is True
    assert backend.releases == []
    journal = OperationJournal(str(tmp_path / "journal"))
    record = journal.load_record(result.opid)
    assert record is not None
    assert record.cleanup_status in ("unknown", "incomplete")
    assert journal.reconciliation_state().blocks_new_writes is True


def test_adapter_preflight_refuses_foreign_mmain(tmp_path):
    factory = FakeFactory()
    config = _config(tmp_path, factory)
    from dataclasses import replace

    config = replace(config, process_lister=lambda: (5555,))
    cli = CLIAdapter(config=config)
    result = cli.run_sync("/exit", timeout=5)

    assert result.success is False
    assert "занят" in result.result.error
    assert factory.calls == []
    assert result.result.verified is False


def test_cli_runner_has_no_direct_subprocess_usage():
    source = Path(cli_runner.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(alias.name != "subprocess"
                       for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert (node.module or "") != "subprocess"
        elif isinstance(node, ast.Attribute):
            assert node.attr not in ("Popen",)
    assert "subprocess.run" not in source
    assert "subprocess.Popen" not in source
