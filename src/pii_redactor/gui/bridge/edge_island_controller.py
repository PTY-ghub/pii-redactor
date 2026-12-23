"""Adaptive EdgeIsland QML controller: pointer-delta drag, snap edge, and QWindow.setMask."""

from __future__ import annotations

from typing import Any, Literal

from PySide6.QtCore import Property, QObject, QPoint, QRect, QTimer, Signal, Slot
from PySide6.QtGui import QGuiApplication, QPainterPath, QRegion
from PySide6.QtQuick import QQuickWindow
from PySide6.QtWidgets import QMenu

from pii_redactor.gui.bridge.workbench_controller import WorkbenchController

_QtProp: Any = Property
_QtSlot: Any = Slot

DockEdge = Literal["right", "left", "top"]
_TOP_SNAP_THRESHOLD_PX = 76
_EDGE_MARGIN_PX = 0
_MASK_SAFETY_MARGIN_PX = 4
_AUTO_PEEK_DELAY_MS = 3500


def resolve_snap_edge(global_pos: QPoint, avail: QRect) -> DockEdge:
    """Resolve target dock edge from drop cursor position (top zone -> top, else left/right)."""
    if global_pos.y() <= avail.top() + _TOP_SNAP_THRESHOLD_PX:
        return "top"
    if global_pos.x() < avail.left() + (avail.width() // 2):
        return "left"
    return "right"


def build_capsule_mask_region(
    x: int,
    y: int,
    w: int,
    h: int,
    radius: int,
    *,
    margin: int = _MASK_SAFETY_MARGIN_PX,
) -> QRegion:
    """Build a rounded QRegion with shadow margin for OS cross-process click-through."""
    rx = max(0, int(x) - margin)
    ry = max(0, int(y) - margin)
    rw = max(1, int(w) + margin * 2)
    rh = max(1, int(h) + margin * 2)
    rr = max(1.0, float(radius) + margin * 0.5)
    path = QPainterPath()
    path.addRoundedRect(float(rx), float(ry), float(rw), float(rh), rr, rr)
    return QRegion(path.toFillPolygon().toPolygon())


class EdgeIslandController(QObject):
    """State machine for EdgeIslandWindow.qml (NO DWM Acrylic, discrete QWindow.setMask)."""

    stateChanged = Signal()
    pulseRequested = Signal()

    def __init__(
        self,
        workbench: WorkbenchController,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._wb = workbench
        self._expanded = False
        self._peek_hidden = False
        self._is_dragging = False
        self._hovered = False
        self._pulse_token = 0

        self._peek_timer = QTimer(self)
        self._peek_timer.setSingleShot(True)
        self._peek_timer.setInterval(_AUTO_PEEK_DELAY_MS)
        self._peek_timer.timeout.connect(self._enter_peek_if_idle)

        self._wb.queueStatsChanged.connect(self._on_workbench_stats_changed)
        self._wb.dockEdgeChanged.connect(self._on_dock_edge_changed)
        self._wb.batchFinished.connect(self._on_batch_finished)
        self._bound_window: QQuickWindow | None = None

        app = QGuiApplication.instance()
        if isinstance(app, QGuiApplication):
            app.screenAdded.connect(self._on_screen_topology_changed)
            app.screenRemoved.connect(self._on_screen_topology_changed)
            app.primaryScreenChanged.connect(self._on_screen_topology_changed)

    def _on_dock_edge_changed(self, _edge: str) -> None:
        self.stateChanged.emit()
        if self._bound_window is not None:
            self.snapWindowToEdge(self._bound_window)

    def _on_workbench_stats_changed(self) -> None:
        counts = self._wb.queue_model.counts()
        if self._wb.is_running or counts["ok"] > 0 or counts["review"] > 0:
            self._peek_timer.stop()
            if self._peek_hidden:
                self._peek_hidden = False
        elif not self._hovered and not self._is_dragging and not self._peek_hidden:
            if self._bound_window is not None and self._bound_window.isVisible():
                self._peek_timer.start()
        self.stateChanged.emit()

    def _enter_peek_if_idle(self) -> None:
        counts = self._wb.queue_model.counts()
        if (
            not self._wb.is_running
            and counts["ok"] == 0
            and counts["review"] == 0
            and not self._hovered
            and not self._is_dragging
            and self._bound_window is not None
            and self._bound_window.isVisible()
        ):
            self._peek_hidden = True
            self._expanded = False
            self.stateChanged.emit()

    def _on_screen_topology_changed(self, *_args: Any) -> None:
        if self._bound_window is not None and self._bound_window.isVisible():
            self.snapWindowToEdge(self._bound_window)

    def _on_batch_finished(self, ok_count: int) -> None:
        if ok_count > 0:
            self._peek_timer.stop()
            self._peek_hidden = False
            self._pulse_token += 1
            self.pulseRequested.emit()
            self.stateChanged.emit()

    def _set_expanded(self, val: bool) -> None:
        b = bool(val)
        self._hovered = b
        if b:
            self._peek_timer.stop()
            if self._peek_hidden:
                self._peek_hidden = False
        else:
            counts = self._wb.queue_model.counts()
            if (
                not self._wb.is_running
                and counts["ok"] == 0
                and counts["review"] == 0
                and not self._is_dragging
            ):
                self._peek_timer.start()
        if b != self._expanded or b:
            self._expanded = b
            self.stateChanged.emit()

    def _set_peek_hidden(self, val: bool) -> None:
        b = bool(val)
        if b:
            self._peek_timer.stop()
            self._expanded = False
        if b != self._peek_hidden:
            self._peek_hidden = b
            self.stateChanged.emit()

    def _set_is_dragging(self, val: bool) -> None:
        b = bool(val)
        if b:
            self._peek_timer.stop()
            self._peek_hidden = False
        if b != self._is_dragging:
            self._is_dragging = b
            self.stateChanged.emit()

    @_QtSlot(bool)
    def setPeekHidden(self, hidden: bool) -> None:
        self._set_peek_hidden(hidden)

    @_QtSlot()
    def scheduleAutoPeekIfIdle(self) -> None:
        counts = self._wb.queue_model.counts()
        if (
            not self._wb.is_running
            and counts["ok"] == 0
            and counts["review"] == 0
            and not self._hovered
            and not self._is_dragging
            and not self._peek_hidden
        ):
            self._peek_timer.start()

    def _status_label(self) -> str:
        if self._wb.is_running:
            elapsed = self._wb._batch_elapsed_s
            return f"脱敏中 {self._wb.batchDone}/{max(1, self._wb.batchTotal)} · {elapsed:.1f}s"
        counts = self._wb.queue_model.counts()
        if counts["review"] > 0:
            return f"已完成 · {counts['review']} 份需复核"
        if counts["ok"] > 0:
            return f"已完成 · {counts['ok']} 份就绪"
        return "离线就绪"

    def _top_action_label(self) -> str:
        if self._wb.is_running:
            return f"{self._wb.maxWorkers} 核"
        ready = self._wb.queue_model.counts()["ok"]
        if ready > 0:
            return f"拖出 {ready} 份"
        return "截屏"

    dockEdge = _QtProp(str, lambda self: self._wb.dock_edge, notify=stateChanged)
    expanded = _QtProp(bool, lambda self: self._expanded, _set_expanded, notify=stateChanged)
    peekHidden = _QtProp(
        bool, lambda self: self._peek_hidden, _set_peek_hidden, notify=stateChanged
    )
    isDragging = _QtProp(
        bool, lambda self: self._is_dragging, _set_is_dragging, notify=stateChanged
    )
    envelopeWidth = _QtProp(
        int, lambda self: 268 if self._wb.dock_edge == "top" else 56, notify=stateChanged
    )
    envelopeHeight = _QtProp(
        int, lambda self: 60 if self._wb.dock_edge == "top" else 176, notify=stateChanged
    )
    isRunning = _QtProp(bool, lambda self: self._wb.is_running, notify=stateChanged)
    progressValue = _QtProp(float, lambda self: self._wb.progress_value, notify=stateChanged)
    outputReadyCount = _QtProp(
        int, lambda self: self._wb.queue_model.counts()["ok"], notify=stateChanged
    )
    reviewCount = _QtProp(
        int, lambda self: self._wb.queue_model.counts()["review"], notify=stateChanged
    )
    totalQueueCount = _QtProp(
        int, lambda self: self._wb.queue_model.counts()["all"], notify=stateChanged
    )
    pulseToken = _QtProp(int, lambda self: self._pulse_token, notify=stateChanged)
    statusLabel = _QtProp(str, _status_label, notify=stateChanged)
    topActionLabel = _QtProp(str, _top_action_label, notify=stateChanged)

    @_QtSlot(QObject, int, int, int, int, int)
    def applyMaskForState(
        self, window: QObject, x: int, y: int, w: int, h: int, radius: int
    ) -> None:
        if isinstance(window, QQuickWindow):
            window.setMask(build_capsule_mask_region(x, y, w, h, radius))

    @_QtSlot(QObject, int, int)
    def moveWindowByDelta(self, window: QObject, dx: int, dy: int) -> None:
        """Move island via pointer delta setPosition() (never startSystemMove)."""
        if isinstance(window, QQuickWindow):
            window.setPosition(window.x() + int(dx), window.y() + int(dy))

    @_QtSlot(QObject, int, int)
    def commitDropSnap(self, window: QObject, global_x: int, global_y: int) -> None:
        if not isinstance(window, QQuickWindow):
            return
        pt = QPoint(int(global_x), int(global_y))
        screen = QGuiApplication.screenAt(pt) or QGuiApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        edge = resolve_snap_edge(pt, avail)
        self._wb.set_dock_edge(edge)
        self._position_on_screen(window, avail, edge, anchor_y=pt.y())

    @_QtSlot(QObject)
    def snapWindowToEdge(self, window: QObject) -> None:
        if not isinstance(window, QQuickWindow):
            return
        self._bound_window = window
        screen = window.screen() or QGuiApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        self._position_on_screen(window, avail, self._wb.dock_edge)

    @_QtSlot(QObject, int, int)
    def showContextMenu(self, window: QObject, global_x: int, global_y: int) -> None:
        menu = QMenu()
        act_show = menu.addAction("显示主工作台")
        act_peek = menu.addAction("立即贴边极简隐藏" if not self._peek_hidden else "展开悬浮岛")
        menu.addSeparator()
        act_right = menu.addAction("思路 A · 贴靠右侧（双核胶囊）")
        act_left = menu.addAction("思路 A · 贴靠左侧（双核胶囊）")
        act_top = menu.addAction("思路 B · 吸附顶部（横向灵动岛）")
        menu.addSeparator()
        act_snip = menu.addAction(f"框选截屏脱敏 ({self._wb.captureHotkey})")
        act_clip = menu.addAction("剪贴板图片脱敏 (Ctrl+Shift+V)")
        act_clear = menu.addAction("清空队列清单")
        act_release = menu.addAction("释放后台引擎内存")
        menu.addSeparator()
        act_quit = menu.addAction("退出程序")

        def _set_edge(edge: str) -> None:
            self._wb.set_dock_edge(edge)
            if isinstance(window, QQuickWindow):
                self.snapWindowToEdge(window)

        act_show.triggered.connect(self.restoreMainWindow)
        act_peek.triggered.connect(lambda: self.setPeekHidden(not self._peek_hidden))
        act_right.triggered.connect(lambda: _set_edge("right"))
        act_left.triggered.connect(lambda: _set_edge("left"))
        act_top.triggered.connect(lambda: _set_edge("top"))
        act_snip.triggered.connect(self.triggerQuickCapture)
        act_clip.triggered.connect(self.triggerQuickClipboard)
        act_clear.triggered.connect(self.clearQueue)
        act_release.triggered.connect(self._wb.releaseWorkers)
        act_quit.triggered.connect(lambda: self._wb.forceQuit(False, False))
        menu.exec(QPoint(int(global_x), int(global_y)))

    def _position_on_screen(
        self,
        window: QQuickWindow,
        avail: QRect,
        edge: DockEdge,
        *,
        anchor_y: int | None = None,
    ) -> None:
        ew = 268 if edge == "top" else 56
        eh = 60 if edge == "top" else 176
        if edge == "top":
            tx = avail.left() + (avail.width() - ew) // 2
            ty = avail.top()
        elif edge == "left":
            tx = avail.left()
            cy = anchor_y if anchor_y is not None else (avail.top() + avail.height() // 2)
            ty = max(
                avail.top() + 8,
                min(avail.bottom() - eh - 8, cy - eh // 2),
            )
        else:
            tx = avail.right() - ew + 1
            cy = anchor_y if anchor_y is not None else (avail.top() + avail.height() // 2)
            ty = max(
                avail.top() + 8,
                min(avail.bottom() - eh - 8, cy - eh // 2),
            )
        window.setPosition(int(tx), int(ty))

    @_QtSlot("QVariantList")
    def enqueueDroppedUrls(self, urls: list[Any]) -> None:
        self._wb.enqueueUrls(urls)

    @_QtSlot("QVariantList", result=bool)
    def isInternalDropMime(self, formats: list[Any]) -> bool:
        return bool(self._wb.isInternalDropMime(formats))

    @_QtSlot()
    def restoreMainWindow(self) -> None:
        self._wb.restoreMainWindowRequested.emit()

    @_QtSlot()
    def triggerQuickCapture(self) -> None:
        self._wb.triggerScreenCapture()

    @_QtSlot()
    def triggerQuickClipboard(self) -> None:
        self._wb.redactClipboard()

    @_QtSlot(result=int)
    def copyQuickOutputs(self) -> int:
        return int(self._wb.copySelectedOutputs())

    @_QtSlot()
    def clearQueue(self) -> None:
        self._wb.clearCompleted()

    @_QtSlot(QObject)
    def startQuickOutputDrag(self, source_window: QObject) -> None:
        self._wb.startOutputDrag([], source_window)
