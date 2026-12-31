"""Small DataTrans status exchange used by the phone's desktop session."""
import json
import platform
import subprocess
from uuid import uuid4

from remote_cloud import compact_json


def _screen_locked():
    try:
        output = subprocess.run(
            ["busctl", "--user", "call", "org.freedesktop.ScreenSaver", "/ScreenSaver",
             "org.freedesktop.ScreenSaver", "GetActive"],
            check=True, capture_output=True, timeout=.3,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return {b"b true": True, b"b false": False}.get(output)


def desktop_status_reply(data, *, screen_locked=_screen_locked):
    if len(data) > 8192:
        return None
    try:
        request = json.loads(data)
    except (UnicodeError, ValueError):
        return None
    if not isinstance(request, dict) or request.get("dateTransEvent") != "3001":
        return None
    kind = request.get("dateTransType")
    if kind == "systemVersion":
        event, result_type = "3002", kind
        body = {"version": "Linux " + platform.release(), "isSupportOnekeyUnlock": False}
    elif kind == "queryLockStatus":
        locked = screen_locked()
        if locked is None:
            return None
        event, result_type = "report", "queryLockStatusResult"
        body = {"requestId": str(uuid4()), "result": "success", "code": 0, "msg": "",
                "isLocked": locked, "isNoPasswordKnown": False, "errorCode": 0, "errorReason": ""}
    else:
        return None
    return compact_json({"dateTransEvent": event, "dateTransType": result_type,
                         "dateTransMsgBody": body}).encode()
