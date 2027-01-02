//! A user click asks Android to display its own enable dialog. Only
//! Android's subsequent switch update can confirm a change.
use crate::{databus::DataBusMsg, device_status::SWITCHES, peers::Peers};
use std::time::{Duration, Instant};

#[derive(Default)]
pub struct Requests {
    last: Option<Instant>,
}

impl Requests {
    pub fn prepare(
        &mut self,
        args: &str,
        peers: &Peers,
        local: [u8; 6],
        remote: [u8; 6],
        now: Instant,
        seq: u64,
    ) -> Option<DataBusMsg> {
        let (epoch, name) = args.split_once(' ')?;
        let epoch = epoch.parse().ok()?;
        let (field, _) = SWITCHES.into_iter().find(|(_, key)| *key == name)?;
        let id = hex::encode_upper(remote);
        if !peers.can_request_sync(&id, epoch, name)
            || self
                .last
                .is_some_and(|last| now.saturating_duration_since(last) < Duration::from_secs(5))
        {
            return None;
        }
        self.last = Some(now);
        Some(DataBusMsg::build_mac_topic_data(
            local, remote, field, "1", seq,
        ))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{device_status, store::Mobile};
    use serde_json::{json, Value};
    const LOCAL: [u8; 6] = [0x02, 0x00, 0xaa, 0x22, 0x33, 0x44];
    const PHONE: [u8; 6] = [0x02, 0xbb, 0xcc, 0xdd, 0xee, 0xff];
    const TABLET: [u8; 6] = [0x02, 0xbb, 0xcc, 0xdd, 0xee, 0xfa];

    fn reply(remote: [u8; 6], field: &str, kind: u8, value: Value) -> Value {
        let msg = DataBusMsg::build_mac_topic_data(remote, LOCAL, field, "0", 13);
        let mut outer: Value = serde_json::from_str(&msg.payload_text()).unwrap();
        outer["dbs_msg_payload"] = json!({"type":kind,"key":field,"value":value})
            .to_string()
            .into();
        outer
    }

    #[test]
    fn phone_dialog_and_phone_or_tablet_setting_changes_are_bound_to_source() {
        let id = hex::encode_upper(PHONE);
        for (field, name) in SWITCHES {
            for kind in [1, 20, 30] {
                let mut data = reply(PHONE, field, kind, json!("1"));
                let get = |outer: &Value| device_status::parse(82, &id, &outer.to_string());
                let status = get(&data).unwrap();
                assert_eq!(status.switches.unwrap(), json!({name:true}));
                assert!(
                    device_status::parse(82, &hex::encode_upper(TABLET), &data.to_string())
                        .is_none()
                );
                data["dbs_msg_payload"] =
                    json!({"key":field,"type":kind,"deviceId":hex::encode(TABLET),"value":"0"});
                assert!(get(&data).is_none());
                assert!(get(&reply(PHONE, field, kind, json!("2"))).is_none());
                assert!(get(&reply(PHONE, field, 0, json!("1"))).is_none());
            }
        }
        let mut data = reply(
            PHONE,
            "clipboard_state_active",
            20,
            json!({
                "deviceId":id, "source":"phone","state":0,"crossdeviceClipboardVersion":"1200"
            })
            .to_string()
            .into(),
        );
        let status = device_status::parse(82, &id, &data.to_string()).unwrap();
        assert_eq!(
            status.switches.unwrap(),
            json!({"clipboard":false,"html":true})
        );
        data["dbs_msg_topic"]["dbs_topic_tag"] = json!(1);
        assert!(device_status::parse(82, &id, &data.to_string()).is_none());
    }

    #[test]
    fn request_checks_device_epoch_tablet_scope_and_reported_state_without_enabling_it() {
        let dir = std::env::temp_dir().join(format!("oppo-sync-{}", rand::random::<u64>()));
        let peers = Peers::new(dir.clone());
        let (a, b) = (hex::encode_upper(PHONE), hex::encode_upper(TABLET));
        let phone = peers
            .register(&a, "192.0.2.7".parse().unwrap(), false)
            .unwrap();
        let tablet = peers
            .register_mobile(
                &b,
                "192.0.2.8".parse().unwrap(),
                false,
                &Mobile {
                    name: "Tablet".into(),
                    kind: 10,
                },
            )
            .unwrap();
        let mut requests = Requests::default();
        let now = Instant::now();
        let mut prepare = |id, epoch, name: &str, t| {
            requests.prepare(
                &format!("{epoch} {name}"),
                &peers,
                LOCAL,
                id,
                now + Duration::from_secs(t),
                100,
            )
        };
        let epoch = peers.selected(&a).unwrap();
        let status = |id, field: &str, flag: &str| {
            let text = reply(id, field, 20, json!(flag)).to_string();
            let key = hex::encode_upper(id);
            peers.status(&key, device_status::parse(82, &key, &text).unwrap());
        };
        assert!(prepare(PHONE, epoch, "clipboard", 0).is_none());
        status(PHONE, "Notice_ClipBoard", "0");
        assert!(prepare(PHONE, epoch, "unknown", 0).is_none());
        assert!(prepare(PHONE, epoch + 1, "clipboard", 0).is_none());
        let msg = prepare(PHONE, epoch, "clipboard", 0).unwrap();
        assert_eq!(msg.des_list, vec![PHONE]);
        let outer: Value = serde_json::from_str(&msg.payload_text()).unwrap();
        assert_eq!(outer["dbs_msg_topic"]["dbs_topic_name"], "Oplus_MacConnect");
        assert_eq!(outer["dbs_msg_topic"]["dbs_topic_tag"], 0);
        assert_eq!(
            serde_json::from_str::<Value>(outer["dbs_msg_payload"].as_str().unwrap()).unwrap(),
            json!({"key":"Notice_ClipBoard","value":"1"})
        );
        assert!(peers.can_request_sync(&a, epoch, "clipboard"));
        assert!(prepare(PHONE, epoch, "clipboard", 3).is_none());
        status(PHONE, "Notice_ClipBoard", "1");
        assert!(prepare(PHONE, epoch, "clipboard", 10).is_none());
        peers.select(&b);
        let next = peers.selected(&b).unwrap();
        status(TABLET, "Notice_ClipBoard", "0");
        status(TABLET, "Notice_CrossDevice", "0");
        assert!(prepare(TABLET, next, "notifications", 11).is_none());
        assert!(prepare(TABLET, next, "clipboard", 11).is_some());
        drop((phone, tablet));
        std::fs::remove_dir_all(dir).unwrap();
    }
}
