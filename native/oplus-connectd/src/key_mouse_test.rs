use super::*;

#[test]
fn input_is_limited_to_focus_and_released_once() {
    let mut state = Focus::default();
    let key_down = || Command::Key { vk: 65, down: true };
    assert_eq!(state.translate(key_down()), None);
    state.active = true;
    assert_eq!(state.translate(key_down()), Some(key(65, true)));
    assert_eq!(state.translate(key_down()), None);
    assert_eq!(
        state.translate(Command::Button {
            button: 0,
            down: true
        }),
        Some(click(0, true))
    );
    let drag = state
        .translate(Command::Motion { x: -42, y: 5000 })
        .unwrap();
    assert_eq!(drag["type"], 2);
    assert_eq!(drag["deltaY"], 4096);
    assert!(state
        .translate(Command::Button {
            button: 4,
            down: true
        })
        .is_none());
    assert_eq!(state.release(), vec![click(0, false), key(65, false)]);
    assert!(state.release().is_empty());
    assert!(state.translate(key_down()).is_none());
    assert!(serde_json::from_str::<Command>(r#"{"action":"key","vk":257,"down":true}"#).is_err());
}

#[test]
fn selected_device_layout_and_mobile_screen_status_are_scoped() {
    let mut payload =
        json!({"selection":3,"instance":"1eeef123456789ff","width":1920,"height":1080,"side":4});
    let valid = Start::parse(&payload.to_string(), Some(3)).unwrap();
    assert!(valid.permits(0) && valid.permits(1) && !valid.permits(2));
    assert!(Start::parse(&payload.to_string(), Some(2)).is_err());
    assert!(Start::parse(&payload.to_string(), None).is_err());
    payload["instance"] = json!("../test/12345678");
    assert!(Start::parse(&payload.to_string(), Some(3)).is_err());
    assert_eq!(wire::enter(2, 0.4)["pctY"], 1.);
    assert_eq!(wire::enter(3, 0.4)["pctY"], 0.);
    assert_eq!(
        wire::exit_fraction(&json!({"pts":[{"x":540,"y":200}]}), 0, (1080, 2000)),
        0.1
    );
    let mut event = json!({"dbs_msg_topic":{"dbs_topic_name":"Oplus_KeyMouseLink"},"dbs_msg_from_device":"AA",
        "dbs_msg_payload":json!({"key":"kms_ability_sync","value":json!({
         "msg_cmd":"androidScreenInfo","msg_body":"{\"screenOn\":false}"}).to_string()}).to_string()});
    assert_eq!(screen(&event.to_string(), "aa"), Some(false));
    assert_eq!(screen(&event.to_string(), "BB"), None);
    event["dbs_msg_topic"]["dbs_topic_name"] = json!("Oplus_ExpandCast");
    assert_eq!(screen(&event.to_string(), "AA"), None);
    assert!(!wire::identity(
        &json!({"deviceid":"other","supportEncrypt":1}),
        "aa"
    ));
    assert!(!wire::identity(
        &json!({"deviceid":"aa","supportEncrypt":0}),
        "aa"
    ));
}

fn phone_frame(kind: u8, data: Value) -> Vec<u8> {
    let body = serde_json::to_vec(&data).unwrap();
    // Android MessageHeader is 24 bytes in network order. Sequence and
    // timestamp are independent of the payload length.
    let mut frame = vec![0xab, 0x12, 1, kind, 0, 0];
    frame.extend((body.len() as u32).to_be_bytes());
    frame.extend([0; 14]);
    frame.extend(body);
    frame
}

#[tokio::test]
async fn wire_rejects_downgrade_corruption_and_bad_lengths() -> Result<()> {
    let (mut codec, _, _) = Codec::new()?;
    let payload = json!({"action":"press"});
    let mut sealed = codec.encode(INPUT, &payload)?;
    assert_eq!(&sealed[..6], &[0xab, 0x12, 1, 3, 0, 1]);
    assert_eq!(codec.read(&mut sealed.as_slice()).await?.1, payload);
    *sealed.last_mut().unwrap() ^= 1;
    assert!(codec.read(&mut sealed.as_slice()).await.is_err());
    let mut plain = phone_frame(IDENTITY, json!({"supportEncrypt":0,"deviceid":"AA"}));
    let (_, hello) = codec.read(&mut plain.as_slice()).await?;
    assert!(!wire::identity(&hello, "AA"));
    plain[6..10].copy_from_slice(&u32::MAX.to_be_bytes());
    assert!(codec.read(&mut plain.as_slice()).await.is_err());
    Ok(())
}

async fn next(codec: &Codec, phone: &mut TcpStream) -> Result<(u8, Value)> {
    timeout(Duration::from_secs(2), codec.read(phone)).await?
}

#[tokio::test]
async fn synthetic_phone_link_and_private_desktop_socket() -> Result<()> {
    timeout(Duration::from_secs(7), async {
        let (ui, desktop) = UnixStream::pair()?;
        let (rx, mut tx) = desktop.into_split();
        let mut rx = BufReader::new(rx).lines();
        let listener = TcpListener::bind(("127.0.0.1", 0)).await?;
        let addr = listener.local_addr()?;
        let (codec, _, _) = Codec::new()?;
        let decoder = codec.reader();
        let (state, mut updates) = watch::channel(false);
        let request = Start {
            instance: "test".into(),
            selection: 7,
            side: 0,
            width: 1920,
            height: 1080,
        };
        let (exchange, _events, mut replies) = drag::Exchange::channels([0xaa; 6], "desktop");
        let prompts = exchange.prompts.clone();
        let task = tokio::spawn(async move {
            serve(
                ui,
                listener,
                addr.ip(),
                "AA",
                request,
                codec,
                &mut updates,
                exchange,
            )
            .await
        });
        assert!(rx.next_line().await?.unwrap().contains("connecting"));
        let mut phone = TcpStream::connect(addr).await?;
        let hello = phone_frame(IDENTITY, json!({"supportEncrypt":1,"deviceid":"aa"}));
        phone.write_all(&hello).await?;
        let (_, v) = next(&decoder, &mut phone).await?;
        assert_eq!(v, wire::resolution(1920, 1080));
        assert_eq!(next(&decoder, &mut phone).await?.1, wire::layout(0));
        let (k, ping) = next(&decoder, &mut phone).await?;
        assert_eq!(k, PING);
        phone.write_all(&phone_frame(PONG, ping)).await?;
        phone
            .write_all(&phone_frame(SYNC, wire::resolution(1000, 2000)))
            .await?;
        assert!(rx.next_line().await?.unwrap().contains("waiting"));
        let enter = b"{\"action\":\"enter\",\"side\":0,\"fraction\":0.25}\n";
        tx.write_all(enter).await?;
        assert!(timeout(Duration::from_millis(65), decoder.read(&mut phone))
            .await
            .is_err());
        state.send(true)?;
        assert!(rx.next_line().await?.unwrap().contains("ready"));
        tx.write_all(enter).await?;
        assert_eq!(next(&decoder, &mut phone).await?.1, wire::layout(0));
        assert_eq!(
            next(&decoder, &mut phone).await?,
            (ENTER, wire::enter(0, 0.25))
        );
        assert!(rx.next_line().await?.unwrap().contains("entered"));
        // Interleave a fragmented phone header with desktop input.
        let ack = phone_frame(PING, json!({"heartbeat_id":911}));
        phone.write_all(&ack[..9]).await?;
        tx.write_all(b"{\"action\":\"key\",\"vk\":65,\"down\":true}\n")
            .await?;
        assert_eq!(next(&decoder, &mut phone).await?, (INPUT, key(65, true)));
        phone.write_all(&ack[9..]).await?;
        assert_eq!(
            next(&decoder, &mut phone).await?,
            (PONG, json!({"heartbeat_id":911}))
        );
        phone
            .write_all(&phone_frame(ENTER, json!({"pts":[{"x":4,"y":320}]})))
            .await?;
        assert_eq!(next(&decoder, &mut phone).await?, (INPUT, key(65, false)));
        let returned: Value = serde_json::from_str(&rx.next_line().await?.unwrap())?;
        assert_eq!(returned, json!({"event":"returned","fraction":0.16}));
        let report =
            std::env::temp_dir().join(format!("kms-test-{:032x}.json", rand::random::<u128>()));
        for n in 0..4 {
            let id = format!("123456789012345678{n}");
            let ticket = crate::transfers::Ticket::new(&id, "AA", report.clone());
            let g = Gesture::new(ticket.clone());
            assert!(prompts.try_send(g.clone()).is_ok());
            assert!(rx.next_line().await?.unwrap().contains("drag_ready"));
            tx.write_all(
                b"{\"action\":\"drag_enter\",\"id\":\"wrong\",\"side\":0,\"fraction\":0.1}\n",
            )
            .await?;
            tx.write_all(enter).await?;
            let drag = json!({"action":"drag_enter","id":id,"side":0,"fraction":0.33});
            tx.write_all(format!("{drag}\n").as_bytes()).await?;
            assert_eq!(next(&decoder, &mut phone).await?, (SYNC, wire::layout(0)));
            let (kind, body) = next(&decoder, &mut phone).await?;
            assert_eq!(kind, ENTER);
            assert_eq!(body["left_key"], 1);
            assert_eq!(body["pctY"], 0.33);
            assert!(rx.next_line().await?.unwrap().contains("drag_entered"));
            tx.write_all(b"{\"action\":\"key\",\"vk\":65,\"down\":true}\n")
                .await?;
            if n != 1 {
                tx.write_all(b"{\"action\":\"motion\",\"x\":56,\"y\":87}\n")
                    .await?;
                let (kind, body) = next(&decoder, &mut phone).await?;
                assert_eq!(kind, INPUT);
                assert_eq!(body["type"], 2);
                assert_eq!(body["deltaY"], 87);
            }
            assert!(!g.released());
            let end = json!({"action":if n==2{"drag_cancel"}else{"drag_release"},"id":id});
            if n == 3 {
                phone
                    .write_all(&phone_frame(SYNC, wire::resolution(2000, 1000)))
                    .await?;
            } else {
                tx.write_all(format!("{end}\n").as_bytes()).await?;
            }
            assert_eq!(next(&decoder, &mut phone).await?, (INPUT, click(0, false)));
            let event = rx.next_line().await?.unwrap();
            if n == 0 {
                assert!(event.contains("drag_released") && g.released());
                assert!(!g.release() && !ticket.stopped());
            } else {
                assert!(event.contains("drag_closed") && !g.released() && ticket.stopped());
                let reply = replies.recv().await.unwrap().payload_text();
                assert!(reply.contains("drag_finished") && reply.contains(&g.task()));
                if n == 3 {
                    assert!(rx.next_line().await?.unwrap().contains("ready"));
                }
            }
        }
        std::fs::remove_file(report)?;
        state.send(false)?;
        assert!(rx.next_line().await?.unwrap().contains("locked"));
        task.await??;
        assert!(rx.next_line().await?.is_none());
        Ok(())
    })
    .await?
}
