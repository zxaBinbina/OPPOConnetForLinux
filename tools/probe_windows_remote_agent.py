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
#include <unistd.h>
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
__attribute__((noinline, visibility("default")))
int fixture_dispatch(void *ctx, const char *data, unsigned long length) {
    return ctx && data && length <= 64 ? (int)length : -1;
}
__attribute__((noinline, visibility("default")))
int fixture_bulk(void *ctx, const char *data, unsigned long length) {
    return ctx && data && length <= 64 ? (int)length : -1;
}
__attribute__((noinline, visibility("default")))
int fixture_sdk_dispatch(void *ctx, const char *data, unsigned long length) {
    return ctx && data && length <= 64 ? (int)length : -1;
}
__attribute__((noinline, visibility("default")))
int fixture_client_login(void *ctx, const char *address, const char *user, const char *license) {
    return ctx && address && user && license;
}
__attribute__((noinline, visibility("default")))
int fixture_channel_send(void *ctx, const char *label, const char *data, unsigned long length) {
    return ctx && label && data && length <= 64 ? (int)length : -1;
}
__attribute__((noinline, visibility("default")))
int fixture_channel_receive(void *ctx, const char *label, const char *data, unsigned long length) {
    return ctx && label && data && length <= 64 ? (int)length : -1;
}
typedef int (*channel_callback)(void *, const char *, const char *, unsigned long);
__attribute__((noinline, visibility("default")))
void fixture_set_callback(void *id, channel_callback callback) {
    const char keyboard[] = {4,0,0,0,0x1f,0,0,0,0x11,0,0,0};
    callback(id, "input", keyboard, sizeof(keyboard));
    callback(id, "input", keyboard, 0);
    callback(id, "input", keyboard, 2097153);
}
extern int fixture_buffer_exit(void *ctx, const char *data, unsigned long length);
__asm__(
    ".global fixture_buffer_exit\n"
    ".type fixture_buffer_exit,@function\n"
    "fixture_buffer_exit:\n"
    "push %rbp\n"
    "mov %rsi,%rbp\n"
    "mov %rdx,%rax\n"
    "mov %rdi,%rsi\n"
    ".global fixture_buffer_probe\n"
    ".type fixture_buffer_probe,@function\n"
    "fixture_buffer_probe:\n"
    "nop\nnop\nnop\nnop\nnop\nnop\nnop\nnop\n"
    "pop %rbp\n"
    "ret\n"
);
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
    const char keyboard[] = {4,0,0,0,0x1f,0,0,0,0x11,0,0,0};
    fixture_bulk(output, "media", 5);
    fixture_bulk(output, "media", 5);
    fixture_bulk(output, "tail", 4);
    fixture_dispatch(output, keyboard, sizeof(keyboard));
    fixture_dispatch(output, keyboard, 7);
    fixture_dispatch(output, keyboard, 2097153);
    fixture_buffer_exit(output, keyboard, sizeof(keyboard));
    fixture_buffer_exit(output, keyboard, 7);
    fixture_buffer_exit(output, keyboard, 2097153);
    fixture_channel_send(output, "input", "abc", 3);
    fixture_channel_send(output, "input", "abc", 0);
    fixture_channel_send(output, "input", "abc", 2097153);
    fixture_set_callback(output, fixture_channel_receive);
    const char sdk[36] = {0,0,0,0,0,0,0,0,36,0,0,0,0x20,0,3,0};
    fixture_sdk_dispatch(output, sdk, sizeof(sdk));
    fixture_sdk_dispatch(output, 0, sizeof(sdk));
    fixture_sdk_dispatch(output, sdk, 2097153);
    fixture_client_login(output, "fixture.invalid", "", "private-fixture-session:{\"protocol\":\"1.0\",\"service_id\":\"1000\",\"clients\":-1,\"channels\":-1,\"platform\":\"windows\",\"version\":\"2.0.0\",\"private-key\":\"private-value\"}");
    // Let asynchronous Frida messages reach the recorder before process exit.
    usleep(100000);
    return 0;
}
"""


def record(binary, source):
    device = frida.get_local_device()
    pid = device.spawn([str(binary)])
    session = device.attach(pid)
    finished = threading.Event()
    samples, errors, events = [], [], []
    session.on("detached", lambda *args: finished.set())
    try:
        script = session.create_script(source + """
rpc.exports.installFixture = function () {
    const module = Process.mainModule;
    bulkLimit = 8;
    for (const operation of ["encrypt", "decrypt"]) {
        const address = module.getExportByName("fixture_" + operation);
        cryptoHook(module, address.sub(module.base).toUInt32(), operation,
                   operation === "decrypt");
    }
    const dispatch = module.getExportByName("fixture_dispatch");
    rawBufferHook(module, dispatch.sub(module.base).toUInt32(), "dispatch");
    const probe = module.getExportByName("fixture_buffer_probe");
    registerBufferHook(module, probe.sub(module.base).toUInt32(), "buffer_exit", "rbp", "rax", "rsi");
    const channel = module.getExportByName("fixture_channel_send");
    rawBufferHook(module, channel.sub(module.base).toUInt32(), "channel_send",
                  {dataIndex:2, lengthIndex:3, channelIndex:1, minimum:1, direction:"channel_output"});
    const setter = module.getExportByName("fixture_set_callback");
    channelCallbackHook(module, setter.sub(module.base).toUInt32());
    const bulk = module.getExportByName("fixture_bulk");
    rawBufferHook(module, bulk.sub(module.base).toUInt32(), "desktop_send_buffer", {minimum:1});
    const sdk = module.getExportByName("fixture_sdk_dispatch");
    rawBufferHook(module, sdk.sub(module.base).toUInt32(), "sdk_dispatch_buffer",
                  {minimum:20, framing:"sdk20", direction:"sdk_input"});
    const login = module.getExportByName("fixture_client_login");
    clientBootstrapHook(module, login.sub(module.base).toUInt32());
};
""")

        def receive(message, data):
            if message.get("type") == "error":
                errors.append(message.get("description", "agent_error"))
            elif message.get("type") == "send" and message.get("payload", {}).get("event") == "sample":
                samples.append((message["payload"], data or b""))
            elif message.get("type") == "send":
                events.append(message.get("payload", {}))

        script.on("message", receive)
        script.load()
        script.exports_sync.install_fixture()
        device.resume(pid)
        if not finished.wait(10):
            raise RuntimeError("local Frida fixture timed out")
        return samples, errors, events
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
        _, old_errors, _ = record(binary, source.replace("this.cryptoContext", "this.context"))
        samples, errors, events = record(binary, source)
    assert old_errors, "the reserved-property regression was not reproduced"
    assert not errors, "the shipped agent raised an error on the fixture"
    crypto_samples = [(value, data) for value, data in samples if value["operation"] in ("encrypt", "decrypt")]
    assert sorted((value["operation"], value["length"]) for value, _ in crypto_samples) == [
        ("decrypt", 0), ("decrypt", 3), ("decrypt", 64),
        ("encrypt", 0), ("encrypt", 3), ("encrypt", 64)]
    assert all(data == b"a" * metadata["length"] for metadata, data in crypto_samples)
    raw_samples = [(value, data) for value, data in samples if value["operation"] == "dispatch"]
    assert len(raw_samples) == 1 and raw_samples[0][1] == bytes.fromhex("040000001f00000011000000")
    exit_samples = [(value, data) for value, data in samples if value["operation"] == "buffer_exit"]
    assert len(exit_samples) == 1 and exit_samples[0][1] == raw_samples[0][1]
    assert exit_samples[0][0]["hook_kind"] == "instruction"
    channel_samples = [(value, data) for value, data in samples if value["operation"] == "channel_send"]
    assert len(channel_samples) == 1 and channel_samples[0][1] == b"abc"
    assert channel_samples[0][0]["channel"] == "input"
    received = [(value, data) for value, data in samples if value["operation"] == "ortc_channel_receive"]
    assert len(received) == 1 and received[0][1] == raw_samples[0][1]
    assert received[0][0]["direction"] == "channel_input"
    bulk_samples = [(value, data) for value, data in samples if value["operation"] == "desktop_send_buffer"]
    assert len(bulk_samples) == 1 and bulk_samples[0][1] == b"media"
    assert raw_samples[0][0]["sequence"] > bulk_samples[0][0]["sequence"]
    sdk_samples = [(value, data) for value, data in samples if value["operation"] == "sdk_dispatch_buffer"]
    assert len(sdk_samples) == 1 and sdk_samples[0][0]["framing"] == "sdk20"
    assert len(sdk_samples[0][1]) == 36
    logins = [value for value in events if value.get("event") == "sdk_client_login"]
    assert len(logins) == 1 and logins[0]["descriptor_recovered"]
    assert logins[0]["descriptor_fields"] == ["protocol", "service_id", "clients", "channels", "platform", "version"]
    assert not any(value in json.dumps(logins) for value in ["private-fixture-session", "private-key", "private-value"])
    assert all(metadata["context"].startswith("0x") for metadata, _ in samples)
    print(json.dumps({"success": True, "frida_version": frida.__version__,
                      "reserved_property_regression_reproduced": True,
                      "valid_samples": len(samples), "invalid_calls_ignored": 15,
                      "sdk_descriptors_without_values": len(logins),
                      "official_processes_attached": 0}))


if __name__ == "__main__":
    main()
