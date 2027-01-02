//! Exercise the real control state machine, the TLS listener and the USB
//! reverse lease entirely inside a private fixture. No phone / ADB required.
use super::*;
use crate::oshare_transfer::{
    download_test::isolated_transfer, https_download_file, https_get_bytes, transfer_identity,
};
use futures_util::{SinkExt, StreamExt};
use std::fs;
use std::os::unix::fs::PermissionsExt;
use tokio::net::TcpStream;
use tokio_rustls::TlsConnector;
use tokio_tungstenite::tungstenite::Message;

const DEVICE: &str = "02112233AABB";
const LOCAL: &str = "127.0.0.1";

fn setup() -> Result<OShareRouter> {
    let mut router = OShareRouter::default();
    router.register_service("app:oshare.mac.agent", &[10, 11], &[104, 110]);
    router.peer_device_id = DEVICE.into();
    router.peer_address = Some(LOCAL.parse()?);
    router.management_check = ManagementCheck::Ready;
    let adb = crate::paths::runtime_file("mock-adb");
    fs::write(
        &adb,
        r#"#!/bin/sh
cd "$(dirname "$0")" || exit 1
echo "$@" >>calls
case "$*" in
"-s synthetic reverse --no-rebind tcp:"*) test "$5" = "$6" && echo "UsbFfs $5 $6" >mapping ;;
"-s synthetic reverse --list") cat mapping ;;
"-s synthetic reverse --remove tcp:"*) grep -q "^UsbFfs $5 $5$" mapping && : >mapping ;;
*) exit 1 ;;
esac
"#,
    )?;
    fs::set_permissions(&adb, fs::Permissions::from_mode(0o700))?;
    let link = crate::usb::Link::mock_upload(adb);
    link.bind(DEVICE)?;
    router.usb = Some(Arc::new(link));
    Ok(router)
}

fn request(op: &str, index: u8, path: &str, target: &str) -> Request {
    Request {
        id: format!("20000000000000000{index:02}"),
        device: DEVICE.into(),
        op: op.into(),
        path: crate::paths::runtime_file(path)
            .to_string_lossy()
            .into_owned(),
        target: target.into(),
        folder: false,
        verify_adb: false,
        edit_guard: None,
    }
}

fn state(ticket: &Ticket) -> Result<Value> {
    let path = crate::paths::runtime_file(&format!("transfer-{}.json", ticket.id()));
    Ok(serde_json::from_slice::<Value>(&fs::read(path)?)?["state"].clone())
}

async fn begin(r: &mut OShareRouter, q: &Request) -> Result<(Ticket, Value)> {
    let t = r.transfers.register(q, DEVICE)?;
    let frame = r
        .start_transfer(q, &t, "Linux", LOCAL.parse()?, LOCAL)
        .await?
        .unwrap();
    let req: Value = serde_json::from_slice(&frame)?;
    assert_eq!(req["api"], "app.permissions");
    assert_eq!(
        req["body"],
        json!({"type":3,"permissions":3,"deviceId":DEVICE})
    );
    assert!(r.begin_push(q, &t, "Linux", LOCAL.parse()?, LOCAL).is_err());
    Ok((t, req))
}
fn reply(q: &Value, result: Value) -> Value {
    json!({"api":q["api"],"sessionId":q["sessionId"],"statusCode":0,"result":result})
}
fn receive(r: &mut OShareRouter, data: &Value) -> Vec<Vec<u8>> {
    r.handle_data(10, data.to_string().as_bytes())
}
fn next(r: &mut OShareRouter, q: &Value, v: i64) -> Result<Value> {
    let response = reply(q, json!({"result":v}));
    let frames = receive(r, &response);
    assert_eq!(frames.len(), 1);
    let out: Value = serde_json::from_slice(&frames[0])?;
    assert_ne!(q["sessionId"], out["sessionId"]);
    assert!(receive(r, &response).is_empty());
    Ok(out)
}

async fn authorize(r: &mut OShareRouter, q: &Request) -> Result<(Ticket, u16)> {
    let (t, data) = begin(r, q).await?;
    let cross = next(r, &data, 3)?;
    assert_eq!(
        cross["body"],
        json!({"type":4,"permissions":1,"deviceId":DEVICE})
    );
    let cap = next(r, &cross, 1)?;
    assert_eq!(cap["api"], "init.capability.sync");
    assert_eq!(cap["body"]["fileMgrVersion"], 2000);
    assert!(r.preparing.is_empty());
    assert!(receive(r, &reply(&cap, json!({}))).is_empty());
    let (ticket, job) = r.preparing.join_next().await.unwrap()?;
    assert_eq!(ticket.id(), t.id());
    let start: Value = serde_json::from_slice(&job?)?;
    assert_eq!(start["api"], "websocket.request");
    assert_eq!(start["body"]["method"], "serverstart");
    assert_eq!(start["body"]["ip"], LOCAL);
    assert!(r.init_info.is_none());
    Ok((t, start["body"]["port"].as_u64().unwrap().try_into()?))
}

fn bind_editor_copy(q: &mut Request, selection: u64) -> Result<()> {
    use std::os::unix::fs::MetadataExt;
    let st = fs::symlink_metadata(&q.path)?;
    q.edit_guard = Some(serde_json::from_value(json!({
        "selection":selection, "dev":st.dev(), "ino":st.ino(), "size":st.len(),
        "ctime":[st.ctime(),st.ctime_nsec()], "mtime":[st.mtime(),st.mtime_nsec()]
    }))?);
    Ok(())
}

#[tokio::test]
async fn paste_folder_matches_the_reviewed_directory_and_epoch() {
    isolated_transfer(
        "oshare::push::tests::paste_folder_matches_the_reviewed_directory_and_epoch".into(),
        async {
            use std::os::unix::fs::MetadataExt;
            let mut r = setup()?;
            let folder = crate::paths::runtime_file("照片");
            fs::create_dir_all(folder.join("空"))?;
            fs::write(folder.join("image.jpg"), b"test")?;
            let st = fs::symlink_metadata(&folder)?;
            let raw = json!({
                "op": "push", "id": "2000000000000000001", "device": DEVICE, "path": folder,
                "target": "/storage/emulated/0",
                "source_guard": {
                    "selection":7, "dev":st.dev(), "ino":st.ino(), "size":st.len(),
                    "ctime":[st.ctime(),st.ctime_nsec()], "mtime":[st.mtime(),st.mtime_nsec()],
                    "upload_folder":true
                }
            });
            let q: Request = serde_json::from_value(raw)?;
            let (ticket, _) = authorize(&mut r, &q).await?;
            assert!(ticket.accepts_selection(Some(7)));
            assert_eq!(r.transfers.stale_edits(Some(8)), vec![ticket.id()]);
            ticket.check_edit_source(&st)?;
            fs::rename(&folder, crate::paths::runtime_file("old"))?;
            fs::create_dir(&folder)?;
            assert!(ticket.check_edit_source(&fs::symlink_metadata(folder)?).is_err());
            r.fail_transfer(&ticket).await;
            Ok(())
        },
    )
    .await;
}

#[tokio::test]
async fn reviewed_clipboard_file_cannot_be_replaced_during_permission_check() {
    isolated_transfer(
        "oshare::push::tests::reviewed_clipboard_file_cannot_be_replaced_during_permission_check".into(),
        async {
            use std::os::unix::fs::MetadataExt;
            let mut r = setup()?;
            let mut q = request("push", 1, "paste", "/storage/emulated/0/Documents");
            fs::write(&q.path, b"approved")?;
            let st = fs::symlink_metadata(&q.path)?;
            let binding = json!({
                "selection":8, "dev":st.dev(), "ino":st.ino(), "size":st.len(),
                "ctime":[st.ctime(),st.ctime_nsec()], "mtime":[st.mtime(),st.mtime_nsec()],
                "upload_folder":false
            });
            q.edit_guard = Some(serde_json::from_value(binding)?);
            assert!(Request { op:"put".into(), ..q.clone() }.validate(DEVICE).is_ok());
            for op in ["push_edit", "put_edit", "get"] {
                assert!(Request { op: op.into(), ..q.clone() }.validate(DEVICE).is_err());
            }
            let (t, ask) = begin(&mut r, &q).await?;
            assert!(t.accepts_selection(Some(8)));
            assert!(!t.accepts_selection(Some(9)));
            t.check_edit_source(&st)?;
            let replacement = crate::paths::runtime_file("other");
            fs::write(&replacement, b"replaced")?;
            fs::rename(&replacement, &q.path)?;
            let cross = next(&mut r, &ask, 3)?;
            let cap = next(&mut r, &cross, 1)?;
            assert!(receive(&mut r, &reply(&cap, json!({}))).is_empty());
            let (ticket, prepared) = r.preparing.join_next().await.unwrap()?;
            assert!(prepared.is_err());
            r.fail_transfer(&ticket).await;
            Ok(())
        },
    ).await;
}

#[tokio::test]
async fn guarded_edit_rechecks_the_same_copy_after_async_permission_reply() {
    isolated_transfer(
        "oshare::push::tests::guarded_edit_rechecks_the_same_copy_after_async_permission_reply".into(),
        async {
            let mut r = setup()?;
            let mut q = request("push_edit", 1, "copy", "/storage/emulated/0/报告.txt");
            fs::write(&q.path, b"confirmed")?;
            bind_editor_copy(&mut q, 8)?;
            for op in ["push", "put", "get", "get_album"] {
                assert!(Request { op: op.into(), ..q.clone() }.validate(DEVICE).is_err());
            }
            let (t, ask) = begin(&mut r, &q).await?;
            assert!(t.accepts_selection(Some(8)) && r.transfers.stale_edits(Some(8)).is_empty());
            assert_eq!(r.transfers.stale_edits(Some(9)), vec![t.id()]);
            assert!(!t.accepts_selection(None));
            t.check_edit_source(&fs::symlink_metadata(&q.path)?)?;
            let replacement = crate::paths::runtime_file("other");
            fs::write(&replacement, b"different")?;
            fs::rename(&replacement, &q.path)?;
            let cross = next(&mut r, &ask, 3)?;
            let cap = next(&mut r, &cross, 1)?;
            assert!(receive(&mut r, &reply(&cap, json!({}))).is_empty());
            let (ticket, prepared) = r.preparing.join_next().await.unwrap()?;
            assert!(prepared.is_err());
            r.fail_transfer(&ticket).await;
            assert_eq!(state(&t)?, "failed");
            assert!(r.transfers.stale_edits(None).is_empty());
            Ok(())
        },
    ).await;
}

#[tokio::test]
async fn independent_push_denial_replay_and_cancel() {
    isolated_transfer(
        "oshare::push::tests::independent_push_denial_replay_and_cancel".into(),
        async {
            let mut r = setup()?;
            for target in [
                "/storage/emulated/0/../secret",
                "/storage/emulated/0/Android/Data/x",
                "/data/tmp",
                "/storage/emulated/0//a",
                "/storage/emulated/10/a",
            ] {
                for op in ["push", "push_edit"] {
                    assert!(request(op, 1, "input", target).validate(DEVICE).is_err());
                }
            }
            let q = request("push", 1, "input", "");
            let (t, first) = begin(&mut r, &q).await?;
            let good = reply(&first, json!({"result":3}));
            assert!(r.handle_data(11, good.to_string().as_bytes()).is_empty());
            for key in ["api", "sessionId"] {
                let mut bad = good.clone();
                bad[key] = json!("other");
                assert!(receive(&mut r, &bad).is_empty());
            }
            let cross = next(&mut r, &first, 3)?;
            assert!(receive(&mut r, &reply(&cross, json!({"result":0}))).is_empty());
            assert_eq!(state(&t)?, "rejected");
            assert!(!r.management_ready());
            assert!(r.push.listener.is_none());
            assert!(r
                .begin_push(&q, &t, "Linux", LOCAL.parse()?, LOCAL)
                .is_err());
            r.management_check = ManagementCheck::Ready;
            for index in 2..=7 {
                let q = request("push", index, "input", "");
                let (t, first) = begin(&mut r, &q).await?;
                let expected = match index {
                    2 => {
                        r.cancel_transfer(t.id()).await;
                        "cancelled"
                    }
                    3 => {
                        r.push.pending.as_mut().unwrap().issued =
                            Instant::now() - Duration::from_secs(20);
                        r.expire_requests();
                        "timeout"
                    }
                    4 => {
                        let cross = next(&mut r, &first, 3)?;
                        let cap = next(&mut r, &cross, 1)?;
                        let mut failed = reply(&cap, json!({}));
                        failed["statusCode"] = json!(401);
                        receive(&mut r, &failed);
                        "failed"
                    }
                    5 => {
                        r.peer_address = Some("192.0.2.4".parse()?);
                        receive(&mut r, &reply(&first, json!({"result":3})));
                        r.peer_address = Some(LOCAL.parse()?);
                        "failed"
                    }
                    6 => {
                        let cross = next(&mut r, &first, 3)?;
                        let cap = next(&mut r, &cross, 1)?;
                        receive(&mut r, &reply(&cap, json!({"fileMgrVersion":1000})));
                        "failed"
                    }
                    _ => {
                        receive(&mut r, &reply(&first, json!({"result":1})));
                        "rejected"
                    }
                };
                assert!(receive(&mut r, &reply(&first, json!({"result":3}))).is_empty());
                assert_eq!(state(&t)?, expected);
                assert!(r.push.listener.is_none() && r.preparing.is_empty());
            }
            assert!(!crate::paths::runtime_file("calls").exists());
            Ok(())
        },
    )
    .await;
}

#[tokio::test]
async fn independent_listener_expires_without_a_callback() {
    isolated_transfer(
        "oshare::push::tests::independent_listener_expires_without_a_callback".into(),
        async {
            let mut r = setup()?;
            fs::write(crate::paths::runtime_file("sample"), "text")?;
            let q = request("push", 1, "sample", "/storage/emulated/0");
            let (t, port) = authorize(&mut r, &q).await?;
            assert!(!r.push.retire_if_idle());
            let tls = transfer_identity::synthetic_phone(port).await?;
            let typo = format!("/bigmessage_old?taskId={}", t.id());
            assert!(https_get_bytes(tls, LOCAL, port, &typo).await.is_err());
            r.cancel_transfer(t.id()).await;
            assert!(r.push.listener.is_some());
            r.push.idle_since = Some(Instant::now() - Duration::from_secs(13));
            r.expire_requests();
            assert!(r.push.listener.is_none());
            while !fs::read(crate::paths::runtime_file("mapping"))?.is_empty() {
                tokio::time::sleep(Duration::from_millis(5)).await;
            }
            assert!(TcpStream::connect((LOCAL, port)).await.is_err());
            Ok(())
        },
    )
    .await;
}

#[tokio::test]
async fn app_drop_holds_wire_id_and_session_until_fresh_permission() {
    isolated_transfer(
        "oshare::push::tests::app_drop_holds_wire_id_and_session_until_fresh_permission".into(),
        async {
            let mut r = setup()?;
            let q = request("push", 1, "sample", "");
            fs::write(&q.path, "sample")?;
            let t = r.transfers.register(&q, DEVICE)?;
            let task = crate::oshare_transfer::cast_drop::synthetic_task(
                t.clone(),
                std::path::Path::new(&q.path),
            )?;
            let data = r.begin_app_drop(task, "0123456789".into(), LOCAL.parse()?, LOCAL)?;
            let req: Value = serde_json::from_slice(&data)?;
            let cross = next(&mut r, &req, 3)?;
            let cap = next(&mut r, &cross, 1)?;
            assert!(r.preparing.is_empty() && r.push.listener.is_none());
            receive(&mut r, &reply(&cap, json!({})));
            let (_, job) = r.preparing.join_next().await.unwrap()?;
            let frame: Value = serde_json::from_slice(&job?)?;
            assert_eq!(frame["sessionId"], "0123456789");
            assert_eq!(frame["body"]["method"], "serverstart");
            let port = frame["body"]["port"].as_u64().unwrap() as u16;
            let tls = transfer_identity::synthetic_phone(port).await?;
            let manifest = "/bigmessage?taskId=-733393020324115031";
            let data = https_get_bytes(tls.clone(), LOCAL, port, manifest).await?;
            let data: Value = serde_json::from_slice(&data)?;
            assert!(data["file"][0]["filePath"]
                .as_str()
                .unwrap()
                .starts_with("/OPPOConnect/"));
            assert!(!data.to_string().contains(&q.path));
            assert!(https_get_bytes(
                tls.clone(),
                LOCAL,
                port,
                &format!("/bigmessage?taskId={}", t.id())
            )
            .await
            .is_err());
            r.cancel_transfer(t.id()).await;
            assert!(https_get_bytes(tls, LOCAL, port, manifest).await.is_err());
            assert_eq!(state(&t)?, "cancelled");
            Ok(())
        },
    )
    .await;
}

#[tokio::test]
async fn independent_push_folder_edit_and_revocation() {
    isolated_transfer(
        "oshare::push::tests::independent_push_folder_edit_and_revocation".into(),
        exercise(),
    )
    .await;
}

async fn exercise() -> Result<()> {
    let mut r = setup()?;
    let source = crate::paths::runtime_file("中文 文件夹");
    fs::create_dir_all(source.join("层级/空"))?;
    let bytes = [0, 255, 1, 4].repeat(80001);
    fs::write(source.join("层级/示例.txt"), &bytes)?;
    let dest = crate::paths::runtime_file("received");
    fs::create_dir(&dest)?;
    let folder = request("push", 1, "中文 文件夹", "");
    let (ticket, port) = authorize(&mut r, &folder).await?;
    let tls = transfer_identity::synthetic_phone(port).await?;
    let tcp = TcpStream::connect((LOCAL, port)).await?;
    let stream = TlsConnector::from(tls.clone())
        .connect("localhost".try_into()?, tcp)
        .await?;
    let (mut ws, _) = tokio_tungstenite::client_async("wss://localhost/websocket", stream).await?;
    assert!(ws
        .next()
        .await
        .unwrap()?
        .into_text()?
        .contains("versionNegotiation"));
    ws.send(Message::Text(
        r#"ack:0:versionNegotiation?{"version":2,"protocolVersion":4}"#.into(),
    ))
    .await?;
    let remote = "/storage/emulated/0/Documents/已编辑.txt";
    fs::write(crate::paths::runtime_file("edited.tmp"), &bytes)?;
    for index in 1..=3 {
        let (t, name) = if index == 1 {
            (ticket.clone(), "中文 文件夹")
        } else {
            let mut edit = request("push_edit", index, "edited.tmp", remote);
            bind_editor_copy(&mut edit, 2)?;
            let (t, again) = authorize(&mut r, &edit).await?;
            assert_eq!(port, again);
            (t, "已编辑.txt")
        };
        let action = ws.next().await.unwrap()?.into_text()?;
        assert!(action.starts_with("action:1:sendRequest?") && action.contains(t.id()));
        let path = format!("/bigmessage?taskId={}", t.id());
        let data = https_get_bytes(tls.clone(), LOCAL, port, &path).await?;
        let manifest: Value = serde_json::from_slice(&data)?;
        assert_eq!(manifest["fileCount"], 1);
        let file = &manifest["file"][0];
        assert_eq!(file["isFolder"], index == 1);
        if index == 1 {
            assert_eq!(
                file["targetPath"],
                "/storage/emulated/0/Download/OPPO Connect/中文 文件夹"
            );
        } else {
            assert_eq!(file["targetPath"], remote);
            assert_eq!(file["opFilePath"], remote);
        }
        if index == 3 {
            receive(
                &mut r,
                &json!({"api":"push.cross.switch","result":{"state":0}}),
            );
            assert_eq!(state(&t)?, "interrupted");
            assert!(r.push.listener.is_none() && !r.management_ready());
            assert!(https_get_bytes(tls.clone(), LOCAL, port, &path)
                .await
                .is_err());
            break;
        }
        let url = format!(
            "/download?taskId={}&fileId={}",
            t.id(),
            file["fileId"].as_str().unwrap()
        );
        let (saved, size) = https_download_file(
            tls.clone(),
            LOCAL,
            port,
            &url,
            name,
            index == 1,
            Some(bytes.len() as u64),
            None,
            &dest,
            None,
        )
        .await?;
        assert_eq!(size, bytes.len() as u64);
        if index == 1 {
            assert!(saved.join("层级/空").is_dir());
            assert_eq!(fs::read(saved.join("层级/示例.txt"))?, bytes);
        } else {
            assert_eq!(fs::read(saved)?, bytes);
        }
        assert_eq!(state(&t)?, "confirming");
        ws.send(Message::Text(format!(
            r#"action:2:status?{{"taskId":"{}","type":1}}"#,
            t.id()
        )))
        .await?;
        assert!(ws
            .next()
            .await
            .unwrap()?
            .into_text()?
            .starts_with("ack:2:status"));
        t.terminated().await;
        assert_eq!(state(&t)?, "done");
        assert!(https_get_bytes(tls.clone(), LOCAL, port, &path)
            .await
            .is_err());
    }
    while !fs::read(crate::paths::runtime_file("mapping"))?.is_empty() {
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
    let calls = fs::read_to_string(crate::paths::runtime_file("calls"))?;
    assert_eq!(calls.matches("reverse --no-rebind").count(), 1);
    assert_eq!(calls.matches("reverse --remove").count(), 1);
    Ok(())
}
