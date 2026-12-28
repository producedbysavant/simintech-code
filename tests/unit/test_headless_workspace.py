"""Рабочая копия, отпечатки, проверка путей и явная публикация."""

import os
import shutil
import stat
import subprocess
import sys
import zlib

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

import pytest  # noqa: E402

from simintech_api.headless import workspace as workspace_mod  # noqa: E402
from simintech_api.headless.workspace import (  # noqa: E402
    Fingerprint,
    OperationWorkspace,
    PathPolicyError,
    PublicationConflictError,
    PublicationError,
    SourceChangedError,
    WorkspaceError,
    WorkspacePolicy,
    audit_macro_outputs,
    audit_project_outputs,
    compute_fingerprint,
    publish_directory,
    publish_file,
)

UNC_PREFIX = "\\\\" + "srv" + "\\" + "share"


def _policy(tmp_path, **kwargs):
    return WorkspacePolicy(txn_root=str(tmp_path / "txn"), **kwargs)


def _make_project(tmp_path, name="model.prt", *, body=None):
    src = tmp_path / "src"
    src.mkdir(exist_ok=True)
    path = src / name
    if body is None:
        body = zlib.compress(b"<Header><project><page></page></project></Header>")
    path.write_bytes(body)
    return path, src


def test_exclusive_workspace_creation_and_token(tmp_path):
    policy = _policy(tmp_path)
    ws1 = OperationWorkspace.create(
        "op1", policy=policy, token="0123456789abcdef")
    assert os.path.isdir(ws1.root)
    assert ws1.root.endswith("op1-0123456789abcdef")
    assert not str(ws1.root).startswith(str(tmp_path / "src"))
    with pytest.raises(WorkspaceError):
        OperationWorkspace.create(
            "op1", policy=policy, token="0123456789abcdef")
    ws2 = OperationWorkspace.create(
        "op1", policy=policy, token_factory=iter(
            ["1111111111111111", "2222222222222222"]).__next__)
    assert ws2.root != ws1.root
    ws1.cleanup()
    ws2.cleanup()


def test_stage_copies_sidecars_and_relative_dependencies(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    sub = src / "sub"
    sub.mkdir()
    xprt = src / "model.xprt"
    xprt.write_text(
        "<Header><project><page>"
        "<object><class_name>`Субмодель`</class_name>"
        "<value>`sub/child.prt`</value></object>"
        "</page></project></Header>",
        encoding="utf-8",
    )
    (src / "model.mgr").write_bytes(b"mgr")
    (src / "model.db").write_bytes(b"db")
    dbconf = "<Header><dbconfig/></Header>"
    (src / "model.dbconf").write_text(dbconf, encoding="utf-8")
    (src / "model.dblocalconf").write_text(dbconf, encoding="utf-8")
    child = sub / "child.prt"
    child.write_bytes(zlib.compress(b"child"))
    (sub / "child.mgr").write_bytes(b"child-mgr")
    policy = _policy(tmp_path)
    ws = OperationWorkspace.create("op-stage", policy=policy)
    staged = ws.stage(str(xprt))
    assert staged.isolated is True
    assert set(staged.copied) == {
        "model.xprt", "model.dblocalconf", "model.db", "model.dbconf",
        "model.mgr", "sub/child.mgr", "sub/child.prt"}
    assert len(staged.copied) == 7
    assert os.path.isfile(staged.project_path)
    assert os.path.isfile(os.path.join(staged.tree_root, "sub", "child.prt"))
    assert os.path.isfile(os.path.join(staged.tree_root, "sub", "child.mgr"))
    roles = {item.relative_path: item.role for item in staged.fingerprints}
    assert roles["model.xprt"] == "project"
    assert roles["model.mgr"] == "sidecar"
    assert roles["model.dbconf"] == "config"
    assert roles["sub/child.prt"] == "submodel"
    assert len(staged.base_revision) == 64
    ws.assert_source_unchanged(staged)
    ws.cleanup()
    assert not os.path.exists(ws.root)


def test_stage_pak_relative_members_and_refuse_absolute(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    p1 = src / "one.prt"
    p1.write_bytes(zlib.compress(b"one"))
    pak = src / "pack.pak"
    pak.write_text(
        "[Form]\nRect.L=0\n[Common]\nRelativePath=1\n"
        "[Files]\nCount=1\n0=one.prt\n[Active]\n0=1\n[TimeSync]\n0=1\n",
        encoding="utf-8-sig",
    )
    policy = _policy(tmp_path)
    ws = OperationWorkspace.create("op-pak", policy=policy)
    staged = ws.stage(str(pak))
    assert "pack.pak" in staged.copied
    assert "one.prt" in staged.copied
    assert os.path.isfile(os.path.join(staged.tree_root, "one.prt"))
    ws.cleanup()

    bad_pak = src / "bad.pak"
    bad_pak.write_text(
        "[Form]\nRect.L=0\n[Common]\nRelativePath=1\n"
        "[Files]\nCount=1\n0=C:/Temp/outside.prt\n"
        "[Active]\n0=1\n[TimeSync]\n0=1\n",
        encoding="utf-8-sig",
    )
    ws2 = OperationWorkspace.create("op-pak2", policy=policy)
    with pytest.raises(PathPolicyError):
        ws2.stage(str(bad_pak))
    ws2.cleanup()


def test_fingerprint_detects_content_change_with_same_size_and_mtime(
        tmp_path):
    path = tmp_path / "model.prt"
    path.write_bytes(b"AAAA")
    stat = path.stat()
    fp1 = compute_fingerprint(str(path))
    path.write_bytes(b"BBBB")
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    fp2 = compute_fingerprint(str(path))
    assert fp1.size == fp2.size == 4
    assert fp1.mtime_ns == fp2.mtime_ns
    assert fp1.same_hint(fp2)
    assert not fp1.content_matches(fp2)
    assert fp1.sha256 != fp2.sha256


def test_source_change_detected_after_edit_with_same_hint(tmp_path):
    path, _ = _make_project(tmp_path)
    sidecar = tmp_path / "src" / "model.mgr"
    sidecar.write_bytes(b"MGR1")
    policy = _policy(tmp_path)
    ws = OperationWorkspace.create("op-change", policy=policy)
    staged = ws.stage(str(path))
    sidecar.write_bytes(b"MGR2")
    stat = sidecar.stat()
    changed = ws.source_changes(staged)
    assert changed == ("model.mgr",)
    with pytest.raises(SourceChangedError):
        ws.assert_source_unchanged(staged)
    del stat
    ws.cleanup()


def test_stage_refuses_absolute_reference_in_xprt(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    xprt = src / "model.xprt"
    xprt.write_text(
        "<Header><project><page><object>"
        "<property><name>FileName</name>"
        "<value>`C:/Temp/out.txt`</value></property>"
        "</object></page></project></Header>",
        encoding="utf-8",
    )
    policy = _policy(tmp_path)
    ws = OperationWorkspace.create("op-abs", policy=policy)
    with pytest.raises(PathPolicyError):
        ws.stage(str(xprt))
    ws.cleanup()


def test_stage_refuses_network_reference(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    xprt = src / "model.xprt"
    xprt.write_text(
        "<Header><project><page><object>"
        "<value>`" + UNC_PREFIX + "\\out.txt`</value>"
        "</object></page></project></Header>",
        encoding="utf-8",
    )
    policy = _policy(tmp_path)
    ws = OperationWorkspace.create("op-unc", policy=policy)
    with pytest.raises(PathPolicyError):
        ws.stage(str(xprt))
    ws.cleanup()


def test_stage_refuses_escape_relative_reference(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    outside = tmp_path / "secret.prt"
    outside.write_bytes(zlib.compress(b"secret"))
    xprt = src / "model.xprt"
    xprt.write_text(
        "<Header><project><page><object>"
        "<value>`../secret.prt`</value>"
        "</object></page></project></Header>",
        encoding="utf-8",
    )
    ws = OperationWorkspace.create(
        "op-escape", policy=_policy(tmp_path))
    with pytest.raises(PathPolicyError):
        ws.stage(str(xprt))
    ws.cleanup()


def test_local_copy_is_not_isolation(tmp_path):
    path, src = _make_project(tmp_path)
    policy = WorkspacePolicy(local_copy=True, txn_root=str(tmp_path / "txn"))
    ws = OperationWorkspace.create(
        "op-local", policy=policy, source_paths=(str(path),))
    assert ws.isolated is False
    assert os.path.dirname(ws.root) == str(src)
    with pytest.raises(WorkspaceError):
        ws.stage(str(path), require_isolation=True)
    staged = ws.stage(str(path), require_isolation=False)
    assert staged.isolated is False
    ws.cleanup()
    assert not os.path.exists(ws.root)
    assert os.path.isfile(str(path))


def test_audit_macro_and_project_outputs(tmp_path):
    allowed = tmp_path / "txn" / "op"
    allowed.mkdir(parents=True)
    inside = str(allowed / "out.txt").replace("\\", "/")
    outside = "C:/Temp/out.txt"
    network = UNC_PREFIX + "\\out.txt"
    macro = (
        f'f = createfile("{inside}", -1);\n'
        f'f2 = createfile("{outside}", -1);\n'
        f'f3 = createfile("{network}", -1);\n'
    )
    findings = audit_macro_outputs(macro, allowed_roots=(str(allowed),))
    values = [item.value for item in findings]
    assert outside in values
    assert network in values
    assert inside not in values
    assert any(item.kind == "network" for item in findings)

    project = tmp_path / "model.xprt"
    project.write_text(
        "<Header><project><page><object>"
        "<property><name>FileName</name>"
        f"<value>`{outside}`</value></property>"
        "</object></page></project></Header>",
        encoding="utf-8",
    )
    project_findings = audit_project_outputs(str(project))
    assert any(item.kind == "absolute" for item in project_findings)


def test_audit_rejects_relative_traversal_in_macro_and_project(tmp_path):
    allowed = tmp_path / "txn" / "op"
    allowed.mkdir(parents=True)
    for value in (
            r"..\outside.txt", "../outside.txt",
            r"sub\..\..\outside.txt"):
        macro = f'f = createfile("{value}", -1);\n'
        findings = audit_macro_outputs(macro, allowed_roots=(str(allowed),))
        assert findings, value
        assert any(item.kind == "traversal" for item in findings), value

    safe_macro = 'f = createfile("sub/../out.txt", -1);\n'
    assert audit_macro_outputs(
        safe_macro, allowed_roots=(str(allowed),)) == ()

    project = tmp_path / "model.xprt"
    for value in (
            r"..\outside.txt", "../outside.txt",
            r"sub\..\..\outside.txt"):
        project.write_text(
            "<Header><project><page><object>"
            "<property><name>FileName</name>"
            f"<value>`{value}`</value></property>"
            "</object></page></project></Header>",
            encoding="utf-8")
        findings = audit_project_outputs(
            str(project), allowed_roots=(str(allowed),))
        assert findings, value
        assert any(item.kind == "traversal" for item in findings), value


def test_stage_does_not_preserve_read_only_and_cleanup_removes_it(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    project = src / "model.prt"
    project.write_bytes(zlib.compress(b"<Header><project/></Header>"))
    os.chmod(project, 0o444)
    try:
        ws = OperationWorkspace.create(
            "op-ro-stage", policy=_policy(tmp_path))
        staged = ws.stage(str(project))
        target = staged.project_path
        assert os.stat(target).st_mode & stat.S_IWRITE
        ws.cleanup()
        assert not os.path.exists(ws.root)
    finally:
        os.chmod(project, 0o644)

    ws2 = OperationWorkspace.create(
        "op-ro-cleanup", policy=_policy(tmp_path))
    nested = os.path.join(ws2.root, "tree")
    os.makedirs(nested)
    locked = os.path.join(nested, "locked.txt")
    with open(locked, "w", encoding="utf-8") as handle:
        handle.write("locked")
    os.chmod(locked, 0o444)
    seen_modes = []
    real_remove = os.remove

    def guarded_remove(path, *args, **kwargs):
        if os.path.basename(path) == "locked.txt":
            seen_modes.append(os.stat(path).st_mode & stat.S_IWRITE)
        return real_remove(path, *args, **kwargs)

    os.remove = guarded_remove
    try:
        ws2.cleanup()
    finally:
        os.remove = real_remove
    assert seen_modes and all(seen_modes)
    assert not os.path.exists(ws2.root)


def test_audit_project_detects_absolute_in_zlib_prt(tmp_path):
    path = tmp_path / "model.prt"
    text = (
        "<Header><project><page><object>"
        "<property><name>FileName</name>"
        "<value>C:/Temp/out.txt</value></property>"
        "</object></page></project></Header>"
    )
    header = bytearray(135)
    header[0:4] = (135).to_bytes(4, "little")
    header[6:8] = b"\x01\x01"
    header[8] = 1
    path.write_bytes(zlib.compress(
        bytes(header) + text.encode("utf-8")))
    findings = audit_project_outputs(str(path))
    assert findings


def test_validate_target_forbids_source_tree_and_network(tmp_path):
    path, src = _make_project(tmp_path)
    policy = _policy(tmp_path)
    with pytest.raises(PathPolicyError):
        policy.validate_target_path(
            str(src / "copy.prt"), forbidden_roots=(str(src),))
    with pytest.raises(PathPolicyError):
        policy.validate_target_path(
            UNC_PREFIX + "\\out.prt",
            forbidden_roots=(str(src),))
    alias = tmp_path / "alias"
    try:
        os.symlink(str(src), str(alias), target_is_directory=True)
    except (OSError, NotImplementedError):
        alias = None
    if alias is not None:
        with pytest.raises(PathPolicyError):
            policy.validate_target_path(
                str(alias / "copy.prt"), forbidden_roots=(str(src),))
    del path


def test_publish_file_atomic_and_conflict(tmp_path):
    source = tmp_path / "verified.xprt"
    source.write_bytes(b"<Header><project><page/></project></Header>")
    target = tmp_path / "out" / "result.xprt"
    result = publish_file(
        str(source), str(target),
        forbidden_roots=(str(tmp_path / "src"),))
    assert result.path == str(target)
    assert target.read_bytes() == source.read_bytes()
    assert result.replaced is False
    assert result.fingerprint.sha256 == compute_fingerprint(
        str(target)).sha256
    assert not [name for name in os.listdir(target.parent)
                if name.endswith(".tmp")]
    with pytest.raises(PublicationConflictError):
        publish_file(str(source), str(target), overwrite=False)
    snapshot = compute_fingerprint(str(target))
    new_source = tmp_path / "new.xprt"
    new_source.write_bytes(b"<Header><project><page/></project></Header>\n")
    replaced = publish_file(
        str(new_source), str(target), expected_target=snapshot,
        overwrite=True)
    assert replaced.replaced is True
    assert target.read_bytes() == new_source.read_bytes()


def test_publish_file_conflict_when_target_changed(tmp_path):
    source = tmp_path / "verified.xprt"
    source.write_bytes(b"AAAA")
    target = tmp_path / "result.xprt"
    target.write_bytes(b"OLD")
    snapshot = compute_fingerprint(str(target))
    target.write_bytes(b"NEW")
    with pytest.raises(PublicationConflictError):
        publish_file(
            str(source), str(target), expected_target=snapshot,
            overwrite=True)
    assert target.read_bytes() == b"NEW"


def test_publish_file_rejects_empty_source_and_keeps_target(tmp_path):
    source = tmp_path / "empty.xprt"
    source.write_bytes(b"")
    target = tmp_path / "result.xprt"
    with pytest.raises(PublicationError):
        publish_file(str(source), str(target))
    assert not target.exists()


def test_publish_file_forbids_source_tree_and_same_file(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    source = src / "model.prt"
    source.write_bytes(b"data")
    with pytest.raises(PathPolicyError):
        publish_file(
            str(source), str(src / "copy.prt"),
            forbidden_roots=(str(src),))
    with pytest.raises(PublicationConflictError):
        publish_file(str(source), str(source), overwrite=True)


def test_publish_directory_new_version_and_pointer(tmp_path):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "a.txt").write_text("A\n", encoding="utf-8")
    (bundle / "sub").mkdir()
    (bundle / "sub" / "b.txt").write_text("B\n", encoding="utf-8")
    target = tmp_path / "out" / "artifact"
    result = publish_directory(
        str(bundle), str(target), token="1111111111111111")
    assert result.version_path.endswith("artifact.v1111111111111111")
    assert os.path.isfile(os.path.join(
        result.version_path, ".publish-manifest.json"))
    assert os.path.isfile(result.pointer_path)
    assert result.manifest_sha256
    with pytest.raises(PublicationConflictError):
        publish_directory(str(bundle), str(target), overwrite=False)
    second = publish_directory(
        str(bundle), str(target), overwrite=True,
        token="2222222222222222")
    assert second.version_path != result.version_path
    assert os.path.isdir(result.version_path)


def test_cleanup_removes_only_own_workspace(tmp_path):
    path, src = _make_project(tmp_path)
    sibling = src / "foreign.txt"
    sibling.write_bytes(b"keep")
    outside = tmp_path / "txn" / "workspaces" / "foreign"
    outside.mkdir(parents=True)
    (outside / "keep.txt").write_bytes(b"keep")
    ws = OperationWorkspace.create("op-clean", policy=_policy(tmp_path))
    ws.stage(str(path))
    ws.cleanup()
    assert not os.path.exists(ws.root)
    assert sibling.read_bytes() == b"keep"
    assert (outside / "keep.txt").read_bytes() == b"keep"
    ws.cleanup()


def test_cleanup_refuses_tampered_marker(tmp_path):
    ws = OperationWorkspace.create("op-tamper", policy=_policy(tmp_path))
    with open(ws.manifest_path, "w", encoding="utf-8") as handle:
        handle.write('{"opid":"other","token":"x"}')
    with pytest.raises(Exception):
        ws.cleanup()
    assert os.path.isdir(ws.root)


def test_operation_workspace_rejects_txn_root_in_source_tree(tmp_path):
    path, src = _make_project(tmp_path)
    policy = WorkspacePolicy(txn_root=str(src / "txn"))
    with pytest.raises(PathPolicyError):
        OperationWorkspace.create(
            "op-badroot", policy=policy, source_paths=(str(path),))


def test_workspace_rejects_missing_source_and_bad_suffix(tmp_path):
    policy = _policy(tmp_path)
    ws = OperationWorkspace.create("op-missing", policy=policy)
    with pytest.raises(WorkspaceError):
        ws.stage(str(tmp_path / "absent.prt"))
    other = tmp_path / "note.txt"
    other.write_text("x", encoding="utf-8")
    with pytest.raises(WorkspaceError):
        ws.stage(str(other))
    ws.cleanup()


def test_fingerprint_hint_does_not_replace_sha256():
    fp = Fingerprint(path="x", size=1, mtime_ns=1, sha256="a" * 64)
    other = Fingerprint(path="x", size=1, mtime_ns=1, sha256="b" * 64)
    assert fp.same_hint(other)
    assert not fp.content_matches(other)


def _create_junction(link, target):
    if sys.platform != "win32":
        pytest.skip("junction проверяется только в Windows")
    proc = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True, text=True)
    if proc.returncode != 0:
        pytest.skip("junction не создан в этом окружении")


def _remove_junction(path):
    try:
        if os.path.isdir(path) or os.path.exists(path):
            os.rmdir(str(path))
    except OSError:
        pass


def test_windows_junction_replaced_root_cleanup_refused(tmp_path):
    ws = OperationWorkspace.create("op-jroot", policy=_policy(tmp_path))
    outside = tmp_path / "outside"
    outside.mkdir()
    keep = outside / "keep.txt"
    keep.write_bytes(b"keep")
    shutil.rmtree(ws.root)
    _create_junction(ws.root, outside)
    try:
        with pytest.raises(Exception):
            ws.cleanup()
        assert keep.read_bytes() == b"keep"
        assert os.path.exists(keep)
    finally:
        _remove_junction(ws.root)
    assert keep.read_bytes() == b"keep"


def test_windows_junction_inside_workspace_cleanup_safe(tmp_path):
    path, _ = _make_project(tmp_path)
    ws = OperationWorkspace.create("op-jinside", policy=_policy(tmp_path))
    ws.stage(str(path))
    outside = tmp_path / "outside"
    outside.mkdir()
    keep = outside / "keep.txt"
    keep.write_bytes(b"keep")
    link = os.path.join(ws.root, "evil-link")
    _create_junction(link, outside)
    try:
        ws.cleanup()
        assert not os.path.exists(ws.root)
        assert keep.read_bytes() == b"keep"
        assert not os.path.exists(link)
    finally:
        _remove_junction(link)


def test_windows_junction_inside_publish_dir_rejected(tmp_path):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "a.txt").write_text("A\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_bytes(b"keep")
    link = bundle / "link"
    _create_junction(link, outside)
    try:
        with pytest.raises(PublicationError):
            publish_directory(
                str(bundle), str(tmp_path / "out" / "artifact"),
                token="1234567890abcdef")
        assert (outside / "keep.txt").read_bytes() == b"keep"
        assert not (tmp_path / "out" / "artifact.current.json").exists()
    finally:
        _remove_junction(link)


def test_depth_limit_rejects_publish_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace_mod, "MAX_TREE_DEPTH", 2)
    bundle = tmp_path / "bundle"
    nested = bundle
    for name in ("a", "b", "c"):
        nested = nested / name
        nested.mkdir(parents=True)
    (nested / "file.txt").write_text("x", encoding="utf-8")
    with pytest.raises(PublicationError) as excinfo:
        publish_directory(
            str(bundle), str(tmp_path / "out" / "artifact"),
            token="abcdef0123456789")
    assert "глуб" in str(excinfo.value)
    assert not (tmp_path / "out" / "artifact.current.json").exists()


def test_audit_rejects_windows_traversal_variants(tmp_path):
    allowed = tmp_path / "txn" / "op"
    allowed.mkdir(parents=True)
    bad = [
        r"C:..\outside.txt",
        "C:name",
        r".. \outside.txt",
        r".. .\outside.txt",
        r"a/../.. /outside.txt",
        "prefix ../outside.txt suffix",
        "../" * 2000 + "outside.txt",
        r"..\outside.txt" + "\x00",
    ]
    for value in bad:
        macro = f'f = createfile("{value}", -1);\n'
        findings = audit_macro_outputs(
            macro, allowed_roots=(str(allowed),))
        assert findings, value[:40]

    safe = audit_macro_outputs(
        'f = createfile("sub/../out.txt", -1);\n',
        allowed_roots=(str(allowed),))
    assert safe == ()


def test_audit_project_rejects_windows_traversal_and_fallback(tmp_path):
    allowed = tmp_path / "txn" / "op"
    allowed.mkdir(parents=True)
    project = tmp_path / "model.xprt"
    for value in (
            r".. \outside.txt", r".. .\outside.txt", "C:name",
            "prefix ../outside.txt suffix"):
        project.write_text(
            "<Header><project><page><object>"
            "<property><name>FileName</name>"
            f"<value>{value}</value></property>"
            "</object></page></project></Header>",
            encoding="utf-8")
        findings = audit_project_outputs(
            str(project), allowed_roots=(str(allowed),))
        assert findings, value
        assert any(
            item.kind in ("traversal", "absolute")
            for item in findings), value

    project.write_text(
        "<Header><broken ../outside.txt", encoding="utf-8")
    fallback = audit_project_outputs(
        str(project), allowed_roots=(str(allowed),))
    assert any(item.kind == "traversal" for item in fallback)

    project.write_text(
        "<Header><broken prefix C:/Temp/out.txt", encoding="utf-8")
    fallback_abs = audit_project_outputs(
        str(project), allowed_roots=(str(allowed),))
    assert any(item.kind == "absolute" for item in fallback_abs)


def test_make_writable_skips_symlink_and_hardlink(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("x", encoding="utf-8")
    os.chmod(outside, 0o444)
    link = tmp_path / "link.txt"
    hard = tmp_path / "hard.txt"
    try:
        try:
            os.symlink(outside, link)
        except (OSError, NotImplementedError):
            link = None
        try:
            os.link(outside, hard)
        except OSError:
            hard = None
        if link is not None:
            workspace_mod._make_writable(str(link))
            assert not (os.stat(outside).st_mode & stat.S_IWRITE)
        if hard is not None:
            workspace_mod._make_writable(str(hard))
            assert not (os.stat(outside).st_mode & stat.S_IWRITE)
    finally:
        os.chmod(outside, 0o644)


def test_project_audit_unverifiable_outcomes_fail_closed(tmp_path):
    project = tmp_path / "model.xprt"
    external = "C:/Temp/out.txt"
    project.write_text(
        f"<Header><project><value>{external}</value></project></Header>",
        encoding="utf-8")
    small = workspace_mod.audit_project_outputs_result(
        str(project), max_bytes=32)
    assert small.status == workspace_mod.AUDIT_UNVERIFIABLE
    assert "предел" in small.reason
    with pytest.raises(workspace_mod.ProjectAuditError):
        audit_project_outputs(str(project), max_bytes=32)

    malformed = tmp_path / "broken.xprt"
    malformed.write_text("<Header><project>", encoding="utf-8")
    broken = workspace_mod.audit_project_outputs_result(str(malformed))
    assert broken.status == workspace_mod.AUDIT_UNVERIFIABLE
    with pytest.raises(workspace_mod.ProjectAuditError):
        audit_project_outputs(str(malformed))

    bomb = tmp_path / "bomb.prt"
    header = bytearray(135)
    header[0:4] = (135).to_bytes(4, "little")
    header[8] = 1
    bomb.write_bytes(zlib.compress(
        bytes(header) + b"<Header>" + b"A" * 4096 + b"</Header>", 9))
    bounded = workspace_mod.audit_project_outputs_result(
        str(bomb), max_bytes=512)
    assert bounded.status == workspace_mod.AUDIT_UNVERIFIABLE
    assert "предел" in bounded.reason


def test_publish_directory_rejects_reserved_manifest_name(tmp_path):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / ".publish-manifest.json").write_text(
        "hello", encoding="utf-8")
    with pytest.raises(PublicationError, match="зарезервированное"):
        publish_directory(
            str(bundle), str(tmp_path / "out" / "artifact"),
            token="abcdef0123456789")
    assert not (tmp_path / "out" / "artifact.current.json").exists()

    upper = tmp_path / "bundle-upper"
    upper.mkdir()
    (upper / ".PUBLISH-MANIFEST.JSON").write_text(
        "hello", encoding="utf-8")
    with pytest.raises(PublicationError, match="зарезервированное"):
        publish_directory(
            str(upper), str(tmp_path / "out" / "artifact2"),
            token="abcdef0123456789")


def test_audit_pak_scans_member_contents(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    xml = (
        "<Header><project><value>C:/Temp/out.txt</value></project></Header>"
    )
    header = bytearray(135)
    header[0:4] = (135).to_bytes(4, "little")
    header[8] = 1
    (src / "member.prt").write_bytes(zlib.compress(
        bytes(header) + xml.encode("utf-8")))
    pak = src / "pack.pak"
    pak.write_text(
        "[Form]\nRect.L=0\n[Common]\nRelativePath=1\n"
        "[Files]\nCount=1\n0=member.prt\n[Active]\n0=1\n"
        "[TimeSync]\n0=1\n", encoding="utf-8-sig")
    result = workspace_mod.audit_project_outputs_result(str(pak))
    assert result.status == workspace_mod.AUDIT_FORBIDDEN
    assert any(item.kind == "absolute" for item in result.findings)


def test_audit_pak_rejects_symlink_member_outside(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    outside = tmp_path / "outside.prt"
    header = bytearray(135)
    header[0:4] = (135).to_bytes(4, "little")
    header[8] = 1
    outside.write_bytes(zlib.compress(
        bytes(header) + b"<Header><project><page/></project></Header>"))
    link = src / "member.prt"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlink недоступен")
    pak = src / "pack.pak"
    pak.write_text(
        "[Form]\nRect.L=0\n[Common]\nRelativePath=1\n"
        "[Files]\nCount=1\n0=member.prt\n[Active]\n0=1\n"
        "[TimeSync]\n0=1\n", encoding="utf-8-sig")
    result = workspace_mod.audit_project_outputs_result(str(pak))
    assert result.status == workspace_mod.AUDIT_FORBIDDEN
    assert any(item.kind == "absolute" for item in result.findings)
