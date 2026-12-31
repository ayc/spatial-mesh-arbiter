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
   - `ledger_buckets: vec<LedgerBucketSnapshot>` (`max_len: 64`) covering all live `MAX_EVENT_AGE_TICKS` buckets (`../engine/spatial-arbiter/idempotency-ledger.md`)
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

### Phase 4: Atomic Fenced `Commit` at `cutover_tick`
1. Mesh Controller assigns `cutover_tick` (with sufficient lead time for delivery), advances `topology_epoch`, and sends `ControllerCommand::CommitSplit`, `SplitHandoffMessage::Commit { split_id, topology_epoch, cutover_tick }`, and `ControllerCommand::UpdateNeighbors` to the parent, child, and adjacent siblings.
2. **Mandatory Final-Delta Cutover Fence:**
   - **Parent:** Completes tick `cutover_tick - 1` for `child_bounds`, emits all final `SplitWalDelta` parts for `tick = cutover_tick - 1` ending with `is_tick_final = true`, then at `current_tick == cutover_tick` removes `child_bounds` entities/projectiles from authoritative ownership (installing Ghosts for border visibility), emits `DownstreamPayload::TopologyUpdate { target_entity_id: Some(entity_id), redirect_arbiter_id: Some(child_arbiter_id), topology_epoch, ... }` to Edge Proxy Actors whose `entity_id` now resides in `child_bounds`, and enters a `MAX_EVENT_AGE_TICKS` forwarding drain window.
   - **Child:** MUST NOT promote staged state until **both** `current_tick >= cutover_tick` **and** `last_applied_tick == cutover_tick - 1` (final part `is_tick_final == true` applied). If `current_tick == cutover_tick` is reached while the final `cutover_tick - 1` WAL part is still in flight, child buffers arriving `cutover_tick` proposals in `next_tick_stale_buffer` (up to `MAX_EVENT_AGE_TICKS`) and promotes atomically the tick the final WAL part lands; if the final part does not arrive within `MAX_EVENT_AGE_TICKS`, child aborts (`SplitHandoffMessage::Abort`).
3. Once the drain window completes, the Mesh Controller issues `ControllerCommand::FinalizeSplit` to release parent split-drain bookkeeping.

---

## 3. Neighbor & Edge Topology Broadcast

- Adjacent Arbiters receive `ControllerCommand::UpdateNeighbors` with the updated `NeighborRegion` entries so `GhostUpdate`, `OpaqueRelay`, and `ProjectileHandoffMessage` routing reflect the new split boundary immediately.
- Edge Proxy Actors receiving downstream `topology_epoch` / redirect updates switch upstream `ActionProposal` RUDP targets to `child_arbiter_id` seamlessly (`../engine/edge-node/proxy-actor.md`).
- During the `MAX_EVENT_AGE_TICKS` drain window, parent forwards any late `ActionProposal` or `MeshInternalEvent` whose target lies in `child_bounds` to `child_arbiter_id`.

---

## 4. `Abort` Rollback & Failure Modes

If catch-up stalls past timeout, `child_arbiter_id` crashes, `data_epoch` diverges incompatibly, or an `EntityId` / state-integrity fault occurs prior to `cutover_tick`:

1. Parent or Mesh Controller emits `SplitHandoffMessage::Abort { split_id, reason }`.
2. Parent clears split staging, retains full pre-split `Rect` authority with zero state loss, and keeps simulating uninterrupted.
3. Child discards all staged `SplitSnapshot`/`SplitWalDelta` state (never having simulated authoritatively) and returns to the warm pool (or is recycled on crash).

---

## 5. Open Zone-Actor Gap

`GAP(T3-03)`: When a split line bisects an active static `ZoneActor`'s `CollisionGeometry`, whether both Arbiters evaluate pulses independently or only the center-owning Arbiter escalates pulses remains open in [`spec/gaps/T3-03-zone-actor-handoff.md`](../gaps/T3-03-zone-actor-handoff.md). Attached-zone transfer rules are likewise tracked under `GAP(T3-03)`.
