//! Primitive wire records & enums from `spec/schemas/engine/primitives.yaml`.

use mesh_core::{EntityId, SimFixed, Vec2F};

use crate::codec::{Decode, Decoder, Encode, Encoder, WireDecodeError};

/// `LedgerLimits::MAX_EVENT_AGE_TICKS`.
pub const MAX_EVENT_AGE_TICKS: u64 = 60;

/// `LedgerLimits::MAX_CLIENT_WS_FRAME_BYTES`.
pub const MAX_CLIENT_WS_FRAME_BYTES: u64 = 65536;

/// Movement classification enabling anomaly-gated Ghost validation.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
#[repr(u8)]
pub enum GhostMovementClass {
    Normal = 0,
    HighSpeed = 1,
    Teleport = 2,
}

impl Encode for GhostMovementClass {
    #[inline]
    fn encode(&self, enc: &mut Encoder) {
        enc.write_u8(*self as u8);
    }
}

impl Decode for GhostMovementClass {
    #[inline]
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        match dec.read_u8()? {
            0 => Ok(Self::Normal),
            1 => Ok(Self::HighSpeed),
            2 => Ok(Self::Teleport),
            _ => Err(WireDecodeError::MalformedFrame(
                "unknown GhostMovementClass discriminant",
            )),
        }
    }
}

/// Local Ghost interpolation health state.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
#[repr(u8)]
pub enum GhostQuality {
    Healthy = 0,
    Degraded = 1,
}

impl Encode for GhostQuality {
    #[inline]
    fn encode(&self, enc: &mut Encoder) {
        enc.write_u8(*self as u8);
    }
}

impl Decode for GhostQuality {
    #[inline]
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        match dec.read_u8()? {
            0 => Ok(Self::Healthy),
            1 => Ok(Self::Degraded),
            _ => Err(WireDecodeError::MalformedFrame(
                "unknown GhostQuality discriminant",
            )),
        }
    }
}

/// Unreliable/reliable intra-mesh Ghost kinematic projection.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct GhostUpdate {
    pub entity_id: EntityId,
    pub source_arbiter_id: u32,
    pub source_tick: u64,
    pub position: Vec2F,
    pub velocity: Vec2F,
    pub movement_class: GhostMovementClass,
    pub is_keyframe: bool,
}

impl Encode for GhostUpdate {
    fn encode(&self, enc: &mut Encoder) {
        self.entity_id.encode(enc);
        enc.write_u32(self.source_arbiter_id);
        enc.write_u64(self.source_tick);
        self.position.encode(enc);
        self.velocity.encode(enc);
        self.movement_class.encode(enc);
        enc.write_bool(self.is_keyframe);
    }
}

impl Decode for GhostUpdate {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            entity_id: EntityId::decode(dec)?,
            source_arbiter_id: dec.read_u32()?,
            source_tick: dec.read_u64()?,
            position: Vec2F::decode(dec)?,
            velocity: Vec2F::decode(dec)?,
            movement_class: GhostMovementClass::decode(dec)?,
            is_keyframe: dec.read_bool()?,
        })
    }
}

/// Deterministic outcome of inserting a dedupe key into an idempotency bucket.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
#[repr(u8)]
pub enum LedgerInsertResult {
    Inserted = 0,
    Duplicate = 1,
    Overflow = 2,
}

impl Encode for LedgerInsertResult {
    #[inline]
    fn encode(&self, enc: &mut Encoder) {
        enc.write_u8(*self as u8);
    }
}

impl Decode for LedgerInsertResult {
    #[inline]
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        match dec.read_u8()? {
            0 => Ok(Self::Inserted),
            1 => Ok(Self::Duplicate),
            2 => Ok(Self::Overflow),
            _ => Err(WireDecodeError::MalformedFrame(
                "unknown LedgerInsertResult discriminant",
            )),
        }
    }
}

// Keep unused imports clean if needed in future expansions.
#[allow(dead_code)]
const _: fn() = || {
    let _ = SimFixed::ZERO;
};
