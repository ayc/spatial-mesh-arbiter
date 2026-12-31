# GAP(T1-02): ARPG Ability Distance Falloff Formula

- **Scope:** ARPG Template (`spec/templates/arpg/` — combat resolution)
- **Blocking Boids Benchmark?** No (`boids-benchmark` uses flat-damage linear projectiles)
- **Legacy Source:** `docs/6-spec-drafts/tier-1-combat/02-distance-falloff-formula.md`

## Open Questions

1. **Falloff Curve Formula:** Exact `q32_32` definition of `calculate_falloff(distance)` (linear, inverse-square, step function, or per-ability curve tag).
2. **Normalization Reference & Floor:** Whether `distance` normalizes against ability `max_range` or collision geometry radius, and what minimum damage floor (e.g., `"0.2"`) applies at the outer edge.
3. **Applicability & Scope:** Whether falloff applies only to AoE geometries or also to single-target ranged hits, and whether it scales only `base_damage` or the entire post-conditional multiplier.

## Already Locked in Normative Spec

- Deterministic `q32_32` distance, `fx_hypot_floor`, and collision geometry overlaps are locked in `spec/decisions/0001-deterministic-fixed-point-math.md` and `spec/engine/spatial-arbiter/kinematics-collision.md`.
