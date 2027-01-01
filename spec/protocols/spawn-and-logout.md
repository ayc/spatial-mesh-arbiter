# Spawn & Logout Lifecycle Protocol

- **Status:** Normative (Phase 2)
- **Authority:** [`ADR-0003`](../decisions/0003-engine-game-boundary.md), [`ADR-0004`](../decisions/0004-canonical-binary-wire-encoding.md), [`ADR-0006`](../decisions/0006-transport-and-spec-versioning.md)
- **Invariants:** `DET-01`, `NO-IO-01`, `MEM-01`, `NET-01`, `NET-03`, `NET-04`, `BOUND-01`
- **Referenced Schemas:** [`engine.client_wire`](../schemas/engine/client_wire.yaml), [`engine.envelopes`](../schemas/engine/envelopes.yaml), [`engine.entity_core`](../schemas/engine/entity_core.yaml)

---

## 1. End-to-End Spawn Handshake

The Spawn Handshake bootstraps a client session onto a Spatial Arbiter without performing database I/O inside the 60Hz tick loop (`NO-IO-01`):

1. **Client → Edge (`ClientHello`):** Client opens a single binary WebSocket (`../engine/edge-node/wire-protocol.md`) and sends `ClientEnvelope` (`ClientLane::Control`) containing `ClientControlPayload::ClientHello(AuthRequest)` with `account_token`, `client_build`, `protocol_version`, and `resume_session_id: None`.
2. **Edge → Meta Auth & Token Validation (`T2-04` Resolution):**
   - `account_token` is an **Ed25519-signed short-lived opaque UTF-8 compact JWS (RFC 7515) token** (`3600s` / 1-hour TTL) carrying `(sub: account_id, jti: uuid, iat, exp, key_id)`. Edge verifies the Ed25519 signature locally against cached Meta public JWKS/keys, checks `session:revoked:{jti}` in Redis (or local invalidation broadcast), and enforces single-use rotating `refresh_token` exchange (`ClientControlPayload::AuthRefresh`, returning rotated tokens in `AuthResult.{new_access_token, new_refresh_token, expires_in_secs}`, `SHA-256`-hashed in Postgres/Redis with `30`-day max chain lifetime; replay of a consumed refresh token revokes the entire chain and disconnects the session).
   - Meta enforces login rate limit (`10/min` → `AuthStatus::RateLimited`) and single concurrent session per `account_id` (`AuthStatus::SessionConflict` or prior teardown).
3. **Meta Off-Tick Entity Construction (`../engine/meta-platform/spawn-handshake.md`):**
   - Meta allocates a fresh generational `EntityId` (never reused without generation increment).
   - Meta calls `build_initial_entity(character_id, zone_id)` (`../engine/game-plugin/interface.md`) to obtain `(EntityCore, game_ext: bytes)`.
   - Meta queries the Mesh Controller R-Tree (`../engine/mesh-controller/rtree-topology.md`) for the target `arbiter_id` owning `EntityCore.position`.
4. **Epoch Alignment & Idempotent `SpawnEntity`:**
   - Meta aligns `data_epoch` with the target Arbiter (`RetryableEpochLag` retry if the Arbiter lags by 1 epoch during an active rollout; `data-epoch-rollout.md`).
   - Meta dispatches `MeshInternalEvent::SpawnEntity { event_id, issued_tick, snapshot: SoftStateSnapshot, spawn_metadata }` (`entity_id`, `core` initialized with `archetype_id = 0` or spawn value, `edge_node_id`, `edge_udp_endpoint`, `session_id`, `last_acked_client_seq = 0`, `handoff_seq = 0` on fresh login or preserved `handoff_seq + 1` on instance transfer, `logout_fuse_ticks = None`, `pinned_data_epoch = snapshot.data_epoch`, `game_ext`, `snapshot_tick`, `data_epoch`) to `arbiter_id`. The Arbiter enforces bounded `issued_tick` skew/TTL (`issued_tick > current_tick + MAX_FUTURE_SKEW_TICKS` or `current_tick >= issued_tick + EVENT_DEDUPE_TTL_TICKS` rejected as `Expired`), deduplicates strictly by `event_id` in `EventDedupeRing` (`EVENT_DEDUPE_CAPACITY = 8192`, `EVENT_DEDUPE_TTL_TICKS = 3600`) plus active `entities.contains_key(&entity_id)`, invokes `on_entity_spawned` when present, and replies with `SpawnEntityResult { event_id, entity_id, accepted, reject_reason }` (`SpawnRejectReason`: `None = 0`, `CellFull = 1`, `InvalidPayload = 2`, `EpochMismatch = 3`, `AlreadyExists = 4`, `InternalError = 5`, `Expired = 6`; duplicate redelivery replays the original idempotent `SpawnEntityResult`) (`WireMessageType::SPAWN_ENTITY_RESULT = 16`).
5. **Arbiter Insertion & Session Commit:**
   - Target Arbiter inserts `EntityRecord` into its ascending `EntityId` map at the start of its next 60Hz tick (`DET-02`).
   - Meta writes `SessionMapping { session_id, account_id, entity_id, edge_node_id, arbiter_id, topology_epoch, handoff_seq, data_epoch, status: SessionStatus::Active, created_tick }`.
6. **Edge → Client (`AuthResponse` + Initial `WorldSnapshot`):**
   - Edge sends `EdgeEnvelope::AuthResponse(AuthResult { status: Ok, session_id, entity_id, data_epoch, server_tick, heartbeat_interval_ms, new_access_token, new_refresh_token, expires_in_secs })`.
   - Arbiter begins streaming `DownstreamPayload::EntityDelta` / `DilationTelemetry` to `EntityCore.edge_udp_endpoint`; Edge Proxy pushes the initial `EdgeEnvelope::WorldSnapshot`.

---

## 2. Safe-Zone vs. Wilderness Logout (`engine.logout` `"0x0002"`)

Logout is an engine-owned session lifecycle protocol (`ADR-0003` §6.5):

### 2.1 Initiation (`"0x0002"`)
1. Client sends `ClientEnvelope` on `ClientLane::Control` with `intent_id = EngineIntentId.LOGOUT` (`"0x0002"`) and payload `ClientControlPayload::RequestLogout { client_seq }`.
2. Edge Proxy verifies active session state, determines `is_safe_zone: bool` from authoritative zone geometry (never trusting client claims), and sends `ActionProposal` carrying `EngineAction::InitiateLogout { is_safe_zone }` over `RudpChannel::ReliableUnordered` (`MeshAuthHeader`, `NET-03`) to the owning Arbiter.

### 2.2 Path A — Safe-Zone Instant Logout (`is_safe_zone == true`)
1. At the next 60Hz tick, the Arbiter validates ownership of `entity_id`, removes `EntityRecord` immediately (emitting any template-triggered persistence via `HardEventRecord` off-tick), and sends `DownstreamPayload::EntityDespawn { observer_entity_id: entity_id, entity_id, server_tick }` to the owning Edge Proxy (plus per-observer `EntityDespawn { observer_entity_id, entity_id, server_tick }` to every observing entity whose interest set included `entity_id`).
2. Edge Proxy notifies Meta Session Manager to delete `SessionMapping`, sends `EdgeEnvelope::LogoutComplete { reason }` to the client, and closes the WebSocket cleanly.

### 2.3 Path B — Wilderness Logout Fuse (`is_safe_zone == false`)
1. Arbiter arms the engine-owned logout fuse (`EntityCore.logout_fuse_ticks = Some(live_config.logout_fuse_ticks)`, default `3600` ticks = `60`s, decremented once per fixed 60Hz tick and preserved across handoff, split, and merge) while keeping the entity simulated in-world (`EntityCore.is_active == true`).
2. Edge Proxy informs the client of the pending countdown (client may disconnect or wait; if the client reconnects or resumes before fuse expiry via `AuthRequest { resume_session_id }`, the Arbiter clears `EntityCore.logout_fuse_ticks = None` and retains the entity).
3. On fuse expiry (`logout_fuse_ticks == Some(0)`) without reconnect/cancellation:
   - Arbiter despawns `entity_id` and emits `DownstreamPayload::EntityDespawn { observer_entity_id: entity_id, entity_id, server_tick }` (plus per-observer `EntityDespawn` to nearby observers).
   - Meta Session Manager cleans up `SessionMapping`.
   - If the client WebSocket remained open, Edge sends `EdgeEnvelope::LogoutComplete { reason }` and closes the socket.
