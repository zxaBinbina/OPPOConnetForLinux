//! The USB selector only accepts physical devices. An existing, explicitly
//! selected wireless debugging connection may separately attest an OShare
//! certificate or carry optional dual audio. It is never a USB transport.
use anyhow::{ensure, Result};
use serde::Serialize;
use std::{
    collections::HashMap,
    net::IpAddr,
    path::{Path, PathBuf},
    sync::{Arc, OnceLock, Weak},
    time::Duration,
};
use tokio::{process::Command, sync::Mutex};

pub const REVERSE_PORT: u16 = 46890;

#[derive(Clone, Serialize, Debug, PartialEq)]
pub struct Device {
    pub serial: String,
    pub model: String,
}

fn devices(output: &str) -> (Vec<Device>, bool) {
    let mut found = vec![];
    let mut unauthorized = false;
    for line in output.lines() {
        let mut parts = line.split_whitespace();
        let (Some(serial), Some(state)) = (parts.next(), parts.next()) else {
            continue;
        };
        if serial.starts_with('-')
            || serial.starts_with("emulator-")
            || serial.len() > 128
            || serial.contains("_adb-tls-")
            || !serial
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
        {
            continue;
        }
        if matches!(state, "unauthorized" | "authorizing" | "no") {
            unauthorized = true;
            continue;
        }
        if state != "device" {
            continue;
        }
        let model = parts
            .find_map(|field| field.strip_prefix("model:"))
            .unwrap_or("Android")
            .replace('_', " ");
        found.push(Device {
            serial: serial.to_owned(),
            model,
        });
    }
    (found, unauthorized)
}

pub(crate) async fn adb(program: &Path, serial: Option<&str>, args: &[&str]) -> Result<String> {
    let mut command = Command::new(program);
    command.kill_on_drop(true);
    if let Some(serial) = serial {
        command.args(["-s", serial]);
    }
    let result =
        tokio::time::timeout(Duration::from_secs(5), command.args(args).output()).await??;
    ensure!(result.status.success(), "ADB command failed");
    Ok(String::from_utf8(result.stdout)?.trim().to_owned())
}

#[derive(Debug, PartialEq)]
pub enum Error {
    Adb,
    Missing,
    Authorize,
    Choose(Vec<Device>),
    Busy,
    Mapping,
}
impl Error {
    pub fn status(&self) -> &'static str {
        match self {
            Self::Adb => "adb_missing",
            Self::Missing => "usb_missing",
            Self::Authorize => "usb_authorize",
            Self::Choose(_) => "usb_choose",
            Self::Busy => "usb_busy",
            Self::Mapping => "usb_mapping",
        }
    }
}

async fn select(program: &Path, requested: &str) -> Result<Device, Error> {
    let raw = adb(program, None, &["devices", "-l"])
        .await
        .map_err(|_| Error::Adb)?;
    let (mut list, unauthorized) = devices(&raw);
    list.retain(|d| requested.is_empty() || d.serial == requested);
    // adb devices -l sometimes omits the USB path (libusb). Ask the same
    // transport for its path before accepting it.
    let mut wired = vec![];
    for d in list {
        if raw.lines().any(|line| {
            line.split_whitespace().next() == Some(d.serial.as_str())
                && line.split_whitespace().any(|part| part.starts_with("usb:"))
        }) || adb(program, Some(&d.serial), &["get-devpath"])
            .await
            .is_ok_and(|s| s.starts_with("usb:"))
        {
            wired.push(d);
        }
    }
    match wired.len() {
        0 if unauthorized => Err(Error::Authorize),
        0 => Err(Error::Missing),
        1 => Ok(wired.pop().unwrap()),
        _ => Err(Error::Choose(wired)),
    }
}

#[derive(Default)]
struct Mappings {
    forward: HashMap<u16, u16>,
    reverse: Vec<u16>,
}

/// The slot retains a cleanup handle while setup or an asynchronous drop is
/// running. Closing and creating mappings are serialized on the same lock.
struct PortLease {
    program: PathBuf,
    serial: String,
    mappings: Mutex<Option<Mappings>>,
}

impl PortLease {
    async fn release(&self) {
        let mut mappings = self.mappings.lock().await;
        if let Some(owned) = mappings.take() {
            cleanup(&self.program, &self.serial, owned).await;
        }
    }
}

pub struct Link {
    lease: Arc<PortLease>,
    pub serial: String,
    owner: OnceLock<String>,
    tunnel: Option<crate::usb_tun::UsbTunHandle>,
    pub ip: String,
    pub port: u16,
}

impl Link {
    fn new(program: PathBuf, serial: String) -> Self {
        Self {
            lease: Arc::new(PortLease {
                program,
                serial: serial.clone(),
                mappings: Mutex::new(Some(Mappings::default())),
            }),
            serial,
            owner: OnceLock::new(),
            tunnel: None,
            ip: "127.0.0.1".into(),
            port: 0,
        }
    }

    pub fn loopback(&self) -> bool {
        self.tunnel.is_none()
    }

    pub(crate) fn owned_by(&self, device: &str) -> bool {
        self.owner.get().is_some_and(|id| id.eq_ignore_ascii_case(device))
    }

    #[cfg(test)]
    pub(crate) fn mock_upload(program: PathBuf) -> Self {
        Self::new(program, "synthetic".into())
    }

    /// A short-lived forward to an already paired Android wireless-debugging
    /// service. Never pair, connect, change ADB settings or switch data routes.
    pub(crate) async fn paired_wireless(selected: Option<&str>, peer: IpAddr) -> Result<Self> {
        ensure!(
            !peer.is_loopback() && !peer.is_unspecified() && !peer.is_multicast(),
            "invalid peer"
        );
        let program = PathBuf::from("adb");
        let mut matched = None;
        // A newly started ADB server may still be discovering a paired device.
        for attempt in 0..4 {
            if attempt > 0 {
                tokio::time::sleep(Duration::from_millis(650)).await;
            }
            let online = adb(&program, None, &["devices"]).await?;
            let services = adb(&program, None, &["mdns", "services"]).await?;
            if let Some(serial) = matching_debugger(&online, &services, selected, peer)? {
                matched = Some(serial);
                break;
            }
            if attempt == 3 {
                matched = sleeping_debugger(&online, &services, selected);
            }
        }
        let serial = matched
            .as_deref()
            .ok_or_else(|| anyhow::anyhow!("No paired ADB target matches connected peer"))?;
        ensure!(
            adb(&program, Some(serial), &["get-state"]).await? == "device",
            "ADB not authorized"
        );
        let addresses = adb(
            &program,
            Some(serial),
            &["shell", "ip", "-o", "addr", "show"],
        )
        .await?;
        ensure!(
            has_peer_address(&addresses, peer),
            "Wireless debugger is on another phone"
        );
        Ok(Self::new(program, serial.to_owned()))
    }

    pub(crate) async fn release(&self) {
        self.lease.release().await;
    }

    pub fn bind(&self, id: &str) -> Result<()> {
        let id = crate::discovery::normalize_protocol_device_id(id)
            .ok_or_else(|| anyhow::anyhow!("Invalid USB peer identity"))?;
        self.owner
            .set(id)
            .map_err(|_| anyhow::anyhow!("USB peer already bound"))
    }

    pub async fn forward(&self, phone_port: u16) -> Result<u16> {
        ensure!(phone_port != 0, "missing phone port");
        let mut guard = self.lease.mappings.lock().await;
        let mappings = guard
            .as_mut()
            .ok_or_else(|| anyhow::anyhow!("USB transport closed"))?;
        if let Some(&port) = mappings.forward.get(&phone_port) {
            return Ok(port);
        }
        let port = adb(
            &self.lease.program,
            Some(&self.serial),
            &["forward", "tcp:0", &format!("tcp:{phone_port}")],
        )
        .await?
        .parse::<u16>()?;
        ensure!(port != 0, "missing local port");
        mappings.forward.insert(phone_port, port);
        Ok(port)
    }

    /// A transient service must not keep its reverse port open for the
    /// lifetime of the phone connection. Dropping this link only releases
    /// the new mapping, never the parent route.
    pub(crate) async fn temporary_reverse(&self, port: u16) -> Result<Self> {
        ensure!(self.loopback() && self.owner.get().is_some(), "unbound USB service");
        let transient = Self::new(self.lease.program.clone(), self.serial.clone());
        transient.reverse(port).await?;
        Ok(transient)
    }

    pub async fn reverse(&self, port: u16) -> Result<()> {
        if !self.loopback() {
            return Ok(());
        }
        ensure!(port != 0, "missing PC port");
        let mut guard = self.lease.mappings.lock().await;
        let mappings = guard
            .as_mut()
            .ok_or_else(|| anyhow::anyhow!("USB transport closed"))?;
        if !mappings.reverse.contains(&port) {
            let spec = format!("tcp:{port}");
            adb(
                &self.lease.program,
                Some(&self.serial),
                &["reverse", "--no-rebind", &spec, &spec],
            )
            .await?;
            mappings.reverse.push(port);
        }
        Ok(())
    }

    async fn setup_loopback(&mut self, scp_port: u16) -> Result<()> {
        self.port = self.forward(scp_port).await?;
        self.reverse(REVERSE_PORT).await
    }
}

fn matching_debugger(
    online: &str,
    services: &str,
    selected: Option<&str>,
    peer: IpAddr,
) -> Result<Option<String>> {
    let mut matches = online.lines().filter_map(|line| {
        let mut fields = line.split_whitespace();
        let serial = fields.next()?;
        (fields.next() == Some("device")
            && selected.is_none_or(|s| s == serial)
            && wireless_service_matches(services, serial, peer))
        .then_some(serial)
    });
    let serial = matches.next();
    ensure!(matches.next().is_none(), "Ambiguous ADB route");
    Ok(serial.map(str::to_owned))
}

// In Doze an already authenticated, mDNS-named ADB transport may outlive
// the announcement. Never infer TLS from a bare address, probe a list of
// phones or ignore a conflicting announcement. The caller must still check
// the live transport state and its interface address before using the link.
fn sleeping_debugger(online: &str, services: &str, selected: Option<&str>) -> Option<String> {
    if services.contains("_adb-tls-connect._tcp") {
        return None;
    }
    let mut ready = online.lines().filter_map(|line| {
        let mut parts = line.split_whitespace();
        let serial = parts.next()?;
        (parts.next() == Some("device")).then_some(serial)
    });
    let serial = ready.next()?;
    if ready.next().is_some() || serial.len() > 200 || selected.is_some_and(|s| s != serial) {
        return None;
    }
    let (id, nonce) = serial
        .strip_prefix("adb-")?
        .strip_suffix("._adb-tls-connect._tcp")?
        .rsplit_once('-')?;
    let valid = |value: &str| !value.is_empty() && value.bytes().all(|b| b.is_ascii_alphanumeric());
    (valid(id) && valid(nonce)).then(|| serial.to_owned())
}

fn has_peer_address(addresses: &str, peer: IpAddr) -> bool {
    addresses.lines().any(|line| {
        let mut fields = line.split_whitespace().skip(2);
        matches!(fields.next(), Some("inet" | "inet6"))
            && fields
                .next()
                .and_then(|addr| addr.split('/').next()?.parse::<IpAddr>().ok())
                == Some(peer)
    })
}

fn wireless_service_matches(services: &str, serial: &str, peer: IpAddr) -> bool {
    if serial.len() > 200 || serial.starts_with('-') || peer.is_loopback() || peer.is_unspecified()
    {
        return false;
    }
    services.lines().any(|line| {
        let mut fields = line.split_whitespace();
        let (Some(name), Some(kind), Some(address)) = (fields.next(), fields.next(), fields.next())
        else {
            return false;
        };
        let kind = kind.trim_end_matches('.');
        kind == "_adb-tls-connect._tcp"
            && address
                .parse::<std::net::SocketAddr>()
                .is_ok_and(|socket| socket.ip() == peer)
            && (serial == format!("{name}.{kind}") || serial == address)
    })
}

impl Drop for Link {
    fn drop(&mut self) {
        drop(self.tunnel.take());
        let lease = self.lease.clone();
        if let Ok(runtime) = tokio::runtime::Handle::try_current() {
            runtime.spawn(async move {
                lease.release().await;
            });
        }
    }
}

async fn cleanup(program: &Path, serial: &str, mappings: Mappings) {
    for (verb, ports) in [
        (
            "reverse",
            mappings
                .reverse
                .into_iter()
                .map(|p| (p, p))
                .collect::<Vec<_>>(),
        ),
        (
            "forward",
            mappings
                .forward
                .into_iter()
                .map(|(remote, local)| (local, remote))
                .collect::<Vec<_>>(),
        ),
    ] {
        if ports.is_empty() {
            continue;
        }
        let Ok(list) = adb(program, Some(serial), &[verb, "--list"]).await else {
            continue;
        };
        for (from, to) in ports {
            let src = format!("tcp:{from}");
            let dst = format!("tcp:{to}");
            if list.lines().any(|line| {
                let parts: Vec<_> = line.split_whitespace().collect();
                parts.len() == 3
                    && (verb == "reverse" || parts[0] == serial)
                    && parts[1] == src
                    && parts[2] == dst
            }) {
                let _ = adb(program, Some(serial), &[verb, "--remove", &src]).await;
            }
        }
    }
}

#[derive(Default)]
struct Cleanup {
    latest: Option<Arc<PortLease>>,
    closing: bool,
}

#[derive(Default)]
pub struct Slot {
    connecting: Mutex<()>,
    active: Mutex<Weak<Link>>,
    cleanup: Mutex<Cleanup>,
}

impl Slot {
    async fn track(&self, link: &Link) -> Result<(), Error> {
        let mut state = self.cleanup.lock().await;
        if state.closing {
            return Err(Error::Busy);
        }
        // A quick reconnect should wait for the previous --remove calls.
        if let Some(previous) = &state.latest {
            previous.release().await;
        }
        state.latest = Some(link.lease.clone());
        Ok(())
    }

    pub async fn shutdown(&self) {
        let latest = {
            let mut state = self.cleanup.lock().await;
            state.closing = true;
            state.latest.clone()
        };
        if let Some(lease) = latest {
            lease.release().await;
        }
    }

    pub async fn connect(&self, requested: &str, scp_port: u16) -> Result<Arc<Link>, Error> {
        // ADB enumeration or a user confirmation may take seconds. Never
        // hold the lookup lock needed by unrelated LAN peers during setup.
        let _connecting = self.connecting.try_lock().map_err(|_| Error::Busy)?;
        if self.active.lock().await.upgrade().is_some() {
            return Err(Error::Busy);
        }
        let program = PathBuf::from("adb");
        let device = select(&program, requested).await?;
        let mut link = Link::new(program, device.serial);
        self.track(&link).await?;
        match crate::usb_tun::start_usb_tun(&link).await {
            Ok(tunnel) => {
                link.ip = tunnel.phone_ip.to_string();
                link.port = scp_port;
                link.tunnel = Some(tunnel);
                tokio::time::sleep(Duration::from_millis(200)).await;
            }
            Err(error) => {
                tracing::info!(%error, "USB tunnel unavailable, using authorized adb port forwarding");
                link.setup_loopback(scp_port)
                    .await
                    .map_err(|_| Error::Mapping)?;
            }
        }
        let link = Arc::new(link);
        *self.active.lock().await = Arc::downgrade(&link);
        Ok(link)
    }

    #[cfg(test)]
    pub async fn mock_loopback(&self, port: u16) -> Arc<Link> {
        let mut route = Link::new("unused".into(), "wired".into());
        route.port = port;
        let link = Arc::new(route);
        *self.active.lock().await = Arc::downgrade(&link);
        link
    }

    pub async fn for_peer(&self, id: &str, ip: IpAddr, reverse: bool) -> Option<Arc<Link>> {
        self.active.lock().await.upgrade().filter(|link| {
            link.ip == ip.to_string()
                && link.loopback() == reverse
                && link
                    .owner
                    .get()
                    .is_some_and(|owner| owner.eq_ignore_ascii_case(id))
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;

    #[test]
    fn wireless_debug_identity_must_match_selected_tls_service_and_peer() {
        let list = "adb-one\t_adb-tls-connect._tcp\t192.0.2.9:36000\n\
                    adb-two\t_adb-tls-pairing._tcp\t192.0.2.9:42000\n\
                    adb-three\t_adb-tls-connect._tcp\t192.0.2.10:31000";
        let phone = "192.0.2.9".parse().unwrap();
        let serial = "adb-one._adb-tls-connect._tcp";
        assert!(wireless_service_matches(list, serial, phone));
        assert!(wireless_service_matches(list, "192.0.2.9:36000", phone));
        assert!(!wireless_service_matches(
            list,
            serial,
            "192.0.2.10".parse().unwrap()
        ));
        for other in [
            "",
            "adb-one",
            "192.0.2.9:5555",
            "192.0.2.9:42000",
            "adb-two._adb-tls-pairing._tcp",
            "adb-three._adb-tls-connect._tcp",
        ] {
            assert!(!wireless_service_matches(list, other, phone));
        }
        assert!(devices(&format!("{serial} device model:Phone"))
            .0
            .is_empty());
        let online = format!("USB device\n{serial} device\nadb-three._adb-tls-connect._tcp device");
        assert_eq!(
            matching_debugger(&online, list, None, phone)
                .unwrap()
                .as_deref(),
            Some(serial)
        );
        assert_eq!(
            matching_debugger(&online, list, Some("other"), phone).unwrap(),
            None
        );
        assert_eq!(
            matching_debugger(&format!("{serial} unauthorized"), list, None, phone).unwrap(),
            None
        );
        assert!(matching_debugger(
            &format!("{online}\n192.0.2.9:36000 device"),
            list,
            None,
            phone
        )
        .is_err());
    }

    #[test]
    fn dozing_peer_requires_a_unique_online_tls_transport_and_exact_live_address() {
        let serial = "adb-UnitTest-1abc._adb-tls-connect._tcp";
        let online = format!("List of devices attached\n{serial}\tdevice\n");
        assert_eq!(
            sleeping_debugger(&online, "", None).as_deref(),
            Some(serial)
        );
        assert_eq!(sleeping_debugger(&online, "", Some("usb")), None);
        assert_eq!(
            sleeping_debugger(&online, "auth _adb-tls-connect._tcp 192.0.2.1:443", None),
            None
        );
        for other in [
            format!("{online}usb device"),
            format!("{serial} offline"),
            format!("{serial} unauthorized"),
            format!("{online}adb-another-2abc._adb-tls-connect._tcp device"),
            "192.0.2.9:5555 device".into(),
            "USB device".into(),
            "adb-one-1234._adb-tls-pairing._tcp device".into(),
            "adb--._adb-tls-connect._tcp device".into(),
        ] {
            assert_eq!(sleeping_debugger(&other, "", None), None);
        }
        let addresses =
            "9: wlan0    inet 192.0.2.9/24 brd 192.0.2.255\n9: wlan0 inet6 2001:db8::1/64";
        assert!(has_peer_address(addresses, "192.0.2.9".parse().unwrap()));
        assert!(has_peer_address(addresses, "2001:db8::1".parse().unwrap()));
        assert!(!has_peer_address(addresses, "192.0.2.1".parse().unwrap()));
        assert!(!has_peer_address(addresses, "192.0.2.255".parse().unwrap()));
    }

    #[tokio::test]
    async fn usb_requires_bound_identity_and_exact_route() {
        let slot = Slot::default();
        let link = slot.mock_loopback(10152).await;
        let local = "127.0.0.1".parse().unwrap();
        let phone = "021122334455";
        let other = "02AACCDDEEFF";
        assert!(slot.for_peer(phone, local, true).await.is_none());
        link.bind(phone).unwrap();
        assert!(link.bind(other).is_err());
        assert!(slot.for_peer(other, local, true).await.is_none());
        assert!(slot.for_peer(phone, local, false).await.is_none());
        assert!(slot
            .for_peer(phone, "172.31.1.5".parse().unwrap(), true)
            .await
            .is_none());
        assert!(Arc::ptr_eq(
            &slot.for_peer(phone, local, true).await.unwrap(),
            &link
        ));
    }

    #[tokio::test]
    async fn mock_adb_selection_and_mapping_lifecycle() {
        let dir = std::env::temp_dir().join(format!("oplus-usb-{}", rand::random::<u64>()));
        std::fs::create_dir(&dir).unwrap();
        let script = dir.join("adb");
        std::fs::write(
            &script,
            r#"#!/bin/sh
cd "$(dirname "$0")"
echo "$@" >>calls
case "$*" in
"devices -l") cat list;;
"-s wired1 forward tcp:0 tcp:10152") echo 50152;;
"-s wired1 reverse --no-rebind tcp:46890 tcp:46890") exit 0;;
"-s wired1 reverse --list") echo 'UsbFfs tcp:46890 tcp:46890'; echo 'UsbFfs tcp:5555 tcp:5555';;
"-s wired1 forward --list") echo 'wired1 tcp:50152 tcp:10152';;
"-s wired1 reverse --remove tcp:46890"|"-s wired1 forward --remove tcp:50152") exit 0;;
*) exit 1;;
esac
"#,
        )
        .unwrap();
        std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o700)).unwrap();
        let list = dir.join("list");
        std::fs::write(&list,"List of devices attached\nemulator-5554 device\n192.0.2.1:5555 device\nwireless._adb-tls-connect._tcp device\nunknown offline\n").unwrap();
        assert_eq!(select(&script, "").await, Err(Error::Missing));
        std::fs::write(&list, "usb1 unauthorized usb:1-5\n").unwrap();
        assert_eq!(select(&script, "").await, Err(Error::Authorize));
        std::fs::write(
            &list,
            "wired1 device usb:1-5 model:Phone_A\nwired2 device usb:1-6\n",
        )
        .unwrap();
        assert!(matches!(select(&script,"").await,Err(Error::Choose(devices)) if devices.len()==2));
        let chosen = select(&script, "wired1").await.unwrap();
        assert_eq!(chosen.model, "Phone A");
        assert_eq!(select(&script, "stale").await, Err(Error::Missing));
        let slot = Slot::default();
        let mut link = Link::new(script.clone(), chosen.serial.clone());
        slot.track(&link).await.unwrap();
        link.setup_loopback(10152).await.unwrap();
        assert_eq!(link.ip, "127.0.0.1");
        assert_eq!(link.port, 50152);
        assert_eq!(link.forward(10152).await.unwrap(), 50152);
        link.reverse(46890).await.unwrap();
        assert!(link.reverse(5555).await.is_err());
        drop(link);
        // A second setup must wait for the dropped link's cleanup.
        let mut second = Link::new(script, chosen.serial);
        slot.track(&second).await.unwrap();
        let calls = std::fs::read_to_string(dir.join("calls")).unwrap();
        assert_eq!(calls.matches("forward --remove tcp:50152").count(), 1);
        assert_eq!(calls.matches("reverse --remove tcp:46890").count(), 1);
        assert_eq!(calls.matches("forward tcp:0").count(), 1);
        assert_eq!(calls.matches("reverse --no-rebind tcp:46890").count(), 1);
        assert!(!calls.contains("--remove tcp:5555"));
        second.setup_loopback(10152).await.unwrap();
        // On SIGTERM the active OAF session may still hold the Link.
        slot.shutdown().await;
        slot.shutdown().await;
        assert!(second.forward(10152).await.is_err());
        assert!(second.reverse(46890).await.is_err());
        assert_eq!(slot.track(&second).await, Err(Error::Busy));
        drop(second);
        let calls = std::fs::read_to_string(dir.join("calls")).unwrap();
        assert_eq!(calls.matches("forward --remove tcp:50152").count(), 2);
        assert_eq!(calls.matches("reverse --remove tcp:46890").count(), 2);
        assert!(!calls.contains("--remove tcp:5555"));
        std::fs::remove_dir_all(dir).unwrap();
    }
}
