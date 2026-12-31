# Boids Benchmark Template (`boids-benchmark`)

- **Status:** Normative (Phase 1 Pilot)
- **Authority:** [`ADR-0003`](../../decisions/0003-engine-game-boundary.md) §3
- **Implements:** [`spec/engine/game-plugin/interface.md`](../../engine/game-plugin/interface.md)
- **Invariants:** `BOUND-01`, `DET-01`, `DET-02`, `DET-03`, `MEM-01`, `MEM-02`
- **Referenced Schemas:** [`engine.primitives`](../../schemas/engine/primitives.yaml), [`engine.config`](../../schemas/engine/config.yaml)

`boids-benchmark` is the minimal zero-gameplay-complexity reference game template built on the Spatial Mesh Engine. It exercises `core-math`, `wire`, `arbiter`, `edge`, `controller`, and `mesh` conformance across Rust, Blood, and any future runtime **without** introducing stats, items, currencies, or social subsystems.

---

## 1. Design Goals

1. **Prove the plugin seam:** Implement all 11 callbacks of [`game-plugin/interface.md`](../../engine/game-plugin/interface.md) using only engine primitives and a 6-byte `game_ext` payload.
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

### 3.1 Exact Deterministic Q32.32 Steering Rule

Inside `tick_local_npc`, each boid `a` evaluates visible neighbors `b` (locally owned entities plus local Ghosts, excluding `a`; both carry `flock_id` in engine-mirrored `EntityCore.group_tag` / `GhostUpdate.group_tag`) in **strictly ascending `EntityId` order** (`DET-02`) using exact `ADR-0001` operators (`fx_add_sat`, `fx_sub_sat`, `fx_mul_floor_sat`, `fx_div_trunc_sat`, `fx_hypot_floor`):

```text
sep = Vec2F(0, 0); align_sum = Vec2F(0, 0); align_cnt = 0; coh_sum = Vec2F(0, 0); coh_cnt = 0
for b in neighbors_asc:
    dx = fx_sub_sat(a.pos.x, b.pos.x); dy = fx_sub_sat(a.pos.y, b.pos.y)
    dist = fx_hypot_floor(dx, dy)
    if dist < separation_radius:
        if dist == 0:
            nx = if a.id > b.id: fx_from_i32(1) else: fx_from_i32(-1); ny = 0; prox = fx_from_i32(1)
        else:
            nx = fx_div_trunc_sat(dx, dist); ny = fx_div_trunc_sat(dy, dist)
            prox = fx_div_trunc_sat(fx_sub_sat(separation_radius, dist), separation_radius)
        sep.x = fx_add_sat(sep.x, fx_mul_floor_sat(nx, prox))
        sep.y = fx_add_sat(sep.y, fx_mul_floor_sat(ny, prox))
    if b.group_tag == a.group_tag and dist < alignment_radius:
        align_sum = Vec2F(fx_add_sat(align_sum.x, b.vel.x), fx_add_sat(align_sum.y, b.vel.y))
        align_cnt += 1
    if b.group_tag == a.group_tag and dist < cohesion_radius:
        coh_sum = Vec2F(fx_add_sat(coh_sum.x, b.pos.x), fx_add_sat(coh_sum.y, b.pos.y))
        coh_cnt += 1

align = if align_cnt > 0: (align_sum / fx_from_i32(align_cnt)) - a.vel else: Vec2F(0, 0)
coh   = if coh_cnt   > 0: (coh_sum   / fx_from_i32(coh_cnt))   - a.pos else: Vec2F(0, 0)
steer = sep * separation_weight + align * alignment_weight + coh * cohesion_weight
vel   = a.vel + steer
mag   = fx_hypot_floor(vel.x, vel.y)
if mag > max_speed:
    vel = vel * fx_div_trunc_sat(max_speed, mag)
```

- `tick_entity` (Step 6b) decrements `pulse_cooldown_ticks` by `1` (saturating at `0`) once per 60Hz tick for every active boid (player or NPC); full `q32_32` KiDi dilation ([`kinematic-dilation.md`](../../engine/spatial-arbiter/kinematic-dilation.md)) scales boid movement integration and pulse projectile travel.
- `tick_local_npc` returns `desired_velocity = vel` (m/s) via `NpcDecision`; the engine performs `position` integration using `effective_time / 60`.

---

## 4. Game Intents: `"0x0100"` (`boids.pulse`) & `"0x0101"` (`boids.shockwave`)

`boids-benchmark` defines two game-owned intents in the template range `"0x0100"–"0xFFFF"` (`ADR-0003` §4):

| Intent ID | Name | Payload Length | Effect |
| :--- | :--- | ---: | :--- |
| `"0x0100"` | `boids.pulse` | `22` bytes (LE) | Spawns a kinetic pushback projectile along aim vector `(dir_x, dir_y)` with force scalar `force`. |
| `"0x0101"` | `boids.shockwave` | `14` bytes (LE) | Escalates a wide-area radial kinetic push via `ActionOutcome.global_event_requests` (`[game_schema_version: u16 = 1][radius: q32_32][force: i32]`, driving Scenario F). |

Exact byte layout of the `"0x0100"` request payload (little-endian):

| Offset | Size | Field | Type | Validation Rule |
| ---: | ---: | :--- | :--- | :--- |
| `0` | `2` | `game_schema_version` | `u16` | Must equal `1` (`ADR-0004` §2.4). |
| `2` | `8` | `dir_x` | `q32_32` | Aim vector X component. |
| `10` | `8` | `dir_y` | `q32_32` | Aim vector Y component; `fx_hypot_floor(dir_x, dir_y) > 0`. |
| `18` | `4` | `force` | `i32` | Pushback magnitude (m/s); MUST satisfy `1 <= force <= 100`. |

### 4.1 Spawned Projectile Payload (`6` bytes) & Cooldown Rejection

When `resolve_game_action` evaluates `"0x0100"`:
- If `pulse_cooldown_ticks > 0`: return `ActionOutcome { rejection: Some(ActionRejection { reason_code: RejectReason::GameRuleRejected, detail: "pulse_on_cooldown" }), ... }` so the engine emits `DownstreamPayload::ActionFailed` (`NET-01`).
- If `pulse_cooldown_ticks == 0`: set `pulse_cooldown_ticks = pulse_cooldown_base` and emit one entry in `ActionOutcome.spawn_projectiles`:

- **`velocity`:** `pulse_speed` (`16.0` m/s), directed along normalized `(dir_x, dir_y)`.
- **`collision`:** `CollisionGeometry::Circle` with `radius = pulse_radius` (`1.5`).
- **`ttl_ticks`:** `pulse_lifetime_ticks` (`120`).
- **`pierce_remaining`:** `1` (consumed on first hit).
- **`game_payload` (exact 6 bytes, little-endian):** `[game_schema_version: u16 = 1][force: i32]`.

### 4.2 Impact & Relay Resolution

- On `on_projectile_hit(ctx, projectile, victim_core, victim_ext, world, recorded_rng)`, the projectile owner reads `force` from `projectile.game_payload` (validating `game_schema_version == 1`), normalizes `projectile.velocity` to unit direction `(dir_x, dir_y)` via `fx_hypot_floor` / `fx_div_trunc_sat`, and either mutates `victim_core.knockback_vel` by `fx_mul_floor_sat(dir, fx_from_i32(force))` when `victim_ext == Some(...)` (local target) OR—when `victim_ext == None` (cross-boundary Ghost target)—emits an entry in `ActionOutcome.outgoing_relays` (`OpaqueRelay`) carrying the **22-byte** little-endian payload `[game_schema_version: u16 = 1][dir_x: q32_32][dir_y: q32_32][force: i32]` (the engine stamps `event_id = impact_id`, `target_arbiter_id`, `target_id`, and `impact_tick` per [`projectiles.md`](../../engine/spatial-arbiter/projectiles.md) §2.3).
- On `resolve_internal_relay`, the receiving Arbiter runs idempotency verification ([`idempotency-ledger.md`](../../engine/spatial-arbiter/idempotency-ledger.md)) on `(event_id, target_id)` in bucket `impact_tick % 60` before decoding the 22-byte `[game_schema_version, dir_x, dir_y, force]` payload and adding the exact projectile-trajectory impulse `(dir_x * force, dir_y * force)` to `target_core.knockback_vel` via `fx_add_sat` — producing bit-identical knockback whether the impact occurs locally or across a cell seam.
- Knockback decays and integrates purely through engine physics—no hit-point subtraction or combat math occurs.

---

## 5. `game-plugin` Callback Mapping

| Callback | `boids-benchmark` Behavior |
| :--- | :--- |
| `validate_game_intent` | Accepts `"0x0100"` (22 B, `game_schema_version == 1`, non-zero aim, `1 <= force <= 100`) and `"0x0101"` (14 B, `game_schema_version == 1`, `radius > 0`, `1 <= force <= 100`); rejects all others. |
| `resolve_game_action` | For `"0x0100"`: rejects via `ActionOutcome.rejection` if `pulse_cooldown_ticks > 0`, else updates cooldown and spawns the 6-byte pulse projectile. For `"0x0101"`: emits a `GlobalEventRequest` with `[game_schema_version = 1, force: i32]` and `event_id = ctx.derive_event_id("BOIDS-GE", event_id, 0)`. |
| `resolve_internal_relay` | Decodes 22-byte `[game_schema_version = 1, dir_x, dir_y, force]` and adds the projectile-direction kinetic impulse to `target_core.knockback_vel`. |
| `on_projectile_hit` | Decodes 6-byte `[game_schema_version = 1, force: i32]` and emits local knockback mutation (`victim_ext == Some`) or 22-byte cross-boundary `ActionOutcome.outgoing_relays` impulse (`victim_ext == None`). |
| `on_global_event` | When `chunk_index == 0` with entities or iterating subsequent chunks: applies a radial kinetic push from `event.payload` (`[game_schema_version = 1, force: i32]`) to `affected_entities` in ascending `EntityId` order. |
| `tick_entity` | Decrements `pulse_cooldown_ticks` by `1` (saturating at `0`) in `game_ext` for every active boid (player and NPC) once per 60Hz tick. |
| `tick_local_npc` | Runs the deterministic separation/alignment/cohesion step (§3.1) over `neighbors` (using `EntityCore.group_tag` / `GhostUpdate.group_tag` as `flock_id`) and returns `desired_velocity` in `NpcDecision`. |
| `filter_ext_for_observer` | Returns the full 6-byte `subject_ext` unchanged (no hidden private fields). |
| `build_initial_entity` | Initializes `EntityCore` at requested spawn coordinate with `move_speed = max_speed` (6.0 m/s), `is_active = true`, `group_tag = flock_id`, and 6-byte `game_ext`. |
| `handle_hard_event` | No-op returning `Ok(())` (template stores no durable gameplay tables). |
| `apply_meta_command` | Returns empty `ActionOutcome` (template emits no durable Meta commands). |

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
