"""Pytest global fixtures, --run-e2e option, and air-gapped socket blocker."""

from __future__ import annotations

import os
import socket
from pathlib import Path
from typing import Any

import pytest

from pii_redactor.config import ensure_runtime_dirs

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-e2e",
        action="store_true",
        default=False,
        help="Run air-gapped end-to-end acceptance tests (AC-1 ~ AC-6).",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--run-e2e"):
        return
    skip_e2e = pytest.mark.skip(reason="Need --run-e2e option to run E2E acceptance suite")
    for item in items:
        if "e2e" in item.keywords:
            item.add_marker(skip_e2e)


@pytest.fixture()
def block_network_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Deterministically block all outbound/inbound network sockets for air-gap verification."""

    class _BlockedSocket:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("Network socket creation is blocked in offline test mode")

    def _blocked_create_connection(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("Network connection is blocked in offline test mode")

    monkeypatch.setattr(socket, "socket", _BlockedSocket)
    monkeypatch.setattr(socket, "create_connection", _blocked_create_connection)


@pytest.fixture()
def runtime_root(tmp_path: Path) -> Path:
    """Create an isolated runtime directory hierarchy for tests."""
    root = tmp_path / "pii_runtime"
    ensure_runtime_dirs(root)
    return root


@pytest.fixture(scope="session")
def qapp() -> Any:
    """Lazily create a headless offscreen QApplication singleton for GUI tests."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app
