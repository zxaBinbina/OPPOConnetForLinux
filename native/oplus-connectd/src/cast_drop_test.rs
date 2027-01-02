// Android SdkDownloadExecutor and PcCastDropHandler interop.

use super::*;
use tokio_rustls::TlsConnector;
const PHONE: &str = "1234567890AB";
const WIRE: &str = "-7345678901234567891";

fn sample(dir: &DownloadStage) -> Result<(Request, Ticket)> {
    let mut files = vec![];
    for name in ["测试.txt", "binary.bin"] {
        let path = dir.0.join(name);
        fs::write(&path, name.as_bytes())?;
        let m = fs::metadata(&path)?;
        files.push(Local {
            path: path.to_str().unwrap().to_owned(),
            size: m.len(),
            dev: m.dev(),
            ino: m.ino(),
            changed: m.ctime() * 1_000_000_000 + m.ctime_nsec(),
        });
    }
    let id = "1234567890123456789";
    let r = Request {
        files,
        device: PHONE.into(),
        selection: 22,
        instance: "abcd1234abcd1234".into(),
        rotation: 0,
        x: 32,
        y: 44,
        width: 1000,
        height: 2000,
        id: id.into(),
    };
    Ok((r, Ticket::new(id, PHONE, dir.0.join("job.json"))))
}
fn claim(p: &Pending) -> Value {
    json!({"api":"websocket.request","sessionId":"0942317589","body":{
        "method":"downloadFile","taskId":WIRE,"pcFilePaths":p.aliases}})
}

#[test]
fn keyboard_uses_a_remote_task_and_refuses_early_or_replayed_claims() -> Result<()> {
    let dir = DownloadStage::new(&std::env::temp_dir())?;
    let (r, t) = sample(&dir)?;
    let (mut p, data) = Pending::files(r, t, "Linux".into(), DEFAULT_INBOX.into(), true)?;
    let g = p.gesture.clone().unwrap();
    assert_eq!(data["msg_type"], "drag_started");
    assert_eq!(data["drag_task_id"], g.task());
    assert!(g.task().starts_with('W'));
    assert_eq!(data["payload"]["initiator_device_info"]["device_type"], 6);
    assert_eq!(data["payload"]["caller"], "kms");
    assert!(data["payload"].get("x").is_none());
    assert!(!data.to_string().contains(dir.0.to_str().unwrap()));
    let request = claim(&p);
    let mut used = HashSet::new();
    assert!(p.claim(&request, &mut used).is_none() && used.is_empty());
    assert!(!p.live(None, None, Some(22)));
    assert!(g.release());
    assert!(p.claim(&request, &mut used).is_some());
    assert!(p.claim(&request, &mut used).is_none());
    Ok(())
}

#[test]
fn exact_scoped_aliases_only_and_no_retry_after_expiry() -> Result<()> {
    let dir = DownloadStage::new(&std::env::temp_dir())?;
    let (r, t) = sample(&dir)?;
    let launch: Launch = serde_json::from_value(json!({"cid":0,"app":"","game":false,
        "instance":r.instance,"selection":r.selection}))?;
    let (mut p, msg) = Pending::prepare(r, t, "pc".into(), DEFAULT_INBOX.into())?;
    assert!(p.matches(Some(&launch), Some(22), Some(0)));
    assert!(!p.matches(Some(&launch), Some(23), Some(0)));
    assert!(!p.matches(Some(&launch), Some(22), Some(1)));
    assert!(!p.matches(Some(&launch), Some(22), None));
    assert!(!p.matches(
        Some(&Launch {
            game: true,
            ..launch.clone()
        }),
        Some(22),
        Some(0)
    ));
    assert!(!p.matches(
        Some(&Launch {
            instance: "1234123412341234".into(),
            ..launch
        }),
        Some(22),
        Some(0)
    ));
    assert_eq!(msg["msg_type"], "drag_pc_cast_dropped");
    assert_eq!(msg["payload"]["x"], 32);
    assert_eq!(msg["payload"]["y"], 44);
    assert_eq!(msg["payload"]["file_info"][0]["uri"], p.aliases[0]);
    assert!(!msg.to_string().contains(dir.0.to_str().unwrap()));
    let good = claim(&p);
    assert!(crate::peers::oshare_event(PHONE, good.to_string().as_bytes()).is_none());
    let mut used = HashSet::new();
    for paths in [
        json!(["/tmp/fake"]),
        json!([p.aliases[0]]),
        json!([p.aliases[1], p.aliases[0]]),
        json!([p.aliases[0], p.aliases[1], "/tmp/extra"]),
    ] {
        let mut bad = good.clone();
        bad["body"]["pcFilePaths"] = paths;
        assert!(p.claim(&bad, &mut used).is_none());
    }
    for id in ["--1", "001", "1.5", "", "a/b"] {
        let mut bad = good.clone();
        bad["body"]["taskId"] = json!(id);
        assert!(p.claim(&bad, &mut used).is_none());
    }
    assert!(used.is_empty());
    p.created = Instant::now() - WAIT;
    assert!(p.claim(&good, &mut used).is_none());
    Ok(())
}

#[test]
fn local_replacement_duplicate_and_symlink_rejected() -> Result<()> {
    let dir = DownloadStage::new(&std::env::temp_dir())?;
    for case in 0..3 {
        let (mut r, t) = sample(&dir)?;
        let path = &r.files[0].path;
        match case {
            0 => fs::write(path, b"new")?,
            1 => r.files[1].path = path.clone(),
            _ => {
                fs::remove_file(path)?;
                std::os::unix::fs::symlink(&r.files[1].path, path)?;
            }
        }
        assert!(Pending::prepare(r, t, "pc".into(), DEFAULT_INBOX.into()).is_err());
    }
    Ok(())
}

#[tokio::test]
async fn signed_sdk_task_and_local_ticket_over_mutual_tls() -> Result<()> {
    let dir = DownloadStage::new(&std::env::temp_dir())?;
    let info = crate::oshare_transfer::tests::test_identity()?;
    let server = OShareUploadServer::start(&info, info.ip.parse()?).await?;
    let tls = build_mtls_config(&info)?;
    let tcp = TcpStream::connect(("127.0.0.1", server.port)).await?;
    let stream = TlsConnector::from(tls.clone())
        .connect("localhost".try_into()?, tcp)
        .await?;
    let (mut ws, _) = tokio_tungstenite::client_async("wss://localhost/websocket", stream).await?;
    let mut used = HashSet::new();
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
    for (index, wire) in [WIRE, "234567891234567890"].iter().enumerate() {
        let (r, t) = sample(&dir)?;
        let (mut p, _) = Pending::prepare(r, t.clone(), "pc".into(), DEFAULT_INBOX.into())?;
        let mut request = claim(&p);
        request["body"]["taskId"] = json!(wire);
        let (task, session) = p.claim(&request, &mut used).unwrap();
        assert!(p.claim(&request, &mut used).is_none());
        assert_eq!(session, "0942317589");
        assert_eq!(&task.task_id, wire);
        server.enqueue(&task).await?;
        assert!(server.enqueue(&task).await.is_err());
        let text = ws.next().await.unwrap()?.into_text()?;
        assert!(text.contains(wire));
        if index == 1 {
            server.cancel(t.id()).await;
            assert_eq!(ws.next().await.unwrap()?.into_text()?, cancel_message(wire));
            assert!(server.tasks.lock().await.is_empty());
            continue;
        }
        let manifest = https_get_bytes(
            tls.clone(),
            &info.ip,
            server.port,
            &format!("/bigmessage?taskId={wire}"),
        )
        .await?;
        let m: Value = serde_json::from_slice(&manifest)?;
        assert!(!m.to_string().contains(dir.0.to_str().unwrap()));
        assert_eq!(m["fileCount"], 2);
        for (i, f) in task.files.iter().enumerate() {
            assert_eq!(m["file"][i]["filePath"], p.aliases[i]);
            let data = https_get_bytes(
                tls.clone(),
                &info.ip,
                server.port,
                &format!("/download?taskId={wire}&fileId={}", f.file_id),
            )
            .await?;
            let mut zip = zip::ZipArchive::new(std::io::Cursor::new(data))?;
            let mut actual = vec![];
            zip.by_name(&f.file_name)?.read_to_end(&mut actual)?;
            assert_eq!(actual, fs::read(&f.local_path)?);
        }
        ws.send(Message::Text(format!(
            r#"action:2:status?{{"taskId":"{wire}","type":1}}"#
        )))
        .await?;
        assert!(ws
            .next()
            .await
            .unwrap()?
            .into_text()?
            .starts_with("ack:2:status"));
        tokio::time::timeout(Duration::from_secs(1), t.terminated()).await?;
        let report: Value = serde_json::from_slice(&fs::read(dir.0.join("job.json"))?)?;
        assert_eq!(report["id"], t.id());
        assert_eq!(report["state"], "done");
    }
    Ok(())
}
