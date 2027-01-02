#!/usr/bin/env python3
"""Original-style Qt Quick frontend; Rust backend stays a native Linux process."""
from pathlib import Path
import argparse
import fcntl
import json
import os
import signal
import socket
import sys

from PySide6.QtCore import QRect, QTimer, QUrl
from PySide6.QtGui import QCursor, QFont, QFontDatabase, QIcon
from PySide6.QtNetwork import QLocalServer
from PySide6.QtQml import QQmlApplicationEngine, qmlRegisterType
from PySide6.QtQuick import QQuickWindow
from PySide6.QtQuickControls2 import QQuickStyle
from PySide6.QtWebEngineQuick import QtWebEngineQuick
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from native_backend import NativePaths, PROJECT_ROOT, command_output, file_command, send_control
from native_controller import NativeController, independent_upload
from app_metadata import APP_ID, APP_NAME, APP_NAME_EN, APP_VERSION
from video_surface import VideoSurface


ASSETS = PROJECT_ROOT / "ui/assets"
qmlRegisterType(VideoSurface, "Oppo.Media", 1, 0, "SoftwareVideo")


def load_main_window(engine, controller, keep_in_tray=False, *, autostart=False):
    """Use the same fonts and QML context in the desktop app and offline UI checks."""
    app = QApplication.instance()
    # FFmpeg honors lower-case http_proxy for network video inputs. The
    # one-time local preview URL must never be forwarded to an HTTP proxy.
    if os.environ.get("http_proxy") or os.environ.get("HTTP_PROXY"):
        for variable in ("no_proxy", "NO_PROXY"):
            exceptions = os.environ.get(variable, os.environ.get("NO_PROXY", "")).split(",")
            if "127.0.0.1" not in exceptions:
                os.environ[variable] = ",".join(filter(None, [*exceptions, "127.0.0.1"]))
    font_name = "Noto Sans CJK SC"
    if (ASSETS / "OPPOSans.ttf").is_file():
        font_id = QFontDatabase.addApplicationFont(str(ASSETS / "OPPOSans.ttf"))
        families = QFontDatabase.applicationFontFamilies(font_id)
        if families:
            font_name = families[0]
    app.setFont(QFont(font_name, 10, QFont.Weight.Normal))
    engine.rootContext().setContextProperty("backend", controller)
    engine.rootContext().setContextProperty("officialAssets", QUrl.fromLocalFile(str(ASSETS) + "/").toString())
    engine.rootContext().setContextProperty("appFont", font_name)
    engine.rootContext().setContextProperty("productName", APP_NAME)
    engine.rootContext().setContextProperty("productNameEn", APP_NAME_EN)
    engine.rootContext().setContextProperty("productVersion", APP_VERSION)
    engine.rootContext().setContextProperty("keepInTray", keep_in_tray)
    engine.rootContext().setContextProperty("startHidden", keep_in_tray and autostart)
    engine.load(QUrl.fromLocalFile(str(PROJECT_ROOT / "ui/Main.qml")))
    if not engine.rootObjects():
        raise SystemExit("界面加载失败，请查看 QML 错误日志。")
    return engine.rootObjects()[0]


def activate_existing(paths):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(1)
        connection.connect(str(paths.runtime / "ui.sock"))
        connection.sendall(b'{"action":"show"}\n')


def send_files(paths, files):
    """Hand Dolphin selections to the same queue, pinned to the selected phone."""
    state = paths.connection_state()
    if not state.get("connected"):
        raise OSError(f"未连接到手机，请先打开{APP_NAME}并完成连接。")
    capability = state if state.get("multi_device") else paths.read_json("oplus-connectd-capabilities.json", {})
    push = state.get("multi_device") is True and independent_upload(state)
    if not push and state.get("multi_device") and state.get("management_ready") and not state.get("file_ready"):
        raise OSError("手机文件管理已连接，文件传输服务尚未就绪。请稍后重试。")
    if (not (push or capability.get("file_ready")) or capability.get("device_id") and
            str(capability.get("device_id")).casefold() != str(state.get("device_id")).casefold()):
        raise OSError("手机文件服务尚未就绪，请确认手机端已授予文件访问权限。")
    if (state.get("multi_device") or capability.get("transfer_api") == 1) and not state.get("device_id"):
        raise ValueError("请重新选择要接收文件的手机")
    if not push and capability.get("transfer_api") != 1:
        target = f"peer {state['device_id']} " if state.get("multi_device") else ""
        send_control(paths, target + file_command("put", files))
        return
    request = {"action": "send", "device": state["device_id"], "files": files}
    if "selection" in state:
        request["selection"] = state["selection"]
    payload = (json.dumps(request, ensure_ascii=False) + "\n").encode()
    if len(payload) > 1024 * 1024:
        raise ValueError("所选文件过多，请分批发送")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(5)
        connection.connect(str(paths.runtime / "ui.sock"))
        connection.sendall(payload)
        with connection.makefile("rb") as reply:
            result = json.loads(reply.readline(4096))
        if not isinstance(result, dict):
            raise ValueError("客户端响应无效")
        if not result.get("ok"):
            raise ValueError(result.get("error") or "无法加入发送队列")


def enqueue_selections(controller, request):
    files, device = request.get("files"), request.get("device")
    if (not (controller._tracked or controller.data["independentUpload"]) or not isinstance(device, str) or not device
            or "selection" in request and request["selection"] != controller._selection
            or not isinstance(files, list) or not files or not all(isinstance(f, str) for f in files)):
        raise ValueError("设备或文件列表不可用")
    controller.transfer_queue.add("导入", files, device=device.casefold())


def main():
    parser = argparse.ArgumentParser(description=APP_NAME)
    parser.add_argument("--send", nargs="+", metavar="FILE")
    parser.add_argument("--autostart", action="store_true", help="桌面登录时在系统托盘启动")
    parser.add_argument("--attach", action="store_true", help="预览界面，使用现有服务")
    parser.add_argument("--smoke-test", action="store_true")
    parser.add_argument("--screenshot", type=Path)
    parser.add_argument("--section", default="devices")
    args = parser.parse_args()
    paths = NativePaths.default()
    paths.prepare()
    if args.send:
        try:
            files = []
            for name in args.send:
                path = Path(name).expanduser()
                if path.is_symlink():
                    raise ValueError("请选择实际文件或文件夹，不能直接发送符号链接")
                files.append(str(path.resolve(strict=True)))
            send_files(paths, files)
            command_output(["notify-send", "-a", APP_NAME, "文件发送请求已提交",
                            f"已向手机发送 {len(files)} 个项目，请等待接收完成。"])
        except (OSError, ValueError) as error:
            command_output(["notify-send", "-a", APP_NAME, "文件发送请求失败", str(error)])
            raise SystemExit(str(error))
        return
    lock = None
    if not args.attach:
        lock = (paths.runtime / "client.lock").open("a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if args.autostart:
                return
            try:
                activate_existing(paths)
            except OSError:
                print("原生客户端已运行，请通过托盘打开。")
            return

    # Keep the default renderer local to this UI. Desktop apps launched by
    # the remote receiver should inherit the desktop session's settings.
    if "QT_QUICK_BACKEND" not in os.environ:
        QQuickWindow.setSceneGraphBackend("software")
    QQuickStyle.setStyle("Basic")
    QtWebEngineQuick.initialize()
    app = QApplication([sys.argv[0]])
    app.setApplicationName(APP_ID)
    app.setApplicationDisplayName(APP_NAME)
    app.setDesktopFileName(APP_ID)
    controller = NativeController(paths, attach=args.attach)
    engine = QQmlApplicationEngine()
    keep_in_tray = QSystemTrayIcon.isSystemTrayAvailable() and not args.smoke_test and not args.attach
    window = load_main_window(engine, controller, keep_in_tray, autostart=args.autostart)

    def select_section(section):
        if section == "files":
            controller.openFiles()
        else:
            window.setProperty("section", section)

    select_section(args.section)
    icon = QIcon(str(ASSETS / "logo.png")) if (ASSETS / "logo.png").is_file() else QIcon.fromTheme("smartphone")
    app.setWindowIcon(icon)
    tray = QSystemTrayIcon(icon, app)
    menu = QMenu()
    menu.addAction(f"打开{APP_NAME}", controller.showWindow.emit)
    menu.addAction("打开接收目录", controller.openDownloads)
    menu.addSeparator()
    menu.addAction("退出并停止连接", controller.exitRequested.emit)
    tray.setContextMenu(menu)
    tray.setToolTip(APP_NAME)
    def activate_tray(reason):
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            controller.showWindow.emit()
        elif reason == QSystemTrayIcon.ActivationReason.Trigger:
            anchor = tray.geometry()
            if not anchor.isValid():
                anchor = QRect(QCursor.pos(), QCursor.pos())
            screen = app.screenAt(anchor.center()) or app.primaryScreen()
            controller.trayRequested.emit(anchor, screen.availableGeometry())

    tray.activated.connect(activate_tray)
    if keep_in_tray:
        tray.show()

    server = QLocalServer(app)
    server_path = paths.runtime / (f"ui-preview-{os.getpid()}.sock" if args.attach else "ui.sock")
    QLocalServer.removeServer(str(server_path))
    server.listen(str(server_path))
    connections = []
    def new_connection():
        connection = server.nextPendingConnection()
        connections.append(connection)
        def read():
            if connection.bytesAvailable() > 1024 * 1024:
                connection.disconnectFromServer()
                return
            if not connection.canReadLine():
                return
            try:
                request = json.loads(bytes(connection.readLine()))
                if not isinstance(request, dict):
                    raise ValueError("invalid request")
                action = request.get("action")
                response = {"ok": True}
                if action == "show":
                    controller.showWindow.emit()
                elif action == "send":
                    try:
                        enqueue_selections(controller, request)
                    except (OSError, ValueError) as error:
                        response = {"ok": False, "error": str(error)}
                elif action == "toggle-cast":
                    if any(w["instance"] == request.get("instance") for w in controller.cast.windows):
                        controller.cast.toggleAll()
                elif action == "section":
                    select_section(request["value"])
                elif action == "screenshot":
                    window.grabWindow().save(request["path"])
                elif action == "appearance":
                    window.setProperty("collapsed", bool(request.get("collapsed", False)))
                elif action == "resize":
                    window.setWidth(int(request["width"]))
                    window.setHeight(int(request["height"]))
                elif action == "dialog":
                    window.setProperty("requestedDialog", request["value"])
                elif action == "click":
                    from PySide6.QtCore import QPoint, Qt
                    from PySide6.QtTest import QTest
                    QTest.mouseClick(window, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                                     QPoint(int(request["x"]), int(request["y"])))
                elif action == "state":
                    response.update(section=window.property("section"), collapsed=window.property("collapsed"),
                                    width=window.width(), height=window.height(), file_count=len(controller.files))
                elif action == "quit":
                    app.quit()
                connection.write((json.dumps(response) + "\n").encode())
                connection.flush()
                connection.disconnectFromServer()
            except (ValueError, KeyError, OSError):
                connection.disconnectFromServer()
        connection.readyRead.connect(read)
        def cleanup():
            if connection in connections:
                connections.remove(connection)
            connection.deleteLater()
        connection.disconnected.connect(cleanup)
        if connection.canReadLine():
            read()
    server.newConnection.connect(new_connection)
    session_file = paths.runtime / (f"ui-preview-session-{os.getpid()}.json" if args.attach else "ui-session.json")
    session_file.write_text(json.dumps({"pid": os.getpid(), "socket": str(server_path), "attached": args.attach}))
    session_file.chmod(0o600)

    app.aboutToQuit.connect(controller.shutdown)
    signal.signal(signal.SIGTERM, lambda *_: app.quit())
    signal.signal(signal.SIGINT, lambda *_: app.quit())
    result = {"success": False}
    def finish():
        if args.screenshot:
            args.screenshot.parent.mkdir(parents=True, exist_ok=True)
            image = window.grabWindow()
            result["screenshot_saved"] = not image.isNull() and image.save(str(args.screenshot))
        result.update(running=controller.running, connected=controller.connected, file_ready=controller.fileReady,
                      upload_ready=controller.uploadReady,
                      file_count=len(controller.files), memory_rss_mib=None)
        try:
            import psutil
            result["memory_rss_mib"] = round(psutil.Process().memory_info().rss / (1024 * 1024), 1)
        except ImportError:
            pass
        result["success"] = controller.running and bool(controller.qrUrl) and (result.get("screenshot_saved", True))
        print(json.dumps(result, ensure_ascii=False), flush=True)
        if args.smoke_test:
            app.quit()
    if args.smoke_test:
        QTimer.singleShot(6500, finish)
    elif args.screenshot:
        QTimer.singleShot(3500, finish)
    code = app.exec()
    controller.shutdown()
    server.close()
    QLocalServer.removeServer(str(server_path))
    if paths.read_json(session_file.name, {}).get("pid") == os.getpid():
        session_file.unlink(missing_ok=True)
    if args.smoke_test and not result["success"]:
        code = 1
    raise SystemExit(code)


if __name__ == "__main__":
    main()
