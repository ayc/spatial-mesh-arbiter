# Kinematic Dilation (KiDi)

- **Status:** Normative (Phase 1 Pilot)
- **Migrates:** `docs/1-architecture/06-kinematic-dilation.md`
- **Invariants:** `DET-01`, `DET-03`, `DET-04`, `BOUND-01`
- **Referenced Schemas:** [`DilationConfig`](../../schemas/engine/config.yaml), [`Vec2F` / `Rect`](../../schemas/engine/primitives.yaml)
- **Golden Vectors:** [`conformance/vectors/dilation_curve.json`](../../../conformance/vectors/dilation_curve.json)

---

## 1. Purpose & Core Invariant

Kinematic Dilation (KiDi) is a deterministic, spatial time-scaling response to high entity density inside a single Arbiter cell. When a cell approaches or exceeds its safe entity count—especially after reaching `min_cell_size` where R-Tree subdivision can no longer split the hotspot—the Arbiter slows **entity time**, never the engine clock.

> **60Hz Metronome Invariant (`DET-04`):** Every Arbiter advances `current_tick` monotonically at 60Hz (16,666 µs frame budget). Under overload, ticks are never skipped, simulation cadence never drops, and every tick executes the full loop.

KiDi works alongside soft-collision separation (which expands crowded footprints so R-Tree splitting can resume) and R-Tree splitting itself. Below `safe_entity_threshold`, `dilation_factor` is exact `1.0` (`fx_from_i32(1)`).

---

## 2. Configuration (`DilationConfig`)

All KiDi parameters live in `DilationConfig` inside [`spec/schemas/engine/config.yaml`](../../schemas/engine/config.yaml) and may be hot-reloaded via Data Epoch updates:

| Field | Type | Default | Constraint |
| :--- | :--- | :--- | :--- |
| `safe_entity_threshold` | `u32` | `300` | At or below this count, dilation is `1.0`. |
| `critical_entity_threshold` | `u32` | `1000` | At or above this count, dilation floors at `minimum_dilation_factor`. |
| `minimum_dilation_factor` | `q32_32` | `"0.2"` (`858993459`) | Lower bound on `dilation_factor`. |
| `curve_exponent` | `u8` | `2` | MUST be in `{1, 2, 3}` per [`ADR-0001`](../../decisions/0001-deterministic-fixed-point-math.md) §2.3. |
| `cross_boundary_blend_width_meters` | `q32_32` | `"4.0"` (`17179869184`) | Width of the transition band across neighbor seams. |

Decimal defaults convert to raw `q32_32` bits using exact integer round-half-away-from-zero (`ADR-0001` §2.2), with zero floating-point intermediates.

---

## 3. Normative Dilation Factor Algorithm

At the start of every tick, each Arbiter recomputes `dilation_factor` purely from its current authoritative entity count and `DilationConfig`. There is **no smoothing, no ramp timer, and no hysteresis state** (`DET-03`): the value MUST be reproducible from `entity_count` alone across merges and WAL replays.

All operators below are defined in [`spec/invariants.md`](../../invariants.md) §6:

```text
function recalculate_dilation(entity_count: u32, cfg: DilationConfig) -> q32_32:
    if entity_count <= cfg.safe_entity_threshold
       or cfg.critical_entity_threshold <= cfg.safe_entity_threshold:
        return fx_from_i32(1)

    if entity_count >= cfg.critical_entity_threshold:
        return cfg.minimum_dilation_factor

    num = fx_from_i32(entity_count - cfg.safe_entity_threshold)
    den = fx_from_i32(cfg.critical_entity_threshold - cfg.safe_entity_threshold)
    ratio = fx_clamp(fx_div_trunc_sat(num, den), 0, fx_from_i32(1))
    curve = fx_pow_u8(ratio, cfg.curve_exponent)
    span = fx_sub_sat(fx_from_i32(1), cfg.minimum_dilation_factor)
    factor = fx_sub_sat(fx_from_i32(1), fx_mul_floor_sat(curve, span))
    return fx_clamp(factor, cfg.minimum_dilation_factor, fx_from_i32(1))
```

### 3.1 Effective Entity Time

Each entity's per-tick subjective time delta combines zone dilation with its per-entity `EntityCore.time_scale` (default `1.0`):

```text
effective_time = fx_mul_floor_sat(dilation_factor, entity.time_scale)
```

### 3.2 Reference Curve Values (Defaults, `curve_exponent = 2`)

Values below are copied directly from [`conformance/vectors/dilation_curve.json`](../../../conformance/vectors/dilation_curve.json) (`safe=300`, `critical=1000`, `min=858993459`, `exp=2`):

| `entity_count` | Exact `q32_32` (`raw_i64`) | Approx. Decimal | Notes |
| ---: | ---: | ---: | :--- |
| `<= 300` | `4294967296` | `1.000000` | Full speed |
| `301` | `4294960284` | `0.999998` | Gentle onset |
| `400` | `4224845382` | `0.983673` | Nearly imperceptible |
| `650` | `3435973837` | `0.800000` | Midpoint (`ratio = 0.5`, `curve = 0.25`) |
| `850` | `2173779367` | `0.506122` | **Canonical value** (corrects legacy prose typo `0.52`) |
| `999` | `868803516` | `0.202284` | Approaching floor |
| `>= 1000` | `858993459` | `0.200000` | Minimum floor |

Golden vectors also include full sweeps for `curve_exponent = 1` and `curve_exponent = 3`.

---

## 4. Cross-Boundary Blend Algorithm

When a moving entity or projectile traverses a seam between two neighboring Arbiters with differing dilation factors, both Arbiters evaluate the same blend equation against the shared `topology_epoch` boundary geometry so motion decelerates continuously without a velocity snap:

```text
function compute_blend_dilation(
    signed_distance: q32_32,
    source_dilation: q32_32,
    dest_dilation: q32_32,
    blend_width: q32_32,
) -> (alpha: q32_32, effective: q32_32):
    half = fx_div_trunc_sat(blend_width, fx_from_i32(2))
    alpha = fx_clamp(
        fx_div_trunc_sat(fx_add_sat(signed_distance, half), blend_width),
        0,
        fx_from_i32(1),
    )
    delta = fx_sub_sat(dest_dilation, source_dilation)
    effective = fx_add_sat(source_dilation, fx_mul_floor_sat(delta, alpha))
    return (alpha, effective)
```

- **Canonical seam orientation (`DET-03`):** For any seam separating Arbiters `A` and `B`, both Arbiters and Edge predictors MUST orient the seam identically from the lower `arbiter_id` cell toward the higher `arbiter_id` cell (`low_id = min(A, B)`, `high_id = max(A, B)`, `source_dilation = dilation(low_id)`, `dest_dilation = dilation(high_id)`): `signed_distance` is negative inside `low_id`, `0` on the seam, and positive inside `high_id` (distance measured perpendicularly from position `p: Vec2F` to the shared `Rect` boundary in meters, `q32_32`). Evaluating the exact same `(source_dilation, dest_dilation, signed_distance)` tuple guarantees bit-identical `effective` dilation on both sides of the seam.
- `position_next.x = fx_add_sat(position.x, fx_div_trunc_sat(fx_mul_floor_sat(velocity.x, effective), fx_from_i32(60)))` (and symmetrically for `y`, converting meters/second to meters/tick at 60Hz).
- Handoff transitions (`Prepare -> Ack -> Commit`) transfer authority only; they MUST NOT rewrite `position` or `velocity` to force a dilation jump.
- If `blend_width == 0`, `fx_div_trunc_sat` saturates deterministically per `ADR-0001`; valid configs SHOULD keep `blend_width > 0`.

Sample blend vectors (`source = 1.0`, `dest = 0.2`, `blend_width = 4.0`) from [`dilation_curve.json`](../../../conformance/vectors/dilation_curve.json):

| `signed_distance` (m) | `expected_alpha` (`raw_i64`) | `expected_effective_dilation` (`raw_i64`) |
| ---: | ---: | ---: |
| `-2.0` (`-8589934592`) | `0` | `4294967296` (`1.000000`) |
| `-1.0` (`-4294967296`) | `1073741824` (`0.25`) | `3435973836` (`0.800000`) |
| `0.0` (`0`) | `2147483648` (`0.50`) | `2576980377` (`0.600000`) |
| `+1.0` (`4294967296`) | `3221225472` (`0.75`) | `1717986918` (`0.400000`) |
| `+2.0` (`8589934592`) | `4294967296` (`1.00`) | `858993459` (`0.200000`) |

---

## 5. Dilated vs. Non-Dilated Systems

**Key rule:** Continuous kinematic motion (velocity, knockback, projectile travel, Ghost dead-reckoning) and continuous Q32.32 subjective-time accumulators scale by `effective_time` (or `effective` across seams). Discrete integer safety ceilings (`ttl_ticks`, `fuse_remaining_ticks`, `remaining_duration_ticks`, `logout_fuse_ticks`, `MAX_EVENT_AGE_TICKS`, and game-plugin discrete `u32` tick counters), instantaneous resolution, queue processing, and clock discipline always advance at fixed 60Hz (`1` per tick).

### 5.1 Dilated Systems

| System | Application Rule |
| :--- | :--- |
| **Entity & NPC movement** | `position` integrates `(velocity * effective_time) / 60` via `fx_mul_floor_sat` and `fx_div_trunc_sat`. |
| **Knockback displacement & decay** | `knockback_vel` decays by `1 - (1 - r) * effective_time` and displaces by `(knockback_vel * effective_time) / 60`. |
| **Projectile travel** | `position` integrates `(velocity * effective) / 60` using `compute_blend_dilation` near cell seams. |
| **Ghost dead-reckoning** | Neighbor Ghost extrapolation integrates `(velocity * neighbor.dilation_factor) / 60` so Ghosts track dilated neighbors accurately. |
| **Q32.32 subjective accumulators** | Game-plugin timers that explicitly opt into subjective time (stored as `q32_32` accumulators) decrement by `effective_time` per tick. |
| **Edge Node prediction** | Local proxy prediction applies `(velocity * effective_time) / 60` using `my_dilation` (and `compute_blend_dilation` near seams) so client motion matches the owning Arbiter. |

### 5.2 Non-Dilated Systems

| System | Why Unscaled |
| :--- | :--- |
| **`current_tick` increment** | Global clock strictly advances at 60Hz (`DET-04`). |
| **Discrete integer safety/TTL ceilings** | `ProjectileActor.ttl_ticks`, `fuse_remaining_ticks`, `ZoneActor.remaining_duration_ticks`, `EntityCore.logout_fuse_ticks`, `MAX_EVENT_AGE_TICKS`, and game-plugin discrete `u32` tick counters decrement by `1` per 60Hz tick so actors, effects, and ledger horizons have deterministic upper-bound memory lifetimes (`MEM-01`). |
| **Action & impact magnitude resolution** | Discrete plugin outcomes resolve immediately at full magnitude when triggered; dilation alters *speed of motion*, not *magnitude of discrete impacts*. |
| **Inbox & relay processing** | All queued external, internal, and controller messages drain every tick up to bounded limits. |
| **Interest management broadcasts** | Snapshot cadence remains fixed even when entities move smaller distances per tick. |
| **Metronome clock discipline** | Slew correction toward the Controller heartbeat is never scaled by local density. |
| **Global event scheduling** | Controller-scheduled events fire on their scheduled `execute_at_tick` tick. |
| **Ghost ingestion** | Neighbor `GhostUpdate` projections apply every tick. |

---

## 6. Propagation & Feedback Loop

Each Arbiter publishes its recomputed `dilation_factor` to three destinations:

| Destination | Message / Field | Purpose |
| :--- | :--- | :--- |
| **Mesh Controller** | `ArbiterHeartbeat.dilation_factor` | Topology split/merge decisions and telemetry. |
| **Edge Nodes** | `DownstreamPayload::DilationTelemetry` / `DownstreamPayload::TopologyUpdate` (`dilation_factor`) | Client prediction throttle, timing alignment, and UI pressure gauge. |
| **Neighboring Arbiters** | `NeighborRegion.dilation_factor` | Shared input to `compute_blend_dilation` across seams. |

This closes a self-correcting loop: higher density lowers `dilation_factor`, Edge Nodes throttle predicted movement and discrete action cadence, incoming proposal rates and collision frequencies decline proportionally, and players observing the dilation indicator disperse—allowing entity density to fall and `dilation_factor` to return smoothly to `1.0`.

---

## 7. Pure-Function Boundary & Anti-Patterns

- **No frame skipping:** Implementations MUST execute every simulation phase on every 60Hz tick; overload never defers or omits ticks.
- **No hidden temporal state:** `recalculate_dilation` and `compute_blend_dilation` MUST be pure functions of their arguments with zero internal caches, smoothing filters, or floating-point instructions (`DET-01`, `DET-03`).
- **No magnitude scaling:** Game templates MUST NOT multiply discrete outcome magnitudes by `dilation_factor`.
- **No wall-clock timers:** Neither engine nor game-plugin timers may read OS wall clocks; continuous subjective accumulators decrement by `effective_time` and discrete safety/TTL counters decrement by `1` per 60Hz tick.
