# Global Event Spatial Escalation & Dilation Semantics

- **Status:** Normative (Resolves `T3-08`)
- **Invariants:** `DET-01`, `DET-02`, `DET-03`, `DET-04`, `NET-01`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`GlobalEventRequest`](../../schemas/engine/entity_core.yaml), [`GlobalEventEnvelope` / `ControllerCommand::ExecuteGlobalEvent` / `DownstreamPayload::DilationTelemetry`](../../schemas/engine/envelopes.yaml), [`CollisionGeometry` / `Vec2F`](../../schemas/engine/primitives.yaml)
- **Related Specs:** [`rtree-topology.md`](rtree-topology.md), [`split-merge.md`](split-merge.md), [`../spatial-arbiter/tick-loop.md`](../spatial-arbiter/tick-loop.md), [`../spatial-arbiter/kinematic-dilation.md`](../spatial-arbiter/kinematic-dilation.md), [`../game-plugin/interface.md`](../game-plugin/interface.md)

---

## 1. Purpose

Standard local actions cross at most one neighbor boundary (`TTL=1`). Wide-area events whose `CollisionGeometry` spans beyond local border strips cannot be broadcast peer-to-peer without risking routing storms across the mesh. Instead, the originating Arbiter escalates a game-blind `GlobalEventRequest` to the Mesh Controller, which queries its authoritative R-Tree and fans out a scheduled `ControllerCommand::ExecuteGlobalEvent` (`GlobalEventEnvelope`) to every intersecting Arbiter for synchronized execution at a deterministic future tick.

The engine never inspects `GlobalEventRequest.payload` or `GlobalEventEnvelope.payload` (`BOUND-01`); all domain semantics execute inside the linked game template's `on_global_event` callback.

---

## 2. Escalation & Fan-Out Pipeline

### 2.1 Arbiter Escalation (`GlobalEventRequest`)

When a pure game callback returns entries in `ActionOutcome.global_event_requests` ([`../game-plugin/interface.md`](../game-plugin/interface.md)):

1. Each `GlobalEventRequest` carries `event_id: uuid`, `center: Vec2F`, `collision: CollisionGeometry`, `lead_time_ticks: u32`, `data_epoch: u32`, `instance_id: u32` (`0` = main world; `ADR-0008` `P-56`), and opaque `payload: bytes` (`max_len: 4096`).
2. **Controller unreachable (fail-closed):** If the TCP control link to the Mesh Controller is offline or times out, the Arbiter MUST NOT detonate partially or broadcast peer-to-peer. It emits `DownstreamPayload::ActionFailed` so the proposing caller can roll back cleanly (`NET-01`).
3. Otherwise, the Arbiter forwards the request asynchronously over TCP outside the pure 60Hz `tick()` loop (`NO-IO-01`).

### 2.2 Controller R-Tree Query & Scheduling

Upon receiving a `GlobalEventRequest`:

1. **Deduplication:** Ignore duplicate `event_id` values already scheduled or completed within the controller's retention window.
2. **Target intersection:** Query the authoritative [R-Tree](rtree-topology.md) for every active Arbiter whose `Rect` intersects `(center, collision)`. Sort matching `arbiter_id` values in **strictly ascending order** (`DET-02`).
3. **Deterministic tick scheduling:** Compute:

```text
execute_at_tick = controller_shard_tick + max(request.lead_time_ticks, MIN_GLOBAL_EVENT_LEAD_TICKS)
```

   where `MIN_GLOBAL_EVENT_LEAD_TICKS` covers intra-datacenter TCP transit plus margin (default `>= 6` ticks = 100ms at 60Hz).
4. **Fan-out:** Construct one `GlobalEventEnvelope` (`event_id`, `execute_at_tick`, `center`, `collision`, `data_epoch`, `payload`) and send `ControllerCommand::ExecuteGlobalEvent { event }` over TCP to every intersecting Arbiter.

### 2.3 Arbiter Execution (Step 9 of `tick()`)

When an Arbiter drains `ControllerCommand::ExecuteGlobalEvent` in Step 2 of [`tick-loop.md`](../spatial-arbiter/tick-loop.md), it stores the envelope in `pending_global_events` keyed by `event_id` (suppressing duplicates).

During Step 9 of every tick, the Arbiter iterates `pending_global_events` in **strictly ascending `event_id` order** (`DET-02`):

1. **Tick check:** Evaluate when `current_tick >= event.execute_at_tick`. Exact equality (`==`) is the steady-state path; `>=` guarantees delivery if a severe network stall delayed TCP past `execute_at_tick`.
2. **Epoch pinning (`data_epoch`):** Resolve the immutable asset handle for `event.data_epoch`:
   - If `event.data_epoch == current_data_epoch`: execute using the active epoch bundle.
   - If `event.data_epoch > current_data_epoch`: attempt non-blocking activation of the staged epoch from [`data-epoch.md`](data-epoch.md); if not yet ready and `u64_sub_sat(current_tick, event.execute_at_tick) < MAX_EVENT_AGE_TICKS`, keep queued and retry next tick; if overdue past `MAX_EVENT_AGE_TICKS`, remove from `pending_global_events` and emit `global_event_epoch_expired` telemetry so the queue can never wedge permanently.
   - If `event.data_epoch < current_data_epoch`: execute under **any retained pinned epoch handle** in the bounded `MAX_RETAINED_DATA_EPOCHS = 4` ref-counted table ([`data-epoch.md`](data-epoch.md) §5, covering non-consecutive epoch jumps and older retained epochs, not only `current_data_epoch - 1`); if `event.data_epoch` is absent from the retained table, deterministically expire and remove it from `pending_global_events` with a warning metric (never invoke `on_global_event` under the wrong `data_epoch` and never retain an unexecutable event forever).
3. **Entity selection:** Collect all locally owned entities with `core.is_active == true`, **matching `core.instance_id == event.instance_id`** (`ADR-0008` `P-56`), and position satisfying `CollisionGeometry` overlap ([`../spatial-arbiter/kinematics-collision.md`](../spatial-arbiter/kinematics-collision.md) §5) with `tolerance = 0` (plus `core.radius` when applicable), ordered strictly by **ascending `EntityId`** (`DET-02`).
4. **Chunked pure callback (`DET-02`):** Partition `affected_entities` into deterministic contiguous ascending chunks of at most **`256` entities** (`max_len` of `ActionOutcome.entity_mutations` and `ActionOutcome.hard_events`, `MEM-01`), computing `total_chunks = max(1, ceil_div(len(affected_entities), 256))`. Invoke `on_global_event(ctx, event, chunk, chunk_index, total_chunks, world, recorded_rng)` ([`../game-plugin/interface.md`](../game-plugin/interface.md)) for `chunk_index = 0..total_chunks - 1` (always invoking `chunk_index = 0` once even when `len(affected_entities) == 0`, so persistent `spawn_zones` creation runs reliably inside empty cells), and apply each returned `ActionOutcome` in ascending `EntityId` order before advancing to the next chunk.
5. **Removal:** Remove `event_id` from `pending_global_events` after firing so it executes at most once per Arbiter.

### 2.4 Split & Merge Continuity

- During a split or merge, unexecuted `pending_global_events` entries whose `CollisionGeometry` intersects the transferred `Rect` MUST transfer to the new owning Arbiter alongside entities and projectiles so scheduled events are never silently lost.
- Deduplication by `event_id` ensures overlapping transition windows cannot double-fire.

---

## 3. Interaction with Kinematic Dilation (Resolves `T3-08`)

This specification permanently resolves `T3-08` (Global Events, Cell Splitting & Telemetry Under Kinematic Dilation) by locking four normative rules:

1. **No frame skipping / full 60Hz execution (`DET-04`):** Every Arbiter executes every phase of its 60Hz tick regardless of `dilation_factor`. Kinematic Dilation scales only entity subjective time (`effective_time`), never the engine tick rate. Consequently, there is no dilation override, wake-up hack, or priority interrupt mechanism needed for scheduled events.
2. **Exact `execute_at_tick` execution:** A `GlobalEventEnvelope` executes on the exact tick `current_tick == execute_at_tick` (with `>=` emergency fallback solely for delayed TCP delivery), completely unaffected by whether `dilation_factor` is `1.0` or `0.2`.
3. **No sub-`min_cell_size` splits during sustained dilation:** Sustained low `dilation_factor` MUST NEVER cause the Mesh Controller to relax or bypass the `min_cell_size` floor defined in [`split-merge.md`](split-merge.md) §2. If a cell is at `min_cell_size` and dilated, the topology stays intact and Kinematic Dilation remains the sole overload containment mechanism.
4. **Mandatory `DilationTelemetry` emission:** Arbiters MUST emit `DownstreamPayload::DilationTelemetry { dilation_factor, entity_count }` ([`envelopes.yaml`](../../schemas/engine/envelopes.yaml)) to connected Edge Nodes whenever `dilation_factor` changes (or on periodic heartbeat cadence, e.g., every `keyframe_interval_ticks`) so clients and operators observe real-time cell dilation accurately.
