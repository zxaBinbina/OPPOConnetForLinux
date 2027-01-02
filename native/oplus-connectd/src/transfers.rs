//! OShare task bookkeeping. Task IDs originate in the desktop and are also
//! used on the wire. Each authenticated peer owns a separate book.
use crate::oshare_transfer::legacy_folder::Plan;
use anyhow::{bail, ensure, Result};
use serde::Deserialize;
use std::collections::HashMap;
use std::io::{self, Write};
use std::path::{Component, Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tokio::sync::watch;

#[derive(Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Request {
    pub id: String,
    pub device: String,
    pub op: String,
    pub path: String,
    #[serde(default)]
    pub target: String,
    #[serde(default)]
    pub folder: bool,
    #[serde(default)]
    pub verify_adb: bool,
    #[serde(default, alias = "source_guard")]
    pub edit_guard: Option<EditGuard>,
}

/// Local-only identity of an edited copy or reviewed desktop item. It never goes
/// into a phone request, the status JSON or the persistent history.
#[derive(Clone, Copy, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct EditGuard {
    selection: u64,
    dev: u64,
    ino: u64,
    ctime: (i64, i64),
    mtime: (i64, i64),
    size: u64,
    #[serde(default)]
    upload_folder: Option<bool>,
}

impl EditGuard {
    fn matches(self, st: &std::fs::Metadata) -> bool {
        use std::os::unix::fs::MetadataExt;
        let correct_type = match self.upload_folder {
            Some(true) => st.is_dir(),
            Some(false) => st.is_file(),
            None => st.is_file() && st.nlink() == 1,
        };
        correct_type
            && (st.dev(), st.ino(), st.len()) == (self.dev, self.ino, self.size)
            && (st.ctime(), st.ctime_nsec()) == self.ctime
            && (st.mtime(), st.mtime_nsec()) == self.mtime
    }
}

// One confirmation can cover the entire subtree. Match the shared-volume
// rules of phone_files.storage_path and never accept a volume as the item.
pub(crate) fn shared_item(path: &str) -> bool {
    let parts: Vec<_> = path.split('/').collect();
    let item = match parts.as_slice() {
        ["", "storage", "emulated", "0", rest @ ..] => rest,
        ["", "storage", volume, rest @ ..]
            if volume.len() == 9
                && volume.bytes().enumerate().all(|(i, b)| {
                    if i == 4 {
                        b == b'-'
                    } else {
                        b.is_ascii_hexdigit()
                    }
                }) =>
        {
            rest
        }
        _ => return false,
    };
    !item.is_empty()
        && !item
            .iter()
            .any(|p| matches!(*p, "" | "." | "..") || p.contains('\\'))
        && !matches!(item, [base, dir, ..] if base.eq_ignore_ascii_case("android")
            && (dir.eq_ignore_ascii_case("data") || dir.eq_ignore_ascii_case("obb")))
}

impl Request {
    pub fn validate(&self, peer: &str) -> Result<()> {
        ensure!(
            !peer.is_empty() && self.device.eq_ignore_ascii_case(peer),
            "wrong peer"
        );
        ensure!(
            (16..=19).contains(&self.id.len())
                && self.id.parse::<i64>().is_ok()
                && self.id.bytes().all(|b| b.is_ascii_digit()),
            "invalid transfer id"
        );
        let valid_path = |path: &str| {
            let p = Path::new(path);
            p.is_absolute()
                && p.file_name().is_some()
                && !path.contains(['\0', '\n', '\r'])
                && !p.components().any(|c| c == Component::ParentDir)
        };
        ensure!(valid_path(&self.path), "invalid path");
        if let Some(guard) = self.edit_guard {
            if guard.upload_folder.is_some() {
                ensure!(matches!(self.op.as_str(), "put" | "push")
                        && shared_item(&format!("{}/item", self.target)), "invalid reviewed upload");
            } else {
                ensure!(matches!(self.op.as_str(), "put_edit" | "push_edit")
                        && shared_item(&self.target), "invalid guarded edit");
            }
        }
        ensure!(!self.folder || matches!(self.op.as_str(), "get" | "get_album"), "invalid folder request");
        ensure!(!self.verify_adb || self.op == "get", "not a download");
        ensure!(
            !self.verify_adb || shared_item(&self.path),
            "invalid download item"
        );
        match self.op.as_str() {
            "push" if self.target.is_empty() => {}
            "push" | "push_edit" => {
                let destination = if self.op == "push" {
                    format!("{}/item", self.target)
                } else {
                    self.target.clone()
                };
                ensure!(valid_path(&self.target) && shared_item(&destination), "invalid phone destination");
            }
            "put" if self.target.is_empty() => {}
            "put" | "put_edit" => ensure!(
                valid_path(&self.target) && self.target.starts_with("/storage/"),
                "invalid destination"
            ),
            "get" => ensure!(self.target.is_empty(), "unexpected destination"),
            "get_album" => {
                ensure!(self.folder, "album must be saved as a folder");
                crate::oshare_transfer::legacy_folder::Album::validate(&self.path, &self.target)?;
            }
            _ => bail!("unrecognized transfer operation"),
        }
        Ok(())
    }
}

#[derive(Debug, Clone)]
pub struct Ticket(Arc<Inner>);

#[derive(Debug)]
struct Inner {
    id: String,
    device: String,
    output: PathBuf,
    verify_adb: bool,
    folder: bool,
    edit_guard: Option<EditGuard>,
    state: Mutex<Progress>,
    stopped: watch::Sender<bool>,
}

#[derive(Debug)]
struct Progress {
    phase: &'static str,
    total: u64,
    bytes: u64,
    per_file: HashMap<String, u64>,
    last: Instant,
    saved: Option<String>,
    folder_plan: Option<Plan>,
}

impl Ticket {
    #[cfg(test)]
    pub(crate) fn new(id: &str, device: &str, output: PathBuf) -> Self {
        Self::create(id, device, output, false, false, None)
    }

    #[cfg(test)]
    pub(crate) fn verified(id: &str, device: &str, output: PathBuf) -> Self {
        Self::create(id, device, output, true, false, None)
    }

    fn create(id: &str, device: &str, output: PathBuf, verify_adb: bool, folder: bool,
              edit_guard: Option<EditGuard>) -> Self {
        let t = Self(Arc::new(Inner {
            id: id.into(),
            device: device.into(),
            output,
            verify_adb,
            folder,
            edit_guard,
            state: Mutex::new(Progress {
                phase: "waiting",
                total: 0,
                bytes: 0,
                per_file: HashMap::new(),
                last: Instant::now(),
                saved: None,
                folder_plan: None,
            }),
            stopped: watch::channel(false).0,
        }));
        t.publish(&mut t.0.state.lock().unwrap());
        t
    }

    pub fn id(&self) -> &str {
        &self.0.id
    }

    pub fn accepts_selection(&self, selected: Option<u64>) -> bool {
        self.0.edit_guard.is_none_or(|g| selected == Some(g.selection))
    }

    pub fn check_edit_source(&self, st: &std::fs::Metadata) -> Result<()> {
        ensure!(self.0.edit_guard.is_none_or(|g| g.matches(st)), "local source changed");
        Ok(())
    }

    pub(crate) fn verify_adb(&self) -> bool {
        self.0.verify_adb && !self.stopped()
    }

    pub(crate) fn folder(&self) -> bool {
        self.0.folder
    }

    fn publish(&self, p: &mut Progress) {
        let data = serde_json::json!({
            "id": self.0.id, "device": self.0.device, "state": p.phase,
            "bytes": p.bytes, "total": p.total, "saved": p.saved,
        });
        if let Err(error) = crate::paths::write_private(&self.0.output, &data.to_string()) {
            tracing::warn!(%error, "Unable to publish transfer status");
        }
        p.last = Instant::now();
    }

    pub fn saved(&self) -> Option<String> {
        let p = self.0.state.lock().unwrap();
        (p.phase == "done").then(|| p.saved.clone()).flatten()
    }

    pub fn stopped(&self) -> bool {
        *self.0.stopped.borrow()
    }

    pub fn set_folder_plan(&self, plan: Plan) {
        let mut state = self.0.state.lock().unwrap();
        if !self.stopped() {
            state.folder_plan = Some(plan);
        }
    }

    pub fn take_folder_plan(&self) -> Option<Plan> {
        self.0.state.lock().unwrap().folder_plan.take()
    }

    pub async fn terminated(&self) {
        let mut rx = self.0.stopped.subscribe();
        let _ = rx.wait_for(|done| *done).await;
    }

    pub fn check(&self) -> io::Result<()> {
        if self.stopped() {
            return Err(io::Error::other("transfer stopped"));
        }
        Ok(())
    }

    pub fn set_total(&self, total: u64) {
        let mut p = self.0.state.lock().unwrap();
        if !self.stopped() {
            p.total = total;
            self.publish(&mut p);
        }
    }

    /// A retry or repeated HTTP GET for the same file must not double count.
    pub fn update(&self, file: &str, written: u64, awaiting_ack: bool) -> io::Result<()> {
        let mut p = self.0.state.lock().unwrap();
        self.check()?;
        let old = p.per_file.insert(file.to_owned(), written).unwrap_or(0);
        p.bytes = p.bytes.saturating_sub(old).saturating_add(written);
        let phase = if awaiting_ack && p.bytes >= p.total {
            "confirming"
        } else {
            "running"
        };
        if phase != p.phase || p.last.elapsed() >= Duration::from_millis(150) {
            p.phase = phase;
            self.publish(&mut p);
        }
        Ok(())
    }

    pub fn finish(&self, phase: &'static str, saved: Option<String>) {
        let mut p = self.0.state.lock().unwrap();
        if self.stopped() {
            return;
        }
        p.phase = phase;
        p.saved = saved;
        p.folder_plan = None;
        if phase == "done" {
            p.total = p.total.max(p.bytes);
            p.bytes = p.total;
        }
        self.publish(&mut p);
        self.0.stopped.send_replace(true);
    }
}

#[derive(Clone, Default)]
pub struct Book(Arc<Mutex<HashMap<String, Ticket>>>);

impl Book {
    pub fn register(&self, req: &Request, device: &str) -> Result<Ticket> {
        req.validate(device)?;
        let mut jobs = self.0.lock().unwrap();
        ensure!(!jobs.contains_key(&req.id), "duplicate transfer");
        if jobs.len() >= 256 {
            jobs.retain(|_, t| !t.stopped());
        }
        ensure!(jobs.len() < 256, "too many transfers");
        let output = crate::paths::runtime_file(&format!("transfer-{}.json", req.id));
        let t = Ticket::create(&req.id, device, output, req.verify_adb, req.folder, req.edit_guard);
        jobs.insert(req.id.clone(), t.clone());
        Ok(t)
    }

    pub fn find(&self, id: &str) -> Option<Ticket> {
        self.0.lock().unwrap().get(id).cloned()
    }

    pub fn stale_edits(&self, selection: Option<u64>) -> Vec<String> {
        self.0.lock().unwrap().values()
            .filter(|t| !t.accepts_selection(selection) && !t.stopped())
            .map(|t| t.id().to_owned()).collect()
    }

    pub fn close(&self) {
        for t in self.0.lock().unwrap().values() {
            t.finish("interrupted", None);
        }
    }
}

/// Report bytes accepted by the destination, including chunked HTTP bodies.
pub struct CountedWriter<W: Write> {
    pub writer: W,
    pub ticker: Option<(Ticket, String)>,
    pub bytes: u64,
}

impl<W: Write> Write for CountedWriter<W> {
    fn write(&mut self, data: &[u8]) -> io::Result<usize> {
        if let Some((t, _)) = &self.ticker {
            t.check()?;
        }
        let n = self.writer.write(data)?;
        self.bytes += n as u64;
        if let Some((t, key)) = &self.ticker {
            t.update(key, self.bytes, false)?;
        }
        Ok(n)
    }
    fn flush(&mut self) -> io::Result<()> {
        self.writer.flush()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn verified_item_is_a_single_shared_storage_path() {
        assert!(shared_item("/storage/emulated/0/DCIM/相机"));
        assert!(shared_item("/storage/2F8B-10a0/下载"));
        for invalid in [
            "/storage/emulated/0",
            "/storage/2F8B-10a0/",
            "/storage/2F8B-10XX/item",
            "/storage/emulated/0/Android/DATA/pkg",
            "/storage/0000-CDEF/Android/Obb",
            "/storage/emulated/0/a/../b",
            "/storage/emulated/0/a/./b",
            "/storage/emulated/0/a//b",
        ] {
            assert!(!shared_item(invalid));
        }
    }

    #[test]
    fn validate_peer_id_and_destination() {
        let mut r = Request {
            id: "1234567890123456789".into(),
            edit_guard: None,
            device: "AA".into(),
            folder: false,
            verify_adb: false,
            op: "put".into(),
            path: "/tmp/file".into(),
            target: "/storage/emulated/0".into(),
        };
        assert!(r.validate("aa").is_ok());
        r.verify_adb = true;
        assert!(r.validate("aa").is_err());
        r.verify_adb = false;
        assert!(r.validate("BB").is_err());
        r.target = "/storage/../escape".into();
        assert!(r.validate("AA").is_err());
        r.target.clear();
        r.id = "../invalid".into();
        assert!(r.validate("AA").is_err());
    }

    #[tokio::test]
    async fn accounting_cancellation_and_terminal_ack() {
        let output =
            std::env::temp_dir().join(format!("oshare-test-{}.json", rand::random::<u64>()));
        let t = Ticket::new("123", "AA", output.clone());
        let read = || {
            serde_json::from_slice::<serde_json::Value>(&std::fs::read(&output).unwrap()).unwrap()
        };
        t.set_total(10);
        t.update("a", 4, false).unwrap();
        t.update("a", 4, false).unwrap();
        t.update("b", 6, true).unwrap();
        assert_eq!(read()["bytes"], 10);
        assert_eq!(read()["state"], "confirming");
        t.finish("cancelled", None);
        t.terminated().await;
        let mut w = CountedWriter {
            writer: Vec::new(),
            ticker: Some((t.clone(), "x".into())),
            bytes: 0,
        };
        assert!(w.write_all(&[1]).is_err());
        assert!(w.writer.is_empty());
        t.finish("done", None);
        assert_eq!(read()["state"], "cancelled");
        std::fs::remove_file(output).unwrap();
    }
}
