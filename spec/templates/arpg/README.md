# ARPG Reference Game Template

- **Status:** Normative (Phase 5 migration; open gaps listed in §4)
- **Authority:** [`ADR-0003`](../../decisions/0003-engine-game-boundary.md), [`ADR-0001`](../../decisions/0001-deterministic-fixed-point-math.md)
- **Implements:** [`spec/engine/game-plugin/interface.md`](../../engine/game-plugin/interface.md)
- **Invariants:** `BOUND-01`, `BOUND-02`, `DET-01`, `DET-02`, `DET-03`, `NO-IO-01`, `NO-IO-02`, `MEM-01`, `MEM-02`, `NET-01`, `NET-03`
- **Referenced Schemas:** [`stats.yaml`](../../schemas/templates/arpg/stats.yaml), [`abilities.yaml`](../../schemas/templates/arpg/abilities.yaml), [`intents.yaml`](../../schemas/templates/arpg/intents.yaml), [`hard_events.yaml`](../../schemas/templates/arpg/hard_events.yaml), [`meta.yaml`](../../schemas/templates/arpg/meta.yaml), [`meta_services.sql`](../../schemas/templates/arpg/sql/meta_services.sql)

This template specifies a Diablo/Path of Exile-style ARPG MMO built strictly on top of the game-blind Spatial Mesh Engine. All ARPG data shapes live in [`spec/schemas/templates/arpg/`](../../schemas/templates/arpg/); the engine carries `ArpgEntityExt`, `ArpgProjectilePayload`, `ArpgZonePayload`, `ArpgGlobalEventPayload`, `ArpgHardEvent`, and `ArpgMetaRequest` / `ArpgMetaResponse` strictly as opaque bounded byte arrays (`BOUND-01`).

---

## 1. Engine `GamePlugin` Integration

The ARPG template links into a single stack binary and implements all 10 callbacks defined in [`game-plugin/interface.md`](../../engine/game-plugin/interface.md):

| Callback | Host Context | Purity | ARPG Template Responsibility |
| :--- | :--- | :--- | :--- |
| `validate_game_intent` | Edge ingress | Pure | Validates `ArpgIntentId` (`0x0110`–`0x0117` simulation, `0x0300`–`0x0391` Meta) and payload framing/bounds; rejects internal-only `AbilityCastPayload::InternalPreparedHit` from client ingress. |
| `resolve_game_action` | Arbiter `tick()` | Pure | Evaluates `AbilityCastPayload` (`Targeted`, `GroundTargeted`, `SpawnProjectile`, `UseConsumable`, `Interact`), checks range/cooldowns/resource/CC, runs Phase 1 Pre-Roll (`CombatContext`), and emits an `ActionOutcome`. |
| `resolve_internal_relay` | Arbiter `tick()` | Pure | Decodes cross-boundary prepared hits, status spreads, and reactive procs (e.g., Thorns) after `EventIdempotencyLedger` deduplication, then runs Phase 2 mitigation. |
| `on_projectile_hit` | Arbiter `tick()` | Pure | Decodes `ArpgProjectilePayload` or `ArpgZonePayload` against the actor's pinned `data_epoch`, applies target filters, runs Phase 2 mitigation locally (`victim_ext == Some`) or emits `ArpgCrossSeamHitPayload` via `outgoing_relays` for Ghost hits (`victim_ext == None`). |
| `on_global_event` | Arbiter `tick()` | Pure | Decodes `ArpgGlobalEventPayload` on `execute_at_tick`, iterates each `<= 256`-entity chunk of `affected_entities` in ascending `EntityId` order (`DET-02`), applies mitigation/status effects, or spawns local `ZoneActor`s. |
| `tick_entity` | Arbiter `tick()` | Pure | Advances `ActiveStatusEffect` durations, pulses `ArpgDotPulsePayload` DoTs/HoTs, and ticks `resurrect_window_ticks` in Step 6b for **every owned entity** (active and inactive) in ascending `EntityId` order. |
| `tick_local_npc` | Arbiter `tick()` | Pure | Executes deterministic behavior trees for `T0CombatCritical`–`T3SocialStatic` local ARPG archetypes (lane creeps, neutral monsters, summons, ambient fauna) and honors unexpired `AiDirective` overrides via `world.get_ai_directive`. |
| `filter_ext_for_observer` | Interest mgmt | Pure | Returns full `ArpgEntityExt` for `subject_id == observer_id`; projects/redacts private fields (e.g., cooldowns, stealth-hidden entities, private resources) for other observers. |
| `build_initial_entity` | Meta spawn | Effectful | Loads character state from PostgreSQL ([`meta_services.sql`](../../schemas/templates/arpg/sql/meta_services.sql)), compiles attributes/gear into `OffensiveStats`, `DefensiveStats`, and `SecondaryAttributes`, and returns `(EntityCore, ArpgEntityExt)`. |
| `handle_hard_event` | Meta Event Bus | Effectful | Consumes committed `ArpgHardEvent` variants (`PlayerDied`, `PlayerResurrected`, `LootSpawned`, `ZoneCaptured`, `MonsterDied`, `BossSpawned`, `LootClaimed`, `PendingTransactionResult`) off-tick. |

All pure simulation-path arithmetic uses signed `q32_32` fixed-point (`i64` raw bits, `1.0 == 2^32`) and integer counts per [`ADR-0001`](../../decisions/0001-deterministic-fixed-point-math.md) (`DET-01`). Floating-point types are forbidden.

---

## 2. Specification Index

### 2.1 Gameplay Rules (`./rules/`)

| Document | Scope |
| :--- | :--- |
| [`./rules/attributes-and-stats.md`](./rules/attributes-and-stats.md) | 12 `PrimaryAttributes`, 5 `SecondaryAttributes`, `StatModifier` layering, `ArpgEntityExt` immutability (`T2-02`), `ActiveStatusEffect` ticking |
| [`./rules/combat-pipeline.md`](./rules/combat-pipeline.md) | Two-phase combat split and 11-step deterministic mitigation, absorption, leech, reactive proc, death, and telemetry pipeline |
| [`./rules/ability-framework.md`](./rules/ability-framework.md) | `SpellData` lifecycle, `ArpgIntentId` dispatch, `ArpgProjectilePayload` / `ArpgZonePayload` encoding, status effects, cascades |
| [`./rules/global-events.md`](./rules/global-events.md) | Map-wide AoE escalation, `ArpgGlobalEventPayload` execution inside `on_global_event`, `ArpgHardEvent` emission |
| [`./rules/npc-and-interactions.md`](./rules/npc-and-interactions.md) | ARPG NPC archetypes, `NpcTier` mapping, threat/leash, world interactables, contention locks, loot/vendor intents |

### 2.2 Meta Platform Subsystems (`./meta/`)

| Document | Scope |
| :--- | :--- |
| [`./meta/character-and-progression.md`](./meta/character-and-progression.md) | Identity, spawn/respawn lifecycle, character progression, quest tracking |
| [`./meta/inventory-and-loot.md`](./meta/inventory-and-loot.md) | Inventory management, equipment compilation, item affixes, world loot & party loot rolls |
| [`./meta/economy-and-social.md`](./meta/economy-and-social.md) | Currencies, pending transactions, chat, parties, guilds, friends, moderation, LFG |

### 2.3 Reference Data (`./data/`)

- [`./data/sample_abilities.json`](./data/sample_abilities.json) — Concrete integer/`q32_32` data-driven ability, status effect, global event, and NPC archetype samples extracted from the legacy gameplay specs.

---

## 3. Canonical Schemas

| File | Namespace / Role |
| :--- | :--- |
| [`../../schemas/templates/arpg/stats.yaml`](../../schemas/templates/arpg/stats.yaml) | `PrimaryAttributes`, `SecondaryAttributes`, `OffensiveStats`, `DefensiveStats`, `StatModifier`, `ActiveStatusEffect`, `ArpgEntityExt` |
| [`../../schemas/templates/arpg/abilities.yaml`](../../schemas/templates/arpg/abilities.yaml) | `DamageType`, `DamageOrigin`, `TargetingMode`, `SpellData`, `CombatContext`, `AbilityCastPayload`, `ArpgProjectilePayload`, `ArpgZonePayload`, `ArpgGlobalEventPayload` |
| [`../../schemas/templates/arpg/intents.yaml`](../../schemas/templates/arpg/intents.yaml) | `ArpgIntentId` constants (`0x0110`–`0x0117` sim, `0x0300`–`0x0391` Meta) |
| [`../../schemas/templates/arpg/hard_events.yaml`](../../schemas/templates/arpg/hard_events.yaml) | `FactionId`, `ObjectiveRegionId`, `TransactionOutcomeStatus`, `ArpgHardEvent` |
| [`../../schemas/templates/arpg/meta.yaml`](../../schemas/templates/arpg/meta.yaml) | `ArpgMetaRequest` (37 variants), `ArpgMetaResponse`, snapshots, errors |
| [`../../schemas/templates/arpg/sql/meta_services.sql`](../../schemas/templates/arpg/sql/meta_services.sql) | Persistent PostgreSQL DDL for Meta Platform services |

---

## 4. Open ARPG Gaps

Implementers MUST NOT invent formulas or policies for these open gap files; consult [`spec/invariants.md`](../../invariants.md) and each gap file directly:

| Gap ID | Topic |
| :--- | :--- |
| [`GAP(T1-01)`](../../gaps/T1-01-arpg-stat-compilation-formulas.md) | Primary→derived conversion coefficients, curve shapes, secondary attribute formulas |
| [`GAP(T1-02)`](../../gaps/T1-02-arpg-distance-falloff-formula.md) | Distance falloff curve, normalization reference, outer-edge floor |
| [`GAP(T1-03)`](../../gaps/T1-03-arpg-combat-resolution-ordering.md) | Full modifier classification/step ordering, shield/absorption, blocked-hit procs & leech timing |
| [`GAP(T1-04)`](../../gaps/T1-04-arpg-contention-lock-algorithm.md) | Single-winner contention tie-breaker, lock duration, cross-boundary claim relay |
| [`GAP(T1-05)`](../../gaps/T1-05-arpg-stat-caps-and-overflow.md) | Post-buff cap re-enforcement, excess buff banking vs. discard, negative floors |
| [`GAP(T1-06)`](../../gaps/T1-06-arpg-reactive-proc-cascade.md) | Global vs. configurable `MAX_PROC_DEPTH`, reactive proc taxonomy, cross-boundary verification |
| [`GAP(T3-05)`](../../gaps/T3-05-arpg-threat-and-leash.md) | Threat generation/decay formulas, leash boundary & return reset, swap hysteresis |
| [`GAP(T3-06)`](../../gaps/T3-06-arpg-npc-data-asset-format.md) | NPC definition schema inside Data Epoch bundle, spawn/patrol definitions |
| [`GAP(T3-09)`](../../gaps/T3-09-arpg-recovery-inbox-overflow.md) | Recovery inbox overflow handling in Meta services |
| [`GAP(T3-10)`](../../gaps/T3-10-arpg-lfg-matching-lifecycle.md) | LFG matchmaking queue lifecycle and timeout semantics |
