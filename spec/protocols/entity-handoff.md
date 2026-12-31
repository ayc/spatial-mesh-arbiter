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
| `record` | `EntityRecord` | Complete `EntityCore` (including engine-owned `group_tag`, `npc_tier`, `edge_node_id`, `edge_udp_endpoint`, `session_id`, `last_acked_client_seq`, `handoff_seq`, `logout_fuse_ticks`) + opaque `game_ext` (`max_len: 4096`, `BOUND-01`). |
| `attached_zones` | `vec<ZoneActor>` (`max_len: 8`) | Entity-attached `ZoneActor` instances (`attached_entity == Some(entity_id)`) transferred atomically alongside their owner (`../engine/spatial-arbiter/projectiles.md`). |
| `source_arbiter_id` | `u32` | Currently owning Arbiter initiating the handoff. |
| `target_arbiter_id` | `u32` | Destination Arbiter selected by highest `rtree_depth`, then lowest `arbiter_id`. |
| `handoff_tick` | `u64` | Tick at which this snapshot was captured (`source_tick` on `Prepare`; **MUST equal `Commit.commit_tick`** on `Commit.final_snapshot`). |
| `data_epoch` | `u32` | Active immutable asset epoch of `record.game_ext`. |
| `recent_ledger_keys` | `vec<EntityLedgerKey>` (`max_len: 64`) | Up to 64 recent `(event_id, target_id, impact_tick)` idempotency keys protecting this entity against cross-seam double application (`../engine/spatial-arbiter/idempotency-ledger.md`). |
| `saturation_latch_expires_at_tick` | `option<u64>` | Exact expiry `max(existing_latch_expiry, max_omitted_impact_tick + MAX_EVENT_AGE_TICKS)` if more than 64 keys matched `entity_id`, `entity_id` carried an active `EntitySaturationLatch`, or a source bucket holding `entity_id` was saturated; `None` otherwise (never blindly extended on repeat crossings). |

---

## 3. Four-Step State Machine (`EntityHandoffMessage`)

All messages travel over authenticated intra-mesh RUDP (`RudpChannel::ReliableUnordered`, `MeshAuthHeader`, `NET-03`) and carry a strictly monotonic per-entity **`handoff_seq: u64`** fencing token (incremented from `EntityCore.handoff_seq`, preventing stale/replayed frames from taking effect). Receiver shadow TTL gives wide slack over the `180`-tick RUDP retransmit window: **`PREPARE_SHADOW_TTL_TICKS = 420`** (`prepare_expiry_tick = commit_tick + 420`).

| Phase | Direction | Semantics |
| :--- | :--- | :--- |
| **1. `Prepare`** | Sender → Receiver | Sender increments `core.handoff_seq`, sends `Prepare { handoff_id, handoff_seq, topology_epoch, source_tick, commit_tick, prepare_expiry_tick, snapshot }` (`snapshot.handoff_tick == source_tick`, `prepare_expiry_tick = commit_tick + 420`) and continues as sole simulator (`TransferPending`). Receiver verifies `target_arbiter_id`, `topology_epoch`, `handoff_seq > last_handoff_seq`, `data_epoch` availability, and absence of duplicate active ownership, then stages `ShadowPendingCommit`. |
| **2. `Ack`** | Receiver → Sender | Receiver returns `Ack { handoff_id, handoff_seq, commit_tick, accepted: true }` once staged (or `accepted: false` on epoch/sequence/capacity rejection). |
| **3. `Commit`** | Sender → Receiver | **Remaining-lease precondition:** Once `accepted == true` and `current_tick >= prepare.commit_tick`, sender checks `current_tick + RUDP_RETRANSMIT_TIMEOUT_TICKS <= prepare_expiry_tick` (`RUDP_RETRANSMIT_TIMEOUT_TICKS = 180`). If violated, sender MUST emit `Abort` instead and keep ownership! Otherwise, sender sets `effective_commit_tick = max(prepare.commit_tick, current_tick)`, captures post-tick state in `final_snapshot` with `final_snapshot.handoff_tick == effective_commit_tick`, emits `Commit { handoff_id, handoff_seq, commit_tick: effective_commit_tick, final_snapshot }`, and enters `CommittedPendingAck` (stopping authoritative simulation, installing a Ghost, forwarding incoming proposals, and retaining `final_snapshot` for rollback). |
| **4. `CommitAck`** | Receiver → Sender | If `current_tick <= prepare_expiry_tick` on a valid `ShadowPendingCommit`, receiver installs `final_snapshot` + `attached_zones`, executes atomic Ghost promotion, replies `CommitAck { handoff_id, handoff_seq, accepted: true }` (idempotent on duplicate `Commit`), and notifies Session Manager via `ArbiterControlMessage::UpdateSessionOwner`. If a live receiver receives `Commit` after shadow expiry or for an unknown `(handoff_id, handoff_seq)`, it MUST reply `CommitAck { handoff_id, handoff_seq, accepted: false }`, whereupon sender unfreezes `final_snapshot` and resumes ownership without needing a crash declaration. Upon `accepted == true`, sender discards rollback state and emits `DownstreamPayload::TopologyUpdate { target_entity_id: Some(entity_id), redirect_arbiter_id: Some(target_arbiter_id), ... }`. |
| **3b. `Abort`** | Sender → Receiver | Sent as `Abort { handoff_id, handoff_seq, reason }` if `Ack` fails or the remaining-lease check fails before emitting `Commit`. Receiver purges `ShadowPendingCommit` with zero state mutation. |

---

## 4. Ghost Promotion / Demotion & Per-Entity Ledger Import

At the atomic `Commit` transition on the **receiving Arbiter** (using `Commit.final_snapshot`):

1. **Ghost → Authoritative Promotion (`DET-02`):** If the receiver holds a Ghost projection (`GhostState2D`) for `entity_id`, it MUST remove the Ghost, insert `final_snapshot.record`, and insert `final_snapshot.attached_zones` into its ascending authoritative maps in the **exact same tick**—never exposing Ghost + authoritative entity simultaneously (`../engine/spatial-arbiter/ghosts.md`). Engine-owned `EntityCore` fields (`edge_node_id`, `edge_udp_endpoint`, `session_id`, `last_acked_client_seq`, `handoff_seq`, `logout_fuse_ticks`, `group_tag`) take effect immediately without requiring a new `ClaimSessionRoute`.
2. **Per-Entity Idempotency Key Import (`MEM-02`):** Receiver imports `final_snapshot.recent_ledger_keys` in ascending order through non-global-latching `import_entity_snapshot_keys` (`../engine/spatial-arbiter/idempotency-ledger.md` §4): keys with `impact_tick > current_tick` defer into bounded per-tick `deferred_buckets` (capped by `MAX_FUTURE_SKEW_TICKS = 15`). Overflowing a bucket during single-entity import or receiving `saturation_latch_expires_at_tick == Some(exp)` NEVER latches global Arbiter buckets (`saturated_fail_closed` stays untouched); instead, it installs `entity_saturation_latches[entity_id] = max(existing, incoming_exp, max_overflow_impact_tick + MAX_EVENT_AGE_TICKS)`.
3. **Commander Binding Cleanup:** Any Arbiter-local `CommanderBinding` or `CreepDirective` targeting a transferred entity is cleared on the sender; commander overrides do not migrate across Arbiters (`../engine/ai-node/commander.md`).

On the **sending Arbiter**:

1. **Authoritative → Ghost Demotion:** Upon emitting `Commit`, sender moves `entity_id` and its `attached_zones` out of authoritative simulation into `CommittedPendingAck` and installs a local Ghost seeded from `final_snapshot`. If `CommitAck { accepted: false }` returns, sender restores `final_snapshot` and `attached_zones` immediately and clears the temporary Ghost.
2. **Late Proposal Forwarding:** Before token-bucket admission (`../engine/spatial-arbiter/ingress-and-buckets.md`), sender forwards any `ActionProposal` still arriving for `entity_id` in `CommittedPendingAck` / recent-handoff forwarding to `target_arbiter_id` without charging local tokens.

---

## 5. Edge Proxy Reroute & Session Ownership

1. Upon `CommitAck { accepted: true }`, the sending Arbiter dispatches `DownstreamPayload::TopologyUpdate { target_entity_id: Some(entity_id), redirect_arbiter_id: Some(target_arbiter_id), ... }` to `EntityCore.edge_udp_endpoint` (`../engine/edge-node/proxy-actor.md` §2), while the receiving Arbiter emits `ArbiterControlMessage::UpdateSessionOwner { entity_id, session_id, new_arbiter_id: target_arbiter_id, topology_epoch }` so `SessionMapping.arbiter_id` tracks ownership for fast-path Edge failover (`edge-crash.md`).
2. The Proxy Actor atomically switches its upstream RUDP destination for `entity_id` to `target_arbiter_id` without dropping the client WebSocket.
3. Both Arbiters and the Proxy Actor evaluate the canonical `(low_arbiter_id -> high_arbiter_id)` `compute_blend_dilation` (`../engine/edge-node/prediction-rollback.md` §4) so seam motion stays bit-identical.

---

## 6. Failure, Expiry & Ownership Recovery Rules

- **Late `Ack` violating remaining-lease precondition:** If `current_tick + 180 > prepare_expiry_tick` when ready to emit `Commit`, sender emits `Abort`, cancels the transfer, and retains ownership cleanly.
- **Expired `Commit` on live receiver:** If `Commit` ever arrives past `prepare_expiry_tick` (or unknown shadow), live receiver returns `CommitAck { ..., accepted: false }`; sender unfreezes `final_snapshot` and resumes authoritative simulation without waiting for crash detection (`NET-02`).
- **RUDP liveness failure without `CommitAck`:** If `Commit` exhausts the `180`-tick RUDP retransmit window without `CommitAck`, sender notifies/waits on Mesh Controller crash adjudication (`ControllerCommand::AbortPendingHandoffs`); receiver shadow stays reserved for `420` ticks so a live receiver cannot silently drop an in-flight `Commit` within RUDP liveness (`NET-02`).
- **Sender crash:** Mesh Controller broadcasts `ControllerCommand::AbortPendingHandoffs { crashed_arbiter_id }`; receivers purge all uncommitted `ShadowPendingCommit` records from `crashed_arbiter_id` (`arbiter-crash.md`).
