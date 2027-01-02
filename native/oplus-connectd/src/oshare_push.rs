//! Optional PC -> phone transfer on a live OAF management session.
//!
//! OShare 17.20's MacTransferManager.P("serverstart") uses the IP of its
//! authenticated connection and the desktop's port. No preview credentials
//! are used. Recheck both settings and the v2 capability on that same control
//! channel before opening the per-peer desktop listener.
use super::{ManagementCheck, OShareRouter};
use crate::oshare_transfer::{OShareUploadServer, UploadTask};
use crate::transfers::{Request, Ticket};
use anyhow::{ensure, Result};
use serde_json::{json, Value};
use std::net::IpAddr;
use std::sync::Arc;
use std::time::{Duration, Instant};

#[derive(Clone, Copy)]
enum Step {
    Permission,
    CrossFile,
    Capability,
}

enum Source {
    Local(Request, String),
    // Already validated by a live drag and the phone's exact alias list.
    Gesture(UploadTask, String),
}

struct Pending {
    step: Step,
    id: String,
    issued: Instant,
    sid: u16,
    device: String,
    source: Source,
    ticket: Ticket,
    local: IpAddr,
    peer: IpAddr,
}

impl Pending {
    fn query(&mut self, step: Step) -> Vec<u8> {
        self.id = format!("push-{:032x}", rand::random::<u128>());
        self.step = step;
        let (api, body) = match step {
            Step::Permission => ("app.permissions", json!({"type":3,"permissions":3})),
            Step::CrossFile => ("app.permissions", json!({"type":4,"permissions":1})),
            Step::Capability => ("init.capability.sync", json!({"fileMgrVersion":2000})),
        };
        let mut data = json!({
            "api":api, "body":body, "deviceId":self.device, "sessionId":self.id,
            "header":{"clientVersion":"1.0.0","apilevel":"1"}
        });
        data["body"]["deviceId"] = json!(self.device);
        data.to_string().into_bytes()
    }
}

#[derive(Default)]
pub(super) struct Push {
    pending: Option<Pending>,
    active: Option<Ticket>,
    listener: Option<Arc<OShareUploadServer>>,
    idle_since: Option<Instant>,
}

impl Push {
    // Android keeps at most one client WebSocket per desktop. As soon as a
    // full init supersedes this listener, let the current job finish and
    // close its socket before advertising a port for subsequent uploads.
    pub(super) fn retire_if_idle(&mut self) -> bool {
        self.expire();
        if self.pending.is_some() || self.active.is_some() {
            return false;
        }
        self.listener = None;
        self.idle_since = None;
        true
    }

    pub(super) fn expire(&mut self) {
        if let Some(pending) = &self.pending {
            if pending.issued.elapsed() > Duration::from_secs(15) {
                pending.ticket.finish("timeout", None);
            }
            if pending.ticket.stopped() {
                self.pending = None;
            }
        }
        if self.active.as_ref().is_some_and(Ticket::stopped) {
            self.active = None;
            self.idle_since = Some(Instant::now());
        }
        // A phone can reuse the WebSocket to receive the next queued item.
        // Keep the independent server only for a short idle grace period.
        if self.pending.is_none()
            && self.active.is_none()
            && self
                .idle_since
                .is_some_and(|v| v.elapsed() >= Duration::from_secs(12))
        {
            self.listener = None;
            self.idle_since = None;
        }
    }

    pub(super) async fn cancel(&mut self, id: &str) {
        if let Some(server) = &self.listener {
            server.cancel(id).await;
        }
        self.expire();
    }
}

impl OShareRouter {
    pub(super) fn begin_push(
        &mut self,
        request: &Request,
        ticket: &Ticket,
        sender: &str,
        peer: IpAddr,
        local: &str,
    ) -> Result<Vec<u8>> {
        request.validate(&self.peer_device_id)?;
        ensure!(
            matches!(request.op.as_str(), "push" | "push_edit") && ticket.id() == request.id,
            "invalid upload"
        );
        self.begin_upload_check(
            Source::Local(request.clone(), sender.into()),
            ticket,
            peer,
            local,
        )
    }

    pub(crate) fn begin_app_drop(
        &mut self,
        task: UploadTask,
        session: String,
        peer: IpAddr,
        local: &str,
    ) -> Result<Vec<u8>> {
        let ticket = task
            .ticket
            .clone()
            .ok_or_else(|| anyhow::anyhow!("missing drop ticket"))?;
        self.begin_upload_check(Source::Gesture(task, session), &ticket, peer, local)
    }

    fn begin_upload_check(
        &mut self,
        source: Source,
        ticket: &Ticket,
        peer: IpAddr,
        local: &str,
    ) -> Result<Vec<u8>> {
        ticket.check()?;
        self.push.expire();
        let device = crate::discovery::normalize_protocol_device_id(&self.peer_device_id)
            .ok_or_else(|| anyhow::anyhow!("invalid phone"))?;
        let local: IpAddr = local.parse()?;
        ensure!(
            self.management_ready()
                && self.init_info.is_none()
                && self.ctrl_sid.is_some()
                && self.peer_address == Some(peer)
                && local.is_ipv4()
                && peer.is_ipv4()
                && !local.is_unspecified()
                && !peer.is_unspecified()
                && !peer.is_multicast()
                && !local.is_multicast()
                && (self
                    .usb
                    .as_ref()
                    .map_or(!peer.is_loopback(), |link| link.owned_by(&device)
                        && peer.to_string() == link.ip))
                && self.preparing.len() < 8
                && self.push.pending.is_none()
                && self.push.active.is_none(),
            "independent upload unavailable"
        );
        let mut pending = Pending {
            step: Step::Permission,
            id: String::new(),
            issued: Instant::now(),
            sid: self.ctrl_sid.unwrap(),
            device,
            source,
            ticket: ticket.clone(),
            local,
            peer,
        };
        let query = pending.query(Step::Permission);
        self.push.pending = Some(pending);
        Ok(query)
    }

    pub(super) fn push_reply(&mut self, api: &str, data: &Value) -> Option<Vec<Vec<u8>>> {
        let pending = self.push.pending.as_ref()?;
        if data.get("sessionId")?.as_str()? != pending.id {
            return None;
        }
        let expected = match pending.step {
            Step::Capability => "init.capability.sync",
            _ => "app.permissions",
        };
        if expected != api {
            return Some(Vec::new());
        }
        self.push.expire();
        let Some(pending) = self.push.pending.as_mut() else {
            return Some(Vec::new());
        };
        if data["statusCode"] != 0
            || self.peer_address != Some(pending.peer)
            || !self.peer_device_id.eq_ignore_ascii_case(&pending.device)
            || self.ctrl_sid != Some(pending.sid)
            || !matches!(self.management_check, ManagementCheck::Ready)
        {
            pending.ticket.finish("failed", None);
            self.push.pending = None;
            return Some(Vec::new());
        }
        let value = data["result"]["result"].as_i64();
        match pending.step {
            Step::Permission if value == Some(3) => {
                return Some(vec![pending.query(Step::CrossFile)])
            }
            Step::CrossFile if value == Some(1) => {
                return Some(vec![pending.query(Step::Capability)])
            }
            Step::Permission | Step::CrossFile => {
                pending.ticket.finish("rejected", None);
                let state = if matches!(pending.step, Step::CrossFile) && value == Some(0) {
                    ManagementCheck::Disabled
                } else {
                    ManagementCheck::Denied
                };
                self.stop_file_access(state);
                return Some(Vec::new());
            }
            Step::Capability => {
                // 17.20 acknowledges our capabilities with an empty object.
                // It does not grant a preview identity or change fileReady.
                let result = &data["result"];
                if !result.is_object()
                    || result.get("fileMgrVersion").is_some_and(|v| {
                        v.as_i64().or_else(|| v.as_str()?.parse().ok()).unwrap_or(0) < 2000
                    })
                {
                    pending.ticket.finish("failed", None);
                    self.push.pending = None;
                    return Some(Vec::new());
                }
            }
        }
        let pending = self.push.pending.take()?;
        if self.push.listener.is_none() {
            let Ok(server) = OShareUploadServer::independent(pending.local, pending.peer) else {
                pending.ticket.finish("failed", None);
                return Some(Vec::new());
            };
            self.push.listener = Some(Arc::new(server));
        }
        let server = self.push.listener.clone()?;
        self.push.active = Some(pending.ticket.clone());
        self.push.idle_since = None;
        let local = pending.local.to_string();
        match pending.source {
            Source::Local(request, sender) => {
                self.prepare_upload(&request, &pending.ticket, &sender, &local, server);
            }
            Source::Gesture(task, session) => {
                let message = self.build_ws_serverstart_req(&local, server.port, &session);
                let ticket = pending.ticket;
                let usb = self.usb.clone();
                self.preparing.spawn(async move {
                    let result = async {
                        ticket.check()?;
                        if let Some(link) = usb {
                            server.temporary_reverse(&link).await?;
                        }
                        server.enqueue(&task).await?;
                        ticket.check()?;
                        Ok(message)
                    }
                    .await;
                    (ticket, result)
                });
            }
        }
        Some(Vec::new())
    }
}

#[cfg(test)]
#[path = "oshare_push_test.rs"]
mod tests;
