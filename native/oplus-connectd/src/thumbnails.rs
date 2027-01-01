//! OShare's file-manager thumbnail route is separate from /thumbnail?taskId=
//! on the transfer server. Only use the current authenticated phone endpoint.
use crate::{oshare::OShareRouter, oshare_transfer, SharedPeers};
use anyhow::{ensure, Result};
use base64::{engine::general_purpose::STANDARD, Engine};
use serde::Deserialize;
use std::{net::IpAddr, time::Duration};
use tokio::task::JoinSet;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    session: String,
    path: String,
    file_id: String,
}

impl Request {
    fn url(&self) -> Result<String> {
        ensure!(
            self.session.len() == 32 && self.session.bytes().all(|b| b.is_ascii_hexdigit()),
            "bad session"
        );
        ensure!(
            !self.file_id.is_empty()
                && self.file_id.len() <= 128
                && self
                    .file_id
                    .bytes()
                    .all(|c| c.is_ascii_alphanumeric() || b"-_.".contains(&c)),
            "bad file id"
        );
        ensure!(
            self.path.starts_with("/storage/")
                && self.path.len() <= 4096
                && !self.path.chars().any(char::is_control)
                && !self.path.split('/').any(|c| c == ".." || c == "."),
            "bad phone path"
        );
        // render/util/fileOperation.js utf8_to_b64 strips the first slash.
        Ok(format!(
            "/thumbnail?id={}&path={}",
            self.file_id,
            STANDARD.encode(&self.path.as_bytes()[1..])
        ))
    }
}

#[derive(Default)]
pub struct Thumbnails(JoinSet<()>);

impl Thumbnails {
    pub fn request(&mut self, arg: &str, router: &OShareRouter, peers: &SharedPeers, peer: IpAddr) {
        while self.0.try_join_next().is_some() {}
        let Ok(req) = serde_json::from_str::<Request>(arg) else {
            return;
        };
        let Ok(url) = req.url() else {
            return;
        };
        let id = router.peer_device_id.clone();
        let Some(selection) = peers.selected(&id) else {
            return;
        };
        let Some(info) = router.init_info.clone() else {
            return;
        };
        if info.port == 0 || self.0.len() >= 4 {
            return;
        }
        let usb = router.usb.clone();
        let peers = peers.clone();
        self.0.spawn(async move {
            let fetch = async {
                let tls = oshare_transfer::build_mtls_config(&info)?;
                let port = if let Some(link) = usb.filter(|l| l.loopback()) {
                    link.forward(info.port).await?
                } else {
                    info.port
                };
                oshare_transfer::https_get_limited(tls, &peer.to_string(), port, &url, 512 * 1024)
                    .await
            };
            let data = match tokio::time::timeout(Duration::from_secs(10), fetch).await {
                Ok(Ok(data)) => STANDARD.encode(data),
                _ => String::new(),
            };
            if peers.selected(&id) == Some(selection) {
                if let Some(tx) = crate::OSHARE_RX_TX.get() {
                    let _ = tx.send(
                        serde_json::json!({"api":"linux.thumbnail", "deviceId":id,
                        "sessionId":req.session, "image":data})
                        .to_string(),
                    );
                }
            }
        });
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn file_thumbnail_path_matches_renderer_without_leading_slash() {
        let mut req = Request {
            session: "A".repeat(32),
            path: "/storage/emulated/0/DCIM/照片 1.jpg".into(),
            file_id: "thum".into(),
        };
        assert_eq!(
            req.url().unwrap(),
            "/thumbnail?id=thum&path=c3RvcmFnZS9lbXVsYXRlZC8wL0RDSU0v54Wn54mHIDEuanBn"
        );
        req.file_id = "id&t=bad".into();
        assert!(req.url().is_err());
        req.file_id = "15".into();
        req.path = "/storage/../etc/file".into();
        assert!(req.url().is_err());
    }
}
