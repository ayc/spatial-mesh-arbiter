# ARPG Global Events (Map-Wide AoE Resolution)

- **Status:** Normative
- **Invariants:** `DET-01`, `DET-02`, `DET-03`, `DET-04`, `NO-IO-01`, `MEM-01`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`ArpgGlobalEventPayload` / `ArpgZonePayload` / `CombatContext`](../../../schemas/templates/arpg/abilities.yaml), [`ArpgHardEvent` / `FactionId` / `ObjectiveRegionId`](../../../schemas/templates/arpg/hard_events.yaml), [`GlobalEventRequest`](../../../schemas/engine/entity_core.yaml), [`GlobalEventEnvelope`](../../../schemas/engine/envelopes.yaml)
- **Related Specs:** [`../../../engine/mesh-controller/global-events.md`](../../../engine/mesh-controller/global-events.md), [`../../../engine/game-plugin/interface.md`](../../../engine/game-plugin/interface.md), [`combat-pipeline.md`](./combat-pipeline.md), [`ability-framework.md`](./ability-framework.md), [`../data/sample_abilities.json`](../data/sample_abilities.json)

This specification defines how the ARPG template escalates oversized abilities and executes synchronized map-wide effects inside `GamePlugin::on_global_event`. Engine routing, R-Tree fan-out, `execute_at_tick` scheduling, split/merge transfer, and Kinematic Dilation rules are owned by [`engine/mesh-controller/global-events.md`](../../../engine/mesh-controller/global-events.md).

---

## 1. Escalation & Payload Construction

Designers do not mark spells as "global" manually. Whenever a cast ability's `SpellData.geometry` max extent exceeds the local Arbiter's resolution range (`MAX_SPELL_RANGE`), the originating Arbiter escalates it automatically:

1. **Abort local damage:** Do not evaluate local victims directly or broadcast peer-to-peer (`TTL=1` border rule).
2. **Phase 1 Pre-Roll on origin Arbiter:** Using the caster's authoritative `ArpgEntityExt` (base `OffensiveStats` + active `StatModifier` layers) and `recorded_rng`, construct the finalized [`CombatContext`](../../../schemas/templates/arpg/abilities.yaml) stamped with `data_epoch = current_data_epoch`, `damage_origin = DirectCast` (or `Environmental`), and `proc_depth = 0`.
3. **Pack `ArpgGlobalEventPayload`:** Encode the canonical record from [`abilities.yaml`](../../../schemas/templates/arpg/abilities.yaml) as opaque `payload: bytes` (`max_len: 4096`):
   - `ability_id`: source `SpellData` identifier (also lets clients trigger matching map-wide VFX/weather).
   - `caster_id`: originating `EntityId` for kill credit, threat attribution, and PvP faction checks.
   - `context`: finalized Phase 1 `CombatContext`.
   - `pulse_interval_ticks`: optional period for spawning persistent local `ZoneActor`s.
   - `duration_ticks`: optional lifetime for persistent local `ZoneActor`s.
   - `target_filters`: optional tag/category filter list (`max_len: 16`, e.g., structure-only targeting).
4. **Emit `GlobalEventRequest`:** Append the request (`event_id`, `center`, `collision`, `lead_time_ticks`, `data_epoch`, opaque `payload`) to `ActionOutcome.global_event_requests`. If the Mesh Controller TCP link is unavailable, the engine fails closed with `ActionFailed` (`NET-01`) so the caller can roll back resource/cooldown expenditure.

---

## 2. Execution Inside `GamePlugin::on_global_event`

On `current_tick >= event.execute_at_tick`, after the engine resolves `event.data_epoch` (against the active or retained `previous_active_epoch` handle per [`data-epoch.md`](../../../engine/mesh-controller/data-epoch.md) §5) and gathers matching active local entities in **strictly ascending `EntityId` order** (`DET-02`), the Arbiter invokes `on_global_event(ctx, event, affected_entities, chunk_index, total_chunks, world, recorded_rng)` in deterministic contiguous chunks of up to `256` entities per invocation (always calling `chunk_index = 0` once even if `affected_entities` is empty):

1. **Decode & verify payload:** Parse `ArpgGlobalEventPayload` from `event.payload` strictly (verifying `game_schema_version == 6`); reject malformed frames without partial mutation (`NET-04`). Confirm `payload.context.data_epoch == event.data_epoch`.
2. **Persistent zone-spawning branch (`duration_ticks > 0` and `pulse_interval_ticks > 0`):** Branch FIRST on `if duration_ticks is Some(d) and d > 0 and pulse_interval_ticks is Some(p) and p > 0`:
   - **Chunk 0 (`chunk_index == 0`):** Emit **exactly one** local `ZoneActor` descriptor in `ActionOutcome.spawn_zones` carrying `ArpgZonePayload` (`payload.context`, `apply_on_enter`, `refresh_effect`, `target_filters`). Never run instantaneous victim hits on persistent events.
   - **Subsequent chunks (`chunk_index >= 1`):** Return an **empty no-op `ActionOutcome`** (NEVER fall through into the instantaneous-hit branch below, preventing duplicate hits on `> 256`-entity cells).
   - **Single-owner seam rule (`projectiles.md` §3.2):** If the event is radius-bounded (`radius <= cell_ghost_margin`), spawn ONE `ZoneActor` (`local_clipped_only = false`) strictly on the center-owning Arbiter (evaluating local + Ghost victims via `OpaqueRelay`). If wide/multi-cell (`radius > cell_ghost_margin` or multi-cell `Box`), spawn one persistent `ZoneActor` per intersecting Arbiter with **`ZoneActor.local_clipped_only = true`** (evaluating only locally owned active entities, skipping Ghosts, and replicating cleanly to intersecting child cells on split), guaranteeing every entity across the mesh is pulsed **at most once per interval**.
3. **Instantaneous target iteration (`duration_ticks` or `pulse_interval_ticks` is `0` or `None`, `DET-02`):** Process every chunk `0..total_chunks - 1`, iterating `affected_entities` in ascending `EntityId` order:
   - **Target filtering:** If `payload.target_filters` is non-empty, skip entities lacking a matching canonical `TargetFilterTag` (for example, skipping players during a structure-only siege event).
   - **Self/faction guard:** Apply ability targeting rules using `payload.caster_id` and `victim_ext.faction_id` where relevant.
   - **Combat resolution:** Pass `payload.context` and the target's `victim_core` / `victim_ext` into the deterministic 13-step Phase 2 pipeline ([`combat-pipeline.md`](./combat-pipeline.md) §2). Defenses remain authoritative: invulnerable players survive wipe mechanics, resistance mitigates elemental waves, and evasion/block apply normally.
   - **Commit mutations:** Record updated `ArpgEntityExt` and `EntityCore` entries into `ActionOutcome.entity_mutations` (preserving ascending `EntityId` order).
4. **Hard-event emission:** Append all resulting durable events into `ActionOutcome.hard_events` (see §3).
5. **Client VFX telemetry:** Emit compact `downstream_notifications` referencing `payload.ability_id` so Edge Nodes render screen shake, weather overrides, or nova effects consistently.

---

## 3. `ArpgHardEvent` Emission Rules

Global events and encounter scripts emit committed domain events from [`hard_events.yaml`](../../../schemas/templates/arpg/hard_events.yaml) strictly off-tick via `ActionOutcome.hard_events` (`NO-IO-01`):

| Variant | Tag | Emission Trigger |
| :--- | ---: | :--- |
| `PlayerDied` | `0` | Player HP reaches `0` during Phase 2 resolution (`killer: option<EntityId>`, `victim`). |
| `MonsterDied` | `4` | Monster or world boss HP reaches `0` (`killer`, `monster_id`, `monster_type_id: u32`, `location: Vec2F`, `participants: vec<ParticipantContribution>` capped at `64`). |
| `ZoneCaptured` | `3` | Objective global/encounter event completes faction ownership transfer (`faction: FactionId`, `region: ObjectiveRegionId`, `captured_by`). |
| `BossSpawned` | `5` | World event or script instantiates a boss entity (`boss_id`, `boss_type_id: u32`, `location: Vec2F`, `spawn_tick`). |

The Meta Event Bus consumer handles these durably via `GamePlugin::handle_hard_event` outside the 60Hz loop.

---

## 4. Kinematic Dilation & Reference Scenarios

Per [`engine/mesh-controller/global-events.md`](../../../engine/mesh-controller/global-events.md) §3 (`DET-04`), scheduled global events always execute at `execute_at_tick` regardless of cell `dilation_factor`. ARPG callbacks MUST NOT scale or defer `execute_at_tick` by local dilation.

Concrete data-driven examples live in [`../data/sample_abilities.json`](../data/sample_abilities.json):

| Scenario | Pattern | Key Mechanism |
| :--- | :--- | :--- |
| **Boss Wipe Mechanic** (`BOSS_APOCALYPSE_WAVE`) | Instant wide-radius `Shadow` blast | Full `CombatContext` preserves target resistance and `is_invulnerable`. |
| **Weather Shift** (`EVENT_WINTER_BLIZZARD`) | Zero-damage `Cold` debuff wave | Applies `status_effect_id` (`EFFECT_CHILLED_SLOW`); `ability_id` drives snow VFX. |
| **Bridge Collapse** (`SIEGE_DESTROY_BRIDGE`) | Delayed `TrueDamage` box | Uses `target_filters` (structure tag only); players standing nearby take zero damage. |
| **Zone Denial Ring** (`ARENA_POISON_GAS`) | Persistent `StationaryZone` | Single global event spawns local pulsing `ZoneActor`s (`60`-tick interval, `3600`-tick duration). |
