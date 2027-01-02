use super::*;
use std::{
    process::Stdio,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
};
use tokio::io::{AsyncBufReadExt, BufReader};
use zbus::connection::Builder;

const PHONE: [u8; 6] = [2, 3, 4, 5, 6, 7];
const ID: &str = "020304050607";
const PC: [u8; 6] = [3, 3, 4, 5, 6, 7];

fn packet(verb: &str, mut body: Value) -> DataBusMsg {
    body["deviceId"] = json!(ID);
    DataBusMsg::build_mac_topic_data(PHONE, PC, verb, &body.to_string(), 100)
}

fn mode(msg: &DataBusMsg) -> Option<Mode> {
    parse(msg, ID, PC, &msg.payload_text()).map(|v| v.0)
}

#[test]
fn recognizes_all_five_modes_and_only_the_authenticated_sender() {
    for (code, want) in [("0", Mode::Phone), ("1", Mode::Game)] {
        let msg = packet(
            "phone_start_mirror",
            json!({"phoneStartMirror":true,"phoneCastMode":code}),
        );
        assert_eq!(mode(&msg), Some(want));
    }
    for (code, want) in [(0, Mode::Keyboard), (1, Mode::Extend), (2, Mode::Mirror)] {
        let mut msg = packet("screen_synergy", json!({"screenShareMode":code}));
        assert_eq!(mode(&msg), Some(want));
        msg.msg_type = DataBusMsg::MSG_TYPE_DBS_BROADCAST;
        assert_eq!(mode(&msg), Some(want));
        msg.original_addr = PC;
        assert_eq!(mode(&msg), None);
    }
    for data in [
        json!({"screenShareMode":"2"}),
        json!({"screenShareMode":1,"screenShareSeize":true}),
        json!({"screenShareMode":3}),
        json!({"screenShareMode":-1}),
        json!({"screenShareMode":false}),
    ] {
        assert_eq!(mode(&packet("screen_synergy", data)), None);
    }
    for data in [
        json!({"phoneStartMirror":false,"phoneCastMode":"0"}),
        json!({"phoneCastMode":"0"}),
        json!({"phoneStartMirror":true,"phoneCastMode":"2"}),
        json!({"phoneStartMirror":true,"phoneCastMode":0}),
    ] {
        assert_eq!(mode(&packet("phone_start_mirror", data)), None);
    }
    let msg = packet("screen_synergy", json!({"screenShareMode":2}));
    for (k, v) in [
        ("dbs_msg_type", json!("msg_topic_sync")),
        (
            "dbs_msg_topic",
            json!({"dbs_topic_name":"Oplus_ExpandCast"}),
        ),
        ("dbs_msg_from_device", json!("020304050608")),
        ("dbs_msg_from_device", Value::Null),
        ("dbs_msg_to_device", json!("020304050608")),
        (
            "dbs_msg_payload",
            json!({"key":"screen_synergy","value":{"deviceId":"020304050608","screenShareMode":2}}),
        ),
    ] {
        let mut data: Value = serde_json::from_slice(&msg.payload).unwrap();
        data[k] = v;
        assert!(parse(&msg, ID, PC, &data.to_string()).is_none());
    }
    assert!(parse(&msg, ID, PHONE, &msg.payload_text()).is_none());
}

#[test]
fn approval_cannot_switch_modes_run_another_command_or_change_primary() {
    let commands = [
        (
            Mode::Phone,
            r#"cast {"selection":3,"cid":0,"app":"","game":false}"#,
        ),
        (
            Mode::Game,
            r#"cast {"selection":3,"cid":0,"app":"","game":true}"#,
        ),
        (Mode::Keyboard, r#"kms {"selection":3}"#),
        (
            Mode::Extend,
            r#"expand start {"selection":3,"primary":false,"mode":1}"#,
        ),
        (
            Mode::Mirror,
            r#"expand start {"selection":3,"primary":false,"mode":2}"#,
        ),
    ];
    for (m, cmd) in commands {
        for (candidate, _) in commands {
            assert_eq!(candidate.matches(cmd, 3), candidate == m);
            assert!(!candidate.matches(cmd, 4));
        }
        for cmd in [
            "disconnect",
            "account",
            "expand start 2",
            "cast stop",
            "kms null",
            r#"cast {"selection":3,"cid":0,"app":"","game":true,"adb_both":true}"#,
            r#"cast {"selection":3,"cid":1,"app":"com.example.a","game":false}"#,
            r#"expand start {"selection":3,"primary":true,"mode":1}"#,
        ] {
            assert!(!m.matches(cmd, 3));
        }
    }
}

struct ScreenLock(Arc<AtomicBool>);
#[zbus::interface(name = "org.freedesktop.ScreenSaver")]
impl ScreenLock {
    fn get_active(&self) -> bool {
        self.0.load(Ordering::SeqCst)
    }
}

#[tokio::test]
async fn desktop_consent_expires_on_lock_switch_timeout_or_use() {
    let mut daemon = match tokio::process::Command::new("dbus-daemon")
        .args(["--session", "--nofork", "--print-address=1"])
        .kill_on_drop(true)
        .stdout(Stdio::piped())
        .spawn()
    {
        Ok(child) => child,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return,
        Err(e) => panic!("test D-Bus: {e}"),
    };
    let addr = BufReader::new(daemon.stdout.take().unwrap())
        .lines()
        .next_line()
        .await
        .unwrap()
        .unwrap();
    let flag = Arc::new(AtomicBool::new(false));
    let _server = Builder::address(addr.as_str())
        .unwrap()
        .name("org.freedesktop.ScreenSaver")
        .unwrap()
        .serve_at("/ScreenSaver", ScreenLock(flag.clone()))
        .unwrap()
        .build()
        .await
        .unwrap();
    let bus = Builder::address(addr.as_str())
        .unwrap()
        .build()
        .await
        .unwrap();
    let dir = std::env::temp_dir().join(format!("oppo-screen-{}", rand::random::<u64>()));
    std::fs::create_dir(&dir).unwrap();
    let peers = Peers::new(dir.clone());
    let ip = "127.0.0.1".parse().unwrap();
    let _phone = peers.register(ID, ip, false).unwrap();
    let _other = peers.register("020304050608", ip, false).unwrap();
    let sel = peers.selected(ID);
    let mut inbox = Inbox::default();
    let read = || -> Value {
        serde_json::from_slice(&std::fs::read(dir.join(SNAPSHOT)).unwrap()).unwrap()
    };
    inbox.offer(
        1,
        Mode::Mirror,
        "background".into(),
        None,
        false,
        || panic!(),
    );
    inbox.offer(
        2,
        Mode::Mirror,
        "background".into(),
        sel,
        false,
        || panic!(),
    );
    inbox.offer(1, Mode::Mirror, "replay".into(), sel, false, || panic!());
    inbox.offer(3, Mode::Mirror, "busy".into(), sel, true, || panic!());
    assert!(inbox.pending.is_none());
    for seq in 4..=10 {
        let (tx, mut rx) = watch::channel(None);
        tokio::spawn(monitor(tx, bus.clone()));
        inbox.offer(seq, Mode::Mirror, format!("test-{seq}"), sel, false, || {
            rx.clone()
        });
        tokio::time::timeout(Duration::from_secs(2), rx.changed())
            .await
            .unwrap()
            .unwrap();
        assert!(!inbox.sync(ID, &peers, false));
        let item = read();
        assert_eq!(item["mode"], "mirror");
        let token = item["token"].as_str().unwrap();
        let cmd = format!(
            "expand start {}",
            json!({"selection":sel,"mode":2,"primary":false})
        );
        let action = format!("{token} {cmd}");
        assert!(inbox
            .resolve("wrong dismiss", ID, &peers, false)
            .await
            .is_none());
        assert!(inbox
            .resolve(&format!("{token} disconnect"), ID, &peers, false)
            .await
            .is_none());
        assert_eq!(item, read());
        match seq {
            4 => {
                assert_eq!(
                    inbox.resolve(&action, ID, &peers, false).await,
                    Some(cmd.as_str())
                );
                assert!(inbox.resolve(&action, ID, &peers, false).await.is_none());
                assert!(!inbox.sync(ID, &peers, false));
            }
            5 => {
                assert!(inbox
                    .resolve(&format!("{token} dismiss"), ID, &peers, false)
                    .await
                    .is_none());
                assert!(inbox.sync(ID, &peers, false));
                assert!(!inbox.sync(ID, &peers, false));
            }
            6 => {
                inbox.pending.as_mut().unwrap().since -= TTL;
                assert!(inbox.resolve(&action, ID, &peers, false).await.is_none());
                assert!(inbox.sync(ID, &peers, false));
            }
            7 => {
                flag.store(true, Ordering::SeqCst);
                assert!(inbox.resolve(&action, ID, &peers, false).await.is_none());
                assert!(inbox.sync(ID, &peers, false));
                flag.store(false, Ordering::SeqCst);
            }
            8 => {
                flag.store(true, Ordering::SeqCst);
                assert!(tokio::time::timeout(Duration::from_secs(2), rx.changed())
                    .await
                    .unwrap()
                    .is_err());
                assert!(inbox.sync(ID, &peers, false));
                flag.store(false, Ordering::SeqCst);
            }
            9 => assert!(!inbox.sync(ID, &peers, true)),
            _ => {
                peers.select("020304050608");
                peers.select(ID);
                assert!(inbox.resolve(&action, ID, &peers, false).await.is_none());
                assert!(!inbox.sync(ID, &peers, false));
            }
        }
        assert_eq!(read(), json!({}));
    }
    let msg = cancel(PHONE);
    let outer: Value = serde_json::from_slice(&msg.payload).unwrap();
    let payload: Value = serde_json::from_str(outer["dbs_msg_payload"].as_str().unwrap()).unwrap();
    assert_eq!(payload["key"], "screen_share_cancel");
    assert_eq!(payload["value"], r#"{"mode":2}"#);
    drop(_phone);
    drop(_other);
    std::fs::remove_dir_all(dir).unwrap();
    daemon.kill().await.unwrap();
}
