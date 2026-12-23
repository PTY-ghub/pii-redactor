"""Persistent user settings (%LOCALAPPDATA%\\pii-redactor\\settings.json) and validation."""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

DockEdge = Literal["right", "left", "top"]
RedactionMode = Literal["auto", "standard", "chat"]
GlassTheme = Literal["clear", "sky_blue"]

SETTINGS_SCHEMA_VERSION = 1
DEFAULT_GLASS_OPACITY = 72
DEFAULT_GLASS_THEME: GlassTheme = "clear"
DEFAULT_CAPTURE_HOTKEY = "Ctrl+Shift+A"
MIN_GLASS_OPACITY = 48
MAX_GLASS_OPACITY = 92
_VALID_MODES: frozenset[str] = frozenset({"auto", "standard", "chat"})
_VALID_DOCK_EDGES: frozenset[str] = frozenset({"right", "left", "top"})
_VALID_GLASS_THEMES: frozenset[str] = frozenset({"clear", "sky_blue"})
_PROTECTED_DATA_SUBDIRS: tuple[str, ...] = ("logs", "failed", "archive", "config", "inbox")
_PROTECTED_DEV_SUBDIRS: tuple[str, ...] = ("models", "assets")


def clamp_glass_opacity(value: object) -> int:
    """Clamp persisted glass opacity percentage into [48, 92], defaulting to 72."""
    if isinstance(value, bool):
        return DEFAULT_GLASS_OPACITY
    if isinstance(value, (int, float)):
        return max(MIN_GLASS_OPACITY, min(MAX_GLASS_OPACITY, int(round(value))))
    return DEFAULT_GLASS_OPACITY


@dataclass(frozen=True)
class UserSettings:
    """Persistent user preferences stored outside the read-only installation directory."""

    output_dir: Path
    mode: RedactionMode = "auto"
    dock_edge: DockEdge = "right"
    glass_opacity: int = DEFAULT_GLASS_OPACITY
    glass_theme: GlassTheme = DEFAULT_GLASS_THEME
    capture_hotkey: str = DEFAULT_CAPTURE_HOTKEY


def _is_same_or_child(candidate: Path, base: Path) -> bool:
    """Case-insensitive containment check on Windows paths."""
    try:
        cand_norm = os.path.normcase(str(candidate.resolve()))
        base_norm = os.path.normcase(str(base.resolve()))
    except OSError:
        return False
    if cand_norm == base_norm:
        return True
    prefix = base_norm if base_norm.endswith(os.sep) else base_norm + os.sep
    return cand_norm.startswith(prefix)


def _is_unc_path(path: Path) -> bool:
    raw = str(path)
    return raw.startswith("\\\\") or raw.startswith("//")


def _probe_writable_dir(target: Path) -> bool:
    """Verify target directory is reachable and writable via an ephemeral probe file."""
    if target.exists() and not target.is_dir():
        return False
    created = False
    probe_file: Path | None = None
    try:
        if not target.exists():
            target.mkdir(parents=True, exist_ok=True)
            created = True
        probe_file = target / f".pii_write_probe_{uuid.uuid4().hex[:8]}.tmp"
        probe_file.write_bytes(b"ok")
        probe_file.unlink(missing_ok=True)
        return True
    except OSError:
        if probe_file is not None:
            try:
                probe_file.unlink(missing_ok=True)
            except OSError:
                pass
        if created:
            try:
                target.rmdir()
            except OSError:
                pass
        return False


def _system_restricted_dirs() -> list[Path]:
    """Return Windows system directories that must never be used as output_dir."""
    candidates: list[str] = []
    for env_key, fallback in (
        ("SystemRoot", r"C:\Windows"),
        ("ProgramFiles", r"C:\Program Files"),
        ("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        ("ProgramData", r"C:\ProgramData"),
    ):
        val = os.environ.get(env_key) or fallback
        if val:
            candidates.append(val)
    result: list[Path] = []
    for raw in candidates:
        try:
            result.append(Path(raw).resolve())
        except OSError:
            pass
    return result


def validate_output_dir(
    candidate: Path,
    *,
    app_dir: Path,
    data_dir: Path,
) -> tuple[bool, str]:
    """Validate a candidate output directory for safety and real write permissions."""
    if _is_unc_path(candidate):
        return False, "不支持将网络共享路径 (UNC) 设为脱敏输出目录"

    try:
        resolved = candidate.resolve()
    except OSError:
        return False, "所选路径无效或无法访问"

    if _is_unc_path(resolved):
        return False, "不支持将网络共享路径 (UNC) 设为脱敏输出目录"

    if resolved == resolved.parent:
        return False, "不能将磁盘根目录设为脱敏输出目录"

    for sys_dir in _system_restricted_dirs():
        if _is_same_or_child(resolved, sys_dir):
            return False, "不能将系统或程序安装目录设为脱敏输出目录"

    app_resolved = app_dir.resolve()
    data_resolved = data_dir.resolve()
    app_norm = os.path.normcase(str(app_resolved))
    data_norm = os.path.normcase(str(data_resolved))
    cand_norm = os.path.normcase(str(resolved))

    if app_norm != data_norm and _is_same_or_child(resolved, app_resolved):
        return False, "不能将软件只读安装目录或其子目录设为脱敏输出目录"

    if cand_norm == data_norm:
        return False, "不能将数据根目录本身设为脱敏输出目录，请选择其下子目录或其他文件夹"

    for sub in _PROTECTED_DATA_SUBDIRS:
        if _is_same_or_child(resolved, data_resolved / sub):
            return False, f"不能将软件内部数据目录 ({sub}) 设为脱敏输出目录"

    if app_norm == data_norm:
        for sub in _PROTECTED_DEV_SUBDIRS:
            if _is_same_or_child(resolved, app_resolved / sub):
                return False, f"不能将软件资源目录 ({sub}) 设为脱敏输出目录"

    if resolved.exists() and not resolved.is_dir():
        return False, "所选路径不是有效的文件夹"

    if not _probe_writable_dir(resolved):
        return False, "所选目录没有写入权限或当前不可访问，请选择其他可写文件夹"

    return True, ""


def load_user_settings(
    data_dir: Path,
    default_output_dir: Path,
) -> tuple[UserSettings, bool]:
    """Load settings.json with per-field validation and non-destructive unreachable fallback.

    Returns ``(settings, output_dir_fallback_triggered)``. When the configured ``output_dir``
    is temporarily unreachable (e.g. unplugged external drive), falls back in memory to
    ``default_output_dir`` WITHOUT overwriting ``settings.json``.
    """
    settings_file = data_dir / "settings.json"
    default_out = default_output_dir.resolve()

    if not settings_file.is_file():
        return UserSettings(output_dir=default_out), False

    try:
        raw = json.loads(settings_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return UserSettings(output_dir=default_out), False

    if not isinstance(raw, dict):
        return UserSettings(output_dir=default_out), False

    raw_mode = raw.get("mode")
    mode: RedactionMode = (
        cast(RedactionMode, raw_mode)
        if isinstance(raw_mode, str) and raw_mode in _VALID_MODES
        else "auto"
    )

    raw_edge = raw.get("dock_edge")
    dock_edge: DockEdge = (
        cast(DockEdge, raw_edge)
        if isinstance(raw_edge, str) and raw_edge in _VALID_DOCK_EDGES
        else "right"
    )
    glass_opacity = clamp_glass_opacity(raw.get("glass_opacity"))
    raw_theme = raw.get("glass_theme")
    glass_theme: GlassTheme = (
        cast(GlassTheme, raw_theme)
        if isinstance(raw_theme, str) and raw_theme in _VALID_GLASS_THEMES
        else DEFAULT_GLASS_THEME
    )
    raw_hotkey = raw.get("capture_hotkey")
    capture_hotkey = (
        raw_hotkey.strip()
        if isinstance(raw_hotkey, str) and "+" in raw_hotkey and len(raw_hotkey.strip()) <= 32
        else DEFAULT_CAPTURE_HOTKEY
    )

    output_dir = default_out
    fallback_triggered = False
    raw_output = raw.get("output_dir")
    if isinstance(raw_output, str) and raw_output.strip():
        cand = Path(raw_output.strip())
        if _is_unc_path(cand):
            fallback_triggered = True
        else:
            try:
                cand_resolved = cand.resolve()
            except OSError:
                fallback_triggered = True
            else:
                if os.path.normcase(str(cand_resolved)) == os.path.normcase(str(default_out)):
                    output_dir = default_out
                elif _probe_writable_dir(cand_resolved):
                    output_dir = cand_resolved
                else:
                    fallback_triggered = True

    return (
        UserSettings(
            output_dir=output_dir,
            mode=mode,
            dock_edge=dock_edge,
            glass_opacity=glass_opacity,
            glass_theme=glass_theme,
            capture_hotkey=capture_hotkey,
        ),
        fallback_triggered,
    )


def save_user_settings(data_dir: Path, settings: UserSettings) -> None:
    """Atomically persist UserSettings to data_dir/settings.json."""
    data_dir.mkdir(parents=True, exist_ok=True)
    target = data_dir / "settings.json"
    tmp_path = data_dir / f".settings.{uuid.uuid4().hex[:8]}.tmp"
    payload = {
        "schema_version": SETTINGS_SCHEMA_VERSION,
        "output_dir": str(settings.output_dir),
        "mode": settings.mode,
        "dock_edge": settings.dock_edge,
        "glass_opacity": clamp_glass_opacity(settings.glass_opacity),
        "glass_theme": settings.glass_theme,
        "capture_hotkey": settings.capture_hotkey,
    }
    try:
        serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        tmp_path.write_text(serialized, encoding="utf-8")
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
