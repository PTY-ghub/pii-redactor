"""Headless Qt6 workbench tests migrated to v1.3 QML bridge controllers."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PySide6.QtCore import QMimeData, QPoint, QRect, Qt, QUrl
from PySide6.QtGui import QColor, QImage

from pii_redactor.config import PolicyConfig
from pii_redactor.core.secret_vault import (
    has_vault_password,
    load_vault,
    set_vault_password,
    verify_vault_password,
)
from pii_redactor.gui.app import (
    GuiEventLogger,
    SingleInstancePipe,
    StartupMutex,
    WindowsSessionEndFilter,
    build_autostart_command,
    default_startup_mutex_name,
    harden_windowless_stdio,
)
from pii_redactor.gui.bridge import (
    EdgeIslandController,
    PoolSignalBridge,
    SettingsVaultBridge,
    WorkbenchController,
    is_rejected_drop_path,
    resolve_snap_edge,
)
from pii_redactor.gui.clipboard_bridge import (
    _WINDOWS_MIME_EXCLUDE_MONITOR,
    _WINDOWS_MIME_NO_CLOUD,
    _WINDOWS_MIME_NO_HISTORY,
    build_clean_redacted_mime,
    inspect_clipboard,
    qimage_to_white_composited_rgb,
    rgb_array_to_png_bytes,
    write_verified_redacted_image,
)
from pii_redactor.gui.icons import (
    build_app_logo_icon,
    build_clipboard_shield_icon,
    build_drop_files_icon,
    build_eye_icon,
    build_grip_icon,
    build_review_lock_icon,
)
from pii_redactor.gui.queue_model import (
    INTERNAL_DRAG_MIME,
    QueueItem,
    RedactionQueueModel,
    build_file_drag_mime,
    copy_output_files_to_clipboard,
    format_item_stat_summary,
)
from pii_redactor.gui.theme import (
    CLEAR_GLASS_TOKENS,
    WARM_MINERAL_TOKENS,
    build_workbench_stylesheet,
    compute_glass_alpha,
)
from pii_redactor.gui.vault_panel import (
    ROLE_DISPLAY_TEXT,
    ROLE_IS_CHECKED,
    ROLE_MASKED_TEXT,
    MaskedVaultListModel,
    mask_secret_word,
    split_batch_words,
)
from pii_redactor.paths import RuntimePaths
from pii_redactor.types import (
    CommitEnvelope,
    EntryMode,
    ErrorCode,
    JobResult,
    ModelPaths,
    ReviewReason,
    RouteTarget,
    SkipReason,
)
from pii_redactor.user_settings import UserSettings, load_user_settings


def _dummy_models(tmp_path: Path) -> ModelPaths:
    d = tmp_path / "models"
    d.mkdir(parents=True, exist_ok=True)
    paths = {}
    for k in ("ocr_det", "ocr_rec", "ocr_cls", "ocr_keys", "face_yunet"):
        p = d / f"{k}.bin"
        p.write_bytes(b"0")
        paths[k] = p
    return ModelPaths(**paths)


def _make_workbench(
    tmp_path: Path,
    *,
    mode: str = "auto",
    dock_edge: str = "right",
    glass_opacity: int = 72,
    pipe: SingleInstancePipe | None = None,
) -> WorkbenchController:
    out_dir = tmp_path / "output"
    out_dir.mkdir(parents=True, exist_ok=True)
    rpaths = RuntimePaths(app_dir=tmp_path, data_dir=tmp_path, output_dir=out_dir)
    settings = UserSettings(
        output_dir=out_dir,
        mode=mode,  # type: ignore[arg-type]
        dock_edge=dock_edge,  # type: ignore[arg-type]
        glass_opacity=glass_opacity,
    )
    return WorkbenchController(
        runtime_paths=rpaths,
        model_paths=_dummy_models(tmp_path),
        cfg=PolicyConfig(),
        user_settings=settings,
        pipe=pipe,
    )


def test_icons_and_theme_tokens_render_offscreen(qapp: Any) -> None:
    _ = qapp
    icon = build_app_logo_icon()
    assert not icon.isNull()
    for sz in (16, 32, 64, 256):
        pm = icon.pixmap(sz, sz)
        assert not pm.isNull()
        assert pm.width() == sz and pm.height() == sz

    assert not build_drop_files_icon().isNull()
    assert not build_clipboard_shield_icon().isNull()
    assert not build_eye_icon(masked=True).isNull()
    assert not build_eye_icon(masked=False).isNull()
    assert not build_grip_icon().isNull()
    assert not build_review_lock_icon().isNull()

    qss = build_workbench_stylesheet()
    assert WARM_MINERAL_TOKENS["win_shell"] in qss
    assert CLEAR_GLASS_TOKENS["accent"] in qss
    assert 0.28 <= compute_glass_alpha(72) <= 0.86


def test_qimage_non_4_aligned_transparent_white_composite(qapp: Any) -> None:
    _ = qapp
    img = QImage(13, 9, QImage.Format.Format_ARGB32)
    img.fill(QColor(0, 0, 0, 0))
    for y in range(9):
        img.setPixelColor(6, y, QColor(200, 20, 10, 255))
    img.setPixelColor(2, 3, QColor(0, 0, 0, 128))

    rgb, digest = qimage_to_white_composited_rgb(img)
    assert rgb.shape == (9, 13, 3)
    assert len(digest) == 64
    assert tuple(rgb[0, 0].tolist()) == (255, 255, 255)
    for y in range(9):
        assert tuple(rgb[y, 6].tolist()) == (200, 20, 10)
        assert tuple(rgb[y, 5].tolist()) == (255, 255, 255)
    assert 125 <= int(rgb[3, 2, 0]) <= 130


def test_clipboard_four_branches_and_verified_writeback(
    qapp: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_mime = QMimeData()
    assert inspect_clipboard(empty_mime).kind == "empty"

    text_mime = QMimeData()
    text_mime.setText("sensitive text")
    assert inspect_clipboard(text_mime).kind == "text_only"

    sample_file = tmp_path / "doc.pdf"
    sample_file.write_bytes(b"%PDF-1.4")
    url_mime = QMimeData()
    url_mime.setUrls([QUrl.fromLocalFile(str(sample_file))])
    url_payload = inspect_clipboard(url_mime)
    assert url_payload.kind == "urls"
    assert url_payload.urls == (sample_file,)

    arr = np.full((12, 15, 3), 240, dtype=np.uint8)
    arr[2:6, 3:8] = [10, 20, 30]
    png_bytes = rgb_array_to_png_bytes(arr)
    qimg = QImage.fromData(png_bytes)
    img_mime = build_clean_redacted_mime(qimg)
    assert inspect_clipboard(img_mime).kind == "image"
    assert not img_mime.hasText()
    assert not img_mime.hasHtml()
    assert not img_mime.hasUrls()
    assert bytes(img_mime.data(_WINDOWS_MIME_EXCLUDE_MONITOR).data()) == b"\x00\x00\x00\x00"
    assert bytes(img_mime.data(_WINDOWS_MIME_NO_HISTORY).data()) == b"\x00\x00\x00\x00"
    assert bytes(img_mime.data(_WINDOWS_MIME_NO_CLOUD).data()) == b"\x00\x00\x00\x00"

    clipboard = qapp.clipboard()
    monkeypatch.setattr("pii_redactor.gui.clipboard_bridge.flush_os_clipboard", lambda: 0)
    ok, sha = write_verified_redacted_image(clipboard, png_bytes, retries=2, delay_ms=1)
    assert ok is True
    assert len(sha) == 64

    flush_calls = 0

    def _fail_flush() -> int:
        nonlocal flush_calls
        flush_calls += 1
        return -2147467259

    monkeypatch.setattr("pii_redactor.gui.clipboard_bridge.flush_os_clipboard", _fail_flush)
    ok_fail, msg_fail = write_verified_redacted_image(clipboard, png_bytes, retries=3, delay_ms=1)
    assert ok_fail is False
    assert flush_calls == 3
    assert "写回失败" in msg_fail

    monkeypatch.setattr("pii_redactor.gui.clipboard_bridge.flush_os_clipboard", lambda: 0)
    monkeypatch.setattr(
        "pii_redactor.gui.clipboard_bridge.get_clipboard_sequence_number", lambda: 42
    )
    ok_seq, msg_seq = write_verified_redacted_image(
        clipboard, png_bytes, retries=2, delay_ms=1, enforce_os_seq=True
    )
    assert ok_seq is False
    assert "写回失败" in msg_seq


def test_queue_model_drag_mime_filter_buffering_and_review_promotion(
    qapp: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ = qapp
    batch_dir = tmp_path / "batch_01"
    rev_sub = batch_dir / "_review_needed" / "检验单"
    rev_sub.mkdir(parents=True)

    out_file = batch_dir / "体检_TM.png"
    out_file.write_bytes(b"ok-png")
    rev_file = rev_sub / "疑似聊天_TM.png"
    rev_file.write_bytes(b"rev-png")

    item_out = QueueItem(
        task_id="t1",
        output_filename=out_file.name,
        route_target=RouteTarget.OUTPUT,
        output_path=out_file,
    )
    item_rev = QueueItem(
        task_id="t2",
        output_filename=rev_file.name,
        route_target=RouteTarget.REVIEW_NEEDED,
        output_path=rev_file,
        rel_subdir_safe=("检验单",),
        review_reasons=(ReviewReason.CHAT_UI_SUSPECTED_UNROUTED,),
    )
    item_fail = QueueItem(
        task_id="t3",
        output_filename=None,
        route_target=RouteTarget.FAILED,
        output_path=None,
        error_code=ErrorCode.ERR_PDF_ENCRYPTED,
    )
    item_skip = QueueItem(
        task_id="t4",
        output_filename=None,
        route_target=RouteTarget.SKIPPED,
        output_path=None,
        skip_reason=SkipReason.SKIP_UNSUPPORTED_EXT,
    )

    assert build_file_drag_mime([item_rev, item_fail, item_skip]) is None
    mime = build_file_drag_mime([item_out, item_rev, item_fail, item_skip])
    assert mime is not None
    assert [Path(u.toLocalFile()) for u in mime.urls()] == [out_file.resolve()]
    assert INTERNAL_DRAG_MIME in mime.formats()

    model = RedactionQueueModel()
    model.prepend_item(item_rev)
    assert model.rowCount() == 1
    model.begin_drag()
    model.prepend_item(item_out)
    assert model.rowCount() == 1
    model.end_drag()
    assert model.rowCount() == 2

    assert bool(model.flags(model.index(0, 0)) & Qt.ItemFlag.ItemIsDragEnabled)
    assert not bool(model.flags(model.index(1, 0)) & Qt.ItemFlag.ItemIsDragEnabled)

    def _locked_move(*_a: object, **_kw: object) -> Path:
        raise PermissionError("locked by Stirling-PDF")

    monkeypatch.setattr("pii_redactor.gui.queue_model._move_with_retry", _locked_move)
    ok_lock, msg_lock = model.promote_reviewed_item(1)
    assert ok_lock is False
    assert "占用" in msg_lock

    monkeypatch.undo()
    ok_rel, released_name = model.promote_reviewed_item(1)
    assert ok_rel is True
    assert released_name == "疑似聊天_TM.png"
    promoted = model.item_at(1)
    assert promoted is not None
    assert promoted.route_target == RouteTarget.OUTPUT
    assert promoted.output_path == batch_dir / "检验单" / "疑似聊天_TM.png"


def test_vault_model_masking_uia_protection_and_space_splitting(qapp: Any, tmp_path: Path) -> None:
    _ = qapp
    assert mask_secret_word("张") == "*"
    assert mask_secret_word("张三") == "张*"
    assert mask_secret_word("张三丰") == "张*丰"
    assert mask_secret_word("广州天河区某医院") == "广****院"
    assert split_batch_words("John Doe, 张三；李四\nGuangzhou City") == [
        "John Doe",
        "张三",
        "李四",
        "Guangzhou City",
    ]

    model = MaskedVaultListModel()
    model.set_words(["John Doe", "张三丰"])
    idx = model.index(0, 0)
    assert model.data(idx, ROLE_DISPLAY_TEXT) == mask_secret_word("John Doe")
    assert model.data(idx, ROLE_MASKED_TEXT) == mask_secret_word("John Doe")
    assert model.data(idx, int(Qt.ItemDataRole.AccessibleTextRole)) == mask_secret_word("John Doe")

    model.set_masked(False)
    assert model.data(idx, ROLE_DISPLAY_TEXT) == "John Doe"
    assert model.data(idx, ROLE_MASKED_TEXT) == mask_secret_word("John Doe")
    assert model.data(idx, int(Qt.ItemDataRole.AccessibleTextRole)) == mask_secret_word("John Doe")

    model.toggle_row_checked(0)
    assert model.data(idx, ROLE_IS_CHECKED) is True
    assert model.checked_words() == ["John Doe"]


def test_rejected_drop_paths_block_root_ancestors_and_protected_dirs(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    (root / "output").mkdir(parents=True)
    external_out = tmp_path / "ext_out"
    external_out.mkdir()
    safe_file = tmp_path / "user_docs" / "a.pdf"
    safe_file.parent.mkdir()
    safe_file.write_bytes(b"%PDF")

    assert is_rejected_drop_path(root, root) is True
    assert is_rejected_drop_path(tmp_path, root) is True
    assert is_rejected_drop_path(root / "output" / "a_TM.pdf", root) is True
    assert (
        is_rejected_drop_path(external_out / "b_TM.pdf", root, extra_protected=(external_out,))
        is True
    )
    assert is_rejected_drop_path(safe_file, root, extra_protected=(external_out,)) is False


def test_pool_signal_bridge_and_workbench_teardown(qapp: Any, tmp_path: Path) -> None:
    _ = qapp
    bridge = PoolSignalBridge()
    received: list[str] = []
    bridge.task_completed.connect(lambda tid, _env, _d: received.append(tid))
    bridge.emit_task_done("t1", None, tmp_path)
    assert received == ["t1"]

    bridge.cancel()
    assert bridge.is_cancelled is True
    bridge.emit_task_done("t2", None, tmp_path)
    assert received == ["t1"]

    wb = _make_workbench(tmp_path)
    wb.shutdown_backend(wait_workers=False)


def test_single_instance_pipe_forward_and_ack_timeout(qapp: Any, tmp_path: Path) -> None:
    import time

    pipe_name = f"pii-redactor-test-pipe-{os.getpid()}"
    server = SingleInstancePipe(pipe_name=pipe_name)
    assert server.listen() is True

    received_paths: list[Path] = []
    server.paths_received.connect(lambda ps, _adm: received_paths.extend(ps))

    sample = tmp_path / "drop.png"
    sample.write_bytes(b"png")
    client_code = (
        "import sys; from pathlib import Path; "
        "from PySide6.QtCore import QCoreApplication; "
        "from pii_redactor.gui.app import SingleInstancePipe; "
        "app = QCoreApplication([]); "
        "ok, _, st = SingleInstancePipe.try_forward_to_running("
        "sys.argv[1], [Path(sys.argv[2])], timeout_ms=2000); "
        "print(f'{ok}:{st}'); sys.exit(0 if ok else 1)"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", client_code, pipe_name, str(sample)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 5.0
    while proc.poll() is None and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.01)
    out, err = proc.communicate(timeout=2.0)
    qapp.processEvents()
    assert proc.returncode == 0, f"out={out} err={err}"
    assert "True:ok" in out
    assert received_paths == [sample]
    server.close()


def test_pythonw_stdio_guard_and_zero_top_level_qt() -> None:
    harden_windowless_stdio()
    assert sys.stdin is not None
    assert sys.stdout is not None
    assert sys.stderr is not None

    # Importing cli module must not import PySide6 at top level
    code = (
        "import sys, pii_redactor.cli; "
        "assert 'PySide6.QtWidgets' not in sys.modules and 'PySide6.QtQuick' not in sys.modules"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


def test_queue_filtering_checkboxes_stats_and_copy(
    qapp: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ = qapp
    out_f = tmp_path / "ok_TM.pdf"
    out_f.write_bytes(b"%PDF")
    model = RedactionQueueModel()
    model.prepend_item(
        QueueItem(
            task_id="a",
            output_filename=out_f.name,
            route_target=RouteTarget.OUTPUT,
            output_path=out_f,
            page_count=2,
            redaction_count=5,
            checked=True,
        )
    )
    model.prepend_item(
        QueueItem(
            task_id="b",
            output_filename="rev_TM.pdf",
            route_target=RouteTarget.REVIEW_NEEDED,
            output_path=tmp_path / "rev_TM.pdf",
        )
    )
    assert format_item_stat_summary(model.item_by_task_id("a")) == "2 页 · 涂黑 5 处"  # type: ignore[arg-type]
    assert model.counts() == {"all": 2, "ok": 1, "review": 1, "fail": 0, "checked": 1}

    model.set_filter("ok")
    assert model.rowCount() == 1
    model.set_filter("review")
    assert model.rowCount() == 1
    model.set_filter("all")
    assert model.rowCount() == 2

    monkeypatch.setattr("pii_redactor.gui.clipboard_bridge.flush_os_clipboard", lambda: 0)
    assert copy_output_files_to_clipboard(model.checked_output_items()) == 1


def test_settings_vault_password_lock_and_persistence(qapp: Any, tmp_path: Path) -> None:
    _ = qapp
    vault_file = tmp_path / "vault.dpapi"
    assert has_vault_password(vault_file) is False
    set_vault_password(vault_file, "secret99")
    assert has_vault_password(vault_file) is True
    assert verify_vault_password(vault_file, "wrong") is False
    assert verify_vault_password(vault_file, "secret99") is True

    wb = _make_workbench(tmp_path)
    sv = SettingsVaultBridge(wb, vault_path=vault_file)
    assert sv.unlockVault("secret99") is True
    assert sv.addBatchWords("敏感词一\n敏感词二") is True
    custom, _allow = load_vault(vault_file)
    assert "敏感词一" in custom and "敏感词二" in custom

    sv.lockVault()
    assert sv.vault_model.rowCount() == 0

    wb.set_glass_opacity(56)
    wb._persist_user_settings()
    loaded, fallback = load_user_settings(tmp_path, tmp_path / "output")
    assert fallback is False
    assert loaded.glass_opacity == 56
    wb.shutdown_backend(wait_workers=False)


def test_autostart_command_and_restart_manager_filter(tmp_path: Path) -> None:
    cmd = build_autostart_command(tmp_path)
    assert "--start-minimized" in cmd

    called = {"n": 0}
    flt = WindowsSessionEndFilter(lambda: called.__setitem__("n", called["n"] + 1))
    handled, res = flt.handle_session_end_message(0x0011, 1)
    assert handled is True and res == 1 and called["n"] == 1
    handled2, res2 = flt.handle_session_end_message(0x0016, 1)
    assert handled2 is True and res2 == 0 and called["n"] == 1

    mutex = StartupMutex(default_startup_mutex_name("test-pipe"))
    assert mutex.acquire() is True
    mutex.release()


def test_workbench_drag_envelope_buffering_and_clipboard_review_surfaces_window(
    qapp: Any, tmp_path: Path
) -> None:
    _ = qapp
    wb = _make_workbench(tmp_path)
    surfaced = {"n": 0}
    wb.restoreMainWindowRequested.connect(lambda: surfaced.__setitem__("n", surfaced["n"] + 1))

    # Simulate drag-period CommitEnvelope buffering
    wb._drag_in_progress = True
    wb._on_task_completed("t-buf", None, tmp_path / "output")
    assert len(wb._pending_commit_envelopes) == 1
    wb._drag_in_progress = False
    for tid, env, out_d in list(wb._pending_commit_envelopes):
        wb._apply_task_completion(tid, env, out_d)
    wb._pending_commit_envelopes.clear()
    assert wb.queue_model.rowCount() == 1

    # Clipboard REVIEW_NEEDED must surface main window
    tmp_png = tmp_path / "clip.tmp"
    tmp_png.write_bytes(b"fake-png")
    rev_env = CommitEnvelope(
        result=JobResult(
            run_tag="r1",
            input_sha256_prefix="abcd1234",
            input_ext=".png",
            output_filename=None,
            entry_mode=EntryMode.CLIPBOARD,
            route_target=RouteTarget.REVIEW_NEEDED,
            review_reasons=[ReviewReason.ANCHOR_WITHOUT_REDACTION],
        ),
        safe_stem="clip",
        out_ext=".png",
        tmp_path=tmp_png,
    )
    wb._on_clipboard_completed("clip-1", rev_env, "sha")
    assert surfaced["n"] == 1
    assert not tmp_png.exists()

    # EdgeIsland controller snap & properties
    ic = EdgeIslandController(wb)
    assert resolve_snap_edge(QPoint(100, 20), QRect(0, 0, 1920, 1080)) == "top"
    assert resolve_snap_edge(QPoint(100, 500), QRect(0, 0, 1920, 1080)) == "left"
    assert resolve_snap_edge(QPoint(1800, 500), QRect(0, 0, 1920, 1080)) == "right"
    assert ic.envelopeWidth == 56 and ic.envelopeHeight == 176

    # Structured zero-plaintext GUI event logger
    logger = GuiEventLogger(tmp_path / "logs")
    log_path = logger.log_event("test_event", error_code="ERR_RUNTIME")
    assert log_path.is_file()
    wb.shutdown_backend(wait_workers=False)
