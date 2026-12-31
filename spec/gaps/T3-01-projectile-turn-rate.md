# GAP(T3-01): Homing Projectile Turn-Rate Cap

- **Scope:** Engine (`spec/engine/spatial-arbiter/projectiles.md`)
- **Blocking Boids Benchmark?** No (Boids uses non-homing linear projectiles)
- **Legacy Source:** `docs/6-spec-drafts/tier-3-subsystems/01-projectile-simulation.md`

## Open Questions

1. **Deterministic Turn-Rate Formula:** Exact Q32.32 fixed-point angular clamping (sin/cos lookup table vs. vector slerp/projection clamp) for `ProjectileActor` when `homing_target` is `Some(...)` so steering cannot snap 180 degrees in a single tick.
2. **Configuration Placement:** Whether `max_turn_rate_rad_per_tick` lives on `ProjectileActor` (engine schema) or inside plugin-computed steering callbacks.

## Already Locked in Normative Spec

- Linear Euler integration (`pos += vel * step_dilation`), cross-boundary blend dilation, per-target `pierce_remaining` decrement in ascending `EntityId` order, and detonation triggers (collision exhaustion, `fuse_remaining_ticks == 0`, or `ttl_ticks == 0`).
