# Edge Proxy Actor & Mesh Routing

- **Status:** Normative (Phase 2)
- **Authority:** [`ADR-0003`](../../decisions/0003-engine-game-boundary.md), [`ADR-0004`](../../decisions/0004-canonical-binary-wire-encoding.md), [`ADR-0006`](../../decisions/0006-transport-and-spec-versioning.md)
- **Invariants:** `DET-01`, `DET-02`, `MEM-01`, `MEM-02`, `NET-01`, `NET-03`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`engine.envelopes`](../../schemas/engine/envelopes.yaml), [`engine.client_wire`](../../schemas/engine/client_wire.yaml), [`engine.primitives`](../../schemas/engine/primitives.yaml), [`engine.config`](../../schemas/engine/config.yaml)

---

## 1. Proxy Actor Identity & Registration

Each Edge Node process registers with the Meta Session Manager using `EdgeNodeRegistration` (`edge_node_id`, `tcp_endpoint`, `udp_endpoint`, `ws_public_endpoint`, `capacity_sessions`) and maintains a 2-second heartbeat against a 6-second TTL (`../meta-platform/session-manager.md`).

Inside the Edge Node, each authenticated client connection owns one **Proxy Actor** bound to a `SessionMapping`:

- `session_id: uuid` — Unique session token issued during auth.
- `account_id: uuid` — Verified persistent account identity (never trusted from client frames).
- `entity_id: EntityId` — Authoritative generational simulation ID assigned at spawn.
- `arbiter_id: u32` — Current authoritative Spatial Arbiter owning `entity_id`.
- `data_epoch: u32` — Active immutable asset/balance dictionary version.

The Proxy Actor acts strictly as a **dual-routing gateway**: `Action` intents route over authenticated RUDP to a single owning Spatial Arbiter, while `Meta` lane payloads route asynchronously to Meta Platform.

---

## 2. R-Tree Routing Cache & Epoch Convergence

Each Proxy Actor maintains a local spatial routing cache derived from Controller R-Tree state:

1. **Cached Topology State:** Current `topology_epoch`, `handoff_seq`, owning `arbiter_id` + `udp_endpoint`, local cell `bounds: Rect`, local `dilation_factor: q32_32`, and adjacent `NeighborRegion` entries (`arbiter_id`, `bounds`, `udp_endpoint`, `tcp_endpoint`, `dilation_factor`).
2. **Pull-on-Advance Discovery & Per-Entity `handoff_seq`-First Fence:** Edge Nodes do not receive global fan-out broadcasts from the Mesh Controller on every split/merge. For per-entity `TopologyUpdate` / handoff redirects (`target_entity_id: Some(id)`), the Proxy Actor **MUST accept** the update whenever `msg.handoff_seq > current.handoff_seq`, **even if** `msg.topology_epoch < current.topology_epoch`. Equal-`handoff_seq` ties unify with Meta via **`(handoff_seq DESC, topology_epoch DESC, new_arbiter_id DESC)`** (where `new_arbiter_id` is `redirect_arbiter_id` if `Some`, else `source_arbiter_id`). For cell-wide updates (`target_entity_id: None`, `handoff_seq = 0`), it applies only to Proxy Actors currently attached to `source_arbiter_id` and fences by `topology_epoch`.
3. **Single-Owner Upstream Rule:** For any tick, the Proxy Actor sends `ActionProposal` packets to **one** owning Arbiter only. If a proposal arrives at an Arbiter with a stale `topology_epoch`, that Arbiter forwards it to the current owner during the drain window (`../../protocols/split.md`, `../../protocols/merge.md`).

---

## 3. Upstream Validation & RUDP Dispatch (`NET-03`)

### 3.1 Pure Game Intent Validation

For every `ClientEnvelope` on `ClientLane::Action` with `intent_id >= EngineIntentId.GAME_INTENT_MIN` (`"0x0100"`):

1. Edge invokes the pure plugin callback `validate_game_intent(intent_id, game_payload, actor_id)` (`../game-plugin/interface.md`).
2. On error, Edge MUST emit `EdgeEnvelope::Reject(EdgeReject)` with `RejectReason::UnknownIntent` (or mapped validation error) and MUST NOT transmit an `ActionProposal` to the Arbiter.
3. On success, Edge wraps the validated payload in `ActionProposal { event_id, entity_id, client_seq, client_tick, topology_epoch, data_epoch, action: EngineAction::GameIntent { intent_id, payload } }`.

### 3.2 Engine-Owned Actions

- `EngineIntentId.MOVEMENT` (`"0x0001"`): Steps local prediction (`prediction-rollback.md`) from `ClientMovementInput` and emits `EngineAction::Movement { client_seq, position, velocity, facing, aim_x, aim_y, flags }` inside `ActionProposal` (both Edge and Arbiter MUST explicitly reject with `RejectReason::MalformedFrame` if `Movement.client_seq != ActionProposal.client_seq`).
- `EngineIntentId.LOGOUT` (`"0x0002"`): Emits `EngineAction::InitiateLogout { is_safe_zone }` where `is_safe_zone` is derived from server-known zone bounds (never client-supplied).
- **Session Route Failover (`EdgeControlMessage`):** On spawn or Edge crash resume (`../../protocols/edge-crash.md`), Edge sends `EdgeControlMessage::ClaimSessionRoute { entity_id, session_id, edge_node_id, edge_udp_endpoint, topology_epoch }` (over `WireMessageType::EDGE_CONTROL_MESSAGE`, `RudpChannel::ReliableUnordered`) so the Arbiter updates `EntityCore.edge_node_id` and `EntityCore.edge_udp_endpoint` for `entity_id`; on graceful disconnect Edge emits `EdgeControlMessage::ReleaseSessionRoute`.

### 3.3 Authenticated Intra-Mesh RUDP

All `ActionProposal` packets sent from Edge to Arbiter MUST be framed per `ADR-0004` and prefixed with the canonical 69-byte `MeshAuthHeader` (`ADR-0006` §2.2):

- `RudpChannel::Unreliable` (`0`) for `EngineAction::Movement` (no retransmission; latest-wins coalescing).
- `RudpChannel::ReliableUnordered` (`1`) for `EngineAction::GameIntent` and `EngineAction::InitiateLogout` (retransmitted until `ack_seq`/`ack_bits` or terminal downstream outcome).
- `hmac_tag` covers `header[0..37] || payload_bytes` using the active `auth_epoch` key.

### 3.4 Pending Discrete Proposal Timeout & Late-Success Reconciliation

The Proxy Actor tracks in-flight discrete proposals by `event_id` in a bounded map (`MEM-01`). `RejectReason::TopologyChanged` is a **retryable redirect** per `NET-01`: Edge refreshes its route and retries rather than clearing pending state into a terminal client failure. If neither `DownstreamPayload::ActionAck` nor a terminal `DownstreamPayload::ActionFailed` arrives within the configured retry timeout (default `18` ticks / `300 ms`), Edge cancels local optimistic feedback, moves `event_id` to a bounded `recently_expired_proposals` cache (TTL >= `SPLIT_CUTOVER_TIMEOUT_TICKS + MAX_EVENT_AGE_TICKS`, i.e., `660` ticks), and notifies the client. If a late outcome arrives for a cached `event_id` after a 600-tick cutover: a late `ActionAck` reconciles the client by emitting `Ack` / authoritative delta sync (suppressing stale error UI); a late `ActionFailed(TopologyChanged)` is suppressed silently; any other late `ActionFailed` reconciles client optimism cleanly.

---

## 4. Downstream Fan-Out & `WorldSnapshot` Assembly

The Proxy Actor consumes `DownstreamPayload` variants from its owning Arbiter and fans them out to the client over the WebSocket:

| `DownstreamPayload` | Edge Proxy Action | Outbound `EdgeEnvelope` |
| :--- | :--- | :--- |
| `EntityDelta` | Route by `observer_entity_id` to the target Proxy Actor, suppress stale updates **per subject `entity_id`** (`server_tick < last_tick[entity_id]`), reconcile prediction (`prediction-rollback.md`), quantize `EntityCore` position/velocity to `NetVec2` (`WireQuantization.NET_COORD_SCALE = 100`) and `facing` to `i32` (`WireQuantization.FACING_QUANTIZED_SCALE = 10000`), carry `game_ext_delta` verbatim (`max_len: 4096`). | `WorldSnapshot` (`EntityDeltaSnapshot`) |
| `EntityDespawn` | Route by `observer_entity_id` (enforcing monotonic `server_tick` **per subject `entity_id`** so an unrelated entity's newer tick can never drop a delayed reliable despawn), remove `entity_id` from that observer's interpolation buffer, and append `entity_id` to snapshot `despawned` list. | `WorldSnapshot.despawned` |
| `ActionAck` | Route by `observer_entity_id`, clear pending `event_id` entry; commit client-visible confirmation if needed. | `Ack` (or state delta) |
| `ActionFailed` | Route by `observer_entity_id`. If `reason_code == RejectReason::TopologyChanged` (`12`), treat as a **retryable redirect** (refresh route & retry, keeping pending state). Otherwise clear pending `event_id` entry, roll back optimistic client prediction, map `reason_code` to `RejectReason`, and forward `game_reason_code` verbatim. | `Reject(EdgeReject)` |
| `GameNotification` | Forward opaque `NotificationFrame.payload` targeting `entity_id` without inspection (`BOUND-01`). | `MetaResponse` / game notification frame |
| `DilationTelemetry` | Update cached `dilation_factor` and `entity_count`; forward inside `WorldSnapshot.dilation_factor`. | `WorldSnapshot.dilation_factor` |
| `TopologyUpdate` | If `target_entity_id == Some(id)`, accept when `handoff_seq > current.handoff_seq` (even if `topology_epoch < current.topology_epoch`) and break ties by `(handoff_seq DESC, topology_epoch DESC, new_arbiter_id DESC)` redirecting only that entity's Proxy Actor; if `None` (`handoff_seq = 0`), scope to Proxy Actors attached to `source_arbiter_id` and fence by `topology_epoch`. | Cache update / upstream redirect |
| `P2pPeerList` | Route by `observer_entity_id` to update that Proxy Actor's bounded P2P visual hint peer table (`p2p-visual-layer.md`). | Internal P2P peer table |

### 4.1 Snapshot Ordering & Bounds (`DET-02`, `MEM-01`)

- Entities inside `EdgeEnvelope::WorldSnapshot.entities` MUST respect the `max_len: 512` bound (`despawned` `max_len: 256`), be emitted in deterministic order (`../spatial-arbiter/interest-management.md`), and be **byte-budgeted** so the complete serialized WebSocket frame (including 8-byte `ADR-0004` header) NEVER exceeds `65536` bytes (self-entity first; overflow splits into follow-up `WorldSnapshot` frames).
- `WorldSnapshot.server_tick` MUST advance monotonically per session; stale out-of-order downstream datagrams with older ticks MUST be discarded without regressing client state.
- When `InitiateLogout` completes at the Arbiter or safe-zone teardown finishes, Edge sends `EdgeEnvelope::LogoutComplete { reason }` and closes the session (`../../protocols/spawn-and-logout.md`).
