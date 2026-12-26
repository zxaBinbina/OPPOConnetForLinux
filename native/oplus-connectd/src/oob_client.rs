//! Account-bound OOB version 512 client. Discovery and pairing records are not
//! inputs to its proof validation; every peer key comes from a signed TrustRing.
use base64::{engine::general_purpose::STANDARD, Engine};
use p256::{ecdh::EphemeralSecret, ecdsa::{signature::Verifier, Signature as P256Signature, VerifyingKey},
    pkcs8::EncodePublicKey, PublicKey};
use rand::{rngs::OsRng, RngCore};
use sha2::{Digest, Sha256};
use std::{fmt, io::{Read, Write}, os::unix::fs::{MetadataExt, OpenOptionsExt}, path::PathBuf};

use crate::{oobkey::{self, ClientHandshakeFinished, ClientHello, ClientVersionNegotiation, Error,
    KeyChange, Message, OpaqueBytes, ServerHello, SessionKey, SessionKeys, Signature}, scp::{msg_type, ScpWrapData}, trustring};

pub struct Material<'a> {
    pub(crate) identity: &'a trustring::Identity,
    pub(crate) ring: &'a trustring::Ring,
    pub(crate) registration: Option<&'a trustring::Registration>,
}
impl<'a> Material<'a> {
    pub fn from_provisioned(credentials: &'a trustring::Provisioned) -> Result<Self, Error> {
        if !credentials.registered { return Err(Error::InvalidState); }
        Ok(Self { identity: &credentials.identity, ring: &credentials.ring, registration: credentials.registration.as_ref() })
    }
    pub(crate) fn peer_key(&self, id: &str) -> Option<PublicKey> {
        let (kind, bare) = id.split_once('_')?;
        if !matches!((kind, bare.len()), ("0", 12) | ("1", 64))
            || !bare.bytes().all(|b| b.is_ascii_hexdigit()) { return None; }
        self.ring.keys.iter().find(|key| key.key_id.eq_ignore_ascii_case(id)
            || key.key_id.eq_ignore_ascii_case(bare)).map(|key| key.public_key)
    }
    pub(crate) fn key_change(&self, own: &OpaqueBytes<32>, peer: &OpaqueBytes<32>, tpk: OpaqueBytes<64>) -> Result<KeyChange, Error> {
        let tpks = Signature::from_der(self.identity.sign(&oobkey::key_change_signing_input(own, peer, &tpk)))?;
        let pkv = self.registration.map(|value| value.version).unwrap_or(0);
        let pks = self.registration.map(|value| STANDARD.decode(&value.signature).map_err(|_| Error::InvalidProof)
            .and_then(Signature::from_der)).transpose()?;
        Ok(KeyChange { tpk, tpks, pk: self.registration.map(|_| oobkey::RegisteredKey::from_public_key(&self.identity.verification_key())).transpose()?, pkv, pks })
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Stage { New, Version, Hello, KeyChange, Finished, Complete, Rejected }

pub struct Client<'a> {
    material: Material<'a>,
    account: String,
    region: String,
    timestamp: u64,
    salt: OpaqueBytes<32>,
    version: ClientVersionNegotiation,
    stage: Stage,
    server: Option<ServerHello>,
    peer_key: Option<PublicKey>,
    ephemeral: Option<EphemeralSecret>,
    key: Option<SessionKey>,
    cache: Option<SessionKey>,
}
impl fmt::Debug for Client<'_> {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result { f.debug_struct("OobClient").field("stage", &self.stage).finish_non_exhaustive() }
}
impl<'a> Client<'a> {
    pub fn new(material: Material<'a>, account: &str, region: &str, timestamp: u64) -> Result<Self, Error> {
        if region != "CN" || timestamp == 0 || timestamp > i64::MAX as u64 { return Err(Error::InvalidField); }
        let mut salt = [0; 32];
        OsRng.fill_bytes(&mut salt);
        let salt = OpaqueBytes::new(salt);
        oobkey::derive_account_id(account, &salt)?;
        Ok(Self { material, account: account.to_string(), region: region.to_string(), timestamp, salt,
            version: ClientVersionNegotiation::default(), stage: Stage::New, server: None, peer_key: None,
            ephemeral: None, key: None, cache: None })
    }
    pub fn begin(&mut self) -> Result<ScpWrapData, Error> {
        if self.stage != Stage::New { self.stage = Stage::Rejected; return Err(Error::InvalidState); }
        let message = self.version.begin()?;
        self.stage = Stage::Version;
        Ok(message)
    }
    pub fn handle(&mut self, message: &ScpWrapData, scope: &str) -> Result<ScpWrapData, Error> {
        let result = self.handle_inner(message, scope);
        if result.is_err() { self.stage = Stage::Rejected; self.key = None; self.ephemeral = None; }
        result
    }
    fn handle_inner(&mut self, message: &ScpWrapData, scope: &str) -> Result<ScpWrapData, Error> {
        match self.stage {
            Stage::Version => {
                self.version.accept_server_version(message)?;
                let hello = ClientHello { id: oobkey::derive_account_id(&self.account, &self.salt)?,
                    key_id: self.material.identity.key_id(), key_list_ver: self.material.ring.version,
                    account_type: 0, region: self.region.clone(), salt: self.salt.clone(), ts: self.timestamp };
                self.stage = Stage::Hello;
                Message::ClientHello(hello).encode()
            },
            Stage::Hello => {
                let Message::ServerHello(server) = Message::decode(message)? else { return Err(Error::InvalidState); };
                if server.account_type != 0 || server.salt == self.salt
                    || oobkey::derive_account_id(&self.account, &server.salt)? != server.id { return Err(Error::InvalidProof); }
                let peer = self.material.peer_key(&server.key_id).ok_or(Error::UnknownPeerKey)?;
                self.cache = read_cache(scope, self.material.identity, &server.key_id, &peer);
                self.peer_key = Some(peer);
                let cached = self.cache.take().filter(|key| server.ets.as_ref().is_some_and(|proof| {
                    key.verify_timestamp(&self.salt, &server.salt, self.timestamp, oobkey::SERVER_TIMESTAMP_OFFSET, proof).is_ok()
                }));
                self.server = Some(server);
                if let Some(key) = cached { self.key = Some(key); return self.finished_message(); }
                self.key_change_message()
            },
            Stage::KeyChange => {
                let Message::ServerKeyChange(change) = Message::decode(message)? else { return Err(Error::InvalidState); };
                let server = self.server.as_ref().ok_or(Error::InvalidState)?;
                let peer = self.peer_key.ok_or(Error::InvalidState)?;
                if change.pk.as_ref().map(oobkey::RegisteredKey::public_key).transpose()?.is_some_and(|key| key != peer) {
                    return Err(Error::InvalidProof);
                }
                let signature = P256Signature::from_der(change.tpks.as_bytes()).map_err(|_| Error::InvalidProof)?;
                VerifyingKey::from(peer).verify(&oobkey::key_change_signing_input(&server.salt, &self.salt, &change.tpk), &signature)
                    .map_err(|_| Error::InvalidProof)?;
                let temporary = oobkey::decode_public_key(&change.tpk)?;
                let secret = self.ephemeral.take().ok_or(Error::InvalidState)?.diffie_hellman(&temporary);
                self.key = Some(SessionKey::derive(secret.raw_secret_bytes(), &self.salt, &server.salt)?);
                self.finished_message()
            },
            _ => Err(Error::InvalidState),
        }
    }
    fn key_change_message(&mut self) -> Result<ScpWrapData, Error> {
        let server = self.server.as_ref().ok_or(Error::InvalidState)?;
        let ephemeral = EphemeralSecret::random(&mut OsRng);
        let tpk = oobkey::encode_public_key(&ephemeral.public_key());
        let change = self.material.key_change(&self.salt, &server.salt, tpk)?;
        self.ephemeral = Some(ephemeral);
        self.stage = Stage::KeyChange;
        Message::ClientKeyChange(change).encode()
    }
    fn finished_message(&mut self) -> Result<ScpWrapData, Error> {
        let server = self.server.as_ref().ok_or(Error::InvalidState)?;
        let ets = self.key.as_ref().ok_or(Error::InvalidState)?.timestamp_proof(&self.salt, &server.salt,
            self.timestamp, oobkey::CLIENT_TIMESTAMP_OFFSET)?;
        self.stage = Stage::Finished;
        Message::ClientHandshakeFinished(ClientHandshakeFinished { ets }).encode()
    }
    pub fn finish(&mut self, message: &ScpWrapData, scope: &str) -> Result<Negotiated, Error> {
        if self.stage != Stage::Finished || message.msg_type != msg_type::OOBKEY_FINISHED || message.data.len() != 12 {
            self.stage = Stage::Rejected; self.key = None;
            return Err(Error::InvalidState);
        }
        let server = self.server.as_ref().ok_or(Error::InvalidState)?;
        let key = self.key.take().ok_or(Error::InvalidState)?;
        let peer = self.peer_key.ok_or(Error::InvalidState)?;
        self.stage = Stage::Complete;
        Negotiated::from_session(&self.material, scope, &server.key_id, &peer, &self.salt, &server.salt, key,
            message.data.as_slice().try_into().map_err(|_| Error::InvalidField)?)
    }
}

pub struct Negotiated {
    pub cipher: SessionKeys,
    pub peer_key_id: String,
    cache: SessionKey,
    path: PathBuf,
}
impl Negotiated {
    pub(crate) fn from_session(material: &Material<'_>, scope: &str, peer_id: &str, peer: &PublicKey,
        client: &OpaqueBytes<32>, server: &OpaqueBytes<32>, key: SessionKey, iv: [u8;12]) -> Result<Self, Error> {
        // Both official callbacks rotate the cached key (0x140a738c2/0x140a72a9a).
        let cache = SessionKey::derive(key.as_bytes(), client, server)?;
        let path = cache_path(scope, material.identity, peer_id, peer)?;
        Ok(Self { cipher:SessionKeys::new(key, iv), peer_key_id:peer_id.into(), cache, path })
    }
    /// Call after the peer's encrypted SYNC_SECURE is authenticated.
    pub fn commit_cache(&self) -> std::io::Result<()> { write_cache(&self.path, &self.cache) }
}
impl fmt::Debug for Negotiated {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result { f.write_str("NegotiatedOob { redacted }") }
}

fn cache_path(scope: &str, identity: &trustring::Identity, peer_id: &str, peer: &PublicKey) -> Result<PathBuf, Error> {
    if scope.len() != 64 || !scope.bytes().all(|b| b.is_ascii_hexdigit()) { return Err(Error::InvalidField); }
    let public = peer.to_public_key_der().map_err(|_| Error::InvalidKey)?;
    let own = identity.public_key().map_err(|_| Error::InvalidKey)?;
    let binding = serde_json::json!([scope, identity.key_id(), own, peer_id, STANDARD.encode(public.as_bytes())]);
    let name = hex::encode(Sha256::digest(binding.to_string().as_bytes()));
    Ok(crate::paths::config_dir().join(format!("oob-session-{name}.json")))
}
pub(crate) fn read_cache(scope: &str, identity: &trustring::Identity, id: &str, key: &PublicKey) -> Option<SessionKey> {
    let path = cache_path(scope, identity, id, key).ok()?;
    let file = std::fs::OpenOptions::new().read(true).custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC).open(path).ok()?;
    let metadata = file.metadata().ok()?;
    if !metadata.is_file() || metadata.uid() != unsafe { libc::geteuid() } || metadata.mode() & 0o777 != 0o600
        || metadata.len() > 1024 { return None; }
    let mut raw = Vec::new(); file.take(1025).read_to_end(&mut raw).ok()?;
    let value: serde_json::Value = serde_json::from_slice(&raw).ok()?;
    if value["version"] != 1 { return None; }
    let encoded = value["key"].as_str()?;
    if encoded.len() != 44 { return None; }
    Some(SessionKey::from_bytes(STANDARD.decode(encoded).ok()?.try_into().ok()?))
}
fn write_cache(path: &PathBuf, key: &SessionKey) -> std::io::Result<()> {
    let temporary = path.with_extension(format!("{}.{:016x}.tmp", std::process::id(), rand::random::<u64>()));
    let result = (|| {
        let mut file = std::fs::OpenOptions::new().write(true).create_new(true).mode(0o600)
            .custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC).open(&temporary)?;
        let value = serde_json::json!({"version":1,"key":STANDARD.encode(key.as_bytes())});
        file.write_all(&serde_json::to_vec(&value)?)?; file.sync_all()?;
        std::fs::rename(&temporary, path)?;
        if let Some(parent) = path.parent() { std::fs::File::open(parent)?.sync_all()?; }
        Ok(())
    })();
    if result.is_err() { let _ = std::fs::remove_file(temporary); }
    result
}

#[cfg(test)]
mod tests {
    use super::*;
    const PEER: &str = "1_1111111111111111111111111111111111111111111111111111111111111111";
    const SCOPE: &str = "0000000000000000000000000000000000000000000000000000000000000000";

    fn ring(peer: &trustring::Identity) -> trustring::Ring {
        trustring::Ring { version: 1, keys: vec![trustring::DeviceKey { key_id: PEER.to_string(), public_key: peer.verification_key() }] }
    }
    fn hello(client: &Client<'_>, account: &str) -> ServerHello {
        let salt = OpaqueBytes::new([34; 32]);
        ServerHello { id: oobkey::derive_account_id(account, &salt).unwrap(), key_id: PEER.into(), key_list_ver: 1,
            account_type: 0, salt, ets: None }
    }
    fn start<'a>(identity: &'a trustring::Identity, ring: &'a trustring::Ring) -> Client<'a> {
        let mut client = Client::new(Material { identity, ring, registration: None }, "synthetic-account", "CN", 1_700_000_000_123).unwrap();
        client.salt = OpaqueBytes::new([17; 32]);
        client.begin().unwrap();
        client.handle(&Message::ServerVersion(oobkey::ServerVersion { ver:512 }).encode().unwrap(), SCOPE).unwrap();
        client
    }
    #[test]
    fn phone_hello_without_ets_starts_a_signed_key_exchange() {
        let own = trustring::Identity::generate("001122334455").unwrap();
        let peer = trustring::Identity::generate("synthetic-phone").unwrap();
        let ring = ring(&peer);
        let mut client = start(&own, &ring);
        let mut encoded = serde_json::to_value(hello(&client, "synthetic-account")).unwrap();
        encoded.as_object_mut().unwrap().remove("ets");
        encoded["op"] = 201.into();
        let message = ScpWrapData { msg_type: msg_type::OOBKEY_PROCESS, data: serde_json::to_vec(&encoded).unwrap() };
        let reply = client.handle(&message, SCOPE).unwrap();
        assert!(matches!(Message::decode(&reply).unwrap(), Message::ClientKeyChange(_)));
        assert_eq!(client.stage, Stage::KeyChange);
    }
    #[test]
    fn fresh_client_validates_signed_ecdh_and_encrypts_for_the_synthetic_server() {
        let own = trustring::Identity::generate("001122334455").unwrap();
        let peer = trustring::Identity::generate("synthetic-phone").unwrap();
        let ring = ring(&peer);
        let mut client = start(&own, &ring);
        let server = hello(&client, "synthetic-account");
        let request = client.handle(&Message::ServerHello(server.clone()).encode().unwrap(), SCOPE).unwrap();
        let Message::ClientKeyChange(change) = Message::decode(&request).unwrap() else { panic!("expected key change"); };
        let signature = P256Signature::from_der(change.tpks.as_bytes()).unwrap();
        VerifyingKey::from(own.verification_key()).verify(&oobkey::key_change_signing_input(&client.salt, &server.salt, &change.tpk), &signature).unwrap();
        let ephemeral = EphemeralSecret::random(&mut OsRng);
        let tpk = oobkey::encode_public_key(&ephemeral.public_key());
        let secret = ephemeral.diffie_hellman(&oobkey::decode_public_key(&change.tpk).unwrap());
        let server_key = SessionKey::derive(secret.raw_secret_bytes(), &client.salt, &server.salt).unwrap();
        let response = KeyChange { tpks: Signature::from_der(peer.sign(&oobkey::key_change_signing_input(&server.salt, &client.salt, &tpk))).unwrap(),
            tpk, pk: Some(oobkey::RegisteredKey::from_public_key(&peer.verification_key()).unwrap()), pkv: 1, pks: None };
        let finish = client.handle(&Message::ServerKeyChange(response).encode().unwrap(), SCOPE).unwrap();
        let Message::ClientHandshakeFinished(finish) = Message::decode(&finish).unwrap() else { panic!("expected finished proof"); };
        server_key.verify_timestamp(&client.salt, &server.salt, client.timestamp, oobkey::CLIENT_TIMESTAMP_OFFSET, &finish.ets).unwrap();
        let next = SessionKey::derive(server_key.as_bytes(), &client.salt, &server.salt).unwrap();
        let negotiated = client.finish(&ScpWrapData { msg_type: msg_type::OOBKEY_FINISHED, data: vec![51;12] }, SCOPE).unwrap();
        assert_eq!(negotiated.cache.as_bytes(), next.as_bytes());
        let server_cipher = SessionKeys::new(server_key, [51;12]);
        assert_eq!(server_cipher.decrypt_scp(&negotiated.cipher.encrypt_scp(b"synthetic sync secure").unwrap()).unwrap(), b"synthetic sync secure");
        assert!(client.finish(&ScpWrapData { msg_type:7,data:vec![51;12] }, SCOPE).is_err());
    }
    #[test]
    fn wrong_account_and_forged_key_change_cannot_complete_authentication() {
        let own = trustring::Identity::generate("001122334455").unwrap();
        let peer = trustring::Identity::generate("synthetic-phone").unwrap();
        let other = trustring::Identity::generate("synthetic-forger").unwrap();
        let ring = ring(&peer);
        let mut client = start(&own, &ring);
        assert!(client.handle(&Message::ServerHello(hello(&client, "another-account")).encode().unwrap(), SCOPE).is_err());
        let mut client = start(&own, &ring);
        let server = hello(&client, "synthetic-account");
        client.handle(&Message::ServerHello(server.clone()).encode().unwrap(), SCOPE).unwrap();
        let ephemeral = EphemeralSecret::random(&mut OsRng);
        let tpk = oobkey::encode_public_key(&ephemeral.public_key());
        let change = KeyChange { tpks: Signature::from_der(other.sign(&oobkey::key_change_signing_input(&server.salt, &client.salt, &tpk))).unwrap(),
            tpk, pk: None, pkv: 1, pks: None };
        assert!(client.handle(&Message::ServerKeyChange(change).encode().unwrap(), SCOPE).is_err());
        assert!(client.finish(&ScpWrapData { msg_type:7,data:vec![0;12] }, SCOPE).is_err());
    }
    #[test]
    fn cache_binding_changes_with_account_and_either_device_key() {
        let own = trustring::Identity::generate("001122334455").unwrap();
        let peer = trustring::Identity::generate("synthetic-phone").unwrap();
        let other = trustring::Identity::generate("synthetic-new-key").unwrap();
        let path = cache_path(SCOPE, &own, PEER, &peer.verification_key()).unwrap();
        assert_ne!(path, cache_path(&"1".repeat(64), &own, PEER, &peer.verification_key()).unwrap());
        assert_ne!(path, cache_path(SCOPE, &other, PEER, &peer.verification_key()).unwrap());
        assert_ne!(path, cache_path(SCOPE, &own, PEER, &other.verification_key()).unwrap());
    }
}
