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

`EntityHandoffMessage::Prepare` carries `EntitySnapshot` (`../schemas/engine/handoffs.yaml`):

| Field | Type | Semantics |
| :--- | :--- | :--- |
| `record` | `EntityRecord` | Complete `EntityCore` + opaque `game_ext` (`max_len: 4096`, `BOUND-01`). |
| `source_arbiter_id` | `u32` | Currently owning Arbiter initiating the handoff. |
| `target_arbiter_id` | `u32` | Destination Arbiter selected by highest `rtree_depth`, then lowest `arbiter_id`. |
| `handoff_tick` | `u64` | Tick at which this snapshot was captured (`source_tick` on `Prepare`; **MUST equal `commit_tick`** on `Commit.final_snapshot`). |
| `data_epoch` | `u32` | Active immutable asset epoch of `record.game_ext`. |
| `recent_ledger_keys` | `vec<EntityLedgerKey>` (`max_len: 64`) | Up to 64 recent `(event_id, target_id, impact_tick)` idempotency keys protecting this entity against cross-seam double application (`../engine/spatial-arbiter/idempotency-ledger.md`). |
| `recent_ledger_saturated` | `bool` | MUST be `true` if more than 64 keys matched this entity within `MAX_EVENT_AGE_TICKS` or if any source bucket was already `saturated_fail_closed`; instructs the receiver to fail closed (`MEM-02`). |

---

## 3. Three-Phase State Machine (`EntityHandoffMessage`)

All messages travel over authenticated intra-mesh RUDP (`RudpChannel::ReliableUnordered`, `MeshAuthHeader`, `NET-03`) and carry a strictly monotonic per-entity **`handoff_seq: u64`** fencing token (preventing stale/replayed frames from taking effect):

| Phase | Direction | Semantics |
| :--- | :--- | :--- |
| **1. `Prepare`** | Sender → Receiver | Sender sends `Prepare { handoff_id, handoff_seq, topology_epoch, source_tick, commit_tick, prepare_expiry_tick, snapshot }` (`snapshot.handoff_tick == source_tick`, `prepare_expiry_tick = commit_tick + MAX_EVENT_AGE_TICKS`) and continues as sole simulator (`TransferPending`). Receiver verifies `target_arbiter_id`, `topology_epoch`, `handoff_seq > last_handoff_seq`, `data_epoch` compatibility, and absence of duplicate active ownership, then stages `ShadowPendingCommit`. |
| **2. `Ack`** | Receiver → Sender | Receiver returns `Ack { handoff_id, handoff_seq, commit_tick, accepted: true }` once staged (or `accepted: false` on epoch/sequence/capacity rejection). |
| **3. `Commit`** | Sender → Receiver | At `current_tick >= commit_tick` (with `accepted == true`), sender captures the latest post-tick state in `final_snapshot` (with `final_snapshot.handoff_tick == commit_tick`), emits `Commit { handoff_id, handoff_seq, commit_tick, final_snapshot }`, executes Ghost demotion + Edge Proxy reroute, and ceases authoritative simulation for `entity_id`. Receiver installs `final_snapshot` and executes atomic Ghost promotion on commit. |
| **3b. `Abort`** | Sender → Receiver | Sent as `Abort { handoff_id, handoff_seq, reason }` if `Ack` fails or expires before `commit_tick` / `prepare_expiry_tick`. Receiver purges `ShadowPendingCommit` with zero state mutation. |

---

## 4. Ghost Promotion / Demotion & Ledger Import

At the atomic `Commit` transition on the **receiving Arbiter** (using `Commit.final_snapshot`):

1. **Ghost → Authoritative Promotion (`DET-02`):** If the receiver holds a Ghost projection (`GhostState2D`) for `entity_id`, it MUST remove the Ghost and insert `final_snapshot.record` into its ascending authoritative entity map in the **exact same tick**—never exposing both simultaneously (`../engine/spatial-arbiter/ghosts.md`).
2. **Idempotency Key Import (`MEM-02`):** Receiver imports `final_snapshot.recent_ledger_keys` in ascending order through the future-tick-guarded ledger import path (`../engine/spatial-arbiter/idempotency-ledger.md` §4): keys with `impact_tick > current_tick` defer until `current_tick >= impact_tick` (capped by `MAX_FUTURE_SKEW_TICKS = 15`) so `on_tick_start` never wipes them; if any bucket overflows OR `final_snapshot.recent_ledger_saturated == true`, receiver latches `saturated_fail_closed = true` on all active horizon buckets.
3. **Commander Binding Cleanup:** Any Arbiter-local `CommanderBinding` or `CreepDirective` targeting a transferred entity is cleared on the sender; commander overrides do not migrate across Arbiters (`../engine/ai-node/commander.md`).

On the **sending Arbiter**:

1. **Authoritative → Ghost Demotion:** Sender removes `entity_id` from its authoritative entity map and installs a local Ghost projection seeded from the committed state so border combat visibility remains seamless.
2. **Late Proposal Forwarding:** For up to `MAX_EVENT_AGE_TICKS`, any in-flight `ActionProposal` still arriving for `entity_id` with a stale route is forwarded to `target_arbiter_id` (or rejected cleanly if unroutable).

---

## 5. Edge Proxy Reroute

1. At `Commit`, the sending Arbiter dispatches a downstream topology/redirect update naming `target_arbiter_id` to the Edge Proxy Actor owning `entity_id` (`../engine/edge-node/proxy-actor.md` §2).
2. The Proxy Actor atomically switches its upstream RUDP destination for `entity_id` to `target_arbiter_id` without dropping the client WebSocket.
3. Both Arbiters and the Proxy Actor evaluate `compute_blend_dilation` (`../engine/edge-node/prediction-rollback.md` §4) so movement across the seam remains visually and kinematically continuous.

---

## 6. Failure & Expiry Rules

- **No `Ack` before expiry:** Sender emits `Abort`, cancels the transfer, and retains ownership (re-evaluating transfer on a future tick if the entity remains outside `bounds`).
- **No `Commit` before `prepare_expiry_tick`:** Receiver purges `ShadowPendingCommit` and never promotes it (`NET-02`).
- **Sender crash:** Mesh Controller broadcasts `AbortPendingHandoffs`; receivers purge all uncommitted `ShadowPendingCommit` records from `crashed_arbiter_id` (`arbiter-crash.md`).
