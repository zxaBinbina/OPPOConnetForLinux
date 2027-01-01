use super::*;

use crate::{
    oshare_transfer::{build_mtls_server_config, tests::test_identity},
    peers::Peers,
};
use std::sync::Arc;
use tokio::{
    io::{AsyncBufReadExt, BufReader},
    net::{TcpStream, UnixListener},
};
use tokio_rustls::TlsAcceptor;

const ID: &str = "021122334455";
const NAME: &str = "/storage/emulated/0/DCIM/示例片段.mp4";
const PROFILE: &str = "app:oshare.mac.agent";
const BLOCK: usize = 5242880;

fn authorize(router: &mut OShareRouter) -> Result<()> {
    router.peer_device_id = ID.into();
    router.register_service(PROFILE, &[10], &[104]);
    router.service_accepted(PROFILE, &[10]);
    let (_, mut packet) = router
        .management_query(std::time::Instant::now() + Duration::from_secs(7))
        .unwrap();
    for permission in [3, 1] {
        let req: Value = serde_json::from_slice(&packet)?;
        let response = json!({"api":"app.permissions","sessionId":req["sessionId"],"statusCode":0,"result":{"result":permission}});
        let result = router.handle_data(10, response.to_string().as_bytes());
        if permission == 3 {
            packet = result[0].clone();
        }
    }
    assert!(router.management_ready() && router.init_info.is_none());
    Ok(())
}

#[test]
fn request_is_limited_to_checked_shared_videos() {
    let mut request = Request {
        key: "2".repeat(32),
        selection: 1,
        path: NAME.into(),
        size: 9000,
    };
    assert_eq!(request.format(), Some("mp4"));
    for invalid in [
        "/etc/test.mp4",
        "/storage/emulated/0/file.txt",
        "/storage/emulated/0/Download/../video.mp4",
        "/storage/emulated/0/Android/data/demo.mp4",
        "/storage/emulated/0/not\nthis.mp4",
    ] {
        request.path = invalid.into();
        assert!(request.format().is_none());
    }
    request.path = "/storage/1234-ABCD/电话.MKV".into();
    assert_eq!(request.format(), Some("mkv"));
    request.size = 0;
    assert!(request.format().is_none());
    request.size = 8000;
    request.key = "/".repeat(32);
    assert!(request.format().is_none());
    assert!(video_identity(&json!({"statusCode":0,"result": {"port":80}})).is_err());
    assert!(
        crate::peers::oshare_event(ID, br#"{"api":"video.request","statusCode":-1}"#).is_none()
    );
}

async fn player(port: u16, method: &str, path: &str, headers: &str) -> Result<(String, Vec<u8>)> {
    let mut socket = TcpStream::connect(("127.0.0.1", port)).await?;
    socket
        .write_all(
            format!("{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n{headers}\r\n")
                .as_bytes(),
        )
        .await?;
    let mut data = Vec::new();
    timeout(Duration::from_secs(5), socket.read_to_end(&mut data)).await??;
    let pos = data
        .windows(4)
        .position(|bytes| bytes == b"\r\n\r\n")
        .context("no response")?;
    let body = data.split_off(pos + 4);
    Ok((String::from_utf8(data)?, body))
}

async fn android(
    listener: TcpListener,
    info: OShareInitInfo,
    id: String,
    bytes: Arc<Vec<u8>>,
    offsets: Vec<usize>,
) -> Result<()> {
    let accept = TlsAcceptor::from(build_mtls_server_config(&info)?);
    for start in offsets {
        let mut stream = BufReader::new(accept.accept(listener.accept().await?.0).await?);
        let mut headers = String::new();
        loop {
            ensure!(stream.read_line(&mut headers).await? > 0);
            if headers.ends_with("\r\n\r\n") {
                break;
            }
        }
        ensure!(headers.starts_with(&format!("GET /video?id={id} HTTP/1.1\r\n")));
        ensure!(headers.contains(&format!("\r\nRange: bytes={start}-\r\n")));
        let len = if start == 0 {
            1025
        } else {
            BLOCK.min(bytes.len() - start)
        };
        let response=format!("HTTP/1.1 206 Partial Content\r\ncontent-length: {len}\r\nContent-Range: bytes {start}-{}/{}\r\nlength: {}\r\n\r\n",start+len-1,bytes.len(),bytes.len());
        stream.get_mut().write_all(response.as_bytes()).await?;
        stream
            .get_mut()
            .write_all(&bytes[start..start + len])
            .await?;
        stream.get_mut().shutdown().await?;
    }
    Ok(())
}

#[tokio::test]
async fn preview_over_real_mutual_tls_seeks_across_blocks_and_ends_with_ui_or_peer() -> Result<()> {
    let directory = std::env::temp_dir().join(format!("oppo-video-{}", rand::random::<u64>()));
    let peers = Peers::new(directory.clone());
    let ip = "127.0.0.1".parse()?;
    let owner = peers.register(ID, ip, false).unwrap();
    let other = peers.register("02FFEEDDCCBB", ip, false).unwrap();
    let selection = peers.selected(ID).unwrap();
    let mut router = OShareRouter::default();
    let mut preview = Preview::default();
    let mut binary = vec![0; BLOCK + 7000];
    for (i, v) in binary.iter_mut().enumerate() {
        *v = (i % 251) as u8;
    }
    binary[4..8].copy_from_slice(b"ftyp");
    let data = Arc::new(binary);
    let key = "2".repeat(32);
    let local = UnixListener::bind(directory.join(format!("video-{key}.sock")))?;
    let request = json!({"selection":selection,"key":key,"path":NAME,"size":data.len()});
    let arg = request.to_string();
    assert!(preview
        .start_at(&arg, &router, &peers, ip, &directory)
        .await
        .is_none());
    authorize(&mut router)?;
    let mut bad = request;
    bad["selection"] = json!(selection + 1);
    assert!(preview
        .start_at(&bad.to_string(), &router, &peers, ip, &directory)
        .await
        .is_none());
    let info = test_identity()?;
    for exit in ["dialog", "permission", "device"] {
        let (sid, payload) = preview
            .start_at(&arg, &router, &peers, ip, &directory)
            .await
            .unwrap();
        assert_eq!(sid, 10);
        let (socket, _) = local.accept().await?;
        let mut input = BufReader::new(socket);
        let request: Value = serde_json::from_slice(&payload)?;
        assert_eq!(request["body"]["videoPath"], NAME);
        assert_eq!(request["api"], "video.request");
        assert!(!String::from_utf8_lossy(&payload).contains(&key));
        let id = request["body"]["videoId"].as_str().unwrap().to_owned();
        assert_eq!(id.len(), 10);
        let listener = TcpListener::bind((ip, 0)).await?;
        let mut offer = json!({"api":"video.request","sessionId":"old","statusCode":0,
            "result":{"ip":"192.0.2.33","port":listener.local_addr()?.port(),
                     "caCert":info.ca_cert,"clientCert":info.client_cert,"clientPriKey":info.client_pri_key}});
        preview.receive(offer.to_string().as_bytes(), &router, &peers);
        assert!(preview.0.as_ref().unwrap().offer.is_some());
        offer["sessionId"] = request["sessionId"].clone();
        let phone = tokio::spawn(android(
            listener,
            info.clone(),
            id,
            data.clone(),
            if exit == "dialog" {
                vec![0, 1025, BLOCK + 1025]
            } else {
                vec![0]
            },
        ));
        preview.receive(offer.to_string().as_bytes(), &router, &peers);
        assert!(preview.0.as_ref().unwrap().offer.is_none());
        let mut line = String::new();
        timeout(Duration::from_secs(5), input.read_line(&mut line)).await??;
        let endpoint: Value = serde_json::from_str(&line)?;
        let path = endpoint["path"].as_str().unwrap();
        let port = endpoint["port"].as_u64().unwrap() as u16;
        assert!(path.ends_with("/clip.mp4") && !line.contains("cert") && !line.contains("DCIM"));
        let (head, body) = player(port, "HEAD", path, "").await?;
        assert!(head.contains("200 OK") && head.contains("no-store") && body.is_empty());
        if exit == "dialog" {
            for (method, target, extra) in [
                ("GET", "/other", ""),
                ("POST", path, ""),
                ("GET", path, "Origin: https://example.org\r\n"),
                ("GET", path, "Host: example.org\r\n"),
            ] {
                assert!(player(port, method, target, extra).await?.0.contains("404"));
            }
            assert!(player(port, "GET", path, "Range: bytes=0-1,3-4\r\n")
                .await?
                .0
                .contains("416"));
            let (head, body) = player(port, "GET", path, "Range: bytes=1000-16383\r\n").await?;
            assert!(head.contains("206 Partial Content") && head.contains("bytes 1000-16383"));
            assert_eq!(body, data[1000..16384]);
            assert_eq!(
                player(port, "GET", path, "Range: bytes=5000-9000\r\n")
                    .await?
                    .1,
                data[5000..9001]
            );
            assert_eq!(player(port, "GET", path, "").await?.1, *data);
            assert_eq!(
                player(port, "GET", path, "Range: bytes=-777\r\n").await?.1,
                data[data.len() - 777..]
            );
        }
        timeout(Duration::from_secs(4), phone).await???;
        assert!(router.init_info.is_none());
        match exit {
            "dialog" => drop(input),
            "permission" => {
                router.handle_data(10, br#"{"api":"push.cross.switch","result":{"state":0}}"#);
                preview.sync(&router, &peers);
                assert!(preview.0.is_none());
                router = OShareRouter::default();
                authorize(&mut router)?;
            }
            _ => {
                assert!(peers.select("02FFEEDDCCBB"));
            }
        }
        timeout(Duration::from_secs(2), async {
            while TcpStream::connect((ip, port)).await.is_ok() {
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
        })
        .await?;
    }
    drop((owner, other));
    std::fs::remove_dir_all(directory)?;
    Ok(())
}

#[tokio::test]
async fn refuses_a_short_tls_read_or_playlist_hidden_under_a_video_name() -> Result<()> {
    for response in [
        &b"\x00\x00\x00\x18ftyp"[..],
        &b"#EXTM3U\n".repeat(129)[..1025],
    ] {
        let listener = TcpListener::bind(("127.0.0.1", 0)).await?;
        let mut info = test_identity()?;
        info.port = listener.local_addr()?.port();
        let accept = TlsAcceptor::from(build_mtls_server_config(&info)?);
        let body = response.to_vec();
        let mock = tokio::spawn(async move {
            let mut link = accept.accept(listener.accept().await?.0).await?;
            ensure!(link.read(&mut [0; 512]).await? > 0);
            link.write_all(b"HTTP/1.1 206 Partial Content\r\nContent-Length: 1025\r\nContent-Range: bytes 0-1024/9000\r\n\r\n").await?;
            link.write_all(&body).await?;
            link.shutdown().await?;
            Ok::<_, anyhow::Error>(())
        });
        assert!(
            http::Video::open("127.0.0.1".parse()?, info, "abc".into(), "mp4", 9000)
                .await
                .is_err()
        );
        mock.await??;
    }
    Ok(())
}
