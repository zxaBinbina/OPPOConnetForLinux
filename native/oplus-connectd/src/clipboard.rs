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

#[path = "clipboard_session.rs"]
mod session;
pub(crate) use session::Permit;

const MAX_CLIPBOARD_IMAGE_BYTES: usize = 4 * 1024 * 1024;

#[cfg(test)]
pub(crate) fn tiny_png() -> Vec<u8> {
    hex::decode("89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de0000000c49444154789c63484c4a0600024e0127c0619e190000000049454e44ae426082").unwrap()
}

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
    ignored: bool,
}

impl Seen {
    fn ignore_offer(&mut self) {
        // Invalidate an in-flight screenshot even when the new clipboard is
        // private. Keep the previous hash to avoid echoing a local code.
        if !self.ignored {
            self.ignored = true;
            self.revision = self.revision.wrapping_add(1);
        }
    }

    fn record(&mut self, hash: [u8; 32]) -> bool {
        self.ignored = false;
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
    session: Arc<std::sync::OnceLock<session::Session>>,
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

pub type Change = (Permit, ClipboardItem);

#[derive(Clone, Copy, PartialEq, Eq)]
struct Preferences {
    enabled: bool,
    rich: bool,
    images: bool,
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
        images: enabled && cfg["imageClipboard"].as_bool() == Some(true),
    }
}

fn preferences() -> Preferences {
    let off = Preferences {
        enabled: false,
        rich: false,
        images: false,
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

async fn read(command: &mut Command, limit: usize) -> Option<Vec<u8>> {
    read_bounded(command, limit, false).await
}

async fn read_bounded(command: &mut Command, limit: usize, listing: bool) -> Option<Vec<u8>> {
    timeout(Duration::from_millis(900), async {
        let mut child = command
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .kill_on_drop(true)
            .spawn()
            .ok()?;
        let mut result = vec![];
        let mut output = child.stdout.take()?.take(limit as u64 + 1);
        let mut diagnostic = vec![];
        let mut errors = child.stderr.take()?.take(512);
        tokio::try_join!(
            output.read_to_end(&mut result),
            errors.read_to_end(&mut diagnostic)
        )
        .ok()?;
        if result.len() > limit {
            return None;
        }
        let status = child.wait().await.ok()?;
        if status.success() {
            return Some(result);
        }
        // wl-paste uses exit status 1 for both no selection and failures.
        // Only the former establishes an empty baseline. Never log offers.
        (listing
            && status.code() == Some(1)
            && result.is_empty()
            && diagnostic.trim_ascii() == b"Nothing is copied")
            .then(Vec::new)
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

    pub async fn permit(&self) -> Option<Permit> {
        self.session.get()?.permit().await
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
        if !valid_text(text) {
            return;
        }
        let Some(_guard) = local_guard() else {
            return;
        };
        let Some(permit) = self.permit().await else {
            return;
        };
        let mut seen = self.seen.lock().await;
        if self.permit().await != Some(permit) {
            return;
        }
        let html = html.filter(|_| permit.rich && is_wayland());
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
        if !formatted
            && (self.permit().await != Some(permit)
                || !write_clipboard_bytes(None, text.as_bytes(), false).await)
        {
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
        if let Some(permit) = self.permit().await.filter(|v| v.images) {
            self.set_image_if_current(png, None, permit).await;
        }
    }

    pub async fn revision(&self) -> u64 {
        self.seen.lock().await.revision
    }

    pub async fn set_image_if_current(&self, png: &[u8], revision: Option<u64>, permit: Permit) {
        let Some(_guard) = local_guard() else {
            return;
        };
        if !enabled() || !valid_image(png) {
            return;
        }
        let hash = Sha256::digest(png).into();
        let mut seen = self.seen.lock().await;
        if seen.last == Some(hash)
            || revision.is_some_and(|v| v != seen.revision)
            || self.permit().await != Some(permit)
        {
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
        tx: mpsc::Sender<Change>,
        peers: crate::SharedPeers,
        device: String,
    ) {
        if self
            .session
            .set(session::Session::new(peers, device))
            .is_err()
        {
            return;
        }
        self.watch(tx);
    }

    fn watch(&self, tx: mpsc::Sender<Change>) {
        let bridge = self.clone();
        tokio::spawn(async move {
            let mut previous = None;
            let mut tick = tokio::time::interval(Duration::from_millis(700));
            tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
            loop {
                tick.tick().await;
                if tx.is_closed() {
                    break;
                }
                let Some(stamp) = bridge.permit().await else {
                    previous = None;
                    continue;
                };
                let revision = bridge.seen.lock().await.revision;
                let Some(sample) = sample_current(stamp.rich, stamp.images).await else {
                    continue;
                };
                let mut seen = bridge.seen.lock().await;
                if revision != seen.revision || bridge.permit().await != Some(stamp) {
                    continue;
                }
                let seed = previous != Some(stamp);
                previous = Some(stamp);
                let Sample::Item(item) = sample else {
                    seen.ignore_offer();
                    continue;
                };
                let hash = item.fingerprint();
                if seed || seen.last == Some(hash) || tx.try_send((stamp, item)).is_ok() {
                    seen.record(hash);
                }
            }
        });
    }
}

fn sensitive(types: &str) -> bool {
    types.lines().any(|t| {
        matches!(
            t.split(';')
                .next()
                .unwrap_or_default()
                .trim()
                .to_ascii_lowercase()
                .as_str(),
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
    if png.len() > MAX_CLIPBOARD_IMAGE_BYTES
        || !parse_png_dimensions(png)
            .is_some_and(|(w, h)| w > 0 && h > 0 && w as u64 * h as u64 <= 24_000_000)
    {
        return false;
    }
    let mut data = &png[8..];
    let mut pixels = false;
    for index in 0..4096 {
        if data.len() < 12 {
            return false;
        }
        let len = u32::from_be_bytes(data[..4].try_into().unwrap()) as usize;
        if len > data.len() - 12 {
            return false;
        }
        let mut crc = flate2::Crc::new();
        crc.update(&data[4..8 + len]);
        if crc.sum().to_be_bytes() != data[8 + len..12 + len] {
            return false;
        }
        match &data[4..8] {
            b"IHDR" if index != 0 || len != 13 => return false,
            b"IDAT" if len > 0 => pixels = true,
            b"IEND" => return pixels && len == 0 && data.len() == 12,
            _ => {}
        }
        data = &data[12 + len..];
    }
    false
}

// None is an indeterminate read. A known empty or excluded selection is
// a valid baseline, so the very next ordinary copy can be forwarded.
enum Sample {
    Ignored,
    Item(ClipboardItem),
}

#[cfg(test)]
async fn read_current(rich: bool, images: bool) -> Option<ClipboardItem> {
    match sample_current(rich, images).await? {
        Sample::Ignored => None,
        Sample::Item(item) => Some(item),
    }
}

async fn sample_current(rich: bool, images: bool) -> Option<Sample> {
    let types = list_types().await?;
    if types.trim().is_empty() || sensitive(&types) {
        return Some(Sample::Ignored);
    }
    let item = if is_image_only_clipboard(&types) {
        if !images {
            return Some(Sample::Ignored);
        }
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
            return (list_types().await? == types).then_some(Sample::Ignored);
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
    (current == types && !sensitive(&current)).then_some(Sample::Item(item))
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
    if png.len() < 24 || &png[0..16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" {
        return None;
    }
    let w = u32::from_be_bytes(png[16..20].try_into().ok()?);
    let h = u32::from_be_bytes(png[20..24].try_into().ok()?);
    Some((w, h))
}

async fn list_types() -> Option<String> {
    let bytes = if is_wayland() {
        read_bounded(
            Command::new("wl-paste")
                .env("LC_ALL", "C")
                .arg("--list-types"),
            16384,
            true,
        )
        .await?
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
    if crate::share_privacy::suppressed() { return; }
    let _ = timeout(
        Duration::from_secs(2),
        Command::new("notify-send")
            .kill_on_drop(true)
            .arg("-a")
            .arg("O+ Connect")
            .arg(summary)
            .arg(body)
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status(),
    )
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
            "X-KDE-PasswordManagerHint; version=1",
            "text/uri-list;charset=utf-8",
            "x-special/gnome-copied-files",
            "text/uri-list",
        ] {
            assert!(sensitive(&format!("text/plain\n{kind}\ntext/html")));
        }
        assert!(!sensitive("text/plain\ntext/html\nUTF8_STRING\n"));
        let mut state = json!({"castScreenSettingMap":{"linux":{"peerClipboardOn":true}}});
        assert!(!prefs(&state).rich);
        assert!(!prefs(&state).images);
        state["castScreenSettingMap"]["linux"]["imageClipboard"] = json!(true);
        assert!(prefs(&state).images);
        state["castScreenSettingMap"]["linux"]["richClipboard"] = json!(true);
        assert!(prefs(&state).rich);
        state["castScreenSettingMap"]["linux"]["peerClipboardOn"] = json!(false);
        assert!(!prefs(&state).enabled && !prefs(&state).rich && !prefs(&state).images);
    }

    #[test]
    fn an_excluded_selection_invalidates_pending_pastes_only_once() {
        let mut state = Seen::default();
        state.ignore_offer();
        assert_eq!(state.revision, 1);
        state.ignore_offer();
        assert_eq!(state.revision, 1);
        let code = digest("1234", None);
        assert!(state.record(code));
        state.ignore_offer();
        assert_eq!(state.revision, 3);
        assert!(!state.record(code));
    }

    #[tokio::test]
    async fn a_listing_error_does_not_seed_the_clipboard() {
        for (msg, status, listing, empty) in [
            ("Nothing is copied", "1", true, true),
            ("Unexpected error", "1", true, false),
            ("Nothing is copied", "3", true, false),
            ("Nothing is copied", "1", false, false),
        ] {
            let result = read_bounded(
                Command::new("sh").args([
                    "-c",
                    r#"echo "$1" >&2 && exit "$2""#,
                    "fixture",
                    msg,
                    status,
                ]),
                256,
                listing,
            )
            .await;
            assert_eq!(result, empty.then(Vec::new));
        }
    }

    #[test]
    fn png_clipboard_requires_complete_chunks_and_valid_checksums() {
        let mut image = tiny_png();
        assert!(valid_image(&image));
        for i in 0..image.len() {
            assert!(!valid_image(&image[..i]));
        }
        image.push(0);
        assert!(!valid_image(&image));
        image.pop();
        image[45] ^= 1;
        assert!(!valid_image(&image));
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
        let ClipboardItem::Rich(t, h) = read_current(true, false).await.expect("Wayland read")
        else {
            panic!("HTML missing");
        };
        assert_eq!((t.as_str(), h.as_str()), (plain, rich));
        assert!(matches!(read_current(false,false).await,Some(ClipboardItem::Text(s)) if s==plain));
        let png = tiny_png();
        assert!(write_clipboard_bytes(Some("image/png"), &png, false).await);
        assert!(read_current(false, false).await.is_none());
        assert!(matches!(read_current(false,true).await,
            Some(ClipboardItem::Image{png_bytes,width:1,height:1}) if png_bytes==png));
        assert!(write_clipboard_bytes(None, b"synthetic", true).await);
        assert!(sensitive(&list_types().await.unwrap()));
        assert!(read_current(true, true).await.is_none());

        use std::sync::atomic::Ordering;
        let (_daemon, _server, bus, lock) = crate::test_desktop::isolated()
            .await
            .expect("fixture session bus");
        let dir = crate::paths::runtime_file("peers");
        let peers = crate::peers::Peers::new(dir);
        let id = "02AABBCCDDEE";
        let _phone = peers
            .register(id, "192.0.2.12".parse().unwrap(), false)
            .unwrap();
        let bridge = ClipboardBridge::new();
        assert!(bridge
            .session
            .set(session::Session::with_test_bus(peers, id.into(), bus))
            .is_ok());
        let (tx, mut rx) = mpsc::channel(1);
        assert!(write_clipboard_bytes(None, b"baseline", false).await);
        bridge.watch(tx);
        async fn await_seed(bridge: &ClipboardBridge, before: u64) {
            timeout(Duration::from_secs(5), async {
                while bridge.revision().await == before {
                    tokio::time::sleep(Duration::from_millis(50)).await;
                }
            })
            .await
            .expect("clipboard seed");
        }
        await_seed(&bridge, 0).await;
        assert!(rx.try_recv().is_err());
        assert!(write_clipboard_bytes(None, b"first change", false).await);
        let (permit, first) = timeout(Duration::from_secs(4), rx.recv())
            .await
            .unwrap()
            .unwrap();
        assert!(matches!(first,ClipboardItem::Text(t) if t=="first change"));
        let revision = bridge.revision().await;
        lock.store(true, Ordering::SeqCst);
        assert!(bridge.permit().await.is_none());
        assert!(write_clipboard_bytes(None, b"private while locked", false).await);
        bridge.set_text_from_phone("blocked mobile write").await;
        assert_eq!(read_text().await.as_deref(), Some("private while locked"));
        tokio::time::sleep(Duration::from_millis(850)).await;
        lock.store(false, Ordering::SeqCst);
        await_seed(&bridge, revision).await;
        assert_ne!(bridge.permit().await, Some(permit));
        assert!(rx.try_recv().is_err());
        bridge.set_text_from_phone("mobile write").await;
        assert_eq!(read_text().await.as_deref(), Some("mobile write"));
        tokio::time::sleep(Duration::from_millis(900)).await;
        assert!(rx.try_recv().is_err());
        assert!(write_clipboard_bytes(None, b"after unlock", false).await);
        let (_, last) = timeout(Duration::from_secs(4), rx.recv())
            .await
            .unwrap()
            .unwrap();
        assert!(matches!(last,ClipboardItem::Text(t) if t=="after unlock"));
        for empty in [true, false] {
            lock.store(true, Ordering::SeqCst);
            assert!(bridge.permit().await.is_none());
            let before = bridge.revision().await;
            if empty {
                assert!(Command::new("wl-copy")
                    .arg("--clear")
                    .status()
                    .await
                    .unwrap()
                    .success());
                assert!(list_types()
                    .await
                    .expect("empty Wayland clipboard")
                    .trim()
                    .is_empty());
            } else {
                assert!(write_clipboard_bytes(None, b"private", true).await);
            }
            lock.store(false, Ordering::SeqCst);
            await_seed(&bridge, before).await;
            assert!(rx.try_recv().is_err());
            let expected = if empty {
                "after empty"
            } else {
                "after private"
            };
            assert!(write_clipboard_bytes(None, expected.as_bytes(), false).await);
            let (_, item) = timeout(Duration::from_secs(4), rx.recv())
                .await
                .unwrap()
                .unwrap();
            assert!(matches!(item, ClipboardItem::Text(t) if t == expected));
        }
    }
}
