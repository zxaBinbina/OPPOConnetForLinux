//! Bounded wire messages for the observed OOB version 512 profile.
//!
//! Version selection is not account authentication. The caller still needs
//! validated TrustRing credentials and a recovered proof/key schedule. The
//! observed 12-byte OobkeyFinished body is deliberately not interpreted here.
use base64::{engine::general_purpose::STANDARD, Engine};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::fmt;

use crate::scp::{msg_type, ScpWrapData};

pub const VERSION_512: u16 = 512;
/// Local implementation budget, not an asserted official protocol maximum.
pub const MAX_BODY_BYTES: usize = 16 * 1024;
const MAX_KEY_ID_BYTES: usize = 256;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Error {
    BodyTooLarge,
    MalformedMessage,
    InvalidField,
    UnsupportedVersion,
    UnsupportedOperation,
    UnexpectedMessageType,
    InvalidState,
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
    pub ets: OpaqueBytes<24>,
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
private_debug!(ClientHello, ServerHello, ClientHandshakeFinished);

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Message {
    ClientVersion(ClientVersion),
    ServerVersion(ServerVersion),
    ClientHello(ClientHello),
    ServerHello(ServerHello),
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
                if versions.len() != 1 { return Err(Error::UnsupportedVersion); }
                let version = versions[0].as_u64().ok_or(Error::InvalidField)?;
                if version != u64::from(VERSION_512) { return Err(Error::UnsupportedVersion); }
                Self::ClientVersion(ClientVersion::default())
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
                salt: OpaqueBytes::from_value(wire.salt)?, ets: OpaqueBytes::from_value(wire.ets)?,
            }),
            (msg_type::OOBKEY_PROCESS, 204) => Self::ClientHandshakeFinished(ClientHandshakeFinished {
                ets: OpaqueBytes::from_value(wire.ets)?,
            }),
            (_, 0 | 1 | 200 | 201 | 204) => return Err(Error::UnexpectedMessageType),
            _ => return Err(Error::UnsupportedOperation),
        };
        decoded.validate()?;
        Ok(decoded)
    }

    fn validate(&self) -> Result<(), Error> {
        match self {
            Self::ClientVersion(version) if version.ver != [VERSION_512] => Err(Error::UnsupportedVersion),
            Self::ServerVersion(version) if version.ver != VERSION_512 => Err(Error::UnsupportedVersion),
            Self::ClientHello(hello) if !key_id_valid(&hello.key_id) || !region_valid(&hello.region) => Err(Error::InvalidField),
            Self::ServerHello(hello) if !key_id_valid(&hello.key_id) => Err(Error::InvalidField),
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
            key_list_ver: 0, account_type: 1, salt: OpaqueBytes::new([4; 32]), ets: OpaqueBytes::new([5; 24]),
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
                                  (server(), vec!["id","keyId","keyListVer","type","salt","ets"])] {
            for field in fields {
                let mut missing = value(message.clone()); missing.as_object_mut().unwrap().remove(field);
                assert!(Message::decode(&process(missing)).is_err());
            }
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
