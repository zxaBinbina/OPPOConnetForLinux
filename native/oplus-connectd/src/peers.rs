//! Live, authenticated OAF peers. Only the foreground peer owns desktop integration.
//! A background phone keeps its OShare connection and explicitly addressed transfers.
#[path = "peers_sync.rs"]
mod sync;
pub(crate) use sync::{SyncKind, SyncScope};
use crate::paths;
use serde_json::{json, Value};
use std::{
    net::IpAddr,
    path::PathBuf,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex, MutexGuard,
    },
};

#[derive(Default)]
struct State {
    // Foreground first. Keep connection order for deterministic failover.
    devices: Vec<Value>,
    epoch: u64,
    sync_generations: [u64; 4],
    topics: crate::databus_events::Topics,
}

pub struct Peers {
    state: Mutex<State>,
    directory: PathBuf,
    pub any: Arc<AtomicBool>,
    pub usb: crate::usb::Slot,
}

pub struct Connection {
    peers: Arc<Peers>,
    id: String,
}

impl Drop for Connection {
    fn drop(&mut self) {
        let mut state = self.peers.lock();
        let was_selected = state
            .devices
            .first()
            .is_some_and(|p| p["device_id"] == self.id);
        state.devices.retain(|p| p["device_id"] != self.id);
        state.topics.remove(&self.id);
        self.peers.publish(&mut state, was_selected);
    }
}

impl Peers {
    pub fn new(directory: PathBuf) -> Arc<Self> {
        let peers = Arc::new(Self {
            directory,
            state: Mutex::new(State::default()),
            any: Arc::new(AtomicBool::new(false)),
            usb: crate::usb::Slot::default(),
        });
        peers.publish(&mut peers.lock(), true);
        peers
    }

    fn lock(&self) -> MutexGuard<'_, State> {
        self.state
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    fn write(&self, file: &str, value: &Value) {
        if let Err(error) = paths::write_private(&self.directory.join(file), &value.to_string()) {
            tracing::warn!(%file, %error, "Cannot publish device status");
        }
    }

    fn publish(&self, state: &mut State, changed: bool) {
        if changed {
            state.epoch = state.epoch.wrapping_add(1);
            self.write("oplus-connectd-notifs.json", &json!([]));
            self.write("oplus-connectd-new-files.json", &json!([]));
            self.write(crate::handoff::SNAPSHOT, &json!([]));
            self.write(crate::screen_request::SNAPSHOT, &json!({}));
            self.write(crate::cast_export::SNAPSHOT, &json!({}));
            self.write(
                "oplus-connectd-screen.json",
                &json!({"cast_active":false,"expand_active":false}),
            );
            self.write("oplus-connectd-files.json", &json!({}));
            state.topics.select(state.devices.first().and_then(|p|p["device_id"].as_str()), state.epoch);
        }
        let first = state.devices.first();
        self.any.store(first.is_some(), Ordering::SeqCst);
        // Preserve the two single-device snapshots for older UI and shell clients.
        self.write(
            "oplus-connectd-capabilities.json",
            &first.cloned().unwrap_or(json!({"file_ready":false})),
        );
        let mut status = first.cloned().unwrap_or(json!({}));
        status["connected"] = json!(first.is_some());
        status["devices"] = json!(state.devices);
        status["multi_device"] = json!(true);
        status["selection"] = json!(state.epoch);
        self.write("oplus-connectd-state.json", &status);
    }

    #[cfg(test)]
    pub fn register(
        self: &Arc<Self>,
        device_id: &str,
        peer: IpAddr,
        usb: bool,
    ) -> Option<Connection> {
        self.register_mobile(device_id, peer, usb, &crate::store::Mobile::from_pairing(None))
    }

    pub fn register_mobile(
        self: &Arc<Self>,
        device_id: &str,
        peer: IpAddr,
        usb: bool,
        mobile: &crate::store::Mobile,
    ) -> Option<Connection> {
        let id = crate::discovery::normalize_protocol_device_id(device_id)?;
        let mut state = self.lock();
        if state.devices.iter().any(|p| p["device_id"] == id) {
            return None;
        }
        let first = state.devices.is_empty();
        state
            .devices
            .push(json!({"device_id":id, "peer":peer.to_string(),
            "transport":if usb {"usb"} else {"lan"}, "file_ready":false, "management_ready":false,
            "key_mouse_api":1,"kms_drop_api":1,"expand_api":2,"notification_api":2,"handoff_api":1,"cast_drop_api":1,
            "screen_request_api":1,"cast_export_api":1,"sync_request_api":1,"file_watch_api":1,"edit_guard_api":1,
            "paste_guard_api":1,
            "device_type":mobile.kind,"device_name":mobile.name}));
        self.publish(&mut state, first);
        Some(Connection {
            peers: self.clone(),
            id,
        })
    }

    pub fn contains(&self, id: &str) -> bool {
        let id = id.to_ascii_uppercase();
        self.lock().devices.iter().any(|p| p["device_id"] == id)
    }

    pub fn desktop_snapshot(&self, id:&str, selection:u64, file:&'static str, rows:&Value) {
        let state = self.lock();
        if state.epoch == selection && state.devices.first().is_some_and(|p| p["device_id"] == id) {
            self.write(file, rows);
        }
    }

    pub fn selected(&self, id: &str) -> Option<u64> {
        let state = self.lock();
        state
            .devices
            .first()
            .filter(|p| p["device_id"] == id)
            .map(|_| state.epoch)
    }

    pub fn can_request_sync(&self, id: &str, epoch: u64, name: &str) -> bool {
        let state = self.lock();
        state.epoch == epoch && state.devices.first().is_some_and(|p| {
            p["device_id"] == id && (p["device_type"] != 10 || name == "clipboard")
                && !(name == "notifications" && p["phone_switches"]["interactive"] == false)
                && p["phone_switches"][name] == false
        })
    }

    pub fn select(&self, id: &str) -> bool {
        let id = id.to_ascii_uppercase();
        let mut state = self.lock();
        let Some(index) = state.devices.iter().position(|p| p["device_id"] == id) else {
            return false;
        };
        if index != 0 {
            let device = state.devices.remove(index);
            state.devices.insert(0, device);
            self.publish(&mut state, true);
        }
        true
    }

    pub fn subscribe_topics(&self) -> crate::databus_events::Subscription {
        self.lock().topics.subscribe()
    }

    pub fn live_topic(&self, id: &str, kind: u8, text: &str) {
        self.lock().topics.live(id, kind, text);
    }

    pub fn cast_apps(&self, id: &str, update: crate::cast_apps::Update) {
        let mut state = self.lock();
        let Some(index) = state.devices.iter().position(|p| p["device_id"] == id) else { return };
        state.topics.apps(id, &update);
        let entry = &mut state.devices[index];
        let (key, value) = match update {
            crate::cast_apps::Update::Port(port) => ("cast_app_port", json!(port)),
            crate::cast_apps::Update::Recent(names) => ("recent_apps", json!(names)),
        };
        if entry[key] != value {
            entry[key] = value;
            self.publish(&mut state, false);
        }
    }

    pub fn status(&self, id: &str, update: crate::device_status::Update) {
        if update.battery.is_none() && update.switches.is_none() {
            return;
        }
        let mut state = self.lock();
        let Some(index) = state.devices.iter().position(|p| p["device_id"] == id) else {
            return;
        };
        state.topics.status(id, &update);
        let entry = &mut state.devices[index];
        let before = (index == 0 && update.switches.is_some()).then(|| entry["phone_switches"].clone());
        let mut changed = false;
        if let Some((level, charging)) = update.battery {
            let battery = json!({"level":level, "charging":charging});
            if entry["battery"] != battery {
                entry["battery"] = battery;
                changed = true;
            }
        }
        if let Some(mut switches) = update.switches {
            // Android may report a single switch without resending the
            // capabilities from the initial status message.
            if let Some(previous) = entry["phone_switches"].as_object() {
                for (key, value) in previous {
                    if switches.get(key).is_none() {
                        switches[key] = value.clone();
                    }
                }
            }
            if entry["phone_switches"] != switches {
                entry["phone_switches"] = switches;
                changed = true;
            }
        }
        if changed {
            if let Some(previous) = before {
                self.expire_sync(&mut state, &previous);
            }
            self.publish(&mut state, false);
        }
    }

    pub fn cast_unlock(&self, id: &str, mode: Option<crate::cast_unlock::Mode>) {
        let mut state = self.lock();
        if let Some(entry) = state.devices.iter_mut().find(|p| p["device_id"] == id) {
            let value = json!(mode.map(|m| m.wire()));
            if entry["cast_unlock"] != value {
                entry["cast_unlock"] = value;
                self.publish(&mut state, false);
            }
        }
    }

    pub fn management_ready(&self, id: &str) {
        let mut state = self.lock();
        if let Some(entry) = state.devices.iter_mut().find(|p| p["device_id"] == id) {
            entry["management_ready"] = json!(true);
            entry["verified_download_api"] = json!(2);
            entry["upload_api"] = json!(1);
            entry["video_preview_api"] = json!(1);
            self.publish(&mut state, false);
        }
    }

    pub fn files_unavailable(&self, id: &str) {
        let mut state = self.lock();
        let selected = state.devices.first().is_some_and(|p| p["device_id"] == id);
        if let Some(entry) = state.devices.iter_mut().find(|p| p["device_id"] == id) {
            entry["file_ready"] = json!(false);
            entry["management_ready"] = json!(false);
            if let Some(fields) = entry.as_object_mut() {
                for key in [
                    "transfer_api",
                    "album_download_api",
                    "thumbnail_api",
                    "video_preview_api",
                    "verified_download_api",
                    "upload_api",
                    "default_path",
                    "permissions",
                    "version",
                ] {
                    fields.remove(key);
                }
            }
            if selected {
                self.write("oplus-connectd-files.json", &json!({}));
            }
            self.publish(&mut state, false);
        }
    }

    pub fn ready(&self, id: &str, info: &crate::oshare::OShareInitInfo) {
        let mut state = self.lock();
        if let Some(entry) = state.devices.iter_mut().find(|p| p["device_id"] == id) {
            entry["file_ready"] = json!(true);
            if let Some(fields) = entry.as_object_mut() {
                fields.remove("verified_download_api");
                fields.remove("upload_api");
            }
            entry["management_ready"] = json!(true);
            entry["transfer_api"] = json!(1);
            entry["album_download_api"] = json!(1);
            entry["thumbnail_api"] = json!(1);
            entry["video_preview_api"] = json!(1);
            entry["default_path"] = json!(info.default_path);
            entry["permissions"] = json!(info.permissions);
            entry["version"] = json!(info.file_mgr_version);
            self.publish(&mut state, false);
        }
    }

    // Freeze the destination of old CLI commands before broadcasting. A disconnect or
    // selection change between enqueue and dispatch must never redirect user data.
    pub fn scoped(&self, line: &str) -> String {
        match line.split_whitespace().next().unwrap_or_default() {
            "account" | "discovery" | "connect" | "senseless" | "forget" | "peer" | "transfer"
            | "cancel_transfer" | "oshare_raw" | "push_ability" => line.to_owned(),
            _ => {
                let state = self.lock();
                let target = state
                    .devices
                    .first()
                    .and_then(|p| p["device_id"].as_str())
                    .unwrap_or("-");
                format!("peer {target} {line}")
            }
        }
    }

    pub fn command<'a>(&self, id: &str, line: &'a str) -> Option<&'a str> {
        let (verb, arg) = line.split_once(' ').unwrap_or((line, ""));
        match verb {
            "account" | "cancel_transfer" | "push_ability" => Some(line),
            "transfer" | "oshare_raw" => {
                let body: Value = serde_json::from_str(arg).ok()?;
                let target = body[if verb == "transfer" {
                    "device"
                } else {
                    "deviceId"
                }]
                .as_str()?;
                (id.eq_ignore_ascii_case(target)
                    && (verb == "transfer" || self.selected(id).is_some()))
                .then_some(line)
            }
            "peer" => {
                let (target, command) = arg.split_once(' ')?;
                (id.eq_ignore_ascii_case(target)
                    && (matches!(command, "disconnect")
                        || command.starts_with("cancel_transfer ")
                        || self.selected(id).is_some()))
                .then_some(command)
            }
            _ => None,
        }
    }
}

pub fn oshare_event(id: &str, plain: &[u8]) -> Option<String> {
    let mut body: Value = serde_json::from_slice(plain).ok()?;
    // Bootstrap credentials belong only to the authenticated transport.
    if body["api"] == "file.recently.list"
        || (body["api"] == "websocket.request" && body["body"]["method"] == "downloadFile")
        || body["api"] == "init.connected"
        || body["api"] == "video.request"
        || body.get("result").is_some_and(|result| {
            ["clientPriKey", "clientCert", "caCert"]
                .iter()
                .any(|key| result.get(key).is_some())
        })
    {
        return None;
    }
    body.as_object_mut()?.insert("deviceId".into(), json!(id));
    Some(body.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn two_sessions_keep_foreground_and_transfers_isolated() {
        let dir = std::env::temp_dir().join(format!("oppo-peers-{}", rand::random::<u64>()));
        let peers = Peers::new(dir.clone());
        let status = || -> Value {
            serde_json::from_slice(&std::fs::read(dir.join("oplus-connectd-state.json")).unwrap())
                .unwrap()
        };
        let a = "021122334455";
        let b = "02FFEEDDCCBB";
        let first = peers
            .register(a, "172.31.42.31".parse().unwrap(), false)
            .unwrap();
        let second = peers
            .register(b, "127.0.0.1".parse().unwrap(), true)
            .unwrap();
        assert!(peers
            .register(b, "127.0.0.1".parse().unwrap(), false)
            .is_none());
        assert_eq!(status()["transport"], "lan");
        assert!(peers.contains(b) && peers.contains(a));
        peers.cast_unlock(b, Some(crate::cast_unlock::Mode::Auto));
        assert!(status().get("cast_unlock").is_none());
        assert_eq!(status()["devices"][1]["cast_unlock"], "auto");
        peers.cast_unlock(b, None);
        assert!(status()["devices"][1]["cast_unlock"].is_null());
        peers.cast_apps(b, crate::cast_apps::Update::Port(12345));
        assert!(status().get("cast_app_port").is_none());
        assert_eq!(status()["devices"][1]["cast_app_port"], 12345);
        peers.management_ready(b);
        assert_eq!(status()["management_ready"], false);
        assert_eq!(status()["devices"][1]["management_ready"], true);
        assert_eq!(status()["devices"][1]["file_ready"], false);
        assert!(status()["devices"][1].get("transfer_api").is_none());
        assert_eq!(status()["devices"][1]["verified_download_api"], 2);
        assert_eq!(status()["devices"][1]["upload_api"], 1);
        assert!(status().get("upload_api").is_none());
        peers.management_ready(a);
        assert_eq!(status()["verified_download_api"], 2);
        assert_eq!(status()["upload_api"], 1);
        assert_eq!(status()["file_ready"], false);
        peers.files_unavailable(a);
        assert!(status().get("verified_download_api").is_none());
        assert!(status().get("upload_api").is_none());
        peers.ready(
            b,
            &crate::oshare::OShareInitInfo {
                default_path: "/storage/emulated/0".into(),
                file_mgr_version: 123,
                permissions: 1,
                ip: "".into(),
                port: 12,
                ca_cert: "private".into(),
                client_cert: "private".into(),
                client_pri_key: "private".into(),
                app_name: "".into(),
                app_version: "".into(),
            },
        );
        assert_eq!(status()["device_id"], a);
        assert_eq!(status()["file_ready"], false);
        assert_eq!(status()["devices"][1]["file_ready"], true);
        assert!(status()["devices"][1].get("upload_api").is_none());
        assert!(!status().to_string().contains("private"));
        let clip = peers.scoped("reply 1 x");
        assert_eq!(peers.command(a, &clip), Some("reply 1 x"));
        assert_eq!(peers.command(b, &clip), None);
        let transfer = format!("transfer {}", json!({"device":b.to_ascii_lowercase()}));
        assert_eq!(peers.command(b, &transfer), Some(transfer.as_str()));
        assert_eq!(peers.command(a, &transfer), None);
        let settings = peers.scoped("push_ability");
        assert_eq!(peers.command(a, &settings), Some("push_ability"));
        assert_eq!(peers.command(b, &settings), Some("push_ability"));
        let raw = format!("oshare_raw {}", json!({"deviceId":b}));
        assert_eq!(peers.command(b, &raw), None);
        assert!(peers.select(b));
        assert_eq!(peers.command(a, &clip), None);
        assert_eq!(peers.command(b, &clip), None);
        assert_eq!(peers.command(b, &raw), Some(raw.as_str()));
        assert_eq!(status()["device_id"], b);
        assert_eq!(status()["transport"], "usb");
        assert_eq!(status()["file_ready"], true);
        peers.files_unavailable(b);
        assert_eq!(status()["file_ready"], false);
        assert_eq!(status()["management_ready"], false);
        assert!(status().get("default_path").is_none());
        assert!(status().get("transfer_api").is_none());
        assert_eq!(status()["connected"], true);
        drop(second);
        assert_eq!(status()["device_id"], a);
        assert!(peers.any.load(Ordering::SeqCst));
        drop(first);
        assert_eq!(status()["connected"], false);
        assert!(!peers.any.load(Ordering::SeqCst));
        assert_eq!(
            oshare_event(b, br#"{"deviceId":"spoofed"}"#),
            Some(json!({"deviceId":b}).to_string())
        );
        assert!(oshare_event(
            b,
            br#"{"api":"init.connected","result":{"caCert":"private"}}"#
        )
        .is_none());
        assert!(oshare_event(b, br#"{"result":{"clientPriKey":"private"}}"#).is_none());
        std::fs::remove_dir_all(dir).unwrap();
    }
}
