from pathlib import Path
import base64
import hashlib
import hmac
import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from remote_cloud import (
    CLIENT_PATH, CODE_PATH, REGION_PATH, REGISTER_PATH, SDK_PATH, CloudConfig, CloudCrypto,
    RemoteCloudClient, cloud_url, compact_json, decode_forward, private_json, response_message,
)
from remote_control import RemoteSettingsStore
from remote_protocol import ProtocolError, generate_transport_key, serialization
from remote_session import ReceiverSession
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding


class CloudTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.private = generate_transport_key()
        pem = cls.private.public_key().public_bytes(serialization.Encoding.PEM,
                                                   serialization.PublicFormat.SubjectPublicKeyInfo)
        cls.config = CloudConfig("test-app-key", "test-app-secret", pem)
        cls.crypto = CloudCrypto(cls.config)

    def test_ascii_hex_aes_matches_independent_node_crypto(self):
        key, iv = "0123456789abcdef" * 2, "fedcba9876543210"
        encrypted = self.crypto.encrypt({"value": "中😀"}, key, iv)
        script = """const c=require('node:crypto');
const decipher=c.createDecipheriv('aes-256-cbc',Buffer.from(process.argv[1]),Buffer.from(process.argv[2]));
process.stdout.write(Buffer.concat([decipher.update(Buffer.from(process.argv[3],'base64')),decipher.final()]));"""
        output = subprocess.run(["node", "-e", script, key, iv, encrypted], capture_output=True, check=True).stdout
        self.assertEqual(json.loads(output), {"value": "中😀"})

    def test_cloud_oaep_sha1_and_signature_order(self):
        headers, serialized, key = self.crypto.request(REGION_PATH, {"check": "value"},
                                                       timestamp=123456, nonce="010203")
        envelope = json.loads(serialized)
        actual_key = self.private.decrypt(base64.b64decode(envelope["key"]),
                                          padding.OAEP(padding.MGF1(hashes.SHA1()), hashes.SHA1(), None))
        self.assertEqual(actual_key.decode(), key)
        signed = "test-app-key&123456&010203&" + REGION_PATH + "&" + serialized.decode() + "&null&test-app-secret"
        self.assertEqual(headers["sign"], hmac.new(b"test-app-secret", signed.encode(), hashlib.sha256).hexdigest())
        self.assertNotIn("realkey", envelope)
        self.assertEqual(self.crypto.decrypt(envelope, key), {"check": "value"})

    def test_register_routes_region_keeps_ids_separate_and_does_not_advertise_unready_receiver(self):
        requests = []
        replies = {
            REGION_PATH: {"accountRegisterDomain": "remote-cn.allawntech.com", "accountServerRegion": "CN"},
            CLIENT_PATH: {"deviceClientId": "computer-client"},
            CODE_PATH: {"deviceIdCode": "computer-code"},
            REGISTER_PATH: {"remoteDeviceId": "computer-cloud"},
            SDK_PATH: {"loginAddr": "sdk.example:443", "session": "test-sdk-session", "regionName": "east"},
        }

        def fetch(url, headers, body):
            from urllib.parse import urlparse
            key = self.private.decrypt(base64.b64decode(json.loads(body)["key"]),
                                       padding.OAEP(padding.MGF1(hashes.SHA1()), hashes.SHA1(), None)).decode()
            path = urlparse(url).path
            requests.append((url, headers, self.crypto.decrypt(json.loads(body), key)))
            envelope, _ = self.crypto.envelope({"code": "0", "data": replies[path]}, key=key)
            return {"code": "0", "data": envelope}

        client = RemoteCloudClient(self.config, fetcher=fetch)
        settings = {"enabled": True, "allow_password": True, "password": "test1234"}
        identity = {}
        account = {"token": "unit-test-token", "brand": "Heytap", "countryCode": "CN", "user": {"ssoId": "test-user"}}
        registration = client.bootstrap(settings, identity, account, local_device_id="020102030405",
                                        computer_name="Linux", receiver_ready=False)
        self.assertEqual(registration["remote_id"], "computer-cloud")
        self.assertEqual(registration["device_code"], "computer-code")
        self.assertEqual(identity["deviceClientId"], "computer-client")
        self.assertTrue(requests[1][0].startswith("https://remote-cn.allawntech.com"))
        payload = requests[3][2]
        self.assertEqual(payload["remoteControlSwitch"], "n")
        self.assertEqual(payload["extraInfoData"]["oafDeviceId"], "020102030405")
        self.assertEqual(payload["extraInfoData"]["capabilities"], "10")
        self.assertEqual(payload["deviceIdPassword"], hashlib.sha256(
            (hashlib.sha256(b"test1234computer-code").hexdigest() + identity["deviceIdSalt"]).encode()).hexdigest())
        url, key = client.websocket(registration)
        from urllib.parse import parse_qs, urlparse
        query = parse_qs(urlparse(url).query)
        self.assertEqual(query["id"], ["computer-cloud"])
        self.assertEqual(query["clientId"], ["computer-client"])
        self.assertEqual(self.private.decrypt(base64.b64decode(query["wsKey"][0]),
                                             padding.OAEP(padding.MGF1(hashes.SHA1()), hashes.SHA1(), None)).decode(), key)

    def test_vendor_domain_validation_and_forward_nested_body(self):
        for url in ("http://remote.allawntech.com", "https://allawntech.com.attacker.invalid",
                    "https://user@remote.allawntech.com", "https://remote.allawntech.com:444"):
            with self.assertRaises(ProtocolError):
                cloud_url(url)
        self.assertEqual(cloud_url("https://remote.allawntech.com/"), "https://remote.allawntech.com")
        envelope, key = self.crypto.envelope({"command": "1001", "body": '{"currentDevice":{"deviceId":"phone"}}'})
        envelope.update(type="FORWARD_DATA", messageId="request-1")
        kind, identifier, command = decode_forward(compact_json(envelope), key)
        self.assertEqual((kind, identifier), ("FORWARD_DATA", "request-1"))
        self.assertEqual(command["body"]["currentDevice"]["deviceId"], "phone")
        malformed, _ = self.crypto.envelope({"body": "[]" }, key=key)
        with self.assertRaises(ProtocolError):
            decode_forward(compact_json(malformed), key)
        for body in ("", "null", None):
            stop, _ = self.crypto.envelope({"command": "1006", "body": body}, key=key)
            stop.update(type="NOTIFY_DATA", messageId="stop-1")
            kind, identifier, command = decode_forward(compact_json(stop), key)
            self.assertEqual((kind, identifier, command["command"]), ("NOTIFY_DATA", "stop-1", "1006"))
        response = response_message("1", "pc", body={"ok": True})
        encrypted, _ = self.crypto.envelope(response, key=key, include_realkey=True)
        self.assertEqual(encrypted["realkey"], key)
        self.assertEqual(json.loads(self.crypto.decrypt(encrypted, key)["body"]), {"ok": True})

    def test_private_atomic_settings_and_identity_storage(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            settings = RemoteSettingsStore(folder)
            self.assertFalse(settings.load()["enabled"])
            self.assertFalse(settings.path.exists())
            values = settings.save(enabled=True)
            self.assertEqual(len(values["password"]), 8)
            self.assertEqual(settings.path.stat().st_mode & 0o777, 0o600)
            settings.save(enabled=False)
            self.assertEqual(settings.load()["password"], values["password"])
            with self.assertRaises(ValueError):
                settings.save(password="a\nb")
            path = folder / "identity.json"
            private_json(path, {"id": "test"})
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(path.read_text()), {"id": "test"})


class SessionTests(unittest.TestCase):
    class Backend:
        ready = True

        def __init__(self):
            self.started, self.stopped = [], 0

        def start(self, registration, command, event):
            self.started.append(event)
            return {"session": "synthetic-session", "license": "synthetic-license"}

        def stop(self):
            self.stopped += 1

    def request(self, command="1001", owner="phone-a"):
        return {"command": command, "remoteDeviceId": "pc",
                "body": {"currentDevice": {"deviceId": owner, "deviceName": "Test phone"}}}

    def test_unrecovered_sdk_never_reports_success(self):
        session = ReceiverSession(enabled=True, remote_id="pc")
        self.assertFalse(session.ready)
        self.assertEqual(session.command(self.request(), "1")["clientCode"], "80009")
        self.assertFalse(session.active)

    def test_combined_session_dedup_owner_check_stop_and_private_history(self):
        backend = self.Backend()
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "history.json"
            session = ReceiverSession(backend, path, enabled=True, remote_id="pc")
            request = self.request()
            reply = session.command(request, "1")
            self.assertEqual(reply["clientCode"], "200")
            self.assertEqual(json.loads(reply["body"]),
                             {"session": "synthetic-session", "license": "synthetic-license"})
            self.assertEqual(session.command(request, "1"), reply)
            self.assertEqual(backend.started, [5])
            self.assertEqual(session.command(self.request(owner="phone-b"), "2")["clientCode"], "500")
            self.assertTrue(session.active)
            self.assertEqual(session.command(self.request("1002"), "3")["clientCode"], "200")
            self.assertFalse(session.active)
            ended = session.command(request, "1")
            self.assertEqual(ended["clientCode"], "409")
            self.assertEqual(json.loads(ended["body"]), {})
            self.assertEqual(len(session.history()), 1)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            session.clear_history()
            self.assertEqual(session.history(), [])

    def test_id_conflict_and_remote_mismatch_are_rejected(self):
        session = ReceiverSession(enabled=True, remote_id="pc")
        session.command(self.request(), "same-id")
        self.assertEqual(session.command(self.request("1002"), "same-id")["clientCode"], "409")
        request = self.request()
        request["remoteDeviceId"] = "different-pc"
        self.assertEqual(session.command(request, "other")["clientCode"], "401")

    def test_disconnect_query_reports_terminal_stop_until_the_next_session(self):
        session = ReceiverSession(self.Backend(), enabled=True, remote_id="pc")

        def was_stopped(owner):
            return json.loads(session.command(self.request("2050", owner), "")["body"])["isActiveDisconnect"]

        self.assertFalse(was_stopped("phone-a"))
        session.command(self.request(), "1")
        session.command(self.request("1002"), "2")
        self.assertTrue(was_stopped("phone-a"))
        self.assertTrue(was_stopped(""))
        self.assertFalse(was_stopped("phone-b"))
        session.command(self.request(), "3")
        self.assertFalse(was_stopped("phone-a"))


if __name__ == "__main__":
    unittest.main()
