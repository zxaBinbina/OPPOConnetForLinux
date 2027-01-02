//! scrcpy 5.2 video bridge for USB ADB forwarding. Android controls capture
//! permissions and blackens protected video. No automatic power or clipboard commands.
use crate::{cast_apps::Launch, cast_webrtc, paths, scrcpy};
use anyhow::{ensure, Context, Result};
use std::{fs, os::unix::fs::MetadataExt, path::PathBuf, time::Duration};
use tokio::{
    io::{AsyncRead, AsyncReadExt, AsyncWriteExt},
    net::{TcpStream, UnixListener, UnixStream},
    sync::{mpsc, watch},
    time::{sleep, timeout},
};
use tracing::warn;

pub struct UsbCastSession {
    pub launch: Launch,
    ctrl_tx: mpsc::Sender<Vec<u8>>,
    shutdown_tx: watch::Sender<bool>,
}

impl UsbCastSession {
    pub fn finished(&self) -> bool {
        self.shutdown_tx.is_closed()
    }

    fn send(&self, data: Vec<u8>) {
        // If a stalled channel cannot deliver a release, close the session
        // instead of retaining a pressed key indefinitely or accumulating input.
        if self.ctrl_tx.try_send(data).is_err() {
            self.stop();
        }
    }

    pub fn send_touch(&self, action: u32, x: u32, y: u32, w: u16, h: u16) {
        if action <= 2 && x < u32::from(w) && y < u32::from(h) {
            self.send(encode_scrcpy_touch(action, x, y, w, h).to_vec());
        }
    }

    pub fn send_key(&self, action: u32, keycode: u32, meta: u32) {
        self.send(encode_scrcpy_key(action, keycode, meta).to_vec());
    }

    pub fn display_power(&self, on: bool) {
        if self.launch.cid == 0 {
            self.send(vec![10, u8::from(on)]);
        }
    }

    pub fn stop(&self) {
        let _ = self.shutdown_tx.send(true);
    }
}

fn encode_scrcpy_touch(action: u32, x: u32, y: u32, w: u16, h: u16) -> [u8; 32] {
    let mut buf = [0u8; 32];
    buf[0] = 2; // SC_CONTROL_MSG_TYPE_INJECT_TOUCH_EVENT
    buf[1] = (action & 0xff) as u8;
    // POINTER_ID_GENERIC_FINGER = -2i64
    buf[2..10].copy_from_slice(&(-2i64).to_be_bytes());
    buf[10..14].copy_from_slice(&(x as i32).to_be_bytes());
    buf[14..18].copy_from_slice(&(y as i32).to_be_bytes());
    buf[18..20].copy_from_slice(&w.to_be_bytes());
    buf[20..22].copy_from_slice(&h.to_be_bytes());
    let pressure: u16 = if action == 1 { 0x0000 } else { 0xffff };
    buf[22..24].copy_from_slice(&pressure.to_be_bytes());
    let action_btn: i32 = if action == 0 || action == 1 { 1 } else { 0 };
    let buttons: i32 = if action == 1 { 0 } else { 1 };
    buf[24..28].copy_from_slice(&action_btn.to_be_bytes());
    buf[28..32].copy_from_slice(&buttons.to_be_bytes());
    buf
}

fn encode_scrcpy_key(action: u32, keycode: u32, meta: u32) -> [u8; 14] {
    let mut buf = [0u8; 14];
    buf[0] = 0; // SC_CONTROL_MSG_TYPE_INJECT_KEYCODE
    buf[1] = (action & 0xff) as u8;
    buf[2..6].copy_from_slice(&(keycode as i32).to_be_bytes());
    buf[6..10].copy_from_slice(&0i32.to_be_bytes()); // repeat
    buf[10..14].copy_from_slice(&(meta as i32).to_be_bytes());
    buf
}

fn start_app(name: &str) -> Result<Vec<u8>> {
    ensure!(crate::cast_apps::package(name), "Invalid package name");
    let mut wire = vec![16, name.len().try_into()?];
    wire.extend_from_slice(name.as_bytes());
    Ok(wire)
}

const SESSION: u64 = 1 << 63;
const CONFIG: u64 = 1 << 62;
const KEY: u64 = 1 << 61;
const MAX_PACKET: usize = 16 * 1024 * 1024;

#[derive(Debug)]
enum Packet {
    Format,
    Frame { flags: u64, data: Vec<u8> },
}

async fn read_packet(stream: &mut (impl AsyncRead + Unpin)) -> Result<Packet> {
    let flags = stream.read_u64().await?;
    let length = stream.read_u32().await?;
    if flags & SESSION != 0 {
        let width = flags as u32;
        let height = length;
        ensure!(
            (1..=16384).contains(&width) && (1..=16384).contains(&height),
            "Invalid display dimensions"
        );
        return Ok(Packet::Format);
    }
    let size = length as usize;
    ensure!(
        (1..=MAX_PACKET).contains(&size),
        "Invalid video frame length"
    );
    let mut data = vec![0; size];
    stream.read_exact(&mut data).await?;
    Ok(Packet::Frame { flags, data })
}

/// Never cut a NAL unit or replay a previous display orientation. Reconnecting
/// after a long GOP requests a video reset instead of feeding corrupt deltas.
#[derive(Default)]
struct Bootstrap {
    config: Vec<u8>,
    gop: Vec<u8>,
    lost_gop: bool,
}

impl Bootstrap {
    fn accept(&mut self, packet: &Packet) {
        match packet {
            Packet::Format => {
                self.config.clear();
                self.gop.clear();
                self.lost_gop = false;
            }
            Packet::Frame { flags, data } if flags & CONFIG != 0 => {
                self.config.clone_from(data);
                self.gop.clear();
                self.lost_gop = false;
            }
            Packet::Frame { flags, data } if flags & KEY != 0 => {
                self.gop.clone_from(data);
                self.lost_gop = false;
            }
            Packet::Frame { data, .. } if !self.gop.is_empty() => {
                if self.gop.len() + data.len() <= MAX_PACKET {
                    self.gop.extend_from_slice(data);
                } else {
                    self.gop.clear();
                    self.lost_gop = true;
                }
            }
            _ => (),
        }
    }
}

struct VideoSocket {
    listener: UnixListener,
    path: PathBuf,
    inode: u64,
}

impl VideoSocket {
    fn bind(path: PathBuf) -> Result<Self> {
        let _ = fs::remove_file(&path);
        let listener = UnixListener::bind(&path)?;
        let inode = fs::symlink_metadata(&path)?.ino();
        Ok(Self {
            listener,
            path,
            inode,
        })
    }
}

impl Drop for VideoSocket {
    fn drop(&mut self) {
        if fs::symlink_metadata(&self.path).is_ok_and(|m| m.ino() == self.inode) {
            let _ = fs::remove_file(&self.path);
        }
    }
}

async fn send_frame(out: &mut UnixStream, bytes: &[u8]) -> bool {
    matches!(
        timeout(Duration::from_millis(700), out.write_all(bytes)).await,
        Ok(Ok(()))
    )
}

async fn relay(
    mut stream: impl AsyncRead + Unpin,
    listener: &UnixListener,
    tx: mpsc::Sender<Vec<u8>>,
) -> Result<()> {
    let mut latest = Bootstrap::default();
    let mut viewer: Option<UnixStream> = None;
    let mut ready = false;
    loop {
        // read_exact is not cancel-safe. Keep partial headers alive when the
        // viewer reconnects while a frame is arriving over the ADB tunnel.
        let next = read_packet(&mut stream);
        tokio::pin!(next);
        let packet = loop {
            tokio::select! {
                packet = &mut next => break packet?,
                incoming = listener.accept() => {
                    let (mut socket, _) = incoming?;
                    // A viewer may arrive between codec configuration and
                    // the first keyframe, including during a partial header.
                    let has_config = !latest.config.is_empty();
                    if has_config && !send_frame(&mut socket, &latest.config).await { continue; }
                    let primed = has_config && !latest.gop.is_empty();
                    if primed && !send_frame(&mut socket, &latest.gop).await { continue; }
                    if latest.lost_gop {
                        // TYPE_RESET_VIDEO restarts the encoder, not the device.
                        tx.try_send(vec![17]).context("USB control stalled")?;
                        latest.lost_gop = false;
                    }
                    ready = primed;
                    viewer = Some(socket);
                }
            }
        };
        latest.accept(&packet);
        // The live viewer can keep decoding after the replay cache fills.
        // New viewers must wait for an IDR before receiving delta frames.
        match &packet {
            Packet::Format => {
                ready = false;
                continue;
            }
            Packet::Frame { flags, .. } if flags & CONFIG != 0 => ready = false,
            Packet::Frame { flags, .. } if flags & KEY != 0 => ready = true,
            _ if !ready => continue,
            _ => (),
        }
        if let (Some(socket), Packet::Frame { data, .. }) = (&mut viewer, packet) {
            if !send_frame(socket, &data).await {
                viewer = None;
            }
        }
    }
}

async fn control(stream: TcpStream, package: &str, mut rx: mpsc::Receiver<Vec<u8>>) -> Result<()> {
    let (mut input, mut out) = stream.into_split();
    if !package.is_empty() {
        out.write_all(&start_app(package)?).await?;
    }
    let mut ignored = [0; 2048];
    loop {
        tokio::select! {
            event = rx.recv() => match event {
                Some(data) => out.write_all(&data).await?,
                None => return Ok(()),
            },
            n = input.read(&mut ignored) => ensure!(n? > 0, "USB control disconnected"),
        }
    }
}

async fn watch_cover(serial: &str, path: &std::path::Path) -> Result<()> {
    // Only the boolean result leaves Android. This is an additional UI cue;
    // the device's native FLAG_SECURE protection remains in effect.
    let script = r#"w=$(dumpsys window displays | grep 'mCurrentFocus=Window{' | tail -n 1 | sed 's/.*Window{\([^ ]*\).*/\1/'); if [ -n "$w" ] && dumpsys window windows | grep -F -A 8 "Window{$w " | grep -Eq '(^|[[:space:]])SECURE([[:space:]]|$)'; then echo 1; else echo 0; fi"#;
    let mut visible = false;
    loop {
        sleep(Duration::from_millis(850)).await;
        if let Ok(out) = crate::usb::adb("adb".as_ref(), Some(serial), &["shell", script]).await {
            if (out == "1") != visible && matches!(out.as_str(), "1" | "0") {
                visible = out == "1";
                paths::write_private(path, &out)?;
            }
        }
    }
}

pub fn start_usb_cast(launch: Launch, serial: String) -> Result<UsbCastSession> {
    ensure!(!launch.game, "Game mode requires the native channel");
    let server = scrcpy::server_path()?;
    let cid = launch.cid;
    let app = launch.app.clone();
    let max_size = match launch.quality.as_deref() {
        Some("smooth") => 1600,
        Some("uhd") => 3200,
        _ => 2400,
    };
    let stream = scrcpy::Stream::Video {
        fps: launch.fps.unwrap_or(60),
        max_size,
        app: !app.is_empty(),
    };
    let path = paths::runtime_file(&format!("privacy-{cid}.flag"));
    paths::write_private(&path, "0")?;
    cast_webrtc::set_cast_rotation(cid, 0);
    let socket = VideoSocket::bind(cast_webrtc::video_stream_sock(cid).into())?;
    let (ctrl_tx, ctrl_rx) = mpsc::channel(256);
    let tx = ctrl_tx.clone();
    let (shutdown_tx, shutdown_rx) = watch::channel(false);
    let target = serial.clone();
    tokio::spawn(async move {
        let handler = |media, ctrl: Option<TcpStream>| async move {
            let ctrl = ctrl.context("No USB cast control socket")?;
            tokio::select! {
                result = relay(media, &socket.listener, tx) => result,
                result = control(ctrl, &app, ctrl_rx) => result,
                result = watch_cover(&target, &path) => result,
            }
        };
        if let Err(error) = scrcpy::run(serial, server, stream, shutdown_rx, handler).await {
            warn!("USB cast {cid} ended: {error}");
        }
    });
    Ok(UsbCastSession {
        launch,
        ctrl_tx,
        shutdown_tx,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::io::duplex;

    fn packet(flags: u64, data: &[u8]) -> Vec<u8> {
        [
            flags.to_be_bytes().as_slice(),
            &(data.len() as u32).to_be_bytes(),
            data,
        ]
        .concat()
    }

    #[test]
    fn controls_serialize_as_version_5_binary_messages_without_shell_arguments() {
        assert_eq!(start_app("org.example").unwrap(), b"\x10\x0borg.example");
        assert!(start_app("org.a;echo").is_err());
        assert!(start_app("test/.a").is_err());
        let key = encode_scrcpy_key(0, 4, 1);
        assert_eq!(key.len(), 14);
        assert_eq!(&key[2..6], &4u32.to_be_bytes());
        let touch = encode_scrcpy_touch(1, 10, 12, 1200, 1920);
        assert_eq!(&touch[..2], [2, 1]);
        assert_eq!(&touch[2..10], &(-2i64).to_be_bytes());
        assert_eq!(&touch[18..20], &1200u16.to_be_bytes());
        assert_eq!(&touch[22..24], [0, 0]);
    }

    #[tokio::test]
    async fn stream_bounds_and_orientation_resets_discard_old_frames() {
        let mut cache = Bootstrap::default();
        cache.accept(
            &read_packet(&mut packet(CONFIG, b"config").as_slice())
                .await
                .unwrap(),
        );
        cache.accept(
            &read_packet(&mut packet(KEY | 23, b"idr").as_slice())
                .await
                .unwrap(),
        );
        cache.accept(&read_packet(&mut packet(26, b"p").as_slice()).await.unwrap());
        assert_eq!(cache.config, b"config");
        assert_eq!(cache.gop, b"idrp");
        let meta = [
            (SESSION | 1080).to_be_bytes().as_slice(),
            &2400u32.to_be_bytes(),
        ]
        .concat();
        cache.accept(&read_packet(&mut meta.as_slice()).await.unwrap());
        assert!(cache.config.is_empty() && cache.gop.is_empty());
        assert!(read_packet(&mut [0xff; 12].as_slice()).await.is_err());
        let large = [0u64.to_be_bytes().as_slice(), &u32::MAX.to_be_bytes()].concat();
        assert!(read_packet(&mut large.as_slice()).await.is_err());
        assert!(read_packet(&mut packet(CONFIG, b"").as_slice())
            .await
            .is_err());
        assert!(read_packet(&mut &packet(KEY, b"truncated")[..15])
            .await
            .is_err());
    }

    #[tokio::test]
    async fn viewer_between_config_and_first_key_gets_parameters_without_a_reset() {
        let path =
            std::env::temp_dir().join(format!("oppo-first-frame-{}.sock", rand::random::<u64>()));
        let socket = VideoSocket::bind(path.clone()).unwrap();
        // A single byte of capacity forces relay to finish reading the
        // previous packet before the next packet's header can be written.
        let (wire, mut phone) = duplex(1);
        let (ctrl, mut reset) = mpsc::channel(1);
        let feed = async {
            phone.write_all(&packet(CONFIG, b"SPS")).await.unwrap();
            let delta = packet(10, b"skip");
            phone.write_all(&delta[..2]).await.unwrap();
            let mut viewer = UnixStream::connect(&path).await.unwrap();
            let mut buffer = [0; 10];
            viewer.read_exact(&mut buffer[..3]).await.unwrap();
            assert_eq!(&buffer[..3], b"SPS");
            phone.write_all(&delta[2..]).await.unwrap();
            phone.write_all(&packet(KEY | 21, b"IDR")).await.unwrap();
            phone.write_all(&packet(30, b"next")).await.unwrap();
            viewer.read_exact(&mut buffer[3..]).await.unwrap();
            assert_eq!(&buffer, b"SPSIDRnext");
            assert!(reset.try_recv().is_err());
        };
        timeout(Duration::from_secs(2), async {
            tokio::select! {
                _ = feed => (),
                result = relay(wire, &socket.listener, ctrl) => panic!("relay exited: {result:?}"),
            }
        })
        .await
        .unwrap();
    }

    #[test]
    fn exceeding_the_replay_budget_is_distinct_from_waiting_for_the_first_key() {
        let mut cache = Bootstrap::default();
        cache.accept(&Packet::Frame {
            flags: CONFIG,
            data: vec![0, 1],
        });
        assert!(!cache.lost_gop);
        cache.gop.resize(MAX_PACKET, 0);
        cache.accept(&Packet::Frame {
            flags: 5,
            data: vec![1],
        });
        assert!(cache.lost_gop && cache.gop.is_empty());
        cache.accept(&Packet::Frame {
            flags: KEY,
            data: vec![2],
        });
        assert!(!cache.lost_gop);
        assert_eq!(cache.gop, [2]);
    }

    #[tokio::test]
    async fn unix_viewer_reconnect_in_the_middle_of_a_header_preserves_the_live_gop() {
        let path = std::env::temp_dir().join(format!("oppo-video-{}.sock", rand::random::<u64>()));
        let socket = VideoSocket::bind(path.clone()).unwrap();
        let (wire, mut phone) = duplex(2048);
        let (ctrl, mut reset) = mpsc::channel(2);
        let feed = async {
            phone.write_all(&packet(CONFIG, b"SPS")).await.unwrap();
            phone.write_all(&packet(KEY | 21, b"IDR")).await.unwrap();
            let delta = packet(32, b"delta");
            phone.write_all(&delta[..5]).await.unwrap();
            let mut first = UnixStream::connect(&path).await.unwrap();
            let mut buffer = [0; 11];
            first.read_exact(&mut buffer[..6]).await.unwrap();
            assert_eq!(&buffer[..6], b"SPSIDR");
            drop(first);
            let mut second = UnixStream::connect(&path).await.unwrap();
            second.read_exact(&mut buffer[..6]).await.unwrap();
            phone.write_all(&delta[5..]).await.unwrap();
            second.read_exact(&mut buffer[6..]).await.unwrap();
            assert_eq!(&buffer, b"SPSIDRdelta");
            assert!(reset.try_recv().is_err());
        };
        timeout(Duration::from_secs(2), async {
            tokio::select! {
                _ = feed => (),
                result = relay(wire, &socket.listener, ctrl) => panic!("relay exited: {result:?}"),
            }
        })
        .await
        .unwrap();
        let replacement = VideoSocket::bind(path.clone()).unwrap();
        drop(socket);
        assert!(path.exists());
        drop(replacement);
        assert!(!path.exists());
    }
}
