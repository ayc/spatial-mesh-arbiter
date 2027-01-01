#![forbid(unsafe_code)]

//! `mesh-controller` — Deterministic, lock-free Mesh Controller (`DET-01`, `DET-02`, `NO-IO-01`, `NO-IO-02`).
//!
//! Manages:
//! - Warm-pool Arbiter lifecycle (`Ready`, `Allocated`, `Draining`, `Dead`)
//! - Authoritative spatial partition (`BTreeMap<u32, Rect>`) with zero-overlap/zero-gap verification
//! - Deterministic longest-axis cell splits with `min_cell_size` hard floor (Scenario A & C)
//! - Deterministic sibling merges with lowest-`arbiter_id` winner election (Scenario H)
//! - 60Hz `SyncHeartbeat` metronome generation
//! - Wide-area `GlobalEventRequest` -> `ExecuteGlobalEvent` spatial escalation
//! - Monotonic `DataEpochManifest` rollout broadcasts
//! - v1 total-loss `ArbiterCrashedEvent` detection and topology repair (`ADR-0005`)

use std::collections::{BTreeMap, BTreeSet, VecDeque};

use mesh_core::{CollisionGeometry, Rect, SimFixed, Vec2F};
use mesh_wire::{
    ArbiterCrashedEvent, ArbiterHeartbeat, ControllerCommand, DataEpochManifest,
    GlobalEventEnvelope, GlobalEventRequest, NeighborRegion, SyncHeartbeat,
};
use uuid::Uuid;

/// Nominal 60Hz tick period in microseconds (`spec/invariants.md` §1).
const TICK_PERIOD_US: u64 = 16_666;

/// Bounded deduplication retention window for `GlobalEventRequest.event_id` (`MEM-01`).
const MAX_SEEN_GLOBAL_EVENTS: usize = 4096;

/// Maximum `GlobalEventRequest.payload` length per `spec/schemas/engine/entity_core.yaml`.
const MAX_GLOBAL_EVENT_PAYLOAD_BYTES: usize = 4096;

/// Deterministic Mesh Controller configuration.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ControllerConfig {
    pub max_entities_per_arbiter: u32,
    pub merge_entity_threshold: u32,
    pub min_cell_size: SimFixed,
    pub heartbeat_timeout_ticks: u64,
    pub global_event_lead_ticks: u32,
}

impl Default for ControllerConfig {
    fn default() -> Self {
        Self {
            max_entities_per_arbiter: 400,
            merge_entity_threshold: 150,
            min_cell_size: SimFixed::from_i32(40),
            heartbeat_timeout_ticks: 180,
            global_event_lead_ticks: 6,
        }
    }
}

impl ControllerConfig {
    /// Mini-Mesh preset matching Scenarios A & C (`max_entities_per_arbiter = 10`, `min_cell_size = 20.0`).
    pub const fn mini_mesh() -> Self {
        Self {
            max_entities_per_arbiter: 10,
            merge_entity_threshold: 4,
            min_cell_size: SimFixed::from_i32(20),
            heartbeat_timeout_ticks: 180,
            global_event_lead_ticks: 6,
        }
    }
}

/// Lifecycle state of an Arbiter tracked by the Mesh Controller (`warm-pool.md` §2).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum ArbiterSlotState {
    Ready,
    Allocated,
    Draining,
    Dead,
}

/// Authoritative per-Arbiter registry entry in the Mesh Controller.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ArbiterSlot {
    pub arbiter_id: u32,
    pub state: ArbiterSlotState,
    pub udp_endpoint: String,
    pub tcp_endpoint: String,
    pub entity_count: u32,
    pub projectile_count: u32,
    pub dilation_factor: SimFixed,
    pub data_epoch: u32,
    pub last_heartbeat_tick: u64,
    pub last_heartbeat_controller_tick: u64,
    pub last_heartbeat_unix_us: u64,
    pub has_heartbeat: bool,
}

/// Deterministic, lock-free Mesh Controller control-plane state machine.
#[derive(Debug, Clone)]
pub struct MeshController {
    config: ControllerConfig,
    world_bounds: Option<Rect>,
    controller_tick: u64,
    last_unix_us: u64,
    auth_epoch: u32,
    current_data_epoch: u32,
    topology_epoch: u64,
    next_event_seq: u64,
    topology: BTreeMap<u32, Rect>,
    slots: BTreeMap<u32, ArbiterSlot>,
    seen_global_event_order: VecDeque<Uuid>,
    seen_global_events: BTreeSet<Uuid>,
    split_started_total: u64,
    split_refused_min_cell_total: u64,
    merge_started_total: u64,
    warm_pool_exhausted_total: u64,
}

impl Default for MeshController {
    fn default() -> Self {
        Self::new(ControllerConfig::default())
    }
}

impl MeshController {
    /// Creates a new `MeshController` with the given deterministic configuration.
    pub fn new(config: ControllerConfig) -> Self {
        Self {
            config,
            world_bounds: None,
            controller_tick: 0,
            last_unix_us: 0,
            auth_epoch: 1,
            current_data_epoch: 1,
            topology_epoch: 0,
            next_event_seq: 0,
            topology: BTreeMap::new(),
            slots: BTreeMap::new(),
            seen_global_event_order: VecDeque::new(),
            seen_global_events: BTreeSet::new(),
            split_started_total: 0,
            split_refused_min_cell_total: 0,
            merge_started_total: 0,
            warm_pool_exhausted_total: 0,
        }
    }

    #[inline]
    pub fn config(&self) -> &ControllerConfig {
        &self.config
    }

    #[inline]
    pub fn world_bounds(&self) -> Option<Rect> {
        self.world_bounds
    }

    #[inline]
    pub fn controller_tick(&self) -> u64 {
        self.controller_tick
    }

    #[inline]
    pub fn current_data_epoch(&self) -> u32 {
        self.current_data_epoch
    }

    #[inline]
    pub fn auth_epoch(&self) -> u32 {
        self.auth_epoch
    }

    #[inline]
    pub fn topology_epoch(&self) -> u64 {
        self.topology_epoch
    }

    #[inline]
    pub fn topology(&self) -> &BTreeMap<u32, Rect> {
        &self.topology
    }

    #[inline]
    pub fn active_arbiters(&self) -> usize {
        self.topology.len()
    }

    #[inline]
    pub fn ready_pool_count(&self) -> usize {
        self.slots
            .values()
            .filter(|s| s.state == ArbiterSlotState::Ready)
            .count()
    }

    #[inline]
    pub fn slot(&self, arbiter_id: u32) -> Option<&ArbiterSlot> {
        self.slots.get(&arbiter_id)
    }

    #[inline]
    pub fn split_started_total(&self) -> u64 {
        self.split_started_total
    }

    #[inline]
    pub fn split_refused_min_cell_total(&self) -> u64 {
        self.split_refused_min_cell_total
    }

    #[inline]
    pub fn merge_started_total(&self) -> u64 {
        self.merge_started_total
    }

    #[inline]
    pub fn warm_pool_exhausted_total(&self) -> u64 {
        self.warm_pool_exhausted_total
    }

    fn next_deterministic_uuid(&mut self) -> Uuid {
        self.next_event_seq = self.next_event_seq.saturating_add(1);
        Uuid::from_u64_pair(self.controller_tick, self.next_event_seq)
    }

    /// Registers an idle standby Arbiter in the Warm Pool (`Ready`).
    /// Returns `false` if `arbiter_id` is already registered and not `Dead`.
    pub fn register_warm_arbiter(
        &mut self,
        arbiter_id: u32,
        udp_endpoint: impl Into<String>,
        tcp_endpoint: impl Into<String>,
    ) -> bool {
        if let Some(existing) = self.slots.get(&arbiter_id) {
            if existing.state != ArbiterSlotState::Dead {
                return false;
            }
        }
        let slot = ArbiterSlot {
            arbiter_id,
            state: ArbiterSlotState::Ready,
            udp_endpoint: udp_endpoint.into(),
            tcp_endpoint: tcp_endpoint.into(),
            entity_count: 0,
            projectile_count: 0,
            dilation_factor: SimFixed::ONE,
            data_epoch: self.current_data_epoch,
            last_heartbeat_tick: 0,
            last_heartbeat_controller_tick: self.controller_tick,
            last_heartbeat_unix_us: self.last_unix_us,
            has_heartbeat: false,
        };
        self.slots.insert(arbiter_id, slot);
        true
    }

    /// Allocates the lowest-ID `Ready` Arbiter from the Warm Pool (`Allocated`).
    pub fn allocate_warm_arbiter(&mut self) -> Option<u32> {
        let ready_id = self
            .slots
            .iter()
            .find(|(_, slot)| slot.state == ArbiterSlotState::Ready)
            .map(|(id, _)| *id)?;
        if let Some(slot) = self.slots.get_mut(&ready_id) {
            slot.state = ArbiterSlotState::Allocated;
            slot.entity_count = 0;
            slot.projectile_count = 0;
            slot.dilation_factor = SimFixed::ONE;
            slot.data_epoch = self.current_data_epoch;
            slot.last_heartbeat_tick = 0;
            slot.last_heartbeat_controller_tick = self.controller_tick;
            slot.last_heartbeat_unix_us = self.last_unix_us;
            slot.has_heartbeat = false;
        }
        Some(ready_id)
    }

    /// Recycles a `Draining` (or unmapped `Dead`) Arbiter back into the `Ready` Warm Pool.
    pub fn recycle_arbiter(&mut self, arbiter_id: u32) -> bool {
        if self.topology.contains_key(&arbiter_id) {
            return false;
        }
        let Some(slot) = self.slots.get_mut(&arbiter_id) else {
            return false;
        };
        match slot.state {
            ArbiterSlotState::Draining | ArbiterSlotState::Dead | ArbiterSlotState::Ready => {
                slot.state = ArbiterSlotState::Ready;
                slot.entity_count = 0;
                slot.projectile_count = 0;
                slot.dilation_factor = SimFixed::ONE;
                slot.data_epoch = self.current_data_epoch;
                slot.last_heartbeat_tick = 0;
                slot.last_heartbeat_controller_tick = self.controller_tick;
                slot.last_heartbeat_unix_us = self.last_unix_us;
                slot.has_heartbeat = false;
                true
            }
            ArbiterSlotState::Allocated => false,
        }
    }

    /// Initializes the shard world partition by assigning `world_bounds` to one warm Arbiter.
    pub fn init_world(&mut self, world_bounds: Rect) -> Option<(u32, ControllerCommand)> {
        if !self.topology.is_empty() || !rect_has_positive_area(&world_bounds) {
            return None;
        }
        let arbiter_id = self.allocate_warm_arbiter()?;
        self.world_bounds = Some(world_bounds);
        self.topology.insert(arbiter_id, world_bounds);
        self.topology_epoch = self.topology_epoch.saturating_add(1);
        Some((
            arbiter_id,
            ControllerCommand::AssignJurisdiction {
                bounds: world_bounds,
                neighbors: Vec::new(),
            },
        ))
    }

    /// Verifies the zero-overlap / zero-gap partition invariant across `world_bounds` (`DET-01`).
    pub fn verify_partition_invariant(&self, world_bounds: Rect) -> bool {
        if self.topology.is_empty() || !rect_has_positive_area(&world_bounds) {
            return false;
        }
        let Some(expected_area) = rect_area_u128(&world_bounds) else {
            return false;
        };

        let rects: Vec<&Rect> = self.topology.values().collect();
        let mut total_area: u128 = 0;

        for (i, r) in rects.iter().enumerate() {
            if !rect_has_positive_area(r) {
                return false;
            }
            if r.min.x < world_bounds.min.x
                || r.min.y < world_bounds.min.y
                || r.max.x > world_bounds.max.x
                || r.max.y > world_bounds.max.y
            {
                return false;
            }
            let Some(area) = rect_area_u128(r) else {
                return false;
            };
            total_area = match total_area.checked_add(area) {
                Some(sum) => sum,
                None => return false,
            };
            for other in rects.iter().skip(i + 1) {
                if r.intersects(other) {
                    return false;
                }
            }
        }

        total_area == expected_area
    }

    /// Routes a world coordinate to the owning `arbiter_id` using half-open `Rect::contains`.
    pub fn route_point(&self, pos: Vec2F) -> Option<u32> {
        self.topology
            .iter()
            .find(|(_, rect)| rect.contains(pos))
            .map(|(id, _)| *id)
    }

    /// Returns adjacent `NeighborRegion` entries for `arbiter_id` in strictly ascending order (`DET-02`).
    pub fn neighbors_for(&self, arbiter_id: u32) -> Vec<NeighborRegion> {
        self.neighbors_within(arbiter_id, SimFixed::ZERO)
    }

    /// Returns `NeighborRegion` entries touching or within `margin` of `arbiter_id` in ascending order.
    pub fn neighbors_within(&self, arbiter_id: u32, margin: SimFixed) -> Vec<NeighborRegion> {
        let Some(self_rect) = self.topology.get(&arbiter_id) else {
            return Vec::new();
        };
        let mut out = Vec::new();
        for (&other_id, other_rect) in &self.topology {
            if other_id == arbiter_id {
                continue;
            }
            if rects_touch_or_within(self_rect, other_rect, margin) {
                if let Some(slot) = self.slots.get(&other_id) {
                    out.push(NeighborRegion {
                        arbiter_id: other_id,
                        bounds: *other_rect,
                        udp_endpoint: slot.udp_endpoint.clone(),
                        tcp_endpoint: slot.tcp_endpoint.clone(),
                        dilation_factor: slot.dilation_factor,
                    });
                }
            }
        }
        out
    }

    /// Ingests an `ArbiterHeartbeat`, updates load/dilation tracking, and evaluates split/merge triggers.
    pub fn on_heartbeat(&mut self, hb: ArbiterHeartbeat) -> Vec<(u32, ControllerCommand)> {
        let Some(prev_dilation) = self.slots.get(&hb.arbiter_id).map(|s| s.dilation_factor) else {
            return Vec::new();
        };
        let slot_state = self.slots[&hb.arbiter_id].state;
        if matches!(slot_state, ArbiterSlotState::Ready | ArbiterSlotState::Dead) {
            return Vec::new();
        }

        if let Some(slot) = self.slots.get_mut(&hb.arbiter_id) {
            slot.entity_count = hb.entity_count;
            slot.projectile_count = hb.projectile_count;
            slot.dilation_factor = hb.dilation_factor;
            slot.data_epoch = hb.data_epoch;
            slot.last_heartbeat_tick = hb.current_tick;
            slot.last_heartbeat_controller_tick = self.controller_tick;
            slot.last_heartbeat_unix_us = self.last_unix_us;
            slot.has_heartbeat = true;
        }

        if slot_state != ArbiterSlotState::Allocated {
            return Vec::new();
        }

        let Some(&current_bounds) = self.topology.get(&hb.arbiter_id) else {
            return Vec::new();
        };

        // Evaluate split trigger.
        if hb.entity_count > self.config.max_entities_per_arbiter {
            if let Some((parent_bounds, child_bounds)) =
                split_rect_longest_axis(&current_bounds, self.config.min_cell_size)
            {
                if let Some(child_id) = self.allocate_warm_arbiter() {
                    let child_tcp = self.slots[&child_id].tcp_endpoint.clone();
                    let split_id = self.next_deterministic_uuid();

                    self.topology.insert(hb.arbiter_id, parent_bounds);
                    self.topology.insert(child_id, child_bounds);
                    self.topology_epoch = self.topology_epoch.saturating_add(1);
                    self.split_started_total = self.split_started_total.saturating_add(1);

                    let mut commands = Vec::new();
                    commands.push((
                        hb.arbiter_id,
                        ControllerCommand::BeginSplit {
                            split_id,
                            child_arbiter_id: child_id,
                            child_tcp_endpoint: child_tcp,
                            parent_bounds,
                            child_bounds,
                        },
                    ));
                    commands.push((
                        child_id,
                        ControllerCommand::AssignJurisdiction {
                            bounds: child_bounds,
                            neighbors: self.neighbors_for(child_id),
                        },
                    ));

                    let mut affected: BTreeSet<u32> = BTreeSet::new();
                    affected.insert(hb.arbiter_id);
                    for n in self.neighbors_for(hb.arbiter_id) {
                        if n.arbiter_id != child_id {
                            affected.insert(n.arbiter_id);
                        }
                    }
                    for n in self.neighbors_for(child_id) {
                        if n.arbiter_id != child_id {
                            affected.insert(n.arbiter_id);
                        }
                    }
                    for nid in affected {
                        commands.push((
                            nid,
                            ControllerCommand::UpdateNeighbors {
                                neighbors: self.neighbors_for(nid),
                            },
                        ));
                    }
                    return commands;
                } else {
                    self.warm_pool_exhausted_total =
                        self.warm_pool_exhausted_total.saturating_add(1);
                }
            } else {
                self.split_refused_min_cell_total =
                    self.split_refused_min_cell_total.saturating_add(1);
            }
        }

        // Evaluate sibling merge trigger when no split occurred.
        let merge_cmds = self.try_merge_siblings();
        if !merge_cmds.is_empty() {
            return merge_cmds;
        }

        // Propagate material dilation factor updates to adjacent neighbors.
        if hb.dilation_factor != prev_dilation {
            let neighbors = self.neighbors_for(hb.arbiter_id);
            let mut commands = Vec::with_capacity(neighbors.len());
            for n in neighbors {
                commands.push((
                    n.arbiter_id,
                    ControllerCommand::UpdateNeighbors {
                        neighbors: self.neighbors_for(n.arbiter_id),
                    },
                ));
            }
            return commands;
        }

        Vec::new()
    }

    /// Evaluates sibling pairs sharing an exact edge whose combined entities `<= merge_entity_threshold`.
    /// Lower `arbiter_id` absorbs the higher `arbiter_id` (`BeginMerge`).
    pub fn try_merge_siblings(&mut self) -> Vec<(u32, ControllerCommand)> {
        let ids: Vec<u32> = self.topology.keys().copied().collect();
        let mut candidate: Option<(u32, u32, Rect)> = None;

        'outer: for (i, &id_a) in ids.iter().enumerate() {
            let Some(slot_a) = self.slots.get(&id_a) else {
                continue;
            };
            if slot_a.state != ArbiterSlotState::Allocated || !slot_a.has_heartbeat {
                continue;
            }
            let rect_a = self.topology[&id_a];

            for &id_b in ids.iter().skip(i + 1) {
                let Some(slot_b) = self.slots.get(&id_b) else {
                    continue;
                };
                if slot_b.state != ArbiterSlotState::Allocated || !slot_b.has_heartbeat {
                    continue;
                }
                let combined = slot_a.entity_count.saturating_add(slot_b.entity_count);
                if combined > self.config.merge_entity_threshold {
                    continue;
                }
                let rect_b = self.topology[&id_b];
                if let Some(merged_bounds) = exact_sibling_union(&rect_a, &rect_b) {
                    candidate = Some((id_a, id_b, merged_bounds));
                    break 'outer;
                }
            }
        }

        let Some((absorbing_id, retiring_id, merged_bounds)) = candidate else {
            return Vec::new();
        };

        let absorbing_tcp = self.slots[&absorbing_id].tcp_endpoint.clone();
        let merged_entities = self.slots[&absorbing_id]
            .entity_count
            .saturating_add(self.slots[&retiring_id].entity_count);
        let merge_id = self.next_deterministic_uuid();

        let old_retiring_neighbors = self.neighbors_for(retiring_id);

        self.topology.remove(&retiring_id);
        self.topology.insert(absorbing_id, merged_bounds);
        self.topology_epoch = self.topology_epoch.saturating_add(1);
        self.merge_started_total = self.merge_started_total.saturating_add(1);

        if let Some(retiring_slot) = self.slots.get_mut(&retiring_id) {
            retiring_slot.state = ArbiterSlotState::Draining;
        }
        if let Some(absorbing_slot) = self.slots.get_mut(&absorbing_id) {
            absorbing_slot.entity_count = merged_entities;
        }

        let mut commands = Vec::new();
        commands.push((
            retiring_id,
            ControllerCommand::BeginMerge {
                merge_id,
                absorbing_arbiter_id: absorbing_id,
                absorbing_tcp_endpoint: absorbing_tcp,
                merged_bounds,
            },
        ));
        commands.push((
            absorbing_id,
            ControllerCommand::AssignJurisdiction {
                bounds: merged_bounds,
                neighbors: self.neighbors_for(absorbing_id),
            },
        ));

        let mut notify_neighbors: BTreeSet<u32> = BTreeSet::new();
        for n in old_retiring_neighbors {
            if n.arbiter_id != absorbing_id && self.topology.contains_key(&n.arbiter_id) {
                notify_neighbors.insert(n.arbiter_id);
            }
        }
        for n in self.neighbors_for(absorbing_id) {
            notify_neighbors.insert(n.arbiter_id);
        }
        for nid in notify_neighbors {
            commands.push((
                nid,
                ControllerCommand::UpdateNeighbors {
                    neighbors: self.neighbors_for(nid),
                },
            ));
        }

        commands
    }

    /// Advances the authoritative controller metronome tick and broadcasts `SyncClock` to active Arbiters.
    pub fn tick_metronome(&mut self, unix_us: u64) -> Vec<(u32, ControllerCommand)> {
        self.controller_tick = self.controller_tick.saturating_add(1);
        self.last_unix_us = unix_us;
        let heartbeat = SyncHeartbeat {
            controller_tick: self.controller_tick,
            issued_unix_us: unix_us,
            auth_epoch: self.auth_epoch,
        };
        self.topology
            .keys()
            .map(|&id| (id, ControllerCommand::SyncClock { heartbeat }))
            .collect()
    }

    /// Escalates a wide-area `GlobalEventRequest` to all active Arbiters overlapping `center + collision`.
    pub fn escalate_global_event(
        &mut self,
        req: GlobalEventRequest,
    ) -> Result<Vec<(u32, ControllerCommand)>, &'static str> {
        if req.payload.len() > MAX_GLOBAL_EVENT_PAYLOAD_BYTES {
            return Err("global event payload exceeds schema max_len");
        }
        if self.seen_global_events.contains(&req.event_id) {
            return Ok(Vec::new());
        }

        let targets: Vec<u32> = self
            .topology
            .iter()
            .filter(|(_, rect)| geometry_intersects_rect(req.center, &req.collision, rect))
            .map(|(&id, _)| id)
            .collect();

        if targets.is_empty() {
            return Err("no active arbiter intersects global event");
        }

        self.record_seen_global_event(req.event_id);
        let execute_at_tick = self
            .controller_tick
            .saturating_add(u64::from(req.lead_time_ticks.max(1)));

        let envelope = GlobalEventEnvelope {
            event_id: req.event_id,
            execute_at_tick,
            center: req.center,
            collision: req.collision,
            data_epoch: req.data_epoch,
            payload: req.payload,
        };

        Ok(targets
            .into_iter()
            .map(|id| {
                (
                    id,
                    ControllerCommand::ExecuteGlobalEvent {
                        event: envelope.clone(),
                    },
                )
            })
            .collect())
    }

    fn record_seen_global_event(&mut self, event_id: Uuid) {
        if self.seen_global_events.insert(event_id) {
            self.seen_global_event_order.push_back(event_id);
            while self.seen_global_event_order.len() > MAX_SEEN_GLOBAL_EVENTS {
                if let Some(evicted) = self.seen_global_event_order.pop_front() {
                    self.seen_global_events.remove(&evicted);
                }
            }
        }
    }

    /// Updates `current_data_epoch` monotonically and emits `PrepareDataEpoch` to all active Arbiters.
    pub fn broadcast_data_epoch(
        &mut self,
        manifest: DataEpochManifest,
    ) -> Vec<(u32, ControllerCommand)> {
        if manifest.new_epoch <= self.current_data_epoch {
            return Vec::new();
        }
        if !(manifest.asset_uri.starts_with("file://")
            || manifest.asset_uri.starts_with("https://"))
        {
            return Vec::new();
        }
        self.current_data_epoch = manifest.new_epoch;
        self.topology
            .keys()
            .map(|&id| {
                (
                    id,
                    ControllerCommand::PrepareDataEpoch {
                        manifest: manifest.clone(),
                    },
                )
            })
            .collect()
    }

    /// Detects Arbiters that missed heartbeats beyond `heartbeat_timeout_ticks`, marks them `Dead`,
    /// emits `ArbiterCrashedEvent`, and re-provisions `lost_bounds` via Warm Pool or neighbor expansion (`ADR-0005`).
    pub fn detect_crashed_arbiters(
        &mut self,
        current_unix_us: u64,
    ) -> Vec<(ArbiterCrashedEvent, Vec<(u32, ControllerCommand)>)> {
        let timeout_us = self.config.heartbeat_timeout_ticks.saturating_mul(TICK_PERIOD_US);
        let crashed_ids: Vec<u32> = self
            .topology
            .keys()
            .copied()
            .filter(|id| {
                self.slots.get(id).is_some_and(|slot| {
                    slot.state == ArbiterSlotState::Allocated
                        && current_unix_us.saturating_sub(slot.last_heartbeat_unix_us)
                            >= timeout_us
                })
            })
            .collect();

        let mut results = Vec::new();

        for crashed_id in crashed_ids {
            let Some(lost_bounds) = self.topology.remove(&crashed_id) else {
                continue;
            };
            let last_known_tick = self
                .slots
                .get(&crashed_id)
                .map_or(0, |s| s.last_heartbeat_tick);
            if let Some(slot) = self.slots.get_mut(&crashed_id) {
                slot.state = ArbiterSlotState::Dead;
            }

            let event_id = self.next_deterministic_uuid();
            let crash_event = ArbiterCrashedEvent {
                event_id,
                crashed_arbiter_id: crashed_id,
                lost_bounds,
                last_known_tick,
                detected_unix_us: current_unix_us,
                affected_entities: Vec::new(),
            };

            let mut commands = Vec::new();
            self.topology_epoch = self.topology_epoch.saturating_add(1);

            if let Some(replacement_id) = self.allocate_warm_arbiter() {
                if let Some(rep_slot) = self.slots.get_mut(&replacement_id) {
                    rep_slot.last_heartbeat_unix_us = current_unix_us;
                    rep_slot.last_heartbeat_controller_tick = self.controller_tick;
                }
                self.topology.insert(replacement_id, lost_bounds);
                commands.push((
                    replacement_id,
                    ControllerCommand::AssignJurisdiction {
                        bounds: lost_bounds,
                        neighbors: self.neighbors_for(replacement_id),
                    },
                ));
                for n in self.neighbors_for(replacement_id) {
                    commands.push((
                        n.arbiter_id,
                        ControllerCommand::UpdateNeighbors {
                            neighbors: self.neighbors_for(n.arbiter_id),
                        },
                    ));
                }
            } else if let Some((survivor_id, expanded_bounds)) =
                self.find_exact_edge_neighbor(&lost_bounds)
            {
                self.topology.insert(survivor_id, expanded_bounds);
                commands.push((
                    survivor_id,
                    ControllerCommand::AssignJurisdiction {
                        bounds: expanded_bounds,
                        neighbors: self.neighbors_for(survivor_id),
                    },
                ));
                for n in self.neighbors_for(survivor_id) {
                    commands.push((
                        n.arbiter_id,
                        ControllerCommand::UpdateNeighbors {
                            neighbors: self.neighbors_for(n.arbiter_id),
                        },
                    ));
                }
            } else {
                // Fallback: partition lost_bounds across aligned edge neighbors if no single neighbor shares a full edge.
                let expansions = self.find_multi_edge_neighbor_expansions(&lost_bounds);
                let mut affected_neighbors = BTreeSet::new();
                for &(sid, expanded_bounds) in &expansions {
                    self.topology.insert(sid, expanded_bounds);
                    commands.push((
                        sid,
                        ControllerCommand::AssignJurisdiction {
                            bounds: expanded_bounds,
                            neighbors: self.neighbors_for(sid),
                        },
                    ));
                    for n in self.neighbors_for(sid) {
                        affected_neighbors.insert(n.arbiter_id);
                    }
                }
                for sid in expansions.iter().map(|(id, _)| *id) {
                    affected_neighbors.remove(&sid);
                }
                for nid in affected_neighbors {
                    commands.push((
                        nid,
                        ControllerCommand::UpdateNeighbors {
                            neighbors: self.neighbors_for(nid),
                        },
                    ));
                }
            }

            results.push((crash_event, commands));
        }

        results
    }

    fn find_exact_edge_neighbor(&self, lost_bounds: &Rect) -> Option<(u32, Rect)> {
        for (&id, rect) in &self.topology {
            if let Some(union_rect) = exact_sibling_union(rect, lost_bounds) {
                return Some((id, union_rect));
            }
        }
        None
    }

    fn find_multi_edge_neighbor_expansions(&self, lost_bounds: &Rect) -> Vec<(u32, Rect)> {
        // Check horizontal edges (top/bottom) or vertical edges (left/right) tiled by neighbors.
        // 1. Left/Right neighbors sharing the full vertical span via multiple horizontal strips.
        for is_left in [true, false] {
            let shared_x = if is_left {
                lost_bounds.min.x
            } else {
                lost_bounds.max.x
            };
            let mut candidates: Vec<(u32, Rect)> = self
                .topology
                .iter()
                .filter(|(_, r)| {
                    let touches_x = if is_left {
                        r.max.x == shared_x
                    } else {
                        r.min.x == shared_x
                    };
                    touches_x && r.min.y >= lost_bounds.min.y && r.max.y <= lost_bounds.max.y
                })
                .map(|(&id, &r)| (id, r))
                .collect();
            candidates.sort_by_key(|(_, r)| r.min.y);
            if spans_exact_interval(
                candidates.iter().map(|(_, r)| (r.min.y, r.max.y)),
                lost_bounds.min.y,
                lost_bounds.max.y,
            ) {
                return candidates
                    .into_iter()
                    .map(|(id, r)| {
                        let expanded = if is_left {
                            Rect::new(r.min, Vec2F::new(lost_bounds.max.x, r.max.y))
                        } else {
                            Rect::new(Vec2F::new(lost_bounds.min.x, r.min.y), r.max)
                        };
                        (id, expanded)
                    })
                    .collect();
            }
        }

        // 2. Bottom/Top neighbors sharing the full horizontal span via multiple vertical strips.
        for is_bottom in [true, false] {
            let shared_y = if is_bottom {
                lost_bounds.min.y
            } else {
                lost_bounds.max.y
            };
            let mut candidates: Vec<(u32, Rect)> = self
                .topology
                .iter()
                .filter(|(_, r)| {
                    let touches_y = if is_bottom {
                        r.max.y == shared_y
                    } else {
                        r.min.y == shared_y
                    };
                    touches_y && r.min.x >= lost_bounds.min.x && r.max.x <= lost_bounds.max.x
                })
                .map(|(&id, &r)| (id, r))
                .collect();
            candidates.sort_by_key(|(_, r)| r.min.x);
            if spans_exact_interval(
                candidates.iter().map(|(_, r)| (r.min.x, r.max.x)),
                lost_bounds.min.x,
                lost_bounds.max.x,
            ) {
                return candidates
                    .into_iter()
                    .map(|(id, r)| {
                        let expanded = if is_bottom {
                            Rect::new(r.min, Vec2F::new(r.max.x, lost_bounds.max.y))
                        } else {
                            Rect::new(Vec2F::new(r.min.x, lost_bounds.min.y), r.max)
                        };
                        (id, expanded)
                    })
                    .collect();
            }
        }

        Vec::new()
    }
}

fn spans_exact_interval<I>(iter: I, start: SimFixed, end: SimFixed) -> bool
where
    I: IntoIterator<Item = (SimFixed, SimFixed)>,
{
    let mut cursor = start;
    let mut any = false;
    for (lo, hi) in iter {
        any = true;
        if lo != cursor || hi <= lo {
            return false;
        }
        cursor = hi;
    }
    any && cursor == end
}

fn rect_has_positive_area(rect: &Rect) -> bool {
    rect.max.x > rect.min.x && rect.max.y > rect.min.y
}

fn rect_area_u128(rect: &Rect) -> Option<u128> {
    let w = (rect.max.x.raw() as i128).checked_sub(rect.min.x.raw() as i128)?;
    let h = (rect.max.y.raw() as i128).checked_sub(rect.min.y.raw() as i128)?;
    if w <= 0 || h <= 0 {
        return None;
    }
    (w as u128).checked_mul(h as u128)
}

fn rects_touch_or_within(a: &Rect, b: &Rect, margin: SimFixed) -> bool {
    let m = if margin > SimFixed::ZERO {
        margin
    } else {
        SimFixed::ZERO
    };
    a.min.x <= b.max.x.add_sat(m)
        && a.max.x.add_sat(m) >= b.min.x
        && a.min.y <= b.max.y.add_sat(m)
        && a.max.y.add_sat(m) >= b.min.y
}

/// Splits `rect` along its longest axis (X on tie), enforcing `min_cell_size` on both children.
fn split_rect_longest_axis(rect: &Rect, min_cell_size: SimFixed) -> Option<(Rect, Rect)> {
    let w = rect.width();
    let h = rect.height();
    let two = SimFixed::from_i32(2);
    let min_split_span = min_cell_size.add_sat(min_cell_size);

    if w >= h {
        if w < min_split_span {
            return None;
        }
        let half_w = w.div_trunc_sat(two);
        let mid_x = rect.min.x.add_sat(half_w);
        let left = Rect::new(rect.min, Vec2F::new(mid_x, rect.max.y));
        let right = Rect::new(Vec2F::new(mid_x, rect.min.y), rect.max);
        if left.width() >= min_cell_size
            && left.height() >= min_cell_size
            && right.width() >= min_cell_size
            && right.height() >= min_cell_size
        {
            Some((left, right))
        } else {
            None
        }
    } else {
        if h < min_split_span {
            return None;
        }
        let half_h = h.div_trunc_sat(two);
        let mid_y = rect.min.y.add_sat(half_h);
        let bottom = Rect::new(rect.min, Vec2F::new(rect.max.x, mid_y));
        let top = Rect::new(Vec2F::new(rect.min.x, mid_y), rect.max);
        if bottom.width() >= min_cell_size
            && bottom.height() >= min_cell_size
            && top.width() >= min_cell_size
            && top.height() >= min_cell_size
        {
            Some((bottom, top))
        } else {
            None
        }
    }
}

/// Returns `Some(a ∪ b)` iff `a` and `b` share an exact full edge with zero overlap and zero gap.
fn exact_sibling_union(a: &Rect, b: &Rect) -> Option<Rect> {
    if a.min.y == b.min.y && a.max.y == b.max.y {
        if a.max.x == b.min.x {
            return Some(Rect::new(a.min, b.max));
        }
        if b.max.x == a.min.x {
            return Some(Rect::new(b.min, a.max));
        }
    }
    if a.min.x == b.min.x && a.max.x == b.max.x {
        if a.max.y == b.min.y {
            return Some(Rect::new(a.min, b.max));
        }
        if b.max.y == a.min.y {
            return Some(Rect::new(b.min, a.max));
        }
    }
    None
}

/// Deterministic Q32.32 geometry-vs-AABB intersection check for Global Event fan-out.
fn geometry_intersects_rect(center: Vec2F, collision: &CollisionGeometry, rect: &Rect) -> bool {
    let radius = match *collision {
        CollisionGeometry::Circle { radius } => radius,
        CollisionGeometry::Cone { radius, .. } => radius,
        CollisionGeometry::Box {
            width,
            length,
            rotation,
        } => {
            let two = SimFixed::from_i32(2);
            let hw = width.div_trunc_sat(two);
            let hl = length.div_trunc_sat(two);
            if rotation == SimFixed::ZERO {
                let box_rect = Rect::new(
                    Vec2F::new(center.x.sub_sat(hw), center.y.sub_sat(hl)),
                    Vec2F::new(center.x.add_sat(hw), center.y.add_sat(hl)),
                );
                return rect.intersects(&box_rect)
                    || rect.contains(center)
                    || (box_rect.min.x <= rect.max.x
                        && box_rect.max.x >= rect.min.x
                        && box_rect.min.y <= rect.max.y
                        && box_rect.max.y >= rect.min.y);
            }
            SimFixed::hypot_floor(hw, hl)
        }
    };

    if radius <= SimFixed::ZERO {
        return rect.contains(center);
    }

    let cx = center.x.clamp(rect.min.x, rect.max.x);
    let cy = center.y.clamp(rect.min.y, rect.max.y);
    let dx = center.x.sub_sat(cx);
    let dy = center.y.sub_sat(cy);
    SimFixed::hypot_floor(dx, dy) <= radius
}

#[cfg(test)]
mod tests {
    use super::*;

    fn rect_i(min_x: i32, min_y: i32, max_x: i32, max_y: i32) -> Rect {
        Rect::new(
            Vec2F::new(SimFixed::from_i32(min_x), SimFixed::from_i32(min_y)),
            Vec2F::new(SimFixed::from_i32(max_x), SimFixed::from_i32(max_y)),
        )
    }

    fn heartbeat(arbiter_id: u32, tick: u64, entity_count: u32, bounds: Rect) -> ArbiterHeartbeat {
        ArbiterHeartbeat {
            arbiter_id,
            current_tick: tick,
            entity_count,
            projectile_count: 0,
            dilation_factor: SimFixed::ONE,
            tick_duration_us: 1000,
            data_epoch: 1,
            bounds,
        }
    }

    #[test]
    fn scenario_a_mini_mesh_split_and_partition_invariant() {
        let mut ctrl = MeshController::new(ControllerConfig::mini_mesh());
        assert!(ctrl.register_warm_arbiter(1, "127.0.0.1:7001", "127.0.0.1:8001"));
        assert!(ctrl.register_warm_arbiter(2, "127.0.0.1:7002", "127.0.0.1:8002"));
        assert!(!ctrl.register_warm_arbiter(1, "dup", "dup"));
        assert_eq!(ctrl.ready_pool_count(), 2);

        let world = rect_i(-100, -100, 100, 100);
        let (root_id, init_cmd) = ctrl.init_world(world).expect("init_world should succeed");
        assert_eq!(root_id, 1);
        assert!(matches!(
            init_cmd,
            ControllerCommand::AssignJurisdiction { bounds, .. } if bounds == world
        ));
        assert!(ctrl.verify_partition_invariant(world));
        assert_eq!(ctrl.active_arbiters(), 1);
        assert_eq!(ctrl.ready_pool_count(), 1);

        // 10 entities: at threshold, no split yet.
        let cmds_10 = ctrl.on_heartbeat(heartbeat(1, 60, 10, world));
        assert!(cmds_10.is_empty());
        assert_eq!(ctrl.active_arbiters(), 1);

        // 11th entity triggers split along X (200x200 tie-breaks to X).
        let cmds_11 = ctrl.on_heartbeat(heartbeat(1, 120, 11, world));
        assert_eq!(ctrl.active_arbiters(), 2);
        assert_eq!(ctrl.ready_pool_count(), 0);
        assert!(ctrl.verify_partition_invariant(world));

        let expected_left = rect_i(-100, -100, 0, 100);
        let expected_right = rect_i(0, -100, 100, 100);
        assert_eq!(ctrl.topology()[&1], expected_left);
        assert_eq!(ctrl.topology()[&2], expected_right);

        assert!(cmds_11.iter().any(|(id, cmd)| {
            *id == 1
                && matches!(
                    cmd,
                    ControllerCommand::BeginSplit {
                        child_arbiter_id: 2,
                        parent_bounds,
                        child_bounds,
                        ..
                    } if *parent_bounds == expected_left && *child_bounds == expected_right
                )
        }));
        assert!(cmds_11.iter().any(|(id, cmd)| {
            *id == 2
                && matches!(
                    cmd,
                    ControllerCommand::AssignJurisdiction { bounds, neighbors }
                    if *bounds == expected_right && neighbors.len() == 1 && neighbors[0].arbiter_id == 1
                )
        }));
        assert!(cmds_11.iter().any(|(id, cmd)| {
            *id == 1
                && matches!(
                    cmd,
                    ControllerCommand::UpdateNeighbors { neighbors }
                    if neighbors.len() == 1 && neighbors[0].arbiter_id == 2
                )
        }));

        // Verify half-open point routing along seam x = 0.
        assert_eq!(
            ctrl.route_point(Vec2F::new(SimFixed::from_i32(-1), SimFixed::ZERO)),
            Some(1)
        );
        assert_eq!(
            ctrl.route_point(Vec2F::new(SimFixed::ZERO, SimFixed::ZERO)),
            Some(2)
        );
        assert_eq!(
            ctrl.route_point(Vec2F::new(SimFixed::from_i32(100), SimFixed::ZERO)),
            None
        );
    }

    #[test]
    fn scenario_c_min_cell_size_refusal() {
        let mut ctrl = MeshController::new(ControllerConfig::mini_mesh());
        ctrl.register_warm_arbiter(1, "127.0.0.1:7001", "127.0.0.1:8001");
        ctrl.register_warm_arbiter(2, "127.0.0.1:7002", "127.0.0.1:8002");

        // 30x30 world cannot be split when min_cell_size == 20.0 (children would be 15x30).
        let small_world = rect_i(0, 0, 30, 30);
        assert!(ctrl.init_world(small_world).is_some());

        let mut hb = heartbeat(1, 60, 30, small_world);
        hb.dilation_factor = SimFixed::parse_decimal("0.2").unwrap();
        let cmds = ctrl.on_heartbeat(hb);

        assert!(cmds.is_empty());
        assert_eq!(ctrl.active_arbiters(), 1);
        assert_eq!(ctrl.ready_pool_count(), 1);
        assert_eq!(ctrl.split_refused_min_cell_total(), 1);
        assert_eq!(ctrl.topology()[&1], small_world);
        assert!(ctrl.verify_partition_invariant(small_world));
    }

    #[test]
    fn scenario_h_sibling_merge_and_warm_pool_recycle() {
        let mut ctrl = MeshController::new(ControllerConfig::mini_mesh());
        ctrl.register_warm_arbiter(1, "127.0.0.1:7001", "127.0.0.1:8001");
        ctrl.register_warm_arbiter(2, "127.0.0.1:7002", "127.0.0.1:8002");
        ctrl.register_warm_arbiter(3, "127.0.0.1:7003", "127.0.0.1:8003");

        let world = rect_i(0, 0, 100, 100);
        ctrl.init_world(world).unwrap();

        // Split 1 -> (1, 2).
        ctrl.on_heartbeat(heartbeat(1, 10, 15, world));
        assert_eq!(ctrl.active_arbiters(), 2);

        // Both report low entity counts (2 + 2 <= 4).
        let left = ctrl.topology()[&1];
        let right = ctrl.topology()[&2];
        assert!(ctrl.on_heartbeat(heartbeat(1, 20, 2, left)).is_empty());
        let merge_cmds = ctrl.on_heartbeat(heartbeat(2, 20, 2, right));

        assert_eq!(ctrl.active_arbiters(), 1);
        assert_eq!(ctrl.topology()[&1], world);
        assert!(ctrl.verify_partition_invariant(world));
        assert_eq!(ctrl.slot(2).unwrap().state, ArbiterSlotState::Draining);

        assert!(merge_cmds.iter().any(|(id, cmd)| {
            *id == 2
                && matches!(
                    cmd,
                    ControllerCommand::BeginMerge {
                        absorbing_arbiter_id: 1,
                        merged_bounds,
                        ..
                    } if *merged_bounds == world
                )
        }));
        assert!(merge_cmds.iter().any(|(id, cmd)| {
            *id == 1
                && matches!(
                    cmd,
                    ControllerCommand::AssignJurisdiction { bounds, neighbors }
                    if *bounds == world && neighbors.is_empty()
                )
        }));

        // Recycle retiring arbiter back into warm pool.
        assert!(ctrl.recycle_arbiter(2));
        assert_eq!(ctrl.slot(2).unwrap().state, ArbiterSlotState::Ready);
        assert_eq!(ctrl.ready_pool_count(), 2);
    }

    #[test]
    fn metronome_global_event_fanout_and_data_epoch() {
        let mut ctrl = MeshController::new(ControllerConfig::mini_mesh());
        ctrl.register_warm_arbiter(1, "127.0.0.1:7001", "127.0.0.1:8001");
        ctrl.register_warm_arbiter(2, "127.0.0.1:7002", "127.0.0.1:8002");
        ctrl.register_warm_arbiter(3, "127.0.0.1:7003", "127.0.0.1:8003");

        let world = rect_i(0, 0, 100, 100);
        ctrl.init_world(world).unwrap();
        // Split 1 -> [0,50) and 2 -> [50,100).
        ctrl.on_heartbeat(heartbeat(1, 1, 12, world));
        // Split 2 -> [50,100) x [0,50) and 3 -> [50,100) x [50,100).
        ctrl.on_heartbeat(heartbeat(2, 2, 12, ctrl.topology()[&2]));
        assert_eq!(ctrl.active_arbiters(), 3);

        // Metronome advances tick monotonically and targets all active arbiters in ascending order.
        let sync_cmds = ctrl.tick_metronome(1_000_000);
        assert_eq!(ctrl.controller_tick(), 1);
        let sync_ids: Vec<u32> = sync_cmds.iter().map(|(id, _)| *id).collect();
        assert_eq!(sync_ids, vec![1, 2, 3]);

        // Global event centered at (48, 25) with radius 5 hits cell 1 ([0,50)x[0,100)) and cell 2 ([50,100)x[0,50)), NOT cell 3.
        let event_id = Uuid::from_u128(42);
        let req = GlobalEventRequest {
            event_id,
            center: Vec2F::new(SimFixed::from_i32(48), SimFixed::from_i32(25)),
            collision: CollisionGeometry::Circle {
                radius: SimFixed::from_i32(5),
            },
            lead_time_ticks: 10,
            data_epoch: 1,
            payload: vec![1, 2, 3],
        };
        let fanout = ctrl.escalate_global_event(req.clone()).expect("intersects");
        let target_ids: Vec<u32> = fanout.iter().map(|(id, _)| *id).collect();
        assert_eq!(target_ids, vec![1, 2]);
        assert!(matches!(
            &fanout[0].1,
            ControllerCommand::ExecuteGlobalEvent { event }
            if event.execute_at_tick == 11 && event.event_id == event_id
        ));

        // Duplicate global event_id is ignored deterministically.
        assert!(ctrl.escalate_global_event(req).unwrap().is_empty());

        // Out-of-world global event fails closed.
        let oob_req = GlobalEventRequest {
            event_id: Uuid::from_u128(99),
            center: Vec2F::new(SimFixed::from_i32(500), SimFixed::from_i32(500)),
            collision: CollisionGeometry::Circle {
                radius: SimFixed::from_i32(5),
            },
            lead_time_ticks: 4,
            data_epoch: 1,
            payload: vec![],
        };
        assert!(ctrl.escalate_global_event(oob_req).is_err());

        // Data epoch rollout rejects non-monotonic or insecure URI, accepts monotonic https://.
        let bad_epoch = DataEpochManifest {
            new_epoch: 1,
            asset_uri: "https://cdn.example.com/epoch1.bin".to_string(),
            sha256: [0xAA; 32],
        };
        assert!(ctrl.broadcast_data_epoch(bad_epoch).is_empty());

        let bad_scheme = DataEpochManifest {
            new_epoch: 2,
            asset_uri: "http://cdn.example.com/epoch2.bin".to_string(),
            sha256: [0xAA; 32],
        };
        assert!(ctrl.broadcast_data_epoch(bad_scheme).is_empty());
        assert_eq!(ctrl.current_data_epoch(), 1);

        let good_epoch = DataEpochManifest {
            new_epoch: 2,
            asset_uri: "https://cdn.example.com/epoch2.bin".to_string(),
            sha256: [0xBB; 32],
        };
        let epoch_cmds = ctrl.broadcast_data_epoch(good_epoch);
        assert_eq!(ctrl.current_data_epoch(), 2);
        assert_eq!(epoch_cmds.len(), 3);
    }

    #[test]
    fn v1_arbiter_crash_recovery_warm_pool_and_neighbor_fallback() {
        // Case 1: Warm pool replacement.
        let mut ctrl = MeshController::new(ControllerConfig::mini_mesh());
        ctrl.register_warm_arbiter(1, "127.0.0.1:7001", "127.0.0.1:8001");
        ctrl.register_warm_arbiter(2, "127.0.0.1:7002", "127.0.0.1:8002");
        ctrl.register_warm_arbiter(3, "127.0.0.1:7003", "127.0.0.1:8003");

        let world = rect_i(0, 0, 100, 100);
        ctrl.init_world(world).unwrap();
        ctrl.tick_metronome(100_000);
        ctrl.on_heartbeat(heartbeat(1, 60, 12, world));
        let cell2 = ctrl.topology()[&2];
        ctrl.on_heartbeat(heartbeat(2, 60, 5, cell2));

        // Advance time only with heartbeats from arbiter 1; arbiter 2 goes silent past 180 ticks (~3s).
        ctrl.tick_metronome(3_200_000);
        ctrl.on_heartbeat(heartbeat(1, 240, 7, ctrl.topology()[&1]));

        let crashes = ctrl.detect_crashed_arbiters(3_200_000);
        assert_eq!(crashes.len(), 1);
        let (ev, cmds) = &crashes[0];
        assert_eq!(ev.crashed_arbiter_id, 2);
        assert_eq!(ev.lost_bounds, cell2);
        assert_eq!(ev.last_known_tick, 60);
        assert_eq!(ctrl.slot(2).unwrap().state, ArbiterSlotState::Dead);
        assert_eq!(ctrl.topology()[&3], cell2);
        assert!(ctrl.verify_partition_invariant(world));
        assert!(cmds.iter().any(|(id, cmd)| {
            *id == 3 && matches!(cmd, ControllerCommand::AssignJurisdiction { bounds, .. } if *bounds == cell2)
        }));
        assert!(cmds.iter().any(|(id, cmd)| {
            *id == 1 && matches!(cmd, ControllerCommand::UpdateNeighbors { neighbors } if neighbors.len() == 1 && neighbors[0].arbiter_id == 3)
        }));

        // Case 2: Warm pool empty -> neighbor expansion fallback.
        ctrl.tick_metronome(6_500_000);
        ctrl.on_heartbeat(heartbeat(1, 420, 7, ctrl.topology()[&1]));
        let crashes_2 = ctrl.detect_crashed_arbiters(6_500_000);
        assert_eq!(crashes_2.len(), 1);
        assert_eq!(crashes_2[0].0.crashed_arbiter_id, 3);
        assert_eq!(ctrl.active_arbiters(), 1);
        assert_eq!(ctrl.topology()[&1], world);
        assert!(ctrl.verify_partition_invariant(world));
    }

    #[test]
    fn multi_edge_neighbor_crash_expansion_and_box_global_event() {
        let mut ctrl = MeshController::new(ControllerConfig::mini_mesh());
        for id in 1..=3 {
            ctrl.register_warm_arbiter(id, format!("127.0.0.1:700{id}"), format!("127.0.0.1:800{id}"));
        }
        let world = rect_i(0, 0, 100, 100);
        ctrl.init_world(world).unwrap();
        // Split 1 -> [0,50)x[0,100), 2 -> [50,100)x[0,100).
        ctrl.on_heartbeat(heartbeat(1, 1, 12, world));
        // Split 1 -> [0,50)x[0,50) and 3 -> [0,50)x[50,100).
        ctrl.on_heartbeat(heartbeat(1, 2, 12, ctrl.topology()[&1]));
        assert_eq!(ctrl.active_arbiters(), 3);
        assert_eq!(ctrl.ready_pool_count(), 0);

        // Box global event at center (50, 50) with width=10, length=10 hits all 3 cells.
        let req = GlobalEventRequest {
            event_id: Uuid::from_u128(333),
            center: Vec2F::new(SimFixed::from_i32(50), SimFixed::from_i32(50)),
            collision: CollisionGeometry::Box {
                width: SimFixed::from_i32(10),
                length: SimFixed::from_i32(10),
                rotation: SimFixed::ZERO,
            },
            lead_time_ticks: 0,
            data_epoch: 1,
            payload: vec![42],
        };
        let fanout = ctrl.escalate_global_event(req).unwrap();
        let ids: Vec<u32> = fanout.iter().map(|(id, _)| *id).collect();
        assert_eq!(ids, vec![1, 2, 3]);
        assert!(matches!(
            &fanout[0].1,
            ControllerCommand::ExecuteGlobalEvent { event } if event.execute_at_tick == 1
        ));

        // Crash arbiter 2 (east half); warm pool is empty and 1 & 3 together tile its west edge!
        ctrl.tick_metronome(3_500_000);
        ctrl.on_heartbeat(heartbeat(1, 200, 3, ctrl.topology()[&1]));
        ctrl.on_heartbeat(heartbeat(3, 200, 3, ctrl.topology()[&3]));
        let crashes = ctrl.detect_crashed_arbiters(3_500_000);
        assert_eq!(crashes.len(), 1);
        assert_eq!(crashes[0].0.crashed_arbiter_id, 2);
        assert_eq!(ctrl.active_arbiters(), 2);
        assert_eq!(ctrl.topology()[&1], rect_i(0, 0, 100, 50));
        assert_eq!(ctrl.topology()[&3], rect_i(0, 50, 100, 100));
        assert!(ctrl.verify_partition_invariant(world));
    }
}
