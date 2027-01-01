# ADR-0008: Compiler Seam & Primitive Contract

- **Status:** Accepted
- **Date:** 2027-01-01
- **Amends:** [`ADR-0003`](0003-engine-game-boundary.md), [`ADR-0007`](0007-v1-composition-simplifications.md)
- **Supersedes:** Legacy `docs-core/04-*` (wall-clock timeouts, string IDs, `1000`-scale integers, `StageOutcome`, `DeferredEvent`, and `04-3` post-cutover write compensation) and incompatible `docs-core/01-*` distributed clauses listed in §4.
- **Invariants:** `BOUND-01`, `BOUND-02`, `DET-01`, `DET-02`, `DET-03`, `DET-04`, `NO-IO-01`, `MEM-01`

---

## 1. Context

Unifying `spec-v2` with the preserved `docs-game-compiler/` specification (125 ability sketches, primitives `P-01`–`P-66`, and `adr/compiler/ADR-0001`–`0007`) requires one authoritative seam between the game-blind Spatial Mesh Arbiter engine and a **language-agnostic compiled Game Image / Ability DSL VM** (supporting Lua-subset authoring or offline Markdown-prose → bounded YAML/Protobuf ability DSL, portable across Rust and Blood implementations, and live-delivered without engine restarts via [`data-epoch-rollout.md`](../protocols/data-epoch-rollout.md)). Legacy `docs-core/` assumed incompatible primitives (floating/1000-scale ints, string IDs, wall-clock timeouts inside simulation, `StageOutcome`/`DeferredEvent`, and post-cutover write compensation) that conflict with `spec-v2`'s locked determinism, wire encoding, and crash-safety invariants.

---

## 2. Decision

### 2.1 Locked Engine Seam & Option A2 Batched/Post-Hit Hooks

1. **Authoritative Contract:** `spec-v2`'s `GamePlugin` interface ([`game-plugin/interface.md`](../engine/game-plugin/interface.md)), `ActionOutcome`, `q32_32` fixed-point math ([`ADR-0001`](0001-deterministic-fixed-point-math.md)), `u64` `EntityId`, pure non-wall-clock `tick()`, durability (`HardEventRecord`), idempotency (`EventIdempotencyLedger`, `EventDedupeRing`), Meta hooks, [`data-epoch-rollout.md`](../protocols/data-epoch-rollout.md), and Blue/Green stack replacement ([`deployment-and-orchestration.md`](../ops/deployment-and-orchestration.md)) are the sole canonical engine seam, superseding `docs-core/04-*`.
2. **Compiled Game Image / Ability DSL VM Integration:** Any conforming language-agnostic compiled Game Image / Ability DSL VM (whether lowered from the Lua subset in `docs-game-compiler/01-1-lua-subset-profile.md` or from offline Markdown-prose specs into bounded YAML/Protobuf ability DSL, executed identically by Rust, Blood, or other runtimes) implements `GamePlugin` and rolls out live across Arbiters via `data_epoch` ([`data-epoch-rollout.md`](../protocols/data-epoch-rollout.md)) — never mutating engine binaries mid-epoch or requiring an engine restart.
3. **Option A2 Hooks (12-Stage Native VM Execution):**
   - **Step 5 (`resolve_tick_actions`):** Receives all pre-fenced, deduplicated, bucket-checked discrete intents in strictly ascending `(entity_id, client_seq)` order (tie-break `(client_tick, event_id)`) so the VM executes cross-entity pre-kinematic stage barriers (e.g., Stage 2 intercepts before Stage 3 targeting) and returns bounded `ActionOutcome` values. Single-intent `resolve_game_action` remains a valid specialization.
   - **Step 8b (`resolve_post_hit_reactions`):** Runs deterministically after all Step 8 projectile/zone sweeps and `on_projectile_hit` outcomes are applied, letting the VM execute cross-entity post-combat triggers/reactions (Stages 9–12) before Step 9 global events and handoffs, still under `MAX_TICK_HARD_EVENTS = 4096`.

### 2.2 Four Baked-In Engine Additions (`wire_protocol_version: 12`)

1. **`P-32` Local Transient Actor Spawning (+ `despawn_projectiles`):** `SpawnEntityDirective` gains `npc_tier: option<NpcTier>`, `move_speed: q32_32`, `weight: q32_32`, `group_tag: u32`, and `instance_id: u32`. Passing `entity_id == 0` auto-allocates a local transient bit-63 ID `(1 << 63) | (arbiter_id << 32) | local_seq` with zero Meta I/O (`NO-IO-01`). `ActionOutcome` gains `despawn_projectiles: vec<EntityId>` (`max_len: 16`) for game-blind owner-triggered projectile detonation (`adr/compiler/ADR-0001`).
2. **`P-52` True Stealth / Entity Hiding:** `filter_ext_for_observer` returns `option<bytes>`. Returning `None` suppresses `DownstreamPayload::EntityDelta`, emits `DownstreamPayload::EntityDespawn` if previously visible to that observer, and omits the entity from `DownstreamPayload::P2pPeerList`.
3. **`P-56` Stateless `instance_id: u32` Spatial Isolation:** `instance_id: u32` (default `0` = main world) is added to `EntityCore`, `GhostUpdate`, `ProjectileActor`, `ZoneActor`, `GlobalEventRequest`, `GlobalEventEnvelope`, `SpawnEntityDirective`, and `EntityDeltaSnapshot` (plugins transition entities into/out of pocket arenas via `EntityRecord.core.instance_id` inside `ActionOutcome.entity_mutations`). Spatial queries, soft separation, homing, projectile/zone sweeps, `GlobalEvent` selection, and interest management filter strictly by matching `instance_id` — zero secondary R-Tree, zero pinning, native handoff/split/merge migration.
4. **`P-08` Bounded Dynamic Obstacles:** `DynamicObstacle` and `SpawnObstacleDirective` (`obstacle_id == 0` auto-allocates bit-63 ID) are added with `MAX_DYNAMIC_OBSTACLES_PER_ARBITER = 64` (`MEM-01`, explicit reject/fail-closed when full). `ActionOutcome` gains `spawn_obstacles` and `remove_obstacles` (`max_len: 16` each). `SplitSnapshot`, `MergeSnapshot`, `SplitWalDelta`, and `MergeWalDelta` carry bounded obstacle state (`max_len: 64`). Border-overlapping updates sync over RUDP via `MeshInternalEvent::DynamicObstacleDelta`. Active obstacles union into `static_grid` queries per matching `instance_id`, decrement `ttl_ticks` in ascending `obstacle_id` order (`DET-02`), and suffer total-loss on crash ([`ADR-0005`](0005-v1-arbiter-crash-model.md)).

### 2.3 Game-Layer Boundary (`BOUND-01`)

`RespawnOverride` / `RespawnAnchor` (`SK-89`, see [`docs-game-compiler/02-schema-and-validation.md`](../../docs-game-compiler/02-schema-and-validation.md) §6.7.14 and [`character-and-progression.md`](../templates/arpg/meta/character-and-progression.md) §2.3) and carried-target rosters (`adr/compiler/ADR-0001`) remain strictly game-layer inside opaque `game_ext`, `HardEventRecord`, `GameMetaCommand`, and `despawn_projectiles`. Engine schemas carry zero game-specific respawn or container types.

---

## 3. Primitive & Compiler ADR Mapping (`P-01`–`P-66`, `adr/compiler/ADR-0001`–`0007`)

| Primitives | Engine / Game Layer Mapping |
| :--- | :--- |
| `P-01`–`P-04` (Instant translation, forced displacement, steering, clamping) | Engine kinematics (`EntityCore.position`, `velocity`, `knockback_vel`, [`kinematics-collision.md`](../engine/spatial-arbiter/kinematics-collision.md), `ProjectileActor.homing_target`) + `ActionOutcome.entity_mutations`. |
| `P-05` (Historical state buffer) | Game-layer bounded ring inside `game_ext` (`tick_entity`). |
| `P-06` (Attached kinematics) | Engine `ZoneActor.attached_entity` (`MAX_ATTACHED_ZONES_PER_HOST = 8`); entity-to-entity follow in game layer (`ActionOutcome.entity_mutations`). |
| `P-07` (Entity-as-kinematic-volume) | Engine `CollisionGeometry` sweep/overlap ([`projectiles.md`](../engine/spatial-arbiter/projectiles.md)) + `EntityCore.radius`. |
| `P-08` (Dynamic collision injection) | **Baked-in engine addition (§2.2 #4):** `DynamicObstacle`, `SpawnObstacleDirective`, `MeshInternalEvent::DynamicObstacleDelta`. |
| `P-09`–`P-12` (Shape overlap, raycast, N-nearest, facing dot) | Engine `WorldView` (`query_entities_in_geometry`, `has_line_of_sight`, `instance_id`-filtered) + pure `q32_32` helpers in `GamePlugin`. |
| `P-13` (Tag/allegiance filtering) | Game-layer filtering over `game_ext` / `EntityCore.group_tag` and `GhostUpdate.game_ext_summary`. |
| `P-14` (Continuous proximity monitor) | Engine `ZoneActor` pulse cadence (`pulse_interval_ticks`) + `on_projectile_hit`. |
| `P-15`–`P-25` (Combat math, stats, barriers, redirection, deferred ledger, floors, bypass, multi-phase vitals) | Game-layer inside compiled Game Image / Ability DSL VM (`game_ext`, `resolve_tick_actions`, `resolve_post_hit_reactions`, `on_projectile_hit`). |
| `P-26`–`P-28` (Capability bitmask, targetability, hostility inversion) | Game-layer inside `game_ext` + `filter_ext_for_observer` / `summarize_ext_for_ghost`. |
| `P-29`–`P-30` (Control authority swap, input multiplexing) | Game-layer routing inside `game_ext` + `GameIntent` (kernel override/coordinator clauses **deleted**, §4). |
| `P-31` (Identity/loadout swap) | Game-layer mutation of `game_ext` (`ActionOutcome.entity_mutations`). |
| `P-32` (Actor spawning) | **Baked-in engine addition (§2.2 #1):** `SpawnEntityDirective` (`entity_id == 0` bit-63 transient ID) + `ActionOutcome.despawn_projectiles`. |
| `P-33` (Entity dormancy) | Engine `EntityCore.is_active` + game-layer status inside `game_ext`. |
| `P-34` (Persistent linkage / bindings) | Game-layer links in `game_ext` + cross-seam `OpaqueRelay` (`resolve_internal_relay`). |
| `P-35`–`P-40` (Hooks & reactive triggers) | Option A2 `resolve_tick_actions` (Step 5) + `on_projectile_hit` (Step 8) + `resolve_post_hit_reactions` (Step 8b). |
| `P-41`–`P-43` (DR tracker, stacking counters, charge-up state) | Game-layer bounded state inside `game_ext` driven by `tick_entity` (Step 6b). |
| `P-44`–`P-45` (Pulse timer, delay timer) | Engine `ZoneActor` / `ProjectileActor.fuse_remaining_ticks` (60Hz `DET-04`) + game-layer tick counters in `game_ext`. |
| `P-46` (Global event scheduler) | Engine `GlobalEventRequest` / `GlobalEventEnvelope` with `instance_id` ([`global-events.md`](../engine/mesh-controller/global-events.md)). |
| `P-47`–`P-51` (Corpse registry, stagger bar, resource-burn, multi-charge pool, desperation cost) | Game-layer inside `game_ext` / `SpawnEntityDirective` (`instance_id`, bit-63 transient actors). |
| `P-52` (Asymmetric team-rendering / true stealth) | **Baked-in engine addition (§2.2 #2):** `filter_ext_for_observer -> option<bytes>`. |
| `P-53` (Entity suspension) | Game-layer state in `game_ext` + `EntityCore.is_active = false` (skips kinematics/collision/zones/projectiles/GlobalEvent/AI while invoking `tick_entity` for finite TTL watchdog auto-unsuspension; pinning/durable recovery **deleted**, §4). |
| `P-54`–`P-55` (Group choice aggregator, concentration intercept) | Game-layer inside Option A2 `resolve_tick_actions` / `resolve_post_hit_reactions`. |
| `P-56` (Spatial instance forking) | **Baked-in engine addition (§2.2 #3):** stateless `instance_id: u32` isolation across engine state and wire types. |
| `P-57` (Polyline collision generator) | Game-layer decomposition into bounded `ZoneActor` / `SpawnObstacleDirective` segments. |
| `P-58` (Container/vehicle logic) | Game-layer carried-target IDs in `game_ext` + `ZoneActor.attached_entity` (atomic grouped handoff **deleted**, §4). |
| `P-59` (N-way portal network) | Game-layer `ZoneActor` trigger + `ActionOutcome.entity_mutations` updating `EntityCore.position` / `instance_id`. |
| `P-60`–`P-66` (Event cloning, projectile hijack, categorized CC immunity, movement-damage scalar, combo matrix, vulnerability window, status filter mutation) | Game-layer inside compiled Game Image / Ability DSL VM via Option A2 hooks (`resolve_tick_actions`, `resolve_post_hit_reactions`, `on_projectile_hit`, `tick_entity`). |

**Compiler ADRs (`adr/compiler/`):**
- `ADR-0001` (Bounded projectile carry roster): carried IDs live in game-layer payload; manual detonation uses engine `ActionOutcome.despawn_projectiles`.
- `ADR-0002` (Shield absorb -> resource -> offense loop): game-layer VM composition in `resolve_post_hit_reactions` / `on_projectile_hit`.
- `ADR-0003` (Category-scoped cleanse): game-layer `game_ext` status filter mutation.
- `ADR-0004` (Late-bound actor transit): game-layer `entity_mutations` / `ProjectileActor` velocity updates.
- `ADR-0005` (Combo-field replacement): game-layer `despawn_entities` + `spawn_zones` / `spawn_entities` sequencing in `ActionOutcome`.
- `ADR-0006` (Control-projection teardown callbacks): game-layer VM teardown hooks inside `resolve_tick_actions` / `tick_entity` + `despawn_entities` / `despawn_projectiles`.
- `ADR-0007` (Target-side status consumption for mass detonation): composes directly on engine `GlobalEventRequest` / `on_global_event` (`instance_id`-filtered).

---

## 4. Permanently Deleted `docs-core/01-*` Distributed Clauses

The following legacy clauses are **permanently deleted** and MUST NOT be implemented:

- **`P-56`:** Secondary `instance_r_tree`, atomic multi-entity admission rollback, and Split pinning for pocket arenas (replaced by stateless `instance_id: u32`).
- **`P-53`:** `is_suspended` Arbiter pinning and durable crash recovery for suspended shells (v1 uses [`ADR-0005`](0005-v1-arbiter-crash-model.md) total-loss on crash).
- **`P-58`:** Atomic grouped multi-entity handoff and serialized carried entity blobs across handoffs (only IDs/game-layer state travel).
- **`P-29` / `P-30`:** Kernel-level `ControlOverride`, `InputMultiplexConfig`, and primary-Arbiter control coordinator.
- **`docs-core/04-*`:** Wall-clock timeouts inside simulation, string entity IDs, `1000`-scale fixed ints, `StageOutcome`, `DeferredEvent`, and `04-3` post-cutover write compensation.
