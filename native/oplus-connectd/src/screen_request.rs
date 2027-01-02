//! Phone-initiated screen requests are short-lived invitations. They never
//! become launch commands until the foreground desktop explicitly accepts.
use crate::{
    databus::DataBusMsg, device_status, expand_control, notifications, paths, peers::Peers,
};
use serde_json::{json, Value};
use std::collections::VecDeque;
use std::time::{Duration, Instant};
use tokio::sync::watch;
use zbus::Connection;

pub const SNAPSHOT: &str = "oplus-connectd-screen-request.json";
const TTL: Duration = Duration::from_secs(30);

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Mode {
    Phone,
    Game,
    Keyboard,
    Extend,
    Mirror,
}

impl Mode {
    fn name(self) -> &'static str {
        match self {
            Self::Phone => "phone",
            Self::Game => "game",
            Self::Keyboard => "keyboard",
            Self::Extend => "extend",
            Self::Mirror => "mirror",
        }
    }

    fn synergy(self) -> bool {
        !matches!(self, Self::Phone | Self::Game)
    }

    // The normal command handler still validates the whole launch, device,
    // session and options. Here we also bind the intent to the reviewed mode.
    fn matches(self, command: &str, epoch: u64) -> bool {
        let Some((verb, args)) = command.split_once(' ') else {
            return false;
        };
        let raw = match verb {
            "cast" | "kms" => args,
            "expand" => args.strip_prefix("start ").unwrap_or_default(),
            _ => return false,
        };
        let Ok(body) = serde_json::from_str::<Value>(raw) else {
            return false;
        };
        if body["selection"] != epoch {
            return false;
        }
        match self {
            Self::Phone | Self::Game => {
                verb == "cast"
                    && body["cid"] == 0
                    && body["app"] == ""
                    && body["game"] == (self == Self::Game)
                    && body["adb_both"] != true
            }
            Self::Keyboard => verb == "kms",
            Self::Extend | Self::Mirror => {
                verb == "expand"
                    && body["mode"] == if self == Self::Extend { 1 } else { 2 }
                    && body["primary"] == false
            }
        }
    }
}

fn parse(msg: &DataBusMsg, id: &str, local: [u8; 6], text: &str) -> Option<(Mode, String)> {
    if text.len() > 8192 {
        return None;
    }
    let (frame, key) = device_status::request(msg, id, local, text)?;
    let (event, body) = device_status::topic(id, &frame)?;
    if body.get("screenShareSeize").is_some_and(|v| v != false) {
        return None;
    }
    let mode = match event.as_str() {
        "phone_start_mirror" if body["phoneStartMirror"] == true => {
            match body["phoneCastMode"].as_str()? {
                "0" => Mode::Phone,
                "1" => Mode::Game,
                _ => return None,
            }
        }
        "screen_synergy" => match body["screenShareMode"].as_u64()? {
            0 => Mode::Keyboard,
            1 => Mode::Extend,
            2 => Mode::Mirror,
            _ => return None,
        },
        _ => return None,
    };
    Some((mode, key))
}

use crate::desktop_watch::desktop;
struct Invitation {
    token: String,
    mode: Mode,
    selection: u64,
    since: Instant,
    expires: u64,
    desktop: watch::Receiver<Option<Connection>>,
    visible: bool,
}

impl Invitation {
    fn expired(&self) -> bool {
        self.since.elapsed() >= TTL
            || expand_control::sequence() >= self.expires
            || self.desktop.has_changed().is_err()
    }
}

#[derive(Default)]
pub struct Inbox {
    seen: VecDeque<(u64, String)>,
    pending: Option<Invitation>,
    cancel: Option<u64>,
}

impl Inbox {
    pub fn receive(&mut self, msg: &DataBusMsg, id: &str, text: &str, peers: &Peers, busy: bool) {
        let Some((mode, key)) = parse(msg, id, paths::device_id_bytes(), text) else {
            return;
        };
        self.offer(msg.seq, mode, key, peers.selected(id), busy, desktop);
    }

    fn offer(
        &mut self,
        serial: u64,
        mode: Mode,
        key: String,
        selected: Option<u64>,
        busy: bool,
        monitor: impl FnOnce() -> watch::Receiver<Option<Connection>>,
    ) {
        if self
            .seen
            .iter()
            .any(|(seq, prior)| *seq == serial || (!key.is_empty() && prior == &key))
        {
            return;
        }
        if self.seen.len() == 128 {
            self.seen.pop_front();
        }
        self.seen.push_back((serial, key));
        let Some(selection) = selected else { return };
        if busy
            || self
                .pending
                .as_ref()
                .is_some_and(|p| p.selection == selection && !p.expired())
        {
            return;
        }
        self.cancel = None;
        self.pending = Some(Invitation {
            token: hex::encode(rand::random::<[u8; 16]>()),
            selection,
            mode,
            since: Instant::now(),
            expires: expand_control::sequence() + TTL.as_millis() as u64,
            desktop: monitor(),
            visible: false,
        });
    }

    fn clear(&mut self, id: &str, peers: &Peers, cancel: bool) {
        if let Some(p) = self.pending.take() {
            peers.desktop_snapshot(id, p.selection, SNAPSHOT, &json!({}));
            if cancel && p.mode.synergy() {
                self.cancel = Some(p.selection);
            }
        }
    }

    pub fn sync(&mut self, id: &str, peers: &Peers, busy: bool) -> bool {
        let selected = peers.selected(id);
        if let Some(p) = self.pending.as_mut() {
            if Some(p.selection) != selected || p.expired() || busy {
                self.clear(id, peers, !busy);
            } else if !p.visible && p.desktop.borrow().is_some() {
                p.visible = true;
                peers.desktop_snapshot(id, p.selection, SNAPSHOT, &json!({
                    "token":p.token, "selection":p.selection, "mode":p.mode.name(), "device":id, "expires":p.expires
                }));
            }
        }
        self.cancel
            .take()
            .is_some_and(|epoch| !busy && Some(epoch) == selected)
    }

    pub async fn resolve<'a>(
        &mut self,
        arg: &'a str,
        id: &str,
        peers: &Peers,
        busy: bool,
    ) -> Option<&'a str> {
        let (token, command) = arg.split_once(' ')?;
        let p = self.pending.as_ref()?;
        if !p.visible || token != p.token || Some(p.selection) != peers.selected(id) {
            return None;
        }
        if busy || p.expired() || command == "dismiss" {
            self.clear(id, peers, !busy);
            return None;
        }
        if !p.mode.matches(command, p.selection) {
            return None;
        }
        let bus = p.desktop.borrow().clone();
        let allowed = notifications::unlocked(bus.as_ref()).await
            && !p.expired()
            && Some(p.selection) == peers.selected(id);
        self.clear(id, peers, !allowed);
        allowed.then_some(command)
    }
}

pub fn cancel(peer: [u8; 6]) -> DataBusMsg {
    DataBusMsg::build_mac_topic_data(
        paths::device_id_bytes(),
        peer,
        "screen_share_cancel",
        &json!({"mode":2}).to_string(),
        expand_control::sequence(),
    )
}

#[cfg(test)]
#[path = "screen_request_test.rs"]
mod tests;
