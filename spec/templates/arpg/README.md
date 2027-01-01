# ARPG Reference Game Template

- **Status:** Normative (Phase 5.4 — Zero open gaps)
- **Authority:** [`ADR-0003`](../../decisions/0003-engine-game-boundary.md), [`ADR-0001`](../../decisions/0001-deterministic-fixed-point-math.md)
- **Implements:** [`spec/engine/game-plugin/interface.md`](../../engine/game-plugin/interface.md)
- **Invariants:** `BOUND-01`, `BOUND-02`, `DET-01`, `DET-02`, `DET-03`, `NO-IO-01`, `NO-IO-02`, `MEM-01`, `MEM-02`, `NET-01`, `NET-03`
- **Referenced Schemas:** [`stats.yaml`](../../schemas/templates/arpg/stats.yaml), [`abilities.yaml`](../../schemas/templates/arpg/abilities.yaml), [`intents.yaml`](../../schemas/templates/arpg/intents.yaml), [`hard_events.yaml`](../../schemas/templates/arpg/hard_events.yaml), [`meta.yaml`](../../schemas/templates/arpg/meta.yaml), [`meta_services.sql`](../../schemas/templates/arpg/sql/meta_services.sql)

This template specifies a Diablo/Path of Exile-style ARPG MMO built strictly on top of the game-blind Spatial Mesh Engine. All ARPG data shapes live in [`spec/schemas/templates/arpg/`](../../schemas/templates/arpg/); the engine carries `ArpgEntityExt`, `ArpgProjectilePayload`, `ArpgZonePayload`, `ArpgGlobalEventPayload`, `ArpgHardEvent`, and `ArpgMetaRequest` / `ArpgMetaResponse` strictly as opaque bounded byte arrays (`BOUND-01`).

---

## 1. Engine `GamePlugin` Integration

The ARPG template links into a single stack binary and implements all 11 callbacks defined in [`game-plugin/interface.md`](../../engine/game-plugin/interface.md):

| Callback | Host Context | Purity | ARPG Template Responsibility |
| :--- | :--- | :--- | :--- |
| `validate_game_intent` | Edge ingress | Pure | Validates `ArpgIntentId` (`0x0110`–`0x0117` simulation, `0x0300`–`0x03A1` Meta) and `game_schema_version == 4` framing/bounds; rejects internal-only `AbilityCastPayload::InternalPreparedHit` from client ingress. |
| `resolve_game_action` | Arbiter `tick()` | Pure | Evaluates `AbilityCastPayload` (`Targeted`, `GroundTargeted`, `SpawnProjectile`, `UseConsumable`, `Interact`), checks range/cooldowns/resource/CC, runs Phase 1 Pre-Roll (`CombatContext`), emits `ActionOutcome.meta_requests` (`PluginMetaRequest` over `WireMessageType::PLUGIN_META_REQUEST = 15`) for consumables, and buffers deterministic claims (`CLAIM_WINDOW_TICKS = 2`). |
| `resolve_internal_relay` | Arbiter `tick()` | Pure | Decodes cross-boundary prepared hits (`ArpgCrossSeamHitPayload`), claim requests/outcomes (`ArpgClaimRelayPayload`, `ArpgClaimResultRelayPayload`), status spreads, and reactive procs after `EventIdempotencyLedger` deduplication. |
| `on_projectile_hit` | Arbiter `tick()` | Pure | Decodes `ArpgProjectilePayload` or `ArpgZonePayload` against the actor's pinned `data_epoch`, applies target filters, runs Phase 2 mitigation locally (`victim_ext == Some`) or emits `ArpgCrossSeamHitPayload` via `outgoing_relays` for Ghost hits (`victim_ext == None`). |
| `on_global_event` | Arbiter `tick()` | Pure | Decodes `ArpgGlobalEventPayload` on `execute_at_tick`; for persistent events (`duration_ticks > 0` and `pulse_interval_ticks > 0`) spawns local `ZoneActor`s (`local_clipped_only = true` for wide multi-cell events) on `chunk_index == 0` and no-ops on `chunk_index >= 1`; for instantaneous events resolves each `<= 256`-entity chunk in ascending `EntityId` order (`DET-02`). |
| `tick_entity` | Arbiter `tick()` | Pure | Advances `ActiveStatusEffect` durations, pulses `ArpgDotPulsePayload` DoTs/HoTs, completes `ActiveCastState` windups, arbitrates expired `CLAIM_WINDOW_TICKS = 2` claim windows (removing claimed/expired world loot via `ActionOutcome.despawn_entities`), and ticks `resurrect_window_ticks` in Step 6b for **every owned entity** (active and inactive) in ascending `EntityId` order. |
| `tick_local_npc` | Arbiter `tick()` | Pure | Executes deterministic behavior trees, threat tables (`NpcThreatState`), and leash logic for `T0CombatCritical`–`T3SocialStatic` local ARPG archetypes and honors unexpired `AiDirective` overrides via `world.get_ai_directive`. |
| `filter_ext_for_observer` | Interest mgmt | Pure | Returns full `ArpgEntityExt` (`game_schema_version = 4`) for `subject_id == observer_id`; projects/redacts private fields (e.g., cooldowns, stealth-hidden entities, private resources) for other observers. |
| `build_initial_entity` | Meta spawn | Effectful | Loads character state from PostgreSQL ([`meta_services.sql`](../../schemas/templates/arpg/sql/meta_services.sql)), compiles attributes/gear into `OffensiveStats`, `DefensiveStats`, and `SecondaryAttributes`, and returns `(EntityCore, ArpgEntityExt)`. |
| `handle_hard_event` | Meta Event Bus | Effectful | Consumes committed `ArpgHardEvent` variants (`PlayerDied`, `PlayerResurrected`, `LootSpawned`, `ZoneCaptured`, `MonsterDied`, `BossSpawned`, `LootClaimed`, `PendingTransactionResult`, `InstanceTransferRetired`, `InstanceTransferSpawned`) off-tick. |
| `apply_meta_command` | Arbiter `tick()` | Pure | Applies deduplicated `MeshInternalEvent::GameMetaCommand` payloads (`ArpgMetaCommand::{UpdateBaseStats, SpawnWorldLoot, ApplyConsumable, RetireForInstanceTransfer}`) in Step 4 (`entity_id == 0` spawns Meta-minted world drops with `EntityCore.archetype_id == WORLD_LOOT_ARCHETYPE_ID` via `ActionOutcome.spawn_entities`). |

All pure simulation-path arithmetic uses signed `q32_32` fixed-point (`i64` raw bits, `1.0 == 2^32`) and integer counts per [`ADR-0001`](../../decisions/0001-deterministic-fixed-point-math.md) (`DET-01`). Floating-point types are forbidden.

---

## 2. Specification Index

### 2.1 Gameplay Rules (`./rules/`)

| Document | Scope |
| :--- | :--- |
| [`./rules/attributes-and-stats.md`](./rules/attributes-and-stats.md) | 12 `PrimaryAttributes`, 5 `SecondaryAttributes`, `StatModifier` layering, `ArpgEntityExt` immutability (`T2-02`), `ActiveStatusEffect` ticking |
| [`./rules/combat-pipeline.md`](./rules/combat-pipeline.md) | Two-phase combat split and 13-step deterministic mitigation, absorption, leech, reactive proc, death, and telemetry pipeline |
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
| [`../../schemas/templates/arpg/intents.yaml`](../../schemas/templates/arpg/intents.yaml) | `ArpgIntentId` constants (`0x0110`–`0x0117` sim, `0x0300`–`0x03A1` Meta) |
| [`../../schemas/templates/arpg/hard_events.yaml`](../../schemas/templates/arpg/hard_events.yaml) | `FactionId`, `ObjectiveRegionId`, `TransactionOutcomeStatus`, `ArpgHardEvent` |
| [`../../schemas/templates/arpg/meta.yaml`](../../schemas/templates/arpg/meta.yaml) | `ArpgMetaRequest` (40 variants), `ArpgMetaResponse` (27 variants), snapshots, errors |
| [`../../schemas/templates/arpg/sql/meta_services.sql`](../../schemas/templates/arpg/sql/meta_services.sql) | Persistent PostgreSQL DDL for Meta Platform services |

---

## 4. Settled Contracts (Zero Open Gaps)

All 10 ARPG-specific design gaps (`T1-01`..`T1-06`, `T3-05`, `T3-06`, `T3-09`, `T3-10`) are fully resolved in the rules and Meta specs above (`spec/gaps/` has no open ARPG gap files).
