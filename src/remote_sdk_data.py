"""Small DataTrans status exchange used by the phone's desktop session."""
import json
import platform
import subprocess
from uuid import uuid4

from remote_cloud import compact_json
from remote_sdk_files import MAX_FILE_SIZE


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


def desktop_status_reply(data, *, screen_locked=_screen_locked, allow_files=False, set_sound_mute=None):
    if len(data) > 8192:
        return None
    try:
        request = json.loads(data)
    except (UnicodeError, ValueError):
        return None
    if not isinstance(request, dict):
        return None
    event = request.get("dateTransEvent")
    kind = request.get("dateTransType")
    if event == "7001" and kind == "clientMute" and set_sound_mute is not None:
        body = request.get("dateTransMsgBody")
        mute = body.get("shouldMute") if isinstance(body, dict) else None
        if type(mute) is int and mute in (0, 1):
            set_sound_mute(bool(mute))
        return None
    if event != "3001":
        return None
    response_fields = {}
    if kind == "systemVersion":
        event, result_type = "3002", kind
        body = {"version": "Linux " + platform.release(), "isSupportOnekeyUnlock": False}
    elif kind == "fileNeg" and allow_files:
        offer = request.get("dateTransMsgBody")
        if not isinstance(offer, dict):
            return None
        task, count, size = (offer.get(key) for key in ("taskId", "totalFiles", "totalSize"))
        if (type(offer.get("isSend")) is not int or offer["isSend"] != 0
                or any(type(value) is not int for value in (task, count, size))
                or not 0 < task <= 0x7FFFFFFF or not 0 < count <= 0x7FFFFFFF
                or not 0 <= size <= MAX_FILE_SIZE):
            return None
        event, result_type = "3002", kind
        response_fields["isSend"] = 1000
        body = {"taskId": task, "totalFiles": 0, "totalSize": 0, "isAllPic": False, "fileSavePath": ""}
    elif kind == "privacyMode":
        event, result_type = "3002", kind
        body = {"isOpen": "0"}
    elif kind == "queryLockStatus":
        locked = screen_locked()
        if locked is None:
            return None
        event, result_type = "report", "queryLockStatusResult"
        body = {"requestId": str(uuid4()), "result": "success", "code": 0, "msg": "",
                "isLocked": locked, "isNoPasswordKnown": False, "errorCode": 0, "errorReason": ""}
    else:
        return None
    return compact_json({"dateTransEvent": event, "dateTransType": result_type, **response_fields,
                         "dateTransMsgBody": body}).encode()
