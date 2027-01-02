//! PcSynergyService publishes a file list without a window or a task id.
//! Pair it with a local drag leaving the only visible LAN mirror. No files
//! are fetched here. Qt still has to confirm, stat and queue each download.
use crate::{
    cast::OdmfSignalingServer,
    databus::DataBusMsg,
    desktop_watch, device_status,
    drag_files::{self, File},
    expand_control, notifications, paths,
    peers::Peers,
};
use serde_json::{json, Value};
use std::{
    collections::{HashMap, VecDeque},
    time::{Duration, Instant},
};
use tokio::sync::watch;
use zbus::Connection;

pub const SNAPSHOT: &str = "oplus-connectd-cast-export.json";
const DRAG: Duration = Duration::from_secs(20);
const GRACE: Duration = Duration::from_secs(2);
const REVIEW: Duration = Duration::from_secs(30);
const CHECK: Duration = Duration::from_secs(12);
const START: &str = "screen.mirroring.startdragremote";
const ADD: &str = "screen.mirroring.addfiles";

// The raw content URI and file paths must not reach general event consumers.
pub fn private(text: &str) -> bool {
    if !text.contains("screen.mirroring.") && !text.contains("\\u") {
        return false;
    }
    let Ok(frame) = serde_json::from_str::<Value>(text) else {
        return false;
    };
    let body = &frame["dbs_msg_payload"];
    let nested;
    let payload = if let Some(s) = body.as_str() {
        let Ok(v) = serde_json::from_str::<Value>(s) else {
            return false;
        };
        nested = v;
        &nested
    } else {
        body
    };
    matches!(payload["api"].as_str(), Some(ADD | START))
}

#[derive(Clone, Debug, PartialEq)]
pub struct Window {
    instance: String,
    selection: u64,
}

pub fn window(
    servers: &HashMap<u32, OdmfSignalingServer>,
    selected: Option<u64>,
) -> Option<Window> {
    let server = servers.get(&0)?;
    if !server.is_video_ready() {
        return None;
    }
    let launch = &server.launch;
    if servers.len() != 1
        || launch.game
        || !launch.app.is_empty()
        || launch.selection != selected
        || launch.instance.len() != 16
        || std::fs::read(paths::runtime_file("privacy-0.flag")).ok()? != b"0"
    {
        return None;
    }
    Some(Window {
        instance: launch.instance.clone(),
        selection: selected?,
    })
}

struct Notice {
    serial: u64,
    key: String,
    start: bool,
    files: Vec<File>,
}

fn parse(msg: &DataBusMsg, device: &str, local: [u8; 6], text: &str) -> Option<Notice> {
    if text.len() > 65536 {
        return None;
    }
    let (frame, key) = device_status::request(msg, device, local, text)?;
    let payload: Value = match &frame["dbs_msg_payload"] {
        Value::String(s) => serde_json::from_str(s).ok()?,
        o @ Value::Object(_) => o.clone(),
        _ => return None,
    };
    let start = match payload["api"].as_str()? {
        START => true,
        ADD => false,
        _ => return None,
    };
    let body = &payload["body"];
    let list = body["fileList"].as_array()?;
    let different = |row: &Value| {
        ["deviceId", "device_id"].iter().any(|k| {
            row.get(*k)
                .is_some_and(|v| !v.as_str().is_some_and(|s| s.eq_ignore_ascii_case(device)))
        })
    };
    if !(1..=16).contains(&list.len()) || different(&payload) || different(body) {
        return None;
    }
    let mut files = Vec::with_capacity(list.len());
    for row in list {
        if different(row) {
            return None;
        }
        // fileUri may be an Android content provider. Never interpret or
        // resolve it on Linux, and never synthesize a path from a display name.
        files.push(File {
            uri: row["filePath"].as_str()?.into(),
            name: row["fileName"].as_str()?.into(),
            size: row["fileSize"].as_u64()?,
        });
    }
    Some(Notice {
        serial: msg.seq,
        key,
        start,
        files: drag_files::checked(files)?,
    })
}

struct Gesture {
    owner: Window,
    began: Instant,
    released: Option<Instant>,
    outside: bool,
    files: Option<Vec<File>>,
    started: bool,
    review: Option<Review>,
}

struct Review {
    token: String,
    guard: watch::Receiver<Option<Connection>>,
    expires: u64,
    deadline: Instant,
    published: bool,
    approved: bool,
}

impl Gesture {
    fn stale(&self) -> bool {
        if let Some(r) = self.review.as_ref() {
            return Instant::now() >= r.deadline
                || expand_control::sequence() >= r.expires
                || r.guard.has_changed().is_err();
        }
        self.began.elapsed() >= DRAG || self.released.is_some_and(|t| t.elapsed() >= GRACE)
    }

    fn review_if_ready(&mut self, guard: impl FnOnce() -> watch::Receiver<Option<Connection>>) {
        if !self.stale()
            && self.outside
            && self.released.is_some()
            && self.started
            && self.review.is_none()
        {
            self.review = Some(Review {
                token: hex::encode(rand::random::<[u8; 16]>()),
                guard: guard(),
                expires: expand_control::sequence() + REVIEW.as_millis() as u64,
                deadline: Instant::now() + REVIEW,
                published: false,
                approved: false,
            });
        }
    }

    fn publish(&mut self, id: &str, peers: &Peers) {
        let Some(r) = self.review.as_mut() else {
            return;
        };
        if r.published || r.guard.borrow().is_none() {
            return;
        }
        let row = json!({"token":r.token, "device":id, "selection":self.owner.selection,
            "instance":self.owner.instance,"expires":r.expires,"approved":r.approved,"files":self.files});
        peers.desktop_snapshot(id, self.owner.selection, SNAPSHOT, &row);
        r.published = true;
    }
}

#[derive(Default)]
pub struct Inbox {
    gesture: Option<Gesture>,
    seen: VecDeque<(u64, String)>,
}

impl Inbox {
    pub fn active(&self) -> bool {
        self.gesture.is_some()
    }

    pub fn clear(&mut self, id: &str, peers: &Peers) {
        if let Some(g) = self.gesture.take() {
            if g.review.is_some() {
                peers.desktop_snapshot(id, g.owner.selection, SNAPSHOT, &json!({}));
            }
        }
    }

    pub fn press(&mut self, id: &str, peers: &Peers, owner: Option<Window>) {
        self.clear(id, peers);
        self.gesture = owner.map(|owner| Gesture {
            owner,
            began: Instant::now(),
            released: None,
            outside: false,
            files: None,
            started: false,
            review: None,
        });
    }

    // The up and boundary messages traverse independent local sockets.
    // Either may arrive first. A wheel event has no boundary message.
    pub fn release(&mut self, left_window: bool) {
        let Some(g) = self.gesture.as_mut() else {
            return;
        };
        if g.stale() || g.review.is_some() {
            return;
        }
        if g.began.elapsed() < Duration::from_millis(150) {
            // A short click is over. Its queued file notice must not be
            // combined with delayed events from another drag.
            self.gesture = None;
            return;
        }
        if left_window {
            g.outside = true;
        } else if g.released.is_none() {
            g.released = Some(Instant::now());
        }
        g.review_if_ready(desktop_watch::desktop);
    }

    pub fn receive(&mut self, msg: &DataBusMsg, id: &str, text: &str, peers: &Peers) {
        if let Some(n) = parse(msg, id, paths::device_id_bytes(), text) {
            self.apply(n, id, peers, desktop_watch::desktop);
        }
    }

    fn apply(
        &mut self,
        n: Notice,
        id: &str,
        peers: &Peers,
        guard: impl FnOnce() -> watch::Receiver<Option<Connection>>,
    ) {
        if self
            .seen
            .iter()
            .any(|(s, k)| *s == n.serial || (!n.key.is_empty() && *k == n.key))
        {
            return;
        }
        if self.seen.len() == 128 {
            self.seen.pop_front();
        }
        self.seen.push_back((n.serial, n.key));
        let Some(g) = self.gesture.as_mut() else {
            return;
        };
        if g.stale() || peers.selected(id) != Some(g.owner.selection) {
            return;
        }
        if g.files.as_ref().is_some_and(|old| old != &n.files) {
            self.clear(id, peers);
            return;
        }
        g.files = Some(n.files);
        g.started |= n.start;
        g.review_if_ready(guard);
    }

    pub fn sync(&mut self, id: &str, peers: &Peers, owner: Option<Window>) {
        let Some(g) = self.gesture.as_mut() else {
            return;
        };
        if g.stale()
            || Some(&g.owner) != owner.as_ref()
            || peers.selected(id) != Some(g.owner.selection)
        {
            self.clear(id, peers);
        } else {
            g.publish(id, peers);
        }
    }

    pub async fn answer(&mut self, id: &str, peers: &Peers, arg: &str) {
        let Some(g) = self.gesture.as_mut() else {
            return;
        };
        let Some(r) = g.review.as_ref() else { return };
        let Some((token, choice)) = arg.split_once(' ') else {
            return;
        };
        if r.token != token || !r.published || r.approved {
            return;
        }
        let bus = r.guard.borrow().clone();
        if choice != "accept 0"
            || g.stale()
            || !notifications::unlocked(bus.as_ref()).await
            || g.stale()
            || peers.selected(id) != Some(g.owner.selection)
        {
            self.clear(id, peers);
            return;
        }
        let r = g.review.as_mut().unwrap();
        r.approved = true;
        r.deadline = Instant::now() + CHECK;
        r.expires = expand_control::sequence() + CHECK.as_millis() as u64;
        r.published = false;
        g.publish(id, peers);
    }
}

#[cfg(test)]
#[path = "cast_export_test.rs"]
mod tests;
