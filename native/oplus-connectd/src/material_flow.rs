//! Receipt-bound screenshot clipboard updates. Never infer completion from
//! the presence, name or apparent size of an unrelated file in Downloads.
use crate::peers::{SyncKind, SyncScope};
use crate::{clipboard, paths, transfers, SharedPeers};
use serde_json::Value;
use std::{io, path::Path, process::Stdio, time::Duration};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    process::Command,
};

const MAX_SOURCE: u64 = 15 * 1024 * 1024;
const MAX_PNG: usize = 4 * 1024 * 1024;

fn object(value: &Value) -> Option<Value> {
    if let Some(json) = value.as_str() {
        serde_json::from_str(json).ok()
    } else {
        value.as_object().map(|_| value.clone())
    }
}

pub fn request(text: &str, device: &str) -> Option<transfers::Request> {
    let msg: Value = serde_json::from_str(text).ok()?;
    let inner = object(&msg["dbs_msg_payload"])?;
    let file = object(&inner["value"])?;
    let name = file["filename"].as_str()?;
    let path = file["fileuri"].as_str()?;
    let lower = name.to_ascii_lowercase();
    let directory = Path::new(path)
        .parent()?
        .file_name()?
        .to_str()?
        .to_ascii_lowercase();
    if !matches!(
        directory.as_str(),
        "screenshots" | "screenshot" | "截屏" | "截图"
    ) && !lower.starts_with("screenshot")
        && !lower.starts_with("截屏")
        && !lower.starts_with("截图")
    {
        return None;
    }
    if !(1..=MAX_SOURCE).contains(&file["filesize"].as_u64()?)
        || !transfers::shared_item(path)
        || file["type"].as_u64().is_some_and(|v| v != 0)
        || path.contains("/../")
        || path.contains("/./")
        || name.contains(['/', '\\'])
        || Path::new(path).file_name()?.to_str()? != name
        || !matches!(
            Path::new(name)
                .extension()?
                .to_str()?
                .to_ascii_lowercase()
                .as_str(),
            "png" | "jpeg" | "jpg" | "webp"
        )
    {
        return None;
    }
    let request = transfers::Request {
        id: (1_000_000_000_000_000_000 + rand::random::<u64>() % 8_000_000_000_000_000_000)
            .to_string(),
        device: device.into(),
        op: "get".into(),
        verify_adb: false,
        edit_guard: None,
        path: path.into(),
        target: String::new(),
        folder: false,
    };
    request.validate(device).ok()?;
    Some(request)
}

pub(crate) const SNAPSHOT: &str = "oplus-connectd-new-files.json";
const LIMIT: usize = 12;

struct Entry {
    when: std::time::Instant,
    name: String,
    path: String,
    size: u64,
    pending: bool,
    data: Value,
}

enum Event {
    Add(Entry),
    Remove,
}

fn thumbnail(value: &Value) -> Option<String> {
    use base64::Engine;
    let data = value.as_str().filter(|s| s.len() < 65536)?;
    let data: String = data.chars().filter(|c| !c.is_ascii_whitespace()).collect();
    let bytes = base64::engine::general_purpose::STANDARD
        .decode(&data)
        .ok()?;
    if !bytes.starts_with(b"RIFF") || bytes.get(8..12) != Some(b"WEBP") {
        return None;
    }
    Some(format!("data:image/webp;base64,{data}"))
}

/// The legacy topic can omit the envelope key. ColorOS 17 uses the PC
/// topic, including a temporary camera item before the actual file exists.
fn parse(text: &str) -> Option<Event> {
    if text.len() > 384 * 1024 {
        return None;
    }
    let msg: Value = serde_json::from_str(text).ok()?;
    let topic = msg.pointer("/dbs_msg_topic/dbs_topic_name")?.as_str()?;
    let legacy = topic == "MaterialFlowTopic";
    if !legacy && topic != "Oplus_PcConnect" {
        return None;
    }
    if msg
        .get("dbs_msg_type")
        .is_some_and(|t| t != "msg_normal_topic_data")
    {
        return None;
    }
    let inner = object(&msg["dbs_msg_payload"])?;
    let quick = match inner["key"].as_str() {
        Some("MaterialFlow_Quick") => true,
        Some("MaterialFlow") => false,
        Some("MaterialFlow_DeleteFile") if inner["value"] == "deleteFile" => {
            return Some(Event::Remove)
        }
        None if legacy => false,
        _ => return None,
    };
    let file = object(&inner["value"])?;
    let path = file["fileuri"].as_str().unwrap_or("");
    let name = file["filename"]
        .as_str()
        .or_else(|| Path::new(path).file_name()?.to_str())?;
    if name.is_empty()
        || name.len() > 255
        || name.starts_with('.')
        || name.contains(['/', '\\'])
        || name.chars().any(char::is_control)
        || path.len() > 4096
        || path.chars().any(char::is_control)
    {
        return None;
    }
    if !path.is_empty()
        && (!transfers::shared_item(path) || Path::new(path).file_name()?.to_str()? != name)
    {
        return None;
    }
    let pending = quick || file["waitfinal"] == true || file["waitfinal"] == "true";
    if pending && !path.is_empty() {
        return None;
    }
    let size = if pending {
        0
    } else {
        file["filesize"].as_u64().unwrap_or(0)
    };
    let kind = match file["type"].as_u64() {
        Some(0) => "image",
        Some(1) => "video",
        _ => "file",
    };
    let data = serde_json::json!({"id":hex::encode(rand::random::<[u8;16]>()),"name":name,
        "path":path,"size":size,"kind":kind,"pending":pending,
        "thumbnail":thumbnail(&file["thumbnail"]).unwrap_or_default(),
        "time":std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).ok()?.as_secs()});
    Some(Event::Add(Entry {
        when: std::time::Instant::now(),
        name: name.to_owned(),
        path: path.to_owned(),
        size,
        pending,
        data,
    }))
}

#[derive(Default)]
pub struct Inbox {
    selection: Option<SyncScope>,
    rows: Vec<Entry>,
    newest: std::sync::Arc<std::sync::atomic::AtomicU64>,
}

impl Inbox {
    fn next(&self) -> u64 {
        self.newest
            .fetch_add(1, std::sync::atomic::Ordering::SeqCst)
            .wrapping_add(1)
    }

    fn publish(&self, device: &str, peers: &SharedPeers) {
        if let Some(epoch) = self.selection {
            let rows = Value::Array(self.rows.iter().map(|r| r.data.clone()).collect());
            peers.sync_snapshot(device, epoch, &rows);
        }
    }

    pub fn sync(&mut self, device: &str, peers: &SharedPeers, enabled: bool) {
        let selection = peers.sync_scope(device, SyncKind::NewFiles);
        let before = self.rows.len();
        if self.selection != selection || !enabled {
            self.rows.clear();
            self.selection = selection;
            if before != 0 {
                self.next();
            }
        }
        self.rows
            .retain(|r| r.when.elapsed().as_secs() < if r.pending { 45 } else { 1800 });
        if before != self.rows.len() {
            self.publish(device, peers);
        }
    }

    pub fn clear(&mut self, device: &str, peers: &SharedPeers) {
        self.rows.clear();
        self.next();
        self.publish(device, peers);
    }

    pub fn accept(&mut self, text: &str, device: &str, peers: &SharedPeers, enabled: bool) -> bool {
        self.sync(device, peers, enabled);
        let Some(epoch) = self.selection.filter(|_| enabled) else {
            return false;
        };
        let Some(event) = parse(text) else {
            return false;
        };
        let Event::Add(mut new) = event else {
            // DeleteFile carries neither a path nor an ID. Invalidate stale
            // shortcuts; it is never an instruction to delete local files.
            self.clear(device, peers);
            return false;
        };
        if self.rows.iter().any(|r| {
            r.name == new.name
                && (new.pending
                    || !r.pending
                        && r.path == new.path
                        && r.size == new.size
                        && r.when.elapsed().as_secs() < 60)
        }) {
            return false;
        }
        self.rows
            .retain(|r| r.name != new.name || (!r.pending && r.path != new.path));
        new.data["selection"] = serde_json::json!(epoch.selection);
        let ready = !new.pending;
        self.rows.insert(0, new);
        self.rows.truncate(LIMIT);
        self.publish(device, peers);
        ready
    }

    pub async fn receipt(
        &self,
        device: String,
        epoch: SyncScope,
        generation: clipboard::Permit,
        peers: SharedPeers,
        bridge: clipboard::ClipboardBridge,
    ) -> Receipt {
        Receipt {
            device,
            epoch,
            generation,
            peers,
            revision: bridge.revision().await,
            bridge,
            root: paths::download_dir(),
            sequence: self.next(),
            newest: self.newest.clone(),
        }
    }
}

impl Drop for Inbox {
    fn drop(&mut self) {
        self.next();
    }
}

pub struct Receipt {
    device: String,
    epoch: SyncScope,
    generation: clipboard::Permit,
    peers: SharedPeers,
    bridge: clipboard::ClipboardBridge,
    revision: u64,
    root: std::path::PathBuf,
    sequence: u64,
    newest: std::sync::Arc<std::sync::atomic::AtomicU64>,
}

async fn read_image(path: &Path) -> io::Result<Vec<u8>> {
    let file = tokio::fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)
        .await?;
    let meta = file.metadata().await?;
    if !meta.is_file() || meta.len() > MAX_SOURCE {
        return Err(io::Error::other("invalid screenshot"));
    }
    let mut data = Vec::new();
    file.take(MAX_SOURCE + 1).read_to_end(&mut data).await?;
    if data.len() as u64 != meta.len() {
        return Err(io::Error::other("screenshot changed"));
    }
    if clipboard::parse_png_dimensions(&data)
        .is_some_and(|(w, h)| w > 0 && h > 0 && w as u64 * h as u64 <= 24_000_000)
        && data.len() <= MAX_PNG
    {
        return Ok(data);
    }
    // The phone controls these bytes. Decode only image streams, never playlists,
    // URLs or other local paths. Bound both the decoded pixels and encoded output.
    let codec = if data.starts_with(&[0xff, 0xd8, 0xff]) {
        "mjpeg"
    } else if data.starts_with(b"RIFF") && data.get(8..12) == Some(b"WEBP") {
        "webp"
    } else {
        return Err(io::Error::other("unsupported screenshot"));
    };
    let mut child = Command::new("ffmpeg")
        .kill_on_drop(true)
        .args([
            "-v",
            "error",
            "-protocol_whitelist",
            "pipe",
            "-max_pixels",
            "24000000",
            "-f",
            "image2pipe",
            "-c:v",
            codec,
            "-i",
            "pipe:0",
            "-frames:v",
            "1",
            "-f",
            "image2pipe",
            "-vcodec",
            "png",
            "pipe:1",
        ])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()?;
    let mut input = child.stdin.take().unwrap();
    let mut output = child.stdout.take().unwrap().take(MAX_PNG as u64 + 1);
    let mut png = Vec::new();
    tokio::try_join!(
        async move { input.write_all(&data).await },
        output.read_to_end(&mut png)
    )?;
    if png.len() > MAX_PNG
        || !child.wait().await?.success()
        || clipboard::parse_png_dimensions(&png).is_none()
    {
        return Err(io::Error::other("screenshot conversion failed"));
    }
    Ok(png)
}

pub async fn on_receipt(ticket: transfers::Ticket, check: Receipt) {
    if tokio::time::timeout(Duration::from_secs(90), ticket.terminated())
        .await
        .is_err()
    {
        ticket.finish("interrupted", None);
    }
    let _ = std::fs::remove_file(paths::runtime_file(&format!(
        "transfer-{}.json",
        ticket.id()
    )));
    let Some(name) = ticket.saved() else {
        return;
    };
    if Path::new(&name).file_name().and_then(|f| f.to_str()) != Some(name.as_str()) {
        return;
    }
    let current = || {
        check.peers.sync_scope(&check.device, SyncKind::NewFiles) == Some(check.epoch)
            && check.newest.load(std::sync::atomic::Ordering::SeqCst) == check.sequence
            && check.root == paths::download_dir()
            && crate::databus::DataBusMsg::read_sync_switches().2
    };
    if !current() || check.bridge.permit().await != Some(check.generation) {
        return;
    }
    if let Ok(Ok(png)) =
        tokio::time::timeout(Duration::from_secs(6), read_image(&check.root.join(name))).await
    {
        if current() {
            check
                .bridge
                .set_image_if_current(&png, Some(check.revision), check.generation)
                .await;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn material_flow_ignores_ability_reports_and_honors_new_file_switch() {
        let new_file = |s: &str, enabled: bool| enabled && matches!(parse(s), Some(Event::Add(_)));
        let event = |topic: &str| {
            serde_json::json!({
                "dbs_msg_topic":{"dbs_topic_name":topic},
                "dbs_msg_payload":{"value":{"filename":"test.pdf"}}
            })
            .to_string()
        };
        assert!(new_file(&event("MaterialFlowTopic"), true));
        assert!(!new_file(&event("MaterialFlowTopic"), false));
        assert!(!new_file(&event("Oplus_MacConnect"), true));
        assert!(!new_file(
            r#"{"dbs_msg_payload":{"value":{"Notice_MaterialFlow":0}}}"#,
            true
        ));
        assert!(!new_file("bad", true));
    }

    #[test]
    fn pc_topic_quick_then_final_deduplicates_and_invalidates_on_delete_or_switch() {
        let directory =
            std::env::temp_dir().join(format!("oppo-material-{}", rand::random::<u64>()));
        let peers = crate::peers::Peers::new(directory.clone());
        let phone = "021122334455";
        let other = "02AABBCCDDEE";
        let a = peers
            .register(phone, "127.0.0.1".parse().unwrap(), false)
            .unwrap();
        let b = peers
            .register(other, "127.0.0.1".parse().unwrap(), false)
            .unwrap();
        let snapshot = || {
            serde_json::from_slice::<Value>(&std::fs::read(directory.join(SNAPSHOT)).unwrap())
                .unwrap()
        };
        let message = |key: &str, value: &str| {
            serde_json::json!({
            "dbs_msg_type":"msg_normal_topic_data","dbs_msg_topic":{"dbs_topic_name":"Oplus_PcConnect"},
            "dbs_msg_payload":serde_json::json!({"key":key,"value":value}).to_string()
        }).to_string()
        };
        let quick = message(
            "MaterialFlow_Quick",
            r#"{"type":0,"filename":"IMG.jpg","waitfinal":"true","mediaId":82,"fileuri":"","filesize":128}"#,
        );
        let finished = message(
            "MaterialFlow",
            r#"{"type":0,"filename":"IMG.jpg","filesize":365,"fileuri":"/storage/emulated/0/DCIM/IMG.jpg"}"#,
        );
        let mut inbox = Inbox::default();
        assert!(!inbox.accept(&quick, phone, &peers, true));
        let id = snapshot()[0]["id"].clone();
        assert_eq!(snapshot()[0]["pending"], true);
        assert!(inbox.accept(&finished, phone, &peers, true));
        assert_eq!(snapshot().as_array().unwrap().len(), 1);
        assert_eq!(snapshot()[0]["pending"], false);
        assert_ne!(snapshot()[0]["id"], id);
        assert!(!inbox.accept(&finished, phone, &peers, true));
        assert!(!inbox.accept(&quick, phone, &peers, true));
        assert_eq!(snapshot()[0]["size"], 365);
        assert!(!inbox.accept(
            &message("MaterialFlow_DeleteFile", "deleteFile"),
            phone,
            &peers,
            true
        ));
        assert_eq!(snapshot(), serde_json::json!([]));
        assert!(!inbox.accept(
            &message("MaterialFlow_InitIcdf", "InitIcdf"),
            phone,
            &peers,
            true
        ));
        assert!(!inbox.accept(
            &finished.replace("IMG.jpg", "../a.jpg"),
            phone,
            &peers,
            true
        ));
        assert!(!inbox.accept(&finished, phone, &peers, false));
        assert!(inbox.accept(&finished, phone, &peers, true));
        let id = snapshot()[0]["id"].clone();
        let toggle = |on| {
            peers.status(
                phone,
                crate::device_status::Update {
                    switches: Some(serde_json::json!({"new":on})),
                    ..Default::default()
                },
            )
        };
        toggle(false);
        assert_eq!(snapshot(), serde_json::json!([]));
        assert!(!inbox.accept(&quick, phone, &peers, true));
        assert!(!inbox.accept(&finished, phone, &peers, true));
        assert_eq!(snapshot(), serde_json::json!([]));
        toggle(true);
        inbox.sync(phone, &peers, true);
        assert_eq!(snapshot(), serde_json::json!([]));
        assert!(inbox.accept(&finished, phone, &peers, true));
        assert_ne!(snapshot()[0]["id"], id);
        assert!(peers.select(other));
        assert_eq!(snapshot(), serde_json::json!([]));
        assert!(!inbox.accept(&finished, phone, &peers, true));
        assert!(peers.select(phone));
        assert!(inbox.accept(&finished, phone, &peers, true));
        inbox.sync(phone, &peers, false);
        assert_eq!(snapshot(), serde_json::json!([]));
        drop((a, b));
        std::fs::remove_dir_all(directory).unwrap();
    }

    #[test]
    fn accepts_only_matching_shared_image_paths() {
        let msg = |name: &str, path: &str| {
            serde_json::json!({"dbs_msg_payload":serde_json::json!({"value":
            {"filename":name,"fileuri":path,"filesize":10}}).to_string()})
            .to_string()
        };
        let phone = "02EE5566AABB";
        assert!(request(&msg("截图.png", "/storage/emulated/0/截图.png"), phone).is_some());
        for (name, path) in [
            ("../a.png", "/storage/../a.png"),
            ("a.png", "/storage/b.png"),
            ("a.png", "file:///a.png"),
            ("normal.png", "/storage/emulated/0/DCIM/Camera/normal.png"),
            ("截图.png", "/storage/emulated/0/Android/data/截图.png"),
            ("script.sh", "/storage/script.sh"),
        ] {
            assert!(request(&msg(name, path), phone).is_none());
        }
    }
}
