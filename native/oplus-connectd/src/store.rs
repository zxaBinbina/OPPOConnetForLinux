use anyhow::Result;
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::path::PathBuf;

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct PairedDevice {
    pub device_id: String,
    pub device_name: String,
    pub model_id: String,
    #[serde(default)]
    pub device_type: u8,
    pub ksc_hex: String,
    pub ksc_alias_hex: String,
    pub last_ip: String,
    #[serde(default)]
    pub last_lan_ip: String,
    #[serde(default)]
    pub account_digest: String,
}

/// Only refresh display metadata from the SCP exchange whose pairing the
/// authenticated OAF connection subsequently confirmed.
#[derive(Clone, Debug)]
pub(crate) struct Mobile {
    pub name: String,
    pub kind: u8,
}

impl Mobile {
    pub fn from_pairing(pairing: Option<&PairedDevice>) -> Self {
        let kind = if pairing.is_some_and(|p| p.device_type == 10) {
            10
        } else {
            8
        };
        let name = pairing
            .map(|p| p.device_name.trim())
            .filter(|s| !s.is_empty() && s.len() <= 256 && !s.chars().any(char::is_control))
            .unwrap_or(if kind == 10 { "Pad" } else { "Phone" })
            .to_owned();
        Self { name, kind }
    }
}

fn is_lan_ip(ip: &str) -> bool {
    !ip.is_empty() && !ip.starts_with("172.31.") && ip != "127.0.0.1"
}

#[derive(Debug, Default, Serialize, Deserialize)]
pub struct PairedDeviceStore {
    pub devices: HashMap<String, PairedDevice>,
    // A negotiated secret becomes a pairing only after the phone completes OAF.
    #[serde(skip)]
    pending: HashMap<String, (std::time::Instant, PairedDevice)>,
}

impl PairedDeviceStore {
    pub fn default_path() -> PathBuf {
        crate::paths::config_dir().join("paired_devices.json")
    }

    pub fn load() -> Self {
        let path = Self::default_path();
        match std::fs::read_to_string(&path) {
            Ok(text) => serde_json::from_str(&text).unwrap_or_default(),
            Err(_) => Self::default(),
        }
    }

    pub fn save(&self) -> Result<()> {
        let path = Self::default_path();
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent)?;
        }
        let json = serde_json::to_string_pretty(self)?;
        crate::paths::write_private(&path, &json)?;
        Ok(())
    }

    pub fn stage(&mut self, dev: PairedDevice) {
        self.pending
            .retain(|_, (expires, _)| *expires > std::time::Instant::now());
        self.pending.insert(
            dev.device_id.clone(),
            (
                std::time::Instant::now() + std::time::Duration::from_secs(60),
                dev,
            ),
        );
    }

    pub fn confirm(&mut self, id: &str) -> Result<()> {
        if let Some((expires, dev)) = self.pending.remove(id) {
            if expires > std::time::Instant::now() {
                return self.upsert(dev);
            }
        }
        anyhow::ensure!(self.devices.contains_key(id), "unknown pairing");
        Ok(())
    }

    pub fn forget(&mut self, id: &str) -> Result<()> {
        self.pending.remove(id);
        if let Some(device) = self.devices.remove(id) {
            if let Err(error) = self.save() {
                self.devices.insert(id.to_string(), device);
                return Err(error);
            }
        }
        Ok(())
    }

    fn upsert(&mut self, mut dev: PairedDevice) -> Result<()> {
        if let Some(existing) = self.devices.get(&dev.device_id) {
            if dev.device_name.is_empty() {
                dev.device_name = existing.device_name.clone();
            }
            if dev.model_id.is_empty() {
                dev.model_id = existing.model_id.clone();
            }
            if !matches!(dev.device_type, 8 | 10) {
                dev.device_type = existing.device_type;
            }
            if dev.account_digest.is_empty() {
                dev.account_digest = existing.account_digest.clone();
            }
            if dev.last_lan_ip.is_empty() {
                dev.last_lan_ip = existing.last_lan_ip.clone();
            }
        }
        if is_lan_ip(&dev.last_ip) {
            dev.last_lan_ip = dev.last_ip.clone();
        }
        let id = dev.device_id.clone();
        let old = self.devices.insert(id.clone(), dev);
        if let Err(error) = self.save() {
            self.devices.remove(&id);
            if let Some(old) = old {
                self.devices.insert(id, old);
            }
            return Err(error);
        }
        Ok(())
    }

    pub fn update_lan_hint(
        &mut self,
        device_id: &str,
        ip: &str,
        account_digest: &str,
    ) -> Result<()> {
        let upper = device_id.to_uppercase();
        if let Some(dev) = self.devices.get_mut(&upper) {
            let mut changed = false;
            if !ip.is_empty() && dev.last_ip != ip {
                dev.last_ip = ip.to_string();
                changed = true;
            }
            if is_lan_ip(ip) && dev.last_lan_ip != ip {
                dev.last_lan_ip = ip.to_string();
                changed = true;
            }
            if !account_digest.is_empty() && dev.account_digest != account_digest {
                dev.account_digest = account_digest.to_string();
                changed = true;
            }
            if changed {
                self.save()?;
            }
        }
        Ok(())
    }

    pub fn find_ksc_by_device_id(&self, device_id_hex: &str) -> Option<Vec<u8>> {
        let upper = device_id_hex.to_uppercase();
        self.pending
            .get(&upper)
            .filter(|(expires, _)| *expires > std::time::Instant::now())
            .map(|(_, dev)| dev)
            .or_else(|| self.devices.get(&upper))
            .or_else(|| self.devices.get(device_id_hex))
            .and_then(|d| hex::decode(&d.ksc_hex).ok())
    }
}
