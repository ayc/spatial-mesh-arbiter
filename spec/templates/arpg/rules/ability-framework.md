# ARPG Ability Framework & Data-Driven Delivery

- **Status:** Normative (Open gaps: `GAP(T1-06)`)
- **Invariants:** `DET-01`, `DET-02`, `DET-03`, `MEM-01`, `MEM-02`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`SpellData` / `DamageType` / `DamageOrigin` / `TargetingMode` / `AbilityCastPayload` / `ArpgProjectilePayload` / `ArpgZonePayload` / `CombatContext`](../../../schemas/templates/arpg/abilities.yaml), [`ArpgIntentId`](../../../schemas/templates/arpg/intents.yaml), [`ArpgEntityExt` / `ActiveStatusEffect`](../../../schemas/templates/arpg/stats.yaml)
- **Related Specs:** [`combat-pipeline.md`](./combat-pipeline.md), [`attributes-and-stats.md`](./attributes-and-stats.md), [`global-events.md`](./global-events.md), [`../../../engine/spatial-arbiter/projectiles.md`](../../../engine/spatial-arbiter/projectiles.md), [`../data/sample_abilities.json`](../data/sample_abilities.json)

This specification defines how data-driven ARPG abilities (`SpellData`) validate client intents, spend resources and cooldowns, encode opaque projectile and zone payloads over engine-blind spatial actors, apply status effects, and trigger cascading procs. Concrete JSON examples live in [`../data/sample_abilities.json`](../data/sample_abilities.json).

---

## 1. `ArpgIntentId` & `SpellData` Cast Lifecycle

Client ability intents arrive in the ARPG range (`>= 0x0100`) defined in [`intents.yaml`](../../../schemas/templates/arpg/intents.yaml):

| `ArpgIntentId` | Value | `AbilityCastPayload` Variant | Role |
| :--- | :--- | :--- | :--- |
| `ABILITY_CAST_TARGETED` | `272` (`0x0110`) | `Targeted { target_id, ability_id }` | Instant single-target, ally heal, self buff, melee hit, or targeted teleport. |
| `ABILITY_CAST_GROUND_TARGETED` | `273` (`0x0111`) | `GroundTargeted { destination, ability_id }` | Ground-point AoE or stationary zone spawn (escalates if exceeding local bounds). |
| `ABILITY_CAST_DIRECTIONAL_PROJECTILE` | `274` (`0x0112`) | `SpawnProjectile { direction, target_id, ability_id }` | Dumb-fire skillshot or homing projectile (`target_id` present). |
| `ITEM_USE_CONSUMABLE` | `275` (`0x0113`) | `UseConsumable { item_id }` | Consumes an eligible item effect (potion/scroll). |
| `ABILITY_CANCEL_CAST` | `278` (`0x0116`) | — | Aborts an in-progress cast/channel windup. |
| *(internal only)* | — | `InternalPreparedHit { target_id, context }` | Rejected from Edge ingress; used solely by internal relays and reactive procs. |

### 1.1 Validation & Execution Sequence

1. **Edge validation (`validate_game_intent`):** Reject unknown `intent_id`, malformed payload lengths, or `InternalPreparedHit` from client connections before forwarding to the Arbiter.
2. **Lookup & epoch pin:** Inside `resolve_game_action`, resolve `SpellData` from the active `data_epoch` bundle. Reject unknown `ability_id` with an explicit `ActionFailed` (`NET-01`).
3. **Lifecycle & CC gates:** Reject if `actor_ext.is_dead == true` or an active `ActiveStatusEffect` of kind `Stun` (or blocking `CrowdControl`) prevents casting.
4. **Cooldown check:** Read `actor_ext.cooldowns[ability_id]` (absolute expiration tick). Reject if `current_tick < expires_at`. Effective cooldown scales `SpellData.cooldown_ticks` by effective `cooldown_reduction` (capped per `GAP(T1-05)`).
5. **Resource check & spend:** Verify `actor_ext.resource >= spell.resource_cost`. Deduct `resource_cost` and record `cooldowns[ability_id] = current_tick + effective_cooldown_ticks`.
6. **Range / geometry check:** For `Targeted` and `GroundTargeted`, verify distance via `fx_hypot_floor` is within `spell.max_range` (plus engine prediction tolerance where configured). If `spell.geometry` exceeds local Arbiter range bounds, escalate via [`global-events.md`](./global-events.md) instead of resolving locally.
7. **Cast/channel windup:** If `cast_time_ticks > 0`, scale windup by effective `attack_speed` and track completion (interruptible by `ABILITY_CANCEL_CAST` or incoming impact exceeding `poise` per [`attributes-and-stats.md`](./attributes-and-stats.md) §1.2).
8. **Phase 1 Pre-Roll:** Build `CombatContext` with `data_epoch = current_data_epoch`, `damage_origin = DirectCast`, `proc_depth = 0`, and effective offensive snapshot ([`combat-pipeline.md`](./combat-pipeline.md) §1).

---

## 2. `TargetingMode`, `DamageType` & `DamageOrigin`

All discriminant tags are canonical in [`abilities.yaml`](../../../schemas/templates/arpg/abilities.yaml):

- **`TargetingMode` (`u8`):** `SelfTarget (0)`, `TargetedEntity (1)`, `GroundPoint (2)`, `DirectionalProjectile (3)`, `StationaryZone (4)`, `AttachedAura (5)`.
- **`DamageType` (`u8`):** Physical — `Slashing (0)`, `Piercing (1)`, `Crushing (2)`; Elemental — `Fire (3)`, `Cold (4)`, `Lightning (5)`, `Poison (6)`, `Holy (7)`, `Shadow (8)`; System — `TrueDamage (99)` (unmitigable), `Healing (100)` (adds HP). Asset loaders translate human-readable strings (e.g., `"FIRE"`) to numeric discriminants during Data Epoch build so 60Hz mitigation performs `O(1)` array indexing.
- **`DamageOrigin` (`u8`):** `DirectCast (0)`, `ReactiveProc (1)`, `PeriodicEffect (2)`, `Environmental (3)`. Every `CombatContext` carries `damage_origin` and `proc_depth` to prevent infinite proc loops.

---

## 3. Opaque Projectile & Zone Actor Encoding

The engine simulates [`ProjectileActor` and `ZoneActor`](../../../engine/spatial-arbiter/projectiles.md) without reading game payloads (`BOUND-01`). ARPG packs typed records opaquely into `game_payload: bytes`:

- **`ArpgProjectilePayload` (`abilities.yaml`):** Carries `context: CombatContext`, `cascade_ability_id: option<u32>`, and `target_filters: vec<u16>` (`max_len: 16`).
  - **Dumb-fire skillshots:** Spawn with normalized `direction * (spell.projectile_speed * effective.projectile_speed_multiplier)`, `homing_target = None`, `pierce_remaining = spell.pierce`, `ttl_ticks = spell.lifetime_ticks`.
  - **Homing missiles:** Set `homing_target = Some(target_id)`. The engine tracks local entities or dead-reckoned Ghosts with zero cross-server steering traffic (`GAP(T3-01)` governs angular turn-rate clamping).
  - **Telegraphed AoEs:** Spawn stationary (`velocity = 0`) with `fuse_remaining_ticks = spell.fuse_ticks` (e.g., `120` ticks = 2s warning circle or cone). Clients render the telegraph locally from one spawn update; zero continuous bandwidth is spent during the countdown.
  - **Chain / bouncing spells:** On `on_projectile_hit`, emit a child `ProjectileActor` in `ActionOutcome.spawn_projectiles` targeting the next valid entity. Each bounce receives a new deterministic `impact_id` so [`EventIdempotencyLedger`](../../../engine/spatial-arbiter/idempotency-ledger.md) deduplicates each hop cleanly without blocking later hops.
- **`ArpgZonePayload` (`abilities.yaml`):** Carries `context: CombatContext`, `apply_on_enter: bool`, `refresh_effect: bool`, and `target_filters: vec<u16>` (`max_len: 16`).
  - **Stationary zones** (e.g., poison clouds, time bubbles): `attached_entity = None`, pulsing every `pulse_interval_ticks` for `duration_ticks`. Every pulse fires with a fresh deterministic `impact_id` so targets standing inside are hit once per pulse and never double-hit on borders.
  - **Attached auras:** `attached_entity = Some(owner_id)`. Engine updates position every tick before pulse overlap checks (`GAP(T3-03)` governs cross-boundary zone handoff).
- **Cross-seam Ghost hits:** When `on_projectile_hit` receives `victim_ext == None` (neighbor-owned Ghost target), ARPG packs [`ArpgCrossSeamHitPayload`](../../../schemas/templates/arpg/abilities.yaml) (`projectile_id`, `owner_id`, `impact_position`, `impact_direction`, `context`, `cascade_ability_id`) into `ActionOutcome.outgoing_relays` for `resolve_internal_relay` on the owning Arbiter.
- **Target filters:** `on_projectile_hit` skips entities whose tags/faction do not match `target_filters` (when non-empty).

---

## 4. Status Effects, Rule-Bending & Cascades

### 4.1 Status Effects & Spreads

- Applying `CombatContext.status_effect_id` inserts or refreshes an `ActiveStatusEffect` on the victim's `ArpgEntityExt.active_effects`, pinned to `context.data_epoch`.
- Periodic DoTs/HoTs pack their compact [`ArpgDotPulsePayload`](../../../schemas/templates/arpg/stats.yaml) (`46` bytes + 2-byte `game_schema_version` prefix = `48` B `<= 64`-byte cap) inside `ActiveStatusEffect.pulse_payload` and tick locally inside `tick_entity` ([`attributes-and-stats.md`](./attributes-and-stats.md) §5).
- Spreading effects (e.g., plague/infection) check local proximity and emit `OpaqueRelay` frames for nearby Ghost entities via `ActionOutcome.outgoing_relays`.

### 4.2 Physics Overrides & Hard CC

- **Teleports / displacement** (e.g., Shadowstep, Blink, ballistic throws): Validate destination against static obstacles and emit updated coordinates/velocity in `ActionOutcome.entity_mutations`.
- **Hard CC** (`Stun`): Blocks movement proposals (coalesced/dropped on continuous lane) and fails discrete action proposals with explicit `ActionFailed` (`NET-01`).
- **Kinematic time bubbles:** Apply an `ActiveStatusEffect` carrying `StatModifierOp::Override` on `CoreField::TimeScale` (e.g., `"0.3"`), slowing movement and cooldown recovery locally without altering the 60Hz engine tick (`DET-04`).

### 4.3 Cascading & Reactive Procs (`GAP(T1-06)`)

- **On-hit secondary spawn:** When `ArpgProjectilePayload.cascade_ability_id` is `Some(id)` (or a `Trigger` status fires), `on_projectile_hit` spawns the secondary `ProjectileActor` / `ZoneActor` at the victim's coordinates on the next tick, inheriting `data_epoch` and stamping `damage_origin = ReactiveProc` and `proc_depth = context.proc_depth + 1`.
- **Reactive reflects (e.g., Thorns):** Emit `AbilityCastPayload::InternalPreparedHit` (local or via `OpaqueRelay` to the attacker's Arbiter) only when `context.damage_origin == DirectCast` and `context.proc_depth == 0`.
- **Open policy:** Whether `MAX_PROC_DEPTH = 1` is immutable or hot-patchable via Data Epoch, the complete reactive proc taxonomy, and cross-boundary thorns-vs-thorns conformance rules remain open in [`GAP(T1-06)`](../../../gaps/T1-06-arpg-reactive-proc-cascade.md).

---

## 5. Designer Data Workflow

Designers author abilities purely as JSON data loaded into the Data Epoch bundle—no engine code changes are needed to add spells. Legacy `SpawnZone` JSON aliases compile to `TargetingMode::StationaryZone` backed by an engine `ZoneActor`. See [`../data/sample_abilities.json`](../data/sample_abilities.json) for migrated reference entries (Smite, Heavy Cleave, Flash Heal, Rocket Launcher, Homing Missile, Toxic Dart, Kidney Shot, Shadowstep, Vanish, Wrecking Ball, Earthquake, Time Bubble, Falling Meteor, Dragon's Breath, Berserker Rage).
