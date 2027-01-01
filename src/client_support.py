"""Manual Linux updates and user-reviewed feedback. Never send telemetry."""
from http.client import HTTPException
import json
import os
import re
import subprocess
import threading
from urllib.parse import urlencode, unquote
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

from PySide6.QtCore import QObject, Property, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices

from app_metadata import APP_VERSION
from native_backend import PROJECT_ROOT, save_private_json

REPOSITORY = "https://github.com/zxaBinbina/OPPOConnetForLinux"
LINKS = {
    "project": REPOSITORY,
    "issues": REPOSITORY + "/issues",
    "support": "https://connect.oppo.com/",
    "plan": "https://connect.oppo.com/#/user-experience-program",
}
LIMIT = 1024 * 1024
LABELS = {"connected": "设备连接", "received": "下载成功", "sent": "发送成功", "failed": "传输未完成"}


def feed(page):
    request = Request(f"{REPOSITORY}/{page}.atom", headers={"User-Agent": f"OPPO-Connect-Linux/{APP_VERSION}"})
    with urlopen(request, timeout=8) as response:
        data = response.read(LIMIT + 1)
    if len(data) > LIMIT or b"<!DOCTYPE" in data.upper():
        raise ValueError("invalid feed")
    root = ET.fromstring(data)
    if root.tag != "{http://www.w3.org/2005/Atom}feed":
        raise ValueError("invalid feed")
    return root.findall("{*}entry")


def version(tag):
    match = re.fullmatch(r"v?(\d{1,6})\.(\d{1,6})\.(\d{1,6})", tag)
    return tuple(map(int, match.groups())) if match else None


def local_git(*args):
    try:
        result = subprocess.run(["git", *args], cwd=PROJECT_ROOT, capture_output=True, timeout=3,
                                env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"})
        if not result.returncode:
            return result.stdout.decode("ascii").strip()
    except (OSError, UnicodeError, subprocess.SubprocessError):
        pass
    return None


def check_updates():
    try:
        entries = feed("releases")
        available = []
        for entry in entries:
            for node in entry.findall("{*}link"):
                raw = node.get("href", "")
                prefix = REPOSITORY + "/releases/tag/"
                if raw.startswith(prefix):
                    tag = unquote(raw[len(prefix):])
                    if version(tag):
                        available.append((version(tag), tag))
        if available:
            latest, tag = max(available)
            message = "发现新版本" if latest > version(APP_VERSION) else "最新发行版"
            return f"{message} {tag}", f"{REPOSITORY}/releases/tag/{tag}", "查看发行版"
        release = "暂无稳定发行版"
    except (OSError, ValueError, HTTPException, ET.ParseError):
        release = "发行版查询失败"
    # The project can have a public development branch before its first release.
    commits = feed("commits/master")
    def commit_id(entry):
        value = entry.findtext("{*}id", "").split("/")[-1]
        return value if re.fullmatch("[0-9a-f]{40}", value) else ""
    ids = [commit_id(entry) for entry in commits]
    if not ids or not ids[0]:
        raise ValueError("invalid commit feed")
    head, local = ids[0], local_git("rev-parse", "--verify", "HEAD")
    if local == head:
        state = "当前源码与上游一致"
    elif local and local_git("merge-base", "--is-ancestor", head, "HEAD") is not None:
        state = "本地已包含最新提交"
    elif local and local in ids:
        state = "有新提交"
    else:
        state = "上游最新提交"
    return f"{release}，{state} {head[:8]}", f"{REPOSITORY}/commit/{head}", "查看提交"


class ClientSupport(QObject):
    updateChanged = Signal()
    countersChanged = Signal()
    _completed = Signal(str, str, str)

    def __init__(self, owner):
        super().__init__(owner)
        self.ui = owner
        self._checking = False
        self._status = self._url = self._label = ""
        self._completed.connect(self._finish)
        self._file = owner.paths.config / "feedback-counts.json"
        self._counts = None
        try:
            data = json.loads(self._file.read_text())
            if isinstance(data, dict) and all(type(data.get(k)) is int and data[k] >= 0 for k in LABELS):
                self._counts = {k: data[k] for k in LABELS}
        except (OSError, ValueError, RecursionError):
            pass

    checking = Property(bool, lambda self: self._checking, notify=updateChanged)
    status = Property(str, lambda self: self._status, notify=updateChanged)
    updateLink = Property(str, lambda self: self._label, notify=updateChanged)
    countLocally = Property(bool, lambda self: self._counts is not None, notify=countersChanged)
    summary = Property(str, lambda self: "，".join(
        f"{label} {self._counts[key]} 次" for key, label in LABELS.items()) if self._counts else "", notify=countersChanged)

    @Slot()
    def check(self):
        if self._checking:
            return
        self._checking = True
        self._status, self._url, self._label = "正在查询 GitHub 公开版本…", "", ""
        self.updateChanged.emit()

        def run():
            try:
                result = check_updates()
            except (HTTPException, OSError, ValueError, ET.ParseError):
                result = ("无法获取版本信息，请检查网络", REPOSITORY, "项目主页")
            try:
                self._completed.emit(*result)
            except RuntimeError:
                pass

        threading.Thread(target=run, daemon=True, name="check-linux-version").start()

    @Slot(str, str, str)
    def _finish(self, status, url, label):
        self._status, self._url, self._label = status, url, label
        self._checking = False
        self.updateChanged.emit()

    @Slot(str)
    def open(self, key):
        url = self._url if key == "update" else LINKS.get(key)
        if url and not QDesktopServices.openUrl(QUrl(url)):
            self.ui.toast.emit("无法打开浏览器")

    @Slot(bool)
    def enableCounts(self, enable):
        try:
            if not enable:
                self._file.unlink(missing_ok=True)
                self._counts = None
            elif self._counts is None:
                counts = dict.fromkeys(LABELS, 0)
                save_private_json(self._file, counts)
                self._counts = counts
        except OSError:
            self.ui.toast.emit("无法更改本地统计设置")
        self.countersChanged.emit()

    def record(self, key):
        if not self._counts or self.ui.attach:
            return
        self._counts[key] += 1
        try:
            save_private_json(self._file, self._counts)
        except OSError:
            self.ui.toast.emit("本地使用计数未能保存")
        self.countersChanged.emit()

    @Slot(str, str, bool, result=bool)
    def feedback(self, title, body, include_counts):
        title, body = title.strip(), body.strip()
        if not title or not body or len(title) > 100 or len(body) > 600:
            return False
        details = f"Linux 客户端 {APP_VERSION}\n\n{body}"
        if include_counts and self.summary:
            details += f"\n\n本地统计\n{self.summary}"
        # This only opens a draft in the user's browser after an explicit click.
        # No account, device identifiers, file paths or logs are attached.
        params = urlencode(dict(title=title, body=details))
        return QDesktopServices.openUrl(QUrl.fromEncoded(f"{REPOSITORY}/issues/new?{params}".encode()))
