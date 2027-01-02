//! Outbound SCP transport shared by manual pairing and same-account OOB dialing.
use std::sync::Arc;
use prost::Message;
use tokio::{io::{AsyncReadExt, AsyncWriteExt}, net::TcpStream};
use tracing::info;
use crate::{account, oob_client, paths, scp, store, trustring, ukey2, SharedStore};

pub(crate) enum OutboundAuthentication {
    Manual,
    Usb(Arc<crate::usb::Link>),
    SameAccount {
        credentials: Arc<trustring::Provisioned>,
        session: serde_json::Value,
    },
}

impl OutboundAuthentication {
    pub(crate) fn for_target(usb: Option<Arc<crate::usb::Link>>, ip: &str) -> Self {
        // ADB authorization permits the transport only. Both USB routes need
        // an explicit phone confirmation, even with a registered LAN account.
        if let Some(link) = usb {
            return Self::Usb(link);
        }
        if ip == "127.0.0.1" {
            return Self::Manual;
        }
        Self::same_account().unwrap_or(Self::Manual)
    }

    fn same_account() -> Option<Self> {
        let session = account::read_session()?;
        let now = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).ok()?.as_secs_f64();
        let credentials = trustring::credentials_for_session(&session, now).filter(|identity| identity.registered)?;
        Some(Self::SameAccount { credentials, session })
    }

    fn return_port(&self) -> Vec<u8> {
        let port = match self {
            Self::Usb(link) if link.loopback() => i32::from(crate::usb::REVERSE_PORT),
            Self::SameAccount { .. } => 46888,
            _ => return vec![],
        };
        scp::ScpCustomPort { port }.encode_to_vec()
    }
}

fn identity_matches(expected: &str, received: &str, automatic: bool) -> bool {
    // Only manual pairing may learn a phone's ID from SYNC_SECURE.
    if expected.is_empty() {
        return !automatic && crate::discovery::normalize_protocol_device_id(received).is_some();
    }
    expected.eq_ignore_ascii_case(received)
}
pub(crate) enum Cipher {
    Ukey2(ukey2::Ukey2SessionKeys),
    Oob(oob_client::Negotiated),
}
impl Cipher {
    pub(crate) fn encrypt_scp(&self, plaintext: &[u8], server: bool) -> anyhow::Result<Vec<u8>> {
        match self { Self::Ukey2(keys) => keys.encrypt_scp(plaintext, server), Self::Oob(keys) => Ok(keys.cipher.encrypt_scp(plaintext)?) }
    }
    pub(crate) fn decrypt_scp(&self, ciphertext: &[u8]) -> anyhow::Result<(Vec<u8>, &'static str)> {
        match self { Self::Ukey2(keys) => keys.decrypt_scp(ciphertext), Self::Oob(keys) => Ok((keys.cipher.decrypt_scp(ciphertext)?, "oobkey")) }
    }
}

/// Read a single SCP frame from a TCP stream (with a configurable timeout).
pub(crate) async fn read_one_scp_frame_timeout(
    stream: &mut TcpStream,
    rx_buf: &mut Vec<u8>,
    timeout_secs: u64,
) -> anyhow::Result<scp::ScpFrame> {
    let mut tmp = [0u8; 4096];
    loop {
        if let Some((frame, consumed)) = scp::ScpFrame::parse(rx_buf) {
            rx_buf.drain(..consumed);
            return Ok(frame);
        }
        let n = tokio::time::timeout(
            std::time::Duration::from_secs(timeout_secs),
            stream.read(&mut tmp),
        )
        .await
        .map_err(|_| anyhow::anyhow!("SCP client read timeout"))??;
        if n == 0 {
            anyhow::bail!("SCP peer closed connection");
        }
        rx_buf.extend_from_slice(&tmp[..n]);
    }
}

pub(crate) async fn read_one_scp_frame(stream: &mut TcpStream, rx_buf: &mut Vec<u8>) -> anyhow::Result<scp::ScpFrame> {
    read_one_scp_frame_timeout(stream, rx_buf, 10).await
}

/// Outbound PC -> Phone SCP auto-reconnect (`<phone_ip>:10152`) matching `O+Connect Service`'s
/// `open_senseless_connection` + `"reconnect interact hello"`.
pub(crate) async fn connect_to_phone_scp(
    phone_ip: &str,
    scp_port: u16,
    pc_name: &str,
    dev: &store::PairedDevice,
    device_store: SharedStore,
    authentication: OutboundAuthentication,
    peers: &crate::peers::Peers,
) -> anyhow::Result<String> {
    let automatic = matches!(&authentication, OutboundAuthentication::SameAccount { .. });
    if let OutboundAuthentication::Usb(link) = &authentication {
        anyhow::ensure!(link.ip == phone_ip && link.port == scp_port, "USB route changed");
        anyhow::ensure!(dev.ksc_hex.is_empty() && dev.ksc_alias_hex.is_empty(), "USB requires a fresh pairing");
    }
    if let OutboundAuthentication::SameAccount { credentials, session } = &authentication {
        oob_client::Material::from_provisioned(credentials)?;
        if account::read_session().as_ref() != Some(session) { anyhow::bail!("Account changed before silent SCP connection"); }
    }
    let addr = format!("{phone_ip}:{scp_port}");
    let mut stream = tokio::time::timeout(
        std::time::Duration::from_secs(3),
        TcpStream::connect(&addr),
    )
    .await
    .map_err(|_| anyhow::anyhow!("TCP connect timeout to {addr}"))??;
    info!(authentication=if automatic {"same_account_oob"} else {"manual_ukey2"}, "SCP: TCP connected to phone {addr}");

    // AgentClient::get_agent_address("com.heytap.accessory", "active_connection")
    // = last 4 bytes of SHA-256 = 0x7b08ad12 (required by phone's SCP server to route to active_connection).
    let session_id: u32 = 0x7b08_ad12;
    let seq_id: i32 = rand::random();
    let mut rx_buf = Vec::with_capacity(4096);

    // 1. Client HELLO (b0=0x40, b1=0x30 [isServer=0], flags=0x0002)
    let hello = scp::ScpHelloData {
        seq_id,
        channel_name: "active_connection".to_string(),
        package_name: "com.heytap.accessory".to_string(),
        field4: String::new(),
        field5: r#"{"ptcVersion":"171010015","opMultiConnectSupported":true}"#.to_string(),
    };
    let hello_wrap = scp::ScpWrapData {
        msg_type: scp::msg_type::HELLO,
        data: hello.encode_to_vec(),
    };
    let hello_frame = scp::ScpFrame {
        b0: 0x40,
        b1: 0x30,
        flags_or_type: 0x0002,
        reserved: 0,
        session_id,
        payload: hello_wrap.encode_to_vec(),
    };
    stream.write_all(&hello_frame.encode()).await?;
    let f_hello = read_one_scp_frame(&mut stream, &mut rx_buf).await?;
    let w_hello = scp::ScpWrapData::decode(f_hello.payload.as_slice())?;
    info!("SCP: <- Server HELLO msg_type={}", w_hello.msg_type);
    if w_hello.msg_type != scp::msg_type::HELLO {
        anyhow::bail!("Expected Server HELLO (0), got {}", w_hello.msg_type);
    }

    // 2. Client SYNC selects OOB for same-account dialing or UKEY2 for manual pairing.
    // When dialing over USB ADB loopback (`127.0.0.1`), pass `custom_data = ScpCustomPort { port: 46890 }`
    // (a port outside ColorOS's `le/a.c` `[46888, 47888, 48888]` pool, which otherwise resets back to 46888)
    // so the phone's OAF DataTrans dials `127.0.0.1:46890` (`adb reverse`'d straight to our PC).
    let sync = scp::ScpSyncData {
        device_name: pc_name.to_string(),
        key_type: if automatic { scp::key_type::OOBKEY } else { scp::key_type::UKEY2 },
        custom_data: authentication.return_port(),
        device_type: if automatic { 6 } else { 11 },
        active_trigger_mode: if automatic { 0 } else { 1 },
        model_id: "93CA67".to_string(),
        link_type: 1,
        open_connection_mode: if automatic { 0 } else { std::env::var("OPLUS_OPEN_CONN_MODE")
            .ok()
            .and_then(|v| v.parse().ok())
            .unwrap_or(0) },
    };
    let sync_wrap = scp::ScpWrapData {
        msg_type: scp::msg_type::SYNC,
        data: sync.encode_to_vec(),
    };
    let sync_frame = scp::ScpFrame {
        b0: 0x40,
        b1: 0x30,
        flags_or_type: 0,
        reserved: 0,
        session_id,
        payload: sync_wrap.encode_to_vec(),
    };
    stream.write_all(&sync_frame.encode()).await?;
    let f_sync = read_one_scp_frame(&mut stream, &mut rx_buf).await?;
    let w_sync = scp::ScpWrapData::decode(f_sync.payload.as_slice())?;
    info!("SCP: <- Server SYNC msg_type={}", w_sync.msg_type);
    if w_sync.msg_type != scp::msg_type::SYNC {
        anyhow::bail!("Expected Server SYNC (1), got {}", w_sync.msg_type);
    }

    let keys = if let OutboundAuthentication::SameAccount { credentials, session } = &authentication {
        let selected = scp::ScpSyncData::decode(w_sync.data.as_slice())?;
        if !matches!(selected.key_type, scp::key_type::OOBKEY | scp::key_type::BOTH) {
            anyhow::bail!("Phone does not support silent OOB authentication");
        }
        let account = session["user"]["ssoId"].as_str().ok_or_else(|| anyhow::anyhow!("Missing account identity"))?;
        let scope = account::identity_scope().ok_or_else(|| anyhow::anyhow!("Account scope unavailable"))?;
        let timestamp = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_millis().try_into()?;
        let mut client = oob_client::Client::new(oob_client::Material::from_provisioned(credentials)?, account, "CN", timestamp)?;
        let mut outgoing = client.begin()?;
        let mut completed = None;
        for _ in 0..4 {
            info!(message_type=outgoing.msg_type, body_bytes=outgoing.data.len(),
                shape=%crate::oobkey::diagnostic_shape(&outgoing), "SCP OOB sending");
            let frame = scp::ScpFrame { b0:0x40, b1:0x30, flags_or_type:0, reserved:0,
                session_id, payload:outgoing.encode_to_vec() };
            stream.write_all(&frame.encode()).await?;
            let reply = read_one_scp_frame(&mut stream, &mut rx_buf).await?;
            if reply.session_id != session_id || reply.b0 != 0x40 || reply.b1 & 0x0b != 0 {
                anyhow::bail!("Invalid silent SCP handshake frame");
            }
            let message = scp::ScpWrapData::decode(reply.payload.as_slice())?;
            info!(message_type=message.msg_type, body_bytes=message.data.len(),
                shape=%crate::oobkey::diagnostic_shape(&message), "SCP OOB received");
            if message.msg_type == scp::msg_type::DISCONNECT {
                let reason = scp::ScpDisconnectData::decode(message.data.as_slice())?;
                let words = reason.disconnect_reason.to_ascii_lowercase();
                let classes: Vec<_> = ["parse", "public", "signature", "verify", "keychange", "key change", "invalid", "account", "decrypt", "oob", "json", "format", "key", "sign", "failed", "error"]
                    .into_iter().filter(|word| words.contains(word)).collect();
                anyhow::bail!("Phone rejected OOB handshake: code={}, reason_bytes={}, categories={:?}",
                    reason.disconnect_code, reason.disconnect_reason.len(), classes);
            }
            if account::read_session().as_ref() != Some(session) { anyhow::bail!("Account changed during silent SCP handshake"); }
            if message.msg_type == scp::msg_type::OOBKEY_FINISHED {
                completed = Some(client.finish(&message, &scope)?);
                break;
            }
            outgoing = match client.handle(&message, &scope) {
                Ok(message) => message,
                Err(crate::oobkey::Error::UnknownPeerKey) => { trustring::request_refresh(); anyhow::bail!("TrustRing refresh required for silent peer"); },
                Err(error) => return Err(error.into()),
            };
        }
        Cipher::Oob(completed.ok_or_else(|| anyhow::anyhow!("Silent OOB handshake did not finish"))?)
    } else {
    // 3. UKEY2 ClientInit
    let (ukey_cli, raw_client_init) = ukey2::Ukey2Client::start()?;
    let uinit_wrap = scp::ScpWrapData {
        msg_type: scp::msg_type::UKEY2_INIT,
        data: raw_client_init,
    };
    let uinit_frame = scp::ScpFrame {
        b0: 0x40,
        b1: 0x30,
        flags_or_type: 0,
        reserved: 0,
        session_id,
        payload: uinit_wrap.encode_to_vec(),
    };
    stream.write_all(&uinit_frame.encode()).await?;
    let f_sinit = read_one_scp_frame(&mut stream, &mut rx_buf).await?;
    let w_sinit = scp::ScpWrapData::decode(f_sinit.payload.as_slice())?;
    if w_sinit.msg_type != scp::msg_type::UKEY2_INIT {
        anyhow::bail!("Expected Server UKEY2_INIT (3), got {}", w_sinit.msg_type);
    }

    // 4. UKEY2 ClientFinished
    let (raw_client_finished, keys) = ukey_cli.handle_server_init(&w_sinit.data)?;
    let ufin_wrap = scp::ScpWrapData {
        msg_type: scp::msg_type::UKEY2_FINISHED,
        data: raw_client_finished,
    };
    let ufin_frame = scp::ScpFrame {
        b0: 0x40,
        b1: 0x30,
        flags_or_type: 0,
        reserved: 0,
        session_id,
        payload: ufin_wrap.encode_to_vec(),
    };
    stream.write_all(&ufin_frame.encode()).await?;
    let f_sfin = read_one_scp_frame(&mut stream, &mut rx_buf).await?;
    let w_sfin = scp::ScpWrapData::decode(f_sfin.payload.as_slice())?;
    anyhow::ensure!(w_sfin.msg_type == scp::msg_type::UKEY2_FINISHED, "Expected Server UKEY2_FINISHED");
    Cipher::Ukey2(keys)
    };

    // 5. Encrypted Client SYNC_SECURE (reusing our saved KSC + alias, or generating fresh if empty)
    let ksc_bytes = hex::decode(&dev.ksc_hex).ok().filter(|bytes| bytes.len() == 16).unwrap_or_else(|| {
        let mut b = vec![0u8; 16];
        rand::RngCore::fill_bytes(&mut rand::rngs::OsRng, &mut b);
        b
    });
    let ksc_alias_bytes = hex::decode(&dev.ksc_alias_hex).ok().filter(|bytes| bytes.len() == 6).unwrap_or_else(|| {
        let mut b = vec![0u8; 6];
        rand::RngCore::fill_bytes(&mut rand::rngs::OsRng, &mut b);
        b
    });
    let sec_req = scp::ScpSyncSecure {
        device_id: paths::device_id().to_string(),
        ksc: ksc_bytes.clone(),
        ksc_alias: ksc_alias_bytes.clone(),
    };
    let sec_wrap = scp::ScpWrapData {
        msg_type: scp::msg_type::SYNC_SECURE,
        data: sec_req.encode_to_vec(),
    };
    let sec_ct = keys.encrypt_scp(&sec_wrap.encode_to_vec(), false)?;
    let sec_frame = scp::ScpFrame {
        b0: 0x40,
        b1: if automatic {0x30} else {0x38}, // OOB encrypts implicitly, as in the official Windows trace.
        flags_or_type: 0,
        reserved: 0,
        session_id,
        payload: sec_ct,
    };
    stream.write_all(&sec_frame.encode()).await?;
    let f_sec = read_one_scp_frame(&mut stream, &mut rx_buf).await?;
    if (f_sec.b1 & 0x08) == 0 {
        if let Ok(w) = scp::ScpWrapData::decode(f_sec.payload.as_slice()) {
            if w.msg_type == scp::msg_type::DISCONNECT {
                let d = scp::ScpDisconnectData::decode(w.data.as_slice()).ok();
                anyhow::bail!("Phone disconnected during SYNC_SECURE: {d:?}");
            }
        }
        anyhow::bail!("Expected encrypted Server SYNC_SECURE, got b1=0x{:02x}", f_sec.b1);
    }
    let (pt_sec, _) = keys.decrypt_scp(&f_sec.payload)?;
    let w_sec = scp::ScpWrapData::decode(pt_sec.as_slice())?;
    anyhow::ensure!(w_sec.msg_type == scp::msg_type::SYNC_SECURE, "Invalid secure-sync message");
    let phone_sec = scp::ScpSyncSecure::decode(w_sec.data.as_slice())?;
    let id = crate::discovery::normalize_protocol_device_id(&phone_sec.device_id)
        .ok_or_else(|| anyhow::anyhow!("Invalid peer identity"))?;
    anyhow::ensure!(identity_matches(&dev.device_id, &id, automatic)
        && phone_sec.ksc.len() == 16 && phone_sec.ksc_alias.len() == 6, "Secure-sync identity or key binding failed");
    anyhow::ensure!(!peers.contains(&id), "Device is already online");
    let mut updated = dev.clone();
    updated.device_id = id.clone();
    updated.last_ip = phone_ip.to_owned();
    updated.ksc_hex = hex::encode(&phone_sec.ksc);
    updated.ksc_alias_hex = hex::encode(&phone_sec.ksc_alias);
    if let Ok(sync) = scp::ScpSyncData::decode(w_sync.data.as_slice()) {
        if !sync.device_name.is_empty() { updated.device_name = sync.device_name; }
        if !sync.model_id.is_empty() { updated.model_id = sync.model_id; }
        if matches!(sync.device_type, 8 | 10) { updated.device_type = sync.device_type as u8; }
    }

    // 6. OOB also sends "interact hello"; its selected key type suppresses the dialog.
    let interact_ct = keys.encrypt_scp(b"interact hello", false)?;
    let interact_frame = scp::ScpFrame {
        b0: 0x40,
        b1: if automatic {0x31} else {0x39},
        flags_or_type: 0,
        reserved: 0,
        session_id,
        payload: interact_ct,
    };
    stream.write_all(&interact_frame.encode()).await?;
    info!("SCP: -> TX 'interact hello'");
    if matches!(&authentication, OutboundAuthentication::Usb(_)) {
        crate::connection_status("usb_confirm", &[]);
    } else if matches!(&authentication, OutboundAuthentication::Manual) {
        crate::connection_status("lan_confirm", &[]);
    }

    let f_act = read_one_scp_frame_timeout(&mut stream, &mut rx_buf, 25).await?;
    if (f_act.b1 & 0x08) != 0 {
        let (pt_act, _) = keys.decrypt_scp(&f_act.payload)?;
        let txt = String::from_utf8_lossy(&pt_act);
        info!("SCP: <- Server INTERACT reply: {:?}", txt);
        if txt.trim() == "accept" {
            let mut store = device_store.write().await;
            anyhow::ensure!(!peers.contains(&id), "Device is already connected");
            if let OutboundAuthentication::Usb(link) = &authentication {
                link.bind(&id)?;
            }
            if let OutboundAuthentication::SameAccount { session, .. } = &authentication {
                anyhow::ensure!(account::read_session().as_ref() == Some(session), "Account changed during secure-sync");
                if let Cipher::Oob(negotiated) = &keys { negotiated.commit_cache()?; }
                account::record_peer_authenticated(session, &id);
            } else { account::clear_peer_authenticated(&id); }
            store.stage(updated);
            drop(store);
            info!("SCP request accepted by phone; waiting for authenticated OAF connection");
            // Keep SCP socket briefly open while phone dials our OAF DataTrans :46888
            tokio::time::sleep(std::time::Duration::from_secs(3)).await;
            return Ok(id);
        } else {
            if automatic { anyhow::bail!("Phone rejected silent connection interaction"); }
            anyhow::bail!("Phone rejected manual connection");
        }
    } else if let Ok(w) = scp::ScpWrapData::decode(f_act.payload.as_slice()) {
        if w.msg_type == scp::msg_type::DISCONNECT {
            let d = scp::ScpDisconnectData::decode(w.data.as_slice()).ok();
            anyhow::bail!("Phone disconnected after interact: {d:?}");
        }
    }
    anyhow::bail!("Connection interaction was not authenticated")
}

#[cfg(test)]
mod usb_tests {
    use super::*;

    #[tokio::test]
    async fn usb_pairing_uses_manual_confirmation_and_its_own_callback() {
        let link = crate::usb::Slot::default().mock_loopback(10152).await;
        let auth = OutboundAuthentication::for_target(Some(link.clone()), &link.ip);
        assert!(matches!(&auth, OutboundAuthentication::Usb(usb) if Arc::ptr_eq(usb, &link)));
        assert_eq!(scp::ScpCustomPort::decode(&*auth.return_port()).unwrap().port, 46890);
        assert!(OutboundAuthentication::Manual.return_port().is_empty());
    }

    #[test]
    fn same_account_always_requires_a_known_phone_id() {
        let phone = "02112233AABB";
        assert!(!identity_matches("", phone, true));
        assert!(identity_matches("", phone, false));
        assert!(!identity_matches("", "invalid", false));
        assert!(!identity_matches("02112233AAFF", phone, false));
        assert!(identity_matches("02112233aabb", phone, true));
    }
}

