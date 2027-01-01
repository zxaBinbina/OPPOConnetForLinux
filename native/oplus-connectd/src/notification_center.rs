//! Session-local notification ledger. Only the ledger knows the original phone
//! identifiers, verification codes and targets of a reply.
use super::{
    InCallNotif, NotificationEvent as Event, OutboundNotifMsg, TOPIC_MAC, TOPIC_NOTIF_SUB,
};
use serde_json::{json, Value};
use std::time::{Duration, Instant};

pub(super) const LIMIT: usize = 96;
pub(super) const RING: Duration = Duration::from_secs(30);
pub(super) const CODE: Duration = Duration::from_secs(90);

#[derive(Clone, PartialEq, Eq)]
pub(super) enum Key {
    Common(String),
    Code(String),
    Call(String),
}

pub(super) fn key(event: &Event) -> Key {
    match event {
        Event::Add(v) => Key::Common(v.key.clone()),
        Event::Delete { key } => Key::Common(key.clone()),
        Event::VerificationCode(v) => Key::Code(v.code.clone()),
        Event::DeleteVerificationCode { code } => Key::Code(code.clone()),
        Event::InCall(v) => Key::Call(v.id.clone()),
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) struct Policy {
    pub enabled: bool,
    pub hidden: bool,
    pub unlocked: bool,
}

impl Policy {
    pub fn read(game: bool, unlocked: bool) -> Self {
        let settings = match std::fs::read(crate::paths::preferences_path()) {
            Ok(raw) => serde_json::from_slice::<Value>(&raw).ok(),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Some(Value::Null),
            Err(_) => None,
        };
        match settings {
            Some(v) => Self::from_settings(&v, game, unlocked),
            None => Self {
                enabled: false,
                hidden: true,
                unlocked,
            },
        }
    }

    fn from_settings(v: &Value, game: bool, unlocked: bool) -> Self {
        let map = &v["castScreenSettingMap"];
        let cfg = map
            .get("linux")
            .or_else(|| map.as_object()?.values().next())
            .unwrap_or(&Value::Null);
        let enabled = cfg["peerNoticeOn"]
            .as_bool()
            .unwrap_or_else(|| cfg["notificationSyncAbility"].as_i64() != Some(0));
        let hidden = cfg["isHideNotifications"]
            .as_bool()
            .or_else(|| v["castScreenSettings"]["isHideNotifications"].as_bool())
            .unwrap_or(false);
        Self {
            enabled: enabled && !game,
            hidden: hidden || !unlocked,
            unlocked,
        }
    }
}

pub(super) struct Row {
    pub id: u32,
    pub token: String,
    pub desktop: Option<u32>,
    pub event: Event,
    pub received: Instant,
    pub acted: bool,
    pub assets: Vec<std::path::PathBuf>,
}

pub(super) fn short(text: &str, size: usize) -> String {
    text.chars()
        .filter(|c| matches!(c, '\n' | '\t') || !c.is_control())
        .take(size)
        .collect()
}

fn recipient(call: &InCallNotif) -> bool {
    // The Android receiver acts on the current line, not by looking up the
    // supplied ID. Do not offer an operation on call waiting or a hidden number.
    !call.multi_line
        && !call.number.trim().is_empty()
        && call.number.len() <= 72
        && call
            .number
            .chars()
            .all(|c| c.is_ascii_digit() || "+-() ".contains(c))
        && call.number.bytes().any(|b| b.is_ascii_digit())
}

impl Row {
    pub fn new(id: u32, event: Event) -> Self {
        Self {
            id,
            token: hex::encode(rand::random::<[u8; 16]>()),
            desktop: None,
            event,
            received: Instant::now(),
            acted: false,
            assets: Vec::new(),
        }
    }

    pub fn expired(&self) -> bool {
        self.received.elapsed()
            >= match &self.event {
                Event::VerificationCode(_) => CODE,
                Event::InCall(_) => RING,
                _ => Duration::from_secs(24 * 3600),
            }
    }

    pub fn snapshot(&self, selection: u64, policy: Policy, sole_call: bool) -> Value {
        let mut data = json!({"id":self.id, "token":self.token, "selection":selection,
            "title":"", "body":"", "reply":false, "actions":[], "templates":[],
            "hidden":policy.hidden, "acted":self.acted});
        let enabled = !self.acted && policy.unlocked && !self.expired();
        match &self.event {
            Event::Add(n) => {
                data["kind"] = json!("common");
                data["app"] = json!(short(&n.app_label, 96));
                if !policy.hidden {
                    data["title"] = json!(short(&n.title, 256));
                    data["body"] = json!(short(&n.body, 4096));
                    data["reply"] = json!(enabled && n.actions.iter().any(|a| a.smart_reply));
                    if enabled {
                        data["actions"] = Value::Array(
                            n.actions
                                .iter()
                                .filter(|a| !a.smart_reply)
                                .map(|a| json!({"id":a.action_id.to_string(),"label":a.label}))
                                .collect(),
                        );
                        data["open"] = json!(true);
                    }
                }
            }
            Event::VerificationCode(_) => {
                // No SMS body, verification code or identifier derived from it on disk.
                data["kind"] = json!("code");
                data["app"] = json!("手机验证码");
                data["copy"] = json!(enabled && !policy.hidden);
                if !policy.hidden {
                    data["body"] = json!("可复制到本机剪贴板");
                }
            }
            Event::InCall(call) => {
                data["kind"] = json!("call");
                data["app"] = json!("手机来电");
                if !policy.hidden {
                    data["title"] = json!(short(&format!("{} {}", call.name, call.number), 160));
                    data["body"] = json!("请在手机上接听来电");
                    if enabled && sole_call && !call.multi_line {
                        data["decline"] = json!(true);
                        if recipient(call) {
                            data["templates"] = json!(call.templates);
                        }
                    }
                }
            }
            _ => return Value::Null,
        }
        data
    }

    pub fn action(
        &self,
        selection: u64,
        policy: Policy,
        sole_call: bool,
        op: &str,
        value: &str,
    ) -> Option<Effect> {
        if !policy.enabled || !policy.unlocked || self.expired() {
            return None;
        }
        if op == "close" {
            return Some(Effect::Close);
        }
        if self.acted || policy.hidden && op != "dismiss" {
            return None;
        }
        let emit = |topic, key, value| {
            Some(Effect::Send(OutboundNotifMsg {
                selection,
                topic,
                key,
                value,
            }))
        };
        match &self.event {
            Event::Add(n) => {
                let (key, data) = match op {
                    "dismiss" => ("HeySynergy_Notification_Consumer_Delete", json!(n.key)),
                    "open" => ("HeySynergy_Notification_Clicked", json!(n.key)),
                    "button" => {
                        let button = n
                            .actions
                            .iter()
                            .find(|a| !a.smart_reply && a.action_id.to_string() == value)?;
                        (
                            "HeySynergy_Notification_Action_Clicked",
                            json!(
                                json!({"notificationKey":n.key, "actionId":button.action_id})
                                    .to_string()
                            ),
                        )
                    }
                    "reply"
                        if n.actions.iter().any(|a| a.smart_reply)
                            && !value.trim().is_empty()
                            && value.chars().count() <= 1000
                            && !value.chars().any(char::is_control) =>
                    {
                        (
                            "HeySynergy_Notification_Reply_Message",
                            json!(
                                json!({"notificationKey":n.key, "replyContent":value.trim()})
                                    .to_string()
                            ),
                        )
                    }
                    _ => return None,
                };
                emit(TOPIC_NOTIF_SUB, key, data)
            }
            Event::VerificationCode(v) if op == "copy" && !policy.hidden => Some(Effect::Copy(
                v.code.clone(),
                OutboundNotifMsg {
                    selection,
                    topic: TOPIC_MAC,
                    key: "PcClickVerificationCode",
                    value: v.raw_obj.clone(),
                },
            )),
            Event::InCall(v) if v.call_state == 4 && !v.multi_line && sole_call => {
                let (action, text) = match op {
                    "decline" => (1, ""),
                    "sms" if recipient(v) => {
                        (2, v.templates.get(value.parse::<usize>().ok()?)?.as_str())
                    }
                    _ => return None,
                };
                emit(
                    TOPIC_MAC,
                    "incallui_reply",
                    json!({"id":v.id,"number":v.number,"actionType":action,"msg":text}),
                )
            }
            _ => None,
        }
    }
}

impl Drop for Row {
    fn drop(&mut self) {
        for p in self.assets.drain(..) {
            let _ = std::fs::remove_file(p);
        }
    }
}

pub(super) enum Effect {
    Close,
    Send(OutboundNotifMsg),
    Copy(String, OutboundNotifMsg),
}

#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Request {
    pub selection: u64,
    pub token: String,
    pub op: String,
    #[serde(default)]
    pub value: String,
}

#[cfg(test)]
#[path = "notification_test.rs"]
mod tests;
