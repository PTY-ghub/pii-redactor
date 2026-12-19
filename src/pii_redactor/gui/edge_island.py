"""Ultra-compact Warm Mineral edge floating island widget (right/left/top dock)."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from PySide6.QtCore import QEvent, QPoint, QRect, QRectF, Qt, QTimer, Signal, Slot
from PySide6.QtGui import (
    QCloseEvent,
    QColor,
    QContextMenuEvent,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDragMoveEvent,
    QDropEvent,
    QEnterEvent,
    QFont,
    QGuiApplication,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QScreen,
    QShowEvent,
)
from PySide6.QtWidgets import QApplication, QMenu, QWidget

from pii_redactor.gui.icons import (
    build_app_logo_icon,
    build_clear_list_icon,
    build_clipboard_shield_icon,
    build_copy_bundle_icon,
    build_snip_icon,
)
from pii_redactor.gui.queue_model import (
    QueueItem,
    copy_output_files_to_clipboard,
    execute_file_drag,
)

DockEdge = Literal["right", "left", "top"]


class EdgeIslandWidget(QWidget):
    """Compact 38x156 Warm Mineral edge island with auto-peek, hover expand, and 4 smart icons."""

    expand_requested = Signal()
    hover_left = Signal()
    files_dropped = Signal(list)
    screen_capture_requested = Signal()
    clipboard_redact_requested = Signal()
    clear_queue_requested = Signal()
    copy_done_notice = Signal(int)
    release_workers_requested = Signal()
    dock_edge_changed = Signal(str)
    exit_island_mode_requested = Signal()
    quit_app_requested = Signal()

    def __init__(
        self,
        *,
        get_ready_items: Callable[[], list[QueueItem]],
        is_rejected_path: Callable[[Path], bool],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(
            parent,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAcceptDrops(True)
        self.setMouseTracking(True)

        self._get_ready_items = get_ready_items
        self._is_rejected_path = is_rejected_path
        self._dock_edge: DockEdge = "right"
        self._collapsed_peek: bool = False
        self._drag_active: bool = False

        # Live status state
        self._running: bool = False
        self._done: int = 0
        self._total: int = 0
        self._ready_count: int = 0
        self._warn_count: int = 0
        self._total_queue_count: int = 0

        # Pointer tracking for click vs drag on bottom smart button
        self._press_pos: QPoint | None = None
        self._press_zone: str | None = None

        # Screen & DPI tracking (prevents drift and Win32 layered surface clipping on DPI change)
        self._tracked_screen: QScreen | None = None
        self._display_signals_connected: bool = False
        self._last_dpr: float = 0.0
        self._needs_surface_resync: bool = False
        self._resyncing_surface: bool = False

        self._refresh_icons()

        # Coalesced reposition timer for rapid display / DPI change bursts
        self._reposition_timer = QTimer(self)
        self._reposition_timer.setSingleShot(True)
        self._reposition_timer.setInterval(60)
        self._reposition_timer.timeout.connect(self._on_reposition_timeout)

        # Hover-to-expand timer (220ms prevents accidental fly-by triggers)
        self._hover_timer = QTimer(self)
        self._hover_timer.setSingleShot(True)
        self._hover_timer.setInterval(220)
        self._hover_timer.timeout.connect(self._on_hover_timeout)

        # Long-idle auto-hide into 8px edge peek strip (15s when idle & empty)
        self._peek_timer = QTimer(self)
        self._peek_timer.setSingleShot(True)
        self._peek_timer.setInterval(15_000)
        self._peek_timer.timeout.connect(self._enter_peek_if_idle)

        self._connect_display_signals()
        self.reposition_on_screen()

    def _current_dpr(self) -> float:
        screen = QGuiApplication.primaryScreen()
        screen_dpr = float(screen.devicePixelRatio()) if screen is not None else 1.0
        widget_dpr = float(self.devicePixelRatioF())
        return max(1.0, widget_dpr, screen_dpr)

    def _refresh_icons(self) -> None:
        dpr = self._current_dpr()
        self._last_dpr = dpr
        scale = max(1.0, dpr)
        self._logo_pm = build_app_logo_icon().pixmap(
            int(round(22 * scale)), int(round(22 * scale))
        )
        self._snip_pm = build_snip_icon(int(round(16 * scale)), "#D94E18").pixmap(
            int(round(16 * scale)), int(round(16 * scale))
        )
        self._clear_pm = build_clear_list_icon(int(round(16 * scale)), "#383C38").pixmap(
            int(round(16 * scale)), int(round(16 * scale))
        )
        self._clear_disabled_pm = build_clear_list_icon(
            int(round(16 * scale)), "#B8B5AA"
        ).pixmap(int(round(16 * scale)), int(round(16 * scale)))
        self._clip_pm = build_clipboard_shield_icon(int(round(17 * scale)), "#D94E18").pixmap(
            int(round(17 * scale)), int(round(17 * scale))
        )
        self._copy_pm = build_copy_bundle_icon(int(round(17 * scale)), "#0D633E").pixmap(
            int(round(17 * scale)), int(round(17 * scale))
        )

    def _connect_display_signals(self) -> None:
        if not self._display_signals_connected:
            gui_app = QGuiApplication.instance()
            if isinstance(gui_app, QGuiApplication):
                gui_app.primaryScreenChanged.connect(self._on_primary_screen_changed)
                gui_app.screenAdded.connect(self._on_screens_topology_changed)
                gui_app.screenRemoved.connect(self._on_screens_topology_changed)
                gui_app.aboutToQuit.connect(self.cleanup)
                self._display_signals_connected = True
        self._bind_screen_signals(QGuiApplication.primaryScreen())

    def _disconnect_display_signals(self) -> None:
        if self._display_signals_connected:
            self._display_signals_connected = False
            gui_app = QGuiApplication.instance()
            if isinstance(gui_app, QGuiApplication):
                for sig, slot in (
                    (gui_app.primaryScreenChanged, self._on_primary_screen_changed),
                    (gui_app.screenAdded, self._on_screens_topology_changed),
                    (gui_app.screenRemoved, self._on_screens_topology_changed),
                    (gui_app.aboutToQuit, self.cleanup),
                ):
                    try:
                        sig.disconnect(slot)
                    except (RuntimeError, TypeError):
                        pass
        self._bind_screen_signals(None)

    def _bind_screen_signals(self, screen: QScreen | None) -> None:
        if self._tracked_screen is screen:
            return
        old = self._tracked_screen
        self._tracked_screen = None
        if old is not None:
            for sig, slot in (
                (old.geometryChanged, self._on_screen_geometry_changed),
                (old.availableGeometryChanged, self._on_screen_geometry_changed),
                (old.logicalDotsPerInchChanged, self._on_screen_dpi_changed),
                (old.physicalDotsPerInchChanged, self._on_screen_dpi_changed),
            ):
                try:
                    sig.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass
        if screen is not None:
            self._tracked_screen = screen
            screen.geometryChanged.connect(self._on_screen_geometry_changed)
            screen.availableGeometryChanged.connect(self._on_screen_geometry_changed)
            screen.logicalDotsPerInchChanged.connect(self._on_screen_dpi_changed)
            screen.physicalDotsPerInchChanged.connect(self._on_screen_dpi_changed)

    @Slot(QScreen)
    def _on_primary_screen_changed(self, screen: QScreen | None) -> None:
        self._bind_screen_signals(screen or QGuiApplication.primaryScreen())
        self._needs_surface_resync = True
        self._schedule_reposition()

    @Slot(QScreen)
    def _on_screens_topology_changed(self, _screen: QScreen | None = None) -> None:
        self._bind_screen_signals(QGuiApplication.primaryScreen())
        self._needs_surface_resync = True
        self._schedule_reposition()

    @Slot(QRect)
    def _on_screen_geometry_changed(self, _rect: QRect) -> None:
        self._schedule_reposition()

    @Slot(float)
    def _on_screen_dpi_changed(self, _dpi: float) -> None:
        self._needs_surface_resync = True
        self._schedule_reposition()

    def _schedule_reposition(self) -> None:
        self._reposition_timer.start()

    def _on_reposition_timeout(self) -> None:
        self.reposition_on_screen(force_surface_resync=self._needs_surface_resync)

    @property
    def dock_edge(self) -> DockEdge:
        return self._dock_edge

    @property
    def is_peek_hidden(self) -> bool:
        return self._collapsed_peek

    def set_dock_edge(self, edge: DockEdge) -> None:
        if edge not in ("right", "left", "top"):
            return
        self._dock_edge = edge
        self.reposition_on_screen()
        self.dock_edge_changed.emit(edge)
        self.update()

    def update_state(
        self,
        *,
        running: bool,
        done: int,
        total: int,
        ready_count: int,
        warn_count: int,
        total_queue_count: int,
    ) -> None:
        self._running = running
        self._done = done
        self._total = total
        self._ready_count = ready_count
        self._warn_count = warn_count
        self._total_queue_count = total_queue_count

        if running or ready_count > 0 or warn_count > 0:
            self._peek_timer.stop()
            if self._collapsed_peek:
                self._collapsed_peek = False
                self.reposition_on_screen()
        elif self.isVisible() and not self._collapsed_peek and not self.underMouse():
            self._peek_timer.start()

        self.update()

    def set_peek_hidden(self, hidden: bool) -> None:
        if self._collapsed_peek == hidden:
            return
        self._collapsed_peek = hidden
        self.reposition_on_screen()
        self.update()

    def _enter_peek_if_idle(self) -> None:
        if (
            not self._running
            and self._ready_count == 0
            and self._warn_count == 0
            and not self.underMouse()
            and not self._drag_active
        ):
            self.set_peek_hidden(True)

    def _on_hover_timeout(self) -> None:
        if (
            self.isVisible()
            and self.underMouse()
            and not self._drag_active
            and not self._collapsed_peek
        ):
            local_pos = self.mapFromGlobal(self.cursor().pos())
            if self._hit_zone(local_pos) == "logo":
                self.expand_requested.emit()

    def reposition_on_screen(self, *, force_surface_resync: bool = False) -> None:
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        self._bind_screen_signals(screen)
        avail = screen.availableGeometry()
        if self._collapsed_peek:
            if self._dock_edge == "top":
                w, h = 64, 9
                x = avail.left() + (avail.width() - w) // 2
                y = avail.top()
            else:
                w, h = 9, 64
                x = avail.right() - w + 1 if self._dock_edge == "right" else avail.left()
                y = avail.top() + (avail.height() - h) // 2
        else:
            if self._dock_edge == "top":
                w, h = 166, 38
                x = avail.left() + (avail.width() - w) // 2
                y = avail.top()
            else:
                w, h = 38, 156
                x = avail.right() - w + 1 if self._dock_edge == "right" else avail.left()
                y = avail.top() + (avail.height() - h) // 2

        dpr = self._current_dpr()
        dpr_changed = abs(dpr - self._last_dpr) > 1e-3
        if dpr_changed:
            self._refresh_icons()

        need_resync = (force_surface_resync or self._needs_surface_resync or dpr_changed) and (
            not self._resyncing_surface
        )
        self._needs_surface_resync = False

        if (
            need_resync
            and self.isVisible()
            and os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen"
        ):
            # Recreate Win32 WS_EX_LAYERED backing store cleanly after DPI/monitor changes.
            # Stepping through (w+1, h+1) forces Qt6 to reallocate the backing store bitmap
            # even when the logical size (e.g. 38x156) is unchanged across DPI switches.
            self._resyncing_surface = True
            try:
                self.hide()
                self.setFixedSize(w + 1, h + 1)
                self.setFixedSize(w, h)
                self.setGeometry(x, y, w, h)
                self.show()
            finally:
                self._resyncing_surface = False
        else:
            self.setFixedSize(w, h)
            self.setGeometry(x, y, w, h)
        self.update()

    def event(self, event: QEvent) -> bool:
        ev_type = event.type()
        if ev_type in (
            QEvent.Type.DevicePixelRatioChange,
            QEvent.Type.ScreenChangeInternal,
        ):
            self._needs_surface_resync = True
            self._schedule_reposition()
        return super().event(event)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if not self._resyncing_surface:
            if self._tracked_screen is None:
                self._connect_display_signals()
            self.reposition_on_screen()

    @Slot()
    def cleanup(self) -> None:
        """Stop timers and detach screen/DPI signal connections."""
        self._reposition_timer.stop()
        self._hover_timer.stop()
        self._peek_timer.stop()
        self._disconnect_display_signals()

    def closeEvent(self, event: QCloseEvent) -> None:
        self.cleanup()
        super().closeEvent(event)

    def _zone_rects(self) -> dict[str, QRect]:
        if self._collapsed_peek:
            return {}
        if self._dock_edge == "top":
            return {
                "logo": QRect(6, 4, 32, 30),
                "snip": QRect(46, 7, 26, 24),
                "clear": QRect(80, 7, 26, 24),
                "action": QRect(114, 5, 40, 28),
            }
        return {
            "logo": QRect(3, 6, 32, 42),
            "snip": QRect(6, 54, 26, 26),
            "clear": QRect(6, 86, 26, 26),
            "action": QRect(5, 118, 28, 30),
        }

    def _hit_zone(self, pos: QPoint) -> str | None:
        for name, rect in self._zone_rects().items():
            if rect.contains(pos):
                return name
        return None

    def paintEvent(self, event: object) -> None:
        _ = event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w, h = self.width(), self.height()

        # Edge-anchored rounded capsule path
        path = QPainterPath()
        r = 4.5 if self._collapsed_peek else 14.0
        rect = QRectF(0.5, 0.5, w - 1.0, h - 1.0)
        if self._dock_edge == "right":
            path.moveTo(rect.right(), rect.top())
            path.lineTo(rect.left() + r, rect.top())
            path.quadTo(rect.left(), rect.top(), rect.left(), rect.top() + r)
            path.lineTo(rect.left(), rect.bottom() - r)
            path.quadTo(rect.left(), rect.bottom(), rect.left() + r, rect.bottom())
            path.lineTo(rect.right(), rect.bottom())
            path.closeSubpath()
        elif self._dock_edge == "left":
            path.moveTo(rect.left(), rect.top())
            path.lineTo(rect.right() - r, rect.top())
            path.quadTo(rect.right(), rect.top(), rect.right(), rect.top() + r)
            path.lineTo(rect.right(), rect.bottom() - r)
            path.quadTo(rect.right(), rect.bottom(), rect.right() - r, rect.bottom())
            path.lineTo(rect.left(), rect.bottom())
            path.closeSubpath()
        else:
            path.moveTo(rect.left(), rect.top())
            path.lineTo(rect.left(), rect.bottom() - r)
            path.quadTo(rect.left(), rect.bottom(), rect.left() + r, rect.bottom())
            path.lineTo(rect.right() - r, rect.bottom())
            path.quadTo(rect.right(), rect.bottom(), rect.right(), rect.bottom() - r)
            path.lineTo(rect.right(), rect.top())
            path.closeSubpath()

        fill_color = QColor("#FFF8F3") if self._drag_active else QColor("#F6F5F0")
        border_color = QColor("#D94E18") if self._drag_active else QColor(22, 24, 22, 38)
        painter.fillPath(path, fill_color)
        painter.strokePath(path, QPen(border_color, 1.5 if self._drag_active else 1.0))

        if self._collapsed_peek:
            # Subtle terracotta indicator bar on the peek strip
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#D94E18"))
            if self._dock_edge == "top":
                painter.drawRoundedRect(QRectF(w * 0.3, 3.0, w * 0.4, 3.0), 1.5, 1.5)
            else:
                painter.drawRoundedRect(QRectF(3.0, h * 0.3, 3.0, h * 0.4), 1.5, 1.5)
            painter.end()
            return

        zones = self._zone_rects()

        # 1. Logo C + Progress Ring
        l_rect = zones["logo"]
        ring_size = 28
        rx = l_rect.center().x() - ring_size // 2
        ry = l_rect.top() + 1
        ring_rect = QRectF(float(rx), float(ry), float(ring_size), float(ring_size))

        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(22, 24, 22, 26), 2.2))
        painter.drawEllipse(ring_rect)

        if self._running:
            pct = (self._done / self._total) if self._total > 0 else 0.15
            span = int(round(-360 * max(0.12, min(1.0, pct)) * 16))
            arc_pen = QPen(
                QColor("#D94E18"), 2.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap
            )
            painter.setPen(arc_pen)
            painter.drawArc(ring_rect, 90 * 16, span)
        elif self._warn_count > 0:
            painter.setPen(QPen(QColor("#D97706"), 2.2))
            painter.drawEllipse(ring_rect)
        elif self._ready_count > 0:
            painter.setPen(QPen(QColor("#127E51"), 2.2))
            painter.drawEllipse(ring_rect)

        self._draw_centered_pixmap(painter, ring_rect, self._logo_pm, 22.0)

        # Tiny status label under logo in vertical mode
        if self._dock_edge != "top":
            stat_font = QFont("Segoe UI")
            stat_font.setPixelSize(10)
            stat_font.setBold(True)
            painter.setFont(stat_font)
            if self._running:
                painter.setPen(QColor("#D94E18"))
                txt = f"{self._done}/{self._total}"
            elif self._warn_count > 0:
                painter.setPen(QColor("#8C5000"))
                txt = f"!{self._warn_count}"
            elif self._ready_count > 0:
                painter.setPen(QColor("#0D633E"))
                txt = f"{self._ready_count}份"
            else:
                painter.setPen(QColor("#6A706A"))
                txt = "就绪"
            painter.drawText(
                QRect(2, ry + ring_size + 1, w - 4, 13),
                int(Qt.AlignmentFlag.AlignCenter),
                txt,
            )

        # 2. Instant Region Screenshot Icon
        s_rect = zones["snip"]
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#FCECE5"))
        painter.drawRoundedRect(s_rect, 7.0, 7.0)
        self._draw_centered_pixmap(painter, QRectF(s_rect), self._snip_pm, 16.0)

        # 3. Clear Queue Icon
        c_rect = zones["clear"]
        painter.setPen(Qt.PenStyle.NoPen)
        c_bg = QColor("#ECEAE2") if self._total_queue_count > 0 else QColor(236, 234, 226, 120)
        painter.setBrush(c_bg)
        painter.drawRoundedRect(c_rect, 7.0, 7.0)
        cpm = self._clear_pm if self._total_queue_count > 0 else self._clear_disabled_pm
        self._draw_centered_pixmap(painter, QRectF(c_rect), cpm, 16.0)

        # 4. Bottom Smart Action Icon (Clipboard Redact vs Copy/Drag Bundle)
        a_rect = zones["action"]
        has_ready = (not self._running) and (self._ready_count > 0)
        painter.setPen(Qt.PenStyle.NoPen)
        if has_ready:
            painter.setBrush(QColor("#E5F3EC"))
            painter.drawRoundedRect(a_rect, 8.0, 8.0)
            self._draw_centered_pixmap(painter, QRectF(a_rect), self._copy_pm, 17.0)
            # Tiny count dot
            badge_r = QRect(a_rect.right() - 12, a_rect.top() - 1, 13, 12)
            painter.setBrush(QColor("#127E51"))
            painter.drawRoundedRect(badge_r, 5.0, 5.0)
            bf = QFont("Segoe UI")
            bf.setPixelSize(8)
            bf.setBold(True)
            painter.setFont(bf)
            painter.setPen(QColor("#FFFFFF"))
            painter.drawText(
                badge_r, int(Qt.AlignmentFlag.AlignCenter), str(min(99, self._ready_count))
            )
        else:
            painter.setBrush(QColor("#FCECE5"))
            painter.drawRoundedRect(a_rect, 8.0, 8.0)
            self._draw_centered_pixmap(painter, QRectF(a_rect), self._clip_pm, 17.0)

        painter.end()

    @staticmethod
    def _draw_centered_pixmap(
        painter: QPainter, target_rect: QRectF, pm: object, logical_size: float
    ) -> None:
        """Draw pixmap centered inside target_rect in logical coordinates (immune to High-DPI)."""
        from PySide6.QtGui import QPixmap

        if not isinstance(pm, QPixmap) or pm.isNull():
            return
        half = logical_size / 2.0
        dest = QRectF(
            target_rect.center().x() - half,
            target_rect.center().y() - half,
            logical_size,
            logical_size,
        )
        painter.drawPixmap(dest, pm, QRectF(pm.rect()))

    def enterEvent(self, event: QEnterEvent) -> None:
        self._peek_timer.stop()
        if self._collapsed_peek:
            self.set_peek_hidden(False)
        pos = event.position().toPoint()
        if self._hit_zone(pos) == "logo":
            self._hover_timer.start()
        else:
            self._hover_timer.stop()
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        self._hover_timer.stop()
        self.hover_left.emit()
        if not self._running and self._ready_count == 0 and self._warn_count == 0:
            self._peek_timer.start()
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._hover_timer.stop()
            pos = event.position().toPoint()
            self._press_pos = pos
            self._press_zone = self._hit_zone(pos)
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        pos = event.position().toPoint()
        if event.buttons() == Qt.MouseButton.NoButton:
            if self._hit_zone(pos) == "logo":
                if not self._hover_timer.isActive():
                    self._hover_timer.start()
            else:
                self._hover_timer.stop()
        if (
            self._press_pos is not None
            and self._press_zone == "action"
            and (not self._running)
            and self._ready_count > 0
            and bool(event.buttons() & Qt.MouseButton.LeftButton)
            and (pos - self._press_pos).manhattanLength() >= QApplication.startDragDistance()
        ):
            self._press_pos = None
            self._press_zone = None
            items = self._get_ready_items()
            if items:
                execute_file_drag(self, items)
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._press_pos is not None:
            pos = event.position().toPoint()
            zone = self._hit_zone(pos)
            pressed = self._press_zone
            self._press_pos = None
            self._press_zone = None

            if zone == "snip" and pressed == "snip":
                self.screen_capture_requested.emit()
                return
            if zone == "clear" and pressed == "clear":
                if self._total_queue_count > 0:
                    self.clear_queue_requested.emit()
                return
            if zone == "action" and pressed == "action":
                if (not self._running) and self._ready_count > 0:
                    items = self._get_ready_items()
                    copied = copy_output_files_to_clipboard(items)
                    if copied > 0:
                        self.copy_done_notice.emit(copied)
                else:
                    self.clipboard_redact_requested.emit()
                return
            self.expand_requested.emit()
        super().mouseReleaseEvent(event)

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:
        self._hover_timer.stop()
        menu = QMenu(self)
        act_snip = menu.addAction("截屏即脱敏 (Alt+Shift+A)")
        menu.addSeparator()
        act_r = menu.addAction("贴靠屏幕右侧")
        act_l = menu.addAction("贴靠屏幕左侧")
        act_t = menu.addAction("贴靠屏幕顶部")
        menu.addSeparator()
        act_rel = menu.addAction("立即释放后台引擎内存")
        act_win = menu.addAction("切回普通窗口模式")
        act_quit = menu.addAction("退出程序")

        chosen = menu.exec(event.globalPos())
        if chosen == act_snip:
            self.screen_capture_requested.emit()
        elif chosen == act_r:
            self.set_dock_edge("right")
        elif chosen == act_l:
            self.set_dock_edge("left")
        elif chosen == act_t:
            self.set_dock_edge("top")
        elif chosen == act_rel:
            self.release_workers_requested.emit()
        elif chosen == act_win:
            self.exit_island_mode_requested.emit()
        elif chosen == act_quit:
            self.quit_app_requested.emit()

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.source() is not None:
            event.ignore()
            return
        mime = event.mimeData()
        if not mime.hasUrls():
            event.ignore()
            return
        paths = [Path(u.toLocalFile()) for u in mime.urls() if u.isLocalFile()]
        if not paths or any(self._is_rejected_path(p) for p in paths):
            event.ignore()
            return
        self._hover_timer.stop()
        self._peek_timer.stop()
        if self._collapsed_peek:
            self.set_peek_hidden(False)
        self._drag_active = True
        self.update()
        event.acceptProposedAction()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        if event.source() is not None or not event.mimeData().hasUrls():
            event.ignore()
            return
        self._hover_timer.stop()
        if not self._drag_active:
            self._drag_active = True
            self.update()
        event.acceptProposedAction()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        self._drag_active = False
        self.update()
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        self._drag_active = False
        self.update()
        if event.source() is not None:
            event.ignore()
            return
        local_paths = [Path(u.toLocalFile()) for u in event.mimeData().urls() if u.isLocalFile()]
        accepted = [p for p in local_paths if not self._is_rejected_path(p)]
        if not accepted:
            event.ignore()
            return
        event.acceptProposedAction()
        self.files_dropped.emit(accepted)
