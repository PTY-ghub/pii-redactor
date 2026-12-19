"""PyInstaller GUI entry point (zero top-level PySide6 import; calls freeze_support first)."""

from __future__ import annotations

import multiprocessing
import sys


def main() -> int:
    multiprocessing.freeze_support()
    from pii_redactor.cli import main as cli_main

    return int(cli_main(["gui", *sys.argv[1:]]))


if __name__ == "__main__":
    raise SystemExit(main())
