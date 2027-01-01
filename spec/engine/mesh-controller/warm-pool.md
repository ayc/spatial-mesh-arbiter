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

### 2.1 Registration Handshake (`-> Ready`) & Unified 1 Hz Heartbeats

1. An idle Arbiter process boots, loads the active baseline assets (matching `current_data_epoch` and current `auth_epoch`), and binds its UDP and TCP endpoints.
2. It opens a framed TCP control connection to the Mesh Controller ([`ADR-0006`](../../decisions/0006-transport-and-spec-versioning.md)) and sends `ArbiterControlMessage::RegisterArbiter { arbiter_id: 0, udp_endpoint, tcp_endpoint, data_epoch, sent_monotonic_ms }` (`WireMessageType::ARBITER_CONTROL_MESSAGE`) advertising its routable endpoints and suspend-aware host-monotonic send timestamp.
3. The Controller mints a **globally monotonic, never-reused** `arbiter_id: u32` strictly satisfying **`1 <= arbiter_id < (1 << 31)`** (operational exhaustion alert at `2^30`) from its PostgreSQL **`meta.id_leases`** block (shared across Blue/Green stacks; `cell_id`, `edge_node_id`, and `ai_node_id` use the same `meta.id_leases` allocator), replies with **`ControllerCommand::RegisterArbiterAck { arbiter_id, stack_id, acked_sent_monotonic_ms }`**, and appends it to the **`Ready`** Warm Pool. **Leader failover rule:** any newly elected Raft leader MUST discard any unused in-memory remainder of the previous leader's leased ID block and lease a fresh block from `meta.id_leases` (guaranteeing never-reuse across leader failover!). On failover, in-progress `AssignCommitted` entries are re-driven idempotently per [`split-merge.md`](split-merge.md) §4.3.
4. **Unified 1 Hz `Heartbeat`:** `Ready`, `Shadow`, and `Active` Arbiters all emit the exact same 1 Hz `ArbiterHeartbeat` frame carrying `sent_monotonic_ms`. Controller tracks `last_hb_arrival_ms` and replies `HeartbeatAck` for all three states.

---

## 3. Sub-Second Allocation (Splits & Crash Recovery)

When [`split-merge.md`](split-merge.md) requests a child Arbiter for `BeginSplit`, or [`rtree-topology.md`](rtree-topology.md) replaces a crashed Arbiter:

1. Pop one `arbiter_id` from the `Ready` pool in deterministic FIFO order (or lowest `arbiter_id` for reproducible tests).
2. Transition its registry state from `Ready` to `Allocated` (or `Shadow` during split prep).
3. Deliver current `auth_epoch` key material (`RotateAuthKey` if needed), `LiveConfig` (`UpdateLiveConfig`), and initial `DataEpochManifest` (`PrepareDataEpoch` if behind `current_data_epoch`).
4. **Pre-commit freshness check (`CONTROLLER_GRANT_FRESHNESS_MS = 2000`):** Before Raft-committing `AssignJurisdiction` (empty-region assignment or crash replacement), `FinalizeSplit`, or `MergeCommitted`, Controller verifies `now - target_last_hb_arrival_ms <= CONTROLLER_GRANT_FRESHNESS_MS` (`2000` ms) — aborting pre-commit if stale — and resets the target Arbiter's 12s reassignment deadline **only** on new ownership grants (`AssignJurisdiction` and `FinalizeSplit`, not `MergeCommitted`). For splits, issue `ControllerCommand::BeginSplit` to the parent naming `child_arbiter_id` and `child_tcp_endpoint` ([`../../protocols/split.md`](../../protocols/split.md)). For empty-region assignment or crash replacement, send `ControllerCommand::AssignJurisdiction { cell_id, topology_epoch, ownership_epoch, grant_seq, acked_sent_monotonic_ms, start_tick, bounds, neighbors }` directly (echoing the `Ready` Arbiter's latest unified 1 Hz `ArbiterHeartbeat.sent_monotonic_ms`, or `RegisterArbiter.sent_monotonic_ms` if assigned immediately, and advancing `grant_seq`; `acked_sent_monotonic_ms`/`grant_seq` apply only to `AssignJurisdiction`/`FinalizeSplit`, not `FinalizeMerge`) so the fresh Arbiter validates grant freshness and bootstraps `current_tick = start_tick` and `last_acked_sent_monotonic_ms = acked_sent_monotonic_ms` before starting metronome pacing ([`../spatial-arbiter/metronome.md`](../spatial-arbiter/metronome.md) §4.0).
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
- **No neighbor expansion (`ADR-0007`):** On crash recovery when `ready_count == 0`, the Controller marks the lost cell **`Unassigned`** until a `Ready` Arbiter registers rather than expanding surviving neighbors' `Rect` bounds via `AssignJurisdiction`.

---

## 5. Graceful `DrainAndShutdown` & Retirement (Never Reuse `arbiter_id`)

When an Arbiter retires after a merge ([`../../protocols/merge.md`](../../protocols/merge.md)) or fleet scale-down:

1. The Controller transitions the node to `Draining` and issues `ControllerCommand::DrainAndShutdown { reason }` over TCP (`reason` distinguishes `0 = drain_and_exit_reregister`, `1 = scale_down_terminate`, or deployment-defined maintenance codes).
2. The Arbiter stops accepting new authoritative ownership, forwards only residual intra-mesh RUDP packets (`OpaqueRelay`, `ActionProposal`, `GhostUpdate`, handoffs) arriving within the `MAX_EVENT_AGE_TICKS` drain window to the absorbing Arbiter (when retiring from a merge), and flushes its bounded off-loop `HardEventRecord` publisher queue. Meta-only TCP frames (`SpawnEntity` / `GameMetaCommand`) are **never** forwarded over RUDP or Arbiter-to-Arbiter links: the draining Arbiter replies `SpawnEntityResult(EpochMismatch)` or refuses `GameMetaCommand` without inserting into `EventDedupeRing`, so Meta's durable outbox refreshes the R-Tree and re-dispatches the same `event_id` directly to the absorbing Arbiter over mTLS TCP ([`../../protocols/merge.md`](../../protocols/merge.md) §2.2).
3. **State wipe & fresh-ID re-registration:** Because `arbiter_id` values are **globally monotonic and never reused** (`ADR-0007` §2.2), a retiring or fail-stop fenced Arbiter wipes all simulation state, closes RUDP/Edge sockets, revokes its Event Bus producer handle, and re-registers via `RegisterArbiter { arbiter_id: 0, ... }` to obtain a **brand-new** `arbiter_id` from `RegisterArbiterAck` (making `merged_successor[retired_arbiter_id]` permanently ABA-free!). Controller retains `merged_successor[retired_arbiter_id] -> (absorbing_arbiter_id, merged_at_tick)` for at least `COMPLETED_HANDOFF_CACHE_TTL_TICKS + COMPLETED_HANDOFF_CACHE_SKEW_GUARD_TICKS` (`1230` ticks) and transitively routes `HandoffStatusQuery` to the live successor (returning `HandoffPeerStatus::ReceiverDead` if crashed or retired without a successor).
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
