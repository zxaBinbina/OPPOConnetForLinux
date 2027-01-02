use std::collections::HashMap;
use std::fs::{self, File};
use std::io::{BufReader, BufWriter, Read, Write};
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Instant;

use anyhow::{anyhow, bail, Result};
use futures_util::{SinkExt, StreamExt};
use rustls::client::danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier};
use rustls::pki_types::{CertificateDer, PrivateKeyDer, ServerName, UnixTime};
use rustls::{ClientConfig, DigitallySignedStruct, ServerConfig, SignatureScheme};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::{mpsc, Mutex, Semaphore};
use tokio::task::JoinHandle;
use tokio_rustls::{TlsAcceptor, TlsConnector};
use tokio_tungstenite::tungstenite::handshake::derive_accept_key;
use tokio_tungstenite::tungstenite::protocol::Role;
use tokio_tungstenite::tungstenite::Message;
use tokio_tungstenite::WebSocketStream;
use tracing::{info, warn};

use crate::oshare::OShareInitInfo;
use crate::transfers::{Book, CountedWriter, Ticket};

#[path = "cast_drop.rs"]
pub(crate) mod cast_drop;

#[path = "folder_stream.rs"]
mod folder_stream;

#[path = "legacy_folder.rs"]
pub(crate) mod legacy_folder;

#[path = "transfer_identity.rs"]
pub(crate) mod transfer_identity;

const IO_BUF_SIZE: usize = 256 * 1024;
const MAX_CONCURRENT_DOWNLOADS: usize = 3;
const DEFAULT_INBOX: &str = "/storage/emulated/0/Download/OPPO Connect";

/// Use the phone's localized inbox only for sends without an explicit target.
/// Reject storage roots, traversal and app-private destinations.
fn phone_inbox(path: &str) -> &str {
    let path = path.trim_end_matches('/');
    let Some(relative) = path.strip_prefix("/storage/emulated/0/") else {
        return DEFAULT_INBOX;
    };
    if relative.split('/').any(|part| matches!(part, "" | "." | ".."))
        || relative.contains('\\') || relative.chars().any(char::is_control)
        || relative.split('/').next().is_some_and(|part| part.eq_ignore_ascii_case("Android"))
    {
        return DEFAULT_INBOX;
    }
    path
}

#[derive(Debug)]
enum OShareCertVerifier {
    PhoneCa(CertificateDer<'static>),
    PairedLeaf(CertificateDer<'static>),
    /// Only used to read the public certificate over an authenticated ADB
    /// forward. This verifier always terminates before exchanging app data.
    ReadCertificate(Arc<std::sync::OnceLock<CertificateDer<'static>>>),
}

impl ServerCertVerifier for OShareCertVerifier {
    fn verify_server_cert(
        &self,
        end_entity: &CertificateDer<'_>,
        _intermediates: &[CertificateDer<'_>],
        _server_name: &ServerName<'_>,
        _ocsp_response: &[u8],
        now: UnixTime,
    ) -> std::result::Result<ServerCertVerified, rustls::Error> {
        // ColorOS issues a direct local leaf without a public DNS name.
        // The authenticated OAF channel supplies a separate CA for this phone.
        use rustls::{CertificateError, Error::InvalidCertificate};
        use x509_parser::prelude::*;
        let invalid = |_| InvalidCertificate(CertificateError::BadEncoding);
        let anchor = match self {
            Self::ReadCertificate(output) => {
                let _ = output.set(end_entity.clone().into_owned());
                return Err(InvalidCertificate(CertificateError::UnknownIssuer));
            }
            Self::PairedLeaf(pinned) if pinned.as_ref() != end_entity.as_ref() => {
                return Err(InvalidCertificate(CertificateError::UnknownIssuer));
            }
            Self::PairedLeaf(cert) | Self::PhoneCa(cert) => cert,
        };
        let (extra, ca) = X509Certificate::from_der(anchor.as_ref()).map_err(invalid)?;
        let (rest, leaf) = X509Certificate::from_der(end_entity.as_ref()).map_err(invalid)?;
        let time = ASN1Time::from_timestamp(now.as_secs() as i64)
            .map_err(|_| InvalidCertificate(CertificateError::BadEncoding))?;
        if !extra.is_empty() || !rest.is_empty() || leaf.issuer() != ca.subject() {
            return Err(InvalidCertificate(CertificateError::UnknownIssuer));
        }
        if !leaf.validity().is_valid_at(time) || !ca.validity().is_valid_at(time) {
            return Err(InvalidCertificate(CertificateError::Expired));
        }
        leaf.verify_signature(Some(ca.public_key()))
            .map_err(|_| InvalidCertificate(CertificateError::BadSignature))?;
        Ok(ServerCertVerified::assertion())
    }

    fn verify_tls12_signature(
        &self, message: &[u8], cert: &CertificateDer<'_>, dss: &DigitallySignedStruct,
    ) -> std::result::Result<HandshakeSignatureValid, rustls::Error> {
        rustls::crypto::verify_tls12_signature(message, cert, dss,
            &crate::tls_provider().signature_verification_algorithms)
    }

    fn verify_tls13_signature(
        &self, message: &[u8], cert: &CertificateDer<'_>, dss: &DigitallySignedStruct,
    ) -> std::result::Result<HandshakeSignatureValid, rustls::Error> {
        rustls::crypto::verify_tls13_signature(message, cert, dss,
            &crate::tls_provider().signature_verification_algorithms)
    }

    fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
        crate::tls_provider()
            .signature_verification_algorithms
            .supported_schemes()
    }
}

/// Build a per-peer TLS configuration using the CA and client identity received over OAF.
pub fn build_mtls_config(info_obj: &OShareInitInfo) -> Result<Arc<ClientConfig>> {
    let mut cert_reader = BufReader::new(info_obj.client_cert.as_bytes());
    let client_certs: Vec<CertificateDer<'static>> =
        rustls_pemfile::certs(&mut cert_reader).collect::<std::result::Result<Vec<_>, _>>()?;

    let mut key_reader = BufReader::new(info_obj.client_pri_key.as_bytes());
    let client_key: PrivateKeyDer<'static> = rustls_pemfile::private_key(&mut key_reader)?
        .ok_or_else(|| anyhow!("No private key found in clientPriKey PEM"))?;

    let ca = rustls_pemfile::certs(&mut BufReader::new(info_obj.ca_cert.as_bytes()))
        .next().transpose()?.ok_or_else(|| anyhow!("Missing OShare CA certificate"))?;
    let (rest, _) = x509_parser::parse_x509_certificate(ca.as_ref())
        .map_err(|_| anyhow!("Invalid OShare CA certificate"))?;
    anyhow::ensure!(rest.is_empty(), "Trailing data in OShare CA certificate");
    let config = ClientConfig::builder_with_provider(crate::tls_provider().clone())
        .with_safe_default_protocol_versions()?
        .dangerous()
        .with_custom_certificate_verifier(Arc::new(OShareCertVerifier::PhoneCa(ca)))
        .with_client_auth_cert(client_certs, client_key)?;

    Ok(Arc::new(config))
}

/// Build a `rustls::ServerConfig` for our local PC -> Phone OShare TLS server,
/// reusing the phone-signed `client.pem` + `client.key` (`CN=localhost`, issued by `OShareCa`).
pub fn build_mtls_server_config(info_obj: &OShareInitInfo) -> Result<Arc<ServerConfig>> {
    let mut cert_reader = BufReader::new(info_obj.client_cert.as_bytes());
    let certs: Vec<CertificateDer<'static>> =
        rustls_pemfile::certs(&mut cert_reader).collect::<std::result::Result<Vec<_>, _>>()?;

    let mut key_reader = BufReader::new(info_obj.client_pri_key.as_bytes());
    let key: PrivateKeyDer<'static> = rustls_pemfile::private_key(&mut key_reader)?
        .ok_or_else(|| anyhow!("No private key found in clientPriKey PEM"))?;

    let config = ServerConfig::builder_with_provider(crate::tls_provider().clone())
        .with_safe_default_protocol_versions()?
        .with_no_client_auth()
        .with_single_cert(certs, key)?;
    Ok(Arc::new(config))
}

/// Single file entry within an outbound PC -> Phone `UploadTask`.
#[derive(Debug, Clone)]
pub struct UploadFileItem {
    pub file_id: String,
    pub file_name: String,
    pub local_path: PathBuf,
    alias: Option<String>,
    pub size: u64,
    pub mime_type: String,
    pub target_path: Option<String>,
    pub op_file_path: Option<String>,
    pub upt_stamp: Option<u64>,
    stamp: folder_stream::Stamp,
    folder: Option<Arc<folder_stream::Folder>>,
}

/// Outbound PC -> Phone file task (single or batch) stored by `OShareUploadServer`.
#[derive(Debug, Clone)]
pub struct UploadTask {
    pub ticket: Option<Ticket>,
    pub task_id: String,
    pub sender_name: String,
    pub files: Vec<UploadFileItem>,
}

impl UploadTask {
    pub fn total_size(&self) -> u64 {
        self.files.iter().map(|f| f.size).sum()
    }

    pub fn manifest_json(&self) -> String {
        let now_ms = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_millis() as u64)
            .unwrap_or(0);
        let first = &self.files[0];
        let dest_dir = DEFAULT_INBOX;
        let top_target = if self.files.len() == 1 {
            first
                .target_path
                .clone()
                .unwrap_or_else(|| format!("{dest_dir}/{}", first.file_name))
        } else {
            let mut common = first.target_path.as_deref().and_then(|v| std::path::Path::new(v).parent());
            for entry in &self.files {
                while let (Some(parent), Some(path)) = (common, &entry.target_path) {
                    if std::path::Path::new(path).starts_with(parent) { break; }
                    common = parent.parent();
                }
            }
            common.and_then(|dir| dir.to_str()).unwrap_or(dest_dir).to_owned()
        };
        let file_entries: Vec<serde_json::Value> = self
            .files
            .iter()
            .map(|f| {
                let target = f
                    .target_path
                    .clone()
                    .unwrap_or_else(|| format!("{dest_dir}/{}", f.file_name));
                let mut entry = serde_json::json!({
                    "name": f.file_name,
                    "size": f.size,
                    "mimeType": f.mime_type,
                    "fileId": f.file_id,
                    "filePath": f.alias.as_deref().map(std::borrow::Cow::Borrowed).unwrap_or_else(|| f.local_path.to_string_lossy()),
                    "targetPath": target,
                    "createTime": now_ms,
                    "isFolder": f.folder.is_some()
                });
                if let Some(ref op_path) = f.op_file_path {
                    entry["opFilePath"] = serde_json::json!(op_path);
                    entry["macFilePath"] = serde_json::json!(f.local_path.to_string_lossy());
                    entry["uptStamp"] = serde_json::json!(f.upt_stamp.unwrap_or(now_ms));
                }
                entry
            })
            .collect();
        serde_json::json!({
            "taskId": self.task_id,
            "senderId": crate::paths::device_id(),
            "senderName": self.sender_name,
            "fileName": first.file_name,
            "mimeType": first.mime_type,
            "fileCount": self.files.len(),
            "totalSize": self.total_size(),
            "targetPath": top_target,
            "thumbnail_height": 0,
            "thumbnail_width": 0,
            "file": file_entries
        })
        .to_string()
    }
}

/// Handle to our local PC -> Phone OShare mTLS WebSocket + HTTPS server.
pub struct OShareUploadServer {
    listener: JoinHandle<()>,
    cancel_tx: mpsc::UnboundedSender<String>,
    pub port: u16,
    folder_stream: bool,
    inbox: String,
    // The listener and its optional ADB reverse must have the same lifetime.
    reverse: tokio::sync::OnceCell<crate::usb::Link>,
    tasks: Arc<Mutex<HashMap<String, UploadTask>>>,
    pending_ws_tx: mpsc::UnboundedSender<UploadTask>,
}

impl Drop for OShareUploadServer {
    fn drop(&mut self) {
        // Dropping the listener's JoinSet also closes every outstanding HTTP
        // and WebSocket connection when this peer's OAF session ends.
        self.listener.abort();
    }
}

impl OShareUploadServer {
    pub async fn cancel(&self, task_id: &str) {
        let mut tasks = self.tasks.lock().await;
        // Cast drops have a desktop ticket and a distinct phone-assigned wire ID.
        let wire = tasks.iter().find_map(|(wire, task)|
            (task.ticket.as_ref().map(Ticket::id).unwrap_or(wire) == task_id).then(|| wire.clone()));
        if let Some(id) = wire {
            tasks.remove(&id);
            let _ = self.cancel_tx.send(id);
        }
    }

    pub async fn start(info_obj: &OShareInitInfo, peer_ip: std::net::IpAddr) -> Result<Self> {
        let server_cfg = build_mtls_server_config(info_obj)?;
        let bind = if peer_ip.is_loopback() { "127.0.0.1" } else { "0.0.0.0" };
        let listener = TcpListener::bind((bind, 0)).await?;
        Self::listen(listener, server_cfg, peer_ip, info_obj.file_mgr_version >= 2000, &info_obj.default_path)
    }

    /// Android's transfer client calls back to a desktop TLS server. It is a
    /// different service from the mTLS-only phone thumbnail / video endpoint.
    /// Use an in-memory key for this peer and bind only the active interface.
    pub(super) fn independent(local: std::net::IpAddr, peer: std::net::IpAddr) -> Result<Self> {
        anyhow::ensure!(local.is_ipv4() && peer.is_ipv4() && !local.is_unspecified()
            && !peer.is_unspecified() && !peer.is_multicast() && !local.is_multicast()
            && local.is_loopback() == peer.is_loopback(), "invalid upload interface");
        let id = rcgen::generate_simple_self_signed(vec![local.to_string(), "localhost".to_owned()])?;
        let key = rustls::pki_types::PrivatePkcs8KeyDer::from(id.key_pair.serialize_der());
        let config = ServerConfig::builder_with_provider(crate::tls_provider().clone())
            .with_safe_default_protocol_versions()?.with_no_client_auth()
            .with_single_cert(vec![id.cert.der().clone()], key.into())?;
        let listener = std::net::TcpListener::bind((local, 0))?;
        listener.set_nonblocking(true)?;
        Self::listen(TcpListener::from_std(listener)?, Arc::new(config), peer, true, DEFAULT_INBOX)
    }

    fn listen(listener: TcpListener, server_cfg: Arc<ServerConfig>, peer_ip: std::net::IpAddr,
              folder_stream: bool, inbox: &str) -> Result<Self> {
        let bind = listener.local_addr()?.ip();
        let acceptor = TlsAcceptor::from(server_cfg);
        let port = listener.local_addr()?.port();
        let tasks: Arc<Mutex<HashMap<String, UploadTask>>> = Arc::new(Mutex::new(HashMap::new()));
        let (pending_ws_tx, pending_ws_rx) = mpsc::unbounded_channel::<UploadTask>();
        let shared_pending = Arc::new(Mutex::new(pending_ws_rx));

        info!("OShare Upload TLS server listening on {bind}:{port}");

        let tasks_bg = tasks.clone();
        let (cancel_tx, cancel_rx) = mpsc::unbounded_channel();
        let cancel_rx = Arc::new(Mutex::new(cancel_rx));
        let listener = tokio::spawn(async move {
            let mut children = tokio::task::JoinSet::new();
            loop {
                let accepted = tokio::select! {
                    _ = children.join_next(), if !children.is_empty() => continue,
                    accepted = listener.accept() => accepted,
                };
                match accepted {
                    Ok((tcp, peer)) => {
                        if peer.ip() != peer_ip || children.len() >= 32 { continue; }
                        let _ = tcp.set_nodelay(true);
                        let acc = acceptor.clone();
                        let tasks_c = tasks_bg.clone();
                        let pending_c = shared_pending.clone();
                        let cancels = cancel_rx.clone();
                        children.spawn(async move {
                            if let Err(e) =
                                handle_upload_server_conn(acc, tcp, peer, tasks_c, pending_c, cancels).await
                            {
                                warn!("OShare Upload server conn from {peer} ended: {e}");
                            }
                        });
                    }
                    Err(e) => {
                        warn!("OShare Upload server accept error: {e}");
                        break;
                    }
                }
            }
        });

        Ok(Self {
            port,
            folder_stream,
            inbox: phone_inbox(inbox).to_owned(),
            reverse: tokio::sync::OnceCell::new(),
            tasks,
            listener,
            cancel_tx,
            pending_ws_tx,
        })
    }

    pub(crate) async fn temporary_reverse(&self, link: &crate::usb::Link) -> Result<()> {
        if link.loopback() {
            self.reverse.get_or_try_init(|| link.temporary_reverse(self.port)).await?;
        }
        Ok(())
    }

    pub async fn queue_files(&self, local_paths: Vec<PathBuf>, sender_name: &str,
        target: &str, ticket: Option<Ticket>) -> Result<UploadTask> {
        let name = sender_name.to_owned();
        let target = if target.is_empty() { self.inbox.clone() } else { target.to_owned() };
        let folders = self.folder_stream;
        let task = tokio::task::spawn_blocking(move ||
            prepare_upload(local_paths, name, &target, ticket, folders)).await??;
        if let Some(t) = &task.ticket { t.check()?; t.set_total(task.total_size()); }
        self.enqueue(&task).await?;
        Ok(task)
    }

    /// Queue an edited local copy to write back to its original phone path (`opFilePath` + `targetPath`).
    pub async fn queue_edit_file(
        &self,
        local_path: PathBuf,
        remote_path: String,
        sender_name: &str,
        ticket: Option<Ticket>,
    ) -> Result<UploadTask> {
        let meta = fs::symlink_metadata(&local_path)?;
        if let Some(t) = &ticket { t.check_edit_source(&meta)?; }
        if !meta.is_file() {
            bail!("Not a regular file: {:?}", local_path);
        }
        if !remote_path.starts_with('/') {
            bail!("Remote phone path must be absolute: {:?}", remote_path);
        }
        let now_ns = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_nanos() as u64)
            .unwrap_or(1);
        let upt_stamp = meta
            .modified()
            .ok()
            .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
            .map(|d| d.as_millis() as u64)
            .unwrap_or(now_ns / 1_000_000);
        let file_name = std::path::Path::new(&remote_path)
            .file_name()
            .and_then(|n| n.to_str())
            .or_else(|| local_path.file_name().and_then(|n| n.to_str()))
            .ok_or_else(|| anyhow!("Invalid filename"))?
            .to_string();
        if let Some(t) = &ticket { t.set_total(meta.len()); }
        let task = UploadTask {
            task_id: ticket.as_ref().map(|t| t.id().to_owned()).unwrap_or_else(|| now_ns.to_string()),
            ticket,
            sender_name: sender_name.to_string(),
            files: vec![UploadFileItem {
                file_id: format!("{}", now_ns.wrapping_add(1)),
                mime_type: guess_mime(&file_name).to_string(),
                file_name,
                local_path, alias: None,
                size: meta.len(),
                target_path: Some(remote_path.clone()),
                op_file_path: Some(remote_path),
                upt_stamp: Some(upt_stamp),
                stamp: (&meta).into(), folder: None,
            }],
        };
        self.enqueue(&task).await?;
        Ok(task)
    }
}

async fn handle_upload_server_conn(
    acceptor: TlsAcceptor,
    tcp: TcpStream,
    peer: std::net::SocketAddr,
    tasks: Arc<Mutex<HashMap<String, UploadTask>>>,
    pending_rx: Arc<Mutex<mpsc::UnboundedReceiver<UploadTask>>>,
    cancel_rx: Arc<Mutex<mpsc::UnboundedReceiver<String>>>,
) -> Result<()> {
    let mut tls = tokio::time::timeout(std::time::Duration::from_secs(10), acceptor.accept(tcp)).await??;

    // Read HTTP/1.1 request headers
    let mut hdr_buf = Vec::with_capacity(4096);
    let mut tmp = [0u8; 4096];
    let deadline = tokio::time::Instant::now() + std::time::Duration::from_secs(10);
    let header_end = loop {
        let n = tokio::time::timeout_at(deadline, tls.read(&mut tmp)).await??;
        if n == 0 {
            return Ok(());
        }
        hdr_buf.extend_from_slice(&tmp[..n]);
        if let Some(pos) = find_crlf_crlf(&hdr_buf) {
            break pos;
        }
        if hdr_buf.len() > 65536 {
            bail!("HTTP request headers too large");
        }
    };

    let req_str = String::from_utf8_lossy(&hdr_buf[..header_end]).into_owned();
    let first_line = req_str.lines().next().unwrap_or("");
    let mut request = first_line.split_ascii_whitespace();
    anyhow::ensure!(request.next() == Some("GET"), "expected GET");
    let path = request.next().ok_or_else(|| anyhow!("missing request path"))?;
    anyhow::ensure!(matches!(request.next(), Some("HTTP/1.0" | "HTTP/1.1")) && request.next().is_none(),
        "invalid HTTP request");
    info!("OShare Upload Server RX from {peer}");

    let is_ws = req_str
        .lines()
        .any(|l| l.to_ascii_lowercase().starts_with("upgrade:") && l.to_ascii_lowercase().contains("websocket"));

    if is_ws {
        anyhow::ensure!(path == "/websocket", "unknown WebSocket endpoint");
        let ws_key = req_str
            .lines()
            .find_map(|l| {
                let (k, v) = l.split_once(':')?;
                if k.trim().eq_ignore_ascii_case("sec-websocket-key") {
                    Some(v.trim().to_string())
                } else {
                    None
                }
            })
            .ok_or_else(|| anyhow!("Missing Sec-WebSocket-Key"))?;
        let accept = derive_accept_key(ws_key.as_bytes());
        let resp = format!(
            "HTTP/1.1 101 Switching Protocols\r\n\
             Upgrade: websocket\r\n\
             Connection: Upgrade\r\n\
             Sec-WebSocket-Accept: {accept}\r\n\r\n"
        );
        tls.write_all(resp.as_bytes()).await?;
        tls.flush().await?;

        let config = tokio_tungstenite::tungstenite::protocol::WebSocketConfig {
            max_message_size: Some(327680), max_frame_size: Some(327680), ..Default::default()
        };
        let mut ws = WebSocketStream::from_raw_socket(tls, Role::Server, Some(config)).await;
        info!("*** PHONE CONNECTED TO OUR OSHARE UPLOAD WEBSOCKET! *** ({peer})");

        // Send versionNegotiation first, matching phone's server behavior
        let ver_msg = r#"action:0:versionNegotiation?{"version":2,"protocolVersion":4}"#;
        info!("  <- Upload WS TX: {ver_msg}");
        ws.send(Message::Text(ver_msg.to_string())).await?;

        let mut negotiated = false;
        let mut announced = std::collections::HashSet::new();
        let mut rx_guard = pending_rx.try_lock().map_err(|_| anyhow!("upload channel already active"))?;
        let mut cancels = cancel_rx.lock().await;

        let handshake = tokio::time::sleep(std::time::Duration::from_secs(10));
        tokio::pin!(handshake);
        loop {
            tokio::select! {
                _ = &mut handshake, if !negotiated => break,
                Some(id) = cancels.recv(), if negotiated => {
                    if announced.remove(&id) && ws.send(Message::Text(cancel_message(&id))).await.is_err() {
                        break;
                    }
                }
                Some(task) = rx_guard.recv(), if negotiated => {
                    if task.ticket.as_ref().is_some_and(Ticket::stopped) {
                        tasks.lock().await.remove(&task.task_id);
                        continue;
                    }
                    if !tasks.lock().await.contains_key(&task.task_id) { continue; }
                    announced.insert(task.task_id.clone());
                    let msg = format!(
                        r#"action:1:sendRequest?{{"taskId":"{}","isMessageSend":"true","messageId":"msg_{}"}}"#,
                        task.task_id, task.task_id
                    );
                    info!("  <- Upload WS TX sendRequest ({} entries)", task.files.len());
                    if let Err(e) = ws.send(Message::Text(msg)).await {
                        warn!("  Upload WS send error: {e}");
                        break;
                    }
                }
                msg_opt = ws.next() => {
                    let Some(msg_res) = msg_opt else {
                        info!("  Upload WS closed by phone");
                        break;
                    };
                    match msg_res {
                        Ok(Message::Text(text)) => {
                            info!("Upload WS message received ({}B)", text.len());
                            if let Some((kind, seq, cmd, json_str)) = parse_ws_command(&text) {
                                if kind == "ack" && cmd == "versionNegotiation" {
                                    negotiated = true;
                                } else if kind == "action" && matches!(cmd, "status" | "cancel") {
                                    if let Ok(v) = serde_json::from_str::<serde_json::Value>(json_str) {
                                        let tid = task_identifier(&v);
                                        if !valid_query_id(&tid) {continue;}
                                        let ack = format!(r#"ack:{seq}:{cmd}?{{"taskId":"{tid}"}}"#);
                                        let _ = ws.send(Message::Text(ack)).await;
                                        if !announced.contains(&tid) {continue;}
                                        // STATUS_FILE_SUCCESS (101) is an intermediate
                                        // receipt. Only STATUS_SUCCESS (1) ends the task.
                                        let Some(phase) = terminal_status(cmd, &v) else {continue;};
                                        announced.remove(&tid);
                                        let Some(task) = tasks.lock().await.remove(&tid) else { continue; };
                                        if let Some(t) = task.ticket {
                                            if t.stopped() { continue; }
                                            t.finish(phase, None);
                                        }
                                        if phase == "done" {
                                            info!("  *** PHONE CONFIRMED FILE RECEIVED! ***");
                                            #[cfg(not(test))]
                                            let _ = std::process::Command::new("notify-send")
                                                .args(["-a", "OPPO 互联", "文件已同步到手机", "手机端已完成接收。"])
                                                .spawn();
                                        }
                                    }
                                }
                            }
                        }
                        Ok(Message::Ping(p)) => {
                            let _ = ws.send(Message::Pong(p)).await;
                        }
                        Ok(Message::Close(_)) => break,
                        Ok(_) => {}
                        Err(e) => {
                            warn!("  Upload WS read error: {e}");
                            break;
                        }
                    }
                }
            }
        }
        let mut tasks = tasks.lock().await;
        for id in announced {
            if let Some(ticket) = tasks.remove(&id).and_then(|task| task.ticket) {
                ticket.finish("interrupted", None);
            }
        }
        return Ok(());
    }

    // Handle HTTP GET `/download?taskId=...&fileId=...` or `/bigmessage?taskId=...`
    let (endpoint, query) = path.split_once('?').unwrap_or((path, ""));
    let task_id = parse_query_param(query, "taskId").unwrap_or_default();
    let req_nd_zip = req_str.lines().find_map(|l| {
        let lower = l.to_ascii_lowercase();
        lower.strip_prefix("nd_zip:").map(|v| v.trim().to_string())
    });

    if endpoint == "/bigmessage" {
        let task = tasks.lock().await.get(&task_id).cloned();
        if let Some(task) = task {
            if let Some(t) = &task.ticket { t.check()?; }
            let body = task.manifest_json();
            let resp = format!(
                "HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                body.len(),
                body
            );
            tls.write_all(resp.as_bytes()).await?;
            tls.flush().await?;
            return Ok(());
        }
    } else if endpoint == "/download" {
        let file_id = parse_query_param(query, "fileId").unwrap_or_default();
        let task = tasks.lock().await.get(&task_id).cloned();
        if let Some(task) = task {
            if let Some(t) = &task.ticket { t.check()?; }
            let item = task
                .files
                .iter()
                .find(|f| f.file_id == file_id)
                .ok_or_else(|| anyhow!("unknown upload file"))?;
            let progress = |sent: u64, total: u64| -> std::io::Result<()> {
                if let Some(t) = &task.ticket {
                    let n = if total == 0 { 0 } else { ((sent as u128 * item.size as u128) / total as u128) as u64 };
                    t.update(&file_id, n, sent == total)?;
                }
                Ok(())
            };
            if let Some(folder) = &item.folder {
                let result = folder.send(&mut tls, task.ticket.as_ref(), &item.file_id).await;
                if result.is_err() {
                    if let Some(t) = &task.ticket { t.finish("failed", None); }
                }
                return result;
            }
            let source = item.stamp.open(&item.local_path).inspect_err(|_| {
                if let Some(t) = &task.ticket { t.finish("failed", None); }
            })?;
            let start = Instant::now();
            // If phone explicitly asks for `nd_zip: false`, stream raw file; otherwise wrap in store ZIP
            let use_zip = !matches!(req_nd_zip.as_deref(), Some("false") | Some("0"));
            info!(
                "  Upload HTTP serving {}B (use_zip={use_zip})",
                item.size
            );
            if !use_zip {
                let hdr = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nContent-Length: {}\r\nnd_zip: false\r\nConnection: close\r\n\r\n",
                    item.size
                );
                tls.write_all(hdr.as_bytes()).await?;
                let mut f = tokio::fs::File::from_std(source);
                let mut buf = vec![0u8; IO_BUF_SIZE];
                let mut sent: u64 = 0;
                while sent < item.size {
                    if let Some(t) = &task.ticket { t.check()?; }
                    let n = (item.size - sent).min(IO_BUF_SIZE as u64) as usize;
                    f.read_exact(&mut buf[..n]).await?;
                    tls.write_all(&buf[..n]).await?;
                    sent += n as u64;
                    progress(sent, item.size)?;
                }
                anyhow::ensure!(item.stamp == folder_stream::Stamp::from(&f.metadata().await?), "source changed while sending");
                progress(sent, item.size)?;
                tls.flush().await?;
                let secs = start.elapsed().as_secs_f64().max(0.001);
                info!(
                    "  *** UPLOAD STREAMED RAW! *** ({sent}B in {:.2}s, {:.1} MB/s)",
                    secs,
                    (sent as f64 / (1024.0 * 1024.0)) / secs
                );
                return Ok(());
            } else {
                // Build a temporary method=store ZIP so Content-Length is exact
                let zip_tmp = crate::paths::runtime_file(&format!("upload-{:016x}.zip", rand::random::<u64>()));
                let stamp = item.stamp;
                let fname = item.file_name.clone();
                let zip_p_c = zip_tmp.clone();
                let ticket = task.ticket.clone();
                let _guard = tokio::task::spawn_blocking(move || -> Result<RemoveFile> {
                    let zf = File::create_new(&zip_p_c)?;
                    let guard = RemoveFile(zip_p_c);
                    let mut zw = zip::ZipWriter::new(BufWriter::with_capacity(IO_BUF_SIZE, zf));
                    let opts = zip::write::SimpleFileOptions::default()
                        .compression_method(zip::CompressionMethod::Stored);
                    zw.start_file(fname, opts)?;
                    let mut src = BufReader::with_capacity(IO_BUF_SIZE, source);
                    let mut buf = vec![0; IO_BUF_SIZE];
                    loop {
                        if let Some(t) = &ticket { t.check()?; }
                        let n = src.read(&mut buf)?;
                        if n == 0 { break; }
                        zw.write_all(&buf[..n])?;
                    }
                    anyhow::ensure!(stamp == folder_stream::Stamp::from(&src.get_ref().metadata()?), "source changed while zipping");
                    zw.finish()?.flush()?;
                    Ok(guard)
                })
                .await??;

                let zip_len = fs::metadata(&zip_tmp)?.len();
                let hdr = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: application/zip\r\nContent-Length: {zip_len}\r\nnd_zip: true\r\nConnection: close\r\n\r\n"
                );
                tls.write_all(hdr.as_bytes()).await?;
                let mut f = tokio::fs::File::open(&zip_tmp).await?;
                let mut buf = vec![0u8; IO_BUF_SIZE];
                let mut sent: u64 = 0;
                loop {
                    let n = f.read(&mut buf).await?;
                    if n == 0 {
                        break;
                    }
                    tls.write_all(&buf[..n]).await?;
                    sent += n as u64;
                    progress(sent, zip_len)?;
                }
                tls.flush().await?;
                let secs = start.elapsed().as_secs_f64().max(0.001);
                info!(
                    "  *** UPLOAD STREAMED ZIP! *** ({sent}B in {:.2}s, {:.1} MB/s)",
                    secs,
                    (sent as f64 / (1024.0 * 1024.0)) / secs
                );
                return Ok(());
            }
        }
    }

    let _ = tls
        .write_all(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        .await;
    Ok(())
}

struct RemoveFile(PathBuf);
impl Drop for RemoveFile {
    fn drop(&mut self) { let _ = fs::remove_file(&self.0); }
}

fn prepare_upload(roots: Vec<PathBuf>, sender_name: String, target: &str,
                  ticket: Option<Ticket>, folder_stream: bool) -> Result<UploadTask> {
    let now_ns = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos() as u64;
    let mut files = Vec::new();
    let destination = if target.is_empty() { DEFAULT_INBOX } else { target };
    for root in roots {
        let base = root.parent().ok_or_else(|| anyhow!("cannot send a filesystem root"))?;
        if let Some(t) = &ticket { t.check()?; }
        let meta = fs::symlink_metadata(&root)?;
        if let Some(t) = &ticket { t.check_edit_source(&meta)?; }
        let stamp = folder_stream::Stamp::from(&meta);
        let entries = if meta.is_dir() {
            // Both wire formats use the same bounded, no-follow walk. Older
            // phones need a flat list of files with relative target paths.
            let folder = folder_stream::Folder::collect(&root, ticket.as_ref())?;
            if folder_stream {
                vec![(root.clone(), stamp, Some(Arc::new(folder)))]
            } else {
                let mut flat = folder.files;
                flat.sort_by(|a, b| a.0.cmp(&b.0));
                flat.into_iter().map(|(path, stamp)| (path, stamp, None)).collect()
            }
        } else if meta.is_file() {
            vec![(root.clone(), stamp, None)]
        } else {
            bail!("not a regular file or directory");
        };
        for (path, stamp, folder) in entries {
            if let Some(t) = &ticket { t.check()?; }
            let name = path.file_name().and_then(|n| n.to_str()).ok_or_else(|| anyhow!("invalid UTF-8 filename"))?;
            let relative = path.strip_prefix(base)?.to_str().ok_or_else(|| anyhow!("invalid upload path"))?;
            let destination_path = format!("{}/{}", destination.trim_end_matches('/'), relative);
            files.push(UploadFileItem {
                file_id: now_ns.wrapping_add(files.len() as u64 + 1).to_string(),
                file_name: name.to_string(), mime_type: guess_mime(name).to_string(), local_path: path, alias: None,
                size: folder.as_ref().map_or(stamp.size, |f| f.size), stamp, folder,
                target_path: Some(destination_path), op_file_path: None, upt_stamp: None,
            });
        }
    }
    if files.is_empty() { bail!("no regular files in upload"); }
    Ok(UploadTask {
        task_id: ticket.as_ref().map(|t| t.id().to_owned()).unwrap_or_else(|| now_ns.to_string()),
        ticket, sender_name, files,
    })
}

pub fn cancel_message(id: &str) -> String {
    format!(r#"action:0:status?{{"taskId":"{id}","type":3,"reason":"user interrupt"}}"#)
}

fn terminal_status(command: &str, body: &serde_json::Value) -> Option<&'static str> {
    if command == "cancel" { return Some("cancelled"); }
    let code = body.get("type").and_then(|v| v.as_i64().or_else(||v.as_str()?.parse().ok()))?;
    match code {
        1 => Some("done"),
        2 => Some("failed"),
        3 | 100 => Some(match body["reason"].as_str() {
            Some("user refuse") => "rejected",
            Some("no enough space") => "no_space",
            Some("timeout") => "timeout",
            _ => "cancelled",
        }),
        4 => Some("timeout"),
        _ => None,
    }
}

fn task_identifier(v: &serde_json::Value) -> String {
    v.get("taskId").and_then(|t| t.as_str().map(str::to_owned)
        .or_else(|| t.as_i64().map(|n| n.to_string())).or_else(|| t.as_u64().map(|n| n.to_string()))).unwrap_or_default()
}

fn parse_query_param(query: &str, key: &str) -> Option<String> {
    query.split('&').find_map(|pair| {
        let (k, v) = pair.split_once('=')?;
        if k == key {
            Some(v.to_string())
        } else {
            None
        }
    })
}

fn guess_mime(file_name: &str) -> &'static str {
    let lower = file_name.to_ascii_lowercase();
    if lower.ends_with(".jpg") || lower.ends_with(".jpeg") || lower.ends_with(".png") || lower.ends_with(".webp") {
        "image/*"
    } else if lower.ends_with(".mp4") || lower.ends_with(".mkv") || lower.ends_with(".mov") {
        "video/*"
    } else if lower.ends_with(".mp3") || lower.ends_with(".flac") || lower.ends_with(".wav") {
        "audio/*"
    } else if lower.ends_with(".apk") {
        "application/vnd.android.package-archive"
    } else {
        "application/octet-stream"
    }
}

/// Spawn an authenticated TLS WebSocket client to the phone's OShare transfer service.
/// Returns a sender channel so CLI commands (`get <phone_path>`) can send `downloadRequest` messages on it.
pub fn spawn_ws_client(
    ws_ip: String,
    ws_port: u16,
    init_info: OShareInitInfo,
    initial_commands: Vec<String>,
    book: Book,
    usb: Option<Arc<crate::usb::Link>>,
) -> mpsc::UnboundedSender<String> {
    let (cmd_tx, mut cmd_rx) = mpsc::unbounded_channel::<String>();
    tokio::spawn(async move {
        let mut queued = initial_commands;
        let result = async {
            let (ip, port, mut endpoint) = (ws_ip.clone(), ws_port, init_info);
            let (ip, port) = if let Some(link) = usb.as_ref().filter(|link| link.loopback()) {
                let local = link.forward(port).await?;
                endpoint.ip = "127.0.0.1".into();
                if endpoint.port != 0 { endpoint.port = link.forward(endpoint.port).await?; }
                (endpoint.ip.clone(),local)
            } else { (ip,port) };
            let verify_adb = queued.iter().filter_map(|frame| download_ticket(&book, frame))
                .any(|ticket| ticket.verify_adb());
            let tls = transfer_identity::configuration(&endpoint, &ws_ip, ws_port, usb.as_deref(), verify_adb).await?;
            run_ws_client(&ip, port, DownloadScope::Session(endpoint.port), &mut cmd_rx, &mut queued, book.clone(), tls).await
        }.await;
        // Mapping, TLS and HTTP upgrade can fail before the WS loop runs.
        // Fail just this channel's pending downloads, never unrelated uploads.
        cmd_rx.close();
        while let Ok(frame) = cmd_rx.try_recv() {queued.push(frame);}
        let reason = if result.as_ref().is_err_and(transfer_identity::is_certificate_error) {
            "unverified"
        } else {
            "interrupted"
        };
        for frame in queued { interrupt_download(&book, &frame, reason); }
        if let Err(e) = result {
            warn!("OShare WS client ({ws_ip}:{ws_port}) ended with error: {e}");
        }
    });
    cmd_tx
}

/// The one-shot connection is deliberately not placed in the reusable WS
/// slot. A true return means TCP refused the connection with the original
/// download frame still unsent. No certificate error can request a retry.
pub async fn download_verified_file(
    peer: &str, port: u16, name: &str, frame: &str, ticket: &Ticket, book: Book,
    usb: Option<Arc<crate::usb::Link>>,
) -> bool {
    if !ticket.verify_adb() { return false; }
    let Ok((port, tls)) = transfer_identity::paired_download(peer, port, usb.as_deref()).await else {
        ticket.finish("unverified", None);
        return false;
    };
    if ticket.stopped() { return false; }
    let (_guard, mut rx) = mpsc::unbounded_channel();
    let mut queued = vec![frame.to_owned()];
    let result = run_ws_client(
        peer, port, DownloadScope::Single(ticket, name), &mut rx, &mut queued, book, tls,
    ).await;
    if ticket.verify_adb() && retry_unopened(&result, &queued) { return true; }
    let reason = if result.as_ref().is_err_and(transfer_identity::is_certificate_error) {
        "unverified"
    } else {
        "interrupted"
    };
    ticket.finish(reason, None);
    false
}

fn retry_unopened(result: &Result<()>, queued: &[String]) -> bool {
    queued.len() == 1 && result.as_ref().is_err_and(|e| e.downcast_ref::<std::io::Error>()
        .is_some_and(|io| io.kind() == std::io::ErrorKind::ConnectionRefused))
}

#[derive(Clone, Copy)]
enum DownloadScope<'a> {
    Session(u16),
    Single(&'a Ticket, &'a str),
}

fn manifest_files(data: &serde_json::Value) -> Option<&Vec<serde_json::Value>> {
    data.get("file")
        .or_else(|| data.get("files"))
        .or_else(|| data.get("fileModels"))
        .or_else(|| data.get("fileList"))
        .and_then(|v| v.as_array())
}

fn single_item_matches(data: &serde_json::Value, path: &str, expected_id: &str, folder: bool) -> bool {
    // Never follow nested manifests or turn a file confirmation into a folder.
    if let Some(big) = data.get("isMessageSend") {
        if big != false && big != "false" { return false; }
    }
    let Some([file]) = manifest_files(data).map(Vec::as_slice) else { return false; };
    let Some(name) = std::path::Path::new(path).file_name().and_then(|s| s.to_str()) else { return false; };
    let returned = file.get("filePath").and_then(|v| v.as_str()).unwrap_or("");
    if !returned.is_empty() && returned != path { return false; }
    let kind = file.get("isFolder").or_else(|| file.get("isfolder"));
    // OShare 17.20 prepares the folder stream using File.isDirectory()
    // without updating isFolder in the download reply. In that case require
    // the exact path AND the stream header (checked before writing below).
    let matches_kind = if folder { kind.is_some_and(|v| v == true || v == false && returned == path) }
        else { kind.is_none_or(|v| v == false || v == "false") };
    matches_kind && file_identifier(file) == expected_id
        && file.get("fileName").or_else(|| file.get("name")).and_then(|v| v.as_str()) == Some(name)
}

async fn verified_manifest(
    mut data: serde_json::Value,
    task: &str,
    path: &str,
    file_id: &str,
    folder: bool,
    tls: Arc<ClientConfig>,
    peer: &str,
    port: u16,
) -> Result<String> {
    // OShare protocol v3+ uses a separate manifest even for ONE file.
    // Use the pinned service and the locally assigned task, never a URL
    // supplied by the peer. Only a single bounded metadata fetch is allowed.
    if data["isMessageSend"] == "true" || data["isMessageSend"] == true {
        let message = data["messageId"].as_str().filter(|m| valid_query_id(m))
            .ok_or_else(|| anyhow!("invalid OShare manifest identifier"))?;
        let path = format!("/bigmessage?taskId={task}&messageId={message}");
        let bytes = tokio::time::timeout(
            std::time::Duration::from_secs(10),
            https_get_limited(tls, peer, port, &path, 512 * 1024),
        ).await??;
        data = serde_json::from_slice(&bytes)?;
    }
    anyhow::ensure!(task_identifier(&data) == task, "unexpected OShare manifest task");
    anyhow::ensure!(single_item_matches(&data, path, file_id, folder), "unexpected OShare item metadata");
    Ok(data.to_string())
}

fn download_ticket(book: &Book, frame: &str) -> Option<Ticket> {
    let ("action", _, "downloadRequest", body) = parse_ws_command(frame)? else {return None;};
    let value = serde_json::from_str(body).ok()?;
    book.find(&task_identifier(&value))
}

fn interrupt_download(book: &Book, frame: &str, reason: &'static str) {
    if let Some(ticket) = download_ticket(book, frame) {
        ticket.finish(reason, None);
    }
}

async fn run_ws_client(
    ws_ip: &str,
    ws_port: u16,
    scope: DownloadScope<'_>,
    ext_rx: &mut mpsc::UnboundedReceiver<String>,
    queued_after_neg: &mut Vec<String>,
    book: Book,
    tls_cfg: Arc<ClientConfig>,
) -> Result<()> {
    let connector = TlsConnector::from(tls_cfg.clone());

    info!("OShare WS: connecting TCP to {ws_ip}:{ws_port}...");
    let tcp = tokio::time::timeout(
        std::time::Duration::from_secs(5),
        TcpStream::connect((ws_ip, ws_port)),
    )
    .await
    .map_err(|_| anyhow!("TCP connect timeout"))??;
    let _ = tcp.set_nodelay(true);
    info!("OShare WS: TCP connected, starting TLS handshake (SNI=localhost)...");
    let server_name = ServerName::try_from("localhost")?;
    let tls_stream = tokio::time::timeout(
        std::time::Duration::from_secs(5),
        connector.connect(server_name, tcp),
    )
    .await
    .map_err(|_| anyhow!("mTLS handshake timeout"))??;
    info!("OShare WS: TLS handshake OK! Sending WebSocket Upgrade...");

    let req = tokio_tungstenite::tungstenite::http::Request::builder()
        .uri("wss://localhost/websocket")
        .header("Host", format!("{ws_ip}:{ws_port}"))
        .header("Connection", "Upgrade")
        .header("Upgrade", "websocket")
        .header("Sec-WebSocket-Version", "13")
        .header(
            "Sec-WebSocket-Key",
            tokio_tungstenite::tungstenite::handshake::client::generate_key(),
        )
        .body(())?;

    let (mut ws_stream, resp) = tokio::time::timeout(
        std::time::Duration::from_secs(5),
        tokio_tungstenite::client_async(req, tls_stream),
    )
    .await
    .map_err(|_| anyhow!("WebSocket Upgrade timeout"))??;
    info!(
        "*** OSHARE WEBSOCKET CONNECTED! *** ({ws_ip}:{ws_port}, status={})",
        resp.status()
    );

    let (ws_tx, mut ws_rx) = mpsc::unbounded_channel::<String>();
    let mut downloads = tokio::task::JoinSet::new();
    let mut active = HashMap::<String,tokio::task::AbortHandle>::new();
    let mut requested = std::collections::HashSet::new();
    let mut single_id = None;
    let negotiation_deadline = tokio::time::Instant::now() + std::time::Duration::from_secs(15);
    let mut negotiated = false;

    loop {
        tokio::select! {
            _ = async {
                if let DownloadScope::Single(ticket, _) = scope { ticket.terminated().await; }
            }, if matches!(scope, DownloadScope::Single(..)) && active.is_empty() && ws_rx.is_empty() => break,
            _ = tokio::time::sleep_until(negotiation_deadline), if !negotiated => break,
            Some(result) = downloads.join_next(), if !downloads.is_empty() => {
                if let Ok(id) = result { active.remove(&id); }
            }
            msg = ext_rx.recv() => {
                let Some(ext_msg) = msg else { break; };
                if negotiated {
                    let _ = ws_tx.send(ext_msg);
                } else {
                    queued_after_neg.push(ext_msg);
                }
            }
            Some(outbound) = ws_rx.recv() => {
                if let Some(("action", _, "downloadRequest", body)) = parse_ws_command(&outbound) {
                    let Ok(value) = serde_json::from_str::<serde_json::Value>(body) else { continue; };
                    let id = task_identifier(&value);
                    if let DownloadScope::Single(ticket, name) = scope {
                        if ticket.id() != id || ticket.stopped() { break; }
                        let Some([entry]) = value["files"].as_array().map(Vec::as_slice) else { break; };
                        let Some(path) = entry["filePath"].as_str() else { break; };
                        if std::path::Path::new(path).file_name().and_then(|p|p.to_str()) != Some(name)
                            || entry["isfolder"].as_bool().unwrap_or(false) != ticket.folder() { break; }
                        let file = file_identifier(entry);
                        if !valid_query_id(&file) || single_id.is_some() { break; }
                        single_id = Some((file, path.to_owned()));
                    }
                    if book.find(&id).is_some_and(|t| t.stopped()) { continue; }
                    requested.insert(id);
                }
                if let Err(e) = ws_stream.send(Message::Text(outbound)).await {
                    warn!("  OShare WS send error: {e}");
                    break;
                }
            }
            msg_opt = ws_stream.next() => {
                let Some(msg_res) = msg_opt else {
                    info!("  OShare WS stream ended");
                    break;
                };
                match msg_res {
                    Ok(Message::Text(text)) => {
                        if let Some((kind, seq, cmd, json_str)) = parse_ws_command(&text) {
                            info!("  OShare WS parsed: kind={kind} seq={seq} cmd={cmd}");
                            match (kind, cmd) {
                                ("action", "versionNegotiation") => {
                                    let ack = format!(
                                        r#"ack:{seq}:versionNegotiation?{{"protocolVersion":4,"version":2}}"#
                                    );
                                    let _ = ws_tx.send(ack);
                                    negotiated = true;
                                    for pending in queued_after_neg.drain(..) {
                                        let _ = ws_tx.send(pending);
                                    }
                                }
                                ("ack", "downloadRequest") | ("action", "sendRequest") if negotiated => {
                                    let Ok(value) = serde_json::from_str::<serde_json::Value>(json_str) else {continue;};
                                    let id = task_identifier(&value);
                                    if !valid_query_id(&id) || active.contains_key(&id) || active.len() >= 16 {
                                        continue;
                                    }
                                    let ours = requested.remove(&id);
                                    let confirmed = if let DownloadScope::Single(ticket, _) = scope {
                                        if !ours || id != ticket.id() || ticket.stopped() { continue; }
                                        let Some((file_id, path)) = single_id.take() else { break; };
                                        Some((ticket.clone(), path, file_id))
                                    } else { None };
                                    if !ours && (kind == "ack" || book.find(&id).is_some()) { continue; }
                                    let (seq, body) = (seq.to_owned(), json_str.to_owned());
                                    let mut ports = vec![ws_port];
                                    if let DownloadScope::Session(port) = scope {
                                        if port > 0 && port != ws_port { ports.push(port); }
                                    }
                                    let dl_ip = ws_ip.to_string();
                                    let tls = tls_cfg.clone();
                                    let tx = ws_tx.clone();
                                    let jobs = book.clone();
                                    let send_accept = kind == "action";
                                    let task = id.clone();
                                    let handle = downloads.spawn(async move {
                                        let body = if let Some((ticket, path, file_id)) = confirmed {
                                            let manifest = verified_manifest(
                                                value, &task, &path, &file_id, ticket.folder(), tls.clone(), &dl_ip, ws_port,
                                            );
                                            tokio::select! {
                                                _ = ticket.terminated() => return task,
                                                result = manifest => match result {
                                                    Ok(body) => body,
                                                    Err(_) => {
                                                        warn!("OShare single-item manifest unavailable or mismatched");
                                                        ticket.finish("failed", None);
                                                        return task;
                                                    }
                                                },
                                            }
                                        } else { body };
                                        handle_send_request_task(jobs, seq, body, tls, dl_ip, ports, tx, send_accept).await;
                                        task
                                    });
                                    active.insert(id, handle);
                                }
                                ("action", "cancel") | ("action", "status") => {
                                    let Ok(v) = serde_json::from_str::<serde_json::Value>(json_str) else {continue;};
                                    let tid = task_identifier(&v);
                                    if !valid_query_id(&tid) {continue;}
                                    let ack = format!(r#"ack:{seq}:{cmd}?{{"taskId":"{tid}"}}"#);
                                    let _ = ws_tx.send(ack);
                                    // The phone cannot acknowledge a local download as complete.
                                    // Only publication of every requested entry may do that.
                                    if let Some(phase) = terminal_status(cmd,&v).filter(|p| *p != "done") {
                                        if requested.remove(&tid) || active.contains_key(&tid) {
                                            if let Some(t) = book.find(&tid) { t.finish(phase, None); }
                                            if let Some(handle) = active.remove(&tid) { handle.abort(); }
                                        }
                                    }
                                }
                                _ => {}
                            }
                        }
                    }
                    Ok(Message::Binary(bin)) => {
                        info!(
                            "  -> OShare WS RX binary ({}B)",
                            bin.len()
                        );
                    }
                    Ok(Message::Ping(p)) => {
                        let _ = ws_stream.send(Message::Pong(p)).await;
                    }
                    Ok(Message::Close(frame)) => {
                        info!("  OShare WS closed by phone: {:?}", frame);
                        break;
                    }
                    Ok(_) => {}
                    Err(e) => {
                        warn!("  OShare WS read error: {e}");
                        break;
                    }
                }
            }
        }
    }
    if matches!(scope, DownloadScope::Single(..)) {
        let _ = tokio::time::timeout(std::time::Duration::from_secs(1), ws_stream.close(None)).await;
    }
    // Dropping the JoinSet cancels HTTP bodies before this peer's route is reused.
    for id in requested.iter().chain(active.keys()) {
        if let Some(ticket) = book.find(id) { ticket.finish("interrupted", None); }
    }
    drop(downloads);
    while let Ok(frame) = ws_rx.try_recv() {interrupt_download(&book,&frame,"interrupted");}
    Ok(())
}

fn valid_query_id(value: &str) -> bool {
    !value.is_empty() && value.len() <= 256 && value.bytes().all(|b| b.is_ascii_alphanumeric() || b"-._~".contains(&b))
}

async fn handle_send_request_task(
    book: Book,
    seq: String,
    json_str: String,
    tls_cfg: Arc<ClientConfig>,
    dl_ip: String,
    ports_to_try: Vec<u16>,
    ws_tx: mpsc::UnboundedSender<String>,
    send_accept_ack: bool,
) {
    let Ok(data) = serde_json::from_str::<serde_json::Value>(&json_str) else { return; };
    let id = task_identifier(&data);
    let ticket = book.find(&id);
    if ticket.as_ref().is_some_and(Ticket::stopped) { return; }
    let download = receive_files(ticket.clone(), seq, json_str, tls_cfg, dl_ip, ports_to_try, ws_tx, send_accept_ack);
    if let Some(t) = ticket {
        tokio::select! {
            _ = t.terminated() => (),
            _ = download => t.finish("failed", None), // no-op after a successful commit
        }
    } else {
        download.await;
    }
}

fn file_identifier(file: &serde_json::Value) -> String {
    file.get("fileId").or_else(||file.get("id"))
        .and_then(|v|v.as_str().map(str::to_owned).or_else(||v.as_i64().map(|n|n.to_string())))
        .unwrap_or_default()
}

async fn receive_files(
    ticket: Option<Ticket>,
    seq: String,
    json_str: String,
    tls_cfg: Arc<ClientConfig>,
    dl_ip: String,
    ports_to_try: Vec<u16>,
    ws_tx: mpsc::UnboundedSender<String>,
    send_accept_ack: bool,
) {
    let Ok(mut val) = serde_json::from_str::<serde_json::Value>(&json_str) else {
        warn!("  OShare sendRequest invalid JSON");
        return;
    };

    let task_id = val
        .get("taskId")
        .and_then(|v| {
            v.as_str()
                .map(str::to_string)
                .or_else(|| v.as_i64().map(|n| n.to_string()))
        })
        .unwrap_or_default();

    let is_big = val
        .get("isMessageSend")
        .and_then(|v| v.as_str().map(|s| s == "true").or_else(|| v.as_bool()))
        .unwrap_or(false);
    if is_big {
        if let Some(msg_id) = val.get("messageId").and_then(|v| v.as_str()).filter(|s| valid_query_id(s)) {
            let big_path = format!("/bigmessage?taskId={task_id}&messageId={msg_id}");
            for &port in &ports_to_try {
                info!("  OShare fetching bigmessage on :{port}");
                match https_get_bytes(tls_cfg.clone(), &dl_ip, port, &big_path).await {
                    Ok(bytes) => {
                        info!("OShare manifest received ({}B)", bytes.len());
                        if let Ok(parsed) = serde_json::from_slice::<serde_json::Value>(&bytes) {
                            val = parsed;
                        }
                        break;
                    }
                    Err(e) => {
                        warn!("  OShare bigmessage fetch failed on :{port}: {e}");
                    }
                }
            }
        }
    }

    let files_opt = manifest_files(&val).cloned();

    let Some(files) = files_opt else {
        warn!("  OShare sendRequest had no file array");
        return;
    };

    if files.is_empty() || files.len() > 10000 { return; }
    // Pin one destination for the entire manifest, including retries and the
    // final rename of a legacy folder, even when the user changes preferences.
    let inbox = download_dir();
    let assembly = match ticket.as_ref().and_then(Ticket::take_folder_plan) {
        Some(plan) => match plan.assemble(&files, &inbox) {
            Ok(assembly) => Some(assembly),
            Err(error) => {
                warn!(%error, "Refused inconsistent legacy folder manifest");
                return;
            }
        },
        None => None,
    };
    if send_accept_ack && !task_id.is_empty() {
        let ack = format!(r#"ack:{seq}:sendRequest?{{"taskId":"{task_id}","type":1}}"#);
        let _ = ws_tx.send(ack);
    }

    let sem = Arc::new(Semaphore::new(MAX_CONCURRENT_DOWNLOADS));
    let expected_count = files.len();
    if let Some(t) = &ticket {
        let sizes = files.iter().enumerate().map(|(i, f)| {
            assembly.as_ref().and_then(|a| a.targets[i].expected)
                .or_else(|| f.get("size").or_else(|| f.get("fileSize"))
                    .and_then(|v| v.as_u64().or_else(|| v.as_str()?.parse().ok())))
                .unwrap_or(0)
        });
        t.set_total(sizes.fold(0u64, u64::saturating_add));
    }
    let mut handles = tokio::task::JoinSet::new();

    for (index, f) in files.into_iter().enumerate() {
        let file_id = file_identifier(&f);
        let raw_name = f
            .get("fileName")
            .or_else(|| f.get("name"))
            .and_then(|v| v.as_str())
            .unwrap_or("oshare_file.bin");
        let safe_name = PathBuf::from(raw_name)
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("oshare_file.bin")
            .to_string();
        let advertised = f.get("size").or_else(|| f.get("fileSize"))
            .and_then(|v| v.as_u64().or_else(|| v.as_str()?.parse().ok()));
        let is_folder = f
            .get("isFolder").or_else(|| f.get("isfolder"))
            .and_then(|v| v.as_bool())
            .unwrap_or(false);

        let (safe_name, advertised, directory) = if let Some(a) = &assembly {
            let target = &a.targets[index];
            (target.name.clone(), target.expected, Some(target.directory.clone()))
        } else { (safe_name, advertised, None) };

        if !valid_query_id(&task_id) || !valid_query_id(&file_id) {
            warn!("  OShare WS file entry missing taskId/fileId");
            continue;
        }

        let sem_c = sem.clone();
        let tls_c = tls_cfg.clone();
        let ip_c = dl_ip.clone();
        let ports_c = ports_to_try.clone();
        let task_c = task_id.clone();

        let progress = ticket.clone().map(|t| (t, file_id.clone()));
        let root = inbox.clone();
        handles.spawn(async move {
            let _permit = sem_c.acquire().await.ok()?;
            let path = format!("/download?taskId={task_c}&fileId={file_id}");
            for &port in &ports_c {
                let start = Instant::now();
                info!("  OShare HTTPS GET on :{port} (nd_zip={is_folder})");
                match https_download_file(tls_c.clone(), &ip_c, port, &path, &safe_name, is_folder,
                    advertised, progress.clone(), &root, directory.as_deref()).await {
                    Ok((dest, bytes)) => {
                        let secs = start.elapsed().as_secs_f64().max(0.001);
                        let mb_s = (bytes as f64 / (1024.0 * 1024.0)) / secs;
                        info!(
                            "  *** OSHARE DOWNLOADED! *** ({bytes}B in {:.2}s, {:.1} MB/s)",
                            secs, mb_s
                        );
                        return Some((dest.file_name()?.to_string_lossy().into_owned(), bytes));
                    }
                    Err(e) => {
                        warn!("  OShare HTTPS download failed on :{port}: {e}");
                    }
                }
            }
            warn!("  Failed to download on all ports");
            None
        });
    }

    let mut ok_files: Vec<(String, u64)> = Vec::new();
    while let Some(h) = handles.join_next().await {
        if let Ok(Some(res)) = h {
            ok_files.push(res);
        }
    }

    if !task_id.is_empty() && expected_count > 0 && ok_files.len() == expected_count {
        if let (Some(assembly), Some(t)) = (assembly, ticket.as_ref()) {
            let bytes = ok_files.iter().map(|(_,bytes)| *bytes).fold(0u64, u64::saturating_add);
            let Ok(saved) = assembly.publish(&inbox, bytes, t) else { return; };
            ok_files = vec![(saved, bytes)];
        }
        if let Some(t) = &ticket {
            t.finish("done", (ok_files.len() == 1).then(|| ok_files[0].0.clone()));
        }
        let finish = format!(r#"action:0:status?{{"taskId":"{task_id}","type":1}}"#);
        let _ = ws_tx.send(finish);
        if ok_files.len() == 1 {
            notify_file_received(&ok_files[0].0, ok_files[0].1, &inbox);
        } else {
            let total: u64 = ok_files.iter().map(|(_, b)| *b).sum();
            notify_file_received(&format!("{} files", ok_files.len()), total, &inbox);
        }
    }
}

/// Parse `action:<seq>:<cmd>?<json>` or `ack:<seq>:<cmd>?<json>`.
fn parse_ws_command(text: &str) -> Option<(&str, &str, &str, &str)> {
    let (header, json_str) = text.split_once('?')?;
    let mut parts = header.splitn(3, ':');
    let kind = parts.next()?;
    let seq = parts.next()?;
    if !valid_query_id(seq) { return None; }
    let cmd = parts.next()?;
    Some((kind, seq, cmd, json_str))
}

/// Fetch small control payloads (e.g. `/bigmessage`) from the phone's mTLS HTTPS server.
struct LimitedBuffer {
    bytes: Vec<u8>,
    limit: usize,
}

impl Write for LimitedBuffer {
    fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
        if buf.len() > self.limit - self.bytes.len() {
            return Err(std::io::Error::other("OShare response exceeds limit"));
        }
        self.bytes.extend_from_slice(buf);
        Ok(buf.len())
    }
    fn flush(&mut self) -> std::io::Result<()> { Ok(()) }
}

pub async fn https_get_bytes(
    tls_cfg: Arc<ClientConfig>, ip: &str, port: u16, path: &str,
) -> Result<Vec<u8>> {
    https_get_limited(tls_cfg, ip, port, path, 8 * 1024 * 1024).await
}

pub async fn https_get_limited(
    tls_cfg: Arc<ClientConfig>,
    ip: &str,
    port: u16,
    path: &str,
    limit: usize,
) -> Result<Vec<u8>> {
    let connector = TlsConnector::from(tls_cfg);
    let tcp = TcpStream::connect((ip, port)).await?;
    let _ = tcp.set_nodelay(true);
    let server_name = ServerName::try_from("localhost")?;
    let mut tls = connector.connect(server_name, tcp).await?;

    let req = format!(
        "GET {path} HTTP/1.1\r\n\
         Host: localhost\r\n\
         User-Agent: OplusDeviceSpace/1.0\r\n\
         Accept: */*\r\n\
         Connection: close\r\n\r\n"
    );
    tls.write_all(req.as_bytes()).await?;
    tls.flush().await?;

    let mut header_buf = Vec::with_capacity(4096);
    let mut chunk = [0u8; 8192];
    let header_end = loop {
        let n = tls.read(&mut chunk).await?;
        if n == 0 {
            bail!("EOF before HTTP headers completed");
        }
        header_buf.extend_from_slice(&chunk[..n]);
        if let Some(pos) = find_crlf_crlf(&header_buf) {
            break pos;
        }
        if header_buf.len() > 65536 {
            bail!("HTTP response headers too large");
        }
    };

    let headers_str = String::from_utf8_lossy(&header_buf[..header_end]).into_owned();
    let status_line = headers_str.lines().next().unwrap_or("");
    if status_line.split_whitespace().nth(1) != Some("200") {
        bail!("HTTP GET failed: {status_line:?}");
    }
    let is_chunked = is_chunked_encoding(&headers_str);
    let content_length = parse_content_length(&headers_str);

    let initial_body = &header_buf[header_end + 4..];
    if content_length.is_some_and(|n| n > limit as u64) { bail!("OShare response too large"); }
    let mut out = LimitedBuffer {bytes: Vec::new(), limit};
    if is_chunked {
        stream_chunked_to_writer(&mut tls, initial_body, &mut out).await?;
    } else {
        stream_fixed_to_writer(&mut tls, initial_body, content_length, &mut out).await?;
    }
    Ok(out.bytes)
}

/// High-throughput streaming mTLS HTTPS downloader into `~/Downloads/O+Connect/`.
/// - Uses 256 KB read/write buffers + `TCP_NODELAY`.
/// - Requests `nd_zip: false` for single files to avoid redundant ZIP wrapping & 2x disk writes.
/// - Streams both `Content-Length` and `Transfer-Encoding: chunked` directly to disk (constant RAM).
/// - Automatically extracts if the phone still wraps the payload in a ZIP container (`PK\x03\x04`).
pub async fn https_download_file(
    tls_cfg: Arc<ClientConfig>,
    ip: &str,
    port: u16,
    path: &str,
    file_name: &str,
    need_zip: bool,
    expected_size: Option<u64>,
    ticker: Option<(Ticket, String)>,
    inbox: &std::path::Path,
    directory: Option<&std::path::Path>,
) -> Result<(PathBuf, u64)> {
    let connector = TlsConnector::from(tls_cfg);
    let tcp = TcpStream::connect((ip, port)).await?;
    let _ = tcp.set_nodelay(true);
    let server_name = ServerName::try_from("localhost")?;
    let mut tls = connector.connect(server_name, tcp).await?;

    let nd_zip_val = if need_zip { "true" } else { "false" };
    let req = format!(
        "GET {path} HTTP/1.1\r\n\
         Host: localhost\r\n\
         User-Agent: OplusDeviceSpace/1.0\r\n\
         Accept: */*\r\n\
         nd_zip: {nd_zip_val}\r\n\
         Connection: close\r\n\r\n"
    );
    tls.write_all(req.as_bytes()).await?;
    tls.flush().await?;

    let mut header_buf = Vec::with_capacity(4096);
    let mut hdr_chunk = [0u8; 8192];
    let header_end = loop {
        let n = tls.read(&mut hdr_chunk).await?;
        if n == 0 {
            bail!("EOF before HTTP headers completed");
        }
        header_buf.extend_from_slice(&hdr_chunk[..n]);
        if let Some(pos) = find_crlf_crlf(&header_buf) {
            break pos;
        }
        if header_buf.len() > 65536 {
            bail!("HTTP response headers too large");
        }
    };

    let headers_str = String::from_utf8_lossy(&header_buf[..header_end]).into_owned();
    let status_line = headers_str.lines().next().unwrap_or("");
    if status_line.split_whitespace().nth(1) != Some("200") {
        bail!("HTTP download failed: {status_line:?}");
    }
    let is_chunked = is_chunked_encoding(&headers_str);
    let content_length = parse_content_length(&headers_str);
    let resp_nd_zip = headers_str.lines().find_map(|l| {
        let lower = l.to_ascii_lowercase();
        lower.strip_prefix("nd_zip:").map(|v| v.trim().to_string())
    });

    let dl_dir = directory.unwrap_or(inbox).to_path_buf();
    if directory.is_none() { fs::create_dir_all(&dl_dir)?; }
    let stage = DownloadStage::new(&dl_dir)?;
    let tmp_path = stage.0.join("payload");
    if headers_str.lines().any(|line| line.split_once(':').is_some_and(|(key, value)|
            key.trim().eq_ignore_ascii_case("Oshare-Transfer-Type") && value.trim().eq_ignore_ascii_case("folder-stream"))) {
        anyhow::ensure!(directory.is_none(), "unexpected folder inside legacy download");
        anyhow::ensure!(!ticker.as_ref().is_some_and(|(t, _)| t.verify_adb() && !t.folder()),
            "unexpected folder for a verified file");
        let mut writer = folder_stream::Decoder::new(tmp_path, ticker.clone())?;
        let initial = &header_buf[header_end + 4..];
        if is_chunked {
            stream_chunked_to_writer(&mut tls, initial, &mut writer).await?;
        } else {
            stream_fixed_to_writer(&mut tls, initial, content_length, &mut writer).await?;
        }
        let size = writer.finish()?;
        return stage.publish(&dl_dir, file_name, false, true, size, ticker.as_ref().map(|(t,_)|t));
    }
    anyhow::ensure!(need_zip || directory.is_some() || !ticker.as_ref()
        .is_some_and(|(t, _)| t.verify_adb() && t.folder()), "missing verified folder stream");
    let file = stage.create_payload()?;
    let mut writer = CountedWriter {
        writer: BufWriter::with_capacity(IO_BUF_SIZE, file),
        ticker: ticker.clone(), bytes: 0,
    };

    let initial_body = &header_buf[header_end + 4..];
    let total_bytes = if is_chunked {
        stream_chunked_to_writer(&mut tls, initial_body, &mut writer).await?
    } else {
        stream_fixed_to_writer(&mut tls, initial_body, content_length, &mut writer).await?
    };
    writer.flush()?;
    drop(writer);

    // Check whether the phone wrapped the response in a ZIP container (`PK\x03\x04`).
    // Only unwrap when the phone signaled `nd_zip: true` (or omitted it and the file itself isn't a `.zip`).
    let mut magic = [0u8; 4];
    let starts_with_pk = File::open(&tmp_path)
        .and_then(|mut f| f.read_exact(&mut magic))
        .is_ok()
        && magic == *b"PK\x03\x04";
    let should_unzip = starts_with_pk
        && match resp_nd_zip.as_deref() {
            Some("false") | Some("0") => false,
            Some("true") | Some("1") => true,
            _ => need_zip,
        };

    anyhow::ensure!(!need_zip || should_unzip, "missing folder stream or folder archive");
    let name = file_name.to_owned();
    tokio::task::spawn_blocking(move || {
        let expected = if need_zip { None } else { expected_size };
        stage.publish_checked(&dl_dir, &name, should_unzip, need_zip, total_bytes, expected, ticker.as_ref().map(|(t, _)| t))
    }).await?
}

pub(crate) struct DownloadStage(PathBuf);
impl Drop for DownloadStage {
    fn drop(&mut self) { let _ = fs::remove_dir_all(&self.0); }
}

impl DownloadStage {
    pub(crate) fn create_payload(&self) -> Result<File> {
        use std::os::unix::fs::OpenOptionsExt;
        Ok(fs::OpenOptions::new().create_new(true).write(true).mode(0o600)
            .open(self.0.join("payload"))?)
    }

    pub(crate) fn publish_file(&self, dir: &std::path::Path, name: &str, size: u64) -> Result<()> {
        self.publish(dir, name, false, false, size, None)?;
        Ok(())
    }

    pub(crate) fn new(parent: &std::path::Path) -> Result<Self> {
        use std::os::unix::fs::DirBuilderExt;
        let dir = parent.join(format!(".oshare-{:016x}.part", rand::random::<u64>()));
        fs::DirBuilder::new().mode(0o700).create(&dir)?;
        Ok(Self(dir))
    }

    fn publish(&self, dir: &std::path::Path, name: &str, zipped: bool, folder: bool,
               total: u64, ticket: Option<&Ticket>) -> Result<(PathBuf, u64)> {
        self.publish_checked(dir,name,zipped,folder,total,None,ticket)
    }

    fn publish_checked(&self, dir:&std::path::Path,name:&str,zipped:bool,folder:bool,total:u64,
                       expected:Option<u64>,ticket:Option<&Ticket>) -> Result<(PathBuf,u64)> {
        use std::path::{Path, Component};
        let check = || -> Result<()> { if let Some(t) = ticket { t.check()?; } Ok(()) };
        check()?;
        anyhow::ensure!(!name.contains(['/', '\0', '\r', '\n']) && !matches!(name, "." | ".." | ""), "invalid name");
        let mut source = self.0.join("payload");
        let mut size = total;
        if zipped {
            let mut archive = zip::ZipArchive::new(File::open(&source)?)?;
            let entries = self.0.join("entries");
            fs::create_dir(&entries)?;
            size = 0;
            let mut regular = Vec::new();
            let mut buf = vec![0u8; IO_BUF_SIZE];
            anyhow::ensure!(archive.len() <= 100_000, "too many archive entries");
            for i in 0..archive.len() {
                check()?;
                let mut entry = archive.by_index(i)?;
                let rel = entry.enclosed_name().ok_or_else(|| anyhow!("invalid archive path"))?;
                anyhow::ensure!(rel.components().all(|p| matches!(p, Component::Normal(_))) && !entry.is_symlink(), "invalid archive entry");
                let target = entries.join(rel);
                if entry.is_dir() { fs::create_dir_all(&target)?; continue; }
                fs::create_dir_all(target.parent().unwrap())?;
                let mut file = File::create_new(&target)?;
                loop {
                    check()?;
                    let n = entry.read(&mut buf)?;
                    if n == 0 { break; }
                    size = size.checked_add(n as u64).ok_or_else(||anyhow!("invalid archive size"))?;
                    anyhow::ensure!(expected.is_none_or(|s|size<=s), "archive larger than manifest");
                    file.write_all(&buf[..n])?;
                }
                regular.push(target);
            }
            source = if folder {
                let top = entries.join(name);
                if top.is_dir() && fs::read_dir(&entries)?.count() == 1 { top } else { entries }
            } else {
                anyhow::ensure!(regular.len() == 1, "expected one file in archive");
                regular.pop().unwrap()
            };
        }
        check()?;
        anyhow::ensure!(expected.is_none_or(|s|s==size), "download size differs from manifest");
        let stem = if folder { name } else { Path::new(name).file_stem().and_then(|p| p.to_str()).unwrap_or(name) };
        let suffix = &name[stem.len()..];
        for i in 0..10000 {
            let dest = dir.join(if i == 0 { name.to_owned() } else { format!("{stem} ({i}){suffix}") });
            match rename_noreplace(&source, &dest) {
                Ok(()) => return Ok((dest, size)),
                Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
                Err(e) => return Err(e.into()),
            }
        }
        bail!("too many duplicate files")
    }
}

fn rename_noreplace(source: &std::path::Path, target: &std::path::Path) -> std::io::Result<()> {
    use std::os::unix::ffi::OsStrExt;
    use std::ffi::CString;
    let from = CString::new(source.as_os_str().as_bytes())?;
    let to = CString::new(target.as_os_str().as_bytes())?;
    // Both paths live until the syscall returns. Never replace a concurrent download.
    let ret = unsafe { libc::renameat2(libc::AT_FDCWD, from.as_ptr(), libc::AT_FDCWD, to.as_ptr(), libc::RENAME_NOREPLACE) };
    if ret == 0 { Ok(()) } else { Err(std::io::Error::last_os_error()) }
}

async fn stream_fixed_to_writer<R, W>(
    reader: &mut R,
    initial: &[u8],
    content_length: Option<u64>,
    writer: &mut W,
) -> Result<u64>
where
    R: AsyncReadExt + Unpin,
    W: Write,
{
    let mut total: u64 = 0;
    if !initial.is_empty() {
        let take = match content_length {
            Some(cl) => (cl as usize).min(initial.len()),
            None => initial.len(),
        };
        writer.write_all(&initial[..take])?;
        total += take as u64;
    }
    let mut buf = vec![0u8; IO_BUF_SIZE];
    while content_length.map_or(true, |cl| total < cl) {
        let n = reader.read(&mut buf).await?;
        if n == 0 {
            if let Some(cl) = content_length {
                if total < cl {
                    bail!("Transfer cancelled/truncated: received {total}/{cl} bytes");
                }
            }
            break;
        }
        let take = match content_length {
            Some(cl) => ((cl - total) as usize).min(n),
            None => n,
        };
        writer.write_all(&buf[..take])?;
        total += take as u64;
    }
    Ok(total)
}

/// Constant-memory incremental HTTP/1.1 `Transfer-Encoding: chunked` decoder.
async fn stream_chunked_to_writer<R, W>(
    reader: &mut R,
    initial: &[u8],
    writer: &mut W,
) -> Result<u64>
where
    R: AsyncReadExt + Unpin,
    W: Write,
{
    let mut pending = initial.to_vec();
    let mut net_buf = vec![0u8; IO_BUF_SIZE];
    let mut total: u64 = 0;

    loop {
        // 1. Read until we have the `<hex-size>\r\n` line
        let line_end = loop {
            if let Some(pos) = pending.windows(2).position(|w| w == b"\r\n") {
                break pos;
            }
            if pending.len() > 8192 { bail!("Chunk header too long"); }
            let n = reader.read(&mut net_buf).await?;
            if n == 0 {
                bail!("Transfer cancelled/truncated before chunked EOF ({total}B received)");
            }
            pending.extend_from_slice(&net_buf[..n]);
        };
        let size_line = std::str::from_utf8(&pending[..line_end])?
            .split(';')
            .next()
            .unwrap_or("")
            .trim();
        let mut remaining = usize::from_str_radix(size_line, 16)?;
        pending.drain(..line_end + 2);

        if remaining == 0 {
            break;
        }

        // 2. Stream `remaining` bytes directly to `writer`
        while remaining > 0 {
            if pending.is_empty() {
                let n = reader.read(&mut net_buf).await?;
                if n == 0 {
                    bail!("Unexpected EOF inside HTTP chunk ({remaining}B left)");
                }
                let take = n.min(remaining);
                writer.write_all(&net_buf[..take])?;
                total += take as u64;
                remaining -= take;
                if take < n {
                    pending.extend_from_slice(&net_buf[take..n]);
                }
            } else {
                let take = pending.len().min(remaining);
                writer.write_all(&pending[..take])?;
                pending.drain(..take);
                total += take as u64;
                remaining -= take;
            }
        }

        // 3. Consume trailing `\r\n` after chunk payload
        while pending.len() < 2 {
            let n = reader.read(&mut net_buf).await?;
            if n == 0 { bail!("Transfer truncated before chunk delimiter"); }
            pending.extend_from_slice(&net_buf[..n]);
        }
        if !pending.starts_with(b"\r\n") { bail!("Invalid chunk delimiter"); }
        pending.drain(..2);
    }
    Ok(total)
}

fn find_crlf_crlf(buf: &[u8]) -> Option<usize> {
    buf.windows(4).position(|w| w == b"\r\n\r\n")
}

fn is_chunked_encoding(headers: &str) -> bool {
    headers.lines().any(|l| {
        let lower = l.to_ascii_lowercase();
        lower.starts_with("transfer-encoding:") && lower.contains("chunked")
    })
}

fn parse_content_length(headers: &str) -> Option<u64> {
    headers.lines().find_map(|l| {
        let lower = l.to_ascii_lowercase();
        lower
            .strip_prefix("content-length:")
            .and_then(|v| v.trim().parse::<u64>().ok())
    })
}

fn download_dir() -> PathBuf {
    crate::paths::download_dir()
}

fn notify_file_received(file_name: &str, bytes: u64, inbox: &std::path::Path) {
    if cfg!(test) { return; }
    let mb = bytes as f64 / (1024.0 * 1024.0);
    let size_str = if mb >= 1.0 {
        format!("{mb:.2} MB")
    } else {
        format!("{:.1} KB", bytes as f64 / 1024.0)
    };
    let body = format!("已保存 {file_name}（{size_str}）到 {}", inbox.display());
    let _ = std::process::Command::new("notify-send")
        .args(["-a", "OPPO 互联", "已接收手机文件", &body])
        .spawn();
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    #[test]
    fn protocol_status_distinguishes_file_and_task_results() {
        for (code,reason,expected) in [(1,"",Some("done")),(2,"",Some("failed")),
            (3,"user refuse",Some("rejected")),(3,"user interrupt",Some("cancelled")),
            (3,"no enough space",Some("no_space")),(3,"timeout",Some("timeout")),
            (4,"",Some("timeout")),(100,"",Some("cancelled")),(101,"",None)] {
            let body=serde_json::json!({"type":code,"reason":reason});
            assert_eq!(terminal_status("status",&body),expected);
        }
    }

    #[test]
    fn test_edit_upload_manifest_includes_op_file_path_and_target_path() {
        let task = UploadTask {
            ticket: None,
            task_id: "12345".to_string(),
            sender_name: "LinuxPC".to_string(),
            files: vec![UploadFileItem {
                file_id: "12346".to_string(),
                file_name: "笔记.txt".to_string(),
                local_path: PathBuf::from("/tmp/笔记.txt"), alias: None,
                size: 42,
                mime_type: "application/octet-stream".to_string(),
                target_path: Some("/storage/emulated/0/Documents/笔记.txt".to_string()),
                op_file_path: Some("/storage/emulated/0/Documents/笔记.txt".to_string()),
                upt_stamp: Some(1797695800000),
                stamp: Default::default(), folder: None,
            }],
        };
        let manifest: serde_json::Value = serde_json::from_str(&task.manifest_json()).unwrap();
        assert_eq!(manifest["targetPath"], "/storage/emulated/0/Documents/笔记.txt");
        let entry = &manifest["file"][0];
        assert_eq!(entry["targetPath"], "/storage/emulated/0/Documents/笔记.txt");
        assert_eq!(entry["opFilePath"], "/storage/emulated/0/Documents/笔记.txt");
        assert_eq!(entry["macFilePath"], "/tmp/笔记.txt");
        assert_eq!(entry["uptStamp"], 1797695800000u64);
    }

    #[tokio::test]
    async fn test_streaming_chunked_decoder() {
        let wire = b"5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n";
        let mut cursor = std::io::Cursor::new(&wire[..]);
        let mut out = Vec::new();
        let n = stream_chunked_to_writer(&mut cursor, &[], &mut out)
            .await
            .unwrap();
        assert_eq!(n, 11);
        assert_eq!(out, b"hello world");
    }

    #[tokio::test]
    async fn test_truncated_fixed_transfer_fails() {
        let wire = b"partial";
        let mut cursor = std::io::Cursor::new(&wire[..]);
        let mut out = Vec::new();
        let err = stream_fixed_to_writer(&mut cursor, &[], Some(100), &mut out).await;
        assert!(err.is_err());
    }

    #[tokio::test]
    async fn test_truncated_chunked_transfer_fails() {
        let wire = b"5\r\nhello\r\n";
        let mut cursor = std::io::Cursor::new(&wire[..]);
        let mut out = Vec::new();
        let err = stream_chunked_to_writer(&mut cursor, &[], &mut out).await;
        assert!(err.is_err());
    }

    #[test]
    fn phone_supplied_inbox_cannot_select_a_private_or_malformed_path() {
        for path in ["", "/", "/storage/emulated/0", "/storage/emulated/0/Android/data",
                     "/storage/emulated/0/android/obb", "/storage/emulated/0/Download/../a",
                     "/storage/emulated/0//Download", "/storage/emulated/0/a\rb",
                     "/storage/emulated/0/./a", "/storage/emulated/0/a\\b"] {
            assert_eq!(phone_inbox(path), DEFAULT_INBOX, "{path}");
        }
    }

    #[tokio::test]
    async fn quick_send_uses_phone_inbox_but_explicit_import_preserves_target() -> Result<()> {
        let dir = DownloadStage::new(&std::env::temp_dir())?;
        let file = dir.0.join("示例.txt");
        fs::write(&file, "123")?;
        let mut info = test_identity()?;
        info.default_path = "/storage/emulated/0/Download/OPPO 互联/".into();
        let server = OShareUploadServer::start(&info, "127.0.0.1".parse()?).await?;
        let explicit = "/storage/emulated/0/Documents";
        for (target, expected) in [("", info.default_path.trim_end_matches('/')), (explicit, explicit)] {
            let task = server.queue_files(vec![file.clone()], "Linux", target, None).await?;
            let data: serde_json::Value = serde_json::from_str(&task.manifest_json())?;
            assert_eq!(data["targetPath"], format!("{expected}/示例.txt"));
            assert_eq!(data["file"][0]["targetPath"], data["targetPath"]);
        }
        Ok(())
    }

    #[test]
    fn upload_preserves_relative_directories_and_excludes_symlinks() -> Result<()> {
        let stage = DownloadStage::new(&std::env::temp_dir())?;
        let root = stage.0.join("相册");
        for child in ["1", "2"] {
            fs::create_dir_all(root.join(child))?;
            fs::write(root.join(child).join("测试.txt"), child)?;
        }
        fs::write(stage.0.join("elsewhere"), "not selected")?;
        std::os::unix::fs::symlink(stage.0.join("elsewhere"), root.join("link"))?;
        let upload = prepare_upload(vec![root], "Linux".into(), "/storage/emulated/0/DCIM", None, false)?;
        let manifest: serde_json::Value = serde_json::from_str(&upload.manifest_json())?;
        assert_eq!(manifest["fileCount"], 2);
        assert_eq!(manifest["file"][0]["targetPath"], "/storage/emulated/0/DCIM/相册/1/测试.txt");
        assert_eq!(manifest["file"][1]["targetPath"], "/storage/emulated/0/DCIM/相册/2/测试.txt");
        Ok(())
    }

    #[test]
    fn staged_download_never_replaces_another_copy_and_discards_incomplete_entries() -> Result<()> {
        let dir = DownloadStage::new(&std::env::temp_dir())?;
        fs::write(dir.0.join("笔记.txt"), "v1")?;
        {
            let stage = DownloadStage::new(&dir.0)?;
            fs::write(stage.0.join("payload"), "v2")?;
            let (dest, bytes) = stage.publish(&dir.0, "笔记.txt", false, false, 2, None)?;
            assert_eq!(dest, dir.0.join("笔记 (1).txt"));
            assert_eq!(bytes, 2);
            assert_eq!(fs::read_to_string(dest)?, "v2");
            assert_eq!(fs::read_to_string(dir.0.join("笔记.txt"))?, "v1");
        }
        {
            let stage = DownloadStage::new(&dir.0)?;
            let mut zip = zip::ZipWriter::new(File::create_new(stage.0.join("payload"))?);
            for name in ["相册/图片.txt", "../invalid"] {
                zip.start_file(name, zip::write::SimpleFileOptions::default())?;
                zip.write_all(b"incomplete")?;
            }
            zip.finish()?;
            assert!(stage.publish(&dir.0, "相册", true, true, 0, None).is_err());
        }
        assert_eq!(fs::read_dir(&dir.0)?.count(), 2);
        Ok(())
    }

    #[tokio::test]
    async fn truncated_chunk_delimiter_is_rejected() {
        let mut cursor = std::io::Cursor::new(b"4\r\ndata");
        assert!(stream_chunked_to_writer(&mut cursor, &[], &mut Vec::new()).await.is_err());
    }

    pub(crate) fn test_identity() -> Result<OShareInitInfo> {
        let dir = DownloadStage::new(&std::env::temp_dir())?;
        let openssl = |args: &[&str]| -> Result<()> {
            let out = std::process::Command::new("openssl").current_dir(&dir.0).args(args).output()?;
            anyhow::ensure!(out.status.success(), "cannot generate temporary loopback certificate");
            Ok(())
        };
        openssl(&["req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
            "-subj", "/CN=MockPhone", "-nodes", "-keyout", "ca.key", "-out", "ca.pem", "-days", "1"])?;
        openssl(&["req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
            "-subj", "/CN=localhost", "-nodes", "-keyout", "local.key", "-out", "local.csr"])?;
        openssl(&["x509", "-req", "-in", "local.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
            "-CAcreateserial", "-out", "local.pem", "-days", "1"])?;
        Ok(OShareInitInfo {
            client_cert: fs::read_to_string(dir.0.join("local.pem"))?,
            client_pri_key: fs::read_to_string(dir.0.join("local.key"))?,
            ca_cert: fs::read_to_string(dir.0.join("ca.pem"))?,
            ip: "127.0.0.1".into(), port: 0, default_path: String::new(),
            file_mgr_version: 2000, app_name: "Mock".into(), app_version: "1".into(), permissions: 3
        })
    }

    #[tokio::test]
    async fn router_can_cancel_upload_before_enumeration_and_reuse_server() -> Result<()> {
        let root = DownloadStage::new(&std::env::temp_dir())?;
        let dir = root.0.join("资料");
        fs::create_dir(&dir)?;
        fs::write(dir.join("笔记.txt"), b"hello")?;
        let mut router = crate::oshare::OShareRouter::default();
        router.init_info = Some(test_identity()?);
        let ip = "127.0.0.1".parse()?;
        let mut request = crate::transfers::Request {
            edit_guard: None,
            id: "1000000000000000001".into(), device: "mock".into(), op: "put".into(),
            path: dir.to_str().unwrap().into(), target: String::new(), folder: false, verify_adb: false,
        };
        let first = Ticket::new(&request.id, "mock", root.0.join("first"));
        assert!(router.start_transfer(&request, &first, "Linux", ip, "127.0.0.1").await?.is_none());
        assert_eq!(router.preparing.len(), 1);
        first.finish("cancelled", None);
        let (_, result) = router.preparing.join_next().await.unwrap()?;
        assert!(result.is_err());
        assert!(router.upload_server.as_ref().unwrap().tasks.lock().await.is_empty());

        request.id = "1000000000000000002".into();
        let next = Ticket::new(&request.id, "mock", root.0.join("next"));
        router.start_transfer(&request, &next, "Linux", ip, "127.0.0.1").await?;
        let (ticket, result) = router.preparing.join_next().await.unwrap()?;
        assert_eq!(ticket.id(), request.id);
        let frame: serde_json::Value = serde_json::from_slice(&result?)?;
        assert_eq!(frame["body"]["method"], "serverstart");
        let server = router.upload_server.as_ref().unwrap();
        assert_eq!(server.tasks.lock().await[&request.id].total_size(), 5);
        Ok(())
    }

    #[tokio::test]
    async fn thumbnail_requires_correct_phone_ca_and_limited_body() -> Result<()> {
        let info = test_identity()?;
        let other = test_identity()?;
        let listener = TcpListener::bind(("127.0.0.1", 0)).await?;
        let port = listener.local_addr()?.port();
        let accept = TlsAcceptor::from(build_mtls_server_config(&info)?);
        let phone = tokio::spawn(async move {
            assert!(accept.accept(listener.accept().await.unwrap().0).await.is_err());
            for response in [
                "HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\n0123456789",
                "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n4\r\n1234\r\n0\r\n\r\n",
                "HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello",
            ] {
                let mut stream = accept.accept(listener.accept().await.unwrap().0).await.unwrap();
                let mut buf = vec![0; 1024];
                let mut n = 0;
                while !buf[..n].ends_with(b"\r\n\r\n") {
                    let read = stream.read(&mut buf[n..]).await.unwrap();
                    assert_ne!(read, 0);
                    n += read;
                }
                assert!(buf[..n].starts_with(b"GET /thumbnail?id=thum&path=YQ== HTTP/1.1\r\nHost: localhost\r\n"));
                stream.write_all(response.as_bytes()).await.unwrap();
            }
        });
        let path = "/thumbnail?id=thum&path=YQ==";
        assert!(https_get_limited(build_mtls_config(&other)?, &info.ip, port, path, 8).await.is_err());
        let tls = build_mtls_config(&info)?;
        for _ in 0..2 {
            assert!(https_get_limited(tls.clone(), &info.ip, port, path, 8).await.is_err());
        }
        assert_eq!(https_get_limited(tls, &info.ip, port, path, 8).await?, b"hello");
        phone.await?;
        Ok(())
    }

    #[tokio::test]
    async fn real_oshare_tls_websocket_manifest_http_body_ack_and_cancel() -> Result<()> {
        let dir = DownloadStage::new(&std::env::temp_dir())?;
        let info = test_identity()?;
        let server = OShareUploadServer::start(&info, "127.0.0.1".parse()?).await?;
        let tls = build_mtls_config(&info)?;
        let tcp = TcpStream::connect(("127.0.0.1", server.port)).await?;
        let stream = TlsConnector::from(tls.clone()).connect("localhost".try_into()?, tcp).await?;
        let (mut ws, _) = tokio_tungstenite::client_async("wss://localhost/websocket", stream).await?;
        let msg = ws.next().await.unwrap()?.into_text()?;
        assert!(msg.contains("versionNegotiation"));
        ws.send(Message::Text(r#"ack:0:versionNegotiation?{"version":2,"protocolVersion":4}"#.into())).await?;
        let path = dir.0.join("示例.txt");
        let input = " 测试\n".repeat(45000);
        fs::write(&path, input.as_bytes())?;
        let t = Ticket::new("1234567890123456789", "TEST", dir.0.join("job.json"));
        let task = server.queue_files(vec![path.clone()], "Linux", "", Some(t.clone())).await?;
        let frame = ws.next().await.unwrap()?.into_text()?;
        assert!(frame.contains(t.id()));
        let manifest = https_get_bytes(tls.clone(), &info.ip, server.port,
            &format!("/bigmessage?taskId={}", t.id())).await?;
        let manifest: serde_json::Value = serde_json::from_slice(&manifest)?;
        assert_eq!(manifest["fileCount"], 1);
        let data = https_get_bytes(tls, &info.ip, server.port,
            &format!("/download?taskId={}&fileId={}", t.id(), task.files[0].file_id)).await?;
        let mut zip = zip::ZipArchive::new(std::io::Cursor::new(data))?;
        let mut actual = String::new();
        zip.by_name("示例.txt")?.read_to_string(&mut actual)?;
        assert_eq!(actual, input);
        let read = || -> Result<serde_json::Value> {Ok(serde_json::from_slice(&fs::read(dir.0.join("job.json"))?)?)};
        assert_eq!(read()?["state"], "confirming");
        for id in ["unknown",t.id(),t.id()] {
            let receipt = format!(r#"action:1:status?{{"taskId":"{id}","fileId":"{}","type":101}}"#,task.files[0].file_id);
            ws.send(Message::Text(receipt)).await?;
            assert!(ws.next().await.unwrap()?.into_text()?.starts_with("ack:1:status?"));
            assert!(!t.stopped());
            assert_eq!(read()?["state"], "confirming");
        }
        let ack = format!(r#"action:2:status?{{"taskId":"{}","type":1}}"#, t.id());
        ws.send(Message::Text(ack)).await?;
        assert!(ws.next().await.unwrap()?.into_text()?.starts_with("ack:2:status"));
        tokio::time::timeout(std::time::Duration::from_secs(2), t.terminated()).await?;
        assert_eq!(read()?["state"], "done");
        let task = server.queue_files(vec![path], "Linux", "", None).await?;
        assert!(ws.next().await.unwrap()?.into_text()?.contains(&task.task_id));
        server.cancel(&task.task_id).await;
        assert_eq!(ws.next().await.unwrap()?.into_text()?, cancel_message(&task.task_id));
        let tls = build_mtls_config(&info)?;
        assert!(https_get_bytes(tls, &info.ip, server.port,
            &format!("/bigmessage?taskId={}", task.task_id)).await.is_err());
        Ok(())
    }
}

#[cfg(test)]
#[path = "oshare_download_test.rs"]
pub(crate) mod download_test;
