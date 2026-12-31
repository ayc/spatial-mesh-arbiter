#![forbid(unsafe_code)]

//! Engine ↔ Game Plugin seam (`spec/engine/game-plugin/interface.md`, `ADR-0003`).

use mesh_core::{EntityId, Rect, SimFixed, Vec2F};
use mesh_wire::{
    ActionOutcome, EntityCore, EntityRecord, HardEventRecord, LiveConfig, NpcDecision,
    ProjectileActor, RejectReason,
};

/// Read-only tick context supplied to pure game-plugin callbacks on the 60Hz loop.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct TickContext {
    pub current_tick: u64,
    pub data_epoch: u32,
    pub dilation_factor: SimFixed,
    pub effective_time: SimFixed,
    pub cell_bounds: Rect,
    pub live_config: LiveConfig,
}

/// Language-neutral 9-callback seam between the Spatial Mesh Engine and a linked game template.
///
/// Engine simulation callbacks (`validate_game_intent`, `resolve_game_action`,
/// `resolve_internal_relay`, `on_projectile_hit`, `on_global_event`, `tick_local_npc`,
/// `filter_ext_for_observer`) MUST be pure deterministic functions (`NO-IO-01`, `DET-03`).
pub trait GamePlugin {
    fn validate_game_intent(
        &self,
        intent_id: u16,
        payload: &[u8],
        actor_id: EntityId,
    ) -> Result<(), RejectReason>;

    fn resolve_game_action(
        &self,
        ctx: &TickContext,
        actor_core: &EntityCore,
        actor_ext: &[u8],
        intent_id: u16,
        payload: &[u8],
        recorded_rng: u64,
    ) -> ActionOutcome;

    fn resolve_internal_relay(
        &self,
        ctx: &TickContext,
        target_core: &EntityCore,
        target_ext: &[u8],
        relay_payload: &[u8],
        recorded_rng: u64,
    ) -> ActionOutcome;

    fn on_projectile_hit(
        &self,
        ctx: &TickContext,
        projectile: &ProjectileActor,
        victim_core: &EntityCore,
        victim_ext: &[u8],
        recorded_rng: u64,
    ) -> ActionOutcome;

    fn on_global_event(
        &self,
        ctx: &TickContext,
        event_payload: &[u8],
        affected: &[(EntityCore, Vec<u8>)],
        recorded_rng: u64,
    ) -> ActionOutcome;

    fn tick_local_npc(
        &self,
        ctx: &TickContext,
        npc_core: &EntityCore,
        npc_ext: &[u8],
        neighbors: &[(EntityCore, Vec<u8>)],
        recorded_rng: u64,
    ) -> (NpcDecision, Vec<u8>);

    fn filter_ext_for_observer(
        &self,
        subject_id: EntityId,
        observer_id: EntityId,
        subject_ext: &[u8],
    ) -> Vec<u8>;

    fn build_initial_entity(
        &self,
        entity_id: EntityId,
        spawn_pos: Vec2F,
        flock_hint: u16,
    ) -> EntityRecord;

    fn handle_hard_event(&self, event: &HardEventRecord) -> Result<(), &'static str>;
}

/// No-op game plugin fixture for engine-only tests and harnesses.
#[derive(Debug, Clone, Copy, Default)]
pub struct NullGame;

impl GamePlugin for NullGame {
    fn validate_game_intent(
        &self,
        _intent_id: u16,
        _payload: &[u8],
        _actor_id: EntityId,
    ) -> Result<(), RejectReason> {
        Err(RejectReason::UnknownIntent)
    }

    fn resolve_game_action(
        &self,
        _ctx: &TickContext,
        _actor_core: &EntityCore,
        _actor_ext: &[u8],
        _intent_id: u16,
        _payload: &[u8],
        _recorded_rng: u64,
    ) -> ActionOutcome {
        ActionOutcome::default()
    }

    fn resolve_internal_relay(
        &self,
        _ctx: &TickContext,
        _target_core: &EntityCore,
        _target_ext: &[u8],
        _relay_payload: &[u8],
        _recorded_rng: u64,
    ) -> ActionOutcome {
        ActionOutcome::default()
    }

    fn on_projectile_hit(
        &self,
        _ctx: &TickContext,
        _projectile: &ProjectileActor,
        _victim_core: &EntityCore,
        _victim_ext: &[u8],
        _recorded_rng: u64,
    ) -> ActionOutcome {
        ActionOutcome::default()
    }

    fn on_global_event(
        &self,
        _ctx: &TickContext,
        _event_payload: &[u8],
        _affected: &[(EntityCore, Vec<u8>)],
        _recorded_rng: u64,
    ) -> ActionOutcome {
        ActionOutcome::default()
    }

    fn tick_local_npc(
        &self,
        _ctx: &TickContext,
        npc_core: &EntityCore,
        npc_ext: &[u8],
        _neighbors: &[(EntityCore, Vec<u8>)],
        _recorded_rng: u64,
    ) -> (NpcDecision, Vec<u8>) {
        (
            NpcDecision {
                entity_id: npc_core.entity_id,
                desired_velocity: npc_core.velocity,
                facing: npc_core.facing,
                action_intent_id: None,
                action_payload: None,
            },
            npc_ext.to_vec(),
        )
    }

    fn filter_ext_for_observer(
        &self,
        _subject_id: EntityId,
        _observer_id: EntityId,
        subject_ext: &[u8],
    ) -> Vec<u8> {
        subject_ext.to_vec()
    }

    fn build_initial_entity(
        &self,
        entity_id: EntityId,
        spawn_pos: Vec2F,
        _flock_hint: u16,
    ) -> EntityRecord {
        EntityRecord {
            core: EntityCore {
                entity_id,
                position: spawn_pos,
                velocity: Vec2F::ZERO,
                facing: SimFixed::ZERO,
                knockback_vel: Vec2F::ZERO,
                move_speed: SimFixed::from_i32(6),
                weight: SimFixed::ONE,
                time_scale: SimFixed::ONE,
                radius: SimFixed::ZERO,
                last_movement_tick: 0,
                is_active: true,
                movement_class: mesh_wire::GhostMovementClass::Normal,
            },
            game_ext: Vec::new(),
        }
    }

    fn handle_hard_event(&self, _event: &HardEventRecord) -> Result<(), &'static str> {
        Ok(())
    }
}
