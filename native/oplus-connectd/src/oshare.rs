use std::collections::HashMap;
use std::io::{IsTerminal, Write};
#[path = "legacy_transfer.rs"]
mod legacy_transfer;
#[path = "oshare_push.rs"]
mod push;
use legacy_transfer::IncomingFile;
use tracing::{info, warn};

/// Connection & mTLS info pushed by the phone in `init.connected` on `app:oshare.mac.agent`.
#[derive(Debug, Clone)]
pub struct OShareInitInfo {
    pub ip: String,
    pub port: u16,
    pub ca_cert: String,
    pub client_cert: String,
    pub client_pri_key: String,
    pub default_path: String,
    pub file_mgr_version: i64,
    pub app_name: String,
    pub app_version: String,
    pub permissions: i64,
}

/// Tracks dynamically created OAF service sessions (`CreateServiceRequest` on `sessionId = 1`)
/// and handles `app:oshare.mac.agent` JSON RPC + legacy OAF FileTransfer.
#[derive(Default)]
pub struct OShareRouter {
    pub foreground: bool,
    pub usb: Option<std::sync::Arc<crate::usb::Link>>,
    pub transfers: crate::transfers::Book,
    /// Maps OAF `session_id` -> `(profile_id, channel_id)`
    sessions: HashMap<u16, (String, u16)>,
    /// Active incoming legacy file transfer (if any)
    active_rx: Option<IncomingFile>,
    /// Latest `init.connected` mTLS & server info from the phone
    pub init_info: Option<OShareInitInfo>,
    /// Primary OShare control session ID (channel 104)
    pub ctrl_sid: Option<u16>,
    management_check: ManagementCheck,
    bootstrap: Bootstrap,
    /// Phone device ID (e.g. "04810748FDFF")
    pub peer_device_id: String,
    pub peer_address: Option<std::net::IpAddr>,
    /// Active OShare WebSocket endpoint `(ip, port)` to avoid duplicate connections
    active_ws_endpoint: Option<(String, u16)>,
    /// Sender into active client WebSocket (for `get <phone_path>` downloadRequest)
    pub ws_client_tx: Option<tokio::sync::mpsc::UnboundedSender<String>>,
    /// Queued `downloadRequest` frames waiting for phone `serverstart`
    pub pending_downloads: Vec<String>,
    pending_verified: Option<VerifiedFile>,
    verified_refresh: Option<tokio::sync::oneshot::Receiver<VerifiedFile>>,
    push: push::Push,
    folder_lookups: HashMap<String, PendingFolder>,
    /// Local mTLS upload server (PC -> Phone)
    pub upload_server: Option<std::sync::Arc<crate::oshare_transfer::OShareUploadServer>>,
    /// Each OAF session owns its preparation jobs. Keep the control loop
    /// responsive to cancellation and pings while a directory is walked.
    pub preparing: tokio::task::JoinSet<(crate::transfers::Ticket, anyhow::Result<Vec<u8>>)>,
    /// Last requested `ls` path (used to label the saved listing state)
    pub last_list_path: String,
}

// OShare 17.20 can accept the control channel, answer file requests and
// still omit init.connected. A permission query grants no transfer identity.
#[derive(Default)]
enum ManagementCheck {
    #[default]
    Idle,
    Waiting(std::time::Instant),
    Permissions(String),
    CrossFile(String),
    Denied,
    Disabled,
    Ready,
}

/// Only re-request connection metadata. Never resubmit file operations or
/// infer transfer readiness from a capability/permission acknowledgement.
#[derive(Default)]
struct Bootstrap {
    advertised: bool,
    permitted_at: Option<std::time::Instant>,
    requested_at: Option<std::time::Instant>,
    attempts: u8,
}

struct PendingFolder {
    root: String,
    album: Option<crate::oshare_transfer::legacy_folder::Album>,
    sender: String,
    ticket: crate::transfers::Ticket,
    started: std::time::Instant,
}

struct VerifiedFile {
    name: String,
    frame: String,
    ticket: crate::transfers::Ticket,
    started: std::time::Instant,
    refreshed: bool,
}

impl Drop for OShareRouter {
    fn drop(&mut self) {
        self.transfers.close();
    }
}

impl OShareRouter {
    pub fn service_accepted(&mut self, profile: &str, sessions: &[u16]) {
        if profile == "app:oshare.mac.agent"
            && self.ctrl_sid.is_some_and(|sid| sessions.contains(&sid))
            && self.init_info.is_none()
            && matches!(self.management_check, ManagementCheck::Idle)
        {
            self.management_check = ManagementCheck::Waiting(std::time::Instant::now());
        }
    }

    pub fn management_query(&mut self, now: std::time::Instant) -> Option<(u16, Vec<u8>)> {
        let ManagementCheck::Waiting(start) = self.management_check else { return None; };
        if self.init_info.is_some() || now.saturating_duration_since(start).as_secs() < 6 {
            return None;
        }
        Some((self.ctrl_sid?, self.permission_request(false)?))
    }

    fn permission_request(&mut self, cross_file: bool) -> Option<Vec<u8>> {
        let device = crate::discovery::normalize_protocol_device_id(&self.peer_device_id)?;
        let session = format!("permissions-{:032x}", rand::random::<u128>());
        // The two read-only requests are distinct. Never send type 4 with
        // a zero mask: that would launch the phone's authorization dialog.
        let (kind, mask) = if cross_file { (4, 1) } else { (3, 3) };
        let request = serde_json::json!({
            "api": "app.permissions", "deviceId": device, "sessionId": session,
            "body": {"deviceId": device, "type": kind, "permissions": mask}
        });
        self.management_check = if cross_file {
            ManagementCheck::CrossFile(session)
        } else {
            ManagementCheck::Permissions(session)
        };
        Some(request.to_string().into_bytes())
    }

    pub fn management_ready(&self) -> bool {
        self.init_info.is_some() || matches!(self.management_check, ManagementCheck::Ready)
    }

    pub fn bootstrap_packet(&mut self, now: std::time::Instant) -> Option<(u16, Vec<u8>)> {
        let sid = self.ctrl_sid?;
        if !self.bootstrap.advertised && matches!(self.management_check, ManagementCheck::Waiting(_)) {
            self.bootstrap.advertised = true;
            return Some((sid, self.build_capability_sync()));
        }
        if let Some(query) = self.management_query(now) {
            return Some(query);
        }
        let delay = *[3, 30].get(self.bootstrap.attempts as usize)?;
        if now.saturating_duration_since(self.bootstrap.permitted_at?).as_secs() < delay {
            return None;
        }
        self.retry_initialization(now)
    }

    pub fn retry_initialization(&mut self, now: std::time::Instant) -> Option<(u16, Vec<u8>)> {
        if self.init_info.is_some() || !matches!(self.management_check, ManagementCheck::Ready)
            || self.bootstrap.requested_at.is_some_and(|last| now.saturating_duration_since(last).as_secs() < 10)
        {
            return None;
        }
        let device = crate::discovery::normalize_protocol_device_id(&self.peer_device_id)?;
        let sid = self.ctrl_sid?;
        self.bootstrap.requested_at = Some(now);
        self.bootstrap.attempts = self.bootstrap.attempts.saturating_add(1);
        let request = serde_json::json!({
            "api":"init.connected", "sessionId":format!("init-{:032x}", rand::random::<u128>()),
            "deviceId": device, "body":{"deviceId":device},
            "header":{"clientVersion":"1.0.0","apilevel":"1"}
        });
        Some((sid, request.to_string().into_bytes()))
    }

    fn stop_file_access(&mut self, state: ManagementCheck) {
        self.bootstrap = Bootstrap::default();
        self.management_check = state;
        self.init_info = None;
        self.transfers.close();
        self.preparing.abort_all();
        self.folder_lookups.clear();
        self.pending_downloads.clear();
        self.pending_verified = None;
        self.verified_refresh = None;
        self.push = push::Push::default();
        self.active_ws_endpoint = None;
        self.ws_client_tx = None;
        self.upload_server = None;
        self.active_rx = None;
        self.last_list_path.clear();
    }

    pub async fn fail_transfer(&mut self, ticket: &crate::transfers::Ticket) {
        ticket.finish("failed", None);
        self.remove_upload(ticket.id()).await;
    }

    pub async fn remove_upload(&mut self,id:&str) {
        self.push.cancel(id).await;
        if let Some(server) = &self.upload_server {
            server.cancel(id).await;
        }
    }

    pub async fn cancel_transfer(&mut self, id: &str) {
        let Some(ticket) = self.transfers.find(id) else { return; };
        if ticket.stopped() { return; }
        ticket.finish("cancelled", None);
        self.remove_upload(id).await;
        if self.pending_verified.as_ref().is_some_and(|pending| pending.ticket.id() == id) {
            self.pending_verified = None;
            return;
        }
        self.folder_lookups.retain(|_, lookup| lookup.ticket.id() != id);
        self.pending_downloads.retain(|p| !p.contains(&format!(r#""taskId":"{id}""#)));
        if let Some(tx) = &self.ws_client_tx {
            let _ = tx.send(crate::oshare_transfer::cancel_message(id));
        }
    }

    pub fn expire_requests(&mut self) {
        if self.init_info.is_some() {
            self.push.retire_if_idle();
        } else {
            self.push.expire();
        }
        // The previous one-shot server can retire just after the phone
        // advertises it. Only retry the service handshake, never file data.
        if let Some(rx) = self.verified_refresh.as_mut() {
            use tokio::sync::oneshot::error::TryRecvError;
            match rx.try_recv() {
                Ok(mut pending) => {
                    self.verified_refresh = None;
                    let ticket = pending.ticket.clone();
                    if !self.management_ready() || self.pending_verified.is_some() || !ticket.verify_adb() {
                        ticket.finish("interrupted", None);
                    } else {
                        pending.refreshed = true;
                        pending.started = std::time::Instant::now();
                        self.pending_verified = Some(pending);
                        let message = self.build_ws_clientstart_req(&format!("oplus-linux-{}-refresh", ticket.id()));
                        self.preparing.spawn(async move { (ticket, Ok(message)) });
                        info!("Refreshing retired OShare endpoint before file request");
                    }
                }
                Err(TryRecvError::Closed) => self.verified_refresh = None,
                Err(TryRecvError::Empty) => {}
            }
        }
        if let Some(pending) = &self.pending_verified {
            if pending.started.elapsed() >= std::time::Duration::from_secs(15) {
                pending.ticket.finish("timeout", None);
            }
            if pending.ticket.stopped() {
                self.pending_verified = None;
            }
        }
        self.folder_lookups.retain(|_, lookup| {
            if lookup.started.elapsed() >= std::time::Duration::from_secs(15) {
                lookup.ticket.finish("timeout", None);
            }
            !lookup.ticket.stopped()
        });
    }

    fn send_download(&mut self, frame: String, session: &str) -> Option<Vec<u8>> {
        if let Some(tx) = &self.ws_client_tx {
            if tx.send(frame.clone()).is_ok() { return None; }
            self.ws_client_tx = None;
            self.active_ws_endpoint = None;
        }
        self.pending_downloads.push(frame);
        Some(self.build_ws_clientstart_req(session))
    }

    pub async fn start_transfer(
        &mut self,
        req: &crate::transfers::Request,
        ticket: &crate::transfers::Ticket,
        sender: &str,
        peer: std::net::IpAddr,
        local: &str,
    ) -> anyhow::Result<Option<Vec<u8>>> {
        let session = format!("oplus-linux-{}", req.id);
        if matches!(req.op.as_str(), "push" | "push_edit") {
            let msg = self.begin_push(req, ticket, sender, peer, local)?;
            return Ok(Some(msg));
        }
        let Some(info) = self.init_info.as_ref() else {
            // A single selected item, never a reusable channel. A folder must
            // arrive as one matching folder, never as an unbound list of files.
            anyhow::ensure!(
                self.management_ready() && self.peer_address == Some(peer)
                    && req.op == "get" && req.folder == ticket.folder() && req.verify_adb && ticket.verify_adb()
                    && req.path.starts_with("/storage/") && req.target.is_empty()
                    && ticket.id() == req.id && self.pending_verified.is_none(),
                "single verified download unavailable"
            );
            let name = std::path::Path::new(&req.path).file_name()
                .and_then(|name| name.to_str()).ok_or_else(|| anyhow::anyhow!("missing file name"))?;
            self.pending_verified = Some(VerifiedFile {
                name: name.to_owned(),
                frame: Self::build_download_request_ws_msg(
                    std::slice::from_ref(&req.path), sender, Some(&req.id), req.folder,
                ),
                ticket: ticket.clone(),
                started: std::time::Instant::now(),
                refreshed: false,
            });
            return Ok(Some(self.build_ws_clientstart_req(&session)));
        };
        if req.op == "get_album" {
            anyhow::ensure!(self.ctrl_sid.is_some() && req.folder && ticket.folder()
                && !req.verify_adb && !ticket.stopped() && ticket.id() == req.id
                && self.folder_lookups.len() < 8, "album download unavailable");
            let album = crate::oshare_transfer::legacy_folder::Album::new(&req.path, &req.target)?;
            let session = format!("album-{:032x}", rand::random::<u128>());
            let request = album.request(&self.peer_device_id, &session);
            self.folder_lookups.insert(session, PendingFolder {
                root:req.path.clone(), album:Some(album), sender:sender.to_owned(), ticket:ticket.clone(),
                started:std::time::Instant::now(),
            });
            return Ok(Some(request));
        }
        if req.op == "get" {
            if req.folder && info.file_mgr_version < 2000 {
                let request = serde_json::json!({
                    "api":"file.list.search", "deviceId":self.peer_device_id, "sessionId":session,
                    "header":{"clientVersion":"1.0.0","apilevel":"1"},
                    "body":{"deviceId":self.peer_device_id,"filePath":[req.path],"folder":false,"transfer":true}
                });
                self.folder_lookups.insert(session, PendingFolder {
                    root:req.path.clone(), album:None, sender:sender.to_owned(), ticket:ticket.clone(),
                    started:std::time::Instant::now(),
                });
                return Ok(Some(request.to_string().into_bytes()));
            }
            let frame = Self::build_download_request_ws_msg(std::slice::from_ref(&req.path), sender, Some(&req.id), req.folder);
            return Ok(self.send_download(frame, &session));
        }
        anyhow::ensure!(self.preparing.len() < 8, "too many pending uploads");
        anyhow::ensure!(self.push.retire_if_idle(), "previous upload still running");
        if self.upload_server.is_none() {
            self.upload_server = Some(crate::oshare_transfer::OShareUploadServer::start(info, peer).await?.into());
        }
        let server = self.upload_server.as_ref().unwrap().clone();
        self.prepare_upload(req, ticket, sender, local, server);
        Ok(None)
    }

    fn prepare_upload(&mut self, req: &crate::transfers::Request, ticket: &crate::transfers::Ticket,
                      sender: &str, local: &str,
                      server: std::sync::Arc<crate::oshare_transfer::OShareUploadServer>) {
        let session = format!("oplus-linux-{}", req.id);
        let message = self.build_ws_serverstart_req(local, server.port, &session);
        let (path, target, edit) = (req.path.clone().into(), req.target.clone(),
            matches!(req.op.as_str(), "put_edit" | "push_edit"));
        let (sender, ticket, usb) = (sender.to_owned(), ticket.clone(), self.usb.clone());
        let independent = matches!(req.op.as_str(), "push" | "push_edit");
        self.preparing.spawn(async move {
            let result = async {
                ticket.check()?;
                if let Some(link) = usb {
                    if independent { server.temporary_reverse(&link).await?; }
                    else { link.reverse(server.port).await?; }
                }
                ticket.check()?;
                if edit {
                    server.queue_edit_file(path, target, &sender, Some(ticket.clone())).await?;
                } else {
                    server.queue_files(vec![path], &sender, &target, Some(ticket.clone())).await?;
                }
                ticket.check()?;
                Ok(message)
            }.await;
            (ticket, result)
        });
    }

    pub fn register_service(&mut self, profile_id: &str, session_ids: &[u16], channel_ids: &[u16]) {
        for (idx, &sid) in session_ids.iter().enumerate() {
            let cid = channel_ids.get(idx).copied().unwrap_or(0);
            info!("  OShareRouter: bound session_id={sid} -> profile={profile_id} channel={cid}");
            self.sessions.insert(sid, (profile_id.to_string(), cid));
            if profile_id == "app:oshare.mac.agent" && cid == 104 {
                self.ctrl_sid = Some(sid);
            }
        }
    }

    pub fn lookup(&self, sid: u16) -> Option<(&str, u16)> {
        self.sessions.get(&sid).map(|(p, c)| (p.as_str(), *c))
    }

    pub fn build_capability_sync(&self) -> Vec<u8> {
        let dev = self.device_id_or_default();
        serde_json::json!({
            "api": "init.capability.sync",
            "body": {
                "fileMgrVersion": 2000,
                "deviceId": dev,
            }
        })
        .to_string()
        .into_bytes()
    }

    pub fn build_file_root_req(&self, session_id: &str) -> Vec<u8> {
        let dev = self.device_id_or_default();
        serde_json::json!({
            "api": "file.root",
            "deviceId": dev,
            "header": {
                "clientVersion": "1.0.0",
                "apilevel": "1"
            },
            "body": {
                "deviceId": dev
            },
            "sessionId": session_id
        })
        .to_string()
        .into_bytes()
    }

    pub fn build_file_path_list_req(
        &self,
        path: &str,
        page_no: u32,
        page_size: u32,
        session_id: &str,
    ) -> Vec<u8> {
        let dev = self.device_id_or_default();
        serde_json::json!({
            "api": "file.path.list",
            "deviceId": dev,
            "header": {
                "clientVersion": "1.0.0",
                "apilevel": "1"
            },
            "body": {
                "pageNo": page_no,
                "pageSize": page_size,
                "pageName": "sn",
                "sortOrder": 0,
                "filePath": path,
                "needThumbnail": false,
                "deviceId": dev
            },
            "sessionId": session_id
        })
        .to_string()
        .into_bytes()
    }

    pub fn build_file_recent_req(&self, session_id: &str) -> Vec<u8> {
        let dev = self.device_id_or_default();
        serde_json::json!({
            "api": "file.recently.list",
            "deviceId": dev,
            "header": {
                "clientVersion": "1.0.0",
                "apilevel": "1"
            },
            "body": {
                "type": 1,
                "deviceId": dev
            },
            "sessionId": session_id
        })
        .to_string()
        .into_bytes()
    }

    pub fn build_ws_clientstart_req(&self, session_id: &str) -> Vec<u8> {
        serde_json::json!({
            "api": "websocket.request",
            "sessionId": session_id,
            "header": {
                "clientVersion": "1.0.0",
                "apilevel": "1"
            },
            "body": {
                "method": "clientstart"
            }
        })
        .to_string()
        .into_bytes()
    }

    pub fn build_ws_serverstart_req(&self, local_ip: &str, port: u16, session_id: &str) -> Vec<u8> {
        serde_json::json!({
            "api": "websocket.request",
            "sessionId": session_id,
            "header": {
                "clientVersion": "1.0.0",
                "apilevel": "1"
            },
            "body": {
                "method": "serverstart",
                "ip": local_ip,
                "port": port
            }
        })
        .to_string()
        .into_bytes()
    }

    /// Build an OShare `downloadRequest` WebSocket frame matching `libOshareLib.dylib`'s
    /// `DownloadFileInfo` (`taskId`, `senderId`, `senderName`, `files: [{ filePath, fileId, fileUri }]`).
    pub fn build_download_request_ws_msg(phone_paths: &[String], sender_name: &str, id: Option<&str>, folder: bool) -> String {
        let payload = Self::download_payload(phone_paths, sender_name, id, folder);
        format!("action:1:downloadRequest?{payload}")
    }

    pub(crate) fn download_payload(phone_paths: &[String], sender_name: &str, id: Option<&str>, folder: bool) -> serde_json::Value {
        let now_ns = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_nanos() as u64)
            .unwrap_or(1);
        let files: Vec<serde_json::Value> = phone_paths
            .iter()
            .enumerate()
            .map(|(i, p)| {
                let mut file = serde_json::json!({
                    "filePath": p,
                    "fileId": format!("{}", now_ns.wrapping_add(i as u64 + 1)),
                    "fileUri": ""
                });
                if folder {
                    file["isfolder"] = true.into();
                    file["name"] = serde_json::json!(std::path::Path::new(p).file_name().and_then(|n| n.to_str()));
                }
                file
            })
            .collect();
        serde_json::json!({
            "taskId": id.map(str::to_owned).unwrap_or_else(|| now_ns.to_string()),
            "senderId": crate::paths::device_id(),
            "senderName": sender_name,
            "files": files
        })
    }

    fn device_id_or_default(&self) -> &str {
        if self.peer_device_id.is_empty() {
            "04810748FDFF"
        } else {
            &self.peer_device_id
        }
    }

    /// Handle an incoming (decrypted & decompressed) payload on a registered dynamic OAF session.
    /// Returns zero or more JSON reply payloads to send back on the same `session_id`.
    pub fn handle_data(&mut self, sid: u16, data: &[u8]) -> Vec<Vec<u8>> {
        let (profile, channel) = match self.sessions.get(&sid) {
            Some((p, c)) => (p.clone(), *c),
            None => return Vec::new(),
        };

        // File content may itself be valid JSON. A different service must
        // never contribute bytes to an existing transfer.
        if self.active_rx.as_ref().is_some_and(|rx| rx.profile == profile)
            && self.ctrl_sid != Some(sid) {
            let rx = self.active_rx.take().unwrap();
            match rx.append(data) {
                Ok((pending, replies)) => {
                    self.active_rx = pending;
                    return replies;
                }
                Err(error) => warn!(%error, "Discarded incomplete OAF file"),
            }
            return Vec::new();
        }
        if let Ok(val) = serde_json::from_slice::<serde_json::Value>(data) {
            if let Some(api) = val.get("api").and_then(|v| v.as_str()) {
                return self.handle_oshare_api(sid, api, &val);
            }
            if val["msgId"] == "filetransfer-setup-req" && self.active_rx.is_none() {
                match IncomingFile::begin(profile, &val, crate::paths::download_dir()) {
                    Ok((pending, replies)) => {
                        self.active_rx = pending;
                        return replies;
                    }
                    Err(error) => warn!(%error, "OAF file setup failed"),
                }
            }
        }
        info!("OShare service data sid={sid}, channel={channel}, size={}", data.len());
        Vec::new()
    }

    fn handle_oshare_api(&mut self, sid: u16, api: &str, val: &serde_json::Value) -> Vec<Vec<u8>> {
        if self.ctrl_sid == Some(sid) {
            if let Some(replies) = self.push_reply(api, val) {
                return replies;
            }
        }
        let status = val.get("statusCode").and_then(|v| v.as_i64()).unwrap_or(-1);
        match api {
            "app.permissions" if self.ctrl_sid == Some(sid) && self.init_info.is_none() => {
                let (session, cross_file) = match &self.management_check {
                    ManagementCheck::Permissions(id) => (id, false),
                    ManagementCheck::CrossFile(id) => (id, true),
                    _ => return vec![],
                };
                if val["sessionId"].as_str() != Some(session.as_str()) { return vec![]; }
                let value = val["result"]["result"].as_i64();
                self.management_check = match (status, cross_file, value) {
                    (0, false, Some(3)) => return self.permission_request(true).into_iter().collect(),
                    (0, true, Some(1)) => {
                        self.bootstrap.permitted_at = Some(std::time::Instant::now());
                        ManagementCheck::Ready
                    }
                    (0, true, Some(0)) => ManagementCheck::Disabled,
                    _ => ManagementCheck::Denied,
                };
            }
            "push.cross.switch" | "push.state.changed" if self.ctrl_sid == Some(sid)
                && (api == "push.cross.switch" || val["result"]["type"] == 0) => {
                match val["result"]["state"].as_i64() {
                    Some(0) => self.stop_file_access(ManagementCheck::Disabled),
                    Some(1) if matches!(self.management_check, ManagementCheck::Disabled | ManagementCheck::Denied) => {
                        // A switch event alone never restores access or stale TLS credentials.
                        return self.permission_request(false).into_iter().collect();
                    }
                    _ => {}
                }
            }
            "file.list.search" | "album.set" if self.ctrl_sid == Some(sid) => {
                let Some(session) = val["sessionId"].as_str() else { return Vec::new(); };
                if self.folder_lookups.get(session).is_none_or(|q| q.album.is_some() != (api == "album.set")) {
                    return Vec::new();
                }
                let Some(mut lookup) = self.folder_lookups.remove(session) else { return Vec::new(); };
                if lookup.ticket.stopped() { return Vec::new(); }
                let plan = if let Some(mut album) = lookup.album.take() {
                    match album.advance(&self.peer_device_id, &lookup.root, val) {
                        Ok(true) => album.finish(&lookup.root, &lookup.sender, lookup.ticket.id()),
                        Ok(false) => {
                            let next = format!("album-{:032x}", rand::random::<u128>());
                            let request = album.request(&self.peer_device_id, &next);
                            lookup.album = Some(album);
                            lookup.started = std::time::Instant::now();
                            self.folder_lookups.insert(next, lookup);
                            return vec![request];
                        }
                        Err(error) => Err(error),
                    }
                } else {
                    crate::oshare_transfer::legacy_folder::Plan::from_listing(
                        &lookup.root, val, &lookup.sender, lookup.ticket.id(),
                    )
                };
                match plan {
                    Ok((plan, frame)) => {
                        lookup.ticket.set_folder_plan(plan);
                        return self.send_download(frame, &format!("oplus-linux-{}",lookup.ticket.id())).into_iter().collect();
                    }
                    Err(error) => {
                        warn!(%error, "Invalid folder listing");
                        lookup.ticket.finish("failed", None);
                    }
                }
            }
            "init.connected" if self.ctrl_sid == Some(sid) => {
                if status != 0 || matches!(self.management_check, ManagementCheck::Disabled) {
                    return vec![];
                }
                if let Some(res) = val.get("result").filter(|r| r.is_object()) {
                    // OShare uses -1 for the default (enabled) cross-file switch.
                    // Older clients may omit it entirely.
                    if res.get("crossLinkState").is_some_and(|v| !matches!(v.as_i64(), Some(-1 | 1))) {
                        self.stop_file_access(ManagementCheck::Disabled);
                        return vec![];
                    }
                    let Some(permissions) = res["permissions"].as_i64() else { return vec![]; };
                    if permissions != 3 {
                        self.stop_file_access(ManagementCheck::Denied);
                        return vec![];
                    }
                    let Some(port) = res["port"].as_u64().and_then(|p| u16::try_from(p).ok()).filter(|p| *p > 0) else {
                        return vec![];
                    };
                    let info_obj = OShareInitInfo {
                        ip: res.get("ip").and_then(|v| v.as_str()).unwrap_or("").to_string(),
                        port,
                        ca_cert: res.get("caCert").and_then(|v| v.as_str()).unwrap_or("").to_string(),
                        client_cert: res.get("clientCert").and_then(|v| v.as_str()).unwrap_or("").to_string(),
                        client_pri_key: res.get("clientPriKey").and_then(|v| v.as_str()).unwrap_or("").to_string(),
                        default_path: res
                            .get("defaultPath")
                            .and_then(|v| v.as_str())
                            .unwrap_or("/storage/emulated/0/Download/OPPO Connect")
                            .to_string(),
                        file_mgr_version: res.get("fileMgrVersion").and_then(|v| v.as_i64().or_else(||v.as_str()?.parse().ok())).unwrap_or(0),
                        app_name: res.get("appName").and_then(|v| v.as_str()).unwrap_or("").to_string(),
                        app_version: res.get("appVersion").and_then(|v| v.as_str()).unwrap_or("").to_string(),
                        permissions,
                    };
                    if crate::oshare_transfer::build_mtls_config(&info_obj).is_err() {
                        warn!("Ignoring incomplete OShare transfer identity");
                        return vec![];
                    }
                    info!(
                        "  *** OSHARE READY! *** {} v{} @ https://{}:{} (fileMgrVersion={}, perms={})",
                        info_obj.app_name,
                        info_obj.app_version,
                        info_obj.ip,
                        info_obj.port,
                        info_obj.file_mgr_version,
                        info_obj.permissions,
                    );
                    self.push.retire_if_idle();
                    self.init_info = Some(info_obj);
                    self.management_check = ManagementCheck::Ready;
                    self.ctrl_sid = Some(sid);
                    info!("  Interactive CLI ready! Type: root | ls [path] | recent | get <phone_path> | put <local_path> | help");
                    let mut replies = Vec::new();
                    if !self.bootstrap.advertised {
                        self.bootstrap.advertised = true;
                        replies.push(self.build_capability_sync());
                    }
                    replies.push(self.build_file_root_req("oplus-linux-root-1"));
                    return replies;
                }
            }
            "file.root" if self.management_ready() && std::io::stdout().is_terminal() => {
                info!("  === PHONE STORAGE ROOTS (status={status}) ===");
                if let Some(arr) = val
                    .pointer("/result/data")
                    .and_then(|v| v.as_array())
                {
                    for item in arr {
                        let name = item.get("name").or_else(|| item.get("fileName")).and_then(|v| v.as_str()).unwrap_or("?");
                        let path = item.get("path").or_else(|| item.get("filePath")).and_then(|v| v.as_str()).unwrap_or("");
                        let cat = item.get("category").or_else(|| item.get("type")).map(|v| v.to_string()).unwrap_or_default();
                        let _ = writeln!(std::io::stdout(), "    - {name:?}  path={path:?}  type={cat}");
                    }

                }
            }
            "file.path.list" | "file.category.query"
                if self.foreground && self.management_ready() && self.ctrl_sid == Some(sid) => {
                let items = val
                    .pointer("/result/data/result")
                    .and_then(|v| v.as_array())
                    .or_else(|| val.pointer("/result/data").and_then(|v| v.as_array()));
                if let Some(arr) = items {
                    info!("  === PHONE FILES ({api}, {} items, status={status}) ===", arr.len());
                    let base = self.last_list_path.clone();
                    let mut norm: Vec<serde_json::Value> = Vec::new();
                    for item in arr.iter() {
                        let is_dir = item.get("isDir").or_else(|| item.get("folder")).or_else(|| item.get("isFolder")).and_then(|v| v.as_bool()).unwrap_or(false)
                            || item.get("fileType").and_then(|v| v.as_str()).map(|s| s == "files" || s == "folder" || s == "dir" || s == "directory").unwrap_or(false);
                        let name = item.get("fileName").or_else(|| item.get("name")).and_then(|v| v.as_str()).unwrap_or("?");
                        let size = item.get("fileSize").or_else(|| item.get("size")).and_then(|v| v.as_u64()).unwrap_or(0);
                        let raw_path = item.get("filePath").or_else(|| item.get("path")).and_then(|v| v.as_str()).unwrap_or("");
                        let path = if raw_path.is_empty() {
                            format!("{}/{}", base.trim_end_matches('/'), name)
                        } else {
                            raw_path.to_string()
                        };
                        let display_name = if !is_dir {
                            std::path::Path::new(&path)
                                .file_name()
                                .and_then(|n| n.to_str())
                                .unwrap_or(name)
                        } else {
                            name
                        };
                        // Only the interactive CLI needs per-file output. Never
                        // send directory contents to the desktop client's log.
                        if std::io::stdout().is_terminal() {
                            let tag = if is_dir { "[DIR] " } else { "[FILE]" };
                            let _ = writeln!(std::io::stdout(), "    {tag} {display_name:?} ({size}B)  {path:?}");
                        }
                        norm.push(serde_json::json!({
                            "name": display_name,
                            "is_dir": is_dir,
                            "size": size,
                            "path": path,
                        }));
                    }
                    let _ = crate::paths::write_private(
                        &crate::paths::runtime_file("oplus-connectd-files.json"),
                        &serde_json::json!({
                            "path": base,
                            "status": status,
                            "items": norm,
                        })
                        .to_string(),
                    );
                } else {
                    info!("  -> OShare {api} (status={status}): no listing");
                }
            }
            "websocket.request" if self.ctrl_sid == Some(sid) => {
                if let Some(body) = val.get("body") {
                    let method = body.get("method").and_then(|v| v.as_str()).unwrap_or("");
                    // Use the authenticated connection's route. A USB phone
                    // can announce its Wi-Fi address while using a cable.
                    let Some(address) = self.peer_address else {return Vec::new();};
                    let ip = address.to_string();
                    let port = body.get("port").and_then(|v| v.as_u64().and_then(|n|n.try_into().ok())).unwrap_or(0);
                    info!(
                        "  *** OSHARE WEBSOCKET REQUEST *** method={method:?} endpoint={ip}:{port}"
                    );
                    if method == "serverstart" && !ip.is_empty() && port > 0 {
                        if let Some(pending) = self.pending_verified.take() {
                            if self.management_ready() && pending.ticket.verify_adb() {
                                let (tx, rx) = tokio::sync::oneshot::channel();
                                self.verified_refresh = Some(rx);
                                let book = self.transfers.clone();
                                let usb = self.usb.clone();
                                tokio::spawn(async move {
                                    let retry = crate::oshare_transfer::download_verified_file(
                                        &ip, port, &pending.name, &pending.frame, &pending.ticket, book, usb,
                                    ).await;
                                    if retry && !pending.refreshed {
                                        if let Err(file) = tx.send(pending) {
                                            file.ticket.finish("interrupted", None);
                                        }
                                    } else if retry {
                                        pending.ticket.finish("interrupted", None);
                                    }
                                });
                            } else {
                                pending.ticket.finish("interrupted", None);
                            }
                            return vec![];
                        }
                        if self.active_ws_endpoint.as_ref() == Some(&(ip.clone(), port)) && self.ws_client_tx.as_ref().is_some_and(|tx| !tx.is_closed()) {
                            info!("  OShare WS already connected to {ip}:{port}, reusing existing session");
                            if let Some(ref tx) = self.ws_client_tx {
                                for pending in self.pending_downloads.drain(..) {
                                    let _ = tx.send(pending);
                                }
                            }
                        } else if let Some(ref init_info) = self.init_info {
                            self.active_ws_endpoint = Some((ip.clone(), port));
                            let pending = std::mem::take(&mut self.pending_downloads);
                            let tx = crate::oshare_transfer::spawn_ws_client(
                                ip,
                                port,
                                init_info.clone(),
                                pending,
                                self.transfers.clone(),
                                self.usb.clone(),
                            );
                            self.ws_client_tx = Some(tx);
                        } else {
                            warn!("  Cannot start OShare WS client: init.connected not received yet");
                        }
                    }
                }
            }
            other => {
                info!("OShare API {other:?} (status={status})");
            }
        }
        Vec::new()
    }
}

#[cfg(test)]
mod management_tests {
    use super::*;
    use serde_json::{json, Value};
    use std::time::{Duration, Instant};

    const PROFILE: &str = "app:oshare.mac.agent";
    const DEVICE: &str = "02112233AABB";

    fn channel() -> OShareRouter {
        let mut router = OShareRouter::default();
        router.peer_device_id = DEVICE.into();
        router.register_service(PROFILE, &[10, 11], &[104, 110]);
        router
    }

    fn delayed(router: &mut OShareRouter) -> Value {
        router.service_accepted(PROFILE, &[10, 11]);
        let now = Instant::now();
        assert!(router.management_query(now).is_none());
        let later = now + Duration::from_secs(7);
        let (sid, bytes) = router.management_query(later).unwrap();
        assert_eq!(sid, 10);
        assert!(router.management_query(later).is_none());
        let request: Value = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(request["api"], "app.permissions");
        assert_eq!(request["deviceId"], DEVICE);
        assert_eq!(request["body"], json!({"deviceId":DEVICE,"type":3,"permissions":3}));
        json!({"api":"app.permissions","sessionId":request["sessionId"],"statusCode":0,"result":{"result":3}})
    }

    fn switch_reply(router: &mut OShareRouter, permissions: &Value) -> Value {
        let replies = router.handle_data(10, permissions.to_string().as_bytes());
        assert_eq!(replies.len(), 1);
        let request: Value = serde_json::from_slice(&replies[0]).unwrap();
        assert_eq!(request["api"], "app.permissions");
        assert_eq!(request["body"], json!({"deviceId":DEVICE,"type":4,"permissions":1}));
        assert_ne!(request["sessionId"], permissions["sessionId"]);
        assert!(!router.management_ready());
        json!({"api":"app.permissions","sessionId":request["sessionId"],"statusCode":0,"result":{"result":1}})
    }

    fn initialization() -> Value {
        let identity = crate::oshare_transfer::tests::test_identity().unwrap();
        json!({"api":"init.connected","statusCode":0,"result":{
            "permissions":3,"port":49897,"fileMgrVersion":2000,"crossLinkState":-1,
            "caCert":identity.ca_cert,"clientCert":identity.client_cert,"clientPriKey":identity.client_pri_key
        }})
    }

    #[test]
    fn permission_reply_is_bound_to_the_control_channel_and_query() {
        let mut router = channel();
        router.service_accepted("another.agent", &[10]);
        router.service_accepted(PROFILE, &[11]);
        assert!(router.management_query(Instant::now() + Duration::from_secs(30)).is_none());
        let reply = delayed(&mut router);
        let mut wrong = reply.clone();
        wrong["sessionId"] = json!("another");
        router.handle_data(10, wrong.to_string().as_bytes());
        router.handle_data(11, reply.to_string().as_bytes());
        assert!(!router.management_ready());
        let switch = switch_reply(&mut router, &reply);
        router.handle_data(10, reply.to_string().as_bytes());
        router.handle_data(11, switch.to_string().as_bytes());
        assert!(!router.management_ready());
        router.handle_data(10, switch.to_string().as_bytes());
        assert!(router.management_ready());
        assert!(router.init_info.is_none());
        router.handle_data(10, initialization().to_string().as_bytes());
        assert_eq!(router.init_info.as_ref().unwrap().file_mgr_version, 2000);
    }

    #[test]
    fn invalid_or_disabled_switch_cannot_grant_management() {
        for (status, state) in [(0, 0), (0, -1), (0, 3), (1, 1)] {
            let mut router = channel();
            let permission = delayed(&mut router);
            let mut reply = switch_reply(&mut router, &permission);
            let valid = reply.clone();
            reply["result"]["result"] = json!(state);
            reply["statusCode"] = json!(status);
            router.handle_data(10, reply.to_string().as_bytes());
            router.handle_data(10, valid.to_string().as_bytes());
            assert!(!router.management_ready());
        }
    }

    #[tokio::test]
    async fn stale_endpoint_refresh_keeps_confirmation_and_honors_cancellation() {
        let mut router = channel();
        router.management_check = ManagementCheck::Ready;
        for cancelled in [true, false] {
            let path = std::env::temp_dir().join(format!("oppo-ticket-{}", rand::random::<u64>()));
            let ticket = crate::transfers::Ticket::verified("1234567890123456789", DEVICE, path.clone());
            let (tx, rx) = tokio::sync::oneshot::channel();
            router.verified_refresh = Some(rx);
            assert!(tx.send(VerifiedFile {
                name: "sample.bin".into(), frame: "original".into(), ticket: ticket.clone(),
                started: Instant::now(), refreshed: false,
            }).is_ok());
            if cancelled { ticket.finish("cancelled", None); }
            router.expire_requests();
            router.expire_requests();
            if cancelled {
                assert!(router.preparing.is_empty() && router.pending_verified.is_none());
            } else {
                let pending = router.pending_verified.as_ref().unwrap();
                assert!(pending.refreshed && pending.ticket.verify_adb());
                assert_eq!(pending.frame, "original");
                let (job, message) = router.preparing.join_next().await.unwrap().unwrap();
                assert_eq!(job.id(), ticket.id());
                let start: Value = serde_json::from_slice(&message.unwrap()).unwrap();
                assert_eq!(start["body"]["method"], "clientstart");
                assert!(router.preparing.is_empty());
                ticket.finish("cancelled", None);
            }
            std::fs::remove_file(path).unwrap();
        }
    }

    #[test]
    fn switch_off_clears_access_and_rejects_late_results() {
        let mut router = channel();
        let init = initialization().to_string();
        router.handle_data(10, init.as_bytes());
        assert!(router.management_ready());
        router.handle_data(10, br#"{"api":"push.state.changed","result":{"state":0,"type":1}}"#);
        let off = br#"{"api":"push.cross.switch","result":{"state":0}}"#;
        router.handle_data(11, off);
        assert!(router.management_ready());
        router.handle_data(10, off);
        router.handle_data(10, init.as_bytes());
        assert!(!router.management_ready());
        assert!(router.init_info.is_none());
        let on = br#"{"api":"push.state.changed","result":{"type":0,"state":1}}"#;
        let request = router.handle_data(10, on);
        let request: Value = serde_json::from_slice(&request[0]).unwrap();
        assert_eq!(request["body"]["type"], 3);
        assert!(router.handle_data(10, on).is_empty());
        assert!(!router.management_ready());
    }

    #[test]
    fn initialization_checks_status_permissions_port_and_tls_material() {
        let good = initialization();
        for (field, value) in [
            ("permissions", json!(0)), ("permissions", json!(1)), ("permissions", json!(2)),
            ("crossLinkState", json!(0)), ("port", json!(0)), ("port", json!(65536)),
            ("port", json!("49897")), ("port", json!(null)), ("caCert", json!("")),
            ("caCert", json!("-----BEGIN CERTIFICATE-----\nAA==\n-----END CERTIFICATE-----\n")),
            ("clientPriKey", json!("")), ("clientCert", json!("invalid")),
        ] {
            let mut router = channel();
            let mut bad = good.clone();
            bad["result"][field] = value;
            router.handle_data(10, bad.to_string().as_bytes());
            assert!(!router.management_ready(), "accepted invalid {field}");
            assert!(router.init_info.is_none());
        }
        let mut router = channel();
        let mut bad = good;
        bad["statusCode"] = json!(1);
        router.handle_data(10, bad.to_string().as_bytes());
        assert!(!router.management_ready());
    }

    #[test]
    fn missing_permissions_and_failed_replies_never_enable_management() {
        for (status, mask) in [(0, 0), (0, 1), (0, 2), (1, 3)] {
            let mut router = channel();
            let mut reply = delayed(&mut router);
            let ok = reply.clone();
            reply["statusCode"] = json!(status);
            reply["result"]["result"] = json!(mask);
            router.handle_data(10, reply.to_string().as_bytes());
            router.handle_data(10, ok.to_string().as_bytes());
            assert!(!router.management_ready());
            assert!(router.init_info.is_none());
        }
    }

    #[test]
    fn bootstrap_retries_are_bounded_authorized_and_stop_on_initialization_or_revocation() {
        for revoked in [false, true] {
            let mut router = channel();
            let now = Instant::now();
            assert!(router.bootstrap_packet(now).is_none());
            router.service_accepted(PROFILE, &[10, 11]);
            let (sid, bytes) = router.bootstrap_packet(now).unwrap();
            assert_eq!(sid, 10);
            let capability: Value = serde_json::from_slice(&bytes).unwrap();
            assert_eq!(capability["api"], "init.capability.sync");
            assert!(!router.management_ready());
            let reply = delayed(&mut router);
            let switch = switch_reply(&mut router, &reply);
            assert!(router.retry_initialization(now).is_none());
            router.handle_data(10, switch.to_string().as_bytes());
            let step = |s| now + Duration::from_secs(s);
            let mut previous = Value::Null;
            for seconds in [5, 35] {
                let (sid, bytes) = router.bootstrap_packet(step(seconds)).unwrap();
                assert_eq!(sid, 10);
                let request: Value = serde_json::from_slice(&bytes).unwrap();
                assert_eq!(request["api"], "init.connected");
                assert_eq!(request["body"], json!({"deviceId":DEVICE}));
                assert_ne!(request["sessionId"], previous);
                previous = request["sessionId"].clone();
                assert!(router.retry_initialization(step(seconds + 1)).is_none());
                assert!(router.init_info.is_none());
            }
            assert!(router.bootstrap_packet(step(90)).is_none());
            assert!(router.retry_initialization(step(91)).is_some());
            if revoked {
                router.handle_data(10, br#"{"api":"push.cross.switch","result":{"state":0}}"#);
            }
            let replies = router.handle_data(10, initialization().to_string().as_bytes());
            assert_eq!(router.init_info.is_some(), !revoked);
            assert_eq!(replies.len(), usize::from(!revoked));
            assert!(router.retry_initialization(step(110)).is_none());
            assert!(router.bootstrap_packet(step(110)).is_none());
        }
    }

    #[test]
    fn normal_initialization_needs_no_extra_permission_request() {
        let mut router = channel();
        router.service_accepted(PROFILE, &[10]);
        router.handle_data(10, br#"{"api":"init.connected","result":{}}"#);
        assert!(!router.management_ready());
        router.handle_data(10, initialization().to_string().as_bytes());
        assert!(router.management_ready());
        assert!(router.management_query(Instant::now() + Duration::from_secs(30)).is_none());
    }
}
