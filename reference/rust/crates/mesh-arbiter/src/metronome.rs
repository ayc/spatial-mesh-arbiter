#![forbid(unsafe_code)]

//! Pure deterministic Metronome slew controller (`spec/engine/spatial-arbiter/metronome.md`).

pub const MAX_SLEW_US_PER_FRAME: i64 = 50;
pub const MAX_ABS_OFFSET_US: i64 = 1000;
pub const OUTLIER_THRESHOLD_TICKS: i64 = 300;
pub const HEARTBEAT_DECAY_TICKS: u64 = 180;
pub const HEARTBEAT_DEGRADED_TICKS: u64 = 600;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct MetronomeStepOutcome {
    pub next_offset_us: i64,
    pub ignored_outlier: bool,
    pub degraded_warning: bool,
}

pub fn metronome_step(
    local_tick: u64,
    controller_tick: Option<u64>,
    current_offset_us: i64,
    ticks_since_heartbeat: u64,
) -> MetronomeStepOutcome {
    let degraded_warning = ticks_since_heartbeat >= HEARTBEAT_DEGRADED_TICKS;
    let mut ignored_outlier = false;
    let desired = match controller_tick {
        None => {
            if ticks_since_heartbeat >= HEARTBEAT_DECAY_TICKS {
                0
            } else {
                current_offset_us
            }
        }
        Some(ctrl) => {
            let diff = (ctrl as i128 - local_tick as i128) as i64;
            if diff.abs() > OUTLIER_THRESHOLD_TICKS {
                ignored_outlier = true;
                current_offset_us
            } else {
                diff.saturating_mul(200)
                    .clamp(-MAX_ABS_OFFSET_US, MAX_ABS_OFFSET_US)
            }
        }
    };
    let delta = (desired - current_offset_us).clamp(-MAX_SLEW_US_PER_FRAME, MAX_SLEW_US_PER_FRAME);
    let next_offset_us = (current_offset_us + delta).clamp(-MAX_ABS_OFFSET_US, MAX_ABS_OFFSET_US);
    MetronomeStepOutcome {
        next_offset_us,
        ignored_outlier,
        degraded_warning,
    }
}
