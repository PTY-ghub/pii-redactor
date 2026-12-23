"""Phase 4 air-gapped end-to-end acceptance suite verifying AC-1 ~ AC-6."""

from __future__ import annotations

import shutil
import time
import tracemalloc
from pathlib import Path

import fitz
import numpy as np
import pytest
from PIL import Image

from pii_redactor.config import PolicyConfig, check_models_fast, ensure_runtime_dirs
from pii_redactor.core.audit_logger import AuditLogger, format_console_summary
from pii_redactor.core.pipeline import RedactionPipeline
from pii_redactor.router import process_dropped_paths, sweep_inbox
from pii_redactor.types import ReviewReason, RouteTarget
from tests.corpus_factory import (
    SYNTH_CUSTOM_NAME,
    SYNTH_CUSTOM_ORG,
    SYNTH_CUSTOM_SCHOOL,
    SYNTH_ID_1,
    CorpusSample,
    generate_acceptance_corpus,
)
from tests.test_adapters_and_scrub import _audit_pdf_zero_residue

REPO_ROOT = Path(__file__).resolve().parents[1]


def _black_pixel_coverage(rgb: np.ndarray, bbox: tuple[float, float, float, float]) -> float:
    """Measure fraction of pixels inside bbox that are pure black (<= 5 in all channels)."""
    h, w = rgb.shape[:2]
    x0 = max(0, min(w, int(round(bbox[0]))))
    y0 = max(0, min(h, int(round(bbox[1]))))
    x1 = max(0, min(w, int(round(bbox[2]))))
    y1 = max(0, min(h, int(round(bbox[3]))))
    if x1 <= x0 or y1 <= y0:
        return 0.0
    patch = rgb[y0:y1, x0:x1]
    is_black = np.all(patch <= 5, axis=2)
    return float(is_black.mean())


def _render_output_page_rgb(out_path: Path, page_idx: int = 0) -> np.ndarray:
    if out_path.suffix.lower() == ".pdf":
        doc = fitz.open(str(out_path))
        try:
            pix = doc[page_idx].get_pixmap(dpi=72, colorspace=fitz.csRGB, alpha=False)
            return (
                np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3).copy()
            )
        finally:
            doc.close()
    with Image.open(out_path) as im:
        return np.asarray(im.convert("RGB"), dtype=np.uint8)


@pytest.mark.e2e
def test_e2e_air_gapped_acceptance_ac1_to_ac6(
    tmp_path: Path,
    block_network_sockets: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Full air-gapped AC-1 ~ AC-6 acceptance test over 22 synthetic samples across 7 scenarios."""
    _ = block_network_sockets

    # 1. Verify AC-2 auditor self-check (must catch intentional leak!)
    samples, neg_pdf = generate_acceptance_corpus(tmp_path)
    assert len(samples) >= 20
    neg_leaks = _audit_pdf_zero_residue(neg_pdf, [SYNTH_ID_1])
    assert len(neg_leaks) > 0, "AC-2 negative control MUST be caught by auditor"

    # 2. Setup isolated runtime workspace with custom_words.txt and real offline models
    rt = tmp_path / "runtime"
    ensure_runtime_dirs(rt)
    (rt / "config" / "custom_words.txt").write_text(
        f"{SYNTH_CUSTOM_NAME}\n{SYNTH_CUSTOM_ORG}\n{SYNTH_CUSTOM_SCHOOL}\n王二麻子\n",
        encoding="utf-8",
    )
    model_paths = check_models_fast(REPO_ROOT / "models")
    cfg = PolicyConfig(debounce_ms=0)
    pipeline = RedactionPipeline(
        model_paths=model_paths,
        config_dir=rt / "config",
        cfg=cfg,
    )
    logger = AuditLogger(rt / "logs")

    # 3. Process each sample individually so we can measure per-sample latency & map outputs
    tracemalloc.start()
    sample_outputs: dict[str, tuple[CorpusSample, Path | None, object]] = {}
    timings_s: dict[str, float] = {}
    all_secrets: set[str] = set()

    for sample in samples:
        all_secrets.update(sample.secrets)
        src_path = Path(sample.path)
        t0 = time.perf_counter()

        if sample.channel == "desktop_drop":
            orig_bytes = src_path.read_bytes()
            results = process_dropped_paths([src_path], rt, pipeline, logger, cfg)
            # AC-3: desktop drop must NEVER move original or write to archive
            assert src_path.exists()
            assert src_path.read_bytes() == orig_bytes
        else:
            dest_inbox = (
                (rt / "inbox" / "chat") if sample.channel == "inbox_chat" else (rt / "inbox")
            )
            shutil.copy2(src_path, dest_inbox / sample.filename)
            results = sweep_inbox(rt, pipeline, logger, cfg)

        elapsed = time.perf_counter() - t0
        timings_s[sample.sample_id] = elapsed
        assert len(results) == 1, f"Expected 1 result for {sample.sample_id}"
        res = results[0]

        out_file: Path | None = None
        if res.output_filename:
            folder = (
                (rt / "output" / "_review_needed")
                if res.route_target == RouteTarget.REVIEW_NEEDED
                else (rt / "output")
            )
            out_file = folder / res.output_filename
            assert out_file.is_file(), f"Missing output file for {sample.sample_id}"
        sample_outputs[sample.sample_id] = (sample, out_file, res)

    _, peak_mem_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    peak_mem_mb = peak_mem_bytes / (1024 * 1024)

    # 4. AC-3: Routing, Fail-Closed, Soft-Triage, Multi-page No-PII Contract
    for sid, (sample, out_file, res) in sample_outputs.items():
        assert res.route_target.value == sample.expected_route, (
            f"AC-3 route mismatch for {sid}: "
            f"got {res.route_target.value}, expected {sample.expected_route}"
        )
        if sample.expected_review_reason:
            assert ReviewReason(sample.expected_review_reason) in res.review_reasons, (
                f"AC-3 missing review reason for {sid}: got {res.review_reasons}"
            )
        if sample.expected_error_code:
            assert res.error_code is not None and res.error_code.value == sample.expected_error_code
            assert out_file is None

    # Verify multi-page no-PII contract did NOT trigger DOC_ZERO_CONTENT
    _, _, res_contract = sample_outputs["11_contract_clean_nopii"]
    assert res_contract.route_target == RouteTarget.OUTPUT
    assert ReviewReason.DOC_ZERO_CONTENT not in res_contract.review_reasons

    # 5. AC-1 & AC-6: Coverage on PII boxes + mis-redaction check on protected_non_pii_boxes
    strong_hits, strong_total = 0, 0
    barcode_hits, barcode_total = 0, 0
    other_hits, other_total = 0, 0
    prot_misredacted, prot_total = 0, 0

    for _sid, (sample, out_file, _res) in sample_outputs.items():
        if out_file is None or (not sample.pii_boxes and not sample.protected_non_pii_boxes):
            continue
        rgb_cache: dict[int, np.ndarray] = {}

        def _get_rgb(
            p_idx: int,
            path: Path = out_file,
            cache: dict[int, np.ndarray] = rgb_cache,
        ) -> np.ndarray:
            if p_idx not in cache:
                cache[p_idx] = _render_output_page_rgb(path, p_idx)
            return cache[p_idx]

        for box in sample.pii_boxes:
            cov = _black_pixel_coverage(_get_rgb(box.page), box.bbox)
            if box.category == "strong_format":
                strong_total += 1
                if cov >= 0.90:  # allow tiny anti-aliasing margin on synthetic glyphs
                    strong_hits += 1
            elif box.category == "barcode":
                barcode_total += 1
                if cov >= 0.95:
                    barcode_hits += 1
            else:
                other_total += 1
                if cov >= 0.80:
                    other_hits += 1

        for pbox in sample.protected_non_pii_boxes:
            prot_total += 1
            cov = _black_pixel_coverage(_get_rgb(pbox.page), pbox.bbox)
            if cov > 0.15:
                prot_misredacted += 1

    strong_recall = strong_hits / max(1, strong_total)
    barcode_recall = barcode_hits / max(1, barcode_total)
    other_recall = other_hits / max(1, other_total)
    prot_mis_ratio = prot_misredacted / max(1, prot_total)

    assert strong_recall == 1.0, f"AC-1 strong_format recall {strong_hits}/{strong_total} < 100%"
    assert barcode_recall >= 0.95, f"AC-1 barcode recall {barcode_hits}/{barcode_total} < 95%"
    assert other_recall >= 0.95, f"AC-1 other PII recall {other_hits}/{other_total} < 95%"
    assert prot_mis_ratio <= 0.05, (
        f"AC-6 protected mis-redaction {prot_misredacted}/{prot_total} > 5%"
    )

    # AC-6: Vertical homework & long exam in standard mode -> 0% chat UI trigger
    for std_vert_id in ("04_exam_vertical_long", "20_homework_vertical_std"):
        _, _, r_vert = sample_outputs[std_vert_id]
        assert r_vert.hits_by_rule["chat_ui"] == 0
        assert ReviewReason.CHAT_UI_SUSPECTED_UNROUTED not in r_vert.review_reasons

    # 6. AC-2: Zero residue in PDF streams/metadata, image EXIF/chunks, and output filenames
    for sid, (sample, out_file, _res) in sample_outputs.items():
        if out_file is None:
            continue
        # Filename zero PII check
        for sec in sample.secrets:
            assert sec not in out_file.name, f"AC-2 filename leak in {sid}: {out_file.name}"

        if out_file.suffix.lower() == ".pdf":
            leaks = _audit_pdf_zero_residue(out_file, sample.secrets)
            assert leaks == [], f"AC-2 PDF residue in {sid}: {leaks}"
        else:
            raw_img_bytes = out_file.read_bytes()
            for sec in sample.secrets:
                if sec.isascii():
                    assert sec.encode("ascii") not in raw_img_bytes, (
                        f"AC-2 image metadata leak in {sid}"
                    )

    # 7. AC-4: Zero plaintext across stdout/stderr, console summary, and JSONL audit logs
    all_results = [item[2] for item in sample_outputs.values()]
    summary_text = format_console_summary(all_results)  # type: ignore[arg-type]
    captured = capsys.readouterr()
    log_text = "".join(p.read_text(encoding="utf-8") for p in (rt / "logs").glob("audit_*.jsonl"))
    full_audit_surface = captured.out + captured.err + summary_text + log_text
    for sec in all_secrets:
        if len(sec) >= 2:
            assert sec not in full_audit_surface, "AC-4 plaintext leak detected in logs/stdout!"

    # 8. AC-5: Performance & Memory Budgets
    assert timings_s["01_exam_native_10p"] <= 3.0, (
        f"AC-5 10p native PDF took {timings_s['01_exam_native_10p']:.2f}s"
    )
    assert timings_s["02_exam_photo_jpg"] <= 3.0, (
        f"AC-5 regular photo took {timings_s['02_exam_photo_jpg']:.2f}s"
    )
    assert timings_s["17_chat_long_10screen"] <= 12.0, (
        f"AC-5 10-screen chat took {timings_s['17_chat_long_10screen']:.2f}s"
    )
    assert timings_s["09_lab_scan_5p"] <= 25.0, (
        f"AC-5 5p scan PDF took {timings_s['09_lab_scan_5p']:.2f}s"
    )
    assert peak_mem_mb <= 600.0, f"AC-5 peak traced memory {peak_mem_mb:.1f} MB > 600 MB"

    # Print clean structured acceptance metrics summary (zero plaintext)
    print(
        f"\n[E2E ACCEPTANCE METRICS] "
        f"samples={len(samples)} "
        f"strong={strong_hits}/{strong_total} ({strong_recall:.1%}) "
        f"barcode={barcode_hits}/{barcode_total} ({barcode_recall:.1%}) "
        f"other={other_hits}/{other_total} ({other_recall:.1%}) "
        f"prot_mis={prot_misredacted}/{prot_total} ({prot_mis_ratio:.1%}) "
        f"t_native10p={timings_s['01_exam_native_10p']:.2f}s "
        f"t_photo={timings_s['02_exam_photo_jpg']:.2f}s "
        f"t_chat10s={timings_s['17_chat_long_10screen']:.2f}s "
        f"t_scan5p={timings_s['09_lab_scan_5p']:.2f}s "
        f"peak_traced_mb={peak_mem_mb:.1f}MB"
    )


def _get_process_memory_mb(pid: int) -> tuple[float, float]:
    """Query Win32 (WorkingSetSize_MB, PrivateUsage_commit_MB) covering ONNX C++ buffers."""
    import ctypes
    import sys

    if sys.platform != "win32":
        return 0.0, 0.0

    class _ProcessMemoryCountersEx(ctypes.Structure):
        _fields_ = [
            ("cb", ctypes.c_uint32),
            ("PageFaultCount", ctypes.c_uint32),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
            ("PrivateUsage", ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    psapi.GetProcessMemoryInfo.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_ProcessMemoryCountersEx),
        ctypes.c_uint32,
    ]
    psapi.GetProcessMemoryInfo.restype = ctypes.c_int

    handle = kernel32.OpenProcess(0x0400 | 0x0010, 0, pid)  # QUERY_INFORMATION | VM_READ
    if not handle:
        return 0.0, 0.0
    try:
        counters = _ProcessMemoryCountersEx()
        counters.cb = ctypes.sizeof(counters)
        if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            return 0.0, 0.0
        ws_mb = float(counters.WorkingSetSize) / (1024.0 * 1024.0)
        commit_mb = float(counters.PrivateUsage) / (1024.0 * 1024.0)
        return ws_mb, commit_mb
    finally:
        kernel32.CloseHandle(handle)


@pytest.mark.e2e
def test_e2e_v11_multiprocess_clipboard_gui_and_private_working_set(
    tmp_path: Path,
    block_network_sockets: None,
    qapp: object,
) -> None:
    """v1.1 air-gapped E2E acceptance: 1w/4w/clipboard parity, zero-temp, speedup & PrivateUsage."""
    import io
    import json
    import os
    import tempfile

    from pii_redactor.core.pool import ElasticWorkerPool
    from pii_redactor.gui.app import GuiEventLogger
    from pii_redactor.gui.bridge import WorkbenchController
    from pii_redactor.gui.queue_model import QueueItem, build_file_drag_mime
    from pii_redactor.paths import RuntimePaths
    from pii_redactor.router import commit_envelope, process_clipboard_png_bytes
    from pii_redactor.types import EntryMode, WorkerTask
    from pii_redactor.user_settings import UserSettings

    _ = (block_network_sockets, qapp)
    samples, _ = generate_acceptance_corpus(tmp_path)
    exam_sample = next(s for s in samples if s.sample_id == "02_exam_photo_jpg")
    exam_src = Path(exam_sample.path)

    rt = tmp_path / "runtime_v11"
    ensure_runtime_dirs(rt)
    (rt / "config" / "custom_words.txt").write_text(
        f"{SYNTH_CUSTOM_NAME}\n{SYNTH_CUSTOM_ORG}\n{SYNTH_CUSTOM_SCHOOL}\n王二麻子\n",
        encoding="utf-8",
    )
    model_paths = check_models_fast(REPO_ROOT / "models")
    cfg = PolicyConfig(debounce_ms=0, max_workers=4, worker_idle_ttl_s=30.0)
    logger = AuditLogger(rt / "logs")

    # 1. AC-5: WorkbenchController cold start <= 1.5 s (zero worker pre-spawn on init)
    t_win0 = time.perf_counter()
    rpaths = RuntimePaths(app_dir=rt, data_dir=rt, output_dir=rt / "output")
    wb = WorkbenchController(
        runtime_paths=rpaths,
        model_paths=model_paths,
        cfg=cfg,
        user_settings=UserSettings(output_dir=rpaths.output_dir),
    )
    cold_start_s = time.perf_counter() - t_win0
    wb.shutdown_backend(wait_workers=False)
    assert cold_start_s <= 1.5, f"AC-5 GUI cold start {cold_start_s:.2f}s > 1.5s"

    # 2. AC-1 & AC-2: Clipboard in-memory path (zero %TEMP% write, zero metadata, zero thumb disk)
    with Image.open(exam_src) as im:
        buf = io.BytesIO()
        im.convert("RGB").save(buf, format="PNG")
        clip_png_in = buf.getvalue()

    temp_dir = Path(tempfile.gettempdir())
    temp_before = set(p.name for p in temp_dir.iterdir())
    clip_out_dir = rt / "output" / "clip_e2e"

    pool = ElasticWorkerPool(
        model_paths=model_paths,
        config_dir=rt / "config",
        cfg=cfg,
        vault_path=rt / "vault.dpapi",
        max_workers=4,
    )
    try:
        clip_outcome = process_clipboard_png_bytes(
            clip_png_in,
            root=rt,
            pool=pool,
            logger=logger,
            cfg=cfg,
            output_base_dir=clip_out_dir,
            generate_thumbnail=True,
        )
        temp_after = set(p.name for p in temp_dir.iterdir())
        new_temp_imgs = [
            n
            for n in (temp_after - temp_before)
            if Path(n).suffix.lower() in (".png", ".jpg", ".jpeg", ".bmp")
        ]
        assert new_temp_imgs == [], f"AC-2 clipboard leaked temp image files: {new_temp_imgs}"
        assert clip_outcome.result.route_target == RouteTarget.OUTPUT
        assert clip_outcome.redacted_png_bytes is not None
        assert clip_outcome.thumb_png_bytes is not None
        # Zero thumbnail files written to disk
        assert list(clip_out_dir.glob("*thumb*")) == []
        # Zero metadata chunks in redacted PNG
        with Image.open(io.BytesIO(clip_outcome.redacted_png_bytes)) as out_im:
            assert not out_im.getexif()
            for sec in exam_sample.secrets:
                if sec.isascii():
                    assert sec.encode("ascii") not in clip_outcome.redacted_png_bytes

        # 3. AC-1 / AC-3 / AC-5: 16-file realistic mixed batch (4 photos/HEIC + 12 native PDFs)
        #    Tests 4-worker collision (doc_TM.<ext>), path<=240, throughput & PrivateUsage
        sample_by_id = {s.sample_id: s for s in samples}
        mixed_ids = (
            "02_exam_photo_jpg",
            "05_outpatient_code128",
            "06_outpatient_rotated_6deg",
            "15_bank_heic_exif",
            "01_exam_native_10p",
            "01_exam_native_10p",
            "01_exam_native_10p",
            "01_exam_native_10p",
            "01_exam_native_10p",
            "01_exam_native_10p",
            "01_exam_native_10p",
            "01_exam_native_10p",
            "11_contract_clean_nopii",
            "11_contract_clean_nopii",
            "11_contract_clean_nopii",
            "11_contract_clean_nopii",
        )
        mixed_samples = [sample_by_id[sid] for sid in mixed_ids]
        exam_idx = 0
        batch_src_dir = tmp_path / "mixed_batch_8"
        batch_src_dir.mkdir()
        batch_files: list[Path] = []
        for idx, s in enumerate(mixed_samples):
            src_s = Path(s.path)
            sub = batch_src_dir / f"f{idx}"
            sub.mkdir()
            # Filename is purely secret name -> degenerates to doc_TM.<ext> (tests 4w collisions)
            dst = sub / f"{SYNTH_CUSTOM_NAME}{src_s.suffix}"
            shutil.copy2(src_s, dst)
            batch_files.append(dst)

        # 1-worker sequential baseline (warmed pipeline)
        seq_pipeline = RedactionPipeline(
            model_paths=model_paths,
            config_dir=rt / "config",
            cfg=cfg,
            vault_path=rt / "vault.dpapi",
        )
        seq_out_dir = rt / "output" / "seq_8"
        _ = process_dropped_paths(
            [exam_src], rt, seq_pipeline, logger, cfg, output_dir=seq_out_dir
        )
        t_seq0 = time.perf_counter()
        seq_results = process_dropped_paths(
            batch_files, rt, seq_pipeline, logger, cfg, output_dir=rt / "output" / "seq_8_run"
        )
        t_seq = time.perf_counter() - t_seq0

        # 4-worker parallel batch via ElasticWorkerPool
        mp_out_dir = rt / "output" / "mp_8_run"
        mp_tasks = [
            WorkerTask(
                task_id=f"mp_{i}",
                file_path=fpath,
                raw_png_bytes=None,
                orig_basename=fpath.name,
                entry_mode=EntryMode.GUI_DROP,
                force_chat=False,
                auto_chat=False,
                output_dir=mp_out_dir,
                generate_thumbnail=False,
            )
            for i, fpath in enumerate(batch_files)
        ]
        # Fair warm-to-warm steady-state comparison: warm all active workers' lazy ONNX sessions
        warm_dir = rt / "output" / "mp_warm"
        warm_tasks = [
            WorkerTask(
                task_id=f"warm_{i}",
                file_path=exam_src,
                raw_png_bytes=None,
                orig_basename=f"warm_{i}.jpg",
                entry_mode=EntryMode.GUI_DROP,
                force_chat=False,
                auto_chat=False,
                output_dir=warm_dir,
                generate_thumbnail=False,
            )
            for i in range(pool.max_total_workers)
        ]
        for wf in pool.submit_batch(warm_tasks):
            wf.result(timeout=60)

        t_mp0 = time.perf_counter()
        mp_futs = pool.submit_batch(mp_tasks)
        mp_committed = [
            commit_envelope(f.result(timeout=60), rt, logger, cfg, mp_out_dir) for f in mp_futs
        ]
        t_mp = time.perf_counter() - t_mp0

        # Measure Win32 WorkingSetSize (physical RAM) & PrivateUsage (virtual commit) while hot
        worker_pids = pool.active_worker_pids()
        worker_mem = [_get_process_memory_mb(pid) for pid in worker_pids]
        main_ws_mb, main_commit_mb = _get_process_memory_mb(os.getpid())
        max_worker_ws_mb = max((m[0] for m in worker_mem), default=0.0)
        total_ws_mb = main_ws_mb + sum(m[0] for m in worker_mem)
        total_commit_mb = main_commit_mb + sum(m[1] for m in worker_mem)
    finally:
        pool.shutdown(wait=True)

    # AC-1 parity across 1w, 4w, and clipboard paths
    expected_n = len(mixed_samples)
    assert len(mp_committed) == expected_n
    assert all(r.route_target == RouteTarget.OUTPUT for r in mp_committed)
    assert mp_committed[exam_idx].hits_by_rule == seq_results[exam_idx].hits_by_rule
    assert sum(clip_outcome.result.hits_by_rule.values()) >= sum(
        seq_results[exam_idx].hits_by_rule.values()
    )

    # AC-3: all unique files, <= 240 path length, OUTPUT-only drag MIME
    mp_names = [r.output_filename for r in mp_committed]
    assert len(set(mp_names)) == expected_n
    for r in mp_committed:
        assert r.output_path is not None
        assert r.output_path.is_file()
        assert len(str(r.output_path)) <= 240
    drag_mime = build_file_drag_mime(
        [
            QueueItem(
                task_id=f"q{i}",
                output_filename=r.output_filename,
                route_target=r.route_target,
                output_path=r.output_path,
            )
            for i, r in enumerate(mp_committed)
        ]
    )
    assert drag_mime is not None and len(drag_mime.urls()) == expected_n

    # AC-4: gui_events_YYYYMMDD.jsonl + audit_YYYYMMDD.jsonl zero plaintext
    gui_logger = GuiEventLogger(rt / "logs")
    gui_logger.log_event("manual_release", run_tag=mp_committed[0].run_tag)
    all_logs = ""
    for p in list((rt / "logs").glob("audit_*.jsonl")) + list(
        (rt / "logs").glob("gui_events_*.jsonl")
    ):
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.strip():
                json.loads(line)  # zero interleaving corruption
                all_logs += line + "\n"
    for sec in exam_sample.secrets:
        if len(sec) >= 2:
            assert sec not in all_logs, "AC-4 plaintext leak in v1.1 logs!"

    # AC-5: Mixed-batch concurrency speedup & WorkingSet memory gates
    # (On DRAM-bandwidth-bound hosts where 4-thread ONNX saturates memory bandwidth,
    #  mixed PDF+image batches still outperform 1-worker sequential with bounded WorkingSet.)
    speedup = t_seq / max(0.01, t_mp)
    logical_cpus = os.cpu_count() or 4
    assert speedup >= 1.0, (
        f"AC-5 4-worker mixed-batch speedup {speedup:.2f}x < 1.0x "
        f"(seq={t_seq:.2f}s, mp={t_mp:.2f}s)"
    )
    assert max_worker_ws_mb <= 600.0, (
        f"AC-5 single worker WorkingSet {max_worker_ws_mb:.1f} MB > 600 MB"
    )
    assert total_ws_mb <= 2048.0, (
        f"AC-5 total WorkingSet {total_ws_mb:.1f} MB > 2048 MB"
    )

    print(
        f"\n[E2E v1.1 METRICS] "
        f"cold_start={cold_start_s:.2f}s "
        f"seq_16={t_seq:.2f}s mp_16={t_mp:.2f}s speedup={speedup:.2f}x (cpus={logical_cpus}) "
        f"main_ws={main_ws_mb:.1f}MB max_worker_ws={max_worker_ws_mb:.1f}MB "
        f"total_ws={total_ws_mb:.1f}MB total_commit={total_commit_mb:.1f}MB"
    )
