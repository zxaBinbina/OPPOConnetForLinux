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
from remote_protocol import DesktopMessage, DesktopStream, KcpSegment, ProtocolError
from remote_media_protocol import H264AccessUnit, ImageFrame
from remote_sdk_protocol import SdkStream

HEADER = struct.Struct("<II")
DATA_TRANSFER_TYPES = {"querylockstatus", "querylockstatusresult", "quicklogin", "quickloginresult",
                       "lockstatuschange", "battery", "fileneg"}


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


def analyze(path):
    operations, streams, kinds = Counter(), {}, Counter()
    framing, kcp_commands, sizes = Counter(), Counter(), Counter()
    data_transfer_types = Counter()
    sdk_streams, sdk_prefixes, sdk_kinds, media_formats = {}, {}, Counter(), Counter()
    total = 0

    def count_desktop(messages):
        for message in messages:
            kinds[message.type_label] += 1
            if message.group == 1 and message.kind in (2, 8, 9, 10, 11):
                try:
                    frame = ImageFrame.decode(message)
                    if message.kind == 9:
                        H264AccessUnit.decode(frame.payload)
                    media_formats[{2: "jpeg", 8: "zip", 9: "h264_legacy", 10: "vpx", 11: "rapid"}[message.kind]] += 1
                except ProtocolError:
                    media_formats["unresolved_image_payload"] += 1

    for metadata, data in records(path):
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
        stream_key = (metadata.get("pid"), metadata.get("module"), metadata.get("context"),
                      metadata.get("session"), metadata.get("channel"), metadata.get("direction"))
        if len(data) >= 20 and data[0] in (0x51, 0x52, 0x53, 0x54):
            try:
                segments = KcpSegment.decode_many(data)
                for segment in segments:
                    kcp_commands[hex(segment.command)] += 1
                framing["private_kcp"] += 1
                continue
            except ProtocolError:
                pass
        # SDK framing has no magic. Auto-detection uses only the pinned zero
        # prefix and bounded total length; explicit sdk20 metadata also permits
        # nonzero opaque fields. Once selected, every session keeps its own parser.
        candidate = sdk_prefixes.pop(stream_key, b"") + data
        sdk_candidate = metadata.get("framing") == "sdk20" or stream_key in sdk_streams
        if not sdk_candidate and candidate[:min(8, len(candidate))] == bytes(min(8, len(candidate))):
            if len(candidate) < 12:
                sdk_prefixes[stream_key] = candidate
                continue
            sdk_candidate = 20 <= struct.unpack_from("<I", candidate, 8)[0] <= 8 * 1024 * 1024
        if sdk_candidate:
            sdk = sdk_streams.setdefault(stream_key, SdkStream())
            try:
                messages = sdk.feed(candidate)
                if messages:
                    framing["sdk20_stream"] += 1
                    for message in messages:
                        sdk_kinds[f"{message.kind:06x}"] += 1
            except ProtocolError:
                sdk_streams.pop(stream_key, None)
                framing["unresolved_sdk_framing"] += 1
            continue
        data = candidate
        stream = streams.setdefault(stream_key, DesktopStream())
        try:
            messages = stream.feed(data)
            if messages:
                framing["direct_desktop_stream"] += 1
                count_desktop(messages)
        except ProtocolError:
            streams[stream_key] = DesktopStream()
            framing["unresolved_outer_framing"] += 1
            # Search only validated complete nested envelopes; do not print bodies.
            for offset in range(min(128, max(0, len(data) - 15))):
                outer = struct.unpack_from("<I", data, offset)[0]
                if not 8 <= outer <= len(data) - offset - 8:
                    continue
                try:
                    message = DesktopMessage.decode(data[offset:offset + outer + 8])
                    count_desktop([message])
                    framing[f"nested_desktop_offset_{offset}"] += 1
                    break
                except ProtocolError:
                    continue
    return {"source_sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "data_bytes": total,
            "operations": dict(operations), "framing": dict(framing), "message_types": dict(kinds),
            "data_transfer_types": dict(data_transfer_types),
            "sdk_message_types": dict(sdk_kinds), "media_formats": dict(media_formats),
            "kcp_commands": dict(kcp_commands), "common_sizes": sizes.most_common(12),
            "raw_content_published": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = analyze(args.capture)
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n")
    print(text)
