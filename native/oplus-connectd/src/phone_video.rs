//! OShare's video.request returns an identity for one preview. It belongs
//! exclusively to /video on the authenticated peer, even without a transfer
//! initialization. Never advertise it to file transfers or IPC clients.
use crate::{
    oshare::{OShareInitInfo, OShareRouter},
    paths, SharedPeers,
};
use anyhow::{ensure, Context, Result};
use serde::Deserialize;
use serde_json::{json, Value};
use std::{net::IpAddr, time::Duration};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::{TcpListener, UnixStream},
    sync::oneshot,
    task::JoinHandle,
    time::timeout,
};

#[path = "phone_video_http.rs"]
mod http;

const WAIT: Duration = Duration::from_secs(15);
const MAX_SIZE: u64 = 1 << 40;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    key: String,
    selection: u64,
    path: String,
    size: u64,
}

impl Request {
    fn format(&self) -> Option<&'static str> {
        if self.key.len() != 32
            || !self.key.bytes().all(|b| b.is_ascii_hexdigit())
            || self.path.len() > 4096
            || self.path.chars().any(char::is_control)
            || !crate::transfers::shared_item(&self.path)
            || !(1025..=MAX_SIZE).contains(&self.size)
        {
            return None;
        }
        match self.path.rsplit_once('.')?.1.to_ascii_lowercase().as_str() {
            "mp4" | "mov" | "3gp" | "m4v" => Some("mp4"),
            "mkv" | "webm" => Some("mkv"),
            "avi" => Some("avi"),
            _ => None,
        }
    }

    fn packet(&self, device: &str, session: &str, id: &str) -> Vec<u8> {
        json!({"api":"video.request","deviceId":device,"sessionId":session,
            "body":{"deviceId":device,"videoId":id,"videoPath":self.path},
            "header":{"clientVersion":"1.0.0","apilevel":"1"}})
        .to_string()
        .into_bytes()
    }
}

struct Active {
    selection: u64,
    session: String,
    offer: Option<oneshot::Sender<Value>>,
    job: JoinHandle<()>,
}

impl Drop for Active {
    fn drop(&mut self) {
        self.job.abort();
    }
}

#[derive(Default)]
pub struct Preview(Option<Active>);

impl Preview {
    pub fn sync(&mut self, router: &OShareRouter, peers: &SharedPeers) {
        if self.0.as_ref().is_some_and(|active| {
            active.job.is_finished()
                || !router.management_ready()
                || peers.selected(&router.peer_device_id) != Some(active.selection)
        }) {
            self.0 = None;
        }
    }

    pub async fn start(
        &mut self,
        arg: &str,
        router: &OShareRouter,
        peers: &SharedPeers,
        peer: IpAddr,
    ) -> Option<(u16, Vec<u8>)> {
        self.start_at(arg, router, peers, peer, &paths::runtime_dir())
            .await
    }

    async fn start_at(
        &mut self,
        arg: &str,
        router: &OShareRouter,
        peers: &SharedPeers,
        peer: IpAddr,
        directory: &std::path::Path,
    ) -> Option<(u16, Vec<u8>)> {
        let sid = router.ctrl_sid?;
        if !router.management_ready() || arg.len() > 16384 {
            return None;
        }
        let req = serde_json::from_str::<Request>(arg).ok()?;
        let extension = req.format()?;
        let device = crate::discovery::normalize_protocol_device_id(&router.peer_device_id)?;
        let selection = req.selection;
        let is_current = || peers.selected(&router.peer_device_id) == Some(selection);
        if !is_current() {
            return None;
        }
        let socket = directory.join(format!("video-{}.sock", req.key));
        let control = timeout(Duration::from_millis(250), UnixStream::connect(socket))
            .await
            .ok()?
            .ok()?;
        if !is_current() {
            return None;
        }
        let id = format!("{:010}", rand::random::<u64>() % 10_000_000_000);
        let session = format!("video-{:032x}", rand::random::<u128>());
        let packet = req.packet(&device, &session, &id);
        let (tx, rx) = oneshot::channel();
        let link = router.usb.clone();
        let peers = peers.clone();
        let owner = router.peer_device_id.clone();
        let job = tokio::spawn(async move {
            let (mut reader, mut writer) = control.into_split();
            let mut stop = [0; 1];
            let serve = async {
                let (listener, video) = timeout(WAIT, async {
                    let response = rx.await?;
                    let mut info = video_identity(&response)?;
                    if let Some(link) = link.filter(|l| l.loopback()) {
                        info.port = link.forward(info.port).await?;
                    }
                    let video = http::Video::open(peer, info, id, extension, req.size).await?;
                    let listener = TcpListener::bind(("127.0.0.1", 0)).await?;
                    Ok::<_, anyhow::Error>((listener, video))
                })
                .await??;
                ensure!(peers.selected(&owner) == Some(selection));
                let line = json!({"port":listener.local_addr()?.port(), "path":video.path()})
                    .to_string()
                    + "\n";
                writer.write_all(line.as_bytes()).await?;
                video.serve(listener).await
            };
            let lost = async {
                while peers.selected(&owner) == Some(selection) {
                    tokio::time::sleep(Duration::from_millis(200)).await;
                }
            };
            // This socket lives only for the preview. Closing the dialog, a Qt
            // crash, revocation or switching peers drops all player connections.
            tokio::select! {
                _ = reader.read(&mut stop) => {}
                _ = lost => {}
                _ = serve => {}
            }
        });
        self.0 = Some(Active {
            selection,
            session,
            offer: Some(tx),
            job,
        });
        Some((sid, packet))
    }

    // Called only for decrypted responses on the authenticated control SID.
    pub fn receive(&mut self, plain: &[u8], router: &OShareRouter, peers: &SharedPeers) {
        self.sync(router, peers);
        let Some(active) = self.0.as_mut() else {
            return;
        };
        if active.offer.is_none() || plain.len() > 65536 {
            return;
        }
        let Ok(body) = serde_json::from_slice::<Value>(plain) else {
            return;
        };
        if body["api"] == "video.request" && body["sessionId"] == active.session {
            if let Some(tx) = active.offer.take() {
                let _ = tx.send(body);
            }
        }
    }
}

fn video_identity(response: &Value) -> Result<OShareInitInfo> {
    ensure!(response["statusCode"].as_i64() == Some(0));
    let body = &response["result"];
    let port = u16::try_from(body["port"].as_u64().context("port")?)?;
    ensure!(port >= 1024);
    // Ignore any reported address. The endpoint is always the OAF peer or
    // the authorized USB forwarding link. The credentials live only in RAM.
    let field = |key: &str| {
        body[key]
            .as_str()
            .filter(|s| !s.is_empty())
            .map(String::from)
            .context("identity")
    };
    Ok(OShareInitInfo {
        ip: String::new(),
        port,
        ca_cert: field("caCert")?,
        client_cert: field("clientCert")?,
        client_pri_key: field("clientPriKey")?,
        default_path: String::new(),
        permissions: 0,
        file_mgr_version: 0,
        app_name: String::new(),
        app_version: String::new(),
    })
}

#[cfg(test)]
#[path = "phone_video_test.rs"]
mod tests;
