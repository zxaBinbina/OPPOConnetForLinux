use sha2::{Digest, Sha256};
use std::fs::{File, OpenOptions};
use std::os::unix::fs::OpenOptionsExt;
use std::process::Stdio;
use std::time::SystemTime;
use std::sync::Arc;
use tokio::io::AsyncWriteExt;
use tokio::process::Command;
use tokio::sync::{mpsc, RwLock};
use tracing::{info, warn};

/// Maximum image size to sync over DataBus clipboard (4 MiB).
const MAX_CLIPBOARD_IMAGE_BYTES: usize = 4 * 1024 * 1024;

#[derive(Debug, Clone)]
pub enum ClipboardItem {
    Text(String),
    Image {
        png_bytes: Vec<u8>,
        width: u32,
        height: u32,
    },
}

/// Bidirectional Linux clipboard bridge supporting both Wayland (`wl-copy`/`wl-paste`)
/// and X11 (`xclip`/`xsel`) for text and PNG images.
#[derive(Clone, Default)]
pub struct ClipboardBridge {
    last_text: Arc<RwLock<String>>,
    last_img_hash: Arc<RwLock<[u8; 32]>>,
}

fn is_wayland() -> bool {
    std::env::var_os("WAYLAND_DISPLAY").is_some()
}

// The separate remote desktop worker holds an exclusive lock during
// clipboard sharing. Its mtime also invalidates changes queued across a
// short remote session entirely between two watcher polls.
fn local_guard() -> Option<File> {
    let file = OpenOptions::new().read(true).write(true).create(true)
        .mode(0o600).custom_flags(libc::O_NOFOLLOW)
        .open(crate::paths::runtime_file("remote-clipboard.lock")).ok()?;
    file.try_lock_shared().ok()?;
    Some(file)
}

pub fn local_generation() -> Option<SystemTime> {
    local_guard()?.metadata().ok()?.modified().ok()
}

pub type Change = (u64, SystemTime, ClipboardItem);

/// Read the user's "Sync clipboards" toggle live from Electron's persisted `config.json`.
fn is_clipboard_sync_enabled() -> bool {
    let _home = match std::env::var("HOME") {
        Ok(h) => h,
        Err(_) => return true,
    };
    let path = crate::paths::preferences_path();
    let raw = match std::fs::read_to_string(&path) {
        Ok(s) => s,
        Err(_) => return true,
    };
    let v: serde_json::Value = match serde_json::from_str(&raw) {
        Ok(j) => j,
        Err(_) => return true,
    };
    if let Some(map) = v.get("castScreenSettingMap").and_then(|x| x.as_object()) {
        for (_dev, cfg) in map {
            if let Some(b) = cfg.get("peerClipboardOn").and_then(|x| x.as_bool()) {
                return b;
            }
            if let Some(n) = cfg.get("clipboardSyncAbility").and_then(|x| x.as_i64()) {
                return n != 0;
            }
        }
    }
    true
}

async fn write_clipboard_bytes(mime: Option<&str>, bytes: &[u8]) -> Result<(), String> {
    if is_wayland() {
        let mut cmd = Command::new("wl-copy");
        if let Some(m) = mime {
            cmd.args(["--type", m]);
        }
        if let Ok(mut child) = cmd
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
        {
            if let Some(mut stdin) = child.stdin.take() {
                let _ = stdin.write_all(bytes).await;
            }
            let _ = child.wait().await;
            return Ok(());
        }
    }
    // X11 fallback: `xclip -selection clipboard` (supports both text and image/png)
    let mut xclip = Command::new("xclip");
    xclip.args(["-selection", "clipboard", "-i"]);
    if let Some(m) = mime {
        xclip.args(["-t", m]);
    }
    if let Ok(mut child) = xclip
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
    {
        if let Some(mut stdin) = child.stdin.take() {
            let _ = stdin.write_all(bytes).await;
        }
        let _ = child.wait().await;
        return Ok(());
    }
    // Secondary X11 fallback for text: `xsel --clipboard --input`
    if mime.is_none() {
        if let Ok(mut child) = Command::new("xsel")
            .args(["--clipboard", "--input"])
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
        {
            if let Some(mut stdin) = child.stdin.take() {
                let _ = stdin.write_all(bytes).await;
            }
            let _ = child.wait().await;
            return Ok(());
        }
    }
    Err("no clipboard tool available (install wl-clipboard for Wayland or xclip/xsel for X11)".into())
}

impl ClipboardBridge {
    pub fn new() -> Self {
        Self::default()
    }

    /// An explicit local action. Keep the code out of argv, logs and the
    /// outgoing sync queue, including when clipboard sharing is disabled.
    pub async fn copy_code(&self, code: &str) -> bool {
        let Some(_guard) = local_guard() else { return false; };
        let mut cmd = if is_wayland() {
            let mut cmd = Command::new("wl-copy");
            cmd.args(["--sensitive", "--type", "text/plain;charset=utf-8"]);
            cmd
        } else {
            let mut cmd = Command::new("xclip");
            cmd.args(["-selection", "clipboard", "-i", "-loops", "1"]);
            cmd
        };
        let mut last = self.last_text.write().await;
        let Ok(mut child) = cmd.stdin(Stdio::piped()).stdout(Stdio::null()).stderr(Stdio::null())
            .kill_on_drop(true).spawn() else {return false;};
        let Some(mut input) = child.stdin.take() else {return false;};
        if input.write_all(code.as_bytes()).await.is_err() {return false;}
        drop(input);
        if !child.wait().await.is_ok_and(|status| status.success()) {return false;}
        *last = code.to_owned();
        true
    }

    /// Write text received from the phone into the Linux clipboard without echo-looping.
    pub async fn set_text_from_phone(&self, text: &str) {
        let Some(_guard) = local_guard() else { return; };
        if text.is_empty() || !is_clipboard_sync_enabled() {
            return;
        }
        {
            let mut last = self.last_text.write().await;
            if *last == text {
                return;
            }
            *last = text.to_string();
        }
        match write_clipboard_bytes(None, text.as_bytes()).await {
            Ok(()) => {
                info!("Clipboard <- Phone text ({} bytes)", text.len());
                notify_desktop("O+ Connect • Clipboard", "Text copied from phone").await;
            }
            Err(e) => warn!("clipboard write (text) failed: {e}"),
        }
    }

    /// Write a PNG image received from the phone into the Linux clipboard without echo-looping.
    pub async fn set_image_from_phone(&self, png_bytes: &[u8]) {
        let Some(_guard) = local_guard() else { return; };
        if png_bytes.is_empty() || png_bytes.len() > MAX_CLIPBOARD_IMAGE_BYTES || !is_clipboard_sync_enabled() {
            return;
        }
        let hash: [u8; 32] = Sha256::digest(png_bytes).into();
        {
            let mut last = self.last_img_hash.write().await;
            if *last == hash {
                return;
            }
            *last = hash;
        }
        match write_clipboard_bytes(Some("image/png"), png_bytes).await {
            Ok(()) => {
                let (w, h) = parse_png_dimensions(png_bytes).unwrap_or((0, 0));
                info!(
                    "Clipboard <- Phone image ({} bytes, {}x{})",
                    png_bytes.len(),
                    w,
                    h
                );
                notify_desktop(
                    "O+ Connect • Clipboard",
                    &format!("Copied image from phone ({w}x{h})"),
                )
                .await;
            }
            Err(e) => warn!("clipboard write (image/png) failed: {e}"),
        }
    }

    /// Spawn a background watcher that emits Linux clipboard changes (text or PNG image) to `tx`.
    pub fn spawn_watcher(&self, tx: mpsc::UnboundedSender<Change>,
        peers: crate::SharedPeers, device: String) {
        let last_text = self.last_text.clone();
        let last_img_hash = self.last_img_hash.clone();
        tokio::spawn(async move {
            let mut previous = None;
            let mut interval = tokio::time::interval(std::time::Duration::from_millis(700));
            loop {
                interval.tick().await;
                if tx.is_closed() {
                    break;
                }
                let Some(epoch) = peers.selected(&device).filter(|_| is_clipboard_sync_enabled()) else {
                    previous = None;
                    continue;
                };
                let Some(generation) = local_generation() else {
                    previous = None;
                    continue;
                };
                let Some(types) = list_wayland_clipboard_types().await else {
                    continue;
                };
                if types.lines().any(|t| t.trim().eq_ignore_ascii_case("x-kde-passwordManagerHint")) {
                    continue;
                }

                // On each selection, seed from the current clipboard without sending it.
                // The previous phone may be the source of that content.
                let seed = previous != Some((epoch, generation));
                if is_image_only_clipboard(&types) {
                    if let Some(png) = read_wayland_clipboard_png().await {
                        if png.is_empty() || png.len() > MAX_CLIPBOARD_IMAGE_BYTES {
                            continue;
                        }
                        let hash: [u8; 32] = Sha256::digest(&png).into();
                        let mut last = last_img_hash.write().await;
                        previous = Some((epoch, generation));
                        if seed { *last = hash; continue; }
                        if *last != hash {
                            *last = hash;
                            drop(last);
                            let (width, height) = parse_png_dimensions(&png).unwrap_or((0, 0));
                            if tx
                                .send((epoch, generation, ClipboardItem::Image {
                                    png_bytes: png,
                                    width,
                                    height,
                                }))
                                .is_err()
                            {
                                break;
                            }
                        }
                    }
                } else if let Some(current) = read_wayland_clipboard_text().await {
                    if current.is_empty() {
                        continue;
                    }
                    let mut last = last_text.write().await;
                    previous = Some((epoch, generation));
                    if seed { *last = current; continue; }
                    if *last != current {
                        *last = current.clone();
                        drop(last);
                        if tx.send((epoch, generation, ClipboardItem::Text(current))).is_err() {
                            break;
                        }
                    }
                }
            }
        });
    }
}

fn is_image_only_clipboard(types: &str) -> bool {
    let has_png = types.lines().any(|l| l.trim() == "image/png");
    let has_text = types
        .lines()
        .any(|l| matches!(l.trim(), "text/plain" | "text/plain;charset=utf-8" | "UTF8_STRING"));
    has_png && !has_text
}

/// Extract (width, height) from a PNG IHDR chunk (bytes 16..24).
pub fn parse_png_dimensions(png: &[u8]) -> Option<(u32, u32)> {
    if png.len() < 24 || &png[0..8] != b"\x89PNG\r\n\x1a\n" {
        return None;
    }
    let w = u32::from_be_bytes(png[16..20].try_into().ok()?);
    let h = u32::from_be_bytes(png[20..24].try_into().ok()?);
    Some((w, h))
}

async fn list_wayland_clipboard_types() -> Option<String> {
    if is_wayland() {
        if let Ok(out) = Command::new("wl-paste")
            .arg("--list-types")
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .output()
            .await
        {
            if out.status.success() {
                return String::from_utf8(out.stdout).ok();
            }
        }
    }
    if let Ok(out) = Command::new("xclip")
        .args(["-selection", "clipboard", "-t", "TARGETS", "-o"])
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .output()
        .await
    {
        if out.status.success() {
            return String::from_utf8(out.stdout).ok();
        }
    }
    // If only xsel is available on X11, assume plain text
    if !is_wayland() {
        return Some("text/plain".to_string());
    }
    None
}

async fn read_wayland_clipboard_text() -> Option<String> {
    if is_wayland() {
        if let Ok(out) = Command::new("wl-paste")
            .arg("--no-newline")
            .arg("--type")
            .arg("text/plain")
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .output()
            .await
        {
            if out.status.success() {
                return String::from_utf8(out.stdout).ok();
            }
        }
    }
    if let Ok(out) = Command::new("xclip")
        .args(["-selection", "clipboard", "-o"])
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .output()
        .await
    {
        if out.status.success() {
            return String::from_utf8(out.stdout).ok();
        }
    }
    if let Ok(out) = Command::new("xsel")
        .args(["--clipboard", "--output"])
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .output()
        .await
    {
        if out.status.success() {
            return String::from_utf8(out.stdout).ok();
        }
    }
    None
}

async fn read_wayland_clipboard_png() -> Option<Vec<u8>> {
    if is_wayland() {
        if let Ok(out) = Command::new("wl-paste")
            .arg("--type")
            .arg("image/png")
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .output()
            .await
        {
            if out.status.success() {
                return Some(out.stdout);
            }
        }
    }
    if let Ok(out) = Command::new("xclip")
        .args(["-selection", "clipboard", "-t", "image/png", "-o"])
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .output()
        .await
    {
        if out.status.success() {
            return Some(out.stdout);
        }
    }
    None
}

pub async fn notify_desktop(summary: &str, body: &str) {
    let _ = Command::new("notify-send")
        .arg("-a")
        .arg("O+ Connect")
        .arg(summary)
        .arg(body)
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .await;
}
