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

---

## 3. Neighbor Adjacency & Broadcast Commands

Two active Arbiters `A` and `B` are **neighbors** if their closed bounding boxes touch or lie within the maximum overlap/interest margin required for border Ghosts and handoffs (including corner-adjacent cells sharing a vertex).

### 3.1 `ControllerCommand::AssignJurisdiction`

Sent over TCP to an Arbiter when it is first allocated from the [Warm Pool](warm-pool.md), promoted after a split/merge, or expanded during crash recovery:

- Carries `topology_epoch: u32`, `start_tick: u64` (authoritative shard tick used to bootstrap a fresh/replacement Arbiter's clock prior to metronome pacing), `bounds: Rect`, and `neighbors: vec<NeighborRegion>` (`max_len: 64`).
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
| `current_tick` | `u64` | Drift monitoring and crash event `last_known_tick`. |
| `entity_count` | `u32` | **Authoritative rebalancing signal** for [split/merge](split-merge.md) hysteresis. |
| `projectile_count` | `u32` | Telemetry and load visibility (not a hard split trigger unless configured). |
| `dilation_factor` | `q32_32` | Propagated to adjacent `NeighborRegion.dilation_factor` entries and observability gauges. |
| `tick_duration_us` | `u32` | Observability only; hardware timings MUST NOT drive topology splits. |
| `data_epoch` | `u32` | Tracks [Data Epoch](data-epoch.md) rollout convergence across the fleet. |
| `bounds` | `Rect` | Sanity-checked against the Controller's authoritative R-Tree entry. |

### 4.1 Heartbeat-Lease Self-Fencing & Crash Detection

Every Arbiter tracks `lease_expires_tick = last_controller_heartbeat_ack_tick + ARBITER_SELF_FENCE_TICKS` (`ARBITER_SELF_FENCE_TICKS = 180`, 3s), renewed strictly by `ControllerCommand::HeartbeatAck`. When `current_tick >= lease_expires_tick`, the isolated Arbiter MUST transition immediately to `SelfFenced` (halt authoritative simulation, stop emitting deltas/hard events/handoffs, reject ingress).

The Controller MUST NOT declare the Arbiter dead or reassign its cell until **`>= CONTROLLER_REASSIGN_LEASE_TICKS` (`240` ticks / 4s, strictly greater than `ARBITER_SELF_FENCE_TICKS` with a 60-tick safety margin)** have elapsed since the last acknowledged heartbeat lease. Once elapsed, it executes the v1 total-loss recovery sequence from [`ADR-0005`](../../decisions/0005-v1-arbiter-crash-model.md) and [`../../protocols/arbiter-crash.md`](../../protocols/arbiter-crash.md), reassigns the vacated `Rect` to surviving neighbor(s) or a [Warm Pool](warm-pool.md) replacement, broadcasts `AssignJurisdiction` / `UpdateNeighbors`, and publishes `ArbiterCrashedEvent` to `controller.mesh.events` ([`ADR-0002`](../../decisions/0002-event-bus-redpanda.md)).

---

## 5. Spatial Queries & Control-Plane Queries

| Query | Input | Output | Purpose |
| :--- | :--- | :--- | :--- |
| **Point lookup** | `pos: Vec2F` | Single owning `arbiter_id` + endpoint | Spawn handshake ([`../../protocols/spawn-and-logout.md`](../../protocols/spawn-and-logout.md)). |
| **Geometry query** | `(center: Vec2F, collision: CollisionGeometry)` | Sorted `vec<arbiter_id>` (ascending) | [Global Event](global-events.md) fan-out target calculation. |

If the R-Tree query matches zero Arbiters due to an out-of-world coordinate, the Controller rejects the request deterministically rather than guessing a fallback node.

---

## 6. Controller Unavailability (Topology Freeze)

If the Controller cluster loses quorum or becomes temporarily unreachable:

1. Active Arbiters **freeze** their current `bounds` and `neighbors`; no splits, merges, or crash reassignments occur.
2. If unreachability reaches `ARBITER_SELF_FENCE_TICKS = 180` (`3s`) without a `ControllerCommand::HeartbeatAck`, the isolated Arbiter MUST enter `SelfFenced` (halting authoritative simulation, deltas, hard events, and handoffs, and rejecting ingress) until re-admitted or terminated — eliminating split-brain replacement.
3. New `GlobalEventRequest` escalations fail closed with `ActionFailed` until connectivity returns.
4. Control-plane SLA target: Recovery Time Objective (RTO) **< 10 seconds** (standard leader elections complete in 2–5 seconds).
