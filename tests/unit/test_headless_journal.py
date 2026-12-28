"""Журнал операций: намерение, итог, сверка и редактированный манифест."""

import json
import os
import sys
from dataclasses import replace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

import pytest  # noqa: E402

from simintech_api.headless.errors import (  # noqa: E402
    JournalError,
    ReconciliationRequiredError,
)
from simintech_api.headless.journal import (  # noqa: E402
    JournalRecord,
    OperationIntent,
    OperationJournal,
    default_journal_root,
)
from simintech_api.headless.protocol import (  # noqa: E402
    ArtifactRecord,
    CleanupStatus,
    EffectStatus,
    OperationResult,
    ProcessStatus,
    PublicationStatus,
)


def _intent(opid="op-1", **kwargs):
    data = dict(
        opid=opid,
        request_id="req-1",
        method="convert_project",
        context="convert_project:model.prt",
        revision_before="a" * 64,
        build="build-1",
        started_at=1000.0,
        owner_pid=123,
        workspace_id=opid,
        source_name="model.prt",
        target_name="out.xprt",
        modifying=True,
        macro_sha256="b" * 64,
        macro_bytes=128,
        expected_artifacts=(
            ArtifactRecord(path="/private/tree/out.xprt",
                           role="converted_output"),
        ),
        parameters={"target": "out.xprt"},
    )
    data.update(kwargs)
    return OperationIntent(**data)


def _result(opid="op-1", **kwargs):
    defaults = dict(
        opid=opid,
        request_id="req-1",
        revision_before="a" * 64,
        revision_after="c" * 64,
        method="convert_project",
        context="convert_project:model.prt",
        build="build-1",
        process_status=ProcessStatus.COMPLETED,
        effect_status=EffectStatus.VERIFIED,
        publication_status=PublicationStatus.PUBLISHED,
        cleanup_status=CleanupStatus.CONFIRMED,
        returncode=0,
        artifacts=(
            ArtifactRecord(path="/private/tree/out.xprt",
                           role="converted_output", size=10,
                           sha256="d" * 64, fresh=True),
        ),
        confirmed_actions=("published",),
        error="",
        warnings=(),
    )
    defaults.update(kwargs)
    return OperationResult(**defaults)


def test_default_journal_root_uses_localappdata(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    monkeypatch.delenv("SIMINTECH_TXN_ROOT", raising=False)
    root = default_journal_root()
    assert root == str(tmp_path / "Local" / "simintech-mcp" / "txn")


def test_intent_written_atomically_with_fsync(tmp_path, monkeypatch):
    calls = []
    real_fsync = os.fsync

    def counting_fsync(fd):
        calls.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", counting_fsync)
    journal = OperationJournal(str(tmp_path / "journal"))
    path = journal.write_intent(_intent("op-fsync"))
    assert calls, "fsync должен вызываться при записи намерения"
    assert os.path.isfile(path)
    files = os.listdir(os.path.dirname(path))
    assert all(not name.endswith(".tmp") for name in files)
    loaded = journal.load_intent("op-fsync")
    assert loaded is not None
    assert loaded.method == "convert_project"
    assert loaded.macro_sha256 == "b" * 64


def test_record_roundtrip_and_manifest_redaction(tmp_path):
    journal = OperationJournal(str(tmp_path / "journal"))
    intent = _intent("op-redact")
    journal.write_intent(intent)
    private = "/very/private/project/tree/out.xprt"
    macro_secret = "initialization secret_macro_body end;"
    result = _result(
        "op-redact",
        context=f"convert {private}",
        error=f"ошибка в {private}",
        warnings=(f"предупреждение {private}",),
        artifacts=(
            ArtifactRecord(
                path=private, role="converted_output", size=10,
                sha256="e" * 64, fresh=True),
        ),
        expected_artifacts=(
            ArtifactRecord(path=private, role="converted_output"),
        ),
    )
    record = journal.finish(result, intent=intent)
    assert record.verified is True
    assert record.opid == "op-redact"
    assert record.effect_status == "verified"
    assert record.publication_status == "published"
    assert record.intent_sha256 == intent.digest()
    raw = open(
        journal.result_path("op-redact"), encoding="utf-8").read()
    assert private not in raw
    assert private not in record.error
    assert macro_secret not in raw
    assert record.manifest["opid"] == "op-redact"
    assert record.manifest["artifacts"][0]["path"] == "out.xprt"
    assert len(journal.public_manifest("op-redact")["artifacts"]) == 1


def test_intent_before_result_and_pending_block(tmp_path):
    journal = OperationJournal(str(tmp_path / "journal"))
    journal.write_intent(_intent("op-pending"))
    assert journal.pending_opids() == ("op-pending",)
    state = journal.reconciliation_state()
    assert state.required is True
    assert state.blocks_new_writes is True
    assert state.state == "required"
    assert "op-pending" in state.incomplete_opids
    assert "op-pending" in state.unknown_outcomes
    assert state.auto_retry_allowed is False
    with pytest.raises(ReconciliationRequiredError):
        journal.write_intent(_intent("op-next"))
    read_only = _intent("op-read", modifying=False)
    assert journal.write_intent(read_only).endswith("intent.json")


def test_partial_and_unknown_block_new_writes(tmp_path):
    journal = OperationJournal(str(tmp_path / "journal"))
    for opid, effect, publication, cleanup in (
            ("op-partial", EffectStatus.PARTIAL,
             PublicationStatus.NOT_PUBLISHED, CleanupStatus.CONFIRMED),
            ("op-unknown", EffectStatus.UNKNOWN,
             PublicationStatus.UNKNOWN, CleanupStatus.UNKNOWN),
            ("op-cleanup", EffectStatus.VERIFIED,
             PublicationStatus.NOT_PUBLISHED, CleanupStatus.INCOMPLETE)):
        journal.write_intent(
            _intent(opid), check_reconciliation=False)
        journal.finish(_result(
            opid, effect_status=effect, publication_status=publication,
            cleanup_status=cleanup))
    state = journal.reconciliation_state()
    assert state.blocks_new_writes is True
    assert set(state.blocked_opids) == {
        "op-partial", "op-unknown", "op-cleanup"}
    assert "op-unknown" in state.unknown_outcomes
    assert state.auto_retry_allowed is False
    assert journal.can_auto_retry("op-unknown") is False
    assert journal.can_auto_retry("op-partial") is False
    with pytest.raises(ReconciliationRequiredError):
        journal.write_intent(_intent("op-blocked"))


def test_published_with_cleanup_failure_is_explicit(tmp_path):
    journal = OperationJournal(str(tmp_path / "journal"))
    journal.write_intent(_intent("op-pubfail"))
    journal.finish(_result(
        "op-pubfail",
        publication_status=PublicationStatus.PUBLISHED_CLEANUP_FAILED,
        cleanup_status=CleanupStatus.INCOMPLETE,
    ))
    record = journal.load_record("op-pubfail")
    assert record is not None
    assert record.published_with_cleanup_failure is True
    assert record.blocks_new_writes is True
    state = journal.reconciliation_state()
    assert state.published_with_cleanup_failure == ("op-pubfail",)
    assert state.unknown_outcomes == ("op-pubfail",)
    assert state.blocks_new_writes is True
    assert journal.can_auto_retry("op-pubfail") is False


def test_corrupted_result_blocks_until_reconciled(tmp_path):
    journal = OperationJournal(str(tmp_path / "journal"))
    journal.write_intent(_intent("op-corrupt"))
    result_path = journal.result_path("op-corrupt")
    os.makedirs(os.path.dirname(result_path), exist_ok=True)
    with open(result_path, "w", encoding="utf-8") as handle:
        handle.write("{broken")
    state = journal.reconciliation_state()
    assert state.blocks_new_writes is True
    assert "op-corrupt" in state.unknown_outcomes
    with pytest.raises(JournalError):
        journal.load_record("op-corrupt")
    reconciled = journal.reconcile(
        "op-corrupt", resolution="файл повреждён, сверено вручную",
        checked_paths=["out.xprt"])
    assert reconciled.blocks_new_writes is False


def test_reconcile_requires_evidence_and_unblocks(tmp_path):
    journal = OperationJournal(str(tmp_path / "journal"))
    journal.write_intent(_intent("op-reconcile"))
    journal.finish(_result(
        "op-reconcile", effect_status=EffectStatus.UNKNOWN,
        publication_status=PublicationStatus.UNKNOWN,
        cleanup_status=CleanupStatus.UNKNOWN))
    with pytest.raises(JournalError):
        journal.reconcile("op-reconcile", resolution="")
    with pytest.raises(ReconciliationRequiredError):
        journal.reconcile("op-reconcile", resolution="проверено")
    state = journal.reconcile(
        "op-reconcile",
        resolution="процесс завершён, файлы проверены",
        ownership_verified=True,
        checked_paths=["out.xprt"],
    )
    assert state.blocks_new_writes is False
    assert state.state == "clean"
    record = journal.load_record("op-reconcile")
    assert record is not None
    assert record.reconciled is True
    assert journal.can_auto_retry("op-reconcile") is True
    assert journal.write_intent(_intent("op-after")).endswith("intent.json")


def test_duplicate_intent_and_result_without_intent(tmp_path):
    journal = OperationJournal(str(tmp_path / "journal"))
    journal.write_intent(_intent("op-dup"))
    journal.finish(_result("op-dup"))
    with pytest.raises(JournalError):
        journal.write_intent(_intent("op-dup"))
    record = JournalRecord.from_result(_result("op-no-intent"))
    with pytest.raises(JournalError):
        journal.write_record(record)
    path = journal.write_record(record, check_intent=False)
    assert os.path.isfile(path)


def test_status_fields_block_even_with_false_flag(tmp_path):
    journal = OperationJournal(str(tmp_path / "journal"))
    cases = (
        ("op-partial-raw", dict(
            effect_status=EffectStatus.PARTIAL,
            publication_status=PublicationStatus.NOT_PUBLISHED,
            cleanup_status=CleanupStatus.CONFIRMED)),
        ("op-pub-unknown", dict(
            effect_status=EffectStatus.VERIFIED,
            publication_status=PublicationStatus.UNKNOWN,
            cleanup_status=CleanupStatus.CONFIRMED)),
        ("op-clean-unknown", dict(
            effect_status=EffectStatus.VERIFIED,
            publication_status=PublicationStatus.NOT_PUBLISHED,
            cleanup_status=CleanupStatus.INCOMPLETE)),
    )
    for opid, kwargs in cases:
        journal.write_intent(_intent(opid), check_reconciliation=False)
        record = JournalRecord.from_result(_result(opid, **kwargs))
        record = replace(record, blocks_new_writes=False)
        journal.write_record(record)
    state = journal.reconciliation_state()
    assert state.blocks_new_writes is True
    assert state.required is True
    assert {item[0] for item in cases} <= set(state.blocked_opids)
    assert all(not journal.can_auto_retry(opid)
               for opid, _ in cases)
    with pytest.raises(ReconciliationRequiredError):
        journal.write_intent(_intent("op-after-raw"))


def test_intent_redacts_paths_and_metadata_fields(tmp_path):
    journal = OperationJournal(str(tmp_path / "journal"))
    intent = OperationIntent(
        opid="op-meta",
        context="/private/work/model.prt",
        source_name="/private/work/model.prt",
        target_name="/private/out/model.xprt",
        parameters={"path": "/private/work/model.prt"},
    )
    path = journal.write_intent(intent)
    text = open(path, encoding="utf-8").read()
    assert "/private/work" not in text
    assert "/private/out" not in text
    data = json.loads(text)
    assert data["source_name"] == "model.prt"
    assert data["target_name"] == "model.xprt"
    assert data["modifying"] is True


def test_request_id_is_redacted_and_bounded_in_intent_and_record(tmp_path):
    journal = OperationJournal(str(tmp_path / "journal"))
    private = "/private/secret/request-xyz"
    long_id = "x" * 300
    intent = OperationIntent(
        opid="op-req-id", request_id=private, method="convert_project")
    assert "private" not in intent.request_id
    assert "secret" not in intent.request_id
    path = journal.write_intent(intent)
    raw = open(path, encoding="utf-8").read()
    assert "private" not in raw
    assert "secret" not in raw
    loaded = journal.load_intent("op-req-id")
    assert loaded is not None and len(loaded.request_id) <= 128

    result = _result("op-req-id", request_id=long_id)
    record = journal.finish(result, intent=intent)
    assert len(record.request_id) <= 128
    assert len(record.manifest["request_id"]) <= 128
    assert "private" not in open(
        journal.result_path("op-req-id"), encoding="utf-8").read()


def test_journal_operation_dirs_and_custom_clock(tmp_path):
    journal = OperationJournal(
        str(tmp_path / "journal"), clock=lambda: 42.0)
    assert journal.operation_dir("op-time") == str(
        tmp_path / "journal" / "op-time")
    journal.write_intent(_intent("op-ok"))
    journal.finish(_result("op-ok"))
    state = journal.reconciliation_state()
    assert state.required is False
    assert state.blocks_new_writes is False
    assert state.auto_retry_allowed is True
    assert journal.list_opids() == ("op-ok",)


def test_concurrent_begin_same_opid_writes_intent_once(tmp_path):
    import threading

    root = str(tmp_path / "journal")
    barrier = threading.Barrier(2)
    outcomes = []

    def worker(index):
        journal = OperationJournal(root)
        barrier.wait(timeout=5.0)
        try:
            journal.begin(OperationIntent(
                opid="op-race", method="run_macro", context=f"w{index}"))
        except Exception as exc:                               # noqa: BLE001
            outcomes.append(("error", exc))
        else:
            outcomes.append(("ok", None))

    threads = [
        threading.Thread(target=worker, args=(index,))
        for index in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10.0)
    assert [item[0] for item in outcomes].count("ok") == 1
    errors = [item[1] for item in outcomes if item[0] == "error"]
    assert len(errors) == 1
    from simintech_api.headless.errors import ReconciliationRequiredError

    assert isinstance(errors[0], (JournalError, ReconciliationRequiredError))
    loaded = OperationJournal(root).load_intent("op-race")
    assert loaded is not None
    assert loaded.context in ("w0", "w1")
