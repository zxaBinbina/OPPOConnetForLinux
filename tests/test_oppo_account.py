from pathlib import Path
import hashlib
import os
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from oppo_account import (
    AccountSessionStore,
    HEYTAP_ACCESS_SECRET,
    HEYTAP_APP_KEY,
    exchange_code,
    parse_logon_callback,
    renew_token,
    sign_request,
)


class OppoAccountTests(unittest.TestCase):
    def test_public_profile_has_no_credentials_and_expires_with_the_session(self):
        with tempfile.TemporaryDirectory() as directory:
            store = AccountSessionStore(Path(directory))
            session = {"token": "private-token", "expirationDate": 9999999999,
                       "brand": "Heytap", "countryCode": "CN",
                       "user": {"userName": "测试账号", "ssoId": "private-id", "avatar": "https://example.com/avatar.png"}}
            public = store.public_state(session)
            self.assertTrue(public["logged_in"])
            self.assertEqual(public["name"], "测试账号")
            self.assertNotIn("private-token", str(public))
            self.assertNotIn("private-id", str(public))
            session["expirationDate"] = "invalid"
            public = store.public_state(session)
            self.assertFalse(public["logged_in"])
            self.assertEqual(public["avatar"], "")

    def test_sign_request_matches_official_lowercase_sha256(self):
        ts = 1797695800000
        expected = hashlib.sha256(
            f"appKey={HEYTAP_APP_KEY}&code=ABC123&get&/v2/account/exchange&{ts}&{HEYTAP_ACCESS_SECRET}".lower().encode()
        ).hexdigest()
        self.assertEqual(
            sign_request(f"appKey={HEYTAP_APP_KEY}&code=ABC123", "/v2/account/exchange", ts),
            expected,
        )

    def test_parse_logon_callback_extracts_code_and_country(self):
        self.assertEqual(
            parse_logon_callback("https://pcassistant-account-cn.oppo.com//html/logonBack.html?code=xyz999&countryCode=CN"),
            ("xyz999", "CN"),
        )
        self.assertEqual(
            parse_logon_callback("https://pcassistant-account-gl.oppo.com/html/logonBack.html?code=tok1"),
            ("tok1", "CN"),
        )
        self.assertIsNone(parse_logon_callback("https://pcassistant-account-cn.oppo.com/html/newIndex.html"))
        self.assertIsNone(parse_logon_callback("https://pcassistant-account-cn.oppo.com/html/logonBack.html"))

    def test_exchange_and_renew_build_signed_requests(self):
        captured = []

        def fake_fetch(url, headers, timeout=15.0):
            captured.append((url, headers))
            if "/exchange" in url:
                return {
                    "code": 200,
                    "data": {
                        "accessToken": "tok-initial",
                        "expireIn": 3600,
                        "accessDomain": "https://pcassistant-account-cn.oppo.com/heytap",
                        "userDetail": {"userName": "测试用户", "userId": "u123"},
                    },
                }
            return {
                "code": 200,
                "data": {
                    "accessToken": "tok-renewed",
                    "expireIn": 7200,
                    "accessDomain": "https://pcassistant-account-cn.oppo.com/heytap",
                },
            }

        session = exchange_code("code-42", "CN", timestamp_ms=1700000000000, fetcher=fake_fetch)
        self.assertEqual(session["token"], "tok-initial")
        self.assertEqual(session["user"]["userName"], "测试用户")
        self.assertIn("https://pcassistant-account-cn.oppo.com/heytap/api/v2/account/exchange?", captured[0][0])
        self.assertEqual(captured[0][1]["accessKey"], "pc-assistant-client")

        renewed = renew_token(session, timestamp_ms=1700000100000, fetcher=fake_fetch)
        self.assertEqual(renewed["token"], "tok-renewed")
        self.assertIn("https://pcassistant-account-cn.oppo.com/heytap/api/v2/account/renew?", captured[1][0])

    def test_session_store_uses_0600_permissions_in_project_dir(self):
        with tempfile.TemporaryDirectory(prefix="oppo-account-") as tmp:
            store = AccountSessionStore(Path(tmp))
            store.save_session({"token": "secret-tok", "expirationDate": 9999999999, "user": {"userName": "彬彬"}})
            mode = stat.S_IMODE(os.stat(store.session_path).st_mode)
            self.assertEqual(mode, 0o600)
            self.assertEqual(store.display_name(), "彬彬")
            store.save_notes_store({"sidebar": 240})
            self.assertEqual(store.load_notes_store(), {"sidebar": 240})
            store.clear_session()
            self.assertIsNone(store.load_session())


if __name__ == "__main__":
    unittest.main()
