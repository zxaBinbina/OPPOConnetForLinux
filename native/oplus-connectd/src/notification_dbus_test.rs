//! Exercise real Notify/CloseNotification and action/close signals without
//! using a desktop, changing the clipboard or reaching a phone.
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

struct Screensaver(Arc<AtomicBool>);
#[zbus::interface(name = "org.freedesktop.ScreenSaver")]
impl Screensaver {
    fn get_active(&self) -> bool {
        self.0.load(Ordering::SeqCst)
    }
}

struct Toast {
    replace: u32,
    summary: String,
    body: String,
    actions: Vec<String>,
}
struct Server(mpsc::UnboundedSender<Toast>, mpsc::UnboundedSender<u32>);
#[zbus::interface(name = "org.freedesktop.Notifications")]
impl Server {
    #[allow(clippy::too_many_arguments)]
    fn notify(
        &self,
        _app: String,
        replace: u32,
        _icon: String,
        summary: String,
        body: String,
        actions: Vec<String>,
        _hints: HashMap<String, zbus::zvariant::OwnedValue>,
        _timeout: i32,
    ) -> u32 {
        self.0
            .send(Toast {
                replace,
                summary,
                body,
                actions,
            })
            .unwrap();
        45
    }
    fn close_notification(&self, id: u32) -> zbus::fdo::Result<()> {
        if id == 404 {
            return Err(zbus::fdo::Error::Failed("unknown id".to_owned()));
        }
        self.1.send(id).unwrap();
        Ok(())
    }
}

fn incoming(content: &str) -> Event {
    crate::notifications::parse_notification_event(
        &json!({
            "dbs_msg_type":"msg_normal_topic_data",
            "dbs_msg_payload":{"key":"HeySynergy_Notification_Add","value":{
                "key":"test-only","headerView":{"label":"Demo"},
                "contractedChild":{"contractedContent":content, "contractedTitle":"会话"},
                "expandedChild":{"icdfActions":[{"actionId":4,"label":"标为已读"}]}
            }}
        })
        .to_string(),
    )
    .unwrap()
}

#[tokio::test]
async fn isolated_bus_handles_updates_dismissal_and_reselection_without_echoes() {
    let mut daemon = match tokio::process::Command::new("dbus-daemon")
        .args(["--session", "--nofork", "--print-address=1"])
        .kill_on_drop(true)
        .stdout(Stdio::piped())
        .spawn()
    {
        Ok(process) => process,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return,
        Err(e) => panic!("test D-Bus: {e}"),
    };
    let address = BufReader::new(daemon.stdout.take().unwrap())
        .lines()
        .next_line()
        .await
        .unwrap()
        .unwrap();
    let (tx, mut toasts) = mpsc::unbounded_channel();
    let (closed, mut closes) = mpsc::unbounded_channel();
    let flag = Arc::new(AtomicBool::new(false));
    let service = Builder::address(address.as_str())
        .unwrap()
        .name(DESKTOP)
        .unwrap()
        .name(LOCK)
        .unwrap()
        .serve_at(PATH, Server(tx, closed))
        .unwrap()
        .serve_at("/ScreenSaver", Screensaver(flag.clone()))
        .unwrap()
        .build()
        .await
        .unwrap();
    let client = Builder::address(address.as_str())
        .unwrap()
        .build()
        .await
        .unwrap();
    assert!(unlocked(Some(&client)).await);
    assert!(!close(Some(&client), 404).await);
    flag.store(true, Ordering::SeqCst);
    assert!(!unlocked(Some(&client)).await);
    flag.store(false, Ordering::SeqCst);
    let (tx, mut signals) = mpsc::channel(8);
    let reader = tokio::spawn(listen(client.clone(), tx));
    let dir = std::env::temp_dir().join(format!("oppo-notifications-{}", rand::random::<u64>()));
    std::fs::create_dir(&dir).unwrap();
    let peers = crate::peers::Peers::new(dir.clone());
    let a = "021122334455";
    let b = "02FFEEDDCCBB";
    let first = peers
        .register(a, "127.0.0.1".parse().unwrap(), false)
        .unwrap();
    let second = peers
        .register(b, "127.0.0.1".parse().unwrap(), false)
        .unwrap();
    let selection = peers.selected(a).unwrap();
    let (out, mut phone) = mpsc::unbounded_channel();
    let mut worker = Worker {
        calls: Arc::new(AtomicU64::new(0)),
        call_revision: 0,
        peers: peers.clone(),
        device: a.to_owned(),
        scope: peers.sync_scope(a, SyncKind::Notifications).unwrap(),
        dbus: Some(client),
        clipboard: ClipboardBridge::new(),
        rows: vec![],
        out,
        policy: Policy {
            enabled: true,
            hidden: false,
            unlocked: true,
        },
    };
    let snapshot = || -> Value {
        serde_json::from_slice(&std::fs::read(dir.join("oplus-connectd-notifs.json")).unwrap())
            .unwrap()
    };
    let max = Duration::from_secs(3);
    let trigger = |key: String| async {
        service
            .emit_signal(None::<&str>, PATH, DESKTOP, "ActionInvoked", &(45u32, key))
            .await
            .unwrap();
    };
    worker
        .receive(incoming("<img src='test'>"), Instant::now())
        .await;
    let toast = timeout(max, toasts.recv()).await.unwrap().unwrap();
    assert_eq!(toast.replace, 0);
    assert_eq!(toast.summary, "Demo | 会话");
    assert_eq!(toast.body, "&lt;img src='test'&gt;");
    worker.receive(incoming("second"), Instant::now()).await;
    worker.publish();
    let update = timeout(max, toasts.recv()).await.unwrap().unwrap();
    assert_eq!(update.replace, 45);
    assert_eq!(snapshot()[0]["body"], "second");
    assert!(update.actions.contains(&"标为已读".to_owned()));
    assert!(!snapshot().to_string().contains("test-only"));
    let action = |v: Toast| {
        v.actions
            .into_iter()
            .find(|k| k.ends_with(":button:4"))
            .unwrap()
    };
    let old = action(toast);
    // Start listening before issuing a real action. A stale token can always be retried.
    let stale = timeout(max, async {
        loop {
            trigger(old.clone()).await;
            if let Ok(Some(signal)) = timeout(Duration::from_millis(100), signals.recv()).await {
                break signal;
            }
        }
    })
    .await
    .unwrap();
    worker.signal(stale).await;
    assert!(phone.try_recv().is_err());
    trigger(action(update)).await;
    worker
        .signal(timeout(max, signals.recv()).await.unwrap().unwrap())
        .await;
    let (scope, packet) = phone.try_recv().unwrap();
    assert_eq!(scope, worker.scope);
    assert_eq!(packet.key, "HeySynergy_Notification_Action_Clicked");
    assert_eq!(packet.selection, selection);
    assert_eq!(closes.try_recv().unwrap(), 45);
    worker.signal(Signal::Closed(45, 2)).await;
    assert!(phone.try_recv().is_err());
    worker.receive(incoming("third"), Instant::now()).await;
    service
        .emit_signal(
            None::<&str>,
            PATH,
            DESKTOP,
            "NotificationClosed",
            &(45u32, 2u32),
        )
        .await
        .unwrap();
    worker
        .signal(timeout(max, signals.recv()).await.unwrap().unwrap())
        .await;
    assert_eq!(
        phone.try_recv().unwrap().1.key,
        "HeySynergy_Notification_Consumer_Delete"
    );
    assert!(worker.rows.is_empty());
    worker
        .receive(incoming("before sharing"), Instant::now())
        .await;
    let _ = toasts.recv().await.unwrap();
    worker.publish();
    assert_eq!(snapshot().as_array().unwrap().len(), 1);
    worker.suppress_for_sharing().await;
    assert!(worker.rows.is_empty());
    assert_eq!(snapshot(), json!([]));
    assert_eq!(timeout(max, closes.recv()).await.unwrap(), Some(45));
    worker.policy.enabled = true;
    worker.receive(incoming("private"), Instant::now()).await;
    let old = worker.rows[0].token.clone();
    worker.publish();
    assert_eq!(snapshot()[0]["token"], old);
    for on in [false, true] {
        peers.status(
            a,
            crate::device_status::Update {
                switches: Some(json!({"notifications":on})),
                ..Default::default()
            },
        );
        assert!(!worker.current());
        worker.publish();
        assert_eq!(snapshot(), json!([]));
        worker
            .command(
                "notice",
                &json!({"selection":selection,"token":old,"op":"open"}).to_string(),
            )
            .await;
        assert!(phone.try_recv().is_err());
    }
    worker.scope = peers.sync_scope(a, SyncKind::Notifications).unwrap();
    assert!(peers.select(b));
    worker.publish();
    assert_eq!(snapshot(), json!([]));
    assert!(peers.select(a));
    worker
        .command(
            "notice",
            &json!({"selection":selection,"token":old,"op":"open"}).to_string(),
        )
        .await;
    assert!(phone.try_recv().is_err());
    drop((first, second, worker));
    drop(signals);
    timeout(max, reader).await.unwrap().unwrap();
    daemon.kill().await.unwrap();
    std::fs::remove_dir_all(dir).unwrap();
}
