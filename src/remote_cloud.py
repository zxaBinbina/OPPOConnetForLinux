"""OPPO remote-desktop registration, signed REST and encrypted WS signaling.

Vendor public keys/application constants are read from the user's local official
package, never copied into the repository or emitted into diagnostics.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlencode, urlparse
import base64
import hashlib
import hmac
import json
import re
import secrets
import time
import urllib.request

from remote_protocol import ProtocolError, algorithms, Cipher, modes, padding, serialization
from cryptography.hazmat.primitives.asymmetric import padding as asymmetric_padding
from cryptography.hazmat.primitives import hashes

REGION_PATH = "/remote-desktop/pc/common/v1/region-info"
CLIENT_PATH = "/remote-desktop/pc/device/v1/generator-client-id"
CODE_PATH = "/remote-desktop/pc/device/v1/generator-code"
REGISTER_PATH = "/remote-desktop/pc/device/v1/register"
SDK_PATH = "/remote-desktop/pc/device/v1/xrk-server-addr"
NAME_PATH = "/remote-desktop/pc/device/v1/update-device-name"
WS_PATH = "/ws-remote-desktop"
MAX_CLOUD_MESSAGE = 2 * 1024 * 1024


def compact_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def private_json(path: Path, value):
    """Atomic replacement with restricted permissions from the first write."""
    import os
    import tempfile
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(compact_json(value))
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


@dataclass(frozen=True)
class CloudConfig:
    app_key: str
    secret: str = field(repr=False)
    public_pem: bytes = field(repr=False)
    version: str = "17.100.15"
    version_code: str = "261211201925"
    base_url: str = "https://remotedesktop-api-gl.allawntech.com"

    @classmethod
    def from_official_package(cls, root: Path) -> "CloudConfig":
        candidates = (root / "work/private-reverse/main/5.pretty.js",
                      root / "work/asar/background.js")
        source = next((p for p in candidates if p.is_file()), None)
        if source is None:
            raise ProtocolError("缺少官方程序的远控配置，请先准备本地解包资源")
        text = source.read_text(encoding="utf-8")

        def production(name):
            method = re.search(r"\b" + name + r"\(\)\s*\{(.*?)\}", text, re.S)
            match = method and re.search(r'isProduction\(\)\s*\?\s*["\']([^"\']+)["\']', method[1])
            if not match:
                raise ProtocolError("无法读取官方远控配置字段：" + name)
            return match[1]

        pem = ("-----BEGIN PUBLIC KEY-----\n" + production("getRsaPublicKey") +
               "\n-----END PUBLIC KEY-----\n").encode("ascii")
        serialization.load_pem_public_key(pem)
        return cls(production("getAppKey"), production("getSecret"), pem,
                   base_url=production("getWorldBaseUrl"))


def cloud_url(url: str) -> str:
    """Account headers are sent only to the recovered vendor HTTPS domains."""
    parsed = urlparse(url)
    domains = ("allawntech.com", "allawnos.com", "oppo.com", "wanyol.com")
    host = parsed.hostname or ""
    if (parsed.scheme != "https" or parsed.username or parsed.password
            or parsed.port not in (None, 443) or parsed.query or parsed.fragment
            or not any(host == domain or host.endswith("." + domain) for domain in domains)):
        raise ProtocolError("invalid remote-desktop regional endpoint")
    return url.rstrip("/")


class CloudCrypto:
    def __init__(self, config: CloudConfig):
        self.config = config
        self.public = serialization.load_pem_public_key(config.public_pem)

    def wrap(self, key: str) -> str:
        # node-forge RSA-OAEP defaults to SHA-1 / MGF1-SHA-1.
        wrapped = self.public.encrypt(key.encode("utf-8"),
                                      asymmetric_padding.OAEP(asymmetric_padding.MGF1(hashes.SHA1()),
                                                              hashes.SHA1(), None))
        return base64.b64encode(wrapped).decode("ascii")

    @staticmethod
    def encrypt(content, key: str, iv: str) -> str:
        if len(key.encode()) != 32 or len(iv.encode()) != 16:
            raise ProtocolError("invalid cloud AES key/IV")
        padder = padding.PKCS7(128).padder()
        data = compact_json(content).encode("utf-8")
        data = padder.update(data) + padder.finalize()
        encryptor = Cipher(algorithms.AES(key.encode()), modes.CBC(iv.encode())).encryptor()
        return base64.b64encode(encryptor.update(data) + encryptor.finalize()).decode("ascii")

    @staticmethod
    def decrypt(envelope: dict, key: str):
        try:
            if len(key.encode()) != 32 or len(envelope["iv"].encode()) != 16:
                raise ValueError("key/iv")
            encrypted = base64.b64decode(envelope["encryptContent"], validate=True)
            if len(encrypted) > MAX_CLOUD_MESSAGE:
                raise ValueError("length")
            decryptor = Cipher(algorithms.AES(key.encode()), modes.CBC(envelope["iv"].encode())).decryptor()
            data = decryptor.update(encrypted) + decryptor.finalize()
            unpadder = padding.PKCS7(128).unpadder()
            data = unpadder.update(data) + unpadder.finalize()
            value = json.loads(data.decode("utf-8"))
            if not isinstance(value, dict):
                raise ValueError("object")
            return value
        except (KeyError, TypeError, ValueError, UnicodeError) as error:
            raise ProtocolError("invalid encrypted cloud message") from error

    def envelope(self, content, *, key: str | None = None, include_realkey=False) -> tuple[dict, str]:
        key = key or secrets.token_hex(16)
        iv = secrets.token_hex(8)
        data = {"key": self.wrap(key), "iv": iv, "encryptContent": self.encrypt(content, key, iv)}
        if include_realkey:
            # Retain the official WS call's realkey field inside TLS.
            data = {"realkey": key, **data}
        return data, key

    def signature(self, path: str, body: str, timestamp: int, nonce: str) -> str:
        values = (self.config.app_key, str(timestamp), nonce, path, body, "null", self.config.secret)
        return hmac.new(self.config.secret.encode(), "&".join(values).encode(), hashlib.sha256).hexdigest()

    def request(self, path: str, content, extra_headers=None, *, timestamp=None, nonce=None):
        timestamp = int(time.time() * 1000) if timestamp is None else timestamp
        nonce = secrets.token_hex(3) if nonce is None else nonce
        envelope, key = self.envelope(content)
        serialized = compact_json(envelope)
        headers = {"Content-Type": "application/json;charset=utf-8", "appKey": self.config.app_key,
                   "sign": self.signature(path, serialized, timestamp, nonce),
                   "timestamp": str(timestamp), "nonce": nonce, "os": self.config.version,
                   "appVersion": self.config.version_code, **(extra_headers or {})}
        return headers, serialized.encode(), key


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def fetch_cloud(url: str, headers: dict, body: bytes) -> dict:
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    with opener.open(request, timeout=15) as response:
        data = response.read(MAX_CLOUD_MESSAGE + 1)
    if len(data) > MAX_CLOUD_MESSAGE:
        raise ProtocolError("remote API response too large")
    try:
        value = json.loads(data)
        if not isinstance(value, dict):
            raise ValueError("object")
        return value
    except (ValueError, UnicodeError) as error:
        raise ProtocolError("invalid remote API response") from error


class RemoteCloudClient:
    def __init__(self, config: CloudConfig, *, fetcher=fetch_cloud):
        self.config, self.crypto, self.fetcher = config, CloudCrypto(config), fetcher
        self.base_url = cloud_url(config.base_url)
        self.headers = {}
        self.region = "CN"
        self._receiver_payload = None

    def post(self, path: str, content: dict) -> dict:
        headers, body, key = self.crypto.request(path, content, self.headers)
        response = self.fetcher(self.base_url + path, headers, body)
        if not isinstance(response, dict):
            raise ProtocolError("invalid remote API response")
        if str(response.get("code")) != "0":
            # Do not echo arbitrary server content or credentials.
            code = str(response.get("code", "unknown"))[:32]
            raise ProtocolError("remote API rejected request (" + code + ")")
        encrypted = response.get("data")
        if isinstance(encrypted, dict) and "encryptContent" in encrypted:
            response = self.crypto.decrypt(encrypted, key)
        if str(response.get("code")) != "0" or not isinstance(response.get("data"), dict):
            raise ProtocolError("incomplete remote API response")
        return response["data"]

    def bootstrap(self, settings: dict, identity: dict, account: dict | None,
                  *, local_device_id: str, computer_name: str, receiver_ready=False) -> dict:
        user = (account or {}).get("user") or {}
        token = str((account or {}).get("token") or "")
        user_id = str(user.get("ssoId") or "")
        country = str((account or {}).get("countryCode") or "CN")
        self.headers = {"clientId": str(identity.get("deviceClientId") or "")}
        if token and user_id:
            self.headers.update(connectAccessToken=token, connectBrand=str(account.get("brand") or "Heytap"))
        routing = self.post(REGION_PATH, {"accountRegisterLocation": country if user_id else ""})
        domain = routing.get("accountRegisterDomain" if user_id else "serverDomain")
        self.region = str(routing.get("accountServerRegion" if user_id else "serverRegion") or country)
        if not isinstance(domain, str) or not domain:
            raise ProtocolError("missing regional remote API domain")
        self.base_url = cloud_url(domain if "://" in domain else "https://" + domain)
        if not identity.get("deviceClientId"):
            identity["deviceClientId"] = self.post(CLIENT_PATH, {}).get("deviceClientId", "")
        if not identity["deviceClientId"]:
            raise ProtocolError("missing computer client ID")
        self.headers["clientId"] = identity["deviceClientId"]
        context = self.region + ":" + user_id
        codes = identity.setdefault("codes", {})
        remotes = identity.setdefault("remotes", {})
        if not codes.get(context):
            codes[context] = self.post(CODE_PATH, {"deviceIdCode": "",
                                                 "deviceClientId": identity["deviceClientId"]}).get("deviceIdCode", "")
        if not codes[context]:
            raise ProtocolError("missing computer device code")
        salt = identity.setdefault("deviceIdSalt", secrets.token_hex(16))
        password = str(settings.get("password") or "")
        derived = hashlib.sha256((hashlib.sha256((password + str(codes[context])).encode()).hexdigest()
                                  + salt).encode()).hexdigest()
        payload = {"remoteDeviceId": remotes.get(context, ""), "deviceIdSalt": salt,
                   "deviceIdCode": codes[context], "deviceClientId": identity["deviceClientId"],
                   "extraInfoData": {"oafDeviceId": local_device_id, "modelId": "linux", "capabilities": "10"},
                   "deviceIdPassword": derived, "userId": user_id, "deviceType": "windows",
                   "deviceName": computer_name, "region": self.region,
                   # Do not advertise an incomplete data receiver as connectable.
                   "remoteControlSwitch": "y" if settings.get("enabled") and receiver_ready else "n",
                   "allowPasswordConnect": "y" if settings.get("allow_password") else "n",
                   "version": self.config.version}
        remotes[context] = self.post(REGISTER_PATH, payload).get("remoteDeviceId", "")
        if not remotes[context]:
            raise ProtocolError("missing registered remote device ID")
        self._receiver_payload = {**payload, "remoteDeviceId": str(remotes[context])}
        sdk = self.post(SDK_PATH, {})
        if not sdk.get("loginAddr") or not sdk.get("session"):
            raise ProtocolError("incomplete SDK bootstrap")
        return {"device_code": str(codes[context]), "remote_id": str(remotes[context]),
                "cloud_password": derived, "region": self.region, "base_url": self.base_url,
                "sdk": {"login_addr": sdk["loginAddr"], "oppo_session": sdk["session"],
                        "region_name": sdk.get("regionName", self.region)}}

    def set_receiver_ready(self, ready: bool):
        payload = self._receiver_payload
        if payload is None:
            raise ProtocolError("remote device registration required")
        switch = "y" if ready else "n"
        if payload["remoteControlSwitch"] == switch:
            return
        result = self.post(REGISTER_PATH, {**payload, "remoteControlSwitch": switch})
        if str(result.get("remoteDeviceId") or "") != payload["remoteDeviceId"]:
            raise ProtocolError("remote device identity changed during receiver update")
        payload["remoteControlSwitch"] = switch

    def websocket(self, registration: dict):
        timestamp, nonce = int(time.time() * 1000), secrets.token_hex(3)
        key = secrets.token_hex(16)
        query = {"id": registration["remote_id"], "type": "pc",
                 "sign": self.crypto.signature(WS_PATH, "", timestamp, nonce),
                 "appKey": self.config.app_key, "timestamp": timestamp, "nonce": nonce,
                 "os": self.config.version, "appVersion": self.config.version_code,
                 "wsAc": hashlib.sha256((registration["cloud_password"] + nonce).encode()).hexdigest(),
                 "wsKey": self.crypto.wrap(key), "connectAccessToken": self.headers.get("connectAccessToken", ""),
                 "connectBrand": self.headers.get("connectBrand", ""), "clientId": self.headers["clientId"]}
        return self.base_url.replace("https://", "wss://", 1) + WS_PATH + "?" + urlencode(query), key


def decode_forward(raw: str | bytes, key: str) -> tuple[str, str, dict]:
    if len(raw) > MAX_CLOUD_MESSAGE:
        raise ProtocolError("cloud message too large")
    try:
        envelope = json.loads(raw)
        if not isinstance(envelope, dict):
            raise ValueError("object")
        command = CloudCrypto.decrypt(envelope, key)
        if isinstance(command.get("body"), str):
            command["body"] = json.loads(command["body"]) if command["body"].strip() else {}
        if command.get("body") is not None and not isinstance(command["body"], dict):
            raise ValueError("body")
        return str(envelope.get("type") or ""), str(envelope.get("messageId") or ""), command
    except (ValueError, TypeError, UnicodeError) as error:
        raise ProtocolError("invalid cloud command") from error


def response_message(message_id: str, remote_id: str, *, code="200", message="success", body=None):
    return {"messageId": message_id, "remoteDeviceId": remote_id, "clientCode": str(code),
            "clientMsg": message, "body": compact_json({} if body is None else body)}
