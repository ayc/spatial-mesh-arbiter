# Spatial Arbiter 60Hz Tick Loop

- **Status:** Normative
- **Invariants:** `DET-01`, `DET-02`, `DET-03`, `DET-04`, `NO-IO-01`, `NO-IO-02`, `MEM-01`, `MEM-02`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`engine.primitives`](../../schemas/engine/primitives.yaml), [`engine.config`](../../schemas/engine/config.yaml), [`engine.entity_core`](../../schemas/engine/entity_core.yaml), [`engine.envelopes`](../../schemas/engine/envelopes.yaml)
- **Golden Vectors:** [`conformance/vectors/movement_drain_ordering.json`](../../../conformance/vectors/movement_drain_ordering.json), [`conformance/vectors/dilation_curve.json`](../../../conformance/vectors/dilation_curve.json), [`conformance/vectors/idempotency_ledger.json`](../../../conformance/vectors/idempotency_ledger.json)
- **Related Specs:** [`kinematic-dilation.md`](kinematic-dilation.md), [`idempotency-ledger.md`](idempotency-ledger.md), [`ingress-and-buckets.md`](ingress-and-buckets.md), [`kinematics-collision.md`](kinematics-collision.md), [`ghosts.md`](ghosts.md), [`projectiles.md`](projectiles.md), [`interest-management.md`](interest-management.md), [`metronome.md`](metronome.md), [`npc-runtime.md`](npc-runtime.md)

---

## 1. Execution Model & Purity Contract

A Spatial Arbiter is a single-writer, lock-free actor driving a fixed **60Hz** simulation clock (`FRAME_BUDGET_US = 16666`).

1. **Every tick executes (`DET-04`):** `current_tick` increments monotonically by `1` per cycle. Every phase in §2 runs to completion on every tick; the engine never skips ticks, drops simulation phases, or halves frame cadence under overload. When density exceeds `DilationConfig.safe_entity_threshold`, [Kinematic Dilation](kinematic-dilation.md) scales entity time (`effective_time`), not the 60Hz loop.
2. **Pure transition (`DET-03`, `NO-IO-01`, `NO-IO-02`):** Between tick entry and tick commit, `tick()` operates solely on Arbiter-owned state and explicit pre-enqueued inputs (including pre-recorded RNG tokens and IDs for replay). It MUST NOT perform blocking I/O, query wall clocks, draw ambient OS entropy, or acquire shared locks.
3. **Ascending key order (`DET-02`):** Every phase iterating authoritative collections (entities, projectiles, zones, pending global events, queued mutations, and NPC decisions) MUST traverse keys in strictly ascending order.
4. **Fixed-point arithmetic (`DET-01`):** All fractional values use `q32_32` operators defined in [`spec/invariants.md`](../../invariants.md) §6 per [`ADR-0001`](../../decisions/0001-deterministic-fixed-point-math.md).

---

## 2. Canonical Tick Pipeline

Each call to `tick()` executes the following ordered phases:

| Step | Phase | Subsystem | Ordering & Determinism Rule |
| ---: | :--- | :--- | :--- |
| **0** | Advance tick, host-monotonic lease, SPSC epoch swap & rotate ledgers | [`idempotency-ledger.md`](idempotency-ledger.md), [`../mesh-controller/data-epoch.md`](../mesh-controller/data-epoch.md) | `current_tick += 1`; enforce `SelfFenced` if recorded `host_monotonic_ms >= lease_expires_monotonic_ms` (stops simulation, emits zero deltas/hard events/handoffs, rejects ingress); non-blocking SPSC drain to swap active `data_epoch` and opportunistically re-pin idle entities (`pinned_data_epoch = active_data_epoch`); clear bucket `current_tick % MAX_EVENT_AGE_TICKS` (resetting `saturated_fail_closed`) and evict expired `EventDedupeRing` / `CompletedHandoffEntry` entries. |
| **1** | Drain staged epoch metadata & housekeeping | [`../mesh-controller/data-epoch.md`](../mesh-controller/data-epoch.md) | Release zero-refcount retired epoch handles off-tick and synchronize `retained_data_epochs` for the next `ArbiterHeartbeat`. |
| **2** | Drain controller inbox | [`ingress-and-buckets.md`](ingress-and-buckets.md) | Drain `controller_inbox` in FIFO order; schedule `ExecuteGlobalEvent` entries into `pending_global_events`, apply `SyncClock`, `HeartbeatAck`, `ReadmitArbiter`, `CheckHandoffCommitted`, `UpdateLiveConfig`, `AssignJurisdiction`, `UpdateNeighbors`, `BeginSplit`, `CommitSplit`, `FinalizeSplit`, `AbortSplit`, `BeginMerge`, `CommitMerge`, `FinalizeMerge`, `AbortMerge`, `AbortPendingHandoffs`, `HandoffStatusResponse`, `DataEpochManifestResponse`, `EdgeNodeDead`, `RotateAuthKey`, `PrepareDataEpoch`, and `DrainAndShutdown`. |
| **3** | Recompute dilation | [`kinematic-dilation.md`](kinematic-dilation.md) | Compute `dilation_factor = recalculate_dilation(entity_count, live_config.dilation)`. |
| **4** | Drain internal mesh inbox | [`ingress-and-buckets.md`](ingress-and-buckets.md) | Drain `internal_inbox` (already authenticated per `NET-03`); process `EdgeControlMessage` (`ClaimSessionRoute` / `ReleaseSessionRoute`), handoff control messages, deduplicate `OpaqueRelay` by `(event_id, target_id, impact_tick)` in `EventIdempotencyLedger`, and enforce `issued_tick` replay horizon + deduplicate `SpawnEntity` and `GameMetaCommand` strictly by `event_id` in `EventDedupeRing` (invoking `resolve_internal_relay` or `apply_meta_command` in ascending key order; `entity_id == 0` supports cell-scoped Meta commands). |
| **5** | Drain external proposals | §3 below & [`ingress-and-buckets.md`](ingress-and-buckets.md) | Combine `stale_proposals_buffer` and `external_inbox`; apply `EngineAction::Movement` using the fixed movement-drain rule (§3); validate `topology_epoch` & `data_epoch`, deduplicate, and execute ALL discrete `ActionProposal`s (`GameIntent`, `InitiateLogout`) in strictly ascending `(entity_id, client_seq)` order (`DET-02`; using canonical `ActionProposal.client_seq`, tie-breaking equal pairs by `(client_tick, event_id)`). |
| **6a** | Advance local NPCs | [`npc-runtime.md`](npc-runtime.md) | Run scheduled `NpcTier` steps (`tick_local_npc`) and expire `AiDirective` overrides in ascending `EntityId` order; apply resulting `NpcDecision` velocities and queued outcomes. |
| **6b** | Per-entity periodic tick & logout fuse | [`../game-plugin/interface.md`](../game-plugin/interface.md) | For **every owned entity** (both active and inactive, players and NPCs) in strictly ascending `EntityId` order: skip Steps 6–8 if `current_tick <= last_simulated_tick` (commit-tick handoff guard preventing double-simulation); otherwise decrement engine-owned `EntityCore.logout_fuse_ticks` by `1` (despawning on reaching `Some(0)`), invoke `tick_entity(ctx, core, ext, world, recorded_rng)`, and apply returned `ActionOutcome` in ascending `EntityId` order. |
| **7** | Kinematics & soft collision | [`kinematics-collision.md`](kinematics-collision.md) | Integrate velocity and `knockback_vel` by `effective_time` (skipping entities with `current_tick <= last_simulated_tick`), apply knockback decay, enforce `static_grid` checks, and run mass-weighted soft separation in ascending `EntityId` order. |
| **8** | Projectiles & zones | [`projectiles.md`](projectiles.md) | Advance `ProjectileActor` instances (blended dilation, fuse/TTL decrement, swept collision, `on_projectile_hit`) and `ZoneActor` pulse timers in ascending `EntityId` order. |
| **9** | Fire due global events | [`../mesh-controller/global-events.md`](../mesh-controller/global-events.md) | Iterate `pending_global_events` in ascending `event_id` order; fire entries where `current_tick >= execute_at_tick` and `data_epoch` matches via `on_global_event(..., chunk_index, total_chunks)` in ascending chunks of up to `256` affected entities (always invoking chunk `0` even with `0` entities). |
| **10** | Ghosts & interest broadcast | [`ghosts.md`](ghosts.md), [`interest-management.md`](interest-management.md) | Integrate/expire Ghosts, emit border `GhostUpdate` frames, emit `DownstreamPayload::EntityDelta`, `EntityDespawn`, `DilationTelemetry`, `TopologyUpdate`, `ActionAck`, `ActionFailed`, and `GameNotification`. |
| **11** | Handoff GC & off-loop enqueue | [`../../protocols/projectile-handoff.md`](../../protocols/projectile-handoff.md) | Purge expired uncommitted handoff shadows (`NET-02`), stamp `ownership_epoch` onto `HardEventRecord` batches and enqueue onto the bounded non-blocking publisher channel (`NO-IO-01`), and advance metronome slew outside pure state (§4). |

### 2.1 Pure Callback Outcome Application

Pure callbacks from [`game-plugin/interface.md`](../game-plugin/interface.md) (`resolve_game_action`, `resolve_internal_relay`, `on_projectile_hit`, `on_global_event`, `tick_entity`, `apply_meta_command`) return `ActionOutcome` rather than mutating Arbiter state directly. After each callback returns, the Arbiter:

0. If `outcome.rejection` is `Some(rej)`: emit `DownstreamPayload::ActionFailed { observer_entity_id, event_id, reason_code: rej.reason_code, detail: rej.detail }` (`NET-01`) and skip steps 1–4 (zero partial mutations).
1. Applies `entity_mutations` in strictly ascending `EntityId` order, ignoring IDs not owned by this Arbiter (preserving engine-owned routing/fencing fields `edge_node_id`, `edge_udp_endpoint`, `session_id`, `last_acked_client_seq`, `handoff_seq`, `logout_fuse_ticks`, `pinned_data_epoch`).
2. Allocates and inserts `spawn_projectiles` and `spawn_zones` using deterministic Arbiter-scoped transient IDs `(1u64 << 63) | (u64(arbiter_id) << 32) | u64(local_seq)` (`arbiter_id < 2^31`, disjoint from Meta-minted persistent `EntityId`s where bit `63 == 0`, `DET-03`).
3. Executes `spawn_entities` in strictly ascending `entity_id` order (populating `EntityCore.archetype_id = dir.archetype_id`, `is_active = true`, `handoff_seq = 0`, `last_acked_client_seq = 0`, `pinned_data_epoch = active_data_epoch`, `edge_node_id = None`, `edge_udp_endpoint = None`, `session_id = None`, `logout_fuse_ticks = None`), executes `despawn_entities` in strictly ascending `EntityId` order, dispatches `meta_requests` over the Meta transport link (`WireMessageType::PLUGIN_META_REQUEST = 15`), and emits `outgoing_relays`, `downstream_notifications`, and `global_event_requests` to their bounded outbound queues.
4. Stamps `ownership_epoch` onto `hard_events` and enqueues them onto the off-loop Event Bus publisher channel without blocking (`NO-IO-01`, [`ADR-0002`](../../decisions/0002-event-bus-redpanda.md)).

---

## 3. Fixed Movement-Drain Ordering Rule

Buffered stale `EngineAction::Movement` proposals MUST be drained **before** current-tick `external_inbox` proposals, coalescing per `EntityId` so fresher inputs always overwrite stale inputs while final application occurs in strictly ascending `EntityId` order (`DET-02`).

```text
function drain_movement_proposals(stale_buffer, external_inbox, current_tick):
    // Step A: Sort stale buffered movement proposals by ascending (entity_id, client_seq).
    stale_sorted = sort_by_asc_key(
        filter_movement(stale_buffer),
        key = (p.entity_id, p.action.client_seq),
    )

    // Step B: Sort current-tick external inbox movement proposals by ascending (entity_id, client_seq).
    current_sorted = sort_by_asc_key(
        filter_movement(external_inbox),
        key = (p.entity_id, p.action.client_seq),
    )

    // Step C: Insert stale proposals FIRST, then current-tick proposals; never let an older client_seq overwrite a newer client_seq.
    coalesced = ordered_map<EntityId, ActionProposal>()
    for p in stale_sorted:
        if p.entity_id not in coalesced or p.action.client_seq >= coalesced[p.entity_id].action.client_seq:
            coalesced[p.entity_id] = p
    for p in current_sorted:
        if p.entity_id not in coalesced or p.action.client_seq >= coalesced[p.entity_id].action.client_seq:
            coalesced[p.entity_id] = p

    // Step D: Apply in strictly ascending EntityId order; advance EntityCore.last_movement_tick.
    for (entity_id, proposal) in coalesced.items_ascending():
        if epoch_matches(proposal.data_epoch):
            if validate_and_apply_movement(entity_id, proposal):
                entities[entity_id].core.last_movement_tick = current_tick
        else if proposal.data_epoch > current_data_epoch
                and u64_sub_sat(current_tick, proposal.arrival_tick) < max_event_age_ticks:
            requeue_stale(proposal)
        // Stale movement (data_epoch < current_data_epoch) is dropped without ActionFailed.
```

### 3.1 Normative Rules

1. **Stale before current + monotonic `client_seq`:** When both `stale_buffer` and `external_inbox` contain movement for the same `EntityId`, Step C inserts stale entries first and then current-tick entries, overwriting only when `p.action.client_seq >= prev.action.client_seq`. Thus a reordered stale UDP packet with a lower `client_seq` can NEVER clobber a newer buffered movement input.
2. **Tie-break within a source:** Multiple movement proposals for the same `EntityId` inside the same queue are ordered by ascending `client_seq` (highest `client_seq` wins last-write; on equal `client_seq`, current-tick `external_inbox` wins over `stale_buffer`).
3. **Final application order:** Because `coalesced` is iterated in ascending `EntityId` order, state mutation and `EntityCore.last_movement_tick` updates are identical across all conforming runtimes.
4. **No terminal ack for movement:** Per [`invariants.md`](../../invariants.md) `NET-01` and [`ADR-0003`](../../decisions/0003-engine-game-boundary.md), `EngineAction::Movement` does not emit `ActionAck` or `ActionFailed`; rejected illegal moves reconcile via downstream `EntityDelta`.
5. **Discrete proposal ordering:** ALL Step 5 discrete `ActionProposal`s (`GameIntent`, `InitiateLogout`) execute in strictly ascending `(entity_id, client_seq)` order (`DET-02`; using canonical `ActionProposal.client_seq`, tie-breaking equal pairs by ascending `(client_tick, event_id)`), ensuring game-plugin contention and interaction logic sees a deterministic arrival order independent of transport jitter.

### 3.2 Conformance Vector Walkthrough

[`conformance/vectors/movement_drain_ordering.json`](../../../conformance/vectors/movement_drain_ordering.json) verifies this rule:

| Source | `actor_id` | `origin_tick` | `arrival_tick` | `x` (`q32_32`) | Result in `coalesced` |
| :--- | ---: | ---: | ---: | ---: | :--- |
| `stale_buffer` | `200` | `98` | `99` | `42949672960` | Overwritten in Step C by current-tick entry for `200`. |
| `stale_buffer` | `100` | `97` | `99` | `21474836480` | Retained (no current-tick entry for `100`). |
| `external_inbox` | `200` | `100` | `100` | `107374182400` | Wins for `200`. |
| `external_inbox` | `50` | `100` | `100` | `4294967296` | Retained for `50`. |

Draining `coalesced` in ascending `EntityId` order yields `[actor 50 (tick 100), actor 100 (tick 97), actor 200 (tick 100)]`.

---

## 4. Outer Pacing Boundary

The pure `tick()` function itself never reads wall clocks or sleeps. An outer host runner measures wall elapsed duration around `tick()`, updates the bounded slew offset from the latest processed `SyncHeartbeat` (see [`metronome.md`](metronome.md)), and sleeps for:

```text
// Signed pacing offset from metronome.md §4.3: positive slows a leading Arbiter down, negative speeds a lagging Arbiter up.
sleep_us = max(0, 16666 - sim_elapsed_us + frame_pacing_offset_micros)
```

For deterministic replay (`DET-03`, [`ADR-0006`](../../decisions/0006-transport-and-spec-versioning.md) §2.4), conformance harnesses invoke `tick()` directly over `(initial_snapshot, ordered_inputs, recorded_rng_outputs, recorded_uuids, tick)` without wall-clock pacing.

---

## 5. Failure & Overload Semantics

- **Over-budget frame:** If `sim_elapsed_us > 16666`, `sleep_us` clamps to `0` and the next tick begins immediately while still executing all 12 steps (0–11). No frame skipping occurs.
- **Unbounded growth forbidden (`MEM-01`):** Any proposal that cannot fit into `next_tick_stale_buffer` on re-queue emits `DownstreamPayload::ActionFailed` with `RejectReason::QueueFull` (for non-movement actions).
- **Replay equivalence:** Replaying the same snapshot and ordered input stream across distinct CPU architectures or implementation languages MUST produce bit-identical entity state, projectile/zone state, ledger state, and outbound messages.
