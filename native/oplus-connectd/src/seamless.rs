//! Same-account automatic-connection policy, separate from account authentication.
//!
//! A discovery digest is only a candidate filter. `try_auto` additionally requires
//! the current account's provisioned OOB authentication context; this module never
//! substitutes a paired-device record or a UKEY2 handshake for that context.

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use std::fs::{self, OpenOptions};
use std::io::{self, Write};
use std::net::IpAddr;
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tokio::sync::watch;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Direction {
    Inbound,
    Outbound,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BlockReason {
    UserDisabled,
    TemporarilyPaused,
    AccountNotReady,
    DifferentAccount,
    NetworkOffline,
    ScreenLocked,
    UiInactive,
    AlreadyConnected,
    ConnectionInProgress,
    ManuallyDisconnected,
    RetryBackoff,
    InvalidTarget,
    ClockUnavailable,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct DisconnectEntry {
    day: String,
    sticky: bool,
}

type Blacklist = HashMap<String, HashMap<String, DisconnectEntry>>;

struct Failure {
    count: u32,
    next_allowed: Instant,
}

struct Attempt {
    ticket: u64,
    automatic: bool,
    _direction: Direction,
    cancelled: watch::Sender<bool>,
}

struct State {
    account_scope: Option<String>,
    auth_ready: bool,
    user_enabled: bool,
    discovery_enabled: bool,
    pauses: usize,
    network_online: bool,
    screen_locked: bool,
    ui_active: bool,
    connected: bool,
    failures: HashMap<String, Failure>,
    blacklist: Blacklist,
    next_ticket: u64,
    attempt: Option<Attempt>,
}

impl State {
    fn cancel_pending(&mut self, only_automatic: bool) {
        if self.attempt.as_ref().is_some_and(|attempt| !only_automatic || attempt.automatic) {
            if let Some(attempt) = self.attempt.take() {
                let _ = attempt.cancelled.send(true);
            }
        }
    }

    fn is_blacklisted(&self, device_id: &str, day: &str) -> bool {
        let scope = self.account_scope.as_deref().unwrap_or("signed_out");
        self.blacklist.get(scope).and_then(|devices| devices.get(device_id))
            .is_some_and(|entry| entry.sticky || entry.day == day)
    }
}

/// Shared gate for automatic inbound/outbound and explicit manual connections.
/// Hold a `ConnectionLease` across the complete SCP attempt, and select on its
/// `cancelled()` future so a manual request can interrupt an automatic attempt.
pub struct SenselessPolicy {
    state: Mutex<State>,
    blacklist_path: PathBuf,
    preferences_path: PathBuf,
}

pub struct ConnectionLease {
    policy: Arc<SenselessPolicy>,
    ticket: u64,
    cancelled: watch::Receiver<bool>,
}

pub struct DiscoveryPause {
    policy: Arc<SenselessPolicy>,
}

impl SenselessPolicy {
    pub fn load() -> io::Result<Arc<Self>> {
        Self::from_paths(crate::paths::config_dir().join("senseless_blacklist.json"),
                         crate::paths::preferences_path())
    }

    pub(crate) fn from_paths(blacklist_path: PathBuf, preferences_path: PathBuf) -> io::Result<Arc<Self>> {
        let blacklist = match fs::read(&blacklist_path) {
            Ok(raw) => serde_json::from_slice(&raw).map_err(|error| io::Error::new(io::ErrorKind::InvalidData, error))?,
            Err(error) if error.kind() == io::ErrorKind::NotFound => HashMap::new(),
            Err(error) => return Err(error),
        };
        let user_enabled = read_preference(&preferences_path)?;
        Ok(Arc::new(Self {
            state: Mutex::new(State {
                account_scope: None, auth_ready: false, user_enabled,
                discovery_enabled: true, pauses: 0, network_online: false,
                screen_locked: false, ui_active: false, connected: false,
                failures: HashMap::new(), blacklist, next_ticket: 0, attempt: None,
            }),
            blacklist_path, preferences_path,
        }))
    }

    /// `identity` must be the full account identity (including its domain), not
    /// the three-byte discovery digest. Only a SHA-256 scope is persisted.
    pub fn set_account(&self, identity: Option<&str>, auth_ready: bool) {
        let scope = identity.filter(|identity| !identity.is_empty())
            .map(|identity| hex::encode(Sha256::digest(identity.as_bytes())));
        let mut state = self.state.lock().unwrap();
        if scope != state.account_scope {
            state.cancel_pending(false);
            state.failures.clear();
            state.account_scope = scope;
        } else if !auth_ready {
            state.cancel_pending(true);
        }
        state.auth_ready = auth_ready && state.account_scope.is_some();
    }

    /// Read the UI's existing preference. Temporary pauses never write it.
    pub fn refresh_preferences(&self) -> io::Result<()> {
        let enabled = match read_preference(&self.preferences_path) {
            Ok(enabled) => enabled,
            Err(error) => {
                let mut state = self.state.lock().unwrap();
                state.user_enabled = false;
                state.cancel_pending(true);
                return Err(error);
            }
        };
        let mut state = self.state.lock().unwrap();
        state.user_enabled = enabled;
        if !enabled { state.cancel_pending(true); }
        Ok(())
    }

    pub fn set_discovery_enabled(&self, enabled: bool) {
        let mut state = self.state.lock().unwrap();
        state.discovery_enabled = enabled;
        if !enabled { state.cancel_pending(true); }
    }

    pub fn pause(self: &Arc<Self>) -> DiscoveryPause {
        let mut state = self.state.lock().unwrap();
        state.pauses += 1;
        state.cancel_pending(true);
        DiscoveryPause { policy: self.clone() }
    }

    pub fn set_network_online(&self, online: bool) {
        let mut state = self.state.lock().unwrap();
        state.network_online = online;
        if !online {
            state.failures.clear();
            state.cancel_pending(true);
        }
    }

    pub fn set_screen_locked(&self, locked: bool) {
        let mut state = self.state.lock().unwrap();
        state.screen_locked = locked;
        if locked { state.cancel_pending(true); }
    }

    pub fn set_ui_active(&self, active: bool) {
        let mut state = self.state.lock().unwrap();
        state.ui_active = active;
        if !active { state.cancel_pending(true); }
    }

    /// Read the live bridge count while holding the state lock. Calling this
    /// after every count change prevents a delayed observer from restoring an
    /// obsolete "UI active" state after the final client has disconnected.
    pub fn refresh_ui_active(&self, clients: &AtomicUsize) {
        let mut state = self.state.lock().unwrap();
        state.ui_active = clients.load(Ordering::SeqCst) > 0;
        if !state.ui_active { state.cancel_pending(true); }
    }

    pub fn set_connected(&self, connected: bool) {
        let mut state = self.state.lock().unwrap();
        state.connected = connected;
        if connected { state.cancel_pending(true); }
    }

    /// Background beacons obey the user's setting and the temporary/session
    /// gates, while direct QUERY replies remain available for manual pairing.
    pub fn discovery_allowed(&self) -> bool {
        let state = self.state.lock().unwrap();
        state.user_enabled && state.discovery_enabled && state.pauses == 0
            && state.network_online && !state.screen_locked && state.ui_active
            && !state.connected
    }

    pub fn try_auto(self: &Arc<Self>, device_id: &str, ip: &str, direction: Direction,
                    same_account_candidate: bool) -> Result<ConnectionLease, BlockReason> {
        let day = local_day(SystemTime::now()).map_err(|_| BlockReason::ClockUnavailable)?;
        self.acquire(device_id, ip, direction, true, same_account_candidate, &day, Instant::now())
    }

    /// A user request overrides today's blacklist and cancels an automatic
    /// attempt. It does not permanently change the automatic-connect setting.
    pub fn try_manual(self: &Arc<Self>, device_id: &str, ip: &str, direction: Direction)
        -> Result<ConnectionLease, BlockReason> {
        self.acquire(device_id, ip, direction, false, false, "", Instant::now())
    }

    fn acquire(self: &Arc<Self>, device_id: &str, ip: &str, direction: Direction,
               automatic: bool, same_account_candidate: bool, day: &str, now: Instant)
        -> Result<ConnectionLease, BlockReason> {
        let device_id = device_id.trim().to_uppercase();
        let address: IpAddr = ip.parse().map_err(|_| BlockReason::InvalidTarget)?;
        if automatic && (!valid_device_id(&device_id) || !is_lan_address(address)) {
            return Err(BlockReason::InvalidTarget);
        }
        let mut state = self.state.lock().unwrap();
        if state.connected { return Err(BlockReason::AlreadyConnected); }
        if automatic {
            if !state.user_enabled { return Err(BlockReason::UserDisabled); }
            if !state.discovery_enabled || state.pauses > 0 { return Err(BlockReason::TemporarilyPaused); }
            if !state.auth_ready { return Err(BlockReason::AccountNotReady); }
            if !same_account_candidate { return Err(BlockReason::DifferentAccount); }
            if !state.network_online { return Err(BlockReason::NetworkOffline); }
            if state.screen_locked { return Err(BlockReason::ScreenLocked); }
            if !state.ui_active { return Err(BlockReason::UiInactive); }
            if state.is_blacklisted(&device_id, day) { return Err(BlockReason::ManuallyDisconnected); }
            if state.failures.get(&device_id).is_some_and(|failure| now < failure.next_allowed) {
                return Err(BlockReason::RetryBackoff);
            }
        } else {
            state.cancel_pending(true);
        }
        if state.attempt.is_some() { return Err(BlockReason::ConnectionInProgress); }
        state.next_ticket = state.next_ticket.wrapping_add(1);
        let ticket = state.next_ticket;
        let (sender, receiver) = watch::channel(false);
        state.attempt = Some(Attempt { ticket, automatic, _direction: direction, cancelled: sender });
        Ok(ConnectionLease { policy: self.clone(), ticket, cancelled: receiver })
    }

    pub fn manual_disconnect(&self, device_id: &str, sticky: bool) -> io::Result<()> {
        self.manual_disconnect_on_day(device_id, sticky, &local_day(SystemTime::now())?)
    }

    fn manual_disconnect_on_day(&self, device_id: &str, sticky: bool, day: &str) -> io::Result<()> {
        let device_id = device_id.trim().to_uppercase();
        if !valid_device_id(&device_id) {
            return Err(io::Error::new(io::ErrorKind::InvalidInput, "invalid protocol device ID"));
        }
        let mut state = self.state.lock().unwrap();
        let scope = state.account_scope.as_deref().unwrap_or("signed_out").to_string();
        state.blacklist.entry(scope).or_default().insert(device_id, DisconnectEntry { day: day.to_string(), sticky });
        state.cancel_pending(true);
        save_blacklist(&self.blacklist_path, &state.blacklist)
    }

    pub fn blocked_today(&self, device_id: &str) -> bool {
        let Ok(day) = local_day(SystemTime::now()) else { return true; };
        self.state.lock().unwrap().is_blacklisted(&device_id.trim().to_uppercase(), &day)
    }

    /// The current-version Windows backoff is 5 * 2^n seconds, capped at 3600.
    /// Monotonic deadlines keep clock correction from causing a reconnect storm.
    pub fn record_failure(&self, device_id: &str) -> Duration {
        self.record_failure_at(device_id, Instant::now())
    }

    fn record_failure_at(&self, device_id: &str, now: Instant) -> Duration {
        let mut state = self.state.lock().unwrap();
        let failure = state.failures.entry(device_id.trim().to_uppercase())
            .or_insert(Failure { count: 0, next_allowed: now });
        let delay = Duration::from_secs((5u64 << failure.count.min(10)).min(3600));
        failure.count = failure.count.saturating_add(1);
        failure.next_allowed = now + delay;
        delay
    }

    /// Call only after the actual authenticated connection succeeds. Explicit
    /// reconnection also removes its manual-disconnect suppression.
    pub fn note_success(&self, device_id: &str, manual: bool) -> io::Result<()> {
        let mut state = self.state.lock().unwrap();
        let device_id = device_id.trim().to_uppercase();
        state.failures.remove(&device_id);
        if manual {
            let scope = state.account_scope.as_deref().unwrap_or("signed_out").to_string();
            if state.blacklist.get_mut(&scope).and_then(|devices| devices.remove(&device_id)).is_some() {
                save_blacklist(&self.blacklist_path, &state.blacklist)?;
            }
        }
        Ok(())
    }
}

impl ConnectionLease {
    pub fn is_current(&self) -> bool {
        !*self.cancelled.borrow() && self.policy.state.lock().unwrap().attempt
            .as_ref().is_some_and(|attempt| attempt.ticket == self.ticket)
    }

    pub async fn cancelled(&mut self) {
        while !*self.cancelled.borrow_and_update() {
            if self.cancelled.changed().await.is_err() { break; }
        }
    }
}

impl Drop for ConnectionLease {
    fn drop(&mut self) {
        let mut state = self.policy.state.lock().unwrap();
        if state.attempt.as_ref().is_some_and(|attempt| attempt.ticket == self.ticket) {
            state.attempt = None;
        }
    }
}

impl Drop for DiscoveryPause {
    fn drop(&mut self) {
        let mut state = self.policy.state.lock().unwrap();
        state.pauses = state.pauses.saturating_sub(1);
    }
}

fn valid_device_id(device_id: &str) -> bool {
    device_id.len() == 12 && device_id.bytes().all(|byte| byte.is_ascii_hexdigit())
}

fn is_lan_address(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(ip) => ip.is_private() || ip.is_link_local(),
        IpAddr::V6(ip) => ip.is_unique_local() || ip.is_unicast_link_local(),
    }
}

fn read_preference(path: &Path) -> io::Result<bool> {
    let raw = match fs::read(path) {
        Ok(raw) => raw,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(true),
        Err(error) => return Err(error),
    };
    let value: serde_json::Value = serde_json::from_slice(&raw)
        .map_err(|error| io::Error::new(io::ErrorKind::InvalidData, error))?;
    Ok(value.get("Automaticdeviceconnection").and_then(serde_json::Value::as_bool).unwrap_or(true))
}

fn local_day(time: SystemTime) -> io::Result<String> {
    let seconds: libc::time_t = time.duration_since(UNIX_EPOCH)
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "clock before Unix epoch"))?
        .as_secs().try_into().map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "clock out of range"))?;
    let mut local = std::mem::MaybeUninit::<libc::tm>::uninit();
    // `localtime_r` writes to our exclusively owned buffer and applies the host's
    // local timezone and DST rules. No environment/timezone setting is changed.
    if unsafe { libc::localtime_r(&seconds, local.as_mut_ptr()) }.is_null() {
        return Err(io::Error::other("local calendar unavailable"));
    }
    let local = unsafe { local.assume_init() };
    Ok(format!("{:04}-{:02}-{:02}", local.tm_year + 1900, local.tm_mon + 1, local.tm_mday))
}

fn save_blacklist(path: &Path, blacklist: &Blacklist) -> io::Result<()> {
    let parent = path.parent().ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "blacklist needs a parent directory"))?;
    fs::create_dir_all(parent)?;
    fs::set_permissions(parent, fs::Permissions::from_mode(0o700))?;
    let temporary = parent.join(format!(".senseless-blacklist-{}-{:016x}.tmp", std::process::id(), rand::random::<u64>()));
    let result = (|| {
        let mut file = OpenOptions::new().write(true).create_new(true).mode(0o600).open(&temporary)?;
        file.write_all(&serde_json::to_vec(blacklist)?)?;
        file.sync_all()?;
        fs::rename(&temporary, path)
    })();
    if result.is_err() { let _ = fs::remove_file(temporary); }
    result
}

#[cfg(test)]
mod tests {
    use super::*;

    const DEVICE: &str = "04810748FDFF";
    const DAY: &str = "2026-12-26";

    struct Fixture { dir: PathBuf, policy: Arc<SenselessPolicy> }
    impl Fixture {
        fn new(enabled: bool) -> Self {
            let dir = std::env::temp_dir().join(format!("oppo-seamless-policy-{}-{:016x}", std::process::id(), rand::random::<u64>()));
            fs::create_dir_all(&dir).unwrap();
            fs::write(dir.join("config.json"), serde_json::json!({"Automaticdeviceconnection": enabled}).to_string()).unwrap();
            let policy = SenselessPolicy::from_paths(dir.join("blacklist.json"), dir.join("config.json")).unwrap();
            policy.set_account(Some("oppo.cn:test-account-a"), true);
            policy.set_network_online(true);
            policy.set_ui_active(true);
            Self { dir, policy }
        }
        fn auto(&self, day: &str, now: Instant) -> Result<ConnectionLease, BlockReason> {
            self.policy.acquire(DEVICE, "192.168.1.20", Direction::Outbound, true, true, day, now)
        }
    }
    impl Drop for Fixture { fn drop(&mut self) { let _ = fs::remove_dir_all(&self.dir); } }

    #[test]
    fn temporary_pause_does_not_overwrite_user_preference() {
        let fixture = Fixture::new(false);
        let before = fs::read(fixture.dir.join("config.json")).unwrap();
        let pause = fixture.policy.pause();
        drop(pause);
        fixture.policy.set_discovery_enabled(false);
        fixture.policy.set_discovery_enabled(true);
        assert!(matches!(fixture.auto(DAY, Instant::now()), Err(BlockReason::UserDisabled)));
        assert_eq!(fs::read(fixture.dir.join("config.json")).unwrap(), before);
        fs::write(fixture.dir.join("config.json"), r#"{"Automaticdeviceconnection":true}"#).unwrap();
        fixture.policy.refresh_preferences().unwrap();
        let pause1 = fixture.policy.pause();
        let pause2 = fixture.policy.pause();
        drop(pause1);
        assert!(matches!(fixture.auto(DAY, Instant::now()), Err(BlockReason::TemporarilyPaused)));
        drop(pause2);
        assert!(fixture.auto(DAY, Instant::now()).is_ok());
    }

    #[test]
    fn automatic_connection_requires_account_candidate_and_provisioned_auth() {
        let fixture = Fixture::new(true);
        assert!(matches!(fixture.policy.acquire(DEVICE, "192.168.1.20", Direction::Outbound, true, false, DAY, Instant::now()), Err(BlockReason::DifferentAccount)));
        fixture.policy.set_account(Some("oppo.cn:test-account-a"), false);
        assert!(matches!(fixture.auto(DAY, Instant::now()), Err(BlockReason::AccountNotReady)));
        assert!(fixture.policy.try_manual(DEVICE, "192.168.1.20", Direction::Outbound).is_ok());
        fixture.policy.set_account(None, true);
        assert!(matches!(fixture.auto(DAY, Instant::now()), Err(BlockReason::AccountNotReady)));
    }

    #[test]
    fn per_device_backoff_is_exact_capped_and_reset_by_network_loss() {
        let fixture = Fixture::new(true);
        let now = Instant::now();
        for seconds in [5, 10, 20, 40, 80, 160, 320, 640, 1280, 2560, 3600, 3600] {
            assert_eq!(fixture.policy.record_failure_at(DEVICE, now), Duration::from_secs(seconds));
        }
        assert!(matches!(fixture.auto(DAY, now + Duration::from_secs(3599)), Err(BlockReason::RetryBackoff)));
        assert!(fixture.auto(DAY, now + Duration::from_secs(3600)).is_ok());
        assert!(fixture.policy.try_auto("04810748FDFA", "192.168.1.21", Direction::Outbound, true).is_ok());
        fixture.policy.set_network_online(false);
        assert!(matches!(fixture.auto(DAY, now), Err(BlockReason::NetworkOffline)));
        fixture.policy.set_network_online(true);
        assert!(fixture.auto(DAY, now).is_ok());
        assert_eq!(fixture.policy.record_failure_at(DEVICE, now), Duration::from_secs(5));
        fixture.policy.note_success(DEVICE, false).unwrap();
        assert_eq!(fixture.policy.record_failure_at(DEVICE, now), Duration::from_secs(5));
    }

    #[test]
    fn manual_disconnect_expires_at_local_calendar_day_change_and_survives_restart() {
        let fixture = Fixture::new(true);
        fixture.policy.manual_disconnect_on_day(DEVICE, false, DAY).unwrap();
        assert!(matches!(fixture.auto(DAY, Instant::now()), Err(BlockReason::ManuallyDisconnected)));
        // Midnight may be less than one second away; the contract is a calendar
        // day, not a fixed 24-hour duration from the disconnect.
        assert!(fixture.auto("2026-12-27", Instant::now()).is_ok());
        let reloaded = SenselessPolicy::from_paths(fixture.dir.join("blacklist.json"), fixture.dir.join("config.json")).unwrap();
        reloaded.set_account(Some("oppo.cn:test-account-a"), true);
        assert!(reloaded.state.lock().unwrap().is_blacklisted(DEVICE, DAY));
        let raw = fs::read_to_string(fixture.dir.join("blacklist.json")).unwrap();
        assert!(!raw.contains("test-account-a"));
        assert_eq!(fs::metadata(fixture.dir.join("blacklist.json")).unwrap().permissions().mode() & 0o777, 0o600);
        fixture.policy.manual_disconnect_on_day(DEVICE, true, DAY).unwrap();
        assert!(matches!(fixture.auto("2027-01-01", Instant::now()), Err(BlockReason::ManuallyDisconnected)));
        fixture.policy.note_success(DEVICE, true).unwrap();
        assert!(fixture.auto(DAY, Instant::now()).is_ok());
    }

    #[test]
    fn account_switch_isolates_blacklist_resets_failures_and_invalidates_lease() {
        let fixture = Fixture::new(true);
        let lease = fixture.auto(DAY, Instant::now()).unwrap();
        fixture.policy.set_account(Some("oppo.cn:test-account-b"), true);
        assert!(!lease.is_current());
        fixture.policy.manual_disconnect_on_day(DEVICE, false, DAY).unwrap();
        fixture.policy.record_failure_at(DEVICE, Instant::now());
        fixture.policy.set_account(Some("oppo.cn:test-account-a"), true);
        assert!(fixture.auto(DAY, Instant::now()).is_ok());
        fixture.policy.set_account(Some("oppo.cn:test-account-b"), true);
        assert!(matches!(fixture.auto(DAY, Instant::now()), Err(BlockReason::ManuallyDisconnected)));
    }

    #[tokio::test]
    async fn manual_request_cancels_auto_and_stale_drop_cannot_release_new_attempt() {
        let fixture = Fixture::new(true);
        let mut outgoing = fixture.auto(DAY, Instant::now()).unwrap();
        assert!(matches!(fixture.policy.try_auto(DEVICE, "192.168.1.20", Direction::Inbound, true), Err(BlockReason::ConnectionInProgress)));
        let manual = fixture.policy.try_manual(DEVICE, "192.168.1.20", Direction::Outbound).unwrap();
        tokio::time::timeout(Duration::from_millis(100), outgoing.cancelled()).await.unwrap();
        assert!(!outgoing.is_current());
        drop(outgoing);
        assert!(manual.is_current());
        assert!(matches!(fixture.auto(DAY, Instant::now()), Err(BlockReason::ConnectionInProgress)));
        drop(manual);
        assert!(fixture.auto(DAY, Instant::now()).is_ok());
    }

    #[test]
    fn lock_ui_network_and_connected_state_gate_automatic_attempts() {
        let fixture = Fixture::new(true);
        let lease = fixture.auto(DAY, Instant::now()).unwrap();
        fixture.policy.set_screen_locked(true);
        assert!(!lease.is_current());
        assert!(matches!(fixture.auto(DAY, Instant::now()), Err(BlockReason::ScreenLocked)));
        fixture.policy.set_screen_locked(false);
        fixture.policy.set_ui_active(false);
        assert!(matches!(fixture.auto(DAY, Instant::now()), Err(BlockReason::UiInactive)));
        fixture.policy.set_ui_active(true);
        fixture.policy.set_connected(true);
        assert!(matches!(fixture.auto(DAY, Instant::now()), Err(BlockReason::AlreadyConnected)));
        fixture.policy.set_connected(false);
        assert!(fixture.auto(DAY, Instant::now()).is_ok());
    }

    #[test]
    fn invalid_targets_and_corrupt_persistence_fail_closed() {
        let fixture = Fixture::new(true);
        for (device, ip) in [("garbage", "192.168.1.20"), (DEVICE, "127.0.0.1"), (DEVICE, "8.8.8.8"), (DEVICE, "bad-ip")] {
            assert!(matches!(fixture.policy.try_auto(device, ip, Direction::Outbound, true), Err(BlockReason::InvalidTarget)));
        }
        fs::write(fixture.dir.join("blacklist.json"), b"not json").unwrap();
        assert!(SenselessPolicy::from_paths(fixture.dir.join("blacklist.json"), fixture.dir.join("config.json")).is_err());
        assert!(local_day(UNIX_EPOCH - Duration::from_secs(1)).is_err());
        assert_eq!(local_day(SystemTime::now()).unwrap().len(), 10);
    }
}
