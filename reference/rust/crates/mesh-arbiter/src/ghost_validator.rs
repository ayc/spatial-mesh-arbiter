#![forbid(unsafe_code)]

//! Ghost movement classification & lag-gap anomaly validation (`T3-02` resolution,
//! `spec/engine/spatial-arbiter/ghosts.md`).

use mesh_core::{SimFixed, Vec2F};

pub const MAX_GHOST_GAP_TICKS: u64 = 15;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum GhostClass {
    Normal,
    HighSpeed,
    Teleport,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum GhostValidationOutcome {
    AcceptHealthy,
    AcceptSnap,
    DegradeGhost,
}

pub fn classify_ghost_movement(
    delta: Vec2F,
    velocity: Vec2F,
    discrete_teleport: bool,
    high_speed_threshold: SimFixed,
    teleport_distance: SimFixed,
) -> GhostClass {
    if discrete_teleport || delta.hypot_floor() > teleport_distance {
        return GhostClass::Teleport;
    }
    if velocity.hypot_floor() > high_speed_threshold {
        return GhostClass::HighSpeed;
    }
    GhostClass::Normal
}

#[allow(clippy::too_many_arguments)]
pub fn validate_ghost_update(
    last_pos: Vec2F,
    last_vel: Vec2F,
    last_tick: u64,
    new_pos: Vec2F,
    source_tick: u64,
    movement_class: GhostClass,
    anomaly_margin: SimFixed,
) -> GhostValidationOutcome {
    if movement_class == GhostClass::Teleport {
        return GhostValidationOutcome::AcceptSnap;
    }
    let dt_ticks = source_tick
        .saturating_sub(last_tick)
        .clamp(1, MAX_GHOST_GAP_TICKS);
    let margin = match movement_class {
        GhostClass::HighSpeed => anomaly_margin.add_sat(anomaly_margin),
        GhostClass::Normal | GhostClass::Teleport => anomaly_margin,
    };
    let step_per_tick = last_vel.hypot_floor().div_trunc_sat(SimFixed::from_i32(60));
    let expected_max = step_per_tick
        .mul_floor_sat(SimFixed::from_i32(dt_ticks as i32))
        .add_sat(margin);
    let disp = new_pos.sub_sat(last_pos).hypot_floor();
    if disp <= expected_max {
        GhostValidationOutcome::AcceptHealthy
    } else {
        GhostValidationOutcome::DegradeGhost
    }
}
