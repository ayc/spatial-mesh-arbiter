# Meta Spawn Handshake & Epoch Alignment

- **Status:** Normative (Phase 2)
- **Authority:** [`ADR-0003`](../../decisions/0003-engine-game-boundary.md), [`ADR-0004`](../../decisions/0004-canonical-binary-wire-encoding.md)
- **Invariants:** `DET-01`, `DET-03`, `NO-IO-01`, `NET-03`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`engine.envelopes`](../../schemas/engine/envelopes.yaml), [`engine.entity_core`](../../schemas/engine/entity_core.yaml), [`engine.client_wire`](../../schemas/engine/client_wire.yaml)

---

## 1. Purpose & Purity Boundary (`NO-IO-01`)

The Spawn Handshake bridges persistent off-tick Meta Platform records and the pure 60Hz Spatial Arbiter loop without ever allowing database queries inside `tick()`.

All persistent loading, coordinate resolution, and `EntityId` allocation happen asynchronously in Meta Platform before the target Arbiter receives a self-contained `SoftStateSnapshot`.

---

## 2. Off-Tick `build_initial_entity` & Spatial Resolution

Upon validating `AuthRequest` (when `resume_session_id` is `None`, or no reclaimable `Orphaned` session exists):

1. **Identity & `EntityId` Allocation:** Meta resolves `(account_id, character_id, zone_id)` and allocates a fresh generational `EntityId` (`session-manager.md` §1.1).
2. **Game Plugin Callback (`ADR-0003`):** Meta invokes the effectful off-tick plugin seam (`../game-plugin/interface.md`):
   ```text
   (core: EntityCore, game_ext: bytes) = build_initial_entity(character_id, zone_id)
   ```
   - `core` carries spatial and kinematic fields (`entity_id`, `position: Vec2F`, `velocity`, `facing`, `move_speed`, `weight`, `time_scale`, `radius`, `is_active`, `movement_class`) in Q32.32 fixed-point (`DET-01`).
   - `game_ext` (`max_len: 4096`) holds opaque template-versioned initialization bytes (`BOUND-01`).
3. **Target Arbiter Lookup:** Meta queries the Mesh Controller R-Tree (`../mesh-controller/rtree-topology.md`) for the unique authoritative `arbiter_id` whose `Rect` owns `core.position` (using R-Tree depth, then lowest `arbiter_id` tie-breaker).

---

## 3. `data_epoch` Alignment & `RetryableEpochLag`

Meta Platform, the target Arbiter, and the Edge Node MUST agree on a compatible `data_epoch` before spawning the entity (`../../protocols/data-epoch-rollout.md`):

1. **Epoch Match:** Meta stamps `SoftStateSnapshot.data_epoch` with the current target `data_epoch` active in the Mesh Controller.
2. **Retained Rollout-Window Tolerance (`RetryableEpochLag`):** If the target Arbiter's `data_epoch` differs from `meta.data_epoch` while remaining inside the Controller's retained active/previous rollout window (supporting non-consecutive publications such as `5 -> 7`), Meta treats this as **`RetryableEpochLag`** and retries spawn placement with bounded backoff until the Arbiter swaps or a bounded timeout elapses.
3. **Unrecoverable Epoch Drift:** If the target Arbiter's `data_epoch` falls outside the Controller's retained rollout window or the retry budget expires, spawn MUST fail closed cleanly so clients never enter simulation with mismatched game definitions.

---

## 4. `MeshInternalEvent::SpawnEntity` & `AuthResult`

1. **Spawn Envelope Dispatch (`NET-03`):** Meta derives a fresh deterministic `event_id: uuid`, constructs `SoftStateSnapshot { entity_id, core, game_ext, snapshot_tick, data_epoch }` (initializing `core.archetype_id = 0` or spawn value, `core.edge_node_id`, `core.edge_udp_endpoint`, `core.session_id`, `last_acked_client_seq = 0`, `handoff_seq = 0` on fresh login or preserved `handoff_seq + 1` on instance transfer, `logout_fuse_ticks = None`, `pinned_data_epoch = snapshot.data_epoch`), and delivers `MeshInternalEvent::SpawnEntity { event_id, issued_tick, snapshot, spawn_metadata }` exclusively over **directly addressed mTLS 1.3 authenticated Meta-to-Arbiter TCP** (`target_arbiter.tcp_endpoint`, cluster-internal CA role-scoped client certs per `NET-03` / `ADR-0006` §2.1, 4-byte `u32` LE length prefix + `WireMessageType::MESH_INTERNAL_EVENT = 20`, **rejected on RUDP**, with Meta durable outbox retry and Arbiter `EventDedupeRing` deduplication on `event_id`).
2. **Arbiter Ingress, `on_entity_spawned` & Idempotent `SpawnEntityResult`:** At the start of its next 60Hz tick, the target Arbiter rejects commands outside `issued_tick` bounds (`issued_tick > current_tick + MAX_FUTURE_SKEW_TICKS` or `current_tick >= issued_tick + EVENT_DEDUPE_TTL_TICKS`) or blocked by global/per-entity `EventDedupeRing` latch with **`SpawnRejectReason::Expired` (`6`)**, deduplicates `SpawnEntity` strictly by `event_id` in `EventDedupeRing` (`EventDedupeEntry`, `42` bytes carrying `outcome_code: u16`; `EVENT_DEDUPE_CAPACITY = 8192`, `EVENT_DEDUPE_TTL_TICKS = 3600`, plus active `entities.contains_key(&entity_id)` guard), verifies `snapshot.data_epoch <= current_data_epoch` (or retained pinned epoch / staged retry; **if the Arbiter is `Draining`, `CutoverFrozen` (`freeze_all` or `snapshot.core.position` inside `child_bounds`), in `AwaitingCommitDecision` holding staged Split/Merge bounds covering `snapshot.core.position` (or staged `entity_id`), no longer owns `snapshot.core.position`, or encounters a `data_epoch` mismatch, it MUST NOT forward `SpawnEntity` over RUDP or another Arbiter's Meta listener — instead it replies `SpawnEntityResult { event_id, entity_id, accepted: false, reject_reason: SpawnRejectReason::EpochMismatch (3) }` WITHOUT inserting into `EventDedupeRing`, so Meta refreshes the Mesh Controller R-Tree / `current_data_epoch`, atomically rebinds any game-plugin durable transfer record to `$new_arbiter_id` verifying `rows_affected == 1` and cancelling dispatch if `0`, and re-dispatches the same `event_id` directly over mTLS TCP to the authoritative owner — NEVER rolling back an instance transfer on `EpochMismatch`!**; similarly, for `GameMetaCommand` (whose `payload` is opaque and exposes only `entity_id`, `BOUND-01`), the Arbiter MUST refuse/close the Meta TCP request WITHOUT inserting into `EventDedupeRing` and WITHOUT invoking `apply_meta_command` whenever (a) `entity_id != 0` and the Arbiter is NOT `Active` or NOT the actively simulating authoritative owner of `entity_id` (i.e., `entity_id` is absent from `entities`, frozen under `CutoverFrozen`, held aside in outbound `CommittedPendingAck`, staged in `AwaitingCommitDecision`, held in inbound `ShadowPendingCommit`, `Draining`, or departed at any prior tick/volume!), OR (b) `entity_id == 0` (cell-scoped opaque command) and the Arbiter is in `CutoverFrozen`, `Draining`, or `AwaitingCommitDecision` (unconditional fail-closed pause), so Meta's durable outbox refreshes routing and re-dispatches the same `event_id` over mTLS TCP once ownership is live (or lets timeout/crash reconciliation refund cleanly if the entity has logged out with no live owner) — **and for any `GameMetaCommand` linked to a `transactions.pending` row, Meta MUST atomically commit `UPDATE transactions.pending SET arbiter_id = $new_arbiter_id WHERE tx_id = $tx_id AND status = 'PENDING'` and verify `rows_affected == 1` strictly BEFORE transmitting to `$new_arbiter_id` (independent of whether `$new_arbiter_id` later accepts or refuses; if `rows_affected == 0`, cancel dispatch immediately so an already-refunded or confirmed transaction is never executed)!**), inserts `EntityRecord { core, game_ext }` into its ascending `EntityId` map (`DET-02`), invokes `on_entity_spawned(ctx, entity_id, core, ext, spawn_metadata)` when present, records `outcome_code` (`0` = accepted, `SpawnRejectReason + 1` = rejected) in `EventDedupeRing`, emits `SpawnEntityResult { event_id, entity_id, accepted, reject_reason }` (`SpawnRejectReason`: `None = 0`, `CellFull = 1`, `InvalidPayload = 2`, `EpochMismatch = 3`, `AlreadyExists = 4`, `InternalError = 5`, `Expired = 6`; `WireMessageType::SPAWN_ENTITY_RESULT = 16`) back to Meta, and initializes downstream replication to `core.edge_udp_endpoint`. Duplicate redelivery of the same `event_id` replays the exact stored `outcome_code` as an idempotent `SpawnEntityResult` without re-inserting or re-invoking `on_entity_spawned`. **Fail-closed `Expired` rule (`ADR-0007`):** Meta MUST NOT treat `SpawnRejectReason::Expired` (`6`) as proof of non-spawn and MUST NOT automatically roll back an instance transfer; reconcile out-of-band or keep the session quarantined until verified.
3. **Session & Client Bootstrap:** Meta commits `SessionMapping { session_id, account_id, entity_id, edge_node_id, arbiter_id, topology_epoch, handoff_seq, data_epoch }` and instructs the Edge Node to return `EdgeEnvelope::AuthResponse(AuthResult)` with:
   - `status: AuthStatus::Ok`
   - `session_id: Some(...)`, `entity_id: Some(...)`
   - `data_epoch`, `server_tick`, `heartbeat_interval_ms`
4. **Initial Snapshot:** The Edge Proxy Actor routes future proposals to `arbiter_id` and immediately pushes the initial `EdgeEnvelope::WorldSnapshot` to the client (`../../protocols/spawn-and-logout.md`).
