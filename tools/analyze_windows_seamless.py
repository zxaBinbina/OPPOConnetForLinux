#!/usr/bin/env python3
"""Publish only bounded, allowlisted protocol statistics from a local LAN trace."""
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
import argparse
import hashlib
import ipaddress
import json
import math
import re
import struct

from trace_windows_seamless import LIMIT, MAX_SAMPLE, OPERATIONS, RecordReadError, records

SCP_HEADER = struct.Struct(">BBHHHI")
SCP_TYPES = {0: "Hello", 1: "Sync", 2: "SyncSecure", 3: "Ukey2Init", 4: "Ukey2Finished",
             5: "OobkeyBuild", 6: "OobkeyProcess", 7: "OobkeyFinished", 65535: "Disconnect"}
KEY_TYPES = {0: "EMPTY", 1: "UKEY2", 2: "OOBKEY", 3: "BOTH"}
OOB_OPERATIONS = {0, 1, 200, 201, 202, 203, 204, 205}
OOB_FIELDS = {"op", "ver", "account_type", "id", "key_id", "key_list_ver", "region", "salt", "ts",
              "ets", "tpk", "tpks", "pk", "pkv", "pks", "keyId", "type", "keyListVer", "version"}
SCP_PORTS = {10152, 10502}
SDP_METHODS = {"ANNOUNCE", "SENSELESS", "SENSELESS-ACK", "GOODBYE", "QUERY", "PING", "PONG"}
SDP_FIELDS = {"NS", "DSP", "CSP", "DMS", "DT", "DN", "VIRTUAL_IP", "NSDATA", "SWH", "DLT", "RID"}
MAX_CONNECTIONS = 512
MAX_SESSIONS = 512
MAX_EVENTS = 256
MAX_SDP_IDENTITIES = 4096
MAX_RECORDS = 200000


class AnalysisLimitError(ValueError):
    pass


def varint(data, offset):
    value = 0
    for shift in range(0, 70, 7):
        if offset >= len(data):
            raise ValueError("incomplete protobuf varint")
        byte = data[offset]
        offset += 1
        if shift == 63 and byte > 1:
            raise ValueError("protobuf varint overflow")
        value |= (byte & 127) << shift
        if byte < 128:
            return value, offset
    raise ValueError("protobuf varint overflow")


def protobuf(data):
    """Decode wire framing only; never stringify unknown fields or their values."""
    result = []
    offset = 0
    while offset < len(data):
        tag, offset = varint(data, offset)
        number, wire = tag >> 3, tag & 7
        if not 0 < number < (1 << 29):
            raise ValueError("invalid protobuf tag")
        if wire == 0:
            value, offset = varint(data, offset)
        elif wire == 2:
            length, offset = varint(data, offset)
            if length > len(data) - offset:
                raise ValueError("incomplete protobuf field")
            value, offset = data[offset:offset + length], offset + length
        elif wire in (1, 5):
            length = 8 if wire == 1 else 4
            if length > len(data) - offset:
                raise ValueError("incomplete protobuf field")
            value, offset = data[offset:offset + length], offset + length
        else:
            raise ValueError("unsupported protobuf wire type")
        result.append((number, wire, value))
    return result


def wrapper(data):
    kind, body, seen = 0, b"", set()
    for number, wire, value in protobuf(data):
        if number in (1, 2):
            if number in seen or wire != (0 if number == 1 else 2):
                raise ValueError("invalid SCP wrapper")
            seen.add(number)
            if number == 1:
                kind = value
            else:
                body = value
    return kind, body


def json_object(data):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON field")
            result[key] = value
        return result
    value = json.loads(data, object_pairs_hook=unique,
                       parse_constant=lambda _value: (_ for _ in ()).throw(ValueError("invalid JSON constant")))
    if not isinstance(value, dict):
        raise ValueError("OOB body is not an object")
    return value


def value_shape(value):
    if isinstance(value, str):
        return {"type": "string", "bytes": len(value.encode("utf-8"))}
    if type(value) is int:
        return {"type": "integer", "digits": len(str(value).lstrip("-"))}
    if value is None:
        return {"type": "null"}
    if type(value) is bool:
        return {"type": "boolean"}
    if isinstance(value, list):
        return {"type": "array", "items": len(value)}
    if isinstance(value, dict):
        return {"type": "object", "fields": len(value)}
    return {"type": "other"}


def oob_shape(data):
    value = json_object(data)
    operation = value.get("op")
    result = {"operation": operation if type(operation) is int and operation in OOB_OPERATIONS else "unknown",
              "fields": {key: value_shape(value[key]) for key in sorted(OOB_FIELDS & value.keys())},
              "unknown_fields": len(value.keys() - OOB_FIELDS)}
    version = value.get("ver")
    offered = version[0] if isinstance(version, list) and len(version) == 1 else version
    if type(offered) in (str, int) and offered in ("2", "02", "512", 2, 512):
        result["version_enum"] = "2" if offered in ("2", "02", 2) else "512"
        result["version_type"] = ("string" if type(offered) is str else "integer") + ("_array" if isinstance(version, list) else "")
    return result


def endpoint(value):
    if (not isinstance(value, dict) or not isinstance(value.get("ip"), str)
            or type(value.get("port")) is not int or not 0 < value["port"] <= 65535):
        return None
    try:
        address = ipaddress.ip_address(value.get("ip", ""))
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return str(address), value["port"]


def timestamp(metadata):
    value = metadata.get("time")
    return value if type(value) in (int, float) and 0 <= value <= 10 ** 15 and math.isfinite(value) else None


def delta(start, end):
    if start is None or end is None or not 0 <= end - start <= 300000:
        return None
    return round(end - start, 3)


def sdp_packet(data):
    if len(data) > 4096 or not data.endswith(b"\r\n\r\n"):
        return None
    try:
        lines = data.decode("utf-8").split("\r\n")
    except UnicodeError:
        return None
    words = lines[0].split(" ")
    if len(words) != 3 or words[0] not in SDP_METHODS or words[1:] != ["*", "HTTP/1.1"]:
        return None
    headers = {}
    for line in lines[1:]:
        if not line:
            continue
        key, separator, value = line.partition(":")
        if not separator:
            return None
        key = key.strip().upper()
        if key in headers:
            return None
        headers[key] = value.strip()
    if headers.get("MAN") != '"sdp/1"':
        return None
    if words[0] not in {"PING", "PONG"} and headers.get("NS") != "scp.device":
        return None
    def hexadecimal(name, size):
        value = headers.get(name, "")
        return value.upper() if re.fullmatch(r"[0-9a-fA-F]{" + str(size) + "}", value) else None
    return {"method": words[0], "pdid": hexadecimal("PDID", 12), "ad": hexadecimal("AD", 6),
            "field_lengths": {name: len(headers[name].encode("utf-8")) for name in SDP_FIELDS & headers.keys()}}


@dataclass
class Session:
    index: int
    connection_index: int
    started: object
    ended: object = None
    initiator: str = "unknown"
    finished: bool = False
    counts: Counter = field(default_factory=Counter)
    key_types: dict = field(default_factory=lambda: {"tx": Counter(), "rx": Counter()})
    events: list = field(default_factory=list)
    event_times: list = field(default_factory=list)
    omitted: int = 0

    def add(self, event, time):
        if time is not None:
            self.started = time if self.started is None else min(self.started, time)
            self.ended = time if self.ended is None else max(self.ended, time)
        self.counts[event["type"]] += 1
        if len(self.events) < MAX_EVENTS:
            self.events.append(event)
            self.event_times.append(time)
        else:
            self.omitted += 1

    def public(self):
        return {"index": self.index, "connection_index": self.connection_index,
                "initiator": self.initiator, "frames": sum(self.counts.values()),
                "types": dict(self.counts), "oob_finished_observed": self.finished,
                "sync_key_types": {direction: dict(counts) for direction, counts in self.key_types.items()},
                "duration_ms": delta(self.started, self.ended),
                "events": [{**event, "offset_ms": delta(self.started, time)} for event, time in zip(self.events, self.event_times)],
                "omitted_events": self.omitted}


@dataclass
class Connection:
    index: int
    buffers: dict = field(default_factory=lambda: {"tx": bytearray(), "rx": bytearray()})
    active: dict = field(default_factory=dict)
    buffer_times: dict = field(default_factory=lambda: {"tx": None, "rx": None})


class Analyzer:
    def __init__(self):
        self.record_count = self.data_bytes = self.self_loops = self.invalid_metadata = 0
        self.operations = Counter()
        self.connections = {}
        self.sessions = []
        self.framing = Counter()
        self.sdp = Counter()
        self.sdp_lengths = {}
        self.local_pdid = set()
        self.local_ad = set()

    def record(self, metadata, data):
        self.record_count += 1
        if self.record_count > MAX_RECORDS:
            raise AnalysisLimitError("record budget exceeded")
        self.data_bytes += len(data)
        operation = metadata.get("operation")
        known_operation = isinstance(operation, str) and operation in OPERATIONS
        self.operations[operation if known_operation else "unknown"] += 1
        if not known_operation:
            self.invalid_metadata += 1
            return
        direction = metadata.get("direction")
        local, peer = endpoint(metadata.get("local")), endpoint(metadata.get("peer"))
        if direction not in ("tx", "rx") or not (local or peer):
            self.invalid_metadata += 1
            return
        if local and peer and local[0] == peer[0] and local[0] not in ("0.0.0.0", "::"):
            self.self_loops += 1
            return
        packet = sdp_packet(data)
        if packet:
            key = (direction, packet["method"], packet["pdid"], packet["ad"])
            if key not in self.sdp and len(self.sdp) >= MAX_SDP_IDENTITIES:
                raise AnalysisLimitError("SDP identity budget exceeded")
            self.sdp[key] += 1
            self.sdp_lengths.setdefault(key, Counter()).update(packet["field_lengths"].items())
            if direction == "tx":
                if packet["pdid"]: self.local_pdid.add(packet["pdid"])
                if packet["ad"]: self.local_ad.add(packet["ad"])
            return
        if metadata.get("datagram") is True or operation in {"sendto", "recvfrom", "WSASendTo", "WSARecvFrom"}:
            self.framing["unrecognized_datagram"] += 1
            return
        if not any(value and value[1] in SCP_PORTS for value in (local, peer)):
            self.framing["other_tcp_sample"] += 1
            return
        pid, socket = metadata.get("pid"), metadata.get("socket")
        if type(pid) is not int or pid < 0 or not isinstance(socket, str) or not re.fullmatch(r"0x[0-9a-fA-F]{1,16}", socket):
            self.invalid_metadata += 1
            return
        key = pid, socket.lower(), local, peer
        connection = self.connections.get(key)
        if connection is None:
            if len(self.connections) >= MAX_CONNECTIONS:
                raise AnalysisLimitError("TCP connection budget exceeded")
            connection = self.connections[key] = Connection(len(self.connections) + 1)
        buffer = connection.buffers[direction]
        if not buffer:
            connection.buffer_times[direction] = timestamp(metadata)
        buffer.extend(data)
        while len(buffer) >= SCP_HEADER.size:
            b0, b1, length, flags, _reserved, sid = SCP_HEADER.unpack_from(buffer)
            if b0 >> 6 != 1:
                self.framing["invalid_scp_header"] += 1
                buffer.clear()
                break
            total = SCP_HEADER.size + length
            if len(buffer) < total:
                break
            payload = bytes(buffer[SCP_HEADER.size:total])
            del buffer[:total]
            self.frame(connection, direction, b1, flags, sid, payload, connection.buffer_times[direction])
            connection.buffer_times[direction] = timestamp(metadata) if buffer else None

    def frame(self, connection, direction, b1, flags, sid, payload, time):
        encrypted, structure, server = bool(b1 & 8), b1 & 3, bool(b1 & 4)
        session = connection.active.get(sid)
        decoded = None
        # A complete, explicit plaintext Hello request starts a new generation.
        # All other payloads after OOB Finished remain opaque, even without 0x08.
        if not encrypted and structure == 0 and flags == 2 and not server:
            try:
                kind, body = wrapper(payload)
                hello = protobuf(body)
                string_fields = [(number, value) for number, wire, value in hello if number in (2, 3) and wire == 2]
                strings = dict(string_fields)
                if (kind == 0 and len(string_fields) == 2 and len(strings) == 2
                        and all(0 < len(strings.get(number, b"")) <= 256 for number in (2, 3))
                        and all(strings[number].decode("utf-8") for number in (2, 3))):
                    decoded = kind, body
                    # A server reply can be captured while a client Hello is
                    # still split across this direction's records.
                    if session is None or session.finished or session.initiator != "unknown" or set(session.counts) != {"Hello"}:
                        session = None
            except (ValueError, UnicodeError):
                pass
        if session is None:
            if len(self.sessions) >= MAX_SESSIONS:
                raise AnalysisLimitError("SCP session budget exceeded")
            session = Session(len(self.sessions) + 1, connection.index, time)
            self.sessions.append(session)
            connection.active[sid] = session
        if decoded is not None:
            session.initiator = "windows" if direction == "tx" else "phone"
        event = {"direction": direction, "payload_bytes": len(payload), "encrypted_flag": encrypted}
        if session.finished:
            event["type"] = "opaque_after_oob_finished"
        elif encrypted:
            event["type"] = "encrypted_payload"
        elif structure != 0:
            event["type"] = "raw_interaction" if structure == 1 else "unknown_structure"
        else:
            try:
                kind, body = decoded if decoded is not None else wrapper(payload)
                event.update(type=SCP_TYPES.get(kind, "unknown_wrapper"), body_bytes=len(body))
                if kind == 1:
                    keys = [value for number, wire, value in protobuf(body) if number == 2 and wire == 0]
                    label = KEY_TYPES.get(keys[0] if len(keys) == 1 else 0 if not keys else -1, "unknown")
                    session.key_types[direction][label] += 1
                    event["key_type"] = label
                if kind in (5, 6):
                    try: event["oob"] = oob_shape(body)
                    except (ValueError, UnicodeError, RecursionError): event["oob"] = {"format": "unrecognized"}
                if kind == 7:
                    session.finished = True
            except ValueError:
                event["type"] = "unrecognized_plaintext_wrapper"
        self.framing[event["type"]] += 1
        session.add(event, time)

    def public(self):
        methods = {"tx": Counter(), "rx": Counter()}
        comparisons = Counter()
        fields = {}
        self_loop_records = self.self_loops
        for key, count in self.sdp.items():
            direction, method, pdid, ad = key
            if direction == "rx" and pdid is not None and pdid in self.local_pdid:
                self_loop_records += count
                continue
            methods[direction][method] += count
            if direction == "rx":
                comparisons["unavailable" if ad is None or not self.local_ad else "equal" if ad in self.local_ad else "different"] += count
            for (name, length), occurrences in self.sdp_lengths[key].items():
                fields.setdefault(name, Counter())[length] += occurrences
        compared = comparisons["equal"] + comparisons["different"]
        incomplete = sum(bool(buffer) for connection in self.connections.values() for buffer in connection.buffers.values())
        incomplete_bytes = sum(len(buffer) for connection in self.connections.values() for buffer in connection.buffers.values())
        return {"records": self.record_count, "data_bytes": self.data_bytes, "operations": dict(self.operations),
                "invalid_metadata_records": self.invalid_metadata, "self_loop_records_skipped": self_loop_records,
                "sdp": {"methods": {direction: dict(counts) for direction, counts in methods.items()},
                        "digest_comparison": dict(comparisons),
                        "all_peer_digests_match": None if not compared else comparisons["different"] == 0,
                        "field_byte_lengths": {name: [[size, count] for size, count in sorted(counts.items())] for name, counts in sorted(fields.items())}},
                "tcp_connections": len(self.connections), "scp_sessions": len(self.sessions),
                "framing": dict(self.framing), "incomplete_tcp_streams": incomplete,
                "incomplete_tcp_bytes": incomplete_bytes, "sessions": [session.public() for session in self.sessions],
                "raw_content_published": False, "account_values_published": False,
                "linux_account_authentication_verified": False}


def analyze(path, *, recover=False):
    path = Path(path)
    size = path.stat().st_size
    if size > LIMIT:
        raise AnalysisLimitError("input file exceeds trace limit")
    analyzer = Analyzer()
    failure = None
    try:
        for metadata, data in records(path):
            analyzer.record(metadata, data)
    except RecordReadError as error:
        if not recover:
            raise
        failure = error.details
    digest = hashlib.sha256()
    with path.open("rb") as source:
        hashed_bytes = 0
        while block := source.read(65536):
            hashed_bytes += len(block)
            if hashed_bytes > LIMIT:
                raise AnalysisLimitError("input file exceeds trace limit")
            digest.update(block)
    prefix = failure["offset"] if failure else size
    return {"source_sha256": digest.hexdigest(), "file_bytes": size,
            "complete_prefix_bytes": prefix, "discarded_tail_bytes": size - prefix,
            "recovery_requested": recover, "record_error": failure, **analyzer.public()}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("--recover", action="store_true", help="Explicitly analyze only the complete prefix of a damaged trace")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    try:
        result = analyze(args.capture, recover=args.recover)
    except RecordReadError as error:
        print(json.dumps({"error": "invalid_trace", "details": error.details}, ensure_ascii=False))
        return 2
    except (AnalysisLimitError, OSError):
        print(json.dumps({"error": "analysis_input_unavailable_or_over_budget"}))
        return 2
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
