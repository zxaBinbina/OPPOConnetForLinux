//! Local account context from the same official OAuth session used by the UI.
//! This is not an implementation of the phone's OOB/SCP account authentication.
use serde::Serialize;
use serde_json::Value;
use std::time::{SystemTime, UNIX_EPOCH};

#[derive(Debug, Serialize, PartialEq, Eq)]
pub struct AccountState {
    pub logged_in: bool,
    pub has_identity: bool,
    pub brand: String,
    pub country: String,
    pub same_account_auth_ready: bool,
}

fn state_from_session(session: &Value, now: f64) -> AccountState {
    let logged_in = session.get("token").and_then(Value::as_str).is_some_and(|token| !token.is_empty())
        && session.get("expirationDate").and_then(Value::as_f64).is_some_and(|expires| expires > now + 60.0);
    AccountState {
        logged_in,
        has_identity: logged_in && session.get("user").and_then(|user| user.get("ssoId"))
            .and_then(Value::as_str).is_some_and(|id| !id.is_empty()),
        brand: if logged_in { session.get("brand").and_then(Value::as_str).unwrap_or("").to_string() } else { String::new() },
        country: if logged_in { session.get("countryCode").and_then(Value::as_str).unwrap_or("").to_string() } else { String::new() },
        same_account_auth_ready: false,
    }
}

fn now() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|time| time.as_secs_f64()).unwrap_or(0.0)
}

pub fn read_session() -> Option<Value> {
    let raw = std::fs::read(crate::paths::config_dir().join("account_session.json")).ok()?;
    let value: Value = serde_json::from_slice(&raw).ok()?;
    state_from_session(&value, now()).logged_in.then_some(value)
}

pub fn sync() -> std::io::Result<()> {
    let session = read_session().unwrap_or(Value::Null);
    let state = state_from_session(&session, now());
    let path = crate::paths::runtime_file("oplus-connectd-account.json");
    let temporary = path.with_extension("tmp");
    std::fs::write(&temporary, serde_json::to_vec(&state)?)?;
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
}
