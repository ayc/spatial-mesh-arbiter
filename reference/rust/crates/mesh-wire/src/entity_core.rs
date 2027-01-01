//! Entity, actor, outcome, and NPC records from `spec/schemas/engine/entity_core.yaml`.

use std::collections::BTreeMap;

use mesh_core::{CollisionGeometry, EntityId, SimFixed, Vec2F};
use uuid::Uuid;

use crate::codec::{Decode, Decoder, Encode, Encoder, WireDecodeError};
use crate::primitives::GhostMovementClass;

const MAX_GAME_EXT_BYTES: usize = 4096;
const MAX_ACTOR_GAME_PAYLOAD_BYTES: usize = 2048;
const MAX_RELAY_PAYLOAD_BYTES: usize = 4096;
const MAX_HARD_EVENT_TOPIC_BYTES: usize = 128;
const MAX_HARD_EVENT_KEY_BYTES: usize = 128;
const MAX_HARD_EVENT_PAYLOAD_BYTES: usize = 16384;
const MAX_GLOBAL_EVENT_PAYLOAD_BYTES: usize = 4096;
const MAX_NOTIFICATION_PAYLOAD_BYTES: usize = 4096;
const MAX_ENTITY_MUTATIONS: usize = 256;
const MAX_SPAWN_PROJECTILES: usize = 64;
const MAX_SPAWN_ZONES: usize = 16;
const MAX_OUTGOING_RELAYS: usize = 64;
const MAX_HARD_EVENTS: usize = 64;
const MAX_DOWNSTREAM_NOTIFICATIONS: usize = 256;
const MAX_GLOBAL_EVENT_REQUESTS: usize = 8;
const MAX_NPC_ACTION_PAYLOAD_BYTES: usize = 2048;
const MAX_DIRECTIVE_TARGETS: usize = 256;
const MAX_DIRECTIVE_PAYLOAD_BYTES: usize = 4096;

/// Game-blind spatial, kinematic, and lifecycle state owned by the engine (`ADR-0003`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct EntityCore {
    pub entity_id: EntityId,
    pub position: Vec2F,
    pub velocity: Vec2F,
    pub facing: SimFixed,
    pub knockback_vel: Vec2F,
    pub move_speed: SimFixed,
    pub weight: SimFixed,
    pub time_scale: SimFixed,
    pub radius: SimFixed,
    pub last_movement_tick: u64,
    pub is_active: bool,
    pub movement_class: GhostMovementClass,
}

impl Encode for EntityCore {
    fn encode(&self, enc: &mut Encoder) {
        self.entity_id.encode(enc);
        self.position.encode(enc);
        self.velocity.encode(enc);
        self.facing.encode(enc);
        self.knockback_vel.encode(enc);
        self.move_speed.encode(enc);
        self.weight.encode(enc);
        self.time_scale.encode(enc);
        self.radius.encode(enc);
        enc.write_u64(self.last_movement_tick);
        enc.write_bool(self.is_active);
        self.movement_class.encode(enc);
    }
}

impl Decode for EntityCore {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            entity_id: EntityId::decode(dec)?,
            position: Vec2F::decode(dec)?,
            velocity: Vec2F::decode(dec)?,
            facing: SimFixed::decode(dec)?,
            knockback_vel: Vec2F::decode(dec)?,
            move_speed: SimFixed::decode(dec)?,
            weight: SimFixed::decode(dec)?,
            time_scale: SimFixed::decode(dec)?,
            radius: SimFixed::decode(dec)?,
            last_movement_tick: dec.read_u64()?,
            is_active: dec.read_bool()?,
            movement_class: GhostMovementClass::decode(dec)?,
        })
    }
}

/// Authoritative entity storage pairing engine core state with opaque game extension bytes.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EntityRecord {
    pub core: EntityCore,
    pub game_ext: Vec<u8>,
}

impl Encode for EntityRecord {
    fn encode(&self, enc: &mut Encoder) {
        self.core.encode(enc);
        enc.write_bytes(&self.game_ext);
    }
}

impl Decode for EntityRecord {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            core: EntityCore::decode(dec)?,
            game_ext: dec.read_bytes(MAX_GAME_EXT_BYTES)?,
        })
    }
}

/// Partial or full entity state delta for snapshot or replication paths.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EntityStateUpdate {
    pub entity_id: EntityId,
    pub core_delta: Option<EntityCore>,
    pub game_ext_delta: Option<Vec<u8>>,
}

impl Encode for EntityStateUpdate {
    fn encode(&self, enc: &mut Encoder) {
        self.entity_id.encode(enc);
        enc.write_option(&self.core_delta);
        enc.write_option_bytes(&self.game_ext_delta);
    }
}

impl Decode for EntityStateUpdate {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            entity_id: EntityId::decode(dec)?,
            core_delta: dec.read_option()?,
            game_ext_delta: dec.read_option_bytes(MAX_GAME_EXT_BYTES)?,
        })
    }
}

/// Complete point-in-time snapshot of an entity for spawn and transfer.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SoftStateSnapshot {
    pub entity_id: EntityId,
    pub core: EntityCore,
    pub game_ext: Vec<u8>,
    pub snapshot_tick: u64,
    pub data_epoch: u32,
}

impl Encode for SoftStateSnapshot {
    fn encode(&self, enc: &mut Encoder) {
        self.entity_id.encode(enc);
        self.core.encode(enc);
        enc.write_bytes(&self.game_ext);
        enc.write_u64(self.snapshot_tick);
        enc.write_u32(self.data_epoch);
    }
}

impl Decode for SoftStateSnapshot {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            entity_id: EntityId::decode(dec)?,
            core: EntityCore::decode(dec)?,
            game_ext: dec.read_bytes(MAX_GAME_EXT_BYTES)?,
            snapshot_tick: dec.read_u64()?,
            data_epoch: dec.read_u32()?,
        })
    }
}

/// Game-blind moving collision actor simulated by the Spatial Arbiter.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ProjectileActor {
    pub projectile_id: EntityId,
    pub owner_id: EntityId,
    pub position: Vec2F,
    pub velocity: Vec2F,
    pub collision: CollisionGeometry,
    pub homing_target: Option<EntityId>,
    pub pierce_remaining: u16,
    pub fuse_remaining_ticks: u32,
    pub ttl_ticks: u32,
    pub origin_arbiter_id: u32,
    pub data_epoch: u32,
    pub game_payload: Vec<u8>,
}

impl Encode for ProjectileActor {
    fn encode(&self, enc: &mut Encoder) {
        self.projectile_id.encode(enc);
        self.owner_id.encode(enc);
        self.position.encode(enc);
        self.velocity.encode(enc);
        self.collision.encode(enc);
        enc.write_option(&self.homing_target);
        enc.write_u16(self.pierce_remaining);
        enc.write_u32(self.fuse_remaining_ticks);
        enc.write_u32(self.ttl_ticks);
        enc.write_u32(self.origin_arbiter_id);
        enc.write_u32(self.data_epoch);
        enc.write_bytes(&self.game_payload);
    }
}

impl Decode for ProjectileActor {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            projectile_id: EntityId::decode(dec)?,
            owner_id: EntityId::decode(dec)?,
            position: Vec2F::decode(dec)?,
            velocity: Vec2F::decode(dec)?,
            collision: CollisionGeometry::decode(dec)?,
            homing_target: dec.read_option()?,
            pierce_remaining: dec.read_u16()?,
            fuse_remaining_ticks: dec.read_u32()?,
            ttl_ticks: dec.read_u32()?,
            origin_arbiter_id: dec.read_u32()?,
            data_epoch: dec.read_u32()?,
            game_payload: dec.read_bytes(MAX_ACTOR_GAME_PAYLOAD_BYTES)?,
        })
    }
}

/// Stationary or entity-attached periodic collision region simulated by the Spatial Arbiter.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ZoneActor {
    pub zone_id: EntityId,
    pub owner_id: EntityId,
    pub attached_entity: Option<EntityId>,
    pub position: Vec2F,
    pub collision: CollisionGeometry,
    pub pulse_interval_ticks: u32,
    pub ticks_until_next_pulse: u32,
    pub remaining_duration_ticks: u32,
    pub data_epoch: u32,
    pub game_payload: Vec<u8>,
}

impl Encode for ZoneActor {
    fn encode(&self, enc: &mut Encoder) {
        self.zone_id.encode(enc);
        self.owner_id.encode(enc);
        enc.write_option(&self.attached_entity);
        self.position.encode(enc);
        self.collision.encode(enc);
        enc.write_u32(self.pulse_interval_ticks);
        enc.write_u32(self.ticks_until_next_pulse);
        enc.write_u32(self.remaining_duration_ticks);
        enc.write_u32(self.data_epoch);
        enc.write_bytes(&self.game_payload);
    }
}

impl Decode for ZoneActor {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            zone_id: EntityId::decode(dec)?,
            owner_id: EntityId::decode(dec)?,
            attached_entity: dec.read_option()?,
            position: Vec2F::decode(dec)?,
            collision: CollisionGeometry::decode(dec)?,
            pulse_interval_ticks: dec.read_u32()?,
            ticks_until_next_pulse: dec.read_u32()?,
            remaining_duration_ticks: dec.read_u32()?,
            data_epoch: dec.read_u32()?,
            game_payload: dec.read_bytes(MAX_ACTOR_GAME_PAYLOAD_BYTES)?,
        })
    }
}

/// Directed cross-arbiter opaque game payload deduplicated by `event_id`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct OpaqueRelay {
    pub target_arbiter_id: u32,
    pub event_id: Uuid,
    pub payload: Vec<u8>,
}

impl Encode for OpaqueRelay {
    fn encode(&self, enc: &mut Encoder) {
        enc.write_u32(self.target_arbiter_id);
        self.event_id.encode(enc);
        enc.write_bytes(&self.payload);
    }
}

impl Decode for OpaqueRelay {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            target_arbiter_id: dec.read_u32()?,
            event_id: Uuid::decode(dec)?,
            payload: dec.read_bytes(MAX_RELAY_PAYLOAD_BYTES)?,
        })
    }
}

/// Durable off-tick event envelope published asynchronously to the Event Bus.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HardEventRecord {
    pub event_id: Uuid,
    pub topic: String,
    pub partition_key: String,
    pub event_type: u16,
    pub tick: u64,
    pub payload: Vec<u8>,
}

impl Encode for HardEventRecord {
    fn encode(&self, enc: &mut Encoder) {
        self.event_id.encode(enc);
        enc.write_string(&self.topic);
        enc.write_string(&self.partition_key);
        enc.write_u16(self.event_type);
        enc.write_u64(self.tick);
        enc.write_bytes(&self.payload);
    }
}

impl Decode for HardEventRecord {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            event_id: Uuid::decode(dec)?,
            topic: dec.read_string(MAX_HARD_EVENT_TOPIC_BYTES)?,
            partition_key: dec.read_string(MAX_HARD_EVENT_KEY_BYTES)?,
            event_type: dec.read_u16()?,
            tick: dec.read_u64()?,
            payload: dec.read_bytes(MAX_HARD_EVENT_PAYLOAD_BYTES)?,
        })
    }
}

/// Spatial escalation request forwarded from an Arbiter to the Mesh Controller.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct GlobalEventRequest {
    pub event_id: Uuid,
    pub center: Vec2F,
    pub collision: CollisionGeometry,
    pub lead_time_ticks: u32,
    pub data_epoch: u32,
    pub payload: Vec<u8>,
}

impl Encode for GlobalEventRequest {
    fn encode(&self, enc: &mut Encoder) {
        self.event_id.encode(enc);
        self.center.encode(enc);
        self.collision.encode(enc);
        enc.write_u32(self.lead_time_ticks);
        enc.write_u32(self.data_epoch);
        enc.write_bytes(&self.payload);
    }
}

impl Decode for GlobalEventRequest {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            event_id: Uuid::decode(dec)?,
            center: Vec2F::decode(dec)?,
            collision: CollisionGeometry::decode(dec)?,
            lead_time_ticks: dec.read_u32()?,
            data_epoch: dec.read_u32()?,
            payload: dec.read_bytes(MAX_GLOBAL_EVENT_PAYLOAD_BYTES)?,
        })
    }
}

/// Bounded opaque game notification targeted at a single entity session.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct NotificationFrame {
    pub target_entity: EntityId,
    pub payload: Vec<u8>,
}

impl Encode for NotificationFrame {
    fn encode(&self, enc: &mut Encoder) {
        self.target_entity.encode(enc);
        enc.write_bytes(&self.payload);
    }
}

impl Decode for NotificationFrame {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            target_entity: EntityId::decode(dec)?,
            payload: dec.read_bytes(MAX_NOTIFICATION_PAYLOAD_BYTES)?,
        })
    }
}

/// Pure deterministic output returned by game-plugin callbacks on the 60Hz tick.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct ActionOutcome {
    pub entity_mutations: BTreeMap<EntityId, EntityRecord>,
    pub spawn_projectiles: Vec<ProjectileActor>,
    pub spawn_zones: Vec<ZoneActor>,
    pub outgoing_relays: Vec<OpaqueRelay>,
    pub hard_events: Vec<HardEventRecord>,
    pub downstream_notifications: Vec<NotificationFrame>,
    pub global_event_requests: Vec<GlobalEventRequest>,
}

impl Encode for ActionOutcome {
    fn encode(&self, enc: &mut Encoder) {
        enc.write_ordered_map(&self.entity_mutations);
        enc.write_vec(&self.spawn_projectiles);
        enc.write_vec(&self.spawn_zones);
        enc.write_vec(&self.outgoing_relays);
        enc.write_vec(&self.hard_events);
        enc.write_vec(&self.downstream_notifications);
        enc.write_vec(&self.global_event_requests);
    }
}

impl Decode for ActionOutcome {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            entity_mutations: dec.read_ordered_map(MAX_ENTITY_MUTATIONS)?,
            spawn_projectiles: dec.read_vec(MAX_SPAWN_PROJECTILES)?,
            spawn_zones: dec.read_vec(MAX_SPAWN_ZONES)?,
            outgoing_relays: dec.read_vec(MAX_OUTGOING_RELAYS)?,
            hard_events: dec.read_vec(MAX_HARD_EVENTS)?,
            downstream_notifications: dec.read_vec(MAX_DOWNSTREAM_NOTIFICATIONS)?,
            global_event_requests: dec.read_vec(MAX_GLOBAL_EVENT_REQUESTS)?,
        })
    }
}

/// Static engine-level NPC scheduling tier.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
#[repr(u8)]
pub enum NpcTier {
    Tier0Passive = 0,
    Tier1Local = 1,
    Tier2Tactical = 2,
    Tier3Commander = 3,
}

impl Encode for NpcTier {
    #[inline]
    fn encode(&self, enc: &mut Encoder) {
        enc.write_u8(*self as u8);
    }
}

impl Decode for NpcTier {
    #[inline]
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        match dec.read_u8()? {
            0 => Ok(Self::Tier0Passive),
            1 => Ok(Self::Tier1Local),
            2 => Ok(Self::Tier2Tactical),
            3 => Ok(Self::Tier3Commander),
            _ => Err(WireDecodeError::MalformedFrame("unknown NpcTier discriminant")),
        }
    }
}

/// Deterministic output of a local NPC tick step.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct NpcDecision {
    pub entity_id: EntityId,
    pub desired_velocity: Vec2F,
    pub facing: SimFixed,
    pub action_intent_id: Option<u16>,
    pub action_payload: Option<Vec<u8>>,
}

impl Encode for NpcDecision {
    fn encode(&self, enc: &mut Encoder) {
        self.entity_id.encode(enc);
        self.desired_velocity.encode(enc);
        self.facing.encode(enc);
        enc.write_option(&self.action_intent_id);
        enc.write_option_bytes(&self.action_payload);
    }
}

impl Decode for NpcDecision {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            entity_id: EntityId::decode(dec)?,
            desired_velocity: Vec2F::decode(dec)?,
            facing: SimFixed::decode(dec)?,
            action_intent_id: dec.read_option()?,
            action_payload: dec.read_option_bytes(MAX_NPC_ACTION_PAYLOAD_BYTES)?,
        })
    }
}

/// Opaque commander override directive scoped to Arbiter-local target entities.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AiDirective {
    pub directive_id: Uuid,
    pub commander_id: EntityId,
    pub target_entities: Vec<EntityId>,
    pub issued_tick: u64,
    pub ttl_ticks: u32,
    pub payload: Vec<u8>,
}

impl Encode for AiDirective {
    fn encode(&self, enc: &mut Encoder) {
        self.directive_id.encode(enc);
        self.commander_id.encode(enc);
        enc.write_vec(&self.target_entities);
        enc.write_u64(self.issued_tick);
        enc.write_u32(self.ttl_ticks);
        enc.write_bytes(&self.payload);
    }
}

impl Decode for AiDirective {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            directive_id: Uuid::decode(dec)?,
            commander_id: EntityId::decode(dec)?,
            target_entities: dec.read_vec(MAX_DIRECTIVE_TARGETS)?,
            issued_tick: dec.read_u64()?,
            ttl_ticks: dec.read_u32()?,
            payload: dec.read_bytes(MAX_DIRECTIVE_PAYLOAD_BYTES)?,
        })
    }
}
