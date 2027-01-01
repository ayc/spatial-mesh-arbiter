# Spatial Interest Management & Snapshot Quantization

- **Status:** Normative
- **Invariants:** `DET-01`, `DET-02`, `DET-03`, `MEM-01`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`LiveConfig`](../../schemas/engine/config.yaml), [`NetCoord` / `NetVec2` / `Vec2F` / `EntityId`](../../schemas/engine/primitives.yaml), [`EntityCore`](../../schemas/engine/entity_core.yaml), [`DownstreamPayload`](../../schemas/engine/envelopes.yaml), [`EntityDeltaSnapshot` / `EdgeEnvelope`](../../schemas/engine/client_wire.yaml)
- **Related Specs:** [`tick-loop.md`](tick-loop.md), [`ghosts.md`](ghosts.md), [`../game-plugin/interface.md`](../game-plugin/interface.md)

---

## 1. Purpose

Sending every entity in an Arbiter cell to every connected client on every 60Hz tick scales as \(O(N^2)\) in downstream bandwidth. Interest management bounds per-observer replication using two concentric spatial rings, pure observer-specific payload filtering, quantized `NetVec2` coordinates, and deterministic delta/keyframe emission.

Interest filtering runs in Step 10 of [`tick-loop.md`](tick-loop.md) and MUST be pure and read-only with respect to authoritative simulation state (`DET-03`).

---

## 2. Spatial Interest Rings (`LiveConfig`)

Ring radii are hot-reloadable `q32_32` parameters in [`spec/schemas/engine/config.yaml`](../../schemas/engine/config.yaml):

| Ring | Threshold (`LiveConfig`) | Default | Subjects Included | Emission Cadence |
| :--- | :--- | :--- | :--- | :--- |
| **Inner (Combat) Ring** | `distance <= combat_radius` | `"45.0"` m | Owned entities + border Ghosts | Delta every tick when state changes, plus keyframe on `keyframe_interval_ticks`. |
| **Outer (Visible) Ring** | `combat_radius < distance <= visible_radius` | `"120.0"` m | Owned entities + border Ghosts | Keyframe cadence only (`current_tick % live_config.keyframe_interval_ticks == 0`, default `10` ticks = 6Hz). |
| **Beyond Visible** | `distance > visible_radius` | `> "120.0"` m | Excluded | Emit `DownstreamPayload::EntityDespawn` if the subject was present in the observer's previous visible set. |

Distance uses `fx_hypot_floor(subject.position.x - observer.position.x, subject.position.y - observer.position.y)` (`ADR-0001`). For Arbiter-local autonomous NPCs, [`npc-runtime.md`](npc-runtime.md) §2.1 Near/Mid/Far cadence rings sub-schedule update frequency *within* this `visible_radius` visibility and quantization envelope.

### 2.1 Deduplication, `instance_id` Isolation & Ownership Precedence

1. For each observer session (sorted in ascending `EntityId` order, `DET-02`), filter candidates strictly to subjects with matching **`subject.instance_id == observer.core.instance_id`** (`ADR-0008` `P-56`; entities in another pocket arena never enter interest sets or `P2pPeerList`). Collect matching owned entities first and track their `EntityId` in a per-observer `seen` set.
2. Then query border Ghosts from `ghost_grid` with matching `ghost.instance_id == observer.core.instance_id`. If a Ghost's `EntityId` is already present in `seen`, **skip the Ghost** so authoritative local state always wins over a stale projection during boundary handoffs.
3. Emit matched subjects in ascending `EntityId` order for reproducible snapshot frames.

---

## 3. Observer Filtering (`filter_ext_for_observer`)

Because the engine is game-blind (`BOUND-01`), it cannot decide which fields inside opaque `game_ext: bytes` are public versus private to the owning player, or which subjects are hidden (stealth/concealment, `ADR-0008` `P-52`). Before serializing a subject's delta for a given observer, the Arbiter calls the pure callback defined in [`../game-plugin/interface.md`](../game-plugin/interface.md):

```text
filtered_opt = filter_ext_for_observer(subject_id, observer_id, subject.core.archetype_id, subject.game_ext)
```

Normative constraints:

- **Purity (`NO-IO-01`, `DET-03`):** MUST depend solely on `(subject_id, observer_id, archetype_id, subject_ext)`.
- **Stealth / hiding (`None`, `ADR-0008` `P-52`):** When `filter_ext_for_observer` returns `None`, the Arbiter MUST suppress `DownstreamPayload::EntityDelta`, emit `DownstreamPayload::EntityDespawn` if `subject_id` was previously visible to `observer_id`, and omit `subject_id` from `DownstreamPayload::P2pPeerList`.
- **Self-visibility:** When `subject_id == observer_id`, game templates typically return `Some(full subject_ext)` so the client can reconcile private state (for example, local resource bars or cooldown timers).
- **Third-party redaction:** For `subject_id != observer_id`, templates MAY return `Some(redacted)` (omitting or truncating private bytes); the engine never inspects the returned byte sequence beyond enforcing schema `max_len` (`4096` bytes for both `DownstreamPayload::EntityDelta.game_ext_delta` and client-bound `EntityDeltaSnapshot.game_ext_delta`, so full self-views fit without truncation).
- **Ghost subjects:** Border Ghosts carry opaque `game_ext_summary` (`max_len: 128`) built by `summarize_ext_for_ghost(entity_id, archetype_id, ext)`; `game_ext_delta` is empty (`len == 0`) for Ghost-only delta updates.

---

## 4. `NetVec2` Coordinate Quantization (`DET-01`)

High-frequency client snapshots represent 2D positions and velocities as quantized `NetVec2` records containing two signed `i32` `NetCoord` fields ([`primitives.yaml`](../../schemas/engine/primitives.yaml)), cutting wire coordinate size in half compared to raw `Vec2F` (`q32_32`).

Using the canonical quantization constants in `WireQuantization` ([`primitives.yaml`](../../schemas/engine/primitives.yaml)): `NET_COORD_SCALE = 100` (centimeter resolution for `NetCoord` / `NetVec2`) and `FACING_QUANTIZED_SCALE = 10000` (0.0001-radian resolution for `EntityDeltaSnapshot.facing_quantized`):

```text
function quantize_coord(v: q32_32) -> NetCoord:
    scaled = fx_mul_floor_sat(v, fx_from_i32(WireQuantization.NET_COORD_SCALE))
    return clamp(fx_to_i32_floor(scaled), i32::MIN, i32::MAX)

function dequantize_coord(c: NetCoord) -> q32_32:
    return fx_div_trunc_sat(fx_from_i32(c), fx_from_i32(WireQuantization.NET_COORD_SCALE))

function quantize_facing(rad: q32_32) -> i32:
    scaled = fx_mul_floor_sat(rad, fx_from_i32(WireQuantization.FACING_QUANTIZED_SCALE))
    return clamp(fx_to_i32_floor(scaled), i32::MIN, i32::MAX)
```

- **No floating point (`DET-01`):** Quantization and dequantization MUST use exact `ADR-0001` fixed-point operators.
- **Shard consistency:** All conforming Edge Nodes, Arbiters, and clients MUST use `WireQuantization.NET_COORD_SCALE = 100` and `WireQuantization.FACING_QUANTIZED_SCALE = 10000`.
- **Authoritative precision preserved:** Quantization applies strictly to client-bound wire snapshots (`EntityDeltaSnapshot`). Intra-mesh state (`EntityCore`, `GhostUpdate`, handoff snapshots, and `DownstreamPayload::EntityDelta.core`) retains full `q32_32` precision unless down-converted by the Edge Node for the WebSocket hop.

---

## 5. Downstream Payload Emission

### 5.1 `DownstreamPayload::EntityDelta`

Emitted from Arbiter to Edge Node ([`envelopes.yaml`](../../schemas/engine/envelopes.yaml)) tagged with `observer_entity_id` (enabling multi-tenant Edge routing) for each subject entering or remaining inside the observer's interest rings:

- **Inner ring:** Emit whenever kinematics (`position`, `velocity`, `facing`, `is_active`, `movement_class`) or `filtered_bytes` changed since the last emission to that observer, OR on keyframe ticks (`current_tick % keyframe_interval_ticks == 0`).
- **Outer ring:** Emit only on keyframe ticks (or immediately on first entry into the ring so clients never wait a full keyframe interval for initial visibility).
- **Observer bootstrap:** On initial spawn or session reconnect, emit full `EntityDelta` records for all subjects inside `visible_radius` before switching to incremental cadence.
- **Edge projection & byte-budgeted batching:** The Edge Node routes each `EntityDelta` to the Proxy Actor owning `observer_entity_id` and converts entries into quantized `EntityDeltaSnapshot` frames inside `EdgeEnvelope::WorldSnapshot` (max `512` entities, `256` despawned IDs per frame, and strictly **byte-budgeted** so the serialized WebSocket frame never exceeds `65536` bytes per [`ADR-0006`](../../decisions/0006-transport-and-spec-versioning.md); overflow entities emit in subsequent `WorldSnapshot` frames with the same `server_tick` or defer to the next tick per §6).

### 5.2 `DownstreamPayload::EntityDespawn` & `P2pPeerList`

Emit `DownstreamPayload::EntityDespawn { observer_entity_id, entity_id, server_tick }` (explicitly naming the recipient observer and monotonic `server_tick` so multi-tenant Edge Nodes distinguish "B left A's view" from "B logged out" and preserve monotonic drop ordering) whenever a previously visible `entity_id` satisfies any of:

1. Despawned from the Arbiter (logout, cleanup, or inactive removal — emitting `observer_entity_id == entity_id` for self-despawn plus one per observing neighbor).
2. Exited `visible_radius` (and is not retained by hysteresis).
3. Was a border Ghost whose `ghost_render_ttl_ticks` expired or whose `source_arbiter_id` was declared dead ([`ADR-0005`](../../decisions/0005-v1-arbiter-crash-model.md)).
4. Handed off out of this Arbiter and moved outside the border Ghost strip (if handing off within the strip, seamlessly transition without a despawn blink).

When P2P visual hints are enabled, the Arbiter also emits `DownstreamPayload::P2pPeerList { observer_entity_id, peers }` (`max_len: 64`, each `P2pPeerTarget { entity_id, edge_node_id, udp_endpoint, distance_tier }`) whenever an observer's nearby Edge peer set changes ([`../edge-node/p2p-visual-layer.md`](../edge-node/p2p-visual-layer.md)).

---

## 6. Bounded Emission Budgets (`MEM-01`)

- When a dense hotspot exceeds an observer's per-snapshot cap (`512` entities in `WorldSnapshot`), prioritize:
  1. The observer's own entity (`subject_id == observer_id`).
  2. `EntityDespawn` entries so removed entities never linger indefinitely.
  3. Inner-ring (`combat_radius`) entities sorted by ascending distance (tie-break: ascending `EntityId`).
  4. Outer-ring (`visible_radius`) entities sorted by ascending distance (tie-break: ascending `EntityId`).
- Deferred outer-ring entities are emitted on subsequent ticks in round-robin order so no visible subject starves permanently.
