//! ColorOS 17 PcCastDropHandler accepts a point on the primary display.
//! The phone then asks for those exact URIs with websocket.request/downloadFile.
//! They are random aliases, never paths usable to read files on the desktop.
use super::{folder_stream::Stamp, *};
use crate::{
    cast_apps::Launch,
    databus::DataBusMsg,
    key_mouse::{Gesture, Session},
    oshare::OShareRouter,
    paths, transfers,
};
use anyhow::ensure;
use serde::Deserialize;
use serde_json::{json, Value};
use std::{collections::HashSet, os::unix::fs::MetadataExt, time::Duration};

const WAIT: Duration = Duration::from_secs(35);

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Local {
    path: String,
    dev: u64,
    ino: u64,
    size: u64,
    changed: i64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Request {
    id: String,
    device: String,
    selection: u64,
    instance: String,
    #[serde(default)]
    rotation: u32,
    #[serde(default)]
    x: u32,
    #[serde(default)]
    y: u32,
    #[serde(default)]
    width: u32,
    #[serde(default)]
    height: u32,
    files: Vec<Local>,
}

impl Request {
    pub fn register(&self, router: &OShareRouter) -> Result<Ticket> {
        let path = self
            .files
            .first()
            .ok_or_else(|| anyhow!("no files"))?
            .path
            .clone();
        let req = transfers::Request {
            id: self.id.clone(),
            device: self.device.clone(),
            op: "put".into(),
            path,
            target: String::new(),
            folder: false,
            verify_adb: false,
            edit_guard: None,
        };
        router.transfers.register(&req, &router.peer_device_id)
    }
}

struct Pending {
    instance: String,
    epoch: u64,
    rotation: u32,
    aliases: Vec<String>,
    created: Instant,
    ticket: Ticket,
    task: Option<UploadTask>,
    gesture: Option<Gesture>,
}

impl Pending {
    fn live(
        &self,
        live: Option<&Launch>,
        keyboard: Option<&Session>,
        selection: Option<u64>,
    ) -> bool {
        if self.gesture.is_some() {
            return selection == Some(self.epoch)
                && keyboard.is_some_and(|k| k.live(self.epoch, &self.instance));
        }
        self.matches(live, selection, screen())
    }

    fn matches(&self, live: Option<&Launch>, selected: Option<u64>, screen: Option<u32>) -> bool {
        selected == Some(self.epoch)
            && screen == Some(self.rotation)
            && live.is_some_and(|launch| {
                launch.cid == 0
                    && launch.app.is_empty()
                    && !launch.game
                    && launch.instance == self.instance
                    && launch.selection == selected
            })
    }

    fn prepare(r: Request, ticket: Ticket, sender: String, inbox: String) -> Result<(Self, Value)> {
        ensure!(
            (1..=16).contains(&r.files.len())
                && r.rotation < 4
                && (128..=16384).contains(&r.width)
                && (128..=16384).contains(&r.height)
                && r.x < r.width
                && r.y < r.height,
            "invalid drop"
        );
        Self::files(r, ticket, sender, inbox, false)
    }

    fn files(
        r: Request,
        ticket: Ticket,
        sender: String,
        inbox: String,
        keyboard: bool,
    ) -> Result<(Self, Value)> {
        ensure!(
            (1..=16).contains(&r.files.len()) && r.id == ticket.id(),
            "invalid file list"
        );
        let token = hex::encode(rand::random::<[u8; 16]>());
        let mut files = vec![];
        let mut names = HashSet::new();
        let mut aliases = vec![];
        let mut info = vec![];
        let mut total = 0u64;
        for source in r.files {
            ticket.check()?;
            let path = PathBuf::from(&source.path);
            ensure!(
                path.is_absolute()
                    && !source.path.contains(['\n', '\r', '\0'])
                    && !path
                        .components()
                        .any(|c| c == std::path::Component::ParentDir),
                "invalid source"
            );
            let name = path
                .file_name()
                .and_then(|v| v.to_str())
                .ok_or_else(|| anyhow!("no file name"))?
                .to_owned();
            ensure!(
                name.len() <= 255
                    && !name.starts_with('.')
                    && !name.contains('\\')
                    && !name.chars().any(|c| c.is_control()
                        || matches!(c,'\u{202a}'..='\u{202e}'|'\u{2066}'..='\u{2069}'))
                    && names.insert(name.to_lowercase()),
                "ambiguous name"
            );
            let meta = fs::symlink_metadata(&path)?;
            ensure!(
                meta.is_file()
                    && meta.dev() == source.dev
                    && meta.ino() == source.ino
                    && meta.len() == source.size
                    && meta.ctime() as i128 * 1_000_000_000 + meta.ctime_nsec() as i128
                        == source.changed as i128,
                "source changed"
            );
            total = total
                .checked_add(meta.len())
                .filter(|v| *v <= i32::MAX as u64)
                .ok_or_else(|| anyhow!("Android cast drag size limit"))?;
            let stamp = Stamp::from(&meta);
            stamp.open(&path)?;
            let alias = format!("/OPPOConnect/{token}/{name}");
            info.push(json!({"name":name,"uri":alias,"size":source.size}));
            aliases.push(alias.clone());
            files.push(UploadFileItem {
                file_id: (1_000_000_000_000_000_000u64
                    + rand::random::<u64>() % 8_000_000_000_000_000_000)
                    .to_string(),
                mime_type: guess_mime(&name).to_owned(),
                local_path: path,
                target_path: Some(format!("{}/{}", inbox.trim_end_matches('/'), name)),
                file_name: name,
                size: source.size,
                stamp,
                folder: None,
                op_file_path: None,
                upt_stamp: None,
                alias: Some(alias),
            });
        }
        ticket.set_total(total);
        let gesture = keyboard.then(|| Gesture::new(ticket.clone()));
        let data = if let Some(g) = &gesture {
            json!({"msg_type":"drag_started","version":10,"msg_sequence":0,"drag_task_id":g.task(),
                "payload":{"content_type":"file","caller":"kms","file_info":info,"thumbnail":"",
                "initiator_device_info":{"device_type":6,"device_id":paths::device_id(),"device_name":sender}}})
        } else {
            json!({"msg_type":"drag_pc_cast_dropped","version":10,"msg_sequence":0,
                "payload":{"content_type":"file","caller":"pc_cast","x":r.x,"y":r.y,"file_info":info}})
        };
        let task = UploadTask {
            ticket: Some(ticket.clone()),
            task_id: String::new(),
            sender_name: sender,
            files,
        };
        Ok((
            Self {
                instance: r.instance,
                epoch: r.selection,
                rotation: r.rotation,
                aliases,
                created: Instant::now(),
                ticket,
                task: Some(task),
                gesture,
            },
            data,
        ))
    }

    fn claim(&mut self, value: &Value, used: &mut HashSet<i64>) -> Option<(UploadTask, String)> {
        let body = &value["body"];
        if self.ticket.stopped()
            || self.gesture.as_ref().is_some_and(|g| !g.released())
            || self.created.elapsed() >= WAIT
            || value["api"] != "websocket.request"
            || body["method"] != "downloadFile"
            || body["pcFilePaths"] != json!(self.aliases)
        {
            return None;
        }
        let session = value["sessionId"].as_str()?;
        if session.len() != 10 || !session.bytes().all(|b| b.is_ascii_digit()) {
            return None;
        }
        // OShare SdkDownloadExecutor uses String.valueOf(SecureRandom.nextLong()).
        let wire = body["taskId"].as_str()?;
        let id = wire.parse::<i64>().ok()?;
        if id.to_string() != wire || used.len() >= 4096 || used.contains(&id) {
            return None;
        }
        let mut task = self.task.take()?;
        used.insert(id);
        task.task_id = wire.into();
        Some((task, session.into()))
    }
}

fn screen() -> Option<u32> {
    if fs::read(paths::runtime_file("privacy-0.flag")).ok()? != b"0" {
        return None;
    }
    fs::read_to_string(paths::runtime_file("oplus-connectd-rotation-0.flag"))
        .ok()?
        .trim()
        .parse()
        .ok()
}

#[derive(Default)]
pub struct Slot {
    active: Option<Pending>,
    used: HashSet<i64>,
}

impl Slot {
    pub async fn begin(
        &mut self,
        request: Request,
        ticket: Ticket,
        router: &OShareRouter,
        sender: &str,
        peer: [u8; 6],
        live: Option<&Launch>,
        keyboard: Option<&Session>,
        selection: Option<u64>,
    ) -> Result<DataBusMsg> {
        ensure!(
            router.ctrl_sid.is_some()
                && router.management_ready()
                && selection == Some(request.selection)
                && if let Some(k) = keyboard {
                    k.live(request.selection, &request.instance)
                        && request.width == 0
                        && request.height == 0
                        && request.x == 0
                        && request.y == 0
                        && request.rotation == 0
                } else {
                    router.usb.is_none()
                        && live.is_some_and(|l| l.instance == request.instance && !l.game)
                }
                && self.active.as_ref().is_none_or(|p| p.ticket.stopped()),
            "no matching screen or keyboard session"
        );
        let sender = sender.to_owned();
        let inbox = router
            .init_info
            .as_ref()
            .map(|info| phone_inbox(&info.default_path))
            .unwrap_or(DEFAULT_INBOX)
            .to_owned();
        let kms = keyboard.is_some();
        let (pending, value) = tokio::time::timeout(
            Duration::from_secs(2),
            tokio::task::spawn_blocking(move || {
                if kms {
                    Pending::files(request, ticket, sender, inbox, true)
                } else {
                    Pending::prepare(request, ticket, sender, inbox)
                }
            }),
        )
        .await???;
        ensure!(pending.live(live, keyboard, selection), "stale drop");
        pending.ticket.check()?;
        let now = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)?
            .as_millis() as u64;
        self.active = Some(pending);
        Ok(DataBusMsg::build_topic_data_json(
            paths::device_id_bytes(),
            peer,
            "Oplus_MacConnect",
            "drag_drop_service",
            value,
            now,
        ))
    }

    pub fn arm(&self, keyboard: &Session) -> Result<()> {
        let p = self.active.as_ref().ok_or_else(|| anyhow!("no drop"))?;
        ensure!(
            keyboard.live(p.epoch, &p.instance),
            "keyboard session closed"
        );
        keyboard.arm(
            p.gesture
                .clone()
                .ok_or_else(|| anyhow!("wrong drop type"))?,
        )
    }

    pub async fn sync(
        &mut self,
        router: &mut OShareRouter,
        live: Option<&Launch>,
        keyboard: Option<&Session>,
        selection: Option<u64>,
    ) {
        let Some(p) = self.active.as_ref() else {
            return;
        };
        let expired = p.task.is_some() && p.created.elapsed() >= WAIT;
        if expired
            || p.ticket.stopped()
            || !router.management_ready()
            || !p.live(live, keyboard, selection)
        {
            p.ticket
                .finish(if expired { "timeout" } else { "interrupted" }, None);
            router.remove_upload(p.ticket.id()).await;
            self.active = None;
        }
    }

    pub async fn receive(
        &mut self,
        router: &mut OShareRouter,
        raw: &[u8],
        local: &str,
        peer: std::net::IpAddr,
        live: Option<&Launch>,
        keyboard: Option<&Session>,
        selection: Option<u64>,
    ) -> Option<Vec<u8>> {
        let p = self.active.as_mut()?;
        if raw.len() > 32768 || p.task.is_none() || !p.live(live, keyboard, selection) {
            return None;
        }
        let value = serde_json::from_slice::<Value>(raw).ok()?;
        let (task, session) = p.claim(&value, &mut self.used)?;
        let result: Result<Vec<u8>> = async {
            let Some(info) = router.init_info.as_ref() else {
                return router.begin_app_drop(task, session, peer, local);
            };
            if router.upload_server.is_none() {
                router.upload_server = Some(OShareUploadServer::start(info, peer).await?.into());
            }
            let server = router.upload_server.as_ref().unwrap();
            if let Some(link) = &router.usb {
                link.reverse(server.port).await?;
            }
            ensure!(p.live(live, keyboard, selection), "screen changed");
            server.enqueue(&task).await?;
            Ok(router.build_ws_serverstart_req(local, server.port, &session))
        }
        .await;
        if result.is_err() {
            p.ticket.finish("failed", None);
        }
        result.ok()
    }
}

#[cfg(test)]
#[path = "cast_drop_test.rs"]
mod tests;

#[cfg(test)]
pub(crate) fn synthetic_task(ticket: Ticket, path: &std::path::Path) -> Result<UploadTask> {
    let m = fs::metadata(path)?;
    let request = Request {
        id: ticket.id().into(),
        device: "02112233AABB".into(),
        selection: 1,
        instance: "0123456789abcdef".into(),
        rotation: 0,
        x: 10,
        y: 20,
        width: 1080,
        height: 2160,
        files: vec![Local {
            path: path.to_str().unwrap().into(),
            dev: m.dev(),
            ino: m.ino(),
            size: m.len(),
            changed: m.ctime() * 1_000_000_000 + m.ctime_nsec(),
        }],
    };
    let (mut pending, _) = Pending::prepare(request, ticket, "PC".into(), DEFAULT_INBOX.into())?;
    let req = json!({"api":"websocket.request","sessionId":"0123456789","body":{"method":"downloadFile",
        "taskId":"-733393020324115031","pcFilePaths":pending.aliases}});
    Ok(pending.claim(&req, &mut HashSet::new()).unwrap().0)
}

impl OShareUploadServer {
    pub(crate) async fn enqueue(&self, task: &UploadTask) -> Result<()> {
        let mut tasks = self.tasks.lock().await;
        ensure!(!tasks.contains_key(&task.task_id), "conflicting transfer");
        if let Some(t) = &task.ticket {
            t.check()?;
        }
        let id = task.task_id.clone();
        tasks.insert(id.clone(), task.clone());
        if self.pending_ws_tx.send(task.clone()).is_err() {
            tasks.remove(&id);
            bail!("transfer closed");
        }
        Ok(())
    }
}
