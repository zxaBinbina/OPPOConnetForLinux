#!/usr/bin/env python3
"""Exercise the shipped Frida crypto hooks on a local, synthetic ELF process."""
from pathlib import Path
import json
import subprocess
import sys
import tempfile
import threading

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / "work/remote-python"))
import frida


FIXTURE = r"""
#include <string.h>
__attribute__((noinline, visibility("default")))
int fixture_encrypt(void *ctx, const char *data, int length, char *output) {
    if (!ctx || length < 0 || length > 64) return -1;
    memcpy(output, data, length);
    return length;
}
__attribute__((noinline, visibility("default")))
int fixture_decrypt(void *ctx, const char *data, int length, char *output) {
    if (!ctx || length < 0 || length > 64) return -1;
    memcpy(output, data, length);
    return length;
}
int main(void) {
    char output[64], data[64];
    memset(data, 'a', sizeof(data));
    for (int i = 0; i < 3; i++) {
        int length = i == 0 ? 0 : i == 1 ? 3 : 64;
        fixture_encrypt(output, data, length, output);
        fixture_decrypt(output, data, length, output);
    }
    fixture_encrypt(output, data, -1, output);
    fixture_decrypt(output, data, 2097153, output);
    fixture_decrypt(0, data, 3, output);
    return 0;
}
"""


def record(binary, source):
    device = frida.get_local_device()
    pid = device.spawn([str(binary)])
    session = device.attach(pid)
    finished = threading.Event()
    samples, errors = [], []
    session.on("detached", lambda *args: finished.set())
    try:
        script = session.create_script(source + """
rpc.exports.installFixture = function () {
    const module = Process.mainModule;
    for (const operation of ["encrypt", "decrypt"]) {
        const address = module.getExportByName("fixture_" + operation);
        cryptoHook(module, address.sub(module.base).toUInt32(), operation,
                   operation === "decrypt");
    }
};
""")

        def receive(message, data):
            if message.get("type") == "error":
                errors.append(message.get("description", "agent_error"))
            elif message.get("type") == "send" and message.get("payload", {}).get("event") == "sample":
                samples.append((message["payload"], data or b""))

        script.on("message", receive)
        script.load()
        script.exports_sync.install_fixture()
        device.resume(pid)
        if not finished.wait(10):
            raise RuntimeError("local Frida fixture timed out")
        return samples, errors
    finally:
        try:
            session.detach()
        except frida.InvalidOperationError:
            pass
        if not finished.is_set():
            device.kill(pid)


def main():
    source = (root / "tools/windows_remote_agent.js").read_text(encoding="utf-8")
    with tempfile.TemporaryDirectory(prefix="oppo-frida-probe-") as directory:
        path = Path(directory)
        (path / "fixture.c").write_text(FIXTURE)
        binary = path / "fixture"
        subprocess.run(["cc", "-O0", "-rdynamic", str(path / "fixture.c"), "-o", str(binary)],
                       check=True, capture_output=True, timeout=30)
        # Prove that the regression is observable with the actual Frida runtime.
        _, old_errors = record(binary, source.replace("this.cryptoContext", "this.context"))
        samples, errors = record(binary, source)
    assert old_errors, "the reserved-property regression was not reproduced"
    assert not errors, "the shipped agent raised an error on the fixture"
    assert sorted((value["operation"], value["length"]) for value, _ in samples) == [
        ("decrypt", 0), ("decrypt", 3), ("decrypt", 64),
        ("encrypt", 0), ("encrypt", 3), ("encrypt", 64)]
    assert all(data == b"a" * metadata["length"] for metadata, data in samples)
    assert all(metadata["context"].startswith("0x") for metadata, _ in samples)
    print(json.dumps({"success": True, "frida_version": frida.__version__,
                      "reserved_property_regression_reproduced": True,
                      "valid_samples": len(samples), "invalid_calls_ignored": 3,
                      "official_processes_attached": 0}))


if __name__ == "__main__":
    main()
