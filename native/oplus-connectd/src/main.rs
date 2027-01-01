mod paths;
mod peers;
mod thumbnails;
mod material_flow;
#[cfg(test)]
mod peers_integration;
mod account;
mod ndsf;
mod trustring;
mod oob_client;
mod oob_server;
mod scp_connect;
use scp_connect::{connect_to_phone_scp, Cipher, OutboundAuthentication};
#[cfg(test)]
use scp_connect::read_one_scp_frame;
mod seamless;
mod ble_adv;
mod cast;
mod cast_webrtc;
mod expand_cast;
mod remote_media;
mod discovery;
mod usb_cast;
mod usb_tun;
mod usb;
mod clipboard;
mod databus;
mod notifications;
mod oaf;
mod oshare;
mod oshare_transfer;
mod transfers;
mod qr;
mod scp;
mod oobkey;
mod store;
mod ukey2;

use clap::Parser;
use prost::Message;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream, UdpSocket, UnixListener, UnixStream};
use tokio::sync::RwLock;
use tracing::{error, info, warn};

type SharedPeers = Arc<peers::Peers>;
type SharedStore = Arc<RwLock<store::PairedDeviceStore>>;

static OSHARE_RX_TX: std::sync::OnceLock<tokio::sync::broadcast::Sender<String>> =
    std::sync::OnceLock::new();
static DATABUS_RX_TX: std::sync::OnceLock<tokio::sync::broadcast::Sender<String>> =
    std::sync::OnceLock::new();
static DATABUS_REPLAY_CACHE: std::sync::OnceLock<std::sync::Mutex<Vec<String>>> =
    std::sync::OnceLock::new();

#[derive(Parser, Debug)]
#[command(name = "oplus-connectd", about = "Clean-room Linux O+ Connect daemon")]
struct Args {
    /// Isolated Portal/PipeWire remote media worker (JSON over stdin/stdout)
    #[arg(long)]
    remote_media: bool,
    /// Local LAN IPv4 address reachable by the ColorOS phone (auto-detected when empty)
    #[arg(long, default_value = "")]
    ip: String,

    /// TCP probe port (0x27a6)
    #[arg(long, default_value_t = 10150)]
    probe_port: u16,

    /// SCP LAN TCP port (0x27a8)
    #[arg(long, default_value_t = 10152)]
    scp_port: u16,

    /// Heartbeat TCP port
    #[arg(long, default_value_t = 10155)]
    heartbeat_port: u16,

    /// Current Wi-Fi SSID
    #[arg(long, default_value = "")]
    ssid: String,

    /// Display name shown on the phone
    #[arg(long, default_value = "Linux")]
    name: String,

    /// QR device type integer (6=PC, 11=MACBOOK, 12=IMAC)
    #[arg(long, default_value_t = 11)]
    d_type: i32,

    /// QR protocol version integer
    #[arg(long, default_value_t = 1)]
    ver: i32,

    /// Send a single CLI command to a running oplus-connectd via its Unix control socket and exit
    #[arg(long)]
    send: Option<String>,

    /// Control Unix socket path
    #[arg(long, default_value = "")]
    ctl_sock: String,

    /// Base QR URL (auto-selected from the signed-in account when empty)
    #[arg(long, default_value = "")]
    base_url: String,
}

#[cfg(test)]
mod seamless_integration_tests {
    use super::*;

    struct PolicyFixture {
        directory: std::path::PathBuf,
        policy: Arc<seamless::SenselessPolicy>,
    }

    impl PolicyFixture {
        fn new() -> Self {
            let directory = std::env::temp_dir().join(format!("oppo-inbound-policy-{}-{:016x}",
                std::process::id(), rand::random::<u64>()));
            std::fs::create_dir_all(&directory).unwrap();
            let policy = seamless::SenselessPolicy::from_paths(directory.join("blacklist.json"), directory.join("config.json")).unwrap();
            policy.set_account(Some("test-domain:test-user"), false);
            policy.set_network_online(true);
            Self { directory, policy }
        }
    }

    impl Drop for PolicyFixture {
        fn drop(&mut self) { let _ = std::fs::remove_dir_all(&self.directory); }
    }

    #[test]
    fn local_lan_packet_uses_its_identity_real_ports_and_method_specific_headers() {
        let packet = build_lan_sdp_packet_with_digest("SENSELESS", "测试电脑\r\nAD: DEADED", "192.168.1.2",
            Some("04810748FDFF"), 10251, 10252, "abcdef", "02810748FDFE");
        let decoded = discovery::parse_lan_sdp_packet(&packet).unwrap();
        assert_eq!(decoded.pdid, "02810748FDFE");
        assert_eq!(decoded.ad.as_deref(), Some("ABCDEF"));
        assert_eq!(decoded.dsp, Some(10251));
        assert_eq!(decoded.csp, Some(10252));
        assert_eq!(decoded.nsdata, None);
        assert_eq!(packet.matches("\r\nAD:").count(), 1);
        assert!(packet.contains("\r\nDLT: 04810748FDFF\r\n"));
        let ack = build_lan_sdp_packet_with_digest("SENSELESS-ACK", "电脑", "192.168.1.2",
            None, 10251, 10252, "ABCDEF", "02810748FDFE");
        assert_eq!(discovery::parse_lan_sdp_packet(&ack).unwrap().nsdata.as_deref(), Some(""));
        let anonymous = build_lan_sdp_packet_with_digest("ANNOUNCE", "电脑", "invalid\r\nPDID: fake",
            Some("invalid\r\nAD: fake"), 10251, 10252, "invalid", "02810748FDFE");
        assert_eq!(discovery::parse_lan_sdp_packet(&anonymous).unwrap().ad.as_deref(), Some("000000"));
        assert!(!anonymous.contains("DLT:"));
    }

    #[test]
    fn anonymous_query_can_request_identity_but_cannot_supply_conflicting_identity() {
        let query = "QUERY * HTTP/1.1\r\nMAN: \"sdp/1\"\r\nNS: scp.device\r\n\r\n";
        assert!(is_anonymous_lan_query(query));
        assert!(discovery::parse_lan_sdp_packet(query).is_none());
        for invalid in [query.replace("scp.device", "other.device"), query.replace("\r\n\r\n", "\r\nNS: scp.device\r\n\r\n"),
                        query.replace("\r\n\r\n", "\r\nPDID: invalid\r\n\r\n"), query.replace("QUERY", "SENSELESS"), query.replace("\r\n", "\n")] {
            assert!(!is_anonymous_lan_query(&invalid));
        }
    }

    #[tokio::test]
    async fn tcp_lan_probe_collects_fragmented_utf8_and_rejects_oversize() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let address = listener.local_addr().unwrap();
        let receiver = tokio::spawn(async move {
            let (mut stream, _) = listener.accept().await.unwrap();
            read_lan_probe_packet(&mut stream).await
        });
        let mut client = TcpStream::connect(address).await.unwrap();
        let packet = "QUERY * HTTP/1.1\r\nMAN: \"sdp/1\"\r\nNS: scp.device\r\nDN: 测试电脑\r\n\r\n";
        let split = packet.find('测').unwrap() + 1;
        client.write_all(&packet.as_bytes()[..split]).await.unwrap();
        tokio::task::yield_now().await;
        client.write_all(&packet.as_bytes()[split..]).await.unwrap();
        assert_eq!(receiver.await.unwrap().unwrap(), packet);

        let listener = TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let address = listener.local_addr().unwrap();
        let receiver = tokio::spawn(async move {
            let (mut stream, _) = listener.accept().await.unwrap();
            read_lan_probe_packet(&mut stream).await
        });
        let mut client = TcpStream::connect(address).await.unwrap();
        client.write_all(&vec![b'X'; 4097]).await.unwrap();
        assert!(receiver.await.unwrap().is_err());
    }

    #[tokio::test]
    async fn tcp_lan_probe_deadline_is_not_renewed_by_trickling_bytes() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let address = listener.local_addr().unwrap();
        let receiver = tokio::spawn(async move {
            let (mut stream, _) = listener.accept().await.unwrap();
            read_lan_probe_packet(&mut stream).await
        });
        let mut client = TcpStream::connect(address).await.unwrap();
        let sender = tokio::spawn(async move {
            let mut tick = tokio::time::interval(std::time::Duration::from_millis(100));
            loop {
                tick.tick().await;
                if client.write_all(b"X").await.is_err() { break; }
            }
        });
        let result = tokio::time::timeout(std::time::Duration::from_secs(5), receiver).await.unwrap().unwrap();
        sender.abort();
        assert!(result.unwrap_err().to_string().contains("deadline"));
    }

    #[tokio::test]
    async fn inbound_scp_lease_stays_held_until_disconnect_then_releases() {
        let fixture = PolicyFixture::new();
        let listener = TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let address = listener.local_addr().unwrap();
        let mut client = TcpStream::connect(address).await.unwrap();
        let (server, _) = listener.accept().await.unwrap();
        let mut lease = fixture.policy.try_manual("", "127.0.0.1", seamless::Direction::Inbound).unwrap();
        let policy = fixture.policy.clone();
        let peers = peers::Peers::new(fixture.directory.clone());
        let handler = tokio::spawn(async move {
            tokio::select! {
                _ = lease.cancelled() => {},
                _ = handle_scp_client(server, "Test PC".to_string(), Arc::new(RwLock::new(store::PairedDeviceStore::default())), policy, peers) => {},
            }
        });
        let hello = scp::ScpHelloData {
            seq_id: 10, channel_name: "test".to_string(), package_name: "test".to_string(),
            field4: String::new(), field5: String::new(),
        };
        let frame = scp::ScpFrame {
            b0: 0x40, b1: 0x30, flags_or_type: 0, reserved: 0, session_id: 1,
            payload: scp::ScpWrapData { msg_type: scp::msg_type::HELLO, data: hello.encode_to_vec() }.encode_to_vec(),
        };
        client.write_all(&frame.encode()).await.unwrap();
        let response = read_one_scp_frame(&mut client, &mut Vec::new()).await.unwrap();
        assert_eq!(scp::ScpWrapData::decode(response.payload.as_slice()).unwrap().msg_type, scp::msg_type::HELLO);
        assert!(matches!(fixture.policy.try_manual("", "127.0.0.1", seamless::Direction::Outbound),
            Err(seamless::BlockReason::ConnectionInProgress)));
        let disconnect = scp::ScpFrame {
            payload: scp::ScpWrapData { msg_type: scp::msg_type::DISCONNECT,
                data: scp::ScpDisconnectData { seq_id: 11, disconnect_code: 0, disconnect_reason: "test finished".to_string() }.encode_to_vec(),
            }.encode_to_vec(),
            ..frame
        };
        client.write_all(&disconnect.encode()).await.unwrap();
        tokio::time::timeout(std::time::Duration::from_secs(1), handler).await.unwrap().unwrap();
        assert!(fixture.policy.try_manual("", "127.0.0.1", seamless::Direction::Outbound).is_ok());
    }

    #[tokio::test]
    async fn inbound_scp_unfinished_handshake_deadline_is_not_reset_by_reads() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let address = listener.local_addr().unwrap();
        let mut client = TcpStream::connect(address).await.unwrap();
        let (mut server, _) = listener.accept().await.unwrap();
        let deadline = tokio::time::Instant::now() + std::time::Duration::from_millis(100);
        let mut buffer = [0u8; 16];
        client.write_all(b"X").await.unwrap();
        assert_eq!(read_scp_chunk(&mut server, &mut buffer, deadline, false).await.unwrap(), 1);
        tokio::time::sleep_until(deadline + std::time::Duration::from_millis(20)).await;
        client.write_all(b"Y").await.unwrap();
        assert_eq!(read_scp_chunk(&mut server, &mut buffer, deadline, false).await.unwrap_err().kind(),
            std::io::ErrorKind::TimedOut);
        // An accepted session switches to an idle timeout instead of retaining
        // the expired handshake deadline, and the queued byte remains intact.
        assert_eq!(tokio::time::timeout(std::time::Duration::from_secs(1),
            read_scp_chunk(&mut server, &mut buffer, deadline, true)).await.unwrap().unwrap(), 1);
        assert_eq!(buffer[0], b'Y');
    }

    #[tokio::test]
    async fn oshare_ui_count_clears_immediately_after_client_disconnect() {
        let fixture = PolicyFixture::new();
        let clients = Arc::new(AtomicUsize::new(0));
        let (mut client, server) = UnixStream::pair().unwrap();
        let (_events, receiver) = tokio::sync::broadcast::channel::<String>(1);
        let (commands, mut command_receiver) = tokio::sync::broadcast::channel::<String>(1);
        let handler = tokio::spawn(serve_oshare_bridge(server, commands, receiver, clients.clone(), fixture.policy.clone()));
        client.write_all(b"{}\n").await.unwrap();
        assert_eq!(tokio::time::timeout(std::time::Duration::from_secs(1), command_receiver.recv()).await.unwrap().unwrap(), "oshare_raw {}");
        assert_eq!(clients.load(Ordering::SeqCst), 1);
        assert!(fixture.policy.discovery_allowed());
        drop(client);
        tokio::time::timeout(std::time::Duration::from_secs(1), handler).await.unwrap().unwrap();
        assert_eq!(clients.load(Ordering::SeqCst), 0);
        assert!(!fixture.policy.discovery_allowed());
    }

    #[tokio::test]
    async fn oshare_ui_count_clears_when_forwarder_lags_with_reader_still_open() {
        let fixture = PolicyFixture::new();
        let clients = Arc::new(AtomicUsize::new(0));
        let (mut client, server) = UnixStream::pair().unwrap();
        let (events, receiver) = tokio::sync::broadcast::channel::<String>(1);
        let (commands, mut command_receiver) = tokio::sync::broadcast::channel::<String>(1);
        let handler = tokio::spawn(serve_oshare_bridge(server, commands, receiver, clients.clone(), fixture.policy.clone()));
        client.write_all(b"{}\n").await.unwrap();
        let _ = tokio::time::timeout(std::time::Duration::from_secs(1), command_receiver.recv()).await.unwrap().unwrap();
        assert_eq!(clients.load(Ordering::SeqCst), 1);
        // No awaits between sends: the one-item forwarding queue is guaranteed
        // to lag while the client continues to hold its writing half open.
        for _ in 0..8 { events.send("{}".to_string()).unwrap(); }
        tokio::time::timeout(std::time::Duration::from_secs(1), handler).await.unwrap().unwrap();
        assert_eq!(clients.load(Ordering::SeqCst), 0);
        assert!(!fixture.policy.discovery_allowed());
        assert_eq!(tokio::time::timeout(std::time::Duration::from_secs(1), client.read(&mut [0u8;1])).await.unwrap().unwrap(), 0);
    }
}

async fn read_scp_chunk(
    stream: &mut TcpStream,
    buffer: &mut [u8],
    handshake_deadline: tokio::time::Instant,
    interaction_accepted: bool,
) -> std::io::Result<usize> {
    let now = tokio::time::Instant::now();
    if !interaction_accepted && now >= handshake_deadline {
        return Err(std::io::Error::new(std::io::ErrorKind::TimedOut, "SCP handshake deadline exceeded"));
    }
    let deadline = if interaction_accepted { now + std::time::Duration::from_secs(60) } else { handshake_deadline };
    tokio::time::timeout_at(deadline, stream.read(buffer)).await
        .map_err(|_| std::io::Error::new(std::io::ErrorKind::TimedOut,
            if interaction_accepted { "SCP idle deadline exceeded" } else { "SCP handshake deadline exceeded" }))?
}

fn suppress_manual_reconnect(policy: &seamless::SenselessPolicy, device_id: &str) -> std::io::Result<()> {
    // UI account-file updates can precede their asynchronous `account sync`
    // command. Scope this user action to the current identity before persisting.
    let identity = account::identity_scope();
    policy.set_account(identity.as_deref(), account::auth_ready());
    policy.manual_disconnect(device_id, false)
}

async fn handle_scp_client(
    mut stream: TcpStream,
    pc_name: String,
    device_store: SharedStore,
    policy: Arc<seamless::SenselessPolicy>,
    peers: SharedPeers,
) {
    let peer = stream.peer_addr().ok();
    info!("SCP TCP connection accepted from {:?}", peer);
    let mut rx_buf = Vec::with_capacity(65536);
    let mut tmp = vec![0u8; 65536];
    let mut ukey2_state: Option<ukey2::Ukey2Server> = None;
    let mut session_keys: Option<Cipher> = None;
    let oob_session = account::read_session();
    let now = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).ok();
    let oob_credentials = oob_session.as_ref().and_then(|session| now.and_then(|time|
        trustring::credentials_for_session(session, time.as_secs_f64()))).filter(|value| value.registered);
    let oob_scope = account::identity_scope();
    let mut oob_state = None;
    let mut selected_key_type = scp::key_type::EMPTY;
    let mut automatic = false;
    let mut scp_session_id = None;
    let mut peer_device_name = String::new();
    let mut peer_model_id = String::new();
    let mut peer_protocol_id = String::new();
    let handshake_deadline = tokio::time::Instant::now() + std::time::Duration::from_secs(60);
    let mut candidate: Option<store::PairedDevice> = None;

    loop {
        match read_scp_chunk(&mut stream, &mut tmp, handshake_deadline, false).await {
            Ok(0) => {
                info!("SCP peer {:?} closed connection", peer);
                break;
            }
            Ok(n) => {
                rx_buf.extend_from_slice(&tmp[..n]);
                while let Some((frame, consumed)) = scp::ScpFrame::parse(&rx_buf) {
                    rx_buf.drain(..consumed);
                    if frame.b0 != 0x40 || frame.b1 & 0x04 != 0
                        || scp_session_id.is_some_and(|id| id != frame.session_id) {
                        warn!("SCP rejected invalid client frame binding"); return;
                    }
                    scp_session_id = Some(frame.session_id);
                    if selected_key_type == scp::key_type::OOBKEY
                        && (account::read_session().as_ref() != oob_session.as_ref() || !account::auth_ready()) {
                        info!("Inbound OOB stopped after account credentials changed"); return;
                    }
                    let is_enc = (frame.b1 & 0x08) != 0
                        || (selected_key_type == scp::key_type::OOBKEY && session_keys.is_some());
                    let struct_type = frame.b1 & 0x03;
                    info!(
                        "SCP RX frame: b0=0x{:02x} b1=0x{:02x} enc={} struct={} flags=0x{:04x} sid=0x{:08x} payload={}B",
                        frame.b0,
                        frame.b1,
                        is_enc,
                        struct_type,
                        frame.flags_or_type,
                        frame.session_id,
                        frame.payload.len()
                    );
                    let payload_bytes: Vec<u8> = if is_enc {
                        if let Some(ref keys) = session_keys {
                            match keys.decrypt_scp(&frame.payload) {
                                Ok((pt, which_key)) => {
                                    info!(
                                        "  *** DECRYPTED SCP PAYLOAD ({}B, using {}) ***",
                                        pt.len(),
                                        which_key
                                    );
                                    pt
                                }
                                Err(e) => {
                                    warn!("SCP decryption failed: {e}");
                                    continue;
                                }
                            }
                        } else {
                            warn!("Encrypted SCP frame arrived before authentication finished");
                            continue;
                        }
                    } else {
                        frame.payload.clone()
                    };
                    if struct_type != 0 {
                        let text = String::from_utf8_lossy(&payload_bytes);
                        info!(
                            "  -> RAW/INTERACT (struct={}): text={:?} hex={}",
                            struct_type,
                            text,
                            hex::encode(&payload_bytes)
                        );
                        if payload_bytes == b"interact hello"
                            || payload_bytes == b"reconnect interact hello"
                        {
                            if !is_enc || peer_protocol_id.is_empty() {
                                warn!("SCP ignored interaction before authenticated secure sync");
                                continue;
                            }
                            if automatic && (!policy.discovery_allowed() || !account::auth_ready()
                                || policy.blocked_today(&peer_protocol_id)) {
                                info!("Inbound automatic interaction blocked by current policy"); return;
                            }
                            if payload_bytes == b"reconnect interact hello"
                                && (peer_protocol_id.is_empty() || policy.blocked_today(&peer_protocol_id))
                            {
                                info!("SCP automatic reconnect suppressed after manual disconnect");
                                if let Some(ref keys) = session_keys {
                                    if let Ok(ciphertext) = keys.encrypt_scp(b"reject", false) {
                                        let rejection = scp::ScpFrame {
                                            b0: frame.b0, b1: frame.b1 | 0x0c,
                                            flags_or_type: 0, reserved: 0,
                                            session_id: frame.session_id, payload: ciphertext,
                                        }.encode();
                                        let _ = stream.write_all(&rejection).await;
                                    }
                                }
                                let _ = stream.shutdown().await;
                                return;
                            }
                            if let Some(ref keys) = session_keys {
                                match keys.encrypt_scp(b"accept", false) {
                                    Ok(ct) => {
                                        let resp = scp::ScpFrame {
                                            b0: frame.b0,
                                            b1: frame.b1 | 0x0c, // enc=1, isServer=1, preserve struct_type=1
                                            flags_or_type: 0,
                                            reserved: 0,
                                            session_id: frame.session_id,
                                            payload: ct,
                                        }
                                        .encode();
                                        info!("  <- TX Encrypted PairAction 'accept' ({}B)", resp.len());
                                        let Some(dev) = candidate.take() else { return; };
                                        let mut devices = device_store.write().await;
                                        if peers.contains(&dev.device_id) { return; }
                                        if let Err(error) = stream.write_all(&resp).await {
                                            warn!("SCP failed to send interaction acceptance: {error}");
                                            return;
                                        }
                                        devices.stage(dev);
                                        drop(devices);
                                        // ColorOS CloudProbeConnection listens on phone_ip:10153 (0x27a9)
                                        // for 2 seconds right after 'accept' to verify bidirectional LAN reachability.
                                        if let Some(peer_addr) = peer {
                                            let phone_ip = peer_addr.ip();
                                            tokio::spawn(async move {
                                                for attempt in 1..=6 {
                                                    match tokio::net::TcpStream::connect((phone_ip, 10153)).await {
                                                        Ok(_probe_stream) => {
                                                            info!("  -> CloudProbe TCP connected to {}:10153 (attempt {})!", phone_ip, attempt);
                                                            tokio::time::sleep(std::time::Duration::from_millis(200)).await;
                                                            break;
                                                        }
                                                        Err(e) => {
                                                            if attempt == 6 {
                                                                warn!("  CloudProbe to {}:10153 failed after 6 attempts: {}", phone_ip, e);
                                                            }
                                                            tokio::time::sleep(std::time::Duration::from_millis(150)).await;
                                                        }
                                                    }
                                                }
                                            });
                                        }
                                        // Keep the accepted socket alive while OAF connects, without
                                        // retaining the global pairing lease or processing a second
                                        // handshake on this connection.
                                        tokio::spawn(async move {
                                            let _ = read_scp_chunk(&mut stream, &mut tmp, handshake_deadline, true).await;
                                        });
                                        return;
                                    }
                                    Err(e) => warn!("  Failed encrypting 'accept': {e}"),
                                }
                            }
                        }
                        continue;
                    }
                    match scp::ScpWrapData::decode(payload_bytes.as_slice()) {
                        Ok(wrap) => {
                            info!("  ScpWrapData: msg_type={}, data={}B", wrap.msg_type, wrap.data.len());
                            match wrap.msg_type {
                                scp::msg_type::HELLO => {
                                    if let Ok(hello) = scp::ScpHelloData::decode(wrap.data.as_slice()) {
                                        info!("  -> ScpHelloData: {:?}", hello);
                                        let resp = scp::build_hello_response(&frame, &hello);
                                        info!("  <- TX Server HELLO ({}B)", resp.len());
                                        let _ = stream.write_all(&resp).await;
                                    }
                                }
                                scp::msg_type::SYNC => {
                                    if let Ok(sync) = scp::ScpSyncData::decode(wrap.data.as_slice()) {
                                        if selected_key_type != scp::key_type::EMPTY || is_enc { return; }
                                        info!("  -> ScpSyncData: {:?}", sync);
                                        peer_device_name = sync.device_name.clone();
                                        peer_model_id = sync.model_id.clone();
                                        let wants_oob = sync.key_type == scp::key_type::OOBKEY
                                            || (sync.key_type == scp::key_type::BOTH && sync.active_trigger_mode == 0);
                                        automatic = wants_oob && sync.active_trigger_mode == 0;
                                        selected_key_type = if wants_oob {
                                            let (Some(credentials), Some(session), Some(scope)) =
                                                (&oob_credentials, &oob_session, &oob_scope) else {
                                                    info!("Inbound OOB deferred until account credentials are ready"); return;
                                                };
                                            if automatic && !policy.discovery_allowed() { return; }
                                            let Some(id) = session["user"]["ssoId"].as_str() else {return;};
                                            let Ok(material) = oob_client::Material::from_provisioned(credentials) else {return;};
                                            let timestamp = now.map(|time|time.as_millis() as u64).unwrap_or(0);
                                            let Ok(server) = oob_server::Server::new(material,id,timestamp) else {return;};
                                            if scope.is_empty() {return;}
                                            oob_state=Some(server);
                                            scp::key_type::OOBKEY
                                        } else if matches!(sync.key_type, scp::key_type::UKEY2 | scp::key_type::BOTH) {
                                            scp::key_type::UKEY2
                                        } else { return; };
                                        let resp_sync = scp::ScpSyncData {
                                            device_name: pc_name.clone(),
                                            key_type: selected_key_type,
                                            custom_data: if wants_oob { scp::ScpCustomPort {port:46888}.encode_to_vec() } else {Vec::new()},
                                            device_type: if wants_oob {6} else {11},
                                            active_trigger_mode: 0,
                                            model_id: "93CA67".to_string(),
                                            link_type: 1,
                                            open_connection_mode: 0,
                                        };
                                        let resp = scp::build_wrap_frame(
                                            &frame,
                                            scp::msg_type::SYNC,
                                            resp_sync.encode_to_vec(),
                                        );
                                        info!("  <- TX Server SYNC ({}B)", resp.len());
                                        let _ = stream.write_all(&resp).await;
                                    }
                                }
                                scp::msg_type::SYNC_SECURE => {
                                    if let Ok(sec) = scp::ScpSyncSecure::decode(wrap.data.as_slice()) {
                                        if !is_enc || session_keys.is_none()
                                            || discovery::normalize_protocol_device_id(&sec.device_id).is_none()
                                            || !matches!(sec.ksc.len(), 16 | 32)
                                            || (selected_key_type == scp::key_type::OOBKEY && sec.ksc_alias.len() != 6)
                                        {
                                            warn!("SCP rejected unauthenticated or malformed secure sync");
                                            return;
                                        }
                                        if !peer_protocol_id.is_empty() && !peer_protocol_id.eq_ignore_ascii_case(&sec.device_id) {return;}
                                        if automatic && (!policy.discovery_allowed() || policy.blocked_today(&sec.device_id)) {
                                            info!("Inbound secure sync blocked by automatic connection policy"); return;
                                        }
                                        peer_protocol_id = sec.device_id.to_uppercase();
                                        info!(
                                            "SCP authenticated secure sync device_id={:?}, ksc={}B, ksc_alias={}B",
                                            sec.device_id,
                                            sec.ksc.len(),
                                            sec.ksc_alias.len()
                                        );
                                        {
                                            let dev = store::PairedDevice {
                                                device_id: sec.device_id.to_uppercase(),
                                                device_name: peer_device_name.clone(),
                                                model_id: peer_model_id.clone(),
                                                ksc_hex: hex::encode(&sec.ksc),
                                                ksc_alias_hex: hex::encode(&sec.ksc_alias),
                                                last_ip: peer
                                                    .map(|p| p.ip().to_string())
                                                    .unwrap_or_default(),
                                                last_lan_ip: String::new(),
                                                account_digest: String::new(),
                                            };
                                            candidate = Some(dev);
                                        }
                                        if let Some(ref keys) = session_keys {
                                            let resp_sec = scp::ScpSyncSecure {
                                                device_id: paths::device_id().to_string(),
                                                ksc: sec.ksc.clone(),
                                                ksc_alias: sec.ksc_alias.clone(),
                                            };
                                            let wrap_pt = scp::ScpWrapData {
                                                msg_type: scp::msg_type::SYNC_SECURE,
                                                data: resp_sec.encode_to_vec(),
                                            }
                                            .encode_to_vec();
                                            match keys.encrypt_scp(&wrap_pt, false) {
                                                Ok(ct) => {
                                                    let resp = scp::build_encrypted_wrap_frame(
                                                        &frame,
                                                        scp::msg_type::SYNC_SECURE,
                                                        Vec::new(),
                                                        ct,
                                                    );
                                                    info!("  <- TX Encrypted Server SYNC_SECURE ({}B)", resp.len());
                                                    if stream.write_all(&resp).await.is_err() {return;}
                                                    if let Cipher::Oob(negotiated) = keys {
                                                        if let Err(error) = negotiated.commit_cache() {
                                                            warn!("Unable to save inbound OOB session cache: {error}");
                                                        }
                                                        if let Some(session) = &oob_session {
                                                            account::record_peer_authenticated(session,&sec.device_id);
                                                        }
                                                    } else { account::clear_peer_authenticated(&sec.device_id); }
                                                }
                                                Err(e) => warn!("  Failed encrypting SYNC_SECURE: {e}"),
                                            }
                                        }
                                    }
                                }
                                scp::msg_type::UKEY2_INIT => {
                                    if selected_key_type != scp::key_type::UKEY2 || session_keys.is_some() || is_enc {return;}
                                    match ukey2::Ukey2Server::handle_client_init(&wrap.data) {
                                        Ok((state, server_init_bytes)) => {
                                            ukey2_state = Some(state);
                                            let resp = scp::build_wrap_frame(
                                                &frame,
                                                scp::msg_type::UKEY2_INIT,
                                                server_init_bytes,
                                            );
                                            info!("  <- TX UKEY2 ServerInit ({}B)", resp.len());
                                            let _ = stream.write_all(&resp).await;
                                        }
                                        Err(e) => warn!("  UKEY2 ClientInit error: {e}"),
                                    }
                                }
                                scp::msg_type::UKEY2_FINISHED => {
                                    if selected_key_type != scp::key_type::UKEY2 || session_keys.is_some() || is_enc {return;}
                                    if let Some(state) = ukey2_state.take() {
                                        match state.handle_client_finished(&wrap.data) {
                                            Ok(keys) => {
                                                info!("UKEY2 manual handshake succeeded");
                                                session_keys = Some(Cipher::Ukey2(keys));
                                                let ack = scp::build_wrap_frame(
                                                    &frame,
                                                    scp::msg_type::UKEY2_FINISHED,
                                                    Vec::new(),
                                                );
                                                info!("  <- TX UKEY2_FINISHED ACK ({}B)", ack.len());
                                                let _ = stream.write_all(&ack).await;
                                            }
                                            Err(e) => warn!("  UKEY2 ClientFinished error: {e}"),
                                        }
                                    }
                                }
                                scp::msg_type::OOBKEY_BUILD | scp::msg_type::OOBKEY_PROCESS => {
                                    if selected_key_type != scp::key_type::OOBKEY || is_enc || session_keys.is_some() {return;}
                                    let (Some(server), Some(scope)) = (oob_state.as_mut(),oob_scope.as_deref()) else {return;};
                                    info!(shape=%oobkey::diagnostic_shape(&wrap),"Inbound SCP OOB received");
                                    let response = match server.handle(&wrap,scope) {
                                        Ok(response) => response,
                                        Err(error) => {
                                            if error == oobkey::Error::UnknownPeerKey {trustring::request_refresh();}
                                            warn!(reason=%error,"Inbound OOB authentication failed"); return;
                                        },
                                    };
                                    let response = scp::build_wrap_frame(&frame,response.msg_type,response.data);
                                    if stream.write_all(&response).await.is_err() {return;}
                                    if let Some(negotiated) = server.take_negotiated() {
                                        session_keys=Some(Cipher::Oob(negotiated));
                                        info!("Inbound OOB handshake proof completed; awaiting encrypted secure sync");
                                    }
                                }
                                scp::msg_type::DISCONNECT => {
                                    if let Ok(disc) = scp::ScpDisconnectData::decode(wrap.data.as_slice()) {
                                        info!("  -> ScpDisconnectData: {:?}", disc);
                                    }
                                    return;
                                }
                                other => {
                                    info!("  -> msg_type={other} raw: {}", hex::encode(&wrap.data));
                                }
                            }
                        }
                        Err(e) => {
                            warn!("  Failed to decode ScpWrapData: {e} raw={}", hex::encode(&frame.payload));
                        }
                    }
                }
            }
            Err(e) => {
                warn!("SCP read error from {:?}: {}", peer, e);
                break;
            }
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum OafConnState {
    PreAuth,
    Connected,
}

async fn serve_oshare_bridge(
    stream: UnixStream,
    tx: tokio::sync::broadcast::Sender<String>,
    mut rx: tokio::sync::broadcast::Receiver<String>,
    clients: Arc<AtomicUsize>,
    policy: Arc<seamless::SenselessPolicy>,
) {
    struct UiBridgeGuard {
        clients: Arc<AtomicUsize>,
        policy: Arc<seamless::SenselessPolicy>,
    }
    impl Drop for UiBridgeGuard {
        fn drop(&mut self) {
            self.clients.fetch_sub(1, Ordering::SeqCst);
            self.policy.refresh_ui_active(&self.clients);
        }
    }
    clients.fetch_add(1, Ordering::SeqCst);
    policy.refresh_ui_active(&clients);
    let _ui_guard = UiBridgeGuard { clients, policy };
    use tokio::io::AsyncBufReadExt;
    let (reader, mut writer) = stream.into_split();
    let forward = async {
        while let Ok(json_line) = rx.recv().await {
            let mut output = json_line.replace('\n', "");
            output.push('\n');
            if writer.write_all(output.as_bytes()).await.is_err() { break; }
        }
    };
    let receive = async {
        let mut lines = tokio::io::BufReader::new(reader).lines();
        while let Ok(Some(line)) = lines.next_line().await {
            let trimmed = line.trim();
            if !trimmed.is_empty() { let _ = tx.send(format!("oshare_raw {trimmed}")); }
        }
    };
    // Ending either side drops both halves and the UI lease. A failed writer
    // cannot leave a detached task or a reader that keeps the count active.
    tokio::select! { _ = forward => {}, _ = receive => {} }
}

async fn run_datatrans_server(
    port: u16,
    device_store: SharedStore,
    pc_name: String,
    cmd_tx: tokio::sync::broadcast::Sender<String>,
    peers: SharedPeers,
    policy: Arc<seamless::SenselessPolicy>,
) -> anyhow::Result<()> {
    let usb_reverse = port == usb::REVERSE_PORT;
    let bind = if usb_reverse { "127.0.0.1" } else { "0.0.0.0" };
    let listener = TcpListener::bind((bind, port)).await?;
    info!("OAF DataTrans TCP listener bound on {bind}:{port}");
    serve_datatrans(listener, usb_reverse, device_store, pc_name, cmd_tx, peers, policy).await
}

async fn serve_datatrans(
    listener: TcpListener,
    usb_reverse: bool,
    device_store: SharedStore,
    pc_name: String,
    cmd_tx: tokio::sync::broadcast::Sender<String>,
    peers: SharedPeers,
    policy: Arc<seamless::SenselessPolicy>,
) -> anyhow::Result<()> {
    let port = listener.local_addr()?.port();
    loop {
        let (mut stream, peer) = listener.accept().await?;
        enable_tcp_keepalive(&stream);
        info!("*** OAF DataTrans TCP connection ACCEPTED on :{port} from {peer} ***");
        let dev_store = device_store.clone();
        let friendly_name = pc_name.clone();
        let mut cmd_rx = cmd_tx.subscribe();
        let peers = peers.clone();
        let policy = policy.clone();
        tokio::spawn(async move {
            let mut connection: Option<peers::Connection> = None;
            let mut foreground = None;
            let epi_offer = oaf::build_epi_offer(
                &paths::epi_uuid(),
                &friendly_name,
                10,
            );
            info!("  <- TX OAF EPI_OFFER ({}B) on :{port}", epi_offer.len());
            if let Err(e) = stream.write_all(&epi_offer).await {
                warn!("DataTrans :{port} failed sending EPI_OFFER: {e}");
                return;
            }

            let mut state = OafConnState::PreAuth;
            let mut app_cipher: Option<databus::AppCipher> = None;
            let mut pending_auth: Option<(Vec<u8>, [u8; 8], i64)> = None;
            let mut peer_dev_id: Option<[u8; 6]> = None;
            let mut oob_account_binding: Option<serde_json::Value> = None;
            let mut account_tick = tokio::time::interval(std::time::Duration::from_secs(1));
            let mut oshare_provider_agent_id: Option<u16> = None;
            let mut oshare_router = oshare::OShareRouter::default();
            let mut thumbnails = thumbnails::Thumbnails::default();
            let mut pending_oshare_raw: Vec<String> = Vec::new();
            let clip_bridge = clipboard::ClipboardBridge::new();
            let (clip_tx, mut clip_rx) =
                tokio::sync::mpsc::unbounded_channel::<clipboard::Change>();
            let (notif_out_tx, mut notif_out_rx) =
                tokio::sync::mpsc::unbounded_channel::<notifications::OutboundNotifMsg>();
            let notif_mgr = notifications::NotificationManager::new(notif_out_tx).await;
            let mut cast_servers: std::collections::HashMap<u32, cast::OdmfSignalingServer> =
                std::collections::HashMap::new();
            let mut usb_casts: std::collections::HashMap<u32, usb_cast::UsbCastSession> =
                std::collections::HashMap::new();
            let mut expand_session: Option<expand_cast::ExpandCastSession> = None;
            let mut pending_unlock_screen_off = false;
            let mut clip_watcher_started = false;
            let mut reassembler = oaf::TlReassembler::default();
            let mut rx_buf = Vec::with_capacity(65536);
            let mut tmp = vec![0u8; 16384];

            let mut cmd_seq: u32 = 1;

            loop {
                tokio::select! {
                    Some(result) = oshare_router.preparing.join_next(), if !oshare_router.preparing.is_empty() => {
                        let Ok((ticket, prepared)) = result else {
                            warn!("OShare upload preparation worker stopped");
                            continue;
                        };
                        if ticket.stopped() { continue; }
                        let sent: anyhow::Result<()> = async {
                            let msg = prepared?;
                            let sid = oshare_router.ctrl_sid.ok_or_else(|| anyhow::anyhow!("file service offline"))?;
                            let cipher = app_cipher.as_mut().ok_or_else(|| anyhow::anyhow!("disconnected"))?;
                            let enc = cipher.encrypt_frame_compact(&msg).map_err(|_| anyhow::anyhow!("encode"))?;
                            stream.write_all(&oaf::frame_tl_data(sid, &enc)).await?;
                            Ok(())
                        }.await;
                        if sent.is_err() {
                            ticket.finish("failed", None);
                            if let Some(server) = &oshare_router.upload_server {
                                server.cancel(ticket.id()).await;
                            }
                            warn!("Unable to prepare OShare upload {}", ticket.id());
                        }
                    }
                    _ = account_tick.tick() => {
                        oshare_router.expire_requests();
                        if connection.is_some() {
                            let selected = peers.selected(&oshare_router.peer_device_id);
                            if selected != foreground {
                                foreground = selected;
                                pending_oshare_raw.clear();
                                if selected.is_some() { notif_mgr.dump_state().await; }
                            }
                        }
                        if oob_account_binding.as_ref().is_some_and(|session| account::read_session().as_ref() != Some(session)) {
                            info!("Closed same-account OAF connection after account session changed");
                            let _ = stream.shutdown().await;
                            return;
                        }
                        if let (Some(_), Some(cipher)) = (&connection, app_cipher.as_mut()) {
                            if let Some((sid, request)) = oshare_router.bootstrap_packet(std::time::Instant::now()) {
                                if let Ok(enc) = cipher.encrypt_frame_compact(&request) {
                                    info!("OShare file service negotiation on channel {sid}");
                                    if stream.write_all(&oaf::frame_tl_data(sid, &enc)).await.is_err() { return; }
                                }
                            }
                        }
                    }
                    Ok(cmdline) = cmd_rx.recv() => {
                        if connection.is_none() { continue; }
                        let Some(line) = peers.command(&oshare_router.peer_device_id, cmdline.trim()) else { continue; };
                        if line.is_empty() {
                            continue;
                        }
                        let mut parts = line.splitn(2, ' ');
                        let verb = parts.next().unwrap_or("");
                        let arg = parts.next().unwrap_or("").trim();
                        match verb {
                            "help" | "?" => {
                                info!("Commands: root | ls [path] | recent | get <phone_path> | put <local_path> | notifs | dismiss <id|all> | reply <id> <text> | cast [pkg|stop] | expand [start [1|2]|stop|status] | disconnect | help");
                            }
                            "account" => {
                                if oob_account_binding.as_ref().is_some_and(|session| account::read_session().as_ref() != Some(session)) {
                                    info!("Closed same-account OAF connection after account sync");
                                    let _ = stream.shutdown().await;
                                    return;
                                }
                            }
                            "select" => {
                                if cast_servers.is_empty() && usb_casts.is_empty() && expand_session.is_none() {
                                    peers.select(arg);
                                } else {
                                    warn!("Stop casting or screen extension before changing device");
                                }
                            }
                            "disconnect" => {
                                if let Some(device_id) = peer_dev_id {
                                    if let Err(error) = suppress_manual_reconnect(&policy, &hex::encode_upper(device_id)) {
                                        warn!("Unable to persist manual-disconnect suppression: {error}");
                                    }
                                }
                                info!("Disconnecting from phone on user request (stopping active casts & closing SCP TCP)");
                                for (_, srv) in cast_servers.drain() {
                                    srv.stop();
                                }
                                for (_, usrv) in usb_casts.drain() {
                                    usrv.stop();
                                }
                                if let Some(mut exp) = expand_session.take() {
                                    exp.stop();
                                }
                                let _ = stream.shutdown().await;
                                break;
                            }
                            "cast" => {
                                if arg == "stop" || arg.starts_with("stop ") {
                                    let stop_cid = arg.strip_prefix("stop").unwrap_or("").trim().parse::<u32>().ok();
                                    let usb_stopped: Vec<usb_cast::UsbCastSession> = match stop_cid {
                                        Some(cid) => usb_casts.remove(&cid).into_iter().collect(),
                                        None => usb_casts.drain().map(|(_, v)| v).collect(),
                                    };
                                    for usrv in &usb_stopped {
                                        usrv.stop();
                                    }
                                    let to_stop: Vec<cast::OdmfSignalingServer> = match stop_cid {
                                        Some(cid) => cast_servers.remove(&cid).into_iter().collect(),
                                        None => cast_servers.drain().map(|(_, v)| v).collect(),
                                    };
                                    if to_stop.is_empty() && usb_stopped.is_empty() {
                                        info!("No active cast session (cid={stop_cid:?}).");
                                    } else {
                                        let remaining_casts = cast_servers.len();
                                if !cast_servers.contains_key(&0) {
                                    pending_unlock_screen_off = false;
                                }
                                        for srv in to_stop {
                                            let cid = srv.client_id;
                                            srv.stop();
                                            // Only send global Oplus_Cast `cast_disconnect` when stopping the primary
                                            // mirror (cid=0) or the last active cast window; sending it while cid=0 is
                                            // still open causes ColorOS CastManagerService to reset cast state and pause media.
                                            if cid == 0 || remaining_casts == 0 {
                                                if let (Some(ref mut cipher), Some(peer_id)) = (app_cipher.as_mut(), peer_dev_id) {
                                                    let pc_id = paths::device_id_bytes();
                                                    let now_ms = std::time::SystemTime::now()
                                                        .duration_since(std::time::UNIX_EPOCH)
                                                        .map(|d| d.as_millis() as u64)
                                                        .unwrap_or(1);
                                                    let msg = cast::build_cast_disconnect(pc_id, peer_id, cid, now_ms);
                                                    if let Ok(enc) = cipher.encrypt_frame(&msg.encode()) {
                                                        let frame = oaf::frame_tl_data(oaf::session_id::DATABUS_8, &enc);
                                                        let _ = stream.write_all(&frame).await;
                                                        info!("  <- TX Oplus_Cast disconnect (client_id={cid}, {}B)", frame.len());
                                                    }
                                                }
                                            } else {
                                                info!("  Closed secondary cast cid={cid} via ODMF bye only ({remaining_casts} cast(s) still active)");
                                            }
                                        }
                                    }
                                    write_screen_state(&cast_servers, &usb_casts, &expand_session);
                                } else if let (Some(ref mut cipher), Some(peer_id)) = (app_cipher.as_mut(), peer_dev_id) {
                                    // Parse optional `--cid <N>` prefix: `cast [--cid N] [component]`
                                    let (client_id_u32, component) = if let Some(rest) = arg.strip_prefix("--cid ") {
                                        let mut sp = rest.splitn(2, ' ');
                                        let cid = sp.next().and_then(|s| s.parse::<u32>().ok()).unwrap_or(0);
                                        let comp = sp.next().unwrap_or("").trim().to_string();
                                        (cid, comp)
                                    } else {
                                        (0u32, arg.to_string())
                                    };
                                    if let Some(old) = cast_servers.remove(&client_id_u32) {
                                        old.stop();
                                    }
                                    if let Some(old_usb) = usb_casts.remove(&client_id_u32) {
                                        old_usb.stop();
                                    }
                                    let client_id = client_id_u32 as i32;
                                    let local_ip = stream
                                        .local_addr()
                                        .map(|a| a.ip().to_string())
                                        .unwrap_or_else(|_| "192.168.1.138".to_string());
                                    if local_ip == "127.0.0.1" {
                                        let Some(link) = &oshare_router.usb else { warn!("No USB transport for selected peer"); continue; };
                                        match usb_cast::start_usb_cast(client_id_u32, &component, link.serial.clone()).await {
                                            Ok(sess) => {
                                                info!("  *** USB cast started via scrcpy-server -> {} ***", cast_webrtc::video_stream_sock(client_id_u32));
                                                usb_casts.insert(client_id_u32, sess);
                                                write_screen_state(&cast_servers, &usb_casts, &expand_session);
                                            }
                                            Err(e) => warn!("Failed to start USB scrcpy-server cast: {e}"),
                                        }
                                        continue;
                                    }
                                    match cast::OdmfSignalingServer::start(client_id, component.clone()).await {
                                        Ok(srv) => {
                                            if let Some(link) = &oshare_router.usb {
                                                    if let Err(error) = link.reverse(srv.port).await {
                                                        warn!("USB reverse mapping failed: {error}"); continue;
                                                    }
                                                }
                                            let pc_id = paths::device_id_bytes();
                                            let now_ms = std::time::SystemTime::now()
                                                .duration_since(std::time::UNIX_EPOCH)
                                                .map(|d| d.as_millis() as u64)
                                                .unwrap_or(1);
                                            let m1 = cast::build_cast_send_parameters(pc_id, peer_id, &component, now_ms);
                                            let m2 = cast::build_cast_rsp_odmf_key(
                                                pc_id,
                                                peer_id,
                                                &local_ip,
                                                srv.port,
                                                &srv.auth_info,
                                                client_id,
                                                &component,
                                                now_ms + 1,
                                            );
                                            let audio_path = cast_webrtc::current_audio_output_path();
                                            let m3 = cast::build_cast_audio_output_path(
                                                pc_id,
                                                peer_id,
                                                audio_path,
                                                now_ms + 2,
                                            );
                                            let m4 = cast::build_cast_accept_pc_control(
                                                pc_id,
                                                peer_id,
                                                client_id,
                                                now_ms + 3,
                                            );
                                            for (lbl, m) in [
                                                ("pc_devicetype_supportodmf", m1),
                                                ("rsp_odmf_key", m2),
                                                (audio_path, m3),
                                                ("pc_control(accept_pc_control)", m4),
                                            ] {
                                                if let Ok(enc) = cipher.encrypt_frame(&m.encode()) {
                                                    let frame = oaf::frame_tl_data(oaf::session_id::DATABUS_8, &enc);
                                                    let _ = stream.write_all(&frame).await;
                                                    info!("  <- TX Oplus_Cast `{lbl}` (cid={client_id}, port={}, {}B)", srv.port, frame.len());
                                                }
                                            }
                                            if client_id_u32 == 0 {
                                                let started_locked = cast_webrtc::is_phone_screen_off_or_locked();
                                                if started_locked {
                                                    pending_unlock_screen_off = true;
                                                    srv.trigger_unlock_prompt();
                                                    info!("  Cast cid=0 started while phone is locked/off — armed auto-keypad swipe & post-unlock CastScreenOff");
                                                } else {
                                                    pending_unlock_screen_off = false;
                                                    info!("  Cast cid=0 started while phone is unlocked — leaving unlocked (ColorOS CastManagerService handles non-locking screen-off)");
                                                }
                                            }
                                            cast_servers.insert(client_id_u32, srv);
                                            write_screen_state(&cast_servers, &usb_casts, &expand_session);
                                        }
                                        Err(e) => warn!("Failed to start OdmfSignalingServer: {e}"),
                                    }
                                } else {
                                    warn!("DataBus not ready yet — wait for phone connection");
                                }
                            }
                            "expand" => {
                                let mut toks = arg.split_whitespace();
                                let sub = toks.next().unwrap_or("status");
                                match sub {
                                    "start" => {
                                        let mode = toks
                                            .next()
                                            .and_then(|s| s.parse::<u8>().ok())
                                            .filter(|m| *m == 1 || *m == 2)
                                            .unwrap_or(2);
                                        if let (Some(cipher), Some(peer_id)) =
                                            (app_cipher.as_mut(), peer_dev_id)
                                        {
                                            if let Some(old) = expand_session.take() {
                                                old.stop_and_wait().await;
                                            }
                                            let local_ip = stream
                                                .local_addr()
                                                .map(|a| a.ip().to_string())
                                                .unwrap_or_else(|_| "192.168.1.138".to_string());
                                            let peer_ip = peer.ip().to_string();
                                            let pc_id = paths::device_id_bytes();
                                            let remote_id_hex = hex::encode(peer_id).to_uppercase();
                                            let (screen_w, screen_h) =
                                                expand_cast::query_primary_logical_size().await;
                                            match expand_cast::ExpandCastSession::start(
                                                local_ip.clone(),
                                                peer_ip.clone(),
                                                friendly_name.clone(),
                                                "Phone".to_string(),
                                                paths::device_id().to_string(),
                                                remote_id_hex.clone(),
                                                mode,
                                            )
                                            .await
                                            {
                                                Ok(sess) => {
                                                    let now_ms = std::time::SystemTime::now()
                                                        .duration_since(std::time::UNIX_EPOCH)
                                                        .map(|d| d.as_millis() as u64)
                                                        .unwrap_or(1);
                                                    let sync = databus::DataBusMsg::build_topic_sync(
                                                        pc_id,
                                                        peer_id,
                                                        &[
                                                            "Oplus_MacConnect",
                                                            "Oplus_PcConnect",
                                                            "Oplus_Cast",
                                                            "Oplus_ExpandCast",
                                                            "Oplus_HeySynergy_PCConnect_Relay",
                                                            "Oplus_HeySynergy_ApplicationRelay_00",
                                                            "MaterialFlowTopic",
                                                            "Oplus_Wifi_NetShare",
                                                            "DEVICEMGR_TOPIC",
                                                            "Oplus_HeySynergy_PcConnect_SyncNotification",
                                                            "Oplus_HeySynergy_PcConnect_SyncNotification_Publisher",
                                                            "Oplus_HeySynergy_PcConnect_SyncNotification_Subscriber",
                                                        ],
                                                        now_ms,
                                                    );
                                                    let general = expand_cast::dbs_msg(
                                                        pc_id,
                                                        peer_id,
                                                        "pc_general_track",
                                                        serde_json::json!({
                                                            "is_arm": 0,
                                                            "gpu_vendor": "AMD",
                                                            "extMode": mode,
                                                            "version": "17.20.3"
                                                        }),
                                                        now_ms + 1,
                                                    );
                                                    let dev_info = expand_cast::dbs_msg(
                                                        pc_id,
                                                        peer_id,
                                                        "pc_device_info",
                                                        serde_json::json!({
                                                            "audio_output": 0,
                                                            "connection_type": 16,
                                                            "local_device_id": paths::device_id(),
                                                            "local_device_name": &friendly_name,
                                                            "local_device_type": 1,
                                                            "local_ip": &local_ip,
                                                            "mode": mode,
                                                            "remote_device_id": &remote_id_hex,
                                                            "remote_device_ip": &peer_ip,
                                                            "remote_device_name": "Phone",
                                                            "remote_device_type": 10,
                                                            "rotation_type": 0,
                                                            "screen_height": screen_h,
                                                            "screen_ratio": 0,
                                                            "screen_setting": 0,
                                                            "screen_width": screen_w,
                                                            "version": "17.20.3"
                                                        }),
                                                        now_ms + 2,
                                                    );
                                                    for (lbl, m) in [
                                                        ("topic_sync", sync),
                                                        ("pc_general_track", general),
                                                        ("pc_device_info", dev_info),
                                                    ] {
                                                        if let Ok(enc) = cipher.encrypt_frame(&m.encode()) {
                                                            let frame = oaf::frame_tl_data(
                                                                oaf::session_id::DATABUS_8,
                                                                &enc,
                                                            );
                                                            let _ = stream.write_all(&frame).await;
                                                            info!(
                                                                "  <- TX Oplus_ExpandCast `{lbl}` (mode={mode}, {}B)",
                                                                frame.len()
                                                            );
                                                        }
                                                    }
                                                    info!(
                                                        "ExpandCast started (mode={mode}, ODMF port {})",
                                                        expand_cast::EXPAND_CAST_PORT
                                                    );
                                                    expand_session = Some(sess);
                                                    write_screen_state(&cast_servers, &usb_casts, &expand_session);
                                                }
                                                Err(e) => {
                                                    warn!("Failed to start ExpandCast: {e}");
                                                }
                                            }
                                        } else {
                                            warn!("DataBus not ready yet — wait for phone connection");
                                        }
                                    }
                                    "stop" => {
                                        if let Some(sess) = expand_session.take() {
                                            let mode = sess.mode();
                                            sess.stop_and_wait().await;
                                            if let (Some(cipher), Some(peer_id)) =
                                                (app_cipher.as_mut(), peer_dev_id)
                                            {
                                                let pc_id = paths::device_id_bytes();
                                                let now_ms = std::time::SystemTime::now()
                                                    .duration_since(std::time::UNIX_EPOCH)
                                                    .map(|d| d.as_millis() as u64)
                                                    .unwrap_or(1);
                                                let close_official = expand_cast::dbs_msg(
                                                    pc_id,
                                                    peer_id,
                                                    "pc_close_extend_window",
                                                    serde_json::json!({"close": true}),
                                                    now_ms,
                                                );
                                                let close_legacy = expand_cast::dbs_msg(
                                                    pc_id,
                                                    peer_id,
                                                    "close_extend_window",
                                                    serde_json::json!({}),
                                                    now_ms + 1,
                                                );
                                                for (lbl, msg) in [
                                                    ("pc_close_extend_window", close_official),
                                                    ("close_extend_window", close_legacy),
                                                ] {
                                                    if let Ok(enc) = cipher.encrypt_frame(&msg.encode()) {
                                                        let frame = oaf::frame_tl_data(
                                                            oaf::session_id::DATABUS_8,
                                                            &enc,
                                                        );
                                                        let _ = stream.write_all(&frame).await;
                                                        info!(
                                                            "  <- TX Oplus_ExpandCast `{lbl}` (mode={mode}, {}B)",
                                                            frame.len()
                                                        );
                                                    }
                                                }
                                            }
                                            write_screen_state(&cast_servers, &usb_casts, &expand_session);
                                        } else {
                                            info!("No active ExpandCast session");
                                        }
                                    }
                                    "status" => {
                                        info!("ExpandCast active={}", expand_session.is_some());
                                    }
                                    _ => {
                                        info!("Usage: expand start [1|2] | expand stop | expand status");
                                    }
                                }
                            }
                            "audio" => {
                                cast_webrtc::set_audio_output_mode(arg);
                                let mode = match arg {
                                    "phone" => "phone_audio_output",
                                    "both" => "both_audio_output",
                                    _ => "pc_audio_output",
                                };
                                if let (Some(ref mut cipher), Some(peer_id)) = (app_cipher.as_mut(), peer_dev_id) {
                                    let pc_id = paths::device_id_bytes();
                                    let now_ms = std::time::SystemTime::now()
                                        .duration_since(std::time::UNIX_EPOCH)
                                        .map(|d| d.as_millis() as u64)
                                        .unwrap_or(1);
                                    let m = cast::build_cast_audio_output_path(pc_id, peer_id, mode, now_ms);
                                    if let Ok(enc) = cipher.encrypt_frame(&m.encode()) {
                                        let frame = oaf::frame_tl_data(oaf::session_id::DATABUS_8, &enc);
                                        let _ = stream.write_all(&frame).await;
                                        info!("  <- TX Oplus_Cast audio output -> {mode}");
                                    }
                                }
                            }
                            "quality" => {
                                cast_webrtc::set_image_quality(arg);
                            }
                            "fps" => {
                                match arg.parse::<u32>().ok().map(cast_webrtc::set_frame_rate) {
                                    Some(Ok(())) => {},
                                    _ => warn!("Usage: fps <15..240>; actual rate depends on the phone encoder"),
                                }
                            }
                            "mtouch" => {
                                // Format: mtouch <action_u32> <w> <h> <cid> <id0>,<x0>,<y0> [id1,x1,y1 ...]
                                let toks: Vec<&str> = arg.split_whitespace().collect();
                                if toks.len() >= 5 {
                                    if let (Ok(action), Ok(w), Ok(h), Ok(cid)) = (
                                        toks[0].parse::<u32>(),
                                        toks[1].parse::<u16>(),
                                        toks[2].parse::<u16>(),
                                        toks[3].parse::<u32>(),
                                    ) {
                                        let mut ptrs = Vec::new();
                                        for pstr in &toks[4..] {
                                            let mut it = pstr.split(',');
                                            if let (Some(Ok(id)), Some(Ok(x)), Some(Ok(y))) = (
                                                it.next().map(|s| s.parse::<u32>()),
                                                it.next().map(|s| s.parse::<u32>()),
                                                it.next().map(|s| s.parse::<u32>()),
                                            ) {
                                                ptrs.push((id, x, y));
                                            }
                                        }
                                        if !ptrs.is_empty() {
                                            if let Some(srv) = cast_servers.get(&cid).or_else(|| cast_servers.values().next()) {
                                                let pkt = cast_webrtc::encode_multitouch_event(
                                                    action,
                                                    &ptrs,
                                                    w,
                                                    h,
                                                    srv.client_id as u32,
                                                );
                                                srv.send_reverse_control(pkt);
                                            }
                                        }
                                    }
                                }
                            }
                            "touch" => {
                                // Format: touch <down|up|move> <x> <y> [w] [h] [cid]
                                let toks: Vec<&str> = arg.split_whitespace().collect();
                                let cid = toks.get(5).and_then(|s| s.parse::<u32>().ok()).unwrap_or(0);
                                if let Some(usrv) = usb_casts.get(&cid).or_else(|| usb_casts.values().next()) {
                                    if toks.len() >= 3 {
                                        let action = match toks[0] {
                                            "down" | "0" => 0u32,
                                            "up" | "1" => 1u32,
                                            _ => 2u32,
                                        };
                                        let w = toks.get(3).and_then(|s| s.parse::<u16>().ok()).unwrap_or(1220);
                                        let h = toks.get(4).and_then(|s| s.parse::<u16>().ok()).unwrap_or(2712);
                                        if let (Ok(x), Ok(y)) = (toks[1].parse::<u32>(), toks[2].parse::<u32>()) {
                                            usrv.send_touch(action, x, y, w, h);
                                        }
                                    }
                                } else if let Some(srv) = cast_servers.get(&cid).or_else(|| cast_servers.values().next()) {
                                    if toks.len() >= 3 {
                                        let action = match toks[0] {
                                            "down" | "0" => 0u32,
                                            "up" | "1" => 1u32,
                                            _ => 2u32,
                                        };
                                        let w = toks.get(3).and_then(|s| s.parse::<u16>().ok()).unwrap_or(1220);
                                        let h = toks.get(4).and_then(|s| s.parse::<u16>().ok()).unwrap_or(2712);
                                        if let (Ok(x), Ok(y)) = (toks[1].parse::<u32>(), toks[2].parse::<u32>()) {
                                            let pkt = cast_webrtc::encode_touch_event(action, x, y, w, h, srv.client_id as u32);
                                            if action != 2 {
                                                info!("  <- TX ReverseControl touch cid={} action={action} ({x},{y})/{w}x{h} ({}B)", srv.client_id, pkt.len());
                                            }
                                            srv.send_reverse_control(pkt);
                                        }
                                    }
                                }
                            }
                            "wake" => {
                                let cid = arg.trim().parse::<u32>().unwrap_or(0);
                                if let Some(srv) = cast_servers.get(&cid).or_else(|| cast_servers.values().next()) {
                                    let scid = srv.client_id as u32;
                                    info!("  <- TX native ReverseControl wake (cid={scid}, kc=338+224)");
                                    for kc in [338u32, 224u32] {
                                        srv.send_reverse_control(cast_webrtc::encode_key_event(0, kc, 0, scid));
                                        srv.send_reverse_control(cast_webrtc::encode_key_event(1, kc, 0, scid));
                                    }
                                } else {
                                    info!("  wake requested (cid={cid}) with no active ODMF session yet");
                                }
                            }
                            "screen_off" => {
                                // Non-locking physical screen-off via ColorOS CastManagerService (`PCScreenOff`, cid=0 only).
                                if let Some(srv) = cast_servers.get(&0) {
                                    if !srv.is_video_ready() {
                                        warn!("  screen_off refused: main cast (cid=0) WebRTC session not ready yet");
                                    } else if cast_webrtc::is_phone_screen_off_or_locked() {
                                        warn!("  screen_off refused: phone is currently locked/off");
                                    } else {
                                        srv.schedule_cast_screen_off(0);
                                    }
                                } else {
                                    warn!("  screen_off refused: requires active main screen mirror cast (cid=0) so ColorOS CastManagerService intercepts power without locking");
                                }
                            }
                            "key" => {
                                // Format: key <keycode> [meta_state] [down|up] [cid]
                                let toks: Vec<&str> = arg.split_whitespace().collect();
                                let cid = toks.get(3).and_then(|s| s.parse::<u32>().ok()).unwrap_or(0);
                                if let (Some(usrv), Some(kc)) = (
                                    usb_casts.get(&cid).or_else(|| usb_casts.values().next()),
                                    toks.first().and_then(|s| s.parse::<u32>().ok()),
                                ) {
                                    let meta = toks.get(1).and_then(|s| s.parse::<u32>().ok()).unwrap_or(0);
                                    match toks.get(2).copied() {
                                        Some("down") => usrv.send_key(0, kc, meta),
                                        Some("up") => usrv.send_key(1, kc, meta),
                                        _ => {
                                            usrv.send_key(0, kc, meta);
                                            usrv.send_key(1, kc, meta);
                                        }
                                    }
                                } else if let (Some(srv), Some(kc)) = (
                                    cast_servers.get(&cid).or_else(|| cast_servers.values().next()),
                                    toks.first().and_then(|s| s.parse::<u32>().ok()),
                                ) {
                                    let meta = toks.get(1).and_then(|s| s.parse::<u32>().ok()).unwrap_or(0);
                                    let scid = srv.client_id as u32;
                                    match toks.get(2).copied() {
                                        Some("down") => {
                                            srv.send_reverse_control(cast_webrtc::encode_key_event(0, kc, meta, scid));
                                        }
                                        Some("up") => {
                                            srv.send_reverse_control(cast_webrtc::encode_key_event(1, kc, meta, scid));
                                        }
                                        _ => {
                                            info!("  <- TX ReverseControl keycode={kc} meta=0x{meta:x} cid={scid}");
                                            srv.send_reverse_control(cast_webrtc::encode_key_event(0, kc, meta, scid));
                                            srv.send_reverse_control(cast_webrtc::encode_key_event(1, kc, meta, scid));
                                        }
                                    }
                                }
                            }
                            "dbus_pub" => {
                                // Format: dbus_pub <topic_name> <json_payload>
                                let mut sp = arg.splitn(2, ' ');
                                if let (Some(topic), Some(payload)) = (sp.next(), sp.next()) {
                                    if let (Some(ref mut cipher), Some(peer_id)) = (app_cipher.as_mut(), peer_dev_id) {
                                        let pc_id = paths::device_id_bytes();
                                        let now_ms = std::time::SystemTime::now()
                                            .duration_since(std::time::UNIX_EPOCH)
                                            .map(|d| d.as_millis() as u64)
                                            .unwrap_or(1);
                                        if let Ok(parsed) = serde_json::from_str::<serde_json::Value>(payload.trim()) {
                                            let key = parsed.get("key").and_then(|v| v.as_str()).unwrap_or("");
                                            let val = parsed.get("value").cloned().unwrap_or(serde_json::Value::String(String::new()));
                                            if !key.is_empty() {
                                                let msg = databus::DataBusMsg::build_topic_data_json(
                                                    pc_id,
                                                    peer_id,
                                                    topic,
                                                    key,
                                                    val,
                                                    now_ms,
                                                );
                                                if let Ok(enc) = cipher.encrypt_frame(&msg.encode()) {
                                                    let frame = oaf::frame_tl_data(oaf::session_id::DATABUS_8, &enc);
                                                    let _ = stream.write_all(&frame).await;
                                                    info!("  <- TX DataBus `{topic}` key={key:?} ({}B)", frame.len());
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                            "notifs" => {
                                let list = notif_mgr.list_active().await;
                                if list.is_empty() {
                                    info!("No active synced notifications.");
                                } else {
                                    info!("Active synced notifications ({}):", list.len());
                                    for n in list {
                                        let preview: String = n.body.lines().next().unwrap_or("").chars().take(80).collect();
                                        info!("  [id={}] {} | {}: {}", n.dbus_id, n.app_label, n.title, preview);
                                    }
                                }
                            }
                            "dismiss" => {
                                if arg.is_empty() || arg == "all" {
                                    notif_mgr.dismiss_cli(None).await;
                                } else if let Ok(id) = arg.parse::<u32>() {
                                    notif_mgr.dismiss_cli(Some(id)).await;
                                    notif_mgr.dump_state().await;
                                } else {
                                    warn!("Usage: dismiss <id|all>");
                                }
                            }
                            "reply" => {
                                let mut rp = arg.splitn(2, ' ');
                                if let (Some(id_s), Some(text)) = (rp.next(), rp.next()) {
                                    if let Ok(id) = id_s.parse::<u32>() {
                                        notif_mgr.reply_cli(id, text.trim()).await;
                                    } else {
                                        warn!("Usage: reply <id> <message>");
                                    }
                                } else {
                                    warn!("Usage: reply <id> <message>");
                                }
                            }
                            "root" | "ls" | "recent" => {
                                if !oshare_router.management_ready() { continue; }
                                if let (Some(sid), Some(ref mut cipher)) = (oshare_router.ctrl_sid, app_cipher.as_mut()) {
                                    cmd_seq += 1;
                                    let session_id = format!("oplus-linux-{cmd_seq}");
                                    let req_json = match verb {
                                        "root" => oshare_router.build_file_root_req(&session_id),
                                        "recent" => oshare_router.build_file_recent_req(&session_id),
                                        _ => {
                                            let path = if arg.is_empty() { "/storage/emulated/0" } else { arg };
                                            oshare_router.last_list_path = path.to_string();
                                            oshare_router.build_file_path_list_req(path, 1, 50, &session_id)
                                        }
                                    };
                                    if let Ok(enc) = cipher.encrypt_frame_compact(&req_json) {
                                        let frame = oaf::frame_tl_data(sid, &enc);
                                        info!("  <- TX OShare CLI `{verb}` on sid={sid} ({}B)", frame.len());
                                        let _ = stream.write_all(&frame).await;
                                    }
                                } else {
                                    warn!("OShare not ready yet (wait for '*** OSHARE READY! ***')");
                                }
                            }
                            "retry_files" => {
                                if let (Some(cipher), Some((sid, request))) = (app_cipher.as_mut(),
                                    oshare_router.retry_initialization(std::time::Instant::now())) {
                                    if let Ok(enc) = cipher.encrypt_frame_compact(&request) {
                                        if stream.write_all(&oaf::frame_tl_data(sid, &enc)).await.is_err() { return; }
                                    }
                                }
                            }
                            "thumbnail" => thumbnails.request(arg, &oshare_router, &peers, peer.ip()),
                            "cancel_transfer" => {
                                oshare_router.cancel_transfer(arg).await;
                            }
                            "transfer" => {
                                let Ok(req) = serde_json::from_str::<transfers::Request>(arg) else { continue; };
                                let Ok(ticket) = oshare_router.transfers.register(&req, &oshare_router.peer_device_id) else { continue; };
                                let sent: anyhow::Result<()> = async {
                                    let sid = oshare_router.ctrl_sid.ok_or_else(|| anyhow::anyhow!("file service offline"))?;
                                    let cipher = app_cipher.as_mut().ok_or_else(|| anyhow::anyhow!("disconnected"))?;
                                    let local = stream.local_addr()?.ip().to_string();
                                    if let Some(msg) = oshare_router.start_transfer(&req, &ticket, &friendly_name, peer.ip(), &local).await? {
                                        let enc = cipher.encrypt_frame_compact(&msg).map_err(|_| anyhow::anyhow!("encode"))?;
                                        stream.write_all(&oaf::frame_tl_data(sid, &enc)).await?;
                                    }
                                    Ok(())
                                }.await;
                                if sent.is_err() {
                                    ticket.finish("failed", None);
                                    warn!("Unable to submit OShare task {}", ticket.id());
                                }
                            }
                            "oshare_raw" => {
                                if !arg.is_empty() {
                                    if let (Some(sid), Some(ref mut cipher)) = (oshare_router.ctrl_sid, app_cipher.as_mut()) {
                                        if !oshare_router.management_ready() { continue; }
                                        if let Ok(enc) = cipher.encrypt_frame_compact(arg.as_bytes()) {
                                            let frame = oaf::frame_tl_data(sid, &enc);
                                            info!("  <- TX OShare RAW from Electron on sid={sid} ({}B)", frame.len());
                                            let _ = stream.write_all(&frame).await;
                                        }
                                    } else {
                                        if pending_oshare_raw.len() < 32 {
                                            pending_oshare_raw.push(arg.to_string());
                                        }
                                        info!("  Queued oshare_raw until OShare is ready (queued={})", pending_oshare_raw.len());
                                    }
                                }
                            }
                            "get" => {
                                if oshare_router.init_info.is_none() { continue; }
                                if arg.is_empty() {
                                    warn!("Usage: get <phone_path> [phone_path2 ...]  (e.g. get /storage/emulated/0/Download/file.jpg)");
                                } else if let (Some(sid), Some(ref mut cipher)) = (oshare_router.ctrl_sid, app_cipher.as_mut()) {
                                    let paths = split_cli_paths(arg);
                                    let ws_msg = oshare::OShareRouter::build_download_request_ws_msg(&paths, &friendly_name, None, false);
                                    if let Some(ref tx) = oshare_router.ws_client_tx {
                                        info!("  <- Queuing `get` ({} file(s)) on active OShare WS", paths.len());
                                        let _ = tx.send(ws_msg);
                                    } else {
                                        cmd_seq += 1;
                                        oshare_router.pending_downloads.push(ws_msg);
                                        let req_json = oshare_router.build_ws_clientstart_req(&format!("oplus-linux-get-{cmd_seq}"));
                                        if let Ok(enc) = cipher.encrypt_frame_compact(&req_json) {
                                            let frame = oaf::frame_tl_data(sid, &enc);
                                            info!("  <- TX OShare clientstart for `get` on sid={sid} ({}B)", frame.len());
                                            let _ = stream.write_all(&frame).await;
                                        }
                                    }
                                } else {
                                    warn!("OShare not ready yet (wait for '*** OSHARE READY! ***')");
                                }
                            }
                            "put" => {
                                if arg.is_empty() {
                                    warn!("Usage: put <local_file_path> [more_paths...]  (e.g. put ~/Downloads/a.png ~/Downloads/b.pdf)");
                                } else if let (Some(sid), Some(ref mut cipher), Some(init_info)) = (
                                    oshare_router.ctrl_sid,
                                    app_cipher.as_mut(),
                                    oshare_router.init_info.clone(),
                                ) {
                                    let raw_paths = split_cli_paths(arg);
                                    let expanded_paths: Vec<std::path::PathBuf> = raw_paths
                                        .into_iter()
                                        .map(|p| {
                                            if let Some(rest) = p.strip_prefix("~/") {
                                                if let Ok(home) = std::env::var("HOME") {
                                                    return std::path::PathBuf::from(home).join(rest);
                                                }
                                            }
                                            std::path::PathBuf::from(p)
                                        })
                                        .collect();
                                    if oshare_router.upload_server.is_none() {
                                        match oshare_transfer::OShareUploadServer::start(&init_info, peer.ip()).await {
                                            Ok(srv) => oshare_router.upload_server = Some(srv.into()),
                                            Err(e) => {
                                                warn!("Failed to start OShare Upload Server: {e}");
                                                continue;
                                            }
                                        }
                                    }
                                    if let Some(ref srv) = oshare_router.upload_server {
                                        match srv.queue_files(expanded_paths, &friendly_name, "", None).await {
                                            Ok(task) => {
                                                let local_ip = stream
                                                    .local_addr()
                                                    .map(|a| a.ip().to_string())
                                                    .unwrap_or_else(|_| "192.168.1.138".to_string());
                                                if let Some(link) = &oshare_router.usb {
                                                    if let Err(error) = link.reverse(srv.port).await {
                                                        warn!("USB reverse mapping failed: {error}"); continue;
                                                    }
                                                }
                                                cmd_seq += 1;
                                                let req_json = oshare_router.build_ws_serverstart_req(
                                                    &local_ip,
                                                    srv.port,
                                                    &format!("oplus-linux-put-{cmd_seq}"),
                                                );
                                                if let Ok(enc) = cipher.encrypt_frame_compact(&req_json) {
                                                    let frame = oaf::frame_tl_data(sid, &enc);
                                                    info!(
                                                        "  <- TX OShare serverstart ({local_ip}:{}) for `put` ({} file(s), {}B) on sid={sid}",
                                                        srv.port,
                                                        task.files.len(),
                                                        task.total_size()
                                                    );
                                                    let _ = stream.write_all(&frame).await;
                                                }
                                            }
                                            Err(e) => warn!("`put` failed: {e}"),
                                        }
                                    }
                                } else {
                                    warn!("OShare not ready yet (wait for '*** OSHARE READY! ***')");
                                }
                            }
                            "put_edit" => {
                                let raw_paths = split_cli_paths(arg);
                                if raw_paths.len() != 2 {
                                    warn!("Usage: put_edit <local_file_path> <remote_phone_path>");
                                } else if let (Some(sid), Some(ref mut cipher), Some(init_info)) = (
                                    oshare_router.ctrl_sid,
                                    app_cipher.as_mut(),
                                    oshare_router.init_info.clone(),
                                ) {
                                    let local_path = if let Some(rest) = raw_paths[0].strip_prefix("~/") {
                                        std::env::var("HOME")
                                            .map(|home| std::path::PathBuf::from(home).join(rest))
                                            .unwrap_or_else(|_| std::path::PathBuf::from(&raw_paths[0]))
                                    } else {
                                        std::path::PathBuf::from(&raw_paths[0])
                                    };
                                    let remote_path = raw_paths[1].clone();
                                    if oshare_router.upload_server.is_none() {
                                        match oshare_transfer::OShareUploadServer::start(&init_info, peer.ip()).await {
                                            Ok(srv) => oshare_router.upload_server = Some(srv.into()),
                                            Err(e) => {
                                                warn!("Failed to start OShare Upload Server: {e}");
                                                continue;
                                            }
                                        }
                                    }
                                    if let Some(ref srv) = oshare_router.upload_server {
                                        match srv.queue_edit_file(local_path, remote_path.clone(), &friendly_name, None).await {
                                            Ok(task) => {
                                                let local_ip = stream
                                                    .local_addr()
                                                    .map(|a| a.ip().to_string())
                                                    .unwrap_or_else(|_| "192.168.1.138".to_string());
                                                if let Some(link) = &oshare_router.usb {
                                                    if let Err(error) = link.reverse(srv.port).await {
                                                        warn!("USB reverse mapping failed: {error}"); continue;
                                                    }
                                                }
                                                cmd_seq += 1;
                                                let req_json = oshare_router.build_ws_serverstart_req(
                                                    &local_ip,
                                                    srv.port,
                                                    &format!("oplus-linux-put-edit-{cmd_seq}"),
                                                );
                                                if let Ok(enc) = cipher.encrypt_frame_compact(&req_json) {
                                                    let frame = oaf::frame_tl_data(sid, &enc);
                                                    info!(
                                                        "  <- TX OShare serverstart ({local_ip}:{}) for `put_edit` ({}B) on sid={sid}",
                                                        srv.port,
                                                        task.total_size()
                                                    );
                                                    let _ = stream.write_all(&frame).await;
                                                }
                                            }
                                            Err(e) => warn!("`put_edit` failed: {e}"),
                                        }
                                    }
                                } else {
                                    warn!("OShare not ready yet (wait for '*** OSHARE READY! ***')");
                                }
                            }
                            "push_ability" => {
                                if let (Some(ref mut cipher), Some(peer_id)) = (app_cipher.as_mut(), peer_dev_id) {
                                    let now_ms = std::time::SystemTime::now()
                                        .duration_since(std::time::UNIX_EPOCH)
                                        .map(|d| d.as_millis() as u64)
                                        .unwrap_or(1);
                                    let msg = databus::DataBusMsg::build_pc_ability(
                                        paths::device_id_bytes(),
                                        peer_id,
                                        now_ms,
                                    );
                                    if let Ok(enc) = cipher.encrypt_frame(&msg.encode()) {
                                        let frame = oaf::frame_tl_data(oaf::session_id::DATABUS_8, &enc);
                                        let _ = stream.write_all(&frame).await;
                                        info!("  <- TX Encrypted pcAbility update ({}B)", frame.len());
                                    }
                                } else {
                                    warn!("DataBus not ready yet — cannot push pcAbility");
                                }
                            }
                            _ => {
                                info!("Unknown command {:?}. Type `help` for commands.", verb);
                            }
                        }
                    }
                    Some(out_notif) = notif_out_rx.recv() => {
                        if connection.is_none() || peers.selected(&oshare_router.peer_device_id).is_none() { continue; }
                        if let (Some(ref mut cipher), Some(peer_id)) = (app_cipher.as_mut(), peer_dev_id) {
                            let now_ms = std::time::SystemTime::now()
                                .duration_since(std::time::UNIX_EPOCH)
                                .map(|d| d.as_millis() as u64)
                                .unwrap_or(1);
                            let dbs_msg = databus::DataBusMsg::build_topic_data_json(
                                paths::device_id_bytes(),
                                peer_id,
                                out_notif.topic,
                                out_notif.key,
                                out_notif.value,
                                now_ms,
                            );
                            if let Ok(enc) = cipher.encrypt_frame(&dbs_msg.encode()) {
                                let frame = oaf::frame_tl_data(oaf::session_id::DATABUS_8, &enc);
                                info!("  <- TX {} ({}B)", out_notif.label, frame.len());
                                let _ = stream.write_all(&frame).await;
                            }
                        }
                    }
                    Some((epoch, generation, new_clip)) = clip_rx.recv() => {
                        if clipboard::local_generation() != Some(generation) { continue; }
                        if connection.is_none() || peers.selected(&oshare_router.peer_device_id) != Some(epoch) { continue; }
                        if let (Some(ref mut cipher), Some(peer_id)) = (app_cipher.as_mut(), peer_dev_id) {
                            let now_ms = std::time::SystemTime::now()
                                .duration_since(std::time::UNIX_EPOCH)
                                .map(|d| d.as_millis() as u64)
                                .unwrap_or(1);
                            let (clip_msg, summary) = match new_clip {
                                clipboard::ClipboardItem::Text(text) => {
                                    (
                                        databus::DataBusMsg::build_clipboard_text(
                                            paths::device_id_bytes(),
                                            peer_id,
                                            &text,
                                            now_ms,
                                        ),
                                        format!("text ({} bytes)", text.len()),
                                    )
                                }
                                clipboard::ClipboardItem::Image { png_bytes, width, height } => (
                                    databus::DataBusMsg::build_clipboard_image(
                                        paths::device_id_bytes(),
                                        peer_id,
                                        &png_bytes,
                                        width,
                                        height,
                                        now_ms,
                                    ),
                                    format!("image ({}B, {}x{})", png_bytes.len(), width, height),
                                ),
                            };
                            if let Ok(enc) = cipher.encrypt_frame(&clip_msg.encode()) {
                                let frame = oaf::frame_tl_data(oaf::session_id::DATABUS_8, &enc);
                                info!("Clipboard -> Phone {summary}");
                                let _ = stream.write_all(&frame).await;
                            }
                        }
                    }
                    read_res = stream.read(&mut tmp) => match read_res {
                    Ok(0) => {
                        info!("DataTrans :{port} peer {peer} closed connection");
                        break;
                    }
                    Ok(n) => {
                        rx_buf.extend_from_slice(&tmp[..n]);
                        while rx_buf.len() >= 2 {
                            let frame_len = u16::from_be_bytes([rx_buf[0], rx_buf[1]]) as usize;
                            if rx_buf.len() < 2 + frame_len {
                                break;
                            }
                            let payload: Vec<u8> = rx_buf.drain(..2 + frame_len).skip(2).collect();

                            match state {
                                OafConnState::PreAuth => {
                                    if payload.first() == Some(&0x02) {
                                        let peer_id = if payload.len() >= 39 {
                                            String::from_utf8_lossy(&payload[3..39]).into_owned()
                                        } else {
                                            String::new()
                                        };
                                        info!(
                                            "  -> OAF EPI_ANSWER ({}B): peer_id={:?}",
                                            payload.len(),
                                            peer_id
                                        );
                                    } else if let Ok(req) = oaf::KscAuthRequest::parse(&payload) {
                                        let dev_id_hex = hex::encode(req.device_id).to_uppercase();
                                        oshare_router.peer_device_id = dev_id_hex.clone();
                                        info!(
                                            "  -> KSC AuthRequest: qc={} tc={} dev_id={} ksc_alias={}",
                                            hex::encode(req.qc),
                                            req.tc,
                                            dev_id_hex,
                                            hex::encode(req.ksc_alias)
                                        );
                                        if pending_auth.is_some() || peers.contains(&dev_id_hex) { return; }
                                        let ksc_opt = dev_store.read().await.find_ksc_by_device_id(&dev_id_hex);
                                        if let Some(ksc) = ksc_opt {
                                            if account::peer_has_account_binding(&dev_id_hex) {
                                                if !account::peer_authenticated(&dev_id_hex) {
                                                    warn!("OAF rejected an obsolete same-account authentication binding"); return;
                                                }
                                                oob_account_binding = account::read_session();
                                            }
                                            if !oaf::verify_ksc_nonce(&ksc, &req.qc, req.tc, &req.rc) {
                                                warn!("KSC AuthRequest proof invalid for {dev_id_hex}; closing connection");
                                                return;
                                            }
                                            let (resp, qs, ts, rs) =
                                                oaf::build_ksc_auth_response(&req, &ksc);
                                            pending_auth = Some((ksc.clone(), qs, req.tc));
                                            peer_dev_id = Some(req.device_id);
                                            app_cipher = Some(databus::AppCipher::new(
                                                ksc.clone(),
                                                req.qc,
                                                qs,
                                            ));
                                            info!(
                                                "  <- TX KSC AuthResponse ({}B): qs={} ts={} Rs={}",
                                                resp.len(),
                                                hex::encode(qs),
                                                ts,
                                                hex::encode(rs)
                                            );
                                            let _ = stream.write_all(&resp).await;
                                        } else {
                                            warn!("  No KSC found for {dev_id_hex}; cannot reply to AuthRequest");
                                        }
                                    } else if let Ok(cfm) = oaf::KscAuthConfirm::parse(&payload) {
                                        info!(
                                            "  -> KSC AuthConfirm status={} Rc_2={}",
                                            cfm.status,
                                            hex::encode(cfm.rc2)
                                        );
                                        let Some((ksc, qs, tc)) = pending_auth.take() else { return; };
                                        if cfm.status == 0 && app_cipher.is_some() && oaf::verify_ksc_nonce(&ksc, &qs, tc, &cfm.rc2) {
                                            if oob_account_binding.as_ref().is_some_and(|session| account::read_session().as_ref() != Some(session)) {
                                                warn!("OAF account session changed before authentication confirmation"); return;
                                            }
                                            let id = &oshare_router.peer_device_id;
                                            let usb = peers.usb.for_peer(id, peer.ip(), usb_reverse).await;
                                            if usb_reverse && usb.is_none() {
                                                warn!("OAF USB reverse listener rejected an unbound device");
                                                return;
                                            }
                                            // Serialize confirmation with unpairing and key rotation.
                                            let mut store = dev_store.write().await;
                                            if peers.contains(id) { return; }
                                            if store.find_ksc_by_device_id(id).as_ref() != Some(&ksc) { return; }
                                            if let Err(error) = store.confirm(id) {
                                                warn!("Cannot persist authenticated device: {error}"); return;
                                            }
                                            connection = peers.register(id, peer.ip(), usb.is_some());
                                            drop(store);
                                            if connection.is_none() { return; }
                                            oshare_router.usb = usb;
                                            oshare_router.peer_address = Some(peer.ip());
                                            if let Err(error) = policy.note_success(&oshare_router.peer_device_id, false) {
                                                warn!("Unable to update automatic-connection policy: {error}");
                                            }
                                            state = OafConnState::Connected;
                                            info!("KSC proofs verified -> OAF CONNECTED");
                                            // Match OPPO's own "delay 50ms to send capex sync query" — wait 150ms
                                            // so the phone finishes reconfigureConnection (AuthHandler -> TransportManager)
                                            // and registers reserved sessionId=1 before our Capex Query arrives.
                                            tokio::time::sleep(std::time::Duration::from_millis(150)).await;
                                            let capex_query = oaf::capex::build_sync_query(&[
                                                "Oplus_HeySynergy_PCConnect_Relay",
                                                "app:oshare.mac.agent",
                                                "oshare.agent",
                                            ]);
                                            let frame = oaf::frame_tl_data(
                                                oaf::session_id::CAPEX,
                                                &capex_query,
                                            );
                                            info!(
                                                "  <- TX Capex Sync Query on session=2 ({}B): {}",
                                                frame.len(),
                                                hex::encode(&frame)
                                            );
                                            let _ = stream.write_all(&frame).await;
                                        }
                                    } else {
                                        info!(
                                            "DataTrans :{port} PreAuth RX ({}B): hex={}",
                                            payload.len(),
                                            hex::encode(&payload)
                                        );
                                    }
                                }
                                OafConnState::Connected => {
                                    match oaf::TlHeader::decode(&payload, false) {
                                        Ok((hdr, hdr_len)) => {
                                            let body = &payload[hdr_len..];
                                            info!(
                                                "OAF TL RX: type={} sid={} frag={:?} body={}B",
                                                hdr.frame_type,
                                                hdr.session_id,
                                                hdr.frag_mode,
                                                body.len()
                                            );
                                            if let Some(full_msg) = reassembler.push(hdr, body) {
                                                match hdr.session_id {
                                                    oaf::session_id::CAPEX => {
                                                        match oaf::capex::parse(&full_msg) {
                                                            Ok(oaf::capex::CapexMsg::Response {
                                                                query_type,
                                                                checksum,
                                                                apps,
                                                            }) => {
                                                                let total_profiles: usize = apps
                                                                    .iter()
                                                                    .map(|a| a.profiles.len())
                                                                    .sum();
                                                                info!(
                                                                    "  -> *** Capex Response *** query_type={} checksum={:?} apps={} profiles={}",
                                                                    query_type,
                                                                    checksum,
                                                                    apps.len(),
                                                                    total_profiles
                                                                );
                                                                for app in &apps {
                                                                    info!(
                                                                        "     App: {} ({}) -> {} profiles",
                                                                        app.app_id,
                                                                        app.app_name,
                                                                        app.profiles.len()
                                                                    );
                                                                    for p in &app.profiles {
                                                                        info!(
                                                                            "       - profile={:?} agent_id={} role={} ver={}",
                                                                            p.profile_id, p.agent_id, p.role, p.version
                                                                        );
                                                                        if p.profile_id == "app:oshare.mac.agent" && p.role == 4 {
                                                                            oshare_provider_agent_id = Some(p.agent_id);
                                                                        }
                                                                    }
                                                                }
                                                                let cfm = oaf::capex::build_confirm(0, 0);
                                                                let frame = oaf::frame_tl_data(
                                                                    oaf::session_id::CAPEX,
                                                                    &cfm,
                                                                );
                                                                info!("  <- TX Capex Confirm ({}B)", frame.len());
                                                                let _ = stream.write_all(&frame).await;
                                                            }
                                                            Ok(oaf::capex::CapexMsg::Query {
                                                                query_type,
                                                                checksum,
                                                                profile_ids,
                                                            }) => {
                                                                info!(
                                                                    "  -> Capex Query: query_type={} checksum={:?} requested={:?}",
                                                                    query_type, checksum, profile_ids
                                                                );
                                                                let pc_apps = vec![oaf::capex::AppServices {
                                                                    app_id: "com.oplus.devicespace".to_string(),
                                                                    app_name: "O+Connect".to_string(),
                                                                    profiles: vec![
                                                                        oaf::capex::ServiceProfile {
                                                                            agent_id: 1,
                                                                            profile_id: "Oplus_HeySynergy_PCConnect_Relay".to_string(),
                                                                            version: 1,
                                                                            role: 1,
                                                                            timeout: 10,
                                                                        },
                                                                        oaf::capex::ServiceProfile {
                                                                            agent_id: 2,
                                                                            profile_id: "app:oshare.mac.agent".to_string(),
                                                                            version: 256,
                                                                            role: 5, // CONSUMER (matches phone MacProviderAgent role=4)
                                                                            timeout: 10,
                                                                        },
                                                                        oaf::capex::ServiceProfile {
                                                                            agent_id: 3,
                                                                            profile_id: "app:oshare.mac.agent".to_string(),
                                                                            version: 256,
                                                                            role: 4, // PROVIDER (matches phone MacConsumerAgent role=5)
                                                                            timeout: 10,
                                                                        },
                                                                    ],
                                                                }];
                                                                let rsp = oaf::capex::build_response(
                                                                    query_type,
                                                                    0,
                                                                    &pc_apps,
                                                                );
                                                                let frame = oaf::frame_tl_data(
                                                                    oaf::session_id::CAPEX,
                                                                    &rsp,
                                                                );
                                                                info!(
                                                                    "  <- TX Capex Response ({}B)",
                                                                    frame.len()
                                                                );
                                                                let _ = stream.write_all(&frame).await;
                                                            }
                                                            Ok(oaf::capex::CapexMsg::Confirm {
                                                                confirm_id,
                                                                status,
                                                            }) => {
                                                                info!(
                                                                    "  -> *** CAPEX INITIAL SYNC COMPLETE — OAF CONNECTED! *** confirm_id={} status={}",
                                                                    confirm_id, status
                                                                );
                                                                if let Some(peer_agent) = oshare_provider_agent_id.take() {
                                                                    let sids = [10u16, 11u16];
                                                                    let cids = [104u16, 110u16];
                                                                    oshare_router.register_service("app:oshare.mac.agent", &sids, &cids);
                                                                    let req = oaf::session_mgmt::build_create_service_request(
                                                                        2,
                                                                        peer_agent,
                                                                        "app:oshare.mac.agent",
                                                                        &sids,
                                                                        &cids,
                                                                    );
                                                                    let frame = oaf::frame_tl_data(oaf::session_id::SESSION_MGMT, &req);
                                                                    info!("  <- TX OShare CreateServiceRequest (peer_agent={peer_agent}, {}B)", frame.len());
                                                                    let _ = stream.write_all(&frame).await;
                                                                }
                                                            }
                                                            Ok(oaf::capex::CapexMsg::Unknown {
                                                                msg_type,
                                                                raw,
                                                            }) => {
                                                                info!(
                                                                    "  -> Capex Unknown type={} ({}B): {}",
                                                                    msg_type,
                                                                    raw.len(),
                                                                    hex::encode(&raw)
                                                                );
                                                            }
                                                            Err(e) => {
                                                                warn!(
                                                                    "  Capex parse error: {e} raw={}",
                                                                    hex::encode(&full_msg)
                                                                );
                                                            }
                                                        }
                                                    }
                                                    oaf::session_id::SESSION_MGMT => {
                                                        if let Ok(req) = oaf::session_mgmt::CreateServiceRequest::parse(&full_msg) {
                                                            info!(
                                                                "  -> SessionMgmt CreateServiceRequest: profile={:?} peer_agent={} local_agent={} sessions={:?} channels={:?}",
                                                                req.profile_id,
                                                                req.peer_agent_id,
                                                                req.local_agent_id,
                                                                req.session_ids,
                                                                req.channel_ids
                                                            );
                                                            let reply = oaf::session_mgmt::build_create_service_reply(
                                                                req.local_agent_id,
                                                                req.peer_agent_id,
                                                                &req.profile_id,
                                                                0,
                                                                &req.session_ids,
                                                            );
                                                            oshare_router.register_service(
                                                                &req.profile_id,
                                                                &req.session_ids,
                                                                &req.channel_ids,
                                                            );
                                                            let frame = oaf::frame_tl_data(
                                                                oaf::session_id::SESSION_MGMT,
                                                                &reply,
                                                            );
                                                            info!("  <- TX SessionMgmt CreateServiceReply ({}B)", frame.len());
                                                            let _ = stream.write_all(&frame).await;
                                                        } else if let Ok(auth_req) = oaf::session_mgmt::AgentAuthRequest::parse(&full_msg) {
                                                            info!(
                                                                "  -> SessionMgmt AgentAuthRequest: profile={:?} remote_agent={} local_agent={}",
                                                                auth_req.profile_id, auth_req.remote_agent_id, auth_req.local_agent_id
                                                            );
                                                            let resp = oaf::session_mgmt::build_agent_auth_response(&auth_req, &[]);
                                                            let frame = oaf::frame_tl_data(oaf::session_id::SESSION_MGMT, &resp);
                                                            info!("  <- TX SessionMgmt AgentAuthResponse ({}B)", frame.len());
                                                            let _ = stream.write_all(&frame).await;
                                                        } else if let Ok(reply) = oaf::session_mgmt::CreateServiceReply::parse(&full_msg) {
                                                            if reply.status == 0 {
                                                                oshare_router.service_accepted(&reply.profile_id, &reply.session_ids);
                                                                info!(
                                                                    "  -> *** OSHARE SERVICE ACCEPTED! *** profile={:?} remote_agent={} local_agent={} sessions={:?}",
                                                                    reply.profile_id, reply.remote_agent_id, reply.local_agent_id, reply.session_ids
                                                                );
                                                            } else {
                                                                warn!(
                                                                    "  -> SessionMgmt CreateServiceReply REJECTED: status={} profile={:?} remote_agent={} local_agent={} sessions={:?}",
                                                                    reply.status, reply.profile_id, reply.remote_agent_id, reply.local_agent_id, reply.session_ids
                                                                );
                                                            }
                                                        } else {
                                                            info!(
                                                                "  -> SessionMgmt RX ({}B): hex={}",
                                                                full_msg.len(),
                                                                hex::encode(&full_msg[..full_msg.len().min(128)])
                                                            );
                                                        }
                                                    }
                                                    oaf::session_id::DATABUS_8 => {
                                                        if let Some(ref mut cipher) = app_cipher {
                                                            match cipher.decrypt_frame(&full_msg) {
                                                                Ok((t, pt)) => {
                                                                    match databus::DataBusMsg::parse(&pt) {
                                                                        Ok(msg) => {
                                                                            info!(
                                                                                "  -> *** DataBus RX (t={t}, type={}, src={}, dest={}) *** bytes={}",
                                                                                msg.msg_type,
                                                                                hex::encode(msg.local_src).to_uppercase(),
                                                                                hex::encode(msg.local_des).to_uppercase(),
                                                                                pt.len()
                                                                            );
                                                                            if let Some(tx) = DATABUS_RX_TX.get().filter(|_| peers.selected(&oshare_router.peer_device_id).is_some()) {
                                                                                let payload_str = msg.payload_text();
                                                                                if let Ok(v) = serde_json::from_str::<serde_json::Value>(&payload_str) {
                                                                                    let topic = v
                                                                                        .get("dbs_msg_topic")
                                                                                        .and_then(|t| t.get("dbs_topic_name"))
                                                                                        .and_then(|s| s.as_str())
                                                                                        .unwrap_or("");
                                                                                    let inner = v
                                                                                        .get("dbs_msg_payload")
                                                                                        .and_then(|s| s.as_str())
                                                                                        .unwrap_or("");
                                                                                    if !topic.is_empty() && !inner.is_empty() {
                                                                                        let ev = serde_json::json!({
                                                                                            "topic_name": topic,
                                                                                            "topic_message": inner,
                                                                                        })
                                                                                        .to_string();
                                                                                        if inner.contains("all_recent_app")
                                                                                            || inner.contains("batteryInfo")
                                                                                            || inner.contains("switchStatus")
                                                                                            || inner.contains("http_msg")
                                                                                        {
                                                                                            if let Some(cache) = DATABUS_REPLAY_CACHE.get() {
                                                                                                if let Ok(mut guard) = cache.lock() {
                                                                                                    if guard.len() > 24 {
                                                                                                        guard.remove(0);
                                                                                                    }
                                                                                                    guard.push(ev.clone());
                                                                                                }
                                                                                            }
                                                                                        }
                                                                                        let _ = tx.send(ev);
                                                                                    } else if v.get("data_sync_msg_module").and_then(|m| m.as_i64()) == Some(15001) {
                                                                                        if let Some(ds_str) = v.get("data_sync_msg_payload").and_then(|s| s.as_str()) {
                                                                                            if let Ok(ds_val) = serde_json::from_str::<serde_json::Value>(ds_str) {
                                                                                                let screen_on = ds_val.get("device_screen_status").and_then(|x| x.as_bool());
                                                                                                let locked = ds_val.get("device_screen_locked_status").and_then(|x| x.as_bool());
                                                                                                if screen_on.is_some() || locked.is_some() {
                                                                                                    let st = if screen_on == Some(false) {
                                                                                                        "off"
                                                                                                    } else if locked == Some(true) {
                                                                                                        "locked"
                                                                                                    } else {
                                                                                                        "unlocked"
                                                                                                    };
                                                                                                    cast_webrtc::set_phone_lock_state(st);
                                                                                                    info!("  Phone screen/lock state (DataSync 15001) -> {st}");
                                                                                                    if let Some(srv) = cast_servers.get(&0) {
                                                                                                        if locked == Some(true) {
                                                                                                            pending_unlock_screen_off = true;
                                                                                                            srv.trigger_unlock_prompt();
                                                                                                        } else if st == "unlocked" {
                                                                                                            srv.reset_unlock_prompt();
                                                                                                            if pending_unlock_screen_off {
                                                                                                                pending_unlock_screen_off = false;
                                                                                                                info!("  Phone unlocked during cast (DataSync 15001) — scheduling ColorOS CastScreenOff");
                                                                                                                srv.schedule_cast_screen_off(1200);
                                                                                                            }
                                                                                                        }
                                                                                                    }
                                                                                                }
                                                                                                if let Some(bat) = ds_val.get("batteryInfo") {
                                                                                                    let level = bat.get("batteryLevel").and_then(|x| x.as_i64()).unwrap_or(0);
                                                                                                    let charging = bat.get("batteryCharging").and_then(|x| x.as_i64()).unwrap_or(0);
                                                                                                    let val_str = serde_json::json!({
                                                                                                        "type_from": 100,
                                                                                                        "batteryLevel": level,
                                                                                                        "batteryCharging": charging,
                                                                                                    }).to_string();
                                                                                                    let inner_bat = serde_json::json!({
                                                                                                        "key": "batteryInfo",
                                                                                                        "value": val_str,
                                                                                                    }).to_string();
                                                                                                    let ev = serde_json::json!({
                                                                                                        "topic_name": "Oplus_MacConnect",
                                                                                                        "topic_message": inner_bat,
                                                                                                    }).to_string();
                                                                                                    if let Some(cache) = DATABUS_REPLAY_CACHE.get() {
                                                                                                        if let Ok(mut guard) = cache.lock() {
                                                                                                            if guard.len() > 24 {
                                                                                                                guard.remove(0);
                                                                                                            }
                                                                                                            guard.push(ev.clone());
                                                                                                        }
                                                                                                    }
                                                                                                    let _ = tx.send(ev);
                                                                                                }
                                                                                            }
                                                                                        }
                                                                                    }
                                                                                }
                                                                            }
                                                                            if msg.msg_type == databus::DataBusMsg::MSG_TYPE_HELLO {
                                                                                let pc_id = paths::device_id_bytes();
                                                                                let now_ms = std::time::SystemTime::now()
                                                                                    .duration_since(std::time::UNIX_EPOCH)
                                                                                    .map(|d| d.as_millis() as u64)
                                                                                    .unwrap_or(1);
                                                                                let hello = databus::DataBusMsg::build_hello(
                                                                                    pc_id,
                                                                                    msg.local_src,
                                                                                    &friendly_name,
                                                                                    now_ms,
                                                                                );
                                                                                if let Ok(enc) = cipher.encrypt_frame(&hello.encode()) {
                                                                                    let frame = oaf::frame_tl_data(
                                                                                        oaf::session_id::DATABUS_8,
                                                                                        &enc,
                                                                                    );
                                                                                    info!("  <- TX Encrypted DataBus Hello ({}B)", frame.len());
                                                                                    let _ = stream.write_all(&frame).await;
                                                                                }
                                                                                let sync = databus::DataBusMsg::build_topic_sync(
                                                                                    pc_id,
                                                                                    msg.local_src,
                                                                                    &[
                                                                                        "Oplus_MacConnect",
                                                                                        "Oplus_PcConnect",
                                                                                        "Oplus_Cast",
                                                                                        "Oplus_ExpandCast",
                                                                                        "Oplus_HeySynergy_PCConnect_Relay",
                                                                                        "Oplus_HeySynergy_ApplicationRelay_00",
                                                                                        "MaterialFlowTopic",
                                                                                        "Oplus_Wifi_NetShare",
                                                                                        "DEVICEMGR_TOPIC",
                                                                                        "Oplus_HeySynergy_PcConnect_SyncNotification",
                                                                                        "Oplus_HeySynergy_PcConnect_SyncNotification_Publisher",
                                                                                        "Oplus_HeySynergy_PcConnect_SyncNotification_Subscriber",
                                                                                    ],
                                                                                    now_ms + 1,
                                                                                );
                                                                                if let Ok(enc) = cipher.encrypt_frame(&sync.encode()) {
                                                                                    let frame = oaf::frame_tl_data(
                                                                                        oaf::session_id::DATABUS_8,
                                                                                        &enc,
                                                                                    );
                                                                                    info!("  <- TX Encrypted DataBus TopicSync (type=82, {}B)", frame.len());
                                                                                    let _ = stream.write_all(&frame).await;
                                                                                }
                                                                            } else if msg.msg_type == databus::DataBusMsg::MSG_TYPE_DBS_BROADCAST
                                                                                && msg.payload_text().contains("\"msg_topic_sync\"")
                                                                            {
                                                                                // Phone created a new publisher (e.g. ClipBoardDataBusScene on Oplus_MacConnect)
                                                                                // and is re-syncing subscribers. Reply immediately so it drains mPublishMacQueue!
                                                                                let pc_id = paths::device_id_bytes();
                                                                                let now_ms = std::time::SystemTime::now()
                                                                                    .duration_since(std::time::UNIX_EPOCH)
                                                                                    .map(|d| d.as_millis() as u64)
                                                                                    .unwrap_or(10);
                                                                                let sync = databus::DataBusMsg::build_topic_sync(
                                                                                    pc_id,
                                                                                    msg.local_src,
                                                                                    &[
                                                                                        "Oplus_MacConnect",
                                                                                        "Oplus_PcConnect",
                                                                                        "Oplus_Cast",
                                                                                        "Oplus_ExpandCast",
                                                                                        "Oplus_HeySynergy_PCConnect_Relay",
                                                                                        "Oplus_HeySynergy_ApplicationRelay_00",
                                                                                        "MaterialFlowTopic",
                                                                                        "Oplus_Wifi_NetShare",
                                                                                        "DEVICEMGR_TOPIC",
                                                                                        "Oplus_HeySynergy_PcConnect_SyncNotification",
                                                                                        "Oplus_HeySynergy_PcConnect_SyncNotification_Publisher",
                                                                                        "Oplus_HeySynergy_PcConnect_SyncNotification_Subscriber",
                                                                                    ],
                                                                                    now_ms,
                                                                                );
                                                                                if let Ok(enc) = cipher.encrypt_frame(&sync.encode()) {
                                                                                    let frame = oaf::frame_tl_data(
                                                                                        oaf::session_id::DATABUS_8,
                                                                                        &enc,
                                                                                    );
                                                                                    info!("  <- TX Encrypted DataBus TopicSync reply to broadcast (type=82, {}B)", frame.len());
                                                                                    let _ = stream.write_all(&frame).await;
                                                                                }
                                                                            } else if msg.msg_type == databus::DataBusMsg::MSG_TYPE_DBS
                                                                                && msg.payload_text().contains("\"msg_topic_sync\"")
                                                                                && !clip_watcher_started
                                                                            {
                                                                                let pc_id = paths::device_id_bytes();
                                                                                let now_ms = std::time::SystemTime::now()
                                                                                    .duration_since(std::time::UNIX_EPOCH)
                                                                                    .map(|d| d.as_millis() as u64)
                                                                                    .unwrap_or(10);
                                                                                for (label, m) in [
                                                                                    (
                                                                                        "MacClientVersion",
                                                                                        databus::DataBusMsg::build_mac_topic_data(
                                                                                            pc_id,
                                                                                            msg.local_src,
                                                                                            "MacClientVersion",
                                                                                            "17.100.15",
                                                                                            now_ms,
                                                                                        ),
                                                                                    ),
                                                                                    (
                                                                                        "pcAbility",
                                                                                        databus::DataBusMsg::build_pc_ability(
                                                                                            pc_id,
                                                                                            msg.local_src,
                                                                                            now_ms + 1,
                                                                                        ),
                                                                                    ),
                                                                                    (
                                                                                        "pcSsid",
                                                                                        databus::DataBusMsg::build_pc_ssid(
                                                                                            pc_id,
                                                                                            msg.local_src,
                                                                                            &std::process::Command::new("nmcli")
                                                                                                .args(["-t", "-f", "active,ssid", "dev", "wifi"])
                                                                                                .output()
                                                                                                .ok()
                                                                                                .and_then(|o| {
                                                                                                    String::from_utf8_lossy(&o.stdout)
                                                                                                        .lines()
                                                                                                        .find_map(|l| l.strip_prefix("yes:").map(String::from))
                                                                                                })
                                                                                                .unwrap_or_default(),
                                                                                            now_ms + 2,
                                                                                        ),
                                                                                    ),
                                                                                    (
                                                                                        "clipboard_state_first_time",
                                                                                        databus::DataBusMsg::build_clipboard_state_first_time(
                                                                                            pc_id,
                                                                                            msg.local_src,
                                                                                            now_ms + 3,
                                                                                        ),
                                                                                    ),
                                                                                    (
                                                                                        "Notification_Add_Sub",
                                                                                        databus::DataBusMsg::build_topic_data(
                                                                                            pc_id,
                                                                                            msg.local_src,
                                                                                            "Oplus_HeySynergy_PcConnect_SyncNotification_Subscriber",
                                                                                            "HeySynergy_Notification_Add",
                                                                                            "",
                                                                                            now_ms + 4,
                                                                                        ),
                                                                                    ),
                                                                                    (
                                                                                        "Notification_Delete_Sub",
                                                                                        databus::DataBusMsg::build_topic_data(
                                                                                            pc_id,
                                                                                            msg.local_src,
                                                                                            "Oplus_HeySynergy_PcConnect_SyncNotification_Subscriber",
                                                                                            "HeySynergy_Notification_Delete",
                                                                                            "",
                                                                                            now_ms + 5,
                                                                                        ),
                                                                                    ),
                                                                                    (
                                                                                        "Notification_Error_Sub",
                                                                                        databus::DataBusMsg::build_topic_data(
                                                                                            pc_id,
                                                                                            msg.local_src,
                                                                                            "Oplus_HeySynergy_PcConnect_SyncNotification_Subscriber",
                                                                                            "HeySynergy_Notification_Error",
                                                                                            "",
                                                                                            now_ms + 6,
                                                                                        ),
                                                                                    ),
                                                                                ] {
                                                                                    if let Ok(enc) = cipher.encrypt_frame(&m.encode()) {
                                                                                        let frame = oaf::frame_tl_data(
                                                                                            oaf::session_id::DATABUS_8,
                                                                                            &enc,
                                                                                        );
                                                                                        info!("  <- TX Encrypted {label} ({}B)", frame.len());
                                                                                        let _ = stream.write_all(&frame).await;
                                                                                    }
                                                                                }
                                                                                clip_watcher_started = true;
                                                                                clip_bridge.spawn_watcher(clip_tx.clone(), peers.clone(), oshare_router.peer_device_id.clone());
                                                                                info!("  Wayland clipboard watcher started (bidirectional sync active)");
                                                                            } else if peers.selected(&oshare_router.peer_device_id).is_none() {
                                                                                // Continue service negotiation on background phones without desktop side effects.
                                                                            } else if msg.payload_text().contains("vdc_phone_init") {
                                                                                let pc_id = paths::device_id_bytes();
                                                                                let now_ms = std::time::SystemTime::now()
                                                                                    .duration_since(std::time::UNIX_EPOCH)
                                                                                    .map(|d| d.as_millis() as u64)
                                                                                    .unwrap_or(1);
                                                                                let audio_path = cast_webrtc::current_audio_output_path();
                                                                                let m = cast::build_cast_audio_output_path(
                                                                                    pc_id,
                                                                                    msg.local_src,
                                                                                    audio_path,
                                                                                    now_ms,
                                                                                );
                                                                                if let Ok(enc) = cipher.encrypt_frame(&m.encode()) {
                                                                                    let frame = oaf::frame_tl_data(oaf::session_id::DATABUS_8, &enc);
                                                                                    let _ = stream.write_all(&frame).await;
                                                                                    info!("  <- TX Oplus_Cast `{audio_path}` in reply to `vdc_phone_init` ({}B)", frame.len());
                                                                                }
                                                                            } else if msg.payload_text().contains("accept_pc_control") {
                                                                                let pc_id = paths::device_id_bytes();
                                                                                let now_ms = std::time::SystemTime::now()
                                                                                    .duration_since(std::time::UNIX_EPOCH)
                                                                                    .map(|d| d.as_millis() as u64)
                                                                                    .unwrap_or(1);
                                                                                let m = cast::build_cast_accept_pc_control(
                                                                                    pc_id,
                                                                                    msg.local_src,
                                                                                    0,
                                                                                    now_ms,
                                                                                );
                                                                                if let Ok(enc) = cipher.encrypt_frame(&m.encode()) {
                                                                                    let frame = oaf::frame_tl_data(oaf::session_id::DATABUS_8, &enc);
                                                                                    let _ = stream.write_all(&frame).await;
                                                                                    info!("  <- TX Oplus_Cast `accept_pc_control` ack ({}B)", frame.len());
                                                                                }
                                                                            } else if msg.payload_text().contains("Oplus_ExpandCast") {
                                                                                let pt_txt = msg.payload_text();
                                                                                if let Ok(v) = serde_json::from_str::<serde_json::Value>(&pt_txt) {
                                                                                    if let Some(p_str) = v.get("dbs_msg_payload").and_then(|x| x.as_str()) {
                                                                                        if let Ok(kv) = serde_json::from_str::<serde_json::Value>(p_str) {
                                                                                            if kv.get("key").and_then(|x| x.as_str()) == Some("ex_ability_sync") {
                                                                                                if let Some(val_str) = kv.get("value").and_then(|x| x.as_str()) {
                                                                                                    if let Ok(val) = serde_json::from_str::<serde_json::Value>(val_str) {
                                                                                                        let cmd = val.get("msg_cmd").and_then(|x| x.as_str()).unwrap_or("");
                                                                                                        info!("  -> ExpandCast RX msg_cmd={cmd}: {val}");
                                                                                                        if cmd == "close_extend_window" || cmd == "onExStopped" {
                                                                                                            if let Some(mut sess) = expand_session.take() {
                                                                                                                sess.stop();
                                                                                                                info!("  ExpandCast stopped by phone ({cmd})");
                                                                                                            }
                                                                                                        }
                                                                                                        if cmd == "android_device_info" {
                                                                                                            if let Some(body_str) = val.get("msg_body").and_then(|x| x.as_str()) {
                                                                                                                if let Ok(body) = serde_json::from_str::<serde_json::Value>(body_str) {
                                                                                                                    let w = body.get("width").and_then(|x| x.as_u64()).unwrap_or(0) as u32;
                                                                                                                    let h = body.get("height").and_then(|x| x.as_u64()).unwrap_or(0) as u32;
                                                                                                                    if let Some(sess) = expand_session.as_ref() {
                                                                                                                        if w > 0 && h > 0 {
                                                                                                                            sess.set_peer_size(w, h);
                                                                                                                        }
                                                                                                                        let pc_id = paths::device_id_bytes();
                                                                                                                        let now_ms = std::time::SystemTime::now()
                                                                                                                            .duration_since(std::time::UNIX_EPOCH)
                                                                                                                            .map(|d| d.as_millis() as u64)
                                                                                                                            .unwrap_or(1);
                                                                                                                        let auth_json = sess.auth.to_json_string();
                                                                                                                        let mode = sess.mode();
                                                                                                                        let auth_ready = expand_cast::dbs_msg(
                                                                                                                            pc_id,
                                                                                                                            msg.local_src,
                                                                                                                            "pc_auth_ready",
                                                                                                                            serde_json::json!({
                                                                                                                                "auth_data": auth_json,
                                                                                                                                "auth_ready": true,
                                                                                                                            }),
                                                                                                                            now_ms,
                                                                                                                        );
                                                                                                                        let track = expand_cast::dbs_msg(
                                                                                                                            pc_id,
                                                                                                                            msg.local_src,
                                                                                                                            "pc_general_track",
                                                                                                                            serde_json::json!({
                                                                                                                                "CaptureChannelInitFail": 0,
                                                                                                                                "DualGpuMismatch": 0,
                                                                                                                                "extMode": mode,
                                                                                                                                "version": "17.20.3"
                                                                                                                            }),
                                                                                                                            now_ms + 1,
                                                                                                                        );
                                                                                                                        let audio_mode = expand_cast::dbs_msg(
                                                                                                                            pc_id,
                                                                                                                            msg.local_src,
                                                                                                                            "pc_audio_mode",
                                                                                                                            serde_json::json!("audio_output_pc"),
                                                                                                                            now_ms + 2,
                                                                                                                        );
                                                                                                                        for (lbl, m) in [
                                                                                                                            ("pc_auth_ready", auth_ready),
                                                                                                                            ("pc_general_track", track),
                                                                                                                            ("pc_audio_mode", audio_mode),
                                                                                                                        ] {
                                                                                                                            if let Ok(enc) = cipher.encrypt_frame(&m.encode()) {
                                                                                                                                let frame = oaf::frame_tl_data(
                                                                                                                                    oaf::session_id::DATABUS_8,
                                                                                                                                    &enc,
                                                                                                                                );
                                                                                                                                let _ = stream.write_all(&frame).await;
                                                                                                                                info!(
                                                                                                                                    "  <- TX Oplus_ExpandCast `{lbl}` ({}B)",
                                                                                                                                    frame.len()
                                                                                                                                );
                                                                                                                            }
                                                                                                                        }
                                                                                                                    }
                                                                                                                }
                                                                                                            }
                                                                                                        }
                                                                                                    }
                                                                                                }
                                                                                            }
                                                                                        }
                                                                                    }
                                                                                }
                                                                            } else if msg.payload_text().contains("close_all_window") {
                                                                                let drained: Vec<_> = cast_servers.drain().map(|(_, v)| v).collect();
                                                                                pending_unlock_screen_off = false;
                                                                                info!("  -> Phone ended all casts (close_all_window) — stopping {} Odmf server(s)", drained.len());
                                                                                for srv in drained {
                                                                                    srv.stop();
                                                                                }
                                                                                if let Some(mut exp) = expand_session.take() {
                                                                                    exp.stop();
                                                                                }
                                                                            } else if msg.payload_text().contains("cast_disconnect")
                                                                                || msg.payload_text().contains("stop_mirage_cast")
                                                                            {
                                                                                let pt_txt = msg.payload_text();
                                                                                let mut stop_cid = 0u32;
                                                                                if let Ok(v) = serde_json::from_str::<serde_json::Value>(&pt_txt) {
                                                                                    if let Some(p_str) = v.get("dbs_msg_payload").and_then(|x| x.as_str()) {
                                                                                        if let Ok(p) = serde_json::from_str::<serde_json::Value>(p_str) {
                                                                                            if let Some(val_str) = p.get("value").and_then(|x| x.as_str()) {
                                                                                                if let Ok(val) = serde_json::from_str::<serde_json::Value>(val_str) {
                                                                                                    if let Some(c) = val.get("client_id").and_then(|x| x.as_u64()) {
                                                                                                        stop_cid = c as u32;
                                                                                                    }
                                                                                                }
                                                                                            }
                                                                                        }
                                                                                    }
                                                                                }
                                                                                if let Some(srv) = cast_servers.remove(&stop_cid) {
                                                                                    if stop_cid == 0 {
                                                                                        pending_unlock_screen_off = false;
                                                                                    }
                                                                                    info!("  -> Phone ended cast (cast_disconnect, cid={stop_cid}) — stopping Odmf server & closing video socket");
                                                                                    srv.stop();
                                                                                }
                                                                            } else if msg.payload_text().contains("SyncLockStatus") {
                                                                                let text = msg.payload_text();
                                                                                if let Ok(v) = serde_json::from_str::<serde_json::Value>(&text) {
                                                                                    if let Some(p_str) = v.get("dbs_msg_payload").and_then(|x| x.as_str()) {
                                                                                        if let Ok(p) = serde_json::from_str::<serde_json::Value>(p_str) {
                                                                                            if let Some(val_str) = p.get("value").and_then(|x| x.as_str()) {
                                                                                                if let Ok(val) = serde_json::from_str::<serde_json::Value>(val_str) {
                                                                                                    if let Some(lc) = val.get("Lock_Cover").and_then(|x| x.as_str()) {
                                                                                                        let st = if lc == "1" { "lock_cover" } else { "unlocked" };
                                                                                                        cast_webrtc::set_phone_lock_state(st);
                                                                                                        info!("  Phone SyncLockStatus -> {st} (Lock_Cover={lc})");
                                                                                                        if let Some(srv) = cast_servers.get(&0) {
                                                                                                            if lc == "1" {
                                                                                                                pending_unlock_screen_off = true;
                                                                                                                srv.trigger_unlock_prompt();
                                                                                                            } else {
                                                                                                                srv.reset_unlock_prompt();
                                                                                                                if pending_unlock_screen_off {
                                                                                                                    pending_unlock_screen_off = false;
                                                                                                                    info!("  Phone unlocked during cast (SyncLockStatus Lock_Cover=0) — scheduling ColorOS CastScreenOff");
                                                                                                                    srv.schedule_cast_screen_off(1200);
                                                                                                                }
                                                                                                            }
                                                                                                        }
                                                                                                    } else if let Some(ls) = val.get("Lock_Status").and_then(|x| x.as_str()) {
                                                                                                        let st = if ls == "1" { "locked" } else { "unlocked" };
                                                                                                        cast_webrtc::set_phone_lock_state(st);
                                                                                                        info!("  Phone SyncLockStatus -> {st} (Lock_Status={ls})");
                                                                                                        if let Some(srv) = cast_servers.get(&0) {
                                                                                                            if ls == "1" {
                                                                                                                pending_unlock_screen_off = true;
                                                                                                                srv.trigger_unlock_prompt();
                                                                                                            } else {
                                                                                                                srv.reset_unlock_prompt();
                                                                                                                if pending_unlock_screen_off {
                                                                                                                    pending_unlock_screen_off = false;
                                                                                                                    info!("  Phone unlocked during cast (SyncLockStatus Lock_Status=0) — scheduling ColorOS CastScreenOff");
                                                                                                                    srv.schedule_cast_screen_off(1200);
                                                                                                                }
                                                                                                            }
                                                                                                        }
                                                                                                    }
                                                                                                }
                                                                                            }
                                                                                        }
                                                                                    }
                                                                                }
                                                                            } else if msg.payload_text().contains("security_cover_state") {
                                                                                let text = msg.payload_text();
                                                                                if let Ok(v) = serde_json::from_str::<serde_json::Value>(&text) {
                                                                                    if let Some(p_str) = v.get("dbs_msg_payload").and_then(|x| x.as_str()) {
                                                                                        if let Ok(p) = serde_json::from_str::<serde_json::Value>(p_str) {
                                                                                            if let Some(val_str) = p.get("value").and_then(|x| x.as_str()) {
                                                                                                if let Ok(val) = serde_json::from_str::<serde_json::Value>(val_str) {
                                                                                                    if let Some(body_str) = val.get("msg_body").and_then(|x| x.as_str()) {
                                                                                                        if let Ok(body) = serde_json::from_str::<serde_json::Value>(body_str) {
                                                                                                            let scid = body.get("security_client_id").and_then(|x| x.as_u64()).unwrap_or(0) as u32;
                                                                                                            let show = body.get("security_show_cover").and_then(|x| x.as_bool()).unwrap_or(false);
                                                                                                            let path = format!("/tmp/oplus-connect-privacy-{scid}.flag");
                                                                                                            let _ = std::fs::write(&path, if show { "1" } else { "0" });
                                                                                                            info!("  Privacy cover state (cid={scid}) -> {show}");
                                                                                                        }
                                                                                                    }
                                                                                                }
                                                                                            }
                                                                                        }
                                                                                    }
                                                                                }
                                                                            } else if let Some(phone_clip) = databus::extract_phone_clipboard(&msg.payload_text()) {
                                                                                match phone_clip {
                                                                                    databus::PhoneClipboard::Text(t) => clip_bridge.set_text_from_phone(&t).await,
                                                                                    databus::PhoneClipboard::Image(png) => clip_bridge.set_image_from_phone(&png).await,
                                                                                }
                                                                            } else if let Some(ev) = notifications::parse_notification_event(&msg.payload_text()) {
                                                                                notif_mgr.handle_event(ev).await;
                                                                            } else if msg.payload_text().contains("MaterialFlow") {
                                                                                let (clip_on, _, file_on) = databus::DataBusMsg::read_sync_switches();
                                                                                if material_flow::new_file(&msg.payload_text(), file_on) {
                                                                                    let owner = oshare_router.peer_device_id.clone();
                                                                                    let mut queued = false;
                                                                                    if let (Some(req), Some(epoch), Some(generation), Some(sid)) = (
                                                                                        material_flow::request(&msg.payload_text(), &owner), peers.selected(&owner),
                                                                                        clip_on.then(clipboard::local_generation).flatten(), oshare_router.ctrl_sid
                                                                                    ) {
                                                                                        if let Ok(ticket) = oshare_router.transfers.register(&req, &owner) {
                                                                                            let local = stream.local_addr().map(|a| a.ip().to_string()).unwrap_or_default();
                                                                                            queued = match oshare_router.start_transfer(&req, &ticket, &friendly_name, peer.ip(), &local).await {
                                                                                                Ok(None) => true,
                                                                                                Ok(Some(json)) => match cipher.encrypt_frame_compact(&json) {
                                                                                                    Ok(enc) => stream.write_all(&oaf::frame_tl_data(sid, &enc)).await.is_ok(),
                                                                                                    Err(_) => false,
                                                                                                },
                                                                                                Err(_) => false,
                                                                                            };
                                                                                            if !queued { ticket.finish("failed", None); }
                                                                                            tokio::spawn(material_flow::on_receipt(ticket, owner, epoch, generation, peers.clone(), clip_bridge.clone()));
                                                                                        }
                                                                                    }
                                                                                    if !queued {
                                                                                        clipboard::notify_desktop("OPPO 互联", "手机有新增文件，可在最近文件中查看").await;
                                                                                    }
                                                                                }
                                                                            } else if msg.payload_text().contains("Oplus_HeySynergy_ApplicationRelay_00") {
                                                                                let pt_txt = msg.payload_text();
                                                                                info!("AppRelay handoff received");
                                                                                // If the handoff payload contains an http(s) URL, open it in the default browser
                                                                                if let Some(start) = pt_txt.find("https://").or_else(|| pt_txt.find("http://")) {
                                                                                    let url: String = pt_txt[start..]
                                                                                        .chars()
                                                                                        .take_while(|c| !matches!(c, '"' | '\\' | ' ' | '}' | ',' | '\n' | '\r'))
                                                                                        .collect();
                                                                                    if url.len() > 10 {
                                                                                        info!("AppRelay opening web link in browser");
                                                                                        let _ = tokio::process::Command::new("xdg-open").arg(&url).spawn();
                                                                                        clipboard::notify_desktop("O+ Connect • App Relay", &format!("Opened {url}")).await;
                                                                                    }
                                                                                }
                                                                            } else if msg.payload_text().contains("Oplus_Wifi_NetShare") {
                                                                                let pt_txt = msg.payload_text();
                                                                                info!("Hotspot configuration received");
                                                                                if let Ok(v) = serde_json::from_str::<serde_json::Value>(&pt_txt) {
                                                                                    if let Some(p_str) = v.get("dbs_msg_payload").and_then(|x| x.as_str()) {
                                                                                        if let Ok(p) = serde_json::from_str::<serde_json::Value>(p_str) {
                                                                                            let entry = if let Some(arr) = p.as_array() {
                                                                                                arr.iter()
                                                                                                    .find(|e| e.get("connect_state").and_then(|s| s.as_i64()) == Some(1))
                                                                                                    .or_else(|| arr.first())
                                                                                            } else {
                                                                                                Some(&p)
                                                                                            };
                                                                                            if let Some(e) = entry {
                                                                                                let strip_q = |s: &str| s.trim().trim_matches('"').to_string();
                                                                                                let ssid = e
                                                                                                    .get("SSID")
                                                                                                    .or_else(|| e.get("ssid"))
                                                                                                    .or_else(|| e.get("wifiSsid"))
                                                                                                    .and_then(|x| x.as_str())
                                                                                                    .map(strip_q)
                                                                                                    .unwrap_or_default();
                                                                                                let pwd = e
                                                                                                    .get("password")
                                                                                                    .or_else(|| e.get("wifiPwd"))
                                                                                                    .or_else(|| e.get("presharedKey"))
                                                                                                    .and_then(|x| x.as_str())
                                                                                                    .map(strip_q)
                                                                                                    .unwrap_or_default();
                                                                                                if !ssid.is_empty() {
                                                                                                    let already_on = tokio::process::Command::new("nmcli")
                                                                                                        .args(["-t", "-f", "active,ssid", "dev", "wifi"])
                                                                                                        .output()
                                                                                                        .await
                                                                                                        .ok()
                                                                                                        .map(|o| {
                                                                                                            String::from_utf8_lossy(&o.stdout)
                                                                                                                .lines()
                                                                                                                .any(|l| l == format!("yes:{ssid}"))
                                                                                                        })
                                                                                                        .unwrap_or(false);
                                                                                                    if already_on {
                                                                                                        info!("  -> Instant Hotspot SSID={ssid:?} already active on Wi-Fi — skipping nmcli");
                                                                                                    } else {
                                                                                                        info!("  -> Instant Hotspot connecting via nmcli to SSID={ssid:?}");
                                                                                                        let mut cmd = tokio::process::Command::new("nmcli");
                                                                                                        cmd.args(["dev", "wifi", "connect", &ssid]);
                                                                                                        if !pwd.is_empty() {
                                                                                                            cmd.args(["password", &pwd]);
                                                                                                        }
                                                                                                        let _ = cmd.spawn();
                                                                                                        clipboard::notify_desktop(
                                                                                                            "O+ Connect • Instant Hotspot",
                                                                                                            &format!("Connecting to phone hotspot \"{ssid}\"..."),
                                                                                                        )
                                                                                                        .await;
                                                                                                    }
                                                                                                }
                                                                                            }
                                                                                        }
                                                                                    }
                                                                                }
                                                                            }
                                                                        }
                                                                        Err(e) => {
                                                                            info!(
                                                                                "  -> DataBus decrypted (t={t}, {}B) non-DBR ({e}): hex={}",
                                                                                pt.len(),
                                                                                hex::encode(&pt[..pt.len().min(128)])
                                                                            );
                                                                        }
                                                                    }
                                                                }
                                                                Err(e) => {
                                                                    warn!(
                                                                        "  DataBus Session 8 decrypt failed: {e} ({}B) hex={}",
                                                                        full_msg.len(),
                                                                        hex::encode(&full_msg[..full_msg.len().min(64)])
                                                                    );
                                                                }
                                                            }
                                                        } else {
                                                            warn!("  DataBus Session 8 RX ({}B) before AppCipher init", full_msg.len());
                                                        }
                                                    }
                                                    sid => {
                                                        if oshare_router.lookup(sid).is_some() {
                                                            // OShare sessions (10, 11) use the same OAF AppCipher (0x04 + 2B + t_be64 + AES-128-GCM).
                                                            let decrypted = if full_msg.first() == Some(&0x04) {
                                                                if let Some(ref cipher) = app_cipher {
                                                                    match cipher.decrypt_frame(&full_msg) {
                                                                        Ok((t, pt)) => {
                                                                            // OShare compresses JSON payloads with GZIP (`1f 8b`).
                                                                            let plain = if pt.len() >= 2 && pt[0] == 0x1f && pt[1] == 0x8b {
                                                                                use std::io::Read;
                                                                                let mut dec = flate2::read::GzDecoder::new(pt.as_slice());
                                                                                let mut out = Vec::new();
                                                                                if dec.by_ref().take(16 * 1024 * 1024 + 1).read_to_end(&mut out).is_ok() && out.len() <= 16 * 1024 * 1024 {
                                                                                    out
                                                                                } else {
                                                                                    pt
                                                                                }
                                                                            } else {
                                                                                pt
                                                                            };

                                                                            info!(
                                                                                "  -> *** DECRYPTED OSHARE (sid={sid}, t={t}, {}B) ***",
                                                                                plain.len(),
                                                                            );
                                                                            if let Some(tx) = OSHARE_RX_TX.get().filter(|_| peers.selected(&oshare_router.peer_device_id).is_some()) {
                                                                                if let Some(line) = peers::oshare_event(&oshare_router.peer_device_id, &plain) {
                                                                            let _ = tx.send(line);
                                                                        }
                                                                            }
                                                                            Some(plain)
                                                                        }
                                                                        Err(e) => {
                                                                            warn!("  OShare sid={sid} AppCipher decrypt failed: {e}");
                                                                            None
                                                                        }
                                                                    }
                                                                } else {
                                                                    None
                                                                }
                                                            } else {
                                                                None
                                                            };
                                                            if oshare_router.ctrl_sid == Some(sid) && decrypted.is_none() {
                                                                warn!("Ignoring unauthenticated OShare control message");
                                                                continue;
                                                            }
                                                            let payload_for_router = decrypted.as_deref().unwrap_or(&full_msg);
                                                            let ready = oshare_router.init_info.is_some();
                                                            let management_ready = oshare_router.management_ready();
                                                            oshare_router.foreground = peers.selected(&oshare_router.peer_device_id).is_some();
                                                            let replies = oshare_router.handle_data(sid, payload_for_router);
                                                            if management_ready && !oshare_router.management_ready() {
                                                                pending_oshare_raw.clear();
                                                                peers.files_unavailable(&oshare_router.peer_device_id);
                                                            } else if !ready {
                                                                if let Some(info) = &oshare_router.init_info {
                                                                    peers.ready(&oshare_router.peer_device_id, info);
                                                                } else if !management_ready && oshare_router.management_ready() {
                                                                    peers.management_ready(&oshare_router.peer_device_id);
                                                                }
                                                            }
                                                            for reply_bytes in replies {
                                                                let out_bytes = if decrypted.is_some() {
                                                                    let Some(cipher) = app_cipher.as_mut() else { continue; };
                                                                    let Ok(encrypted) = cipher.encrypt_frame_compact(&reply_bytes) else { continue; };
                                                                    encrypted
                                                                } else {
                                                                    reply_bytes
                                                                };
                                                                let frame = oaf::frame_tl_data(sid, &out_bytes);
                                                                info!("  <- TX OShare RPC on session={sid} ({}B)", frame.len());
                                                                let _ = stream.write_all(&frame).await;
                                                            }
                                                            if oshare_router.foreground && oshare_router.management_ready() && !pending_oshare_raw.is_empty() {
                                                                if let (Some(os_sid), Some(ref mut cipher)) = (oshare_router.ctrl_sid, app_cipher.as_mut()) {
                                                                    for queued in pending_oshare_raw.drain(..) {
                                                                        if let Ok(enc) = cipher.encrypt_frame_compact(queued.as_bytes()) {
                                                                            let frame = oaf::frame_tl_data(os_sid, &enc);
                                                                            info!("  <- TX Flushed queued OShare RAW on sid={os_sid} ({}B)", frame.len());
                                                                            let _ = stream.write_all(&frame).await;
                                                                        }
                                                                    }
                                                                }
                                                            }
                                                        } else {
                                                            let preview =
                                                                String::from_utf8_lossy(&full_msg);
                                                            info!(
                                                                "  -> OAF Session {sid} RX ({}B): hex={} text={:?}",
                                                                full_msg.len(),
                                                                hex::encode(&full_msg[..full_msg.len().min(128)]),
                                                                &preview[..preview.len().min(200)]
                                                            );
                                                        }
                                                    }
                                                }
                                            }
                                        }
                                        Err(e) => {
                                            warn!(
                                                "OAF TL decode error: {e} raw={}",
                                                hex::encode(&payload)
                                            );
                                        }
                                    }
                                }
                            }
                        }
                    }
                    Err(e) => {
                        warn!("DataTrans :{port} read error from {peer}: {e}");
                        break;
                    }
                }
                }
            }
        });
    }
}

/// Parse one or more file paths from a CLI argument string (handles quotes and `\ ` escapes).
fn split_cli_paths(input: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut cur = String::new();
    let mut quote: Option<char> = None;
    let mut chars = input.trim().chars().peekable();
    while let Some(c) = chars.next() {
        match quote {
            Some(q) if c == q => {
                quote = None;
            }
            Some(_) => cur.push(c),
            None => match c {
                '\'' | '"' => quote = Some(c),
                '\\' => {
                    if let Some(next) = chars.next() {
                        cur.push(next);
                    }
                }
                c if c.is_whitespace() => {
                    if !cur.is_empty() {
                        out.push(std::mem::take(&mut cur));
                    }
                }
                _ => cur.push(c),
            },
        }
    }
    if !cur.is_empty() {
        out.push(cur);
    }
    // If the user pasted an unquoted path with spaces that exists as a whole, treat it as one path.
    if out.len() > 1 {
        let trimmed = input.trim().trim_matches(|c| c == '\'' || c == '"');
        if std::path::Path::new(trimmed).exists() {
            return vec![trimmed.to_string()];
        }
    }
    out
}

fn safe_sdp_text(value: &str) -> String {
    let mut output = String::new();
    for character in value.chars().filter(|character| !character.is_control()) {
        if output.len() + character.len_utf8() > 256 { break; }
        output.push(character);
    }
    output
}

fn build_lan_sdp_packet(
    method: &str,
    pc_name: &str,
    virtual_ip: &str,
    target_pdid: Option<&str>,
    dsp_port: u16,
    scp_port: u16,
) -> String {
    let ad = account::local_digest().unwrap_or_else(|| "000000".to_string());
    build_lan_sdp_packet_with_digest(method, pc_name, virtual_ip, target_pdid, dsp_port, scp_port, &ad, paths::device_id())
}

fn build_lan_sdp_packet_with_digest(
    method: &str,
    pc_name: &str,
    virtual_ip: &str,
    target_pdid: Option<&str>,
    dsp_port: u16,
    scp_port: u16,
    local_digest: &str,
    local_pdid: &str,
) -> String {
    let ad = discovery::normalize_account_digest(local_digest).unwrap_or_else(|| "000000".to_string());
    let pdid = discovery::normalize_protocol_device_id(local_pdid).expect("valid local protocol identity");
    let pc_name = safe_sdp_text(pc_name);
    let virtual_ip = virtual_ip.parse::<std::net::Ipv4Addr>().map(|ip| ip.to_string()).unwrap_or_default();
    let mut packet = format!(
        "{method} * HTTP/1.1\r\nMAN: \"sdp/1\"\r\nNS: scp.device\r\nDSP: {dsp_port}\r\nCSP: {scp_port}\r\nDMS: 0\r\nPDID: {pdid}\r\nAD: {ad}\r\nDT: 6\r\nDN: {pc_name}\r\nSWH: 1\r\n"
    );
    if let Some(target) = target_pdid.and_then(discovery::normalize_protocol_device_id) {
        packet.push_str(&format!("DLT: {target}\r\n"));
    }
    packet.push_str(&format!("VIRTUAL_IP: {virtual_ip}\r\n"));
    if method == "SENSELESS-ACK" { packet.push_str("NSDATA: \r\n"); }
    packet.push_str("\r\n");
    packet
}

/// An anonymous QUERY can ask for the PC's identity; it cannot identify a peer.
fn is_anonymous_lan_query(text: &str) -> bool {
    if text.len() > 4096 || !text.ends_with("\r\n\r\n") { return false; }
    let mut lines = text[..text.len()-4].split("\r\n");
    if lines.next() != Some("QUERY * HTTP/1.1") { return false; }
    let mut headers = std::collections::HashMap::new();
    for line in lines {
        let Some((key, value)) = line.split_once(':') else { return false; };
        if key.is_empty() || key.len() > 32
            || !key.bytes().all(|byte| byte.is_ascii_uppercase() || byte.is_ascii_digit() || matches!(byte, b'_' | b'-'))
            || value.chars().any(|character| character.is_control())
            || headers.insert(key, value.trim()).is_some() || headers.len() > 32
        { return false; }
    }
    headers.get("MAN") == Some(&"\"sdp/1\"")
        && headers.get("NS") == Some(&"scp.device") && !headers.contains_key("PDID")
}

async fn read_lan_probe_packet(stream: &mut TcpStream) -> anyhow::Result<String> {
    tokio::time::timeout(std::time::Duration::from_secs(3), async {
        let mut bytes = Vec::with_capacity(4096);
        let mut buffer = [0u8; 1024];
        loop {
            let remaining = (4097 - bytes.len()).min(buffer.len());
            let read = stream.read(&mut buffer[..remaining]).await?;
            if read == 0 { anyhow::bail!("incomplete LAN probe"); }
            bytes.extend_from_slice(&buffer[..read]);
            if bytes.len() > 4096 { anyhow::bail!("LAN probe exceeds 4096 bytes"); }
            if bytes.windows(4).any(|window| window == b"\r\n\r\n") {
                return String::from_utf8(bytes).map_err(Into::into);
            }
        }
    }).await.map_err(|_| anyhow::anyhow!("LAN probe deadline exceeded"))?
}

async fn record_lan_sdp_packet(
    packet: &discovery::LanSdpPacket,
    peer: std::net::SocketAddr,
    device_store: &SharedStore,
    discovery_reg: &discovery::SharedDiscovery,
    databus_tx: &tokio::sync::broadcast::Sender<String>,
) {
    if packet.pdid == paths::device_id() { return; }
    if packet.method == "GOODBYE" {
        if let Some(event) = discovery_reg.write().await.remove_device(&packet.pdid) {
            let _ = databus_tx.send(event);
        }
        return;
    }
    // These are hints about the peer, never inputs to this PC's account identity.
    let _ = device_store.write().await.update_lan_hint(
        &packet.pdid, &peer.ip().to_string(), packet.ad.as_deref().unwrap_or(""),
    );
    discovery::record_lan_sdp_beacon(
        discovery_reg, databus_tx, device_store, &peer.ip().to_string(), &packet.pdid,
        packet.dn.as_deref(), packet.ad.as_deref(), packet.csp, packet.dt,
    ).await;
}

fn lan_sdp_reply_method(packet: &discovery::LanSdpPacket, policy: &seamless::SenselessPolicy) -> Option<&'static str> {
    match packet.method.as_str() {
        "QUERY" => Some("ANNOUNCE"),
        "PING" => Some("PONG"),
        "SENSELESS" if policy.discovery_allowed()
            && !policy.blocked_today(&packet.pdid)
            && account::local_digest().as_deref() == packet.ad.as_deref()
            && packet.ad.is_some() => Some("SENSELESS-ACK"),
        _ => None,
    }
}

async fn handle_tcp_probe(
    mut stream: TcpStream,
    peer: std::net::SocketAddr,
    pc_name: String,
    device_store: SharedStore,
    discovery_reg: discovery::SharedDiscovery,
    databus_tx: tokio::sync::broadcast::Sender<String>,
    virtual_ip: String,
    scp_port: u16,
    policy: Arc<seamless::SenselessPolicy>,
) {
    let text = match read_lan_probe_packet(&mut stream).await {
        Ok(text) => text,
        Err(error) => { info!("TCP probe {peer} rejected: {error}"); return; }
    };
    let reply_method = if let Some(packet) = discovery::parse_lan_sdp_packet(&text) {
        if packet.pdid == paths::device_id() { return; }
        record_lan_sdp_packet(&packet, peer, &device_store, &discovery_reg, &databus_tx).await;
        lan_sdp_reply_method(&packet, &policy)
    } else if is_anonymous_lan_query(&text) {
        Some("ANNOUNCE")
    } else {
        info!("TCP probe {peer} discarded malformed LanSdp packet");
        return;
    };
    if let Some(method) = reply_method {
        let reply = build_lan_sdp_packet(method, &pc_name, &virtual_ip, None, 10151, scp_port);
        let _ = stream.write_all(reply.as_bytes()).await;
        let _ = stream.shutdown().await;
    }
}

async fn handle_udp_lan_sdp_packet(
    bytes: &[u8],
    peer: std::net::SocketAddr,
    send_socket: &UdpSocket,
    pc_name: &str,
    device_store: &SharedStore,
    discovery_reg: &discovery::SharedDiscovery,
    databus_tx: &tokio::sync::broadcast::Sender<String>,
    virtual_ip: &str,
    scp_port: u16,
    policy: &seamless::SenselessPolicy,
) {
    if bytes.len() > 4096 { return; }
    let Ok(text) = std::str::from_utf8(bytes) else { return; };
    let reply_method = if let Some(packet) = discovery::parse_lan_sdp_packet(text) {
        if packet.pdid == paths::device_id() { return; }
        record_lan_sdp_packet(&packet, peer, device_store, discovery_reg, databus_tx).await;
        lan_sdp_reply_method(&packet, policy)
    } else if is_anonymous_lan_query(text) {
        Some("ANNOUNCE")
    } else { return; };
    if let Some(method) = reply_method {
        let reply = build_lan_sdp_packet(method, pc_name, virtual_ip, None, 10151, scp_port);
        let _ = send_socket.send_to(reply.as_bytes(), peer).await;
    }
}

/// LanSdp discovery uses only this account's digest, including discovery of
/// never-paired phones. A paired history remains a directed reachability hint.
async fn run_udp_lansdp_and_senseless(
    port: u16,
    pc_name: String,
    device_store: SharedStore,
    discovery_reg: discovery::SharedDiscovery,
    databus_tx: tokio::sync::broadcast::Sender<String>,
    virtual_ip: String,
    scp_port: u16,
    policy: Arc<seamless::SenselessPolicy>,
) -> anyhow::Result<()> {
    let socket = UdpSocket::bind(("0.0.0.0", port)).await?;
    let multicast: std::net::Ipv4Addr = "239.255.255.250".parse()?;
    socket.join_multicast_v4(multicast, std::net::Ipv4Addr::UNSPECIFIED)?;
    socket.set_multicast_loop_v4(false)?;
    let send_socket = UdpSocket::bind(("0.0.0.0", 10151u16)).await?;
    send_socket.set_multicast_loop_v4(false)?;
    send_socket.set_broadcast(true)?;
    info!("LanSdp listener :{port}, source DSP=10151, CSP={scp_port}");
    let mut receive_buffer = [0u8; 4097];
    let mut response_buffer = [0u8; 4097];
    let mut beacon_tick = tokio::time::interval(std::time::Duration::from_secs(5));
    loop {
        tokio::select! {
            result = socket.recv_from(&mut receive_buffer) => {
                if let Ok((size, peer)) = result {
                    handle_udp_lan_sdp_packet(&receive_buffer[..size], peer, &send_socket, &pc_name,
                        &device_store, &discovery_reg, &databus_tx, &virtual_ip, scp_port, &policy).await;
                }
            }
            // Directed ACKs normally return to the advertised DSP source port.
            result = send_socket.recv_from(&mut response_buffer) => {
                if let Ok((size, peer)) = result {
                    handle_udp_lan_sdp_packet(&response_buffer[..size], peer, &send_socket, &pc_name,
                        &device_store, &discovery_reg, &databus_tx, &virtual_ip, scp_port, &policy).await;
                }
            }
            _ = beacon_tick.tick() => {
                if !policy.discovery_allowed() { continue; }
                let peers: Vec<store::PairedDevice> = device_store.read().await.devices.values()
                    .filter(|device| !policy.blocked_today(&device.device_id)).cloned().collect();
                if account::local_digest().is_none() && peers.is_empty() { continue; }
                for method in ["ANNOUNCE", "SENSELESS"] {
                    let packet = build_lan_sdp_packet(method, &pc_name, &virtual_ip, None, 10151, scp_port);
                    let _ = send_socket.send_to(packet.as_bytes(), (multicast, port)).await;
                }
                for peer in peers {
                    let ip = if !peer.last_lan_ip.is_empty() { &peer.last_lan_ip } else { &peer.last_ip };
                    let Ok(ip) = ip.parse::<std::net::Ipv4Addr>() else { continue; };
                    if ip.is_loopback() || ip.is_unspecified() || ip.is_multicast() || ip.is_broadcast()
                        || ip.octets()[..2] == [172, 31] { continue; }
                    for method in ["ANNOUNCE", "SENSELESS"] {
                        let packet = build_lan_sdp_packet(method, &pc_name, &virtual_ip, Some(&peer.device_id), 10151, scp_port);
                        let _ = send_socket.send_to(packet.as_bytes(), (ip, port)).await;
                    }
                }
            }
        }
    }
}

fn connection_status(status: &str, usb: &[usb::Device]) {
    let event = serde_json::json!({"status":status,"usb":usb,"seq":rand::random::<u64>().to_string()});
    let _ = paths::write_private(&paths::runtime_file("oplus-connectd-connection.json"), &event.to_string());
}

async fn manual_target(arg: &str, default_port: u16, store: &SharedStore, discovery: &discovery::SharedDiscovery)
    -> Option<(store::PairedDevice, String, u16)> {
    let (target,port) = match arg.split_once([' ',':']) {
        Some((query,port)) => (query,Some(port.trim().parse::<u16>().ok().filter(|port| *port>0)?)),
        None => (arg,None),
    };
    let explicit_ip = target.parse::<std::net::Ipv4Addr>().ok();
    let dev = {
        let store = store.read().await;
        if target.is_empty() && store.devices.len() == 1 {
            store.devices.values().next()?.clone()
        } else if let Some(id) = discovery::normalize_protocol_device_id(target) {
            store.devices.get(&id)?.clone()
        } else {
            let ip = explicit_ip?;
            let mut matching = store.devices.values().filter(|d| d.last_ip==target || d.last_lan_ip==target);
            let selected = matching.next()?.clone();
            if matching.next().is_some() || ip.is_unspecified() || ip.is_multicast() { return None; }
            selected
        }
    };
    let (ip,service) = if explicit_ip.is_some() {
        (target.to_string(),default_port)
    } else if let Some(found) = discovery.read().await.resolve_target(&dev.device_id) {
        found
    } else {
        let saved = if !dev.last_lan_ip.is_empty() { &dev.last_lan_ip } else { &dev.last_ip };
        if saved.starts_with("172.31.") || saved.parse::<std::net::Ipv4Addr>().ok()?.is_loopback() {return None;}
        (saved.clone(),default_port)
    };
    Some((dev,ip,port.unwrap_or(if service==0 {default_port} else {service})))
}

async fn wait_for_oaf_connection(peers: &peers::Peers, device_id: &str, budget: std::time::Duration) -> anyhow::Result<()> {
    let deadline=tokio::time::Instant::now()+budget;
    loop {
        if peers.contains(device_id) { return Ok(()); }
        if tokio::time::Instant::now()>=deadline {anyhow::bail!("Authenticated OAF connection for target device did not arrive");}
        tokio::time::sleep(std::time::Duration::from_millis(50)).await;
    }
}

/// Observe current account/network/UI gates and fresh discovery candidates.
/// Automatic dialing is exclusively reserved for the recovered OOB transport;
/// no periodic UKEY2 fallback can turn this into a phone confirmation loop.
async fn run_senseless_state_loop(
    policy: Arc<seamless::SenselessPolicy>,
    discovery_reg: discovery::SharedDiscovery,
    peers: SharedPeers,
    ui_clients: Arc<AtomicUsize>,
    databus_tx: tokio::sync::broadcast::Sender<String>,
    qr_base_url: String,
    pc_name: String,
    device_store: SharedStore,
) {
    let system_bus = zbus::Connection::system().await.ok();
    let session_bus = zbus::Connection::session().await.ok();
    let mut tick = tokio::time::interval(std::time::Duration::from_secs(2));
    let mut last_digest = None;
    let mut last_state = String::new();
    loop {
        tick.tick().await;
        if let Err(error) = policy.refresh_preferences() {
            warn!("Unable to read automatic-connection preference: {error}");
        }
        let identity = account::identity_scope();
        policy.set_account(identity.as_deref(), account::auth_ready());
        let connected = peers.any.load(Ordering::SeqCst);
        let ui_active = ui_clients.load(Ordering::SeqCst) > 0;
        policy.refresh_ui_active(&ui_clients);
        let network_online = if let Some(bus) = system_bus.as_ref() {
            match zbus::Proxy::new(bus, "org.freedesktop.NetworkManager", "/org/freedesktop/NetworkManager", "org.freedesktop.NetworkManager").await {
                Ok(proxy) => tokio::time::timeout(std::time::Duration::from_secs(1), proxy.get_property::<u32>("State"))
                    .await.ok().and_then(Result::ok).is_some_and(|state| state >= 50),
                Err(_) => false,
            }
        } else { false };
        policy.set_network_online(network_online);
        let screen_locked = if let Some(bus) = session_bus.as_ref() {
            match zbus::Proxy::new(bus, "org.freedesktop.ScreenSaver", "/ScreenSaver", "org.freedesktop.ScreenSaver").await {
                Ok(proxy) => tokio::time::timeout(std::time::Duration::from_secs(1), proxy.call::<_, _, bool>("GetActive", &()))
                    .await.ok().and_then(Result::ok).unwrap_or(true),
                Err(_) => true,
            }
        } else { true };
        policy.set_screen_locked(screen_locked);
        let digest = account::local_digest();
        if digest != last_digest {
            refresh_qr_account_digest(&qr_base_url);
            if let Err(error) = account::sync() { warn!("Unable to update local account state: {error}"); }
            last_digest = digest;
        }
        let candidates = discovery_reg.read().await.same_account_candidates(std::time::Instant::now());
        let mut blocked = std::collections::BTreeMap::<String, usize>::new();
        for candidate in &candidates {
            if peers.contains(&candidate.device_id) { continue; }
            match policy.try_auto(&candidate.device_id, &candidate.ip, seamless::Direction::Outbound, true) {
                Ok(mut lease) => {
                    let Some(session) = account::read_session() else { continue; };
                    let instant = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)
                        .map(|time|time.as_secs_f64()).unwrap_or(0.0);
                    let Some(credentials) = trustring::credentials_for_session(&session, instant).filter(|value|value.registered) else { continue; };
                    let mut dev = device_store.read().await.devices.get(&candidate.device_id).cloned().unwrap_or(store::PairedDevice {
                        device_id:candidate.device_id.clone(), device_name:candidate.device_name.clone(), model_id:candidate.model_id.clone(),
                        ksc_hex:String::new(), ksc_alias_hex:String::new(), last_ip:candidate.ip.clone(),
                        last_lan_ip:candidate.ip.clone(), account_digest:candidate.account_digest.clone(),
                    });
                    dev.last_ip = candidate.ip.clone(); dev.last_lan_ip = candidate.ip.clone();
                    let port = if candidate.port == 0 { 10152 } else { candidate.port };
                    let policy = policy.clone(); let connected = peers.clone();
                    let store = device_store.clone(); let name = pc_name.clone();
                    *blocked.entry("attempt_started".to_string()).or_default() += 1;
                    tokio::spawn(async move {
                        let attempt = async {
                            connect_to_phone_scp(&dev.last_ip, port, &name, &dev, store,
                                OutboundAuthentication::SameAccount { credentials, session }, &connected).await?;
                            wait_for_oaf_connection(&connected,&dev.device_id,std::time::Duration::from_secs(15)).await?;
                            anyhow::Ok(())
                        };
                        tokio::select! {
                            _ = lease.cancelled() => {
                                if connected.contains(&dev.device_id) && account::peer_authenticated(&dev.device_id)
                                    && wait_for_oaf_connection(&connected,&dev.device_id,std::time::Duration::from_secs(1)).await.is_ok() {
                                    let _ = policy.note_success(&dev.device_id,false);
                                    info!("Silent SCP and OAF authentication completed");
                                } else {info!("Silent SCP attempt cancelled by connection policy");}
                            },
                            result = tokio::time::timeout(std::time::Duration::from_secs(60), attempt) => match result {
                                Ok(Ok(())) => { let _ = policy.note_success(&dev.device_id, false); info!("Silent SCP and OAF authentication completed"); },
                                result => { let delay = policy.record_failure(&dev.device_id);
                                    match result { Ok(Err(error)) => warn!(reason=%error, retry_seconds=delay.as_secs(), "Silent connection failed"),
                                        _ => warn!(retry_seconds=delay.as_secs(), "Silent connection deadline exceeded") }
                                },
                            },
                        }
                    });
                }
                Err(reason) => { *blocked.entry(format!("{reason:?}")).or_default() += 1; }
            }
        }
        let state = serde_json::json!({
            "event":"senseless_state", "enabled":ble_adv::is_auto_connect_enabled(),
            "discovery_allowed":policy.discovery_allowed(), "account_ready":account::auth_ready(),
            "candidate_count":candidates.len(), "connected":connected, "ui_active":ui_active,
            "network_online":network_online, "screen_locked":screen_locked,
            "transport_ready":true, "blocked":blocked,
        }).to_string();
        if state != last_state {
            let _ = std::fs::write(paths::runtime_file("oplus-connectd-seamless.json"), &state);
            let _ = databus_tx.send(state.clone());
            last_state = state;
        }
    }
}

async fn run_heartbeat_server(port: u16) -> anyhow::Result<()> {
    let listener = TcpListener::bind(("0.0.0.0", port)).await?;
    info!("Heartbeat TCP listener bound on 0.0.0.0:{port}");
    loop {
        let (mut stream, peer) = listener.accept().await?;
        info!("Heartbeat connection from {peer}");
        tokio::spawn(async move {
            let mut buf = vec![0u8; 4096];
            while let Ok(n) = stream.read(&mut buf).await {
                if n == 0 {
                    break;
                }
                let text = String::from_utf8_lossy(&buf[..n]);
                if text.starts_with("PING ") {
                    let pong = "PONG * HTTP/1.1\r\nMAN: \"sdp/1\"\r\n\r\n";
                    let _ = stream.write_all(pong.as_bytes()).await;
                    let _ = stream.flush().await;
                } else {
                    info!("Heartbeat RX {} bytes from {}: {:?}", n, peer, text);
                }
            }
        });
    }
}

/// Enable Linux TCP keepalive on an accepted OAF socket so sudden phone power-off / Wi-Fi drop
/// is detected within ~17 seconds (8s idle + 3 * 3s probes) instead of hanging for 2 hours.
fn enable_tcp_keepalive(stream: &TcpStream) {
    #[cfg(target_os = "linux")]
    {
        use std::os::unix::io::AsRawFd;
        extern "C" {
            fn setsockopt(
                sockfd: i32,
                level: i32,
                optname: i32,
                optval: *const std::ffi::c_void,
                optlen: u32,
            ) -> i32;
        }
        const SOL_SOCKET: i32 = 1;
        const SO_KEEPALIVE: i32 = 9;
        const IPPROTO_TCP: i32 = 6;
        const TCP_KEEPIDLE: i32 = 4;
        const TCP_KEEPINTVL: i32 = 5;
        const TCP_KEEPCNT: i32 = 6;
        let fd = stream.as_raw_fd();
        let one: i32 = 1;
        let idle: i32 = 8;
        let intvl: i32 = 3;
        let cnt: i32 = 3;
        unsafe {
            setsockopt(fd, SOL_SOCKET, SO_KEEPALIVE, &one as *const _ as _, 4);
            setsockopt(fd, IPPROTO_TCP, TCP_KEEPIDLE, &idle as *const _ as _, 4);
            setsockopt(fd, IPPROTO_TCP, TCP_KEEPINTVL, &intvl as *const _ as _, 4);
            setsockopt(fd, IPPROTO_TCP, TCP_KEEPCNT, &cnt as *const _ as _, 4);
        }
    }
}

fn detect_local_lan_ip() -> Option<String> {
    let sock = std::net::UdpSocket::bind("0.0.0.0:0").ok()?;
    sock.connect("8.8.8.8:80").ok()?;
    match sock.local_addr().ok()? {
        std::net::SocketAddr::V4(a) => Some(a.ip().to_string()),
        _ => None,
    }
}

fn read_saved_account_json() -> Option<serde_json::Value> {
    account::read_session()
}

fn qr_base_url_for_account() -> &'static str {
    if let Some(acc) = read_saved_account_json() {
        let brand = acc.get("brand").and_then(|x| x.as_str()).unwrap_or("");
        let country = acc.get("countryCode").and_then(|x| x.as_str()).unwrap_or("");
        if brand == "OppoChina" || country.eq_ignore_ascii_case("CN") {
            return "https://pc-assistant-cn.allawnfs.com/h5/index.html";
        }
        return "https://pc-assistant-sg.allawnofs.com/h5/index.html";
    }
    qr::DEFAULT_QR_BASE_URL
}

fn refresh_qr_account_digest(base_url: &str) {
    let path = paths::runtime_file("oplus-connectd-qr.json");
    let Ok(raw) = std::fs::read_to_string(&path) else { return; };
    let Ok(mut value) = serde_json::from_str::<serde_json::Value>(&raw) else { return; };
    let Some(lan) = value.get_mut("lan_connect").and_then(serde_json::Value::as_object_mut) else { return; };
    let digest = account::local_digest().unwrap_or_else(|| "000000".to_string());
    lan.insert("acc".into(), serde_json::Value::String(digest));
    let json = value.to_string();
    let temporary = path.with_extension("tmp");
    if std::fs::write(&temporary, &json).and_then(|_| std::fs::rename(&temporary, &path)).is_err() { return; }
    let url = format!("{base_url}?param={json}");
    if let Ok(code) = qrcode::QrCode::new(url.as_bytes()) {
        let svg = code.render::<qrcode::render::svg::Color>().min_dimensions(384,384).quiet_zone(true).build();
        let svg_path = paths::runtime_file("oplus-connectd-qr.svg");
        let temporary = svg_path.with_extension("tmp");
        let _ = std::fs::write(&temporary, svg).and_then(|_| std::fs::rename(temporary, svg_path));
    }
}

fn write_screen_state(
    cast_servers: &std::collections::HashMap<u32, cast::OdmfSignalingServer>,
    usb_casts: &std::collections::HashMap<u32, usb_cast::UsbCastSession>,
    expand_session: &Option<expand_cast::ExpandCastSession>,
) {
    let mut cast_cids: Vec<u32> = cast_servers.keys().copied().collect();
    for cid in usb_casts.keys() {
        if !cast_cids.contains(cid) {
            cast_cids.push(*cid);
        }
    }
    cast_cids.sort_unstable();
    let payload = serde_json::json!({
        "cast_active": !cast_cids.is_empty(),
        "cast_cids": cast_cids,
        "expand_active": expand_session.is_some(),
        "expand_mode": expand_session.as_ref().map(|s| s.mode()).unwrap_or(0),
        "video_socket": cast_webrtc::video_stream_sock(0),
    });
    let _ = std::fs::write(
        paths::runtime_file("oplus-connectd-screen.json"),
        payload.to_string(),
    );
}

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    let mut args = Args::parse();
    if args.remote_media {
        tracing_subscriber::fmt().with_writer(std::io::stderr).init();
        return remote_media::run().await;
    }
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| "oplus_connectd=info".into()),
        )
        .init();

    paths::initialize()?;
    if args.ctl_sock.is_empty() {
        args.ctl_sock = paths::runtime_file("oplus-connectd.sock").to_string_lossy().into_owned();
    }

    if let Some(cmd) = args.send {
        let mut sock = UnixStream::connect(&args.ctl_sock).await?;
        sock.write_all(format!("{cmd}\n").as_bytes()).await?;
        sock.flush().await?;
        println!("Sent to {}: {cmd}", args.ctl_sock);
        return Ok(());
    }

    let local_ip = if !args.ip.is_empty() {
        args.ip.clone()
    } else {
        detect_local_lan_ip().unwrap_or_else(|| "127.0.0.1".to_string())
    };
    if let Err(error) = account::sync() {
        warn!("Unable to publish local account state: {error}");
    }
    ndsf::spawn_worker();
    trustring::spawn_worker();
    let account_digest = account::local_digest().unwrap_or_else(|| "000000".to_string());
    let seamless_policy = seamless::SenselessPolicy::load()?;
    let identity = account::identity_scope();
    seamless_policy.set_account(identity.as_deref(), account::auth_ready());
    let ui_clients = Arc::new(AtomicUsize::new(0));
    let qr_payload = qr::LanConnectQr {
        lan_connect: qr::QrInfo {
            addr: format!("{}:{}", local_ip, args.scp_port),
            ssid: args.ssid.clone(),
            dvd: paths::device_id().to_string(),
            d_type: args.d_type,
            name: args.name.clone(),
            model: "93CA67".to_string(),
            ver: args.ver,
            acc: account_digest,
            cp: "mac".to_string(),
            lang: "zh-CN".to_string(),
        },
    };

    let peers = peers::Peers::new(paths::runtime_dir());
    connection_status("idle", &[]);
    if let Ok(qr_json) = serde_json::to_string(&qr_payload) {
        let _ = std::fs::write(crate::paths::runtime_file("oplus-connectd-qr.json"), qr_json);
    }
    let base_url = if !args.base_url.is_empty() {
        args.base_url.as_str()
    } else {
        qr_base_url_for_account()
    };
    let url = qr_payload.build_url(base_url);
    if let Ok(code) = qrcode::QrCode::new(url.as_bytes()) {
        let svg = code.render::<qrcode::render::svg::Color>()
            .min_dimensions(384, 384).quiet_zone(true).build();
        let _ = std::fs::write(paths::runtime_file("oplus-connectd-qr.svg"), svg);
    }
    println!("\n=== O+ Connect Linux QR Payload ===\n{url}\n");
    match qr::render_terminal_qr(&url) {
        Ok(rendered) => println!("{rendered}\n"),
        Err(e) => error!("Failed to render QR: {e}"),
    }

    let device_store: SharedStore = Arc::new(RwLock::new(store::PairedDeviceStore::load()));
    {
        let count = device_store.read().await.devices.len();
        if count > 0 {
            info!("Loaded {count} persisted paired device(s) from {:?}", store::PairedDeviceStore::default_path());
        }
    }

    let (cmd_tx, _) = tokio::sync::broadcast::channel::<String>(32);
    {
        let cmd_tx_stdin = cmd_tx.clone();
        let peers = peers.clone();
        tokio::spawn(async move {
            use tokio::io::AsyncBufReadExt;
            let mut lines = tokio::io::BufReader::new(tokio::io::stdin()).lines();
            while let Ok(Some(line)) = lines.next_line().await {
                let _ = cmd_tx_stdin.send(peers.scoped(line.trim()));
            }
        });
    }

    {
        let cmd_tx_ctl = cmd_tx.clone();
        let peers = peers.clone();
        let ctl_path = args.ctl_sock.clone();
        tokio::spawn(async move {
            let _ = std::fs::remove_file(&ctl_path);
            match UnixListener::bind(&ctl_path) {
                Ok(listener) => {
                    info!("Control Unix socket listening on {ctl_path}");
                    loop {
                        if let Ok((stream, _)) = listener.accept().await {
                            let tx = cmd_tx_ctl.clone();
                            let peers = peers.clone();
                            tokio::spawn(async move {
                                use tokio::io::AsyncBufReadExt;
                                let mut lines = tokio::io::BufReader::new(stream).lines();
                                while let Ok(Some(line)) = lines.next_line().await {
                                    let trimmed = line.trim();
                                    if !trimmed.is_empty() {
                                        let _ = tx.send(peers.scoped(trimmed));
                                    }
                                }
                            });
                        }
                    }
                }
                Err(e) => warn!("Failed to bind control socket {ctl_path}: {e}"),
            }
        });
    }

    let (oshare_rx_tx, _) = tokio::sync::broadcast::channel::<String>(256);
    let _ = OSHARE_RX_TX.set(oshare_rx_tx.clone());
    {
        let cmd_tx_os = cmd_tx.clone();
        let oshare_rx_tx_srv = oshare_rx_tx.clone();
        let ui_clients = ui_clients.clone();
        let ui_policy = seamless_policy.clone();
        tokio::spawn(async move {
            let sock_path = paths::runtime_file("oplus-connectd-oshare.sock");
            let _ = std::fs::remove_file(&sock_path);
            match UnixListener::bind(&sock_path) {
                Ok(listener) => {
                    info!("OShare raw JSON bridge listening on {sock_path:?}");
                    loop {
                        if let Ok((stream, _)) = listener.accept().await {
                            let tx = cmd_tx_os.clone();
                            let rx = oshare_rx_tx_srv.subscribe();
                            tokio::spawn(serve_oshare_bridge(stream, tx, rx, ui_clients.clone(), ui_policy.clone()));
                        }
                    }
                }
                Err(e) => warn!("Failed to bind OShare bridge socket {sock_path:?}: {e}"),
            }
        });
    }

    let (databus_rx_tx, _) = tokio::sync::broadcast::channel::<String>(256);
    let _ = DATABUS_RX_TX.set(databus_rx_tx.clone());
    let _ = DATABUS_REPLAY_CACHE.set(std::sync::Mutex::new(Vec::new()));
    let discovery_reg: discovery::SharedDiscovery =
        Arc::new(RwLock::new(discovery::DiscoveryRegistry::new()));
    let connect_coord = discovery::ConnectCoordinator::new();
    {
        let databus_rx_srv = databus_rx_tx.clone();
        let disc_srv = discovery_reg.clone();
        tokio::spawn(async move {
            let sock_path = paths::runtime_file("oplus-connectd-databus.sock");
            let _ = std::fs::remove_file(&sock_path);
            match UnixListener::bind(&sock_path) {
                Ok(listener) => {
                    info!("DataBus JSON bridge listening on {sock_path:?}");
                    loop {
                        if let Ok((mut stream, _)) = listener.accept().await {
                            let mut rx = databus_rx_srv.subscribe();
                            let cached: Vec<String> = DATABUS_REPLAY_CACHE
                                .get()
                                .and_then(|m| m.lock().ok())
                                .map(|g| g.clone())
                                .unwrap_or_default();
                            let disc_snapshot = disc_srv.read().await.snapshot_found_events();
                            tokio::spawn(async move {
                                for json_line in cached.into_iter().chain(disc_snapshot.into_iter()) {
                                    let mut out = json_line.replace('\n', "");
                                    out.push('\n');
                                    if stream.write_all(out.as_bytes()).await.is_err() {
                                        return;
                                    }
                                }
                                while let Ok(json_line) = rx.recv().await {
                                    let mut out = json_line.replace('\n', "");
                                    out.push('\n');
                                    if stream.write_all(out.as_bytes()).await.is_err() {
                                        break;
                                    }
                                }
                            });
                        }
                    }
                }
                Err(e) => warn!("Failed to bind DataBus bridge socket {sock_path:?}: {e}"),
            }
        });
    }

    let is_connected = peers.any.clone();

    {
        let disc_eng = discovery_reg.clone();
        let tx_eng = databus_rx_tx.clone();
        let st_eng = device_store.clone();
        let conn_eng = is_connected.clone();
        let scp_p = args.scp_port;
        tokio::spawn(async move {
            discovery::run_discovery_engine(disc_eng, tx_eng, st_eng, scp_p, conn_eng).await;
        });
    }

    {
        let policy = seamless_policy.clone();
        let registry = discovery_reg.clone();
        let connected = peers.clone();
        let clients = ui_clients.clone();
        let tx = databus_rx_tx.clone();
        let qr_base_url = base_url.to_string();
        let name = args.name.clone();
        let store = device_store.clone();
        tokio::spawn(async move {
            run_senseless_state_loop(policy, registry, connected, clients, tx, qr_base_url, name, store).await;
        });
    }

    // Global control-socket handler for commands that must work even when disconnected (e.g. `connect <ip> [port]`)
    {
        let mut ctl_rx = cmd_tx.subscribe();
        let scp_p = args.scp_port;
        let pc_n = args.name.clone();
        let st_c = device_store.clone();
        let conn_c = peers.clone();
        let coord_c = connect_coord.clone();
        let disc_c = discovery_reg.clone();
        let policy_c = seamless_policy.clone();
        let qr_base_url = base_url.to_string();
        tokio::spawn(async move {
            loop {
                let cmdline = match ctl_rx.recv().await {
                    Ok(line) => line,
                    Err(tokio::sync::broadcast::error::RecvError::Lagged(_)) => continue,
                    Err(_) => break,
                };
                let trimmed = cmdline.trim();
                if trimmed == "account sync" {
                    if let Err(error) = account::sync() {
                        warn!("Unable to update local account state: {error}");
                    }
                    let identity = account::identity_scope();
                    policy_c.set_account(identity.as_deref(), account::auth_ready());
                    refresh_qr_account_digest(&qr_base_url);
                    continue;
                }
                if trimmed == "discovery pause" {
                    policy_c.set_discovery_enabled(false);
                    continue;
                }
                if trimmed == "discovery resume" {
                    policy_c.set_discovery_enabled(true);
                    continue;
                }
                if matches!(trimmed, "senseless" | "connect auto") {
                    if let Err(error) = policy_c.refresh_preferences() {
                        warn!("Unable to refresh automatic-connection setting: {error}");
                    }
                    // Background connection is reserved for the OOB transport.
                    // The periodic LanSdp task discovers fresh same-account peers.
                    continue;
                }
                if let Some(id) = trimmed.strip_prefix("forget ").and_then(discovery::normalize_protocol_device_id) {
                    let mut store = st_c.write().await;
                    if conn_c.contains(&id) || !store.devices.contains_key(&id) {
                        connection_status("forget_busy", &[]);
                        continue;
                    }
                    if policy_c.manual_disconnect(&id, true).is_err() || store.forget(&id).is_err() {
                        connection_status("forget_failed", &[]);
                        continue;
                    }
                    account::clear_peer_authenticated(&id);
                    drop(store);
                    disc_c.write().await.remove_device(&id);
                    connection_status("forgotten", &[]);
                    continue;
                }
                if trimmed == "connect" || trimmed.starts_with("connect ") {
                    let arg = trimmed.strip_prefix("connect").unwrap_or("").trim().to_string();
                    let pc_name = pc_n.clone();
                    let store = st_c.clone();
                    let peers = conn_c.clone();
                    let coord = coord_c.clone();
                    let policy = policy_c.clone();
                    let discovery = disc_c.clone();
                    tokio::spawn(async move {
                        let _pause = policy.pause();
                        connection_status("connecting", &[]);
                        let (mode, serial) = arg.split_once(' ').unwrap_or((&arg, ""));
                        let link = if matches!(mode, "usb" | "usb-manual") {
                            match peers.usb.connect(serial.trim(), scp_p).await {
                                Ok(link) => Some(link),
                                Err(error) => {
                                    let choices = match &error { usb::Error::Choose(devices) => devices.as_slice(), _ => &[] };
                                    connection_status(error.status(), choices);
                                    return;
                                }
                            }
                        } else { None };
                        let (dev, target_ip, target_port) = if let Some(link) = link.as_ref() {
                            // The attached phone's identity is unknown until authenticated
                            // SYNC_SECURE. Do not send it any other pairing's secret.
                            (store::PairedDevice::default(),link.ip.clone(),link.port)
                        } else {
                            let Some(target) = manual_target(&arg, scp_p, &store, &discovery).await else {
                                connection_status("no_target", &[]);
                                return;
                            };
                            target
                        };
                        let Some(_lease) = coord.try_acquire(peers.contains(&dev.device_id), &target_ip, &dev.device_id).await else {
                            connection_status("busy", &[]);
                            return;
                        };
                        let Ok(mut lease) = policy.try_manual(&dev.device_id, &target_ip, seamless::Direction::Outbound) else {
                            connection_status("busy", &[]);
                            return;
                        };
                        let authentication = OutboundAuthentication::for_target(link.clone(), &target_ip);
                        let attempt = async {
                            let id = connect_to_phone_scp(&target_ip,target_port,&pc_name,&dev,store,authentication,&peers).await?;
                            wait_for_oaf_connection(&peers,&id,std::time::Duration::from_secs(15)).await?;
                            policy.note_success(&id, true)?;
                            anyhow::Ok(())
                        };
                        tokio::select! {
                            _ = lease.cancelled() => connection_status("cancelled", &[]),
                            result = tokio::time::timeout(std::time::Duration::from_secs(65), attempt) => match result {
                                Ok(Ok(())) => connection_status("connected", &[]),
                                Ok(Err(error)) => {
                                    warn!("Manual connection failed: {error}");
                                    connection_status(if link.is_some() {"usb_failed"} else {"failed"}, &[]);
                                }
                                Err(_) => connection_status("timeout", &[]),
                            },
                        }
                    });
                }
            }
        });
    }

    for dt_port in [46888u16, 47888, 48888, usb::REVERSE_PORT] {
        let store_clone = device_store.clone();
        let pc_name_dt = args.name.clone();
        let cmd_tx_dt = cmd_tx.clone();
        let conn_dt = peers.clone();
        let policy_dt = seamless_policy.clone();
        tokio::spawn(async move {
            if let Err(e) = run_datatrans_server(dt_port, store_clone, pc_name_dt, cmd_tx_dt, conn_dt, policy_dt).await {
                error!("OAF DataTrans server on :{dt_port} failed: {e}");
            }
        });
    }

    let hb_port = args.heartbeat_port;
    tokio::spawn(async move {
        if let Err(e) = run_heartbeat_server(hb_port).await {
            error!("Heartbeat server failed: {e}");
        }
    });

    let probe_port = args.probe_port;
    let pc_name_probe = args.name.clone();
    let store_probe = device_store.clone();
    let disc_probe = discovery_reg.clone();
    let tx_probe = databus_rx_tx.clone();
    let probe_ip = local_ip.clone();
    let probe_scp_port = args.scp_port;
    let probe_policy = seamless_policy.clone();
    tokio::spawn(async move {
        match TcpListener::bind(("0.0.0.0", probe_port)).await {
            Ok(listener) => {
                info!("TCP Probe listener bound on 0.0.0.0:{probe_port}");
                loop {
                    if let Ok((stream, peer)) = listener.accept().await {
                        info!("TCP Probe accepted from {peer}");
                        tokio::spawn(handle_tcp_probe(
                            stream,
                            peer,
                            pc_name_probe.clone(),
                            store_probe.clone(),
                            disc_probe.clone(),
                            tx_probe.clone(),
                            probe_ip.clone(),
                            probe_scp_port,
                            probe_policy.clone(),
                        ));
                    }
                }
            }
            Err(e) => error!("Probe listener failed: {e}"),
        }
    });

    let udp_port = args.probe_port;
    let pc_name_udp = args.name.clone();
    let store_udp = device_store.clone();
    let disc_udp = discovery_reg.clone();
    let tx_udp = databus_rx_tx.clone();
    let udp_ip = local_ip.clone();
    let udp_scp_port = args.scp_port;
    let udp_policy = seamless_policy.clone();
    tokio::spawn(async move {
        if let Err(e) = run_udp_lansdp_and_senseless(
            udp_port,
            pc_name_udp,
            store_udp,
            disc_udp,
            tx_udp,
            udp_ip,
            udp_scp_port,
            udp_policy,
        )
        .await
        {
            warn!("LanSdp UDP listener/beacon error: {e}");
        }
    });

    let store_ble = device_store.clone();
    let conn_ble = is_connected.clone();
    let policy_ble = seamless_policy.clone();
    tokio::spawn(async move {
        ble_adv::run_ble_wakeup_advertiser(store_ble, conn_ble, policy_ble).await;
    });

    let listener = TcpListener::bind(("0.0.0.0", args.scp_port)).await?;
    info!("SCP LAN TCP listener bound on 0.0.0.0:{}", args.scp_port);
    info!("Scan the QR code above with ColorOS 17 O+ Connect (or Camera / Quick Connect)...");

    // QProcess.terminate() and systemd both send SIGTERM. Give adb cleanup a
    // bounded opportunity to finish before the GUI's 2.5 s shutdown deadline.
    let mut terminate = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())?;
    let mut interrupt = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::interrupt())?;
    loop {
        let (stream, peer) = tokio::select! {
            result = listener.accept() => result?,
            _ = terminate.recv() => break,
            _ = interrupt.recv() => break,
        };
        let mut lease = match seamless_policy.try_manual("", &peer.ip().to_string(), seamless::Direction::Inbound) {
            Ok(lease) => lease,
            Err(reason) => {
                info!("Inbound SCP connection deferred: {reason:?}");
                continue;
            }
        };
        let pc_name = args.name.clone();
        let store = device_store.clone();
        let policy = seamless_policy.clone();
        let inbound_peers = peers.clone();
        tokio::spawn(async move {
            tokio::select! {
                _ = lease.cancelled() => info!("Inbound SCP cancelled after account/session change"),
                _ = handle_scp_client(stream, pc_name, store, policy, inbound_peers) => {},
            }
        });
    }
    if tokio::time::timeout(std::time::Duration::from_secs(2), peers.usb.shutdown()).await.is_err() {
        warn!("Timed out releasing USB port mappings on shutdown");
    }
    Ok(())
}
