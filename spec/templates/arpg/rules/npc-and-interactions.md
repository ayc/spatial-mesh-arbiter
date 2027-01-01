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
| **`NeutralMonster`** | Arbiter-local (`T1LaneCreep` static, 10 Hz engaged / 5 Hz idle) | PvE combat, area denial, reward loop | Aggro radius + recent damage/heal threat (§3) | Corpse loot window, then cleanup | Combat; explicit content flags only |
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

- **Threat generation (`q32_32`):** Stored in transferable [`ArpgNpcExt.npc_threat`](../../../schemas/templates/arpg/stats.yaml) (`NpcThreatState` with `spawn_origin`, `current_aggro_target`, `is_leashing`, `threat_table` `max_len: 8`) alongside `participants: vec<ParticipantContribution>` (`max_len: 64`, `24` B/entry with `damage_dealt` + `healing_done`, deterministic eviction keeping top `64` by `((damage_dealt + healing_done) DESC, entity_id ASC)`). Damage adds `fx_mul_floor_sat(damage_q32, fx_from_str("1.0"))`; threat-visible healing within `aggro_radius` adds `fx_mul_floor_sat(heal_q32, fx_from_str("0.5"))`; taunts set attacker threat to `fx_add_sat(fx_mul_floor_sat(max_threat, fx_from_str("1.1")), taunt_flat_bonus)`, where `taunt_flat_bonus` comes strictly from the taunt ability's Data Epoch effect entry (default `fx_from_i32(100)` when unspecified). **Overflow policy:** when `threat_table` holds `8` entries and a new attacker's threat is strictly greater than the table minimum, evict the lowest-threat entry (tie-break highest `entity_id`) and insert the new entry; otherwise reject the insert.
- **Decay & swap hysteresis:** After `180` consecutive ticks (`3` seconds) without threat gain on a target (`current_tick - last_gain_tick >= 180`), decay threat by `"0.01"`/tick (`fx_sub_sat`, floor `"0.0"`). Re-target away from the current aggro holder ONLY when a challenger exceeds `current_target_threat * "1.10"` (`10%` swap hysteresis), tie-breaking equal threats by **ascending `EntityId`** (`DET-02`).
- **Leash & `Evade/Leash` return:** Leash distance is measured strictly from `spawn_origin` (`fx_hypot_floor(pos - spawn_origin) > max_leash_distance`). Entering `Evade/Leash` clears `threat_table`, sets `is_leashing = true` and `is_invulnerable = true`, resets `hp = max_hp`, and navigates back to `spawn_origin` before dropping `is_leashing` and invulnerability.

### 3.2 Canonical NPC & Spawn Data Asset Formats (`T3-06`)

Inside each Data Epoch immutable asset bundle (`game_schema_version = 6`), NPC definitions reside in `data/npcs.json` and world spawn points in `data/spawns.json` (zero floats, all fractional values stored as `q32_32` integer bits):
- **`data/npcs.json`:** `archetypes[]` entries containing `archetype_id: u32`, `npc_tier` (`T0CombatCritical..T3SocialStatic`), `base_attributes` (`PrimaryAttributes`), `max_hp: i64`, `move_speed_q32_32: i64`, `aggro_radius_q32_32: i64`, `leash_radius_q32_32: i64`, `ability_ids: vec<u32>`, and `orphan_ttl_ticks: u32`.
- **`data/spawns.json`:** `spawns[]` entries containing `spawn_id: u32`, `archetype_id: u32`, `position_x_q32_32: i64`, `position_y_q32_32: i64`, `respawn_ticks: u32`, `wave_group: option<u32>`, `wave_delay_ticks: u32`, `trigger_conditions` (optional list of `time_of_day_range`, `zone_owner_faction`, or `event_flag_id` predicates evaluated off-tick/at reset), and `patrol_waypoints: vec<(i64, i64)>`. Spawns sharing a `wave_group` fire together in ascending `spawn_id` order after `wave_delay_ticks` and respawn only after all members of the wave group are dead/despawned.
- **Compilation pipeline:** Off-tick Meta asset loaders parse and checksum these files during `PrepareDataEpoch`, and `build_initial_entity` / zone spawners compile initial `EntityCore` and [`ArpgNpcExt`](../../../schemas/templates/arpg/stats.yaml) blobs (`EntityCore.archetype_id == COMBAT_NPC_ARCHETYPE_ID = 100003`, `monster_type_id = archetype_id`, `npc_threat = NpcThreatState { spawn_origin, ... }`, empty `participants` `max_len: 64`) without blocking `tick()` (`NO-IO-01`).

Reference JSON entries appear in [`../data/sample_abilities.json`](../data/sample_abilities.json).

### 3.3 Archetype Extension Dispatch, Ghost Summary & Retained Epochs

- **`filter_ext_for_observer(subject_id, observer_id, archetype_id, subject_ext)`:** Dispatches strictly on `EntityCore.archetype_id`:
  - Player (`0`): decodes `ArpgEntityExt`; returns full payload (`<= 3737 B`) for `subject_id == observer_id`, compact `ArpgEntityDelta` (`<= 68 B`) for remote observers (redacting private cooldowns and stealth state).
  - World loot (`WORLD_LOOT_ARCHETYPE_ID = 100001`): decodes `ArpgWorldLootExt` (`<= 3118 B`); exposes drop metadata and eligibility without internal claim buffers.
  - World interactable (`WORLD_INTERACTABLE_ARCHETYPE_ID = 100002`): decodes `ArpgInteractableExt` (`<= 1010 B`); exposes `interactable_id`, `interactable_kind`, and `is_consumed` without internal `pending_claims`.
  - Combat NPC (`COMBAT_NPC_ARCHETYPE_ID = 100003`): decodes `ArpgNpcExt` (`<= 3798 B`); projects compact `ArpgEntityDelta` (`<= 68 B`) omitting private `npc_threat` and `participants`.
- **`summarize_ext_for_ghost(entity_id, archetype_id, ext)`:** Emits a bounded opaque `game_ext_summary` (`<= 128 B`) carrying `archetype_id`, `faction_id`, `is_dead`, `is_invulnerable`, and canonical `TargetFilterTag` flags so neighbor Arbiters filter Ghost targets without inspecting `game_ext` (`BOUND-01`).
- **`entity_retained_data_epochs(entity_id, ext)`:** Scans `active_cast.data_epoch` and `active_effects[*].data_epoch` on `ArpgEntityExt` / `ArpgNpcExt` (returning empty for `ArpgWorldLootExt` / `ArpgInteractableExt`) so Step 0 retains pinned epochs safely.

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

### 4.3 Bounded Cross-Seam Contention Lock Window (`T1-04` Resolution)

Single-winner contention resolves deterministically across both local and remote claimants without blocking locks (`NO-IO-02`) using a bounded arbitration window (`CLAIM_WINDOW_TICKS = 2`, zero new engine callbacks):

- **Window buffering & deferred intake (`ArpgWorldLootExt` & `ArpgInteractableExt`):** Claimable world loot (`ArpgWorldLootExt`, `EntityCore.archetype_id == WORLD_LOOT_ARCHETYPE_ID = 100001`) and chests/shrines/doors (`ArpgInteractableExt`, `EntityCore.archetype_id == WORLD_INTERACTABLE_ARCHETYPE_ID = 100002`, `1010 B` incl. 2B prefix) persist `pending_claim_resolve_tick: option<u64>` and `pending_claims: vec<PendingClaimEntry>` (`max_len: 16`, carrying `claim_id`, `proposal_event_id`, `claimant_entity_id`, `claimant_character_id`, `is_remote`, `source_arbiter_id` populated from engine `OpaqueRelay.source_arbiter_id`). When the first claim (Step 4 deduplicated remote `ArpgRelayPayload::ClaimRequest` or Step 5 local `LOOT_CLAIM_WORLD_DROP` `"0x0115"` / `WORLD_INTERACT_ENTITY` `"0x0114"`) arrives at tick `T`, the owning Arbiter sets `pending_claim_resolve_tick = Some(T + 2)` and buffers claims arriving during `T .. T + 2`. For local claims targeting a locally owned object, `resolve_game_action` returns **`ActionOutcome.deferred_pending = true`** (no premature `ActionAck` and no terminal `outcome_code = 0` yet, so retries coalesce cleanly). For same-tick capacity enforcement, **Step 4 remote claims are strictly admitted before Step 5 local claims**. Overflow beyond `16` entries rejects immediately with `ArpgRejectReason::CONFLICT` (`"0x0103"`, `MEM-01`, `NET-01`).
- **Remote claim correlation (Arbiter A ↔ Arbiter B):** When Arbiter A receives a local client claim (`LOOT_CLAIM_WORLD_DROP` or `WORLD_INTERACT_ENTITY`) targeting a remote Ghost owned by Arbiter B, Arbiter A returns **`ActionOutcome.deferred_pending = true`** and emits `ArpgRelayPayload::ClaimRequest` wrapping `ArpgClaimRelayPayload` (carrying `claim_id = proposal.event_id`, `target_entity_id`, `claimant_entity_id`, `claimant_character_id`, `claim_tick`, and `claim_kind`) to Arbiter B. When Arbiter B resolves the contention window at tick `T + 2`, it replies `ArpgRelayPayload::ClaimResult` wrapping `ArpgClaimResultRelayPayload { claim_id, target_entity_id, claimant_entity_id, won, reject_reason_code }` back to `source_arbiter_id` (Arbiter A). Arbiter A's `resolve_internal_relay` correlates `claim_id` to the deferred proposal and emits **`ActionOutcome.proposal_accepts`** (if `won == true`) or **`ActionOutcome.proposal_rejections`** (if `won == false`, with `reason_code = reject_reason_code`), guaranteeing the claimant's Edge receives **exactly ONE** terminal response (`NET-01`).
- **Resolution inside `tick_entity` (Step 6b):** Once `current_tick >= pending_claim_resolve_tick`, `tick_entity` sorts `pending_claims` in strictly ascending `(claimant_entity_id, claim_id)` order (`DET-02`). The **lowest `claimant_entity_id`** wins. **NEVER** set `ActionOutcome.rejection` on multi-loser resolution (doing so would suppress winning mutations and despawn). Instead, emit winner `entity_mutations` / `ActionOutcome.despawn_entities` alongside terminal outcomes for every local participant and remote reply: local winner via **`ActionOutcome.proposal_accepts`** (`ProposalAcceptance { event_id: proposal_event_id, target_entity: claimant_entity_id }`), local losers via **`ActionOutcome.proposal_rejections`** (`ProposalRejection { event_id: proposal_event_id, target_entity: claimant_entity_id, reason_code: ArpgRejectReason::CONFLICT }`), and remote losers via `ArpgRelayPayload::ClaimResult` (`{ claim_id, target_entity_id, claimant_entity_id, won: false, reject_reason_code: ArpgRejectReason::CONFLICT }`).
- **Award, despawn & late-claim rejection:** On a winning loot claim, the owning Arbiter verifies `ArpgWorldLootExt` eligibility (`max_len: 256`), `assigned_character_id` (if `Some`), and `despawn_tick`, emits `ArpgHardEvent::LootClaimed { drop_id, character_id, instance_id }`, removes the world-drop entity atomically via `ActionOutcome.despawn_entities` (or sets `is_consumed = true` for `ArpgInteractableExt`), and replies with `ArpgRelayPayload::ClaimResult` wrapping `ArpgClaimResultRelayPayload { won: true, reject_reason_code: 0 }` if the winner is remote. Strict causality applies: a late claim arriving at tick `T_late > pending_claim_resolve_tick` is evaluated at `T_late` (never pre-reported at an earlier tick) and receives an immediate explicit `ArpgRejectReason::CONFLICT` (`"0x0103"`) rejection (`ActionOutcome.rejection` or `ArpgRelayPayload::ClaimResult` with `won = false`, zero silent drops per `NET-01`).
- **Channeled locks & party bypass:** Channeled interactions (`WORLD_INTERACT_ENTITY` `"0x0114"`) hold a soft lock anchored by `ActiveCastState` until completion, cancel, or interrupt. Shared party drops configured with `LootDistributionMode::NeedGreed` or `MasterLoot` (mapped explicitly from `PartyLootMode`) bypass Arbiter free-claim locks while awaiting Meta's `ArpgMetaCommand::UpdateWorldLootEligibility` ([`inventory-and-loot.md`](../meta/inventory-and-loot.md) §2.2).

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
