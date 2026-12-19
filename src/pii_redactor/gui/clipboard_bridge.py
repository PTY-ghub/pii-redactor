"""Four-branch in-memory clipboard parser, stride-safe white compositor, and verified writeback."""

from __future__ import annotations

import ctypes
import hashlib
import io
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import numpy as np
from numpy.typing import NDArray
from PIL import Image
from PySide6.QtCore import QByteArray, QMimeData
from PySide6.QtGui import QClipboard, QGuiApplication, QImage

CLIPBOARD_RETRY_COUNT = 5
CLIPBOARD_RETRY_DELAY_MS = 40

_WINDOWS_MIME_EXCLUDE_MONITOR = (
    'application/x-qt-windows-mime;value="ExcludeClipboardContentFromMonitorProcessing"'
)
_WINDOWS_MIME_NO_HISTORY = 'application/x-qt-windows-mime;value="CanIncludeInHistory"'
_WINDOWS_MIME_NO_CLOUD = 'application/x-qt-windows-mime;value="CanUploadToCloudClipboard"'
_DWORD_ZERO = b"\x00\x00\x00\x00"


@dataclass(frozen=True)
class ClipboardPayload:
    """Normalized 4-branch clipboard inspection result."""

    kind: Literal["image", "urls", "text_only", "empty"]
    image: QImage | None = None
    urls: tuple[Path, ...] = ()


def inspect_clipboard(mime: QMimeData | None) -> ClipboardPayload:
    """Classify clipboard content in strict priority: image > local file urls > text > empty."""
    if mime is None:
        return ClipboardPayload(kind="empty")

    if mime.hasImage():
        raw_img = mime.imageData()
        if isinstance(raw_img, QImage) and not raw_img.isNull():
            return ClipboardPayload(kind="image", image=raw_img)

    if mime.hasUrls():
        local_paths = tuple(
            Path(url.toLocalFile())
            for url in mime.urls()
            if url.isLocalFile() and url.toLocalFile()
        )
        if local_paths:
            return ClipboardPayload(kind="urls", urls=local_paths)

    if mime.hasText() and mime.text().strip():
        return ClipboardPayload(kind="text_only")

    return ClipboardPayload(kind="empty")


def qimage_to_white_composited_rgb(img: QImage) -> tuple[NDArray[np.uint8], str]:
    """Convert QImage to contiguous RGB composited over pure white, respecting bytesPerLine."""
    if img.isNull() or img.width() <= 0 or img.height() <= 0:
        raise ValueError("Cannot normalize null or empty QImage")

    if not img.hasAlphaChannel():
        rgb888 = img.convertToFormat(QImage.Format.Format_RGB888)
        w = rgb888.width()
        h = rgb888.height()
        bpl = rgb888.bytesPerLine()
        raw_view = rgb888.constBits()
        flat = np.frombuffer(raw_view, dtype=np.uint8, count=h * bpl)
        rows = flat.reshape((h, bpl))[:, : w * 3].reshape((h, w, 3))
        contiguous = np.ascontiguousarray(rows, dtype=np.uint8)
        digest = hashlib.sha256(contiguous.tobytes()).hexdigest().lower()
        return contiguous, digest

    rgba = img.convertToFormat(QImage.Format.Format_RGBA8888)
    w = rgba.width()
    h = rgba.height()
    bpl = rgba.bytesPerLine()
    raw_view = rgba.constBits()
    flat = np.frombuffer(raw_view, dtype=np.uint8, count=h * bpl)
    rows = flat.reshape((h, bpl))[:, : w * 4].reshape((h, w, 4))

    if bool(np.all(rows[:, :, 3] == 255)):
        contiguous = np.ascontiguousarray(rows[:, :, :3], dtype=np.uint8)
        digest = hashlib.sha256(contiguous.tobytes()).hexdigest().lower()
        return contiguous, digest

    fg = rows[:, :, :3].astype(np.uint16)
    alpha = rows[:, :, 3:4].astype(np.uint16)
    composited = ((fg * alpha + 255 * (255 - alpha) + 127) // 255).astype(np.uint8)
    contiguous = np.ascontiguousarray(composited, dtype=np.uint8)
    digest = hashlib.sha256(contiguous.tobytes()).hexdigest().lower()
    return contiguous, digest


def rgb_array_to_png_bytes(rgb: NDArray[np.uint8]) -> bytes:
    """Encode an RGB numpy array into lossless, metadata-free PNG bytes in memory."""
    buf = io.BytesIO()
    Image.fromarray(rgb).save(buf, format="PNG", compress_level=1)
    return buf.getvalue()


def get_clipboard_sequence_number() -> int:
    """Return Win32 GetClipboardSequenceNumber() (0 on non-Windows)."""
    if sys.platform != "win32":
        return 0
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetClipboardSequenceNumber.restype = ctypes.c_uint32
        return int(user32.GetClipboardSequenceNumber())
    except OSError:
        return 0


def flush_os_clipboard() -> int:
    """Call Win32 OleFlushClipboard() and return HRESULT (0 == S_OK)."""
    if sys.platform != "win32":
        return 0
    try:
        ole32 = ctypes.WinDLL("ole32", use_last_error=True)
        ole32.OleFlushClipboard.restype = ctypes.c_long
        return int(ole32.OleFlushClipboard())
    except OSError:
        return -1


def build_clean_redacted_mime(qimg: QImage) -> QMimeData:
    """Build a clean QMimeData carrying only the redacted image and Windows exclusion flags."""
    mime = QMimeData()
    mime.setImageData(qimg)
    zero_bytes = QByteArray(_DWORD_ZERO)
    mime.setData(_WINDOWS_MIME_EXCLUDE_MONITOR, zero_bytes)
    mime.setData(_WINDOWS_MIME_NO_HISTORY, zero_bytes)
    mime.setData(_WINDOWS_MIME_NO_CLOUD, zero_bytes)
    return mime


def write_verified_redacted_image(
    clipboard: QClipboard,
    png_bytes: bytes,
    retries: int = CLIPBOARD_RETRY_COUNT,
    delay_ms: int = CLIPBOARD_RETRY_DELAY_MS,
    *,
    enforce_os_seq: bool | None = None,
    flush_ole: bool = True,
) -> tuple[bool, str]:
    """Write clean redacted PNG to clipboard, optionally flush OLE, and verify non-reentrantly."""
    qimg = QImage.fromData(png_bytes)
    if qimg.isNull():
        return False, "脱敏图像解码失败，剪贴板未被修改"

    expected_rgb, expected_sha = qimage_to_white_composited_rgb(qimg)
    if enforce_os_seq is None:
        enforce_os_seq = (
            sys.platform == "win32" and QGuiApplication.platformName().lower() != "offscreen"
        )

    attempts = max(1, int(retries))
    delay_s = max(0.0, float(delay_ms) / 1000.0)

    for attempt in range(attempts):
        seq_before = get_clipboard_sequence_number()
        mime = build_clean_redacted_mime(qimg)
        clipboard.setMimeData(mime)
        if flush_ole:
            hr = flush_os_clipboard()
            flush_ok = hr == 0
        else:
            flush_ok = True
        seq_after = get_clipboard_sequence_number()

        seq_ok = (not enforce_os_seq) or (seq_after > seq_before)

        readback_ok = False
        if seq_ok and flush_ok:
            read_img = clipboard.image()
            if not read_img.isNull():
                try:
                    read_rgb, read_sha = qimage_to_white_composited_rgb(read_img)
                    readback_ok = (
                        read_rgb.shape == expected_rgb.shape and read_sha == expected_sha
                    )
                except ValueError:
                    readback_ok = False

        if seq_ok and flush_ok and readback_ok:
            return True, expected_sha

        if attempt < attempts - 1 and delay_s > 0:
            time.sleep(delay_s)

    return False, "剪贴板被其他程序占用，写回失败，当前仍为原图"
