# Meta Session Manager & Registry

- **Status:** Normative (Phase 2)
- **Authority:** [`ADR-0002`](../../decisions/0002-event-bus-redpanda.md), [`ADR-0003`](../../decisions/0003-engine-game-boundary.md)
- **Invariants:** `MEM-01`, `NET-01`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`engine.envelopes`](../../schemas/engine/envelopes.yaml), [`engine.client_wire`](../../schemas/engine/client_wire.yaml), [`EntityId`](../../schemas/engine/primitives.yaml)

---

## 1. Engine-Owned Session Registry (`SessionMapping`)

The Meta Platform's Session Manager maintains the canonical active-session registry (backed by Redis) tracking every live player or AI-controlled entity session via `SessionMapping` (`../../schemas/engine/envelopes.yaml`):

| Field | Type | Responsibility |
| :--- | :--- | :--- |
| `session_id` | `uuid` | Unique active network session identifier. |
| `account_id` | `uuid` | Authenticated persistent account identity (never trusted from client input). |
| `entity_id` | `EntityId` | Authoritative 64-bit generational simulation ID (`[0 \| 31-bit index \| 32-bit generation]`). |
| `edge_node_id` | `u32` | Hosting Edge Node (`EdgeNodeRegistration`) or AI Node (`AiNodeRegistration`). |
| `arbiter_id` | `u32` | Current authoritative Spatial Arbiter owning `entity_id`. |
| `topology_epoch` | `u32` | R-Tree topology epoch tie-breaker persisted durably alongside `handoff_seq`. |
| `handoff_seq` | `u64` | Monotonic per-entity ownership transfer counter incremented on every handoff, split promotion, merge promotion, or instance spawn. |
| `data_epoch` | `u32` | Immutable asset/balance dictionary version active for the session. |

### 1.1 Single-Allocator Persistent `EntityId` Rule

Meta Platform is the **sole allocator** of persistent player and NPC `EntityId` values (`BOUND-01`, bit `63 == 0`). Spatial Arbiters never mint persistent `EntityId` values locally (ephemeral `ProjectileActor` and `ZoneActor` IDs use the disjoint Arbiter-scoped bit-space `(1 << 63) | ((u64(arbiter_id) & 0x7FFF_FFFF) << 32) | u64(local_seq)` per [`primitives.yaml`](../../schemas/engine/primitives.yaml)):

- Newly allocated slot indices start at `generation = 1`.
- Reusing a despawned slot index MUST increment `generation` prior to reassignment to prevent delayed-packet ABA aliasing.
- Splits, merges, and boundary handoffs transfer `EntityId` unchanged.

---

## 2. Authentication, Concurrency & Rate Limits

1. **Single Concurrent Session:** `max_sessions_per_account = 1`. A concurrent login attempt for an `account_id` with a live non-orphaned `SessionMapping` MUST either reject with `AuthStatus::SessionConflict` or execute explicit prior-session teardown per deployment policy.
2. **Login Rate Limit:** Authentication attempts are capped at **`10` requests per minute** per account/source (`AuthStatus::RateLimited` on excess).
3. **Token Lifetimes & Auth Verification (`T2-04` Resolution):** Access tokens are Ed25519-signed short-lived **opaque UTF-8 compact JWS (RFC 7515) bytes** with **`3600` seconds** (`1 hour`) TTL; Edge verifies signatures locally via cached JWKS public keys and checks `session:revoked:{jti}` in Redis. Single-use rotating opaque UTF-8 refresh tokens (`604800` seconds / `7 days` per-token TTL, **`30` days** max chain lifetime) are returned in `AuthResult.{new_access_token, new_refresh_token, expires_in_secs}` and `SHA-256`-hashed in Postgres/Redis; replaying a consumed refresh token immediately revokes the family (`edge-node/wire-protocol.md` §6).
4. **Arbiter & Controller Session-Owner Updates (Per-Entity `handoff_seq`-First Fence):** Meta consumes `ArbiterControlMessage::UpdateSessionOwner { entity_id, session_id, new_arbiter_id, topology_epoch, handoff_seq }` from Arbiters on handoff/split/merge promotions **and** over the Controller-to-Meta TCP/Event Bus link (`ADR-0006` §2.1) when Controller commits split/merge/crash recovery, so `SessionMapping.arbiter_id` stays current even if an Arbiter dies immediately post-promotion. Meta **MUST accept** an update whenever `msg.handoff_seq > current.handoff_seq`, **even if** `msg.topology_epoch < current.topology_epoch`, and unifies its tie-breaker with Edge as **`(handoff_seq DESC, topology_epoch DESC, new_arbiter_id DESC)`**.

---

## 3. Edge & AI Node Liveness (Heartbeat TTL) & Monotonic IDs

Every Edge Node registers via `EdgeNodeRegistration` and every AI Node Runtime via `AiNodeRegistration`. `edge_node_id` and `ai_node_id` values are leased in strictly monotonic, never-reused blocks (`1 <= id < 2^31`, operational alert at `2^30`) from PostgreSQL table **`meta.id_leases`** (namespaces `'arbiter_id'`, `'cell_id'`, `'edge_node_id'`, `'ai_node_id'`, globally unique across Blue/Green stacks per [`ADR-0007`](../../decisions/0007-v1-composition-simplifications.md) §2.2; a newly elected Raft leader MUST discard any unused in-memory remainder of the previous leader's leased ID block and lease a fresh block from `meta.id_leases`), eliminating Redis `SessionMapping` and `edge:{id}:heartbeat` cross-stack collisions. **`account:{account_id}:session` remains global across stacks** to enforce single concurrent login during Blue/Green drains.

1. **Heartbeat Cadence:** Registered nodes refresh their liveness key every **`2` seconds** with a **`6`-second TTL** (`3` missed heartbeats).
2. **Transition to `Orphaned`:** Upon TTL expiry, the Session Manager marks the node dead and bulk-transitions all `SessionMapping` records bound to `edge_node_id` to `Orphaned`, notifying affected Arbiters (`../../protocols/edge-crash.md`).
3. **Transition to `Dead` / Pruned:** Orphaned `SessionMapping` entries persist for a **`300`-second** (`5 min`) grace TTL to allow fast `AuthRequest { resume_session_id }` reconnection, after which expired mappings are pruned (`Dead`) and future logins execute a fresh Spawn Handshake (`spawn-handshake.md`).

---

## 4. Logout Modes (`engine.logout`)

Logout is an engine-owned lifecycle flow (`ADR-0003` §6.5, `../../protocols/spawn-and-logout.md`) initiated via `EngineIntentId.LOGOUT` (`"0x0002"`):

| Mode | Condition | Behavior |
| :--- | :--- | :--- |
| **Safe-Zone Instant Logout** | `EngineAction::InitiateLogout { is_safe_zone: true }` | Arbiter immediately marks entity inactive/despawns and emits `DownstreamPayload::EntityDespawn`; Meta deletes `SessionMapping`; Edge sends `EdgeEnvelope::LogoutComplete` and closes the socket. |
| **Wilderness Fuse Logout** | `EngineAction::InitiateLogout { is_safe_zone: false }` | Arbiter arms a **`60`-second** (`3600`-tick) logout fuse; if uninterrupted (and not cancelled by reconnect), Arbiter despawns the entity on expiry and notifies Edge/Meta to finalize teardown (`EdgeEnvelope::LogoutComplete`). |
