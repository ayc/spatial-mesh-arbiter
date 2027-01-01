# Arbiter-Local NPC Runtime & Directive Scheduling

- **Status:** Normative
- **Invariants:** `DET-01`, `DET-02`, `DET-03`, `DET-04`, `NO-IO-01`, `MEM-01`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`NpcTier` / `NpcDecision` / `AiDirective` / `EntityCore`](../../schemas/engine/entity_core.yaml), [`CommanderBinding` / `CreepDirective`](../../schemas/engine/envelopes.yaml), [`EntityId` / `Vec2F`](../../schemas/engine/primitives.yaml)
- **Related Specs:** [`tick-loop.md`](tick-loop.md), [`kinematics-collision.md`](kinematics-collision.md), [`../game-plugin/interface.md`](../game-plugin/interface.md)

---

## 1. Scope & Game-Blind Boundary (`BOUND-01`)

This document specifies the engine-level scheduling, pure callback invocation, and `AiDirective` override lifecycle for Arbiter-local autonomous entities during Step 6 of [`tick-loop.md`](tick-loop.md).

The engine is 100% blind to game-specific entity archetypes, behavior trees, aggro tables, or faction logic. All autonomous semantics reside inside the linked game template's `tick_local_npc` implementation ([`../game-plugin/interface.md`](../game-plugin/interface.md)). External AI sidecars connect as standard proposing clients through the AI Node interface and share the exact same Arbiter ingress pipeline as human sessions.

---

## 2. Static `NpcTier` Cadence Scheduling

Every Arbiter-local autonomous entity stores its static `NpcTier` in `EntityCore.npc_tier = Some(tier)` ([`spec/schemas/engine/entity_core.yaml`](../../schemas/engine/entity_core.yaml); `None` for player-controlled entities) at spawn time. Runtime promotion or demotion between tiers (or between Arbiter-local and external AI Node control) MUST NOT occur.

| `NpcTier` | Tag | Decision Cadence (`tick_local_npc`) | Velocity Update / Kinematic Step | Replication Cadence (Near/Mid/Far) | Scheduling Rule |
| :--- | ---: | :--- | :--- | :--- | :--- |
| **`T0CombatCritical`** | `0` | `15 Hz` (`4` ticks) | `60 Hz` Euler step (`15 Hz` velocity refresh) | `15 / 8 / 2 Hz` (**`>= 8 Hz`** near-field floor) | Boss phases, high-threat combat actors; highest scheduling and replication priority. |
| **`T1LaneCreep`** | `1` | `10 Hz` (`6` ticks) | `60 Hz` Euler step (`10 Hz` velocity refresh) | `10 / 5 / 1 Hz` | Lane creeps and active combat waves (`5 Hz` idle/march cadence allowed by template). |
| **`T2Ambient`** | `2` | `2 Hz` (`30` ticks) | `60 Hz` Euler step (`2 Hz` velocity refresh) | `5 Hz` / event-only | Ambient fauna and background world actors; first to degrade under bandwidth pressure. |
| **`T3SocialStatic`** | `3` | `1 Hz` (`60` ticks) | Static (`velocity = (0, 0)`) | Event-only + optional `1 Hz` keepalive | Vendors, quest hubs, and static service NPCs. |

### 2.1 Interest Rings & Replication Budget (Legacy Contract Restored)

Per-client NPC replication classifies visible NPCs into three distance rings with anti-flap hysteresis (`>= 250 ms` inward promote, `>= 500 ms` outward demote):

- **Near (`0–35 m`)**, **Mid (`35–80 m`)**, **Far (`80–visible_radius`, default `120 m`)**; beyond `visible_radius` not replicated unless scripted.
- **Composition with general interest rings ([`interest-management.md`](interest-management.md) §2):** These NPC cadence rings sub-schedule replication frequency *within* the observer's `interest-management.md` visibility envelope (Inner `combat_radius = 45 m`, Outer `visible_radius = 120 m`, matching `instance_id`). Entities outside `visible_radius` are excluded by both; inside `visible_radius`, `interest-management.md` governs visibility/quantization/`WorldSnapshot` caps while `npc-runtime.md` governs NPC cadence priority.
- **Hard per-client budget & deterministic `T0 -> T1 -> T2 -> T3` truncation rule (`MEM-01`):** Per-client NPC replication is capped at `32 KiB/s` and `max 64` NPC delta records per batch. When more than `64` NPC deltas are eligible on a tick, select in strict priority order: (1) lifecycle despawn/spawn events, (2) all `T0CombatCritical` entities maintaining the **`8 Hz` minimum near-field guarantee** (`T0` tier), then (3) `T1LaneCreep`, (4) `T2Ambient`, and (5) `T3SocialStatic` (sorted within each tier by ascending distance then ascending `EntityId`, `DET-02`), dropping trailing `T2`/`T3` deltas first.

### 2.2 Deterministic Staggering

To spread CPU load evenly across frames without introducing nondeterminism (`DET-03`), an entity with tier period `P` runs `tick_local_npc` on tick `current_tick` iff (extracting the 31-bit slot index from `[0 | 31-bit index | 32-bit generation]` per [`primitives.yaml`](../../schemas/engine/primitives.yaml) so entities with the same generation distribute evenly across ticks):

```text
slot_index = (entity_id >> 32) & 0x7FFF_FFFF
(current_tick + slot_index) % P == 0
```

- Entities scheduled on the same tick MUST be evaluated in **strictly ascending `EntityId` order** (`DET-02`).
- **60Hz movement invariant:** Kinematic integration (Step 7 of [`tick-loop.md`](tick-loop.md)) still executes every 60Hz tick using each entity's last committed `EntityCore.velocity`, scaled by `effective_time` ([`kinematic-dilation.md`](kinematic-dilation.md)). Sub-rate tier scheduling governs *decision frequency*, not the physics clock.

---

## 3. Pure `tick_local_npc` Execution

For each scheduled local autonomous entity with `core.is_active == true`:

1. Expose any active, unexpired `AiDirective` targeting this `entity_id` (§4) via `world.get_ai_directive(entity_id)`.
2. Invoke the pure game-plugin callback ([`../game-plugin/interface.md`](../game-plugin/interface.md)):

```text
decision: NpcDecision = tick_local_npc(ctx, entity.core, entity.game_ext, neighbors, world, recorded_rng)
```

3. Apply `decision` deterministically:
   - Update `entity.core.velocity = decision.desired_velocity` (in meters/second, clamped by `entity.core.move_speed` using `fx_hypot_floor` / `fx_div_trunc_sat` per `ADR-0001`).
   - Update `entity.core.facing = decision.facing` (radians).
   - If `decision.updated_game_ext` is `Some(bytes)`, replace `entity.game_ext = bytes` (bounded by `4096` bytes).
   - If `decision.action_intent_id` is `Some(intent_id)`, validate `intent_id >= 0x0100` (`EngineIntentId::GAME_INTENT_MIN` per [`ADR-0003`](../../decisions/0003-engine-game-boundary.md)) and invoke `resolve_game_action` using `decision.action_payload` (`max_len: 2048`) and a deterministic tick-supplied `event_id` (`DET-03`).
4. Any `ActionOutcome` produced by the entity's triggered action applies in strictly ascending `EntityId` order before the next entity is evaluated.

### 3.1 Purity Constraints (`NO-IO-01`, `DET-03`)

- `tick_local_npc` MUST NOT perform I/O, block on external AI services, read wall clocks, or draw unrecorded randomness.
- If a game template returns a velocity exceeding `entity.core.move_speed`, the engine clamps magnitude deterministically rather than dropping the tick or crashing.

---

## 4. `AiDirective` Application & TTL Expiry

An external AI Node controlling a bound coordinator entity may issue bounded opaque overrides to Arbiter-local subordinate entities using `AiDirective` / `CreepDirective` ([`entity_core.yaml`](../../schemas/engine/entity_core.yaml), [`envelopes.yaml`](../../schemas/engine/envelopes.yaml)).

### 4.1 Arbiter-Local Binding Rules

1. **Active binding required:** A `CommanderBinding` (`commander_id`, `ai_node_id`, `arbiter_id`, `region`, `bound_tick`) scopes directive authority strictly to the owning Arbiter (`binding.arbiter_id == self.arbiter_id`).
2. **Sender & target checks:** Before storing an `AiDirective` on subordinate `target_id`:
   - `commander_id` MUST exist locally with `core.is_active == true` and an active `CommanderBinding`.
   - `target_id` MUST be listed in `directive.target_entities` (`max_len: 256`) and MUST be locally owned by this Arbiter. Non-local targets are ignored cleanly.
   - `directive.issued_tick` MUST be within the valid age window (`u64_sub_sat(current_tick, directive.issued_tick) < MAX_EVENT_AGE_TICKS`).
3. **Replacement rule:** If a subordinate already holds an active `AiDirective`, a newer accepted directive (higher `issued_tick`, or tie-broken by deterministic arrival order within the tick) replaces it and resets its expiration tick.
4. **No cross-boundary migration:** When a subordinate entity transfers to another Arbiter via [`entity-handoff`](../../protocols/entity-handoff.md), its local `AiDirective` override is NOT carried across the boundary; the subordinate reverts to default `tick_local_npc` behavior on the destination Arbiter.

### 4.2 Expiration & Coordinator Failure Rules

At the start of Step 6, iterate active directive overrides in **strictly ascending `EntityId` order** (`DET-02`):

| Condition | Engine Action |
| :--- | :--- |
| **`u64_sub_sat(current_tick, directive.issued_tick) >= directive.ttl_ticks`** | Expire and delete the override; entity reverts immediately to default `tick_local_npc` behavior. |
| **Coordinator becomes inactive (`is_active == false`) or despawns** | Immediately purge all overrides whose `commander_id` matches that coordinator; subordinates revert on the current tick. |
| **Coordinator's external AI Node disconnects / crashes** | Hold existing subordinate overrides until their `ttl_ticks` expire (grace window for sidecar recovery), then revert to default behavior. Place the orphaned AI-Node-controlled coordinator entity in passive mode (zero velocity, `is_active` retained until orphan TTL expiry). |

---

## 5. Bounded State (`MEM-01`)

- Active `AiDirective` table size is bounded by the Arbiter's owned entity count (at most one active directive per subordinate `EntityId`).
- Despawning or handing off an entity MUST immediately remove its `NpcTier` schedule entry and any associated `AiDirective` or `CommanderBinding` entries.
- `AiDirective.payload` is capped at `4096` bytes (`entity_core.yaml`) and treated strictly as opaque bytes by the engine.
