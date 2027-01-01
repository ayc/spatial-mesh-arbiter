# ADR-0005: v1 Arbiter Crash Model (Total-Loss Recovery)

- **Status:** Accepted
- **Date:** 2026-12-31
- **Invariants:** `NET-01`, `NET-02`, `NO-IO-01`
- **Supersedes & Closes:** Legacy draft `docs/6-spec-drafts/tier-2-contracts/06-surrogate-recovery-and-event-spine.md` (`T2-06` permanently resolved as out-of-v1-scope)

---

## 1. Context

When a Spatial Arbiter process crashes, its in-memory soft state (entity positions, active projectiles, ephemeral buffs, and uncommitted boundary shadows) is lost. Designing hot-standby surrogate takeover with rolling off-host checkpoints, delta journals, and edge roll-call merges (`T2-06`) introduces significant protocol surface area (quarantine epochs, coverage thresholds, delta-gap repair, and split-brain fencing).

For v1 conformance, correctness and bounded failure recovery take precedence over zero-downtime soft-state continuity.

## 2. Decision

In **v1**, an Arbiter crash MUST be treated as a **total-loss event** for that Arbiter's in-memory soft state. No rolling checkpoint, surrogate takeover, or edge continuity roll-call protocol is part of v1.

### 2.1 Mandatory v1 Recovery Sequence

1. **Crash Detection & Suspend-Aware Heartbeat-Lease Fencing:** Before invoking pure `tick()`, each Arbiter's host runner reads a **suspend-aware monotonic OS clock** (`host_monotonic_ms: u64` — `CLOCK_BOOTTIME` on Linux / `MACH_CONTINUOUS_TIME` on macOS; `CLOCK_MONOTONIC` is **forbidden** because it freezes during VM suspend — recorded in the tick replay log per `DET-03`/`NO-IO-01`). `ArbiterControlMessage::RegisterArbiter` and `ArbiterControlMessage::RequestReadmission` carry `sent_monotonic_ms: u64`, and `ControllerCommand::AssignJurisdiction` / `ControllerCommand::ReadmitArbiter` echo `acked_sent_monotonic_ms: u64` and `grant_seq: u64`. Upon receipt of `AssignJurisdiction` or `ReadmitArbiter`, the Arbiter MUST verify `acked_sent_monotonic_ms` matches its pending request, `host_monotonic_ms - acked_sent_monotonic_ms < ARBITER_LEASE_DURATION_MS`, `ownership_epoch > local_ownership_epoch`, and `grant_seq > last_grant_seq` — bootstrapping `last_acked_sent_monotonic_ms = acked_sent_monotonic_ms` (send time, **never** receipt time). Delayed grants arriving past `ARBITER_LEASE_DURATION_MS` are **rejected** and the Arbiter stays `LeaseFenced`. Heartbeats send `ArbiterHeartbeat { cell_id, sent_monotonic_ms, ownership_epoch, ... }` and Controller replies `ControllerCommand::HeartbeatAck { acked_sent_monotonic_ms, ownership_epoch, controller_tick }`. The Arbiter renews strictly from send time (`lease_expires_monotonic_ms = acked_sent_monotonic_ms + ARBITER_LEASE_DURATION_MS`, `ARBITER_LEASE_DURATION_MS = 10000`, 10s — surviving 2–5s Raft elections without false fencing). Once `host_monotonic_ms - last_acked_sent_monotonic_ms >= ARBITER_LEASE_DURATION_MS` (before Step 1 of `tick()` OR during the **Step 9 pre-flush lease check** immediately before flushing outbound RUDP frames and Event Bus records), the Arbiter latches **sticky `LeaseFenced`** (dropping the pending outbound flush and halting simulation Steps 3–9 and downstream output). A delayed `HeartbeatAck` **MUST NOT** clear `LeaseFenced`; while `LeaseFenced`, the Arbiter still drains Step 2 (Controller TCP channel) to receive `ReadmitArbiter` or `DrainAndShutdown`. On reconnect, it sends `ArbiterControlMessage::RequestReadmission` and un-fences **only** on a fresh, valid `ControllerCommand::ReadmitArbiter` with `ownership_epoch > local_ownership_epoch` and `grant_seq > last_grant_seq`, or exits on `DrainAndShutdown`. The Mesh Controller MUST NOT declare the Arbiter dead or reassign its cell until `>= CONTROLLER_REASSIGN_LEASE_MS` (`12000` ms, 12s — 2000 ms safety margin over `ARBITER_LEASE_DURATION_MS`) have elapsed since the last heartbeat, and a newly elected Raft leader MUST honor `CONTROLLER_NEW_LEADER_GRACE_MS = 12000` before expiring leases it never observed. Every `HardEventRecord` carries `(stack_id, cell_id, ownership_epoch, tick)`; on every revoked ownership transition (Merge retiring cell, crash reassignment, readmission), the Controller revokes the previous owner's broker producer epoch/credentials and emits `OwnershipEpochFence { event_id, stack_id, cell_id, fenced_epoch, new_epoch, new_arbiter_id, max_valid_tick }` to `controller.mesh.events` (`max_valid_tick = cutover_tick - 1` for Merge; `last_observed_heartbeat_tick + 660` ticks for crash reassignment, covering lagging catch-up up to 638 ticks during a 10s lease). On Split, the parent retains `(parent_cell_id, parent_ownership_epoch)` uninterrupted (never fenced) and the child starts fresh on `(child_cell_id, child_ownership_epoch = 1)`; on Merge, only the retiring cell/epoch is fenced while the absorbing cell retains its own. Consumers preserve valid lagged pre-cutoff backlog (`tick <= max_valid_tick`) while rejecting zombie post-cutoff writes (`tick > max_valid_tick`).
2. **Handoff Abort (`NET-02`):** The Controller MUST issue `ControllerCommand::AbortPendingHandoffs` naming the crashed Arbiter (`crashed_arbiter_id`) to all neighboring Arbiters. Neighbors MUST purge all uncommitted prepared shadows sourced from the crashed Arbiter without promoting them to authoritative ownership. Senders in `CommittedPendingAck` targeting `crashed_arbiter_id` MUST transition terminally to `DiscardedOnReceiverCrash` (never resurrecting entities/projectiles the dead receiver may have durably emitted events for).
3. **Topology Repair & Ghost Cleanup:** The Controller MUST issue `ControllerCommand::AssignJurisdiction` (to allocate a replacement Arbiter from the warm pool or expand surviving neighbor bounds) and `ControllerCommand::UpdateNeighbors` (to adjacent cells) to cover the dead cell's region. Neighbors MUST garbage-collect Ghost entities owned by the dead Arbiter.
4. **Event Bus Notification:** The Controller MUST publish `ArbiterCrashedEvent` to `controller.mesh.events` (`ADR-0002`).
5. **Client Reconnect & Transaction Refund:** Disconnected clients re-enter the world through the standard Meta Spawn Handshake. Meta's reconciliation service MUST resolve in-flight `PendingTransaction` records associated with the crashed Arbiter (refunding durable items/resources into the Recovery Inbox) so economic integrity is preserved.

### 2.2 Permanent Post-v1 Scope Settlement of `T2-06`

Draft `T2-06` (surrogate recovery, `QUARANTINED` cell takeover, `EmergencyKiDi`, rolling checkpoint manifests, and replay event spine) is **permanently resolved as out of v1 scope** (no open gap):

- `T2-06` messages and state machines MUST NOT be included in v1 conformance scenarios or v1 engine schemas.
- `T2-06` MUST NOT block v1 completion of any conformance profile (`core-math`, `wire`, `arbiter`, `edge`, `controller`, `mesh`, `infra`).
- Introducing surrogate recovery in a future major revision requires a new accepted ADR (`ADR-0007+`) that supersedes this document.

## 3. Consequences

- Soft state inside the crashed cell is discarded; players experience a reconnect/respawn rather than seamless mid-tick continuity.
- Durable/economic integrity remains strict via Meta's `PendingTransaction` ledger and `ArbiterCrashedEvent` reconciliation.
- No duplicate simulation or split-brain shadow promotion can occur because uncommitted handoffs always fail closed (`NET-02`).
- The 60Hz Arbiter loop avoids checkpoint serialization overhead and sidecar durability dependencies in v1 (`NO-IO-01`).
