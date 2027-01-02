//! One worker per foreground epoch. D-Bus delays must not block the OAF
//! receive loop. The Qt list remains independent of desktop toast lifetimes.
use super::{center::*, NotificationEvent as Event, OutboundNotifMsg, TOPIC_NOTIF_SUB};
use crate::peers::{SyncKind, SyncScope};
use crate::{clipboard::ClipboardBridge, SharedPeers};
use base64::Engine;
use futures_util::StreamExt;
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    io::Write,
    os::unix::fs::OpenOptionsExt,
    sync::{
        atomic::{AtomicU64, Ordering},
        Arc,
    },
    time::{Duration, Instant},
};
use tokio::{sync::mpsc, time::timeout};
use tracing::{info, warn};
use zbus::{zvariant::Value as Variant, Connection};

const DESKTOP: &str = "org.freedesktop.Notifications";
const PATH: &str = "/org/freedesktop/Notifications";
const LOCK: &str = "org.freedesktop.ScreenSaver";

enum Input {
    Incoming(Event, Instant, u64),
    Command(String, String),
}

enum Signal {
    Action(u32, String),
    Closed(u32, u32),
}

pub struct NotificationManager {
    peers: SharedPeers,
    clipboard: ClipboardBridge,
    out: mpsc::UnboundedSender<(SyncScope, OutboundNotifMsg)>,
    current: Option<(SyncScope, mpsc::Sender<Input>)>,
    calls: Arc<AtomicU64>,
}

impl NotificationManager {
    pub fn new(
        peers: SharedPeers,
        clipboard: ClipboardBridge,
        out: mpsc::UnboundedSender<(SyncScope, OutboundNotifMsg)>,
    ) -> Self {
        Self {
            peers,
            clipboard,
            out,
            current: None,
            calls: Arc::new(AtomicU64::new(0)),
        }
    }

    pub fn sync(&mut self, device: &str, game: bool) {
        let Some(selection) = self.peers.sync_scope(device, SyncKind::Notifications) else {
            self.current = None;
            return;
        };
        if game {
            if self.current.take().is_some() {
                self.peers.sync_snapshot(device, selection, &json!([]));
            }
            return;
        }
        if self
            .current
            .as_ref()
            .is_some_and(|(epoch, tx)| *epoch == selection && !tx.is_closed())
        {
            return;
        }
        let (tx, rx) = mpsc::channel(24);
        self.current = Some((selection, tx));
        let worker = Worker {
            peers: self.peers.clone(),
            device: device.to_owned(),
            scope: selection,
            clipboard: self.clipboard.clone(),
            out: self.out.clone(),
            dbus: None,
            rows: Vec::new(),
            policy: Policy::read(false, false),
            calls: self.calls.clone(),
            call_revision: self.calls.load(Ordering::SeqCst),
        };
        tokio::spawn(worker.run(rx));
    }

    pub fn event(&mut self, event: Event) {
        // Do not leave a delayed incoming event in the channel for a
        // worker to show after a short-lived sharing session has ended.
        if crate::share_privacy::suppressed() {
            return;
        }
        if let Some((_, tx)) = &self.current {
            if matches!(event, Event::InCall(_)) {
                self.calls.fetch_add(1, Ordering::SeqCst);
            }
            if tx
                .try_send(Input::Incoming(
                    event,
                    Instant::now(),
                    self.calls.load(Ordering::SeqCst),
                ))
                .is_err()
            {
                warn!("Notification queue full");
                self.current = None;
            }
        }
    }

    pub fn command(&self, verb: &str, arg: &str) {
        if crate::share_privacy::suppressed() {
            return;
        }
        if let Some((_, tx)) = &self.current {
            if arg.len() <= 8192 {
                let _ = tx.try_send(Input::Command(verb.to_owned(), arg.to_owned()));
            }
        }
    }
}

struct Worker {
    peers: SharedPeers,
    device: String,
    scope: SyncScope,
    clipboard: ClipboardBridge,
    out: mpsc::UnboundedSender<(SyncScope, OutboundNotifMsg)>,
    dbus: Option<Connection>,
    rows: Vec<Row>,
    policy: Policy,
    calls: Arc<AtomicU64>,
    call_revision: u64,
}

impl Worker {
    fn current(&self) -> bool {
        !self.out.is_closed()
            && self.peers.sync_scope(&self.device, SyncKind::Notifications) == Some(self.scope)
    }

    async fn run(mut self, mut rx: mpsc::Receiver<Input>) {
        self.dbus = timeout(Duration::from_secs(1), Connection::session())
            .await
            .ok()
            .and_then(Result::ok);
        let (tx, mut signals) = mpsc::channel(64);
        if let Some(conn) = self.dbus.clone() {
            tokio::spawn(listen(conn, tx));
        }
        let mut tick = tokio::time::interval(Duration::from_secs(1));
        tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
        let mut visible = None;
        let mut discard_before = None;
        let mut privacy = tokio::time::interval(Duration::from_millis(150));
        privacy.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
        enum Work {
            Signal(Signal),
            Input(Input),
            Tick,
        }
        while self.current() {
            if self.rows.is_empty() {
                visible = None;
            }
            let work = tokio::select! {
                value=rx.recv()=>match value {Some(v)=>Work::Input(v),None=>break},
                Some(signal)=signals.recv()=>Work::Signal(signal),
                _=tick.tick()=>Work::Tick,
                _=privacy.tick(), if visible.is_some() => {
                    if !crate::share_privacy::suppressed() { continue; }
                    Work::Tick
                }
            };
            if rx.is_closed() || !self.current() {
                break;
            }
            if let Work::Input(Input::Incoming(_, received, _)) = &work {
                if discard_before.is_some_and(|cutoff| *received <= cutoff) {
                    continue;
                }
            }
            // Take the display lease before checking for a concurrent start.
            // Keep it until both the Qt snapshot and D-Bus popups are gone.
            if visible.is_none() && matches!(work, Work::Input(Input::Incoming(..))) {
                visible = crate::share_privacy::visible().ok();
                if visible.is_none() {
                    continue;
                }
            }
            if crate::share_privacy::suppressed() {
                discard_before = Some(Instant::now());
                self.suppress_for_sharing().await;
                continue;
            }
            let unlocked = if self.rows.is_empty() && matches!(work, Work::Tick) {
                self.policy.unlocked
            } else {
                unlocked(self.dbus.as_ref()).await
            };
            let policy = Policy::read(false, unlocked);
            if !self.current() || rx.is_closed() {
                break;
            }
            if !policy.enabled && self.rows.is_empty() {
                self.policy = policy;
                continue;
            }
            if self.policy != policy {
                self.policy = policy;
                self.publish();
                self.close_toasts().await;
                if !policy.enabled {
                    self.rows.clear();
                    continue;
                }
            }
            let mut changed = false;
            for i in (0..self.rows.len()).rev() {
                if self.rows[i].expired() {
                    self.remove(i).await;
                    changed = true;
                }
            }
            match work {
                Work::Tick => {}
                Work::Input(Input::Incoming(event, received, revision)) => {
                    if matches!(&event, Event::InCall(_)) {
                        self.call_revision = revision;
                    }
                    self.receive(event, received).await;
                    changed = true;
                }
                Work::Input(Input::Command(verb, arg)) => {
                    self.command(&verb, &arg).await;
                    changed = true;
                }
                Work::Signal(signal) => {
                    self.signal(signal).await;
                    changed = true;
                }
            }
            if crate::share_privacy::suppressed() {
                discard_before = Some(Instant::now());
                self.suppress_for_sharing().await;
            } else if changed && !rx.is_closed() {
                self.publish();
            }
        }
        self.close_toasts().await;
    }

    async fn close_toasts(&mut self) {
        let ids = self.rows.iter_mut().filter_map(|r| r.desktop.take());
        let closed =
            futures_util::future::join_all(ids.map(|id| close(self.dbus.as_ref(), id))).await;
        for row in &mut self.rows {
            for path in row.assets.drain(..) {
                let _ = std::fs::remove_file(path);
            }
        }
        if !closed.is_empty() && crate::share_privacy::suppressed() {
            if closed.iter().all(|ok| *ok) {
                // Leave the compositor time to paint the dismissal.
                tokio::time::sleep(Duration::from_millis(200)).await;
            } else {
                // Do not release the display lock to a pending capture if
                // the notification service never acknowledged dismissal.
                let _ = timeout(Duration::from_secs(6), async {
                    while crate::share_privacy::suppressed() {
                        tokio::time::sleep(Duration::from_millis(80)).await;
                    }
                })
                .await;
            }
        }
    }

    async fn suppress_for_sharing(&mut self) {
        if !self.rows.is_empty() {
            self.policy.enabled = false;
            self.publish();
            self.close_toasts().await;
            self.rows.clear();
        }
    }

    fn sole_call(&self) -> bool {
        self.rows
            .iter()
            .filter(|r| matches!(r.event, Event::InCall(_)))
            .take(2)
            .count()
            == 1
    }

    fn publish(&self) {
        let only = self.sole_call();
        let data = if self.policy.enabled {
            Value::Array(
                self.rows
                    .iter()
                    .rev()
                    .filter(|r| !r.expired())
                    .map(|r| r.snapshot(self.scope.selection, self.policy, only))
                    .collect(),
            )
        } else {
            json!([])
        };
        self.peers.sync_snapshot(&self.device, self.scope, &data);
    }

    async fn remove(&mut self, i: usize) {
        let row = self.rows.remove(i);
        if let Some(id) = row.desktop {
            close(self.dbus.as_ref(), id).await;
        }
    }

    async fn receive(&mut self, event: Event, received: Instant) {
        let k = key(&event);
        let position = self.rows.iter().position(|r| key(&r.event) == k);
        if matches!(
            &event,
            Event::Delete { .. } | Event::DeleteVerificationCode { .. }
        ) || matches!(&event,Event::InCall(v) if v.call_state!=4)
        {
            if let Some(i) = position {
                self.remove(i).await;
            }
            return;
        }
        if let Some(i) = position {
            let previous = &self.rows[i];
            // Phones can publish the same one-time event on two topics.
            if matches!(event, Event::VerificationCode(_))
                || matches!((&event,&previous.event),(Event::InCall(a),Event::InCall(b))
                   if a.number==b.number && a.multi_line==b.multi_line && a.templates==b.templates)
            {
                return;
            }
        }
        let old = position.map(|i| self.rows.remove(i));
        let replace = old.as_ref().and_then(|r| r.desktop);
        let mut row = Row::new(
            old.as_ref()
                .map_or_else(|| rand::random::<u32>().max(1), |r| r.id),
            event,
        );
        row.received = received;
        if row.expired() {
            if let Some(id) = replace {
                close(self.dbus.as_ref(), id).await;
            }
            return;
        }
        if self.rows.len() >= LIMIT {
            self.remove(0).await;
        }
        if !self.current() {
            return;
        }
        if let Some(conn) = &self.dbus {
            let single = !self
                .rows
                .iter()
                .any(|v| matches!(v.event, Event::InCall(_)));
            row.desktop = notify(conn, &mut row, replace, self.policy, single).await;
            if let Some(id) = replace.filter(|v| Some(*v) != row.desktop) {
                close(Some(conn), id).await;
            }
            if let Some(id) = row.desktop {
                for previous in &mut self.rows {
                    if previous.desktop == Some(id) {
                        previous.desktop = None;
                    }
                }
            }
        }
        // Discard incoming image blobs once the desktop has taken the files.
        if let Event::Add(v) = &mut row.event {
            v.icon_b64 = None;
            v.big_picture_b64 = None;
            v.body = short(&v.body, 4096);
            v.title = short(&v.title, 256);
            v.app_label = short(&v.app_label, 96);
        }
        self.rows.push(row);
    }

    async fn command(&mut self, verb: &str, arg: &str) {
        match verb {
            "notice" => {
                let Ok(req) = serde_json::from_str::<Request>(arg) else {
                    return;
                };
                if req.selection != self.scope.selection {
                    return;
                }
                if let Some(i) = self.rows.iter().position(|r| r.token == req.token) {
                    self.act(i, &req.op, &req.value).await;
                }
            }
            "notifs" => {
                for row in &self.rows {
                    info!("Synced notification id={} dismissed={}", row.id, row.acted);
                }
            }
            "dismiss" if arg == "all" && self.policy.unlocked => {
                for i in (0..self.rows.len()).rev() {
                    if matches!(self.rows[i].event, Event::Add(_)) {
                        self.remove(i).await;
                    }
                }
                if self.current() {
                    let _ = self.out.send((
                        self.scope,
                        OutboundNotifMsg {
                            topic: TOPIC_NOTIF_SUB,
                            key: "HeySynergy_Notification_Consumer_Delete_All",
                            value: json!(""),
                            selection: self.scope.selection,
                        },
                    ));
                }
            }
            "dismiss" | "reply" => {
                let (raw, text) = arg.split_once(' ').unwrap_or((arg, ""));
                let Ok(id) = raw.parse::<u32>() else {
                    return;
                };
                if let Some(i) = self
                    .rows
                    .iter()
                    .position(|r| r.id == id && matches!(r.event, Event::Add(_)))
                {
                    self.act(i, verb, text).await;
                }
            }
            _ => {}
        }
    }

    async fn signal(&mut self, signal: Signal) {
        match signal {
            Signal::Action(id, action) => {
                let Some(i) = self.rows.iter().position(|r| r.desktop == Some(id)) else {
                    return;
                };
                let Some((token, action)) = action.split_once(':') else {
                    return;
                };
                if self.rows[i].token != token {
                    return;
                }
                let (op, value) = action.split_once(':').unwrap_or((action, ""));
                if matches!(
                    op,
                    "button" | "dismiss" | "open" | "copy" | "decline" | "close"
                ) {
                    self.act(i, op, value).await;
                }
            }
            Signal::Closed(id, reason) => {
                let Some(i) = self.rows.iter().position(|r| r.desktop == Some(id)) else {
                    return;
                };
                self.rows[i].desktop = None;
                // Only an explicit user dismissal affects the other device.
                if reason == 2 {
                    if matches!(self.rows[i].event, Event::Add(_)) && !self.rows[i].acted {
                        self.act(i, "dismiss", "").await;
                    } else {
                        self.remove(i).await;
                    }
                }
            }
        }
    }

    async fn act(&mut self, i: usize, op: &str, value: &str) {
        if crate::share_privacy::suppressed() {
            return;
        }
        if matches!(op, "sms" | "decline")
            && self.call_revision != self.calls.load(Ordering::SeqCst)
        {
            return;
        }
        let Some(effect) = self.rows[i].action(
            self.scope.selection,
            self.policy,
            self.sole_call(),
            op,
            value,
        ) else {
            return;
        };
        if !self.current() {
            return;
        }
        let message = match effect {
            Effect::Close => {
                self.remove(i).await;
                return;
            }
            Effect::Copy(code, msg) => {
                if !timeout(Duration::from_secs(2), self.clipboard.copy_code(&code))
                    .await
                    .unwrap_or(false)
                {
                    warn!("Local verification code copy unavailable");
                    return;
                }
                msg
            }
            Effect::Send(msg) => msg,
        };
        if self.current() && self.out.send((self.scope, message)).is_ok() {
            if matches!(op, "dismiss" | "copy" | "decline" | "sms") {
                self.remove(i).await;
            } else {
                self.rows[i].acted = true;
                if let Some(id) = self.rows[i].desktop.take() {
                    close(self.dbus.as_ref(), id).await;
                }
            }
        }
    }
}

async fn listen(conn: Connection, tx: mpsc::Sender<Signal>) {
    let Ok(proxy) = zbus::Proxy::new(&conn, DESKTOP, PATH, DESKTOP).await else {
        return;
    };
    let Ok(mut actions) = proxy.receive_signal("ActionInvoked").await else {
        return;
    };
    let Ok(mut closed) = proxy.receive_signal("NotificationClosed").await else {
        return;
    };
    loop {
        let signal = tokio::select! {
            _=tx.closed()=>break,
            Some(msg)=actions.next()=>{
                let Ok((id,key))=msg.body().deserialize::<(u32,String)>() else {continue;};
                Signal::Action(id,key)
            },
            Some(msg)=closed.next()=>{
                let Ok((id,reason))=msg.body().deserialize::<(u32,u32)>() else {continue;};
                Signal::Closed(id,reason)
            }
            else=>break,
        };
        if tx.send(signal).await.is_err() {
            break;
        }
    }
}

pub(crate) async fn unlocked(conn: Option<&Connection>) -> bool {
    let Some(conn) = conn else {
        return false;
    };
    for path in ["/ScreenSaver", "/org/freedesktop/ScreenSaver"] {
        if let Ok(Ok(reply)) = timeout(
            Duration::from_millis(150),
            conn.call_method(Some(LOCK), path, Some(LOCK), "GetActive", &()),
        )
        .await
        {
            if let Ok(locked) = reply.body().deserialize::<bool>() {
                return !locked;
            }
        }
    }
    false
}

async fn close(conn: Option<&Connection>, id: u32) -> bool {
    if let Some(conn) = conn {
        return matches!(
            timeout(
                Duration::from_millis(250),
                conn.call_method(
                    Some(DESKTOP),
                    PATH,
                    Some(DESKTOP),
                    "CloseNotification",
                    &(id,),
                ),
            )
            .await,
            Ok(Ok(_))
        );
    }
    false
}

fn markup(text: &str) -> String {
    text.replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
}

fn asset(files: &mut Vec<std::path::PathBuf>, encoded: Option<&str>) -> Option<String> {
    let raw = encoded.filter(|s| !s.is_empty() && s.len() <= 1024 * 1024)?;
    let b64: Vec<u8> = raw.bytes().filter(|c| !c.is_ascii_whitespace()).collect();
    let png = base64::engine::general_purpose::STANDARD.decode(b64).ok()?;
    let (w, h) = crate::clipboard::parse_png_dimensions(&png)?;
    if w == 0 || h == 0 || w > 2048 || h > 2048 || png.get(12..16) != Some(b"IHDR") {
        return None;
    }
    let path = crate::paths::runtime_file(&format!("notice-{}.png", rand::random::<u64>()));
    let mut file = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&path)
        .ok()?;
    files.push(path.clone());
    file.write_all(&png).ok()?;
    path.to_str().map(str::to_owned)
}

async fn notify(
    conn: &Connection,
    row: &mut Row,
    replace: Option<u32>,
    policy: Policy,
    single: bool,
) -> Option<u32> {
    let mut actions: Vec<String> = vec![];
    let mut button = |op: &str, label: &str| {
        actions.push(format!("{}:{}", row.token, op));
        actions.push(label.to_owned());
    };
    let mut image = None;
    let mut icon = "phone".to_owned();
    let (app, summary, body, urgency, expiry) = match &row.event {
        Event::Add(n) => {
            let label = short(&n.app_label, 96);
            let summary = if !policy.hidden && !n.title.is_empty() && n.title != n.app_label {
                format!("{label} | {}", short(&n.title, 256))
            } else {
                label.clone()
            };
            let body = if policy.hidden {
                "有新通知".to_owned()
            } else {
                if let Some(name) = asset(&mut row.assets, n.icon_b64.as_deref()) {
                    icon = name;
                }
                image = asset(&mut row.assets, n.big_picture_b64.as_deref());
                button("open", "在手机上打开");
                for a in n.actions.iter().filter(|a| !a.smart_reply) {
                    button(&format!("button:{}", a.action_id), &a.label);
                }
                short(&n.body, 4096)
            };
            if policy.unlocked {
                button("dismiss", "同步关闭");
            }
            let silent = (n.importance_level <= 3 && !n.is_banner_show) || !n.pinned;
            (label, summary, body, if silent { 0_u8 } else { 1 }, -1_i32)
        }
        Event::VerificationCode(_) => {
            icon = "dialog-password".into();
            if !policy.hidden {
                button("copy", "复制验证码");
            }
            (
                "OPPO 互联".into(),
                "手机验证码".into(),
                if policy.hidden {
                    "有新通知"
                } else {
                    "可复制到本机剪贴板"
                }
                .into(),
                1,
                15000,
            )
        }
        Event::InCall(v) => {
            icon = "call-start".into();
            if single && !policy.hidden && !v.multi_line {
                button("decline", "挂断");
            }
            let body = if policy.hidden {
                "请在手机上接听来电".to_owned()
            } else {
                format!(
                    "{} {}\n请在手机上接听来电",
                    short(&v.name, 96),
                    short(&v.number, 72)
                )
            };
            ("OPPO 互联".into(), "手机来电".into(), body, 2, 30000)
        }
        _ => return None,
    };
    let mut hints: HashMap<&str, Variant<'_>> = HashMap::new();
    hints.insert("urgency", Variant::U8(urgency));
    hints.insert(
        "transient",
        Variant::Bool(!matches!(row.event, Event::Add(_))),
    );
    if let Some(image) = image.as_deref() {
        hints.insert("image-path", Variant::from(image));
    }
    let data = (
        app,
        replace.unwrap_or_default(),
        icon,
        markup(&summary),
        markup(&body),
        actions,
        hints,
        expiry,
    );
    let result = timeout(
        Duration::from_millis(750),
        conn.call_method(Some(DESKTOP), PATH, Some(DESKTOP), "Notify", &data),
    )
    .await
    .ok()?
    .ok()?;
    result
        .body()
        .deserialize::<u32>()
        .ok()
        .filter(|id| *id != 0)
}

#[cfg(test)]
#[path = "notification_dbus_test.rs"]
mod dbus_test;
