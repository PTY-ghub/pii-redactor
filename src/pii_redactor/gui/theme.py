"""Single Warm Mineral light theme design tokens and Qt QSS stylesheet."""

from __future__ import annotations

WARM_MINERAL_TOKENS: dict[str, str] = {
    "canvas": "#E6E4DC",
    "win_shell": "#F4F3EE",
    "win_card": "#FFFFFF",
    "win_well": "#ECEAE2",
    "win_well_active": "#E3E6EC",
    "win_row_hover": "#F7F6F1",
    "win_footer": "#EEEDE6",
    "ink": "#161816",
    "ink_2": "#383C38",
    "ink_muted": "#6A706A",
    "ink_faint": "#929892",
    "line": "rgba(22, 24, 22, 0.09)",
    "line_strong": "rgba(22, 24, 22, 0.17)",
    "accent": "#D94E18",
    "accent_hover": "#BF4212",
    "emerald": "#127E51",
    "emerald_off": "#DDDAD0",
    "emerald_bg": "#E5F3EC",
    "emerald_ink": "#0D633E",
    "amber_bg": "#FBF0DC",
    "amber_ink": "#8C5000",
    "amber_line": "#ECCB95",
    "danger_bg": "#FDECEB",
    "danger_ink": "#B42318",
    "danger_line": "#F4C3BF",
    "focus": "#1D4ED8",
    "r_win": "16px",
    "r_card": "12px",
    "r_well": "8px",
}


def build_workbench_stylesheet() -> str:
    """Return the Warm Mineral QSS stylesheet matching the finalized 452x630 prototype."""
    t = WARM_MINERAL_TOKENS
    return f"""
QMainWindow, QWidget#WorkbenchRoot {{
    background-color: {t["win_shell"]};
    color: {t["ink"]};
    font-family: "Segoe UI Variable Text", "Segoe UI", "Microsoft YaHei UI", sans-serif;
    font-size: 13px;
}}

QFrame#HeaderBar {{
    background-color: {t["win_shell"]};
    border-bottom: 1px solid {t["line"]};
}}

QLabel#BrandTitle {{
    color: {t["ink"]};
    font-size: 15px;
    font-weight: 700;
}}

QFrame#SegmentedControl {{
    background-color: {t["canvas"]};
    border: 1px solid {t["line"]};
    border-radius: 9px;
}}

QPushButton#SegBtn {{
    background-color: transparent;
    color: {t["ink_muted"]};
    border: none;
    border-radius: 7px;
    min-height: 26px;
    max-height: 26px;
    padding: 0px 12px;
    font-size: 12px;
    font-weight: 600;
}}

QPushButton#SegBtn[active="true"] {{
    background-color: {t["win_card"]};
    color: {t["ink"]};
    border: 1px solid {t["line"]};
}}

QFrame#DropCard {{
    background-color: {t["win_card"]};
    border: 1px solid {t["line"]};
    border-radius: {t["r_card"]};
}}

QFrame#DropWell {{
    background-color: {t["win_well"]};
    border: 1.5px dashed {t["line_strong"]};
    border-radius: {t["r_well"]};
}}

QFrame#DropWell[dragActive="true"] {{
    background-color: {t["win_well_active"]};
    border: 1.5px dashed {t["accent"]};
}}

QFrame#ClipboardCard {{
    background-color: {t["win_card"]};
    border: 1px solid {t["line"]};
    border-radius: {t["r_card"]};
}}

QFrame#ClipboardCard:hover {{
    border: 1px solid {t["accent"]};
    background-color: #FFFDFB;
}}

QPushButton#QuickPillBtn {{
    background-color: {t["win_well"]};
    color: {t["ink"]};
    border: 1px solid {t["line_strong"]};
    border-radius: 8px;
    min-height: 30px;
    max-height: 32px;
    padding: 0px 10px;
    font-size: 12px;
    font-weight: 600;
    text-align: center;
}}

QPushButton#QuickPillBtn:hover {{
    background-color: #FFF8F5;
    border: 1px solid {t["accent"]};
}}

QPushButton#QuickSnipBtn {{
    background-color: #FFF5F0;
    color: {t["accent"]};
    border: 1px solid #EBBAA8;
    border-radius: 8px;
    min-height: 30px;
    max-height: 32px;
    padding: 0px 10px;
    font-size: 12px;
    font-weight: 600;
    text-align: center;
}}

QPushButton#QuickSnipBtn:hover {{
    background-color: #FBE4DA;
    border: 1px solid {t["accent"]};
}}

QLabel#KeycapBadge {{
    background-color: #F7F6F1;
    color: {t["ink_2"]};
    border: 1px solid #D2CFC5;
    border-radius: 4px;
    padding: 1px 5px;
    font-family: "Cascadia Mono", "Consolas", monospace;
    font-size: 10px;
    font-weight: 600;
}}

QFrame#CompactIntakeBar {{
    background-color: {t["win_card"]};
    border: 1px solid {t["line"]};
    border-radius: {t["r_card"]};
}}

QPushButton#CompactDropBtn {{
    background-color: {t["win_well"]};
    color: {t["ink_2"]};
    border: 1.5px dashed {t["line_strong"]};
    border-radius: 7px;
    min-height: 28px;
    max-height: 28px;
    padding: 0px 10px;
    font-size: 12px;
    font-weight: 600;
}}

QPushButton#CompactDropBtn:hover {{
    border: 1.5px dashed {t["accent"]};
    background-color: {t["win_well_active"]};
}}

QPushButton#CompactClipBtn {{
    background-color: {t["win_card"]};
    color: {t["ink"]};
    border: 1px solid {t["line_strong"]};
    border-radius: 7px;
    min-height: 28px;
    max-height: 28px;
    padding: 0px 10px;
    font-size: 12px;
    font-weight: 600;
}}

QPushButton#CompactClipBtn:hover {{
    background-color: {t["win_row_hover"]};
    border-color: {t["ink_muted"]};
}}

QPushButton#CompactSnipBtn {{
    background-color: #FFF5F0;
    color: {t["accent"]};
    border: 1px solid #EBBAA8;
    border-radius: 7px;
    min-height: 28px;
    max-height: 28px;
    padding: 0px 10px;
    font-size: 12px;
    font-weight: 600;
}}

QPushButton#CompactSnipBtn:hover {{
    background-color: #FBE4DA;
    border-color: {t["accent"]};
}}

QPushButton#CompactToggleBtn {{
    background-color: transparent;
    color: {t["ink_muted"]};
    border: none;
    border-radius: 5px;
    padding: 3px 6px;
    font-size: 11px;
    font-weight: 600;
}}

QPushButton#CompactToggleBtn:hover {{
    background-color: {t["win_well"]};
    color: {t["ink"]};
}}

QFrame#TelemetryCard {{
    background-color: {t["win_card"]};
    border: 1px solid {t["line"]};
    border-radius: {t["r_card"]};
}}

QProgressBar#BatchProgressBar {{
    background-color: {t["canvas"]};
    border: none;
    border-radius: 3px;
    max-height: 6px;
    min-height: 6px;
}}

QProgressBar#BatchProgressBar::chunk {{
    background-color: {t["emerald"]};
    border-radius: 3px;
}}

QProgressBar#BatchProgressBar[running="true"]::chunk {{
    background-color: {t["accent"]};
}}

QFrame#QueueCard {{
    background-color: {t["win_card"]};
    border: 1px solid {t["line"]};
    border-radius: {t["r_card"]};
}}

QFrame#QueueHeader {{
    background-color: {t["win_card"]};
    border-bottom: 1px solid {t["line"]};
    border-top-left-radius: {t["r_card"]};
    border-top-right-radius: {t["r_card"]};
}}

QPushButton#FilterBtn {{
    background-color: {t["win_well"]};
    color: {t["ink_2"]};
    border: 1px solid transparent;
    border-radius: 10px;
    padding: 2px 8px;
    font-size: 11px;
    font-weight: 600;
}}

QPushButton#FilterBtn[active="true"] {{
    background-color: {t["ink"]};
    color: #FAF9F5;
}}

QPushButton#FilterBtn[tone="warn"][active="false"] {{
    background-color: {t["amber_bg"]};
    color: {t["amber_ink"]};
    border: 1px solid {t["amber_line"]};
}}

QPushButton#FilterBtn[tone="err"][active="false"] {{
    background-color: {t["danger_bg"]};
    color: {t["danger_ink"]};
    border: 1px solid {t["danger_line"]};
}}

QFrame#BundleDragBar {{
    background-color: #FAF9F5;
    border-top: 1px solid {t["line"]};
    border-bottom-left-radius: {t["r_card"]};
    border-bottom-right-radius: {t["r_card"]};
}}

QLabel#BundleDragHandle {{
    background-color: {t["accent"]};
    color: #FFFFFF;
    border: 1px solid {t["accent"]};
    border-radius: 8px;
    min-height: 30px;
    max-height: 30px;
    padding: 0px 14px;
    font-size: 12px;
    font-weight: 600;
}}

QLabel#BundleDragHandle:hover {{
    background-color: {t["accent_hover"]};
    border: 1px solid {t["accent_hover"]};
}}

QLabel#BundleDragHandle[empty="true"] {{
    background-color: {t["win_well"]};
    color: {t["ink_faint"]};
    border: 1px solid {t["line"]};
}}

QLineEdit {{
    background-color: {t["win_card"]};
    color: {t["ink"]};
    border: 1px solid {t["line_strong"]};
    border-radius: 8px;
    min-height: 32px;
    padding: 0px 10px;
    font-size: 12.5px;
}}

QLineEdit:focus {{
    border: 1px solid {t["accent"]};
}}

QComboBox#ModeCombo {{
    background-color: {t["win_card"]};
    color: {t["ink"]};
    border: 1px solid {t["line_strong"]};
    border-radius: 8px;
    min-height: 30px;
    padding: 0px 10px;
    font-size: 12px;
    font-weight: 600;
}}

QPushButton#ResetModeBtn {{
    background-color: {t["amber_bg"]};
    color: {t["amber_ink"]};
    border: 1px solid {t["amber_line"]};
    border-radius: 6px;
    padding: 3px 8px;
    font-size: 11px;
    font-weight: 600;
}}

QFrame#BannerInfo {{
    background-color: {t["emerald_bg"]};
    border: 1px solid {t["emerald"]};
    border-radius: 8px;
}}

QFrame#BannerWarn {{
    background-color: {t["amber_bg"]};
    border: 1px solid {t["amber_line"]};
    border-radius: 8px;
}}

QFrame#BannerError {{
    background-color: {t["danger_bg"]};
    border: 1px solid {t["danger_line"]};
    border-radius: 8px;
}}

QListView#QueueListView {{
    background-color: {t["win_card"]};
    border: none;
    outline: none;
    padding: 4px;
}}

QListView#VaultListView {{
    background-color: {t["win_card"]};
    border: 1px solid {t["line"]};
    border-radius: {t["r_card"]};
    outline: none;
    padding: 4px;
}}

QPlainTextEdit#VaultBatchInput {{
    background-color: {t["win_card"]};
    color: {t["ink"]};
    border: 1px solid {t["line_strong"]};
    border-radius: 8px;
    padding: 6px 8px;
    font-size: 12px;
}}

QPushButton#PrimaryBtn {{
    background-color: {t["ink"]};
    color: #FAF9F5;
    border: 1px solid {t["ink"]};
    border-radius: 8px;
    min-height: 30px;
    max-height: 32px;
    padding: 0px 14px;
    font-size: 12px;
    font-weight: 600;
}}

QPushButton#PrimaryBtn:hover {{
    background-color: {t["ink_2"]};
}}

QPushButton#PrimaryBtn:disabled {{
    background-color: {t["emerald_off"]};
    border-color: {t["emerald_off"]};
    color: {t["ink_muted"]};
}}

QPushButton#SecondaryBtn {{
    background-color: {t["win_card"]};
    color: {t["ink"]};
    border: 1px solid {t["line_strong"]};
    border-radius: 8px;
    min-height: 30px;
    max-height: 32px;
    padding: 0px 12px;
    font-size: 12px;
    font-weight: 600;
}}

QPushButton#SecondaryBtn:hover {{
    background-color: {t["win_row_hover"]};
    border-color: {t["ink_muted"]};
}}

QPushButton#CompactBtn {{
    background-color: {t["win_card"]};
    color: {t["ink_2"]};
    border: 1px solid {t["line_strong"]};
    border-radius: 7px;
    min-height: 26px;
    max-height: 26px;
    padding: 0px 9px;
    font-size: 11.5px;
    font-weight: 600;
}}

QPushButton#CompactBtn:hover {{
    background-color: {t["win_row_hover"]};
    color: {t["ink"]};
}}

QPushButton#DangerBtn {{
    background-color: {t["danger_bg"]};
    color: {t["danger_ink"]};
    border: 1px solid {t["danger_line"]};
    border-radius: 8px;
    min-height: 30px;
    max-height: 32px;
    padding: 0px 12px;
    font-size: 12px;
    font-weight: 600;
}}

QFrame#FooterBar {{
    background-color: {t["win_footer"]};
    border-top: 1px solid {t["line"]};
}}

QLabel#FooterStatus {{
    color: {t["ink_muted"]};
    font-size: 12px;
}}
"""
