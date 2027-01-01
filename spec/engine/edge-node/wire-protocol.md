# Client ↔ Edge Wire Protocol

- **Status:** Normative (Phase 2)
- **Authority:** [`ADR-0003`](../../decisions/0003-engine-game-boundary.md), [`ADR-0004`](../../decisions/0004-canonical-binary-wire-encoding.md), [`ADR-0006`](../../decisions/0006-transport-and-spec-versioning.md)
- **Invariants:** `DET-01`, `MEM-01`, `MEM-02`, `NET-04`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`engine.client_wire`](../../schemas/engine/client_wire.yaml), [`WireMessageType`](../../schemas/engine/envelopes.yaml), [`LedgerLimits`](../../schemas/engine/primitives.yaml)

---

## 1. Transport & Binary Framing

Client and Edge Node communicate over a **single binary WebSocket** connection carrying all lanes (`ADR-0006` §2.1):

1. **Binary Frames Only:** Every WebSocket message MUST be a binary frame using canonical LE encoding (`ADR-0004`). Text frames MUST be rejected with `EdgeReject` (`RejectReason::MalformedFrame`).
2. **Hard Frame Size Cap (`MEM-01`):** Decompressed payload length MUST NOT exceed `LedgerLimits.MAX_CLIENT_WS_FRAME_BYTES` (`65536` bytes / 64 KiB). Oversized frames MUST fail closed with `RejectReason::PayloadTooLarge`.
3. **Outer Frame Header:** Every message MUST begin with `[wire_version: u16 LE][msg_type: u16 LE][payload_len: u32 LE][payload_bytes]` where `msg_type` is a canonical value from `WireMessageType` (`../../schemas/engine/envelopes.yaml`) and `payload_len == len(payload_bytes)`.
4. **Liveness:** Edge sends WebSocket transport `ping` every `5000 ms`; client treats `15000 ms` with no `pong` or frame activity as connection loss and reconnects with jittered exponential backoff (`0.5–1.5s` initial, `10s` cap).
5. **Version Gate (`NET-04`):** `wire_version` MUST match `spec/VERSION` `wire_protocol_version`. Unsupported versions MUST be rejected deterministically with `RejectReason::UnsupportedVersion` (or `AuthStatus::UnsupportedProtocol` during `ClientHello`).

---

## 2. Multiplexed Lanes (`ClientLane`)

`ClientEnvelope` multiplexes three lanes (`engine.client_wire`):

| `ClientLane` | Tag | Purpose | Auth Required |
| :--- | :--- | :--- | :--- |
| `Control` | `0` | Session auth (`ClientHello`, `AuthRefresh`), keepalive (`Ping`), non-authoritative `Telemetry`, and `RequestLogout`. | `ClientHello` unauthenticated; all others require active session |
| `Action` | `1` | Continuous movement (`ClientMovementInput`) and discrete game intents (`intent_id >= "0x0100"`). | Yes |
| `Meta` | `2` | Opaque game-template persistent requests forwarded to Meta Platform. | Yes |

Any `Action`, `Meta`, or post-auth `Control` frame arriving before session establishment MUST be rejected with `EdgeReject` (`RejectReason::Unauthenticated`).

---

## 3. Reserved Engine vs. Game Intent IDs (`EngineIntentId`)

Per `ADR-0003` §4, `ClientEnvelope.intent_id` (`u16`) partitions ownership cleanly:

| Range / Constant | Value | Lane | Semantics |
| :--- | :--- | :--- | :--- |
| `MOVEMENT` | `"0x0001"` (`1`) | `Action` | Carries `ClientMovementInput` (Stage 1 zero-trust movement). |
| `LOGOUT` | `"0x0002"` (`2`) | `Control` | Carries `ClientControlPayload::RequestLogout`; triggers session teardown. |
| `PING` | `"0x0010"` (`16`) | `Control` | Application-level keepalive (`ClientControlPayload::Ping`). |
| `PONG` | `"0x0011"` (`17`) | `Control` | Reserved engine keepalive response (`EdgeEnvelope::Pong`). |
| `TELEMETRY` | `"0x0012"` (`18`) | `Control` | Best-effort `DeviceTelemetryEnvelope`; never triggers gameplay state changes. |
| `GAME_INTENT_MIN`..`"0xFFFF"` | `"0x0100"`..`"0xFFFF"` | `Action` / `Meta` | Owned exclusively by the linked Game Template (`BOUND-01`). |

Unknown IDs in `"0x0000"–"0x00FF"` or rejected game IDs MUST fail deterministically with `RejectReason::UnknownIntent`.

---

## 4. Stage-1 Movement, Logout & Opaque `META` Passthrough

### 4.1 `ClientMovementInput` → `EngineMovementProposal`

1. On `intent_id == "0x0001"`, the client sends `ClientMovementInput { client_seq: u32, move_dir_x: q32_32, move_dir_y: q32_32, aim_x: q32_32, aim_y: q32_32, flags: u32 }` representing normalized directional intent and client aim/flags (zero-trust: no authoritative position or speed claims).
2. The Edge Proxy Actor validates/normalizes direction and aim components into Q32.32 (`ADR-0001`), runs Stage-1 speculative prediction against the cached entity state, stamps its authoritative `entity_id` and `client_tick`, and constructs `EngineMovementProposal { entity_id, client_seq, client_tick, position, velocity, facing, aim_x, aim_y, flags }` (`EngineAction::Movement`).
3. Edge MAY coalesce consecutive movement frames per session to latest-`client_seq` under load without emitting `EdgeReject`.

### 4.2 `engine.logout` (`"0x0002"`)

1. Client sends `ClientControlPayload::RequestLogout { client_seq }` on `ClientLane::Control` with `intent_id = "0x0002"`.
2. Edge forwards `EngineAction::InitiateLogout { is_safe_zone }` inside an `ActionProposal` to the owning Arbiter (`../../protocols/spawn-and-logout.md`).
3. Once teardown completes, Edge delivers `EdgeEnvelope::LogoutComplete { reason }` to the client before closing the session.

### 4.3 Opaque `META` Lane Passthrough

1. Frames on `ClientLane::Meta` carry game-template bytes (`ClientEnvelope.payload`, `max_len: 65000`) with `intent_id >= "0x0100"`.
2. Edge MUST NOT parse game-specific `META` payloads (`BOUND-01`). Edge injects trusted `(session_id, account_id, entity_id)` metadata, forwards the opaque payload to Meta Platform, and relays responses back as `EdgeEnvelope::MetaResponse { correlation_id, payload }`.
3. `Action`-lane rate limiting MUST NOT starve valid `Meta`-lane requests.

---

## 5. Ingress Validation, Sequencing & Deterministic Rejections

Edge validates every incoming `ClientEnvelope` in strict order:

1. **Frame & Schema (`NET-04`):** Binary WebSocket frame, `<= 65536` bytes, valid `wire_version`, valid canonical binary layout, valid UTF-8, `ordered_map` ascending keys, `bool`/`option` in `{0x00, 0x01}`. Failures emit `MalformedFrame`, `PayloadTooLarge`, or `UnsupportedVersion`.
2. **Session Auth:** Active authenticated session bound for non-`ClientHello` messages (`Unauthenticated`).
3. **Sequence & Dedupe:** `client_seq` MUST advance monotonically per session (stale `client_seq` on discrete actions is dropped/rejected deterministically); discrete actions deduplicate by `(session_id, event_id)` for at least `10s`.
4. **Rate Limit (`MEM-01`):** Per-session token bucket exceeded on discrete actions emits `EdgeReject` (`RejectReason::RateLimited`).
5. **Dispatch & Immediate Ack:** Accepted discrete proposals return `EdgeEnvelope::Ack(EdgeAck { event_id, client_seq, server_tick })`. Note that `EdgeAck` confirms Edge ingress acceptance only—not Arbiter simulation commit.

| `RejectReason` | Code | Trigger Condition |
| :--- | :--- | :--- |
| `MalformedFrame` | `0` | Text WS frame, truncated/trailing bytes, bad tag, invalid UTF-8, unsorted map, `max_len` overflow. |
| `UnsupportedVersion` | `1` | `wire_version` mismatch. |
| `UnknownIntent` | `2` | Unrecognized `intent_id` or `validate_game_intent` failure. |
| `RateLimited` | `3` | Session token bucket exhausted. |
| `DataEpochMismatch` | `4` | Client/session epoch incompatible with active Arbiter `data_epoch`. |
| `QueueFull` | `5` | Downstream Arbiter `external_inbox` or `stale_proposals_buffer` saturated. |
| `LedgerSaturated` | `6` | Arbiter idempotency bucket saturated (`MEM-02`). |
| `EntityNotFound` | `7` | Target or actor entity absent on Arbiter. |
| `Unauthenticated` | `8` | Missing or expired session context. |
| `PayloadTooLarge` | `9` | Frame exceeds `MAX_CLIENT_WS_FRAME_BYTES`. |
| `TopologyMismatch` | `10` | Proposal targeted an expired split/merge `topology_epoch` after forwarding drain expiry. |
| `GameRuleRejected` | `11` | Game plugin rejected valid wire intent on gameplay rules (`ActionOutcome.rejection`). |
| `TopologyChanged` | `12` | Pending split, merge, or handoff shadow aborted or Arbiter fail-stop fenced; retryable redirect against restored owner (`NET-01`, `ADR-0007`). |
| `ClockSkewExceeded` | `13` | Handoff or merge ledger entry exceeded `MAX_FUTURE_SKEW_TICKS` (`15`). |
| `EpochRetentionFull` | `14` | All `MAX_RETAINED_DATA_EPOCHS` (`4`) slots remain actively pinned. |
| `Expired` | `15` | Command or relay exceeded its bounded TTL replay horizon. |
| `GameRejected` | `16` | Game plugin rejected intent; inspect optional `game_reason_code` (`0x0100..=0xFFFF`). |

---

## 6. Auth Lifecycle (`T2-04` Resolution)

- Session bootstrap uses `ClientControlPayload::ClientHello(AuthRequest)` → `EdgeEnvelope::AuthResponse(AuthResult)`.
- `AuthRequest.account_token` and `AuthResult.new_access_token` MUST be **Ed25519-signed short-lived opaque UTF-8 compact JWS (RFC 7515) bytes** (`3600s` access TTL, carrying `sub: account_id`, `jti: uuid`, `iat`, `exp`, `key_id`). Edge Nodes verify signatures locally against cached Meta Ed25519 public JWKS/keys and check `session:revoked:{jti}` in Redis / pushed invalidations.
- Mid-session expiry triggers `EdgeEnvelope::AuthRefreshRequired { expires_in_ms }` and expects `ClientControlPayload::AuthRefresh { refresh_token }`, answered by `AuthResult { new_access_token, new_refresh_token, expires_in_secs, ... }` (all empty / `0` on failure). Refresh tokens are single-use rotating opaque UTF-8 tokens (`SHA-256`-hashed in Postgres/Redis, `604800s` / 7-day token TTL, `30`-day max chain lifetime from login); presenting an already-consumed refresh token immediately revokes the token family and disconnects the session.
