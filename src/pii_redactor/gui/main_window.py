"""452x650 Warm Mineral desktop workbench MainWindow (v1.1.1) and PoolSignalBridge."""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Sequence
from concurrent.futures import Future
from pathlib import Path
from typing import Any

from PySide6.QtCore import QEvent, QObject, QPoint, Qt, QTimer, Signal
from PySide6.QtGui import (
    QCloseEvent,
    QCursor,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDropEvent,
    QEnterEvent,
    QGuiApplication,
    QKeySequence,
    QMouseEvent,
    QMoveEvent,
    QShortcut,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from pii_redactor.config import PolicyConfig
from pii_redactor.core.audit_logger import AuditLogger
from pii_redactor.core.pool import ElasticWorkerPool, PoolStatus
from pii_redactor.core.secret_vault import default_vault_path
from pii_redactor.gui.app import (
    GuiEventLogger,
    SingleInstancePipe,
    is_autostart_enabled,
    is_user_admin,
    set_autostart_enabled,
)
from pii_redactor.gui.clipboard_bridge import (
    flush_os_clipboard,
    get_clipboard_sequence_number,
    inspect_clipboard,
    qimage_to_white_composited_rgb,
    rgb_array_to_png_bytes,
    write_verified_redacted_image,
)
from pii_redactor.gui.edge_island import EdgeIslandWidget
from pii_redactor.gui.icons import (
    build_app_logo_icon,
    build_clipboard_shield_icon,
    build_drop_files_icon,
    build_settings_icon,
    build_snip_icon,
)
from pii_redactor.gui.queue_model import (
    QueueItem,
    QueueItemDelegate,
    QueueListView,
    RedactionQueueModel,
    copy_output_files_to_clipboard,
    execute_file_drag,
)
from pii_redactor.gui.screen_capture import (
    ScreenCaptureOverlay,
    WindowsGlobalHotkeyFilter,
    capture_virtual_desktop_pixmap,
)
from pii_redactor.gui.settings_dialog import SettingsDialog
from pii_redactor.paths import RuntimePaths
from pii_redactor.router import (
    allocate_batch_output_dir,
    commit_envelope,
    expand_dropped_paths,
    fast_path_skip_check,
    load_active_redact_terms,
)
from pii_redactor.types import (
    CommitEnvelope,
    EntryMode,
    ErrorCode,
    ModelPaths,
    ReviewReason,
    RouteTarget,
    SkipReason,
    WorkerTask,
)
from pii_redactor.user_settings import (
    DockEdge,
    RedactionMode,
    UserSettings,
    save_user_settings,
    validate_output_dir,
)

_PROTECTED_SUBDIRS: tuple[str, ...] = ("output", "archive", "failed", ".venv", "samples")

_CLIPBOARD_REVIEW_REASONS_ZH: dict[ReviewReason, str] = {
    ReviewReason.DOC_ZERO_CONTENT: "未检出文本或视觉元素",
    ReviewReason.HEADER_OR_PAGE_LOW_OCR_CONF: "表头/页面 OCR 置信度偏低",
    ReviewReason.ANCHOR_WITHOUT_REDACTION: "检测到姓名/证件锚点但邻域未覆盖",
    ReviewReason.CHAT_UI_SUSPECTED_UNROUTED: "疑似聊天截图未启用聊天盲涂",
}


def is_rejected_drop_path(
    candidate: Path,
    root: Path,
    *,
    extra_protected: Sequence[Path] = (),
) -> bool:
    """Reject root/ancestors and protected runtime dirs (ancestors of extras are allowed)."""
    try:
        cand_norm = Path(os.path.normcase(str(candidate.resolve())))
        root_norm = Path(os.path.normcase(str(root.resolve())))
    except OSError:
        return True

    if cand_norm == root_norm or root_norm.is_relative_to(cand_norm):
        return True

    for sub in _PROTECTED_SUBDIRS:
        prot_norm = Path(os.path.normcase(str((root / sub).resolve())))
        if cand_norm == prot_norm or cand_norm.is_relative_to(prot_norm):
            return True

    for extra in extra_protected:
        try:
            extra_norm = Path(os.path.normcase(str(extra.resolve())))
        except OSError:
            continue
        if cand_norm == extra_norm or cand_norm.is_relative_to(extra_norm):
            return True
    return False


class PoolSignalBridge(QObject):
    """Decoupled Qt signal bridge guarded by a threading.Event to prevent close-time segfaults."""

    task_completed = Signal(str, object, object)  # task_id, CommitEnvelope | None, output_dir
    clipboard_completed = Signal(str, object, str)  # task_id, CommitEnvelope | None, input_sha256

    def __init__(self) -> None:
        super().__init__(None)
        self._closed = threading.Event()

    @property
    def is_cancelled(self) -> bool:
        return self._closed.is_set()

    def cancel(self) -> None:
        """Set cancellation flag and disconnect all slots before MainWindow teardown."""
        import warnings

        self._closed.set()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            for sig in (self.task_completed, self.clipboard_completed):
                try:
                    sig.disconnect()
                except (RuntimeError, TypeError):
                    pass

    def emit_task_done(
        self, task_id: str, envelope: CommitEnvelope | None, output_dir: Path
    ) -> None:
        if self._closed.is_set():
            return
        self.task_completed.emit(task_id, envelope, output_dir)

    def emit_clipboard_done(
        self, task_id: str, envelope: CommitEnvelope | None, input_sha256: str
    ) -> None:
        if self._closed.is_set():
            return
        self.clipboard_completed.emit(task_id, envelope, input_sha256)


class _FloatingClipboardToast(QFrame):
    """Non-activating top-center pill toast for background clipboard/snip status feedback."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(
            parent,
            Qt.WindowType.ToolTip
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setStyleSheet(
            "QFrame {"
            " background-color: #161816;"
            " border: 1px solid rgba(250, 249, 245, 0.16);"
            " border-radius: 16px;"
            "}"
        )
        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 7, 14, 7)
        layout.setSpacing(8)
        self._dot = QLabel()
        self._dot.setFixedSize(8, 8)
        self._dot.setStyleSheet("background-color: #127E51; border-radius: 4px;")
        self._label = QLabel("")
        self._label.setStyleSheet(
            "color: #FAF9F5; font-size: 12px; font-weight: 600; background: transparent;"
        )
        layout.addWidget(self._dot)
        layout.addWidget(self._label)

        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self.hide)

    def show_message(self, text: str, *, auto_hide_ms: int = 1800, active: bool = False) -> None:
        self._hide_timer.stop()
        dot_color = "#D94E18" if active else "#127E51"
        self._dot.setStyleSheet(f"background-color: {dot_color}; border-radius: 4px;")
        self._label.setText(text)
        self.adjustSize()
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            x = avail.left() + max(8, (avail.width() - self.width()) // 2)
            y = avail.top() + 28
            self.move(x, y)
        self.show()
        if auto_hide_ms > 0:
            self._hide_timer.start(auto_hide_ms)


class _ClickableFrame(QFrame):
    """Clickable QFrame emitting clicked() on left mouse release."""

    clicked = Signal()

    def __init__(self, obj_name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName(obj_name)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class _BundleActionButton(QLabel):
    """Unified output pill: single click = Ctrl+C copy files, press-and-drag = CF_HDROP bundle."""

    copy_clicked = Signal()

    def __init__(self, queue_model: RedactionQueueModel, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._queue_model = queue_model
        self._press_pos: QPoint | None = None
        self._dragged: bool = False
        self._enabled_count: int = 0
        self.setObjectName("BundleDragHandle")
        self.setProperty("empty", True)
        self.setFixedHeight(32)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)

    def set_checked_count(self, count: int) -> None:
        self._enabled_count = max(0, count)
        is_empty = self._enabled_count == 0
        self.setProperty("empty", is_empty)
        self.setCursor(
            Qt.CursorShape.ArrowCursor if is_empty else Qt.CursorShape.OpenHandCursor
        )
        self.setText(
            "复制 / 拖出" if is_empty else f"复制 / 拖出 {self._enabled_count} 份"
        )
        self.style().unpolish(self)
        self.style().polish(self)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._enabled_count > 0:
            self._press_pos = event.position().toPoint()
            self._dragged = False
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if (
            self._press_pos is not None
            and self._enabled_count > 0
            and bool(event.buttons() & Qt.MouseButton.LeftButton)
            and (event.position().toPoint() - self._press_pos).manhattanLength()
            >= QApplication.startDragDistance()
        ):
            self._press_pos = None
            self._dragged = True
            items = self._queue_model.checked_output_items()
            if items:
                self._queue_model.begin_drag()
                try:
                    execute_file_drag(self, items)
                finally:
                    self._queue_model.end_drag()
            self.setCursor(Qt.CursorShape.OpenHandCursor)
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if (
            event.button() == Qt.MouseButton.LeftButton
            and self._press_pos is not None
            and not self._dragged
            and self._enabled_count > 0
        ):
            self._press_pos = None
            self.setCursor(Qt.CursorShape.OpenHandCursor)
            self.copy_clicked.emit()
        else:
            self._press_pos = None
            self._dragged = False
            self.setCursor(
                Qt.CursorShape.ArrowCursor
                if self._enabled_count == 0
                else Qt.CursorShape.OpenHandCursor
            )
        super().mouseReleaseEvent(event)


class MainWindow(QMainWindow):
    """Compact 456x660 Warm Mineral desktop workbench (Plan 2 enhanced single-window queue)."""

    def __init__(
        self,
        *,
        root: Path,
        model_paths: ModelPaths,
        cfg: PolicyConfig,
        pipe: SingleInstancePipe | None = None,
        event_logger: GuiEventLogger | None = None,
        vault_path: Path | None = None,
        runtime_paths: RuntimePaths | None = None,
        user_settings: UserSettings | None = None,
        output_dir_fallback: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._runtime_paths = (
            runtime_paths
            if runtime_paths is not None
            else RuntimePaths(
                app_dir=root.resolve(),
                data_dir=root.resolve(),
                output_dir=(root / "output").resolve(),
            )
        )
        self._default_output_dir = (self._runtime_paths.data_dir / "output").resolve()
        if user_settings is not None:
            self._user_settings = user_settings
            self._runtime_paths = self._runtime_paths.with_output_dir(user_settings.output_dir)
        else:
            self._user_settings = UserSettings(output_dir=self._runtime_paths.output_dir)

        self._root = self._runtime_paths.data_dir
        self._model_paths = model_paths
        self._cfg = cfg
        self._pipe = pipe
        self._event_logger = event_logger or GuiEventLogger(self._runtime_paths.logs_dir)
        self._vault_path = vault_path or default_vault_path()
        self._audit_logger = AuditLogger(self._runtime_paths.logs_dir)

        self._pool = ElasticWorkerPool(
            model_paths=model_paths,
            config_dir=self._runtime_paths.config_dir,
            cfg=cfg,
            vault_path=self._vault_path,
        )
        self._bridge = PoolSignalBridge()
        self._bridge.task_completed.connect(self._on_worker_task_completed)
        self._bridge.clipboard_completed.connect(self._on_clipboard_task_completed)

        self._session_batch_dir: Path | None = None
        self._latest_output_dir: Path | None = None
        self._active_batch_dirs: set[Path] = set()
        self._last_written_clip_sha: str | None = None
        self._last_written_clip_seq: int = 0
        self._pending_clip_review: tuple[str, str, Path] | None = None
        self._skip_close_prompt: bool = False
        self._warmup_scheduled: bool = False

        # Batch progress & monotonic ETA state
        self._batch_total: int = 0
        self._batch_done: int = 0
        self._batch_ok: int = 0
        self._batch_review: int = 0
        self._batch_fail: int = 0
        self._batch_started_at: float | None = None
        self._batch_elapsed_s: float = 0.0
        self._eta_ema_item_s: float | None = None
        self._eta_base_s: float = 0.0
        self._eta_anchor_ts: float = 0.0
        self._last_done_ts: float = 0.0
        self._intake_compact: bool = False
        self._task_source_paths: dict[str, Path] = {}
        self._island_mode: bool = False
        self._island_pinned: bool = False
        self._island_positioning: bool = False
        self._island_auto_pos: QPoint | None = None
        self._force_quit: bool = False
        self._force_quit_wait_workers: bool = True
        self._tray_notified: bool = False
        self._tray_icon: QSystemTrayIcon | None = None
        self._snip_overlay: ScreenCaptureOverlay | None = None
        self._snip_restore_main: bool = False
        self._snip_restore_island: bool = False
        self._hotkey_filter: WindowsGlobalHotkeyFilter | None = None
        self._current_mode: RedactionMode = self._user_settings.mode

        self._island_auto_hide_timer = QTimer(self)
        self._island_auto_hide_timer.setSingleShot(True)
        self._island_auto_hide_timer.setInterval(320)
        self._island_auto_hide_timer.timeout.connect(self._check_island_auto_hide)

        self._banner_hide_timer = QTimer(self)
        self._banner_hide_timer.setSingleShot(True)
        self._banner_hide_timer.setInterval(3500)
        self._banner_hide_timer.timeout.connect(lambda: self._status_banner.setVisible(False))

        self._deferred_ole_flush_timer = QTimer(self)
        self._deferred_ole_flush_timer.setSingleShot(True)
        self._deferred_ole_flush_timer.setInterval(2500)
        self._deferred_ole_flush_timer.timeout.connect(self._on_deferred_ole_flush)

        self._floating_toast = _FloatingClipboardToast()

        self.setWindowTitle("PII 离线脱敏")
        self.setWindowIcon(build_app_logo_icon())
        self.resize(456, 660)
        self.setMinimumSize(432, 580)
        self.setAcceptDrops(True)

        self._build_ui()
        self.edge_island = EdgeIslandWidget(
            get_ready_items=self._get_ready_output_items_for_island,
            is_rejected_path=self._is_rejected_path,
        )
        self.edge_island.set_dock_edge(self._user_settings.dock_edge)
        self._setup_system_tray()
        self._setup_global_hotkey()
        self._connect_signals()
        self._apply_mode_ui(self._current_mode)
        if output_dir_fallback:
            self._show_banner(
                "warn",
                "自定义输出目录当前不可访问，本次会话已临时回退至默认输出目录",
            )
        self._refresh_queue_chrome()
        self._refresh_telemetry_ui()

        # Periodic LED & elapsed/ETA refresh (purely derived from pool status, zero psutil)
        self._led_timer = QTimer(self)
        self._led_timer.setInterval(250)
        self._led_timer.timeout.connect(self._refresh_pool_leds)
        self._led_timer.start()

    def _build_ui(self) -> None:
        root_widget = QWidget(self)
        root_widget.setObjectName("WorkbenchRoot")
        self.setCentralWidget(root_widget)
        main_layout = QVBoxLayout(root_widget)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        # 1. Minimal header bar (Icon C + Title + Settings + Edge Island)
        header = QFrame()
        header.setObjectName("HeaderBar")
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(16, 10, 16, 10)
        header_layout.setSpacing(8)

        emblem = QLabel()
        emblem.setPixmap(build_app_logo_icon().pixmap(32, 32))
        emblem.setFixedSize(32, 32)
        title = QLabel("PII 离线脱敏")
        title.setObjectName("BrandTitle")

        self._btn_settings = QPushButton(" 设置")
        self._btn_settings.setObjectName("SecondaryBtn")
        self._btn_settings.setIcon(build_settings_icon(14, "#383C38"))
        self._btn_settings.setToolTip("常规设置与加密词库")

        self._btn_dock_island = QPushButton("悬浮岛")
        self._btn_dock_island.setObjectName("SecondaryBtn")
        self._btn_dock_island.setToolTip("收起为屏幕边缘悬浮岛")

        header_layout.addWidget(emblem)
        header_layout.addWidget(title)
        header_layout.addStretch(1)
        header_layout.addWidget(self._btn_settings)
        header_layout.addWidget(self._btn_dock_island)
        main_layout.addWidget(header)

        # 2. Single clean workbench body (no footer bar; max queue viewport)
        work_page = QWidget()
        work_layout = QVBoxLayout(work_page)
        work_layout.setContentsMargins(14, 10, 14, 12)
        work_layout.setSpacing(8)
        main_layout.addWidget(work_page, 1)

        # 2a. Unified single-bar intake card (top=input only, bottom/island=output)
        self._expanded_intake = QWidget()
        exp_v = QVBoxLayout(self._expanded_intake)
        exp_v.setContentsMargins(0, 0, 0, 0)
        exp_v.setSpacing(4)

        drop_card = QFrame()
        drop_card.setObjectName("DropCard")
        drop_card_layout = QVBoxLayout(drop_card)
        drop_card_layout.setContentsMargins(8, 8, 8, 8)
        drop_card_layout.setSpacing(7)

        self._drop_well = _ClickableFrame("DropWell")
        self._drop_well.setFixedHeight(44)
        well_layout = QHBoxLayout(self._drop_well)
        well_layout.setContentsMargins(12, 4, 12, 4)
        well_layout.setSpacing(9)
        drop_ico = QLabel()
        drop_ico.setPixmap(build_drop_files_icon(20).pixmap(20, 20))
        drop_ico.setFixedSize(22, 22)
        drop_lbl = QLabel("拖入文件或文件夹，或点击选择")
        drop_lbl.setStyleSheet("font-weight: 700; font-size: 12.5px; color: #161816;")
        well_layout.addStretch(1)
        well_layout.addWidget(drop_ico)
        well_layout.addWidget(drop_lbl)
        well_layout.addStretch(1)
        drop_card_layout.addWidget(self._drop_well)

        quick_row = QHBoxLayout()
        quick_row.setSpacing(8)
        self._btn_clipboard = QPushButton(" 剪贴板脱敏 (Ctrl+Shift+V)")
        self._btn_clipboard.setObjectName("QuickPillBtn")
        self._btn_clipboard.setIcon(build_clipboard_shield_icon(15, "#383C38"))
        self._btn_clipboard.setCursor(Qt.CursorShape.PointingHandCursor)

        self._btn_snip = QPushButton(" 截屏即脱敏 (Alt+Shift+A)")
        self._btn_snip.setObjectName("QuickSnipBtn")
        self._btn_snip.setIcon(build_snip_icon(15, "#D94E18"))
        self._btn_snip.setCursor(Qt.CursorShape.PointingHandCursor)

        quick_row.addWidget(self._btn_clipboard, 1)
        quick_row.addWidget(self._btn_snip, 1)
        drop_card_layout.addLayout(quick_row)
        exp_v.addWidget(drop_card)

        collapse_row = QHBoxLayout()
        collapse_row.setContentsMargins(0, 0, 0, 0)
        collapse_row.addStretch(1)
        self._btn_collapse_intake = QPushButton("收起投递区 ▲")
        self._btn_collapse_intake.setObjectName("CompactToggleBtn")
        collapse_row.addWidget(self._btn_collapse_intake)
        exp_v.addLayout(collapse_row)
        work_layout.addWidget(self._expanded_intake)

        # 2b. Compact collapsed intake bar (auto-activated on large batches or manual toggle)
        self._compact_intake = QFrame()
        self._compact_intake.setObjectName("CompactIntakeBar")
        self._compact_intake.setVisible(False)
        comp_h = QHBoxLayout(self._compact_intake)
        comp_h.setContentsMargins(8, 6, 8, 6)
        comp_h.setSpacing(6)
        self._btn_compact_drop = QPushButton("＋ 拖入文件")
        self._btn_compact_drop.setObjectName("CompactDropBtn")
        self._btn_compact_clip = QPushButton("剪贴板")
        self._btn_compact_clip.setObjectName("CompactClipBtn")
        self._btn_compact_snip = QPushButton("截屏")
        self._btn_compact_snip.setObjectName("CompactSnipBtn")
        self._btn_expand_intake = QPushButton("展开 ▼")
        self._btn_expand_intake.setObjectName("CompactToggleBtn")
        comp_h.addWidget(self._btn_compact_drop, 1)
        comp_h.addWidget(self._btn_compact_clip)
        comp_h.addWidget(self._btn_compact_snip)
        comp_h.addWidget(self._btn_expand_intake)
        work_layout.addWidget(self._compact_intake)

        # 2c. 4-Core Telemetry & Batch Progress Card
        telemetry = QFrame()
        telemetry.setObjectName("TelemetryCard")
        tele_v = QVBoxLayout(telemetry)
        tele_v.setContentsMargins(10, 8, 10, 8)
        tele_v.setSpacing(6)

        tele_top = QHBoxLayout()
        tele_top.setSpacing(6)
        self._tele_dot = QLabel()
        self._tele_dot.setFixedSize(8, 8)
        self._tele_dot.setStyleSheet("background-color: #127E51; border-radius: 4px;")
        self._tele_status = QLabel("纯本地离线就绪 · 4 核待命")
        self._tele_status.setStyleSheet("font-size: 12px; font-weight: 700; color: #161816;")
        tele_top.addWidget(self._tele_dot)
        tele_top.addWidget(self._tele_status, 1)

        self._leds: list[QLabel] = []
        for idx in range(1, 5):
            led = QLabel(f"C{idx}")
            led.setAlignment(Qt.AlignmentFlag.AlignCenter)
            led.setFixedSize(24, 18)
            led.setStyleSheet(
                "background-color: #DDDAD0; color: #6A706A; border-radius: 4px; "
                "font-size: 10px; font-weight: 700;"
            )
            self._leds.append(led)
            tele_top.addWidget(led)
        tele_v.addLayout(tele_top)

        self._batch_progress = QProgressBar()
        self._batch_progress.setObjectName("BatchProgressBar")
        self._batch_progress.setTextVisible(False)
        self._batch_progress.setRange(0, 100)
        self._batch_progress.setValue(0)
        tele_v.addWidget(self._batch_progress)

        tele_meta = QHBoxLayout()
        tele_meta.setSpacing(8)
        self._tele_summary = QLabel("等待拖入文件或剪贴板截图")
        self._tele_summary.setStyleSheet("font-size: 11px; color: #6A706A; font-weight: 600;")
        self._tele_pct = QLabel("—")
        self._tele_pct.setStyleSheet("font-size: 11px; color: #6A706A; font-weight: 600;")
        tele_meta.addWidget(self._tele_summary, 1)
        tele_meta.addWidget(self._tele_pct)
        tele_v.addLayout(tele_meta)
        work_layout.addWidget(telemetry)

        # 2d. Non-default recognition mode reminder banner (hidden when mode == "auto")
        self._mode_banner = QFrame()
        self._mode_banner.setObjectName("BannerWarn")
        self._mode_banner.setVisible(False)
        mb_h = QHBoxLayout(self._mode_banner)
        mb_h.setContentsMargins(10, 5, 10, 5)
        mb_h.setSpacing(8)
        self._mode_banner_label = QLabel("")
        self._btn_reset_mode = QPushButton("一键复位")
        self._btn_reset_mode.setObjectName("ResetModeBtn")
        mb_h.addWidget(self._mode_banner_label, 1)
        mb_h.addWidget(self._btn_reset_mode)
        work_layout.addWidget(self._mode_banner)

        # 2e. Status / Vault / Batch alert banner
        self._status_banner = QFrame()
        self._status_banner.setObjectName("BannerInfo")
        self._status_banner.setVisible(False)
        sb_layout = QHBoxLayout(self._status_banner)
        sb_layout.setContentsMargins(10, 6, 10, 6)
        self._status_banner_label = QLabel("")
        self._status_banner_label.setWordWrap(True)
        sb_layout.addWidget(self._status_banner_label, 1)
        work_layout.addWidget(self._status_banner)

        # 2e. Clipboard REVIEW_NEEDED amber action banner
        self._clip_review_banner = QFrame()
        self._clip_review_banner.setObjectName("BannerWarn")
        self._clip_review_banner.setVisible(False)
        cr_layout = QVBoxLayout(self._clip_review_banner)
        cr_layout.setContentsMargins(10, 8, 10, 8)
        cr_layout.setSpacing(6)
        self._clip_review_label = QLabel("")
        self._clip_review_label.setWordWrap(True)
        cr_btn_row = QHBoxLayout()
        cr_btn_row.setSpacing(6)
        self._btn_clip_retry_chat = QPushButton("改按聊天盲涂重试")
        self._btn_clip_retry_chat.setObjectName("SecondaryBtn")
        self._btn_clip_confirm_write = QPushButton("我已核对·写入剪贴板")
        self._btn_clip_confirm_write.setObjectName("PrimaryBtn")
        cr_btn_row.addWidget(self._btn_clip_retry_chat)
        cr_btn_row.addWidget(self._btn_clip_confirm_write)
        cr_layout.addWidget(self._clip_review_label)
        cr_layout.addLayout(cr_btn_row)
        work_layout.addWidget(self._clip_review_banner)

        # 2f. Enhanced Queue Card (Filter header + Virtualized list + Bundle drag-out bar)
        queue_card = QFrame()
        queue_card.setObjectName("QueueCard")
        qc_v = QVBoxLayout(queue_card)
        qc_v.setContentsMargins(0, 0, 0, 0)
        qc_v.setSpacing(0)

        queue_head = QFrame()
        queue_head.setObjectName("QueueHeader")
        qh_h = QHBoxLayout(queue_head)
        qh_h.setContentsMargins(8, 6, 8, 6)
        qh_h.setSpacing(4)

        self._flt_btns: dict[str, QPushButton] = {}
        for key, label in (
            ("all", "全部 0"),
            ("ok", "已脱敏 0"),
            ("review", "需复核 0"),
            ("fail", "异常 0"),
        ):
            btn = QPushButton(label)
            btn.setObjectName("FilterBtn")
            btn.setProperty("active", key == "all")
            btn.setProperty("tone", "normal")
            self._flt_btns[key] = btn
            qh_h.addWidget(btn)

        qh_h.addStretch(1)
        self._btn_select_all = QPushButton("全选可直投")
        self._btn_select_all.setObjectName("CompactToggleBtn")
        self._btn_clear_queue = QPushButton("清空")
        self._btn_clear_queue.setObjectName("CompactToggleBtn")
        qh_h.addWidget(self._btn_select_all)
        qh_h.addWidget(self._btn_clear_queue)
        qc_v.addWidget(queue_head)

        self.queue_model = RedactionQueueModel(self)
        self.queue_delegate = QueueItemDelegate(self)
        self.queue_view = QueueListView(self)
        self.queue_view.setModel(self.queue_model)
        self.queue_view.setItemDelegate(self.queue_delegate)
        qc_v.addWidget(self.queue_view, 1)

        # Unified output bar: left = Open output folder, right = 2-in-1 Click Ctrl+C / Drag bundle
        self._bundle_bar = QFrame()
        self._bundle_bar.setObjectName("BundleDragBar")
        bb_h = QHBoxLayout(self._bundle_bar)
        bb_h.setContentsMargins(10, 7, 10, 7)
        bb_h.setSpacing(8)
        self._btn_open_output = QPushButton("打开输出文件夹")
        self._btn_open_output.setObjectName("SecondaryBtn")
        self._btn_open_output.setFixedHeight(32)
        self._bundle_action_btn = _BundleActionButton(self.queue_model, self._bundle_bar)
        self._bundle_action_btn.set_checked_count(0)
        bb_h.addWidget(self._btn_open_output)
        bb_h.addStretch(1)
        bb_h.addWidget(self._bundle_action_btn)
        qc_v.addWidget(self._bundle_bar)

        work_layout.addWidget(queue_card, 1)

        # Settings & password-locked encrypted vault dialog
        self.settings_dialog = SettingsDialog(
            vault_path=self._vault_path,
            config_dir=self._runtime_paths.config_dir,
            current_mode=self._current_mode,
            current_edge=self._user_settings.dock_edge,
            on_release_workers=self._pool.release_idle_workers,
            get_autostart=is_autostart_enabled,
            set_autostart=lambda on: set_autostart_enabled(on, root=self._runtime_paths.app_dir),
            current_output_dir=self._runtime_paths.output_dir,
            default_output_dir=self._default_output_dir,
            validate_output_dir=self._validate_candidate_output_dir,
            parent=self,
        )
        self.vault_panel = self.settings_dialog.vault_panel

    def _connect_signals(self) -> None:
        self._btn_settings.clicked.connect(self.open_settings_dialog)
        self._btn_dock_island.clicked.connect(self.dock_to_island)
        self._drop_well.clicked.connect(self._on_browse_files)
        self._btn_compact_drop.clicked.connect(self._on_browse_files)
        self._btn_clipboard.clicked.connect(self.trigger_clipboard_redaction)
        self._btn_snip.clicked.connect(self.trigger_screen_capture)
        self._btn_compact_clip.clicked.connect(self.trigger_clipboard_redaction)
        self._btn_compact_snip.clicked.connect(self.trigger_screen_capture)
        self._btn_collapse_intake.clicked.connect(lambda: self.set_intake_compact(True))
        self._btn_expand_intake.clicked.connect(lambda: self.set_intake_compact(False))

        self._btn_reset_mode.clicked.connect(lambda: self.set_recognition_mode("auto"))
        self._btn_clip_retry_chat.clicked.connect(self._on_clip_retry_chat)
        self._btn_clip_confirm_write.clicked.connect(self._on_clip_confirm_write)
        self._btn_open_output.clicked.connect(self._on_open_output_dir)

        for key, btn in self._flt_btns.items():
            btn.clicked.connect(lambda _checked=False, k=key: self.queue_model.set_filter(k))
        self._btn_select_all.clicked.connect(self._on_toggle_select_all)
        self._btn_clear_queue.clicked.connect(self._on_clear_queue)
        self._bundle_action_btn.copy_clicked.connect(self.copy_checked_output_files)

        self.settings_dialog.mode_changed.connect(self.set_recognition_mode)
        self.settings_dialog.dock_edge_changed.connect(self._on_settings_dock_edge_changed)
        self.settings_dialog.output_dir_changed.connect(self._on_output_dir_changed)
        self.settings_dialog.vault_changed.connect(
            lambda: self._show_banner("info", "词库已更新 · 仅对新任务生效")
        )

        self.queue_model.state_changed.connect(self._refresh_queue_chrome)
        self.queue_delegate.open_requested.connect(self._open_queue_row)
        self.queue_delegate.release_requested.connect(self._release_queue_row)
        self.queue_delegate.open_source_requested.connect(self._open_source_queue_row)
        self.queue_delegate.check_toggled.connect(self.queue_model.toggle_checked)
        self.queue_view.doubleClicked.connect(lambda idx: self._open_queue_row(idx.row()))
        self.queue_view.open_requested.connect(self._open_queue_row)
        self.queue_view.copy_requested.connect(self._copy_single_queue_row)
        self.queue_view.locate_output_requested.connect(self._locate_output_queue_row)
        self.queue_view.open_source_requested.connect(self._open_source_queue_row)
        self.queue_view.release_requested.connect(self._release_queue_row)

        self.edge_island.expand_requested.connect(self.expand_from_island)
        self.edge_island.hover_left.connect(self._schedule_island_auto_hide)
        self.edge_island.files_dropped.connect(self.enqueue_dropped_paths)
        self.edge_island.screen_capture_requested.connect(self.trigger_screen_capture)
        self.edge_island.clipboard_redact_requested.connect(self.trigger_clipboard_redaction)
        self.edge_island.clear_queue_requested.connect(self._on_clear_queue)
        self.edge_island.copy_done_notice.connect(
            lambda n: self._show_banner("info", f"已复制 {n} 份已脱敏文件（Ctrl+V 可直接粘贴）")
        )
        self.edge_island.release_workers_requested.connect(self._on_release_idle_workers)
        self.edge_island.dock_edge_changed.connect(self._on_island_dock_edge_changed)
        self.edge_island.exit_island_mode_requested.connect(self.exit_island_mode)
        self.edge_island.quit_app_requested.connect(lambda: self.force_quit())

        self._clip_shortcut = QShortcut(QKeySequence("Ctrl+Shift+V"), self)
        self._clip_shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        self._clip_shortcut.activated.connect(self.trigger_clipboard_redaction)

        self._snip_shortcut = QShortcut(QKeySequence("Alt+Shift+A"), self)
        self._snip_shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        self._snip_shortcut.activated.connect(self.trigger_screen_capture)

        self._copy_shortcut = QShortcut(QKeySequence("Ctrl+C"), self)
        self._copy_shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        self._copy_shortcut.activated.connect(self._on_copy_shortcut)

        if self._pipe is not None:
            self._pipe.paths_received.connect(self._on_pipe_paths_received)

    def _setup_system_tray(self) -> None:
        """Create Windows system tray icon with background residency menu."""
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        tray = QSystemTrayIcon(build_app_logo_icon(), self)
        tray.setToolTip("PII 离线脱敏（纯本地离线）")

        menu = QMenu(self)
        act_snip = menu.addAction("截屏即脱敏 (Alt+Shift+A)")
        act_clip = menu.addAction("剪贴板一键脱敏")
        menu.addSeparator()
        act_show = menu.addAction("显示工作台")
        act_island = menu.addAction("切换为边缘悬浮岛")
        menu.addSeparator()
        act_rel = menu.addAction("释放后台引擎内存")
        act_quit = menu.addAction("彻底退出")

        act_snip.triggered.connect(self.trigger_screen_capture)
        act_show.triggered.connect(self.exit_island_mode)
        act_island.triggered.connect(self.dock_to_island)
        act_clip.triggered.connect(self.trigger_clipboard_redaction)
        act_rel.triggered.connect(self._on_release_idle_workers)
        act_quit.triggered.connect(lambda: self.force_quit())

        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        if os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen":
            tray.show()
        self._tray_icon = tray

    def _setup_global_hotkey(self) -> None:
        """Register OS-level Alt+Shift+A global hotkey on Windows desktop sessions."""
        app = QApplication.instance()
        if not isinstance(app, QApplication):
            return
        hk = WindowsGlobalHotkeyFilter(self.trigger_screen_capture)
        if hk.register():
            app.installNativeEventFilter(hk)
            self._hotkey_filter = hk

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            if self._island_mode:
                self.expand_from_island()
            else:
                self.showNormal()
                self.raise_()
                self.activateWindow()

    def force_quit(self, *, skip_prompt: bool = False, wait_workers: bool = True) -> None:
        """Perform full shutdown and exit the QApplication."""
        self._force_quit = True
        if skip_prompt:
            self._skip_close_prompt = True
        self._force_quit_wait_workers = wait_workers
        self.close()
        app = QApplication.instance()
        if isinstance(app, QApplication):
            app.quit()

    def _get_ready_output_items_for_island(self) -> list[QueueItem]:
        """Return checked OUTPUT items (or all OUTPUT items if none checked) for Ctrl+C/drag."""
        checked = self.queue_model.checked_output_items()
        if checked:
            return checked
        return [
            it
            for it in self.queue_model.all_items()
            if it.route_target == RouteTarget.OUTPUT and it.output_path is not None
        ]

    def _sync_edge_island(self) -> None:
        counts = self.queue_model.counts()
        running = self._batch_total > 0 and self._batch_done < self._batch_total
        self.edge_island.update_state(
            running=running,
            done=self._batch_done,
            total=self._batch_total,
            ready_count=counts["ok"],
            warn_count=counts["review"] + counts["fail"],
            total_queue_count=counts["all"],
        )

    def dock_to_island(self) -> None:
        """Collapse main window into the ultra-compact Warm Mineral edge floating island."""
        self.queue_view.hide_thumbnail_preview()
        self._island_auto_hide_timer.stop()
        self._island_mode = True
        self._island_pinned = False
        self._island_auto_pos = None
        self._sync_edge_island()
        self.edge_island.set_peek_hidden(False)
        self.edge_island.reposition_on_screen()
        self.edge_island.show()
        self.hide()
        self._schedule_initial_warmup()

    def _schedule_initial_warmup(self) -> None:
        if self._warmup_scheduled:
            return
        if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
            return
        self._warmup_scheduled = True
        QTimer.singleShot(80, self._pool.warmup_async)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._schedule_initial_warmup()

    def _schedule_deferred_ole_flush(self) -> None:
        self._last_written_clip_seq = get_clipboard_sequence_number()
        if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
            return
        self._deferred_ole_flush_timer.start()

    def _on_deferred_ole_flush(self) -> None:
        if self._last_written_clip_seq <= 0:
            return
        if get_clipboard_sequence_number() == self._last_written_clip_seq:
            flush_os_clipboard()

    def _surface_window_for_alert(self) -> None:
        """Bring hidden workbench (island or tray) to front immediately on review/error alert."""
        if self.isVisible():
            return
        if self._island_mode:
            self._island_pinned = True
            self.expand_from_island()
        else:
            self.showNormal()
            self.raise_()
            self.activateWindow()

    def expand_from_island(self) -> None:
        """Show the main window positioned cleanly beside the floating island."""
        self._island_auto_hide_timer.stop()
        if not self._island_pinned:
            screen = QGuiApplication.primaryScreen()
            if screen is not None:
                avail = screen.availableGeometry()
                edge = self.edge_island.dock_edge
                w, h = self.width(), self.height()
                if edge == "right":
                    x = max(avail.left() + 8, avail.right() - w - 44)
                    y = avail.top() + max(8, (avail.height() - h) // 2)
                elif edge == "left":
                    x = avail.left() + 44
                    y = avail.top() + max(8, (avail.height() - h) // 2)
                else:
                    x = avail.left() + max(8, (avail.width() - w) // 2)
                    y = avail.top() + 44
                self._island_positioning = True
                try:
                    self.move(x, y)
                    self._island_auto_pos = QPoint(x, y)
                finally:
                    self._island_positioning = False
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _schedule_island_auto_hide(self) -> None:
        if self._island_mode and not self._island_pinned and self.isVisible():
            self._island_auto_hide_timer.start()

    def _check_island_auto_hide(self) -> None:
        if not self._island_mode or self._island_pinned or not self.isVisible():
            return
        if (
            QApplication.activePopupWidget() is not None
            or QApplication.activeModalWidget() is not None
            or QApplication.mouseButtons() != Qt.MouseButton.NoButton
        ):
            return
        cursor_pos = QCursor.pos()
        in_main = self.frameGeometry().adjusted(-8, -8, 8, 8).contains(cursor_pos)
        in_island = self.edge_island.isVisible() and self.edge_island.geometry().adjusted(
            -8, -8, 8, 8
        ).contains(cursor_pos)
        if not in_main and not in_island:
            self.queue_view.hide_thumbnail_preview()
            self.hide()

    def exit_island_mode(self) -> None:
        """Leave edge island mode and restore normal desktop window."""
        self._island_auto_hide_timer.stop()
        self._island_mode = False
        self._island_pinned = False
        self._island_auto_pos = None
        self.edge_island.hide()
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _on_release_idle_workers(self) -> None:
        if self._pool.release_idle_workers():
            self._show_banner("info", "已释放空闲后台引擎内存，下次任务自动按需拉起")
        else:
            self._show_banner("info", "当前无空闲后台进程需要释放")

    def copy_checked_output_files(self) -> int:
        """Copy checked OUTPUT files to OS clipboard (Ctrl+C) for direct paste into Agent."""
        items = self._get_ready_output_items_for_island()
        copied = copy_output_files_to_clipboard(items)
        if copied > 0:
            self._show_banner("info", f"已复制 {copied} 份已脱敏文件，可直接 Ctrl+V 粘贴给 AI")
        return copied

    def set_intake_compact(self, compact: bool) -> None:
        """Toggle between expanded two-up intake cards and single-row compact bar."""
        self._intake_compact = compact
        self._expanded_intake.setVisible(not compact)
        self._compact_intake.setVisible(compact)

    def open_settings_dialog(self) -> None:
        """Open the modal Settings & Password-Locked Vault dialog."""
        self.queue_view.hide_thumbnail_preview()
        self.settings_dialog.set_mode(self._current_mode)
        self.settings_dialog.set_dock_edge(self.edge_island.dock_edge)
        self.settings_dialog.set_output_dir(self._runtime_paths.output_dir)
        self.settings_dialog.refresh_autostart_state()
        self.settings_dialog.switch_tab(0)
        self.settings_dialog.exec()

    def _is_rejected_path(self, candidate: Path) -> bool:
        return is_rejected_drop_path(
            candidate,
            self._root,
            extra_protected=self._runtime_paths.protected_drop_dirs(),
        )

    def _validate_candidate_output_dir(self, candidate: Path) -> tuple[bool, str]:
        return validate_output_dir(
            candidate,
            app_dir=self._runtime_paths.app_dir,
            data_dir=self._runtime_paths.data_dir,
        )

    def _persist_user_settings(self) -> None:
        edge_raw = self.edge_island.dock_edge
        edge: DockEdge = edge_raw if edge_raw in ("right", "left", "top") else "right"
        updated = UserSettings(
            output_dir=self._runtime_paths.output_dir,
            mode=self._current_mode,
            dock_edge=edge,
        )
        self._user_settings = updated
        try:
            save_user_settings(self._runtime_paths.data_dir, updated)
        except OSError:
            self._event_logger.log_event("settings_save_failed", error_code="ERR_RUNTIME")

    def _on_settings_dock_edge_changed(self, edge: str) -> None:
        if edge in ("right", "left", "top"):
            self.edge_island.set_dock_edge(edge)  # type: ignore[arg-type]
            self._persist_user_settings()

    def _on_island_dock_edge_changed(self, edge: str) -> None:
        if edge in ("right", "left", "top"):
            self.settings_dialog.set_dock_edge(edge)
            self._persist_user_settings()

    def _on_output_dir_changed(self, new_dir: Path) -> None:
        self._runtime_paths = self._runtime_paths.with_output_dir(new_dir)
        self._session_batch_dir = None
        self._latest_output_dir = None
        self._persist_user_settings()
        self._show_banner("info", "脱敏输出目录已更新 · 仅对新任务生效")

    def _refresh_queue_chrome(self) -> None:
        counts = self.queue_model.counts()
        cur_flt = self.queue_model.filter_mode
        labels = {
            "all": f"全部 {counts['all']}",
            "ok": f"已脱敏 {counts['ok']}",
            "review": f"需复核 {counts['review']}",
            "fail": f"异常 {counts['fail']}",
        }
        for key, btn in self._flt_btns.items():
            btn.setText(labels[key])
            btn.setProperty("active", key == cur_flt)
            tone = "normal"
            if key == "review" and counts["review"] > 0:
                tone = "warn"
            elif key == "fail" and counts["fail"] > 0:
                tone = "err"
            btn.setProperty("tone", tone)
            btn.style().unpolish(btn)
            btn.style().polish(btn)

        all_checked = counts["ok"] > 0 and counts["checked"] >= counts["ok"]
        self._btn_select_all.setText("取消全选" if all_checked else "全选可直投")
        self._btn_select_all.setEnabled(counts["ok"] > 0)
        self._btn_clear_queue.setEnabled(counts["all"] > 0)

        self._bundle_action_btn.set_checked_count(counts["checked"])
        self._refresh_telemetry_ui()

    def _on_toggle_select_all(self) -> None:
        counts = self.queue_model.counts()
        target = counts["checked"] < counts["ok"]
        self.queue_model.set_all_output_checked(target)

    def _on_clear_queue(self) -> None:
        self.queue_view.hide_thumbnail_preview()
        self._pending_clip_review = None
        self._clip_review_banner.setVisible(False)
        self._status_banner.setVisible(False)
        self.queue_model.clear_items()
        if self._pool.status_snapshot().in_flight_count == 0:
            self._batch_total = 0
            self._batch_done = 0
            self._batch_ok = 0
            self._batch_review = 0
            self._batch_fail = 0
            self._batch_started_at = None
            self._batch_elapsed_s = 0.0
            self._refresh_telemetry_ui()

    def _start_or_extend_batch(self, add_count: int) -> None:
        if add_count <= 0:
            return
        now = time.perf_counter()
        if self._batch_started_at is None or self._batch_done >= self._batch_total:
            self._batch_total = add_count
            self._batch_done = 0
            self._batch_ok = 0
            self._batch_review = 0
            self._batch_fail = 0
            self._batch_started_at = now
            self._batch_elapsed_s = 0.0
            self._eta_ema_item_s = None
            self._eta_base_s = 0.0
            self._eta_anchor_ts = now
            self._last_done_ts = now
        else:
            self._batch_total += add_count
            if self._eta_ema_item_s is not None:
                rem_items = max(0, self._batch_total - self._batch_done)
                self._eta_base_s = self._eta_ema_item_s * rem_items
                self._eta_anchor_ts = now
        self._refresh_telemetry_ui()

    def _record_batch_completion(
        self, route: RouteTarget, *, play_sound: bool = True
    ) -> None:
        if self._batch_total <= 0:
            return
        now = time.perf_counter()
        self._batch_done = min(self._batch_total, self._batch_done + 1)
        if route == RouteTarget.OUTPUT:
            self._batch_ok += 1
        elif route == RouteTarget.REVIEW_NEEDED:
            self._batch_review += 1
        else:
            self._batch_fail += 1
        if self._batch_started_at is not None:
            self._batch_elapsed_s = max(0.0, now - self._batch_started_at)

        # Update monotonic EMA item duration strictly on completion events
        delta_s = max(0.05, now - self._last_done_ts)
        self._last_done_ts = now
        if self._eta_ema_item_s is None:
            self._eta_ema_item_s = self._batch_elapsed_s / max(1, self._batch_done)
        else:
            self._eta_ema_item_s = 0.35 * delta_s + 0.65 * self._eta_ema_item_s
        rem_items = max(0, self._batch_total - self._batch_done)
        self._eta_base_s = self._eta_ema_item_s * rem_items
        self._eta_anchor_ts = now

        if play_sound and self._batch_done >= self._batch_total:
            counts = self.queue_model.counts()
            has_warn = counts["review"] > 0 or counts["fail"] > 0
            self._play_completion_sound(has_warning=has_warn)
        self._refresh_telemetry_ui()

    def _refresh_telemetry_ui(self) -> None:
        counts = self.queue_model.counts()
        running = self._batch_total > 0 and self._batch_done < self._batch_total
        if self._batch_total <= 0 and counts["all"] == 0:
            self._tele_dot.setStyleSheet("background-color: #127E51; border-radius: 4px;")
            self._tele_status.setText("纯本地离线就绪 · 4 核待命")
            self._batch_progress.setProperty("running", False)
            self._batch_progress.setValue(0)
            self._tele_summary.setText("等待拖入文件、粘贴或截屏")
            self._tele_pct.setText("—")
        elif running:
            now = time.perf_counter()
            elapsed = (
                max(0.0, now - self._batch_started_at)
                if self._batch_started_at is not None
                else 0.0
            )
            pct = int(round((self._batch_done / self._batch_total) * 100))
            if self._batch_done > 0 and self._eta_base_s > 0.0:
                rem_eta = self._eta_base_s - max(0.0, now - self._eta_anchor_ts)
                if rem_eta >= 0.5:
                    eta_txt = f" · 预计剩余 ~{rem_eta:.0f}s"
                else:
                    eta_txt = " · 正在处理大文件…"
            else:
                eta_txt = ""
            self._tele_dot.setStyleSheet("background-color: #D94E18; border-radius: 4px;")
            self._tele_status.setText(
                f"处理中 {self._batch_done}/{self._batch_total} · 已用 {elapsed:.1f}s{eta_txt}"
            )
            self._batch_progress.setProperty("running", True)
            self._batch_progress.setValue(pct)
            self._tele_summary.setText(
                f"通过 {counts['ok']}   需复核 {counts['review']}   异常 {counts['fail']}"
            )
            self._tele_pct.setText(f"{pct}%")
        else:
            done_n = max(self._batch_done, counts["all"])
            total_n = max(self._batch_total, counts["all"])
            self._tele_dot.setStyleSheet("background-color: #127E51; border-radius: 4px;")
            self._tele_status.setText(
                f"全部完成 {done_n}/{total_n} · 用时 {self._batch_elapsed_s:.1f}s"
            )
            self._batch_progress.setProperty("running", False)
            self._batch_progress.setValue(100)
            self._tele_summary.setText(
                f"通过 {counts['ok']}   需复核 {counts['review']}   异常 {counts['fail']}"
            )
            self._tele_pct.setText("100%")

        self._batch_progress.style().unpolish(self._batch_progress)
        self._batch_progress.style().polish(self._batch_progress)
        self._sync_edge_island()

    def _current_mode_flags(self) -> tuple[bool, bool]:
        if self._current_mode == "chat":
            return True, False
        if self._current_mode == "standard":
            return False, False
        return False, True

    def _apply_mode_ui(self, mode: str) -> None:
        self.settings_dialog.set_mode(mode)
        if mode == "chat":
            self._mode_banner_label.setText("当前为强制聊天盲涂模式")
            self._mode_banner.setVisible(True)
        elif mode == "standard":
            self._mode_banner_label.setText("当前为标准文档模式")
            self._mode_banner.setVisible(True)
        else:
            self._mode_banner.setVisible(False)

    def set_recognition_mode(self, mode: str) -> None:
        """Update active recognition mode from SettingsDialog or quick reset."""
        if mode not in ("auto", "standard", "chat"):
            return
        typed_mode: RedactionMode = mode  # type: ignore[assignment]
        self._current_mode = typed_mode
        self._apply_mode_ui(typed_mode)
        self._persist_user_settings()

    def _show_banner(self, kind: str, message: str) -> None:
        self._banner_hide_timer.stop()
        obj_name = {
            "info": "BannerInfo",
            "warn": "BannerWarn",
            "error": "BannerError",
        }.get(kind, "BannerInfo")
        self._status_banner.setObjectName(obj_name)
        self._status_banner.style().unpolish(self._status_banner)
        self._status_banner.style().polish(self._status_banner)
        self._status_banner_label.setText(message)
        self._status_banner.setVisible(True)
        if kind == "info":
            self._banner_hide_timer.start()

    def _ensure_session_batch_dir(self) -> Path:
        if self._session_batch_dir is None:
            self._session_batch_dir = allocate_batch_output_dir(
                self._root,
                output_dir=self._runtime_paths.output_dir,
            )
        self._latest_output_dir = self._session_batch_dir
        self._active_batch_dirs.add(self._session_batch_dir)
        return self._session_batch_dir

    def _on_pipe_paths_received(self, paths: list[Path], sender_is_admin: bool) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()
        if sender_is_admin != is_user_admin():
            self._show_banner("warn", "权限级别不一致：跨权限拖拽可能受 Windows UIPI 限制")
        if paths:
            self.enqueue_dropped_paths(paths)

    def _on_browse_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "选择要脱敏的 PDF 或图片",
            "",
            "支持的文件 (*.pdf *.jpg *.jpeg *.png *.bmp *.webp *.heic *.heif *.tif *.tiff)",
        )
        if files:
            self.enqueue_dropped_paths([Path(f) for f in files])

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.source() is not None:
            event.ignore()
            return
        mime = event.mimeData()
        if not mime.hasUrls():
            event.ignore()
            return
        local_paths = [Path(u.toLocalFile()) for u in mime.urls() if u.isLocalFile()]
        if not local_paths or any(self._is_rejected_path(p) for p in local_paths):
            event.ignore()
            return
        self._drop_well.setProperty("dragActive", True)
        self._drop_well.style().unpolish(self._drop_well)
        self._drop_well.style().polish(self._drop_well)
        event.acceptProposedAction()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        self._drop_well.setProperty("dragActive", False)
        self._drop_well.style().unpolish(self._drop_well)
        self._drop_well.style().polish(self._drop_well)
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        self._drop_well.setProperty("dragActive", False)
        self._drop_well.style().unpolish(self._drop_well)
        self._drop_well.style().polish(self._drop_well)
        if event.source() is not None:
            event.ignore()
            return
        local_paths = [Path(u.toLocalFile()) for u in event.mimeData().urls() if u.isLocalFile()]
        accepted = [p for p in local_paths if not self._is_rejected_path(p)]
        if not accepted:
            self._show_banner("warn", "已拦截受保护目录或项目根目录，请拖入外部文件")
            event.ignore()
            return
        event.acceptProposedAction()
        self.enqueue_dropped_paths(accepted)

    def enqueue_dropped_paths(self, paths: Sequence[Path]) -> int:
        """Validate, expand, fast-path filter, and dispatch dropped paths to ElasticWorkerPool."""
        safe_paths = [p for p in paths if not self._is_rejected_path(p)]
        if not safe_paths:
            self._show_banner("warn", "已拦截受保护目录或项目根目录")
            return 0

        expanded = expand_dropped_paths(
            safe_paths,
            root=self._root,
            protected_dirs=self._runtime_paths.protected_drop_dirs(),
        )
        if not expanded:
            self._show_banner("warn", "未发现可处理的文件")
            return 0

        force_chat, auto_chat = self._current_mode_flags()
        pending_entries: list[tuple[str, Path, Path | None]] = []
        skipped_count = 0
        for fpath, rel_subdir in expanded:
            skipped = fast_path_skip_check(
                fpath,
                entry_mode=EntryMode.GUI_DROP,
                force_chat=force_chat,
                logger=self._audit_logger,
            )
            if skipped is not None:
                skipped_count += 1
                self.queue_model.prepend_item(
                    QueueItem(
                        task_id=f"skip_{uuid.uuid4().hex[:8]}",
                        output_filename=None,
                        route_target=RouteTarget.SKIPPED,
                        output_path=None,
                        skip_reason=skipped.skip_reason,
                        entry_mode=EntryMode.GUI_DROP,
                        run_tag=skipped.run_tag,
                        source_path=fpath,
                    )
                )
                continue
            tid = f"drop_{uuid.uuid4().hex[:8]}"
            self._task_source_paths[tid] = fpath
            pending_entries.append((tid, fpath, rel_subdir))

        tasks: list[WorkerTask] = []
        batch_dir: Path | None = None
        if pending_entries:
            if len(safe_paths) == 1 and safe_paths[0].is_dir():
                active_terms = load_active_redact_terms(
                    self._vault_path, self._runtime_paths.config_dir
                )
                batch_dir = allocate_batch_output_dir(
                    self._root,
                    source_paths=[safe_paths[0]],
                    output_dir=self._runtime_paths.output_dir,
                    redact_terms=active_terms,
                )
                self._latest_output_dir = batch_dir
                self._active_batch_dirs.add(batch_dir)
            else:
                batch_dir = self._ensure_session_batch_dir()

            for tid, fpath, rel_subdir in pending_entries:
                tasks.append(
                    WorkerTask(
                        task_id=tid,
                        file_path=fpath,
                        raw_png_bytes=None,
                        orig_basename=fpath.name,
                        entry_mode=EntryMode.GUI_DROP,
                        force_chat=force_chat,
                        auto_chat=auto_chat,
                        output_dir=batch_dir,
                        rel_subdir=rel_subdir,
                        generate_thumbnail=True,
                    )
                )

        if len(tasks) >= 4:
            self.set_intake_compact(True)

        if tasks or skipped_count > 0:
            self._start_or_extend_batch(len(tasks) + skipped_count)
            for _ in range(skipped_count):
                self._record_batch_completion(RouteTarget.SKIPPED)

        if tasks and batch_dir is not None:
            for task in reversed(tasks):
                ext_hint = task.file_path.suffix.lower() if task.file_path is not None else ""
                self.queue_model.prepend_item(
                    QueueItem(
                        task_id=task.task_id,
                        output_filename=None,
                        route_target=RouteTarget.SKIPPED,
                        output_path=None,
                        entry_mode=EntryMode.GUI_DROP,
                        source_path=task.file_path,
                        is_processing=True,
                        input_ext_hint=ext_hint,
                    )
                )
            self.vault_panel.set_busy(True)
            futures = self._pool.submit_batch(tasks)
            for task, fut in zip(tasks, futures, strict=True):
                self._attach_drop_future(task.task_id, fut, batch_dir)
            self._refresh_pool_leds()
        return len(tasks)

    def _attach_drop_future(
        self, task_id: str, fut: Future[CommitEnvelope], output_dir: Path
    ) -> None:
        def _done(f: Future[CommitEnvelope]) -> None:
            if self._bridge.is_cancelled:
                return
            try:
                env: CommitEnvelope | None = f.result()
            except Exception as exc:
                env = None
                self._event_logger.log_event(
                    "worker_future_failed",
                    exc_type=type(exc).__name__,
                    error_code="ERR_RUNTIME",
                )
            self._bridge.emit_task_done(task_id, env, output_dir)

        fut.add_done_callback(_done)

    def _on_worker_task_completed(
        self, task_id: str, envelope: Any, output_dir: Any
    ) -> None:
        src_path = self._task_source_paths.pop(task_id, None)
        if not isinstance(output_dir, Path):
            return
        if not isinstance(envelope, CommitEnvelope):
            self.queue_model.resolve_item(
                task_id,
                QueueItem(
                    task_id=task_id,
                    output_filename=None,
                    route_target=RouteTarget.FAILED,
                    output_path=None,
                    error_code=ErrorCode.ERR_RUNTIME,
                    entry_mode=EntryMode.GUI_DROP,
                    source_path=src_path,
                ),
            )
            self._record_batch_completion(RouteTarget.FAILED)
            self._refresh_pool_leds()
            return

        res = commit_envelope(envelope, self._root, self._audit_logger, self._cfg, output_dir)
        redaction_total = sum(res.hits_by_rule.values())
        self.queue_model.resolve_item(
            task_id,
            QueueItem(
                task_id=task_id,
                output_filename=res.output_filename,
                route_target=res.route_target,
                output_path=res.output_path,
                rel_subdir_safe=envelope.rel_subdir_safe,
                review_reasons=tuple(res.review_reasons),
                skip_reason=res.skip_reason,
                error_code=res.error_code,
                thumb_png_bytes=envelope.thumb_png_bytes,
                entry_mode=res.entry_mode,
                run_tag=res.run_tag,
                page_count=res.page_count,
                redaction_count=redaction_total,
                checked=(res.route_target == RouteTarget.OUTPUT),
                source_path=src_path,
            ),
        )
        self._record_batch_completion(res.route_target)
        self._refresh_pool_leds()

    def trigger_clipboard_redaction(self, *, force_chat_override: bool | None = None) -> None:
        """Execute 4-branch in-memory clipboard redaction flow."""
        app = QApplication.instance()
        if not isinstance(app, QApplication):
            return
        clipboard = app.clipboard()
        payload = inspect_clipboard(clipboard.mimeData())

        if payload.kind == "urls":
            self._clip_review_banner.setVisible(False)
            self.enqueue_dropped_paths(payload.urls)
            return

        if payload.kind == "text_only":
            self._clip_review_banner.setVisible(False)
            self._show_banner("error", "不支持纯文本脱敏 · 剪贴板仍为原始明文")
            self.queue_model.prepend_item(
                QueueItem(
                    task_id=f"clip_txt_{uuid.uuid4().hex[:6]}",
                    output_filename=None,
                    route_target=RouteTarget.SKIPPED,
                    output_path=None,
                    skip_reason=SkipReason.SKIP_CLIPBOARD_TEXT_UNSUPPORTED,
                    entry_mode=EntryMode.CLIPBOARD,
                )
            )
            return

        if payload.kind == "empty" or payload.image is None:
            self._clip_review_banner.setVisible(False)
            self._show_banner("info", "剪贴板内无截图或受支持文件")
            return

        rgb, input_sha = qimage_to_white_composited_rgb(payload.image)
        if force_chat_override is None and input_sha == self._last_written_clip_sha:
            self._show_banner("info", "当前剪贴板已是脱敏截图，可直接粘贴")
            return

        png_bytes = rgb_array_to_png_bytes(rgb)
        self._submit_memory_png_redaction(
            png_bytes,
            input_sha,
            orig_basename="剪贴板截图.png",
            task_prefix="clip",
            force_chat_override=force_chat_override,
        )

    def _submit_memory_png_redaction(
        self,
        png_bytes: bytes,
        input_sha: str,
        *,
        orig_basename: str,
        task_prefix: str = "clip",
        force_chat_override: bool | None = None,
    ) -> None:
        """Submit zero-disk in-memory PNG bytes to ElasticWorkerPool and write back to clipboard."""
        batch_dir = self._ensure_session_batch_dir()
        force_chat, auto_chat = self._current_mode_flags()
        if force_chat_override is not None:
            force_chat = force_chat_override
            auto_chat = False

        task = WorkerTask(
            task_id=f"{task_prefix}_{uuid.uuid4().hex[:8]}",
            file_path=None,
            raw_png_bytes=png_bytes,
            orig_basename=orig_basename,
            entry_mode=EntryMode.CLIPBOARD,
            force_chat=force_chat,
            auto_chat=auto_chat,
            output_dir=batch_dir,
            rel_subdir=None,
            generate_thumbnail=True,
        )
        self._clip_review_banner.setVisible(False)
        self.queue_model.prepend_item(
            QueueItem(
                task_id=task.task_id,
                output_filename=None,
                route_target=RouteTarget.SKIPPED,
                output_path=None,
                entry_mode=EntryMode.CLIPBOARD,
                is_processing=True,
                input_ext_hint=".png",
            )
        )
        self._start_or_extend_batch(1)
        if (
            os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen"
            and not self.isVisible()
        ):
            self._floating_toast.show_message("正在离线脱敏…", auto_hide_ms=0, active=True)
        self.vault_panel.set_busy(True)
        fut = self._pool.submit_single(task)

        def _done(f: Future[CommitEnvelope]) -> None:
            if self._bridge.is_cancelled:
                return
            try:
                env: CommitEnvelope | None = f.result()
            except Exception:
                env = None
            self._bridge.emit_clipboard_done(task.task_id, env, input_sha)

        fut.add_done_callback(_done)
        self._refresh_pool_leds()

    def trigger_screen_capture(self) -> None:
        """Instantly zero-opacity hide workbench & island to avoid DWM ghosting, then snip."""
        if self._snip_overlay is not None:
            return
        is_offscreen = os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen"
        if not is_offscreen:
            self._pool.warmup_async()
        self.queue_view.hide_thumbnail_preview()
        self._island_auto_hide_timer.stop()
        self._snip_restore_main = self.isVisible()
        self._snip_restore_island = self.edge_island.isVisible()
        if self._snip_restore_main:
            self.setWindowOpacity(0.0)
            self.hide()
        if self._snip_restore_island:
            self.edge_island.setWindowOpacity(0.0)
            self.edge_island.hide()

        if is_offscreen or (not self._snip_restore_main and not self._snip_restore_island):
            delay_ms = 0
        else:
            QApplication.processEvents()
            if sys.platform == "win32":
                try:
                    ctypes.WinDLL("dwmapi").DwmFlush()
                except OSError:
                    pass
            delay_ms = 60
        QTimer.singleShot(delay_ms, self._launch_screen_capture_overlay)

    def _launch_screen_capture_overlay(self) -> None:
        if self._snip_overlay is not None:
            return
        backdrop, vrect = capture_virtual_desktop_pixmap()
        if backdrop.isNull() or vrect.isEmpty():
            self._restore_windows_after_snip()
            self._show_banner("error", "无法获取屏幕画面，请重试")
            return
        overlay = ScreenCaptureOverlay(backdrop, vrect)
        overlay.captured_png.connect(self._on_screen_captured)
        overlay.capture_cancelled.connect(self._on_screen_capture_cancelled)
        self._snip_overlay = overlay
        overlay.show()
        overlay.raise_()
        overlay.activateWindow()

    def _restore_windows_after_snip(self) -> None:
        self._snip_overlay = None
        self.setWindowOpacity(1.0)
        self.edge_island.setWindowOpacity(1.0)
        if self._snip_restore_island:
            self.edge_island.show()
        if self._snip_restore_main:
            self.showNormal()
            self.raise_()
            self.activateWindow()
        self._snip_restore_main = False
        self._snip_restore_island = False

    def _on_screen_captured(self, png_bytes: bytes, input_sha: str) -> None:
        self._restore_windows_after_snip()
        self._submit_memory_png_redaction(
            png_bytes,
            input_sha,
            orig_basename="截屏脱敏.png",
            task_prefix="snip",
        )

    def _on_screen_capture_cancelled(self) -> None:
        self._restore_windows_after_snip()

    def _on_clipboard_task_completed(
        self, task_id: str, envelope: Any, input_sha: str
    ) -> None:
        batch_dir = self._ensure_session_batch_dir()
        is_offscreen = os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen"
        if not isinstance(envelope, CommitEnvelope):
            self._floating_toast.hide()
            self.queue_model.resolve_item(
                task_id,
                QueueItem(
                    task_id=task_id,
                    output_filename=None,
                    route_target=RouteTarget.FAILED,
                    output_path=None,
                    error_code=ErrorCode.ERR_RUNTIME,
                    entry_mode=EntryMode.CLIPBOARD,
                ),
            )
            self._show_banner("error", "剪贴板脱敏异常，当前剪贴板仍为原图")
            self._record_batch_completion(RouteTarget.FAILED, play_sound=False)
            self._surface_window_for_alert()
            self._play_completion_sound(has_warning=True)
            self._refresh_pool_leds()
            return

        res = commit_envelope(envelope, self._root, self._audit_logger, self._cfg, batch_dir)
        redaction_total = sum(res.hits_by_rule.values())
        self.queue_model.resolve_item(
            task_id,
            QueueItem(
                task_id=task_id,
                output_filename=res.output_filename,
                route_target=res.route_target,
                output_path=res.output_path,
                rel_subdir_safe=envelope.rel_subdir_safe,
                review_reasons=tuple(res.review_reasons),
                skip_reason=res.skip_reason,
                error_code=res.error_code,
                thumb_png_bytes=envelope.thumb_png_bytes,
                entry_mode=EntryMode.CLIPBOARD,
                run_tag=res.run_tag,
                page_count=res.page_count,
                redaction_count=redaction_total,
                checked=(res.route_target == RouteTarget.OUTPUT),
            ),
        )
        self._record_batch_completion(res.route_target, play_sound=False)

        if res.route_target == RouteTarget.OUTPUT and res.output_path is not None:
            app = QApplication.instance()
            if isinstance(app, QApplication):
                ok, info = write_verified_redacted_image(
                    app.clipboard(), res.output_path.read_bytes(), flush_ole=False
                )
                if ok:
                    self._last_written_clip_sha = info
                    self._schedule_deferred_ole_flush()
                    self._show_banner("info", "脱敏完成并已写入剪贴板，可直接 Ctrl+V 粘贴")
                    self._play_completion_sound(has_warning=False)
                    if not is_offscreen and not self.isVisible():
                        self._floating_toast.show_message(
                            f"✓ 已脱敏写入剪贴板（涂黑 {redaction_total} 处）· 可直接 Ctrl+V",
                            auto_hide_ms=1800,
                            active=False,
                        )
                else:
                    self._floating_toast.hide()
                    self._show_banner("error", info)
                    self._surface_window_for_alert()
                    self._play_completion_sound(has_warning=True)
        elif res.route_target == RouteTarget.REVIEW_NEEDED and res.output_path is not None:
            self._floating_toast.hide()
            reasons_txt = "；".join(
                _CLIPBOARD_REVIEW_REASONS_ZH.get(r, r.value) for r in res.review_reasons
            )
            self._pending_clip_review = (task_id, input_sha, res.output_path)
            self._clip_review_label.setText(
                f"复核提醒（未覆写剪贴板）：{reasons_txt or '检测到高风险信号'}"
            )
            self._clip_review_banner.setVisible(True)
            self._surface_window_for_alert()
            self._play_completion_sound(has_warning=True)
        else:
            self._floating_toast.hide()
            self._show_banner("error", "剪贴板脱敏失败，当前剪贴板仍为原图")
            self._surface_window_for_alert()
            self._play_completion_sound(has_warning=True)

        self._refresh_pool_leds()

    def _on_clip_retry_chat(self) -> None:
        if self._pending_clip_review is None:
            return
        _, expected_sha, _ = self._pending_clip_review
        app = QApplication.instance()
        if not isinstance(app, QApplication):
            return
        payload = inspect_clipboard(app.clipboard().mimeData())
        if payload.kind != "image" or payload.image is None:
            self._show_banner("warn", "剪贴板内容已变更，请重新截图或打开复核件核对")
            return
        _, cur_sha = qimage_to_white_composited_rgb(payload.image)
        if cur_sha != expected_sha:
            self._show_banner("warn", "剪贴板内容已变更，请重新截图或打开复核件核对")
            return
        self.trigger_clipboard_redaction(force_chat_override=True)

    def _on_clip_confirm_write(self) -> None:
        if self._pending_clip_review is None:
            return
        task_id, _, review_path = self._pending_clip_review
        if not review_path.is_file():
            self._show_banner("error", "复核文件已不存在")
            return

        app = QApplication.instance()
        if not isinstance(app, QApplication):
            return
        ok, info = write_verified_redacted_image(
            app.clipboard(), review_path.read_bytes(), flush_ole=False
        )
        if not ok:
            self._show_banner("error", info)
            return

        self._last_written_clip_sha = info
        self._schedule_deferred_ole_flush()
        row = self.queue_model.find_row_by_task_id(task_id)
        if row >= 0:
            self._release_queue_row(row, write_clip_if_pending=False)
        self._pending_clip_review = None
        self._clip_review_banner.setVisible(False)
        self._show_banner("info", "已核对并写入剪贴板，可直接 Ctrl+V 粘贴")

    def _copy_single_queue_row(self, row: int) -> None:
        item = self.queue_model.item_at(row)
        if item is None or item.is_processing or item.route_target != RouteTarget.OUTPUT:
            return
        n = copy_output_files_to_clipboard([item])
        if n > 0:
            self._show_banner("info", f"已复制 {n} 份已脱敏文件（Ctrl+V 可直接粘贴）")

    def _on_copy_shortcut(self) -> None:
        focused = QApplication.focusWidget()
        if isinstance(focused, (QLineEdit, QPlainTextEdit)):
            return
        selected_rows = sorted({idx.row() for idx in self.queue_view.selectedIndexes()})
        selected_out = [
            it
            for r in selected_rows
            if (it := self.queue_model.item_at(r)) is not None
            and not it.is_processing
            and it.route_target == RouteTarget.OUTPUT
        ]
        items = selected_out if selected_out else self.queue_model.checked_output_items()
        if not items:
            return
        n = copy_output_files_to_clipboard(items)
        if n > 0:
            self._show_banner("info", f"已复制 {n} 份已脱敏文件（Ctrl+V 可直接粘贴）")

    def _locate_output_queue_row(self, row: int) -> None:
        self.queue_view.hide_thumbnail_preview()
        item = self.queue_model.item_at(row)
        if item is None or item.output_path is None or not item.output_path.exists():
            self._show_banner("warn", "输出文件已移动或不存在")
            return
        if sys.platform == "win32":
            try:
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                subprocess.Popen(
                    ["explorer.exe", f"/select,{item.output_path}"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                    creationflags=creationflags,
                )
            except OSError:
                try:
                    os.startfile(str(item.output_path.parent))  # type: ignore[attr-defined]
                except OSError:
                    self._show_banner("error", "无法定位输出文件所在文件夹")

    def _open_queue_row(self, row: int) -> None:
        self.queue_view.hide_thumbnail_preview()
        item = self.queue_model.item_at(row)
        if item is None or item.output_path is None or not item.output_path.is_file():
            return
        if sys.platform == "win32":
            try:
                os.startfile(str(item.output_path))  # type: ignore[attr-defined]
            except OSError:
                self._show_banner("error", "无法调用系统默认程序打开文件")

    def _open_source_queue_row(self, row: int) -> None:
        """Reveal the original source file in Windows Explorer for review/failed items."""
        self.queue_view.hide_thumbnail_preview()
        item = self.queue_model.item_at(row)
        if item is None or item.source_path is None or not item.source_path.exists():
            self._show_banner("warn", "原文件已移动或不存在")
            return
        if sys.platform == "win32":
            try:
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                subprocess.Popen(
                    ["explorer.exe", f"/select,{item.source_path}"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                    creationflags=creationflags,
                )
            except OSError:
                try:
                    os.startfile(str(item.source_path.parent))  # type: ignore[attr-defined]
                except OSError:
                    self._show_banner("error", "无法定位原文件所在文件夹")

    def _release_queue_row(self, row: int, *, write_clip_if_pending: bool = True) -> None:
        self.queue_view.hide_thumbnail_preview()
        item = self.queue_model.item_at(row)
        task_id = item.task_id if item is not None else None
        run_tag = item.run_tag if item is not None else None
        ok, info = self.queue_model.promote_reviewed_item(row)
        if not ok:
            self._show_banner("warn", info)
            return
        self._event_logger.log_event("manual_release", run_tag=run_tag)

        # Sync clipboard review banner: if this row was the pending review item, dismiss & writeback
        wrote_clip = False
        if self._pending_clip_review is not None and self._pending_clip_review[0] == task_id:
            self._pending_clip_review = None
            self._clip_review_banner.setVisible(False)
            if write_clip_if_pending:
                promoted = self.queue_model.item_at(row)
                if promoted is not None and promoted.output_path is not None:
                    app = QApplication.instance()
                    if isinstance(app, QApplication) and promoted.output_path.is_file():
                        clip_ok, clip_info = write_verified_redacted_image(
                            app.clipboard(),
                            promoted.output_path.read_bytes(),
                            flush_ole=False,
                        )
                        if clip_ok:
                            self._last_written_clip_sha = clip_info
                            self._schedule_deferred_ole_flush()
                            wrote_clip = True
        elif self.queue_model.counts()["review"] == 0:
            self._pending_clip_review = None
            self._clip_review_banner.setVisible(False)

        if wrote_clip:
            self._show_banner("info", f"已核验放行并写入剪贴板：{info}")
        else:
            self._show_banner("info", f"已核验放行并解锁外拖：{info}")

    def _on_open_output_dir(self) -> None:
        target = self._latest_output_dir or self._runtime_paths.output_dir
        target.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            try:
                os.startfile(str(target))  # type: ignore[attr-defined]
            except OSError:
                pass

    def _refresh_pool_leds(self) -> None:
        status: PoolStatus = self._pool.status_snapshot()
        active_count = min(4, status.in_flight_count)
        for idx, led in enumerate(self._leds):
            is_lit = idx < active_count
            if is_lit:
                led.setStyleSheet(
                    "background-color: #127E51; color: #FFFFFF; border-radius: 4px; "
                    "font-size: 10px; font-weight: 700;"
                )
            else:
                led.setStyleSheet(
                    "background-color: #DDDAD0; color: #6A706A; border-radius: 4px; "
                    "font-size: 10px; font-weight: 700;"
                )
        self.vault_panel.set_busy(status.in_flight_count > 0)
        if self._batch_total > 0 and self._batch_done < self._batch_total:
            self._refresh_telemetry_ui()

    def _cleanup_active_tmp_files(self) -> None:
        for batch_dir in list(self._active_batch_dirs):
            if not batch_dir.is_dir():
                continue
            for tmp in batch_dir.glob(".*.tmp"):
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass

    @staticmethod
    def _play_completion_sound(*, has_warning: bool) -> None:
        """Play a non-blocking Windows system chime when a batch finishes."""
        if sys.platform != "win32":
            return
        if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
            return
        try:
            import winsound

            sound_type = winsound.MB_ICONEXCLAMATION if has_warning else winsound.MB_ICONASTERISK
            winsound.MessageBeep(sound_type)
        except Exception:
            pass

    def enterEvent(self, event: QEnterEvent) -> None:
        self._island_auto_hide_timer.stop()
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        self._schedule_island_auto_hide()
        super().leaveEvent(event)

    def moveEvent(self, event: QMoveEvent) -> None:
        super().moveEvent(event)
        if (
            self._island_mode
            and not self._island_positioning
            and not self._island_pinned
            and self._island_auto_pos is not None
            and self.isVisible()
        ):
            if (self.pos() - self._island_auto_pos).manhattanLength() >= 8:
                self._island_pinned = True
                self._island_auto_hide_timer.stop()

    def changeEvent(self, event: QEvent) -> None:
        if event.type() in (QEvent.Type.WindowDeactivate, QEvent.Type.WindowStateChange):
            self.queue_view.hide_thumbnail_preview()
            if event.type() == QEvent.Type.WindowDeactivate or self.isMinimized():
                self.vault_panel.remask()
                if (
                    self._island_mode
                    and not self._island_pinned
                    and event.type() == QEvent.Type.WindowDeactivate
                    and self.isVisible()
                    and not self.edge_island.underMouse()
                ):
                    self.hide()
        super().changeEvent(event)

    def closeEvent(self, event: QCloseEvent) -> None:
        self.queue_view.hide_thumbnail_preview()
        is_offscreen = os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen"

        # Hide to system tray for background residency when clicking window X (unless force_quit)
        if (
            not self._force_quit
            and not is_offscreen
            and self._tray_icon is not None
            and self._tray_icon.isVisible()
        ):
            event.ignore()
            self.hide()
            if not self._tray_notified:
                self._tray_notified = True
                self._tray_icon.showMessage(
                    "PII 离线脱敏",
                    "已转入右下角托盘常驻后台（空闲 15 分钟自动释放引擎内存，右键托盘可彻底退出）",
                    build_app_logo_icon(),
                    2800,
                )
            return

        self._deferred_ole_flush_timer.stop()
        self._floating_toast.hide()
        self._floating_toast.close()

        if self._snip_overlay is not None:
            self._snip_overlay.hide()
            self._snip_overlay.close()
            self._snip_overlay = None
        if self._hotkey_filter is not None:
            app = QApplication.instance()
            if isinstance(app, QApplication):
                app.removeNativeEventFilter(self._hotkey_filter)
            self._hotkey_filter.unregister()
            self._hotkey_filter = None

        self.edge_island.cleanup()
        self.edge_island.hide()
        self.edge_island.close()
        if self._tray_icon is not None:
            self._tray_icon.hide()
        if self._pipe is not None:
            self._pipe.close()

        flush_os_clipboard()

        wait_mode = self._force_quit_wait_workers
        status = self._pool.status_snapshot()
        if status.in_flight_count > 0 and not self._skip_close_prompt and not is_offscreen:
            box = QMessageBox(self)
            box.setWindowTitle("任务正在处理中")
            box.setText(f"当前仍有 {status.in_flight_count} 个文件正在脱敏处理，请选择退出方式：")
            btn_wait = box.addButton("等待完成后退出", QMessageBox.ButtonRole.AcceptRole)
            box.addButton("立即中止并退出", QMessageBox.ButtonRole.DestructiveRole)
            btn_cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
            box.exec()
            clicked = box.clickedButton()
            if clicked == btn_cancel:
                if self._pipe is not None:
                    self._pipe.listen()
                event.ignore()
                return
            wait_mode = clicked == btn_wait

        self._led_timer.stop()
        self._bridge.cancel()
        self._pool.shutdown(wait=wait_mode, timeout_s=1.0)
        if not wait_mode:
            self._cleanup_active_tmp_files()
        event.accept()
