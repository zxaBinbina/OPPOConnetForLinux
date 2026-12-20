"""OPPO / Heytap account OAuth exchange & token persistence for cloud notes sync."""
from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse
import hashlib
import json
import time
import urllib.error
import urllib.request

APP_VERSION = "17.100.15"
APP_VERSION_CODE = "261211201925"
ACCESS_KEY = "pc-assistant-client"
HEYTAP_APP_KEY = "8Bn4FenJAasH23ziynsS2u"
HEYTAP_ACCESS_SECRET = "929er8595lvg3aP8612xqem16yo1npfj71169746xze943u0lkyf6d521b7d7ou6f"

DOMESTIC_NOTES_URL = f"https://owork-api-cn.oppo.com/desknote/index.html?version={APP_VERSION_CODE}"
OFFICIAL_CALLBACK_URL = "https://pcassistant-account-gl.oppo.com/html/logonBack.html"


def build_login_host_html() -> str:
    """Build local host HTML matching official `views/login/index.vue` using Heytap account_web_sdk."""
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>OPPO 账号登录</title>
  <style>
    html, body {{
      margin: 0; padding: 0; width: 100%; height: 100%;
      background: #f5f6f8; font-family: "OPPOSans", "Noto Sans CJK SC", sans-serif;
      display: flex; align-items: center; justify-content: center;
    }}
    #status {{ color: #666; font-size: 14px; text-align: center; }}
  </style>
  <script src="https://id.heytap.com/packages/account_web_sdk/index.umd.js"></script>
</head>
<body>
  <div id="status">正在加载欢太 / OPPO 账号登录组件...</div>
  <script>
    (function() {{
      function notify(state, msg, countryCode) {{
        if (window.jsFun && typeof window.jsFun.doAction === 'function') {{
          window.jsFun.doAction(state, msg, countryCode || 'CN');
        }}
      }}
      function start() {{
        const AccountClient = window.account_web_sdk;
        if (!AccountClient) {{
          document.getElementById('status').innerText = '登录组件加载失败，请重新加载后重试。';
          notify(4, 'websdk load fail', 'CN');
          return;
        }}
        try {{
          const sdk = new AccountClient({{
            brand: AccountClient.supportBrand.heytap,
            environment: 'prod',
            enableLog: true,
            timeout: 20000
          }});
          sdk.loginPopper({{
            bizAppKey: {json.dumps(HEYTAP_APP_KEY)},
            callbackUrl: {json.dumps(OFFICIAL_CALLBACK_URL)},
            language: 'zh-CN',
            onSuccess(code, countryCode) {{
              document.getElementById('status').innerText = '已登录，正在完成账号登录...';
              notify(1, String(code || ''), String(countryCode || 'CN'));
            }},
            onCancel() {{
              document.getElementById('status').innerText = '已取消登录，可关闭并重新打开登录页面。';
              notify(2, 'user cancel', 'CN');
            }},
            onCreate() {{
              document.getElementById('status').innerText = '';
              notify(3, 'load completed', 'CN');
            }}
          }});
        }} catch (err) {{
          document.getElementById('status').innerText = '拉起登录界面失败：' + err;
          notify(4, String(err), 'CN');
        }}
      }}
      if (document.readyState === 'complete') start();
      else window.addEventListener('load', start);
    }})();
  </script>
</body>
</html>
"""


def sign_request(prefix: str, api_path: str, timestamp_ms: int, secret: str = HEYTAP_ACCESS_SECRET) -> str:
    """Compute SHA-256 request signature matching official O+ Connect accountWebApi."""
    raw = f"{prefix}&get&{api_path}&{timestamp_ms}&{secret}".lower()
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def parse_logon_callback(url: str) -> tuple[str, str] | None:
    """Extract `(code, countryCode)` from official logonBack.html callback URLs."""
    parsed = urlparse(url)
    if "logonback.html" not in parsed.path.lower():
        return None
    query = parse_qs(parsed.query)
    codes = query.get("code")
    if not codes or not codes[0].strip():
        return None
    country = (query.get("countryCode") or ["CN"])[0].strip() or "CN"
    return codes[0].strip(), country


def resolve_account_endpoint(country_code: str | None) -> tuple[str, str]:
    code = (country_code or "CN").upper()
    if code == "CN":
        return "pcassistant-account-cn.oppo.com", "/heytap"
    if code == "IN":
        return "pc-assistant-in.allawnos.com", "/heytap"
    if code == "US":
        return "pc-assistant-us.allawnos.com", "/heytap"
    return "pcassistant-account-gl.oppo.com", ""


def _http_get_json(url: str, headers: dict[str, str], timeout: float = 15.0) -> dict:
    request = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        if response.status < 200 or response.status >= 300:
            raise RuntimeError(f"账号服务返回异常状态码：{response.status}")
        body = response.read().decode("utf-8", errors="replace")
        data = json.loads(body)
        if not isinstance(data, dict):
            raise RuntimeError("账号服务返回了非 JSON 对象")
        return data


def _extract_user_summary(user_detail: dict | None) -> dict:
    if not isinstance(user_detail, dict):
        return {}
    avatar = user_detail.get("avatar")
    if isinstance(avatar, dict):
        avatar = avatar.get("default") or avatar.get("personalizationDefault") or ""
    return {
        "userName": str(user_detail.get("userName") or ""),
        "accountName": str(user_detail.get("accountName") or ""),
        "ssoId": str(user_detail.get("userId") or ""),
        "maskMobile": str(user_detail.get("maskMobile") or ""),
        "maskEmail": str(user_detail.get("maskEmail") or ""),
        "country": str(user_detail.get("country") or "CN"),
        "avatar": str(avatar or ""),
    }


def exchange_code(code: str, country_code: str = "CN", *, timestamp_ms: int | None = None,
                  fetcher=_http_get_json) -> dict:
    """Exchange OAuth authorization code for Heytap accessToken and user detail."""
    ts = int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms)
    sign = sign_request(f"appKey={HEYTAP_APP_KEY}&code={code}", "/v2/account/exchange", ts)
    host, prefix = resolve_account_endpoint(country_code)
    query = urlencode({"code": code, "appKey": HEYTAP_APP_KEY})
    url = f"https://{host}{prefix}/api/v2/account/exchange?{query}"
    headers = {
        "version": APP_VERSION,
        "accessKey": ACCESS_KEY,
        "timestamp": str(ts),
        "sign": sign,
    }
    payload = fetcher(url, headers)
    if payload.get("code") != 200 or not isinstance(payload.get("data"), dict):
        raise RuntimeError(f"账号换取令牌失败：{payload.get('message') or payload.get('msg') or payload.get('code')}")
    data = payload["data"]
    token_value = str(data.get("accessToken") or "").strip()
    if not token_value:
        raise RuntimeError("账号接口未返回有效访问令牌")
    expire_in = float(data.get("expireIn") or 86400)
    return {
        "token": token_value,
        "expirationDate": time.time() + expire_in,
        "brand": "Heytap",
        "accessDomain": str(data.get("accessDomain") or ""),
        "countryCode": country_code,
        "user": _extract_user_summary(data.get("userDetail")),
        "updatedAt": int(time.time()),
    }


def renew_token(session: dict, *, timestamp_ms: int | None = None, fetcher=_http_get_json) -> dict:
    """Renew an existing Heytap accessToken using the persisted accessDomain."""
    token_value = str(session.get("token") or "").strip()
    if not token_value:
        raise RuntimeError("缺少可续期的访问令牌")
    ts = int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms)
    sign = sign_request(f"appKey={HEYTAP_APP_KEY}&token={token_value}", "/v2/account/renew", ts)
    query = urlencode({"appKey": HEYTAP_APP_KEY, "token": token_value})
    access_domain = str(session.get("accessDomain") or "").strip()
    if access_domain:
        parsed = urlparse(access_domain)
        host = parsed.netloc or "pcassistant-account-cn.oppo.com"
        prefix = parsed.path.rstrip("/") if parsed.path and parsed.path != "/" else ""
    else:
        host, prefix = resolve_account_endpoint(session.get("countryCode", "CN"))
    url = f"https://{host}{prefix}/api/v2/account/renew?{query}"
    headers = {
        "version": APP_VERSION,
        "accessKey": ACCESS_KEY,
        "timestamp": str(ts),
        "sign": sign,
    }
    payload = fetcher(url, headers)
    if payload.get("code") != 200 or not isinstance(payload.get("data"), dict):
        raise RuntimeError(f"令牌续期失败：{payload.get('message') or payload.get('code')}")
    data = payload["data"]
    new_token = str(data.get("accessToken") or "").strip()
    if not new_token:
        raise RuntimeError("令牌续期返回空令牌")
    expire_in = float(data.get("expireIn") or 86400)
    updated = dict(session)
    updated.update(
        token=new_token,
        expirationDate=time.time() + expire_in,
        accessDomain=str(data.get("accessDomain") or access_domain),
        updatedAt=int(time.time()),
    )
    return updated


def logout_token(session: dict, *, timestamp_ms: int | None = None, fetcher=_http_get_json) -> None:
    """Best-effort server logout for a Heytap accessToken."""
    token_value = str(session.get("token") or "").strip()
    if not token_value:
        return
    ts = int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms)
    sign = sign_request(f"appKey={HEYTAP_APP_KEY}&token={token_value}", "/v2/account/logout", ts)
    query = urlencode({"appKey": HEYTAP_APP_KEY, "token": token_value})
    access_domain = str(session.get("accessDomain") or "").strip()
    if access_domain:
        parsed = urlparse(access_domain)
        host = parsed.netloc or "pcassistant-account-cn.oppo.com"
        prefix = parsed.path.rstrip("/") if parsed.path and parsed.path != "/" else ""
    else:
        host, prefix = resolve_account_endpoint(session.get("countryCode", "CN"))
    url = f"https://{host}{prefix}/api/v2/account/logout?{query}"
    headers = {
        "version": APP_VERSION,
        "accessKey": ACCESS_KEY,
        "timestamp": str(ts),
        "sign": sign,
    }
    try:
        fetcher(url, headers, timeout=5.0)
    except Exception:
        pass


class AccountSessionStore:
    """Persist account token and notes key-value store strictly inside project config dir (0600)."""

    def __init__(self, config_dir: Path):
        self.config_dir = config_dir
        self.session_path = config_dir / "account_session.json"
        self.notes_store_path = config_dir / "notes_store.json"

    def load_session(self) -> dict | None:
        try:
            data = json.loads(self.session_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("token"):
                return data
        except (OSError, ValueError):
            pass
        return None

    def save_session(self, session: dict) -> None:
        self.config_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self.session_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(session, ensure_ascii=False), encoding="utf-8")
        tmp.chmod(0o600)
        tmp.replace(self.session_path)

    def clear_session(self) -> None:
        self.session_path.unlink(missing_ok=True)

    def display_name(self, session: dict | None = None) -> str:
        data = session if session is not None else self.load_session()
        if not data:
            return ""
        user = data.get("user") or {}
        return str(user.get("userName") or user.get("accountName") or user.get("maskMobile") or "已登录 OPPO 账号")

    def is_expired(self, session: dict | None) -> bool:
        if not session or not session.get("token"):
            return True
        try:
            return float(session.get("expirationDate") or 0) <= time.time() + 60
        except (TypeError, ValueError):
            return True

    def public_state(self, session: dict | None) -> dict:
        logged_in = not self.is_expired(session)
        user = (session or {}).get("user") or {}
        if not isinstance(user, dict):
            user = {}
        avatar = str(user.get("avatar") or "")
        return {
            "logged_in": logged_in,
            "name": self.display_name(session) if logged_in else "",
            "avatar": avatar if logged_in and avatar.startswith("https://") else "",
            "brand": str((session or {}).get("brand") or "") if logged_in else "",
            "country": str((session or {}).get("countryCode") or "") if logged_in else "",
            "expired": bool(session) and not logged_in,
        }

    def load_notes_store(self) -> dict:
        try:
            data = json.loads(self.notes_store_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
        return {}

    def save_notes_store(self, store: dict) -> None:
        self.config_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self.notes_store_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(store, ensure_ascii=False), encoding="utf-8")
        tmp.chmod(0o600)
        tmp.replace(self.notes_store_path)
