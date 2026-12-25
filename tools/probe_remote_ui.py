#!/usr/bin/env python3
"""Render isolated remote-control UI fixtures without phone/cloud/Portal actions."""
from pathlib import Path
import argparse
import json
import os
import sys
import tempfile
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / "src"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")
from PySide6.QtCore import QTimer, QUrl
from PySide6.QtGui import QFontDatabase
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuickControls2 import QQuickStyle
from PySide6.QtWebEngineQuick import QtWebEngineQuick
from PySide6.QtWidgets import QApplication
from app_metadata import APP_NAME, APP_NAME_EN, APP_VERSION
from native_backend import NativePaths
from native_controller import NativeController


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--width", type=int, default=1060)
    parser.add_argument("--height", type=int, default=730)
    parser.add_argument("--state", choices=["disabled", "unavailable", "ready", "active"], default="disabled")
    parser.add_argument("--screenshot", type=Path, default=root / "logs/remote-ui-offline.png")
    args = parser.parse_args()
    QQuickStyle.setStyle("Basic")
    QtWebEngineQuick.initialize()
    app = QApplication([])
    with tempfile.TemporaryDirectory(prefix="oppo-remote-ui-") as directory:
        folder = Path(directory)
        paths = NativePaths(folder / "config", folder / "run", folder / "downloads", folder / "binary", folder / "log")
        paths.prepare()
        with patch("native_controller.detect_interfaces", return_value=[]):
            controller = NativeController(paths, attach=True)
        controller.timer.stop()
        controller.data.update(computerName="Linux 电脑",
                               remoteEnabled=args.state != "disabled", remoteReady=args.state in ("ready", "active"),
                               remoteActive=args.state == "active", remoteBusy=False,
                               remoteMessage="远控接收服务尚未就绪" if args.state == "unavailable" else "",
                               remoteDeviceCode="123 456 789" if args.state in ("ready", "active") else "",
                               remotePassword="sample123", remotePeer="测试手机")
        assets = root / "dist/native-assets"
        font = "Noto Sans CJK SC"
        font_id = QFontDatabase.addApplicationFont(str(assets / "OPPOSans.ttf"))
        families = QFontDatabase.applicationFontFamilies(font_id)
        if families:
            font = families[0]
        engine = QQmlApplicationEngine()
        context = engine.rootContext()
        for name, value in {"backend": controller, "officialAssets": QUrl.fromLocalFile(str(assets) + "/").toString(),
                            "appFont": font, "productName": APP_NAME, "productNameEn": APP_NAME_EN,
                            "productVersion": APP_VERSION, "keepInTray": False}.items():
            context.setContextProperty(name, value)
        warnings = []
        engine.warnings.connect(lambda errors: warnings.extend(error.toString() for error in errors))
        engine.load(QUrl.fromLocalFile(str(root / "ui/Main.qml")))
        if not engine.rootObjects():
            raise SystemExit("QML could not load")
        window = engine.rootObjects()[0]
        window.setWidth(args.width)
        window.setHeight(args.height)
        window.setProperty("section", "remote")
        result = {}

        def finish():
            args.screenshot.parent.mkdir(parents=True, exist_ok=True)
            image = window.grabWindow()
            result.update(success=not image.isNull() and image.save(str(args.screenshot)) and not warnings,
                          fixture=args.state, width=window.width(), height=window.height(), warnings=warnings)
            app.quit()
        QTimer.singleShot(1200, finish)
        app.exec()
        controller.shutdown()
        engine.deleteLater()
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("success") else 1


if __name__ == "__main__":
    raise SystemExit(main())
