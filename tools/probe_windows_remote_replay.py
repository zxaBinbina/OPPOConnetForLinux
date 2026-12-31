#!/usr/bin/env python3
"""Validate a private successful Windows recording, without exposing its contents.

Reassembles captured KCP plaintext, decodes the initial H.264 frames and compares
input envelopes against desktop hooks. No network, Portal or input device opens.
"""
from pathlib import Path
from collections import Counter
import argparse
import hashlib
import json
import sys
from urllib.parse import unquote_to_bytes

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / "src"))
from analyze_windows_remote_trace import KcpReassembly, records, stream_key
from remote_media_protocol import ImageFrame, VpxH264AccessUnit
from remote_protocol import DesktopMessage, DesktopStream, KcpSegment, ProtocolError
from remote_sdk_binding import validate_session_name
from remote_sdk_endpoints import SDK_BUILD, parse_sdk_endpoints, registration_extra_fields
from remote_sdk_handshake import PLUGIN_READY, PLUGIN_READY_LEGACY, validate_plugin_confirmation
from remote_sdk_protocol import (CLIENT_LISTEN_STATE, FORWARD_SERVER_HINT, PEER_CONNECT_REQUEST,
                                 ClientBootstrap, ClientListenState, ClientRegisterRequest, ClientRegisterResult,
                                 SdkMessage, SdkPeerHello, SdkPeerPacket, SdkPeerStream, SdkSessionData, SdkStream)
from remote_sdk_routes import (FORWARD_SERVER_REPLY, PEER_CONNECT_REPLY, ForwardServerHint,
                               IPv4Route, PeerConnectOffer)
from remote_sdk_transport import SdkPeerReceiver
from remote_session import SdkSessionBoundary
from probe_remote_media_stream import Gst, decode_frames


def probe(capture):
    replay, direct_input, unreliable_input = KcpReassembly(), set(), []
    register_requests = register_results = 0
    endpoint_transports, listeners, confirmations, openings = set(), Counter(), Counter(), Counter()
    local_route = public_route = None
    direct_offers, forward_results = {}, []
    direct_replies = forward_offers = forward_replies = 0

    def count_confirmation(direction, sdk):
        if sdk.kind in (PLUGIN_READY, PLUGIN_READY_LEGACY):
            validate_plugin_confirmation(sdk)
            confirmations[direction] += 1

    for index, (metadata, data) in enumerate(records(capture)):
        operation = metadata.get("operation")
        if operation == "desktop_dispatch":
            try:
                message = DesktopMessage.decode(data)
                if message.group is None and message.kind in (3, 4, 0x1F):
                    direct_input.add(data)
            except ProtocolError:
                pass
        if operation in ("aes_encrypt", "aes_decrypt", "sdk_dispatch_buffer"):
            try:
                message = SdkMessage.decode(data)
            except ProtocolError:
                message = None
            if message and message.kind == 0x060001 and operation == "aes_encrypt":
                request = ClientRegisterRequest.decode(message)
                assert request.message().encode() == data
                split = request.license.rfind(":{\n")
                assert split > 0
                assert ClientBootstrap("offline", request.license[:split]).license() == request.license
                assert request.sdk_build == SDK_BUILD
                assert request.extra_fields.startswith(b"host=") and request.extra_fields.endswith(b";")
                addresses = unquote_to_bytes(request.extra_fields[5:-1]).decode("ascii")
                assert registration_extra_fields(addresses) == request.extra_fields
                endpoint_transports.update(endpoint.transport for endpoint in parse_sdk_endpoints(addresses))
                local_route = IPv4Route(request.listen_address, request.listen_port)
                register_requests += 1
            if message and message.kind == 0x060002:
                result = ClientRegisterResult.decode(message)
                assert result.code == 0
                public_route = IPv4Route(result.public_address, result.public_port)
                register_results += operation == "sdk_dispatch_buffer"
            if message and message.kind == CLIENT_LISTEN_STATE:
                listener = ClientListenState.decode(message)
                assert listener.message().encode() == data
                listeners["opened" if listener.listening else "closed"] += 1
            if message and operation == "aes_decrypt":
                if message.kind == PEER_CONNECT_REQUEST:
                    offer = PeerConnectOffer.decode(message)
                    direct_offers[offer.correlation] = offer
                elif message.kind == FORWARD_SERVER_HINT:
                    hint = ForwardServerHint.decode(message)
                    forward_results.append(hint.reply(connected=True))
                    forward_offers += 1
            if message and operation == "aes_encrypt":
                if message.kind == PEER_CONNECT_REPLY:
                    offer = direct_offers.pop(message.body[4:20])
                    assert offer.reply(public=public_route, local=local_route).encode() == data
                    probe = offer.probe(public=public_route, local=local_route)
                    assert len(probe) == 116
                    assert (probe[20:26], probe[28:34]) == (message.body[28:34], message.body[20:26])
                    direct_replies += 1
                elif message.kind == FORWARD_SERVER_REPLY:
                    assert forward_results.pop(0).encode() == data
                    forward_replies += 1
        if operation in ("aes_encrypt", "aes_decrypt") and len(data) >= 16:
            # The non-KCP AES path supplies complete buffers without the
            # additional KCP stream length.
            if len(data) == 48 and data[:5] == bytes.fromhex("28000000f4"):
                opening = SdkPeerHello.decode(data)
                validate_session_name(opening.body)
                assert opening.encode() == data
                openings["aes"] += 1
            else:
                sdk = None
                try:
                    packet = SdkPeerPacket.decode(data)
                    if packet.command == 0:
                        sdk = SdkMessage.decode(packet.body)
                except ProtocolError:
                    pass
                if sdk is not None:
                    count_confirmation("aes", sdk)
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
            if isinstance(channel, SdkPeerHello):
                validate_session_name(channel.body)
                openings["kcp"] += 1
            for body in receiver.accept(channel):
                peer_data_count += 1
                for sdk in sdk_streams.setdefault("peer", SdkStream()).feed(body):
                    count_confirmation("kcp", sdk)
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
    assert listeners["opened"] == listeners["closed"] > 0 and sum(confirmations.values()) > 0
    assert openings["aes"] and openings["kcp"]
    assert direct_replies and forward_offers == forward_replies > 0 and not direct_offers and not forward_results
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
            "register_build": SDK_BUILD, "registration_endpoint_transports": sorted(endpoint_transports),
            "native_endpoint_encoding_match": True, "sdk_listener_notices": dict(listeners),
            "validated_business_openings": dict(openings), "plugin_confirmations": dict(confirmations),
            "direct_route_replies_match": direct_replies, "forward_route_replies_match": forward_replies,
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
