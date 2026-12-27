#!/usr/bin/env python3
"""Compare recovered wire buffers with pinned native constructors in Unicorn.

Only scalar field writes and allocation/copy callbacks run in an isolated CPU
emulator. No Windows process, account, network, or desktop Portal is used.
Research dependency: pip install --target work/remote-emulation unicorn==2.1.4
"""
from pathlib import Path
import argparse
import hashlib
import json
import struct
import sys

root = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(root / "src"), str(root / "work/remote-emulation"),
               str(root / "work/private-reverse/python-tools")]
from remote_media_protocol import H264AccessUnit, ImageFrame, frame_end
from remote_sdk_protocol import SdkMessage
import pefile
from unicorn import Uc, UC_ARCH_X86, UC_MODE_64, UC_HOOK_CODE
from unicorn.x86_const import (
    UC_X86_REG_RAX, UC_X86_REG_RBP, UC_X86_REG_RBX, UC_X86_REG_RCX,
    UC_X86_REG_RDI, UC_X86_REG_RDX, UC_X86_REG_R8, UC_X86_REG_R9,
    UC_X86_REG_RIP, UC_X86_REG_RSP,
)

MODULES = {
    "sl-client-desktop.dll": "9721425624bf8e1fb6c5a13a7ae331f0de6719adc1a24c1ef23999fcb4bcbd88",
    "sl-codec.dll": "94237590e1134d75943b454c3249667b60e42390b4ede1455dc950c5371801d5",
    "sl-net-p2p.dll": "127719afccfa30dd55075dd5af0ead38f3a5b101f998cc5fc9cbe80608ce42e2",
}


class Fixture:
    def __init__(self, image):
        base, data = image
        self.base = base
        self.mu = Uc(UC_ARCH_X86, UC_MODE_64)
        self.mu.mem_map(base, (len(data) + 4095) & ~4095)
        self.mu.mem_write(base, data)
        self.heap, self.stack = 0x3000000, 0x4000000
        self.mu.mem_map(self.heap, 8 * 1024 * 1024)
        self.mu.mem_map(self.stack, 1024 * 1024)
        self.callbacks = {}

    def write(self, address, data):
        self.mu.mem_write(address, data)

    def uint(self, address, value, size=8):
        self.write(address, value.to_bytes(size, "little"))

    def reg(self, register):
        return self.mu.reg_read(register)

    def object(self, address, methods):
        table = address + 0x100
        self.uint(address, table)
        for offset, callback in methods.items():
            target = self.heap + 0x9000 + len(self.callbacks) * 16
            self.callbacks[target] = callback
            self.write(target, b"\xc3")
            self.uint(table + offset, target)

    def invoke(self, start, end, parameters, *, partial=False):
        mu = self.mu
        sentinel = self.heap + 0xA000
        rsp = self.stack + 0x80008
        self.uint(rsp, sentinel)
        self.write(rsp + 0x28, bytes(16))
        mu.reg_write(UC_X86_REG_RSP, rsp)
        for position, value in enumerate(parameters):
            if position < 4:
                mu.reg_write((UC_X86_REG_RCX, UC_X86_REG_RDX, UC_X86_REG_R8, UC_X86_REG_R9)[position], value)
            else:
                self.uint(rsp + 0x28 + (position - 4) * 8, value)

        def hook(mu, address, size, user_data):
            if address == sentinel:
                mu.emu_stop()
                return
            if address in self.callbacks:
                value = self.callbacks[address]()
                mu.reg_write(UC_X86_REG_RAX, value or 0)
                pointer = self.reg(UC_X86_REG_RSP)
                target = int.from_bytes(mu.mem_read(pointer, 8), "little")
                mu.reg_write(UC_X86_REG_RSP, pointer + 8)
                mu.reg_write(UC_X86_REG_RIP, target)
                return
            if not self.base + start <= address < self.base + end:
                raise RuntimeError("Unexpected code outside the pinned constructor")

        mu.hook_add(UC_HOOK_CODE, hook)
        destination = self.base + end if partial else sentinel
        mu.emu_start(self.base + start, destination, count=10000)
        if self.reg(UC_X86_REG_RIP) != destination:
            raise RuntimeError("Native fixture did not complete within its instruction budget")


def desktop_constructor(image, payload, rectangle, kind=9, *, marker=None):
    fixture = Fixture(image)
    mu, heap = fixture.mu, fixture.heap
    monitor, source, target = heap + 0x1000, heap + 0x2000, heap + 0x3000
    source_data, target_data, rect = heap + 0x100000, heap + 0x400000, heap + 0x7000
    allocations = []

    def allocate():
        size = fixture.reg(UC_X86_REG_R8)
        if not 1 <= size <= 2 * 1024 * 1024 + 64:
            raise RuntimeError("Unexpected native allocation")
        allocations.append(size)
        fixture.uint(fixture.reg(UC_X86_REG_RDX), target)
        fixture.write(target_data, bytes(size))

    def copy():
        dst, src, length = (fixture.reg(r) for r in (UC_X86_REG_RCX, UC_X86_REG_RDX, UC_X86_REG_R8))
        if src != source_data or dst != target_data + 24 or length != len(payload):
            raise RuntimeError("Unexpected native copy")
        fixture.write(dst, bytes(mu.mem_read(src, length)))
        return dst

    fixture.object(monitor, {0: allocate, 0x50: lambda: 0})
    fixture.object(source, {0x18: lambda: source_data, 0x20: lambda: len(payload)})
    fixture.object(target, {0x10: lambda: 0, 0x18: lambda: target_data,
                            0x20: lambda: allocations[-1]})
    fixture.callbacks[fixture.base + 0x2DEDF0] = copy
    fixture.write(source_data, payload)
    fixture.write(rect, struct.pack("<4I", *rectangle))
    if marker is None:
        fixture.invoke(0x13C7B0, 0x13C901, (monitor, source, kind, rect, 0, 0))
        assert allocations == [len(payload) + 28]
    else:
        fixture.invoke(0x13CE80, 0x13CF09, (monitor, marker))
        assert allocations == [16]
    return bytes(mu.mem_read(target_data, allocations[0]))


def h264_header_constructor(image, width, height, frame_id, keyframe, display, flags):
    fixture = Fixture(image)
    heap, mu = fixture.heap, fixture.mu
    encoder, table, output, frame = heap + 0x1000, heap + 0x6000, heap + 0x20000, fixture.stack + 0x20000
    fixture.uint(encoder, table)
    fixture.uint(table + 0x10, 0, 4)  # virtual-base adjustment in this fixture
    fixture.uint(encoder + 0x18, frame_id, 4)
    fixture.uint(encoder + 0x38, width, 4)
    fixture.uint(encoder + 0x3C, height, 4)
    fixture.uint(encoder + 0x44, display, 4)
    fixture.uint(frame + 0x1398, 1 if keyframe else 3, 4)
    fixture.write(output, bytes(19) + bytes((flags,)))
    for reg, value in ((UC_X86_REG_RAX, output), (UC_X86_REG_RDI, encoder),
                       (UC_X86_REG_RBX, encoder + 0xA8), (UC_X86_REG_RBP, frame)):
        mu.reg_write(reg, value)
    fixture.invoke(0x3DD5AD, 0x3DD608, (), partial=True)
    assert int.from_bytes(mu.mem_read(encoder + 0x18, 4), "little") == frame_id + 1
    return bytes(mu.mem_read(output, 20))


def sdk_header_constructor(image, kind, flags, mode, attribute):
    fixture = Fixture(image)
    heap, mu = fixture.heap, fixture.mu
    state, buffer, data = heap + 0x1000, heap + 0x2000, heap + 0x20000
    size = [0]
    fixture.write(fixture.base + 0x5017A0, b"l")  # recovered little-endian branch
    fixture.object(buffer, {8: lambda: 0, 0x18: lambda: data, 0x20: lambda: size[0],
                            0x28: lambda: size.__setitem__(0, fixture.reg(UC_X86_REG_RDX)),
                            0x30: lambda: 65536})
    fixture.invoke(0x151230, 0x15139B, (state, buffer, kind, flags, mode, attribute))
    assert size == [36]
    return bytes(mu.mem_read(data, 36))


def verify():
    images = {}
    for name, expected in MODULES.items():
        path = root / "work/windows/daemon/plugins" / name
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise RuntimeError("Official module version does not match this profile: " + name)
        pe = pefile.PE(str(path))
        images[name] = pe.OPTIONAL_HEADER.ImageBase, pe.get_memory_mapped_image()
    cases = 0
    for frame_id, keyframe, flags in ((0, True, 0), (65535, False, 0xA5)):
        unit = H264AccessUnit(640, 480, frame_id, keyframe, b"\0\0\0\1\x65\x88\x84", 0x1234, flags)
        assert h264_header_constructor(images["sl-codec.dll"], 640, 480, frame_id, keyframe, 0x1234, flags) == unit.encode()[:20]
        frame = ImageFrame.h264(unit)
        assert desktop_constructor(images["sl-client-desktop.dll"], frame.payload, frame.rectangle) == frame.message().encode()
        cases += 2
    for marker in (0, 7, 255):
        assert desktop_constructor(images["sl-client-desktop.dll"], b"x", (0, 0, 1, 1), marker=marker) == frame_end(marker).encode()
        cases += 1
    for kind, flags, mode, attribute in ((0x060001, 0, 0, 0), (0x030020, 9, 10, 0x1040)):
        assert sdk_header_constructor(images["sl-net-p2p.dll"], kind, flags, mode, attribute) == SdkMessage(kind, bytes(16), flags, mode, attribute).encode()
        cases += 1
    return {"profile": "OPPO 17.100.15 / SDK 3.0.0.33205", "module_sha256": MODULES,
            "native_constructor_comparisons": cases, "success": True,
            "network_requests": 0, "portal_requests": 0, "desktop_input_events": 0}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = verify()
    text = json.dumps(result, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text)
    print(text, end="")


if __name__ == "__main__":
    main()
