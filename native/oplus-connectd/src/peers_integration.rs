//! Two synthetic phones using the production TCP listener and paired-device store.
//! A fresh process isolates paths, desktop D-Bus and the static protocol identity.
use super::*;
use hmac::{Hmac, Mac};
use sha2::Sha512;
use std::net::SocketAddr;
use std::time::Duration;

#[tokio::test]
async fn two_authenticated_oaf_connections() {
    isolated("two_authenticated_oaf_connections", isolated_phone_pair()).await;
}

#[tokio::test]
async fn usb_scp_pairing_and_oaf_confirmation() {
    isolated("usb_scp_pairing_and_oaf_confirmation", usb_pairing()).await;
}

async fn isolated(test: &str, run: impl std::future::Future<Output = ()>) {
    if std::env::var("OPPO_TEST_PHONE_PAIR").as_deref() == Ok(test) {
        tokio::time::timeout(Duration::from_secs(15), run)
            .await
            .unwrap();
        println!("simulation passed");
        return;
    }
    let dir = std::env::temp_dir().join(format!("oppo-phones-{}", rand::random::<u64>()));
    std::fs::create_dir_all(&dir).unwrap();
    let output = std::process::Command::new(std::env::current_exe().unwrap())
        .args([
            "--exact",
            &format!("peers_integration::{test}"),
            "--nocapture",
        ])
        .env("OPPO_TEST_PHONE_PAIR", test)
        .env("OPPO_CONFIG_DIR", dir.join("config"))
        .env("OPPO_RUNTIME_DIR", dir.join("run"))
        .env("OPPO_DOWNLOAD_DIR", dir.join("downloads"))
        .env("XDG_CACHE_HOME", dir.join("cache"))
        .env("DBUS_SESSION_BUS_ADDRESS", "unix:path=/dev/null")
        .output()
        .unwrap();
    std::fs::remove_dir_all(dir).unwrap();
    assert!(
        output.status.success()
            && String::from_utf8_lossy(&output.stdout).contains("simulation passed"),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
}

async fn frame(stream: &mut TcpStream) -> Vec<u8> {
    let n = stream.read_u16().await.unwrap();
    let mut msg = vec![0; n as usize];
    stream.read_exact(&mut msg).await.unwrap();
    msg
}

async fn phone(address: SocketAddr, id: &str, key: &[u8]) -> TcpStream {
    let mut stream = TcpStream::connect(address).await.unwrap();
    assert_eq!(frame(&mut stream).await[0], 1);
    let tc = 13245i64;
    let qc = [4u8; 8];
    let proof = |nonce: &[u8]| {
        let mut mac = Hmac::<Sha512>::new_from_slice(key).unwrap();
        mac.update(nonce);
        mac.update(&tc.to_le_bytes());
        mac.finalize().into_bytes()[..8].to_vec()
    };
    let mut req = vec![0x10, 2];
    req.extend(qc);
    req.extend(tc.to_be_bytes());
    req.extend(proof(&qc));
    req.extend(hex::decode(id).unwrap());
    req.extend([1; 6]);
    stream.write_all(&oaf::frame_tcp(&req)).await.unwrap();
    let reply = frame(&mut stream).await;
    assert_eq!(&reply[..3], &[0x11, 2, 0]);
    let qs = reply[3..11].try_into().unwrap();
    assert_eq!(&reply[19..], &oaf::compute_ksc_rs(key, &qc, &qs, tc + 1));
    let mut confirm = vec![0x12, 2, 0];
    confirm.extend(proof(&qs));
    stream.write_all(&oaf::frame_tcp(&confirm)).await.unwrap();
    assert_eq!(
        oaf::TlHeader::decode(&frame(&mut stream).await, false)
            .unwrap()
            .0
            .session_id,
        oaf::session_id::CAPEX
    );
    stream
}

async fn isolated_phone_pair() {
    paths::initialize().unwrap();
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let peers = peers::Peers::new(paths::runtime_dir());
    let a = "022222222222";
    let b = "024444444444";
    let mut store = store::PairedDeviceStore::default();
    for (id, key) in [(a, [3; 16]), (b, [5; 16])] {
        store.stage(store::PairedDevice {
            device_id: id.into(),
            ksc_hex: hex::encode(key),
            ..Default::default()
        });
    }
    assert!(store::PairedDeviceStore::load().devices.is_empty());
    let store = Arc::new(RwLock::new(store));
    let (commands, _) = tokio::sync::broadcast::channel(16);
    let policy = seamless::SenselessPolicy::load().unwrap();
    let server = tokio::spawn(serve_datatrans(
        listener,
        false,
        store.clone(),
        "PC".to_string(),
        commands.clone(),
        peers.clone(),
        policy.clone(),
    ));
    let mut first = phone(addr, a, &[3; 16]).await;
    let mut second = phone(addr, b, &[5; 16]).await;
    assert_eq!(store::PairedDeviceStore::load().devices.len(), 2);
    assert!(peers.selected(a).is_some() && peers.contains(b));
    commands.send(peers.scoped(&format!("select {b}"))).unwrap();
    while peers.selected(b).is_none() {
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
    commands.send(peers.scoped("disconnect")).unwrap();
    assert_eq!(second.read(&mut [0; 8]).await.unwrap(), 0);
    while peers.contains(b) {
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
    assert!(peers.selected(a).is_some());
    assert!(policy.blocked_today(b) && !policy.blocked_today(a));
    store.write().await.forget(b).unwrap();
    let saved = store::PairedDeviceStore::load();
    assert_eq!(saved.devices.len(), 1);
    assert_eq!(saved.find_ksc_by_device_id(a), Some(vec![3; 16]));
    assert!(saved.find_ksc_by_device_id(b).is_none());
    commands.send(peers.scoped("disconnect")).unwrap();
    assert_eq!(first.read(&mut [0; 8]).await.unwrap(), 0);
    server.abort();
}

const USB_ID: &str = "02112233AAAA";
const USB_KEY: [u8; 16] = [7; 16];

async fn scp_phone(listener: TcpListener, accept: bool) {
    use scp::msg_type::*;
    let (mut stream, _) = listener.accept().await.unwrap();
    let mut buf = Vec::new();
    for expected in [HELLO, SYNC] {
        let req = read_one_scp_frame(&mut stream, &mut buf).await.unwrap();
        let message = scp::ScpWrapData::decode(&*req.payload).unwrap();
        assert_eq!(message.msg_type, expected);
        let reply = if expected == HELLO {
            let hello = scp::ScpHelloData::decode(&*message.data).unwrap();
            assert_eq!(hello.channel_name, "active_connection");
            scp::build_hello_response(&req, &hello)
        } else {
            let sync = scp::ScpSyncData::decode(&*message.data).unwrap();
            assert_eq!(sync.key_type, scp::key_type::UKEY2);
            assert_eq!(sync.active_trigger_mode, 1);
            assert_eq!(sync.device_type, 11);
            assert_eq!(
                scp::ScpCustomPort::decode(&*sync.custom_data).unwrap().port,
                46890
            );
            let response = scp::ScpSyncData {
                device_name: "Test USB".into(),
                device_type: 10,
                key_type: sync.key_type,
                ..Default::default()
            };
            scp::build_wrap_frame(&req, SYNC, response.encode_to_vec())
        };
        stream.write_all(&reply).await.unwrap();
    }
    let req = read_one_scp_frame(&mut stream, &mut buf).await.unwrap();
    let init = scp::ScpWrapData::decode(&*req.payload).unwrap();
    assert_eq!(init.msg_type, UKEY2_INIT);
    let (server, data) = ukey2::Ukey2Server::handle_client_init(&init.data).unwrap();
    stream
        .write_all(&scp::build_wrap_frame(&req, UKEY2_INIT, data))
        .await
        .unwrap();
    let req = read_one_scp_frame(&mut stream, &mut buf).await.unwrap();
    let finish = scp::ScpWrapData::decode(&*req.payload).unwrap();
    assert_eq!(finish.msg_type, UKEY2_FINISHED);
    let keys = server.handle_client_finished(&finish.data).unwrap();
    stream
        .write_all(&scp::build_wrap_frame(&req, UKEY2_FINISHED, vec![]))
        .await
        .unwrap();

    let req = read_one_scp_frame(&mut stream, &mut buf).await.unwrap();
    let (body, _) = keys.decrypt_scp(&req.payload).unwrap();
    let wrap = scp::ScpWrapData::decode(&*body).unwrap();
    assert_eq!(wrap.msg_type, SYNC_SECURE);
    let pc = scp::ScpSyncSecure::decode(&*wrap.data).unwrap();
    assert_eq!(pc.device_id, paths::device_id());
    assert_eq!(pc.ksc.len(), 16);
    // An unknown USB phone must not be given the LAN peer's credentials.
    assert!(pc.ksc != [3; 16]);
    let response = scp::ScpSyncSecure {
        device_id: USB_ID.into(),
        ksc: USB_KEY.to_vec(),
        ksc_alias: vec![1; 6],
    };
    let wrap = scp::ScpWrapData {
        msg_type: SYNC_SECURE,
        data: response.encode_to_vec(),
    };
    let ct = keys.encrypt_scp(&wrap.encode_to_vec(), true).unwrap();
    stream
        .write_all(&scp::build_encrypted_wrap_frame(
            &req,
            SYNC_SECURE,
            vec![],
            ct,
        ))
        .await
        .unwrap();
    let req = read_one_scp_frame(&mut stream, &mut buf).await.unwrap();
    assert_eq!(keys.decrypt_scp(&req.payload).unwrap().0, b"interact hello");
    let ct = keys
        .encrypt_scp(if accept { b"accept" } else { b"reject" }, true)
        .unwrap();
    stream
        .write_all(&scp::build_encrypted_wrap_frame(&req, 0, vec![], ct))
        .await
        .unwrap();
}

async fn usb_pairing() {
    paths::initialize().unwrap();
    let peers = peers::Peers::new(paths::runtime_dir());
    let store = Arc::new(RwLock::new(store::PairedDeviceStore::default()));
    let policy = seamless::SenselessPolicy::load().unwrap();
    let (commands, _) = tokio::sync::broadcast::channel(32);
    let lan = "022222222222";
    let lan_listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let lan_addr = lan_listener.local_addr().unwrap();
    let lan_server = tokio::spawn(serve_datatrans(
        lan_listener,
        false,
        store.clone(),
        "PC".to_string(),
        commands.clone(),
        peers.clone(),
        policy.clone(),
    ));
    store.write().await.stage(store::PairedDevice {
        device_id: lan.into(),
        ksc_hex: hex::encode([3; 16]),
        ..Default::default()
    });
    let _lan_stream = phone(lan_addr, lan, &[3; 16]).await;
    let oaf = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = oaf.local_addr().unwrap();
    let server = tokio::spawn(serve_datatrans(
        oaf,
        true,
        store.clone(),
        "PC".to_string(),
        commands.clone(),
        peers.clone(),
        policy.clone(),
    ));
    // Declining a replug must not reconnect or replace the saved pairing.
    let event = paths::runtime_file("oplus-connectd-connection.json");
    for accept in [false, true, false] {
        let before = store::PairedDeviceStore::load();
        if event.exists() {
            std::fs::remove_file(&event).unwrap();
        }
        let tcp = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = tcp.local_addr().unwrap().port();
        let link = peers.usb.mock_loopback(port).await;
        let server = tokio::spawn(scp_phone(tcp, accept));
        let dial = connect_to_phone_scp(
            "127.0.0.1",
            port,
            "PC",
            &store::PairedDevice::default(),
            store.clone(),
            OutboundAuthentication::for_target(Some(link.clone()), &link.ip),
            &peers,
        )
        .await;
        server.await.unwrap();
        let status: serde_json::Value = serde_json::from_slice(&std::fs::read(&event).unwrap()).unwrap();
        assert_eq!(status["status"], "usb_confirm");
        assert_eq!(store::PairedDeviceStore::load().devices.len(), before.devices.len());
        let owner = peers.usb.for_peer(USB_ID, addr.ip(), true).await;
        if !accept {
            assert!(dial.is_err() && owner.is_none());
            assert!(!peers.contains(USB_ID));
            assert_eq!(store.read().await.find_ksc_by_device_id(USB_ID), before.find_ksc_by_device_id(USB_ID));
            assert_eq!(store::PairedDeviceStore::load().find_ksc_by_device_id(USB_ID), before.find_ksc_by_device_id(USB_ID));
            continue;
        }
        assert_eq!(dial.unwrap(), USB_ID);
        assert!(Arc::ptr_eq(&link, &owner.unwrap()));
        let mut usb_stream = phone(addr, USB_ID, &USB_KEY).await;
        drop(link);
        assert!(peers.selected(lan).is_some() && peers.contains(USB_ID));
        let status: serde_json::Value = serde_json::from_slice(
            &std::fs::read(paths::runtime_dir().join("oplus-connectd-state.json")).unwrap(),
        )
        .unwrap();
        assert_eq!(status["devices"][1]["transport"], "usb");
        assert_eq!(status["devices"][1]["device_type"], 10);
        assert_eq!(status["devices"][0]["device_type"], 8);
        let saved = store::PairedDeviceStore::load();
        assert_eq!(saved.devices[USB_ID].device_name, "Test USB");
        assert_eq!(saved.devices[USB_ID].device_type, 10);
        assert_eq!(saved.find_ksc_by_device_id(lan), Some(vec![3; 16]));
        commands
            .send(peers.scoped(&format!("peer {USB_ID} disconnect")))
            .unwrap();
        assert_eq!(usb_stream.read(&mut [0; 8]).await.unwrap(), 0);
        while peers.contains(USB_ID) {
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
        assert!(peers.selected(lan).is_some());
    }
    server.abort();
    lan_server.abort();
}
