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
   - `event_dedupe_entries: vec<EventDedupeEntry>` (`max_len: 1024`) preserving `EventDedupeRing` entries across merges.
   - `completed_handoffs: vec<CompletedHandoffEntry>` (`max_len: 512`) preserving idempotent `CommitAck` replies across merges.
2. Retiring Arbiter sends `MergeHandoffMessage::Prepare { snapshot: MergeSnapshot }` over `absorbing_tcp_endpoint` (or fragments the canonical binary snapshot into UDP-safe `MergeHandoffMessage::SnapshotChunk` frames with `chunk_bytes` `max_len: 32768` over RUDP).
3. **Pre-Cutover `EntityId` Collision Guard & Normal-Crossing Reconciliation (`NET-02`):** Immediately upon receiving `MergeSnapshot` — **before** emitting `ArbiterControlMessage::MergeReady` — the absorbing Arbiter inspects overlapping `EntityId`s against its live authoritative entities:
   - An entity **lawfully transferred via `EntityHandoffMessage`** between retiring and absorbing cells during catch-up is **NOT** a collision; reconcile ONLY when `committed_handoff_seqs[entity_id] == max(absorbing.handoff_seq, retiring.handoff_seq)` (selecting the record with the strictly higher `EntityCore.handoff_seq`).
   - Abort immediately (`MergeHandoffMessage::Abort`) **only** if two distinct authoritative entity records share an `EntityId` **without** an exact matching committed handoff sequence (while `retiring_arbiter_id` is still authoritative).

### Phase 3: Continuous Lossless WAL Catch-Up (`MergeWalDelta` / `WalDeltaChunk`)
1. For each tick `T > snapshot_tick` up to and including `cutover_tick - 1`, retiring Arbiter streams one or more ordered `MergeHandoffMessage::WalDelta(MergeWalDelta)` parts over `absorbing_tcp_endpoint` (or fragments large parts over RUDP via UDP-safe `MergeHandoffMessage::WalDeltaChunk(SnapshotChunk)` with `chunk_bytes <= 32768` bytes):
   - `{ merge_id, topology_epoch, tick: T, seq_in_tick, is_tick_final, tick_seed, entity_updates, removed_entities, projectile_updates, removed_projectiles, zone_updates, removed_zones, pending_global_events, ledger_entries, saturated_ledger_ticks, entity_saturation_latches, event_dedupe_entries }`
   - Any tick exceeding per-part vector caps (`1024/1024/128/1024`) emits contiguous ascending parts (`seq_in_tick = 0, 1, ...`) ending with `is_tick_final = true` (carrying `event_dedupe_entries` `max_len: 256`).
2. Absorbing Arbiter stages and applies WAL parts in strict ascending `(tick, seq_in_tick)` order (`DET-03`), reconciling lawful cross-seam `EntityHandoffMessage` transfers by exact `committed_handoff_seqs` match and higher `handoff_seq`, and aborting pre-cutover on true dual-authority `EntityId` collisions. It advances `last_applied_tick = T` ONLY when `is_tick_final == true` arrives with zero missing parts, then emits `MergeHandoffMessage::Ack { merge_id, last_applied_tick }` to the retiring Arbiter and `ArbiterControlMessage::MergeReady { merge_id, arbiter_id, last_applied_tick }` to the Mesh Controller.

### Phase 4: Single-Decider Raft Commit Barrier, `SourceFrozen` Proof & `CutoverFrozen` Rollback Safety
Mesh Controller is the **SOLE irrevocable decider** for Merge commit vs abort (persisted in Raft **before** broadcast). Upon receiving `ArbiterControlMessage::MergeReady`, Controller schedules `cutover_tick`, advances `topology_epoch`, and emits `ControllerCommand::CommitMerge` and `MergeHandoffMessage::Commit { merge_id, topology_epoch, cutover_tick }` to retiring and absorbing. **Controller MUST NOT broadcast neighbor `ControllerCommand::UpdateNeighbors` pointing at `merged_bounds` until AFTER Raft-committing `Committed` (sent alongside `FinalizeMerge`).** Retiring↔absorbing `EntityHandoffMessage` transfers pause at `cutover_tick`.

**Mandatory `SourceFrozen` + Final-Delta Barrier, `AwaitingCommitDecision` & `CutoverFrozen`:** Retiring Arbiter completes tick `cutover_tick - 1` and emits all WAL parts through `(tick = cutover_tick - 1, is_tick_final = true)` (`final_wal_seq`), enters **`CutoverFrozen`** (stopping transferred actors, forwarding arriving proposals to `absorbing_arbiter_id` without charging tokens, and retaining its frozen `cutover_tick - 1` state), and **ONLY THEN** emits `ArbiterControlMessage::MergeSourceFrozen { merge_id, topology_epoch, cutover_tick, final_wal_tick, final_wal_seq }`. Retiring Arbiter **MUST NEVER unfreeze on a local timer alone** (`NET-02`). Absorbing Arbiter applies contiguous WAL parts through `(tick = cutover_tick - 1, is_tick_final = true)`, buffers post-cutover arrivals for **retiring** bounds in its bounded `pre_promotion_queue` (`PRE_PROMOTION_BUFFER_CAP = 1024`, overflow rejects explicitly with `ActionFailed` / `RejectReason::QueueFull`), rejects unexpected external `EntityHandoffMessage::Prepare` for staged entities with `EntityHandoffMessage::Abort` (`TopologyChanged`), **continues simulating its own pre-merge entities normally**, runs one last collision check, sends `ArbiterControlMessage::MergePromoted { merge_id, topology_epoch, final_wal_tick, final_wal_seq }`, and waits in **`AwaitingCommitDecision`** (only the retiring cell's staged entities wait for `ControllerCommand::FinalizeMerge`).

Controller waits up to **`SPLIT_CUTOVER_TIMEOUT_TICKS = 600`** (`10s`):
- **Commit path:** ONLY AFTER receiving **BOTH** `ArbiterControlMessage::MergeSourceFrozen` **AND** `ArbiterControlMessage::MergePromoted` with matching `(cutover_tick, final_wal_tick, final_wal_seq)`, Controller Raft-commits `Committed`, sends `ControllerCommand::FinalizeMerge { merge_id, topology_epoch, resume_tick, ownership_epoch }` to **both** Arbiters, and **now** broadcasts `ControllerCommand::UpdateNeighbors` to adjacent cells. Absorbing Arbiter adopts `ownership_epoch`, executes steps 1–5 below, and drains `pre_promotion_queue`; retiring Arbiter drops its frozen copy and runs the `MAX_EVENT_AGE_TICKS` forwarding drain.
- **Abort path (compensating rollback):** Otherwise (timeout, missing `MergeSourceFrozen`, crash, or explicit abort), Controller Raft-commits `Aborted`, allocates **`compensating_epoch` from Raft monotonic `next_topology_epoch`** (NEVER assumed to be `merge_epoch + 1`) restoring pre-merge R-Tree bounds, broadcasts `ControllerCommand::UpdateNeighbors` to adjacent Arbiters, and sends `ControllerCommand::AbortMerge { merge_id, compensating_epoch, reason }` to **both** Arbiters. Retiring unfreezes **ONLY** on `AbortMerge` and broadcasts `DownstreamPayload::TopologyUpdate` to its connected Edge Nodes (Controller never talks directly to Edge Nodes); absorbing discards staged state and deterministically rejects all buffered retiring-cell proposals with `ActionFailed` (`RejectReason::TopologyChanged`, code `12` — retryable routing-fence redirect, NOT a terminal gameplay failure per `NET-01`), without interrupting its own pre-merge entities.

1. **Final Collision & Promotion Gate:** Absorbing Arbiter verifies zero non-handoff `EntityId` collisions and promotes staged state atomically upon `FinalizeMerge`.
2. **Atomic Ghost → Authoritative Promotion (`DET-02`):** For every imported `EntityRecord`, absorbing Arbiter removes any matching local `GhostState2D`, increments `EntityCore.handoff_seq` by `+1`, and inserts the authoritative `EntityRecord` (preserving engine-owned `EntityCore` fields including `archetype_id`, `edge_node_id`, `edge_udp_endpoint`, `session_id`, `last_acked_client_seq`, `logout_fuse_ticks`, and `pinned_data_epoch`) in the **same frame**—never holding both simultaneously.
3. **Projectile & Zone Merging (`T3-03`):** Imported `ProjectileActor` and `ZoneActor` (static and entity-attached) instances deduplicate by `projectile_id` / `zone_id` with zero duplicate simulation.
4. **Deterministic Idempotency Ledger & `EventDedupeRing` Union (`MEM-02`):** Absorbing Arbiter merges all active and deferred `LedgerBucketSnapshot` entries, WAL `ledger_entries` / `saturated_ledger_ticks`, `entity_saturation_latches`, `event_dedupe_entries`, and `completed_handoffs` per [`../engine/spatial-arbiter/idempotency-ledger.md`](../engine/spatial-arbiter/idempotency-ledger.md) §4:
   - Apply the bounded `MAX_FUTURE_SKEW_TICKS` (`15`) future-tick guard: defer buckets/entries with `0 < tick_bucket - current_tick <= 15` in per-tick bounded `deferred_buckets` (preserving `saturated_fail_closed`) until `current_tick >= tick_bucket`, and discard snapshots where `current_tick - bucket.tick_bucket >= MAX_EVENT_AGE_TICKS`.
   - Map to local slot `idx = bucket.tick_bucket % MAX_EVENT_AGE_TICKS` (immune to array phase drift).
   - Insert each key (preserving `outcome_code: u16`) in ascending order (`DET-02`): check duplicate **before** capacity (`Duplicate` never trips overflow).
   - **Fail-Closed Overflow Latch:** If inserting an unseen key exceeds `idempotency_bucket_capacity`, OR if `bucket.saturated_fail_closed == true`, the absorbing Arbiter MUST latch **`saturated_fail_closed = true`** on its target bucket and increment `merge_overflow_drop_count`. Imported `entity_saturation_latches` merge by taking `max(existing_expiry, imported.expires_at_tick)`.
5. **Session Sync & Redirect:** Absorbing Arbiter emits `ArbiterControlMessage::UpdateSessionOwner` (carrying incremented `handoff_seq` and `topology_epoch`) for transferred sessions and uses preserved `EntityCore.edge_udp_endpoint` immediately. Upon `FinalizeMerge`, retiring Arbiter broadcasts `DownstreamPayload::TopologyUpdate { source_arbiter_id, target_entity_id: None, redirect_arbiter_id: Some(absorbing_arbiter_id), topology_epoch, handoff_seq: 0, ... }` to connected Edge Proxies (`../engine/edge-node/proxy-actor.md`), drops its frozen rollback copy, and enters forwarding-only drain for `MAX_EVENT_AGE_TICKS`.

---

## 3. Drain, `AbortMerge` Rollback & Warm-Pool Recycle

1. **Drain & Recycle:** For `MAX_EVENT_AGE_TICKS` after `FinalizeMerge`, retiring Arbiter forwards late `ActionProposal` / `MeshInternalEvent` packets to `absorbing_arbiter_id` and serves routing deltas to lagging Edge Nodes. Once both inboxes drain past the window, Controller issues `ControllerCommand::DrainAndShutdown` and returns the retiring Arbiter to the warm pool (`../engine/mesh-controller/warm-pool.md`).
2. **`AbortMerge` Rollback:** If `Prepare`/`WalDelta` times out past `SPLIT_CUTOVER_TIMEOUT_TICKS = 600`, `MergeSourceFrozen` never arrives, a true non-handoff `EntityId` collision occurs, or absorbing promotion fails prior to Raft-committed `Committed`, Controller Raft-commits `Aborted`, allocates `compensating_epoch` from monotonic `next_topology_epoch` restoring pre-merge bounds, broadcasts `UpdateNeighbors` to adjacent Arbiters, and sends `ControllerCommand::AbortMerge { merge_id, compensating_epoch, reason }`. Absorbing discards staged state and rejects every buffered retiring-cell proposal in `pre_promotion_queue` with `ActionFailed` (`RejectReason::TopologyChanged`, code `12`, retryable redirect per `NET-01`); retiring unfreezes **ONLY** upon `AbortMerge`, broadcasts `TopologyUpdate` to its Edge Nodes, and both cells retain pre-merge bounds (`NET-02`).

---

## 4. Zone-Actor Merge Continuity (`T3-03` Resolution)

Attached `ZoneActor`s (`attached_entity == Some(id)`) transfer atomically with their owning entity inside `MergeSnapshot.zones` and `MergeWalDelta.zone_updates`; static `ZoneActor`s (`attached_entity == None`, both `local_clipped_only == false` and `local_clipped_only == true`) transfer strictly to `absorbing_arbiter_id` in the same ascending merge pass and deduplicate by `zone_id` so they continue pulsing without duplication.
