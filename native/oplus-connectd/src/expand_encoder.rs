//! Bounded H.264 / Opus RTP producers. Stop each producer on drop, including
//! error and cancellation paths where the receiver will never drain again.
use anyhow::{anyhow, Context, Result};
use bytes::BytesMut;
use gstreamer as gst;
use gstreamer::prelude::*;
use gstreamer_app as gst_app;
use std::{
    os::fd::{AsRawFd, OwnedFd},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
    time::Duration,
};
use tokio::sync::mpsc;
use webrtc::{rtp::packet::Packet, util::Unmarshal};

#[derive(Clone, Copy, Debug)]
pub struct Geometry {
    pub width: u32,
    pub height: u32,
}

impl Geometry {
    pub fn fit(w: u32, h: u32, limit: u32) -> Self {
        // The phone already fits the stream to its display. Encoding bars a
        // second time would distort both the picture and input coordinates.
        let scale = (limit as f64 / w.max(h).max(2) as f64).min(1.);
        let even = |x: u32| ((x as f64 * scale).round() as u32 & !1).max(2);
        Self {
            width: even(w),
            height: even(h),
        }
    }
    fn chain(self, fps: u32) -> String {
        let Self { width, height } = self;
        let bitrate = (width as u64 * height as u64 * fps as u64 / 7200).clamp(1500, 18000);
        format!("queue leaky=downstream max-size-buffers=2 max-size-bytes=0 max-size-time=0 ! \
            videoconvert ! videoscale ! videorate ! \
            video/x-raw,format=I420,width={width},height={height},pixel-aspect-ratio=1/1,framerate={fps}/1 ! \
            x264enc tune=zerolatency speed-preset=ultrafast bitrate={bitrate} key-int-max={fps} ! \
            h264parse config-interval=1 ! rtph264pay pt=100 config-interval=1 mtu=1200")
    }
}

const OPUS: &str =
    "audioconvert ! audioresample ! audio/x-raw,format=S16LE,rate=48000,channels=2 ! \
    opusenc bitrate=128000 frame-size=20 complexity=5 ! rtpopuspay pt=111 mtu=1200";

pub struct Encoder {
    stop: Arc<AtomicBool>,
    rx: mpsc::Receiver<Packet>,
    worker: Option<std::thread::JoinHandle<()>>,
}

impl Encoder {
    #[cfg(test)]
    pub fn sample(video: bool) -> Result<Self> {
        let desc = if video {
            format!(
                "videotestsrc num-buffers=4 ! {}",
                Geometry::fit(320, 240, 1280).chain(30)
            )
        } else {
            format!("audiotestsrc wave=silence num-buffers=8 ! {OPUS}")
        };
        Self::spawn(None, desc, 16)
    }
    pub fn video(fd: OwnedFd, node: u32, geom: Geometry, fps: u32) -> Result<Self> {
        let raw = fd.as_raw_fd();
        let desc=format!("pipewiresrc fd={raw} path={node} do-timestamp=true keepalive-time=500 on-disconnect=error ! {}",geom.chain(fps));
        Self::spawn(Some(fd), desc, 256)
    }

    pub fn audio() -> Result<Self> {
        // PulseAudio's monitor alias is output only. Never fall back to a
        // default input device or open it before this session opts in.
        Self::spawn(
            None,
            format!("pulsesrc device=@DEFAULT_MONITOR@ ! {OPUS}"),
            24,
        )
    }

    fn spawn(fd: Option<OwnedFd>, desc: String, capacity: usize) -> Result<Self> {
        let (tx, rx) = mpsc::channel(capacity);
        let stop = Arc::new(AtomicBool::new(false));
        let signal = stop.clone();
        let worker = std::thread::Builder::new()
            .name("oppo-share-rtp".into())
            .spawn(move || {
                let _fd = fd;
                if run(&desc, tx, &signal).is_err() && !signal.load(Ordering::Acquire) {
                    tracing::warn!("Desktop sharing encoder exited");
                }
            })?;
        Ok(Self {
            stop,
            rx,
            worker: Some(worker),
        })
    }

    pub async fn packet(&mut self) -> Option<Packet> {
        self.rx.recv().await
    }
    fn cancel(&mut self) {
        self.stop.store(true, Ordering::Release);
        self.rx.close();
    }
    pub async fn close(mut self) {
        self.cancel();
        if let Some(thread) = self.worker.take() {
            let _ = tokio::time::timeout(
                Duration::from_secs(1),
                tokio::task::spawn_blocking(move || thread.join()),
            )
            .await;
        }
    }
}

impl Drop for Encoder {
    fn drop(&mut self) {
        self.cancel();
    }
}

fn run(desc: &str, tx: mpsc::Sender<Packet>, stop: &AtomicBool) -> Result<()> {
    gst::init()?;
    let desc =
        format!("{desc} ! appsink name=sink sync=false max-buffers=8 drop=false wait-on-eos=false");
    let pipeline = gst::parse::launch(&desc)?
        .downcast::<gst::Pipeline>()
        .map_err(|_| anyhow!("invalid encoder"))?;
    let sink = pipeline
        .by_name("sink")
        .and_then(|s| s.downcast::<gst_app::AppSink>().ok())
        .context("missing appsink")?;
    let bus = pipeline.bus().context("missing GStreamer bus")?;
    let result = (|| -> Result<()> {
        pipeline.set_state(gst::State::Playing)?;
        while !stop.load(Ordering::Acquire) {
            if let Some(sample) = sink.try_pull_sample(gst::ClockTime::from_mseconds(100)) {
                let map = sample.buffer().context("no sample data")?.map_readable()?;
                let mut data = BytesMut::from(map.as_slice());
                let mut packet = Packet::unmarshal(&mut data)?;
                // Never discard fragments from a key frame. The leaky queue
                // preceding the encoder drops old raw frames under congestion.
                while !stop.load(Ordering::Acquire) {
                    match tx.try_send(packet) {
                        Ok(()) => break,
                        Err(mpsc::error::TrySendError::Closed(_)) => return Ok(()),
                        Err(mpsc::error::TrySendError::Full(p)) => {
                            packet = p;
                            std::thread::sleep(Duration::from_millis(2));
                        }
                    }
                }
            } else if sink.is_eos()
                || bus
                    .pop_filtered(&[gst::MessageType::Error, gst::MessageType::Eos])
                    .is_some()
            {
                break;
            }
        }
        Ok(())
    })();
    let _ = pipeline.set_state(gst::State::Null);
    result
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn fit_preserves_native_ratio_and_even_dimensions() {
        for (w, h, limit, out) in [
            (1920, 1200, 1600, (1600, 1000)),
            (1920, 1080, 1600, (1600, 900)),
            (1080, 1920, 1280, (720, 1280)),
            (801, 601, 1920, (800, 600)),
            (3840, 2160, 2560, (2560, 1440)),
        ] {
            let g = Geometry::fit(w, h, limit);
            assert_eq!((g.width, g.height), out);
        }
    }

    #[tokio::test]
    async fn synthetic_audio_and_video_encode_real_rtp_and_cancel_under_pressure() {
        gst::init().unwrap();
        for (desc, pt) in [
            (
                format!(
                    "videotestsrc num-buffers=60 ! {}",
                    Geometry::fit(320, 240, 1280).chain(30)
                ),
                100,
            ),
            (
                format!("audiotestsrc wave=silence num-buffers=100 ! {OPUS}"),
                111,
            ),
        ] {
            let mut encoder = Encoder::spawn(None, desc, 1).unwrap();
            let mut last = None;
            for _ in 0..4 {
                let packet = tokio::time::timeout(Duration::from_secs(5), encoder.packet())
                    .await
                    .unwrap()
                    .unwrap();
                assert_eq!(packet.header.payload_type, pt);
                assert!(packet.payload.len() <= 1200 && !packet.payload.is_empty());
                if let Some(n) = last {
                    assert_eq!(packet.header.sequence_number, n);
                }
                last = Some(packet.header.sequence_number.wrapping_add(1));
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
            assert_eq!(encoder.rx.len(), 1);
            tokio::time::timeout(Duration::from_millis(900), encoder.close())
                .await
                .unwrap();
        }
    }
}
