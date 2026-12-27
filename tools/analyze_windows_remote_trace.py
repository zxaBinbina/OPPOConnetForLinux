#!/usr/bin/env python3
"""Analyze local trace metadata without printing raw screen/input/credentials."""
from pathlib import Path
from collections import Counter
import argparse
import hashlib
import json
import struct
import sys

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / "src"))
from remote_protocol import DesktopMessage, DesktopStream, KcpSegment, KcpStream, MAX_MESSAGE, ProtocolError, decode_input
from remote_media_protocol import FrameFeedback, H264AccessUnit, ImageFrame, VpxH264AccessUnit
from remote_sdk_protocol import SdkMessage, SdkStream, SdkPeerPacket, SdkPeerStream, SdkSessionData, SdkPeerHello

HEADER = struct.Struct("<II")
DATA_TRANSFER_TYPES = {"querylockstatus", "querylockstatusresult", "quicklogin", "quickloginresult",
                       "lockstatuschange", "battery", "fileneg"}
SDK_PREFIXES = (bytes(8), bytes.fromhex("0000000040100000"))


def stream_key(metadata):
    return tuple(metadata.get(key) for key in ("pid", "module", "context", "session", "channel", "direction"))


class DesktopStatistics:
    def __init__(self):
        self.kinds, self.media, self.inputs = Counter(), Counter(), Counter()
        self.markers, self.geometry = Counter(), Counter()
        self.bytes = 0

    def count(self, messages):
        for message in messages:
            self.bytes += len(message.encode())
            self.kinds[message.type_label] += 1
            if message.group == 1 and message.kind in (2, 8, 9, 10, 11):
                try:
                    frame = ImageFrame.decode(message)
                    family = {2: "jpeg", 8: "zip", 9: "h264_legacy", 10: "vpx", 11: "rapid"}[message.kind]
                    if message.kind == 9:
                        unit = H264AccessUnit.decode(frame.payload)
                    elif message.kind == 10 and len(frame.payload) >= 20 and frame.payload[12] == 3:
                        unit = VpxH264AccessUnit.decode(frame.payload)
                        family = "vpx_h264"
                    else:
                        unit = None
                    self.media[family] += 1
                    if unit:
                        self.geometry[f"{unit.width}x{unit.height}"] += 1
                except ProtocolError:
                    self.media["unresolved_image_payload"] += 1
            if message.group == 1 and message.kind == 0x0F and not message.body:
                self.markers[str(message.header_flags[1])] += 1
            try:
                event = decode_input(message)
            except ProtocolError:
                self.inputs["invalid"] += 1
                continue
            if not event:
                continue
            if event["type"] == "pointer":
                name = {1: "move", 2: "left_down", 3: "left_up", 4: "left_double_click",
                        5: "right_down", 6: "right_up", 7: "right_double_click", 8: "middle_down",
                        9: "middle_up", 10: "middle_double_click", 11: "wheel",
                        14: "xbutton1_down", 15: "xbutton1_up", 17: "xbutton2_down", 18: "xbutton2_up"}
                self.inputs["pointer_" + name.get(event["opcode"], "unknown")] += 1
            elif event["type"] == "key":
                self.inputs["key_down" if event["pressed"] else "key_up"] += 1
            elif event["type"] == "text":
                self.inputs["text_messages"] += 1
                self.inputs["text_code_units"] += struct.unpack_from("<I", message.body)[0]
            else:
                self.inputs[event["type"]] += 1

    def result(self):
        return {"message_types": dict(self.kinds), "media_formats": dict(self.media),
                "input_events": dict(self.inputs), "frame_end_markers": dict(self.markers),
                "image_geometry": dict(self.geometry)}


class PeerStatistics:
    def __init__(self):
        self.desktop = DesktopStatistics()
        self.sdk_streams = {}
        self.commands, self.sdk_kinds, self.errors = Counter(), Counter(), Counter()
        self.peers = set()
        self.hellos = self.unclassified = 0

    def count(self, key, message, *, unreliable=False):
        if isinstance(message, SdkPeerHello):
            self.hellos += 1
            return
        self.commands[str(message.command)] += 1
        self.peers.add(key)
        if message.command != 0:
            return
        try:
            if unreliable:
                messages = [SdkMessage.decode(message.body)]
            else:
                messages = self.sdk_streams.setdefault(key, SdkStream()).feed(message.body)
            for sdk in messages:
                self.sdk_kinds[f"{sdk.kind:06x}"] += 1
                if sdk.kind != 0x020006:
                    continue
                payload = SdkSessionData.decode(sdk).data
                # SDK session data buffers can belong to other plugins too.
                # A complete per-buffer length is not a desktop channel binding.
                parser = DesktopStream()
                try:
                    desktop = parser.feed(payload)
                except ProtocolError:
                    self.unclassified += 1
                    continue
                if (not desktop or parser._buffer or any(message.group is None and message.kind not in (3, 4, 0x1F)
                                                        for message in desktop)):
                    self.unclassified += 1
                    continue
                self.desktop.count(desktop)
        except ProtocolError:
            self.errors["invalid_sdk_or_desktop_payload"] += 1

    def result(self):
        return {"peer_streams": len(self.peers), "peer_packet_commands": dict(self.commands),
                "sdk_message_types": dict(self.sdk_kinds), "errors": dict(self.errors),
                "legacy_peer_openings": self.hellos, "unclassified_session_data_buffers": self.unclassified,
                "pending_sdk_bytes": sum(len(stream._buffer) for stream in self.sdk_streams.values()),
                "pending_desktop_bytes": 0,
                **self.desktop.result()}


def validated_desktop_messages(data):
    """Locate only recovered, structurally validated envelopes in an offline stream.

    SDK negotiation bytes before/between them remain opaque. This is not the
    production framing/authentication adapter and never authorizes input.
    """
    offset = 0
    while offset + 8 <= len(data):
        length = struct.unpack_from("<I", data, offset)[0]
        kind = data[offset + 4]
        end = offset + length + 8
        if not 0 <= length <= MAX_MESSAGE - 8 or end > len(data) or kind not in (1, 3, 4, 0x1F):
            offset += 1
            continue
        try:
            message = DesktopMessage.decode(bytes(data[offset:end]))
            if message.group == 1:
                if message.kind in (9, 10):
                    frame = ImageFrame.decode(message)
                    (H264AccessUnit if message.kind == 9 else VpxH264AccessUnit).decode(frame.payload)
                elif message.kind == 0x0F and not message.body:
                    pass
                elif message.kind == 0x19:
                    FrameFeedback.decode(message)
                elif message.kind == 0x0C and len(message.body) == 20:
                    width, height = struct.unpack_from("<HH", message.body)
                    if not width or not height or message.body[16] not in (8, 16, 24, 32):
                        raise ProtocolError("invalid image info")
                else:
                    raise ProtocolError("unrecovered desktop envelope")
            elif message.kind in (3, 4):
                if len(message.body) != (8 if message.kind == 3 else 4):
                    raise ProtocolError("invalid input body length")
                decode_input(message)
            else:
                event = decode_input(message)
                if not event or len(message.body) != 4 + 2 * struct.unpack_from("<I", message.body)[0]:
                    raise ProtocolError("invalid text body length")
        except ProtocolError:
            offset += 1
            continue
        yield message
        offset = end


class KcpReassembly:
    """Passive, bounded reassembly of each captured transport direction from SN=0."""
    def __init__(self):
        self.transports, self.buffers, self.failed = {}, {}, set()
        self.errors = Counter()

    def feed(self, key, data, now):
        if key in self.failed:
            return
        if key not in self.transports:
            if len(self.transports) >= 64:
                self.errors["stream_limit"] += 1
                self.failed.add(key)
                return
            self.transports[key] = KcpStream(window=65535, stream_mode=True)
            self.buffers[key] = bytearray()
        transport, buffer = self.transports[key], self.buffers[key]
        try:
            transport.input(data, now)
            while (chunk := transport.receive()) is not None:
                if len(buffer) + len(chunk) > MAX_MESSAGE:
                    raise ProtocolError("passive stream byte limit")
                buffer.extend(chunk)
            # Discard ACKs locally; no socket is created and nothing is sent.
            transport.flush(now)
        except ProtocolError:
            self.errors["invalid_or_oversized_stream"] += 1
            self.failed.add(key)

    def result(self):
        statistics, peer_bytes = PeerStatistics(), 0
        unresolved = 0
        for key, buffer in self.buffers.items():
            if not buffer:
                continue
            if (len(buffer) >= 8 and 12 <= struct.unpack_from("<I", buffer)[0] <= MAX_MESSAGE - 4
                    and (buffer[:4] == buffer[4:8] or buffer[:8] == bytes.fromhex("3000000028000000"))):
                parser = SdkPeerStream()
                try:
                    channels = parser.feed(bytes(buffer))
                except ProtocolError:
                    unresolved += 1
                    continue
                peer_bytes += len(buffer) - len(parser._buffer)
                for message in channels:
                    statistics.count(key, message)
            else:
                # Early recorder profiles may expose desktop data directly.
                # Such streams are not claimed as verified SDK peer framing.
                unresolved += 1
                for message in validated_desktop_messages(buffer):
                    statistics.desktop.count([message])
        validated_bytes = statistics.desktop.bytes
        total = sum(map(len, self.buffers.values()))
        return {"streams": len(self.transports), "contiguous_bytes": total,
                "validated_sdk_peer_bytes": peer_bytes, "unresolved_sdk_peer_streams": unresolved,
                "validated_desktop_bytes": validated_bytes, "envelope_or_unrecovered_bytes": total - validated_bytes,
                "pending_segments": sum(len(transport._received) for transport in self.transports.values()),
                **statistics.result(), "transport_errors": dict(self.errors),
                "scope": "SDK peer packets and desktop messages in contiguous KCP byte streams; distinct from hook observations"}


def records(path):
    with path.open("rb") as source:
        while header := source.read(8):
            if len(header) != 8:
                raise ValueError("truncated record header")
            meta_length, data_length = HEADER.unpack(header)
            if meta_length > 65536 or data_length > 2 * 1024 * 1024:
                raise ValueError("record limit exceeded")
            metadata = source.read(meta_length)
            data = source.read(data_length)
            if len(metadata) != meta_length or len(data) != data_length:
                raise ValueError("truncated record")
            yield json.loads(metadata), data


def analyze(path, *, reassemble_kcp=False):
    operations, streams = Counter(), {}
    framing, kcp_commands, sizes = Counter(), Counter(), Counter()
    data_transfer_types = Counter()
    sdk_streams, sdk_prefixes, sdk_kinds = {}, {}, Counter()
    statistics = DesktopStatistics()
    unreliable = PeerStatistics()
    replay = KcpReassembly() if reassemble_kcp else None
    total = 0

    for index, (metadata, data) in enumerate(records(path)):
        operations[metadata.get("operation", metadata.get("event", "unknown"))] += 1
        if not data:
            continue
        total += len(data)
        sizes[len(data)] += 1
        if metadata.get("operation") in ("session_send_data", "session_recv_data"):
            try:
                value = json.loads(data)
            except (ValueError, UnicodeDecodeError):
                value = None
            if (isinstance(value, dict) and isinstance(value.get("dateTransEvent"), str)
                    and isinstance(value.get("dateTransType"), str)
                    and isinstance(value.get("dateTransMsgBody"), (dict, str))):
                kind = value["dateTransType"].lower()
                # Only publish known protocol labels, never arbitrary user text.
                data_transfer_types[kind if kind in DATA_TRANSFER_TYPES else "unknown"] += 1
                framing["sdk_data_transfer_json"] += 1
                continue
            if value is not None:
                framing["sdk_session_json"] += 1
                continue
        key = stream_key(metadata)
        if len(data) >= 20 and data[0] in (0x51, 0x52, 0x53, 0x54):
            try:
                segments = KcpSegment.decode_many(data)
                for segment in segments:
                    kcp_commands[hex(segment.command)] += 1
                framing["private_kcp"] += 1
                if replay:
                    replay.feed(key, data, index)
                continue
            except ProtocolError:
                pass
        if (metadata.get("operation", "").startswith("chacha_") and len(data) >= 12
                and struct.unpack_from("<I", data)[0] == len(data) and data[5] <= 4):
            try:
                message = SdkPeerPacket.decode(data)
                unreliable.count(key, message, unreliable=True)
                framing["sdk_peer_datagram"] += 1
                continue
            except ProtocolError:
                pass
        # SDK framing has no magic. Auto-detection uses only the pinned zero
        # prefix and bounded total length; explicit sdk20 metadata also permits
        # nonzero opaque fields. Once selected, every session keeps its own parser.
        candidate = sdk_prefixes.pop(key, b"") + data
        sdk_candidate = metadata.get("framing") == "sdk20" or key in sdk_streams
        if not sdk_candidate and any(candidate[:8] == prefix[:min(8, len(candidate))] for prefix in SDK_PREFIXES):
            if len(candidate) < 12:
                sdk_prefixes[key] = candidate
                continue
            sdk_candidate = 20 <= struct.unpack_from("<I", candidate, 8)[0] <= 8 * 1024 * 1024
        if sdk_candidate:
            sdk = sdk_streams.setdefault(key, SdkStream())
            try:
                messages = sdk.feed(candidate)
                if messages:
                    framing["sdk20_stream"] += 1
                    for message in messages:
                        sdk_kinds[f"{message.kind:06x}"] += 1
            except ProtocolError:
                sdk_streams.pop(key, None)
                framing["unresolved_sdk_framing"] += 1
            continue
        if metadata.get("operation", "").startswith(("aes_", "chacha_", "sdk_dispatch_")):
            framing["unresolved_transport_payload"] += 1
            continue
        data = candidate
        stream = streams.setdefault(key, DesktopStream())
        try:
            messages = stream.feed(data)
            if messages:
                framing["direct_desktop_stream"] += 1
                statistics.count(messages)
        except ProtocolError:
            streams[key] = DesktopStream()
            framing["unresolved_outer_framing"] += 1
            # Search only validated complete nested envelopes; do not print bodies.
            for offset in range(min(128, max(0, len(data) - 15))):
                outer = struct.unpack_from("<I", data, offset)[0]
                if not 8 <= outer <= len(data) - offset - 8:
                    continue
                try:
                    message = DesktopMessage.decode(data[offset:offset + outer + 8])
                    statistics.count([message])
                    framing[f"nested_desktop_offset_{offset}"] += 1
                    break
                except ProtocolError:
                    continue
    result = {"source_sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "data_bytes": total,
            "operations": dict(operations), "framing": dict(framing), **statistics.result(),
            "data_transfer_types": dict(data_transfer_types),
            "sdk_message_types": dict(sdk_kinds),
            "kcp_commands": dict(kcp_commands), "common_sizes": sizes.most_common(12),
            "raw_content_published": False}
    if replay:
        result["kcp_reassembly"] = replay.result()
    if unreliable.commands:
        result["unreliable_peer_packets"] = unreliable.result()
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--reassemble-kcp", action="store_true", help="Passively inspect contiguous KCP byte streams")
    args = parser.parse_args()
    result = analyze(args.capture, reassemble_kcp=args.reassemble_kcp)
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n")
    print(text)
