"""Типизированные макросы: токен, проверка значений, кодировка и маркер."""

import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

import pytest  # noqa: E402

from simintech_api.headless.args import MAX_MACRO_BYTES  # noqa: E402
from simintech_api.headless.errors import CliValidationError  # noqa: E402
from simintech_api.headless.macros import (  # noqa: E402
    MacroToken,
    TypedMacroRequest,
    build_typed_macro,
    encode_macro_text,
    validate_macro_identifier,
    validate_macro_number,
    validate_macro_string,
)


def _paths(tmp_path):
    root = tmp_path / "work"
    root.mkdir(exist_ok=True)
    project = root / "model.prt"
    project.write_bytes(b"x")
    return (
        root, str(project), str(root / "out.xml"),
        str(root / "marker.txt"), str(root / "inputs.json"))


def _request(tmp_path, kind="db_export", **kwargs):
    root, project, output, marker, manifest = _paths(tmp_path)
    if kind == "write_file":
        output = str(root / "result.txt")
    data = dict(
        kind=kind,
        project_path=project,
        output_path=output,
        marker_path=marker,
        manifest_path=manifest,
        opid="op-macro-1",
        allowed_roots=(str(root),),
    )
    data.update(kwargs)
    return TypedMacroRequest(**data)


def test_macro_token_generate_and_validation():
    first = MacroToken.generate("op-1")
    second = MacroToken.generate("op-1")
    assert first.token != second.token
    assert first.opid == "op-1"
    assert first.value == first.token
    with pytest.raises(CliValidationError):
        MacroToken(token="short")
    with pytest.raises(CliValidationError):
        MacroToken(token="bad token with spaces")


def test_macro_value_validation_helpers():
    assert validate_macro_identifier("value_1") == "value_1"
    with pytest.raises(CliValidationError):
        validate_macro_identifier("1bad")
    with pytest.raises(CliValidationError):
        validate_macro_identifier("имя")
    assert validate_macro_number(5) == "5"
    assert validate_macro_number("2.5") == "2.5"
    with pytest.raises(CliValidationError):
        validate_macro_number(float("nan"))
    with pytest.raises(CliValidationError):
        validate_macro_number(True)
    with pytest.raises(CliValidationError):
        validate_macro_number("abc")
    assert validate_macro_string("строка с \"кавычкой\"") == (
        "строка с \"кавычкой\"")
    with pytest.raises(CliValidationError):
        validate_macro_string("line\nbreak")
    with pytest.raises(CliValidationError):
        validate_macro_string("tab\x00nul")
    with pytest.raises(CliValidationError):
        validate_macro_string("x" * 10, max_chars=5)


def test_encode_cp1251_fallback_utf8_without_bom():
    text = "initialization\nwritelnutf8(f, \"Привет\");\nend;\n"
    data, encoding = encode_macro_text(text)
    assert encoding == "cp1251"
    assert not data.startswith(b"\xef\xbb\xbf")
    assert data.decode("cp1251").startswith("initialization")

    data2, encoding2 = encode_macro_text("метка \U0001f642\n")
    assert encoding2 == "utf-8"
    assert not data2.startswith(b"\xef\xbb\xbf")
    assert data2.decode("utf-8").endswith("\U0001f642\n")


def test_encode_rejects_bom_nul_empty_and_limit_after_encoding():
    with pytest.raises(CliValidationError):
        encode_macro_text("\ufeffinitialization\nend;\n")
    with pytest.raises(CliValidationError):
        encode_macro_text("a\x00b")
    with pytest.raises(CliValidationError):
        encode_macro_text("")
    text = "\U0001f642" * 10
    with pytest.raises(CliValidationError):
        encode_macro_text(text, max_bytes=39)
    data, _ = encode_macro_text(text, max_bytes=40)
    assert len(data) == 40


def test_build_db_export_prt_macro_order_and_marker(tmp_path):
    root, project, output, marker, manifest = _paths(tmp_path)
    request = TypedMacroRequest(
        kind="db_export",
        project_path=project,
        output_path=output,
        marker_path=marker,
        manifest_path=manifest,
        opid="op-prt",
        allowed_roots=(str(root),),
    )
    built = build_typed_macro(request)
    text = built.text
    assert built.kind == "db_export"
    assert built.encoding in ("cp1251", "utf-8")
    assert built.data == built.text.encode(built.encoding)
    assert not built.data.startswith(b"\xef\xbb\xbf")
    assert 'openproject("' in text
    assert normalized(project) in text
    assert 'initproject(hl_prj, 0);' in text
    assert f'dbexporttoxml(hl_prj, "{normalized(output)}");' in text
    assert f'hl_manifest = "{normalized(manifest)}";' in text
    assert 'writelnutf8(hl_fid, "MANIFEST=" + hl_manifest);' in text
    assert 'closeproject(hl_prj, 0);' in text
    assert built.token.token in text
    assert "op-prt" in text
    assert f"SHA256={built.inputs_manifest_sha256}" in text
    assert "STATUS=" in text
    assert "END_MARKER" in text
    assert text.rstrip().endswith("end;")
    marker_fid = text.index("hl_fid = createfile(")
    assert marker_fid > text.index("dbexporttoxml(")
    assert text.index("closeproject(") < marker_fid
    assert text.index("freeobject(hl_fid);") > marker_fid
    assert "END_MARKER" in text[marker_fid:]
    assert text.index("closeapp;") > text.index("freeobject(hl_fid);")
    manifest_data = json.loads(built.manifest_bytes.decode("utf-8"))
    assert manifest_data["kind"] == "db_export"
    assert manifest_data["token"] == built.token.token
    assert manifest_data["project"] == "model.prt"
    assert manifest_data["output"] == "out.xml"
    assert built.expected_sha256 == built.inputs_manifest_sha256
    built.write_inputs_manifest()
    built.write_macro(str(root / "macro.txt"))
    assert (root / "inputs.json").read_bytes() == built.manifest_bytes
    assert (root / "macro.txt").read_bytes() == built.data


def normalized(path):
    return path.replace("\\", "/")


def test_build_db_export_pak_requires_member_index(tmp_path):
    root, _, output, marker, manifest = _paths(tmp_path)
    pak = root / "pack.pak"
    pak.write_bytes(b"[Form]\n[Common]\n[Files]\nCount=0\n")
    base = dict(
        kind="db_export",
        project_path=str(pak),
        output_path=output,
        marker_path=marker,
        manifest_path=manifest,
        allowed_roots=(str(root),),
    )
    with pytest.raises(CliValidationError):
        build_typed_macro(TypedMacroRequest(**base))
    with pytest.raises(CliValidationError):
        build_typed_macro(TypedMacroRequest(
            pack_member_index=True, **base))
    with pytest.raises(CliValidationError):
        build_typed_macro(TypedMacroRequest(
            pack_member_index=-1, **base))
    built = build_typed_macro(TypedMacroRequest(
        pack_member_index=2, opid="op-pak", **base))
    assert 'openpack("' in built.text
    assert "getpackprojectid(hl_pack, 2)" in built.text
    assert "if hl_pack <> 0 then begin" in built.text
    assert "closepack(hl_pack, 0);" in built.text
    assert "dbexporttoxml(hl_prj," in built.text
    assert "closeproject(hl_prj, 0);" in built.text


def test_build_db_export_rejects_wrong_suffix_and_index_on_prt(tmp_path):
    request = _request(tmp_path, output_path=str(
        _paths(tmp_path)[0] / "out.txt"))
    with pytest.raises(CliValidationError):
        build_typed_macro(request)
    with pytest.raises(CliValidationError):
        build_typed_macro(_request(tmp_path, pack_member_index=0))
    with pytest.raises(CliValidationError):
        build_typed_macro(TypedMacroRequest(
            kind="unknown", project_path="x", output_path="y",
            marker_path="z"))


def test_build_write_file_escapes_strings_and_closes_before_marker(tmp_path):
    request = _request(
        tmp_path, kind="write_file",
        lines=('строка "в кавычках"', "число 42", "готово"))
    built = build_typed_macro(request)
    assert built.expected_lines == (
        'строка "в кавычках"', "число 42", "готово")
    assert 'writelnutf8(hl_fid, "строка ""в кавычках""");' in built.text
    assert built.text.index("freeobject(hl_fid);") < built.text.index(
        "hl_fid = createfile(" + '"' + normalized(
            built.marker_path) + '"')
    data = built.data
    if built.encoding == "cp1251":
        assert "строка".encode("cp1251") in data
    manifest = json.loads(built.manifest_bytes.decode("utf-8"))
    assert manifest["expected_lines"] == [
        'строка "в кавычках"', "число 42", "готово"]


def test_build_write_file_rejects_bad_lines(tmp_path):
    with pytest.raises(CliValidationError):
        build_typed_macro(_request(
            tmp_path, kind="write_file", lines=("bad\nline",)))
    with pytest.raises(CliValidationError):
        build_typed_macro(_request(tmp_path, kind="write_file", lines=()))


def test_build_rejects_paths_outside_roots_and_network(tmp_path):
    request = _request(tmp_path)
    other = tmp_path / "outside"
    other.mkdir()
    with pytest.raises(CliValidationError):
        build_typed_macro(TypedMacroRequest(
            kind=request.kind,
            project_path=str(other / "model.prt"),
            output_path=request.output_path,
            marker_path=request.marker_path,
            manifest_path=request.manifest_path,
            allowed_roots=(str(tmp_path / "work"),),
        ))
    with pytest.raises(CliValidationError):
        build_typed_macro(TypedMacroRequest(
            kind=request.kind,
            project_path=request.project_path,
            output_path="\\\\" + "srv" + "\\" + "share" + "\\out.xml",
            marker_path=request.marker_path,
            allowed_roots=(str(tmp_path / "work"),),
        ))
    with pytest.raises(CliValidationError):
        build_typed_macro(TypedMacroRequest(
            kind=request.kind,
            project_path=request.project_path,
            output_path="relative/out.xml",
            marker_path=request.marker_path,
            allowed_roots=(str(tmp_path / "work"),),
        ))
    with pytest.raises(CliValidationError):
        build_typed_macro(_request(
            tmp_path, opid="op-quote",
            marker_path=str(
                _paths(tmp_path)[0] / 'bad"name.txt')))


def test_macro_size_limit_256k_after_encoding(tmp_path):
    assert MAX_MACRO_BYTES == 256 * 1024
    big = "a" * 60000
    with pytest.raises(CliValidationError):
        build_typed_macro(_request(
            tmp_path, kind="write_file", lines=(big,) * 5))
    built = build_typed_macro(_request(
        tmp_path, kind="write_file", lines=(big,)))
    assert len(built.data) <= MAX_MACRO_BYTES
    with pytest.raises(CliValidationError):
        build_typed_macro(_request(
            tmp_path, kind="write_file", lines=(big,),
            max_bytes=1024))


def test_parameters_are_validated_and_in_manifest(tmp_path):
    built = build_typed_macro(_request(
        tmp_path, opid="op-params",
        parameters={"mode": "fast"}))
    manifest = json.loads(built.manifest_bytes.decode("utf-8"))
    assert manifest["parameters"] == {"mode": "fast"}
    with pytest.raises(CliValidationError):
        build_typed_macro(_request(
            tmp_path, opid="op-params2",
            parameters={"1bad": "x"}))
    with pytest.raises(CliValidationError):
        build_typed_macro(_request(
            tmp_path, opid="op-params3",
            parameters={"ok": "line\nbreak"}))
