use super::*;
use std::sync::atomic::Ordering;

const ID: &str = "AABBCCDDEEFF";
const PC: [u8; 6] = [2, 0, 1, 1, 1, 1];
const PHONE: [u8; 6] = [170, 187, 204, 221, 238, 255];
const PATH: &str = "/storage/emulated/0/Download/照片.jpg";

fn row() -> Value {
    json!({"fileName":"照片.jpg","filePath":PATH,"fileUri":"content://example/2","fileSize":17})
}

fn frame(api: &str, serial: u64, items: Value) -> DataBusMsg {
    let payload = json!({"api":api,"body":{"fileList":items}});
    DataBusMsg::build_dbs(
        PHONE,
        PC,
        serial,
        json!({
        "dbs_msg_type":"msg_normal_topic_data","dbs_msg_topic":{"dbs_topic_name":"Oplus_MacConnect","dbs_topic_tag":0},
        "dbs_msg_from_device":ID,"dbs_msg_id":format!("file-{serial}"),"dbs_msg_payload":payload.to_string()}),
    )
}

fn notice(api: &str, seq: u64) -> Notice {
    let msg = frame(api, seq, json!([row()]));
    parse(&msg, ID, PC, &msg.payload_text()).unwrap()
}

#[test]
fn accepts_both_pc_synergy_messages_without_exporting_content_uris() {
    for api in [ADD, START] {
        let msg = frame(api, 41, json!([row()]));
        let text = msg.payload_text();
        assert!(private(&text));
        assert!(parse(&msg, ID, PHONE, &text).is_none());
        assert!(parse(&msg, "AABBCCDDEE00", PC, &text).is_none());
        let event = parse(&msg, ID, PC, &text).unwrap();
        assert_eq!(event.start, api == START);
        assert_eq!(
            serde_json::to_value(event.files).unwrap(),
            json!([{"uri":PATH,"name":"照片.jpg","size":17}])
        );
    }
    assert!(!private(
        &frame("file.path.list", 42, json!([])).payload_text()
    ));
    for (key, value) in [
        ("deviceId", json!("AABBCCDDEE00")),
        ("fileSize", json!(-4)),
        ("fileSize", json!("17")),
        ("filePath", json!("content://media/7")),
        (
            "filePath",
            json!("/storage/emulated/0/Android/data/x/照片.jpg"),
        ),
        ("filePath", json!("/storage/emulated/0/../照片.jpg")),
        ("fileName", json!("different.jpg")),
        ("filePath", Value::Null),
    ] {
        let mut item = row();
        item[key] = value;
        let msg = frame(START, 51, json!([item]));
        assert!(parse(&msg, ID, PC, &msg.payload_text()).is_none());
    }
    for rows in [json!([]), json!([row(), row()]), json!(vec![row(); 17])] {
        let msg = frame(START, 53, rows);
        assert!(parse(&msg, ID, PC, &msg.payload_text()).is_none());
    }
}

#[tokio::test]
async fn only_a_released_outward_gesture_and_current_manifest_allow_review() {
    let Some((mut daemon, _server, bus, lock)) = crate::test_desktop::isolated().await else {
        return;
    };
    let dir = std::env::temp_dir().join(format!("oppo-cast-files-{}", rand::random::<u64>()));
    std::fs::create_dir(&dir).unwrap();
    let peers = Peers::new(dir.clone());
    let _phone = peers
        .register(ID, "127.0.0.1".parse().unwrap(), false)
        .unwrap();
    let view = Window {
        instance: "00123456abcdef12".into(),
        selection: peers.selected(ID).unwrap(),
    };
    let mut inbox = Inbox::default();
    for boundary in [false, true] {
        inbox.press(ID, &peers, Some(view.clone()));
        inbox.release(boundary);
        assert!(!inbox.active(), "short releases must end the gesture");
    }
    let read = || -> Value {
        serde_json::from_slice(&std::fs::read(dir.join(SNAPSHOT)).unwrap()).unwrap()
    };
    inbox.apply(notice(START, 1), ID, &peers, || panic!());
    for seq in 2..11 {
        inbox.press(ID, &peers, Some(view.clone()));
        inbox.gesture.as_mut().unwrap().began -= Duration::from_secs(1);
        inbox.apply(notice(START, 1), ID, &peers, || panic!());
        inbox.apply(notice(ADD, seq + 100), ID, &peers, || panic!());
        inbox.release(false);
        inbox.sync(ID, &peers, Some(view.clone()));
        assert_eq!(read(), json!({}));
        if seq == 2 {
            inbox.apply(notice(START, seq), ID, &peers, || panic!());
            inbox.sync(ID, &peers, Some(view.clone()));
            assert_eq!(read(), json!({}));
            continue;
        }
        inbox.release(true);
        assert_eq!(read(), json!({}));
        let (_tx, rx) = watch::channel(Some(bus.clone()));
        inbox.apply(notice(START, seq), ID, &peers, || rx);
        inbox.sync(ID, &peers, Some(view.clone()));
        let before = read();
        assert_eq!(before["approved"], false);
        assert_eq!(before["files"][0]["uri"], PATH);
        let token = before["token"].as_str().unwrap();
        let accept = format!("{token} accept 0");
        inbox.answer(ID, &peers, "wrong accept 0").await;
        assert_eq!(read(), before);
        match seq {
            3 => {
                inbox.answer(ID, &peers, &accept).await;
                let approved = read();
                assert_eq!(approved["approved"], true);
                assert_eq!(approved["files"], before["files"]);
                inbox.answer(ID, &peers, &accept).await;
                assert_eq!(read(), approved);
                inbox.clear(ID, &peers);
            }
            4 => {
                inbox
                    .answer(ID, &peers, &format!("{token} dismiss 0"))
                    .await
            }
            5 => {
                lock.store(true, Ordering::SeqCst);
                inbox.answer(ID, &peers, &accept).await;
                lock.store(false, Ordering::SeqCst);
            }
            6 => inbox.sync(ID, &peers, None),
            7 => {
                let mut replaced = notice(ADD, 1000);
                replaced.files[0].size = 1000;
                inbox.apply(replaced, ID, &peers, || panic!());
            }
            8 => {
                inbox
                    .gesture
                    .as_mut()
                    .unwrap()
                    .review
                    .as_mut()
                    .unwrap()
                    .deadline -= REVIEW;
                inbox.answer(ID, &peers, &accept).await;
            }
            9 => inbox.sync(
                ID,
                &peers,
                Some(Window {
                    instance: "another".into(),
                    ..view.clone()
                }),
            ),
            _ => inbox.press(ID, &peers, None),
        }
        assert_eq!(read(), json!({}));
    }
    drop(_phone);
    std::fs::remove_dir_all(dir).unwrap();
    daemon.kill().await.unwrap();
}
