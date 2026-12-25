#!/usr/bin/env python3
"""Check the pinned official cipher descriptor and no-IV EVP behavior offline."""
from pathlib import Path
import ctypes
import ctypes.util
import hashlib
import json
import struct
import sys

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / "src"))
sys.path.insert(0, str(root / "work/private-reverse/python-tools"))
from remote_protocol import TransportCrypto
import pefile

EXPECTED = "127719afccfa30dd55075dd5af0ead38f3a5b101f998cc5fc9cbe80608ce42e2"


def evp_sample():
    lib = ctypes.CDLL(ctypes.util.find_library("crypto"))
    pointer = ctypes.c_void_p
    lib.EVP_CIPHER_CTX_new.restype = pointer
    lib.EVP_CIPHER_CTX_free.argtypes = [pointer]
    lib.EVP_chacha20_poly1305.restype = pointer
    lib.EVP_CipherInit_ex.argtypes = [pointer, pointer, pointer, pointer, pointer, ctypes.c_int]
    lib.EVP_EncryptUpdate.argtypes = [pointer, pointer, pointer, pointer, ctypes.c_int]
    lib.EVP_EncryptFinal_ex.argtypes = [pointer, pointer, pointer]
    lib.EVP_CIPHER_CTX_ctrl.argtypes = [pointer, ctypes.c_int, ctypes.c_int, pointer]
    context = lib.EVP_CIPHER_CTX_new()
    key = bytes(range(32))
    key_buffer = ctypes.create_string_buffer(key)
    plain = b"OPPO remote profile offline fixture"
    plain_buffer = ctypes.create_string_buffer(plain)
    output, tag = ctypes.create_string_buffer(len(plain) + 32), ctypes.create_string_buffer(16)
    reference = TransportCrypto(key, 2, nonce=bytes(12)).encrypt(plain)
    outputs = []
    try:
        for _ in range(3):
            # Same arguments as the recovered call: cipher/key supplied, IV=NULL.
            assert lib.EVP_CipherInit_ex(context, lib.EVP_chacha20_poly1305(), None, key_buffer, None, 1) == 1
            length = ctypes.c_int()
            assert lib.EVP_EncryptUpdate(context, None, ctypes.byref(length), key_buffer, 32) == 1
            assert lib.EVP_EncryptUpdate(context, output, ctypes.byref(length), plain_buffer, len(plain)) == 1
            size = length.value
            assert lib.EVP_EncryptFinal_ex(context, ctypes.byref(output, size), ctypes.byref(length)) == 1
            size += length.value
            assert lib.EVP_CIPHER_CTX_ctrl(context, 0x10, 16, tag) == 1
            outputs.append(output.raw[:size] + tag.raw)
    finally:
        lib.EVP_CIPHER_CTX_free(context)
    return all(value == reference for value in outputs)


def main():
    path = root / "work/windows/daemon/plugins/sl-net-p2p.dll"
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != EXPECTED:
        raise SystemExit("Official module version does not match this profile.")
    pe = pefile.PE(str(path))
    base = pe.OPTIONAL_HEADER.ImageBase
    descriptor = pe.get_data(0x180502940 - base, 88)
    nid, block, key_size, iv_size = struct.unpack_from("<IIII", descriptor)
    init, cleanup, control = [struct.unpack_from("<Q", descriptor, offset)[0] for offset in (24, 40, 72)]
    assert (nid, block, key_size, iv_size, init, cleanup, control) == (
        1018, 1, 32, 12, 0x1801D9C60, 0x1801DA0B0, 0x1801DA0F0)
    result = {"module_sha256": digest, "descriptor_checked": True, "nid": nid,
              "key_bytes": key_size, "iv_bytes": iv_size,
              "system_evp_no_iv_matches_zero_iv": evp_sample(),
              "network_requests": 0, "desktop_input_events": 0}
    print(json.dumps(result, indent=2))
    if not result["system_evp_no_iv_matches_zero_iv"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
