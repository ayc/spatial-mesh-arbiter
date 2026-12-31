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

1. **Crash Detection & Heartbeat-Lease Fencing:** Every Arbiter tracks `lease_expires_tick = last_controller_heartbeat_ack_tick + ARBITER_SELF_FENCE_TICKS` (`ARBITER_SELF_FENCE_TICKS = 180`, 3s) and MUST transition immediately to `SelfFenced` (halting simulation, deltas, hard events, and handoffs) when `current_tick >= lease_expires_tick`. The Mesh Controller MUST NOT declare the Arbiter dead or reassign its cell until `>= CONTROLLER_REASSIGN_LEASE_TICKS` (`240` ticks, 4s — 60-tick safety margin over `ARBITER_SELF_FENCE_TICKS`) have elapsed since the last acknowledged heartbeat lease.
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
