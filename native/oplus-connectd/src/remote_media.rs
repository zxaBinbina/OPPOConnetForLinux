//! Isolated, authorized Portal/PipeWire desktop capture and input for remote sessions.
//! Its JSON framing is private IPC, not the official SDK's media wire format.

use anyhow::{anyhow, Context, Result};
use base64::{engine::general_purpose::STANDARD, Engine};
use gstreamer as gst;
use gstreamer::prelude::*;
use gstreamer_app as gst_app;
use serde_json::{json, Value};
use std::collections::BTreeSet;
use std::fs::{self, OpenOptions};
use std::io::{BufRead, Read, Write};
use std::os::fd::{AsRawFd, OwnedFd};
use std::os::unix::fs::OpenOptionsExt;
use std::path::Path;
use std::sync::{atomic::{AtomicBool, AtomicU32, Ordering}, Arc};
use std::time::{Duration, Instant};
use tokio::io::AsyncWriteExt;
use tokio::sync::mpsc;
use crate::expand_cast::{acquire_remote_portal, PortalSession};
use crate::remote_video::Profile;

fn valid_restore_token(value: &str) -> bool {
    !value.is_empty() && value.len() <= 128 && value.bytes().all(|byte| byte.is_ascii_graphic())
}

fn load_restore_token(path: &Path) -> Option<String> {
    let mut value = String::new();
    OpenOptions::new().read(true).custom_flags(libc::O_NOFOLLOW)
        .open(path).ok()?.take(129).read_to_string(&mut value).ok()?;
    valid_restore_token(&value).then_some(value)
}

fn save_restore_token(path: &Path, value: Option<&str>) -> std::io::Result<()> {
    let Some(value) = value.filter(|value| valid_restore_token(value)) else {
        return match fs::remove_file(path) {
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(()),
            result => result,
        };
    };
    let temporary = path.with_extension(format!("{}.tmp", std::process::id()));
    let mut file = OpenOptions::new().write(true).create_new(true).mode(0o600).open(&temporary)?;
    let result = file.write_all(value.as_bytes()).and_then(|()| file.sync_all())
        .and_then(|()| fs::rename(&temporary, path));
    if result.is_err() {
        let _ = fs::remove_file(temporary);
    }
    result
}

struct EncoderConfig {
    node: u32,
    width: u32,
    height: u32,
    profile: Profile,
    bitrate: Arc<AtomicU32>,
    started: Value,
}

struct EncoderExit {
    generation: u64,
    announced: bool,
    message: &'static str,
}

fn enqueue_encoded(tx: &mpsc::Sender<Value>, mut event: Value, stop: &AtomicBool) -> Result<bool> {
    while !stop.load(Ordering::Relaxed) {
        match tx.try_send(event) {
            Ok(()) => return Ok(true),
            Err(mpsc::error::TrySendError::Full(value)) => {
                event = value;
                std::thread::sleep(Duration::from_millis(5));
            }
            Err(mpsc::error::TrySendError::Closed(_)) => return Err(anyhow!("DesktopEncoderConsumerClosed")),
        }
    }
    Ok(false)
}

fn spawn_encoder(fd: OwnedFd, config: EncoderConfig, tx: mpsc::Sender<Value>,
                 stop: Arc<AtomicBool>, ready: Arc<AtomicBool>,
                 ended: mpsc::UnboundedSender<EncoderExit>, generation: u64)
                 -> Result<std::thread::JoinHandle<()>> {
    Ok(std::thread::Builder::new().name("oppo-remote-encoder".into()).spawn(move || {
        let raw_fd = fd.as_raw_fd();
        let _fd_guard = fd;
        let EncoderConfig { node, width, height, profile, bitrate, started } = config;
        let mut announced = false;
        let result = (|| -> Result<()> {
            gst::init()?;
            let mut applied_bitrate = bitrate.load(Ordering::Relaxed);
            let chain = profile.chain(width, height, applied_bitrate);
            let description = format!(
                "pipewiresrc fd={raw_fd} path={node} do-timestamp=true keepalive-time=1000 on-disconnect=error ! \
                 {chain} ! \
                 appsink name=remote_sink sync=false max-buffers=1 drop=false"
            );
            let pipeline = gst::parse::launch(&description)?.downcast::<gst::Pipeline>()
                .map_err(|_| anyhow!("remote encoder is not a pipeline"))?;
            let sink = pipeline.by_name("remote_sink").context("remote appsink missing")?
                .downcast::<gst_app::AppSink>().map_err(|_| anyhow!("invalid remote appsink"))?;
            let encoder = pipeline.by_name("remote_encoder").context("remote encoder missing")?;
            let outcome = (|| -> Result<()> {
                pipeline.set_state(gst::State::Playing)?;
                let mut last_frame = Instant::now();
                while !stop.load(Ordering::Relaxed) {
                    let requested_bitrate = bitrate.load(Ordering::Relaxed);
                    if requested_bitrate != applied_bitrate {
                        profile.codec.set_bitrate(&encoder, requested_bitrate);
                        applied_bitrate = requested_bitrate;
                    }
                    if let Some(sample) = sink.try_pull_sample(gst::ClockTime::from_mseconds(100)) {
                        let buffer = sample.buffer().context("remote encoder returned no buffer")?;
                        let data = buffer.map_readable()?;
                        if data.size() > 2 * 1024 * 1024 {
                            return Err(anyhow!("DesktopEncoderFrameTooLarge"));
                        }
                        if !announced {
                            if buffer.flags().contains(gst::BufferFlags::DELTA_UNIT) {
                                return Err(anyhow!("initial desktop keyframe missing"));
                            }
                            if !enqueue_encoded(&tx, started.clone(), &stop)? {
                                break;
                            }
                            ready.store(true, Ordering::Release);
                            announced = true;
                        }
                        let frame = json!({"event":"frame", "codec":profile.codec.name(), "width":width, "height":height,
                                          "pts_ns":buffer.pts().map(|v| v.nseconds()),
                                          "keyframe":!buffer.flags().contains(gst::BufferFlags::DELTA_UNIT),
                                          "data":STANDARD.encode(data.as_slice())});
                        // Wait for room so backpressure reaches the leaky raw
                        // queue and encoded reference frames stay intact.
                        if !enqueue_encoded(&tx, frame, &stop)? {
                            break;
                        }
                        last_frame = Instant::now();
                    } else if sink.is_eos() {
                        return Err(anyhow!("DesktopEncoderEnded"));
                    } else if let Some(message) = pipeline.bus().and_then(|bus|
                               bus.pop_filtered(&[gst::MessageType::Error])) {
                        if let gst::MessageView::Error(error) = message.view() {
                            return Err(anyhow!("remote encoder error: {}", error.error()));
                        }
                    } else if last_frame.elapsed() > Duration::from_secs(10) {
                        return Err(anyhow!("DesktopEncoderStalled"));
                    }
                }
                Ok(())
            })();
            let _ = pipeline.set_state(gst::State::Null);
            outcome
        })();
        ready.store(false, Ordering::Release);
        stop.store(true, Ordering::Relaxed);
        if let Err(error) = result {
            let message = match error.to_string().as_str() {
                "DesktopEncoderStalled" => "DesktopEncoderStalled",
                "DesktopEncoderEnded" => "DesktopEncoderEnded",
                "DesktopEncoderFrameTooLarge" => "DesktopEncoderFrameTooLarge",
                _ => "DesktopEncoderFailed",
            };
            // This separate channel still reports failure when the frame queue is full.
            let _ = ended.send(EncoderExit { generation, announced, message });
        }
    })?)
}

struct Capture {
    _sharing: std::fs::File,
    generation: u64,
    portal: PortalSession,
    width: u32,
    height: u32,
    devices: u32,
    profile: Profile,
    screen: usize,
    stop: Arc<AtomicBool>,
    ready: Arc<AtomicBool>,
    bitrate: Arc<AtomicU32>,
    thread: Option<std::thread::JoinHandle<()>>,
    keys: BTreeSet<i32>,
    keysyms: BTreeSet<i32>,
    buttons: BTreeSet<i32>,
}

impl Capture {
    async fn start(fps: u32, bitrate: u32, tx: mpsc::Sender<Value>,
                   ended: mpsc::UnboundedSender<EncoderExit>, generation: u64) -> Result<Self> {
        if !(1..=60).contains(&fps) || !(256..=20000).contains(&bitrate) {
            return Err(anyhow!("invalid remote encoder settings"));
        }
        let sharing = crate::share_privacy::start().await?;
        let token_path = crate::paths::config_dir().join("remote-portal-token");
        let mut portal = acquire_remote_portal(load_restore_token(&token_path).as_deref()).await?;
        let (_, width, height, devices) = portal.remote_geometry();
        if devices & 3 != 3 {
            portal.close_remote().await;
            return Err(anyhow!("RemoteDesktopPermissionIncomplete"));
        }
        if save_restore_token(&token_path, portal.take_restore_token().as_deref()).is_err() {
            tracing::warn!("Could not update the remote desktop Portal restore token");
        }
        let fd = match portal.duplicate_pipewire_fd() {
            Ok(fd) => fd,
            Err(error) => { portal.close_remote().await; return Err(error.into()); }
        };
        let mut capture = Self { _sharing: sharing, generation, portal, width, height, devices, profile: Profile::initial(fps), screen: 0,
            stop: Arc::new(AtomicBool::new(false)), ready: Arc::new(AtomicBool::new(false)),
            bitrate: Arc::new(AtomicU32::new(bitrate)), thread: None,
            keys: BTreeSet::new(), keysyms: BTreeSet::new(), buttons: BTreeSet::new() };
        if let Err(error) = capture.start_encoder(fd, tx, ended) {
            capture.portal.close_remote().await;
            return Err(error);
        }
        Ok(capture)
    }

    fn start_encoder(&mut self, fd: OwnedFd, tx: mpsc::Sender<Value>, ended: mpsc::UnboundedSender<EncoderExit>) -> Result<()> {
        let (node, width, height, _) = self.portal.remote_geometry();
        (self.width, self.height) = (width, height);
        let (encoded_w, encoded_h) = self.profile.size(width, height);
        let screens: Vec<_> = self.portal.remote_streams().iter().take(16)
            .map(|&(_, width, height)| [width, height]).collect();
        let config = EncoderConfig { node, width: encoded_w, height: encoded_h,
            profile: self.profile, bitrate: Arc::clone(&self.bitrate),
            started: json!({"event":"started", "logical_width":width, "logical_height":height,
                           "width":encoded_w, "height":encoded_h, "devices":self.devices,
                           "codec":self.profile.codec.name(), "fps":self.profile.fps,
                           "max_width":self.profile.limit.0, "max_height":self.profile.limit.1,
                           "monochrome":self.profile.monochrome,
                           "screen":self.screen, "screens":screens}) };
        self.thread = Some(spawn_encoder(fd, config, tx, Arc::clone(&self.stop),
                                         Arc::clone(&self.ready), ended, self.generation)?);
        Ok(())
    }

    async fn restart(&mut self, screen: Option<usize>, profile: Profile, tx: mpsc::Sender<Value>,
                     ended: mpsc::UnboundedSender<EncoderExit>, generation: u64) -> Result<()> {
        if screen.is_some_and(|index| index == self.screen || index >= self.portal.remote_streams().len().min(16)) {
            return Err(anyhow!("invalid requested screen"));
        }
        // Reopen the same granted session. No new Portal request or extra display.
        let fd = self.portal.open_pipewire_remote().await?;
        self.release_inputs().await;
        self.stop_encoder().await;
        if let Some(index) = screen {
            self.portal.select_remote_stream(index)?;
            self.screen = index;
        }
        self.profile = profile;
        self.generation = generation;
        self.stop = Arc::new(AtomicBool::new(false));
        self.ready = Arc::new(AtomicBool::new(false));
        self.start_encoder(fd, tx, ended)
    }

    async fn input(&mut self, command: &Value) -> Result<()> {
        if self.stop.load(Ordering::Relaxed) || !self.ready.load(Ordering::Acquire) {
            return Err(anyhow!("remote capture is not ready"));
        }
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
            "motion_relative" => {
                let dx = bounded_delta(command, "dx", self.width)?;
                let dy = bounded_delta(command, "dy", self.height)?;
                self.portal.notify_pointer_motion(dx, dy).await?;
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

    async fn desktop_action(&self, name: &str) -> Result<()> {
        if !self.ready.load(Ordering::Acquire) || self.stop.load(Ordering::Relaxed) || self.devices & 1 == 0 {
            return Err(anyhow!("desktop input is not authorized"));
        }
        match name {
            "poweroff" | "reboot" => {
                let conn = zbus::Connection::system().await?;
                let method = if name == "reboot" { "Reboot" } else { "PowerOff" };
                conn.call_method(Some("org.freedesktop.login1"), "/org/freedesktop/login1",
                                 Some("org.freedesktop.login1.Manager"), method, &(false,)).await?;
            }
            "lock" => {
                self.portal.desktop_call("org.freedesktop.ScreenSaver", "/ScreenSaver",
                                         "org.freedesktop.ScreenSaver", "Lock", &()).await?;
            }
            "overview" | "maximize" | "minimize" | "show_desktop" | "previous_desktop" | "next_desktop" => {
                let shortcut = match name {
                    "maximize" => "Window Maximize",
                    "minimize" => "Window Minimize",
                    "show_desktop" => "Show Desktop",
                    "previous_desktop" => "Switch One Desktop to the Left",
                    "next_desktop" => "Switch One Desktop to the Right",
                    _ => "Overview",
                };
                self.portal.desktop_call("org.kde.kglobalaccel", "/component/kwin",
                                         "org.kde.kglobalaccel.Component", "invokeShortcut", &(shortcut,)).await?;
            }
            "runner" | "settings" | "task_manager" | "file_manager" => {
                let program = match name {
                    "runner" => "krunner",
                    "settings" => "systemsettings",
                    "file_manager" => "dolphin",
                    _ => "plasma-systemmonitor",
                };
                let mut child = tokio::process::Command::new(program)
                    .stdin(std::process::Stdio::null()).stdout(std::process::Stdio::null())
                    .stderr(std::process::Stdio::null()).spawn()?;
                tokio::spawn(async move { let _ = child.wait().await; });
            }
            "logout_prompt" => {
                self.portal.desktop_call("org.kde.LogoutPrompt", "/LogoutPrompt",
                                         "org.kde.LogoutPrompt", "promptAll", &()).await?;
            }
            _ => return Err(anyhow!("unknown desktop action")),
        }
        Ok(())
    }

    async fn release_inputs(&mut self) {
        for key in std::mem::take(&mut self.keys) { let _ = self.portal.notify_keyboard_keycode(key, false).await; }
        for key in std::mem::take(&mut self.keysyms) { let _ = self.portal.notify_keyboard_keysym(key, false).await; }
        for button in std::mem::take(&mut self.buttons) { let _ = self.portal.notify_pointer_button(button, false).await; }
    }

    async fn stop_encoder(&mut self) {
        self.ready.store(false, Ordering::Release);
        self.stop.store(true, Ordering::Relaxed);
        if let Some(thread) = self.thread.take() {
            let _ = tokio::task::spawn_blocking(move || thread.join()).await;
        }
    }

    async fn close(mut self) {
        self.release_inputs().await;
        self.stop_encoder().await;
        self.portal.close_remote().await;
    }
}

impl Drop for Capture {
    fn drop(&mut self) {
        self.ready.store(false, Ordering::Release);
        self.stop.store(true, Ordering::Relaxed);
    }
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

fn bounded_delta(value: &Value, key: &str, extent: u32) -> Result<f64> {
    let number = value.get(key).and_then(Value::as_f64).context("invalid pointer delta")?;
    // Normalized coordinates plus the supported 10x sensitivity remain bounded.
    if !number.is_finite() || number.abs() > f64::from(extent) * 32.0 {
        return Err(anyhow!("pointer delta outside authorized stream bounds"));
    }
    Ok(number)
}

enum Command {
    Data(Vec<u8>),
    TooLarge,
}

fn read_command(input: &mut impl BufRead) -> std::io::Result<Option<Command>> {
    let mut bytes = Vec::new();
    let mut too_large = false;
    loop {
        let available = input.fill_buf()?;
        if available.is_empty() {
            return Ok(if too_large { Some(Command::TooLarge) }
                else if bytes.is_empty() { None }
                else { Some(Command::Data(bytes)) });
        }
        let newline = available.iter().position(|&byte| byte == b'\n');
        let length = newline.unwrap_or(available.len());
        if !too_large {
            if bytes.len() + length > 4096 {
                too_large = true;
                bytes.clear();
            } else {
                bytes.extend_from_slice(&available[..length]);
            }
        }
        input.consume(length + usize::from(newline.is_some()));
        if newline.is_some() {
            return Ok(Some(if too_large { Command::TooLarge } else { Command::Data(bytes) }));
        }
    }
}

fn encoder_settings(command: &Value) -> Result<(u32, u32)> {
    let integer = |name: &str, default: u64| -> Result<u64> {
        match command.get(name) {
            None => Ok(default),
            Some(value) => value.as_u64().context("invalid encoder integer"),
        }
    };
    let fps = integer("fps", 30)?;
    let bitrate = integer("bitrate", 4000)?;
    if !(1..=60).contains(&fps) || !(256..=20000).contains(&bitrate) {
        return Err(anyhow!("invalid encoder settings"));
    }
    Ok((fps as u32, bitrate as u32))
}

pub async fn run() -> Result<()> {
    let (tx, mut rx) = mpsc::channel::<Value>(4);
    let mut writer = tokio::spawn(async move {
        let mut output = tokio::io::stdout();
        while let Some(event) = rx.recv().await {
            let mut data = serde_json::to_vec(&event)?;
            data.push(b'\n');
            output.write_all(&data).await?;
            output.flush().await?;
        }
        Ok::<(), anyhow::Error>(())
    });
    let (commands_tx, mut commands_rx) = mpsc::channel(4);
    // A detached stdin thread avoids an uncancellable tokio blocking read
    // keeping the runtime alive after a shutdown command or encoder failure.
    std::thread::Builder::new().name("oppo-remote-stdin".into()).spawn(move || {
        let mut input = std::io::stdin().lock();
        loop {
            match read_command(&mut input) {
                Ok(Some(command)) => if commands_tx.blocking_send(Ok(command)).is_err() { break; },
                Ok(None) => break,
                Err(error) => { let _ = commands_tx.blocking_send(Err(error)); break; }
            }
        }
    })?;
    let (ended_tx, mut ended_rx) = mpsc::unbounded_channel::<EncoderExit>();
    let mut capture: Option<Capture> = None;
    let mut generation = 0u64;
    let mut writer_finished = false;
    let outcome = loop {
        let line = tokio::select! {
            result = &mut writer => {
                writer_finished = true;
                break result.map_err(anyhow::Error::from).and_then(|value| value);
            }
            event = ended_rx.recv() => {
                if let Some(event) = event {
                    if capture.as_ref().is_some_and(|value| value.generation == event.generation) {
                        // A codec plugin can be present but refuse the source caps. Only
                        // retry before announcing the profile and at most once.
                        if let Some(value) = capture.as_mut() {
                            let fallback = value.profile.fallback();
                            if !event.announced && fallback != value.profile {
                                generation = generation.wrapping_add(1);
                                if value.restart(None, fallback, tx.clone(), ended_tx.clone(), generation).await.is_ok() {
                                    continue;
                                }
                            }
                        }
                        if let Some(value) = capture.take() { value.close().await; }
                        let _ = tx.send(json!({"event":"error","message":event.message})).await;
                    }
                }
                continue;
            }
            command = commands_rx.recv() => match command {
                Some(Ok(Command::Data(bytes))) => bytes,
                Some(Ok(Command::TooLarge)) => {
                    let _ = tx.send(json!({"event":"error","message":"IPCCommandTooLarge"})).await;
                    continue;
                }
                Some(Err(error)) => break Err(error.into()),
                None => break Ok(()),
            },
        };
        let command: Value = match serde_json::from_slice(&line) {
            Ok(value) => value,
            Err(_) => { let _ = tx.send(json!({"event":"error","message":"InvalidIPCCommand"})).await; continue; }
        };
        match command.get("action").and_then(Value::as_str).unwrap_or("") {
            "start" => {
                if capture.is_some() {
                    let _ = tx.send(json!({"event":"error","message":"CaptureAlreadyStarted"})).await;
                    continue;
                }
                let (fps, bitrate) = match encoder_settings(&command) {
                    Ok(settings) => settings,
                    Err(_) => {
                        let _ = tx.send(json!({"event":"error","message":"InvalidEncoderSettings"})).await;
                        continue;
                    }
                };
                generation = generation.wrapping_add(1);
                match Capture::start(fps, bitrate, tx.clone(), ended_tx.clone(), generation).await {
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
            "bitrate" => {
                if let (Some(value), Ok(bitrate)) = (&capture, bounded_integer(&command, "bitrate", 256, 20000)) {
                    value.bitrate.store(bitrate as u32, Ordering::Relaxed);
                }
            }
            "switch_screen" => {
                generation = generation.wrapping_add(1);
                let result = match (capture.as_mut(), bounded_integer(&command, "screen", 0, 15)) {
                    (Some(value), Ok(index)) => value.restart(Some(index as usize), value.profile,
                        tx.clone(), ended_tx.clone(), generation).await,
                    _ => Err(anyhow!("screen switch not authorized")),
                };
                if result.is_err() {
                    let _ = tx.send(json!({"event":"switch_failed"})).await;
                }
            }
            "video_profile" => {
                generation = generation.wrapping_add(1);
                let result = match (capture.as_mut(), Profile::requested(&command)) {
                    (Some(value), Ok(profile)) if value.ready.load(Ordering::Acquire) => {
                        let profile = if profile.available() { profile } else { profile.fallback() };
                        value.restart(None, profile, tx.clone(), ended_tx.clone(), generation).await
                    }
                    _ => Err(anyhow!("video profile not authorized or invalid")),
                };
                if result.is_err() {
                    let _ = tx.send(json!({"event":"error","message":"VideoProfileFailed"})).await;
                }
            }
            "desktop_action" => {
                let result = match (&capture, command.get("name").and_then(Value::as_str)) {
                    (Some(value), Some(name)) => tokio::time::timeout(Duration::from_secs(3), value.desktop_action(name))
                        .await.context("desktop action timed out").and_then(|result| result),
                    _ => Err(anyhow!("desktop action not authorized")),
                };
                if result.is_err() {
                    let _ = tx.send(json!({"event":"action_denied"})).await;
                }
            }
            "stop" => {
                if let Some(value) = capture.take() { value.close().await; }
                let _ = tx.send(json!({"event":"stopped"})).await;
            }
            "shutdown" => break Ok(()),
            _ => { let _ = tx.send(json!({"event":"error","message":"UnknownIPCCommand"})).await; }
        }
    };
    if let Some(value) = capture.take() { value.close().await; }
    drop(tx);
    if !writer_finished { writer.await??; }
    outcome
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
        assert_eq!(bounded_delta(&json!({"dx":-58}), "dx", 1920).unwrap(), -58.0);
        assert_eq!(bounded_delta(&json!({"dx":0}), "dx", 1920).unwrap(), 0.0);
        for value in [json!(61441), json!(-61441), json!("1"), json!(null), json!(true)] {
            assert!(bounded_delta(&json!({"dx":value}), "dx", 1920).is_err());
        }
    }

    #[test]
    fn encoded_size_preserves_desktop_aspect_and_even_dimensions() {
        let profile = Profile::initial(30);
        assert_eq!(profile.size(2880, 1800), (1600, 1000));
        assert_eq!(profile.size(1920, 1200), (1600, 1000));
        assert_eq!(profile.size(1280, 720), (1280, 720));
    }

    #[test]
    fn invalid_encoder_arguments_cannot_fall_back_to_a_portal_request() {
        for command in [json!({"fps":0}), json!({"fps":true}), json!({"fps":"30"}),
                        json!({"fps":1.5}), json!({"fps":-1}), json!({"bitrate":255})] {
            assert!(encoder_settings(&command).is_err());
        }
        assert_eq!(encoder_settings(&json!({})).unwrap(), (30, 4000));
    }

    #[test]
    fn oversized_command_is_drained_without_losing_the_following_command() {
        let mut data = vec![b'x'; 65536];
        data.extend_from_slice(b"\n{\"action\":\"shutdown\"}\n");
        let mut input = std::io::BufReader::with_capacity(31, std::io::Cursor::new(data));
        assert!(matches!(read_command(&mut input).unwrap(), Some(Command::TooLarge)));
        match read_command(&mut input).unwrap().unwrap() {
            Command::Data(bytes) => assert_eq!(bytes, b"{\"action\":\"shutdown\"}"),
            Command::TooLarge => panic!("following command was lost"),
        }
        assert!(read_command(&mut input).unwrap().is_none());
    }

    #[test]
    fn encoded_backpressure_preserves_references_and_can_be_cancelled() {
        let (tx, mut rx) = mpsc::channel(1);
        let stop = AtomicBool::new(false);
        assert!(enqueue_encoded(&tx, json!({"sequence":1}), &stop).unwrap());
        std::thread::scope(|scope| {
            let pending = scope.spawn(|| enqueue_encoded(&tx, json!({"sequence":2}), &stop).unwrap());
            assert_eq!(rx.blocking_recv().unwrap()["sequence"], 1);
            assert!(pending.join().unwrap());
        });
        stop.store(true, Ordering::Relaxed);
        assert!(!enqueue_encoded(&tx, json!({"sequence":3}), &stop).unwrap());
        assert_eq!(rx.try_recv().unwrap()["sequence"], 2);
    }

    #[test]
    fn synthetic_frames_encode_and_decode_without_duplicating_idle_updates() -> Result<()> {
        gst::init()?;
        let chain = Profile::initial(30).chain(320, 240, 1000);
        let pipeline = gst::parse::launch(&format!(
            "videotestsrc is-live=true num-buffers=3 pattern=black ! \
             video/x-raw,width=320,height=240,framerate=10/1 ! {chain} ! \
             avdec_h264 output-corrupt=false max-threads=1 ! videoconvert ! \
             video/x-raw,format=I420 ! appsink name=decoded sync=false max-buffers=1 drop=false"
        ))?.downcast::<gst::Pipeline>().map_err(|_| anyhow!("invalid synthetic pipeline"))?;
        let sink = pipeline.by_name("decoded").context("synthetic appsink missing")?
            .downcast::<gst_app::AppSink>().map_err(|_| anyhow!("invalid synthetic appsink"))?;
        let result = (|| -> Result<()> {
            pipeline.set_state(gst::State::Playing)?;
            let mut timestamps = Vec::new();
            let deadline = Instant::now() + Duration::from_secs(5);
            while Instant::now() < deadline {
                if let Some(sample) = sink.try_pull_sample(gst::ClockTime::from_mseconds(200)) {
                    let buffer = sample.buffer().context("synthetic frame missing")?;
                    assert_eq!(buffer.size(), 320 * 240 * 3 / 2);
                    timestamps.push(buffer.pts().context("synthetic PTS missing")?.nseconds());
                } else if sink.is_eos() {
                    break;
                }
            }
            assert!(sink.is_eos(), "synthetic encoder/decoder did not finish");
            assert_eq!(timestamps.len(), 3, "idle frames were duplicated or lost");
            assert!(timestamps.windows(2).all(|pair| pair[1] - pair[0] == 100_000_000));
            Ok(())
        })();
        let _ = pipeline.set_state(gst::State::Null);
        result
    }
}
