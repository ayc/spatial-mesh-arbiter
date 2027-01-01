#![forbid(unsafe_code)]

//! `swarm-tester` — Deterministic local Mini-Mesh Boids harness verifying Scenarios A–T
//! across `MeshController`, `EdgeNode`, and multiple `SpatialActor<BoidsGame>` instances
//! communicating over canonical 63-byte authenticated RUDP frames (`ADR-0004`, `ADR-0006`).

use std::collections::BTreeMap;

use mesh_arbiter::actor::SpatialActor;
use mesh_arbiter::plugin::GamePlugin;
use mesh_boids::{encode_pulse_payload, BoidsGame, BOIDS_PULSE_INTENT_ID};
use mesh_controller::{ControllerConfig, MeshController};
use mesh_core::{EntityId, Rect, SimFixed, Vec2F};
use mesh_edge::EdgeNode;
use mesh_wire::{
    build_rudp_datagram, decode_strict, encode_to_vec, unwrap_envelope, verify_rudp_datagram,
    wrap_envelope, BootConfig, ClientEnvelope, ClientLane, ClientMovementInput, ControllerCommand,
    DownstreamPayload, EngineIntentId, LiveConfig, MeshInternalEvent, RudpChannel,
    WIRE_PROTOCOL_VERSION,
};
use uuid::Uuid;

pub const RUDP_MSG_TYPE_MESH_INTERNAL: u16 = 20;

/// Local in-process Mini-Mesh running one `MeshController`, one or more `EdgeNode`s,
/// and a dynamic set of `SpatialActor<BoidsGame>` Arbiters bridged via canonical wire framing.
pub struct MiniMeshHarness {
    pub controller: MeshController,
    pub edge: EdgeNode,
    pub arbiters: BTreeMap<u32, SpatialActor<BoidsGame>>,
    pub auth_key: [u8; 32],
    pub auth_epoch: u32,
    pub rudp_seq: u64,
    pub ghost_updates_delivered: u64,
    pub rudp_frames_verified: u64,
    pub boot_config: BootConfig,
    pub live_config: LiveConfig,
}

impl MiniMeshHarness {
    pub fn new(world_bounds: Rect, boot_config: BootConfig, live_config: LiveConfig) -> Self {
        let mut controller = MeshController::new(ControllerConfig::mini_mesh());
        for id in 1..=4 {
            controller.register_warm_arbiter(
                id,
                format!("127.0.0.1:{}", 9000 + id),
                format!("127.0.0.1:{}", 9100 + id),
            );
        }
        let (first_id, assign_cmd) = controller
            .init_world(world_bounds)
            .expect("warm pool has arbiter 1");

        let mut actor = SpatialActor::new(first_id, BoidsGame, world_bounds, boot_config, live_config);
        actor.enqueue_controller(assign_cmd).unwrap();

        let mut arbiters = BTreeMap::new();
        arbiters.insert(first_id, actor);

        let mut edge = EdgeNode::new(1, 1);
        edge.update_topology(controller.topology().clone());

        Self {
            controller,
            edge,
            arbiters,
            auth_key: [0x42u8; 32],
            auth_epoch: 1,
            rudp_seq: 0,
            ghost_updates_delivered: 0,
            rudp_frames_verified: 0,
            boot_config,
            live_config,
        }
    }

    pub fn spawn_boid(&mut self, id: u64, pos: Vec2F, flock: u16) -> u32 {
        let target_arb = self
            .controller
            .route_point(pos)
            .expect("spawn position inside world bounds");
        let record = BoidsGame.build_initial_entity(EntityId(id), pos, flock);
        self.arbiters
            .get_mut(&target_arb)
            .expect("arbiter exists")
            .spawn_entity(record);
        target_arb
    }

    /// Sends a canonical binary `ClientEnvelope` movement frame through `EdgeNode` -> owning Arbiter.
    pub fn send_client_movement(
        &mut self,
        session_id: Uuid,
        client_seq: u32,
        dir_x: i32,
        dir_y: i32,
        event_id: Uuid,
    ) -> mesh_edge::EdgeIngressOutcome {
        let mv = ClientMovementInput {
            client_seq,
            move_dir_x: dir_x,
            move_dir_y: dir_y,
        };
        let env = ClientEnvelope {
            wire_version: WIRE_PROTOCOL_VERSION,
            lane: ClientLane::Action,
            client_seq,
            client_tick: self.edge.server_tick,
            intent_id: EngineIntentId::MOVEMENT,
            event_id,
            payload: encode_to_vec(&mv),
        };
        let raw = encode_to_vec(&env);
        let outcome = self.edge.handle_raw_client_frame(Some(session_id), &raw);
        if let Some((arb_id, proposal)) = outcome.arbiter_proposal.clone() {
            if let Some(arb) = self.arbiters.get_mut(&arb_id) {
                let _ = arb.enqueue_proposal(proposal);
            }
        }
        outcome
    }

    /// Sends a canonical binary `boids.pulse` (`0x0100`) frame through `EdgeNode` -> owning Arbiter.
    pub fn send_boids_pulse(
        &mut self,
        session_id: Uuid,
        client_seq: u32,
        dir: Vec2F,
        force: i32,
        event_id: Uuid,
    ) -> mesh_edge::EdgeIngressOutcome {
        let env = ClientEnvelope {
            wire_version: WIRE_PROTOCOL_VERSION,
            lane: ClientLane::Action,
            client_seq,
            client_tick: self.edge.server_tick,
            intent_id: BOIDS_PULSE_INTENT_ID,
            event_id,
            payload: encode_pulse_payload(dir.x, dir.y, force).to_vec(),
        };
        let raw = encode_to_vec(&env);
        let outcome = self.edge.handle_raw_client_frame(Some(session_id), &raw);
        if let Some((arb_id, proposal)) = outcome.arbiter_proposal.clone() {
            if let Some(arb) = self.arbiters.get_mut(&arb_id) {
                let _ = arb.enqueue_proposal(proposal);
            }
        }
        outcome
    }

    /// Encodes, authenticates (63-byte RUDP HMAC-SHA256), verifies, decodes, and delivers
    /// an intra-mesh event from `sender_id` to `target_id`.
    pub fn deliver_authenticated_mesh_event(
        &mut self,
        sender_id: u32,
        target_id: u32,
        event: &MeshInternalEvent,
    ) {
        self.rudp_seq = self.rudp_seq.saturating_add(1);
        let payload = encode_to_vec(event);
        let envelope = wrap_envelope(WIRE_PROTOCOL_VERSION, RUDP_MSG_TYPE_MESH_INTERNAL, &payload);
        let channel = match event {
            MeshInternalEvent::GhostUpdate { .. } => RudpChannel::Unreliable,
            _ => RudpChannel::ReliableUnordered,
        };
        let datagram = build_rudp_datagram(
            &self.auth_key,
            WIRE_PROTOCOL_VERSION,
            channel,
            self.auth_epoch,
            sender_id,
            self.rudp_seq,
            0,
            0,
            &envelope,
        );
        let (hdr, verified_env) = verify_rudp_datagram(
            &datagram,
            &self.auth_key,
            WIRE_PROTOCOL_VERSION,
            self.auth_epoch,
        )
        .expect("RUDP HMAC verification must pass");
        assert_eq!(hdr.sender_id, sender_id);
        let (msg_type, inner) =
            unwrap_envelope(verified_env, WIRE_PROTOCOL_VERSION).expect("envelope unwrap");
        assert_eq!(msg_type, RUDP_MSG_TYPE_MESH_INTERNAL);
        let decoded: MeshInternalEvent = decode_strict(inner).expect("strict decode");
        self.rudp_frames_verified += 1;
        if matches!(decoded, MeshInternalEvent::GhostUpdate { .. }) {
            self.ghost_updates_delivered += 1;
        }
        if let Some(target) = self.arbiters.get_mut(&target_id) {
            let _ = target.enqueue_internal(decoded);
        }
    }

    /// Advances the entire Mini-Mesh by one deterministic 60Hz tick, including heartbeats,
    /// automatic split provisioning, and authenticated RUDP relay delivery.
    pub fn step_tick(&mut self, recorded_rng: u64) -> BTreeMap<u32, Vec<DownstreamPayload>> {
        let arbiter_ids: Vec<u32> = self.arbiters.keys().copied().collect();
        let mut all_downstream = BTreeMap::new();
        let mut outbound: Vec<(u32, u32, MeshInternalEvent)> = Vec::new();

        for arb_id in &arbiter_ids {
            let out = self.arbiters.get_mut(arb_id).unwrap().tick(recorded_rng);
            for (dst, ev) in out.outgoing_mesh {
                outbound.push((*arb_id, dst, ev));
            }
            all_downstream.insert(*arb_id, out.downstream);
        }

        for (src, dst, ev) in outbound {
            self.deliver_authenticated_mesh_event(src, dst, &ev);
        }

        // Send heartbeats to MeshController and execute any triggered splits / topology updates.
        let mut ctrl_cmds: Vec<(u32, ControllerCommand)> = Vec::new();
        for arb_id in &arbiter_ids {
            if let Some(arb) = self.arbiters.get(arb_id) {
                let hb = arb.heartbeat();
                ctrl_cmds.extend(self.controller.on_heartbeat(hb));
            }
        }

        for (target_id, cmd) in ctrl_cmds {
            match &cmd {
                ControllerCommand::BeginSplit {
                    split_id,
                    child_arbiter_id,
                    parent_bounds,
                    child_bounds,
                    ..
                } => {
                    let snap = self.arbiters.get(&target_id).unwrap().snapshot_for_split(
                        *split_id,
                        *child_arbiter_id,
                        *parent_bounds,
                        *child_bounds,
                    );
                    let mut child = SpatialActor::new(
                        *child_arbiter_id,
                        BoidsGame,
                        *child_bounds,
                        self.boot_config,
                        self.live_config,
                    );
                    child.current_tick = snap.snapshot_tick;
                    child.data_epoch = snap.data_epoch;
                    for rec in snap.entities {
                        child.spawn_entity(rec);
                    }
                    self.arbiters.insert(*child_arbiter_id, child);
                    self.arbiters
                        .get_mut(&target_id)
                        .unwrap()
                        .apply_split_commit(*parent_bounds);
                }
                ControllerCommand::AssignJurisdiction { bounds, .. } => {
                    if let Some(arb) = self.arbiters.get_mut(&target_id) {
                        let _ = arb.enqueue_controller(cmd);
                    } else {
                        let mut new_arb = SpatialActor::new(
                            target_id,
                            BoidsGame,
                            *bounds,
                            self.boot_config,
                            self.live_config,
                        );
                        let _ = new_arb.enqueue_controller(cmd);
                        self.arbiters.insert(target_id, new_arb);
                    }
                }
                _ => {
                    if let Some(arb) = self.arbiters.get_mut(&target_id) {
                        let _ = arb.enqueue_controller(cmd);
                    }
                }
            }
        }

        self.edge.update_topology(self.controller.topology().clone());
        self.edge.set_server_tick(self.edge.server_tick + 1);
        all_downstream
    }

    pub fn total_entity_count(&self) -> usize {
        self.arbiters.values().map(|a| a.entities.len()).sum()
    }
}

pub fn default_mini_mesh_configs() -> (BootConfig, LiveConfig) {
    let dilation = mesh_core::DilationConfig {
        safe_entity_threshold: 10,
        critical_entity_threshold: 30,
        minimum_dilation_factor: SimFixed::parse_decimal("0.2").unwrap(),
        curve_exponent: 2,
        ..mesh_core::DilationConfig::default()
    };
    let live = LiveConfig {
        keyframe_interval_ticks: 10,
        dilation,
        ..LiveConfig::default()
    };
    (BootConfig::default(), live)
}
