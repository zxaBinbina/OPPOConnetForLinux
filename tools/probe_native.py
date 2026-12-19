#!/usr/bin/env python3
"""Exercise native OAF authentication with a synthetic peer, never a real phone."""
from pathlib import Path
import hashlib
import hmac
import json
import os
import secrets
import socket
import subprocess
import tempfile
import time

root = Path(__file__).resolve().parents[1]
result = {"synthetic_peer": True, "checks": {}}


def wait_for(predicate, timeout=4):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.04)
    raise TimeoutError("Native probe timed out")


def receive_exact(connection, length):
    data = bytearray()
    while len(data) < length:
        block = connection.recv(length - len(data))
        if not block:
            raise EOFError("Native peer closed the connection")
        data.extend(block)
    return bytes(data)


def receive_frame(connection):
    size = int.from_bytes(receive_exact(connection, 2), "big")
    return receive_exact(connection, size)


def send_frame(connection, data):
    connection.sendall(len(data).to_bytes(2, "big") + data)


def proof(key, nonce, counter):
    return hmac.new(key, nonce + counter.to_bytes(8, "little"), hashlib.sha512).digest()[:8]


with tempfile.TemporaryDirectory(prefix="oppo-native-probe-") as temporary:
    directory = Path(temporary)
    config = directory / "config"
    runtime = directory / "run"
    config.mkdir(mode=0o700)
    key = secrets.token_bytes(16)
    peer_id = bytes.fromhex("AABBCCDDEEFF")
    store = config / "paired_devices.json"
    store.write_text(json.dumps({"devices": {peer_id.hex().upper(): {
        "device_id": peer_id.hex().upper(), "device_name": "Synthetic authentication test",
        "model_id": "test", "ksc_hex": key.hex(), "ksc_alias_hex": "000000000000",
        "last_ip": "", "last_lan_ip": "", "account_digest": ""}}}))
    store.chmod(0o600)
    log_path = root / "logs/native-probe.log"
    log_path.parent.mkdir(exist_ok=True)
    with log_path.open("w") as log:
        log_path.chmod(0o600)
        process = subprocess.Popen(
            [str(root / "dist/native/oplus-connectd"), "--ip", "127.0.0.1", "--name", "Native protocol test",
             "--scp-port", "10252", "--probe-port", "10250", "--heartbeat-port", "10255"],
            env={**os.environ, "OPPO_CONFIG_DIR": str(config), "OPPO_RUNTIME_DIR": str(runtime),
                 "OPPO_DOWNLOAD_DIR": str(directory / "downloads"), "NO_COLOR": "1"},
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        def connected():
            try:
                return json.loads((runtime / "oplus-connectd-state.json").read_text()).get("connected", False)
            except (OSError, ValueError):
                return False
        def connect():
            connection = socket.create_connection(("127.0.0.1", 46888), timeout=2)
            offer = receive_frame(connection)
            assert offer[0] == 1, "Expected native EPI offer"
            return connection
        try:
            wait_for(lambda: (runtime / "oplus-connectd.sock").exists())
            with connect() as unauthenticated:
                send_frame(unauthenticated, b"\x12\x02\x00" + bytes(8))
                time.sleep(0.12)
                assert not connected(), "An unverified TCP client must not become connected"
            result["checks"]["reject_unverified_confirm"] = True
            with connect() as primary:
                nonce = secrets.token_bytes(8)
                counter = 100
                request = b"\x10\x02" + nonce + counter.to_bytes(8, "big") + proof(key, nonce, counter) + peer_id + bytes(6)
                send_frame(primary, request)
                response = receive_frame(primary)
                assert response[:3] == b"\x11\x02\x00"
                server_nonce = response[3:11]
                server_counter = int.from_bytes(response[11:19], "big")
                expected = hmac.new(key, nonce + server_nonce + server_counter.to_bytes(8, "little"), hashlib.sha512).digest()[:8]
                assert response[19:27] == expected, "Server proof must match the seeded key"
                send_frame(primary, b"\x12\x02\x00" + proof(key, server_nonce, counter))
                wait_for(connected)
                result["checks"]["accept_valid_authentication"] = True
                with connect() as secondary:
                    corrupted = bytearray(request)
                    corrupted[18] ^= 1
                    send_frame(secondary, bytes(corrupted))
                    assert secondary.recv(1) == b"", "Invalid request proof must close the connection"
                time.sleep(0.12)
                assert connected(), "An unrelated socket must not reset the active connection"
                result["checks"]["reject_bad_proof_without_resetting_connection"] = True
            wait_for(lambda: not connected())
            result["checks"]["clear_state_on_authenticated_disconnect"] = True
            qr = json.loads((runtime / "oplus-connectd-qr.json").read_text())
            assert qr["lan_connect"]["dvd"] == (config / "device-id.txt").read_text().strip()
            assert (runtime / "oplus-connectd-qr.svg").is_file()
            result["checks"]["stable_identity_and_native_svg"] = True
            result["success"] = True
        except Exception as error:
            result["success"] = False
            result["error"] = str(error)
        finally:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)

(root / "logs/native-probe.json").write_text(json.dumps(result, indent=2))
print(json.dumps(result, ensure_ascii=False))
raise SystemExit(0 if result["success"] else 1)
