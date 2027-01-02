//! Public per-connection state from the encrypted Android DataBus.
use crate::databus::DataBusMsg;
use serde_json::{json, Value};

#[derive(Default, Debug)]
pub(crate) struct Update {
    pub battery: Option<(u8, bool)>,
    pub switches: Option<Value>,
    pub wire_switches: Option<serde_json::Map<String, Value>>,
    pub screen: Option<bool>,
    pub locked: Option<bool>,
}

fn nested(field: &Value) -> Option<Value> {
    match field {
        Value::Object(_) => Some(field.clone()),
        Value::String(text) => serde_json::from_str(text).ok(),
        _ => None,
    }
}

fn number(field: &Value) -> Option<u64> {
    field.as_u64().or_else(|| {
        let s = field.as_str()?;
        if s.len() > 6 || !s.bytes().all(|c| c.is_ascii_digit()) {
            return None;
        }
        s.parse().ok()
    })
}

fn toggle(field: &Value) -> Option<bool> {
    field.as_bool().or_else(|| match number(field)? {
        0 => Some(false),
        1 => Some(true),
        _ => None,
    })
}

fn battery(body: &Value) -> Option<(u8, bool)> {
    let level = number(&body["batteryLevel"])?;
    (level <= 100).then_some((level as u8, toggle(&body["batteryCharging"])?))
}

pub const SWITCHES: [(&str, &str); 4] = [
    ("Notice_AppRelay", "handoff"),
    ("Notice_ClipBoard", "clipboard"),
    ("Notice_CrossDevice", "notifications"),
    ("Notice_MaterialFlow", "new"),
];

fn capabilities(body: &Value, update: &mut Update) {
    if !matches!(body["source"].as_str(), Some("phone" | "pad")) {
        return;
    }
    let mut result = json!({});
    let mut fields = serde_json::Map::new();
    // The phone reports 1 for enabled. The PC's outbound Notice_*
    // configuration uses a different encoding and must not be echoed back.
    for (field, key) in SWITCHES {
        if let Some(on) = toggle(&body[field]) {
            result[key] = json!(on);
            fields.insert(field.into(), body[field].clone());
        }
    }
    for (field, key) in [
        ("CastAbility", "cast"),
        ("GameCastAbility", "game"),
        ("CrossNotifyAbility", "interactive"),
    ] {
        if let Some(version) = number(&body[field]) {
            result[key] = json!(version >= 1000);
            fields.insert(field.into(), body[field].clone());
        }
    }
    if let Some(version) = number(&body["crossdeviceClipboardVersion"]) {
        result["html"] = json!(version >= 1200);
        fields.insert(
            "crossdeviceClipboardVersion".into(),
            body["crossdeviceClipboardVersion"].clone(),
        );
    }
    if let Some(mode @ (0 | 1000 | 2000 | 3000)) = number(&body["ScreenShareAbility"]) {
        fields.insert(
            "ScreenShareAbility".into(),
            body["ScreenShareAbility"].clone(),
        );
        result["keyboard"] = json!(matches!(mode, 1000 | 2000));
        result["expand"] = json!(matches!(mode, 1000 | 3000));
    }
    if !fields.is_empty() {
        fields.insert("source".into(), body["source"].clone());
        update.switches = Some(result);
        update.wire_switches = Some(fields);
    }
}

/// Ordinary phone-originated requests must name this connection as sender.
pub(crate) fn request(
    msg: &DataBusMsg,
    id: &str,
    local: [u8; 6],
    text: &str,
) -> Option<(Value, String)> {
    if !matches!(
        msg.msg_type,
        DataBusMsg::MSG_TYPE_DBS | DataBusMsg::MSG_TYPE_DBS_BROADCAST
    ) || msg.seq == 0
        || !hex::encode_upper(msg.local_src).eq_ignore_ascii_case(id)
        || msg.original_addr != msg.local_src
        || (msg.msg_type == DataBusMsg::MSG_TYPE_DBS && msg.local_des != local)
        || (!msg.des_list.is_empty()
            && !msg.des_list.contains(&local)
            && msg.msg_type == DataBusMsg::MSG_TYPE_DBS)
    {
        return None;
    }
    let frame: Value = serde_json::from_str(text).ok()?;
    if frame["dbs_msg_topic"]["dbs_topic_name"] != "Oplus_MacConnect"
        || frame["dbs_msg_type"] != "msg_normal_topic_data"
        || !frame["dbs_msg_from_device"]
            .as_str()?
            .eq_ignore_ascii_case(id)
        || frame.get("dbs_msg_to_device").is_some_and(|v| {
            !v.as_str()
                .is_some_and(|s| s.is_empty() || s.eq_ignore_ascii_case(&hex::encode_upper(local)))
        })
        || frame["dbs_msg_topic"]
            .get("dbs_topic_tag")
            .is_some_and(|tag| tag != 0)
    {
        return None;
    }
    let key = match frame.get("dbs_msg_id") {
        None => String::new(),
        Some(v) if v.as_str()?.len() <= 128 => v.as_str()?.to_owned(),
        _ => return None,
    };
    Some((frame, key))
}

pub(crate) fn topic(id: &str, outer: &Value) -> Option<(String, Value)> {
    if outer["dbs_msg_topic"]["dbs_topic_name"] != "Oplus_MacConnect"
        || outer
            .get("dbs_msg_from_device")
            .is_some_and(|source| !source.as_str().is_some_and(|s| s.eq_ignore_ascii_case(id)))
    {
        return None;
    }
    let inner = nested(&outer["dbs_msg_payload"])?;
    let body = nested(&inner["value"])?;
    if !body["deviceId"].as_str()?.eq_ignore_ascii_case(id) {
        return None;
    }
    Some((inner["key"].as_str()?.to_owned(), body))
}

// DialogActivity replies with type 1, changes made in Android settings
// use 20 (phone) or 30 (tablet). App relay may omit the inner device ID.
fn switch_change(id: &str, frame: &Value) -> Option<Update> {
    if !matches!(
        frame["dbs_msg_topic"]["dbs_topic_name"].as_str(),
        Some("Oplus_MacConnect" | "Oplus_PcConnect")
    ) || frame["dbs_msg_type"] != "msg_normal_topic_data"
        || !frame["dbs_msg_from_device"]
            .as_str()?
            .eq_ignore_ascii_case(id)
        || frame["dbs_msg_topic"]
            .get("dbs_topic_tag")
            .is_some_and(|v| v != 0)
    {
        return None;
    }
    let inner = nested(&frame["dbs_msg_payload"])?;
    if !matches!(inner["type"].as_u64(), Some(1 | 20 | 30))
        || inner.get("deviceId").is_some_and(|v| {
            !v.as_str()
                .is_some_and(|s| s.is_empty() || s.eq_ignore_ascii_case(id))
        })
    {
        return None;
    }
    let key = inner["key"].as_str()?;
    let mut update = Update::default();
    let mut body = if matches!(key, "clipboard_state_active" | "clipboard_state_first_time") {
        let value = nested(&inner["value"])?;
        if !value["deviceId"].as_str()?.eq_ignore_ascii_case(id) {
            return None;
        }
        json!({"source":value["source"], "crossdeviceClipboardVersion":value["crossdeviceClipboardVersion"],
            "Notice_ClipBoard":u8::from(toggle(&value["state"])?)})
    } else {
        let (field, _) = SWITCHES.into_iter().find(|(field, _)| *field == key)?;
        json!({"source":if inner["type"] == 30 {"pad"} else {"phone"},
            field:u8::from(toggle(&inner["value"])?)})
    };
    body["deviceId"] = json!(id);
    capabilities(&body, &mut update);
    update.switches.is_some().then_some(update)
}

pub(crate) fn parse(kind: u8, id: &str, text: &str) -> Option<Update> {
    if text.len() > 32768 || id.is_empty() {
        return None;
    }
    let mut update = Update::default();
    match kind {
        DataBusMsg::MSG_TYPE_DATASYNC => {
            let outer: Value = serde_json::from_str(text).ok()?;
            if outer["data_sync_msg_module"] != 15001 {
                return None;
            }
            let body = nested(&outer["data_sync_msg_payload"])?;
            if body
                .get("deviceId")
                .is_some_and(|v| !v.as_str().is_some_and(|s| s.eq_ignore_ascii_case(id)))
            {
                return None;
            }
            update.battery = nested(&body["batteryInfo"]).and_then(|val| battery(&val));
            update.screen = body["device_screen_status"].as_bool();
            update.locked = body["device_screen_locked_status"].as_bool();
        }
        DataBusMsg::MSG_TYPE_DBS | DataBusMsg::MSG_TYPE_DBS_BROADCAST => {
            if text.contains("Notice_") || text.contains("clipboard_state_") {
                let frame: Value = serde_json::from_str(text).ok()?;
                if let Some(delta) = switch_change(id, &frame) {
                    return Some(delta);
                }
            }
            if !text.contains("batteryInfo") && !text.contains("switchStatus") {
                return None;
            }
            let (key, body) = topic(id, &serde_json::from_str(text).ok()?)?;
            match key.as_str() {
                "batteryInfo" if body["type_from"] == 100 => update.battery = battery(&body),
                "switchStatus" => capabilities(&body, &mut update),
                _ => return None,
            }
        }
        _ => return None,
    }
    (update.battery.is_some()
        || update.switches.is_some()
        || update.screen.is_some()
        || update.locked.is_some())
    .then_some(update)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn frame(key: &str, mut value: Value) -> Value {
        value["deviceId"] = json!("02aabbccddee");
        json!({"dbs_msg_topic":{"dbs_topic_name":"Oplus_MacConnect"},
            "dbs_msg_payload":json!({"key":key,"value":value.to_string()}).to_string()})
    }

    #[test]
    fn phone_switches_are_typed_and_filtered() {
        let packet = frame(
            "switchStatus",
            json!({
                "source":"phone", "ScreenShareAbility":"2000", "GameCastAbility":"0",
                "Notice_MaterialFlow":0,"Notice_CrossDevice":1,"Notice_ClipBoard":-1,
                "Notice_AppRelay":"invalid", "crossdeviceClipboardVersion":"1200",
                "phoneModel":"not exported", "Resolution":"ignored"
            }),
        );
        let status = parse(82, "02AABBCCDDEE", &packet.to_string()).unwrap();
        assert_eq!(
            status.switches.unwrap(),
            json!({"keyboard":true,"expand":false,
            "game":false,"new":false,"notifications":true,"html":true})
        );
        let fake = frame(
            "switchStatus",
            json!({"source":"pc","Notice_MaterialFlow":1}),
        );
        assert!(parse(82, "02AABBCCDDEE", &fake.to_string()).is_none());
    }

    #[test]
    fn status_requires_right_channel_device_and_measurement() {
        let id = "02AABBCCDDEE";
        let mut packet = frame(
            "batteryInfo",
            json!({"type_from":100,"batteryLevel":62,"batteryCharging":1}),
        );
        assert_eq!(
            parse(82, id, &packet.to_string()).unwrap().battery,
            Some((62, true))
        );
        assert!(parse(82, "02AABBCCDD00", &packet.to_string()).is_none());
        assert!(parse(81, id, &packet.to_string()).is_none());
        packet["dbs_msg_from_device"] = json!("02AABBCCDD00");
        assert!(parse(82, id, &packet.to_string()).is_none());
        for info in [
            json!({"batteryLevel":101,"batteryCharging":true}),
            json!({"batteryCharging":false}),
            json!({"batteryLevel":0,"batteryCharging":-1}),
        ] {
            assert!(battery(&info).is_none());
        }
        let raw = json!({"data_sync_msg_module":15001,"data_sync_msg_payload":json!({
            "batteryInfo":{"batteryLevel":0,"batteryCharging":false},
            "device_screen_status":false,"device_screen_locked_status":true}).to_string()})
        .to_string();
        let data = parse(81, id, &raw).unwrap();
        assert_eq!(
            (data.battery, data.screen, data.locked),
            (Some((0, false)), Some(false), Some(true))
        );
        assert!(parse(82, id, &raw).is_none());
    }
}
