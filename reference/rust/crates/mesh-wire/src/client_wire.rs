//! Client ↔ Edge wire protocol types from `spec/schemas/engine/client_wire.yaml`.

use mesh_core::{EntityId, NetVec2, SimFixed};
use uuid::Uuid;

use crate::codec::{Decode, Decoder, Encode, Encoder, WireDecodeError};

const MAX_ACCOUNT_TOKEN_BYTES: usize = 1024;
const MAX_CLIENT_BUILD_BYTES: usize = 64;
const MAX_PLATFORM_TAG_BYTES: usize = 32;
const MAX_REFRESH_TOKEN_BYTES: usize = 1024;
const MAX_CLIENT_ENVELOPE_PAYLOAD_BYTES: usize = 65000;
const MAX_DETAIL_BYTES: usize = 128;
const MAX_ENTITY_EXT_DELTA_BYTES: usize = 2048;
const MAX_VISUAL_HINT_PAYLOAD_BYTES: usize = 512;
const MAX_WORLD_SNAPSHOT_ENTITIES: usize = 512;
const MAX_WORLD_SNAPSHOT_DESPAWNED: usize = 256;
const MAX_META_RESPONSE_PAYLOAD_BYTES: usize = 32768;

/// Reserved engine intent IDs in `0x0000–0x00FF`; game templates own `>= 0x0100` (`ADR-0003`).
pub struct EngineIntentId;

impl EngineIntentId {
    pub const MOVEMENT: u16 = 1;
    pub const LOGOUT: u16 = 2;
    pub const PING: u16 = 16;
    pub const PONG: u16 = 17;
    pub const TELEMETRY: u16 = 18;
    pub const GAME_INTENT_MIN: u16 = 256;
}

/// Client-to-Edge multiplexed WebSocket lane selector.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
#[repr(u8)]
pub enum ClientLane {
    Control = 0,
    Action = 1,
    Meta = 2,
}

impl Encode for ClientLane {
    #[inline]
    fn encode(&self, enc: &mut Encoder) {
        enc.write_u8(*self as u8);
    }
}

impl Decode for ClientLane {
    #[inline]
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        match dec.read_u8()? {
            0 => Ok(Self::Control),
            1 => Ok(Self::Action),
            2 => Ok(Self::Meta),
            _ => Err(WireDecodeError::MalformedFrame("unknown ClientLane discriminant")),
        }
    }
}

/// Zero-trust Client-to-Edge movement intent (Stage 1 of `ADR-0003`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ClientMovementInput {
    pub client_seq: u32,
    pub move_dir_x: i32,
    pub move_dir_y: i32,
}

impl Encode for ClientMovementInput {
    fn encode(&self, enc: &mut Encoder) {
        enc.write_u32(self.client_seq);
        enc.write_i32(self.move_dir_x);
        enc.write_i32(self.move_dir_y);
    }
}

impl Decode for ClientMovementInput {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            client_seq: dec.read_u32()?,
            move_dir_x: dec.read_i32()?,
            move_dir_y: dec.read_i32()?,
        })
    }
}

/// Edge-validated movement proposal forwarded to Arbiter (Stage 2 of `ADR-0003`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct EngineMovementProposal {
    pub entity_id: EntityId,
    pub move_dir_x: SimFixed,
    pub move_dir_y: SimFixed,
    pub client_seq: u32,
    pub client_tick: u64,
}

impl Encode for EngineMovementProposal {
    fn encode(&self, enc: &mut Encoder) {
        self.entity_id.encode(enc);
        self.move_dir_x.encode(enc);
        self.move_dir_y.encode(enc);
        enc.write_u32(self.client_seq);
        enc.write_u64(self.client_tick);
    }
}

impl Decode for EngineMovementProposal {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            entity_id: EntityId::decode(dec)?,
            move_dir_x: SimFixed::decode(dec)?,
            move_dir_y: SimFixed::decode(dec)?,
            client_seq: dec.read_u32()?,
            client_tick: dec.read_u64()?,
        })
    }
}

/// Initial authentication or session-resume request from client.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AuthRequest {
    pub account_token: String,
    pub client_build: String,
    pub protocol_version: u16,
    pub resume_session_id: Option<Uuid>,
}

impl Encode for AuthRequest {
    fn encode(&self, enc: &mut Encoder) {
        enc.write_string(&self.account_token);
        enc.write_string(&self.client_build);
        enc.write_u16(self.protocol_version);
        enc.write_option(&self.resume_session_id);
    }
}

impl Decode for AuthRequest {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            account_token: dec.read_string(MAX_ACCOUNT_TOKEN_BYTES)?,
            client_build: dec.read_string(MAX_CLIENT_BUILD_BYTES)?,
            protocol_version: dec.read_u16()?,
            resume_session_id: dec.read_option()?,
        })
    }
}

/// Outcome of client authentication or session resume.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
#[repr(u8)]
pub enum AuthStatus {
    Ok = 0,
    InvalidToken = 1,
    SessionConflict = 2,
    RateLimited = 3,
    UnsupportedProtocol = 4,
    ServerFull = 5,
}

impl Encode for AuthStatus {
    #[inline]
    fn encode(&self, enc: &mut Encoder) {
        enc.write_u8(*self as u8);
    }
}

impl Decode for AuthStatus {
    #[inline]
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        match dec.read_u8()? {
            0 => Ok(Self::Ok),
            1 => Ok(Self::InvalidToken),
            2 => Ok(Self::SessionConflict),
            3 => Ok(Self::RateLimited),
            4 => Ok(Self::UnsupportedProtocol),
            5 => Ok(Self::ServerFull),
            _ => Err(WireDecodeError::MalformedFrame("unknown AuthStatus discriminant")),
        }
    }
}

/// Edge-to-Client session bootstrap response.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct AuthResult {
    pub status: AuthStatus,
    pub session_id: Option<Uuid>,
    pub entity_id: Option<EntityId>,
    pub data_epoch: u32,
    pub server_tick: u64,
    pub heartbeat_interval_ms: u32,
}

impl Encode for AuthResult {
    fn encode(&self, enc: &mut Encoder) {
        self.status.encode(enc);
        enc.write_option(&self.session_id);
        enc.write_option(&self.entity_id);
        enc.write_u32(self.data_epoch);
        enc.write_u64(self.server_tick);
        enc.write_u32(self.heartbeat_interval_ms);
    }
}

impl Decode for AuthResult {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            status: AuthStatus::decode(dec)?,
            session_id: dec.read_option()?,
            entity_id: dec.read_option()?,
            data_epoch: dec.read_u32()?,
            server_tick: dec.read_u64()?,
            heartbeat_interval_ms: dec.read_u32()?,
        })
    }
}

/// Best-effort non-authoritative client device and network telemetry.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DeviceTelemetryEnvelope {
    pub client_seq: u32,
    pub rtt_ms: u32,
    pub jitter_ms: u32,
    pub fps: u16,
    pub packet_loss_permille: u16,
    pub platform_tag: String,
}

impl Encode for DeviceTelemetryEnvelope {
    fn encode(&self, enc: &mut Encoder) {
        enc.write_u32(self.client_seq);
        enc.write_u32(self.rtt_ms);
        enc.write_u32(self.jitter_ms);
        enc.write_u16(self.fps);
        enc.write_u16(self.packet_loss_permille);
        enc.write_string(&self.platform_tag);
    }
}

impl Decode for DeviceTelemetryEnvelope {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            client_seq: dec.read_u32()?,
            rtt_ms: dec.read_u32()?,
            jitter_ms: dec.read_u32()?,
            fps: dec.read_u16()?,
            packet_loss_permille: dec.read_u16()?,
            platform_tag: dec.read_string(MAX_PLATFORM_TAG_BYTES)?,
        })
    }
}

/// Control-lane payloads sent from Client to Edge.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ClientControlPayload {
    ClientHello { auth: AuthRequest },
    AuthRefresh { refresh_token: String },
    Ping { client_time_us: u64, seq: u32 },
    Telemetry { report: DeviceTelemetryEnvelope },
    RequestLogout { client_seq: u32 },
}

impl Encode for ClientControlPayload {
    fn encode(&self, enc: &mut Encoder) {
        match self {
            Self::ClientHello { auth } => {
                enc.write_u8(0);
                auth.encode(enc);
            }
            Self::AuthRefresh { refresh_token } => {
                enc.write_u8(1);
                enc.write_string(refresh_token);
            }
            Self::Ping {
                client_time_us,
                seq,
            } => {
                enc.write_u8(2);
                enc.write_u64(*client_time_us);
                enc.write_u32(*seq);
            }
            Self::Telemetry { report } => {
                enc.write_u8(3);
                report.encode(enc);
            }
            Self::RequestLogout { client_seq } => {
                enc.write_u8(4);
                enc.write_u32(*client_seq);
            }
        }
    }
}

impl Decode for ClientControlPayload {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        match dec.read_u8()? {
            0 => Ok(Self::ClientHello {
                auth: AuthRequest::decode(dec)?,
            }),
            1 => Ok(Self::AuthRefresh {
                refresh_token: dec.read_string(MAX_REFRESH_TOKEN_BYTES)?,
            }),
            2 => Ok(Self::Ping {
                client_time_us: dec.read_u64()?,
                seq: dec.read_u32()?,
            }),
            3 => Ok(Self::Telemetry {
                report: DeviceTelemetryEnvelope::decode(dec)?,
            }),
            4 => Ok(Self::RequestLogout {
                client_seq: dec.read_u32()?,
            }),
            _ => Err(WireDecodeError::MalformedFrame(
                "unknown ClientControlPayload discriminant",
            )),
        }
    }
}

/// Canonical Client-to-Edge envelope carrying control, action, or meta bytes.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ClientEnvelope {
    pub wire_version: u16,
    pub lane: ClientLane,
    pub client_seq: u32,
    pub client_tick: u64,
    pub intent_id: u16,
    pub event_id: Uuid,
    pub payload: Vec<u8>,
}

impl Encode for ClientEnvelope {
    fn encode(&self, enc: &mut Encoder) {
        enc.write_u16(self.wire_version);
        self.lane.encode(enc);
        enc.write_u32(self.client_seq);
        enc.write_u64(self.client_tick);
        enc.write_u16(self.intent_id);
        self.event_id.encode(enc);
        enc.write_bytes(&self.payload);
    }
}

impl Decode for ClientEnvelope {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            wire_version: dec.read_u16()?,
            lane: ClientLane::decode(dec)?,
            client_seq: dec.read_u32()?,
            client_tick: dec.read_u64()?,
            intent_id: dec.read_u16()?,
            event_id: Uuid::decode(dec)?,
            payload: dec.read_bytes(MAX_CLIENT_ENVELOPE_PAYLOAD_BYTES)?,
        })
    }
}

/// Deterministic Edge rejection reason codes (`tag_type: u16`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
#[repr(u16)]
pub enum RejectReason {
    MalformedFrame = 0,
    UnsupportedVersion = 1,
    UnknownIntent = 2,
    RateLimited = 3,
    DataEpochMismatch = 4,
    QueueFull = 5,
    LedgerSaturated = 6,
    EntityNotFound = 7,
    Unauthenticated = 8,
    PayloadTooLarge = 9,
}

impl Encode for RejectReason {
    #[inline]
    fn encode(&self, enc: &mut Encoder) {
        enc.write_u16(*self as u16);
    }
}

impl Decode for RejectReason {
    #[inline]
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        match dec.read_u16()? {
            0 => Ok(Self::MalformedFrame),
            1 => Ok(Self::UnsupportedVersion),
            2 => Ok(Self::UnknownIntent),
            3 => Ok(Self::RateLimited),
            4 => Ok(Self::DataEpochMismatch),
            5 => Ok(Self::QueueFull),
            6 => Ok(Self::LedgerSaturated),
            7 => Ok(Self::EntityNotFound),
            8 => Ok(Self::Unauthenticated),
            9 => Ok(Self::PayloadTooLarge),
            _ => Err(WireDecodeError::MalformedFrame("unknown RejectReason discriminant")),
        }
    }
}

/// Immediate ingress acceptance acknowledgment from Edge to Client.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct EdgeAck {
    pub event_id: Uuid,
    pub client_seq: u32,
    pub server_tick: u64,
}

impl Encode for EdgeAck {
    fn encode(&self, enc: &mut Encoder) {
        self.event_id.encode(enc);
        enc.write_u32(self.client_seq);
        enc.write_u64(self.server_tick);
    }
}

impl Decode for EdgeAck {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            event_id: Uuid::decode(dec)?,
            client_seq: dec.read_u32()?,
            server_tick: dec.read_u64()?,
        })
    }
}

/// Explicit fail-closed rejection notice from Edge to Client.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EdgeReject {
    pub event_id: Uuid,
    pub client_seq: u32,
    pub reason: RejectReason,
    pub detail: String,
}

impl Encode for EdgeReject {
    fn encode(&self, enc: &mut Encoder) {
        self.event_id.encode(enc);
        enc.write_u32(self.client_seq);
        self.reason.encode(enc);
        enc.write_string(&self.detail);
    }
}

impl Decode for EdgeReject {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            event_id: Uuid::decode(dec)?,
            client_seq: dec.read_u32()?,
            reason: RejectReason::decode(dec)?,
            detail: dec.read_string(MAX_DETAIL_BYTES)?,
        })
    }
}

/// Per-entity quantized state delta delivered to clients in `WorldSnapshot`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EntityDeltaSnapshot {
    pub entity_id: EntityId,
    pub position: NetVec2,
    pub velocity: NetVec2,
    pub facing_quantized: i32,
    pub is_active: bool,
    pub game_ext_delta: Vec<u8>,
}

impl Encode for EntityDeltaSnapshot {
    fn encode(&self, enc: &mut Encoder) {
        self.entity_id.encode(enc);
        self.position.encode(enc);
        self.velocity.encode(enc);
        enc.write_i32(self.facing_quantized);
        enc.write_bool(self.is_active);
        enc.write_bytes(&self.game_ext_delta);
    }
}

impl Decode for EntityDeltaSnapshot {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            entity_id: EntityId::decode(dec)?,
            position: NetVec2::decode(dec)?,
            velocity: NetVec2::decode(dec)?,
            facing_quantized: dec.read_i32()?,
            is_active: dec.read_bool()?,
            game_ext_delta: dec.read_bytes(MAX_ENTITY_EXT_DELTA_BYTES)?,
        })
    }
}

/// Optimistic non-authoritative visual hint relayed via Edge P2P fast path.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct P2pVisualHint {
    pub source_edge_id: u32,
    pub entity_id: EntityId,
    pub hint_seq: u32,
    pub server_tick: u64,
    pub intent_id: u16,
    pub position: NetVec2,
    pub direction: NetVec2,
    pub visual_payload: Vec<u8>,
}

impl Encode for P2pVisualHint {
    fn encode(&self, enc: &mut Encoder) {
        enc.write_u32(self.source_edge_id);
        self.entity_id.encode(enc);
        enc.write_u32(self.hint_seq);
        enc.write_u64(self.server_tick);
        enc.write_u16(self.intent_id);
        self.position.encode(enc);
        self.direction.encode(enc);
        enc.write_bytes(&self.visual_payload);
    }
}

impl Decode for P2pVisualHint {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            source_edge_id: dec.read_u32()?,
            entity_id: EntityId::decode(dec)?,
            hint_seq: dec.read_u32()?,
            server_tick: dec.read_u64()?,
            intent_id: dec.read_u16()?,
            position: NetVec2::decode(dec)?,
            direction: NetVec2::decode(dec)?,
            visual_payload: dec.read_bytes(MAX_VISUAL_HINT_PAYLOAD_BYTES)?,
        })
    }
}

/// Canonical Edge-to-Client tagged union envelope.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum EdgeEnvelope {
    AuthResponse {
        result: AuthResult,
    },
    AuthRefreshRequired {
        expires_in_ms: u32,
    },
    Pong {
        client_time_us: u64,
        server_time_us: u64,
        server_tick: u64,
        seq: u32,
    },
    Ack {
        ack: EdgeAck,
    },
    Reject {
        reject: EdgeReject,
    },
    WorldSnapshot {
        server_tick: u64,
        data_epoch: u32,
        dilation_factor: SimFixed,
        entities: Vec<EntityDeltaSnapshot>,
        despawned: Vec<EntityId>,
    },
    MetaResponse {
        correlation_id: Uuid,
        payload: Vec<u8>,
    },
    VisualHint {
        hint: P2pVisualHint,
    },
    LogoutComplete {
        reason: u8,
    },
}

impl Encode for EdgeEnvelope {
    fn encode(&self, enc: &mut Encoder) {
        match self {
            Self::AuthResponse { result } => {
                enc.write_u8(0);
                result.encode(enc);
            }
            Self::AuthRefreshRequired { expires_in_ms } => {
                enc.write_u8(1);
                enc.write_u32(*expires_in_ms);
            }
            Self::Pong {
                client_time_us,
                server_time_us,
                server_tick,
                seq,
            } => {
                enc.write_u8(2);
                enc.write_u64(*client_time_us);
                enc.write_u64(*server_time_us);
                enc.write_u64(*server_tick);
                enc.write_u32(*seq);
            }
            Self::Ack { ack } => {
                enc.write_u8(3);
                ack.encode(enc);
            }
            Self::Reject { reject } => {
                enc.write_u8(4);
                reject.encode(enc);
            }
            Self::WorldSnapshot {
                server_tick,
                data_epoch,
                dilation_factor,
                entities,
                despawned,
            } => {
                enc.write_u8(5);
                enc.write_u64(*server_tick);
                enc.write_u32(*data_epoch);
                dilation_factor.encode(enc);
                enc.write_vec(entities);
                enc.write_vec(despawned);
            }
            Self::MetaResponse {
                correlation_id,
                payload,
            } => {
                enc.write_u8(6);
                correlation_id.encode(enc);
                enc.write_bytes(payload);
            }
            Self::VisualHint { hint } => {
                enc.write_u8(7);
                hint.encode(enc);
            }
            Self::LogoutComplete { reason } => {
                enc.write_u8(8);
                enc.write_u8(*reason);
            }
        }
    }
}

impl Decode for EdgeEnvelope {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        match dec.read_u8()? {
            0 => Ok(Self::AuthResponse {
                result: AuthResult::decode(dec)?,
            }),
            1 => Ok(Self::AuthRefreshRequired {
                expires_in_ms: dec.read_u32()?,
            }),
            2 => Ok(Self::Pong {
                client_time_us: dec.read_u64()?,
                server_time_us: dec.read_u64()?,
                server_tick: dec.read_u64()?,
                seq: dec.read_u32()?,
            }),
            3 => Ok(Self::Ack {
                ack: EdgeAck::decode(dec)?,
            }),
            4 => Ok(Self::Reject {
                reject: EdgeReject::decode(dec)?,
            }),
            5 => Ok(Self::WorldSnapshot {
                server_tick: dec.read_u64()?,
                data_epoch: dec.read_u32()?,
                dilation_factor: SimFixed::decode(dec)?,
                entities: dec.read_vec(MAX_WORLD_SNAPSHOT_ENTITIES)?,
                despawned: dec.read_vec(MAX_WORLD_SNAPSHOT_DESPAWNED)?,
            }),
            6 => Ok(Self::MetaResponse {
                correlation_id: Uuid::decode(dec)?,
                payload: dec.read_bytes(MAX_META_RESPONSE_PAYLOAD_BYTES)?,
            }),
            7 => Ok(Self::VisualHint {
                hint: P2pVisualHint::decode(dec)?,
            }),
            8 => Ok(Self::LogoutComplete {
                reason: dec.read_u8()?,
            }),
            _ => Err(WireDecodeError::MalformedFrame(
                "unknown EdgeEnvelope discriminant",
            )),
        }
    }
}
