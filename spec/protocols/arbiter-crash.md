# v1 Arbiter Crash Recovery Protocol

- **Status:** Normative (Phase 2)
- **Authority:** [`ADR-0002`](../decisions/0002-event-bus-redpanda.md), [`ADR-0005`](../decisions/0005-v1-arbiter-crash-model.md)
- **Invariants:** `NO-IO-01`, `NET-01`, `NET-02`, `BOUND-01`
- **Referenced Schemas:** [`ArbiterHeartbeat`](../schemas/engine/envelopes.yaml), [`ArbiterCrashedEvent`](../schemas/engine/envelopes.yaml), [`ControllerCommand`](../schemas/engine/envelopes.yaml), [`SessionMapping`](../schemas/engine/envelopes.yaml)

---

## 1. v1 Crash Model Scope (`ADR-0005`)

In **v1**, a Spatial Arbiter crash is a **bounded-loss (total soft-state loss)** event (`ADR-0005`). All in-memory `EntityRecord`, `ProjectileActor`, `ZoneActor`, and uncommitted handoff state hosted by the crashed Arbiter is discarded. Economic and persistent integrity is preserved via durable `HardEventRecord` streams committed prior to the crash.

**Out-of-v1-Scope Ruling (`T2-06` Closed):** Hot-standby surrogate WAL replay, `QUARANTINED` takeover, and zero-rollback continuity are permanently excluded from v1 by [`ADR-0005`](../decisions/0005-v1-arbiter-crash-model.md) (no open gap; future surrogate recovery requires a superseding ADR).

---

## 2. Detection & Controller R-Tree Re-Provisioning

1. **Fail-Stop Heartbeat-Lease Fencing & Dead Declaration (`ADR-0007`):** Before invoking pure `tick()`, each Arbiter's host runner reads a suspend-aware monotonic clock (`host_monotonic_ms: u64` — `CLOCK_BOOTTIME` / `MACH_CONTINUOUS_TIME`; never `CLOCK_MONOTONIC`, recorded in the tick replay log per `DET-03`/`NO-IO-01`). On fresh boot, `RegisterArbiter` passes `arbiter_id = 0` and `sent_monotonic_ms: u64`; Controller mints a globally unique never-reused `arbiter_id` (`1 <= id < 2^31`) from PostgreSQL `meta.id_leases` and replies with `ControllerCommand::RegisterArbiterAck { arbiter_id, stack_id, acked_sent_monotonic_ms }`. `Ready`, `Shadow`, and `Active` Arbiters all emit unified 1 Hz `ArbiterHeartbeat` frames carrying `{ cell_id, sent_monotonic_ms, ownership_epoch, ... }`, and `ControllerCommand::HeartbeatAck { acked_sent_monotonic_ms, ownership_epoch, controller_tick }` renews strictly from send time (`lease_expires_monotonic_ms = acked_sent_monotonic_ms + ARBITER_LEASE_DURATION_MS`, `ARBITER_LEASE_DURATION_MS = 10000`, 10s). Before Raft-committing `AssignJurisdiction` or `FinalizeSplit`, Controller verifies `now - last_hb_arrival_ms <= CONTROLLER_GRANT_FRESHNESS_MS` (`2000` ms) and resets the 12s deadline on commit (aborting pre-commit if stale), echoing `acked_sent_monotonic_ms: u64` and `grant_seq: u64`. Once `host_monotonic_ms - last_acked_sent_monotonic_ms >= ARBITER_LEASE_DURATION_MS` (before Step 1 OR at the Step 9 pre-flush lease check), the Arbiter executes **fail-stop irreversible output fencing**: drop any pending outbound flush, halt all ticks, close RUDP and Edge sockets, revoke its Event Bus producer handle, wipe all in-memory simulation state, and re-register as a fresh `Ready` process under a **brand-new monotonic `arbiter_id`**. **No readmission exists in v1** (`RequestReadmission` and `ReadmitArbiter` are deleted). **Availability trade-off:** a Controller outage > `10` seconds intentionally fences Arbiters shard-wide and triggers client reconnect. The Mesh Controller MUST NOT declare `crashed_arbiter_id` dead or reassign its cell until `>= CONTROLLER_REASSIGN_LEASE_MS` (`12000` ms / `12s`, 2000 ms safety margin) have elapsed since the last heartbeat, and a new Raft leader MUST wait `CONTROLLER_NEW_LEADER_GRACE_MS = 12000` before expiring leases it never observed.
2. **Handoff Abort, ABA-Free `merged_successor` Resolution & Atomic Negative Adjudication (`NET-02`):** The Mesh Controller immediately broadcasts `ControllerCommand::AbortPendingHandoffs { crashed_arbiter_id }` to all neighboring Arbiters (and answers `HandoffStatusQuery` with `HandoffPeerStatus::ReceiverDead` for crashed peers, following transitive `merged_successor` chains when a peer merged into a live absorber — permanently ABA-free because `arbiter_id`s are never reused!). For a resolved live peer past `COMMIT_ACK_RETRY_TICKS`, Controller probes it over TCP with `ControllerCommand::CheckHandoffCommitted { handoff_id, handoff_seq, entity_id, commit_tick }` handled in Step 2 (BEFORE Step 4), using the exact unified rule as direct `Commit`: checking (1) `completed_handoffs` (even while `PreFreeze`/`CutoverFrozen`), (2) actively simulated live authoritative ownership (excluding held-aside `CommittedPendingAck` copies) with `live_seq >= handoff_seq` -> `Committed`, (3) active `ShadowPendingCommit` -> atomic shadow purge + abort tombstone (`commit_tick`, `accepted: false`) -> `NotCommitted`, (4) if absent, `receiver_tick + COMPLETED_HANDOFF_CACHE_SKEW_GUARD_TICKS >= commit_tick + COMPLETED_HANDOFF_CACHE_TTL_TICKS` (`>= commit_tick + 1170`) -> fail-closed `Unknown`, else `NotCommitted` even if cache full (insert tombstone if slot available). Senders receiving `HandoffPeerStatus::Unknown` or `CommitAck { status: Unknown }` MUST fail closed (discard local entity, never roll back). Neighbors MUST purge all uncommitted `ShadowPendingCommit` entries and staged split/merge state sourced from `crashed_arbiter_id` without ever promoting them. Any sender awaiting `CommitAck` for `crashed_arbiter_id` transitions terminally to **`DiscardedOnReceiverCrash`** and notifies Meta/Edge to reconnect cleanly.
3. **Ghost Garbage Collection:** Neighboring Arbiters remove all `GhostState2D` projections whose `source_arbiter_id == crashed_arbiter_id`.
4. **R-Tree Re-Provisioning (`../engine/mesh-controller/warm-pool.md`, `../engine/mesh-controller/rtree-topology.md`):**
   - The Controller allocates a replacement Arbiter from the warm pool, verifies `now - last_hb_arrival_ms <= CONTROLLER_GRANT_FRESHNESS_MS (2000 ms)` before Raft commit, resets its 12s deadline, and issues `ControllerCommand::AssignJurisdiction { cell_id, topology_epoch, ownership_epoch, grant_seq, acked_sent_monotonic_ms, start_tick, bounds: lost_bounds, neighbors }` (incrementing `ownership_epoch` and `grant_seq`, echoing the `Ready` Arbiter's latest unified 1 Hz `ArbiterHeartbeat.sent_monotonic_ms` or `RegisterArbiter.sent_monotonic_ms`, and bootstrapping its local clock to `start_tick`).
   - **If the warm pool is empty (`ready_count == 0`):** Controller marks the cell **`Unassigned`** (`OwnershipEpochFence.new_arbiter_id = 0` sentinel; valid leased `arbiter_id`s are `>= 1`) until a `Ready` Arbiter registers — **never** expanding surviving neighbors' `Rect` bounds via `AssignJurisdiction`.
   - All live Arbiters receive `ControllerCommand::UpdateNeighbors` reflecting the repaired R-Tree and bumped `topology_epoch`.
   - On Raft leader failover, the new leader re-drives in-progress `CrashDeclared` post-commit steps idempotently per [`../engine/mesh-controller/split-merge.md`](../engine/mesh-controller/split-merge.md) §4.3.

---

## 3. Exact Crash Drain Sequence, Event Bus Publication & Meta Reconciliation

1. **Mandatory Crash Drain Sequence (`ADR-0007` §2.3):**
   1. Revoke the crashed Arbiter's Event Bus producer handle/credentials.
   2. Synchronously persist `OwnershipEpochFence` (`stack_id`, `cell_id`, `fenced_epoch`, `new_epoch = fenced_epoch + 1`, `new_arbiter_id` — or `0` `Unassigned` sentinel when warm pool is empty, `max_valid_tick = last_known_tick + 660`) in `meta.ownership_epoch_fences` and publish it to `sma.stack.{stack_id}.controller.events`.
   3. Capture the committed broker end offset of **every** partition in `sma.stack.{stack_id}.hard_state` (`<= 64` partitions; including empty partitions = `0`) into `partition_end_offsets: vec<PartitionEndOffset>` (`max_len: 64`).
   4. Publish `ArbiterCrashedEvent` (`{ event_id, stack_id, crashed_arbiter_id, cell_id, fenced_epoch, lost_bounds, last_known_tick, detected_unix_us, affected_entities, partition_end_offsets }`) to topic `sma.stack.{stack_id}.controller.events` with `acks=all`.
2. **Meta Platform Reconciliation (`../engine/meta-platform/crash-recovery.md`):**
   - Meta consumes `ArbiterCrashedEvent` idempotently by `event_id` (committing Redpanda offset after Postgres commit) and persists `partition_end_offsets`.
   - Meta invalidates all `SessionMapping` entries bound to `crashed_arbiter_id` / `affected_entities`.
   - Meta waits until consumer committed offsets satisfy `>= end_offset` across **every** partition (including empty = `0`) **and** zero unresolved rows exist in **`meta.dlq_pending`** for `(stack_id, cell_id, fenced_epoch)` OR undecodable poison sentinel `(stack_id, cell_id = 0, ownership_epoch = 0)` (`WHERE resolved = false` — keyed on `HardEventRecord` coordinates, never `crashed_arbiter_id`!) before running conditional `WHERE status = 'PENDING'` refunds; spatial loot deferral matches `loot.drops.(location_x, location_y)` scoped strictly by **`stack_id = $stack_id`** inside `ArbiterCrashedEvent.lost_bounds`.

---

## 4. Edge Session Teardown & Clean Respawn

1. **Edge Detection & Teardown:** Connected Edge Proxy Actors detect loss of `crashed_arbiter_id` (via Controller/Meta notification or Arbiter RUDP timeout), clear pending discrete proposals, and terminate affected client sessions cleanly (`EdgeEnvelope::LogoutComplete` or disconnect notice).
2. **Clean Respawn:** Clients reconnect via the standard Spawn Handshake (`spawn-and-logout.md` §1). Meta queries the repaired R-Tree, invokes `build_initial_entity` at the character's persistent safe location, and spawns a fresh `EntityRecord` onto the newly provisioned Arbiter.
