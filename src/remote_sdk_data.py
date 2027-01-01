"""Small DataTrans status exchange used by the phone's desktop session."""
import json
import platform
from uuid import uuid4

from remote_cloud import compact_json
from remote_desktop_services import lock_result
from remote_sdk_files import MAX_FILE_SIZE


def privacy_reply(active):
    return compact_json({"dateTransEvent": "3002", "dateTransType": "privacyMode",
                         "dateTransMsgBody": {"isOpen": "1" if active else "0"}}).encode()


def desktop_status_reply(data, *, screen_locked=None, allow_files=False, set_sound_mute=None,
                         request_prompt=None, desktop=None):
    if len(data) > 8192:
        return None
    try:
        request = json.loads(data)
    except (UnicodeError, ValueError, RecursionError):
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
        offer = request.get("dateTransMsgBody")
        value = offer.get("isOpen") if isinstance(offer, dict) else None
        if desktop and type(value) is int and value in (0, 1):
            if desktop.request_privacy(bool(value), 'data'):
                return None  # Reply only when KWin confirms presentation.
        return privacy_reply(desktop and desktop.privacy and desktop.privacy.active)
    elif kind in ("queryLockStatus", "quickLogin") and screen_locked is not None:
        locked = screen_locked()
        request_id = request.get("messageId")
        if not isinstance(request_id, str) or not 0 < len(request_id) <= 256:
            request_id = str(uuid4())
        if kind == "quickLogin" and locked is True and request_prompt:
            request_prompt()
        event, result_type = "report", kind + "Result"
        body = lock_result(kind.lower(), request_id, locked)
    else:
        return None
    return compact_json({"dateTransEvent": event, "dateTransType": result_type, **response_fields,
                         "dateTransMsgBody": body}).encode()
