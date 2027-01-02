//! Match the two independent transports used by ColorOS for a drag out:
//! drag_drop_service on the authenticated DataBus, and a left-button cursor
//! crossing on KeyMouseLink. Only the desktop may approve a download.
use super::{wire, DataBusMsg};
use crate::{paths, transfers};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::HashSet;
use std::sync::{
    atomic::{AtomicBool, Ordering},
    Arc,
};
use tokio::{
    sync::mpsc,
    time::{Duration, Instant},
};

const TOPIC: &str = "Oplus_MacConnect";
const KEY: &str = "drag_drop_service";
const MAX_WAIT: Duration = Duration::from_secs(30);

/// Both the private input session and the transfer slot hold this exact
/// grant. An alias request alone can never simulate a desktop release.
#[derive(Clone)]
pub(crate) struct Gesture {
    pub(crate) ticket: transfers::Ticket,
    released: Arc<AtomicBool>,
    created: Instant,
}

impl Gesture {
    pub(crate) fn new(ticket: transfers::Ticket) -> Self {
        Self {
            ticket,
            released: Arc::new(AtomicBool::new(false)),
            created: Instant::now(),
        }
    }

    pub(crate) fn task(&self) -> String {
        // ColorOS DragTaskUtils.isRemoteDragTask requires the PC prefix.
        format!("W{}", self.ticket.id())
    }

    pub(crate) fn released(&self) -> bool {
        self.released.load(Ordering::Acquire)
    }

    pub(super) fn pending(&self) -> bool {
        !self.ticket.stopped() && self.created.elapsed() < MAX_WAIT && !self.released()
    }

    pub(crate) fn release(&self) -> bool {
        self.pending() && !self.released.swap(true, Ordering::AcqRel)
    }
}

pub(crate) fn is_drag(raw: &str) -> bool {
    raw.contains(KEY)
        && serde_json::from_str::<Value>(raw).is_ok_and(|outer| {
            outer["dbs_msg_topic"]["dbs_topic_name"] == TOPIC
                && nested(&outer["dbs_msg_payload"]).is_some_and(|inner| inner["key"] == KEY)
        })
}

#[derive(Deserialize, Serialize)]
struct File {
    uri: String,
    name: String,
    size: u64,
}

#[derive(Deserialize)]
pub(super) enum Decision {
    #[serde(rename = "accept")]
    Accept,
    #[serde(rename = "cancel")]
    Cancel,
    #[serde(rename = "saved")]
    Saved,
    #[serde(rename = "failed")]
    Failed,
}

struct Offer {
    id: String,
    files: Vec<File>,
    at: Instant,
    shown: bool,
    accepted: bool,
}

pub(super) struct Message {
    id: String,
    files: Option<Vec<File>>,
}

fn nested(v: &Value) -> Option<Value> {
    if let Some(s) = v.as_str() {
        serde_json::from_str(s).ok()
    } else {
        Some(v.clone())
    }
}

impl Message {
    pub(super) fn parse(raw: &str, source: &str) -> Option<Self> {
        if raw.len() > 512 * 1024 || !raw.contains(KEY) {
            return None;
        }
        let outer: Value = serde_json::from_str(raw).ok()?;
        // initiator_device_info.device_id may be ANDROID_ID, not the OAF
        // identity. Only the authenticated transport and outer header count.
        if outer["dbs_msg_topic"]["dbs_topic_name"] != TOPIC
            || !outer["dbs_msg_from_device"]
                .as_str()?
                .eq_ignore_ascii_case(source)
        {
            return None;
        }
        let inner = nested(&outer["dbs_msg_payload"])?;
        if inner["key"] != KEY {
            return None;
        }
        let msg = nested(&inner["value"])?;
        let id = msg["drag_task_id"].as_str()?.to_owned();
        if msg["version"] != 10
            || id.is_empty()
            || id.len() > 64
            || !id
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-'))
        {
            return None;
        }
        let sequence = msg["msg_sequence"].as_u64()?;
        match msg["msg_type"].as_str()? {
            "drag_finished" | "drag_dropped" => return Some(Self { id, files: None }),
            "drag_started" if sequence == 0 => (),
            _ => return None,
        }
        let p = &msg["payload"];
        if p["content_type"] != "file"
            || !matches!(p["caller"].as_str(), Some("kms" | "all"))
            || !matches!(
                p["initiator_device_info"]["device_type"].as_u64(),
                Some(8 | 10)
            )
            || !(1..=16).contains(&p["file_info"].as_array()?.len())
        {
            return None;
        }
        let files: Vec<File> = serde_json::from_value(p["file_info"].clone()).ok()?;
        let mut seen = HashSet::new();
        for file in &files {
            if !transfers::shared_item(&file.uri)
                || file.uri.len() > 1024
                || file.name.len() > 255
                || file.uri.chars().any(|c| {
                    c.is_control() || matches!(c, '\u{202a}'..='\u{202e}' | '\u{2066}'..='\u{2069}')
                })
                || file.uri.rsplit('/').next()? != file.name
                || !seen.insert(&file.uri)
                || file.size > i64::MAX as u64
            {
                return None;
            }
        }
        if serde_json::to_vec(&files).ok()?.len() > 12 * 1024 {
            return None;
        }
        Some(Self {
            id,
            files: Some(files),
        })
    }
}

pub(super) struct Exchange {
    pub incoming: mpsc::Receiver<Message>,
    pub local: mpsc::Receiver<Gesture>,
    pub prompts: mpsc::Sender<Gesture>,
    outgoing: mpsc::Sender<DataBusMsg>,
    peer: [u8; 6],
    name: String,
    seen: HashSet<String>,
    offer: Option<Offer>,
    crossed: Option<Instant>,
    last_stamp: u64,
}

impl Exchange {
    pub(super) fn channels(
        peer: [u8; 6],
        name: &str,
    ) -> (Self, mpsc::Sender<Message>, mpsc::Receiver<DataBusMsg>) {
        let (post, incoming) = mpsc::channel(4);
        let (outgoing, replies) = mpsc::channel(4);
        let (prompts, local) = mpsc::channel(1);
        (
            Self {
                incoming,
                prompts,
                local,
                outgoing,
                peer,
                name: name.to_owned(),
                seen: HashSet::new(),
                offer: None,
                crossed: None,
                last_stamp: 0,
            },
            post,
            replies,
        )
    }

    pub(super) fn available(&self) -> bool {
        self.offer.is_none()
    }

    pub(super) fn cancel_local(&mut self, prompt: &Gesture) -> Value {
        prompt.ticket.finish("cancelled", None);
        self.send(
            &prompt.task(),
            "drag_finished",
            1,
            json!({"error_code":3001,"error_message":"cancel"}),
        );
        json!({"event":"drag_closed","id":prompt.ticket.id()})
    }

    fn send(&mut self, id: &str, kind: &str, sequence: u8, payload: Value) -> bool {
        let value = json!({"msg_type":kind,"version":10,"msg_sequence":sequence,
            "drag_task_id":id,"payload":payload});
        self.last_stamp = wire::millis().max(self.last_stamp + 1);
        self.outgoing
            .try_send(DataBusMsg::build_topic_data_json(
                paths::device_id_bytes(),
                self.peer,
                TOPIC,
                KEY,
                value,
                self.last_stamp,
            ))
            .is_ok()
    }

    pub(super) fn receive(&mut self, message: Message, left_held: bool) -> Option<Value> {
        let Message { id, files } = message;
        let Some(files) = files else {
            if self.seen.len() < 4096 {
                self.seen.insert(id.clone());
            }
            if self.offer.as_ref().is_some_and(|offer| offer.id == id) {
                self.offer = None;
                self.crossed = None;
                return Some(json!({"event":"drop_closed","task":id}));
            }
            return None;
        };
        // Remember even ignored starts so that a later crossing cannot
        // reanimate a drag from an unrelated gesture. Fail closed at the cap.
        if self.seen.len() >= 4096 || !self.seen.insert(id.clone()) || self.offer.is_some() {
            return None;
        }
        let recent = self
            .crossed
            .is_some_and(|when| when.elapsed() < Duration::from_secs(2));
        if !left_held && !recent {
            return None;
        }
        self.offer = Some(Offer {
            id,
            files,
            at: Instant::now(),
            shown: false,
            accepted: false,
        });
        if recent {
            self.show()
        } else {
            None
        }
    }

    pub(super) fn crossing(&mut self, held: bool) -> Option<Value> {
        if !held {
            self.reset_gesture();
            return None;
        }
        self.crossed = Some(Instant::now());
        self.show()
    }

    pub(super) fn reset_gesture(&mut self) {
        self.crossed = None;
        if self.offer.as_ref().is_some_and(|offer| !offer.shown) {
            self.offer = None;
        }
    }

    fn show(&mut self) -> Option<Value> {
        let offer = self.offer.as_mut()?;
        if offer.shown || offer.at.elapsed() >= MAX_WAIT {
            return None;
        }
        self.crossed = None;
        offer.at = Instant::now();
        offer.shown = true;
        Some(json!({"event":"drop_offer","task":offer.id,"files":offer.files}))
    }

    pub(super) fn expire(&mut self) -> Option<Value> {
        let offer = self.offer.as_ref()?;
        if offer.accepted || offer.at.elapsed() < MAX_WAIT {
            return None;
        }
        if !offer.shown {
            self.reset_gesture();
            return None;
        }
        self.answer(offer.id.clone(), Decision::Cancel)
    }

    pub(super) fn answer(&mut self, task: String, decision: Decision) -> Option<Value> {
        let offer = self.offer.as_ref()?;
        if !offer.shown || offer.id != task {
            return None;
        }
        let accepted = offer.accepted;
        let (code, text) = match decision {
            Decision::Accept if !accepted && offer.at.elapsed() < MAX_WAIT => {
                let sent = self.send(
                    &task,
                    "drag_dropped",
                    0,
                    json!({"receiver_device_info":{
                    "device_id":paths::device_id(),"device_type":6,"device_name":self.name}}),
                );
                if sent {
                    self.offer.as_mut()?.accepted = true;
                    return Some(json!({"event":"drop_accepted","task":task}));
                }
                (-1, "error")
            }
            Decision::Accept if !accepted => (3001, "cancel"),
            Decision::Saved if accepted => (0, "success"),
            Decision::Failed if accepted => (-1, "error"),
            Decision::Cancel => (3001, "cancel"),
            _ => return None,
        };
        self.offer = None;
        self.crossed = None;
        self.send(
            &task,
            "drag_finished",
            u8::from(accepted),
            json!({"error_code":code, "error_message":text}),
        );
        Some(json!({"event":"drop_closed","task":task}))
    }
}

impl Message {
    pub(super) fn ends(&self, prompt: &Gesture) -> bool {
        self.files.is_none() && prompt.task() == self.id
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn original() -> Value {
        json!({"version":10, "msg_type":"drag_started", "drag_task_id":"P123",
            "msg_sequence":0,"payload":{"content_type":"file","caller":"all",
            "initiator_device_info":{"device_type":8,"device_id":"opaque_android_id"},
            "file_info":[{"name":"新文件","uri":"/storage/emulated/0/Download/新文件","size":0}],
            "thumbnail":"ignored"}})
    }
    fn envelope(body: Value) -> String {
        json!({"dbs_msg_topic":{"dbs_topic_name":TOPIC},"dbs_msg_from_device":"AA",
            "dbs_msg_payload":json!({"key":KEY,"value":body.to_string()}).to_string()})
        .to_string()
    }
    fn reply(msg: DataBusMsg) -> Value {
        let outer: Value = serde_json::from_str(&msg.payload_text()).unwrap();
        let inner = nested(&outer["dbs_msg_payload"]).unwrap();
        assert_eq!(inner["key"], KEY);
        inner["value"].clone()
    }
    fn start() -> Message {
        Message::parse(&envelope(original()), "aa").unwrap()
    }

    #[test]
    fn drop_targets_plain_shared_files_and_preserves_no_thumbnail_or_android_id() {
        let raw = envelope(original());
        assert!(is_drag(&raw));
        assert!(!is_drag(&raw.replace(KEY, "clipboard")));
        assert!(!is_drag(&raw.replace(TOPIC, "Oplus_Cast")));
        assert!(Message::parse(&raw, "bb").is_none());
        let content = serde_json::to_string(&start().files).unwrap();
        assert!(!content.contains("ignored") && !content.contains("opaque"));
        for bad in [
            "content://example",
            "/storage/emulated/0/Android/data/新文件",
            "/storage/emulated/0/../新文件",
            "/storage/emulated/0/changed",
            "/etc/新文件",
        ] {
            let mut body = original();
            body["payload"]["file_info"][0]["uri"] = json!(bad);
            assert!(Message::parse(&envelope(body), "aa").is_none());
        }
        for (k, v) in [
            ("caller", json!("pc_cast")),
            ("content_type", json!("text")),
            ("file_info", json!([])),
        ] {
            let mut body = original();
            body["payload"][k] = v;
            assert!(Message::parse(&envelope(body), "aa").is_none());
        }
    }

    #[test]
    fn offered_only_on_held_crossing_in_either_order_and_success_after_accept() {
        for early in [false, true] {
            let (mut x, _, mut replies) = Exchange::channels([0xaa; 6], "Desktop");
            let event = if early {
                assert!(x.receive(start(), true).is_none());
                x.crossing(true)
            } else {
                assert!(x.crossing(true).is_none());
                x.receive(start(), false)
            }
            .unwrap();
            assert_eq!(event["event"], "drop_offer");
            assert!(x.answer("P123".into(), Decision::Saved).is_none());
            assert!(x.answer("P456".into(), Decision::Accept).is_none());
            assert!(replies.try_recv().is_err());
            assert_eq!(
                x.answer("P123".into(), Decision::Accept).unwrap()["event"],
                "drop_accepted"
            );
            let accepted = reply(replies.try_recv().unwrap());
            assert_eq!(accepted["msg_type"], "drag_dropped");
            assert_eq!(accepted["msg_sequence"], 0);
            assert_eq!(
                accepted["payload"]["receiver_device_info"]["device_type"],
                6
            );
            assert!(x.answer("P123".into(), Decision::Accept).is_none());
            assert!(x.answer("P123".into(), Decision::Saved).is_some());
            let saved = reply(replies.try_recv().unwrap());
            assert_eq!(saved["msg_sequence"], 1);
            assert_eq!(saved["payload"]["error_code"], 0);
            assert!(x.receive(start(), true).is_none());
            assert!(x.crossing(true).is_none());
            assert!(replies.try_recv().is_err());
        }
    }

    #[test]
    fn stale_withdrawn_foreign_and_unrelated_gestures_cannot_start_a_download() {
        let (mut x, _, mut replies) = Exchange::channels([1; 6], "Desktop");
        x.receive(start(), true);
        x.crossing(false);
        assert!(x.crossing(true).is_none());
        assert!(x.answer("P123".into(), Decision::Accept).is_none());
        let mut y = Exchange::channels([1; 6], "Desktop").0;
        y.crossing(true);
        assert!(y.receive(start(), false).is_some());
        let mut end = original();
        end["msg_type"] = json!("drag_finished");
        assert!(y
            .receive(Message::parse(&envelope(end), "aa").unwrap(), false)
            .is_some());
        assert!(y.answer("P123".into(), Decision::Accept).is_none());
        let mut expired = start();
        expired.id = "T45".into();
        x.receive(expired, false);
        x.offer.as_mut().unwrap().at -= MAX_WAIT;
        assert_eq!(x.expire().unwrap()["task"], "T45");
        let cancelled = reply(replies.try_recv().unwrap());
        assert_eq!(cancelled["msg_sequence"], 0);
        assert_eq!(cancelled["payload"]["error_code"], 3001);
    }
}
