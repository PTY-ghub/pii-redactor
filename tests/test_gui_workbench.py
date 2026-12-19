"""Headless Qt6 workbench tests (Phase 2 leaf modules + Phase 3 window/pipe integration)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PySide6.QtCore import QEvent, QMimeData, QPointF, QRect, Qt, QUrl
from PySide6.QtGui import QColor, QImage, QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QStyleOptionViewItem

from pii_redactor.core.secret_vault import load_vault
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
    QueueItem,
    QueueItemDelegate,
    RedactionQueueModel,
    build_file_drag_mime,
)
from pii_redactor.gui.theme import WARM_MINERAL_TOKENS, build_workbench_stylesheet
from pii_redactor.gui.vault_panel import (
    VaultPanel,
    mask_secret_word,
    split_batch_words,
)
from pii_redactor.types import EntryMode, ErrorCode, ReviewReason, RouteTarget, SkipReason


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
    assert WARM_MINERAL_TOKENS["accent"] in qss


def test_qimage_non_4_aligned_transparent_white_composite(qapp: Any) -> None:
    _ = qapp
    # Odd width (13 px) with 1-byte-per-pixel-channel alpha to catch stride shearing bugs
    img = QImage(13, 9, QImage.Format.Format_ARGB32)
    img.fill(QColor(0, 0, 0, 0))  # fully transparent -> must become pure white (255,255,255)
    # Paint an opaque red vertical stripe at x=6 across all rows
    for y in range(9):
        img.setPixelColor(6, y, QColor(200, 20, 10, 255))
    # Paint a 50% alpha black pixel at (2, 3) -> ~128 gray over white
    img.setPixelColor(2, 3, QColor(0, 0, 0, 128))

    rgb, digest = qimage_to_white_composited_rgb(img)
    assert rgb.shape == (9, 13, 3)
    assert len(digest) == 64
    # Transparent background became pure white
    assert tuple(rgb[0, 0].tolist()) == (255, 255, 255)
    # Vertical stripe aligned cleanly at x=6 for every single row (no stride shear)
    for y in range(9):
        assert tuple(rgb[y, 6].tolist()) == (200, 20, 10)
        assert tuple(rgb[y, 5].tolist()) == (255, 255, 255)
    # Semi-transparent black pixel composited over white
    assert 125 <= int(rgb[3, 2, 0]) <= 130


def test_clipboard_four_branches_and_verified_writeback(
    qapp: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Four-branch classification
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
    qimg = QImage.fromData(png_bytes, "PNG")
    img_mime = build_clean_redacted_mime(qimg)
    assert inspect_clipboard(img_mime).kind == "image"
    assert not img_mime.hasText()
    assert not img_mime.hasHtml()
    assert not img_mime.hasUrls()
    assert bytes(img_mime.data(_WINDOWS_MIME_EXCLUDE_MONITOR).data()) == b"\x00\x00\x00\x00"
    assert bytes(img_mime.data(_WINDOWS_MIME_NO_HISTORY).data()) == b"\x00\x00\x00\x00"
    assert bytes(img_mime.data(_WINDOWS_MIME_NO_CLOUD).data()) == b"\x00\x00\x00\x00"

    # 2. Successful verified writeback on offscreen clipboard
    clipboard = qapp.clipboard()
    monkeypatch.setattr("pii_redactor.gui.clipboard_bridge.flush_os_clipboard", lambda: 0)
    ok, sha = write_verified_redacted_image(clipboard, png_bytes, retries=2, delay_ms=1)
    assert ok is True
    assert len(sha) == 64

    # 3. OleFlushClipboard failure -> retries and fails closed
    flush_calls = 0

    def _fail_flush() -> int:
        nonlocal flush_calls
        flush_calls += 1
        return -2147467259  # E_FAIL

    monkeypatch.setattr("pii_redactor.gui.clipboard_bridge.flush_os_clipboard", _fail_flush)
    ok_fail, msg_fail = write_verified_redacted_image(clipboard, png_bytes, retries=3, delay_ms=1)
    assert ok_fail is False
    assert flush_calls == 3
    assert "写回失败" in msg_fail

    # 4. Sequence number stalled when enforce_os_seq=True -> retries and fails closed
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

    # Pure CF_HDROP filter must ONLY allow existing OUTPUT files
    assert build_file_drag_mime([item_rev, item_fail, item_skip]) is None
    mime = build_file_drag_mime([item_out, item_rev, item_fail, item_skip])
    assert mime is not None
    assert [Path(u.toLocalFile()) for u in mime.urls()] == [out_file.resolve()]

    # Model drag-period buffering
    model = RedactionQueueModel()
    model.prepend_item(item_rev)
    assert model.rowCount() == 1
    model.begin_drag()
    model.prepend_item(item_out)
    assert model.rowCount() == 1  # buffered while dragging
    model.end_drag()
    assert model.rowCount() == 2  # flushed after drag

    # Row flags: row 0 is OUTPUT (draggable), row 1 is REVIEW_NEEDED (locked)
    assert bool(model.flags(model.index(0, 0)) & Qt.ItemFlag.ItemIsDragEnabled)
    assert not bool(model.flags(model.index(1, 0)) & Qt.ItemFlag.ItemIsDragEnabled)

    # Locked promotion fails safely without unlocking row
    def _locked_move(*_a: object, **_kw: object) -> Path:
        raise PermissionError("locked by Stirling-PDF")

    monkeypatch.setattr("pii_redactor.gui.queue_model._move_with_retry", _locked_move)
    ok_lock, msg_lock = model.promote_reviewed_item(1)
    assert ok_lock is False
    assert "占用" in msg_lock
    locked_item = model.item_at(1)
    assert locked_item is not None and locked_item.route_target == RouteTarget.REVIEW_NEEDED

    # Restore real move -> promotion preserves rel_subdir_safe and unlocks drag
    monkeypatch.undo()
    ok_rel, released_name = model.promote_reviewed_item(1)
    assert ok_rel is True
    assert released_name == "疑似聊天_TM.png"
    promoted = model.item_at(1)
    assert promoted is not None
    assert promoted.route_target == RouteTarget.OUTPUT
    assert promoted.output_path == batch_dir / "检验单" / "疑似聊天_TM.png"
    assert promoted.output_path.is_file()
    assert bool(model.flags(model.index(1, 0)) & Qt.ItemFlag.ItemIsDragEnabled)


def test_delegate_inline_buttons_consume_press_and_emit_on_release(qapp: Any) -> None:
    _ = qapp
    model = RedactionQueueModel()
    item = QueueItem(
        task_id="rev1",
        output_filename="复核件_TM.png",
        route_target=RouteTarget.REVIEW_NEEDED,
        output_path=Path("C:/dummy/_review_needed/复核件_TM.png"),
        review_reasons=(ReviewReason.ANCHOR_WITHOUT_REDACTION,),
        entry_mode=EntryMode.GUI_DROP,
    )
    model.prepend_item(item)

    delegate = QueueItemDelegate()
    opened: list[int] = []
    released: list[int] = []
    delegate.open_requested.connect(opened.append)
    delegate.release_requested.connect(released.append)

    opt = QStyleOptionViewItem()
    opt.rect = QRect(0, 0, 400, 72)
    rects = delegate.button_rects(opt.rect, item)
    assert "open" in rects and "release" in rects

    idx = model.index(0, 0)
    center = QPointF(rects["release"].center())
    press_ev = QMouseEvent(
        QEvent.Type.MouseButtonPress,
        center,
        center,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    # Press MUST return True to block QListView drag interception
    assert delegate.editorEvent(press_ev, model, opt, idx) is True
    assert released == []

    # Releasing outside button must NOT emit
    outside = QPointF(5.0, 5.0)
    bad_release = QMouseEvent(
        QEvent.Type.MouseButtonRelease,
        outside,
        outside,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    delegate.editorEvent(bad_release, model, opt, idx)
    assert released == []

    # Press + Release inside release button emits signal
    assert delegate.editorEvent(press_ev, model, opt, idx) is True
    good_release = QMouseEvent(
        QEvent.Type.MouseButtonRelease,
        center,
        center,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    assert delegate.editorEvent(good_release, model, opt, idx) is True
    assert released == [0]
    assert opened == []


def test_vault_panel_masking_uia_protection_ctrl_c_block_and_space_splitting(
    qapp: Any, tmp_path: Path
) -> None:
    assert mask_secret_word("") == ""
    assert mask_secret_word("张") == "*"
    assert mask_secret_word("张三") == "张*"
    assert mask_secret_word("欧阳小明") == "欧**明"
    assert mask_secret_word("VeryLongSecretName") == "V****e"

    assert split_batch_words("Zhang San, 示例门诊部；李四\n王五、A B C") == [
        "Zhang San",
        "示例门诊部",
        "李四",
        "王五",
        "A B C",
    ]

    vault_path = tmp_path / "vault.dpapi"
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    panel = VaultPanel(vault_path=vault_path, config_dir=config_dir)

    changed_hits: list[int] = []
    panel.vault_changed.connect(lambda: changed_hits.append(1))

    # Batch add preserving inner space
    panel._batch_input.setPlainText("Zhang San, 绝密门诊部, X")
    panel._on_add_clicked()
    assert panel._batch_input.toPlainText() == ""
    assert panel._batch_input.document().isUndoAvailable() is False
    # Status shows only integer counts, never plaintext
    assert "Zhang San" not in panel._status_label.text()
    assert "绝密门诊部" not in panel._status_label.text()

    custom_on_disk, _ = load_vault(vault_path)
    assert set(custom_on_disk) == {"Zhang San", "绝密门诊部"}

    # Default masked mode: all roles masked
    idx0 = panel.model.index(0, 0)
    disp_masked = panel.model.data(idx0, int(Qt.ItemDataRole.DisplayRole))
    acc_masked = panel.model.data(idx0, int(Qt.ItemDataRole.AccessibleTextRole))
    tip_masked = panel.model.data(idx0, int(Qt.ItemDataRole.ToolTipRole))
    assert disp_masked == acc_masked == tip_masked
    assert "Zhang San" not in str(disp_masked)

    # Toggle eye to unmasked: DisplayRole shows plaintext, but UIA & ToolTip MUST stay masked
    panel._toggle_mask()
    disp_plain = panel.model.data(idx0, int(Qt.ItemDataRole.DisplayRole))
    acc_still_masked = panel.model.data(idx0, int(Qt.ItemDataRole.AccessibleTextRole))
    tip_still_masked = panel.model.data(idx0, int(Qt.ItemDataRole.ToolTipRole))
    assert disp_plain in ("Zhang San", "绝密门诊部")
    assert acc_still_masked == mask_secret_word(str(disp_plain))
    assert tip_still_masked == mask_secret_word(str(disp_plain))

    # Ctrl+C on vault list view is intercepted and must not leak plaintext to clipboard
    clipboard = qapp.clipboard()
    clipboard.setText("SAFE_SENTINEL")
    panel.list_view.setCurrentIndex(idx0)
    copy_ev = QKeyEvent(
        QEvent.Type.KeyPress,
        Qt.Key.Key_C,
        Qt.KeyboardModifier.ControlModifier,
    )
    panel.list_view.keyPressEvent(copy_ev)
    assert copy_ev.isAccepted()
    assert clipboard.text() == "SAFE_SENTINEL"

    # Auto-remask on hide/remask
    panel.remask()
    assert panel.model.masked is True
    assert panel.model.data(idx0, int(Qt.ItemDataRole.DisplayRole)) == mask_secret_word(
        str(disp_plain)
    )


def test_rejected_drop_paths_block_root_ancestors_and_protected_dirs(tmp_path: Path) -> None:
    from pii_redactor.gui.main_window import is_rejected_drop_path

    root = tmp_path / "workspace" / "pii-redactor"
    for sub in ("output", "archive", "failed", ".venv", "samples"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    external = tmp_path / "outside_docs" / "a.pdf"
    external.parent.mkdir(parents=True, exist_ok=True)
    external.write_bytes(b"%PDF-1.4")

    assert is_rejected_drop_path(root, root) is True
    assert is_rejected_drop_path(root.parent, root) is True
    assert is_rejected_drop_path(tmp_path, root) is True
    assert is_rejected_drop_path(root / "output", root) is True
    assert is_rejected_drop_path(root / "output" / "sub" / "x.png", root) is True
    assert is_rejected_drop_path(root / "archive" / "old.pdf", root) is True
    assert is_rejected_drop_path(root / "failed" / "bad.pdf", root) is True
    assert is_rejected_drop_path(external, root) is False


def test_pool_signal_bridge_and_main_window_close_teardown(
    qapp: Any, runtime_root: Path
) -> None:
    from pii_redactor.config import PolicyConfig, check_models_fast
    from pii_redactor.gui.app import SingleInstancePipe
    from pii_redactor.gui.main_window import MainWindow, PoolSignalBridge

    bridge = PoolSignalBridge()
    received: list[str] = []
    bridge.task_completed.connect(lambda tid, _env, _d: received.append(tid))
    bridge.emit_task_done("t1", None, runtime_root / "output")
    assert received == ["t1"]

    bridge.cancel()
    assert bridge.is_cancelled is True
    bridge.emit_task_done("t2", None, runtime_root / "output")
    assert received == ["t1"]  # must not emit after cancel

    models_dir = Path(__file__).resolve().parents[1] / "models"
    model_paths = check_models_fast(models_dir)
    pipe = SingleInstancePipe(pipe_name=f"pii-test-close-{os.getpid()}")
    assert pipe.listen() is True

    win = MainWindow(
        root=runtime_root,
        model_paths=model_paths,
        cfg=PolicyConfig(),
        pipe=pipe,
        vault_path=runtime_root / "vault.dpapi",
    )
    win.close()
    qapp.processEvents()
    assert pipe.is_listening is False
    assert win._bridge.is_cancelled is True


def test_single_instance_pipe_forward_and_ack_timeout_under_airgap(
    qapp: Any, block_network_sockets: None, tmp_path: Path
) -> None:
    import json
    import subprocess
    import sys
    import time

    from PySide6.QtNetwork import QLocalServer

    from pii_redactor.gui.app import SingleInstancePipe

    _ = block_network_sockets
    pipe_name = f"pii-test-ipc-{os.getpid()}-ok"
    server_pipe = SingleInstancePipe(pipe_name=pipe_name)
    assert server_pipe.listen() is True

    got: list[tuple[list[Path], bool]] = []
    server_pipe.paths_received.connect(lambda ps, adm: got.append((ps, adm)))

    sample = tmp_path / "sample.pdf"
    sample.write_bytes(b"%PDF-1.4")

    # Spawn a real second process to exercise genuine cross-process QLocalSocket IPC
    client_code = (
        "import json, os; from pathlib import Path; "
        "os.environ['QT_QPA_PLATFORM']='offscreen'; "
        "from PySide6.QtCore import QCoreApplication; "
        "app = QCoreApplication([]); "
        "from pii_redactor.gui.app import SingleInstancePipe; "
        f"res = SingleInstancePipe.try_forward_to_running({pipe_name!r}, "
        f"[Path({str(sample)!r})], timeout_ms=2000, is_admin=True); "
        "print(json.dumps(list(res)))"
    )
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    proc = subprocess.Popen(
        [sys.executable, "-c", client_code],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        close_fds=True,
        creationflags=creationflags,
        text=True,
    )
    deadline = time.monotonic() + 8.0
    while proc.poll() is None and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.01)
    out, err = proc.communicate(timeout=2.0)
    qapp.processEvents()
    server_pipe.close()

    assert proc.returncode == 0, err
    client_res = json.loads(out.strip().splitlines()[-1])
    assert client_res[0] is True
    assert client_res[2] == "ok"
    assert len(got) == 1
    assert got[0][0] == [sample]
    assert got[0][1] is True

    # Verify ACK timeout when a frozen QLocalServer accepts but never replies
    hung_name = f"pii-test-ipc-{os.getpid()}-hung"
    hung_server = QLocalServer()
    QLocalServer.removeServer(hung_name)
    assert hung_server.listen(hung_name) is True
    try:
        ok, _, status = SingleInstancePipe.try_forward_to_running(
            hung_name, [sample], timeout_ms=200
        )
        assert ok is False
        assert status == "ack_timeout"
    finally:
        hung_server.close()


def test_pythonw_stdio_guard_cli_gui_short_circuit_and_zero_top_level_qt(
    runtime_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    import json
    import subprocess
    import sys

    from pii_redactor import cli
    from pii_redactor.gui.app import (
        GuiEventLogger,
        harden_windowless_stdio,
        install_zero_plaintext_excepthook,
    )

    # 1. Zero-plaintext GuiEventLogger + excepthook
    orig_hook = sys.excepthook
    try:
        ev_logger = install_zero_plaintext_excepthook(runtime_root / "logs")
        assert isinstance(ev_logger, GuiEventLogger)
        try:
            raise ValueError("绝密姓名 440101199001011234 C:\\Users\\secret\\file.pdf")
        except ValueError as exc:
            sys.excepthook(type(exc), exc, exc.__traceback__)
    finally:
        sys.excepthook = orig_hook

    gui_logs = list((runtime_root / "logs").glob("gui_events_*.jsonl"))
    assert len(gui_logs) == 1
    log_text = gui_logs[0].read_text(encoding="utf-8")
    assert "绝密姓名" not in log_text
    assert "440101199001011234" not in log_text
    assert "secret" not in log_text
    rec = json.loads(log_text.strip())
    assert rec["exc_type"] == "ValueError"
    assert rec["error_code"] == "ERR_RUNTIME"

    # 2. harden_windowless_stdio binds None streams to devnull
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    harden_windowless_stdio()
    assert sys.stdout is not None and not isinstance(sys.stdout, io.StringIO)
    assert sys.stderr is not None

    # 3. cli.main(["gui"]) short-circuits before check_models_fast / RedactionPipeline
    called_gui: list[tuple[Path, list[Path]]] = []

    def _fake_run_gui(root: Path, initial_paths: list[Path] | None = None) -> int:
        called_gui.append((root, list(initial_paths or [])))
        return 0

    def _forbid_pipeline(*_a: object, **_kw: object) -> None:
        raise AssertionError("RedactionPipeline must not initialize during cli gui dispatch")

    monkeypatch.setattr("pii_redactor.gui.app.run_gui", _fake_run_gui)
    monkeypatch.setattr(cli, "RedactionPipeline", _forbid_pipeline)
    rc = cli.main(["gui", "--root", str(runtime_root)])
    assert rc == 0
    assert len(called_gui) == 1

    # 4. Clean subprocess check: importing cli, pool, worker, pii_drop never imports PySide6
    probe = (
        "import sys; "
        "import pii_redactor.cli, pii_redactor.core.pool, pii_redactor.core.worker; "
        "assert 'PySide6' not in sys.modules, 'PySide6 leaked at top level'; "
        "print('ZERO_QT_OK')"
    )
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        close_fds=True,
        creationflags=creationflags,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "ZERO_QT_OK" in proc.stdout


def test_v111_queue_filtering_checkboxes_stats_and_hover_zoom_preview(
    qapp: Any, tmp_path: Path
) -> None:
    import io

    from PIL import Image
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent

    from pii_redactor.gui.queue_model import (
        QueueItem,
        QueueItemDelegate,
        QueueListView,
        RedactionQueueModel,
        build_file_drag_mime,
        format_item_stat_summary,
    )
    from pii_redactor.types import ErrorCode, ReviewReason, RouteTarget

    _ = qapp
    ok_a = tmp_path / "a_TM.pdf"
    ok_b = tmp_path / "b_TM.png"
    rev_c = tmp_path / "_review_needed" / "c_TM.png"
    rev_c.parent.mkdir(parents=True, exist_ok=True)
    ok_a.write_bytes(b"%PDF-1.4")
    ok_b.write_bytes(b"png")
    rev_c.write_bytes(b"png")

    buf = io.BytesIO()
    Image.new("RGB", (120, 160), (220, 220, 210)).save(buf, format="PNG")
    thumb_bytes = buf.getvalue()

    model = RedactionQueueModel()
    model.prepend_item(
        QueueItem(
            task_id="fail_1",
            output_filename=None,
            route_target=RouteTarget.FAILED,
            output_path=None,
            error_code=ErrorCode.ERR_PDF_ENCRYPTED,
        )
    )
    model.prepend_item(
        QueueItem(
            task_id="rev_1",
            output_filename="c_TM.png",
            route_target=RouteTarget.REVIEW_NEEDED,
            output_path=rev_c,
            review_reasons=(ReviewReason.CHAT_UI_SUSPECTED_UNROUTED,),
            thumb_png_bytes=thumb_bytes,
            page_count=1,
            redaction_count=2,
        )
    )
    model.prepend_item(
        QueueItem(
            task_id="ok_2",
            output_filename="b_TM.png",
            route_target=RouteTarget.OUTPUT,
            output_path=ok_b,
            thumb_png_bytes=thumb_bytes,
            page_count=1,
            redaction_count=0,
        )
    )
    model.prepend_item(
        QueueItem(
            task_id="ok_1",
            output_filename="a_TM.pdf",
            route_target=RouteTarget.OUTPUT,
            output_path=ok_a,
            thumb_png_bytes=thumb_bytes,
            page_count=4,
            redaction_count=11,
        )
    )

    assert model.counts() == {"all": 4, "ok": 2, "review": 1, "fail": 1, "checked": 0}
    assert format_item_stat_summary(model.item_at(0)) == "4 页 · 涂黑 11 处"  # type: ignore[arg-type]
    assert format_item_stat_summary(model.item_at(1)) == "1 页 · 未检出敏感项"  # type: ignore[arg-type]

    # Filter modes
    model.set_filter("review")
    assert model.rowCount() == 1
    assert model.item_at(0) is not None and model.item_at(0).task_id == "rev_1"
    model.set_filter("fail")
    assert model.rowCount() == 1
    model.set_filter("ok")
    assert model.rowCount() == 2

    # Checkbox select-all only checks OUTPUT items
    model.set_all_output_checked(True)
    assert model.counts()["checked"] == 2
    mime = build_file_drag_mime(model.checked_output_items())
    assert mime is not None and len(mime.urls()) == 2
    model.set_filter("all")
    assert model.rowCount() == 4

    # Hover over thumbnail triggers floating zoomed preview popup
    view = QueueListView()
    delegate = QueueItemDelegate(view)
    view.setModel(model)
    view.setItemDelegate(delegate)
    view.resize(420, 320)
    view.show()

    idx0 = model.index(0, 0)
    row_rect = view.visualRect(idx0)
    t_center = QueueItemDelegate.thumb_rect(row_rect).center()
    move_in = QMouseEvent(
        QEvent.Type.MouseMove,
        QPointF(t_center),
        QPointF(view.viewport().mapToGlobal(t_center)),
        Qt.MouseButton.NoButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    view.mouseMoveEvent(move_in)
    assert view.preview_popup.isVisible() is True
    assert view.preview_popup.current_task_id == "ok_1"

    # Moving away from thumbnail hides popup
    far_pt = QPointF(float(row_rect.right() - 10), float(row_rect.center().y()))
    move_out = QMouseEvent(
        QEvent.Type.MouseMove,
        far_pt,
        QPointF(view.viewport().mapToGlobal(far_pt.toPoint())),
        Qt.MouseButton.NoButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    view.mouseMoveEvent(move_out)
    assert view.preview_popup.isVisible() is False
    view.close()


def test_v112_edge_island_peek_clear_source_btn_and_smart_copy(
    qapp: Any, tmp_path: Path
) -> None:
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent

    from pii_redactor.gui.edge_island import EdgeIslandWidget
    from pii_redactor.gui.queue_model import QueueItem, QueueItemDelegate
    from pii_redactor.types import ErrorCode, RouteTarget

    ok_file = tmp_path / "done_TM.pdf"
    ok_file.write_bytes(b"%PDF-1.4")
    src_file = tmp_path / "orig_encrypted.pdf"
    src_file.write_bytes(b"%PDF-1.4")

    ready_items = [
        QueueItem(
            task_id="ok_1",
            output_filename=ok_file.name,
            route_target=RouteTarget.OUTPUT,
            output_path=ok_file,
            checked=True,
        )
    ]

    # 1. Delegate exposes "source" button for failed items with source_path
    fail_item = QueueItem(
        task_id="fail_src",
        output_filename=None,
        route_target=RouteTarget.FAILED,
        output_path=None,
        error_code=ErrorCode.ERR_PDF_ENCRYPTED,
        source_path=src_file,
    )
    from PySide6.QtCore import QRect

    rects = QueueItemDelegate.button_rects(QRect(0, 0, 400, 74), fail_item)
    assert "source" in rects

    # 2. EdgeIslandWidget: compact size, peek hide, clear button, smart copy Ctrl+C
    island = EdgeIslandWidget(
        get_ready_items=lambda: ready_items,
        is_rejected_path=lambda _p: False,
    )
    island.show()
    assert island.width() <= 40

    # Idle peek hide shrinks to thin edge strip
    island.set_peek_hidden(True)
    assert island.is_peek_hidden is True
    assert island.width() <= 12

    # When tasks complete with ready OUTPUT items, island exits peek & shows copy mode
    island.update_state(
        running=False,
        done=1,
        total=1,
        ready_count=1,
        warn_count=0,
        total_queue_count=1,
    )
    assert island.is_peek_hidden is False

    # Click middle clear button emits clear_queue_requested
    cleared: list[int] = []
    island.clear_queue_requested.connect(lambda: cleared.append(1))
    clear_pt = island._zone_rects()["clear"].center()
    press_c = QMouseEvent(
        QEvent.Type.MouseButtonPress,
        QPointF(clear_pt),
        QPointF(island.mapToGlobal(clear_pt)),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    rel_c = QMouseEvent(
        QEvent.Type.MouseButtonRelease,
        QPointF(clear_pt),
        QPointF(island.mapToGlobal(clear_pt)),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    island.mousePressEvent(press_c)
    island.mouseReleaseEvent(rel_c)
    assert cleared == [1]

    # Click bottom action button when ready_count > 0 copies CF_HDROP to clipboard (Ctrl+C)
    copied_counts: list[int] = []
    island.copy_done_notice.connect(copied_counts.append)
    act_pt = island._zone_rects()["action"].center()
    press_a = QMouseEvent(
        QEvent.Type.MouseButtonPress,
        QPointF(act_pt),
        QPointF(island.mapToGlobal(act_pt)),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    rel_a = QMouseEvent(
        QEvent.Type.MouseButtonRelease,
        QPointF(act_pt),
        QPointF(island.mapToGlobal(act_pt)),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    island.mousePressEvent(press_a)
    island.mouseReleaseEvent(rel_a)
    assert copied_counts == [1]
    clip_mime = qapp.clipboard().mimeData()
    assert clip_mime is not None and clip_mime.hasUrls()
    assert Path(clip_mime.urls()[0].toLocalFile()).name == ok_file.name

    island.close()


def test_v113_unified_intake_4icon_island_and_zero_disk_screen_capture(
    qapp: Any,
) -> None:
    from PySide6.QtCore import QEvent, QPointF, QRect, Qt
    from PySide6.QtGui import QColor, QImage, QKeyEvent, QMouseEvent, QPixmap

    from pii_redactor.gui.edge_island import EdgeIslandWidget
    from pii_redactor.gui.icons import build_snip_icon
    from pii_redactor.gui.screen_capture import (
        ScreenCaptureOverlay,
        crop_qimage_to_png_bytes,
    )

    _ = qapp
    assert not build_snip_icon().isNull()

    # 1. 4-icon EdgeIslandWidget exposes snip zone and emits screen_capture_requested
    island = EdgeIslandWidget(
        get_ready_items=lambda: [],
        is_rejected_path=lambda _p: False,
    )
    island.show()
    zones = island._zone_rects()
    assert set(zones.keys()) == {"logo", "snip", "clear", "action"}
    assert island.width() <= 40
    assert island.height() <= 160

    snipped: list[int] = []
    island.screen_capture_requested.connect(lambda: snipped.append(1))
    snip_pt = zones["snip"].center()
    island.mousePressEvent(
        QMouseEvent(
            QEvent.Type.MouseButtonPress,
            QPointF(snip_pt),
            QPointF(island.mapToGlobal(snip_pt)),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
    )
    island.mouseReleaseEvent(
        QMouseEvent(
            QEvent.Type.MouseButtonRelease,
            QPointF(snip_pt),
            QPointF(island.mapToGlobal(snip_pt)),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
    )
    assert snipped == [1]
    island.close()

    # 2. Pure in-memory crop_qimage_to_png_bytes + ScreenCaptureOverlay selection & Esc cancel
    img = QImage(120, 80, QImage.Format.Format_RGBA8888)
    img.fill(QColor(245, 240, 232, 255))
    png_bytes, sha = crop_qimage_to_png_bytes(img, QRect(10, 10, 40, 30))
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(sha) == 64

    pm = QPixmap.fromImage(img)
    captured: list[tuple[bytes, str]] = []
    overlay = ScreenCaptureOverlay(pm, QRect(0, 0, 120, 80))
    overlay.captured_png.connect(lambda b, h: captured.append((b, h)))
    overlay.mousePressEvent(
        QMouseEvent(
            QEvent.Type.MouseButtonPress,
            QPointF(10, 10),
            QPointF(10, 10),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
    )
    overlay.mouseMoveEvent(
        QMouseEvent(
            QEvent.Type.MouseMove,
            QPointF(60, 50),
            QPointF(60, 50),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
    )
    overlay.mouseReleaseEvent(
        QMouseEvent(
            QEvent.Type.MouseButtonRelease,
            QPointF(60, 50),
            QPointF(60, 50),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
    )
    assert len(captured) == 1
    assert captured[0][0].startswith(b"\x89PNG\r\n\x1a\n")

    cancelled: list[int] = []
    overlay2 = ScreenCaptureOverlay(pm, QRect(0, 0, 120, 80))
    overlay2.capture_cancelled.connect(lambda: cancelled.append(1))
    overlay2.keyPressEvent(
        QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
    )
    assert cancelled == [1]


def test_v114_settings_password_lock_island_hover_zone_and_unified_output_bar(
    qapp: Any, tmp_path: Path
) -> None:
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent

    from pii_redactor.gui.edge_island import EdgeIslandWidget
    from pii_redactor.gui.main_window import _BundleActionButton
    from pii_redactor.gui.queue_model import QueueItem, RedactionQueueModel
    from pii_redactor.gui.settings_dialog import SettingsDialog
    from pii_redactor.types import RouteTarget

    _ = qapp
    vault_path = tmp_path / "v114_vault.dpapi"
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)

    # 1. SettingsDialog first-time password setup -> unlock -> lock on close -> verify unlock
    dlg = SettingsDialog(
        vault_path=vault_path,
        config_dir=cfg_dir,
        current_mode="auto",
        current_edge="right",
    )
    dlg.switch_tab(1)
    assert dlg._vault_stack.currentIndex() == 0  # setup gate
    dlg._setup_pwd1.setText("2468")
    dlg._setup_pwd2.setText("2468")
    dlg._handle_setup_password()
    assert dlg.is_vault_unlocked is True
    assert dlg._vault_stack.currentIndex() == 2  # full VaultPanel

    # Relock clears unlock state & switches to unlock gate
    dlg.lock_vault()
    assert dlg.is_vault_unlocked is False
    assert dlg._vault_stack.currentIndex() == 1

    # Wrong password rejected, right password unlocks
    dlg._unlock_pwd.setText("0000")
    dlg._handle_unlock()
    assert dlg.is_vault_unlocked is False
    dlg._unlock_pwd.setText("2468")
    dlg._handle_unlock()
    assert dlg.is_vault_unlocked is True
    dlg.close()
    assert dlg.is_vault_unlocked is False

    # 2. EdgeIsland hover timer ONLY activates on top "logo" zone, never on "snip"
    island = EdgeIslandWidget(
        get_ready_items=lambda: [],
        is_rejected_path=lambda _p: False,
    )
    island.show()
    snip_pt = island._zone_rects()["snip"].center()
    island.mouseMoveEvent(
        QMouseEvent(
            QEvent.Type.MouseMove,
            QPointF(snip_pt),
            QPointF(island.mapToGlobal(snip_pt)),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
    )
    assert island._hover_timer.isActive() is False
    logo_pt = island._zone_rects()["logo"].center()
    island.mouseMoveEvent(
        QMouseEvent(
            QEvent.Type.MouseMove,
            QPointF(logo_pt),
            QPointF(island.mapToGlobal(logo_pt)),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
    )
    assert island._hover_timer.isActive() is True
    island.close()

    # 3. Unified _BundleActionButton emits copy_clicked on single click when checked > 0
    qm = RedactionQueueModel()
    out_file = tmp_path / "ok_TM.pdf"
    out_file.write_bytes(b"%PDF-1.4")
    qm.prepend_item(
        QueueItem(
            task_id="t1",
            output_filename=out_file.name,
            route_target=RouteTarget.OUTPUT,
            output_path=out_file,
            checked=True,
        )
    )
    btn = _BundleActionButton(qm)
    btn.set_checked_count(1)
    clicked: list[int] = []
    btn.copy_clicked.connect(lambda: clicked.append(1))
    btn.mousePressEvent(
        QMouseEvent(
            QEvent.Type.MouseButtonPress,
            QPointF(10, 10),
            QPointF(10, 10),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
    )
    btn.mouseReleaseEvent(
        QMouseEvent(
            QEvent.Type.MouseButtonRelease,
            QPointF(10, 10),
            QPointF(10, 10),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
    )
    assert clicked == [1]
    assert btn.height() == 32
    assert "⋮⋮" not in btn.text()


def test_v114_release_row_clears_review_banner_and_syncs_telemetry(
    qapp: Any, runtime_root: Path
) -> None:
    from PIL import Image

    from pii_redactor.config import PolicyConfig
    from pii_redactor.gui.main_window import MainWindow
    from pii_redactor.gui.queue_model import QueueItem
    from pii_redactor.types import EntryMode, ModelPaths, ReviewReason, RouteTarget

    _ = qapp
    review_dir = runtime_root / "output" / "_review_needed" / "20261214_010000"
    review_dir.mkdir(parents=True, exist_ok=True)
    rev_file = review_dir / "snip_TM.png"
    Image.new("RGB", (40, 30), (240, 240, 240)).save(rev_file, format="PNG")

    models = ModelPaths(
        ocr_det=runtime_root / "models" / "det.onnx",
        ocr_rec=runtime_root / "models" / "rec.onnx",
        ocr_cls=runtime_root / "models" / "cls.onnx",
        ocr_keys=runtime_root / "models" / "keys.txt",
        face_yunet=runtime_root / "models" / "yunet.onnx",
    )
    win = MainWindow(
        root=runtime_root,
        model_paths=models,
        cfg=PolicyConfig(),
        vault_path=runtime_root / "vault_test.dpapi",
    )
    try:
        win._skip_close_prompt = True
        assert win._btn_open_output.height() == win._bundle_action_btn.height() == 32

        win.queue_model.prepend_item(
            QueueItem(
                task_id="snip_rev_1",
                output_filename=rev_file.name,
                route_target=RouteTarget.REVIEW_NEEDED,
                output_path=rev_file,
                review_reasons=(ReviewReason.DOC_ZERO_CONTENT,),
                entry_mode=EntryMode.CLIPBOARD,
            )
        )
        win._pending_clip_review = ("snip_rev_1", "a" * 64, rev_file)
        win._clip_review_banner.setVisible(True)
        win._refresh_telemetry_ui()
        assert "需复核 1" in win._tele_summary.text()

        # Releasing the row must hide the clipboard review banner and sync telemetry to 0 review
        win._release_queue_row(0, write_clip_if_pending=False)
        assert win._pending_clip_review is None
        assert win._clip_review_banner.isVisible() is False
        assert "通过 1" in win._tele_summary.text()
        assert "需复核 0" in win._tele_summary.text()
    finally:
        win.force_quit()


def test_v114_autostart_command_and_settings_toggle(qapp: Any, tmp_path: Path) -> None:
    from pii_redactor.gui.app import build_autostart_command
    from pii_redactor.gui.settings_dialog import SettingsDialog

    _ = qapp
    cmd = build_autostart_command(tmp_path)
    assert "pii_drop.py" in cmd
    assert "--start-minimized" in cmd

    state = {"on": False}
    dlg = SettingsDialog(
        vault_path=tmp_path / "v.dpapi",
        config_dir=tmp_path / "cfg",
        current_mode="auto",
        current_edge="right",
        get_autostart=lambda: state["on"],
        set_autostart=lambda v: (state.__setitem__("on", v) is None),
    )
    assert dlg._btn_autostart.text() == "未开启"
    dlg._handle_autostart_toggle()
    assert state["on"] is True
    assert dlg._btn_autostart.text() == "已开启"
    dlg._handle_autostart_toggle()
    assert state["on"] is False
    assert dlg._btn_autostart.text() == "未开启"
    dlg.close()


def test_v12_frozen_autostart_and_settings_persistence_roundtrip(
    qapp: Any, runtime_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    from pii_redactor.config import PolicyConfig
    from pii_redactor.gui.app import build_autostart_command
    from pii_redactor.gui.main_window import MainWindow
    from pii_redactor.paths import RuntimePaths
    from pii_redactor.types import ModelPaths
    from pii_redactor.user_settings import load_user_settings

    _ = qapp
    # Frozen autostart command points directly to sys.executable without pii_drop.py
    fake_exe = tmp_path / "app" / "pii-redactor.exe"
    fake_exe.parent.mkdir(parents=True)
    fake_exe.write_bytes(b"")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_exe))
    frozen_cmd = build_autostart_command(tmp_path)
    assert str(fake_exe.resolve()) in frozen_cmd
    assert "pii_drop.py" not in frozen_cmd
    assert "--start-minimized" in frozen_cmd
    monkeypatch.undo()

    # Settings persistence via SettingsDialog & EdgeIslandWidget right-click + startup reload
    data_dir = tmp_path / "user_data"
    app_dir = runtime_root
    default_out = data_dir / "output"
    work_dir = tmp_path / "Work"
    custom_out = work_dir / "Redacted"
    custom_out.mkdir(parents=True)
    rp = RuntimePaths(app_dir=app_dir, data_dir=data_dir, output_dir=default_out)
    models = ModelPaths(
        ocr_det=runtime_root / "models" / "det.onnx",
        ocr_rec=runtime_root / "models" / "rec.onnx",
        ocr_cls=runtime_root / "models" / "cls.onnx",
        ocr_keys=runtime_root / "models" / "keys.txt",
        face_yunet=runtime_root / "models" / "yunet.onnx",
    )

    win = MainWindow(
        root=data_dir,
        model_paths=models,
        cfg=PolicyConfig(),
        vault_path=data_dir / "vault.dpapi",
        runtime_paths=rp,
    )
    try:
        win._skip_close_prompt = True
        # Change output_dir through SettingsDialog helper
        assert win.settings_dialog._apply_candidate_output_dir(custom_out) is True
        assert win._runtime_paths.output_dir == custom_out.resolve()
        assert win._session_batch_dir is None

        # Change dock edge through EdgeIslandWidget signal (simulating right-click menu)
        win.edge_island.set_dock_edge("left")
        win.edge_island.dock_edge_changed.emit("left")
        win.set_recognition_mode("chat")

        loaded, fallback = load_user_settings(data_dir, default_out)
        assert fallback is False
        assert loaded.output_dir == custom_out.resolve()
        assert loaded.dock_edge == "left"
        assert loaded.mode == "chat"

        # Startup reload into a fresh MainWindow populates mode, dock_edge, and output_dir
        win2 = MainWindow(
            root=data_dir,
            model_paths=models,
            cfg=PolicyConfig(),
            vault_path=data_dir / "vault.dpapi",
            runtime_paths=rp,
            user_settings=loaded,
        )
        try:
            win2._skip_close_prompt = True
            assert win2._runtime_paths.output_dir == custom_out.resolve()
            assert win2.edge_island.dock_edge == "left"
            assert win2._current_mode == "chat"
            # Self-drop check rejects custom_out & child, but allows parent work_dir
            assert win2._is_rejected_path(custom_out) is True
            assert win2._is_rejected_path(custom_out / "sub.pdf") is True
            assert win2._is_rejected_path(work_dir) is False
        finally:
            win2.force_quit(skip_prompt=True, wait_workers=False)
    finally:
        win.force_quit(skip_prompt=True, wait_workers=False)


def test_v12_restart_manager_session_end_skips_prompt_with_inflight_tasks(
    qapp: Any, runtime_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import MagicMock

    from pii_redactor.config import PolicyConfig
    from pii_redactor.core.pool import PoolStatus
    from pii_redactor.gui.app import _WM_ENDSESSION, _WM_QUERYENDSESSION, WindowsSessionEndFilter
    from pii_redactor.gui.main_window import MainWindow
    from pii_redactor.types import ModelPaths

    _ = qapp
    models = ModelPaths(
        ocr_det=runtime_root / "models" / "det.onnx",
        ocr_rec=runtime_root / "models" / "rec.onnx",
        ocr_cls=runtime_root / "models" / "cls.onnx",
        ocr_keys=runtime_root / "models" / "keys.txt",
        face_yunet=runtime_root / "models" / "yunet.onnx",
    )
    win = MainWindow(
        root=runtime_root,
        model_paths=models,
        cfg=PolicyConfig(),
        vault_path=runtime_root / "vault_rm.dpapi",
    )
    win.show()
    qapp.processEvents()
    # Simulate in-flight workers and verify QMessageBox is NEVER constructed
    monkeypatch.setattr(
        win._pool,
        "status_snapshot",
        lambda: PoolStatus(
            warm_alive=True,
            burst_workers=2,
            in_flight_count=3,
            last_error=None,
        ),
    )
    msgbox_mock = MagicMock(side_effect=AssertionError("Modal QMessageBox must not appear"))
    monkeypatch.setattr("pii_redactor.gui.main_window.QMessageBox", msgbox_mock)

    shutdown_calls: list[bool] = []
    orig_shutdown = win._pool.shutdown

    def _track_shutdown(*, wait: bool = True, timeout_s: float = 1.0) -> None:
        shutdown_calls.append(wait)
        orig_shutdown(wait=wait, timeout_s=timeout_s)

    monkeypatch.setattr(win._pool, "shutdown", _track_shutdown)

    filt = WindowsSessionEndFilter(
        lambda: win.force_quit(skip_prompt=True, wait_workers=False)
    )
    handled, res_code = filt.handle_session_end_message(_WM_QUERYENDSESSION, 1)
    assert handled is True
    assert res_code == 1
    assert win._force_quit is True
    assert win._skip_close_prompt is True
    assert shutdown_calls == [False]
    assert msgbox_mock.call_count == 0

    # Subsequent WM_ENDSESSION must be idempotent
    handled2, res_code2 = filt.handle_session_end_message(_WM_ENDSESSION, 1)
    assert handled2 is True
    assert res_code2 == 0
    assert len(shutdown_calls) == 1


def test_v12_five_process_cold_start_single_instance_concurrency(
    tmp_path: Path,
) -> None:
    import json
    import subprocess
    import sys

    pipe_name = f"pii-v12-cold-race-{os.getpid()}"
    result_file = tmp_path / "received.json"
    worker_script = tmp_path / "cold_worker.py"
    worker_script.write_text(
        "\n".join(
            [
                "import json, sys",
                "from pathlib import Path",
                "from PySide6.QtCore import QTimer",
                "from PySide6.QtWidgets import QApplication",
                "from pii_redactor.gui.app import (",
                "    SingleInstancePipe,",
                "    StartupMutex,",
                "    default_startup_mutex_name,",
                ")",
                "pipe_name = sys.argv[1]",
                "payload_path = Path(sys.argv[2])",
                "out_json = Path(sys.argv[3])",
                "app = QApplication(sys.argv[:1])",
                "ok, _, _ = SingleInstancePipe.try_forward_to_running(pipe_name, [payload_path])",
                "if ok:",
                "    sys.exit(0)",
                "lock = StartupMutex(default_startup_mutex_name(pipe_name))",
                "lock.acquire()",
                "ok, _, _ = SingleInstancePipe.try_forward_to_running(pipe_name, [payload_path])",
                "if ok:",
                "    lock.release()",
                "    sys.exit(0)",
                "pipe = SingleInstancePipe(pipe_name=pipe_name)",
                "if not pipe.listen():",
                "    ok, _, _ = SingleInstancePipe.try_forward_to_running(",
                "        pipe_name, [payload_path]",
                "    )",
                "    lock.release()",
                "    sys.exit(0 if ok else 2)",
                "collected = [str(payload_path)]",
                "def _on_paths(paths, _admin):",
                "    for p in paths:",
                "        collected.append(str(p))",
                "    if len(collected) >= 5:",
                "        out_json.write_text(json.dumps(collected), encoding='utf-8')",
                "        pipe.close()",
                "        app.quit()",
                "pipe.paths_received.connect(_on_paths)",
                "QTimer.singleShot(0, lock.release)",
                "QTimer.singleShot(10000, lambda: (",
                "    out_json.write_text(json.dumps(collected), encoding='utf-8'),",
                "    pipe.close(),",
                "    app.quit(),",
                "))",
                "sys.exit(app.exec())",
            ]
        ),
        encoding="utf-8",
    )

    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen"}
    sample_files = [tmp_path / f"img_{i}.png" for i in range(5)]
    for sf in sample_files:
        sf.write_bytes(b"png")

    procs = [
        subprocess.Popen(
            [sys.executable, str(worker_script), pipe_name, str(sf), str(result_file)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for sf in sample_files
    ]
    exit_codes = [p.wait(timeout=15) for p in procs]
    assert exit_codes == [0, 0, 0, 0, 0]
    assert result_file.is_file()
    collected = json.loads(result_file.read_text(encoding="utf-8"))
    assert len(collected) == 5
    assert set(collected) == {str(sf) for sf in sample_files}


def test_edge_island_tracks_screen_geometry_and_dpi_changes(
    qapp: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PySide6.QtGui import QGuiApplication

    from pii_redactor.gui.edge_island import EdgeIslandWidget

    _ = qapp

    class _FakeScreen:
        def __init__(self, rect: QRect, dpr: float = 1.5) -> None:
            self._rect = rect
            self._dpr = dpr
            self.geometryChanged = _FakeSignal()
            self.availableGeometryChanged = _FakeSignal()
            self.logicalDotsPerInchChanged = _FakeSignal()
            self.physicalDotsPerInchChanged = _FakeSignal()

        def availableGeometry(self) -> QRect:
            return self._rect

        def devicePixelRatio(self) -> float:
            return self._dpr

    class _FakeSignal:
        def __init__(self) -> None:
            self._slots: list[Any] = []

        def connect(self, slot: Any) -> None:
            self._slots.append(slot)

        def disconnect(self, slot: Any) -> None:
            if slot in self._slots:
                self._slots.remove(slot)

        def emit(self, *args: Any) -> None:
            for s in list(self._slots):
                s(*args)

    fake_screen = _FakeScreen(QRect(0, 0, 1707, 928), dpr=1.5)
    monkeypatch.setattr(QGuiApplication, "primaryScreen", staticmethod(lambda: fake_screen))

    island = EdgeIslandWidget(
        get_ready_items=lambda: [],
        is_rejected_path=lambda _p: False,
    )
    try:
        # Initial right-edge dock matches 1707px logical width
        assert island.width() == 38
        assert island.height() == 156
        assert island.geometry().right() == 1706

        # Simulate monitor resolution & DPI change (150% -> 100%, 2560x1392)
        fake_screen._rect = QRect(0, 0, 2560, 1392)
        fake_screen._dpr = 1.0
        fake_screen.availableGeometryChanged.emit(fake_screen._rect)
        fake_screen.logicalDotsPerInchChanged.emit(96.0)
        assert island._needs_surface_resync is True
        assert island._reposition_timer.isActive() is True

        # Trigger coalesced reposition immediately
        island._reposition_timer.stop()
        island._on_reposition_timeout()
        assert island.width() == 38
        assert island.height() == 156
        assert island.geometry().right() == 2559
        assert island._needs_surface_resync is False

        # Left and top dock edges align cleanly to new screen bounds
        island.set_dock_edge("left")
        assert island.geometry().left() == 0
        island.set_dock_edge("top")
        assert island.geometry().top() == 0
        assert island.width() == 166
        assert island.height() == 38

        # DevicePixelRatioChange event flags surface resync
        island.set_dock_edge("right")
        dpr_ev = QEvent(QEvent.Type.DevicePixelRatioChange)
        island.event(dpr_ev)
        assert island._needs_surface_resync is True
    finally:
        island.close()


def test_settings_vault_zero_plaintext_in_ram_before_unlock_and_after_lock(
    qapp: Any, tmp_path: Path
) -> None:
    from PySide6.QtCore import Qt

    from pii_redactor.core.secret_vault import add_vault_words, set_vault_password
    from pii_redactor.gui.settings_dialog import SettingsDialog

    _ = qapp
    vault_path = tmp_path / "ram_guard_vault.dpapi"
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    add_vault_words(vault_path, ["敏感姓名甲", "敏感单位乙", "测试学校丙"], target="custom")
    set_vault_password(vault_path, "2468")

    dlg = SettingsDialog(
        vault_path=vault_path,
        config_dir=cfg_dir,
        current_mode="auto",
        current_edge="right",
    )
    try:
        # Before unlock: zero plaintext in RAM
        assert dlg.vault_panel.model.rowCount() == 0
        assert dlg.vault_panel.model._row_secrets == {}

        # Switch to vault tab (still locked): must STILL hold zero plaintext
        dlg.switch_tab(1)
        assert dlg.vault_panel.model.rowCount() == 0
        assert dlg.vault_panel.model._row_secrets == {}

        # Unlock with right password -> loads 3 words; search filter preserves masked DisplayRole
        dlg._unlock_pwd.setText("2468")
        dlg._handle_unlock()
        assert dlg.is_vault_unlocked is True
        assert dlg.vault_panel.model.rowCount() == 3
        dlg.vault_panel._search_input.setText("学校")
        assert dlg.vault_panel.model.rowCount() == 1
        disp = dlg.vault_panel.model.data(
            dlg.vault_panel.model.index(0, 0), int(Qt.ItemDataRole.DisplayRole)
        )
        assert disp == "测***丙"

        # Lock -> immediately purges RAM
        dlg.lock_vault()
        assert dlg.vault_panel.model.rowCount() == 0
        assert dlg.vault_panel.model._row_secrets == {}
    finally:
        dlg.close()


def test_clipboard_rgb_fast_path_and_deferred_ole_flush(
    qapp: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import numpy as np
    from PySide6.QtGui import QColor, QImage

    from pii_redactor.gui import clipboard_bridge as cb

    # 1. Odd width (13x9) RGB32 and RGB888 fast path vs RGBA8888 reference
    img_rgb32 = QImage(13, 9, QImage.Format.Format_RGB32)
    img_rgb32.fill(QColor(21, 134, 240))
    img_rgb32.setPixelColor(12, 8, QColor(200, 50, 10))
    rgb_a, sha_a = cb.qimage_to_white_composited_rgb(img_rgb32)
    rgb_b, sha_b = cb.qimage_to_white_composited_rgb(
        img_rgb32.convertToFormat(QImage.Format.Format_RGB888)
    )
    rgb_c, sha_c = cb.qimage_to_white_composited_rgb(
        img_rgb32.convertToFormat(QImage.Format.Format_RGBA8888)
    )
    assert rgb_a.shape == (9, 13, 3)
    assert sha_a == sha_b == sha_c
    assert np.array_equal(rgb_a, rgb_b)
    assert np.array_equal(rgb_a, rgb_c)

    # 2. Semi-transparent ARGB32 composites over pure white
    img_argb = QImage(13, 9, QImage.Format.Format_ARGB32)
    img_argb.fill(QColor(0, 0, 0, 0))
    rgb_t, _ = cb.qimage_to_white_composited_rgb(img_argb)
    assert tuple(int(c) for c in rgb_t[0, 0]) == (255, 255, 255)

    # 3. flush_ole=False skips synchronous flush_os_clipboard while still verifying readback
    flush_calls: list[int] = []
    monkeypatch.setattr(cb, "flush_os_clipboard", lambda: (flush_calls.append(1) or 0))
    png_bytes = cb.rgb_array_to_png_bytes(rgb_a)
    ok, sha_out = cb.write_verified_redacted_image(
        qapp.clipboard(), png_bytes, enforce_os_seq=False, flush_ole=False
    )
    assert ok is True
    assert sha_out == sha_a
    assert flush_calls == []


def test_hidden_island_or_tray_surfaces_window_on_clipboard_review_needed(
    qapp: Any, runtime_root: Path
) -> None:
    from PIL import Image

    from pii_redactor.config import PolicyConfig
    from pii_redactor.gui.main_window import MainWindow
    from pii_redactor.types import (
        CommitEnvelope,
        EntryMode,
        JobResult,
        ModelPaths,
        ReviewReason,
        RouteTarget,
    )

    _ = qapp
    models = ModelPaths(
        ocr_det=runtime_root / "models" / "det.onnx",
        ocr_rec=runtime_root / "models" / "rec.onnx",
        ocr_cls=runtime_root / "models" / "cls.onnx",
        ocr_keys=runtime_root / "models" / "keys.txt",
        face_yunet=runtime_root / "models" / "yunet.onnx",
    )
    win = MainWindow(
        root=runtime_root,
        model_paths=models,
        cfg=PolicyConfig(),
        vault_path=runtime_root / "vault_island_rev.dpapi",
    )
    try:
        win._skip_close_prompt = True
        win.dock_to_island()
        assert win.isVisible() is False

        tmp_png = runtime_root / "output" / ".rev_clip_test.tmp"
        tmp_png.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (60, 40), (240, 240, 240)).save(tmp_png, format="PNG")
        res = JobResult(
            run_tag="20261216_010000_000_cafe",
            input_sha256_prefix="cafe1234",
            input_ext=".png",
            output_filename=None,
            entry_mode=EntryMode.CLIPBOARD,
            route_target=RouteTarget.REVIEW_NEEDED,
            review_reasons=[ReviewReason.HEADER_OR_PAGE_LOW_OCR_CONF],
            page_count=1,
        )
        env = CommitEnvelope(
            result=res,
            safe_stem="剪贴板截图",
            out_ext=".png",
            tmp_path=tmp_png,
        )
        win._on_clipboard_task_completed("clip_rev_hidden", env, "b" * 64)
        assert win.isVisible() is True
        assert win._clip_review_banner.isVisible() is True
        assert win._island_pinned is True
    finally:
        win.force_quit()


def test_inflight_processing_row_resolves_in_place_and_no_empty_batch_dir_on_skip(
    qapp: Any, runtime_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import Future

    from PIL import Image

    from pii_redactor.config import PolicyConfig
    from pii_redactor.gui.main_window import MainWindow
    from pii_redactor.types import (
        CommitEnvelope,
        EntryMode,
        JobResult,
        ModelPaths,
        RouteTarget,
    )

    _ = qapp
    models = ModelPaths(
        ocr_det=runtime_root / "models" / "det.onnx",
        ocr_rec=runtime_root / "models" / "rec.onnx",
        ocr_cls=runtime_root / "models" / "cls.onnx",
        ocr_keys=runtime_root / "models" / "keys.txt",
        face_yunet=runtime_root / "models" / "yunet.onnx",
    )
    win = MainWindow(
        root=runtime_root,
        model_paths=models,
        cfg=PolicyConfig(),
        vault_path=runtime_root / "vault_inflight.dpapi",
    )
    try:
        win._skip_close_prompt = True
        out_root = runtime_root / "output"
        out_root.mkdir(parents=True, exist_ok=True)

        # 1. Dropping an unsupported .docx creates ZERO empty 脱敏_* batch directories
        bad_doc = tmp_path / "notes.docx"
        bad_doc.write_bytes(b"PK\x03\x04fake")
        before_dirs = {p.name for p in out_root.iterdir() if p.is_dir()}
        submitted_bad = win.enqueue_dropped_paths([bad_doc])
        assert submitted_bad == 0
        after_dirs = {p.name for p in out_root.iterdir() if p.is_dir()}
        assert after_dirs == before_dirs

        # Clear skipped row before testing valid in-flight placeholder resolution
        win.queue_model.clear_items()

        # 2. Dropping a valid file inserts an in-flight placeholder row, then resolves in-place
        good_png = tmp_path / "sample_ok.png"
        Image.new("RGB", (64, 64), (255, 255, 255)).save(good_png, format="PNG")
        pending_futs: list[Future[CommitEnvelope]] = []

        def _fake_submit_batch(tasks: list[Any]) -> list[Future[CommitEnvelope]]:
            futs: list[Future[CommitEnvelope]] = [Future() for _ in tasks]
            pending_futs.extend(futs)
            return futs

        monkeypatch.setattr(win._pool, "submit_batch", _fake_submit_batch)
        submitted_ok = win.enqueue_dropped_paths([good_png])
        assert submitted_ok == 1
        assert win.queue_model.rowCount() == 1
        placeholder = win.queue_model.item_at(0)
        assert placeholder is not None
        assert placeholder.is_processing is True
        assert win.queue_model.counts()["fail"] == 0

        # Complete task -> resolves in-place (rowCount stays 1, is_processing becomes False)
        batch_dir = win._latest_output_dir
        assert batch_dir is not None
        tmp_out = batch_dir / ".done_test.tmp"
        Image.new("RGB", (64, 64), (0, 0, 0)).save(tmp_out, format="PNG")
        env = CommitEnvelope(
            result=JobResult(
                run_tag="20261216_010001_000_1234",
                input_sha256_prefix="12345678",
                input_ext=".png",
                output_filename=None,
                entry_mode=EntryMode.GUI_DROP,
                route_target=RouteTarget.OUTPUT,
                page_count=1,
            ),
            safe_stem="sample_ok",
            out_ext=".png",
            tmp_path=tmp_out,
        )
        win._on_worker_task_completed(placeholder.task_id, env, batch_dir)
        assert win.queue_model.rowCount() == 1
        resolved = win.queue_model.item_at(0)
        assert resolved is not None
        assert resolved.is_processing is False
        assert resolved.route_target == RouteTarget.OUTPUT
    finally:
        win.force_quit()









