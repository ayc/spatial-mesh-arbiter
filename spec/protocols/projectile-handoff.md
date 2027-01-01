# Projectile Handoff Protocol

- **Status:** Normative (Phase 2)
- **Authority:** [`ADR-0001`](../decisions/0001-deterministic-fixed-point-math.md), [`ADR-0006`](../decisions/0006-transport-and-spec-versioning.md)
- **Invariants:** `DET-01`, `DET-02`, `DET-03`, `MEM-01`, `MEM-02`, `NET-02`, `NET-03`
- **Referenced Schemas:** [`ProjectileHandoffMessage`](../schemas/engine/handoffs.yaml), [`ProjectileSnapshot`](../schemas/engine/handoffs.yaml), [`MeshInternalEvent`](../schemas/engine/envelopes.yaml), [`LedgerLimits`](../schemas/engine/primitives.yaml)

---

## 1. Purpose & Single-Simulator Invariant (`NET-02`)

When an in-flight `ProjectileActor` crosses from its owning Spatial Arbiter into an adjacent sibling cell, ownership transfers via a lightweight three-phase handshake (`Prepare` → `Ack` → `Commit` / `Abort`) over authenticated intra-mesh RUDP (`RudpChannel::ReliableUnordered`, `MeshAuthHeader`).

**Invariant (`NET-02`):** At any tick `T`, **at most one** Spatial Arbiter may advance the projectile's position/timers or emit `OpaqueRelay` / impact events. Ambiguous or expired handoffs MUST fail closed (cancel/garbage-collect) rather than risk dual simulation.

---

## 2. Trigger & Target Selection

1. During projectile simulation (`../engine/spatial-arbiter/projectiles.md`), the owning (sender) Arbiter checks whether the projectile's next step exits its authoritative jurisdiction (`has_jurisdiction_over`).
2. Destination `target_arbiter_id` is chosen deterministically from `NeighborRegion` entries using the global jurisdiction rule: **highest R-Tree depth, then lowest `arbiter_id`** (`../engine/mesh-controller/rtree-topology.md`).
3. Only projectiles in `Owned` handoff state may initiate a transfer.

---

## 3. Four-Step State Machine (`ProjectileHandoffMessage`)

All variants travel inside `MeshInternalEvent::ProjectileHandoff` (`../schemas/engine/envelopes.yaml`), with receiver shadow TTL **`PREPARE_SHADOW_TTL_TICKS = 420`** (`> 180`-tick RUDP link liveness timeout):

| Phase | Direction | Payload | State Transition |
| :--- | :--- | :--- | :--- |
| **1. `Prepare`** | Sender → Receiver | `{ handoff_id, handoff_seq, topology_epoch, source_tick, commit_tick, prepare_expiry_tick, snapshot: ProjectileSnapshot }` | Sender increments `ProjectileActor.handoff_seq` (preserved across split/merge) and enters `TransferPending` with `prepare_expiry_tick = commit_tick + 420`; continues simulating. Receiver verifies `source_arbiter_id` is a valid current neighbor (from `ControllerCommand::UpdateNeighbors`), `handoff_seq > last_seen_handoff_seq[projectile_id]` (**MUST NOT** require `Prepare.topology_epoch == receiver.local_topology_epoch`; **`last_seen_handoff_seq` is bounded at `COMPLETED_HANDOFF_CACHE_MAX_ENTRIES = 4096` entries with `PREPARE_SHADOW_TTL_TICKS = 420` TTL sweep — if full and `projectile_id` is absent, reject with `HandoffRejectReason::CacheFull`**, `MEM-01`), future skew `|receiver_tick - source_tick| <= MAX_FUTURE_SKEW_TICKS (15)` (else `ClockSkewExceeded`), and **reserves a `completed_handoffs` slot at `Prepare`** (after evicting strictly when `receiver_tick > entry.commit_tick + COMPLETED_HANDOFF_CACHE_TTL_TICKS + COMPLETED_HANDOFF_CACHE_SKEW_GUARD_TICKS`, i.e., `> entry.commit_tick + 1230`, reject with `HandoffRejectReason::CacheFull` (`7`) if `len(completed_handoffs) + len(pending_shadows) + staged_merge_imports >= 4096` — never evicting unexpired entries!), then stages `ShadowPendingCommit` (non-simulating). |
| **2. `Ack`** | Receiver → Sender | `{ handoff_id, handoff_seq, commit_tick, accepted: bool, reject_reason: HandoffRejectReason }` | If `accepted == true`, sender latches `acked = true` and schedules `effective_commit_tick = max(commit_tick, current_tick)`. If `accepted == false`, sender aborts transfer and retains/cancels locally. |
| **3. `Commit`** | Sender → Receiver | `{ handoff_id, handoff_seq, commit_tick, final_snapshot: ProjectileSnapshot }` | **Remaining-lease precondition:** Before emitting `Commit`, sender MUST verify `current_tick + RUDP_RETRANSMIT_TIMEOUT_TICKS <= prepare_expiry_tick` (`RUDP_RETRANSMIT_TIMEOUT_TICKS = 180`); if false, sender MUST emit `Abort` instead! Otherwise, once `current_tick >= commit_tick` and `acked == true`, sender captures `final_snapshot.handoff_tick == effective_commit_tick`, stops simulating (`CommittedPendingAck`), and retains `final_snapshot` until `CommitAck`. Receiver evaluates using the **exact unified `commit_tick` + `COMPLETED_HANDOFF_CACHE_SKEW_GUARD_TICKS = 30` rule** as `CheckHandoffCommitted`: (1) check `completed_handoffs` FIRST even while `PreFreeze`/`CutoverFrozen` (including staged `MergeSnapshot`/`MergeWalDelta` `completed_handoffs` while in `AwaitingCommitDecision`), (2) check actively simulated live ownership (plus staged merge projectiles while in `AwaitingCommitDecision`, excluding held-aside `CommittedPendingAck` copies) (`live_seq >= handoff_seq`) -> `Committed`, (3) if `ShadowPendingCommit` exists (rejected on freeze or past `prepare_expiry_tick`), atomically purge shadow and convert its reserved slot into `CompletedHandoffEntry { handoff_id, handoff_seq, commit_tick: msg.commit_tick, completed_tick: receiver_tick, accepted: false }` -> `NotCommitted` (else promote on valid non-frozen shadow, record `commit_tick: msg.commit_tick`, `last_simulated_tick = effective_commit_tick`, and reply `Committed`), (4) if absent, return `Unknown` when `receiver_tick + COMPLETED_HANDOFF_CACHE_SKEW_GUARD_TICKS >= msg.commit_tick + COMPLETED_HANDOFF_CACHE_TTL_TICKS` (`>= msg.commit_tick + 1170`), else `NotCommitted` even if cache is full (insert tombstone if slot available). |
| **4. `CommitAck`** | Receiver → Sender | `{ handoff_id, handoff_seq, status: HandoffCommittedStatus }` | `completed_handoffs` evicts strictly when `receiver_tick > entry.commit_tick + COMPLETED_HANDOFF_CACHE_TTL_TICKS + COMPLETED_HANDOFF_CACHE_SKEW_GUARD_TICKS` (`> entry.commit_tick + 1230`; `COMPLETED_HANDOFF_CACHE_TTL_TICKS = 1200`, `COMPLETED_HANDOFF_CACHE_MAX_ENTRIES = 4096`). Sender promotes on `Committed`, unfreezes `final_snapshot` and resumes ownership **only** on `NotCommitted` (never deleting a live projectile with `handoff_seq > ob.handoff_seq`), and **fails closed (discards without rollback)** on `Unknown`! |
| **3b. `Abort`** | Sender → Receiver | `{ handoff_id, handoff_seq, reason: HandoffRejectReason }` | Sent on sender-side timeout, remaining-lease failure, or cancellation. Receiver purges `ShadowPendingCommit` (releasing its reserved cache slot) without ever simulating it. |

### 3.1 Ownership Fence Rules

- **Sender Fence:** Sender MUST NOT stop simulating before `commit_tick` with `acked == true`, MUST enforce `current_tick + 180 <= prepare_expiry_tick` prior to emitting `Commit`, and MUST ONLY resume simulation from `CommittedPendingAck` upon `CommitAck { status: NotCommitted }` or a new return handoff (`NET-02`). On `CommitAck { status: Unknown }`, sender MUST discard fail-closed (never roll back).
- **Receiver Fence:** Receiver MUST NOT integrate `position`, decrement `ttl_ticks`/`fuse_remaining_ticks`, or evaluate hits while in `ShadowPendingCommit`. Only a non-expired `Commit` promotes ownership.
- **Duplicate/Stale `Prepare`:** Receiver tracks active/recent `handoff_id` values and rejects duplicate or expired `Prepare` requests with `Ack { accepted: false }`.

---

## 4. Cross-Boundary Kinematics & `event_id` Deduplication

1. **Zero-Snap Dilation Blend:** `Prepare`, `Ack`, and `Commit` MUST NOT rewrite `ProjectileActor.position` or `velocity`. Both Arbiters evaluate the exact fixed-point `(low_arbiter_id -> high_arbiter_id)` `compute_blend_dilation` equation (`../engine/spatial-arbiter/kinematic-dilation.md` §4) over the shared `topology_epoch` seam so velocity remains continuous across the ownership flip.
2. **`event_id` Idempotency (`../engine/spatial-arbiter/idempotency-ledger.md`):**
   - Impact relays (`OpaqueRelay`) generated by a projectile carry deterministic `(event_id, target_id)` keys recorded in the receiving Arbiter's bounded `EventIdempotencyLedger`.
   - RUDP retransmissions or boundary race hits deduplicate safely (`Duplicate`) or fail closed on bucket saturation (`Overflow`, `MEM-02`).

---

## 5. Failure Modes & Timeout Cleanup

| Failure Window | Deterministic Recovery |
| :--- | :--- |
| **`Ack` fails or violates remaining lease** | If `current_tick + 180 > prepare_expiry_tick` when ready to commit, sender emits `Abort`, keeps/cancels the projectile locally, and never risks sending an expiring `Commit`. |
| **`Commit` lost after `Ack` or late past `prepare_expiry_tick`** | Sender retries `Commit` over RUDP up to `COMMIT_ACK_RETRY_TICKS = 180`, then emits `ArbiterControlMessage::HandoffStatusQuery { handoff_id, handoff_seq, entity_id, commit_tick, peer_arbiter_id }`. Controller follows its ABA-free transitive `merged_successor` table (`>= COMPLETED_HANDOFF_CACHE_TTL_TICKS + COMPLETED_HANDOFF_CACHE_SKEW_GUARD_TICKS`, `1230` ticks, never-reused `arbiter_id`s) to the live successor (returning `HandoffPeerStatus::ReceiverDead` if crashed or retired without successor). For a live peer, Controller sends `ControllerCommand::CheckHandoffCommitted { handoff_id, handoff_seq, entity_id, commit_tick }` in Step 2 (BEFORE Step 4), evaluated identically to direct `Commit`: (1) check `completed_handoffs` (even while `PreFreeze`/`CutoverFrozen`, including staged `MergeSnapshot`/`MergeWalDelta` `completed_handoffs` while in `AwaitingCommitDecision`), (2) check actively simulated live ownership (plus staged merge projectiles while in `AwaitingCommitDecision`, excluding held-aside `CommittedPendingAck` copies) with `live_seq >= handoff_seq` -> `Committed`, (3) if a shadow exists, purge it and convert its reserved slot into `CompletedHandoffEntry { handoff_id, handoff_seq, commit_tick, completed_tick: receiver_tick, accepted: false }` -> `NotCommitted`, (4) if absent, return fail-closed `Unknown` when `receiver_tick + COMPLETED_HANDOFF_CACHE_SKEW_GUARD_TICKS >= commit_tick + COMPLETED_HANDOFF_CACHE_TTL_TICKS` (`>= commit_tick + 1170`), else `NotCommitted` even if cache is full (insert tombstone if slot available). On `HandoffPeerStatus::Unknown` or `CommitAck { status: Unknown }`, sender fails closed and discards the projectile without rollback. |
| **Sender crashes mid-handoff** | Mesh Controller broadcasts `ControllerCommand::AbortPendingHandoffs` (`arbiter-crash.md`); receiver immediately purges all `ShadowPendingCommit` entries with `snapshot.source_arbiter_id == crashed_arbiter_id`. |
| **Topology epoch mismatch** | If `snapshot` arrives during a concurrent split/merge drain, receiver rejects (`Ack { accepted: false }`) or routes per active drain window (`split.md`, `merge.md`); uncommitted transfers never promote across unresolved epoch mismatches. |
