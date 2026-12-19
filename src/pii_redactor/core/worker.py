"""Spawn worker process initializer, stateless compute runner, and post-redaction thumbnailer.

This module MUST NOT import PySide6, numpy, or cv2 at module top level so Windows
`multiprocessing` spawn workers stay GUI-free and apply OMP_NUM_THREADS before native
library initialization.
"""

from __future__ import annotations

import ctypes
import gc
import hashlib
import io
import json
import os
import sys
import uuid
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

if TYPE_CHECKING:
    from pii_redactor.config import PolicyConfig
    from pii_redactor.types import CommitEnvelope, ModelPaths, WorkerTask

_WORKER_PIPELINE: Any = None
_WORKER_CFG: Any = None
_BELOW_NORMAL_PRIORITY_CLASS = 0x00004000


def _harden_worker_stdio() -> None:
    """Bind None standard streams (e.g. spawned from pythonw.exe) to os.devnull."""
    if sys.stdin is None:
        sys.stdin = open(os.devnull, encoding="utf-8")  # noqa: SIM115
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115


def _set_below_normal_priority() -> None:
    """Lower worker process priority on Windows so burst OCR does not starve the GUI."""
    if sys.platform != "win32":
        return
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel32.SetPriorityClass.restype = ctypes.c_int
        handle = kernel32.GetCurrentProcess()
        kernel32.SetPriorityClass(handle, _BELOW_NORMAL_PRIORITY_CLASS)
    except OSError:
        pass


def init_worker_process(
    model_paths: ModelPaths,
    config_dir: Path,
    cfg: PolicyConfig,
    vault_path: Path | None,
    intra_threads: int,
    below_normal_priority: bool = True,
    overlap_vision: bool = False,
) -> None:
    """Initialize a spawn worker with strict zero-Qt guard, thread caps, and lazy pipeline."""
    # PyInstaller's built-in pyi_rth_pyside6 runtime hook imports the top-level
    # PySide6 namespace package before entry_gui.py / freeze_support() runs,
    # without loading QtGui/QtWidgets. Guard strictly against GUI modules in frozen mode,
    # and against any PySide6 import in source/dev mode.
    if getattr(sys, "frozen", False):
        assert (
            "PySide6.QtWidgets" not in sys.modules and "PySide6.QtGui" not in sys.modules
        ), "Spawn worker must never import PySide6 GUI modules"
    else:
        assert "PySide6" not in sys.modules, "Spawn worker must never import PySide6"
    _harden_worker_stdio()

    threads = max(1, int(intra_threads))
    os.environ["OMP_NUM_THREADS"] = str(threads)
    os.environ["OPENBLAS_NUM_THREADS"] = str(threads)
    os.environ["MKL_NUM_THREADS"] = str(threads)
    if below_normal_priority:
        _set_below_normal_priority()

    import cv2

    cv2.setNumThreads(threads)

    from pii_redactor.core.pipeline import RedactionPipeline

    global _WORKER_PIPELINE, _WORKER_CFG
    _WORKER_PIPELINE = RedactionPipeline(
        model_paths=model_paths,
        config_dir=config_dir,
        cfg=cfg,
        vault_path=vault_path,
        auto_chat=False,
        intra_op_num_threads=threads,
        overlap_vision=overlap_vision,
    )
    _WORKER_CFG = cfg


def warmup_worker_models() -> bool:
    """Pre-warm ONNX OCR (det+cls+rec) and face detection sessions inside an initialized worker."""
    if _WORKER_PIPELINE is None:
        return False
    import cv2
    import numpy as np

    dummy = np.full((64, 160, 3), 255, dtype=np.uint8)
    cv2.putText(dummy, "123456", (12, 46), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (0, 0, 0), 2)
    _WORKER_PIPELINE._ocr.recognize_tile(dummy)
    _WORKER_PIPELINE._vision.detect_faces(dummy)
    return True


def _make_run_tag(sha256_hex: str) -> str:
    now = datetime.now()
    ms = now.microsecond // 1000
    return f"{now.strftime('%Y%m%d_%H%M%S')}_{ms:03d}_{sha256_hex[:4]}"


def _open_anonymous_stream_and_hash(
    path: Path, in_memory_max_bytes: int
) -> tuple[BinaryIO, str]:
    size = path.stat().st_size
    digest = hashlib.sha256()
    if size <= in_memory_max_bytes:
        raw = path.read_bytes()
        digest.update(raw)
        return io.BytesIO(raw), digest.hexdigest().lower()

    fh = path.open("rb")
    try:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
        fh.seek(0)
        return fh, digest.hexdigest().lower()
    except Exception:
        fh.close()
        raise


def _generate_post_redaction_thumbnail(
    tmp_output_path: Path,
    out_ext: str,
    cfg: PolicyConfig,
    *,
    preview_rgb: Any = None,
) -> bytes | None:
    """Render a crisp zero-metadata PNG preview strictly from redacted pixels via OpenCV."""
    import cv2
    import numpy as np

    rgb: Any = None
    if preview_rgb is not None:
        rgb = preview_rgb
    elif out_ext.lower() == ".pdf":
        import fitz

        doc = fitz.open(str(tmp_output_path))
        try:
            if doc.page_count <= 0:
                return None
            page = doc[0]
            page_w = max(1.0, float(page.rect.width))
            scale = min(1.5, max(0.75, float(cfg.thumb_width_px) / page_w))
            pix = page.get_pixmap(
                matrix=fitz.Matrix(scale, scale),
                colorspace=fitz.csRGB,
                alpha=False,
            )
            rgb = np.frombuffer(pix.samples, dtype=np.uint8).reshape(
                pix.height, pix.width, 3
            ).copy()
            del pix
        finally:
            doc.close()
    else:
        from PIL import Image

        with Image.open(tmp_output_path) as opened:
            rgb = np.asarray(opened.convert("RGB"), dtype=np.uint8)

    if rgb is None or rgb.ndim != 3:
        return None

    h, w = int(rgb.shape[0]), int(rgb.shape[1])
    if w <= 0 or h <= 0:
        return None

    if (float(h) / float(w)) > cfg.thumb_tall_aspect:
        crop_h = min(h, max(1, int(round(w * 1.2))))
        rgb = rgb[:crop_h, :, :]
        h = int(rgb.shape[0])

    fit_scale = min(
        1.0,
        float(cfg.thumb_width_px) / float(w),
        float(cfg.thumb_height_px) / float(h),
    )
    tw = max(1, int(round(w * fit_scale)))
    th = max(1, int(round(h * fit_scale)))
    resized = (
        cv2.resize(rgb, (tw, th), interpolation=cv2.INTER_AREA)
        if (tw != w or th != h)
        else rgb
    )
    bgr = cv2.cvtColor(resized, cv2.COLOR_RGB2BGR)
    ok, encoded = cv2.imencode(".png", bgr, [cv2.IMWRITE_PNG_COMPRESSION, 1])
    if not ok:
        return None
    return bytes(encoded.tobytes())


def get_worker_diagnostics() -> dict[str, int | bool]:
    """Return non-sensitive worker process diagnostics for multiprocessing tests."""
    ocr_engine = getattr(_WORKER_PIPELINE, "_ocr", None)
    inner_engine = getattr(ocr_engine, "_engine", None)
    custom_words = getattr(_WORKER_PIPELINE, "_custom_words", [])
    allowlist = getattr(_WORKER_PIPELINE, "_allowlist", [])
    return {
        "pid": os.getpid(),
        "initialized": _WORKER_PIPELINE is not None,
        "ocr_loaded": inner_engine is not None,
        "ocr_engine_id": id(inner_engine) if inner_engine is not None else 0,
        "custom_word_count": len(custom_words),
        "allowlist_count": len(allowlist),
    }


def execute_worker_task(task: WorkerTask) -> CommitEnvelope:
    """Run stateless redaction in a spawn worker and return a zero-plaintext CommitEnvelope."""
    if _WORKER_PIPELINE is None or _WORKER_CFG is None:
        raise RuntimeError("Worker process was not initialized via init_worker_process()")

    from pii_redactor.core.audit_logger import AuditLogger
    from pii_redactor.core.filename_sanitizer import _scrub_stem_pii
    from pii_redactor.types import (
        ChatUiMode,
        CommitEnvelope,
        EntryMode,
        ErrorCode,
        JobResult,
        RedactionError,
        RouteTarget,
    )

    cfg = _WORKER_CFG
    _WORKER_PIPELINE.reload_wordlists_if_changed()

    orig_basename = task.orig_basename
    if task.raw_png_bytes is not None:
        input_ext = Path(orig_basename).suffix.lower() or ".png"
    elif task.file_path is not None:
        input_ext = task.file_path.suffix.lower() or ".unknown"
    else:
        raise ValueError("WorkerTask requires either file_path or raw_png_bytes")

    stream: BinaryIO | None = None
    sha256_hex = "00000000"
    run_tag = _make_run_tag("0000")
    tmp_path: Path | None = None

    try:
        if task.raw_png_bytes is not None:
            raw_bytes = task.raw_png_bytes
            sha256_hex = hashlib.sha256(raw_bytes).hexdigest().lower()
            stream = io.BytesIO(raw_bytes)
        else:
            assert task.file_path is not None
            stream, sha256_hex = _open_anonymous_stream_and_hash(
                task.file_path, cfg.in_memory_max_bytes
            )

        run_tag = _make_run_tag(sha256_hex)
        task.output_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = task.output_dir / f".{run_tag}_{uuid.uuid4().hex[:6]}.tmp"

        outcome = _WORKER_PIPELINE.process_stream(
            stream=stream,
            input_ext=input_ext,
            run_tag=run_tag,
            input_sha256_prefix=sha256_hex[:8],
            entry_mode=task.entry_mode,
            force_chat=task.force_chat,
            tmp_output_path=tmp_path,
            auto_chat=task.auto_chat,
        )
        stream.close()
        stream = None

        result = outcome.result
        pii_forbidden = set(outcome.forbidden_tokens)

        if result.route_target in (RouteTarget.OUTPUT, RouteTarget.REVIEW_NEEDED):
            if not tmp_path.is_file() or tmp_path.stat().st_size <= 0:
                raise RedactionError(ErrorCode.ERR_RUNTIME, "Processor produced no output file")

            safe_stem = _scrub_stem_pii(Path(orig_basename).stem, redact_terms=pii_forbidden)
            rel_subdir_safe: tuple[str, ...] = ()
            if task.rel_subdir is not None and str(task.rel_subdir) not in ("", "."):
                rel_subdir_safe = tuple(
                    _scrub_stem_pii(part, redact_terms=pii_forbidden)
                    for part in task.rel_subdir.parts
                )

            thumb_bytes: bytes | None = None
            if task.generate_thumbnail:
                try:
                    thumb_bytes = _generate_post_redaction_thumbnail(
                        tmp_path,
                        outcome.out_ext,
                        cfg,
                        preview_rgb=outcome.preview_rgb,
                    )
                except Exception:
                    thumb_bytes = None
            outcome.preview_rgb = None

            # Worker-local AC-4 zero-plaintext check before crossing IPC boundary
            audit_forbidden = set(pii_forbidden)
            if task.entry_mode != EntryMode.CLIPBOARD:
                orig_stem = Path(orig_basename).stem
                if len(orig_stem) >= 2 and orig_stem not in safe_stem:
                    audit_forbidden.add(orig_stem)
            payload_json = json.dumps(
                result.to_audit_dict(), ensure_ascii=False, separators=(",", ":")
            )
            AuditLogger._assert_no_plaintext(payload_json, audit_forbidden)

            gc.collect()
            return CommitEnvelope(
                result=result,
                safe_stem=safe_stem,
                out_ext=outcome.out_ext,
                tmp_path=tmp_path,
                rel_subdir_safe=rel_subdir_safe,
                thumb_png_bytes=thumb_bytes,
            )

        # Explicit FAILED route from processor
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
            tmp_path = None
        return CommitEnvelope(
            result=result,
            safe_stem="doc",
            out_ext="",
            tmp_path=None,
            rel_subdir_safe=(),
            thumb_png_bytes=None,
        )

    except RedactionError as exc:
        if stream is not None:
            stream.close()
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        res = JobResult(
            run_tag=run_tag,
            input_sha256_prefix=sha256_hex[:8],
            input_ext=input_ext,
            output_filename=None,
            entry_mode=task.entry_mode,
            route_target=RouteTarget.FAILED,
            error_code=exc.error_code,
            chat_ui_mode=ChatUiMode.EXPLICIT if task.force_chat else ChatUiMode.NONE,
        )
        return CommitEnvelope(
            result=res,
            safe_stem="doc",
            out_ext="",
            tmp_path=None,
            rel_subdir_safe=(),
            thumb_png_bytes=None,
        )

    except Exception:
        if stream is not None:
            stream.close()
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        res = JobResult(
            run_tag=run_tag,
            input_sha256_prefix=sha256_hex[:8],
            input_ext=input_ext,
            output_filename=None,
            entry_mode=task.entry_mode,
            route_target=RouteTarget.FAILED,
            error_code=ErrorCode.ERR_RUNTIME,
            chat_ui_mode=ChatUiMode.EXPLICIT if task.force_chat else ChatUiMode.NONE,
        )
        return CommitEnvelope(
            result=res,
            safe_stem="doc",
            out_ext="",
            tmp_path=None,
            rel_subdir_safe=(),
            thumb_png_bytes=None,
        )
