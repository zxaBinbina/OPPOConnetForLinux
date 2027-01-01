from pathlib import Path
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from remote_input import InputDispatcher, keyboard_indicator
from remote_protocol import DesktopMessage, ProtocolError


def pointer(opcode, *, x=16384, y=16384, delta=0, flags=0):
    return DesktopMessage(None, 3, struct.pack('<BBbBhh', opcode, 0, delta, flags, x, y))


class InputTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.input = InputDispatcher(self.events.append)
        self.input.authorize(1920, 1080)

    def test_consensus_keyboard_indicators_ignore_unrelated_and_offline_leds(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.assertIsNone(keyboard_indicator(58, root))
        for name in ("input18", "input3", "device", "inputbad"):
            led = root / (name + "::capslock")
            led.mkdir()
            (led / "brightness").write_bytes(b"1\n" if name in ("input18", "input3") else b"0\n")
        self.assertIs(keyboard_indicator(58, root), True)
        self.assertIsNone(keyboard_indicator(69, root))
        path = root / "input3::capslock/brightness"
        for value in (b"0", b"2", b"text", b""):
            path.write_bytes(value)
            self.assertIsNone(keyboard_indicator(58, root))
        path.unlink()
        self.assertIsNone(keyboard_indicator(58, root))

    def test_toggle_requests_sync_only_changed_leds_and_do_not_bounce(self):
        values = {58: True, 69: False, 70: None}
        now = 1
        device = InputDispatcher(self.events.append, toggle_state=values.get, clock=lambda: now)
        sync = DesktopMessage(0xf2, 0x50, struct.pack("<I", 7))
        self.assertFalse(device.dispatch(sync))
        device.authorize(100, 200)
        self.assertFalse(device.dispatch(DesktopMessage(0xf2, 0x50, struct.pack("<I", 8))))
        self.assertTrue(device.dispatch(sync))
        self.assertTrue(device.dispatch(sync))
        self.assertEqual(self.events, [dict(type="keycode", keycode=69, pressed=down) for down in (True, False)])
        self.events.clear()
        values[69] = True
        self.assertTrue(device.dispatch(sync))
        self.assertFalse(self.events)
        now += 1
        key = lambda vk, flags: DesktopMessage(None, 4, struct.pack("<BBH", vk, 0, flags))
        self.assertFalse(device.dispatch(key(65, 0x600)))
        self.assertFalse(device.dispatch(key(0x91, 0x400)))
        self.assertTrue(device.dispatch(key(0x14, 0x400)))
        self.assertEqual([op["keycode"] for op in self.events], [58, 58])
        self.assertTrue(device.dispatch(key(0x10, 0)))
        values[70] = False
        self.assertFalse(device.dispatch(key(0x91, 0x600)))
        device.release()
        self.assertFalse(device.toggle_pending)
        self.assertNotIn(70, [op["keycode"] for op in self.events])

    def test_wheel_preserves_subnotch_delta_direction_and_separate_axes(self):
        for _ in range(6):
            self.input.dispatch(pointer(11, delta=100, x=-1, y=-1))
        self.assertEqual(self.events, [{'type': 'axis', 'axis': 0, 'steps': -1}] * 5)
        self.events.clear()
        self.input.dispatch(pointer(11, delta=-60, x=-1, y=-1))
        self.input.dispatch(pointer(12, delta=60, x=-1, y=-1))
        self.assertFalse(self.events)
        self.input.dispatch(pointer(11, delta=-60, x=-1, y=-1))
        self.input.dispatch(pointer(12, delta=60, x=-1, y=-1))
        self.assertEqual(self.events, [{'type': 'axis', 'axis': 0, 'steps': 1},
                                       {'type': 'axis', 'axis': 1, 'steps': 1}])

    def test_opposite_wheel_deltas_cancel_and_shutdown_discards_remainder(self):
        for delta in (100, -100, 20):
            self.input.dispatch(pointer(11, delta=delta, x=-1, y=-1))
        self.assertFalse(self.events)
        self.input.release()
        self.input.authorize(1920, 1080)
        self.input.dispatch(pointer(11, delta=100, x=-1, y=-1))
        self.assertFalse(self.events)

    def test_drag_release_moves_to_final_position_before_releasing(self):
        self.input.dispatch(pointer(2, x=0, y=0))
        self.events.clear()
        self.input.dispatch(pointer(3, x=32767, y=32767))
        self.assertEqual(self.events, [{'type': 'motion', 'x': 1919, 'y': 1079},
                                       {'type': 'button', 'button': 272, 'pressed': False}])
        self.assertFalse(self.input.held_buttons)

    def test_negative_button_coordinates_use_current_cursor(self):
        self.input.dispatch(pointer(2, x=-1, y=-1))
        self.input.dispatch(pointer(3, x=-1, y=-1))
        self.assertEqual(self.events, [{'type': 'button', 'button': 272, 'pressed': True},
                                       {'type': 'button', 'button': 272, 'pressed': False}])

    def test_cancel_releases_primary_buttons_and_keeps_side_button_state(self):
        for opcode in (2, 5, 8, 14):
            self.input.dispatch(pointer(opcode))
        self.events.clear()
        self.input.dispatch(pointer(0))
        self.assertEqual([e['button'] for e in self.events if e['type'] == 'button'], [272, 273, 274])
        self.assertEqual(self.input.held_buttons, {275})
        self.input.release()
        self.assertEqual(self.events[-1], {'type': 'button', 'button': 275, 'pressed': False})

    def test_side_double_click_retains_last_press_until_up_or_close(self):
        for opcode, button in ((16, 275), (19, 276)):
            self.input.dispatch(pointer(opcode))
            states = [e['pressed'] for e in self.events if e.get('button') == button]
            self.assertEqual(states, [True, False, True])
        self.assertEqual(self.input.held_buttons, {275, 276})
        self.input.release()
        self.assertEqual([e['pressed'] for e in self.events[-2:]], [False, False])

    def test_relative_flag_uses_signed_normalized_deltas_not_absolute_motion(self):
        self.input.dispatch(pointer(1, x=-1000, y=2000, flags=2))
        self.assertEqual(self.events, [{'type': 'motion_relative', 'dx': -58, 'dy': 66}])

    def test_center_relative_mode_transition_and_return_to_absolute(self):
        mode = lambda value: DesktopMessage(0xf2, 0x4a, struct.pack('<I', value))
        self.input.dispatch(mode(1))
        self.input.dispatch(pointer(1, x=20000, y=10000))
        self.assertFalse(self.events)
        self.input.dispatch(pointer(1, x=16384, y=16384))
        self.assertEqual(self.events[-1], {'type': 'motion_relative', 'dx': 0, 'dy': 0})
        self.input.dispatch(mode(1))  # Repeated configuration does not consume a move.
        self.input.dispatch(pointer(1, x=32767, y=32767))
        self.assertEqual(self.events[-1], {'type': 'motion_relative', 'dx': 960, 'dy': 540})
        self.input.dispatch(pointer(2))
        self.assertEqual(self.events[-1]['type'], 'button')
        self.input.dispatch(mode(0))
        self.input.dispatch(pointer(1, x=0, y=0))
        self.assertEqual(self.events[-1], {'type': 'motion', 'x': 0, 'y': 0})

    def test_mode_toggles_without_motion_do_not_drop_the_next_relative_delta(self):
        for mode in (1, 0):
            self.input.dispatch(DesktopMessage(0xf2, 0x4a, struct.pack('<I', mode)))
        self.input.dispatch(pointer(1, x=-1000, y=2000, flags=2))
        self.assertEqual(self.events, [{'type': 'motion_relative', 'dx': -58, 'dy': 66}])

    def test_relative_origin_and_sensitivity_persist_when_zero_means_keep_gain(self):
        def configure(gain, x, y):
            self.input.dispatch(DesktopMessage(0xf2, 0x4c, struct.pack('<III', gain, x, y)))
        configure(150, 8192, 24576)
        self.input.dispatch(DesktopMessage(0xf2, 0x4a, struct.pack('<I', 1)))
        self.input.dispatch(pointer(1))
        self.input.dispatch(pointer(1, x=8192, y=24576))
        self.assertEqual(self.events[-1], {'type': 'motion_relative', 'dx': 0, 'dy': 0})
        configure(0, 16384, 16384)
        self.assertEqual(self.input.pointer_sensitivity, 150)
        self.input.dispatch(pointer(1, x=32767, y=32767))
        self.assertEqual(self.events[-1], {'type': 'motion_relative', 'dx': 1440, 'dy': 810})
        self.input.release()
        self.assertEqual(self.input.pointer_sensitivity, 0)
        self.assertEqual(self.input.pointer_origin, (16384, 16384))

    def test_invalid_pointer_configuration_cannot_change_existing_state(self):
        for body in (bytes(11), struct.pack('<III', 1001, 0, 0), struct.pack('<III', 100, 32768, 0)):
            with self.assertRaises(ProtocolError):
                self.input.dispatch(DesktopMessage(0xf2, 0x4c, body))
        self.assertEqual(self.input.pointer_origin, (16384, 16384))
        self.assertEqual(self.input.pointer_sensitivity, 0)

    def test_unknown_messages_have_no_pointer_side_effects_and_touch_release_is_safe(self):
        for opcode in (13, 20, 255):
            self.assertFalse(self.input.dispatch(pointer(opcode)))
        for flags in (1, 4, 128):
            self.assertFalse(self.input.dispatch(pointer(1, flags=flags)))
        self.assertFalse(self.events)
        self.input.dispatch(pointer(2))
        self.events.clear()
        self.assertTrue(self.input.dispatch(pointer(3, flags=1)))
        self.assertEqual(self.events, [{'type': 'button', 'button': 272, 'pressed': False}])

    def test_release_attempts_every_held_input_even_if_one_emission_fails(self):
        self.input.dispatch(DesktopMessage(None, 4, bytes.fromhex('11000000')))
        self.input.dispatch(DesktopMessage(None, 4, bytes.fromhex('10000000')))
        self.input.dispatch(pointer(2))
        self.events.clear()
        def failing_emit(event):
            self.events.append(event)
            if event.get('keycode') == 29:
                raise OSError('fixture failure')
        self.input.emit = failing_emit
        with self.assertRaises(OSError):
            self.input.release()
        self.assertEqual([e['type'] for e in self.events], ['keycode', 'keycode', 'button'])
        self.assertFalse(self.input.authorized or self.input.held_keys or self.input.held_buttons)

    def test_partial_text_emission_is_tracked_for_release(self):
        def failing_emit(event):
            self.events.append(event)
            if event['pressed']:
                raise OSError('fixture flush failure after write')
        self.input.emit = failing_emit
        message = DesktopMessage(None, 0x1f, struct.pack('<I', 1) + '中'.encode('utf-16-le'))
        with self.assertRaises(OSError):
            self.input.dispatch(message)
        self.input.emit = self.events.append
        self.input.release()
        self.assertEqual(self.events[-1], {'type': 'keysym', 'keysym': 0x01004e2d, 'pressed': False})
        self.assertFalse(self.input.held_keysyms)

    def test_extended_inputs_remain_gated_by_authorization(self):
        self.input.release()
        for message in (pointer(1, flags=2), pointer(12, delta=120), pointer(16)):
            self.assertFalse(self.input.dispatch(message))
        self.assertFalse(self.events)

    def test_windows_desktop_shortcuts_are_consumed_without_stuck_keys(self):
        actions = []
        self.input.system_action = actions.append
        def key(vk, pressed):
            self.input.dispatch(DesktopMessage(None, 4, struct.pack('<BBH', vk, 0, int(not pressed))))
        for modifiers, vk, action in (
            ((0x5b,), 0x4c, 'lock'), ((0x5b,), 0x52, 'runner'), ((0x5b,), 9, 'overview'),
            ((0x5b,), 0x44, 'show_desktop'), ((0x5b,), 0x45, 'file_manager'),
            ((0x5b,), 0x26, 'maximize'), ((0x5b,), 0x28, 'minimize'), ((0x5b,), 0x49, 'settings'),
            ((0x5b, 0x11), 0x25, 'previous_desktop'), ((0x5b, 0x11), 0x27, 'next_desktop'),
            ((0x11, 0x10), 0x1b, 'task_manager'), ((0xa2, 0xa4), 0x2e, 'logout_prompt'),
        ):
            for modifier in modifiers:
                key(modifier, True)
            key(vk, True)
            key(vk, True)
            key(vk, False)
            for modifier in reversed(modifiers):
                key(modifier, False)
            self.assertEqual(actions[-1], action)
            self.assertFalse(self.input.held_keys or self.input.consumed_vks)
        self.assertEqual(len(actions), 12)
        self.assertTrue(all(event.get('keycode') in (125, 29, 42, 56) for event in self.events))

    def test_unmodified_text_does_not_turn_into_a_held_modifier_shortcut(self):
        control = DesktopMessage(None, 4, bytes.fromhex('a2000000'))
        self.input.dispatch(control)
        message = DesktopMessage(None, 0x1f, struct.pack('<I', 2) + 'A中'.encode('utf-16-le'))
        self.input.dispatch(message)
        self.assertEqual([event['pressed'] for event in self.events if event['type'] == 'keycode'],
                         [True, False, True])
        self.assertEqual(self.input.held_keys, {29})
        self.assertEqual([event['keysym'] for event in self.events if event['type'] == 'keysym' and event['pressed']],
                         [0x41, 0x01004E2D])


if __name__ == '__main__':
    unittest.main()
