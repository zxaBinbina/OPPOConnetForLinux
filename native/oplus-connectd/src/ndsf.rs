//! The verified Heytap/CN OAuth check, separate from TrustRing/OOB readiness.
//! Credentials remain in memory and the request body; public status contains
//! only phases. A private cache is bound to the complete current session.
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::fmt;
use std::io::{Read, Write};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::Path;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

const ENDPOINT: &str = "https://crypto-dsf-cn.allawntech.com/auth/accessToken";
const SESSION_MARGIN_MS: u64 = 60_000;
const CACHE_TTL_MS: u64 = 15 * 60_000;
const INITIAL_BACKOFF_MS: u64 = 5_000;
const MAX_BACKOFF_MS: u64 = 5 * 60_000;
const MAX_TOKEN_BYTES: usize = 16 * 1024;
const MAX_RESPONSE_BYTES: usize = 16 * 1024;
const MAX_STATE_BYTES: u64 = 8 * 1024;
const REQUEST_TIMEOUT: Duration = Duration::from_secs(10);
const POLL_INTERVAL: Duration = Duration::from_secs(2);
const STATE_VERSION: u8 = 1;

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Phase {
    SignedOut,
    Pending,
    Verifying,
    Validated,
    Rejected,
    UnsupportedProfile,
    InvalidSession,
    SessionExpired,
    NetworkError,
    Timeout,
    HttpError,
    InvalidResponse,
    ClientUnavailable,
    ClockUnavailable,
}

impl Phase {
    pub fn status(self) -> &'static str {
        match self {
            Self::SignedOut => "signed_out",
            Self::Pending => "ndsf_pending",
            Self::Verifying => "ndsf_verifying",
            Self::Validated => "ndsf_validated",
            Self::Rejected => "ndsf_rejected",
            Self::UnsupportedProfile => "ndsf_unsupported_profile",
            Self::InvalidSession => "ndsf_invalid_session",
            Self::SessionExpired => "ndsf_session_expired",
            Self::NetworkError => "ndsf_network_error",
            Self::Timeout => "ndsf_timeout",
            Self::HttpError => "ndsf_http_error",
            Self::InvalidResponse => "ndsf_invalid_response",
            Self::ClientUnavailable => "ndsf_client_unavailable",
            Self::ClockUnavailable => "ndsf_clock_unavailable",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct AuthStatus {
    pub validated: bool,
    pub phase: Phase,
}

#[derive(Clone, Deserialize, Serialize, PartialEq, Eq)]
struct Fingerprint(String);

impl fmt::Debug for Fingerprint {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("<session fingerprint>")
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Profile {
    HeytapCn,
    Unsupported,
}

fn production_domain(brand: &str) -> Option<&'static str> {
    if brand.eq_ignore_ascii_case("Heytap") {
        Some("pcassistant-account-gl.oppo.com")
    } else if brand.eq_ignore_ascii_case("OnePlus") {
        Some("pcassistant-opacc-gl.oppo.com")
    } else {
        None
    }
}

struct Session {
    token: String,
    fingerprint: Fingerprint,
    expires_at_ms: u64,
    profile: Profile,
}

impl fmt::Debug for Session {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Session")
            .field("profile", &self.profile)
            .field("expires_at_ms", &self.expires_at_ms)
            .finish_non_exhaustive()
    }
}

enum SessionView {
    SignedOut,
    Invalid,
    Expired,
    Current(Session),
}

fn seconds_to_ms(seconds: f64) -> Option<u64> {
    (seconds.is_finite() && seconds >= 0.0 && seconds < u64::MAX as f64 / 1000.0)
        .then_some((seconds * 1000.0) as u64)
}

impl SessionView {
    /// Pure construction: no account reads, runtime paths or network access.
    fn from_value(value: &Value, now_ms: u64) -> Self {
        if value.is_null() {
            return Self::SignedOut;
        }
        let Some(token) = value.get("token").and_then(Value::as_str) else {
            return Self::Invalid;
        };
        let Some(expires_at_ms) = value.get("expirationDate")
            .and_then(Value::as_f64).and_then(seconds_to_ms) else {
            return Self::Invalid;
        };
        if token.is_empty() || token.len() > MAX_TOKEN_BYTES {
            return Self::Invalid;
        }
        if expires_at_ms <= now_ms.saturating_add(SESSION_MARGIN_MS) {
            return Self::Expired;
        }
        let Some(id) = value.get("user").and_then(|user| user.get("ssoId"))
            .and_then(Value::as_str) else {
            return Self::Invalid;
        };
        if id.is_empty() || id.len() > 256 || id.bytes().any(|byte| byte.is_ascii_control()) {
            return Self::Invalid;
        }
        let brand = value.get("brand").and_then(Value::as_str).unwrap_or("");
        let country = value.get("countryCode").and_then(Value::as_str).unwrap_or("");
        if brand.len() > 64 || country.len() > 16 {
            return Self::Invalid;
        }
        let profile = if brand.eq_ignore_ascii_case("Heytap") && country.eq_ignore_ascii_case("CN") {
            Profile::HeytapCn
        } else {
            Profile::Unsupported
        };
        // A local binding, not the original protocol's hash/key derivation.
        // Length prefixes prevent ambiguous concatenations; the expiry is
        // included so a changed OAuth lease cannot reuse an older success.
        let mut hash = Sha256::new();
        hash.update(b"oplus-connectd/ndsf-session/v1\0");
        for field in [brand.to_ascii_lowercase(), country.to_ascii_uppercase(), id.to_string(), token.to_string()] {
            hash.update((field.len() as u64).to_le_bytes());
            hash.update(field.as_bytes());
        }
        hash.update(expires_at_ms.to_le_bytes());
        Self::Current(Session {
            token: token.to_string(),
            fingerprint: Fingerprint(hex::encode(hash.finalize())),
            expires_at_ms,
            profile,
        })
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
struct RuntimeState {
    version: u8,
    phase: Phase,
    session_fingerprint: Option<Fingerprint>,
    session_expires_at_ms: Option<u64>,
    checked_at_ms: Option<u64>,
    valid_until_ms: Option<u64>,
    next_retry_at_ms: Option<u64>,
    failures: u32,
}

impl Default for RuntimeState {
    fn default() -> Self {
        Self {
            version: STATE_VERSION,
            phase: Phase::SignedOut,
            session_fingerprint: None,
            session_expires_at_ms: None,
            checked_at_ms: None,
            valid_until_ms: None,
            next_retry_at_ms: None,
            failures: 0,
        }
    }
}

impl RuntimeState {
    fn bound(session: &Session, phase: Phase, now_ms: u64) -> Self {
        Self {
            phase,
            session_fingerprint: Some(session.fingerprint.clone()),
            session_expires_at_ms: Some(session.expires_at_ms),
            next_retry_at_ms: Some(now_ms),
            ..Self::default()
        }
    }

    fn status(&self, view: &SessionView, now_ms: u64) -> AuthStatus {
        let phase = match view {
            SessionView::SignedOut => Phase::SignedOut,
            SessionView::Invalid => Phase::InvalidSession,
            SessionView::Expired => Phase::SessionExpired,
            SessionView::Current(session) if session.profile == Profile::Unsupported => Phase::UnsupportedProfile,
            SessionView::Current(session) if session.expires_at_ms <= now_ms.saturating_add(SESSION_MARGIN_MS) => Phase::SessionExpired,
            SessionView::Current(session) => {
                if self.session_fingerprint.as_ref() != Some(&session.fingerprint) {
                    Phase::Pending
                } else if self.phase == Phase::Validated {
                    let valid = self.checked_at_ms.zip(self.valid_until_ms).is_some_and(|(checked, until)| {
                        checked <= now_ms && until > now_ms
                            && until <= checked.saturating_add(CACHE_TTL_MS)
                            && until <= session.expires_at_ms.saturating_sub(SESSION_MARGIN_MS)
                    });
                    if valid { Phase::Validated } else { Phase::Pending }
                } else {
                    self.phase
                }
            }
        };
        AuthStatus { validated: phase == Phase::Validated, phase }
    }

    fn restore(mut self) -> Self {
        if self.version != STATE_VERSION || self.session_fingerprint.as_ref().is_some_and(|value| {
            value.0.len() != 64 || !value.0.bytes().all(|byte| byte.is_ascii_hexdigit())
        }) {
            return Self::default();
        }
        if self.phase == Phase::Verifying {
            self.phase = Phase::Pending;
            self.next_retry_at_ms = None;
        }
        self
    }
}

struct Machine {
    state: RuntimeState,
}

impl Machine {
    fn observe(&mut self, view: &SessionView, now_ms: u64) {
        match view {
            SessionView::SignedOut | SessionView::Invalid | SessionView::Expired => {
                let phase = match view {
                    SessionView::Invalid => Phase::InvalidSession,
                    SessionView::Expired => Phase::SessionExpired,
                    _ => Phase::SignedOut,
                };
                self.state = RuntimeState { phase, ..RuntimeState::default() };
            }
            SessionView::Current(session) => {
                if session.expires_at_ms <= now_ms.saturating_add(SESSION_MARGIN_MS) {
                    self.state = RuntimeState { phase: Phase::SessionExpired, ..RuntimeState::default() };
                    return;
                }
                let phase = if session.profile == Profile::HeytapCn { Phase::Pending } else { Phase::UnsupportedProfile };
                if self.state.session_fingerprint.as_ref() != Some(&session.fingerprint) {
                    self.state = RuntimeState::bound(session, phase, now_ms);
                } else if session.profile == Profile::Unsupported {
                    self.state.phase = Phase::UnsupportedProfile;
                } else if self.state.phase == Phase::Validated && !self.state.status(view, now_ms).validated {
                    self.state = RuntimeState::bound(session, Phase::Pending, now_ms);
                } else if self.state.next_retry_at_ms.is_some_and(|at| at > now_ms.saturating_add(MAX_BACKOFF_MS)) {
                    // A wall-clock correction must not retain an unbounded retry deadline.
                    self.state.next_retry_at_ms = Some(now_ms);
                }
            }
        }
    }

    fn due(&self, view: &SessionView, now_ms: u64) -> bool {
        matches!(view, SessionView::Current(session) if session.profile == Profile::HeytapCn
            && session.expires_at_ms > now_ms.saturating_add(SESSION_MARGIN_MS)
            && self.state.session_fingerprint.as_ref() == Some(&session.fingerprint))
            && !self.state.status(view, now_ms).validated
            && self.state.phase != Phase::Verifying
            && self.state.next_retry_at_ms.unwrap_or(0) <= now_ms
    }

    fn begin(&mut self) {
        self.state.phase = Phase::Verifying;
        self.state.valid_until_ms = None;
    }

    /// The caller supplies a freshly re-read current session after the HTTP
    /// operation. A completed old request never authenticates a new session.
    fn finish(&mut self, attempted: &Fingerprint, current: &SessionView, result: Result<bool, Failure>, now_ms: u64) -> bool {
        self.observe(current, now_ms);
        let SessionView::Current(session) = current else { return false; };
        if session.profile != Profile::HeytapCn || &session.fingerprint != attempted
            || session.expires_at_ms <= now_ms.saturating_add(SESSION_MARGIN_MS) {
            return false;
        }
        self.state.checked_at_ms = Some(now_ms);
        if result == Ok(true) {
            self.state.phase = Phase::Validated;
            self.state.valid_until_ms = Some(now_ms.saturating_add(CACHE_TTL_MS)
                .min(session.expires_at_ms.saturating_sub(SESSION_MARGIN_MS)));
            self.state.next_retry_at_ms = None;
            self.state.failures = 0;
        } else {
            self.state.phase = match result {
                Ok(false) => Phase::Rejected,
                Err(error) => error.phase(),
                Ok(true) => unreachable!(),
            };
            self.state.valid_until_ms = None;
            self.state.failures = self.state.failures.saturating_add(1);
            let shift = self.state.failures.saturating_sub(1).min(16);
            let delay = INITIAL_BACKOFF_MS.saturating_mul(1u64 << shift).min(MAX_BACKOFF_MS);
            self.state.next_retry_at_ms = Some(now_ms.saturating_add(delay));
        }
        true
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Failure {
    Network,
    Timeout,
    HttpStatus,
    InvalidResponse,
    OversizedResponse,
    ClientUnavailable,
    ClockUnavailable,
    UnsupportedProfile,
    SessionExpired,
}

impl Failure {
    fn phase(self) -> Phase {
        match self {
            Self::Network => Phase::NetworkError,
            Self::Timeout => Phase::Timeout,
            Self::HttpStatus => Phase::HttpError,
            Self::InvalidResponse | Self::OversizedResponse => Phase::InvalidResponse,
            Self::ClientUnavailable => Phase::ClientUnavailable,
            Self::ClockUnavailable => Phase::ClockUnavailable,
            Self::UnsupportedProfile => Phase::UnsupportedProfile,
            Self::SessionExpired => Phase::SessionExpired,
        }
    }
}

#[derive(Deserialize)]
struct Reply {
    success: bool,
}

fn parse_reply(http_status: u16, body: &[u8]) -> Result<bool, Failure> {
    if http_status != 200 {
        return Err(Failure::HttpStatus);
    }
    if body.len() > MAX_RESPONSE_BYTES {
        return Err(Failure::OversizedResponse);
    }
    serde_json::from_slice::<Reply>(body).map(|reply| reply.success).map_err(|_| Failure::InvalidResponse)
}

#[derive(Serialize)]
struct RequestBody<'a> {
    #[serde(rename = "accessToken")]
    access_token: &'a str,
    timestamp: i64,
}

fn client() -> Result<reqwest::Client, Failure> {
    reqwest::Client::builder()
        .https_only(true)
        .redirect(reqwest::redirect::Policy::none())
        .connect_timeout(Duration::from_secs(5))
        .timeout(REQUEST_TIMEOUT)
        .build()
        .map_err(|_| Failure::ClientUnavailable)
}

fn network_failure(error: &reqwest::Error) -> Failure {
    if error.is_timeout() { Failure::Timeout } else { Failure::Network }
}

async fn verify(client: &reqwest::Client, session: &Session, now_ms: u64) -> Result<bool, Failure> {
    if session.profile != Profile::HeytapCn {
        return Err(Failure::UnsupportedProfile);
    }
    if now_ms == 0 || now_ms > i64::MAX as u64 {
        return Err(Failure::ClockUnavailable);
    }
    if session.expires_at_ms <= now_ms.saturating_add(SESSION_MARGIN_MS) {
        return Err(Failure::SessionExpired);
    }
    let request = async {
        let mut response = client.post(ENDPOINT)
            .header(reqwest::header::CONTENT_TYPE, "application/json")
            .header("x-dsf-domain", production_domain("Heytap").expect("Fixed supported brand"))
            .header("x-dsf-brand", "Heytap")
            .json(&RequestBody { access_token: &session.token, timestamp: now_ms as i64 })
            .send().await.map_err(|error| network_failure(&error))?;
        let status = response.status().as_u16();
        if status != 200 {
            return Err(Failure::HttpStatus);
        }
        if response.content_length().is_some_and(|length| length > MAX_RESPONSE_BYTES as u64) {
            return Err(Failure::OversizedResponse);
        }
        let mut body = Vec::new();
        while let Some(chunk) = response.chunk().await.map_err(|error| network_failure(&error))? {
            if body.len().saturating_add(chunk.len()) > MAX_RESPONSE_BYTES {
                return Err(Failure::OversizedResponse);
            }
            body.extend_from_slice(&chunk);
        }
        parse_reply(status, &body)
    };
    tokio::time::timeout(REQUEST_TIMEOUT, request).await.map_err(|_| Failure::Timeout)?
}

fn shared_state() -> &'static Mutex<RuntimeState> {
    static STATE: OnceLock<Mutex<RuntimeState>> = OnceLock::new();
    STATE.get_or_init(|| Mutex::new(RuntimeState::default()))
}

/// A pure snapshot of public status: does not read files or call read_session.
pub fn status_for_session(session: &Value, now_seconds: f64) -> AuthStatus {
    let Some(now_ms) = seconds_to_ms(now_seconds) else {
        return AuthStatus { validated: false, phase: Phase::ClockUnavailable };
    };
    let view = SessionView::from_value(session, now_ms);
    let state = shared_state().lock().unwrap_or_else(|error| error.into_inner());
    state.status(&view, now_ms)
}

fn read_cache(path: &Path) -> Option<RuntimeState> {
    let mut file = std::fs::OpenOptions::new().read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC).open(path).ok()?;
    let metadata = file.metadata().ok()?;
    if !metadata.is_file() || metadata.uid() != unsafe { libc::geteuid() }
        || metadata.mode() & 0o777 != 0o600 || metadata.len() > MAX_STATE_BYTES {
        return None;
    }
    let mut raw = Vec::new();
    (&mut file).take(MAX_STATE_BYTES + 1).read_to_end(&mut raw).ok()?;
    if raw.len() > MAX_STATE_BYTES as usize { return None; }
    serde_json::from_slice::<RuntimeState>(&raw).ok().map(RuntimeState::restore)
}

fn write_cache(path: &Path, state: &RuntimeState) -> std::io::Result<()> {
    static TEMP_COUNTER: AtomicU64 = AtomicU64::new(0);
    let temporary = path.with_file_name(format!(".oplus-connectd-ndsf.{}.{}.tmp",
        std::process::id(), TEMP_COUNTER.fetch_add(1, Ordering::Relaxed)));
    let result = (|| {
        let mut file = std::fs::OpenOptions::new().write(true).create_new(true)
            .mode(0o600).custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC).open(&temporary)?;
        file.write_all(&serde_json::to_vec(state)?)?;
        file.sync_all()?;
        std::fs::rename(&temporary, path)?;
        if let Some(parent) = path.parent() { std::fs::File::open(parent)?.sync_all()?; }
        Ok(())
    })();
    if result.is_err() { let _ = std::fs::remove_file(&temporary); }
    result
}

fn publish(path: &Path, state: &RuntimeState) {
    *shared_state().lock().unwrap_or_else(|error| error.into_inner()) = state.clone();
    if write_cache(path, state).is_err() {
        tracing::warn!("Unable to persist private NDSF runtime state");
    }
    if crate::account::sync().is_err() {
        tracing::warn!("Unable to publish NDSF account status");
    }
    tracing::info!(phase = state.phase.status(), "NDSF account validation state changed");
}

fn current_session(now_ms: u64) -> SessionView {
    crate::account::read_session().map(|value| SessionView::from_value(&value, now_ms))
        .unwrap_or(SessionView::SignedOut)
}

fn now_ms() -> u64 {
    SystemTime::now().duration_since(UNIX_EPOCH).ok()
        .and_then(|duration| u64::try_from(duration.as_millis()).ok()).unwrap_or(0)
}

pub fn spawn_worker() {
    static STARTED: AtomicBool = AtomicBool::new(false);
    if STARTED.swap(true, Ordering::AcqRel) { return; }
    tokio::spawn(async {
        let path = crate::paths::runtime_file("oplus-connectd-ndsf.json");
        let mut machine = Machine { state: read_cache(&path).unwrap_or_default() };
        let mut http_client = None;
        let mut published: Option<RuntimeState> = None;
        loop {
            let instant = now_ms();
            let current = current_session(instant);
            machine.observe(&current, instant);
            if published.as_ref() != Some(&machine.state) {
                publish(&path, &machine.state);
                published = Some(machine.state.clone());
            }
            if machine.due(&current, instant) {
                let SessionView::Current(session) = current else { unreachable!(); };
                machine.begin();
                publish(&path, &machine.state);
                if http_client.is_none() { http_client = client().ok(); }
                let result = match &http_client {
                    Some(client) => verify(client, &session, now_ms()).await,
                    None => Err(Failure::ClientUnavailable),
                };
                let finished = now_ms();
                let current = current_session(finished);
                machine.finish(&session.fingerprint, &current, result, finished);
                publish(&path, &machine.state);
                published = Some(machine.state.clone());
            }
            tokio::time::sleep(POLL_INTERVAL).await;
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn value(token: &str, id: &str, expires_ms: u64) -> Value {
        json!({"token": token, "expirationDate": expires_ms as f64 / 1000.0,
            "brand": "Heytap", "countryCode": "CN", "user": {"ssoId": id}})
    }
    fn view(token: &str, id: &str, expires_ms: u64, now: u64) -> SessionView {
        SessionView::from_value(&value(token, id, expires_ms), now)
    }
    fn fingerprint(view: &SessionView) -> Fingerprint {
        let SessionView::Current(session) = view else { panic!("Synthetic valid session"); };
        session.fingerprint.clone()
    }
    fn started(view: &SessionView, now: u64) -> Machine {
        let mut machine = Machine { state: RuntimeState::default() };
        machine.observe(view, now);
        assert!(machine.due(view, now));
        machine.begin();
        machine
    }

    #[test]
    fn response_requires_http_200_and_a_real_success_boolean() {
        assert_eq!(parse_reply(200, br#"{"traceId":"synthetic","success":true}"#), Ok(true));
        assert_eq!(parse_reply(200, br#"{"success":false}"#), Ok(false));
        assert_eq!(parse_reply(403, br#"{"success":true}"#), Err(Failure::HttpStatus));
        for body in [br#"{"code":0}"#.as_slice(), br#"{"success":"true"}"#, br#"{"success":1}"#,
            br#"{"success":null}"#, br#"{"success":true,"success":false}"#, b"true", b"{}", b"{}extra"] {
            assert_eq!(parse_reply(200, body), Err(Failure::InvalidResponse));
        }
        assert_eq!(parse_reply(200, &vec![b' '; MAX_RESPONSE_BYTES + 1]), Err(Failure::OversizedResponse));
    }

    #[test]
    fn request_body_keeps_the_opaque_token_and_numeric_unix_milliseconds() {
        let token = "SyntheticCase.Token==+/測試";
        let body = serde_json::to_value(RequestBody { access_token: token, timestamp: 1_700_000_000_123 }).unwrap();
        assert_eq!(body, json!({"accessToken": token, "timestamp": 1_700_000_000_123i64}));
    }

    #[tokio::test]
    async fn tls_client_configuration_builds_without_sending_requests() {
        assert!(client().is_ok());
    }

    #[test]
    fn only_verified_profile_is_attempted_and_access_domain_is_not_a_header_source() {
        let mut input = value("opaque-token", "synthetic-id", 2_000_000);
        input["access_domain"] = json!("untrusted.example");
        input["domain"] = json!("another.example");
        let current = SessionView::from_value(&input, 1_000_000);
        let SessionView::Current(session) = &current else { panic!(); };
        assert_eq!(session.profile, Profile::HeytapCn);
        assert_eq!(production_domain("Heytap"), Some("pcassistant-account-gl.oppo.com"));
        assert_eq!(production_domain("OnePlus"), Some("pcassistant-opacc-gl.oppo.com"));
        for (brand, country) in [("Heytap", "SG"), ("OnePlus", "CN"), ("OPPO", "CN"), ("Heytap", "")] {
            input["brand"] = json!(brand);
            input["countryCode"] = json!(country);
            let current = SessionView::from_value(&input, 1_000_000);
            let mut machine = Machine { state: RuntimeState::default() };
            machine.observe(&current, 1_000_000);
            assert!(!machine.due(&current, 1_000_000));
            assert_eq!(machine.state.status(&current, 1_000_000).phase, Phase::UnsupportedProfile);
        }
    }

    #[test]
    fn session_fingerprint_binds_token_identity_and_oauth_expiry() {
        let a = fingerprint(&view("token-a", "id-a", 2_000_000, 1_000_000));
        for other in [view("token-b", "id-a", 2_000_000, 1_000_000),
            view("token-a", "id-b", 2_000_000, 1_000_000), view("token-a", "id-a", 2_001_000, 1_000_000)] {
            assert_ne!(a, fingerprint(&other));
        }
        assert_ne!(fingerprint(&view("bc", "a", 2_000_000, 1_000_000)),
            fingerprint(&view("c", "ab", 2_000_000, 1_000_000)));
    }

    #[test]
    fn success_cache_expires_without_extending_the_oauth_session() {
        let now = 1_000_000;
        let current = view("token", "id", now + 2 * CACHE_TTL_MS, now);
        let mut machine = started(&current, now);
        assert!(machine.finish(&fingerprint(&current), &current, Ok(true), now));
        assert!(machine.state.status(&current, now).validated);
        assert!(!machine.due(&current, now + CACHE_TTL_MS - 1));
        assert!(!machine.state.status(&current, now + CACHE_TTL_MS).validated);
        machine.observe(&current, now + CACHE_TTL_MS);
        assert!(machine.due(&current, now + CACHE_TTL_MS));
        assert_eq!(machine.state.session_expires_at_ms, Some(now + 2 * CACHE_TTL_MS));
        let near_expiry = view("token", "id", now + 90_000, now);
        let mut machine = started(&near_expiry, now);
        machine.finish(&fingerprint(&near_expiry), &near_expiry, Ok(true), now);
        assert_eq!(machine.state.valid_until_ms, Some(now + 30_000));
    }

    #[test]
    fn old_success_is_discarded_after_switch_logout_or_expiry() {
        let now = 1_000_000;
        let original = view("token-a", "id-a", now + 100_000, now);
        for current in [view("token-b", "id-b", now + 200_000, now), SessionView::SignedOut,
            SessionView::from_value(&value("token-a", "id-a", now + 100_000), now + 40_000),
            view("token-a", "id-a", now + 100_000, now)] {
            let mut machine = started(&original, now);
            assert!(!machine.finish(&fingerprint(&original), &current, Ok(true), now + 40_000));
            assert!(!machine.state.status(&current, now + 40_000).validated);
        }
    }

    #[test]
    fn failed_requests_back_off_without_logout_or_oauth_renewal() {
        let now = 1_000_000;
        let current = view("token", "id", now + 20 * CACHE_TTL_MS, now);
        let mut machine = started(&current, now);
        machine.finish(&fingerprint(&current), &current, Err(Failure::Network), now);
        assert_eq!(machine.state.phase, Phase::NetworkError);
        assert!(!machine.due(&current, now + INITIAL_BACKOFF_MS - 1));
        assert!(machine.due(&current, now + INITIAL_BACKOFF_MS));
        for _ in 0..30 {
            machine.begin();
            machine.finish(&fingerprint(&current), &current, Err(Failure::Timeout), now);
        }
        assert_eq!(machine.state.next_retry_at_ms, Some(now + MAX_BACKOFF_MS));
        assert_eq!(machine.state.session_expires_at_ms, Some(now + 20 * CACHE_TTL_MS));
        assert_eq!(machine.state.session_fingerprint, Some(fingerprint(&current)));
        let changed = view("new-token", "id", now + 20 * CACHE_TTL_MS, now);
        machine.observe(&changed, now);
        assert!(machine.due(&changed, now));
        assert_eq!(machine.state.failures, 0);
    }

    #[test]
    fn explicit_rejection_is_cached_as_failure_without_validating_or_signing_out() {
        let now = 1_000_000;
        let current = view("token", "id", now + 2 * CACHE_TTL_MS, now);
        let mut machine = started(&current, now);
        machine.finish(&fingerprint(&current), &current, Ok(false), now);
        assert_eq!(machine.state.phase, Phase::Rejected);
        assert!(!machine.state.status(&current, now).validated);
        assert_eq!(machine.state.session_fingerprint, Some(fingerprint(&current)));
        assert_eq!(machine.state.session_expires_at_ms, Some(now + 2 * CACHE_TTL_MS));
        assert!(!machine.due(&current, now));
    }

    #[test]
    fn cache_io_is_atomic_private_and_rejects_shared_or_symlinked_files() {
        use std::os::unix::fs::{symlink, PermissionsExt};
        struct Fixture(std::path::PathBuf);
        impl Drop for Fixture {
            fn drop(&mut self) { let _ = std::fs::remove_dir_all(&self.0); }
        }
        static FIXTURE_COUNTER: AtomicU64 = AtomicU64::new(0);
        let directory = loop {
            let candidate = std::env::temp_dir().join(format!("oppo-ndsf-test-{}-{}",
                std::process::id(), FIXTURE_COUNTER.fetch_add(1, Ordering::Relaxed)));
            match std::fs::create_dir(&candidate) {
                Ok(()) => break Fixture(candidate),
                Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => continue,
                Err(error) => panic!("Cannot create isolated test fixture: {error}"),
            }
        };
        std::fs::set_permissions(&directory.0, std::fs::Permissions::from_mode(0o700)).unwrap();
        let path = directory.0.join("synthetic-cache.json");
        let state = RuntimeState::default();
        write_cache(&path, &state).unwrap();
        assert_eq!(std::fs::metadata(&path).unwrap().mode() & 0o777, 0o600);
        assert_eq!(read_cache(&path), Some(state.clone()));
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o644)).unwrap();
        assert!(read_cache(&path).is_none());
        write_cache(&path, &state).unwrap();
        assert_eq!(std::fs::metadata(&path).unwrap().mode() & 0o777, 0o600);
        let alias = directory.0.join("synthetic-symlink.json");
        symlink(&path, &alias).unwrap();
        assert!(read_cache(&alias).is_none());
        assert_eq!(std::fs::read_dir(&directory.0).unwrap().count(), 2);
    }

    #[test]
    fn persisted_future_or_mismatched_success_never_authenticates_current_session() {
        let now = 1_000_000;
        let current = view("token", "id", now + 2 * CACHE_TTL_MS, now);
        let mut machine = started(&current, now);
        machine.finish(&fingerprint(&current), &current, Ok(true), now);
        let mut cached = machine.state.clone();
        cached.checked_at_ms = Some(now + 1);
        assert!(!cached.status(&current, now).validated);
        let other = view("other-token", "id", now + 2 * CACHE_TTL_MS, now);
        assert!(!machine.state.status(&other, now).validated);
        machine.begin();
        assert_eq!(machine.state.restore().phase, Phase::Pending);
    }

    #[test]
    fn diagnostics_and_runtime_state_do_not_include_credentials() {
        let now = 1_000_000;
        let current = view("synthetic-private-token", "synthetic-private-account", now + CACHE_TTL_MS, now);
        let mut machine = started(&current, now);
        machine.finish(&fingerprint(&current), &current, Ok(true), now);
        let SessionView::Current(session) = &current else { panic!(); };
        let debug = format!("{session:?} {:?}", machine.state);
        let json = serde_json::to_string(&machine.state).unwrap();
        for secret in ["synthetic-private-token", "synthetic-private-account"] {
            assert!(!debug.contains(secret) && !json.contains(secret));
        }
        assert!(!debug.contains(&session.fingerprint.0));
    }

    #[test]
    fn pure_status_construction_does_not_read_a_session_or_touch_runtime_paths() {
        let input = value("synthetic-token", "synthetic-id", 2_000_000);
        assert_eq!(status_for_session(&input, 1000.0).phase, Phase::Pending);
        assert!(!status_for_session(&input, 1000.0).validated);
        assert_eq!(status_for_session(&Value::Null, 1000.0).phase, Phase::SignedOut);
    }
}
