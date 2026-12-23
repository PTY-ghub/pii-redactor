"""Unit tests for v1.2 three-tier RuntimePaths, UserSettings, and drop path pruning."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from pii_redactor import paths, user_settings
from pii_redactor.config import ensure_runtime_dirs
from pii_redactor.core.secret_vault import default_vault_path
from pii_redactor.router import allocate_batch_output_dir, expand_dropped_paths


def test_runtime_paths_dev_and_explicit_root(tmp_path: Path) -> None:
    rp = paths.resolve_runtime_paths(explicit_root=tmp_path)
    assert rp.app_dir == tmp_path.resolve()
    assert rp.data_dir == tmp_path.resolve()
    assert rp.output_dir == (tmp_path / "output").resolve()
    assert rp.models_dir == (tmp_path / "models").resolve()
    assert rp.assets_dir == (tmp_path / "assets").resolve()
    assert rp.logs_dir == (tmp_path / "logs").resolve()
    assert rp.settings_path == (tmp_path / "settings.json").resolve()
    assert rp.vault_path == (tmp_path / "vault.dpapi").resolve()

    custom_out = tmp_path / "custom_out"
    rp2 = rp.with_output_dir(custom_out)
    assert rp2.output_dir == custom_out.resolve()
    assert rp2.app_dir == rp.app_dir
    assert rp2.data_dir == rp.data_dir


def test_runtime_paths_frozen_decouples_app_and_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_app = tmp_path / "ProgramFilesApp"
    (fake_app / "models").mkdir(parents=True)
    (fake_app / "models" / "manifest.json").write_text("{}", encoding="utf-8")
    fake_exe = fake_app / "pii-redactor.exe"
    fake_exe.write_bytes(b"")

    fake_localappdata = tmp_path / "LocalAppData"
    monkeypatch.setenv("LOCALAPPDATA", str(fake_localappdata))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_exe))

    assert paths.is_frozen() is True
    rp = paths.resolve_runtime_paths()
    assert rp.app_dir == fake_app.resolve()
    assert rp.data_dir == (fake_localappdata / "pii-redactor").resolve()
    assert rp.output_dir == (fake_localappdata / "pii-redactor" / "output").resolve()
    assert default_vault_path() == rp.vault_path

    # Ensure ensure_runtime_dirs never writes to app_dir and does not pre-create _review_needed
    before_app_entries = sorted(p.name for p in fake_app.iterdir())
    ensure_runtime_dirs(
        rp.data_dir,
        data_dir=rp.data_dir,
        output_dir=rp.output_dir,
        include_cli_dirs=False,
    )
    after_app_entries = sorted(p.name for p in fake_app.iterdir())
    assert before_app_entries == after_app_entries
    assert (rp.data_dir / "logs").is_dir()
    assert (rp.data_dir / "config").is_dir()
    assert rp.output_dir.is_dir()
    assert not (rp.output_dir / "_review_needed").exists()
    assert not (rp.data_dir / "inbox").exists()


def test_default_vault_path_single_source_of_truth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert default_vault_path() == paths.default_data_dir() / "vault.dpapi"


def test_user_settings_atomic_roundtrip_and_per_field_fallback(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    default_out = data_dir / "output"
    custom_out = tmp_path / "redacted_custom"
    custom_out.mkdir()

    saved = user_settings.UserSettings(output_dir=custom_out, mode="chat", dock_edge="left")
    user_settings.save_user_settings(data_dir, saved)
    assert (data_dir / "settings.json").is_file()
    # No leftover .tmp files
    assert not list(data_dir.glob(".settings.*.tmp"))

    loaded, fallback = user_settings.load_user_settings(data_dir, default_out)
    assert fallback is False
    assert loaded.output_dir == custom_out.resolve()
    assert loaded.mode == "chat"
    assert loaded.dock_edge == "left"

    # Unknown schema_version + single invalid field -> only invalid field falls back
    (data_dir / "settings.json").write_text(
        json.dumps(
            {
                "schema_version": 99,
                "output_dir": str(custom_out),
                "mode": "bogus_mode",
                "dock_edge": "top",
            }
        ),
        encoding="utf-8",
    )
    loaded2, fallback2 = user_settings.load_user_settings(data_dir, default_out)
    assert fallback2 is False
    assert loaded2.output_dir == custom_out.resolve()
    assert loaded2.mode == "auto"
    assert loaded2.dock_edge == "top"


def test_user_settings_unreachable_output_dir_does_not_overwrite_file(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    default_out = data_dir / "output"
    # Point to a file instead of a directory to simulate an unreachable target
    blocking_file = tmp_path / "unplugged_drive_sim"
    blocking_file.write_text("not a dir", encoding="utf-8")

    raw_payload = json.dumps(
        {
            "schema_version": 1,
            "output_dir": str(blocking_file),
            "mode": "standard",
            "dock_edge": "left",
        },
        indent=2,
    )
    settings_file = data_dir / "settings.json"
    settings_file.write_text(raw_payload, encoding="utf-8")

    loaded, fallback = user_settings.load_user_settings(data_dir, default_out)
    assert fallback is True
    assert loaded.output_dir == default_out.resolve()
    assert loaded.mode == "standard"
    assert loaded.dock_edge == "left"
    # Original settings.json must NOT be overwritten
    assert settings_file.read_text(encoding="utf-8") == raw_payload


def test_validate_output_dir_rejects_unsafe_and_readonly_targets(tmp_path: Path) -> None:
    app_dir = tmp_path / "app"
    data_dir = tmp_path / "data"
    app_dir.mkdir()
    data_dir.mkdir()

    # Valid custom directory
    good_dir = tmp_path / "work" / "redacted"
    good_dir.mkdir(parents=True)
    ok, reason = user_settings.validate_output_dir(good_dir, app_dir=app_dir, data_dir=data_dir)
    assert ok is True
    assert reason == ""

    # Reject UNC path
    ok, _ = user_settings.validate_output_dir(
        Path(r"\\fileserver\share\out"), app_dir=app_dir, data_dir=data_dir
    )
    assert ok is False

    # Reject drive root
    ok, _ = user_settings.validate_output_dir(
        Path(tmp_path.anchor), app_dir=app_dir, data_dir=data_dir
    )
    assert ok is False

    # Reject Program Files
    ok, _ = user_settings.validate_output_dir(
        Path(r"C:\Program Files\SomeSubdir"), app_dir=app_dir, data_dir=data_dir
    )
    assert ok is False

    # Reject app_dir and its subdirectory
    ok, _ = user_settings.validate_output_dir(app_dir, app_dir=app_dir, data_dir=data_dir)
    assert ok is False
    ok, _ = user_settings.validate_output_dir(
        app_dir / "sub", app_dir=app_dir, data_dir=data_dir
    )
    assert ok is False

    # Reject data_dir root itself and internal subdirs
    ok, _ = user_settings.validate_output_dir(data_dir, app_dir=app_dir, data_dir=data_dir)
    assert ok is False
    for sub in ("logs", "failed", "archive", "config", "inbox"):
        ok, _ = user_settings.validate_output_dir(
            data_dir / sub, app_dir=app_dir, data_dir=data_dir
        )
        assert ok is False

    # Allow data_dir/output
    ok, _ = user_settings.validate_output_dir(
        data_dir / "output", app_dir=app_dir, data_dir=data_dir
    )
    assert ok is True

    # Reject unwritable directory (simulated probe failure)
    with patch.object(user_settings, "_probe_writable_dir", return_value=False):
        ok, _ = user_settings.validate_output_dir(good_dir, app_dir=app_dir, data_dir=data_dir)
        assert ok is False


def test_expand_dropped_paths_allows_parent_and_prunes_output_dir(tmp_path: Path) -> None:
    work_dir = tmp_path / "Work"
    out_dir = work_dir / "Redacted"
    sub_dir = work_dir / "Docs"
    out_dir.mkdir(parents=True)
    sub_dir.mkdir(parents=True)

    f_keep1 = work_dir / "contract.pdf"
    f_keep2 = sub_dir / "report.png"
    f_skip = out_dir / "already_TM.pdf"
    f_keep1.write_bytes(b"%PDF-1.4")
    f_keep2.write_bytes(b"png")
    f_skip.write_bytes(b"%PDF-1.4")

    expanded = expand_dropped_paths([work_dir], protected_dirs=[out_dir])
    found_paths = [p for p, _ in expanded]
    assert f_keep1 in found_paths
    assert f_keep2 in found_paths
    assert f_skip not in found_paths


def test_allocate_batch_output_dir_uses_custom_output_dir(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    custom_out = tmp_path / "custom_out"
    batch_dir = allocate_batch_output_dir(data_dir, output_dir=custom_out)
    assert batch_dir.parent == custom_out
    assert batch_dir.is_dir()
    assert not (data_dir / "output").exists()


def test_glass_opacity_persisted_and_clamped(tmp_path: Path) -> None:
    from pii_redactor.user_settings import (
        DEFAULT_GLASS_OPACITY,
        MAX_GLASS_OPACITY,
        MIN_GLASS_OPACITY,
        UserSettings,
        clamp_glass_opacity,
        load_user_settings,
        save_user_settings,
    )

    assert clamp_glass_opacity(10) == MIN_GLASS_OPACITY
    assert clamp_glass_opacity(200) == MAX_GLASS_OPACITY
    assert clamp_glass_opacity("bad") == DEFAULT_GLASS_OPACITY
    assert clamp_glass_opacity(True) == DEFAULT_GLASS_OPACITY

    data_dir = tmp_path / "data"
    out_dir = data_dir / "output"
    save_user_settings(data_dir, UserSettings(output_dir=out_dir, glass_opacity=56))
    loaded, fb = load_user_settings(data_dir, out_dir)
    assert fb is False
    assert loaded.glass_opacity == 56
    assert loaded.dock_edge == "right"
