//! Translate a player's ordinary HTTP byte ranges to the Android preview
//! service, which takes *only* bytes=N- and returns 1,025 bytes at offset
//! zero or at most 5 MiB elsewhere. One ephemeral loopback URL per dialog.
use crate::{oshare::OShareInitInfo, oshare_transfer::build_mtls_config};
use anyhow::{bail, ensure, Context, Result};
use bytes::{Bytes, BytesMut};
use rustls::pki_types::ServerName;
use std::{
    collections::VecDeque,
    net::{IpAddr, SocketAddr},
    sync::Arc,
    time::Duration,
};
use tokio::{
    io::{AsyncRead, AsyncReadExt, AsyncWriteExt},
    net::{TcpListener, TcpStream},
    sync::Mutex,
    task::JoinSet,
    time::timeout,
};
use tokio_rustls::TlsConnector;

const BLOCK: u64 = 5 * 1024 * 1024;
const HEADER: usize = 16384;
const IO: Duration = Duration::from_secs(12);

struct Source {
    address: SocketAddr,
    tls: TlsConnector,
    id: String,
    size: u64,
}

struct Slice {
    start: u64,
    data: Bytes,
}

async fn header(stream: &mut (impl AsyncRead + Unpin)) -> Result<BytesMut> {
    let mut buf = BytesMut::with_capacity(4096);
    loop {
        let scan = buf.len().saturating_sub(3);
        ensure!(stream.read_buf(&mut buf).await? > 0);
        ensure!(buf.len() <= HEADER);
        if buf[scan..].windows(4).any(|v| v == b"\r\n\r\n") {
            return Ok(buf);
        }
    }
}

fn single<'a>(headers: &[httparse::Header<'a>], key: &str) -> Result<Option<&'a str>> {
    let mut entries = headers.iter().filter(|h| h.name.eq_ignore_ascii_case(key));
    let entry = entries.next();
    ensure!(entries.next().is_none());
    Ok(entry
        .map(|header| std::str::from_utf8(header.value))
        .transpose()?)
}

fn number(text: &str) -> Result<u64> {
    ensure!(!text.is_empty() && text.bytes().all(|v| v.is_ascii_digit()));
    Ok(text.parse()?)
}

fn slice_header(raw: &[u8], offset: u64, total: u64) -> Result<(usize, usize)> {
    let mut fields = [httparse::EMPTY_HEADER; 48];
    let mut response = httparse::Response::new(&mut fields);
    let httparse::Status::Complete(end) = response.parse(raw)? else {
        bail!("incomplete")
    };
    ensure!(response.code == Some(206));
    let h = response.headers;
    ensure!(single(h, "Transfer-Encoding")?.is_none() && single(h, "Content-Encoding")?.is_none());
    let length = number(single(h, "Content-Length")?.context("length")?)?;
    ensure!(length > 0 && length <= if offset == 0 { 1025 } else { BLOCK });
    ensure!(offset.checked_add(length).is_some_and(|end| end <= total));
    let range = single(h, "Content-Range")?.context("range")?;
    ensure!(range == format!("bytes {offset}-{}/{total}", offset + length - 1));
    if let Some(size) = single(h, "length")? {
        ensure!(number(size)? == total);
    }
    Ok((end, length as usize))
}

impl Source {
    async fn read(&self, offset: u64) -> Result<Slice> {
        timeout(IO, self.get(offset)).await?
    }

    async fn get(&self, offset: u64) -> Result<Slice> {
        ensure!(offset < self.size);
        let stream = TcpStream::connect(self.address).await?;
        stream.set_nodelay(true)?;
        let mut tls = self
            .tls
            .connect(ServerName::try_from("localhost")?, stream)
            .await?;
        let req = format!("GET /video?id={} HTTP/1.1\r\nHost: localhost\r\n\
            User-Agent: OplusDeviceSpace/1.0\r\nAccept: */*\r\nRange: bytes={offset}-\r\nConnection: close\r\n\r\n", self.id);
        tls.write_all(req.as_bytes()).await?;
        tls.flush().await?;
        let mut initial = header(&mut tls).await?;
        let (start, length) = slice_header(&initial, offset, self.size)?;
        let mut data = initial.split_off(start);
        ensure!(data.len() <= length);
        let have = data.len();
        data.resize(length, 0);
        tls.read_exact(&mut data[have..]).await?;
        Ok(Slice {
            start: offset,
            data: data.freeze(),
        })
    }
}

pub(super) struct Video {
    source: Source,
    first: Bytes,
    blocks: Mutex<VecDeque<Slice>>,
    path: String,
    mime: &'static str,
}

impl Video {
    pub(super) async fn open(
        ip: IpAddr,
        info: OShareInitInfo,
        id: String,
        extension: &'static str,
        size: u64,
    ) -> Result<Arc<Self>> {
        let source = Source {
            address: SocketAddr::new(ip, info.port),
            tls: TlsConnector::from(build_mtls_config(&info)?),
            id,
            size,
        };
        let first = source.read(0).await?.data;
        // Never hand a playlist or a remote URL masquerading as a video to a
        // multimedia backend. Require a known binary container signature.
        let mime = match extension {
            "mp4"
                if first
                    .get(4..8)
                    .is_some_and(|tag| matches!(tag, b"ftyp" | b"wide" | b"mdat" | b"moov")) =>
            {
                "video/mp4"
            }
            "mkv" if first.starts_with(&[0x1a, 0x45, 0xdf, 0xa3]) => "video/x-matroska",
            "avi" if first.starts_with(b"RIFF") && first.get(8..12) == Some(b"AVI ") => {
                "video/x-msvideo"
            }
            _ => bail!("unsupported container"),
        };
        Ok(Arc::new(Self {
            source,
            first,
            blocks: Mutex::new(VecDeque::new()),
            mime,
            path: format!("/{:032x}/clip.{extension}", rand::random::<u128>()),
        }))
    }

    pub(super) fn path(&self) -> &str {
        &self.path
    }

    async fn chunk(&self, offset: u64) -> Result<Bytes> {
        if offset < self.first.len() as u64 {
            return Ok(self.first.slice(offset as usize..));
        }
        let mut blocks = self.blocks.lock().await;
        for block in blocks.iter() {
            if (block.start..block.start + block.data.len() as u64).contains(&offset) {
                return Ok(block.data.slice((offset - block.start) as usize..));
            }
        }
        let slice = self.source.read(offset).await?;
        let data = slice.data.clone();
        if blocks.len() >= 2 {
            blocks.pop_front();
        }
        blocks.push_back(slice);
        Ok(data)
    }

    pub(super) async fn serve(self: Arc<Self>, listener: TcpListener) -> Result<()> {
        let host = listener.local_addr()?.to_string();
        let mut workers = JoinSet::new();
        loop {
            tokio::select! {
                _ = workers.join_next(), if !workers.is_empty() => {},
                accepted = listener.accept() => {
                    let (mut socket,peer) = accepted?;
                    if !peer.ip().is_loopback() || workers.len() >= 4 {continue;}
                    let this = self.clone();
                    let host = host.clone();
                    workers.spawn(async move {
                        let _ = this.reply(&mut socket,&host).await;
                    });
                }
            }
        }
    }

    async fn reply(&self, socket: &mut TcpStream, host: &str) -> Result<()> {
        let raw = timeout(Duration::from_secs(3), header(socket)).await??;
        let size = self.source.size;
        let Ok(request) = player_request(&raw, host, &self.path, size) else {
            socket
                .write_all(
                    b"HTTP/1.1 404 Not Found\r\nConnection: close\r\nContent-Length: 0\r\n\r\n",
                )
                .await?;
            return Ok(());
        };
        let Some((mut offset, end)) = request.range else {
            let error = format!(
                "HTTP/1.1 416 Range Not Satisfiable\r\nContent-Range: bytes */{size}\r\n\
                    Connection: close\r\nContent-Length: 0\r\n\r\n"
            );
            socket.write_all(error.as_bytes()).await?;
            return Ok(());
        };
        let status = if request.partial {
            format!(
                "206 Partial Content\r\nContent-Range: bytes {offset}-{}/{size}",
                end - 1
            )
        } else {
            "200 OK".to_owned()
        };
        let headers = format!(
            "HTTP/1.1 {status}\r\nContent-Type: {}\r\nAccept-Ranges: bytes\r\n\
            Cache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\n\
            Content-Length: {}\r\nConnection: close\r\n\r\n",
            self.mime,
            end - offset
        );
        socket.write_all(headers.as_bytes()).await?;
        if !request.head {
            while offset < end {
                let data = self.chunk(offset).await?;
                let n = (end - offset).min(data.len() as u64) as usize;
                timeout(IO, socket.write_all(&data[..n])).await??;
                offset += n as u64;
            }
        }
        socket.shutdown().await?;
        Ok(())
    }
}

struct PlayerRequest {
    head: bool,
    partial: bool,
    range: Option<(u64, u64)>, // exclusive end
}

fn player_request(raw: &[u8], host: &str, path: &str, size: u64) -> Result<PlayerRequest> {
    let mut fields = [httparse::EMPTY_HEADER; 48];
    let mut request = httparse::Request::new(&mut fields);
    ensure!(request.parse(raw)? == httparse::Status::Complete(raw.len()));
    ensure!(matches!(request.method, Some("GET" | "HEAD")) && request.path == Some(path));
    let h = request.headers;
    ensure!(single(h, "host")? == Some(host));
    for key in [
        "Origin",
        "Transfer-Encoding",
        "Content-Length",
        "Referer",
        "Sec-Fetch-Site",
    ] {
        ensure!(single(h, key)?.is_none());
    }
    let range = single(h, "Range")?;
    let bytes = match range {
        Some(value) => player_range(value, size).ok(),
        None => Some((0, size)),
    };
    Ok(PlayerRequest {
        head: request.method == Some("HEAD"),
        partial: range.is_some(),
        range: bytes,
    })
}

fn player_range(value: &str, size: u64) -> Result<(u64, u64)> {
    let (start, end) = value
        .strip_prefix("bytes=")
        .and_then(|s| s.split_once('-'))
        .context("range")?;
    if start.is_empty() {
        let suffix = number(end)?;
        ensure!(suffix > 0);
        return Ok((size.saturating_sub(suffix), size));
    }
    let start = number(start)?;
    let end = if end.is_empty() {
        size
    } else {
        number(end)?.saturating_add(1).min(size)
    };
    ensure!(start < end);
    Ok((start, end))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn remote_blocks_must_match_the_requested_offset_and_file_size() {
        let header = "HTTP/1.1 206 Partial Content\r\nContent-Length: 16\r\nContent-Range: bytes 1025-1040/1041\r\n\r\n";
        assert_eq!(slice_header(header.as_bytes(), 1025, 1041).unwrap().1, 16);
        for bad in [
            header.replace("206", "200"),
            header.replace("16", "17"),
            header.replace("1025-", "0-"),
            header.replace("1041", "1042"),
            header.replace("1040", "1041"),
            header.replace("16", "16\r\nContent-Length: 16"),
            header.replace("16", "16\r\nTransfer-Encoding: chunked"),
        ] {
            assert!(slice_header(bad.as_bytes(), 1025, 1041).is_err());
        }
    }

    #[test]
    fn reject_malformed_duplicate_or_empty_player_ranges() {
        for bad in [
            "bytes=-0",
            "bytes=30-",
            "bytes=19-10",
            "bytes=-",
            "bytes=12-15,20-25",
            "items=22-",
            "bytes=+12-",
            "",
        ] {
            assert!(player_range(bad, 30).is_err());
        }
        assert_eq!(player_range("bytes=24-", 30).unwrap(), (24, 30));
        assert_eq!(player_range("bytes=12-90", 30).unwrap(), (12, 30));
        assert_eq!(player_range("bytes=-8", 30).unwrap(), (22, 30));
        let duplicate =
            b"GET /xy HTTP/1.1\r\nHost: a\r\nRange: bytes=12-\r\nRange: bytes=24-\r\n\r\n";
        assert!(player_request(duplicate, "a", "/xy", 30).is_err());
    }
}
