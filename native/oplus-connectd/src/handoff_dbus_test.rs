// Isolated D-Bus fixture.

use super::*;
use std::{
    process::Stdio,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
};
use tokio::io::{AsyncBufReadExt, BufReader};
use zbus::connection::Builder;

const DEVICE: &str = "/test/device";
const POINT: &str = "/test/ap";
fn path(s: &str) -> OwnedObjectPath {
    s.try_into().unwrap()
}

struct Control(Arc<AtomicBool>);
#[zbus::interface(name = "org.freedesktop.ScreenSaver")]
impl Control {
    fn get_active(&self) -> bool {
        self.0.load(Ordering::SeqCst)
    }
}

struct Portal(mpsc::UnboundedSender<String>);
#[zbus::interface(name = "org.freedesktop.portal.OpenURI")]
impl Portal {
    #[zbus(name = "OpenURI")]
    fn launch(
        &self,
        _window: &str,
        uri: &str,
        options: Map<String, OwnedValue>,
    ) -> OwnedObjectPath {
        assert!(bool::try_from(&options["ask"]).unwrap());
        self.0.send(uri.to_owned()).unwrap();
        path("/test/request")
    }
}

struct Device;
#[zbus::interface(name = "org.freedesktop.NetworkManager.Device")]
impl Device {
    #[zbus(property)]
    fn managed(&self) -> bool {
        true
    }
    #[zbus(property)]
    fn device_type(&self) -> u32 {
        2
    }
}
struct Wifi;
#[zbus::interface(name = "org.freedesktop.NetworkManager.Device.Wireless")]
impl Wifi {
    #[zbus(property)]
    fn active_access_point(&self) -> OwnedObjectPath {
        path("/")
    }
    #[zbus(property)]
    fn access_points(&self) -> Vec<OwnedObjectPath> {
        vec![path(POINT)]
    }
}
struct Point;
#[zbus::interface(name = "org.freedesktop.NetworkManager.AccessPoint")]
impl Point {
    #[zbus(property)]
    fn ssid(&self) -> Vec<u8> {
        "fixture".as_bytes().to_vec()
    }
    #[zbus(property)]
    fn rsn_flags(&self) -> u32 {
        0x100
    }
}
struct Manager(mpsc::UnboundedSender<String>);
#[zbus::interface(name = "org.freedesktop.NetworkManager")]
impl Manager {
    fn get_devices(&self) -> Vec<OwnedObjectPath> {
        vec![path(DEVICE)]
    }
    fn add_and_activate_connection2(
        &self,
        profile: Map<String, Map<String, OwnedValue>>,
        dev: OwnedObjectPath,
        ap: OwnedObjectPath,
        opts: Map<String, OwnedValue>,
    ) -> Reply {
        assert_eq!(dev.as_str(), DEVICE);
        assert_eq!(ap.as_str(), POINT);
        assert_eq!(<&str>::try_from(&opts["persist"]).unwrap(), "volatile");
        assert!(!bool::try_from(&profile["connection"]["autoconnect"]).unwrap());
        let security = &profile["802-11-wireless-security"];
        assert_eq!(<&str>::try_from(&security["key-mgmt"]).unwrap(), "wpa-psk");
        assert_eq!(u32::try_from(&security["psk-flags"]).unwrap(), 2);
        self.0
            .send(<&str>::try_from(&security["psk"]).unwrap().into())
            .unwrap();
        (path("/test/profile"), path("/test/active"), Map::new())
    }
}

#[tokio::test]
async fn isolated_portal_and_volatile_network_request() {
    let Ok(mut daemon) = tokio::process::Command::new("dbus-daemon")
        .args(["--session", "--nofork", "--print-address=1"])
        .kill_on_drop(true)
        .stdout(Stdio::piped())
        .spawn()
    else {
        return;
    };
    let address = BufReader::new(daemon.stdout.take().unwrap())
        .lines()
        .next_line()
        .await
        .unwrap()
        .unwrap();
    let (tx, mut requests) = mpsc::unbounded_channel();
    let locked = Arc::new(AtomicBool::new(false));
    let _service = Builder::address(address.as_str())
        .unwrap()
        .name(PORTAL)
        .unwrap()
        .name(NM)
        .unwrap()
        .name("org.freedesktop.ScreenSaver")
        .unwrap()
        .serve_at("/ScreenSaver", Control(locked.clone()))
        .unwrap()
        .serve_at(PATH, Portal(tx.clone()))
        .unwrap()
        .serve_at(ROOT, Manager(tx))
        .unwrap()
        .serve_at(DEVICE, Device)
        .unwrap()
        .serve_at(DEVICE, Wifi)
        .unwrap()
        .serve_at(POINT, Point)
        .unwrap()
        .build()
        .await
        .unwrap();
    let client = Builder::address(address.as_str())
        .unwrap()
        .build()
        .await
        .unwrap();
    timeout(Duration::from_secs(5), async {
        let url = web_url("https://example.org/path?q=test").unwrap();
        assert!(open(&client, &url, || false).await.is_none());
        assert!(open(&client, &url, || true).await.is_some());
        assert_eq!(requests.try_recv().unwrap(), url.as_str());
        assert!(join(&client, &client, "absent", "ephemeral", || true)
            .await
            .is_none());
        assert!(join(&client, &client, "fixture", "ephemeral", || false)
            .await
            .is_none());
        locked.store(true, Ordering::SeqCst);
        assert!(join(&client, &client, "fixture", "ephemeral", || true)
            .await
            .is_none());
        assert!(requests.try_recv().is_err());
        locked.store(false, Ordering::SeqCst);
        assert!(join(&client, &client, "fixture", "ephemeral", || true)
            .await
            .is_some());
        assert_eq!(requests.try_recv().unwrap(), "ephemeral");
    })
    .await
    .unwrap();
    daemon.kill().await.unwrap();
}
