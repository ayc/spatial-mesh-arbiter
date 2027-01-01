# Split & Merge Orchestration Policy

- **Status:** Normative
- **Invariants:** `DET-01`, `DET-02`, `DET-04`, `NET-02`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`ControllerCommand::BeginSplit` / `ControllerCommand::BeginMerge` / `ArbiterHeartbeat`](../../schemas/engine/envelopes.yaml), [`SplitHandoffMessage` / `MergeHandoffMessage`](../../schemas/engine/handoffs.yaml), [`Rect`](../../schemas/engine/primitives.yaml)
- **Related Specs:** [`rtree-topology.md`](rtree-topology.md), [`warm-pool.md`](warm-pool.md), [`global-events.md`](global-events.md), [`../spatial-arbiter/kinematic-dilation.md`](../spatial-arbiter/kinematic-dilation.md), [`../../protocols/split.md`](../../protocols/split.md), [`../../protocols/merge.md`](../../protocols/merge.md)

---

## 1. Deterministic Rebalancing Policy

Rebalancing decisions are driven **strictly by deterministic entity counts** (`ArbiterHeartbeat.entity_count`) and geometric cell dimensions (`Rect`)—never by hardware-dependent metrics such as CPU percentage, memory RSS, or OS load average. This guarantees identical scaling decisions across heterogeneous hosts and reproducible conformance tests.

All threshold checks compare `q32_32` dimensions using `ADR-0001` fixed-point arithmetic (`DET-01`).

---

## 2. Structural Lower Bound: `min_cell_size`

Every Arbiter leaf cell MUST satisfy:

```text
width  = fx_sub_sat(bounds.max.x, bounds.min.x)
height = fx_sub_sat(bounds.max.y, bounds.min.y)
can_split = (width >= 2 * min_cell_size) or (height >= 2 * min_cell_size)
```

- `min_cell_size` is configured at shard boot (default `"40.0"` m, matching `LiveConfig.max_spell_range = "40.0"` m, strictly less than `LiveConfig.combat_radius = "45.0"` m) so standard local interactions remain within one neighbor hop (`TTL=1`).
- **Hard floor (also enforced under sustained dilation, `T3-08`):** The Controller MUST **never** split a cell along an axis whose resulting child dimension would fall below `min_cell_size`. When a cell reaches `min_cell_size` on both axes and remains overloaded, the Arbiter absorbs load via [Kinematic Dilation](../spatial-arbiter/kinematic-dilation.md) and soft-collision separation rather than subdividing further.

---

## 3. Split & Merge Hysteresis Rules

To prevent rapid split/merge oscillation ("flapping") when entity count hovers near a threshold, the Controller enforces separate high/low thresholds **and** minimum dwell windows:

| Parameter | Typical Default | Role |
| :--- | ---: | :--- |
| `split_entity_threshold` | `400` | High watermark triggering split eligibility (`entity_count > split_entity_threshold`). |
| `merge_entity_threshold` | `150` | Combined sibling low watermark (`A.entity_count + B.entity_count < merge_entity_threshold`). |
| `split_hysteresis_ticks` | `180` (3s) | Consecutive ticks above `split_entity_threshold` required before issuing `BeginSplit`. |
| `merge_hysteresis_ticks` | `600` (10s) | Consecutive ticks below `merge_entity_threshold` required before issuing `BeginMerge`. |
| `rebalance_cooldown_ticks` | `300` (5s) | Minimum cooldown after a cell completes a split or merge before participating in another rebalance. |

### 3.1 Split Eligibility & Axis Selection

A cell `P` is eligible to split when **all** of the following hold:

1. `P` is in `Allocated` state with no active split or merge in flight.
2. `P.entity_count > effective_split_threshold` (scaled by `1.5x` if [Warm Pool](warm-pool.md) conservation mode is active) continuously for `split_hysteresis_ticks`.
3. `can_split == true` (`width >= 2 * min_cell_size` or `height >= 2 * min_cell_size`).
4. At least one `Ready` Arbiter is available in the Warm Pool.
5. `current_tick - P.last_rebalance_tick >= rebalance_cooldown_ticks`.

**Deterministic split line:** Split along the **longer axis** (tie-break: split vertically along X when `width == height`). Compute the midpoint snapped deterministically inside `q32_32` so both `parent_bounds` and `child_bounds` remain `>= min_cell_size`, share zero overlap, and cover `P.bounds` with zero gaps ([`rtree-topology.md`](rtree-topology.md) §2.1).

### 3.2 Merge Eligibility & Winner Election

Two sibling cells `(A, B)` are eligible to merge when **all** of the following hold:

1. Both `A` and `B` are `Allocated` with no active split or merge in flight.
2. `A.bounds ∪ B.bounds` forms an exact axis-aligned `Rect` with zero gaps and zero third-party overlap.
3. `A.entity_count + B.entity_count < merge_entity_threshold` continuously for `merge_hysteresis_ticks`.
4. `current_tick - max(A.last_rebalance_tick, B.last_rebalance_tick) >= rebalance_cooldown_ticks`.

**Deterministic winner election:** The **absorbing Arbiter** (`absorbing_arbiter_id`) is the sibling with the **lower `arbiter_id`**; the higher `arbiter_id` is the **retiring Arbiter**.

---

## 4. Controller Orchestration Flows

### 4.1 Split (`ControllerCommand::BeginSplit`)

Full cross-process wire states, WAL catch-up, idempotency ledger partitioning, and failure/abort handling are canonical in [`../../protocols/split.md`](../../protocols/split.md). From the Controller's perspective (SOLE irrevocable Raft-persisted decider):

1. Allocate `child_arbiter_id` from the [Warm Pool](warm-pool.md).
2. Generate unique `split_id: uuid` and Raft-commit a split-initiated intent record (`split_id`, `parent_arbiter_id`, `child_arbiter_id`, `topology_epoch`, `parent_bounds`, `child_bounds`) **before** dispatching `BeginSplit` so any newly elected Raft leader always discovers undecided in-flight splits.
3. Send `ControllerCommand::BeginSplit { split_id, topology_epoch, child_arbiter_id, child_tcp_endpoint, parent_bounds, child_bounds }` to parent `P` over TCP.
4. Track split state until readiness (`ArbiterControlMessage::SplitReady`) or abort timeout. On readiness, schedule `cutover_tick >= pre_freeze_start_tick + PRE_FREEZE_SETTLE_BUDGET_TICKS` (`PRE_FREEZE_SETTLE_BUDGET_TICKS = 240`, `4s` minimum lead time), stage `(parent_bounds, child_bounds)` in the R-Tree, increment `topology_epoch`, send `ControllerCommand::CommitSplit` to parent and child (deferring neighbor `UpdateNeighbors` until **after** Raft commit!), and wait up to `SPLIT_CUTOVER_TIMEOUT_TICKS = 600` (`10s`) for **BOTH** `ArbiterControlMessage::SplitSourceFrozen` (emitted **only after** parent flushes all `HardEventRecord`s through `cutover_tick - 1` with `acks=all`) AND `ArbiterControlMessage::SplitPromoted` with matching `(cutover_tick, final_wal_tick, final_wal_seq)` (Controller derives `SplitPromoted`'s `cutover_tick` from `final_wal_tick + 1` and verifies exact equality with the scheduled `cutover_tick`).
5. If both arrive before timeout, Controller checks `now - child_last_hb_arrival_ms <= CONTROLLER_GRANT_FRESHNESS_MS` (`2000` ms) **BEFORE** Raft-committing `Committed` (taking the Abort path pre-commit if stale!), resets the child's 12s reassignment deadline on commit, Raft-commits `SplitCommitted` (**parent retains `(parent_cell_id, parent_ownership_epoch)` uninterrupted — never fenced; child starts fresh on `(child_cell_id, child_ownership_epoch = 1)` allocated from `meta.id_leases`**), sends `ControllerCommand::FinalizeSplit { split_id, parent_cell_id, parent_ownership_epoch, child_cell_id, child_ownership_epoch, grant_seq, acked_sent_monotonic_ms, topology_epoch, resume_tick }` (echoing the child's latest unified 1 Hz `ArbiterHeartbeat.sent_monotonic_ms` and advancing `grant_seq`) to **both** Arbiters, and broadcasts `ControllerCommand::UpdateNeighbors` to adjacent siblings. If `FinalizeSplit` arrives at the child past `ARBITER_LEASE_DURATION_MS`, the child fails stop and the Controller recovers `child_cell_id` via standard `ADR-0005` crash recovery after the 12s reassignment deadline. Otherwise, Raft-commit `Aborted`, allocate `compensating_epoch` from monotonic `next_topology_epoch` (never assumed to be `split_epoch + 1`) restoring `P`'s original bounds, broadcast `UpdateNeighbors` to adjacent Arbiters, send `ControllerCommand::AbortSplit { split_id, compensating_epoch, reason }` to both Arbiters (parent broadcasts `TopologyUpdate` to Edge Nodes), and return the healthy `child_arbiter_id` to `Ready` keeping its same never-reused `arbiter_id` (`NET-02`; only a crashed or fenced Arbiter retires its `arbiter_id`).

### 4.2 Merge (`ControllerCommand::BeginMerge`)

Full cross-process wire states, phase-safe idempotency ledger union, and Ghost-to-Real promotion are canonical in [`../../protocols/merge.md`](../../protocols/merge.md). From the Controller's perspective (SOLE irrevocable Raft-persisted decider):

1. Generate unique `merge_id: uuid`, compute `merged_bounds = A.bounds ∪ B.bounds`, and Raft-commit a merge-initiated intent record (`merge_id`, `retiring_arbiter_id`, `absorbing_arbiter_id`, `topology_epoch`, `merged_bounds`) **before** dispatching `BeginMerge` so any newly elected Raft leader always discovers undecided in-flight merges.
2. Send `ControllerCommand::BeginMerge { merge_id, topology_epoch, absorbing_arbiter_id, absorbing_tcp_endpoint, merged_bounds }` to the retiring Arbiter over TCP.
3. Track merge state until readiness (`ArbiterControlMessage::MergeReady`) or abort timeout. On readiness, schedule `cutover_tick >= pre_freeze_start_tick + PRE_FREEZE_SETTLE_BUDGET_TICKS` (`PRE_FREEZE_SETTLE_BUDGET_TICKS = 240`, `4s` minimum lead time), stage `merged_bounds` under `absorbing_arbiter_id`, increment `topology_epoch`, send `ControllerCommand::CommitMerge` to retiring and absorbing (deferring neighbor `UpdateNeighbors` until **after** Raft commit!), and wait up to `SPLIT_CUTOVER_TIMEOUT_TICKS = 600` (`10s`) for **BOTH** `ArbiterControlMessage::MergeSourceFrozen` (emitted **only after** retiring flushes all `HardEventRecord`s through `cutover_tick - 1` with `acks=all`) AND `ArbiterControlMessage::MergePromoted` with matching `(cutover_tick, final_wal_tick, final_wal_seq)` (Controller derives `MergePromoted`'s `cutover_tick` from `final_wal_tick + 1` and verifies exact equality with the scheduled `cutover_tick`).
4. If both arrive before timeout, Controller checks absorber freshness (**`now - absorber_last_hb_arrival_ms <= CONTROLLER_GRANT_FRESHNESS_MS` (`2000` ms)**; aborting pre-commit if stale — controller-side liveness gate only, without resetting the absorber's 12s reassignment deadline, since `FinalizeMerge` does not issue a new lease grant or increment the absorber's `ownership_epoch`!), then executes strictly in this order: (a) **FIRST** Raft-commit `MergeCommitted` (irrevocable — permanently retiring `retiring_cell_id`, cancelling any pending lease/crash reassignment for `retiring_cell_id`, and persisting `merged_successor[retiring_arbiter_id] -> (absorbing_arbiter_id, merged_at_tick)` durably in Raft state so it survives leader failover!), while continuing to route `HandoffStatusQuery` to `retiring_arbiter_id` until step (c) dispatches `FinalizeMerge` on `absorbing_arbiter_id`'s ordered mTLS TCP stream (and `absorbing_arbiter_id` independently inspects staged `completed_handoffs` / staged entities while in `AwaitingCommitDecision`); (b) **THEN** revoke **only** the retiring `(retiring_cell_id, retiring_ownership_epoch)` broker producer AND synchronously persist `OwnershipEpochFence` (`stack_id`, `cell_id: retiring_cell_id`, `fenced_epoch: retiring_ownership_epoch`, `new_epoch: retiring_ownership_epoch + 1`, `new_arbiter_id: absorbing_arbiter_id`, `max_valid_tick = cutover_tick - 1`) in `meta.ownership_epoch_fences` (`INSERT ... ON CONFLICT (stack_id, cell_id, fenced_epoch) DO UPDATE SET max_valid_tick = LEAST(meta.ownership_epoch_fences.max_valid_tick, excluded.max_valid_tick), new_arbiter_id = CASE WHEN excluded.max_valid_tick < meta.ownership_epoch_fences.max_valid_tick AND excluded.new_arbiter_id <> 0 THEN excluded.new_arbiter_id WHEN meta.ownership_epoch_fences.new_arbiter_id = 0 THEN excluded.new_arbiter_id ELSE meta.ownership_epoch_fences.new_arbiter_id END`) and publish to `sma.stack.{stack_id}.controller.events`; (c) **ONLY AFTER** the fence row is durable, send `ControllerCommand::FinalizeMerge { merge_id, cell_id, topology_epoch, resume_tick, ownership_epoch }` to **both** Arbiters (absorbing validates `cell_id == local_cell_id && ownership_epoch == local_ownership_epoch`, retains its cell/epoch and continuous active clock uninterrupted, promotes exclusively from absorber-owned staged state when `staged_op_id == msg.merge_id`, and treats any unstaged re-delivery as an idempotent re-ack!), activate transitive `merged_successor[retiring_arbiter_id] -> (absorbing_arbiter_id, merged_at_tick)` probe routing (`>= 1230` ticks, permanently ABA-free because `arbiter_id`s are never reused!), and broadcast `ControllerCommand::UpdateNeighbors` to adjacent siblings (tracking `ArbiterControlMessage::FinalizeMergeAck` and `NeighborsUpdatedAck` for Raft failover re-drive); after the `MAX_EVENT_AGE_TICKS` drain, retire the retiring Arbiter via `ControllerCommand::DrainAndShutdown`. Otherwise, Raft-commit `Aborted`, allocate `compensating_epoch` from monotonic `next_topology_epoch` restoring pre-merge bounds, broadcast `UpdateNeighbors` to adjacent Arbiters, and send `ControllerCommand::AbortMerge { merge_id, compensating_epoch, reason }` to both Arbiters (tracking `ArbiterControlMessage::RebalanceAbortAck` and `NeighborsUpdatedAck`; retiring broadcasts `TopologyUpdate` to Edge Nodes).

### 4.3 Raft Leader Failover Re-Drive Rule & Post-Commit Completion

The **first terminal decision appended to the Raft log** (`SplitCommitted`/`MergeCommitted` vs. `Aborted`) for any `op_id` is **irrevocable** (later conflicting proposals are rejected), and `merged_successor` mappings persist in Raft state across leader elections. Any newly elected Mesh Controller Raft leader MUST scan its committed Raft log for incomplete operations (split-initiated/merge-initiated intents, `Aborted`, `SplitCommitted`, `MergeCommitted`, `AssignCommitted`, `CrashDeclared`) and **idempotently re-drive** every phase to completion:

1. **Undecided in-flight splits/merges (split-initiated/merge-initiated intent with no `SplitCommitted`, `MergeCommitted`, or `Aborted` entry yet):** Raft-commit `Aborted` with a fresh `compensating_epoch` from monotonic `next_topology_epoch` and execute step 2 so a `CutoverFrozen` source can NEVER remain frozen indefinitely after a leader crash.
2. **Committed `Aborted` splits/merges:** Re-send `ControllerCommand::AbortSplit` / `AbortMerge` and `ControllerCommand::UpdateNeighbors` until every live target satisfies the durable completion condition below.
3. **Committed `SplitCommitted`, `MergeCommitted`, `AssignCommitted`, and `CrashDeclared`:**
   - Re-drive broker producer revocation (for `MergeCommitted` and `CrashDeclared`).
   - Re-drive synchronous `OwnershipEpochFence` persistence in `meta.ownership_epoch_fences` and publication to `sma.stack.{stack_id}.controller.events`.
   - For `CrashDeclared`: re-drive `ControllerCommand::AbortPendingHandoffs` to neighbors, capture committed `partition_end_offsets` across every partition of `sma.stack.{stack_id}.hard_state` (`<= 64` partitions), and publish `ArbiterCrashedEvent` with `acks=all` (`arbiter-crash.md` §3).
   - Strictly **after** the fence row is durable (for `MergeCommitted` and `CrashDeclared`), re-drive completion commands (`FinalizeSplit`, `FinalizeMerge`, or `AssignJurisdiction`) and `UpdateNeighbors` until every target satisfies the **durable completion condition**: EITHER (a) its durable wire ack arrives (`FinalizeSplitAck`, `FinalizeMergeAck`, `RebalanceAbortAck`, `NeighborsUpdatedAck`, or post-`AssignJurisdiction` `ArbiterHeartbeat` reflecting `(cell_id, ownership_epoch)`), OR (b) that target has transitioned to `Dead` or completed `DrainAndShutdown` in the Controller's Raft registry (unreachable crashed/retired targets NEVER block convergence!).

Because `meta.ownership_epoch_fences` is keyed by `(stack_id, cell_id, fenced_epoch)` using an order-independent complete-row upsert (`ON CONFLICT (stack_id, cell_id, fenced_epoch) DO UPDATE SET max_valid_tick = LEAST(meta.ownership_epoch_fences.max_valid_tick, excluded.max_valid_tick), new_arbiter_id = CASE WHEN excluded.max_valid_tick < meta.ownership_epoch_fences.max_valid_tick AND excluded.new_arbiter_id <> 0 THEN excluded.new_arbiter_id WHEN meta.ownership_epoch_fences.max_valid_tick < excluded.max_valid_tick AND meta.ownership_epoch_fences.new_arbiter_id <> 0 THEN meta.ownership_epoch_fences.new_arbiter_id ELSE GREATEST(meta.ownership_epoch_fences.new_arbiter_id, excluded.new_arbiter_id) END`), `ArbiterCrashedEvent` deduplicates by deterministic `event_id`, `grant_seq` rejects duplicate grants, Arbiters gate `FinalizeSplit` / `FinalizeMerge` promotion strictly on matching active local staged state (`staged_op_id == op_id`, or `freeze_op_id == op_id` on source/retiring; never relying on `local_topology_epoch` or cache retention!) and maintain a **strictly bounded** FIFO observability ring (`len <= APPLIED_REBALANCE_CACHE_MAX = 1024`, evicting oldest FIFO before/on insert so capacity NEVER exceeds `1024`, `MEM-01`) — if `FinalizeSplit` / `FinalizeMerge` arrives for an `op_id` that is NOT currently staged/frozen (whether still in the `1024`-entry ring or already evicted), it is guaranteed to be a duplicate re-delivery (because Controller only sends `Finalize` after receiving `Promoted` from this never-reused `arbiter_id`, single-active-rebalance holds `staged_op_id` until `Finalize` or `Abort`, and single-decider Raft never sends both), so the Arbiter updates `local_topology_epoch = max(local_topology_epoch, msg.topology_epoch)` and re-emits `FinalizeSplitAck` / `FinalizeMergeAck` WITHOUT re-promoting or re-mutating; similarly `AbortSplit` / `AbortMerge` clears state only when `staged_op_id == op_id` / `freeze_op_id == op_id`, updates `local_topology_epoch = max(local_topology_epoch, msg.compensating_epoch)`, and re-emits `RebalanceAbortAck` — and `UpdateNeighbors` ignores strictly older epochs (`msg.topology_epoch < local_topology_epoch`), applies idempotently when `msg.topology_epoch >= local_topology_epoch`, and always replies `NeighborsUpdatedAck`, leader failover re-drive converges cleanly without duplicate fencing, stuck frozen sources, dropped cells, or entity resurrection (even after arbitrary cache eviction!).

---

## 5. Single-Active-Rebalance Guard & Concurrency Safety

- Each Arbiter participates in **at most one** active split or merge operation at any instant.
- **Pre-commit vs. post-commit crash handling (`ADR-0005`):**
  - **Pre-commit crash** (before `SplitCommitted` / `MergeCommitted` is persisted in Raft): the Controller immediately Raft-commits `Aborted`, sends explicit `ControllerCommand::AbortSplit` / `AbortMerge` to purge uncommitted staged split/merge state on the surviving participant, and executes the v1 crash recovery path ([`../../protocols/arbiter-crash.md`](../../protocols/arbiter-crash.md)) for the dead Arbiter so uncommitted shadows never promote (`NET-02`). Because `AbortPendingHandoffs` carries no commit status, an Arbiter MUST NEVER purge staged split/merge state on `AbortPendingHandoffs` alone — only on explicit `AbortSplit` / `AbortMerge`.
  - **Post-commit crash** (after `SplitCommitted` / `MergeCommitted` is irrevocably persisted in Raft): the committed topology decision is **NEVER aborted or purged**. Once `MergeCommitted` commits in Raft, **`retiring_cell_id` is permanently retired**: the Controller MUST immediately cancel any pending lease/crash reassignment for `retiring_cell_id` and MUST NEVER allocate a replacement Arbiter or mark `retiring_cell_id` `Unassigned` (`ADR-0005` §2.1). If the **retiring** Arbiter crashes (or its 12s lease expires and wipes all in-memory state) after `MergeCommitted`, the **absorbing** Arbiter MUST keep its committed staged merge state while the Controller finishes fence persistence (`max_valid_tick = cutover_tick - 1`, `new_arbiter_id = absorbing_arbiter_id` via the order-independent complete-row upsert in §4.2 so whether crash recovery or `MergeCommitted` writes first, BOTH `max_valid_tick` and `new_arbiter_id` converge to `(cutover_tick - 1, absorbing_arbiter_id)`!) and delivers `FinalizeMerge` to the absorber (which promotes exclusively from its own staged state, marking the dead retiring target satisfied without awaiting its ack). If the **absorbing** Arbiter crashes after `MergeCommitted` (or the **child** crashes after `SplitCommitted`), the Controller MUST still revoke the retiring producer and persist the `MergeCommitted` fence (`cutover_tick - 1`, `new_arbiter_id = absorbing_arbiter_id`, before dropping the op), complete post-commit state for surviving targets, and run standard `ADR-0005` crash recovery on the newly committed cell (`merged_bounds` / `child_cell_id`).
- **Observability:** Emit counters for `split_started_total`, `split_committed_total`, `split_aborted_total`, `split_refused_min_cell_total`, `merge_started_total`, `merge_committed_total`, and `merge_aborted_total`.
