# Edge Node Crash Failover Protocol

- **Status:** Normative (Phase 2)
- **Authority:** [`ADR-0003`](../decisions/0003-engine-game-boundary.md), [`ADR-0004`](../decisions/0004-canonical-binary-wire-encoding.md), [`ADR-0006`](../decisions/0006-transport-and-spec-versioning.md)
- **Invariants:** `MEM-01`, `NET-01`, `NET-03`, `BOUND-01`
- **Referenced Schemas:** [`EdgeNodeRegistration`](../schemas/engine/envelopes.yaml), [`SessionMapping`](../schemas/engine/envelopes.yaml), [`AuthRequest`](../schemas/engine/client_wire.yaml), [`AuthResult`](../schemas/engine/client_wire.yaml), [`EdgeEnvelope`](../schemas/engine/client_wire.yaml)

---

## 1. Purpose

Unlike Spatial Arbiters, Edge Nodes hold **no authoritative simulation state**. When an Edge Node process crashes, all `EntityRecord` state remains intact on the owning Spatial Arbiter. This protocol enables affected clients to reconnect to a healthy Edge Node and resume control of their live `EntityId` within seconds without respawning.

---

## 2. Failure Detection & Session Orphaning

1. **Heartbeat Contract (`../engine/meta-platform/session-manager.md`):** Every registered Edge Node (`EdgeNodeRegistration`) writes a Redis liveness heartbeat every **`2` seconds** with a **`6`-second TTL** (`3` missed beats).
2. **Bulk Orphaning:** When `edge:{edge_node_id}:heartbeat` expires:
   - Meta Session Manager marks `edge_node_id` dead and bulk-transitions every `SessionMapping` referencing `edge_node_id` to `Orphaned` (retaining each mapping for a **`300`-second** grace TTL).
   - For each distinct `arbiter_id` hosting affected entities, Meta publishes `ControllerCommand::EdgeNodeDead { event_id, issued_tick, edge_node_id, affected_entities }` via Mesh Controller (rejecting commands past `issued_tick + EVENT_DEDUPE_TTL_TICKS` as `Expired`, and deduplicating strictly by `event_id` in the transferable `EventDedupeRing`).
3. **Guarded Arbiter Pause / Fuse:** Upon receiving `ControllerCommand::EdgeNodeDead`, each owning Spatial Arbiter checks `entity.core.edge_node_id == Some(cmd.edge_node_id)` BEFORE acting (ignoring stale/late crash notices after fast-path failover already moved `edge_node_id` to a healthy Edge!). For matching entities:
   - Halts outbound `DownstreamPayload` RUDP traffic to the dead Edge Node's `edge_udp_endpoint`.
   - For player entities: arms `EntityCore.logout_fuse_ticks = Some(live_config.logout_fuse_ticks)` (default `3600` ticks = `60`s) while keeping the entity simulated in-world.
   - For AI Node entities (`AiNodeRegistration`): transitions affected external commander entities to passive/local fallback (`../engine/ai-node/protocol.md` §5).

---

## 3. Client Reconnect & `ResumeSession` Flow

1. **Client Detection & Backoff:** The client detects WebSocket drop (TCP RST or 15s keepalive timeout) and reconnects to the regional Edge pool load balancer using **jittered exponential backoff** (`0.5–1.5s` initial delay, capped at `10s`) to prevent reconnect storms.
2. **Resume Request:** The client opens a new binary WebSocket (`../engine/edge-node/wire-protocol.md`) to an alternate healthy Edge Node and sends `ClientControlPayload::ClientHello` with:
   - `account_token` (valid authenticated credential)
   - `protocol_version`
   - `resume_session_id: Some(prior_session_id)`
3. **Fast-Path Orphan Claim & `SessionMapping` Update:**
   - The new Edge Node verifies the credential with Meta Session Manager.
   - Because `SessionMapping` is marked `Orphaned` for `prior_session_id` (and `account_id` matches), Meta skips live-owner conflict checks, atomically updates `SessionMapping.edge_node_id` to the new Edge Node's ID, clears the `Orphaned` flag, and returns `(entity_id, arbiter_id, data_epoch)`.
4. **Arbiter Downstream Route Switch:**
   - The new Edge Node sends `EdgeControlMessage::ClaimSessionRoute { entity_id, session_id, edge_node_id, edge_udp_endpoint, topology_epoch }` (`WireMessageType::EDGE_CONTROL_MESSAGE`, `RudpChannel::ReliableUnordered`, authenticated with `MeshAuthHeader`, `NET-03`) to `arbiter_id` to claim downstream routing for `entity_id`.
   - The Arbiter clears `EntityCore.logout_fuse_ticks = None`, atomically swaps both `EntityCore.edge_node_id` and `EntityCore.edge_udp_endpoint`, and pushes a full `DownstreamPayload::EntityDelta` + `DilationTelemetry` + `TopologyUpdate` bootstrap to `edge_udp_endpoint`.
5. **Proxy Reconstruction & Resumption:**
   - The new Edge Proxy Actor ensures `data_epoch` assets are loaded (`data-epoch-rollout.md`), initializes its 60Hz prediction state (`../engine/edge-node/prediction-rollback.md`), resets per-session anti-cheat accumulators cleanly, and emits `EdgeEnvelope::AuthResponse(AuthResult { status: Ok, ... })` followed by the bootstrap `EdgeEnvelope::WorldSnapshot`.

---

## 4. Stale Orphan Expiry

- **Logout Fuse Expiry (`60s` default):** If the player does not reconnect before `logout_fuse_ticks` elapses, the Arbiter despawns `entity_id` and emits `DownstreamPayload::EntityDespawn { observer_entity_id, entity_id, server_tick }`.
- **Session Mapping Expiry (`300s`):** If `resume_session_id` arrives after the `300s` orphan TTL or after the entity despawned, resume is rejected (or falls back cleanly to a fresh Spawn Handshake per `spawn-and-logout.md`).
