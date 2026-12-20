"""Headless-аргументы: поиск mmain, валидация, кодировки, коды и argv."""

import ntpath
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

import pytest  # noqa: E402

from simintech_api.headless import args, commands, errors  # noqa: E402


# ─── Иерархия ошибок ──────────────────────────────────────────────

def test_error_hierarchy_is_compatible_with_cli_names():
    assert issubclass(errors.HeadlessError, Exception)
    assert issubclass(errors.CliError, errors.HeadlessError)
    assert issubclass(errors.CliValidationError, errors.CliError)
    assert issubclass(errors.CliValidationError, ValueError)
    assert issubclass(errors.MmainNotFoundError, errors.CliError)
    assert issubclass(errors.MmainNotFoundError, FileNotFoundError)
    assert issubclass(errors.CliTimeoutError, errors.CliError)
    assert issubclass(errors.CliTimeoutError, TimeoutError)
    assert issubclass(errors.CliArtifactError, errors.CliError)
    assert issubclass(errors.ProfileBusyError, errors.HeadlessError)
    assert issubclass(errors.OwnershipUnknownError, errors.HeadlessError)
    assert issubclass(errors.CleanupError, errors.HeadlessError)
    assert issubclass(errors.JournalError, errors.HeadlessError)
    assert issubclass(errors.ReconciliationRequiredError, errors.HeadlessError)


def test_timeout_error_keeps_process_details():
    error = errors.CliTimeoutError(
        "тайм-аут", stdout="out", stderr="err", command=["mmain", "/exit"])
    assert error.stdout == "out"
    assert error.stderr == "err"
    assert error.command == ("mmain", "/exit")


def test_profile_busy_error_keeps_holder_details():
    error = errors.ProfileBusyError(
        holder_pid=4242,
        holder_kind="com",
        holder_opid="op-1",
        mutex_name="Local\\sitECRT-com-session",
        details={"cleanup_status": "unknown"},
    )
    assert error.holder_pid == 4242
    assert error.holder_kind == "com"
    assert error.holder_opid == "op-1"
    assert "4242" in str(error)
    assert "com" in str(error)
    assert error.details["cleanup_status"] == "unknown"


# ─── Поиск mmain.exe ──────────────────────────────────────────────

def _touch(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"fake")
    return path


def test_find_mmain_explicit_file_and_directory(tmp_path):
    mmain = _touch(tmp_path / "mmain.exe")
    assert args.find_mmain(str(mmain)) == str(mmain)
    assert args.find_mmain(str(tmp_path)) == str(mmain)


def test_find_mmain_explicit_directory_finds_bin_subdir(tmp_path):
    root = tmp_path / "install"
    mmain = _touch(root / "bin" / "mmain.exe")
    assert args.find_mmain(str(root)) == str(mmain)


def test_find_mmain_missing_explicit_raises(tmp_path):
    with pytest.raises(errors.MmainNotFoundError):
        args.find_mmain(str(tmp_path / "missing.exe"))


def test_find_mmain_env_order_and_install_root(tmp_path):
    direct = _touch(tmp_path / "direct" / "mmain.exe")
    path_root = tmp_path / "install"
    path_mmain = _touch(path_root / "bin" / "mmain.exe")
    home_root = tmp_path / "home"
    home_mmain = _touch(home_root / "mmain.exe")

    env = {
        "SIMINTECH_MMAIN": str(direct),
        "SIMINTECH_PATH": str(path_root),
        "SIMINTECH": str(home_root),
    }
    assert args.find_mmain(env=env) == os.path.abspath(str(direct))

    env.pop("SIMINTECH_MMAIN")
    assert args.find_mmain(env=env) == os.path.abspath(str(path_mmain))

    env.pop("SIMINTECH_PATH")
    assert args.find_mmain(env=env) == os.path.abspath(str(home_mmain))


def test_find_mmain_uses_injectable_exists_and_isdir():
    root = "C:\\Vendor\\SimInTech64"
    candidate = "C:\\Vendor\\SimInTech64\\bin\\mmain.exe"
    found = args.find_mmain(
        explicit=root,
        env={},
        exists=lambda path: path == candidate,
        isdir=lambda path: path == root,
    )
    assert found == ntpath.abspath(candidate)


def test_find_mmain_default_candidates_and_platform():
    expected = ntpath.abspath(r"C:\SimInTech64\bin\mmain.exe")
    found = args.find_mmain(
        env={},
        platform="win32",
        exists=lambda path: path == r"C:\SimInTech64\bin\mmain.exe",
    )
    assert found == expected
    assert args._default_mmain_candidates("win32") == [
        r"C:\SimInTech64\bin\mmain.exe"
    ]
    assert args._default_mmain_candidates("linux") == [
        "/mnt/c/SimInTech64/bin/mmain.exe"
    ]
    with pytest.raises(errors.MmainNotFoundError):
        args.find_mmain(env={}, exists=lambda path: False, candidate_paths=[])


def test_find_mmain_default_wsl_candidate():
    candidate = "/mnt/c/SimInTech64/bin/mmain.exe"
    found = args.find_mmain(
        env={},
        platform="linux",
        exists=lambda path: path == candidate,
    )
    assert found == os.path.abspath(candidate)


# ─── Валидация аргументов ─────────────────────────────────────────

@pytest.mark.parametrize("bad", [
    "two words", "quote\"name", "single'quote", "line\nbreak",
    "tab\there", "control\x01char", "back`tick", "", "del\x7fchar",
])
def test_validate_arg_rejects_unsafe_values(bad):
    with pytest.raises(args.CliValidationError):
        args.validate_arg(bad, "path")


def test_validate_arg_option_like_rejects_options_but_allows_numbers():
    with pytest.raises(args.CliValidationError):
        args.validate_arg("/close", "value", option_like=True)
    with pytest.raises(args.CliValidationError):
        args.validate_arg("-exit", "value", option_like=True)
    assert args.validate_arg("-2.5", "value", option_like=True) == "-2.5"
    assert args.validate_arg("-10", "value", option_like=True) == "-10"
    assert args.validate_arg("/tmp/model.prt", "path") == "/tmp/model.prt"


def test_validate_path_arg_allows_spaces_and_cyrillic():
    path = "C:\\Мои проекты\\Модель 1.prt"
    assert args.validate_path_arg(path) == path
    for bad in ("", "quote\"path", "single'path", "line\nbreak", "ctrl\x01"):
        with pytest.raises(args.CliValidationError):
            args.validate_path_arg(bad, "project_path")


def test_validate_name_is_strict_and_ascii():
    assert args.validate_name("endtime") == "endtime"
    assert args.validate_name("project_1.prt") == "project_1.prt"
    for bad in ("", "a b", "имя", "../x", "/etc/passwd", "a-b;c"):
        with pytest.raises(args.CliValidationError):
            args.validate_name(bad)


def test_validate_opid():
    assert args.validate_opid("a1b2-c3_d4") == "a1b2-c3_d4"
    for bad in ("", "a b", "имя", "../x", "x" * 65, 123, None):
        with pytest.raises(args.CliValidationError):
            args.validate_opid(bad)


def test_validate_positive_number_and_format_number():
    assert args.validate_positive_number(10) == 10.0
    assert args.validate_positive_number("2.5") == 2.5
    for bad in (0, -1, "abc", True, float("nan"), float("inf"), None):
        with pytest.raises(args.CliValidationError):
            args.validate_positive_number(bad, "timeout")
    assert args.format_number(10.0) == "10"
    assert args.format_number(2.5) == "2.5"
    assert args.format_number(0.125) == "0.125"


# ─── Декодирование и коды выхода ──────────────────────────────────

def test_decode_output_windows_encodings():
    text = "Модель: ошибка 1"
    assert args.decode_output(text.encode("cp1251")) == text
    assert args.decode_output(text.encode("cp866")) == text
    assert args.decode_output(text.encode("utf-8")) == text
    assert args.decode_output(b"") == ""
    assert args.decode_output(None) == ""
    assert args.decode_output("готово") == "готово"
    assert isinstance(args.decode_output(b"\xff\xfe\xfd\x00"), str)


def test_classify_exit_codes_and_ntstatus():
    ok = args.classify_exit_code(0)
    assert ok.ok and not ok.crash and ok.is_success
    access = args.classify_exit_code(0xC0000005)
    assert access.crash and not access.ok
    assert access.name == "access_violation"
    assert "0xC0000005" in str(access)
    signed = args.classify_exit_code(-1073741819)
    assert signed.name == "access_violation"
    assert signed.code == 0xC0000005
    callback = args.classify_exit_code(0xC000041D)
    assert callback.crash and callback.is_crash
    assert not args.classify_exit_code(1).ok
    assert not args.classify_exit_code(1).crash
    unknown_status = args.classify_exit_code(0xC0009999)
    assert unknown_status.crash and unknown_status.name == "ntstatus_c0009999"
    normal = args.classify_exit_code(7)
    assert normal.name == "exit_7" and not normal.crash


# ─── Сборка argv: только раздельные элементы ──────────────────────

MMAIN = "C:\\SimInTech64\\bin\\mmain.exe"
PROJECT = "C:\\Models\\Модель 1.prt"
MACRO = "C:\\Artifacts\\macro.txt"
OUTPUT = "C:\\Out\\Модель 1.xprt"
RESTART = "C:\\Out\\model.rst"
OUTDIR = "C:\\Out\\gen"


def test_builders_return_separate_argv_elements():
    assert commands.build_macro_command(MMAIN, MACRO) == [
        MMAIN, "/silentmode", "/macros", MACRO]
    assert commands.build_save_as_command(MMAIN, PROJECT, OUTPUT) == [
        MMAIN, "/silentmode", PROJECT, "/saveas", OUTPUT,
        "/close", "/exit"]
    assert commands.build_run_project_command(MMAIN, PROJECT, 10.0) == [
        MMAIN, "/silentmode", PROJECT, "/setparameter", "endtime", "10",
        "/start", "/run", "/exitonstop"]
    assert commands.build_run_project_command(MMAIN, PROJECT) == [
        MMAIN, "/silentmode", PROJECT, "/start", "/run", "/exitonstop"]
    assert commands.build_run_step_command(MMAIN, PROJECT) == [
        MMAIN, "/silentmode", PROJECT, "/start", "/runstep", "/exitonstop"]
    assert commands.build_open_project_command(MMAIN, PROJECT) == [
        MMAIN, "/silentmode", PROJECT]
    assert commands.build_save_restart_command(
        MMAIN, PROJECT, RESTART) == [
        MMAIN, "/silentmode", PROJECT, "/saverestart", RESTART,
        "/close", "/exit"]
    assert commands.build_load_restart_command(
        MMAIN, PROJECT, RESTART) == [
        MMAIN, "/silentmode", PROJECT, "/loadrestart", RESTART,
        "/close", "/exit"]
    assert commands.build_generate_code_command(
        MMAIN, PROJECT, OUTDIR) == [
        MMAIN, "/silentmode", PROJECT, "/cgsetoutdir", OUTDIR,
        "/gencode", "/close", "/exit"]
    assert commands.build_generate_code_command(MMAIN, PROJECT) == [
        MMAIN, "/silentmode", PROJECT, "/gencode", "/close", "/exit"]


def test_builders_never_glue_option_and_value_into_one_element():
    commands_list = [
        commands.build_macro_command(MMAIN, MACRO),
        commands.build_save_as_command(MMAIN, PROJECT, OUTPUT),
        commands.build_run_project_command(MMAIN, PROJECT, 2.5),
        commands.build_run_step_command(MMAIN, PROJECT),
        commands.build_open_project_command(MMAIN, PROJECT),
        commands.build_save_restart_command(MMAIN, PROJECT, RESTART),
        commands.build_load_restart_command(MMAIN, PROJECT, RESTART),
        commands.build_generate_code_command(MMAIN, PROJECT, OUTDIR),
        commands.build_pack_macro_command(MMAIN, "C:\\Pack\\model.pak", MACRO),
        commands.build_project_macro_command(
            MMAIN, MACRO, project_path=PROJECT),
    ]
    glued_markers = (
        "/saveas ", "/setparameter ", "/macros ", "/cgsetoutdir ",
        "/saverestart ", "/loadrestart ", "/packmacros ", "/projmacros ",
    )
    for argv in commands_list:
        assert all(isinstance(item, str) and item for item in argv)
        for item in argv:
            for marker in glued_markers:
                assert not item.startswith(marker), (argv, item)


def test_builders_validate_paths_and_numbers():
    with pytest.raises(args.CliValidationError):
        commands.build_macro_command(MMAIN, 'bad"path')
    with pytest.raises(args.CliValidationError):
        commands.build_save_as_command(MMAIN, PROJECT, "out\n.xprt")
    with pytest.raises(args.CliValidationError):
        commands.build_run_project_command(MMAIN, PROJECT, -1)
    with pytest.raises(args.CliValidationError):
        commands.build_generate_code_command(MMAIN, PROJECT, "bad\tdir")


def test_packmacros_and_projmacros_are_marked_unverified():
    pack = commands.build_pack_macro_command(
        MMAIN, "C:\\Pack\\model.pak", MACRO)
    assert pack == [
        MMAIN, "/silentmode", "C:\\Pack\\model.pak",
        "/packmacros", MACRO, "/close", "/exit"]
    assert commands.PACKMACROS_STATUS == "candidate_unverified"
    assert "не подтверждена" in commands.PACKMACROS_WARNING

    project_macro = commands.build_project_macro_command(MMAIN, MACRO)
    assert project_macro == [
        MMAIN, "/silentmode", "/projmacros", MACRO, "/close", "/exit"]
    with_project = commands.build_project_macro_command(
        MMAIN, MACRO, project_path=PROJECT)
    assert with_project == [
        MMAIN, "/silentmode", PROJECT, "/projmacros", MACRO,
        "/close", "/exit"]
    assert "не подтверждена" in commands.PROJMACROS_WARNING


def test_validate_macro_text_limits_and_nul():
    assert commands.validate_macro_text("initialization\nend;") == (
        "initialization\nend;")
    with pytest.raises(args.CliValidationError):
        commands.validate_macro_text("bad\x00text")
    with pytest.raises(args.CliValidationError):
        commands.validate_macro_text("x" * 100, max_bytes=10)
    with pytest.raises(args.CliValidationError):
        commands.validate_macro_text(123)  # type: ignore[arg-type]
