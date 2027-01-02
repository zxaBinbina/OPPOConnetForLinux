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

#[tokio::test]
async fn change_download_folder_without_restart() {
    isolated("change_download_folder_without_restart", async {
        let original = download_dir();
        let config = crate::paths::config_dir().join("download-directory.json");
        for invalid in [r#""../tmp""#, r#""/bad/../path""#, r#""/a\nb""#, "null"] {
            crate::paths::write_private(&config, invalid)?;
            assert_eq!(download_dir(), original);
        }
        let next = original.with_file_name("文件目录 2");
        crate::paths::write_private(&config, &serde_json::to_string(&next)?)?;
        assert_eq!(download_dir(), next);
        single_verified(false).await?;
        assert!(!original.exists());
        Ok(())
    })
    .await;
}

#[tokio::test]
async fn single_file_without_preview_requires_confirmation_and_closes_after_one_task() {
    isolated(
        "single_file_without_preview_requires_confirmation_and_closes_after_one_task",
        single_verified(false),
    )
    .await;
}

#[tokio::test]
async fn verified_folder_requires_a_matching_top_level_manifest_and_preserves_empty_directories() {
    isolated(
        "verified_folder_requires_a_matching_top_level_manifest_and_preserves_empty_directories",
        single_verified(true),
    )
    .await;
}

#[tokio::test]
async fn unmarked_folder_cannot_publish_a_plain_body() {
    isolated("unmarked_folder_cannot_publish_a_plain_body", async {
        let info = super::tests::test_identity()?;
        let listener = TcpListener::bind(("127.0.0.1", 0)).await?;
        let port = listener.local_addr()?.port();
        let accept = TlsAcceptor::from(build_mtls_server_config(&info)?);
        let request = Request {
            id: "1000000000000000093".into(),
            device: "AA".into(),
            op: "get".into(),
            path: "/storage/emulated/0/空文件夹".into(),
            target: String::new(),
            folder: true,
            verify_adb: true,
            edit_guard: None,
        };
        let ticket = Book::default().register(&request, "AA")?;
        let server = tokio::spawn(async move {
            let mut http = accept.accept(listener.accept().await?.0).await?;
            let mut data = [0; 2048];
            http.read(&mut data).await?;
            http.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\ntest")
                .await?;
            Ok::<_, anyhow::Error>(())
        });
        let result = https_download_file(
            build_mtls_config(&info)?,
            "127.0.0.1",
            port,
            "/download",
            "空文件夹",
            false,
            Some(4),
            Some((ticket, "one".into())),
            &download_dir(),
            None,
        )
        .await;
        server.await??;
        assert!(result
            .unwrap_err()
            .to_string()
            .contains("missing verified folder stream"));
        assert_eq!(fs::read_dir(download_dir())?.count(), 0);
        Ok(())
    })
    .await;
}

async fn single_verified(folder: bool) -> Result<()> {
    use serde_json::{json, Value};
    let info = super::tests::test_identity()?;
    let listener = TcpListener::bind(("127.0.0.1", 0)).await?;
    let port = listener.local_addr()?.port();
    let accept = TlsAcceptor::from(build_mtls_server_config(&info)?);
    let peer = listener.local_addr()?.ip();
    let mut router = crate::oshare::OShareRouter::default();
    let profile = "app:oshare.mac.agent";
    router.peer_address = Some(peer);
    router.peer_device_id = "02112233AABB".into();
    router.register_service(profile, &[10], &[104]);
    router.service_accepted(profile, &[10]);
    let mut request = Request {
        id: "1000000000000000091".into(),
        device: router.peer_device_id.clone(),
        op: "get".into(),
        path: "/storage/emulated/0/测试.txt".into(),
        target: String::new(),
        folder,
        verify_adb: true,
        edit_guard: None,
    };
    let book = router.transfers.clone();
    let ticket = book.register(&request, &request.device)?;
    assert!(router
        .start_transfer(&request, &ticket, "PC", peer, "")
        .await
        .is_err());
    let (_, mut query) = router
        .management_query(Instant::now() + Duration::from_secs(10))
        .unwrap();
    for value in [3, 1] {
        let body: Value = serde_json::from_slice(&query)?;
        let reply = json!({"api":"app.permissions","sessionId":body["sessionId"],
            "statusCode":0,"result":{"result":value}});
        let replies = router.handle_data(10, reply.to_string().as_bytes());
        if value == 3 {
            query = replies[0].clone();
        }
    }
    assert!(router.management_ready() && router.init_info.is_none());
    request.verify_adb = false;
    assert!(router
        .start_transfer(&request, &ticket, "PC", peer, "")
        .await
        .is_err());
    request.verify_adb = true;
    request.folder = !folder;
    assert!(router
        .start_transfer(&request, &ticket, "PC", peer, "")
        .await
        .is_err());
    request.folder = folder;
    assert!(router
        .start_transfer(&request, &ticket, "PC", "127.0.0.2".parse()?, "")
        .await
        .is_err());
    let start = router
        .start_transfer(&request, &ticket, "PC", peer, "")
        .await?
        .unwrap();
    assert_eq!(
        serde_json::from_slice::<Value>(&start)?["body"]["method"],
        "clientstart"
    );
    router.cancel_transfer(ticket.id()).await;
    assert!(ticket.stopped());
    // A late serverstart must not look up a wireless debugger after cancellation.
    let start = json!({"api":"websocket.request","body":{"method":"serverstart","port":port}});
    router.handle_data(10, start.to_string().as_bytes());
    assert!(router.ws_client_tx.is_none());

    request.id = "1000000000000000092".into();
    let ticket = book.register(&request, &request.device)?;
    let frame = crate::oshare::OShareRouter::build_download_request_ws_msg(
        &[request.path],
        "PC",
        Some(&request.id),
        folder,
    );
    // Certificate binding is covered by transfer_identity. Supply a local
    // authenticated TLS session here to test the restricted download itself.
    let id = request.id;
    let client = tokio::spawn(async move {
        let (_keep, mut rx) = mpsc::unbounded_channel();
        run_ws_client(
            "127.0.0.1",
            port,
            DownloadScope::Single(&ticket, "测试.txt"),
            &mut rx,
            &mut vec![frame],
            book,
            build_mtls_config(&info)?,
        )
        .await
    });
    let stream = accept.accept(listener.accept().await?.0).await?;
    let mut ws = tokio_tungstenite::accept_async(stream).await?;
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
    let msg = ws.next().await.unwrap()?.into_text()?;
    let ("action", seq, "downloadRequest", request_data) = parse_ws_command(&msg).unwrap() else {
        panic!()
    };
    let requested = serde_json::from_str::<Value>(request_data)?;
    let file_id = file_identifier(&requested["files"][0]);
    assert_eq!(requested["files"][0]["isfolder"] == true, folder);
    // Real 17.20 keeps isFolder=false even on a FolderStream response.
    let file = json!({"fileId":file_id,"name":"测试.txt","filePath":"/storage/emulated/0/测试.txt","size":4,"isFolder":false});
    ws.send(Message::Text(format!(
        "action:8:sendRequest?{}",
        json!({"taskId":"other","file":[file]})
    )))
    .await?;
    ws.send(Message::Text(format!(
        "ack:{seq}:downloadRequest?{}",
        json!({"taskId":id,"isMessageSend":"true","messageId":"testMessage"})
    )))
    .await?;
    let mut metadata = accept.accept(listener.accept().await?.0).await?;
    let mut data = [0; 2048];
    let n = metadata.read(&mut data).await?;
    assert!(data[..n]
        .starts_with(format!("GET /bigmessage?taskId={id}&messageId=testMessage ").as_bytes()));
    let body = json!({"taskId":id,"file":[file]}).to_string();
    metadata
        .write_all(
            format!(
                "HTTP/1.1 200 OK\r\nContent-Length: {}\r\n\r\n{body}",
                body.len()
            )
            .as_bytes(),
        )
        .await?;
    let mut http = accept.accept(listener.accept().await?.0).await?;
    let n = http.read(&mut data).await?;
    assert!(
        data[..n].starts_with(format!("GET /download?taskId={id}&fileId={file_id} ").as_bytes())
    );
    if folder {
        let metadata = json!({"entries":[{"t":0,"p":"空相册","s":0},
            {"t":1,"p":"子目录/笔记","s":4,"fileIndex":1}]})
        .to_string();
        let data = [
            &(metadata.len() as u32).to_le_bytes()[..],
            metadata.as_bytes(),
            &1u64.to_le_bytes(),
            b"test",
        ]
        .concat();
        http.write_all(format!("HTTP/1.1 200 OK\r\nContent-Length: {}\r\nOshare-Transfer-Type: folder-stream\r\n\r\n",data.len()).as_bytes()).await?;
        http.write_all(&data).await?;
    } else {
        http.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\nnd_zip: false\r\n\r\ntest")
            .await?;
    }
    let status = ws.next().await.unwrap()?.into_text()?;
    assert!(status.starts_with("action:0:status?") && status.contains(&id));
    client.await??;
    if folder {
        assert_eq!(
            fs::read(download_dir().join("测试.txt/子目录/笔记"))?,
            b"test"
        );
        assert!(download_dir().join("测试.txt/空相册").is_dir());
    } else {
        assert_eq!(fs::read(download_dir().join("测试.txt"))?, b"test");
    }
    assert_eq!(fs::read_dir(download_dir())?.count(), 1);
    Ok(())
}

#[test]
fn refresh_is_limited_to_tcp_refusal_before_dispatch() {
    use std::io::{Error, ErrorKind};
    let queued = vec!["downloadRequest".to_string()];
    let refused = Err(Error::from(ErrorKind::ConnectionRefused).into());
    assert!(retry_unopened(&refused, &queued));
    assert!(!retry_unopened(&refused, &[]));
    assert!(!retry_unopened(&Ok(()), &queued));
    for error in [
        ErrorKind::TimedOut,
        ErrorKind::ConnectionReset,
        ErrorKind::InvalidData,
    ] {
        assert!(!retry_unopened(&Err(Error::from(error).into()), &queued));
    }
}

#[test]
fn single_file_confirmation_rejects_other_names_folders_and_manifests() {
    use serde_json::json;
    let file = json!({"fileId":"one","fileName":"a.txt"});
    assert!(single_item_matches(
        &json!({"file":[file]}),
        "a.txt",
        "one",
        false
    ));
    assert!(!single_item_matches(
        &json!({"file":[file]}),
        "a.txt",
        "one",
        true
    ));
    let folder = json!({"fileId":"one","fileName":"a.txt","isFolder":true});
    let path = "/storage/emulated/0/a.txt";
    let unmarked = json!({"fileId":"one","name":"a.txt","filePath":path,"isFolder":false});
    assert!(single_item_matches(
        &json!({"file":[unmarked]}),
        path,
        "one",
        true
    ));
    for wrong in [
        "/storage/emulated/0/other/a.txt",
        "/storage/emulated/0/a.txt/",
    ] {
        assert!(!single_item_matches(
            &json!({"file":[unmarked]}),
            wrong,
            "one",
            true
        ));
        assert!(!single_item_matches(
            &json!({"file":[unmarked]}),
            wrong,
            "one",
            false
        ));
    }
    assert!(single_item_matches(
        &json!({"file":[folder]}),
        "a.txt",
        "one",
        true
    ));
    assert!(!single_item_matches(
        &json!({"file":[folder,folder]}),
        "a.txt",
        "one",
        true
    ));
    for bad in [
        json!({"file":[file,file]}),
        json!({"file":[{"fileId":"one","fileName":"a.txt","isFolder":true}]}),
        json!({"file":[{"fileId":"one","fileName":"other.txt"}]}),
        json!({"file":[{"fileId":"two","fileName":"a.txt"}]}),
        json!({"file":[file],"isMessageSend":true,"messageId":"more"}),
        json!({"file":[]}),
    ] {
        assert!(!single_item_matches(&bad, "a.txt", "one", false));
    }
}

async fn isolated(test: &str, run: impl std::future::Future<Output = Result<()>>) {
    let name = format!("oshare_transfer::download_test::{test}");
    isolated_transfer(name, run).await;
}

pub(crate) async fn isolated_transfer(
    name: String,
    run: impl std::future::Future<Output = Result<()>>,
) {
    if std::env::var("OPPO_DOWNLOAD_TEST").as_deref() != Ok(name.as_str()) {
        let dir = DownloadStage::new(&std::env::temp_dir()).unwrap();
        let output = std::process::Command::new(std::env::current_exe().unwrap())
            .args(["--exact", &name, "--nocapture"])
            .env("OPPO_DOWNLOAD_TEST", &name)
            .env("OPPO_CONFIG_DIR", dir.0.join("config"))
            .env("OPPO_RUNTIME_DIR", dir.0.join("run"))
            .env_remove("OPPO_DOWNLOAD_DIR")
            .env("OPPO_DEFAULT_DOWNLOAD_DIR", dir.0.join("inbox"))
            .env("DBUS_SESSION_BUS_ADDRESS", "unix:path=/dev/null")
            .output()
            .unwrap();
        assert!(
            output.status.success()
                && String::from_utf8_lossy(&output.stdout).contains("transfer passed"),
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
    println!("transfer passed");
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
        run_ws_client(
            "127.0.0.1",
            port,
            DownloadScope::Session(info.port),
            &mut rx,
            &mut vec![],
            jobs,
            tls,
        )
        .await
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
            edit_guard: None,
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
            &download_dir(),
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
        edit_guard: None,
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
        listed_folders(false),
    )
    .await;
}

#[tokio::test]
async fn album_pages_are_verified_then_published_together_over_tls() {
    isolated(
        "album_pages_are_verified_then_published_together_over_tls",
        listed_folders(true),
    )
    .await;
}

async fn listed_folders(album: bool) -> Result<()> {
    use serde_json::{json, Value};
    let mut info = super::tests::test_identity()?;
    info.file_mgr_version = if album { 2000 } else { 1999 };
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
        run_ws_client(
            "127.0.0.1",
            port,
            DownloadScope::Session(info.port),
            &mut rx,
            &mut vec![],
            jobs,
            tls,
        )
        .await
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
        let mut request = Request {
            id: id.clone(),
            device: "PHONE".into(),
            op: "get".into(),
            path: root.into(),
            target: String::new(),
            folder: true,
            verify_adb: false,
            edit_guard: None,
        };
        if album {
            request.op = "get_album".into();
            request.target = "项目/".into();
            assert!(Request {
                verify_adb: true,
                ..request.clone()
            }
            .validate("PHONE")
            .is_err());
            assert!(Request {
                folder: false,
                ..request.clone()
            }
            .validate("PHONE")
            .is_err());
            assert!(Request {
                target: "other/".into(),
                ..request.clone()
            }
            .validate("PHONE")
            .is_err());
        }
        let ticket = router.transfers.register(&request, "PHONE")?;
        let frame = router
            .start_transfer(&request, &ticket, "Linux", ip, "127.0.0.1")
            .await?
            .unwrap();
        let lookup: Value = serde_json::from_slice(&frame)?;
        let mut reply = if album {
            assert_eq!(lookup["api"], "album.set");
            assert_eq!(lookup["body"]["bucketKey"], "项目/");
            let mut rows: Vec<_> = (0..199)
                .map(|i| json!({"filePath":format!("{root}/{i}.mp4")}))
                .collect();
            rows.push(json!({"filePath":format!("{root}/甲.jpg"),"fileSize":3}));
            let mut first = json!({"api":"album.set","sessionId":lookup["sessionId"],"deviceId":"PHONE","statusCode":200,
                "result":{"code":0,"data":{"result":rows,"pageNo":1,"total":201}}});
            assert!(router
                .handle_data(13, first.to_string().as_bytes())
                .is_empty());
            first["api"] = json!("file.list.search");
            assert!(router
                .handle_data(42, first.to_string().as_bytes())
                .is_empty());
            first["api"] = json!("album.set");
            let frames = router.handle_data(42, first.to_string().as_bytes());
            assert_eq!(frames.len(), 1);
            let next: Value = serde_json::from_slice(&frames[0])?;
            assert_eq!(next["body"]["pageNo"], 2);
            assert_ne!(next["sessionId"], lookup["sessionId"]);
            assert!(router
                .handle_data(42, first.to_string().as_bytes())
                .is_empty());
            json!({"api":"album.set","sessionId":next["sessionId"],"deviceId":"PHONE","statusCode":200,
                "result":{"code":0,"data":{"pageNo":2,"total":201,
                    "result":[{"filePath":format!("{root}/乙.png"),"fileSize":"4"}]}}})
        } else {
            assert_eq!(lookup["api"], "file.list.search");
            assert_eq!(lookup["body"]["filePath"], json!([root]));
            assert_eq!(lookup["body"]["folder"], false);
            assert_eq!(lookup["body"]["transfer"], true);
            json!({"api":"file.list.search","sessionId":lookup["sessionId"],"statusCode":200,
                "result":{"result":listing.to_string()}})
        };
        let real = reply["sessionId"].take();
        reply["sessionId"] = json!("unrelated");
        assert!(router
            .handle_data(42, reply.to_string().as_bytes())
            .is_empty());
        reply["sessionId"] = real;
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
        let (a_name, b_name) = if album {
            ("甲.jpg", "乙.png")
        } else {
            ("报告.txt", "报告.txt")
        };
        let ack = json!({"taskId":id,"file":[
            {"fileId":b,"fileName":b_name,"size":4},
            {"fileId":a,"fileName":a_name,"size":3}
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
            let saved = download_dir().join("项目 (1)");
            assert_eq!(fs::read_dir(&saved)?.count(), 2);
            assert_eq!(
                fs::read(saved.join(if album { "甲.jpg" } else { "甲/报告.txt" }))?,
                b"one"
            );
            assert_eq!(
                fs::read(saved.join(if album { "乙.png" } else { "乙/报告.txt" }))?,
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
