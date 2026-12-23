"""Core QML bridge controller for the main workbench, worker pool, clipboard, and capture."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import uuid
import warnings
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from pathlib import Path
from typing import Any, cast

from PySide6.QtCore import Property, QEvent, QObject, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QGuiApplication, QImage
from PySide6.QtQuick import QQuickWindow
from PySide6.QtWidgets import QApplication, QFileDialog, QMenu, QSystemTrayIcon

from pii_redactor.config import PolicyConfig
from pii_redactor.core.audit_logger import AuditLogger
from pii_redactor.core.pool import ElasticWorkerPool
from pii_redactor.core.secret_vault import default_vault_path
from pii_redactor.gui.app import GuiEventLogger, SingleInstancePipe
from pii_redactor.gui.clipboard_bridge import (
    inspect_clipboard,
    qimage_to_white_composited_rgb,
    rgb_array_to_png_bytes,
    write_verified_redacted_image,
)
from pii_redactor.gui.icons import build_app_logo_icon
from pii_redactor.gui.queue_model import (
    INTERNAL_DRAG_MIME,
    QueueItem,
    RedactionQueueModel,
    copy_output_files_to_clipboard,
    execute_file_drag,
)
from pii_redactor.gui.screen_capture import (
    ScreenCaptureOverlay,
    WindowsGlobalHotkeyFilter,
    capture_virtual_desktop_pixmap,
    format_hotkey_display,
    normalize_hotkey_spec,
    parse_hotkey_spec,
)
from pii_redactor.gui.theme import compute_glass_alpha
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
    WorkerTask,
)
from pii_redactor.user_settings import (
    DockEdge,
    GlassTheme,
    RedactionMode,
    UserSettings,
    clamp_glass_opacity,
    save_user_settings,
)

_QtProp: Any = Property
_QtSlot: Any = Slot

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

    task_completed = Signal(str, object, object)
    clipboard_completed = Signal(str, object, str)

    def __init__(self) -> None:
        super().__init__(None)
        self._closed = threading.Event()

    @property
    def is_cancelled(self) -> bool:
        return self._closed.is_set()

    def cancel(self) -> None:
        """Set cancellation flag and disconnect all slots before teardown."""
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


class WorkbenchController(QObject):
    """Single source of truth for glassOpacity, queue state, worker pool, clipboard, and capture."""

    glassOpacityChanged = Signal()
    glassThemeChanged = Signal()
    captureHotkeyChanged = Signal()
    dwmActiveChanged = Signal()
    modeChanged = Signal()
    queueStatsChanged = Signal()
    statusBannerChanged = Signal()
    outputDirFallbackChanged = Signal()
    outputDirChanged = Signal(str)
    dockEdgeChanged = Signal(str)
    batchFinished = Signal(int)

    openSettingsRequested = Signal()
    dockToIslandRequested = Signal()
    restoreMainWindowRequested = Signal()
    quitRequested = Signal(bool, bool)

    def __init__(
        self,
        *,
        runtime_paths: RuntimePaths,
        model_paths: ModelPaths,
        cfg: PolicyConfig,
        user_settings: UserSettings,
        pipe: SingleInstancePipe | None = None,
        event_logger: GuiEventLogger | None = None,
        output_dir_fallback: bool = False,
        dwm_active: bool = False,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._runtime_paths = runtime_paths
        self._model_paths = model_paths
        self._cfg = cfg
        self._user_settings = user_settings
        self._pipe = pipe
        self._event_logger = event_logger or GuiEventLogger(runtime_paths.logs_dir)
        self._audit = AuditLogger(runtime_paths.logs_dir)
        self._vault_path = default_vault_path()

        self._dwm_active = bool(dwm_active)
        self._glass_opacity = clamp_glass_opacity(user_settings.glass_opacity)
        self._glass_theme: GlassTheme = user_settings.glass_theme
        self._capture_hotkey: str = normalize_hotkey_spec(user_settings.capture_hotkey)
        self._capture_hotkey_error: str = ""
        self._mode: RedactionMode = user_settings.mode
        self._dock_edge: DockEdge = user_settings.dock_edge
        self._pending_clip_src_png: bytes | None = None
        self._pending_clip_out_png: bytes | None = None
        self._pending_clip_redactions: int = 0

        self._status_banner_text = ""
        self._status_banner_tone = "info"
        self._output_dir_fallback_text = (
            "原配置的输出目录当前不可达，本次已临时回退至默认输出目录（未覆盖原设置）"
            if output_dir_fallback
            else ""
        )

        self.queue_model = RedactionQueueModel(self)
        self.queue_model.state_changed.connect(self._on_queue_state_changed)

        self._signal_bridge = PoolSignalBridge()
        self._signal_bridge.task_completed.connect(self._on_task_completed)
        self._signal_bridge.clipboard_completed.connect(self._on_clipboard_completed)

        self._pool: ElasticWorkerPool | None = None
        self._session_batch_dir: Path | None = None
        self._inflight_tasks: dict[str, Path | None] = {}
        self._batch_total = 0
        self._batch_done = 0
        self._batch_started_at: float | None = None
        self._batch_elapsed_s: float = 0.0
        self._max_workers: int = min(4, max(1, os.cpu_count() or 1))
        self._warm_alive: bool = False
        self._burst_workers: int = 0
        self._last_redacted_clipboard_sha: str | None = None
        self._capture_overlay: ScreenCaptureOverlay | None = None
        self._on_before_capture: Callable[[], None] | None = None
        self._on_after_capture: Callable[[], None] | None = None
        self._teardown_callback: Callable[[bool, bool], None] | None = None

        self._drag_in_progress = False
        self._pending_commit_envelopes: list[tuple[str, CommitEnvelope | None, Path]] = []

        self._opacity_save_timer = QTimer(self)
        self._opacity_save_timer.setSingleShot(True)
        self._opacity_save_timer.setInterval(200)
        self._opacity_save_timer.timeout.connect(self._persist_user_settings)

        # Runs ONLY while tasks are in flight (auto-stops when idle -> 0.0% idle CPU)
        self._telemetry_timer = QTimer(self)
        self._telemetry_timer.setInterval(400)
        self._telemetry_timer.timeout.connect(self._refresh_pool_telemetry)

        if self._pipe is not None:
            self._pipe.paths_received.connect(self._on_pipe_paths_received)

        self._hotkey_filter: WindowsGlobalHotkeyFilter | None = None
        self._tray_icon: QSystemTrayIcon | None = None
        self._tray_menu: QMenu | None = None
        self._tray_snip_action: Any = None
        if os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen":
            self._init_tray_and_hotkey()

    def set_capture_visibility_hooks(
        self,
        *,
        before_capture: Callable[[], None] | None,
        after_capture: Callable[[], None] | None,
    ) -> None:
        self._on_before_capture = before_capture
        self._on_after_capture = after_capture

    def set_teardown_callback(self, cb: Callable[[bool, bool], None] | None) -> None:
        self._teardown_callback = cb

    def set_dwm_active(self, active: bool) -> None:
        val = bool(active)
        if val != self._dwm_active:
            self._dwm_active = val
            self.dwmActiveChanged.emit()

    def _register_global_hotkey(self, spec: str) -> bool:
        app = QApplication.instance()
        if not isinstance(app, QApplication) or sys.platform != "win32":
            return True
        if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
            return True
        parsed = parse_hotkey_spec(spec)
        if parsed is None:
            return False
        mods, vk, _ = parsed
        if self._hotkey_filter is not None:
            app.removeNativeEventFilter(self._hotkey_filter)
            self._hotkey_filter.unregister()
            self._hotkey_filter = None
        flt = WindowsGlobalHotkeyFilter(self.triggerScreenCapture, modifiers=mods, vk=vk)
        if flt.register():
            app.installNativeEventFilter(flt)
            self._hotkey_filter = flt
            return True
        return False

    def _init_tray_and_hotkey(self) -> None:
        app = QApplication.instance()
        if not isinstance(app, QApplication):
            return
        if sys.platform == "win32":
            self._register_global_hotkey(self._capture_hotkey)

        if QSystemTrayIcon.isSystemTrayAvailable():
            tray = QSystemTrayIcon(build_app_logo_icon(), self)
            tray.setToolTip("PII 离线脱敏")
            menu = QMenu()
            act_show = menu.addAction("显示主工作台")
            act_island = menu.addAction("切换边缘悬浮岛")
            menu.addSeparator()
            act_snip = menu.addAction(f"框选截屏脱敏 ({self._capture_hotkey})")
            act_clip = menu.addAction("剪贴板图片脱敏 (Ctrl+Shift+V)")
            menu.addSeparator()
            act_settings = menu.addAction("设置与加密词库")
            act_quit = menu.addAction("退出")
            act_show.triggered.connect(self.restoreMainWindowRequested.emit)
            act_island.triggered.connect(self.dockToIslandRequested.emit)
            act_snip.triggered.connect(self.triggerScreenCapture)
            act_clip.triggered.connect(self.redactClipboard)
            act_settings.triggered.connect(self.openSettingsRequested.emit)
            act_quit.triggered.connect(lambda: self.forceQuit(False, False))
            tray.setContextMenu(menu)
            tray.activated.connect(self._on_tray_activated)
            tray.show()
            self._tray_icon = tray
            self._tray_menu = menu
            self._tray_snip_action = act_snip

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.restoreMainWindowRequested.emit()

    def _on_pipe_paths_received(self, paths: list[Path], _sender_admin: bool) -> None:
        self.restoreMainWindowRequested.emit()
        if paths:
            self.enqueue_dropped_paths(paths)

    # ------------------------------------------------------------------
    # Typed Python accessors + QML Properties
    # ------------------------------------------------------------------
    @property
    def glass_opacity(self) -> int:
        return self._glass_opacity

    def set_glass_opacity(self, value: int) -> None:
        clamped = clamp_glass_opacity(value)
        if clamped == self._glass_opacity:
            return
        self._glass_opacity = clamped
        self._user_settings = UserSettings(
            output_dir=self._user_settings.output_dir,
            mode=self._mode,
            dock_edge=self._dock_edge,
            glass_opacity=clamped,
            glass_theme=self._glass_theme,
            capture_hotkey=self._capture_hotkey,
        )
        self.glassOpacityChanged.emit()
        self._opacity_save_timer.start()

    def set_glass_theme(self, theme: str) -> None:
        if theme not in ("clear", "sky_blue"):
            return
        typed_theme = cast(GlassTheme, theme)
        if typed_theme == self._glass_theme:
            return
        self._glass_theme = typed_theme
        self._user_settings = UserSettings(
            output_dir=self._user_settings.output_dir,
            mode=self._mode,
            dock_edge=self._dock_edge,
            glass_opacity=self._glass_opacity,
            glass_theme=typed_theme,
            capture_hotkey=self._capture_hotkey,
        )
        self.glassThemeChanged.emit()
        self._persist_user_settings()

    @_QtSlot(str)
    def setGlassTheme(self, theme: str) -> None:
        self.set_glass_theme(theme)

    @_QtSlot(str, result=bool)
    def setCaptureHotkey(self, spec: str) -> bool:
        parsed = parse_hotkey_spec(spec)
        if parsed is None:
            self._capture_hotkey_error = "需包含修饰键（Ctrl/Alt/Shift）+ 字母/数字/F键"
            self.captureHotkeyChanged.emit()
            return False
        canonical = parsed[2]
        if canonical == self._capture_hotkey:
            self._capture_hotkey_error = ""
            self.captureHotkeyChanged.emit()
            return True
        prev = self._capture_hotkey
        if not self._register_global_hotkey(canonical):
            self._register_global_hotkey(prev)
            self._capture_hotkey_error = f"{canonical} 已被其他程序占用，已保留原快捷键"
            self.captureHotkeyChanged.emit()
            return False
        self._capture_hotkey = canonical
        self._capture_hotkey_error = ""
        self._user_settings = UserSettings(
            output_dir=self._user_settings.output_dir,
            mode=self._mode,
            dock_edge=self._dock_edge,
            glass_opacity=self._glass_opacity,
            glass_theme=self._glass_theme,
            capture_hotkey=canonical,
        )
        self._persist_user_settings()
        if self._tray_snip_action is not None:
            self._tray_snip_action.setText(f"框选截屏脱敏 ({canonical})")
        self.captureHotkeyChanged.emit()
        return True

    def _all_output_checked(self) -> bool:
        counts = self.queue_model.counts()
        return counts["ok"] > 0 and counts["checked"] == counts["ok"]

    def _active_workers(self) -> int:
        alive = (1 if self._warm_alive else 0) + max(0, self._burst_workers)
        return min(self._max_workers, alive)

    def _telemetry_text(self) -> str:
        if self._inflight_tasks:
            pct = int(round(self.progress_value * 100))
            elapsed = (
                max(0.0, time.monotonic() - self._batch_started_at)
                if self._batch_started_at is not None
                else self._batch_elapsed_s
            )
            return f"脱敏中 {self._batch_done}/{self._batch_total} ({pct}%) · {elapsed:.1f}s"
        if self._batch_total > 0 and self._batch_done >= self._batch_total:
            return f"已完成 {self._batch_done}/{self._batch_total} · {self._batch_elapsed_s:.1f}s"
        if self._active_workers() > 0:
            return "引擎热备"
        return "引擎就绪"

    def _refresh_pool_telemetry(self) -> None:
        if self._pool is not None:
            snap = self._pool.status_snapshot()
            self._warm_alive = bool(snap.warm_alive)
            self._burst_workers = int(snap.burst_workers)
        else:
            self._warm_alive = False
            self._burst_workers = 0
        if self._inflight_tasks and self._batch_started_at is not None:
            self._batch_elapsed_s = max(0.0, time.monotonic() - self._batch_started_at)
        elif not self._inflight_tasks and self._telemetry_timer.isActive():
            self._telemetry_timer.stop()
        self.queueStatsChanged.emit()

    glassOpacity = _QtProp(
        int, lambda self: self._glass_opacity, set_glass_opacity, notify=glassOpacityChanged
    )
    glassTheme = _QtProp(
        str, lambda self: self._glass_theme, set_glass_theme, notify=glassThemeChanged
    )
    captureHotkey = _QtProp(str, lambda self: self._capture_hotkey, notify=captureHotkeyChanged)
    captureHotkeyDisplay = _QtProp(
        str,
        lambda self: format_hotkey_display(self._capture_hotkey),
        notify=captureHotkeyChanged,
    )
    captureHotkeyError = _QtProp(
        str, lambda self: self._capture_hotkey_error, notify=captureHotkeyChanged
    )
    allOutputChecked = _QtProp(bool, _all_output_checked, notify=queueStatsChanged)
    maxWorkers = _QtProp(int, lambda self: self._max_workers, constant=True)
    activeWorkers = _QtProp(int, _active_workers, notify=queueStatsChanged)
    warmAlive = _QtProp(bool, lambda self: self._warm_alive, notify=queueStatsChanged)
    batchTotal = _QtProp(int, lambda self: self._batch_total, notify=queueStatsChanged)
    batchDone = _QtProp(int, lambda self: self._batch_done, notify=queueStatsChanged)
    telemetryText = _QtProp(str, _telemetry_text, notify=queueStatsChanged)
    hasClipboardReviewPending = _QtProp(
        bool,
        lambda self: self._pending_clip_out_png is not None,
        notify=statusBannerChanged,
    )
    glassAlpha = _QtProp(
        float, lambda self: compute_glass_alpha(self._glass_opacity), notify=glassOpacityChanged
    )
    dwmActive = _QtProp(
        bool, lambda self: self._dwm_active, set_dwm_active, notify=dwmActiveChanged
    )
    mode = _QtProp(str, lambda self: self._mode, notify=modeChanged)
    isRunning = _QtProp(
        bool, lambda self: len(self._inflight_tasks) > 0, notify=queueStatsChanged
    )
    progressValue = _QtProp(
        float,
        lambda self: (
            0.0
            if self._batch_total <= 0
            else min(1.0, max(0.0, float(self._batch_done) / float(self._batch_total)))
        ),
        notify=queueStatsChanged,
    )
    totalCount = _QtProp(
        int, lambda self: self.queue_model.counts()["all"], notify=queueStatsChanged
    )
    doneCount = _QtProp(int, lambda self: self._batch_done, notify=queueStatsChanged)
    outputReadyCount = _QtProp(
        int, lambda self: self.queue_model.counts()["ok"], notify=queueStatsChanged
    )
    reviewCount = _QtProp(
        int, lambda self: self.queue_model.counts()["review"], notify=queueStatsChanged
    )
    failedCount = _QtProp(
        int, lambda self: self.queue_model.counts()["fail"], notify=queueStatsChanged
    )
    checkedCount = _QtProp(
        int, lambda self: self.queue_model.counts()["checked"], notify=queueStatsChanged
    )
    filterMode = _QtProp(str, lambda self: self.queue_model.filter_mode, notify=queueStatsChanged)
    statusBannerText = _QtProp(
        str, lambda self: self._status_banner_text, notify=statusBannerChanged
    )
    statusBannerTone = _QtProp(
        str, lambda self: self._status_banner_tone, notify=statusBannerChanged
    )
    outputDirFallbackText = _QtProp(
        str, lambda self: self._output_dir_fallback_text, notify=outputDirFallbackChanged
    )
    queueModel = _QtProp(QObject, lambda self: self.queue_model, constant=True)

    @_QtSlot(int, result=float)
    def computeGlassAlpha(self, pct: int) -> float:
        return compute_glass_alpha(pct)

    @property
    def runtime_paths(self) -> RuntimePaths:
        return self._runtime_paths

    @property
    def user_settings(self) -> UserSettings:
        return self._user_settings

    @property
    def current_mode(self) -> RedactionMode:
        return self._mode

    @property
    def dock_edge(self) -> DockEdge:
        return self._dock_edge

    @property
    def is_running(self) -> bool:
        return len(self._inflight_tasks) > 0

    @property
    def progress_value(self) -> float:
        if self._batch_total <= 0:
            return 0.0
        return min(1.0, max(0.0, float(self._batch_done) / float(self._batch_total)))

    def _persist_user_settings(self) -> None:
        try:
            save_user_settings(self._runtime_paths.data_dir, self._user_settings)
        except OSError:
            self._event_logger.log_event("settings_save_failed", error_code="ERR_RUNTIME")

    def set_output_dir(self, new_dir: Path) -> None:
        resolved = new_dir.resolve()
        self._runtime_paths = self._runtime_paths.with_output_dir(resolved)
        self._session_batch_dir = None
        self._user_settings = UserSettings(
            output_dir=resolved,
            mode=self._mode,
            dock_edge=self._dock_edge,
            glass_opacity=self._glass_opacity,
            glass_theme=self._glass_theme,
            capture_hotkey=self._capture_hotkey,
        )
        self._persist_user_settings()
        if self._output_dir_fallback_text:
            self._output_dir_fallback_text = ""
            self.outputDirFallbackChanged.emit()
        self.outputDirChanged.emit(str(resolved))
        self.set_banner("脱敏输出目录已更新", "ok")

    def set_dock_edge(self, edge: str) -> None:
        if edge not in ("right", "left", "top"):
            return
        typed_edge = cast(DockEdge, edge)
        if typed_edge == self._dock_edge:
            return
        self._dock_edge = typed_edge
        self._user_settings = UserSettings(
            output_dir=self._user_settings.output_dir,
            mode=self._mode,
            dock_edge=typed_edge,
            glass_opacity=self._glass_opacity,
            glass_theme=self._glass_theme,
            capture_hotkey=self._capture_hotkey,
        )
        self._persist_user_settings()
        self.dockEdgeChanged.emit(typed_edge)

    def set_banner(self, text: str, tone: str = "info") -> None:
        self._status_banner_text = text
        self._status_banner_tone = tone
        self.statusBannerChanged.emit()

    # ------------------------------------------------------------------
    # Worker Pool & File Enqueue
    # ------------------------------------------------------------------
    def _ensure_pool(self) -> ElasticWorkerPool:
        if self._pool is None:
            self._pool = ElasticWorkerPool(
                model_paths=self._model_paths,
                config_dir=self._runtime_paths.config_dir,
                cfg=self._cfg,
                vault_path=self._vault_path,
            )
        return self._pool

    def _ensure_session_batch_dir(self, source_paths: list[Path] | None = None) -> Path:
        if self._session_batch_dir is None or not self._session_batch_dir.is_dir():
            terms = load_active_redact_terms(self._vault_path, self._runtime_paths.config_dir)
            self._session_batch_dir = allocate_batch_output_dir(
                self._runtime_paths.data_dir,
                source_paths=source_paths,
                output_dir=self._runtime_paths.output_dir,
                redact_terms=terms,
            )
        return self._session_batch_dir

    @_QtSlot("QVariantList")
    def enqueueUrls(self, urls: list[Any]) -> None:
        paths: list[Path] = []
        for raw in urls:
            if isinstance(raw, QUrl):
                local = raw.toLocalFile()
                if local:
                    paths.append(Path(local))
            elif isinstance(raw, str) and raw.strip():
                qurl = QUrl(raw)
                local = qurl.toLocalFile() if qurl.isLocalFile() else raw
                if local:
                    paths.append(Path(local))
        if paths:
            self.enqueue_dropped_paths(paths)

    @_QtSlot("QVariantList", result=bool)
    def isInternalDropMime(self, formats: list[Any]) -> bool:
        return any(str(fmt) == INTERNAL_DRAG_MIME for fmt in formats)

    def enqueue_dropped_paths(self, paths: Sequence[Path]) -> int:
        """Validate, expand, fast-skip, and submit dropped files/folders to ElasticWorkerPool."""
        accepted_roots: list[Path] = []
        rejected_count = 0
        extra_protected = (self._runtime_paths.output_dir,)
        for cand in paths:
            if is_rejected_drop_path(
                cand, self._runtime_paths.data_dir, extra_protected=extra_protected
            ):
                rejected_count += 1
                continue
            accepted_roots.append(cand)

        if not accepted_roots:
            if rejected_count > 0:
                self.set_banner("已拦截内部输出或受保护目录，避免重复脱敏", "warn")
            return 0

        expanded = expand_dropped_paths(
            accepted_roots,
            root=self._runtime_paths.data_dir,
            protected_dirs=extra_protected,
        )
        if not expanded:
            self.set_banner("未发现可处理文件", "warn")
            return 0

        force_chat = self._mode == "chat"
        auto_chat = self._mode == "auto"

        # Fast-skip before allocating batch dir so all-skipped drops leave no empty folder
        valid_pairs: list[tuple[Path, Path | None]] = []
        for src_path, rel_subdir in expanded:
            skip_res = fast_path_skip_check(
                src_path,
                entry_mode=EntryMode.GUI_DROP,
                force_chat=force_chat,
                logger=self._audit,
            )
            if skip_res is not None:
                skip_id = f"skip-{uuid.uuid4().hex[:8]}"
                self.queue_model.prepend_item(
                    QueueItem(
                        task_id=skip_id,
                        output_filename=None,
                        route_target=RouteTarget.SKIPPED,
                        output_path=None,
                        skip_reason=skip_res.skip_reason,
                        source_path=src_path,
                    )
                )
                continue
            valid_pairs.append((src_path, rel_subdir))

        if not valid_pairs:
            self.queueStatsChanged.emit()
            return 0

        batch_dir = self._ensure_session_batch_dir([p for p, _ in valid_pairs])
        pool = self._ensure_pool()
        submitted = 0
        if not self._inflight_tasks:
            self._batch_total = 0
            self._batch_done = 0
            self._batch_started_at = time.monotonic()
            self._batch_elapsed_s = 0.0

        tasks_to_submit: list[WorkerTask] = []
        task_ids: list[str] = []

        for src_path, rel_subdir in valid_pairs:
            task_id = f"job-{uuid.uuid4().hex[:10]}"
            self.queue_model.prepend_item(
                QueueItem(
                    task_id=task_id,
                    output_filename=None,
                    route_target=RouteTarget.OUTPUT,
                    output_path=None,
                    source_path=src_path,
                    is_processing=True,
                    input_ext_hint=src_path.suffix,
                )
            )
            self._inflight_tasks[task_id] = src_path
            self._batch_total += 1
            submitted += 1

            tasks_to_submit.append(
                WorkerTask(
                    task_id=task_id,
                    file_path=src_path,
                    raw_png_bytes=None,
                    orig_basename=src_path.name,
                    entry_mode=EntryMode.GUI_DROP,
                    force_chat=force_chat,
                    auto_chat=auto_chat,
                    output_dir=batch_dir,
                    rel_subdir=rel_subdir,
                    generate_thumbnail=True,
                )
            )
            task_ids.append(task_id)

        if tasks_to_submit:
            futures = pool.submit_batch(tasks_to_submit)
            for tid, fut in zip(task_ids, futures, strict=True):
                def _on_done(
                    f: Future[CommitEnvelope], t_id: str = tid, out_d: Path = batch_dir
                ) -> None:
                    self._handle_future_done(f, t_id, out_d)

                fut.add_done_callback(_on_done)
            if not self._telemetry_timer.isActive():
                self._telemetry_timer.start()
            self._refresh_pool_telemetry()

        if submitted > 0:
            self.set_banner(
                f"已加入 {submitted} 份文件，正在 {self._max_workers} 核离线脱敏…", "info"
            )
        elif rejected_count > 0:
            self.set_banner("已拦截受保护目录", "warn")
        self.queueStatsChanged.emit()
        return submitted

    def _handle_future_done(
        self, future: Future[CommitEnvelope], task_id: str, output_dir: Path
    ) -> None:
        if self._signal_bridge.is_cancelled:
            return
        try:
            env = future.result()
        except Exception:
            env = None
        self._signal_bridge.emit_task_done(task_id, env, output_dir)

    def _on_task_completed(
        self, task_id: str, envelope: CommitEnvelope | None, output_dir: Path
    ) -> None:
        if self._drag_in_progress:
            self._pending_commit_envelopes.append((task_id, envelope, output_dir))
            return
        self._apply_task_completion(task_id, envelope, output_dir)

    def _apply_task_completion(
        self, task_id: str, envelope: CommitEnvelope | None, output_dir: Path
    ) -> None:
        src_path = self._inflight_tasks.pop(task_id, None)
        self._batch_done += 1

        if envelope is None:
            self.queue_model.resolve_item(
                task_id,
                QueueItem(
                    task_id=task_id,
                    output_filename=None,
                    route_target=RouteTarget.FAILED,
                    output_path=None,
                    error_code=ErrorCode.ERR_RUNTIME,
                    source_path=src_path,
                ),
            )
        else:
            fsize = src_path.stat().st_size if (src_path is not None and src_path.is_file()) else 0
            job_res = commit_envelope(
                envelope,
                self._runtime_paths.data_dir,
                self._audit,
                self._cfg,
                output_dir,
                source_path=src_path,
                file_size=fsize,
            )
            out_path = job_res.output_path
            redactions = sum(job_res.hits_by_rule.values())
            self.queue_model.resolve_item(
                task_id,
                QueueItem(
                    task_id=task_id,
                    output_filename=out_path.name if out_path is not None else None,
                    route_target=job_res.route_target,
                    output_path=out_path,
                    rel_subdir_safe=envelope.rel_subdir_safe,
                    review_reasons=tuple(job_res.review_reasons),
                    skip_reason=job_res.skip_reason,
                    error_code=job_res.error_code,
                    thumb_png_bytes=envelope.thumb_png_bytes,
                    entry_mode=job_res.entry_mode,
                    run_tag=job_res.run_tag,
                    page_count=job_res.page_count,
                    redaction_count=redactions,
                    checked=(job_res.route_target == RouteTarget.OUTPUT),
                    source_path=src_path,
                ),
            )

        if not self._inflight_tasks:
            if self._batch_started_at is not None:
                self._batch_elapsed_s = max(0.0, time.monotonic() - self._batch_started_at)
                self._batch_started_at = None
            if self._telemetry_timer.isActive():
                self._telemetry_timer.stop()
            counts = self.queue_model.counts()
            if counts["review"] > 0:
                self.set_banner(
                    f"处理完成：{counts['ok']} 份可直接拖出，{counts['review']} 份待人工复核",
                    "warn",
                )
            elif counts["fail"] > 0:
                self.set_banner(
                    f"处理完成：{counts['ok']} 份已脱敏，{counts['fail']} 份已隔离",
                    "warn",
                )
            else:
                self.set_banner(f"全部完成：{counts['ok']} 份已脱敏，可直接拖出或复制", "ok")
            self.batchFinished.emit(counts["ok"])

        self._refresh_pool_telemetry()

    # ------------------------------------------------------------------
    # Clipboard & Screen Capture
    # ------------------------------------------------------------------
    @_QtSlot()
    def redactClipboard(self) -> None:
        app = QApplication.instance()
        if not isinstance(app, QApplication):
            return
        payload = inspect_clipboard(app.clipboard().mimeData())
        if payload.kind == "empty":
            self.set_banner("剪贴板为空，请先截图或复制图片", "warn")
            return
        if payload.kind == "text_only":
            self.set_banner("暂不支持纯文本剪贴板，请复制图片或文件", "warn")
            return
        if payload.kind == "urls":
            self.enqueue_dropped_paths(list(payload.urls))
            return
        if payload.image is not None:
            self._submit_qimage_for_clipboard(payload.image)

    def _submit_qimage_for_clipboard(
        self, qimage: QImage, *, force_chat_override: bool = False
    ) -> None:
        rgb, input_sha = qimage_to_white_composited_rgb(qimage)
        if (
            not force_chat_override
            and self._last_redacted_clipboard_sha
            and input_sha == self._last_redacted_clipboard_sha
        ):
            self.set_banner("剪贴板中的图片已是脱敏副本，无需重复处理", "info")
            return
        png_bytes = rgb_array_to_png_bytes(rgb)
        self._submit_raw_png_for_clipboard(
            png_bytes, input_sha, force_chat_override=force_chat_override
        )

    def _submit_raw_png_for_clipboard(
        self, png_bytes: bytes, input_sha: str, *, force_chat_override: bool = False
    ) -> None:
        self._pending_clip_src_png = png_bytes
        self._pending_clip_out_png = None
        self._pending_clip_redactions = 0
        pool = self._ensure_pool()
        task_id = f"clip-{uuid.uuid4().hex[:10]}"
        self._inflight_tasks[task_id] = None
        self._batch_total += 1
        self.set_banner("正在脱敏剪贴板图片…", "info")
        self.queueStatsChanged.emit()

        task = WorkerTask(
            task_id=task_id,
            file_path=None,
            raw_png_bytes=png_bytes,
            orig_basename="clipboard.png",
            entry_mode=EntryMode.CLIPBOARD,
            force_chat=(True if force_chat_override else (self._mode == "chat")),
            auto_chat=(False if force_chat_override else (self._mode == "auto")),
            output_dir=self._runtime_paths.output_dir,
            generate_thumbnail=False,
        )
        fut = pool.submit_single(task)
        def _on_clip_done(
            f: Future[CommitEnvelope], tid: str = task_id, sha: str = input_sha
        ) -> None:
            self._handle_clipboard_future(f, tid, sha)

        fut.add_done_callback(_on_clip_done)

    def _handle_clipboard_future(
        self, future: Future[CommitEnvelope], task_id: str, input_sha: str
    ) -> None:
        if self._signal_bridge.is_cancelled:
            return
        try:
            env = future.result()
        except Exception:
            env = None
        self._signal_bridge.emit_clipboard_done(task_id, env, input_sha)

    def _on_clipboard_completed(
        self, task_id: str, envelope: CommitEnvelope | None, _input_sha: str
    ) -> None:
        self._inflight_tasks.pop(task_id, None)
        self._batch_done += 1
        if not self._inflight_tasks:
            self._batch_total = 0
            self._batch_done = 0

        out_png: bytes | None = None
        if envelope is not None and envelope.tmp_path is not None and envelope.tmp_path.is_file():
            try:
                out_png = envelope.tmp_path.read_bytes()
            except OSError:
                out_png = None
            finally:
                try:
                    envelope.tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

        if envelope is None or out_png is None:
            self.set_banner("剪贴板图片脱敏失败，已安全中止（未改写剪贴板）", "error")
            self.queueStatsChanged.emit()
            return

        if envelope.result.route_target == RouteTarget.REVIEW_NEEDED:
            self._pending_clip_out_png = out_png
            self._pending_clip_redactions = sum(envelope.result.hits_by_rule.values())
            reasons = " / ".join(
                _CLIPBOARD_REVIEW_REASONS_ZH.get(r, r.value) for r in envelope.result.review_reasons
            )
            self.set_banner(f"剪贴板图片触发高风险复核（{reasons}），未自动写回剪贴板", "warn")
            self.restoreMainWindowRequested.emit()
            self.queueStatsChanged.emit()
            return

        self._pending_clip_src_png = None
        self._pending_clip_out_png = None
        app = QApplication.instance()
        if not isinstance(app, QApplication):
            return
        ok, res_or_err = write_verified_redacted_image(app.clipboard(), out_png)
        redactions = sum(envelope.result.hits_by_rule.values())
        if ok:
            self._last_redacted_clipboard_sha = res_or_err
            msg = f"剪贴板已脱敏写回（涂黑 {redactions} 处，不进历史记录）"
            self.set_banner(msg, "ok")
            if self._tray_icon is not None:
                self._tray_icon.showMessage(
                    "PII 离线脱敏", msg, QSystemTrayIcon.MessageIcon.NoIcon, 2200
                )
        else:
            self.set_banner(res_or_err or "剪贴板写回校验失败", "error")
        self.queueStatsChanged.emit()

    @_QtSlot()
    def retryClipboardChatMode(self) -> None:
        if self._pending_clip_src_png is None:
            return
        import hashlib

        raw = self._pending_clip_src_png
        sha = hashlib.sha256(raw).hexdigest()
        self._submit_raw_png_for_clipboard(raw, sha, force_chat_override=True)

    @_QtSlot()
    def confirmClipboardReviewWrite(self) -> None:
        if self._pending_clip_out_png is None:
            return
        out_png = self._pending_clip_out_png
        redactions = self._pending_clip_redactions
        self._pending_clip_src_png = None
        self._pending_clip_out_png = None
        app = QApplication.instance()
        if not isinstance(app, QApplication):
            return
        ok, res_or_err = write_verified_redacted_image(app.clipboard(), out_png)
        if ok:
            self._last_redacted_clipboard_sha = res_or_err
            self.set_banner(f"已人工确认并写回剪贴板（涂黑 {redactions} 处）", "ok")
        else:
            self.set_banner(res_or_err or "剪贴板写回校验失败", "error")

    @_QtSlot()
    def dismissClipboardReview(self) -> None:
        self._pending_clip_src_png = None
        self._pending_clip_out_png = None
        self.set_banner("", "info")

    @_QtSlot()
    def triggerScreenCapture(self) -> None:
        if self._capture_overlay is not None:
            return
        if self._on_before_capture is not None:
            self._on_before_capture()
        QTimer.singleShot(80, self._launch_capture_overlay)

    def _launch_capture_overlay(self) -> None:
        try:
            pixmap, virtual_geom = capture_virtual_desktop_pixmap()
            overlay = ScreenCaptureOverlay(pixmap, virtual_geom)
            overlay.captured_png.connect(self._on_capture_png)
            overlay.capture_cancelled.connect(self._on_capture_finished)
            self._capture_overlay = overlay
            overlay.show()
            overlay.raise_()
            overlay.activateWindow()
        except Exception:
            self._on_capture_finished()

    def _on_capture_png(self, png_bytes: bytes) -> None:
        self._on_capture_finished()
        if not png_bytes:
            return
        qimg = QImage.fromData(png_bytes)
        if not qimg.isNull():
            self._submit_qimage_for_clipboard(qimg)

    def _on_capture_finished(self) -> None:
        if self._capture_overlay is not None:
            try:
                self._capture_overlay.close()
                self._capture_overlay.deleteLater()
            except RuntimeError:
                pass
            self._capture_overlay = None
        if self._on_after_capture is not None:
            self._on_after_capture()

    # ------------------------------------------------------------------
    # Queue Actions, CF_HDROP Drag-out, and Navigation Slots
    # ------------------------------------------------------------------
    @_QtSlot()
    def pickFilesAndEnqueue(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            None,
            "选择待脱敏的 PDF 或图片",
            str(Path.home()),
            "支持的文件 (*.pdf *.png *.jpg *.jpeg *.bmp *.webp *.heic *.heif *.tif *.tiff)",
        )
        if files:
            self.enqueue_dropped_paths([Path(f) for f in files])

    @_QtSlot(str)
    def setMode(self, mode: str) -> None:
        if mode not in ("auto", "standard", "chat"):
            return
        typed_mode = cast(RedactionMode, mode)
        if typed_mode == self._mode:
            return
        self._mode = typed_mode
        self._user_settings = UserSettings(
            output_dir=self._user_settings.output_dir,
            mode=typed_mode,
            dock_edge=self._dock_edge,
            glass_opacity=self._glass_opacity,
            glass_theme=self._glass_theme,
            capture_hotkey=self._capture_hotkey,
        )
        self._persist_user_settings()
        self.modeChanged.emit()

    @_QtSlot(str)
    def setFilter(self, mode: str) -> None:
        self.queue_model.set_filter(mode)
        self.queueStatsChanged.emit()

    @_QtSlot(int)
    def toggleItemChecked(self, row: int) -> None:
        self.queue_model.toggle_checked(row)

    @_QtSlot(bool)
    def setAllOutputChecked(self, checked: bool) -> None:
        self.queue_model.set_all_output_checked(checked)

    @_QtSlot(int)
    def promoteReviewedItem(self, row: int) -> None:
        ok, msg = self.queue_model.promote_reviewed_item(row)
        if ok:
            self.set_banner(f"已放行：{msg}（现可安全拖出或复制）", "ok")
        else:
            self.set_banner(msg, "warn")

    @_QtSlot(int)
    def openQueueItem(self, row: int) -> None:
        item = self.queue_model.item_at(row)
        if item is None or item.output_path is None or not item.output_path.is_file():
            return
        self._open_path_in_os(item.output_path)

    @_QtSlot(int)
    def openSourceItem(self, row: int) -> None:
        item = self.queue_model.item_at(row)
        if item is None or item.source_path is None or not item.source_path.exists():
            return
        if sys.platform == "win32":
            subprocess.Popen(
                ["explorer.exe", f"/select,{item.source_path.resolve()}"],
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        else:
            self._open_path_in_os(item.source_path.parent)

    @_QtSlot("QVariantList", QObject)
    def startOutputDrag(self, task_ids: list[Any], source_window: QObject) -> None:
        ids = [str(tid) for tid in task_ids if str(tid).strip()]
        items = (
            self.queue_model.items_by_task_ids(ids)
            if ids
            else self.queue_model.checked_output_items()
        )
        if not items or self._drag_in_progress:
            return
        if isinstance(source_window, QQuickWindow):
            QApplication.sendEvent(source_window, QEvent(QEvent.Type.UngrabMouse))
        QTimer.singleShot(0, lambda: self._execute_buffered_drag(source_window, items))

    def _execute_buffered_drag(self, source_window: QObject, items: list[QueueItem]) -> None:
        if self._drag_in_progress:
            return
        self._drag_in_progress = True
        self.queue_model.begin_drag()
        try:
            execute_file_drag(source_window, items)
        finally:
            self._drag_in_progress = False
            self.queue_model.end_drag()
            buffered = list(self._pending_commit_envelopes)
            self._pending_commit_envelopes.clear()
            for tid, env, out_dir in buffered:
                self._apply_task_completion(tid, env, out_dir)

    @_QtSlot(result=int)
    def copySelectedOutputs(self) -> int:
        items = self.queue_model.checked_output_items()
        if not items:
            items = [
                it
                for it in self.queue_model.all_items()
                if not it.is_processing and it.route_target == RouteTarget.OUTPUT
            ]
        count = copy_output_files_to_clipboard(items)
        if count > 0:
            self.set_banner(f"已复制 {count} 份脱敏成品，可直接 Ctrl+V 粘贴给 AI", "ok")
        else:
            self.set_banner("当前没有可复制的已脱敏成品", "warn")
        return count

    @_QtSlot()
    def openOutputDir(self) -> None:
        target = self._session_batch_dir or self._runtime_paths.output_dir
        target.mkdir(parents=True, exist_ok=True)
        self._open_path_in_os(target)

    @_QtSlot()
    def openReviewDir(self) -> None:
        base = self._session_batch_dir or self._runtime_paths.output_dir
        rev = base / "_review_needed"
        target = rev if rev.is_dir() else base
        target.mkdir(parents=True, exist_ok=True)
        self._open_path_in_os(target)

    @_QtSlot()
    def clearCompleted(self) -> None:
        self.queue_model.clear_items()
        if not self._inflight_tasks:
            self._batch_total = 0
            self._batch_done = 0
            self._batch_started_at = None
            self._batch_elapsed_s = 0.0
        self.set_banner("已清空展示列表（已落盘文件不受影响）", "info")
        self.queueStatsChanged.emit()

    @_QtSlot(result=bool)
    def releaseWorkers(self) -> bool:
        if self._inflight_tasks:
            self.set_banner("当前有任务运行中，待完成后可释放后台引擎", "warn")
            return False
        if self._pool is not None:
            self._pool.release_idle_workers()
            self._pool.shutdown(wait=False)
            self._pool = None
        self._warm_alive = False
        self._burst_workers = 0
        self.set_banner("后台 OCR 引擎内存已释放", "ok")
        self.queueStatsChanged.emit()
        return True

    @_QtSlot()
    def toggleDockToIsland(self) -> None:
        self.dockToIslandRequested.emit()

    @_QtSlot()
    def openSettings(self) -> None:
        self.openSettingsRequested.emit()

    @_QtSlot(bool, bool)
    def forceQuit(self, skip_prompt: bool = False, wait_workers: bool = False) -> None:
        self.force_quit(skip_prompt=skip_prompt, wait_workers=wait_workers)

    def force_quit(self, *, skip_prompt: bool = False, wait_workers: bool = False) -> None:
        if self._teardown_callback is not None:
            self._teardown_callback(skip_prompt, wait_workers)
        else:
            self.shutdown_backend(wait_workers=wait_workers)
            self.quitRequested.emit(skip_prompt, wait_workers)

    def shutdown_backend(self, *, wait_workers: bool = False) -> None:
        """Stop timers, pipe, hotkey, tray, and worker pool AFTER QML engine destruction."""
        self._opacity_save_timer.stop()
        self._telemetry_timer.stop()
        self._signal_bridge.cancel()
        if self._pipe is not None:
            self._pipe.close()
        if self._hotkey_filter is not None:
            app = QGuiApplication.instance()
            if app is not None:
                app.removeNativeEventFilter(self._hotkey_filter)
            self._hotkey_filter.unregister()
            self._hotkey_filter = None
        if self._tray_icon is not None:
            self._tray_icon.hide()
            self._tray_icon.deleteLater()
            self._tray_icon = None
        if self._pool is not None:
            self._pool.shutdown(wait=wait_workers)
            self._pool = None

    def _on_queue_state_changed(self) -> None:
        self.queueStatsChanged.emit()

    @staticmethod
    def _open_path_in_os(target: Path) -> None:
        if sys.platform == "win32":
            os.startfile(str(target))
        else:
            subprocess.Popen(["xdg-open", str(target)])
