//! ColorOS notification messages. The desktop adapter never logs phone content.
use serde_json::Value;

#[path = "notification_center.rs"]
mod center;
#[path = "notification_desktop.rs"]
mod desktop;
pub use desktop::NotificationManager;
pub(crate) use desktop::unlocked;

pub const TOPIC_NOTIF_SUB: &str = "Oplus_HeySynergy_PcConnect_SyncNotification_Subscriber";
pub const TOPIC_MAC: &str = "Oplus_MacConnect";

/// Outbound DataBus message to send back to the phone in response to a Linux notification action.
pub struct OutboundNotifMsg {
    pub topic: &'static str,
    pub key: &'static str,
    pub value: Value,
    pub selection: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct NotifAction {
    pub action_id: i64,
    pub label: String,
    pub notification_key: String,
    pub smart_reply: bool,
}

#[derive(Debug, Clone)]
pub struct CommonNotification {
    pub key: String,
    pub pkg_name: String,
    pub app_label: String,
    pub title: String,
    pub body: String,
    pub icon_b64: Option<String>,
    pub big_picture_b64: Option<String>,
    pub actions: Vec<NotifAction>,
    pub importance_level: i32,
    pub is_banner_show: bool,
    pub pinned: bool,
    pub when_time: i64,
}

#[derive(Debug, Clone)]
pub struct VerificationCodeNotif {
    pub code: String,
    pub sms_content: String,
    pub raw_obj: serde_json::Value,
}

#[derive(Debug, Clone)]
pub struct InCallNotif {
    pub id: String,
    pub number: String,
    pub name: String,
    pub call_state: i32, // 4 = ringing, 3 = answered, 10 = ended
    pub multi_line: bool,
    pub templates: Vec<String>,
}

#[derive(Debug, Clone)]
pub enum NotificationEvent {
    Add(CommonNotification),
    Delete { key: String },
    VerificationCode(VerificationCodeNotif),
    DeleteVerificationCode { code: String },
    InCall(InCallNotif),
}

fn reply_templates(value: &Value) -> Vec<String> {
    let parsed;
    let list = if let Some(text) = value.as_str() {
        if text.len() > 8192 {
            return vec![];
        }
        parsed = serde_json::from_str::<Value>(text).unwrap_or_default();
        &parsed
    } else {
        value
    };
    let mut results = vec![];
    for item in list.as_array().into_iter().flatten().take(12) {
        if let Some(text) = item.as_str().filter(|v| {
            !v.trim().is_empty() && v.chars().count() <= 160 && !v.chars().any(char::is_control)
        }) {
            if !results.iter().any(|s| s == text) {
                results.push(text.to_owned());
            }
        }
    }
    results
}

/// Do not mirror phone communications onto the generic local event socket or replay cache.
pub fn private_topic(payload: &str) -> bool {
    [
        "HeySynergy_Notification_",
        "VerificationCode",
        "incallui_info",
        "incallui_reply",
        "clipboard_data",
        "MaterialFlow",
        "Oplus_HeySynergy_PCConnect_Relay",
        "Oplus_HeySynergy_ApplicationRelay_00",
        "Oplus_Wifi_NetShare",
    ]
    .iter()
    .any(|key| payload.contains(key))
}

/// Parse a `DbsMessage` JSON string into a `NotificationEvent` (matching macOS `notification_sync`).
pub fn parse_notification_event(dbs_json: &str) -> Option<NotificationEvent> {
    if dbs_json.len() > 4 * 1024 * 1024 {
        return None;
    }
    let root: serde_json::Value = serde_json::from_str(dbs_json).ok()?;
    if root.get("dbs_msg_type").and_then(|v| v.as_str()) != Some("msg_normal_topic_data") {
        return None;
    }
    let payload_val = root.get("dbs_msg_payload")?;
    let inner: serde_json::Value = match payload_val {
        serde_json::Value::String(s) => serde_json::from_str(s).ok()?,
        obj => obj.clone(),
    };
    let msg_key = inner.get("key").and_then(|v| v.as_str())?;
    if let Some(topic) = root
        .pointer("/dbs_msg_topic/dbs_topic_name")
        .and_then(Value::as_str)
    {
        match msg_key {
            "VerificationCode" | "DeleteVerificationCode"
                if matches!(topic, TOPIC_MAC | "Oplus_PcConnect") => {}
            "incallui_info" if topic == TOPIC_MAC => {}
            _ if msg_key.starts_with("HeySynergy_Notification_")
                && (topic == "Oplus_HeySynergy_PcConnect_SyncNotification_Publisher"
                    || topic == "Oplus_HeySynergy_PcConnect_SyncNotification"
                    || topic == TOPIC_NOTIF_SUB) => {}
            _ => return None,
        }
    }
    let val_field = inner.get("value")?;

    match msg_key {
        "HeySynergy_Notification_Add" => {
            let val_obj: serde_json::Value = match val_field {
                serde_json::Value::String(s) => serde_json::from_str(s).ok()?,
                obj => obj.clone(),
            };

            // macOS ignore rules (`const O = [...]`):
            if val_obj
                .get("isVerification")
                .and_then(|v| v.as_bool())
                .unwrap_or(false)
            {
                return None;
            }
            if val_obj
                .get("onGoing")
                .and_then(|v| v.as_bool())
                .unwrap_or(false)
            {
                return None;
            }
            let pkg_name = val_obj
                .get("pkgName")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            if pkg_name == "android" {
                return None;
            }
            if val_obj
                .get("isCustomContent")
                .and_then(|v| v.as_bool())
                .unwrap_or(false)
            {
                return None;
            }

            let contracted_content = val_obj
                .pointer("/contractedChild/contractedContent")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .trim()
                .to_string();
            let big_text = val_obj
                .pointer("/expandedChild/bigTextStyleState/bitText")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .trim()
                .to_string();
            let inbox_lines: Vec<String> = val_obj
                .pointer("/expandedChild/inboxStyleState/inboxLines")
                .and_then(|v| v.as_array())
                .map(|arr| {
                    arr.iter()
                        .filter_map(|x| x.as_str())
                        .filter(|s| !s.trim().is_empty())
                        .map(|s| s.to_string())
                        .collect()
                })
                .unwrap_or_default();

            let body = if !big_text.is_empty() {
                big_text
            } else if !inbox_lines.is_empty() {
                inbox_lines.join("\n")
            } else {
                contracted_content
            };

            if body.is_empty() {
                return None;
            }

            let app_label = val_obj
                .pointer("/headerView/label")
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
                .unwrap_or(if pkg_name.is_empty() {
                    "Phone"
                } else {
                    &pkg_name
                })
                .to_string();

            let title = val_obj
                .pointer("/contractedChild/contractedTitle")
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
                .or_else(|| {
                    val_obj
                        .pointer("/expandedChild/bigTextStyleState/expandedTitle")
                        .and_then(|v| v.as_str())
                        .filter(|s| !s.is_empty())
                })
                .unwrap_or("")
                .to_string();

            let key = val_obj
                .get("key")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            if key.is_empty() || key.len() > 2048 || key.chars().any(char::is_control) {
                return None;
            }

            let large_icon = val_obj
                .pointer("/contractedChild/largeIconByteStr")
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
                .map(|s| s.to_string());
            let small_icon = val_obj
                .pointer("/headerView/smallIconByteStr")
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
                .map(|s| s.to_string());
            let icon_b64 = large_icon.or(small_icon);

            let big_picture_b64 = val_obj
                .pointer("/expandedChild/bigPictureStyleState/bigPictureByteStr")
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
                .map(|s| s.to_string());

            let actions: Vec<NotifAction> = val_obj
                .pointer("/expandedChild/icdfActions")
                .and_then(|v| v.as_array())
                .map(|arr| {
                    arr.iter()
                        .filter_map(|a| {
                            let label = a.get("label")?.as_str()?.to_string();
                            let action_id = a.get("actionId")?.as_i64()?;
                            let notification_key = a
                                .get("notificationKey")
                                .and_then(|v| v.as_str())
                                .unwrap_or(&key)
                                .to_string();
                            let smart_reply = a
                                .get("smartReply")
                                .and_then(|v| v.as_bool())
                                .unwrap_or(false);
                            if notification_key != key
                                || action_id < 0
                                || label.chars().any(char::is_control)
                                || label.chars().count() > 80
                                || (!smart_reply && label.trim().is_empty())
                            {
                                return None;
                            }
                            Some(NotifAction {
                                action_id,
                                label,
                                notification_key,
                                smart_reply,
                            })
                        })
                        .take(8)
                        .collect()
                })
                .unwrap_or_default();

            let importance_level = val_obj
                .get("importanceLevel")
                .and_then(|v| v.as_i64())
                .unwrap_or(3) as i32;
            let is_banner_show = val_obj
                .get("isBannerShow")
                .and_then(|v| v.as_bool())
                .unwrap_or(false);
            let pinned = val_obj
                .get("pinned")
                .and_then(|v| v.as_bool())
                .unwrap_or(true);
            let when_time = val_obj
                .pointer("/headerView/whenTime")
                .and_then(|v| v.as_i64())
                .unwrap_or(0);

            Some(NotificationEvent::Add(CommonNotification {
                key,
                pkg_name,
                app_label,
                title,
                body,
                icon_b64,
                big_picture_b64,
                actions,
                importance_level,
                is_banner_show,
                pinned,
                when_time,
            }))
        }
        "HeySynergy_Notification_Delete" => {
            let key = match val_field {
                serde_json::Value::String(s) => {
                    if let Ok(obj) = serde_json::from_str::<serde_json::Value>(s) {
                        obj.get("key")
                            .and_then(|v| v.as_str())
                            .unwrap_or(s)
                            .to_string()
                    } else {
                        s.clone()
                    }
                }
                obj => obj.get("key").and_then(|v| v.as_str())?.to_string(),
            };
            if key.is_empty() {
                None
            } else {
                Some(NotificationEvent::Delete { key })
            }
        }
        "VerificationCode" => {
            let val_obj: serde_json::Value = match val_field {
                serde_json::Value::String(s) => serde_json::from_str(s).ok()?,
                obj => obj.clone(),
            };
            let code = val_obj
                .get("verification_code")
                .or_else(|| val_obj.get("verificationCode"))
                .or_else(|| val_obj.get("code"))
                .and_then(|v| v.as_str())?
                .to_string();
            if code.is_empty()
                || code.len() > 32
                || !code.bytes().all(|c| c.is_ascii_alphanumeric())
            {
                return None;
            }
            let sms_content = val_obj
                .get("sms_content")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            Some(NotificationEvent::VerificationCode(VerificationCodeNotif {
                code,
                sms_content,
                raw_obj: val_obj,
            }))
        }
        "DeleteVerificationCode" => {
            let val_obj: serde_json::Value = match val_field {
                serde_json::Value::String(s) => {
                    serde_json::from_str(s).unwrap_or_else(|_| serde_json::Value::String(s.clone()))
                }
                obj => obj.clone(),
            };
            let code = val_obj
                .get("verification_code")
                .or_else(|| val_obj.get("verificationCode"))
                .or_else(|| val_obj.get("code"))
                .and_then(|v| v.as_str())
                .or_else(|| val_obj.as_str())?
                .to_string();
            Some(NotificationEvent::DeleteVerificationCode { code })
        }
        "incallui_info" => {
            let val_obj: serde_json::Value = match val_field {
                serde_json::Value::String(s) => serde_json::from_str(s).ok()?,
                obj => obj.clone(),
            };
            let id = match val_obj.get("id")? {
                Value::String(s) => s.clone(),
                Value::Number(n) if n.is_u64() => n.to_string(),
                _ => return None,
            };
            if id.is_empty() || id.len() > 256 || id.chars().any(char::is_control) {
                return None;
            }
            let number = val_obj
                .get("number")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            let name = val_obj
                .get("callerDisplayName")
                .filter(|v| v.as_str().is_some_and(|s| !s.is_empty()))
                .or_else(|| val_obj.get("name"))
                .or_else(|| val_obj.get("contactName"))
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            let call_state = i32::try_from(val_obj.get("callState")?.as_i64()?).ok()?;
            Some(NotificationEvent::InCall(InCallNotif {
                id,
                number,
                name,
                call_state,
                multi_line: val_obj
                    .get("have_active_call")
                    .is_some_and(|v| v.as_bool() != Some(false)),
                templates: reply_templates(&val_obj["sms_reply_list"]),
            }))
        }
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn wrap_dbs(key: &str, value: serde_json::Value) -> String {
        let inner = serde_json::json!({
            "key": key,
            "value": value,
        })
        .to_string();
        serde_json::json!({
            "dbs_msg_type": "msg_normal_topic_data",
            "dbs_msg_payload": inner,
        })
        .to_string()
    }

    #[test]
    fn parses_live_coloros17_notification_with_actions() {
        let notif_val = serde_json::json!({
            "contractedChild": {
                "contractedContent": "Release: VDBackup v1.26",
                "contractedTitle": "Yuri Archives",
                "largeIconByteStr": "",
                "progress": { "indeterminate": false, "max": 0, "value": 0 }
            },
            "expandedChild": {
                "bigTextStyleState": { "bitText": "" },
                "icdfActions": [{
                    "actionId": 0,
                    "iconByteStr": "",
                    "label": "Mark as read",
                    "notificationKey": "0|com.radolyn.ayugram|1644709906|null|10539",
                    "smartReply": false
                }],
                "inboxStyleState": { "inboxLines": [] }
            },
            "headerView": {
                "label": "AyuGram",
                "smallIconByteStr": "iVBORw0KGgo=",
                "whenTime": 1797211681117i64
            },
            "importanceLevel": 4,
            "isBannerShow": true,
            "isCustomContent": false,
            "isVerification": false,
            "key": "0|com.radolyn.ayugram|1644709906|null|10539",
            "onGoing": false,
            "pinned": true,
            "pkgName": "com.radolyn.ayugram"
        })
        .to_string();

        let dbs = wrap_dbs(
            "HeySynergy_Notification_Add",
            serde_json::Value::String(notif_val),
        );
        let ev = parse_notification_event(&dbs).expect("should parse");
        match ev {
            NotificationEvent::Add(n) => {
                assert_eq!(n.app_label, "AyuGram");
                assert_eq!(n.title, "Yuri Archives");
                assert_eq!(n.body, "Release: VDBackup v1.26");
                assert_eq!(n.actions.len(), 1);
                assert_eq!(n.actions[0].label, "Mark as read");
                assert_eq!(n.actions[0].action_id, 0);
            }
            _ => panic!("expected Add"),
        }
    }

    #[test]
    fn filters_android_system_and_ongoing_like_macos() {
        let sys_val = serde_json::json!({
            "contractedChild": { "contractedContent": "Tap to open", "contractedTitle": "Vector loaded" },
            "headerView": { "label": "Android System" },
            "pkgName": "android",
            "onGoing": false,
            "isCustomContent": false,
            "isVerification": false
        })
        .to_string();
        assert!(parse_notification_event(&wrap_dbs(
            "HeySynergy_Notification_Add",
            serde_json::Value::String(sys_val)
        ))
        .is_none());

        let ongoing_val = serde_json::json!({
            "contractedChild": { "contractedContent": "Playing music", "contractedTitle": "Spotify" },
            "headerView": { "label": "Spotify" },
            "pkgName": "com.spotify.music",
            "onGoing": true
        })
        .to_string();
        assert!(parse_notification_event(&wrap_dbs(
            "HeySynergy_Notification_Add",
            serde_json::Value::String(ongoing_val)
        ))
        .is_none());
    }

    #[test]
    fn parses_delete_and_otp_events() {
        let del = wrap_dbs(
            "HeySynergy_Notification_Delete",
            serde_json::Value::String("0|com.radolyn.ayugram|1644709906|null|10539".to_string()),
        );
        match parse_notification_event(&del) {
            Some(NotificationEvent::Delete { key }) => {
                assert_eq!(key, "0|com.radolyn.ayugram|1644709906|null|10539");
            }
            other => panic!("unexpected {other:?}"),
        }

        let otp = wrap_dbs(
            "VerificationCode",
            serde_json::json!({
                "verification_code": "849201",
                "sms_content": "Your login code is 849201"
            }),
        );
        match parse_notification_event(&otp) {
            Some(NotificationEvent::VerificationCode(v)) => {
                assert_eq!(v.code, "849201");
                assert_eq!(v.sms_content, "Your login code is 849201");
            }
            other => panic!("unexpected {other:?}"),
        }
    }
}
