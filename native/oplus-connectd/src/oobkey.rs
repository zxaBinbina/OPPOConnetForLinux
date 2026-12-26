//! Bounded wire messages for the observed OOB version 512 profile.
//!
//! Version selection is not account authentication. The transport must validate
//! the peer's account, TrustRing key, key-exchange signature and encrypted SCP
//! response before publishing an authenticated connection.
use aes_gcm::{aead::Aead, Aes256Gcm, KeyInit, Nonce};
use base64::{engine::general_purpose::STANDARD, Engine};
use hkdf::Hkdf;
use p256::{ecdsa::Signature as P256Signature, elliptic_curve::sec1::ToEncodedPoint,
    pkcs8::DecodePublicKey, PublicKey};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::fmt;

use crate::scp::{msg_type, ScpWrapData};

pub const VERSION_512: u16 = 512;
/// Local implementation budget, not an asserted official protocol maximum.
pub const MAX_BODY_BYTES: usize = 16 * 1024;
const MAX_KEY_ID_BYTES: usize = 256;
const MAX_OFFERED_VERSIONS: usize = 16;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Error {
    BodyTooLarge,
    MalformedMessage,
    InvalidField,
    UnsupportedVersion,
    UnsupportedOperation,
    UnexpectedMessageType,
    InvalidState,
    InvalidKey,
    InvalidProof,
    UnknownPeerKey,
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(match self {
            Self::BodyTooLarge => "OOB body exceeds implementation budget",
            Self::MalformedMessage => "invalid OOB JSON message",
            Self::InvalidField => "invalid OOB field format",
            Self::UnsupportedVersion => "unsupported OOB version",
            Self::UnsupportedOperation => "unsupported OOB operation",
            Self::UnexpectedMessageType => "unexpected OOB message type",
            Self::InvalidState => "unexpected OOB negotiation stage",
            Self::InvalidKey => "invalid OOB P-256 key",
            Self::InvalidProof => "OOB authentication failed",
            Self::UnknownPeerKey => "OOB peer key is absent from the verified TrustRing",
        })
    }
}

impl std::error::Error for Error {}

/// Opaque, fixed-length data from the observed profile. No key/proof meaning is
/// assigned to it, and Debug never prints bytes or their Base64 representation.
#[derive(Clone, PartialEq, Eq)]
pub struct OpaqueBytes<const N: usize>([u8; N]);

impl<const N: usize> OpaqueBytes<N> {
    pub fn new(bytes: [u8; N]) -> Self { Self(bytes) }
    pub fn as_bytes(&self) -> &[u8; N] { &self.0 }

    fn from_value(value: Option<Value>) -> Result<Self, Error> {
        let value = value.ok_or(Error::InvalidField)?;
        let encoded = value.as_str().ok_or(Error::InvalidField)?;
        if encoded.len() != N.div_ceil(3) * 4 { return Err(Error::InvalidField); }
        let decoded = STANDARD.decode(encoded).map_err(|_| Error::InvalidField)?;
        let bytes = decoded.try_into().map_err(|_| Error::InvalidField)?;
        Ok(Self(bytes))
    }
}

/// P-256 ECDSA signatures use DER on the wire, including in key-change proofs.
#[derive(Clone, PartialEq, Eq)]
pub struct Signature(Vec<u8>);
impl Signature {
    pub fn from_der(bytes: Vec<u8>) -> Result<Self, Error> {
        if bytes.len() > 72 || P256Signature::from_der(&bytes).is_err() { return Err(Error::InvalidProof); }
        Ok(Self(bytes))
    }
    pub fn as_bytes(&self) -> &[u8] { &self.0 }
    fn from_value(value: Option<Value>) -> Result<Self, Error> {
        let encoded = text(value)?;
        if encoded.len() > 96 { return Err(Error::InvalidField); }
        Self::from_der(STANDARD.decode(encoded).map_err(|_| Error::InvalidField)?)
    }
}
impl Serialize for Signature {
    fn serialize<S: serde::Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_str(&STANDARD.encode(&self.0))
    }
}
impl fmt::Debug for Signature {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result { f.write_str("Signature { redacted }") }
}

/// OOB key-change points omit the SEC1 0x04 prefix (0x140aa2fd8/0x140aa30d7).
pub fn encode_public_key(key: &PublicKey) -> OpaqueBytes<64> {
    OpaqueBytes::new(key.to_encoded_point(false).as_bytes()[1..].try_into().expect("P-256 point size"))
}
pub fn decode_public_key(bytes: &OpaqueBytes<64>) -> Result<PublicKey, Error> {
    let mut point = [0; 65];
    point[0] = 4;
    point[1..].copy_from_slice(bytes.as_bytes());
    PublicKey::from_sec1_bytes(&point).map_err(|_| Error::InvalidKey)
}

/// The phone's local wire format is the bare 64-byte P-256 point. Its service
/// signature verifier reconstructs SPKI before checking the registration proof.
#[derive(Clone, PartialEq, Eq)]
pub struct RegisteredKey(Vec<u8>);
impl RegisteredKey {
    pub fn from_public_key(key: &PublicKey) -> Result<Self, Error> {
        Ok(Self(encode_public_key(key).as_bytes().to_vec()))
    }
    pub fn public_key(&self) -> Result<PublicKey, Error> {
        match self.0.len() {
            64 => decode_public_key(&OpaqueBytes::new(self.0.as_slice().try_into().map_err(|_|Error::InvalidKey)?)),
            65 if self.0[0] == 4 => PublicKey::from_sec1_bytes(&self.0).map_err(|_|Error::InvalidKey),
            91 => PublicKey::from_public_key_der(&self.0).map_err(|_|Error::InvalidKey),
            _ => Err(Error::InvalidKey),
        }
    }
    fn from_value(value: Value) -> Result<Self, Error> {
        let encoded = value.as_str().ok_or(Error::InvalidField)?;
        if !matches!(encoded.len(),88|124) { return Err(Error::InvalidField); }
        let key=Self(STANDARD.decode(encoded).map_err(|_|Error::InvalidField)?);
        key.public_key()?; Ok(key)
    }
}
impl Serialize for RegisteredKey {
    fn serialize<S: serde::Serializer>(&self, serializer: S) -> Result<S::Ok,S::Error> {
        serializer.serialize_str(&STANDARD.encode(&self.0))
    }
}
impl fmt::Debug for RegisteredKey {
    fn fmt(&self,f:&mut fmt::Formatter<'_>)->fmt::Result { f.write_str("RegisteredKey { redacted }") }
}

/// 0x140ad43a4: salt is client||server and info is server||client, using
/// their Base64 text, rather than the decoded salts.
pub struct SessionKey([u8; 32]);
impl SessionKey {
    pub fn from_bytes(bytes: [u8; 32]) -> Self { Self(bytes) }
    pub(crate) fn as_bytes(&self) -> &[u8; 32] { &self.0 }
    pub fn derive(ikm: &[u8], client: &OpaqueBytes<32>, server: &OpaqueBytes<32>) -> Result<Self, Error> {
        if ikm.len() != 32 { return Err(Error::InvalidKey); }
        let c = STANDARD.encode(client.as_bytes());
        let s = STANDARD.encode(server.as_bytes());
        let mut key = [0; 32];
        Hkdf::<Sha256>::new(Some(format!("{c}{s}").as_bytes()), ikm)
            .expand(format!("{s}{c}").as_bytes(), &mut key).map_err(|_| Error::InvalidKey)?;
        Ok(Self(key))
    }
    fn proof_nonce(client: &OpaqueBytes<32>, server: &OpaqueBytes<32>) -> [u8; 12] {
        let input = format!("{}{}", STANDARD.encode(client.as_bytes()), STANDARD.encode(server.as_bytes()));
        Sha256::digest(input.as_bytes())[..12].try_into().expect("SHA-256 nonce size")
    }
    pub fn timestamp_proof(&self, client: &OpaqueBytes<32>, server: &OpaqueBytes<32>,
        timestamp: u64, offset: u64) -> Result<OpaqueBytes<24>, Error> {
        let value = timestamp.checked_add(offset).ok_or(Error::InvalidProof)?;
        let nonce = Self::proof_nonce(client, server);
        let cipher = Aes256Gcm::new_from_slice(&self.0).map_err(|_| Error::InvalidKey)?;
        let bytes = cipher.encrypt(Nonce::from_slice(&nonce), value.to_be_bytes().as_slice())
            .map_err(|_| Error::InvalidProof)?;
        Ok(OpaqueBytes::new(bytes.try_into().map_err(|_| Error::InvalidProof)?))
    }
    pub fn verify_timestamp(&self, client: &OpaqueBytes<32>, server: &OpaqueBytes<32>,
        timestamp: u64, offset: u64, proof: &OpaqueBytes<24>) -> Result<(), Error> {
        let expected = timestamp.checked_add(offset).ok_or(Error::InvalidProof)?;
        let nonce = Self::proof_nonce(client, server);
        let plaintext = Aes256Gcm::new_from_slice(&self.0).map_err(|_| Error::InvalidKey)?
            .decrypt(Nonce::from_slice(&nonce), proof.as_bytes().as_slice()).map_err(|_| Error::InvalidProof)?;
        if plaintext.as_slice() != expected.to_be_bytes() { return Err(Error::InvalidProof); }
        Ok(())
    }
}
impl fmt::Debug for SessionKey {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result { f.write_str("SessionKey { redacted }") }
}
impl Drop for SessionKey { fn drop(&mut self) { self.0.fill(0); } }

pub const SERVER_TIMESTAMP_OFFSET: u64 = 3_600_000;
pub const CLIENT_TIMESTAMP_OFFSET: u64 = 7_200_000;

/// Diagnostics retain only known field names, types and lengths, never values.
pub fn diagnostic_shape(message: &ScpWrapData) -> String {
    if message.data.len() > MAX_BODY_BYTES { return "oversized".into(); }
    let Ok(Value::Object(fields)) = serde_json::from_slice::<Value>(&message.data) else {
        return "non-json".into();
    };
    let names = ["ver", "id", "keyId", "keyListVer", "type", "region", "salt", "ts", "ets", "tpk", "tpks", "pk", "pkv", "pks"];
    let op = fields.get("op").and_then(Value::as_u64).filter(|value| matches!(value, 0 | 1 | 200..=205));
    let mut shape = vec![format!("op={op:?}")];
    for name in names {
        if let Some(value) = fields.get(name) {
            let kind = match value {
                Value::String(value) => format!("string({})", value.len()),
                Value::Array(value) => format!("array({})", value.len()),
                Value::Object(value) => format!("object({})", value.len()),
                Value::Number(_) => "number".into(),
                Value::Bool(_) => "boolean".into(),
                Value::Null => "null".into(),
            };
            shape.push(format!("{name}:{kind}"));
        }
    }
    shape.join(",")
}

/// Phone x8.i.s/v and account.negotiate.v2.d: temporary point text first,
/// followed by the sender's salt and the peer's salt, all as Base64 text.
pub fn key_change_signing_input(own_salt: &OpaqueBytes<32>, peer_salt: &OpaqueBytes<32>,
    public_key: &OpaqueBytes<64>) -> Vec<u8> {
    format!("{}{}{}", STANDARD.encode(public_key.as_bytes()), STANDARD.encode(own_salt.as_bytes()),
        STANDARD.encode(peer_salt.as_bytes())).into_bytes()
}

pub struct SessionKeys { key: SessionKey, iv: [u8; 12] }
impl SessionKeys {
    pub(crate) fn new(key: SessionKey, iv: [u8; 12]) -> Self { Self { key, iv } }
    pub fn encrypt_scp(&self, plaintext: &[u8]) -> Result<Vec<u8>, Error> {
        if plaintext.len() > 65519 { return Err(Error::BodyTooLarge); }
        Aes256Gcm::new_from_slice(self.key.as_bytes()).map_err(|_| Error::InvalidKey)?
            .encrypt(Nonce::from_slice(&self.iv), plaintext).map_err(|_| Error::InvalidProof)
    }
    pub fn decrypt_scp(&self, ciphertext: &[u8]) -> Result<Vec<u8>, Error> {
        if !(16..=65535).contains(&ciphertext.len()) { return Err(Error::InvalidField); }
        Aes256Gcm::new_from_slice(self.key.as_bytes()).map_err(|_| Error::InvalidKey)?
            .decrypt(Nonce::from_slice(&self.iv), ciphertext).map_err(|_| Error::InvalidProof)
    }
}
impl fmt::Debug for SessionKeys {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result { f.write_str("SessionKeys { redacted }") }
}

impl<const N: usize> Serialize for OpaqueBytes<N> {
    fn serialize<S: serde::Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_str(&STANDARD.encode(self.0.as_slice()))
    }
}

impl<const N: usize> fmt::Debug for OpaqueBytes<N> {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("OpaqueBytes").field("length", &N).finish_non_exhaustive()
    }
}

/// The Hello account identifier is SHA-256(UTF-8 ssoId || the raw 32-byte salt).
/// 0x140ad8cd8 hashes these slices in this order. Both directions in the two
/// captured official sessions match this derivation; it is separate from the 24-bit AD.
/// Matching this identifier alone does not establish possession of a device key.
pub fn derive_account_id(account: &str, salt: &OpaqueBytes<32>) -> Result<OpaqueBytes<32>, Error> {
    if account.is_empty() || account.len() > 256 || account.bytes().any(|byte| byte.is_ascii_control()) {
        return Err(Error::InvalidField);
    }
    let mut hash = Sha256::new();
    hash.update(account.as_bytes());
    hash.update(salt.as_bytes());
    Ok(OpaqueBytes::new(hash.finalize().into()))
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct ClientVersion { pub ver: Vec<u16> }

impl Default for ClientVersion {
    fn default() -> Self { Self { ver: vec![VERSION_512] } }
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct ServerVersion { pub ver: u16 }

#[derive(Clone, Serialize, PartialEq, Eq)]
pub struct ClientHello {
    pub id: OpaqueBytes<32>,
    #[serde(rename = "keyId")]
    pub key_id: String,
    #[serde(rename = "keyListVer")]
    pub key_list_ver: u64,
    #[serde(rename = "type")]
    pub account_type: u32,
    pub region: String,
    pub salt: OpaqueBytes<32>,
    pub ts: u64,
}

#[derive(Clone, Serialize, PartialEq, Eq)]
pub struct ServerHello {
    pub id: OpaqueBytes<32>,
    #[serde(rename = "keyId")]
    pub key_id: String,
    #[serde(rename = "keyListVer")]
    pub key_list_ver: u64,
    #[serde(rename = "type")]
    pub account_type: u32,
    pub salt: OpaqueBytes<32>,
    #[serde(serialize_with = "serialize_optional_proof")]
    pub ets: Option<OpaqueBytes<24>>,
}

fn serialize_optional_proof<S: serde::Serializer>(value: &Option<OpaqueBytes<24>>, serializer: S) -> Result<S::Ok, S::Error> {
    match value { Some(proof) => proof.serialize(serializer), None => serializer.serialize_str("") }
}

#[derive(Clone, Serialize, PartialEq, Eq)]
pub struct KeyChange {
    pub tpk: OpaqueBytes<64>,
    pub tpks: Signature,
    pub pk: Option<RegisteredKey>,
    pub pkv: u64,
    pub pks: Option<Signature>,
}

#[derive(Clone, Serialize, PartialEq, Eq)]
pub struct ClientHandshakeFinished { pub ets: OpaqueBytes<24> }

macro_rules! private_debug {
    ($($name:ident),+ $(,)?) => { $(
        impl fmt::Debug for $name {
            fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
                f.write_str(concat!(stringify!($name), " { fields: [redacted] }"))
            }
        }
    )+ };
}
private_debug!(ClientHello, ServerHello, ClientHandshakeFinished, KeyChange);

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Message {
    ClientVersion(ClientVersion),
    ServerVersion(ServerVersion),
    ClientHello(ClientHello),
    ServerHello(ServerHello),
    ClientKeyChange(KeyChange),
    ServerKeyChange(KeyChange),
    ClientHandshakeFinished(ClientHandshakeFinished),
}

// Keep deserialization private: public decoding returns only the fixed Error
// labels above, including for bad types, missing fields and duplicate fields.
// Unknown extension fields are ignored without retaining their names or values.
#[derive(Deserialize)]
struct Wire {
    op: u16,
    ver: Option<Value>,
    id: Option<Value>,
    #[serde(rename = "keyId")]
    key_id: Option<Value>,
    #[serde(rename = "keyListVer")]
    key_list_ver: Option<Value>,
    #[serde(rename = "type")]
    account_type: Option<Value>,
    region: Option<Value>,
    salt: Option<Value>,
    ts: Option<Value>,
    ets: Option<Value>,
    tpk: Option<Value>,
    tpks: Option<Value>,
    pk: Option<Value>,
    pkv: Option<Value>,
    pks: Option<Value>,
}

fn integer(value: Option<Value>) -> Result<u64, Error> {
    value.and_then(|value| value.as_u64()).ok_or(Error::InvalidField)
}

fn text(value: Option<Value>) -> Result<String, Error> {
    match value { Some(Value::String(value)) => Ok(value), _ => Err(Error::InvalidField) }
}

fn key_id_valid(value: &str) -> bool {
    !value.is_empty() && value.len() <= MAX_KEY_ID_BYTES && !value.bytes().any(|byte| byte.is_ascii_control())
}

fn region_valid(value: &str) -> bool {
    value.len() == 2 && value.bytes().all(|byte| byte.is_ascii_uppercase())
}

fn validate_version_offer(versions: &[u16]) -> Result<(), Error> {
    if versions.is_empty() || versions.len() > MAX_OFFERED_VERSIONS || !versions.contains(&VERSION_512) {
        return Err(Error::UnsupportedVersion);
    }
    let distinct: std::collections::BTreeSet<_> = versions.iter().copied().collect();
    if distinct.len() != versions.len() {return Err(Error::InvalidField);}
    Ok(())
}

impl Message {
    pub fn decode(message: &ScpWrapData) -> Result<Self, Error> {
        if message.data.len() > MAX_BODY_BYTES { return Err(Error::BodyTooLarge); }
        if !matches!(message.msg_type, msg_type::OOBKEY_BUILD | msg_type::OOBKEY_PROCESS) {
            return Err(Error::UnexpectedMessageType);
        }
        let wire: Wire = serde_json::from_slice(&message.data).map_err(|_| Error::MalformedMessage)?;
        let decoded = match (message.msg_type, wire.op) {
            (msg_type::OOBKEY_BUILD, 0) => {
                let offered = wire.ver.ok_or(Error::InvalidField)?;
                let versions = offered.as_array().ok_or(Error::InvalidField)?;
                if versions.is_empty() || versions.len() > MAX_OFFERED_VERSIONS { return Err(Error::UnsupportedVersion); }
                let versions=versions.iter().map(|value|value.as_u64().and_then(|version|u16::try_from(version).ok())
                    .ok_or(Error::InvalidField)).collect::<Result<Vec<_>,_>>()?;
                validate_version_offer(&versions)?;
                Self::ClientVersion(ClientVersion {ver:versions})
            }
            (msg_type::OOBKEY_PROCESS, 1) => {
                if integer(wire.ver)? != u64::from(VERSION_512) { return Err(Error::UnsupportedVersion); }
                Self::ServerVersion(ServerVersion { ver: VERSION_512 })
            }
            (msg_type::OOBKEY_PROCESS, 200) => Self::ClientHello(ClientHello {
                id: OpaqueBytes::from_value(wire.id)?, key_id: text(wire.key_id)?,
                key_list_ver: integer(wire.key_list_ver)?,
                account_type: integer(wire.account_type)?.try_into().map_err(|_| Error::InvalidField)?,
                region: text(wire.region)?, salt: OpaqueBytes::from_value(wire.salt)?, ts: integer(wire.ts)?,
            }),
            (msg_type::OOBKEY_PROCESS, 201) => Self::ServerHello(ServerHello {
                id: OpaqueBytes::from_value(wire.id)?, key_id: text(wire.key_id)?,
                key_list_ver: integer(wire.key_list_ver)?,
                account_type: integer(wire.account_type)?.try_into().map_err(|_| Error::InvalidField)?,
                salt: OpaqueBytes::from_value(wire.salt)?,
                ets: match wire.ets { None | Some(Value::Null) => None,
                    Some(Value::String(ref value)) if value.is_empty() => None,
                    value => Some(OpaqueBytes::from_value(value)?) },
            }),
            (msg_type::OOBKEY_PROCESS, op @ (202 | 203)) => {
                let value = KeyChange {
                    tpk: OpaqueBytes::from_value(wire.tpk)?, tpks: Signature::from_value(wire.tpks)?,
                    pk: wire.pk.map(RegisteredKey::from_value).transpose()?,
                    pkv: wire.pkv.map(|value| integer(Some(value))).transpose()?.unwrap_or(0),
                    pks: wire.pks.map(|value| Signature::from_value(Some(value))).transpose()?,
                };
                if op == 202 { Self::ClientKeyChange(value) } else { Self::ServerKeyChange(value) }
            },
            (msg_type::OOBKEY_PROCESS, 204) => Self::ClientHandshakeFinished(ClientHandshakeFinished {
                ets: OpaqueBytes::from_value(wire.ets)?,
            }),
            (_, 0 | 1 | 200 | 201 | 202 | 203 | 204) => return Err(Error::UnexpectedMessageType),
            _ => return Err(Error::UnsupportedOperation),
        };
        decoded.validate()?;
        Ok(decoded)
    }

    fn validate(&self) -> Result<(), Error> {
        match self {
            Self::ClientVersion(version) => validate_version_offer(&version.ver),
            Self::ServerVersion(version) if version.ver != VERSION_512 => Err(Error::UnsupportedVersion),
            Self::ClientHello(hello) if !key_id_valid(&hello.key_id) || !region_valid(&hello.region) => Err(Error::InvalidField),
            Self::ServerHello(hello) if !key_id_valid(&hello.key_id) => Err(Error::InvalidField),
            Self::ClientKeyChange(change) | Self::ServerKeyChange(change) => {
                if change.pkv > i64::MAX as u64 {return Err(Error::InvalidField);}
                decode_public_key(&change.tpk)?;
                if let Some(key) = change.pk.as_ref() { key.public_key()?; }
                Ok(())
            },
            _ => Ok(()),
        }
    }

    pub fn encode(&self) -> Result<ScpWrapData, Error> {
        #[derive(Serialize)]
        struct Tagged<'a, T> { op: u16, #[serde(flatten)] body: &'a T }
        fn body<T: Serialize>(op: u16, value: &T) -> Result<Vec<u8>, Error> {
            serde_json::to_vec(&Tagged { op, body: value }).map_err(|_| Error::MalformedMessage)
        }
        self.validate()?;
        let (kind, data) = match self {
            Self::ClientVersion(value) => (msg_type::OOBKEY_BUILD, body(0, value)?),
            Self::ServerVersion(value) => (msg_type::OOBKEY_PROCESS, body(1, value)?),
            Self::ClientHello(value) => (msg_type::OOBKEY_PROCESS, body(200, value)?),
            Self::ServerHello(value) => (msg_type::OOBKEY_PROCESS, body(201, value)?),
            Self::ClientKeyChange(value) => (msg_type::OOBKEY_PROCESS, body(202, value)?),
            Self::ServerKeyChange(value) => (msg_type::OOBKEY_PROCESS, body(203, value)?),
            Self::ClientHandshakeFinished(value) => (msg_type::OOBKEY_PROCESS, body(204, value)?),
        };
        if data.len() > MAX_BODY_BYTES { return Err(Error::BodyTooLarge); }
        Ok(ScpWrapData { msg_type: kind, data })
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum VersionStage { New, AwaitingServerVersion, VersionSelected, Rejected }

#[derive(Debug)]
pub struct ClientVersionNegotiation { stage: VersionStage }

impl Default for ClientVersionNegotiation {
    fn default() -> Self { Self { stage: VersionStage::New } }
}

impl ClientVersionNegotiation {
    pub fn stage(&self) -> VersionStage { self.stage }
    pub fn selected_version(&self) -> Option<u16> {
        (self.stage == VersionStage::VersionSelected).then_some(VERSION_512)
    }

    pub fn begin(&mut self) -> Result<ScpWrapData, Error> {
        if self.stage != VersionStage::New {
            self.stage = VersionStage::Rejected;
            return Err(Error::InvalidState);
        }
        let message = Message::ClientVersion(ClientVersion::default()).encode()?;
        self.stage = VersionStage::AwaitingServerVersion;
        Ok(message)
    }

    pub fn accept_server_version(&mut self, reply: &ScpWrapData) -> Result<u16, Error> {
        if self.stage != VersionStage::AwaitingServerVersion {
            self.stage = VersionStage::Rejected;
            return Err(Error::InvalidState);
        }
        match Message::decode(reply) {
            Ok(Message::ServerVersion(_)) => {
                self.stage = VersionStage::VersionSelected;
                Ok(VERSION_512)
            }
            result => {
                self.stage = VersionStage::Rejected;
                Err(result.err().unwrap_or(Error::InvalidState))
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hello_identifier_uses_raw_salt_and_sso_id_without_the_discovery_prefix() {
        let salt = OpaqueBytes::new(std::array::from_fn(|index| index as u8));
        let id = derive_account_id("synthetic-account", &salt).unwrap();
        assert_eq!(hex::encode(id.as_bytes()), "4c5dadf0f6cbedfe1dd075cb277a3d225e9e038b247ecd78c1a47d4fb08bac86");
        assert_ne!(id, derive_account_id("synthetic-account", &OpaqueBytes::new([0; 32])).unwrap());
        assert_ne!(id, derive_account_id("another-account", &salt).unwrap());
    }

    #[test]
    fn hello_identifier_rejects_missing_or_unbounded_account_inputs() {
        let salt = OpaqueBytes::new([0; 32]);
        for account in [String::new(), "a".repeat(257), "bad\naccount".to_string()] {
            assert_eq!(derive_account_id(&account, &salt), Err(Error::InvalidField));
        }
    }

    #[test]
    fn key_change_signature_matches_independent_openssl_tpk_first_vector() {
        use p256::ecdsa::{signature::Verifier, VerifyingKey};
        let public=hex::decode("3059301306072a8648ce3d020106082a8648ce3d030107034200047e82334d9c969e3c394cfeb40af24d850038a9ab65b7ab8270aff86869fe626e906122d5a82c1c436c679b12ff53b33fa19e4c1a1249d61406d829280f201371").unwrap();
        let signature=hex::decode("3045022100d137a7efccfc23564bf67b930ea2baba1116bacc21ada0556e50dee5818b2d5702202ebf0d23bd9c873c71d0de9ba30abd00df447229e348670d5ff0ae7258b4e7f7").unwrap();
        let key=VerifyingKey::from(PublicKey::from_public_key_der(&public).unwrap());
        let signature=P256Signature::from_der(&signature).unwrap();
        let client=OpaqueBytes::new([17;32]); let server=OpaqueBytes::new([34;32]); let temporary=OpaqueBytes::new([51;64]);
        key.verify(&key_change_signing_input(&client,&server,&temporary),&signature).unwrap();
        let old_order=format!("{}{}{}",STANDARD.encode(client.as_bytes()),STANDARD.encode(server.as_bytes()),STANDARD.encode(temporary.as_bytes()));
        assert!(key.verify(old_order.as_bytes(),&signature).is_err());
    }
    #[test]
    fn hkdf_and_timestamp_proofs_match_independent_python_vectors() {
        let client = OpaqueBytes::new([17; 32]);
        let server = OpaqueBytes::new([34; 32]);
        let input: [u8; 32] = std::array::from_fn(|index| index as u8);
        let key = SessionKey::derive(&input, &client, &server).unwrap();
        assert_eq!(hex::encode(key.as_bytes()), "c8a3176327bd2e02d402b68e5256fe5f7664989745b6a7b1352f5c0d1f8297a4");
        let timestamp = 1_700_000_000_123;
        let proof = key.timestamp_proof(&client, &server, timestamp, SERVER_TIMESTAMP_OFFSET).unwrap();
        assert_eq!(hex::encode(proof.as_bytes()), "c4e220b37356bdc6c1279b100d6ab338a36572733fd011c3");
        let finished = key.timestamp_proof(&client, &server, timestamp, CLIENT_TIMESTAMP_OFFSET).unwrap();
        assert_eq!(hex::encode(finished.as_bytes()), "c4e220b37319ae46f60fb4201a6f0b057dde81b03adab0d7");
        key.verify_timestamp(&client, &server, timestamp, SERVER_TIMESTAMP_OFFSET, &proof).unwrap();
        assert!(key.verify_timestamp(&server, &client, timestamp, SERVER_TIMESTAMP_OFFSET, &proof).is_err());
        assert!(key.verify_timestamp(&client, &server, timestamp + 1, SERVER_TIMESTAMP_OFFSET, &proof).is_err());
        assert!(key.verify_timestamp(&client, &server, timestamp, CLIENT_TIMESTAMP_OFFSET, &proof).is_err());
        let mut altered = *proof.as_bytes(); altered[23] ^= 1;
        assert!(key.verify_timestamp(&client, &server, timestamp, SERVER_TIMESTAMP_OFFSET, &OpaqueBytes::new(altered)).is_err());
        assert!(key.timestamp_proof(&client, &server, u64::MAX, 1).is_err());
    }

    #[test]
    fn scp_cipher_rejects_tampering_and_key_change_points_are_validated() {
        let cipher = SessionKeys::new(SessionKey::from_bytes([9; 32]), [3; 12]);
        let encrypted = cipher.encrypt_scp(b"authenticated synthetic SCP response").unwrap();
        assert_eq!(cipher.decrypt_scp(&encrypted).unwrap(), b"authenticated synthetic SCP response");
        let mut altered = encrypted; altered[0] ^= 1;
        assert!(cipher.decrypt_scp(&altered).is_err());
        let private = p256::SecretKey::random(&mut rand::rngs::OsRng);
        assert_eq!(decode_public_key(&encode_public_key(&private.public_key())).unwrap(), private.public_key());
        assert!(decode_public_key(&OpaqueBytes::new([0; 64])).is_err());
        assert!(!format!("{cipher:?}").contains(&STANDARD.encode([9; 32])));
    }
    use serde_json::json;

    fn process(value: Value) -> ScpWrapData {
        ScpWrapData { msg_type: msg_type::OOBKEY_PROCESS, data: serde_json::to_vec(&value).unwrap() }
    }
    fn client() -> Message {
        Message::ClientHello(ClientHello {
            id: OpaqueBytes::new([1; 32]), key_id: "synthetic-client-private-key-id".into(),
            key_list_ver: 0, account_type: 1, region: "ZZ".into(), salt: OpaqueBytes::new([2; 32]), ts: 123456789,
        })
    }
    fn server() -> Message {
        Message::ServerHello(ServerHello {
            id: OpaqueBytes::new([3; 32]), key_id: "synthetic-server-private-key-id".into(),
            key_list_ver: 0, account_type: 1, salt: OpaqueBytes::new([4; 32]), ets: Some(OpaqueBytes::new([5; 24])),
        })
    }
    fn value(message: Message) -> Value { serde_json::from_slice(&message.encode().unwrap().data).unwrap() }

    #[test]
    fn client_offer_is_build_with_one_integer_version_and_accepts_scalar_reply() {
        let mut negotiation = ClientVersionNegotiation::default();
        let offer = negotiation.begin().unwrap();
        assert_eq!(offer.msg_type, msg_type::OOBKEY_BUILD);
        assert_eq!(offer.data, br#"{"op":0,"ver":[512]}"#);
        assert_eq!(negotiation.stage(), VersionStage::AwaitingServerVersion);
        assert_eq!(negotiation.accept_server_version(&process(json!({"op":1,"ver":512}))), Ok(512));
        assert_eq!(negotiation.stage(), VersionStage::VersionSelected);
        assert_eq!(negotiation.selected_version(), Some(512));
    }

    #[test]
    fn inbound_phone_version_list_selects_the_supported_profile_without_downgrading() {
        let offer=ScpWrapData {msg_type:msg_type::OOBKEY_BUILD,data:br#"{"op":0,"ver":[256,512]}"#.to_vec()};
        assert_eq!(Message::decode(&offer).unwrap(),Message::ClientVersion(ClientVersion {ver:vec![256,512]}));
        for versions in [vec![256],vec![512,512],(0..17).chain([512]).collect()] {
            let bad=Message::ClientVersion(ClientVersion {ver:versions});
            assert!(bad.encode().is_err());
        }
    }
    #[test]
    fn unsupported_or_mistyped_versions_cannot_be_selected() {
        for version in [json!([512]), json!("512"), json!(512.0), json!(true), json!(513), Value::Null] {
            let mut negotiation = ClientVersionNegotiation::default();
            negotiation.begin().unwrap();
            assert!(negotiation.accept_server_version(&process(json!({"op":1,"ver":version}))).is_err());
            assert_eq!(negotiation.stage(), VersionStage::Rejected);
            assert_eq!(negotiation.selected_version(), None);
        }
        for version in [json!(512), json!([512.0]), json!([true]), json!(["512"]), json!([]), json!([512,512]), json!([513])] {
            let message = ScpWrapData { msg_type: msg_type::OOBKEY_BUILD,
                data: serde_json::to_vec(&json!({"op":0,"ver":version})).unwrap() };
            assert!(Message::decode(&message).is_err());
        }
    }

    #[test]
    fn cross_stage_or_wrong_outer_type_replies_fail_closed() {
        let reply = process(json!({"op":1,"ver":512}));
        let mut negotiation = ClientVersionNegotiation::default();
        assert_eq!(negotiation.accept_server_version(&reply), Err(Error::InvalidState));
        assert_eq!(negotiation.selected_version(), None);
        let mut negotiation = ClientVersionNegotiation::default();
        negotiation.begin().unwrap();
        assert_eq!(negotiation.accept_server_version(&server().encode().unwrap()), Err(Error::InvalidState));
        assert_eq!(negotiation.stage(), VersionStage::Rejected);
        assert!(negotiation.begin().is_err());
        let mut wrong_outer = reply;
        wrong_outer.msg_type = msg_type::OOBKEY_BUILD;
        assert_eq!(Message::decode(&wrong_outer), Err(Error::UnexpectedMessageType));
    }

    #[test]
    fn observed_process_fields_roundtrip_with_camelcase_names_and_opaque_bytes() {
        for message in [client(), server(), Message::ClientHandshakeFinished(ClientHandshakeFinished { ets: OpaqueBytes::new([6;24]) })] {
            let encoded = message.encode().unwrap();
            assert_eq!(encoded.msg_type, msg_type::OOBKEY_PROCESS);
            assert_eq!(Message::decode(&encoded).unwrap(), message);
            let fields: Value = serde_json::from_slice(&encoded.data).unwrap();
            if fields["op"] != 204 {
                assert!(fields.get("keyId").is_some() && fields.get("keyListVer").is_some() && fields.get("type").is_some());
                assert!(fields.get("key_id").is_none() && fields.get("account_type").is_none());
            }
        }
        assert_eq!(OpaqueBytes::new([7;32]).as_bytes().len(), 32);
    }

    #[test]
    fn required_fields_types_and_text_budgets_are_checked() {
        for (message, fields) in [(client(), vec!["id","keyId","keyListVer","type","region","salt","ts"]),
                                  (server(), vec!["id","keyId","keyListVer","type","salt"])] {
            for field in fields {
                let mut missing = value(message.clone()); missing.as_object_mut().unwrap().remove(field);
                assert!(Message::decode(&process(missing)).is_err());
            }
        }
        for absent in [None, Some(Value::Null), Some(json!(""))] {
            let mut hello=value(server());
            hello.as_object_mut().unwrap().remove("ets");
            if let Some(value)=absent {hello["ets"]=value;}
            assert!(matches!(Message::decode(&process(hello)).unwrap(), Message::ServerHello(ServerHello {ets:None,..})));
        }
        for (field, bad) in [("type", json!(true)), ("keyListVer", json!(0.0)), ("ts", json!(-1)),
                             ("keyId", json!("x".repeat(MAX_KEY_ID_BYTES+1))), ("keyId", json!("private\nvalue")),
                             ("region", json!("ZZZ")), ("region", json!("zz")), ("keyId", json!(null))] {
            let mut message = value(client()); message[field] = bad;
            assert!(Message::decode(&process(message)).is_err());
        }
    }

    #[test]
    fn opaque_fields_require_canonical_base64_and_observed_lengths() {
        for (field, bad) in [("id", "!".repeat(44)), ("id", STANDARD.encode([1;31])),
                             ("salt", STANDARD.encode([2;33]))] {
            let mut message = value(client()); message[field] = json!(bad);
            assert_eq!(Message::decode(&process(message)), Err(Error::InvalidField));
        }
        let mut message = value(client());
        let mut noncanonical = STANDARD.encode([1;32]).into_bytes();
        let at = noncanonical.len()-2; noncanonical[at] = b'F';
        message["id"] = json!(String::from_utf8(noncanonical).unwrap());
        assert_eq!(Message::decode(&process(message)), Err(Error::InvalidField));
        let mut message = value(server()); message["ets"] = json!(STANDARD.encode([1;23]));
        assert_eq!(Message::decode(&process(message)), Err(Error::InvalidField));
    }

    #[test]
    fn unknown_extensions_are_ignored_but_duplicate_fields_and_incomplete_bodies_are_rejected() {
        let mut message = value(client());
        message["future_extension"] = json!({"private-extension-value":[1,2,3]});
        let decoded = Message::decode(&process(message)).unwrap();
        assert_eq!(decoded, client());
        assert!(!String::from_utf8(decoded.encode().unwrap().data).unwrap().contains("future_extension"));
        for data in [b"{".as_slice(), br#"{"op":1,"op":1,"ver":512}"#.as_slice(),
                     br#"{"op":1.0,"ver":512}"#.as_slice(), br#"{"op":true,"ver":512}"#.as_slice(),
                     br#"{"op":1,"ver":512} extra"#.as_slice()] {
            assert!(Message::decode(&ScpWrapData { msg_type: msg_type::OOBKEY_PROCESS, data:data.to_vec() }).is_err());
        }
        assert_eq!(Message::decode(&process(json!({"op":999}))), Err(Error::UnsupportedOperation));
    }

    #[test]
    fn input_budget_finished_and_debug_never_leak_or_authenticate_values() {
        let large = ScpWrapData { msg_type: msg_type::OOBKEY_PROCESS, data:vec![b' ';MAX_BODY_BYTES+1] };
        assert_eq!(Message::decode(&large), Err(Error::BodyTooLarge));
        let finished = ScpWrapData { msg_type:msg_type::OOBKEY_FINISHED, data:vec![0;12] };
        assert_eq!(Message::decode(&finished), Err(Error::UnexpectedMessageType));
        let mut negotiation = ClientVersionNegotiation::default(); negotiation.begin().unwrap();
        assert!(negotiation.accept_server_version(&finished).is_err());
        assert_eq!(negotiation.selected_version(), None);
        let debug = format!("{:?} {:?} {:?}", client(), server(), OpaqueBytes::new([1;32]));
        for private in ["synthetic-client-private-key-id", "synthetic-server-private-key-id", "123456789",
                        &STANDARD.encode([1;32]), &STANDARD.encode([2;32]), &STANDARD.encode([5;24])] {
            assert!(!debug.contains(private));
        }
        let invalid = process(json!({"op":200,"keyId":"synthetic-invalid-private-value"}));
        let error = Message::decode(&invalid).unwrap_err();
        assert!(!format!("{error} {error:?}").contains("synthetic-invalid-private-value"));
    }
}
