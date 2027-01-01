//! Two local WebRTC endpoints. No Portal, microphone, desktop or external ICE servers.
use super::*;

pub(super) async fn run() -> Result<()> {
    let (tx, mut messages) = mpsc::channel(32);
    let (input, mut events) = mpsc::channel(4);
    let (state, mut phases) = watch::channel(RTCPeerConnectionState::New);
    let source = SourceMedia::start([127, 0, 0, 1].into(), tx, input, state).await?;
    let (received, mut packets) = mpsc::channel(4);
    let mut net = webrtc::api::setting_engine::SettingEngine::default();
    net.set_include_loopback_candidate(true);
    net.set_ip_filter(Box::new(|ip| ip == IpAddr::from([127, 0, 0, 1])));
    let mut engine = MediaEngine::default();
    engine.register_default_codecs()?;
    let receiver = APIBuilder::new()
        .with_setting_engine(net)
        .with_media_engine(engine)
        .build()
        .new_peer_connection(RTCConfiguration::default())
        .await?;
    receiver.on_track(Box::new(move |track, _, _| {
        let received = received.clone();
        Box::pin(async move {
            if let Ok((p, _)) = track.read_rtp().await {
                let _ = received.send((track.kind(), p.payload.len())).await;
            }
        })
    }));
    let (opened, mut channels) = mpsc::channel(1);
    receiver.on_data_channel(Box::new(move |channel| {
        let sender = Arc::downgrade(&channel);
        let opened = opened.clone();
        channel.on_open(Box::new(move || {
            Box::pin(async move {
                if let Some(sender) = sender.upgrade() {
                    let _ = opened.send(sender).await;
                }
            })
        }));
        Box::pin(async {})
    }));
    let offer: Value = serde_json::from_str(&messages.recv().await.unwrap())?;
    let offer: Value = serde_json::from_str(offer["msg"].as_str().unwrap())?;
    let sdp = offer["sdp"].as_str().unwrap();
    assert!(sdp.contains("H264/90000") && sdp.contains("opus/48000"));
    receiver
        .set_remote_description(RTCSessionDescription::offer(sdp.into())?)
        .await?;
    let mut complete = receiver.gathering_complete_promise().await;
    receiver
        .set_local_description(receiver.create_answer(None).await?)
        .await?;
    complete.recv().await;
    let answer = receiver.local_description().await.unwrap();
    let early = answer
        .sdp
        .lines()
        .find_map(|s| s.strip_prefix("a=candidate:"))
        .context("missing local ICE")?;
    source.handle_signaling_msg(&json!({"type":"candidate","candidate":format!("candidate:{early}"),"id":"0","label":0})).await?;
    source
        .handle_signaling_msg(&json!({"type":"answer","sdp":answer.sdp}))
        .await?;
    let candidate: Value = serde_json::from_str(&messages.recv().await.unwrap())?;
    let candidate: Value = serde_json::from_str(candidate["msg"].as_str().unwrap())?;
    let raw = candidate["candidate"].as_str().unwrap();
    assert!(raw.contains("127.0.0.1"));
    receiver
        .add_ice_candidate(RTCIceCandidateInit {
            candidate: raw.to_owned(),
            sdp_mid: Some("0".into()),
            sdp_mline_index: Some(0),
            username_fragment: None,
        })
        .await?;
    phases
        .wait_for(|s| *s == RTCPeerConnectionState::Connected)
        .await?;
    for (video, track, kind) in [
        (true, &source.track, RTPCodecType::Video),
        (false, &source.audio_track, RTPCodecType::Audio),
    ] {
        let mut encoder = Encoder::sample(video)?;
        while let Some(pkt) = encoder.packet().await {
            track.write_rtp(&pkt).await?;
        }
        let (actual, n) = packets.recv().await.context("missing RTP")?;
        assert_eq!(kind, actual);
        assert!(n > 0);
    }
    let dc = channels.recv().await.context("missing data channel")?;
    let bytes = bytes::Bytes::from(hex::decode(
        "8103011f001810000000000100000000050002d000000280000001680100",
    )?);
    dc.send(&bytes).await?;
    assert!(timeout(Duration::from_millis(100), events.recv())
        .await
        .is_err());
    source.input_enabled.store(true, Ordering::Release);
    dc.send(&bytes).await?;
    assert!(events.recv().await.is_some());
    source.close().await;
    receiver.close().await?;
    Ok(())
}
