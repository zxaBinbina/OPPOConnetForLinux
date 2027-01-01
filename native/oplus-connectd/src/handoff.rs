//! The phone can suggest a handoff, never execute one. Keep credentials and
//! complete URIs out of the local event bus, replay cache and UI snapshot.
use crate::SharedPeers;
use base64::{engine::general_purpose::STANDARD, Engine};
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

#[path = "handoff_desktop.rs"]
mod desktop;
pub use desktop::Inbox;

pub const APP: &str = "Oplus_HeySynergy_ApplicationRelay_00";
const PC: &str = "Oplus_HeySynergy_PCConnect_Relay";
const WIFI: &str = "Oplus_Wifi_NetShare";
pub const SNAPSHOT: &str = "oplus-connectd-handoff.json";
const TTL: Duration = Duration::from_secs(90);

pub fn enabled() -> bool {
    std::fs::read(crate::paths::preferences_path())
        .ok()
        .and_then(|bytes| serde_json::from_slice::<Value>(&bytes).ok())
        .is_some_and(|v| v["AppRelay"] == true)
}

/// Route private topics by their decoded envelope, not by data in another
/// message's body. Even invalid or future formats must stay on this branch.
pub fn envelope(text: &str) -> Option<Value> {
    if !text.contains("Relay") && !text.contains("NetShare") && !text.contains("\\u") {
        return None;
    }
    let root: Value = serde_json::from_str(text).ok()?;
    matches!(
        root["dbs_msg_topic"]["dbs_topic_name"].as_str(),
        Some(APP | PC | WIFI)
    )
    .then_some(root)
}

#[derive(PartialEq)]
enum Offer {
    App { package: String, label: String },
    Web { url: reqwest::Url, package: String },
    Wifi { ssid: String, password: String },
}
enum Event {
    Show(Offer),
    Hide(String),
    Offline,
}

fn printable(s: &str) -> bool {
    !s.trim().is_empty() && !s.chars().any(|c| c.is_control() ||
        matches!(c, '\u{061c}'|'\u{200b}'..='\u{200f}'|'\u{2028}'..='\u{202e}'|'\u{2060}'..='\u{206f}'|'\u{feff}'))
}

fn web_url(s: &str) -> Option<reqwest::Url> {
    if s.len() > 4096 || !printable(s) || s.contains('\\') || s.chars().any(char::is_whitespace) {
        return None;
    }
    let (scheme, tail) = s.split_once("://")?;
    let authority = tail.split(['/', '#', '?']).next()?;
    if !matches!(scheme, "http" | "https") || authority.is_empty() || authority.contains(['@', '%'])
    {
        return None;
    }
    let url = reqwest::Url::parse(s).ok()?;
    // A relay is for internet pages, never local desktop or router endpoints.
    let domain = url.domain()?.trim_end_matches('.');
    if !domain.contains('.')
        || ["localhost", "local", "internal", "lan", "home.arpa"]
            .iter()
            .any(|suffix| domain == *suffix || domain.ends_with(&format!(".{suffix}")))
    {
        return None;
    }
    Some(url)
}

fn url_in(data: &str) -> Option<reqwest::Url> {
    if let Some(url) = web_url(data) {
        return Some(url);
    }
    let obj: Value = serde_json::from_str(data).ok()?;
    web_url(obj.get("url")?.as_str()?)
}

// RelayManagerUtil / RelayPayloadCodec: two-byte app id, payload type,
// four reserved bytes, UTF-8 Gson AbilityProfile[], then Android Base64.DEFAULT.
fn relay(encoded: &str, tag: u64) -> Option<Event> {
    let encoded: String = encoded
        .chars()
        .filter(|c| !matches!(c, '\n' | '\r'))
        .collect();
    let bytes = STANDARD.decode(encoded).ok()?;
    let header = bytes.get(..7)?;
    if header[3..] != [0; 4] {
        return None;
    }
    let app = u16::from_be_bytes([header[0], header[1]]);
    let data: Value = serde_json::from_slice(&bytes[7..]).ok()?;
    let profiles = data.as_array().filter(|a| a.len() <= 64)?;
    let mut fields = HashMap::new();
    for p in profiles {
        let key = p["key"].as_str()?;
        let value = p["value"].as_str()?;
        if key == "Relay_Base_Key_AppId" {
            if value.parse::<i32>().ok()? != if app == u16::MAX { -1 } else { app as i32 } {
                return None;
            }
        } else if fields.insert(key, value).is_some() {
            return None;
        }
    }
    let field = |key| fields.get(key).copied();
    if field("Relay_Base_Key_Payload_Type")?.parse::<u8>().ok()? != header[2] {
        return None;
    }
    let pkg = field("Relay_Base_Key_Pkg_Name")?;
    if !crate::cast_apps::package(pkg) {
        return None;
    }
    match field("Relay_Extend_Key_Icon_Status") {
        Some("hide") if header[2] == 2 && tag == 0 => return Some(Event::Hide(pkg.into())),
        Some("show") if header[2] == 2 && tag == 0 => {
            let label = field("Relay_Base_Key_APP_Name")
                .filter(|s| s.len() <= 128 && printable(s))
                .unwrap_or(pkg);
            return Some(Event::Show(Offer::App {
                package: pkg.into(),
                label: label.into(),
            }));
        }
        Some(_) => return None,
        None => {}
    }
    let url = field("Relay_Extend_Key_Extra_Data")
        .and_then(url_in)
        .or_else(|| field("url").and_then(web_url))?;
    Some(Event::Show(Offer::Web {
        url,
        package: pkg.into(),
    }))
}

fn string<'a>(obj: &'a Value, names: &[&str]) -> Option<&'a str> {
    let s = names.iter().find_map(|k| obj.get(k))?.as_str()?;
    Some(
        s.strip_prefix('"')
            .and_then(|v| v.strip_suffix('"'))
            .unwrap_or(s),
    )
}

fn wifi(payload: &Value) -> Option<Event> {
    let obj;
    let data = if let Some(raw) = payload.as_str() {
        obj = serde_json::from_str::<Value>(raw).ok()?;
        &obj
    } else {
        payload
    };
    let item = if let Some(arr) = data.as_array() {
        let mut active = arr.iter().filter(|i| i["connect_state"] == 1);
        let Some(first) = active.next() else {
            return arr
                .iter()
                .all(|i| i["connect_state"] == 0)
                .then_some(Event::Offline);
        };
        if active.next().is_some() {
            return None;
        }
        first
    } else {
        data
    };
    if item["connect_state"] == 0 {
        return Some(Event::Offline);
    }
    if item.get("connect_state").is_some_and(|v| v != 1) {
        return None;
    }
    let ssid = string(item, &["SSID", "ssid", "wifiSsid"])?;
    let password = string(item, &["password", "wifiPwd", "presharedKey"])?;
    if ssid.len() > 32
        || !printable(ssid)
        || ssid.trim() != ssid
        || !(8..=63).contains(&password.len())
        || password.chars().any(char::is_control)
    {
        return None;
    }
    Some(Event::Show(Offer::Wifi {
        ssid: ssid.into(),
        password: password.into(),
    }))
}

fn parse(root: &Value, device: &str) -> Option<Event> {
    if root["dbs_msg_type"] != "msg_normal_topic_data"
        || root
            .get("dbs_msg_from_device")
            .is_some_and(|v| !v.as_str().is_some_and(|s| s.eq_ignore_ascii_case(device)))
    {
        return None;
    }
    let topic = &root["dbs_msg_topic"];
    let tag = match topic.get("dbs_topic_tag") {
        None => 0,
        Some(v) => v.as_u64()?,
    };
    let payload = &root["dbs_msg_payload"];
    match topic["dbs_topic_name"].as_str()? {
        WIFI if tag == 0 => wifi(payload),
        APP | PC if tag == 0 => relay(payload.as_str()?, tag),
        APP if tag == 1 => relay(payload.as_str()?, tag),
        _ => None,
    }
}

impl Offer {
    fn category(&self) -> &'static str {
        match self {
            Self::Wifi { .. } => "wifi",
            Self::Web { .. } => "web",
            Self::App { .. } => "app",
        }
    }
    fn title(&self) -> String {
        match self {
            Self::Wifi { ssid, .. } => ssid.clone(),
            Self::App { label, .. } => label.clone(),
            Self::Web { url, .. } => url.origin().ascii_serialization(),
        }
    }
    fn package(&self) -> &str {
        match self {
            Self::App { package, .. } | Self::Web { package, .. } => package,
            Self::Wifi { .. } => "",
        }
    }
}

struct Row {
    token: String,
    offer: Offer,
    received: Instant,
}

#[derive(Default)]
struct Queue(Vec<Row>);

impl Queue {
    fn accept(&mut self, event: Event, received: Instant) {
        match event {
            Event::Offline => self.0.retain(|r| r.offer.category() != "wifi"),
            Event::Hide(pkg) => self.0.retain(|r| r.offer.package() != pkg),
            Event::Show(offer) => {
                self.0.retain(|r| r.offer.category() != offer.category());
                if received.elapsed() < TTL {
                    self.0.insert(
                        0,
                        Row {
                            token: hex::encode(rand::random::<[u8; 16]>()),
                            offer,
                            received,
                        },
                    );
                }
            }
        }
    }

    fn prune(&mut self, allowed: bool) {
        self.0.retain(|r| allowed && r.received.elapsed() < TTL);
    }

    fn take(&mut self, arg: &str) -> Option<Row> {
        let (token, op) = arg.split_once(' ')?;
        let i = self.0.iter().position(|r| {
            r.token == token
                && r.received.elapsed() < TTL
                && (op == "dismiss"
                    || matches!(
                        (&r.offer, op),
                        (Offer::Web { .. }, "open") | (Offer::Wifi { .. }, "join")
                    ))
        })?;
        let row = self.0.remove(i);
        (op != "dismiss").then_some(row)
    }

    fn snapshot(&self, selection: u64) -> Value {
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default();
        Value::Array(self.0.iter().map(|r| json!({
            "selection":selection, "id":r.token, "kind":r.offer.category(), "title":r.offer.title(),
            "package":r.offer.package(), "until":(now + TTL.saturating_sub(r.received.elapsed())).as_secs()
        })).collect())
    }
}

#[cfg(test)]
#[path = "handoff_tests.rs"]
mod tests;
