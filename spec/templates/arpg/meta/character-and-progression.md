# ARPG Character Lifecycle & Progression Services

- **Status:** Normative (Phase 5 — ARPG Template)
- **Authority:** [`ADR-0001`](../../../decisions/0001-deterministic-fixed-point-math.md), [`ADR-0002`](../../../decisions/0002-event-bus-redpanda.md), [`ADR-0003`](../../../decisions/0003-engine-game-boundary.md), [`ADR-0005`](../../../decisions/0005-v1-arbiter-crash-model.md)
- **Invariants:** `DET-01`, `NO-IO-01`, `MEM-01`, `BOUND-01`, `BOUND-02`
- **Engine Meta Platform:** [`session-manager.md`](../../../engine/meta-platform/session-manager.md), [`spawn-handshake.md`](../../../engine/meta-platform/spawn-handshake.md), [`event-bus-and-dlq.md`](../../../engine/meta-platform/event-bus-and-dlq.md), [`crash-recovery.md`](../../../engine/meta-platform/crash-recovery.md)
- **Referenced Schemas:** [`templates.arpg.meta`](../../../schemas/templates/arpg/meta.yaml), [`templates.arpg.hard_events`](../../../schemas/templates/arpg/hard_events.yaml), [`templates.arpg.stats`](../../../schemas/templates/arpg/stats.yaml), [`templates.arpg.intents`](../../../schemas/templates/arpg/intents.yaml), [`meta_services.sql`](../../../schemas/templates/arpg/sql/meta_services.sql)

---

## 1. Scope & Engine Boundary (`BOUND-01`)

Engine-level authentication, Redis `SessionMapping` tracking, single-allocator `EntityId` generation, Redpanda transport, and `SpawnEntity` / `engine.logout` (`"0x0002"`) handshakes are owned by the Engine Meta Platform ([`session-manager.md`](../../../engine/meta-platform/session-manager.md), [`spawn-handshake.md`](../../../engine/meta-platform/spawn-handshake.md), [`spawn-and-logout.md`](../../../protocols/spawn-and-logout.md)). This specification defines the **ARPG-owned** durable character lifecycle, `ArpgEntityExt` hydration, progression, talent, quest, and achievement behaviors backed by [`meta_services.sql`](../../../schemas/templates/arpg/sql/meta_services.sql).

All ARPG Meta services share one PostgreSQL cluster with strict **per-schema write isolation** (`identity.*`, `lifecycle.*`, `progression.*`, `quests.*`, `inventory.*`); cross-service reads use SQL queries or views, while cross-service writes are forbidden. Redis is strictly for session caching and ephemeral timers, never durable character or progression state.

---

## 2. Character Lifecycle & Save Boundary

### 2.1 Character Creation, Selection & Soft Deletion

- **Account & Character Storage:** Persistent accounts reside in `identity.accounts` (`account_id`, unique `email`, `password_hash`, `banned_until`), and playable characters reside in `identity.characters` (`character_id`, `account_id`, unique `display_name`, `created_at`, `last_save_zone` JSONB storing `{ "x", "y" }` in Q32.32 raw `i64` bits per `DET-01`, `last_login_at`).
- **Creation & Selection:** Pre-spawn character CRUD runs off-tick via authenticated Meta RPCs (distinct from the 40 in-world [`ArpgMetaRequest`](../../../schemas/templates/arpg/meta.yaml) variants). Creation validates account character-slot capacity and `display_name` uniqueness/profanity rules, then atomically initializes rows in `identity.characters`, `progression.character_level` (`level = 1`), `inventory.attribute_allocations`, and `currency.wallets`.
- **Soft Deletion:** Character deletion MUST enforce a configurable soft-delete grace window (default `7` days) before hard purge so accidental or compromised deletions remain recoverable without releasing `display_name` prematurely.
- **Generational `EntityId` Ledger:** `identity.entity_id_pool` persists `(index_slot, current_generation, assigned_to, assigned_at)` so Meta's single allocator never reuses an `EntityId` index without incrementing `current_generation` (`[0 | 31-bit index | 32-bit generation]`, bit 63 == 0 for persistent Meta entities, matching `primitives.yaml`).

### 2.2 `ArpgEntityExt` Hydration (`build_initial_entity`)

During the engine Spawn Handshake ([`spawn-handshake.md`](../../../engine/meta-platform/spawn-handshake.md) §2), Meta invokes the off-tick plugin callback `build_initial_entity(character_id, zone_id)` ([`interface.md`](../../../engine/game-plugin/interface.md)):

1. **Coordinate Resolution:** Resolve spawn `(x, y)` from `identity.characters.last_save_zone`, falling back to the `is_default = true` row in `lifecycle.save_zones` (stored as Q32.32 `BIGINT` raw `i64` bits, filtered by `required_level`).
2. **Attribute & Stat Compilation:** Load `inventory.attribute_allocations`, `inventory.equipment`, `progression.talent_allocations`, and `quests.character_achievements`, then execute the Inventory stat compilation pipeline ([`inventory-and-loot.md`](inventory-and-loot.md) §1.3) to produce `OffensiveStats`, `DefensiveStats`, `SecondaryAttributes`, `max_hp`, `max_resource`, and `move_speed`.
3. **Extension Encoding:** Return `(EntityCore, game_ext: bytes)` where `EntityCore` initializes `logout_fuse_ticks = None` (engine-owned) and `game_ext` encodes [`ArpgEntityExt`](../../../schemas/templates/arpg/stats.yaml) (`game_schema_version = 7`) initialized with `character_id`, `monster_type_id = 0`, `hp = max_hp`, `barrier_hp = 0`, `resource = max_resource`, `level`, `faction_id`, `is_dead = false`, `base_move_speed`, `base_weight`, `base_hp_regen_per_tick`, `base_resource_regen_per_tick`, `base_attack_damage`, `cast_seq = 0`, compiled `offensive` / `defensive` / `secondary`, empty `active_effects`, empty `cooldowns`, `is_invulnerable = false`, `resurrect_window_ticks = None`, `active_cast = None`, `procs_this_tick = 0`, and `procs_last_tick = 0`.

### 2.3 Save Boundary, Death/Respawn & Crash Reconciliation

- **Ephemeral Simulation vs. Durable Truth (`NO-IO-01`, `ADR-0005`):** The Spatial Arbiter never reads or writes PostgreSQL. Live `ArpgEntityExt` vitals, `active_effects`, and `cooldowns` are ephemeral soft state; durable character state (`level`, `current_xp`, `last_save_zone`, inventory, quests) updates strictly via off-tick Meta transactions and `ArpgHardEvent` consumers.
- **Logout & Save Zones:** Entering or logging out inside a `lifecycle.save_zones` region updates `identity.characters.last_save_zone` and `last_login_at`. Engine-owned `engine.logout` (`"0x0002"`) despawns immediately in safe zones (`is_safe_zone: true`) or arms a `60`-second (`3600`-tick) `logout_fuse_ticks` in wilderness zones ([`spawn-and-logout.md`](../../../protocols/spawn-and-logout.md) §2).
- **Death & Respawn (`lifecycle.respawn_timers`):** Consuming `ArpgHardEvent::PlayerDied` inserts/updates `lifecycle.respawn_timers` (`died_at`, `respawn_at`, `cause_event_id`, `cancelled = false`; base timer `15`s). Consuming `ArpgHardEvent::PlayerResurrected` sets `cancelled = true`. On timer expiry (or client `ArpgIntentId::RESURRECT_ACCEPT` `"0x0117"`), Meta triggers a fresh Spawn Handshake at `last_save_zone`. Game-layer `RespawnOverride` / `RespawnAnchor` semantics (`SK-89`, [`docs-game-compiler/02-schema-and-validation.md`](../../../../docs-game-compiler/02-schema-and-validation.md) §6.7.14, [`ADR-0008`](../../../decisions/0008-compiler-seam-and-primitive-contract.md) §2.3) are carried strictly inside opaque game-layer payloads without adding engine schema types or altering `hard_events.yaml` v7 layout.
- **Arbiter Crash Recovery:** On `ArbiterCrashedEvent` ([`crash-recovery.md`](../../../engine/meta-platform/crash-recovery.md)), Meta clears stale `SessionMapping` records; subsequent login re-hydrates the character from PostgreSQL at `last_save_zone`.

---

## 3. Event-Driven Progression (`handle_hard_event`)

Meta Progression and Quest services subscribe to `sma.stack.{stack_id}.hard_state` ([`event-bus-and-dlq.md`](../../../engine/meta-platform/event-bus-and-dlq.md)) and process [`ArpgHardEvent`](../../../schemas/templates/arpg/hard_events.yaml) variants inside `handle_hard_event`:

| `ArpgHardEvent` Variant | Progression Service Action | Quest & Achievement Action |
| :--- | :--- | :--- |
| `MonsterDied` | Awards contribution-weighted PvE XP to `participants` (`damage_dealt`, `healing_done`, cap `64`) | Advances `KillMonster` objectives & achievement counters |
| `PlayerDied` | Awards PvP kill XP to `killer` subject to `progression.pvp_diminishing` | Advances `KillPlayer` objectives & achievement counters |
| `ZoneCaptured` | Awards flat objective XP to participating `faction` members | Advances `CaptureObjective` objectives & achievement counters |
| `LootClaimed` | — | Advances `CollectItem` objectives |

Every consumer MUST insert `(event_id, consumer_group)` into `transactions.idempotency_keys` within the same PostgreSQL transaction before committing its Redpanda offset, following the `5`-attempt retry backoff (`1` initial + `4` retries: `100 ms, 500 ms, 2 s, 5 s`) and non-blocking `DeadLetterRecord` quarantine policy locked in [`event-bus-and-dlq.md`](../../../engine/meta-platform/event-bus-and-dlq.md) (`T2-05`).

---

## 4. XP Curves, Leveling & Talent Allocation

### 4.1 XP Sources & Party Sharing

- **Level Curve:** Required XP per level in `progression.character_level` (`level`, `current_xp`, `total_xp_earned`) follows `xp_required(level) = base_xp * level^exponent` (default `base_xp = 100`, `exponent = 1.8`, `max_level = 60`), evaluated deterministically (`DET-01`). Global event multipliers (`xp_multiplier`, `party_bonus_multiplier`) are hot-reloadable via config.
- **Level-Difference Scaling:** `MonsterDied` base XP (`data/monster-xp.json`, pinned to `data_epoch`) scales by `killer_level - monster_level`: over-level penalty `10%` per level down to `0` past `max_overlevel_penalty = 8`; under-level bonus `+5%` per level capped at `1.5x`.
- **PvP Diminishing Returns:** `PlayerDied` PvP XP (`player_kill_base_xp = 50`, capped at `max_pvp_xp_per_kill = 500`) decays per `(killer_id, victim_id)` pair tracked in `progression.pvp_diminishing` (`kill_count`, `first_kill_at`, `last_kill_at`), resetting after `pvp_diminishing_reset_hours = 24`.
- **Contribution-Weighted Party Sharing:** For multi-entity `MonsterDied`, each participant within `max_party_xp_share_distance` (`5000`) receives XP proportional to `damage_dealt + healing_done * 1.5`, skipping entities below `min_contribution_threshold_pct` (`2%`) and applying a `+10%` party bonus per additional member.

### 4.2 Leveling Rewards, Attributes & Talents

1. **Level-Up Grants:** Crossing `xp_required(level)` increments `progression.character_level.level`, grants `base_attribute_points + floor(level / 10)` (`base = 5`) into `unspent_attribute` (synced with `inventory.attribute_allocations.unspent_points`), grants `1` talent point into `unspent_talent`, and records milestone unlocks (`ability_slot_1..5`, `passive_slot_1..4`) in `progression.skill_unlocks` (`unlock_id`, `unlocked_at_level`).
2. **Attribute & Talent Allocation:** Players distribute `unspent_points` across the 12 Minor Attributes (`inventory.attribute_allocations`) and invest `unspent_talent` across 4 universal trees (`body`, `mind`, `soul`, `fate`) in `progression.talent_allocations` (`tree_id`, `node_id`, `current_rank`). Talent definitions (`data/talent-trees.json`, pinned to `data_epoch`) enforce `required_points_in_tree` per tier and support passive `derived_bonus` nodes, `unique_modifier` flags, and rank-1 `exclusive_with` keystones.
3. **Stat Recompilation & Respec:** Any attribute or talent allocation—or full atomic gold-cost respec (`base_respec_cost_gold * level`, `last_respec_at` enforcing a `24`-hour cooldown)—triggers Inventory stat compilation, dispatches `MeshInternalEvent::GameMetaCommand` (`ArpgMetaCommand::UpdateBaseStats`) to the hosting Arbiter, and synchronizes the client via [`ArpgMetaResponse::InventorySync`](../../../schemas/templates/arpg/meta.yaml) (or [`ArpgMetaResponse::Error`](../../../schemas/templates/arpg/meta.yaml) with [`ArpgMetaErrorCode`](../../../schemas/templates/arpg/meta.yaml)).
4. **Paragon Reserved:** `progression.paragon` (`paragon_level`, `paragon_xp`) is reserved in schema but disabled in v1.

---

## 5. Quests, Achievements & World State Flags

- **Quest State Machine (`quests.character_quests`):** Tracks `(character_id, quest_id)` across `AVAILABLE`, `IN_PROGRESS`, `COMPLETED`, `FAILED`, and `ABANDONED` (`max_active_quests = 25`). Quest definitions (`data/quests.json`, pinned to `data_epoch`) form a DAG via `prerequisites` and reward `unlocks`.
- **Objective Types & Branching (`quests.objective_progress`):** Tracks `current_count`, `required_count`, and `completed`. `objective_mode = "all"` requires all objectives; `objective_mode = "any"` records `branch_chosen` on first completion and dispatches `branching_rewards`:

| Objective Type | `target_id` | Progression Trigger |
| :--- | :--- | :--- |
| `KillMonster` / `KillPlayer` | `monster_type_id` / none | `ArpgHardEvent::MonsterDied` / `PlayerDied` |
| `CollectItem` / `CaptureObjective` | `base_item_id` / `ObjectiveRegionId` | `ArpgHardEvent::LootClaimed` / `ZoneCaptured` |
| `TalkToNPC` / `ReachLocation` / `UseAbility` | `npc_type_id` / `zone_id` / `ability_id` | [`ArpgIntentId::WORLD_INTERACT_ENTITY`](../../../schemas/templates/arpg/intents.yaml) (`"0x0114"`) or Arbiter zone/ability event |

- **Group Quests & Resets:** When `group_quest = true`, `MonsterDied` / `ZoneCaptured` progress is shared across online `social.party_members` within `group_quest_share_distance` (`5000`). Repeatable quests store `completion_count` and `last_reset_at`, transitioning back to `AVAILABLE` on daily (`06:00 UTC`) or weekly (`Monday 06:00 UTC`) schedules.
- **Turn-In, World Flags & Achievements:** NPC turn-in atomically dispatches XP (`progression.*`), gold (`currency.*`), items (`inventory.*`), quest-chain `unlocks`, and faction standing deltas (`quests.character_reputation`). Permanent non-resetting `quests.achievement_progress` and `quests.character_achievements` grant titles, cosmetics, and small permanent Minor Attribute bonuses included in Inventory stat compilation. Validation/state failures return [`ArpgMetaResponse::Error`](../../../schemas/templates/arpg/meta.yaml) or [`ArpgMetaResponse::SystemAlert`](../../../schemas/templates/arpg/meta.yaml).
