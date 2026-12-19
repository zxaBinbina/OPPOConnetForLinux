"""Linux-native daemon configuration and its local control/OShare protocols."""
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
import hashlib
import ipaddress
import json
import os
import shlex
import socket
import subprocess
import uuid

PROJECT_ROOT = Path(__file__).resolve().parents[1]
QR_BASE_URL = "https://pc-assistant-cn.allawnfs.com/h5/index.html"
PHONE_ROOT = "/storage/emulated/0"
PHONE_INBOX = f"{PHONE_ROOT}/Download/OPPO Connect"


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

    @classmethod
    def default(cls) -> "NativePaths":
        suffix = hashlib.sha256(os.fsencode(PROJECT_ROOT)).hexdigest()[:10]
        runtime_root = Path(os.environ.get("XDG_RUNTIME_DIR", PROJECT_ROOT / "work"))
        download_root = command_output(["xdg-user-dir", "DOWNLOAD"])
        return cls(
            Path(os.environ.get("OPPO_CONFIG_DIR", PROJECT_ROOT / "work/native-config")),
            Path(os.environ.get("OPPO_RUNTIME_DIR", runtime_root / f"oppo-connect-{suffix}")),
            Path(os.environ.get("OPPO_DOWNLOAD_DIR", Path(download_root or Path.home() / "Downloads") / "O+Connect")),
            PROJECT_ROOT / "dist/native/oplus-connectd",
            PROJECT_ROOT / "logs/native-backend.log",
        )

    def prepare(self) -> None:
        for directory in (self.config, self.runtime):
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            directory.chmod(0o700)
        self.log.parent.mkdir(parents=True, exist_ok=True)
        if len(os.fsencode(self.runtime / "oplus-connectd-databus.sock")) >= 108:
            raise ValueError("本地套接字路径过长，请设置较短的 OPPO_RUNTIME_DIR。")

    def environment(self) -> dict[str, str]:
        return {**os.environ, "OPPO_CONFIG_DIR": str(self.config), "OPPO_RUNTIME_DIR": str(self.runtime),
                "OPPO_DOWNLOAD_DIR": str(self.downloads), "RUST_LOG": "oplus_connectd=info"}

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
                         auto_connect: bool | None = None) -> None:
        path = self.config / "config.json"
        if auto_connect is None:
            try:
                auto_connect = bool(json.loads(path.read_text()).get("Automaticdeviceconnection", True))
            except (OSError, ValueError):
                auto_connect = True
        data = {"Automaticdeviceconnection": auto_connect, "castScreenSettingMap": {"linux": {
            "peerClipboardOn": clipboard, "peerNoticeOn": notifications, "isHideNotifications": hide_details}}}
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(data, ensure_ascii=False))
        temporary.chmod(0o600)
        temporary.replace(path)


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


def file_list_request(device_id: str, path: str, page: int = 1, page_size: int = 200) -> dict:
    validate_line(path)
    if not path.startswith("/") or page < 1:
        raise ValueError("手机目录和页码无效。")
    return {"api": "file.path.list", "deviceId": device_id,
            "header": {"clientVersion": "1.0.0", "apilevel": "1"},
            "body": {"deviceId": device_id, "filePath": path, "pageNo": page, "pageSize": page_size,
                     "pageName": "sn", "sortOrder": 0, "needThumbnail": False},
            "sessionId": f"linux-{uuid.uuid4().hex}"}


def normalize_file_response(message: dict, path: str) -> list[dict]:
    status = message.get("statusCode", message.get("status", 0))
    if str(status) not in ("0", "200"):
        raise ValueError(f"手机文件接口返回 {status}：{message.get('message', message.get('msg', '请求失败'))}")
    result = message.get("result", {})
    data = result.get("data", []) if isinstance(result, dict) else result
    if isinstance(data, dict):
        data = data.get("result", data.get("list", []))
    if not isinstance(data, list):
        raise ValueError("手机返回了无法识别的文件列表。")
    normalized = []
    for item in data:
        name = str(item.get("fileName", item.get("name", "")))
        remote = str(item.get("filePath", item.get("path", ""))) or str(PurePosixPath(path) / name)
        is_dir = bool(item.get("isDir", item.get("isFolder", item.get("folder", False))))
        is_dir |= str(item.get("fileType", "")).lower() in ("files", "folder", "dir", "directory")
        if not is_dir:
            name = PurePosixPath(remote).name or name
        normalized.append({"name": name or PurePosixPath(remote).name, "path": remote, "is_dir": is_dir,
                           "size": int(item.get("fileSize", item.get("size", 0)) or 0)})
    return normalized
