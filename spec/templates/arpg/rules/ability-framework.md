# ARPG Ability Framework & Data-Driven Delivery

- **Status:** Normative (Resolves `T1-06`)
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

1. **Edge validation (`validate_game_intent`):** Reject unknown `intent_id`, unsupported `game_schema_version != 7` (`ADR-0004` §2.4), malformed payload lengths, or `InternalPreparedHit` from client connections before forwarding to the Arbiter.
2. **Lookup & epoch pin:** Inside `resolve_game_action`, resolve `SpellData` from the active `data_epoch` bundle. Reject unknown `ability_id` with an explicit `ActionFailed` (`NET-01`).
3. **Lifecycle & CC gates:** Reject if `actor_ext.is_dead == true` or an active `ActiveStatusEffect` of kind `Stun` (or blocking `CrowdControl`) prevents casting.
4. **Cooldown check:** Read `actor_ext.cooldowns[ability_id]` (absolute expiration tick at fixed 60Hz, unscaled by KiDi per [`kinematic-dilation.md`](../../../engine/spatial-arbiter/kinematic-dilation.md) §5.2 unless slowed by an explicit plugin-managed subjective-time effect below). Reject if `current_tick < expires_at`. Effective cooldown scales `SpellData.cooldown_ticks` by effective `cooldown_reduction` (capped at `50%` per [`attributes-and-stats.md`](./attributes-and-stats.md) §2.4).
5. **Resource check & spend:** Verify `actor_ext.resource >= spell.resource_cost`. Deduct `resource_cost` and record `cooldowns[ability_id] = current_tick + effective_cooldown_ticks`.
6. **Range / geometry check:** For `Targeted` and `GroundTargeted`, verify distance via `fx_hypot_floor` is within `spell.max_range` (plus engine prediction tolerance where configured). If `spell.geometry` exceeds local Arbiter range bounds, escalate via [`global-events.md`](./global-events.md) instead of resolving locally.
7. **Cast/channel windup (`ActiveCastState`):** If `cast_time_ticks > 0`, store `actor_ext.active_cast = Some(ActiveCastState { ability_id, data_epoch, target_pos, target_id, remaining_ticks, interruptible })` (pinning `data_epoch` across handoffs and scaling `remaining_ticks` by effective `attack_speed`) and resolve completion inside `tick_entity` (interruptible by `ABILITY_CANCEL_CAST` `"0x0116"` or incoming impact exceeding `poise` per [`attributes-and-stats.md`](./attributes-and-stats.md) §1.2).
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
  - **Homing missiles:** Set `homing_target = Some(target_id)` and `max_turn_rate_rad_per_tick` (clamped by the engine Q32.32 vector-rotation steering cap in [`projectiles.md`](../../../engine/spatial-arbiter/projectiles.md) §2.1).
  - **Telegraphed / area-detonating projectiles:** Spawn stationary (`velocity = 0`) with `fuse_remaining_ticks = spell.fuse_ticks` (e.g., `120` ticks) and `detonate_on_impact: true` for splash/cone impacts so wall or enemy contact triggers AoE damage cleanly.
  - **Chain / bouncing spells:** On `on_projectile_hit`, emit a child `ProjectileActor` in `ActionOutcome.spawn_projectiles` targeting the next valid entity. Each bounce receives a new deterministic `impact_id` so [`EventIdempotencyLedger`](../../../engine/spatial-arbiter/idempotency-ledger.md) deduplicates each hop cleanly without blocking later hops.
- **`ArpgZonePayload` (`abilities.yaml`):** Carries `context: CombatContext`, `apply_on_enter: bool`, `refresh_effect: bool`, and `target_filters: vec<u16>` (`max_len: 16`).
  - **Stationary zones** (e.g., poison clouds, time bubbles): `attached_entity = None`, pulsing every `pulse_interval_ticks` for `duration_ticks` (`zone.position` Arbiter handles cross-seam overlap via Ghosts + `OpaqueRelay`).
  - **Attached auras:** `attached_entity = Some(owner_id)`. Engine updates position every tick and transfers `attached_zones` atomically inside `EntitySnapshot` across boundary handoffs ([`projectiles.md`](../../../engine/spatial-arbiter/projectiles.md) §3.2).
- **Cross-seam Ghost hits & discriminated relays:** All ARPG `OpaqueRelay.payload` messages use the single canonical tagged enum [`ArpgRelayPayload`](../../../schemas/templates/arpg/abilities.yaml) (`game_schema_version = 7`, `tag_type: u8`): `CrossSeamHit`, `ClaimRequest`, `ClaimResult`, `StatusSpread`, `LeechHeal`, and `ReactiveProcRequest`. When `on_projectile_hit` receives `victim_ext == None` (neighbor-owned Ghost target), ARPG packs [`ArpgCrossSeamHitPayload`](../../../schemas/templates/arpg/abilities.yaml) inside `ArpgRelayPayload::CrossSeamHit` into `ActionOutcome.outgoing_relays` for `resolve_internal_relay` on the owning Arbiter.
- **Target filters (`TargetFilterTag`):** `on_projectile_hit` and `resolve_internal_relay` enforce canonical [`TargetFilterTag`](../../../schemas/templates/arpg/abilities.yaml) `u16` filters (`ALL=0`, `ENEMY=1`, `ALLY=2`, `SELF=3`, `ALIVE=4`, `DEAD=5`, `STRUCTURE=6`, `PLAYER=7`, `NPC=8`, `BOSS=9`, `UNDEAD=10`, `DEMON=11`) against target metadata before entering Phase 2 mitigation.

---

## 4. Status Effects, Rule-Bending & Cascades

### 4.1 Status Effects & Spreads

- Applying `CombatContext.status_effect_id` inserts or refreshes an `ActiveStatusEffect` on the victim's `ArpgEntityExt.active_effects` (or `ArpgNpcExt.active_effects`), pinned to `context.data_epoch`.
- Periodic DoTs/HoTs pack their compact [`ArpgDotPulsePayload`](../../../schemas/templates/arpg/stats.yaml) (`50` bytes + 2-byte `game_schema_version` prefix = `52` B exact cap) inside `ActiveStatusEffect.pulse_payload` and tick locally inside `tick_entity` ([`attributes-and-stats.md`](./attributes-and-stats.md) §5). Field units: `ability_id: u32`, `base_damage: i64` (raw integer HP points, NOT Q32.32), `damage_type_id: u8` (`DamageType` discriminant), `caster_damage_multiplier: q32_32`, `armor_penetration_pct: q32_32` (`[0.0, 1.0]`), `armor_penetration_flat: i64` (raw integer armor points, NOT Q32.32), `is_crit: bool`, `crit_multiplier: q32_32` (`[1.0, 5.0]`), and `caster_arbiter_id: u32` (owning Arbiter ID of `caster_id` captured at status application time for single-hop best-effort remote `LeechHeal` / `ReactiveProcRequest`).
- Spreading effects (e.g., plague/infection) check local proximity and emit `ArpgRelayPayload::StatusSpread` frames for nearby Ghost entities via `ActionOutcome.outgoing_relays`.

### 4.2 Physics Overrides & Hard CC

- **Teleports / displacement** (e.g., Shadowstep, Blink, ballistic throws): Validate destination against static obstacles and emit updated coordinates/velocity in `ActionOutcome.entity_mutations`.
- **Hard CC** (`Stun`): Blocks movement proposals (coalesced/dropped on continuous lane) and fails discrete action proposals with explicit `ActionFailed` (`NET-01`).
- **Kinematic time bubbles:** Apply an `ActiveStatusEffect` carrying `StatModifierOp::Override` on `CoreField::TimeScale` (e.g., `"0.3"`), slowing movement locally without altering the 60Hz engine tick (`DET-04`). Because `actor_ext.cooldowns` stores discrete 60Hz expiration ticks (unscaled by KiDi per [`kinematic-dilation.md`](../../../engine/spatial-arbiter/kinematic-dilation.md) §5.2), slowing cooldown recovery inside a time bubble is performed explicitly by the plugin inside `tick_entity` (either extending `expires_at` or maintaining a `q32_32` subjective-time accumulator that decrements by `effective_time`).

### 4.3 Cascading & Reactive Procs (`T1-06` Resolution)

- **On-hit secondary spawn:** When `ArpgProjectilePayload.cascade_ability_id` is `Some(id)` (or a `Trigger` status fires), `on_projectile_hit` spawns the secondary `ProjectileActor` / `ZoneActor` at the victim's coordinates on the next tick, inheriting `data_epoch` and stamping `damage_origin = ReactiveProc` and `proc_depth = context.proc_depth + 1`.
- **Reactive taxonomy & fixed depth cap:** All reactive proc classes (`Thorns`, `OnHit`, `OnCrit`, `OnBlock`, `CounterAttack`) share `MAX_PROC_DEPTH = 1` (Data Epoch config override hard-capped at `<= 2`, capped at `4` procs per entity per tick via `procs_this_tick` / `procs_last_tick` on `ArpgEntityExt` or `ArpgNpcExt`) and fire ONLY when `context.damage_origin` is `DirectCast` or `PeriodicEffect` and `context.proc_depth == 0`. Defensive procs (`Thorns`, `CounterAttack`) consume the victim's budget locally. Remote attacker `LeechHeal` and `ReactiveProcRequest` relays use **single-hop best-effort delivery** (`ADR-0007` §2.5): check local ownership first; if remote and `context.attacker_arbiter_id` (or `ArpgDotPulsePayload.caster_arbiter_id` for DoTs) is a current neighbor, emit one `OpaqueRelay` using distinct deterministic UUIDv5 `event_id` domains (`"SMA-LEECH-V1"` / `"SMA-PROC-V1"`) so the attacker's Arbiter checks and increments its own budget. If the receiving Arbiter no longer owns `attacker_id` or the target is not a current neighbor, drop deterministically and increment `stale_remote_effect_drop_total` — **never** forward further and **never** execute or mutate a Ghost. Cross-boundary thorns-vs-thorns always terminates cleanly at depth `1` ([`combat-pipeline.md`](./combat-pipeline.md) §4).

---

## 5. Designer Data Workflow

Designers author abilities purely as JSON data loaded into the Data Epoch bundle—no engine code changes are needed to add spells. Legacy `SpawnZone` JSON aliases compile to `TargetingMode::StationaryZone` backed by an engine `ZoneActor`. See [`../data/sample_abilities.json`](../data/sample_abilities.json) for migrated reference entries (Smite, Heavy Cleave, Flash Heal, Rocket Launcher, Homing Missile, Toxic Dart, Kidney Shot, Shadowstep, Vanish, Wrecking Ball, Earthquake, Time Bubble, Falling Meteor, Dragon's Breath, Berserker Rage).
