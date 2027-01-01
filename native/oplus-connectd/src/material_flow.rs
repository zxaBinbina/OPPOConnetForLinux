//! Receipt-bound screenshot clipboard updates. Never infer completion from
//! the presence, name or apparent size of an unrelated file in Downloads.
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
    if file["filesize"].as_u64().unwrap_or(0) > MAX_SOURCE
        || !path.starts_with("/storage/")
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
        path: path.into(),
        target: String::new(),
        folder: false,
    };
    request.validate(device).ok()?;
    Some(request)
}

/// Only actual file events qualify. Topic advertisements and pcAbility also
/// contain "MaterialFlow", and must never trigger a reminder or a download.
pub fn new_file(text: &str, enabled: bool) -> bool {
    if !enabled {
        return false;
    }
    let Ok(msg) = serde_json::from_str::<Value>(text) else {
        return false;
    };
    if msg["dbs_msg_topic"]["dbs_topic_name"] != "MaterialFlowTopic" {
        return false;
    }
    object(&msg["dbs_msg_payload"])
        .and_then(|inner| object(&inner["value"]))
        .is_some_and(|file| {
            file["filename"]
                .as_str()
                .is_some_and(|name| !name.is_empty())
                || file["fileuri"].as_str().is_some_and(|uri| !uri.is_empty())
        })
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

pub async fn on_receipt(
    ticket: transfers::Ticket,
    device: String,
    epoch: u64,
    generation: std::time::SystemTime,
    peers: SharedPeers,
    bridge: clipboard::ClipboardBridge,
) {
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
        peers.selected(&device) == Some(epoch)
            && clipboard::local_generation() == Some(generation)
            && crate::databus::DataBusMsg::read_sync_switches().2
    };
    if !current() {
        return;
    }
    if let Ok(Ok(png)) = tokio::time::timeout(
        Duration::from_secs(6),
        read_image(&paths::download_dir().join(name)),
    )
    .await
    {
        if current() {
            bridge.set_image_from_phone(&png).await;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn material_flow_ignores_ability_reports_and_honors_new_file_switch() {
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
            ("script.sh", "/storage/script.sh"),
        ] {
            assert!(request(&msg(name, path), phone).is_none());
        }
    }
}
