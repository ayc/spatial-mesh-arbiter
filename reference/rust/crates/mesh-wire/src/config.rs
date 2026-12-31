//! Configuration records from `spec/schemas/engine/config.yaml`.

use mesh_core::{DilationConfig, SimFixed};

use crate::codec::{Decode, Decoder, Encode, Encoder, WireDecodeError};

/// Immutable startup guardrails bounding Arbiter memory and ingress fairness.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct BootConfig {
    pub proposal_bucket_capacity: u16,
    pub proposal_bucket_refill_per_tick: u16,
    pub max_event_age_ticks: u64,
    pub idempotency_bucket_capacity: u32,
    pub external_inbox_capacity: u32,
    pub internal_inbox_capacity: u32,
    pub controller_inbox_capacity: u32,
    pub stale_proposals_capacity: u32,
}

impl Default for BootConfig {
    fn default() -> Self {
        Self {
            proposal_bucket_capacity: 20,
            proposal_bucket_refill_per_tick: 2,
            max_event_age_ticks: 60,
            idempotency_bucket_capacity: 4096,
            external_inbox_capacity: 4096,
            internal_inbox_capacity: 4096,
            controller_inbox_capacity: 256,
            stale_proposals_capacity: 1000,
        }
    }
}

impl Encode for BootConfig {
    fn encode(&self, enc: &mut Encoder) {
        enc.write_u16(self.proposal_bucket_capacity);
        enc.write_u16(self.proposal_bucket_refill_per_tick);
        enc.write_u64(self.max_event_age_ticks);
        enc.write_u32(self.idempotency_bucket_capacity);
        enc.write_u32(self.external_inbox_capacity);
        enc.write_u32(self.internal_inbox_capacity);
        enc.write_u32(self.controller_inbox_capacity);
        enc.write_u32(self.stale_proposals_capacity);
    }
}

impl Decode for BootConfig {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            proposal_bucket_capacity: dec.read_u16()?,
            proposal_bucket_refill_per_tick: dec.read_u16()?,
            max_event_age_ticks: dec.read_u64()?,
            idempotency_bucket_capacity: dec.read_u32()?,
            external_inbox_capacity: dec.read_u32()?,
            internal_inbox_capacity: dec.read_u32()?,
            controller_inbox_capacity: dec.read_u32()?,
            stale_proposals_capacity: dec.read_u32()?,
        })
    }
}

/// Hot-reloadable Spatial Arbiter tuning knobs.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct LiveConfig {
    pub combat_radius: SimFixed,
    pub visible_radius: SimFixed,
    pub keyframe_interval_ticks: u64,
    pub ghost_anomaly_margin: SimFixed,
    pub ghost_high_speed_threshold: SimFixed,
    pub ghost_teleport_distance: SimFixed,
    pub ghost_degraded_ttl_ticks: u64,
    pub ghost_render_ttl_ticks: u64,
    pub separation_radius: SimFixed,
    pub max_push_per_tick: SimFixed,
    pub dilation: DilationConfig,
}

impl Default for LiveConfig {
    fn default() -> Self {
        Self {
            combat_radius: SimFixed::from_i32(40),
            visible_radius: SimFixed::from_i32(120),
            keyframe_interval_ticks: 30,
            ghost_anomaly_margin: SimFixed::parse_decimal("1.5").unwrap(),
            ghost_high_speed_threshold: SimFixed::from_i32(15),
            ghost_teleport_distance: SimFixed::from_i32(25),
            ghost_degraded_ttl_ticks: 12,
            ghost_render_ttl_ticks: 60,
            separation_radius: SimFixed::parse_decimal("1.5").unwrap(),
            max_push_per_tick: SimFixed::parse_decimal("0.3").unwrap(),
            dilation: DilationConfig::default(),
        }
    }
}

impl Encode for LiveConfig {
    fn encode(&self, enc: &mut Encoder) {
        self.combat_radius.encode(enc);
        self.visible_radius.encode(enc);
        enc.write_u64(self.keyframe_interval_ticks);
        self.ghost_anomaly_margin.encode(enc);
        self.ghost_high_speed_threshold.encode(enc);
        self.ghost_teleport_distance.encode(enc);
        enc.write_u64(self.ghost_degraded_ttl_ticks);
        enc.write_u64(self.ghost_render_ttl_ticks);
        self.separation_radius.encode(enc);
        self.max_push_per_tick.encode(enc);
        self.dilation.encode(enc);
    }
}

impl Decode for LiveConfig {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            combat_radius: SimFixed::decode(dec)?,
            visible_radius: SimFixed::decode(dec)?,
            keyframe_interval_ticks: dec.read_u64()?,
            ghost_anomaly_margin: SimFixed::decode(dec)?,
            ghost_high_speed_threshold: SimFixed::decode(dec)?,
            ghost_teleport_distance: SimFixed::decode(dec)?,
            ghost_degraded_ttl_ticks: dec.read_u64()?,
            ghost_render_ttl_ticks: dec.read_u64()?,
            separation_radius: SimFixed::decode(dec)?,
            max_push_per_tick: SimFixed::decode(dec)?,
            dilation: DilationConfig::decode(dec)?,
        })
    }
}
