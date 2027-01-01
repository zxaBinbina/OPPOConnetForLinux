//! Device-scoped desktop sharing requests and ColorOS DataBus messages.

use crate::{
    databus::{AppCipher, DataBusMsg},
    expand_layout::{Options, Side},
    oaf, paths,
    store::Mobile,
};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::net::IpAddr;
use tokio::{io::AsyncWriteExt, net::TcpStream};

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Launch {
    pub mode: u8,
    pub selection: u64,
    pub instance: String,
    pub device: String,
    pub portrait: bool,
    pub primary: bool,
    pub side: Side,
    pub audio: bool,
    pub control: bool,
    pub fps: u32,
    pub limit: u32,
}

impl Launch {
    pub fn parse(raw: &str, peer: [u8; 6], epoch: Option<u64>) -> Option<Self> {
        let epoch = epoch?;
        let device = hex::encode_upper(peer);
        let raw = raw.trim();
        if raw.starts_with('{') {
            let launch: Self = serde_json::from_str(raw).ok()?;
            if launch.selection != epoch
                || launch.device != device
                || launch.instance.len() != 16
                || !launch.instance.bytes().all(|c| c.is_ascii_hexdigit())
                || !matches!(launch.mode, 1 | 2)
                || !matches!(launch.fps, 15 | 20 | 30 | 60)
                || !matches!(launch.limit, 1280 | 1600 | 1920 | 2560)
                || (launch.mode == 2 && (launch.primary || launch.side != Side::Right))
            {
                return None;
            }
            return Some(launch);
        }
        let mode = match raw {
            "1" => 1,
            "" | "2" => 2,
            _ => return None,
        };
        Some(Self {
            mode,
            device,
            selection: epoch,
            instance: format!("{:016x}", rand::random::<u64>()),
            portrait: false,
            primary: false,
            side: Side::Right,
            audio: false,
            control: true,
            fps: 20,
            limit: 1600,
        })
    }

    pub fn layout(&self) -> Options {
        Options {
            portrait: self.portrait,
            side: self.side,
            primary: self.primary,
        }
    }

    pub fn offer(
        &self,
        local_ip: IpAddr,
        peer_ip: IpAddr,
        name: &str,
        mobile: &Mobile,
        size: (u32, u32),
    ) -> Value {
        json!({
            "audio_output": u8::from(self.audio), "connection_type":16,
            "local_device_id":paths::device_id(), "local_device_name":name,
            "local_device_type":1, "local_ip":local_ip, "mode":self.mode,
            "remote_device_id":self.device, "remote_device_ip":peer_ip,
            "remote_device_name":mobile.name, "remote_device_type":mobile.kind,
            "rotation_type":u8::from(self.portrait), "screen_height":size.1,
            "screen_width":size.0, "screen_setting":u8::from(self.primary),
            "screen_ratio":0, "version":"17.20.3"
        })
    }
}

#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq)]
pub struct Status {
    pub phase: &'static str,
    pub width: u32,
    pub height: u32,
    pub audio: &'static str,
    pub layout: &'static str,
}

impl Status {
    pub fn new(audio: bool) -> Self {
        Self {
            phase: "waiting",
            width: 0,
            height: 0,
            audio: if audio { "pending" } else { "off" },
            layout: "system",
        }
    }
    pub fn failed(&self) -> bool {
        matches!(
            self.phase,
            "layout_failed" | "portal_failed" | "locked" | "media_failed" | "connect_failed"
        )
    }
}

#[derive(Debug, PartialEq)]
pub enum Response {
    Stop,
    Device(u32, u32),
}

pub fn response(
    text: &str,
    source: [u8; 6],
    launch: &Launch,
    epoch: Option<u64>,
) -> Option<Response> {
    if text.len() > 16384
        || epoch != Some(launch.selection)
        || hex::encode_upper(source) != launch.device
    {
        return None;
    }
    let data: Value = serde_json::from_str(text).ok()?;
    if data["dbs_msg_topic"]["dbs_topic_name"] != "Oplus_ExpandCast"
        || data["dbs_msg_from_device"]
            .as_str()
            .is_some_and(|s| !s.eq_ignore_ascii_case(&launch.device))
    {
        return None;
    }
    let nested = |v: &Value| {
        if let Some(s) = v.as_str() {
            serde_json::from_str::<Value>(s).ok()
        } else {
            Some(v.clone())
        }
    };
    let kv = nested(&data["dbs_msg_payload"])?;
    if kv["key"] != "ex_ability_sync" {
        return None;
    }
    let message = nested(&kv["value"])?;
    match message["msg_cmd"].as_str()? {
        "close_extend_window" | "onExStopped" => Some(Response::Stop),
        "android_device_info" => {
            let body = nested(&message["msg_body"])?;
            let dim = |name: &str| {
                body[name]
                    .as_u64()
                    .filter(|x| (64..=16384).contains(x))
                    .map(|x| x as u32)
            };
            Some(Response::Device(dim("width")?, dim("height")?))
        }
        _ => None,
    }
}

pub fn sequence() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(1)
}

pub fn message(peer: [u8; 6], cmd: &str, body: Value, seq: u64) -> DataBusMsg {
    let text = match body {
        Value::String(s) => s,
        v => v.to_string(),
    };
    let value = json!({"client_id":-1,"msg_cmd":cmd,"msg_body":text,"msg_type":0,"msg_value":0});
    DataBusMsg::build_topic_data(
        paths::device_id_bytes(),
        peer,
        "Oplus_ExpandCast",
        "ex_ability_sync",
        &value.to_string(),
        seq,
    )
}

pub fn audio_mode(peer: [u8; 6], enabled: bool, seq: u64) -> DataBusMsg {
    message(
        peer,
        "pc_audio_mode",
        json!(if enabled {
            "audio_output_android"
        } else {
            "audio_output_pc"
        }),
        seq,
    )
}

pub fn close(peer: [u8; 6], seq: u64) -> [DataBusMsg; 2] {
    [
        message(peer, "pc_close_extend_window", json!({"close":true}), seq),
        message(peer, "close_extend_window", json!({}), seq + 1),
    ]
}

pub async fn send(
    stream: &mut TcpStream,
    cipher: &mut AppCipher,
    messages: impl IntoIterator<Item = DataBusMsg>,
) -> anyhow::Result<()> {
    for m in messages {
        let data = cipher
            .encrypt_frame(&m.encode())
            .map_err(|_| anyhow::anyhow!("could not encode desktop sharing message"))?;
        stream
            .write_all(&oaf::frame_tl_data(oaf::session_id::DATABUS_8, &data))
            .await?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    const PEER: [u8; 6] = [1, 2, 3, 4, 5, 6];
    fn request() -> Value {
        json!({"mode":1,"device":"010203040506","selection":11,"instance":"f0140123456789ab",
            "portrait":true,"primary":true,"side":"left","control":false,"limit":1920,"fps":30,"audio":true})
    }

    #[test]
    fn scopes_and_bounds_requests_including_legacy_audio_default() {
        let parse = |v: &Value| Launch::parse(&v.to_string(), PEER, Some(11));
        assert!(parse(&request()).is_some());
        for (key, x) in [
            ("device", json!("010203040507")),
            ("selection", json!(12)),
            ("mode", json!(2)),
            ("side", json!("rightward")),
            ("fps", json!(0)),
            ("limit", json!(4096)),
            ("extra", json!(0)),
            ("audio", json!(1)),
            ("instance", json!("a/b")),
        ] {
            let mut bad = request();
            bad[key] = x;
            assert!(parse(&bad).is_none(), "{key}");
        }
        assert!(Launch::parse("1", PEER, None).is_none());
        assert!(Launch::parse("3", PEER, Some(1)).is_none());
        let req = Launch::parse("2", PEER, Some(1)).unwrap();
        assert_eq!(req.mode, 2);
        assert!(!req.audio);
    }

    #[test]
    fn advertises_the_actual_device_and_requested_orientation() {
        let req = Launch::parse(&request().to_string(), PEER, Some(11)).unwrap();
        let mobile = Mobile {
            name: "Tablet".into(),
            kind: 10,
        };
        let offer = req.offer(
            [10, 0, 0, 1].into(),
            [10, 0, 0, 2].into(),
            "PC",
            &mobile,
            (1920, 1080),
        );
        assert_eq!(offer["remote_device_name"], "Tablet");
        assert_eq!(offer["remote_device_type"], 10);
        assert_eq!(offer["local_ip"], "10.0.0.1");
        for key in ["screen_setting", "audio_output", "rotation_type"] {
            assert_eq!(offer[key], 1);
        }
        let phone = Mobile {
            name: "Phone".into(),
            kind: 8,
        };
        let legacy = Launch::parse("1", PEER, Some(1)).unwrap();
        let offer = legacy.offer(
            [10, 0, 0, 1].into(),
            [10, 0, 0, 2].into(),
            "PC",
            &phone,
            (1920, 1080),
        );
        assert_eq!(offer["remote_device_type"], 8);
        for key in ["screen_setting", "audio_output", "rotation_type"] {
            assert_eq!(offer[key], 0);
        }
    }

    #[test]
    fn requires_current_device_topic_and_dimensions_before_answering() {
        let req = Launch::parse(&request().to_string(), PEER, Some(11)).unwrap();
        let frame = |cmd: &str, body: Value| {
            DataBusMsg::build_topic_data(
                PEER,
                [1; 6],
                "Oplus_ExpandCast",
                "ex_ability_sync",
                &json!({"msg_cmd":cmd,"msg_body":body.to_string()}).to_string(),
                12,
            )
            .payload_text()
        };
        let parse = |raw: &str| response(raw, PEER, &req, Some(11));
        let info = frame("android_device_info", json!({"width":800,"height":1920}));
        assert_eq!(parse(&info), Some(Response::Device(800, 1920)));
        assert_eq!(
            parse(&frame("onExStopped", Value::Null)),
            Some(Response::Stop)
        );
        assert!(response(&info, [1; 6], &req, Some(11)).is_none());
        assert!(response(&info, PEER, &req, Some(12)).is_none());
        for bad in [
            info.replace("010203040506", "010203040507"),
            info.replace("Oplus_ExpandCast", "Oplus_Cast"),
            info.replace("800", "4294968096"),
            info.replace("1920", "0"),
            info.replace("ex_ability", "cast_ability"),
        ] {
            assert!(parse(&bad).is_none());
        }
    }
}
