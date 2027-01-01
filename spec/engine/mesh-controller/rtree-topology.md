# R-Tree Topology Management

- **Status:** Normative
- **Invariants:** `DET-01`, `DET-02`, `NET-02`, `NET-04`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`Rect` / `Vec2F`](../../schemas/engine/primitives.yaml), [`NeighborRegion` / `ArbiterHeartbeat` / `ControllerCommand`](../../schemas/engine/envelopes.yaml)
- **Related Specs:** [`warm-pool.md`](warm-pool.md), [`split-merge.md`](split-merge.md), [`global-events.md`](global-events.md), [`../../protocols/split.md`](../../protocols/split.md), [`../../protocols/merge.md`](../../protocols/merge.md), [`../../protocols/arbiter-crash.md`](../../protocols/arbiter-crash.md)

---

## 1. Role & Control-Plane Scope

The Mesh Controller is a non-spatial, highly available control-plane service (deployed as a 3- or 5-node consensus cluster co-located in the shard's regional datacenter). It does not run 60Hz physics and never holds entity simulation state. Its authoritative spatial data structure is a dynamic 2D **R-Tree** mapping world bounding rectangles (`Rect`) to active Spatial Arbiters.

All Controller ↔ Arbiter control messages travel over **TCP** with a 4-byte `u32` LE length prefix and canonical binary framing ([`ADR-0004`](../../decisions/0004-canonical-binary-wire-encoding.md), [`ADR-0006`](../../decisions/0006-transport-and-spec-versioning.md)).

---

## 2. Partition Geometry & Half-Open Bounds (`Rect`)

Every Arbiter leaf region is represented by a `Rect` (`min: Vec2F`, `max: Vec2F`) in [`spec/schemas/engine/primitives.yaml`](../../schemas/engine/primitives.yaml) using **half-open** semantics:

```text
contains(rect: Rect, p: Vec2F) -> bool:
    return rect.min.x <= p.x and p.x < rect.max.x
       and rect.min.y <= p.y and p.y < rect.max.y
```

- `min` is **inclusive**; `max` is **exclusive**.
- All bounds use exact `q32_32` coordinates (`DET-01`); floating-point comparisons are forbidden.

### 2.1 Zero-Overlap / Zero-Gap Partition Invariant

In steady state, the set of active Arbiter regions MUST form an exact partition of the configured shard world rectangle `W`:

1. **Zero gaps (complete coverage):** Every point `p` with `contains(W, p)` lies inside at least one active Arbiter's `Rect`.
2. **Zero overlap (unique ownership):** For every distinct pair of active Arbiters `(A, B)`, the interior intersection of `A.bounds` and `B.bounds` is empty.
3. **Single-owner tie-breaker (transient overlap / sliding):** During coordinated topology transitions (or if a deployment enables temporary overlapping spotlight regions), any point contained in multiple `Rect` entries belongs exclusively to the Arbiter winning the deterministic tie-breaker:
   - Highest `rtree_depth` wins (deepest, most localized cell).
   - If `rtree_depth` is equal, lowest `arbiter_id` wins.

Every topology mutation (split, merge, crash repair, or boundary shift) MUST validate the partition invariant atomically before broadcasting commands.

**Temporary `Unassigned` Crash-Recovery Exception (`ADR-0007`):** When an Arbiter crashes and the warm pool is empty (`ready_count == 0`), the dead cell transitions temporarily to **`Unassigned`** (`OwnershipEpochFence.new_arbiter_id = 0` sentinel; valid leased `arbiter_id`s from `meta.id_leases` are `>= 1`). While a cell is `Unassigned`, surviving neighboring Arbiters clamp entities at their inner boundary (never emitting `EntityHandoffMessage::Prepare` or `ProjectileHandoffMessage::Prepare` into an `Unassigned` cell), and Meta rejects `SpawnEntity` targeting the `Unassigned` cell with `SpawnRejectReason::CellFull` (routing player spawns to the nearest active Save Zone or retrying until a `Ready` Arbiter registers and takes ownership).

---

## 3. Neighbor Adjacency & Broadcast Commands

Two active Arbiters `A` and `B` are **neighbors** if their closed bounding boxes touch or lie within the maximum overlap/interest margin required for border Ghosts and handoffs (including corner-adjacent cells sharing a vertex).

### 3.1 `ControllerCommand::AssignJurisdiction`

Sent over TCP to an Arbiter when it is first allocated from the [Warm Pool](warm-pool.md), promoted after a split/merge, or assigned a replacement cell during crash recovery:

- Carries `cell_id: u32`, `topology_epoch: u32`, `ownership_epoch: u32`, `grant_seq: u64`, `acked_sent_monotonic_ms: u64` (echoed `RegisterArbiter.sent_monotonic_ms`), `start_tick: u64` (authoritative shard tick used to bootstrap a fresh/replacement Arbiter's clock prior to metronome pacing), `bounds: Rect`, and `neighbors: vec<NeighborRegion>` (`max_len: 64`).
- Each `NeighborRegion` contains `arbiter_id`, `rtree_depth` (used for the deterministic tie-breaker in §2.1), `bounds`, `udp_endpoint`, `tcp_endpoint`, and the neighbor's latest reported `dilation_factor`.
- Neighbors MUST be sorted by shortest Chebyshev/Manhattan boundary distance from `bounds` (tie-breaking by ascending `arbiter_id`, `DET-02`); if adjacency ever exceeds `64` micro-cells, retain the nearest `64` neighbors and refuse topology mutations whose active neighbor set would overflow `64` immediate seam neighbors.

### 3.2 `ControllerCommand::UpdateNeighbors`

Sent over TCP to every active Arbiter adjacent to a changed cell whenever:

- A split, merge, boundary shift, or crash recovery modifies an adjacent cell's `bounds`, endpoints, or membership.
- A neighbor's `dilation_factor` changes materially and must propagate so cross-boundary blend calculations ([`../spatial-arbiter/kinematic-dilation.md`](../spatial-arbiter/kinematic-dilation.md) §4) stay aligned.
- An Arbiter is removed due to crash declaration ([`ADR-0005`](../../decisions/0005-v1-arbiter-crash-model.md)), instructing surviving neighbors to purge border Ghosts sourced from the dead `arbiter_id`.

### 3.3 Edge Discovery (Indirect Pull)

To prevent the Mesh Controller from becoming a global fan-out bottleneck, Edge Nodes do **not** subscribe directly to Controller topology broadcasts. Arbiters propagate updated routing knowledge to their connected Edge Nodes whenever sessions interact across changed seams or epochs.

---

## 4. `ArbiterHeartbeat` Ingestion & Liveness

Active Arbiters send periodic `ArbiterHeartbeat` records ([`envelopes.yaml`](../../schemas/engine/envelopes.yaml)) over TCP (nominal cadence: 1 Hz):

| Field | Type | Controller Usage |
| :--- | :--- | :--- |
| `arbiter_id` | `u32` | Registry lookup key and tie-breaker ID. |
| `cell_id` | `u32` | Logical cell identifier paired with `ownership_epoch` for Event Bus fencing. |
| `current_tick` | `u64` | Drift monitoring and crash event `last_known_tick`. |
| `entity_count` | `u32` | **Authoritative rebalancing signal** for [split/merge](split-merge.md) hysteresis. |
| `projectile_count` | `u32` | Telemetry and load visibility (not a hard split trigger unless configured). |
| `dilation_factor` | `q32_32` | Propagated to adjacent `NeighborRegion.dilation_factor` entries and observability gauges. |
| `tick_duration_us` | `u32` | Observability only; hardware timings MUST NOT drive topology splits. |
| `ownership_epoch` | `u32` | Monotonic cell ownership fencing token carried onto emitted `HardEventRecord`s. |
| `sent_monotonic_ms` | `u64` | Arbiter host-monotonic send timestamp echoed in `HeartbeatAck` to renew leases without late-ACK skew. |
| `data_epoch` | `u32` | Tracks [Data Epoch](data-epoch.md) rollout convergence across the fleet. |
| `retained_data_epochs` | `vec<u32>` | Active/pinned epochs (`max_len: 4`) so Controller sees retention pressure before rollout admission. |
| `bounds` | `Rect` | Sanity-checked against the Controller's authoritative R-Tree entry. |

### 4.1 Fail-Stop Heartbeat-Lease Fencing & Crash Detection (`ADR-0007`)

Before invoking pure `tick()`, the Arbiter host runner reads a suspend-aware monotonic clock (`host_monotonic_ms: u64`, `CLOCK_BOOTTIME` / `MACH_CONTINUOUS_TIME`; never `CLOCK_MONOTONIC`, recorded in the replay log per `DET-03`/`NO-IO-01`). `Ready`, `Shadow`, and `Active` Arbiters all emit unified 1 Hz `ArbiterHeartbeat` frames carrying `sent_monotonic_ms`. Before Raft-committing `AssignJurisdiction`, `FinalizeSplit`, or `MergeCommitted`, the Controller verifies `now - last_hb_arrival_ms <= CONTROLLER_GRANT_FRESHNESS_MS` (`2000` ms) and aborts pre-commit if stale. For **new ownership grants (`AssignJurisdiction` and `FinalizeSplit` ONLY)**, the Controller also resets the 12s reassignment deadline on commit and echoes `acked_sent_monotonic_ms` and `grant_seq`; the receiving Arbiter validates `acked_sent_monotonic_ms` matches **any recent `sent_monotonic_ms` emitted by this Arbiter during its current registration** (retained in a bounded **16-entry ring buffer** seeded with `RegisterArbiter.sent_monotonic_ms` on boot and updated on every 1 Hz `ArbiterHeartbeat`, NOT restricted to un-acked pending heartbeats), `host_monotonic_ms - acked_sent_monotonic_ms < ARBITER_LEASE_DURATION_MS`, `ownership_epoch > local_ownership_epoch`, and `grant_seq > last_grant_seq` (bootstrapping from `acked_sent_monotonic_ms`, never receipt time). By contrast, **`FinalizeMerge` does NOT issue a new ownership grant or increment the absorber's `ownership_epoch`**: the absorbing Arbiter validates `msg.cell_id == local_cell_id && msg.ownership_epoch == local_ownership_epoch`, retains its active lease renewed by normal 1 Hz `HeartbeatAck`s, and deduplicates re-delivered `FinalizeMerge` idempotently strictly by `merge_id` (updating `local_topology_epoch = max(local_topology_epoch, msg.topology_epoch)`, never skipping an unapplied `merge_id` if a concurrent rebalance advanced `local_topology_epoch`). `HeartbeatAck { acked_sent_monotonic_ms, ownership_epoch, controller_tick }` renews strictly from send time (`lease_expires_monotonic_ms = acked_sent_monotonic_ms + ARBITER_LEASE_DURATION_MS`, `ARBITER_LEASE_DURATION_MS = 10000`, 10s). Once `host_monotonic_ms - last_acked_sent_monotonic_ms >= ARBITER_LEASE_DURATION_MS` (at Step 0 or Step 11 host-runner pre-flush gate), the Arbiter executes **fail-stop irreversible output fencing**: drop outbound flush, halt ticks, close RUDP/Edge sockets, revoke Event Bus producer, wipe state, and re-register under a brand-new monotonic `arbiter_id` (**no readmission in v1**).

The Controller MUST NOT declare the Arbiter dead or reassign its cell until **`>= CONTROLLER_REASSIGN_LEASE_MS` (`12000` ms / 12s, strictly greater than `ARBITER_LEASE_DURATION_MS` with a 2000 ms safety margin)** have elapsed since the last heartbeat, and a new Raft leader MUST honor **`CONTROLLER_NEW_LEADER_GRACE_MS = 12000`** before expiring leases it never observed. Once elapsed, it executes the v1 total-loss recovery sequence from [`ADR-0005`](../../decisions/0005-v1-arbiter-crash-model.md) and [`../../protocols/arbiter-crash.md`](../../protocols/arbiter-crash.md): revokes the old owner's broker producer, persists `OwnershipEpochFence` (`new_epoch = fenced_epoch + 1`), captures `partition_end_offsets` across every partition of `sma.stack.{stack_id}.hard_state`, reassigns the vacated `Rect` from the warm pool (or marks the cell **`Unassigned`** if the warm pool is empty — never expanding surviving neighbors via `AssignJurisdiction`), broadcasts `UpdateNeighbors`, and publishes `ArbiterCrashedEvent` to `sma.stack.{stack_id}.controller.events` ([`ADR-0002`](../../decisions/0002-event-bus-redpanda.md)).

---

## 5. Spatial Queries & Control-Plane Queries

| Query | Input | Output | Purpose |
| :--- | :--- | :--- | :--- |
| **Point lookup** | `pos: Vec2F` | Single owning `arbiter_id` + endpoint | Spawn handshake ([`../../protocols/spawn-and-logout.md`](../../protocols/spawn-and-logout.md)). |
| **Geometry query** | `(center: Vec2F, collision: CollisionGeometry)` | Sorted `vec<arbiter_id>` (ascending) | [Global Event](global-events.md) fan-out target calculation. |

If the R-Tree query matches zero Arbiters due to an out-of-world coordinate, the Controller rejects the request deterministically rather than guessing a fallback node.

---

## 6. Controller Unavailability (Topology Freeze & 10s Fail-Stop Trade-Off)

If the Controller cluster loses quorum or becomes temporarily unreachable:

1. Active Arbiters **freeze** their current `bounds` and `neighbors`; no splits, merges, or crash reassignments occur.
2. Because `ARBITER_LEASE_DURATION_MS = 10000` (`10s`) exceeds the 2–5s Raft election window, normal elections complete with zero fenced Arbiters. If unreachability hits `10000` ms without a `ControllerCommand::HeartbeatAck`, Arbiters intentionally fail-stop shard-wide (halt ticks, close sockets, revoke producer, wipe state, and re-register under a brand-new monotonic `arbiter_id` once Controller returns — explicit availability trade-off per [`ADR-0007`](../../decisions/0007-v1-composition-simplifications.md) §2.1).
3. New `GlobalEventRequest` escalations fail closed with `ActionFailed` until connectivity returns.
4. Control-plane SLA target: Recovery Time Objective (RTO) **< 10 seconds** (standard leader elections complete in 2–5 seconds).
