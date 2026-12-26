//! NDSF TrustRing registration, signed device lists and OIPC response encryption.
//! Wire details are pinned to devicespace.exe 17.100.15; see the implementation
//! report for the original instruction sites. Provisioning is not OOB readiness.
use aes_gcm::{aead::Aead, Aes256Gcm, KeyInit, Nonce};
use base64::{engine::general_purpose::STANDARD, Engine};
use hkdf::Hkdf;
use p256::{ecdh::EphemeralSecret, ecdsa::{signature::{Signer, Verifier}, Signature, SigningKey, VerifyingKey},
    pkcs8::{DecodePrivateKey, DecodePublicKey, EncodePrivateKey, EncodePublicKey}, PublicKey};
use rand::rngs::OsRng;
use rand::RngCore;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{collections::{BTreeMap, HashSet}, fmt, time::Duration};
use x509_parser::prelude::*;

const HOST: &str = "https://crypto-dsf-cn.allawntech.com";
const MAX_REPLY: usize = 1024 * 1024;
const MAX_KEYS: usize = 1024;
const CA: &[u8] = include_bytes!("../certs/oplus-service-ca-e1.pem");

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Error {
    InvalidInput, InvalidResponse, InvalidCertificate, InvalidSignature,
    InvalidKey, DecryptionFailed, Http, Network, Timeout, Storage, SessionChanged, Rejected(i32),
}
impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        if let Self::Rejected(code) = self { return write!(f, "TrustRing business error {code}"); }
        write!(f, "TrustRing {}", match self {
            Self::InvalidInput => "invalid input", Self::InvalidResponse => "invalid response",
            Self::InvalidCertificate => "certificate validation failed",
            Self::InvalidSignature => "signature verification failed", Self::InvalidKey => "invalid key",
            Self::DecryptionFailed => "response authentication failed", Self::Http => "HTTP error",
            Self::Network => "network error", Self::Timeout => "timeout", Self::Storage => "storage error",
            Self::SessionChanged => "account session changed",
            Self::Rejected(_) => unreachable!(),
        })
    }
}
impl std::error::Error for Error {}

fn text(value: &str, limit: usize) -> Result<(), Error> {
    if value.is_empty() || value.len() > limit || value.bytes().any(|b| b.is_ascii_control()) {
        Err(Error::InvalidInput)
    } else { Ok(()) }
}

/// The original BTreeMap formatter joins raw UTF-8 key=value pairs with '&'.
/// Neither URL escaping nor JSON escaping belongs in this signature input.
fn canonical(fields: &[(&str, &str)]) -> Vec<u8> {
    fields.iter().copied().collect::<BTreeMap<_, _>>().into_iter()
        .map(|(key, value)| format!("{key}={value}")).collect::<Vec<_>>().join("&").into_bytes()
}

pub fn owner_id(sso_id: &str) -> Result<String, Error> {
    text(sso_id, 256)?;
    // 0x140ad939a: SHA-256 without the discovery digest's ASCII counter prefix.
    Ok(STANDARD.encode(Sha256::digest(sso_id.as_bytes())))
}

pub struct Identity { key: SigningKey, pub device_id: String }
impl fmt::Debug for Identity {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result { f.write_str("Identity { redacted }") }
}
impl Identity {
    /// The cloud request uses the bare PDID; OOB uses the namespaced key ID.
    pub fn key_id(&self) -> String { format!("0_{}", self.device_id) }
    pub fn generate(device_id: &str) -> Result<Self, Error> {
        text(device_id, 256)?;
        Ok(Self { key: SigningKey::random(&mut OsRng), device_id: device_id.to_string() })
    }
    pub fn from_pkcs8(device_id: &str, private: &[u8]) -> Result<Self, Error> {
        text(device_id, 256)?;
        Ok(Self { device_id: device_id.to_string(), key: SigningKey::from_pkcs8_der(private).map_err(|_| Error::InvalidKey)? })
    }
    pub fn private_pkcs8(&self) -> Result<Vec<u8>, Error> {
        self.key.to_pkcs8_der().map(|der| der.as_bytes().to_vec()).map_err(|_| Error::InvalidKey)
    }
    pub fn public_key(&self) -> Result<String, Error> {
        let der = self.key.verifying_key().to_public_key_der().map_err(|_| Error::InvalidKey)?;
        Ok(STANDARD.encode(der.as_bytes()))
    }
    pub fn verification_key(&self) -> PublicKey { PublicKey::from(self.key.verifying_key()) }
    pub fn sign(&self, input: &[u8]) -> Vec<u8> {
        let signature: Signature = self.key.sign(input);
        signature.to_der().as_bytes().to_vec()
    }
    pub fn join_request(&self, auth: &str, timestamp: i64) -> Result<JoinRequest, Error> {
        text(auth, 16 * 1024)?;
        if timestamp <= 0 { return Err(Error::InvalidInput); }
        let pk = self.public_key()?;
        let time = timestamp.to_string();
        let input = canonical(&[("auth", auth), ("deviceId", &self.device_id),
            ("deviceType", "0"), ("pk", &pk), ("timestamp", &time)]);
        let signature: Signature = self.key.sign(&input);
        Ok(JoinRequest { auth: auth.to_string(), device_id: self.device_id.clone(),
            device_type: "0".to_string(), pk, sign: STANDARD.encode(signature.to_der().as_bytes()), timestamp })
    }
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub struct JoinRequest {
    auth: String, device_id: String, device_type: String, pk: String, sign: String, timestamp: i64,
}
impl fmt::Debug for JoinRequest {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result { f.write_str("JoinRequest { redacted }") }
}
#[derive(Serialize)]
struct PullRequest<'a> { auth: &'a str, timestamp: i64 }

#[derive(Deserialize)]
struct Reply<T> { success: bool, data: Option<T>, error: Option<ServiceError> }
#[derive(Deserialize)]
struct ServiceError { code: i32 }
fn reply<T: for<'de> Deserialize<'de>>(body: &[u8]) -> Result<T, Error> {
    if body.len() > MAX_REPLY { return Err(Error::InvalidResponse); }
    let result: Reply<T> = serde_json::from_slice(body).map_err(|_| Error::InvalidResponse)?;
    if !result.success { return Err(result.error.map_or(Error::InvalidResponse, |error| Error::Rejected(error.code))); }
    result.data.ok_or(Error::InvalidResponse)
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct CertificateData { cert4_sign: String, cert4_encrypt: String, version: i64 }
#[derive(Deserialize)]
struct CertificateReply { code: i32, data: CertificateData }
pub struct Certificates { signing: VerifyingKey, encryption: PublicKey, pub version: i64 }
impl fmt::Debug for Certificates {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Certificates").field("version", &self.version).finish_non_exhaustive()
    }
}
fn certificate_key(pem: &[u8], now_seconds: i64) -> Result<PublicKey, Error> {
    if pem.len() > 32 * 1024 { return Err(Error::InvalidCertificate); }
    let (remaining, leaf_pem) = parse_x509_pem(pem).map_err(|_| Error::InvalidCertificate)?;
    if remaining.iter().any(|b| !b.is_ascii_whitespace()) || leaf_pem.label != "CERTIFICATE" {
        return Err(Error::InvalidCertificate);
    }
    let (_, ca_pem) = parse_x509_pem(CA).map_err(|_| Error::InvalidCertificate)?;
    let (rest, leaf) = X509Certificate::from_der(&leaf_pem.contents).map_err(|_| Error::InvalidCertificate)?;
    if !rest.is_empty() { return Err(Error::InvalidCertificate); }
    let (_, ca) = X509Certificate::from_der(&ca_pem.contents).map_err(|_| Error::InvalidCertificate)?;
    let now = ASN1Time::from_timestamp(now_seconds).map_err(|_| Error::InvalidCertificate)?;
    if !leaf.validity().is_valid_at(now) || !ca.validity().is_valid_at(now) || leaf.issuer() != ca.subject() {
        return Err(Error::InvalidCertificate);
    }
    leaf.verify_signature(Some(ca.public_key())).map_err(|_| Error::InvalidCertificate)?;
    PublicKey::from_sec1_bytes(leaf.public_key().subject_public_key.data.as_ref()).map_err(|_| Error::InvalidCertificate)
}
impl Certificates {
    fn decode(body: &[u8], now_seconds: i64) -> Result<Self, Error> {
        if body.len() > MAX_REPLY { return Err(Error::InvalidResponse); }
        let response: CertificateReply = serde_json::from_slice(body).map_err(|_| Error::InvalidResponse)?;
        if response.code != 200 { return Err(Error::Rejected(response.code)); }
        let data = response.data;
        if data.version <= 0 { return Err(Error::InvalidResponse); }
        let signing = certificate_key(data.cert4_sign.as_bytes(), now_seconds)?;
        Ok(Self { signing: VerifyingKey::from(signing),
            encryption: certificate_key(data.cert4_encrypt.as_bytes(), now_seconds)?, version: data.version })
    }
    fn verify(&self, input: &[u8], encoded: &str) -> Result<(), Error> {
        if encoded.len() > 144 { return Err(Error::InvalidSignature); }
        let raw = STANDARD.decode(encoded).map_err(|_| Error::InvalidSignature)?;
        let signature = Signature::from_der(&raw).map_err(|_| Error::InvalidSignature)?;
        self.signing.verify(input, &signature).map_err(|_| Error::InvalidSignature)
    }
}

/// OIPC uses a fresh P-256 ECDH key and 32-byte salt for each key-list request.
/// The HKDF-SHA256 info slice is empty; the resulting AES key is 32 bytes.
pub struct Oipc { key: [u8; 32], header: String }
impl fmt::Debug for Oipc {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result { f.write_str("Oipc { redacted }") }
}
impl Drop for Oipc { fn drop(&mut self) { self.key.fill(0); } }
impl Oipc {
    pub fn cipher_info(&self) -> &str { &self.header }
    pub fn new(certificates: &Certificates) -> Result<Self, Error> {
        let ephemeral = EphemeralSecret::random(&mut OsRng);
        let public = ephemeral.public_key().to_public_key_der().map_err(|_| Error::InvalidKey)?;
        let secret = ephemeral.diffie_hellman(&certificates.encryption);
        let mut salt = [0; 32];
        OsRng.fill_bytes(&mut salt);
        let mut key = [0; 32];
        Hkdf::<Sha256>::new(Some(&salt), secret.raw_secret_bytes()).expand(&[], &mut key).map_err(|_| Error::InvalidKey)?;
        let header = serde_json::json!({"dsf": {"tmpPublicKey": STANDARD.encode(public.as_bytes()),
            "version": 1, "certVersion": certificates.version, "salt": STANDARD.encode(salt), "info": ""}}).to_string();
        Ok(Self { key, header })
    }
    pub(crate) fn decrypt(&self, cipher: &str, iv: &str) -> Result<Vec<u8>, Error> {
        if cipher.len() > MAX_REPLY * 4 / 3 + 4 || iv.len() != 16 { return Err(Error::InvalidResponse); }
        let raw = STANDARD.decode(cipher).map_err(|_| Error::InvalidResponse)?;
        let iv = STANDARD.decode(iv).map_err(|_| Error::InvalidResponse)?;
        if iv.len() != 12 || raw.len() < 16 || raw.len() > MAX_REPLY { return Err(Error::InvalidResponse); }
        Aes256Gcm::new_from_slice(&self.key).map_err(|_| Error::InvalidKey)?
            .decrypt(Nonce::from_slice(&iv), raw.as_slice()).map_err(|_| Error::DecryptionFailed)
    }
}

#[derive(Deserialize)]
struct JoinData { version: String, sign: String }
pub struct Registration { pub version: u64, pub signature: String }
impl fmt::Debug for Registration {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Registration").field("version", &self.version).finish_non_exhaustive()
    }
}
fn verify_registration(body: &[u8], identity: &Identity, owner: &str, certificates: &Certificates) -> Result<Registration, Error> {
    let data: JoinData = reply(body)?;
    let version = version(&data.version)?;
    let pk = identity.public_key()?;
    // 0x140ac13cc receives a bare PDID, then formats "0_{}" before
    // verifying the service signature. Its input argument is not the key ID.
    certificates.verify(&canonical(&[("keyId", &identity.key_id()), ("pk", &pk),
        ("version", &data.version), ("ownerId", owner)]), &data.sign)?;
    Ok(Registration { version, signature: data.sign })
}
fn version(value: &str) -> Result<u64, Error> {
    if value.is_empty() || value.len() > 19 || !value.bytes().all(|b| b.is_ascii_digit()) { return Err(Error::InvalidResponse); }
    value.parse::<i64>().ok().and_then(|v| u64::try_from(v).ok()).ok_or(Error::InvalidResponse)
}
#[derive(Deserialize, Serialize)]
struct WireKey { key: String, #[serde(rename = "keyId")] key_id: String }
#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct PullData { list: Vec<WireKey>, owner_id: String, version: String, sign: String }
pub struct DeviceKey { pub key_id: String, pub public_key: PublicKey }
pub struct Ring { pub version: u64, pub keys: Vec<DeviceKey> }
impl fmt::Debug for Ring {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Ring").field("version", &self.version).field("key_count", &self.keys.len()).finish_non_exhaustive()
    }
}
fn verify_ring(data: PullData, owner: &str, certificates: &Certificates) -> Result<Ring, Error> {
    if data.list.len() > MAX_KEYS { return Err(Error::InvalidResponse); }
    let version = version(&data.version)?;
    let list = serde_json::to_string(&data.list).map_err(|_| Error::InvalidResponse)?;
    // The original verifier supplies the owner hash from the current account,
    // rather than trusting the response's (separately encoded) ownerId field.
    certificates.verify(&canonical(&[("list", &list), ("ownerId", owner), ("version", &data.version)]), &data.sign)?;
    let mut seen = HashSet::new();
    let mut keys = Vec::new();
    for item in data.list {
        text(&item.key_id, 256).map_err(|_| Error::InvalidResponse)?;
        if !seen.insert(item.key_id.clone()) || !matches!(item.key.len(), 88 | 124) { return Err(Error::InvalidResponse); }
        let raw = STANDARD.decode(&item.key).map_err(|_| Error::InvalidKey)?;
        let public_key = if raw.len() == 65 && raw[0] == 4 {
            PublicKey::from_sec1_bytes(&raw).map_err(|_| Error::InvalidKey)?
        } else {
            PublicKey::from_public_key_der(&raw).map_err(|_| Error::InvalidKey)?
        };
        keys.push(DeviceKey { key_id: item.key_id, public_key });
    }
    Ok(Ring { version, keys })
}
#[derive(Deserialize)]
struct EncryptedData { cipher: String, iv: String }
#[derive(Deserialize)]
#[serde(untagged)]
enum ListData { Encrypted(EncryptedData), Signed(PullData), Encoded(String) }
fn decode_ring(body: &[u8], oipc: &Oipc, owner: &str, certificates: &Certificates) -> Result<Ring, Error> {
    let mut data = reply::<ListData>(body)?;
    if let ListData::Encoded(encoded) = data {
        if encoded.len() > MAX_REPLY { return Err(Error::InvalidResponse); }
        data = serde_json::from_str(&encoded).map_err(|_| Error::InvalidResponse)?;
    }
    let data = match data {
        ListData::Encrypted(data) => {
            let raw = oipc.decrypt(&data.cipher, &data.iv)?;
            serde_json::from_slice::<PullData>(&raw).map_err(|_| Error::InvalidResponse)?
        },
        // The original response adapter only replaces data when cipher/iv exist.
        // Both forms still require the service's signature over the entire list.
        ListData::Signed(data) => data,
        ListData::Encoded(_) => return Err(Error::InvalidResponse),
    };
    verify_ring(data, owner, certificates)
}

pub struct Client { http: reqwest::Client }
impl Client {
    pub fn new() -> Result<Self, Error> {
        let http = reqwest::Client::builder().https_only(true).redirect(reqwest::redirect::Policy::none())
            .connect_timeout(Duration::from_secs(5)).timeout(Duration::from_secs(15))
            .build().map_err(|_| Error::Network)?;
        Ok(Self { http })
    }
    async fn post<T: Serialize>(&self, path: &str, body: &T, headers: &[(&str, &str)]) -> Result<Vec<u8>, Error> {
        let mut request = self.http.post(format!("{HOST}{path}"))
            .header("x-dsf-domain", "pcassistant-account-gl.oppo.com").header("x-dsf-brand", "Heytap").json(body);
        for (name, value) in headers { request = request.header(*name, *value); }
        let mut response = request.send().await.map_err(network_error)?;
        if response.status().as_u16() != 200 { return Err(Error::Http); }
        if response.content_length().is_some_and(|n| n > MAX_REPLY as u64) { return Err(Error::InvalidResponse); }
        let mut bytes = Vec::new();
        while let Some(chunk) = response.chunk().await.map_err(network_error)? {
            if bytes.len().saturating_add(chunk.len()) > MAX_REPLY { return Err(Error::InvalidResponse); }
            bytes.extend_from_slice(&chunk);
        }
        Ok(bytes)
    }
    pub async fn certificates(&self, now_seconds: i64) -> Result<Certificates, Error> {
        let raw = self.post("/crypto/cert/upgrade", &serde_json::json!({"biz": "crypto-dsf", "version": -1}), &[]).await?;
        Certificates::decode(&raw, now_seconds)
    }
    pub async fn join(&self, identity: &Identity, auth: &str, owner: &str, timestamp: i64, certificates: &Certificates) -> Result<Registration, Error> {
        let request = identity.join_request(auth, timestamp)?;
        // The shared official builder (0x140a91ed5) supplies these two
        // headers for registration as well as the query-specific path.
        let oipc = Oipc::new(certificates)?;
        let raw = self.post("/publicKey/accessToken", &request,
            &[("deviceId", &identity.device_id), ("cipherInfo", oipc.cipher_info())]).await?;
        verify_registration(&raw, identity, owner, certificates)
    }
    pub async fn pull(&self, device_id: &str, auth: &str, owner: &str, timestamp: i64, certificates: &Certificates) -> Result<Ring, Error> {
        text(auth, 16 * 1024)?;
        text(device_id, 256)?;
        if timestamp <= 0 { return Err(Error::InvalidInput); }
        let oipc = Oipc::new(certificates)?;
        let raw = self.post("/keyList/accessToken", &PullRequest { auth, timestamp },
            &[("deviceId", device_id), ("cipherInfo", oipc.cipher_info())]).await?;
        decode_ring(&raw, &oipc, owner, certificates)
    }
}
fn network_error(error: reqwest::Error) -> Error { if error.is_timeout() { Error::Timeout } else { Error::Network } }

#[derive(Serialize, Deserialize)]
struct StoredIdentity { version: u8, scope: String, device_id: String, private_key: String }
fn read_identity(path: &std::path::Path, scope: &str, device_id: &str) -> Result<Identity, Error> {
    use std::io::Read;
    use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
    let file = std::fs::OpenOptions::new().read(true).custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC)
        .open(path).map_err(|_| Error::Storage)?;
    let metadata = file.metadata().map_err(|_| Error::Storage)?;
    if !metadata.is_file() || metadata.uid() != unsafe { libc::geteuid() }
        || metadata.mode() & 0o777 != 0o600 || metadata.len() > 8192 { return Err(Error::Storage); }
    let mut raw = Vec::new();
    file.take(8193).read_to_end(&mut raw).map_err(|_| Error::Storage)?;
    if raw.len() > 8192 { return Err(Error::Storage); }
    let stored: StoredIdentity = serde_json::from_slice(&raw).map_err(|_| Error::Storage)?;
    if stored.version != 1 || stored.scope != scope
        || (stored.device_id != device_id && stored.device_id.strip_prefix("0_") != Some(device_id)) {
        return Err(Error::Storage);
    }
    let private = STANDARD.decode(&stored.private_key).map_err(|_| Error::Storage)?;
    Identity::from_pkcs8(device_id, &private)
}
fn load_identity(path: &std::path::Path, scope: &str, device_id: &str) -> Result<Identity, Error> {
    use std::io::Write;
    use std::os::unix::fs::OpenOptionsExt;
    match std::fs::symlink_metadata(path) {
        Ok(_) => return read_identity(path, scope, device_id),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {},
        Err(_) => return Err(Error::Storage),
    }
    let identity = Identity::generate(device_id)?;
    let stored = StoredIdentity { version: 1, scope: scope.to_string(), device_id: device_id.to_string(),
        private_key: STANDARD.encode(identity.private_pkcs8()?) };
    let temporary = path.with_extension(format!("{}.{:016x}.tmp", std::process::id(), rand::random::<u64>()));
    let result = (|| {
        let mut file = std::fs::OpenOptions::new().write(true).create_new(true).mode(0o600)
            .custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC).open(&temporary).map_err(|_| Error::Storage)?;
        file.write_all(&serde_json::to_vec(&stored).map_err(|_| Error::Storage)?).map_err(|_| Error::Storage)?;
        file.sync_all().map_err(|_| Error::Storage)?;
        // Publish without replacing an identity another process already created.
        match std::fs::hard_link(&temporary, path) {
            Ok(()) => {},
            Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => {},
            Err(_) => return Err(Error::Storage),
        }
        std::fs::File::open(path.parent().ok_or(Error::Storage)?).and_then(|dir| dir.sync_all()).map_err(|_| Error::Storage)?;
        read_identity(path, scope, device_id)
    })();
    let _ = std::fs::remove_file(&temporary);
    result
}

struct Binding { fingerprint: [u8; 32], scope: String, expires_ms: u64, owner: String }
fn binding(session: &serde_json::Value, now_ms: u64) -> Result<Binding, Error> {
    if !session.get("brand").and_then(|v| v.as_str()).is_some_and(|v| v.eq_ignore_ascii_case("Heytap"))
        || !session.get("countryCode").and_then(|v| v.as_str()).is_some_and(|v| v.eq_ignore_ascii_case("CN")) { return Err(Error::InvalidInput); }
    let token = session.get("token").and_then(|v| v.as_str()).ok_or(Error::InvalidInput)?;
    text(token, 16 * 1024)?;
    let id = session.get("user").and_then(|v| v.get("ssoId")).and_then(|v| v.as_str()).ok_or(Error::InvalidInput)?;
    let owner = owner_id(id)?;
    let expires = session.get("expirationDate").and_then(|v| v.as_f64()).ok_or(Error::InvalidInput)? * 1000.0;
    if !expires.is_finite() || expires <= now_ms.saturating_add(60_000) as f64 || expires >= u64::MAX as f64 {
        return Err(Error::InvalidInput);
    }
    let scope = hex::encode(Sha256::digest(serde_json::json!(["heytap", "CN", id]).to_string().as_bytes()));
    let fingerprint = Sha256::digest(serde_json::json!([&scope, token, expires as u64]).to_string().as_bytes()).into();
    Ok(Binding { fingerprint, scope, expires_ms: expires as u64, owner })
}
pub struct Provisioned {
    pub identity: Identity,
    pub ring: Ring,
    pub registered: bool,
    pub registration: Option<Registration>,
    pub certificates: Certificates,
}
impl fmt::Debug for Provisioned {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result { self.ring.fmt(f) }
}
pub async fn provision(session: &serde_json::Value) -> Result<Provisioned, Error> {
    let bound = binding(session, now_ms())?;
    // The official runtime uses the bare 12-byte PDID for registration and its
    // verification input. The 0_ namespace belongs only to the OOB key ID.
    let device_id = crate::paths::device_id().to_string();
    let identity = load_identity(&crate::paths::config_dir().join(format!("trust-identity-{}.json", bound.scope)),
        &bound.scope, &device_id)?;
    let client = Client::new()?;
    let certificates = client.certificates((now_ms() / 1000) as i64).await?;
    let auth = session["token"].as_str().ok_or(Error::InvalidInput)?;
    if crate::account::read_session().as_ref() != Some(session) { return Err(Error::SessionChanged); }
    let registration = client.join(&identity, auth, &bound.owner, now_ms() as i64, &certificates).await;
    if let Err(error) = &registration { tracing::warn!(reason = %error, "TrustRing registration failed; continuing device-list query"); }
    if crate::account::read_session().as_ref() != Some(session) { return Err(Error::SessionChanged); }
    let ring = client.pull(&identity.device_id, auth, &bound.owner, now_ms() as i64, &certificates).await?;
    if crate::account::read_session().as_ref() != Some(session) { return Err(Error::SessionChanged); }
    let local_key = PublicKey::from(identity.key.verifying_key());
    let registered = registration.as_ref().is_ok_and(|joined| joined.version <= ring.version)
        || ring.keys.iter().any(|key| key.key_id == identity.key_id() && key.public_key == local_key);
    Ok(Provisioned { identity, ring, registered, registration: registration.ok(), certificates })
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Status { pub validated: bool, pub keys_synced: bool, pub phase: &'static str }
struct Snapshot { fingerprint: [u8; 32], checked_ms: u64, until_ms: u64, status: Status, credentials: Option<std::sync::Arc<Provisioned>> }
fn state() -> &'static std::sync::Mutex<Option<Snapshot>> {
    static STATE: std::sync::OnceLock<std::sync::Mutex<Option<Snapshot>>> = std::sync::OnceLock::new();
    STATE.get_or_init(|| std::sync::Mutex::new(None))
}
pub fn status_for_session(session: &serde_json::Value, now_seconds: f64) -> Status {
    let pending = Status { validated: false, keys_synced: false, phase: "trust_ring_pending" };
    if !now_seconds.is_finite() || now_seconds <= 0.0 { return pending; }
    let instant = (now_seconds * 1000.0) as u64;
    let Ok(bound) = binding(session, instant) else { return pending; };
    let state = state().lock().unwrap_or_else(|e| e.into_inner());
    match state.as_ref() {
        Some(snapshot) if snapshot.fingerprint == bound.fingerprint && snapshot.checked_ms <= instant
            && snapshot.until_ms > instant && snapshot.until_ms <= snapshot.checked_ms.saturating_add(10 * 60_000) => snapshot.status,
        _ => pending,
    }
}
/// Account-bound, verified keys prepared for the OOB adapter. This snapshot
/// does not assert that a peer or an SCP transport has authenticated.
pub fn credentials_for_session(session: &serde_json::Value, now_seconds: f64) -> Option<std::sync::Arc<Provisioned>> {
    if !crate::ndsf::status_for_session(session, now_seconds).validated
        || !status_for_session(session, now_seconds).keys_synced { return None; }
    let bound = binding(session, (now_seconds * 1000.0) as u64).ok()?;
    let state = state().lock().unwrap_or_else(|e| e.into_inner());
    state.as_ref().filter(|snapshot| snapshot.fingerprint == bound.fingerprint)?.credentials.clone()
}
fn now_ms() -> u64 {
    std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).ok()
        .and_then(|time| u64::try_from(time.as_millis()).ok()).unwrap_or(0)
}
fn refresh_requested() -> &'static std::sync::atomic::AtomicBool {
    static REQUESTED: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);
    &REQUESTED
}
pub fn request_refresh() { refresh_requested().store(true, std::sync::atomic::Ordering::Release); }
pub fn spawn_worker() {
    use std::sync::atomic::{AtomicBool, Ordering};
    static STARTED: AtomicBool = AtomicBool::new(false);
    if STARTED.swap(true, Ordering::AcqRel) { return; }
    tokio::spawn(async {
        let mut retry: Option<([u8; 32], u64)> = None;
        let mut failures = 0u32;
        loop {
            if refresh_requested().swap(false, Ordering::AcqRel) {
                retry = None;
                *state().lock().unwrap_or_else(|e| e.into_inner()) = None;
            }
            let session = crate::account::read_session().unwrap_or(serde_json::Value::Null);
            let instant = now_ms();
            if let Ok(bound) = binding(&session, instant) {
                let authorized = crate::ndsf::status_for_session(&session, instant as f64 / 1000.0).validated;
                let waiting = retry.is_some_and(|(fingerprint, until)| fingerprint == bound.fingerprint && until > instant);
                if authorized && !waiting && !status_for_session(&session, instant as f64 / 1000.0).validated {
                    if retry.is_none_or(|(fingerprint, _)| fingerprint != bound.fingerprint) { failures = 0; }
                    *state().lock().unwrap_or_else(|e| e.into_inner()) = Some(Snapshot {
                        fingerprint: bound.fingerprint, checked_ms: instant, until_ms: instant.saturating_add(60_000),
                        status: Status { validated: false, keys_synced: false, phase: "trust_ring_provisioning" }, credentials: None });
                    let _ = crate::account::sync();
                    let result = provision(&session).await;
                    let finished = now_ms();
                    if crate::account::read_session().as_ref() == Some(&session) && binding(&session, finished).is_ok()
                        && crate::ndsf::status_for_session(&session, finished as f64 / 1000.0).validated {
                        let (status, credentials, delay) = match result {
                            Ok(credentials) => {
                                let registered = credentials.registered;
                                let delay = if registered { failures = 0; 10 * 60_000 } else {
                                    failures = failures.saturating_add(1);
                                    (5_000u64 << failures.saturating_sub(1).min(6)).min(5 * 60_000)
                                };
                                (Status { validated: registered, keys_synced: true,
                                    phase: if registered { "trust_ring_validated" } else { "trust_ring_keys_synced" } },
                                    Some(std::sync::Arc::new(credentials)), delay)
                            },
                            Err(error) => {
                                failures = failures.saturating_add(1);
                                tracing::warn!(reason = %error, "TrustRing provisioning failed");
                                (Status { validated: false, keys_synced: false, phase: "trust_ring_failed" }, None,
                                    (5_000u64 << failures.saturating_sub(1).min(6)).min(5 * 60_000))
                            },
                        };
                        let until = finished.saturating_add(delay).min(bound.expires_ms.saturating_sub(60_000));
                        retry = Some((bound.fingerprint, until));
                        *state().lock().unwrap_or_else(|e| e.into_inner()) = Some(Snapshot {
                            fingerprint: bound.fingerprint, checked_ms: finished, until_ms: until, status, credentials });
                        let _ = crate::account::sync();
                        tracing::info!(phase = status.phase, "TrustRing state changed");
                    } else {
                        *state().lock().unwrap_or_else(|e| e.into_inner()) = None;
                        retry = None;
                    }
                }
            } else {
                *state().lock().unwrap_or_else(|e| e.into_inner()) = None;
                retry = None;
            }
            tokio::time::sleep(Duration::from_secs(2)).await;
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;
    use p256::{ecdh::diffie_hellman, pkcs8::DecodePublicKey, SecretKey};
    use serde_json::json;

    fn certificates() -> (SigningKey, Certificates) {
        let signer = SigningKey::random(&mut OsRng);
        let encryption = SecretKey::random(&mut OsRng).public_key();
        let certificates = Certificates { signing: *signer.verifying_key(), encryption, version: 1_661_914_042_667 };
        (signer, certificates)
    }
    fn sign(signer: &SigningKey, fields: &[(&str, &str)]) -> String {
        let signature: Signature = signer.sign(&canonical(fields));
        STANDARD.encode(signature.to_der().as_bytes())
    }
    fn list(signer: &SigningKey, owner: &str, key: &str) -> PullData {
        let keys = vec![WireKey { key: key.to_string(), key_id: "synthetic-device".to_string() }];
        let raw = serde_json::to_string(&keys).unwrap();
        let signature = sign(signer, &[("list", &raw), ("ownerId", owner), ("version", "17")]);
        PullData { list: keys, owner_id: owner.to_string(), version: "17".to_string(), sign: signature }
    }

    #[test]
    fn signing_preserves_raw_values_and_uses_sorted_fields_and_der_signatures() {
        let identity = Identity::generate("synthetic-device").unwrap();
        let request = identity.join_request("Synthetic.Token==+/", 1_700_000_000_123).unwrap();
        let body = serde_json::to_value(&request).unwrap();
        assert_eq!(body["deviceType"], "0");
        assert_eq!(body["timestamp"], 1_700_000_000_123i64);
        assert_eq!(body.as_object().unwrap().len(), 6);
        let key = PublicKey::from_public_key_der(&STANDARD.decode(&request.pk).unwrap()).unwrap();
        assert_eq!(key, PublicKey::from(identity.key.verifying_key()));
        let input = canonical(&[("pk", "a=+/中"), ("auth", "x&y"), ("deviceId", "id")]);
        assert_eq!(input, "auth=x&y&deviceId=id&pk=a=+/中".as_bytes());
        let signature = Signature::from_der(&STANDARD.decode(&request.sign).unwrap()).unwrap();
        let input = canonical(&[("auth", &request.auth), ("deviceId", &request.device_id),
            ("deviceType", "0"), ("pk", &request.pk), ("timestamp", "1700000000123")]);
        identity.key.verifying_key().verify(&input, &signature).unwrap();
        assert!(identity.key.verifying_key().verify(b"changed", &signature).is_err());
        assert!(!format!("{request:?} {identity:?}").contains("Synthetic.Token"));
    }

    #[test]
    fn identity_can_be_restored_without_changing_registered_public_key() {
        let identity = Identity::generate("synthetic-device").unwrap();
        let restored = Identity::from_pkcs8("synthetic-device", &identity.private_pkcs8().unwrap()).unwrap();
        assert_eq!(identity.public_key().unwrap(), restored.public_key().unwrap());
        assert!(Identity::from_pkcs8("synthetic-device", b"bad private key").is_err());
    }

    #[test]
    fn business_success_and_string_versions_are_required() {
        for body in [br#"{"success":false,"data":{"version":"1","sign":"x"}}"#.as_slice(),
            br#"{"success":"true","data":{"version":"1","sign":"x"}}"#,
            br#"{"success":true,"success":false,"data":{"version":"1","sign":"x"}}"#,
            br#"{"success":true,"data":{"version":1,"sign":"x"}}"#,
            br#"{"success":true,"data":null}"#] {
            assert!(reply::<JoinData>(body).is_err());
        }
        for value in ["-1", "1.0", "1e3", "", "9223372036854775808"] { assert!(version(value).is_err()); }
        assert_eq!(version("1661914042667"), Ok(1_661_914_042_667));
    }

    #[test]
    fn registration_signature_binds_device_public_key_owner_and_version() {
        let (signer, certificates) = certificates();
        let identity = Identity::generate("synthetic-device").unwrap();
        let owner = owner_id("synthetic-account").unwrap();
        let pk = identity.public_key().unwrap();
        let signature = sign(&signer, &[("keyId", &identity.key_id()), ("pk", &pk),
            ("ownerId", &owner), ("version", "17")]);
        let body = serde_json::to_vec(&json!({"success":true,"data":{"version":"17","sign":signature}})).unwrap();
        assert_eq!(verify_registration(&body, &identity, &owner, &certificates).unwrap().version, 17);
        assert!(verify_registration(&body, &identity, "changed-owner", &certificates).is_err());
        assert!(verify_registration(&body, &Identity::generate("synthetic-device").unwrap(), &owner, &certificates).is_err());
    }

    #[test]
    fn signed_device_lists_reject_tampering_wrong_owners_and_duplicate_ids() {
        let (signer, certificates) = certificates();
        let owner = owner_id("synthetic-account").unwrap();
        let peer = SecretKey::random(&mut OsRng).public_key();
        use p256::elliptic_curve::sec1::ToEncodedPoint;
        let key = STANDARD.encode(peer.to_encoded_point(false).as_bytes());
        let ring = verify_ring(list(&signer, &owner, &key), &owner, &certificates).unwrap();
        assert_eq!(ring.keys[0].public_key, peer);
        assert_eq!(ring.keys[0].key_id, "synthetic-device");
        let der = STANDARD.encode(peer.to_public_key_der().unwrap().as_bytes());
        assert_eq!(verify_ring(list(&signer, &owner, &der), &owner, &certificates).unwrap().keys[0].public_key, peer);
        let mut tampered = list(&signer, &owner, &key);
        tampered.version = "18".to_string();
        assert!(verify_ring(tampered, &owner, &certificates).is_err());
        assert!(verify_ring(list(&signer, &owner, &key), "another-owner", &certificates).is_err());
        let mut duplicate = list(&signer, &owner, &key);
        duplicate.list.push(WireKey { key, key_id: "synthetic-device".to_string() });
        let raw = serde_json::to_string(&duplicate.list).unwrap();
        duplicate.sign = sign(&signer, &[("list", &raw), ("ownerId", &owner), ("version", "17")]);
        assert!(verify_ring(duplicate, &owner, &certificates).is_err());
    }

    #[test]
    fn oipc_header_and_ecdh_schedule_match_the_server_side_calculation() {
        let (_, mut certificates) = certificates();
        let server = SecretKey::random(&mut OsRng);
        certificates.encryption = server.public_key();
        let oipc = Oipc::new(&certificates).unwrap();
        let header: serde_json::Value = serde_json::from_str(&oipc.header).unwrap();
        let dsf = &header["dsf"];
        assert_eq!(dsf["version"], 1);
        assert_eq!(dsf["info"], "");
        assert_eq!(dsf["certVersion"], certificates.version);
        let peer = PublicKey::from_public_key_der(&STANDARD.decode(dsf["tmpPublicKey"].as_str().unwrap()).unwrap()).unwrap();
        let secret = diffie_hellman(server.to_nonzero_scalar(), peer.as_affine());
        let salt = STANDARD.decode(dsf["salt"].as_str().unwrap()).unwrap();
        assert_eq!(salt.len(), 32);
        let mut key = [0; 32];
        Hkdf::<Sha256>::new(Some(&salt), secret.raw_secret_bytes()).expand(&[], &mut key).unwrap();
        assert_eq!(key, oipc.key);
        let iv = [7; 12];
        let ciphertext = Aes256Gcm::new_from_slice(&key).unwrap().encrypt(Nonce::from_slice(&iv), b"synthetic payload".as_slice()).unwrap();
        assert_eq!(oipc.decrypt(&STANDARD.encode(&ciphertext), &STANDARD.encode(iv)).unwrap(), b"synthetic payload");
        let mut altered = ciphertext;
        altered[0] ^= 1;
        assert_eq!(oipc.decrypt(&STANDARD.encode(&altered), &STANDARD.encode(iv)), Err(Error::DecryptionFailed));
        assert!(oipc.decrypt("AAAA", "invalid").is_err());
        assert_ne!(Oipc::new(&certificates).unwrap().header, oipc.header);
    }

    #[test]
    fn real_certificate_fixture_requires_code_200_validity_and_the_pinned_issuer() {
        let fixture = include_bytes!("../certs/upgrade-20220831.json");
        assert_eq!(Certificates::decode(fixture, 1_798_280_000).unwrap().version, 1_661_914_042_667);
        assert!(Certificates::decode(fixture, 1_900_000_000).is_err());
        let mut invalid: serde_json::Value = serde_json::from_slice(fixture).unwrap();
        invalid["code"] = json!(201);
        assert!(Certificates::decode(&serde_json::to_vec(&invalid).unwrap(), 1_798_280_000).is_err());
        invalid["code"] = json!(200);
        invalid["data"]["cert4Sign"] = json!(std::str::from_utf8(CA).unwrap());
        assert!(Certificates::decode(&serde_json::to_vec(&invalid).unwrap(), 1_798_280_000).is_err());
    }

    #[test]
    fn encrypted_device_list_is_authenticated_before_any_key_is_accepted() {
        let (signer, certificates) = certificates();
        let owner = owner_id("synthetic-account").unwrap();
        use p256::elliptic_curve::sec1::ToEncodedPoint;
        let public_key = SecretKey::random(&mut OsRng).public_key();
        let key = STANDARD.encode(public_key.to_encoded_point(false).as_bytes());
        let data = list(&signer, &owner, &key);
        let raw = serde_json::to_vec(&json!({"list":data.list,"version":data.version,"ownerId":data.owner_id,"sign":data.sign})).unwrap();
        let oipc = Oipc { key: [9; 32], header: String::new() };
        let iv = [3; 12];
        let ciphertext = Aes256Gcm::new_from_slice(&oipc.key).unwrap().encrypt(Nonce::from_slice(&iv), raw.as_slice()).unwrap();
        let body = serde_json::to_vec(&json!({"success":true,"data":{"cipher":STANDARD.encode(&ciphertext),"iv":STANDARD.encode(iv)}})).unwrap();
        assert_eq!(decode_ring(&body, &oipc, &owner, &certificates).unwrap().keys[0].public_key, public_key);
        let encoded = serde_json::to_vec(&json!({"success":true,"data":json!({"cipher":STANDARD.encode(&ciphertext),"iv":STANDARD.encode(iv)}).to_string()})).unwrap();
        assert_eq!(decode_ring(&encoded, &oipc, &owner, &certificates).unwrap().version, 17);
        let wrong = Oipc { key: [8; 32], header: String::new() };
        assert!(decode_ring(&body, &wrong, &owner, &certificates).is_err());
        let plain = serde_json::to_vec(&json!({"success":true,"data":serde_json::from_slice::<serde_json::Value>(&raw).unwrap()})).unwrap();
        assert_eq!(decode_ring(&plain, &oipc, &owner, &certificates).unwrap().version, 17);
        assert!(decode_ring(&plain, &oipc, "wrong-owner", &certificates).is_err());
    }

    #[test]
    fn private_identity_storage_preserves_keys_and_rejects_other_scopes_and_links() {
        use std::os::unix::fs::{PermissionsExt, symlink};
        let directory = std::env::temp_dir().join(format!("oplus-trust-test-{}-{:016x}", std::process::id(), rand::random::<u64>()));
        std::fs::create_dir(&directory).unwrap();
        std::fs::set_permissions(&directory, std::fs::Permissions::from_mode(0o700)).unwrap();
        let path = directory.join("identity.json");
        let first = load_identity(&path, "synthetic-scope", "0_synthetic-device").unwrap();
        let second = load_identity(&path, "synthetic-scope", "0_synthetic-device").unwrap();
        assert_eq!(first.public_key().unwrap(), second.public_key().unwrap());
        assert_eq!(std::fs::metadata(&path).unwrap().permissions().mode() & 0o777, 0o600);
        assert!(load_identity(&path, "another-scope", "0_synthetic-device").is_err());
        let link = directory.join("link.json");
        symlink(&path, &link).unwrap();
        assert!(load_identity(&link, "synthetic-scope", "0_synthetic-device").is_err());
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o644)).unwrap();
        assert!(load_identity(&path, "synthetic-scope", "0_synthetic-device").is_err());
        std::fs::remove_dir_all(&directory).unwrap();
    }

    #[test]
    fn account_binding_changes_with_tokens_identity_and_expiry() {
        let session = json!({"brand":"Heytap","countryCode":"CN","token":"synthetic-token", "expirationDate":2000,
            "user":{"ssoId":"synthetic-account"}});
        let original = binding(&session, 1_000_000).unwrap();
        let mut changed = session.clone();
        changed["token"] = json!("new-token");
        let new = binding(&changed, 1_000_000).unwrap();
        assert_ne!(original.fingerprint, new.fingerprint);
        assert_eq!(original.scope, new.scope);
        changed["user"]["ssoId"] = json!("another-account");
        assert_ne!(original.scope, binding(&changed, 1_000_000).unwrap().scope);
        assert!(binding(&session, 1_950_000).is_err());
        assert!(binding(&serde_json::Value::Null, 1_000_000).is_err());
        assert!(!crate::account::auth_ready());
    }

    #[test]
    fn published_trust_cannot_survive_token_changes_expiry_or_clock_rollback() {
        let session = json!({"brand":"Heytap","countryCode":"CN","token":"synthetic-token", "expirationDate":2000,
            "user":{"ssoId":"synthetic-account"}});
        let bound = binding(&session, 1_000_000).unwrap();
        *state().lock().unwrap() = Some(Snapshot { fingerprint: bound.fingerprint, checked_ms: 1_000_000,
            until_ms: 1_600_000, status: Status { validated: true, keys_synced: true, phase: "trust_ring_validated" }, credentials: None });
        assert!(status_for_session(&session, 1000.0).validated);
        assert!(!status_for_session(&session, 999.0).validated);
        assert!(!status_for_session(&session, 1600.0).validated);
        assert!(!status_for_session(&serde_json::Value::Null, 1000.0).validated);
        let mut changed = session.clone();
        changed["token"] = json!("another-token");
        assert!(!status_for_session(&changed, 1000.0).validated);
        *state().lock().unwrap() = None;
    }
}
