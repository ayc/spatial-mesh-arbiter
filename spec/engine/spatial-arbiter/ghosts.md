# Border-Strip Ghost Replication & Movement Classification

- **Status:** Normative (Resolves `T3-02`)
- **Invariants:** `DET-01`, `DET-02`, `DET-03`, `DET-04`, `NET-03`, `MEM-01`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`GhostUpdate` / `GhostMovementClass` / `GhostQuality` / `Vec2F` / `EntityId`](../../schemas/engine/primitives.yaml), [`LiveConfig`](../../schemas/engine/config.yaml), [`MeshInternalEvent`](../../schemas/engine/envelopes.yaml)
- **Related Specs:** [`tick-loop.md`](tick-loop.md), [`kinematics-collision.md`](kinematics-collision.md), [`interest-management.md`](interest-management.md), [`idempotency-ledger.md`](idempotency-ledger.md)

---

## 1. Purpose

Ghost entities are lightweight, read-only kinematic projections of authoritative entities near a neighboring Arbiter boundary, carrying `position`, `velocity`, `facing`, `radius`, `is_active`, `movement_class`, `group_tag`, `instance_id` (`ADR-0008` `P-56`), and opaque `game_ext_summary: bytes` (`max_len: 128`). They enable cross-boundary collision checks, projectile targeting, and smooth client rendering across cell seams without distributed locks or cross-server state mutation.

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
2. **Keyframe cadence:** Regardless of delta status, emit a `GhostUpdate` with `is_keyframe = true` whenever `current_tick % live_config.keyframe_interval_ticks == 0` (default `10` ticks = 166ms at 60Hz).
3. **Auth header (`NET-03`):** Every intra-mesh datagram carrying `MeshInternalEvent::GhostUpdate` carries a verified `MeshAuthHeader` per [`ADR-0006`](../../decisions/0006-transport-and-spec-versioning.md).

---

## 3. Receiver-Side Validation & Drift Guard (Resolves `T3-02`)

Upon receiving a `GhostUpdate`, the receiving Arbiter discards stale out-of-order packets (`update.source_tick < ghost.last_update_tick`) **and** packets older than the horizon (`u64_sub_sat(current_tick, update.source_tick) >= MAX_EVENT_AGE_TICKS`) **before** evaluating `is_keyframe` so delayed UDP packets can never overwrite a fresher position. For new entities, it inserts a `Healthy` Ghost initialized with `position`, `velocity`, `facing`, `radius`, `is_active`, `movement_class`, `group_tag`, `instance_id`, `game_ext_summary`, and `last_valid_position = update.position`.

For existing Ghosts, the receiver validates displacement before accepting the new pose:

```text
const MAX_GHOST_GAP_TICKS: u64 = 15   // 250ms at 60Hz; separates lag spikes from teleports.

function validate_ghost_update(ghost, update, live_config, static_grid, current_tick):
    // Strict monotonic source_tick guard BEFORE is_keyframe (drops stale reordered UDP packets):
    if update.source_tick < ghost.last_update_tick:
        return
    if u64_sub_sat(current_tick, update.source_tick) >= MAX_EVENT_AGE_TICKS:
        return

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

    base_speed = max(
        fx_hypot_floor(update.velocity.x, update.velocity.y),
        fx_hypot_floor(ghost.velocity.x, ghost.velocity.y),
    )   // meters/second (canonical velocity unit)
    base_margin = live_config.ghost_anomaly_margin   // Default "0.75" meters
    // Authoritative keyframe bypass (periodic keyframe or RequestGhostKeyframe reply):
    // unconditionally snap position/velocity/group_tag and restore Healthy so displaced
    // Degraded Ghosts repair cleanly instead of looping in drift rejection.
    if update.is_keyframe:
        accept_ghost_state(ghost, update, quality = Healthy)
        return

    margin = if update.movement_class == HighSpeed:
        fx_mul_floor_sat(base_margin, fx_from_i32(2))
    else:
        base_margin

    // Convert speed (meters/sec) over dt_ticks at 60Hz to meters; cap gap by MAX_GHOST_GAP_TICKS (15).
    expected_max = fx_add_sat(
        fx_div_trunc_sat(fx_mul_floor_sat(base_speed, fx_from_i32(dt_ticks)), fx_from_i32(60)),
        margin,
    )

    anomaly = (observed > expected_max) or (update.movement_class == HighSpeed)
    if anomaly:
        candidates = static_grid.query_segment_aabb(ghost.position, update.position)
        if segment_intersects_any(ghost.position, update.position, candidates):
            // Invalid wall tunnel: freeze at last valid pose and send MeshInternalEvent::RequestGhostKeyframe.
            ghost.position = ghost.last_valid_position
            ghost.velocity = Vec2F(0, 0)
            ghost.quality = Degraded
            ghost.degraded_until_tick = current_tick + live_config.ghost_degraded_ttl_ticks
            emit MeshInternalEvent::RequestGhostKeyframe(update.entity_id, self.arbiter_id)
            return

    if update.movement_class == Normal and observed > expected_max:
        // Non-wall excessive drift: freeze and send MeshInternalEvent::RequestGhostKeyframe.
        ghost.position = ghost.last_valid_position
        ghost.velocity = Vec2F(0, 0)
        ghost.quality = Degraded
        ghost.degraded_until_tick = current_tick + live_config.ghost_degraded_ttl_ticks
        emit MeshInternalEvent::RequestGhostKeyframe(update.entity_id, self.arbiter_id)
        return

    accept_ghost_state(ghost, update, quality = Healthy)
```

### 3.1 Summary of `T3-02` Rules

- **Gap clamping:** `dt_ticks = min(source_tick - last_tick, 15)` prevents long UDP packet loss gaps from inflating `expected_max` so far that genuine teleports slip through unflagged, while allowing normal jitter bursts up to 250ms to reconcile cleanly.
- **`HighSpeed` margin:** Allows `2 * live_config.ghost_anomaly_margin` (default `"1.5"` meters) and still triggers the broadphase `query_segment_aabb` anti-tunneling sweep.
- **`Teleport` & `is_keyframe` snap:** Both `GhostMovementClass::Teleport` and monotonic-fresh authoritative keyframes (`update.is_keyframe == true`, emitted periodically every `keyframe_interval_ticks` or immediately upon `MeshInternalEvent::RequestGhostKeyframe`, provided `update.source_tick >= ghost.last_update_tick`) bypass drift rejection, mirror `(position, velocity, facing, radius, is_active, group_tag, instance_id, game_ext_summary)`, snap directly to `update.position`/`velocity`, and restore `GhostQuality::Healthy`.
- **Degraded repair:** Any rejected non-keyframe tunnel or anomaly marks the Ghost `GhostQuality::Degraded` for `live_config.ghost_degraded_ttl_ticks` (default `30` ticks = 500ms) and sends `MeshInternalEvent::RequestGhostKeyframe` over `RudpChannel::ReliableUnordered` to `source_arbiter_id`; the authoritative sender immediately replies with `GhostUpdate { is_keyframe: true, ... }` over `RudpChannel::ReliableUnordered` (routine deltas and periodic keyframes stay on `RudpChannel::Unreliable`, matching `ADR-0006` §2.2).

---

## 4. Dead Reckoning, Quality States & Expiry

On every tick (Step 10 of [`tick-loop.md`](tick-loop.md)):

| State / Condition | Behavior |
| :--- | :--- |
| **`GhostQuality::Healthy`** | Dead-reckon position by adding `fx_div_trunc_sat(fx_mul_floor_sat(velocity, neighbor.dilation_factor), fx_from_i32(60))` (`q32_32` saturating addition, scaling by `source_arbiter_id`'s cached `NeighborRegion.dilation_factor` so Ghosts track dilated neighbors accurately without running ahead) and update spatial lookup grid. |
| **`GhostQuality::Degraded`** (`current_tick < degraded_until_tick`) | Hold position frozen at `last_valid_position` (zero extrapolation) to avoid tunneling artifacts until a reliable correction keyframe arrives. |
| **Degraded TTL elapsed** (`current_tick >= degraded_until_tick`) | Remain at `last_valid_position` until either a fresh valid update restores `Healthy` or `ghost_render_ttl_ticks` expires. |
| **Render TTL expiry** (`u64_sub_sat(current_tick, last_update_tick) > live_config.ghost_render_ttl_ticks`) | Remove Ghost from local memory and spatial index (default `120` ticks = 2.0s). Emit `DownstreamPayload::EntityDespawn` if previously sent to an Edge observer. |
| **Arbiter crash cleanup** | On `ControllerCommand::UpdateNeighbors` / `ControllerCommand::AbortPendingHandoffs` per [`ADR-0005`](../../decisions/0005-v1-arbiter-crash-model.md), purge all Ghosts whose `source_arbiter_id` matches the dead Arbiter immediately. |
| **Ghost-to-Real promotion** | During [`entity-handoff`](../../protocols/entity-handoff.md) or [`merge`](../../protocols/merge.md), remove the local Ghost atomically in the same tick that installs the authoritative `EntityRecord`—never hold both simultaneously. |

---

## 5. Configuration Defaults (`LiveConfig`)

| Parameter | Default | Purpose |
| :--- | :--- | :--- |
| `keyframe_interval_ticks` | `10` | Periodic keyframe emission interval (166ms at 60Hz). |
| `ghost_anomaly_margin` | `"0.75"` | Base displacement tolerance margin in meters (doubled for `HighSpeed`). |
| `ghost_high_speed_threshold` | `"15.0"` | Speed threshold (meters/sec) for `GhostMovementClass::HighSpeed`. |
| `ghost_teleport_distance` | `"25.0"` | Single-tick displacement threshold (meters) for `GhostMovementClass::Teleport`. |
| `ghost_degraded_ttl_ticks` | `30` | Freeze window after anomaly rejection (500ms at 60Hz). |
| `ghost_render_ttl_ticks` | `120` | Stale Ghost eviction timeout (2.0s at 60Hz). |
