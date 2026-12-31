//! Oplus_ExpandCast: stream this PC's desktop to the phone over ODMF + WebRTC H.264.
//! Mirrors the official ExpandCast tablet/pad protocol used by ColorOS O+ Connect.

use anyhow::{anyhow, Context, Result};
use bytes::BytesMut;
use futures_util::StreamExt;
use gstreamer as gst;
use gstreamer::prelude::*;
use gstreamer_app as gst_app;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::os::fd::{AsRawFd, OwnedFd};
use zbus::zvariant::{
    OwnedFd as ZOwnedFd, OwnedObjectPath, OwnedValue, Value as ZValue,
};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::{mpsc, watch};
use tracing::{info, warn};
use webrtc::api::interceptor_registry::register_default_interceptors;
use webrtc::api::media_engine::{MediaEngine, MIME_TYPE_H264, MIME_TYPE_OPUS};
use webrtc::api::APIBuilder;
use webrtc::data_channel::RTCDataChannel;
use webrtc::ice_transport::ice_candidate::RTCIceCandidateInit;
use webrtc::interceptor::registry::Registry;
use webrtc::peer_connection::configuration::RTCConfiguration;
use webrtc::peer_connection::peer_connection_state::RTCPeerConnectionState;
use webrtc::peer_connection::sdp::session_description::RTCSessionDescription;
use webrtc::peer_connection::RTCPeerConnection;
use webrtc::rtp::packet::Packet;
use webrtc::rtp_transceiver::rtp_codec::{
    RTCRtpCodecCapability, RTCRtpCodecParameters, RTPCodecType,
};
use webrtc::rtp_transceiver::RTCPFeedback;
use webrtc::track::track_local::track_local_static_rtp::TrackLocalStaticRTP;
use webrtc::track::track_local::TrackLocalWriter;
use webrtc::util::Unmarshal;

use crate::cast;
use crate::databus::DataBusMsg;

pub const EXPAND_CAST_PORT: u16 = 7239;

#[derive(Clone)]
struct ExpandConfig {
    local_ip: String,
    peer_ip: String,
    local_name: String,
    peer_name: String,
    local_device_id: String,
    remote_device_id: String,
    mode: u8,
}

pub struct ExpandCastSession {
    pub auth: cast::OdmfAuthInfo,
    pub config: ExpandConfig,
    stop_tx: watch::Sender<bool>,
    peer_size_tx: watch::Sender<Option<(u32, u32)>>,
    task: tokio::task::JoinHandle<()>,
}

impl Drop for ExpandCastSession {
    fn drop(&mut self) {
        let _ = self.stop_tx.send(true);
        let _ = std::fs::write("/tmp/oplus-connect-expand.flag", "0");
    }
}

impl ExpandCastSession {
    pub async fn start(
        local_ip: String,
        peer_ip: String,
        local_name: String,
        peer_name: String,
        local_device_id: String,
        remote_device_id: String,
        mode: u8,
    ) -> Result<Self> {
        let listener = TcpListener::bind(("0.0.0.0", EXPAND_CAST_PORT))
            .await
            .with_context(|| format!("bind ExpandCast ODMF port {EXPAND_CAST_PORT}"))?;
        let auth = cast::OdmfAuthInfo::generate();
        let (stop_tx, stop_rx) = watch::channel(false);
        let (peer_size_tx, peer_size_rx) = watch::channel(None);
        let config = ExpandConfig {
            local_ip,
            peer_ip,
            local_name,
            peer_name,
            local_device_id,
            remote_device_id,
            mode,
        };
        let auth_task = auth.clone();
        let config_task = config.clone();
        let task = tokio::spawn(async move {
            if let Err(e) = run_server(listener, auth_task, config_task, peer_size_rx, stop_rx).await {
                warn!("ExpandCast ODMF server ended: {e}");
            }
        });
        let _ = std::fs::write("/tmp/oplus-connect-expand.flag", "1");
        info!("ExpandCast ODMF server listening on 0.0.0.0:{EXPAND_CAST_PORT} (mode={mode})");
        Ok(Self {
            auth,
            config,
            stop_tx,
            peer_size_tx,
            task,
        })
    }

    pub fn mode(&self) -> u8 {
        self.config.mode
    }

    pub fn set_peer_size(&self, width: u32, height: u32) {
        let _ = self.peer_size_tx.send(Some((width, height)));
        info!("ExpandCast phone resolution -> {width}x{height}");
    }

    pub fn stop(&mut self) {
        let _ = self.stop_tx.send(true);
        let _ = std::fs::write("/tmp/oplus-connect-expand.flag", "0");
    }

    pub async fn stop_and_wait(mut self) {
        self.stop();
        let _ = tokio::time::timeout(Duration::from_millis(1200), &mut self.task).await;
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct KscreenOutput {
    pub name: String,
    pub enabled: bool,
    pub priority: u32,
    pub x: i32,
    pub y: i32,
    pub width: u32,
    pub height: u32,
}

fn strip_ansi(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    let mut chars = input.chars().peekable();
    while let Some(c) = chars.next() {
        if c == '\x1b' && chars.peek() == Some(&'[') {
            chars.next();
            for nc in chars.by_ref() {
                if nc.is_ascii_alphabetic() {
                    break;
                }
            }
        } else {
            out.push(c);
        }
    }
    out
}

pub fn parse_kscreen_outputs(raw: &str) -> Vec<KscreenOutput> {
    let clean = strip_ansi(raw);
    let mut outputs = Vec::new();
    let mut current: Option<KscreenOutput> = None;
    for line in clean.lines() {
        let trimmed = line.trim();
        if let Some(rest) = trimmed.strip_prefix("Output:") {
            if let Some(cur) = current.take() {
                outputs.push(cur);
            }
            let mut parts = rest.split_whitespace();
            let _id = parts.next();
            let name = parts.next().unwrap_or("").to_string();
            if !name.is_empty() {
                current = Some(KscreenOutput {
                    name,
                    enabled: false,
                    priority: 99,
                    x: 0,
                    y: 0,
                    width: 0,
                    height: 0,
                });
            }
            continue;
        }
        if let Some(ref mut cur) = current {
            if trimmed == "enabled" {
                cur.enabled = true;
            } else if let Some(p) = trimmed.strip_prefix("priority ") {
                if let Ok(v) = p.trim().parse::<u32>() {
                    cur.priority = v;
                }
            } else if let Some(g) = trimmed.strip_prefix("Geometry:") {
                let mut parts = g.split_whitespace();
                if let (Some(pos), Some(size)) = (parts.next(), parts.next()) {
                    if let Some((xs, ys)) = pos.split_once(',') {
                        if let (Ok(x), Ok(y)) = (xs.parse::<i32>(), ys.parse::<i32>()) {
                            cur.x = x;
                            cur.y = y;
                        }
                    }
                    if let Some((ws, hs)) = size.split_once('x') {
                        if let (Ok(w), Ok(h)) = (ws.parse::<u32>(), hs.parse::<u32>()) {
                            cur.width = w;
                            cur.height = h;
                        }
                    }
                }
            }
        }
    }
    if let Some(cur) = current {
        outputs.push(cur);
    }
    outputs
}

async fn query_kscreen_outputs() -> Vec<KscreenOutput> {
    let out = match tokio::process::Command::new("kscreen-doctor")
        .arg("-o")
        .output()
        .await
    {
        Ok(o) if o.status.success() => o,
        _ => return Vec::new(),
    };
    parse_kscreen_outputs(&String::from_utf8_lossy(&out.stdout))
}

pub async fn query_primary_logical_size() -> (u32, u32) {
    let outputs = query_kscreen_outputs().await;
    if let Some(primary) = outputs
        .iter()
        .filter(|o| o.enabled && o.width > 0 && o.height > 0)
        .min_by_key(|o| o.priority)
    {
        return (primary.width, primary.height);
    }
    (1920, 1080)
}

fn outputs_overlap(a: &KscreenOutput, b: &KscreenOutput) -> bool {
    if a.width == 0 || a.height == 0 || b.width == 0 || b.height == 0 {
        return false;
    }
    let ax2 = a.x + a.width as i32;
    let ay2 = a.y + a.height as i32;
    let bx2 = b.x + b.width as i32;
    let by2 = b.y + b.height as i32;
    a.x < bx2 && ax2 > b.x && a.y < by2 && ay2 > b.y
}

async fn position_new_virtual_output(before: &[KscreenOutput]) {
    let before_names: std::collections::HashSet<&str> =
        before.iter().map(|o| o.name.as_str()).collect();
    let right_edge = before
        .iter()
        .filter(|o| o.enabled && o.width > 0)
        .map(|o| o.x + o.width as i32)
        .max()
        .unwrap_or(1920);
    for attempt in 0..5 {
        tokio::time::sleep(Duration::from_millis(if attempt == 0 { 250 } else { 300 })).await;
        let now = query_kscreen_outputs().await;
        if now.is_empty() {
            return;
        }
        let new_outs: Vec<&KscreenOutput> = now
            .iter()
            .filter(|o| o.enabled && !before_names.contains(o.name.as_str()))
            .collect();
        if new_outs.is_empty() {
            continue;
        }
        info!("ExpandCast virtual display detected via kscreen-doctor: {new_outs:?}");
        for virt in new_outs {
            let overlaps_existing = before
                .iter()
                .any(|orig| orig.enabled && outputs_overlap(orig, virt));
            if overlaps_existing {
                let arg = format!("output.{}.position.{},0", virt.name, right_edge);
                info!(
                    "ExpandCast virtual output {} overlaps primary at ({},{} {}x{}) -> relocating with `kscreen-doctor {arg}`",
                    virt.name, virt.x, virt.y, virt.width, virt.height
                );
                let _ = tokio::process::Command::new("kscreen-doctor")
                    .arg(&arg)
                    .output()
                    .await;
            }
        }
        let after = query_kscreen_outputs().await;
        info!("ExpandCast kscreen outputs after virtual placement: {after:?}");
        return;
    }
    let now = query_kscreen_outputs().await;
    info!("ExpandCast kscreen outputs (no new output detected): {now:?}");
}

pub fn dbs_msg(
    local_dev_id: [u8; 6],
    peer_dev_id: [u8; 6],
    msg_cmd: &str,
    body: Value,
    seq: u64,
) -> DataBusMsg {
    let msg_body = if let Some(s) = body.as_str() {
        s.to_string()
    } else {
        body.to_string()
    };
    let msg = json!({
        "client_id": -1,
        "msg_cmd": msg_cmd,
        "msg_body": msg_body,
        "msg_type": 0,
        "msg_value": 0,
    });
    DataBusMsg::build_topic_data(
        local_dev_id,
        peer_dev_id,
        "Oplus_ExpandCast",
        "ex_ability_sync",
        &msg.to_string(),
        seq,
    )
}

async fn write_frame<W: AsyncWrite + Unpin>(w: &mut W, payload: &[u8]) -> Result<()> {
    let len = u16::try_from(payload.len()).map_err(|_| anyhow!("ODMF frame too large: {}", payload.len()))?;
    w.write_all(&len.to_be_bytes()).await?;
    w.write_all(payload).await?;
    w.flush().await?;
    Ok(())
}

async fn read_frame<R: AsyncRead + Unpin>(r: &mut R) -> Result<Vec<u8>> {
    let mut hdr = [0u8; 2];
    r.read_exact(&mut hdr).await?;
    let len = u16::from_be_bytes(hdr) as usize;
    let mut buf = vec![0u8; len];
    r.read_exact(&mut buf).await?;
    Ok(buf)
}

fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

async fn run_server(
    listener: TcpListener,
    auth: cast::OdmfAuthInfo,
    config: ExpandConfig,
    peer_size_rx: watch::Receiver<Option<(u32, u32)>>,
    mut stop_rx: watch::Receiver<bool>,
) -> Result<()> {
    loop {
        tokio::select! {
            _ = stop_rx.changed() => {
                if *stop_rx.borrow() { break; }
            }
            accepted = listener.accept() => {
                let (stream, peer) = accepted?;
                info!("ExpandCast ODMF connection from {peer}");
                if let Err(e) = handle_connection(stream, peer, auth.clone(), config.clone(), peer_size_rx.clone(), stop_rx.clone()).await {
                    warn!("ExpandCast ODMF connection {peer} ended: {e}");
                }
                if *stop_rx.borrow() { break; }
            }
        }
    }
    Ok(())
}

async fn handle_connection(
    mut stream: TcpStream,
    peer: std::net::SocketAddr,
    auth: cast::OdmfAuthInfo,
    config: ExpandConfig,
    peer_size_rx: watch::Receiver<Option<(u32, u32)>>,
    mut stop_rx: watch::Receiver<bool>,
) -> Result<()> {
    let _ = stream.set_nodelay(true);
    let local_bus_id = format!("11{}", cast::random_num_string(6));

    // 1. ODMF auth handshake (same wire protocol as phone mirroring sink).
    let auth_req = json!({
        "cmd": "OdmfAuthRequest",
        "msg": now_ms(),
        "auth_version": auth.auth_version,
    })
    .to_string();
    write_frame(&mut stream, auth_req.as_bytes()).await?;
    info!("  <- ExpandCast TX OdmfAuthRequest to {peer}");

    let raw = read_frame(&mut stream).await?;
    let v: Value = serde_json::from_slice(&raw).context("parse OdmfAuthResponse")?;
    if v.get("cmd").and_then(|c| c.as_str()) != Some("OdmfAuthResponse") {
        return Err(anyhow!("expected OdmfAuthResponse, got {v}"));
    }
    let auth_val = match v.get("auth_info") {
        Some(Value::String(s)) => serde_json::from_str::<Value>(s).unwrap_or(Value::Null),
        Some(obj @ Value::Object(_)) => obj.clone(),
        _ => Value::Null,
    };
    let pub_k = auth_val.get("public_key").and_then(|x| x.as_str()).unwrap_or("");
    let cipher = auth_val.get("encrypt_cipher").and_then(|x| x.as_str()).unwrap_or("");
    let iv = auth_val.get("iv").and_then(|x| x.as_str()).unwrap_or("");
    let ts = auth_val
        .get("timestamp")
        .and_then(|x| x.as_str().map(String::from).or_else(|| x.as_i64().map(|n| n.to_string())))
        .unwrap_or_default();
    let shared_key = auth
        .verify_client_identity(pub_k, cipher, iv, &ts)
        .context("ExpandCast VerifyClientIdentity")?;
    let ok_json = auth.build_auth_success_json(&shared_key)?;
    write_frame(&mut stream, ok_json.as_bytes()).await?;
    info!("  *** ExpandCast ODMF AUTH VERIFIED *** phone={peer}");

    // 2. Wait for PairRequest (encrypted), answering pings meanwhile.
    loop {
        let raw = read_frame(&mut stream).await?;
        let text = if raw.first() == Some(&0x01) {
            String::from_utf8_lossy(&cast::decrypt_signaling_payload(&auth.odmf_key, &raw)?).to_string()
        } else {
            String::from_utf8_lossy(&raw).to_string()
        };
        let v: Value = match serde_json::from_str(&text) {
            Ok(v) => v,
            Err(_) => continue,
        };
        match v.get("cmd").and_then(|c| c.as_str()).unwrap_or("") {
            "ping" => {
                write_frame(&mut stream, br#"{"cmd":"pong"}"#).await?;
            }
            "PairRequest" => {
                let pair_ok = json!({
                    "cmd": "PairSuccess",
                    "remote_transportbus_id": local_bus_id,
                    "remote_user_id": "1234",
                    "remote_user_name": "mac_sink",
                    "platform": "mac",
                    "high_performance": false,
                    "x264": false,
                })
                .to_string();
                write_frame(&mut stream, pair_ok.as_bytes()).await?;
                info!("  <- ExpandCast TX PairSuccess to {peer}");
                break;
            }
            other => info!("  ExpandCast pre-pair RX cmd={other:?}: {text}"),
        }
    }

    // 3. Split stream, start frame reader task.
    let (mut rd, mut wr) = stream.into_split();
    // Reader channel: get frame bytes as Vec<u8>, then let main loop handle.
    // Writer is only used by main loop, so select cancellation cannot corrupt frames.
    let (frame_tx, mut frame_rx) = mpsc::channel::<Result<Vec<u8>>>(32);
    let reader_task = tokio::spawn(async move {
        loop {
            match read_frame(&mut rd).await {
                Ok(f) => {
                    if frame_tx.send(Ok(f)).await.is_err() {
                        break;
                    }
                }
                Err(e) => {
                    let _ = frame_tx.send(Err(e)).await;
                    break;
                }
            }
        }
    });

    let (out_tx, mut out_rx) = mpsc::unbounded_channel::<(String, String, bool)>();
    let (touch_tx, touch_rx) = mpsc::channel::<TouchEvent>(256);
    let (media_stop_tx, media_stop_rx) = watch::channel(false);
    let media_stop_flag = Arc::new(AtomicBool::new(false));

    // 4. Build WebRTC source (offerer): H.264 PT 100 sendonly + OdmfDataChannel.
    let source = match SourceMedia::start(
        out_tx.clone(),
        touch_tx,
        Arc::clone(&media_stop_flag),
        media_stop_rx.clone(),
    )
    .await
    {
        Ok(s) => s,
        Err(e) => {
            warn!("ExpandCast failed to start WebRTC source: {e}");
            reader_task.abort();
            return Err(e);
        }
    };
    info!("  <- ExpandCast source WebRTC offer queued to {peer}");

    let mut media_task = tokio::spawn(run_media(
        source.track.clone(),
        source.audio_track.clone(),
        touch_rx,
        peer_size_rx,
        config.clone(),
        media_stop_flag.clone(),
        media_stop_rx,
    ));

    let mut closed = false;
    while !closed {
        tokio::select! {
            _ = stop_rx.changed() => {
                if *stop_rx.borrow() { break; }
            }
            maybe = frame_rx.recv() => {
                let Some(frame_res) = maybe else { break; };
                let raw = match frame_res {
                    Ok(r) => r,
                    Err(_) => break,
                };
                if raw.is_empty() { continue; }
                let (was_enc, text) = if raw[0] == 0x01 {
                    let pt = cast::decrypt_signaling_payload(&auth.odmf_key, &raw)?;
                    (true, String::from_utf8_lossy(&pt).to_string())
                } else {
                    (false, String::from_utf8_lossy(&raw).to_string())
                };
                let v: Value = match serde_json::from_str(&text) {
                    Ok(v) => v,
                    Err(e) => {
                        warn!("ExpandCast RX non-JSON (enc={was_enc}): {e} {text}");
                        continue;
                    }
                };
                let cmd = v.get("cmd").and_then(|c| c.as_str()).unwrap_or("");
                match cmd {
                    "ping" => write_frame(&mut wr, br#"{"cmd":"pong"}"#).await?,
                    "send" => {
                        let inner = v.get("msg").cloned().unwrap_or(Value::Null);
                        if let Err(e) = source.handle_signaling_msg(&inner).await {
                            warn!("ExpandCast handle_signaling_msg error: {e}");
                        }
                    }
                    "customBroadcast" => {
                        let s = v.to_string();
                        if s.contains("REMOTE_DISCONNECT") {
                            info!("ExpandCast phone sent REMOTE_DISCONNECT");
                            closed = true;
                        } else {
                            info!("ExpandCast customBroadcast: {s}");
                        }
                    }
                    "bye" => {
                        info!("ExpandCast phone sent bye");
                        closed = true;
                    }
                    other => info!("ExpandCast RX unhandled cmd={other:?}: {text}"),
                }
            }
            maybe_out = out_rx.recv() => {
                if let Some((_cmd, json_str, encrypt)) = maybe_out {
                    let wire = if encrypt {
                        cast::encrypt_signaling_payload(&auth.odmf_key, json_str.as_bytes())?
                    } else {
                        json_str.as_bytes().to_vec()
                    };
                    write_frame(&mut wr, &wire).await?;
                }
            }
        }
    }

    // graceful bye
    let bye = json!({"cmd": "bye"}).to_string();
    if let Ok(wire) = cast::encrypt_signaling_payload(&auth.odmf_key, bye.as_bytes()) {
        let _ = write_frame(&mut wr, &wire).await;
    }
    let _ = media_stop_tx.send(true);
    media_stop_flag.store(true, Ordering::Release);
    let _ = tokio::time::timeout(Duration::from_secs(2), &mut media_task).await;
    source.close().await;
    reader_task.abort();
    let _ = media_task;
    info!("ExpandCast connection {peer} closed");
    Ok(())
}

struct SourceMedia {
    pc: Arc<RTCPeerConnection>,
    track: Arc<TrackLocalStaticRTP>,
    audio_track: Arc<TrackLocalStaticRTP>,
    _dc: Option<Arc<RTCDataChannel>>,
}

impl SourceMedia {
    async fn start(
        out_tx: mpsc::UnboundedSender<(String, String, bool)>,
        touch_tx: mpsc::Sender<TouchEvent>,
        _stop_flag: Arc<AtomicBool>,
        _stop_rx: watch::Receiver<bool>,
    ) -> Result<Self> {
        let _ = rustls::crypto::ring::default_provider().install_default();
        let mut m = MediaEngine::default();
        let codec = |pt: u8| RTCRtpCodecParameters {
            capability: RTCRtpCodecCapability {
                mime_type: MIME_TYPE_H264.to_owned(),
                clock_rate: 90000,
                channels: 0,
                sdp_fmtp_line:
                    "level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42e01f".to_owned(),
                rtcp_feedback: vec![
                    RTCPFeedback { typ: "nack".into(), parameter: "".into() },
                    RTCPFeedback { typ: "nack".into(), parameter: "pli".into() },
                    RTCPFeedback { typ: "ccm".into(), parameter: "fir".into() },
                ],
            },
            payload_type: pt,
            ..Default::default()
        };
        // Register PT 100 first (expected by Oplus ExpandCast phone decoder).
        m.register_codec(codec(100), RTPCodecType::Video)?;
        // Opus PT 111 matches the phone's WebRTC audio receiver (same as phone->PC cast).
        m.register_codec(
            RTCRtpCodecParameters {
                capability: RTCRtpCodecCapability {
                    mime_type: MIME_TYPE_OPUS.to_owned(),
                    clock_rate: 48000,
                    channels: 2,
                    sdp_fmtp_line: "minptime=10;sr=48000;stereo=1;useinbandfec=0".to_owned(),
                    rtcp_feedback: vec![],
                },
                payload_type: 111,
                ..Default::default()
            },
            RTPCodecType::Audio,
        )?;
        let mut registry = Registry::new();
        registry = register_default_interceptors(registry, &mut m)?;
        let api = APIBuilder::new().with_media_engine(m).with_interceptor_registry(registry).build();
        let pc = Arc::new(api.new_peer_connection(RTCConfiguration::default()).await?);

        let cap = RTCRtpCodecCapability {
            mime_type: MIME_TYPE_H264.to_owned(),
            clock_rate: 90000,
            channels: 0,
            sdp_fmtp_line:
                "level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42e01f".to_owned(),
            rtcp_feedback: vec![
                RTCPFeedback { typ: "nack".into(), parameter: "".into() },
                RTCPFeedback { typ: "nack".into(), parameter: "pli".into() },
                RTCPFeedback { typ: "ccm".into(), parameter: "fir".into() },
            ],
        };
        let track = Arc::new(TrackLocalStaticRTP::new(cap, "video".to_string(), "odmf".to_string()));
        pc.add_track(track.clone()).await?;
        let audio_cap = RTCRtpCodecCapability {
            mime_type: MIME_TYPE_OPUS.to_owned(),
            clock_rate: 48000,
            channels: 2,
            sdp_fmtp_line: "minptime=10;sr=48000;stereo=1;useinbandfec=0".to_owned(),
            rtcp_feedback: vec![],
        };
        let audio_track = Arc::new(TrackLocalStaticRTP::new(
            audio_cap,
            "audio".to_string(),
            "odmf".to_string(),
        ));
        pc.add_track(audio_track.clone()).await?;

        let dc = pc.create_data_channel("OdmfDataChannel", None).await?;
        dc.on_open(Box::new(|| {
            info!("  *** ExpandCast OdmfDataChannel OPEN ***");
            Box::pin(async {})
        }));
        let attach_dc_handler = |ch: &Arc<RTCDataChannel>, tag: &'static str, tx: mpsc::Sender<TouchEvent>| {
            ch.on_message(Box::new(move |msg| {
                let touch_tx = tx.clone();
                Box::pin(async move {
                    if let Some(ev) = parse_touch_frame(&msg.data) {
                        info!("  <- ExpandCast [{tag}] touch {:?} ({},{})", ev.action, ev.x, ev.y);
                        let _ = touch_tx.send(ev).await;
                    } else {
                        let hex_head = hex::encode(&msg.data[..msg.data.len().min(64)]);
                        let preview: String = String::from_utf8_lossy(&msg.data).chars().take(160).collect();
                        info!(
                            "  ExpandCast [{tag}] DataChannel non-touch ({}B, str={}): hex={hex_head} txt={preview}",
                            msg.data.len(),
                            msg.is_string
                        );
                    }
                })
            }));
        };
        attach_dc_handler(&dc, "local", touch_tx.clone());

        let touch_tx_remote = touch_tx.clone();
        pc.on_data_channel(Box::new(move |rdc: Arc<RTCDataChannel>| {
            let label = rdc.label().to_string();
            info!("  *** ExpandCast REMOTE DataChannel received: label={label:?} ***");
            let label_open = label.clone();
            rdc.on_open(Box::new(move || {
                info!("  *** ExpandCast REMOTE DataChannel OPEN: label={label_open:?} ***");
                Box::pin(async {})
            }));
            attach_dc_handler(&rdc, "remote", touch_tx_remote.clone());
            Box::pin(async {})
        }));

        let pc_state = Arc::downgrade(&pc);
        pc.on_peer_connection_state_change(Box::new(move |s: RTCPeerConnectionState| {
            info!("  ExpandCast WebRTC state -> {s}");
            if s == RTCPeerConnectionState::Connected {
                let pc_weak = pc_state.clone();
                tokio::spawn(async move {
                    tokio::time::sleep(Duration::from_secs(2)).await;
                    if let Some(pc_s) = pc_weak.upgrade() {
                        let report = pc_s.get_stats().await;
                        for (id, stat) in &report.reports {
                            let dbg = format!("{stat:?}");
                            if dbg.contains("bytes_received")
                                || dbg.contains("bytes_sent")
                                || dbg.contains("DataChannel")
                            {
                                info!(
                                    "  ExpandCast STAT [{id}]: {}",
                                    &dbg[..dbg.len().min(300)]
                                );
                            }
                        }
                    }
                });
            }
            Box::pin(async {})
        }));

        // RTCP PLI from phone: ask GStreamer for fast keyframes already configured (1s GOP).
        let pc_rtcp = Arc::downgrade(&pc);
        pc.on_track(Box::new(move |_track, _receiver, _transceiver| {
            let _ = &pc_rtcp;
            Box::pin(async {})
        }));

        let tx_ice = out_tx.clone();
        pc.on_ice_candidate(Box::new(move |cand| {
            let tx = tx_ice.clone();
            Box::pin(async move {
                if let Some(c) = cand {
                    if let Ok(init) = c.to_json() {
                        let inner = json!({
                            "type": "candidate",
                            "id": init.sdp_mid.unwrap_or_else(|| "0".to_string()),
                            "label": init.sdp_mline_index.unwrap_or(0),
                            "candidate": init.candidate,
                        })
                        .to_string();
                        let outer = json!({"cmd": "send", "msg": inner}).to_string();
                        let _ = tx.send(("send".to_string(), outer, true));
                    }
                }
            })
        }));

        let offer = pc.create_offer(None).await?;
        info!("  ExpandCast local offer SDP:\n{}", offer.sdp);
        // Queue the offer before local description setup so trickle ICE candidates follow it.
        let offer_inner = json!({"type": "offer", "sdp": offer.sdp}).to_string();
        let offer_outer = json!({"cmd": "send", "msg": offer_inner}).to_string();
        let _ = out_tx.send(("send".to_string(), offer_outer, true));
        pc.set_local_description(offer).await?;

        Ok(Self {
            pc,
            track,
            audio_track,
            _dc: Some(dc),
        })
    }

    async fn handle_signaling_msg(&self, msg_val: &Value) -> Result<()> {
        let parsed: Value = match msg_val {
            Value::String(s) => serde_json::from_str(s)?,
            obj @ Value::Object(_) => obj.clone(),
            _ => return Err(anyhow!("unexpected signaling msg {msg_val}")),
        };
        match parsed.get("type").and_then(|x| x.as_str()).unwrap_or("") {
            "answer" => {
                let sdp = parsed
                    .get("sdp")
                    .and_then(|x| x.as_str())
                    .ok_or_else(|| anyhow!("missing answer sdp"))?;
                let summary: Vec<&str> = sdp
                    .lines()
                    .map(|l| l.trim_end_matches('\r'))
                    .filter(|l| {
                        l.starts_with("m=")
                            || l.starts_with("a=mid:")
                            || l.starts_with("a=rtpmap:")
                            || l.starts_with("a=fmtp:")
                            || matches!(
                                *l,
                                "a=sendrecv" | "a=sendonly" | "a=recvonly" | "a=inactive"
                            )
                    })
                    .collect();
                info!(
                    "  <- ExpandCast phone SDP Answer ({}B):\n{}",
                    sdp.len(),
                    summary.join("\n")
                );
                self.pc
                    .set_remote_description(RTCSessionDescription::answer(sdp.to_string())?)
                    .await?;
                info!("  ExpandCast remote answer applied");
            }
            "candidate" => {
                let cand = parsed.get("candidate").and_then(|x| x.as_str()).unwrap_or("").to_string();
                let sdp_mid = parsed.get("id").and_then(|x| x.as_str()).map(String::from);
                let sdp_mline_index = parsed.get("label").and_then(|x| x.as_u64()).map(|n| n as u16);
                if !cand.is_empty() {
                    self.pc
                        .add_ice_candidate(RTCIceCandidateInit {
                            candidate: cand,
                            sdp_mid,
                            sdp_mline_index,
                            username_fragment: None,
                        })
                        .await?;
                }
            }
            other => info!("  ExpandCast signaling ignoring type={other:?}"),
        }
        Ok(())
    }

    async fn close(&self) {
        let _ = self.pc.close().await;
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum TouchAction { Down, Move, Up }

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct TouchEvent { action: TouchAction, x: u32, y: u32 }

fn parse_touch_frame(frame: &[u8]) -> Option<TouchEvent> {
    let frame = if frame.len() == 38 { &frame[8..] } else { frame };
    if frame.len() != 30
        || frame[..10] != [0x81, 0x03, 0x01, 0x1f, 0x00, 0x18, 0x10, 0, 0, 0]
        || frame[11] != 1
        || frame[12..16] != [0, 0, 0, 0]
        || frame[28..30] != [1, 0]
    {
        return None;
    }
    let action = match frame[10] {
        0 => TouchAction::Down,
        1 => TouchAction::Up,
        2 => TouchAction::Move,
        _ => return None,
    };
    Some(TouchEvent {
        action,
        x: u32::from_be_bytes(frame[20..24].try_into().ok()?),
        y: u32::from_be_bytes(frame[24..28].try_into().ok()?),
    })
}

pub(crate) struct PortalSession {
    conn: zbus::Connection,
    session_path: String,
    session_obj: OwnedObjectPath,
    node: u32,
    fd: OwnedFd,
    logical_w: u32,
    logical_h: u32,
    devices: u32,
    restore_token: Option<String>,
    streams: Vec<(u32, u32, u32)>,
}

const PORTAL_DEST: &str = "org.freedesktop.portal.Desktop";
const PORTAL_PATH: &str = "/org/freedesktop/portal/desktop";

fn unwrap_value<'a, 'b>(v: &'a ZValue<'b>) -> &'a ZValue<'b> {
    match v {
        ZValue::Value(inner) => unwrap_value(inner),
        other => other,
    }
}

fn value_u32(v: &ZValue<'_>) -> Option<u32> {
    match unwrap_value(v) {
        ZValue::U32(n) => Some(*n),
        ZValue::I32(n) => u32::try_from(*n).ok(),
        _ => v.downcast_ref::<u32>().ok(),
    }
}

fn value_string(v: &ZValue<'_>) -> Option<String> {
    match unwrap_value(v) {
        ZValue::Str(s) => Some(s.to_string()),
        ZValue::ObjectPath(p) => Some(p.to_string()),
        ZValue::Signature(s) => Some(s.to_string()),
        _ => v.downcast_ref::<&str>().ok().map(|s| s.to_string()),
    }
}

fn dict_lookup<'a>(v: &'a ZValue<'a>, key: &str) -> Option<&'a ZValue<'a>> {
    match unwrap_value(v) {
        ZValue::Dict(d) => {
            for (k, val) in d.iter() {
                if value_string(k).as_deref() == Some(key) {
                    return Some(val);
                }
            }
            None
        }
        _ => None,
    }
}

fn parse_streams(v: &ZValue<'_>) -> Vec<(u32, u32, u32)> {
    let mut out = Vec::new();
    let arr = match unwrap_value(v) {
        ZValue::Array(a) => a,
        _ => return out,
    };
    for item in arr.inner() {
        let st = match unwrap_value(item) {
            ZValue::Structure(s) => s,
            _ => continue,
        };
        let fields = st.fields();
        if fields.len() < 2 {
            continue;
        }
        let node = match value_u32(&fields[0]) {
            Some(n) => n,
            None => continue,
        };
        let mut size = (0u32, 0u32);
        if let Some(sz) = dict_lookup(&fields[1], "size") {
            if let ZValue::Structure(s) = unwrap_value(sz) {
                let sf = s.fields();
                if sf.len() >= 2 {
                    let w = value_u32(&sf[0]).unwrap_or(0);
                    let h = value_u32(&sf[1]).unwrap_or(0);
                    size = (w, h);
                }
            }
        }
        if node > 0 && size.0 > 0 && size.1 > 0 {
            out.push((node, size.0, size.1));
        }
    }
    out
}

fn portal_token(prefix: &str) -> String {
    format!("oplus_{prefix}_{:08x}", rand::random::<u32>())
}

fn request_path(conn: &zbus::Connection, token: &str) -> String {
    let sender = conn
        .unique_name()
        .map(|n| n.as_str().trim_start_matches(':').replace('.', "_"))
        .unwrap_or_else(|| "0".to_string());
    format!("/org/freedesktop/portal/desktop/request/{sender}/{token}")
}

async fn portal_call<B>(
    conn: &zbus::Connection,
    iface: &str,
    method: &str,
    token: &str,
    body: B,
) -> Result<HashMap<String, OwnedValue>>
where
    B: serde::Serialize + zbus::zvariant::DynamicType,
{
    let req_path = request_path(conn, token);
    let proxy = zbus::Proxy::new(conn, PORTAL_DEST, req_path.as_str(), "org.freedesktop.portal.Request")
        .await
        .context("portal Request proxy")?;
    let mut signals = proxy
        .receive_signal("Response")
        .await
        .context("subscribe portal Response")?;
    let _ = conn
        .call_method(Some(PORTAL_DEST), PORTAL_PATH, Some(iface), method, &body)
        .await
        .with_context(|| format!("portal call {method}"))?;
    let msg = signals
        .next()
        .await
        .ok_or_else(|| anyhow!("portal {method} Response stream ended"))?;
    let (code, results): (u32, HashMap<String, OwnedValue>) = msg
        .body()
        .deserialize()
        .with_context(|| format!("decode portal {method} Response"))?;
    if code != 0 {
        return Err(anyhow!("portal {method} returned response code {code}"));
    }
    Ok(results)
}

pub(crate) async fn acquire_portal(mode: u8) -> Result<PortalSession> {
    acquire_portal_with_persistence(mode, false, None).await
}

pub(crate) async fn acquire_remote_portal(restore_token: Option<&str>) -> Result<PortalSession> {
    acquire_portal_with_persistence(2, true, restore_token).await
}

async fn acquire_portal_with_persistence(
    mode: u8, persist: bool, restore_token: Option<&str>,
) -> Result<PortalSession> {
    let before_outputs = if mode == 1 {
        query_kscreen_outputs().await
    } else {
        Vec::new()
    };
    let conn = zbus::Connection::session().await.context("session D-Bus")?;

    // CreateSession on RemoteDesktop (shared session for input + screencast).
    let token = portal_token("create");
    let session_token = portal_token("sess");
    let mut opts: HashMap<&str, ZValue> = HashMap::new();
    opts.insert("handle_token", ZValue::from(token.as_str()));
    opts.insert("session_handle_token", ZValue::from(session_token.as_str()));
    let results = portal_call(
        &conn,
        "org.freedesktop.portal.RemoteDesktop",
        "CreateSession",
        &token,
        (opts,),
    )
    .await?;
    let session_handle = results
        .get("session_handle")
        .and_then(|v| value_string(&ZValue::from(v.try_clone().ok()?)))
        .ok_or_else(|| anyhow!("portal CreateSession: missing session_handle"))?;
    let session_obj = OwnedObjectPath::try_from(session_handle.clone())?;

    // SelectDevices: KEYBOARD (1) | POINTER (2) = 3.
    let token = portal_token("dev");
    let mut opts: HashMap<&str, ZValue> = HashMap::new();
    opts.insert("handle_token", ZValue::from(token.as_str()));
    opts.insert("types", ZValue::from(3u32));
    if persist {
        opts.insert("persist_mode", ZValue::from(2u32));
        if let Some(restore_token) = restore_token {
            opts.insert("restore_token", ZValue::from(restore_token));
        }
    }
    portal_call(
        &conn,
        "org.freedesktop.portal.RemoteDesktop",
        "SelectDevices",
        &token,
        (&session_obj, opts),
    )
    .await
    .context("portal SelectDevices")?;

    // SelectSources: monitor (1) or virtual (4), embedded cursor (2), single source.
    let token = portal_token("src");
    let mut opts: HashMap<&str, ZValue> = HashMap::new();
    opts.insert("handle_token", ZValue::from(token.as_str()));
    opts.insert("types", ZValue::from(if mode == 1 { 4u32 } else { 1u32 }));
    opts.insert("multiple", ZValue::from(persist));
    opts.insert("cursor_mode", ZValue::from(2u32));
    portal_call(
        &conn,
        "org.freedesktop.portal.ScreenCast",
        "SelectSources",
        &token,
        (&session_obj, opts),
    )
    .await
    .context("portal SelectSources")?;

    // Start: returns granted devices + streams.
    let token = portal_token("start");
    let mut opts: HashMap<&str, ZValue> = HashMap::new();
    opts.insert("handle_token", ZValue::from(token.as_str()));
    let results = portal_call(
        &conn,
        "org.freedesktop.portal.RemoteDesktop",
        "Start",
        &token,
        (&session_obj, "", opts),
    )
    .await
    .context("portal Start")?;
    let devices = results
        .get("devices")
        .and_then(|v| value_u32(&ZValue::from(v.try_clone().ok()?)))
        .unwrap_or(0);
    let restore_token = results
        .get("restore_token")
        .and_then(|v| value_string(&ZValue::from(v.try_clone().ok()?)));
    if devices & 2 == 0 {
        return Err(anyhow!("portal did not grant pointer control (devices={devices})"));
    }
    let streams_owned = results
        .get("streams")
        .ok_or_else(|| anyhow!("portal Start: missing streams"))?
        .try_clone()?;
    let streams_val = ZValue::try_from(streams_owned).unwrap_or(ZValue::U8(0));
    let streams = parse_streams(&streams_val);
    let (node, lw, lh) = streams
        .first()
        .copied()
        .ok_or_else(|| anyhow!("portal returned no valid screencast stream: {streams:?}"))?;

    // OpenPipeWireRemote returns a 'h' fd.
    let empty: HashMap<&str, ZValue> = HashMap::new();
    let reply = conn
        .call_method(
            Some(PORTAL_DEST),
            PORTAL_PATH,
            Some("org.freedesktop.portal.ScreenCast"),
            "OpenPipeWireRemote",
            &(&session_obj, empty),
        )
        .await
        .context("portal OpenPipeWireRemote")?;
    let zfd: ZOwnedFd = reply.body().deserialize().context("decode PipeWire fd")?;
    let fd: OwnedFd = zfd.into();
    info!(
        "ExpandCast portal stream: node={node} size={lw}x{lh} devices={devices} mode={mode}"
    );
    if mode == 1 {
        position_new_virtual_output(&before_outputs).await;
    }
    Ok(PortalSession {
        conn,
        session_path: session_handle,
        session_obj,
        node,
        fd,
        logical_w: lw,
        logical_h: lh,
        devices,
        restore_token,
        streams,
    })
}

impl PortalSession {
    pub(crate) async fn desktop_call<B>(&self, destination: &str, path: &str, interface: &str,
                                        method: &str, body: &B) -> Result<()>
    where B: serde::Serialize + zbus::zvariant::DynamicType,
    {
        self.conn.call_method(Some(destination), path, Some(interface), method, body).await?;
        Ok(())
    }

    pub(crate) fn take_restore_token(&mut self) -> Option<String> {
        self.restore_token.take()
    }

    pub(crate) fn remote_geometry(&self) -> (u32, u32, u32, u32) {
        (self.node, self.logical_w, self.logical_h, self.devices)
    }

    pub(crate) fn remote_streams(&self) -> &[(u32, u32, u32)] {
        &self.streams
    }

    pub(crate) fn select_remote_stream(&mut self, index: usize) -> Result<()> {
        let &(node, width, height) = self.streams.get(index).context("screen was not shared")?;
        (self.node, self.logical_w, self.logical_h) = (node, width, height);
        Ok(())
    }

    pub(crate) fn duplicate_pipewire_fd(&self) -> std::io::Result<OwnedFd> {
        self.fd.try_clone()
    }

    pub(crate) async fn open_pipewire_remote(&self) -> Result<OwnedFd> {
        let opts: HashMap<&str, ZValue> = HashMap::new();
        let result = self.conn.call_method(
            Some(PORTAL_DEST), PORTAL_PATH, Some("org.freedesktop.portal.ScreenCast"),
            "OpenPipeWireRemote", &(&self.session_obj, opts),
        ).await?;
        Ok(result.body().deserialize::<ZOwnedFd>()?.into())
    }

    pub(crate) async fn close_remote(&self) {
        let _ = self.conn.call_method(
            Some(PORTAL_DEST), self.session_path.as_str(),
            Some("org.freedesktop.portal.Session"), "Close", &(),
        ).await;
    }

    pub(crate) async fn notify_pointer_motion(&self, dx: f64, dy: f64) -> Result<()> {
        let opts: HashMap<&str, ZValue> = HashMap::new();
        self.conn.call_method(
            Some(PORTAL_DEST), PORTAL_PATH,
            Some("org.freedesktop.portal.RemoteDesktop"), "NotifyPointerMotion",
            &(&self.session_obj, opts, dx, dy),
        ).await.context("NotifyPointerMotion")?;
        Ok(())
    }

    pub(crate) async fn notify_pointer_motion_absolute(&self, x: f64, y: f64) -> Result<()> {
        let opts: HashMap<&str, ZValue> = HashMap::new();
        self.conn
            .call_method(
                Some(PORTAL_DEST),
                PORTAL_PATH,
                Some("org.freedesktop.portal.RemoteDesktop"),
                "NotifyPointerMotionAbsolute",
                &(&self.session_obj, opts, self.node, x, y),
            )
            .await
            .context("NotifyPointerMotionAbsolute")?;
        Ok(())
    }

    pub(crate) async fn notify_pointer_button(&self, button: i32, pressed: bool) -> Result<()> {
        let opts: HashMap<&str, ZValue> = HashMap::new();
        let state: u32 = if pressed { 1 } else { 0 };
        self.conn
            .call_method(
                Some(PORTAL_DEST),
                PORTAL_PATH,
                Some("org.freedesktop.portal.RemoteDesktop"),
                "NotifyPointerButton",
                &(&self.session_obj, opts, button, state),
            )
            .await
            .context("NotifyPointerButton")?;
        Ok(())
    }

    #[allow(dead_code)]
    pub(crate) async fn notify_pointer_axis_discrete(&self, axis: u32, steps: i32) -> Result<()> {
        let opts: HashMap<&str, ZValue> = HashMap::new();
        self.conn
            .call_method(
                Some(PORTAL_DEST),
                PORTAL_PATH,
                Some("org.freedesktop.portal.RemoteDesktop"),
                "NotifyPointerAxisDiscrete",
                &(&self.session_obj, opts, axis, steps),
            )
            .await
            .context("NotifyPointerAxisDiscrete")?;
        Ok(())
    }

    #[allow(dead_code)]
    pub(crate) async fn notify_keyboard_keycode(&self, keycode: i32, pressed: bool) -> Result<()> {
        let opts: HashMap<&str, ZValue> = HashMap::new();
        let state: u32 = if pressed { 1 } else { 0 };
        self.conn
            .call_method(
                Some(PORTAL_DEST),
                PORTAL_PATH,
                Some("org.freedesktop.portal.RemoteDesktop"),
                "NotifyKeyboardKeycode",
                &(&self.session_obj, opts, keycode, state),
            )
            .await
            .context("NotifyKeyboardKeycode")?;
        Ok(())
    }

    #[allow(dead_code)]
    pub(crate) async fn notify_keyboard_keysym(&self, keysym: i32, pressed: bool) -> Result<()> {
        let opts: HashMap<&str, ZValue> = HashMap::new();
        let state: u32 = if pressed { 1 } else { 0 };
        self.conn
            .call_method(
                Some(PORTAL_DEST),
                PORTAL_PATH,
                Some("org.freedesktop.portal.RemoteDesktop"),
                "NotifyKeyboardKeysym",
                &(&self.session_obj, opts, keysym, state),
            )
            .await
            .context("NotifyKeyboardKeysym")?;
        Ok(())
    }
}

struct Geometry {
    out_w: u32,
    out_h: u32,
    render_w: u32,
    render_h: u32,
}

fn compute_geometry(logical_w: u32, logical_h: u32, _phone: Option<(u32, u32)>) -> Geometry {
    // Preserve the desktop's native aspect ratio without pillarbox padding:
    // ColorOS ExpandCast scales the incoming video stream to fit the display surface,
    // so embedding black bars inside an ultrawide phone canvas causes double-scaling
    // and horizontal squishing on the phone.
    let src_w = logical_w.max(2);
    let src_h = logical_h.max(2);
    let max_dim = 1600.0f64;
    let scale = (max_dim / src_w.max(src_h) as f64).min(1.0);
    let out_w = ((src_w as f64 * scale) as u32 & !1).max(2);
    let out_h = ((src_h as f64 * scale) as u32 & !1).max(2);
    Geometry {
        out_w,
        out_h,
        render_w: out_w,
        render_h: out_h,
    }
}

fn spawn_pipeline(
    fd: OwnedFd,
    node: u32,
    geom: Geometry,
    fps: u32,
    bitrate_kbps: u32,
    pkt_tx: mpsc::UnboundedSender<Packet>,
    stop: Arc<AtomicBool>,
) -> Result<std::thread::JoinHandle<()>> {
    let raw_fd = fd.as_raw_fd();
    let handle = std::thread::Builder::new()
        .name("oplus-expand-encoder".into())
        .spawn(move || {
            let _fd_guard = fd;
            let _ = gst::init();
            let pad_x = (geom.out_w.saturating_sub(geom.render_w)) / 2;
            let pad_y = (geom.out_h.saturating_sub(geom.render_h)) / 2;
            let mut desc = format!(
                "pipewiresrc fd={raw_fd} path={node} do-timestamp=true keepalive-time=0 ! \
                 queue leaky=downstream max-size-buffers=2 max-size-bytes=0 max-size-time=0 ! \
                 videoconvert ! videoscale ! videorate ! \
                 video/x-raw,format=I420,width={},height={},framerate={fps}/1",
                geom.render_w, geom.render_h
            );
            if pad_x > 0 || pad_y > 0 {
                desc.push_str(&format!(
                    " ! videobox left=-{pad_x} right=-{pad_x} top=-{pad_y} bottom=-{pad_y} fill=black autocrop=false \
                     ! videoconvert ! video/x-raw,format=I420,width={},height={},framerate={fps}/1",
                    geom.out_w, geom.out_h
                ));
            }
            desc.push_str(&format!(
                " ! x264enc tune=zerolatency speed-preset=ultrafast bitrate={bitrate_kbps} key-int-max={fps} \
                 ! h264parse config-interval=1 ! rtph264pay pt=100 config-interval=1 mtu=1200 \
                 ! appsink name=sink sync=false max-buffers=16 drop=true"
            ));
            info!(
                "ExpandCast pipeline: out={}x{} render={}x{} pad={pad_x},{pad_y} fps={fps} bitrate={bitrate_kbps}kbps",
                geom.out_w, geom.out_h, geom.render_w, geom.render_h
            );
            let pipeline = match gst::parse::launch(&desc) {
                Ok(p) => match p.downcast::<gst::Pipeline>() {
                    Ok(p) => p,
                    Err(_) => { warn!("ExpandCast gst pipeline is not a Pipeline"); return; }
                },
                Err(e) => { warn!("ExpandCast gst parse failed: {e}"); return; }
            };
            let sink = match pipeline.by_name("sink").and_then(|e| e.downcast::<gst_app::AppSink>().ok()) {
                Some(s) => s,
                None => { warn!("ExpandCast appsink missing"); let _ = pipeline.set_state(gst::State::Null); return; }
            };
            let tx = pkt_tx.clone();
            sink.set_callbacks(
                gst_app::AppSinkCallbacks::builder()
                    .new_sample(move |sink| {
                        let sample = sink.pull_sample().map_err(|_| gst::FlowError::Eos)?;
                        let buffer = sample.buffer_owned().ok_or(gst::FlowError::Error)?;
                        let map = buffer.into_mapped_buffer_readable().map_err(|_| gst::FlowError::Error)?;
                        let mut bm = BytesMut::from(map.as_slice());
                        if let Ok(pkt) = Packet::unmarshal(&mut bm) {
                            let _ = tx.send(pkt);
                        }
                        Ok(gst::FlowSuccess::Ok)
                    })
                    .build(),
            );
            if let Err(e) = pipeline.set_state(gst::State::Playing) {
                warn!("ExpandCast pipeline play failed: {e}");
                let _ = pipeline.set_state(gst::State::Null);
                return;
            }
            let bus = pipeline.bus();
            while !stop.load(Ordering::Acquire) {
                if let Some(ref bus) = bus {
                    if let Some(msg) = bus.timed_pop_filtered(Some(gst::ClockTime::from_mseconds(150)), &[]) {
                        match msg.view() {
                            gst::MessageView::Error(err) => {
                                warn!("ExpandCast gst error: {} ({:?})", err.error(), err.debug());
                                break;
                            }
                            gst::MessageView::Eos(_) => break,
                            _ => {}
                        }
                    }
                } else {
                    std::thread::sleep(Duration::from_millis(150));
                }
            }
            let _ = pipeline.set_state(gst::State::Null);
            info!("ExpandCast encoder pipeline stopped");
        })
        .context("spawn ExpandCast encoder thread")?;
    Ok(handle)
}

fn spawn_audio_pipeline(
    pkt_tx: mpsc::UnboundedSender<Packet>,
    stop: Arc<AtomicBool>,
) -> Result<std::thread::JoinHandle<()>> {
    let handle = std::thread::Builder::new()
        .name("oplus-expand-audio".into())
        .spawn(move || {
            let _ = gst::init();
            // Capture the current default output sink's monitor so the phone hears PC audio.
            let desc = "pulsesrc device=@DEFAULT_MONITOR@ ! \
                 audioconvert ! audioresample ! \
                 audio/x-raw,format=S16LE,rate=48000,channels=2 ! \
                 opusenc bitrate=128000 frame-size=20 complexity=5 ! \
                 rtpopuspay pt=111 mtu=1200 ! \
                 appsink name=sink sync=false max-buffers=32 drop=true";
            let pipeline = match gst::parse::launch(desc) {
                Ok(p) => match p.downcast::<gst::Pipeline>() {
                    Ok(p) => p,
                    Err(_) => { warn!("ExpandCast audio gst pipeline is not a Pipeline"); return; }
                },
                Err(e) => { warn!("ExpandCast audio gst parse failed: {e}"); return; }
            };
            let sink = match pipeline.by_name("sink").and_then(|e| e.downcast::<gst_app::AppSink>().ok()) {
                Some(s) => s,
                None => { warn!("ExpandCast audio appsink missing"); let _ = pipeline.set_state(gst::State::Null); return; }
            };
            let tx = pkt_tx.clone();
            sink.set_callbacks(
                gst_app::AppSinkCallbacks::builder()
                    .new_sample(move |sink| {
                        let sample = sink.pull_sample().map_err(|_| gst::FlowError::Eos)?;
                        let buffer = sample.buffer_owned().ok_or(gst::FlowError::Error)?;
                        let map = buffer.into_mapped_buffer_readable().map_err(|_| gst::FlowError::Error)?;
                        let mut bm = BytesMut::from(map.as_slice());
                        if let Ok(pkt) = Packet::unmarshal(&mut bm) {
                            let _ = tx.send(pkt);
                        }
                        Ok(gst::FlowSuccess::Ok)
                    })
                    .build(),
            );
            if let Err(e) = pipeline.set_state(gst::State::Playing) {
                warn!("ExpandCast audio pipeline play failed: {e}");
                let _ = pipeline.set_state(gst::State::Null);
                return;
            }
            info!("ExpandCast audio pipeline started (Opus PT 111, default monitor)");
            let bus = pipeline.bus();
            while !stop.load(Ordering::Acquire) {
                if let Some(ref bus) = bus {
                    if let Some(msg) = bus.timed_pop_filtered(Some(gst::ClockTime::from_mseconds(150)), &[]) {
                        match msg.view() {
                            gst::MessageView::Error(err) => {
                                warn!("ExpandCast audio gst error: {} ({:?})", err.error(), err.debug());
                                break;
                            }
                            gst::MessageView::Eos(_) => break,
                            _ => {}
                        }
                    }
                } else {
                    std::thread::sleep(Duration::from_millis(150));
                }
            }
            let _ = pipeline.set_state(gst::State::Null);
            info!("ExpandCast audio pipeline stopped");
        })
        .context("spawn ExpandCast audio thread")?;
    Ok(handle)
}

fn map_touch(
    x: u32,
    y: u32,
    phone: (u32, u32),
    geom: &Geometry,
    logical: (u32, u32),
) -> Option<(f64, f64)> {
    let (pw, ph) = phone;
    if pw == 0 || ph == 0 || geom.out_w == 0 || geom.out_h == 0 {
        return None;
    }
    let px = x as f64 * geom.out_w as f64 / pw as f64;
    let py = y as f64 * geom.out_h as f64 / ph as f64;
    let left = (geom.out_w - geom.render_w) as f64 / 2.0;
    let top = (geom.out_h - geom.render_h) as f64 / 2.0;
    if px < left || px >= left + geom.render_w as f64 || py < top || py >= top + geom.render_h as f64 {
        return None;
    }
    Some((
        (px - left) * logical.0 as f64 / geom.render_w as f64,
        (py - top) * logical.1 as f64 / geom.render_h as f64,
    ))
}

async fn run_media(
    track: Arc<TrackLocalStaticRTP>,
    audio_track: Arc<TrackLocalStaticRTP>,
    mut touch_rx: mpsc::Receiver<TouchEvent>,
    mut peer_size_rx: watch::Receiver<Option<(u32, u32)>>,
    _config: ExpandConfig,
    stop_flag: Arc<AtomicBool>,
    mut stop_rx: watch::Receiver<bool>,
) {
    let portal = match acquire_portal(_config.mode).await {
        Ok(p) => p,
        Err(e) => {
            warn!("ExpandCast portal capture failed: {e}");
            stop_flag.store(true, Ordering::Release);
            return;
        }
    };
    let phone = *peer_size_rx.borrow();
    let geom = compute_geometry(portal.logical_w, portal.logical_h, phone);
    let logical = (portal.logical_w, portal.logical_h);
    let fd2 = match portal.fd.try_clone() {
        Ok(fd) => fd,
        Err(e) => {
            warn!("ExpandCast duplicate PipeWire fd failed: {e}");
            return;
        }
    };
    let (pkt_tx, mut pkt_rx) = mpsc::unbounded_channel::<Packet>();
    let node = portal.node;
    let bitrate = 4000u32;
    let fps = 20u32;
    let geom_for_touch = Geometry { out_w: geom.out_w, out_h: geom.out_h, render_w: geom.render_w, render_h: geom.render_h };
    let _pipeline = match spawn_pipeline(fd2, node, geom, fps, bitrate, pkt_tx, Arc::clone(&stop_flag)) {
        Ok(h) => h,
        Err(e) => {
            warn!("ExpandCast encoder spawn failed: {e}");
            return;
        }
    };

    let track_task = {
        let track = track.clone();
        let stop_flag = Arc::clone(&stop_flag);
        tokio::spawn(async move {
            while let Some(pkt) = pkt_rx.recv().await {
                if stop_flag.load(Ordering::Acquire) {
                    break;
                }
                // Write only once the remote answer has bound a sender for this track.
                let _ = track.write_rtp(&pkt).await;
            }
        })
    };
    let (audio_pkt_tx, mut audio_pkt_rx) = mpsc::unbounded_channel::<Packet>();
    let _audio_pipeline = match spawn_audio_pipeline(audio_pkt_tx, Arc::clone(&stop_flag)) {
        Ok(h) => Some(h),
        Err(e) => {
            warn!("ExpandCast audio encoder spawn failed: {e}");
            None
        }
    };
    let audio_track_task = {
        let audio_track = audio_track.clone();
        let stop_flag = Arc::clone(&stop_flag);
        tokio::spawn(async move {
            let mut sent = 0u64;
            while let Some(pkt) = audio_pkt_rx.recv().await {
                if stop_flag.load(Ordering::Acquire) {
                    break;
                }
                sent += 1;
                if sent == 1 || sent % 500 == 0 {
                    info!("  ExpandCast audio TX: pkts={sent}, payload={}B", pkt.payload.len());
                }
                let _ = audio_track.write_rtp(&pkt).await;
            }
        })
    };

    let mut pressed = false;
    let mut stop = stop_rx.clone();
    loop {
        tokio::select! {
            _ = stop.changed() => {
                if *stop.borrow() { break; }
            }
            ev = touch_rx.recv() => {
                let Some(ev) = ev else { break; };
                let phone = *peer_size_rx.borrow();
                let phone = match phone {
                    Some((w, h)) if w > 0 && h > 0 => (w, h),
                    _ => (geom_for_touch.out_w, geom_for_touch.out_h),
                };
                let Some((lx, ly)) = map_touch(ev.x, ev.y, phone, &geom_for_touch, logical) else { continue; };
                let mapped = portal.notify_pointer_motion_absolute(lx, ly).await;
                let button = match ev.action {
                    TouchAction::Down if !pressed => {
                        pressed = true;
                        Some((0x110, true))
                    }
                    TouchAction::Up if pressed => {
                        pressed = false;
                        Some((0x110, false))
                    }
                    _ => None,
                };
                if let Some((btn, state)) = button {
                    let _ = portal.notify_pointer_button(btn, state).await;
                }
                if let Err(e) = mapped { warn!("ExpandCast pointer inject error: {e}"); }
            }
        }
    }
    stop_flag.store(true, Ordering::Release);
    track_task.abort();
    audio_track_task.abort();
    info!("ExpandCast media session stopped");
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn compute_geometry_preserves_source_aspect_ratio_without_padding() {
        let g1610 = compute_geometry(1920, 1200, Some((2800, 1272)));
        assert_eq!((g1610.out_w, g1610.out_h), (1600, 1000));
        assert_eq!((g1610.render_w, g1610.render_h), (1600, 1000));

        let g169 = compute_geometry(1920, 1080, Some((2800, 1272)));
        assert_eq!((g169.out_w, g169.out_h), (1600, 900));
        assert_eq!((g169.render_w, g169.render_h), (1600, 900));
    }

    #[test]
    fn parse_kscreen_outputs_extracts_geometry_and_detects_overlap() {
        let sample = "\x1b[01;32mOutput: \x1b[0;0m1 eDP-1 uuid-1\n\
            \tenabled\n\
            \tpriority 1\n\
            \tGeometry: 0,0 1920x1200\n\
            Output: 2 Virtual-1 uuid-2\n\
            \tenabled\n\
            \tpriority 2\n\
            \tGeometry: 0,0 1920x1080\n";
        let outs = parse_kscreen_outputs(sample);
        assert_eq!(outs.len(), 2);
        assert_eq!(outs[0].name, "eDP-1");
        assert_eq!((outs[0].x, outs[0].y, outs[0].width, outs[0].height), (0, 0, 1920, 1200));
        assert_eq!(outs[1].name, "Virtual-1");
        assert!(outputs_overlap(&outs[0], &outs[1]));
    }

    #[tokio::test(flavor = "multi_thread")]
    #[ignore = "requires interactive XDG Desktop Portal approval"]
    async fn portal_smoke() {
        let portal = acquire_portal(2).await.expect("acquire portal");
        eprintln!("PORTAL OK node={} logical={}x{}", portal.node, portal.logical_w, portal.logical_h);
        let geom = compute_geometry(portal.logical_w, portal.logical_h, Some((2760, 1256)));
        eprintln!("GEOM out={}x{} render={}x{}", geom.out_w, geom.out_h, geom.render_w, geom.render_h);
        let fd2 = portal.fd.try_clone().expect("dup fd");
        let (tx, mut rx) = mpsc::unbounded_channel::<Packet>();
        let stop = Arc::new(AtomicBool::new(false));
        let _h = spawn_pipeline(fd2, portal.node, geom, 20, 4000, tx, Arc::clone(&stop)).expect("pipeline");
        let mut count = 0usize;
        let deadline = tokio::time::Instant::now() + Duration::from_secs(5);
        while tokio::time::Instant::now() < deadline {
            match tokio::time::timeout(Duration::from_millis(500), rx.recv()).await {
                Ok(Some(pkt)) => {
                    if count < 5 {
                        eprintln!("RTP seq={} ts={} mark={} payload={}B", pkt.header.sequence_number, pkt.header.timestamp, pkt.header.marker, pkt.payload.len());
                    }
                    count += 1;
                }
                _ => {}
            }
        }
        stop.store(true, Ordering::Release);
        eprintln!("TOTAL RTP PACKETS={count}");
        assert!(count > 0, "no RTP packets produced");
    }
}
