# Entity Handoff Protocol

- **Status:** Normative (Phase 2)
- **Authority:** [`ADR-0001`](../decisions/0001-deterministic-fixed-point-math.md), [`ADR-0003`](../decisions/0003-engine-game-boundary.md), [`ADR-0006`](../decisions/0006-transport-and-spec-versioning.md)
- **Invariants:** `DET-01`, `DET-02`, `DET-03`, `MEM-01`, `MEM-02`, `NET-01`, `NET-02`, `NET-03`, `BOUND-01`
- **Referenced Schemas:** [`EntityHandoffMessage`](../schemas/engine/handoffs.yaml), [`EntitySnapshot`](../schemas/engine/handoffs.yaml), [`MeshInternalEvent`](../schemas/engine/envelopes.yaml), [`LedgerLimits`](../schemas/engine/primitives.yaml)

---

## 1. Purpose & Triggers

The Entity Handoff Protocol transfers authoritative ownership of a single `EntityRecord` (`EntityCore` + opaque `game_ext: bytes`) from a source Spatial Arbiter to an adjacent destination Arbiter without pausing the 60Hz simulation (`NET-02`).

Two normal runtime events trigger `EntityHandoffMessage`:

1. **Border Crossing:** An entity moves out of the sender's `Rect` (or into a deeper overlapping R-Tree cell with higher jurisdiction priority).
2. **Boundary Sliding ("Swallow" / "Drop"):** The Mesh Controller shifts an overlapping hotspot cell (`UpdateNeighbors` / `AssignJurisdiction`), causing entities along the leading or trailing fringe to change authoritative owner (`../engine/mesh-controller/rtree-topology.md`).

---

## 2. Snapshot Contents (`EntitySnapshot`)

`EntityHandoffMessage::Prepare` and `Commit` carry `EntitySnapshot` (`../schemas/engine/handoffs.yaml`):

| Field | Type | Semantics |
| :--- | :--- | :--- |
| `record` | `EntityRecord` | Complete `EntityCore` (including engine-owned `group_tag`, `npc_tier`, `edge_node_id`, `edge_udp_endpoint`, `session_id`, `last_acked_client_seq`, `handoff_seq`, `logout_fuse_ticks`, `pinned_data_epoch`) + opaque `game_ext` (`max_len: 4096`, `BOUND-01`). |
| `attached_zones` | `vec<ZoneActor>` (`max_len: 8`) | Entity-attached `ZoneActor` instances (`attached_entity == Some(entity_id)`) transferred atomically alongside their owner (`../engine/spatial-arbiter/projectiles.md`). |
| `source_arbiter_id` | `u32` | Currently owning Arbiter initiating the handoff. |
| `target_arbiter_id` | `u32` | Destination Arbiter selected by highest `rtree_depth`, then lowest `arbiter_id`. |
| `handoff_tick` | `u64` | Tick at which this snapshot was captured (`source_tick` on `Prepare`; **MUST equal `Commit.commit_tick`** on `Commit.final_snapshot`). |
| `data_epoch` | `u32` | Active immutable asset epoch of `record.game_ext`. |
| `recent_ledger_keys` | `vec<EntityLedgerKey>` (`max_len: 64`) | Up to 64 recent `(event_id, target_id, impact_tick, outcome_code)` (`outcome_code: u16`) idempotency keys protecting this entity against cross-seam double application and replaying cached `ActionAck` / `ActionFailed(reason)` outcomes (`../engine/spatial-arbiter/idempotency-ledger.md`). |
| `event_dedupe_entries` | `vec<EventDedupeEntry>` (`max_len: 64`) | Up to 64 newest entity-scoped `EventDedupeRing` entries (`40` bytes each, carrying `issued_tick`) transferred atomically so `SpawnEntity` / `GameMetaCommand` / `EdgeNodeDead` dedupe preserves exact `max(recorded_tick, issued_tick) + EVENT_DEDUPE_TTL_TICKS` expiry across handoffs. |
| `event_dedupe_latch_expires_at_tick` | `option<u64>` | Strictly **per-entity** fail-closed latch expiry (stored in `entity_event_dedupe_latches[entity_id]`, mirroring `entity_saturation_latches` — **never** latching the receiving Arbiter's global `EventDedupeRing`!) if the entity had `> 64` active `EventDedupeRing` entries; `None` otherwise. |
| `saturation_latch_expires_at_tick` | `option<u64>` | Exact expiry `max(existing_latch_expiry, max_overflowing_impact_tick + MAX_EVENT_AGE_TICKS)` if more than 64 keys matched `entity_id`, `entity_id` carried an active `EntitySaturationLatch`, or a source bucket holding `entity_id` was saturated; `None` otherwise (never blindly extended on repeat crossings). |

---

## 3. Four-Step State Machine (`EntityHandoffMessage`)

All messages travel over authenticated intra-mesh RUDP (`RudpChannel::ReliableUnordered`, `MeshAuthHeader`, `NET-03`) and carry a strictly monotonic per-entity **`handoff_seq: u64`** fencing token (incremented from `EntityCore.handoff_seq`, preventing stale/replayed frames from taking effect). Receiver rejections use `Ack { accepted: false, reject_reason }` (`HandoffRejectReason`: `None`, `ClockSkewExceeded`, `EpochRetentionFull`, `ShadowExpired`, `UnknownHandoff`, `TopologyMismatch`, `AbortedByProbe`, `CacheFull`); `Abort` is sender-to-receiver. Receiver shadow TTL gives wide slack over the `180`-tick RUDP retransmit window: **`PREPARE_SHADOW_TTL_TICKS = 420`** (`prepare_expiry_tick = commit_tick + 420`).

| Phase | Direction | Semantics |
| :--- | :--- | :--- |
| **1. `Prepare`** | Sender → Receiver | Sender increments `core.handoff_seq`, sends `Prepare { handoff_id, handoff_seq, topology_epoch, source_tick, commit_tick, prepare_expiry_tick, snapshot }` (`snapshot.handoff_tick == source_tick`, `prepare_expiry_tick = commit_tick + 420`) and continues as sole simulator (`TransferPending`). Receiver verifies `target_arbiter_id`, that `source_arbiter_id` is a valid current neighbor in its neighbor set (from `ControllerCommand::UpdateNeighbors`), `handoff_seq > last_seen_handoff_seq(entity_id)` (**MUST NOT** require `Prepare.topology_epoch == receiver.local_topology_epoch`), `data_epoch` availability (running Step-0 re-pinning via `can_repin_data_epoch` first; rejecting with `HandoffRejectReason::EpochRetentionFull` if 4 distinct epochs remain pinned), future skew (`bucket_tick - receiver_current_tick <= MAX_FUTURE_SKEW_TICKS`, else rejecting with `HandoffRejectReason::ClockSkewExceeded`), `completed_handoffs` capacity (after expiring strictly by TTL `> COMPLETED_HANDOFF_CACHE_TTL_TICKS`, rejecting with `HandoffRejectReason::CacheFull` (`7`) if `4096` unexpired entries remain — never evicting unexpired entries!), and absence of duplicate active ownership, then stages `ShadowPendingCommit` and may buffer forwarded proposals in `pre_promotion_queue` (`PRE_PROMOTION_BUFFER_CAP = 1024`, overflowing explicitly with `ActionFailed` / `RejectReason::QueueFull`). |
| **2. `Ack`** | Receiver → Sender | Receiver returns `Ack { handoff_id, handoff_seq, commit_tick, accepted: true, reject_reason: HandoffRejectReason::None }` once staged (or `accepted: false` with the exact `HandoffRejectReason` on epoch/sequence/skew/capacity rejection). |
| **3. `Commit`** | Sender → Receiver | **Remaining-lease precondition:** Once `accepted == true` and `current_tick >= prepare.commit_tick`, sender checks `current_tick + RUDP_RETRANSMIT_TIMEOUT_TICKS <= prepare_expiry_tick` (`RUDP_RETRANSMIT_TIMEOUT_TICKS = 180`). If violated, sender MUST emit `Abort` instead and keep ownership! Otherwise, sender sets `effective_commit_tick = max(prepare.commit_tick, current_tick)`, captures post-tick state in `final_snapshot` with `final_snapshot.handoff_tick == effective_commit_tick`, emits `Commit { handoff_id, handoff_seq, commit_tick: effective_commit_tick, final_snapshot }`, and enters `CommittedPendingAck` (stopping authoritative simulation, installing a Ghost, forwarding incoming proposals, retrying `Commit` over RUDP up to `COMMIT_ACK_RETRY_TICKS = 180`, and retaining `final_snapshot` for rollback). |
| **4. `CommitAck`** | Receiver → Sender | **Check `completed_handoffs` FIRST** (`COMPLETED_HANDOFF_CACHE_TTL_TICKS = 3600`, `COMPLETED_HANDOFF_CACHE_MAX_ENTRIES = 4096`): if `handoff_id` matches an existing entry (whether `accepted == true` from prior commit OR `accepted == false` abort tombstone written by `CheckHandoffCommitted`!), refuse re-promotion and reply idempotently with the cached `CommitAck { handoff_id, handoff_seq, accepted }`. Otherwise, if `current_tick <= prepare_expiry_tick` on a valid `ShadowPendingCommit`, receiver installs `final_snapshot` + `attached_zones`, records `last_simulated_tick = effective_commit_tick` (skipping Steps 6–8 when `current_tick <= last_simulated_tick`), imports `event_dedupe_entries` + `event_dedupe_latch_expires_at_tick`, executes atomic Ghost promotion, records `CompletedHandoffEntry { handoff_id, handoff_seq, completed_tick: current_tick, accepted: true }`, drains buffered proposals without token penalty, replies `CommitAck { handoff_id, handoff_seq, accepted: true }`, and notifies Meta via `ArbiterControlMessage::UpdateSessionOwner { entity_id, session_id, new_arbiter_id, topology_epoch, handoff_seq }`. If a live receiver receives `Commit` after shadow expiry or for an unknown `(handoff_id, handoff_seq)` absent from cache, it MUST reply `CommitAck { handoff_id, handoff_seq, accepted: false }`, whereupon sender unfreezes `final_snapshot` and resumes ownership (`RolledBackOnReject`). Upon `accepted == true`, sender discards rollback state and emits `DownstreamPayload::TopologyUpdate { source_arbiter_id, target_entity_id: Some(entity_id), redirect_arbiter_id: Some(target_arbiter_id), topology_epoch, handoff_seq, ... }`. |
| **3b. `Abort`** | Sender → Receiver | Sent as `Abort { handoff_id, handoff_seq, reason }` (using `HandoffRejectReason`) if `Ack` fails or the remaining-lease check fails before emitting `Commit`. Receiver purges `ShadowPendingCommit` with zero state mutation and rejects any buffered proposals with `ActionFailed` (`RejectReason::TopologyChanged`, code `12`). |

---

## 4. Ghost Promotion / Demotion & Per-Entity Ledger Import

At the atomic `Commit` transition on the **receiving Arbiter** (using `Commit.final_snapshot`):

1. **Ghost → Authoritative Promotion & Commit-Tick Guard (`DET-02`):** If the receiver holds a Ghost projection (`GhostState2D`) for `entity_id`, it MUST remove the Ghost, insert `final_snapshot.record`, set `last_simulated_tick = effective_commit_tick` (skipping Steps 6–8 when `current_tick <= last_simulated_tick`; no multi-tick catch-up when ahead), and insert `final_snapshot.attached_zones` into its ascending authoritative maps in the **exact same tick**—never exposing Ghost + authoritative entity simultaneously (`../engine/spatial-arbiter/ghosts.md`). Engine-owned `EntityCore` fields (`archetype_id`, `edge_node_id`, `edge_udp_endpoint`, `session_id`, `last_acked_client_seq`, `handoff_seq`, `logout_fuse_ticks`, `group_tag`, `pinned_data_epoch`) take effect immediately without requiring a new `ClaimSessionRoute`.
2. **Per-Entity Idempotency Key & `EventDedupeRing` Import (`MEM-02`):** Receiver imports `final_snapshot.recent_ledger_keys` in ascending order through isolated non-global-latching `import_entity_snapshot_keys` (`../engine/spatial-arbiter/idempotency-ledger.md` §4): if ANY transferred entry has `bucket_tick - receiver_current_tick > MAX_FUTURE_SKEW_TICKS (15)`, receiver MUST reject the handoff (`EntityHandoffMessage::Ack { accepted: false, reject_reason: HandoffRejectReason::ClockSkewExceeded }`) rather than silently dropping protective keys; otherwise keys with `0 < impact_tick - current_tick <= 15` defer into bounded per-tick `deferred_buckets`, carrying `outcome_code: u16` so retried proposals replay `ActionAck` or `ActionFailed(reason)`. Receiver also calls `EventDedupeRing.import_entity_entries(entity_id, final_snapshot.event_dedupe_entries, current_tick, final_snapshot.event_dedupe_latch_expires_at_tick)`, storing any `event_dedupe_latch_expires_at_tick` strictly in **`entity_event_dedupe_latches[entity_id]`** (mirroring `entity_saturation_latches`, **never** latching the global `EventDedupeRing`!). Overflowing a bucket during single-entity import **NEVER** latches global Arbiter buckets (`saturated_fail_closed` remains `false`); instead it sets ONLY `entity_saturation_latches[entity_id] = max(existing, max_overflowing_impact_tick + MAX_EVENT_AGE_TICKS)`. When `saturation_latch_expires_at_tick == Some(exp)` with `exp > current_tick`, receiver sets `max(existing, exp)` — never extending to `current_tick + 60` on repeat crossings without overflow.
3. **Commander Binding Cleanup:** Any Arbiter-local `CommanderBinding` or `CreepDirective` targeting a transferred entity is cleared on the sender; commander overrides do not migrate across Arbiters (`../engine/ai-node/commander.md`).

On the **sending Arbiter**:

1. **Authoritative → Ghost Demotion:** Upon emitting `Commit`, sender moves `entity_id` and its `attached_zones` out of authoritative simulation into `CommittedPendingAck` and installs a local Ghost seeded from `final_snapshot`. If `CommitAck { accepted: false }` returns, sender restores `final_snapshot` and `attached_zones` immediately and clears the temporary Ghost.
2. **Late Proposal Forwarding:** Before token-bucket admission (`../engine/spatial-arbiter/ingress-and-buckets.md`), sender forwards any `ActionProposal` still arriving for `entity_id` in `CommittedPendingAck` / recent-handoff forwarding to `target_arbiter_id` without charging local tokens.

---

## 5. Edge Proxy Reroute & Session Ownership

1. Upon `CommitAck { accepted: true }`, the sending Arbiter dispatches `DownstreamPayload::TopologyUpdate { source_arbiter_id, target_entity_id: Some(entity_id), redirect_arbiter_id: Some(target_arbiter_id), topology_epoch, handoff_seq, ... }` to `EntityCore.edge_udp_endpoint` (`../engine/edge-node/proxy-actor.md` §2), while the receiving Arbiter emits `ArbiterControlMessage::UpdateSessionOwner { entity_id, session_id, new_arbiter_id: target_arbiter_id, topology_epoch, handoff_seq }` so `SessionMapping.arbiter_id` tracks ownership for fast-path Edge failover (`edge-crash.md`). Edge ProxyActor and Meta SessionManager **MUST accept** updates whenever `handoff_seq > current.handoff_seq` (even if `topology_epoch < current.topology_epoch`), unifying tie-breaks to **`(handoff_seq DESC, topology_epoch DESC, new_arbiter_id DESC)`**.
2. The Proxy Actor atomically switches its upstream RUDP destination for `entity_id` to `target_arbiter_id` without dropping the client WebSocket.
3. Both Arbiters and the Proxy Actor evaluate the canonical `(low_arbiter_id -> high_arbiter_id)` `compute_blend_dilation` (`../engine/edge-node/prediction-rollback.md` §4) so seam motion stays bit-identical.

---

## 6. Failure, Expiry & Ownership Recovery Rules

- **Late `Ack` violating remaining-lease precondition:** If `current_tick + 180 > prepare_expiry_tick` when ready to emit `Commit`, sender emits `Abort`, cancels the transfer, and retains ownership cleanly.
- **Expired `Commit` / unknown shadow on live receiver:** Receiver returns `CommitAck { ..., accepted: false }` and rejects buffered proposals with `ActionFailed` (`RejectReason::TopologyChanged`, code `12`); sender transitions to `RolledBackOnReject`, unfreezes `final_snapshot`, and resumes authoritative simulation (`NET-02`).
- **Post-`Commit` retry, `merged_successor` routing & atomic negative adjudication (`ADR-0005`):** While in `CommittedPendingAck`, sender retries `Commit` over RUDP up to **`COMMIT_ACK_RETRY_TICKS = 180`**. On retry exhaustion, sender emits `ArbiterControlMessage::HandoffStatusQuery { handoff_id, handoff_seq, peer_arbiter_id: target_arbiter_id }` to the Mesh Controller. Controller maintains a transitive `merged_successor[retired_arbiter_id] -> (absorbing_arbiter_id, merged_at_tick)` table for at least `COMPLETED_HANDOFF_CACHE_TTL_TICKS` (`3600` ticks) and follows the successor chain to the live owning Arbiter (**NEVER** probing a recycled warm-pool Arbiter; returning `HandoffPeerStatus::ReceiverDead` if crashed or recycled without a successor). If the resolved live peer responds to `ControllerCommand::CheckHandoffCommitted { handoff_id, handoff_seq }` (handled in **Step 2, BEFORE Step 4 mesh messages**):
  1. If the peer holds **live authoritative ownership** (matching `handoff_seq`) **OR** `handoff_id` is in `completed_handoffs` with `accepted == true`, reply `HandoffCommittedReply { handoff_id, committed: true }`.
  2. Otherwise, **atomically purge** any uncommitted `ShadowPendingCommit` for `handoff_id`, insert an **abort tombstone** `CompletedHandoffEntry { handoff_id, handoff_seq, completed_tick: current_tick, accepted: false }` into `completed_handoffs`, and reply `committed: false` (rejecting buffered proposals with `TopologyChanged`).
  3. Any subsequent/delayed `Commit` arriving in Step 4 or any later tick MUST check `completed_handoffs` first, observe `accepted == false`, refuse promotion, and reply `CommitAck { handoff_id, handoff_seq, accepted: false }`.
  - **`completed_handoffs` eviction policy (`MEM-01`):** Expire entries strictly by TTL (`current_tick - completed_tick > COMPLETED_HANDOFF_CACHE_TTL_TICKS`). If all `COMPLETED_HANDOFF_CACHE_MAX_ENTRIES` (`4096`) slots hold unexpired entries, receivers MUST fail closed and reject new incoming `Prepare` frames with `HandoffRejectReason::CacheFull` (`7`) rather than evicting unexpired entries!
  - `HandoffPeerStatus::ReceiverDead` (or `ControllerCommand::AbortPendingHandoffs`): per `ADR-0005` v1 crash model sender transitions terminally to **`DiscardedOnReceiverCrash`**, frees the frozen record, and notifies Meta/Edge to reconnect from its last durable checkpoint.
  - `HandoffPeerStatus::Committed`: sender transitions terminally to `Committed` (discards rollback copy, emits `TopologyUpdate`).
  - `HandoffPeerStatus::NotCommitted`: sender transitions terminally to `RolledBackOnReject` (unfreezes `final_snapshot` and resumes ownership; single-owner invariant holds strictly).
- **Sender crash:** Mesh Controller broadcasts `ControllerCommand::AbortPendingHandoffs { crashed_arbiter_id }`; receivers purge all uncommitted `ShadowPendingCommit` records from `crashed_arbiter_id` and reject any buffered proposals with `ActionFailed` (`RejectReason::TopologyChanged`, code `12`) (`arbiter-crash.md`).
