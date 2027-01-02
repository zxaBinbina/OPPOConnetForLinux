"""Read real file lists only on the disposable compositor from test-clipboard-isolated.sh."""
import os
from pathlib import Path
import subprocess
import sys

from PySide6.QtCore import QUrl
from PySide6.QtWidgets import QApplication, QWidget
from PySide6.QtTest import QTest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from desktop_files import mime_data
from phone_paste import clipboard_urls, sources
from native_backend import NativePaths


def check_file_offers():
    home = Path.home()
    runtime = Path(os.environ["XDG_RUNTIME_DIR"])
    if not (os.environ.get("OPPO_TEST_PRIVATE_WAYLAND") == "yes"
            and os.environ.get("WAYLAND_DISPLAY") == "test-wayland"
            and home.parent == Path("/tmp") and home.name.startswith("fixture.oppo-clipboard.")
            and runtime == home / "run" and (runtime / "test-wayland").is_socket()
            and not os.environ.get("WAYLAND_SOCKET")):
        raise SystemExit("Run only via test-clipboard-isolated.sh")
    paths = NativePaths(*(home / k for k in ("config", "run", "downloads", "bin", "log")))
    a, b = paths.downloads / "样本 #1.txt", paths.downloads / "空目录"
    a.write_text("test")
    b.mkdir()
    app = QApplication(["clipboard-files", "-platform", "wayland"])
    window = QWidget()
    window.resize(240, 120)
    window.show()
    if not QTest.qWaitForWindowActive(window.windowHandle(), 3000):
        raise RuntimeError("No Wayland clipboard focus in fixture")
    clipboard = app.clipboard()
    offers = mime_data([a, b])
    gnome = "x-special/gnome-copied-files"
    for fmt, data, expected in (
        ("text/uri-list", bytes(offers.data("text/uri-list")), [a, b]),
        (gnome, b"cut\n" + bytes(QUrl.fromLocalFile(str(b)).toEncoded()), [b]),
        ("text/plain", b"file:///tmp/not-a-file-list", []),
    ):
        subprocess.run(["wl-copy", "--type", fmt], input=data, check=True, timeout=3)
        for _ in range(80):
            QTest.qWait(25)
            mime = clipboard.mimeData()
            if not mime or not mime.hasFormat(fmt):
                continue
            urls = clipboard_urls(mime)
            if not expected and not urls:
                break
            if urls and list(sources(urls, paths, 2)) == expected:
                break
        else:
            raise RuntimeError(f"Failed to read {fmt} on temporary Wayland compositor")
    if not a.is_file() or not b.is_dir():
        raise RuntimeError("Clipboard import must preserve originals")
    subprocess.run(["wl-copy", "--clear"], check=True, timeout=3)
    window.close()
    print("Wayland file offers OK (URI list, GNOME cut, plain text exclusion)")


if __name__ == "__main__":
    check_file_offers()
