# ARPG NPC Archetypes & In-World Interactions

- **Status:** Normative (Open gaps: `GAP(T1-04)`, `GAP(T3-05)`, `GAP(T3-06)`)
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
| **`NeutralMonster`** | Arbiter-local (`T0CombatCritical` engaged / `T1LaneCreep` idle) | PvE combat, area denial, reward loop | Aggro radius + recent damage/heal threat (`GAP(T3-05)`) | Corpse loot window, then cleanup | Combat; explicit content flags only |
| **`BossEncounter`** | External AI Node (`T0CombatCritical`, 15 Hz replication) | Scripted multi-phase encounter | Phase targets + threat table tie-breakers (`GAP(T3-05)`) | Boss loot policy + `MonsterDied` | Phase-gated triggers/objectives |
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
4. `Engaged -> Evade/Leash` when target invalidates or leash boundary breaks (`GAP(T3-05)`).
5. `Evade/Leash -> Patrol/March` or `Idle` on return completion.
6. `Engaged -> Dead/Corpse` on HP reaching `0` (emits `ArpgHardEvent::MonsterDied`).
7. `Dead/Corpse -> Despawned` on corpse timer or script directive.

### 2.2 Social & Scripted Variants

- **Social (`Vendor`, `QuestGiver`):** `Idle` → `ConversationLocked` (on client lock) → `ServiceOpen` (preconditions pass) → `Idle` (close/timeout); any state → `Unavailable` (script disable).
- **Scripted:** `ScriptedControl` → `Interactive` (checkpoint release) ↔ `CinematicLocked` (cinematic start/end).

---

## 3. Threat, Leash & Asset Format (Open Gaps)

- **Threat & Leash — [`GAP(T3-05)`](../../../gaps/T3-05-arpg-threat-and-leash.md):** Exact `q32_32` damage-to-threat and healing-to-threat multipliers, taunt bonuses, recent-aggro tick window, per-tick decay rate, leash anchor (spawn origin vs. nearest waypoint), return-state invulnerability/HP reset rules, target-swap hysteresis (e.g., `10%`), and ascending `EntityId` tie-breaking remain open.
- **NPC Data Asset Format — [`GAP(T3-06)`](../../../gaps/T3-06-arpg-npc-data-asset-format.md):** Canonical schema inside the Data Epoch opaque asset bundle for NPC archetype definitions, base stats, abilities, orphan TTLs, spawn points, wave composition, respawn timers, and patrol waypoint sequences remains open. Data Epoch transport and atomic swap are locked in [`data-epoch.md`](../../../engine/mesh-controller/data-epoch.md).

Sample archetype metadata appears in [`../data/sample_abilities.json`](../data/sample_abilities.json) for illustration only (not canonical until `GAP(T3-06)` closes).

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
5. **Contention lock** (single-winner for loot/chests/claim points — [`GAP(T1-04)`](../../../gaps/T1-04-arpg-contention-lock-algorithm.md))
6. **Cooldown / rate-limit gates**

### 4.3 Contention Lock Algorithm (`GAP(T1-04)`)

Single-winner contention MUST resolve deterministically without blocking locks (`NO-IO-02`). Open questions in [`GAP(T1-04)`](../../../gaps/T1-04-arpg-contention-lock-algorithm.md):

- Exact same-tick tie-breaker (ascending `EntityId` drain order vs. deterministic hash of `(entity_id, target_id, current_tick)`).
- Lock duration (single tick vs. interaction cast window) and cross-boundary claim relay over `internal_inbox`.
- Whether `PartyLootMode::NeedGreed` and `MasterLoot` bypass Arbiter contention locks and delegate directly to Meta Platform.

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
