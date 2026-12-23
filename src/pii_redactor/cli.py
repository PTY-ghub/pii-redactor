"""CLI entry point for pii-redactor: sweep, drop, and --check-models."""

from __future__ import annotations

import argparse
import getpass
import importlib
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Literal

os.environ.setdefault("OPENCV_LOG_LEVEL", "ERROR")

import numpy as np

from pii_redactor.config import (
    PolicyConfig,
    check_models_fast,
    ensure_runtime_dirs,
    verify_models_strict,
)
from pii_redactor.core.audit_logger import (
    AuditLogger,
    format_console_summary,
    format_realtime_item,
)
from pii_redactor.core.pipeline import RedactionPipeline
from pii_redactor.core.secret_vault import (
    add_vault_words,
    default_vault_path,
    has_vault_password,
    load_vault,
    remove_vault_words,
    save_vault,
    vault_stats,
    verify_vault_password,
)
from pii_redactor.detectors.ocr_engine import OfflineOcrEngine
from pii_redactor.detectors.vision_detector import OfflineVisionDetector
from pii_redactor.paths import is_frozen, resolve_app_dir, resolve_runtime_paths
from pii_redactor.router import (
    SweepLockBusyError,
    _iter_inbox_candidates,
    allocate_batch_output_dir,
    process_dropped_paths,
    sweep_inbox,
)
from pii_redactor.types import JobResult, ModelIntegrityError, RouteTarget
from pii_redactor.user_settings import load_user_settings


def _configure_stdio_utf8() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def _default_root() -> Path:
    return resolve_app_dir()


def _run_internal_gui_probe() -> int:
    """Isolated offscreen GUI probe invoked by --check-models (both dev and frozen)."""
    import PySide6
    from PySide6.QtCore import QLibraryInfo
    from PySide6.QtGui import QGuiApplication

    plugins_dir = Path(QLibraryInfo.path(QLibraryInfo.LibraryPath.PluginsPath))
    qwin_primary = plugins_dir / "platforms" / "qwindows.dll"
    qwin_fallback = Path(PySide6.__file__).parent / "plugins" / "platforms" / "qwindows.dll"
    if not qwin_primary.is_file() and not qwin_fallback.is_file():
        print(
            f"[失败] 缺少 Qt 平台插件 qwindows.dll ({qwin_primary} / {qwin_fallback})",
            file=sys.stderr,
        )
        return 1

    _app = QGuiApplication([])
    from PySide6.QtCore import QUrl
    from PySide6.QtQml import QQmlApplicationEngine
    from PySide6.QtQuick import QQuickWindow, QSGRendererInterface
    from PySide6.QtQuickControls2 import QQuickStyle

    from pii_redactor.gui.app import OfflineNetworkAccessManagerFactory, resolve_qml_dir
    from pii_redactor.gui.icons import AppIconImageProvider, build_app_logo_icon

    pm = build_app_logo_icon().pixmap(32, 32)
    if pm.isNull() or pm.width() != 32:
        print("[失败] 应用 Logo 图标渲染失败", file=sys.stderr)
        return 1

    QQuickWindow.setGraphicsApi(QSGRendererInterface.GraphicsApi.Software)
    QQuickStyle.setStyle("Basic")
    qml_main = resolve_qml_dir() / "MainWindow.qml"
    if not qml_main.is_file():
        print(f"[失败] 缺少 QML 视图文件: {qml_main}", file=sys.stderr)
        return 1

    engine = QQmlApplicationEngine()
    factory = OfflineNetworkAccessManagerFactory()
    engine.setNetworkAccessManagerFactory(factory)
    engine.addImageProvider("app-icon", AppIconImageProvider())
    qml_warnings: list[str] = []
    engine.warnings.connect(lambda ws: qml_warnings.extend(w.toString() for w in ws))
    engine.load(QUrl.fromLocalFile(str(qml_main)))
    roots = engine.rootObjects()
    if not roots or qml_warnings:
        print(
            f"[失败] QML 视图加载失败 (roots={len(roots)}, warnings={qml_warnings})",
            file=sys.stderr,
        )
        return 1
    for obj in roots:
        if isinstance(obj, QQuickWindow):
            obj.close()
    engine.clearComponentCache()
    del engine

    if is_frozen():
        icon_png = resolve_app_dir() / "assets" / "app_icon_c.png"
        if not icon_png.is_file():
            print(f"[失败] 冻结态缺少应用图标资源: {icon_png}", file=sys.stderr)
            return 1
        import rapidocr_onnxruntime

        ocr_cfg = Path(rapidocr_onnxruntime.__file__).parent / "config.yaml"
        if not ocr_cfg.is_file():
            print(f"[失败] 冻结态缺少 rapidocr_onnxruntime/config.yaml: {ocr_cfg}", file=sys.stderr)
            return 1
        try:
            if not ocr_cfg.read_text(encoding="utf-8").strip():
                print("[失败] rapidocr_onnxruntime/config.yaml 内容为空", file=sys.stderr)
                return 1
        except OSError as exc:
            print(f"[失败] 无法读取 rapidocr_onnxruntime/config.yaml: {exc}", file=sys.stderr)
            return 1

    print("GUI_OK")
    return 0


def _run_check_models(models_dir: Path) -> int:
    """Verify native VC++ extensions, strict SHA-256 model integrity, and ONNX dry-load."""
    required_modules = (
        "fitz",
        "cv2",
        "onnxruntime",
        "zxingcpp",
        "pillow_heif",
        "rapidocr_onnxruntime",
    )
    for mod_name in required_modules:
        try:
            importlib.import_module(mod_name)
        except Exception as exc:
            print(f"[失败] 原生/VC++ 扩展导入失败 ({mod_name}): {exc}", file=sys.stderr)
            return 1
    print(f"[通过] 原生运行库导入成功 ({len(required_modules)}/{len(required_modules)})")

    try:
        model_paths = verify_models_strict(models_dir)
    except ModelIntegrityError as exc:
        print(f"[失败] 离线模型 SHA-256 校验失败: {exc}", file=sys.stderr)
        return 1
    print("[通过] 全部 5 个离线模型 SHA-256 校验一致")

    try:
        dummy = np.full((64, 64, 3), 255, dtype=np.uint8)
        ocr = OfflineOcrEngine(model_paths)
        ocr.recognize_tile(dummy)
        vision = OfflineVisionDetector(model_paths)
        vision.detect_barcodes(dummy)
        vision.detect_faces(dummy)
    except Exception as exc:
        print(f"[失败] ONNX/视觉模型离线试运行失败: {exc}", file=sys.stderr)
        return 1

    print("[通过] RapidOCR + YuNet + zxing-cpp 离线试运行成功（100% 离线）")

    # Isolated subprocess GUI runtime self-check (keeps CLI process zero-Qt)
    probe_cmd = (
        [sys.executable, "--internal-gui-probe"]
        if is_frozen()
        else [sys.executable, "-m", "pii_redactor", "--internal-gui-probe"]
    )
    probe_env = {**os.environ, "QT_QPA_PLATFORM": "offscreen"}
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        proc = subprocess.run(
            probe_cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            close_fds=True,
            creationflags=creationflags,
            env=probe_env,
            timeout=20,
            text=True,
            check=False,
        )
        if proc.returncode == 0 and "GUI_OK" in proc.stdout:
            print("[通过] PySide6-Essentials 离线 GUI 运行时、qwindows.dll 与 Logo 渲染自检成功")
        else:
            if is_frozen():
                detail = (proc.stderr or proc.stdout or "").strip()
                print(
                    f"[失败] 冻结态 GUI 运行时自检未通过 (code={proc.returncode}): {detail}",
                    file=sys.stderr,
                )
                return 1
            print(
                f"[警告] GUI 运行时自检未通过 (code={proc.returncode})，"
                "无头 CLI 核心功能仍可正常回退使用",
                file=sys.stderr,
            )
    except Exception as exc:
        if is_frozen():
            print(f"[失败] 冻结态 GUI 运行时自检异常 ({type(exc).__name__})", file=sys.stderr)
            return 1
        print(
            f"[警告] GUI 运行时自检异常 ({type(exc).__name__})，无头 CLI 核心功能仍可正常回退使用",
            file=sys.stderr,
        )
    return 0


def _exit_code_for_results(results: list[JobResult]) -> int:
    has_issue = any(r.route_target in (RouteTarget.FAILED, RouteTarget.SKIPPED) for r in results)
    return 2 if has_issue else 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pii-redactor",
        description="Offline Windows local PII redaction tool for PDFs and images.",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        help="Project/runtime root directory (defaults to current repo root).",
    )
    parser.add_argument(
        "--check-models",
        action="store_true",
        help="Verify VC++ native extensions, model SHA-256 hashes, and ONNX dry-load.",
    )
    parser.add_argument(
        "--internal-gui-probe",
        action="store_true",
        help=argparse.SUPPRESS,
    )

    subparsers = parser.add_subparsers(dest="command")

    sweep_p = subparsers.add_parser(
        "sweep",
        help="One-shot Sweep-and-Exit over inbox/ and inbox/chat/.",
    )
    sweep_p.add_argument("--root", type=Path, default=None, dest="sub_root")

    drop_p = subparsers.add_parser(
        "drop",
        help="Read-only processing of desktop-dropped files/folders.",
    )
    drop_p.add_argument("paths", nargs="+", type=Path, help="Dropped file or folder paths.")
    drop_p.add_argument(
        "--mode",
        choices=("auto", "standard", "chat"),
        default="auto",
        help="Redaction mode: auto (detect chat screenshots), standard, or chat.",
    )
    drop_p.add_argument(
        "--no-pause",
        action="store_true",
        help="Skip interactive pause prompt (used by scripts/pii_drop.py).",
    )
    drop_p.add_argument("--root", type=Path, default=None, dest="sub_root")

    words_p = subparsers.add_parser(
        "words",
        help="Manage DPAPI-encrypted private wordlists in %LOCALAPPDATA% (zero workspace .txt).",
    )
    words_p.add_argument(
        "action",
        nargs="?",
        choices=("interactive", "add", "remove", "count", "clear"),
        default="interactive",
        help="Vault management action (default: interactive).",
    )
    words_p.add_argument(
        "--list",
        choices=("custom", "allowlist"),
        default="custom",
        dest="target_list",
        help="Target wordlist in encrypted vault.",
    )
    words_p.add_argument(
        "--vault",
        type=Path,
        default=None,
        help="Optional custom vault path (defaults to %LOCALAPPDATA%/pii-redactor/vault.dpapi).",
    )

    gui_p = subparsers.add_parser(
        "gui",
        help="Launch or wake the single-instance PySide6-Essentials desktop workbench.",
    )
    gui_p.add_argument("paths", nargs="*", type=Path, help="Optional initial file/folder paths.")
    gui_p.add_argument("--root", type=Path, default=None, dest="sub_root")
    gui_p.add_argument(
        "--start-minimized",
        action="store_true",
        default=False,
        help="Start directly docked to the edge floating island.",
    )

    return parser


def _read_lines_interactive(prompt: str) -> list[str]:
    print(prompt)
    print("（每行输入一个词条，直接按回车结束）")
    items: list[str] = []
    while True:
        try:
            line = input("> ").strip()
        except EOFError:
            break
        if not line:
            break
        items.append(line)
    return items


def _prompt_and_verify_cli_vault_password(vault_path: Path) -> bool:
    """Prompt for and verify the scrypt vault password before CLI words access."""
    try:
        if sys.stdin.isatty():
            pwd = getpass.getpass("加密词库已锁定，请输入访问密码: ")
        else:
            pwd = sys.stdin.readline().rstrip("\r\n")
    except (EOFError, KeyboardInterrupt):
        print("[错误] 加密词库密码错误，拒绝访问。", file=sys.stderr)
        return False
    if not verify_vault_password(vault_path, pwd):
        print("[错误] 加密词库密码错误，拒绝访问。", file=sys.stderr)
        return False
    return True


def _run_words_command(action: str, target_list: str, vault_path: Path) -> int:
    target: Literal["custom", "allowlist"] = "allowlist" if target_list == "allowlist" else "custom"
    if action == "count":
        st = vault_stats(vault_path)
        print(
            f"[vault] exists={st['exists']} | "
            f"custom_words={st['custom_count']} | allowlist={st['allowlist_count']}"
        )
        return 0

    if action in ("interactive", "add", "remove", "clear") and has_vault_password(vault_path):
        if not _prompt_and_verify_cli_vault_password(vault_path):
            return 1

    if action == "add":
        words = _read_lines_interactive(
            "请输入要加入加密词库的词条：" if target == "custom" else "请输入要加入白名单的词条："
        )
        added, skipped = add_vault_words(vault_path, words, target=target)
        print(f"[OK] 已加密保存：新增 {added} 条，忽略过短词条 {skipped} 条。")
        return 0

    if action == "remove":
        words = _read_lines_interactive("请输入要从加密词库删除的词条：")
        removed = remove_vault_words(vault_path, words, target=target)
        print(f"[OK] 已删除 {removed} 条。")
        return 0

    if action == "clear":
        confirm = input(f"确认清空加密词库中的 {target} 词表？(输入 YES 确认): ").strip()
        if confirm == "YES":
            custom_w, allow_w = load_vault(vault_path)
            if target == "custom":
                save_vault(vault_path, [], allow_w)
            else:
                save_vault(vault_path, custom_w, [])
            print(f"[OK] 已清空 {target}。")
        else:
            print("已取消。")
        return 0

    # Interactive offline menu (for desktop shortcut)
    print("=== pii-redactor 本地加密词库管理（Windows DPAPI）===")
    print(f"存储位置：{vault_path}（工作区外加密存储，无明文 .txt）")
    while True:
        st = vault_stats(vault_path)
        print(
            f"\n当前状态：敏感词 {st['custom_count']} 条 | 白名单 {st['allowlist_count']} 条\n"
            "  [1] 添加敏感词（>=2 字符）\n"
            "  [2] 删除敏感词\n"
            "  [3] 添加业务白名单\n"
            "  [4] 删除业务白名单\n"
            "  [5] 仅在本地屏幕查看词条（不写日志）\n"
            "  [0] 退出"
        )
        try:
            choice = input("请选择操作编号: ").strip()
        except EOFError:
            break

        if choice == "0":
            break
        if choice == "1":
            items = _read_lines_interactive("请输入敏感词（如家人姓名、学校名）：")
            added, skipped = add_vault_words(vault_path, items, target="custom")
            print(f"[OK] 已加密保存：新增 {added} 条，忽略 <2 字符 {skipped} 条。")
        elif choice == "2":
            items = _read_lines_interactive("请输入要删除的敏感词：")
            removed = remove_vault_words(vault_path, items, target="custom")
            print(f"[OK] 已删除 {removed} 条。")
        elif choice == "3":
            items = _read_lines_interactive("请输入业务白名单术语：")
            added, _ = add_vault_words(vault_path, items, target="allowlist")
            print(f"[OK] 已加密保存白名单：新增 {added} 条。")
        elif choice == "4":
            items = _read_lines_interactive("请输入要删除的白名单术语：")
            removed = remove_vault_words(vault_path, items, target="allowlist")
            print(f"[OK] 已删除白名单 {removed} 条。")
        elif choice == "5":
            cw, al = load_vault(vault_path)
            print(f"\n--- 敏感词 ({len(cw)}) ---")
            for idx, w in enumerate(cw, start=1):
                print(f"  {idx}. {w}")
            print(f"--- 白名单 ({len(al)}) ---")
            for idx, w in enumerate(al, start=1):
                print(f"  {idx}. {w}")
        else:
            print("无效选项，请输入 0-5。")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Main CLI entry point."""
    _configure_stdio_utf8()
    logging.getLogger().setLevel(logging.ERROR)

    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.internal_gui_probe:
        return _run_internal_gui_probe()

    explicit_root: Path | None = getattr(args, "sub_root", None) or args.root
    runtime_paths = resolve_runtime_paths(explicit_root=explicit_root)

    if args.check_models:
        return _run_check_models(runtime_paths.models_dir)

    if args.command is None:
        parser.print_help()
        return 1

    if args.command == "gui":
        from pii_redactor.gui.app import run_gui

        if is_frozen() and explicit_root is not None:
            if getattr(args, "start_minimized", False):
                return run_gui(
                    runtime_paths.data_dir,
                    list(args.paths),
                    start_minimized=True,
                    explicit_root=explicit_root,
                )
            return run_gui(
                runtime_paths.data_dir,
                list(args.paths),
                explicit_root=explicit_root,
            )
        if getattr(args, "start_minimized", False):
            return run_gui(runtime_paths.data_dir, list(args.paths), start_minimized=True)
        return run_gui(runtime_paths.data_dir, list(args.paths))

    if args.command == "words":
        vault_p = (args.vault or default_vault_path()).resolve()
        return _run_words_command(args.action, args.target_list, vault_p)

    if explicit_root is None:
        user_settings, _ = load_user_settings(runtime_paths.data_dir, runtime_paths.output_dir)
        runtime_paths = runtime_paths.with_output_dir(user_settings.output_dir)

    cfg = PolicyConfig()
    try:
        ensure_runtime_dirs(
            runtime_paths.data_dir,
            data_dir=runtime_paths.data_dir,
            output_dir=runtime_paths.output_dir,
            include_cli_dirs=(args.command == "sweep"),
        )
        model_paths = check_models_fast(runtime_paths.models_dir)
    except ModelIntegrityError as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"[错误] 启动初始化失败: {type(exc).__name__}", file=sys.stderr)
        return 1

    auto_chat = args.command == "drop" and getattr(args, "mode", "standard") == "auto"
    pipeline = RedactionPipeline(
        model_paths=model_paths,
        config_dir=runtime_paths.config_dir,
        cfg=cfg,
        vault_path=default_vault_path(),
        auto_chat=auto_chat,
    )
    logger = AuditLogger(runtime_paths.logs_dir)

    def _on_start(idx: int, total: int, ext: str) -> None:
        print(f"[{idx}/{total}] 正在脱敏处理 ({ext}) ...", flush=True)

    def _on_done(idx: int, total: int, res: JobResult, elapsed_s: float) -> None:
        print(format_realtime_item(idx, total, res, elapsed_s), flush=True)

    if args.command == "sweep":
        if not _iter_inbox_candidates(runtime_paths.data_dir):
            print("[pii-redactor] 收件箱为空，未发现可处理的文件。", flush=True)
            return 0
        batch_dir = allocate_batch_output_dir(
            runtime_paths.data_dir,
            output_dir=runtime_paths.output_dir,
        )
        print(f"[pii-redactor] 开始批处理收件箱 -> 输出目录: {batch_dir}", flush=True)
        try:
            results = sweep_inbox(
                runtime_paths.data_dir,
                pipeline,
                logger,
                cfg,
                output_dir=batch_dir,
                on_file_start=_on_start,
                on_file_done=_on_done,
            )
        except SweepLockBusyError:
            print(
                "[跳过] 已有另一个 pii-redactor 批处理实例正在运行。", file=sys.stderr, flush=True
            )
            return 2
        print("\n" + format_console_summary(results, output_dir=batch_dir), flush=True)
        return _exit_code_for_results(results)

    if args.command == "drop":
        force_chat = args.mode == "chat"
        drop_paths = list(args.paths)
        batch_dir = allocate_batch_output_dir(
            runtime_paths.data_dir,
            source_paths=drop_paths,
            output_dir=runtime_paths.output_dir,
            redact_terms=set(pipeline.custom_words),
        )
        print(f"[pii-redactor] 开始离线脱敏 -> 输出目录: {batch_dir}", flush=True)
        results = process_dropped_paths(
            drop_paths,
            runtime_paths.data_dir,
            pipeline,
            logger,
            cfg,
            force_chat=force_chat,
            output_dir=batch_dir,
            protected_dirs=runtime_paths.protected_drop_dirs(),
            on_file_start=_on_start,
            on_file_done=_on_done,
            on_failure_message=lambda msg: print(msg, file=sys.stderr, flush=True),
        )
        print("\n" + format_console_summary(results, output_dir=batch_dir), flush=True)
        return _exit_code_for_results(results)

    return 1
