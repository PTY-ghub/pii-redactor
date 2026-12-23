"""Encrypted DPAPI wordlist list model with permanent UIA masking and QML roleNames."""

from __future__ import annotations

import re
from typing import Any

from PySide6.QtCore import (
    QAbstractListModel,
    QByteArray,
    QModelIndex,
    QObject,
    QPersistentModelIndex,
    Qt,
)

_BATCH_SPLIT_RE = re.compile(r"[\r\n,，;；、]+")
_EMPTY_INDEX = QModelIndex()

ROLE_ROW_ID = int(Qt.ItemDataRole.UserRole) + 1
ROLE_DISPLAY_TEXT = int(Qt.ItemDataRole.UserRole) + 2
ROLE_MASKED_TEXT = int(Qt.ItemDataRole.UserRole) + 3
ROLE_IS_CHECKED = int(Qt.ItemDataRole.UserRole) + 4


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

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._all_row_ids: list[int] = []
        self._row_ids: list[int] = []
        self._row_secrets: dict[int, str] = {}
        self._checked_ids: set[int] = set()
        self._next_id: int = 1
        self._masked: bool = True
        self._filter_query: str = ""

    def roleNames(self) -> dict[int, QByteArray]:
        return {
            int(Qt.ItemDataRole.DisplayRole): QByteArray(b"display"),
            ROLE_ROW_ID: QByteArray(b"rowId"),
            ROLE_DISPLAY_TEXT: QByteArray(b"displayText"),
            ROLE_MASKED_TEXT: QByteArray(b"maskedText"),
            ROLE_IS_CHECKED: QByteArray(b"isChecked"),
        }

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
            self.dataChanged.emit(
                top,
                bottom,
                [int(Qt.ItemDataRole.DisplayRole), ROLE_DISPLAY_TEXT],
            )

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
        self.dataChanged.emit(
            idx,
            idx,
            [int(Qt.ItemDataRole.CheckStateRole), ROLE_IS_CHECKED],
        )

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

        if role in (int(Qt.ItemDataRole.DisplayRole), ROLE_DISPLAY_TEXT):
            return masked_text if self._masked else secret
        if role in (
            int(Qt.ItemDataRole.AccessibleTextRole),
            int(Qt.ItemDataRole.ToolTipRole),
            ROLE_MASKED_TEXT,
        ):
            # Permanently masked even when eye toggle temporarily reveals DisplayRole
            return masked_text
        if role == int(Qt.ItemDataRole.CheckStateRole):
            return Qt.CheckState.Checked if rid in self._checked_ids else Qt.CheckState.Unchecked
        if role == ROLE_IS_CHECKED:
            return rid in self._checked_ids
        if role in (int(Qt.ItemDataRole.UserRole), ROLE_ROW_ID):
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
            or role not in (int(Qt.ItemDataRole.CheckStateRole), ROLE_IS_CHECKED)
        ):
            return False
        rid = self._row_ids[index.row()]
        if role == ROLE_IS_CHECKED:
            is_checked = bool(value)
        else:
            is_checked = value == Qt.CheckState.Checked or value == Qt.CheckState.Checked.value
        if is_checked:
            self._checked_ids.add(rid)
        else:
            self._checked_ids.discard(rid)
        self.dataChanged.emit(
            index,
            index,
            [int(Qt.ItemDataRole.CheckStateRole), ROLE_IS_CHECKED],
        )
        return True
