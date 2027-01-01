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
   - `event_dedupe_entries: vec<EventDedupeEntry>` (`max_len: 8192`) preserving `EventDedupeRing` entries (`40` bytes each, carrying `issued_tick`) losslessly across splits (matching `EVENT_DEDUPE_CAPACITY`), plus `ring_saturation_latch_expires_at_tick: option<u64>` and `entity_event_dedupe_latches: vec<EntitySaturationLatch>` (`max_len: 4096`).
   - `completed_handoffs: vec<CompletedHandoffEntry>` (`max_len: 4096`) preserving idempotent `CommitAck` and abort-tombstone replies across splits (matching `COMPLETED_HANDOFF_CACHE_MAX_ENTRIES`).
2. Parent streams `SplitSnapshot` over the direct TCP link (`child_tcp_endpoint`, `SplitHandoffMessage::Prepare`) or, when using RUDP (`MeshInternalEvent::SplitHandoff`), fragments the canonical binary snapshot into UDP-safe `SplitHandoffMessage::SnapshotChunk` frames (`chunk_bytes` `max_len: 32768`, well below the 65,507-byte UDP limit).
3. Parent continues running 60Hz ticks as sole authoritative simulator (`NET-02`).

### Phase 3: Continuous Lossless WAL Catch-Up (`SplitWalDelta` / `WalDeltaChunk`)
1. For each tick `T > snapshot_tick` up to and including `cutover_tick - 1`, parent emits one or more ordered `SplitHandoffMessage::WalDelta(SplitWalDelta)` parts over `child_tcp_endpoint` (or fragments large parts over RUDP via UDP-safe `SplitHandoffMessage::WalDeltaChunk(SnapshotChunk)` with `chunk_bytes <= 32768` bytes):
   - `{ split_id, topology_epoch, tick: T, seq_in_tick, is_tick_final, tick_seed, entity_updates, removed_entities, projectile_updates, removed_projectiles, zone_updates, removed_zones, pending_global_events, ledger_entries, saturated_ledger_ticks, entity_saturation_latches, event_dedupe_entries, ring_saturation_latch_expires_at_tick, entity_event_dedupe_latches, completed_handoffs }`
   - **Multi-part lossless framing:** Because a busy tick may touch up to full snapshot capacity (`4096` entities / `4096` projectiles / `512` zones / `8192` ledger keys), parent partitions any tick exceeding per-part vector caps (`1024/1024/128/1024`) into contiguous ascending parts (`seq_in_tick = 0, 1, ...`) with `is_tick_final = false` on intermediate parts and `is_tick_final = true` on the final part for tick `T`.
   - This lossless delta reproduces bit-identical post-tick entity, projectile, zone, global-event, `EventDedupeRing` (`event_dedupe_entries`, `max_len: 256`; `entity_event_dedupe_latches`, `max_len: 1024`; `ring_saturation_latch_expires_at_tick`), and idempotency-ledger state (including `saturated_fail_closed` latches, `entity_saturation_latches`, and recorded `tick_seed`, `DET-03`) without requiring input re-simulation.
2. Child applies `SplitSnapshot`, applies buffered `SplitWalDelta` parts in strict ascending `(tick, seq_in_tick)` order (advancing `last_applied_tick = T` ONLY when `is_tick_final == true` for tick `T` with no missing `seq_in_tick`), and when synchronized sends `SplitHandoffMessage::Ack { split_id, last_applied_tick }` to the parent and `ArbiterControlMessage::SplitReady { split_id, arbiter_id, last_applied_tick }` to the Mesh Controller.
3. Once both parent and child confirm readiness via `ArbiterControlMessage::SplitReady`, the Mesh Controller schedules cutover.

### Phase 4: Single-Decider Raft Commit Barrier, `SourceFrozen` Proof & `CutoverFrozen` Rollback Safety
1. Mesh Controller is the **SOLE irrevocable decider** for Split commit vs abort (persisted in Raft **before** broadcast). Controller assigns `cutover_tick` (with sufficient lead time for delivery), advances `topology_epoch`, and sends `ControllerCommand::CommitSplit` and `SplitHandoffMessage::Commit { split_id, topology_epoch, cutover_tick }` to parent and child. **Controller MUST NOT broadcast neighbor `ControllerCommand::UpdateNeighbors` pointing at `child_bounds` until AFTER Raft-committing `Committed` (sent alongside `FinalizeSplit`).**
2. **Mandatory `SourceFrozen` + Final-Delta Barrier, `AwaitingCommitDecision` & `CutoverFrozen`:**
   - **Parent (`CutoverFrozen` + `SplitSourceFrozen`):** Parent completes tick `cutover_tick - 1`, emits all final `SplitWalDelta` parts for `tick = cutover_tick - 1` ending with `is_tick_final = true` (`final_wal_seq`), enters **`CutoverFrozen`** (stopping `child_bounds` simulation, forwarding arriving `child_bounds` proposals to `child_arbiter_id` without charging parent tokens, and retaining the frozen `cutover_tick - 1` rollback state), and **ONLY THEN** emits `ArbiterControlMessage::SplitSourceFrozen { split_id, topology_epoch, cutover_tick, final_wal_tick, final_wal_seq }`. Parent **MUST NEVER unfreeze from `CutoverFrozen` on a local timer alone** (`NET-02`).
   - **Child (`AwaitingCommitDecision` & Pre-Promotion Buffering):** Child applies contiguous WAL parts through `(tick = cutover_tick - 1, is_tick_final = true)` (`final_wal_tick`, `final_wal_seq`), sends `ArbiterControlMessage::SplitPromoted { split_id, topology_epoch, final_wal_tick, final_wal_seq }` to the Mesh Controller, and waits in **`AwaitingCommitDecision`**. Child **MUST NOT begin simulating `cutover_tick`** until receiving `ControllerCommand::FinalizeSplit { split_id, parent_cell_id, parent_ownership_epoch, child_cell_id, child_ownership_epoch, topology_epoch, resume_tick }`. Any unexpected external `EntityHandoffMessage::Prepare` arriving while in `AwaitingCommitDecision` is rejected with `EntityHandoffMessage::Ack` (`accepted: false`, `reject_reason: HandoffRejectReason::TopologyMismatch`) so `AbortSplit` can never delete an entity. `child_bounds` proposals arriving while awaiting commit are buffered in `pre_promotion_queue` (`PRE_PROMOTION_BUFFER_CAP = 1024`, overflowing explicitly with `ActionFailed` / `RejectReason::QueueFull`, never silent drops) without charging tokens.
   - **Controller Single-Decider Window (`SPLIT_CUTOVER_TIMEOUT_TICKS = 600`):** Controller waits up to **`SPLIT_CUTOVER_TIMEOUT_TICKS = 600`** (`10s` at 60Hz, safely exceeding a 2–5s Raft leader election):
     - **Commit path:** ONLY AFTER receiving **BOTH** `ArbiterControlMessage::SplitSourceFrozen` (proving parent surrendered authority!) **AND** `ArbiterControlMessage::SplitPromoted` with matching `(cutover_tick, final_wal_tick, final_wal_seq)` (deriving `SplitPromoted`'s `cutover_tick = final_wal_tick + 1`), Controller Raft-commits `Committed` (**parent RETAINS `(parent_cell_id, parent_ownership_epoch)` uninterrupted for `parent_bounds` — NEVER fence or revoke the parent's producer epoch on Split!**; child starts fresh on brand-new `(child_cell_id, child_ownership_epoch = 1)` with no fence needed!), sends `ControllerCommand::FinalizeSplit { split_id, parent_cell_id, parent_ownership_epoch, child_cell_id, child_ownership_epoch, topology_epoch, resume_tick }` to **both** Arbiters, and **now** broadcasts `ControllerCommand::UpdateNeighbors` to adjacent siblings. Upon `FinalizeSplit`, child atomically sets its local clock to `max(cutover_tick, resume_tick)` (clearing skipped ledger ring buckets on any clock jump per `idempotency-ledger.md` §3.2), adopts `(child_cell_id, child_ownership_epoch = 1)`, increments `EntityCore.handoff_seq` by `+1` on transferred entities, promotes atomically, drains `pre_promotion_queue`, notifies Meta via `ArbiterControlMessage::UpdateSessionOwner` (carrying `handoff_seq`), and routes downstream via preserved `EntityCore.edge_udp_endpoint`. Parent retains `(parent_cell_id, parent_ownership_epoch)`, discards its frozen rollback copy, converts boundary entities to Ghosts, emits `DownstreamPayload::TopologyUpdate { source_arbiter_id, target_entity_id: Some(entity_id), redirect_arbiter_id: Some(child_arbiter_id), topology_epoch, handoff_seq, ... }`, and completes the `MAX_EVENT_AGE_TICKS` forwarding drain.
     - **Abort path (compensating rollback):** Otherwise (timeout, missing `SplitSourceFrozen`, crash, or explicit abort), Controller Raft-commits `Aborted`, allocates **`compensating_epoch` from Raft monotonic `next_topology_epoch`** (NEVER assumed to be `split_epoch + 1`, so concurrent unrelated splits never collide!) restoring pre-split R-Tree bounds, broadcasts `ControllerCommand::UpdateNeighbors` to adjacent Arbiters, and sends `ControllerCommand::AbortSplit { split_id, compensating_epoch, reason }` to **both** Arbiters. Parent unfreezes **ONLY** on `AbortSplit` and broadcasts `DownstreamPayload::TopologyUpdate` to its connected Edge Nodes (Controller never talks directly to Edge Nodes); child discards staged state, rejects all buffered proposals with `ActionFailed` (`RejectReason::TopologyChanged`, code `12` — a retryable routing-fence redirect, NOT a terminal gameplay failure per `NET-01`), and returns to the warm pool.

---

## 3. Neighbor & Edge Topology Broadcast

- Adjacent Arbiters receive `ControllerCommand::UpdateNeighbors` **after** Raft commit (never pre-commit) so `GhostUpdate`, `OpaqueRelay`, and `ProjectileHandoffMessage` routing never target an uncommitted child.
- Edge Proxy Actors receive downstream `TopologyUpdate` updates solely from Arbiters (Controller never talks directly to Edge Nodes). Per-entity updates (`target_entity_id: Some(id)`) fence strictly by `(handoff_seq, topology_epoch, new_arbiter_id)`; cell-wide updates (`target_entity_id: None`, `handoff_seq = 0`) scope to `source_arbiter_id` and fence by `topology_epoch` (`../engine/edge-node/proxy-actor.md`).
- During `CutoverFrozen` and the post-promotion `MAX_EVENT_AGE_TICKS` drain window, parent forwards late `ActionProposal` / `MeshInternalEvent` packets whose target lies in `child_bounds` before local token-bucket admission.

---

## 4. `AbortSplit` Rollback & Failure Modes

If catch-up stalls past `SPLIT_CUTOVER_TIMEOUT_TICKS = 600`, `SplitSourceFrozen` never arrives, `child_arbiter_id` crashes, `data_epoch` diverges incompatibly, or final WAL delivery fails prior to Raft-committed `Committed`:

1. Controller Raft-commits `Aborted`, allocates `compensating_epoch` from monotonic `next_topology_epoch` restoring pre-split bounds, broadcasts `UpdateNeighbors` to adjacent Arbiters, and sends `ControllerCommand::AbortSplit { split_id, compensating_epoch, reason }` to both Arbiters (and `SplitHandoffMessage::Abort { split_id, reason }` if pre-cutover).
2. Parent clears split staging (or unfreezes **ONLY** upon `AbortSplit` from `CutoverFrozen`), adopts `compensating_epoch`, broadcasts `DownstreamPayload::TopologyUpdate` to connected Edge Nodes, retains full pre-split `Rect` authority with zero state loss, and resumes uninterrupted simulation.
3. Child discards all staged `SplitSnapshot`/`SplitWalDelta`, deterministically rejects every entry in `pre_promotion_queue` with `ActionFailed` (`RejectReason::TopologyChanged`, code `12`, retryable redirect per `NET-01`), and returns to the warm pool (or is recycled on crash).

---

## 5. Zone-Actor Split Semantics (`T3-03` Resolution)

- **Attached Zones:** Any `ZoneActor` with `attached_entity == Some(owner_id)` migrates atomically with `owner_id` inside `SplitSnapshot.zones` and `SplitWalDelta.zone_updates` so buffs/auras never separate from their carrier.
- **Static Overlapping Zones:** Any static `ZoneActor` (`attached_entity == None`) with `local_clipped_only == false` transfers strictly to the single Arbiter whose cell contains `zone.position` at cutover and evaluates both local entities and neighbor-owned Ghosts in ascending `EntityId` order (`OpaqueRelay` across the seam, zero dual pulse). Any wide multi-cell static `ZoneActor` with `local_clipped_only == true` evaluates **only** locally owned entities (skipping Ghosts) and replicates to both child cells on split when its collision bounds still intersect both `parent_bounds` and `child_bounds` (`../engine/spatial-arbiter/projectiles.md`).
