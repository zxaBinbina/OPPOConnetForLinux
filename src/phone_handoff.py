"""Only render a time-limited description. No raw phone event or credential is a UI command."""
import re
import time
from urllib.parse import urlsplit

from PySide6.QtCore import QObject, Property, Signal, Slot

from cast_controller import valid_app
from phone_sync import accepts

SNAPSHOT = "oplus-connectd-handoff.json"
TOKEN = re.compile("[0-9a-f]{32}")


def origin(value):
    try:
        parts = urlsplit(value)
        return (value.isascii() and parts.scheme in ("https", "http") and parts.hostname
                and "." in parts.hostname and not (parts.path or parts.query or parts.fragment)
                and not any(c in value for c in " @?#\\%")
                and (parts.port is None or 0 < parts.port <= 65535))
    except ValueError:
        return False


def rows(raw, epoch):
    entries, seen = {}, set()
    if not isinstance(raw, list) or type(epoch) is not int or len(raw) > 3:
        return entries
    now = int(time.time())
    for item in raw:
        if not isinstance(item, dict) or type(item.get("selection")) is not int or item["selection"] != epoch:
            continue
        token, kind, title = item.get("id"), item.get("kind"), item.get("title")
        package, until = item.get("package"), item.get("until")
        if (not isinstance(token, str) or not TOKEN.fullmatch(token) or token in entries
                or not isinstance(title, str) or not title.strip() or len(title) > 300 or not title.isprintable()
                or type(until) is not int or not now < until <= now + 91
                or kind not in ("app", "wifi", "web") or kind in seen
                or (kind == "wifi" and (package != "" or len(title.encode("utf-8", errors="replace")) > 32))
                or (kind != "wifi" and not valid_app(package)) or (kind == "web" and not origin(title))):
            continue
        seen.add(kind)
        entries[token] = dict(id=token, kind=kind, title=title, package=package, until=until)
    return entries


class PhoneHandoff(QObject):
    changed = Signal()

    def __init__(self, ui):
        super().__init__(ui)
        self.ui = ui
        self._items = {}
        self._consumed = set()
        self._available = False

    items = Property("QVariantList", lambda self: list(self._items.values()), notify=changed)
    available = Property(bool, lambda self: self._available, notify=changed)

    def sync(self, state):
        ui = self.ui
        available = bool(ui.connected and isinstance(state, dict) and state.get("connected") is True
                         and type(state.get("handoff_api")) is int and state["handoff_api"] == 1 and not ui.cast.game
                         and accepts(state, "handoff") and type(state.get("selection")) is int
                         and ui._active_device and str(state.get("device_id")).casefold() == ui._active_device
                         and type(ui._selection) is int and state.get("selection") == ui._selection)
        current = (rows(ui.paths.read_json(SNAPSHOT, []), ui._selection)
                   if available and ui.appRelay else {})
        self._consumed.intersection_update(current)
        for token in self._consumed:
            current.pop(token, None)
        if current != self._items or self._available != available:
            self._items, self._available = current, available
            self.changed.emit()

    @Slot(str, str, result=bool)
    def act(self, token, action):
        item = self._items.get(token)
        self.sync(self.ui.paths.read_json("oplus-connectd-state.json", {}))
        if not item or item != self._items.get(token):
            self.ui.toast.emit("接力请求已撤回或过期")
            return False
        if action != "dismiss" and action != {"wifi": "join", "web": "open", "app": "choose"}[item["kind"]]:
            return False
        # For an app handoff the user still selects a phone-advertised app
        # in the regular picker. Never execute a supplied deep link.
        if action == "choose":
            return True
        if not self.ui.command(f"handoff {token} {action}"):
            return False
        self._consumed.add(token)
        self._items.pop(token, None)
        self.changed.emit()
        if action != "dismiss":
            self.ui.toast.emit("已请求打开系统选择器" if action == "open" else "已请求连接，请查看系统网络状态")
        return True
