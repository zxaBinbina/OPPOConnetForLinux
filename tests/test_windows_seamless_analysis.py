from contextlib import redirect_stdout
from pathlib import Path
import io
import json
import struct
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from analyze_windows_seamless import AnalysisLimitError, Analyzer, SCP_HEADER, analyze, main
from trace_windows_seamless import HEADER, LIMIT, MAX_SAMPLE, RecordReadError


def integer(value):
    out = bytearray()
    while value >= 128:
        out.append((value & 127) | 128)
        value >>= 7
    out.append(value)
    return bytes(out)


def field(number, value):
    if type(value) is int:
        return integer(number << 3) + integer(value)
    value = value.encode() if isinstance(value, str) else value
    return integer((number << 3) | 2) + integer(len(value)) + value


def frame(kind, body=b"", *, direction="tx", flags=0, structure=0, encrypted=False, sid=10):
    wrapped = field(1, kind) + field(2, body)
    b1 = 0x30 | (4 if direction == "rx" else 0) | (8 if encrypted else 0) | structure
    return SCP_HEADER.pack(0x40, b1, len(wrapped), flags, 0, sid) + wrapped


def hello(**options):
    return frame(0, field(1, 1234) + field(2, "synthetic-private-channel") + field(3, "synthetic.private.package"),
                 flags=2, **options)


def metadata(direction="tx", *, pid=1, socket="0x1", local_port=50000, peer_port=10152, time=1000):
    return {"operation": "send" if direction == "tx" else "recv", "direction": direction,
            "pid": pid, "socket": socket, "time": time,
            "local": {"ip": "192.0.2.2", "port": local_port}, "peer": {"ip": "192.0.2.1", "port": peer_port}}


def record(meta, data):
    raw = json.dumps(meta, separators=(",", ":")).encode()
    return HEADER.pack(len(raw), len(data)) + raw + data


def sdp(method, pdid, ad):
    return (f'{method} * HTTP/1.1\r\nMAN: "sdp/1"\r\nNS: scp.device\r\n'
            f'PDID: {pdid}\r\nAD: {ad}\r\nDN: synthetic-private-name\r\n'
            'sensitive-private-header: sensitive-private-value\r\n\r\n').encode()


class SeamlessAnalysisTests(unittest.TestCase):
    def analyze(self, rows, *, tail=b"", recover=False):
        with tempfile.TemporaryDirectory(prefix="seamless-analysis-") as directory:
            path = Path(directory) / "trace.bin"
            path.write_bytes(b"".join(record(*row) for row in rows) + tail)
            return analyze(path, recover=recover)

    def test_strict_mode_rejects_a_truncated_record_and_recovery_reports_only_the_prefix(self):
        rows = [(metadata(), hello())]
        prefix = record(*rows[0])
        private = json.dumps({"unknown-private-key": "unknown-private-value"}).encode()
        tail = HEADER.pack(len(private), 199) + private
        with self.assertRaises(RecordReadError): self.analyze(rows, tail=tail)
        result = self.analyze(rows, tail=tail, recover=True)
        self.assertEqual(result["records"], 1)
        self.assertEqual(result["complete_prefix_bytes"], len(prefix))
        self.assertEqual(result["discarded_tail_bytes"], len(tail))
        self.assertEqual(result["record_error"], {"reason": "truncated record", "offset": len(prefix),
                                                "metadata_length": len(private), "data_length": 199,
                                                "metadata_bytes": len(private), "data_bytes": 0})
        self.assertNotIn("unknown-private", json.dumps(result))

    def test_reassembly_keeps_directions_separate_and_recovers_a_split_client_hello(self):
        request, response = hello(), hello(direction="rx")
        rows = [(metadata(time=1000), request[:7]), (metadata("rx", time=1002), response),
                (metadata(time=1003), request[7:]),
                (metadata(time=1004), frame(1, field(2, 2)) + frame(5, json.dumps({"op": 0, "ver": [512]}).encode()))]
        result = self.analyze(rows)
        self.assertEqual((result["scp_sessions"], result["incomplete_tcp_streams"]), (1, 0))
        session = result["sessions"][0]
        self.assertEqual(session["initiator"], "windows")
        self.assertEqual(session["types"], {"Hello": 2, "Sync": 1, "OobkeyBuild": 1})
        self.assertEqual(session["duration_ms"], 4)
        self.assertEqual(session["events"][-1]["oob"]["version_enum"], "512")
        self.assertEqual(session["events"][-1]["oob"]["version_type"], "integer_array")

    def test_pid_socket_and_endpoints_isolate_tcp_streams(self):
        request = hello()
        rows = [(metadata(), request[:10]), (metadata(pid=2), request),
                (metadata(socket="0x2"), request), (metadata(local_port=50001), request),
                (metadata(), request[10:])]
        result = self.analyze(rows)
        self.assertEqual((result["tcp_connections"], result["scp_sessions"]), (4, 4))
        self.assertTrue(all(session["frames"] == 1 for session in result["sessions"]))
        self.assertEqual(result["incomplete_tcp_streams"], 0)

    def test_port_10502_reassembles_a_phone_request_with_an_ephemeral_source_port(self):
        request, response = hello(), hello(direction="rx")
        rx = metadata("rx", local_port=10502, peer_port=50123, time=1000)
        tx = metadata("tx", local_port=10502, peer_port=50123, time=1004)
        result = self.analyze([(rx, request[:8]), ({**rx, "time": 1002}, request[8:]),
                               (tx, response[:17]), ({**tx, "time": 1006}, response[17:])])
        self.assertEqual((result["tcp_connections"], result["scp_sessions"]), (1, 1))
        self.assertEqual(result["sessions"][0]["initiator"], "phone")
        self.assertEqual(result["sessions"][0]["types"], {"Hello": 2})
        self.assertEqual(result["incomplete_tcp_streams"], 0)
        self.assertNotIn("other_tcp_sample", result["framing"])

    def test_client_version_array_retains_only_its_allowlisted_version_enum(self):
        rows = [(metadata(), hello()),
                (metadata(), frame(5, b'{"op":0,"ver":[512]}')),
                (metadata("rx"), frame(6, b'{"op":1,"ver":512}', direction="rx")),
                (metadata(), frame(5, b'{"op":0,"ver":["private-version-text"]}'))]
        result = self.analyze(rows)
        events = result["sessions"][0]["events"]
        self.assertEqual(events[1]["oob"]["version_enum"], "512")
        self.assertEqual(events[1]["oob"]["version_type"], "integer_array")
        self.assertEqual(events[1]["oob"]["fields"]["ver"], {"type": "array", "items": 1})
        self.assertEqual(events[2]["oob"]["version_enum"], "512")
        self.assertEqual(events[2]["oob"]["version_type"], "integer")
        self.assertNotIn("version_enum", events[3]["oob"])
        self.assertNotIn("private-version-text", json.dumps(result))

    def test_new_hello_handles_socket_reuse_even_with_the_same_scp_session_id(self):
        rows = [(metadata(), hello()), (metadata("rx", time=1010), frame(7, bytes(12), direction="rx")),
                (metadata(time=1020), frame(3, b"cipher-could-look-like-ukey")),
                (metadata(time=1100), hello()), (metadata("rx", time=1105), hello(direction="rx"))]
        result = self.analyze(rows)
        self.assertEqual((result["tcp_connections"], result["scp_sessions"]), (1, 2))
        self.assertEqual(result["sessions"][0]["types"], {"Hello": 1, "OobkeyFinished": 1, "opaque_after_oob_finished": 1})
        self.assertEqual(result["sessions"][1]["types"], {"Hello": 2})
        self.assertNotIn("Ukey2Init", result["framing"])

    def test_after_finished_both_flagged_and_unflagged_payloads_are_opaque(self):
        rows = [(metadata(), hello()), (metadata(), frame(1, field(2, 2))),
                (metadata("rx"), frame(1, field(2, 3), direction="rx")),
                (metadata("rx"), frame(7, b"non-json-end", direction="rx"))]
        for index in range(3): rows.append((metadata(time=1010 + index), frame(3, b"secret-opaque")))
        for index in range(2): rows.append((metadata("rx", time=1020 + index), frame(3, b"secret-opaque", direction="rx", encrypted=True)))
        result = self.analyze(rows)
        session = result["sessions"][0]
        self.assertEqual(session["sync_key_types"], {"tx": {"OOBKEY": 1}, "rx": {"BOTH": 1}})
        self.assertEqual(result["framing"]["opaque_after_oob_finished"], 5)
        self.assertNotIn("unrecognized_plaintext_wrapper", result["framing"])
        self.assertNotIn("Ukey2Init", result["framing"])

    def test_structure_and_encryption_flags_prevent_wrapper_interpretation(self):
        result = self.analyze([(metadata(), hello()),
                               (metadata(), frame(3, b"raw-private", structure=1)),
                               (metadata("rx"), frame(3, b"encrypted-private", direction="rx", encrypted=True))])
        self.assertEqual(result["framing"], {"Hello": 1, "raw_interaction": 1, "encrypted_payload": 1})

    def test_json_and_metadata_publish_only_allowlisted_field_shapes(self):
        body = {"op": 200, "ver": "private-version", "id": "private-account-id", "key_id": "private-key-id",
                "salt": "private-salt", "ets": "private-ets", "region": "private-region",
                "unknown-private-field": {"nested-private-field": "private-user-text"}}
        result = self.analyze([(metadata(), hello()),
                               ({**metadata(), "unknown-private-metadata": "private-metadata-value"}, frame(6, json.dumps(body).encode())),
                               ({**metadata(), "operation": {"private-operation": "private-operation-value"}}, b"unknown-private-data")])
        rendered = json.dumps(result)
        for secret in ["synthetic-private-channel", "synthetic.private.package", "private-account-id", "private-key-id",
                       "private-salt", "private-ets", "private-region", "private-version", "unknown-private-field",
                       "nested-private-field", "private-user-text", "unknown-private-metadata", "private-metadata-value",
                       "private-operation", "unknown-private-data"]:
            self.assertNotIn(secret, rendered)
        event = result["sessions"][0]["events"][-1]["oob"]
        self.assertEqual(event["operation"], 200)
        self.assertEqual(event["unknown_fields"], 1)
        self.assertEqual(event["fields"]["id"], {"type": "string", "bytes": len("private-account-id")})
        self.assertNotIn("version_enum", event)
        self.assertFalse(result["linux_account_authentication_verified"])

    def test_real_camelcase_process_fields_preserve_shapes_without_their_values(self):
        body = {"op": 200, "keyId": "synthetic-private-camelcase-key", "type": "synthetic-private-type",
                "unknown-private-process-field": "synthetic-private-process-value"}
        result = self.analyze([(metadata(), hello()),
                               (metadata(), frame(6, json.dumps(body).encode()))])
        oob = result["sessions"][0]["events"][-1]["oob"]
        self.assertEqual(oob["fields"]["keyId"], {"type": "string", "bytes": len(body["keyId"])})
        self.assertEqual(oob["fields"]["type"], {"type": "string", "bytes": len(body["type"])})
        self.assertEqual(oob["unknown_fields"], 1)
        rendered = json.dumps(result)
        for secret in [body["keyId"], body["type"], "unknown-private-process-field", body["unknown-private-process-field"]]:
            self.assertNotIn(secret, rendered)

    def test_sdp_digest_comparison_normalizes_hex_and_skips_self_loops(self):
        tx = {**metadata(peer_port=10150), "operation": "sendto", "datagram": True}
        rx = {**metadata("rx", peer_port=10150), "operation": "recvfrom", "datagram": True}
        result = self.analyze([(tx, sdp("SENSELESS", "AABBCCDDEEFF", "a1b2c3")),
                               (rx, sdp("SENSELESS-ACK", "112233445566", "A1B2C3")),
                               (rx, sdp("SENSELESS", "AABBCCDDEEFF", "a1b2c3"))])
        self.assertEqual(result["self_loop_records_skipped"], 1)
        self.assertEqual(result["sdp"]["methods"], {"tx": {"SENSELESS": 1}, "rx": {"SENSELESS-ACK": 1}})
        self.assertTrue(result["sdp"]["all_peer_digests_match"])
        self.assertEqual(result["sdp"]["digest_comparison"], {"equal": 1})
        rendered = json.dumps(result)
        for secret in ["AABBCCDDEEFF", "112233445566", "a1b2c3", "A1B2C3", "synthetic-private-name", "sensitive-private-header", "sensitive-private-value"]:
            self.assertNotIn(secret, rendered)

    def test_malformed_protobuf_and_duplicate_json_remain_safe_unrecognized_formats(self):
        malformed = SCP_HEADER.pack(0x40, 0x30, 4, 0, 0, 10) + bytes([18, 100, 1, 2])
        result = self.analyze([(metadata(), hello()), (metadata(), malformed),
                               (metadata(), frame(6, b'{"op":200,"op":201,"private":"private-data"}'))])
        self.assertEqual(result["framing"]["unrecognized_plaintext_wrapper"], 1)
        self.assertEqual(result["sessions"][0]["events"][-1]["oob"], {"format": "unrecognized"})
        self.assertNotIn("private-data", json.dumps(result))

    def test_record_limits_are_strict_and_input_size_is_checked_before_parsing(self):
        for tail in [HEADER.pack(8193, 1), HEADER.pack(2, MAX_SAMPLE + 1), b"x"]:
            with self.subTest(tail=tail):
                with self.assertRaises(RecordReadError): self.analyze([], tail=tail)
                self.assertEqual(self.analyze([], tail=tail, recover=True)["records"], 0)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "large.bin"
            with path.open("wb") as stream: stream.truncate(LIMIT + 1)
            with self.assertRaises(AnalysisLimitError): analyze(path, recover=True)

    def test_incomplete_frame_is_reported_without_reusing_other_directions(self):
        result = self.analyze([(metadata(), hello()[:9])])
        self.assertEqual((result["incomplete_tcp_streams"], result["incomplete_tcp_bytes"]), (1, 9))
        self.assertEqual(result["scp_sessions"], 0)
        self.assertIsNone(result["record_error"])

    def test_cli_requires_recovery_and_only_then_writes_the_safe_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            path, output = Path(directory) / "trace.bin", Path(directory) / "summary.json"
            path.write_bytes(record(metadata(), hello()) + b"x")
            with redirect_stdout(io.StringIO()) as console:
                self.assertEqual(main([str(path), "--output", str(output)]), 2)
            self.assertFalse(output.exists())
            self.assertEqual(json.loads(console.getvalue())["error"], "invalid_trace")
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main([str(path), "--recover", "--output", str(output)]), 0)
            self.assertEqual(json.loads(output.read_text())["records"], 1)

    def test_public_statistics_are_idempotent_and_absolute_times_never_escape(self):
        analyzer = Analyzer()
        tx = {**metadata(peer_port=10150, time=1234567890123), "operation": "sendto", "datagram": True}
        rx = {**metadata("rx", peer_port=10150), "operation": "recvfrom", "datagram": True}
        analyzer.record(tx, sdp("SENSELESS", "AABBCCDDEEFF", "A1B2C3"))
        analyzer.record(rx, sdp("SENSELESS", "AABBCCDDEEFF", "A1B2C3"))
        self.assertEqual(analyzer.public(), analyzer.public())
        self.assertNotIn("1234567890123", json.dumps(analyzer.public()))


if __name__ == "__main__":
    unittest.main()
