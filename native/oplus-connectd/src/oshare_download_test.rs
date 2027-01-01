//! Exercise the real desktop download client over TLS with a synthetic phone.
use super::*;
use crate::transfers::Request;
use std::time::Duration;

#[tokio::test]
async fn authorized_download_ignores_replays_and_cleans_up_on_cancel_or_disconnect() {
    isolated(
        "authorized_download_ignores_replays_and_cleans_up_on_cancel_or_disconnect",
        run(),
    )
    .await;
}

#[tokio::test]
async fn folder_stream_tls_round_trip() {
    isolated("folder_stream_tls_round_trip", folders()).await;
}

async fn isolated(test: &str, run: impl std::future::Future<Output = Result<()>>) {
    let name = format!("oshare_transfer::download_test::{test}");
    if std::env::var("OPPO_DOWNLOAD_TEST").as_deref() != Ok(name.as_str()) {
        let dir = DownloadStage::new(&std::env::temp_dir()).unwrap();
        let output = std::process::Command::new(std::env::current_exe().unwrap())
            .args(["--exact", &name, "--nocapture"])
            .env("OPPO_DOWNLOAD_TEST", &name)
            .env("OPPO_CONFIG_DIR", dir.0.join("config"))
            .env("OPPO_RUNTIME_DIR", dir.0.join("run"))
            .env("OPPO_DOWNLOAD_DIR", dir.0.join("inbox"))
            .env("DBUS_SESSION_BUS_ADDRESS", "unix:path=/dev/null")
            .output()
            .unwrap();
        assert!(
            output.status.success()
                && String::from_utf8_lossy(&output.stdout).contains("download passed"),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        return;
    }
    crate::paths::initialize().unwrap();
    tokio::time::timeout(Duration::from_secs(12), run)
        .await
        .unwrap()
        .unwrap();
    println!("download passed");
}

async fn run() -> Result<()> {
    let info = super::tests::test_identity()?;
    let listener = TcpListener::bind(("127.0.0.1", 0)).await?;
    let port = listener.local_addr()?.port();
    let accept = TlsAcceptor::from(build_mtls_server_config(&info)?);
    let book = Book::default();
    let (tx, mut rx) = mpsc::unbounded_channel();
    let jobs = book.clone();
    let client = tokio::spawn(async move {
        let tls = build_mtls_config(&info)?;
        run_ws_client("127.0.0.1", port, &info, &mut rx, &mut vec![], jobs, tls).await
    });
    let ssl = accept.accept(listener.accept().await?.0).await?;
    let mut ws = tokio_tungstenite::accept_async(ssl).await?;
    ws.send(Message::Text(
        r#"action:0:versionNegotiation?{"version":2,"protocolVersion":4}"#.into(),
    ))
    .await?;
    assert!(ws
        .next()
        .await
        .unwrap()?
        .to_text()?
        .starts_with("ack:0:versionNegotiation?"));
    fs::create_dir_all(download_dir())?;
    fs::write(download_dir().join("文件.txt"), "original")?;
    for (index, expected) in ["done", "cancelled", "failed", "interrupted"]
        .into_iter()
        .enumerate()
    {
        let id = format!("123456789012345678{index}");
        let req = Request {
            id: id.clone(),
            device: "PHONE".into(),
            op: "get".into(),
            path: "/storage/emulated/0/文件.txt".into(),
            target: String::new(),
            folder: false,
            verify_adb: false,
        };
        let ticket = book.register(&req, "PHONE")?;
        tx.send(crate::oshare::OShareRouter::build_download_request_ws_msg(
            &[req.path],
            "PC",
            Some(&id),
            false,
        ))?;
        let msg = ws.next().await.unwrap()?.into_text()?;
        let ("action", seq, "downloadRequest", json) = parse_ws_command(&msg).unwrap() else {
            panic!("not a download")
        };
        let payload: serde_json::Value = serde_json::from_str(json)?;
        assert_eq!(payload["taskId"], id);
        let advertised = if index == 2 { 7 } else { 6 };
        let reply = |task: &str| {
            Message::Text(format!(
                r#"ack:{seq}:downloadRequest?{{"taskId":"{task}","file":[{{"fileId":"one","fileName":"文件.txt","fileSize":{advertised}}}]}}"#
            ))
        };
        ws.send(reply("unknown")).await?;
        ws.send(reply(&id)).await?;
        ws.send(reply(&id)).await?;
        let mut http = accept.accept(listener.accept().await?.0).await?;
        let mut data = vec![0; 4096];
        let mut n = 0;
        while !data[..n].ends_with(b"\r\n\r\n") {
            let m = http.read(&mut data[n..]).await?;
            assert!(m > 0);
            n += m;
        }
        assert!(data
            .starts_with(format!("GET /download?taskId={id}&fileId=one HTTP/1.1\r\n").as_bytes()));
        http.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\nnd_zip: false\r\n\r\nabc")
            .await?;
        http.flush().await?;
        let report = || -> serde_json::Value {
            serde_json::from_slice(
                &fs::read(crate::paths::runtime_file(&format!("transfer-{id}.json"))).unwrap(),
            )
            .unwrap()
        };
        while report()["bytes"] != 3 {
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
        match index {
            0 => {
                http.write_all(b"def").await?;
                let status = ws.next().await.unwrap()?.into_text()?;
                assert!(status.starts_with("action:0:status?") && status.contains(&id));
                assert_eq!(report()["saved"], "文件 (1).txt");
                assert_eq!(fs::read(download_dir().join("文件 (1).txt"))?, b"abcdef");
            }
            1 => {
                ws.send(Message::Text(format!(
                    r#"action:7:cancel?{{"taskId":"{id}"}}"#
                )))
                .await?;
                assert!(ws
                    .next()
                    .await
                    .unwrap()?
                    .to_text()?
                    .starts_with("ack:7:cancel?"));
            }
            2 => http.write_all(b"def").await?,
            _ => ws.close(None).await?,
        }
        ticket.terminated().await;
        assert_eq!(report()["state"], expected);
        while fs::read_dir(download_dir())?.count() != 2 {
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
        assert_eq!(fs::read(download_dir().join("文件.txt"))?, b"original");
    }
    client.await??;
    Ok(())
}

async fn folders() -> Result<()> {
    let info = super::tests::test_identity()?;
    let server = OShareUploadServer::start(&info, "127.0.0.1".parse()?).await?;
    let tls = build_mtls_config(&info)?;
    let source = crate::paths::runtime_dir().join("备份.2027");
    fs::create_dir_all(source.join("相册/空"))?;
    fs::write(source.join("empty.txt"), b"")?;
    let bytes = vec![23u8; IO_BUF_SIZE * 2 + 63];
    fs::write(source.join("相册/photo.bin"), &bytes)?;
    std::os::unix::fs::symlink("/does/not/exist", source.join("link"))?;
    fs::create_dir_all(download_dir().join("备份.2027"))?;
    for (index, name) in ["备份.2027", "空文件夹"].iter().enumerate() {
        let root = crate::paths::runtime_dir().join(name);
        fs::create_dir_all(&root)?;
        let job = format!("123456789012345670{index}");
        let ticket = Ticket::new(&job, "PHONE", crate::paths::runtime_file("progress.json"));
        let task = server
            .queue_files(
                vec![root],
                "Linux",
                "/storage/emulated/0/DCIM",
                Some(ticket.clone()),
            )
            .await?;
        let body = https_get_bytes(
            tls.clone(),
            &info.ip,
            server.port,
            &format!("/bigmessage?taskId={job}"),
        )
        .await?;
        let manifest: serde_json::Value = serde_json::from_slice(&body)?;
        assert_eq!(manifest["fileCount"], 1);
        assert_eq!(manifest["file"][0]["isFolder"], true);
        let path = format!("/storage/emulated/0/DCIM/{name}");
        assert_eq!(manifest["file"][0]["targetPath"], path);
        let request = crate::oshare::OShareRouter::build_download_request_ws_msg(
            &[path],
            "PC",
            Some(&job),
            true,
        );
        let (_, _, _, data) = parse_ws_command(&request).unwrap();
        assert_eq!(
            serde_json::from_str::<serde_json::Value>(data)?["files"][0]["isfolder"],
            true
        );
        let http = format!("/download?taskId={job}&fileId={}", task.files[0].file_id);
        let (dest, size) = https_download_file(
            tls.clone(),
            &info.ip,
            server.port,
            &http,
            name,
            true,
            None,
            None,
            None,
        )
        .await?;
        assert!(dest.is_dir());
        if index == 0 {
            assert_eq!(dest, download_dir().join("备份.2027 (1)"));
            assert!(dest.join("相册/空").is_dir());
            assert_eq!(size, bytes.len() as u64);
            assert_eq!(fs::read(dest.join("相册/photo.bin"))?, bytes);
            assert_eq!(fs::metadata(dest.join("empty.txt"))?.len(), 0);
            assert!(dest.join("link").symlink_metadata().is_err());
        } else {
            assert_eq!(size, 0);
            assert_eq!(fs::read_dir(&dest)?.count(), 0);
        }
        let status: serde_json::Value =
            serde_json::from_slice(&fs::read(crate::paths::runtime_file("progress.json"))?)?;
        assert_eq!(status["state"], "confirming");
        assert_eq!(status["bytes"], size);
        ticket.finish("done", None);
    }
    Ok(())
}

#[tokio::test]
async fn download_interrupted_before_version_negotiation() {
    isolated(
        "download_interrupted_before_version_negotiation",
        early_close(),
    )
    .await;
}

async fn early_close() -> Result<()> {
    let info = super::tests::test_identity()?;
    let book = Book::default();
    let listener = TcpListener::bind(("127.0.0.1", 0)).await?;
    let port = listener.local_addr()?.port();
    let accept = TlsAcceptor::from(build_mtls_server_config(&info)?);
    let request = |n, op: &str| Request {
        id: format!("100000000000000000{n}"),
        device: "PHONE".into(),
        op: op.into(),
        path: "/storage/emulated/0/a".into(),
        target: String::new(),
        folder: false,
        verify_adb: false,
    };
    let initial = request(1, "get");
    let queued = request(2, "get");
    let first = book.register(&initial, "PHONE")?;
    let second = book.register(&queued, "PHONE")?;
    let other = book.register(&request(3, "put"), "PHONE")?;
    let frame = |req: &Request| {
        crate::oshare::OShareRouter::build_download_request_ws_msg(
            std::slice::from_ref(&req.path),
            "PC",
            Some(&req.id),
            false,
        )
    };
    let tx = spawn_ws_client(
        "127.0.0.1".into(),
        port,
        info,
        vec![frame(&initial)],
        book,
        None,
    );
    let stream = accept.accept(listener.accept().await?.0).await?;
    let mut ws = tokio_tungstenite::accept_async(stream).await?;
    tx.send(frame(&queued))?;
    ws.close(None).await?;
    first.terminated().await;
    second.terminated().await;
    assert!(!other.stopped());
    Ok(())
}

#[tokio::test]
async fn legacy_folder_listing_and_out_of_order_file_receipts() {
    isolated(
        "legacy_folder_listing_and_out_of_order_file_receipts",
        legacy_folders(),
    )
    .await;
}

async fn legacy_folders() -> Result<()> {
    use serde_json::{json, Value};
    let mut info = super::tests::test_identity()?;
    info.file_mgr_version = 1999;
    let listener = TcpListener::bind(("127.0.0.1", 0)).await?;
    let port = listener.local_addr()?.port();
    let accept = TlsAcceptor::from(build_mtls_server_config(&info)?);
    let mut router = crate::oshare::OShareRouter::default();
    router.register_service("app:oshare.mac.agent", &[42], &[104]);
    router.init_info = Some(info.clone());
    router.peer_device_id = "PHONE".into();
    let (tx, mut rx) = mpsc::unbounded_channel();
    router.ws_client_tx = Some(tx);
    let jobs = router.transfers.clone();
    let client = tokio::spawn(async move {
        let tls = build_mtls_config(&info)?;
        run_ws_client("127.0.0.1", port, &info, &mut rx, &mut vec![], jobs, tls).await
    });
    let ssl = accept.accept(listener.accept().await?.0).await?;
    let mut ws = tokio_tungstenite::accept_async(ssl).await?;
    ws.send(Message::Text(
        r#"action:0:versionNegotiation?{"version":2,"protocolVersion":4}"#.into(),
    ))
    .await?;
    assert!(ws
        .next()
        .await
        .unwrap()?
        .to_text()?
        .starts_with("ack:0:versionNegotiation?"));
    fs::create_dir_all(download_dir().join("项目"))?;
    let root = "/storage/emulated/0/项目";
    let listing = json!({root:[
        {"filePath":format!("{root}/甲/报告.txt"),"fileSize":3},
        {"filePath":format!("{root}/乙/报告.txt"),"fileSize":"4"}
    ]});
    let ip = "127.0.0.1".parse()?;
    for i in 0..3 {
        let id = format!("123456789012345678{i}");
        let request = Request {
            id: id.clone(),
            device: "PHONE".into(),
            op: "get".into(),
            path: root.into(),
            target: String::new(),
            folder: true,
            verify_adb: false,
        };
        let ticket = router.transfers.register(&request, "PHONE")?;
        let frame = router
            .start_transfer(&request, &ticket, "Linux", ip, "127.0.0.1")
            .await?
            .unwrap();
        let lookup: Value = serde_json::from_slice(&frame)?;
        assert_eq!(lookup["api"], "file.list.search");
        assert_eq!(lookup["body"]["filePath"], json!([root]));
        assert_eq!(lookup["body"]["folder"], false);
        assert_eq!(lookup["body"]["transfer"], true);
        let mut reply = json!({"api":"file.list.search","sessionId":"unrelated","statusCode":200,
            "result":{"result":listing.to_string()}});
        assert!(router
            .handle_data(42, reply.to_string().as_bytes())
            .is_empty());
        reply["sessionId"] = lookup["sessionId"].clone();
        if i == 2 {
            router.cancel_transfer(&id).await;
        }
        assert!(router
            .handle_data(42, reply.to_string().as_bytes())
            .is_empty());
        assert!(router
            .handle_data(42, reply.to_string().as_bytes())
            .is_empty());
        let report = || -> Result<Value> {
            Ok(serde_json::from_slice(&fs::read(
                crate::paths::runtime_file(&format!("transfer-{id}.json")),
            )?)?)
        };
        if i == 2 {
            assert_eq!(report()?["state"], "cancelled");
            assert!(!ws
                .next()
                .await
                .unwrap()?
                .to_text()?
                .contains("downloadRequest"));
            break;
        }
        let msg = ws.next().await.unwrap()?.into_text()?;
        let ("action", seq, "downloadRequest", body) = parse_ws_command(&msg).unwrap() else {
            panic!()
        };
        let payload: Value = serde_json::from_str(body)?;
        assert_eq!(payload["files"].as_array().unwrap().len(), 2);
        let a = payload["files"][0]["fileId"].as_str().unwrap();
        let b = payload["files"][1]["fileId"].as_str().unwrap();
        let ack = json!({"taskId":id,"file":[
            {"fileId":b,"fileName":"报告.txt","size":4},
            {"fileId":a,"fileName":"报告.txt","size":3}
        ]});
        ws.send(Message::Text(format!("ack:{seq}:downloadRequest?{ack}")))
            .await?;
        for _ in 0..2 {
            let mut http = accept.accept(listener.accept().await?.0).await?;
            let mut data = [0; 4096];
            let mut n = 0;
            while !data[..n].ends_with(b"\r\n\r\n") {
                let read = http.read(&mut data[n..]).await?;
                assert!(read > 0);
                n += read;
            }
            let first = String::from_utf8_lossy(&data[..n]).contains(&format!("fileId={a} "));
            let bytes = if first {
                "one"
            } else if i == 0 {
                "next"
            } else {
                "bad"
            };
            http.write_all(
                format!(
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nnd_zip: false\r\n\r\n{bytes}",
                    bytes.len()
                )
                .as_bytes(),
            )
            .await?;
            http.flush().await?;
        }
        ticket.terminated().await;
        if i == 0 {
            assert!(ws.next().await.unwrap()?.to_text()?.contains("status?"));
            assert_eq!(report()?["state"], "done");
            assert_eq!(report()?["bytes"], 7);
            assert_eq!(report()?["saved"], "项目 (1)");
            assert_eq!(
                fs::read(download_dir().join("项目 (1)/甲/报告.txt"))?,
                b"one"
            );
            assert_eq!(
                fs::read(download_dir().join("项目 (1)/乙/报告.txt"))?,
                b"next"
            );
        } else {
            assert_eq!(report()?["state"], "failed");
            assert_eq!(fs::read_dir(download_dir())?.count(), 2);
        }
    }
    ws.close(None).await?;
    client.await??;
    Ok(())
}
