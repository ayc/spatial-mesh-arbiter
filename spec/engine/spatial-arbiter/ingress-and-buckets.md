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

### 2.1 Zero-Trust Pre-Ingress Gates

Before an inbound envelope enters any queue:

1. **Canonical framing (`NET-04`):** Decode per [`ADR-0004`](../../decisions/0004-canonical-binary-wire-encoding.md). Reject truncated bytes, invalid `bool`/`option` tags, unknown enum discriminants, out-of-order maps, or `max_len` violations with `RejectReason::MalformedFrame` (code `0`).
2. **Protocol version (`NET-04`):** Reject unsupported `wire_version` with `RejectReason::UnsupportedVersion` (code `1`).
3. **Intra-mesh auth (`NET-03`):** Every `MeshInternalEvent` arriving over UDP MUST pass `MeshAuthHeader` verification (valid `auth_epoch`, monotonic per-sender replay/sequence check, constant-time HMAC-SHA256 over `header[0..31] || payload_bytes`) per [`ADR-0006`](../../decisions/0006-transport-and-spec-versioning.md) §2.2 **before** touching `internal_inbox` or RUDP retransmission buffers.
4. **Allowed external actions:** `external_inbox` accepts only the three `EngineAction` variants (`Movement`, `InitiateLogout`, `GameIntent`). Authoritative internal envelopes (`OpaqueRelay`, handoff messages, `SpawnEntity`) arriving from an Edge path MUST be rejected immediately.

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
- **Bounded allocation & GC (`MEM-01`):** Token buckets MUST ONLY be created for currently owned entities. Proposals targeting an unknown `entity_id` MUST be rejected with `RejectReason::EntityNotFound` (`7`) **before** allocating any token bucket entry (preventing memory exhaustion via forged entity IDs). When an entity despawns or hands off away from this Arbiter, its token bucket entry MUST be removed immediately.

---

## 4. `topology_epoch` & `data_epoch` Matching & Lag Buffering

Every `ActionProposal` carries both `topology_epoch: u32` and `data_epoch: u32`. An Arbiter MUST validate both epochs before executing a proposal:

- **`topology_epoch` gate (Scenario E):**
  - If `proposal.topology_epoch > current_topology_epoch`: this Arbiter has not yet received the latest `UpdateNeighbors` / `AssignJurisdiction` from the Mesh Controller. Buffer the proposal in `next_tick_stale_buffer` (subject to the same `max_event_age_ticks` and `stale_proposals_capacity` limits in §4.2, emitting explicit `ActionFailed` with `RejectReason::QueueFull` or `RejectReason::TopologyMismatch` on saturation or timeout — zero silent drops).
  - If `proposal.topology_epoch < current_topology_epoch`:
    - **If `entity_id` is still locally owned by this Arbiter:** **ACCEPT and process normally** (in-flight packets sent just before a split/merge cutover for entities that remained on this cell MUST NOT be dropped or rejected — preserves Scenario A `dropped_movement_proposals == 0`).
    - **If `entity_id` is no longer locally owned:** forward to the new owner if `entity_id` is inside an active split/merge/handoff `MAX_EVENT_AGE_TICKS` forwarding drain window; otherwise reject non-movement proposals with `ActionFailed` (`RejectReason::TopologyMismatch`) and drop movement silently.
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

## 5. Proposal Deduplication & Relay Rule

1. **Duplicate external proposals:** After epoch checks pass, non-movement proposals are checked against the Arbiter's deduplication state keyed by `event_id: uuid`. Replayed `event_id` values are suppressed without re-executing `resolve_game_action`.
2. **Internal relays (`OpaqueRelay`):** Every `MeshInternalEvent::OpaqueRelay` is checked through the [Event Idempotency Ledger](idempotency-ledger.md) using `(relay.event_id, relay.target_id)` and `relay.impact_tick`.
   - `Inserted`: invoke `resolve_internal_relay` on `relay.target_id`.
   - `DeferUntilTick`: hold in bounded `stale_proposals_buffer` until `current_tick >= relay.impact_tick`.
   - `Duplicate`: suppress silently.
   - `Overflow` or `Expired`: fail closed (drop application; increment `overflow_drop_count` on `Overflow`).
3. **One-hop limit:** An Arbiter receiving a `MeshInternalEvent` MUST NOT re-relay it as another broadcast hop. Only the originating Arbiter holding the external `ActionProposal` fans out boundary relays.

---

## 6. Metrics & Observability

Conforming Arbiters SHOULD expose non-blocking counters (updated outside pure state hashes):

- `external_inbox_depth`, `internal_inbox_depth`, `controller_inbox_depth`, `stale_buffer_depth`
- `reject_rate_limited_total`, `reject_queue_full_total`, `reject_data_epoch_mismatch_total`
- `internal_inbox_drop_total`, `mesh_auth_failed_total`
