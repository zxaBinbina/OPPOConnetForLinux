//! Lifetime of one explicitly requested scrcpy 5.2 stream. The official
//! server is optional and is never downloaded, paired or started on connect.
use anyhow::{ensure, Context, Result};
use sha2::{Digest, Sha256};
use std::{
    future::Future,
    path::{Path, PathBuf},
    process::Stdio,
    sync::OnceLock,
    time::Duration,
};
use tokio::{
    io::AsyncReadExt,
    net::TcpStream,
    process::{Child, Command},
    sync::watch,
    time::{sleep, timeout},
};

const SERVER_HASH: &str = "24c077cb675b72adfa759e9d46a561585201a999fba172e196de85c71aae7e56";
const VERSION: &str = "5.2";

pub fn server_path() -> Result<PathBuf> {
    let path = std::env::var_os("OPPO_SCRCPY_SERVER")
        .map(PathBuf::from)
        .unwrap_or_else(|| "/usr/share/scrcpy/scrcpy-server".into());
    ensure!(
        path.is_absolute() && path.is_file() && path.metadata()?.len() <= 2 * 1024 * 1024,
        "Please run python3 tools/prepare_cast_server.py"
    );
    ensure!(
        hex::encode(Sha256::digest(std::fs::read(&path)?)) == SERVER_HASH,
        "Expected the official scrcpy-server-v5.2"
    );
    Ok(path)
}

#[derive(Clone, Copy)]
pub enum Stream {
    Video { fps: u32, max_size: u32, app: bool },
    Audio { both: bool },
}

impl Stream {
    fn options(self) -> String {
        match self {
            Self::Video { fps, max_size, app } => {
                let display = if app {
                    " new_display=1080x2400/420 vd_destroy_content=false"
                } else {
                    ""
                };
                format!("video=true video_codec=h264 max_fps={fps} max_size={max_size} video_bit_rate=16000000 \
                    audio=false control=true send_frame_meta=true{display}")
            }
            Self::Audio { both } => {
                let source = if both { "playback" } else { "output" };
                format!(
                    "video=false control=false audio=true audio_codec=raw audio_source={source} \
                    audio_dup={both} send_frame_meta=false"
                )
            }
        }
    }
}

struct Server {
    adb: PathBuf,
    serial: String,
    scid: String,
    jar: String,
    socket: String,
    port: Option<u16>,
}

impl Server {
    fn new(adb: PathBuf, serial: String) -> Self {
        let scid = format!("{:08x}", rand::random::<u32>() & 0x7fff_ffff);
        let socket = format!("localabstract:scrcpy_{scid}");
        let jar = format!(
            "/data/local/tmp/oppo-cast-{scid}-{:016x}.jar",
            rand::random::<u64>()
        );
        Self {
            adb,
            serial,
            scid,
            socket,
            jar,
            port: None,
        }
    }

    fn command(&self, stream: Stream) -> String {
        format!(
            "CLASSPATH={} app_process / com.genymobile.scrcpy.Server {VERSION} \
            scid={} tunnel_forward=true log_level=warn power_on=false clipboard_autosync=false \
            send_device_meta=false send_stream_meta=true send_dummy_byte=true {}",
            self.jar,
            self.scid,
            stream.options()
        )
    }

    async fn adb(&self, args: &[&str]) -> Result<String> {
        crate::usb::adb(&self.adb, Some(&self.serial), args).await
    }

    async fn start(
        &mut self,
        server: &Path,
        stream: Stream,
        stop: &watch::Receiver<bool>,
    ) -> Result<Child> {
        let path = server.to_str().context("Invalid server path")?;
        self.adb(&["push", path, &self.jar]).await?;
        let port = self
            .adb(&["forward", "tcp:0", &self.socket])
            .await?
            .parse::<u16>()?;
        ensure!(port != 0, "ADB did not allocate a port");
        self.port = Some(port);
        ensure!(
            matches!(stop.has_changed(), Ok(false)) && !*shutdown_signal().borrow(),
            "cast cancelled"
        );
        let child = Command::new(&self.adb)
            .args(["-s", &self.serial, "shell", &self.command(stream)])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .kill_on_drop(true)
            .spawn()?;
        Ok(child)
    }

    async fn sockets(&self, stream: Stream) -> Result<(TcpStream, Option<TcpStream>)> {
        let addr = ("127.0.0.1", self.port.context("No forward")?);
        // The local forward accepts connections before the server is ready.
        let mut media = loop {
            if let Ok(mut sock) = TcpStream::connect(addr).await {
                match timeout(Duration::from_millis(500), sock.read_u8()).await {
                    Ok(Ok(0)) => break sock,
                    Ok(Ok(_)) => anyhow::bail!("Unexpected server greeting"),
                    _ => (),
                }
            }
            sleep(Duration::from_millis(100)).await;
        };
        media.set_nodelay(true)?;
        let control = if matches!(stream, Stream::Video { .. }) {
            let sock = TcpStream::connect(addr).await?;
            sock.set_nodelay(true)?;
            Some(sock)
        } else {
            None
        };
        let expected = match stream {
            Stream::Video { .. } => *b"h264",
            Stream::Audio { .. } => *b"\x00raw",
        };
        let mut codec = [0u8; 4];
        media.read_exact(&mut codec).await?;
        ensure!(
            codec == expected,
            "Phone refused capture or returned the wrong codec"
        );
        Ok((media, control))
    }

    async fn cleanup(&self) {
        if let Some(port) = self.port {
            let src = format!("tcp:{port}");
            if self.adb(&["forward", "--list"]).await.is_ok_and(|list| {
                list.lines().any(|line| {
                    line.split_whitespace().eq([
                        self.serial.as_str(),
                        src.as_str(),
                        self.socket.as_str(),
                    ])
                })
            }) {
                let _ = self.adb(&["forward", "--remove", &src]).await;
            }
        }
        // CleanUp normally unlinks the jar. Also cover setup errors and older devices.
        let _ = self.adb(&["shell", "rm", "-f", &self.jar]).await;
    }

    async fn serve<F, Fut>(
        mut self,
        server: PathBuf,
        stream: Stream,
        mut stop: watch::Receiver<bool>,
        handler: F,
    ) -> Result<()>
    where
        F: FnOnce(TcpStream, Option<TcpStream>) -> Fut,
        Fut: Future<Output = Result<()>>,
    {
        let mut exit = shutdown_signal().subscribe();
        if *exit.borrow() || *stop.borrow() || stop.has_changed().is_err() {
            return Ok(());
        }
        // Keep setup and teardown outside the cancellable pump so that even an
        // immediate close cannot lose ownership of a port allocated by adb.
        let result = match self.start(&server, stream, &stop).await {
            Err(error) => Err(error),
            Ok(mut child) => {
                let run = async {
                    let (media, ctrl) =
                        timeout(Duration::from_secs(12), self.sockets(stream)).await??;
                    handler(media, ctrl).await
                };
                let result = tokio::select! {
                    biased;
                    _ = exit.changed() => Ok(()),
                    _ = stop.changed() => Ok(()),
                    _ = child.wait() => Err(anyhow::anyhow!("scrcpy server closed")),
                    outcome = run => outcome,
                };
                let _ = child.kill().await;
                result
            }
        };
        self.cleanup().await;
        result
    }
}

fn shutdown_signal() -> &'static watch::Sender<bool> {
    static END: OnceLock<watch::Sender<bool>> = OnceLock::new();
    END.get_or_init(|| watch::channel(false).0)
}

pub async fn shutdown() {
    let tx = shutdown_signal();
    tx.send_replace(true);
    let _ = timeout(Duration::from_secs(5), tx.closed()).await;
}

pub async fn run<F, Fut>(
    serial: String,
    server: PathBuf,
    stream: Stream,
    stop: watch::Receiver<bool>,
    handler: F,
) -> Result<()>
where
    F: FnOnce(TcpStream, Option<TcpStream>) -> Fut,
    Fut: Future<Output = Result<()>>,
{
    ensure!(
        !serial.is_empty() && !serial.starts_with('-') && !serial.contains(char::is_whitespace),
        "No authorized ADB target"
    );
    Server::new("adb".into(), serial)
        .serve(server, stream, stop, handler)
        .await
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{fs, os::unix::fs::PermissionsExt};
    use tokio::{io::AsyncWriteExt, net::TcpListener};

    #[test]
    fn separate_server_options_never_launch_apps_or_wake_on_startup() {
        let new = || Server::new("unused".into(), "wired".into());
        let server = new();
        let other = new();
        assert_ne!(server.jar, other.jar);
        assert_ne!(server.socket, other.socket);
        let video = server.command(Stream::Video {
            fps: 120,
            max_size: 1600,
            app: true,
        });
        for token in [
            "5.2",
            "max_fps=120",
            "max_size=1600",
            "send_frame_meta=true",
            "send_stream_meta=true",
            "send_device_meta=false",
            "power_on=false",
            "audio=false",
            "new_display=1080x2400/420",
            "clipboard_autosync=false",
        ] {
            assert!(
                video.split_whitespace().any(|s| s == token),
                "missing {token}"
            );
        }
        for rejected in [
            "start_app=",
            "send_codec_meta=",
            "power_on=true",
            "stay_awake=true",
        ] {
            assert!(!video.contains(rejected));
        }
        let both = other.command(Stream::Audio { both: true });
        assert!(both.contains("audio_source=playback audio_dup=true"));
        assert!(both.contains("video=false control=false"));
        assert!(both.contains("send_frame_meta=false"));
        assert!(!both.contains("mic"));
        let pc = server.command(Stream::Audio { both: false });
        assert!(pc.contains("audio_source=output audio_dup=false"));
    }

    async fn simulated(bad_codec: bool, replaced: bool, cancel: bool) {
        let dir = std::env::temp_dir().join(format!("oppo-cast-adb-{}", rand::random::<u64>()));
        fs::create_dir(&dir).unwrap();
        let script = dir.join("adb-test");
        let server = Server::new(script.clone(), "wired1".into());
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let mapping = if replaced {
            "localabstract:unrelated"
        } else {
            &server.socket
        };
        let pattern = format!(
            r#"#!/bin/sh
test "$1" = "-s" && test "$2" = "wired1" || exit 20
shift 2
echo "$@" >> '{dir}/calls'
case "$1 $2" in
  'forward tcp:0') echo {port};;
  'forward --list') echo 'wired1 tcp:{port} {mapping}';;
  'forward --remove'|'push fake.jar'|'shell rm') ;;
  'shell CLASSPATH='*) exec sleep 8;;
  *) exit 42;;
esac
"#,
            dir = dir.display()
        );
        fs::write(&script, pattern).unwrap();
        fs::set_permissions(&script, fs::Permissions::from_mode(0o700)).unwrap();
        let (stop, rx) = watch::channel(false);
        let phone = async {
            let (mut video, _) = listener.accept().await.unwrap();
            video.write_all(&[0]).await.unwrap();
            let (_control, _) = listener.accept().await.unwrap();
            if cancel {
                stop.send_replace(true);
            } else {
                video
                    .write_all(if bad_codec { b"h265" } else { b"h264" })
                    .await
                    .unwrap();
                video.write_all(&[22, 33, 44]).await.unwrap();
            }
            let _ = video.read_u8().await;
        };
        let handler = |mut media: TcpStream, control: Option<TcpStream>| async move {
            assert!(!bad_codec && !cancel);
            assert!(control.is_some());
            assert_eq!(media.read_u8().await?, 22);
            Ok(())
        };
        let jar = server.jar.clone();
        let stream = Stream::Video {
            fps: 60,
            max_size: 2400,
            app: false,
        };
        let result = timeout(Duration::from_secs(3), async {
            tokio::join!(server.serve("fake.jar".into(), stream, rx, handler), phone).0
        })
        .await
        .unwrap();
        assert_eq!(result.is_err(), bad_codec);
        let calls = fs::read_to_string(dir.join("calls")).unwrap();
        assert!(calls.contains(&format!("push fake.jar {jar}")));
        assert!(calls.contains(&format!("shell rm -f {jar}")));
        assert_eq!(
            calls.contains(&format!("forward --remove tcp:{port}")),
            !replaced
        );
        fs::remove_dir_all(dir).unwrap();
    }

    #[tokio::test]
    async fn adb_setup_handshake_and_cleanup_use_only_the_owned_mapping() {
        simulated(false, false, false).await;
        simulated(true, false, false).await;
        simulated(false, true, false).await;
        simulated(false, false, true).await;
    }
}
