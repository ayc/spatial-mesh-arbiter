# Game-Blind Projectiles & Zone Actors

- **Status:** Normative (Open gaps: `GAP(T3-01)`, `GAP(T3-03)`)
- **Invariants:** `DET-01`, `DET-02`, `DET-03`, `DET-04`, `NET-02`, `MEM-01`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`ProjectileActor` / `ZoneActor` / `EntityCore` / `ActionOutcome`](../../schemas/engine/entity_core.yaml), [`CollisionGeometry` / `Vec2F` / `EntityId`](../../schemas/engine/primitives.yaml), [`DilationConfig` / `LiveConfig`](../../schemas/engine/config.yaml)
- **Related Specs:** [`tick-loop.md`](tick-loop.md), [`kinematic-dilation.md`](kinematic-dilation.md), [`kinematics-collision.md`](kinematics-collision.md), [`idempotency-ledger.md`](idempotency-ledger.md), [`../game-plugin/interface.md`](../game-plugin/interface.md), [`../../protocols/projectile-handoff.md`](../../protocols/projectile-handoff.md)

---

## 1. Scope & Game-Blind Ownership (`BOUND-01`)

The Spatial Arbiter simulates `ProjectileActor` and `ZoneActor` instances strictly as spatial, timed collision actors carrying opaque `game_payload: bytes` (`max_len: 2048`). The engine never parses projectile/zone payloads to infer effect types, targeting rules, or domain-specific mechanics.

Every projectile and zone obeys the **Single-Simulator Invariant (`NET-02`)**: on any given tick, at most one Arbiter advances an actor's state or invokes game-plugin callbacks for it.

### 1.1 Deterministic Transient ID & `impact_id` Allocation (`DET-03`)

- **Transient actor IDs:** Arbiters allocate `projectile_id` and `zone_id` locally using `(1u64 << 63) | (u64(arbiter_id) << 32) | u64(local_seq)` (`local_seq: u32` monotonic per Arbiter, starting at `1`; the Mesh Controller strictly allocates `arbiter_id < 2^31`, guaranteeing zero transient ID collisions across all Arbiters). Because Meta-minted persistent `EntityId`s leave bit `63 == 0`, transient actor IDs are globally unique across splits, merges, and handoffs without coordinating with Meta.
- **Deterministic `impact_id` (`uuid`):** Whenever a projectile or zone emits a cross-boundary `OpaqueRelay` or `HardEventRecord`, its `impact_id` is derived deterministically as `digest = SHA-256("SMA-IMPACT-V1" || u64_le(actor_id) || u32_le(impact_sequence) || u64_le(current_tick))[0..16]` with RFC 4122 version-5 / variant bits **unconditionally** set: `digest[6] = (digest[6] & 0x0F) | 0x50`, `digest[8] = (digest[8] & 0x3F) | 0x80`. Identical replay tuples produce bit-identical `impact_id` values (`DET-03`).

---

## 2. `ProjectileActor` Simulation

During Step 8 of [`tick-loop.md`](tick-loop.md), the Arbiter iterates owned `ProjectileActor` records in **strictly ascending `projectile_id` (`EntityId`) order** (`DET-02`). Uncommitted shadows staged by a boundary handoff ([`projectile-handoff.md`](../../protocols/projectile-handoff.md)) are skipped.

### 2.1 Motion Integration & Cross-Boundary Dilation Blend

1. **Optional homing steering (`GAP(T3-01)`):** When `homing_target` is `Some(target_id)` and the target exists locally with `core.is_active == true` (or as a `Healthy` Ghost), compute the unit direction toward the target and orient `velocity` at the projectile's current speed magnitude.
   - `GAP(T3-01)`: Deterministic Q32.32 angular turn-rate clamping and placement of `max_turn_rate_rad_per_tick` remain open in [`spec/gaps/T3-01-projectile-turn-rate.md`](../../gaps/T3-01-projectile-turn-rate.md). Non-homing projectiles skip steering entirely.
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

4. **Static obstacle check:** Run `static_grid.query_segment_aabb(prev_pos, projectile.position)` ([`kinematics-collision.md`](kinematics-collision.md) §3). If blocked by static geometry, trigger detonation/despawn (§2.3) immediately at the impact point.
5. **Boundary handoff check:** If the projected next position exits the local cell into a neighbor's jurisdiction (tie-broken by depth then lowest `arbiter_id`), initiate the `Prepare -> Ack -> Commit` protocol defined in [`../../protocols/projectile-handoff.md`](../../protocols/projectile-handoff.md). Do not rewrite `position` or `velocity` during handoff.

### 2.2 Timer Decrement & Armed Fuse Guard

After motion integration:

- Decrement `fuse_remaining_ticks` using saturating subtraction by `1` (or scaled integer counter step per template convention). While `fuse_remaining_ticks > 0`, the projectile is **unarmed** and MUST NOT evaluate entity collision hits.
- Decrement `ttl_ticks` using saturating subtraction by `1`.
- If a projectile transitions from `fuse_remaining_ticks > 0` to `fuse_remaining_ticks == 0`, it arms immediately and may trigger collision or fuse detonation on the current tick.

### 2.3 Swept Collision Evaluation, Pierce & Detonation Triggers

For each armed projectile moving along segment `[prev_pos, projectile.position]`, collect candidate targets using **swept segment-to-target evaluation**: compute the closest point `c_pos` on segment `[prev_pos, projectile.position]` to `target.position` (using exact Q32.32 clamped projection `t = clamp(dot(target - prev_pos, seg) / dot(seg, seg), 0, 1)`) and test `CollisionGeometry` overlap ([`kinematics-collision.md`](kinematics-collision.md) §5) centered at `c_pos` with `effective_tol = fx_add_sat(live_config.ghost_anomaly_margin, target.radius)` (for stationary `prev_pos == projectile.position`, `c_pos == projectile.position`). This eliminates high-speed projectile tunneling past thin targets while keeping `Circle`, `Cone`, and `Box` semantics uniform.

1. **Authoritative local targets:** Iterate owned entities in **strictly ascending `EntityId` order** (`DET-02`). Skip `entity_id == projectile.owner_id`, any entity with `core.is_active == false`, and any `entity_id` already recorded in `projectile.hit_entities` (`max_len: 64`, preventing a piercing projectile from hitting the same entity on consecutive ticks while traversing its bounding radius).
   - For each overlapping victim, append `entity_id` to `projectile.hit_entities`, increment `projectile.impact_sequence += 1`, invoke `on_projectile_hit(ctx, projectile, victim.core, Some(victim.game_ext), world, recorded_rng)` ([`../game-plugin/interface.md`](../game-plugin/interface.md)), and apply the returned `ActionOutcome` in ascending `EntityId` order.
   - Decrement `pierce_remaining` **after** registering the hit (`pierce_remaining = u16_sub_sat(pierce_remaining, 1)`). `pierce_remaining` counts **remaining hits allowed before despawn** (`pierce_remaining == 1` means single-hit: first hit decrements `1 -> 0` and immediately removes the projectile; `pierce_remaining == 0` is treated identically as single-hit and removes on first hit). Stop evaluating further victims once `pierce_remaining == 0` or `len(projectile.hit_entities) == 64`.
2. **Ghost targets (cross-boundary):** Check overlapping Ghost entities in ascending `EntityId` order (excluding `owner_id` and `projectile.hit_entities`). On hit, append `ghost.entity_id` to `projectile.hit_entities`, increment `projectile.impact_sequence += 1`, derive deterministic `impact_id` per §1.1, and reserve `(impact_id, ghost.entity_id)` in the [Event Idempotency Ledger](idempotency-ledger.md).
   - On `Inserted`: invoke `on_projectile_hit(ctx, projectile, ghost_core_view, None, world, recorded_rng)` so the game plugin builds its canonical game-specific `OpaqueRelay` payload inside `ActionOutcome.outgoing_relays` (for example, Boids' 22-byte `[version, dir_x, dir_y, force]` steering impulse or ARPG's `ArpgCrossSeamHitPayload`); the engine stamps `event_id = impact_id`, `target_arbiter_id = ghost.source_arbiter_id`, `target_id = ghost.entity_id`, and `impact_tick = current_tick` on each emitted relay, transmits over `RudpChannel::ReliableUnordered` (`NET-03`), decrements `pierce_remaining`, and stops if `pierce_remaining == 0`.
   - On `Duplicate`: suppress silently.
   - On `Overflow`: fail closed (do not invoke callback or relay; increment `overflow_drop_count`).
3. **Detonation / removal triggers:** Remove the `ProjectileActor` from the active map when **any** of the following holds:
   - Static obstacle collision occurred.
   - Collision exhaustion: a hit was registered and `pierce_remaining == 0` after decrement.
   - `fuse_remaining_ticks == 0` on a fuse-detonating actor whose timer fired this tick.
   - `ttl_ticks == 0`.

Before removing a detonating projectile, if the game template binds a detonation hook, execute `on_projectile_hit` / relay logic with deterministic IDs derived from `(projectile_id, impact_sequence, current_tick)` so retries deduplicate cleanly across boundaries.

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
function tick_zone(zone, entities_asc, current_tick):
    if zone.remaining_duration_ticks == 0:
        return RemoveZone

    zone.remaining_duration_ticks -= 1

    if zone.ticks_until_next_pulse > 0:
        zone.ticks_until_next_pulse -= 1
        return KeepZone

    // Pulse fires on this tick: independent per-pulse geometric overlap.
    victims = []
    for (entity_id, entity) in entities_asc:   // DET-02
        if not entity.core.is_active:
            continue
        if geometry_overlaps(zone.collision, zone.position, entity.core.position, entity.core.radius):
            victims.push(entity_id)

    for victim_id in victims:   // Already ascending EntityId
        zone.impact_sequence += 1
        // Canonical zone_as_projectile_view(zone) projection:
        //   ProjectileActor { projectile_id: zone.zone_id, owner_id: zone.owner_id,
        //     position: zone.position, velocity: Vec2F(0, 0), collision: zone.collision,
        //     homing_target: None, pierce_remaining: 0, hit_entities: [],
        //     fuse_remaining_ticks: 0, ttl_ticks: zone.remaining_duration_ticks,
        //     origin_arbiter_id: self.arbiter_id, impact_sequence: zone.impact_sequence,
        //     data_epoch: zone.data_epoch, game_payload: zone.game_payload }
        apply_outcome(on_projectile_hit(ctx, zone_as_projectile_view(zone), entities[victim_id].core, Some(entities[victim_id].game_ext), world, recorded_rng))

    // Reset to (pulse_interval_ticks - 1) so a zone with interval P fires every exact P ticks (not P + 1).
    zone.ticks_until_next_pulse = if zone.pulse_interval_ticks > 0: zone.pulse_interval_ticks - 1 else: 0
    if zone.remaining_duration_ticks == 0:
        return RemoveZone
    return KeepZone
```

- **Independent pulses:** Hit eligibility is recomputed fresh on every pulse tick. Entering/leaving between pulses produces no missed or cached duplicate hits.
- **Interval guard:** When spawning a `ZoneActor`, `pulse_interval_ticks` SHOULD be `>= 1` to avoid continuous per-tick re-trigger loops unless explicitly intended.
- **Split & merge transfer:** Live `ZoneActor` records serialize verbatim in `SplitSnapshot.zones` and `MergeSnapshot.zones` ([`handoffs.yaml`](../../schemas/engine/handoffs.yaml)).
- **Cross-boundary zone handoff (`GAP(T3-03)`):** Atomic transfer rules for attached zones crossing cell borders and split lines bisecting static zone `CollisionGeometry` remain open in [`spec/gaps/T3-03-zone-actor-handoff.md`](../../gaps/T3-03-zone-actor-handoff.md).

---

## 4. Epoch Pinning & Bounded Capacity

- Every `ProjectileActor` and `ZoneActor` records `data_epoch: u32` at creation. Callbacks invoked during hits or pulses MUST validate against the actor's pinned `data_epoch` so mid-flight actors never mix incompatible game definitions.
- Active projectile and zone tables MUST obey deployment memory caps (`MEM-01`); split/merge snapshot caps are `4096` projectiles and `512` zones per [`handoffs.yaml`](../../schemas/engine/handoffs.yaml).
