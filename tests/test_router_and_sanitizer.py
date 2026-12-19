"""Phase 1 unit tests: filename allowlist, archive guard, Win32 lock, routing, and audit."""

from __future__ import annotations

import ctypes
import hashlib
import json
import sys
from pathlib import Path
from typing import BinaryIO

import pytest

from pii_redactor.config import PolicyConfig, check_models_fast, verify_models_strict
from pii_redactor.core.audit_logger import AuditLogger, format_console_summary
from pii_redactor.core.filename_sanitizer import build_archive_name, build_safe_filename
from pii_redactor.router import (
    SweepLockBusyError,
    acquire_sweep_lock,
    allocate_batch_output_dir,
    process_dropped_paths,
    sweep_inbox,
)
from pii_redactor.types import (
    AuditPlaintextLeakError,
    ChatUiMode,
    EntryMode,
    ErrorCode,
    JobResult,
    ModelIntegrityError,
    ProcessOutcome,
    RedactionError,
    ReviewReason,
    RouteTarget,
    SkipReason,
)


class _FakeProcessor:
    """Deterministic stub implementing DocumentProcessor for Phase 1 routing tests."""

    def __init__(
        self,
        *,
        route_target: RouteTarget = RouteTarget.OUTPUT,
        out_ext: str | None = None,
        review_reasons: list[ReviewReason] | None = None,
        raise_error: Exception | None = None,
        forbidden_tokens: set[str] | None = None,
    ) -> None:
        self.route_target = route_target
        self.out_ext = out_ext
        self.review_reasons = review_reasons or []
        self.raise_error = raise_error
        self.forbidden_tokens = forbidden_tokens or set()
        self.seen_force_chat: list[bool] = []
        self.seen_auto_chat: list[bool | None] = []

    def process_stream(
        self,
        *,
        stream: BinaryIO,
        input_ext: str,
        run_tag: str,
        input_sha256_prefix: str,
        entry_mode: EntryMode,
        force_chat: bool,
        tmp_output_path: Path,
        auto_chat: bool | None = None,
    ) -> ProcessOutcome:
        self.seen_force_chat.append(force_chat)
        self.seen_auto_chat.append(auto_chat)
        data = stream.read()
        if self.raise_error is not None:
            # Write partial tmp to verify router cleans up .tmp on error
            tmp_output_path.write_bytes(b"partial")
            raise self.raise_error

        tmp_output_path.write_bytes(b"REDACTED:" + data)
        result = JobResult(
            run_tag=run_tag,
            input_sha256_prefix=input_sha256_prefix,
            input_ext=input_ext,
            output_filename=None,
            entry_mode=entry_mode,
            route_target=self.route_target,
            review_reasons=list(self.review_reasons),
            page_count=1,
            per_page_mode=["native_redact"],
            chat_ui_mode=ChatUiMode.EXPLICIT if force_chat else ChatUiMode.NONE,
        )
        return ProcessOutcome(
            result=result,
            out_ext=self.out_ext or input_ext,
            forbidden_tokens=set(self.forbidden_tokens),
        )


def test_build_safe_filename_scrubbed_orig_tm_and_fallback() -> None:
    tag = "20261212_143022_128_a1b2"
    # Clean original filename preserved verbatim + _TM
    name0 = build_safe_filename("2026年度体检报告_终版.pdf", tag, ".pdf")
    assert name0 == "2026年度体检报告_终版_TM.pdf"

    # Known sensitive word & strong-format PII stripped from filename + _TM
    name1 = build_safe_filename(
        "欧阳小明_13800138000_2026体检报告.pdf",
        tag,
        ".pdf",
        redact_terms={"欧阳小明"},
    )
    assert name1 == "2026体检报告_TM.pdf"
    assert "欧阳小明" not in name1
    assert "13800138000" not in name1

    # Valid ID card stripped from filename + _TM
    name2 = build_safe_filename("11010519491231002X_银行回单.jpg", tag, ".jpg")
    assert name2 == "银行回单_TM.jpg"

    # If entire stem was a sensitive word, fall back safely to doc_TM.<ext>
    name3 = build_safe_filename("欧阳小明.HEIC", tag, ".png", redact_terms={"欧阳小明"})
    assert name3 == "doc_TM.png"

    # Already ends with _TM -> do not double-append
    name4 = build_safe_filename("体检报告_TM.pdf", tag, ".pdf")
    assert name4 == "体检报告_TM.pdf"


def test_build_archive_name_truncates_long_path_to_240(tmp_path: Path) -> None:
    archive_dir = tmp_path / "archive"
    archive_dir.mkdir()
    long_name = "敏感姓名_" + ("超长文件名片段" * 40) + ".pdf"
    dest = build_archive_name(archive_dir, "20261212_143022_128_a1b2", long_name, max_path_len=240)
    assert len(str(dest)) <= 240
    assert dest.suffix == ".pdf"
    assert dest.name.startswith("20261212_143022_128_a1b2_")


def test_same_second_three_submissions_preserve_all_archives_and_sha256(
    runtime_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = PolicyConfig(debounce_ms=0)
    logger = AuditLogger(runtime_root / "logs")
    processor = _FakeProcessor()
    payload = b"%PDF-1.4 sample content for 3x same-ms submission"
    expected_sha = hashlib.sha256(payload).hexdigest()

    # Force identical millisecond timestamp to stress deterministic _01/_02 collision suffixes
    monkeypatch.setattr(
        "pii_redactor.router._make_run_tag",
        lambda sha: f"20261212_143022_128_{sha[:4]}",
    )

    for _ in range(3):
        (runtime_root / "inbox" / "张三_体检报告.pdf").write_bytes(payload)
        results = sweep_inbox(runtime_root, processor, logger, cfg)
        assert len(results) == 1
        assert results[0].route_target == RouteTarget.OUTPUT

    archived = sorted((runtime_root / "archive").iterdir())
    outputs = sorted(p for p in (runtime_root / "output").iterdir() if p.is_file())
    assert len(archived) == 3
    assert len(outputs) == 3
    for arch_file in archived:
        assert hashlib.sha256(arch_file.read_bytes()).hexdigest() == expected_sha


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 exclusive lock test")
def test_external_exclusive_lock_is_skipped_without_partial_output(runtime_root: Path) -> None:
    cfg = PolicyConfig(debounce_ms=0)
    logger = AuditLogger(runtime_root / "logs")
    processor = _FakeProcessor()
    locked_file = runtime_root / "inbox" / "李四_合同.pdf"
    locked_file.write_bytes(b"%PDF-1.4 locked payload")

    # Open with dwShareMode=0 (exclusive lock) via Win32 CreateFileW
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = ctypes.c_void_p
    handle = kernel32.CreateFileW(
        str(locked_file),
        0xC0000000,  # GENERIC_READ | GENERIC_WRITE
        0,  # no sharing
        None,
        3,  # OPEN_EXISTING
        0x80,
        None,
    )
    assert handle not in (None, ctypes.c_void_p(-1).value)
    try:
        results = sweep_inbox(runtime_root, processor, logger, cfg)
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(handle))

    assert len(results) == 1
    assert results[0].route_target == RouteTarget.SKIPPED
    assert results[0].skip_reason == SkipReason.SKIP_FILE_LOCKED
    assert locked_file.exists()
    assert [p for p in (runtime_root / "output").iterdir() if p.is_file()] == []


def test_sweep_mutex_blocks_concurrent_instance(runtime_root: Path) -> None:
    with acquire_sweep_lock(runtime_root / "logs"):
        with pytest.raises(SweepLockBusyError):
            with acquire_sweep_lock(runtime_root / "logs"):
                pass


def test_fail_closed_routes_inbox_to_failed_and_cleans_tmp(runtime_root: Path) -> None:
    cfg = PolicyConfig(debounce_ms=0)
    logger = AuditLogger(runtime_root / "logs")
    processor = _FakeProcessor(raise_error=RedactionError(ErrorCode.ERR_PDF_ENCRYPTED))
    src = runtime_root / "inbox" / "绝密姓名_银行流水.pdf"
    src.write_bytes(b"encrypted bytes")

    results = sweep_inbox(runtime_root, processor, logger, cfg)
    assert len(results) == 1
    assert results[0].route_target == RouteTarget.FAILED
    assert results[0].error_code == ErrorCode.ERR_PDF_ENCRYPTED
    assert not src.exists()
    assert len(list((runtime_root / "failed").iterdir())) == 1
    # Zero output and zero .tmp leftovers
    assert [p for p in (runtime_root / "output").iterdir() if p.is_file()] == []
    review_dir = runtime_root / "output" / "_review_needed"
    assert not review_dir.exists() or list(review_dir.iterdir()) == []


def test_desktop_drop_keeps_original_untouched_and_zero_plaintext_on_failure(
    runtime_root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = PolicyConfig(debounce_ms=0)
    logger = AuditLogger(runtime_root / "logs")
    desktop_dir = tmp_path / "desktop"
    desktop_dir.mkdir()
    secret_name = "独孤求败_440101199001011234_体检报告.pdf"
    orig_file = desktop_dir / secret_name
    orig_file.write_bytes(b"corrupt pdf data")

    processor = _FakeProcessor(raise_error=RedactionError(ErrorCode.ERR_IMAGE_CORRUPT))
    results = process_dropped_paths([orig_file], runtime_root, processor, logger, cfg)

    captured = capsys.readouterr()
    summary = format_console_summary(results)
    combined_text = captured.out + captured.err + summary

    assert orig_file.exists()
    assert list((runtime_root / "archive").iterdir()) == []
    assert list((runtime_root / "failed").iterdir()) == []
    assert "独孤求败" not in combined_text
    assert "440101199001011234" not in combined_text

    log_files = list((runtime_root / "logs").glob("audit_*.jsonl"))
    assert len(log_files) == 1
    log_text = log_files[0].read_text(encoding="utf-8")
    assert "独孤求败" not in log_text
    assert "440101199001011234" not in log_text
    parsed = json.loads(log_text.strip())
    assert parsed["error_code"] == "ERR_IMAGE_CORRUPT"


def test_audit_logger_guard_blocks_plaintext_leak(runtime_root: Path) -> None:
    logger = AuditLogger(runtime_root / "logs")
    bad_result = JobResult(
        run_tag="20261212_143022_128_a1b2",
        input_sha256_prefix="a1b2c3d4",
        input_ext=".pdf",
        output_filename="泄露姓名_20261212.pdf",
        entry_mode=EntryMode.INBOX_SWEEP,
        route_target=RouteTarget.OUTPUT,
    )
    with pytest.raises(AuditPlaintextLeakError):
        logger.record(bad_result, forbidden_tokens={"泄露姓名"})


def test_inbox_chat_sets_force_chat_and_review_needed_routing(runtime_root: Path) -> None:
    cfg = PolicyConfig(debounce_ms=0)
    logger = AuditLogger(runtime_root / "logs")
    processor = _FakeProcessor(
        route_target=RouteTarget.REVIEW_NEEDED,
        review_reasons=[ReviewReason.HEADER_OR_PAGE_LOW_OCR_CONF],
    )
    (runtime_root / "inbox" / "chat" / "群聊_聊天截图.png").write_bytes(b"fake png")
    results = sweep_inbox(runtime_root, processor, logger, cfg)
    assert processor.seen_force_chat == [True]
    assert results[0].route_target == RouteTarget.REVIEW_NEEDED
    assert results[0].chat_ui_mode == ChatUiMode.EXPLICIT
    assert len(list((runtime_root / "output" / "_review_needed").iterdir())) == 1


def test_model_check_fast_and_strict(tmp_path: Path) -> None:
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    files = {
        "ocr_det": "det.onnx",
        "ocr_rec": "rec.onnx",
        "ocr_cls": "cls.onnx",
        "ocr_keys": "keys.txt",
        "face_yunet": "yunet.onnx",
    }
    manifest_models: dict[str, dict[str, str]] = {}
    for key, fname in files.items():
        content = f"dummy-{key}".encode()
        (models_dir / fname).write_bytes(content)
        manifest_models[key] = {"file": fname, "sha256": hashlib.sha256(content).hexdigest()}

    (models_dir / "manifest.json").write_text(
        json.dumps({"schema_version": 1, "models": manifest_models}),
        encoding="utf-8",
    )

    paths = check_models_fast(models_dir)
    assert paths.face_yunet.name == "yunet.onnx"
    verify_models_strict(models_dir)

    # Corrupt one model and verify strict check fails
    (models_dir / "yunet.onnx").write_bytes(b"tampered")
    with pytest.raises(ModelIntegrityError):
        verify_models_strict(models_dir)


def test_batch_output_dir_nested_folder_and_realtime_callbacks(
    runtime_root: Path, tmp_path: Path
) -> None:
    src_folder = tmp_path / "2026体检资料"
    nested = src_folder / "检验单"
    nested.mkdir(parents=True)
    (src_folder / "报告1.pdf").write_bytes(b"%PDF-1.4 one")
    (nested / "化验2.png").write_bytes(b"png two")

    batch_dir = allocate_batch_output_dir(runtime_root, source_paths=[src_folder])
    assert batch_dir.name == "2026体检资料_TM"
    assert batch_dir.is_dir()

    started: list[tuple[int, int, str]] = []
    finished: list[int] = []
    results = process_dropped_paths(
        [src_folder],
        runtime_root,
        _FakeProcessor(),
        AuditLogger(runtime_root / "logs"),
        PolicyConfig(debounce_ms=0),
        output_dir=batch_dir,
        on_file_start=lambda i, n, ext: started.append((i, n, ext)),
        on_file_done=lambda i, n, _r, _dt: finished.append(i),
    )

    assert len(results) == 2
    assert started == [(1, 2, ".pdf"), (2, 2, ".png")]
    assert finished == [1, 2]
    assert (batch_dir / "报告1_TM.pdf").is_file()
    assert (batch_dir / "检验单" / "化验2_TM.png").is_file()


def test_allocate_batch_output_dir_scrubs_vault_secret_from_folder_name(
    runtime_root: Path, tmp_path: Path
) -> None:
    src_folder = tmp_path / "张三的体检资料"
    src_folder.mkdir(parents=True)
    batch_dir = allocate_batch_output_dir(
        runtime_root,
        source_paths=[src_folder],
        redact_terms={"张三"},
    )
    assert "张三" not in batch_dir.name
    assert batch_dir.name.endswith("_TM")
    assert batch_dir.is_dir()

