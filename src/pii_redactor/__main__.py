"""Module entry point for `python -m pii_redactor`."""

from __future__ import annotations

import sys

from pii_redactor.cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
