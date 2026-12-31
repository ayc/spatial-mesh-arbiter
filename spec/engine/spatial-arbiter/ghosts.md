# Border-Strip Ghost Replication & Movement Classification

- **Status:** Normative (Resolves `T3-02`)
- **Invariants:** `DET-01`, `DET-02`, `DET-03`, `DET-04`, `NET-03`, `MEM-01`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`GhostUpdate` / `GhostMovementClass` / `GhostQuality` / `Vec2F` / `EntityId`](../../schemas/engine/primitives.yaml), [`LiveConfig`](../../schemas/engine/config.yaml), [`MeshInternalEvent`](../../schemas/engine/envelopes.yaml)
- **Related Specs:** [`tick-loop.md`](tick-loop.md), [`kinematics-collision.md`](kinematics-collision.md), [`interest-management.md`](interest-management.md), [`idempotency-ledger.md`](idempotency-ledger.md)

---

## 1. Purpose

Ghost entities are immutable, lightweight kinematic projections of authoritative entities located near a neighboring Arbiter boundary. They enable cross-boundary collision checks, projectile targeting, and smooth client rendering across cell seams without distributed locks or cross-server state mutation.

- Ghosts MUST NEVER mutate authoritative state, run gameplay callbacks, or emit `HardEventRecord` events.
- When a local projectile hits a Ghost, the simulating Arbiter emits a directed `OpaqueRelay` to the Ghost's `source_arbiter_id`, where the authoritative owner applies deduplication ([`idempotency-ledger.md`](idempotency-ledger.md)) and invokes game logic.
- Ghost storage MAY use an unordered lookup map for read-only cache access only when its iteration order cannot alter authoritative state or emitted messages (`DET-02`); broadcasts and relay generation MUST emit in ascending `EntityId` order.

---

## 2. Source-Side Propagation & Classification (Resolves `T3-02`)

During Step 10 of [`tick-loop.md`](tick-loop.md), an Arbiter iterates its authoritative entities in ascending `EntityId` order and finds every neighbor whose bounding `Rect` intersects the circle `(entity.position, live_config.visible_radius)`.

### 2.1 Movement Classification Rules (`T3-02`)

Before emitting a `GhostUpdate`, the source Arbiter computes `EntityCore.movement_class` (`GhostMovementClass` in [`primitives.yaml`](../../schemas/engine/primitives.yaml)) using exact Q32.32 thresholds from [`LiveConfig`](../../schemas/engine/config.yaml):

| Class | Tag | Normative Source Condition |
| :--- | ---: | :--- |
| **`Teleport`** | `2` | Discrete position reset (spawn snap, scripted relocation, or portal jump) **OR** `fx_hypot_floor(delta_pos.x, delta_pos.y) > live_config.ghost_teleport_distance` (default `"25.0"` units/tick). |
| **`HighSpeed`** | `1` | Not `Teleport`, **AND** `fx_hypot_floor(velocity.x, velocity.y) > live_config.ghost_high_speed_threshold` (default `"15.0"` units/sec). |
| **`Normal`** | `0` | Otherwise. |

- `delta_pos` is `current_position - previous_tick_position` computed via `fx_sub_sat`.
- Threshold values (`ghost_teleport_distance = "25.0"`, `ghost_high_speed_threshold = "15.0"`) are hot-reloadable via `LiveConfig` and MUST match across Arbiters under the same `data_epoch`.

### 2.2 Delta & Keyframe Cadence

To minimize intra-mesh bandwidth, Arbiters do NOT send a `GhostUpdate` every tick for steady straight-line motion:

1. **Delta emission:** Send a `GhostUpdate` over `RudpChannel::Unreliable` whenever kinematics change (velocity delta, `movement_class` transition, or discrete reset).
2. **Keyframe cadence:** Regardless of delta status, emit a `GhostUpdate` with `is_keyframe = true` whenever `current_tick % live_config.keyframe_interval_ticks == 0` (default `30` ticks = 0.5s at 60Hz).
3. **Auth header (`NET-03`):** Every intra-mesh datagram carrying `MeshInternalEvent::GhostUpdate` carries a verified `MeshAuthHeader` per [`ADR-0006`](../../decisions/0006-transport-and-spec-versioning.md).

---

## 3. Receiver-Side Validation & Drift Guard (Resolves `T3-02`)

Upon receiving a `GhostUpdate`, the receiving Arbiter discards packets older than the horizon (`u64_sub_sat(current_tick, update.source_tick) >= MAX_EVENT_AGE_TICKS`). For new entities, it inserts a `Healthy` Ghost at `update.position` with `last_valid_position = update.position`.

For existing Ghosts, the receiver validates displacement before accepting the new pose:

```text
const MAX_GHOST_GAP_TICKS: u64 = 15   // 250ms at 60Hz; separates lag spikes from teleports.

function validate_ghost_update(ghost, update, live_config, static_grid, current_tick):
    raw_gap = u64_sub_sat(update.source_tick, ghost.last_update_tick)
    dt_ticks = min(raw_gap, MAX_GHOST_GAP_TICKS)

    // Teleport snaps directly without drift rejection.
    if update.movement_class == Teleport:
        accept_ghost_state(ghost, update, quality = Healthy)
        return

    observed = fx_hypot_floor(
        fx_sub_sat(update.position.x, ghost.position.x),
        fx_sub_sat(update.position.y, ghost.position.y),
    )

    base_speed = max(fx_hypot_floor(update.velocity.x, update.velocity.y), ghost_ref_speed)
    base_margin = live_config.ghost_anomaly_margin   // Default "1.5"
    margin = if update.movement_class == HighSpeed:
        fx_mul_floor_sat(base_margin, fx_from_i32(2))
    else:
        base_margin

    // Convert speed (units/sec) to per-tick distance using 60Hz denominator if velocity is per-sec,
    // or per-tick velocity directly per shard convention; cap gap by MAX_GHOST_GAP_TICKS.
    expected_max = fx_add_sat(fx_mul_floor_sat(base_speed, fx_from_i32(dt_ticks)), margin)

    anomaly = (observed > expected_max) or (update.movement_class == HighSpeed)
    if anomaly:
        candidates = static_grid.query_segment_aabb(ghost.position, update.position)
        if segment_intersects_any(ghost.position, update.position, candidates):
            // Invalid wall tunnel: freeze at last valid pose and request reliable keyframe.
            ghost.position = ghost.last_valid_position
            ghost.velocity = Vec2F(0, 0)
            ghost.quality = Degraded
            ghost.degraded_until_tick = current_tick + live_config.ghost_degraded_ttl_ticks
            request_reliable_ghost_keyframe(update.entity_id, update.source_arbiter_id)
            return

    if update.movement_class == Normal and observed > expected_max:
        // Non-wall excessive drift: freeze and request reliable correction.
        ghost.position = ghost.last_valid_position
        ghost.velocity = Vec2F(0, 0)
        ghost.quality = Degraded
        ghost.degraded_until_tick = current_tick + live_config.ghost_degraded_ttl_ticks
        request_reliable_ghost_keyframe(update.entity_id, update.source_arbiter_id)
        return

    accept_ghost_state(ghost, update, quality = Healthy)
```

### 3.1 Summary of `T3-02` Rules

- **Gap clamping:** `dt_ticks = min(source_tick - last_tick, 15)` prevents long UDP packet loss gaps from inflating `expected_max` so far that genuine teleports slip through unflagged, while allowing normal jitter bursts up to 250ms to reconcile cleanly.
- **`HighSpeed` margin:** Allows `2 * live_config.ghost_anomaly_margin` (default `"3.0"` units) and still triggers the broadphase `query_segment_aabb` anti-tunneling sweep.
- **`Teleport` snap:** Bypasses drift rejection and snaps directly to `update.position`, restoring `GhostQuality::Healthy`.
- **Degraded repair:** Any rejected tunnel or anomaly marks the Ghost `GhostQuality::Degraded` for `live_config.ghost_degraded_ttl_ticks` (default `12` ticks = 200ms) and requests a reliable keyframe (`is_keyframe = true`) over `RudpChannel::ReliableUnordered` from `source_arbiter_id`.

---

## 4. Dead Reckoning, Quality States & Expiry

On every tick (Step 10 of [`tick-loop.md`](tick-loop.md)):

| State / Condition | Behavior |
| :--- | :--- |
| **`GhostQuality::Healthy`** | Dead-reckon position by adding `velocity` (`q32_32` saturating addition) and update spatial lookup grid. |
| **`GhostQuality::Degraded`** (`current_tick < degraded_until_tick`) | Hold position frozen at `last_valid_position` (zero extrapolation) to avoid tunneling artifacts until a reliable correction keyframe arrives. |
| **Degraded TTL elapsed** (`current_tick >= degraded_until_tick`) | Remain at `last_valid_position` until either a fresh valid update restores `Healthy` or `ghost_render_ttl_ticks` expires. |
| **Render TTL expiry** (`u64_sub_sat(current_tick, last_update_tick) > live_config.ghost_render_ttl_ticks`) | Remove Ghost from local memory and spatial index (default `60` ticks = 1.0s). Emit `DownstreamPayload::EntityDespawn` if previously sent to an Edge observer. |
| **Arbiter crash cleanup** | On `UpdateNeighbors` / crash notification per [`ADR-0005`](../../decisions/0005-v1-arbiter-crash-model.md), purge all Ghosts whose `source_arbiter_id` matches the dead Arbiter immediately. |
| **Ghost-to-Real promotion** | During [`entity-handoff`](../../protocols/entity-handoff.md) or [`merge`](../../protocols/merge.md), remove the local Ghost atomically in the same tick that installs the authoritative `EntityRecord`—never hold both simultaneously. |

---

## 5. Configuration Defaults (`LiveConfig`)

| Parameter | Default | Purpose |
| :--- | :--- | :--- |
| `keyframe_interval_ticks` | `30` | Periodic keyframe emission interval (0.5s at 60Hz). |
| `ghost_anomaly_margin` | `"1.5"` | Base displacement tolerance margin (doubled for `HighSpeed`). |
| `ghost_high_speed_threshold` | `"15.0"` | Speed threshold (units/sec) for `GhostMovementClass::HighSpeed`. |
| `ghost_teleport_distance` | `"25.0"` | Single-tick displacement threshold (units) for `GhostMovementClass::Teleport`. |
| `ghost_degraded_ttl_ticks` | `12` | Freeze window after anomaly rejection (0.2s at 60Hz). |
| `ghost_render_ttl_ticks` | `60` | Stale Ghost eviction timeout (1.0s at 60Hz). |
