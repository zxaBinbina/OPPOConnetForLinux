"""Linux-native daemon configuration and its local control/OShare protocols."""
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path, PurePosixPath
import hashlib
import ipaddress
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import tempfile
import uuid

PROJECT_ROOT = Path(__file__).resolve().parents[1]
QR_BASE_URL = "https://pc-assistant-cn.allawnfs.com/h5/index.html"
PHONE_ROOT = "/storage/emulated/0"
PHONE_INBOX = f"{PHONE_ROOT}/Download/OPPO Connect"
DOWNLOAD_SETTING = "download-directory.json"


def verified_version(state):
    """Version 1 allowed one LAN file. V2 can also bind a folder or a USB link."""
    version = state.get("verified_download_api")
    if type(version) is not int or state.get("management_ready") is not True or state.get("file_ready") is not False:
        return 0
    if state.get("transport") == "lan" and version == 1:
        return 1
    return 2 if state.get("transport") in ("lan", "usb") and version == 2 else 0


def independent_upload(state):
    """Available only on sessions advertising a separate desktop listener."""
    value = state.get("upload_api")
    return type(value) is int and value == 1 and verified_version(state) == 2


def save_private_json(path: Path, data) -> None:
    fd, temporary = tempfile.mkstemp(prefix=path.stem + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def valid_download_directory(name):
    return (isinstance(name, str) and name.startswith("/") and ".." not in Path(name).parts
            and not any(ord(c) < 32 for c in name))


def private_directories():
    """Find the app's private paths without starting desktop helpers."""
    suffix = hashlib.sha256(os.fsencode(PROJECT_ROOT)).hexdigest()[:10]
    runtime_root = Path(os.environ.get("XDG_RUNTIME_DIR", PROJECT_ROOT / "work"))
    return (Path(os.environ.get("OPPO_CONFIG_DIR", PROJECT_ROOT / "work/native-config")),
            Path(os.environ.get("OPPO_RUNTIME_DIR", runtime_root / f"oppo-connect-{suffix}")))


@dataclass(frozen=True)
class LanInterface:
    name: str
    address: str
    prefix: int
    kind: str = "ethernet"
    ssid: str = ""


def physical_interfaces(addresses: list, kinds: dict | None = None) -> list[LanInterface]:
    """Select reachable physical IPv4 interfaces; never advertise a VPN/TUN IP."""
    kinds = kinds or {}
    result = []
    virtual_prefixes = ("lo", "tun", "tap", "wg", "docker", "veth", "virbr", "br-", "tailscale")
    excluded = (ipaddress.ip_network("198.18.0.0/15"), ipaddress.ip_network("169.254.0.0/16"))
    for interface in addresses:
        name = interface.get("ifname", "")
        flags = interface.get("flags", [])
        kind = kinds.get(name, "wifi" if name.startswith("wl") else "ethernet")
        if "UP" not in flags or "POINTOPOINT" in flags or name.startswith(virtual_prefixes):
            continue
        if kind not in ("wifi", "ethernet", "802-11-wireless", "802-3-ethernet"):
            continue
        for address in interface.get("addr_info", []):
            if address.get("family") != "inet" or address.get("scope") != "global":
                continue
            try:
                ip = ipaddress.ip_address(address["local"])
            except (ValueError, KeyError):
                continue
            if ip.is_loopback or ip.is_unspecified or ip.is_multicast or any(ip in net for net in excluded):
                continue
            result.append(LanInterface(name, str(ip), int(address.get("prefixlen", 24)), kind))
    return sorted(result, key=lambda item: (item.kind not in ("wifi", "802-11-wireless"), item.name))


def command_output(arguments: list[str]) -> str:
    try:
        return subprocess.run(arguments, check=True, capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def detect_interfaces() -> list[LanInterface]:
    kinds = {}
    for line in command_output(["nmcli", "-t", "-f", "DEVICE,TYPE", "device", "status"]).splitlines():
        if ":" in line:
            name, kind = line.split(":", 1)
            kinds[name] = kind
    try:
        addresses = json.loads(command_output(["ip", "-j", "-4", "address", "show"]))
    except ValueError:
        addresses = []
    interfaces = []
    for item in physical_interfaces(addresses, kinds):
        ssid = ""
        if item.kind in ("wifi", "802-11-wireless"):
            output = command_output(["nmcli", "-t", "--escape", "no", "-f", "ACTIVE,SSID", "device",
                                     "wifi", "list", "ifname", item.name, "--rescan", "no"])
            ssid = next((line.split(":", 1)[1] for line in output.splitlines() if line.startswith("yes:")), "")
        interfaces.append(LanInterface(item.name, item.address, item.prefix, item.kind, ssid))
    return interfaces


@dataclass(frozen=True)
class NativePaths:
    config: Path
    runtime: Path
    downloads: Path
    binary: Path
    log: Path
    download_override: bool = False

    @classmethod
    def default(cls) -> "NativePaths":
        config, runtime = private_directories()
        override = os.environ.get("OPPO_DOWNLOAD_DIR")
        folder = override or os.environ.get("OPPO_DEFAULT_DOWNLOAD_DIR")
        if not folder:
            folder = Path(command_output(["xdg-user-dir", "DOWNLOAD"]) or Path.home() / "Downloads") / "O+Connect"
        paths = cls(
            config, runtime, Path(folder).absolute(),
            PROJECT_ROOT / "dist/native/oplus-connectd",
            PROJECT_ROOT / "logs/native-backend.log",
            download_override=bool(override),
        )
        return replace(paths, downloads=paths.current_downloads())

    def current_downloads(self) -> Path:
        if not self.download_override:
            try:
                name = json.loads((self.config / DOWNLOAD_SETTING).read_text(encoding="utf-8"))
                if valid_download_directory(name):
                    return Path(name)
            except (OSError, ValueError, RecursionError):
                pass
        return self.downloads

    def with_downloads(self, directory: Path) -> "NativePaths":
        if self.download_override:
            raise ValueError("接收目录由 OPPO_DOWNLOAD_DIR 指定")
        if not directory.is_absolute():
            raise ValueError("请选择本地文件夹")
        directory = directory.resolve(strict=True)
        if not valid_download_directory(str(directory)) or not directory.is_dir():
            raise ValueError("请选择有效的接收文件夹")
        # Validate actual writability before replacing the last known-good path.
        with tempfile.NamedTemporaryFile(dir=directory, prefix=".oppo-write-"):
            pass
        save_private_json(self.config / DOWNLOAD_SETTING, str(directory))
        return replace(self, downloads=directory)

    def prepare(self) -> None:
        for directory in (self.config, self.runtime):
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            directory.chmod(0o700)
        self.log.parent.mkdir(parents=True, exist_ok=True)
        if len(os.fsencode(self.runtime / "oplus-connectd-databus.sock")) >= 108:
            raise ValueError("本地套接字路径过长，请设置较短的 OPPO_RUNTIME_DIR。")

    def environment(self) -> dict[str, str]:
        env = {**os.environ, "OPPO_CONFIG_DIR": str(self.config), "OPPO_RUNTIME_DIR": str(self.runtime),
               "RUST_LOG": "oplus_connectd=info"}
        # Explicit overrides stay fixed. For ordinary starts, downstream workers
        # read the setting again at the start of each new receive operation.
        env.pop("OPPO_DOWNLOAD_DIR", None)
        env["OPPO_DOWNLOAD_DIR" if self.download_override else "OPPO_DEFAULT_DOWNLOAD_DIR"] = str(self.downloads)
        tools = PROJECT_ROOT / "work/android-platform-tools/platform-tools"
        if not shutil.which("adb") and (tools / "adb").is_file() and os.access(tools / "adb", os.X_OK):
            env["PATH"] = os.pathsep.join((env.get("PATH") or os.defpath, str(tools)))
        server = PROJECT_ROOT / "work/cast-tools/scrcpy-server-v5.2"
        if server.is_file():
            env.setdefault("OPPO_SCRCPY_SERVER", str(server))
        return env

    def arguments(self, interface: LanInterface, name: str) -> list[str]:
        return ["--ip", interface.address, "--ssid", interface.ssid, "--name", name,
                "--ctl-sock", str(self.runtime / "oplus-connectd.sock"), "--base-url", QR_BASE_URL]

    def read_json(self, name: str, fallback=None):
        try:
            return json.loads((self.runtime / name).read_text())
        except (OSError, ValueError):
            return fallback

    def backend_available(self) -> bool:
        """A socket file left by an exited daemon is not a live connection."""
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(.2)
                connection.connect(str(self.runtime / "oplus-connectd.sock"))
            return True
        except OSError:
            return False

    def connection_state(self) -> dict:
        if not self.backend_available():
            return {"connected": False, "backend_running": False}
        return {**self.read_json("oplus-connectd-state.json", {}), "backend_running": True}

    def client_alive(self) -> bool:
        session = self.read_json("ui-session.json", {})
        try:
            arguments = Path(f"/proc/{int(session['pid'])}/cmdline").read_bytes().split(b"\0")
            return os.fsencode(PROJECT_ROOT / "src/quick_client.py") in arguments
        except (OSError, KeyError, ValueError, TypeError):
            return False

    def save_preferences(self, *, clipboard: bool, notifications: bool, hide_details: bool = False,
                         hide_while_sharing: bool | None = None,
                         rich_clipboard: bool | None = None, app_relay: bool | None = None,
                         image_clipboard: bool | None = None,
                         auto_connect: bool | None = None, file_reminders: bool | None = None) -> None:
        path = self.config / "config.json"
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        for key, setting in (("Automaticdeviceconnection", auto_connect), ("Newfilereminder", file_reminders)):
            data[key] = setting if setting is not None else data.get(key) is not False
        if not isinstance(data.get("castScreenSettingMap"), dict):
            data["castScreenSettingMap"] = {}
        devices = data["castScreenSettingMap"]
        if not isinstance(devices.get("linux"), dict):
            devices["linux"] = {}
        devices["linux"].update(peerClipboardOn=clipboard, peerNoticeOn=notifications,
                                isHideNotifications=hide_details)
        if hide_while_sharing is not None:
            devices["linux"]["hideNotificationsWhileSharing"] = hide_while_sharing
        if app_relay is not None:
            data["AppRelay"] = app_relay
        if rich_clipboard is not None:
            devices["linux"]["richClipboard"] = rich_clipboard
        if image_clipboard is not None:
            devices["linux"]["imageClipboard"] = image_clipboard
        save_private_json(path, data)


def validate_line(value: str) -> str:
    if not value or any(character in value for character in "\r\n\0"):
        raise ValueError("参数不能为空，也不能包含换行或空字符。")
    return value


def file_command(verb: str, paths: list[str]) -> str:
    if verb not in ("get", "put") or not paths:
        raise ValueError("传输命令或文件列表无效。")
    return f"{verb} " + " ".join(shlex.quote(validate_line(str(path))) for path in paths)


def edit_upload_command(local_path: str, remote_path: str) -> str:
    local = validate_line(str(local_path))
    remote = validate_line(str(remote_path))
    if not remote.startswith("/"):
        raise ValueError("手机目标路径必须为绝对路径。")
    return f"put_edit {shlex.quote(local)} {shlex.quote(remote)}"


def send_control(paths: NativePaths, command: str) -> None:
    data = (validate_line(command) + "\n").encode()
    if len(data) > 64 * 1024:
        raise ValueError("传输列表过长，请分批发送。")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(1)
        connection.connect(str(paths.runtime / "oplus-connectd.sock"))
        connection.sendall(data)


FILE_SOURCES = {
    512: "com.tencent.mm", 513: "com.tencent.mobileqq", 514: "com.whatsapp",
    515: "com.facebook.orca", 516: "com.bbm", 517: "jp.naver.line.android",
    518: "com.zing.zalo", 519: "org.telegram.messenger", 520: "org.telegram.plus",
    521: "com.imo.android.imoim",
}
FILE_CATEGORIES = {2048, 1, 4, 2, 3, 32, 16, 64, 1004, 1005, 256, 1001, 2050, *FILE_SOURCES}
SOURCE_PACKAGE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+")
FILE_PAGE_SIZE = 200
ALBUM_DOWNLOAD = "保存相册"


def album_download_ready(state):
    return (state.get("file_ready") is True and type(state.get("transfer_api")) is int and state["transfer_api"] == 1
            and type(state.get("album_download_api")) is int and state["album_download_api"] == 1)


def album_directory(key):
    """Map a MediaStore relative bucket to one shared internal directory."""
    if not isinstance(key, str) or not key:
        return ""
    relative = key.removeprefix(PHONE_ROOT + "/").removesuffix("/")
    parts = relative.split("/")
    if (len(parts) > 128 or "\\" in relative or not relative.isprintable()
            or any(not part or part.startswith(".") or len(part.encode("utf-8", "replace")) > 255 for part in parts)
            or tuple(s.casefold() for s in parts[:2]) in (("android", "data"), ("android", "obb"))):
        return ""
    path = f"{PHONE_ROOT}/{relative}"
    return path if len(path.encode("utf-8", "replace")) < 4096 else ""


def album_cover(root, path):
    if not root or not isinstance(path, str) or not path or not path.isprintable() or "\\" in path:
        return ""
    parent, _, name = path.rpartition("/")
    if (parent != root and not (root == PHONE_ROOT + "/Pictures/Screenshots"
                                and parent == PHONE_ROOT + "/DCIM/Screenshots")):
        return ""
    return path if name and not name.startswith(".") and len(path.encode("utf-8", "replace")) < 4096 else ""


def file_list_request(device_id: str, path: str, page: int = 1, page_size: int = FILE_PAGE_SIZE,
                      *, category: int = 0, bucket: str = "", sort_order: int = 0, source_package: str = "") -> dict:
    validate_line(path)
    if not path.startswith("/") or ".." in PurePosixPath(path).parts or page < 1 or page_size < 1:
        raise ValueError("手机目录和页码无效。")
    if source_package:
        if (type(category) is not int or not 10000 <= category < 2**31 or bucket
                or not isinstance(source_package, str) or len(source_package) > 255
                or not SOURCE_PACKAGE.fullmatch(source_package)):
            raise ValueError("手机文件来源无效。")
    elif (category and category not in FILE_CATEGORIES) or (bucket and category != 1):
        raise ValueError("手机文件分类无效。")
    api = "file.path.list"
    body = {"deviceId": device_id, "pageNo": page, "pageSize": page_size,
            "pageName": category or "sn", "sortOrder": sort_order, "needThumbnail": False}
    if not category:
        body["filePath"] = path
    else:
        api = "file.category.query"
        if bucket:
            api = "album.set"
            body["bucketKey"] = bucket
        elif category in FILE_SOURCES or source_package:
            body.update(categoryId=512, categoryName=source_package or FILE_SOURCES[category])
        else:
            # The desktop's recent-files tab (2048) asks for category 2049.
            body["categoryId"] = 2049 if category == 2048 else category
    return {"api": api, "deviceId": device_id,
            "header": {"clientVersion": "1.0.0", "apilevel": "1"},
            "body": body,
            "sessionId": f"linux-{uuid.uuid4().hex}"}


def file_response_rows(message: dict) -> list[dict]:
    status = message.get("statusCode", message.get("status", 0))
    if str(status) not in ("0", "200"):
        raise ValueError(f"手机文件接口返回 {status}：{message.get('message', message.get('msg', '请求失败'))}")
    result = message.get("result", {})
    if isinstance(result, dict) and str(result.get("code", 200)) not in ("0", "200"):
        raise ValueError(str(result.get("message") or "手机未能读取此分类，请尝试“全部文件”"))
    data = result.get("data", []) if isinstance(result, dict) else result
    if isinstance(data, dict):
        data = data.get("result", data.get("list", []))
    if not isinstance(data, list):
        raise ValueError("手机返回了无法识别的文件列表。")
    return data


def listing_position(message, requested, count):
    """ColorOS may clamp a page request to the last existing page."""
    result = message.get("result")
    data = result.get("data") if isinstance(result, dict) else None
    if isinstance(data, dict):
        actual, total = data.get("pageNo"), data.get("total")
        if type(actual) is int and 1 <= actual <= requested:
            requested = actual
        start = (requested - 1) * FILE_PAGE_SIZE
        if type(total) is int and start + count <= total < 2**31:
            return requested, start + count < total and count >= FILE_PAGE_SIZE
    return requested, count >= FILE_PAGE_SIZE


def normalize_file_response(message: dict, path: str, *, recycle_bin: bool = False) -> list[dict]:
    data = file_response_rows(message)
    normalized = []
    for item in data:
        if not isinstance(item, dict):
            raise ValueError("手机返回了无法识别的文件信息。")
        name = str(item.get("fileName") or item.get("name") or "")
        album = str(item.get("bucketName") or "") if not name else ""
        remote = str(item.get("filePath") or item.get("path") or "")
        extra = {}
        if album:
            key = item.get("key")
            root = album_directory(key)
            count = item.get("count")
            remote = root or PHONE_ROOT
            extra = dict(albumRoot=root, cover=album_cover(root, item.get("coverPath")),
                         photoCount=count if type(count) is int and 0 <= count < 2**31 else -1)
        if not (album or name or remote):
            raise ValueError("手机返回的文件缺少名称和路径。")
        remote = validate_line(remote or str(PurePosixPath(path) / name))
        if ".." in PurePosixPath(remote).parts:
            raise ValueError("手机文件路径无效。")
        modified = str(item.get("lastModifyDate") or item.get("dataModified") or item.get("lastModified")
                       or item.get("dateModified") or "")
        timestamp = 0
        if modified.isdecimal() and len(modified) in (10, 13):
            timestamp = int(modified) / (1000 if len(modified) == 13 else 1)
            modified = datetime.fromtimestamp(timestamp).strftime("%Y/%m/%d %H:%M")
        elif len(modified) in (16, 19):
            try:
                timestamp = datetime.fromisoformat(modified.replace("/", "-")).timestamp()
            except (OverflowError, OSError, ValueError):
                pass
            # FileManager.WebFileBean carries milliseconds next to a
            # minute-only phone-local label. Retain the label for display and
            # use the precise value for ordering, thumbnails and local copies.
            millis = str(item.get("dataModified") or "")
            if len(modified) == 16 and timestamp:
                if millis.isdecimal() and len(millis) in (10, 13):
                    timestamp = int(millis) / (1000 if len(millis) == 13 else 1)
                else:
                    extra["minuteOnly"] = True
        is_dir = bool(item.get("isDir", item.get("isFolder", item.get("folder", False))))
        is_dir |= str(item.get("fileType", "")).lower() in ("files", "folder", "dir", "directory")
        recycle_id = item.get("recycleId", item.get("id"))
        if recycle_bin:
            # OShare 17.20 uses the original numeric fileId as recycleId.
            # Keep the opaque on-disk recycler path for purge, never for display.
            if recycle_id is None:
                recycle_id = item.get("fileId")
            stored = PurePosixPath(remote).name
            prefix, _, original = stored.removesuffix("_temp").partition("_")
            if prefix.removeprefix("-").isdecimal() and original and stored.endswith("_temp"):
                name = original
            else:
                name = PurePosixPath(name).name or stored
        elif not is_dir:
            name = PurePosixPath(remote).name or name
        try:
            size = int(item.get("fileSize", item.get("size", 0)) or 0)
        except (TypeError, ValueError, OverflowError) as error:
            raise ValueError("手机返回的文件大小无效。") from error
        if not 0 <= size < 2**64 or not remote.startswith("/"):
            raise ValueError("手机文件路径或大小无效。")
        normalized.append({"name": album or name or PurePosixPath(remote).name, "path": remote,
                           "file_id": str(item.get("fileId") or "thum"),
                           "recycleId": recycle_id,
                           "bucket": str(item.get("key") or item.get("bucketId") or album) if album else "",
                           "modified": modified, "mtime": timestamp,
                           "is_dir": is_dir or bool(album), "size": size, **extra})
    return normalized
