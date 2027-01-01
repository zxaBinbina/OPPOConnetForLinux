//! An explicit, authorized USB connection. No wireless adb targets, global
//! forwards, privilege escalation or fallback to a previously stored LAN address.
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

async fn adb(program: &Path, serial: Option<&str>, args: &[&str]) -> Result<String> {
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

pub struct Link {
    program: PathBuf,
    pub serial: String,
    owner: OnceLock<String>,
    mappings: Mutex<Mappings>,
    tunnel: Option<crate::usb_tun::UsbTunHandle>,
    pub ip: String,
    pub port: u16,
}

impl Link {
    fn new(program: PathBuf, serial: String) -> Self {
        Self {
            program,
            serial,
            owner: OnceLock::new(),
            mappings: Mutex::default(),
            tunnel: None,
            ip: "127.0.0.1".into(),
            port: 0,
        }
    }

    pub fn loopback(&self) -> bool {
        self.tunnel.is_none()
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
        let mut mappings = self.mappings.lock().await;
        if let Some(&port) = mappings.forward.get(&phone_port) {
            return Ok(port);
        }
        let port = adb(
            &self.program,
            Some(&self.serial),
            &["forward", "tcp:0", &format!("tcp:{phone_port}")],
        )
        .await?
        .parse::<u16>()?;
        ensure!(port != 0, "missing local port");
        mappings.forward.insert(phone_port, port);
        Ok(port)
    }

    pub async fn reverse(&self, port: u16) -> Result<()> {
        if !self.loopback() {
            return Ok(());
        }
        ensure!(port != 0, "missing PC port");
        let mut mappings = self.mappings.lock().await;
        if !mappings.reverse.contains(&port) {
            let spec = format!("tcp:{port}");
            adb(
                &self.program,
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

impl Drop for Link {
    fn drop(&mut self) {
        drop(self.tunnel.take());
        let mappings = std::mem::take(self.mappings.get_mut());
        if mappings.forward.is_empty() && mappings.reverse.is_empty() {
            return;
        }
        let program = self.program.clone();
        let serial = self.serial.clone();
        // Only mappings this instance created. Never remove unrelated forwards.
        if let Ok(runtime) = tokio::runtime::Handle::try_current() {
            runtime.spawn(cleanup(program, serial, mappings));
        }
    }
}

async fn cleanup(program: PathBuf, serial: String, mappings: Mappings) {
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
        let Ok(list) = adb(&program, Some(&serial), &[verb, "--list"]).await else {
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
                let _ = adb(&program, Some(&serial), &[verb, "--remove", &src]).await;
            }
        }
    }
}

#[derive(Default)]
pub struct Slot {
    connecting: Mutex<()>,
    active: Mutex<Weak<Link>>,
}

impl Slot {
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
    pub async fn mock_loopback(&self) -> Arc<Link> {
        let link = Arc::new(Link::new("unused".into(), "wired".into()));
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
    #[tokio::test]
    async fn usb_requires_bound_identity_and_exact_route() {
        let slot = Slot::default();
        let link = slot.mock_loopback().await;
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
        let mut link = Link::new(script, chosen.serial);
        link.setup_loopback(10152).await.unwrap();
        assert_eq!(link.ip, "127.0.0.1");
        assert_eq!(link.port, 50152);
        assert_eq!(link.forward(10152).await.unwrap(), 50152);
        link.reverse(46890).await.unwrap();
        assert!(link.reverse(5555).await.is_err());
        drop(link);
        for _ in 0..100 {
            let calls = std::fs::read_to_string(dir.join("calls")).unwrap();
            if calls.contains("forward --remove tcp:50152") {
                assert!(calls.contains("reverse --remove tcp:46890"));
                assert_eq!(calls.matches("forward tcp:0").count(), 1);
                assert_eq!(calls.matches("reverse --no-rebind tcp:46890").count(), 1);
                assert!(!calls.contains("--remove tcp:5555"));
                std::fs::remove_dir_all(dir).unwrap();
                return;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        panic!("ADB mappings were not released");
    }
}
