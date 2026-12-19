"""Three-tier runtime path resolution for frozen installer and dev/test modes."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path


def is_frozen() -> bool:
    """Return True when running inside a PyInstaller frozen bundle."""
    return bool(getattr(sys, "frozen", False))


def resolve_app_dir() -> Path:
    """Resolve the read-only application directory containing models/ and assets/."""
    if is_frozen():
        exe_dir = Path(sys.executable).resolve().parent
        if (exe_dir / "models" / "manifest.json").is_file():
            return exe_dir
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            mei_dir = Path(meipass).resolve()
            if (mei_dir / "models" / "manifest.json").is_file():
                return mei_dir
        return exe_dir

    cwd = Path.cwd()
    if (cwd / "models" / "manifest.json").is_file():
        return cwd.resolve()
    repo_root = Path(__file__).resolve().parents[2]
    if (repo_root / "models" / "manifest.json").is_file() or (repo_root / "assets").is_dir():
        return repo_root
    return cwd.resolve()


def default_data_dir() -> Path:
    """Return the fixed per-user writable state directory (%LOCALAPPDATA%\\pii-redactor)."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        base = Path(local_app_data)
    else:
        base = Path.home() / "AppData" / "Local"
    return (base / "pii-redactor").resolve()


@dataclass(frozen=True)
class RuntimePaths:
    """Immutable 3-field runtime path context; all subpaths are derived via properties."""

    app_dir: Path
    data_dir: Path
    output_dir: Path

    @property
    def models_dir(self) -> Path:
        return self.app_dir / "models"

    @property
    def assets_dir(self) -> Path:
        return self.app_dir / "assets"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def failed_dir(self) -> Path:
        return self.data_dir / "failed"

    @property
    def archive_dir(self) -> Path:
        return self.data_dir / "archive"

    @property
    def config_dir(self) -> Path:
        return self.data_dir / "config"

    @property
    def inbox_dir(self) -> Path:
        return self.data_dir / "inbox"

    @property
    def settings_path(self) -> Path:
        return self.data_dir / "settings.json"

    @property
    def vault_path(self) -> Path:
        return self.data_dir / "vault.dpapi"

    def protected_data_subdirs(self) -> tuple[Path, ...]:
        """Return internal writable state directories under data_dir."""
        return (
            self.logs_dir,
            self.failed_dir,
            self.archive_dir,
            self.config_dir,
            self.inbox_dir,
        )

    def protected_drop_dirs(self) -> tuple[Path, ...]:
        """Return all directories that must be pruned/rejected on drop."""
        dirs: list[Path] = [self.app_dir, *self.protected_data_subdirs(), self.output_dir]
        # Deduplicate while preserving order
        seen: set[str] = set()
        unique: list[Path] = []
        for path in dirs:
            key = os.path.normcase(str(path.resolve()))
            if key not in seen:
                seen.add(key)
                unique.append(path)
        return tuple(unique)

    def with_output_dir(self, new_dir: Path) -> RuntimePaths:
        """Return a new RuntimePaths instance with an updated output_dir."""
        return RuntimePaths(
            app_dir=self.app_dir,
            data_dir=self.data_dir,
            output_dir=Path(new_dir).resolve(),
        )


def resolve_runtime_paths(
    explicit_root: Path | None = None,
    configured_output_dir: Path | None = None,
) -> RuntimePaths:
    """Resolve app_dir, data_dir, and output_dir for frozen or dev/test execution."""
    if explicit_root is not None:
        root = explicit_root.resolve()
        out = (
            configured_output_dir.resolve()
            if configured_output_dir is not None
            else (root / "output")
        )
        return RuntimePaths(app_dir=root, data_dir=root, output_dir=out)

    if is_frozen():
        app_dir = resolve_app_dir()
        data_dir = default_data_dir()
        out = (
            configured_output_dir.resolve()
            if configured_output_dir is not None
            else (data_dir / "output")
        )
        return RuntimePaths(app_dir=app_dir, data_dir=data_dir, output_dir=out)

    app_dir = resolve_app_dir()
    out = (
        configured_output_dir.resolve()
        if configured_output_dir is not None
        else (app_dir / "output")
    )
    return RuntimePaths(app_dir=app_dir, data_dir=app_dir, output_dir=out)
