//! Isolated, authorized Portal/PipeWire desktop capture and input for remote sessions.
//! Its JSON framing is private IPC, not the official SDK's media wire format.

use anyhow::{anyhow, Context, Result};
use base64::{engine::general_purpose::STANDARD, Engine};
use gstreamer as gst;
use gstreamer::prelude::*;
use gstreamer_app as gst_app;
use serde_json::{json, Value};
use std::collections::BTreeSet;
use std::os::fd::{AsRawFd, OwnedFd};
use std::sync::{atomic::{AtomicBool, Ordering}, Arc};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt};
use tokio::sync::mpsc;
use crate::expand_cast::{acquire_portal, PortalSession};

fn encoder_size(width: u32, height: u32) -> (u32, u32) {
    let scale = (1600.0 / f64::from(width.max(height).max(2))).min(1.0);
    (((f64::from(width) * scale) as u32 & !1).max(2),
     ((f64::from(height) * scale) as u32 & !1).max(2))
}

fn spawn_encoder(fd: OwnedFd, node: u32, width: u32, height: u32, fps: u32, bitrate: u32,
                 tx: mpsc::Sender<Value>, stop: Arc<AtomicBool>) -> Result<std::thread::JoinHandle<()>> {
    Ok(std::thread::Builder::new().name("oppo-remote-encoder".into()).spawn(move || {
        let raw_fd = fd.as_raw_fd();
        let _fd_guard = fd;
        let result = (|| -> Result<()> {
            gst::init()?;
            let description = format!(
                "pipewiresrc fd={raw_fd} path={node} do-timestamp=true keepalive-time=0 ! \
                 queue leaky=downstream max-size-buffers=2 max-size-bytes=0 max-size-time=0 ! \
                 videoconvert ! videoscale ! videorate ! \
                 video/x-raw,format=I420,width={width},height={height},framerate={fps}/1 ! \
                 x264enc tune=zerolatency speed-preset=ultrafast bitrate={bitrate} key-int-max={fps} ! \
                 h264parse config-interval=1 ! video/x-h264,stream-format=byte-stream,alignment=au ! \
                 appsink name=remote_sink sync=false max-buffers=1 drop=true"
            );
            let pipeline = gst::parse::launch(&description)?.downcast::<gst::Pipeline>()
                .map_err(|_| anyhow!("remote encoder is not a pipeline"))?;
            let sink = pipeline.by_name("remote_sink").context("remote appsink missing")?
                .downcast::<gst_app::AppSink>().map_err(|_| anyhow!("invalid remote appsink"))?;
            pipeline.set_state(gst::State::Playing)?;
            let outcome = (|| -> Result<()> {
                while !stop.load(Ordering::Relaxed) {
                    if let Some(sample) = sink.try_pull_sample(gst::ClockTime::from_mseconds(100)) {
                        let buffer = sample.buffer().context("remote encoder returned no buffer")?;
                        let data = buffer.map_readable()?;
                        let frame = json!({"event":"frame", "codec":"h264", "width":width, "height":height,
                                          "pts_ns":buffer.pts().map(|v| v.nseconds()),
                                          "data":STANDARD.encode(data.as_slice())});
                        // Keep at most four IPC frames; drop stale frames under backpressure.
                        if tx.is_closed() { break; }
                        let _ = tx.try_send(frame);
                    } else if sink.is_eos() {
                        break;
                    } else if let Some(message) = pipeline.bus().and_then(|bus|
                               bus.pop_filtered(&[gst::MessageType::Error])) {
                        if let gst::MessageView::Error(error) = message.view() {
                            return Err(anyhow!("remote encoder error: {}", error.error()));
                        }
                    }
                }
                Ok(())
            })();
            let _ = pipeline.set_state(gst::State::Null);
            outcome
        })();
        if result.is_err() {
            let _ = tx.try_send(json!({"event":"error", "message":"DesktopEncoderFailed"}));
        }
        stop.store(true, Ordering::Relaxed);
    })?)
}

struct Capture {
    portal: PortalSession,
    width: u32,
    height: u32,
    devices: u32,
    stop: Arc<AtomicBool>,
    thread: Option<std::thread::JoinHandle<()>>,
    keys: BTreeSet<i32>,
    keysyms: BTreeSet<i32>,
    buttons: BTreeSet<i32>,
}

impl Capture {
    async fn start(fps: u32, bitrate: u32, tx: mpsc::Sender<Value>) -> Result<Self> {
        if !(1..=60).contains(&fps) || !(256..=20000).contains(&bitrate) {
            return Err(anyhow!("invalid remote encoder settings"));
        }
        let portal = acquire_portal(2).await?;
        let (node, width, height, devices) = portal.remote_geometry();
        if devices & 3 != 3 {
            portal.close_remote().await;
            return Err(anyhow!("RemoteDesktopPermissionIncomplete"));
        }
        let stop = Arc::new(AtomicBool::new(false));
        let (encoded_w, encoded_h) = encoder_size(width, height);
        let encoder = spawn_encoder(portal.duplicate_pipewire_fd()?, node, encoded_w, encoded_h, fps, bitrate,
                                    tx.clone(), Arc::clone(&stop));
        let thread = match encoder {
            Ok(thread) => thread,
            Err(error) => { portal.close_remote().await; return Err(error); }
        };
        let _ = tx.send(json!({"event":"started", "logical_width":width, "logical_height":height,
                              "width":encoded_w, "height":encoded_h, "devices":devices})).await;
        Ok(Self { portal, width, height, devices, stop, thread: Some(thread),
                  keys: BTreeSet::new(), keysyms: BTreeSet::new(), buttons: BTreeSet::new() })
    }

    async fn input(&mut self, command: &Value) -> Result<()> {
        if self.stop.load(Ordering::Relaxed) { return Err(anyhow!("remote capture stopped")); }
        let kind = command.get("type").and_then(Value::as_str).context("input type missing")?;
        let pressed = || command.get("pressed").and_then(Value::as_bool).context("input state missing");
        match kind {
            "keycode" => {
                if self.devices & 1 == 0 { return Err(anyhow!("keyboard permission missing")); }
                let key = bounded_integer(command, "keycode", 0, 767)?;
                let state = pressed()?;
                self.portal.notify_keyboard_keycode(key, state).await?;
                if state { self.keys.insert(key); } else { self.keys.remove(&key); }
            }
            "keysym" => {
                if self.devices & 1 == 0 { return Err(anyhow!("keyboard permission missing")); }
                let key = bounded_integer(command, "keysym", 0, 0x0110ffff)?;
                let state = pressed()?;
                self.portal.notify_keyboard_keysym(key, state).await?;
                if state { self.keysyms.insert(key); } else { self.keysyms.remove(&key); }
            }
            "motion" => {
                let x = bounded_coordinate(command, "x", self.width)?;
                let y = bounded_coordinate(command, "y", self.height)?;
                self.portal.notify_pointer_motion_absolute(x, y).await?;
            }
            "button" => {
                let button = bounded_integer(command, "button", 272, 276)?;
                let state = pressed()?;
                self.portal.notify_pointer_button(button, state).await?;
                if state { self.buttons.insert(button); } else { self.buttons.remove(&button); }
            }
            "axis" => {
                let axis = bounded_integer(command, "axis", 0, 1)? as u32;
                let steps = bounded_integer(command, "steps", -1000, 1000)?;
                self.portal.notify_pointer_axis_discrete(axis, steps).await?;
            }
            _ => return Err(anyhow!("unsupported input type")),
        }
        Ok(())
    }

    async fn close(mut self) {
        self.stop.store(true, Ordering::Relaxed);
        for key in &self.keys { let _ = self.portal.notify_keyboard_keycode(*key, false).await; }
        for key in &self.keysyms { let _ = self.portal.notify_keyboard_keysym(*key, false).await; }
        for button in &self.buttons { let _ = self.portal.notify_pointer_button(*button, false).await; }
        self.portal.close_remote().await;
        if let Some(thread) = self.thread.take() {
            let _ = tokio::task::spawn_blocking(move || thread.join()).await;
        }
    }
}

impl Drop for Capture {
    fn drop(&mut self) { self.stop.store(true, Ordering::Relaxed); }
}

fn bounded_integer(value: &Value, key: &str, min: i32, max: i32) -> Result<i32> {
    let number = value.get(key).and_then(Value::as_i64).context("invalid input integer")?;
    if number < i64::from(min) || number > i64::from(max) { return Err(anyhow!("input integer out of range")); }
    Ok(number as i32)
}

fn bounded_coordinate(value: &Value, key: &str, maximum: u32) -> Result<f64> {
    let number = value.get(key).and_then(Value::as_f64).context("invalid coordinate")?;
    if !number.is_finite() || number < 0.0 || number >= f64::from(maximum) {
        return Err(anyhow!("coordinate outside authorized stream"));
    }
    Ok(number)
}

pub async fn run() -> Result<()> {
    let (tx, mut rx) = mpsc::channel::<Value>(4);
    let writer = tokio::spawn(async move {
        let mut output = tokio::io::stdout();
        while let Some(event) = rx.recv().await {
            let mut data = serde_json::to_vec(&event)?;
            data.push(b'\n');
            output.write_all(&data).await?;
            output.flush().await?;
        }
        Ok::<(), anyhow::Error>(())
    });
    let mut input = tokio::io::BufReader::new(tokio::io::stdin()).lines();
    let mut capture: Option<Capture> = None;
    while let Some(line) = input.next_line().await? {
        if line.len() > 4096 {
            let _ = tx.send(json!({"event":"error","message":"IPCCommandTooLarge"})).await;
            continue;
        }
        let command: Value = match serde_json::from_str(&line) {
            Ok(value) => value,
            Err(_) => { let _ = tx.send(json!({"event":"error","message":"InvalidIPCCommand"})).await; continue; }
        };
        match command.get("action").and_then(Value::as_str).unwrap_or("") {
            "start" => {
                if capture.is_some() {
                    let _ = tx.send(json!({"event":"error","message":"CaptureAlreadyStarted"})).await;
                    continue;
                }
                let fps = command.get("fps").and_then(Value::as_u64).unwrap_or(30);
                let bitrate = command.get("bitrate").and_then(Value::as_u64).unwrap_or(4000);
                if fps > 60 || bitrate > 20000 {
                    let _ = tx.send(json!({"event":"error","message":"InvalidEncoderSettings"})).await;
                    continue;
                }
                match Capture::start(fps as u32, bitrate as u32, tx.clone()).await {
                    Ok(value) => capture = Some(value),
                    Err(_) => { let _ = tx.send(json!({"event":"error","message":"RemoteDesktopPermissionOrCaptureFailed"})).await; }
                }
            }
            "input" => {
                let result = match capture.as_mut() {
                    Some(value) => value.input(&command).await,
                    None => Err(anyhow!("capture not authorized")),
                };
                if result.is_err() {
                    let _ = tx.send(json!({"event":"error","message":"InputNotAuthorizedOrInvalid"})).await;
                }
            }
            "stop" => {
                if let Some(value) = capture.take() { value.close().await; }
                let _ = tx.send(json!({"event":"stopped"})).await;
            }
            "shutdown" => break,
            _ => { let _ = tx.send(json!({"event":"error","message":"UnknownIPCCommand"})).await; }
        }
    }
    if let Some(value) = capture.take() { value.close().await; }
    drop(tx);
    writer.await??;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn coordinates_and_evdev_codes_are_checked_before_portal_calls() {
        assert_eq!(bounded_integer(&json!({"keycode":29}), "keycode", 0, 767).unwrap(), 29);
        assert!(bounded_integer(&json!({"keycode":768}), "keycode", 0, 767).is_err());
        assert!(bounded_integer(&json!({"keycode":-1}), "keycode", 0, 767).is_err());
        assert_eq!(bounded_coordinate(&json!({"x":960.0}), "x", 1920).unwrap(), 960.0);
        assert!(bounded_coordinate(&json!({"x":1920.0}), "x", 1920).is_err());
        assert!(bounded_coordinate(&json!({"x":-1}), "x", 1920).is_err());
    }

    #[test]
    fn encoded_size_preserves_desktop_aspect_and_even_dimensions() {
        assert_eq!(encoder_size(2880, 1800), (1600, 1000));
        assert_eq!(encoder_size(1920, 1200), (1600, 1000));
        assert_eq!(encoder_size(1280, 720), (1280, 720));
    }
}
