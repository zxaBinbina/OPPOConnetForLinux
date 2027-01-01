//! OShareTransferSDK FolderStreamProtocol, file manager v2000 and later.
//! Body after HTTP chunk decoding: LE u32 JSON byte length, UTF-8 manifest,
//! then a LE u64 fileIndex and exactly s bytes for each file (including empty
//! files). Directories exist only in the manifest. Never infer an archive
//! from its extension: Windows also calls these streams "files.zip".
use super::{Ticket, IO_BUF_SIZE};
use anyhow::{ensure, Result};
use serde::{Deserialize, Serialize};
use std::collections::{HashMap, HashSet};
use std::fs::{self, File, OpenOptions};
use std::io::{self, BufWriter, Write};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use tokio::io::{AsyncReadExt, AsyncWrite, AsyncWriteExt};

const MAX_MANIFEST: usize = 16 * 1024 * 1024;
const MAX_ENTRIES: usize = 100_000;

#[derive(Serialize, Deserialize, Debug)]
struct Entry {
    t: u8,
    p: String,
    s: u64,
    #[serde(rename = "fileIndex", skip_serializing_if = "Option::is_none")]
    index: Option<u64>,
}

#[derive(Serialize, Deserialize)]
struct Manifest {
    entries: Vec<Entry>,
}

fn safe(path: &str) -> bool {
    !path.is_empty()
        && path.len() <= 4096
        && !path.contains(['\\', '\0', '\n', '\r'])
        && path.split('/').count() <= 128
        && path
            .split('/')
            .all(|part| !matches!(part, "" | "." | "..") && part.len() <= 255)
}

#[derive(Debug, Clone, Copy, Default, PartialEq)]
pub(super) struct Stamp {
    dev: u64,
    ino: u64,
    pub(super) size: u64,
    modified: (i64, i64),
    changed: (i64, i64),
}

impl From<&fs::Metadata> for Stamp {
    fn from(st: &fs::Metadata) -> Self {
        Self {
            dev: st.dev(),
            ino: st.ino(),
            size: st.len(),
            modified: (st.mtime(), st.mtime_nsec()),
            changed: (st.ctime(), st.ctime_nsec()),
        }
    }
}

impl Stamp {
    pub(super) fn open(self, path: &Path) -> Result<File> {
        // A path can be exchanged between queuing and the phone's HTTP GET.
        // Validate the opened descriptor, never reopen a checked filename.
        let file = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(path)?;
        let st = file.metadata()?;
        ensure!(
            st.is_file() && Self::from(&st) == self,
            "upload source changed"
        );
        Ok(file)
    }
}

#[derive(Debug)]
pub(super) struct Folder {
    prefix: Vec<u8>,
    pub(super) files: Vec<(PathBuf, Stamp)>,
    pub size: u64,
}

impl Folder {
    pub fn collect(root: &Path, ticket: Option<&Ticket>) -> Result<Self> {
        let mut entries = Vec::new();
        let mut files = Vec::new();
        let mut size = 0u64;
        let mut pending = vec![root.to_owned()];
        let mut estimated = 0usize;
        let root_stat = fs::symlink_metadata(root)?;
        ensure!(root_stat.is_dir(), "not a directory");
        while let Some(dir) = pending.pop() {
            if let Some(t) = ticket {
                t.check()?;
            }
            let directory = OpenOptions::new()
                .read(true)
                .custom_flags(libc::O_NOFOLLOW | libc::O_DIRECTORY)
                .open(&dir)?;
            let stat = directory.metadata()?;
            ensure!(
                stat.dev() == root_stat.dev() && dir.canonicalize()? == dir,
                "directory changed"
            );
            // Pin the directory while enumerating to avoid following moved links.
            use std::os::fd::AsRawFd;
            let current = PathBuf::from(format!("/proc/self/fd/{}", directory.as_raw_fd()));
            let mut children = Vec::new();
            for child in fs::read_dir(&current)? {
                if let Some(t) = ticket {
                    t.check()?;
                }
                ensure!(
                    children.len() + entries.len() < MAX_ENTRIES,
                    "too many entries"
                );
                children.push(child?.file_name());
            }
            children.sort();
            for name in children {
                if let Some(t) = ticket {
                    t.check()?;
                }
                let meta = fs::symlink_metadata(current.join(&name))?;
                if !(meta.is_file() || meta.is_dir()) || meta.dev() != root_stat.dev() {
                    continue;
                }
                let path = dir.join(name);
                let p = path
                    .strip_prefix(root)?
                    .to_str()
                    .ok_or_else(|| anyhow::anyhow!("invalid filename"))?
                    .to_owned();
                ensure!(safe(&p), "invalid folder entry");
                estimated += p.len() + 32;
                ensure!(estimated <= MAX_MANIFEST, "manifest too large");
                if meta.is_dir() {
                    entries.push(Entry {
                        t: 0,
                        p,
                        s: 0,
                        index: None,
                    });
                    pending.push(path);
                } else {
                    size = size
                        .checked_add(meta.len())
                        .ok_or_else(|| anyhow::anyhow!("folder too large"))?;
                    entries.push(Entry {
                        t: 1,
                        p,
                        s: meta.len(),
                        index: Some(files.len() as u64),
                    });
                    files.push((path, Stamp::from(&meta)));
                }
            }
        }
        let mut prefix = vec![0; 4];
        serde_json::to_writer(&mut prefix, &Manifest { entries })?;
        let len = prefix.len() - 4;
        ensure!(len <= MAX_MANIFEST, "manifest too large");
        prefix[..4].copy_from_slice(&(len as u32).to_le_bytes());
        Ok(Self {
            prefix,
            files,
            size,
        })
    }

    pub async fn send<W: AsyncWrite + Unpin>(
        &self,
        socket: &mut W,
        ticket: Option<&Ticket>,
        key: &str,
    ) -> Result<()> {
        socket.write_all(b"HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nTransfer-Encoding: chunked\r\nOshare-Transfer-Type: folder-stream\r\nConnection: close\r\n\r\n").await?;
        let mut sent = 0u64;
        for block in self.prefix.chunks(IO_BUF_SIZE) {
            if let Some(t) = ticket {
                t.check()?;
            }
            chunk(socket, block).await?;
        }
        let mut buf = vec![0u8; IO_BUF_SIZE];
        for (id, (path, stamp)) in self.files.iter().enumerate() {
            if let Some(t) = ticket {
                t.check()?;
            }
            let mut file = tokio::fs::File::from_std(stamp.open(path)?);
            chunk(socket, &(id as u64).to_le_bytes()).await?;
            let mut left = stamp.size;
            while left > 0 {
                if let Some(t) = ticket {
                    t.check()?;
                }
                let len = left.min(IO_BUF_SIZE as u64) as usize;
                file.read_exact(&mut buf[..len]).await?;
                chunk(socket, &buf[..len]).await?;
                left -= len as u64;
                sent += len as u64;
                if let Some(t) = ticket {
                    t.update(key, sent, false)?;
                }
            }
            ensure!(
                Stamp::from(&file.metadata().await?) == *stamp,
                "folder source changed"
            );
        }
        socket.write_all(b"0\r\n\r\n").await?;
        socket.flush().await?;
        if let Some(t) = ticket {
            t.update(key, sent, true)?;
        }
        Ok(())
    }
}

async fn chunk<W: AsyncWrite + Unpin>(socket: &mut W, block: &[u8]) -> io::Result<()> {
    socket
        .write_all(format!("{:X}\r\n", block.len()).as_bytes())
        .await?;
    socket.write_all(block).await?;
    socket.write_all(b"\r\n").await
}

fn invalid() -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, "invalid OShare folder stream")
}

/// Incremental decoder. Only the bounded manifest and the current file buffer
/// are held in memory. All files live under a fresh 0700 staging directory.
pub(super) struct Decoder {
    root: PathBuf,
    ticker: Option<(Ticket, String)>,
    header: Vec<u8>,
    manifest_len: Option<usize>,
    ready: bool,
    pending: HashMap<u64, (PathBuf, u64)>,
    current: Option<(BufWriter<File>, u64)>,
    size: u64,
}

impl Decoder {
    pub fn new(root: PathBuf, ticker: Option<(Ticket, String)>) -> io::Result<Self> {
        fs::create_dir(&root)?;
        Ok(Self {
            root,
            ticker,
            header: Vec::new(),
            manifest_len: None,
            ready: false,
            pending: HashMap::new(),
            current: None,
            size: 0,
        })
    }

    fn manifest(&mut self) -> io::Result<()> {
        let manifest: Manifest = serde_json::from_slice(&self.header).map_err(|_| invalid())?;
        if manifest.entries.len() > MAX_ENTRIES {
            return Err(invalid());
        }
        let mut seen = HashSet::new();
        let mut total = 0u64;
        for entry in manifest.entries {
            if let Some((ticket, _)) = &self.ticker {
                ticket.check()?;
            }
            if !safe(&entry.p) || !seen.insert(entry.p.clone()) {
                return Err(invalid());
            }
            let path = self.root.join(entry.p);
            match entry.t {
                0 if entry.s == 0 => fs::create_dir_all(path)?,
                1 => {
                    let index = entry.index.unwrap_or(self.pending.len() as u64);
                    total = total.checked_add(entry.s).ok_or_else(invalid)?;
                    if self.pending.insert(index, (path, entry.s)).is_some() {
                        return Err(invalid());
                    }
                }
                _ => return Err(invalid()),
            }
        }
        self.ready = true;
        self.header = Vec::with_capacity(8);
        Ok(())
    }

    pub fn finish(self) -> io::Result<u64> {
        if !self.ready
            || self.current.is_some()
            || !self.header.is_empty()
            || !self.pending.is_empty()
        {
            return Err(invalid());
        }
        Ok(self.size)
    }
}

impl Write for Decoder {
    fn write(&mut self, mut data: &[u8]) -> io::Result<usize> {
        let original = data.len();
        while !data.is_empty() {
            if let Some((t, _)) = &self.ticker {
                t.check()?;
            }
            if let Some((file, left)) = self.current.as_mut() {
                let n = (*left).min(data.len() as u64) as usize;
                file.write_all(&data[..n])?;
                data = &data[n..];
                self.size += n as u64;
                *left -= n as u64;
                if *left == 0 {
                    file.flush()?;
                    self.current = None;
                }
                if let Some((t, key)) = &self.ticker {
                    t.update(key, self.size, false)?;
                }
                continue;
            }
            let need = if self.ready {
                8
            } else {
                self.manifest_len.unwrap_or(4)
            };
            let n = (need - self.header.len()).min(data.len());
            self.header.extend_from_slice(&data[..n]);
            data = &data[n..];
            if self.header.len() != need {
                continue;
            }
            if self.ready {
                let index = u64::from_le_bytes(self.header[..].try_into().unwrap());
                self.header.clear();
                let (path, size) = self.pending.remove(&index).ok_or_else(invalid)?;
                fs::create_dir_all(path.parent().ok_or_else(invalid)?)?;
                let file = File::create_new(path)?;
                if size > 0 {
                    self.current = Some((BufWriter::with_capacity(IO_BUF_SIZE, file), size));
                }
            } else if self.manifest_len.is_some() {
                self.manifest()?;
            } else {
                let n = u32::from_le_bytes(self.header[..].try_into().unwrap()) as usize;
                if !(1..=MAX_MANIFEST).contains(&n) {
                    return Err(invalid());
                }
                self.manifest_len = Some(n);
                self.header.clear();
            }
        }
        Ok(original)
    }
    fn flush(&mut self) -> io::Result<()> {
        if let Some((file, _)) = self.current.as_mut() {
            file.flush()?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::super::DownloadStage;
    use super::*;
    use serde_json::json;
    use std::io::Write;

    fn sample(entries: serde_json::Value) -> Vec<u8> {
        let raw = serde_json::to_vec(&json!({"entries":entries})).unwrap();
        let mut body = (raw.len() as u32).to_le_bytes().to_vec();
        body.extend(raw);
        body
    }

    #[test]
    fn folder_stream_fragmented_out_of_order_and_empty() -> Result<()> {
        let stage = DownloadStage::new(&std::env::temp_dir())?;
        let root = stage.0.join("entries");
        let mut reader = Decoder::new(root.clone(), None)?;
        let mut body = sample(json!([
            {"t":0,"p":"相册/空目录","s":0},
            {"t":1,"p":"相册/1.txt","s":3,"fileIndex":0},
            {"t":1,"p":"2.jpg","s":4,"fileIndex":7},
            {"t":1,"p":"zero","s":0,"fileIndex":1}
        ]));
        for (i, data) in [(7u64, "abcd"), (1, ""), (0, "xyz")] {
            body.extend(i.to_le_bytes());
            body.extend(data.as_bytes());
        }
        for byte in body {
            reader.write_all(&[byte])?;
        }
        assert_eq!(reader.finish()?, 7);
        assert!(root.join("相册/空目录").is_dir());
        assert_eq!(fs::read(root.join("相册/1.txt"))?, b"xyz");
        assert_eq!(fs::read(root.join("2.jpg"))?, b"abcd");
        assert_eq!(fs::metadata(root.join("zero"))?.len(), 0);
        Ok(())
    }

    #[test]
    fn folder_stream_rejects_incomplete_ambiguous_and_escaping_entries() -> Result<()> {
        let one = json!({"t":1,"p":"note","s":1,"fileIndex":3});
        let mut duplicate = one.clone();
        duplicate["p"] = "other".into();
        let mut invalid = vec![
            sample(json!([one, duplicate])),
            sample(json!([one, one])),
            sample(json!([{"t":0,"p":"../out","s":0}])),
            sample(json!([{"t":0,"p":"/absolute","s":0}])),
            sample(json!([{"t":1,"p":"dir\\..\\name","s":0}])),
            sample(json!([{"t":2,"p":"unknown","s":0}])),
            sample(json!([one])),
            u32::MAX.to_le_bytes().to_vec(),
        ];
        for (index, data) in [(3u64, ""), (2u64, "x"), (3u64, "extra")] {
            let mut body = sample(json!([one]));
            body.extend(index.to_le_bytes());
            body.extend(data.as_bytes());
            invalid.push(body);
        }
        for body in invalid {
            let stage = DownloadStage::new(&std::env::temp_dir())?;
            let mut reader = Decoder::new(stage.0.join("entries"), None)?;
            assert!(reader
                .write_all(&body)
                .and_then(|_| reader.finish())
                .is_err());
            assert!(!stage.0.join("out").exists());
        }
        Ok(())
    }

    #[test]
    fn replacing_same_sized_upload_invalidates_source() -> Result<()> {
        let stage = DownloadStage::new(&std::env::temp_dir())?;
        let source = stage.0.join("file");
        fs::write(&source, b"old")?;
        let stamp = Stamp::from(&fs::metadata(&source)?);
        assert!(stamp.open(&source).is_ok());
        fs::write(stage.0.join("new"), b"new")?;
        fs::rename(stage.0.join("new"), &source)?;
        assert!(stamp.open(&source).is_err());
        Ok(())
    }
}
