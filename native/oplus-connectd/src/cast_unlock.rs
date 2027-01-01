//! A preference for the phone's own trust agent. Only a live same-account
//! connection may opt into it. An ordinary paired device always gets "every".
use crate::{account, discovery, paths};
use serde_json::Value;
use std::{
    fs, io,
    path::{Path, PathBuf},
};

#[derive(Debug, Clone, Copy, Default, Eq, PartialEq)]
pub enum Mode {
    #[default]
    Every,
    Auto,
}

impl Mode {
    pub fn wire(self) -> &'static str {
        match self {
            Self::Every => "every",
            Self::Auto => "auto",
        }
    }

    pub fn request(arg: &str, selection: Option<u64>) -> Option<Self> {
        let (epoch, choice) = arg.split_once(' ')?;
        if epoch.parse::<u64>().ok()? != selection? {
            return None;
        }
        match choice {
            "every" => Some(Self::Every),
            "auto" => Some(Self::Auto),
            _ => None,
        }
    }
}

pub struct Preference {
    path: PathBuf,
    scope: String,
}

fn file(dir: &Path, device_id: &str) -> Option<PathBuf> {
    let id = discovery::normalize_protocol_device_id(device_id)?;
    Some(dir.join("cast-unlock").join(id))
}

impl Preference {
    pub fn verified(id: &str, binding: Option<&Value>) -> Option<Self> {
        let session = binding?;
        if !account::peer_authenticated(id) || account::read_session().as_ref() != Some(session) {
            return None;
        }
        Some(Self {
            path: file(&paths::config_dir(), id)?,
            scope: account::session_scope(session)?,
        })
    }

    pub fn mode(&self) -> Mode {
        if fs::read_to_string(&self.path).as_deref().ok() == Some(self.scope.as_str()) {
            Mode::Auto
        } else {
            Mode::Every
        }
    }

    pub fn save(&self, mode: Mode) -> io::Result<()> {
        match mode {
            Mode::Auto => paths::write_private(&self.path, &self.scope),
            Mode::Every => remove(&self.path),
        }
    }
}

fn remove(path: &Path) -> io::Result<()> {
    match fs::remove_file(path) {
        Err(err) if err.kind() == io::ErrorKind::NotFound => Ok(()),
        result => result,
    }
}

pub fn forget(id: &str) -> io::Result<()> {
    if let Some(path) = file(&paths::config_dir(), id) {
        remove(&path)?;
    }
    Ok(())
}

pub fn current(target: [u8; 6], id: &str, binding: Option<&Value>) -> Mode {
    if !id.eq_ignore_ascii_case(&hex::encode_upper(target)) {
        return Mode::Every;
    }
    Preference::verified(id, binding)
        .map(|p| p.mode())
        .unwrap_or_default()
}

/// The power key is a toggle. Never issue it from a background notification,
/// on an unknown display, or based on a previous phone's state.
#[derive(Default)]
pub struct DisplayState {
    on: Option<bool>,
    locked: Option<bool>,
    covered: bool,
}

impl DisplayState {
    pub fn update(&mut self, on: Option<bool>, locked: Option<bool>) {
        if let Some(value) = on {
            self.on = Some(value);
            if !value {
                self.locked = None;
            }
        }
        if let Some(value) = locked.filter(|v| *v || on != Some(false)) {
            self.locked = Some(value);
        }
    }

    pub fn sync_lock(&mut self, message: &Value) {
        if let Some(value) = message.get("Lock_Cover") {
            self.covered = value != "0";
        }
        if let Some(value) = message.get("Lock_Status") {
            self.locked = Some(value != "0");
        }
    }

    pub fn can_turn_off(&self) -> bool {
        self.interactive()
    }

    pub fn interactive(&self) -> bool {
        self.on == Some(true) && self.locked == Some(false) && !self.covered
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;

    #[test]
    fn screen_off_needs_positive_display_and_lock_state_on_one_phone() {
        let mut state = DisplayState::default();
        assert!(!state.can_turn_off());
        state.update(Some(true), None);
        assert!(!state.can_turn_off());
        state.sync_lock(&serde_json::json!({"Lock_Status":"0"}));
        assert!(state.can_turn_off());
        state.update(Some(false), Some(false));
        state.update(Some(true), None);
        assert!(!state.interactive());
        state.update(None, Some(false));
        assert!(state.interactive());
        state.sync_lock(&serde_json::json!({"Lock_Cover":"1"}));
        state.update(Some(true), Some(false));
        assert!(!state.can_turn_off());
        state.sync_lock(&serde_json::json!({"Lock_Status":"1", "Lock_Cover":"0"}));
        assert!(!state.can_turn_off());
        state.update(Some(false), Some(false));
        assert!(!state.can_turn_off());
        state.update(Some(true), Some(false));
        assert!(state.can_turn_off());
        assert!(!DisplayState::default().can_turn_off());
    }

    #[test]
    fn private_opt_in_is_bound_to_one_device_and_account() {
        let root = std::env::temp_dir().join(format!("cast-opts-{}", rand::random::<u64>()));
        let preference = |device, name| Preference {
            path: file(&root, device).unwrap(),
            scope: account::session_scope(&serde_json::json!({
                "brand":"Heytap", "countryCode":"CN", "user":{"ssoId":name}
            }))
            .unwrap(),
        };
        let id = "02aabbccdd01";
        let owner = preference(id, "first");
        assert_eq!(owner.mode(), Mode::Every);
        owner.save(Mode::Auto).unwrap();
        assert_eq!(owner.mode(), Mode::Auto);
        assert_eq!(
            fs::metadata(&owner.path).unwrap().permissions().mode() & 0o777,
            0o600
        );
        assert_eq!(preference(id, "new").mode(), Mode::Every);
        assert_eq!(preference("02aabbccdd02", "first").mode(), Mode::Every);
        assert_eq!(preference("02AABBCCDD01", "first").mode(), Mode::Auto);
        fs::write(&owner.path, "auto").unwrap();
        assert_eq!(owner.mode(), Mode::Every);
        owner.save(Mode::Every).unwrap();
        owner.save(Mode::Every).unwrap();
        assert!(!owner.path.exists());
        assert!(file(&root, "../bad").is_none());
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn requires_the_current_authenticated_peer_and_selection() {
        assert_eq!(current([2; 6], "020202020202", None), Mode::Every);
        assert_eq!(
            current([2; 6], "020202020202", Some(&serde_json::json!({}))),
            Mode::Every
        );
        assert_eq!(Mode::request("4 auto", Some(4)), Some(Mode::Auto));
        assert_eq!(Mode::request("4 every", Some(4)), Some(Mode::Every));
        assert_eq!(Mode::request("4 auto", Some(7)), None);
        assert_eq!(Mode::request("4 auto", None), None);
        assert_eq!(Mode::request("4 1", Some(4)), None);
    }
}
