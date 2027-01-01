use super::*;
const OWNER: &str = "021234567890";

fn frame(topic: &str, tag: u32, payload: Value) -> Value {
    json!({"dbs_msg_type":"msg_normal_topic_data","dbs_msg_from_device":OWNER,
        "dbs_msg_topic":{"dbs_topic_name":topic,"dbs_topic_tag":tag},"dbs_msg_payload":payload})
}

fn profile(k: &str, v: &str) -> Value {
    json!({"key":k,"value":v})
}

fn encoded(extra: Value) -> Value {
    let mut profiles = vec![
        profile("Relay_Base_Key_Pkg_Name", "cn.example.reader"),
        profile("Relay_Base_Key_APP_Name", "阅读"),
        profile("Relay_Base_Key_Payload_Type", "2"),
        profile("Relay_Base_Key_AppId", "1008"),
    ];
    profiles.push(extra);
    let mut raw = vec![3, 240, 2, 0, 0, 0, 0];
    raw.extend(serde_json::to_vec(&profiles).unwrap());
    let mut data = STANDARD.encode(raw);
    data.insert(76, '\n');
    data.push('\n');
    json!(data)
}

#[test]
fn android_profile_show_and_hide_are_scoped_to_package_and_connection() {
    let show = frame(
        PC,
        0,
        encoded(profile("Relay_Extend_Key_Icon_Status", "show")),
    );
    let mut queue = Queue::default();
    queue.accept(parse(&show, OWNER).unwrap(), Instant::now());
    assert_eq!(queue.snapshot(29)[0]["title"], "阅读");
    assert_eq!(queue.snapshot(29)[0]["selection"], 29);
    assert!(parse(&show, "021122334455").is_none());
    queue.accept(Event::Hide("cn.example.unrelated".into()), Instant::now());
    assert_eq!(queue.0.len(), 1);
    let hide = frame(
        APP,
        0,
        encoded(profile("Relay_Extend_Key_Icon_Status", "hide")),
    );
    queue.accept(parse(&hide, OWNER).unwrap(), Instant::now());
    assert!(queue.0.is_empty());
    assert!(parse(&frame(APP, 1, show["dbs_msg_payload"].clone()), OWNER).is_none());
    let malformed = encoded(profile("Relay_Base_Key_Pkg_Name", "com.unexpected"));
    assert!(parse(&frame(APP, 0, malformed), OWNER).is_none());
    assert!(parse(&frame(APP, 0, json!("https://example.org")), OWNER).is_none());
}

#[test]
fn scoped_web_origin_only_and_single_use() {
    let data = encoded(profile(
        "Relay_Extend_Key_Extra_Data",
        r#"{"url":"https://example.org:8443/private?token=secret#more"}"#,
    ));
    let wire = frame(APP, 1, data.clone());
    let mut queue = Queue::default();
    queue.accept(parse(&wire, OWNER).unwrap(), Instant::now());
    let view = queue.snapshot(14);
    assert_eq!(view[0]["title"], "https://example.org:8443");
    assert!(!view.to_string().contains("private"));
    assert!(!view.to_string().contains("secret"));
    assert!(parse(&frame("Oplus_PcConnect", 1, data.clone()), OWNER).is_none());
    assert!(parse(&frame(APP, 2, data.clone()), OWNER).is_none());
    let old = view[0]["id"].as_str().unwrap();
    queue.accept(parse(&wire, OWNER).unwrap(), Instant::now());
    assert!(queue.take(&format!("{old} open")).is_none());
    let id = queue.0[0].token.clone();
    assert!(queue.take(&format!("{id} join")).is_none());
    assert!(queue.take(&format!("{id} open")).is_some());
    assert!(queue.take(&format!("{id} open")).is_none());
    for raw in [
        "http://127.1",
        "file:///tmp",
        "https://x.local",
        "hxxps://example.org",
        "https://account@example.com",
        "https://x.example.org\n",
        "https://example.org\\@example.org",
        "https://user:pass@x.test",
        "mailto:a@example.org",
        "https://[::1]",
        "http://localhost",
        "https://x.\u{202e}evil.org",
        "https://router.home.arpa",
        "https://a.local.",
    ] {
        assert!(web_url(raw).is_none(), "unexpected URL");
    }
}

#[test]
fn credentials_do_not_leave_the_ledger_or_survive_lock_or_expiry() {
    let data = frame(
        WIFI,
        0,
        json!([
            {"connect_state":0,"SSID":"ignored"},
            {"connect_state":1,"SSID":"\"手机网络\"","presharedKey":"\"not-published\""}
        ]),
    );
    let mut queue = Queue::default();
    queue.accept(parse(&data, OWNER).unwrap(), Instant::now());
    let view = queue.snapshot(15);
    assert_eq!(view[0]["title"], "手机网络");
    assert!(!view.to_string().contains("not-published"));
    queue.prune(false);
    assert!(queue.0.is_empty());
    queue.accept(parse(&data, OWNER).unwrap(), Instant::now() - TTL);
    assert!(queue.0.is_empty());
    queue.accept(parse(&data, OWNER).unwrap(), Instant::now());
    queue.accept(
        parse(&frame(WIFI, 0, json!({"connect_state":0})), OWNER).unwrap(),
        Instant::now(),
    );
    assert!(queue.0.is_empty());
    for bad in [
        json!({"ssid":"open"}),
        json!({"ssid":"x","password":"short"}),
        json!({"ssid":"abc\u{202e}x","password":"12345678"}),
        json!([{"connect_state":1},{"connect_state":1}]),
    ] {
        assert!(parse(&frame(WIFI, 0, bad), OWNER).is_none());
    }
}

#[test]
fn route_only_exact_private_topics_and_subscribe_to_app_data() {
    assert!(envelope(&frame(PC, 0, json!(null)).to_string()).is_some());
    assert!(envelope(
        &frame(WIFI, 0, json!(null))
            .to_string()
            .replace("NetShare", "NetShar\\u0065")
    )
    .is_some());
    assert!(envelope(&frame("Oplus_MacConnect", 0, json!(WIFI)).to_string()).is_none());
    let sync =
        crate::databus::DataBusMsg::build_topic_sync([1; 6], [2; 6], crate::DESKTOP_TOPICS, 9);
    let root: Value = serde_json::from_str(&sync.payload_text()).unwrap();
    let tags = |role: &str| {
        root["dbs_msg_payload"][role]
            .as_array()
            .unwrap()
            .iter()
            .filter(|t| t["dbs_topic_name"] == APP)
            .map(|t| t["dbs_topic_tag"].as_u64().unwrap())
            .collect::<Vec<_>>()
    };
    assert_eq!(tags("sub"), [0, 1]);
    assert_eq!(tags("pub"), [0]);
}
