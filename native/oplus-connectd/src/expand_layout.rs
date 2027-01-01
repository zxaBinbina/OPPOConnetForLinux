//! Position only the single output created by our KDE ScreenCast request.
//! kscreen-doctor renumbers outputs across probes. Use connector UUIDs for
//! every write, and compare the applied layout before undoing temporary edits.

use anyhow::{bail, ensure, Context, Result};
use serde::Deserialize;
use std::collections::HashSet;
use std::time::Duration;
use tokio::process::Command;

const PORTAL_PREFIX: &str = "Virtual-virtual-xdp-kde-";

#[derive(Default, Debug, Clone, Copy, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub enum Side {
    #[default]
    Right,
    Left,
    Top,
    Bottom,
}

#[derive(Default, Debug, Clone, Copy)]
pub struct Options {
    pub side: Side,
    pub portrait: bool,
    pub primary: bool,
}

#[derive(Default, Debug, Clone, PartialEq, Eq)]
pub struct Output {
    name: String,
    uuid: String,
    priority: u32,
    x: i32,
    y: i32,
    width: i32,
    height: i32,
    rotation: u32,
    scale: String,
}

fn strip_ansi(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    let mut chars = input.chars().peekable();
    while let Some(c) = chars.next() {
        if c == '\x1b' && chars.peek() == Some(&'[') {
            chars.next();
            for nc in chars.by_ref() {
                if nc.is_ascii_alphabetic() {
                    break;
                }
            }
        } else {
            out.push(c);
        }
    }
    out
}

impl Output {
    fn size(&self) -> (u32, u32) {
        (self.width as u32, self.height as u32)
    }
    fn valid(&self) -> bool {
        self.uuid.len() == 36
            && self.uuid.bytes().enumerate().all(|(i, b)| {
                if matches!(i, 8 | 13 | 18 | 23) {
                    b == b'-'
                } else {
                    b.is_ascii_hexdigit()
                }
            })
            && !self.name.is_empty()
            && self.priority < 256
            && (0..=131072).contains(&self.x)
            && (0..=131072).contains(&self.y)
            && (1..=32768).contains(&self.width)
            && (1..=32768).contains(&self.height)
            && matches!(self.rotation, 1 | 2 | 4 | 8)
            && !self.scale.is_empty()
    }
}

// KDE may use priorities starting at either 0 or 1. Keep only relative order.
fn normalize(outputs: &mut [Output]) {
    outputs.sort_by_key(|o| o.priority);
    for (i, out) in outputs.iter_mut().enumerate() {
        out.priority = (i + 1) as u32;
    }
}

fn parse(raw: &str) -> Option<Vec<Output>> {
    let clean = strip_ansi(raw);
    let mut outputs = Vec::new();
    let mut uuids = HashSet::new();
    let mut names = HashSet::new();
    let mut priorities = HashSet::new();
    for chunk in clean.split("Output:").skip(1) {
        let mut lines = chunk.lines();
        let mut fields = lines.next()?.split_whitespace();
        fields.next()?;
        let mut out = Output {
            name: fields.next()?.to_string(),
            uuid: fields.next()?.to_string(),
            priority: u32::MAX,
            x: -1,
            y: -1,
            ..Default::default()
        };
        let mut active = false;
        for line in lines.map(str::trim) {
            if matches!(line, "enabled" | "disable unsupported") {
                active = true
            } else if let Some(p) = line.strip_prefix("priority ") {
                out.priority = p.trim().parse().ok()?;
            } else if let Some(r) = line.strip_prefix("Rotation:") {
                out.rotation = r.trim().parse().ok()?;
            } else if let Some(s) = line.strip_prefix("Scale:") {
                out.scale = s.trim().to_string();
            } else if let Some(g) = line.strip_prefix("Geometry:") {
                let mut parts = g.split_whitespace();
                let (x, y) = parts.next()?.split_once(',')?;
                let (w, h) = parts.next()?.split_once('x')?;
                (out.x, out.y, out.width, out.height) = (
                    x.parse().ok()?,
                    y.parse().ok()?,
                    w.parse().ok()?,
                    h.parse().ok()?,
                );
            }
        }
        if active {
            if !out.valid()
                || !uuids.insert(out.uuid.clone())
                || !names.insert(out.name.clone())
                || !priorities.insert(out.priority)
            {
                return None;
            }
            outputs.push(out);
        }
    }
    normalize(&mut outputs);
    (!outputs.is_empty()).then_some(outputs)
}

async fn doctor(args: &[String]) -> Result<String> {
    let out = tokio::time::timeout(
        Duration::from_secs(2),
        Command::new("kscreen-doctor")
            .args(args)
            .env("LC_ALL", "C")
            .env("LANGUAGE", "C")
            .kill_on_drop(true)
            .output(),
    )
    .await??;
    ensure!(out.status.success(), "KScreen operation failed");
    Ok(String::from_utf8(out.stdout)?)
}
pub async fn snapshot() -> Option<Vec<Output>> {
    parse(&doctor(&["-o".into()]).await.ok()?)
}

pub async fn primary_size() -> (u32, u32) {
    snapshot()
        .await
        .and_then(|v| v.first().map(Output::size))
        .unwrap_or((1920, 1080))
}

#[derive(Debug)]
pub struct Layout {
    initial: Vec<Output>,
    applied: Vec<Output>,
    pub size: (u32, u32),
}

impl Layout {
    fn plan(before: &[Output], now: &[Output], logical: (u32, u32), opts: Options) -> Option<Self> {
        if before.is_empty() || now.len() != before.len() + 1 {
            return None;
        }
        let mut existing = now.to_vec();
        let i = existing
            .iter()
            .position(|o| !before.iter().any(|b| b.uuid == o.uuid))?;
        let mut new = existing.remove(i);
        normalize(&mut existing);
        if existing != before
            || !new.name.starts_with(PORTAL_PREFIX)
            || new.scale != "1" && new.scale != "1.0"
            || !matches!(new.rotation, 1 | 2)
            || new.size() != logical
            || new.width == new.height
        {
            return None;
        }
        if opts.portrait != (new.height > new.width) {
            new.rotation = if new.rotation == 1 { 2 } else { 1 };
            std::mem::swap(&mut new.width, &mut new.height);
        }
        // Align to the outermost real screen, even for staggered arrangements.
        let (dx, dy) = match opts.side {
            Side::Right => {
                let edge = before.iter().max_by_key(|o| o.x + o.width)?;
                (new.x, new.y) = (edge.x + edge.width, edge.y);
                (0, 0)
            }
            Side::Bottom => {
                let edge = before.iter().max_by_key(|o| o.y + o.height)?;
                (new.x, new.y) = (edge.x, edge.y + edge.height);
                (0, 0)
            }
            Side::Left => {
                let edge = before.iter().min_by_key(|o| o.x)?;
                (new.x, new.y) = (0, edge.y);
                (new.width - edge.x, 0)
            }
            Side::Top => {
                let edge = before.iter().min_by_key(|o| o.y)?;
                (new.x, new.y) = (edge.x, 0);
                (0, new.height - edge.y)
            }
        };
        for out in &mut existing {
            out.x += dx;
            out.y += dy;
        }
        let size = new.size();
        new.priority = if opts.primary { 0 } else { now.len() as u32 };
        existing.push(new);
        normalize(&mut existing);
        if !existing.iter().all(Output::valid) {
            return None;
        }
        Some(Self {
            initial: now.to_vec(),
            applied: existing,
            size,
        })
    }

    fn changes(from: &[Output], to: &[Output]) -> Vec<String> {
        let mut args = vec![];
        let mut reorder = false;
        for out in to {
            if let Some(old) = from.iter().find(|o| o.uuid == out.uuid) {
                if old.rotation != out.rotation {
                    let orientation = if out.rotation == 2 { "left" } else { "normal" };
                    args.push(format!("output.{}.rotation.{orientation}", out.uuid));
                }
                if (old.x, old.y) != (out.x, out.y) {
                    args.push(format!("output.{}.position.{},{}", out.uuid, out.x, out.y));
                }
                reorder |= old.priority != out.priority;
            }
        }
        if reorder {
            args.extend(
                to.iter()
                    .map(|o| format!("output.{}.priority.{}", o.uuid, o.priority)),
            );
        }
        args
    }

    pub async fn apply(before: &[Output], logical: (u32, u32), opts: Options) -> Result<Self> {
        for _ in 0..6 {
            let now = snapshot().await.context("no active KScreen outputs")?;
            if before != now {
                let plan = Self::plan(before, &now, logical, opts)
                    .context("could not uniquely identify the new virtual screen")?;
                let args = Self::changes(&plan.initial, &plan.applied);
                if !args.is_empty() {
                    doctor(&args).await?;
                    ensure!(
                        snapshot().await.as_ref() == Some(&plan.applied),
                        "KScreen did not apply virtual layout"
                    );
                }
                return Ok(plan);
            }
            tokio::time::sleep(Duration::from_millis(120)).await;
        }
        bail!("no new KDE portal screen");
    }

    pub async fn restore(self) -> Result<()> {
        if self.applied == self.initial {
            return Ok(());
        }
        if snapshot().await.as_ref() != Some(&self.applied) {
            // A hotplug, user edit or early Portal close takes precedence.
            return Ok(());
        }
        doctor(&Self::changes(&self.applied, &self.initial)).await?;
        ensure!(
            snapshot().await.as_ref() == Some(&self.initial),
            "could not restore virtual layout"
        );
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn fixture() -> (Vec<Output>, Vec<Output>) {
        let a = Output {
            name: "DP-1".into(),
            uuid: "aaaaaaaa-0000-0000-0000-000000000001".into(),
            priority: 1,
            x: 0,
            y: 180,
            width: 1920,
            height: 1080,
            rotation: 1,
            scale: "1.5".into(),
        };
        let b = Output {
            name: "HDMI-1".into(),
            uuid: "aaaaaaaa-0000-0000-0000-000000000002".into(),
            priority: 2,
            x: 1920,
            y: 0,
            width: 1280,
            height: 1280,
            ..a.clone()
        };
        let c = Output {
            name: format!("{PORTAL_PREFIX}org.example.App-1"),
            uuid: "aaaaaaaa-0000-0000-0000-000000000003".into(),
            priority: 3,
            x: 3200,
            y: 0,
            scale: "1".into(),
            ..a.clone()
        };
        (vec![a.clone(), b.clone()], vec![a, b, c])
    }

    #[test]
    fn uses_stable_identifiers_and_handles_zero_based_priority() {
        let sample="\x1b[01;32mOutput: \x1b[0;0m1 eDP-1 aaaaaaaa-0000-0000-0000-000000000001\n\
            \tdisable unsupported\n\tpriority 0\n\tGeometry: 0,0 1920x1200\n\tRotation: 1\n\tScale: 1.5\n\
            Output: 2 DP-2 aaaaaaaa-0000-0000-0000-000000000002\n\tdisabled\n";
        let out = parse(sample).unwrap();
        assert_eq!(out.len(), 1);
        assert_eq!(out[0].priority, 1);
        assert_eq!(out[0].size(), (1920, 1200));
        assert!(parse(&sample.replace("aaaa", "a.bc")).is_none());
        assert!(parse(&sample.replace("1920", "2147483647")).is_none());
        assert!(parse(&sample.repeat(2)).is_none());
    }

    #[test]
    fn detects_only_the_portal_output_without_concurrent_edits() {
        let (before, now) = fixture();
        let plan = |v: &[Output]| Layout::plan(&before, v, (1920, 1080), Options::default());
        assert!(plan(&now).is_some());
        assert!(plan(&before).is_none());
        assert!(Layout::plan(&[], &now[2..], (1920, 1080), Options::default()).is_none());
        for key in ["real", "resize", "hotplug", "manual", "duplicate", "scale"] {
            let mut edited = now.clone();
            match key {
                "real" => edited[2].name = "HDMI-2".into(),
                "resize" => edited[2].width = 1280,
                "hotplug" => edited.push(before[0].clone()),
                "manual" => edited[1].x += 50,
                "duplicate" => edited[2].uuid = before[1].uuid.clone(),
                _ => edited[2].scale = "2".into(),
            }
            assert!(plan(&edited).is_none(), "{key}");
        }
    }

    #[test]
    fn leaves_physical_screens_intact_and_positions_against_outer_edge() {
        let (before, now) = fixture();
        for (side, position, offset) in [
            (Side::Right, (3200, 0), (0, 0)),
            (Side::Bottom, (1920, 1280), (0, 0)),
            (Side::Top, (1920, 0), (0, 1920)),
            (Side::Left, (0, 180), (1080, 0)),
        ] {
            let plan = Layout::plan(
                &before,
                &now,
                (1920, 1080),
                Options {
                    primary: true,
                    portrait: true,
                    side,
                },
            )
            .unwrap();
            let new = &plan.applied[0];
            assert_eq!(plan.size, (1080, 1920));
            assert_eq!((new.x, new.y), position);
            for (screen, original) in plan.applied[1..].iter().zip(&before) {
                assert_eq!(screen.size(), original.size());
                assert_eq!(screen.rotation, original.rotation);
                assert_eq!((screen.x - original.x, screen.y - original.y), offset);
            }
            let commands = Layout::changes(&now, &plan.applied);
            let restore = Layout::changes(&plan.applied, &now);
            assert!(commands.iter().any(|c| c.ends_with("0003.rotation.left")));
            assert!(restore.iter().any(|c| c.ends_with("0003.rotation.normal")));
            assert!(commands
                .iter()
                .all(|c| c.starts_with("output.aaaaaaaa-") && !c.contains("App")));
            assert!(!restore.iter().any(|c| c.contains(".mode.")));
        }
    }
}
