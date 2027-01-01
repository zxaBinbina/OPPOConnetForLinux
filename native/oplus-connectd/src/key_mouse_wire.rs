//! Wire format of the Android KeyMouseLink client. Only the existing
//! authenticated OAF DataBus carries session setup. Input never goes on the
//! public control socket, through a log, or into the replay cache.
use aes_gcm::{aead::Aead, Aes128Gcm, KeyInit, Nonce};
use anyhow::{anyhow, ensure, Result};
use base64::{engine::general_purpose::STANDARD, Engine};
use rand::{rngs::OsRng, RngCore};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};
use tokio::time::timeout;

pub const SYNC: u8 = 1;
pub const ENTER: u8 = 2;
pub const INPUT: u8 = 3;
pub const PING: u8 = 4;
pub const PONG: u8 = 5;
pub const IDENTITY: u8 = 6;
pub const KEEPALIVE: u8 = 100;
const MAGIC: [u8; 2] = (-21742_i16).to_be_bytes();
const HEADER: usize = 24;
const MAX_BODY: usize = 16 * 1024;

pub fn millis() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as u64
}

pub struct Codec {
    cipher: Aes128Gcm,
    sequence: u32,
}

impl Codec {
    pub fn new() -> Result<(Self, String, String)> {
        let mut random = [0; 32];
        OsRng.fill_bytes(&mut random);
        let password = hex::encode(random);
        let codec = Self::from_password(&password);
        // Fixed interoperability test string from KmsInputManager. This is
        // never reused as the password, session key or nonce.
        let challenge = STANDARD.encode(codec.seal(b"1234abcd")?);
        Ok((codec, password, challenge))
    }

    fn from_password(password: &str) -> Self {
        let digest = Sha256::digest(password.as_bytes());
        Self {
            cipher: Aes128Gcm::new_from_slice(&digest[..16]).expect("AES-128 key size"),
            sequence: 0,
        }
    }

    fn seal(&self, payload: &[u8]) -> Result<Vec<u8>> {
        let mut iv = [0; 12];
        OsRng.fill_bytes(&mut iv);
        let mut body = iv.to_vec();
        body.extend(
            self.cipher
                .encrypt(Nonce::from_slice(&iv), payload)
                .map_err(|_| anyhow!("input encryption failed"))?,
        );
        Ok(body)
    }

    pub fn encode(&mut self, kind: u8, payload: &Value) -> Result<Vec<u8>> {
        let body = self.seal(&serde_json::to_vec(payload)?)?;
        ensure!(body.len() <= MAX_BODY, "oversized input frame");
        let mut frame = Vec::with_capacity(HEADER + body.len());
        frame.extend(MAGIC);
        frame.extend([1, kind]);
        frame.extend(1u16.to_be_bytes());
        frame.extend((body.len() as u32).to_be_bytes());
        frame.extend([0, 0]);
        frame.extend(self.sequence.to_be_bytes());
        frame.extend(millis().to_be_bytes());
        frame.extend(body);
        self.sequence = self.sequence.wrapping_add(1);
        Ok(frame)
    }

    pub async fn send(
        &mut self,
        writer: &mut (impl AsyncWrite + Unpin),
        kind: u8,
        payload: Value,
    ) -> Result<()> {
        let frame = self.encode(kind, &payload)?;
        timeout(Duration::from_millis(900), writer.write_all(&frame)).await??;
        Ok(())
    }

    // One reader owns the TCP half, so a UI event can never cancel a partial
    // frame. Android sends ID, dimensions, return-to-PC and heartbeats in
    // plain control frames. They cannot inject local input or select a peer.
    pub async fn read(&self, reader: &mut (impl AsyncRead + Unpin)) -> Result<(u8, Value)> {
        let mut head = [0; HEADER];
        reader.read_exact(&mut head).await?;
        ensure!(
            head[..2] == MAGIC && head[2] == 1 && head[10..12] == [0, 0],
            "invalid header"
        );
        let kind = head[3];
        let encrypted = u16::from_be_bytes([head[4], head[5]]);
        let len = u32::from_be_bytes(head[6..10].try_into()?) as usize;
        ensure!(
            encrypted <= 1 && (1..=MAX_BODY).contains(&len),
            "bad input frame"
        );
        let mut raw = vec![0; len];
        reader.read_exact(&mut raw).await?;
        if encrypted == 1 {
            ensure!(len > 28, "truncated frame");
            raw = self
                .cipher
                .decrypt(Nonce::from_slice(&raw[..12]), &raw[12..])
                .map_err(|_| anyhow!("invalid input session"))?;
        }
        if kind == KEEPALIVE && raw == b"alive" {
            return Ok((kind, Value::Null));
        }
        ensure!(
            matches!(kind, SYNC | ENTER | INPUT | PING | PONG | IDENTITY),
            "unsupported phone event"
        );
        let data: Value = serde_json::from_slice(&raw)?;
        ensure!(data.is_object(), "malformed phone event");
        Ok((kind, data))
    }

    pub fn reader(&self) -> Self {
        Self {
            cipher: self.cipher.clone(),
            sequence: 0,
        }
    }
}

pub fn identity(payload: &Value, peer: &str) -> bool {
    payload["supportEncrypt"] == 1
        && payload["deviceid"]
            .as_str()
            .is_some_and(|s| !s.is_empty() && s.eq_ignore_ascii_case(peer))
}

pub fn size(payload: &Value) -> Option<(u32, u32)> {
    let axis = |v: &Value| {
        u32::try_from(v.as_u64()?)
            .ok()
            .filter(|v| (64..=32768).contains(v))
    };
    Some((axis(&payload["width"])?, axis(&payload["height"])?))
}

pub fn layout(side: u8) -> Value {
    json!({"sync_t":"arrange","direction":side,"count":1})
}

pub fn resolution(width: u32, height: u32) -> Value {
    json!({"sync_t":"resolution","width":width,"height":height,"density":1.0})
}

pub fn enter(side: u8, fraction: f64) -> Value {
    let (x, y) = match side {
        0 => (0.0, fraction),
        1 => (1.0, fraction),
        2 => (fraction, 1.0),
        _ => (fraction, 0.0),
    };
    json!({"type":6,"pctX":x,"pctY":y,"left_key":0,"platform":2})
}

pub fn exit_fraction(body: &Value, side: u8, size: (u32, u32)) -> f64 {
    let (name, limit) = if side < 2 {
        ("y", size.1)
    } else {
        ("x", size.0)
    };
    let point = &body["pts"][0];
    point[name]
        .as_f64()
        .map(|n| n / f64::from(limit))
        .unwrap_or(0.5)
        .clamp(0.0, 1.0)
}
