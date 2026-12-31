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
   - `ledger_buckets: vec<LedgerBucketSnapshot>` (`max_len: 64`) with absolute `tick_bucket: u64`, sorted `entries`, and `saturated_fail_closed: bool`.
   - `entity_saturation_latches: vec<EntitySaturationLatch>` (`max_len: 4096`) preserving active per-entity fail-closed latches.
2. Retiring Arbiter sends `MergeHandoffMessage::Prepare { snapshot: MergeSnapshot }` over `absorbing_tcp_endpoint` (or fragments the canonical binary snapshot into UDP-safe `MergeHandoffMessage::SnapshotChunk` frames with `chunk_bytes` `max_len: 32768` over RUDP).

### Phase 3: Continuous Lossless WAL Catch-Up (`MergeWalDelta` / `WalDeltaChunk`)
1. For each tick `T > snapshot_tick` up to and including `cutover_tick - 1`, retiring Arbiter streams one or more ordered `MergeHandoffMessage::WalDelta(MergeWalDelta)` parts over `absorbing_tcp_endpoint` (or fragments large parts over RUDP via UDP-safe `MergeHandoffMessage::WalDeltaChunk(SnapshotChunk)` with `chunk_bytes <= 32768` bytes):
   - `{ merge_id, topology_epoch, tick: T, seq_in_tick, is_tick_final, tick_seed, entity_updates, removed_entities, projectile_updates, removed_projectiles, zone_updates, removed_zones, pending_global_events, ledger_entries, saturated_ledger_ticks, entity_saturation_latches }`
   - Any tick exceeding per-part vector caps (`1024/1024/128/1024`) emits contiguous ascending parts (`seq_in_tick = 0, 1, ...`) ending with `is_tick_final = true`.
2. Absorbing Arbiter stages and applies WAL parts in strict ascending `(tick, seq_in_tick)` order (`DET-03`), advancing `last_applied_tick = T` ONLY when `is_tick_final == true` arrives with zero missing parts, then emits `MergeHandoffMessage::Ack { merge_id, last_applied_tick }` to the retiring Arbiter and `ArbiterControlMessage::MergeReady { merge_id, arbiter_id, last_applied_tick }` to the Mesh Controller.

### Phase 4: Atomic Fenced `Commit` at `cutover_tick`
Upon receiving `ArbiterControlMessage::MergeReady`, the Mesh Controller schedules `cutover_tick`, advances `topology_epoch`, emits `ControllerCommand::CommitMerge`, `MergeHandoffMessage::Commit { merge_id, topology_epoch, cutover_tick }`, and broadcasts `ControllerCommand::UpdateNeighbors` to adjacent cells.

**Mandatory Final-Delta Cutover Fence:** Retiring Arbiter completes tick `cutover_tick - 1` and emits all WAL parts through `(tick = cutover_tick - 1, is_tick_final = true)` before ceasing authoritative simulation at `cutover_tick`. Absorbing Arbiter promotes staged state ONLY when **both** `current_tick >= cutover_tick` **and** `last_applied_tick == cutover_tick - 1` (if the final WAL part is still in flight at `cutover_tick`, absorbing Arbiter buffers arriving proposals for retiring bounds in `next_tick_stale_buffer` for up to `MAX_EVENT_AGE_TICKS`, else triggers `MergeHandoffMessage::Abort`):

1. **Entity Collision Check:** Absorbing Arbiter verifies no `EntityId` in the staged snapshot already exists in its authoritative `entities` map. Any duplicate `EntityId` is a protocol fault that MUST trigger `MergeHandoffMessage::Abort` (`NET-02`).
2. **Atomic Ghost → Authoritative Promotion (`DET-02`):** For every imported `EntityRecord`, absorbing Arbiter removes any matching local `GhostState2D` and inserts the authoritative `EntityRecord` (preserving engine-owned `EntityCore` fields including `edge_node_id`, `session_id`, `last_acked_client_seq`, `handoff_seq`, and `logout_fuse_ticks`) in the **same frame**—never holding both simultaneously.
3. **Projectile Deduplication:** Imported `ProjectileActor` instances deduplicate by `projectile_id`; no duplicate simulation occurs.
4. **Deterministic Idempotency Ledger Union (`MEM-02`):** Absorbing Arbiter merges each `LedgerBucketSnapshot`, WAL `ledger_entries` / `saturated_ledger_ticks`, and `entity_saturation_latches` per [`../engine/spatial-arbiter/idempotency-ledger.md`](../engine/spatial-arbiter/idempotency-ledger.md) §4:
   - Apply the bounded `MAX_FUTURE_SKEW_TICKS` (`15`) future-tick guard: defer buckets/entries with `0 < tick_bucket - current_tick <= 15` in per-tick bounded `deferred_buckets` (preserving `saturated_fail_closed`) until `current_tick >= tick_bucket`, and discard snapshots where `current_tick - bucket.tick_bucket >= MAX_EVENT_AGE_TICKS`.
   - Map to local slot `idx = bucket.tick_bucket % MAX_EVENT_AGE_TICKS` (immune to array phase drift).
   - Insert each key in ascending order (`DET-02`): check duplicate **before** capacity (`Duplicate` never trips overflow).
   - **Fail-Closed Overflow Latch:** If inserting an unseen key exceeds `idempotency_bucket_capacity`, OR if `bucket.saturated_fail_closed == true`, the absorbing Arbiter MUST latch **`saturated_fail_closed = true`** on its target bucket and increment `merge_overflow_drop_count`. Imported `entity_saturation_latches` merge by taking `max(existing_expiry, imported.expires_at_tick)`.
5. **Retiring Arbiter Redirect & Drain:** Retiring Arbiter broadcasts a final cell-wide `DownstreamPayload::TopologyUpdate { target_entity_id: None, redirect_arbiter_id: Some(absorbing_arbiter_id), topology_epoch, ... }` to all connected Edge Proxy Actors (`../engine/edge-node/proxy-actor.md`), then enters forwarding-only drain for `MAX_EVENT_AGE_TICKS`.

---

## 3. Drain, `Abort` Rollback & Warm-Pool Recycle

1. **Drain & Recycle:** For `MAX_EVENT_AGE_TICKS` after `cutover_tick`, retiring Arbiter forwards late `ActionProposal` / `MeshInternalEvent` packets to `absorbing_arbiter_id` and serves routing deltas to lagging Edge Nodes. Once both inboxes drain past the window, Controller issues `ControllerCommand::FinalizeMerge` followed by `ControllerCommand::DrainAndShutdown` and returns the retiring Arbiter to the warm pool (`../engine/mesh-controller/warm-pool.md`).
2. **`Abort` Rollback:** If `Prepare`/`WalDelta` times out, `EntityId` collision occurs, or `retiring_arbiter_id` fails before `cutover_tick`, `MergeHandoffMessage::Abort { merge_id, reason }` discards all staged state on `absorbing_arbiter_id`; both cells retain pre-merge bounds (or crash recovery handles a dead retiring cell via `arbiter-crash.md`).

---

## 4. Open Zone-Actor Gap

`GAP(T3-03)`: Static overlapping and entity-attached `ZoneActor` handoff/pulse rules across cell boundaries remain open in [`spec/gaps/T3-03-zone-actor-handoff.md`](../gaps/T3-03-zone-actor-handoff.md).
