"""Независимая проверка маркера и артефактов результата."""

import builtins
import hashlib
import json
import os
import sys
import zlib

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from simintech_api.headless.verify import (  # noqa: E402
    verify_artifact,
    verify_macro_marker,
    verify_result_file,
)

TOKEN = "op-token-0123456789abcdef"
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


def test_verify_result_prt_requires_zlib_format(tmp_path):
    good = tmp_path / "good.prt"
    good.write_bytes(zlib.compress(
        ("<Header><project><page><object>"
         "<class_name>`Усилитель`</class_name>"
         "</object></page></project></Header>").encode("utf-8")))
    result = verify_result_file(
        str(good), expected_kind="prt", not_before_ns=_fresh(good))
    assert result.ok is True
    assert result.verified is True
    assert result.kind == "prt"
    assert result.details["pages"] == 1

    garbage = tmp_path / "garbage.prt"
    garbage.write_bytes(zlib.compress(b"arbitrary bytes, not a project"))
    result = verify_result_file(str(garbage))
    assert result.ok is True
    assert result.verified is False
    assert result.error
    assert result.kind == "prt"

    broken_xml = tmp_path / "broken.prt"
    broken_xml.write_bytes(zlib.compress(
        b"<Header><project><page>"))
    result = verify_result_file(str(broken_xml))
    assert result.ok is True
    assert result.verified is False
    assert result.error

    wrong_root = tmp_path / "wrong.prt"
    wrong_root.write_bytes(zlib.compress(
        b"<root><page/></root>"))
    result = verify_result_file(str(wrong_root))
    assert result.ok is True
    assert result.verified is False

    no_page = tmp_path / "nopage.prt"
    no_page.write_bytes(zlib.compress(
        b"<Header><project/></Header>"))
    result = verify_result_file(str(no_page))
    assert result.ok is True
    assert result.verified is False

    bad_header = tmp_path / "bad.prt"
    bad_header.write_bytes(b"plain text, not zlib")
    result = verify_result_file(str(bad_header))
    assert not result.ok
    assert result.verified is False

    truncated = tmp_path / "trunc.prt"
    truncated.write_bytes(zlib.compress(b"A" * 100)[:8])
    result = verify_result_file(str(truncated))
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
    assert verify_result_file(str(good_json)).verified is True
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


def test_verify_result_extension_mismatch(tmp_path):
    path = tmp_path / "model.xml"
    path.write_text("<root/>", encoding="utf-8")
    result = verify_result_file(str(path), expected_kind="xprt")
    assert not result.ok
    assert "не совпадает" in result.error
