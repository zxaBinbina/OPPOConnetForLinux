//! Inbound same-account OOB. A peer is accepted only with a currently verified
//! TrustRing key, its account proof, and its encrypted secure-sync message.
use p256::{ecdh::EphemeralSecret, ecdsa::{signature::Verifier, Signature, VerifyingKey}, PublicKey};
use rand::{rngs::OsRng, RngCore};

use crate::{oob_client::{self, Material, Negotiated}, oobkey::{self, ClientHello, Error, Message,
    OpaqueBytes, ServerHello, ServerVersion, SessionKey}, scp::{msg_type, ScpWrapData}};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Stage { New, Version, Hello, Finished, Complete, Rejected }

pub struct Server<'a> {
    material: Material<'a>,
    account: String,
    now: u64,
    salt: OpaqueBytes<32>,
    stage: Stage,
    client: Option<ClientHello>,
    peer: Option<PublicKey>,
    key: Option<SessionKey>,
    completed: Option<Negotiated>,
}

impl<'a> Server<'a> {
    pub fn new(material: Material<'a>, account: &str, now: u64) -> Result<Self, Error> {
        if now == 0 || now > i64::MAX as u64 { return Err(Error::InvalidField); }
        let mut salt = [0;32]; OsRng.fill_bytes(&mut salt);
        let salt = OpaqueBytes::new(salt);
        oobkey::derive_account_id(account, &salt)?;
        Ok(Self { material, account:account.into(), now, salt, stage:Stage::New,
            client:None, peer:None, key:None, completed:None })
    }

    pub fn handle(&mut self, message: &ScpWrapData, scope: &str) -> Result<ScpWrapData, Error> {
        let result = self.handle_inner(message, scope);
        if result.is_err() { self.stage=Stage::Rejected; self.key=None; self.completed=None; }
        result
    }

    fn handle_inner(&mut self, message: &ScpWrapData, scope: &str) -> Result<ScpWrapData, Error> {
        match (self.stage, Message::decode(message)?) {
            (Stage::New, Message::ClientVersion(_)) => {
                self.stage=Stage::Version;
                Message::ServerVersion(ServerVersion { ver:oobkey::VERSION_512 }).encode()
            },
            (Stage::Version, Message::ClientHello(client)) => {
                if client.account_type != 0 || client.region != "CN" || client.salt == self.salt
                    || client.ts.abs_diff(self.now) > 5*60_000
                    || oobkey::derive_account_id(&self.account, &client.salt)? != client.id {
                    return Err(Error::InvalidProof);
                }
                let peer = self.material.peer_key(&client.key_id).ok_or(Error::UnknownPeerKey)?;
                self.key = oob_client::read_cache(scope, self.material.identity, &client.key_id, &peer);
                let ets = self.key.as_ref().map(|key| key.timestamp_proof(&client.salt, &self.salt,
                    client.ts, oobkey::SERVER_TIMESTAMP_OFFSET)).transpose()?;
                let response = ServerHello { id:oobkey::derive_account_id(&self.account, &self.salt)?,
                    key_id:self.material.identity.key_id(), key_list_ver:self.material.ring.version,
                    account_type:0, salt:self.salt.clone(), ets };
                self.client=Some(client); self.peer=Some(peer); self.stage=Stage::Hello;
                Message::ServerHello(response).encode()
            },
            (Stage::Hello, Message::ClientKeyChange(change)) => {
                let client=self.client.as_ref().ok_or(Error::InvalidState)?;
                let peer=self.peer.ok_or(Error::InvalidState)?;
                if change.pk.as_ref().map(oobkey::RegisteredKey::public_key).transpose()?.is_some_and(|key| key != peer) {
                    return Err(Error::InvalidProof);
                }
                let signature=Signature::from_der(change.tpks.as_bytes()).map_err(|_|Error::InvalidProof)?;
                VerifyingKey::from(peer).verify(&oobkey::key_change_signing_input(&client.salt, &self.salt, &change.tpk), &signature)
                    .map_err(|_|Error::InvalidProof)?;
                let temporary=oobkey::decode_public_key(&change.tpk)?;
                let ephemeral=EphemeralSecret::random(&mut OsRng);
                let response=self.material.key_change(&self.salt, &client.salt, oobkey::encode_public_key(&ephemeral.public_key()))?;
                let secret=ephemeral.diffie_hellman(&temporary);
                self.key=Some(SessionKey::derive(secret.raw_secret_bytes(), &client.salt, &self.salt)?);
                self.stage=Stage::Finished;
                Message::ServerKeyChange(response).encode()
            },
            (Stage::Hello | Stage::Finished, Message::ClientHandshakeFinished(finished)) => {
                let client=self.client.as_ref().ok_or(Error::InvalidState)?;
                let key=self.key.take().ok_or(Error::InvalidState)?;
                key.verify_timestamp(&client.salt, &self.salt, client.ts, oobkey::CLIENT_TIMESTAMP_OFFSET, &finished.ets)?;
                let mut iv=[0;12]; OsRng.fill_bytes(&mut iv);
                self.completed=Some(Negotiated::from_session(&self.material, scope, &client.key_id,
                    &self.peer.ok_or(Error::InvalidState)?, &client.salt, &self.salt, key, iv)?);
                self.stage=Stage::Complete;
                Ok(ScpWrapData { msg_type:msg_type::OOBKEY_FINISHED, data:iv.to_vec() })
            },
            _ => Err(Error::InvalidState),
        }
    }

    pub fn take_negotiated(&mut self) -> Option<Negotiated> { self.completed.take() }
}

impl std::fmt::Debug for Server<'_> {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("OobServer").field("stage", &self.stage).finish_non_exhaustive()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{oob_client::Client, trustring};
    const ACCOUNT: &str="synthetic-account";
    const NOW: u64=1_700_000_000_123;
    const SCOPE: &str="0000000000000000000000000000000000000000000000000000000000000000";
    fn material<'a>(identity: &'a trustring::Identity, ring: &'a trustring::Ring) -> Material<'a> {
        Material { identity, ring, registration:None }
    }
    fn ring(identity: &trustring::Identity) -> trustring::Ring {
        trustring::Ring { version:1, keys:vec![trustring::DeviceKey { key_id:identity.key_id(), public_key:identity.verification_key() }] }
    }
    #[test]
    fn full_client_server_exchange_authenticates_and_encrypts_secure_sync() {
        let pc=trustring::Identity::generate("001122334455").unwrap();
        let phone=trustring::Identity::generate("AABBCCDDEEFF").unwrap();
        let pc_ring=ring(&phone); let phone_ring=ring(&pc);
        let mut client=Client::new(material(&pc,&pc_ring),ACCOUNT,"CN",NOW).unwrap();
        let mut server=Server::new(material(&phone,&phone_ring),ACCOUNT,NOW).unwrap();
        client.begin().unwrap();
        // The real phone advertises both legacy 256 and current 512.
        let mut outgoing=Message::ClientVersion(oobkey::ClientVersion {ver:vec![256,512]}).encode().unwrap();
        let mut negotiated=None;
        for _ in 0..4 {
            let response=server.handle(&outgoing,SCOPE).unwrap();
            if response.msg_type==msg_type::OOBKEY_FINISHED {
                negotiated=Some(client.finish(&response,SCOPE).unwrap()); break;
            }
            outgoing=client.handle(&response,SCOPE).unwrap();
        }
        let client=negotiated.expect("four-stage handshake completes");
        let server=server.take_negotiated().unwrap();
        let ciphertext=client.cipher.encrypt_scp(b"synthetic secure sync").unwrap();
        assert_eq!(server.cipher.decrypt_scp(&ciphertext).unwrap(),b"synthetic secure sync");
        let mut tampered=ciphertext; tampered[0]^=1;
        assert!(server.cipher.decrypt_scp(&tampered).is_err());
    }
    #[test]
    fn wrong_account_unknown_peer_and_stale_timestamp_are_rejected() {
        let pc=trustring::Identity::generate("001122334455").unwrap();
        let phone=trustring::Identity::generate("AABBCCDDEEFF").unwrap();
        let pc_ring=ring(&phone); let phone_ring=ring(&pc);
        for (account,now,ring) in [("another-account",NOW,&phone_ring),(ACCOUNT,NOW+5*60_000+1,&phone_ring),
            (ACCOUNT,NOW,&trustring::Ring {version:1,keys:vec![]})] {
            let mut client=Client::new(material(&pc,&pc_ring),ACCOUNT,"CN",NOW).unwrap();
            let mut server=Server::new(material(&phone,ring),account,now).unwrap();
            let response=server.handle(&client.begin().unwrap(),SCOPE).unwrap();
            let hello=client.handle(&response,SCOPE).unwrap();
            assert!(server.handle(&hello,SCOPE).is_err());
            assert!(server.take_negotiated().is_none());
        }
    }
    #[test]
    fn forged_finished_proof_cannot_publish_session_keys() {
        let pc=trustring::Identity::generate("001122334455").unwrap();
        let phone=trustring::Identity::generate("AABBCCDDEEFF").unwrap();
        let pc_ring=ring(&phone); let phone_ring=ring(&pc);
        let mut client=Client::new(material(&pc,&pc_ring),ACCOUNT,"CN",NOW).unwrap();
        let mut server=Server::new(material(&phone,&phone_ring),ACCOUNT,NOW).unwrap();
        let mut outgoing=client.begin().unwrap();
        for _ in 0..3 { outgoing=client.handle(&server.handle(&outgoing,SCOPE).unwrap(),SCOPE).unwrap(); }
        let Message::ClientHandshakeFinished(mut finished)=Message::decode(&outgoing).unwrap() else {panic!("expected proof");};
        let mut proof=*finished.ets.as_bytes(); proof[0]^=1; finished.ets=OpaqueBytes::new(proof);
        assert!(server.handle(&Message::ClientHandshakeFinished(finished).encode().unwrap(),SCOPE).is_err());
        assert!(server.take_negotiated().is_none());
    }
}
