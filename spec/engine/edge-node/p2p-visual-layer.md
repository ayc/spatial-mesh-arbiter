# Edge-to-Edge P2P Visual Layer

- **Status:** Normative (Phase 2)
- **Authority:** [`ADR-0003`](../../decisions/0003-engine-game-boundary.md), [`ADR-0004`](../../decisions/0004-canonical-binary-wire-encoding.md)
- **Invariants:** `DET-01`, `MEM-01`, `NET-01`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`P2pVisualHint`](../../schemas/engine/client_wire.yaml), [`EdgeEnvelope`](../../schemas/engine/client_wire.yaml), [`NetVec2`](../../schemas/engine/primitives.yaml)

---

## 1. Purpose & Non-Authoritative Guarantee

The P2P Visual Layer provides an optional, low-latency visual fast path between Edge Nodes in the same regional datacenter so nearby clients can render movement cues and animation starts without waiting for a full Spatial Arbiter round-trip.

**Core Authority Rule (`NET-01`):**
> `P2pVisualHint` carries **visual cues only** and has **zero gameplay authority**. Every mechanical outcome (position authority, collision, status transitions, hard events) comes exclusively from the owning Spatial Arbiter via `DownstreamPayload` and `EdgeEnvelope::WorldSnapshot`.

---

## 2. Wire Contract (`P2pVisualHint`)

Peer visual hints use `P2pVisualHint` (`../../schemas/engine/client_wire.yaml`) framed per `ADR-0004` with `WireMessageType::P2P_VISUAL_HINT` (`42`):

| Field | Type | Semantics |
| :--- | :--- | :--- |
| `source_edge_id` | `u32` | Sending `EdgeNodeRegistration.edge_node_id`. |
| `entity_id` | `EntityId` | Entity performing the visual cue. |
| `hint_seq` | `u32` | Monotonic per-entity sequence number for stale-hint rejection. |
| `server_tick` | `u64` | Sending Edge Node's latest synchronized tick. |
| `intent_id` | `u16` | Engine or game intent ID (`"0x0001"` for movement; `>= "0x0100"` for game cues). |
| `position` | `NetVec2` | Quantized `i32` position hint (`DET-01`). |
| `direction` | `NetVec2` | Quantized `i32` facing/aim direction hint. |
| `visual_payload` | `bytes` (`max_len: 512`) | Opaque game-template animation/VFX tag bytes (`BOUND-01`). |

Edge Nodes forward accepted peer hints to interested local clients wrapped in `EdgeEnvelope::VisualHint { hint }`.

### 2.1 Forbidden Content (`BOUND-01`)

`P2pVisualHint` MUST NEVER carry authoritative state mutations, game-template outcome magnitudes, persistent economy/state changes, or `HardEventRecord` payloads. Edge Nodes MUST enforce `max_len: 512` on `visual_payload` and treat its bytes as opaque (`ADR-0004` §2.4).

---

## 3. Pre-Validation & Relay Mechanics

1. **Sender Pre-Validation:** Before an Edge Proxy Actor emits `P2pVisualHint` for a local client's action, the action MUST have passed local Edge schema, rate-limit, and `validate_game_intent` checks (`proxy-actor.md` §3.1) and MUST also be submitted as an `ActionProposal` to the owning Arbiter.
2. **Arbiter-Managed Peer Discovery:** Edge Nodes obtain peer `(entity_id, edge_node_id, udp_endpoint, distance_tier)` sets solely from their owning Arbiter via `DownstreamPayload::P2pPeerList` (`../../schemas/engine/envelopes.yaml`, `../spatial-arbiter/interest-management.md`); Edge Nodes never discover peers arbitrarily.
3. **Unreliable Datacenter UDP & Cadence Gating:**
   - Hints travel over best-effort intra-datacenter UDP (no retransmission; stale frames are obsolete within 16ms).
   - **Close-range peers:** Up to 60Hz movement hints plus immediate discrete cue hints.
   - **Mid-range peers:** Reduced movement cadence (e.g., 20Hz) and major cues only.
   - **Far/out-of-range peers:** No P2P hints (`WorldSnapshot` keyframes only).
4. **Bounded Peer Table (`MEM-01`):** Each Proxy Actor MUST enforce a hard cap on active P2P peer targets (falling back to Arbiter `WorldSnapshot` replication when excess peers exist in dense hotspots).

---

## 4. Receiver Reconciliation ("Silence Is Correction")

1. **Monotonic `hint_seq` Filter:** Receiving Edge Nodes track `last_hint_seq` per `entity_id` and discard any `P2pVisualHint` with `hint_seq <= last_hint_seq`.
2. **Arbiter Always Overrides:**
   - Whenever `EdgeEnvelope::WorldSnapshot` (`EntityDeltaSnapshot`) arrives for `entity_id` with `server_tick >= hint.server_tick` (or any authoritative position divergence), the authoritative snapshot immediately overrides P2P visual state.
   - If an optimistic action shown via `VisualHint` is rejected by the Arbiter (`DownstreamPayload::ActionFailed`), no cancel-hint packet is sent by the Arbiter: the absence of authoritative `WorldSnapshot` / `GameNotification` consequence ends the visual cue naturally ("silence is correction").
3. **Degraded Fallback:** If P2P UDP delivery is unavailable (e.g., cross-region Edge topology or peer budget saturation), Edge Nodes seamlessly rely solely on `EdgeEnvelope::WorldSnapshot` with zero impact on correctness.
