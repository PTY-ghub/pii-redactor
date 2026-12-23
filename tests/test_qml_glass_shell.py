"""v1.3 Clear Liquid Glass QML shell, Win11 DWM filter, ImageProvider, and offline NAM tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PySide6.QtCore import QPoint, QRect, QSize, Qt, QUrl
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkRequest
from PySide6.QtQml import QQmlApplicationEngine, QQmlComponent
from PySide6.QtQuick import QQuickImageProvider, QQuickWindow

from pii_redactor.config import PolicyConfig
from pii_redactor.gui.app import OfflineNetworkAccessManagerFactory, resolve_qml_dir
from pii_redactor.gui.bridge import (
    EdgeIslandController,
    SettingsVaultBridge,
    WorkbenchController,
    resolve_snap_edge,
)
from pii_redactor.gui.clipboard_bridge import rgb_array_to_png_bytes
from pii_redactor.gui.icons import AppIconImageProvider
from pii_redactor.gui.queue_model import (
    INTERNAL_DRAG_MIME,
    QueueItem,
    QueueThumbImageProvider,
    RedactionQueueModel,
    build_file_drag_mime,
)
from pii_redactor.gui.theme import compute_glass_alpha
from pii_redactor.gui.win11_glass import (
    HTCAPTION,
    HTCLIENT,
    Win11GlassWindowFilter,
    probe_rhi_or_fallback,
    unpack_lparam_coords,
)
from pii_redactor.paths import RuntimePaths
from pii_redactor.types import ModelPaths, RouteTarget
from pii_redactor.user_settings import UserSettings


def _make_dummy_models(tmp_path: Path) -> ModelPaths:
    d = tmp_path / "models"
    d.mkdir(parents=True, exist_ok=True)
    files = {}
    for key in ("ocr_det", "ocr_rec", "ocr_cls", "ocr_keys", "face_yunet"):
        p = d / f"{key}.bin"
        p.write_bytes(b"0")
        files[key] = p
    return ModelPaths(**files)


def _make_runtime_paths(tmp_path: Path) -> RuntimePaths:
    out = tmp_path / "output"
    out.mkdir(parents=True, exist_ok=True)
    return RuntimePaths(app_dir=tmp_path, data_dir=tmp_path, output_dir=out)


def test_win11_nchittest_caption_exclude_and_negative_monitor_coords() -> None:
    # Pack signed negative screen coordinate (-1200, 30) into Win32 lParam
    sx, sy = -1200, 30
    lparam = (sx & 0xFFFF) | ((sy & 0xFFFF) << 16)
    assert unpack_lparam_coords(lparam) == (-1200, 30)

    flt = Win11GlassWindowFilter()
    # Window at physical (-1500, 0) on 150% DPI monitor, logical width 456, titlebar 46
    flt.register_window(
        1001,
        titlebar_height_logical=46,
        exclude_rects_cb=lambda: [(306.0, 0.0, 150.0, 46.0)],
        rect_and_dpr_cb=lambda: (-1500, 0, 1.5),
    )

    # Local (200, 20) -> physical (-1500 + 300, 30) = (-1200, 30) -> HTCAPTION
    assert flt.handle_nchittest(1001, lparam) == HTCAPTION

    # Local (360, 20) inside top-right exclude rect -> physical (-960, 30) -> HTCLIENT
    lparam_btn = ((-960) & 0xFFFF) | ((30 & 0xFFFF) << 16)
    assert flt.handle_nchittest(1001, lparam_btn) == HTCLIENT

    # Local (200, 200) inside client body -> physical (-1200, 300) -> HTCLIENT
    lparam_body = ((-1200) & 0xFFFF) | ((300 & 0xFFFF) << 16)
    assert flt.handle_nchittest(1001, lparam_body) == HTCLIENT

    flt.unregister_window(1001)
    assert flt.handle_nchittest(1001, lparam) is None


def test_probe_rhi_or_fallback_offscreen(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    dwm_ok, gpu_ok = probe_rhi_or_fallback()
    assert dwm_ok is False
    assert gpu_ok is False


def test_compute_glass_alpha_monotonic_and_clamped() -> None:
    assert compute_glass_alpha(48) == pytest.approx(0.28, abs=1e-4)
    assert compute_glass_alpha(92) == pytest.approx(0.86, abs=1e-4)
    assert compute_glass_alpha(10) == compute_glass_alpha(48)
    assert compute_glass_alpha(100) == compute_glass_alpha(92)
    assert compute_glass_alpha(56) < compute_glass_alpha(72) < compute_glass_alpha(88)


def test_image_providers_use_pixmap_and_render_main_thread(qapp: Any, tmp_path: Path) -> None:
    _ = qapp
    model = RedactionQueueModel()
    arr = np.full((32, 24, 3), 180, dtype=np.uint8)
    png_bytes = rgb_array_to_png_bytes(arr)
    out_f = tmp_path / "doc_TM.png"
    out_f.write_bytes(png_bytes)

    model.prepend_item(
        QueueItem(
            task_id="t-thumb",
            output_filename=out_f.name,
            route_target=RouteTarget.OUTPUT,
            output_path=out_f,
            thumb_png_bytes=png_bytes,
        )
    )

    thumb_prov = QueueThumbImageProvider(model)
    assert thumb_prov.imageType() == QQuickImageProvider.ImageType.Pixmap
    sz = QSize()
    pm = thumb_prov.requestPixmap("t-thumb?v=1", sz, QSize(48, 64))
    assert not pm.isNull() and pm.width() > 1

    miss_pm = thumb_prov.requestPixmap("non-existent", QSize(), QSize())
    assert not miss_pm.isNull() and miss_pm.width() == 1

    icon_prov = AppIconImageProvider()
    assert icon_prov.imageType() == QQuickImageProvider.ImageType.Pixmap
    for name in (
        "logo",
        "drop",
        "clipboard",
        "eye-masked",
        "eye-open",
        "grip",
        "lock",
        "clear",
        "copy-bundle",
        "snip",
        "settings",
    ):
        ipm = icon_prov.requestPixmap(name, QSize(), QSize(24, 24))
        assert not ipm.isNull() and ipm.width() == 24


def test_offline_network_factory_blocks_external_requests(qapp: Any) -> None:
    _ = qapp
    factory = OfflineNetworkAccessManagerFactory()
    nam = factory.create(qapp)
    reply = nam.createRequest(
        QNetworkAccessManager.Operation.GetOperation,
        QNetworkRequest(QUrl("https://example.com/telemetry.json")),
    )
    assert reply.url().isEmpty()
    reply.abort()
    reply.deleteLater()


def test_all_three_qml_windows_load_zero_warnings_offscreen(qapp: Any, tmp_path: Path) -> None:
    _ = qapp
    rpaths = _make_runtime_paths(tmp_path)
    models = _make_dummy_models(tmp_path)
    settings = UserSettings(output_dir=rpaths.output_dir, mode="auto", dock_edge="right")
    wb = WorkbenchController(
        runtime_paths=rpaths,
        model_paths=models,
        cfg=PolicyConfig(),
        user_settings=settings,
    )
    sv = SettingsVaultBridge(wb, vault_path=tmp_path / "vault.dpapi")
    ic = EdgeIslandController(wb)

    engine = QQmlApplicationEngine()
    factory = OfflineNetworkAccessManagerFactory()
    engine.setNetworkAccessManagerFactory(factory)
    engine.addImageProvider("queue-thumb", QueueThumbImageProvider(wb.queue_model))
    engine.addImageProvider("app-icon", AppIconImageProvider())

    ctx = engine.rootContext()
    ctx.setContextProperty("workbench", wb)
    ctx.setContextProperty("settingsVault", sv)
    ctx.setContextProperty("islandController", ic)

    warnings_list: list[str] = []
    engine.warnings.connect(lambda ws: warnings_list.extend(w.toString() for w in ws))

    qml_dir = resolve_qml_dir()
    comps: list[QQmlComponent] = []
    created: list[QQuickWindow] = []
    for fname in ("MainWindow.qml", "SettingsDialog.qml", "EdgeIslandWindow.qml"):
        comp = QQmlComponent(engine, QUrl.fromLocalFile(str(qml_dir / fname)))
        comps.append(comp)
        obj = comp.create()
        assert comp.errors() == [], f"{fname} errors: {[e.toString() for e in comp.errors()]}"
        assert isinstance(obj, QQuickWindow), f"{fname} did not create QQuickWindow"
        created.append(obj)

    assert warnings_list == []

    for w in created:
        w.close()
    engine.clearComponentCache()
    comps.clear()
    del engine
    wb.shutdown_backend(wait_workers=False)


def test_settings_vault_bridge_uia_mask_and_modal_guard(qapp: Any, tmp_path: Path) -> None:
    _ = qapp
    rpaths = _make_runtime_paths(tmp_path)
    models = _make_dummy_models(tmp_path)
    wb = WorkbenchController(
        runtime_paths=rpaths,
        model_paths=models,
        cfg=PolicyConfig(),
        user_settings=UserSettings(output_dir=rpaths.output_dir),
    )
    gc_calls = {"count": 0}
    sv = SettingsVaultBridge(
        wb,
        vault_path=tmp_path / "vault.dpapi",
        gc_callback=lambda: gc_calls.__setitem__("count", gc_calls["count"] + 1),
    )

    assert sv.initVault("pass1234", "pass1234") is True
    assert sv.addBatchWords("张三, 李四") is True
    assert sv.vault_model.rowCount() == 2

    idx0 = sv.vault_model.index(0, 0)
    # Default masked
    assert sv.vault_model.data(idx0, int(Qt.ItemDataRole.DisplayRole)) != "张三"
    # Reveal DisplayRole -> AccessibleTextRole & maskedText stay permanently masked
    sv.toggleMaskVisibility()
    assert sv.vault_model.data(idx0, int(Qt.ItemDataRole.DisplayRole)) == "张三"
    assert sv.vault_model.data(idx0, int(Qt.ItemDataRole.AccessibleTextRole)) != "张三"

    # Modal QFileDialog guard prevents auto-lock on ApplicationInactive
    sv._modal_dialog_open = True
    sv.on_application_state_changed(Qt.ApplicationState.ApplicationInactive)
    assert sv._vault_unlocked is True

    # Real external app switch triggers auto-lock + GC
    sv._modal_dialog_open = False
    sv.on_application_state_changed(Qt.ApplicationState.ApplicationInactive)
    assert sv._vault_unlocked is False
    assert sv.vault_model.rowCount() == 0
    assert gc_calls["count"] >= 1
    wb.shutdown_backend(wait_workers=False)


def test_edge_island_snap_negative_monitor_and_self_drag_mime(qapp: Any, tmp_path: Path) -> None:
    _ = qapp
    neg_avail = QRect(-1920, 0, 1920, 1040)
    assert resolve_snap_edge(QPoint(-900, 30), neg_avail) == "top"
    assert resolve_snap_edge(QPoint(-1800, 500), neg_avail) == "left"
    assert resolve_snap_edge(QPoint(-100, 500), neg_avail) == "right"

    out_f = tmp_path / "ok_TM.png"
    out_f.write_bytes(b"ok")
    mime = build_file_drag_mime(
        [
            QueueItem(
                task_id="o1",
                output_filename=out_f.name,
                route_target=RouteTarget.OUTPUT,
                output_path=out_f,
            )
        ]
    )
    assert mime is not None
    assert INTERNAL_DRAG_MIME in mime.formats()


def test_glass_theme_persistence_and_queue_select_all_and_clipboard_review(
    qapp: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ = qapp
    from pii_redactor.user_settings import load_user_settings

    rpaths = _make_runtime_paths(tmp_path)
    models = _make_dummy_models(tmp_path)
    settings = UserSettings(output_dir=rpaths.output_dir, mode="auto", dock_edge="right")
    wb = WorkbenchController(
        runtime_paths=rpaths,
        model_paths=models,
        cfg=PolicyConfig(),
        user_settings=settings,
    )
    try:
        # 1. glass_theme persists to settings.json and reloads cleanly
        assert wb.glassTheme == "clear"
        wb.setGlassTheme("sky_blue")
        assert wb.glassTheme == "sky_blue"
        reloaded, _ = load_user_settings(rpaths.data_dir, rpaths.output_dir)
        assert reloaded.glass_theme == "sky_blue"

        # 2. allOutputChecked toggles accurately
        out_f = tmp_path / "a_TM.png"
        out_f.write_bytes(b"ok")
        wb.queue_model.prepend_item(
            QueueItem(
                task_id="q1",
                output_filename=out_f.name,
                route_target=RouteTarget.OUTPUT,
                output_path=out_f,
                checked=True,
            )
        )
        assert wb.allOutputChecked is True
        wb.setAllOutputChecked(False)
        assert wb.allOutputChecked is False
        wb.setAllOutputChecked(True)
        assert wb.allOutputChecked is True

        # 3. Clipboard REVIEW_NEEDED action bar confirm & dismiss
        written: list[bytes] = []
        monkeypatch.setattr(
            "pii_redactor.gui.bridge.workbench_controller.write_verified_redacted_image",
            lambda _cb, png: (written.append(png), (True, "sha-ok"))[1],
        )
        wb._pending_clip_src_png = b"src-png"
        wb._pending_clip_out_png = b"redacted-png"
        wb._pending_clip_redactions = 2
        assert wb.hasClipboardReviewPending is True
        wb.confirmClipboardReviewWrite()
        assert written == [b"redacted-png"]
        assert wb.hasClipboardReviewPending is False

        wb._pending_clip_src_png = b"src-png"
        wb._pending_clip_out_png = b"redacted-png"
        wb.dismissClipboardReview()
        assert wb.hasClipboardReviewPending is False

        # 4. 4-core telemetry text & progress reporting
        assert wb.maxWorkers >= 1
        assert wb.telemetryText == "引擎就绪"
        wb._batch_total = 4
        wb._batch_done = 2
        wb._inflight_tasks["t1"] = None
        wb._warm_alive = True
        wb._burst_workers = 3
        assert wb.progressValue == pytest.approx(0.5, abs=1e-4)
        assert "2/4 (50%)" in wb.telemetryText
        wb._inflight_tasks.clear()
        wb._batch_done = 4
        wb._batch_elapsed_s = 1.8
        assert "已完成 4/4" in wb.telemetryText

        # 5. EdgeIsland ultra-compact peek mode state machine
        ic = EdgeIslandController(wb)
        assert ic.peekHidden is False
        ic.setPeekHidden(True)
        assert ic.peekHidden is True
        ic.expanded = True
        assert ic.peekHidden is False

        # 6. Configurable global capture hotkey (default Ctrl+Shift+A + custom persistence)
        assert wb.captureHotkey == "Ctrl+Shift+A"
        assert wb.captureHotkeyDisplay == "Ctrl + Shift + A"
        assert wb.setCaptureHotkey("alt+shift+s") is True
        assert wb.captureHotkey == "Alt+Shift+S"
        reloaded2, _ = load_user_settings(rpaths.data_dir, rpaths.output_dir)
        assert reloaded2.capture_hotkey == "Alt+Shift+S"
        assert wb.setCaptureHotkey("A") is False
        assert wb.captureHotkey == "Alt+Shift+S"
    finally:
        wb.shutdown_backend(wait_workers=False)

