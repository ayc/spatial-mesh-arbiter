//! Top-level wire envelope (`ADR-0004`) and 63-byte intra-mesh RUDP HMAC framing (`ADR-0006`).

use hmac::{Hmac, Mac};
use sha2::Sha256;

use crate::codec::{Decode, Decoder, Encode, Encoder, WireDecodeError};

type HmacSha256 = Hmac<Sha256>;

/// Canonical wire protocol version matching `spec/VERSION`.
pub const WIRE_PROTOCOL_VERSION: u16 = 1;

/// Fixed byte width of the top-level envelope header (`[wire_version:2][msg_type:2][payload_len:4]`).
pub const ENVELOPE_HEADER_LEN: usize = 8;

/// Fixed byte width of the canonical intra-mesh RUDP auth header (`ADR-0006`).
pub const RUDP_HEADER_LEN: usize = 63;

/// Byte width of the RUDP header prefix covered by HMAC-SHA256 (excludes 32-byte `hmac_tag`).
pub const RUDP_MAC_COVERED_HEADER_LEN: usize = 31;

/// Wraps `payload` in the canonical top-level envelope (`ADR-0004` §2.3):
/// `[wire_version: u16 LE][msg_type: u16 LE][payload_len: u32 LE][payload]`.
pub fn wrap_envelope(wire_version: u16, msg_type: u16, payload: &[u8]) -> Vec<u8> {
    let mut enc = Encoder::with_capacity(ENVELOPE_HEADER_LEN + payload.len());
    enc.write_u16(wire_version);
    enc.write_u16(msg_type);
    enc.write_bytes(payload);
    enc.into_bytes()
}

/// Unwraps and validates a canonical top-level envelope header (`ADR-0004` §2.3).
/// Returns `(msg_type, payload_bytes)`.
pub fn unwrap_envelope(
    bytes: &[u8],
    expected_wire_version: u16,
) -> Result<(u16, &[u8]), WireDecodeError> {
    let mut dec = Decoder::new(bytes);
    let wire_version = dec.read_u16()?;
    if wire_version != expected_wire_version {
        return Err(WireDecodeError::UnsupportedVersion(wire_version));
    }
    let msg_type = dec.read_u16()?;
    let payload_len = usize::try_from(dec.read_u32()?)
        .map_err(|_| WireDecodeError::MalformedFrame("envelope payload_len exceeds usize"))?;
    let payload = dec.read_raw_bytes(payload_len)?;
    dec.finish()?;
    Ok((msg_type, payload))
}

/// Intra-mesh UDP channel selector (`spec/schemas/engine/primitives.yaml`, `ADR-0006`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
#[repr(u8)]
pub enum RudpChannel {
    Unreliable = 0,
    ReliableUnordered = 1,
}

impl Encode for RudpChannel {
    #[inline]
    fn encode(&self, enc: &mut Encoder) {
        enc.write_u8(*self as u8);
    }
}

impl Decode for RudpChannel {
    #[inline]
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        match dec.read_u8()? {
            0 => Ok(Self::Unreliable),
            1 => Ok(Self::ReliableUnordered),
            _ => Err(WireDecodeError::MalformedFrame("unknown RudpChannel discriminant")),
        }
    }
}

/// Canonical 63-byte intra-mesh RUDP authentication header (`ADR-0006`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct MeshAuthHeader {
    pub wire_version: u16,
    pub channel: RudpChannel,
    pub auth_epoch: u32,
    pub sender_id: u32,
    pub seq: u64,
    pub ack_seq: u64,
    pub ack_bits: u32,
    pub hmac_tag: [u8; 32],
}

impl Encode for MeshAuthHeader {
    fn encode(&self, enc: &mut Encoder) {
        enc.write_u16(self.wire_version);
        self.channel.encode(enc);
        enc.write_u32(self.auth_epoch);
        enc.write_u32(self.sender_id);
        enc.write_u64(self.seq);
        enc.write_u64(self.ack_seq);
        enc.write_u32(self.ack_bits);
        enc.write_raw_bytes(&self.hmac_tag);
    }
}

impl Decode for MeshAuthHeader {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            wire_version: dec.read_u16()?,
            channel: RudpChannel::decode(dec)?,
            auth_epoch: dec.read_u32()?,
            sender_id: dec.read_u32()?,
            seq: dec.read_u64()?,
            ack_seq: dec.read_u64()?,
            ack_bits: dec.read_u32()?,
            hmac_tag: dec.read_array::<32>()?,
        })
    }
}

/// Computes `HMAC-SHA256(key, header_prefix || payload)` per `ADR-0006` §2.2.
pub fn compute_rudp_hmac_tag(key: &[u8], header_prefix: &[u8], payload: &[u8]) -> [u8; 32] {
    let mut mac = HmacSha256::new_from_slice(key).expect("HMAC accepts keys of any length");
    mac.update(header_prefix);
    mac.update(payload);
    let result = mac.finalize().into_bytes();
    let mut tag = [0u8; 32];
    tag.copy_from_slice(&result);
    tag
}

/// Builds a signed intra-mesh RUDP datagram (`[63-byte MeshAuthHeader][payload]`).
#[allow(clippy::too_many_arguments)]
pub fn build_rudp_datagram(
    key: &[u8],
    wire_version: u16,
    channel: RudpChannel,
    auth_epoch: u32,
    sender_id: u32,
    seq: u64,
    ack_seq: u64,
    ack_bits: u32,
    payload: &[u8],
) -> Vec<u8> {
    let mut enc = Encoder::with_capacity(RUDP_HEADER_LEN + payload.len());
    enc.write_u16(wire_version);
    channel.encode(&mut enc);
    enc.write_u32(auth_epoch);
    enc.write_u32(sender_id);
    enc.write_u64(seq);
    enc.write_u64(ack_seq);
    enc.write_u32(ack_bits);
    debug_assert_eq!(enc.as_bytes().len(), RUDP_MAC_COVERED_HEADER_LEN);

    let tag = compute_rudp_hmac_tag(key, enc.as_bytes(), payload);
    enc.write_raw_bytes(&tag);
    enc.write_raw_bytes(payload);
    debug_assert_eq!(enc.as_bytes().len(), RUDP_HEADER_LEN + payload.len());
    enc.into_bytes()
}

/// Parses and verifies an intra-mesh RUDP datagram before payload ingestion (`NET-03`, `ADR-0006`).
/// Performs constant-time HMAC-SHA256 verification over `header[0..31] || payload`.
pub fn verify_rudp_datagram<'a>(
    datagram: &'a [u8],
    key: &[u8],
    expected_wire_version: u16,
    expected_auth_epoch: u32,
) -> Result<(MeshAuthHeader, &'a [u8]), WireDecodeError> {
    if datagram.len() < RUDP_HEADER_LEN {
        return Err(WireDecodeError::MalformedFrame("RUDP datagram shorter than 63 bytes"));
    }
    let mut dec = Decoder::new(datagram);
    let header = MeshAuthHeader::decode(&mut dec)?;
    if header.wire_version != expected_wire_version {
        return Err(WireDecodeError::UnsupportedVersion(header.wire_version));
    }
    if header.auth_epoch != expected_auth_epoch {
        return Err(WireDecodeError::MalformedFrame("auth_epoch mismatch"));
    }
    let header_prefix = &datagram[..RUDP_MAC_COVERED_HEADER_LEN];
    let payload = dec.remaining();

    let mut mac = HmacSha256::new_from_slice(key).expect("HMAC accepts keys of any length");
    mac.update(header_prefix);
    mac.update(payload);
    mac.verify_slice(&header.hmac_tag)
        .map_err(|_| WireDecodeError::MalformedFrame("invalid RUDP HMAC tag"))?;

    Ok((header, payload))
}
