"""Manual Xiaobu Next entitlement and bounded streaming chat transport.

Official account headers never enter the configurable provider path. Only
public model IDs and the client application ID come from the local package.
"""
from dataclasses import dataclass, field
from functools import lru_cache
import json
import re
from urllib.parse import urlsplit
import uuid

from PySide6.QtCore import QObject, QTimer, QUrl, Signal
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest

from native_backend import PROJECT_ROOT

ADAPTOR = "https://bot-llmadaptorpcc-cn.heytapmobi.com/enduser/v1"
NEXT = "next"
LOCAL = "personal"
GATEWAY = "gateway"
MODEL = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._:/@+-]{0,127}")
TOKEN = re.compile(r"[\x21-\x7e]{1,8192}")
LOOPBACK = ("127.0.0.1", "::1", "localhost")
MAX_OUTPUT = 256 * 1024
MAX_BODY = 12 * 1024 * 1024


class ModelError(Exception):
    """Messages from this class are safe to display in the UI."""


@dataclass(frozen=True)
class Client:
    app_id: str = field(repr=False)
    models: tuple


@lru_cache(maxsize=4)
def official_client(root=PROJECT_ROOT):
    package = root / "work/windows/resources/generic-agent-ts/dist"
    try:
        cli = package / "cli.js"
        options = package / "config/default_model_options.json"
        if cli.stat().st_size > 12 * 1024 * 1024 or options.stat().st_size > 65536:
            return None
        match = re.search(rb'\bvar ENDUSER_APP_ID = "([a-zA-Z0-9._-]{6,80})";', cli.read_bytes())
        data = json.loads(options.read_text(encoding="utf-8"))
        if not match or not isinstance(data, list):
            return None
        models = []
        for item in data[:32]:
            if not isinstance(item, dict) or not MODEL.fullmatch(str(item.get("modelId", ""))):
                continue
            name = str(item.get("displayName") or item["modelId"])[:64]
            models.append((str(item["modelId"]), name))
        if models:
            return Client(match[1].decode("ascii"), tuple(models))
    except (OSError, ValueError, RecursionError):
        pass


def endpoint(base):
    """Accept HTTPS providers or a numeric/local loopback HTTP service."""
    error = ModelError("请使用 HTTPS 模型地址，或本机的 HTTP 服务地址")
    if (not isinstance(base, str) or not 1 <= len(base) <= 1024 or not base.isascii()
            or any(ord(c) < 33 or ord(c) == 127 or c in "\\?#@" for c in base)):
        raise error
    try:
        url = urlsplit(base)
        scheme, host, port = url.scheme, url.hostname, url.port
    except ValueError:
        raise error from None
    if (not host or port == 0 or not (scheme == "https" or scheme == "http" and host in LOOPBACK)
            or host == urlsplit(ADAPTOR).hostname or not re.fullmatch(r"[/a-zA-Z0-9._+-]*", url.path)
            or any(part in (".", "..") for part in url.path.split("/"))
            or not QUrl(base, QUrl.ParsingMode.StrictMode).isValid()):
        raise error
    path = base.rstrip("/")
    return path if path.endswith("/chat/completions") else path + "/chat/completions"


@dataclass(frozen=True)
class Request:
    url: str
    headers: dict = field(repr=False)
    body: bytes = field(repr=False)
    check: bool = False


def account_headers(client, session):
    if not client:
        raise ModelError("缺少小布 Next 客户端配置，请先解包官方安装包")
    if not session or session.get("countryCode") != "CN":
        raise ModelError("小布 Next 需要中国大陆 OPPO 账号")
    token = session.get("token")
    user = session.get("user")
    identity = user.get("ssoId") if isinstance(user, dict) else None
    if not all(isinstance(v, str) and TOKEN.fullmatch(v) for v in (identity, token)):
        raise ModelError("账号信息不完整，请重新登录")
    return {"Authorization": "App-Id " + client.app_id, "X-Account-Token": token,
            "X-DUID": "ANDROID_ID", "X-Heytap-Account-Device-Id": identity,
            "X-Client-Package": "com.oplus.devicespace", "Content-Type": "application/json"}


def precheck(client, session):
    return Request(ADAPTOR + "/precheck", account_headers(client, session), b"{}", True)


def completion(model, messages, *, client=None, session=None, base="", secret="", tools=None):
    if not MODEL.fullmatch(model):
        raise ModelError("模型名称无效")
    payload = dict(model=model, messages=messages, stream=True)
    if tools:
        payload["tools"] = tools
    if client is not None:
        if base or secret or model not in dict(client.models):
            raise ModelError("所选小布 Next 模型不可用")
        url = ADAPTOR + "/chat/completions"
        headers = account_headers(client, session)
        headers["recordId"] = "oppo-connect-" + str(uuid.uuid4())
        payload["extra"] = dict(aiFeature="OPPO_CONNECT_PC")
        payload["stream_options"] = dict(include_usage=True)
    elif session is None:
        url = endpoint(base)
        headers = {"Content-Type": "application/json"}
        if secret:
            if not TOKEN.fullmatch(secret):
                raise ModelError("请检查模型密钥格式")
            headers["Authorization"] = "Bearer " + secret
    else:
        raise ModelError("无法确认模型来源")
    headers["Accept"] = "text/event-stream"
    try:
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (UnicodeError, ValueError, TypeError):
        raise ModelError("请求包含不支持的内容") from None
    if len(body) > MAX_BODY:
        raise ModelError("请求过大，请减少附件或新建对话")
    return Request(url, headers, body)


def code(data):
    candidate = data.get("code")
    if candidate is None and isinstance(data.get("error"), dict):
        candidate = data["error"].get("code")
    if candidate is None:
        return None
    if isinstance(candidate, bool) or not re.fullmatch(r"-?\d{1,12}", str(candidate)):
        raise ModelError("服务返回了错误，请检查模型和账号权限")
    return int(candidate)


def service_error(business, status=200):
    if business in (-12002, -12003):
        return ModelError("当前账号未获小布 Next 使用资格")
    if business in (-12001, -12005, -12006) or status in (401, 403):
        return ModelError("服务拒绝访问，请检查登录状态或模型密钥")
    if business == -20005 or status == 429:
        return ModelError("当前用量已达上限或服务繁忙，请稍后再试")
    if status != 200:
        return ModelError(f"模型服务请求失败（HTTP {status}）")
    return ModelError("模型服务未能完成请求，请检查配置")


def decode(data):
    try:
        value = json.loads(data)
        if isinstance(value, dict):
            return value
    except (ValueError, UnicodeError, RecursionError):
        pass
    raise ModelError("未识别的模型服务响应")


def entitlement(raw, status=200):
    data = decode(raw)
    business = code(data)
    if status != 200 or business not in (None, 0) or data.get("error"):
        raise service_error(business, status)
    inner = data.get("data")
    allowed = data.get("allowed", inner.get("allowed") if isinstance(inner, dict) else None)
    if allowed is False:
        raise service_error(-12002)
    if allowed is not True:
        raise ModelError("服务未确认当前账号的使用资格")
    return True


def usage(value):
    if not isinstance(value, dict):
        return 0
    def count(*keys):
        return next((n for key in keys if type(n := value.get(key)) is int and 0 < n < 1_000_000_000), 0)
    return count("total_tokens", "totalTokens") or (
        count("prompt_tokens", "promptTokens", "input_tokens") +
        count("completion_tokens", "completionTokens", "output_tokens"))


class Stream:
    """Parse split UTF-8 SSE lines and non-streaming JSON fallbacks."""

    def __init__(self):
        self.buffer = b""
        self.length = self.received = self.tokens = 0
        self.sse = self.error = self.ended = self.finished = False
        self.calls = {}

    def _tool(self, calls):
        if not isinstance(calls, list) or len(calls) > 8:
            raise ModelError("工具请求格式有误")
        for i, fn in enumerate(calls):
            if not isinstance(fn, dict):
                raise ModelError("工具请求格式有误")
            index, parts = fn.get("index", i), fn.get("function", {})
            if type(index) is not int or not 0 <= index < 8 or not isinstance(parts, dict):
                raise ModelError("工具请求编号无效")
            call = self.calls.setdefault(index, dict(id="", name="", arguments=""))
            for name, value in [("id", fn.get("id")), ("name", parts.get("name")),
                                ("arguments", parts.get("arguments"))]:
                if value is None:
                    continue
                if not isinstance(value, str) or len(call[name]) + len(value) > (65536 if name == "arguments" else 128):
                    raise ModelError("工具参数无效或过长")
                call[name] += value

    def _parse(self, raw):
        if raw == b"[DONE]":
            self.ended = True
            return ""
        value = decode(raw)
        business = code(value)
        if self.error or business not in (None, 0) or value.get("error"):
            raise service_error(business)
        data = value.get("data", value)
        if not isinstance(data, dict):
            raise ModelError("模型响应缺少内容")
        if data is not value and (data.get("error") or code(data) not in (None, 0)):
            raise service_error(code(data))
        self.tokens = usage(data.get("usage") or value.get("usage")) or self.tokens
        choices = data.get("choices", value.get("choices"))
        if not choices:
            return ""
        if not isinstance(choices, list) or not isinstance(choices[0], dict):
            raise ModelError("模型响应格式有误")
        first = choices[0]
        block = first.get("delta") or first.get("message") or {}
        if not isinstance(block, dict):
            raise ModelError("模型响应格式有误")
        if first.get("finish_reason"):
            self.finished = True
        if block.get("tool_calls"):
            self._tool(block["tool_calls"])
        content = block.get("content") or ""
        if not isinstance(content, str):
            raise ModelError("暂不支持该模型的回复格式")
        self.length += len(content)
        if self.length > MAX_OUTPUT:
            raise ModelError("回复过长，已停止接收")
        return content

    def feed(self, chunk, end=False):
        self.received += len(chunk)
        if self.received > 16 * 1024 * 1024:
            raise ModelError("回复超出大小限制")
        self.buffer += chunk
        if not self.sse and self.buffer.lstrip().startswith((b"data:", b"event:", b":", b"id:", b"retry:")):
            self.sse = True
        if not self.sse:
            if len(self.buffer) > MAX_OUTPUT * 5:
                raise ModelError("回复过长")
            if end:
                text = self._parse(self.buffer)
                if not self.length and not self.calls:
                    raise ModelError("服务没有返回可显示的内容")
                return text
            return ""
        lines = self.buffer.split(b"\n")
        self.buffer = b"" if end else lines.pop()
        if len(self.buffer) > MAX_OUTPUT * 5:
            raise ModelError("流式消息过长")
        result = []
        for line in lines:
            if self.ended:
                break
            line = line.strip()
            if line.startswith(b"event:"):
                self.error = line[6:].strip() == b"error"
            elif line.startswith(b"data:"):
                raw = line[5:].strip()
                if raw:
                    result.append(self._parse(raw))
                    self.error = False
        if end and not (self.ended or self.finished):
            raise ModelError("回复中断，已保留已接收的内容")
        if end and not self.length and not self.calls:
            raise ModelError("服务没有返回可显示的内容")
        return "".join(result)


class Transport(QObject):
    """One request at a time. Cancellation invalidates all late callbacks."""
    chunk = Signal(str, str)
    completed = Signal(str, int, object)
    failed = Signal(str, str)

    def __init__(self, parent):
        super().__init__(parent)
        self.manager = QNetworkAccessManager(self)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(lambda: self._finish("等待模型响应超时"))
        self.reply = None
        self.stream = Stream()
        self.tag = ""

    def submit(self, tag, data):
        if self.reply is not None:
            raise ModelError("请先结束当前请求")
        request = QNetworkRequest(QUrl(data.url))
        for name, value in data.headers.items():
            request.setRawHeader(name.encode("ascii"), value.encode("ascii"))
        attrs = QNetworkRequest.Attribute
        request.setAttribute(attrs.RedirectPolicyAttribute, QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        for attr in (attrs.CookieLoadControlAttribute, attrs.CookieSaveControlAttribute, attrs.AuthenticationReuseAttribute):
            request.setAttribute(attr, QNetworkRequest.LoadControl.Manual)
        request.setAttribute(attrs.CacheSaveControlAttribute, False)
        self.tag, self.stream, self.check = tag, Stream(), data.check
        self.reply = reply = self.manager.post(request, data.body)
        reply.setReadBufferSize(2 * 1024 * 1024)
        reply.readyRead.connect(lambda: self._read(reply))
        reply.finished.connect(lambda: self._read(reply, True))
        self.timer.start(15000 if data.check else 90000)

    def _read(self, reply, end=False):
        if reply is not self.reply:
            return
        status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute) or 0
        try:
            data = bytes(reply.readAll())
            if status != 200 or self.check:
                self.stream.buffer += data
                if len(self.stream.buffer) > 65536:
                    raise ModelError("服务响应过长")
                if not end:
                    return
                if not status:
                    raise ModelError("无法连接模型服务，请检查网络与地址")
                if status != 200:
                    try:
                        business = code(decode(self.stream.buffer))
                    except ModelError:
                        business = None
                    raise service_error(business, status)
                entitlement(self.stream.buffer, status)
            else:
                text = self.stream.feed(data, end)
                if text:
                    self.chunk.emit(self.tag, text)
                if not end or self.reply is not reply:
                    if self.reply is reply:
                        self.timer.start(90000)
                    return
            if reply.error() != QNetworkReply.NetworkError.NoError:
                raise ModelError("传输中断，请检查连接")
            self._finish()
        except ModelError as error:
            self._finish(str(error))

    def _finish(self, error=None):
        if self.reply is None:
            return
        tag, stream = self.tag, self.stream
        self.cancel()
        if error:
            self.failed.emit(tag, error)
        else:
            self.completed.emit(tag, stream.tokens, list(stream.calls.values()))

    def cancel(self):
        self.timer.stop()
        reply, self.reply = self.reply, None
        self.tag, self.stream = "", Stream()
        if reply is not None:
            if reply.isRunning():
                reply.abort()
            reply.deleteLater()
