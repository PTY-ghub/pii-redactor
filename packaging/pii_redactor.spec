# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller onedir + MERGE spec for PII Redactor (pii-redactor.exe + pii-redactor-cli.exe)."""

from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path

import PySide6
from PyInstaller.utils.hooks import collect_data_files
from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo,
    StringFileInfo,
    StringStruct,
    StringTable,
    VarFileInfo,
    VarStruct,
    VSVersionInfo,
)

PROJECT_ROOT = Path(SPECPATH).resolve().parent
PYPROJECT_TEXT = (PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8")
_VER_MATCH = re.search(r'^version\s*=\s*"([^"]+)"', PYPROJECT_TEXT, re.MULTILINE)
APP_VERSION = _VER_MATCH.group(1) if _VER_MATCH else "1.2.0"


def _parse_version_tuple(version_str: str) -> tuple[int, int, int, int]:
    parts = [int(p) for p in re.findall(r"\d+", version_str)[:4]]
    while len(parts) < 4:
        parts.append(0)
    return (parts[0], parts[1], parts[2], parts[3])


def _build_version_info(exe_name: str, file_desc: str) -> VSVersionInfo:
    ver_tuple = _parse_version_tuple(APP_VERSION)
    return VSVersionInfo(
        ffi=FixedFileInfo(
            filevers=ver_tuple,
            prodvers=ver_tuple,
            mask=0x3F,
            flags=0x0,
            OS=0x40004,
            fileType=0x1,
            subtype=0x0,
            date=(0, 0),
        ),
        kids=[
            StringFileInfo(
                [
                    StringTable(
                        "040904B0",
                        [
                            StringStruct("CompanyName", "PII Redactor Contributors"),
                            StringStruct("FileDescription", file_desc),
                            StringStruct("FileVersion", APP_VERSION),
                            StringStruct("InternalName", exe_name),
                            StringStruct("LegalCopyright", "Copyright (c) PII Redactor Contributors (AGPL-3.0-only)"),
                            StringStruct("OriginalFilename", f"{exe_name}.exe"),
                            StringStruct("ProductName", "PII Redactor"),
                            StringStruct("ProductVersion", APP_VERSION),
                        ],
                    )
                ]
            ),
            VarFileInfo([VarStruct("Translation", [1033, 1200])]),
        ],
    )


def _collect_vcpp_binaries() -> list[tuple[str, str]]:
    """Collect App-local VC++ runtime DLLs into _internal/ (required ones fail build if missing)."""
    required_dlls = ("vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll")
    optional_dlls = ("msvcp140_1.dll", "concrt140.dll", "vcomp140.dll")
    search_dirs = [
        Path(sys.base_prefix),
        Path(sys.base_prefix) / "DLLs",
        Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32",
    ]

    found: list[tuple[str, str]] = []
    for dll_name in required_dlls:
        hit = next((d / dll_name for d in search_dirs if (d / dll_name).is_file()), None)
        if hit is None:
            raise FileNotFoundError(
                f"Required App-local VC++ runtime DLL not found: {dll_name} (searched {search_dirs})"
            )
        found.append((str(hit), "."))

    for dll_name in optional_dlls:
        hit = next((d / dll_name for d in search_dirs if (d / dll_name).is_file()), None)
        if hit is not None:
            found.append((str(hit), "."))
    return found


def _collect_qt_plugins() -> list[tuple[str, str]]:
    """Explicitly collect PySide6 platforms (qwindows + qoffscreen) and imageformats plugins."""
    plugins_root = Path(PySide6.__file__).resolve().parent / "plugins"
    binaries: list[tuple[str, str]] = []
    for rel in ("platforms/qwindows.dll", "platforms/qoffscreen.dll"):
        src = plugins_root / rel
        if not src.is_file():
            raise FileNotFoundError(f"Required PySide6 plugin not found: {src}")
        binaries.append((str(src), f"PySide6/plugins/{Path(rel).parent.as_posix()}"))

    img_dir = plugins_root / "imageformats"
    if img_dir.is_dir():
        keep_imageformats = {"qico.dll", "qjpeg.dll", "qtiff.dll", "qwebp.dll"}
        for dll in sorted(img_dir.glob("*.dll")):
            if dll.name.lower() in keep_imageformats:
                binaries.append((str(dll), "PySide6/plugins/imageformats"))
    return binaries


def _prune_analysis(analysis: Analysis) -> None:
    """Drop verified unused third-party binaries and duplicate model/locale data."""
    drop_binary_names = {
        "opengl32sw.dll",
        "qdirect2d.dll",
        "qminimal.dll",
        "qt6svg.dll",
        "qgif.dll",
        "qicns.dll",
        "qpdf.dll",
        "qsvg.dll",
        "qtga.dll",
        "qwbmp.dll",
    }
    drop_binary_prefixes = (
        "opencv_videoio_ffmpeg",
        "_avif.",
    )
    drop_binary_dirs = (
        "pyside6/plugins/tls/",
        "pyside6/plugins/networkinformation/",
        "pyside6/plugins/generic/",
        "pyside6/plugins/iconengines/",
    )
    duplicate_vcpp_names = {
        "msvcp140.dll",
        "msvcp140_1.dll",
        "msvcp140_2.dll",
        "vcruntime140.dll",
        "vcruntime140_1.dll",
    }

    def _keep_binary(entry: tuple[str, str, str]) -> bool:
        dest_norm = entry[0].replace("\\", "/").lower()
        name = Path(dest_norm).name
        if name in drop_binary_names:
            return False
        if any(name.startswith(prefix) for prefix in drop_binary_prefixes):
            return False
        if any(dest_norm.startswith(prefix) for prefix in drop_binary_dirs):
            return False
        if (
            dest_norm.startswith(("pyside6/", "shiboken6/"))
            and name in duplicate_vcpp_names
        ):
            return False
        return True

    keep_zh_translations = {
        "qt_zh_cn.qm",
        "qtbase_zh_cn.qm",
        "qt_zh_tw.qm",
        "qtbase_zh_tw.qm",
    }

    def _keep_data(entry: tuple[str, str, str]) -> bool:
        dest_norm = entry[0].replace("\\", "/").lower()
        name = Path(dest_norm).name
        if dest_norm.startswith("rapidocr_onnxruntime/") and name.endswith(".onnx"):
            return False
        if dest_norm.startswith("pyside6/translations/") and name.endswith(".qm"):
            return name in keep_zh_translations
        return True

    analysis.binaries = [entry for entry in analysis.binaries if _keep_binary(entry)]
    analysis.datas = [entry for entry in analysis.datas if _keep_data(entry)]


def _stage_readonly_app_files(dist_app_dir: Path) -> None:
    """Copy models/, assets/, LICENSE, and THIRD_PARTY_LICENSES.txt beside the EXEs."""
    models_src = PROJECT_ROOT / "models"
    if not (models_src / "manifest.json").is_file():
        raise FileNotFoundError(f"Missing models/manifest.json in {models_src}")
    models_dst = dist_app_dir / "models"
    models_dst.mkdir(parents=True, exist_ok=True)
    for path in sorted(models_src.iterdir()):
        if path.is_file():
            shutil.copy2(path, models_dst / path.name)

    assets_src = PROJECT_ROOT / "assets"
    assets_dst = dist_app_dir / "assets"
    assets_dst.mkdir(parents=True, exist_ok=True)
    for fname in ("app_icon_c.png", "pii-redactor.ico"):
        src = assets_src / fname
        if not src.is_file():
            raise FileNotFoundError(f"Missing required asset: {src}")
        shutil.copy2(src, assets_dst / fname)

    for doc_name in ("LICENSE", "THIRD_PARTY_LICENSES.txt"):
        src = PROJECT_ROOT / doc_name
        if not src.is_file():
            raise FileNotFoundError(f"Missing required compliance file: {src}")
        shutil.copy2(src, dist_app_dir / doc_name)


EXCLUDES = [
    "PySide6.QtWebEngine",
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineWidgets",
    "PySide6.QtWebChannel",
    "PySide6.Qt3DCore",
    "PySide6.Qt3DRender",
    "PySide6.Qt3DInput",
    "PySide6.Qt3DLogic",
    "PySide6.Qt3DAnimation",
    "PySide6.Qt3DExtras",
    "PySide6.QtQml",
    "PySide6.QtQuick",
    "PySide6.QtQuickWidgets",
    "PySide6.QtQuickControls2",
    "PySide6.QtSvg",
    "PySide6.QtSvgWidgets",
    "PySide6.QtOpenGL",
    "PySide6.QtOpenGLWidgets",
    "PySide6.QtSql",
    "PySide6.QtTest",
    "PySide6.QtPrintSupport",
    "PySide6.QtPdf",
    "PySide6.QtPdfWidgets",
    "PIL.ImageTk",
    "sympy",
    "mpmath",
    "unittest",
    "pydoc",
    "doctest",
    "tkinter",
    "_tkinter",
    "pytest",
    "_pytest",
    "ruff",
    "mypy",
]

HIDDEN_IMPORTS = [
    "pii_redactor.gui.app",
    "pii_redactor.gui.main_window",
    "pii_redactor.gui.icons",
    "pii_redactor.gui.theme",
    "pii_redactor.gui.edge_island",
    "pii_redactor.gui.queue_model",
    "pii_redactor.gui.settings_dialog",
    "pii_redactor.gui.vault_panel",
    "pii_redactor.gui.clipboard_bridge",
    "pii_redactor.gui.screen_capture",
    "pillow_heif",
    "zxingcpp",
    "rapidocr_onnxruntime",
    "onnxruntime",
    "fitz",
    "cv2",
]

COMMON_DATAS = [
    (src, dst)
    for src, dst in collect_data_files("rapidocr_onnxruntime")
    if not src.lower().endswith(".onnx")
]

COMMON_BINARIES = [
    *_collect_vcpp_binaries(),
    *_collect_qt_plugins(),
]

a_gui = Analysis(
    [str(PROJECT_ROOT / "packaging" / "entry_gui.py")],
    pathex=[str(PROJECT_ROOT / "src")],
    binaries=COMMON_BINARIES,
    datas=COMMON_DATAS,
    hiddenimports=HIDDEN_IMPORTS,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=EXCLUDES,
    noarchive=False,
    optimize=0,
)

a_cli = Analysis(
    [str(PROJECT_ROOT / "packaging" / "entry_cli.py")],
    pathex=[str(PROJECT_ROOT / "src")],
    binaries=COMMON_BINARIES,
    datas=COMMON_DATAS,
    hiddenimports=HIDDEN_IMPORTS,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=EXCLUDES,
    noarchive=False,
    optimize=0,
)

_prune_analysis(a_gui)
_prune_analysis(a_cli)

MERGE(
    (a_gui, "pii-redactor", "pii-redactor"),
    (a_cli, "pii-redactor-cli", "pii-redactor-cli"),
)

pyz_gui = PYZ(a_gui.pure)
pyz_cli = PYZ(a_cli.pure)

exe_gui = EXE(
    pyz_gui,
    a_gui.scripts,
    [],
    exclude_binaries=True,
    name="pii-redactor",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=str(PROJECT_ROOT / "assets" / "pii-redactor.ico"),
    version=_build_version_info("pii-redactor", "PII Redactor Offline Desktop Workbench"),
)

exe_cli = EXE(
    pyz_cli,
    a_cli.scripts,
    [],
    exclude_binaries=True,
    name="pii-redactor-cli",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    icon=str(PROJECT_ROOT / "assets" / "pii-redactor.ico"),
    version=_build_version_info("pii-redactor-cli", "PII Redactor Offline CLI & Diagnostics"),
)

coll = COLLECT(
    exe_gui,
    a_gui.binaries,
    a_gui.datas,
    exe_cli,
    a_cli.binaries,
    a_cli.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="pii-redactor",
)

_stage_readonly_app_files(Path(DISTPATH) / "pii-redactor")
