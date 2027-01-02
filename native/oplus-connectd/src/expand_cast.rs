//! Oplus_ExpandCast: stream this PC's desktop to the phone over ODMF + WebRTC H.264.
//! Mirrors the official ExpandCast tablet/pad protocol used by ColorOS O+ Connect.

use anyhow::{anyhow, Context, Result};
use futures_util::StreamExt;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::os::fd::OwnedFd;
use std::sync::{
    atomic::{AtomicBool, Ordering},
    Arc,
};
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
use webrtc::rtp_transceiver::rtp_codec::{
    RTCRtpCodecCapability, RTCRtpCodecParameters, RTPCodecType,
};
use webrtc::rtp_transceiver::RTCPFeedback;
use webrtc::track::track_local::track_local_static_rtp::TrackLocalStaticRTP;
use webrtc::track::track_local::TrackLocalWriter;
use zbus::zvariant::{OwnedFd as ZOwnedFd, OwnedObjectPath, OwnedValue, Value as ZValue};

use crate::databus::DataBusMsg;
use crate::{cast, expand_layout};

pub const EXPAND_CAST_PORT: u16 = 7239;

use crate::expand_control::{self, Launch, Status};
use std::net::IpAddr;
use tokio::time::timeout;

pub struct ExpandCastSession {
    auth: cast::OdmfAuthInfo,
    pub launch: Launch,
    stop_tx: watch::Sender<bool>,
    peer_size_tx: watch::Sender<Option<(u32, u32)>>,
    audio_tx: watch::Sender<bool>,
    status_rx: watch::Receiver<Status>,
    task: tokio::task::JoinHandle<()>,
}

impl Drop for ExpandCastSession {
    fn drop(&mut self) {
        self.stop();
    }
}

struct SessionMedia {
    launch: Launch,
    peer_size: watch::Receiver<Option<(u32, u32)>>,
    audio: watch::Receiver<bool>,
    status: watch::Sender<Status>,
}

impl SessionMedia {
    fn phase(&self, phase: &'static str) {
        self.status.send_modify(|s| s.phase = phase);
    }
}

async fn cancelled(rx: &mut watch::Receiver<bool>) {
    let _ = rx.wait_for(|v| *v).await;
}

impl ExpandCastSession {
    pub async fn start(local: IpAddr, peer: IpAddr, launch: Launch) -> Result<Self> {
        anyhow::ensure!(
            !local.is_unspecified()
                && !local.is_loopback()
                && !peer.is_loopback()
                && !peer.is_unspecified()
                && local.is_ipv4() == peer.is_ipv4(),
            "desktop sharing needs an active network"
        );
        let listener = TcpListener::bind((local, EXPAND_CAST_PORT))
            .await
            .context("bind desktop sharing listener")?;
        let auth = cast::OdmfAuthInfo::generate();
        let (stop_tx, stop_rx) = watch::channel(false);
        let (peer_size_tx, peer_size) = watch::channel(None);
        let (audio_tx, audio) = watch::channel(launch.audio);
        let (status, status_rx) = watch::channel(Status::new(launch.audio));
        let media = SessionMedia {
            launch: launch.clone(),
            peer_size,
            audio,
            status: status.clone(),
        };
        let auth_task = auth.clone();
        let sharing = crate::share_privacy::start().await?;
        let task = tokio::spawn(async move {
            let _sharing = sharing;
            let result = run_server(listener, peer, auth_task, media, stop_rx).await;
            status.send_modify(|s| {
                if !s.failed() {
                    s.phase = if result.is_err() && s.phase != "streaming" {
                        "connect_failed"
                    } else {
                        "stopped"
                    };
                }
                s.audio = "off";
            });
            if result.is_err() {
                warn!("Desktop sharing transport ended");
            }
        });
        Ok(Self {
            auth,
            launch,
            stop_tx,
            peer_size_tx,
            audio_tx,
            status_rx,
            task,
        })
    }

    pub fn mode(&self) -> u8 {
        self.launch.mode
    }
    pub fn finished(&self) -> bool {
        self.task.is_finished()
    }
    pub fn changed(&mut self) -> bool {
        self.status_rx.has_changed().unwrap_or(true)
    }
    pub fn status(&self) -> Value {
        json!({"instance":self.launch.instance,"device":self.launch.device,"selection":self.launch.selection,
            "mode":self.mode(),"fps":self.launch.fps,"control":self.launch.control,
            "portrait":self.launch.portrait,"primary":self.launch.primary,
            "status":*self.status_rx.borrow()})
    }
    pub fn update(&mut self) -> Status {
        *self.status_rx.borrow_and_update()
    }

    // The phone can report its size again following a display change. Sending
    // pc_auth_ready a second time would create an additional client.
    pub fn device_info(&self, peer: [u8; 6], size: (u32, u32)) -> Vec<DataBusMsg> {
        if self.finished() || self.peer_size_tx.send_replace(Some(size)).is_some() {
            return Vec::new();
        }
        let seq = now_ms() as u64;
        vec![
            expand_control::message(
                peer,
                "pc_auth_ready",
                json!({
                    "auth_data":self.auth.to_json_string(),"auth_ready":true
                }),
                seq,
            ),
            expand_control::audio_mode(peer, *self.audio_tx.borrow(), seq + 1),
        ]
    }

    pub fn set_audio(&self, instance: &str, on: bool) -> bool {
        instance == self.launch.instance && !self.finished() && self.audio_tx.send(on).is_ok()
    }
    pub fn stop(&self) {
        let _ = self.stop_tx.send(true);
    }
    pub async fn stop_and_wait(mut self) {
        self.stop();
        // Release the shared port promptly. In-flight Portal cleanup can
        // finish in the task if the compositor takes longer to respond.
        let _ = timeout(Duration::from_millis(1600), &mut self.task).await;
    }
}

async fn write_frame<W: AsyncWrite + Unpin>(w: &mut W, payload: &[u8]) -> Result<()> {
    let len = u16::try_from(payload.len())
        .map_err(|_| anyhow!("ODMF frame too large: {}", payload.len()))?;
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
    peer: IpAddr,
    auth: cast::OdmfAuthInfo,
    media: SessionMedia,
    mut stop: watch::Receiver<bool>,
) -> Result<()> {
    let accept = async {
        loop {
            let (socket, from) = listener.accept().await?;
            if from.ip() == peer {
                return Ok::<_, std::io::Error>(socket);
            }
        }
    };
    let mut socket = tokio::select! {
        biased;
        _=cancelled(&mut stop)=>return Ok(()),
        stream=timeout(Duration::from_secs(60),accept)=>stream??,
    };
    drop(listener);
    media.phase("authenticating");
    tokio::select! {
        biased;
        _=cancelled(&mut stop)=>return Ok(()),
        result=timeout(Duration::from_secs(12),authenticate(&mut socket,&auth))=>result??,
    }
    handle_connection(socket, auth, media, stop).await
}

async fn authenticate(mut stream: &mut TcpStream, auth: &cast::OdmfAuthInfo) -> Result<()> {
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

    let raw = read_frame(&mut stream).await?;
    let v: Value = serde_json::from_slice(&raw).context("parse OdmfAuthResponse")?;
    if v.get("cmd").and_then(|c| c.as_str()) != Some("OdmfAuthResponse") {
        return Err(anyhow!("expected OdmfAuthResponse"));
    }
    let auth_val = match v.get("auth_info") {
        Some(Value::String(s)) => serde_json::from_str::<Value>(s).unwrap_or(Value::Null),
        Some(obj @ Value::Object(_)) => obj.clone(),
        _ => Value::Null,
    };
    let pub_k = auth_val
        .get("public_key")
        .and_then(|x| x.as_str())
        .unwrap_or("");
    let cipher = auth_val
        .get("encrypt_cipher")
        .and_then(|x| x.as_str())
        .unwrap_or("");
    let iv = auth_val.get("iv").and_then(|x| x.as_str()).unwrap_or("");
    let ts = auth_val
        .get("timestamp")
        .and_then(|x| {
            x.as_str()
                .map(String::from)
                .or_else(|| x.as_i64().map(|n| n.to_string()))
        })
        .unwrap_or_default();
    let shared_key = auth
        .verify_client_identity(pub_k, cipher, iv, &ts)
        .context("ExpandCast VerifyClientIdentity")?;
    let ok_json = auth.build_auth_success_json(&shared_key)?;
    write_frame(&mut stream, ok_json.as_bytes()).await?;

    // 2. Wait for PairRequest (encrypted), answering pings meanwhile.
    loop {
        let raw = read_frame(&mut stream).await?;
        let text = if raw.first() == Some(&0x01) {
            String::from_utf8_lossy(&cast::decrypt_signaling_payload(&auth.odmf_key, &raw)?)
                .to_string()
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

                break;
            }
            _ => {}
        }
    }

    Ok(())
}

async fn handle_connection(
    stream: TcpStream,
    auth: cast::OdmfAuthInfo,
    media: SessionMedia,
    mut stop: watch::Receiver<bool>,
) -> Result<()> {
    let local = stream.local_addr()?.ip();
    let (rd, mut wr) = stream.into_split();
    let (out_tx, mut out_rx) = mpsc::channel::<String>(32);
    let (touch_tx, touch_rx) = mpsc::channel(64);
    let (state_tx, mut state) = watch::channel(RTCPeerConnectionState::New);
    let (media_stop, media_rx) = watch::channel(false);
    media.phase("negotiating");
    let source = SourceMedia::start(local, out_tx.clone(), touch_tx, state_tx).await?;
    let capture_state = state.clone();

    // Keep the reader pinned across outgoing ICE candidates. A cancelled
    // read_exact would otherwise discard a partial frame.
    let reader = async {
        let mut rd = rd;
        loop {
            let raw = read_frame(&mut rd).await?;
            let plain = if raw.first() == Some(&1) {
                cast::decrypt_signaling_payload(&auth.odmf_key, &raw)?
            } else {
                raw
            };
            let Ok(message) = serde_json::from_slice::<Value>(&plain) else {
                continue;
            };
            match message["cmd"].as_str() {
                Some("ping") => out_tx.send(String::new()).await?,
                Some("send") => source.handle_signaling_msg(&message["msg"]).await?,
                Some("customBroadcast") if message.to_string().contains("REMOTE_DISCONNECT") => {
                    break
                }
                Some("bye") => break,
                _ => {}
            }
        }
        Ok::<_, anyhow::Error>(())
    };
    let writer = async {
        while let Some(text) = out_rx.recv().await {
            let bytes = if text.is_empty() {
                br#"{"cmd":"pong"}"#.to_vec()
            } else {
                cast::encrypt_signaling_payload(&auth.odmf_key, text.as_bytes())?
            };
            timeout(Duration::from_secs(4), write_frame(&mut wr, &bytes)).await??;
        }
        Ok(())
    };
    let transport = async {
        tokio::select! {
            r=reader=>r,
            r=writer=>r,
            _=cancelled(&mut stop)=>Ok(()),
            _=state.wait_for(|s| matches!(s,RTCPeerConnectionState::Disconnected|RTCPeerConnectionState::Failed|RTCPeerConnectionState::Closed))=>Err(anyhow!("WebRTC disconnected")),
        }
    };
    let capture = run_media(&source, touch_rx, media, capture_state, media_rx);
    tokio::pin!(capture);
    let outcome = tokio::select! {
        res=transport=>{
            let _=media_stop.send(true);
            let _=(&mut capture).await;
            res
        },
        result=&mut capture=>result,
    };
    if let Ok(wire) = cast::encrypt_signaling_payload(&auth.odmf_key, br#"{"cmd":"bye"}"#) {
        let _ = timeout(Duration::from_millis(150), write_frame(&mut wr, &wire)).await;
    }
    let _ = timeout(Duration::from_secs(2), source.close()).await;
    outcome
}

struct SourceMedia {
    pc: Arc<RTCPeerConnection>,
    track: Arc<TrackLocalStaticRTP>,
    audio_track: Arc<TrackLocalStaticRTP>,
    _dc: Arc<RTCDataChannel>,
    input_enabled: Arc<AtomicBool>,
    pending: tokio::sync::Mutex<Vec<RTCIceCandidateInit>>,
}

impl SourceMedia {
    async fn start(
        local: IpAddr,
        out_tx: mpsc::Sender<String>,
        touch_tx: mpsc::Sender<TouchEvent>,
        state_tx: watch::Sender<RTCPeerConnectionState>,
    ) -> Result<Self> {
        crate::tls_provider();
        let mut m = MediaEngine::default();
        let codec = |pt: u8| RTCRtpCodecParameters {
            capability: RTCRtpCodecCapability {
                mime_type: MIME_TYPE_H264.to_owned(),
                clock_rate: 90000,
                channels: 0,
                sdp_fmtp_line:
                    "level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42e01f"
                        .to_owned(),
                rtcp_feedback: vec![
                    RTCPFeedback {
                        typ: "nack".into(),
                        parameter: "".into(),
                    },
                    RTCPFeedback {
                        typ: "nack".into(),
                        parameter: "pli".into(),
                    },
                    RTCPFeedback {
                        typ: "ccm".into(),
                        parameter: "fir".into(),
                    },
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
        let mut network = webrtc::api::setting_engine::SettingEngine::default();
        network.set_include_loopback_candidate(local.is_loopback());
        network.set_ip_filter(Box::new(move |ip| ip == local));
        let api = APIBuilder::new()
            .with_setting_engine(network)
            .with_media_engine(m)
            .with_interceptor_registry(registry)
            .build();
        let pc = Arc::new(api.new_peer_connection(RTCConfiguration::default()).await?);

        let cap = RTCRtpCodecCapability {
            mime_type: MIME_TYPE_H264.to_owned(),
            clock_rate: 90000,
            channels: 0,
            sdp_fmtp_line: "level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42e01f"
                .to_owned(),
            rtcp_feedback: vec![
                RTCPFeedback {
                    typ: "nack".into(),
                    parameter: "".into(),
                },
                RTCPFeedback {
                    typ: "nack".into(),
                    parameter: "pli".into(),
                },
                RTCPFeedback {
                    typ: "ccm".into(),
                    parameter: "fir".into(),
                },
            ],
        };
        let track = Arc::new(TrackLocalStaticRTP::new(
            cap,
            "video".to_string(),
            "odmf".to_string(),
        ));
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
        let input_enabled = Arc::new(AtomicBool::new(false));
        let enabled = input_enabled.clone();
        let install = move |ch: &Arc<RTCDataChannel>, tx: mpsc::Sender<TouchEvent>| {
            let enabled = enabled.clone();
            ch.on_message(Box::new(move |msg| {
                let tx = tx.clone();
                let allowed = enabled.load(Ordering::Acquire);
                Box::pin(async move {
                    if allowed && !msg.is_string {
                        if let Some(ev) = input::parse(&msg.data) {
                            let _ = tx.send(ev).await;
                        }
                    }
                })
            }));
        };
        install(&dc, touch_tx.clone());
        pc.on_data_channel(Box::new(move |rdc| {
            if rdc.label() == "OdmfDataChannel" {
                install(&rdc, touch_tx.clone());
            }
            Box::pin(async {})
        }));
        pc.on_peer_connection_state_change(Box::new(move |s| {
            let _ = state_tx.send(s);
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
                        let _ = tx.send(outer).await;
                    }
                }
            })
        }));

        let offer = pc.create_offer(None).await?;

        // Queue the offer before local description setup so trickle ICE candidates follow it.
        let offer_inner = json!({"type": "offer", "sdp": offer.sdp}).to_string();
        let offer_outer = json!({"cmd": "send", "msg": offer_inner}).to_string();
        out_tx.send(offer_outer).await?;
        pc.set_local_description(offer).await?;

        Ok(Self {
            pc,
            track,
            audio_track,
            _dc: dc,
            input_enabled,
            pending: Default::default(),
        })
    }

    async fn handle_signaling_msg(&self, msg_val: &Value) -> Result<()> {
        let parsed: Value = match msg_val {
            Value::String(s) => serde_json::from_str(s)?,
            obj @ Value::Object(_) => obj.clone(),
            _ => return Err(anyhow!("unexpected signaling msg")),
        };
        match parsed.get("type").and_then(|x| x.as_str()).unwrap_or("") {
            "answer" => {
                let sdp = parsed
                    .get("sdp")
                    .and_then(|x| x.as_str())
                    .ok_or_else(|| anyhow!("missing answer sdp"))?;
                self.pc
                    .set_remote_description(RTCSessionDescription::answer(sdp.to_string())?)
                    .await?;
                let early = std::mem::take(&mut *self.pending.lock().await);
                for candidate in early {
                    self.pc.add_ice_candidate(candidate).await?;
                }
                info!("  ExpandCast remote answer applied");
            }
            "candidate" => {
                let cand = parsed
                    .get("candidate")
                    .and_then(|x| x.as_str())
                    .unwrap_or("")
                    .to_string();
                let sdp_mid = parsed.get("id").and_then(|x| x.as_str()).map(String::from);
                let sdp_mline_index = parsed
                    .get("label")
                    .and_then(|x| x.as_u64())
                    .and_then(|n| u16::try_from(n).ok());
                if !cand.is_empty() {
                    anyhow::ensure!(cand.len() <= 2048, "invalid ICE candidate");
                    let candidate = RTCIceCandidateInit {
                        candidate: cand,
                        sdp_mid,
                        sdp_mline_index,
                        username_fragment: None,
                    };
                    if self.pc.remote_description().await.is_some() {
                        self.pc.add_ice_candidate(candidate).await?;
                    } else {
                        let mut pending = self.pending.lock().await;
                        anyhow::ensure!(pending.len() < 32, "too many early ICE candidates");
                        pending.push(candidate);
                    }
                }
            }
            _ => {}
        }
        Ok(())
    }

    async fn close(&self) {
        let _ = self.pc.close().await;
    }
}

#[path = "expand_input.rs"]
mod input;
use input::Input as TouchEvent;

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
    let proxy = zbus::Proxy::new(
        conn,
        PORTAL_DEST,
        req_path.as_str(),
        "org.freedesktop.portal.Request",
    )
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

async fn acquire_portal(mode: u8, control: bool) -> Result<PortalSession> {
    acquire_portal_with_persistence(mode, false, None, control).await
}

pub(crate) async fn acquire_remote_portal(restore_token: Option<&str>) -> Result<PortalSession> {
    acquire_portal_with_persistence(2, true, restore_token, true).await
}

async fn acquire_portal_with_persistence(
    mode: u8,
    persist: bool,
    restore_token: Option<&str>,
    control: bool,
) -> Result<PortalSession> {
    let conn = zbus::Connection::session().await.context("session D-Bus")?;

    // View-only sessions never request keyboard or pointer access.
    let iface = if control {
        "org.freedesktop.portal.RemoteDesktop"
    } else {
        "org.freedesktop.portal.ScreenCast"
    };
    let token = portal_token("create");
    let session_token = portal_token("sess");
    let mut opts: HashMap<&str, ZValue> = HashMap::new();
    opts.insert("handle_token", ZValue::from(token.as_str()));
    opts.insert("session_handle_token", ZValue::from(session_token.as_str()));
    let results = portal_call(&conn, iface, "CreateSession", &token, (opts,)).await?;
    let session_handle = results
        .get("session_handle")
        .and_then(|v| value_string(&ZValue::from(v.try_clone().ok()?)))
        .ok_or_else(|| anyhow!("portal CreateSession: missing session_handle"))?;
    let session_obj = OwnedObjectPath::try_from(session_handle.clone())?;

    if control {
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
    }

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
    let results = portal_call(&conn, iface, "Start", &token, (&session_obj, "", opts))
        .await
        .context("portal Start")?;
    let devices = results
        .get("devices")
        .and_then(|v| value_u32(&ZValue::from(v.try_clone().ok()?)))
        .unwrap_or(0);
    let restore_token = results
        .get("restore_token")
        .and_then(|v| value_string(&ZValue::from(v.try_clone().ok()?)));
    if control && devices & 2 == 0 {
        return Err(anyhow!(
            "portal did not grant pointer control (devices={devices})"
        ));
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
    info!("ExpandCast portal stream: node={node} size={lw}x{lh} devices={devices} mode={mode}");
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
    async fn screen_locked(&self) -> Option<bool> {
        for path in ["/ScreenSaver", "/org/freedesktop/ScreenSaver"] {
            let query = self.conn.call_method(
                Some("org.freedesktop.ScreenSaver"),
                path,
                Some("org.freedesktop.ScreenSaver"),
                "GetActive",
                &(),
            );
            if let Ok(Ok(reply)) = timeout(Duration::from_millis(200), query).await {
                if let Ok(value) = reply.body().deserialize::<bool>() {
                    return Some(value);
                }
            }
        }
        None
    }
    pub(crate) async fn desktop_call<B>(
        &self,
        destination: &str,
        path: &str,
        interface: &str,
        method: &str,
        body: &B,
    ) -> Result<()>
    where
        B: serde::Serialize + zbus::zvariant::DynamicType,
    {
        self.conn
            .call_method(Some(destination), path, Some(interface), method, body)
            .await?;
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
        let result = self
            .conn
            .call_method(
                Some(PORTAL_DEST),
                PORTAL_PATH,
                Some("org.freedesktop.portal.ScreenCast"),
                "OpenPipeWireRemote",
                &(&self.session_obj, opts),
            )
            .await?;
        Ok(result.body().deserialize::<ZOwnedFd>()?.into())
    }

    pub(crate) async fn close_remote(&self) {
        let _ = self
            .conn
            .call_method(
                Some(PORTAL_DEST),
                self.session_path.as_str(),
                Some("org.freedesktop.portal.Session"),
                "Close",
                &(),
            )
            .await;
    }

    pub(crate) async fn notify_pointer_motion(&self, dx: f64, dy: f64) -> Result<()> {
        let opts: HashMap<&str, ZValue> = HashMap::new();
        self.conn
            .call_method(
                Some(PORTAL_DEST),
                PORTAL_PATH,
                Some("org.freedesktop.portal.RemoteDesktop"),
                "NotifyPointerMotion",
                &(&self.session_obj, opts, dx, dy),
            )
            .await
            .context("NotifyPointerMotion")?;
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

#[path = "expand_encoder.rs"]
mod encoder;
use encoder::{Encoder, Geometry};

async fn run_media(
    source: &SourceMedia,
    touch: mpsc::Receiver<TouchEvent>,
    mut media: SessionMedia,
    mut connected: watch::Receiver<RTCPeerConnectionState>,
    mut stop: watch::Receiver<bool>,
) -> Result<()> {
    tokio::select! {
        biased;
        _=cancelled(&mut stop)=>return Ok(()),
        state=timeout(Duration::from_secs(20),connected.wait_for(|s|*s==RTCPeerConnectionState::Connected))=>{state??;}
    }
    let before = if media.launch.mode == 1 {
        expand_layout::snapshot().await
    } else {
        None
    };
    media.phase("portal");
    let mut portal = tokio::select! {
        biased;
        _=cancelled(&mut stop)=>return Ok(()),
        result=timeout(Duration::from_secs(120),acquire_portal(media.launch.mode,media.launch.control))=>{
            match result {
                Ok(Ok(portal))=>portal,
                _=>{media.phase("portal_failed");return Err(anyhow!("sharing was not authorized"));}
            }
        }
    };
    let mut layout = None;
    let mut held = input::Held::default();
    let result = async {
        if *stop.borrow() {
            return Ok(());
        }
        let locked = portal.screen_locked().await;
        if locked == Some(true) || (locked.is_none() && media.launch.control) {
            media.phase("locked");
            return Err(anyhow!("no unlocked desktop"));
        }
        if media.launch.mode == 1 {
            let options = media.launch.layout();
            if let Some(before) = before {
                if let Ok(applied) = expand_layout::Layout::apply(
                    &before,
                    (portal.logical_w, portal.logical_h),
                    options,
                )
                .await
                {
                    (portal.logical_w, portal.logical_h) = applied.size;
                    layout = Some(applied);
                    media.status.send_modify(|s| s.layout = "kde");
                }
            }
            if layout.is_none()
                && (options.primary
                    || options.portrait
                    || options.side != expand_layout::Side::Right)
            {
                media.phase("layout_failed");
                return Err(anyhow!("could not apply the requested virtual layout"));
            }
        }
        if *stop.borrow() {
            return Ok(());
        }
        stream_desktop(
            source,
            &portal,
            &mut media,
            touch,
            &mut held,
            stop,
            locked.is_some(),
        )
        .await
    }
    .await;
    if result.is_err() && !media.status.borrow().failed() {
        media.phase("media_failed");
    }
    let _ = timeout(Duration::from_millis(400), held.release(&portal)).await;
    if let Some(applied) = layout {
        if applied.restore().await.is_err() {
            warn!("Could not confirm desktop layout restoration");
        }
    }
    let _ = timeout(Duration::from_secs(1), portal.close_remote()).await;
    result
}

async fn monitor_lock(portal: &PortalSession, known: bool) {
    loop {
        tokio::time::sleep(Duration::from_millis(350)).await;
        let locked = portal.screen_locked().await;
        if locked == Some(true) || known && locked.is_none() {
            break;
        }
    }
}

async fn stream_desktop(
    source: &SourceMedia,
    portal: &PortalSession,
    media: &mut SessionMedia,
    mut touch: mpsc::Receiver<TouchEvent>,
    held: &mut input::Held,
    mut stop: watch::Receiver<bool>,
    known: bool,
) -> Result<()> {
    let geom = Geometry::fit(portal.logical_w, portal.logical_h, media.launch.limit);
    let mut video = Encoder::video(
        portal.duplicate_pipewire_fd()?,
        portal.node,
        geom,
        media.launch.fps,
    )?;
    media.phase("encoding");
    let (ready, mut started) = watch::channel(false);
    let status = media.status.clone();
    let mut audio = media.audio.clone();
    let mut phone = media.peer_size.clone();
    let control = media.launch.control;
    let result = {
        let transmit = async {
            let mut first = true;
            loop {
                let packet = timeout(Duration::from_secs(12), video.packet())
                    .await?
                    .context("video capture ended")?;
                timeout(Duration::from_secs(3), source.track.write_rtp(&packet)).await??;
                if first && packet.header.marker {
                    status.send_modify(|s| {
                        s.phase = "streaming";
                        (s.width, s.height) = (geom.width, geom.height);
                    });
                    first = false;
                    source.input_enabled.store(control, Ordering::Release);
                    ready.send_replace(true);
                }
            }
            #[allow(unreachable_code)]
            Ok::<_, anyhow::Error>(())
        };
        let input = async {
            // DataChannel input is gated at reception, before queueing.
            while let Some(event) = touch.recv().await {
                if !control {
                    continue;
                }
                let size = *phone.borrow_and_update();
                if portal.screen_locked().await != Some(false) {
                    media.phase("locked");
                    return Err(anyhow!("desktop locked"));
                }
                timeout(
                    Duration::from_millis(800),
                    held.dispatch(portal, event, size),
                )
                .await??;
            }
            Ok(())
        };
        let sound = async {
            let _ = started.wait_for(|s| *s).await;
            relay_audio(&source.audio_track, &mut audio, &status).await
        };
        tokio::select! {
            biased;
            _=cancelled(&mut stop)=>Ok(()),
            _=monitor_lock(portal,known)=>{media.phase("locked");Err(anyhow!("desktop locked"))},
            r=transmit=>r,
            r=input=>r,
            _=sound=>Ok(()),
        }
    };
    source.input_enabled.store(false, Ordering::Release);
    video.close().await;
    result
}

async fn relay_audio(
    track: &Arc<TrackLocalStaticRTP>,
    audio: &mut watch::Receiver<bool>,
    status: &watch::Sender<Status>,
) {
    loop {
        let on = *audio.borrow_and_update();
        if !on {
            status.send_modify(|s| s.audio = "off");
        } else {
            status.send_modify(|s| s.audio = "pending");
            if let Ok(mut encoder) = Encoder::audio() {
                let mut first = true;
                loop {
                    let packet = tokio::select! {
                        biased;
                        _=audio.changed()=>break,
                        packet=encoder.packet()=>packet,
                    };
                    let Some(packet) = packet else {
                        break;
                    };
                    if !*audio.borrow() {
                        break;
                    }
                    if !matches!(
                        timeout(Duration::from_secs(1), track.write_rtp(&packet)).await,
                        Ok(Ok(_))
                    ) {
                        break;
                    }
                    if first {
                        status.send_modify(|s| s.audio = "on");
                        first = false;
                    }
                }
                encoder.close().await;
                if !*audio.borrow() {
                    continue;
                }
            }
            // Lack of an output monitor must not end an otherwise usable
            // video session or start a microphone as a fallback.
            status.send_modify(|s| s.audio = "failed");
        }
        if audio.changed().await.is_err() {
            break;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn cancellation_is_sticky_and_sender_drop_stops_waiting() {
        let (s, mut r) = watch::channel(false);
        s.send(true).unwrap();
        timeout(Duration::from_millis(50), cancelled(&mut r))
            .await
            .unwrap();
        let (s, mut r) = watch::channel(false);
        drop(s);
        timeout(Duration::from_millis(50), cancelled(&mut r))
            .await
            .unwrap();
    }

    #[tokio::test]
    async fn stop_during_authentication_interrupts_partial_frame_and_releases_listener() {
        let bind = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let local = bind.local_addr().unwrap();
        let (tx, rx) = watch::channel(false);
        let (_size, peer_size) = watch::channel(None);
        let (_audio, audio) = watch::channel(false);
        let (status, _) = watch::channel(Status::new(false));
        let media = SessionMedia {
            launch: Launch::parse("2", [1; 6], Some(1)).unwrap(),
            peer_size,
            audio,
            status,
        };
        let task = tokio::spawn(run_server(
            bind,
            local.ip(),
            cast::OdmfAuthInfo::generate(),
            media,
            rx,
        ));
        let mut sock = TcpStream::connect(local).await.unwrap();
        let v: Value = serde_json::from_slice(&read_frame(&mut sock).await.unwrap()).unwrap();
        assert_eq!(v["cmd"], "OdmfAuthRequest");
        sock.write_all(&[0]).await.unwrap();
        tx.send(true).unwrap();
        timeout(Duration::from_millis(500), task)
            .await
            .unwrap()
            .unwrap()
            .unwrap();
        drop(sock);
        assert!(TcpListener::bind(local).await.is_ok());
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn loopback_webrtc_uses_only_selected_interface_for_media_and_input() {
        timeout(Duration::from_secs(10), super::loopback::run())
            .await
            .unwrap()
            .unwrap();
    }

    #[tokio::test(flavor = "multi_thread")]
    #[ignore = "requires interactive XDG Desktop Portal approval"]
    async fn portal_smoke() {
        let portal = acquire_portal(2, true).await.expect("acquire portal");
        eprintln!(
            "PORTAL OK node={} logical={}x{}",
            portal.node, portal.logical_w, portal.logical_h
        );
        let geom = Geometry::fit(portal.logical_w, portal.logical_h, 1600);
        let mut encoder = Encoder::video(
            portal.duplicate_pipewire_fd().unwrap(),
            portal.node,
            geom,
            20,
        )
        .unwrap();
        let mut count = 0usize;
        let deadline = tokio::time::Instant::now() + Duration::from_secs(5);
        while tokio::time::Instant::now() < deadline {
            match tokio::time::timeout(Duration::from_millis(500), encoder.packet()).await {
                Ok(Some(pkt)) => {
                    if count < 5 {
                        eprintln!(
                            "RTP seq={} ts={} mark={} payload={}B",
                            pkt.header.sequence_number,
                            pkt.header.timestamp,
                            pkt.header.marker,
                            pkt.payload.len()
                        );
                    }
                    count += 1;
                }
                _ => {}
            }
        }
        encoder.close().await;
        portal.close_remote().await;
        eprintln!("TOTAL RTP PACKETS={count}");
        assert!(count > 0, "no RTP packets produced");
    }
}
#[cfg(test)]
#[path = "expand_loopback.rs"]
mod loopback;
