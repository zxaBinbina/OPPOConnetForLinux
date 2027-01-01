//! ColorOS PcExtDisplayMessageFactory v3. Coordinates are relative to the
//! actual Android rendering surface, not the full device resolution.

use super::PortalSession;
use anyhow::Result;
use std::collections::BTreeSet;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct Point {
    x: u32,
    y: u32,
    w: u32,
    h: u32,
}

impl Point {
    fn map(self, fallback: Option<(u32, u32)>, logical: (u32, u32)) -> Option<(f64, f64)> {
        let (w, h) = match (self.w, self.h) {
            (0, 0) => fallback?,
            size => size,
        };
        if !(1..=32768).contains(&w)
            || !(1..=32768).contains(&h)
            || self.x > w
            || self.y > h
            || logical.0 == 0
            || logical.1 == 0
        {
            return None;
        }
        // Android clamps inclusive edges to viewWidth/viewHeight. Keep the
        // final pixel inside this Portal stream, including at fractional scale.
        let coord = |p: u32, source: u32, target: u32| {
            (p as f64 * target as f64 / source as f64).min((target - 1) as f64)
        };
        Some((coord(self.x, w, logical.0), coord(self.y, h, logical.1)))
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Event {
    Pointer(Point, i32, u8),
    Scroll(Point, i32, i32),
    Key(i32, bool),
    Cancel,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) struct Input(Event);

fn android_key(code: u32) -> Option<i32> {
    // Android KeyEvent -> Linux evdev, which the Portal expects without an X11 offset.
    const ALPHA: [i32; 26] = [
        30, 48, 46, 32, 18, 33, 34, 35, 23, 36, 37, 38, 50, 49, 24, 25, 16, 19, 31, 20, 22, 47, 17,
        45, 21, 44,
    ];
    Some(match code {
        7 => 11,
        8..=16 => code as i32 - 6,
        19 => 103,
        20 => 108,
        21 => 105,
        22 => 106,
        29..=54 => ALPHA[(code - 29) as usize],
        55 => 51,
        56 => 52,
        57 => 56,
        58 => 100,
        59 => 42,
        60 => 54,
        61 => 15,
        62 => 57,
        66 => 28,
        67 => 14,
        68 => 41,
        69 => 12,
        70 => 13,
        71 => 26,
        72 => 27,
        73 => 43,
        74 => 39,
        75 => 40,
        76 => 53,
        92 => 104,
        93 => 109,
        111 => 1,
        112 => 111,
        113 => 29,
        114 => 97,
        115 => 58,
        116 => 70,
        117 => 125,
        118 => 126,
        122 => 102,
        123 => 107,
        124 => 110,
        131..=140 => code as i32 - 72,
        141 => 87,
        142 => 88,
        143 => 69,
        144..=153 => [82, 79, 80, 81, 75, 76, 77, 71, 72, 73][(code - 144) as usize],
        154 => 98,
        155 => 55,
        156 => 74,
        157 => 78,
        158 => 83,
        160 => 96,
        _ => return None,
    })
}

pub(super) fn parse(raw: &[u8]) -> Option<Input> {
    const HEAD: &[u8] = &[0x81, 3, 1, 31];
    let buf = if raw.starts_with(HEAD) {
        raw
    } else {
        raw.get(8..)?
    };
    if !buf.starts_with(HEAD)
        || !(7..=192).contains(&buf.len())
        || (u16::from_be_bytes([buf[4], buf[5]]) as usize) + 6 != buf.len()
    {
        return None;
    }
    let u16_at = |i: usize| u16::from_be_bytes([buf[i], buf[i + 1]]) as u32;
    let u32_at = |i: usize| u32::from_be_bytes([buf[i], buf[i + 1], buf[i + 2], buf[i + 3]]);
    let point = |xy, wh| Point {
        x: u32_at(xy),
        y: u32_at(xy + 4),
        w: u16_at(wh),
        h: u16_at(wh + 2),
    };
    let event = match (buf[6], buf.len()) {
        (1, 16) if buf[7] <= 1 => Event::Key(android_key(u32_at(8))?, buf[7] == 0),
        (2, 27) => Event::Scroll(point(7, 15), u32_at(19) as i32, u32_at(23) as i32),
        (4, 27) | (8, 35) => {
            let button = if buf[6] == 8 {
                0x110
            } else {
                match u32_at(23) {
                    0 => 0x110,
                    1 => 0x112,
                    2 => 0x111,
                    _ => return None,
                }
            };
            let action = match u32_at(7) {
                0 | 11 => 0,
                1 | 12 => 1,
                2 | 7 | 9 => 2,
                3 | 10 => 3,
                _ => return None,
            };
            Event::Pointer(point(11, 19), button, action)
        }
        (16, n) if n >= 30 && n == 12 + 18 * usize::from(buf[11]) => {
            if buf[11] > 1 {
                // The desktop pointer has no second contact. Cancel the drag;
                // two-finger wheel gestures have their own scroll messages.
                Event::Cancel
            } else {
                let action = u32_at(7);
                if action > 3 || u32_at(12) > 31 || buf[28..] != [1, 0] {
                    return None;
                }
                Event::Pointer(point(20, 16), 0x110, action as u8)
            }
        }
        _ => return None,
    };
    Some(Input(event))
}

#[derive(Debug, PartialEq)]
enum Op {
    Motion(f64, f64),
    Button(i32, bool),
    Key(i32, bool),
    Axis(u32, i32),
}

#[derive(Default)]
pub(super) struct Held {
    buttons: BTreeSet<i32>,
    keys: BTreeSet<i32>,
}
impl Held {
    fn translate(
        &mut self,
        ev: Input,
        devices: u32,
        phone: Option<(u32, u32)>,
        logical: (u32, u32),
    ) -> Vec<Op> {
        let mut output = Vec::new();
        match ev.0 {
            Event::Key(code, down) if devices & 1 != 0 => {
                if if down {
                    self.keys.insert(code)
                } else {
                    self.keys.remove(&code)
                } {
                    output.push(Op::Key(code, down));
                }
            }
            Event::Pointer(point, button, action) if devices & 2 != 0 => {
                if let Some((x, y)) = point.map(phone, logical).filter(|_| action != 3) {
                    output.push(Op::Motion(x, y));
                    if action == 0 && self.buttons.insert(button) {
                        output.push(Op::Button(button, true));
                    }
                }
                if matches!(action, 1 | 3) && self.buttons.remove(&button) {
                    output.push(Op::Button(button, false));
                }
            }
            Event::Scroll(point, h, v) if devices & 2 != 0 => {
                if let Some((x, y)) = point.map(phone, logical) {
                    output.push(Op::Motion(x, y));
                    if v != 0 {
                        output.push(Op::Axis(0, -v.clamp(-12, 12)));
                    }
                    if h != 0 {
                        output.push(Op::Axis(1, h.clamp(-12, 12)));
                    }
                }
            }
            Event::Cancel => {
                for b in std::mem::take(&mut self.buttons) {
                    output.push(Op::Button(b, false));
                }
            }
            _ => {}
        }
        output
    }

    pub(super) async fn dispatch(
        &mut self,
        portal: &PortalSession,
        ev: Input,
        phone: Option<(u32, u32)>,
    ) -> Result<()> {
        let ops = self.translate(
            ev,
            portal.devices,
            phone,
            (portal.logical_w, portal.logical_h),
        );
        for op in ops {
            match op {
                Op::Motion(x, y) => portal.notify_pointer_motion_absolute(x, y).await?,
                Op::Button(b, down) => portal.notify_pointer_button(b, down).await?,
                Op::Key(k, down) => portal.notify_keyboard_keycode(k, down).await?,
                Op::Axis(axis, n) => portal.notify_pointer_axis_discrete(axis, n).await?,
            }
        }
        Ok(())
    }
    pub(super) async fn release(&mut self, portal: &PortalSession) {
        for b in std::mem::take(&mut self.buttons) {
            let _ = portal.notify_pointer_button(b, false).await;
        }
        for key in std::mem::take(&mut self.keys) {
            let _ = portal.notify_keyboard_keycode(key, false).await;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn touch() -> Vec<u8> {
        hex::decode("8103011f001810000000000100000000050002d000000280000001680100").unwrap()
    }
    #[test]
    fn uses_view_size_with_or_without_transport_prefix() {
        let frame = touch();
        let mut held = Held::default();
        for ev in [frame.clone(), [vec![3; 8], frame.clone()].concat()] {
            let ops = held.translate(parse(&ev).unwrap(), 2, Some((2800, 1272)), (1920, 1080));
            assert_eq!(ops.first(), Some(&Op::Motion(960., 540.)));
        }
        assert_eq!(held.buttons.len(), 1);
        let mut release = frame;
        release[10] = 1;
        release[20] = 0xff;
        assert_eq!(
            held.translate(parse(&release).unwrap(), 2, None, (1920, 1080)),
            [Op::Button(0x110, false)]
        );
        assert!(held.buttons.is_empty());
        assert_eq!(
            Point {
                x: 720,
                y: 1280,
                w: 720,
                h: 1280
            }
            .map(None, (1080, 1920)),
            Some((1079., 1919.))
        );
        assert_eq!(
            Point {
                x: 1280,
                y: 1440,
                w: 0,
                h: 0
            }
            .map(Some((2560, 1440)), (800, 600)),
            Some((400., 599.))
        );
    }

    #[test]
    fn validates_lengths_devices_and_contact_count() {
        let mut held = Held::default();
        let mut frame = touch();
        for end in 0..frame.len() {
            assert!(parse(&frame[..end]).is_none());
        }
        assert!(held
            .translate(parse(&frame).unwrap(), 0, None, (800, 600))
            .is_empty());
        held.translate(parse(&frame).unwrap(), 2, None, (800, 600));
        frame[11] = 2;
        assert!(parse(&frame).is_none());
        frame[5] += 18;
        frame.extend_from_within(12..30);
        assert_eq!(
            held.translate(parse(&frame).unwrap(), 2, None, (800, 600)),
            [Op::Button(0x110, false)]
        );
        for kind in [1, 2, 4, 8, 16, 42] {
            for len in 1..=240 {
                let mut f = vec![0; len + 6];
                f[..7].copy_from_slice(&[0x81, 3, 1, 31, 0, len as u8, kind]);
                let _ = parse(&f);
            }
        }
    }

    #[test]
    fn maps_only_permitted_keys_and_buttons_and_limits_scroll() {
        let mut held = Held::default();
        let mut key = hex::decode("8103011f000a01000000001d00000000").unwrap();
        let mut event = |bytes: &[u8], devices| {
            held.translate(parse(bytes).unwrap(), devices, None, (1280, 720))
        };
        assert!(event(&key, 2).is_empty());
        assert_eq!(event(&key, 1), [Op::Key(30, true)]);
        assert!(event(&key, 1).is_empty());
        key[7] = 1;
        assert_eq!(event(&key, 1), [Op::Key(30, false)]);
        key[11] = 26;
        assert!(parse(&key).is_none());
        let click = hex::decode("8103011f001504000000000000028000000168050002d000000002").unwrap();
        assert_eq!(
            event(&click, 2),
            [Op::Motion(640., 360.), Op::Button(0x111, true)]
        );
        let scroll = hex::decode("8103011f0015020000028000000168050002d0ffffffff80000000").unwrap();
        assert_eq!(
            event(&scroll, 2),
            [Op::Motion(640., 360.), Op::Axis(0, 12), Op::Axis(1, -1)]
        );
        let pen =
            hex::decode("8103011f001d08000000020000028000000168050002d0000000000000000000000000")
                .unwrap();
        assert_eq!(event(&pen, 2), [Op::Motion(640., 360.)]);
    }
}
