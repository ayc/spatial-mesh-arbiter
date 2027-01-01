# Engine ↔ Game Plugin Interface

- **Status:** Normative (Phase 1 Pilot)
- **Authority:** [`ADR-0003`](../../decisions/0003-engine-game-boundary.md)
- **Invariants:** `BOUND-01`, `BOUND-02`, `DET-01`, `DET-02`, `DET-03`, `NO-IO-01`, `NO-IO-02`, `MEM-01`
- **Referenced Schemas:** [`engine.primitives`](../../schemas/engine/primitives.yaml), [`engine.config`](../../schemas/engine/config.yaml), [`engine.entity_core`](../../schemas/engine/entity_core.yaml)

This document defines the language-neutral seam between the **Spatial Mesh Engine** and a single linked **Game Template** (for example, [`boids-benchmark`](../../templates/boids-benchmark/spec.md)).

---

## 1. Contract Principles

1. **Plain functions, schema records, opaque bytes.** The interface consists strictly of plain functions operating on schema-defined records (`EntityId`, `EntityCore`, `Vec2F`, `Rect`, `CollisionGeometry`) and opaque byte sequences (`bytes`). It MUST NOT require language-specific features such as associated types, dynamic dispatch objects, or trait inheritance, so Blood, Rust, C, Zig, and Go can all implement the contract directly.
2. **One stack, one game binary.** A running Arbiter, Edge Node, or Meta process links exactly one Game Template at build time. Runtime multi-game switching is out of scope.
3. **Opaque game state.** The engine carries per-entity `game_ext: bytes`, projectile `game_payload: bytes`, relay `relay_payload: bytes`, global event `event_payload: bytes`, and meta `game_meta_payload: bytes` without inspecting their contents across splits, merges, handoffs, or replication.
4. **Pure vs. effectful separation.** Callbacks executed on the 60Hz Arbiter tick or Edge ingress path MUST be pure deterministic functions (`NO-IO-01`, `DET-03`). Only Meta-tier spawn and Event Bus consumer callbacks may perform external I/O.
5. **Implementation freedom.** Languages may specialize the function table statically (for example, via compile-time generic parameters) as an optimization; such bindings are profile-local and are NOT part of this normative contract.

---

## 2. Canonical Callback Table

All simulation-path inputs and outputs use `q32_32` fixed-point values per [`ADR-0001`](../../decisions/0001-deterministic-fixed-point-math.md) and explicit `recorded_rng` inputs rather than ambient entropy (`DET-03`).

| Callback Signature | Host Context | Purity | Responsibility |
| :--- | :--- | :--- | :--- |
| `validate_game_intent(intent_id, game_payload, actor_id) -> Result<(), RejectCode>` | Edge ingress | Pure | Validates game-owned `intent_id` (range `"0x0100"–"0xFFFF"`), `game_schema_version: u16` LE prefix, and payload framing/bounds before forwarding a proposal toward an Arbiter. |
| `resolve_game_action(ctx, event_id, actor_core, actor_ext, intent_id, game_payload, world, recorded_rng) -> ActionOutcome` | Arbiter `tick()` | Pure | Evaluates a validated game intent (`event_id`, `intent_id`, `game_payload`) owned by `actor_id` with read-only spatial `world` queries and returns proposed state mutations, follow-up effects, or an explicit `ActionRejection`. |
| `resolve_internal_relay(ctx, target_core, target_ext, relay_payload, world, recorded_rng) -> ActionOutcome` | Arbiter `tick()` | Pure | Resolves an opaque cross-boundary relay delivered to a locally owned `target_id` after idempotency deduplication on `(event_id, target_id)`. |
| `on_projectile_hit(ctx, projectile, victim_core, victim_ext, world, recorded_rng) -> ActionOutcome` | Arbiter `tick()` | Pure | Resolves collision of `projectile: ProjectileActor` against a locally owned entity (`victim_ext == Some(bytes)`) or a neighbor-owned Ghost (`victim_ext == None`, returning `outgoing_relays` with the game's canonical cross-seam payload). |
| `on_global_event(ctx, event, affected_entities, chunk_index, total_chunks, world, recorded_rng) -> ActionOutcome` | Arbiter `tick()` | Pure | Resolves a scheduled `event: GlobalEventEnvelope` (`center`, `collision`, `payload`) against a deterministic ascending chunk of matching local entities (`affected_entities`, `<= 256` per call; `chunk_index` `0..total_chunks - 1`, always invoking `chunk_index = 0` once even if `len(affected_entities) == 0`). |
| `tick_entity(ctx, entity_core, entity_ext, world, recorded_rng) -> ActionOutcome` | Arbiter `tick()` | Pure | Advances per-entity periodic game state (active effects, cooldowns, inactive respawn/resurrection timers) once per 60Hz tick in Step 6b for **every owned entity** (active and inactive, inspecting `entity_core.is_active`) in ascending `EntityId` order. |
| `tick_local_npc(ctx, npc_core, npc_ext, neighbors, world, recorded_rng) -> NpcDecision` | Arbiter `tick()` | Pure | Advances a locally simulated NPC's decision state on its scheduled `NpcTier` cadence using read-only `neighbors` (ascending `EntityId`) and `world` (including `world.get_ai_directive(npc_id)`) and returns velocity, facing, optional `updated_game_ext`, and optional action intent. |
| `filter_ext_for_observer(subject_id, observer_id, archetype_id, subject_ext) -> bytes` | Interest management | Pure | Projects or redacts a subject's opaque `game_ext` bytes for a specific observer before snapshot serialization. |
| `summarize_ext_for_ghost(entity_id, archetype_id, ext) -> bytes` | Ghost broadcast | Pure | Produces a bounded opaque `game_ext_summary` (`max_len: 128`) mirrored onto border `GhostUpdate` frames (`BOUND-01`). |
| `entity_retained_data_epochs(entity_id, ext) -> vec<u32>` | Arbiter Step 0 | Pure | Returns data epochs pinned by active game state inside opaque `ext` (used alongside `can_repin_data_epoch(entity_id, ext, pinned_epoch, target_epoch) -> bool` so the engine never inspects `game_ext` bytes!). |
| `on_entity_spawned(ctx, entity_id, core, ext, spawn_metadata) -> ActionOutcome` | Arbiter `tick()` | Pure | Initializes template state after `MeshInternalEvent::SpawnEntity` inserts a new entity; optional `spawn_metadata` (`max_len: 256`) carries opaque spawn context. |
| `build_initial_entity(character_id, zone_id) -> (EntityCore, bytes)` | Meta spawn | Effectful (off-tick) | Loads persistent records and constructs the initial spatial `EntityCore` and opaque `game_ext` bytes for session spawn. |
| `handle_hard_event(event_type, payload) -> Result<(), ConsumerError>` | Meta Event Bus | Effectful (off-tick) | Processes committed game-owned hard-state events from the Event Bus outside the 60Hz loop. |
| `apply_meta_command(ctx, entity_core, entity_ext, command_type, payload, world, recorded_rng) -> ActionOutcome` | Arbiter `tick()` | Pure | Applies a deduplicated durable Meta-to-Arbiter `MeshInternalEvent::GameMetaCommand` (`command_type: u16`, `payload: bytes`) atomically inside Step 4; delivers `entity_core = None` and `entity_ext = None` for `entity_id == 0` **or** any absent local `entity_id` (never rejecting prematurely at engine ingress) so plugins can spawn world entities or emit deterministic refund/compensation hard events. |

### 2.1 Callback Context & Input Constraints

- **`intent_id` (`u16`):** Engine-reserved IDs `"0x0000"–"0x00FF"` (`engine.movement`, `engine.logout`, `engine.ping`, `engine.pong`, `engine.telemetry`) are handled directly by the engine and MUST NOT be passed to `validate_game_intent` or `resolve_game_action`.
- **`ctx` (Read-Only Tick Context):** Provides `arbiter_id: u32`, `current_tick: u64`, `data_epoch: u32`, `dilation_factor: q32_32`, `effective_time: q32_32`, `cell_bounds: Rect`, read-only `LiveConfig` knobs from [`engine.config`](../../schemas/engine/config.yaml), and pure `derive_event_id(domain_tag: bytes, origin_id: uuid, ordinal: u32) -> uuid` (`SHA-256("SMA-EVT-V1" || domain_tag || origin_id_bytes || u32_le(arbiter_id) || u64_le(current_tick) || u32_le(ordinal))[0..16]`, RFC 4122 UUIDv5 bits set). Fixed-size `<= 64 B` hashing is permitted inside `tick()` (asset-bundle SHA-256 stays strictly off-tick per `data-epoch-rollout.md`). For replicated/merged `ZoneActor` pulses, `impact_id` MUST unify with [`projectiles.md`](../spatial-arbiter/projectiles.md) §1.1 as `SHA-256("SMA-ZONE-HIT-V1" || u8(has_logical) || (logical_event_id_bytes || u16_le(logical_zone_ordinal) OR u64_le(zone_id)) || u32_le(pulse_index) || u64_le(victim_id))[0..16]` (v5 bits set). For other engine-initiated callbacks lacking a proposal UUID, pass `origin_id_bytes = u64_le(entity_id) || [0u8; 8]` and `ordinal = local_seq`.
- **`world` (Read-Only `WorldView`):** Exposes pure deterministic read-only queries against the Arbiter's committed snapshot prior to the current callback:
  - `get_entity(id: EntityId) -> option<(EntityCore, bytes)>` (locally owned entities)
  - `get_ghost(id: EntityId) -> option<(GhostUpdate, u32 /* source_arbiter_id */)>` (border Ghosts for cross-boundary targeting & `OpaqueRelay` routing)
  - `query_entities_in_geometry(origin: Vec2F, geom: CollisionGeometry) -> vec<EntityId>` (strictly ascending `EntityId`, covering local entities + non-duplicate Ghosts)
  - `has_line_of_sight(a: Vec2F, b: Vec2F) -> bool` (static geometry LOS via `static_grid.query_segment_aabb`)
  - `get_ai_directive(entity_id: EntityId) -> option<AiDirective>` (active unexpired subordinate override for `tick_local_npc`)
- **`recorded_rng`:** Deterministic pre-recorded entropy token supplied per invocation. Identical `(state, inputs, recorded_rng)` MUST produce bit-identical return values across replays and architectures (`DET-03`).
- **`affected_entities`:** Ordered strictly by ascending `EntityId` (`DET-02`). Each element carries the entity's current `EntityCore` and opaque `game_ext` bytes.
- **`validate_game_intent` scope:** Rejects malformed lengths, unknown game `intent_id` values, or out-of-range fields with a deterministic `RejectCode` without mutating session state or performing I/O.
- **`filter_ext_for_observer` determinism:** Must be pure and depend only on `(subject_id, observer_id, archetype_id, subject_ext)`. When `subject_id == observer_id`, templates typically return full `subject_ext`; for other observers, private fields may be omitted or zeroed.

---

## 3. `ActionOutcome` Semantics

Every pure Arbiter gameplay callback (`resolve_game_action`, `resolve_internal_relay`, `on_projectile_hit`, `on_global_event`, `tick_entity`, `apply_meta_command`, `on_entity_spawned`) returns an `ActionOutcome` value instead of mutating engine memory directly. The Arbiter applies the outcome after the callback returns, preserving lock-free isolation and deterministic ordering.

An `ActionOutcome` (canonical layout in [`engine.entity_core`](../../schemas/engine/entity_core.yaml)) contains an optional explicit rejection, a `deferred_pending` flag, and twelve bounded collections (each capped per `MEM-01`):

| Field | Semantics & Engine Application Rule |
| :--- | :--- |
| **`rejection`** | `option<ActionRejection>` (`reason_code: u16` in `0x0100..=0xFFFF`, `detail: string`). When `Some`, the Arbiter emits `DownstreamPayload::ActionFailed` (`reason_code = RejectReason::GameRejected`, `game_reason_code = Some(rej.reason_code)`, `NET-01`) and applies zero `entity_mutations` or spawned actors. |
| **`deferred_pending`** | `bool` (default `false`). When `true` (and `rejection == None`), the engine does NOT emit `ActionAck` and does NOT write terminal `outcome_code = 0` yet, instead tracking `event_id` as in-progress deferred so retries coalesce cleanly until `proposal_accepts` / `proposal_rejections` resolves. |
| **`proposal_accepts`** | `vec<ProposalAcceptance>` (`max_len: 16`) per-proposal terminal acceptances (`event_id`, `target_entity`) emitted when resolving deferred windows; engine writes `outcome_code = 0` and emits **exactly one** `ActionAck` per entry (`NET-01`). |
| **`proposal_rejections`** | `vec<ProposalRejection>` (`max_len: 64`) per-proposal rejections (`event_id`, `target_entity`, `reason_code`, `detail`) emitted for losing deferred proposals while still applying winner `entity_mutations` and `despawn_entities`; engine writes `outcome_code = reason_code` (`0x0100..=0xFFFF`) and emits **exactly one** `ActionFailed` per entry. |
| **`entity_mutations`** | `ordered_map<EntityId, EntityRecord>` (`max_len: 256`) of updated core kinematics (`velocity`, `knockback_vel`, `facing`, `move_speed`, `time_scale`, `is_active`, `group_tag`) and replacement `game_ext: bytes`. The engine MUST apply mutations in **strictly ascending `EntityId` order** (`DET-02`) and MUST ignore targets not owned by the executing Arbiter. |
| **`spawn_projectiles`** | `vec<ProjectileActor>` descriptors (`owner_id`, optional `homing_target`, `position`, `velocity`, `collision`, `pierce_remaining`, `fuse_remaining_ticks`, `ttl_ticks`, `origin_arbiter_id`, `data_epoch`, opaque `game_payload: bytes`). The engine allocates IDs deterministically from the tick context and simulates motion/handoffs without reading `game_payload`. |
| **`spawn_zones`** | `vec<ZoneActor>` stationary or entity-attached periodic collision regions (`owner_id`, optional `attached_entity`, `position`, `collision`, pulse schedule, `impact_sequence`, `pulse_index`, `data_epoch`, `local_clipped_only`, `logical_event_id`, `logical_zone_ordinal`, opaque `game_payload: bytes`). Enforces `MAX_ATTACHED_ZONES_PER_HOST = 8` for attached zones (`max_len: 16` unattached per callback). |
| **`outgoing_relays`** | `vec<OpaqueRelay>` directed cross-boundary messages (`source_arbiter_id` stamped by engine, `target_arbiter_id`, `event_id`, `target_id`, `impact_tick`, opaque `payload: bytes`) sent over authenticated intra-mesh RUDP (`NET-03`). The receiving Arbiter deduplicates each relay on `(event_id, target_id)` in bucket `impact_tick % 60` before calling `resolve_internal_relay`. |
| **`hard_events`** | `vec<HardEventRecord>` (`max_len: 256`) durable off-tick events (`event_id`, `topic`, `partition_key`, `event_type`, `tick`, `stack_id`, `cell_id`, `ownership_epoch`, opaque `payload: bytes`) enqueued to a bounded non-blocking channel for the Meta Event Bus publisher (`NO-IO-01`). If the outbound channel is full, backpressure metrics increment deterministically without blocking the 60Hz tick. |
| **`downstream_notifications`** | `vec<NotificationFrame>` game-defined notification frames (`target_entity`, opaque `payload: bytes`) delivered via Edge Nodes to interested clients after the tick commits. |
| **`global_event_requests`** | `vec<GlobalEventRequest>` spatial escalation requests (`event_id`, `center`, `collision`, `lead_time_ticks`, `data_epoch`, opaque `payload: bytes`) forwarded to the Mesh Controller. If the Controller RPC is unavailable, the engine emits an explicit `ActionFailed` rejection so the proposer can roll back or refund. |
| **`spawn_entities`** | `vec<SpawnEntityDirective>` (`max_len: 16`) game-blind entity spawns (`entity_id`, `archetype_id`, `pos`, `vel`, `radius`, opaque `ext_payload: bytes` `max_len: 4096`) executed in **strictly ascending `entity_id` order** (`DET-02`, supporting cell-scoped `apply_meta_command` with `entity_id == 0`). |
| **`despawn_entities`** | `vec<EntityId>` (`max_len: 64`) game-blind entity despawn directives applied in **strictly ascending `EntityId` order** (`DET-02`). |
| **`meta_requests`** | `vec<PluginMetaRequest>` (`max_len: 8`) game-blind Arbiter-to-Meta requests (`correlation_id`, `command_type`, opaque `payload: bytes` `max_len: 1024`) dispatched over the Meta transport link (`WireMessageType::PLUGIN_META_REQUEST = 15`, `ADR-0006` §2.1). |

### 3.1 Mutation Conflict & Ordering Rules

- Within a single `ActionOutcome`, duplicate mutations targeting the same `EntityId` MUST be merged deterministically or rejected according to ascending `(entity_id, mutation_index)` order before committing.
- Across multiple callbacks inside one tick, the engine drains proposals in canonical order (see [`invariants.md`](../../invariants.md) `DET-02`) and commits each callback's `entity_mutations` in ascending `EntityId` order before evaluating subsequent callbacks.
- Returned `is_active` updates govern engine homing targeting, collision filtering, and Ghost simulation immediately on the following phase; the engine never inspects `game_ext` to infer entity lifecycle state.

### 3.2 `NpcDecision` Summary

`tick_local_npc` returns an `NpcDecision` ([`entity_core.yaml`](../../schemas/engine/entity_core.yaml)) containing:

- `desired_velocity: Vec2F` (meters/second, clamped to `move_speed` and integrated with `effective_time / 60` by the engine) and `facing: q32_32` (radians).
- Optional `updated_game_ext: option<bytes>` replacement extension bytes for the NPC entity.
- Optional `action_intent_id: option<u16>` (`>= 0x0100`) and `action_payload: option<bytes>` dispatched through `resolve_game_action` on the current tick.

---

## 4. Boundary Prohibitions & Anti-Patterns

- **No ambient I/O or locks:** Pure callbacks MUST NOT open files, query databases, call RPCs, read monotonic/wall clocks, or acquire mutexes (`NO-IO-01`, `NO-IO-02`).
- **No floating-point leakage:** Game payloads and `q32_32` parameters crossing this seam MUST NOT contain `f32` or `f64` values (`DET-01`).
- **No engine parsing of game bytes:** Engine modules MUST treat `game_ext`, `game_payload`, `relay_payload`, `event_payload`, and `game_meta_payload` strictly as bounded opaque byte arrays.
- **No partial side effects on rejection:** If `validate_game_intent` returns an error or an `opaque_relays` target fails idempotency checks, the engine emits explicit rejection/drop telemetry and performs zero state mutations.
- **No game-specific types in engine code:** Shared engine schemas and callbacks MUST remain game-blind (`BOUND-01`).

---

## 5. Verification Checklist

An implementation claiming conformance with `game-plugin` MUST demonstrate:

1. Exact signature parity for all 14 callbacks (no trait-object or associated-type dependencies).
2. Deterministic bit-identical `ActionOutcome` replay when fed identical inputs and `recorded_rng`.
3. Ascending `EntityId` application order for `entity_mutations` and `affected_entities`.
4. Passing execution of [`boids-benchmark`](../../templates/boids-benchmark/spec.md) through the same engine binary seam without engine modifications.
