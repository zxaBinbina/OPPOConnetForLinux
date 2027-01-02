use std::{
    process::Stdio,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
};
use tokio::io::{AsyncBufReadExt, BufReader};
use zbus::connection::Builder;

struct ScreenLock(Arc<AtomicBool>);
#[zbus::interface(name = "org.freedesktop.ScreenSaver")]
impl ScreenLock {
    fn get_active(&self) -> bool {
        self.0.load(Ordering::SeqCst)
    }
}

pub(super) async fn isolated() -> Option<(
    tokio::process::Child,
    zbus::Connection,
    zbus::Connection,
    Arc<AtomicBool>,
)> {
    let mut daemon = match tokio::process::Command::new("dbus-daemon")
        .args(["--session", "--nofork", "--print-address=1"])
        .kill_on_drop(true)
        .stdout(Stdio::piped())
        .spawn()
    {
        Ok(child) => child,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return None,
        Err(e) => panic!("test D-Bus: {e}"),
    };
    let addr = BufReader::new(daemon.stdout.take().unwrap())
        .lines()
        .next_line()
        .await
        .unwrap()
        .unwrap();
    let flag = Arc::new(AtomicBool::new(false));
    let _server = Builder::address(addr.as_str())
        .unwrap()
        .name("org.freedesktop.ScreenSaver")
        .unwrap()
        .serve_at("/ScreenSaver", ScreenLock(flag.clone()))
        .unwrap()
        .build()
        .await
        .unwrap();
    let bus = Builder::address(addr.as_str())
        .unwrap()
        .build()
        .await
        .unwrap();
    Some((daemon, _server, bus, flag))
}
