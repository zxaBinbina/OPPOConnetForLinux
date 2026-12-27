#!/usr/bin/env python3
"""Validate a private successful Windows recording, without exposing its contents.

Reassembles captured KCP plaintext, decodes the initial H.264 frames and compares
input envelopes against desktop hooks. No network, Portal or input device opens.
"""
from pathlib import Path
import argparse
import hashlib
import json
import sys

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / "src"))
from analyze_windows_remote_trace import KcpReassembly, records, stream_key
from remote_media_protocol import ImageFrame, VpxH264AccessUnit
from remote_protocol import DesktopMessage, DesktopStream, KcpSegment, ProtocolError
from remote_sdk_protocol import (ClientBootstrap, ClientRegisterRequest, ClientRegisterResult, SdkMessage, SdkStream,
                                 SdkPeerPacket, SdkPeerStream, SdkSessionData)
from remote_sdk_protocol import SdkPeerHello
from remote_sdk_transport import SdkPeerReceiver
from remote_session import SdkSessionBoundary
from probe_remote_media_stream import Gst, decode_frames


def probe(capture):
    replay, direct_input, unreliable_input = KcpReassembly(), set(), []
    register_requests = register_results = 0
    for index, (metadata, data) in enumerate(records(capture)):
        operation = metadata.get("operation")
        if operation == "desktop_dispatch":
            try:
                message = DesktopMessage.decode(data)
                if message.group is None and message.kind in (3, 4, 0x1F):
                    direct_input.add(data)
            except ProtocolError:
                pass
        if operation in ("aes_encrypt", "sdk_dispatch_buffer"):
            try:
                message = SdkMessage.decode(data)
            except ProtocolError:
                message = None
            if message and message.kind == 0x060001:
                request = ClientRegisterRequest.decode(message)
                assert request.message().encode() == data
                split = request.license.rfind(":{\n")
                assert split > 0
                assert ClientBootstrap("offline", request.license[:split]).license() == request.license
                register_requests += 1
            if message and message.kind == 0x060002:
                assert ClientRegisterResult.decode(message).code == 0
                register_results += 1
        if operation in ("chacha_encrypt", "chacha_decrypt"):
            try:
                KcpSegment.decode_many(data)
            except ProtocolError:
                message = SdkPeerPacket.decode(data)
                assert message.encode() == data and message.command == 0
                sdk = SdkMessage.decode(message.body)
                desktop = SdkSessionData.decode(sdk).data
                assert SdkSessionData(desktop).message().encode() == message.body
                assert DesktopMessage.decode(desktop).kind == 3
                unreliable_input.append(desktop)
                continue
            replay.feed(stream_key(metadata), data, index)
    assert register_requests and register_results and not replay.errors
    assert unreliable_input and all(data in direct_input for data in unreliable_input)
    video_streams, input_count = [], 0
    control_replies, peer_data_count = [], 0
    for buffer in replay.buffers.values():
        frames = []
        parser, sdk_streams = SdkPeerStream(), {}
        channels = parser.feed(bytes(buffer))
        assert not parser._buffer and b"".join(channel.stream_frame() for channel in channels) == buffer
        sequences = [packet.sequence for packet in channels if isinstance(packet, SdkPeerPacket)
                     and packet.command == 0 and packet.sequence]
        # This capture starts after login traffic. Only the offline replay seeds
        # from its first available data counter; a live network owner must supply
        # the counter established during connection, never infer authorization.
        receiver = SdkPeerReceiver(control_replies.append, receive_sequence=min(sequences) - 1 if sequences else 0)
        for channel in channels:
            for body in receiver.accept(channel):
                peer_data_count += 1
                for sdk in sdk_streams.setdefault("peer", SdkStream()).feed(body):
                    if sdk.kind != 0x020006:
                        continue
                    payload = SdkSessionData.decode(sdk).data
                    desktop = DesktopStream()
                    try:
                        messages = desktop.feed(payload)
                    except ProtocolError:
                        continue  # Other plugin/session data stays private and opaque.
                    if desktop._buffer:
                        continue
                    for message in messages:
                        if message.group == 1 and message.kind == 10:
                            frames.append(VpxH264AccessUnit.decode(ImageFrame.decode(message).payload))
                        elif message.group is None and message.kind in (3, 4, 0x1F):
                            assert message.encode() in direct_input
                            input_count += 1
        assert not receiver.pending and receiver.pending_bytes == 0
        assert all(not stream._buffer for stream in sdk_streams.values())
        if frames:
            video_streams.append(frames)
    assert len(video_streams) == 1 and input_count
    all_frames = video_streams[0]
    frames = all_frames[:3]
    assert len(frames) == 3 and frames[0].keyframe
    assert [frame.frame_id for frame in frames] == [0, 1, 2]
    geometry = frames[0].width, frames[0].height
    assert all((frame.width, frame.height) == geometry for frame in all_frames)
    references = [{"data": frame.data, "pts_ns": index * 1000000000 // 30,
                   "duration": 1000000000 // 30} for index, frame in enumerate(frames)]
    Gst.init(None)
    decoded = decode_frames(frames, references, geometry=geometry, require_distinct=False)
    return {"source_sha256": hashlib.sha256(capture.read_bytes()).hexdigest(), "success": True,
            "client_register_roundtrips": register_requests, "native_login_descriptor_match": True,
            "successful_register_results": register_results, "kcp_streams": len(replay.transports),
            "validated_video_frames": len(all_frames), "initial_frame_ids": [0, 1, 2],
            "decoded_frames": len(decoded), "image_geometry": f"{geometry[0]}x{geometry[1]}",
            "input_envelopes_match_desktop_hooks": input_count, "decoder": "GStreamer libav",
            "unreliable_pointer_envelopes_match_desktop_hooks": len(unreliable_input),
            "all_kcp_peer_streams_roundtrip": True,
            "ordered_peer_data_packets": peer_data_count,
            "peer_data_acknowledgements": sum(packet.command == 2 for packet in control_replies),
            "peer_keepalive_replies": sum(packet.command == 4 for packet in control_replies),
            "offline_receive_counter_seeded": True,
            "network_requests": 0, "portal_requests": 0, "desktop_input_events": 0,
            "production_receiver_ready": SdkSessionBoundary.ready, "raw_content_published": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = probe(args.capture)
    output = json.dumps(result, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(output)
    print(output, end="")


if __name__ == "__main__":
    main()
