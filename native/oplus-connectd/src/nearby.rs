//! Foreground device picker. A discovery record is a hint, never a pairing.
//! The UI receives temporary handles, not addresses, account digests or IDs.
use crate::{
    discovery::{DiscoveredAgent, SharedDiscovery, AGENT_TTL},
    store::{PairedDevice, PairedDeviceStore},
    SharedPeers, SharedStore,
};
use serde_json::{json, Value};
use std::{
    sync::{Arc, Mutex},
    time::Instant,
};

pub const QUERY: &[u8] = b"QUERY * HTTP/1.1\r\nMAN: \"sdp/1\"\r\nNS: scp.device\r\n\r\n";
const LIMIT: usize = 48;

#[derive(PartialEq, Eq)]
struct Candidate {
    id: String,
    address: String,
    port: u16,
    name: String,
    kind: u8,
    paired: bool,
}

impl Candidate {
    fn new(agent: DiscoveredAgent, store: &PairedDeviceStore) -> Option<Self> {
        let pairing = store.devices.get(&agent.device_id);
        // A cached reachability probe alone is not a new device, and a
        // computer's ANNOUNCE is not a phone. Older mDNS lacks a type.
        if pairing.is_none()
            && (agent.source == "paired_probe" || !matches!(agent.device_type, 1 | 8 | 10))
        {
            return None;
        }
        let kind = pairing
            .map(|d| d.device_type)
            .filter(|n| matches!(n, 8 | 10))
            .unwrap_or(agent.device_type);
        let name = pairing
            .map(|d| d.device_name.trim())
            .filter(|name| !name.is_empty())
            .unwrap_or_else(|| agent.device_name.trim());
        let name: String = name.chars().filter(|c| !c.is_control() &&
            !matches!(c, '\u{061c}' | '\u{200e}' | '\u{200f}' | '\u{2028}'..='\u{202e}' | '\u{2066}'..='\u{2069}'))
            .take(64).collect();
        Some(Self {
            id: agent.device_id,
            address: agent.ip,
            port: agent.port,
            kind,
            name: name.trim().to_owned(),
            paired: pairing.is_some(),
        })
    }

    fn dialable(&self) -> bool {
        !self.address.is_empty() && self.port != 0
    }
}

struct Entry {
    token: String,
    candidate: Candidate,
    shown: Instant,
}

#[derive(Default)]
struct Catalog(Vec<Entry>);

impl Catalog {
    fn list(&mut self, mut live: Vec<Candidate>, now: Instant) -> Value {
        live.sort_by(|a, b| {
            (!a.dialable(), !a.paired, &a.name, &a.id).cmp(&(
                !b.dialable(),
                !b.paired,
                &b.name,
                &b.id,
            ))
        });
        live.truncate(LIMIT);
        let mut previous = std::mem::take(&mut self.0);
        let mut rows = Vec::with_capacity(live.len());
        for candidate in live {
            let token = previous
                .iter()
                .position(|e| {
                    e.candidate == candidate && now.saturating_duration_since(e.shown) < AGENT_TTL
                })
                .map(|index| previous.swap_remove(index).token)
                .unwrap_or_else(|| hex::encode(rand::random::<[u8; 16]>()));
            rows.push(
                json!({"token":token, "name":candidate.name, "tablet":candidate.kind==10,
                "paired":candidate.paired, "lan":candidate.dialable()}),
            );
            self.0.push(Entry {
                token,
                candidate,
                shown: now,
            });
        }
        json!({"nearby":1, "devices":rows})
    }

    fn take(
        &mut self,
        token: &str,
        live: Vec<Candidate>,
        now: Instant,
    ) -> Option<(PairedDevice, String, u16)> {
        let index = self.0.iter().position(|entry| entry.token == token)?;
        let entry = self.0.swap_remove(index);
        if now.saturating_duration_since(entry.shown) >= AGENT_TTL
            || !entry.candidate.dialable()
            || !live.contains(&entry.candidate)
        {
            return None;
        }
        let target = entry.candidate;
        // Always use normal manual approval, bound to exactly this identity.
        // Never send saved pairing material to an address supplied by a beacon.
        let device = PairedDevice {
            device_id: target.id,
            device_name: target.name,
            device_type: target.kind,
            ..Default::default()
        };
        Some((device, target.address, target.port))
    }
}

#[derive(Clone)]
pub struct Nearby {
    registry: SharedDiscovery,
    store: SharedStore,
    peers: SharedPeers,
    catalog: Arc<Mutex<Catalog>>,
    pub search: Arc<tokio::sync::Notify>,
}

impl Nearby {
    pub fn new(registry: SharedDiscovery, store: SharedStore, peers: SharedPeers) -> Self {
        Self {
            registry,
            store,
            peers,
            catalog: Default::default(),
            search: Default::default(),
        }
    }

    async fn live(&self) -> Vec<Candidate> {
        let store = self.store.read().await;
        self.registry
            .read()
            .await
            .snapshot_agents(Instant::now())
            .into_iter()
            .filter(|agent| !self.peers.contains(&agent.device_id))
            .filter_map(|agent| Candidate::new(agent, &store))
            .collect()
    }

    pub async fn listing(&self, search: bool) -> String {
        if search {
            self.search.notify_one();
        }
        let live = self.live().await;
        let value = self.catalog.lock().unwrap().list(live, Instant::now());
        format!("{value}\n")
    }

    pub async fn target(&self, token: &str) -> Option<(PairedDevice, String, u16)> {
        if token.len() != 32 || !token.bytes().all(|b| b.is_ascii_hexdigit()) {
            return None;
        }
        let live = self.live().await;
        self.catalog.lock().ok()?.take(token, live, Instant::now())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::discovery::DiscoveryRegistry;

    fn agent(id: &str, address: &str) -> DiscoveredAgent {
        DiscoveredAgent {
            device_id: id.into(),
            device_name: "\u{202e}平板 1".into(),
            model_id: "model".into(),
            ip: address.into(),
            port: 10152,
            ble_mac: "00:11:22:33:44:55".into(),
            account_digest: "A0B1C2".into(),
            device_type: 10,
            source: "lansdp".into(),
            paired: true,
            rssi: -70,
        }
    }

    #[test]
    fn exposes_only_short_lived_display_data_and_binds_the_selected_address() {
        let store = PairedDeviceStore::default();
        let candidate = |ip| Candidate::new(agent("DDEEFF001122", ip), &store).unwrap();
        let mut catalog = Catalog::default();
        let now = Instant::now();
        let ip = "192.0.2.7";
        let listing = catalog.list(vec![candidate(ip)], now);
        let row = &listing["devices"][0];
        let token = row["token"].as_str().unwrap();
        assert_eq!(
            row,
            &json!({"token":token,"name":"平板 1","tablet":true,"paired":false,"lan":true})
        );
        assert_eq!(catalog.list(vec![candidate(ip)], now), listing);
        assert!(catalog
            .take(token, vec![candidate("192.0.2.8")], now)
            .is_none());
        assert!(catalog.take(token, vec![candidate(ip)], now).is_none());
        let listing = catalog.list(vec![candidate(ip)], now);
        let token = listing["devices"][0]["token"].as_str().unwrap();
        assert!(catalog
            .take(token, vec![candidate(ip)], now + AGENT_TTL)
            .is_none());
        assert!(crate::is_anonymous_lan_query(
            std::str::from_utf8(QUERY).unwrap()
        ));
    }

    #[test]
    fn names_and_pairing_status_come_from_local_store_and_ble_cannot_dial() {
        let mut store = PairedDeviceStore::default();
        let mut phone = agent("AA1122334455", "192.0.2.3");
        let mut desktop = agent("AA1122334456", "192.0.2.8");
        desktop.device_type = 6;
        assert!(Candidate::new(desktop, &store).is_none());
        phone.source = "paired_probe".into();
        assert!(Candidate::new(phone.clone(), &store).is_none());
        store.devices.insert(
            phone.device_id.clone(),
            PairedDevice {
                device_name: "本机名称".into(),
                device_type: 8,
                ksc_hex: "saved".into(),
                ..Default::default()
            },
        );
        let mut catalog = Catalog::default();
        let now = Instant::now();
        let items = || {
            vec![
                Candidate::new(agent("AA1122334456", ""), &store).unwrap(),
                Candidate::new(phone.clone(), &store).unwrap(),
            ]
        };
        let rows = catalog.list(items(), now);
        let rows = rows["devices"].as_array().unwrap();
        assert_eq!(rows[0]["name"], "本机名称");
        assert_eq!(rows[0]["tablet"], false);
        assert_eq!(rows[0]["paired"], true);
        assert_eq!(rows[1]["lan"], false);
        assert!(catalog
            .take(rows[1]["token"].as_str().unwrap(), items(), now)
            .is_none());
        let (target, ip, port) = catalog
            .take(rows[0]["token"].as_str().unwrap(), items(), now)
            .unwrap();
        assert_eq!(target.device_id, phone.device_id);
        assert_eq!(ip, phone.ip);
        assert_eq!(port, phone.port);
        assert!(target.ksc_hex.is_empty() && target.ksc_alias_hex.is_empty());
    }

    #[tokio::test]
    async fn refresh_is_explicit_and_a_lost_device_cannot_be_connected() {
        let dir = std::env::temp_dir().join(format!("oppo-nearby-{}", rand::random::<u64>()));
        let registry: SharedDiscovery =
            Arc::new(tokio::sync::RwLock::new(DiscoveryRegistry::new()));
        let nearby = Nearby::new(
            registry.clone(),
            Default::default(),
            crate::peers::Peers::new(dir.clone()),
        );
        let id = "AABBDD889900";
        registry
            .write()
            .await
            .upsert(agent(id, "192.0.2.22"), Instant::now());
        let listing: Value = serde_json::from_str(&nearby.listing(true).await).unwrap();
        let token = listing["devices"][0]["token"].as_str().unwrap();
        tokio::time::timeout(
            std::time::Duration::from_millis(100),
            nearby.search.notified(),
        )
        .await
        .unwrap();
        registry.write().await.remove_device(id);
        assert!(nearby.target(token).await.is_none());
        assert_eq!(
            serde_json::from_str::<Value>(&nearby.listing(false).await).unwrap()["devices"],
            json!([])
        );
        std::fs::remove_dir_all(dir).unwrap();
    }
}
