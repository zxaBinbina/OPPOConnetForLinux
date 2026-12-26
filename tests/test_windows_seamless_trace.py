from pathlib import Path
import io
import json
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from trace_windows_seamless import HEADER, LIMIT, MAX_SAMPLE, PROFILE_SHA256, RecordReadError, TraceWriter, main, profile_matches, records
from build_windows_seamless_trace import NAMES, build


def metadata(direction="tx", port=10152, socket="0x2"):
    return {"event": "sample", "operation": "send" if direction == "tx" else "recv",
            "direction": direction, "socket": socket,
            "local": {"ip": "192.0.2.2", "port": 50000}, "peer": {"ip": "192.0.2.1", "port": port}}


class WindowsSeamlessTraceTests(unittest.TestCase):
    def test_version_gate_requires_the_pinned_windows_process(self):
        valid = {"name": "devicespace.exe", "platform": "windows", "architecture": "x64"}
        self.assertTrue(profile_matches(valid, PROFILE_SHA256))
        for changed in [{"name": "oplus_remote_service.exe"}, {"platform": "linux"}, {"architecture": "ia32"}]:
            self.assertFalse(profile_matches({**valid, **changed}, PROFILE_SHA256))
        self.assertFalse(profile_matches(valid, "0" * 64))

    def test_writer_filters_other_ports_and_separates_socket_directions_and_pids(self):
        stream = io.BytesIO()
        writer = TraceWriter(stream)
        self.assertFalse(writer.write(1, metadata(port=443), b"private-data"))
        self.assertFalse(writer.write(1, {**metadata(), "operation": "tls_read"}, b"private-data"))
        for pid, direction, socket in [(1, "tx", "0x2"), (1, "rx", "0x2"), (2, "tx", "0x2"), (1, "tx", "0x3")]:
            self.assertTrue(writer.write(pid, metadata(direction, socket=socket), b"synthetic"))
        self.assertEqual(writer.summary()["stream_count"], 4)
        self.assertEqual(writer.summary()["samples"], 4)
        self.assertNotIn("synthetic", json.dumps(writer.summary()))
        self.assertNotIn(b"private-data", stream.getvalue())

    def test_recorded_windows_csp_port_can_be_captured(self):
        writer = TraceWriter(io.BytesIO())
        self.assertTrue(writer.write(1, metadata(direction="rx", port=10502), b"synthetic"))

    def test_limits_include_metadata_and_rejected_records_do_not_spend_the_budget(self):
        one = io.BytesIO()
        reference = TraceWriter(one)
        self.assertTrue(reference.write(1, metadata(), b"a"))
        size = len(one.getvalue())
        stream = io.BytesIO()
        writer = TraceWriter(stream, limit=size)
        self.assertFalse(writer.write(1, metadata(), b"x" * (MAX_SAMPLE + 1)))
        self.assertTrue(writer.write(1, metadata(), b"a"))
        self.assertFalse(writer.write(1, metadata(), b"a"))
        self.assertEqual(writer.summary()["bytes"], size)
        self.assertEqual(writer.summary()["skipped_samples"], 1)

    def test_record_roundtrip_and_corruption_limits(self):
        stream = io.BytesIO()
        writer = TraceWriter(stream)
        writer.write(20, metadata(), b"synthetic-payload")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "trace.bin"
            path.write_bytes(stream.getvalue())
            values = list(records(path))
            self.assertEqual(values[0][1], b"synthetic-payload")
            self.assertEqual(values[0][0]["stream"], "20:0x2:tx")
            for raw in [b"\x01", HEADER.pack(8193, 1), HEADER.pack(2, MAX_SAMPLE + 1),
                        HEADER.pack(2, 3) + b"{}" + b"a"]:
                path.write_bytes(raw)
                with self.assertRaises(ValueError): list(records(path))

    def test_closed_writer_ignores_late_frida_callbacks(self):
        writer = TraceWriter(io.BytesIO())
        writer.close()
        self.assertFalse(writer.write(1, metadata(), b"synthetic"))
        self.assertEqual(writer.summary()["samples"], 0)

    def test_complete_records_are_visible_to_a_copy_before_the_writer_closes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "trace.bin"
            writer = TraceWriter(path.open("wb"))
            try:
                for data in (b"first", b"second"):
                    writer.write(20, metadata(), data)
                self.assertEqual([data for _, data in records(path)], [b"first", b"second"])
                self.assertEqual(path.stat().st_size, writer.summary()["bytes"])
            finally:
                writer.close()

    def test_truncated_tail_reports_the_complete_prefix_boundary_without_private_values(self):
        stream = io.BytesIO()
        TraceWriter(stream).write(20, metadata(), b"complete")
        prefix = stream.getvalue()
        private_metadata = json.dumps({"token": "synthetic-private-metadata"}).encode()
        tail = HEADER.pack(len(private_metadata), 199) + private_metadata
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "trace.bin"
            path.write_bytes(prefix + tail)
            reader = records(path)
            self.assertEqual(next(reader)[1], b"complete")
            with self.assertRaises(RecordReadError) as raised:
                next(reader)
        details = raised.exception.details
        self.assertEqual(details["offset"], len(prefix))
        self.assertEqual(details["metadata_bytes"], len(private_metadata))
        self.assertEqual(details["data_length"], 199)
        self.assertEqual(details["data_bytes"], 0)
        self.assertNotIn("synthetic-private-metadata", json.dumps(details) + str(raised.exception))

    def test_non_windows_rejection_happens_before_directory_creation(self):
        with tempfile.TemporaryDirectory() as directory, patch("trace_windows_seamless.sys.platform", "linux"):
            output = Path(directory) / "output"
            with self.assertRaises(SystemExit): main(["--output", str(output)])
            self.assertFalse(output.exists())

    def test_package_ships_gbk_python_powershell_and_instructions(self):
        with tempfile.TemporaryDirectory() as directory:
            path = build(Path(directory) / "trace.zip")
            with zipfile.ZipFile(path) as archive:
                self.assertEqual(set(archive.namelist()), set(NAMES) | {"使用说明.txt", "LICENSE"})
                raw = archive.read("trace_windows_seamless.py")
                self.assertIn(b"coding: gbk", raw.splitlines()[1])
                compile(raw, "shipped-script", "exec")
                self.assertIn("Windows 虚拟机", raw.decode("gbk"))
                self.assertIn("同账号", archive.read("start_windows_seamless_trace.ps1").decode("gbk"))
                self.assertIn("不读取账号文件", archive.read("使用说明.txt").decode("gbk"))
                self.assertIn(b"MITNC-1.1", archive.read("LICENSE"))
                self.assertIn(b"Copyright (c) 2026 zxabinbina", archive.read("LICENSE"))


FIXTURE = r'''
#include <stdint.h>
#include <string.h>
#include <unistd.h>
typedef struct { uint32_t len; char *buf; } Buf;
typedef struct { uintptr_t key; void *overlapped; uintptr_t internal; uint32_t bytes; } Entry;
static int error_code;
static void *last_overlap;
static uint32_t completed_bytes;
__attribute__((noinline,visibility("default"))) int fixture_getpeername(uintptr_t s, char *out, int *length) {
    memset(out,0,16);out[0]=2;int port=s==99?443:s==50?10502:10152;out[2]=port>>8;out[3]=port&255;
    out[4]=192;out[6]=2;out[7]=1;*length=16;return 0;
}
__attribute__((noinline,visibility("default"))) int fixture_getsockname(uintptr_t s, char *out, int *length) {
    memset(out,0,16);out[0]=2;int port=(s==99||s==50)?50000:10151;out[2]=port>>8;out[3]=port&255;
    out[4]=192;out[6]=2;out[7]=2;*length=16;return 0;
}
__attribute__((noinline,visibility("default"))) int fixture_WSAGetLastError(void) {return error_code;}
__attribute__((noinline,visibility("default"))) int fixture_send(uintptr_t s,char *data,int length,int flags) {return length==3?2:length;}
__attribute__((noinline,visibility("default"))) int fixture_recv(uintptr_t s,char *data,int length,int flags) {memcpy(data,"rx",2);return 2;}
__attribute__((noinline,visibility("default"))) int fixture_sendto(uintptr_t s,char *data,int length,int flags,char *addr,int size) {return length;}
__attribute__((noinline,visibility("default"))) int fixture_recvfrom(uintptr_t s,char *data,int length,int flags,char *addr,int *size) {fixture_getpeername(s,addr,size);memcpy(data,"udp",3);return 3;}
__attribute__((noinline,visibility("default"))) int fixture_WSASend(uintptr_t s,Buf *buf,uint32_t count,uint32_t *sent,int flags,void *ovl,void *callback) {*sent=5;return 0;}
__attribute__((noinline,visibility("default"))) int fixture_WSARecv(uintptr_t s,Buf *buf,uint32_t count,uint32_t *bytes,int *flags,void *ovl,void *callback) {
    last_overlap=ovl;error_code=s==98?123:997;return -1;
}
__attribute__((noinline,visibility("default"))) int fixture_WSASendTo(uintptr_t s,Buf *buf,uint32_t count,uint32_t *sent,int flags,char *addr,int size,void *ovl,void *callback) {*sent=2;return 0;}
__attribute__((noinline,visibility("default"))) int fixture_WSARecvFrom(uintptr_t s,Buf *buf,uint32_t count,uint32_t *bytes,int *flags,char *addr,int *size,void *ovl,void *callback) {
    last_overlap=ovl;error_code=997;fixture_getpeername(s,addr,size);return -1;
}
__attribute__((noinline,visibility("default"))) int fixture_GetQueuedCompletionStatus(void *port,uint32_t *bytes,uintptr_t *key,void **overlap,uint32_t wait) {*bytes=completed_bytes;*overlap=last_overlap;return 1;}
__attribute__((noinline,visibility("default"))) int fixture_GetQueuedCompletionStatusEx(void *port,Entry *out,uint32_t count,uint32_t *removed,uint32_t wait,int alertable) {
    *removed=1;out[0].key=0;out[0].overlapped=last_overlap;out[0].internal=0;out[0].bytes=completed_bytes;return 1;
}
__attribute__((noinline,visibility("default"))) int fixture_closesocket(uintptr_t s) {return 0;}
int main(void) {
    char data[64]={0},addr[32]={0},overlap[32]={0};int size=16,flags=0;uint32_t bytes=0;uintptr_t key=0;void *returned=0;Entry entry;
    fixture_send(1,"abc",3,0);
    fixture_send(99,"private-ignored",15,0);
    fixture_recv(50,data,64,0);
    fixture_send(1,data,65537,0);
    fixture_recv(1,data,64,0);
    fixture_recv(1,data,131072,0);
    fixture_getpeername(1,addr,&size);fixture_sendto(1,"udp",3,0,addr,size);
    fixture_recvfrom(1,data,64,0,addr,&size);
    Buf bufs[2]={{3,"abc"},{3,"def"}};
    fixture_WSASend(1,bufs,2,&bytes,0,0,0);
    Buf rx={64,data};memset(data,0,64);
    fixture_WSARecv(1,&rx,1,&bytes,&flags,overlap,0);memcpy(data,"fresh",5);completed_bytes=5;
    fixture_GetQueuedCompletionStatus(0,&bytes,&key,&returned,0);
    fixture_WSARecv(1,&rx,1,&bytes,&flags,overlap,0);memcpy(data,"later",5);completed_bytes=5;
    fixture_GetQueuedCompletionStatusEx(0,&entry,1,&bytes,0,0);
    Buf large_rx={131072,data};fixture_WSARecv(1,&large_rx,1,&bytes,&flags,overlap,0);memcpy(data,"large",5);completed_bytes=5;
    fixture_GetQueuedCompletionStatus(0,&bytes,&key,&returned,0);
    fixture_WSARecv(98,&rx,1,&bytes,&flags,overlap,0);memcpy(data,"error",5);
    fixture_GetQueuedCompletionStatus(0,&bytes,&key,&returned,0);
    fixture_WSARecv(1,&rx,1,&bytes,&flags,overlap,0);fixture_closesocket(1);
    fixture_GetQueuedCompletionStatus(0,&bytes,&key,&returned,0);
    fixture_WSARecv(1,&rx,1,&bytes,&flags,overlap,0);completed_bytes=65;
    fixture_GetQueuedCompletionStatus(0,&bytes,&key,&returned,0);
    fixture_WSARecv(1,&rx,17,&bytes,&flags,overlap,0);
    fixture_WSASendTo(1,bufs,2,&bytes,0,addr,size,0,0);
    fixture_WSARecvFrom(1,&rx,1,&bytes,&flags,addr,&size,overlap,0);memcpy(data,"from",4);completed_bytes=4;
    fixture_GetQueuedCompletionStatus(0,&bytes,&key,&returned,0);
    usleep(150000);return 0;
}
'''


class RealFridaSyntheticTests(unittest.TestCase):
    def test_iocp_samples_only_completed_buffers_and_filters_other_ports(self):
        sys.path.insert(0, str(ROOT / "work/remote-python"))
        try:
            import frida
        except ImportError:
            self.skipTest("the project-local Frida probe runtime is unavailable")
        source = (ROOT / "tools/windows_seamless_agent.js").read_text()
        with tempfile.TemporaryDirectory(prefix="seamless-frida-") as directory:
            path = Path(directory)
            (path / "fixture.c").write_text(FIXTURE)
            binary = path / "fixture"
            subprocess.run(["cc", "-O0", "-rdynamic", str(path / "fixture.c"), "-o", str(binary)],
                           check=True, capture_output=True, timeout=30)
            device = frida.get_local_device()
            pid = device.spawn([str(binary)])
            session = device.attach(pid)
            finished = threading.Event()
            session.on("detached", lambda *args: finished.set())
            samples, errors = [], []
            script = session.create_script(source + r'''
rpc.exports.installFixture = function () {
    const real = Process.mainModule;
    const fake = { getExportByName(name) { return real.getExportByName("fixture_" + name); } };
    installWinSock(fake);completionHooks(fake);
};
''')
            def receive(message, data):
                if message.get("type") == "error": errors.append(message.get("description", "error"))
                elif message.get("type") == "send" and message.get("payload", {}).get("event") == "sample":
                    samples.append((message["payload"], data))
            script.on("message", receive)
            try:
                script.load()
                script.exports_sync.install_fixture()
                device.resume(pid)
                self.assertTrue(finished.wait(10), "the synthetic process did not finish")
            finally:
                try: session.detach()
                except frida.InvalidOperationError: pass
                if not finished.is_set(): device.kill(pid)
        self.assertEqual(errors, [])
        self.assertEqual([(m["operation"], data) for m, data in samples], [
            ("send", b"ab"), ("recv", b"rx"), ("recv", b"rx"), ("recv", b"rx"), ("sendto", b"udp"), ("recvfrom", b"udp"),
            ("WSASend", b"abcde"), ("WSARecv", b"fresh"), ("WSARecv", b"later"),
            ("WSARecv", b"large"),
            ("WSASendTo", b"ab"), ("WSARecvFrom", b"from")])
        self.assertEqual([m["completion"] for m, _ in samples if m["operation"] == "WSARecv"], ["iocp", "iocp_ex", "iocp"])
        self.assertTrue(all(m["stream"].endswith(":" + m["direction"]) for m, _ in samples))


if __name__ == "__main__":
    unittest.main()
