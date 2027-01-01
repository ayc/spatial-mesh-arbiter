# ARPG Economy, Social & Matchmaking Services

- **Status:** Normative (Phase 5 — ARPG Template)
- **Authority:** [`ADR-0002`](../../../decisions/0002-event-bus-redpanda.md), [`ADR-0003`](../../../decisions/0003-engine-game-boundary.md)
- **Invariants:** `NO-IO-01`, `MEM-01`, `MEM-02`, `BOUND-01`, `BOUND-02`
- **Engine Meta Platform:** [`session-manager.md`](../../../engine/meta-platform/session-manager.md), [`event-bus-and-dlq.md`](../../../engine/meta-platform/event-bus-and-dlq.md)
- **Referenced Schemas:** [`templates.arpg.meta`](../../../schemas/templates/arpg/meta.yaml), [`templates.arpg.intents`](../../../schemas/templates/arpg/intents.yaml), [`meta_services.sql`](../../../schemas/templates/arpg/sql/meta_services.sql)

---

## 1. Currencies, Trading & Auction House

### 1.1 Atomic Wallets & Vendor Transactions

- **Wallets (`currency.wallets`):** Tracks `(character_id, currency_id) -> balance` (`BIGINT`) for `gold`, `premium_gems`, and token currencies, enforced by `CONSTRAINT positive_balance CHECK (balance >= 0)`. Redis MUST NOT be used as durable economic storage.
- **Event Bus & Crash Drain Scope:** Any Meta economy/social Event Bus consumers subscribe to the fixed per-stack topics (`sma.stack.{stack_id}.hard_state`, `sma.stack.{stack_id}.controller.events`, `sma.stack.{stack_id}.deadletter.{service}`), apply **fence-first lookup** against `meta.ownership_epoch_fences` keyed by `(stack_id, cell_id, fenced_epoch)`, and gate crash-triggered reconciliation/refunds on the durable broker end-offset barrier in `meta.crash_drain_barriers` (per [`event-bus-and-dlq.md`](../../../engine/meta-platform/event-bus-and-dlq.md) and [`ADR-0007`](../../../decisions/0007-v1-composition-simplifications.md) §2.3).
- **NPC Vendor Buy / Sell / Repair:** Executed as single ACID PostgreSQL transactions across `currency.wallets` and `inventory.bags` / `inventory.item_instances` (no cross-layer `PendingTransaction` needed). Selling grants `vendor_sell_price * sell_price_multiplier` (`0.25` default); repairs (`RepairItem`, `RepairAllItems`) debit repair gold and restore durability in one commit, returning [`ArpgMetaErrorCode::InsufficientFunds`](../../../schemas/templates/arpg/meta.yaml) or `InventoryFull` on failure.

### 1.2 Player-to-Player Trade & Auction House

- **Player-to-Player Trade:** Allowed only when both characters are online, within `trade_distance_limit`, and outside `trade_cooldown_seconds`. Item transfers (`inventory.bags`) and currency transfers (`currency.wallets`) commit in one atomic PostgreSQL transaction using ascending `character_id` row-lock order to prevent deadlocks.
- **Auction House (`currency.auction_listings`):**
  - **Listing (`ACTIVE`):** Seller's listed items are escrowed out of `inventory.bags` alongside a non-refundable `listing_fee_pct` debit from `currency.wallets`, inserting `currency.auction_listings { listing_id, seller_id, item_id, instance_id, quantity, buyout_price, currency_id, listed_at, expires_at, status: 'ACTIVE' }` (`instance_id` nullable `BIGINT` preserving rolled item affixes on equipment).
  - **Buyout (`SOLD`):** Atomically verifies `status = 'ACTIVE'`, debits `buyout_price` from buyer's `currency.wallets`, credits `buyout_price * (1 - sale_tax_pct)` to seller's wallet, updates `status = 'SOLD'`, and delivers the item to the buyer's `inventory.bags` or `transactions.recovery_inbox` (`reason = 'AuctionPurchase'`) if offline/full ([`inventory-and-loot.md`](./inventory-and-loot.md) §3.2; rejected before purchase if unclaimed inbox already reached `100` entries).
  - **Cancel / Expiration (`CANCELLED` / `EXPIRED`):** Atomically transitions `ACTIVE` rows and returns escrowed items to `seller_id` via `inventory.bags` or `transactions.recovery_inbox`.

---

## 2. Party Management (`social.parties`, `social.party_members`)

- **Membership Invariant:** `social.party_members` enforces `UNIQUE (character_id)` (at most one active party per character, `max_party_size = 5`). Loot and Progression services read `social.parties` / `social.party_members` directly via PostgreSQL.
- **Requests & Responses ([`ArpgMetaRequest`](../../../schemas/templates/arpg/meta.yaml) `"0x0340"–"0x0346"`):**
  - `InviteToParty { target_character_name }`: Auto-creates a party (`FreeForAll` default) if inviter is solo; otherwise requires `leader_id`. Stores an ephemeral Redis invite (`party:invite:{target}`, `60`s TTL) and pushes `PartyInviteReceived` to online targets.
  - `RespondToPartyInvite { from_character_id, accepted }`: On accept, inserts into `social.party_members` with default `PartyRole::Flex` and broadcasts `PartySync(PartySnapshot)` to all members.
  - `LeaveParty`, `KickFromParty { target_character_id }`, `PromotePartyLeader { target_character_id }`: Leader leaving transfers leadership to the longest-tenured member or deletes `social.parties` when empty; kicked members receive `PartyDisbanded`.
  - `SetPartyLootMode { mode: PartyLootMode }`, `SetPartyRole { target_character_id, role: PartyRole }`: Leader-only updates broadcast `PartySync(PartySnapshot)`; loot mode changes apply to subsequent drops only.
- **Party Frame Telemetry:** Arbiters push periodic (~`500`ms, off-tick) `current_hp_pct` and `current_resource_pct` updates so `PartyMember` rows in `PartySync` stay current across boundary handoffs.

---

## 3. Guilds & Guild Bank (`social.guilds`, `social.guild_*`)

### 3.1 Guild Lifecycle, Ranks & Succession

- **Creation & Constraints (`ArpgMetaRequest` `"0x0350"–"0x035A"`):** `CreateGuild { guild_name }` validates name length (`3..24` chars), uniqueness, and profanity, debits `creation_cost_gold` (`10000`) from `currency.wallets`, inserts `social.guilds` (`disbanded_at IS NULL`, `max_guild_size = 200`), creates 4 default `social.guild_ranks` (`Guild Master` ordinal `0` immutable, `Officer` `1`, `Member` `2`, `Initiate` `3`), and inserts the founder in `social.guild_members` (`UNIQUE (character_id)`).
- **Permissions (`GuildPermission`):** Rank flags (`Invite`, `Kick`, `Promote`, `Demote`, `BankDeposit`, `BankWithdraw`, `BankManageTabs`, `EditMotd`, `EditRanks`, `StartGuildEvent`, `UseGuildRepair`) are enforced server-side on `InviteToGuild`, `RespondToGuildInvite` (backed by `social.guild_invites`), `LeaveGuild`, `KickFromGuild`, `SetGuildRank`, `SetGuildRankPermissions`, `SetGuildMotd`, and `DisbandGuild`. Promotions/demotions and kicks are restricted to ranks strictly below the actor's ordinal; transferring `Guild Master` atomically demotes the prior leader to `Officer`.
- **Responses:** Emits `GuildInviteReceived`, `GuildSync(GuildSnapshot)` (carrying `GuildMemberEntry`, `GuildRankInfo`, `GuildBankTabInfo`), `GuildMotdUpdated`, and `GuildDisbanded`.
- **Disband & Inactive Succession:** `DisbandGuild` (leader-only) mails bank items to the leader via `transactions.recovery_inbox`, sets `disbanded_at`, and reserves the guild name for `30` days. A daily job promotes the highest-ranked senior online officer (or longest-tenured member) if `leader_id` has not logged in for `30` days (`social.guild_members.last_login`), broadcasting `SystemAlert`.

### 3.2 Guild Bank (`social.guild_bank_*`)

- **Tabs & Audit:** `social.guild_bank_tabs` (`1` initial tab, max `8`, `50` slots per tab) and `social.guild_bank_items` store shared stackables and `instance_id` equipment; every move appends an immutable row to `social.guild_bank_log`.
- **Deposit & Withdraw:** `GuildBankDeposit { bag_slot }` (`BankDeposit`) and `GuildBankWithdraw { bank_tab, bank_slot }` (`BankWithdraw`) atomically move items between `inventory.bags` and `social.guild_bank_items` while enforcing `social.guild_bank_withdraw_counts` daily per-rank caps (`Officer = 20`, `Member = 0`, `Initiate = 0`, `Guild Master` unlimited). Withdrawals failing final bag delivery fall back to `transactions.recovery_inbox` or return `InventoryFull` / `SystemAlert`.

---

## 4. Friends, Chat & Moderation (`social.friends`, `chat.*`)

### 4.1 Friends & Social Moderation (`"0x0370"–"0x0382"`)

- **Friends:** `SendFriendRequest { target_character_name }` persists `social.friend_requests` (`72`h expiry) and sends `FriendRequestReceived` if online. `RespondToFriendRequest { from_character_id, accepted }` inserts bidirectional rows into `social.friends` (`max_friends_list_size = 100`) and pushes `FriendsSync(FriendsSnapshot)` (`friends`, `blocked`, `pending_sent`, `pending_received`); `RemoveFriend { target_character_id }` deletes both rows. Login/logout/zone-change events push updated `FriendEntry` presence.
- **Blocking & Reporting:** `BlockPlayer { target_character_name }` inserts `chat.blocked_players` (`max_blocked_list_size = 50`) and auto-removes any `social.friends` link; `UnblockPlayer { target_character_id }` clears the block (Edge filters blocked senders before client delivery). `ReportPlayer { target_character_name, reason: ReportReason, details }` inserts `chat.reports` and returns `ReportAcknowledged`; `5` unique reporters in `24`h triggers auto-mute and GM review.

### 4.2 Chat Routing, Rate Limits & Escalation (`"0x0300"–"0x0302"`)

- **Channels:** System (`global`, `trade`), membership (`party:{party_id}`, `guild:{guild_id}` resolved live from `social.*`), direct whispers (`whisper:{sorted_uuid_a}:{sorted_uuid_b}`, online-only), and persistent `custom:*` channels (`chat.channel_subscriptions`) route via per-session Redis pub/sub (`SendChatMessage`, `JoinChannel`, `LeaveChannel` -> `ChatReceived`, `ChatError`, `ChannelJoined`, `ChannelLeft`).
- **Rate Limits, Spam & Mutes:** Redis sliding windows enforce channel caps (`8/min` global/trade, `20/min` party/guild, `15/min` whisper; `4` msgs/`3`s burst -> `10`s cooldown; `5`s duplicate cooldown) alongside stateless profanity/URL/character-flood filters. Active mutes in `chat.mutes` and escalation audit rows in `chat.mute_history` (`10m -> 1h -> 24h -> 7d -> permanent` within a `30`-day window) return `PlayerMuted` / `ArpgMetaErrorCode::Muted`. Pre-filter text is logged in `chat.messages` for `30` days for GM audit.

---

## 5. LFG & Matchmaking Lifecycle (`T3-10` Resolution)

- **Queue & Matching (`"0x0390"–"0x0392"`):** `LfgEnqueue { activity: LfgActivity, role: PartyRole }` adds solo players or partial parties as a unit to a Redis sorted set keyed by original enqueue timestamp (one active queue per character); `LfgDequeue` removes them. Every `5` seconds a matching worker runs greedy FIFO role-fill across [`LfgActivity`](../../../schemas/templates/arpg/meta.yaml) compositions (`Dungeon`: `1` `Tank`, `1` `Healer`, `3` `Damage`, with `Flex` filling `Tank > Healer > Damage`; `WorldBoss` / `OpenWorld`: up to `5` role-free; `PvpArena` / `PvpBattleground`: team-matched) and pushes `LfgQueueUpdate { position, estimated_wait_seconds }` to waiting players.
- **30-Second Ready Check & Backfill (`T3-10`):** On candidate match formation, Meta pushes `LfgReadyCheckPrompt { ready_check_id, activity, timeout_seconds }` (timeout **`30` seconds**). Players reply via `LfgRespondReadyCheck { ready_check_id, accept }`. If any member declines, disconnects, or times out: accepting players are re-inserted at the **head** of the queue preserving their original enqueue timestamp, while decliners/timeouts are dequeued cleanly.
- **Group Binding & Live-Player Instance Transfer (Zero Dual-Live Players):** Once all members accept within `30`s, Meta commits `social.parties` / `social.party_members` (`NeedGreed` for `Dungeon`, `FreeForAll` for `OpenWorld`, leader = longest-waiting player), emits `LfgMatchFound { activity, party_id }` + `PartySync`, and persists durable transfer state transitions in `social.instance_transfers` (`Pending -> Retired -> Confirmed / Failed`) across the 4-step live-player transfer machine:
  1. **Pending retirement (`Pending`):** Meta inserts `social.instance_transfers` with `status = 'Pending'` and dispatches `MeshInternalEvent::GameMetaCommand` (`ArpgMetaCommand::RetireForInstanceTransfer`, deduped via `EventDedupeRing`) to the source Arbiter.
  2. **Source retirement (`Retired`):** Source Arbiter atomically freezes and removes the player entity via `ActionOutcome.despawn_entities`, flushes soft state, and emits `ArpgHardEvent::InstanceTransferRetired { transfer_id, entity_id, character_id, source_arbiter_id, destination_instance_id }`. Meta transitions `social.instance_transfers.status` to `'Retired'`.
  3. **Destination spawn (`Confirmed`):** ONLY after committing `'Retired'` does Meta dispatch `MeshInternalEvent::SpawnEntity` carrying versioned [`ArpgSpawnMetadata`](../../../schemas/templates/arpg/stats.yaml) (`{ transfer_id: Some(transfer_id), destination_instance_id }`, `23 B <= 256 B`) inside `SpawnEntity.spawn_metadata` to the destination Arbiter, increment `handoff_seq` monotonically across transfers (`handoff_seq + 1`, **never** resetting to `0`, matching [`spawn-handshake.md`](../../../engine/meta-platform/spawn-handshake.md) §4), update Redis `SessionMapping`, and trigger `DownstreamPayload::TopologyUpdate` to Edge. Upon committing spawn, `on_entity_spawned` decodes `ArpgSpawnMetadata` and emits `ArpgHardEvent::InstanceTransferSpawned { transfer_id, entity_id, character_id, destination_arbiter_id, destination_instance_id }`, transitioning `social.instance_transfers.status` to `'Confirmed'`. Duplicate `SpawnEntity` delivery (matching `event_id`) replays the original idempotent `SpawnEntityResult` without re-inserting or re-invoking `on_entity_spawned`.
  4. **Rollback & retirement-timeout exit (`Failed`):** Meta transitions `social.instance_transfers.status` to `'Failed'` in two cases:
     - **Before retirement (`Pending -> Failed`):** If source retirement fails or times out before `ArpgHardEvent::InstanceTransferRetired` commits, Meta marks `status = 'Failed'` with `failure_reason` and aborts the transfer without dispatching `SpawnEntity` to the destination (preventing dual-live players).
     - **After retirement (`Retired -> Failed`):** Meta transitions to `'Failed'` and re-spawns the player at their last safe world checkpoint (`last_save_zone`) on the source zone (emitting `ArpgMetaResponse::SystemAlert`) **ONLY** when the destination returns `SpawnEntityResult { accepted: false, reject_reason: SpawnRejectReason }` with a definitive non-spawn reason (`CellFull`, `InvalidPayload`, `AlreadyExists`, or `InternalError`) OR the Mesh Controller emits `ArbiterCrashedEvent` matching `WHERE destination_arbiter_id = $crashed_arbiter_id AND status = 'Retired'` — NEVER on an uncertain spawn timeout, preventing dual-live players. On `SpawnRejectReason::EpochMismatch` (`3`), Meta MUST NOT roll back the transfer: instead it refreshes the Mesh Controller R-Tree and `current_data_epoch`, atomically commits `UPDATE social.instance_transfers SET destination_arbiter_id = $new_arbiter_id WHERE transfer_id = $transfer_id AND status = 'Retired'` verifying **`rows_affected == 1`** (cancelling dispatch if `0` rows updated, e.g. already `Confirmed` or `Failed`!), and only then re-dispatches the **same `event_id`** to the authoritative destination (`spawn-handshake.md` §4); if the bounded refresh/`RetryableEpochLag` retry budget exhausts without a definitive non-spawn rejection, Meta fails closed into the quarantined state below (`status = 'Retired'`). When `SpawnEntityResult` returns `SpawnRejectReason::Expired` (`6`), automatic rollback is likewise **forbidden**: Meta MUST keep `social.instance_transfers` in a quarantined/reconcile state (`status = 'Retired'`, `failure_reason = 'SpawnExpiredQuarantined'`) rather than restoring the source entity, because `Expired` is fail-closed and does NOT prove the destination did not already spawn the character.
