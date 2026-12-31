#![forbid(unsafe_code)]

//! `mesh-boids` — Reference `boids-benchmark` game template implementing `GamePlugin`
//! (`spec/templates/boids-benchmark/spec.md`, `ADR-0003`).

use mesh_arbiter::plugin::{GamePlugin, TickContext};
use mesh_core::{CollisionGeometry, EntityId, SimFixed, Vec2F};
use mesh_wire::{
    ActionOutcome, EntityCore, EntityRecord, GhostMovementClass, HardEventRecord, NpcDecision,
    ProjectileActor, RejectReason,
};

/// Game-owned intent ID for `boids.pulse` (`0x0100`).
pub const BOIDS_PULSE_INTENT_ID: u16 = 0x0100;

/// Exact byte length of boid `game_ext`: `[flock_id: u16 LE][pulse_cooldown_ticks: u16 LE]`.
pub const BOIDS_EXT_LEN: usize = 4;

/// Exact byte length of `boids.pulse` request payload: `[dir_x: i64 LE][dir_y: i64 LE][force: i32 LE]`.
pub const BOIDS_PULSE_PAYLOAD_LEN: usize = 20;

/// Flocking & pulse constants in exact Q32.32 raw bits (`spec/templates/boids-benchmark/spec.md` §3).
pub const SEPARATION_RADIUS: SimFixed = SimFixed::from_raw(8_589_934_592); // 2.0
pub const ALIGNMENT_RADIUS: SimFixed = SimFixed::from_raw(34_359_738_368); // 8.0
pub const COHESION_RADIUS: SimFixed = SimFixed::from_raw(51_539_607_552); // 12.0
pub const SEPARATION_WEIGHT: SimFixed = SimFixed::from_raw(6_442_450_944); // 1.5
pub const ALIGNMENT_WEIGHT: SimFixed = SimFixed::from_raw(4_294_967_296); // 1.0
pub const COHESION_WEIGHT: SimFixed = SimFixed::from_raw(3_435_973_837); // 0.8
pub const MAX_SPEED: SimFixed = SimFixed::from_raw(25_769_803_776); // 6.0
pub const PULSE_SPEED: SimFixed = SimFixed::from_raw(68_719_476_736); // 16.0
pub const PULSE_RADIUS: SimFixed = SimFixed::from_raw(6_442_450_944); // 1.5
pub const PULSE_LIFETIME_TICKS: u32 = 120;
pub const PULSE_COOLDOWN_BASE: u16 = 30;
pub const PULSE_FORCE_MIN: i32 = 1;
pub const PULSE_FORCE_MAX: i32 = 100;

/// Q32.32 radian constants for deterministic facing-vector derivation.
const PI_RAW: i64 = 13_493_037_705;
const TWO_PI_RAW: i64 = 26_986_075_409;
const HALF_PI_RAW: i64 = 6_746_518_852;

/// Encodes the exact 4-byte LE `boids-benchmark` `game_ext`.
#[inline]
pub fn encode_ext(flock_id: u16, pulse_cooldown_ticks: u16) -> [u8; BOIDS_EXT_LEN] {
    let mut out = [0u8; BOIDS_EXT_LEN];
    out[0..2].copy_from_slice(&flock_id.to_le_bytes());
    out[2..4].copy_from_slice(&pulse_cooldown_ticks.to_le_bytes());
    out
}

/// Decodes the exact 4-byte LE `boids-benchmark` `game_ext`.
#[inline]
pub fn decode_ext(ext: &[u8]) -> Option<(u16, u16)> {
    if ext.len() != BOIDS_EXT_LEN {
        return None;
    }
    let flock_id = u16::from_le_bytes([ext[0], ext[1]]);
    let cooldown = u16::from_le_bytes([ext[2], ext[3]]);
    Some((flock_id, cooldown))
}

/// Encodes the exact 20-byte LE `boids.pulse` (`0x0100`) payload.
#[inline]
pub fn encode_pulse_payload(dir_x: SimFixed, dir_y: SimFixed, force: i32) -> [u8; BOIDS_PULSE_PAYLOAD_LEN] {
    let mut out = [0u8; BOIDS_PULSE_PAYLOAD_LEN];
    out[0..8].copy_from_slice(&dir_x.raw().to_le_bytes());
    out[8..16].copy_from_slice(&dir_y.raw().to_le_bytes());
    out[16..20].copy_from_slice(&force.to_le_bytes());
    out
}

/// Decodes the exact 20-byte LE `boids.pulse` (`0x0100`) payload.
#[inline]
pub fn decode_pulse_payload(payload: &[u8]) -> Option<(Vec2F, i32)> {
    if payload.len() != BOIDS_PULSE_PAYLOAD_LEN {
        return None;
    }
    let dir_x = SimFixed::from_raw(i64::from_le_bytes(payload[0..8].try_into().ok()?));
    let dir_y = SimFixed::from_raw(i64::from_le_bytes(payload[8..16].try_into().ok()?));
    let force = i32::from_le_bytes(payload[16..20].try_into().ok()?);
    Some((Vec2F::new(dir_x, dir_y), force))
}

/// Decodes the exact 4-byte LE projectile/relay `[force: i32]` payload.
#[inline]
pub fn decode_force_payload(payload: &[u8]) -> Option<i32> {
    if payload.len() != 4 {
        return None;
    }
    Some(i32::from_le_bytes([
        payload[0], payload[1], payload[2], payload[3],
    ]))
}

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

fn cos_q32(angle: SimFixed) -> SimFixed {
    if angle.raw() % TWO_PI_RAW == 0 {
        return SimFixed::ONE;
    }
    sin_q32(angle.add_sat(SimFixed::from_raw(HALF_PI_RAW)))
}

fn normalize_or_zero(v: Vec2F) -> Vec2F {
    let mag = v.hypot_floor();
    if mag == SimFixed::ZERO {
        return Vec2F::ZERO;
    }
    Vec2F::new(v.x.div_trunc_sat(mag), v.y.div_trunc_sat(mag))
}

fn clamp_magnitude(v: Vec2F, max_mag: SimFixed) -> Vec2F {
    let mag = v.hypot_floor();
    if mag <= max_mag || mag == SimFixed::ZERO {
        return v;
    }
    let scale = max_mag.div_trunc_sat(mag);
    v.scale_floor_sat(scale)
}

/// Minimal zero-combat-complexity reference game plugin (`spec/templates/boids-benchmark/spec.md`).
#[derive(Debug, Clone, Copy, Default)]
pub struct BoidsGame;

impl GamePlugin for BoidsGame {
    fn validate_game_intent(
        &self,
        intent_id: u16,
        payload: &[u8],
        _actor_id: EntityId,
    ) -> Result<(), RejectReason> {
        if intent_id != BOIDS_PULSE_INTENT_ID {
            return Err(RejectReason::UnknownIntent);
        }
        let Some((dir, force)) = decode_pulse_payload(payload) else {
            return Err(RejectReason::MalformedFrame);
        };
        if dir.hypot_floor() <= SimFixed::ZERO {
            return Err(RejectReason::MalformedFrame);
        }
        if !(PULSE_FORCE_MIN..=PULSE_FORCE_MAX).contains(&force) {
            return Err(RejectReason::MalformedFrame);
        }
        Ok(())
    }

    fn resolve_game_action(
        &self,
        ctx: &TickContext,
        actor_core: &EntityCore,
        actor_ext: &[u8],
        intent_id: u16,
        payload: &[u8],
        _recorded_rng: u64,
    ) -> ActionOutcome {
        let mut outcome = ActionOutcome::default();
        if intent_id != BOIDS_PULSE_INTENT_ID {
            return outcome;
        }
        let Some((flock_id, cooldown)) = decode_ext(actor_ext) else {
            return outcome;
        };
        if cooldown != 0 {
            return outcome;
        }
        let Some((dir, force)) = decode_pulse_payload(payload) else {
            return outcome;
        };
        let mag = dir.hypot_floor();
        if mag <= SimFixed::ZERO || !(PULSE_FORCE_MIN..=PULSE_FORCE_MAX).contains(&force) {
            return outcome;
        }

        let unit = Vec2F::new(dir.x.div_trunc_sat(mag), dir.y.div_trunc_sat(mag));
        let proj_vel = unit.scale_floor_sat(PULSE_SPEED);

        outcome.entity_mutations.insert(
            actor_core.entity_id,
            EntityRecord {
                core: *actor_core,
                game_ext: encode_ext(flock_id, PULSE_COOLDOWN_BASE).to_vec(),
            },
        );
        outcome.spawn_projectiles.push(ProjectileActor {
            // Engine assigns a deterministic unique ID on insertion when 0.
            projectile_id: EntityId(0),
            owner_id: actor_core.entity_id,
            position: actor_core.position,
            velocity: proj_vel,
            collision: CollisionGeometry::Circle {
                radius: PULSE_RADIUS,
            },
            homing_target: None,
            pierce_remaining: 0,
            fuse_remaining_ticks: 0,
            ttl_ticks: PULSE_LIFETIME_TICKS,
            origin_arbiter_id: 0,
            data_epoch: ctx.data_epoch,
            game_payload: force.to_le_bytes().to_vec(),
        });
        outcome
    }

    fn resolve_internal_relay(
        &self,
        _ctx: &TickContext,
        target_core: &EntityCore,
        target_ext: &[u8],
        relay_payload: &[u8],
        _recorded_rng: u64,
    ) -> ActionOutcome {
        let mut outcome = ActionOutcome::default();
        if target_ext.len() != BOIDS_EXT_LEN {
            return outcome;
        }
        let Some(force) = decode_force_payload(relay_payload) else {
            return outcome;
        };
        let dir = Vec2F::new(cos_q32(target_core.facing), sin_q32(target_core.facing));
        let impulse = dir.scale_floor_sat(SimFixed::from_i32(force));
        let mut updated = *target_core;
        updated.knockback_vel = updated.knockback_vel.add_sat(impulse);
        outcome.entity_mutations.insert(
            target_core.entity_id,
            EntityRecord {
                core: updated,
                game_ext: target_ext.to_vec(),
            },
        );
        outcome
    }

    fn on_projectile_hit(
        &self,
        _ctx: &TickContext,
        projectile: &ProjectileActor,
        victim_core: &EntityCore,
        victim_ext: &[u8],
        _recorded_rng: u64,
    ) -> ActionOutcome {
        let mut outcome = ActionOutcome::default();
        if victim_ext.len() != BOIDS_EXT_LEN {
            return outcome;
        }
        let Some(force) = decode_force_payload(&projectile.game_payload) else {
            return outcome;
        };
        let dir = if projectile.velocity != Vec2F::ZERO {
            normalize_or_zero(projectile.velocity)
        } else {
            let rel = victim_core.position.sub_sat(projectile.position);
            if rel != Vec2F::ZERO {
                normalize_or_zero(rel)
            } else {
                Vec2F::new(SimFixed::ONE, SimFixed::ZERO)
            }
        };
        let impulse = dir.scale_floor_sat(SimFixed::from_i32(force));
        let mut updated = *victim_core;
        updated.knockback_vel = updated.knockback_vel.add_sat(impulse);
        outcome.entity_mutations.insert(
            victim_core.entity_id,
            EntityRecord {
                core: updated,
                game_ext: victim_ext.to_vec(),
            },
        );
        outcome
    }

    fn on_global_event(
        &self,
        _ctx: &TickContext,
        event_payload: &[u8],
        affected: &[(EntityCore, Vec<u8>)],
        _recorded_rng: u64,
    ) -> ActionOutcome {
        let mut outcome = ActionOutcome::default();
        let Some(force) = decode_force_payload(event_payload) else {
            return outcome;
        };
        let force_fx = SimFixed::from_i32(force);
        for (core, ext) in affected {
            if ext.len() != BOIDS_EXT_LEN {
                continue;
            }
            let dir = if core.position != Vec2F::ZERO {
                normalize_or_zero(core.position)
            } else {
                Vec2F::new(SimFixed::ONE, SimFixed::ZERO)
            };
            let mut updated = *core;
            updated.knockback_vel = updated.knockback_vel.add_sat(dir.scale_floor_sat(force_fx));
            outcome.entity_mutations.insert(
                core.entity_id,
                EntityRecord {
                    core: updated,
                    game_ext: ext.clone(),
                },
            );
        }
        outcome
    }

    fn tick_local_npc(
        &self,
        _ctx: &TickContext,
        npc_core: &EntityCore,
        npc_ext: &[u8],
        neighbors: &[(EntityCore, Vec<u8>)],
        _recorded_rng: u64,
    ) -> (NpcDecision, Vec<u8>) {
        let Some((flock_id, cooldown)) = decode_ext(npc_ext) else {
            return (
                NpcDecision {
                    entity_id: npc_core.entity_id,
                    desired_velocity: npc_core.velocity,
                    facing: npc_core.facing,
                    action_intent_id: None,
                    action_payload: None,
                },
                npc_ext.to_vec(),
            );
        };

        let mut sep = Vec2F::ZERO;
        let mut align_sum = Vec2F::ZERO;
        let mut align_count: i32 = 0;
        let mut coh_sum = Vec2F::ZERO;
        let mut coh_count: i32 = 0;

        // `neighbors` is passed in strictly ascending EntityId order (`DET-02`).
        for (other_core, other_ext) in neighbors {
            if other_core.entity_id == npc_core.entity_id || !other_core.is_active {
                continue;
            }
            let delta = npc_core.position.sub_sat(other_core.position);
            let dist = delta.hypot_floor();
            if dist > SimFixed::ZERO && dist < SEPARATION_RADIUS {
                let push = normalize_or_zero(delta).scale_floor_sat(
                    SEPARATION_RADIUS
                        .sub_sat(dist)
                        .div_trunc_sat(SEPARATION_RADIUS),
                );
                sep = sep.add_sat(push);
            }
            if let Some((other_flock, _)) = decode_ext(other_ext) {
                if other_flock == flock_id {
                    if dist < ALIGNMENT_RADIUS {
                        align_sum = align_sum.add_sat(other_core.velocity);
                        align_count = align_count.saturating_add(1);
                    }
                    if dist < COHESION_RADIUS {
                        coh_sum = coh_sum.add_sat(other_core.position);
                        coh_count = coh_count.saturating_add(1);
                    }
                }
            }
        }

        let align_vec = if align_count > 0 {
            let count_fx = SimFixed::from_i32(align_count);
            Vec2F::new(
                align_sum.x.div_trunc_sat(count_fx),
                align_sum.y.div_trunc_sat(count_fx),
            )
            .sub_sat(npc_core.velocity)
        } else {
            Vec2F::ZERO
        };

        let coh_vec = if coh_count > 0 {
            let count_fx = SimFixed::from_i32(coh_count);
            Vec2F::new(
                coh_sum.x.div_trunc_sat(count_fx),
                coh_sum.y.div_trunc_sat(count_fx),
            )
            .sub_sat(npc_core.position)
        } else {
            Vec2F::ZERO
        };

        let steering = sep
            .scale_floor_sat(SEPARATION_WEIGHT)
            .add_sat(align_vec.scale_floor_sat(ALIGNMENT_WEIGHT))
            .add_sat(coh_vec.scale_floor_sat(COHESION_WEIGHT));

        let next_vel = clamp_magnitude(npc_core.velocity.add_sat(steering), MAX_SPEED);
        let next_cooldown = cooldown.saturating_sub(1);

        (
            NpcDecision {
                entity_id: npc_core.entity_id,
                desired_velocity: next_vel,
                facing: npc_core.facing,
                action_intent_id: None,
                action_payload: None,
            },
            encode_ext(flock_id, next_cooldown).to_vec(),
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
        flock_hint: u16,
    ) -> EntityRecord {
        EntityRecord {
            core: EntityCore {
                entity_id,
                position: spawn_pos,
                velocity: Vec2F::ZERO,
                facing: SimFixed::ZERO,
                knockback_vel: Vec2F::ZERO,
                move_speed: MAX_SPEED,
                weight: SimFixed::ONE,
                time_scale: SimFixed::ONE,
                radius: SimFixed::ZERO,
                last_movement_tick: 0,
                is_active: true,
                movement_class: GhostMovementClass::Normal,
            },
            game_ext: encode_ext(flock_hint, 0).to_vec(),
        }
    }

    fn handle_hard_event(&self, _event: &HardEventRecord) -> Result<(), &'static str> {
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use mesh_arbiter::actor::SpatialActor;
    use mesh_arbiter::ledger::LedgerRecordOutcome;
    use mesh_core::Rect;
    use mesh_wire::{
        ActionProposal, BootConfig, DownstreamPayload, EngineAction, GhostUpdate, LiveConfig,
        MeshInternalEvent, NeighborRegion, OpaqueRelay, ProjectileHandoffMessage,
        ProjectileSnapshot,
    };
    use uuid::Uuid;

    fn cell_rect(x0: i32, y0: i32, x1: i32, y1: i32) -> Rect {
        Rect::new(
            Vec2F::new(SimFixed::from_i32(x0), SimFixed::from_i32(y0)),
            Vec2F::new(SimFixed::from_i32(x1), SimFixed::from_i32(y1)),
        )
    }

    fn make_actor(id: u32, bounds: Rect) -> SpatialActor<BoidsGame> {
        SpatialActor::new(id, BoidsGame, bounds, BootConfig::default(), LiveConfig::default())
    }

    #[test]
    fn validate_pulse_intent_exact_contract() {
        let g = BoidsGame;
        let actor = EntityId(1);
        let ok = encode_pulse_payload(SimFixed::ONE, SimFixed::ZERO, 25);
        assert_eq!(g.validate_game_intent(BOIDS_PULSE_INTENT_ID, &ok, actor), Ok(()));

        // Unknown intent ID
        assert_eq!(
            g.validate_game_intent(0x0101, &ok, actor),
            Err(RejectReason::UnknownIntent)
        );
        // Wrong length
        assert_eq!(
            g.validate_game_intent(BOIDS_PULSE_INTENT_ID, &ok[..19], actor),
            Err(RejectReason::MalformedFrame)
        );
        // Zero direction
        let zero_dir = encode_pulse_payload(SimFixed::ZERO, SimFixed::ZERO, 25);
        assert_eq!(
            g.validate_game_intent(BOIDS_PULSE_INTENT_ID, &zero_dir, actor),
            Err(RejectReason::MalformedFrame)
        );
        // Out-of-range force
        let bad_low = encode_pulse_payload(SimFixed::ONE, SimFixed::ZERO, 0);
        let bad_high = encode_pulse_payload(SimFixed::ONE, SimFixed::ZERO, 101);
        assert_eq!(
            g.validate_game_intent(BOIDS_PULSE_INTENT_ID, &bad_low, actor),
            Err(RejectReason::MalformedFrame)
        );
        assert_eq!(
            g.validate_game_intent(BOIDS_PULSE_INTENT_ID, &bad_high, actor),
            Err(RejectReason::MalformedFrame)
        );
    }

    #[test]
    fn pulse_spawns_projectile_sets_cooldown_and_applies_knockback() {
        let mut actor = make_actor(1, cell_rect(0, 0, 100, 100));
        let shooter = BoidsGame.build_initial_entity(
            EntityId(1),
            Vec2F::new(SimFixed::from_i32(10), SimFixed::from_i32(10)),
            1,
        );
        let target = BoidsGame.build_initial_entity(
            EntityId(2),
            Vec2F::new(SimFixed::from_i32(26), SimFixed::from_i32(10)),
            2,
        );
        actor.spawn_entity(shooter);
        actor.spawn_entity(target);

        let payload = encode_pulse_payload(SimFixed::ONE, SimFixed::ZERO, 40).to_vec();
        let proposal = ActionProposal {
            event_id: Uuid::from_u128(1001),
            entity_id: EntityId(1),
            client_tick: 1,
            data_epoch: 1,
            action: EngineAction::GameIntent {
                intent_id: BOIDS_PULSE_INTENT_ID,
                payload,
            },
        };
        actor.enqueue_proposal(proposal).unwrap();
        let out = actor.tick(42);

        // Action acknowledged
        assert!(out.downstream.iter().any(|d| matches!(
            d,
            DownstreamPayload::ActionAck { event_id, .. } if *event_id == Uuid::from_u128(1001)
        )));
        // Shooter cooldown set to 30 and decremented by 1 in tick_local_npc on the same tick.
        let (_, cd) = decode_ext(&actor.entities[&EntityId(1)].game_ext).unwrap();
        assert_eq!(cd, PULSE_COOLDOWN_BASE - 1);
        // Target received knockback from the pulse projectile hit and projectile detonated.
        assert!(actor.projectiles.is_empty());
        assert_eq!(
            actor.entities[&EntityId(2)].core.knockback_vel.x,
            SimFixed::from_i32(40)
        );
        // On the next tick, Step 7 integrates the knockback impulse into position.
        actor.tick(43);
        assert!(actor.entities[&EntityId(2)].core.position.x > SimFixed::from_i32(26));
    }

    #[test]
    fn internal_relay_knockback_deduplicated_by_ledger() {
        let mut actor = make_actor(2, cell_rect(0, 0, 100, 100));
        let e = BoidsGame.build_initial_entity(
            EntityId(10),
            Vec2F::new(SimFixed::from_i32(50), SimFixed::from_i32(50)),
            1,
        );
        actor.spawn_entity(e);

        let relay = OpaqueRelay {
            target_arbiter_id: 2,
            event_id: Uuid::from_u128(0xABCD),
            payload: 20_i32.to_le_bytes().to_vec(),
        };
        actor
            .enqueue_internal(MeshInternalEvent::OpaqueRelay {
                relay: relay.clone(),
            })
            .unwrap();
        actor
            .enqueue_internal(MeshInternalEvent::OpaqueRelay { relay })
            .unwrap();
        actor.tick(0);

        let moved_x = actor.entities[&EntityId(10)].core.position.x;
        let expected_after_once = SimFixed::from_i32(50).add_sat(
            SimFixed::from_i32(20)
                .mul_floor_sat(SimFixed::from_raw(3_650_722_202)),
        );
        assert_eq!(moved_x, expected_after_once);
    }

    #[test]
    fn deterministic_replay_bit_identical_across_two_actors() {
        fn run_sim() -> (Vec<EntityRecord>, Vec<ProjectileActor>, SimFixed, u64) {
            let mut actor = make_actor(1, cell_rect(-50, -50, 50, 50));
            for i in 1..=6_u64 {
                let mut rec = BoidsGame.build_initial_entity(
                    EntityId(i),
                    Vec2F::new(
                        SimFixed::from_i32((i as i32) * 2),
                        SimFixed::from_i32((i as i32) - 3),
                    ),
                    (i % 2) as u16,
                );
                rec.core.velocity = Vec2F::new(SimFixed::ONE, SimFixed::from_raw(1_i64 << 31));
                actor.spawn_entity(rec);
            }

            for t in 1..=25_u64 {
                if t == 3 {
                    let payload =
                        encode_pulse_payload(SimFixed::ONE, SimFixed::ZERO, 30).to_vec();
                    let _ = actor.enqueue_proposal(ActionProposal {
                        event_id: Uuid::from_u128(9000 + t as u128),
                        entity_id: EntityId(1),
                        client_tick: t,
                        data_epoch: 1,
                        action: EngineAction::GameIntent {
                            intent_id: BOIDS_PULSE_INTENT_ID,
                            payload,
                        },
                    });
                }
                if t == 5 {
                    let _ = actor.enqueue_proposal(ActionProposal {
                        event_id: Uuid::from_u128(9100 + t as u128),
                        entity_id: EntityId(2),
                        client_tick: t,
                        data_epoch: 1,
                        action: EngineAction::Movement {
                            move_dir_x: SimFixed::ZERO,
                            move_dir_y: SimFixed::ONE,
                            client_seq: 1,
                        },
                    });
                }
                let _ = actor.tick(0xDEAD_BEEF_u64.wrapping_add(t));
            }
            (
                actor.entities.into_values().collect(),
                actor.projectiles.into_values().collect(),
                actor.dilation_factor,
                actor.current_tick,
            )
        }

        let run_a = run_sim();
        let run_b = run_sim();
        assert_eq!(run_a, run_b);
    }

    #[test]
    fn projectile_handoff_replay_and_crash_purges() {
        let mut sender = make_actor(1, cell_rect(0, 0, 20, 20));
        let mut receiver = make_actor(2, cell_rect(20, 0, 40, 20));
        sender.neighbors.insert(
            2,
            NeighborRegion {
                arbiter_id: 2,
                bounds: cell_rect(20, 0, 40, 20),
                udp_endpoint: "127.0.0.1:9002".to_string(),
                tcp_endpoint: "127.0.0.1:9102".to_string(),
                dilation_factor: SimFixed::ONE,
            },
        );

        let proj = ProjectileActor {
            projectile_id: EntityId(77),
            owner_id: EntityId(1),
            position: Vec2F::new(SimFixed::from_i32(18), SimFixed::from_i32(10)),
            velocity: Vec2F::new(SimFixed::from_i32(4), SimFixed::ZERO),
            collision: CollisionGeometry::Circle {
                radius: PULSE_RADIUS,
            },
            homing_target: None,
            pierce_remaining: 0,
            fuse_remaining_ticks: 0,
            ttl_ticks: 100,
            origin_arbiter_id: 1,
            data_epoch: 1,
            game_payload: 15_i32.to_le_bytes().to_vec(),
        };
        sender.projectiles.insert(proj.projectile_id, proj.clone());
        let out_s = sender.tick(0);

        let prep = out_s
            .outgoing_mesh
            .iter()
            .find_map(|(dst, ev)| match ev {
                MeshInternalEvent::ProjectileHandoff {
                    msg:
                        msg @ ProjectileHandoffMessage::Prepare { .. },
                } if *dst == 2 => Some(msg.clone()),
                _ => None,
            })
            .expect("sender must emit Prepare on border crossing");

        // Replay Prepare twice; receiver must stage only one shadow.
        receiver
            .enqueue_internal(MeshInternalEvent::ProjectileHandoff { msg: prep.clone() })
            .unwrap();
        receiver
            .enqueue_internal(MeshInternalEvent::ProjectileHandoff { msg: prep })
            .unwrap();
        let out_r = receiver.tick(0);
        assert_eq!(receiver.pending_handoffs.len(), 1);
        assert!(receiver.projectiles.is_empty());

        let ack = out_r
            .outgoing_mesh
            .iter()
            .find_map(|(_, ev)| match ev {
                MeshInternalEvent::ProjectileHandoff {
                    msg: msg @ ProjectileHandoffMessage::Ack { accepted: true, .. },
                } => Some(msg.clone()),
                _ => None,
            })
            .expect("receiver must Ack once");

        sender
            .enqueue_internal(MeshInternalEvent::ProjectileHandoff { msg: ack })
            .unwrap();
        let out_s2 = sender.tick(0);
        assert!(sender.projectiles.is_empty());

        let commit = out_s2
            .outgoing_mesh
            .iter()
            .find_map(|(_, ev)| match ev {
                MeshInternalEvent::ProjectileHandoff {
                    msg: msg @ ProjectileHandoffMessage::Commit { .. },
                } => Some(msg.clone()),
                _ => None,
            })
            .expect("sender must emit Commit");

        receiver
            .enqueue_internal(MeshInternalEvent::ProjectileHandoff { msg: commit })
            .unwrap();
        receiver.tick(0);
        assert_eq!(receiver.projectiles.len(), 1);
        assert!(receiver.pending_handoffs.is_empty());

        // Scenario R & I: purge shadows and ghosts from dead arbiter.
        let dead_handoff = Uuid::from_u128(0xDEAD1);
        receiver.pending_handoffs.insert(
            dead_handoff,
            ProjectileSnapshot {
                actor: proj,
                source_arbiter_id: 9,
                target_arbiter_id: 2,
                handoff_tick: receiver.current_tick,
            },
        );
        receiver
            .enqueue_internal(MeshInternalEvent::GhostUpdate {
                update: GhostUpdate {
                    entity_id: EntityId(999),
                    source_arbiter_id: 9,
                    source_tick: receiver.current_tick,
                    position: Vec2F::ZERO,
                    velocity: Vec2F::ZERO,
                    movement_class: GhostMovementClass::Normal,
                    is_keyframe: true,
                },
            })
            .unwrap();
        receiver.tick(0);
        assert_eq!(receiver.ghosts.len(), 1);
        receiver.purge_ghosts_from_arbiter(9);
        receiver.purge_pending_handoffs_from(9);
        assert!(receiver.ghosts.is_empty());
        assert!(receiver.pending_handoffs.is_empty());
    }

    #[test]
    fn merge_snapshot_unions_ledger_and_preserves_saturation() {
        let boot = BootConfig {
            idempotency_bucket_capacity: 2,
            ..Default::default()
        };
        let mut winner = SpatialActor::new(
            1,
            BoidsGame,
            cell_rect(0, 0, 20, 20),
            boot,
            LiveConfig::default(),
        );
        let mut loser = SpatialActor::new(
            2,
            BoidsGame,
            cell_rect(20, 0, 40, 20),
            boot,
            LiveConfig::default(),
        );
        winner.tick(0);
        loser.tick(0);
        assert_eq!(
            winner
                .ledger
                .try_record(1, 1, Uuid::from_u128(1), 100),
            LedgerRecordOutcome::Inserted
        );
        assert_eq!(
            loser.ledger.try_record(1, 1, Uuid::from_u128(2), 200),
            LedgerRecordOutcome::Inserted
        );
        assert_eq!(
            loser.ledger.try_record(1, 1, Uuid::from_u128(3), 300),
            LedgerRecordOutcome::Inserted
        );

        let snap = loser.snapshot_for_merge(Uuid::from_u128(55), 1, cell_rect(0, 0, 40, 20));
        winner.apply_merge_snapshot(snap);

        // Union of 3 keys into cap=2 latches saturated_fail_closed -> unseen key must Overflow.
        assert_eq!(
            winner.ledger.try_record(1, 1, Uuid::from_u128(4), 400),
            LedgerRecordOutcome::Overflow
        );
        // Existing key still returns Duplicate.
        assert_eq!(
            winner.ledger.try_record(1, 1, Uuid::from_u128(1), 100),
            LedgerRecordOutcome::Duplicate
        );
    }
}
