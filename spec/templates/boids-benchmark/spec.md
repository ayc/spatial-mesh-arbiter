# Boids Benchmark Template (`boids-benchmark`)

- **Status:** Normative (Phase 1 Pilot)
- **Authority:** [`ADR-0003`](../../decisions/0003-engine-game-boundary.md) §3
- **Implements:** [`spec/engine/game-plugin/interface.md`](../../engine/game-plugin/interface.md)
- **Invariants:** `BOUND-01`, `DET-01`, `DET-02`, `DET-03`, `MEM-01`, `MEM-02`
- **Referenced Schemas:** [`engine.primitives`](../../schemas/engine/primitives.yaml), [`engine.config`](../../schemas/engine/config.yaml)

`boids-benchmark` is the minimal zero-gameplay-complexity reference game template built on the Spatial Mesh Engine. It exercises `core-math`, `wire`, `arbiter`, `edge`, `controller`, and `mesh` conformance across Rust, Blood, and any future runtime **without** introducing stats, items, currencies, or social subsystems.

---

## 1. Design Goals

1. **Prove the plugin seam:** Implement all 9 callbacks of [`game-plugin/interface.md`](../../engine/game-plugin/interface.md) using only engine primitives and a 4-byte `game_ext` payload.
2. **Drive full mesh dynamics:** Combine deterministic flocking movement with a single kinetic pushback projectile intent so splits, merges, Ghost relays, handoffs, cross-boundary KiDi blending, and idempotency ledgers all execute under repeatable load.
3. **Cross-language parity:** Produce bit-identical states and trajectories across Python, Rust, Blood, and other conforming engines using `q32_32` math ([`ADR-0001`](../../decisions/0001-deterministic-fixed-point-math.md)).

---

## 2. Entity Extension State (`game_ext`)

Every boid entity uses standard engine `EntityCore` fields (with velocities in **meters/second**) plus a fixed **6-byte** little-endian opaque `game_ext` payload carrying the mandatory `ADR-0004` `game_schema_version` prefix:

| Offset | Size | Field | Type | Description |
| ---: | ---: | :--- | :--- | :--- |
| `0` | `2` | `game_schema_version` | `u16` | Template schema version (`1` in v1 per [`ADR-0004`](../../decisions/0004-canonical-binary-wire-encoding.md) §2.4). |
| `2` | `2` | `flock_id` | `u16` | Flock membership group for alignment and cohesion steering. |
| `4` | `2` | `pulse_cooldown_ticks` | `u16` | Remaining ticks before the boid may emit another `boids.pulse`. |

- Initial `game_ext` sets `game_schema_version = 1`, `pulse_cooldown_ticks = 0`, and assigns `flock_id` deterministically from spawn parameters.
- `game_ext` contains zero vitals, zero combat modifiers, and zero inventory fields.
- Any `game_ext` whose byte length is not exactly `6` or whose `game_schema_version != 1` MUST be rejected deterministically by plugin callbacks.

---

## 3. Deterministic Flocking Parameters (`q32_32`)

All flocking weights, radii, and speeds use `q32_32` raw values parsed from quoted decimals via `ADR-0001` §2.2:

| Parameter | Decimal | Raw `q32_32` (`i64`) | Role |
| :--- | :--- | ---: | :--- |
| `separation_radius` | `"2.0"` | `8589934592` | Neighbor distance triggering repulsion steering. |
| `alignment_radius` | `"8.0"` | `34359738368` | Same-flock distance for velocity matching. |
| `cohesion_radius` | `"12.0"` | `51539607552` | Same-flock distance for centroid attraction. |
| `separation_weight` | `"1.5"` | `6442450944` | Repulsion steering weight. |
| `alignment_weight` | `"1.0"` | `4294967296` | Velocity-matching weight. |
| `cohesion_weight` | `"0.8"` | `3435973837` | Centroid-attraction weight. |
| `max_speed` | `"6.0"` | `25769803776` | Magnitude clamp for boid velocity (`fx_hypot_floor`). |
| `pulse_speed` | `"16.0"` | `68719476736` | Travel speed for spawned pulse projectiles. |
| `pulse_radius` | `"1.5"` | `6442450944` | `CollisionGeometry::Circle` radius for pulse projectiles. |
| `pulse_lifetime_ticks` | `120` | — (`u32`) | Projectile lifetime at 60Hz (2 seconds). |
| `pulse_cooldown_base` | `30` | — (`u16`) | Cooldown ticks written into `pulse_cooldown_ticks`. |

### 3.1 Per-Tick Steering Rule

Inside `tick_local_npc`, each boid evaluates visible neighbors (locally owned entities plus local Ghosts) in **strictly ascending `EntityId` order** (`DET-02`):

1. Accumulate separation, alignment (matching `flock_id`), and cohesion vectors using `fx_add_sat`, `fx_sub_sat`, `fx_mul_floor_sat`, and `fx_div_trunc_sat`.
2. Combine weighted steering vectors into candidate velocity and clamp magnitude to `max_speed` via `fx_hypot_floor`.
3. Decrement `pulse_cooldown_ticks` by `1` (saturating at `0`) each tick as the compact 4-byte `u16` rate-limit counter; full `q32_32` KiDi dilation ([`kinematic-dilation.md`](../../engine/spatial-arbiter/kinematic-dilation.md)) scales boid movement integration and pulse projectile travel.
4. Return the updated velocity (m/s) and 6-byte `updated_game_ext` via `NpcDecision`; the engine performs `position` integration using `effective_time / 60`.

---

## 4. Game Intent: `"0x0100"` (`boids.pulse`)

`boids-benchmark` defines a single game-owned intent in the template range `"0x0100"–"0xFFFF"` (`ADR-0003` §4):

| Intent ID | Name | Payload Length | Effect |
| :--- | :--- | ---: | :--- |
| `"0x0100"` | `boids.pulse` | `22` bytes (LE) | Spawns a kinetic pushback projectile along aim vector `(dir_x, dir_y)` with force scalar `force`. |

Exact byte layout of the `"0x0100"` request payload (little-endian):

| Offset | Size | Field | Type | Validation Rule |
| ---: | ---: | :--- | :--- | :--- |
| `0` | `2` | `game_schema_version` | `u16` | Must equal `1` (`ADR-0004` §2.4). |
| `2` | `8` | `dir_x` | `q32_32` | Aim vector X component. |
| `10` | `8` | `dir_y` | `q32_32` | Aim vector Y component; `fx_hypot_floor(dir_x, dir_y) > 0`. |
| `18` | `4` | `force` | `i32` | Pushback magnitude (m/s); MUST satisfy `1 <= force <= 100`. |

### 4.1 Spawned Projectile Payload (`6` bytes)

When `resolve_game_action` accepts `"0x0100"` (and `pulse_cooldown_ticks == 0`), it sets `pulse_cooldown_ticks = pulse_cooldown_base` and emits one entry in `ActionOutcome.spawn_projectiles`:

- **`velocity`:** `pulse_speed` (`16.0` m/s), directed along normalized `(dir_x, dir_y)`.
- **`collision`:** `CollisionGeometry::Circle` with `radius = pulse_radius` (`1.5`).
- **`ttl_ticks`:** `pulse_lifetime_ticks` (`120`).
- **`pierce_remaining`:** `1` (consumed on first hit).
- **`game_payload` (exact 6 bytes, little-endian):** `[game_schema_version: u16 = 1][force: i32]`.

### 4.2 Impact & Relay Resolution

- On `on_projectile_hit`, the projectile owner reads `force` (validating `game_schema_version == 1`), computes the pushback vector from `projectile.velocity` direction scaled by `fx_from_i32(force)`, and either mutates `victim_core.knockback_vel` (if local) or emits an entry in `ActionOutcome.outgoing_relays` (`OpaqueRelay`) carrying the 6-byte `[game_schema_version: u16 = 1][force: i32]` payload plus `target_id`, `event_id`, and `impact_tick`.
- On `resolve_internal_relay`, the receiving Arbiter runs idempotency verification ([`idempotency-ledger.md`](../../engine/spatial-arbiter/idempotency-ledger.md)) on `(event_id, target_id)` in bucket `impact_tick % 60` before decoding `[game_schema_version, force]` and adding the deterministic kinetic impulse (along the normalized direction derived from `target_core.facing`) to `target_core.knockback_vel` via `fx_add_sat`.
- Knockback decays and integrates purely through engine physics—no hit-point subtraction or combat math occurs.

---

## 5. `game-plugin` Callback Mapping

| Callback | `boids-benchmark` Behavior |
| :--- | :--- |
| `validate_game_intent` | Accepts only `intent_id == "0x0100"` with exact 22-byte payload (`game_schema_version == 1`), non-zero aim vector, and `1 <= force <= 100`; rejects all others. |
| `resolve_game_action` | Checks `pulse_cooldown_ticks == 0`, updates cooldown in `actor_ext`, and spawns the 6-byte `[game_schema_version = 1, force: i32]` pulse projectile. |
| `resolve_internal_relay` | Decodes 6-byte `[game_schema_version = 1, force: i32]` and adds the kinetic impulse to `target_core.knockback_vel`. |
| `on_projectile_hit` | Decodes 6-byte `[game_schema_version = 1, force: i32]` and emits local knockback mutation or cross-boundary `ActionOutcome.outgoing_relays` impulse. |
| `on_global_event` | Applies a radial kinetic push from `event.payload` (`[game_schema_version = 1, force: i32]`) to `affected_entities` in ascending `EntityId` order. |
| `tick_local_npc` | Runs the deterministic separation/alignment/cohesion step (§3.1) over `neighbors` and decrements `pulse_cooldown_ticks` in `NpcDecision.updated_game_ext`. |
| `filter_ext_for_observer` | Returns the full 6-byte `subject_ext` unchanged (no hidden private fields). |
| `build_initial_entity` | Initializes `EntityCore` at requested spawn coordinate with `move_speed = max_speed` (6.0 m/s), `is_active = true`, and 6-byte `game_ext`. |
| `handle_hard_event` | No-op returning `Ok(())` (template stores no durable gameplay tables). |

---

## 6. Conformance Scenario Mapping

Using the Mini-Mesh sandbox profile (`max_entities_per_arbiter = 10`, `min_cell_size_meters = 20.0`, `keyframe_interval_ticks = 10`), `boids-benchmark` exercises the following engine scenarios:

| Scenario | Name | How `boids-benchmark` Drives It |
| :--- | :--- | :--- |
| **A** | Organic Split | Spawn 15 boids converging on `[0, 0]`; verify live split, catch-up, and zero lost movement updates. |
| **B** | Cross-Border Relays | Place 5 boids West and 5 East; fire `"0x0100"` pulses across the seam; assert `GhostUpdate` flow and single-apply knockback via RUDP relay + ledger. |
| **C** | Blackhole (KiDi) | Converge 30 boids onto `[0, 0]` inside a minimum-size cell; assert `dilation_factor < 1.0` matches [`dilation_curve.json`](../../../conformance/vectors/dilation_curve.json) and boids slow smoothly at 60Hz. |
| **G** | Projectile Handoff Replay | Replay duplicate/stale `Prepare` packets with lower/equal `handoff_seq` while a pulse projectile crosses cells; assert single owner and single knockback impulse. |
| **H** | Merge Ledger Union | Trigger sibling merge while replaying delayed pulse `ImpactEvent` packets present in both winner and loser rings; assert zero duplicate knockback post-merge. |
| **P** | Metronome Drift & Heartbeat Loss | Inject `+10` tick `SyncHeartbeat` drift and 12s heartbeat blackout during flocking; verify monotonic `current_tick` and bounded slew convergence. |
| **Q** | Cross-Boundary Dilation Blend | Fire `"0x0100"` pulses from a `1.0` cell into a `0.2` cell across the shared blend band; verify continuous deceleration with zero position/velocity snap at `commit_tick`. |
| **R** | Sender Crash After `Prepare` | Kill sender Arbiter after projectile `Prepare` and before `Ack`; verify receiver purges shadow and emits zero pulse impacts. |
| **S** | Receiver Crash During `Prepare` | Kill receiver Arbiter before `Ack`; verify sender stays sole simulator and recovered receiver drops stale epoch packets. |
| **T** | Idempotency Ledger Saturation | Flood a single `impact_tick` bucket with high-cardinality `"0x0100"` pulse relays exceeding `idempotency_bucket_capacity`; assert bounded memory, fail-closed drops, and post-rotation recovery per [`idempotency_ledger.json`](../../../conformance/vectors/idempotency_ledger.json). |
