//! A phone can revoke one kind of desktop integration and enable it again
//! without disconnecting. No old worker, reply or screenshot may cross that
//! interval. Device selection and snapshot writes share the same lock.
use super::{Peers, State};
use serde_json::{json, Value};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum SyncKind {
    Notifications,
    NewFiles,
    Handoff,
    Clipboard,
}

impl SyncKind {
    fn snapshot(self) -> Option<&'static str> {
        match self {
            Self::Notifications => Some("oplus-connectd-notifs.json"),
            Self::NewFiles => Some(crate::material_flow::SNAPSHOT),
            Self::Handoff => Some(crate::handoff::SNAPSHOT),
            Self::Clipboard => None,
        }
    }

    fn allowed(self, switches: &Value) -> bool {
        match self {
            Self::Notifications => {
                switches["notifications"] != false && switches["interactive"] != false
            }
            Self::NewFiles => switches["new"] != false,
            Self::Handoff => switches["handoff"] != false,
            Self::Clipboard => switches["clipboard"] != false,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct SyncScope {
    pub selection: u64,
    kind: SyncKind,
    generation: u64,
}

impl State {
    fn scope(&self, id: &str, kind: SyncKind) -> Option<SyncScope> {
        let phone = self.devices.first().filter(|p| p["device_id"] == id)?;
        kind.allowed(&phone["phone_switches"]).then_some(SyncScope {
            selection: self.epoch,
            kind,
            generation: self.sync_generations[kind as usize],
        })
    }
}

impl Peers {
    pub(crate) fn sync_scope(&self, id: &str, kind: SyncKind) -> Option<SyncScope> {
        self.lock().scope(id, kind)
    }

    pub(crate) fn clipboard_scope(&self, id: &str) -> Option<(SyncScope, bool)> {
        let state = self.lock();
        let scope = state.scope(id, SyncKind::Clipboard)?;
        Some((scope, state.devices[0]["phone_switches"]["html"] != false))
    }

    pub(crate) fn sync_snapshot(&self, id: &str, scope: SyncScope, rows: &Value) {
        let state = self.lock();
        if state.scope(id, scope.kind) == Some(scope) {
            if let Some(file) = scope.kind.snapshot() {
                self.write(file, rows);
            }
        }
    }

    pub(super) fn expire_sync(&self, state: &mut State, before: &Value) {
        let now = &state.devices[0]["phone_switches"];
        for kind in [
            SyncKind::Notifications,
            SyncKind::NewFiles,
            SyncKind::Handoff,
            SyncKind::Clipboard,
        ] {
            let revoked = kind.allowed(before) && !kind.allowed(now);
            let lost_html =
                kind == SyncKind::Clipboard && before["html"] != false && now["html"] == false;
            if revoked || lost_html {
                let n = &mut state.sync_generations[kind as usize];
                *n = n.wrapping_add(1);
                if let Some(file) = kind.snapshot() {
                    self.write(file, &json!([]));
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::device_status::Update;

    #[test]
    fn revocation_invalidates_only_the_relevant_foreground_generation() {
        let dir = std::env::temp_dir().join(format!("sync-scope-{}", rand::random::<u64>()));
        let peers = Peers::new(dir.clone());
        let a = "02AABBCCDDEE";
        let b = "021122334455";
        let first = peers
            .register(a, "192.0.2.5".parse().unwrap(), false)
            .unwrap();
        let second = peers
            .register(b, "192.0.2.6".parse().unwrap(), false)
            .unwrap();
        let set = |id: &str, switches| {
            peers.status(
                id,
                Update {
                    switches: Some(switches),
                    ..Default::default()
                },
            )
        };
        let scope = |kind| peers.sync_scope(a, kind).unwrap();
        let read = |kind: SyncKind| {
            serde_json::from_slice::<Value>(
                &std::fs::read(dir.join(kind.snapshot().unwrap())).unwrap(),
            )
            .unwrap()
        };
        let selection = peers.selected(a).unwrap();
        for (kind, key) in [
            (SyncKind::NewFiles, "new"),
            (SyncKind::Notifications, "notifications"),
            (SyncKind::Handoff, "handoff"),
            (SyncKind::Notifications, "interactive"),
        ] {
            let original = scope(kind);
            let clip = peers.clipboard_scope(a);
            peers.sync_snapshot(a, original, &json!(["old"]));
            set(b, json!({key:false}));
            assert_eq!(read(kind), json!(["old"]));
            assert_eq!(scope(kind), original);
            set(a, json!({key:false}));
            assert_eq!(read(kind), json!([]));
            assert_eq!(peers.sync_scope(a, kind), None);
            assert_eq!(peers.selected(a), Some(selection));
            assert_eq!(peers.clipboard_scope(a), clip);
            peers.sync_snapshot(a, original, &json!(["raced"]));
            assert_eq!(read(kind), json!([]));
            if key == "interactive" {
                set(a, json!({"notifications":false}));
                assert!(!peers.can_request_sync(a, selection, "notifications"));
                set(a, json!({"notifications":true}));
            }
            set(a, json!({key:true}));
            let fresh = scope(kind);
            assert_ne!(fresh, original);
            peers.sync_snapshot(a, fresh, &json!(["current"]));
            peers.sync_snapshot(a, original, &json!(["stale"]));
            assert_eq!(read(kind), json!(["current"]));
        }
        let notice = scope(SyncKind::Notifications);
        for key in ["clipboard", "html"] {
            let original = peers.clipboard_scope(a);
            set(a, json!({key:false}));
            set(a, json!({key:true}));
            assert_ne!(peers.clipboard_scope(a), original);
            assert_eq!(scope(SyncKind::Notifications), notice);
        }
        assert!(peers.select(b));
        assert!(peers.select(a));
        assert_ne!(scope(SyncKind::Notifications), notice);
        drop((first, second));
        std::fs::remove_dir_all(dir).unwrap();
    }
}
