"""Zero-disk native PySide6 region screenshot overlay and Win32 Alt+Shift+A global hotkey."""

from __future__ import annotations

import ctypes
import os
import sys
from collections.abc import Callable

from PySide6.QtCore import QAbstractNativeEventFilter, QByteArray, QPoint, QRect, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QGuiApplication,
    QImage,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import QWidget

from pii_redactor.gui.clipboard_bridge import (
    qimage_to_white_composited_rgb,
    rgb_array_to_png_bytes,
)

_WM_HOTKEY = 0x0312
_MOD_ALT = 0x0001
_MOD_SHIFT = 0x0004
_MOD_NOREPEAT = 0x4000
_VK_A = 0x41
_DEFAULT_HOTKEY_ID = 0x5049  # 'PI'


class _WinPOINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _WinMSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("message", ctypes.c_uint),
        ("wParam", ctypes.c_size_t),
        ("lParam", ctypes.c_ssize_t),
        ("time", ctypes.c_uint32),
        ("pt", _WinPOINT),
    ]


class WindowsGlobalHotkeyFilter(QAbstractNativeEventFilter):
    """Register Win32 global hotkey (Alt+Shift+A) without any external dependencies."""

    def __init__(
        self,
        callback: Callable[[], None],
        *,
        hotkey_id: int = _DEFAULT_HOTKEY_ID,
        modifiers: int = _MOD_ALT | _MOD_SHIFT | _MOD_NOREPEAT,
        vk: int = _VK_A,
    ) -> None:
        super().__init__()
        self._callback = callback
        self._hotkey_id = hotkey_id
        self._modifiers = modifiers
        self._vk = vk
        self._registered = False

    @property
    def is_registered(self) -> bool:
        return self._registered

    def register(self) -> bool:
        """Register the OS-level hotkey on Windows desktop sessions."""
        if sys.platform != "win32":
            return False
        if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
            return False
        if self._registered:
            return True
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            ok = bool(user32.RegisterHotKey(None, self._hotkey_id, self._modifiers, self._vk))
            self._registered = ok
            return ok
        except OSError:
            return False

    def unregister(self) -> None:
        """Unregister the OS-level hotkey cleanly on application exit."""
        if not self._registered or sys.platform != "win32":
            return
        self._registered = False
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.UnregisterHotKey(None, self._hotkey_id)
        except OSError:
            pass

    def nativeEventFilter(
        self,
        eventType: QByteArray | bytes | bytearray | memoryview,
        message: int,
    ) -> tuple[bool, int]:
        if not self._registered:
            return False, 0
        if isinstance(eventType, QByteArray):
            et = bytes(eventType.data())
        else:
            et = bytes(eventType)
        if et != b"windows_generic_MSG":
            return False, 0
        try:
            msg_ptr = ctypes.cast(int(message), ctypes.POINTER(_WinMSG))
            msg = msg_ptr.contents
            if msg.message == _WM_HOTKEY and int(msg.wParam) == self._hotkey_id:
                self._callback()
                return True, 0
        except Exception:
            return False, 0
        return False, 0


def crop_qimage_to_png_bytes(source: QImage, rect: QRect) -> tuple[bytes, str]:
    """Crop a QImage in memory and encode as lossless metadata-free PNG + SHA-256."""
    bounded = rect.normalized().intersected(source.rect())
    if bounded.width() <= 0 or bounded.height() <= 0:
        raise ValueError("Empty selection rectangle")
    cropped = source.copy(bounded)
    rgb, sha = qimage_to_white_composited_rgb(cropped)
    return rgb_array_to_png_bytes(rgb), sha


def capture_virtual_desktop_pixmap() -> tuple[QPixmap, QRect]:
    """Capture all screens into a single unified QPixmap aligned to virtual desktop geometry."""
    screens = QGuiApplication.screens()
    if not screens:
        return QPixmap(), QRect()

    virtual_rect = QRect()
    for scr in screens:
        virtual_rect = virtual_rect.united(scr.geometry())

    if virtual_rect.width() <= 0 or virtual_rect.height() <= 0:
        return QPixmap(), QRect()

    max_dpr = max(1.0, max(float(scr.devicePixelRatio()) for scr in screens))
    phys_w = max(1, int(round(virtual_rect.width() * max_dpr)))
    phys_h = max(1, int(round(virtual_rect.height() * max_dpr)))

    canvas = QPixmap(phys_w, phys_h)
    canvas.setDevicePixelRatio(max_dpr)
    canvas.fill(QColor("#161816"))

    painter = QPainter(canvas)
    try:
        for scr in screens:
            geom = scr.geometry()
            grab = scr.grabWindow(0)
            if grab.isNull():
                continue
            target = QRect(
                geom.x() - virtual_rect.x(),
                geom.y() - virtual_rect.y(),
                geom.width(),
                geom.height(),
            )
            painter.drawPixmap(target, grab)
    finally:
        painter.end()

    return canvas, virtual_rect


class ScreenCaptureOverlay(QWidget):
    """Fullscreen translucent crosshair overlay that emits in-memory PNG bytes on release."""

    captured_png = Signal(bytes, str)  # png_bytes, input_sha256
    capture_cancelled = Signal()

    def __init__(
        self,
        backdrop: QPixmap,
        virtual_rect: QRect,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(
            parent,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool,
        )
        self._backdrop = backdrop
        self._virtual_rect = virtual_rect
        self._dpr = max(1.0, float(backdrop.devicePixelRatio()))
        self._origin: QPoint | None = None
        self._current: QPoint | None = None
        self._dragging = False

        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setMouseTracking(True)
        self.setGeometry(virtual_rect)

    def _selection_rect(self) -> QRect:
        if self._origin is None or self._current is None:
            return QRect()
        return QRect(self._origin, self._current).normalized().intersected(self.rect())

    def paintEvent(self, event: object) -> None:
        _ = event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        # Draw frozen desktop screenshot
        painter.drawPixmap(self.rect(), self._backdrop)

        # Dim the desktop
        painter.fillRect(self.rect(), QColor(18, 20, 18, 118))

        sel = self._selection_rect()
        if sel.width() > 1 and sel.height() > 1:
            # Reveal crisp un-dimmed region inside the selection box
            src_rect = QRect(
                int(round(sel.x() * self._dpr)),
                int(round(sel.y() * self._dpr)),
                int(round(sel.width() * self._dpr)),
                int(round(sel.height() * self._dpr)),
            )
            painter.drawPixmap(sel, self._backdrop, src_rect)

            # Terracotta orange crisp selection border
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor("#D94E18"), 2.0))
            painter.drawRect(sel)

            # Live pixel dimension pill
            phys_w = int(round(sel.width() * self._dpr))
            phys_h = int(round(sel.height() * self._dpr))
            dim_text = f"{phys_w} × {phys_h} px"
            dim_font = QFont("Consolas", 9)
            dim_font.setBold(True)
            painter.setFont(dim_font)
            tw = painter.fontMetrics().horizontalAdvance(dim_text) + 14
            th = 22
            dx = sel.left()
            dy = sel.top() - th - 6 if sel.top() >= th + 10 else sel.top() + 6
            pill = QRect(dx, dy, tw, th)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(22, 24, 22, 228))
            painter.drawRoundedRect(pill, 5.0, 5.0)
            painter.setPen(QColor("#FAF9F5"))
            painter.drawText(pill, int(Qt.AlignmentFlag.AlignCenter), dim_text)
        else:
            # Top-center subtle hint banner before drag begins
            hint = "按住鼠标左键框选区域，松手即自动离线脱敏 · Esc / 右键取消"
            hint_font = QFont("Microsoft YaHei UI", 10)
            hint_font.setBold(True)
            painter.setFont(hint_font)
            tw = painter.fontMetrics().horizontalAdvance(hint) + 28
            th = 32
            primary = QGuiApplication.primaryScreen()
            if primary is not None:
                pg = primary.geometry()
                cx = (pg.x() - self._virtual_rect.x()) + pg.width() // 2
                cy = (pg.y() - self._virtual_rect.y()) + 28
            else:
                cx = self.width() // 2
                cy = 28
            banner = QRect(cx - tw // 2, cy, tw, th)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(22, 24, 22, 224))
            painter.drawRoundedRect(banner, 16.0, 16.0)
            painter.setPen(QColor("#FAF9F5"))
            painter.drawText(banner, int(Qt.AlignmentFlag.AlignCenter), hint)

        painter.end()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.RightButton:
            self._cancel()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position().toPoint()
            self._origin = pos
            self._current = pos
            self._dragging = True
            self.update()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._dragging:
            self._current = event.position().toPoint()
            self.update()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton or not self._dragging:
            return
        self._dragging = False
        self._current = event.position().toPoint()
        sel = self._selection_rect()
        if sel.width() < 12 or sel.height() < 12:
            self._cancel()
            return

        phys_rect = QRect(
            int(round(sel.x() * self._dpr)),
            int(round(sel.y() * self._dpr)),
            int(round(sel.width() * self._dpr)),
            int(round(sel.height() * self._dpr)),
        )
        bounded_phys = phys_rect.normalized().intersected(self._backdrop.rect())
        if bounded_phys.width() <= 0 or bounded_phys.height() <= 0:
            self._cancel()
            return
        try:
            cropped_img = self._backdrop.copy(bounded_phys).toImage()
            rgb, sha = qimage_to_white_composited_rgb(cropped_img)
            png_bytes = rgb_array_to_png_bytes(rgb)
        except ValueError:
            self._cancel()
            return

        self.hide()
        self.captured_png.emit(png_bytes, sha)
        self.close()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self._cancel()
            return
        super().keyPressEvent(event)

    def _cancel(self) -> None:
        self._dragging = False
        self.hide()
        self.capture_cancelled.emit()
        self.close()
