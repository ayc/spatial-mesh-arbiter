# ADR-0003: Engine–Game Boundary & Field Ownership

- **Status:** Accepted
- **Date:** 2026-12-31
- **Enforces:** `BOUND-01`, `BOUND-02`, `DET-01`, `NET-04`
- **Supersedes:** `docs/1-architecture/07-framework-boundary.md` (and resolves `T2-01`)

---

## 1. Context

Legacy documentation in `docs/` mixes reusable distributed simulation concerns (60Hz R-Tree partitioning, Kinematic Dilation, Ghost replication, RUDP handoffs, idempotency ledgers) with MMO-ARPG domain types (`hp`, `OffensiveStats`, `CombatContext`, `SpellData`, guilds, loot). It also assumes Rust-specific monomorphized traits in the spec itself and exposes three incompatible `Movement` representations and conflicting `MetaRequest` scopes (`T2-01`).

This ADR locks the normative boundary between the **Spatial Mesh Engine** (`spec/engine/`, `spec/protocols/`, `spec/schemas/engine/`) and **Game Templates** (`spec/templates/<game>/`, `spec/schemas/templates/<game>/`).

---

## 2. Core Architectural Decision

1. **Engine owns space, time, transport, and neutral lifecycle.** Topology, 60Hz tick scheduling, deterministic Q32.32 kinematics, KiDi, Ghosts, projectile kinematics/handoffs, session lifecycle, and bounded queues/ledgers are 100% game-blind.
2. **Game template owns meaning.** Vitals, stats, combat math, abilities, status effects, items, loot, quests, guilds, and NPC/AI semantics live strictly in game templates.
3. **One stack, one game binary.** Each deployment compiles/links a single game template against the engine. Multi-tenant runtime game switching inside an Arbiter is out of scope.
4. **Language-neutral 14-callback `game-plugin` seam:**
   - Normative specs in `spec/engine/game-plugin/` define the Engine ↔ Game boundary strictly as **plain functions over schema-defined records and opaque byte slices (`bytes`)** (including `apply_meta_command` for durable Meta-to-Arbiter commands).
   - Rationale: Reference implementations include **Blood** (which lacks Rust-style associated types and `dyn` trait objects) as well as C, Zig, Go, and Rust.
   - Monomorphized Rust generics (e.g., `SpatialActor<G: Game>`) are an implementation optimization documented in `reference/rust/PROFILE.md`, **NOT** a normative spec requirement.

---

## 3. Reference Game Templates

| Template | Path | Purpose |
| :--- | :--- | :--- |
| **`boids-benchmark`** | `spec/templates/boids-benchmark/` | Minimal zero-RPG template (pure flocking/movement + boundary crossing) used to prove `core-math`, `wire`, `arbiter`, `edge`, `controller`, and `mesh` conformance first. |
| **`arpg`** | `spec/templates/arpg/` | Full reference MMO-ARPG template housing all gameplay rules migrated from `docs/3-gameplay-systems/` and ARPG Meta services. |

---

## 4. Pre-v1 Intent ID Reallocation (`u16`)

Because the pre-v1 specification is unpublished, legacy decimal/unquoted IDs in `docs/2-contracts-and-interfaces/02-intent-taxonomy.md` are retired and reallocated cleanly as canonical `u16` values written as **quoted hex strings** in YAML (`spec/schemas/META.md` §1):

| Range | Owner | Canonical Assignments |
| :--- | :--- | :--- |
| `"0x0000"–"0x00FF"` | **Engine** (reserved across all templates) | `"0x0001"` = `engine.movement` (`SIMULATION`)<br>`"0x0002"` = `engine.logout` (`CONTROL` / engine `SESSION`)<br>`"0x0010"` = `engine.ping` (`CONTROL`)<br>`"0x0011"` = `engine.pong` (`CONTROL`)<br>`"0x0012"` = `engine.telemetry` (`CONTROL`, non-authoritative) |
| `"0x0100"–"0xFFFF"` | **Game Template** (e.g., `arpg`, `boids-benchmark`) | Owned and registered per game template in `spec/schemas/templates/<game>/intents.yaml`. |

---

## 5. Canonical Two-Stage `Movement` Shape

This ADR resolves the three incompatible legacy movement shapes (retired `ActionPayload` position/velocity/rotation, retired `EngineAction` direction/speed-multiplier, and retired `SimulationInput` movement/aim/buttons) into two distinct, non-overlapping wire stages:

| Stage | Record Name | Fields | Validation & Authority |
| :--- | :--- | :--- | :--- |
| **Client → Edge** | `ClientMovementInput` | `client_seq`, `move_dir_x`, `move_dir_y`, `aim_x`, `aim_y`, `flags` | Zero-trust client intent (`"0x0001"` / `engine.movement`). |
| **Edge → Arbiter** | `EngineMovementProposal` | `entity_id`, `client_seq`, `client_tick`, `position`, `velocity`, `facing`, `aim_x`, `aim_y`, `flags` | Edge-predicted step validated by Arbiter against `EntityCore.move_speed` (m/s) and `static_grid`. |

---

## 6. Field-by-Field Ownership Appendix (Boundary Leak Settlement)

Every legacy boundary leak between `docs/1-architecture/` and `docs/2-contracts-and-interfaces/` is settled below.

### 6.1 `EntityCore` vs. Game `EntityExt`

| Component | Owner | Exact Fields | Notes / Removed Leaks |
| :--- | :--- | :--- | :--- |
| `EntityCore` | **Engine** (`engine.entity_core`) | `entity_id`, `position`, `velocity`, `facing`, `knockback_vel`, `move_speed`, `weight`, `time_scale`, `radius`, `last_movement_tick`, `is_active` (`bool`), `movement_class`, `group_tag`, `npc_tier`, `edge_node_id`, `edge_udp_endpoint`, `session_id`, `last_acked_client_seq`, `handoff_seq`, `logout_fuse_ticks` | Strictly spatial, kinematic (`m` and `m/s`), routing (including multi-Edge UDP endpoint failover), and neutral lifecycle. Engine homing, collision, and simulation checks inspect `is_active` instead of `is_dead`; engine owns the wilderness/crash `logout_fuse_ticks`. |
| `EntityExt` (`game_ext`) | **Game Template** (`templates.arpg`, opaque `bytes` to engine) | `hp`, `max_hp`, `resource`, `max_resource`, `level`, `faction_id`, `is_dead`, `offensive` (`OffensiveStats`), `defensive` (`DefensiveStats`), `active_effects`, `cooldowns`, `secondary` (`SecondaryAttributes`), `is_invulnerable`, `resurrect_window_ticks` | Never read by engine physics, Ghosts, or handoff serialization; carried opaquely across splits, merges, and boundary handoffs. |

### 6.2 `ProjectileActor`

| Owner | Exact Fields | Notes / Removed Leaks |
| :--- | :--- | :--- |
| **Engine** (`engine.entity_core`) | `projectile_id`, `owner_id`, `position`, `velocity`, `collision` (`CollisionGeometry`), `homing_target`, `max_turn_rate_rad_per_tick`, `pierce_remaining`, `detonate_on_impact`, `hit_entities`, `fuse_remaining_ticks`, `ttl_ticks`, `origin_arbiter_id`, `handoff_seq`, `impact_sequence`, `data_epoch`, `game_payload` (`bytes`) | Engine runs steering (targeting `EntityCore.is_active`), swept collision, boundary handoffs (fenced by monotonic `handoff_seq`), and fuse/lifetime expiry. Legacy embedded `spell_data: SpellData`, `damage_origin`, and `proc_depth` are **removed** from engine; ARPG packs `CombatContext` / ability metadata inside `game_payload` (never a full `SpellData` dictionary). |

### 6.3 `ControllerCommand::ExecuteGlobalEvent`

| Owner | Exact Fields | Notes / Removed Leaks |
| :--- | :--- | :--- |
| **Engine Controller** (`engine.entity_core` / `engine.envelopes`) | `GlobalEventEnvelope`: `event_id`, `caster_id`, `execute_at_tick`, `center`, `collision` (`CollisionGeometry`), `data_epoch`, `payload` (`bytes`) | Legacy `context: CombatContext`, `ability_id`, and game-specific `target_filters` are **removed** from Controller schemas and packed opaquely inside `payload`. |

### 6.4 `ai_node.proto` (`EntityState` & Sidecar Actions)

| Owner | Exact Fields | Notes / Removed Leaks |
| :--- | :--- | :--- |
| **Engine AI Sidecar** (`engine.ai_node`) | `EntityState`: `entity_id`, `position`, `velocity`, `rotation`, `is_active`, `game_state` (`bytes`) | Legacy `hp`, `max_hp`, `resource`, `max_resource`, `active_buff_ids`, and `is_dead` are **removed** from `ai_node.proto`. Discrete AI action submissions carry game-defined `intent_id` + opaque `game_payload: bytes` (no `spells`, `abilities`, or `consumables` in the engine proto). |

### 6.5 `MetaRequest` & Session Lifecycle (Resolves `T2-01`)

| Operation | Owner & Lane | Wire Representation | Notes |
| :--- | :--- | :--- | :--- |
| `RequestLogout` | **Engine** (`CONTROL` or engine `SESSION` lane, `"0x0002"` / `engine.logout`) | Engine session-lifecycle request | Triggers engine session teardown / logout fuse notification to the template. |
| Remaining Meta variants (`SendChatMessage`, `MoveInventoryItem`, `EquipItem`, guilds, parties, friends, loot votes, moderation, LFG, recovery inbox) | **ARPG Template** (`META` lane + `GameMetaCommand`) | `game_meta_payload: bytes` (`META`) and `MeshInternalEvent::GameMetaCommand` -> callback #14 `apply_meta_command` | Engine Edge Node authenticates/injects trusted `character_id` and forwards opaque bytes to Meta Platform; durable state mutations back to live entities dispatch via `GameMetaCommand` without exposing domain schemas to the engine. |

---

## 7. Consequences

- `spec/schemas/engine/*.yaml` and `spec/schemas/engine/ai_node.proto` stay 100% free of RPG identifiers (`BOUND-01`).
- `boids-benchmark` can exercise the entire distributed mesh (`core-math` → `mesh`) without implementing stats, items, or combat.
- Gap `T2-01` is resolved at the architecture level; remaining ARPG-only gaps (`T1-*`, `T3-05`, `T3-06`, `T3-10`) are isolated to `spec/templates/arpg/`.
