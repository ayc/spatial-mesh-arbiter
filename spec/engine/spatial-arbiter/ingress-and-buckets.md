# Ingress Queues, Token Buckets & Epoch Buffering

- **Status:** Normative
- **Invariants:** `DET-02`, `DET-03`, `MEM-01`, `MEM-02`, `MEM-03`, `NET-01`, `NET-03`, `NET-04`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`BootConfig`](../../schemas/engine/config.yaml), [`LedgerLimits`](../../schemas/engine/primitives.yaml), [`ActionProposal` / `EngineAction` / `ControllerCommand` / `MeshInternalEvent` / `DownstreamPayload`](../../schemas/engine/envelopes.yaml), [`RejectReason`](../../schemas/engine/client_wire.yaml)
- **Related Specs:** [`tick-loop.md`](tick-loop.md), [`idempotency-ledger.md`](idempotency-ledger.md), [`../mesh-controller/data-epoch.md`](../mesh-controller/data-epoch.md)

---

## 1. Purpose

Every Spatial Arbiter sits behind untrusted network boundaries and must absorb bursts, misbehaving clients, and temporary epoch skew without exhausting memory or starving honest entities. All ingress queues, per-entity rate limiters, and lag buffers enforce hard compile- or boot-time caps (`MEM-01`) and fail closed with explicit rejection messages (`MEM-02`).

---

## 2. Bounded Ingress Queues (`BootConfig`)

Queue capacities are immutable startup guardrails configured via `BootConfig` in [`spec/schemas/engine/config.yaml`](../../schemas/engine/config.yaml):

| Queue | `BootConfig` Field | Default | Producer / Transport | Overflow Policy (`MEM-02`) |
| :--- | :--- | ---: | :--- | :--- |
| `external_inbox` | `external_inbox_capacity` | `5000` | Edge Nodes / AI Nodes (`ActionProposal`) | Reject non-movement with `ActionFailed` (`RejectReason::QueueFull`, code `5`); drop/coalesce `Movement`. |
| `internal_inbox` | `internal_inbox_capacity` | `2000` | Neighbor Arbiters (`MeshInternalEvent` over authenticated RUDP) | Fail closed: do not enqueue; increment `internal_inbox_drop_count`. Reliable RUDP sender retries; idempotency ledger absorbs duplicates. |
| `controller_inbox` | `controller_inbox_capacity` | `256` | Mesh Controller (`ControllerCommand` over TCP) | Apply TCP backpressure / increment `controller_inbox_overflow_count`. Never silently discard control-plane commands. |
| `stale_proposals_buffer` | `stale_proposals_capacity` | `1000` | Holdover from prior `tick()` awaiting `data_epoch` | Reject non-movement with `ActionFailed` (`RejectReason::QueueFull`, code `5`); drop/coalesce `Movement`. |

### 2.1 Strict Pre-Ingress Order & Zero-Trust Gates

Inbound packets execute in the following strict non-reorderable pipeline order (`MEM-01`, `MEM-03`):

1. **Canonical framing (`NET-04`):** Decode per [`ADR-0004`](../../decisions/0004-canonical-binary-wire-encoding.md). Reject truncated bytes, invalid `bool`/`option` tags, unknown enum discriminants, out-of-order maps, or `max_len` violations with `RejectReason::MalformedFrame` (`0`).
2. **Protocol version (`NET-04`):** Reject unsupported `wire_version` with `RejectReason::UnsupportedVersion` (`1`).
3. **Intra-mesh auth (`NET-03`):** Every `MeshInternalEvent` and Edge-to-Arbiter `ActionProposal` arriving over UDP MUST pass the 69-byte `MeshAuthHeader` verification (valid `dest_kind == local_node_kind`, `dest_id == local_node_id`, `auth_epoch`, mandatory channel per `WireMessageType` and inner variant, unconditional `seq >= 1` for non-`RUDP_ACK_ONLY`, replay check keyed by `(sender_kind, sender_id, auth_epoch)` retaining the previous epoch during rotation grace, constant-time HMAC-SHA256 over `header[0..37] || payload_bytes`) per [`ADR-0006`](../../decisions/0006-transport-and-spec-versioning.md) §2.2 **before** touching `internal_inbox`, `external_inbox`, or RUDP retransmission buffers.
4. **Allowed external actions:** `external_inbox` accepts only the three `EngineAction` variants (`Movement`, `InitiateLogout`, `GameIntent`). Authoritative internal envelopes (`OpaqueRelay`, handoff messages, `SpawnEntity`, `GameMetaCommand`) arriving from an Edge path MUST be rejected immediately.
5. **Routing, lifecycle & duplicate-outcome check BEFORE token-bucket admission:**
   - If the Arbiter's fail-stop lease has expired (`host_monotonic_ms - last_acked_sent_monotonic_ms >= ARBITER_LEASE_DURATION_MS`), it halts ticks, closes RUDP/Edge sockets, revokes its Event Bus producer, wipes state, and re-registers under a new monotonic `arbiter_id` (no readmission per `ADR-0007`).
   - If the Arbiter is in `CutoverFrozen` awaiting `FinalizeSplit`/`AbortSplit` (forwarding **ONLY** proposals targeting `child_bounds`, keeping `parent_bounds` local!) or `FinalizeMerge`/`AbortMerge` (forwarding proposals targeting the retiring cell's bounds to `absorbing_arbiter_id`), OR if `entity_id` is inside a `MAX_EVENT_AGE_TICKS` post-cutover/post-handoff forwarding drain window, forward the `ActionProposal` directly to the new owning Arbiter **without consuming tokens or emitting `ActionFailed(EntityNotFound)`**.
   - On a split child, merge absorber, or handoff receiver holding an active `ShadowPendingCommit`, enqueue arriving/forwarded proposals into the bounded `pre_promotion_queue` (`PRE_PROMOTION_BUFFER_CAP = 1024`; overflow rejects explicitly with `ActionFailed` / `RejectReason::QueueFull`, abort/expiry rejects with `ActionFailed` / `RejectReason::TopologyChanged`) without token penalty until promotion drains it.
   - Otherwise, if `entity_id` is not locally owned: if `proposal.topology_epoch > current_topology_epoch`, enqueue into the bounded `stale_proposals_buffer` (§4 — never allocating a per-entity token bucket, rejecting explicitly with `RejectReason::QueueFull` on saturation or `RejectReason::TopologyMismatch` on `MAX_EVENT_AGE_TICKS` timeout, `MEM-01`); otherwise reject immediately with `RejectReason::EntityNotFound` (`7`) (or `RejectReason::TopologyMismatch` if `proposal.topology_epoch < current_topology_epoch` per §4) **before** allocating any token-bucket entry (`MEM-01`).
   - **Duplicate / cached-outcome check BEFORE rate-limit deduction:** For non-movement proposals matching a completed `(event_id, entity_id)` entry anywhere in the 60-tick active horizon (inserted into bucket `executing_arbiter.current_tick % 60`, never `client_tick`, and queried via the horizon-wide O(1) secondary index `active_key_index` across **all `60` active ring buckets plus up to `15` future-skew `deferred_buckets`**, pruned atomically on rotation/clock-jump — including entries imported across handoff via `EntityLedgerKey.outcome_code: u16`), immediately replay the original terminal outcome (`ActionAck` for `outcome_code == 0`, `ActionFailed` with engine `RejectReason = outcome_code - 1` for `1..=255`, or game-plugin `ActionRejection.reason_code` for `0x0100..=0xFFFF`) **without** deducting tokens or returning `RateLimited`.
6. **Per-entity token bucket admission (`MEM-03`) & epoch gates (§3, §4):** Consume tokens only after step 5 confirms local ownership and non-duplicate `event_id`, then check `topology_epoch` / `data_epoch` and queue into `external_inbox` or `stale_proposals_buffer`.

---

## 3. Per-Entity Proposal Token Bucket (`MEM-03`)

Every external `ActionProposal` MUST pass a per-`EntityId` token bucket before entering `external_inbox`. This isolates noisy or compromised sessions so one actor cannot exhaust shared inbox capacity.

### 3.1 Configuration & State

| Parameter | Source | Default | Meaning |
| :--- | :--- | ---: | :--- |
| `proposal_bucket_capacity` | `BootConfig` | `24` | Maximum burst tokens retained per entity. |
| `proposal_bucket_refill_per_tick` | `BootConfig` | `2` | Tokens replenished per elapsed Arbiter tick. |
| `tokens` | Per-entity runtime (`u16`) | `proposal_bucket_capacity` | Current available tokens; initialized full on first arrival. |
| `last_refill_tick` | Per-entity runtime (`u64`) | `current_tick` | Tick at which `tokens` was last replenished. |

### 3.2 Refill & Consumption Rule

```text
function bucket_try_consume(bucket, now_tick: u64, cost: u16, cfg: BootConfig) -> bool:
    elapsed = u64_sub_sat(now_tick, bucket.last_refill_tick)
    if elapsed > 0:
        refill = elapsed * cfg.proposal_bucket_refill_per_tick
        bucket.tokens = min(bucket.tokens + refill, cfg.proposal_bucket_capacity)
        bucket.last_refill_tick = now_tick

    if bucket.tokens < cost:
        return false
    bucket.tokens -= cost
    return true
```

- **Arithmetic safety:** Intermediate refill addition uses wide unsigned integer arithmetic (≥128-bit) clamped to `proposal_bucket_capacity` so overflow cannot wrap `tokens` to a small value.
- **Action costs (`BootConfig`):**
  - `EngineAction::Movement`: consumes `BootConfig.movement_action_token_cost` (default `1`). On denial, drop/coalesce silently (no `ActionFailed` frame is emitted; latest accepted movement wins).
  - `EngineAction::GameIntent` and `EngineAction::InitiateLogout`: consume `BootConfig.discrete_action_token_cost` (default `3`, matching legacy rate-limit budget). On denial, emit `DownstreamPayload::ActionFailed` with `reason_code = RejectReason::RateLimited` (`3`) and MUST NOT enqueue the proposal.
- **Bounded allocation & GC (`MEM-01`):** Token buckets MUST ONLY be created for currently owned entities. Proposals targeting an unknown `entity_id` MUST be rejected with `RejectReason::EntityNotFound` (`7`) **before** allocating any token bucket entry (preventing memory exhaustion via forged entity IDs) — **except** unowned proposals carrying `proposal.topology_epoch > current_topology_epoch`, which route to the bounded `stale_proposals_buffer` during Step 5 (§2.1 step 5 / §4, still without allocating any token bucket entry!). When an entity despawns or hands off away from this Arbiter, its token bucket entry MUST be removed immediately.

---

## 4. `topology_epoch` & `data_epoch` Matching & Lag Buffering

Every `ActionProposal` carries both `topology_epoch: u32` and `data_epoch: u32`. An Arbiter MUST validate both epochs before executing a proposal:

- **`topology_epoch` gate & Scenario E buffering unification:**
  - **If `entity_id` is currently locally owned by this Arbiter:** **ACCEPT and process the proposal regardless of `msg.topology_epoch`** (whether `<` or `>` — ownership is already fenced by per-entity `handoff_seq`, and `topology_epoch` is cell-local; preserves Scenario A `dropped_movement_proposals == 0` and prevents higher-epoch → lower-epoch handoff lockout).
  - **If `entity_id` has an in-flight handoff, split, or merge shadow:** buffer arriving proposals in **`pre_promotion_queue`** (`PRE_PROMOTION_BUFFER_CAP = 1024`; overflow rejects explicitly with `ActionFailed` / `RejectReason::QueueFull`, abort/expiry rejects with `ActionFailed` / `RejectReason::TopologyChanged`).
  - **If `entity_id` is unowned (no local entity and no active shadow):**
    - If `proposal.topology_epoch > current_topology_epoch`: buffer in **`stale_proposals_buffer`** (re-evaluated via `next_tick_stale_buffer`, subject to `max_event_age_ticks` and `stale_proposals_capacity` in §4.2, emitting explicit `ActionFailed` with `RejectReason::QueueFull` on saturation or `RejectReason::TopologyMismatch` on timeout — zero silent drops).
    - If `proposal.topology_epoch < current_topology_epoch`: forward to the new owner if `entity_id` is inside an active split/merge/handoff `MAX_EVENT_AGE_TICKS` forwarding drain window; otherwise reject non-movement proposals with `ActionFailed` (`RejectReason::TopologyMismatch`) and drop movement silently.
- **`data_epoch` gate (Scenario D):**

| Condition | Action for Non-Movement (`GameIntent` / `InitiateLogout`) | Action for `Movement` |
| :--- | :--- | :--- |
| `proposal.data_epoch == current_data_epoch` | Proceed to deduplication and execution. | Proceed to coalesced movement validation ([`tick-loop.md`](tick-loop.md) §3). |
| `proposal.data_epoch < current_data_epoch` | Reject immediately with `ActionFailed` (`RejectReason::DataEpochMismatch`, code `4`). | Drop silently (no terminal ack). |
| `proposal.data_epoch > current_data_epoch` | Attempt non-blocking swap from staged epoch queue (§4.1). If not yet ready, buffer in `next_tick_stale_buffer` until ready or timeout (§4.2). | Attempt non-blocking swap. If not yet ready, buffer in `next_tick_stale_buffer` if capacity remains and age < `MAX_EVENT_AGE_TICKS`; else drop silently. |

### 4.1 Opportunistic Epoch Activation

If a newer `data_epoch` has already passed off-tick download, SHA-256 verification, and parsing in the bounded SPSC queue (see [`../mesh-controller/data-epoch.md`](../mesh-controller/data-epoch.md)), the Arbiter swaps immediately at the tick boundary without stalling buffered proposals.

### 4.2 Lag Horizon (`MAX_EVENT_AGE_TICKS`)

Each buffered proposal records `local_arrival_tick = current_tick` on first deferral so timeout enforcement relies strictly on the Arbiter's monotonic tick counter (immune to client clock skew, `DET-03`).

```text
if u64_sub_sat(current_tick, local_arrival_tick) >= cfg.max_event_age_ticks:
    if proposal.topology_epoch > current_topology_epoch:
        emit ActionFailed(proposal.event_id, RejectReason::TopologyMismatch, "topology_epoch_sync_timeout")
    else:
        emit ActionFailed(proposal.event_id, RejectReason::DataEpochMismatch, "data_epoch_sync_timeout")
else if len(next_tick_stale_buffer) >= cfg.stale_proposals_capacity:
    emit ActionFailed(proposal.event_id, RejectReason::QueueFull, "stale_buffer_full")
else:
    next_tick_stale_buffer.push_back((proposal, local_arrival_tick))
```

- Default `max_event_age_ticks` is `60` (`LedgerLimits.MAX_EVENT_AGE_TICKS`, 1.0 second at 60Hz).
- Proposals held in `stale_proposals_buffer` are re-evaluated on the next tick in Step 5 of [`tick-loop.md`](tick-loop.md).
- Non-movement proposals that enter `external_inbox` are guaranteed exactly one terminal outcome (`ActionAck` or `ActionFailed`) from the owning Arbiter (`NET-01`).

---

## 5. Unified Deduplication & Relay Rule (`MEM-01`, `NET-03`)

1. **External discrete proposals (`ActionProposal`):** Checked for duplicates **before** token-bucket deduction (§2.1 step 5) under `(event_id, entity_id)` against the 60-tick ledger via the horizon-wide O(1) `active_key_index` across **all `60` active ring buckets plus up to `15` future-skew `deferred_buckets`** (inserted into bucket `executing_arbiter.current_tick % 60`, storing `outcome_code: u16` — `0 = Accepted`, `1..=255 = RejectReason + 1`, `0x0100..=0xFFFF = Game-plugin ActionRejection.reason_code` — carried across handoffs in `EntityLedgerKey` / `LedgerEntrySnapshot`). On duplicate `event_id`: suppress re-execution and replay the cached `ActionAck` or `ActionFailed(reason)` without charging tokens (`NET-01`).
2. **Authoritative internal events (`OpaqueRelay`, `SpawnEntity`, `EdgeNodeDead`, `GameMetaCommand`):**
   - `OpaqueRelay`: checked via [`EventIdempotencyLedger`](idempotency-ledger.md) under `(relay.event_id, relay.target_id)` and `relay.impact_tick` (`Inserted` -> `resolve_internal_relay`, `DeferUntilTick` -> `stale_proposals_buffer`, `Duplicate` -> suppress, `Overflow` / `Expired` -> fail closed + telemetry).
   - `SpawnEntity`, `EdgeNodeDead`, and `GameMetaCommand`: carry `issued_tick: u64`; reject any command where `current_tick >= issued_tick + EVENT_DEDUPE_TTL_TICKS` as `Expired`, and deduplicate strictly by **`event_id: uuid`** in the transferable bounded **`EventDedupeRing`** (`EVENT_DEDUPE_CAPACITY = 8192`, `EVENT_DEDUPE_TTL_TICKS = 3600`, failing closed with `QueueFull` if globally full/latched or per-entity latched in `entity_event_dedupe_latches[entity_id]` — zero silent drops, `idempotency-ledger.md` §4.2). **Game-blind authority-transition refusal (`BOUND-01`, using engine-visible fields only):** for `SpawnEntity` (which carries engine-visible `snapshot.core.position`), reply `SpawnEntityResult { accepted: false, reject_reason: SpawnRejectReason::EpochMismatch (3) }` WITHOUT inserting into `EventDedupeRing` whenever the Arbiter is `Draining`, `CutoverFrozen` (`freeze_all` or `snapshot.core.position` inside `child_bounds`), in `AwaitingCommitDecision` (`snapshot.core.position` inside staged bounds or `entity_id` in `staged_entities`), or no longer owns `snapshot.core.position`. For `GameMetaCommand` (whose `payload` is opaque and carries only engine-visible `entity_id`), refuse/close WITHOUT inserting into `EventDedupeRing` and WITHOUT calling `apply_meta_command(entity_core = None)` whenever: (a) `entity_id != 0` and the Arbiter is `Draining`, `CutoverFrozen` (`freeze_all` or `entity_id` in `freeze_target_entities`), in `AwaitingCommitDecision` with `entity_id` in `staged_entities`, holds `entity_id` in outbound `CommittedPendingAck` (held aside awaiting `CommitAck`), holds an active inbound `ShadowPendingCommit` for `entity_id`, OR has `entity_id` in its bounded `MAX_EVENT_AGE_TICKS` (`60`-tick) post-Split / post-handoff transferred-entity refusal set (`recently_transferred_entities`, capped at `COMPLETED_HANDOFF_CACHE_MAX_ENTRIES = 4096` with `MAX_EVENT_AGE_TICKS` TTL sweep and cleared immediately if `entity_id` lawfully returns via a higher-`handoff_seq` handoff/merge!), OR (b) **`entity_id == 0`** (cell-scoped opaque command) and the Arbiter is in **`CutoverFrozen`, `Draining`, OR `AwaitingCommitDecision`** (unconditional fail-closed pause so Meta's outbox retries once cutover/finalization completes, `../meta-platform/spawn-handshake.md` §4). Otherwise, `SpawnEntity` checks active `entities.contains_key(&entity_id)`, and `GameMetaCommand` accepts `entity_id == 0` **and** any truly absent non-transitioning local `entity_id`, delivering the command to `apply_meta_command` with `entity_core = None` and `entity_ext = None` (never rejecting prematurely at engine ingress) so plugins can emit deterministic refund/compensation hard events!
3. **One-hop limit:** An Arbiter receiving a `MeshInternalEvent` MUST NOT re-relay it as another broadcast hop. Only the originating Arbiter holding the external `ActionProposal` fans out boundary relays.

---

## 6. Metrics & Observability

Conforming Arbiters SHOULD expose non-blocking counters (updated outside pure state hashes):

- `external_inbox_depth`, `internal_inbox_depth`, `controller_inbox_depth`, `stale_buffer_depth`
- `reject_rate_limited_total`, `reject_queue_full_total`, `reject_data_epoch_mismatch_total`
- `internal_inbox_drop_total`, `mesh_auth_failed_total`
