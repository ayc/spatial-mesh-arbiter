# Meta Crash Recovery & Failover

- **Status:** Normative (Phase 2)
- **Authority:** [`ADR-0002`](../../decisions/0002-event-bus-redpanda.md), [`ADR-0005`](../../decisions/0005-v1-arbiter-crash-model.md)
- **Invariants:** `NO-IO-01`, `NET-01`, `NET-02`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`ArbiterCrashedEvent`](../../schemas/engine/envelopes.yaml), [`SessionMapping`](../../schemas/engine/envelopes.yaml)
- **Protocol Definitions:** [`arbiter-crash.md`](../../protocols/arbiter-crash.md), [`edge-crash.md`](../../protocols/edge-crash.md)

---

## 1. v1 Arbiter Crash Model (`ADR-0005`)

In **v1**, Spatial Arbiter crashes are modeled strictly as **bounded-loss (total soft-state loss)** events (`ADR-0005`). Rolling off-host checkpoints and hot-standby surrogate takeovers are permanently out of v1 scope per [`ADR-0005`](../../decisions/0005-v1-arbiter-crash-model.md).

### 1.1 Meta Platform Responsibilities on `ArbiterCrashedEvent`

When the Mesh Controller detects missed `ArbiterHeartbeat` frames, revokes the crashed Arbiter's broker producer, persists `OwnershipEpochFence` (`new_epoch = fenced_epoch + 1`; `new_arbiter_id = 0` `Unassigned` sentinel when warm pool is empty), captures `partition_end_offsets` across every partition of `sma.stack.{stack_id}.hard_state` (`<= 64` partitions), and publishes `ArbiterCrashedEvent` to `sma.stack.{stack_id}.controller.events` (`ADR-0002`, `ADR-0007`):

1. **Idempotent Consumption & Fence-First Lookup:** Meta Platform's crash-recovery consumer deduplicates by `ArbiterCrashedEvent.event_id`, persists `partition_end_offsets`, and commits its Redpanda offset only after durable state updates succeed (`event-bus-and-dlq.md`). All consumers perform **fence-first lookup** in `meta.ownership_epoch_fences` keyed by `(stack_id, cell_id, fenced_epoch)` (with **no** cross-cell `current_epoch` comparison).
2. **Stale `SessionMapping` Teardown:** Meta queries/invalidates all active `SessionMapping` entries referencing `crashed_arbiter_id` (and `affected_entities`), preventing stale reconnect attempts from routing to the dead node.
3. **Broker End-Offset Crash Drain Barrier & Durable Reconciliation (`BOUND-01`, `ADR-0007` §2.3):**
   - **Durable post-crash reconciliation barrier:** Meta's crash reconciliation worker waits until consumer committed offsets satisfy `committed_offset >= end_offset` for **EVERY** partition in `ArbiterCrashedEvent.partition_end_offsets` (including empty partitions = `0`) **AND** zero unresolved rows exist in **`meta.dlq_pending`** for the stack (`WHERE stack_id = $stack_id AND resolved = false` — stack-wide barrier covering both prior cells/epochs after split/merge/handoff duplicate re-dispatch AND undecodable `(stack_id, 0, 0)` poison sentinels!). Because `EntityHandoffMessage::Commit`, `SplitSourceFrozen`, and `MergeSourceFrozen` all enforce an `acks=all` publisher durability barrier before transferring an entity, any prior-producer hard-state event (such as a transaction confirmation or cross-instance spawn confirmation) is guaranteed to be committed at `<= end_offset` on the broker before the destination ever acquires authority! Only after both barriers clear does Meta (i) conditionally transition matching `transactions.pending` rows `WHERE arbiter_id = $crashed_arbiter_id AND status = 'PENDING'` to `'REFUNDED'` (and whenever Meta re-dispatches a refused `GameMetaCommand` linked to a pending transaction to a new `arbiter_id` after split/merge/staged refusal, it atomically commits `UPDATE transactions.pending SET arbiter_id = $new_arbiter_id WHERE tx_id = $tx_id AND status = 'PENDING'` verifying `rows_affected == 1` BEFORE transmitting, cancelling dispatch if `0`), and (ii) invoke game-plugin post-crash reconciliation callbacks (such as cross-instance transfer rollbacks, which MUST additionally confirm Redis `SessionMapping` does not point to any other live Arbiter and quarantine if ambiguous).
   - **Executable timeout/login reconciliation (`expires_at_tick` expiry, Blue/Green-safe):** Each stack's Mesh Controller samples at 1 Hz **`safe_tick = min(controller_tick, min_live_arbiter_tick)`** — where `min_live_arbiter_tick = min(a.last_hb_current_tick)` across all non-revoked `Active` and `Draining` Arbiters on that stack (from unified 1 Hz `ArbiterHeartbeat.current_tick`, initialized to `0` on `RegisterArbiter` so un-heartbeated nodes never advance `safe_tick`; vacuously `controller_tick` when 0 non-revoked Arbiters remain; a newly elected Raft leader starts a fresh history and waits one full lease window before clearing). A `PENDING` transaction is eligible for timeout/login refund ONLY via this 4-step broker-offset cut (requiring zero synthetic records, working on idle/empty partitions, and immune to arbitrary Metronome Arbiter clock lag or speedup slew): (a) verify on **every** `'ACTIVE'` and `'DRAINING'` stack that the `safe_tick` observed at least **`CONTROLLER_REASSIGN_LEASE_MS + 1000 ms` (`13000` ms)** ago in Controller monotonic wall time already satisfied **`safe_tick >= tx.expires_at_tick`** (proving every live Arbiter on that stack already passed `tx.expires_at_tick` and rejected future expired pending-transaction commands at least `13000` ms ago — strictly exceeding both the `10000` ms `ARBITER_LEASE_DURATION_MS` publisher fail-stop bound and the `12000` ms `CONTROLLER_REASSIGN_LEASE_MS` producer-revocation bound — and every newly assigned/split Arbiter starts at `>= controller_tick >= tx.expires_at_tick`); (b) capture the current Redpanda committed high-watermark `end_offset` of **every** partition (`0..P-1`, including idle/empty partitions) of `sma.stack.{stack_id}.hard_state` across **every** `'ACTIVE'` and `'DRAINING'` stack; (c) wait until Meta's consumer committed offsets satisfy `committed_offset >= captured_end_offset` on **every** captured partition across all `'ACTIVE'` and `'DRAINING'` stacks **AND** `NOT EXISTS (SELECT 1 FROM meta.dlq_pending WHERE resolved = false)` across shared PostgreSQL (a `'DRAINING'` stack transitions to `'RETIRED'` — and may be omitted from future sweeps — ONLY after all its Arbiters stop with producers revoked, its final `end_offset` across every partition is fully consumed, and zero unresolved `meta.dlq_pending` rows remain for that `stack_id`, `../../ops/deployment-and-orchestration.md` §5.2); (d) execute conditional `UPDATE transactions.pending SET status = 'REFUNDED' WHERE tx_id = $tx_id AND status = 'PENDING'`.
   - **Spatial world-object deferral:** Game-plugin spatial crash-deferral callbacks match persisted world objects scoped strictly by **`stack_id = $stack_id`** directly inside `ArbiterCrashedEvent.lost_bounds` (no `TopologyCommittedEvent` required).
4. **Clean Reconnect & Respawn:** Affected players disconnect cleanly and re-enter via the standard Spawn Handshake (`spawn-handshake.md`) at a persistent safe location once the Mesh Controller re-provisions the lost `Rect` (or marks the cell `Unassigned` with `OwnershipEpochFence.new_arbiter_id = 0` while waiting for a `Ready` Arbiter if the warm pool is empty).

Full cross-process steps (Controller `AbortPendingHandoffs`, Ghost cleanup, and warm-pool replacement) are normative in [`../../protocols/arbiter-crash.md`](../../protocols/arbiter-crash.md).

---

## 2. Edge Node Crash Failover

Unlike Arbiter crashes, an Edge Node crash preserves all authoritative entity state on the owning Spatial Arbiter:

1. **Detection (`session-manager.md`):** Redis heartbeat expiry (`6s` TTL / `3` missed `2s` beats) marks the Edge Node dead and bulk-transitions its `SessionMapping` records to `Orphaned`.
2. **Arbiter Pause / Fuse:** Meta notifies affected Arbiters via `ControllerCommand::EdgeNodeDead` so they halt wasted downstream `DownstreamPayload` traffic to the dead Edge Node and arm the `60s` wilderness logout fuse (or passive fallback for AI-Node-driven `T0CombatCritical` commander entities).
3. **Fast-Path `ResumeSession`:** When the client reconnects with `AuthRequest { resume_session_id: Some(session_id) }` to a healthy Edge Node within the `300s` orphan grace window, Meta validates the `Orphaned` mapping, updates `SessionMapping.edge_node_id`, and instructs the owning Arbiter to switch downstream RUDP routing and emit a fresh bootstrap `WorldSnapshot`.

Full client/Edge/Arbiter failover sequencing is normative in [`../../protocols/edge-crash.md`](../../protocols/edge-crash.md).

---

## 3. Out-of-Scope Surrogate Recovery (`T2-06` Permanently Closed Under `ADR-0005`)

Warm surrogate WAL replication, `QUARANTINED` cell takeover, and zero-rollback entity continuity across Arbiter crashes are permanently excluded from v1 by [`ADR-0005`](../../decisions/0005-v1-arbiter-crash-model.md) §2.2 and MUST NOT be implemented in v1. Introducing surrogate recovery in a future major version requires an accepted superseding ADR (`ADR-0008+`).
