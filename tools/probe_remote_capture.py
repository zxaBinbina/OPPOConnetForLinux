#!/usr/bin/env python3
"""Validate recovered Oray framing against a local pcapng; publish counts only."""
from pathlib import Path
from collections import Counter
import argparse
import hashlib
import json
import struct
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from remote_protocol import Handshake, OrayPacket, ProtocolError


def pcapng_packets(path):
    interfaces = []
    endian = "<"
    with path.open("rb") as source:
        while head := source.read(8):
            if len(head) != 8:
                raise ValueError("truncated pcapng header")
            if head[:4] == bytes.fromhex("0a0d0d0a"):
                magic = source.read(4)
                endian = "<" if magic == bytes.fromhex("4d3c2b1a") else ">"
                length = struct.unpack(endian + "I", head[4:])[0]
                if length < 28 or length > 64 * 1024 * 1024:
                    raise ValueError("invalid pcapng section length")
                remainder = source.read(length - 12)
                if len(remainder) != length - 12:
                    raise ValueError("truncated pcapng section")
                interfaces = []
                continue
            kind, length = struct.unpack(endian + "II", head)
            if length < 12 or length > 64 * 1024 * 1024 or length % 4:
                raise ValueError("invalid pcapng block length")
            block = source.read(length - 8)
            if len(block) != length - 8 or struct.unpack_from(endian + "I", block, len(block) - 4)[0] != length:
                raise ValueError("inconsistent pcapng block")
            if kind == 1:
                interfaces.append(struct.unpack_from(endian + "H", block)[0])
            elif kind == 6:
                interface, _, _, captured, _ = struct.unpack_from(endian + "IIIII", block)
                if interface >= len(interfaces) or captured > len(block) - 24:
                    raise ValueError("invalid pcapng packet block")
                yield interfaces[interface], block[20:20 + captured]


def udp_payload(link, packet):
    if link == 1:
        if len(packet) < 14:
            return None
        offset = 14
        ethertype = int.from_bytes(packet[12:14], "big")
        while ethertype in (0x8100, 0x88A8):
            if len(packet) < offset + 4:
                return None
            ethertype = int.from_bytes(packet[offset + 2:offset + 4], "big")
            offset += 4
        if ethertype != 0x800:
            return None
    elif link == 113:
        if len(packet) < 16 or packet[14:16] != b"\x08\x00":
            return None
        offset = 16
    elif link == 101:
        offset = 0
    else:
        return None
    if len(packet) < offset + 20 or packet[offset] >> 4 != 4 or packet[offset + 9] != 17:
        return None
    hlen = (packet[offset] & 15) * 4
    total = int.from_bytes(packet[offset + 2:offset + 4], "big")
    if hlen < 20 or total < hlen + 8 or len(packet) < offset + total:
        return None
    if int.from_bytes(packet[offset + 6:offset + 8], "big") & 0x3FFF:
        return None
    start = offset + hlen
    udp_length = int.from_bytes(packet[start + 4:start + 6], "big")
    if udp_length < 8 or start + udp_length > offset + total:
        return None
    return packet[start + 8:start + udp_length]


def probe(path):
    kinds, errors, tails, extensions = Counter(), Counter(), Counter(), Counter()
    headers = handshakes = frames = 0
    for link, data in pcapng_packets(path):
        frames += 1
        payload = udp_payload(link, data)
        if not payload or payload[:4] != b"oray":
            continue
        try:
            packet = OrayPacket.decode(payload)
            headers += 1
            kinds[f"{packet.kind:02x}"] += 1
            if packet.kind in (0x04, 0xFB, 0x06):
                handshake = Handshake.decode(packet)
                handshakes += 1
                tails[f"{packet.kind:02x}:{handshake.tail.hex()}"] += 1
                extensions[packet.extension.hex()] += 1
        except ProtocolError as error:
            errors[str(error)] += 1
    return {"source_sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "frames": frames,
            "valid_oray_datagrams": headers, "handshakes": handshakes, "types": dict(kinds),
            "handshake_tails": dict(tails), "extensions": dict(extensions), "errors": dict(errors),
            "raw_payloads_published": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    args = parser.parse_args()
    result = probe(args.capture)
    print(json.dumps(result, indent=2))
    raise SystemExit(1 if result["errors"] else 0)
