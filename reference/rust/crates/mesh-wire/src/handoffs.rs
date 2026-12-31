//! Cross-arbiter boundary handoff, split, and merge messages from `spec/schemas/engine/handoffs.yaml`.

use mesh_core::{EntityId, Rect};
use uuid::Uuid;

use crate::codec::{Decode, Decoder, Encode, Encoder, WireDecodeError};
use crate::entity_core::{EntityRecord, ProjectileActor, ZoneActor};

const MAX_BUCKET_ENTRIES: usize = 4096;
const MAX_RECENT_LEDGER_KEYS: usize = 64;
const MAX_SNAPSHOT_ENTITIES: usize = 4096;
const MAX_SNAPSHOT_PROJECTILES: usize = 4096;
const MAX_SNAPSHOT_ZONES: usize = 512;
const MAX_SNAPSHOT_BUCKETS: usize = 64;
const MAX_WAL_ENTITIES: usize = 1024;
const MAX_WAL_REMOVED: usize = 1024;
const MAX_WAL_LEDGER_ENTRIES: usize = 1024;

/// Single deduplication key entry captured from an Arbiter idempotency ring bucket.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct LedgerEntrySnapshot {
    pub event_id: Uuid,
    pub accepted_tick: u64,
}

impl Encode for LedgerEntrySnapshot {
    fn encode(&self, enc: &mut Encoder) {
        self.event_id.encode(enc);
        enc.write_u64(self.accepted_tick);
    }
}

impl Decode for LedgerEntrySnapshot {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            event_id: Uuid::decode(dec)?,
            accepted_tick: dec.read_u64()?,
        })
    }
}

/// Bounded snapshot of one tick bucket in the idempotency ledger ring.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LedgerBucketSnapshot {
    pub tick_bucket: u64,
    pub entries: Vec<LedgerEntrySnapshot>,
    pub saturated_fail_closed: bool,
}

impl Encode for LedgerBucketSnapshot {
    fn encode(&self, enc: &mut Encoder) {
        enc.write_u64(self.tick_bucket);
        enc.write_vec(&self.entries);
        enc.write_bool(self.saturated_fail_closed);
    }
}

impl Decode for LedgerBucketSnapshot {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            tick_bucket: dec.read_u64()?,
            entries: dec.read_vec(MAX_BUCKET_ENTRIES)?,
            saturated_fail_closed: dec.read_bool()?,
        })
    }
}

/// Mid-flight projectile state transferred between neighboring Arbiters.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ProjectileSnapshot {
    pub actor: ProjectileActor,
    pub source_arbiter_id: u32,
    pub target_arbiter_id: u32,
    pub handoff_tick: u64,
}

impl Encode for ProjectileSnapshot {
    fn encode(&self, enc: &mut Encoder) {
        self.actor.encode(enc);
        enc.write_u32(self.source_arbiter_id);
        enc.write_u32(self.target_arbiter_id);
        enc.write_u64(self.handoff_tick);
    }
}

impl Decode for ProjectileSnapshot {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            actor: ProjectileActor::decode(dec)?,
            source_arbiter_id: dec.read_u32()?,
            target_arbiter_id: dec.read_u32()?,
            handoff_tick: dec.read_u64()?,
        })
    }
}

/// Three-phase boundary handoff protocol messages for `ProjectileActor` ownership.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ProjectileHandoffMessage {
    Prepare {
        handoff_id: Uuid,
        snapshot: ProjectileSnapshot,
    },
    Ack {
        handoff_id: Uuid,
        accepted: bool,
    },
    Commit {
        handoff_id: Uuid,
    },
    Abort {
        handoff_id: Uuid,
        reason: u8,
    },
}

impl Encode for ProjectileHandoffMessage {
    fn encode(&self, enc: &mut Encoder) {
        match self {
            Self::Prepare {
                handoff_id,
                snapshot,
            } => {
                enc.write_u8(0);
                handoff_id.encode(enc);
                snapshot.encode(enc);
            }
            Self::Ack {
                handoff_id,
                accepted,
            } => {
                enc.write_u8(1);
                handoff_id.encode(enc);
                enc.write_bool(*accepted);
            }
            Self::Commit { handoff_id } => {
                enc.write_u8(2);
                handoff_id.encode(enc);
            }
            Self::Abort { handoff_id, reason } => {
                enc.write_u8(3);
                handoff_id.encode(enc);
                enc.write_u8(*reason);
            }
        }
    }
}

impl Decode for ProjectileHandoffMessage {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        match dec.read_u8()? {
            0 => Ok(Self::Prepare {
                handoff_id: Uuid::decode(dec)?,
                snapshot: ProjectileSnapshot::decode(dec)?,
            }),
            1 => Ok(Self::Ack {
                handoff_id: Uuid::decode(dec)?,
                accepted: dec.read_bool()?,
            }),
            2 => Ok(Self::Commit {
                handoff_id: Uuid::decode(dec)?,
            }),
            3 => Ok(Self::Abort {
                handoff_id: Uuid::decode(dec)?,
                reason: dec.read_u8()?,
            }),
            _ => Err(WireDecodeError::MalformedFrame(
                "unknown ProjectileHandoffMessage discriminant",
            )),
        }
    }
}

/// Authoritative entity state and recent dedupe keys for boundary handoff.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EntitySnapshot {
    pub record: EntityRecord,
    pub source_arbiter_id: u32,
    pub target_arbiter_id: u32,
    pub handoff_tick: u64,
    pub data_epoch: u32,
    pub recent_ledger_keys: Vec<LedgerEntrySnapshot>,
}

impl Encode for EntitySnapshot {
    fn encode(&self, enc: &mut Encoder) {
        self.record.encode(enc);
        enc.write_u32(self.source_arbiter_id);
        enc.write_u32(self.target_arbiter_id);
        enc.write_u64(self.handoff_tick);
        enc.write_u32(self.data_epoch);
        enc.write_vec(&self.recent_ledger_keys);
    }
}

impl Decode for EntitySnapshot {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            record: EntityRecord::decode(dec)?,
            source_arbiter_id: dec.read_u32()?,
            target_arbiter_id: dec.read_u32()?,
            handoff_tick: dec.read_u64()?,
            data_epoch: dec.read_u32()?,
            recent_ledger_keys: dec.read_vec(MAX_RECENT_LEDGER_KEYS)?,
        })
    }
}

/// Three-phase boundary handoff protocol messages for `EntityRecord` ownership.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum EntityHandoffMessage {
    Prepare {
        handoff_id: Uuid,
        snapshot: EntitySnapshot,
    },
    Ack {
        handoff_id: Uuid,
        accepted: bool,
    },
    Commit {
        handoff_id: Uuid,
    },
    Abort {
        handoff_id: Uuid,
        reason: u8,
    },
}

impl Encode for EntityHandoffMessage {
    fn encode(&self, enc: &mut Encoder) {
        match self {
            Self::Prepare {
                handoff_id,
                snapshot,
            } => {
                enc.write_u8(0);
                handoff_id.encode(enc);
                snapshot.encode(enc);
            }
            Self::Ack {
                handoff_id,
                accepted,
            } => {
                enc.write_u8(1);
                handoff_id.encode(enc);
                enc.write_bool(*accepted);
            }
            Self::Commit { handoff_id } => {
                enc.write_u8(2);
                handoff_id.encode(enc);
            }
            Self::Abort { handoff_id, reason } => {
                enc.write_u8(3);
                handoff_id.encode(enc);
                enc.write_u8(*reason);
            }
        }
    }
}

impl Decode for EntityHandoffMessage {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        match dec.read_u8()? {
            0 => Ok(Self::Prepare {
                handoff_id: Uuid::decode(dec)?,
                snapshot: EntitySnapshot::decode(dec)?,
            }),
            1 => Ok(Self::Ack {
                handoff_id: Uuid::decode(dec)?,
                accepted: dec.read_bool()?,
            }),
            2 => Ok(Self::Commit {
                handoff_id: Uuid::decode(dec)?,
            }),
            3 => Ok(Self::Abort {
                handoff_id: Uuid::decode(dec)?,
                reason: dec.read_u8()?,
            }),
            _ => Err(WireDecodeError::MalformedFrame(
                "unknown EntityHandoffMessage discriminant",
            )),
        }
    }
}

/// Initial state snapshot transferred from parent Arbiter to child Arbiter during split.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SplitSnapshot {
    pub split_id: Uuid,
    pub parent_arbiter_id: u32,
    pub child_arbiter_id: u32,
    pub parent_bounds: Rect,
    pub child_bounds: Rect,
    pub snapshot_tick: u64,
    pub data_epoch: u32,
    pub entities: Vec<EntityRecord>,
    pub projectiles: Vec<ProjectileActor>,
    pub zones: Vec<ZoneActor>,
    pub ledger_buckets: Vec<LedgerBucketSnapshot>,
}

impl Encode for SplitSnapshot {
    fn encode(&self, enc: &mut Encoder) {
        self.split_id.encode(enc);
        enc.write_u32(self.parent_arbiter_id);
        enc.write_u32(self.child_arbiter_id);
        self.parent_bounds.encode(enc);
        self.child_bounds.encode(enc);
        enc.write_u64(self.snapshot_tick);
        enc.write_u32(self.data_epoch);
        enc.write_vec(&self.entities);
        enc.write_vec(&self.projectiles);
        enc.write_vec(&self.zones);
        enc.write_vec(&self.ledger_buckets);
    }
}

impl Decode for SplitSnapshot {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            split_id: Uuid::decode(dec)?,
            parent_arbiter_id: dec.read_u32()?,
            child_arbiter_id: dec.read_u32()?,
            parent_bounds: Rect::decode(dec)?,
            child_bounds: Rect::decode(dec)?,
            snapshot_tick: dec.read_u64()?,
            data_epoch: dec.read_u32()?,
            entities: dec.read_vec(MAX_SNAPSHOT_ENTITIES)?,
            projectiles: dec.read_vec(MAX_SNAPSHOT_PROJECTILES)?,
            zones: dec.read_vec(MAX_SNAPSHOT_ZONES)?,
            ledger_buckets: dec.read_vec(MAX_SNAPSHOT_BUCKETS)?,
        })
    }
}

/// Per-tick incremental mutation stream emitted during split catch-up.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SplitWalDelta {
    pub split_id: Uuid,
    pub tick: u64,
    pub entity_updates: Vec<EntityRecord>,
    pub removed_entities: Vec<EntityId>,
    pub ledger_entries: Vec<LedgerEntrySnapshot>,
}

impl Encode for SplitWalDelta {
    fn encode(&self, enc: &mut Encoder) {
        self.split_id.encode(enc);
        enc.write_u64(self.tick);
        enc.write_vec(&self.entity_updates);
        enc.write_vec(&self.removed_entities);
        enc.write_vec(&self.ledger_entries);
    }
}

impl Decode for SplitWalDelta {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            split_id: Uuid::decode(dec)?,
            tick: dec.read_u64()?,
            entity_updates: dec.read_vec(MAX_WAL_ENTITIES)?,
            removed_entities: dec.read_vec(MAX_WAL_REMOVED)?,
            ledger_entries: dec.read_vec(MAX_WAL_LEDGER_ENTRIES)?,
        })
    }
}

/// Three-phase protocol messages orchestrating an Arbiter cell split.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SplitHandoffMessage {
    Prepare {
        snapshot: SplitSnapshot,
    },
    WalDelta {
        delta: SplitWalDelta,
    },
    Ack {
        split_id: Uuid,
        last_applied_tick: u64,
    },
    Commit {
        split_id: Uuid,
        cutover_tick: u64,
    },
    Abort {
        split_id: Uuid,
        reason: u8,
    },
}

impl Encode for SplitHandoffMessage {
    fn encode(&self, enc: &mut Encoder) {
        match self {
            Self::Prepare { snapshot } => {
                enc.write_u8(0);
                snapshot.encode(enc);
            }
            Self::WalDelta { delta } => {
                enc.write_u8(1);
                delta.encode(enc);
            }
            Self::Ack {
                split_id,
                last_applied_tick,
            } => {
                enc.write_u8(2);
                split_id.encode(enc);
                enc.write_u64(*last_applied_tick);
            }
            Self::Commit {
                split_id,
                cutover_tick,
            } => {
                enc.write_u8(3);
                split_id.encode(enc);
                enc.write_u64(*cutover_tick);
            }
            Self::Abort { split_id, reason } => {
                enc.write_u8(4);
                split_id.encode(enc);
                enc.write_u8(*reason);
            }
        }
    }
}

impl Decode for SplitHandoffMessage {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        match dec.read_u8()? {
            0 => Ok(Self::Prepare {
                snapshot: SplitSnapshot::decode(dec)?,
            }),
            1 => Ok(Self::WalDelta {
                delta: SplitWalDelta::decode(dec)?,
            }),
            2 => Ok(Self::Ack {
                split_id: Uuid::decode(dec)?,
                last_applied_tick: dec.read_u64()?,
            }),
            3 => Ok(Self::Commit {
                split_id: Uuid::decode(dec)?,
                cutover_tick: dec.read_u64()?,
            }),
            4 => Ok(Self::Abort {
                split_id: Uuid::decode(dec)?,
                reason: dec.read_u8()?,
            }),
            _ => Err(WireDecodeError::MalformedFrame(
                "unknown SplitHandoffMessage discriminant",
            )),
        }
    }
}

/// Initial state snapshot transferred from retiring Arbiter to absorbing Arbiter during merge.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MergeSnapshot {
    pub merge_id: Uuid,
    pub retiring_arbiter_id: u32,
    pub absorbing_arbiter_id: u32,
    pub merged_bounds: Rect,
    pub snapshot_tick: u64,
    pub data_epoch: u32,
    pub entities: Vec<EntityRecord>,
    pub projectiles: Vec<ProjectileActor>,
    pub zones: Vec<ZoneActor>,
    pub ledger_buckets: Vec<LedgerBucketSnapshot>,
}

impl Encode for MergeSnapshot {
    fn encode(&self, enc: &mut Encoder) {
        self.merge_id.encode(enc);
        enc.write_u32(self.retiring_arbiter_id);
        enc.write_u32(self.absorbing_arbiter_id);
        self.merged_bounds.encode(enc);
        enc.write_u64(self.snapshot_tick);
        enc.write_u32(self.data_epoch);
        enc.write_vec(&self.entities);
        enc.write_vec(&self.projectiles);
        enc.write_vec(&self.zones);
        enc.write_vec(&self.ledger_buckets);
    }
}

impl Decode for MergeSnapshot {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            merge_id: Uuid::decode(dec)?,
            retiring_arbiter_id: dec.read_u32()?,
            absorbing_arbiter_id: dec.read_u32()?,
            merged_bounds: Rect::decode(dec)?,
            snapshot_tick: dec.read_u64()?,
            data_epoch: dec.read_u32()?,
            entities: dec.read_vec(MAX_SNAPSHOT_ENTITIES)?,
            projectiles: dec.read_vec(MAX_SNAPSHOT_PROJECTILES)?,
            zones: dec.read_vec(MAX_SNAPSHOT_ZONES)?,
            ledger_buckets: dec.read_vec(MAX_SNAPSHOT_BUCKETS)?,
        })
    }
}

/// Per-tick incremental mutation stream emitted during merge catch-up.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MergeWalDelta {
    pub merge_id: Uuid,
    pub tick: u64,
    pub entity_updates: Vec<EntityRecord>,
    pub removed_entities: Vec<EntityId>,
    pub ledger_entries: Vec<LedgerEntrySnapshot>,
}

impl Encode for MergeWalDelta {
    fn encode(&self, enc: &mut Encoder) {
        self.merge_id.encode(enc);
        enc.write_u64(self.tick);
        enc.write_vec(&self.entity_updates);
        enc.write_vec(&self.removed_entities);
        enc.write_vec(&self.ledger_entries);
    }
}

impl Decode for MergeWalDelta {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            merge_id: Uuid::decode(dec)?,
            tick: dec.read_u64()?,
            entity_updates: dec.read_vec(MAX_WAL_ENTITIES)?,
            removed_entities: dec.read_vec(MAX_WAL_REMOVED)?,
            ledger_entries: dec.read_vec(MAX_WAL_LEDGER_ENTRIES)?,
        })
    }
}

/// Three-phase protocol messages orchestrating an Arbiter cell merge.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum MergeHandoffMessage {
    Prepare {
        snapshot: MergeSnapshot,
    },
    WalDelta {
        delta: MergeWalDelta,
    },
    Ack {
        merge_id: Uuid,
        last_applied_tick: u64,
    },
    Commit {
        merge_id: Uuid,
        cutover_tick: u64,
    },
    Abort {
        merge_id: Uuid,
        reason: u8,
    },
}

impl Encode for MergeHandoffMessage {
    fn encode(&self, enc: &mut Encoder) {
        match self {
            Self::Prepare { snapshot } => {
                enc.write_u8(0);
                snapshot.encode(enc);
            }
            Self::WalDelta { delta } => {
                enc.write_u8(1);
                delta.encode(enc);
            }
            Self::Ack {
                merge_id,
                last_applied_tick,
            } => {
                enc.write_u8(2);
                merge_id.encode(enc);
                enc.write_u64(*last_applied_tick);
            }
            Self::Commit {
                merge_id,
                cutover_tick,
            } => {
                enc.write_u8(3);
                merge_id.encode(enc);
                enc.write_u64(*cutover_tick);
            }
            Self::Abort { merge_id, reason } => {
                enc.write_u8(4);
                merge_id.encode(enc);
                enc.write_u8(*reason);
            }
        }
    }
}

impl Decode for MergeHandoffMessage {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        match dec.read_u8()? {
            0 => Ok(Self::Prepare {
                snapshot: MergeSnapshot::decode(dec)?,
            }),
            1 => Ok(Self::WalDelta {
                delta: MergeWalDelta::decode(dec)?,
            }),
            2 => Ok(Self::Ack {
                merge_id: Uuid::decode(dec)?,
                last_applied_tick: dec.read_u64()?,
            }),
            3 => Ok(Self::Commit {
                merge_id: Uuid::decode(dec)?,
                cutover_tick: dec.read_u64()?,
            }),
            4 => Ok(Self::Abort {
                merge_id: Uuid::decode(dec)?,
                reason: dec.read_u8()?,
            }),
            _ => Err(WireDecodeError::MalformedFrame(
                "unknown MergeHandoffMessage discriminant",
            )),
        }
    }
}
