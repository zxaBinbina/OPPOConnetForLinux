"""Send desktop output audio on its own SDK sound_v2 business."""

from functools import cache
import struct
import time

from remote_protocol import DesktopMessage, DesktopStream, ProtocolError

SOUND_GROUP = 0x30
SOUND_REQUEST, SOUND_RESPONSE, WAVE_FORMAT = 0x01, 0x02, 0x04
START_CAPTURE, STOP_CAPTURE, SOUND_RTP, SOUND_RTCP = 0x10, 0x11, 0x15, 0x16
OPUS_RATE, OPUS_PT, AUDIO_SSRC = 48000, 120, 1
STEREO_FORMAT = struct.pack('<HHIIHHHH', 1, 2, OPUS_RATE, OPUS_RATE * 4, 4, 16, 1920, 0xFFFF)


def _wire(kind, body):
    return DesktopMessage(SOUND_GROUP, kind, body).encode()


class MonitorAudio:
    def __init__(self, source='pulsesrc device=@DEFAULT_MONITOR@ buffer-time=60000 latency-time=10000'):
        self.source = source
        self.pipeline = self.sink = None
        self.last_packet = None

    @staticmethod
    @cache
    def _gst():
        import gi
        gi.require_version('Gst', '1.0')
        from gi.repository import Gst
        Gst.init(None)
        return Gst

    @classmethod
    def available(cls):
        try:
            gst = cls._gst()
        except (ImportError, ValueError):
            return False
        return all(gst.ElementFactory.find(name) for name in (
            'pulsesrc', 'audioconvert', 'audioresample', 'opusenc', 'rtpopuspay', 'appsink'))

    def start(self):
        gst = self._gst()
        from gi.repository import GLib

        offsets = ''
        if self.last_packet is not None:
            sequence, timestamp, received_at = self.last_packet
            timestamp += max(960, int((time.monotonic() - received_at) * OPUS_RATE))
            offsets = f' seqnum-offset={(sequence + 1) & 0xFFFF} timestamp-offset={timestamp & 0xFFFFFFFF}'
        try:
            self.pipeline = gst.parse_launch(
                f'{self.source} ! audioconvert ! audioresample ! '
                f'audio/x-raw,format=S16LE,rate={OPUS_RATE},channels=2 ! '
                'opusenc bitrate=128000 frame-size=20 ! '
                f'rtpopuspay pt={OPUS_PT} ssrc={AUDIO_SSRC} mtu=1200{offsets} ! '
                'appsink name=packets sync=false max-buffers=4 drop=true wait-on-eos=false')
            self.sink = self.pipeline.get_by_name('packets')
            if self.pipeline.set_state(gst.State.PLAYING) == gst.StateChangeReturn.FAILURE:
                raise ProtocolError('could not start desktop audio monitor')
        except GLib.Error as error:
            raise ProtocolError('could not open desktop audio monitor') from error

    def poll(self):
        gst = self._gst()
        if self.pipeline.get_bus().pop_filtered(gst.MessageType.ERROR | gst.MessageType.EOS):
            raise ProtocolError('desktop audio monitor ended')
        sample = self.sink.emit('try-pull-sample', 0)
        if sample is None:
            return None
        buffer = sample.get_buffer()
        packet = buffer.extract_dup(0, buffer.get_size())
        sequence, timestamp = struct.unpack_from('!HI', packet, 2)
        self.last_packet = sequence, timestamp, time.monotonic()
        return packet

    def close(self):
        if self.pipeline is not None:
            self.pipeline.set_state(self._gst().State.NULL)
        self.pipeline = self.sink = None


class RemoteSoundSender:
    def __init__(self, *, allowed, capture=None):
        self.allowed = allowed
        self.capture = capture if capture is not None else MonitorAudio()
        self.stream = DesktopStream()
        self.prepared = self.running = False
        self.sequence = 0
        self.capture_requested = False

    def set_muted(self, muted):
        self.capture_requested = not muted

    def feed(self, data):
        for message in self.stream.feed(data):
            if message.group != SOUND_GROUP:
                raise ProtocolError('invalid SDK sound message group')
            if message.kind == SOUND_REQUEST and not message.body:
                # Android can open the sound business while Portal is pending.
                # Negotiating the format doesn’t open the recording source.
                self.prepared = True
                yield _wire(SOUND_RESPONSE, struct.pack('<I', 1))
                yield _wire(WAVE_FORMAT, STEREO_FORMAT)
            elif message.kind == START_CAPTURE and not message.body:
                if self.allowed():
                    self.capture_requested = True
            elif message.kind == STOP_CAPTURE and not message.body:
                self.capture_requested = False
                self._stop()
            elif message.kind != SOUND_RTCP:
                raise ProtocolError('unsupported inbound SDK sound message')

    def pump(self, budget):
        if not self.capture_requested or not self.allowed():
            if self.running:
                self.capture_requested = False
                self._stop()
            return
        if not self.prepared:
            return
        if not self.running:
            self.capture.start()
            self.running = True
        for index in range(4):
            packet = self.capture.poll()
            if packet is None:
                return
            if index < budget:
                body = struct.pack('<III', len(packet), self.sequence, 0) + packet + bytes(4)
                self.sequence = (self.sequence + 1) & 0xFFFFFFFF
                yield _wire(SOUND_RTP, body)

    def _stop(self):
        self.capture.close()
        self.running = False

    def close(self):
        self._stop()
        self.prepared = self.capture_requested = False
        self.stream = DesktopStream()
