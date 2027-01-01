-- ARPG Template Meta Services PostgreSQL DDL
-- Extracted and normalized from docs/1-architecture/04-meta-services.md.
-- Q32.32 fixed-point coordinates are stored as signed BIGINT raw bits (DET-01).

-- ============================================================================
-- SCHEMAS
-- ============================================================================

CREATE SCHEMA IF NOT EXISTS identity;
CREATE SCHEMA IF NOT EXISTS lifecycle;
CREATE SCHEMA IF NOT EXISTS meta;
CREATE SCHEMA IF NOT EXISTS inventory;
CREATE SCHEMA IF NOT EXISTS loot;
CREATE SCHEMA IF NOT EXISTS currency;
CREATE SCHEMA IF NOT EXISTS transactions;
CREATE SCHEMA IF NOT EXISTS progression;
CREATE SCHEMA IF NOT EXISTS quests;
CREATE SCHEMA IF NOT EXISTS chat;
CREATE SCHEMA IF NOT EXISTS social;

-- ============================================================================
-- IDENTITY
-- ============================================================================

CREATE TABLE identity.accounts (
    account_id      UUID PRIMARY KEY,
    email           TEXT UNIQUE NOT NULL,
    password_hash   TEXT NOT NULL,          -- bcrypt/argon2
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    banned_until    TIMESTAMPTZ
);

CREATE TABLE identity.characters (
    character_id    UUID PRIMARY KEY,
    account_id      UUID NOT NULL REFERENCES identity.accounts,
    display_name    TEXT UNIQUE NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_save_zone  JSONB NOT NULL,         -- { "x": ..., "y": ... } in Q32.32 raw integer bits
    last_login_at   TIMESTAMPTZ
);

-- EntityID allocation ledger (tracks generation counters per index slot)
CREATE TABLE identity.entity_id_pool (
    index_slot          INTEGER PRIMARY KEY,
    current_generation  INTEGER NOT NULL DEFAULT 0,
    assigned_to         UUID REFERENCES identity.characters,
    assigned_at         TIMESTAMPTZ
);

-- ============================================================================
-- LIFECYCLE
-- ============================================================================

-- Active respawn timers (ephemeral — cleared on spawn or server restart)
CREATE TABLE lifecycle.respawn_timers (
    character_id    UUID PRIMARY KEY,
    died_at         TIMESTAMPTZ NOT NULL,
    respawn_at      TIMESTAMPTZ NOT NULL,
    cause_event_id  UUID,                   -- Links to ArpgHardEvent::PlayerDied
    cancelled       BOOLEAN NOT NULL DEFAULT false
);

-- Save zone definitions (designer-authored, loaded from config)
CREATE TABLE lifecycle.save_zones (
    zone_id         TEXT PRIMARY KEY,
    display_name    TEXT NOT NULL,
    x               BIGINT NOT NULL,        -- Q32.32 raw i64 bits
    y               BIGINT NOT NULL,        -- Q32.32 raw i64 bits
    is_default      BOOLEAN NOT NULL DEFAULT false,
    required_level  INTEGER NOT NULL DEFAULT 0
);

-- ============================================================================
-- INVENTORY
-- ============================================================================

-- Item instances: every non-stackable item in the game.
CREATE TABLE inventory.item_instances (
    instance_id         BIGINT PRIMARY KEY CHECK (instance_id > 0),     -- Snowflake ID or sequence (wire 0 = NULL)
    base_item_id    BIGINT NOT NULL CHECK (base_item_id >= 0 AND base_item_id <= 4294967295),      -- u32 wire parity; references items.json
    quality_tier    INTEGER NOT NULL DEFAULT 0, -- 0=Common, 1=Uncommon, 2=Rare, 3=Epic, 4=Legendary
    durability      INTEGER CHECK (durability IS NULL OR (durability >= 0 AND durability <= 65535)),     -- NULL for non-degradable items (u16 parity with DurabilityInfo)
    max_durability  INTEGER CHECK (max_durability IS NULL OR (max_durability >= 0 AND max_durability <= 65535)), -- NULL for non-degradable items (u16 parity with DurabilityInfo)
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    source          TEXT NOT NULL DEFAULT 'drop' -- 'drop', 'quest', 'crafted', 'vendor', 'gm'
);

-- Rolled affixes on item instances. Uniques store fixed_affixes with slot_type = 'fixed'.
CREATE TABLE inventory.item_affixes (
    instance_id         BIGINT NOT NULL CHECK (instance_id > 0) REFERENCES inventory.item_instances ON DELETE CASCADE,
    affix_id        INTEGER NOT NULL CHECK (affix_id >= 0 AND affix_id <= 65535), -- Matches wire ResolvedAffix.affix_id (u16)
    tier            SMALLINT NOT NULL,
    slot_type       TEXT NOT NULL,          -- 'prefix', 'suffix', 'implicit', 'fixed'
    ordinal         SMALLINT NOT NULL DEFAULT 0,
    PRIMARY KEY (instance_id, affix_id)
);

-- Bag inventory: character -> item mapping.
-- Stackables use base_item_id with quantity >= 1 and NULL instance_id.
-- Equipment uses instance_id with quantity = 1.
CREATE TABLE inventory.bags (
    character_id    UUID NOT NULL,
    slot            INTEGER NOT NULL,
    base_item_id    BIGINT NOT NULL CHECK (base_item_id >= 0 AND base_item_id <= 4294967295),
    instance_id     BIGINT CHECK (instance_id IS NULL OR instance_id > 0) REFERENCES inventory.item_instances,
    quantity        BIGINT NOT NULL DEFAULT 1 CHECK (quantity >= 0 AND quantity <= 4294967295),
    PRIMARY KEY (character_id, slot),
    CONSTRAINT valid_quantity CHECK (
        (instance_id IS NULL AND quantity >= 1) OR
        (instance_id IS NOT NULL AND quantity = 1)
    )
);

-- Equipped items (always instance-based, never stackable).
CREATE TABLE inventory.equipment (
    character_id    UUID NOT NULL,
    slot_name       TEXT NOT NULL,          -- 'head', 'chest', 'main_hand', etc.
    instance_id         BIGINT NOT NULL CHECK (instance_id > 0) REFERENCES inventory.item_instances,
    PRIMARY KEY (character_id, slot_name)
);

-- Character attribute allocations (level-up point distribution).
CREATE TABLE inventory.attribute_allocations (
    character_id    UUID PRIMARY KEY,
    vigor           SMALLINT NOT NULL DEFAULT 0,
    agility         SMALLINT NOT NULL DEFAULT 0,
    endurance       SMALLINT NOT NULL DEFAULT 0,
    intellect       SMALLINT NOT NULL DEFAULT 0,
    perception      SMALLINT NOT NULL DEFAULT 0,
    willpower       SMALLINT NOT NULL DEFAULT 0,
    spirit          SMALLINT NOT NULL DEFAULT 0,
    attunement      SMALLINT NOT NULL DEFAULT 0,
    resolve         SMALLINT NOT NULL DEFAULT 0,
    fortune         SMALLINT NOT NULL DEFAULT 0,
    presence        SMALLINT NOT NULL DEFAULT 0,
    cunning         SMALLINT NOT NULL DEFAULT 0,
    unspent_points  SMALLINT NOT NULL DEFAULT 0
);

CREATE INDEX idx_bags_character ON inventory.bags (character_id);
CREATE INDEX idx_equipment_character ON inventory.equipment (character_id);
CREATE INDEX idx_item_instances_base ON inventory.item_instances (base_item_id);
CREATE INDEX idx_item_affixes_instance ON inventory.item_affixes (instance_id);

-- ============================================================================
-- LOOT
-- ============================================================================

-- Runtime loot tracking (state machine).
CREATE TABLE loot.drops (
    drop_id                    UUID PRIMARY KEY,
    table_id                   TEXT NOT NULL,      -- Which drop table produced this
    monster_type_id            BIGINT NOT NULL CHECK (monster_type_id >= 0 AND monster_type_id <= 4294967295), -- u32 wire parity
    instance_id                BIGINT CHECK (instance_id IS NULL OR instance_id > 0),    -- NULL for stackables (wire 0); references inventory.item_instances for equipment
    base_item_id               BIGINT NOT NULL CHECK (base_item_id >= 0 AND base_item_id <= 4294967295),  -- u32 wire parity
    quality_tier               INTEGER NOT NULL,
    quantity                   BIGINT NOT NULL DEFAULT 1 CHECK (quantity >= 0 AND quantity <= 4294967295),
    location_x                 BIGINT NOT NULL,    -- Vec2F.x as Q32.32 raw i64 bits
    location_y                 BIGINT NOT NULL,    -- Vec2F.y as Q32.32 raw i64 bits
    stack_id                   BIGINT NOT NULL CHECK (stack_id >= 0 AND stack_id <= 4294967295), -- Isolates Blue/Green stacks during spatial crash deferral.
    cell_id                    BIGINT NOT NULL CHECK (cell_id >= 0 AND cell_id <= 4294967295), -- Initial spawning cell_id; crash deferral matches static (location_x, location_y) scoped by stack_id against ArbiterCrashedEvent.lost_bounds (no TopologyCommittedEvent required).
    arbiter_id                 INTEGER NOT NULL,
    status                     TEXT NOT NULL DEFAULT 'ROLLED',
    -- ROLLED -> SPAWNED -> CLAIMED (normal)
    -- ROLLED -> SPAWNED -> DEFERRED -> CLAIMED (crash recovery)
    -- ROLLED -> SPAWNED -> DEFERRED -> EXPIRED (unclaimed)
    eligible_entities          JSONB NOT NULL,     -- eligible entity IDs from MonsterDied participants
    distribution_mode          TEXT NOT NULL DEFAULT 'FreeForAll' CHECK (distribution_mode IN ('FreeForAll', 'RoundRobin', 'MasterLoot', 'NeedGreed')), -- LootDistributionMode
    assigned_character_id      UUID,               -- character_id for RoundRobin/MasterLoot/NeedGreed winner (NULL = any eligible)
    assignment_expires_at_tick BIGINT NOT NULL DEFAULT 0 CHECK (assignment_expires_at_tick >= 0),
    claimed_by                 UUID,               -- character_id on claim
    created_at                 TIMESTAMPTZ NOT NULL DEFAULT now(),
    despawn_at                 TIMESTAMPTZ NOT NULL,
    deferred_at                TIMESTAMPTZ,
    expires_at                 TIMESTAMPTZ
);

-- Bad luck protection counters (per character, per drop table, per unique item).
CREATE TABLE loot.pity_counters (
    character_id        UUID NOT NULL,
    table_id            TEXT NOT NULL,
    item_id             BIGINT NOT NULL CHECK (item_id >= 0 AND item_id <= 4294967295),
    kill_count          INTEGER NOT NULL DEFAULT 0,
    last_drop_at        TIMESTAMPTZ,
    PRIMARY KEY (character_id, table_id, item_id)
);

-- World boss lockouts (prevents kill-cycling for loot).
CREATE TABLE loot.boss_lockouts (
    character_id        UUID NOT NULL,
    monster_type_id     BIGINT NOT NULL CHECK (monster_type_id >= 0 AND monster_type_id <= 4294967295),
    locked_until        TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (character_id, monster_type_id)
);

CREATE INDEX idx_drops_status ON loot.drops (status) WHERE status IN ('SPAWNED', 'DEFERRED');
CREATE INDEX idx_drops_arbiter ON loot.drops (arbiter_id, status);
CREATE INDEX idx_drops_cell ON loot.drops (cell_id, status);
CREATE INDEX idx_drops_location ON loot.drops (stack_id, location_x, location_y) WHERE status = 'SPAWNED';
CREATE INDEX idx_drops_eligible ON loot.drops USING gin (eligible_entities);
CREATE INDEX idx_pity_character ON loot.pity_counters (character_id);
CREATE INDEX idx_lockouts_character ON loot.boss_lockouts (character_id);

-- ============================================================================
-- CURRENCY & ECONOMY
-- ============================================================================

CREATE TABLE currency.wallets (
    character_id    UUID NOT NULL,
    currency_id     TEXT NOT NULL,
    balance         BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (character_id, currency_id),
    CONSTRAINT positive_balance CHECK (balance >= 0)
);

CREATE TABLE currency.auction_listings (
    listing_id      UUID PRIMARY KEY,
    seller_id       UUID NOT NULL,
    item_id         BIGINT NOT NULL CHECK (item_id >= 0 AND item_id <= 4294967295),
    instance_id     BIGINT CHECK (instance_id IS NULL OR instance_id > 0), -- Preserves rolled item affixes for listed equipment (wire 0 = NULL)
    quantity        BIGINT NOT NULL DEFAULT 1 CHECK (quantity >= 0 AND quantity <= 4294967295),
    buyout_price    BIGINT NOT NULL,
    currency_id     TEXT NOT NULL DEFAULT 'gold',
    listed_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at      TIMESTAMPTZ NOT NULL,
    status          TEXT NOT NULL DEFAULT 'ACTIVE' -- ACTIVE|SOLD|EXPIRED|CANCELLED
);

-- ============================================================================
-- TRANSACTIONS, RECOVERY INBOX & IDEMPOTENCY
-- ============================================================================

CREATE TABLE transactions.pending (
    tx_id           UUID PRIMARY KEY,
    character_id    UUID NOT NULL,
    tx_type         TEXT NOT NULL,          -- e.g., 'ConsumeItem'
    item_id         BIGINT CHECK (item_id IS NULL OR (item_id >= 0 AND item_id <= 4294967295)),
    instance_id     BIGINT CHECK (instance_id IS NULL OR instance_id > 0), -- Preserves rolled item affixes on refunds (wire 0 = NULL)
    quantity        BIGINT NOT NULL DEFAULT 1 CHECK (quantity >= 0 AND quantity <= 4294967295),
    arbiter_id      INTEGER NOT NULL,
    expires_at_tick BIGINT NOT NULL CHECK (expires_at_tick >= 0),
    status          TEXT NOT NULL DEFAULT 'PENDING', -- PENDING|CONFIRMED|REFUNDED (terminal transitions only)
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at     TIMESTAMPTZ
);

CREATE TABLE transactions.recovery_inbox (
    entry_id        UUID PRIMARY KEY,
    character_id    UUID NOT NULL,
    item_id         BIGINT NOT NULL CHECK (item_id >= 0 AND item_id <= 4294967295),
    instance_id     BIGINT CHECK (instance_id IS NULL OR instance_id > 0), -- Preserves rolled item affixes on full-bag claims (wire 0 = NULL)
    quantity        BIGINT NOT NULL DEFAULT 1 CHECK (quantity >= 0 AND quantity <= 4294967295),
    reason          TEXT NOT NULL,          -- Maps to InboxReason enum
    source_tx_id    UUID,                   -- Links back to pending transaction
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at      TIMESTAMPTZ NOT NULL DEFAULT (now() + INTERVAL '30 days'),
    claimed         BOOLEAN NOT NULL DEFAULT false,
    claimed_at      TIMESTAMPTZ
);

-- Durable consumer deduplication ledger for exactly-once Meta event processing.
CREATE TABLE transactions.idempotency_keys (
    event_id        UUID NOT NULL,
    consumer_group  TEXT NOT NULL,
    processed_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (event_id, consumer_group)
);

CREATE INDEX idx_pending_character ON transactions.pending (character_id, status);
CREATE INDEX idx_inbox_character ON transactions.recovery_inbox (character_id, claimed);
CREATE INDEX idx_idempotency_processed_at ON transactions.idempotency_keys (processed_at);

-- ============================================================================
-- PROGRESSION
-- ============================================================================

CREATE TABLE progression.character_level (
    character_id        UUID PRIMARY KEY,
    level               INTEGER NOT NULL DEFAULT 1,
    current_xp          BIGINT NOT NULL DEFAULT 0,
    total_xp_earned     BIGINT NOT NULL DEFAULT 0,
    attribute_points    INTEGER NOT NULL DEFAULT 0,
    talent_points       INTEGER NOT NULL DEFAULT 0,
    unspent_attribute   INTEGER NOT NULL DEFAULT 0,
    unspent_talent      INTEGER NOT NULL DEFAULT 0,
    last_respec_at      TIMESTAMPTZ
);

CREATE TABLE progression.talent_allocations (
    character_id        UUID NOT NULL,
    tree_id             TEXT NOT NULL,      -- 'body', 'mind', 'soul', 'fate'
    node_id             TEXT NOT NULL,      -- References talent-trees.json
    current_rank        INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (character_id, node_id)
);

CREATE TABLE progression.skill_unlocks (
    character_id        UUID NOT NULL,
    unlock_id           TEXT NOT NULL,      -- e.g., 'ability_slot_3', 'passive_slot_2'
    unlocked_at_level   INTEGER NOT NULL,
    PRIMARY KEY (character_id, unlock_id)
);

CREATE TABLE progression.pvp_diminishing (
    killer_id           UUID NOT NULL,
    victim_id           UUID NOT NULL,
    kill_count          INTEGER NOT NULL DEFAULT 1,
    first_kill_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_kill_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (killer_id, victim_id)
);

CREATE TABLE progression.paragon (
    character_id        UUID PRIMARY KEY,
    paragon_level       INTEGER NOT NULL DEFAULT 0,
    paragon_xp          BIGINT NOT NULL DEFAULT 0
);

CREATE INDEX idx_talent_character ON progression.talent_allocations (character_id);
CREATE INDEX idx_pvp_dim_reset ON progression.pvp_diminishing (last_kill_at);

-- ============================================================================
-- QUESTS, ACHIEVEMENTS & REPUTATION
-- ============================================================================

CREATE TABLE quests.character_quests (
    character_id     UUID NOT NULL,
    quest_id         TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'IN_PROGRESS',
    -- IN_PROGRESS | COMPLETED | FAILED | ABANDONED | AVAILABLE
    accepted_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at     TIMESTAMPTZ,
    completion_count INTEGER NOT NULL DEFAULT 0,
    last_reset_at    TIMESTAMPTZ,
    branch_chosen    TEXT,
    PRIMARY KEY (character_id, quest_id)
);

CREATE TABLE quests.objective_progress (
    character_id    UUID NOT NULL,
    quest_id        TEXT NOT NULL,
    objective_id    TEXT NOT NULL,
    current_count   INTEGER NOT NULL DEFAULT 0,
    required_count  INTEGER NOT NULL,
    completed       BOOLEAN NOT NULL DEFAULT false,
    PRIMARY KEY (character_id, quest_id, objective_id)
);

CREATE TABLE quests.character_achievements (
    character_id    UUID NOT NULL,
    achievement_id  TEXT NOT NULL,
    unlocked_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (character_id, achievement_id)
);

CREATE TABLE quests.achievement_progress (
    character_id    UUID NOT NULL,
    achievement_id  TEXT NOT NULL,
    current_count   INTEGER NOT NULL DEFAULT 0,
    required_count  INTEGER NOT NULL,
    PRIMARY KEY (character_id, achievement_id)
);

CREATE TABLE quests.character_reputation (
    character_id    UUID NOT NULL,
    faction_id      TEXT NOT NULL,
    reputation      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (character_id, faction_id)
);

CREATE INDEX idx_quests_character ON quests.character_quests (character_id, status);
CREATE INDEX idx_quests_reset ON quests.character_quests (last_reset_at) WHERE status = 'AVAILABLE';
CREATE INDEX idx_ach_progress ON quests.achievement_progress (character_id);
CREATE INDEX idx_reputation ON quests.character_reputation (character_id);

-- ============================================================================
-- CHAT & MODERATION
-- ============================================================================

CREATE TABLE chat.messages (
    message_id      UUID PRIMARY KEY,
    channel_id      TEXT NOT NULL,
    sender_id       UUID NOT NULL,          -- character_id
    sender_name     TEXT NOT NULL,          -- Denormalized for GM search
    content         TEXT NOT NULL,          -- Original text (pre-profanity-filter)
    filtered        BOOLEAN NOT NULL DEFAULT false,
    sent_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_chat_messages_sender ON chat.messages (sender_id, sent_at DESC);
CREATE INDEX idx_chat_messages_channel ON chat.messages (channel_id, sent_at DESC);

CREATE TABLE chat.mutes (
    character_id    UUID PRIMARY KEY,
    muted_until     TIMESTAMPTZ NOT NULL,   -- 'infinity' for permanent mutes
    reason          TEXT NOT NULL,
    issued_by       UUID,                   -- GM character_id, NULL for auto-mutes
    offense_count   INT NOT NULL DEFAULT 1,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE chat.mute_history (
    mute_id         UUID PRIMARY KEY,
    character_id    UUID NOT NULL,
    muted_until     TIMESTAMPTZ NOT NULL,
    reason          TEXT NOT NULL,
    issued_by       UUID,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_chat_mute_history_char ON chat.mute_history (character_id, created_at DESC);

CREATE TABLE chat.blocked_players (
    character_id         UUID NOT NULL,
    blocked_character_id UUID NOT NULL,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (character_id, blocked_character_id)
);

CREATE TABLE chat.reports (
    report_id       UUID PRIMARY KEY,
    reporter_id     UUID NOT NULL,
    reported_id     UUID NOT NULL,
    reason          TEXT NOT NULL,          -- ReportReason enum value
    details         TEXT,
    message_id      UUID,
    status          TEXT NOT NULL DEFAULT 'pending', -- 'pending', 'reviewed', 'actioned', 'dismissed'
    reviewed_by     UUID,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    reviewed_at     TIMESTAMPTZ
);
CREATE INDEX idx_chat_reports_reported ON chat.reports (reported_id, created_at DESC);
CREATE INDEX idx_chat_reports_status ON chat.reports (status) WHERE status = 'pending';

CREATE TABLE chat.channel_subscriptions (
    character_id    UUID NOT NULL,
    channel_id      TEXT NOT NULL,          -- Only custom:* channels
    joined_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (character_id, channel_id)
);

-- ============================================================================
-- SOCIAL (PARTY, GUILD, FRIENDS)
-- ============================================================================

CREATE TABLE social.parties (
    party_id        UUID PRIMARY KEY,
    leader_id       UUID NOT NULL,
    loot_mode       TEXT NOT NULL DEFAULT 'FreeForAll',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE social.party_members (
    party_id        UUID NOT NULL REFERENCES social.parties ON DELETE CASCADE,
    character_id    UUID NOT NULL UNIQUE,   -- Single-party constraint
    role            TEXT NOT NULL DEFAULT 'Flex',
    joined_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (party_id, character_id)
);

CREATE TABLE social.guilds (
    guild_id        UUID PRIMARY KEY,
    guild_name      TEXT UNIQUE NOT NULL,
    leader_id       UUID NOT NULL,
    motd            TEXT NOT NULL DEFAULT '',
    bank_gold       BIGINT NOT NULL DEFAULT 0,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    disbanded_at    TIMESTAMPTZ
);

CREATE TABLE social.guild_ranks (
    guild_id        UUID NOT NULL REFERENCES social.guilds ON DELETE CASCADE,
    rank_name       TEXT NOT NULL,
    ordinal         SMALLINT NOT NULL,      -- 0 = Guild Master (immutable)
    permissions     JSONB NOT NULL DEFAULT '[]',
    PRIMARY KEY (guild_id, rank_name)
);
CREATE UNIQUE INDEX idx_guild_ranks_ordinal ON social.guild_ranks (guild_id, ordinal);

CREATE TABLE social.guild_members (
    guild_id        UUID NOT NULL REFERENCES social.guilds ON DELETE CASCADE,
    character_id    UUID NOT NULL UNIQUE,   -- Single-guild constraint
    rank_name       TEXT NOT NULL DEFAULT 'Initiate',
    joined_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_login      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (guild_id, character_id),
    FOREIGN KEY (guild_id, rank_name) REFERENCES social.guild_ranks (guild_id, rank_name)
);

CREATE TABLE social.guild_bank_tabs (
    guild_id        UUID NOT NULL REFERENCES social.guilds ON DELETE CASCADE,
    tab_index       INTEGER NOT NULL CHECK (tab_index >= 0 AND tab_index <= 65535),
    tab_name        TEXT NOT NULL DEFAULT 'Tab',
    PRIMARY KEY (guild_id, tab_index)
);

CREATE TABLE social.guild_bank_items (
    guild_id        UUID NOT NULL,
    tab_index       INTEGER NOT NULL CHECK (tab_index >= 0 AND tab_index <= 65535),
    slot_index      INTEGER NOT NULL CHECK (slot_index >= 0 AND slot_index <= 65535),
    base_item_id    BIGINT NOT NULL CHECK (base_item_id >= 0 AND base_item_id <= 4294967295),
    quantity        BIGINT NOT NULL DEFAULT 1 CHECK (quantity >= 0 AND quantity <= 4294967295),
    instance_id     BIGINT CHECK (instance_id IS NULL OR instance_id > 0),
    PRIMARY KEY (guild_id, tab_index, slot_index),
    FOREIGN KEY (guild_id, tab_index) REFERENCES social.guild_bank_tabs (guild_id, tab_index)
);

CREATE TABLE social.guild_bank_log (
    log_id          UUID PRIMARY KEY,
    guild_id        UUID NOT NULL,
    character_id    UUID NOT NULL,
    action          TEXT NOT NULL,          -- 'deposit', 'withdraw'
    base_item_id    BIGINT NOT NULL CHECK (base_item_id >= 0 AND base_item_id <= 4294967295),
    quantity        BIGINT NOT NULL DEFAULT 1 CHECK (quantity >= 0 AND quantity <= 4294967295),
    instance_id     BIGINT CHECK (instance_id IS NULL OR instance_id > 0),
    tab_index       INTEGER NOT NULL CHECK (tab_index >= 0 AND tab_index <= 65535),
    slot_index      INTEGER NOT NULL CHECK (slot_index >= 0 AND slot_index <= 65535),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_guild_bank_log ON social.guild_bank_log (guild_id, created_at DESC);

CREATE TABLE social.guild_bank_withdraw_counts (
    guild_id        UUID NOT NULL,
    character_id    UUID NOT NULL,
    withdraw_date   DATE NOT NULL DEFAULT CURRENT_DATE,
    count           INT NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, character_id, withdraw_date)
);

CREATE TABLE social.friends (
    character_id    UUID NOT NULL,
    friend_id       UUID NOT NULL,
    added_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (character_id, friend_id)
);

CREATE TABLE social.friend_requests (
    from_id         UUID NOT NULL,
    to_id           UUID NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at      TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (from_id, to_id)
);

CREATE TABLE social.guild_invites (
    guild_id        UUID NOT NULL REFERENCES social.guilds,
    invited_id      UUID NOT NULL,
    invited_by      UUID NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at      TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (guild_id, invited_id)
);

CREATE TABLE social.instance_transfers (
    transfer_id              UUID PRIMARY KEY,
    character_id             UUID NOT NULL REFERENCES identity.characters,
    entity_id                BIGINT NOT NULL,
    source_arbiter_id        BIGINT NOT NULL CHECK (source_arbiter_id >= 0 AND source_arbiter_id <= 4294967295),
    destination_instance_id  BIGINT NOT NULL CHECK (destination_instance_id >= 0 AND destination_instance_id <= 4294967295),
    destination_arbiter_id   BIGINT NOT NULL CHECK (destination_arbiter_id >= 0 AND destination_arbiter_id <= 4294967295),
    status                   TEXT NOT NULL CHECK (status IN ('Pending', 'Retired', 'Confirmed', 'Failed')),
    failure_reason           TEXT,
    created_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at               TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_instance_transfers_char ON social.instance_transfers (character_id, status);

-- ============================================================================
-- META OWNERSHIP EPOCH FENCES (Pass 5.8a/b durable Event Bus cutoffs)
-- ============================================================================

CREATE TABLE meta.ownership_epoch_fences (
    stack_id       BIGINT NOT NULL CHECK (stack_id >= 0 AND stack_id <= 4294967295),
    cell_id        BIGINT NOT NULL CHECK (cell_id >= 0 AND cell_id <= 4294967295),
    fenced_epoch   BIGINT NOT NULL CHECK (fenced_epoch >= 0),
    new_epoch      BIGINT NOT NULL CHECK (new_epoch >= 0),
    new_arbiter_id BIGINT NOT NULL CHECK (new_arbiter_id >= 0 AND new_arbiter_id <= 4294967295), -- 0 = Unassigned sentinel when warm pool is empty; valid leased arbiter_id >= 1
    max_valid_tick BIGINT NOT NULL CHECK (max_valid_tick >= 0),
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (stack_id, cell_id, fenced_epoch)
);

-- ============================================================================
-- META ID LEASES, CRASH DRAIN BARRIERS & DLQ PENDING (Phase 5.10 Option A+)
-- ============================================================================

-- Globally unique monotonic never-reused u32 ID block leases across Blue/Green stacks
-- (1 <= id < 2^31; operational exhaustion alert at 2^30; next_id = 2^31 marks exhaustion).
CREATE TABLE meta.id_leases (
    namespace   TEXT PRIMARY KEY CHECK (namespace IN ('arbiter_id', 'cell_id', 'edge_node_id', 'ai_node_id')),
    next_id     BIGINT NOT NULL DEFAULT 1 CHECK (next_id >= 1 AND next_id <= 2147483648),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

INSERT INTO meta.id_leases (namespace, next_id) VALUES
    ('arbiter_id', 1),
    ('cell_id', 1),
    ('edge_node_id', 1),
    ('ai_node_id', 1)
ON CONFLICT (namespace) DO NOTHING;

-- Durable broker end-offset crash drain tracking per (stack_id, crashed_arbiter_id, partition_id).
CREATE TABLE meta.crash_drain_barriers (
    stack_id            BIGINT NOT NULL CHECK (stack_id >= 0 AND stack_id <= 4294967295),
    crashed_arbiter_id  BIGINT NOT NULL CHECK (crashed_arbiter_id >= 1 AND crashed_arbiter_id < 2147483648),
    partition_id        INTEGER NOT NULL CHECK (partition_id >= 0),
    end_offset          BIGINT NOT NULL CHECK (end_offset >= 0),
    drained             BOOLEAN NOT NULL DEFAULT false,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (stack_id, crashed_arbiter_id, partition_id)
);

-- Unresolved DLQ triage barrier keyed on HardEventRecord fields (stack_id, cell_id, ownership_epoch, event_id).
-- Undecodable poison records (whose cell_id/ownership_epoch cannot be parsed) MUST be inserted with
-- sentinel (cell_id = 0, ownership_epoch = 0) (live leased cell_id >= 1, active ownership_epoch >= 1),
-- blocking crash refunds stack-wide until resolved = true.
CREATE TABLE meta.dlq_pending (
    stack_id        BIGINT NOT NULL CHECK (stack_id >= 0 AND stack_id <= 4294967295),
    cell_id         BIGINT NOT NULL CHECK (cell_id >= 0 AND cell_id <= 4294967295),
    ownership_epoch BIGINT NOT NULL CHECK (ownership_epoch >= 0),
    event_id        UUID NOT NULL,
    consumer_group  TEXT NOT NULL,
    resolved        BOOLEAN NOT NULL DEFAULT false,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at     TIMESTAMPTZ,
    PRIMARY KEY (stack_id, cell_id, ownership_epoch, event_id, consumer_group)
);
CREATE INDEX idx_dlq_pending_unresolved ON meta.dlq_pending (stack_id, cell_id, ownership_epoch) WHERE resolved = false;
