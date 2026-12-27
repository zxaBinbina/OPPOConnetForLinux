#!/usr/bin/env python3
"""Encode synthetic H.264, replay Oray/KCP loss, decode and return feedback.

This is an offline protocol/media probe, not an official-phone connection test.
GStreamer uses videotestsrc and libav; no desktop Portal or input device opens.
"""
from pathlib import Path
import argparse
import hashlib
import json
import random
import sys

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / "src"))
from remote_media_protocol import FrameFeedback, ImageFrame, VpxH264AccessUnit
from remote_protocol import DesktopStream, KcpStream, OrayPacket, TransportCrypto
from remote_sdk_protocol import SdkPeerPacket, SdkPeerStream, SdkSessionData, SdkStream
from remote_sdk_session import DesktopSdkSession
from remote_sdk_transport import SdkPeerReceiver

import gi
gi.require_version("Gst", "1.0")
from gi.repository import Gst


def synthetic_frames():
    pipeline = Gst.parse_launch(
        "videotestsrc num-buffers=3 pattern=ball ! "
        "video/x-raw,width=160,height=120,framerate=10/1 ! videoconvert ! video/x-raw,format=I420 ! "
        "x264enc tune=zerolatency speed-preset=ultrafast bitrate=1000 key-int-max=60 byte-stream=true ! "
        "video/x-h264,stream-format=byte-stream,alignment=au ! "
        "appsink name=encoded sync=false max-buffers=4 drop=false")
    sink = pipeline.get_by_name("encoded")
    pipeline.set_state(Gst.State.PLAYING)
    try:
        frames = []
        for _ in range(3):
            sample = sink.emit("try-pull-sample", 5 * Gst.SECOND)
            if sample is None:
                raise RuntimeError("Synthetic H.264 encoder did not produce three frames")
            buffer = sample.get_buffer()
            geometry = sample.get_caps().get_structure(0)
            frames.append({"codec": "h264", "width": geometry.get_value("width"),
                           "height": geometry.get_value("height"), "pts_ns": buffer.pts,
                           "duration": buffer.duration,
                           "keyframe": not buffer.has_flags(Gst.BufferFlags.DELTA_UNIT),
                           "data": bytes(buffer.extract_dup(0, buffer.get_size()))})
        return frames
    finally:
        pipeline.set_state(Gst.State.NULL)


class SyntheticCapture:
    def __init__(self, frames):
        self.frames = list(frames)
        self.closed = False

    def start(self, *, authorized):
        if authorized is not True:
            raise RuntimeError("Synthetic session authorization was not supplied")
        return {"width": 160, "height": 120, "logical_width": 160, "logical_height": 120, "devices": 3}

    def next_frame(self, timeout):
        return self.frames.pop(0) if self.frames else None

    def dispatch(self, message):
        return False

    def close(self):
        self.closed = True


def decode_frames(frames, original, *, geometry=(160, 120), require_distinct=True):
    if not frames or len(frames) != len(original):
        raise RuntimeError("Decoder needs matching access units and timing references")
    expected_geometry = geometry
    pipeline = Gst.parse_launch("appsrc name=wire format=time ! h264parse ! avdec_h264 ! videoconvert ! "
                                "video/x-raw,format=I420 ! appsink name=decoded sync=false max-buffers=4 drop=false")
    source, sink = (pipeline.get_by_name(name) for name in ("wire", "decoded"))
    source.set_property("caps", Gst.Caps.from_string("video/x-h264,stream-format=byte-stream,alignment=au"))
    pipeline.set_state(Gst.State.PLAYING)
    try:
        for frame, reference in zip(frames, original):
            assert frame.data == reference["data"]
            buffer = Gst.Buffer.new_allocate(None, len(frame.data), None)
            buffer.fill(0, frame.data)
            buffer.pts, buffer.duration = reference["pts_ns"], reference["duration"]
            assert source.emit("push-buffer", buffer) == Gst.FlowReturn.OK
        assert source.emit("end-of-stream") == Gst.FlowReturn.OK
        digests = []
        for _ in frames:
            sample = sink.emit("try-pull-sample", 5 * Gst.SECOND)
            if sample is None:
                raise RuntimeError("libav did not decode all delivered access units")
            geometry = sample.get_caps().get_structure(0)
            assert (geometry.get_value("width"), geometry.get_value("height")) == expected_geometry
            buffer = sample.get_buffer()
            digests.append(hashlib.sha256(buffer.extract_dup(0, buffer.get_size())).hexdigest())
        if require_distinct:
            assert len(set(digests)) == len(frames)
        return digests
    finally:
        pipeline.set_state(Gst.State.NULL)


def probe():
    Gst.init(None)
    frames = synthetic_frames()
    sender, receiver = KcpStream(mtu=300, stream_mode=True), KcpStream(mtu=300, stream_mode=True)
    key = bytes(range(32))
    crypto = TransportCrypto.oppo_17_100_15(key, 2)
    capture = SyntheticCapture(frames)
    session = DesktopSdkSession(capture, sender.send)
    stream, delivered, message_types = DesktopStream(), [], []
    peer, sdk = SdkPeerStream(), SdkStream()
    peer_receiver = SdkPeerReceiver(lambda packet: receiver.send(packet.stream_frame()))
    randomizer = random.Random(27)
    dropped, datagrams, received_count = 0, 0, 0
    session.start(authorized=True, stream_id=7)
    try:
        for _ in frames:
            assert session.pump()
        for now in range(0, 10000, 20):
            for origin, target, source, destination in ((sender, receiver, 15152, 15671),
                                                       (receiver, sender, 15671, 15152)):
                packets = origin.flush(now)
                randomizer.shuffle(packets)
                for packet in packets:
                    datagrams += 1
                    if randomizer.random() < .2:
                        dropped += 1
                        continue
                    wire = OrayPacket(0x0D, source, destination, crypto.encrypt(packet)).encode()
                    target.input(crypto.decrypt(OrayPacket.decode(wire).content), now)
            while (data := receiver.receive()) is not None:
                for packet in peer.feed(data):
                    for body in peer_receiver.accept(packet):
                        for business in sdk.feed(body):
                            assert business.reserved_prefix == 0
                            for message in stream.feed(SdkSessionData.decode(business).data):
                                message_types.append(message.type_label)
                                if message.group == 1 and message.kind == 10:
                                    delivered.append(VpxH264AccessUnit.decode(ImageFrame.decode(message).payload))
            while (feedback := sender.receive()) is not None:
                received_count += session.feed_reliable(feedback)
            if len(delivered) == 3 and not sender._sent:
                break
        assert [frame.frame_id for frame in delivered] == [0, 1, 2]
        assert message_types == ["01 0c", "01 0a", "01 0f", "01 0a", "01 0f", "01 0a", "01 0f"]
        hashes = decode_frames(delivered, frames)
        for frame in delivered:
            feedback = SdkSessionData(FrameFeedback(frame.frame_id).message().encode()).message()
            receiver.send(SdkPeerPacket(0, 0, feedback.encode(), frame.frame_id + 1).stream_frame())
        receiver.send(SdkPeerPacket(0x73, 3, bytes(range(16))).stream_frame())
        keepalive_replies = 0
        for now in range(10000, 20000, 20):
            for origin, target in ((sender, receiver), (receiver, sender)):
                for packet in origin.flush(now):
                    target.input(packet, now)
            while (feedback := sender.receive()) is not None:
                received_count += session.feed_reliable(feedback)
            while (control := receiver.receive()) is not None:
                for packet in peer.feed(control):
                    assert not peer_receiver.accept(packet)
                    if packet.command == 4:
                        assert packet.body == bytes(range(16)) and packet.opaque_flags == 0x73
                        keepalive_replies += 1
            if (received_count == 3 and not receiver._sent
                    and peer_receiver.last_acknowledgement == 3 and keepalive_replies == 1):
                break
        assert received_count == 3 and not session.media.pending
        assert peer_receiver.last_acknowledgement == 3 and keepalive_replies == 1
        return {"success": True, "encoded_frames": 3, "decoded_frames": len(hashes),
                "frame_feedback_received": received_count, "message_types": message_types,
                "transport": "in-memory Oray/KCP byte stream with loss and reordering",
                "sdk_peer_and_session_framing": True,
                "sdk_peer_acknowledgements": True, "sdk_peer_keepalive_replies": keepalive_replies,
                "transport_datagrams": datagrams, "dropped_datagrams": dropped,
                "decoder": "GStreamer libav", "portal_requests": 0, "desktop_input_events": 0,
                "official_phone_test": False}
    finally:
        session.close()
        assert capture.closed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = probe()
    text = json.dumps(result, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text)
    print(text, end="")


if __name__ == "__main__":
    main()
