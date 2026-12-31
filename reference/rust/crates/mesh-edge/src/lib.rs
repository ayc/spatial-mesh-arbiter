#![forbid(unsafe_code)]

//! `mesh-edge` — Deterministic, lock-free Edge Node gateway & Proxy Actor state machine
//! (`DET-01`, `DET-02`, `MEM-01`, `NET-03`, `NET-04`, `BOUND-01`).
//!
//! Handles:
//! - Hard 64 KiB client WebSocket binary frame cap (`MAX_CLIENT_WS_FRAME_BYTES`)
//! - Strict canonical `ClientEnvelope` decode and `wire_version` validation
//! - Control-lane auth (`ClientHello`, `Orphaned` session resume per Scenario K), `Ping`, `RequestLogout`
//! - Action-lane zero-trust `ClientMovementInput` -> Q32.32 `EngineAction::Movement` normalization
//! - Action-lane `GameIntent` (`>= 256`) `data_epoch` validation & `ActionProposal` dispatch
//! - Meta-lane opaque byte passthrough (`BOUND-01`)
//! - Downstream `DownstreamPayload` -> `EdgeEnvelope` translation (`ActionAck`, `ActionFailed`, `WorldSnapshot`)
//! - Non-authoritative P2P `P2pVisualHint` relay fan-out

use std::collections::{BTreeMap, BTreeSet, VecDeque};

use mesh_core::{EntityId, NetCoord, NetVec2, Rect, SimFixed, Vec2F};
use mesh_wire::{
    decode_strict, ActionProposal, AuthRequest, AuthResult, AuthStatus, ClientControlPayload,
    ClientEnvelope, ClientLane, ClientMovementInput, DownstreamPayload, EdgeAck, EdgeEnvelope,
    EdgeReject, EngineAction, EngineIntentId, EntityDeltaSnapshot, P2pVisualHint, RejectReason,
    SessionMapping, WireDecodeError, MAX_CLIENT_WS_FRAME_BYTES, WIRE_PROTOCOL_VERSION,
};
use uuid::Uuid;

/// Shard-constant coordinate quantization scale (`interest-management.md` §4).
pub const NET_COORD_SCALE: i32 = 100;

/// Maximum `EngineAction::GameIntent.payload` length per `spec/schemas/engine/envelopes.yaml`.
const MAX_GAME_INTENT_PAYLOAD_BYTES: usize = 4096;

/// Maximum `P2pVisualHint.visual_payload` length per `spec/schemas/engine/client_wire.yaml`.
const MAX_VISUAL_HINT_PAYLOAD_BYTES: usize = 512;

/// Bounded in-flight discrete proposal tracking cap (`MEM-01`).
const MAX_PENDING_PROPOSALS: usize = 16_384;

/// Default WebSocket liveness heartbeat interval advertised in `AuthResult`.
const DEFAULT_HEARTBEAT_INTERVAL_MS: u32 = 5000;

/// Lifecycle state of an Edge Node client session (`edge-crash.md`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum SessionState {
    Active,
    Orphaned,
    LoggingOut,
}

/// Per-session Proxy Actor state tracked on the Edge Node.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct EdgeSession {
    pub mapping: SessionMapping,
    pub state: SessionState,
    pub last_client_seq: u32,
    pub last_heartbeat_tick: u64,
    pub authenticated: bool,
}

/// Opaque Meta-lane request forwarded by the Edge Node to Meta Platform (`BOUND-01`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MetaForward {
    pub correlation_id: Uuid,
    pub session_id: Uuid,
    pub account_id: Uuid,
    pub entity_id: EntityId,
    pub intent_id: u16,
    pub payload: Vec<u8>,
}

/// Deterministic outcome produced by ingesting one raw client binary frame.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EdgeIngressOutcome {
    pub session_id: Option<Uuid>,
    pub client_reply: Option<EdgeEnvelope>,
    pub arbiter_proposal: Option<(u32, ActionProposal)>,
    pub meta_forward: Option<MetaForward>,
}

impl EdgeIngressOutcome {
    fn reject(event_id: Uuid, client_seq: u32, reason: RejectReason, detail: &str) -> Self {
        Self {
            session_id: None,
            client_reply: Some(EdgeEnvelope::Reject {
                reject: EdgeReject {
                    event_id,
                    client_seq,
                    reason,
                    detail: truncate_detail(detail),
                },
            }),
            arbiter_proposal: None,
            meta_forward: None,
        }
    }
}

/// Deterministic, lock-free Edge Node ingress/egress router and Proxy Actor manager.
#[derive(Debug, Clone)]
pub struct EdgeNode {
    pub edge_node_id: u32,
    pub data_epoch: u32,
    pub server_tick: u64,
    pub topology: BTreeMap<u32, Rect>,
    pub sessions: BTreeMap<Uuid, EdgeSession>,
    pub entity_to_session: BTreeMap<EntityId, Uuid>,
    pending_proposals: BTreeMap<Uuid, (Uuid, u32)>,
    pending_proposal_order: VecDeque<Uuid>,
    last_dilation_factor: SimFixed,
    last_entity_count: u32,
    last_server_time_us: u64,
    next_session_seq: u64,
}

impl EdgeNode {
    /// Creates a new `EdgeNode` at the given ID and `data_epoch`.
    pub fn new(edge_node_id: u32, data_epoch: u32) -> Self {
        Self {
            edge_node_id,
            data_epoch,
            server_tick: 0,
            topology: BTreeMap::new(),
            sessions: BTreeMap::new(),
            entity_to_session: BTreeMap::new(),
            pending_proposals: BTreeMap::new(),
            pending_proposal_order: VecDeque::new(),
            last_dilation_factor: SimFixed::ONE,
            last_entity_count: 0,
            last_server_time_us: 0,
            next_session_seq: 0,
        }
    }

    #[inline]
    pub fn last_dilation_factor(&self) -> SimFixed {
        self.last_dilation_factor
    }

    #[inline]
    pub fn last_entity_count(&self) -> u32 {
        self.last_entity_count
    }

    #[inline]
    pub fn set_server_tick(&mut self, server_tick: u64) {
        self.server_tick = server_tick;
    }

    #[inline]
    pub fn set_server_time_us(&mut self, server_time_us: u64) {
        self.last_server_time_us = server_time_us;
    }

    /// Replaces the cached Arbiter spatial topology (`BTreeMap<u32, Rect>`).
    pub fn update_topology(&mut self, cells: BTreeMap<u32, Rect>) {
        self.topology = cells;
    }

    /// Updates the Edge Node's active `data_epoch`.
    pub fn set_data_epoch(&mut self, epoch: u32) {
        self.data_epoch = epoch;
    }

    /// Rebinds an entity's session to a new owning `arbiter_id` after topology handoff/split/merge.
    pub fn rebind_entity_arbiter(&mut self, entity_id: EntityId, arbiter_id: u32) -> bool {
        let Some(&sid) = self.entity_to_session.get(&entity_id) else {
            return false;
        };
        if let Some(session) = self.sessions.get_mut(&sid) {
            session.mapping.arbiter_id = arbiter_id;
            true
        } else {
            false
        }
    }

    /// Registers or replaces a `SessionMapping` as an `Active` authenticated session.
    pub fn register_session(&mut self, mapping: SessionMapping) {
        let session = EdgeSession {
            mapping,
            state: SessionState::Active,
            last_client_seq: 0,
            last_heartbeat_tick: self.server_tick,
            authenticated: true,
        };
        self.entity_to_session
            .insert(mapping.entity_id, mapping.session_id);
        self.sessions.insert(mapping.session_id, session);
    }

    /// Resolves the owning `arbiter_id` for a world position via half-open `Rect::contains`.
    pub fn route_point(&self, pos: Vec2F) -> Option<u32> {
        self.topology
            .iter()
            .find(|(_, rect)| rect.contains(pos))
            .map(|(&id, _)| id)
    }

    /// Transitions all `Active` sessions to `Orphaned` (Scenario K Edge crash simulation).
    pub fn mark_all_orphaned(&mut self) {
        for session in self.sessions.values_mut() {
            if session.state == SessionState::Active {
                session.state = SessionState::Orphaned;
            }
        }
    }

    /// Fast-path claim of an `Orphaned` session onto `new_edge_id` (Scenario K).
    pub fn resume_session(
        &mut self,
        session_id: Uuid,
        new_edge_id: u32,
    ) -> Option<SessionMapping> {
        let session = self.sessions.get_mut(&session_id)?;
        if session.state != SessionState::Orphaned {
            return None;
        }
        session.state = SessionState::Active;
        session.mapping.edge_node_id = new_edge_id;
        session.authenticated = true;
        session.last_heartbeat_tick = self.server_tick;
        Some(session.mapping)
    }

    /// Validates, decodes, and routes a raw binary client WebSocket frame deterministically.
    pub fn handle_raw_client_frame(
        &mut self,
        session_id: Option<Uuid>,
        raw_bytes: &[u8],
    ) -> EdgeIngressOutcome {
        if raw_bytes.len() as u64 > MAX_CLIENT_WS_FRAME_BYTES {
            return EdgeIngressOutcome::reject(
                Uuid::nil(),
                0,
                RejectReason::PayloadTooLarge,
                "frame exceeds MAX_CLIENT_WS_FRAME_BYTES",
            );
        }

        let env: ClientEnvelope = match decode_strict(raw_bytes) {
            Ok(env) => env,
            Err(WireDecodeError::UnsupportedVersion(_)) => {
                return EdgeIngressOutcome::reject(
                    Uuid::nil(),
                    0,
                    RejectReason::UnsupportedVersion,
                    "unsupported wire version",
                );
            }
            Err(_) => {
                return EdgeIngressOutcome::reject(
                    Uuid::nil(),
                    0,
                    RejectReason::MalformedFrame,
                    "malformed ClientEnvelope",
                );
            }
        };

        if env.wire_version != WIRE_PROTOCOL_VERSION {
            return EdgeIngressOutcome::reject(
                env.event_id,
                env.client_seq,
                RejectReason::UnsupportedVersion,
                "wire_version mismatch",
            );
        }

        match env.lane {
            ClientLane::Control => self.handle_control_lane(session_id, env),
            ClientLane::Action => self.handle_action_lane(session_id, env),
            ClientLane::Meta => self.handle_meta_lane(session_id, env),
        }
    }

    fn handle_control_lane(
        &mut self,
        session_id: Option<Uuid>,
        env: ClientEnvelope,
    ) -> EdgeIngressOutcome {
        let ctrl: ClientControlPayload = match decode_strict(&env.payload) {
            Ok(c) => c,
            Err(_) => {
                return EdgeIngressOutcome::reject(
                    env.event_id,
                    env.client_seq,
                    RejectReason::MalformedFrame,
                    "malformed ClientControlPayload",
                );
            }
        };

        match ctrl {
            ClientControlPayload::ClientHello { auth } => {
                self.handle_client_hello(env.client_seq, auth)
            }
            ClientControlPayload::AuthRefresh { refresh_token } => {
                let Some(sid) = self.active_session_id(session_id) else {
                    return EdgeIngressOutcome::reject(
                        env.event_id,
                        env.client_seq,
                        RejectReason::Unauthenticated,
                        "session unauthenticated",
                    );
                };
                if refresh_token.is_empty() {
                    return EdgeIngressOutcome::reject(
                        env.event_id,
                        env.client_seq,
                        RejectReason::Unauthenticated,
                        "empty refresh token",
                    );
                }
                if let Some(session) = self.sessions.get_mut(&sid) {
                    session.last_heartbeat_tick = self.server_tick;
                    session.last_client_seq = session.last_client_seq.max(env.client_seq);
                }
                EdgeIngressOutcome {
                    session_id: Some(sid),
                    client_reply: Some(EdgeEnvelope::Ack {
                        ack: EdgeAck {
                            event_id: env.event_id,
                            client_seq: env.client_seq,
                            server_tick: self.server_tick,
                        },
                    }),
                    arbiter_proposal: None,
                    meta_forward: None,
                }
            }
            ClientControlPayload::Ping {
                client_time_us,
                seq,
            } => {
                let Some(sid) = self.active_session_id(session_id) else {
                    return EdgeIngressOutcome::reject(
                        env.event_id,
                        env.client_seq,
                        RejectReason::Unauthenticated,
                        "session unauthenticated",
                    );
                };
                if let Some(session) = self.sessions.get_mut(&sid) {
                    session.last_heartbeat_tick = self.server_tick;
                    session.last_client_seq = session.last_client_seq.max(env.client_seq);
                }
                EdgeIngressOutcome {
                    session_id: Some(sid),
                    client_reply: Some(EdgeEnvelope::Pong {
                        client_time_us,
                        server_time_us: self.last_server_time_us,
                        server_tick: self.server_tick,
                        seq,
                    }),
                    arbiter_proposal: None,
                    meta_forward: None,
                }
            }
            ClientControlPayload::Telemetry { .. } => {
                let Some(sid) = self.active_session_id(session_id) else {
                    return EdgeIngressOutcome::reject(
                        env.event_id,
                        env.client_seq,
                        RejectReason::Unauthenticated,
                        "session unauthenticated",
                    );
                };
                if let Some(session) = self.sessions.get_mut(&sid) {
                    session.last_heartbeat_tick = self.server_tick;
                }
                EdgeIngressOutcome {
                    session_id: Some(sid),
                    client_reply: None,
                    arbiter_proposal: None,
                    meta_forward: None,
                }
            }
            ClientControlPayload::RequestLogout { client_seq } => {
                let Some(sid) = self.active_session_id(session_id) else {
                    return EdgeIngressOutcome::reject(
                        env.event_id,
                        client_seq,
                        RejectReason::Unauthenticated,
                        "session unauthenticated",
                    );
                };
                if env.intent_id != EngineIntentId::LOGOUT && env.intent_id != 0 {
                    return EdgeIngressOutcome::reject(
                        env.event_id,
                        client_seq,
                        RejectReason::UnknownIntent,
                        "unexpected intent_id for logout",
                    );
                }
                let mapping = {
                    let session = self.sessions.get_mut(&sid).expect("checked active");
                    session.state = SessionState::LoggingOut;
                    session.last_client_seq = session.last_client_seq.max(client_seq);
                    session.mapping
                };
                self.record_pending_proposal(env.event_id, sid, client_seq);
                let proposal = ActionProposal {
                    event_id: env.event_id,
                    entity_id: mapping.entity_id,
                    client_tick: env.client_tick,
                    data_epoch: mapping.data_epoch,
                    action: EngineAction::InitiateLogout { is_safe_zone: true },
                };
                EdgeIngressOutcome {
                    session_id: Some(sid),
                    client_reply: Some(EdgeEnvelope::Ack {
                        ack: EdgeAck {
                            event_id: env.event_id,
                            client_seq,
                            server_tick: self.server_tick,
                        },
                    }),
                    arbiter_proposal: Some((mapping.arbiter_id, proposal)),
                    meta_forward: None,
                }
            }
        }
    }

    fn handle_client_hello(&mut self, client_seq: u32, auth: AuthRequest) -> EdgeIngressOutcome {
        if auth.protocol_version != WIRE_PROTOCOL_VERSION {
            return EdgeIngressOutcome {
                session_id: None,
                client_reply: Some(EdgeEnvelope::AuthResponse {
                    result: AuthResult {
                        status: AuthStatus::UnsupportedProtocol,
                        session_id: None,
                        entity_id: None,
                        data_epoch: self.data_epoch,
                        server_tick: self.server_tick,
                        heartbeat_interval_ms: DEFAULT_HEARTBEAT_INTERVAL_MS,
                    },
                }),
                arbiter_proposal: None,
                meta_forward: None,
            };
        }

        if auth.account_token.is_empty() {
            return EdgeIngressOutcome {
                session_id: None,
                client_reply: Some(EdgeEnvelope::AuthResponse {
                    result: AuthResult {
                        status: AuthStatus::InvalidToken,
                        session_id: None,
                        entity_id: None,
                        data_epoch: self.data_epoch,
                        server_tick: self.server_tick,
                        heartbeat_interval_ms: DEFAULT_HEARTBEAT_INTERVAL_MS,
                    },
                }),
                arbiter_proposal: None,
                meta_forward: None,
            };
        }

        if let Some(prior_sid) = auth.resume_session_id {
            return match self.sessions.get(&prior_sid).map(|s| s.state) {
                Some(SessionState::Orphaned) => {
                    let mapping = self
                        .resume_session(prior_sid, self.edge_node_id)
                        .expect("orphaned session must resume");
                    if let Some(session) = self.sessions.get_mut(&prior_sid) {
                        session.last_client_seq = client_seq;
                    }
                    EdgeIngressOutcome {
                        session_id: Some(prior_sid),
                        client_reply: Some(EdgeEnvelope::AuthResponse {
                            result: AuthResult {
                                status: AuthStatus::Ok,
                                session_id: Some(mapping.session_id),
                                entity_id: Some(mapping.entity_id),
                                data_epoch: mapping.data_epoch,
                                server_tick: self.server_tick,
                                heartbeat_interval_ms: DEFAULT_HEARTBEAT_INTERVAL_MS,
                            },
                        }),
                        arbiter_proposal: None,
                        meta_forward: None,
                    }
                }
                Some(SessionState::Active) => EdgeIngressOutcome {
                    session_id: None,
                    client_reply: Some(EdgeEnvelope::AuthResponse {
                        result: AuthResult {
                            status: AuthStatus::SessionConflict,
                            session_id: None,
                            entity_id: None,
                            data_epoch: self.data_epoch,
                            server_tick: self.server_tick,
                            heartbeat_interval_ms: DEFAULT_HEARTBEAT_INTERVAL_MS,
                        },
                    }),
                    arbiter_proposal: None,
                    meta_forward: None,
                },
                Some(SessionState::LoggingOut) | None => EdgeIngressOutcome {
                    session_id: None,
                    client_reply: Some(EdgeEnvelope::AuthResponse {
                        result: AuthResult {
                            status: AuthStatus::InvalidToken,
                            session_id: None,
                            entity_id: None,
                            data_epoch: self.data_epoch,
                            server_tick: self.server_tick,
                            heartbeat_interval_ms: DEFAULT_HEARTBEAT_INTERVAL_MS,
                        },
                    }),
                    arbiter_proposal: None,
                    meta_forward: None,
                },
            };
        }

        // Fresh deterministic session allocation.
        self.next_session_seq = self.next_session_seq.saturating_add(1);
        let seq = self.next_session_seq;
        let sid = Uuid::from_u64_pair(u64::from(self.edge_node_id), seq);
        let account_id = Uuid::from_u64_pair(0xA000_0000_0000_0001, seq);
        let entity_id = EntityId((1_u64 << 32) | seq);
        let arbiter_id = self.topology.keys().next().copied().unwrap_or(0);
        let mapping = SessionMapping {
            session_id: sid,
            account_id,
            entity_id,
            edge_node_id: self.edge_node_id,
            arbiter_id,
            data_epoch: self.data_epoch,
        };
        self.register_session(mapping);
        if let Some(session) = self.sessions.get_mut(&sid) {
            session.last_client_seq = client_seq;
        }

        EdgeIngressOutcome {
            session_id: Some(sid),
            client_reply: Some(EdgeEnvelope::AuthResponse {
                result: AuthResult {
                    status: AuthStatus::Ok,
                    session_id: Some(sid),
                    entity_id: Some(entity_id),
                    data_epoch: self.data_epoch,
                    server_tick: self.server_tick,
                    heartbeat_interval_ms: DEFAULT_HEARTBEAT_INTERVAL_MS,
                },
            }),
            arbiter_proposal: None,
            meta_forward: None,
        }
    }

    fn handle_action_lane(
        &mut self,
        session_id: Option<Uuid>,
        env: ClientEnvelope,
    ) -> EdgeIngressOutcome {
        let Some(sid) = self.active_session_id(session_id) else {
            return EdgeIngressOutcome::reject(
                env.event_id,
                env.client_seq,
                RejectReason::Unauthenticated,
                "session unauthenticated",
            );
        };
        let mapping = self.sessions[&sid].mapping;

        if env.intent_id == EngineIntentId::MOVEMENT {
            let input: ClientMovementInput = match decode_strict(&env.payload) {
                Ok(m) => m,
                Err(_) => {
                    return EdgeIngressOutcome::reject(
                        env.event_id,
                        env.client_seq,
                        RejectReason::MalformedFrame,
                        "malformed ClientMovementInput",
                    );
                }
            };
            let (nx, ny) = normalize_movement_dir(input.move_dir_x, input.move_dir_y);
            if let Some(session) = self.sessions.get_mut(&sid) {
                session.last_client_seq = session.last_client_seq.max(input.client_seq);
            }
            let proposal = ActionProposal {
                event_id: env.event_id,
                entity_id: mapping.entity_id,
                client_tick: env.client_tick,
                data_epoch: mapping.data_epoch,
                action: EngineAction::Movement {
                    move_dir_x: nx,
                    move_dir_y: ny,
                    client_seq: input.client_seq,
                },
            };
            return EdgeIngressOutcome {
                session_id: Some(sid),
                client_reply: Some(EdgeEnvelope::Ack {
                    ack: EdgeAck {
                        event_id: env.event_id,
                        client_seq: input.client_seq,
                        server_tick: self.server_tick,
                    },
                }),
                arbiter_proposal: Some((mapping.arbiter_id, proposal)),
                meta_forward: None,
            };
        }

        if env.intent_id >= EngineIntentId::GAME_INTENT_MIN {
            if mapping.data_epoch != self.data_epoch {
                return EdgeIngressOutcome::reject(
                    env.event_id,
                    env.client_seq,
                    RejectReason::DataEpochMismatch,
                    "session data_epoch does not match active Edge data_epoch",
                );
            }
            if env.payload.len() > MAX_GAME_INTENT_PAYLOAD_BYTES {
                return EdgeIngressOutcome::reject(
                    env.event_id,
                    env.client_seq,
                    RejectReason::PayloadTooLarge,
                    "game intent payload exceeds max_len",
                );
            }
            if let Some(session) = self.sessions.get_mut(&sid) {
                session.last_client_seq = session.last_client_seq.max(env.client_seq);
            }
            self.record_pending_proposal(env.event_id, sid, env.client_seq);
            let proposal = ActionProposal {
                event_id: env.event_id,
                entity_id: mapping.entity_id,
                client_tick: env.client_tick,
                data_epoch: self.data_epoch,
                action: EngineAction::GameIntent {
                    intent_id: env.intent_id,
                    payload: env.payload,
                },
            };
            return EdgeIngressOutcome {
                session_id: Some(sid),
                client_reply: Some(EdgeEnvelope::Ack {
                    ack: EdgeAck {
                        event_id: env.event_id,
                        client_seq: env.client_seq,
                        server_tick: self.server_tick,
                    },
                }),
                arbiter_proposal: Some((mapping.arbiter_id, proposal)),
                meta_forward: None,
            };
        }

        EdgeIngressOutcome::reject(
            env.event_id,
            env.client_seq,
            RejectReason::UnknownIntent,
            "unknown action intent_id",
        )
    }

    fn handle_meta_lane(
        &mut self,
        session_id: Option<Uuid>,
        env: ClientEnvelope,
    ) -> EdgeIngressOutcome {
        let Some(sid) = self.active_session_id(session_id) else {
            return EdgeIngressOutcome::reject(
                env.event_id,
                env.client_seq,
                RejectReason::Unauthenticated,
                "session unauthenticated",
            );
        };
        if env.intent_id < EngineIntentId::GAME_INTENT_MIN {
            return EdgeIngressOutcome::reject(
                env.event_id,
                env.client_seq,
                RejectReason::UnknownIntent,
                "meta lane requires game intent_id >= 256",
            );
        }
        let mapping = self.sessions[&sid].mapping;
        if let Some(session) = self.sessions.get_mut(&sid) {
            session.last_client_seq = session.last_client_seq.max(env.client_seq);
        }
        // BOUND-01: forward opaque bytes verbatim without inspecting contents.
        EdgeIngressOutcome {
            session_id: Some(sid),
            client_reply: Some(EdgeEnvelope::Ack {
                ack: EdgeAck {
                    event_id: env.event_id,
                    client_seq: env.client_seq,
                    server_tick: self.server_tick,
                },
            }),
            arbiter_proposal: None,
            meta_forward: Some(MetaForward {
                correlation_id: env.event_id,
                session_id: sid,
                account_id: mapping.account_id,
                entity_id: mapping.entity_id,
                intent_id: env.intent_id,
                payload: env.payload,
            }),
        }
    }

    fn active_session_id(&self, session_id: Option<Uuid>) -> Option<Uuid> {
        let sid = session_id?;
        let session = self.sessions.get(&sid)?;
        if session.authenticated && session.state == SessionState::Active {
            Some(sid)
        } else {
            None
        }
    }

    fn record_pending_proposal(&mut self, event_id: Uuid, session_id: Uuid, client_seq: u32) {
        if !self.pending_proposals.contains_key(&event_id) {
            self.pending_proposal_order.push_back(event_id);
        }
        self.pending_proposals
            .insert(event_id, (session_id, client_seq));
        while self.pending_proposal_order.len() > MAX_PENDING_PROPOSALS {
            if let Some(evicted) = self.pending_proposal_order.pop_front() {
                self.pending_proposals.remove(&evicted);
            }
        }
    }

    /// Translates an Arbiter `DownstreamPayload` into a client-bound `(session_id, EdgeEnvelope)`
    /// and updates node telemetry (`DilationTelemetry` / `data_epoch`).
    pub fn translate_downstream(
        &mut self,
        payload: DownstreamPayload,
    ) -> Option<(Uuid, EdgeEnvelope)> {
        match payload {
            DownstreamPayload::ActionAck {
                event_id,
                accepted_tick,
            } => {
                let (session_id, client_seq) = self.pending_proposals.remove(&event_id)?;
                Some((
                    session_id,
                    EdgeEnvelope::Ack {
                        ack: EdgeAck {
                            event_id,
                            client_seq,
                            server_tick: accepted_tick,
                        },
                    },
                ))
            }
            DownstreamPayload::ActionFailed {
                event_id,
                reason_code,
                detail,
            } => {
                let (session_id, client_seq) = self.pending_proposals.remove(&event_id)?;
                Some((
                    session_id,
                    EdgeEnvelope::Reject {
                        reject: EdgeReject {
                            event_id,
                            client_seq,
                            reason: reject_reason_from_code(reason_code),
                            detail: truncate_detail(&detail),
                        },
                    },
                ))
            }
            DownstreamPayload::EntityDelta {
                entity_id,
                core,
                game_ext_delta,
            } => {
                let &session_id = self.entity_to_session.get(&entity_id)?;
                let epoch = self
                    .sessions
                    .get(&session_id)
                    .map_or(self.data_epoch, |s| s.mapping.data_epoch);
                let delta = EntityDeltaSnapshot {
                    entity_id,
                    position: quantize_vec2(core.position, NET_COORD_SCALE),
                    velocity: quantize_vec2(core.velocity, NET_COORD_SCALE),
                    facing_quantized: quantize_coord(core.facing, NET_COORD_SCALE).0,
                    is_active: core.is_active,
                    game_ext_delta,
                };
                Some((
                    session_id,
                    EdgeEnvelope::WorldSnapshot {
                        server_tick: self.server_tick,
                        data_epoch: epoch,
                        dilation_factor: self.last_dilation_factor,
                        entities: vec![delta],
                        despawned: Vec::new(),
                    },
                ))
            }
            DownstreamPayload::EntityDespawn { entity_id } => {
                let &session_id = self.entity_to_session.get(&entity_id)?;
                let epoch = self
                    .sessions
                    .get(&session_id)
                    .map_or(self.data_epoch, |s| s.mapping.data_epoch);
                Some((
                    session_id,
                    EdgeEnvelope::WorldSnapshot {
                        server_tick: self.server_tick,
                        data_epoch: epoch,
                        dilation_factor: self.last_dilation_factor,
                        entities: Vec::new(),
                        despawned: vec![entity_id],
                    },
                ))
            }
            DownstreamPayload::GameNotification { notification } => {
                let &session_id = self.entity_to_session.get(&notification.target_entity)?;
                Some((
                    session_id,
                    EdgeEnvelope::MetaResponse {
                        correlation_id: Uuid::nil(),
                        payload: notification.payload,
                    },
                ))
            }
            DownstreamPayload::DilationTelemetry {
                dilation_factor,
                entity_count,
            } => {
                self.last_dilation_factor = dilation_factor;
                self.last_entity_count = entity_count;
                None
            }
        }
    }

    /// Fans out a non-authoritative `P2pVisualHint` to active observer sessions in ascending `Uuid` order (`DET-02`).
    pub fn relay_visual_hint(
        &self,
        hint: P2pVisualHint,
        observers: &[Uuid],
    ) -> Vec<(Uuid, EdgeEnvelope)> {
        if hint.visual_payload.len() > MAX_VISUAL_HINT_PAYLOAD_BYTES {
            return Vec::new();
        }
        let mut active_observers = BTreeSet::new();
        for &sid in observers {
            if self.active_session_id(Some(sid)).is_some() {
                active_observers.insert(sid);
            }
        }
        active_observers
            .into_iter()
            .map(|sid| (sid, EdgeEnvelope::VisualHint { hint: hint.clone() }))
            .collect()
    }
}

/// Normalizes integer `(move_dir_x, move_dir_y)` into unit-length Q32.32 fixed-point (`ADR-0001`).
pub fn normalize_movement_dir(dx: i32, dy: i32) -> (SimFixed, SimFixed) {
    let fx = SimFixed::from_i32(dx);
    let fy = SimFixed::from_i32(dy);
    let len = SimFixed::hypot_floor(fx, fy);
    if len == SimFixed::ZERO {
        return (SimFixed::ZERO, SimFixed::ZERO);
    }
    (fx.div_trunc_sat(len), fy.div_trunc_sat(len))
}

#[inline]
fn quantize_coord(v: SimFixed, scale: i32) -> NetCoord {
    let scaled = v.mul_floor_sat(SimFixed::from_i32(scale));
    let floored = (scaled.raw() >> 32).clamp(i64::from(i32::MIN), i64::from(i32::MAX)) as i32;
    NetCoord(floored)
}

#[inline]
fn quantize_vec2(v: Vec2F, scale: i32) -> NetVec2 {
    NetVec2 {
        x: quantize_coord(v.x, scale),
        y: quantize_coord(v.y, scale),
    }
}

fn reject_reason_from_code(code: u16) -> RejectReason {
    match code {
        0 => RejectReason::MalformedFrame,
        1 => RejectReason::UnsupportedVersion,
        2 => RejectReason::UnknownIntent,
        3 => RejectReason::RateLimited,
        4 => RejectReason::DataEpochMismatch,
        5 => RejectReason::QueueFull,
        6 => RejectReason::LedgerSaturated,
        7 => RejectReason::EntityNotFound,
        8 => RejectReason::Unauthenticated,
        9 => RejectReason::PayloadTooLarge,
        _ => RejectReason::MalformedFrame,
    }
}

fn truncate_detail(s: &str) -> String {
    const MAX_DETAIL_BYTES: usize = 128;
    if s.len() <= MAX_DETAIL_BYTES {
        return s.to_owned();
    }
    let mut end = MAX_DETAIL_BYTES;
    while !s.is_char_boundary(end) {
        end -= 1;
    }
    s[..end].to_owned()
}

#[cfg(test)]
mod tests {
    use super::*;
    use mesh_wire::{encode_to_vec, EntityCore, GhostMovementClass};

    fn make_session(sid: u128, eid: u64, edge_id: u32, arbiter_id: u32, epoch: u32) -> SessionMapping {
        SessionMapping {
            session_id: Uuid::from_u128(sid),
            account_id: Uuid::from_u128(sid + 1000),
            entity_id: EntityId(eid),
            edge_node_id: edge_id,
            arbiter_id,
            data_epoch: epoch,
        }
    }

    #[test]
    fn rejects_payload_over_64_kib_cap() {
        let mut edge = EdgeNode::new(1, 1);
        let oversized = vec![0u8; MAX_CLIENT_WS_FRAME_BYTES as usize + 1];
        let out = edge.handle_raw_client_frame(None, &oversized);
        assert!(matches!(
            out.client_reply,
            Some(EdgeEnvelope::Reject {
                reject: EdgeReject {
                    reason: RejectReason::PayloadTooLarge,
                    ..
                }
            })
        ));
        assert!(out.arbiter_proposal.is_none());
    }

    #[test]
    fn rejects_malformed_and_unsupported_version_frames() {
        let mut edge = EdgeNode::new(1, 1);
        // Truncated/garbage bytes -> MalformedFrame.
        let out_bad = edge.handle_raw_client_frame(None, &[0x01, 0x00, 0xFF]);
        assert!(matches!(
            out_bad.client_reply,
            Some(EdgeEnvelope::Reject {
                reject: EdgeReject {
                    reason: RejectReason::MalformedFrame,
                    ..
                }
            })
        ));

        // Trailing bytes -> MalformedFrame.
        let env = ClientEnvelope {
            wire_version: WIRE_PROTOCOL_VERSION,
            lane: ClientLane::Control,
            client_seq: 1,
            client_tick: 10,
            intent_id: EngineIntentId::PING,
            event_id: Uuid::from_u128(1),
            payload: encode_to_vec(&ClientControlPayload::Ping {
                client_time_us: 100,
                seq: 1,
            }),
        };
        let mut with_trailing = encode_to_vec(&env);
        with_trailing.push(0xAA);
        let out_trailing = edge.handle_raw_client_frame(None, &with_trailing);
        assert!(matches!(
            out_trailing.client_reply,
            Some(EdgeEnvelope::Reject {
                reject: EdgeReject {
                    reason: RejectReason::MalformedFrame,
                    ..
                }
            })
        ));

        // Unsupported wire_version -> UnsupportedVersion.
        let mut bad_ver = env;
        bad_ver.wire_version = 99;
        let out_ver = edge.handle_raw_client_frame(None, &encode_to_vec(&bad_ver));
        assert!(matches!(
            out_ver.client_reply,
            Some(EdgeEnvelope::Reject {
                reject: EdgeReject {
                    reason: RejectReason::UnsupportedVersion,
                    ..
                }
            })
        ));
    }

    #[test]
    fn movement_and_game_intent_translation_and_downstream_ack() {
        let mut edge = EdgeNode::new(1, 5);
        edge.set_server_tick(120);
        let mapping = make_session(10, 42, 1, 7, 5);
        edge.register_session(mapping);

        // Movement input (3, 4) normalizes deterministically to (0.6, 0.8) in Q32.32.
        let move_input = ClientMovementInput {
            client_seq: 11,
            move_dir_x: 3,
            move_dir_y: 4,
        };
        let move_env = ClientEnvelope {
            wire_version: WIRE_PROTOCOL_VERSION,
            lane: ClientLane::Action,
            client_seq: 11,
            client_tick: 119,
            intent_id: EngineIntentId::MOVEMENT,
            event_id: Uuid::from_u128(501),
            payload: encode_to_vec(&move_input),
        };
        let out = edge.handle_raw_client_frame(Some(mapping.session_id), &encode_to_vec(&move_env));
        assert!(matches!(
            out.client_reply,
            Some(EdgeEnvelope::Ack {
                ack: EdgeAck {
                    client_seq: 11,
                    server_tick: 120,
                    ..
                }
            })
        ));
        let (target_arbiter, proposal) = out.arbiter_proposal.expect("expected proposal");
        assert_eq!(target_arbiter, 7);
        assert_eq!(proposal.entity_id, EntityId(42));
        assert_eq!(proposal.data_epoch, 5);
        match proposal.action {
            EngineAction::Movement {
                move_dir_x,
                move_dir_y,
                client_seq,
            } => {
                assert_eq!(client_seq, 11);
                assert_eq!(
                    move_dir_x,
                    SimFixed::from_i32(3).div_trunc_sat(SimFixed::from_i32(5))
                );
                assert_eq!(
                    move_dir_y,
                    SimFixed::from_i32(4).div_trunc_sat(SimFixed::from_i32(5))
                );
            }
            other => panic!("unexpected action: {other:?}"),
        }

        // Game intent (>= 256) passes through and tracks downstream ActionAck.
        let game_ev_id = Uuid::from_u128(502);
        let game_env = ClientEnvelope {
            wire_version: WIRE_PROTOCOL_VERSION,
            lane: ClientLane::Action,
            client_seq: 12,
            client_tick: 120,
            intent_id: 256,
            event_id: game_ev_id,
            payload: vec![0xDE, 0xAD, 0xBE, 0xEF],
        };
        let out_game =
            edge.handle_raw_client_frame(Some(mapping.session_id), &encode_to_vec(&game_env));
        assert_eq!(
            out_game.arbiter_proposal.unwrap().1.action,
            EngineAction::GameIntent {
                intent_id: 256,
                payload: vec![0xDE, 0xAD, 0xBE, 0xEF],
            }
        );

        let ack = edge
            .translate_downstream(DownstreamPayload::ActionAck {
                event_id: game_ev_id,
                accepted_tick: 121,
            })
            .expect("downstream ack should correlate");
        assert_eq!(ack.0, mapping.session_id);
        assert_eq!(
            ack.1,
            EdgeEnvelope::Ack {
                ack: EdgeAck {
                    event_id: game_ev_id,
                    client_seq: 12,
                    server_tick: 121,
                }
            }
        );

        // Stale data_epoch session is rejected on discrete GameIntent.
        let stale_mapping = make_session(11, 43, 1, 7, 4);
        edge.register_session(stale_mapping);
        let stale_env = ClientEnvelope {
            wire_version: WIRE_PROTOCOL_VERSION,
            lane: ClientLane::Action,
            client_seq: 1,
            client_tick: 120,
            intent_id: 300,
            event_id: Uuid::from_u128(503),
            payload: vec![1, 2],
        };
        let out_stale = edge.handle_raw_client_frame(
            Some(stale_mapping.session_id),
            &encode_to_vec(&stale_env),
        );
        assert!(matches!(
            out_stale.client_reply,
            Some(EdgeEnvelope::Reject {
                reject: EdgeReject {
                    reason: RejectReason::DataEpochMismatch,
                    ..
                }
            })
        ));
    }

    #[test]
    fn opaque_meta_lane_passthrough_and_p2p_visual_hint() {
        let mut edge = EdgeNode::new(2, 3);
        let m1 = make_session(1, 100, 2, 1, 3);
        let m2 = make_session(2, 200, 2, 1, 3);
        edge.register_session(m1);
        edge.register_session(m2);

        // Opaque arbitrary bytes (never parsed by Edge).
        let opaque_bytes = vec![0xFF, 0x00, 0x13, 0x37, 0x42];
        let meta_env = ClientEnvelope {
            wire_version: WIRE_PROTOCOL_VERSION,
            lane: ClientLane::Meta,
            client_seq: 7,
            client_tick: 50,
            intent_id: 0x0201,
            event_id: Uuid::from_u128(777),
            payload: opaque_bytes.clone(),
        };
        let out = edge.handle_raw_client_frame(Some(m1.session_id), &encode_to_vec(&meta_env));
        assert_eq!(
            out.meta_forward,
            Some(MetaForward {
                correlation_id: Uuid::from_u128(777),
                session_id: m1.session_id,
                account_id: m1.account_id,
                entity_id: m1.entity_id,
                intent_id: 0x0201,
                payload: opaque_bytes,
            })
        );

        // P2P visual hint fans out to active observers only, in ascending Uuid order.
        let hint = P2pVisualHint {
            source_edge_id: 2,
            entity_id: m1.entity_id,
            hint_seq: 1,
            server_tick: 50,
            intent_id: EngineIntentId::MOVEMENT,
            position: NetVec2 {
                x: NetCoord(100),
                y: NetCoord(200),
            },
            direction: NetVec2 {
                x: NetCoord(100),
                y: NetCoord(0),
            },
            visual_payload: vec![9, 8, 7],
        };
        let unknown_sid = Uuid::from_u128(9999);
        let relayed = edge.relay_visual_hint(
            hint.clone(),
            &[m2.session_id, unknown_sid, m1.session_id, m2.session_id],
        );
        assert_eq!(relayed.len(), 2);
        assert_eq!(relayed[0].0, m1.session_id);
        assert_eq!(relayed[1].0, m2.session_id);
        assert_eq!(relayed[0].1, EdgeEnvelope::VisualHint { hint });
    }

    #[test]
    fn scenario_k_orphaned_session_resume_and_downstream_snapshot() {
        let mut edge = EdgeNode::new(2, 4);
        edge.set_server_tick(300);
        let orig = make_session(88, 900, 1, 5, 4);
        edge.register_session(orig);

        // Simulate Edge 1 crash -> sessions orphaned.
        edge.mark_all_orphaned();
        assert_eq!(edge.sessions[&orig.session_id].state, SessionState::Orphaned);

        // Actions from an Orphaned session are rejected as Unauthenticated until resumed.
        let ping_env = ClientEnvelope {
            wire_version: WIRE_PROTOCOL_VERSION,
            lane: ClientLane::Control,
            client_seq: 1,
            client_tick: 300,
            intent_id: EngineIntentId::PING,
            event_id: Uuid::from_u128(888),
            payload: encode_to_vec(&ClientControlPayload::Ping {
                client_time_us: 1234,
                seq: 1,
            }),
        };
        let blocked =
            edge.handle_raw_client_frame(Some(orig.session_id), &encode_to_vec(&ping_env));
        assert!(matches!(
            blocked.client_reply,
            Some(EdgeEnvelope::Reject {
                reject: EdgeReject {
                    reason: RejectReason::Unauthenticated,
                    ..
                }
            })
        ));

        // Reconnect via ClientHello with resume_session_id onto Edge 2.
        let hello_env = ClientEnvelope {
            wire_version: WIRE_PROTOCOL_VERSION,
            lane: ClientLane::Control,
            client_seq: 2,
            client_tick: 301,
            intent_id: 0,
            event_id: Uuid::from_u128(889),
            payload: encode_to_vec(&ClientControlPayload::ClientHello {
                auth: AuthRequest {
                    account_token: "valid-token".to_string(),
                    client_build: "0.1.0".to_string(),
                    protocol_version: WIRE_PROTOCOL_VERSION,
                    resume_session_id: Some(orig.session_id),
                },
            }),
        };
        let resumed = edge.handle_raw_client_frame(None, &encode_to_vec(&hello_env));
        assert_eq!(resumed.session_id, Some(orig.session_id));
        assert_eq!(
            resumed.client_reply,
            Some(EdgeEnvelope::AuthResponse {
                result: AuthResult {
                    status: AuthStatus::Ok,
                    session_id: Some(orig.session_id),
                    entity_id: Some(orig.entity_id),
                    data_epoch: 4,
                    server_tick: 300,
                    heartbeat_interval_ms: 5000,
                }
            })
        );
        assert_eq!(edge.sessions[&orig.session_id].state, SessionState::Active);
        assert_eq!(edge.sessions[&orig.session_id].mapping.edge_node_id, 2);

        // Downstream dilation + entity delta translation.
        assert!(edge
            .translate_downstream(DownstreamPayload::DilationTelemetry {
                dilation_factor: SimFixed::parse_decimal("0.5").unwrap(),
                entity_count: 20,
            })
            .is_none());
        let core = EntityCore {
            entity_id: orig.entity_id,
            position: Vec2F::new(SimFixed::from_i32(12), SimFixed::from_i32(-3)),
            velocity: Vec2F::new(SimFixed::from_i32(1), SimFixed::ZERO),
            facing: SimFixed::ZERO,
            knockback_vel: Vec2F::ZERO,
            move_speed: SimFixed::from_i32(5),
            weight: SimFixed::ONE,
            time_scale: SimFixed::ONE,
            radius: SimFixed::ONE,
            last_movement_tick: 300,
            is_active: true,
            movement_class: GhostMovementClass::Normal,
        };
        let (sid, snap) = edge
            .translate_downstream(DownstreamPayload::EntityDelta {
                entity_id: orig.entity_id,
                core,
                game_ext_delta: vec![7, 7],
            })
            .expect("entity delta should translate");
        assert_eq!(sid, orig.session_id);
        assert!(matches!(
            snap,
            EdgeEnvelope::WorldSnapshot {
                server_tick: 300,
                data_epoch: 4,
                dilation_factor,
                entities,
                ..
            } if dilation_factor == SimFixed::parse_decimal("0.5").unwrap()
                && entities.len() == 1
                && entities[0].position == NetVec2 { x: NetCoord(1200), y: NetCoord(-300) }
        ));
    }

    #[test]
    fn control_ping_logout_and_action_failed_translation() {
        let mut edge = EdgeNode::new(1, 2);
        edge.set_server_tick(50);
        edge.set_server_time_us(999_000);
        let mut topo = BTreeMap::new();
        topo.insert(
            7,
            Rect::new(
                Vec2F::ZERO,
                Vec2F::new(SimFixed::from_i32(100), SimFixed::from_i32(100)),
            ),
        );
        edge.update_topology(topo);

        let mapping = make_session(77, 123, 1, 7, 2);
        edge.register_session(mapping);

        // Ping -> Pong.
        let ping_env = ClientEnvelope {
            wire_version: WIRE_PROTOCOL_VERSION,
            lane: ClientLane::Control,
            client_seq: 1,
            client_tick: 50,
            intent_id: EngineIntentId::PING,
            event_id: Uuid::from_u128(10),
            payload: encode_to_vec(&ClientControlPayload::Ping {
                client_time_us: 888_000,
                seq: 9,
            }),
        };
        let pong = edge.handle_raw_client_frame(Some(mapping.session_id), &encode_to_vec(&ping_env));
        assert_eq!(
            pong.client_reply,
            Some(EdgeEnvelope::Pong {
                client_time_us: 888_000,
                server_time_us: 999_000,
                server_tick: 50,
                seq: 9,
            })
        );

        // Game intent -> ActionFailed -> Reject.
        let fail_ev = Uuid::from_u128(11);
        let action_env = ClientEnvelope {
            wire_version: WIRE_PROTOCOL_VERSION,
            lane: ClientLane::Action,
            client_seq: 2,
            client_tick: 50,
            intent_id: 260,
            event_id: fail_ev,
            payload: vec![1],
        };
        edge.handle_raw_client_frame(Some(mapping.session_id), &encode_to_vec(&action_env));
        let failed = edge
            .translate_downstream(DownstreamPayload::ActionFailed {
                event_id: fail_ev,
                reason_code: 4,
                detail: "epoch mismatch".to_string(),
            })
            .expect("ActionFailed maps to Reject");
        assert_eq!(failed.0, mapping.session_id);
        assert!(matches!(
            failed.1,
            EdgeEnvelope::Reject {
                reject: EdgeReject {
                    event_id,
                    client_seq: 2,
                    reason: RejectReason::DataEpochMismatch,
                    ..
                }
            } if event_id == fail_ev
        ));

        // RequestLogout -> InitiateLogout.
        let logout_env = ClientEnvelope {
            wire_version: WIRE_PROTOCOL_VERSION,
            lane: ClientLane::Control,
            client_seq: 3,
            client_tick: 51,
            intent_id: EngineIntentId::LOGOUT,
            event_id: Uuid::from_u128(12),
            payload: encode_to_vec(&ClientControlPayload::RequestLogout { client_seq: 3 }),
        };
        let logout_out =
            edge.handle_raw_client_frame(Some(mapping.session_id), &encode_to_vec(&logout_env));
        assert_eq!(
            edge.sessions[&mapping.session_id].state,
            SessionState::LoggingOut
        );
        assert!(matches!(
            logout_out.arbiter_proposal,
            Some((
                7,
                ActionProposal {
                    action: EngineAction::InitiateLogout { is_safe_zone: true },
                    ..
                }
            ))
        ));
    }
}
