from pathlib import Path
import base64
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from remote_protocol import ProtocolError
from remote_sdk_binding import SdkBusinessRegistry, validate_session_name
from remote_sdk_protocol import SdkPeerHello, SdkPeerPacket


class BindingTests(unittest.TestCase):
    def setUp(self):
        self.now, self.counter = 10, 0
        def random_bytes(size):
            self.counter += 1
            return bytes((self.counter,)) * size
        self.registry = SdkBusinessRegistry(clock=lambda: self.now, random_bytes=random_bytes)

    def issue(self):
        return self.registry.issue("phone-a", (0, 13, 7, 4), authorized=True)

    def test_no_business_material_before_an_authorized_cloud_request(self):
        for args in ({}, {"authorized": 1}):
            with self.assertRaises(ProtocolError):
                self.registry.issue("phone-a", (0, 13, 7, 4), **args)
        self.assertFalse(self.registry.bindings)
        with self.assertRaises(ProtocolError):
            self.registry.bind(SdkPeerHello(base64.b64encode(bytes(24))), "peer-a")

    def test_each_business_has_its_own_private_name_and_native_response_field(self):
        bindings = self.issue()
        self.assertEqual([binding.plugin for binding in bindings], ["desktop", "sound_v2", "filetrans", "datatrans"])
        body = self.registry.response_body("PHSRC://fixture.invalid:4118", "opaque-license")
        self.assertEqual(set(body), {"address", "license", "session", "soundSession", "filetransSession", "datatransSession"})
        self.assertEqual(len(set(binding.name for binding in bindings)), 4)
        for binding in bindings:
            self.assertTrue(binding.name.isalnum())
            self.assertEqual(len(base64.b64decode(binding.name)), 24)
            self.assertNotIn(binding.name.decode(), repr(binding))
            self.assertNotIn("phone-a", repr(binding))
        self.assertEqual(body["session"].encode(), bindings[0].name)

    def test_opening_selects_only_the_issued_business_and_connection(self):
        bindings = self.issue()
        hello = SdkPeerHello(bindings[0].name)
        bound = self.registry.bind(hello, "peer-a")
        self.assertIs(bound, bindings[0])
        self.assertEqual(bound.owner, "phone-a")
        self.assertIs(self.registry.bind(hello, "peer-a"), bound)
        with self.assertRaises(ProtocolError):
            self.registry.bind(hello, "peer-b")
        with self.assertRaises(ProtocolError):
            self.registry.bind(SdkPeerHello(bindings[1].name), "peer-a")
        with self.assertRaises(ProtocolError):
            self.registry.bind(SdkPeerPacket(0, 1, bindings[0].name), "peer-c")

    def test_timeout_and_revocation_invalidate_pending_and_bound_names(self):
        bindings = self.issue()
        desktop = SdkPeerHello(bindings[0].name)
        sound = SdkPeerHello(bindings[1].name)
        self.registry.bind(desktop, "peer-a")
        self.now = 40
        self.assertIs(self.registry.bind(desktop, "peer-a"), bindings[0])
        with self.assertRaisesRegex(ProtocolError, "timed out"):
            self.registry.bind(sound, "peer-b")
        self.registry.revoke()
        with self.assertRaises(ProtocolError):
            self.registry.bind(desktop, "peer-a")
        with self.assertRaises(ProtocolError):
            self.registry.response_body("address", "license")
        new = self.issue()
        self.assertNotEqual(new[0].name, desktop.body)
        with self.assertRaises(ProtocolError):
            self.registry.bind(desktop, "peer-a")

    def test_duplicate_generation_and_malformed_names_do_not_publish_partial_grants(self):
        registry = SdkBusinessRegistry(random_bytes=lambda size: bytes(size))
        with self.assertRaises(ProtocolError):
            registry.issue("phone-a", (0, 13), authorized=True)
        self.assertFalse(registry.bindings)
        for name in (b"a" * 31, b"!" * 32, b"a" * 31 + b"=", "a" * 32):
            with self.assertRaises(ProtocolError):
                validate_session_name(name)
        for kinds in ((0, 0), (True,), (17,)):
            with self.assertRaises(ProtocolError):
                registry.issue("phone-a", kinds, authorized=True)


if __name__ == "__main__":
    unittest.main()
