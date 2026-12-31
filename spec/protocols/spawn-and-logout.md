# Spawn & Logout Lifecycle Protocol

- **Status:** Normative (Phase 2)
- **Authority:** [`ADR-0003`](../decisions/0003-engine-game-boundary.md), [`ADR-0004`](../decisions/0004-canonical-binary-wire-encoding.md), [`ADR-0006`](../decisions/0006-transport-and-spec-versioning.md)
- **Invariants:** `DET-01`, `NO-IO-01`, `MEM-01`, `NET-01`, `NET-03`, `NET-04`, `BOUND-01`
- **Referenced Schemas:** [`engine.client_wire`](../schemas/engine/client_wire.yaml), [`engine.envelopes`](../schemas/engine/envelopes.yaml), [`engine.entity_core`](../schemas/engine/entity_core.yaml)

---

## 1. End-to-End Spawn Handshake

The Spawn Handshake bootstraps a client session onto a Spatial Arbiter without performing database I/O inside the 60Hz tick loop (`NO-IO-01`):

1. **Client → Edge (`ClientHello`):** Client opens a single binary WebSocket (`../engine/edge-node/wire-protocol.md`) and sends `ClientEnvelope` (`ClientLane::Control`) containing `ClientControlPayload::ClientHello(AuthRequest)` with `account_token`, `client_build`, `protocol_version`, and `resume_session_id: None`.
2. **Edge → Meta Auth Check:** Edge verifies `protocol_version` (`UnsupportedProtocol` on mismatch) and submits credentials to Meta Session Manager (`../engine/meta-platform/session-manager.md`). Meta enforces:
   - Login rate limit (`10/min` → `AuthStatus::RateLimited`).
   - Single concurrent session per `account_id` (`AuthStatus::SessionConflict` or prior teardown).
   - `GAP(T2-04)`: Exact token format/signing and refresh-rotation rules remain open in [`spec/gaps/T2-04-session-lifecycle-and-auth.md`](../gaps/T2-04-session-lifecycle-and-auth.md).
3. **Meta Off-Tick Entity Construction (`../engine/meta-platform/spawn-handshake.md`):**
   - Meta allocates a fresh generational `EntityId` (never reused without generation increment).
   - Meta calls `build_initial_entity(character_id, zone_id)` (`../engine/game-plugin/interface.md`) to obtain `(EntityCore, game_ext: bytes)`.
   - Meta queries the Mesh Controller R-Tree (`../engine/mesh-controller/rtree-topology.md`) for the target `arbiter_id` owning `EntityCore.position`.
4. **Epoch Alignment & `SpawnEntity`:**
   - Meta aligns `data_epoch` with the target Arbiter (`RetryableEpochLag` retry if the Arbiter lags by 1 epoch during an active rollout; `data-epoch-rollout.md`).
   - Meta dispatches `MeshInternalEvent::SpawnEntity(SoftStateSnapshot)` (`entity_id`, `core`, `game_ext`, `snapshot_tick`, `data_epoch`) to `arbiter_id`.
5. **Arbiter Insertion & Session Commit:**
   - Target Arbiter inserts `EntityRecord` into its ascending `EntityId` map at the start of its next 60Hz tick (`DET-02`).
   - Meta writes `SessionMapping { session_id, account_id, entity_id, edge_node_id, arbiter_id, data_epoch, status: SessionStatus::Active, created_tick }`.
6. **Edge → Client (`AuthResponse` + Initial `WorldSnapshot`):**
   - Edge sends `EdgeEnvelope::AuthResponse(AuthResult { status: Ok, session_id, entity_id, data_epoch, server_tick, heartbeat_interval_ms })`.
   - Arbiter begins streaming `DownstreamPayload::EntityDelta` / `DilationTelemetry`; Edge Proxy pushes the initial `EdgeEnvelope::WorldSnapshot`.

---

## 2. Safe-Zone vs. Wilderness Logout (`engine.logout` `"0x0002"`)

Logout is an engine-owned session lifecycle protocol (`ADR-0003` §6.5):

### 2.1 Initiation (`"0x0002"`)
1. Client sends `ClientEnvelope` on `ClientLane::Control` with `intent_id = EngineIntentId.LOGOUT` (`"0x0002"`) and payload `ClientControlPayload::RequestLogout { client_seq }`.
2. Edge Proxy verifies active session state, determines `is_safe_zone: bool` from authoritative zone geometry (never trusting client claims), and sends `ActionProposal` carrying `EngineAction::InitiateLogout { is_safe_zone }` over `RudpChannel::ReliableUnordered` (`MeshAuthHeader`, `NET-03`) to the owning Arbiter.

### 2.2 Path A — Safe-Zone Instant Logout (`is_safe_zone == true`)
1. At the next 60Hz tick, the Arbiter validates ownership of `entity_id`, removes `EntityRecord` immediately (emitting any template-triggered persistence via `HardEventRecord` off-tick), and sends `DownstreamPayload::EntityDespawn { entity_id }` to the Edge Proxy.
2. Edge Proxy notifies Meta Session Manager to delete `SessionMapping`, sends `EdgeEnvelope::LogoutComplete { reason }` to the client, and closes the WebSocket cleanly.

### 2.3 Path B — Wilderness 60-Second Fuse (`is_safe_zone == false`)
1. Arbiter arms a **`60`-second (`3600`-tick)** logout fuse on the entity while keeping it simulated in-world (`EntityCore.is_active == true`).
2. Edge Proxy informs the client of the pending countdown (client may disconnect or wait; if the client reconnects or resumes before fuse expiry via `AuthRequest { resume_session_id }`, the Arbiter cancels the fuse and retains the entity).
3. On fuse expiry without reconnect/cancellation:
   - Arbiter despawns `entity_id` and emits `DownstreamPayload::EntityDespawn { entity_id }`.
   - Meta Session Manager cleans up `SessionMapping`.
   - If the client WebSocket remained open, Edge sends `EdgeEnvelope::LogoutComplete { reason }` and closes the socket.
