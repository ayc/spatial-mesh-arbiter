# Game-Blind Projectiles & Zone Actors

- **Status:** Normative (Resolves `T3-01` & `T3-03`)
- **Invariants:** `DET-01`, `DET-02`, `DET-03`, `DET-04`, `NET-02`, `MEM-01`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`ProjectileActor` / `ZoneActor` / `EntityCore` / `ActionOutcome`](../../schemas/engine/entity_core.yaml), [`CollisionGeometry` / `Vec2F` / `EntityId`](../../schemas/engine/primitives.yaml), [`DilationConfig` / `LiveConfig`](../../schemas/engine/config.yaml)
- **Related Specs:** [`tick-loop.md`](tick-loop.md), [`kinematic-dilation.md`](kinematic-dilation.md), [`kinematics-collision.md`](kinematics-collision.md), [`idempotency-ledger.md`](idempotency-ledger.md), [`../game-plugin/interface.md`](../game-plugin/interface.md), [`../../protocols/projectile-handoff.md`](../../protocols/projectile-handoff.md)

---

## 1. Scope & Game-Blind Ownership (`BOUND-01`)

The Spatial Arbiter simulates `ProjectileActor` and `ZoneActor` instances strictly as spatial, timed collision actors carrying opaque `game_payload: bytes` (`max_len: 2048`). The engine never parses projectile/zone payloads to infer effect types, targeting rules, or domain-specific mechanics.

Every projectile and zone obeys the **Single-Simulator Invariant (`NET-02`)**: on any given tick, at most one Arbiter advances an actor's state or invokes game-plugin callbacks for it.

### 1.1 Deterministic Transient ID & `impact_id` Allocation (`DET-03`)

- **Transient actor IDs:** Arbiters allocate `projectile_id` and `zone_id` locally using `(1u64 << 63) | (u64(arbiter_id) << 32) | u64(local_seq)` (`local_seq: u32` monotonic per Arbiter, starting at `1`; the Mesh Controller strictly allocates `arbiter_id < 2^31`, guaranteeing zero transient ID collisions across all Arbiters). Because Meta-minted persistent `EntityId`s leave bit `63 == 0`, transient actor IDs are globally unique across splits, merges, and handoffs without coordinating with Meta.
- **Deterministic `impact_id` (`uuid`):** Whenever a projectile emits a cross-boundary `OpaqueRelay` or `HardEventRecord`, its `impact_id` is derived deterministically as `digest = SHA-256("SMA-IMPACT-V1" || u64_le(actor_id) || u32_le(impact_sequence) || u64_le(current_tick))[0..16]` with RFC 4122 version-5 / variant bits set (`digest[6] = (digest[6] & 0x0F) | 0x50`, `digest[8] = (digest[8] & 0x3F) | 0x80`). For `ZoneActor` pulses (including replicated wide `local_clipped_only` zones carrying `logical_event_id = Some(envelope.event_id)` and `logical_zone_ordinal`), `impact_id` is derived uniformly across cells as `SHA-256("SMA-ZONE-HIT-V1" || u8(has_logical) || (logical_event_id_bytes || u16_le(logical_zone_ordinal) OR u64_le(zone_id)) || u32_le(pulse_index) || u64_le(victim_id))[0..16]` (setting v5/variant bits) matching [`../game-plugin/interface.md`](../game-plugin/interface.md). Identical replay tuples produce bit-identical `impact_id` values (`DET-03`).

---

## 2. `ProjectileActor` Simulation

During Step 8 of [`tick-loop.md`](tick-loop.md), the Arbiter iterates owned `ProjectileActor` records in **strictly ascending `projectile_id` (`EntityId`) order** (`DET-02`). Uncommitted shadows staged by a boundary handoff ([`projectile-handoff.md`](../../protocols/projectile-handoff.md)) are skipped.

### 2.1 Motion Integration & Cross-Boundary Dilation Blend

1. **Homing steering (`T3-01` Resolution):** When `homing_target` is `Some(target_id)` and the target exists locally with `core.is_active == true` and `core.instance_id == projectile.instance_id` (or as a `Healthy` Ghost with `is_active == true` and matching `instance_id`, `ADR-0008` `P-56`), steer `velocity` toward `target.position` while preserving constant speed `speed = fx_hypot_floor(vel.x, vel.y)` and clamping angular turn per tick to `max_angle = projectile.max_turn_rate_rad_per_tick` (on `max_turn_rate_rad_per_tick <= 0`, zero clamping / unlimited turn):
   ```text
   desired = target.position - projectile.position
   if fx_hypot_floor(desired.x, desired.y) > 0 and speed > 0:
       cur_u = vel / speed; des_u = desired / hypot(desired)
       cos_a = fx_clamp(cur_u.x * des_u.x + cur_u.y * des_u.y, -1.0, 1.0)
       if max_angle > 0 and cos_a < fx_cos_rad(max_angle):
           cross = cur_u.x * des_u.y - cur_u.y * des_u.x
           sin_max = if cross >= 0: fx_sin_rad(max_angle) else: -fx_sin_rad(max_angle)
           cos_max = fx_cos_rad(max_angle)
           new_dir = Vec2F(cur_u.x * cos_max - cur_u.y * sin_max, cur_u.x * sin_max + cur_u.y * cos_max)
       else:
           new_dir = des_u
       projectile.velocity = Vec2F(new_dir.x * speed, new_dir.y * speed)   // Exact Q32.32 fx_mul_floor_sat
   ```
   Non-homing projectiles (`homing_target == None`) skip steering entirely.
2. **Cross-boundary blend dilation:** Compute `step_dilation` using `compute_blend_dilation` from [`kinematic-dilation.md`](kinematic-dilation.md) §4 against the shared neighbor boundary and `live_config.dilation.cross_boundary_blend_width_meters` (default `"4.0"` m). When not inside a boundary blend band, `step_dilation == dilation_factor`.
3. **Euler step (`velocity` in meters/second, `TICK_HZ = 60`):**

```text
const TICK_HZ_Q32: q32_32 = fx_from_i32(60)
prev_pos = projectile.position
projectile.position = Vec2F(
    x = fx_add_sat(prev_pos.x, fx_div_trunc_sat(fx_mul_floor_sat(projectile.velocity.x, step_dilation), TICK_HZ_Q32)),
    y = fx_add_sat(prev_pos.y, fx_div_trunc_sat(fx_mul_floor_sat(projectile.velocity.y, step_dilation), TICK_HZ_Q32)),
)
```

4. **Static obstacle check:** Run `static_grid.query_segment_aabb(prev_pos, projectile.position)` ([`kinematics-collision.md`](kinematics-collision.md) §3). If blocked by static geometry, halt at the entry intersection and evaluate impact/area detonation (§2.3) if `projectile.detonate_on_impact == true` before despawning.
5. **Boundary handoff check:** If the projected next position exits the local cell into a neighbor's jurisdiction (tie-broken by depth then lowest `arbiter_id`), initiate the `Prepare -> Ack -> Commit` protocol defined in [`../../protocols/projectile-handoff.md`](../../protocols/projectile-handoff.md). Do not rewrite `position` or `velocity` during handoff.

### 2.2 Timer Decrement & Armed Fuse Guard

After motion integration:

- **`fuse_remaining_ticks == 0` means no fuse timer:** The projectile is armed immediately on spawn and detonates only on impact or hit-cap exhaustion (`64` hits). A fuse timer is armed **iff `fuse_remaining_ticks > 0`** (decremented at fixed 60Hz via `u32_sub_sat`, never scaled by dilation, `DET-04`); while `fuse_remaining_ticks > 0`, the projectile does not evaluate entity collision hits, and it triggers fuse detonation on the exact transition `1 -> 0`.
- Decrement `ttl_ticks` using fixed 60Hz saturating subtraction by `1`. TTL expiry (`ttl_ticks == 0` without fuse `1 -> 0` or impact) removes the projectile cleanly **without** engine-triggered AoE detonation. Game-layer `expiry: detonate` policies (see [`docs-game-compiler/02-schema-and-validation.md`](../../../docs-game-compiler/02-schema-and-validation.md) §6.7.2 and [`ADR-0008`](../../decisions/0008-compiler-seam-and-primitive-contract.md)) lower via either (a) plugin-owned TTL tracking + `ActionOutcome.despawn_projectiles` + spatial AoE query, or (b) a matching `fuse_remaining_ticks` / `ZoneActor` fuse countdown (`1 -> 0` triggers detonation).
- **Spawn speed cap:** At projectile spawn validation, define `min_dim = min(width, length)` for `CollisionGeometry::Box` and `min_dim = min(radius, 2 * radius * sin(min(angle_degrees / 2, 90°)))` (chord aperture width) for `CollisionGeometry::Cone`, and reject/clamp any projectile whose `speed_per_tick > 8 * min_dim` to bound per-tick travel for fixed-step Cone sub-sampling.

### 2.3 Swept Collision Evaluation, Pierce & Area Detonation

For each armed projectile moving along segment `[prev_pos, projectile.position]`, evaluate **swept collision** against candidate targets:
- **`CollisionGeometry::Circle`:** Exact continuous segment-to-circle closest-point capsule check (`c_pos = clamp(dot(target - prev_pos, seg) / dot(seg, seg), 0, 1)`) with `effective_tol = fx_add_sat(live_config.ghost_anomaly_margin, target.radius)`.
- **`CollisionGeometry::Box`:** Exact continuous Q32.32 local-frame closed slab test (zero corner tunneling!): transform `rel0 = target - prev_pos` and `rel1 = target - projectile.position` independently by `-rotation` into local `(lx0, ly0)` and `(lx1, ly1)`, and run the exact integer-rational closed slab test for segment `[(lx0, ly0), (lx1, ly1)]` against `[-half_w, +half_w] x [-half_l, +half_l]` (`half_w = width / 2 + tol`, `half_l = length / 2 + tol`).
- **`CollisionGeometry::Cone`:** Normative deterministic **fixed-step sub-sampling** (not analytic continuous zero-tunneling): sample translated sub-steps uniformly along `[prev_pos, projectile.position]` with step size `<= min(0.0625 m, radius / 16)` (evaluating `t = i / steps` for `i = 0..=steps`). The discrete fixed-step sample set IS the canonical behavioral contract across all conforming runtimes (`DET-03`).

Combine matching local targets and Ghost targets with **matching `instance_id == projectile.instance_id`** (`ADR-0008` `P-56`), filter out `owner_id`, `is_active == false`, and existing `projectile.hit_entities`, sort candidates in **strictly ascending `EntityId` order** (`DET-02`), and process each candidate:

1. **Authoritative local vs. Ghost victim:**
   - Append `victim_id` into `projectile.hit_entities` while preserving strictly ascending `EntityId` order in `hit_entities` (`max_len: 64`).
   - Increment `projectile.impact_sequence += 1`.
   - If locally owned: invoke `on_projectile_hit(ctx, projectile, victim.core, Some(victim.game_ext), world, recorded_rng)` and apply `ActionOutcome` in ascending `EntityId` order.
   - If border Ghost: derive deterministic `impact_id` (§1.1), reserve `(impact_id, ghost.entity_id)` in [`idempotency-ledger.md`](idempotency-ledger.md), and on `Inserted` invoke `on_projectile_hit(ctx, projectile, ghost_core_view, None, world, recorded_rng)` (suppress on `Duplicate`, fail closed + increment `overflow_drop_count` on `Overflow`), stamping `(event_id = impact_id, target_arbiter_id = ghost.source_arbiter_id, target_id = ghost.entity_id, impact_tick = current_tick)` onto returned `OpaqueRelay` entries transmitted via `RudpChannel::ReliableUnordered` (`NET-03`).
   - Decrement `pierce_remaining` (`u16_sub_sat(pierce_remaining, 1)`). Stop collecting victims once `pierce_remaining == 0` or `len(projectile.hit_entities) == 64`. Reaching `64` recorded hits terminates and removes the projectile immediately after emitting its detonation (if any) so a 65th append can never occur.
2. **Area detonation & direct-hit dedupe (`detonate_on_impact` / fuse expiry):** When removing a `ProjectileActor` due to wall collision, collision exhaustion (`pierce_remaining == 0` or `len(hit_entities) == 64`), fuse expiry (`1 -> 0` transition), or `ttl_ticks == 0`:
   - If removal is triggered by fuse `1 -> 0` expiry OR `(projectile.detonate_on_impact == true and wall_or_hit_triggered)`, execute the deterministic area detonation sweep across all eligible active local entities + Ghosts in ascending `EntityId` order, **explicitly excluding directly-struck victims already present in `projectile.hit_entities`** so no victim is hit twice by the same projectile's same-tick impact + AoE detonation.
   - Remove the `ProjectileActor` from the active map immediately afterward.

---

## 3. `ZoneActor` Periodic Pulse Simulation

A `ZoneActor` represents a stationary or entity-attached periodic collision region stored in [`engine.entity_core`](../../schemas/engine/entity_core.yaml). During Step 8 of [`tick-loop.md`](tick-loop.md), the Arbiter iterates owned `ZoneActor` records in **strictly ascending `zone_id` (`EntityId`) order** (`DET-02`).

### 3.1 Attachment & Position Tracking

- If `attached_entity` is `Some(target_id)`:
  - If `target_id` is locally owned and `core.is_active == true`, set `zone.position = entities[target_id].core.position` before evaluating pulses.
  - If `target_id` is no longer present or inactive, set `remaining_duration_ticks = 0` to expire the zone cleanly.
- If `attached_entity` is `None`, `zone.position` remains fixed at its spawn coordinate.

### 3.2 Pulse Schedule & Duration Lifecycle

```text
function tick_zone(zone, entities_asc, ghosts_asc, current_tick):
    if zone.remaining_duration_ticks == 0:
        return RemoveZone

    zone.remaining_duration_ticks -= 1
    if zone.fuse_remaining_ticks > 0:
        zone.fuse_remaining_ticks -= 1
        if zone.fuse_remaining_ticks > 0:
            return if zone.remaining_duration_ticks == 0: RemoveZone else: KeepZone

    if zone.ticks_until_next_pulse > 0:
        zone.ticks_until_next_pulse -= 1
        return if zone.remaining_duration_ticks == 0: RemoveZone else: KeepZone

    // Pulse fires on this tick: independent per-pulse geometric overlap over active locals (+ non-duplicate Ghosts iff local_clipped_only == false) with matching instance_id in ascending EntityId order (ADR-0008 P-56).
    victims = merge_sorted_unique_asc(
        [eid for (eid, e) in entities_asc if e.core.is_active and e.core.instance_id == zone.instance_id and geometry_overlaps(zone.collision, zone.position, e.core.position, e.core.radius)],
        [] if zone.local_clipped_only else [gid for (gid, g) in ghosts_asc if g.is_active and g.instance_id == zone.instance_id and gid not in entities_asc and geometry_overlaps(zone.collision, zone.position, g.position, g.radius)],
    )

    for victim_id in victims:   // Already ascending EntityId (DET-02)
        zone.impact_sequence += 1
        if victim_id in entities_asc:
            apply_outcome(on_projectile_hit(ctx, zone_as_projectile_view(zone), entities[victim_id].core, Some(entities[victim_id].game_ext), world, recorded_rng))
        else:
            impact_id = derive_zone_hit_id(zone.zone_id, zone.pulse_index, victim_id, zone.logical_event_id, zone.logical_zone_ordinal)
            if ledger.try_record(current_tick, current_tick, (impact_id, victim_id)) == Inserted:
                apply_outcome(on_projectile_hit(ctx, zone_as_projectile_view(zone), ghost_core_view(ghosts[victim_id]), None, world, recorded_rng))
    zone.pulse_index += 1

    // Reset to (pulse_interval_ticks - 1) so a zone with interval P fires every exact P ticks (not P + 1).
    zone.ticks_until_next_pulse = if zone.pulse_interval_ticks > 0: zone.pulse_interval_ticks - 1 else: 0
    if zone.remaining_duration_ticks == 0:
        return RemoveZone
    return KeepZone
```

- **Independent pulses:** Hit eligibility is recomputed fresh on every pulse tick. Entering/leaving between pulses produces no missed or cached duplicate hits.
- **Arming fuse (`fuse_remaining_ticks`):** While `fuse_remaining_ticks > 0`, the zone counts down at 60Hz (`DET-04`) without pulsing; on reaching `0`, its pulse schedule executes immediately.
- **Cross-boundary zone ownership & handoff (`T3-03` Resolution):**
  - **Attached zones (`attached_entity: Some(entity_id)`):** Enforce **`MAX_ATTACHED_ZONES_PER_HOST = 8`** deterministically at zone creation time (reject the 9th attached zone on a single host entity so live state is always handoff-transferable; unattached world zones still allow up to `16` per callback). Attached `ZoneActor` records transfer **atomically inside `EntitySnapshot.attached_zones`** (`max_len: 8`) whenever the host entity migrates via [`entity-handoff.md`](../../protocols/entity-handoff.md) (or inside `SplitSnapshot.zones` / `MergeSnapshot.zones`). They are never handed off out-of-band.
  - **Static zones crossing cell seams or split lines:** When `local_clipped_only == false`, a static `ZoneActor` is simulated **exclusively by the Arbiter owning `zone.position`** (`NET-02`), evaluating border Ghosts via `OpaqueRelay` + idempotency ledger deduplication rather than duplicating the `ZoneActor`. When `local_clipped_only == true` (wide multi-cell zones spawned from `GlobalEventEnvelope`), set `logical_event_id = Some(envelope.event_id)` and distinct `logical_zone_ordinal` (`0, 1, ...`); each intersecting Arbiter evaluates **only** locally owned entities (skipping Ghosts), replicates the `ZoneActor` to intersecting child cells on split, and deduplicates by `(zone_id, logical_event_id, logical_zone_ordinal)` on merge (`merge.md`).

---

## 4. Epoch Pinning & Bounded Capacity

- Every `ProjectileActor` and `ZoneActor` records `data_epoch: u32` at creation. Callbacks invoked during hits or pulses MUST validate against the actor's pinned `data_epoch` so mid-flight actors never mix incompatible game definitions.
- Active projectile and zone tables MUST obey deployment memory caps (`MEM-01`); split/merge snapshot caps are `4096` projectiles and `512` zones per [`handoffs.yaml`](../../schemas/engine/handoffs.yaml).
