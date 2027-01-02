//! Active LAN (mDNS/DNS-SD + LanSdp + SCP probe) and BlueZ BLE Central discovery
//! with TTL staleness eviction (`agent_found` / `agent_lost`) and SCP connection
//! collision tie-breaking.

use serde::{Deserialize, Serialize};
use std::collections::{HashMap, HashSet};
use std::net::Ipv4Addr;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tokio::net::TcpStream;
use tokio::sync::{broadcast, RwLock};
use tracing::{debug, info, warn};
use zbus::zvariant::{OwnedObjectPath, OwnedValue, Value};

pub const OPPO_MANUFACTURER_ID: u16 = 0x079A;
pub const OPPO_FD70_UUID: &str = "0000fd70-0000-1000-8000-00805f9b34fb";
pub const OPPO_FCC0_UUID: &str = "0000fcc0-0000-1000-8000-00805f9b34fb";
pub const DEFAULT_SCP_PORT: u16 = 10152;
pub const AGENT_TTL: Duration = Duration::from_secs(18);

pub fn normalize_protocol_device_id(value: &str) -> Option<String> {
    let value = value.trim();
    (value.len() == 12 && value.bytes().all(|byte| byte.is_ascii_hexdigit()))
        .then(|| value.to_ascii_uppercase())
}

pub fn normalize_account_digest(value: &str) -> Option<String> {
    let value = value.trim();
    (value.len() == 6 && value.bytes().all(|byte| byte.is_ascii_hexdigit()))
        .then(|| value.to_ascii_uppercase())
}

fn peer_ipv4(value: &str) -> Option<Ipv4Addr> {
    value.parse::<Ipv4Addr>().ok().filter(|address| {
        !address.is_unspecified()
            && !address.is_loopback()
            && !address.is_multicast()
            && !address.is_broadcast()
    })
}

/// Only a candidate filter. The three-byte AD cannot authenticate an account.
fn digest_matches(local: Option<&str>, peer: &str) -> bool {
    local.and_then(normalize_account_digest).is_some_and(|local| {
        normalize_account_digest(peer).is_some_and(|peer| peer == local)
    })
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LanSdpPacket {
    pub method: String,
    pub pdid: String,
    pub dn: Option<String>,
    pub ad: Option<String>,
    pub dsp: Option<u16>,
    pub csp: Option<u16>,
    pub dt: Option<u8>,
    pub nsdata: Option<String>,
    pub virtual_ip: Option<String>,
}

/// Parse a complete LanSdp discovery datagram before recording a peer identity.
/// Unknown namespaces and conflicting/duplicate headers cannot become candidates.
pub fn parse_lan_sdp_packet(text: &str) -> Option<LanSdpPacket> {
    if text.len() > 4096 || !text.ends_with("\r\n\r\n") || text.contains('\0') {
        return None;
    }
    let mut lines = text[..text.len() - 4].split("\r\n");
    let method = lines.next()?.strip_suffix(" * HTTP/1.1")?;
    if !matches!(method, "SENSELESS" | "SENSELESS-ACK" | "ANNOUNCE" | "GOODBYE" | "QUERY" | "PING" | "PONG") {
        return None;
    }
    let mut headers = HashMap::new();
    for line in lines {
        let (key, value) = line.split_once(':')?;
        if key.is_empty() || key.len() > 32
            || !key.bytes().all(|byte| byte.is_ascii_uppercase() || byte.is_ascii_digit() || matches!(byte, b'_' | b'-'))
            || value.chars().any(|character| character.is_control())
            || headers.insert(key, value.trim()).is_some()
            || headers.len() > 32
        {
            return None;
        }
    }
    if headers.get("MAN") != Some(&"\"sdp/1\"") || headers.get("NS") != Some(&"scp.device") {
        return None;
    }
    let pdid = normalize_protocol_device_id(headers.get("PDID")?)?;
    let ad = match headers.get("AD") {
        Some(value) if !value.is_empty() => Some(normalize_account_digest(value)?),
        _ => None,
    };
    let parse_port = |key| -> Option<Option<u16>> {
        headers.get(key).map(|value| value.parse::<u16>().ok().filter(|port| *port != 0))
            .map_or(Some(None), |port| port.map(Some))
    };
    let dsp = parse_port("DSP")?;
    let csp = parse_port("CSP")?;
    if matches!(method, "SENSELESS" | "SENSELESS-ACK") && (ad.is_none() || csp.is_none()) {
        return None;
    }
    let dt = match headers.get("DT") {
        Some(value) => Some(value.parse::<u8>().ok().filter(|kind| *kind != 0)?),
        None => None,
    };
    let dn = headers.get("DN").filter(|value| !value.is_empty()).map(|value| value.to_string());
    if dn.as_ref().is_some_and(|name| name.len() > 256) {
        return None;
    }
    Some(LanSdpPacket {
        method: method.to_string(), pdid, dn, ad, dsp, csp, dt,
        nsdata: headers.get("NSDATA").map(|value| value.to_string()),
        virtual_ip: headers.get("VIRTUAL_IP").map(|value| value.to_string()),
    })
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct DiscoveredAgent {
    pub device_id: String,
    pub device_name: String,
    pub model_id: String,
    pub ip: String,
    pub port: u16,
    pub ble_mac: String,
    pub account_digest: String,
    pub device_type: u8,
    pub source: String,
    pub paired: bool,
    pub rssi: i16,
}

#[derive(Debug, Clone)]
struct TrackedAgent {
    agent: DiscoveredAgent,
    last_seen: Instant,
    last_digest_seen: Option<Instant>,
    last_lan_seen: Option<Instant>,
    last_event: String,
}

#[derive(Debug, Default)]
pub struct DiscoveryRegistry {
    agents: HashMap<String, TrackedAgent>,
}

pub type SharedDiscovery = Arc<RwLock<DiscoveryRegistry>>;

impl TrackedAgent {
    fn current(&self, now: Instant) -> DiscoveredAgent {
        let mut agent = self.agent.clone();
        if !self.last_digest_seen.is_some_and(|seen| now.saturating_duration_since(seen) < AGENT_TTL) {
            agent.account_digest.clear();
        }
        if !self.last_lan_seen.is_some_and(|seen| now.saturating_duration_since(seen) < AGENT_TTL) {
            agent.ip.clear();
        }
        agent
    }
}

impl DiscoveryRegistry {
    pub fn new() -> Self {
        Self::default()
    }

    /// Upsert a discovered agent, merging LAN and BLE attributes for the same `device_id`.
    /// Returns an `agent_found` NDJSON line only when the visible state changes.
    pub fn upsert(&mut self, mut incoming: DiscoveredAgent, now: Instant) -> Option<String> {
        incoming.device_id = normalize_protocol_device_id(&incoming.device_id)?;
        if incoming.device_id == crate::paths::device_id() {
            return None;
        }
        incoming.ip = incoming.ip.trim().to_string();
        if !incoming.ip.is_empty() && peer_ipv4(&incoming.ip).is_none() {
            return None;
        }
        if !incoming.account_digest.is_empty() {
            incoming.account_digest = normalize_account_digest(&incoming.account_digest)?;
        }
        if incoming.device_name.len() > 256 || incoming.model_id.len() > 128
            || incoming.source.len() > 32
            || [&incoming.device_name, &incoming.model_id, &incoming.source].iter()
                .any(|value| value.chars().any(|character| character.is_control()))
        {
            return None;
        }
        if incoming.device_type == 0 {
            incoming.device_type = 1;
        }

        let key = incoming.device_id.clone();
        if self.agents.get(&key).is_some_and(|entry| now.saturating_duration_since(entry.last_seen) >= AGENT_TTL) {
            self.agents.remove(&key);
        }
        // TCP reachability and cached BlueZ properties do not observe a peer's account.
        let observes_identity = matches!(incoming.source.as_str(), "lansdp" | "mdns");
        let observes_lan = !incoming.ip.is_empty();
        if let Some(existing) = self.agents.get_mut(&key) {
            if now < existing.last_seen {
                return None;
            }
            // A successful TCP connection to a historical address does not
            // identify its current owner. Never combine it with another
            // endpoint's live LanSdp identity or advertised service port.
            if incoming.source == "paired_probe"
                && existing.last_lan_seen.is_some_and(|seen| now.duration_since(seen) < AGENT_TTL)
                && (incoming.ip != existing.agent.ip || incoming.port != existing.agent.port)
            {
                return None;
            }
            let mut merged = existing.agent.clone();
            if incoming.device_type != 1 && (observes_identity || merged.device_type == 1) {
                merged.device_type = incoming.device_type;
            }
            if !incoming.device_name.is_empty() {
                merged.device_name = incoming.device_name;
            }
            if !incoming.model_id.is_empty() {
                merged.model_id = incoming.model_id;
            }
            if !incoming.ip.is_empty() {
                merged.ip = incoming.ip;
            }
            if incoming.port != 0 && (observes_lan || merged.ip.is_empty()) {
                merged.port = incoming.port;
            }
            if !incoming.ble_mac.is_empty() {
                merged.ble_mac = incoming.ble_mac;
            }
            if observes_identity {
                merged.account_digest = incoming.account_digest;
                existing.last_digest_seen = (!merged.account_digest.is_empty()).then_some(now);
            }
            merged.paired = incoming.paired;
            if incoming.rssi != 0 {
                merged.rssi = incoming.rssi;
            }
            if !incoming.source.is_empty() {
                // Prefer LAN source when IP is known
                if !incoming.source.starts_with("ble") || merged.ip.is_empty() {
                    merged.source = incoming.source;
                }
            }

            existing.agent = merged;
            existing.last_seen = now;
            if observes_lan {
                existing.last_lan_seen = Some(now);
            }
            let json = format_agent_found(&existing.current(now));
            if json != existing.last_event {
                existing.last_event = json.clone();
                return Some(json);
            }
            return None;
        }

        if incoming.port == 0 {
            incoming.port = DEFAULT_SCP_PORT;
        }
        let last_digest_seen = (observes_identity && !incoming.account_digest.is_empty()).then_some(now);
        if !observes_identity {
            incoming.account_digest.clear();
        }
        let json = format_agent_found(&incoming);
        self.agents.insert(
            key,
            TrackedAgent {
                agent: incoming,
                last_seen: now,
                last_digest_seen,
                last_lan_seen: observes_lan.then_some(now),
                last_event: json.clone(),
            },
        );
        Some(json)
    }

    /// Evict agents not refreshed within `AGENT_TTL` and return `agent_lost` NDJSON lines.
    pub fn evict_stale(&mut self, now: Instant) -> Vec<String> {
        let stale_keys: Vec<String> = self
            .agents
            .iter()
            .filter(|(_, entry)| now.saturating_duration_since(entry.last_seen) >= AGENT_TTL)
            .map(|(k, _)| k.clone())
            .collect();

        let mut lost_events = Vec::with_capacity(stale_keys.len());
        for key in stale_keys {
            if let Some(removed) = self.agents.remove(&key) {
                lost_events.push(format_agent_lost(&removed.agent));
            }
        }
        lost_events
    }

    /// Snapshot all currently live agents as `agent_found` NDJSON lines (for newly connected UI clients).
    pub fn snapshot_found_events(&self) -> Vec<String> {
        self.snapshot_agents(Instant::now()).iter()
            .map(format_agent_found)
            .collect()
    }

    /// A BLE refresh cannot keep a previous LAN address or account digest alive.
    pub fn snapshot_agents(&self, now: Instant) -> Vec<DiscoveredAgent> {
        self.agents.values()
            .filter(|entry| now.saturating_duration_since(entry.last_seen) < AGENT_TTL)
            .map(|entry| entry.current(now))
            .collect()
    }

    pub fn same_account_candidates(&self, now: Instant) -> Vec<DiscoveredAgent> {
        let local = crate::account::local_digest();
        self.snapshot_agents(now).into_iter()
            .filter(|agent| !agent.ip.is_empty() && digest_matches(local.as_deref(), &agent.account_digest))
            .collect()
    }

    /// Re-publish account switch/logout/proof changes without renewing discovery TTL.
    pub fn refresh_account_state(&mut self, now: Instant) -> Vec<String> {
        let local = crate::account::local_digest();
        self.refresh_account_state_with_account(now, local.as_deref(), crate::account::peer_authenticated)
    }

    fn refresh_account_state_with_account(
        &mut self,
        now: Instant,
        local: Option<&str>,
        mut authenticated: impl FnMut(&str) -> bool,
    ) -> Vec<String> {
        let mut events = Vec::new();
        for entry in self.agents.values_mut() {
            if now.saturating_duration_since(entry.last_seen) >= AGENT_TTL {
                continue;
            }
            let current = entry.current(now);
            let json = format_agent_found_with_account(&current, local, authenticated(&current.device_id));
            if json != entry.last_event {
                entry.last_event = json.clone();
                events.push(json);
            }
        }
        events
    }

    pub fn remove_device(&mut self, device_id: &str) -> Option<String> {
        self.agents.remove(&normalize_protocol_device_id(device_id)?)
            .map(|entry| format_agent_lost(&entry.agent))
    }

    /// Resolve a device ID or IP to `(ip, port)`.
    pub fn resolve_target(&self, query: &str) -> Option<(String, u16)> {
        let q_upper = query.trim().to_uppercase();
        let now = Instant::now();
        if let Some(entry) = self.agents.get(&q_upper) {
            if now.saturating_duration_since(entry.last_seen) < AGENT_TTL {
                let current = entry.current(now);
                if !current.ip.is_empty() {
                    return Some((current.ip, current.port));
                }
            }
        }
        self.snapshot_agents(now).into_iter()
            .find(|agent| !agent.ip.is_empty() && agent.ip == query.trim())
            .map(|agent| (agent.ip, agent.port))
    }
}

pub fn format_agent_found(a: &DiscoveredAgent) -> String {
    let local = crate::account::local_digest();
    format_agent_found_with_account(a, local.as_deref(), crate::account::peer_authenticated(&a.device_id))
}

fn format_agent_found_with_account(a: &DiscoveredAgent, local: Option<&str>, authenticated: bool) -> String {
    let candidate = digest_matches(local, &a.account_digest);
    let connect_address = if a.ip.is_empty() {
        String::new()
    } else {
        format!("{}:{}", a.ip, a.port)
    };
    serde_json::json!({
        "event": "agent_found",
        "protcol_device_id": a.device_id,
        "device_id": a.device_id,
        "device_name": a.device_name,
        "model_id": a.model_id,
        "connect_address": connect_address,
        "ip": a.ip,
        "port": a.port,
        "ble_mac": a.ble_mac,
        "account_digest": a.account_digest,
        "device_type": a.device_type,
        "source": a.source,
        "paired": a.paired,
        "same_account_candidate": candidate,
        "is_same_account": candidate && authenticated,
        "rssi": a.rssi,
    })
    .to_string()
}

pub fn format_agent_lost(a: &DiscoveredAgent) -> String {
    serde_json::json!({
        "event": "agent_lost",
        "protcol_device_id": a.device_id,
        "device_id": a.device_id,
        "ip": a.ip,
    })
    .to_string()
}

/// Deduplicates concurrent outbound SCP `connect` attempts to the same IP or device ID,
/// preventing `accept connection conflict` on the phone.
#[derive(Debug, Default)]
pub struct ConnectCoordinator {
    in_flight: Mutex<HashSet<String>>,
}

pub struct ConnectLease {
    coord: Arc<ConnectCoordinator>,
    keys: Vec<String>,
}

impl Drop for ConnectLease {
    fn drop(&mut self) {
        let keys = std::mem::take(&mut self.keys);
        if let Ok(mut guard) = self.coord.in_flight.lock() {
            for k in &keys {
                guard.remove(k);
            }
        }
    }
}

impl ConnectCoordinator {
    pub fn new() -> Arc<Self> {
        Arc::new(Self::default())
    }

    /// Try to acquire a lease for `(ip, device_id)`.
    /// Returns `None` if already connected or another connect attempt for the same IP/PDID is in-flight.
    pub async fn try_acquire(
        self: &Arc<Self>,
        is_connected: bool,
        ip: &str,
        device_id: &str,
    ) -> Option<ConnectLease> {
        if is_connected {
            return None;
        }
        let mut keys = Vec::new();
        let ip_norm = ip.trim().to_string();
        if !ip_norm.is_empty() {
            keys.push(format!("ip:{ip_norm}"));
        }
        let pdid_norm = device_id.trim().to_uppercase();
        if !pdid_norm.is_empty() {
            keys.push(format!("pdid:{pdid_norm}"));
        }
        if keys.is_empty() {
            return None;
        }

        let mut guard = self.in_flight.lock().ok()?;
        if keys.iter().any(|k| guard.contains(k)) {
            return None;
        }
        for k in &keys {
            guard.insert(k.clone());
        }
        Some(ConnectLease {
            coord: self.clone(),
            keys,
        })
    }
}

/// Parsed OPPO BLE TLV payload (`ble_adv.rs` wire format).
#[derive(Debug, Default, PartialEq, Eq)]
pub struct OppoBleBeacon {
    pub pdid: Option<String>,
    pub device_type: Option<u8>,
    pub account_digest: Option<String>,
}

/// Parse an OPPO BLE `CrossWakeupPacket` / SDP TLV payload:
/// `[header_byte] + Element*` where:
/// - if `b0 & 0x80 != 0`: `len = b0 & 0x7F`, `tag = next_byte`, `val = next len bytes`
/// - else: `len = (b0 >> 4) & 0x07`, `tag = b0 & 0x0F`, `val = next len bytes`
pub fn parse_oppo_ble_tlv(data: &[u8]) -> Option<OppoBleBeacon> {
    if data.len() < 3 || data.len() > 512 || data[0] >> 4 != 0 {
        return None;
    }
    let mut out = OppoBleBeacon::default();
    let mut i = 1; // skip header byte (version 0)
    while i < data.len() {
        let b0 = data[i];
        i += 1;
        let (tag, len) = if (b0 & 0x80) != 0 {
            let len = (b0 & 0x7F) as usize;
            if i >= data.len() {
                return None;
            }
            let tag = data[i];
            i += 1;
            (tag, len)
        } else {
            let len = ((b0 >> 4) & 0x07) as usize;
            let tag = b0 & 0x0F;
            (tag, len)
        };
        if i + len > data.len() {
            return None;
        }
        let val = &data[i..i + len];
        i += len;
        match tag {
            0x01 if len == 6 && out.pdid.is_none() => out.pdid = Some(hex::encode_upper(val)),
            0x03 if len == 1 && val[0] != 0 && out.device_type.is_none() => out.device_type = Some(val[0]),
            0x17 if len == 3 && out.account_digest.is_none() => out.account_digest = Some(hex::encode_upper(val)),
            0x01 | 0x03 | 0x17 => return None,
            _ => {}
        }
    }
    if out.pdid.is_some() {
        Some(out)
    } else {
        None
    }
}

/// Parse a resolved `avahi-browse -a -t -r -p` line (`=...`).
/// Explicitly ignores `_adb-tls-connect._tcp` and other non-O+ Connect services.
pub fn parse_avahi_line(line: &str) -> Option<DiscoveredAgent> {
    if !line.starts_with("=;") {
        return None;
    }
    let parts: Vec<&str> = line.split(';').collect();
    if parts.len() < 9 {
        return None;
    }
    let proto = parts[2];
    if proto != "IPv4" {
        return None;
    }
    let instance = parts[3].trim();
    let service_type = parts[4].trim().to_lowercase();
    let ip = parts[7].trim();
    let port: u16 = parts[8].trim().parse().ok()?;

    // Never rely on Wireless ADB mDNS
    if service_type.contains("_adb-tls") || service_type.contains("_adb.") {
        return None;
    }
    let ip = peer_ipv4(ip)?;
    if port == 0 { return None; }

    // Match O+ Connect / OPPO / HeyTap / SCP / OShare service types only
    let is_oplus_service = service_type.contains("oplus")
        || service_type.contains("heytap")
        || service_type.contains("oshare")
        || service_type.contains("_scp.")
        || service_type.contains("oppo")
        || service_type.contains("oneplus");
    if !is_oplus_service {
        return None;
    }

    let txt = parts.get(9).copied().unwrap_or("");
    let mut device_id = String::new();
    let mut device_name = instance.to_string();
    let mut model_id = String::new();
    let mut account_digest = String::new();
    let mut seen = HashSet::new();
    for token in txt.split('"') {
        let t = token.trim();
        if let Some(v) = t.strip_prefix("pdid=").or_else(|| t.strip_prefix("PDID=")) {
            if !seen.insert("pdid") { return None; }
            device_id = normalize_protocol_device_id(v)?;
        } else if let Some(v) = t.strip_prefix("dn=").or_else(|| t.strip_prefix("DN=")).or_else(|| t.strip_prefix("name=")) {
            if !seen.insert("name") { return None; }
            if !v.trim().is_empty() {
                device_name = v.trim().to_string();
            }
        } else if let Some(v) = t.strip_prefix("ad=").or_else(|| t.strip_prefix("AD=")) {
            if !seen.insert("ad") { return None; }
            account_digest = if v.trim().is_empty() { String::new() } else { normalize_account_digest(v)? };
        } else if let Some(v) = t.strip_prefix("model=").or_else(|| t.strip_prefix("MID=")) {
            if !seen.insert("model") { return None; }
            model_id = v.trim().to_string();
        }
    }
    if device_id.is_empty() || device_name.len() > 256 || model_id.len() > 128
        || [&device_name, &model_id].iter().any(|value| value.chars().any(|character| character.is_control()))
    {
        return None;
    }

    Some(DiscoveredAgent {
        device_id,
        device_name,
        model_id,
        ip: ip.to_string(),
        port,
        ble_mac: String::new(),
        account_digest,
        device_type: 1,
        source: "mdns".to_string(),
        paired: false,
        rssi: 0,
    })
}

/// Record a LanSdp UDP/TCP beacon into the discovery registry and emit `agent_found`.
pub async fn record_lan_sdp_beacon(
    registry: &SharedDiscovery,
    databus_tx: &broadcast::Sender<String>,
    device_store: &crate::SharedStore,
    peer_ip: &str,
    pdid: &str,
    dn: Option<&str>,
    ad: Option<&str>,
    csp: Option<u16>,
    dt: Option<u8>,
) {
    let Some(pdid_upper) = normalize_protocol_device_id(pdid) else { return; };
    if pdid_upper == crate::paths::device_id() || peer_ipv4(peer_ip).is_none()
        || csp == Some(0) || dt == Some(0)
    {
        return;
    }
    let digest = match ad.filter(|value| !value.is_empty()) {
        Some(value) => match normalize_account_digest(value) { Some(value) => value, None => return },
        None => String::new(),
    };
    let (paired, stored_name, stored_model) = {
        let st = device_store.read().await;
        if let Some(d) = st.devices.get(&pdid_upper) {
            (
                true,
                d.device_name.clone(),
                d.model_id.clone(),
            )
        } else {
            (false, String::new(), String::new())
        }
    };
    let agent = DiscoveredAgent {
        device_id: pdid_upper,
        device_name: dn
            .filter(|s| !s.is_empty())
            .map(|s| s.to_string())
            .unwrap_or(stored_name),
        model_id: stored_model,
        ip: peer_ip.to_string(),
        port: csp.unwrap_or(DEFAULT_SCP_PORT),
        ble_mac: String::new(),
        account_digest: digest,
        device_type: dt.unwrap_or(1),
        source: "lansdp".to_string(),
        paired,
        rssi: 0,
    };
    let ev = {
        let mut reg = registry.write().await;
        reg.upsert(agent, Instant::now())
    };
    if let Some(json) = ev {
        debug!("Discovery: LAN advertisement changed");
        let _ = databus_tx.send(json);
    }
}

/// Background task: runs LAN mDNS browser, paired LAN SCP reachability probe,
/// BlueZ BLE Central scanner, and TTL staleness eviction loop.
pub async fn run_discovery_engine(
    registry: SharedDiscovery,
    databus_tx: broadcast::Sender<String>,
    device_store: crate::SharedStore,
    scp_port: u16,
    is_connected: Arc<AtomicBool>,
) {
    let reg_evict = registry.clone();
    let tx_evict = databus_tx.clone();
    tokio::spawn(async move {
        let mut tick = tokio::time::interval(Duration::from_secs(3));
        loop {
            tick.tick().await;
            let lost = {
                let mut reg = reg_evict.write().await;
                let now = Instant::now();
                let mut events = reg.evict_stale(now);
                events.extend(reg.refresh_account_state(now));
                events
            };
            for json in lost {
                debug!("Discovery: visibility changed");
                let _ = tx_evict.send(json);
            }
        }
    });

    let reg_mdns = registry.clone();
    let tx_mdns = databus_tx.clone();
    let st_mdns = device_store.clone();
    tokio::spawn(async move {
        run_lan_mdns_and_probe_loop(reg_mdns, tx_mdns, st_mdns, scp_port).await;
    });

    let ble_scan_enabled = std::env::var("OPLUS_BLE_SCAN")
        .map(|v| v == "1" || v.eq_ignore_ascii_case("true"))
        .unwrap_or(false);
    if ble_scan_enabled {
        let reg_ble = registry.clone();
        let tx_ble = databus_tx.clone();
        let st_ble = device_store.clone();
        tokio::spawn(async move {
            run_ble_central_scanner(reg_ble, tx_ble, st_ble, is_connected).await;
        });
    } else {
        info!("BLE Discovery: disabled by default to prevent 2.4GHz wireless keyboard/mouse interference (set OPLUS_BLE_SCAN=1 to enable)");
    }
}

async fn run_lan_mdns_and_probe_loop(
    registry: SharedDiscovery,
    databus_tx: broadcast::Sender<String>,
    device_store: crate::SharedStore,
    scp_port: u16,
) {
    let mut tick = tokio::time::interval(Duration::from_secs(6));
    loop {
        tick.tick().await;

        // 1) Active LAN mDNS/DNS-SD browse (non-ADB O+ Connect services)
        if let Ok(Ok(output)) = tokio::time::timeout(
            Duration::from_secs(4),
            tokio::process::Command::new("avahi-browse")
                .args(["-a", "-t", "-r", "-p"])
                .output(),
        )
        .await
        {
            if output.status.success() {
                let stdout = String::from_utf8_lossy(&output.stdout);
                for line in stdout.lines() {
                    if let Some(mut agent) = parse_avahi_line(line) {
                        {
                            let st = device_store.read().await;
                            if let Some(d) = st.devices.get(&agent.device_id) {
                                agent.paired = true;
                                if agent.model_id.is_empty() {
                                    agent.model_id = d.model_id.clone();
                                }
                            }
                        }
                        let ev = {
                            let mut reg = registry.write().await;
                            reg.upsert(agent, Instant::now())
                        };
                        if let Some(json) = ev {
                            debug!("Discovery: mDNS advertisement changed");
                            let _ = databus_tx.send(json);
                        }
                    }
                }
            }
        }

        // 2) Paired LAN SCP reachability probe (10152 / 10150) — no ADB required
        let paired_devs = {
            let st = device_store.read().await;
            st.devices.values().cloned().collect::<Vec<_>>()
        };
        for dev in paired_devs {
            let target_ip = if !dev.last_lan_ip.is_empty() {
                dev.last_lan_ip.clone()
            } else if !dev.last_ip.is_empty() && !dev.last_ip.starts_with("172.31.") {
                dev.last_ip.clone()
            } else {
                continue;
            };
            let reachable = tokio::time::timeout(
                Duration::from_millis(500),
                TcpStream::connect((target_ip.as_str(), scp_port)),
            )
            .await
            .map(|r| r.is_ok())
            .unwrap_or(false);

            if reachable {
                let agent = DiscoveredAgent {
                    device_id: dev.device_id.clone(),
                    device_name: dev.device_name.clone(),
                    model_id: dev.model_id.clone(),
                    ip: target_ip,
                    port: scp_port,
                    ble_mac: String::new(),
                    account_digest: String::new(),
                    device_type: 1,
                    source: "paired_probe".to_string(),
                    paired: true,
                    rssi: 0,
                };
                let ev = {
                    let mut reg = registry.write().await;
                    reg.upsert(agent, Instant::now())
                };
                if let Some(json) = ev {
                    debug!("Discovery: paired device reachability changed");
                    let _ = databus_tx.send(json);
                }
            }
        }
    }
}

/// BlueZ BLE Central scanner over system D-Bus (`org.bluez`), coexisting cleanly
/// with `ble_adv.rs` (`LEAdvertisingManager1`).
async fn run_ble_central_scanner(
    registry: SharedDiscovery,
    databus_tx: broadcast::Sender<String>,
    device_store: crate::SharedStore,
    is_connected: Arc<AtomicBool>,
) {
    let conn = match zbus::Connection::system().await {
        Ok(c) => c,
        Err(e) => {
            warn!("BLE Discovery: system D-Bus unavailable ({e}); skipping BLE scanner");
            return;
        }
    };

    // Set LE discovery filter + start discovery (ignore InProgress so we never disrupt other clients)
    let mut filter: HashMap<&str, Value<'_>> = HashMap::new();
    filter.insert("Transport", Value::from("le"));
    filter.insert("DuplicateData", Value::from(true));
    let _ = conn
        .call_method(
            Some("org.bluez"),
            "/org/bluez/hci0",
            Some("org.bluez.Adapter1"),
            "SetDiscoveryFilter",
            &(filter,),
        )
        .await;
    let mut discovering = match conn
        .call_method(
            Some("org.bluez"),
            "/org/bluez/hci0",
            Some("org.bluez.Adapter1"),
            "StartDiscovery",
            &(),
        )
        .await
    {
        Ok(_) => {
            info!("BLE Discovery: BlueZ LE Central scanner started on hci0");
            true
        }
        Err(e) => {
            debug!("BLE Discovery: StartDiscovery returned ({e}) — continuing to observe BlueZ objects");
            false
        }
    };

    type ManagedObjects = HashMap<OwnedObjectPath, HashMap<String, HashMap<String, OwnedValue>>>;

    let mut tick = tokio::time::interval(Duration::from_secs(5));
    loop {
        tick.tick().await;
        // Continuous LE scanning while connected interferes with 2.4GHz wireless
        // keyboards/dongles; stop it once the paired phone is connected and resume
        // when disconnected.
        let connected = is_connected.load(Ordering::SeqCst);
        if connected {
            if discovering {
                let _ = conn
                    .call_method(
                        Some("org.bluez"),
                        "/org/bluez/hci0",
                        Some("org.bluez.Adapter1"),
                        "StopDiscovery",
                        &(),
                    )
                    .await;
                discovering = false;
                info!("BLE Discovery: paused LE scan while phone connected");
            }
        } else if discovering {
            let _ = conn
                .call_method(
                    Some("org.bluez"),
                    "/org/bluez/hci0",
                    Some("org.bluez.Adapter1"),
                    "StopDiscovery",
                    &(),
                )
                .await;
            discovering = false;
        } else if conn
            .call_method(
                Some("org.bluez"),
                "/org/bluez/hci0",
                Some("org.bluez.Adapter1"),
                "StartDiscovery",
                &(),
            )
            .await
            .is_ok()
        {
            discovering = true;
        }
        let reply = match conn
            .call_method(
                Some("org.bluez"),
                "/",
                Some("org.freedesktop.DBus.ObjectManager"),
                "GetManagedObjects",
                &(),
            )
            .await
        {
            Ok(r) => r,
            Err(_) => continue,
        };
        let Ok(objects) = reply.body().deserialize::<ManagedObjects>() else {
            continue;
        };

        for (path, ifaces) in objects {
            if !path.as_str().starts_with("/org/bluez/hci0/dev_") {
                continue;
            }
            let Some(dev_props) = ifaces.get("org.bluez.Device1") else {
                continue;
            };
            let ble_mac = dev_props
                .get("Address")
                .and_then(|v| String::try_from(v.clone()).ok())
                .unwrap_or_default();
            let bt_name = dev_props
                .get("Name")
                .or_else(|| dev_props.get("Alias"))
                .and_then(|v| String::try_from(v.clone()).ok())
                .unwrap_or_default();
            let rssi = dev_props
                .get("RSSI")
                .and_then(|v| i16::try_from(v.clone()).ok())
                .unwrap_or(0);

            let mut parsed_beacon: Option<OppoBleBeacon> = None;

            // Check ManufacturerData[0x079A] (OPPO)
            if let Some(mfg_val) = dev_props.get("ManufacturerData") {
                if let Ok(mfg_map) = HashMap::<u16, OwnedValue>::try_from(mfg_val.clone()) {
                    if let Some(raw_val) = mfg_map.get(&OPPO_MANUFACTURER_ID) {
                        if let Ok(bytes) = Vec::<u8>::try_from(raw_val.clone()) {
                            parsed_beacon = parse_oppo_ble_tlv(&bytes);
                        }
                    }
                }
            }

            // Check ServiceData[FD70] (OPPO CrossWakeup / SDP)
            if parsed_beacon.is_none() {
                if let Some(sd_val) = dev_props.get("ServiceData") {
                    if let Ok(sd_map) = HashMap::<String, OwnedValue>::try_from(sd_val.clone()) {
                        if let Some(raw_val) = sd_map.get(OPPO_FD70_UUID) {
                            if let Ok(bytes) = Vec::<u8>::try_from(raw_val.clone()) {
                                parsed_beacon = parse_oppo_ble_tlv(&bytes);
                            }
                        }
                    }
                }
            }

            let Some(beacon) = parsed_beacon else {
                continue;
            };

            let Some(pdid) = beacon.pdid.clone() else { continue; };
            if pdid.is_empty() || pdid == crate::paths::device_id() {
                continue;
            }

            let (paired, stored_name, stored_model) = {
                let st = device_store.read().await;
                if let Some(d) = st.devices.get(&pdid) {
                    (
                        true,
                        d.device_name.clone(),
                        d.model_id.clone(),
                    )
                } else {
                    (
                        false,
                        String::new(),
                        String::new(),
                    )
                }
            };

            let agent = DiscoveredAgent {
                device_id: pdid,
                device_name: if !stored_name.is_empty() {
                    stored_name
                } else {
                    bt_name
                },
                model_id: stored_model,
                // Cached BlueZ objects are hints, not fresh LAN reachability.
                ip: String::new(),
                port: DEFAULT_SCP_PORT,
                ble_mac,
                account_digest: beacon.account_digest.unwrap_or_default(),
                device_type: beacon.device_type.unwrap_or(1),
                source: "ble".to_string(),
                paired,
                rssi,
            };
            let ev = {
                let mut reg = registry.write().await;
                reg.upsert(agent, Instant::now())
            };
            if let Some(json) = ev {
                debug!("Discovery: Bluetooth advertisement changed");
                let _ = databus_tx.send(json);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn agent() -> DiscoveredAgent {
        DiscoveredAgent {
            device_id: "04810748FDFF".into(), device_name: "测试手机".into(),
            model_id: "2B1488".into(), ip: "192.168.1.102".into(), port: 10152,
            ble_mac: String::new(), account_digest: "26C72C".into(), device_type: 1,
            source: "lansdp".into(), paired: true, rssi: 0,
        }
    }

    fn packet() -> String {
        "SENSELESS-ACK * HTTP/1.1\r\nMAN: \"sdp/1\"\r\nNS: scp.device\r\nDSP: 10151\r\nCSP: 10152\r\nPDID: 04810748fdff\r\nAD: 26c72c\r\nDT: 1\r\nDN: 测试手机\r\nVIRTUAL_IP: \r\nNSDATA: {}\r\n\r\n".into()
    }

    #[test]
    fn same_account_candidate_and_proof_are_separate_from_pairing() {
        let mut device = agent();
        let no_account: serde_json::Value = serde_json::from_str(
            &format_agent_found_with_account(&device, None, false)).unwrap();
        assert_eq!(no_account["paired"], true);
        assert_eq!(no_account["same_account_candidate"], false);
        assert_eq!(no_account["is_same_account"], false);
        device.paired = false;
        let collision: serde_json::Value = serde_json::from_str(
            &format_agent_found_with_account(&device, Some("26c72c"), false)).unwrap();
        assert_eq!(collision["same_account_candidate"], true);
        assert_eq!(collision["is_same_account"], false);
        let different: serde_json::Value = serde_json::from_str(
            &format_agent_found_with_account(&device, Some("010203"), true)).unwrap();
        assert_eq!(different["same_account_candidate"], false);
        assert_eq!(different["is_same_account"], false);
        assert!(!digest_matches(Some("26C72C"), "26C72C000000"));
    }

    #[test]
    fn lansdp_requires_a_complete_unambiguous_identity_in_its_namespace() {
        let valid = packet();
        let parsed = parse_lan_sdp_packet(&valid).unwrap();
        assert_eq!(parsed.pdid, "04810748FDFF");
        assert_eq!(parsed.ad.as_deref(), Some("26C72C"));
        assert_eq!(parsed.dn.as_deref(), Some("测试手机"));
        assert_eq!(parsed.csp, Some(10152));
        assert_eq!(parsed.nsdata.as_deref(), Some("{}"));
        for invalid in [
            valid.replace("scp.device", "untrusted.device"),
            valid.replace("PDID: 04810748fdff", "PDID: not-a-device"),
            valid.replace("AD: 26c72c", "AD: 26c72c\r\nAD: 010203"),
            valid.replace("AD: 26c72c", "AD: invalid"),
            valid.replace("CSP: 10152", "CSP: 0"),
            valid.replace("CSP: 10152", "CSP: 65536"),
            valid.replace("DT: 1", "DT: 0"),
            valid.replace("MAN: \"sdp/1\"", "MAN: \"other\""),
            valid.replace("SENSELESS-ACK", "UNKNOWN"),
            valid.replace("DN: 测试手机", "DN: 测试\0手机"),
            valid.replace("\r\n", "\n"),
            valid.trim_end().to_string(),
            format!("{valid}body"),
        ] {
            assert!(parse_lan_sdp_packet(&invalid).is_none(), "accepted ambiguous LanSdp packet");
        }
    }

    #[test]
    fn signed_out_announce_has_no_account_hint() {
        let announce = packet().replace("SENSELESS-ACK", "ANNOUNCE").replace("AD: 26c72c\r\n", "");
        assert_eq!(parse_lan_sdp_packet(&announce).unwrap().ad, None);
        assert!(parse_lan_sdp_packet(&announce.replace("ANNOUNCE", "SENSELESS")).is_none());
    }

    #[test]
    fn ble_partial_or_conflicting_identity_is_not_accepted() {
        let valid = crate::ble_adv::build_cross_wakeup_payload([4, 129, 7, 72, 253, 255], "26C72C");
        for missing in 1..valid.len() {
            let truncated = &valid[..missing];
            if matches!(missing, 8 | 10) { continue; } // complete PDID-only / PDID+DT packets
            assert!(parse_oppo_ble_tlv(truncated).is_none(), "accepted truncated BLE payload");
        }
        let mut duplicate = valid.clone();
        duplicate.extend_from_slice(&[0x83, 0x17, 1, 2, 3]);
        assert!(parse_oppo_ble_tlv(&duplicate).is_none());
        let mut wrong_version = valid.clone();
        wrong_version[0] = 0x10;
        assert!(parse_oppo_ble_tlv(&wrong_version).is_none());
        assert!(parse_oppo_ble_tlv(&[0, 0x83, 0x17, 0x26, 0xc7, 0x2c]).is_none());
    }

    #[test]
    fn registry_rejects_invalid_ids_addresses_and_digests() {
        for invalid in ["", "MDNS_192_168_1_102", "04810748FGFF"] {
            let mut value = agent(); value.device_id = invalid.into();
            assert!(DiscoveryRegistry::new().upsert(value, Instant::now()).is_none());
        }
        for invalid in ["127.0.0.2", "0.0.0.0", "239.255.255.250", "255.255.255.255", "a-hostname"] {
            let mut value = agent(); value.ip = invalid.into();
            assert!(DiscoveryRegistry::new().upsert(value, Instant::now()).is_none());
        }
        let mut value = agent(); value.account_digest = "26C72C000000".into();
        assert!(DiscoveryRegistry::new().upsert(value, Instant::now()).is_none());
    }

    #[test]
    fn historical_reachability_does_not_refresh_an_account_digest() {
        let t0 = Instant::now();
        let mut registry = DiscoveryRegistry::new();
        registry.upsert(agent(), t0).unwrap();
        let mut reachability = agent(); reachability.source = "paired_probe".into();
        registry.upsert(reachability, t0 + Duration::from_secs(10));
        let current = registry.snapshot_agents(t0 + Duration::from_secs(19));
        assert_eq!(current.len(), 1);
        assert_eq!(current[0].ip, "192.168.1.102");
        assert!(current[0].account_digest.is_empty());
        let mut only_history = DiscoveryRegistry::new();
        let mut value = agent(); value.source = "paired_probe".into();
        only_history.upsert(value, t0).unwrap();
        assert!(only_history.snapshot_agents(t0)[0].account_digest.is_empty());
    }

    #[tokio::test]
    async fn live_lansdp_missing_ad_cannot_borrow_the_paired_device_digest() {
        let store: crate::store::PairedDeviceStore = serde_json::from_value(serde_json::json!({
            "devices": { "04810748FDFF": {
                "device_id": "04810748FDFF", "device_name": "历史手机", "model_id": "2B1488",
                "ksc_hex": "", "ksc_alias_hex": "", "last_ip": "192.168.1.102", "account_digest": "26C72C"
            }}
        })).unwrap();
        let store = Arc::new(RwLock::new(store));
        let registry = Arc::new(RwLock::new(DiscoveryRegistry::new()));
        let (tx, mut rx) = broadcast::channel(8);
        record_lan_sdp_beacon(&registry, &tx, &store, "192.168.1.102", "04810748FDFF",
            None, None, Some(10152), Some(1)).await;
        let event: serde_json::Value = serde_json::from_str(&rx.try_recv().unwrap()).unwrap();
        assert_eq!(event["paired"], true);
        assert_eq!(event["device_name"], "历史手机");
        assert_eq!(event["account_digest"], "");
        assert_eq!(event["same_account_candidate"], false);
    }

    #[test]
    fn a_fresh_advertisement_overrides_unknown_type_and_stale_history() {
        let now = Instant::now();
        let mut registry = DiscoveryRegistry::new();
        let mut first = agent();
        first.source = "mdns".into();
        registry.upsert(first, now).unwrap();
        let mut live = agent();
        live.device_type = 10;
        live.port = 12345;
        live.ip = "192.0.2.99".into();
        registry.upsert(live.clone(), now).unwrap();
        let mut stale = agent();
        stale.source = "paired_probe".into();
        registry.upsert(stale, now + Duration::from_secs(10));
        assert_eq!(registry.snapshot_agents(now + Duration::from_secs(11)), vec![live]);
        assert!(registry.snapshot_agents(now + AGENT_TTL).is_empty());
    }

    #[test]
    fn cached_ble_cannot_keep_a_stale_lan_identity_alive() {
        let t0 = Instant::now();
        let mut registry = DiscoveryRegistry::new();
        registry.upsert(agent(), t0).unwrap();
        let mut ble = agent(); ble.ip.clear(); ble.source = "ble".into(); ble.ble_mac = "B0:9C:63:A7:1D:5B".into();
        registry.upsert(ble, t0 + Duration::from_secs(10));
        let current = registry.snapshot_agents(t0 + Duration::from_secs(19));
        assert_eq!(current.len(), 1);
        assert!(current[0].ip.is_empty());
        assert!(current[0].account_digest.is_empty());
        assert!(registry.snapshot_agents(t0 + Duration::from_secs(28)).is_empty());
    }

    #[test]
    fn account_switch_logout_and_expiry_republish_without_renewing_ttl() {
        let t0 = Instant::now();
        let mut registry = DiscoveryRegistry::new();
        registry.upsert(agent(), t0).unwrap();
        let candidates = registry.refresh_account_state_with_account(t0, Some("26C72C"), |_| false);
        assert_eq!(candidates.len(), 1);
        let value: serde_json::Value = serde_json::from_str(&candidates[0]).unwrap();
        assert_eq!(value["same_account_candidate"], true);
        assert_eq!(value["is_same_account"], false);
        let verified = registry.refresh_account_state_with_account(t0, Some("26C72C"), |_| true);
        assert_eq!(verified.len(), 1);
        let logout = registry.refresh_account_state_with_account(t0 + Duration::from_secs(1), None, |_| false);
        assert_eq!(logout.len(), 1);
        let value: serde_json::Value = serde_json::from_str(&logout[0]).unwrap();
        assert_eq!(value["same_account_candidate"], false);
        assert_eq!(value["is_same_account"], false);
        assert!(registry.snapshot_agents(t0 + AGENT_TTL).is_empty());
    }

    #[test]
    fn empty_ad_and_goodbye_remove_previous_candidate_hints() {
        let t0 = Instant::now();
        let mut registry = DiscoveryRegistry::new();
        registry.upsert(agent(), t0).unwrap();
        let mut logged_out = agent(); logged_out.account_digest.clear();
        registry.upsert(logged_out, t0 + Duration::from_secs(1)).unwrap();
        assert!(registry.snapshot_agents(t0 + Duration::from_secs(1))[0].account_digest.is_empty());
        assert!(registry.remove_device("04810748fdff").unwrap().contains("agent_lost"));
        assert!(registry.snapshot_agents(t0).is_empty());
    }

    #[test]
    fn expired_entries_are_not_resolved_before_the_eviction_tick() {
        let mut registry = DiscoveryRegistry::new();
        registry.upsert(agent(), Instant::now() - AGENT_TTL).unwrap();
        assert!(registry.resolve_target("04810748FDFF").is_none());
        assert!(registry.resolve_target("192.168.1.102").is_none());
        assert!(registry.snapshot_found_events().is_empty());
    }

    #[test]
    fn identical_beacons_refresh_liveness_without_repeating_found_events() {
        let t0 = Instant::now();
        let mut registry = DiscoveryRegistry::new();
        assert!(registry.upsert(agent(), t0).is_some());
        assert!(registry.upsert(agent(), t0 + Duration::from_secs(10)).is_none());
        assert_eq!(registry.snapshot_agents(t0 + Duration::from_secs(19)).len(), 1);
        assert!(registry.refresh_account_state(t0 + Duration::from_secs(19)).is_empty());
    }

    #[test]
    fn mdns_cannot_invent_a_protocol_identity_or_duplicate_account_fields() {
        let line = "=;wlan0;IPv4;Phone;_oplus-connect._tcp;local;Android.local;192.168.1.102;10152;\"PDID=04810748FDFF\" \"AD=26C72C\"";
        for invalid in [
            line.replace("\"PDID=04810748FDFF\" ", ""),
            line.replace("192.168.1.102", "127.0.0.2"),
            line.replace("10152;", "0;"),
            line.replace("AD=26C72C", "AD=invalid"),
            format!("{line} \"AD=010203\""),
        ] { assert!(parse_avahi_line(&invalid).is_none()); }
    }

    #[test]
    fn oppo_ble_tlv_roundtrip() {
        let payload = crate::ble_adv::build_cross_wakeup_payload(
            [0x04, 0x81, 0x07, 0x48, 0xFD, 0xFF],
            "26C72C",
        );
        let parsed = parse_oppo_ble_tlv(&payload).expect("should parse OPPO BLE TLV");
        assert_eq!(parsed.pdid.as_deref(), Some("04810748FDFF"));
        assert_eq!(parsed.device_type, Some(11));
        assert_eq!(parsed.account_digest.as_deref(), Some("26C72C"));
    }

    #[test]
    fn avahi_line_filters_adb_and_accepts_oplus() {
        let adb_line = "=;wlan0;IPv4;adb-7f0513f3;_adb-tls-connect._tcp;local;Android.local;192.168.1.102;43383;\"name=PKG110\"";
        assert!(parse_avahi_line(adb_line).is_none());

        let oplus_line = "=;wlan0;IPv4;REDMI;_oplus-connect._tcp;local;Android.local;192.168.1.102;10152;\"PDID=04810748FDFF\" \"DN=Rei's REDMI Turbo 3\" \"AD=26C72C\"";
        let agent = parse_avahi_line(oplus_line).expect("should parse oplus-connect mDNS");
        assert_eq!(agent.device_id, "04810748FDFF");
        assert_eq!(agent.device_name, "Rei's REDMI Turbo 3");
        assert_eq!(agent.ip, "192.168.1.102");
        assert_eq!(agent.port, 10152);
        assert_eq!(agent.account_digest, "26C72C");
    }

    #[test]
    fn registry_merges_and_evicts_after_ttl() {
        let mut reg = DiscoveryRegistry::new();
        let t0 = Instant::now();
        let lan = DiscoveredAgent {
            device_id: "04810748FDFF".into(),
            device_name: "Rei's REDMI Turbo 3".into(),
            model_id: "2B1488".into(),
            ip: "192.168.1.102".into(),
            port: 10152,
            ble_mac: String::new(),
            account_digest: "26C72C".into(),
            device_type: 1,
            source: "lansdp".into(),
            paired: true,
            rssi: 0,
        };
        let found = reg.upsert(lan, t0).expect("first upsert emits agent_found");
        assert!(found.contains("\"event\":\"agent_found\""));

        // BLE update merges ble_mac + rssi without wiping ip
        let ble = DiscoveredAgent {
            device_id: "04810748FDFF".into(),
            device_name: String::new(),
            model_id: String::new(),
            ip: String::new(),
            port: 10152,
            ble_mac: "B0:9C:63:A7:1D:5B".into(),
            account_digest: String::new(),
            device_type: 1,
            source: "ble".into(),
            paired: false,
            rssi: -52,
        };
        let merged = reg.upsert(ble, t0 + Duration::from_secs(2)).expect("merge emits update");
        assert!(merged.contains("\"ip\":\"192.168.1.102\""));
        assert!(merged.contains("\"ble_mac\":\"B0:9C:63:A7:1D:5B\""));

        // Before TTL -> nothing evicted
        assert!(reg.evict_stale(t0 + Duration::from_secs(10)).is_empty());

        // After TTL -> evicted with agent_lost
        let lost = reg.evict_stale(t0 + Duration::from_secs(21));
        assert_eq!(lost.len(), 1);
        assert!(lost[0].contains("\"event\":\"agent_lost\""));
        assert!(lost[0].contains("\"device_id\":\"04810748FDFF\""));
    }

    #[tokio::test]
    async fn connect_coordinator_deduplicates_concurrent_dials() {
        let coord = ConnectCoordinator::new();
        let mut connected = false;

        let lease1 = coord.try_acquire(connected, "192.168.1.102", "04810748FDFF").await;
        assert!(lease1.is_some());

        // Second concurrent attempt to same IP or PDID must be deduplicated
        assert!(coord.try_acquire(connected, "192.168.1.102", "").await.is_none());
        assert!(coord.try_acquire(connected, "192.168.1.99", "04810748FDFF").await.is_none());

        // Drop lease -> can acquire again
        drop(lease1);
        assert!(coord.try_acquire(connected, "192.168.1.102", "04810748FDFF").await.is_some());

        // When already connected -> rejected
        connected = true;
        assert!(coord.try_acquire(connected, "192.168.1.102", "04810748FDFF").await.is_none());
    }
}
