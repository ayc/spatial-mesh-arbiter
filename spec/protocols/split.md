# R-Tree Cell Split Protocol

- **Status:** Normative (Phase 2)
- **Authority:** [`ADR-0001`](../decisions/0001-deterministic-fixed-point-math.md), [`ADR-0003`](../decisions/0003-engine-game-boundary.md), [`ADR-0006`](../decisions/0006-transport-and-spec-versioning.md)
- **Invariants:** `DET-01`, `DET-02`, `DET-03`, `NO-IO-01`, `MEM-01`, `MEM-02`, `NET-02`, `NET-03`
- **Referenced Schemas:** [`ControllerCommand`](../schemas/engine/envelopes.yaml), [`SplitHandoffMessage`](../schemas/engine/handoffs.yaml), [`SplitSnapshot`](../schemas/engine/handoffs.yaml), [`SplitWalDelta`](../schemas/engine/handoffs.yaml)

---

## 1. Purpose & Trigger

When a Spatial Arbiter cell exceeds its deterministic `max_entities` threshold while its `Rect` remains larger than the minimum cell size (`../engine/mesh-controller/split-merge.md`), the Mesh Controller splits off a child region (`child_bounds`) into a warm-pool Arbiter (`child_arbiter_id`) while the parent retains `parent_bounds`.

The parent acts as a **zero-downtime surrogate** throughout streaming and catch-up (`NET-02`): the 60Hz loop never pauses.

---

## 2. State Machine & Message Flow

### Phase 1: Controller Initiation (`BeginSplit`)
1. Mesh Controller allocates `child_arbiter_id` from the warm pool (`../engine/mesh-controller/warm-pool.md`) in shadow mode.
2. Controller sends `ControllerCommand::BeginSplit { split_id, topology_epoch, child_arbiter_id, child_tcp_endpoint, parent_bounds, child_bounds }` over length-prefixed TCP (`ADR-0006` §2.1) to the parent Arbiter (and initializes `child_arbiter_id` with its split target).

### Phase 2: `SplitSnapshot` (`SplitHandoffMessage::Prepare` / `SnapshotChunk`)
1. Parent captures a deterministic point-in-time snapshot at `snapshot_tick` (stamped with `topology_epoch` and `data_epoch`) partitioned for `child_bounds` in **strictly ascending ID order** (`DET-02`):
   - `entities: vec<EntityRecord>` (`max_len: 4096`)
   - `projectiles: vec<ProjectileActor>` (`max_len: 4096`)
   - `zones: vec<ZoneActor>` (`max_len: 512`)
   - `pending_global_events: vec<GlobalEventEnvelope>` (`max_len: 64`)
   - `ledger_buckets: vec<LedgerBucketSnapshot>` (`max_len: 80`) covering all `60` live active buckets plus up to `15` deferred future-skew buckets (`<= 75 <= 80`) (`../engine/spatial-arbiter/idempotency-ledger.md`)
   - `entity_saturation_latches: vec<EntitySaturationLatch>` (`max_len: 4096`) preserving per-entity fail-closed latches for transferred entities.
2. Parent streams `SplitSnapshot` over the direct TCP link (`child_tcp_endpoint`, `SplitHandoffMessage::Prepare`) or, when using RUDP (`MeshInternalEvent::SplitHandoff`), fragments the canonical binary snapshot into UDP-safe `SplitHandoffMessage::SnapshotChunk` frames (`chunk_bytes` `max_len: 32768`, well below the 65,507-byte UDP limit).
3. Parent continues running 60Hz ticks as sole authoritative simulator (`NET-02`).

### Phase 3: Continuous Lossless WAL Catch-Up (`SplitWalDelta` / `WalDeltaChunk`)
1. For each tick `T > snapshot_tick` up to and including `cutover_tick - 1`, parent emits one or more ordered `SplitHandoffMessage::WalDelta(SplitWalDelta)` parts over `child_tcp_endpoint` (or fragments large parts over RUDP via UDP-safe `SplitHandoffMessage::WalDeltaChunk(SnapshotChunk)` with `chunk_bytes <= 32768` bytes):
   - `{ split_id, topology_epoch, tick: T, seq_in_tick, is_tick_final, tick_seed, entity_updates, removed_entities, projectile_updates, removed_projectiles, zone_updates, removed_zones, pending_global_events, ledger_entries, saturated_ledger_ticks, entity_saturation_latches }`
   - **Multi-part lossless framing:** Because a busy tick may touch up to full snapshot capacity (`4096` entities / `4096` projectiles / `512` zones / `8192` ledger keys), parent partitions any tick exceeding per-part vector caps (`1024/1024/128/1024`) into contiguous ascending parts (`seq_in_tick = 0, 1, ...`) with `is_tick_final = false` on intermediate parts and `is_tick_final = true` on the final part for tick `T`.
   - This lossless delta reproduces bit-identical post-tick entity, projectile, zone, global-event, and idempotency-ledger state (including `saturated_fail_closed` latches, `entity_saturation_latches`, and recorded `tick_seed`, `DET-03`) without requiring input re-simulation.
2. Child applies `SplitSnapshot`, applies buffered `SplitWalDelta` parts in strict ascending `(tick, seq_in_tick)` order (advancing `last_applied_tick = T` ONLY when `is_tick_final == true` for tick `T` with no missing `seq_in_tick`), and when synchronized sends `SplitHandoffMessage::Ack { split_id, last_applied_tick }` to the parent and `ArbiterControlMessage::SplitReady { split_id, arbiter_id, last_applied_tick }` to the Mesh Controller.
3. Once both parent and child confirm readiness via `ArbiterControlMessage::SplitReady`, the Mesh Controller schedules cutover.

### Phase 4: Single-Decider Raft Commit Barrier & `CutoverFrozen` Rollback Safety
1. Mesh Controller is the **SOLE irrevocable decider** for Split commit vs abort (persisted in Raft **before** broadcast). Controller assigns `cutover_tick` (with sufficient lead time for delivery), advances `topology_epoch`, and sends `ControllerCommand::CommitSplit`, `SplitHandoffMessage::Commit { split_id, topology_epoch, cutover_tick }`, and `ControllerCommand::UpdateNeighbors` to the parent, child, and adjacent siblings.
2. **Mandatory Final-Delta Barrier, `AwaitingCommitDecision` & `CutoverFrozen`:**
   - **Parent (`CutoverFrozen`):** Parent completes tick `cutover_tick - 1`, emits all final `SplitWalDelta` parts for `tick = cutover_tick - 1` ending with `is_tick_final = true`, then at `current_tick == cutover_tick` enters **`CutoverFrozen`**: it stops advancing `child_bounds` entities/projectiles/zones, forwards arriving `child_bounds` proposals to `child_arbiter_id` (without charging parent tokens), and **retains the frozen `cutover_tick - 1` rollback state**. Parent **MUST NEVER unfreeze from `CutoverFrozen` on a local timer alone** (`NET-02`).
   - **Child (`AwaitingCommitDecision` & Pre-Promotion Buffering):** Child applies contiguous WAL parts through `(tick = cutover_tick - 1, is_tick_final = true)`, sends `ArbiterControlMessage::SplitPromoted { split_id, topology_epoch }` to the Mesh Controller, and waits in **`AwaitingCommitDecision`**. Child **MUST NOT begin simulating `cutover_tick`** until receiving the Controller's explicit commit decision (`ControllerCommand::FinalizeSplit { split_id, topology_epoch }`). Any `child_bounds` proposals arriving while awaiting commit are buffered in the bounded `pre_promotion_queue` (`PRE_PROMOTION_BUFFER_CAP = 1024`, overflowing explicitly with `ActionFailed` / `RejectReason::QueueFull`, never silent drops) without charging tokens.
   - **Controller Single-Decider Window (`SPLIT_CUTOVER_TIMEOUT_TICKS = 600`):** Controller waits up to **`SPLIT_CUTOVER_TIMEOUT_TICKS = 600`** (`10s` at 60Hz, safely exceeding a 2–5s Raft leader election):
     - **Commit path:** If `SplitPromoted` arrives before timeout, Controller Raft-commits `Committed` and sends `ControllerCommand::FinalizeSplit { split_id, topology_epoch }` to **both** Arbiters. Child promotes atomically, simulates `cutover_tick`, drains `pre_promotion_queue`, notifies Meta via `ArbiterControlMessage::UpdateSessionOwner` (carrying `handoff_seq`), and routes downstream via preserved `EntityCore.edge_udp_endpoint`. Parent discards its frozen rollback copy, converts boundary entities to Ghosts, emits `DownstreamPayload::TopologyUpdate { target_entity_id: Some(entity_id), redirect_arbiter_id: Some(child_arbiter_id), topology_epoch, handoff_seq, ... }`, and completes the `MAX_EVENT_AGE_TICKS` forwarding drain.
     - **Abort path (compensating rollback):** Otherwise (timeout, crash, or explicit abort), Controller Raft-commits `Aborted`, publishes a **compensating `topology_epoch + 1`** restoring pre-split R-Tree bounds, broadcasts `ControllerCommand::UpdateNeighbors` + `DownstreamPayload::TopologyUpdate` to all peers and Edge Nodes, and sends `ControllerCommand::AbortSplit { split_id, compensating_epoch, reason }` to **both** Arbiters. Parent unfreezes **ONLY** on `AbortSplit`; child discards staged state, rejects all buffered proposals deterministically with `ActionFailed` (`RejectReason::TopologyChanged`, code `12`) so clients/Edge retry cleanly against the restored parent, and returns to the warm pool.

---

## 3. Neighbor & Edge Topology Broadcast

- Adjacent Arbiters receive `ControllerCommand::UpdateNeighbors` with the updated `NeighborRegion` entries so `GhostUpdate`, `OpaqueRelay`, and `ProjectileHandoffMessage` routing reflect the new split boundary immediately.
- Edge Proxy Actors receiving downstream `TopologyUpdate` updates fence by lexicographic `(topology_epoch, handoff_seq)` and switch upstream `ActionProposal` RUDP targets to `child_arbiter_id` (or back to parent on compensating rollback) seamlessly (`../engine/edge-node/proxy-actor.md`).
- During `CutoverFrozen` and the post-promotion `MAX_EVENT_AGE_TICKS` drain window, parent forwards late `ActionProposal` / `MeshInternalEvent` packets whose target lies in `child_bounds` before local token-bucket admission.

---

## 4. `AbortSplit` Rollback & Failure Modes

If catch-up stalls past `SPLIT_CUTOVER_TIMEOUT_TICKS = 600`, `child_arbiter_id` crashes, `data_epoch` diverges incompatibly, or final WAL delivery fails prior to Raft-committed `Committed`:

1. Controller Raft-commits `Aborted`, advances `compensating_epoch = topology_epoch + 1` restoring pre-split bounds, broadcasts `UpdateNeighbors` + `TopologyUpdate`, and sends `ControllerCommand::AbortSplit { split_id, compensating_epoch, reason }` to both Arbiters (and `SplitHandoffMessage::Abort { split_id, reason }` if pre-cutover).
2. Parent clears split staging (or unfreezes **ONLY** upon `AbortSplit` from `CutoverFrozen`), adopts `compensating_epoch`, retains full pre-split `Rect` authority with zero state loss, and resumes uninterrupted simulation.
3. Child discards all staged `SplitSnapshot`/`SplitWalDelta`, deterministically rejects every entry in `pre_promotion_queue` with `ActionFailed` (`RejectReason::TopologyChanged`, code `12`), and returns to the warm pool (or is recycled on crash).

---

## 5. Zone-Actor Split Semantics (`T3-03` Resolution)

- **Attached Zones:** Any `ZoneActor` with `attached_entity == Some(owner_id)` migrates atomically with `owner_id` inside `SplitSnapshot.zones` and `SplitWalDelta.zone_updates` so buffs/auras never separate from their carrier.
- **Static Overlapping Zones:** Any static `ZoneActor` (`attached_entity == None`) transfers strictly to the single Arbiter whose cell contains `zone.position` at cutover. Only that center-owning Arbiter ticks timers and evaluates `CollisionGeometry` against **both** local entities and neighbor-owned Ghosts in ascending `EntityId` order, emitting per-victim `OpaqueRelay` packets across the split seam (`../engine/spatial-arbiter/projectiles.md`). No dual pulse evaluation occurs across the seam (`NET-02`).
