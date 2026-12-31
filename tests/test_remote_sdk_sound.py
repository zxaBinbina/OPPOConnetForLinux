from pathlib import Path
import struct
import sys
import unittest
from collections import deque

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from remote_protocol import DesktopMessage
from remote_sdk_binding import SdkBusinessRegistry
from remote_sdk_data import desktop_status_reply
from remote_sdk_host import SdkDesktopHost
from remote_sdk_protocol import SdkMessage, SdkPeerHello, SdkPeerPacket, SdkPeerStream, SdkSessionData
from remote_sdk_sound import RemoteSoundSender
from test_remote_sdk_session import Capture


class Audio:
    rtp = bytes.fromhex('807800010000000100000001f8fffe')

    def __init__(self):
        self.starts = 0
        self.running = False
        self.frames = deque()

    def start(self):
        self.starts += 1
        self.running = True
        self.frames.extend([self.rtp] * 2)

    def poll(self):
        return self.frames.popleft() if self.frames else None

    def close(self):
        self.running = False
        self.frames.clear()


class SoundTests(unittest.TestCase):
    def test_windows_mute_signal_controls_audio_on_the_bound_sound_business(self):
        allowed = False
        audio = Audio()
        sender = RemoteSoundSender(allowed=lambda: allowed, capture=audio)
        self.addCleanup(sender.close)
        list(sender.feed(DesktopMessage(0x30, 1).encode()))
        control = (b'{"dateTransType":"clientMute","dateTransEvent":"7001",'
                   b'"dateTransMsgBody":{"shouldMute":%d}}')
        self.assertIsNone(desktop_status_reply(control % 0, set_sound_mute=sender.set_muted))
        self.assertEqual(list(sender.pump(4)), [])
        allowed = True
        self.assertEqual(len(list(sender.pump(4))), 2)
        self.assertEqual(audio.starts, 1)
        self.assertIsNone(desktop_status_reply(control % 1, set_sound_mute=sender.set_muted))
        self.assertEqual(list(sender.pump(4)), [])
        self.assertFalse(audio.running)

    def test_sound_sdk_lifecycle_and_portal_gate(self):
        registry = SdkBusinessRegistry()
        desktop, sound = registry.issue('phone', (0, 13), authorized=True)
        video, audio, output = Capture(), Audio(), []
        allowed = False
        sender = RemoteSoundSender(allowed=lambda: allowed, capture=audio)
        host = SdkDesktopHost(registry, 'sound', video, output.append, established=True,
                              sound_sender_factory=lambda: sender)
        self.addCleanup(host.close)
        host.feed_reliable(SdkPeerHello(sound.name).stream_frame())
        self.assertTrue(host.sound_bound)
        self.assertIsNone(desktop.connection)

        def send(kind, sequence):
            data = DesktopMessage(0x30, kind).encode()
            wire = SdkSessionData(data).message().encode()
            host.feed_reliable(SdkPeerPacket(0, 0, wire, sequence).stream_frame())

        send(1, 1)
        send(0x10, 2)
        self.assertFalse(host.pump(0))
        self.assertEqual(audio.starts, 0)
        allowed = True
        send(0x10, 3)
        send(0x10, 4)
        self.assertTrue(host.pump(0))
        send(0x11, 5)
        self.assertFalse(audio.running)
        self.assertFalse(host.pump(0))
        self.assertEqual(audio.starts, 1)
        login, *replies = [SdkSessionData.decode(SdkMessage.decode(peer.body)).data
                           for peer in SdkPeerStream().feed(b''.join(output)) if peer.command == 0]
        self.assertEqual(DesktopMessage.decode(login).type_label, 'f2 02')
        self.assertEqual(replies[0].hex(), '0c00000030000000040000000200000001000000')
        self.assertEqual(replies[1].hex(),
                         '1c0000003000000014000000040000000100020080bb000000ee0200040010008007ffff')
        for index, wire in enumerate(replies[2:]):
            message = DesktopMessage.decode(wire)
            self.assertEqual((message.group, message.kind), (0x30, 0x15))
            self.assertEqual(message.body, struct.pack('<III', len(Audio.rtp), index, 0) + Audio.rtp + bytes(4))
        self.assertEqual(len(replies), 4)
        self.assertEqual(video.started, 0)
        send(0x10, 6)
        allowed = False
        self.assertFalse(host.pump(0))
        self.assertFalse(audio.running)


if __name__ == '__main__':
    unittest.main()
