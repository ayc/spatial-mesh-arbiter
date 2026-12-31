# ARPG NPC Archetypes & In-World Interactions

- **Status:** Normative (Resolves `T1-04`, `T3-05`, `T3-06`)
- **Invariants:** `DET-01`, `DET-02`, `DET-03`, `NO-IO-01`, `NET-01`, `MEM-01`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`NpcTier` / `NpcDecision` / `AiDirective`](../../../schemas/engine/entity_core.yaml), [`ArpgIntentId`](../../../schemas/templates/arpg/intents.yaml), [`AbilityCastPayload`](../../../schemas/templates/arpg/abilities.yaml), [`ArpgMetaRequest` / `ArpgMetaResponse`](../../../schemas/templates/arpg/meta.yaml), [`ArpgHardEvent`](../../../schemas/templates/arpg/hard_events.yaml)
- **Related Specs:** [`../../../engine/spatial-arbiter/npc-runtime.md`](../../../engine/spatial-arbiter/npc-runtime.md), [`ability-framework.md`](./ability-framework.md), [`../data/sample_abilities.json`](../data/sample_abilities.json)

This specification defines ARPG NPC archetypes, their mapping onto engine-blind [`NpcTier`](../../../engine/spatial-arbiter/npc-runtime.md) scheduling, state models, threat/leash policies, NPC asset format gaps, and deterministic in-world interaction rules (loot drops, chests, shrines, vendors, and quest givers).

---

## 1. NPC Archetypes & Engine `NpcTier` Mapping

The engine assigns a static `NpcTier` (stored in `EntityCore.npc_tier`, never changed at runtime) to Arbiter-local entities, or delegates control to an external AI Node sidecar. All local NPC logic runs inside the pure `tick_local_npc` callback (`NO-IO-01`, `DET-03`), staggered deterministically by `(current_tick + ((entity_id >> 32) & 0x7FFF_FFFF)) % period == 0` in ascending `EntityId` order (`DET-02`).

| ARPG Archetype | Execution / `NpcTier` | Purpose | Threat Model | Cleanup / Despawn | Interaction Eligibility |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`LaneCreep`** | Arbiter-local (`T1LaneCreep`, 10 Hz engaged / 5 Hz march) | Deterministic lane pressure & objective pacing | Nearest hostile in lane corridor; objective fallback | Death timer or wave cleanup | Combat targeting only |
| **`NeutralMonster`** | Arbiter-local (`T0CombatCritical` engaged / `T1LaneCreep` idle) | PvE combat, area denial, reward loop | Aggro radius + recent damage/heal threat (§3) | Corpse loot window, then cleanup | Combat; explicit content flags only |
| **`BossEncounter`** | External AI Node (`T0CombatCritical`, 15 Hz replication) | Scripted multi-phase encounter | Phase targets + threat table tie-breakers (§3) | Boss loot policy + `MonsterDied` | Phase-gated triggers/objectives |
| **`SummonedCombat`** | Arbiter-local (`T0CombatCritical`, 15 Hz) | Temporary pet/minion utility | Owner-assist first, hostile proximity second | Owner loss, timeout, or phase end | No service interaction |
| **`SocialServiceNPC`** | External AI Node / `T3SocialStatic` (1 Hz anchor) | Vendor, quest giver, dialogue anchor | Non-combat by default | Persistent unless scripted off | Interactable in `Idle` / `ServiceOpen` |
| **`AmbientFauna`** | Arbiter-local (`T2Ambient`, 2 Hz) | Ambience & soft world cues | Avoid-threat bias; no proactive aggro | Streaming budget / biome policy | Non-interactable unless tagged |
| **`ScriptedActor`** | AI Node or `T3SocialStatic` (1 Hz unless combat window) | Cinematic / event-driven actor | Script-defined | Event script lifecycle | Interactable only in `Interactive` |
| **Interactive Object** (`Chest`, `LootNode`, `Shrine`, `Objective`) | Static / `T3SocialStatic` (1 Hz) | Lootable drop, shrine, trigger | None | Claimed / depleted / timer | `LootInteractable` or `ObjectiveInteractable` |

---

## 2. Finite Behavior State Models

### 2.1 Combat-Capable Archetypes

States: `Idle`, `Patrol/March`, `AcquireTarget`, `Engaged`, `Evade/Leash`, `Dead/Corpse`, `Despawned`.

1. `Idle -> Patrol/March` when a wave/patrol route is configured.
2. `Patrol/March -> AcquireTarget` when a valid hostile enters aggro/visibility range.
3. `AcquireTarget -> Engaged` once range/path resolution succeeds.
4. `Engaged -> Evade/Leash` when target invalidates or distance from `spawn_origin` exceeds `max_leash_distance` (§3).
5. `Evade/Leash -> Patrol/March` or `Idle` on return completion.
6. `Engaged -> Dead/Corpse` on HP reaching `0` (emits `ArpgHardEvent::MonsterDied`).
7. `Dead/Corpse -> Despawned` on corpse timer or script directive.

### 2.2 Social & Scripted Variants

- **Social (`Vendor`, `QuestGiver`):** `Idle` → `ConversationLocked` (on client lock) → `ServiceOpen` (preconditions pass) → `Idle` (close/timeout); any state → `Unavailable` (script disable).
- **Scripted:** `ScriptedControl` → `Interactive` (checkpoint release) ↔ `CinematicLocked` (cinematic start/end).

---

## 3. Threat, Leash & Asset Schemas (`T3-05`, `T3-06` Resolution)

### 3.1 Threat Table & Leash Mechanics (`T3-05`)

- **Threat generation (`q32_32`):** Damage adds `fx_mul_floor_sat(damage_q32, fx_from_str("1.0"))`; threat-visible healing within `aggro_radius` adds `fx_mul_floor_sat(heal_q32, fx_from_str("0.5"))`; taunts set attacker threat to `fx_add_sat(fx_mul_floor_sat(max_threat, fx_from_str("1.1")), taunt_flat_bonus)`.
- **Decay & swap hysteresis:** After `180` consecutive ticks (`3` seconds) without threat gain on a target, decay threat by `"0.01"`/tick (`fx_sub_sat`, floor `"0.0"`). Re-target away from the current aggro holder ONLY when a challenger exceeds `current_target_threat * "1.10"` (`10%` swap hysteresis), tie-breaking equal threats by **ascending `EntityId`** (`DET-02`).
- **Leash & `Evade/Leash` return:** Leash distance is measured strictly from `spawn_origin` (`fx_hypot_floor(pos - spawn_origin) > max_leash_distance`). Entering `Evade/Leash` clears the threat table, sets `is_invulnerable = true`, resets `hp = max_hp`, and navigates back to `spawn_origin` before dropping invulnerability.

### 3.2 Canonical NPC & Spawn Data Asset Formats (`T3-06`)

Inside each Data Epoch immutable asset bundle (`game_schema_version = 2`), NPC definitions reside in `data/npcs.json` and world spawn points in `data/spawns.json` (zero floats, all fractional values stored as `q32_32` integer bits):
- **`data/npcs.json`:** `archetypes[]` entries containing `archetype_id: u32`, `npc_tier` (`T0CombatCritical..T3SocialStatic`), `base_attributes` (`PrimaryAttributes`), `max_hp: i64`, `move_speed_q32_32: i64`, `aggro_radius_q32_32: i64`, `leash_radius_q32_32: i64`, `ability_ids: vec<u32>`, and `orphan_ttl_ticks: u32`.
- **`data/spawns.json`:** `spawns[]` entries containing `spawn_id: u32`, `archetype_id: u32`, `position_x_q32_32: i64`, `position_y_q32_32: i64`, `respawn_ticks: u32`, `wave_group: option<u32>`, and `patrol_waypoints: vec<(i64, i64)>`.
- **Compilation pipeline:** Off-tick Meta asset loaders parse and checksum these files during `PrepareDataEpoch`, and `build_initial_entity` / zone spawners compile initial `EntityCore` and `ArpgEntityExt` blobs from them without blocking `tick()` (`NO-IO-01`).

Reference JSON entries appear in [`../data/sample_abilities.json`](../data/sample_abilities.json).

---

## 4. In-World Interactions & Contention Locks

### 4.1 Interaction Classes & Canonical Intents

| Interaction Class | Examples | Primary Intent (`intents.yaml`) | Follow-Up / Meta Coordination |
| :--- | :--- | :--- | :--- |
| **`LootInteractable`** | World drops, chests, harvest nodes | `LOOT_CLAIM_WORLD_DROP` (`277` / `0x0115`) or `WORLD_INTERACT_ENTITY` (`276` / `0x0114`) | Emits `ArpgHardEvent::LootClaimed`; party rolls use `ArpgMetaRequest::LootVote` / `AssignLoot` |
| **`ObjectiveInteractable`** | Shrines, capture points, boss triggers | `WORLD_INTERACT_ENTITY` (`276` / `0x0114`) | Emits `ArpgHardEvent::ZoneCaptured` or encounter triggers |
| **`EntityInteractable`** | Vendors, quest givers, repair NPCs | `WORLD_INTERACT_ENTITY` (`276` / `0x0114`) | Opens Meta lane flows (e.g., `ArpgMetaRequest::RepairItem`, `RepairAllItems`) |

### 4.2 Strict 6-Gate Validation Order

`resolve_game_action` MUST evaluate interaction proposals in this exact order; if any gate fails, downstream gates MUST NOT run and an explicit `ActionFailed` terminal outcome MUST be returned (`NET-01`):

1. **Session / auth validity**
2. **Range and line-of-sight** (using `fx_hypot_floor` in `q32_32` where LOS applies)
3. **Target state eligibility** (currently interactable; not `Unavailable`, `Despawned`, or `CinematicLocked`)
4. **Ownership / party / quest constraints** (eligible entity list, quest prerequisites)
5. **Contention lock** (single-winner for loot/chests/claim points — §4.3)
6. **Cooldown / rate-limit gates**

### 4.3 Contention Lock Algorithm (`T1-04` Resolution)

Single-winner contention resolves deterministically without blocking locks (`NO-IO-02`):

- **Ascending `EntityId` tie-breaker:** External proposals drain in canonical ascending `EntityId` order (`tick-loop.md`, `DET-02`). For simultaneous claims on the same unowned object on the same tick, the **first** valid proposal in ascending `EntityId` order acquires the contention lock and wins; subsequent contenders in that tick receive `ActionFailed` (`RejectContended` / `ActionRejection`).
- **Lock duration & cross-seam claims:** Instant claims (`LOOT_CLAIM_WORLD_DROP` `"0x0115"`) resolve atomically inside the single tick; channeled interactions (`WORLD_INTERACT_ENTITY` `"0x0114"`) hold a soft lock anchored by `ActiveCastState` until completion, cancel, or interrupt. Proposals targeting an interactable on a neighboring Arbiter forward/relay through `OpaqueRelay` + `EventIdempotencyLedger` so only the object-owning Arbiter awards the claim.
- **`NeedGreed` & `MasterLoot` bypass:** Shared party drops configured with `PartyLootMode::NeedGreed` or `MasterLoot` bypass Arbiter contention locks and delegate voting/assignment directly to Meta Platform (`inventory-and-loot.md` §2.2).

### 4.4 Outcomes & Client Retry Guidance

| Outcome | Client Retry Policy |
| :--- | :--- |
| `Accepted` | Optimistic UI transition; await authoritative world or `ArpgMetaResponse` update. |
| `RejectedOutOfRange` | Do not retry until position or LOS changes. |
| `RejectedInvalidState` | Do not retry until target state changes. |
| `RejectedContended` | Retry later with short jittered backoff. |
| `RejectedUnauthorized` | Do not retry unless account, party, or quest state changes. |
| `RejectedRateLimited` | Retry later using backoff policy. |
| `RejectedServerBusy` | Retry later with backoff and reduced priority. |

Internal-only server actions MUST never appear as player-visible interaction options.
