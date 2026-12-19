"""Native QPainter vector icons and finalized Logo C (Black-Box Wordmark)."""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap

from pii_redactor.paths import resolve_app_dir

_LOGO_SIZES: tuple[int, ...] = (16, 24, 32, 48, 64, 128, 256)


def _render_logo_c_pixmap(size_px: int) -> QPixmap:
    """Render finalized Logo C (`C · 黑匣字标`) on its canonical 36x36 geometric grid."""
    pm = QPixmap(size_px, size_px)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        scale = float(size_px) / 36.0
        painter.scale(scale, scale)

        # Carbon-black rounded baseplate (#161816, rx=10) + subtle inner stroke
        base_rect = QRectF(0.375, 0.375, 35.25, 35.25)
        painter.setBrush(QColor("#161816"))
        inner_pen = QPen(QColor(255, 255, 255, 31))  # rgba(255,255,255,0.12)
        inner_pen.setWidthF(0.75)
        painter.setPen(inner_pen)
        painter.drawRoundedRect(base_rect, 10.0, 10.0)

        # Letter P warm-white (#FAF9F5) vertical stem + top arm
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#FAF9F5"))
        painter.drawRoundedRect(QRectF(9.0, 8.0, 5.5, 20.0), 1.6, 1.6)
        painter.drawRoundedRect(QRectF(16.5, 8.0, 10.5, 5.2), 2.6, 2.6)

        # Terracotta orange (#D94E18) solid redaction seal block
        painter.setBrush(QColor("#D94E18"))
        painter.drawRoundedRect(QRectF(16.5, 15.2, 10.5, 5.2), 1.6, 1.6)
    finally:
        painter.end()
    return pm


def build_app_logo_icon() -> QIcon:
    """Build multi-resolution QIcon using finalized Icon C asset with vector fallback."""
    icon = QIcon()
    assets_dir = resolve_app_dir() / "assets"
    png_path = assets_dir / "app_icon_c.png"
    ico_path = assets_dir / "pii-redactor.ico"
    if png_path.is_file():
        src_pm = QPixmap(str(png_path))
        if not src_pm.isNull():
            for sz in _LOGO_SIZES:
                icon.addPixmap(
                    src_pm.scaled(
                        sz,
                        sz,
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                )
            return icon
    if ico_path.is_file():
        ico = QIcon(str(ico_path))
        if not ico.isNull():
            return ico
    for sz in _LOGO_SIZES:
        icon.addPixmap(_render_logo_c_pixmap(sz))
    return icon


def _make_stroke_pen(color: str, width: float = 1.75) -> QPen:
    pen = QPen(QColor(color))
    pen.setWidthF(width)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    return pen


def build_drop_files_icon(size_px: int = 24, color: str = "#161816") -> QIcon:
    """Stacked document sheets icon for the drop well."""
    pm = QPixmap(size_px, size_px)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.scale(size_px / 24.0, size_px / 24.0)
        painter.setPen(_make_stroke_pen(color, 1.75))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        # Back sheet
        painter.drawRoundedRect(QRectF(7.5, 3.0, 11.5, 14.5), 2.0, 2.0)
        # Front sheet
        painter.drawRoundedRect(QRectF(4.5, 6.5, 11.5, 14.5), 2.0, 2.0)
        # Down arrow inside front sheet
        painter.drawLine(QPointF(10.25, 10.5), QPointF(10.25, 16.5))
        painter.drawLine(QPointF(8.0, 14.5), QPointF(10.25, 16.75))
        painter.drawLine(QPointF(12.5, 14.5), QPointF(10.25, 16.75))
    finally:
        painter.end()
    return QIcon(pm)


def build_clipboard_shield_icon(size_px: int = 24, color: str = "#D94E18") -> QIcon:
    """Clipboard + shield vector icon for the one-click clipboard redaction card."""
    pm = QPixmap(size_px, size_px)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.scale(size_px / 24.0, size_px / 24.0)
        painter.setPen(_make_stroke_pen(color, 1.75))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        # Clipboard frame
        painter.drawRoundedRect(QRectF(5.0, 4.5, 14.0, 16.5), 2.2, 2.2)
        painter.drawRoundedRect(QRectF(8.5, 2.5, 7.0, 3.2), 1.2, 1.2)
        # Inner redaction bars
        painter.drawLine(QPointF(8.5, 11.0), QPointF(15.5, 11.0))
        painter.drawLine(QPointF(8.5, 15.0), QPointF(13.5, 15.0))
    finally:
        painter.end()
    return QIcon(pm)


def build_eye_icon(*, masked: bool, size_px: int = 18, color: str = "#383C38") -> QIcon:
    """Eye / Eye-Off vector icon for encrypted vault visibility toggle."""
    pm = QPixmap(size_px, size_px)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.scale(size_px / 24.0, size_px / 24.0)
        painter.setPen(_make_stroke_pen(color, 1.75))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        eye_path = QPainterPath()
        eye_path.moveTo(2.5, 12.0)
        eye_path.quadTo(12.0, 4.0, 21.5, 12.0)
        eye_path.quadTo(12.0, 20.0, 2.5, 12.0)
        painter.drawPath(eye_path)
        painter.drawEllipse(QPointF(12.0, 12.0), 2.6, 2.6)
        if masked:
            painter.drawLine(QPointF(4.0, 20.0), QPointF(20.0, 4.0))
    finally:
        painter.end()
    return QIcon(pm)


def build_grip_icon(size_px: int = 16, color: str = "#929892") -> QIcon:
    """6-dot vertical drag grip icon for draggable OUTPUT queue rows."""
    pm = QPixmap(size_px, size_px)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.scale(size_px / 16.0, size_px / 16.0)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(color))
        for cx in (5.5, 10.5):
            for cy in (4.0, 8.0, 12.0):
                painter.drawEllipse(QPointF(cx, cy), 1.2, 1.2)
    finally:
        painter.end()
    return QIcon(pm)


def build_review_lock_icon(size_px: int = 16, color: str = "#8C5000") -> QIcon:
    """Padlock icon indicating drag-locked REVIEW_NEEDED rows."""
    pm = QPixmap(size_px, size_px)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.scale(size_px / 24.0, size_px / 24.0)
        painter.setPen(_make_stroke_pen(color, 1.85))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(QRectF(5.0, 11.0, 14.0, 10.0), 2.2, 2.2)
        shackle = QPainterPath()
        shackle.moveTo(8.0, 11.0)
        shackle.lineTo(8.0, 7.5)
        shackle.arcTo(QRectF(8.0, 3.5, 8.0, 8.0), 180.0, -180.0)
        shackle.lineTo(16.0, 11.0)
        painter.drawPath(shackle)
    finally:
        painter.end()
    return QIcon(pm)


def build_clear_list_icon(size_px: int = 18, color: str = "#383C38") -> QIcon:
    """Minimal trash/clear icon for clearing the queue from the floating island."""
    pm = QPixmap(size_px, size_px)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.scale(size_px / 24.0, size_px / 24.0)
        painter.setPen(_make_stroke_pen(color, 1.8))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawLine(QPointF(4.0, 6.5), QPointF(20.0, 6.5))
        painter.drawRoundedRect(QRectF(9.0, 3.2, 6.0, 3.3), 1.0, 1.0)
        painter.drawRoundedRect(QRectF(6.2, 6.5, 11.6, 13.8), 2.0, 2.0)
        painter.drawLine(QPointF(10.0, 10.5), QPointF(10.0, 16.5))
        painter.drawLine(QPointF(14.0, 10.5), QPointF(14.0, 16.5))
    finally:
        painter.end()
    return QIcon(pm)


def build_copy_bundle_icon(size_px: int = 18, color: str = "#0D633E") -> QIcon:
    """Stacked copy-files icon indicating click=Ctrl+C or drag=bundle drop to Agent."""
    pm = QPixmap(size_px, size_px)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.scale(size_px / 24.0, size_px / 24.0)
        painter.setPen(_make_stroke_pen(color, 1.8))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(QRectF(8.5, 7.5, 11.5, 13.0), 2.2, 2.2)
        path = QPainterPath()
        path.moveTo(8.5, 16.5)
        path.lineTo(6.0, 16.5)
        path.quadTo(4.0, 16.5, 4.0, 14.5)
        path.lineTo(4.0, 5.5)
        path.quadTo(4.0, 3.5, 6.0, 3.5)
        path.lineTo(14.0, 3.5)
        path.quadTo(16.0, 3.5, 16.0, 5.5)
        path.lineTo(16.0, 7.5)
        painter.drawPath(path)
    finally:
        painter.end()
    return QIcon(pm)


def build_snip_icon(size_px: int = 18, color: str = "#D94E18") -> QIcon:
    """Minimal scissors icon for instant region screenshot redaction."""
    pm = QPixmap(size_px, size_px)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.scale(size_px / 24.0, size_px / 24.0)
        painter.setPen(_make_stroke_pen(color, 1.85))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(QPointF(6.5, 6.5), 2.8, 2.8)
        painter.drawEllipse(QPointF(6.5, 17.5), 2.8, 2.8)
        painter.drawLine(QPointF(8.6, 8.6), QPointF(19.5, 19.5))
        painter.drawLine(QPointF(8.6, 15.4), QPointF(19.5, 4.5))
    finally:
        painter.end()
    return QIcon(pm)


def build_settings_icon(size_px: int = 16, color: str = "#383C38") -> QIcon:
    """Minimal gear icon for the header Settings button."""
    pm = QPixmap(size_px, size_px)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.scale(size_px / 24.0, size_px / 24.0)
        painter.setPen(_make_stroke_pen(color, 1.85))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(QPointF(12.0, 12.0), 3.4, 3.4)
        painter.drawEllipse(QPointF(12.0, 12.0), 7.6, 7.6)
        for dx, dy in (
            (0.0, -9.8),
            (0.0, 9.8),
            (-9.8, 0.0),
            (9.8, 0.0),
            (-6.9, -6.9),
            (6.9, -6.9),
            (-6.9, 6.9),
            (6.9, 6.9),
        ):
            painter.drawLine(
                QPointF(12.0 + dx * 0.78, 12.0 + dy * 0.78),
                QPointF(12.0 + dx, 12.0 + dy),
            )
    finally:
        painter.end()
    return QIcon(pm)


