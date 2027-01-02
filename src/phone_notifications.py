"""Expose only current phone notification actions, never raw phone keys or OTPs."""
import json
import re
from phone_sync import accepts

TOKEN = re.compile(r"[0-9a-f]{32}")
SNAPSHOT = "oplus-connectd-notifs.json"


def label(value, limit):
    return value[:limit] if isinstance(value, str) else ""


def rows(data, state, enabled, hidden):
    if (not enabled or not accepts(state, "notifications") or state.get("connected") is not True
            or not isinstance(data, list)):
        return []
    selection = state.get("selection")
    modern = type(state.get("notification_api")) is int and state["notification_api"] == 2
    if modern and type(selection) is not int:
        return []
    result = []
    for raw in data[:96]:
        if not isinstance(raw, dict):
            continue
        token, kind = raw.get("token"), raw.get("kind", "common")
        if modern and (not isinstance(token, str) or not TOKEN.fullmatch(token)
                       or type(raw.get("selection")) is not int or raw["selection"] != selection):
            continue
        if kind not in ("common", "call", "code"):
            continue
        masked = hidden or raw.get("hidden") is True
        item = dict(kind=kind, app=label(raw.get("app"), 96) or "手机通知",
                    token=token if modern else "", hidden=masked,
                    title="" if masked or kind == "code" else label(raw.get("title"), 256),
                    body="" if masked else "可复制到本机剪贴板" if kind == "code" else label(raw.get("body"), 4096),
                    acted=bool(raw.get("acted")), buttons=[], templates=[], reply=False, decline=False,
                    copy=False, open=False, dismiss=modern and kind == "common")
        if modern and not masked and not item["acted"]:
            if kind == "code":
                item["copy"] = raw.get("copy") is True
            elif kind == "call" and raw.get("decline") is True:
                item["decline"] = True
                if isinstance(raw.get("templates"), list):
                    item["templates"] = [v for v in raw["templates"][:12]
                                         if isinstance(v, str) and v.strip() and len(v) <= 160]
                    if item["templates"] != raw["templates"]:
                        item["templates"] = []  # Never renumber the phone's template indices.
            elif kind == "common":
                item["open"], item["reply"] = raw.get("open") is True, raw.get("reply") is True
                if isinstance(raw.get("actions"), list):
                    item["buttons"] = [dict(id=a["id"], label=a["label"]) for a in raw["actions"][:8]
                                       if isinstance(a, dict) and isinstance(a.get("label"), str)
                                       and 0 < len(a["label"]) <= 80 and isinstance(a.get("id"), str)
                                       and re.fullmatch("[0-9]{1,19}", a["id"])]
        result.append(item)
    return result


def prepare(paths, device, selection, displayed, token, op, value, hidden):
    if not device or not token or type(selection) is not int or not TOKEN.fullmatch(token):
        return
    state = paths.read_json("oplus-connectd-state.json", {})
    if (not isinstance(state, dict) or str(state.get("device_id") or "").casefold() != device
            or state.get("selection") != selection or not state.get("multi_device")):
        return
    latest = rows(paths.read_json(SNAPSHOT, []), state, True, hidden)
    row = next((v for v in latest if v["token"] == token), None)
    if not row or row not in displayed:
        return
    if op in ("open", "copy", "decline", "dismiss"):
        if not row[op] or value or row["acted"]:
            return
    elif op == "close":
        if value:
            return
    elif op == "sms":
        if value not in {str(i) for i in range(len(row["templates"]))}:
            return
    elif op == "reply":
        value = value.strip()
        if not row["reply"] or not 1 <= len(value) <= 1000 or not value.isprintable():
            return
    elif op == "button":
        if value not in {a["id"] for a in row["buttons"]}:
            return
    else:
        return
    return "notice " + json.dumps(dict(token=token, selection=selection, op=op, value=value), ensure_ascii=False)
