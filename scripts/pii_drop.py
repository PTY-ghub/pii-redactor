"""Unified Windows desktop entry for pii-redactor (GUI workbench by default, --headless CLI)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

# Harden None standard streams under pythonw.exe before any project imports (zero top-level Qt)
if sys.stdin is None:
    sys.stdin = open(os.devnull, encoding="utf-8")  # noqa: SIM115
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115

os.environ.setdefault("OPENCV_LOG_LEVEL", "ERROR")

from pii_redactor.cli import main  # noqa: E402


def _run_interactive_menu() -> int:
    repo_root = Path(__file__).resolve().parents[1]
    output_dir = repo_root / "output"
    while True:
        print(
            "\n=== pii-redactor 本地离线脱敏工具 ===\n"
            "  提示：直接将文件或文件夹拖到桌面图标即可自动脱敏（自动识别文档与聊天截图）\n"
            "  [1] 一键批处理收件箱 (inbox / inbox/chat)\n"
            "  [2] 管理加密私有词库 (Windows DPAPI)\n"
            "  [3] 打开输出目录 (output)\n"
            "  [4] 离线模型与环境自检 (--check-models)\n"
            "  [0] 退出"
        )
        try:
            choice = input("请选择操作编号: ").strip()
        except EOFError:
            return 0

        if choice == "0":
            return 0
        if choice == "1":
            main(["sweep"])
        elif choice == "2":
            main(["words", "interactive"])
        elif choice == "3":
            output_dir.mkdir(parents=True, exist_ok=True)
            if sys.platform == "win32":
                os.startfile(str(output_dir))  # type: ignore[attr-defined]
            print(f"[已打开] {output_dir}")
        elif choice == "4":
            main(["--check-models"])
        else:
            print("无效选项，请输入 0-4。")


def dispatch_argv(argv: list[str]) -> int:
    """Route desktop shortcut argv to GUI by default, or legacy CLI with --headless."""
    if "--headless" in argv:
        rest = [arg for arg in argv if arg != "--headless"]
        if not rest:
            return _run_interactive_menu()
        exit_code = main(["drop", *rest])
        if "--no-pause" not in rest:
            try:
                input("\n按回车键关闭窗口...")
            except EOFError:
                pass
        return exit_code
    return main(["gui", *argv])


if __name__ == "__main__":
    raise SystemExit(dispatch_argv(sys.argv[1:]))
