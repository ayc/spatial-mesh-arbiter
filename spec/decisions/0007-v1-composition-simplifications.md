# ADR-0007: v1 Composition Simplifications (Option A+)

- **Status:** Accepted
- **Date:** 2026-12-31
- **Invariants:** `DET-01`, `DET-02`, `DET-03`, `MEM-01`, `MEM-02`, `NET-01`, `NET-02`, `NET-03`, `BOUND-01`
- **Refines:** [`ADR-0002`](0002-event-bus-redpanda.md), [`ADR-0003`](0003-engine-game-boundary.md), [`ADR-0004`](0004-canonical-binary-wire-encoding.md), [`ADR-0005`](0005-v1-arbiter-crash-model.md), [`ADR-0006`](0006-transport-and-spec-versioning.md)

---

## 1. Context

Phase 5.8 hardened individual protocols (handoffs, splits, merges, crash recovery, idempotency, and Event Bus fencing), yet adversarial composition analysis (`tools/spec-oracle/sim_composition.py`) demonstrated that cross-protocol interleavings across readmission, recycled node IDs, unreserved handoff cache slots, post-freeze rejection ordering, stale split grants, expired-cache ambiguity, and crash refunds still harbored eight subtle dual-ownership, lost-entity, cache-overflow, stranded-split, and double-economic-outcome failure modes.

Rather than layering compensating coordination protocols onto v1, this ADR locks the **Option A+** architectural simplifications so every cross-protocol safety invariant holds by construction under minimal state.

---

## 2. Locked v1 Decisions & Explicit Trade-Offs

### 2.1 Fail-Stop Lease Expiry (No Readmission)

- Retired `RequestReadmission` (formerly discriminant 13) and `ReadmitArbiter` (formerly discriminant 21) are **deleted** (discriminants retired and unused).
- Upon `host_monotonic_ms - last_acked_sent_monotonic_ms >= ARBITER_LEASE_DURATION_MS` (`10000` ms) — checked at Step 0 (strictly before Step 2 `HeartbeatAck`) and at the Step 11 host-runner pre-flush gate — an Arbiter performs **irreversible output fencing**: halt all ticks, drop any pending outbound flush, close RUDP and Edge sockets, revoke its Event Bus producer handle, wipe all in-memory simulation state, and re-register as a fresh `Ready` process obtaining a brand-new monotonic `arbiter_id`.
- **Unified 1 Hz heartbeats:** `Ready`, `Shadow`, and `Active` Arbiters all emit the same 1 Hz `ArbiterHeartbeat`. Before Raft-committing `AssignJurisdiction`, `FinalizeSplit`, or `MergeCommitted`, the Controller verifies `now - last_hb_arrival_ms <= CONTROLLER_GRANT_FRESHNESS_MS` (`2000` ms) (aborting pre-commit if stale), and resets the target's 12s reassignment deadline **only** on new ownership grants (`AssignJurisdiction` and `FinalizeSplit`, not `MergeCommitted`).
- **Explicit availability trade-off:** A Controller outage lasting longer than `10` seconds (`ARBITER_LEASE_DURATION_MS`) intentionally fences Arbiters shard-wide and triggers fail-stop state wipe + client reconnect rather than risking split-brain ownership or complex readmission proofs. Standard 2–5s Raft leader elections remain well inside the 10s lease.
- **No empty-pool neighbor expansion:** On crash recovery when the warm pool is empty (`ready_count == 0`), the Controller marks the lost cell `Unassigned` until a `Ready` Arbiter registers rather than expanding surviving neighbors' `Rect` bounds via `AssignJurisdiction`.

### 2.2 Globally Monotonic Never-Reused IDs & Fixed Stack Topics

- `arbiter_id`, `cell_id`, `edge_node_id`, and `ai_node_id` are leased in strictly monotonic, never-reused blocks (`1 <= id < 2^31`; operational exhaustion alert at `2^30`) from PostgreSQL table `meta.id_leases`, globally unique across Blue/Green deployment stacks. A newly elected Raft leader MUST discard any unused in-memory remainder of the previous leader's leased ID block and lease a fresh block from `meta.id_leases`.
- On fresh boot, an Arbiter sends `RegisterArbiter` with `arbiter_id = 0`; the Controller mints a unique ID from its `meta.id_leases` block and responds with `ControllerCommand::RegisterArbiterAck` (23) carrying `{ arbiter_id, stack_id, acked_sent_monotonic_ms }`.
- **Eliminated hazards:**
  - `merged_successor[retired_arbiter_id]` is permanently ABA-free (a retired ID is never reassigned to a recycled warm-pool Arbiter).
  - Redis `SessionMapping` and `edge:{id}:heartbeat` keys never collide across Blue/Green stacks (`account:{account_id}:session` remains global across stacks).
  - Per-Arbiter Redpanda topic proliferation/leaks are replaced by fixed provisioned partitioned topics per stack: `sma.stack.{stack_id}.hard_state` (`<= 64` partitions), `sma.stack.{stack_id}.controller.events`, and `sma.stack.{stack_id}.deadletter.{service}`. Meta delivers `SpawnEntity` and `GameMetaCommand` exclusively over directly addressed authenticated Meta-to-Arbiter TCP (`WireMessageType::MESH_INTERNAL_EVENT = 20`, no shared `commands` topic).

### 2.3 Fence-First Lookup & Broker End-Offset Crash Drain

- `OwnershipEpochFence` records carry `new_epoch = fenced_epoch + 1` on retiring cells (`new_arbiter_id = 0` `Unassigned` sentinel when warm pool is empty; persisted durably in `meta.ownership_epoch_fences` keyed by `(stack_id, cell_id, fenced_epoch)` via order-independent complete-row upsert converging both `max_valid_tick = LEAST(meta.ownership_epoch_fences.max_valid_tick, excluded.max_valid_tick)` and `new_arbiter_id` — **after** Raft-committing `MergeCommitted` on Merge and before sending `FinalizeMerge`/`UpdateNeighbors`; permanently retired cells are never reassigned or marked `Unassigned`). Meta Event Bus consumers perform **fence-first lookup** keyed by `(stack_id, cell_id, fenced_epoch)` with **no** cross-cell `current_epoch` comparison.
- Before transferring an entity's `EventDedupeEntry` records via `EntityHandoffMessage::Commit`, `SplitSourceFrozen`, or `MergeSourceFrozen`, the source Arbiter MUST confirm `acks=all` broker durability via the contiguous-prefix `published_hard_event_seq` watermark across ALL partitions (and any Arbiter whose off-loop publisher cannot confirm `acks=all` for `>= ARBITER_LEASE_DURATION_MS` — checked both at Step 0 and immediately before every broker produce call — executes fail-stop output fencing), guaranteeing prior-producer confirmations are already committed on the broker before the destination acquires authority.
- On crash recovery, the Controller revokes the crashed Arbiter's producer, persists `OwnershipEpochFence` (`max_valid_tick = last_known_tick + 660`), captures the committed broker end offset of **every** partition in `sma.stack.{stack_id}.hard_state` (`<= 64` partitions; including empty partitions as `0`), and publishes `ArbiterCrashedEvent` carrying `stack_id`, `fenced_epoch`, and `partition_end_offsets: vec<PartitionEndOffset>` (`max_len: 64`).
- Meta's crash reconciliation barrier waits until consumer committed offsets satisfy `committed_offset >= end_offset` on **every** partition (including empty partitions = `0`) **and** zero unresolved rows exist in `meta.dlq_pending` for the stack (`WHERE stack_id = $stack_id AND resolved = false`, covering prior cells/epochs after split/merge/handoff re-dispatch and `(stack_id, 0, 0)` sentinels), then releases off-loop game-template Meta consumers of `ArbiterCrashedEvent` (standard Event Bus services, preserving the locked 14-callback `GamePlugin` seam) to run crash rollbacks such as cross-instance transfer rollbacks (which MUST fail closed / quarantine whenever global `SessionMapping` points to any `arbiter_id != $crashed_arbiter_id` not explicitly confirmed `Dead`, including unknown cross-stack IDs). **All** `transactions.pending` `PENDING -> REFUNDED` reconciliations (both crash-triggered and timeout/login) MUST additionally satisfy the 4-step executable broker-offset cut across all `'ACTIVE'` and `'DRAINING'` stacks (`safe_tick = min(controller_tick, min_live_arbiter_tick) >= tx.expires_at_tick` observed `>= CONTROLLER_REASSIGN_LEASE_MS + 1000 ms` (`13000` ms) ago in Controller monotonic time, capturing and draining `end_offset` on every partition including idle partitions) plus global `WHERE resolved = false` — ensuring no delayed command sent to an earlier live Arbiter before a multi-handoff return cycle (`A -> B -> A`, Split+Handoff, or Handoff+Merge) can confirm after a refund.
- Spatial world-object crash deferral runs in off-loop game-template Meta consumers of `ArbiterCrashedEvent`, matching persisted object coordinates scoped strictly by `stack_id = $stack_id` against `ArbiterCrashedEvent.lost_bounds` directly (no `TopologyCommittedEvent` or extra `GamePlugin` callback required).

### 2.4 Immediate Single-Tick Claims (Refinement of `T1-04`)

- The engine removes deferred multi-tick claim-window machinery: `ProposalAcceptance`, `ProposalRejection`, and `ActionOutcome.{deferred_pending, proposal_accepts, proposal_rejections}` are deleted from `spec/schemas/engine/entity_core.yaml`.
- Contended actions resolve deterministically in a single tick ("first processed wins" under ascending `(entity_id, client_seq)` Step 5 order and Step-4-before-Step-5 admission), emitting a single immediate `ActionAck` or `ActionFailed`.
- (ARPG template schemas and combat vectors migrate to match in Pass 5.9b.)

### 2.5 Single-Hop Best-Effort Remote Leech & Procs

- Redirect forwarding (`max_forwards = 2`) for remote leech and reactive proc relays is dropped in favor of **single-hop best-effort delivery** to current neighbor Arbiters using distinct deterministic `event_id` domains.
- If the target entity has already moved away from the addressed neighbor (stale owner), the receiver drops the relay cleanly and increments drop telemetry rather than chaining multi-hop forwards.

### 2.6 Fuzz-Verified Protocol Invariants & Dedupe Hardening

- **Wire-level hardening paired with Option A+:**
  - `COMPLETED_HANDOFF_CACHE_TTL_TICKS = 1200` (`20s` at 60Hz) paired with `COMPLETED_HANDOFF_CACHE_SKEW_GUARD_TICKS = 30`: `CompletedHandoffEntry` (`41` B, carrying `commit_tick`) evicts strictly when `receiver_tick > entry.commit_tick + COMPLETED_HANDOFF_CACHE_TTL_TICKS + COMPLETED_HANDOFF_CACHE_SKEW_GUARD_TICKS` (`> entry.commit_tick + 1230`), while both direct `Commit` (`CommitAck.status`) and `CheckHandoffCommitted` (`HandoffCommittedReply.status`) return fail-closed `Unknown` when `receiver_tick + COMPLETED_HANDOFF_CACHE_SKEW_GUARD_TICKS >= commit_tick + COMPLETED_HANDOFF_CACHE_TTL_TICKS` (`>= commit_tick + 1170`).
  - `completed_handoffs` slots are reserved at `Prepare` (`len(completed_handoffs) + len(pending_shadows) + staged_merge_imports < COMPLETED_HANDOFF_CACHE_MAX_ENTRIES`, else `CacheFull`). `PreFreeze` converts cleared uncommitted inbound shadows into abort tombstones using their already-reserved slots (`0` extra slots) and settles within `PRE_FREEZE_SETTLE_BUDGET_TICKS = 240`.
  - `Commit` checks `completed_handoffs` **first** even during `PreFreeze` or `CutoverFrozen`.
  - `HandoffPeerStatus::Unknown` (3) and `HandoffCommittedStatus::Unknown` (2) enforce fail-closed behavior on expired cache for BOTH direct `Commit` and Controller `CheckHandoffCommitted` (sender discards, never rolls back).
  - `PreFreeze` settles both `TransferPending` (immediate abort) and `CommittedPendingAck` (wait) outbound handoffs **before** sealing the final WAL snapshot.
  - Higher-`handoff_seq` `Prepare` or merge promotion clears any stale outbound `CommittedPendingAck` for the same entity (ping-pong safety).
  - `EventDedupeEntry` expands to `42` bytes with `outcome_code: u16`; `export_for_entity` projects active global `ring_latch` onto transferring entities (`entity_latch = max(entity_latch, ring_latch)`); `SpawnRejectReason::Expired` (6) enforces fail-closed instance-transfer handling (no automatic rollback).
- **Fuzz verification (`tools/spec-oracle/sim_composition.py`):**
  - **1,000 randomized interleaved adversarial traces × 260 ticks** (with real 1 Hz heartbeats and 180-tick status queries) covering concurrent handoffs, splits, merges, crashes, lease pauses, broker partitions, DLQ replays, and pending transactions, plus **1,000 strict no-crash entity-conservation traces** (0 discarded, 0 unsettled ops), verify zero violations of the composition invariants:
    1. **Single Owner (`INV-1`):** At most one actively simulating owner per entity at every tick (catches post-freeze commit-before-cache, expired-cache resurrection, late direct `Commit` after TTL, and recycled-ID `merged_successor` hijack).
    2. **Entity Conservation (`INV-2`):** Zero lost entities across splits, merges, and ping-pong handoffs when no crash touches the entity (catches final-WAL-before-outbound-settle and stale `CommitAck` deletion).
    3. **At Most One Economic Outcome (`INV-3`):** No `PendingTransaction` is ever both `Confirmed` and `Refunded` (catches premature crash refund before broker end-offset drain).
    4. **No Stranded Split (`INV-4`):** A split child never rejects `FinalizeSplit` for lease staleness after the parent has yielded authority (catches stale `FinalizeSplit` grant timestamps; post-commit transit/pause expiry triggers fail-stop + `ADR-0005` 12s crash recovery).
    5. **Strict Cache Capacity Bound (`INV-5`):** `len(completed_handoffs) + len(pending_shadows) + staged_merge_imports <= COMPLETED_HANDOFF_CACHE_MAX_ENTRIES` at every tick (catches unreserved `Prepare` slots and `PreFreeze` shadow drops without abort tombstones).
    6. **Fail-Stop Lease Isolation & Single Active Topology Op (`INV-6`):** Expired leases halt output irreversibly without readmission, and each Arbiter participates in at most one active Split or Merge at any instant.

---

## 3. Consequences

- Cross-protocol safety holds with dramatically less protocol state: no readmission state machine, no `merged_successor` ABA hazard, no multi-tick deferred claim buffers, no multi-hop relay forwarding, and no per-Arbiter topic sprawl.
- `wire_protocol_version` advances to `11` (rejecting v10 and older per `ADR-0004` / `ADR-0006`; `game_schema_versions.arpg` remains `7`).
- Operators accept that a Controller outage exceeding `10` seconds causes shard-wide Arbiter fail-stop fencing and client reconnect, documented in `spec/ops/deployment-and-orchestration.md`.
- `tools/spec-oracle/sim_composition.py` remains the executable regression harness proving both that **30/30** historical Phase 5.8–5.20 bugs fail under `--mode reproduce-5.8` and that Option A+ passes with zero violations across 1,000×260 interleaved traces (exercising per-partition FIFO / cross-partition out-of-order publisher queuing & flushing, all four `GameMetaCommand` refusal paths, unified `safe_tick` crash+timeout refunds, and multi-handoff delayed-command delivery) and 1,000×260 strict no-crash conservation traces under `--mode all --traces 1000 --ticks 260`.
