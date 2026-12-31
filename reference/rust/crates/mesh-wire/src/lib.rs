#![forbid(unsafe_code)]

//! `mesh-wire` — Canonical Little-Endian binary codec, `ADR-0004` envelope,
//! 63-byte intra-mesh RUDP HMAC-SHA256 framing (`ADR-0006`), and schema types
//! from `spec/schemas/engine/{primitives,config,entity_core,handoffs,envelopes,client_wire}.yaml`.

pub mod client_wire;
pub mod codec;
pub mod config;
pub mod entity_core;
pub mod envelopes;
pub mod framing;
pub mod handoffs;
pub mod primitives;

pub use mesh_core::{
    CollisionGeometry, DilationConfig, EntityId, NetCoord, NetVec2, Rect, SimFixed, Vec2F,
};

pub use client_wire::{
    AuthRequest, AuthResult, AuthStatus, ClientControlPayload, ClientEnvelope, ClientLane,
    ClientMovementInput, DeviceTelemetryEnvelope, EdgeAck, EdgeEnvelope, EdgeReject,
    EngineIntentId, EngineMovementProposal, EntityDeltaSnapshot, P2pVisualHint, RejectReason,
};
pub use codec::{decode_strict, encode_to_vec, Decode, Decoder, Encode, Encoder, WireDecodeError};
pub use config::{BootConfig, LiveConfig};
pub use entity_core::{
    ActionOutcome, AiDirective, EntityCore, EntityRecord, EntityStateUpdate, GlobalEventRequest,
    HardEventRecord, NotificationFrame, NpcDecision, NpcTier, OpaqueRelay, ProjectileActor,
    SoftStateSnapshot, ZoneActor,
};
pub use envelopes::{
    ActionProposal, AiNodeRegistration, ArbiterCrashedEvent, ArbiterHeartbeat, CommanderBinding,
    ControllerCommand, CreepDirective, DataEpochManifest, DeadLetterRecord, DownstreamPayload,
    EdgeNodeRegistration, EngineAction, GlobalEventEnvelope, MeshInternalEvent, NeighborRegion,
    SessionMapping, SyncHeartbeat,
};
pub use framing::{
    build_rudp_datagram, compute_rudp_hmac_tag, unwrap_envelope, verify_rudp_datagram,
    wrap_envelope, MeshAuthHeader, RudpChannel, ENVELOPE_HEADER_LEN, RUDP_HEADER_LEN,
    RUDP_MAC_COVERED_HEADER_LEN, WIRE_PROTOCOL_VERSION,
};
pub use handoffs::{
    EntityHandoffMessage, EntitySnapshot, LedgerBucketSnapshot, LedgerEntrySnapshot,
    MergeHandoffMessage, MergeSnapshot, MergeWalDelta, ProjectileHandoffMessage,
    ProjectileSnapshot, SplitHandoffMessage, SplitSnapshot, SplitWalDelta,
};
pub use primitives::{
    GhostMovementClass, GhostQuality, GhostUpdate, LedgerInsertResult, MAX_CLIENT_WS_FRAME_BYTES,
    MAX_EVENT_AGE_TICKS,
};
