# ADR-0006: Transport Bindings, Auth Framing, Versioning & Replay Hooks

- **Status:** Accepted
- **Date:** 2026-12-31
- **Invariants:** `DET-03`, `NET-03`, `NET-04`
- **Related:** `ADR-0001`, `ADR-0004`, `spec/VERSION`

---

## 1. Context

Legacy documents named Rust-specific networking crates (notably `renet`) as transport mandates, leaving non-Rust implementations without a wire-level packet format, authentication header, or reliable-UDP contract. Conformance suites also need an explicit spec versioning rule and an honest boundary between black-box network tests and white-box deterministic replay/fault-injection scenarios.

## 2. Decision

All cross-process transports MUST be defined in language-agnostic wire terms carrying canonical binary payloads (`ADR-0004`).

### 2.1 Transport Bindings

| Link | Transport | Framing & Liveness |
| :--- | :--- | :--- |
| **Client ↔ Edge** | Single binary WebSocket | Canonical envelope (`ADR-0004`); hard max frame size **64 KiB (`65536` bytes)**; `5s` ping interval / `15s` idle timeout. |
| **Controller ↔ Arbiter** | mTLS 1.3 TCP | Cluster-internal CA role-scoped client certs (`NET-03`), 4-byte `u32` LE length prefix + canonical envelope (`ADR-0004`); host-monotonic lease `ARBITER_LEASE_DURATION_MS = 10000` / reassign `CONTROLLER_REASSIGN_LEASE_MS = 12000` / new-leader grace `CONTROLLER_NEW_LEADER_GRACE_MS = 12000`. |
| **Edge ↔ Arbiter** | UDP (canonical RUDP) | Canonical 69-byte RUDP header + HMAC-SHA256 + canonical envelope. |
| **Arbiter ↔ Arbiter** | UDP (canonical RUDP) | Canonical 69-byte RUDP header + HMAC-SHA256 + canonical envelope. |
| **Arbiter ↔ Arbiter (bulk)** | mTLS 1.3 TCP | Cluster-internal CA role-scoped client certs (`NET-03`), 4-byte `u32` LE length prefix + canonical envelope (`ADR-0004`) for bulk `SplitSnapshot`/`MergeSnapshot` and `WalDelta` catch-up streams. |
| **Meta ↔ Arbiter** | mTLS 1.3 TCP / Event Bus | Cluster-internal CA role-scoped client certs (`NET-03`, rejecting non-`Meta` client certificates on Arbiter's Meta TCP listener), 4-byte `u32` LE length prefix + canonical envelope (`ADR-0004`) over directly addressed Meta-to-Arbiter TCP (`target_arbiter.tcp_endpoint`, with Meta durable outbox retry and Arbiter `EventDedupeRing` deduplication on `event_id`) **exclusively** for `MeshInternalEvent::SpawnEntity` and `MeshInternalEvent::GameMetaCommand` (`WireMessageType::MESH_INTERNAL_EVENT = 20`, **rejected on RUDP**), plus `PluginMetaRequest` (`WireMessageType::PLUGIN_META_REQUEST = 15`) and `SpawnEntityResult` (`WireMessageType::SPAWN_ENTITY_RESULT = 16`); Event Bus `sma.stack.{stack_id}.hard_state` (`<= 64` partitions) carries durable Arbiter outputs. |
| **Controller ↔ Meta** | mTLS 1.3 TCP / Event Bus | Cluster-internal CA role-scoped client certs (`NET-03`), 4-byte `u32` LE length prefix + canonical envelope (`ADR-0004`) for R-Tree lookup and `UpdateSessionOwner` relays, plus Event Bus `sma.stack.{stack_id}.controller.events` (`ADR-0002`, including `OwnershipEpochFence` and `ArbiterCrashedEvent`). |

### 2.2 Canonical Intra-Mesh RUDP Packet Header & Auth (`NET-03`)

Every UDP datagram on **Edge ↔ Arbiter** and **Arbiter ↔ Arbiter** links MUST begin with the following fixed 69-byte header (all multi-byte integers LE):

| Offset | Field | Type | Bytes | Semantics |
| :--- | :--- | :--- | :--- | :--- |
| `0` | `wire_version` | `u16` LE | 2 | Must match supported `wire_protocol_version` (superseded from `11` to `12` by [`ADR-0008`](0008-compiler-seam-and-primitive-contract.md); [`spec/VERSION`](../VERSION) and [`WIRE_LAYOUT_DIGESTS.json`](../schemas/WIRE_LAYOUT_DIGESTS.json) are authoritative; rejects older versions). |
| `2` | `channel` | `u8` | 1 | `0` = `Unreliable` (Ghosts, movement); `1` = `ReliableUnordered` (proposals, impacts, handoffs). Other values rejected. |
| `3` | `auth_epoch` | `u32` LE | 4 | Key-rotation epoch; accepts `current_auth_epoch` and `current_auth_epoch - 1` during the 2-epoch grace window (`RotateAuthKey`), rejecting all older or unknown epochs. |
| `7` | `sender_kind` | `u8` | 1 | `NodeKind` discriminator (`0` = `Arbiter`, `1` = `Edge`, `2` = `Controller`, `3` = `AiNode`, `4` = `Meta`). Prevents cross-role `sender_id` collision (e.g., Edge `5` vs Arbiter `5`). |
| `8` | `sender_id` | `u32` LE | 4 | Authenticated sender node identifier within `sender_kind`. |
| `12` | `dest_kind` | `u8` | 1 | Destination `NodeKind`; receiver MUST verify `header.dest_kind == local_node_kind`. |
| `13` | `dest_id` | `u32` LE | 4 | Destination node identifier; receiver MUST verify `header.dest_id == local_node_id` so A→B frames cannot be replayed to C. |
| `17` | `seq` | `u64` LE | 8 | Monotonic **per-`(sender_kind, sender_id, auth_epoch, dest_kind, dest_id, channel)`** packet sequence / nonce (independent sequence spaces for channel `0` and channel `1` per peer link, starting at `1`). |
| `25` | `ack_seq` | `u64` LE | 8 | Highest received **`ReliableUnordered` (`channel = 1`)** sequence number from peer for `auth_epoch` matching `(sender_kind, sender_id, auth_epoch)` (`0` if none received yet). |
| `33` | `ack_bits` | `u32` LE | 4 | Bitmask acknowledging the 32 **`ReliableUnordered` (`channel = 1`)** sequences preceding `ack_seq` within `auth_epoch` matching `(sender_kind, sender_id, auth_epoch)` (`bit i` = `ack_seq - 1 - i`). |
| `37` | `hmac_tag` | `[u8; 32]` | 32 | HMAC-SHA256 authentication tag. |

Followed immediately at offset `69` by `payload_bytes` (canonical envelope per `ADR-0004`).

- **MAC Coverage:** `hmac_tag` MUST be computed as `HMAC-SHA256(key[auth_epoch], header[0..37] || payload_bytes)` — i.e., the exact canonical header bytes **excluding `hmac_tag`** concatenated with `payload_bytes`.
- **Verification Gate:** Receivers MUST verify `wire_version`, `header.dest_kind == local_node_kind`, `header.dest_id == local_node_id`, `auth_epoch`, constant-time `hmac_tag`, mandatory channel assignment per `WireMessageType` **and enclosed inner variant** (for types `3`, `4`, `10`, `20`), unconditional `seq >= 1` for all non-`RUDP_ACK_ONLY` frames (even before consulting any receive window), and per-`(sender_kind, sender_id, auth_epoch)` replay/sequence rules **before** passing the payload to any inbound queue or reliable-channel retransmission buffer.
- **Channel & Retransmission Semantics:**
  - `Unreliable` (`0`) uses its own monotonic sequence space per peer link (`seq >= 1`). Receivers key replay state by `(sender_kind, sender_id, auth_epoch)` and enforce **strict monotonic freshness** (`seq > highest_unreliable_seq`), retaining the previous `auth_epoch`'s replay window throughout the 2-epoch key-rotation grace window so old-epoch frames cannot be replayed. Reordered/stale packets such as `10 -> 9 -> 0` are rejected immediately as stale; zero retransmission, and never advances or evicts `ReliableUnordered` acknowledgements.
  - `ReliableUnordered` (`1`) uses its own independent monotonic sequence space per peer link (`seq >= 1` for data frames; `seq == 0` reserved strictly for non-windowed `RUDP_ACK_ONLY` control frames), bounded by a **strict sequence-span sliding window of `RUDP_RELIABLE_WINDOW = 32`** (`MEM-01`) and a **bounded reliable sender backlog of `RUDP_SENDER_QUEUE_MAX = 1024`**: the sender MUST NOT transmit a new reliable data packet with `seq >= oldest_unacked_seq + RUDP_RELIABLE_WINDOW` (guaranteeing every unacknowledged packet stays representable within the 32-bit `(ack_seq, ack_bits)` bitmap, with zero bitmap eviction), and receivers deduplicate with a **bounded sliding receive window** keyed by `(sender_kind, sender_id, auth_epoch)` (`highest_reliable_seq` + 64-bit bitmap, retaining the previous `auth_epoch` window during rotation grace; zero unbounded `seen_seqs` sets) without enforcing head-of-line ordering. When an active reliable transmission cannot advance past `RUDP_RELIABLE_WINDOW` and the sender backlog reaches `RUDP_SENDER_QUEUE_MAX`, outbound sends fail closed with explicit backpressure/error rather than unbounded queuing (`MEM-01`, `MEM-02`). Duplicate reliable frames MUST still trigger an ACK (preventing lost-ACK deadlock). Peer restarts MUST rotate to a fresh `auth_epoch` or execute a Controller-mediated peer reset (`UpdateNeighbors` / reconnect) to reset receive-window state cleanly.
  - **Mandatory Per-Type / Per-Variant RUDP Channel Assignment:** Receivers inspect both outer `msg_type` and enclosed variant tags (for `3`, `4`, `10`, `20`) and reject frames arriving on the wrong channel with `MalformedFrame` (e.g., `EdgeControlMessage`, `ActionProposal::InitiateLogout`, `MeshInternalEvent::OpaqueRelay`, `DownstreamPayload::ActionAck`, or handoffs on channel `0`, or `P2pVisualHint` on channel `1`). TCP/EventBus-only types (`CLIENT_ENVELOPE`, `EDGE_ENVELOPE`, `CONTROLLER_COMMAND`, `ARBITER_HEARTBEAT`, `GLOBAL_EVENT_REQUEST`, `ARBITER_CONTROL_MESSAGE`, `PLUGIN_META_REQUEST`, `SPAWN_ENTITY_RESULT`, `HARD_EVENT_RECORD`, `ARBITER_CRASHED_EVENT`, `DEAD_LETTER_RECORD`, `OWNERSHIP_EPOCH_FENCE`, `CREEP_DIRECTIVE`, `COMMANDER_BINDING`) AND Meta-to-Arbiter mTLS-TCP-only `MeshInternalEvent` variants (`MeshInternalEvent::SpawnEntity` tag `6` and `MeshInternalEvent::GameMetaCommand` tag `8`) MUST be rejected on RUDP with `MalformedFrame` (`ADR-0002` §2.1).
    - `Unreliable` (`0`): routine `MeshInternalEvent::GhostUpdate` deltas (periodic keyframes and state deltas), `EngineAction::Movement`, `DownstreamPayload::EntityDelta`, `DownstreamPayload::DilationTelemetry`, `P2pVisualHint` (`ch = 0` mandatory).
    - `ReliableUnordered` (`1`): `WireMessageType::RUDP_ACK_ONLY` (`ch = 1`, `seq = 0`, empty payload mandatory), requested keyframe repair responses (`MeshInternalEvent::GhostUpdate` with `is_keyframe == true` answering `RequestGhostKeyframe`), `EngineAction::{GameIntent, InitiateLogout}`, `EdgeControlMessage` (`ch = 1` mandatory), `MeshInternalEvent::{ProjectileHandoff, EntityHandoff, SplitHandoff, MergeHandoff, OpaqueRelay, RequestGhostKeyframe}`, `DownstreamPayload::{EntityDespawn, ActionAck, ActionFailed, GameNotification, TopologyUpdate, P2pPeerList}`.
  - **ACK Cadence & Standalone `ACK_ONLY`:** Receivers piggyback `(ack_seq, ack_bits)` on every outbound datagram to that peer; if a peer has received an unacknowledged reliable packet and sends no data packet within **`1` tick (`16 ms`)**, it MUST emit a standalone non-windowed ACK-only control datagram carrying `WireMessageType::RUDP_ACK_ONLY` (`0`, empty payload) on **`channel = 1`** (`CHANNEL_RELIABLE_CONTROL`) with **`seq = 0`**. `ACK_ONLY` does NOT consume a reliable sequence number, MUST NOT occupy the reliable sender retransmission buffer or require an ACK of its own, is exempt from duplicate `seq` replay rejection (HMAC-authenticated, `(ack_seq, ack_bits)` merged monotonically), and **MUST ALWAYS be transmittable even when the 32-packet reliable send window and 1024-packet backlog are completely full**. Non-zero `seq`, wrong channel, or non-empty payload on `RUDP_ACK_ONLY` MUST be rejected with `MalformedFrame`.
  - **RTO & Backoff:** Unacknowledged `ReliableUnordered` packets retransmit after **`RUDP_INITIAL_RTO_TICKS = 3` ticks (`50 ms`)**, doubling per retry up to **`RUDP_MAX_RTO_TICKS = 30` ticks (`500 ms`)**, and fail/abort after the link liveness window (`RUDP_RETRANSMIT_TIMEOUT_TICKS = 180` / `COMMIT_ACK_RETRY_TICKS = 180` ticks / `3 s`).
  - Because `Unreliable` ghost bursts never consume `ReliableUnordered` sequence numbers, high ghost volume cannot starve reliable handoff or relay acknowledgements.

### 2.3 Spec & Protocol Versioning

- `spec/VERSION` is the canonical version manifest containing `spec_version` (SemVer), `wire_protocol_version` (integer matching wire `wire_version: u16` / `protocol_version: u16`), `schema_grammar_version`, and per-template `game_schema_versions`.
- Every top-level envelope and RUDP datagram carries `wire_version: u16` (`protocol_version: u16`).
- **Mixed-version rejection:** Receivers MUST fail closed with `UnsupportedVersion` on any unsupported version. Best-effort partial decoding across incompatible versions is forbidden.

### 2.4 Deterministic Replay & Test-Control Contract

- **Replay Tuple:** Pure Arbiter execution is modeled as the deterministic transition over `(initial_snapshot, ordered_inputs, recorded_rng_outputs, recorded_uuids, tick)`. Any conforming implementation MUST reproduce bit-identical post-tick state and outbound messages when given identical replay tuples (`DET-03`).
- **White-Box Conformance Scenarios (P / Q / R):** Scenarios that inspect or inject internal conditions—specifically Scenario P (Metronome drift and heartbeat loss), Scenario Q (cross-boundary dilation blend), and Scenario R (sender crash between Prepare and Ack)—MUST execute through an explicit **local-only test-control harness hook** (heartbeat injection, internal trace capture, deterministic fault injection). Test suites MUST NOT misrepresent these as pure black-box WebSocket tests, and production builds MUST keep test-control hooks disabled by default.

## 3. Consequences

- Any language with TCP, UDP, WebSocket, and HMAC-SHA256 can interoperate natively on the mesh without FFI bindings to a specific runtime's networking crate.
- Key rotation is supported cleanly via `auth_epoch` without restarting the mesh.
- Conformance harnesses cleanly separate black-box wire tests from white-box determinism/fault-injection tests.

## 4. Retired Terms

`tools/spec-check` MUST flag the following terms in normative `spec/` documents outside `spec/decisions/`:

- `renet` — Retired from `spec/` as a mandated transport library. Reference Rust code (`reference/rust/PROFILE.md`) may wrap or replace `renet` internally, provided on-the-wire frames conform strictly to the canonical RUDP header and HMAC contract above.
