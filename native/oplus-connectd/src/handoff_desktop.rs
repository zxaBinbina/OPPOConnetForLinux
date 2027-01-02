//! Confirmation broker for two Desktop Portal / NetworkManager operations.
//! No browser or network commands on the OAF task. No shell, persistent
//! network profiles, implicit Wi-Fi scans or password in a process argument.
use super::*;
use crate::peers::{SyncKind, SyncScope};
use std::collections::HashMap as Map;
use tokio::{sync::mpsc, time::timeout};
use zbus::{
    zvariant::{OwnedObjectPath, OwnedValue, Value as Variant},
    Connection, Proxy,
};

const NM: &str = "org.freedesktop.NetworkManager";
const ROOT: &str = "/org/freedesktop/NetworkManager";
const DEV: &str = "org.freedesktop.NetworkManager.Device";
const WIRELESS: &str = "org.freedesktop.NetworkManager.Device.Wireless";
const AP: &str = "org.freedesktop.NetworkManager.AccessPoint";
const PORTAL: &str = "org.freedesktop.portal.Desktop";
const OPEN: &str = "org.freedesktop.portal.OpenURI";
const PATH: &str = "/org/freedesktop/portal/desktop";

type Properties<'a> = Map<&'a str, Variant<'a>>;
type Settings<'a> = Map<&'a str, Properties<'a>>;
type Reply = (OwnedObjectPath, OwnedObjectPath, Map<String, OwnedValue>);

async fn open(conn: &Connection, url: &reqwest::Url, valid: impl Fn() -> bool) -> Option<()> {
    let options = Properties::from([("ask", Variant::from(true))]);
    if !valid() {
        return None;
    }
    let reply = conn
        .call_method(
            Some(PORTAL),
            PATH,
            Some(OPEN),
            "OpenURI",
            &("", url.as_str(), options),
        )
        .await
        .ok()?;
    // This is a portal request handle. The user may still cancel.
    reply.body().deserialize::<OwnedObjectPath>().ok()?;
    Some(())
}

async fn join(
    conn: &Connection,
    desktop: &Connection,
    ssid: &str,
    password: &str,
    valid: impl Fn() -> bool,
) -> Option<()> {
    let daemon = Proxy::new(conn, NM, ROOT, NM).await.ok()?;
    let devices: Vec<OwnedObjectPath> = daemon.call("GetDevices", &()).await.ok()?;
    let mut target = None;
    for path in devices.iter().take(32) {
        let dev = Proxy::new(conn, NM, path.as_str(), DEV).await.ok()?;
        if dev.get_property::<u32>("DeviceType").await.ok()? != 2 {
            continue;
        }
        if !dev.get_property::<bool>("Managed").await.ok()? {
            continue;
        }
        let wireless = Proxy::new(conn, NM, path.as_str(), WIRELESS).await.ok()?;
        let active: OwnedObjectPath = wireless.get_property("ActiveAccessPoint").await.ok()?;
        let points: Vec<OwnedObjectPath> = wireless.get_property("AccessPoints").await.ok()?;
        if points.len() > 256 {
            return None;
        }
        for id in &points {
            let ap = Proxy::new(conn, NM, id.as_str(), AP).await.ok()?;
            let Ok(name) = ap.get_property::<Vec<u8>>("Ssid").await else {
                continue;
            };
            if name != ssid.as_bytes() {
                continue;
            }
            // The phone supplies no BSSID. Never guess between APs, switch
            // an already active connection or silently try an open network.
            if id == &active || target.is_some() {
                return None;
            }
            let flags = ap.get_property::<u32>("RsnFlags").await.ok()?;
            let key = if flags & 0x400 != 0 {
                "sae"
            } else if flags & 0x100 != 0 {
                "wpa-psk"
            } else {
                return None;
            };
            target = Some((path.clone(), id.clone(), key));
        }
    }
    let (dev, point, key) = target?;
    let profile = Settings::from([
        (
            "connection",
            Properties::from([
                ("type", Variant::from("802-11-wireless")),
                ("id", Variant::from("OPPO Connect")),
                ("autoconnect", Variant::from(false)),
            ]),
        ),
        (
            "802-11-wireless",
            Properties::from([
                ("ssid", Variant::from(ssid.as_bytes().to_vec())),
                ("mode", Variant::from("infrastructure")),
            ]),
        ),
        (
            "802-11-wireless-security",
            Properties::from([
                ("key-mgmt", Variant::from(key)),
                ("psk", Variant::from(password)),
                ("psk-flags", Variant::from(2u32)), // NM_SETTING_SECRET_FLAG_NOT_SAVED
            ]),
        ),
    ]);
    let options = Properties::from([("persist", Variant::from("volatile"))]);
    if !crate::notifications::unlocked(Some(desktop)).await || !valid() {
        return None;
    }
    let _: Reply = daemon
        .call("AddAndActivateConnection2", &(profile, dev, point, options))
        .await
        .ok()?;
    Some(())
}

enum Input {
    Offer(Event, Instant),
    Action(String),
}

#[derive(Default)]
pub struct Inbox {
    current: Option<(SyncScope, mpsc::Sender<Input>)>,
}

impl Inbox {
    pub fn sync(&mut self, device: &str, peers: &SharedPeers, game: bool) {
        let Some((epoch, tx)) = &self.current else {
            return;
        };
        if game
            || peers.sync_scope(device, SyncKind::Handoff) != Some(*epoch)
            || !enabled()
            || tx.is_closed()
        {
            peers.sync_snapshot(device, *epoch, &json!([]));
            self.current = None;
        }
    }

    pub fn accept(&mut self, root: &Value, device: &str, peers: &SharedPeers, game: bool) {
        self.sync(device, peers, game);
        let Some(epoch) = peers
            .sync_scope(device, SyncKind::Handoff)
            .filter(|_| !game && enabled())
        else {
            return;
        };
        let Some(event) = parse(root, device) else {
            return;
        };
        let (_, sender) = self.current.get_or_insert_with(|| {
            let (tx, rx) = mpsc::channel(12);
            tokio::spawn(run(peers.clone(), device.to_owned(), epoch, rx));
            (epoch, tx)
        });
        if sender
            .try_send(Input::Offer(event, Instant::now()))
            .is_err()
        {
            self.current = None;
            peers.sync_snapshot(device, epoch, &json!([]));
        }
    }

    pub fn command(&self, arg: &str) {
        if let Some((_, tx)) = &self.current {
            if arg.len() <= 48 {
                let _ = tx.try_send(Input::Action(arg.to_owned()));
            }
        }
    }
}

async fn run(peers: SharedPeers, device: String, epoch: SyncScope, mut rx: mpsc::Receiver<Input>) {
    let Ok(Ok(bus)) = timeout(Duration::from_secs(2), Connection::session()).await else {
        return;
    };
    let mut queue = Queue::default();
    let mut tick = tokio::time::interval(Duration::from_secs(1));
    let current = || peers.sync_scope(&device, SyncKind::Handoff) == Some(epoch) && enabled();
    loop {
        let input = tokio::select! {
            item=rx.recv()=>match item {None=>break,v=>v},
            _=tick.tick(),if !queue.0.is_empty()=>None,
        };
        if rx.is_closed() || !current() {
            break;
        }
        let ready = crate::notifications::unlocked(Some(&bus)).await;
        if rx.is_closed() || !current() {
            break;
        }
        let before = queue.0.len();
        queue.prune(ready);
        let mut action = None;
        if ready {
            match input {
                Some(Input::Offer(event, received)) => queue.accept(event, received),
                Some(Input::Action(arg)) => action = queue.take(&arg),
                None if before == queue.0.len() => continue,
                None => {}
            }
        }
        peers.sync_snapshot(&device, epoch, &queue.snapshot(epoch.selection));
        let Some(row) = action else {
            continue;
        };
        let valid =
            || current() && !rx.is_closed() && rx.is_empty() && row.received.elapsed() < TTL;
        let result = timeout(Duration::from_secs(6), async {
            match &row.offer {
                Offer::Web { url, .. } => open(&bus, url, valid).await,
                Offer::Wifi { ssid, password } => {
                    let system = Connection::system().await.ok()?;
                    join(&system, &bus, ssid, password, valid).await
                }
                Offer::App { .. } => None,
            }
        })
        .await;
        if current() && !rx.is_closed() && !matches!(result, Ok(Some(()))) {
            tokio::spawn(crate::clipboard::notify_desktop(
                "OPPO 互联",
                "未能确认接力请求是否被接受，请检查系统浏览器或网络状态",
            ));
        }
    }
}

#[cfg(test)]
#[path = "handoff_dbus_test.rs"]
mod dbus_test;
