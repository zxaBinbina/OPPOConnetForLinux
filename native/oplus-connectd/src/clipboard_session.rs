//! Bind clipboard operations to one unlocked desktop interval. After a
//! lock, device switch or policy change, seed a fresh clipboard baseline.
use super::{local_generation, preferences, Preferences};
use crate::{notifications, SharedPeers};
use std::time::{Duration, SystemTime};
use tokio::sync::Mutex;
use zbus::Connection;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct Permit {
    scope: crate::peers::SyncScope,
    remote: SystemTime,
    revision: u64,
    pub rich: bool,
    pub images: bool,
}

#[derive(Default)]
struct State {
    bus: Option<Connection>,
    latest: Option<Permit>,
    revision: u64,
}

pub(super) struct Session {
    owner: String,
    peers: SharedPeers,
    state: Mutex<State>,
}

impl Session {
    #[cfg(test)]
    pub(super) fn with_test_bus(peers: SharedPeers, owner: String, bus: Connection) -> Self {
        Self {
            owner,
            peers,
            state: Mutex::new(State {
                bus: Some(bus),
                ..Default::default()
            }),
        }
    }

    pub(super) fn new(peers: SharedPeers, owner: String) -> Self {
        Self {
            owner,
            peers,
            state: Default::default(),
        }
    }

    fn scope(&self, cfg: Preferences) -> Option<Permit> {
        if !cfg.enabled {
            return None;
        }
        let (scope, html) = self.peers.clipboard_scope(&self.owner)?;
        Some(Permit {
            scope,
            remote: local_generation()?,
            revision: 0,
            rich: cfg.rich && html,
            images: cfg.images,
        })
    }

    async fn check(&self, cfg: Preferences) -> Option<Permit> {
        let mut state = self.state.lock().await;
        let mut current = self.scope(cfg);
        if current.is_some() {
            if state.bus.is_none() {
                state.bus = tokio::time::timeout(Duration::from_millis(300), Connection::session())
                    .await
                    .ok()
                    .and_then(Result::ok);
            }
            if !notifications::unlocked(state.bus.as_ref()).await {
                current = None;
            } else if current != self.scope(cfg) {
                current = None;
            }
        }
        if current != state.latest {
            state.revision = state.revision.wrapping_add(1);
            state.latest = current;
        }
        current.map(|mut p| {
            p.revision = state.revision;
            p
        })
    }

    pub(super) async fn permit(&self) -> Option<Permit> {
        self.check(preferences()).await
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{device_status::Update, peers::Peers};
    use serde_json::json;
    use std::sync::atomic::Ordering;

    #[tokio::test]
    async fn desktop_lock_device_changes_and_remote_switches_invalidate_existing_items() {
        let Some((_dbus, _server, bus, lock)) = crate::test_desktop::isolated().await else {
            return;
        };
        let dir = std::env::temp_dir().join(format!("oppo-clip-{}", rand::random::<u64>()));
        let peers = Peers::new(dir.clone());
        let a = "02AABBCCDDEE";
        let b = "02BBCCDDEEFF";
        let phone = peers
            .register(a, "192.0.2.2".parse().unwrap(), false)
            .unwrap();
        let tablet = peers
            .register(b, "192.0.2.3".parse().unwrap(), false)
            .unwrap();
        let session = Session::new(peers.clone(), a.into());
        session.state.lock().await.bus = Some(bus);
        let cfg = Preferences {
            enabled: true,
            rich: true,
            images: false,
        };
        let first = session.check(cfg).await.unwrap();
        assert!(first.rich);
        assert_eq!(Some(first), session.check(cfg).await);
        lock.store(true, Ordering::SeqCst);
        assert_eq!(session.check(cfg).await, None);
        lock.store(false, Ordering::SeqCst);
        let second = session.check(cfg).await.unwrap();
        assert_ne!(first, second);
        peers.select(b);
        assert_eq!(session.check(cfg).await, None);
        peers.select(a);
        assert_ne!(session.check(cfg).await.unwrap(), second);
        peers.status(
            a,
            Update {
                switches: Some(json!({"html":false})),
                ..Default::default()
            },
        );
        let plain = session.check(cfg).await.unwrap();
        assert!(!plain.rich);
        peers.status(
            a,
            Update {
                switches: Some(json!({"clipboard":false})),
                ..Default::default()
            },
        );
        assert_eq!(session.check(cfg).await, None);
        peers.status(
            a,
            Update {
                switches: Some(json!({"clipboard":true})),
                ..Default::default()
            },
        );
        assert_ne!(session.check(cfg).await.unwrap(), plain);
        assert!(session
            .check(Preferences {
                enabled: false,
                ..cfg
            })
            .await
            .is_none());
        drop((phone, tablet));
        std::fs::remove_dir_all(dir).unwrap();
    }
}
