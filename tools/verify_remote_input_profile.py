#!/usr/bin/env python3
"""Run pinned Windows pointer handlers in an isolated CPU, without desktop IO."""
import hashlib
import json
import struct

from verify_remote_media_profile import Fixture, MODULES, root, pefile
from unicorn.x86_const import (UC_X86_REG_RCX, UC_X86_REG_RDX, UC_X86_REG_R8,
                              UC_X86_REG_R14, UC_X86_REG_R15, UC_X86_REG_RBP,
                              UC_X86_REG_XMM6, UC_X86_REG_XMM7)
from remote_input import InputDispatcher, relative_pointer
from remote_protocol import DesktopMessage


def environment(image, width=1920, height=1080):
    fixture = Fixture(image)
    events = []
    state = fixture.heap + 0x10000
    fixture.write(state + 0x28, struct.pack('<6h', 0, 0, width, height, width, height))

    def send_input():
        count = fixture.reg(UC_X86_REG_RCX)
        pointer = fixture.reg(UC_X86_REG_RDX)
        assert 1 <= count <= 3 and fixture.reg(UC_X86_REG_R8) == 40
        for index in range(count):
            raw = bytes(fixture.mu.mem_read(pointer + index * 40, 40))
            assert struct.unpack_from('<I', raw)[0] == 0
            x, y, delta, flags = struct.unpack_from('<iiiI', raw, 8)
            events.append({'x': x, 'y': y, 'delta': delta, 'flags': flags})
        return count

    def memset():
        pointer, value, size = (fixture.reg(r) for r in
                                (UC_X86_REG_RCX, UC_X86_REG_RDX, UC_X86_REG_R8))
        assert size <= 120
        fixture.write(pointer, bytes((value & 255,)) * size)
        return pointer

    fixture.callbacks[fixture.base + 0x108d60] = lambda: 0
    fixture.callbacks[fixture.base + 0x2dfb60] = memset
    fixture.callbacks[fixture.base + 0x2dc310] = lambda: 0  # stack cookie check
    fixture.callbacks[fixture.base + 0x1622c0] = send_input
    for slot, callback in ((0x32dd10, send_input),
                           (0x32dd58, lambda: width if fixture.reg(UC_X86_REG_RCX) == 0 else height),
                           (0x32dea8, lambda: 1)):
        target = fixture.heap + 0xb000 + slot
        fixture.uint(fixture.base + slot, target)
        fixture.callbacks[target] = callback
    return fixture, state, events


def movement(image, x, y, *, relative=False, mode=False, transitioned=False, width=1920, height=1080,
             origin=(16384, 16384), sensitivity=0):
    fixture, state, events = environment(image, width, height)
    fixture.write(state + 0x34, bytes((int(mode), int(transitioned))))
    # Obtain the fixed center from the actual native conversion too.
    center_fixture, center_state, _ = environment(image, width, height)
    center = center_fixture.heap + 0x20000
    center_fixture.write(center, struct.pack('<II', *origin))
    center_fixture.invoke(0x1614e0, 0x1615a3, (center_state, center, center + 4))
    fixture.write(state + 0x38, bytes(center_fixture.mu.mem_read(center, 8)))
    fixture.uint(state + 0x40, sensitivity, 4)
    fixture.invoke(0x161f80, 0x16217b, (state, x & 0xffffffff, y & 0xffffffff, int(relative)),
                   extra_ranges=((0x161cb0, 0x161e30), (0x1614e0, 0x161611)))
    return events


def configure_origin(image, sensitivity, x, y, previous=0):
    fixture, state, _ = environment(image)
    fixture.uint(state + 0x40, previous, 4)
    fixture.invoke(0x1625a0, 0x162600, (state, sensitivity, x, y),
                   extra_ranges=((0x1614e0, 0x1615a3),))
    return struct.unpack('<III', bytes(fixture.mu.mem_read(state + 0x38, 12)))


def horizontal_wheel(image, delta):
    fixture, state, events = environment(image)
    message = fixture.heap + 0x20000
    fixture.write(message, struct.pack('<BBbBhh', 12, 0, delta, 0, 16384, 16384))
    fixture.write(state + 0xe0, struct.pack('<6h', 0, 0, 1920, 1080, 1920, 1080))
    for register, value in ((UC_X86_REG_R14, state), (UC_X86_REG_R15, message),
                            (UC_X86_REG_RBP, fixture.stack + 0x20000),
                            (UC_X86_REG_XMM6, int.from_bytes(struct.pack('<d', .5), 'little')),
                            (UC_X86_REG_XMM7, int.from_bytes(struct.pack('<d', 32767), 'little'))):
        fixture.mu.reg_write(register, value)
    fixture.invoke(0x16bac4, 0x16bc4f, (), partial=True)
    return events


def wheel(image, delta):
    fixture, state, events = environment(image)
    fixture.invoke(0x1621e0, 0x1621fe, (state, 16384, 16384, delta & 0xffffffff),
                   extra_ranges=((0x162330, 0x162550),))
    return events


def side_double_click(image, opcode):
    fixture, state, events = environment(image)
    fixture.invoke(0x169640, 0x1698d0, (state, opcode, 960, 540))
    return events


def verify():
    path = root / 'work/windows/daemon/plugins/sl-client-desktop.dll'
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert digest == MODULES[path.name], 'Official module version mismatch'
    pe = pefile.PE(str(path))
    image = pe.OPTIONAL_HEADER.ImageBase, pe.get_memory_mapped_image()
    cases = []
    for delta in (-128, -120, -60, -1, 0, 1, 60, 100, 120, 127):
        events = wheel(image, delta)
        assert events[-1]['flags'] == 0x800 and events[-1]['delta'] == delta
        cases.append({'case': 'wheel', 'delta': delta, 'events': events})
        events = horizontal_wheel(image, delta)
        assert events[-1]['flags'] == 0x9000 and events[-1]['delta'] == delta
        cases.append({'case': 'horizontal_wheel', 'delta': delta, 'events': events})
    for opcode, button in ((16, 1), (19, 2)):
        events = side_double_click(image, opcode)
        assert [event['flags'] for event in events] == [0x8080, 0x8100, 0x8080]
        assert [event['delta'] for event in events] == [button] * 3
        operations = []
        dispatcher = InputDispatcher(operations.append)
        dispatcher.authorize(1920, 1080)
        dispatcher.dispatch(DesktopMessage(None, 3, struct.pack('<BBBBhh', opcode, 0, 0, 0, 16384, 16384)))
        assert [op['pressed'] for op in operations if op['type'] == 'button'] == [True, False, True]
        cases.append({'case': 'side_double_click', 'opcode': opcode, 'events': events})
    for x, y in ((0, 0), (16384, 16384), (32767, 32767), (-1000, 2000), (1000, -2000)):
        events = movement(image, x, y, relative=True)
        assert len(events) == 1 and events[0]['flags'] == 1
        assert relative_pointer(x, y, 1920, 1080) == (events[0]['x'], events[0]['y'])
        cases.append({'case': 'relative_flag', 'x': x, 'y': y, 'events': events})
        events = movement(image, x, y, mode=True, transitioned=True)
        assert relative_pointer(x, y, 1920, 1080, centered=True) == (events[0]['x'], events[0]['y'])
        cases.append({'case': 'center_relative', 'x': x, 'y': y, 'events': events})
    events = movement(image, 20000, 10000, mode=True)
    assert events == [{'x': 0, 'y': 0, 'delta': 0, 'flags': 1}]
    cases.append({'case': 'mode_transition', 'events': events})
    for width, height in ((640, 480), (1365, 767), (3840, 2160)):
        for x, y in ((-32768, 32767), (-1, 1), (16384, 16384)):
            for centered in (False, True):
                events = movement(image, x, y, relative=not centered, mode=centered,
                                  transitioned=centered, width=width, height=height)
                assert relative_pointer(x, y, width, height, centered=centered) == (events[0]['x'], events[0]['y'])
                cases.append({'case': 'relative_geometry', 'size': [width, height],
                              'x': x, 'y': y, 'centered': centered, 'events': events})
    for sensitivity in (1, 33, 100, 150, 1000):
        for x, y in ((-1000, 2000), (8192, 24576), (8193, 24575)):
            events = movement(image, x, y, mode=True, transitioned=True,
                              origin=(8192, 24576), sensitivity=sensitivity)
            assert relative_pointer(x, y, 1920, 1080, centered=True,
                                    origin=(8192, 24576), sensitivity=sensitivity) == (events[0]['x'], events[0]['y'])
            cases.append({'case': 'relative_origin_and_gain', 'x': x, 'y': y,
                          'sensitivity': sensitivity, 'events': events})
    for sensitivity, previous in ((0, 0), (0, 150), (33, 150)):
        native = configure_origin(image, sensitivity, 16384, 16384, previous)
        assert native == (32768, 32768, sensitivity or previous)
        cases.append({'case': 'configure_origin', 'sensitivity': sensitivity,
                      'previous': previous, 'native': native})
    return {'module_sha256': digest, 'native_cases': len(cases), 'cases': cases,
            'success': True, 'network_requests': 0, 'portal_requests': 0, 'desktop_input_events': 0}


if __name__ == '__main__':
    print(json.dumps(verify(), indent=2))
