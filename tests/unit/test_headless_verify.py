"""Независимая проверка маркера и артефактов результата."""

import builtins
import hashlib
import json
import os
import random
import sys
import zlib

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from simintech_api.headless.verify import (  # noqa: E402
    verify_artifact,
    verify_macro_marker,
    verify_result_file,
)

TOKEN = "op-token-0123456789abcdef"
VALID_XPRT = (
    "<Header><project><page><object>"
    "<class_name>`Усилитель`</class_name>"
    "</object></page></project></Header>"
)
OPID = "op-verify-1"
SHA = "a" * 64


def _write_marker(path, *, token=TOKEN, opid=OPID, status="ok",
                  project="model.prt", output="out.xml", sha=SHA,
                  end=True, extra=""):
    lines = [
        f"TOKEN={token}",
        f"OPID={opid}",
        f"STATUS={status}",
        f"PROJECT={project}",
        f"OUTPUT={output}",
        f"SHA256={sha}",
    ]
    if extra:
        lines.append(extra)
    if end:
        lines.append("END_MARKER")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _fresh(path):
    return path.stat().st_mtime_ns - 1_000_000_000


def _stale(path):
    return path.stat().st_mtime_ns + 1_000_000_000


def _binary_prt(visible=1, payload=b"", *, declared=135,
                variant=(1, 1)):
    header = bytearray(declared)
    header[0:4] = declared.to_bytes(4, "little")
    header[4] = 0
    header[5] = 0
    header[6] = variant[0]
    header[7] = variant[1]
    header[8] = visible
    return zlib.compress(bytes(header) + payload, 9)


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(0.0, float(seconds))


def test_marker_success(tmp_path):
    marker = _write_marker(tmp_path / "marker.txt")
    result = verify_macro_marker(
        str(marker),
        expected_token=TOKEN,
        expected_opid=OPID,
        expected_project="/work/model.prt",
        expected_output="/work/out.xml",
        expected_sha256=SHA,
        not_before_ns=_fresh(marker),
    )
    assert result.ok is True
    assert result.complete is True
    assert result.fresh is True
    assert result.token == TOKEN
    assert result.opid == OPID
    assert result.status == "ok"
    assert result.sha256 == SHA


def test_marker_expected_manifest(tmp_path):
    manifest_ref = str(tmp_path / "meta" / "inputs.json")
    marker = _write_marker(
        tmp_path / "marker.txt",
        extra=f"MANIFEST={manifest_ref.replace(os.sep, '/')}")
    ok = verify_macro_marker(
        str(marker), expected_token=TOKEN,
        expected_manifest=manifest_ref)
    assert ok.ok is True
    assert ok.manifest == manifest_ref.replace(os.sep, "/")
    missing = verify_macro_marker(
        str(_write_marker(tmp_path / "nom.txt")),
        expected_manifest=manifest_ref)
    assert not missing.ok
    assert "MANIFEST" in missing.error
    wrong = verify_macro_marker(
        str(_write_marker(
            tmp_path / "wrong.txt",
            extra="MANIFEST=/other/meta/inputs.json")),
        expected_manifest=manifest_ref)
    assert not wrong.ok
    assert "не совпадает" in wrong.error


def test_marker_crlf_and_bom_accepted(tmp_path):
    marker = tmp_path / "marker.txt"
    text = (
        f"TOKEN={TOKEN}\r\nOPID={OPID}\r\nSTATUS=ok\r\n"
        f"PROJECT=model.prt\r\nOUTPUT=out.xml\r\nSHA256={SHA}\r\n"
        "END_MARKER\r\n"
    )
    marker.write_bytes(b"\xef\xbb\xbf" + text.encode("utf-8"))
    result = verify_macro_marker(
        str(marker), expected_token=TOKEN, expected_opid=OPID)
    assert result.ok is True


def test_marker_old_empty_truncated_fail(tmp_path):
    marker = _write_marker(tmp_path / "marker.txt")
    old = verify_macro_marker(
        str(marker), expected_token=TOKEN, not_before_ns=_stale(marker))
    assert not old.ok
    assert old.fresh is False
    assert "устарев" in old.error

    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    result = verify_macro_marker(str(empty))
    assert not result.ok
    assert "пуст" in result.error

    truncated = _write_marker(tmp_path / "trunc.txt", end=False)
    result = verify_macro_marker(str(truncated), expected_token=TOKEN)
    assert not result.ok
    assert result.complete is False
    assert "оборван" in result.error

    partial = tmp_path / "partial.txt"
    partial.write_text(f"TOKEN={TOKEN}\nOPID={OPID}\n", encoding="utf-8")
    result = verify_macro_marker(str(partial))
    assert not result.ok


def test_marker_mismatch_alien_wrong_project_and_hash(tmp_path):
    marker = _write_marker(tmp_path / "marker.txt")
    assert not verify_macro_marker(
        str(marker), expected_token="other-token-0123456789").ok
    assert not verify_macro_marker(
        str(marker), expected_opid="op-other").ok
    wrong_project = _write_marker(
        tmp_path / "other.txt", project="other.prt")
    result = verify_macro_marker(
        str(wrong_project), expected_project="model.prt")
    assert not result.ok
    assert "другого проекта" in result.error
    wrong_output = _write_marker(
        tmp_path / "out.txt", output="other.xml")
    assert not verify_macro_marker(
        str(wrong_output), expected_output="out.xml").ok
    wrong_hash = _write_marker(
        tmp_path / "hash.txt", sha="b" * 64)
    result = verify_macro_marker(
        str(wrong_hash), expected_sha256=SHA)
    assert not result.ok
    assert "хеш" in result.error.lower()


def test_marker_bad_status_duplicate_garbage_and_missing_keys(tmp_path):
    bad_status = _write_marker(tmp_path / "status.txt", status="error")
    result = verify_macro_marker(str(bad_status))
    assert not result.ok
    assert "статус" in result.error

    duplicate = tmp_path / "dup.txt"
    duplicate.write_text(
        f"TOKEN={TOKEN}\nTOKEN={TOKEN}\nSTATUS=ok\nPROJECT=m.prt\n"
        f"OUTPUT=o.xml\nSHA256={SHA}\nEND_MARKER\n", encoding="utf-8")
    assert not verify_macro_marker(str(duplicate)).ok

    garbage = tmp_path / "garbage.txt"
    garbage.write_text(
        f"TOKEN={TOKEN}\nno_equals\nSTATUS=ok\nEND_MARKER\n",
        encoding="utf-8")
    assert not verify_macro_marker(str(garbage)).ok

    missing = tmp_path / "missing.txt"
    missing.write_text(
        f"TOKEN={TOKEN}\nEND_MARKER\n", encoding="utf-8")
    result = verify_macro_marker(str(missing))
    assert not result.ok
    assert "неполон" in result.error

    bad_hash = _write_marker(tmp_path / "badhash.txt", sha="not-a-hash")
    assert not verify_macro_marker(str(bad_hash)).ok


def test_marker_retries_permission_error_until_deadline(
        tmp_path, monkeypatch):
    marker = _write_marker(tmp_path / "busy.txt")
    real_open = builtins.open
    attempts = {"count": 0}

    def flaky_open(file, mode="r", *args, **kwargs):
        if str(file) == str(marker) and "r" in mode and "b" in mode:
            attempts["count"] += 1
            if attempts["count"] <= 2:
                raise PermissionError("file is busy")
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", flaky_open)
    clock = FakeClock()
    result = verify_macro_marker(
        str(marker), expected_token=TOKEN,
        deadline_s=1.0, clock=clock, sleep=clock.sleep,
        poll_interval_s=0.05)
    assert result.ok is True
    assert attempts["count"] >= 3

    attempts["count"] = 0
    clock2 = FakeClock()
    result2 = verify_macro_marker(
        str(marker), expected_token=TOKEN,
        deadline_s=0.0, clock=clock2, sleep=clock2.sleep)
    assert not result2.ok
    assert "дедлайн" in result2.error


def test_verify_artifact_hash_size_freshness(tmp_path):
    artifact = tmp_path / "result.xprt"
    data = b"<Header><project><page/></project></Header>"
    artifact.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    ok = verify_artifact(
        str(artifact), expected_sha256=digest,
        not_before_ns=_fresh(artifact))
    assert ok.ok is True
    assert ok.sha256 == digest
    assert ok.size == len(data)
    assert ok.fresh is True

    bad_hash = verify_artifact(
        str(artifact), expected_sha256="0" * 64)
    assert not bad_hash.ok
    stale = verify_artifact(
        str(artifact), not_before_ns=_stale(artifact))
    assert not stale.ok
    assert stale.fresh is False
    empty = tmp_path / "empty.xprt"
    empty.write_bytes(b"")
    assert not verify_artifact(str(empty)).ok
    assert not verify_artifact(str(tmp_path / "absent.xprt")).ok


def test_verify_result_xprt_valid_and_corrupted(tmp_path):
    good = tmp_path / "good.xprt"
    good.write_text(
        "<Header><project><page><object>"
        "<class_name>`Усилитель`</class_name>"
        "</object></page></project></Header>",
        encoding="utf-8")
    result = verify_result_file(
        str(good), not_before_ns=_fresh(good))
    assert result.ok is True
    assert result.verified is True
    assert result.kind == "xprt"
    assert result.details["pages"] == 1
    assert result.details["objects"] == 1

    corrupt = tmp_path / "corrupt.xprt"
    corrupt.write_text("<Header><project><page>", encoding="utf-8")
    result = verify_result_file(str(corrupt))
    assert not result.ok
    assert result.verified is False
    assert "поврежд" in result.error

    no_page = tmp_path / "nopage.xprt"
    no_page.write_text(
        "<Header><project></project></Header>", encoding="utf-8")
    assert not verify_result_file(str(no_page)).ok

    wrong_root = tmp_path / "wrong.xprt"
    wrong_root.write_text(
        "<root><page/></root>", encoding="utf-8")
    assert not verify_result_file(str(wrong_root)).ok


def test_verify_result_prt_binary_contract(tmp_path):
    good = tmp_path / "good.prt"
    good.write_bytes(_binary_prt(1, b"project payload", declared=135))
    result = verify_result_file(
        str(good), expected_kind="prt", not_before_ns=_fresh(good))
    assert result.ok is True
    assert result.verified is True
    assert result.kind == "prt"
    assert result.details["visible_flag"] == 1
    assert result.details["declared_header"] == 135
    assert result.details["inflated_total"] >= 135

    for index, variant in enumerate(((1, 1), (1, 0), (0, 0))):
        path = tmp_path / f"variant-{index}.prt"
        path.write_bytes(_binary_prt(
            0 if index == 2 else 1, b"payload" * 4,
            declared=135, variant=variant))
        result = verify_result_file(str(path))
        assert result.ok is True, (variant, result.error)
        assert result.verified is True, (variant, result.error)
        assert result.details["declared_header"] == 135

    hidden = tmp_path / "hidden.prt"
    hidden.write_bytes(_binary_prt(0, b"\x00" * 135, declared=135))
    result = verify_result_file(str(hidden))
    assert result.ok is True
    assert result.verified is True
    assert result.details["visible_flag"] == 0

    minimal = tmp_path / "minimal.prt"
    minimal.write_bytes(_binary_prt(1, b"", declared=135))
    result = verify_result_file(str(minimal))
    assert result.ok is True
    assert result.verified is True

    big = tmp_path / "big.prt"
    big.write_bytes(_binary_prt(1, b"\x00" * (4 * 1024 * 1024)))
    result = verify_result_file(str(big))
    assert result.ok is True
    assert result.verified is True
    assert result.details["inflated_head"] <= 4096
    assert result.details["inflated_total"] >= 4 * 1024 * 1024

    garbage = tmp_path / "garbage.prt"
    garbage.write_bytes(zlib.compress(b"arbitrary bytes, not a project"))
    result = verify_result_file(str(garbage))
    assert result.ok is True
    assert result.verified is False
    assert result.error
    assert result.kind == "prt"

    xml_payload = tmp_path / "xml.prt"
    xml_payload.write_bytes(zlib.compress(
        b"<Header><project><page/></project></Header>"))
    result = verify_result_file(str(xml_payload))
    assert result.ok is True
    assert result.verified is False
    assert result.error

    short = tmp_path / "short.prt"
    short.write_bytes(zlib.compress(b"1234"))
    result = verify_result_file(str(short))
    assert result.ok is True
    assert result.verified is False
    assert result.error

    bad_visible = tmp_path / "badvis.prt"
    bad_visible.write_bytes(_binary_prt(7))
    result = verify_result_file(str(bad_visible))
    assert result.ok is True
    assert result.verified is False

    bad_declared = tmp_path / "baddecl.prt"
    header = bytearray(_binary_prt(1, b"x" * 100))
    raw = bytearray(zlib.decompress(header))
    raw[0:4] = (0).to_bytes(4, "little")
    bad_declared.write_bytes(zlib.compress(bytes(raw)))
    result = verify_result_file(str(bad_declared))
    assert result.ok is True
    assert result.verified is False

    crafted = tmp_path / "crafted.prt"
    crafted_header = bytes([139, 0, 0, 0, 0, 0, 1, 1, 1])
    crafted.write_bytes(zlib.compress(crafted_header))
    result = verify_result_file(str(crafted))
    assert result.ok is True
    assert result.verified is False
    assert result.error

    crafted_min = tmp_path / "crafted-min.prt"
    crafted_min.write_bytes(zlib.compress(bytes([9, 0, 0, 0, 0, 0, 0, 0, 1])))
    result = verify_result_file(str(crafted_min))
    assert result.ok is True
    assert result.verified is False

    crafted_trailing = tmp_path / "crafted-trailing.prt"
    crafted_trailing.write_bytes(
        _binary_prt(1, b"payload", declared=135) + b"trailing")
    result = verify_result_file(str(crafted_trailing))
    assert result.ok is False
    assert result.verified is False
    assert "лишн" in result.error

    big_payload = random.Random(1234).randbytes(1_400_000)
    large = _binary_prt(1, big_payload, declared=135)
    truncated = tmp_path / "large-truncated.prt"
    truncated.write_bytes(large[:len(large) // 2])
    result = verify_result_file(str(truncated))
    assert not result.ok
    assert result.verified is False
    assert "оборв" in result.error

    bad_header = tmp_path / "bad.prt"
    bad_header.write_bytes(b"plain text, not zlib")
    result = verify_result_file(str(bad_header))
    assert not result.ok
    assert result.verified is False

    truncated_small = tmp_path / "trunc.prt"
    truncated_small.write_bytes(zlib.compress(b"A" * 100)[:8])
    result = verify_result_file(str(truncated_small))
    assert not result.ok


def test_verify_result_xml_json_pak(tmp_path):
    xml = tmp_path / "signals.xml"
    xml.write_text("<database><category/></database>", encoding="utf-8")
    result = verify_result_file(str(xml))
    assert result.ok and result.verified
    assert result.details["root"] == "database"

    bad_xml = tmp_path / "bad.xml"
    bad_xml.write_text("<database><category>", encoding="utf-8")
    result = verify_result_file(str(bad_xml))
    assert not result.ok and not result.verified

    good_json = tmp_path / "data.json"
    good_json.write_text(json.dumps({"a": 1}), encoding="utf-8")
    json_check = verify_result_file(str(good_json))
    assert json_check.ok is True
    assert json_check.verified is False
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{broken", encoding="utf-8")
    assert not verify_result_file(str(bad_json)).ok

    pak = tmp_path / "pack.pak"
    pak.write_text(
        "[Form]\nRect.L=0\n[Common]\nRelativePath=1\n"
        "[Files]\nCount=0\n[Active]\n[TimeSync]\n",
        encoding="utf-8-sig")
    result = verify_result_file(str(pak))
    assert result.ok is True
    assert result.verified is True
    assert result.kind == "pak"
    bad_pak = tmp_path / "bad.pak"
    bad_pak.write_text("not a package", encoding="utf-8")
    result = verify_result_file(str(bad_pak))
    assert not result.ok


def test_verify_result_text_and_unknown_format(tmp_path):
    text = tmp_path / "result.txt"
    text.write_text("one\ntwo\n", encoding="utf-8")
    plain = verify_result_file(str(text), not_before_ns=_fresh(text))
    assert plain.ok is True
    assert plain.verified is False
    assert plain.error

    matched = verify_result_file(
        str(text), expected_lines=("one", "two"))
    assert matched.ok is True
    assert matched.verified is True
    mismatch = verify_result_file(
        str(text), expected_lines=("one", "other"))
    assert not mismatch.ok
    assert not mismatch.verified

    expected_text = verify_result_file(
        str(text), expected_text="one\r\ntwo\r\n")
    assert expected_text.ok is True
    assert expected_text.verified is True

    unknown = tmp_path / "blob.bin"
    unknown.write_bytes(b"\x00\x01\x02")
    result = verify_result_file(str(unknown))
    assert result.ok is True
    assert result.verified is False
    assert "не проверен" in result.error

    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    assert not verify_result_file(str(empty)).ok

    stale = verify_result_file(
        str(text), expected_lines=("one", "two"),
        not_before_ns=_stale(text))
    assert not stale.ok
    assert "устарев" in stale.error

    link = tmp_path / "link.txt"
    try:
        os.symlink(str(text), str(link))
    except (OSError, NotImplementedError):
        link = None
    if link is not None:
        result = verify_result_file(str(link))
        assert not result.ok
        assert "ссылк" in result.error


def test_expectations_fail_closed_for_non_text_formats(tmp_path):
    xprt = tmp_path / "model.xprt"
    xprt.write_text(VALID_XPRT, encoding="utf-8")
    result = verify_result_file(
        str(xprt), expected_lines=("one",))
    assert result.ok is False
    assert result.verified is False
    assert "не применим" in result.error

    data = tmp_path / "data.json"
    data.write_text("{}", encoding="utf-8")
    result = verify_result_file(
        str(data), expected_text="{}")
    assert result.ok is False
    assert result.verified is False
    assert "не применим" in result.error


def test_verify_xprt_limits_depth_and_size(tmp_path, monkeypatch):
    from simintech_api.headless import verify as verify_mod

    deep = tmp_path / "deep.xprt"
    deep.write_text(
        "<Header><project><a><b><c><page/></c></b></a></project></Header>",
        encoding="utf-8")
    monkeypatch.setattr(verify_mod, "MAX_XPRT_DEPTH", 3)
    result = verify_result_file(str(deep))
    assert result.ok is False
    assert result.verified is False
    assert "вложенност" in result.error

    big = tmp_path / "big.xprt"
    big.write_text(
        "<Header><project><page>" + ("x" * 500) + "</page></project></Header>",
        encoding="utf-8")
    monkeypatch.setattr(verify_mod, "MAX_XML_VERIFY_BYTES", 100)
    monkeypatch.setattr(verify_mod, "MAX_XPRT_VERIFY_BYTES", 100)
    result = verify_result_file(str(big))
    assert result.ok is False
    assert result.verified is False
    assert "предел" in result.error


def test_verify_large_xprt_over_16mib_passes(tmp_path):
    from simintech_api.headless import verify as verify_mod

    assert verify_mod.MAX_XPRT_VERIFY_BYTES >= 64 * 1024 * 1024
    assert verify_mod.MAX_XML_VERIFY_BYTES >= 64 * 1024 * 1024
    big_text = "x" * (17 * 1024 * 1024)
    xprt = tmp_path / "large.xprt"
    xprt.write_text(
        "<Header><project><page><object><name>`B`</name>"
        f"<value>`{big_text}`</value></object></page></project></Header>",
        encoding="utf-8")
    assert xprt.stat().st_size > 16 * 1024 * 1024
    result = verify_result_file(str(xprt))
    assert result.ok is True
    assert result.verified is True
    assert result.kind == "xprt"
    assert result.details["pages"] == 1

    xml = tmp_path / "large.xml"
    xml.write_text(
        f"<database><category><name>{big_text}</name></category></database>",
        encoding="utf-8")
    assert xml.stat().st_size > 16 * 1024 * 1024
    result_xml = verify_result_file(str(xml))
    assert result_xml.ok is True
    assert result_xml.verified is True
    assert result_xml.kind == "xml"


def test_verify_result_extension_mismatch(tmp_path):
    path = tmp_path / "model.xml"
    path.write_text("<root/>", encoding="utf-8")
    result = verify_result_file(str(path), expected_kind="xprt")
    assert not result.ok
    assert "не совпадает" in result.error
