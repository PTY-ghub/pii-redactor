"""Settings and scrypt password-locked DPAPI vault bridge for SettingsDialog.qml."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, cast

from PySide6.QtCore import Property, QObject, Qt, Signal, Slot
from PySide6.QtWidgets import QFileDialog

from pii_redactor.core.secret_vault import (
    add_vault_words,
    default_vault_path,
    has_vault_password,
    load_vault,
    remove_vault_words,
    reset_vault_and_password,
    set_vault_password,
    verify_vault_password,
)
from pii_redactor.detectors.wordlist_detector import load_wordlist
from pii_redactor.gui.app import is_autostart_enabled, set_autostart_enabled
from pii_redactor.gui.bridge.workbench_controller import WorkbenchController
from pii_redactor.gui.vault_panel import MaskedVaultListModel, split_batch_words
from pii_redactor.user_settings import validate_output_dir

_QtProp: Any = Property
_QtSlot: Any = Slot


class SettingsVaultBridge(QObject):
    """Bridge for SettingsDialog.qml; does NOT mirror glassOpacity (bound to workbench)."""

    settingsChanged = Signal()
    vaultStateChanged = Signal()

    def __init__(
        self,
        workbench: WorkbenchController,
        *,
        vault_path: Path | None = None,
        gc_callback: Callable[[], None] | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._wb = workbench
        self._vault_path = vault_path or default_vault_path()
        self._gc_callback = gc_callback

        self._vault_unlocked = False
        self._vault_list_kind: Literal["custom", "allowlist"] = "custom"
        self._vault_error_text = ""
        self._vault_status_text = ""
        self._custom_count = 0
        self._allowlist_count = 0
        self._modal_dialog_open = False

        self.vault_model = MaskedVaultListModel(self)
        self.vault_model.dataChanged.connect(lambda *_a: self.vaultStateChanged.emit())
        self.vault_model.modelReset.connect(self.vaultStateChanged.emit)

        self._wb.modeChanged.connect(self.settingsChanged.emit)
        self._wb.dockEdgeChanged.connect(lambda _e: self.settingsChanged.emit())
        self._wb.outputDirChanged.connect(lambda _d: self.settingsChanged.emit())

    def set_gc_callback(self, cb: Callable[[], None] | None) -> None:
        self._gc_callback = cb

    def _legacy_hint(self) -> str:
        cfg_dir = self._wb.runtime_paths.config_dir
        custom_txt = load_wordlist(cfg_dir / "custom_words.txt")
        allow_txt = load_wordlist(cfg_dir / "allowlist.txt")
        if not custom_txt and not allow_txt:
            return ""
        return (
            f"检测到兼容明文词表（敏感词 {len(custom_txt)} / "
            f"白名单 {len(allow_txt)}，只读合并生效）"
        )

    def _is_default_output_dir(self) -> bool:
        default_dir = (self._wb.runtime_paths.data_dir / "output").resolve()
        return self._wb.runtime_paths.output_dir.resolve() == default_dir

    outputDir = _QtProp(
        str, lambda self: str(self._wb.runtime_paths.output_dir), notify=settingsChanged
    )
    isDefaultOutputDir = _QtProp(bool, _is_default_output_dir, notify=settingsChanged)
    mode = _QtProp(str, lambda self: self._wb.current_mode, notify=settingsChanged)
    dockEdge = _QtProp(str, lambda self: self._wb.dock_edge, notify=settingsChanged)
    autostartEnabled = _QtProp(bool, lambda self: is_autostart_enabled(), notify=settingsChanged)

    vaultExists = _QtProp(bool, lambda self: self._vault_path.is_file(), notify=vaultStateChanged)
    vaultHasPassword = _QtProp(
        bool, lambda self: has_vault_password(self._vault_path), notify=vaultStateChanged
    )
    vaultUnlocked = _QtProp(bool, lambda self: self._vault_unlocked, notify=vaultStateChanged)
    vaultMasked = _QtProp(bool, lambda self: self.vault_model.masked, notify=vaultStateChanged)
    vaultListKind = _QtProp(str, lambda self: self._vault_list_kind, notify=vaultStateChanged)
    legacyWordlistHint = _QtProp(str, _legacy_hint, notify=vaultStateChanged)
    vaultErrorText = _QtProp(str, lambda self: self._vault_error_text, notify=vaultStateChanged)
    vaultStatusText = _QtProp(str, lambda self: self._vault_status_text, notify=vaultStateChanged)
    customCount = _QtProp(int, lambda self: self._custom_count, notify=vaultStateChanged)
    allowlistCount = _QtProp(int, lambda self: self._allowlist_count, notify=vaultStateChanged)
    checkedCount = _QtProp(
        int, lambda self: self.vault_model.checked_count(), notify=vaultStateChanged
    )
    vaultModel = _QtProp(QObject, lambda self: self.vault_model, constant=True)

    @_QtSlot()
    def pickOutputDir(self) -> None:
        self._modal_dialog_open = True
        try:
            chosen = QFileDialog.getExistingDirectory(
                None,
                "选择脱敏输出目录",
                str(self._wb.runtime_paths.output_dir),
            )
        finally:
            self._modal_dialog_open = False

        if not chosen:
            return
        cand = Path(chosen)
        ok, err = validate_output_dir(
            cand,
            app_dir=self._wb.runtime_paths.app_dir,
            data_dir=self._wb.runtime_paths.data_dir,
        )
        if not ok:
            self._wb.set_banner(err, "warn")
            self._vault_error_text = err
            self.vaultStateChanged.emit()
            return
        self._wb.set_output_dir(cand)
        self.settingsChanged.emit()

    @_QtSlot()
    def resetOutputDir(self) -> None:
        default_dir = (self._wb.runtime_paths.data_dir / "output").resolve()
        self._wb.set_output_dir(default_dir)
        self.settingsChanged.emit()

    @_QtSlot(str)
    def setMode(self, mode: str) -> None:
        self._wb.setMode(mode)

    @_QtSlot(str)
    def setDockEdge(self, edge: str) -> None:
        self._wb.set_dock_edge(edge)

    @_QtSlot(bool)
    def setAutostart(self, enabled: bool) -> None:
        set_autostart_enabled(enabled, root=self._wb.runtime_paths.app_dir)
        self.settingsChanged.emit()

    @_QtSlot(result=bool)
    def releaseWorkers(self) -> bool:
        return bool(self._wb.releaseWorkers())

    @_QtSlot(str, str, result=bool)
    def initVault(self, password: str, confirm_password: str) -> bool:
        pwd = password.strip()
        if len(pwd) < 4:
            self._vault_error_text = "密码长度至少 4 位"
            self.vaultStateChanged.emit()
            return False
        if pwd != confirm_password.strip():
            self._vault_error_text = "两次输入的密码不一致"
            self.vaultStateChanged.emit()
            return False
        set_vault_password(self._vault_path, pwd)
        self._vault_unlocked = True
        self._vault_error_text = ""
        self._vault_status_text = "密码已启用并解锁"
        self._reload_vault_words()
        self.vaultStateChanged.emit()
        return True

    @_QtSlot(str, result=bool)
    def unlockVault(self, password: str) -> bool:
        if not verify_vault_password(self._vault_path, password.strip()):
            self._vault_error_text = "密码错误，请重试"
            self.vaultStateChanged.emit()
            return False
        self._vault_unlocked = True
        self._vault_error_text = ""
        self._vault_status_text = "已解锁（默认掩码防窥）"
        self.vault_model.set_masked(True)
        self._reload_vault_words()
        self.vaultStateChanged.emit()
        return True

    @_QtSlot(str, str, str, result=bool)
    def changeVaultPassword(
        self, old_password: str, new_password: str, confirm_password: str
    ) -> bool:
        if not verify_vault_password(self._vault_path, old_password.strip()):
            self._vault_error_text = "当前密码不正确"
            self.vaultStateChanged.emit()
            return False
        new_pwd = new_password.strip()
        if len(new_pwd) < 4:
            self._vault_error_text = "新密码长度至少 4 位"
            self.vaultStateChanged.emit()
            return False
        if new_pwd != confirm_password.strip():
            self._vault_error_text = "两次输入的新密码不一致"
            self.vaultStateChanged.emit()
            return False
        set_vault_password(self._vault_path, new_pwd)
        self._vault_error_text = ""
        self._vault_status_text = "访问密码已更新"
        self.vaultStateChanged.emit()
        return True

    @_QtSlot(result=bool)
    def resetVaultAndPassword(self) -> bool:
        reset_vault_and_password(self._vault_path)
        self.lockVault()
        self._vault_status_text = "加密词库与访问密码已清空重置"
        self.vaultStateChanged.emit()
        return True

    @_QtSlot()
    def lockVault(self) -> None:
        self._vault_unlocked = False
        self.vault_model.set_masked(True)
        self.vault_model.set_filter_query("")
        self.vault_model.set_words([])
        self._vault_error_text = ""
        self._custom_count = 0
        self._allowlist_count = 0
        if self._gc_callback is not None:
            try:
                self._gc_callback()
            except Exception:
                pass
        self.vaultStateChanged.emit()

    @_QtSlot(str)
    def setVaultListKind(self, kind: str) -> None:
        if kind not in ("custom", "allowlist") or kind == self._vault_list_kind:
            return
        self._vault_list_kind = cast(Literal["custom", "allowlist"], kind)
        self.vault_model.set_masked(True)
        if self._vault_unlocked:
            self._reload_vault_words()
        self.vaultStateChanged.emit()

    @_QtSlot()
    def toggleMaskVisibility(self) -> None:
        if not self._vault_unlocked:
            return
        self.vault_model.set_masked(not self.vault_model.masked)
        self.vaultStateChanged.emit()

    @_QtSlot(str)
    def setFilterQuery(self, query: str) -> None:
        self.vault_model.set_filter_query(query)

    @_QtSlot(int)
    def toggleWordChecked(self, row: int) -> None:
        self.vault_model.toggle_row_checked(row)
        self.vaultStateChanged.emit()

    @_QtSlot(str, result=bool)
    def addBatchWords(self, raw_text: str) -> bool:
        if not self._vault_unlocked:
            return False
        words = split_batch_words(raw_text)
        if not words:
            return False
        added, _total = add_vault_words(self._vault_path, words, target=self._vault_list_kind)
        self._reload_vault_words()
        self._vault_status_text = f"已加密录入 {added} 条"
        self._vault_error_text = ""
        self.vaultStateChanged.emit()
        return True

    @_QtSlot(result=bool)
    def removeCheckedWords(self) -> bool:
        if not self._vault_unlocked:
            return False
        checked = self.vault_model.checked_words()
        if not checked:
            return False
        removed = remove_vault_words(self._vault_path, checked, target=self._vault_list_kind)
        self._reload_vault_words()
        self._vault_status_text = f"已移除 {removed} 条"
        self._vault_error_text = ""
        self.vaultStateChanged.emit()
        return True

    def on_application_state_changed(self, state: Qt.ApplicationState) -> None:
        if self._modal_dialog_open:
            return
        if state in (
            Qt.ApplicationState.ApplicationInactive,
            Qt.ApplicationState.ApplicationHidden,
            Qt.ApplicationState.ApplicationSuspended,
        ):
            if self._vault_unlocked:
                self.lockVault()

    @_QtSlot(bool)
    def onDialogVisibleChanged(self, visible: bool) -> None:
        if not visible and self._vault_unlocked and not self._modal_dialog_open:
            self.lockVault()

    def _reload_vault_words(self) -> None:
        custom, allowlist = load_vault(self._vault_path)
        self._custom_count = len(custom)
        self._allowlist_count = len(allowlist)
        active = custom if self._vault_list_kind == "custom" else allowlist
        self.vault_model.set_words(active)
