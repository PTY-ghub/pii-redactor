"""Windows 11 DWM Acrylic, WM_NCCALCSIZE/WM_NCHITTEST filter, and RHI pre-probe."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import sys
from collections.abc import Callable

from PySide6.QtCore import QAbstractNativeEventFilter, QByteArray
from PySide6.QtGui import QSurfaceFormat
from PySide6.QtQuick import QQuickWindow, QSGRendererInterface

_WM_NCCALCSIZE = 0x0083
_WM_NCHITTEST = 0x0084
_WM_NCLBUTTONDBLCLK = 0x00A3
HTCLIENT = 1
HTCAPTION = 2

_GWL_STYLE = -16
_WS_CAPTION = 0x00C00000
_WS_THICKFRAME = 0x00040000
_WS_MINIMIZEBOX = 0x00020000
_WS_MAXIMIZEBOX = 0x00010000
_WS_SYSMENU = 0x00080000

_SWP_NOMOVE = 0x0002
_SWP_NOZORDER = 0x0004
_SWP_FRAMECHANGED = 0x0020

_DWMWA_USE_IMMERSIVE_DARK_MODE = 20
_DWMWA_WINDOW_CORNER_PREFERENCE = 33
_DWMWA_SYSTEMBACKDROP_TYPE = 38
_DWMWCP_ROUND = 2
_DWMSBT_MAINWINDOW = 2
_DWMSBT_TRANSIENTWINDOW = 3
_WIN11_22H2_BUILD = 22621


class _DwmMargins(ctypes.Structure):
    _fields_ = [
        ("cxLeftWidth", ctypes.c_int),
        ("cxRightWidth", ctypes.c_int),
        ("cyTopHeight", ctypes.c_int),
        ("cyBottomHeight", ctypes.c_int),
    ]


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


def is_win11_22h2_or_newer() -> bool:
    """Return True on Windows 11 22H2+ (Build >= 22621)."""
    if sys.platform != "win32":
        return False
    try:
        return int(sys.getwindowsversion().build) >= _WIN11_22H2_BUILD
    except Exception:
        return False


def is_windows_transparency_enabled() -> bool:
    """Return True when Windows Personalize EnableTransparency is enabled (1)."""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            0,
            winreg.KEY_READ,
        ) as key:
            val, _ = winreg.QueryValueEx(key, "EnableTransparency")
            return bool(int(val))
    except OSError:
        return True


def _probe_d3d11_available() -> bool:
    """Lightweight probe verifying d3d11.dll is loadable on Windows."""
    if sys.platform != "win32":
        return False
    try:
        ctypes.WinDLL("d3d11", use_last_error=True)
        return True
    except OSError:
        return False


def probe_rhi_or_fallback() -> tuple[bool, bool]:
    """Pre-probe D3D11 RHI and Win11 22H2+ support BEFORE any QQuickWindow is constructed.

    Returns ``(dwm_supported, gpu_active)``. In offscreen mode or when D3D11 is unavailable,
    switches Qt Quick to Software rendering to guarantee zero crashes or black windows.
    """
    if (
        sys.platform != "win32"
        or os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen"
        or os.environ.get("QT_QUICK_BACKEND", "").lower() == "software"
    ):
        QQuickWindow.setGraphicsApi(QSGRendererInterface.GraphicsApi.Software)
        return False, False

    if not _probe_d3d11_available():
        QQuickWindow.setGraphicsApi(QSGRendererInterface.GraphicsApi.Software)
        return False, False

    # Enable 8-bit alpha buffer so Qt 6.8 D3D11 allocates DirectComposition premultiplied-alpha
    # swapchains for frameless translucent QQuickWindows (verified in P1 probe).
    fmt = QSurfaceFormat.defaultFormat()
    fmt.setAlphaBufferSize(8)
    QSurfaceFormat.setDefaultFormat(fmt)
    QQuickWindow.setDefaultAlphaBuffer(True)

    dwm_supported = is_win11_22h2_or_newer()
    return dwm_supported, True


def apply_qquick_win11_backdrop(window: QQuickWindow, *, acrylic: bool = False) -> bool:
    """Configure Clear Liquid Glass DirectComposition shell on MainWindow / SettingsDialog.

    Option A (default ``acrylic=False``): keeps the pure Qt 6.8 D3D11 DirectComposition
    premultiplied-alpha swapchain without invoking ``DWMWA_SYSTEMBACKDROP_TYPE=3`` (which
    degrades to an opaque ``#D6D6D6`` grey wall on virtual display adapters / GameViewer /
    unfocused windows), guaranteeing consistent crystal translucency on all Windows hosts.
    NEVER call this on EdgeIslandWindow.
    """
    if sys.platform != "win32":
        return False
    if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
        return False
    if not acrylic:
        try:
            hwnd = int(window.winId())
            if hwnd <= 0:
                return False
            if is_win11_22h2_or_newer():
                dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
                corner_val = ctypes.c_int(_DWMWCP_ROUND)
                dwmapi.DwmSetWindowAttribute(
                    wt.HWND(hwnd),
                    ctypes.c_uint(_DWMWA_WINDOW_CORNER_PREFERENCE),
                    ctypes.byref(corner_val),
                    ctypes.sizeof(corner_val),
                )
            return True
        except Exception:
            return True
    if not is_win11_22h2_or_newer():
        return False
    try:
        hwnd = int(window.winId())
        if hwnd <= 0:
            return False

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)

        user32.GetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int]
        user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
        user32.SetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_ssize_t]
        user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
        user32.SetWindowPos.argtypes = [
            wt.HWND,
            wt.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wt.UINT,
        ]
        user32.SetWindowPos.restype = wt.BOOL

        style = user32.GetWindowLongPtrW(wt.HWND(hwnd), _GWL_STYLE)
        new_style = (style | _WS_THICKFRAME | _WS_MINIMIZEBOX) & ~(
            _WS_CAPTION | _WS_SYSMENU | _WS_MAXIMIZEBOX
        )
        user32.SetWindowLongPtrW(wt.HWND(hwnd), _GWL_STYLE, new_style)

        dpr = max(1.0, float(window.devicePixelRatio()))
        phys_w = max(1, round(window.width() * dpr))
        phys_h = max(1, round(window.height() * dpr))
        user32.SetWindowPos(
            wt.HWND(hwnd),
            None,
            0,
            0,
            phys_w,
            phys_h,
            _SWP_NOMOVE | _SWP_NOZORDER | _SWP_FRAMECHANGED,
        )

        dark_val = ctypes.c_int(0)
        dwmapi.DwmSetWindowAttribute(
            wt.HWND(hwnd),
            ctypes.c_uint(_DWMWA_USE_IMMERSIVE_DARK_MODE),
            ctypes.byref(dark_val),
            ctypes.sizeof(dark_val),
        )
        corner_val = ctypes.c_int(_DWMWCP_ROUND)
        dwmapi.DwmSetWindowAttribute(
            wt.HWND(hwnd),
            ctypes.c_uint(_DWMWA_WINDOW_CORNER_PREFERENCE),
            ctypes.byref(corner_val),
            ctypes.sizeof(corner_val),
        )
        margins = _DwmMargins(-1, -1, -1, -1)
        r_frame = int(
            dwmapi.DwmExtendFrameIntoClientArea(wt.HWND(hwnd), ctypes.byref(margins))
        )
        backdrop_val = ctypes.c_int(_DWMSBT_TRANSIENTWINDOW)
        r_backdrop = int(
            dwmapi.DwmSetWindowAttribute(
                wt.HWND(hwnd),
                ctypes.c_uint(_DWMWA_SYSTEMBACKDROP_TYPE),
                ctypes.byref(backdrop_val),
                ctypes.sizeof(backdrop_val),
            )
        )
        return r_frame == 0 and r_backdrop == 0 and is_windows_transparency_enabled()
    except Exception:
        return False


def unpack_lparam_coords(lparam: int) -> tuple[int, int]:
    """Decode signed 16-bit screen (x, y) from Win32 lParam (supports negative monitors)."""
    x = ctypes.c_short(lparam & 0xFFFF).value
    y = ctypes.c_short((lparam >> 16) & 0xFFFF).value
    return int(x), int(y)


class Win11GlassWindowFilter(QAbstractNativeEventFilter):
    """Single app-level Win32 native event filter for MainWindow and SettingsDialog."""

    def __init__(self) -> None:
        super().__init__()
        self._entries: dict[
            int,
            tuple[
                Callable[[], tuple[int, int, float]],
                int,
                Callable[[], list[tuple[float, float, float, float]]],
            ],
        ] = {}

    def register_window(
        self,
        hwnd: int,
        *,
        titlebar_height_logical: int,
        exclude_rects_cb: Callable[[], list[tuple[float, float, float, float]]],
        rect_and_dpr_cb: Callable[[], tuple[int, int, float]] | None = None,
        window: QQuickWindow | None = None,
    ) -> None:
        if hwnd <= 0:
            return
        if rect_and_dpr_cb is None:
            def _default_rect_and_dpr(
                h: int = hwnd, w: QQuickWindow | None = window
            ) -> tuple[int, int, float]:
                dpr = max(1.0, float(w.devicePixelRatio())) if w is not None else 1.0
                if sys.platform == "win32":
                    rect = wt.RECT()
                    user32 = ctypes.WinDLL("user32", use_last_error=True)
                    user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
                    user32.GetWindowRect.restype = wt.BOOL
                    if user32.GetWindowRect(wt.HWND(h), ctypes.byref(rect)):
                        return int(rect.left), int(rect.top), dpr
                if w is not None:
                    return round(w.x() * dpr), round(w.y() * dpr), dpr
                return 0, 0, dpr

            rect_and_dpr_cb = _default_rect_and_dpr
        self._entries[int(hwnd)] = (rect_and_dpr_cb, int(titlebar_height_logical), exclude_rects_cb)

    def unregister_window(self, hwnd: int) -> None:
        self._entries.pop(int(hwnd), None)

    def handle_nchittest(self, hwnd: int, lparam: int) -> int | None:
        """Pure hit-test router returning HTCAPTION / HTCLIENT for registered HWNDs."""
        entry = self._entries.get(int(hwnd))
        if entry is None:
            return None
        rect_and_dpr_cb, titlebar_h, exclude_rects_cb = entry
        x_screen, y_screen = unpack_lparam_coords(lparam)
        win_left, win_top, dpr = rect_and_dpr_cb()
        safe_dpr = max(1.0, float(dpr))
        local_x = (x_screen - win_left) / safe_dpr
        local_y = (y_screen - win_top) / safe_dpr
        if 0.0 <= local_y < float(titlebar_h):
            for ex, ey, ew, eh in exclude_rects_cb():
                if ex <= local_x <= ex + ew and ey <= local_y <= ey + eh:
                    return HTCLIENT
            return HTCAPTION
        return HTCLIENT

    def nativeEventFilter(
        self,
        eventType: QByteArray | bytes | bytearray | memoryview,
        message: int,
    ) -> tuple[bool, int]:
        if isinstance(eventType, QByteArray):
            et = bytes(eventType.data())
        else:
            et = bytes(eventType)
        if et not in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
            return False, 0
        try:
            msg_ptr = ctypes.cast(int(message), ctypes.POINTER(_WinMSG))
            msg = msg_ptr.contents
            hwnd = int(msg.hwnd or 0)
            if hwnd not in self._entries:
                return False, 0
            msg_id = int(msg.message)
            if msg_id == _WM_NCCALCSIZE:
                if int(msg.wParam) != 0:
                    return True, 0
                return False, 0
            if msg_id == _WM_NCLBUTTONDBLCLK:
                return True, 0
            if msg_id == _WM_NCHITTEST:
                res = self.handle_nchittest(hwnd, int(msg.lParam))
                if res is not None:
                    return True, res
            return False, 0
        except Exception:
            return False, 0
