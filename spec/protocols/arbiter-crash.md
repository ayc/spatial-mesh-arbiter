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

1. **Host-Monotonic Heartbeat-Lease Self-Fencing & Dead Declaration:** Before invoking pure `tick()`, each Arbiter's host runner reads `host_monotonic_ms: u64` (recorded in the tick replay log per `DET-03`/`NO-IO-01`). Every `ArbiterHeartbeat` carries `{ sent_monotonic_ms, ownership_epoch, ... }`, and `ControllerCommand::HeartbeatAck { acked_sent_monotonic_ms, ownership_epoch, controller_tick }` renews strictly from send time: `lease_expires_monotonic_ms = acked_sent_monotonic_ms + ARBITER_LEASE_DURATION_MS` (`ARBITER_LEASE_DURATION_MS = 10000`, 10s). If `host_monotonic_ms >= lease_expires_monotonic_ms`, the Arbiter enters `SelfFenced` (halting simulation, deltas, hard events, and handoffs, and rejecting ingress) before Step 1 of `tick()`. On reconnect, a `SelfFenced` Arbiter sends `ArbiterControlMessage::RequestReadmission { arbiter_id, ownership_epoch, last_tick }`; Controller replies `ControllerCommand::ReadmitArbiter` (incremented `ownership_epoch`) if the cell was NOT reassigned, or `ControllerCommand::DrainAndShutdown` if it was. The Mesh Controller MUST NOT declare `crashed_arbiter_id` dead or reassign its cell until `>= CONTROLLER_REASSIGN_LEASE_MS` (`12000` ms / `12s`, 2000 ms safety margin) have elapsed since the last heartbeat, and a new Raft leader MUST wait `CONTROLLER_NEW_LEADER_GRACE_MS = 12000` before expiring leases it never observed. Downstream Meta/Redpanda consumers reject any `HardEventRecord` with `ownership_epoch < current_cell_ownership_epoch`.
2. **Handoff Abort & Terminal Receiver-Crash Fence (`NET-02`):** The Mesh Controller immediately broadcasts `ControllerCommand::AbortPendingHandoffs { crashed_arbiter_id }` to all neighboring Arbiters (and answers `HandoffStatusQuery` with `HandoffPeerStatus::ReceiverDead`). For a live peer past `COMMIT_ACK_RETRY_TICKS`, Controller probes the receiver over TCP with `ControllerCommand::CheckHandoffCommitted { handoff_id, handoff_seq }` -> `ArbiterControlMessage::HandoffCommittedReply { handoff_id, committed }` and returns `HandoffPeerStatus::Committed` or `HandoffPeerStatus::NotCommitted`. Neighbors MUST purge all uncommitted `ShadowPendingCommit` entries (`ProjectileHandoffMessage`, `EntityHandoffMessage`) and staged split/merge state sourced from `crashed_arbiter_id` without ever promoting them. Any sender awaiting `CommitAck` for `crashed_arbiter_id` MUST transition terminally to **`DiscardedOnReceiverCrash`** (never resurrecting the entity/projectile since the dead receiver may have emitted durable events) and, for player entities, notify Meta/Edge to reconnect cleanly from the last durable checkpoint.
3. **Ghost Garbage Collection:** Neighboring Arbiters remove all `GhostState2D` projections whose `source_arbiter_id == crashed_arbiter_id`.
4. **R-Tree Re-Provisioning (`../engine/mesh-controller/warm-pool.md`, `../engine/mesh-controller/rtree-topology.md`):**
   - The Controller allocates a replacement Arbiter from the warm pool and issues `ControllerCommand::AssignJurisdiction { topology_epoch, ownership_epoch, start_tick, bounds: lost_bounds, neighbors }` (incrementing `ownership_epoch` and bootstrapping its local clock to `start_tick`, or issuing `AssignJurisdiction` / `UpdateNeighbors` expanding surviving adjacent cells to cover `lost_bounds`).
   - All live Arbiters receive `ControllerCommand::UpdateNeighbors` reflecting the repaired R-Tree and bumped `topology_epoch`.

---

## 3. Event Bus Publication & Meta Reconciliation

1. **`ArbiterCrashedEvent` Publication (`ADR-0002`):** The Mesh Controller publishes `ArbiterCrashedEvent` (`{ event_id, crashed_arbiter_id, lost_bounds, last_known_tick, detected_unix_us, affected_entities }`) to topic `controller.mesh.events` with `acks=all`.
2. **Meta Platform Reconciliation (`../engine/meta-platform/crash-recovery.md`):**
   - Meta consumes `ArbiterCrashedEvent` idempotently by `event_id` (committing Redpanda offset after Postgres commit).
   - Meta invalidates all `SessionMapping` entries bound to `crashed_arbiter_id` / `affected_entities`.
   - Meta runs template-level durable reconciliation (refunding expired pending durable transactions and surfacing deferred claims via `handle_hard_event`).

---

## 4. Edge Session Teardown & Clean Respawn

1. **Edge Detection & Teardown:** Connected Edge Proxy Actors detect loss of `crashed_arbiter_id` (via Controller/Meta notification or Arbiter RUDP timeout), clear pending discrete proposals, and terminate affected client sessions cleanly (`EdgeEnvelope::LogoutComplete` or disconnect notice).
2. **Clean Respawn:** Clients reconnect via the standard Spawn Handshake (`spawn-and-logout.md` §1). Meta queries the repaired R-Tree, invokes `build_initial_entity` at the character's persistent safe location, and spawns a fresh `EntityRecord` onto the newly provisioned Arbiter.
