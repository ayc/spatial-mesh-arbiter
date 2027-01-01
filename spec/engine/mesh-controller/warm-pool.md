# Standby Arbiter Warm Pool Lifecycle

- **Status:** Normative
- **Invariants:** `MEM-01`, `NET-02`, `NET-04`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`ControllerCommand::AssignJurisdiction` / `ControllerCommand::DrainAndShutdown` / `ArbiterHeartbeat`](../../schemas/engine/envelopes.yaml), [`Rect`](../../schemas/engine/primitives.yaml)
- **Related Specs:** [`rtree-topology.md`](rtree-topology.md), [`split-merge.md`](split-merge.md), [`../../protocols/split.md`](../../protocols/split.md), [`../../protocols/merge.md`](../../protocols/merge.md), [`../../protocols/arbiter-crash.md`](../../protocols/arbiter-crash.md)

---

## 1. Purpose

On-demand container/VM cold starts take seconds to tens of seconds—far too slow for sub-second R-Tree splits or rapid crash replacement. The Mesh Controller therefore maintains a **Warm Pool** of pre-booted, idle Spatial Arbiter processes registered and ready to receive a cell assignment immediately.

---

## 2. Arbiter Lifecycle States

Each registered Arbiter ID resides in exactly one Controller-tracked state:

| State | Meaning | Receives Simulation Traffic? |
| :--- | :--- | :--- |
| **`Ready`** | Booted, TCP control channel open, empty state, waiting in Warm Pool. | No. |
| **`Allocated`** | Owns an active R-Tree `Rect` (or is booting as a shadow child inside an active split). | Yes (after jurisdiction assignment / split cutover). |
| **`Draining`** | Received `ControllerCommand::DrainAndShutdown`; forwarding or flushing remaining in-flight traffic prior to recycling or termination. | Drain-forwarding only. |
| **`Dead`** | Failed heartbeat liveness threshold; removed from topology per [`ADR-0005`](../../decisions/0005-v1-arbiter-crash-model.md). | No. |

### 2.1 Registration Handshake (`-> Ready`)

1. An idle Arbiter process boots, loads the active baseline assets (matching `current_data_epoch` and current `auth_epoch`), and binds its UDP and TCP endpoints.
2. It opens a framed TCP control connection to the Mesh Controller ([`ADR-0006`](../../decisions/0006-transport-and-spec-versioning.md)) and sends `ArbiterControlMessage::RegisterArbiter { arbiter_id, udp_endpoint, tcp_endpoint, data_epoch, sent_monotonic_ms }` (`WireMessageType::ARBITER_CONTROL_MESSAGE`) advertising its routable endpoints and suspend-aware host-monotonic send timestamp.
3. The Controller validates/assigns a unique `arbiter_id: u32` strictly satisfying **`1 <= arbiter_id < (1 << 31)`** (never reused while any prior session or Ghost reference may exist, guaranteeing zero transient `EntityId` collisions per [`primitives.yaml`](../../schemas/engine/primitives.yaml)) and appends it to the **`Ready`** Warm Pool.

---

## 3. Sub-Second Allocation (Splits & Crash Recovery)

When [`split-merge.md`](split-merge.md) requests a child Arbiter for `BeginSplit`, or [`rtree-topology.md`](rtree-topology.md) replaces a crashed Arbiter:

1. Pop one `arbiter_id` from the `Ready` pool in deterministic FIFO order (or lowest `arbiter_id` for reproducible tests).
2. Transition its registry state from `Ready` to `Allocated`.
3. Deliver current `auth_epoch` key material (`RotateAuthKey` if needed), `LiveConfig` (`UpdateLiveConfig`), and initial `DataEpochManifest` (`PrepareDataEpoch` if behind `current_data_epoch`).
4. For splits, issue `ControllerCommand::BeginSplit` to the parent naming `child_arbiter_id` and `child_tcp_endpoint` ([`../../protocols/split.md`](../../protocols/split.md)). For empty-region assignment or crash replacement, send `ControllerCommand::AssignJurisdiction { cell_id, topology_epoch, ownership_epoch, grant_seq, acked_sent_monotonic_ms, start_tick, bounds, neighbors }` directly (echoing `RegisterArbiter.sent_monotonic_ms` and advancing `grant_seq`) so the fresh Arbiter validates grant freshness and bootstraps `current_tick = start_tick` and `last_acked_sent_monotonic_ms = acked_sent_monotonic_ms` before starting metronome pacing ([`../spatial-arbiter/metronome.md`](../spatial-arbiter/metronome.md) §4.0).
5. **Latency target:** Allocation completes purely via in-memory Controller state transition and local TCP commands (**sub-second**, zero scheduler cold-start delay).

---

## 4. Watermark Replenishment & Conservation Mode

The Controller evaluates pool inventory on every heartbeat cycle (~1 Hz) against three deployment-configured watermarks:

| Parameter | Typical Default | Controller Action |
| :--- | ---: | :--- |
| `warm_pool_target_size` | `25` | Steady-state pool count; stop requesting new capacity once reached. |
| `warm_pool_low_watermark` | `10` | Request `target_size - current_ready_count` additional standby processes from the infrastructure capacity provider. |
| `warm_pool_critical_watermark` | `3` | Enter **conservation mode** until pool recovers above `warm_pool_low_watermark`. |

### 4.1 Conservation Mode Rules

While `ready_count <= warm_pool_critical_watermark`:

1. **Raise split threshold:** Temporarily multiply the split entity threshold (default `1.5x`) so cells tolerate higher load via [Kinematic Dilation](../spatial-arbiter/kinematic-dilation.md) instead of draining remaining standby nodes.
2. **Favor merges:** Lower merge hysteresis thresholds slightly to reclaim underpopulated Arbiters sooner.
3. **Emit alert:** Fire a `WarmPoolCritical` operational metric/alert.

### 4.2 Pool Exhaustion (`ready_count == 0`)

- All new splits are **refused** deterministically. Overloaded cells remain online at 60Hz using Kinematic Dilation until capacity returns.
- Emit `EmergencyPoolExhausted` (highest infrastructure alert severity) and continue requesting capacity on every heartbeat cycle.
- Crash recovery falls back to expanding surviving neighbors' `Rect` bounds via `AssignJurisdiction` rather than stalling recovery on an empty pool.

---

## 5. Graceful `DrainAndShutdown` & Recycling

When an Arbiter retires after a merge ([`../../protocols/merge.md`](../../protocols/merge.md)) or fleet scale-down:

1. The Controller transitions the node to `Draining` and issues `ControllerCommand::DrainAndShutdown { reason }` over TCP (`reason` distinguishes `0 = recycle_to_pool`, `1 = scale_down_terminate`, or deployment-defined maintenance codes).
2. The Arbiter stops accepting new authoritative ownership, forwards any residual packets arriving within the `MAX_EVENT_AGE_TICKS` drain window to the absorbing Arbiter (when retiring from a merge), and flushes its bounded off-loop `HardEventRecord` publisher queue.
3. **Recycling (`recycle_to_pool`):** The Arbiter wipes all simulation state (entities, projectiles, zones, Ghosts, idempotency ledger buckets, `completed_handoffs`, stale buffer, token buckets), keeps its transient allocator `local_seq` strictly monotonic across process lifetime (never resetting `local_seq` to `0` on recycle, preventing ABA transient ID collisions if recycled), resets `current_tick` synchronization state upon next fresh `AssignJurisdiction` grant, confirms clean state to the Controller, and re-enters `Ready`. Controller MUST retain `merged_successor[retired_arbiter_id] -> (absorbing_arbiter_id, merged_at_tick)` for at least `COMPLETED_HANDOFF_CACHE_TTL_TICKS` (`3600` ticks) and transitively route `HandoffStatusQuery` to the live successor — **never** probing a recycled warm-pool Arbiter (returning `HandoffPeerStatus::ReceiverDead` if crashed or recycled without a successor).
4. **Termination (`scale_down_terminate`):** The Arbiter closes sockets cleanly after flush completion and exits with status `0`.
5. **Eviction protection:** Only the Mesh Controller may retire an `Allocated` Arbiter. Orchestrator autoscalers MUST NOT evict `Allocated` processes directly.

---

## 6. Required Observability Metrics

- `warm_pool_ready_count` (gauge)
- `warm_pool_allocated_count` (gauge)
- `warm_pool_draining_count` (gauge)
- `warm_pool_exhausted_total` (counter)
- `warm_pool_allocation_latency_ms` (histogram)
- `warm_pool_conservation_mode` (gauge `0`/`1`)
