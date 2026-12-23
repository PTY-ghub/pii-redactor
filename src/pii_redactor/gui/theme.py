"""Clear Liquid Glass design tokens, alpha mapping, and minimal native popup QSS."""

from __future__ import annotations

from pii_redactor.user_settings import (
    DEFAULT_GLASS_OPACITY,
    MAX_GLASS_OPACITY,
    MIN_GLASS_OPACITY,
    clamp_glass_opacity,
)

# Retained under WARM_MINERAL_TOKENS for backward-compatible imports/tests,
# aliased as CLEAR_GLASS_TOKENS for the v1.3 Clear Liquid Glass theme.
WARM_MINERAL_TOKENS: dict[str, str] = {
    "canvas": "#E3ECFA",
    "win_shell": "#EDF3FC",
    "win_card": "#FFFFFF",
    "win_well": "#EEF3FA",
    "win_well_active": "#E0F0FF",
    "win_row_hover": "#F3F7FD",
    "win_footer": "#F4F8FE",
    "ink": "#0F172A",
    "ink_2": "#334155",
    "ink_muted": "#64748B",
    "ink_faint": "#94A3B8",
    "line": "rgba(15, 23, 42, 0.08)",
    "line_strong": "rgba(15, 23, 42, 0.13)",
    "accent": "#0A84FF",
    "accent_hover": "#006EE6",
    "emerald": "#0E8A57",
    "emerald_off": "#DCE4F0",
    "emerald_bg": "#E6F7EF",
    "emerald_ink": "#0B6E45",
    "amber_bg": "#FEF4DE",
    "amber_ink": "#9A5700",
    "amber_line": "#F2CF8D",
    "danger_bg": "#FDECEC",
    "danger_ink": "#B91C1C",
    "danger_line": "#F5BDBD",
    "focus": "#0A84FF",
    "r_win": "20px",
    "r_card": "16px",
    "r_well": "10px",
}

CLEAR_GLASS_TOKENS: dict[str, str] = WARM_MINERAL_TOKENS


def compute_glass_alpha(glass_opacity: int) -> float:
    """Linearly map user glass opacity percentage [48..92] to frosted alpha [0.28..0.86]."""
    clamped = clamp_glass_opacity(glass_opacity)
    span = float(MAX_GLASS_OPACITY - MIN_GLASS_OPACITY)
    ratio = (float(clamped) - float(MIN_GLASS_OPACITY)) / span
    return round(0.28 + ratio * (0.86 - 0.28), 4)


def build_workbench_stylesheet(glass_opacity: int = DEFAULT_GLASS_OPACITY) -> str:
    """Minimal Clear Liquid Glass QSS fallback for native QMenu / QMessageBox / QFileDialog."""
    _ = clamp_glass_opacity(glass_opacity)
    t = CLEAR_GLASS_TOKENS
    return f"""
    QMenu {{
        background-color: {t["win_shell"]};
        color: {t["ink"]};
        border: 1px solid {t["line_strong"]};
        border-radius: 10px;
        padding: 4px;
        font-family: "Segoe UI Variable Text", "Microsoft YaHei UI", sans-serif;
        font-size: 12px;
    }}
    QMenu::item {{
        padding: 6px 14px;
        border-radius: 6px;
    }}
    QMenu::item:selected {{
        background-color: {t["accent"]};
        color: #FFFFFF;
    }}
    QMessageBox {{
        background-color: {t["win_shell"]};
        color: {t["ink"]};
        font-family: "Segoe UI Variable Text", "Microsoft YaHei UI", sans-serif;
    }}
    """
