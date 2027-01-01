from pathlib import Path
import json
import struct
import sys
import tempfile
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from remote_control import RemoteSettingsStore
from remote_desktop_services import DesktopServices
from remote_privacy import RemotePrivacy
from remote_protocol import DesktopMessage
from remote_sdk_backend import SdkReceiverBackend
from remote_sdk_binding import SdkBusinessRegistry
from remote_sdk_data import desktop_status_reply
from remote_sdk_direct import SdkDirectPeers
from remote_sdk_handshake import plugin_confirmation
from remote_sdk_host import SdkDesktopHost
from remote_sdk_protocol import SdkPeerHello, SdkPeerPacket
from test_remote_sdk_session import Capture


class FakeBus:
    def __init__(self):
        self.calls = []
        self.result = dict(Version=1, Begin=True, Renew=1, End=True)
        self.closed = False

    def call(self, method):
        self.calls.append(method)
        value = self.result[method]
        if isinstance(value, Exception):
            raise value
        return value

    def close(self):
        self.closed = True


class RemotePrivacyTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.bus = FakeBus()
        self.privacy = RemotePrivacy(bus=self.bus, clock=lambda: self.now)
        self.addCleanup(self.privacy.close)
        self.flush()

    def flush(self, *, allowed=True):
        for _ in range(8):
            pending = self.privacy.pending
            if pending:
                try:
                    pending.result(timeout=1)
                except OSError:
                    pass
            self.privacy.tick(allowed)
            if self.privacy.pending is None:
                return
        self.fail("privacy bus did not settle")

    def test_options_start_disabled_and_require_explicit_boolean(self):
        with tempfile.TemporaryDirectory() as directory:
            store = RemoteSettingsStore(Path(directory))
            self.assertFalse(store.load()['privacy_screen'])
            with self.assertRaises(ValueError):
                store.save(privacy_screen=1)
            self.assertTrue(store.save(privacy_screen=True)['privacy_screen'])
            self.assertTrue(store.load()['privacy_screen'])

    def test_lease_waits_for_every_output_and_esc_is_final(self):
        self.assertTrue(self.privacy.request(True, 'data'))
        self.assertTrue(self.privacy.request(True, 'desktop'))
        self.flush()
        self.assertEqual(self.bus.calls, ['Version', 'Begin', 'Renew'])
        self.assertFalse(self.privacy.active)
        self.assertIsNone(self.privacy.pop('data'))
        self.bus.result['Renew'] = 2
        self.now = .1
        self.flush()
        self.assertIs(self.privacy.pop('data'), True)
        self.assertIs(self.privacy.pop('desktop'), True)
        self.assertTrue(self.privacy.active)
        self.bus.result['Renew'] = 0
        self.now += .6
        self.flush()
        self.assertIs(self.privacy.pop('desktop'), False)
        self.assertIs(self.privacy.pop('data'), False)
        self.assertFalse(self.privacy.supported or self.privacy.active)
        self.assertFalse(self.privacy.request(True, 'desktop'))
        self.assertEqual(self.bus.calls.count('Begin'), 1)

    def test_cancel_during_setup_and_lock_while_confirmed_release_exactly_once(self):
        self.assertTrue(self.privacy.request(True, 'desktop'))
        self.assertTrue(self.privacy.request(False, 'data'))
        self.flush()
        self.assertEqual(self.bus.calls, ['Version', 'Begin', 'End'])
        self.assertIs(self.privacy.pop('data'), False)
        self.assertIs(self.privacy.pop('desktop'), False)
        self.bus.result['Renew'] = 2
        self.privacy.request(True, 'data')
        self.flush()
        self.assertTrue(self.privacy.active)
        self.flush(allowed=False)
        self.assertIs(self.privacy.pop('data'), False)
        self.assertFalse(self.privacy.request(True, 'desktop'))
        self.assertEqual(self.bus.calls.count('End'), 2)
        self.flush()
        self.assertFalse(self.privacy.active)

    def test_no_screencast_never_confirms_and_expires(self):
        self.privacy.request(True, 'desktop')
        self.flush()
        self.now += 2.6
        self.flush()
        self.assertFalse(self.privacy.active or self.privacy.leased)
        self.assertEqual(self.bus.calls[-1], 'End')
        self.assertIs(self.privacy.pop('desktop'), False)

    def test_compositor_errors_drop_the_private_connection(self):
        self.bus.result['Renew'] = OSError()
        self.privacy.request(True, 'desktop')
        self.flush()
        self.assertFalse(self.privacy.active or self.privacy.supported)
        self.assertTrue(self.bus.closed)
        self.assertIs(self.privacy.pop('desktop'), False)

    def test_missing_plugin_never_sends_a_begin(self):
        clock = lambda: self.now
        bus = FakeBus()
        bus.result['Version'] = OSError()
        self.privacy.close()
        self.privacy = RemotePrivacy(bus=bus, clock=clock)
        self.addCleanup(self.privacy.close)
        self.flush()
        self.assertFalse(self.privacy.request(True, 'desktop'))
        self.assertEqual(bus.calls, ['Version'])
        self.assertTrue(bus.closed)

    def test_data_request_is_scoped_to_unlocked_control_and_returns_confirmed_status(self):
        registry = SdkBusinessRegistry()
        service = DesktopServices(screen=Mock(locked=lambda: False), privacy=self.privacy, clock=lambda: self.now)
        self.addCleanup(service.close)
        backend = SdkReceiverBackend(Capture)
        backend.owner, backend.request_pending = 'fixture', True
        backend.services_factory = lambda: service
        backend.direct = SdkDirectPeers(Mock(), registry, Capture)
        host = SdkDesktopHost(registry, 'desk', Capture(), lambda data: None, established=True)
        self.addCleanup(host.close)
        binding, data = registry.issue('fixture', (0, 4), authorized=True)
        backend.direct.peers[0] = Mock(desktop=host)
        data_session = Mock(binding=data, connection='data', closed=False, pending={}, max_pending=128)
        data.connection = 'data'
        backend.direct.peers[1] = Mock(desktop=data_session)
        host.feed_reliable(SdkPeerHello(binding.name).stream_frame())
        host.feed_reliable(SdkPeerPacket(0, 0, plugin_confirmation().encode(), 1).stream_frame())
        backend._desktop_updates()
        service.pending.result(timeout=2)
        backend._desktop_updates()

        def request(value):
            return json.dumps(dict(dateTransEvent='3001', dateTransType='privacyMode',
                                   dateTransMsgBody=dict(isOpen=value))).encode()

        for bad in (True, 2, '1', None):
            self.assertEqual(json.loads(backend._data_reply(request(bad)))['dateTransMsgBody']['isOpen'], '0')
        self.assertNotIn('Begin', self.bus.calls)
        self.bus.result['Renew'] = 2
        data_session.send_data.reset_mock()
        self.assertIsNone(backend._data_reply(request(1)))
        self.flush()
        backend._desktop_updates()
        result = json.loads(data_session.send_data.call_args.args[0])
        self.assertEqual(result, dict(dateTransEvent='3002', dateTransType='privacyMode',
                                      dateTransMsgBody=dict(isOpen='1')))
        host.controlling = False
        backend._desktop_updates()
        self.flush(allowed=False)
        self.assertEqual(json.loads(backend._data_reply(request(1)))['dateTransMsgBody']['isOpen'], '0')
        self.assertFalse(self.privacy.active)
        self.assertEqual(json.loads(desktop_status_reply(request(1)))['dateTransMsgBody']['isOpen'], '0')

    def test_binary_requests_disabled_without_consent_and_use_confirmed_replies(self):
        host = SdkDesktopHost(SdkBusinessRegistry(), 'test', Capture(), lambda data: None, established=True)
        self.addCleanup(host.close)
        responses = []
        host._send_desktop = lambda data: responses.append(DesktopMessage.decode(data))
        enable = DesktopMessage(0xf2, 0x0c, struct.pack('<I', 1))
        self.assertIsNone(host._input_configuration(enable))
        host._desktop_message(enable)
        self.assertEqual(responses.pop(), DesktopMessage(1, 0x32, bytes(4)))
        service = DesktopServices(privacy=self.privacy, clock=lambda: self.now)
        self.addCleanup(service.close)
        host.desktop_services = service
        service.set_control(True)
        host._desktop_message(DesktopMessage(0xf2, 0x0e))
        self.assertEqual(responses.pop(), DesktopMessage(1, 0x33, struct.pack('<I', 1)))
        for locked in (True, None):
            service.locked = locked
            host._desktop_message(enable)
            self.assertEqual(responses.pop().body, bytes(4))
        service.locked = False
        host.screen_switch_deadline = 7
        host._desktop_message(enable)
        self.assertEqual(responses.pop().body, bytes(4))
        self.assertNotIn('Begin', self.bus.calls)
        host.screen_switch_deadline = None
        self.bus.result['Renew'] = 2
        host._desktop_message(enable)
        self.assertFalse(responses)
        self.flush()
        host._privacy_updates()
        host._desktop_message(DesktopMessage(0xf2, 0x0d))
        self.assertEqual(responses, [DesktopMessage(1, 0x32, struct.pack('<I', 1))] * 2)


if __name__ == '__main__':
    unittest.main()
