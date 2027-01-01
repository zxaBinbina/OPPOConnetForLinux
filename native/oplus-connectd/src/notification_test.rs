use super::*;
use crate::notifications::parse_notification_event;

fn event(topic: &str, k: &str, data: Value) -> Option<Event> {
    parse_notification_event(
        &json!({
            "dbs_msg_type":"msg_normal_topic_data",
            "dbs_msg_topic":{"dbs_topic_name":topic},
            "dbs_msg_payload":json!({"key":k,"value":data.to_string()}).to_string()
        })
        .to_string(),
    )
}

fn policy() -> Policy {
    Policy::from_settings(&Value::Null, false, true)
}

#[test]
fn incoming_call_only_accepts_current_phone_templates_and_hangup() {
    let payload = json!({"id":"c42","callerDisplayName":"测试线路","callState":4,"number":"+123456",
        "sms_reply_list":json!(["开会中，稍后回电","", "会后联系","开会中，稍后回电"]).to_string()});
    let ev = event(TOPIC_MAC, "incallui_info", payload.clone()).unwrap();
    let mut row = Row::new(1, ev);
    let snapshot = row.snapshot(4, policy(), true);
    assert_eq!(
        snapshot["templates"],
        json!(["开会中，稍后回电", "会后联系"])
    );
    assert!(snapshot["title"].as_str().unwrap().contains("测试线路"));
    assert!(row.action(4, policy(), true, "sms", "other").is_none());
    assert!(row.action(4, policy(), true, "sms", "2").is_none());
    assert!(row.action(4, policy(), false, "sms", "0").is_none());
    assert!(row.action(4, policy(), false, "decline", "").is_none());
    for (op, arg, t, msg) in [("decline", "", 1, ""), ("sms", "1", 2, "会后联系")] {
        let Some(Effect::Send(packet)) = row.action(4, policy(), true, op, arg) else {
            panic!()
        };
        assert_eq!(
            (packet.key, packet.topic, packet.selection),
            ("incallui_reply", TOPIC_MAC, 4)
        );
        assert_eq!(
            packet.value,
            json!({"id":"c42","number":"+123456","actionType":t,"msg":msg})
        );
    }
    row.received -= RING;
    assert!(row.action(4, policy(), true, "decline", "").is_none());
    let mut call = payload.clone();
    call["have_active_call"] = json!(true);
    let row = Row::new(1, event(TOPIC_MAC, "incallui_info", call).unwrap());
    assert!(row.action(4, policy(), true, "decline", "").is_none());
    for state in [3, 10] {
        let mut call = payload.clone();
        call["callState"] = json!(state);
        let row = Row::new(1, event(TOPIC_MAC, "incallui_info", call).unwrap());
        assert!(row.action(4, policy(), true, "sms", "0").is_none());
    }
    assert!(event("Other", "incallui_info", payload).is_none());
}

#[test]
fn otp_never_appears_in_the_snapshot_and_expires() {
    let payload =
        json!({"verification_code":"349250","sms_content":"SMS content","message_title":"TEST"});
    let mut row = Row::new(
        7,
        event(TOPIC_MAC, "VerificationCode", payload.clone()).unwrap(),
    );
    let state = row.snapshot(4, policy(), true);
    assert!(state["copy"].as_bool().unwrap());
    for secret in ["349250", "SMS content", "TEST"] {
        assert!(!state.to_string().contains(secret));
    }
    let Some(Effect::Copy(code, msg)) = row.action(4, policy(), true, "copy", "") else {
        panic!()
    };
    assert_eq!(code, "349250");
    assert_eq!(msg.value, payload);
    let locked = Policy::from_settings(&Value::Null, false, false);
    assert!(row.action(4, locked, true, "copy", "").is_none());
    row.received -= CODE;
    assert!(row.action(4, policy(), true, "copy", "").is_none());
    for v in ["", "123\n456", "../../test"] {
        assert!(event(TOPIC_MAC, "VerificationCode", json!({"code":v})).is_none());
    }
}

#[test]
fn inline_action_must_be_offered_by_the_same_notification() {
    let payload = json!({"key":"privateKey","contractedChild":{"contractedContent":"privateText",
        "contractedTitle":"privateTitle"},"headerView":{"label":"App"},
        "expandedChild":{"icdfActions":[
        {"notificationKey":"other","actionId":8,"label":"ignore"},
        {"notificationKey":"privateKey","actionId":0,"label":"已读"},
        {"notificationKey":"privateKey","actionId":1,"label":"回复","smartReply":true}]}});
    let mut row = Row::new(
        99,
        event(
            TOPIC_NOTIF_SUB,
            "HeySynergy_Notification_Add",
            payload.clone(),
        )
        .unwrap(),
    );
    let view = row.snapshot(7, policy(), true);
    assert_eq!(view["actions"], json!([{"id":"0","label":"已读"}]));
    assert_eq!(view["reply"], true);
    assert!(row.action(7, policy(), true, "button", "8").is_none());
    assert!(row.action(7, policy(), true, "button", "1").is_none());
    assert!(row.action(7, policy(), true, "button", "0").is_some());
    assert!(row
        .action(7, policy(), true, "reply", "a\ncommand")
        .is_none());
    let Some(Effect::Send(reply)) = row.action(7, policy(), true, "reply", "完成") else {
        panic!()
    };
    assert_eq!(reply.key, "HeySynergy_Notification_Reply_Message");
    assert_eq!(
        serde_json::from_str::<Value>(reply.value.as_str().unwrap()).unwrap(),
        json!({"notificationKey":"privateKey","replyContent":"完成"})
    );
    for settings in [
        json!({"castScreenSettingMap":{"linux":{"isHideNotifications":true}}}),
        json!({"castScreenSettingMap":{"linux":{"peerNoticeOn":false},"z":{"peerNoticeOn":true}}}),
    ] {
        let masked = Policy::from_settings(&settings, false, true);
        assert!(row.action(7, masked, true, "reply", "确认").is_none());
        if masked.hidden {
            assert!(!row
                .snapshot(7, masked, true)
                .to_string()
                .contains("private"));
        }
    }
    assert!(!Policy::from_settings(&Value::Null, true, true).enabled);
    row.acted = true;
    assert!(row.action(7, policy(), true, "button", "0").is_none());
    let mut no_actions = payload;
    no_actions["expandedChild"] = Value::Null;
    let row = Row::new(
        99,
        event(TOPIC_NOTIF_SUB, "HeySynergy_Notification_Add", no_actions).unwrap(),
    );
    assert!(row.action(7, policy(), true, "reply", "测试").is_none());
}
