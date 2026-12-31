# R-Tree Cell Merge Protocol

- **Status:** Normative (Phase 2)
- **Authority:** [`ADR-0001`](../decisions/0001-deterministic-fixed-point-math.md), [`ADR-0003`](../decisions/0003-engine-game-boundary.md), [`ADR-0006`](../decisions/0006-transport-and-spec-versioning.md)
- **Invariants:** `DET-01`, `DET-02`, `DET-03`, `MEM-01`, `MEM-02`, `NET-02`, `NET-03`
- **Referenced Schemas:** [`ControllerCommand`](../schemas/engine/envelopes.yaml), [`MergeHandoffMessage`](../schemas/engine/handoffs.yaml), [`MergeSnapshot`](../schemas/engine/handoffs.yaml), [`MergeWalDelta`](../schemas/engine/handoffs.yaml), [`LedgerBucketSnapshot`](../schemas/engine/handoffs.yaml)

---

## 1. Purpose & Winner Election

When adjacent sibling cells fall below configured low-density thresholds, the Mesh Controller collapses the **retiring Arbiter** (`retiring_arbiter_id`) into the **absorbing Arbiter** (`absorbing_arbiter_id`, default deterministic tie-breaker: lowest `arbiter_id`) covering `merged_bounds: Rect` (`../engine/mesh-controller/split-merge.md`).

Until `cutover_tick`, both Arbiters remain live over their respective pre-merge bounds (**dual-live prephase**); neither claims merged ownership early (`NET-02`).

---

## 2. State Machine & Message Flow

### Phase 1: Controller Initiation (`BeginMerge`)
1. Mesh Controller sends `ControllerCommand::BeginMerge { merge_id, topology_epoch, absorbing_arbiter_id, absorbing_tcp_endpoint, merged_bounds }` to the retiring Arbiter (and notifies `absorbing_arbiter_id` of the incoming merge).

### Phase 2: `MergeSnapshot` (`MergeHandoffMessage::Prepare` / `SnapshotChunk`)
1. Retiring Arbiter serializes `MergeSnapshot` at `snapshot_tick` (stamped with `topology_epoch` and `data_epoch`) in strictly ascending key order (`DET-02`):
   - `entities: vec<EntityRecord>` (`max_len: 4096`)
   - `projectiles: vec<ProjectileActor>` (`max_len: 4096`)
   - `zones: vec<ZoneActor>` (`max_len: 512`)
   - `pending_global_events: vec<GlobalEventEnvelope>` (`max_len: 64`)
   - `ledger_buckets: vec<LedgerBucketSnapshot>` (`max_len: 80`) with absolute `tick_bucket: u64`, sorted `entries`, and `saturated_fail_closed: bool`, covering up to `60` active ring buckets plus `15` deferred future-skew buckets (`<= 75 <= 80`).
   - `entity_saturation_latches: vec<EntitySaturationLatch>` (`max_len: 4096`) preserving active per-entity fail-closed latches.
2. Retiring Arbiter sends `MergeHandoffMessage::Prepare { snapshot: MergeSnapshot }` over `absorbing_tcp_endpoint` (or fragments the canonical binary snapshot into UDP-safe `MergeHandoffMessage::SnapshotChunk` frames with `chunk_bytes` `max_len: 32768` over RUDP).
3. **Pre-Cutover `EntityId` Collision Guard & Normal-Crossing Reconciliation (`NET-02`):** Immediately upon receiving `MergeSnapshot` — **before** emitting `ArbiterControlMessage::MergeReady` — the absorbing Arbiter inspects overlapping `EntityId`s against its live authoritative entities:
   - An entity **lawfully transferred via `EntityHandoffMessage`** between retiring and absorbing cells during catch-up is **NOT** a collision; reconcile by selecting the record with the strictly higher `EntityCore.handoff_seq`.
   - Abort immediately (`MergeHandoffMessage::Abort`) **only** if two distinct authoritative entity records share an `EntityId` **without** a matching committed handoff transfer (while `retiring_arbiter_id` is still authoritative).

### Phase 3: Continuous Lossless WAL Catch-Up (`MergeWalDelta` / `WalDeltaChunk`)
1. For each tick `T > snapshot_tick` up to and including `cutover_tick - 1`, retiring Arbiter streams one or more ordered `MergeHandoffMessage::WalDelta(MergeWalDelta)` parts over `absorbing_tcp_endpoint` (or fragments large parts over RUDP via UDP-safe `MergeHandoffMessage::WalDeltaChunk(SnapshotChunk)` with `chunk_bytes <= 32768` bytes):
   - `{ merge_id, topology_epoch, tick: T, seq_in_tick, is_tick_final, tick_seed, entity_updates, removed_entities, projectile_updates, removed_projectiles, zone_updates, removed_zones, pending_global_events, ledger_entries, saturated_ledger_ticks, entity_saturation_latches }`
   - Any tick exceeding per-part vector caps (`1024/1024/128/1024`) emits contiguous ascending parts (`seq_in_tick = 0, 1, ...`) ending with `is_tick_final = true`.
2. Absorbing Arbiter stages and applies WAL parts in strict ascending `(tick, seq_in_tick)` order (`DET-03`), reconciling lawful cross-seam `EntityHandoffMessage` transfers by higher `handoff_seq` and aborting pre-cutover only on true dual-authority `EntityId` collisions without a matching handoff transfer. It advances `last_applied_tick = T` ONLY when `is_tick_final == true` arrives with zero missing parts, then emits `MergeHandoffMessage::Ack { merge_id, last_applied_tick }` to the retiring Arbiter and `ArbiterControlMessage::MergeReady { merge_id, arbiter_id, last_applied_tick }` to the Mesh Controller.

### Phase 4: Single-Decider Raft Commit Barrier & `CutoverFrozen` Rollback Safety
Mesh Controller is the **SOLE irrevocable decider** for Merge commit vs abort (persisted in Raft **before** broadcast). Upon receiving `ArbiterControlMessage::MergeReady`, Controller schedules `cutover_tick`, advances `topology_epoch`, emits `ControllerCommand::CommitMerge`, `MergeHandoffMessage::Commit { merge_id, topology_epoch, cutover_tick }`, and broadcasts `ControllerCommand::UpdateNeighbors` to adjacent cells. Retiring↔absorbing `EntityHandoffMessage` transfers pause at `cutover_tick`.

**Mandatory Final-Delta Barrier, `AwaitingCommitDecision` & `CutoverFrozen`:** Retiring Arbiter completes tick `cutover_tick - 1` and emits all WAL parts through `(tick = cutover_tick - 1, is_tick_final = true)`, then at `current_tick == cutover_tick` enters **`CutoverFrozen`**: it stops advancing transferred actors, forwards arriving proposals to `absorbing_arbiter_id` (without charging tokens), and **retains its frozen `cutover_tick - 1` state**. Retiring Arbiter **MUST NEVER unfreeze on a local timer alone** (`NET-02`). Absorbing Arbiter applies contiguous WAL parts through `(tick = cutover_tick - 1, is_tick_final = true)`, buffers post-cutover arrivals in its bounded `pre_promotion_queue` (`PRE_PROMOTION_BUFFER_CAP = 1024`, overflow rejects explicitly with `ActionFailed` / `RejectReason::QueueFull`), runs one last collision check (reconciling lawful handoffs by higher `handoff_seq`), sends `ArbiterControlMessage::MergePromoted { merge_id, topology_epoch }`, and waits in **`AwaitingCommitDecision`** (MUST NOT begin simulating `cutover_tick` until receiving `ControllerCommand::FinalizeMerge`).

Controller waits up to **`SPLIT_CUTOVER_TIMEOUT_TICKS = 600`** (`10s`):
- **Commit path:** If `MergePromoted` arrives before timeout, Controller Raft-commits `Committed` and sends `ControllerCommand::FinalizeMerge { merge_id, topology_epoch }` to **both** Arbiters. Absorbing Arbiter executes steps 1–5 below and drains `pre_promotion_queue`; retiring Arbiter drops its frozen copy and runs the `MAX_EVENT_AGE_TICKS` forwarding drain.
- **Abort path (compensating rollback):** Otherwise (timeout, crash, or explicit abort), Controller Raft-commits `Aborted`, publishes a **compensating `topology_epoch + 1`** restoring pre-merge R-Tree bounds, broadcasts `ControllerCommand::UpdateNeighbors` + `DownstreamPayload::TopologyUpdate` to all peers and Edge Nodes, and sends `ControllerCommand::AbortMerge { merge_id, compensating_epoch, reason }` to **both** Arbiters. Retiring unfreezes **ONLY** on `AbortMerge`; absorbing discards staged state and deterministically rejects all buffered proposals with `ActionFailed` (`RejectReason::TopologyChanged`, code `12`).

1. **Final Collision & Promotion Gate:** Absorbing Arbiter verifies zero non-handoff `EntityId` collisions and promotes staged state atomically upon `FinalizeMerge`.
2. **Atomic Ghost → Authoritative Promotion (`DET-02`):** For every imported `EntityRecord`, absorbing Arbiter removes any matching local `GhostState2D` and inserts the authoritative `EntityRecord` (preserving engine-owned `EntityCore` fields including `edge_node_id`, `edge_udp_endpoint`, `session_id`, `last_acked_client_seq`, `handoff_seq`, `logout_fuse_ticks`, and `pinned_data_epoch`) in the **same frame**—never holding both simultaneously.
3. **Projectile & Zone Merging (`T3-03`):** Imported `ProjectileActor` and `ZoneActor` (static and entity-attached) instances deduplicate by `projectile_id` / `zone_id` with zero duplicate simulation.
4. **Deterministic Idempotency Ledger Union (`MEM-02`):** Absorbing Arbiter merges all active and deferred `LedgerBucketSnapshot` entries, WAL `ledger_entries` / `saturated_ledger_ticks`, and `entity_saturation_latches` per [`../engine/spatial-arbiter/idempotency-ledger.md`](../engine/spatial-arbiter/idempotency-ledger.md) §4:
   - Apply the bounded `MAX_FUTURE_SKEW_TICKS` (`15`) future-tick guard: defer buckets/entries with `0 < tick_bucket - current_tick <= 15` in per-tick bounded `deferred_buckets` (preserving `saturated_fail_closed`) until `current_tick >= tick_bucket`, and discard snapshots where `current_tick - bucket.tick_bucket >= MAX_EVENT_AGE_TICKS`.
   - Map to local slot `idx = bucket.tick_bucket % MAX_EVENT_AGE_TICKS` (immune to array phase drift).
   - Insert each key (preserving `outcome_code`) in ascending order (`DET-02`): check duplicate **before** capacity (`Duplicate` never trips overflow).
   - **Fail-Closed Overflow Latch:** If inserting an unseen key exceeds `idempotency_bucket_capacity`, OR if `bucket.saturated_fail_closed == true`, the absorbing Arbiter MUST latch **`saturated_fail_closed = true`** on its target bucket and increment `merge_overflow_drop_count`. Imported `entity_saturation_latches` merge by taking `max(existing_expiry, imported.expires_at_tick)`.
5. **Session Sync & Redirect:** Absorbing Arbiter emits `ArbiterControlMessage::UpdateSessionOwner` (carrying `handoff_seq`) for transferred sessions and uses preserved `EntityCore.edge_udp_endpoint` immediately. Upon `FinalizeMerge`, retiring Arbiter broadcasts `DownstreamPayload::TopologyUpdate { target_entity_id: None, redirect_arbiter_id: Some(absorbing_arbiter_id), topology_epoch, handoff_seq, ... }` to connected Edge Proxies (`../engine/edge-node/proxy-actor.md`), drops its frozen rollback copy, and enters forwarding-only drain for `MAX_EVENT_AGE_TICKS`.

---

## 3. Drain, `AbortMerge` Rollback & Warm-Pool Recycle

1. **Drain & Recycle:** For `MAX_EVENT_AGE_TICKS` after `FinalizeMerge`, retiring Arbiter forwards late `ActionProposal` / `MeshInternalEvent` packets to `absorbing_arbiter_id` and serves routing deltas to lagging Edge Nodes. Once both inboxes drain past the window, Controller issues `ControllerCommand::DrainAndShutdown` and returns the retiring Arbiter to the warm pool (`../engine/mesh-controller/warm-pool.md`).
2. **`AbortMerge` Rollback:** If `Prepare`/`WalDelta` times out past `SPLIT_CUTOVER_TIMEOUT_TICKS = 600`, a true non-handoff `EntityId` collision occurs, or absorbing promotion fails prior to Raft-committed `Committed`, Controller Raft-commits `Aborted`, bumps `compensating_epoch = topology_epoch + 1` restoring pre-merge bounds, broadcasts `UpdateNeighbors` + `TopologyUpdate`, and sends `ControllerCommand::AbortMerge { merge_id, compensating_epoch, reason }`. Absorbing discards staged state and rejects every buffered proposal in `pre_promotion_queue` with `ActionFailed` (`RejectReason::TopologyChanged`, code `12`); retiring unfreezes **ONLY** upon `AbortMerge` and both cells retain pre-merge bounds (`NET-02`).

---

## 4. Zone-Actor Merge Continuity (`T3-03` Resolution)

Attached `ZoneActor`s (`attached_entity == Some(id)`) transfer atomically with their owning entity inside `MergeSnapshot.zones` and `MergeWalDelta.zone_updates`; static `ZoneActor`s (`attached_entity == None`) transfer strictly to `absorbing_arbiter_id` in the same ascending merge pass and continue pulsing without duplication.
