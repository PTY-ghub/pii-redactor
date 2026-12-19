"""Phase 1 multiprocessing tests: dual-pool concurrency, single-writer commit, hot reload."""

from __future__ import annotations

import io
import json
import os
import pickle
import signal
import sys
import time
from pathlib import Path

import fitz
import pytest
from PIL import Image, ImageDraw

from pii_redactor.config import PolicyConfig, check_models_fast
from pii_redactor.core.audit_logger import AuditLogger
from pii_redactor.core.pool import ElasticWorkerPool
from pii_redactor.core.secret_vault import add_vault_words, save_vault
from pii_redactor.router import (
    commit_envelope,
    expand_dropped_paths,
    process_clipboard_png_bytes,
)
from pii_redactor.types import (
    CommitEnvelope,
    EntryMode,
    JobResult,
    RouteTarget,
    WorkerTask,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MODELS_DIR = PROJECT_ROOT / "models"


def _make_simple_pdf(path: Path, text: str) -> None:
    doc = fitz.open()
    page = doc.new_page(width=400, height=200)
    page.insert_text((36, 80), text, fontsize=14)
    doc.save(str(path))
    doc.close()


def _make_simple_png_bytes(width: int = 240, height: int = 120) -> bytes:
    img = Image.new("RGB", (width, height), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle((10, 10, width - 10, height - 10), outline=(40, 40, 40), width=2)
    draw.text((24, 48), "Phone: 13800138000", fill=(0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        kernel32.GetExitCodeProcess.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(0x1000, 0, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_uint32(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def test_expand_dropped_paths_prunes_protected_dirs(runtime_root: Path) -> None:
    src = runtime_root / "drop_src"
    (src / "docs").mkdir(parents=True)
    (src / "output").mkdir(parents=True)
    (src / "archive").mkdir(parents=True)
    (src / "failed").mkdir(parents=True)
    (src / ".venv").mkdir(parents=True)
    (src / "samples").mkdir(parents=True)

    keep = src / "docs" / "ok.pdf"
    keep.write_bytes(b"%PDF-1.4")
    (src / "output" / "skip1.pdf").write_bytes(b"x")
    (src / "archive" / "skip2.pdf").write_bytes(b"x")
    (src / "failed" / "skip3.pdf").write_bytes(b"x")
    (src / ".venv" / "skip4.pdf").write_bytes(b"x")
    (src / "samples" / "skip5.pdf").write_bytes(b"x")

    expanded = expand_dropped_paths([src], root=runtime_root)
    assert [p for p, _ in expanded] == [keep]
    assert expanded[0][1] == Path("docs")


def test_commit_envelope_truncates_long_path_and_preserves_output_on_archive_error(
    runtime_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = PolicyConfig()
    logger = AuditLogger(runtime_root / "logs")
    out_dir = runtime_root / "output" / "batch_long"
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp_file = out_dir / ".test_long.tmp"
    tmp_file.write_bytes(b"clean-pdf-bytes")

    src_inbox = runtime_root / "inbox" / "orig_doc.pdf"
    src_inbox.write_bytes(b"raw")

    deep_subdir = tuple("深层嵌套业务目录名称片段" for _ in range(10))
    long_stem = "体检报告超长业务文件名称" * 10
    env = CommitEnvelope(
        result=JobResult(
            run_tag="20261213_120000_001_abcd",
            input_sha256_prefix="abcd1234",
            input_ext=".pdf",
            output_filename=None,
            entry_mode=EntryMode.INBOX_SWEEP,
            route_target=RouteTarget.OUTPUT,
            page_count=1,
        ),
        safe_stem=long_stem,
        out_ext=".pdf",
        tmp_path=tmp_file,
        rel_subdir_safe=deep_subdir,
    )

    def _boom(*_args: object, **_kwargs: object) -> Path:
        raise PermissionError("Simulated archive lock")

    monkeypatch.setattr("pii_redactor.router._move_with_retry", _boom)
    warnings: list[str] = []
    res = commit_envelope(
        env,
        runtime_root,
        logger,
        cfg,
        out_dir,
        source_path=src_inbox,
        on_archive_warning=warnings.append,
    )
    assert res.route_target == RouteTarget.OUTPUT
    assert res.output_path is not None
    assert res.output_path.is_file()
    assert len(str(res.output_path)) <= 240
    assert res.output_filename == res.output_path.name
    assert res.output_path.name.endswith("_TM.pdf")
    # Archive error must keep committed output and emit non-plaintext warning
    assert len(warnings) == 1
    assert "20261213_120000_001_abcd" in warnings[0]
    assert "orig_doc.pdf" not in warnings[0]


def test_four_worker_concurrent_collisions_zero_overwrite_and_zero_plaintext_ipc(
    runtime_root: Path, block_network_sockets: None
) -> None:
    _ = block_network_sockets
    model_paths = check_models_fast(MODELS_DIR)
    cfg = PolicyConfig(debounce_ms=0, max_workers=4, worker_idle_ttl_s=2.0)
    logger = AuditLogger(runtime_root / "logs")
    vault_path = runtime_root / "vault.dpapi"
    secret_name = "绝密测试人名"
    save_vault(vault_path, [secret_name], [])

    out_dir = runtime_root / "output" / "mp_batch"
    out_dir.mkdir(parents=True, exist_ok=True)
    src_dir = runtime_root / "src_files"
    src_dir.mkdir(parents=True, exist_ok=True)

    tasks: list[WorkerTask] = []
    for idx in range(8):
        sub = src_dir / f"d{idx}"
        sub.mkdir()
        # Every file's stem is purely the secret name -> degenerates to doc_TM.pdf
        pdf_path = sub / f"{secret_name}.pdf"
        _make_simple_pdf(pdf_path, f"Report #{idx} for 1380013800{idx}")
        tasks.append(
            WorkerTask(
                task_id=f"t{idx}",
                file_path=pdf_path,
                raw_png_bytes=None,
                orig_basename=pdf_path.name,
                entry_mode=EntryMode.GUI_DROP,
                force_chat=False,
                auto_chat=True,
                output_dir=out_dir,
                rel_subdir=None,
                generate_thumbnail=True,
            )
        )

    pool = ElasticWorkerPool(
        model_paths=model_paths,
        config_dir=runtime_root / "config",
        cfg=cfg,
        vault_path=vault_path,
        max_workers=4,
        idle_ttl_s=1.0,
    )
    try:
        futures = pool.submit_batch(tasks)
        committed: list[JobResult] = []
        for fut in futures:
            env = fut.result(timeout=60)
            # IPC boundary zero-plaintext check
            raw_ipc = pickle.dumps(env)
            assert secret_name.encode("utf-8") not in raw_ipc
            assert b"1380013800" not in raw_ipc
            assert env.thumb_png_bytes is not None
            assert env.thumb_png_bytes.startswith(b"\x89PNG")
            res = commit_envelope(env, runtime_root, logger, cfg, out_dir)
            committed.append(res)
    finally:
        pool.shutdown(wait=True)

    assert len(committed) == 8
    out_names = [r.output_filename for r in committed]
    assert len(set(out_names)) == 8
    disk_files = sorted(p.name for p in out_dir.iterdir() if p.is_file())
    assert sorted(n for n in out_names if n is not None) == disk_files
    assert "doc_TM.pdf" in disk_files
    assert "doc_TM_01.pdf" in disk_files
    assert "doc_TM_07.pdf" in disk_files

    # JSONL zero interleaving and zero plaintext
    log_files = list((runtime_root / "logs").glob("audit_*.jsonl"))
    assert len(log_files) == 1
    lines = [ln for ln in log_files[0].read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 8
    for ln in lines:
        parsed = json.loads(ln)
        assert "output_path" not in parsed
        assert secret_name not in ln


def test_warm_worker_hot_reloads_vault_same_pid_and_burst_idle_ttl_recycles(
    runtime_root: Path, block_network_sockets: None
) -> None:
    _ = block_network_sockets
    model_paths = check_models_fast(MODELS_DIR)
    cfg = PolicyConfig(debounce_ms=0, max_workers=4, worker_idle_ttl_s=0.4)
    vault_path = runtime_root / "vault.dpapi"
    save_vault(vault_path, ["初始词条甲"], [])

    pool = ElasticWorkerPool(
        model_paths=model_paths,
        config_dir=runtime_root / "config",
        cfg=cfg,
        vault_path=vault_path,
        max_workers=4,
        idle_ttl_s=0.4,
    )
    try:
        # 1. Warm C1 first task (clipboard PNG triggers OCR lazy load)
        out_dir = runtime_root / "output" / "clip_test"
        logger = AuditLogger(runtime_root / "logs")
        png_bytes = _make_simple_png_bytes()
        clip_out = process_clipboard_png_bytes(
            png_bytes,
            root=runtime_root,
            pool=pool,
            logger=logger,
            cfg=cfg,
            output_base_dir=out_dir,
            generate_thumbnail=True,
        )
        assert clip_out.result.route_target == RouteTarget.OUTPUT
        assert clip_out.redacted_png_bytes is not None
        assert clip_out.thumb_png_bytes is not None

        diag1 = pool.submit_diagnostic("warm").result(timeout=30)
        assert diag1["ocr_loaded"] is True
        assert diag1["custom_word_count"] == 1
        pid1 = diag1["pid"]
        ocr_id1 = diag1["ocr_engine_id"]

        # 2. Update vault.dpapi -> next task in warm C1 reloads wordlist without recreating ONNX
        time.sleep(0.05)
        add_vault_words(vault_path, ["HotReloadSecretToken"], target="custom")
        pdf_path = runtime_root / "hot.pdf"
        _make_simple_pdf(pdf_path, "HotReloadSecretToken 13800138000")
        env2 = pool.submit_single(
            WorkerTask(
                task_id="hot1",
                file_path=pdf_path,
                raw_png_bytes=None,
                orig_basename="hot.pdf",
                entry_mode=EntryMode.GUI_DROP,
                force_chat=False,
                auto_chat=False,
                output_dir=out_dir,
            )
        ).result(timeout=30)
        assert env2.result.hits_by_rule["custom_word"] >= 1
        diag2 = pool.submit_diagnostic("warm").result(timeout=30)
        assert diag2["pid"] == pid1
        assert diag2["ocr_engine_id"] == ocr_id1
        assert diag2["custom_word_count"] == 2

        # 3. Burst pool spawns and recycles after idle TTL, then cleanly re-spawns
        if pool.max_total_workers > 1:
            _ = pool.submit_diagnostic("burst").result(timeout=30)
            assert pool.status_snapshot().burst_workers > 0
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and pool.status_snapshot().burst_workers > 0:
                time.sleep(0.1)
            assert pool.status_snapshot().burst_workers == 0
            # Re-submit after recycle must not raise RuntimeError
            diag_re = pool.submit_diagnostic("burst").result(timeout=30)
            assert diag_re["initialized"] is True

        # 4. BrokenProcessPool recovery: kill warm worker PID and verify pool self-heals
        assert isinstance(pid1, int)
        os.kill(pid1, signal.SIGTERM)
        time.sleep(0.3)
        diag_recovered = pool.submit_diagnostic("warm").result(timeout=30)
        assert diag_recovered["initialized"] is True
        assert diag_recovered["pid"] != pid1

        # 5. Track live PIDs before shutdown(wait=False) to verify zero orphans
        pids_before = pool.active_worker_pids()
        assert len(pids_before) >= 1
    finally:
        pool.shutdown(wait=False, timeout_s=1.0)

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and any(_is_pid_alive(p) for p in pids_before):
        time.sleep(0.1)
    assert not any(_is_pid_alive(p) for p in pids_before)


def test_dynamic_work_stealing_eliminates_modulo_straggler_and_cancels_cleanly(
    runtime_root: Path, block_network_sockets: None
) -> None:
    _ = block_network_sockets
    model_paths = check_models_fast(MODELS_DIR)
    cfg = PolicyConfig(debounce_ms=0, max_workers=4, worker_idle_ttl_s=2.0)
    out_dir = runtime_root / "output" / "steal_test"
    out_dir.mkdir(parents=True, exist_ok=True)

    # Create 6 lightweight native PDFs
    tasks: list[WorkerTask] = []
    for idx in range(6):
        pdf_path = runtime_root / f"steal_{idx}.pdf"
        _make_simple_pdf(pdf_path, f"WorkStealing #{idx} 1380013800{idx}")
        tasks.append(
            WorkerTask(
                task_id=f"ws_{idx}",
                file_path=pdf_path,
                raw_png_bytes=None,
                orig_basename=pdf_path.name,
                entry_mode=EntryMode.GUI_DROP,
                force_chat=False,
                auto_chat=False,
                output_dir=out_dir,
            )
        )

    # 1. Verify dynamic work-stealing completes all tasks cleanly across warm + burst slots
    pool = ElasticWorkerPool(
        model_paths=model_paths,
        config_dir=runtime_root / "config",
        cfg=cfg,
        vault_path=runtime_root / "vault_steal.dpapi",
        max_workers=4,
        idle_ttl_s=2.0,
    )
    try:
        futs = pool.submit_batch(tasks)
        assert len(futs) == 6
        results = [f.result(timeout=60) for f in futs]
        assert all(env.result.route_target == RouteTarget.OUTPUT for env in results)
        assert pool.status_snapshot().in_flight_count == 0
    finally:
        pool.shutdown(wait=True)

    # 2. Verify shutdown(wait=False) cancels undispatched pending futures and leaves zero orphans
    pool2 = ElasticWorkerPool(
        model_paths=model_paths,
        config_dir=runtime_root / "config",
        cfg=cfg,
        vault_path=runtime_root / "vault_steal2.dpapi",
        max_workers=1,
        idle_ttl_s=2.0,
    )
    pids_before: list[int] = []
    try:
        # With max_workers=1, task 0 dispatches immediately; tasks 1..5 stay in _pending_batch
        futs2 = pool2.submit_batch(tasks)
        assert pool2.status_snapshot().in_flight_count >= 5
        pids_before = pool2.active_worker_pids()
        pool2.shutdown(wait=False, timeout_s=1.0)
        assert pool2.status_snapshot().in_flight_count == 0
        cancelled_count = sum(1 for f in futs2 if f.cancelled())
        assert cancelled_count >= 1
    finally:
        pool2.shutdown(wait=False, timeout_s=1.0)

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and any(_is_pid_alive(p) for p in pids_before):
        time.sleep(0.1)
    assert not any(_is_pid_alive(p) for p in pids_before)

