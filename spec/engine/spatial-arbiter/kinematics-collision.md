# Kinematics, Static Collision & Line-of-Sight

- **Status:** Normative
- **Invariants:** `DET-01`, `DET-02`, `DET-03`, `DET-04`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`Vec2F` / `Rect` / `CollisionGeometry`](../../schemas/engine/primitives.yaml), [`LiveConfig`](../../schemas/engine/config.yaml), [`EntityCore`](../../schemas/engine/entity_core.yaml)
- **Related Specs:** [`tick-loop.md`](tick-loop.md), [`kinematic-dilation.md`](kinematic-dilation.md), [`projectiles.md`](projectiles.md), [`ghosts.md`](ghosts.md)

---

## 1. Scope & Determinism Rules

This document defines the pure Q32.32 kinematics, static obstacle collision, line-of-sight (LOS), mass-weighted soft separation, and `CollisionGeometry` overlap rules executed in Step 7 of [`tick-loop.md`](tick-loop.md).

- Every computation uses exact `ADR-0001` operators from [`spec/invariants.md`](../../invariants.md) §6 (`fx_add_sat`, `fx_sub_sat`, `fx_mul_floor_sat`, `fx_div_trunc_sat`, `fx_clamp`, `fx_sqrt_floor`, `fx_hypot_floor`). Floating-point types are forbidden (`DET-01`).
- **Canonical Units:** All positions and distances are in **meters** (`q32_32`); all velocities (`EntityCore.velocity`, `EntityCore.knockback_vel`, `EntityCore.move_speed`, `ProjectileActor.velocity`) are in **meters/second** (`q32_32`); all angles (`EntityCore.facing`, `CollisionGeometry::Box.rotation`) are in **radians** (`q32_32` in `[-pi, pi]`, with `PI_Q32_32 = 13493037705`). Per-tick integration divides velocity displacement by exact integer `TICK_HZ = 60` (`fx_from_i32(60)`).
- Authoritative entity iteration MUST run in strictly ascending `EntityId` order (`DET-02`).
- Static obstacle maps are immutable between Data Epochs and queried through point or segment operations whose results depend only on geometry, never hash iteration order.

---

## 2. Per-Entity Kinematics Integration

For each authoritative entity in ascending `EntityId` order where `core.is_active == true`, compute its subjective time multiplier from [`kinematic-dilation.md`](kinematic-dilation.md) — using the **canonical `(low_arbiter_id -> high_arbiter_id)` `compute_blend_dilation`** when within `cross_boundary_blend_width_meters` of a neighbor seam so Arbiter integration/validation matches Edge prediction bit-for-bit:

```text
step_dilation = blended_dilation_if_in_seam_band_else(dilation_factor)
effective_time = fx_mul_floor_sat(step_dilation, entity.core.time_scale)
```

### 2.1 Velocity Integration (Euler Step)

Player-controlled entities validate proposed positions during Step 5 (movement drain, [`tick-loop.md`](tick-loop.md) §3). Autonomous / engine-driven entities (NPCs, kinematic actors) integrate their authoritative velocity during Step 7:

```text
const TICK_HZ_Q32: q32_32 = fx_from_i32(60)
step = Vec2F(
    x = fx_div_trunc_sat(fx_mul_floor_sat(entity.core.velocity.x, effective_time), TICK_HZ_Q32),
    y = fx_div_trunc_sat(fx_mul_floor_sat(entity.core.velocity.y, effective_time), TICK_HZ_Q32),
)
candidate = Vec2F(
    x = fx_add_sat(entity.core.position.x, step.x),
    y = fx_add_sat(entity.core.position.y, step.y),
)
if not static_grid.is_colliding(candidate):
    entity.core.position = candidate
else:
    entity.core.velocity = Vec2F(0, 0)   // Hard wall rejection; no server-side wall sliding.
```

### 2.2 Movement Validation Against `move_speed`

When validating an accepted `EngineAction::Movement` proposal in Step 5, the Arbiter enforces:

1. `dt_ticks = min(u64_sub_sat(current_tick, entity.core.last_movement_tick), 15)` (bounded by `MAX_GHOST_GAP_TICKS` to prevent lag-burst teleportation) and `effective_time = fx_mul_floor_sat(step_dilation, entity.core.time_scale)` (using the exact same canonical `(low_arbiter_id -> high_arbiter_id)` `compute_blend_dilation` across seams as Edge prediction, [`../edge-node/prediction-rollback.md`](../edge-node/prediction-rollback.md) §4).
2. `step_time = fx_mul_floor_sat(effective_time, fx_from_i32(dt_ticks))` and `max_disp = fx_add_sat(fx_div_trunc_sat(fx_mul_floor_sat(entity.core.move_speed, step_time), TICK_HZ_Q32), live_config.ghost_anomaly_margin)` (scaling speed allowance smoothly by KiDi `effective_time` so dilated actors cannot outrun simulated time).
3. If `fx_hypot_floor(delta.x, delta.y) <= max_disp` and `not static_grid.is_colliding(new_pos)`, update `position`, `velocity`, `facing`, and `last_movement_tick`.
4. Otherwise, reject the illegal step silently and rely on the next downstream `DownstreamPayload::EntityDelta` (carrying `server_tick` and `last_acked_client_seq`) to snap the client back to the authoritative position.

### 2.3 Knockback Integration & Decay

`EntityCore.knockback_vel` (in meters/second) decays and displaces in dilated subjective time using `r = live_config.knockback_retention` (default `"0.85"`, raw `3650722202`, per [`config.yaml`](../../schemas/engine/config.yaml)):

```text
if entity.core.knockback_vel != Vec2F(0, 0):
    // Exponential/linear Q32.32 decay scaled by effective_time:
    //   decay_keep = 1.0 - (1.0 - r) * effective_time
    r = live_config.knockback_retention
    loss = fx_mul_floor_sat(fx_sub_sat(fx_from_i32(1), r), effective_time)
    decay_keep = fx_clamp(fx_sub_sat(fx_from_i32(1), loss), 0, fx_from_i32(1))

    entity.core.knockback_vel = Vec2F(
        x = fx_mul_floor_sat(entity.core.knockback_vel.x, decay_keep),
        y = fx_mul_floor_sat(entity.core.knockback_vel.y, decay_keep),
    )

    kb_step = Vec2F(
        x = fx_div_trunc_sat(fx_mul_floor_sat(entity.core.knockback_vel.x, effective_time), TICK_HZ_Q32),
        y = fx_div_trunc_sat(fx_mul_floor_sat(entity.core.knockback_vel.y, effective_time), TICK_HZ_Q32),
    )
    candidate = Vec2F(
        x = fx_add_sat(entity.core.position.x, kb_step.x),
        y = fx_add_sat(entity.core.position.y, kb_step.y),
    )
    if not static_grid.is_colliding(candidate):
        entity.core.position = candidate
    else:
        entity.core.knockback_vel = Vec2F(0, 0)

    // Zero residual micro-velocity below epsilon ("0.01" = 42949673 raw q32_32).
    if fx_hypot_floor(entity.core.knockback_vel.x, entity.core.knockback_vel.y) < 42949673:
        entity.core.knockback_vel = Vec2F(0, 0)
```

---

## 3. Static Geometry Grid (`static_grid`) & Line-of-Sight

`static_grid` is a uniform 2D grid (default cell size `"2.0"` meters) storing static axis-aligned bounding boxes (`Rect` obstacles, min-inclusive, max-exclusive) loaded from the active `data_epoch` map asset outside `tick()` (`NO-IO-01`), **unioned at query time with active `dynamic_obstacles` (`DynamicObstacle`, `max_len: 64` per Arbiter, `MEM-01`) whose `instance_id` matches the querying entity/actor (`ADR-0008` `P-08`/`P-56`)**. Zero secondary R-Tree is allocated.

| Query | Signature | Normative Semantics |
| :--- | :--- | :--- |
| Point check | `is_colliding(pos: Vec2F, instance_id: u32) -> bool` | Returns `true` if `pos` lies inside any static obstacle `Rect` or active `DynamicObstacle` with matching `instance_id`. |
| Swept segment | `query_segment_aabb(a: Vec2F, b: Vec2F, instance_id: u32) -> vec<Rect>` | Traverses all grid cells intersected by segment `[a, b]` using fixed-point slab/DDA traversal unioned with matching-`instance_id` `dynamic_obstacles`, returning unique intersecting obstacle `Rect` entries in deterministic order. |
| Line-of-sight | `has_line_of_sight(a: Vec2F, b: Vec2F, instance_id: u32) -> bool` | Returns `true` iff `query_segment_aabb(a, b, instance_id)` contains no blocking `Rect` whose segment slab parameter `t` lies in `[0, 1.0]`. |

Active `dynamic_obstacles` are bounded by `MAX_DYNAMIC_OBSTACLES_PER_ARBITER = 64` (`MEM-01`, explicit reject/fail-closed when full), decrement `ttl_ticks` at fixed 60Hz in strictly ascending `obstacle_id` order (`DET-02`/`DET-04`), sync border-overlapping entries to neighbors via `MeshInternalEvent::DynamicObstacleDelta`, migrate across Split/Merge snapshots, and follow total-loss semantics on Arbiter crash ([`ADR-0005`](../../decisions/0005-v1-arbiter-crash-model.md)).

### 3.1 Deterministic Segment–AABB Slab Test (Exact Integer Rational)

For segment `P(t) = a + t * d` (`d = b - a`, `0 <= t <= 1`) and half-open obstacle `Rect(min, max)` (`min.x <= x < max.x`, `min.y <= y < max.y`), implementations MUST evaluate slab intersection using **exact integer rationals** `(num, den)` with `den > 0` (zero floating point, zero premature Q32.32 division truncation that could miss exact inclusive corner touches such as `t = 1/3`):

- Initialize `[t_enter, t_exit] = [0/1, 1/1]` with `enter_excl = false`, `exit_excl = false`.
- On each axis `k ∈ {x, y}`:
  - If `d_k == 0`: reject immediately if `a_k < min_k` or `a_k >= max_k` (strictly max-exclusive).
  - If `d_k > 0`: `ax_enter = (min_k - a_k, d_k, excl = false)`, `ax_exit = (max_k - a_k, d_k, excl = true)`.
  - If `d_k < 0`: `ax_enter = (a_k - max_k, -d_k, excl = true)`, `ax_exit = (a_k - min_k, -d_k, excl = false)`.
  - Compare rationals `(n1, d1)` vs `(n2, d2)` via exact integer cross-multiplication `n1 * d2` vs `n2 * d1` (`i128` for standard world bounds, widening to big-integer arithmetic if coordinates exceed `2^30` m).
  - Narrow `t_enter = max(t_enter, ax_enter)` (on exact tie, `enter_excl = enter_excl or ax_enter.excl`).
  - Narrow `t_exit = min(t_exit, ax_exit)` (on exact tie, `exit_excl = exit_excl or ax_exit.excl`).
- After both axes, compute `cmp = t_enter.num * t_exit.den - t_exit.num * t_enter.den`:
  - `cmp < 0`: non-empty interior overlap → **intersects (`true`)**.
  - `cmp == 0`: single-point touch → intersects iff **`not enter_excl and not exit_excl`** (inclusive `min` corner touch returns `true`; any touch involving an exclusive `max.x` or `max.y` boundary returns `false`).
  - `cmp > 0`: disjoint → **`false`**.
- **LOS scope:** Other entities do **not** block LOS in the engine; LOS checks test `static_grid` unioned with active `dynamic_obstacles` matching `instance_id` via `query_segment_aabb(a, b, instance_id)` (`ADR-0008` `P-08`/`P-56`). This eliminates any need for a separate entity-LOS acceleration structure.

### 3.2 Intentional Hard Wall Rejection

The engine never implements server-side wall sliding. Clients smooth movement along walls locally; Arbiters strictly validate position legality and reject illegal positions. Autonomous NPCs halt velocity on static collision and pick a new direction on their next scheduled decision tick.

---

## 4. Mass-Weighted Soft Separation Steering

To prevent entities from stacking onto a single coordinate (which would defeat R-Tree splitting), the Arbiter applies incompressible soft-collision push-out after Euler and knockback integration.

Parameters from [`LiveConfig`](../../schemas/engine/config.yaml):
- `separation_radius` (`q32_32`, default `"1.5"` m)
- `max_push_per_tick` (`q32_32`, default `"0.3"` m)

```text
function apply_soft_separation(entities_asc, static_grid, live_config, dilation_factor):
    pushes = ordered_map<EntityId, Vec2F>()
    eps = 4294967   // "0.001" raw q32_32 avoiding division by zero

    for (id_a, a) in entities_asc:
        if not a.core.is_active: continue
        accum = Vec2F(0, 0)
        w_a = max(a.core.weight, 4294967)   // Clamp minimum weight > 0

        for (id_b, b) in entities_asc:
            if id_a == id_b or not b.core.is_active or a.core.instance_id != b.core.instance_id: continue
            dx = fx_sub_sat(a.core.position.x, b.core.position.x)
            dy = fx_sub_sat(a.core.position.y, b.core.position.y)
            dist = fx_hypot_floor(dx, dy)

            if dist < live_config.separation_radius:
                w_b = max(b.core.weight, 4294967)
                mass_ratio = fx_div_trunc_sat(w_b, fx_add_sat(w_a, w_b))
                if dist <= eps:
                    // Deterministic coincident tie-break (DET-03): push along X by EntityId order.
                    prox = fx_from_i32(1)
                    nx = if id_a > id_b: fx_from_i32(1) else: fx_from_i32(-1)
                    ny = 0
                else:
                    // Proximity factor in (0, 1]: stronger push as distance shrinks.
                    prox = fx_div_trunc_sat(
                        fx_sub_sat(live_config.separation_radius, dist),
                        live_config.separation_radius,
                    )
                    nx = fx_div_trunc_sat(dx, dist)
                    ny = fx_div_trunc_sat(dy, dist)
                strength = fx_mul_floor_sat(prox, mass_ratio)
                accum.x = fx_add_sat(accum.x, fx_mul_floor_sat(nx, strength))
                accum.y = fx_add_sat(accum.y, fx_mul_floor_sat(ny, strength))

        if accum != Vec2F(0, 0):
            dilated_max = fx_mul_floor_sat(live_config.max_push_per_tick, dilation_factor)
            mag = fx_hypot_floor(accum.x, accum.y)
            if mag > dilated_max:
                scale = fx_div_trunc_sat(dilated_max, mag)
                accum.x = fx_mul_floor_sat(accum.x, scale)
                accum.y = fx_mul_floor_sat(accum.y, scale)
            pushes[id_a] = accum

    for (id_a, push) in pushes.items_ascending():   // DET-02
        candidate = Vec2F(
            x = fx_add_sat(entities[id_a].core.position.x, push.x),
            y = fx_add_sat(entities[id_a].core.position.y, push.y),
        )
        if not static_grid.is_colliding(candidate):
            entities[id_a].core.position = candidate
```

- **Two-phase commit:** Push vectors are computed into `pushes` before mutating any entity coordinate, ensuring pair order cannot introduce positional bias.
- **Equal weights:** When `w_a == w_b`, `mass_ratio == 0.5` (`2147483648`).
- **Coincident entities (`dist <= eps`):** Implementations **MUST** apply the canonical deterministic tie-break along the X-axis with `prox = 1.0` (`fx_from_i32(1)`): `nx = +1.0` (`4294967296`) when `id_a > id_b`, `nx = -1.0` (`-4294967296`) when `id_a < id_b`, and `ny = 0`, weighted by `mass_ratio = w_b / (w_a + w_b)` and clamped by `dilated_max`. Zero entropy is drawn (`DET-03`).

---

## 5. `CollisionGeometry` Overlap & Deterministic Trig Rules

Canonical Q32.32 trigonometry (`fx_cos_rad`, `fx_sin_rad`) uses range reduction of `theta` into `[0, TWO_PI_Q32)` (`PI_Q32 = 13493037705`, `HALF_PI_Q32 = 6746518852`, `TWO_PI_Q32 = 26986075409`) and dedicated 4-term fixed-point Taylor polynomials on `u ∈ [0, HALF_PI_Q32]` evaluated with `fx_mul_floor_sat` and exact `fx_div_trunc_sat`:

- Exact Q32.32 power multiplication schedule (MUST be evaluated in this exact grouping to guarantee bit-identical ULP rounding across all languages, `DET-01`):
  - `u2 = fx_mul_floor_sat(u, u)`
  - `u3 = fx_mul_floor_sat(u2, u)`
  - `u4 = fx_mul_floor_sat(u2, u2)`
  - `u5 = fx_mul_floor_sat(u4, u)`
  - `u6 = fx_mul_floor_sat(u4, u2)`
  - `u7 = fx_mul_floor_sat(u4, u3)`
- `cos_q1(u) = clamp(1 - fx_div_trunc_sat(u2, fx_from_i32(2)) + fx_div_trunc_sat(u4, fx_from_i32(24)) - fx_div_trunc_sat(u6, fx_from_i32(720)), -1.0, 1.0)` (using `fx_sub_sat`/`fx_add_sat` left-to-right; `fx_cos_rad(0) == 1.0` bit-exact).
  - Quadrant map on `r = theta mod TWO_PI_Q32`: `[0, pi/2] -> +cos_q1(r)`, `(pi/2, pi] -> -cos_q1(pi - r)`, `(pi, 3pi/2] -> -cos_q1(r - pi)`, `(3pi/2, 2pi) -> +cos_q1(2pi - r)`.
- `sin_q1(u) = clamp(u - fx_div_trunc_sat(u3, fx_from_i32(6)) + fx_div_trunc_sat(u5, fx_from_i32(120)) - fx_div_trunc_sat(u7, fx_from_i32(5040)), -1.0, 1.0)` (using `fx_sub_sat`/`fx_add_sat` left-to-right; `fx_sin_rad(0) == 0` and `fx_sin_rad(pi) == 0` bit-exact).
  - Quadrant map on `r = theta mod TWO_PI_Q32`: `[0, pi/2] -> +sin_q1(r)`, `(pi/2, pi] -> +sin_q1(pi - r)`, `(pi, 3pi/2] -> -sin_q1(r - pi)`, `(3pi/2, 2pi) -> -sin_q1(2pi - r)`.
- `deg_to_rad(deg) = fx_div_trunc_sat(fx_mul_floor_sat(deg, PI_Q32), fx_from_i32(180))`.

Every projectile and zone hit check evaluates `CollisionGeometry` from [`spec/schemas/engine/primitives.yaml`](../../schemas/engine/primitives.yaml) centered at `origin: Vec2F` against `target_pos: Vec2F` with optional tolerance `tol: q32_32 >= 0` (typically `0` for strict queries or `live_config.ghost_anomaly_margin` for jitter-tolerant impact validation):

| Variant | Fields | Inclusion Predicate (Q32.32) |
| :--- | :--- | :--- |
| **`Circle`** (`0`) | `radius` | `fx_hypot_floor(target.x - origin.x, target.y - origin.y) <= fx_add_sat(radius, tol)` |
| **`Cone`** (`1`) | `radius`, `angle_degrees`, `direction` | `dist <= fx_add_sat(radius, tol)` **AND** `(dot(rel_unit, dir_unit) >= fx_cos_rad(deg_to_rad(angle_degrees / 2)))`. Zero-length `rel` (`dist == 0`) inside `tol` counts as inside. |
| **`Box`** (`2`) | `width`, `length`, `rotation` | Rotate `rel = target - origin` by `-rotation` (radians) using `c = fx_cos_rad(rotation)` and `s = fx_sin_rad(rotation)`: `local_x = rel.x*c + rel.y*s`, `local_y = -rel.x*s + rel.y*c`. Inside iff `abs(local_x) <= fx_add_sat(width / 2, tol)` **AND** `abs(local_y) <= fx_add_sat(length / 2, tol)`. |

When checking an entity with non-zero `EntityCore.radius`, callers pass `effective_tol = fx_add_sat(tol, target.core.radius)`. For **swept** `CollisionGeometry::Box` queries along `[p0, p1]`, transform `rel0 = target - p0` and `rel1 = target - p1` independently by `-rotation` using `c = fx_cos_rad(rotation)` and `s = fx_sin_rad(rotation)` (`lx0 = fx_add_sat(fx_mul_floor_sat(rx0, c), fx_mul_floor_sat(ry0, s))`, `ly0 = fx_add_sat(fx_mul_floor_sat(-rx0, s), fx_mul_floor_sat(ry0, c))`, and identically `(rx1, ry1) -> (lx1, ly1)`) — never subtracting `seg` in local frame, guaranteeing 1-bit parity with `oracle.py` `swept_box_overlaps_point` — and apply the exact integer-rational closed slab test (§3.1, inclusive on both `min` and `max`) against `[-half_w, +half_w] x [-half_l, +half_l]` (zero corner tunneling). For **swept** `CollisionGeometry::Cone`, the normative specification is deterministic fixed-step sub-sampling with step `<= min(0.0625 m, radius / 16)` (not analytic continuous zero-tunneling; [`projectiles.md`](projectiles.md) §2.3).
