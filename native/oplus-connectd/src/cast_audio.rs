//! One optional ADB audio stream per foreground cast, including multi-window
//! sessions. Native LAN casts never look up ADB unless dual playback is requested.
use crate::{cast_webrtc, scrcpy, usb::Link};
use anyhow::{ensure, Context, Result};
use std::{net::IpAddr, process::Stdio, time::Duration};
use tokio::{
    io::{AsyncRead, AsyncReadExt, AsyncWriteExt},
    process::Command,
    sync::watch,
    time::timeout,
};

#[derive(Debug, Clone, PartialEq)]
enum Target {
    Wired(String),
    Wireless(IpAddr),
}

#[derive(Debug, Clone, PartialEq)]
struct Capture {
    target: Target,
    both: bool,
}

fn plan(
    mode: &str,
    duplicate: bool,
    usb: Option<(&str, bool)>,
    peer: IpAddr,
) -> (&'static str, Option<Capture>) {
    // In standard VDC casts the phone falls back to REMOTE for BOTH.
    // Keep playback on the phone if the user requested Android's duplication
    // channel, and suppress duplicate local Opus from any previously active route.
    let both = mode == "both";
    let native = match mode {
        "phone" => "phone",
        "both" => "both",
        _ => "pc",
    };
    if native == "phone" {
        return ("phone", None);
    }
    if let Some((serial, loopback)) = usb {
        if loopback || (both && duplicate) {
            return (
                "phone",
                Some(Capture {
                    target: Target::Wired(serial.to_owned()),
                    both,
                }),
            );
        }
    } else if both && duplicate {
        return (
            "phone",
            Some(Capture {
                target: Target::Wireless(peer),
                both: true,
            }),
        );
    }
    (native, None)
}

pub fn request(arg: &str, selection: Option<u64>) -> Option<(&str, bool)> {
    if matches!(arg, "pc" | "phone" | "both") {
        return Some((arg, false));
    }
    let epoch = arg.strip_prefix("both adb ")?.parse::<u64>().ok()?;
    (epoch == selection?).then_some(("both", true))
}

struct Active {
    capture: Capture,
    stop: watch::Sender<bool>,
    status: watch::Receiver<&'static str>,
}

impl Drop for Active {
    fn drop(&mut self) {
        self.stop.send_replace(true);
    }
}

#[derive(Default)]
pub struct Route(Option<Active>);

impl Route {
    pub fn configure(&mut self, mode: &str, duplicate: bool, usb: Option<&Link>, peer: IpAddr) {
        let (native, capture) = plan(
            mode,
            duplicate,
            usb.map(|l| (l.serial.as_str(), l.loopback())),
            peer,
        );
        cast_webrtc::set_audio_output_mode(native);
        if let Some(active) = &self.0 {
            if Some(&active.capture) == capture.as_ref() && !active.stop.is_closed() {
                return;
            }
        }
        self.0 = None;
        let Some(capture) = capture else {
            return;
        };
        let (stop, rx) = watch::channel(false);
        let (tx, status) = watch::channel("connecting");
        let task = capture.clone();
        tokio::spawn(async move {
            if let Err(error) = receive(task, rx, tx.clone()).await {
                tracing::warn!("ADB audio unavailable: {error}");
                tx.send_replace("failed");
            }
        });
        self.0 = Some(Active {
            capture,
            stop,
            status,
        });
    }

    pub fn changed(&self) -> bool {
        self.0
            .as_ref()
            .is_some_and(|a| a.status.borrow().has_changed())
    }

    pub fn status(&mut self, casting: bool) -> &'static str {
        if !casting {
            self.0 = None;
        }
        self.0
            .as_mut()
            .map(|active| *active.status.borrow_and_update())
            .unwrap_or("")
    }
}

async fn receive(
    capture: Capture,
    mut stop: watch::Receiver<bool>,
    status: watch::Sender<&'static str>,
) -> Result<()> {
    let Ok(server) = scrcpy::server_path() else {
        status.send_replace("missing_server");
        return Ok(());
    };
    let serial = match capture.target {
        Target::Wired(id) => id,
        Target::Wireless(peer) => {
            let link = tokio::select! {
                biased;
                _ = stop.changed() => return Ok(()),
                link = Link::paired_wireless(None, peer) => link,
            };
            let Ok(link) = link else {
                status.send_replace("missing_device");
                return Ok(());
            };
            link.serial.clone()
        }
    };
    let stream = scrcpy::Stream::Audio { both: capture.both };
    scrcpy::run(serial, server, stream, stop, |socket, _| async move {
        play(socket, &status, "pipewiresink").await
    })
    .await
}

async fn play(
    mut socket: impl AsyncRead + Unpin,
    status: &watch::Sender<&'static str>,
    sink: &str,
) -> Result<()> {
    let mut child = Command::new("gst-launch-1.0")
        .args([
            "-q",
            "fdsrc",
            "blocksize=4096",
            "!",
            "rawaudioparse",
            "format=pcm",
            "pcm-format=s16le",
            "sample-rate=48000",
            "num-channels=2",
            "!",
            "audioconvert",
            "!",
            "audioresample",
            "!",
            "queue",
            "leaky=downstream",
            "max-size-time=120000000",
            "!",
            sink,
            "sync=false",
        ])
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .kill_on_drop(true)
        .spawn()?;
    let mut output = child.stdin.take().context("No audio sink")?;
    let mut buf = [0u8; 4096];
    let mut started = false;
    let mut accepted = 0usize;
    loop {
        let n = tokio::select! {
            _ = child.wait() => anyhow::bail!("Local audio sink exited"),
            n = timeout(Duration::from_secs(8), socket.read(&mut buf)) => n??,
        };
        ensure!(n > 0, "Audio stream closed");
        // On the first launch GStreamer may be building its plugin registry,
        // especially with an empty XDG cache. Do not mistake the initial pipe
        // fill for a stalled audio device. Keep the short steady-state limit.
        let write_budget = if accepted < 128 * 1024 { 8 } else { 2 };
        timeout(Duration::from_secs(write_budget), output.write_all(&buf[..n])).await??;
        accepted += n;
        if !started {
            status.send_replace("receiving");
            started = true;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn native_routes_do_not_select_adb_or_duplicate_unless_requested() {
        let phone = "192.0.2.1".parse().unwrap();
        for mode in ["pc", "phone", "both"] {
            assert_eq!(plan(mode, false, None, phone), (mode, None));
            assert_eq!(
                plan(mode, false, Some(("cable", false)), phone),
                (mode, None)
            );
        }
        assert_eq!(plan("phone", true, None, phone), ("phone", None));
        assert_eq!(plan("pc", true, None, phone), ("pc", None));
        assert_eq!(
            plan("both", true, None, phone),
            (
                "phone",
                Some(Capture {
                    target: Target::Wireless(phone),
                    both: true
                })
            )
        );
        assert_eq!(
            plan("pc", false, Some(("cable", true)), phone),
            (
                "phone",
                Some(Capture {
                    target: Target::Wired("cable".into()),
                    both: false
                })
            )
        );
        assert_eq!(
            plan("both", false, Some(("cable", true)), phone),
            (
                "phone",
                Some(Capture {
                    target: Target::Wired("cable".into()),
                    both: true
                })
            )
        );
        assert_eq!(request("both adb 4", Some(4)), Some(("both", true)));
        assert_eq!(request("both adb 5", Some(4)), None);
        assert_eq!(request("pc adb 4", Some(4)), None);
    }

    #[tokio::test]
    async fn raw_pcm_reaches_gstreamer_without_a_sound_device() {
        let (input, mut output) = tokio::io::duplex(8192);
        let (status, mut reader) = watch::channel("starting");
        let pump = play(input, &status, "fakesink");
        let test = async {
            let pcm = [0u8; 4096];
            for _ in 0..48 {
                output.write_all(&pcm).await.unwrap();
            }
            reader.changed().await.unwrap();
            assert_eq!(*reader.borrow(), "receiving");
        };
        timeout(Duration::from_secs(12), async {
            tokio::select! {
                _ = test => (),
                result = pump => panic!("audio pipeline exited early: {result:?}"),
            }
        })
        .await
        .unwrap();
    }

    #[test]
    fn last_window_stops_the_bridge_even_when_status_sender_has_exited() {
        let (stop, rx) = watch::channel(false);
        let (tx, status) = watch::channel("connecting");
        let mut route = Route(Some(Active {
            capture: Capture {
                target: Target::Wired("mock".into()),
                both: false,
            },
            stop,
            status,
        }));
        tx.send_replace("failed");
        drop(tx);
        assert!(route.changed());
        assert_eq!(route.status(true), "failed");
        assert!(!route.changed());
        assert!(!*rx.borrow());
        assert_eq!(route.status(false), "");
        assert!(*rx.borrow());
    }
}
