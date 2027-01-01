use crate::clipboard_html::{self, valid_text, MAX_HTML, MAX_TEXT};
use sha2::{Digest, Sha256};
use std::fs::{File, OpenOptions};
use std::os::unix::fs::OpenOptionsExt;
use std::process::Stdio;
use std::sync::Arc;
use std::time::{Duration, SystemTime};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::process::Command;
use tokio::sync::{mpsc, Mutex};
use tokio::time::timeout;
use tracing::{info, warn};

const MAX_CLIPBOARD_IMAGE_BYTES: usize = 4 * 1024 * 1024;

pub enum ClipboardItem {
    Text(String),
    Rich(String, String),
    Image {
        png_bytes: Vec<u8>,
        width: u32,
        height: u32,
    },
}

fn digest(text: &str, html: Option<&str>) -> [u8; 32] {
    let mut hash = Sha256::new();
    hash.update(b"text\0");
    hash.update(text.as_bytes());
    hash.update([0u8]);
    if let Some(value) = html {
        hash.update(value.as_bytes());
    }
    hash.finalize().into()
}

impl ClipboardItem {
    fn fingerprint(&self) -> [u8; 32] {
        match self {
            Self::Text(t) => digest(t, None),
            Self::Rich(t, h) => digest(t, Some(h)),
            Self::Image { png_bytes, .. } => Sha256::digest(png_bytes).into(),
        }
    }
}

#[derive(Default)]
struct Seen {
    last: Option<[u8; 32]>,
    revision: u64,
}

impl Seen {
    fn record(&mut self, hash: [u8; 32]) -> bool {
        let changed = self.last != Some(hash);
        self.last = Some(hash);
        if changed {
            self.revision = self.revision.wrapping_add(1);
        }
        changed
    }
}

#[derive(Clone, Default)]
pub struct ClipboardBridge {
    seen: Arc<Mutex<Seen>>,
}

fn is_wayland() -> bool {
    std::env::var_os("WAYLAND_DISPLAY").is_some()
}

// The separate remote desktop worker holds an exclusive lock during
// clipboard sharing. Its mtime also invalidates changes queued across a
// short remote session entirely between two watcher polls.
fn local_guard() -> Option<File> {
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW)
        .open(crate::paths::runtime_file("remote-clipboard.lock"))
        .ok()?;
    file.try_lock_shared().ok()?;
    Some(file)
}

pub fn local_generation() -> Option<SystemTime> {
    local_guard()?.metadata().ok()?.modified().ok()
}

pub type Change = (u64, SystemTime, ClipboardItem);

#[derive(Clone, Copy, PartialEq, Eq)]
struct Preferences {
    enabled: bool,
    rich: bool,
}

fn prefs(settings: &serde_json::Value) -> Preferences {
    let map = &settings["castScreenSettingMap"];
    let cfg = map
        .get("linux")
        .or_else(|| map.as_object()?.values().next())
        .unwrap_or(&serde_json::Value::Null);
    let enabled = cfg["peerClipboardOn"]
        .as_bool()
        .unwrap_or_else(|| cfg["clipboardSyncAbility"].as_i64() != Some(0));
    Preferences {
        enabled,
        rich: enabled && cfg["richClipboard"].as_bool() == Some(true),
    }
}

fn preferences() -> Preferences {
    let off = Preferences {
        enabled: false,
        rich: false,
    };
    match std::fs::read(crate::paths::preferences_path()) {
        Ok(bytes) => serde_json::from_slice::<serde_json::Value>(&bytes)
            .map(|v| prefs(&v))
            .unwrap_or(off),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => prefs(&serde_json::Value::Null),
        Err(_) => off,
    }
}

pub fn enabled() -> bool {
    preferences().enabled
}
pub fn rich_enabled() -> bool {
    preferences().rich
}

async fn read(command: &mut Command, limit: usize) -> Option<Vec<u8>> {
    timeout(Duration::from_millis(900), async {
        let mut child = command
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .kill_on_drop(true)
            .spawn()
            .ok()?;
        let mut result = vec![];
        child
            .stdout
            .take()?
            .take(limit as u64 + 1)
            .read_to_end(&mut result)
            .await
            .ok()?;
        if result.len() > limit || !child.wait().await.ok()?.success() {
            return None;
        }
        Some(result)
    })
    .await
    .ok()
    .flatten()
}

async fn write(command: &mut Command, bytes: &[u8]) -> bool {
    timeout(Duration::from_secs(2), async {
        let Ok(mut child) = command
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .kill_on_drop(true)
            .spawn()
        else {
            return false;
        };
        let Some(mut stream) = child.stdin.take() else {
            return false;
        };
        if stream.write_all(bytes).await.is_err() {
            return false;
        }
        drop(stream);
        child.wait().await.is_ok_and(|v| v.success())
    })
    .await
    .unwrap_or(false)
}

async fn write_clipboard_bytes(mime: Option<&str>, bytes: &[u8], sensitive: bool) -> bool {
    if is_wayland() {
        let mut writer = Command::new("wl-copy");
        if sensitive {
            writer.arg("--sensitive");
        }
        return write(
            writer.args(["--type", mime.unwrap_or("text/plain;charset=utf-8")]),
            bytes,
        )
        .await;
    }
    let mut writer = Command::new("xclip");
    writer.args(["-selection", "clipboard", "-i"]);
    if sensitive {
        writer.args(["-loops", "1"]);
    }
    if let Some(format) = mime {
        writer.args(["-t", format]);
    }
    if write(&mut writer, bytes).await {
        return true;
    }
    mime.is_none()
        && !sensitive
        && write(Command::new("xsel").args(["--clipboard", "--input"]), bytes).await
}

impl ClipboardBridge {
    pub fn new() -> Self {
        Self::default()
    }

    pub async fn copy_code(&self, code: &str) -> bool {
        let Some(_guard) = local_guard() else {
            return false;
        };
        let mut seen = self.seen.lock().await;
        if !write_clipboard_bytes(None, code.as_bytes(), true).await {
            return false;
        }
        seen.record(digest(code, None));
        true
    }

    pub async fn set_text_from_phone(&self, text: &str) {
        self.put_text(text, None).await;
    }

    pub async fn set_rich_from_phone(&self, text: &str, html: &str) {
        self.put_text(text, Some(html)).await;
    }

    async fn put_text(&self, text: &str, html: Option<&str>) {
        let Some(_guard) = local_guard() else {
            return;
        };
        let settings = preferences();
        if !settings.enabled || !valid_text(text) {
            return;
        }
        let mut seen = self.seen.lock().await;
        let html = html.filter(|_| settings.rich && is_wayland());
        if seen.last == Some(digest(text, html)) {
            return;
        }
        let formatted = if let Some(html) = html {
            let (t, h) = (text.to_owned(), html.to_owned());
            tokio::task::spawn_blocking(move || clipboard_html::copy_multi(t, h))
                .await
                .unwrap_or(false)
        } else {
            false
        };
        if !formatted && !write_clipboard_bytes(None, text.as_bytes(), false).await {
            warn!("Unable to set local clipboard text");
            return;
        }
        seen.record(digest(text, html.filter(|_| formatted)));
        drop(seen);
        info!(
            "Clipboard from mobile device ({} bytes, formatted={formatted})",
            text.len()
        );
        notify_desktop(
            "OPPO 互联",
            if formatted {
                "已同步设备上的富文本"
            } else {
                "已同步设备上的文字"
            },
        )
        .await;
    }

    pub async fn set_image_from_phone(&self, png: &[u8]) {
        self.set_image_if_current(png, None).await;
    }

    pub async fn revision(&self) -> u64 {
        self.seen.lock().await.revision
    }

    pub async fn set_image_if_current(&self, png: &[u8], revision: Option<u64>) {
        let Some(_guard) = local_guard() else {
            return;
        };
        if !enabled() || !valid_image(png) {
            return;
        }
        let hash = Sha256::digest(png).into();
        let mut seen = self.seen.lock().await;
        if seen.last == Some(hash) || revision.is_some_and(|v| v != seen.revision) {
            return;
        }
        if !write_clipboard_bytes(Some("image/png"), png, false).await {
            warn!("Unable to set local clipboard image");
            return;
        }
        seen.record(hash);
        drop(seen);
        info!("Clipboard from mobile device ({} bytes, PNG)", png.len());
        notify_desktop("OPPO 互联", "已同步设备上的图片").await;
    }

    pub fn spawn_watcher(
        &self,
        tx: mpsc::UnboundedSender<Change>,
        peers: crate::SharedPeers,
        device: String,
    ) {
        let state = self.seen.clone();
        tokio::spawn(async move {
            let mut previous = None;
            let mut tick = tokio::time::interval(Duration::from_millis(700));
            tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
            loop {
                tick.tick().await;
                if tx.is_closed() {
                    break;
                }
                let settings = preferences();
                let Some(epoch) = peers.selected(&device).filter(|_| settings.enabled) else {
                    previous = None;
                    continue;
                };
                let Some(generation) = local_generation() else {
                    previous = None;
                    continue;
                };
                let revision = state.lock().await.revision;
                let Some(item) = read_current(settings.rich).await else {
                    continue;
                };
                let mut seen = state.lock().await;
                if revision != seen.revision
                    || peers.selected(&device) != Some(epoch)
                    || settings != preferences()
                    || local_generation() != Some(generation)
                {
                    continue;
                }
                let stamp = (epoch, generation, settings.rich);
                let seed = previous != Some(stamp);
                previous = Some(stamp);
                if !seen.record(item.fingerprint()) || seed {
                    continue;
                }
                if tx.send((epoch, generation, item)).is_err() {
                    break;
                }
            }
        });
    }
}

fn sensitive(types: &str) -> bool {
    types.lines().any(|t| {
        matches!(
            t.trim().to_ascii_lowercase().as_str(),
            "x-kde-passwordmanagerhint"
                | "application/x-kde-cutselection"
                | "text/uri-list"
                | "x-special/gnome-copied-files"
                | "application/x-keepassxc"
                | "application/x-kde-passwordmanagerhint"
        )
    })
}

pub fn valid_image(png: &[u8]) -> bool {
    png.len() <= MAX_CLIPBOARD_IMAGE_BYTES
        && parse_png_dimensions(png)
            .is_some_and(|(w, h)| w != 0 && h != 0 && w as u64 * h as u64 <= 24_000_000)
}

async fn read_current(rich: bool) -> Option<ClipboardItem> {
    let types = list_types().await?;
    if sensitive(&types) {
        return None;
    }
    let item = if is_image_only_clipboard(&types) {
        let png = read_mime("image/png", MAX_CLIPBOARD_IMAGE_BYTES).await?;
        if !valid_image(&png) {
            return None;
        }
        let (width, height) = parse_png_dimensions(&png)?;
        ClipboardItem::Image {
            png_bytes: png,
            width,
            height,
        }
    } else {
        let text = read_text().await?;
        if !valid_text(&text) {
            return None;
        }
        let html = if rich
            && types
                .lines()
                .any(|s| s.trim().split(';').next() == Some("text/html"))
        {
            let value = read_mime("text/html", MAX_HTML)
                .await
                .and_then(|v| String::from_utf8(v).ok());
            // Two reads can straddle a clipboard change. Send neither item in that case.
            if read_text().await.as_deref() != Some(&text) {
                return None;
            }
            value
                .as_deref()
                .and_then(clipboard_html::clean)
                .filter(|(_, t)| clipboard_html::same(&text, t))
                .map(|(h, _)| h)
        } else {
            None
        };
        match html {
            Some(h) => ClipboardItem::Rich(text, h),
            None => ClipboardItem::Text(text),
        }
    };
    let current = list_types().await?;
    (current == types && !sensitive(&current)).then_some(item)
}

fn is_image_only_clipboard(types: &str) -> bool {
    let has_png = types.lines().any(|l| l.trim() == "image/png");
    let has_text = types.lines().any(|l| {
        matches!(
            l.trim(),
            "text/plain" | "text/plain;charset=utf-8" | "UTF8_STRING"
        )
    });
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

async fn list_types() -> Option<String> {
    let bytes = if is_wayland() {
        read(Command::new("wl-paste").arg("--list-types"), 16384).await?
    } else if let Some(bytes) = read(
        Command::new("xclip").args(["-selection", "clipboard", "-t", "TARGETS", "-o"]),
        16384,
    )
    .await
    {
        bytes
    } else {
        return Some("text/plain".into());
    };
    String::from_utf8(bytes).ok()
}

async fn read_mime(mime: &str, limit: usize) -> Option<Vec<u8>> {
    if is_wayland() {
        read(
            Command::new("wl-paste").args(["--no-newline", "--type", mime]),
            limit,
        )
        .await
    } else {
        read(
            Command::new("xclip").args(["-selection", "clipboard", "-o", "-t", mime]),
            limit,
        )
        .await
    }
}

async fn read_text() -> Option<String> {
    let bytes = if is_wayland() {
        read_mime("text/plain", MAX_TEXT).await?
    } else if let Some(bytes) = read(
        Command::new("xclip").args(["-selection", "clipboard", "-o"]),
        MAX_TEXT,
    )
    .await
    {
        bytes
    } else {
        read(
            Command::new("xsel").args(["--clipboard", "--output"]),
            MAX_TEXT,
        )
        .await?
    };
    String::from_utf8(bytes).ok()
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

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn no_sensitive_or_file_lists_and_rich_requires_opt_in() {
        for kind in [
            "x-kde-passwordManagerHint",
            "x-special/gnome-copied-files",
            "text/uri-list",
        ] {
            assert!(sensitive(&format!("text/plain\n{kind}\ntext/html")));
        }
        assert!(!sensitive("text/plain\ntext/html\nUTF8_STRING\n"));
        let mut state = json!({"castScreenSettingMap":{"linux":{"peerClipboardOn":true}}});
        assert!(!prefs(&state).rich);
        state["castScreenSettingMap"]["linux"]["richClipboard"] = json!(true);
        assert!(prefs(&state).rich);
        state["castScreenSettingMap"]["linux"]["peerClipboardOn"] = json!(false);
        assert!(!prefs(&state).enabled && !prefs(&state).rich);
    }

    #[test]
    fn clipboard_hash_tracks_format_changes_and_suppresses_echoes() {
        let mut state = Seen::default();
        let a = digest("one", None);
        let b = digest("one", Some("<b>one</b>"));
        assert!(state.record(a));
        assert!(!state.record(a));
        assert!(state.record(b));
        assert!(!state.record(b));
        assert!(state.record(a));
    }

    #[tokio::test]
    #[ignore = "requires an isolated KWin session and synthetic clipboard"]
    async fn wayland_rich_clipboard_fixture() {
        assert_eq!(
            std::env::var("OPPO_TEST_PRIVATE_WAYLAND").as_deref(),
            Ok("yes")
        );
        assert_eq!(
            std::env::var("WAYLAND_DISPLAY").as_deref(),
            Ok("test-wayland")
        );
        assert!(std::env::var("XDG_RUNTIME_DIR")
            .unwrap()
            .contains("/fixture."));
        let plain = "第一行\n样本 & 第二行";
        let rich = "<p>第一行</p><b>样本 &amp; 第二行</b>";
        assert!(clipboard_html::copy_multi(
            plain.to_string(),
            rich.to_string()
        ));
        tokio::time::sleep(Duration::from_millis(150)).await;
        let ClipboardItem::Rich(t, h) = read_current(true).await.expect("Wayland read") else {
            panic!("HTML missing");
        };
        assert_eq!((t.as_str(), h.as_str()), (plain, rich));
        assert!(matches!(read_current(false).await,Some(ClipboardItem::Text(s)) if s==plain));
        assert!(write_clipboard_bytes(None, b"synthetic", true).await);
        assert!(sensitive(&list_types().await.unwrap()));
        assert!(read_current(true).await.is_none());
    }
}
