"""Virtualized redaction queue model, delegate, hover zoom preview, and OUTPUT-only CF_HDROP."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PySide6.QtCore import (
    QAbstractListModel,
    QEvent,
    QMimeData,
    QModelIndex,
    QPersistentModelIndex,
    QPoint,
    QRect,
    QSize,
    Qt,
    QUrl,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QContextMenuEvent,
    QDrag,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPen,
    QPixmap,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QFrame,
    QLabel,
    QListView,
    QMenu,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)

from pii_redactor.router import _move_with_retry
from pii_redactor.types import EntryMode, ErrorCode, ReviewReason, RouteTarget, SkipReason

THUMB_CACHE_MAX = 200
_ROW_HEIGHT = 74
_THUMB_W = 42
_THUMB_H = 52
_PREVIEW_MAX_W = 300
_PREVIEW_MAX_H = 390

_ROLE_ITEM = int(Qt.ItemDataRole.UserRole) + 1
_ROLE_THUMB = int(Qt.ItemDataRole.UserRole) + 2
_EMPTY_INDEX = QModelIndex()

_REVIEW_SHORT_LABELS: dict[ReviewReason, str] = {
    ReviewReason.DOC_ZERO_CONTENT: "零内容",
    ReviewReason.HEADER_OR_PAGE_LOW_OCR_CONF: "低置信OCR",
    ReviewReason.ANCHOR_WITHOUT_REDACTION: "锚点未覆盖",
    ReviewReason.CHAT_UI_SUSPECTED_UNROUTED: "疑似聊天图",
}

_ERROR_SHORT_LABELS: dict[ErrorCode, str] = {
    ErrorCode.ERR_PDF_ENCRYPTED: "PDF已加密",
    ErrorCode.ERR_IMAGE_CORRUPT: "文件损坏",
    ErrorCode.ERR_IMAGE_TOO_LARGE: "超过64MP上限",
    ErrorCode.ERR_ANIMATED_UNSUPPORTED: "不支持动态图",
    ErrorCode.ERR_MODEL_MISSING: "模型缺失",
    ErrorCode.ERR_RUNTIME: "处理异常",
}

_SKIP_SHORT_LABELS: dict[SkipReason, str] = {
    SkipReason.SKIP_FILE_LOCKED: "文件被占用",
    SkipReason.SKIP_UNSUPPORTED_EXT: "格式不支持",
    SkipReason.SKIP_CLIPBOARD_NO_IMAGE: "剪贴板无图",
    SkipReason.SKIP_CLIPBOARD_TEXT_UNSUPPORTED: "不支持纯文本",
    SkipReason.SKIP_CLIPBOARD_DUPLICATE: "已是脱敏图",
}


@dataclass
class QueueItem:
    """Zero-plaintext queue row state backed by RedactionQueueModel."""

    task_id: str
    output_filename: str | None
    route_target: RouteTarget
    output_path: Path | None
    rel_subdir_safe: tuple[str, ...] = ()
    review_reasons: tuple[ReviewReason, ...] = ()
    skip_reason: SkipReason | None = None
    error_code: ErrorCode | None = None
    thumb_png_bytes: bytes | None = None
    entry_mode: EntryMode = EntryMode.GUI_DROP
    run_tag: str = ""
    page_count: int = 0
    redaction_count: int = 0
    checked: bool = False
    source_path: Path | None = None
    is_processing: bool = False
    input_ext_hint: str = ""


def build_file_drag_mime(items: Sequence[QueueItem]) -> QMimeData | None:
    """Pure constructor: strictly allow ONLY existing RouteTarget.OUTPUT files for CF_HDROP."""
    urls: list[QUrl] = []
    seen: set[str] = set()
    for item in items:
        if item.is_processing or item.route_target != RouteTarget.OUTPUT:
            continue
        if item.output_path is None or not item.output_path.is_file():
            continue
        resolved = str(item.output_path.resolve())
        if resolved in seen:
            continue
        seen.add(resolved)
        urls.append(QUrl.fromLocalFile(resolved))
    if not urls:
        return None
    mime = QMimeData()
    mime.setUrls(urls)
    return mime


def execute_file_drag(source_widget: QWidget, items: Sequence[QueueItem]) -> bool:
    """Execute a CopyAction-only CF_HDROP drag with HiDPI badge for OUTPUT items."""
    mime = build_file_drag_mime(items)
    if mime is None:
        return False

    drag = QDrag(source_widget)
    drag.setMimeData(mime)

    dpr = max(1.0, float(source_widget.devicePixelRatioF()))
    badge_w, badge_h = 166, 32
    pm = QPixmap(int(badge_w * dpr), int(badge_h * dpr))
    pm.setDevicePixelRatio(dpr)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setBrush(QColor("#161816"))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(0, 0, badge_w, badge_h, 8, 8)
        painter.setPen(QColor("#FAF9F5"))
        count = len(mime.urls())
        painter.drawText(
            QRect(0, 0, badge_w, badge_h),
            int(Qt.AlignmentFlag.AlignCenter),
            f"拖出 {count} 份已脱敏文件",
        )
    finally:
        painter.end()
    drag.setPixmap(pm)
    drag.exec(Qt.DropAction.CopyAction)
    return True


def copy_output_files_to_clipboard(items: Sequence[QueueItem]) -> int:
    """Copy ONLY RouteTarget.OUTPUT files to the OS clipboard as CF_HDROP (Ctrl+C)."""
    from PySide6.QtWidgets import QApplication

    from pii_redactor.gui.clipboard_bridge import flush_os_clipboard

    mime = build_file_drag_mime(items)
    if mime is None:
        return 0
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        return 0
    count = len(mime.urls())
    app.clipboard().setMimeData(mime)
    flush_os_clipboard()
    return count


def _target_after_review_release(item: QueueItem) -> Path | None:
    """Compute target path in batch root while preserving rel_subdir_safe."""
    if item.output_path is None:
        return None
    src = item.output_path
    parts = list(src.parts)
    rev_idx = -1
    for idx in range(len(parts) - 1, -1, -1):
        if parts[idx] == "_review_needed":
            rev_idx = idx
            break
    if rev_idx < 0:
        return src
    batch_root = Path(*parts[:rev_idx])
    if item.rel_subdir_safe:
        return batch_root.joinpath(*item.rel_subdir_safe, src.name)
    trailing = parts[rev_idx + 1 :]
    return batch_root.joinpath(*trailing)


def _matches_filter(item: QueueItem, filter_mode: str) -> bool:
    if item.is_processing:
        return filter_mode == "all"
    if filter_mode == "ok":
        return item.route_target == RouteTarget.OUTPUT
    if filter_mode == "review":
        return item.route_target == RouteTarget.REVIEW_NEEDED
    if filter_mode == "fail":
        return item.route_target in (RouteTarget.FAILED, RouteTarget.SKIPPED)
    return True


def format_item_stat_summary(item: QueueItem) -> str:
    """Format zero-plaintext numeric summary (pages + redaction count) for a queue row."""
    if item.is_processing or item.route_target in (RouteTarget.FAILED, RouteTarget.SKIPPED):
        return ""
    parts: list[str] = []
    if item.page_count > 0:
        parts.append(f"{item.page_count} 页")
    if item.redaction_count > 0:
        parts.append(f"涂黑 {item.redaction_count} 处")
    elif item.page_count > 0:
        parts.append("未检出敏感项")
    return " · ".join(parts)


class RedactionQueueModel(QAbstractListModel):
    """Queue model with 200-entry thumbnail LRU cache, filtering, checkboxes, and drag buffer."""

    state_changed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._all_items: list[QueueItem] = []
        self._items: list[QueueItem] = []
        self._filter_mode: str = "all"
        self._thumb_cache: OrderedDict[str, QPixmap] = OrderedDict()
        self._drag_in_progress: bool = False
        self._pending_rows: list[QueueItem] = []

    def rowCount(
        self, parent: QModelIndex | QPersistentModelIndex = _EMPTY_INDEX
    ) -> int:
        if parent.isValid():
            return 0
        return len(self._items)

    def data(
        self,
        index: QModelIndex | QPersistentModelIndex,
        role: int = int(Qt.ItemDataRole.DisplayRole),
    ) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self._items)):
            return None
        item = self._items[index.row()]
        if role == int(Qt.ItemDataRole.DisplayRole):
            return item.output_filename or self._fallback_title(item)
        if role == _ROLE_ITEM:
            return item
        if role == _ROLE_THUMB:
            return self._get_or_decode_thumb(item)
        return None

    def flags(self, index: QModelIndex | QPersistentModelIndex) -> Qt.ItemFlag:
        base = super().flags(index)
        if not index.isValid() or not (0 <= index.row() < len(self._items)):
            return base
        item = self._items[index.row()]
        if (
            not item.is_processing
            and item.route_target == RouteTarget.OUTPUT
            and item.output_path is not None
        ):
            return base | Qt.ItemFlag.ItemIsDragEnabled
        return base & ~Qt.ItemFlag.ItemIsDragEnabled

    @property
    def filter_mode(self) -> str:
        return self._filter_mode

    def set_filter(self, mode: str) -> None:
        normalized = mode if mode in ("all", "ok", "review", "fail") else "all"
        if normalized == self._filter_mode:
            return
        self._filter_mode = normalized
        self._rebuild_visible()

    def _rebuild_visible(self) -> None:
        self.beginResetModel()
        self._items = [it for it in self._all_items if _matches_filter(it, self._filter_mode)]
        self.endResetModel()
        self.state_changed.emit()

    def counts(self) -> dict[str, int]:
        ok = rev = fail = chk = 0
        for it in self._all_items:
            if it.is_processing:
                continue
            if it.route_target == RouteTarget.OUTPUT:
                ok += 1
                if it.checked:
                    chk += 1
            elif it.route_target == RouteTarget.REVIEW_NEEDED:
                rev += 1
            else:
                fail += 1
        return {
            "all": len(self._all_items),
            "ok": ok,
            "review": rev,
            "fail": fail,
            "checked": chk,
        }

    def checked_output_items(self) -> list[QueueItem]:
        return [
            it
            for it in self._all_items
            if not it.is_processing and it.route_target == RouteTarget.OUTPUT and it.checked
        ]

    def toggle_checked(self, row: int) -> None:
        item = self.item_at(row)
        if item is None or item.is_processing or item.route_target != RouteTarget.OUTPUT:
            return
        item.checked = not item.checked
        idx = self.index(row, 0)
        self.dataChanged.emit(idx, idx)
        self.state_changed.emit()

    def set_all_output_checked(self, checked: bool) -> None:
        changed = False
        for it in self._all_items:
            if (
                not it.is_processing
                and it.route_target == RouteTarget.OUTPUT
                and it.checked != checked
            ):
                it.checked = checked
                changed = True
        if changed and self._items:
            self.dataChanged.emit(self.index(0, 0), self.index(len(self._items) - 1, 0))
        self.state_changed.emit()

    def item_at(self, row: int) -> QueueItem | None:
        if 0 <= row < len(self._items):
            return self._items[row]
        return None

    def all_items(self) -> list[QueueItem]:
        return list(self._all_items)

    def find_row_by_task_id(self, task_id: str) -> int:
        for idx, item in enumerate(self._items):
            if item.task_id == task_id:
                return idx
        return -1

    def begin_drag(self) -> None:
        self._drag_in_progress = True

    def end_drag(self) -> None:
        self._drag_in_progress = False
        if not self._pending_rows:
            return
        buffered = list(self._pending_rows)
        self._pending_rows.clear()
        for item in buffered:
            self._insert_top(item)

    def prepend_item(self, item: QueueItem) -> None:
        if self._drag_in_progress:
            self._pending_rows.append(item)
            return
        self._insert_top(item)

    def resolve_item(self, task_id: str, final_item: QueueItem) -> None:
        """Replace an in-flight placeholder row in-place; fall back to prepend if cleared."""
        self._thumb_cache.pop(task_id, None)
        all_idx = -1
        for idx, it in enumerate(self._all_items):
            if it.task_id == task_id:
                all_idx = idx
                break
        if all_idx < 0:
            self.prepend_item(final_item)
            return

        self._all_items[all_idx] = final_item
        vis_idx = self.find_row_by_task_id(task_id)
        matches = _matches_filter(final_item, self._filter_mode)
        if vis_idx >= 0:
            if matches:
                self._items[vis_idx] = final_item
                qidx = self.index(vis_idx, 0)
                self.dataChanged.emit(qidx, qidx)
                self.state_changed.emit()
            else:
                self._rebuild_visible()
        elif matches:
            self._rebuild_visible()
        else:
            self.state_changed.emit()

    def _insert_top(self, item: QueueItem) -> None:
        self._all_items.insert(0, item)
        if _matches_filter(item, self._filter_mode):
            self.beginInsertRows(QModelIndex(), 0, 0)
            self._items.insert(0, item)
            self.endInsertRows()
        self.state_changed.emit()

    def clear_items(self) -> None:
        if not self._all_items and not self._pending_rows:
            return
        self.beginResetModel()
        self._all_items.clear()
        self._items.clear()
        self._pending_rows.clear()
        self._thumb_cache.clear()
        self.endResetModel()
        self.state_changed.emit()

    def promote_reviewed_item(self, row: int) -> tuple[bool, str]:
        """Atomically move a REVIEW_NEEDED file out of _review_needed/ to unlock drag-out."""
        item = self.item_at(row)
        if item is None:
            return False, "队列条目不存在"
        if item.route_target != RouteTarget.REVIEW_NEEDED:
            return False, "该条目无需放行"
        if item.output_path is None or not item.output_path.is_file():
            return False, "复核文件不存在或已被移动"

        dst = _target_after_review_release(item)
        if dst is None:
            return False, "无法计算目标放行路径"

        try:
            final_dst = _move_with_retry(item.output_path, dst)
        except OSError:
            return False, "文件可能正被外部程序占用，请关闭后重试放行"

        item.route_target = RouteTarget.OUTPUT
        item.output_path = final_dst
        item.output_filename = final_dst.name
        item.review_reasons = ()
        if _matches_filter(item, self._filter_mode):
            idx = self.index(row, 0)
            self.dataChanged.emit(idx, idx)
            self.state_changed.emit()
        else:
            self._rebuild_visible()
        return True, final_dst.name

    def _get_or_decode_thumb(self, item: QueueItem) -> QPixmap | None:
        if not item.thumb_png_bytes:
            return None
        cached = self._thumb_cache.get(item.task_id)
        if cached is not None:
            self._thumb_cache.move_to_end(item.task_id)
            return cached
        pm = QPixmap()
        if not pm.loadFromData(item.thumb_png_bytes):
            return None
        self._thumb_cache[item.task_id] = pm
        while len(self._thumb_cache) > THUMB_CACHE_MAX:
            self._thumb_cache.popitem(last=False)
        return pm

    @staticmethod
    def _fallback_title(item: QueueItem) -> str:
        if item.is_processing:
            if item.input_ext_hint.lower() == ".pdf":
                return "正在脱敏 · PDF 文档"
            return "正在脱敏 · 图像"
        if item.route_target == RouteTarget.FAILED:
            code = (
                _ERROR_SHORT_LABELS.get(item.error_code, "处理失败")
                if item.error_code
                else "处理失败"
            )
            return f"失败 · {code}"
        if item.route_target == RouteTarget.SKIPPED:
            code = (
                _SKIP_SHORT_LABELS.get(item.skip_reason, "已跳过")
                if item.skip_reason
                else "已跳过"
            )
            return f"跳过 · {code}"
        return "脱敏产物"


class ThumbnailPreviewPopup(QFrame):
    """Non-activating floating preview card shown when hovering a row's thumbnail."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(
            parent,
            Qt.WindowType.ToolTip
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint,
        )
        self.setObjectName("ThumbPreviewPopup")
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        self._img_label = QLabel(self)
        self._img_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._img_label.setStyleSheet(
            "background-color: #ECEAE2;"
            " border: 1px solid rgba(22, 24, 22, 0.12);"
            " border-radius: 6px;"
        )

        self._caption_label = QLabel(self)
        self._caption_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._caption_label.setStyleSheet("color: #383C38; font-size: 11px; font-weight: 600;")

        layout.addWidget(self._img_label)
        layout.addWidget(self._caption_label)

        self.setStyleSheet(
            "QFrame#ThumbPreviewPopup {"
            " background-color: #FFFFFF;"
            " border: 1px solid rgba(22, 24, 22, 0.22);"
            " border-radius: 10px;"
            "}"
        )
        self._current_task_id: str | None = None

    @property
    def current_task_id(self) -> str | None:
        return self._current_task_id

    def show_preview(
        self,
        *,
        task_id: str,
        pixmap: QPixmap,
        caption: str,
        anchor_global_rect: QRect,
    ) -> None:
        if pixmap.isNull():
            self.hide_preview()
            return
        if self._current_task_id != task_id or not self.isVisible():
            scaled = pixmap.scaled(
                _PREVIEW_MAX_W,
                _PREVIEW_MAX_H,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self._img_label.setPixmap(scaled)
            self._img_label.setFixedSize(scaled.width() + 4, scaled.height() + 4)
            fm = QFontMetrics(self._caption_label.font())
            elided = fm.elidedText(
                caption, Qt.TextElideMode.ElideMiddle, max(120, scaled.width())
            )
            self._caption_label.setText(elided)
            self.adjustSize()
            self._current_task_id = task_id

        # Position cleanly beside thumbnail without overflowing screen bounds
        popup_w = self.width()
        popup_h = self.height()
        x = anchor_global_rect.right() + 12
        y = anchor_global_rect.top() - 12

        screen = QGuiApplication.screenAt(anchor_global_rect.center())
        if screen is None:
            screen = QGuiApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            if x + popup_w > avail.right() - 8:
                x = max(avail.left() + 8, anchor_global_rect.left() - popup_w - 12)
            if y + popup_h > avail.bottom() - 8:
                y = avail.bottom() - popup_h - 8
            if y < avail.top() + 8:
                y = avail.top() + 8

        self.move(x, y)
        if not self.isVisible():
            self.show()

    def hide_preview(self) -> None:
        self._current_task_id = None
        if self.isVisible():
            self.hide()


class QueueItemDelegate(QStyledItemDelegate):
    """Custom delegate with checkbox, grip, thumbnail hit-rect, stats, and inline buttons."""

    open_requested = Signal(int)
    release_requested = Signal(int)
    open_source_requested = Signal(int)
    check_toggled = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._pressed_action: tuple[int, str] | None = None

    def sizeHint(
        self, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex
    ) -> QSize:
        _ = (option, index)
        return QSize(380, _ROW_HEIGHT)

    @staticmethod
    def checkbox_rect(option_rect: QRect) -> QRect:
        """Hit rectangle for the left selection checkbox."""
        rect = option_rect.adjusted(4, 3, -4, -3)
        cy = rect.top() + (rect.height() - 16) // 2
        return QRect(rect.left() + 8, cy, 16, 16)

    @staticmethod
    def thumb_rect(option_rect: QRect) -> QRect:
        """Visual & hover hit rectangle for the post-redaction thumbnail."""
        rect = option_rect.adjusted(4, 3, -4, -3)
        ty = rect.top() + (rect.height() - _THUMB_H) // 2
        return QRect(rect.left() + 40, ty, _THUMB_W, _THUMB_H)

    @staticmethod
    def button_rects(option_rect: QRect, item: QueueItem) -> dict[str, QRect]:
        """Compute deterministic inline button hit rectangles for a row."""
        rects: dict[str, QRect] = {}
        if item.is_processing:
            return rects
        btn_h = 24
        y = option_rect.bottom() - btn_h - 9
        if item.route_target == RouteTarget.REVIEW_NEEDED:
            release_w = 72
            open_w = 56
            release_x = option_rect.right() - release_w - 10
            open_x = release_x - open_w - 5
            rects["open"] = QRect(open_x, y, open_w, btn_h)
            rects["release"] = QRect(release_x, y, release_w, btn_h)
            if item.source_path is not None:
                src_w = 50
                src_x = open_x - src_w - 5
                rects["source"] = QRect(src_x, y, src_w, btn_h)
        elif item.route_target == RouteTarget.OUTPUT:
            open_w = 50
            open_x = option_rect.right() - open_w - 10
            rects["open"] = QRect(open_x, y, open_w, btn_h)
        elif item.source_path is not None:
            src_w = 54
            src_x = option_rect.right() - src_w - 10
            rects["source"] = QRect(src_x, y, src_w, btn_h)
        return rects

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> None:
        item = index.data(_ROLE_ITEM)
        if not isinstance(item, QueueItem):
            return
        thumb = index.data(_ROLE_THUMB)

        opt: Any = option
        opt_rect: QRect = opt.rect
        opt_font: QFont = opt.font
        opt_state: Any = opt.state

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = opt_rect.adjusted(4, 3, -4, -3)

        is_selected = bool(opt_state & QStyle.StateFlag.State_Selected)
        is_checked = item.checked and item.route_target == RouteTarget.OUTPUT
        bg = QColor("#FAF8F4") if (is_selected or is_checked) else QColor("#FFFFFF")
        border = QColor("#C5BFB3") if (is_selected or is_checked) else QColor(22, 24, 22, 22)
        painter.setBrush(bg)
        painter.setPen(QPen(border, 1.0))
        painter.drawRoundedRect(rect, 9.0, 9.0)

        # 1. Left checkbox (active for OUTPUT, muted for non-OUTPUT)
        chk_rect = self.checkbox_rect(opt_rect)
        if item.route_target == RouteTarget.OUTPUT:
            if item.checked:
                painter.setBrush(QColor("#161816"))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.drawRoundedRect(chk_rect, 4.0, 4.0)
                chk_pen = QPen(QColor("#FAF9F5"), 1.8)
                chk_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                chk_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
                painter.setPen(chk_pen)
                painter.drawLine(
                    chk_rect.left() + 4,
                    chk_rect.top() + 8,
                    chk_rect.left() + 7,
                    chk_rect.top() + 11,
                )
                painter.drawLine(
                    chk_rect.left() + 7,
                    chk_rect.top() + 11,
                    chk_rect.left() + 12,
                    chk_rect.top() + 5,
                )
            else:
                painter.setBrush(QColor("#FFFFFF"))
                painter.setPen(QPen(QColor(22, 24, 22, 75), 1.2))
                painter.drawRoundedRect(chk_rect, 4.0, 4.0)
        else:
            painter.setBrush(QColor("#F0EFEA"))
            painter.setPen(QPen(QColor(22, 24, 22, 28), 1.0))
            painter.drawRoundedRect(chk_rect, 4.0, 4.0)

        # 2. 6-dot drag grip
        grip_x = rect.left() + 29
        grip_cy = rect.top() + rect.height() // 2
        grip_color = (
            QColor("#929892")
            if item.route_target == RouteTarget.OUTPUT
            else QColor(146, 152, 146, 65)
        )
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(grip_color)
        for dx in (0, 4):
            for dy in (-5, 0, 5):
                painter.drawEllipse(QPoint(grip_x + dx, grip_cy + dy), 1, 1)

        # 3. Thumbnail box
        t_rect = self.thumb_rect(opt_rect)
        painter.setBrush(QColor("#ECEAE2"))
        painter.setPen(QPen(QColor(22, 24, 22, 28), 1.0))
        painter.drawRoundedRect(t_rect, 5.0, 5.0)
        if isinstance(thumb, QPixmap) and not thumb.isNull():
            scaled = thumb.scaled(
                t_rect.size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            tx = t_rect.left() + (t_rect.width() - scaled.width()) // 2
            ty = t_rect.top() + (t_rect.height() - scaled.height()) // 2
            painter.drawPixmap(tx, ty, scaled)

        # 4. Title line
        text_left = t_rect.right() + 9
        text_right = rect.right() - 10
        title_font = QFont(opt_font)
        title_font.setPointSize(9)
        title_font.setBold(True)
        painter.setFont(title_font)
        painter.setPen(QColor("#161816"))
        title_text = item.output_filename or RedactionQueueModel._fallback_title(item)
        elided = QFontMetrics(title_font).elidedText(
            title_text, Qt.TextElideMode.ElideMiddle, max(40, text_right - text_left)
        )
        painter.drawText(
            QRect(text_left, rect.top() + 9, max(40, text_right - text_left), 20),
            int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
            elided,
        )

        # 5. Inline buttons (compute first so pill + stats never overlap buttons)
        btn_rects = self.button_rects(opt_rect, item)
        buttons_left = min((r.left() for r in btn_rects.values()), default=text_right)

        # 6. Status pill
        pill_text, pill_bg, pill_fg = self._pill_style(item)
        pill_font = QFont(opt_font)
        pill_font.setPointSize(8)
        pill_font.setBold(True)
        painter.setFont(pill_font)
        fm = QFontMetrics(pill_font)
        max_pill_w = max(56, min(148, buttons_left - text_left - 6))
        pill_w = min(max_pill_w, fm.horizontalAdvance(pill_text) + 12)
        pill_rect = QRect(text_left, rect.bottom() - 29, pill_w, 20)
        painter.setBrush(QColor(pill_bg))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(pill_rect, 6.0, 6.0)
        painter.setPen(QColor(pill_fg))
        painter.drawText(
            pill_rect,
            int(Qt.AlignmentFlag.AlignCenter),
            fm.elidedText(pill_text, Qt.TextElideMode.ElideRight, max(20, pill_w - 6)),
        )

        # 7. Zero-plaintext numeric stat summary (pages + redaction count)
        stat_text = format_item_stat_summary(item)
        if stat_text:
            stat_left = pill_rect.right() + 6
            stat_avail = buttons_left - stat_left - 6
            if stat_avail > 28:
                stat_font = QFont(opt_font)
                stat_font.setPointSize(8)
                painter.setFont(stat_font)
                painter.setPen(QColor("#6A706A"))
                stat_elided = QFontMetrics(stat_font).elidedText(
                    stat_text, Qt.TextElideMode.ElideRight, stat_avail
                )
                painter.drawText(
                    QRect(stat_left, pill_rect.top(), stat_avail, pill_rect.height()),
                    int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
                    stat_elided,
                )

        # 8. Paint inline buttons
        painter.setFont(pill_font)
        for action, brect in btn_rects.items():
            if action == "release":
                painter.setBrush(QColor("#161816"))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.drawRoundedRect(brect, 6.0, 6.0)
                painter.setPen(QColor("#FAF9F5"))
                painter.drawText(brect, int(Qt.AlignmentFlag.AlignCenter), "已核验放行")
            elif action == "open":
                painter.setBrush(QColor("#FFFFFF"))
                painter.setPen(QPen(QColor(22, 24, 22, 44), 1.0))
                painter.drawRoundedRect(brect, 6.0, 6.0)
                painter.setPen(QColor("#161816"))
                label = "核验" if item.route_target == RouteTarget.REVIEW_NEEDED else "打开"
                painter.drawText(brect, int(Qt.AlignmentFlag.AlignCenter), label)
            elif action == "source":
                painter.setBrush(QColor("#FBF0DC"))
                painter.setPen(QPen(QColor("#ECCB95"), 1.0))
                painter.drawRoundedRect(brect, 6.0, 6.0)
                painter.setPen(QColor("#8C5000"))
                painter.drawText(brect, int(Qt.AlignmentFlag.AlignCenter), "原文件")

        painter.restore()

    def editorEvent(
        self,
        event: QEvent,
        model: Any,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> bool:
        item = index.data(_ROLE_ITEM)
        if not isinstance(item, QueueItem):
            return False
        if not isinstance(event, QMouseEvent):
            return False

        opt: Any = option
        pos: QPoint = event.position().toPoint()
        rects = self.button_rects(opt.rect, item)
        chk_rect = self.checkbox_rect(opt.rect).adjusted(-3, -3, 3, 3)

        if event.type() == QEvent.Type.MouseButtonPress:
            if (
                not item.is_processing
                and item.route_target == RouteTarget.OUTPUT
                and chk_rect.contains(pos)
            ):
                self._pressed_action = (index.row(), "check")
                return True
            for action, brect in rects.items():
                if brect.contains(pos):
                    self._pressed_action = (index.row(), action)
                    return True
            self._pressed_action = None
            return False

        if event.type() == QEvent.Type.MouseButtonRelease:
            pressed = self._pressed_action
            self._pressed_action = None
            if pressed is not None:
                pressed_row, pressed_action = pressed
                if pressed_row == index.row():
                    if pressed_action == "check" and chk_rect.contains(pos):
                        self.check_toggled.emit(index.row())
                        return True
                    target_rect = rects.get(pressed_action)
                    if target_rect is not None and target_rect.contains(pos):
                        if pressed_action == "open":
                            self.open_requested.emit(index.row())
                        elif pressed_action == "release":
                            self.release_requested.emit(index.row())
                        elif pressed_action == "source":
                            self.open_source_requested.emit(index.row())
                        return True
        return False

    @staticmethod
    def _pill_style(item: QueueItem) -> tuple[str, str, str]:
        if item.is_processing:
            return ("处理中…", "#FCECE5", "#D94E18")
        if item.route_target == RouteTarget.OUTPUT:
            return ("可拖出", "#E5F3EC", "#0D633E")
        if item.route_target == RouteTarget.REVIEW_NEEDED:
            if item.review_reasons:
                first = _REVIEW_SHORT_LABELS.get(item.review_reasons[0], "需复核")
                return (f"锁拖 · {first}", "#FBF0DC", "#8C5000")
            return ("复核锁拖", "#FBF0DC", "#8C5000")
        if item.route_target == RouteTarget.FAILED:
            label = (
                _ERROR_SHORT_LABELS.get(item.error_code, "处理异常")
                if item.error_code
                else "处理异常"
            )
            return (f"失败 · {label}", "#FDECEB", "#B42318")
        label = (
            _SKIP_SHORT_LABELS.get(item.skip_reason, "已跳过")
            if item.skip_reason
            else "已跳过"
        )
        return (f"跳过 · {label}", "#ECEAE2", "#6A706A")


class QueueListView(QListView):
    """QListView with CopyAction-only OUTPUT CF_HDROP drag-out, empty hint, keys, and menu."""

    open_requested = Signal(int)
    copy_requested = Signal(int)
    locate_output_requested = Signal(int)
    open_source_requested = Signal(int)
    release_requested = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("QueueListView")
        self.setSelectionMode(QListView.SelectionMode.ExtendedSelection)
        self.setDragEnabled(True)
        self.setAcceptDrops(False)
        self.setDragDropMode(QListView.DragDropMode.DragOnly)
        self.setDefaultDropAction(Qt.DropAction.CopyAction)
        self.setVerticalScrollMode(QListView.ScrollMode.ScrollPerPixel)
        self.setUniformItemSizes(True)
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)
        self._preview_popup = ThumbnailPreviewPopup(self)

    @property
    def preview_popup(self) -> ThumbnailPreviewPopup:
        return self._preview_popup

    def hide_thumbnail_preview(self) -> None:
        self._preview_popup.hide_preview()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        super().mouseMoveEvent(event)
        pos = event.position().toPoint()
        index = self.indexAt(pos)
        if not index.isValid():
            self._preview_popup.hide_preview()
            return
        row_rect = self.visualRect(index)
        t_rect = QueueItemDelegate.thumb_rect(row_rect)
        if not t_rect.contains(pos):
            self._preview_popup.hide_preview()
            return

        item = index.data(_ROLE_ITEM)
        thumb = index.data(_ROLE_THUMB)
        if not isinstance(item, QueueItem) or not isinstance(thumb, QPixmap) or thumb.isNull():
            self._preview_popup.hide_preview()
            return

        title = item.output_filename or RedactionQueueModel._fallback_title(item)
        stat = format_item_stat_summary(item)
        caption = f"{title}  ({stat})" if stat else title
        top_left = self.viewport().mapToGlobal(t_rect.topLeft())
        global_rect = QRect(top_left, t_rect.size())
        self._preview_popup.show_preview(
            task_id=item.task_id,
            pixmap=thumb,
            caption=caption,
            anchor_global_rect=global_rect,
        )

    def leaveEvent(self, event: QEvent) -> None:
        self._preview_popup.hide_preview()
        super().leaveEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:
        self._preview_popup.hide_preview()
        super().wheelEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        model = self.model()
        if not isinstance(model, RedactionQueueModel) or model.rowCount() > 0:
            return
        vp = self.viewport()
        if vp is None:
            return
        painter = QPainter(vp)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            rect = vp.rect().adjusted(20, 16, -20, -16)
            if model.filter_mode == "all":
                lines = [
                    (
                        "拖入文件或文件夹 · Ctrl+Shift+V 剪贴板 · Alt+Shift+A 框选截屏",
                        "#525752",
                        True,
                    ),
                    (
                        "身份证 · 手机 · 银行卡 · 条码 · 人脸 · 聊天头像昵称 默认自动抹除",
                        "#7C827C",
                        False,
                    ),
                    (
                        "右上角「设置 → 加密词库」录入家人姓名与单位，可防陌生版式漏涂",
                        "#8F958F",
                        False,
                    ),
                ]
            else:
                lines = [("当前分类下暂无记录", "#7C827C", False)]

            line_h = 22
            total_h = len(lines) * line_h
            y = rect.top() + max(0, (rect.height() - total_h) // 2)
            for text, color_hex, bold in lines:
                font = QFont(self.font())
                font.setPointSize(8 if not bold else 9)
                font.setBold(bold)
                painter.setFont(font)
                painter.setPen(QColor(color_hex))
                painter.drawText(
                    QRect(rect.left(), y, rect.width(), line_h),
                    int(Qt.AlignmentFlag.AlignCenter),
                    text,
                )
                y += line_h
        finally:
            painter.end()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Space:
            model = self.model()
            idx = self.currentIndex()
            if isinstance(model, RedactionQueueModel) and idx.isValid():
                model.toggle_checked(idx.row())
                event.accept()
                return
        super().keyPressEvent(event)

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:
        self._preview_popup.hide_preview()
        model = self.model()
        if not isinstance(model, RedactionQueueModel):
            return
        idx = self.indexAt(event.pos())
        if not idx.isValid():
            return
        row = idx.row()
        item = model.item_at(row)
        if item is None or item.is_processing:
            return

        menu = QMenu(self)
        added = False
        if item.output_path is not None and item.output_path.is_file():
            act_open = menu.addAction("打开查看")
            act_open.triggered.connect(lambda: self.open_requested.emit(row))
            added = True
            if item.route_target == RouteTarget.OUTPUT:
                act_copy = menu.addAction("复制此文件")
                act_copy.triggered.connect(lambda: self.copy_requested.emit(row))
            act_loc = menu.addAction("定位输出位置")
            act_loc.triggered.connect(lambda: self.locate_output_requested.emit(row))
        if item.source_path is not None and item.source_path.exists():
            act_src = menu.addAction("定位原文件")
            act_src.triggered.connect(lambda: self.open_source_requested.emit(row))
            added = True
        if item.route_target == RouteTarget.REVIEW_NEEDED:
            menu.addSeparator()
            act_rel = menu.addAction("已核验放行")
            act_rel.triggered.connect(lambda: self.release_requested.emit(row))
            added = True
        if added:
            menu.exec(event.globalPos())

    def startDrag(self, supportedActions: Qt.DropAction) -> None:
        _ = supportedActions
        self._preview_popup.hide_preview()
        model = self.model()
        if not isinstance(model, RedactionQueueModel):
            return
        selected_rows = sorted({idx.row() for idx in self.selectedIndexes()})
        items = [it for r in selected_rows if (it := model.item_at(r)) is not None]
        # If the user drags one of the checked OUTPUT items, bundle all checked OUTPUT items
        checked_items = model.checked_output_items()
        if checked_items and any(it.checked for it in items):
            drag_items = checked_items
        else:
            drag_items = items

        model.begin_drag()
        try:
            execute_file_drag(self, drag_items)
        finally:
            model.end_drag()
