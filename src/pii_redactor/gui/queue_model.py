"""Virtualized redaction queue model, QML Pixmap thumb provider, and OUTPUT-only CF_HDROP."""

from __future__ import annotations

import os
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PySide6.QtCore import (
    QAbstractListModel,
    QByteArray,
    QMimeData,
    QModelIndex,
    QObject,
    QPersistentModelIndex,
    QRect,
    QSize,
    Qt,
    QUrl,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QDrag,
    QGuiApplication,
    QPainter,
    QPixmap,
    QWindow,
)
from PySide6.QtQuick import QQuickImageProvider

from pii_redactor.router import _move_with_retry
from pii_redactor.types import EntryMode, ErrorCode, ReviewReason, RouteTarget, SkipReason

THUMB_CACHE_MAX = 200
INTERNAL_DRAG_MIME = "application/x-pii-redactor-internal-drag"

_ROLE_ITEM = int(Qt.ItemDataRole.UserRole) + 1
_ROLE_THUMB = int(Qt.ItemDataRole.UserRole) + 2
ROLE_TASK_ID = int(Qt.ItemDataRole.UserRole) + 10
ROLE_OUTPUT_FILENAME = int(Qt.ItemDataRole.UserRole) + 11
ROLE_ROUTE_TARGET = int(Qt.ItemDataRole.UserRole) + 12
ROLE_IS_OUTPUT = int(Qt.ItemDataRole.UserRole) + 13
ROLE_IS_PROCESSING = int(Qt.ItemDataRole.UserRole) + 14
ROLE_CHECKED = int(Qt.ItemDataRole.UserRole) + 15
ROLE_REVIEW_LABEL = int(Qt.ItemDataRole.UserRole) + 16
ROLE_ERROR_LABEL = int(Qt.ItemDataRole.UserRole) + 17
ROLE_SKIP_LABEL = int(Qt.ItemDataRole.UserRole) + 18
ROLE_PAGE_COUNT = int(Qt.ItemDataRole.UserRole) + 19
ROLE_REDACTION_COUNT = int(Qt.ItemDataRole.UserRole) + 20
ROLE_HAS_THUMB = int(Qt.ItemDataRole.UserRole) + 21
ROLE_SOURCE_PATH = int(Qt.ItemDataRole.UserRole) + 22
ROLE_HAS_SOURCE = int(Qt.ItemDataRole.UserRole) + 23
ROLE_STAT_SUMMARY = int(Qt.ItemDataRole.UserRole) + 24
ROLE_THUMB_REV = int(Qt.ItemDataRole.UserRole) + 25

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
    mime.setData(INTERNAL_DRAG_MIME, str(os.getpid()).encode("ascii"))
    return mime


def execute_file_drag(
    drag_source: QObject,
    items: Sequence[QueueItem],
    *,
    dpr: float | None = None,
) -> bool:
    """Execute a CopyAction-only CF_HDROP drag with HiDPI badge for OUTPUT items."""
    mime = build_file_drag_mime(items)
    if mime is None:
        return False

    drag = QDrag(drag_source)
    drag.setMimeData(mime)

    if dpr is None:
        if isinstance(drag_source, QWindow):
            eff_dpr = max(1.0, float(drag_source.devicePixelRatio()))
        elif hasattr(drag_source, "devicePixelRatioF"):
            eff_dpr = max(1.0, float(drag_source.devicePixelRatioF()))
        else:
            screen = QGuiApplication.primaryScreen()
            eff_dpr = max(1.0, float(screen.devicePixelRatio())) if screen is not None else 1.0
    else:
        eff_dpr = max(1.0, float(dpr))

    badge_w, badge_h = 166, 32
    pm = QPixmap(int(badge_w * eff_dpr), int(badge_h * eff_dpr))
    pm.setDevicePixelRatio(eff_dpr)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setBrush(QColor("#0F172A"))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(0, 0, badge_w, badge_h, 10, 10)
        painter.setPen(QColor("#F8FAFC"))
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

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._all_items: list[QueueItem] = []
        self._items: list[QueueItem] = []
        self._filter_mode: str = "all"
        self._thumb_cache: OrderedDict[str, QPixmap] = OrderedDict()
        self._thumb_revs: dict[str, int] = {}
        self._drag_in_progress: bool = False
        self._pending_rows: list[QueueItem] = []

    def roleNames(self) -> dict[int, QByteArray]:
        return {
            int(Qt.ItemDataRole.DisplayRole): QByteArray(b"display"),
            ROLE_TASK_ID: QByteArray(b"taskId"),
            ROLE_OUTPUT_FILENAME: QByteArray(b"outputFilename"),
            ROLE_ROUTE_TARGET: QByteArray(b"routeTarget"),
            ROLE_IS_OUTPUT: QByteArray(b"isOutput"),
            ROLE_IS_PROCESSING: QByteArray(b"isProcessing"),
            ROLE_CHECKED: QByteArray(b"checked"),
            ROLE_REVIEW_LABEL: QByteArray(b"reviewLabel"),
            ROLE_ERROR_LABEL: QByteArray(b"errorLabel"),
            ROLE_SKIP_LABEL: QByteArray(b"skipLabel"),
            ROLE_PAGE_COUNT: QByteArray(b"pageCount"),
            ROLE_REDACTION_COUNT: QByteArray(b"redactionCount"),
            ROLE_HAS_THUMB: QByteArray(b"hasThumb"),
            ROLE_SOURCE_PATH: QByteArray(b"sourcePath"),
            ROLE_HAS_SOURCE: QByteArray(b"hasSource"),
            ROLE_STAT_SUMMARY: QByteArray(b"statSummary"),
            ROLE_THUMB_REV: QByteArray(b"thumbRev"),
        }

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
        if role == ROLE_TASK_ID:
            return item.task_id
        if role == ROLE_OUTPUT_FILENAME:
            return item.output_filename or self._fallback_title(item)
        if role == ROLE_ROUTE_TARGET:
            return item.route_target.value
        if role == ROLE_IS_OUTPUT:
            return (
                not item.is_processing
                and item.route_target == RouteTarget.OUTPUT
                and item.output_path is not None
            )
        if role == ROLE_IS_PROCESSING:
            return item.is_processing
        if role == ROLE_CHECKED:
            return item.checked
        if role == ROLE_REVIEW_LABEL:
            if not item.review_reasons:
                return ""
            return " / ".join(_REVIEW_SHORT_LABELS.get(r, r.value) for r in item.review_reasons)
        if role == ROLE_ERROR_LABEL:
            if item.error_code is None:
                return ""
            return _ERROR_SHORT_LABELS.get(item.error_code, item.error_code.value)
        if role == ROLE_SKIP_LABEL:
            if item.skip_reason is None:
                return ""
            return _SKIP_SHORT_LABELS.get(item.skip_reason, item.skip_reason.value)
        if role == ROLE_PAGE_COUNT:
            return item.page_count
        if role == ROLE_REDACTION_COUNT:
            return item.redaction_count
        if role == ROLE_HAS_THUMB:
            return item.thumb_png_bytes is not None
        if role == ROLE_SOURCE_PATH:
            return str(item.source_path) if item.source_path is not None else ""
        if role == ROLE_HAS_SOURCE:
            return item.source_path is not None
        if role == ROLE_STAT_SUMMARY:
            return format_item_stat_summary(item)
        if role == ROLE_THUMB_REV:
            return self._thumb_revs.get(item.task_id, 0)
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

    def items_by_task_ids(self, task_ids: Sequence[str]) -> list[QueueItem]:
        wanted = set(task_ids)
        return [it for it in self._all_items if it.task_id in wanted]

    def toggle_checked(self, row: int) -> None:
        item = self.item_at(row)
        if item is None or item.is_processing or item.route_target != RouteTarget.OUTPUT:
            return
        item.checked = not item.checked
        idx = self.index(row, 0)
        self.dataChanged.emit(idx, idx, [ROLE_CHECKED])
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
            self.dataChanged.emit(
                self.index(0, 0),
                self.index(len(self._items) - 1, 0),
                [ROLE_CHECKED],
            )
        self.state_changed.emit()

    def item_at(self, row: int) -> QueueItem | None:
        if 0 <= row < len(self._items):
            return self._items[row]
        return None

    def item_by_task_id(self, task_id: str) -> QueueItem | None:
        for it in self._all_items:
            if it.task_id == task_id:
                return it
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
        self._thumb_revs[task_id] = self._thumb_revs.get(task_id, 0) + 1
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
        self._thumb_revs.clear()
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
        item.checked = True
        idx = self.index(row, 0)
        if _matches_filter(item, self._filter_mode):
            self.dataChanged.emit(idx, idx)
            self.state_changed.emit()
        else:
            self._rebuild_visible()
        return True, final_dst.name

    def get_thumb_pixmap(self, task_id: str) -> QPixmap:
        """Main-thread zero-lock thumbnail lookup for QueueThumbImageProvider."""
        cached = self._thumb_cache.get(task_id)
        if cached is not None:
            self._thumb_cache.move_to_end(task_id)
            return cached
        item = self.item_by_task_id(task_id)
        if item is not None:
            decoded = self._get_or_decode_thumb(item)
            if decoded is not None and not decoded.isNull():
                return decoded
        placeholder = QPixmap(1, 1)
        placeholder.fill(Qt.GlobalColor.transparent)
        return placeholder

    def _get_or_decode_thumb(self, item: QueueItem) -> QPixmap | None:
        if item.thumb_png_bytes is None:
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
            ext = item.input_ext_hint.upper().lstrip(".")
            return f"正在脱敏 {ext} 文件…" if ext else "正在脱敏…"
        if item.entry_mode == EntryMode.CLIPBOARD:
            if item.skip_reason is not None:
                return _SKIP_SHORT_LABELS.get(item.skip_reason, "剪贴板未处理")
            return "剪贴板图片已脱敏"
        if item.route_target == RouteTarget.FAILED:
            code = (
                _ERROR_SHORT_LABELS.get(item.error_code, "处理异常")
                if item.error_code
                else "处理异常"
            )
            return f"已隔离 · {code}"
        if item.route_target == RouteTarget.SKIPPED:
            reason = (
                _SKIP_SHORT_LABELS.get(item.skip_reason, "已跳过")
                if item.skip_reason
                else "已跳过"
            )
            return f"已跳过 · {reason}"
        return "已脱敏文件"


class QueueThumbImageProvider(QQuickImageProvider):
    """Main-thread zero-lock Pixmap provider for image://queue-thumb/<task_id>?v=<rev>."""

    def __init__(self, model: RedactionQueueModel) -> None:
        super().__init__(QQuickImageProvider.ImageType.Pixmap)
        self._model = model

    def requestPixmap(
        self,
        id: str,
        size: QSize,
        requestedSize: QSize,
    ) -> QPixmap:
        task_id = id.split("?", 1)[0].strip()
        pm = self._model.get_thumb_pixmap(task_id)
        if requestedSize.width() > 0 and requestedSize.height() > 0 and pm.width() > 1:
            pm = pm.scaled(
                requestedSize,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        if size is not None:
            size.setWidth(pm.width())
            size.setHeight(pm.height())
        return pm
