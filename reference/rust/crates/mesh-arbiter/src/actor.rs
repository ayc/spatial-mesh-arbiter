#![forbid(unsafe_code)]

//! Pure deterministic 60Hz `SpatialActor<G: GamePlugin>`
//! (`spec/engine/spatial-arbiter/{tick-loop,ingress-and-buckets,kinematics-collision,ghosts,projectiles,interest-management,kinematic-dilation,idempotency-ledger}.md`).

use std::collections::{BTreeMap, BTreeSet, VecDeque};

use mesh_core::{
    compute_blend_dilation, recalculate_dilation, soft_separation_push, CollisionGeometry,
    EntityId, Rect, SimFixed, Vec2F,
};
use mesh_wire::{
    ActionOutcome, ActionProposal, ArbiterHeartbeat, BootConfig, ControllerCommand,
    DownstreamPayload, EngineAction, EntityCore, EntityHandoffMessage, EntityRecord,
    EntitySnapshot, GhostMovementClass, GhostQuality, GhostUpdate, GlobalEventEnvelope,
    GlobalEventRequest, HardEventRecord, LedgerBucketSnapshot, LedgerEntrySnapshot, LiveConfig,
    MergeHandoffMessage, MergeSnapshot, MeshInternalEvent, NeighborRegion, OpaqueRelay,
    ProjectileActor, ProjectileHandoffMessage, ProjectileSnapshot, RejectReason,
    SplitHandoffMessage, SplitSnapshot, ZoneActor,
};
use uuid::Uuid;

use crate::ghost_validator::{
    classify_ghost_movement, validate_ghost_update, GhostClass, GhostValidationOutcome,
};
use crate::ledger::{EventIdempotencyLedger, LedgerRecordOutcome};
use crate::metronome::metronome_step;
use crate::plugin::{GamePlugin, TickContext};
use crate::token_bucket::ProposalTokenBucket;

/// Default knockback retention factor `r` (`0.85` in Q32.32).
const KNOCKBACK_DECAY_RETENTION_RAW: i64 = 3_650_722_202;
/// Residual knockback epsilon (`0.01` in Q32.32).
const KNOCKBACK_EPSILON_RAW: i64 = 42_949_673;
/// Minimum weight clamp (`0.001` in Q32.32) to prevent zero-mass division.
const MIN_WEIGHT_RAW: i64 = 4_294_967;
/// Q32.32 constant for `pi` (rounded half away from zero).
const PI_RAW: i64 = 13_493_037_705;
/// Q32.32 constant for `2*pi`.
const TWO_PI_RAW: i64 = 26_986_075_409;
/// Q32.32 constant for `pi/2`.
const HALF_PI_RAW: i64 = 6_746_518_852;
/// Q32.32 constant for `180`.
const DEG_180_RAW: i64 = 180_i64 << 32;

/// Local immutable kinematic projection of a neighboring Arbiter's entity.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct GhostEntry {
    pub entity_id: EntityId,
    pub source_arbiter_id: u32,
    pub position: Vec2F,
    pub last_valid_position: Vec2F,
    pub velocity: Vec2F,
    pub movement_class: GhostMovementClass,
    pub quality: GhostQuality,
    pub last_update_tick: u64,
    pub degraded_until_tick: u64,
}

/// Deterministic outputs emitted by a single call to [`SpatialActor::tick`].
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct TickOutputs {
    pub tick: u64,
    pub dilation_factor: SimFixed,
    pub downstream: Vec<DownstreamPayload>,
    pub outgoing_mesh: Vec<(u32, MeshInternalEvent)>,
    pub outgoing_hard_events: Vec<HardEventRecord>,
    pub global_event_requests: Vec<GlobalEventRequest>,
}

/// Pure single-writer 60Hz Spatial Arbiter actor.
///
/// Contains ZERO blocking I/O, ZERO mutexes/rwlocks, ZERO wall-clock reads, and
/// ZERO unordered hash maps in authoritative iteration (`NO-IO-01`, `DET-01`, `DET-02`).
pub struct SpatialActor<G: GamePlugin> {
    pub arbiter_id: u32,
    pub plugin: G,
    pub boot_config: BootConfig,
    pub live_config: LiveConfig,
    pub current_tick: u64,
    pub data_epoch: u32,
    pub dilation_factor: SimFixed,
    pub bounds: Rect,
    pub neighbors: BTreeMap<u32, NeighborRegion>,
    pub entities: BTreeMap<EntityId, EntityRecord>,
    pub projectiles: BTreeMap<EntityId, ProjectileActor>,
    pub zones: BTreeMap<EntityId, ZoneActor>,
    pub ghosts: BTreeMap<EntityId, GhostEntry>,
    pub ledger: EventIdempotencyLedger,
    pub token_buckets: BTreeMap<EntityId, ProposalTokenBucket>,
    pub pending_handoffs: BTreeMap<Uuid, ProjectileSnapshot>,
    pub seen_handoffs: BTreeSet<Uuid>,
    pub pending_entity_handoffs: BTreeMap<Uuid, EntitySnapshot>,
    pub seen_entity_handoffs: BTreeSet<Uuid>,
    pub outgoing_pending_projectiles: BTreeMap<Uuid, ProjectileSnapshot>,
    pub pacing_offset_us: i64,
    pub auth_epoch: u32,
    pub auth_key: [u8; 32],
    pub shutting_down: bool,
    pub external_inbox: VecDeque<ActionProposal>,
    pub internal_inbox: VecDeque<MeshInternalEvent>,
    pub controller_inbox: VecDeque<ControllerCommand>,
    pub stale_proposals_buffer: VecDeque<(ActionProposal, u64)>,
    pub pending_global_events: BTreeMap<Uuid, GlobalEventEnvelope>,
    pub last_heartbeat_tick: Option<u64>,
    pub next_projectile_seq: u64,
    pub internal_inbox_drop_count: u64,
    pub controller_inbox_overflow_count: u64,
    pub reject_rate_limited_count: u64,
    pub reject_queue_full_count: u64,
    pub reject_data_epoch_mismatch_count: u64,
    pub last_tick_duration_us: u32,
    seen_external_events: BTreeSet<Uuid>,
    seen_external_order: VecDeque<(u64, Uuid)>,
    prev_entity_positions: BTreeMap<EntityId, Vec2F>,
    prev_entity_kinematics: BTreeMap<EntityId, (Vec2F, Vec2F, bool, Vec<u8>)>,
    last_observed_sets: BTreeMap<EntityId, BTreeSet<EntityId>>,
}

impl<G: GamePlugin> SpatialActor<G> {
    pub fn new(
        arbiter_id: u32,
        plugin: G,
        bounds: Rect,
        boot_config: BootConfig,
        live_config: LiveConfig,
    ) -> Self {
        let horizon = boot_config.max_event_age_ticks.max(1);
        let bucket_cap = boot_config.idempotency_bucket_capacity as usize;
        Self {
            arbiter_id,
            plugin,
            boot_config,
            live_config,
            current_tick: 0,
            data_epoch: 1,
            dilation_factor: SimFixed::ONE,
            bounds,
            neighbors: BTreeMap::new(),
            entities: BTreeMap::new(),
            projectiles: BTreeMap::new(),
            zones: BTreeMap::new(),
            ghosts: BTreeMap::new(),
            ledger: EventIdempotencyLedger::new(horizon, bucket_cap),
            token_buckets: BTreeMap::new(),
            pending_handoffs: BTreeMap::new(),
            seen_handoffs: BTreeSet::new(),
            pending_entity_handoffs: BTreeMap::new(),
            seen_entity_handoffs: BTreeSet::new(),
            outgoing_pending_projectiles: BTreeMap::new(),
            pacing_offset_us: 0,
            auth_epoch: 0,
            auth_key: [0u8; 32],
            shutting_down: false,
            external_inbox: VecDeque::new(),
            internal_inbox: VecDeque::new(),
            controller_inbox: VecDeque::new(),
            stale_proposals_buffer: VecDeque::new(),
            pending_global_events: BTreeMap::new(),
            last_heartbeat_tick: None,
            next_projectile_seq: 1,
            internal_inbox_drop_count: 0,
            controller_inbox_overflow_count: 0,
            reject_rate_limited_count: 0,
            reject_queue_full_count: 0,
            reject_data_epoch_mismatch_count: 0,
            last_tick_duration_us: 0,
            seen_external_events: BTreeSet::new(),
            seen_external_order: VecDeque::new(),
            prev_entity_positions: BTreeMap::new(),
            prev_entity_kinematics: BTreeMap::new(),
            last_observed_sets: BTreeMap::new(),
        }
    }

    /// Fail-closed ingress for external Edge/AI `ActionProposal` envelopes (`MEM-01`, `MEM-02`, `MEM-03`).
    #[allow(clippy::result_large_err)]
    pub fn enqueue_proposal(&mut self, proposal: ActionProposal) -> Result<(), DownstreamPayload> {
        let cap = self.boot_config.external_inbox_capacity as usize;
        if self.external_inbox.len() >= cap {
            self.reject_queue_full_count = self.reject_queue_full_count.saturating_add(1);
            return Err(DownstreamPayload::ActionFailed {
                event_id: proposal.event_id,
                reason_code: RejectReason::QueueFull as u16,
                detail: "external_inbox_full".to_string(),
            });
        }
        let bucket_cap = self.boot_config.proposal_bucket_capacity;
        let refill = self.boot_config.proposal_bucket_refill_per_tick;
        let bucket = self
            .token_buckets
            .entry(proposal.entity_id)
            .or_insert_with(|| ProposalTokenBucket::new(bucket_cap, refill));
        if !bucket.try_consume(1) {
            self.reject_rate_limited_count = self.reject_rate_limited_count.saturating_add(1);
            return Err(DownstreamPayload::ActionFailed {
                event_id: proposal.event_id,
                reason_code: RejectReason::RateLimited as u16,
                detail: "rate_limited".to_string(),
            });
        }
        self.external_inbox.push_back(proposal);
        Ok(())
    }

    /// Fail-closed ingress for authenticated intra-mesh `MeshInternalEvent` envelopes (`MEM-01`, `MEM-02`).
    pub fn enqueue_internal(&mut self, event: MeshInternalEvent) -> Result<(), &'static str> {
        let cap = self.boot_config.internal_inbox_capacity as usize;
        if self.internal_inbox.len() >= cap {
            self.internal_inbox_drop_count = self.internal_inbox_drop_count.saturating_add(1);
            return Err("internal_inbox_full");
        }
        self.internal_inbox.push_back(event);
        Ok(())
    }

    /// Fail-closed ingress for Mesh Controller `ControllerCommand` envelopes (`MEM-01`, `MEM-02`).
    pub fn enqueue_controller(&mut self, cmd: ControllerCommand) -> Result<(), &'static str> {
        let cap = self.boot_config.controller_inbox_capacity as usize;
        if self.controller_inbox.len() >= cap {
            self.controller_inbox_overflow_count =
                self.controller_inbox_overflow_count.saturating_add(1);
            return Err("controller_inbox_full");
        }
        self.controller_inbox.push_back(cmd);
        Ok(())
    }

    /// Inserts an authoritative entity locally and removes any stale Ghost with the same ID.
    pub fn spawn_entity(&mut self, record: EntityRecord) {
        let id = record.core.entity_id;
        self.ghosts.remove(&id);
        self.prev_entity_positions.insert(id, record.core.position);
        self.token_buckets.entry(id).or_insert_with(|| {
            ProposalTokenBucket::new(
                self.boot_config.proposal_bucket_capacity,
                self.boot_config.proposal_bucket_refill_per_tick,
            )
        });
        self.entities.insert(id, record);
    }

    /// Captures a deterministic `SplitSnapshot` for entities, projectiles, zones, and live ledger buckets.
    pub fn snapshot_for_split(
        &self,
        split_id: Uuid,
        child_id: u32,
        parent_bounds: Rect,
        child_bounds: Rect,
    ) -> SplitSnapshot {
        let entities = self
            .entities
            .values()
            .filter(|e| child_bounds.contains(e.core.position))
            .cloned()
            .collect();
        let projectiles = self
            .projectiles
            .values()
            .filter(|p| child_bounds.contains(p.position))
            .cloned()
            .collect();
        let zones = self
            .zones
            .values()
            .filter(|z| child_bounds.contains(z.position))
            .cloned()
            .collect();
        let ledger_buckets = self.snapshot_live_ledger_buckets();
        SplitSnapshot {
            split_id,
            parent_arbiter_id: self.arbiter_id,
            child_arbiter_id: child_id,
            parent_bounds,
            child_bounds,
            snapshot_tick: self.current_tick,
            data_epoch: self.data_epoch,
            entities,
            projectiles,
            zones,
            ledger_buckets,
        }
    }

    /// Commits a split on the parent Arbiter by shrinking bounds and removing transferred actors.
    pub fn apply_split_commit(&mut self, parent_bounds: Rect) {
        self.bounds = parent_bounds;
        let removed_entities: Vec<EntityId> = self
            .entities
            .iter()
            .filter(|(_, e)| !parent_bounds.contains(e.core.position))
            .map(|(id, _)| *id)
            .collect();
        for id in removed_entities {
            self.entities.remove(&id);
            self.token_buckets.remove(&id);
            self.prev_entity_positions.remove(&id);
            self.prev_entity_kinematics.remove(&id);
            self.last_observed_sets.remove(&id);
        }
        self.projectiles
            .retain(|_, p| parent_bounds.contains(p.position));
        self.zones.retain(|_, z| parent_bounds.contains(z.position));
    }

    /// Captures a deterministic `MergeSnapshot` of all authoritative state and live ledger buckets.
    pub fn snapshot_for_merge(
        &self,
        merge_id: Uuid,
        absorbing_id: u32,
        merged_bounds: Rect,
    ) -> MergeSnapshot {
        MergeSnapshot {
            merge_id,
            retiring_arbiter_id: self.arbiter_id,
            absorbing_arbiter_id: absorbing_id,
            merged_bounds,
            snapshot_tick: self.current_tick,
            data_epoch: self.data_epoch,
            entities: self.entities.values().cloned().collect(),
            projectiles: self.projectiles.values().cloned().collect(),
            zones: self.zones.values().cloned().collect(),
            ledger_buckets: self.snapshot_live_ledger_buckets(),
        }
    }

    /// Merges a retiring sibling's snapshot into this Arbiter, including ledger union
    /// preserving `saturated_fail_closed` (`Scenarios H + T`).
    pub fn apply_merge_snapshot(&mut self, snapshot: MergeSnapshot) {
        self.bounds = snapshot.merged_bounds;
        for record in snapshot.entities {
            self.spawn_entity(record);
        }
        for proj in snapshot.projectiles {
            self.projectiles.insert(proj.projectile_id, proj);
        }
        for zone in snapshot.zones {
            self.zones.insert(zone.zone_id, zone);
        }
        for bucket in snapshot.ledger_buckets {
            let entries: Vec<(Uuid, u64)> = bucket
                .entries
                .into_iter()
                .map(|e| (e.event_id, e.accepted_tick))
                .collect();
            self.ledger.merge_bucket_snapshot(
                self.current_tick,
                bucket.tick_bucket,
                &entries,
                bucket.saturated_fail_closed,
            );
        }
    }

    /// Immediately removes all Ghosts sourced from a crashed Arbiter (`ADR-0005`, Scenario I).
    pub fn purge_ghosts_from_arbiter(&mut self, dead_arbiter_id: u32) {
        self.ghosts
            .retain(|_, g| g.source_arbiter_id != dead_arbiter_id);
    }

    /// Purges uncommitted projectile handoff shadows from a crashed sender (`Scenario R`)
    /// and clears outbound pending records targeting a crashed receiver (`Scenario S`).
    pub fn purge_pending_handoffs_from(&mut self, dead_arbiter_id: u32) {
        self.pending_handoffs
            .retain(|_, snap| snap.source_arbiter_id != dead_arbiter_id);
        self.pending_entity_handoffs
            .retain(|_, snap| snap.source_arbiter_id != dead_arbiter_id);
        self.outgoing_pending_projectiles
            .retain(|_, snap| snap.target_arbiter_id != dead_arbiter_id);
    }

    /// Builds the periodic liveness and load report sent to the Mesh Controller.
    pub fn heartbeat(&self) -> ArbiterHeartbeat {
        ArbiterHeartbeat {
            arbiter_id: self.arbiter_id,
            current_tick: self.current_tick,
            entity_count: self.entities.len() as u32,
            projectile_count: self.projectiles.len() as u32,
            dilation_factor: self.dilation_factor,
            tick_duration_us: self.last_tick_duration_us,
            data_epoch: self.data_epoch,
            bounds: self.bounds,
        }
    }

    /// Executes one pure deterministic 60Hz simulation tick (`spec/engine/spatial-arbiter/tick-loop.md`).
    pub fn tick(&mut self, recorded_rng: u64) -> TickOutputs {
        let mut out = TickOutputs::default();

        // Step 0: Advance tick & rotate idempotency ledger slot + prune expired external dedupe IDs.
        self.current_tick = self.current_tick.saturating_add(1);
        let tick = self.current_tick;
        self.ledger.on_tick_start(tick);
        self.prune_seen_external_events(tick);
        out.tick = tick;

        // Refill per-entity token buckets deterministically in ascending EntityId order.
        for bucket in self.token_buckets.values_mut() {
            bucket.refill();
        }

        // Snapshot previous tick positions for GhostMovementClass delta computation.
        for (id, entity) in &self.entities {
            self.prev_entity_positions
                .entry(*id)
                .or_insert(entity.core.position);
        }

        // Step 2: Drain controller inbox in FIFO order.
        let mut controller_heartbeat_tick: Option<u64> = None;
        while let Some(cmd) = self.controller_inbox.pop_front() {
            match cmd {
                ControllerCommand::AssignJurisdiction { bounds, neighbors } => {
                    self.bounds = bounds;
                    self.neighbors = neighbors.into_iter().map(|n| (n.arbiter_id, n)).collect();
                }
                ControllerCommand::UpdateNeighbors { neighbors } => {
                    self.neighbors = neighbors.into_iter().map(|n| (n.arbiter_id, n)).collect();
                }
                ControllerCommand::UpdateLiveConfig { config } => {
                    self.live_config = config;
                }
                ControllerCommand::SyncClock { heartbeat } => {
                    controller_heartbeat_tick = Some(heartbeat.controller_tick);
                    self.last_heartbeat_tick = Some(tick);
                }
                ControllerCommand::ExecuteGlobalEvent { event } => {
                    self.pending_global_events.insert(event.event_id, event);
                }
                ControllerCommand::PrepareDataEpoch { manifest } => {
                    if manifest.new_epoch > self.data_epoch {
                        self.data_epoch = manifest.new_epoch;
                    }
                }
                ControllerCommand::RotateAuthKey { auth_epoch, key } => {
                    if auth_epoch >= self.auth_epoch {
                        self.auth_epoch = auth_epoch;
                        self.auth_key = key;
                    }
                }
                ControllerCommand::DrainAndShutdown { .. } => {
                    self.shutting_down = true;
                }
                ControllerCommand::BeginSplit { .. } | ControllerCommand::BeginMerge { .. } => {
                    // Handled via SplitHandoff / MergeHandoff or explicit snapshot helpers.
                }
            }
        }

        // Step 3: Recompute Kinematic Dilation factor purely from authoritative entity count.
        self.dilation_factor =
            recalculate_dilation(self.entities.len() as u32, &self.live_config.dilation);
        out.dilation_factor = self.dilation_factor;

        // Step 4: Drain internal mesh inbox.
        let internal_events: Vec<MeshInternalEvent> = self.internal_inbox.drain(..).collect();
        for ev in internal_events {
            self.process_internal_event(ev, recorded_rng, &mut out);
        }

        // Step 5: Drain external proposals (stale-before-fresh ascending EntityId for movement).
        let stale_items: Vec<(ActionProposal, u64)> =
            self.stale_proposals_buffer.drain(..).collect();
        let current_items: Vec<ActionProposal> = self.external_inbox.drain(..).collect();
        self.process_external_proposals(stale_items, current_items, recorded_rng, &mut out);

        // Step 6: Advance local NPCs in ascending EntityId order.
        self.step_local_npcs(recorded_rng, &mut out);

        // Step 7: Kinematics, knockback decay, and mass-weighted soft separation.
        self.step_kinematics_and_separation();

        // Step 8: Projectiles (with cross-boundary dilation blend) and zones.
        self.step_projectiles(recorded_rng, &mut out);
        self.step_zones(recorded_rng, &mut out);

        // Step 9: Fire due global events in ascending event_id order.
        self.step_global_events(recorded_rng, &mut out);

        // Step 10: Ghosts dead-reckoning/expiry, border GhostUpdates, EntityDelta & DilationTelemetry.
        self.step_ghosts_and_interest(&mut out);

        // Step 11: Handoff shadow GC & metronome slew step.
        self.gc_expired_handoffs();
        let ticks_since_hb = match self.last_heartbeat_tick {
            Some(last) => tick.saturating_sub(last),
            None => tick,
        };
        let metro = metronome_step(
            tick,
            controller_heartbeat_tick,
            self.pacing_offset_us,
            ticks_since_hb,
        );
        self.pacing_offset_us = metro.next_offset_us;

        out
    }

    fn snapshot_live_ledger_buckets(&self) -> Vec<LedgerBucketSnapshot> {
        let horizon = self.boot_config.max_event_age_ticks.max(1);
        let start = self.current_tick.saturating_sub(horizon.saturating_sub(1));
        let mut out = Vec::new();
        for bucket_tick in start..=self.current_tick {
            let (entries, saturated) = self.ledger.snapshot_bucket(bucket_tick);
            if !entries.is_empty() || saturated {
                out.push(LedgerBucketSnapshot {
                    tick_bucket: bucket_tick,
                    entries: entries
                        .into_iter()
                        .map(|(event_id, accepted_tick)| LedgerEntrySnapshot {
                            event_id,
                            accepted_tick,
                        })
                        .collect(),
                    saturated_fail_closed: saturated,
                });
            }
        }
        out
    }

    fn prune_seen_external_events(&mut self, tick: u64) {
        let horizon = self.boot_config.max_event_age_ticks;
        while let Some((recorded_tick, id)) = self.seen_external_order.front().copied() {
            if tick.saturating_sub(recorded_tick) >= horizon {
                self.seen_external_order.pop_front();
                self.seen_external_events.remove(&id);
            } else {
                break;
            }
        }
    }

    fn make_ctx(&self, time_scale: SimFixed) -> TickContext {
        TickContext {
            current_tick: self.current_tick,
            data_epoch: self.data_epoch,
            dilation_factor: self.dilation_factor,
            effective_time: self.dilation_factor.mul_floor_sat(time_scale),
            cell_bounds: self.bounds,
            live_config: self.live_config,
        }
    }

    fn allocate_projectile_id(&mut self) -> EntityId {
        loop {
            let seq = self.next_projectile_seq;
            self.next_projectile_seq = self.next_projectile_seq.saturating_add(1);
            let candidate = EntityId(((self.arbiter_id as u64) << 40) | (seq & 0x00FF_FFFF_FFFF));
            if candidate.0 != 0 && !self.projectiles.contains_key(&candidate) {
                return candidate;
            }
        }
    }

    fn apply_outcome(&mut self, outcome: ActionOutcome, out: &mut TickOutputs) {
        // 1. Apply entity mutations in strictly ascending EntityId order (`DET-02`).
        for (entity_id, record) in outcome.entity_mutations {
            if self.entities.contains_key(&entity_id) {
                self.entities.insert(entity_id, record);
            }
        }
        // 2. Spawn projectiles deterministically.
        for mut proj in outcome.spawn_projectiles {
            if proj.projectile_id.0 == 0 || self.projectiles.contains_key(&proj.projectile_id) {
                proj.projectile_id = self.allocate_projectile_id();
            }
            if proj.origin_arbiter_id == 0 {
                proj.origin_arbiter_id = self.arbiter_id;
            }
            if proj.data_epoch == 0 {
                proj.data_epoch = self.data_epoch;
            }
            self.projectiles.insert(proj.projectile_id, proj);
        }
        // 3. Spawn zones deterministically.
        for zone in outcome.spawn_zones {
            self.zones.insert(zone.zone_id, zone);
        }
        // 4. Emit outgoing relays to target Arbiters.
        for relay in outcome.outgoing_relays {
            let target = relay.target_arbiter_id;
            out.outgoing_mesh
                .push((target, MeshInternalEvent::OpaqueRelay { relay }));
        }
        // 5. Emit durable hard events.
        for ev in outcome.hard_events {
            let _ = self.plugin.handle_hard_event(&ev);
            out.outgoing_hard_events.push(ev);
        }
        // 6. Emit downstream notifications.
        for notification in outcome.downstream_notifications {
            out.downstream
                .push(DownstreamPayload::GameNotification { notification });
        }
        // 7. Emit global event requests.
        out.global_event_requests
            .extend(outcome.global_event_requests);
    }

    fn process_internal_event(
        &mut self,
        ev: MeshInternalEvent,
        recorded_rng: u64,
        out: &mut TickOutputs,
    ) {
        match ev {
            MeshInternalEvent::GhostUpdate { update } => {
                self.ingest_ghost_update(update);
            }
            MeshInternalEvent::OpaqueRelay { relay } => {
                // Single deterministic target selection (ascending EntityId).
                let target_id = self
                    .entities
                    .iter()
                    .find(|(_, e)| e.core.is_active)
                    .map(|(id, _)| *id);
                let ledger_target = target_id.map(|id| id.0).unwrap_or(0);
                if self.ledger.contains_in_horizon(relay.event_id, ledger_target) {
                    return;
                }
                let res = self.ledger.try_record(
                    self.current_tick,
                    self.current_tick,
                    relay.event_id,
                    ledger_target,
                );
                if res != LedgerRecordOutcome::Inserted {
                    return;
                }
                if let Some(tid) = target_id {
                    let (target_core, target_ext) = match self.entities.get(&tid) {
                        Some(rec) => (rec.core, rec.game_ext.clone()),
                        None => return,
                    };
                    let ctx = self.make_ctx(target_core.time_scale);
                    let outcome = self.plugin.resolve_internal_relay(
                        &ctx,
                        &target_core,
                        &target_ext,
                        &relay.payload,
                        recorded_rng,
                    );
                    self.apply_outcome(outcome, out);
                }
            }
            MeshInternalEvent::ProjectileHandoff { msg } => {
                self.process_projectile_handoff(msg, out);
            }
            MeshInternalEvent::EntityHandoff { msg } => {
                self.process_entity_handoff(msg, out);
            }
            MeshInternalEvent::SplitHandoff { msg } => {
                self.process_split_handoff(msg, out);
            }
            MeshInternalEvent::MergeHandoff { msg } => {
                self.process_merge_handoff(msg, out);
            }
            MeshInternalEvent::SpawnEntity { snapshot } => {
                if snapshot.data_epoch == self.data_epoch {
                    self.spawn_entity(EntityRecord {
                        core: snapshot.core,
                        game_ext: snapshot.game_ext,
                    });
                }
            }
        }
    }

    fn ingest_ghost_update(&mut self, update: GhostUpdate) {
        if update.source_arbiter_id == self.arbiter_id {
            return;
        }
        // Never overwrite an authoritative local entity with a Ghost projection.
        if self.entities.contains_key(&update.entity_id) {
            return;
        }
        let horizon = self.boot_config.max_event_age_ticks;
        if self.current_tick.saturating_sub(update.source_tick) >= horizon {
            return;
        }
        let Some(existing) = self.ghosts.get_mut(&update.entity_id) else {
            self.ghosts.insert(
                update.entity_id,
                GhostEntry {
                    entity_id: update.entity_id,
                    source_arbiter_id: update.source_arbiter_id,
                    position: update.position,
                    last_valid_position: update.position,
                    velocity: update.velocity,
                    movement_class: update.movement_class,
                    quality: GhostQuality::Healthy,
                    last_update_tick: update.source_tick,
                    degraded_until_tick: 0,
                },
            );
            return;
        };

        // Drop stale/out-of-order updates.
        if update.source_tick < existing.last_update_tick {
            return;
        }

        let gclass = match update.movement_class {
            GhostMovementClass::Normal => GhostClass::Normal,
            GhostMovementClass::HighSpeed => GhostClass::HighSpeed,
            GhostMovementClass::Teleport => GhostClass::Teleport,
        };
        match validate_ghost_update(
            existing.position,
            existing.velocity,
            existing.last_update_tick,
            update.position,
            update.source_tick,
            gclass,
            self.live_config.ghost_anomaly_margin,
        ) {
            GhostValidationOutcome::AcceptHealthy | GhostValidationOutcome::AcceptSnap => {
                existing.position = update.position;
                existing.last_valid_position = update.position;
                existing.velocity = update.velocity;
                existing.movement_class = update.movement_class;
                existing.quality = GhostQuality::Healthy;
                existing.last_update_tick = update.source_tick;
                existing.degraded_until_tick = 0;
            }
            GhostValidationOutcome::DegradeGhost => {
                existing.position = existing.last_valid_position;
                existing.velocity = Vec2F::ZERO;
                existing.quality = GhostQuality::Degraded;
                existing.degraded_until_tick = self
                    .current_tick
                    .saturating_add(self.live_config.ghost_degraded_ttl_ticks);
            }
        }
    }

    fn process_projectile_handoff(&mut self, msg: ProjectileHandoffMessage, out: &mut TickOutputs) {
        match msg {
            ProjectileHandoffMessage::Prepare {
                handoff_id,
                snapshot,
            } => {
                // Scenario G: ignore replay/duplicate Prepare.
                if self.seen_handoffs.contains(&handoff_id)
                    || self.pending_handoffs.contains_key(&handoff_id)
                {
                    return;
                }
                let src = snapshot.source_arbiter_id;
                // Scenario S: reject stale epoch or wrong target or duplicate ID.
                if snapshot.actor.data_epoch != self.data_epoch
                    || snapshot.target_arbiter_id != self.arbiter_id
                    || self.projectiles.contains_key(&snapshot.actor.projectile_id)
                {
                    out.outgoing_mesh.push((
                        src,
                        MeshInternalEvent::ProjectileHandoff {
                            msg: ProjectileHandoffMessage::Ack {
                                handoff_id,
                                accepted: false,
                            },
                        },
                    ));
                    return;
                }
                self.pending_handoffs.insert(handoff_id, snapshot);
                out.outgoing_mesh.push((
                    src,
                    MeshInternalEvent::ProjectileHandoff {
                        msg: ProjectileHandoffMessage::Ack {
                            handoff_id,
                            accepted: true,
                        },
                    },
                ));
            }
            ProjectileHandoffMessage::Ack {
                handoff_id,
                accepted,
            } => {
                let Some(snapshot) = self.outgoing_pending_projectiles.remove(&handoff_id) else {
                    return;
                };
                let dst = snapshot.target_arbiter_id;
                if accepted {
                    self.projectiles.remove(&snapshot.actor.projectile_id);
                    self.seen_handoffs.insert(handoff_id);
                    out.outgoing_mesh.push((
                        dst,
                        MeshInternalEvent::ProjectileHandoff {
                            msg: ProjectileHandoffMessage::Commit { handoff_id },
                        },
                    ));
                } else {
                    // Sender remains sole simulator on rejection.
                    out.outgoing_mesh.push((
                        dst,
                        MeshInternalEvent::ProjectileHandoff {
                            msg: ProjectileHandoffMessage::Abort {
                                handoff_id,
                                reason: 1,
                            },
                        },
                    ));
                }
            }
            ProjectileHandoffMessage::Commit { handoff_id } => {
                if self.seen_handoffs.contains(&handoff_id) {
                    return;
                }
                if let Some(snapshot) = self.pending_handoffs.remove(&handoff_id) {
                    if snapshot.actor.data_epoch == self.data_epoch {
                        self.seen_handoffs.insert(handoff_id);
                        self.projectiles
                            .insert(snapshot.actor.projectile_id, snapshot.actor);
                    }
                }
            }
            ProjectileHandoffMessage::Abort {
                handoff_id,
                reason: _,
            } => {
                self.pending_handoffs.remove(&handoff_id);
                self.outgoing_pending_projectiles.remove(&handoff_id);
            }
        }
    }

    fn process_entity_handoff(&mut self, msg: EntityHandoffMessage, out: &mut TickOutputs) {
        match msg {
            EntityHandoffMessage::Prepare {
                handoff_id,
                snapshot,
            } => {
                if self.seen_entity_handoffs.contains(&handoff_id)
                    || self.pending_entity_handoffs.contains_key(&handoff_id)
                {
                    return;
                }
                let src = snapshot.source_arbiter_id;
                if snapshot.data_epoch != self.data_epoch
                    || snapshot.target_arbiter_id != self.arbiter_id
                {
                    out.outgoing_mesh.push((
                        src,
                        MeshInternalEvent::EntityHandoff {
                            msg: EntityHandoffMessage::Ack {
                                handoff_id,
                                accepted: false,
                            },
                        },
                    ));
                    return;
                }
                self.pending_entity_handoffs.insert(handoff_id, snapshot);
                out.outgoing_mesh.push((
                    src,
                    MeshInternalEvent::EntityHandoff {
                        msg: EntityHandoffMessage::Ack {
                            handoff_id,
                            accepted: true,
                        },
                    },
                ));
            }
            EntityHandoffMessage::Ack { .. } => {
                // Sender-side entity handoff state machine hook (no-op unless initiated).
            }
            EntityHandoffMessage::Commit { handoff_id } => {
                if self.seen_entity_handoffs.contains(&handoff_id) {
                    return;
                }
                if let Some(snapshot) = self.pending_entity_handoffs.remove(&handoff_id) {
                    if snapshot.data_epoch == self.data_epoch {
                        self.seen_entity_handoffs.insert(handoff_id);
                        let eid = snapshot.record.core.entity_id;
                        for entry in snapshot.recent_ledger_keys {
                            let _ = self.ledger.try_record(
                                self.current_tick,
                                snapshot.handoff_tick,
                                entry.event_id,
                                eid.0,
                            );
                        }
                        self.spawn_entity(snapshot.record);
                    }
                }
            }
            EntityHandoffMessage::Abort {
                handoff_id,
                reason: _,
            } => {
                self.pending_entity_handoffs.remove(&handoff_id);
            }
        }
    }

    fn process_split_handoff(&mut self, msg: SplitHandoffMessage, out: &mut TickOutputs) {
        match msg {
            SplitHandoffMessage::Prepare { snapshot } => {
                if snapshot.child_arbiter_id != self.arbiter_id {
                    return;
                }
                self.bounds = snapshot.child_bounds;
                for record in snapshot.entities {
                    self.spawn_entity(record);
                }
                for proj in snapshot.projectiles {
                    self.projectiles.insert(proj.projectile_id, proj);
                }
                for zone in snapshot.zones {
                    self.zones.insert(zone.zone_id, zone);
                }
                for bucket in snapshot.ledger_buckets {
                    let entries: Vec<(Uuid, u64)> = bucket
                        .entries
                        .into_iter()
                        .map(|e| (e.event_id, e.accepted_tick))
                        .collect();
                    self.ledger.merge_bucket_snapshot(
                        self.current_tick,
                        bucket.tick_bucket,
                        &entries,
                        bucket.saturated_fail_closed,
                    );
                }
                out.outgoing_mesh.push((
                    snapshot.parent_arbiter_id,
                    MeshInternalEvent::SplitHandoff {
                        msg: SplitHandoffMessage::Ack {
                            split_id: snapshot.split_id,
                            last_applied_tick: self.current_tick,
                        },
                    },
                ));
            }
            SplitHandoffMessage::WalDelta { delta } => {
                for rec in delta.entity_updates {
                    self.spawn_entity(rec);
                }
                for id in delta.removed_entities {
                    self.entities.remove(&id);
                    self.token_buckets.remove(&id);
                }
                for entry in delta.ledger_entries {
                    let _ = self.ledger.try_record(
                        self.current_tick,
                        delta.tick,
                        entry.event_id,
                        entry.accepted_tick,
                    );
                }
            }
            SplitHandoffMessage::Ack { .. } | SplitHandoffMessage::Abort { .. } => {}
            SplitHandoffMessage::Commit { .. } => {
                self.apply_split_commit(self.bounds);
            }
        }
    }

    fn process_merge_handoff(&mut self, msg: MergeHandoffMessage, out: &mut TickOutputs) {
        match msg {
            MergeHandoffMessage::Prepare { snapshot } => {
                if snapshot.absorbing_arbiter_id != self.arbiter_id {
                    return;
                }
                let merge_id = snapshot.merge_id;
                let retiring = snapshot.retiring_arbiter_id;
                self.apply_merge_snapshot(snapshot);
                out.outgoing_mesh.push((
                    retiring,
                    MeshInternalEvent::MergeHandoff {
                        msg: MergeHandoffMessage::Ack {
                            merge_id,
                            last_applied_tick: self.current_tick,
                        },
                    },
                ));
            }
            MergeHandoffMessage::WalDelta { delta } => {
                for rec in delta.entity_updates {
                    self.spawn_entity(rec);
                }
                for id in delta.removed_entities {
                    self.entities.remove(&id);
                    self.token_buckets.remove(&id);
                }
                for entry in delta.ledger_entries {
                    let _ = self.ledger.try_record(
                        self.current_tick,
                        delta.tick,
                        entry.event_id,
                        entry.accepted_tick,
                    );
                }
            }
            MergeHandoffMessage::Ack { .. }
            | MergeHandoffMessage::Commit { .. }
            | MergeHandoffMessage::Abort { .. } => {}
        }
    }

    fn process_external_proposals(
        &mut self,
        stale_items: Vec<(ActionProposal, u64)>,
        current_items: Vec<ActionProposal>,
        recorded_rng: u64,
        out: &mut TickOutputs,
    ) {
        let mut stale_moves: Vec<(u64, u32, ActionProposal, u64)> = Vec::new();
        let mut current_moves: Vec<(u64, u32, ActionProposal)> = Vec::new();
        let mut discrete: Vec<(ActionProposal, u64)> = Vec::new();

        for (p, arrival_tick) in stale_items {
            if let EngineAction::Movement { client_seq, .. } = p.action {
                stale_moves.push((p.entity_id.0, client_seq, p, arrival_tick));
            } else {
                discrete.push((p, arrival_tick));
            }
        }
        for p in current_items {
            if let EngineAction::Movement { client_seq, .. } = p.action {
                current_moves.push((p.entity_id.0, client_seq, p));
            } else {
                discrete.push((p, self.current_tick));
            }
        }

        // Fixed movement-drain ordering: stale sorted by (entity_id, client_seq),
        // then current sorted by (entity_id, client_seq); current overwrites stale (`DET-02`).
        stale_moves.sort_by_key(|(eid, seq, _, _)| (*eid, *seq));
        current_moves.sort_by_key(|(eid, seq, _)| (*eid, *seq));

        let mut coalesced: BTreeMap<EntityId, (ActionProposal, u64)> = BTreeMap::new();
        for (_, _, p, arrival) in stale_moves {
            coalesced.insert(p.entity_id, (p, arrival));
        }
        for (_, _, p) in current_moves {
            coalesced.insert(p.entity_id, (p, self.current_tick));
        }

        let max_age = self.boot_config.max_event_age_ticks;
        let stale_cap = self.boot_config.stale_proposals_capacity as usize;

        for (entity_id, (proposal, arrival_tick)) in coalesced {
            if proposal.data_epoch == self.data_epoch {
                if let EngineAction::Movement {
                    move_dir_x,
                    move_dir_y,
                    ..
                } = proposal.action
                {
                    if let Some(entity) = self.entities.get_mut(&entity_id) {
                        if entity.core.is_active {
                            let dir = Vec2F::new(move_dir_x, move_dir_y);
                            let mag = dir.hypot_floor();
                            if mag == SimFixed::ZERO {
                                entity.core.velocity = Vec2F::ZERO;
                            } else {
                                let nx = move_dir_x.div_trunc_sat(mag);
                                let ny = move_dir_y.div_trunc_sat(mag);
                                entity.core.velocity = Vec2F::new(
                                    nx.mul_floor_sat(entity.core.move_speed),
                                    ny.mul_floor_sat(entity.core.move_speed),
                                );
                            }
                            entity.core.last_movement_tick = self.current_tick;
                        }
                    }
                }
            } else if proposal.data_epoch > self.data_epoch
                && self.current_tick.saturating_sub(arrival_tick) < max_age
                && self.stale_proposals_buffer.len() < stale_cap
            {
                self.stale_proposals_buffer
                    .push_back((proposal, arrival_tick));
            }
            // Stale movement (data_epoch < current) is dropped without ActionFailed (`NET-01`).
        }

        // Process discrete actions in ascending (entity_id, client_tick, event_id) order.
        discrete.sort_by_key(|(p, _)| (p.entity_id.0, p.client_tick, p.event_id));
        for (proposal, arrival_tick) in discrete {
            if proposal.data_epoch < self.data_epoch {
                self.reject_data_epoch_mismatch_count =
                    self.reject_data_epoch_mismatch_count.saturating_add(1);
                out.downstream.push(DownstreamPayload::ActionFailed {
                    event_id: proposal.event_id,
                    reason_code: RejectReason::DataEpochMismatch as u16,
                    detail: "data_epoch_mismatch".to_string(),
                });
                continue;
            }
            if proposal.data_epoch > self.data_epoch {
                if self.current_tick.saturating_sub(arrival_tick) >= max_age {
                    self.reject_data_epoch_mismatch_count =
                        self.reject_data_epoch_mismatch_count.saturating_add(1);
                    out.downstream.push(DownstreamPayload::ActionFailed {
                        event_id: proposal.event_id,
                        reason_code: RejectReason::DataEpochMismatch as u16,
                        detail: "data_epoch_sync_timeout".to_string(),
                    });
                } else if self.stale_proposals_buffer.len() >= stale_cap {
                    self.reject_queue_full_count = self.reject_queue_full_count.saturating_add(1);
                    out.downstream.push(DownstreamPayload::ActionFailed {
                        event_id: proposal.event_id,
                        reason_code: RejectReason::QueueFull as u16,
                        detail: "stale_buffer_full".to_string(),
                    });
                } else {
                    self.stale_proposals_buffer
                        .push_back((proposal, arrival_tick));
                }
                continue;
            }

            // Duplicate suppression by event_id.
            if !self.seen_external_events.insert(proposal.event_id) {
                continue;
            }
            self.seen_external_order
                .push_back((self.current_tick, proposal.event_id));

            match proposal.action {
                EngineAction::Movement { .. } => {}
                EngineAction::InitiateLogout { .. } => {
                    if self.entities.remove(&proposal.entity_id).is_some() {
                        self.token_buckets.remove(&proposal.entity_id);
                        self.prev_entity_positions.remove(&proposal.entity_id);
                        self.prev_entity_kinematics.remove(&proposal.entity_id);
                        self.last_observed_sets.remove(&proposal.entity_id);
                        out.downstream.push(DownstreamPayload::EntityDespawn {
                            entity_id: proposal.entity_id,
                        });
                        out.downstream.push(DownstreamPayload::ActionAck {
                            event_id: proposal.event_id,
                            accepted_tick: self.current_tick,
                        });
                    } else {
                        out.downstream.push(DownstreamPayload::ActionFailed {
                            event_id: proposal.event_id,
                            reason_code: RejectReason::EntityNotFound as u16,
                            detail: "entity_not_found".to_string(),
                        });
                    }
                }
                EngineAction::GameIntent { intent_id, payload } => {
                    if let Err(reason) =
                        self.plugin
                            .validate_game_intent(intent_id, &payload, proposal.entity_id)
                    {
                        out.downstream.push(DownstreamPayload::ActionFailed {
                            event_id: proposal.event_id,
                            reason_code: reason as u16,
                            detail: "invalid_game_intent".to_string(),
                        });
                        continue;
                    }
                    let (actor_core, actor_ext) = match self.entities.get(&proposal.entity_id) {
                        Some(rec) if rec.core.is_active => (rec.core, rec.game_ext.clone()),
                        _ => {
                            out.downstream.push(DownstreamPayload::ActionFailed {
                                event_id: proposal.event_id,
                                reason_code: RejectReason::EntityNotFound as u16,
                                detail: "entity_not_found".to_string(),
                            });
                            continue;
                        }
                    };
                    let ctx = self.make_ctx(actor_core.time_scale);
                    let outcome = self.plugin.resolve_game_action(
                        &ctx,
                        &actor_core,
                        &actor_ext,
                        intent_id,
                        &payload,
                        recorded_rng,
                    );
                    self.apply_outcome(outcome, out);
                    out.downstream.push(DownstreamPayload::ActionAck {
                        event_id: proposal.event_id,
                        accepted_tick: self.current_tick,
                    });
                }
            }
        }
    }

    fn step_local_npcs(&mut self, recorded_rng: u64, out: &mut TickOutputs) {
        type NpcUpdate = (EntityId, Vec2F, SimFixed, Vec<u8>, Option<(u16, Vec<u8>)>);
        // Snapshot ordered neighbor list once (ascending EntityId, `DET-02`).
        let snapshot: Vec<(EntityCore, Vec<u8>)> = self
            .entities
            .values()
            .filter(|e| e.core.is_active)
            .map(|e| (e.core, e.game_ext.clone()))
            .collect();
        let mut updates: Vec<NpcUpdate> = Vec::new();
        for (core, ext) in &snapshot {
            let ctx = self.make_ctx(core.time_scale);
            let (decision, new_ext) =
                self.plugin
                    .tick_local_npc(&ctx, core, ext, &snapshot, recorded_rng);
            let action = match (decision.action_intent_id, decision.action_payload) {
                (Some(id), Some(payload)) => Some((id, payload)),
                _ => None,
            };
            updates.push((
                core.entity_id,
                decision.desired_velocity,
                decision.facing,
                new_ext,
                action,
            ));
        }

        for (id, vel, facing, new_ext, action) in updates {
            if let Some(rec) = self.entities.get_mut(&id) {
                rec.core.velocity = vel;
                rec.core.facing = facing;
                rec.game_ext = new_ext;
            }
            if let Some((intent_id, payload)) = action {
                if self
                    .plugin
                    .validate_game_intent(intent_id, &payload, id)
                    .is_ok()
                {
                    if let Some(rec) = self.entities.get(&id) {
                        let ctx = self.make_ctx(rec.core.time_scale);
                        let outcome = self.plugin.resolve_game_action(
                            &ctx,
                            &rec.core,
                            &rec.game_ext,
                            intent_id,
                            &payload,
                            recorded_rng,
                        );
                        self.apply_outcome(outcome, out);
                    }
                }
            }
        }
    }

    fn step_kinematics_and_separation(&mut self) {
        let retention = SimFixed::from_raw(KNOCKBACK_DECAY_RETENTION_RAW);
        let kb_eps = SimFixed::from_raw(KNOCKBACK_EPSILON_RAW);
        let one_minus_r = SimFixed::ONE.sub_sat(retention);

        // 1. Velocity integration + knockback decay & displacement (`DET-02` ascending EntityId).
        for entity in self.entities.values_mut() {
            if !entity.core.is_active {
                continue;
            }
            let eff = self.dilation_factor.mul_floor_sat(entity.core.time_scale);
            let step = entity.core.velocity.scale_floor_sat(eff);
            entity.core.position = entity.core.position.add_sat(step);

            if entity.core.knockback_vel != Vec2F::ZERO {
                let loss = one_minus_r.mul_floor_sat(eff);
                let decay_keep = SimFixed::ONE
                    .sub_sat(loss)
                    .clamp(SimFixed::ZERO, SimFixed::ONE);
                entity.core.knockback_vel = entity.core.knockback_vel.scale_floor_sat(decay_keep);
                let kb_step = entity.core.knockback_vel.scale_floor_sat(eff);
                entity.core.position = entity.core.position.add_sat(kb_step);
                if entity.core.knockback_vel.hypot_floor() < kb_eps {
                    entity.core.knockback_vel = Vec2F::ZERO;
                }
            }
        }

        // 2. Two-phase mass-weighted soft separation push-out.
        let sep_radius = self.live_config.separation_radius;
        let max_push = self
            .live_config
            .max_push_per_tick
            .mul_floor_sat(self.dilation_factor);
        let min_weight = SimFixed::from_raw(MIN_WEIGHT_RAW);
        let active: Vec<(EntityId, Vec2F, SimFixed)> = self
            .entities
            .iter()
            .filter(|(_, e)| e.core.is_active)
            .map(|(id, e)| (*id, e.core.position, e.core.weight.max(min_weight)))
            .collect();
        let mut pushes: BTreeMap<EntityId, Vec2F> = BTreeMap::new();
        for i in 0..active.len() {
            let (id_a, pos_a, w_a) = active[i];
            for &(id_b, pos_b, w_b) in active.iter().skip(i + 1) {
                let (pa, pb) =
                    soft_separation_push(pos_a, w_a, pos_b, w_b, sep_radius, max_push);
                if pa != Vec2F::ZERO {
                    let entry = pushes.entry(id_a).or_insert(Vec2F::ZERO);
                    *entry = entry.add_sat(pa);
                }
                if pb != Vec2F::ZERO {
                    let entry = pushes.entry(id_b).or_insert(Vec2F::ZERO);
                    *entry = entry.add_sat(pb);
                }
            }
        }
        for (id, push) in pushes {
            if let Some(entity) = self.entities.get_mut(&id) {
                let mag = push.hypot_floor();
                let clamped = if mag > max_push && mag > SimFixed::ZERO {
                    let scale = max_push.div_trunc_sat(mag);
                    push.scale_floor_sat(scale)
                } else {
                    push
                };
                entity.core.position = entity.core.position.add_sat(clamped);
            }
        }
    }

    fn compute_projectile_dilation(&self, pos: Vec2F) -> SimFixed {
        let blend_width = self.live_config.dilation.cross_boundary_blend_width_meters;
        if blend_width <= SimFixed::ZERO {
            return self.dilation_factor;
        }
        let half = blend_width.div_trunc_sat(SimFixed::from_i32(2));
        let mut best: Option<(u64, u32, SimFixed)> = None;

        for (nid, region) in &self.neighbors {
            let b = &region.bounds;
            let y_overlap = self.bounds.min.y < b.max.y && self.bounds.max.y > b.min.y;
            let x_overlap = self.bounds.min.x < b.max.x && self.bounds.max.x > b.min.x;

            let signed_dist = if y_overlap && b.min.x == self.bounds.max.x {
                Some(pos.x.sub_sat(self.bounds.max.x))
            } else if y_overlap && b.max.x == self.bounds.min.x {
                Some(self.bounds.min.x.sub_sat(pos.x))
            } else if x_overlap && b.min.y == self.bounds.max.y {
                Some(pos.y.sub_sat(self.bounds.max.y))
            } else if x_overlap && b.max.y == self.bounds.min.y {
                Some(self.bounds.min.y.sub_sat(pos.y))
            } else {
                None
            };

            if let Some(sd) = signed_dist {
                if sd.raw().unsigned_abs() < half.raw().unsigned_abs() {
                    let abs_d = sd.raw().unsigned_abs();
                    let (_, eff) = compute_blend_dilation(
                        sd,
                        self.dilation_factor,
                        region.dilation_factor,
                        blend_width,
                    );
                    let replace = match best {
                        None => true,
                        Some((best_d, best_nid, _)) => (abs_d, *nid) < (best_d, best_nid),
                    };
                    if replace {
                        best = Some((abs_d, *nid, eff));
                    }
                }
            }
        }
        best.map(|(_, _, eff)| eff).unwrap_or(self.dilation_factor)
    }

    fn find_neighbor_for_point(&self, pos: Vec2F) -> Option<u32> {
        self.neighbors
            .iter()
            .find(|(_, region)| region.bounds.contains(pos))
            .map(|(id, _)| *id)
    }

    fn step_projectiles(&mut self, recorded_rng: u64, out: &mut TickOutputs) {
        let proj_ids: Vec<EntityId> = self.projectiles.keys().copied().collect();
        let mut to_remove: Vec<EntityId> = Vec::new();
        let mut pending_handoff_starts: Vec<(u32, Uuid, ProjectileSnapshot)> = Vec::new();
        let tol = self.live_config.ghost_anomaly_margin;

        for pid in proj_ids {
            let mut proj = match self.projectiles.get(&pid).cloned() {
                Some(p) => p,
                None => continue,
            };

            // Cross-boundary KiDi blend dilation.
            let step_dilation = self.compute_projectile_dilation(proj.position);
            let step = proj.velocity.scale_floor_sat(step_dilation);
            proj.position = proj.position.add_sat(step);

            // Check border crossing for 3-phase ProjectileHandoff Prepare.
            let already_pending = self
                .outgoing_pending_projectiles
                .values()
                .any(|s| s.actor.projectile_id == pid);
            if !self.bounds.contains(proj.position) && !already_pending {
                if let Some(dest_id) = self.find_neighbor_for_point(proj.position) {
                    let handoff_id = deterministic_uuid(
                        self.arbiter_id,
                        pid.0,
                        self.current_tick,
                        0x5052_4F4A,
                    );
                    let snapshot = ProjectileSnapshot {
                        actor: proj.clone(),
                        source_arbiter_id: self.arbiter_id,
                        target_arbiter_id: dest_id,
                        handoff_tick: self.current_tick,
                    };
                    pending_handoff_starts.push((dest_id, handoff_id, snapshot));
                }
            }

            // Timer decrements.
            let was_fused = proj.fuse_remaining_ticks > 0;
            proj.fuse_remaining_ticks = proj.fuse_remaining_ticks.saturating_sub(1);
            proj.ttl_ticks = proj.ttl_ticks.saturating_sub(1);
            let armed = !was_fused || proj.fuse_remaining_ticks == 0;
            let mut detonated = proj.ttl_ticks == 0;

            if armed && !detonated {
                // 1. Authoritative local targets in strictly ascending EntityId order (`DET-02`).
                let local_ids: Vec<EntityId> = self.entities.keys().copied().collect();
                for eid in local_ids {
                    if eid == proj.owner_id {
                        continue;
                    }
                    let (vcore, vext) = match self.entities.get(&eid) {
                        Some(rec) if rec.core.is_active => (rec.core, rec.game_ext.clone()),
                        _ => continue,
                    };
                    let eff_tol = tol.add_sat(vcore.radius);
                    if collision_overlaps(&proj.collision, proj.position, vcore.position, eff_tol) {
                        let ctx = self.make_ctx(vcore.time_scale);
                        let outcome = self.plugin.on_projectile_hit(
                            &ctx,
                            &proj,
                            &vcore,
                            &vext,
                            recorded_rng,
                        );
                        self.apply_outcome(outcome, out);
                        if proj.pierce_remaining == 0 {
                            detonated = true;
                            break;
                        }
                        proj.pierce_remaining = proj.pierce_remaining.saturating_sub(1);
                    }
                }

                // 2. Ghost targets (cross-boundary OpaqueRelay gated by idempotency ledger).
                if !detonated {
                    let ghost_targets: Vec<(EntityId, u32, Vec2F)> = self
                        .ghosts
                        .iter()
                        .filter(|(gid, _)| **gid != proj.owner_id)
                        .map(|(gid, g)| (*gid, g.source_arbiter_id, g.position))
                        .collect();
                    for (gid, src_arbiter, gpos) in ghost_targets {
                        if collision_overlaps(&proj.collision, proj.position, gpos, tol) {
                            let impact_id = deterministic_uuid(
                                self.arbiter_id,
                                pid.0,
                                self.current_tick,
                                gid.0,
                            );
                            if self.ledger.try_record(
                                self.current_tick,
                                self.current_tick,
                                impact_id,
                                gid.0,
                            ) == LedgerRecordOutcome::Inserted
                            {
                                out.outgoing_mesh.push((
                                    src_arbiter,
                                    MeshInternalEvent::OpaqueRelay {
                                        relay: OpaqueRelay {
                                            target_arbiter_id: src_arbiter,
                                            event_id: impact_id,
                                            payload: proj.game_payload.clone(),
                                        },
                                    },
                                ));
                                if proj.pierce_remaining == 0 {
                                    detonated = true;
                                    break;
                                }
                                proj.pierce_remaining = proj.pierce_remaining.saturating_sub(1);
                            }
                        }
                    }
                }
            }

            if detonated {
                to_remove.push(pid);
            } else {
                self.projectiles.insert(pid, proj);
            }
        }

        for pid in to_remove {
            self.projectiles.remove(&pid);
        }

        for (dest_id, handoff_id, snapshot) in pending_handoff_starts {
            if let std::collections::btree_map::Entry::Vacant(e) =
                self.outgoing_pending_projectiles.entry(handoff_id)
            {
                e.insert(snapshot.clone());
                out.outgoing_mesh.push((
                    dest_id,
                    MeshInternalEvent::ProjectileHandoff {
                        msg: ProjectileHandoffMessage::Prepare {
                            handoff_id,
                            snapshot,
                        },
                    },
                ));
            }
        }
    }

    fn step_zones(&mut self, recorded_rng: u64, out: &mut TickOutputs) {
        let zone_ids: Vec<EntityId> = self.zones.keys().copied().collect();
        let mut to_remove: Vec<EntityId> = Vec::new();
        for zid in zone_ids {
            let mut zone = match self.zones.get(&zid).cloned() {
                Some(z) => z,
                None => continue,
            };
            if let Some(attached) = zone.attached_entity {
                match self.entities.get(&attached) {
                    Some(rec) if rec.core.is_active => zone.position = rec.core.position,
                    _ => zone.remaining_duration_ticks = 0,
                }
            }
            if zone.remaining_duration_ticks == 0 {
                to_remove.push(zid);
                continue;
            }
            zone.remaining_duration_ticks = zone.remaining_duration_ticks.saturating_sub(1);
            if zone.ticks_until_next_pulse > 0 {
                zone.ticks_until_next_pulse = zone.ticks_until_next_pulse.saturating_sub(1);
            } else {
                let victims: Vec<(EntityCore, Vec<u8>)> = self
                    .entities
                    .values()
                    .filter(|e| {
                        e.core.is_active
                            && collision_overlaps(
                                &zone.collision,
                                zone.position,
                                e.core.position,
                                e.core.radius,
                            )
                    })
                    .map(|e| (e.core, e.game_ext.clone()))
                    .collect();
                let synth_proj = ProjectileActor {
                    projectile_id: zone.zone_id,
                    owner_id: zone.owner_id,
                    position: zone.position,
                    velocity: Vec2F::ZERO,
                    collision: zone.collision,
                    homing_target: None,
                    pierce_remaining: 0,
                    fuse_remaining_ticks: 0,
                    ttl_ticks: zone.remaining_duration_ticks,
                    origin_arbiter_id: self.arbiter_id,
                    data_epoch: zone.data_epoch,
                    game_payload: zone.game_payload.clone(),
                };
                for (vcore, vext) in victims {
                    let ctx = self.make_ctx(vcore.time_scale);
                    let outcome = self.plugin.on_projectile_hit(
                        &ctx,
                        &synth_proj,
                        &vcore,
                        &vext,
                        recorded_rng,
                    );
                    self.apply_outcome(outcome, out);
                }
                zone.ticks_until_next_pulse = zone.pulse_interval_ticks;
            }
            if zone.remaining_duration_ticks == 0 {
                to_remove.push(zid);
            } else {
                self.zones.insert(zid, zone);
            }
        }
        for zid in to_remove {
            self.zones.remove(&zid);
        }
    }

    fn step_global_events(&mut self, recorded_rng: u64, out: &mut TickOutputs) {
        let due_ids: Vec<Uuid> = self
            .pending_global_events
            .iter()
            .filter(|(_, ev)| self.current_tick >= ev.execute_at_tick)
            .map(|(id, _)| *id)
            .collect();
        for id in due_ids {
            if let Some(ev) = self.pending_global_events.remove(&id) {
                if ev.data_epoch != self.data_epoch {
                    continue;
                }
                let affected: Vec<(EntityCore, Vec<u8>)> = self
                    .entities
                    .values()
                    .filter(|e| {
                        e.core.is_active
                            && collision_overlaps(
                                &ev.collision,
                                ev.center,
                                e.core.position,
                                e.core.radius,
                            )
                    })
                    .map(|e| (e.core, e.game_ext.clone()))
                    .collect();
                let ctx = self.make_ctx(SimFixed::ONE);
                let outcome =
                    self.plugin
                        .on_global_event(&ctx, &ev.payload, &affected, recorded_rng);
                self.apply_outcome(outcome, out);
            }
        }
    }

    fn step_ghosts_and_interest(&mut self, out: &mut TickOutputs) {
        let tick = self.current_tick;
        let is_keyframe = self.live_config.keyframe_interval_ticks > 0
            && tick.is_multiple_of(self.live_config.keyframe_interval_ticks);

        // 1. Dead-reckon & expire local Ghosts.
        let render_ttl = self.live_config.ghost_render_ttl_ticks;
        let mut expired_ghosts: Vec<EntityId> = Vec::new();
        for (gid, g) in &mut self.ghosts {
            if tick.saturating_sub(g.last_update_tick) > render_ttl {
                expired_ghosts.push(*gid);
                continue;
            }
            if g.quality == GhostQuality::Healthy {
                g.position = g.position.add_sat(g.velocity);
            } else {
                g.position = g.last_valid_position;
            }
        }
        for gid in expired_ghosts {
            self.ghosts.remove(&gid);
        }

        // 2. Emit border GhostUpdates to neighbors whose bounds intersect visible_radius.
        let vis_radius = self.live_config.visible_radius;
        for (eid, entity) in &mut self.entities {
            let prev_pos = self
                .prev_entity_positions
                .insert(*eid, entity.core.position)
                .unwrap_or(entity.core.position);
            let delta = entity.core.position.sub_sat(prev_pos);
            let mclass = match classify_ghost_movement(
                delta,
                entity.core.velocity,
                false,
                self.live_config.ghost_high_speed_threshold,
                self.live_config.ghost_teleport_distance,
            ) {
                GhostClass::Normal => GhostMovementClass::Normal,
                GhostClass::HighSpeed => GhostMovementClass::HighSpeed,
                GhostClass::Teleport => GhostMovementClass::Teleport,
            };
            let class_changed = mclass != entity.core.movement_class;
            entity.core.movement_class = mclass;
            let moved = delta != Vec2F::ZERO;
            if is_keyframe || moved || class_changed {
                let update = GhostUpdate {
                    entity_id: *eid,
                    source_arbiter_id: self.arbiter_id,
                    source_tick: tick,
                    position: entity.core.position,
                    velocity: entity.core.velocity,
                    movement_class: mclass,
                    is_keyframe,
                };
                for (nid, region) in &self.neighbors {
                    if circle_intersects_rect(entity.core.position, vis_radius, &region.bounds) {
                        out.outgoing_mesh
                            .push((*nid, MeshInternalEvent::GhostUpdate { update }));
                    }
                }
            }
        }

        // 3. Emit DownstreamPayload::EntityDelta for changed / keyframe entities in ascending EntityId order.
        let entity_snapshot: Vec<EntityRecord> = self.entities.values().cloned().collect();
        for rec in &entity_snapshot {
            let eid = rec.core.entity_id;
            let filtered = self.plugin.filter_ext_for_observer(eid, eid, &rec.game_ext);
            let cur_kin = (
                rec.core.position,
                rec.core.velocity,
                rec.core.is_active,
                filtered.clone(),
            );
            let changed = self
                .prev_entity_kinematics
                .get(&eid)
                .map(|prev| *prev != cur_kin)
                .unwrap_or(true);
            if is_keyframe || changed {
                self.prev_entity_kinematics.insert(eid, cur_kin);
                out.downstream.push(DownstreamPayload::EntityDelta {
                    entity_id: eid,
                    core: rec.core,
                    game_ext_delta: filtered,
                });
            }
        }

        // 4. Emit DilationTelemetry every tick.
        out.downstream.push(DownstreamPayload::DilationTelemetry {
            dilation_factor: self.dilation_factor,
            entity_count: self.entities.len() as u32,
        });
    }

    fn gc_expired_handoffs(&mut self) {
        let horizon = self.boot_config.max_event_age_ticks;
        let tick = self.current_tick;
        self.pending_handoffs
            .retain(|_, snap| tick.saturating_sub(snap.handoff_tick) < horizon);
        self.pending_entity_handoffs
            .retain(|_, snap| tick.saturating_sub(snap.handoff_tick) < horizon);
    }
}

/// Deterministic UUID generator using FNV-1a-style mixing (zero ambient entropy, `DET-03`).
fn deterministic_uuid(a: u32, b: u64, c: u64, d: u64) -> Uuid {
    let hi = ((a as u64).wrapping_mul(0x9E37_79B9_7F4A_7C15))
        ^ b.rotate_left(17).wrapping_mul(0xBF58_476D_1CE4_E5B9);
    let lo = c
        .wrapping_mul(0x94D0_49BB_1331_11EB)
        ^ d.rotate_left(31).wrapping_mul(0xD6E8_FEB8_6659_FD93);
    Uuid::from_u128(((hi as u128) << 64) | (lo as u128))
}

fn circle_intersects_rect(center: Vec2F, radius: SimFixed, rect: &Rect) -> bool {
    let cx = center.x.clamp(rect.min.x, rect.max.x);
    let cy = center.y.clamp(rect.min.y, rect.max.y);
    Vec2F::new(center.x.sub_sat(cx), center.y.sub_sat(cy)).hypot_floor() <= radius
}

/// Pure Q32.32 Bhaskara I rational sine approximation (`sin(x)` for `x` in radians).
fn sin_q32(angle: SimFixed) -> SimFixed {
    let two_pi = SimFixed::from_raw(TWO_PI_RAW);
    let pi = SimFixed::from_raw(PI_RAW);
    let mut x = angle.raw() % two_pi.raw();
    if x > pi.raw() {
        x -= two_pi.raw();
    } else if x < -pi.raw() {
        x += two_pi.raw();
    }
    let neg = x < 0;
    let xp = SimFixed::from_raw(x.unsigned_abs() as i64);
    let p_minus_x = pi.sub_sat(xp);
    let prod = xp.mul_floor_sat(p_minus_x);
    let num = prod.mul_floor_sat(SimFixed::from_i32(16));
    let pi_sq = pi.mul_floor_sat(pi);
    let den = pi_sq
        .mul_floor_sat(SimFixed::from_i32(5))
        .sub_sat(prod.mul_floor_sat(SimFixed::from_i32(4)));
    let mag = num.div_trunc_sat(den).clamp(SimFixed::ZERO, SimFixed::ONE);
    if neg {
        SimFixed::ZERO.sub_sat(mag)
    } else {
        mag
    }
}

/// Pure Q32.32 rational cosine approximation (`cos(x) = sin(x + pi/2)`).
fn cos_q32(angle: SimFixed) -> SimFixed {
    if angle.raw() % TWO_PI_RAW == 0 {
        return SimFixed::ONE;
    }
    sin_q32(angle.add_sat(SimFixed::from_raw(HALF_PI_RAW)))
}

/// Pure Q32.32 `CollisionGeometry` overlap test (`spec/engine/spatial-arbiter/kinematics-collision.md` §5).
pub fn collision_overlaps(
    geom: &CollisionGeometry,
    origin: Vec2F,
    target: Vec2F,
    tol: SimFixed,
) -> bool {
    let rel = target.sub_sat(origin);
    match *geom {
        CollisionGeometry::Circle { radius } => rel.hypot_floor() <= radius.add_sat(tol),
        CollisionGeometry::Cone {
            radius,
            angle_degrees,
            direction,
        } => {
            let dist = rel.hypot_floor();
            if dist > radius.add_sat(tol) {
                return false;
            }
            if dist == SimFixed::ZERO {
                return true;
            }
            let dir_mag = direction.hypot_floor();
            if dir_mag == SimFixed::ZERO {
                return true;
            }
            let rx = rel.x.div_trunc_sat(dist);
            let ry = rel.y.div_trunc_sat(dist);
            let dx = direction.x.div_trunc_sat(dir_mag);
            let dy = direction.y.div_trunc_sat(dir_mag);
            let dot = rx.mul_floor_sat(dx).add_sat(ry.mul_floor_sat(dy));
            let half_deg = angle_degrees.div_trunc_sat(SimFixed::from_i32(2));
            let half_rad = half_deg
                .mul_floor_sat(SimFixed::from_raw(PI_RAW))
                .div_trunc_sat(SimFixed::from_raw(DEG_180_RAW));
            dot >= cos_q32(half_rad)
        }
        CollisionGeometry::Box {
            width,
            length,
            rotation,
        } => {
            let c = cos_q32(rotation);
            let s = sin_q32(rotation);
            // Rotate rel by -rotation into box-local coordinates.
            let local_x = rel.x.mul_floor_sat(c).add_sat(rel.y.mul_floor_sat(s));
            let local_y = SimFixed::ZERO
                .sub_sat(rel.x.mul_floor_sat(s))
                .add_sat(rel.y.mul_floor_sat(c));
            let half_w = width.div_trunc_sat(SimFixed::from_i32(2)).add_sat(tol);
            let half_l = length.div_trunc_sat(SimFixed::from_i32(2)).add_sat(tol);
            let abs_x = SimFixed::from_raw(local_x.raw().saturating_abs());
            let abs_y = SimFixed::from_raw(local_y.raw().saturating_abs());
            abs_x <= half_w && abs_y <= half_l
        }
    }
}
