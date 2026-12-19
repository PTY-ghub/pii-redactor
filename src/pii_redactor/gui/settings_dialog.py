"""Zero-subtitle Warm Mineral settings dialog with scrypt password-locked encrypted vault."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QCloseEvent, QHideEvent
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from pii_redactor.core.secret_vault import (
    has_vault_password,
    reset_vault_and_password,
    set_vault_password,
    verify_vault_password,
)
from pii_redactor.gui.icons import build_app_logo_icon, build_review_lock_icon
from pii_redactor.gui.vault_panel import VaultPanel


class SettingsDialog(QDialog):
    """Compact modal settings dialog: General settings + password-locked VaultPanel."""

    mode_changed = Signal(str)
    dock_edge_changed = Signal(str)
    output_dir_changed = Signal(Path)
    release_workers_requested = Signal()
    vault_changed = Signal()

    def __init__(
        self,
        *,
        vault_path: Path,
        config_dir: Path,
        current_mode: str,
        current_edge: str,
        on_release_workers: Callable[[], bool] | None = None,
        get_autostart: Callable[[], bool] | None = None,
        set_autostart: Callable[[bool], bool] | None = None,
        current_output_dir: Path | None = None,
        default_output_dir: Path | None = None,
        validate_output_dir: Callable[[Path], tuple[bool, str]] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._vault_path = vault_path
        self._config_dir = config_dir
        self._on_release_workers = on_release_workers
        self._get_autostart = get_autostart
        self._set_autostart = set_autostart
        self._autostart_on = bool(get_autostart()) if get_autostart is not None else False
        self._default_output_dir = (
            default_output_dir if default_output_dir is not None else (config_dir.parent / "output")
        ).resolve()
        self._current_output_dir = (
            current_output_dir if current_output_dir is not None else self._default_output_dir
        ).resolve()
        self._validate_output_dir = validate_output_dir
        self._unlocked = False

        self.setWindowTitle("设置")
        self.setWindowIcon(build_app_logo_icon())
        self.setModal(True)
        self.resize(448, 520)
        self.setMinimumSize(420, 460)

        root_v = QVBoxLayout(self)
        root_v.setContentsMargins(14, 12, 14, 12)
        root_v.setSpacing(10)

        # Clean 2-tab switcher (zero subtitles)
        seg = QFrame()
        seg.setObjectName("SegmentedControl")
        seg_h = QHBoxLayout(seg)
        seg_h.setContentsMargins(3, 3, 3, 3)
        seg_h.setSpacing(2)
        self._btn_tab_gen = QPushButton("常规设置")
        self._btn_tab_gen.setObjectName("SegBtn")
        self._btn_tab_vault = QPushButton("加密词库")
        self._btn_tab_vault.setObjectName("SegBtn")
        seg_h.addWidget(self._btn_tab_gen, 1)
        seg_h.addWidget(self._btn_tab_vault, 1)
        root_v.addWidget(seg)

        self._tabs_stack = QStackedWidget()
        root_v.addWidget(self._tabs_stack, 1)

        # --- Page 0: General Settings ---
        gen_page = QWidget()
        gen_v = QVBoxLayout(gen_page)
        gen_v.setContentsMargins(0, 2, 0, 0)
        gen_v.setSpacing(8)

        self._mode_combo = QComboBox()
        self._mode_combo.setObjectName("ModeCombo")
        self._mode_combo.addItem("自动识别", "auto")
        self._mode_combo.addItem("标准文档", "standard")
        self._mode_combo.addItem("强制聊天盲涂", "chat")
        self.set_mode(current_mode)

        self._edge_combo = QComboBox()
        self._edge_combo.setObjectName("ModeCombo")
        self._edge_combo.addItem("屏幕右侧", "right")
        self._edge_combo.addItem("屏幕左侧", "left")
        self._edge_combo.addItem("屏幕顶部", "top")
        self.set_dock_edge(current_edge)

        hk_lbl = QLabel("Alt + Shift + A")
        hk_lbl.setObjectName("KeycapBadge")

        self._btn_autostart = QPushButton()
        self._btn_autostart.setCursor(Qt.CursorShape.PointingHandCursor)
        self._sync_autostart_btn()

        self._btn_release = QPushButton("立即释放")
        self._btn_release.setObjectName("SecondaryBtn")

        out_row = QFrame()
        out_row.setObjectName("DropCard")
        out_v = QVBoxLayout(out_row)
        out_v.setContentsMargins(12, 10, 12, 10)
        out_v.setSpacing(6)
        out_top = QHBoxLayout()
        out_top.setSpacing(6)
        out_title = QLabel("脱敏输出目录")
        out_title.setStyleSheet("font-size: 13px; font-weight: 700; color: #161816;")
        self._btn_change_output = QPushButton("更改")
        self._btn_change_output.setObjectName("CompactBtn")
        self._btn_reset_output = QPushButton("恢复默认")
        self._btn_reset_output.setObjectName("CompactBtn")
        out_top.addWidget(out_title)
        out_top.addStretch(1)
        out_top.addWidget(self._btn_change_output)
        out_top.addWidget(self._btn_reset_output)
        out_v.addLayout(out_top)

        self._output_dir_label = QLabel()
        self._output_dir_label.setStyleSheet("font-size: 12px; color: #525752;")
        self._output_dir_label.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        self.set_output_dir(self._current_output_dir)
        out_v.addWidget(self._output_dir_label)

        gen_v.addWidget(out_row)
        gen_v.addWidget(self._make_setting_row("识别策略", self._mode_combo))
        gen_v.addWidget(self._make_setting_row("悬浮岛位置", self._edge_combo))
        gen_v.addWidget(self._make_setting_row("开机自启", self._btn_autostart))
        gen_v.addWidget(self._make_setting_row("截屏热键", hk_lbl))
        gen_v.addWidget(self._make_setting_row("后台引擎内存", self._btn_release))
        gen_v.addStretch(1)

        # --- Page 1: Password-Locked Vault ---
        vault_page = QWidget()
        vault_v = QVBoxLayout(vault_page)
        vault_v.setContentsMargins(0, 2, 0, 0)
        vault_v.setSpacing(8)

        self._vault_stack = QStackedWidget()
        vault_v.addWidget(self._vault_stack, 1)

        # Subpage 0: First-time password setup
        setup_card = QFrame()
        setup_card.setObjectName("DropCard")
        su_v = QVBoxLayout(setup_card)
        su_v.setContentsMargins(24, 28, 24, 24)
        su_v.setSpacing(10)
        su_v.setAlignment(Qt.AlignmentFlag.AlignCenter)

        su_ico = QLabel()
        su_ico.setPixmap(build_review_lock_icon(28, "#D94E18").pixmap(28, 28))
        su_ico.setAlignment(Qt.AlignmentFlag.AlignCenter)
        su_title = QLabel("设置词库访问密码")
        su_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        su_title.setStyleSheet("font-size: 14px; font-weight: 700; color: #161816;")

        self._setup_pwd1 = QLineEdit()
        self._setup_pwd1.setEchoMode(QLineEdit.EchoMode.Password)
        self._setup_pwd1.setPlaceholderText("输入新密码（至少 4 位）")
        self._setup_pwd2 = QLineEdit()
        self._setup_pwd2.setEchoMode(QLineEdit.EchoMode.Password)
        self._setup_pwd2.setPlaceholderText("再次确认密码")
        self._setup_err = QLabel("")
        self._setup_err.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._setup_err.setStyleSheet("color: #B42318; font-size: 12px;")
        self._btn_setup_save = QPushButton("启用密码并进入")
        self._btn_setup_save.setObjectName("PrimaryBtn")

        su_v.addWidget(su_ico)
        su_v.addWidget(su_title)
        su_v.addWidget(self._setup_pwd1)
        su_v.addWidget(self._setup_pwd2)
        su_v.addWidget(self._setup_err)
        su_v.addWidget(self._btn_setup_save)
        su_v.addStretch(1)

        # Subpage 1: Unlock gate
        lock_card = QFrame()
        lock_card.setObjectName("DropCard")
        lk_v = QVBoxLayout(lock_card)
        lk_v.setContentsMargins(24, 32, 24, 24)
        lk_v.setSpacing(10)
        lk_v.setAlignment(Qt.AlignmentFlag.AlignCenter)

        lk_ico = QLabel()
        lk_ico.setPixmap(build_review_lock_icon(28, "#D94E18").pixmap(28, 28))
        lk_ico.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lk_title = QLabel("加密词库已锁定")
        lk_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lk_title.setStyleSheet("font-size: 14px; font-weight: 700; color: #161816;")

        self._unlock_pwd = QLineEdit()
        self._unlock_pwd.setEchoMode(QLineEdit.EchoMode.Password)
        self._unlock_pwd.setPlaceholderText("输入密码")
        self._unlock_err = QLabel("")
        self._unlock_err.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._unlock_err.setStyleSheet("color: #B42318; font-size: 12px;")
        self._btn_unlock = QPushButton("解锁")
        self._btn_unlock.setObjectName("PrimaryBtn")
        self._btn_forgot = QPushButton("忘记密码 · 清空重置")
        self._btn_forgot.setObjectName("CompactToggleBtn")

        lk_v.addWidget(lk_ico)
        lk_v.addWidget(lk_title)
        lk_v.addWidget(self._unlock_pwd)
        lk_v.addWidget(self._unlock_err)
        lk_v.addWidget(self._btn_unlock)
        lk_v.addWidget(self._btn_forgot, alignment=Qt.AlignmentFlag.AlignCenter)
        lk_v.addStretch(1)

        # Subpage 2: Full unlocked VaultPanel (single aligned top toolbar row)
        unlocked_wrap = QWidget()
        ul_v = QVBoxLayout(unlocked_wrap)
        ul_v.setContentsMargins(0, 0, 0, 0)
        ul_v.setSpacing(0)

        self.vault_panel = VaultPanel(
            vault_path=self._vault_path,
            config_dir=self._config_dir,
            autoload=False,
            parent=unlocked_wrap,
        )
        self._btn_change_pwd = QPushButton("改密")
        self._btn_change_pwd.setObjectName("CompactBtn")
        self._btn_lock_now = QPushButton("上锁")
        self._btn_lock_now.setObjectName("CompactBtn")
        self.vault_panel.add_toolbar_widget(self._btn_change_pwd)
        self.vault_panel.add_toolbar_widget(self._btn_lock_now)
        ul_v.addWidget(self.vault_panel, 1)

        self._vault_stack.addWidget(setup_card)
        self._vault_stack.addWidget(lock_card)
        self._vault_stack.addWidget(unlocked_wrap)

        self._tabs_stack.addWidget(gen_page)
        self._tabs_stack.addWidget(vault_page)

        # Connect signals
        self._btn_tab_gen.clicked.connect(lambda: self.switch_tab(0))
        self._btn_tab_vault.clicked.connect(lambda: self.switch_tab(1))
        self._mode_combo.currentIndexChanged.connect(
            lambda: self.mode_changed.emit(str(self._mode_combo.currentData()))
        )
        self._edge_combo.currentIndexChanged.connect(
            lambda: self.dock_edge_changed.emit(str(self._edge_combo.currentData()))
        )
        self._btn_autostart.clicked.connect(self._handle_autostart_toggle)
        self._btn_release.clicked.connect(self._handle_release_click)
        self._btn_change_output.clicked.connect(self._handle_choose_output_dir)
        self._btn_reset_output.clicked.connect(self._handle_reset_output_dir)
        self._btn_setup_save.clicked.connect(self._handle_setup_password)
        self._setup_pwd1.returnPressed.connect(self._setup_pwd2.setFocus)
        self._setup_pwd2.returnPressed.connect(self._handle_setup_password)
        self._btn_unlock.clicked.connect(self._handle_unlock)
        self._unlock_pwd.returnPressed.connect(self._handle_unlock)
        self._btn_forgot.clicked.connect(self._handle_forgot_reset)
        self._btn_change_pwd.clicked.connect(self._handle_change_password)
        self._btn_lock_now.clicked.connect(self.lock_vault)
        self.vault_panel.vault_changed.connect(self.vault_changed)

        self.switch_tab(0)
        self._refresh_vault_gate()

    @staticmethod
    def _make_setting_row(label_text: str, control: QWidget) -> QFrame:
        row = QFrame()
        row.setObjectName("DropCard")
        h = QHBoxLayout(row)
        h.setContentsMargins(12, 10, 12, 10)
        h.setSpacing(10)
        lbl = QLabel(label_text)
        lbl.setStyleSheet("font-size: 13px; font-weight: 700; color: #161816;")
        h.addWidget(lbl)
        h.addStretch(1)
        h.addWidget(control)
        return row

    @property
    def is_vault_unlocked(self) -> bool:
        return self._unlocked

    def set_mode(self, mode: str) -> None:
        idx = self._mode_combo.findData(mode)
        if idx >= 0:
            self._mode_combo.blockSignals(True)
            self._mode_combo.setCurrentIndex(idx)
            self._mode_combo.blockSignals(False)

    def set_dock_edge(self, edge: str) -> None:
        idx = self._edge_combo.findData(edge)
        if idx >= 0:
            self._edge_combo.blockSignals(True)
            self._edge_combo.setCurrentIndex(idx)
            self._edge_combo.blockSignals(False)

    def set_output_dir(self, path: Path) -> None:
        self._current_output_dir = path.resolve()
        full = str(self._current_output_dir)
        elided = self._output_dir_label.fontMetrics().elidedText(
            full, Qt.TextElideMode.ElideMiddle, 380
        )
        self._output_dir_label.setText(elided)
        self._output_dir_label.setToolTip(full)

    def _apply_candidate_output_dir(self, candidate: Path) -> bool:
        if self._validate_output_dir is not None:
            ok, reason = self._validate_output_dir(candidate)
            if not ok:
                QMessageBox.warning(self, "无法使用该输出目录", reason or "所选目录无效或不可写")
                return False
        resolved = candidate.resolve()
        self.set_output_dir(resolved)
        self.output_dir_changed.emit(resolved)
        return True

    def _handle_choose_output_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self,
            "选择脱敏输出目录",
            str(self._current_output_dir),
        )
        if not chosen:
            return
        self._apply_candidate_output_dir(Path(chosen))

    def _handle_reset_output_dir(self) -> None:
        self._apply_candidate_output_dir(self._default_output_dir)

    def set_busy(self, busy: bool) -> None:
        self.vault_panel.set_busy(busy)

    def switch_tab(self, index: int) -> None:
        self._tabs_stack.setCurrentIndex(index)
        self._btn_tab_gen.setProperty("active", index == 0)
        self._btn_tab_vault.setProperty("active", index == 1)
        for btn in (self._btn_tab_gen, self._btn_tab_vault):
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        if index == 1:
            self._refresh_vault_gate()

    def _refresh_vault_gate(self) -> None:
        self._setup_err.setText("")
        self._unlock_err.setText("")
        on_vault_tab = self._tabs_stack.currentIndex() == 1
        if not has_vault_password(self._vault_path):
            self._unlocked = False
            self._vault_stack.setCurrentIndex(0)
            if on_vault_tab:
                self._setup_pwd1.setFocus()
        elif self._unlocked:
            self._vault_stack.setCurrentIndex(2)
            if on_vault_tab:
                self.vault_panel._batch_input.setFocus()
        else:
            self._vault_stack.setCurrentIndex(1)
            if on_vault_tab:
                self._unlock_pwd.setFocus()

    def _sync_autostart_btn(self) -> None:
        if self._autostart_on:
            self._btn_autostart.setObjectName("PrimaryBtn")
            self._btn_autostart.setText("已开启")
        else:
            self._btn_autostart.setObjectName("SecondaryBtn")
            self._btn_autostart.setText("未开启")
        self._btn_autostart.style().unpolish(self._btn_autostart)
        self._btn_autostart.style().polish(self._btn_autostart)

    def refresh_autostart_state(self) -> None:
        if self._get_autostart is not None:
            self._autostart_on = bool(self._get_autostart())
            self._sync_autostart_btn()

    def _handle_autostart_toggle(self) -> None:
        target = not self._autostart_on
        if self._set_autostart is not None:
            if not self._set_autostart(target):
                return
        self._autostart_on = target
        self._sync_autostart_btn()

    def _handle_release_click(self) -> None:
        if self._on_release_workers is not None:
            released = self._on_release_workers()
            self._btn_release.setText("已释放" if released else "无空闲进程")
        else:
            self.release_workers_requested.emit()

    def _handle_setup_password(self) -> None:
        p1 = self._setup_pwd1.text()
        p2 = self._setup_pwd2.text()
        if len(p1) < 4:
            self._setup_err.setText("密码长度至少 4 位")
            return
        if p1 != p2:
            self._setup_err.setText("两次输入的密码不一致")
            return
        try:
            set_vault_password(self._vault_path, p1)
        except Exception:
            self._setup_err.setText("密码保存失败")
            return
        self._setup_pwd1.clear()
        self._setup_pwd2.clear()
        self._unlocked = True
        self.vault_panel.set_unlocked_active(True)
        self.vault_panel.refresh_from_disk()
        self._refresh_vault_gate()

    def _handle_unlock(self) -> None:
        pwd = self._unlock_pwd.text()
        if not verify_vault_password(self._vault_path, pwd):
            self._unlock_err.setText("密码错误")
            self._unlock_pwd.selectAll()
            return
        self._unlock_pwd.clear()
        self._unlock_err.setText("")
        self._unlocked = True
        self.vault_panel.set_unlocked_active(True)
        self.vault_panel.refresh_from_disk()
        self._refresh_vault_gate()

    def _handle_change_password(self) -> None:
        p1, ok1 = QInputDialog.getText(
            self, "修改密码", "新密码（至少 4 位）：", QLineEdit.EchoMode.Password
        )
        if not ok1:
            return
        if len(p1) < 4:
            QMessageBox.warning(self, "修改密码", "密码长度至少 4 位")
            return
        p2, ok2 = QInputDialog.getText(
            self, "修改密码", "确认新密码：", QLineEdit.EchoMode.Password
        )
        if not ok2 or p1 != p2:
            QMessageBox.warning(self, "修改密码", "两次输入的密码不一致")
            return
        set_vault_password(self._vault_path, p1)
        QMessageBox.information(self, "修改密码", "密码已更新")

    def _handle_forgot_reset(self) -> None:
        ans = QMessageBox.warning(
            self,
            "清空重置词库",
            "将清空当前所有加密词条并移除密码，是否继续？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        reset_vault_and_password(self._vault_path)
        self._unlock_pwd.clear()
        self._unlocked = False
        self.vault_panel.purge_secrets()
        self.vault_changed.emit()
        self._refresh_vault_gate()

    def lock_vault(self) -> None:
        """Relock vault immediately and clear any unmasked words or password inputs."""
        self._unlocked = False
        self._unlock_pwd.clear()
        self._setup_pwd1.clear()
        self._setup_pwd2.clear()
        self.vault_panel.purge_secrets()
        self._refresh_vault_gate()

    def closeEvent(self, event: QCloseEvent) -> None:
        self.lock_vault()
        super().closeEvent(event)

    def hideEvent(self, event: QHideEvent) -> None:
        self.lock_vault()
        super().hideEvent(event)
