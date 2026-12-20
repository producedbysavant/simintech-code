"""Протокол headless-результата: статусы, verified и публичный манифест."""

import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from simintech_api.headless.args import classify_exit_code  # noqa: E402
from simintech_api.headless.protocol import (  # noqa: E402
    HEADLESS_PROTOCOL_VERSION,
    MAX_PUBLIC_MANIFEST_BYTES,
    ArtifactRecord,
    CleanupStatus,
    EffectStatus,
    OperationResult,
    PhaseTimings,
    ProcessStatus,
    PublicationStatus,
    redact_path,
    redact_text,
)


def test_status_enums_and_protocol_version():
    assert HEADLESS_PROTOCOL_VERSION == "simintech-headless/1"
    assert ProcessStatus.COMPLETED.value == "completed"
    assert ProcessStatus.TIMED_OUT.value == "timed_out"
    assert EffectStatus.VERIFIED.value == "verified"
    assert EffectStatus.UNVERIFIED.value == "unverified"
    assert EffectStatus.PARTIAL.value == "partial"
    assert EffectStatus.UNKNOWN.value == "unknown"
    assert PublicationStatus.PUBLISHED.value == "published"
    assert PublicationStatus.PUBLISHED_CLEANUP_FAILED.value == (
        "published_cleanup_failed")
    assert CleanupStatus.CONFIRMED.value == "confirmed"
    assert CleanupStatus.COMPLETE is CleanupStatus.CONFIRMED


def test_rc_zero_without_proof_is_unverified():
    result = OperationResult(
        opid="op1",
        process_status=ProcessStatus.COMPLETED,
        returncode=0,
        effect_status=EffectStatus.UNVERIFIED,
        cleanup_status=CleanupStatus.CONFIRMED,
    )
    assert result.verified is False
    assert result.public_manifest().verified is False
    assert result.blocks_new_writes is False


def test_verified_requires_proven_effect_and_confirmed_cleanup():
    verified = OperationResult(
        opid="op1",
        process_status=ProcessStatus.COMPLETED,
        effect_status=EffectStatus.VERIFIED,
        cleanup_status=CleanupStatus.CONFIRMED,
        publication_status=PublicationStatus.PUBLISHED,
    )
    assert verified.verified is True
    assert verified.blocks_new_writes is False

    no_cleanup = OperationResult(
        opid="op1",
        effect_status=EffectStatus.VERIFIED,
        cleanup_status=CleanupStatus.NOT_REQUIRED,
    )
    assert no_cleanup.verified is True

    unconfirmed = OperationResult(
        opid="op1",
        effect_status=EffectStatus.VERIFIED,
        cleanup_status=CleanupStatus.UNKNOWN,
    )
    assert unconfirmed.verified is False
    assert unconfirmed.blocks_new_writes is True

    incomplete = OperationResult(
        opid="op1",
        effect_status=EffectStatus.VERIFIED,
        cleanup_status=CleanupStatus.INCOMPLETE,
    )
    assert incomplete.verified is False
    assert incomplete.blocks_new_writes is True


def test_partial_and_unknown_block_new_writes():
    for effect in (EffectStatus.PARTIAL, EffectStatus.UNKNOWN):
        result = OperationResult(
            opid="op1",
            effect_status=effect,
            cleanup_status=CleanupStatus.CONFIRMED,
        )
        assert result.verified is False
        assert result.blocks_new_writes is True
        assert result.public_manifest().blocks_new_writes is True

    failed = OperationResult(
        opid="op1",
        effect_status=EffectStatus.FAILED,
        cleanup_status=CleanupStatus.CONFIRMED,
    )
    assert failed.verified is False
    assert failed.blocks_new_writes is False

    publication_unknown = OperationResult(
        opid="op1",
        effect_status=EffectStatus.FAILED,
        publication_status=PublicationStatus.UNKNOWN,
        cleanup_status=CleanupStatus.CONFIRMED,
    )
    assert publication_unknown.blocks_new_writes is True


def test_published_with_cleanup_failure_is_separate_and_blocking():
    result = OperationResult(
        opid="op1",
        effect_status=EffectStatus.VERIFIED,
        publication_status=PublicationStatus.PUBLISHED_CLEANUP_FAILED,
        cleanup_status=CleanupStatus.UNKNOWN,
    )
    assert result.published_with_cleanup_failure is True
    assert result.verified is False
    assert result.blocks_new_writes is True
    manifest = result.public_manifest()
    assert manifest.published_with_cleanup_failure is True
    assert manifest.publication_status == "published_cleanup_failed"


def test_failed_publication_is_not_verified_but_not_blocking():
    result = OperationResult(
        opid="op1",
        effect_status=EffectStatus.VERIFIED,
        publication_status=PublicationStatus.FAILED,
        cleanup_status=CleanupStatus.CONFIRMED,
    )
    assert result.verified is False
    assert result.blocks_new_writes is False


def test_phase_timings_rounding():
    timings = PhaseTimings(prepare_s=0.12345678, run_s=1.5, total_s=2.0)
    data = timings.as_dict()
    assert data["prepare_s"] == 0.123457
    assert data["run_s"] == 1.5
    assert set(data) == {
        "prepare_s", "ready_s", "run_s", "save_s", "exit_s",
        "cleanup_s", "total_s"}


def test_artifact_record_redacted_path():
    artifact = ArtifactRecord(
        path="C:\\Users\\alice\\secret\\model.xprt",
        role="output",
        size=42,
        sha256="a" * 64,
        fresh=True,
        mtime_ns=123,
    )
    assert artifact.redacted().path == "model.xprt"
    assert redact_path("/home/alice/model.prt") == "model.prt"
    assert redact_path("") == ""


def test_redact_text_removes_private_paths():
    text = (
        "ошибка: C:\\Users\\alice\\secret\\model.prt и "
        "/home/alice/work/marker.txt, относительный /saveas ок"
    )
    cleaned = redact_text(text)
    assert "alice" not in cleaned
    assert "Users" not in cleaned
    assert "/home" not in cleaned
    assert "<path>" in cleaned
    assert "/saveas" in cleaned


def test_public_manifest_contains_protocol_fields_and_hashes():
    result = OperationResult(
        opid="op-1",
        request_id="req-7",
        revision_before="rev-a",
        revision_after="rev-b",
        method="cli_headless",
        context="copy",
        build="2.26.6.23",
        process_status=ProcessStatus.CRASHED,
        effect_status=EffectStatus.VERIFIED,
        publication_status=PublicationStatus.PUBLISHED,
        cleanup_status=CleanupStatus.CONFIRMED,
        pid=4242,
        start_time=1234.5,
        job_id="job:0x64",
        returncode=-1073741819,
        exit_info=classify_exit_code(0xC0000005),
        timings=PhaseTimings(prepare_s=0.1, run_s=2.0, total_s=2.2),
        expected_artifacts=(
            ArtifactRecord(
                path="/tmp/op/expected.xprt",
                role="expected",
                size=0,
                sha256="",
                fresh=False,
            ),
        ),
        artifacts=(
            ArtifactRecord(
                path="/tmp/op/result.xprt",
                role="output",
                size=100,
                sha256="b" * 64,
                fresh=True,
                mtime_ns=99,
            ),
        ),
        confirmed_actions=("saved output.xprt",),
        warnings=("предупреждение",),
    )
    manifest = result.public_manifest()
    data = manifest.to_dict()
    assert data["protocol_version"] == "simintech-headless/1"
    assert data["opid"] == "op-1"
    assert data["request_id"] == "req-7"
    assert data["revision_before"] == "rev-a"
    assert data["revision_after"] == "rev-b"
    assert data["method"] == "cli_headless"
    assert data["context"] == "copy"
    assert data["build"] == "2.26.6.23"
    assert data["pid"] == 4242
    assert data["start_time"] == 1234.5
    assert data["job_id"] == "job:0x64"
    assert data["returncode"] == -1073741819
    assert data["exit_code"] == 0xC0000005
    assert data["exit_name"] == "access_violation"
    assert data["exit_crash"] is True
    assert data["exit_ok"] is False
    assert data["timings"]["run_s"] == 2.0
    assert data["expected_artifacts"][0]["path"] == "expected.xprt"
    assert data["artifacts"][0]["path"] == "result.xprt"
    assert data["artifacts"][0]["sha256"] == "b" * 64
    assert data["artifacts"][0]["fresh"] is True
    assert data["verified"] is True

    parsed = json.loads(manifest.to_json())
    assert parsed["opid"] == "op-1"
    assert isinstance(manifest.to_json(indent=2), str)


def test_public_manifest_has_no_private_paths_or_macro_text():
    result = OperationResult(
        opid="op-private",
        method="cli_headless",
        context="C:\\Users\\alice\\project.prt",
        error="ошибка в /home/alice/secret/project.prt",
        warnings=(
            "marker C:\\Users\\alice\\AppData\\marker.txt стар",
            "/home/alice/secret/warn.log",
        ),
        confirmed_actions=("write /home/alice/secret/out.prt",),
        artifacts=(
            ArtifactRecord(
                path="/home/alice/secret/out.prt", role="output",
                size=1, sha256="c" * 64, fresh=True),
        ),
    )
    manifest = result.public_manifest()
    text = manifest.to_json()
    assert "alice" not in text
    assert "Users" not in text
    assert "AppData" not in text
    assert "/home/" not in text
    assert "secret" not in text
    assert manifest.artifacts[0]["path"] == "out.prt"
    assert "<path>" in text
    data = manifest.to_dict()
    assert "model_text" not in data
    assert "macro_text" not in data


def test_public_manifest_is_bounded_by_size():
    result = OperationResult(
        opid="op-big",
        error="ошибка " * 5000,
        warnings=tuple(f"предупреждение {i} " + "x" * 100 for i in range(500)),
        confirmed_actions=tuple(f"действие {i} " + "y" * 100 for i in range(500)),
        artifacts=tuple(
            ArtifactRecord(
                path=f"/tmp/op/file_{i}.xprt", role="output",
                size=i, sha256="d" * 64, fresh=True)
            for i in range(200)
        ),
    )
    manifest = result.public_manifest()
    payload = manifest.to_json().encode("utf-8")
    assert len(payload) <= MAX_PUBLIC_MANIFEST_BYTES
    assert manifest.truncated is True
    parsed = json.loads(payload.decode("utf-8"))
    assert parsed["truncated"] is True
    assert parsed["opid"] == "op-big"

    small = result.public_manifest(max_bytes=700)
    small_json = small.to_json().encode("utf-8")
    assert len(small_json) <= 700
    assert small.truncated is True


def test_manifest_request_id_is_redacted_and_bounded():
    private = "/private/secret/request-1"
    long_id = "r" * 300
    for value in (private, long_id):
        result = OperationResult(opid="op-req", request_id=value)
        data = result.public_manifest().to_dict()
        assert "private" not in data["request_id"]
        assert "secret" not in data["request_id"]
        assert len(data["request_id"]) <= 128


def test_sanitize_request_id_keeps_safe_and_hashes_unsafe():
    from simintech_api.headless.protocol import sanitize_request_id

    assert sanitize_request_id("req_7.safe-id") == "req_7.safe-id"
    assert sanitize_request_id("") == ""
    unsafe = (
        "user request with spaces",
        "folder\\secret\\file",
        "C:\\Users\\private\\id",
        "name;rm -rf /",
        "путь/к/файлу",
    )
    for value in unsafe:
        cleaned = sanitize_request_id(value)
        assert cleaned.startswith("req-")
        assert len(cleaned) == 36
        assert cleaned == sanitize_request_id(value)
        for fragment in ("secret", "private", "user", "folder", "путь"):
            assert fragment not in cleaned
    assert len(sanitize_request_id("r" * 300)) <= 128


def test_manifest_from_result_matches_public_manifest():
    result = OperationResult(
        opid="op2",
        effect_status=EffectStatus.VERIFIED,
        cleanup_status=CleanupStatus.CONFIRMED,
    )
    direct = result.public_manifest()
    cls = type(direct).from_result(result)
    assert direct.to_dict() == cls.to_dict()
