# ARPG Inventory, Loot & Transaction Recovery Services

- **Status:** Normative (Phase 5 — ARPG Template)
- **Authority:** [`ADR-0001`](../../../decisions/0001-deterministic-fixed-point-math.md), [`ADR-0002`](../../../decisions/0002-event-bus-redpanda.md), [`ADR-0003`](../../../decisions/0003-engine-game-boundary.md), [`ADR-0005`](../../../decisions/0005-v1-arbiter-crash-model.md)
- **Invariants:** `DET-01`, `NO-IO-01`, `MEM-01`, `MEM-02`, `BOUND-01`, `BOUND-02`
- **Engine Meta Platform:** [`event-bus-and-dlq.md`](../../../engine/meta-platform/event-bus-and-dlq.md), [`crash-recovery.md`](../../../engine/meta-platform/crash-recovery.md), [`arbiter-crash.md`](../../../protocols/arbiter-crash.md)
- **Referenced Schemas:** [`templates.arpg.meta`](../../../schemas/templates/arpg/meta.yaml), [`templates.arpg.hard_events`](../../../schemas/templates/arpg/hard_events.yaml), [`templates.arpg.stats`](../../../schemas/templates/arpg/stats.yaml), [`templates.arpg.intents`](../../../schemas/templates/arpg/intents.yaml), [`meta_services.sql`](../../../schemas/templates/arpg/sql/meta_services.sql)

---

## 1. Authoritative Inventory & Equipment Protocol

### 1.1 PostgreSQL Source of Truth & Concurrency

The Inventory Service owns all `inventory.*` tables in [`meta_services.sql`](../../../schemas/templates/arpg/sql/meta_services.sql) (`NO-IO-01` keeps all DB access off the 60Hz Arbiter tick):

- `inventory.item_instances`: Non-stackable item instances (`instance_id`, `base_item_id`, `quality_tier` `0..4`, `durability`, `max_durability`, `source` in `drop`/`quest`/`crafted`/`vendor`/`gm`).
- `inventory.item_affixes`: Rolled or unique fixed affixes (`instance_id`, `affix_id`, `tier`, `slot_type` in `prefix`/`suffix`/`implicit`/`fixed`, `ordinal`).
- `inventory.bags`: Character bag slots (`(character_id, slot)`); enforces `valid_quantity` (`instance_id IS NULL AND quantity >= 1` for stackables, or `instance_id IS NOT NULL AND quantity = 1` for equipment).
- `inventory.equipment`: Equipped non-stackable instances (`(character_id, slot_name)` -> `instance_id` across `head`, `chest`, `legs`, `feet`, `gloves`, `main_hand`, `off_hand`, `ring_1`, `ring_2`, `amulet`, `belt`).
- `inventory.attribute_allocations`: Allocated 12 Minor Attributes and `unspent_points`.

All inventory mutations execute inside PostgreSQL ACID transactions using row-level locking (`SELECT ... FOR UPDATE`) or optimistic version checks so concurrent requests (`MoveInventoryItem`, `EquipItem`, `GuildBankDeposit`, vendor trades) never duplicate or orphan an `instance_id`. Event-driven mutations (`LootClaimed`, `PlayerDied`) MUST additionally insert `(event_id, consumer_group)` into `transactions.idempotency_keys` before committing Redpanda offsets per [`event-bus-and-dlq.md`](../../../engine/meta-platform/event-bus-and-dlq.md).

### 1.2 Meta-Lane Requests, Responses & Wire Types

The Edge Node injects trusted `character_id` and forwards opaque `ClientLane::Meta` payloads ([`ArpgIntentId`](../../../schemas/templates/arpg/intents.yaml) `"0x0310"–"0x0315"`) to Meta ([`ADR-0003`](../../../decisions/0003-engine-game-boundary.md) §6.5). Validated [`ArpgMetaRequest`](../../../schemas/templates/arpg/meta.yaml) variants and their [`ArpgMetaResponse`](../../../schemas/templates/arpg/meta.yaml) outcomes are:

| `ArpgMetaRequest` Variant | Mutation & Validation | `ArpgMetaResponse` |
| :--- | :--- | :--- |
| `MoveInventoryItem { from_slot, to_slot }` | Checks bounds against `bag_capacity` (`40` default, `120` max); swaps or merges stackables in `inventory.bags`. | `InventorySync(InventorySnapshot)` or `Error` |
| `EquipItem { bag_slot, equipment_slot }` | Checks level/attribute requirements & slot class; swaps with `inventory.equipment`; recompiles stats. | `InventorySync(InventorySnapshot)` or `Error` |
| `UnequipItem { equipment_slot, bag_slot }` | Moves `instance_id` to `bag_slot` (or fails with `ArpgMetaErrorCode::InventoryFull`); recompiles stats. | `InventorySync(InventorySnapshot)` or `Error` |
| `InspectItem { slot }` | Resolves `ItemDetail` (`base_item_id`, `instance_id`, `quality_tier`, `affixes: vec<ResolvedAffix>`, `durability: option<DurabilityInfo>`). | `ItemDetailResponse(ItemDetail)` or `Error` |
| `RepairItem { slot }` / `RepairAllItems` | Verifies NPC vendor proximity; restores `durability = max_durability` & debits gold atomically (`currency.wallets`). | `RepairComplete(RepairResult)` + `InventorySync` |
| `ListRecoveryInbox { cursor_entry_id, limit }` | Pages unclaimed non-expired `RecoveryInboxEntry` rows (`limit` clamped `1..=100`, sorted by ascending `entry_id`; resumes strictly at `entry_id > cursor_entry_id` even if cursor row was claimed or expired). | `RecoveryInboxSync { entries, next_cursor, total_unclaimed }` |
| `ClaimRecoveryInboxEntry { entry_id }` | Inserts item (preserving `instance_id` for equipment) into `inventory.bags` atomically; if full, keeps row untouched in `transactions.recovery_inbox` and returns `ArpgMetaErrorCode::InventoryFull` (`5`). | `InventorySync` + `RecoveryInboxSync` or `Error` |

`InventorySnapshot` carries `character_id`, `bag_slots: vec<InventorySlot>`, `equipment_slots: vec<InventorySlot>`, `bag_capacity`, and compiled `primary_attributes` (`PrimaryAttributes`).

### 1.3 Stat Compilation & Durability Pipeline

1. **Asset Inputs (`data_epoch`-Pinned):** `data/items.json` and `data/affixes.json` define base stats, affix pools, and `max_durability`.
2. **6-Step Stat Compilation:** On equip, unequip, level-up, talent/attribute respec, or durability threshold crossing, Inventory:
   - (a) loads `inventory.attribute_allocations`,
   - (b) sums equipped `inventory.equipment` base stats and `inventory.item_affixes` (expanding `major` equally across its 3 Minors; applying `degraded_stat_penalty_pct` if degraded; skipping items with `durability == 0`),
   - (c) adds `quests.character_achievements` permanent attribute bonuses and `progression.talent_allocations` derived bonuses,
   - (d) converts total [`PrimaryAttributes`](../../../schemas/templates/arpg/stats.yaml) into derived stats ([`attributes-and-stats.md`](../rules/attributes-and-stats.md) §2),
   - (e) merges direct derived bonuses, `conditionals` (`OffensiveCondition`), `conversion_table`, and [`SecondaryAttributes`](../../../schemas/templates/arpg/stats.yaml), and
   - (f) enforces stat caps (`attributes-and-stats.md` §2.4) before dispatching `MeshInternalEvent::GameMetaCommand` (`ArpgMetaCommand::UpdateBaseStats`) to the hosting Arbiter via `SessionMapping` (if online).
3. **Durability Degradation & Repair:** Consuming `ArpgHardEvent::PlayerDied` reduces equipped `durability` by `death_durability_loss_pct` (`10%` of `max_durability`), reduced by `endurance` (`endurance * 0.002`, capped at `50%`). Crossing below `degraded_threshold_pct` (`25%`) applies a `50%` stat penalty and recompiles; `0` durability contributes zero stats. Repair cost per item is `(max_durability - current) * base_cost * (1 + item_level * 0.5)` debited from `currency.wallets`.

---

## 2. Authoritative Loot Pipeline

### 2.1 Drop Evaluation (`MonsterDied` -> `LootSpawned`)

1. **Trigger:** When a Spatial Arbiter emits `ArpgHardEvent::MonsterDied` ([`hard_events.yaml`](../../../schemas/templates/arpg/hard_events.yaml)), the Loot Service consumes the record idempotently via `transactions.idempotency_keys` ([`event-bus-and-dlq.md`](../../../engine/meta-platform/event-bus-and-dlq.md)).
2. **Table Evaluation (`data/drop-tables.json`):** For standard monsters, the table rolls once using the `killer`'s `fortune` attribute and `eligible_entities = participants[*].entity_id` (`max_len: 64`, sorted `((damage_dealt + healing_done) DESC, entity_id ASC)` on `ArpgNpcExt`, granting loot eligibility to healers alongside damage dealers). For world bosses (`loot_mode = "personal_per_participant"`), Meta checks `loot.boss_lockouts` (`locked_until`, `24`h cooldown) and evaluates the drop table independently per participant using each participant's `fortune` (`eligible_entities = [single_entity]`).
3. **Quality, Affixes & Pity:** Quality tier (`0..4`) is rolled against curve thresholds shifted by `fortune` and hot-reloadable `global_loot_modifiers`. Non-unique equipment inserts `inventory.item_instances` + `inventory.item_affixes` rows (max affixes `1/2/4/5/6` for Common..Legendary); `loot.pity_counters` increments on non-unique rolls (accelerated by `fortune`) and resets when the tracked unique drops (guaranteed at `pity_hard_threshold = 200`).
4. **Durable `loot.drops` Record & Spawn (`GameMetaCommand` -> `spawn_entities`):** Meta inserts `loot.drops` with `status = 'ROLLED'` (storing `instance_id = NULL` for stackables, non-null positive `BIGINT` `> 0` for equipment mapped to wire `0` when `NULL`; `cell_id` records the initial spawning cell, while crash deferral matches static `(location_x, location_y)` against `ArbiterCrashedEvent.lost_bounds` on `sma.stack.{stack_id}.controller.events` with no `SplitPromoted` / `MergePromoted` cell-update requirement; `distribution_mode` mapped explicitly from `PartyLootMode` to `LootDistributionMode`, `assigned_character_id`, `assignment_expires_at_tick`), mints the drop's `EntityId` from its single allocator (`identity.entity_id_pool`), dispatches `MeshInternalEvent::GameMetaCommand` (`entity_id == 0`, `command_type = SPAWN_WORLD_LOOT`, `ArpgMetaCommand::SpawnWorldLoot` with `game_schema_version = 7` carrying Meta-minted `entity_id`, `drop_id`, `instance_id`, `base_item_id: u32`, `quality_tier`, `quantity`, `position`, `source_monster_id`, `eligible_entity_ids` `max_len: 256`, `despawn_tick`, `loot_distribution_mode`, `assigned_character_id`, and `assignment_expires_at_tick`) to the owning Arbiter (`apply_meta_command`), and transitions `status` to `'SPAWNED'`. Using Meta's `entity_id` directly (zero minting by the Arbiter), the plugin emits `ActionOutcome.spawn_entities` with `SpawnEntityDirective` (`archetype_id == WORLD_LOOT_ARCHETYPE_ID = 100001`, `ext_payload` = versioned [`ArpgWorldLootExt`](../../../schemas/templates/arpg/stats.yaml) `<= 2129 B`) alongside `ArpgHardEvent::LootSpawned` (`source_monster_id == 0` maps to `None`). On claim (`LOOT_CLAIM_WORLD_DROP` `"0x0115"`) the plugin executes immediate single-tick "first processed wins" arbitration ([`npc-and-interactions.md`](../rules/npc-and-interactions.md) §4.3), checks `eligible_entity_ids`, `assigned_character_id`, and `despawn_tick` inside `ArpgWorldLootExt`, reads `character_id` from the claimant's `ArpgEntityExt`, emits `ArpgHardEvent::LootClaimed { drop_id, character_id, instance_id }` on win, and removes the world-drop entity atomically via `ActionOutcome.despawn_entities` (also on `despawn_tick` expiry in `tick_entity`).

### 2.2 Party Loot Distribution & Anti-Dupe Claiming (`LootClaimed`)

For shared drops, Meta reads `social.parties` / `social.party_members` and sets `loot.drops.distribution_mode` using matching discriminants across `PartyLootMode` and [`LootDistributionMode`](../../../schemas/templates/arpg/stats.yaml) (`FreeForAll=0, RoundRobin=1, NeedGreed=2, MasterLoot=3`, `ArpgMetaRequest` `"0x0330"–"0x0331"`):

- **`FreeForAll`:** Any `eligible_entities` member may claim via `ArpgIntentId::LOOT_CLAIM_WORLD_DROP` (`"0x0115"`).
- **`RoundRobin`:** Meta sets `assigned_character_id` sequentially per party and sets `assignment_expires_at_tick` (`60`s); pushes `ArpgMetaCommand::UpdateWorldLootEligibility` on expiry to clear `assigned_character_id`.
- **`NeedGreed`:** Meta creates an ephemeral Redis vote session (`loot:vote:{drop_id}`, TTL `30`s) and pushes `ArpgMetaResponse::LootVotePrompt`. Eligible players cast `ArpgMetaRequest::LootVote { drop_id, vote: LootVoteChoice }` (`Need`, `Greed`, `Pass`). Highest tier (`Need > Greed`) wins randomly on ties, broadcasts `LootVoteResult`, and dispatches `ArpgMetaCommand::UpdateWorldLootEligibility` (`entity_id = drop_entity_id`, cross-checked against `drop_id`) to set the winning `assigned_character_id` (or `despawn_now = true` if all pass).
- **`MasterLoot`:** Party leader sends `ArpgMetaRequest::AssignLoot { drop_id, target_character_id }`, emitting `LootAssigned` and dispatching `ArpgMetaCommand::UpdateWorldLootEligibility`; opens to all after `120`s if unassigned.

**Atomic Claim (`LootClaimed`):** On `ArpgHardEvent::LootClaimed`, Loot executes `UPDATE loot.drops SET status = 'CLAIMED', claimed_by = $character_id WHERE drop_id = $id AND status IN ('SPAWNED', 'DEFERRED') AND (assigned_character_id IS NULL OR assigned_character_id = $character_id)` inside one ACID transaction with `inventory.bags` insertion (or Recovery Inbox fallback if bag is full). The Arbiter's in-world drop entity is ephemeral; `loot.drops` is the single anti-dupe source of truth.

### 2.3 Deferred Loot Recovery on Arbiter Crash

On `ArbiterCrashedEvent` ([`crash-recovery.md`](../../../engine/meta-platform/crash-recovery.md)) published to `sma.stack.{stack_id}.controller.events`, Loot transitions all `loot.drops` rows with `stack_id = $stack_id AND status = 'SPAWNED'` whose static `(location_x, location_y)` lies inside `ArbiterCrashedEvent.lost_bounds` (`WHERE stack_id = $stack_id AND status = 'SPAWNED' AND location_x >= min.x AND location_x < max.x AND location_y >= min.y AND location_y < max.y`, indexed by `idx_drops_location`; no `SplitPromoted` / `MergePromoted` cell-update requirement) to `status = 'DEFERRED'`, setting `deferred_at = now()` and `expires_at = now() + interval '24 hours'` without re-rolling `instance_id` or affixes (`LootClaimed` accepts `status IN ('SPAWNED', 'DEFERRED')`):

- Ephemeral Redis `NeedGreed` votes expire naturally; deferred drops preserve `distribution_mode` and `assigned_character_id` (`MasterLoot` falls back to `FreeForAll` if unassigned) and are reclaimed via a Loot Reclamation NPC.
- Unclaimed rows past `expires_at` transition to `'EXPIRED'`. Meta monitors each character's `DEFERRED / CLAIMED` ratio for crash-farming abuse alerts.

---

## 3. Cross-Layer `PendingTransaction` & Recovery Inbox

### 3.1 `PendingTransaction` Round-Trip (`transactions.pending`)

Operations that consume durable state to trigger an ephemeral Arbiter effect (e.g., `ConsumeItem` via `ArpgIntentId::ITEM_USE_CONSUMABLE` `"0x0113"`) MUST use the `PluginMetaRequest` + `transactions.pending` round-trip:

1. **Client Intent -> `PluginMetaRequest`:** The Arbiter validates `UseConsumable { item_id }` in `resolve_game_action` (reading `actor_ext.character_id`) and emits `ActionOutcome.meta_requests` containing a `PluginMetaRequest` transmitted over `WireMessageType::PLUGIN_META_REQUEST` (`15`) (`command_type = DEBIT_CONSUMABLE`, `payload` = versioned [`ArpgArbiterMetaRequest::DebitConsumable`](../../../schemas/templates/arpg/stats.yaml) `{ tx_id, character_id, entity_id, item_id, quantity }`).
2. **Debit & Pend:** Meta atomically removes/decrements the item in `inventory.bags`, inserts `transactions.pending { tx_id, character_id, tx_type, item_id, instance_id, quantity, arbiter_id, expires_at_tick, status: 'PENDING' }` in one PostgreSQL transaction, and dispatches `MeshInternalEvent::GameMetaCommand` (`ArpgMetaCommand::ApplyConsumable` carrying `tx_id`, `character_id`, and `expires_at_tick`, deduplicated by `EventDedupeRing`) to the owning Arbiter (`apply_meta_command`). **Durable `arbiter_id` rebind on re-dispatch:** if the initially addressed Arbiter refuses `ApplyConsumable` during `CutoverFrozen` / `Draining` (without inserting into `EventDedupeRing`) and Meta's outbox refreshes routing to a new `arbiter_id`, Meta MUST atomically commit `UPDATE transactions.pending SET arbiter_id = $new_arbiter_id WHERE tx_id = $tx_id AND status = 'PENDING'` **before** transmitting `ApplyConsumable` to the new Arbiter (ensuring a subsequent crash of the old unexecuted Arbiter can never refund a transaction executing on the new Arbiter!).
3. **Confirm or Expire (`PendingTransactionResult`):** The engine's `apply_meta_command` delivers `entity_core = None` and `entity_ext = None` for absent local target entities ([`interface.md`](../../../engine/game-plugin/interface.md) §2), never dropping the command prematurely at engine ingress. The Arbiter MUST reject any `ApplyConsumable` where `current_tick >= expires_at_tick` — or where `entity_core = None` — and emit `ArpgHardEvent::PendingTransactionResult { tx_id, character_id, status: Refunded, reason }` (using `ApplyConsumable.character_id` when the entity is absent). Otherwise, upon applying the effect, it emits `status: Confirmed`. Meta updates `transactions.pending.status` strictly via terminal transitions (`WHERE status = 'PENDING'`: `PENDING -> CONFIRMED` or `PENDING -> REFUNDED`; **never** refund a `CONFIRMED` row) and sets `resolved_at`.
4. **Refund / Crash Reconciliation Fence:** If `PendingTransactionResult` reports `TransactionOutcomeStatus::Refunded` or `Failed`, or during timeout/login reconciliation strictly after **all three** of: (a) `arbiter_tick > expires_at_tick`, (b) the Event Bus consumer has drained past the `expires_at_tick` watermark, and (c) zero unresolved rows exist in **`meta.dlq_pending`** for the stack (`WHERE stack_id = $stack_id AND resolved = false` — stack-wide barrier requiring no extra columns on `transactions.pending`!), Meta atomically transitions `PENDING -> REFUNDED` and inserts a `CrashRefund` entry (preserving `instance_id` `> 0` when applicable) into `transactions.recovery_inbox`. On `ArbiterCrashedEvent` from `sma.stack.{stack_id}.controller.events` hitting `crashed_arbiter_id`, Meta persists `ArbiterCrashedEvent.partition_end_offsets` into `meta.crash_drain_barriers`, waits until consumer committed offsets on `sma.stack.{stack_id}.hard_state` satisfy `committed_offset >= end_offset` on **every** partition (including empty partitions = `0`) **and** zero unresolved rows exist in **`meta.dlq_pending`** for `(stack_id, cell_id, fenced_epoch)` OR undecodable poison sentinel `(stack_id, cell_id = 0, ownership_epoch = 0)` (`WHERE resolved = false` — keyed on `HardEventRecord` coordinates, never `crashed_arbiter_id`!), and only then conditionally transitions matching `arbiter_id = $crashed_arbiter_id AND status = 'PENDING'` rows to `'REFUNDED'` — closing the crash refund vs. delayed pre-crash `Confirmed` race (`ADR-0007` §2.3).

### 3.2 Recovery Inbox Overflow, Pagination & Expiry Contract (`T3-09` Resolution)

`transactions.recovery_inbox` (`entry_id`, `character_id`, `item_id`, `instance_id`, `quantity`, `reason` in `CrashRefund`/`DeferredLoot`/`AuctionPurchase`/`GmCompensation`/`EventReward`, `source_tx_id`, `created_at`, `expires_at`, `claimed`, `claimed_at`) buffers durable item grants that cannot fit directly into `inventory.bags` (preserving `instance_id` so full-bag claims keep rolled item affixes):

- **Soft/hard capacity & pagination (`MEM-01`):** `max_inbox_entries_per_character = 100`. Reaching `100` unclaimed entries blocks voluntary new `AuctionPurchase` or bank-overflow transfers, while PostgreSQL ALWAYS stores critical `CrashRefund` and `DeferredLoot` rows unconditionally even above `100` rows. Wire frames NEVER exceed `max_len: 100`: clients page through `100`-entry windows via `ArpgMetaRequest::ListRecoveryInbox { cursor_entry_id, limit }` (`limit` clamped `1..=100`, requiring an explicit `now_unix_s` timestamp so `claimed = false AND expires_at > now_unix_s` is always enforced, ordered by ascending `entry_id`, resuming at `entry_id > cursor_entry_id` even if page 1's last entry was claimed), receiving `ArpgMetaResponse::RecoveryInboxSync { entries, next_cursor, total_unclaimed }`.
- **Claim-when-full:** `ClaimRecoveryInboxEntry { entry_id }` fails closed with `ArpgMetaErrorCode::InventoryFull` (`5`), leaving the `recovery_inbox` row intact and unclaimed until bag space is freed (never silently dropped or forced past `bag_capacity`).
- **Unpaused 30-day expiry & notification:** Every row persists with `expires_at = created_at + INTERVAL '30 days'` (never paused when bags are full); new inserts immediately push the first page of `RecoveryInboxSync` (plus `SystemAlert` when `total_unclaimed > 100`) to connected clients.
