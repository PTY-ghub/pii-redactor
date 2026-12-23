"""Windowless pythonw.exe startup guard, zero-plaintext GUI event logger, and QLocalServer IPC."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import sys
import traceback
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from types import TracebackType
from typing import Any

from PySide6.QtCore import QAbstractNativeEventFilter, QByteArray, QObject, QTimer, QUrl, Signal
from PySide6.QtNetwork import (
    QLocalServer,
    QLocalSocket,
    QNetworkAccessManager,
    QNetworkReply,
    QNetworkRequest,
)
from PySide6.QtQml import QQmlApplicationEngine, QQmlComponent, QQmlNetworkAccessManagerFactory
from PySide6.QtQuick import QQuickWindow
from PySide6.QtQuickControls2 import QQuickStyle
from PySide6.QtWidgets import QApplication

from pii_redactor.config import PolicyConfig, check_models_fast, ensure_runtime_dirs
from pii_redactor.gui.icons import build_app_logo_icon
from pii_redactor.gui.theme import build_workbench_stylesheet
from pii_redactor.paths import is_frozen, resolve_runtime_paths
from pii_redactor.types import ModelIntegrityError
from pii_redactor.user_settings import load_user_settings

_ACK_TIMEOUT_MS = 1500
_PROBE_TIMEOUT_MS = 250
_STARTUP_LOCK_TIMEOUT_MS = 5000
_WAIT_OBJECT_0 = 0x00000000
_WAIT_ABANDONED = 0x00000080
_WM_QUERYENDSESSION = 0x0011
_WM_ENDSESSION = 0x0016
_USER_ACCESS_SUPPORTED: bool | None = None


class _WinPOINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _WinMSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("message", ctypes.c_uint),
        ("wParam", ctypes.c_size_t),
        ("lParam", ctypes.c_ssize_t),
        ("time", ctypes.c_uint32),
        ("pt", _WinPOINT),
    ]


def _supports_user_access_option() -> bool:
    """Probe once per process whether QLocalServer UserAccessOption is permitted by OS token."""
    global _USER_ACCESS_SUPPORTED
    if _USER_ACCESS_SUPPORTED is not None:
        return _USER_ACCESS_SUPPORTED
    probe = QLocalServer()
    probe.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
    probe_name = f"pii-redactor-acl-probe-{os.getpid()}"
    QLocalServer.removeServer(probe_name)
    ok = probe.listen(probe_name)
    probe.close()
    QLocalServer.removeServer(probe_name)
    _USER_ACCESS_SUPPORTED = bool(ok)
    return _USER_ACCESS_SUPPORTED


def harden_windowless_stdio() -> None:
    """Bind None standard streams (under pythonw.exe) to os.devnull."""
    if sys.stdin is None:
        sys.stdin = open(os.devnull, encoding="utf-8")  # noqa: SIM115
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115


def is_user_admin() -> bool:
    """Return True if the current Windows process runs with administrator elevation."""
    if sys.platform != "win32":
        return False
    try:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.IsUserAnAdmin.restype = ctypes.c_int
        return bool(shell32.IsUserAnAdmin())
    except OSError:
        return False


def show_native_error_box(title: str, message: str) -> None:
    """Display a Win32 MessageBoxW before Qt startup (no-op in offscreen test mode)."""
    if sys.platform != "win32":
        return
    if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
        return
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.MessageBoxW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_uint32,
        ]
        user32.MessageBoxW.restype = ctypes.c_int
        user32.MessageBoxW(None, message, title, 0x00000030)  # MB_ICONWARNING
    except OSError:
        pass


def _user_hash() -> str:
    """Return stable 8-hex per-user hash shared by named pipe and StartupLock mutex."""
    user = os.environ.get("USERNAME") or os.environ.get("USER") or "local"
    return hashlib.sha256(user.encode("utf-8")).hexdigest()[:8]


def default_pipe_name() -> str:
    """Build user-scoped Windows named pipe identifier (zero TCP sockets)."""
    return f"pii-redactor-v1-{_user_hash()}"


def default_startup_mutex_name(pipe_name: str | None = None) -> str:
    """Build Win32 StartupLock mutex name aligned with default_pipe_name()."""
    if pipe_name is None or pipe_name == default_pipe_name():
        return f"Local\\PIIRedactor.StartupLock.{_user_hash()}"
    digest = hashlib.sha256(pipe_name.encode("utf-8")).hexdigest()[:8]
    return f"Local\\PIIRedactor.StartupLock.{digest}"


class StartupMutex:
    """Short-lived Win32 named mutex eliminating cold-start multi-select pipe races."""

    def __init__(self, mutex_name: str, *, timeout_ms: int = _STARTUP_LOCK_TIMEOUT_MS) -> None:
        self._mutex_name = mutex_name
        self._timeout_ms = timeout_ms
        self._handle: int | None = None
        self._acquired: bool = False

    def acquire(self) -> bool:
        if sys.platform != "win32":
            self._acquired = True
            return True
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
            kernel32.CreateMutexW.restype = ctypes.c_void_p
            kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            kernel32.WaitForSingleObject.restype = ctypes.c_uint32
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int

            handle = kernel32.CreateMutexW(None, 0, self._mutex_name)
            if not handle:
                return False
            self._handle = int(handle)
            wait_res = int(kernel32.WaitForSingleObject(handle, self._timeout_ms))
            if wait_res in (_WAIT_OBJECT_0, _WAIT_ABANDONED):
                self._acquired = True
                return True
            kernel32.CloseHandle(handle)
            self._handle = None
            return False
        except OSError:
            return False

    def release(self) -> None:
        handle = self._handle
        if handle is None:
            return
        self._handle = None
        acquired = self._acquired
        self._acquired = False
        if sys.platform != "win32":
            return
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.ReleaseMutex.argtypes = [ctypes.c_void_p]
            kernel32.ReleaseMutex.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int
            if acquired:
                kernel32.ReleaseMutex(handle)
            kernel32.CloseHandle(handle)
        except OSError:
            pass


class WindowsSessionEndFilter(QAbstractNativeEventFilter):
    """Application-level Win32 Restart Manager filter for WM_QUERYENDSESSION / WM_ENDSESSION."""

    def __init__(self, on_session_end: Callable[[], None]) -> None:
        super().__init__()
        self._on_session_end = on_session_end
        self._triggered = False

    def handle_session_end_message(self, msg_id: int, wparam: int = 1) -> tuple[bool, int]:
        if msg_id == _WM_QUERYENDSESSION:
            if not self._triggered:
                self._triggered = True
                self._on_session_end()
            return True, 1
        if msg_id == _WM_ENDSESSION:
            if wparam != 0 and not self._triggered:
                self._triggered = True
                self._on_session_end()
            return True, 0
        return False, 0

    def nativeEventFilter(
        self,
        eventType: QByteArray | bytes | bytearray | memoryview,
        message: int,
    ) -> tuple[bool, int]:
        if isinstance(eventType, QByteArray):
            et = bytes(eventType.data())
        else:
            et = bytes(eventType)
        if et not in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
            return False, 0
        try:
            msg_ptr = ctypes.cast(int(message), ctypes.POINTER(_WinMSG))
            msg = msg_ptr.contents
            return self.handle_session_end_message(int(msg.message), int(msg.wParam))
        except Exception:
            return False, 0


class GuiEventLogger:
    """Writes strictly structured, zero-plaintext GUI events to logs/gui_events_YYYYMMDD.jsonl."""

    def __init__(self, logs_dir: Path) -> None:
        self._logs_dir = logs_dir

    def _log_file_path(self) -> Path:
        date_str = datetime.now().strftime("%Y%m%d")
        return self._logs_dir / f"gui_events_{date_str}.jsonl"

    def log_event(
        self,
        event: str,
        *,
        exc_type: str | None = None,
        module: str | None = None,
        lineno: int | None = None,
        error_code: str | None = None,
        slot_id: int | None = None,
        run_tag: str | None = None,
    ) -> Path:
        self._logs_dir.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "event": event,
            "exc_type": exc_type,
            "module": module,
            "lineno": lineno,
            "error_code": error_code,
            "slot_id": slot_id,
            "run_tag": run_tag,
        }
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        path = self._log_file_path()
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            fh.flush()
        return path


def install_zero_plaintext_excepthook(logs_dir: Path) -> GuiEventLogger:
    """Install sys.excepthook that logs only structured exception metadata (no paths/messages)."""
    event_logger = GuiEventLogger(logs_dir)

    def _hook(
        exc_type: type[BaseException],
        exc_value: BaseException,
        exc_tb: TracebackType | None,
    ) -> None:
        _ = exc_value
        mod_name: str | None = None
        line_no: int | None = None
        if exc_tb is not None:
            frames = traceback.extract_tb(exc_tb)
            if frames:
                last = frames[-1]
                mod_name = Path(last.filename).stem
                line_no = int(last.lineno) if last.lineno is not None else None
        try:
            event_logger.log_event(
                "unhandled_exception",
                exc_type=exc_type.__name__,
                module=mod_name,
                lineno=line_no,
                error_code="ERR_RUNTIME",
            )
        except OSError:
            pass

    sys.excepthook = _hook
    return event_logger


class SingleInstancePipe(QObject):
    """User-scoped QLocalServer / QLocalSocket single-instance IPC (zero TCP sockets)."""

    paths_received = Signal(list, bool)

    def __init__(
        self,
        pipe_name: str | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.pipe_name = pipe_name or default_pipe_name()
        self._server: QLocalServer | None = None

    @property
    def is_listening(self) -> bool:
        return self._server is not None and self._server.isListening()

    def listen(self) -> bool:
        """Start listening on the user-scoped named pipe, cleaning stale pipes if needed."""
        server = QLocalServer(self)
        if _supports_user_access_option():
            server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        if not server.listen(self.pipe_name):
            # Probe whether an active instance actually holds the pipe
            probe = QLocalSocket()
            probe.connectToServer(self.pipe_name)
            if probe.waitForConnected(_PROBE_TIMEOUT_MS):
                probe.disconnectFromServer()
                return False
            QLocalServer.removeServer(self.pipe_name)
            if not server.listen(self.pipe_name):
                return False

        server.newConnection.connect(self._on_new_connection)
        self._server = server
        return True

    def close(self) -> None:
        """Immediately stop accepting new single-instance connections."""
        if self._server is not None:
            try:
                self._server.close()
            except RuntimeError:
                pass
            self._server = None

    def _on_new_connection(self) -> None:
        if self._server is None:
            return
        while self._server.hasPendingConnections():
            sock = self._server.nextPendingConnection()
            if sock is None:
                continue
            buf = bytearray()

            def _on_ready(s: QLocalSocket = sock, acc: bytearray = buf) -> None:
                acc.extend(bytes(s.readAll().data()))
                if b"\n" not in acc:
                    return
                self._process_request_bytes(s, bytes(acc))

            sock.readyRead.connect(_on_ready)
            sock.disconnected.connect(sock.deleteLater)
            if sock.bytesAvailable() > 0:
                _on_ready()

    def _process_request_bytes(self, sock: QLocalSocket, raw_bytes: bytes) -> None:
        try:
            raw = raw_bytes.decode("utf-8", errors="replace")
            first_line = raw.splitlines()[0] if raw.splitlines() else ""
            payload = json.loads(first_line) if first_line else {}
            raw_paths = payload.get("paths", []) if isinstance(payload, dict) else []
            sender_admin = (
                bool(payload.get("is_admin", False)) if isinstance(payload, dict) else False
            )
            paths = [Path(str(p)) for p in raw_paths if isinstance(p, str) and p.strip()]

            ack = json.dumps(
                {"ok": True, "is_admin": is_user_admin()},
                separators=(",", ":"),
            ) + "\n"
            sock.write(ack.encode("utf-8"))
            sock.flush()
            if sock.bytesToWrite() > 0:
                sock.waitForBytesWritten(300)
            self.paths_received.emit(paths, sender_admin)
        except Exception:
            pass
        finally:
            sock.disconnectFromServer()

    @staticmethod
    def try_forward_to_running(
        pipe_name: str,
        paths: Sequence[Path],
        *,
        timeout_ms: int = _ACK_TIMEOUT_MS,
        is_admin: bool | None = None,
    ) -> tuple[bool, bool, str]:
        """Attempt to forward paths to an existing instance; returns (ok, remote_admin, status)."""
        sock = QLocalSocket()
        sock.connectToServer(pipe_name)
        if not sock.waitForConnected(min(400, timeout_ms)):
            return False, False, "not_running"

        try:
            local_admin = is_user_admin() if is_admin is None else is_admin
            req = json.dumps(
                {"paths": [str(p) for p in paths], "is_admin": local_admin},
                ensure_ascii=False,
                separators=(",", ":"),
            ) + "\n"
            sock.write(req.encode("utf-8"))
            sock.flush()
            if sock.bytesToWrite() > 0 and not sock.waitForBytesWritten(min(500, timeout_ms)):
                return False, False, "ack_timeout"
            if sock.bytesAvailable() == 0 and not sock.waitForReadyRead(timeout_ms):
                return False, False, "ack_timeout"
            raw = bytes(sock.readAll().data()).decode("utf-8", errors="replace").strip()
            ack_obj: Any = json.loads(raw) if raw else {}
            if isinstance(ack_obj, dict) and ack_obj.get("ok") is True:
                return True, bool(ack_obj.get("is_admin", False)), "ok"
            return False, False, "protocol_error"
        except Exception:
            return False, False, "protocol_error"
        finally:
            sock.disconnectFromServer()


def _set_windows_app_user_model_id() -> None:
    """Assign a dedicated Win32 AppUserModelID so the taskbar shows Icon C instead of pythonw."""
    if sys.platform != "win32":
        return
    try:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [ctypes.c_wchar_p]
        shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
        shell32.SetCurrentProcessExplicitAppUserModelID("PII.Redactor.Workbench.v1")
    except Exception:
        pass


_AUTOSTART_REG_SUBKEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_AUTOSTART_VALUE_NAME = "PIIRedactorWorkbench"


def build_autostart_command(root: Path) -> str:
    """Build the startup command that launches into the edge island (frozen or dev)."""
    if is_frozen():
        return f'"{Path(sys.executable).resolve()}" --start-minimized'
    venv_pythonw = root / ".venv" / "Scripts" / "pythonw.exe"
    exe_path = venv_pythonw if venv_pythonw.is_file() else Path(sys.executable)
    drop_script = root / "scripts" / "pii_drop.py"
    return f'"{exe_path}" "{drop_script}" --start-minimized'


def is_autostart_enabled(*, value_name: str = _AUTOSTART_VALUE_NAME) -> bool:
    """Return True if the HKCU Windows Run entry is currently registered."""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, _AUTOSTART_REG_SUBKEY, 0, winreg.KEY_READ
        ) as key:
            val, _ = winreg.QueryValueEx(key, value_name)
            return isinstance(val, str) and bool(val.strip())
    except OSError:
        return False


def set_autostart_enabled(
    enabled: bool,
    *,
    root: Path,
    value_name: str = _AUTOSTART_VALUE_NAME,
) -> bool:
    """Enable or disable HKCU Windows autostart without requiring administrator privileges."""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, _AUTOSTART_REG_SUBKEY, 0, winreg.KEY_SET_VALUE
        ) as key:
            if enabled:
                winreg.SetValueEx(
                    key, value_name, 0, winreg.REG_SZ, build_autostart_command(root)
                )
            else:
                try:
                    winreg.DeleteValue(key, value_name)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        return False


def resolve_qml_dir() -> Path:
    """Resolve QML view directory in both frozen (_MEIPASS) and development environments."""
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass) / "pii_redactor" / "gui" / "qml"
    return Path(__file__).resolve().parent / "qml"


class _OfflineNetworkAccessManager(QNetworkAccessManager):
    """Hard-offline QNAM blocking all schemes outside file:/qrc:/image:."""

    def createRequest(  # type: ignore[override]
        self,
        op: QNetworkAccessManager.Operation,
        request: QNetworkRequest,
        outgoingData: Any = None,
    ) -> QNetworkReply:
        scheme = request.url().scheme().lower()
        if scheme not in ("file", "qrc", "image"):
            blocked_req = QNetworkRequest(QUrl())
            return super().createRequest(op, blocked_req, outgoingData)
        return super().createRequest(op, request, outgoingData)


class OfflineNetworkAccessManagerFactory(QQmlNetworkAccessManagerFactory):
    """QQmlNetworkAccessManagerFactory enforcing 100% offline QML execution."""

    def create(self, parent: QObject) -> QNetworkAccessManager:
        return _OfflineNetworkAccessManager(parent)


def run_gui(
    root: Path,
    initial_paths: list[Path] | None = None,
    *,
    start_minimized: bool = False,
    explicit_root: Path | None = None,
    pipe_name: str | None = None,
) -> int:
    """Launch or wake the single-instance PySide6-Essentials desktop workbench."""
    harden_windowless_stdio()
    _set_windows_app_user_model_id()

    if explicit_root is not None:
        runtime_paths = resolve_runtime_paths(explicit_root=explicit_root)
    elif is_frozen():
        runtime_paths = resolve_runtime_paths()
    else:
        runtime_paths = resolve_runtime_paths(explicit_root=root)

    user_settings, output_dir_fallback = load_user_settings(
        runtime_paths.data_dir,
        runtime_paths.output_dir,
    )
    runtime_paths = runtime_paths.with_output_dir(user_settings.output_dir)

    ensure_runtime_dirs(
        runtime_paths.data_dir,
        data_dir=runtime_paths.data_dir,
        output_dir=runtime_paths.output_dir,
        include_cli_dirs=False,
    )
    event_logger = install_zero_plaintext_excepthook(runtime_paths.logs_dir)
    if output_dir_fallback:
        event_logger.log_event("output_dir_fallback", error_code="ERR_RUNTIME")

    try:
        model_paths = check_models_fast(runtime_paths.models_dir)
    except ModelIntegrityError:
        event_logger.log_event("startup_error", error_code="ERR_MODEL_MISSING")
        show_native_error_box(
            "PII 离线脱敏",
            "离线模型校验失败（ERR_MODEL_MISSING）。请运行 --check-models 检查 models/ 目录。",
        )
        return 1

    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication(sys.argv[:1])
    app.setApplicationName("PII 离线脱敏")
    app.setWindowIcon(build_app_logo_icon())
    app.setStyleSheet(build_workbench_stylesheet(user_settings.glass_opacity))
    if os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen":
        app.setQuitOnLastWindowClosed(False)

    effective_pipe_name = pipe_name or default_pipe_name()
    paths_to_send = list(initial_paths or [])
    local_admin = is_user_admin()

    # Fast path outside lock (hot start)
    forwarded, remote_admin, status = SingleInstancePipe.try_forward_to_running(
        effective_pipe_name, paths_to_send, timeout_ms=_ACK_TIMEOUT_MS, is_admin=local_admin
    )
    if forwarded:
        if remote_admin != local_admin:
            show_native_error_box(
                "PII 离线脱敏",
                "已唤醒运行中的窗口。检测到权限级别不一致，"
                "受 Windows UIPI 限制跨权限拖拽可能受限。",
            )
        return 0
    if status == "ack_timeout":
        event_logger.log_event("single_instance_ack_timeout", error_code="ERR_RUNTIME")
        show_native_error_box(
            "PII 离线脱敏",
            "检测到已有窗口正在运行但未在 1.5 秒内响应，请检查已有窗口或关闭后重试。",
        )
        return 1

    # Cold-start race protection via Win32 StartupLock mutex
    startup_mutex = StartupMutex(default_startup_mutex_name(effective_pipe_name))
    startup_mutex.acquire()
    session_filter: WindowsSessionEndFilter | None = None
    try:
        forwarded, remote_admin, status = SingleInstancePipe.try_forward_to_running(
            effective_pipe_name, paths_to_send, timeout_ms=_ACK_TIMEOUT_MS, is_admin=local_admin
        )
        if forwarded:
            startup_mutex.release()
            if remote_admin != local_admin:
                show_native_error_box(
                    "PII 离线脱敏",
                    "已唤醒运行中的窗口。检测到权限级别不一致，"
                    "受 Windows UIPI 限制跨权限拖拽可能受限。",
                )
            return 0
        if status == "ack_timeout":
            startup_mutex.release()
            event_logger.log_event("single_instance_ack_timeout", error_code="ERR_RUNTIME")
            show_native_error_box(
                "PII 离线脱敏",
                "检测到已有窗口正在运行但未在 1.5 秒内响应，请检查已有窗口或关闭后重试。",
            )
            return 1

        pipe = SingleInstancePipe(pipe_name=effective_pipe_name)
        if not pipe.listen():
            forwarded, _, _ = SingleInstancePipe.try_forward_to_running(
                effective_pipe_name,
                paths_to_send,
                timeout_ms=_ACK_TIMEOUT_MS,
                is_admin=local_admin,
            )
            startup_mutex.release()
            if forwarded:
                return 0
            event_logger.log_event("single_instance_listen_failed", error_code="ERR_RUNTIME")
            show_native_error_box(
                "PII 离线脱敏",
                "单实例通信管道初始化失败，请关闭占用进程后重试。",
            )
            return 1

        from pii_redactor.gui.bridge import (
            EdgeIslandController,
            SettingsVaultBridge,
            WorkbenchController,
        )
        from pii_redactor.gui.icons import AppIconImageProvider
        from pii_redactor.gui.queue_model import QueueThumbImageProvider
        from pii_redactor.gui.win11_glass import (
            Win11GlassWindowFilter,
            apply_qquick_win11_backdrop,
            probe_rhi_or_fallback,
        )

        os.environ.setdefault("QML_DISABLE_DISK_CACHE", "1")
        dwm_supported, _gpu_active = probe_rhi_or_fallback()
        QQuickStyle.setStyle("Basic")

        workbench = WorkbenchController(
            runtime_paths=runtime_paths,
            model_paths=model_paths,
            cfg=PolicyConfig(),
            user_settings=user_settings,
            pipe=pipe,
            event_logger=event_logger,
            output_dir_fallback=output_dir_fallback,
            dwm_active=dwm_supported,
        )
        settings_vault = SettingsVaultBridge(workbench)
        island_controller = EdgeIslandController(workbench)

        engine_inst = QQmlApplicationEngine()
        engine_ref: list[QQmlApplicationEngine | None] = [engine_inst]
        offline_factory = OfflineNetworkAccessManagerFactory()
        engine_inst.setNetworkAccessManagerFactory(offline_factory)
        thumb_provider = QueueThumbImageProvider(workbench.queue_model)
        icon_provider = AppIconImageProvider()
        engine_inst.addImageProvider("queue-thumb", thumb_provider)
        engine_inst.addImageProvider("app-icon", icon_provider)

        ctx = engine_inst.rootContext()
        ctx.setContextProperty("workbench", workbench)
        ctx.setContextProperty("settingsVault", settings_vault)
        ctx.setContextProperty("islandController", island_controller)
        settings_vault.set_gc_callback(
            lambda: engine_ref[0].collectGarbage() if engine_ref[0] is not None else None
        )
        app.applicationStateChanged.connect(settings_vault.on_application_state_changed)

        glass_filter = Win11GlassWindowFilter()
        app.installNativeEventFilter(glass_filter)
        qml_dir = resolve_qml_dir()

        windows: dict[str, QQuickWindow | None] = {
            "main": None,
            "settings": None,
            "island": None,
        }
        components: list[QQmlComponent] = []

        def _register_glass_window(
            win: QQuickWindow,
            titlebar_h: int,
            exclude_rects: list[tuple[float, float, float, float]],
        ) -> None:
            _ = (titlebar_h, exclude_rects)
            # Option A: pure DirectComposition crystal translucency (no opaque DWM grey veil)
            dwm_ok = apply_qquick_win11_backdrop(win, acrylic=False)
            workbench.dwmActive = dwm_ok

        def _create_lazy_window(key: str, filename: str) -> QQuickWindow | None:
            existing = windows.get(key)
            if existing is not None:
                return existing
            cur_engine = engine_ref[0]
            if cur_engine is None:
                return None
            comp = QQmlComponent(cur_engine, QUrl.fromLocalFile(str(qml_dir / filename)))
            components.append(comp)
            obj = comp.create()
            if not isinstance(obj, QQuickWindow):
                event_logger.log_event("qml_load_failed", error_code="ERR_RUNTIME")
                return None
            obj.sceneGraphError.connect(lambda *_a: workbench.set_dwm_active(False))
            windows[key] = obj
            return obj

        def _show_main() -> None:
            island_w = windows.get("island")
            if island_w is not None:
                island_w.hide()
            main_w = _create_lazy_window("main", "MainWindow.qml")
            if main_w is None:
                return
            first_show = not main_w.isVisible()
            main_w.show()
            main_w.raise_()
            main_w.requestActivate()
            if first_show:
                _register_glass_window(main_w, 48, [(296.0, 0.0, 160.0, 48.0)])

        def _show_settings() -> None:
            dlg_w = _create_lazy_window("settings", "SettingsDialog.qml")
            if dlg_w is None:
                return
            first_show = not dlg_w.isVisible()
            dlg_w.show()
            dlg_w.raise_()
            dlg_w.requestActivate()
            if first_show:
                _register_glass_window(dlg_w, 48, [(400.0, 0.0, 56.0, 48.0)])

        def _dock_to_island() -> None:
            main_w = windows.get("main")
            if main_w is not None:
                main_w.hide()
            island_w = _create_lazy_window("island", "EdgeIslandWindow.qml")
            if island_w is None:
                return
            # NEVER apply Win11 DWM Acrylic to EdgeIslandWindow
            island_controller.snapWindowToEdge(island_w)
            island_w.show()

        hidden_before_capture: dict[str, bool] = {}

        def _before_capture() -> None:
            hidden_before_capture.clear()
            for key in ("main", "settings", "island"):
                w_obj = windows.get(key)
                was_vis = bool(w_obj is not None and w_obj.isVisible())
                hidden_before_capture[key] = was_vis
                if w_obj is not None and was_vis:
                    w_obj.hide()

        def _after_capture() -> None:
            for key in ("island", "main", "settings"):
                w_obj = windows.get(key)
                if hidden_before_capture.get(key) and w_obj is not None:
                    w_obj.show()

        teardown_done = {"flag": False}

        def _safe_teardown(_skip_prompt: bool, wait_workers: bool) -> None:
            if teardown_done["flag"]:
                return
            teardown_done["flag"] = True
            # 1. Close all QQuickWindows & unregister native filter
            for key, win_obj in list(windows.items()):
                if win_obj is not None:
                    try:
                        glass_filter.unregister_window(int(win_obj.winId()))
                        win_obj.close()
                    except RuntimeError:
                        pass
                    windows[key] = None
            # 2. Explicitly destroy QQmlApplicationEngine BEFORE stopping pool & controllers
            cur_engine = engine_ref[0]
            if cur_engine is not None:
                try:
                    cur_engine.clearComponentCache()
                except RuntimeError:
                    pass
                engine_ref[0] = None
            components.clear()
            app.processEvents()
            # 3. Stop worker pool, hotkey, tray, pipe
            workbench.shutdown_backend(wait_workers=wait_workers)
            app.removeNativeEventFilter(glass_filter)
            app.quit()

        workbench.set_capture_visibility_hooks(
            before_capture=_before_capture,
            after_capture=_after_capture,
        )
        workbench.set_teardown_callback(_safe_teardown)
        workbench.openSettingsRequested.connect(_show_settings)
        workbench.dockToIslandRequested.connect(_dock_to_island)
        workbench.restoreMainWindowRequested.connect(_show_main)

        session_filter = WindowsSessionEndFilter(
            lambda: _safe_teardown(True, False)
        )
        app.installNativeEventFilter(session_filter)

        if start_minimized and not paths_to_send:
            _dock_to_island()
        else:
            _show_main()
        if paths_to_send:
            workbench.enqueue_dropped_paths(paths_to_send)

        # Release StartupLock only after Qt event loop starts pumping pipe events
        QTimer.singleShot(0, startup_mutex.release)
        rc = int(app.exec())
        _safe_teardown(True, False)
        return rc
    finally:
        startup_mutex.release()
        if session_filter is not None:
            app.removeNativeEventFilter(session_filter)
