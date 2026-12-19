"""Encrypted DPAPI wordlist management panel with permanent UIA masking and Ctrl+C block."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

from PySide6.QtCore import (
    QAbstractListModel,
    QEvent,
    QModelIndex,
    QObject,
    QPersistentModelIndex,
    Qt,
    Signal,
)
from PySide6.QtGui import QHideEvent, QKeyEvent, QKeySequence, QMouseEvent, QShowEvent
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from pii_redactor.core.secret_vault import add_vault_words, load_vault, remove_vault_words
from pii_redactor.detectors.wordlist_detector import load_wordlist
from pii_redactor.gui.icons import build_eye_icon

_BATCH_SPLIT_RE = re.compile(r"[\r\n,，;；、]+")
_EMPTY_INDEX = QModelIndex()


def mask_secret_word(word: str) -> str:
    """Deterministically mask a secret word (1->*, 2->c*, >=3->c + '*'*min(n-2,4) + last)."""
    n = len(word)
    if n == 0:
        return ""
    if n == 1:
        return "*"
    if n == 2:
        return f"{word[0]}*"
    return f"{word[0]}{'*' * min(n - 2, 4)}{word[-1]}"


def split_batch_words(raw_text: str) -> list[str]:
    """Split batch input on delimiters while preserving spaces inside individual words."""
    return [part.strip() for part in _BATCH_SPLIT_RE.split(raw_text) if part.strip()]


class MaskedVaultListModel(QAbstractListModel):
    """List model keyed by opaque row_id; AccessibleTextRole & ToolTipRole ALWAYS return mask."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._all_row_ids: list[int] = []
        self._row_ids: list[int] = []
        self._row_secrets: dict[int, str] = {}
        self._checked_ids: set[int] = set()
        self._next_id: int = 1
        self._masked: bool = True
        self._filter_query: str = ""

    @property
    def masked(self) -> bool:
        return self._masked

    def set_masked(self, masked: bool) -> None:
        if self._masked == masked:
            return
        self._masked = masked
        if self._row_ids:
            top = self.index(0, 0)
            bottom = self.index(len(self._row_ids) - 1, 0)
            self.dataChanged.emit(top, bottom)

    def _rebuild_filtered_rows(self) -> None:
        q = self._filter_query.strip().lower()
        self.beginResetModel()
        if not q:
            self._row_ids = list(self._all_row_ids)
        else:
            self._row_ids = [
                rid
                for rid in self._all_row_ids
                if (secret := self._row_secrets.get(rid, ""))
                and (q in secret.lower() or q in mask_secret_word(secret).lower())
            ]
        self.endResetModel()

    def set_filter_query(self, query: str) -> None:
        """Filter visible rows by plaintext or masked substring while keeping DisplayRole masked."""
        normalized = query.strip()
        if normalized == self._filter_query:
            return
        self._filter_query = normalized
        self._rebuild_filtered_rows()

    def set_words(self, words: list[str]) -> None:
        self.beginResetModel()
        self._all_row_ids.clear()
        self._row_ids.clear()
        self._row_secrets.clear()
        self._checked_ids.clear()
        q = self._filter_query.strip().lower()
        for word in words:
            rid = self._next_id
            self._next_id += 1
            self._all_row_ids.append(rid)
            self._row_secrets[rid] = word
            if not q or q in word.lower() or q in mask_secret_word(word).lower():
                self._row_ids.append(rid)
        self.endResetModel()

    def toggle_row_checked(self, row: int) -> None:
        if not (0 <= row < len(self._row_ids)):
            return
        rid = self._row_ids[row]
        if rid in self._checked_ids:
            self._checked_ids.discard(rid)
        else:
            self._checked_ids.add(rid)
        idx = self.index(row, 0)
        self.dataChanged.emit(idx, idx, [int(Qt.ItemDataRole.CheckStateRole)])

    def checked_words(self) -> list[str]:
        return [
            self._row_secrets[rid]
            for rid in self._all_row_ids
            if rid in self._checked_ids and rid in self._row_secrets
        ]

    def checked_count(self) -> int:
        return len(self._checked_ids)

    def rowCount(
        self, parent: QModelIndex | QPersistentModelIndex = _EMPTY_INDEX
    ) -> int:
        if parent.isValid():
            return 0
        return len(self._row_ids)

    def flags(self, index: QModelIndex | QPersistentModelIndex) -> Qt.ItemFlag:
        base = super().flags(index)
        if not index.isValid():
            return base
        return base | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled

    def data(
        self,
        index: QModelIndex | QPersistentModelIndex,
        role: int = int(Qt.ItemDataRole.DisplayRole),
    ) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self._row_ids)):
            return None
        rid = self._row_ids[index.row()]
        secret = self._row_secrets.get(rid, "")
        masked_text = mask_secret_word(secret)

        if role == int(Qt.ItemDataRole.DisplayRole):
            return masked_text if self._masked else secret
        if role in (
            int(Qt.ItemDataRole.AccessibleTextRole),
            int(Qt.ItemDataRole.ToolTipRole),
        ):
            # Permanently masked even when eye toggle temporarily reveals DisplayRole
            return masked_text
        if role == int(Qt.ItemDataRole.CheckStateRole):
            return Qt.CheckState.Checked if rid in self._checked_ids else Qt.CheckState.Unchecked
        if role == int(Qt.ItemDataRole.UserRole):
            return rid
        return None

    def setData(
        self,
        index: QModelIndex | QPersistentModelIndex,
        value: Any,
        role: int = int(Qt.ItemDataRole.EditRole),
    ) -> bool:
        if (
            not index.isValid()
            or not (0 <= index.row() < len(self._row_ids))
            or role != int(Qt.ItemDataRole.CheckStateRole)
        ):
            return False
        rid = self._row_ids[index.row()]
        is_checked = value == Qt.CheckState.Checked or value == Qt.CheckState.Checked.value
        if is_checked:
            self._checked_ids.add(rid)
        else:
            self._checked_ids.discard(rid)
        self.dataChanged.emit(index, index, [role])
        return True


class _ProtectedVaultListView(QListView):
    """QListView that blocks Ctrl+C and supports full-row click/Space check and Delete key."""

    delete_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("VaultListView")
        self.setEditTriggers(QListView.EditTrigger.NoEditTriggers)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        super().mouseReleaseEvent(event)
        if event.button() != Qt.MouseButton.LeftButton:
            return
        pos = event.position().toPoint()
        idx = self.indexAt(pos)
        if not idx.isValid():
            return
        rect = self.visualRect(idx)
        # Qt already toggles the built-in checkbox indicator on the left ~26px
        if pos.x() >= rect.left() + 26:
            model = self.model()
            if isinstance(model, MaskedVaultListModel):
                model.toggle_row_checked(idx.row())

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.matches(QKeySequence.StandardKey.Copy) or (
            event.key() == Qt.Key.Key_C
            and bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
        ):
            event.accept()
            return
        if event.key() == Qt.Key.Key_Space:
            idx = self.currentIndex()
            model = self.model()
            if idx.isValid() and isinstance(model, MaskedVaultListModel):
                model.toggle_row_checked(idx.row())
                event.accept()
                return
        if event.key() == Qt.Key.Key_Delete:
            self.delete_requested.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class VaultPanel(QWidget):
    """Encrypted DPAPI wordlist management tab (`敏感词` & `白名单`)."""

    vault_changed = Signal()

    def __init__(
        self,
        *,
        vault_path: Path,
        config_dir: Path,
        autoload: bool = True,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._vault_path = vault_path
        self._config_dir = config_dir
        self._target: Literal["custom", "allowlist"] = "custom"
        self._busy: bool = False
        self._active_unlocked: bool = autoload

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        # Top bar: segmented target switcher + compact action buttons on one aligned row
        self._top_row = QHBoxLayout()
        self._top_row.setSpacing(6)
        self._btn_custom = QPushButton("敏感词")
        self._btn_custom.setObjectName("SegBtn")
        self._btn_allow = QPushButton("白名单")
        self._btn_allow.setObjectName("SegBtn")
        self._btn_eye = QPushButton("显示")
        self._btn_eye.setObjectName("CompactBtn")
        self._btn_eye.setIcon(build_eye_icon(masked=True, size_px=15))
        self._btn_custom.clicked.connect(lambda: self._switch_target("custom"))
        self._btn_allow.clicked.connect(lambda: self._switch_target("allowlist"))
        self._btn_eye.clicked.connect(self._toggle_mask)
        self._top_row.addWidget(self._btn_custom)
        self._top_row.addWidget(self._btn_allow)
        self._top_row.addStretch(1)
        self._top_row.addWidget(self._btn_eye)
        layout.addLayout(self._top_row)

        # Batch input + add button
        self._batch_input = QPlainTextEdit()
        self._batch_input.setObjectName("VaultBatchInput")
        self._batch_input.setPlaceholderText(
            "批量粘贴词条（逗号 / 分号 / 顿号 / 换行分隔，保留词内空格）"
        )
        self._batch_input.setFixedHeight(68)
        self._batch_input.installEventFilter(self)
        layout.addWidget(self._batch_input)

        action_row = QHBoxLayout()
        action_row.setSpacing(8)
        self._btn_add = QPushButton("加密录入")
        self._btn_add.setObjectName("PrimaryBtn")
        self._btn_add.clicked.connect(self._on_add_clicked)
        self._btn_delete = QPushButton("删除所选")
        self._btn_delete.setObjectName("DangerBtn")
        self._btn_delete.clicked.connect(self._on_delete_clicked)
        self._status_label = QLabel("")
        self._status_label.setObjectName("FooterStatus")
        action_row.addWidget(self._btn_add)
        action_row.addWidget(self._btn_delete)
        action_row.addStretch(1)
        action_row.addWidget(self._status_label)
        layout.addLayout(action_row)

        # Legacy txt read-only notice (hidden unless non-empty txt exists)
        self._legacy_label = QLabel("")
        self._legacy_label.setObjectName("FooterStatus")
        self._legacy_label.setVisible(False)
        layout.addWidget(self._legacy_label)

        # Search filter box (keeps DisplayRole masked while filtering)
        self._search_input = QLineEdit()
        self._search_input.setPlaceholderText("搜索过滤词条（保持掩码显示，点击整行即可勾选）")
        self._search_input.setClearButtonEnabled(True)
        self._search_input.setFixedHeight(30)
        layout.addWidget(self._search_input)

        # Masked list view
        self.model = MaskedVaultListModel(self)
        self.list_view = _ProtectedVaultListView(self)
        self.list_view.setModel(self.model)
        self.list_view.delete_requested.connect(self._on_delete_clicked)
        self._search_input.textChanged.connect(self.model.set_filter_query)
        layout.addWidget(self.list_view, 1)

        self._update_tab_styles()
        if autoload:
            self.refresh_from_disk()

    @property
    def current_target(self) -> Literal["custom", "allowlist"]:
        return self._target

    def set_busy(self, busy: bool) -> None:
        self._busy = busy
        self._btn_add.setEnabled(not busy)
        self._btn_delete.setEnabled(not busy)
        if busy:
            self._status_label.setText("批处理进行中，暂缓写入")

    def add_toolbar_widget(self, widget: QWidget) -> None:
        """Append a compact tool button to the single top toolbar row."""
        self._top_row.addWidget(widget)

    def set_unlocked_active(self, unlocked: bool) -> None:
        """Mark whether the vault panel is authorized to load/display secrets from disk."""
        self._active_unlocked = bool(unlocked)

    def purge_secrets(self) -> None:
        """Immediately erase all plaintext words and undo history from RAM."""
        self._active_unlocked = False
        self.remask()
        self._search_input.clear()
        self.model.set_filter_query("")
        self.model.set_words([])
        self._batch_input.clear()
        self._batch_input.setUndoRedoEnabled(False)
        self._batch_input.setUndoRedoEnabled(True)
        self._btn_custom.setText("敏感词")
        self._btn_allow.setText("白名单")
        self._status_label.setText("")

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self._batch_input and event.type() == QEvent.Type.KeyPress:
            if isinstance(event, QKeyEvent) and (
                event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
                and bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
            ):
                self._on_add_clicked()
                return True
        return super().eventFilter(watched, event)

    def remask(self) -> None:
        """Immediately restore masked display mode."""
        self.model.set_masked(True)
        self._btn_eye.setIcon(build_eye_icon(masked=True))
        self._btn_eye.setText("显示")

    def _toggle_mask(self) -> None:
        next_masked = not self.model.masked
        self.model.set_masked(next_masked)
        self._btn_eye.setIcon(build_eye_icon(masked=next_masked))
        self._btn_eye.setText("显示" if next_masked else "隐藏")

    def _switch_target(self, target: Literal["custom", "allowlist"]) -> None:
        if self._target == target:
            return
        self._target = target
        self.remask()
        self._update_tab_styles()
        if self._active_unlocked:
            self.refresh_from_disk()

    def _update_tab_styles(self) -> None:
        self._btn_custom.setProperty("active", self._target == "custom")
        self._btn_allow.setProperty("active", self._target == "allowlist")
        for btn in (self._btn_custom, self._btn_allow):
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    def refresh_from_disk(self) -> None:
        """Reload DPAPI vault from disk so changes from `cli words` stay synchronized."""
        try:
            custom_words, allowlist = load_vault(self._vault_path)
        except OSError:
            self._status_label.setText("词库读取失败，请重试")
            return
        self._btn_custom.setText(f"敏感词 ({len(custom_words)})")
        self._btn_allow.setText(f"白名单 ({len(allowlist)})")
        words = custom_words if self._target == "custom" else allowlist
        self.model.set_words(words)
        self._status_label.setText(f"共 {len(words)} 条")
        self._refresh_legacy_txt_notice()

    def _refresh_legacy_txt_notice(self) -> None:
        txt_custom, _ = load_wordlist(self._config_dir / "custom_words.txt", min_len=2)
        txt_allow, _ = load_wordlist(self._config_dir / "allowlist.txt", min_len=1)
        if txt_custom or txt_allow:
            self._legacy_label.setText(
                "工作区旧版 config/*.txt 只读合并中"
                f"（敏感词 {len(txt_custom)} / 白名单 {len(txt_allow)}）"
            )
            self._legacy_label.setVisible(True)
        else:
            self._legacy_label.setVisible(False)

    def _on_add_clicked(self) -> None:
        if self._busy:
            return
        raw = self._batch_input.toPlainText()
        tokens = split_batch_words(raw)
        if not tokens:
            self._status_label.setText("请输入词条")
            return

        min_len = 2 if self._target == "custom" else 1
        valid_unique = {t for t in tokens if len(t) >= min_len}
        try:
            added, skipped_short = add_vault_words(self._vault_path, tokens, target=self._target)
        except OSError:
            self._status_label.setText("写入失败，请重试")
            return

        duplicate_count = max(0, len(valid_unique) - added)
        # Clear input and flush undo stack so plaintext cannot be restored via Ctrl+Z
        self._batch_input.clear()
        self._batch_input.setUndoRedoEnabled(False)
        self._batch_input.setUndoRedoEnabled(True)

        self.refresh_from_disk()
        self._status_label.setText(
            f"新增 {added} / 重复 {duplicate_count} / 过短 {skipped_short}"
        )
        if added > 0:
            self.vault_changed.emit()

    def _on_delete_clicked(self) -> None:
        if self._busy:
            return
        words_to_remove = self.model.checked_words()
        if not words_to_remove:
            self._status_label.setText("请先勾选要删除的词条")
            return
        try:
            removed = remove_vault_words(
                self._vault_path, words_to_remove, target=self._target
            )
        except OSError:
            self._status_label.setText("删除失败，请重试")
            return

        self.refresh_from_disk()
        self._status_label.setText(f"已删除 {removed} 条")
        if removed > 0:
            self.vault_changed.emit()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if self._active_unlocked:
            self.refresh_from_disk()

    def hideEvent(self, event: QHideEvent) -> None:
        self.remask()
        super().hideEvent(event)

    def changeEvent(self, event: QEvent) -> None:
        if event.type() == QEvent.Type.WindowDeactivate:
            self.remask()
        super().changeEvent(event)
