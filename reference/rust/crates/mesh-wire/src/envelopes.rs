//! Control-plane, Edge-Arbiter, and intra-mesh envelopes from `spec/schemas/engine/envelopes.yaml`.

use mesh_core::{CollisionGeometry, EntityId, Rect, SimFixed, Vec2F};
use uuid::Uuid;

use crate::codec::{Decode, Decoder, Encode, Encoder, WireDecodeError};
use crate::config::LiveConfig;
use crate::entity_core::{AiDirective, EntityCore, NotificationFrame, OpaqueRelay, SoftStateSnapshot};
use crate::handoffs::{
    EntityHandoffMessage, MergeHandoffMessage, ProjectileHandoffMessage, SplitHandoffMessage,
};
use crate::primitives::GhostUpdate;

const MAX_GAME_INTENT_PAYLOAD_BYTES: usize = 4096;
const MAX_ENDPOINT_BYTES: usize = 128;
const MAX_PUBLIC_ENDPOINT_BYTES: usize = 256;
const MAX_ASSET_URI_BYTES: usize = 512;
const MAX_GLOBAL_EVENT_PAYLOAD_BYTES: usize = 4096;
const MAX_NEIGHBORS: usize = 64;
const MAX_GAME_EXT_DELTA_BYTES: usize = 4096;
const MAX_DETAIL_BYTES: usize = 128;
const MAX_AFFECTED_ENTITIES: usize = 4096;
const MAX_DLQ_TOPIC_BYTES: usize = 128;
const MAX_DLQ_SERVICE_BYTES: usize = 64;
const MAX_DLQ_ERROR_MSG_BYTES: usize = 256;
const MAX_DLQ_PAYLOAD_BYTES: usize = 16384;

/// Game-blind action variant carried inside an Edge-to-Arbiter proposal.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum EngineAction {
    Movement {
        move_dir_x: SimFixed,
        move_dir_y: SimFixed,
        client_seq: u32,
    },
    InitiateLogout {
        is_safe_zone: bool,
    },
    GameIntent {
        intent_id: u16,
        payload: Vec<u8>,
    },
}

impl Encode for EngineAction {
    fn encode(&self, enc: &mut Encoder) {
        match self {
            Self::Movement {
                move_dir_x,
                move_dir_y,
                client_seq,
            } => {
                enc.write_u8(0);
                move_dir_x.encode(enc);
                move_dir_y.encode(enc);
                enc.write_u32(*client_seq);
            }
            Self::InitiateLogout { is_safe_zone } => {
                enc.write_u8(1);
                enc.write_bool(*is_safe_zone);
            }
            Self::GameIntent { intent_id, payload } => {
                enc.write_u8(2);
                enc.write_u16(*intent_id);
                enc.write_bytes(payload);
            }
        }
    }
}

impl Decode for EngineAction {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        match dec.read_u8()? {
            0 => Ok(Self::Movement {
                move_dir_x: SimFixed::decode(dec)?,
                move_dir_y: SimFixed::decode(dec)?,
                client_seq: dec.read_u32()?,
            }),
            1 => Ok(Self::InitiateLogout {
                is_safe_zone: dec.read_bool()?,
            }),
            2 => Ok(Self::GameIntent {
                intent_id: dec.read_u16()?,
                payload: dec.read_bytes(MAX_GAME_INTENT_PAYLOAD_BYTES)?,
            }),
            _ => Err(WireDecodeError::MalformedFrame(
                "unknown EngineAction discriminant",
            )),
        }
    }
}

/// Universal Edge-to-Arbiter proposal envelope deduplicated by `event_id`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ActionProposal {
    pub event_id: Uuid,
    pub entity_id: EntityId,
    pub client_tick: u64,
    pub data_epoch: u32,
    pub action: EngineAction,
}

impl Encode for ActionProposal {
    fn encode(&self, enc: &mut Encoder) {
        self.event_id.encode(enc);
        self.entity_id.encode(enc);
        enc.write_u64(self.client_tick);
        enc.write_u32(self.data_epoch);
        self.action.encode(enc);
    }
}

impl Decode for ActionProposal {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            event_id: Uuid::decode(dec)?,
            entity_id: EntityId::decode(dec)?,
            client_tick: dec.read_u64()?,
            data_epoch: dec.read_u32()?,
            action: EngineAction::decode(dec)?,
        })
    }
}

/// Spatial jurisdiction, endpoints, and current dilation factor for an adjacent Arbiter.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct NeighborRegion {
    pub arbiter_id: u32,
    pub bounds: Rect,
    pub udp_endpoint: String,
    pub tcp_endpoint: String,
    pub dilation_factor: SimFixed,
}

impl Encode for NeighborRegion {
    fn encode(&self, enc: &mut Encoder) {
        enc.write_u32(self.arbiter_id);
        self.bounds.encode(enc);
        enc.write_string(&self.udp_endpoint);
        enc.write_string(&self.tcp_endpoint);
        self.dilation_factor.encode(enc);
    }
}

impl Decode for NeighborRegion {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            arbiter_id: dec.read_u32()?,
            bounds: Rect::decode(dec)?,
            udp_endpoint: dec.read_string(MAX_ENDPOINT_BYTES)?,
            tcp_endpoint: dec.read_string(MAX_ENDPOINT_BYTES)?,
            dilation_factor: SimFixed::decode(dec)?,
        })
    }
}

/// Periodic liveness and load report sent from an Arbiter to the Mesh Controller.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ArbiterHeartbeat {
    pub arbiter_id: u32,
    pub current_tick: u64,
    pub entity_count: u32,
    pub projectile_count: u32,
    pub dilation_factor: SimFixed,
    pub tick_duration_us: u32,
    pub data_epoch: u32,
    pub bounds: Rect,
}

impl Encode for ArbiterHeartbeat {
    fn encode(&self, enc: &mut Encoder) {
        enc.write_u32(self.arbiter_id);
        enc.write_u64(self.current_tick);
        enc.write_u32(self.entity_count);
        enc.write_u32(self.projectile_count);
        self.dilation_factor.encode(enc);
        enc.write_u32(self.tick_duration_us);
        enc.write_u32(self.data_epoch);
        self.bounds.encode(enc);
    }
}

impl Decode for ArbiterHeartbeat {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            arbiter_id: dec.read_u32()?,
            current_tick: dec.read_u64()?,
            entity_count: dec.read_u32()?,
            projectile_count: dec.read_u32()?,
            dilation_factor: SimFixed::decode(dec)?,
            tick_duration_us: dec.read_u32()?,
            data_epoch: dec.read_u32()?,
            bounds: Rect::decode(dec)?,
        })
    }
}

/// Authoritative metronome tick sample broadcast from the Mesh Controller.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SyncHeartbeat {
    pub controller_tick: u64,
    pub issued_unix_us: u64,
    pub auth_epoch: u32,
}

impl Encode for SyncHeartbeat {
    fn encode(&self, enc: &mut Encoder) {
        enc.write_u64(self.controller_tick);
        enc.write_u64(self.issued_unix_us);
        enc.write_u32(self.auth_epoch);
    }
}

impl Decode for SyncHeartbeat {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            controller_tick: dec.read_u64()?,
            issued_unix_us: dec.read_u64()?,
            auth_epoch: dec.read_u32()?,
        })
    }
}

/// Signed asset reference instructing Arbiters to prepare a new data epoch.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DataEpochManifest {
    pub new_epoch: u32,
    pub asset_uri: String,
    pub sha256: [u8; 32],
}

impl Encode for DataEpochManifest {
    fn encode(&self, enc: &mut Encoder) {
        enc.write_u32(self.new_epoch);
        enc.write_string(&self.asset_uri);
        enc.write_raw_bytes(&self.sha256);
    }
}

impl Decode for DataEpochManifest {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            new_epoch: dec.read_u32()?,
            asset_uri: dec.read_string(MAX_ASSET_URI_BYTES)?,
            sha256: dec.read_array::<32>()?,
        })
    }
}

/// Scheduled wide-area opaque event fanned out by the Mesh Controller.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct GlobalEventEnvelope {
    pub event_id: Uuid,
    pub execute_at_tick: u64,
    pub center: Vec2F,
    pub collision: CollisionGeometry,
    pub data_epoch: u32,
    pub payload: Vec<u8>,
}

impl Encode for GlobalEventEnvelope {
    fn encode(&self, enc: &mut Encoder) {
        self.event_id.encode(enc);
        enc.write_u64(self.execute_at_tick);
        self.center.encode(enc);
        self.collision.encode(enc);
        enc.write_u32(self.data_epoch);
        enc.write_bytes(&self.payload);
    }
}

impl Decode for GlobalEventEnvelope {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            event_id: Uuid::decode(dec)?,
            execute_at_tick: dec.read_u64()?,
            center: Vec2F::decode(dec)?,
            collision: CollisionGeometry::decode(dec)?,
            data_epoch: dec.read_u32()?,
            payload: dec.read_bytes(MAX_GLOBAL_EVENT_PAYLOAD_BYTES)?,
        })
    }
}

/// Control-plane command sent from Mesh Controller to Spatial Arbiter over TCP.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ControllerCommand {
    AssignJurisdiction {
        bounds: Rect,
        neighbors: Vec<NeighborRegion>,
    },
    UpdateNeighbors {
        neighbors: Vec<NeighborRegion>,
    },
    BeginSplit {
        split_id: Uuid,
        child_arbiter_id: u32,
        child_tcp_endpoint: String,
        parent_bounds: Rect,
        child_bounds: Rect,
    },
    BeginMerge {
        merge_id: Uuid,
        absorbing_arbiter_id: u32,
        absorbing_tcp_endpoint: String,
        merged_bounds: Rect,
    },
    ExecuteGlobalEvent {
        event: GlobalEventEnvelope,
    },
    PrepareDataEpoch {
        manifest: DataEpochManifest,
    },
    UpdateLiveConfig {
        config: LiveConfig,
    },
    RotateAuthKey {
        auth_epoch: u32,
        key: [u8; 32],
    },
    SyncClock {
        heartbeat: SyncHeartbeat,
    },
    DrainAndShutdown {
        reason: u8,
    },
}

impl Encode for ControllerCommand {
    fn encode(&self, enc: &mut Encoder) {
        match self {
            Self::AssignJurisdiction { bounds, neighbors } => {
                enc.write_u8(0);
                bounds.encode(enc);
                enc.write_vec(neighbors);
            }
            Self::UpdateNeighbors { neighbors } => {
                enc.write_u8(1);
                enc.write_vec(neighbors);
            }
            Self::BeginSplit {
                split_id,
                child_arbiter_id,
                child_tcp_endpoint,
                parent_bounds,
                child_bounds,
            } => {
                enc.write_u8(2);
                split_id.encode(enc);
                enc.write_u32(*child_arbiter_id);
                enc.write_string(child_tcp_endpoint);
                parent_bounds.encode(enc);
                child_bounds.encode(enc);
            }
            Self::BeginMerge {
                merge_id,
                absorbing_arbiter_id,
                absorbing_tcp_endpoint,
                merged_bounds,
            } => {
                enc.write_u8(3);
                merge_id.encode(enc);
                enc.write_u32(*absorbing_arbiter_id);
                enc.write_string(absorbing_tcp_endpoint);
                merged_bounds.encode(enc);
            }
            Self::ExecuteGlobalEvent { event } => {
                enc.write_u8(4);
                event.encode(enc);
            }
            Self::PrepareDataEpoch { manifest } => {
                enc.write_u8(5);
                manifest.encode(enc);
            }
            Self::UpdateLiveConfig { config } => {
                enc.write_u8(6);
                config.encode(enc);
            }
            Self::RotateAuthKey { auth_epoch, key } => {
                enc.write_u8(7);
                enc.write_u32(*auth_epoch);
                enc.write_raw_bytes(key);
            }
            Self::SyncClock { heartbeat } => {
                enc.write_u8(8);
                heartbeat.encode(enc);
            }
            Self::DrainAndShutdown { reason } => {
                enc.write_u8(9);
                enc.write_u8(*reason);
            }
        }
    }
}

impl Decode for ControllerCommand {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        match dec.read_u8()? {
            0 => Ok(Self::AssignJurisdiction {
                bounds: Rect::decode(dec)?,
                neighbors: dec.read_vec(MAX_NEIGHBORS)?,
            }),
            1 => Ok(Self::UpdateNeighbors {
                neighbors: dec.read_vec(MAX_NEIGHBORS)?,
            }),
            2 => Ok(Self::BeginSplit {
                split_id: Uuid::decode(dec)?,
                child_arbiter_id: dec.read_u32()?,
                child_tcp_endpoint: dec.read_string(MAX_ENDPOINT_BYTES)?,
                parent_bounds: Rect::decode(dec)?,
                child_bounds: Rect::decode(dec)?,
            }),
            3 => Ok(Self::BeginMerge {
                merge_id: Uuid::decode(dec)?,
                absorbing_arbiter_id: dec.read_u32()?,
                absorbing_tcp_endpoint: dec.read_string(MAX_ENDPOINT_BYTES)?,
                merged_bounds: Rect::decode(dec)?,
            }),
            4 => Ok(Self::ExecuteGlobalEvent {
                event: GlobalEventEnvelope::decode(dec)?,
            }),
            5 => Ok(Self::PrepareDataEpoch {
                manifest: DataEpochManifest::decode(dec)?,
            }),
            6 => Ok(Self::UpdateLiveConfig {
                config: LiveConfig::decode(dec)?,
            }),
            7 => Ok(Self::RotateAuthKey {
                auth_epoch: dec.read_u32()?,
                key: dec.read_array::<32>()?,
            }),
            8 => Ok(Self::SyncClock {
                heartbeat: SyncHeartbeat::decode(dec)?,
            }),
            9 => Ok(Self::DrainAndShutdown {
                reason: dec.read_u8()?,
            }),
            _ => Err(WireDecodeError::MalformedFrame(
                "unknown ControllerCommand discriminant",
            )),
        }
    }
}

/// Authenticated intra-mesh event exchanged between Arbiters over RUDP.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum MeshInternalEvent {
    GhostUpdate { update: GhostUpdate },
    ProjectileHandoff { msg: ProjectileHandoffMessage },
    EntityHandoff { msg: EntityHandoffMessage },
    SplitHandoff { msg: SplitHandoffMessage },
    MergeHandoff { msg: MergeHandoffMessage },
    OpaqueRelay { relay: OpaqueRelay },
    SpawnEntity { snapshot: SoftStateSnapshot },
}

impl Encode for MeshInternalEvent {
    fn encode(&self, enc: &mut Encoder) {
        match self {
            Self::GhostUpdate { update } => {
                enc.write_u8(0);
                update.encode(enc);
            }
            Self::ProjectileHandoff { msg } => {
                enc.write_u8(1);
                msg.encode(enc);
            }
            Self::EntityHandoff { msg } => {
                enc.write_u8(2);
                msg.encode(enc);
            }
            Self::SplitHandoff { msg } => {
                enc.write_u8(3);
                msg.encode(enc);
            }
            Self::MergeHandoff { msg } => {
                enc.write_u8(4);
                msg.encode(enc);
            }
            Self::OpaqueRelay { relay } => {
                enc.write_u8(5);
                relay.encode(enc);
            }
            Self::SpawnEntity { snapshot } => {
                enc.write_u8(6);
                snapshot.encode(enc);
            }
        }
    }
}

impl Decode for MeshInternalEvent {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        match dec.read_u8()? {
            0 => Ok(Self::GhostUpdate {
                update: GhostUpdate::decode(dec)?,
            }),
            1 => Ok(Self::ProjectileHandoff {
                msg: ProjectileHandoffMessage::decode(dec)?,
            }),
            2 => Ok(Self::EntityHandoff {
                msg: EntityHandoffMessage::decode(dec)?,
            }),
            3 => Ok(Self::SplitHandoff {
                msg: SplitHandoffMessage::decode(dec)?,
            }),
            4 => Ok(Self::MergeHandoff {
                msg: MergeHandoffMessage::decode(dec)?,
            }),
            5 => Ok(Self::OpaqueRelay {
                relay: OpaqueRelay::decode(dec)?,
            }),
            6 => Ok(Self::SpawnEntity {
                snapshot: SoftStateSnapshot::decode(dec)?,
            }),
            _ => Err(WireDecodeError::MalformedFrame(
                "unknown MeshInternalEvent discriminant",
            )),
        }
    }
}

/// Arbiter-to-Edge downstream state, acknowledgement, and telemetry messages.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum DownstreamPayload {
    EntityDelta {
        entity_id: EntityId,
        core: EntityCore,
        game_ext_delta: Vec<u8>,
    },
    EntityDespawn {
        entity_id: EntityId,
    },
    ActionAck {
        event_id: Uuid,
        accepted_tick: u64,
    },
    ActionFailed {
        event_id: Uuid,
        reason_code: u16,
        detail: String,
    },
    GameNotification {
        notification: NotificationFrame,
    },
    DilationTelemetry {
        dilation_factor: SimFixed,
        entity_count: u32,
    },
}

impl Encode for DownstreamPayload {
    fn encode(&self, enc: &mut Encoder) {
        match self {
            Self::EntityDelta {
                entity_id,
                core,
                game_ext_delta,
            } => {
                enc.write_u8(0);
                entity_id.encode(enc);
                core.encode(enc);
                enc.write_bytes(game_ext_delta);
            }
            Self::EntityDespawn { entity_id } => {
                enc.write_u8(1);
                entity_id.encode(enc);
            }
            Self::ActionAck {
                event_id,
                accepted_tick,
            } => {
                enc.write_u8(2);
                event_id.encode(enc);
                enc.write_u64(*accepted_tick);
            }
            Self::ActionFailed {
                event_id,
                reason_code,
                detail,
            } => {
                enc.write_u8(3);
                event_id.encode(enc);
                enc.write_u16(*reason_code);
                enc.write_string(detail);
            }
            Self::GameNotification { notification } => {
                enc.write_u8(4);
                notification.encode(enc);
            }
            Self::DilationTelemetry {
                dilation_factor,
                entity_count,
            } => {
                enc.write_u8(5);
                dilation_factor.encode(enc);
                enc.write_u32(*entity_count);
            }
        }
    }
}

impl Decode for DownstreamPayload {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        match dec.read_u8()? {
            0 => Ok(Self::EntityDelta {
                entity_id: EntityId::decode(dec)?,
                core: EntityCore::decode(dec)?,
                game_ext_delta: dec.read_bytes(MAX_GAME_EXT_DELTA_BYTES)?,
            }),
            1 => Ok(Self::EntityDespawn {
                entity_id: EntityId::decode(dec)?,
            }),
            2 => Ok(Self::ActionAck {
                event_id: Uuid::decode(dec)?,
                accepted_tick: dec.read_u64()?,
            }),
            3 => Ok(Self::ActionFailed {
                event_id: Uuid::decode(dec)?,
                reason_code: dec.read_u16()?,
                detail: dec.read_string(MAX_DETAIL_BYTES)?,
            }),
            4 => Ok(Self::GameNotification {
                notification: NotificationFrame::decode(dec)?,
            }),
            5 => Ok(Self::DilationTelemetry {
                dilation_factor: SimFixed::decode(dec)?,
                entity_count: dec.read_u32()?,
            }),
            _ => Err(WireDecodeError::MalformedFrame(
                "unknown DownstreamPayload discriminant",
            )),
        }
    }
}

/// Active session registry entry binding account, entity, Edge Node, and Arbiter.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SessionMapping {
    pub session_id: Uuid,
    pub account_id: Uuid,
    pub entity_id: EntityId,
    pub edge_node_id: u32,
    pub arbiter_id: u32,
    pub data_epoch: u32,
}

impl Encode for SessionMapping {
    fn encode(&self, enc: &mut Encoder) {
        self.session_id.encode(enc);
        self.account_id.encode(enc);
        self.entity_id.encode(enc);
        enc.write_u32(self.edge_node_id);
        enc.write_u32(self.arbiter_id);
        enc.write_u32(self.data_epoch);
    }
}

impl Decode for SessionMapping {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            session_id: Uuid::decode(dec)?,
            account_id: Uuid::decode(dec)?,
            entity_id: EntityId::decode(dec)?,
            edge_node_id: dec.read_u32()?,
            arbiter_id: dec.read_u32()?,
            data_epoch: dec.read_u32()?,
        })
    }
}

/// Service registration record advertised by an Edge Node.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EdgeNodeRegistration {
    pub edge_node_id: u32,
    pub tcp_endpoint: String,
    pub udp_endpoint: String,
    pub ws_public_endpoint: String,
    pub capacity_sessions: u32,
}

impl Encode for EdgeNodeRegistration {
    fn encode(&self, enc: &mut Encoder) {
        enc.write_u32(self.edge_node_id);
        enc.write_string(&self.tcp_endpoint);
        enc.write_string(&self.udp_endpoint);
        enc.write_string(&self.ws_public_endpoint);
        enc.write_u32(self.capacity_sessions);
    }
}

impl Decode for EdgeNodeRegistration {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            edge_node_id: dec.read_u32()?,
            tcp_endpoint: dec.read_string(MAX_ENDPOINT_BYTES)?,
            udp_endpoint: dec.read_string(MAX_ENDPOINT_BYTES)?,
            ws_public_endpoint: dec.read_string(MAX_PUBLIC_ENDPOINT_BYTES)?,
            capacity_sessions: dec.read_u32()?,
        })
    }
}

/// Service registration record advertised by an AI Node sidecar.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AiNodeRegistration {
    pub ai_node_id: u32,
    pub grpc_endpoint: String,
    pub max_commanders: u32,
}

impl Encode for AiNodeRegistration {
    fn encode(&self, enc: &mut Encoder) {
        enc.write_u32(self.ai_node_id);
        enc.write_string(&self.grpc_endpoint);
        enc.write_u32(self.max_commanders);
    }
}

impl Decode for AiNodeRegistration {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            ai_node_id: dec.read_u32()?,
            grpc_endpoint: dec.read_string(MAX_PUBLIC_ENDPOINT_BYTES)?,
            max_commanders: dec.read_u32()?,
        })
    }
}

/// Arbiter-local binding between a commander entity and its hosting AI Node.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CommanderBinding {
    pub commander_id: EntityId,
    pub ai_node_id: u32,
    pub arbiter_id: u32,
    pub region: Rect,
    pub bound_tick: u64,
}

impl Encode for CommanderBinding {
    fn encode(&self, enc: &mut Encoder) {
        self.commander_id.encode(enc);
        enc.write_u32(self.ai_node_id);
        enc.write_u32(self.arbiter_id);
        self.region.encode(enc);
        enc.write_u64(self.bound_tick);
    }
}

impl Decode for CommanderBinding {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            commander_id: EntityId::decode(dec)?,
            ai_node_id: dec.read_u32()?,
            arbiter_id: dec.read_u32()?,
            region: Rect::decode(dec)?,
            bound_tick: dec.read_u64()?,
        })
    }
}

/// Targeted AI directive routed to a subordinate local entity.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CreepDirective {
    pub entity_id: EntityId,
    pub directive: AiDirective,
}

impl Encode for CreepDirective {
    fn encode(&self, enc: &mut Encoder) {
        self.entity_id.encode(enc);
        self.directive.encode(enc);
    }
}

impl Decode for CreepDirective {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            entity_id: EntityId::decode(dec)?,
            directive: AiDirective::decode(dec)?,
        })
    }
}

/// Event Bus notification emitted when the Mesh Controller declares an Arbiter dead.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ArbiterCrashedEvent {
    pub event_id: Uuid,
    pub crashed_arbiter_id: u32,
    pub lost_bounds: Rect,
    pub last_known_tick: u64,
    pub detected_unix_us: u64,
    pub affected_entities: Vec<EntityId>,
}

impl Encode for ArbiterCrashedEvent {
    fn encode(&self, enc: &mut Encoder) {
        self.event_id.encode(enc);
        enc.write_u32(self.crashed_arbiter_id);
        self.lost_bounds.encode(enc);
        enc.write_u64(self.last_known_tick);
        enc.write_u64(self.detected_unix_us);
        enc.write_vec(&self.affected_entities);
    }
}

impl Decode for ArbiterCrashedEvent {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            event_id: Uuid::decode(dec)?,
            crashed_arbiter_id: dec.read_u32()?,
            lost_bounds: Rect::decode(dec)?,
            last_known_tick: dec.read_u64()?,
            detected_unix_us: dec.read_u64()?,
            affected_entities: dec.read_vec(MAX_AFFECTED_ENTITIES)?,
        })
    }
}

/// Durable dead-letter envelope retaining failed event metadata for replay tooling.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DeadLetterRecord {
    pub event_id: Uuid,
    pub source_topic: String,
    pub consumer_service: String,
    pub attempt_count: u16,
    pub error_code: u16,
    pub error_message: String,
    pub failed_unix_us: u64,
    pub original_payload: Vec<u8>,
}

impl Encode for DeadLetterRecord {
    fn encode(&self, enc: &mut Encoder) {
        self.event_id.encode(enc);
        enc.write_string(&self.source_topic);
        enc.write_string(&self.consumer_service);
        enc.write_u16(self.attempt_count);
        enc.write_u16(self.error_code);
        enc.write_string(&self.error_message);
        enc.write_u64(self.failed_unix_us);
        enc.write_bytes(&self.original_payload);
    }
}

impl Decode for DeadLetterRecord {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            event_id: Uuid::decode(dec)?,
            source_topic: dec.read_string(MAX_DLQ_TOPIC_BYTES)?,
            consumer_service: dec.read_string(MAX_DLQ_SERVICE_BYTES)?,
            attempt_count: dec.read_u16()?,
            error_code: dec.read_u16()?,
            error_message: dec.read_string(MAX_DLQ_ERROR_MSG_BYTES)?,
            failed_unix_us: dec.read_u64()?,
            original_payload: dec.read_bytes(MAX_DLQ_PAYLOAD_BYTES)?,
        })
    }
}
