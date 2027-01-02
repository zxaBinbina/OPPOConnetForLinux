//! Selected-device events for the legacy NDJSON socket. The discovery
//! stream stays independent so it remains available before pairing.
use crate::{databus::DataBusMsg, notifications};
use serde_json::{json, Value};
use std::collections::{BTreeMap, HashMap};
use tokio::{
    io::{AsyncWrite, AsyncWriteExt},
    sync::broadcast,
};

#[derive(Clone)]
pub struct Delivery {
    id: String,
    selection: u64,
    line: String,
}

impl Delivery {
    pub fn current(&self, peers: &crate::peers::Peers) -> bool {
        peers.selected(&self.id) == Some(self.selection)
    }

    async fn write(
        &self,
        socket: &mut (impl AsyncWrite + Unpin),
        peers: &crate::peers::Peers,
    ) -> std::io::Result<()> {
        if self.current(peers) {
            socket.write_all(self.line.as_bytes()).await?;
        }
        Ok(())
    }
}

pub type Subscription = (Vec<Delivery>, broadcast::Receiver<Delivery>);

pub struct Topics {
    selected: Option<(String, u64)>,
    // Only the four known, validated state updates may enter this map.
    latest: HashMap<String, BTreeMap<&'static str, Value>>,
    sender: broadcast::Sender<Delivery>,
}

impl Default for Topics {
    fn default() -> Self {
        Self {
            selected: None,
            latest: Default::default(),
            sender: broadcast::channel(128).0,
        }
    }
}

fn line(topic: &str, payload: &str) -> String {
    let message = json!({"topic_name":topic, "topic_message":payload});
    format!("{message}\n")
}

fn state_line(id: &str, key: &str, body: &Value) -> String {
    let mut value = body.clone();
    value["deviceId"] = json!(id);
    let inner = json!({"key":key, "value":value.to_string()});
    line("Oplus_MacConnect", &inner.to_string())
}

impl Topics {
    fn snapshot(&self) -> Vec<Delivery> {
        let Some((id, selection)) = &self.selected else {
            return vec![];
        };
        self.latest
            .get(id)
            .into_iter()
            .flatten()
            .map(|(key, body)| Delivery {
                id: id.clone(),
                selection: *selection,
                line: state_line(id, key, body),
            })
            .collect()
    }

    pub fn subscribe(&self) -> Subscription {
        (self.snapshot(), self.sender.subscribe())
    }

    pub fn select(&mut self, id: Option<&str>, selection: u64) {
        self.selected = id.map(|v| (v.to_owned(), selection));
        for item in self.snapshot() {
            let _ = self.sender.send(item);
        }
    }

    pub fn remove(&mut self, id: &str) {
        self.latest.remove(id);
    }

    fn emit(&self, id: &str, line: String) {
        if let Some((current, selection)) = &self.selected {
            if current == id {
                let _ = self.sender.send(Delivery {
                    id: id.to_owned(),
                    selection: *selection,
                    line,
                });
            }
        }
    }

    fn put(&mut self, id: &str, key: &'static str, value: Value) {
        let messages = self.latest.entry(id.to_owned()).or_default();
        if messages.get(key) == Some(&value) {
            return;
        }
        let message = state_line(id, key, &value);
        messages.insert(key, value);
        self.emit(id, message);
    }

    pub fn status(&mut self, id: &str, status: &crate::device_status::Update) {
        if let Some((level, charging)) = status.battery {
            self.put(
                id,
                "batteryInfo",
                json!({"type_from":100, "batteryLevel":level,"batteryCharging":u8::from(charging)}),
            );
        }
        if let Some(fields) = &status.wire_switches {
            let mut body = self
                .latest
                .get(id)
                .and_then(|m| m.get("switchStatus"))
                .cloned()
                .unwrap_or_else(|| json!({"source":"phone"}));
            for (key, value) in fields {
                body[key] = value.clone();
            }
            self.put(id, "switchStatus", body);
        }
    }

    pub fn apps(&mut self, id: &str, event: &crate::cast_apps::Update) {
        match event {
            crate::cast_apps::Update::Port(port) => self.put(id, "http_msg", json!({"port":port})),
            crate::cast_apps::Update::Recent(names) => {
                self.put(id, "all_recent_app", json!({"all_recent_app_list":names}))
            }
        }
    }

    // Preserve other live topic events for diagnostic clients, without
    // retaining them or allowing an invalid measurement to bypass parsing.
    pub fn live(&self, id: &str, kind: u8, text: &str) {
        if self.sender.receiver_count() == 0
            || !matches!(
                kind,
                DataBusMsg::MSG_TYPE_DBS | DataBusMsg::MSG_TYPE_DBS_BROADCAST
            )
            || text.len() > 65536
            || notifications::private_topic(text)
        {
            return;
        }
        let Ok(outer) = serde_json::from_str::<Value>(text) else {
            return;
        };
        let Some(topic) = outer["dbs_msg_topic"]["dbs_topic_name"]
            .as_str()
            .filter(|t| !t.is_empty())
        else {
            return;
        };
        let Some(body) = outer["dbs_msg_payload"].as_str().filter(|s| !s.is_empty()) else {
            return;
        };
        if notifications::private_topic(topic)
            || notifications::private_topic(body)
            || outer
                .get("dbs_msg_from_device")
                .is_some_and(|source| !source.as_str().is_some_and(|v| v.eq_ignore_ascii_case(id)))
        {
            return;
        }
        if topic == "Oplus_MacConnect" {
            let Ok(payload) = serde_json::from_str::<Value>(body) else {
                return;
            };
            let Some(key) = payload["key"].as_str() else {
                return;
            };
            if matches!(
                key,
                "batteryInfo"
                    | "switchStatus"
                    | "all_recent_app"
                    | "http_msg"
                    | "phone_start_mirror"
                    | "screen_synergy"
            ) || notifications::private_topic(key)
            {
                return;
            }
        }
        self.emit(id, line(topic, body));
    }
}

pub async fn serve(
    mut socket: impl AsyncWrite + Unpin,
    peers: crate::SharedPeers,
    (snapshot, mut topics): Subscription,
    discovery: Vec<String>,
    mut events: broadcast::Receiver<String>,
) -> std::io::Result<()> {
    for item in snapshot {
        item.write(&mut socket, &peers).await?;
    }
    for event in discovery {
        socket
            .write_all(format!("{}\n", event.replace('\n', "")).as_bytes())
            .await?;
    }
    loop {
        tokio::select! {
            item = topics.recv() => match item {
                Ok(item) => item.write(&mut socket,&peers).await?,
                Err(_) => break,
            },
            event = events.recv() => match event {
                Ok(event) => socket.write_all(format!("{}\n",event.replace('\n',"")).as_bytes()).await?,
                Err(_) => break,
            }
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{device_status, peers::Peers};
    use tokio::io::AsyncReadExt;

    const A: &str = "02AABBCCDDEE";
    const B: &str = "02AABBCCDDEF";

    fn frame(id: &str, key: &str, mut value: Value) -> String {
        value["deviceId"] = json!(id);
        let body = json!({"key":key,"value":value.to_string()});
        json!({"dbs_msg_from_device":id,"dbs_msg_topic":{"dbs_topic_name":"Oplus_MacConnect"},
            "dbs_msg_payload":body.to_string()})
        .to_string()
    }

    fn body(line: &str) -> Value {
        let msg: Value = serde_json::from_str(line).unwrap();
        let inner: Value = serde_json::from_str(msg["topic_message"].as_str().unwrap()).unwrap();
        serde_json::from_str(inner["value"].as_str().unwrap()).unwrap()
    }

    #[test]
    fn private_invalid_or_other_device_events_do_not_enter_the_live_stream() {
        let mut bus = Topics::default();
        bus.select(Some(A), 1);
        let (_, mut rx) = bus.subscribe();
        for key in [
            "batteryInfo",
            "switchStatus",
            "http_msg",
            "all_recent_app",
            "phone_start_mirror",
            "clipboard_data",
            "VerificationCode",
            "incallui_info",
            "MaterialFlow",
            "screen_synergy",
        ] {
            let frame = frame(A, key, json!({"batteryLevel":101,"secret":"omit me"}));
            bus.live(A, 82, &frame);
        }
        bus.live(A, 82, &frame(B, "sample", json!({})));
        bus.live(B, 82, &frame(B, "sample", json!({})));
        bus.live(A, 81, &frame(A, "sample", json!({})));
        assert!(rx.try_recv().is_err());
        bus.live(A, 82, &frame(A, "sample", json!({})));
        assert!(rx.try_recv().unwrap().line.contains("sample"));
        assert!(bus.snapshot().is_empty());
    }

    #[tokio::test]
    async fn queued_and_initial_snapshots_follow_selection_and_drop_on_reconnect() {
        let dir = std::env::temp_dir().join(format!("oppo-events-{}", rand::random::<u64>()));
        let peers = Peers::new(dir.clone());
        let a = peers
            .register(A, "192.0.2.1".parse().unwrap(), false)
            .unwrap();
        let b = peers
            .register(B, "192.0.2.2".parse().unwrap(), false)
            .unwrap();
        let update = |id, level| {
            let frame = json!({"data_sync_msg_module":15001,"data_sync_msg_payload":{
                "deviceId":id,"batteryInfo":{"batteryLevel":level,"batteryCharging":false}}});
            if let Some(update) = device_status::parse(81, id, &frame.to_string()) {
                peers.status(id, update);
            }
        };
        update(A, 19);
        let subscription = peers.subscribe_topics();
        update(A, 22);
        update(B, 90);
        update(B, 0);
        update(B, 101);
        peers.select(B);
        let (mut client, socket) = tokio::io::duplex(4096);
        let (events, rx) = broadcast::channel(4);
        drop(events);
        // Deliver only valid snapshots. Do not rely on tokio::select! order
        // when one of the two channels closes.
        let (mut snapshot, mut pending) = subscription;
        while let Ok(event) = pending.try_recv() {
            snapshot.push(event);
        }
        assert_eq!(snapshot.len(), 3);
        serve(socket, peers.clone(), (snapshot, pending), vec![], rx)
            .await
            .unwrap();
        let mut output = String::new();
        client.read_to_string(&mut output).await.unwrap();
        assert_eq!(output.lines().count(), 1);
        assert_eq!(
            body(&output),
            json!({"deviceId":B,"type_from":100,"batteryLevel":0,"batteryCharging":0})
        );
        let (old, _) = peers.subscribe_topics();
        peers.select(A);
        assert_eq!(
            body(&peers.subscribe_topics().0[0].line)["batteryLevel"],
            22
        );
        peers.select(B);
        assert!(!old[0].current(&peers));
        drop(b);
        let b = peers
            .register(B, "192.0.2.2".parse().unwrap(), false)
            .unwrap();
        peers.select(B);
        assert!(peers.subscribe_topics().0.is_empty());
        drop((a, b));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn partial_switches_merge_but_only_validated_fields_and_mapped_port_are_replayed() {
        let dir = std::env::temp_dir().join(format!("oppo-events-{}", rand::random::<u64>()));
        let peers = Peers::new(dir.clone());
        let a = peers
            .register(A, "192.0.2.1".parse().unwrap(), true)
            .unwrap();
        for data in [
            json!({"source":"phone","GameCastAbility":"1200","Notice_CrossDevice":1,"private":"not for replay"}),
            json!({"source":"phone","Notice_CrossDevice":0,"Notice_ClipBoard":-1}),
        ] {
            peers.status(
                A,
                device_status::parse(82, A, &frame(A, "switchStatus", data)).unwrap(),
            );
        }
        peers.cast_apps(A, crate::cast_apps::Update::Port(12789));
        let (snapshot, _) = peers.subscribe_topics();
        assert_eq!(snapshot.len(), 2);
        assert_eq!(body(&snapshot[0].line), json!({"deviceId":A,"port":12789}));
        assert_eq!(
            body(&snapshot[1].line),
            json!({"deviceId":A,"GameCastAbility":"1200","Notice_CrossDevice":0,"source":"phone"})
        );
        let status: Value =
            serde_json::from_slice(&std::fs::read(dir.join("oplus-connectd-state.json")).unwrap())
                .unwrap();
        assert_eq!(
            status["phone_switches"],
            json!({"game":true,"notifications":false})
        );
        drop(a);
        std::fs::remove_dir_all(dir).unwrap();
    }
}
