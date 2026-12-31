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

### Phase 4: Atomic Fenced `Commit` & `CutoverFrozen` Promotion Barrier
1. Mesh Controller assigns `cutover_tick` (with sufficient lead time for delivery), advances `topology_epoch`, and sends `ControllerCommand::CommitSplit`, `SplitHandoffMessage::Commit { split_id, topology_epoch, cutover_tick }`, and `ControllerCommand::UpdateNeighbors` to the parent, child, and adjacent siblings.
2. **Mandatory Final-Delta Barrier & `CutoverFrozen` Rollback Safety:**
   - **Parent (`CutoverFrozen`):** Parent completes tick `cutover_tick - 1`, emits all final `SplitWalDelta` parts for `tick = cutover_tick - 1` ending with `is_tick_final = true`, then at `current_tick == cutover_tick` enters **`CutoverFrozen`**: it stops advancing `child_bounds` entities/projectiles/zones, forwards arriving `child_bounds` proposals to `child_arbiter_id` (without charging parent tokens), and **retains the frozen `cutover_tick - 1` rollback state** until receiving explicit promotion confirmation via `ArbiterControlMessage::SplitPromoted { split_id, topology_epoch }` (routed directly or relayed via `ControllerCommand::FinalizeSplit { split_id, topology_epoch }`).
   - **Child (Pre-Promotion Buffering & Atomic Promotion):** Child MUST NOT promote staged state until **both** `current_tick >= cutover_tick` **and** `last_applied_tick == cutover_tick - 1` (`is_tick_final == true`). Any `child_bounds` proposals arriving between `cutover_tick` and promotion are buffered in a bounded pre-promotion queue (`<= external_inbox_capacity`) without charging tokens until promotion completes (`../engine/spatial-arbiter/ingress-and-buckets.md`). Once the final WAL part lands, child promotes atomically, notifies Session Manager via `ArbiterControlMessage::UpdateSessionOwner` for transferred players, emits `ArbiterControlMessage::SplitPromoted { split_id, topology_epoch }`, and immediately routes downstream via preserved `EntityCore.edge_udp_endpoint`.
   - **Promotion Completion or Clean Rollback:** Upon receiving promotion confirmation (`SplitPromoted` / `FinalizeSplit { split_id, topology_epoch }`), parent discards its frozen rollback snapshot, converts boundary entities into Ghosts, emits `DownstreamPayload::TopologyUpdate { target_entity_id: Some(entity_id), redirect_arbiter_id: Some(child_arbiter_id), topology_epoch, ... }`, and completes the `MAX_EVENT_AGE_TICKS` forwarding drain window. If `child_arbiter_id` emits `SplitHandoffMessage::Abort` or misses final promotion within `MAX_EVENT_AGE_TICKS`, parent atomically **unfreezes** from `CutoverFrozen` without losing any entity or double-simulating (`NET-02`)!

---

## 3. Neighbor & Edge Topology Broadcast

- Adjacent Arbiters receive `ControllerCommand::UpdateNeighbors` with the updated `NeighborRegion` entries so `GhostUpdate`, `OpaqueRelay`, and `ProjectileHandoffMessage` routing reflect the new split boundary immediately.
- Edge Proxy Actors receiving downstream `topology_epoch` / redirect updates switch upstream `ActionProposal` RUDP targets to `child_arbiter_id` seamlessly (`../engine/edge-node/proxy-actor.md`).
- During `CutoverFrozen` and the post-promotion `MAX_EVENT_AGE_TICKS` drain window, parent forwards late `ActionProposal` / `MeshInternalEvent` packets whose target lies in `child_bounds` before local token-bucket admission.

---

## 4. `Abort` Rollback & Failure Modes

If catch-up stalls past timeout, `child_arbiter_id` crashes, `data_epoch` diverges incompatibly, or final WAL delivery fails prior to promotion:

1. Parent, child, or Mesh Controller emits `SplitHandoffMessage::Abort { split_id, reason }`.
2. Parent clears split staging (or unfreezes cleanly from `CutoverFrozen`), retains full pre-split `Rect` authority with zero state loss, and keeps simulating uninterrupted.
3. Child discards all staged `SplitSnapshot`/`SplitWalDelta` and pre-promotion queue state (never having simulated authoritatively) and returns to the warm pool (or is recycled on crash).

---

## 5. Zone-Actor Split Semantics (`T3-03` Resolution)

- **Attached Zones:** Any `ZoneActor` with `attached_entity == Some(owner_id)` migrates atomically with `owner_id` inside `SplitSnapshot.zones` and `SplitWalDelta.zone_updates` so buffs/auras never separate from their carrier.
- **Static Overlapping Zones:** Any static `ZoneActor` (`attached_entity == None`) transfers strictly to the single Arbiter whose cell contains `zone.position` at cutover. Only that center-owning Arbiter ticks timers and evaluates `CollisionGeometry` against **both** local entities and neighbor-owned Ghosts in ascending `EntityId` order, emitting per-victim `OpaqueRelay` packets across the split seam (`../engine/spatial-arbiter/projectiles.md`). No dual pulse evaluation occurs across the seam (`NET-02`).
