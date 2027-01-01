//! The local OAuth identity and the recovered NDSF discovery digest.
//! A digest filters candidates; only a completed TrustRing/OOB exchange can
//! authenticate a peer. Never derive the local identity from a peer beacon.
use serde::Serialize;
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::io::Write;
use std::os::unix::fs::OpenOptionsExt;
use std::time::{SystemTime, UNIX_EPOCH};

#[derive(Debug, Serialize, PartialEq, Eq)]
pub struct AccountState {
    pub logged_in: bool,
    pub has_identity: bool,
    pub brand: String,
    pub country: String,
    pub same_account_auth_ready: bool,
    pub account_digest: String,
    pub ndsf_auth_validated: bool,
    pub trust_ring_validated: bool,
    pub trust_ring_keys_synced: bool,
    pub auth_status: &'static str,
}

fn state_from_session(session: &Value, now: f64) -> AccountState {
    let logged_in = session.get("token").and_then(Value::as_str).is_some_and(|token| !token.is_empty())
        && session.get("expirationDate").and_then(Value::as_f64).is_some_and(|expires| expires > now + 60.0);
    let digest = discovery_digest(session).filter(|_| logged_in).unwrap_or_default();
    AccountState {
        logged_in,
        has_identity: logged_in && session.get("user").and_then(|user| user.get("ssoId"))
            .and_then(Value::as_str).is_some_and(|id| !id.is_empty()),
        brand: if logged_in { session.get("brand").and_then(Value::as_str).unwrap_or("").to_string() } else { String::new() },
        country: if logged_in { session.get("countryCode").and_then(Value::as_str).unwrap_or("").to_string() } else { String::new() },
        same_account_auth_ready: false,
        account_digest: digest,
        ndsf_auth_validated: false,
        trust_ring_validated: false,
        trust_ring_keys_synced: false,
        auth_status: if logged_in { "ndsf_pending" } else { "signed_out" },
    }
}

fn state_with_ndsf_status(session: &Value, now: f64, ndsf: crate::ndsf::AuthStatus) -> AccountState {
    let mut state = state_from_session(session, now);
    state.ndsf_auth_validated = state.logged_in && state.has_identity && ndsf.validated
        && ndsf.phase == crate::ndsf::Phase::Validated;
    if state.logged_in {
        state.auth_status = if state.has_identity { ndsf.phase.status() } else { "ndsf_invalid_session" };
    }
    state
}

/// SDK 17.100.15's NDSF SHA expansion starts with ASCII `0x00` before the
/// account bytes (0x140ab7325); the three-byte AD uses only that first block.
/// The formatter was checked in an offline PE probe with synthetic data, and
/// the result matched the saved phone beacon for the current Heytap identity.
/// This is deliberately separate from the protocol's full account proof.
fn discovery_digest(session: &Value) -> Option<String> {
    if !session.get("brand")?.as_str()?.eq_ignore_ascii_case("Heytap") {
        return None;
    }
    let id = session.get("user")?.get("ssoId")?.as_str()?;
    if id.is_empty() || id.len() > 256 || id.bytes().any(|byte| byte.is_ascii_control()) {
        return None;
    }
    let mut hash = Sha256::new();
    hash.update(b"0x00");
    hash.update(id.as_bytes());
    Some(hex::encode_upper(&hash.finalize()[..3]))
}

pub fn local_digest() -> Option<String> {
    read_session().as_ref().and_then(discovery_digest)
}

/// Full account namespace, independent of tokens and the 24-bit candidate AD.
/// This opaque local value is used to isolate policy state on account changes.
pub fn identity_scope() -> Option<String> {
    session_scope(&read_session()?)
}

pub(crate) fn session_scope(session: &Value) -> Option<String> {
    let id = session.get("user")?.get("ssoId")?.as_str()?;
    if id.is_empty() { return None; }
    let identity = serde_json::json!([
        session.get("brand").and_then(Value::as_str).unwrap_or("").to_ascii_lowercase(),
        session.get("countryCode").and_then(Value::as_str).unwrap_or("").to_ascii_uppercase(),
        id,
    ]);
    Some(hex::encode(Sha256::digest(identity.to_string().as_bytes())))
}

pub fn auth_ready() -> bool {
    let Some(session) = read_session() else { return false; };
    let instant = now();
    let trust = crate::trustring::status_for_session(&session, instant);
    crate::ndsf::status_for_session(&session, instant).validated && trust.validated && trust.keys_synced
}

fn authenticated_peers() -> &'static std::sync::Mutex<std::collections::HashMap<String, [u8;32]>> {
    static PEERS: std::sync::OnceLock<std::sync::Mutex<std::collections::HashMap<String, [u8;32]>>> = std::sync::OnceLock::new();
    PEERS.get_or_init(|| std::sync::Mutex::new(std::collections::HashMap::new()))
}
pub(crate) fn record_peer_authenticated(session: &Value, device_id: &str) {
    if read_session().as_ref() != Some(session) || device_id.len() != 12 || !device_id.bytes().all(|b|b.is_ascii_hexdigit()) { return; }
    let binding = Sha256::digest(session.to_string().as_bytes()).into();
    let mut peers = authenticated_peers().lock().unwrap_or_else(|e|e.into_inner());
    peers.retain(|_,value| *value == binding);
    if peers.len() >= 256 { peers.clear(); }
    peers.insert(device_id.to_ascii_uppercase(), binding);
}
pub fn peer_authenticated(device_id: &str) -> bool {
    let Some(session) = read_session() else { return false; };
    let binding: [u8;32] = Sha256::digest(session.to_string().as_bytes()).into();
    authenticated_peers().lock().unwrap_or_else(|e|e.into_inner()).get(&device_id.to_ascii_uppercase()) == Some(&binding)
}
pub(crate) fn peer_has_account_binding(device_id: &str) -> bool {
    authenticated_peers().lock().unwrap_or_else(|e|e.into_inner()).contains_key(&device_id.to_ascii_uppercase())
}
pub(crate) fn clear_peer_authenticated(device_id: &str) {
    authenticated_peers().lock().unwrap_or_else(|e|e.into_inner()).remove(&device_id.to_ascii_uppercase());
}

fn now() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|time| time.as_secs_f64()).unwrap_or(0.0)
}

pub fn read_session() -> Option<Value> {
    let raw = std::fs::read(crate::paths::config_dir().join("account_session.json")).ok()?;
    if raw.len() > 128 * 1024 { return None; }
    let value: Value = serde_json::from_slice(&raw).ok()?;
    state_from_session(&value, now()).logged_in.then_some(value)
}

pub fn sync() -> std::io::Result<()> {
    let session = read_session().unwrap_or(Value::Null);
    let instant = now();
    let ndsf = crate::ndsf::status_for_session(&session, instant);
    let state = state_with_ndsf_status(&session, instant, ndsf);
    let mut state = state;
    if state.ndsf_auth_validated {
        let trust = crate::trustring::status_for_session(&session, instant);
        state.trust_ring_validated = trust.validated;
        state.trust_ring_keys_synced = trust.keys_synced;
        state.same_account_auth_ready = trust.validated && trust.keys_synced;
        state.auth_status = trust.phase;
    }
    let path = crate::paths::runtime_file("oplus-connectd-account.json");
    let temporary = path.with_extension("tmp");
    let mut file = std::fs::OpenOptions::new().write(true).create(true).truncate(true)
        .mode(0o600).open(&temporary)?;
    file.write_all(&serde_json::to_vec(&state)?)?;
    file.sync_all()?;
    std::fs::rename(temporary, path)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn valid_oauth_session_exposes_context_without_tokens_or_account_auth_claims() {
        let session = json!({"token":"secret", "expirationDate":2000, "brand":"Heytap", "countryCode":"CN", "user":{"ssoId":"private-id"}});
        let state = state_from_session(&session, 1000.0);
        assert!(state.logged_in && state.has_identity);
        assert!(!state.same_account_auth_ready);
        let serialized = serde_json::to_string(&state).unwrap();
        assert!(!serialized.contains("secret") && !serialized.contains("private-id"));
    }

    #[test]
    fn expired_or_malformed_sessions_do_not_keep_a_logged_in_identity() {
        for session in [Value::Null, json!({"token":"", "expirationDate":2000}), json!({"token":"secret", "expirationDate":1000, "user":{"ssoId":"id"}})] {
            let state = state_from_session(&session, 1000.0);
            assert!(!state.logged_in && !state.has_identity);
            assert!(state.country.is_empty() && state.brand.is_empty());
        }
    }

    #[test]
    fn ndsf_digest_uses_the_recovered_counter_prefix_not_a_peer_value() {
        let session = json!({"brand":"Heytap", "user":{"ssoId":"synthetic-account-id"},
                             "account_digest":"FFFFFF"});
        let expected = hex::encode_upper(&Sha256::digest(b"0x00synthetic-account-id")[..3]);
        assert_eq!(discovery_digest(&session), Some(expected));
        assert_ne!(discovery_digest(&session), Some("FFFFFF".to_string()));
        assert_ne!(discovery_digest(&session), Some(hex::encode_upper(&Sha256::digest(b"synthetic-account-id")[..3])));
        assert!(discovery_digest(&json!({"brand":"OnePlus", "user":{"ssoId":"synthetic"}})).is_none());
        assert!(!auth_ready() && !peer_authenticated("04810748FDFF"));
    }

    #[test]
    fn expired_identity_cannot_keep_advertising_the_account_digest() {
        let session = json!({"token":"secret", "expirationDate":1000,
                             "brand":"Heytap", "user":{"ssoId":"synthetic-account-id"}});
        assert!(state_from_session(&session, 1000.0).account_digest.is_empty());
    }

    #[test]
    fn ndsf_http_validation_does_not_open_trust_ring_or_transport_gates() {
        let session = json!({"token":"synthetic-token", "expirationDate":2000,
            "brand":"Heytap", "countryCode":"CN", "user":{"ssoId":"synthetic-id"}});
        let status = crate::ndsf::AuthStatus { validated: true, phase: crate::ndsf::Phase::Validated };
        let state = state_with_ndsf_status(&session, 1000.0, status);
        assert!(state.ndsf_auth_validated);
        assert_eq!(state.auth_status, "ndsf_validated");
        assert!(!state.same_account_auth_ready && !auth_ready() && !peer_authenticated("synthetic-peer"));
        assert!(!state_with_ndsf_status(&session, 2000.0, status).ndsf_auth_validated);
        let without_identity = json!({"token":"synthetic-token", "expirationDate":2000});
        let state = state_with_ndsf_status(&without_identity, 1000.0, status);
        assert!(!state.ndsf_auth_validated);
        assert_eq!(state.auth_status, "ndsf_invalid_session");
    }
}
