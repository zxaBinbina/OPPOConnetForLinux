//! Small, per-connection metadata for the phone's app casting picker.
//! A foreground switch must not replay the previous phone's HTTP endpoint.
use serde::{Deserialize, Serialize};
use serde_json::Value;

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Launch {
    pub cid: u32,
    pub app: String,
    pub game: bool,
    pub instance: String,
    pub selection: Option<u64>,
    #[serde(default, skip_serializing)]
    pub audio: Option<String>,
    #[serde(default, skip_serializing)]
    pub adb_both: bool,
    #[serde(default, skip_serializing)]
    pub quality: Option<String>,
    #[serde(default, skip_serializing)]
    pub fps: Option<u32>,
}

impl Launch {
    pub fn parse(arg: &str, epoch: Option<u64>) -> Option<Self> {
        if arg.starts_with('{') {
            let req: Self = serde_json::from_str(arg).ok()?;
            if req.selection != epoch
                || (req.adb_both && (epoch.is_none() || req.audio.as_deref() != Some("both")))
                || req.instance.len() != 16
                || !req.instance.bytes().all(|c| c.is_ascii_hexdigit())
                || (req.cid == 0) != req.app.is_empty()
                || req.cid > 255
                || (req.game && req.cid != 0)
                || (!req.app.is_empty() && !package(&req.app))
                || req
                    .audio
                    .as_deref()
                    .is_some_and(|a| !matches!(a, "pc" | "phone" | "both"))
                || req
                    .quality
                    .as_deref()
                    .is_some_and(|q| !matches!(q, "standard" | "smooth" | "hd" | "uhd"))
                || req.fps.is_some_and(|v| !(15..=240).contains(&v))
            {
                return None;
            }
            return Some(req);
        }
        // Keep existing command-line tools working without allowing a malformed
        // --cid to replace the main mirror.
        let (cid, app) = if let Some(rest) = arg.strip_prefix("--cid ") {
            let (num, name) = rest.split_once(' ').unwrap_or((rest, ""));
            (num.parse::<u32>().ok()?, name.trim())
        } else {
            (0, arg)
        };
        if cid > 255 || (!app.is_empty() && !package(app)) {
            return None;
        }
        Some(Self {
            cid,
            app: app.to_owned(),
            game: false,
            instance: format!("{:016x}", rand::random::<u64>()),
            selection: epoch,
            audio: None,
            adb_both: false,
            quality: None,
            fps: None,
        })
    }

    pub fn compatible<'a>(&self, mut live: impl Iterator<Item = &'a Self>) -> bool {
        live.all(|other| {
            !self.game
                && !other.game
                && self.cid != other.cid
                && (self.app.is_empty() || self.app != other.app)
        })
    }
}

/// Old viewers must not close or control a newly opened window reusing a CID.
pub fn scoped<'a>(line: &'a str, live: impl Iterator<Item = &'a Launch>) -> Option<&'a str> {
    let Some(rest) = line.strip_prefix("window ") else {
        return Some(line);
    };
    let (instance, command) = rest.split_once(' ')?;
    let owner = live.into_iter().find(|w| w.instance == instance)?;
    let tokens: Vec<_> = command.split_whitespace().collect();
    let target = match tokens.as_slice() {
        ["key", _, _, _, cid]
        | ["touch", _, _, _, _, _, cid]
        | ["cast", "stop", cid]
        | ["mtouch", _, _, _, cid, ..]
        | ["wake", cid] => cid.parse::<u32>().ok()?,
        ["drag_out", "0"] | ["export_review", _, "accept" | "dismiss", "0"]
            if !owner.game && owner.app.is_empty() => 0,
        ["screen_off"] => 0,
        _ => return None,
    };
    (target == owner.cid).then_some(command)
}

/// ColorOS uses component names for Mirage stops, and client IDs for mirror
/// shutdown. A missing component in a Mirage message never means CID zero.
pub fn stopped<'a>(outer: &str, live: impl Iterator<Item = &'a Launch>) -> Vec<u32> {
    let Ok(v) = serde_json::from_str::<Value>(outer) else {
        return vec![];
    };
    if v["dbs_msg_topic"]["dbs_topic_name"] != "Oplus_Cast" {
        return vec![];
    }
    let inner = |v: &Value| {
        v.as_str()
            .and_then(|s| serde_json::from_str::<Value>(s).ok())
            .unwrap_or_else(|| v.clone())
    };
    let payload = inner(&v["dbs_msg_payload"]);
    let message = inner(&payload["value"]);
    let body = inner(&message["msg_body"]);
    match message["msg_cmd"]
        .as_str()
        .or_else(|| payload["key"].as_str())
    {
        Some("close_all_window") => live.map(|l| l.cid).collect(),
        Some("stop_mirage_cast" | "not_in_whitelist") => {
            let Some(name) = body["component"]
                .as_str()
                .or_else(|| message["component"].as_str())
            else {
                return vec![];
            };
            live.filter(|l| !l.app.is_empty() && (name.is_empty() || l.app == name))
                .map(|l| l.cid)
                .collect()
        }
        Some("cast_disconnect" | "screen_cast_disconnect") => {
            let cid = message.get("client_id").or_else(|| body.get("client_id"));
            let id = match cid {
                Some(n) => n.as_u64().and_then(|x| u32::try_from(x).ok()),
                None => Some(0),
            };
            live.filter(|l| Some(l.cid) == id).map(|l| l.cid).collect()
        }
        _ => vec![],
    }
}

#[derive(Debug, PartialEq)]
pub enum Update {
    Port(u16),
    Recent(Vec<String>),
}

pub fn package(name: &str) -> bool {
    name.len() <= 255
        && name.contains('.')
        && name.split('.').all(|part| {
            part.as_bytes().first().is_some_and(u8::is_ascii_alphabetic)
                && part.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'_')
        })
}

fn parse(id: &str, text: &str) -> Option<Update> {
    if text.len() > 65536 || !(text.contains("http_msg") || text.contains("all_recent_app")) {
        return None;
    }
    let outer: Value = serde_json::from_str(text).ok()?;
    if outer["dbs_msg_topic"]["dbs_topic_name"] != "Oplus_MacConnect" {
        return None;
    }
    let inner: Value = serde_json::from_str(outer["dbs_msg_payload"].as_str()?).ok()?;
    let body = match &inner["value"] {
        Value::String(s) => serde_json::from_str::<Value>(s).ok()?,
        other => other.clone(),
    };
    if !body["deviceId"].as_str()?.eq_ignore_ascii_case(id) {
        return None;
    }
    match inner["key"].as_str()? {
        // The address always comes from the authenticated transport. Never
        // connect to a host, URL, or path embedded in an app advertisement.
        "http_msg" => {
            let port = u16::try_from(body["port"].as_u64()?).ok()?;
            (port >= 1024).then_some(Update::Port(port))
        }
        "all_recent_app" => {
            let names = body["all_recent_app_list"].as_array()?;
            Some(Update::Recent(
                names
                    .iter()
                    .filter_map(Value::as_str)
                    .filter(|s| package(s))
                    .take(32)
                    .map(str::to_owned)
                    .collect(),
            ))
        }
        _ => None,
    }
}

pub async fn receive(
    peers: &crate::peers::Peers,
    id: &str,
    text: &str,
    usb: Option<&crate::usb::Link>,
) {
    let Some(mut event) = parse(id, text) else {
        return;
    };
    if let (Update::Port(port), Some(link)) = (&event, usb.filter(|link| link.loopback())) {
        let Ok(mapped) = link.forward(*port).await else {
            return;
        };
        event = Update::Port(mapped);
    }
    peers.cast_apps(id, event);
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn event(key: &str, value: Value) -> String {
        json!({"dbs_msg_topic":{"dbs_topic_name":"Oplus_MacConnect"},
            "dbs_msg_payload":json!({"key":key,"value":value.to_string()}).to_string()})
        .to_string()
    }

    #[test]
    fn ads_are_bound_to_the_sender_and_never_use_the_advertised_host() {
        let wire = event(
            "http_msg",
            json!({"deviceId":"AA","port":12345,"ip":"other.host"}),
        );
        assert_eq!(parse("aa", &wire), Some(Update::Port(12345)));
        assert_eq!(parse("BB", &wire), None);
        assert_eq!(
            parse("aa", &wire.replace("Oplus_MacConnect", "Oplus_Cast")),
            None
        );
        for bad in [-1, 0, 80, 65536] {
            assert_eq!(
                parse(
                    "aa",
                    &event("http_msg", json!({"deviceId":"aa","port":bad}))
                ),
                None
            );
        }
    }

    #[test]
    fn recent_apps_only_include_package_names() {
        let wire = event(
            "all_recent_app",
            json!({"deviceId":"AA","all_recent_app_list":
            ["com.oplus.test","x.y_2","foo/bar","invalid..name","--cid 5","a.x\ncast",null]}),
        );
        assert_eq!(
            parse("aa", &wire),
            Some(Update::Recent(vec![
                "com.oplus.test".into(),
                "x.y_2".into()
            ]))
        );
    }

    #[test]
    fn desktop_launch_rejects_conflicting_or_stale_requests() {
        let mut value = json!({"cid":1,"app":"org.example.one","game":false,
            "instance":"1234567890abcdef","selection":3,"fps":144});
        let parse = |v: &Value| Launch::parse(&v.to_string(), Some(3));
        let one = parse(&value).unwrap();
        value["adb_both"] = json!(true);
        assert!(parse(&value).is_none());
        value["audio"] = json!("both");
        assert!(parse(&value).unwrap().adb_both);
        assert!(Launch::parse(&value.to_string(), Some(4)).is_none());
        assert!(Launch::parse("--cid bad org.example.app", None).is_none());
        assert!(!one.compatible([&one].into_iter()));
        value["cid"] = json!(2);
        assert!(!parse(&value).unwrap().compatible([&one].into_iter()));
        value["app"] = json!("org.example.two");
        assert!(parse(&value).unwrap().compatible([&one].into_iter()));
        value["game"] = json!(true);
        assert!(parse(&value).is_none());
        value["cid"] = json!(0);
        value["app"] = json!("");
        assert!(!parse(&value).unwrap().compatible([&one].into_iter()));
        value["fps"] = json!(241);
        assert!(parse(&value).is_none());
    }

    #[test]
    fn stops_and_inputs_never_fall_back_to_another_window() {
        let one = Launch::parse("--cid 1 org.example.one", None).unwrap();
        let two = Launch::parse("--cid 2 org.example.two", None).unwrap();
        let mirror = Launch::parse("", None).unwrap();
        let live = [&one, &two, &mirror];
        let command = |cmd: &str| format!("window {} {cmd}", one.instance);
        assert_eq!(
            scoped(&command("key 4 0 tap 1"), live.into_iter()),
            Some("key 4 0 tap 1")
        );
        for cmd in [
            "touch down 100 0 200 200 2",
            "cast stop 0",
            "cast stop",
            "key 3 0 tap 0",
            "screen_off",
            "wake 2",
        ] {
            assert_eq!(scoped(&command(cmd), live.into_iter()), None);
        }
        assert_eq!(scoped(&command("cast stop 1"), [&two].into_iter()), None);
        let stop = |cmd: &str, body: Value| {
            let wire = event(
                "cast_ability_sync",
                json!({"msg_cmd":cmd,"msg_body":body.to_string()}),
            )
            .replace("Oplus_MacConnect", "Oplus_Cast");
            stopped(&wire, live.into_iter())
        };
        assert_eq!(
            stop("not_in_whitelist", json!({"component":"org.example.two"})),
            vec![2]
        );
        assert_eq!(
            stop("stop_mirage_cast", json!({"component":"org.example.one"})),
            vec![1]
        );
        assert!(stop("stop_mirage_cast", json!({})).is_empty());
        assert_eq!(stop("screen_cast_disconnect", json!({})), vec![0]);
        assert_eq!(stop("close_all_window", json!({})).len(), 3);
    }

    #[test]
    fn game_cast_and_app_cast_match_the_phone_panel_parameters() {
        for (game, app) in [(true, ""), (false, "org.example.app")] {
            let packet = crate::cast::build_cast_send_parameters([1; 6], [2; 6], app, game, 1);
            let outer: Value = serde_json::from_str(&packet.payload_text()).unwrap();
            let inner: Value =
                serde_json::from_str(outer["dbs_msg_payload"].as_str().unwrap()).unwrap();
            let msg: Value = serde_json::from_str(inner["value"].as_str().unwrap()).unwrap();
            let body: Value = serde_json::from_str(msg["msg_body"].as_str().unwrap()).unwrap();
            assert_eq!(body["castMode"], i32::from(game));
            assert_eq!(body["mirageFrom"], 1);
            assert_eq!(body["castComponent"], app);
        }
    }
}
