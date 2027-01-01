# ARPG Attributes, Stats & Status Effect Layering

- **Status:** Normative (Resolves `T1-01`, `T1-05`, `T2-02`)
- **Invariants:** `DET-01`, `DET-02`, `DET-03`, `NO-IO-01`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`PrimaryAttributes` / `SecondaryAttributes` / `OffensiveStats` / `DefensiveStats` / `StatModifier` / `StatModifierOp` / `StatModifierTarget` / `OffenseField` / `DefenseField` / `CoreField` / `StatusEffectKind` / `ActiveStatusEffect` / `ArpgEntityExt`](../../../schemas/templates/arpg/stats.yaml)
- **Related Specs:** [`combat-pipeline.md`](./combat-pipeline.md), [`ability-framework.md`](./ability-framework.md), [`../../../decisions/0001-deterministic-fixed-point-math.md`](../../../decisions/0001-deterministic-fixed-point-math.md)

This document defines the ARPG attribute hierarchy, Meta-to-Arbiter stat compilation boundary, immutable base stat contract (`T2-02`), `StatModifier` layering rules, and `ActiveStatusEffect` ticking semantics. All math uses `q32_32` (`i64` raw bits) and integer scalars (`DET-01`).

---

## 1. Attribute Hierarchy

### 1.1 The 12 `PrimaryAttributes` (4 Major Domains)

Every player character holds 12 signed `i32` Minor Attributes in [`PrimaryAttributes`](../../../schemas/templates/arpg/stats.yaml) (base allocations are non-negative; signed `i32` accommodates debuffs). Four **Major Attribute** totals are computed on read as the sum of their three minors and are used for gear requirements, content gating, and archetype identity:

- **Body** = `vigor + agility + endurance`
- **Mind** = `intellect + perception + willpower`
- **Soul** = `spirit + attunement + resolve`
- **Fate** = `fortune + presence + cunning`

| Domain | Minor | Combat Role | World / Utility Role |
| :--- | :--- | :--- | :--- |
| **Body** | `vigor` | Physical/melee damage, knockback force, block effectiveness | Carry capacity, mining, breaking barriers, salvage |
| **Body** | `agility` | Attack/cast speed, evasion rating, move speed, projectile speed | Lockpicking, disarming, stealth, crafting dexterity |
| **Body** | `endurance` | Max HP, HP regen, physical resistances, weight, poise | Sprint duration, hazards, durability loss reduction |
| **Mind** | `intellect` | Spell damage, max resource, CDR, resource regen | Enchanting, recipes, puzzles, identification |
| **Mind** | `perception` | Crit chance, armor pen (%/flat), AoE radius | Detect hidden, tracking, trap detection, appraisal |
| **Mind** | `willpower` | Status/CC resistance, applied CC duration, interrupt resist | Corruption resistance, crafting focus, resist fear |
| **Soul** | `spirit` | Resource regen, healing given/received, status duration | Taming, alchemy, shrine duration, spirit dialogue |
| **Soul** | `attunement` | Elemental damage & resistances, thorns/reflect | Magical anomalies, ley lines, ritual crafting |
| **Soul** | `resolve` | Curse resistance, death penalty reduction, self-buff duration | Corrupted zones, holy sites, debuff persistence |
| **Fate** | `fortune` | Crit multiplier, proc chance multiplier | Loot rarity/quantity, gold find, rare crafting |
| **Fate** | `presence` | Aura radius/strength, summon power, threat generation | Vendor prices, reputation, dialogue, mercenaries |
| **Fate** | `cunning` | Debuff bonus damage, ambush damage, counter-attack chance | Barter override, disguise, sabotage, shortcuts |

Minor values come from three additive sources: base level-up allocation, equipment affixes, and temporary buffs layered at evaluation time. Items use a three-tier affix model: Tier 1 **Major Primary** (`+N Body`, rare), Tier 2 **Minor Primary** (`+N Vigor`), and Tier 3 **Direct Derived** (`+N% Crit Chance`).

### 1.2 The 5 Discoverable `SecondaryAttributes`

[`SecondaryAttributes`](../../../schemas/templates/arpg/stats.yaml) are stored as `q32_32` fields inside `ArpgEntityExt` and surfaced as raw numbers without UI explanation so mechanics remain discoverable:

| Field | Gameplay Semantics |
| :--- | :--- |
| `momentum` | Builds on consecutive hits within a tick gap threshold; grants escalating attack speed and damage at hidden breakpoints, resetting on gap expiry. |
| `poise` | Hidden stagger and interrupt resistance compared against incoming hidden impact force; prevents cast interruption while `poise >= impact_force`. |
| `echo_by_archetype` | Per-archetype bestiary mastery map (`max_len: 4`, `u32 -> q32_32`) accumulating against repeatedly defeated monster types (bonus damage, mitigation, drop rate); decays when hunting ceases. |
| `affinity_by_damage_type` | Cumulative specialization array (`array<q32_32, 16>`) per `DamageType` discriminant `0..=15` granting subtle matching damage and resistance bonuses. |
| `synchrony` | Group cohesion bonus accumulated while remaining in the same party composition; resets on roster changes. |

Hidden non-attribute systems (*Karma*, *Soul Weight*, *Rhythm* ability combos, and *Adaptive Resistance*) are likewise kept out of tooltips and configured off-tick via Data Epoch assets.

- **Secondary Attribute Formulas (`T1-01` Resolution):** All five hidden `SecondaryAttributes` start at `0` (`q32_32`) and update purely via fixed-point steps:
  - `momentum`: gains `+fx_from_str("0.10")` per hit within `180` ticks of `momentum_last_hit_tick` (cap `"1.0"`), granting `+2%` attack speed and `+1%` damage per `"0.10"` stack; resets to `"0.0"` when `current_tick - momentum_last_hit_tick > 180`.
  - `poise`: `base = endurance * "2.0" + armor_poise`, preventing interrupt iff `poise >= incoming_impact_force`.
  - `echo_by_archetype[archetype_id]`: gains `+fx_from_str("0.01")` per kill of that monster archetype (cap `"0.25"`, up to `4` tracked archetypes), granting `echo * "0.5"` bonus damage and `echo * "0.2"` damage reduction against that archetype; decays `"0.001"` per `600` ticks without kills. **Overflow policy:** inserting a 5th archetype evicts the lowest-value entry (tie-break lowest `archetype_id`).
  - `affinity_by_damage_type[damage_type]`: gains `+fx_from_str("0.005")` per cast of a matching `DamageType` `0..=15` (cap `"0.20"`), adding matching damage multiplier and `+5 * affinity` resistance.
  - `synchrony`: gains `+fx_from_str("0.02")` per minute with the same party roster (cap `"0.20"`), granting matching healing/threat share bonus; resets to `"0.0"` on roster change.

---

## 2. Stat Compilation Pipeline (`T1-01` & `T1-05` Resolution)

The Spatial Arbiter has zero knowledge of inventory graphs, rarities, or affix tiers. Compilation runs off-tick in the Meta Platform:

1. **Trigger:** Equipment swap, level-up, durability threshold crossing, or loot claim in Meta.
2. **Attribute Aggregation:** Sum base allocation plus all equipped item Major/Minor affixes into `PrimaryAttributes`.
3. **Linear + Step Derived Formulas (`T1-01`):** Evaluate exact `q32_32` coefficients (configurable in `data/attribute-formulas.json`, zero floats per `DET-01`), with level scaling `level_mult = "1.0" + max(level - 1, 0) * "0.02"` applied to base vitals via **wide integer (`i128`) fixed-point scaling** `((vital_i64 * level_mult_raw) >> 32)` (never `fx_from_i32`, supporting full `i64` HP without `i32` saturation):
   - `max_hp = ((100 + level * 20 + endurance * 12 + vigor * 3) * level_mult_raw >> 32) + (max_hp_bonus >> 32)` (full `i64` HP range), `base_hp_regen_per_tick = endurance * "0.01"`
   - `max_resource = ((50 + level * 5 + intellect * 8 + spirit * 4) * level_mult_raw >> 32) + (max_resource_bonus >> 32)`, `base_resource_regen_per_tick = (intellect + spirit) * "0.01"`
   - `global_damage_multiplier = "1.0"`, `physical_damage_multiplier = "1.0" + vigor * "0.015"`, `spell_damage_multiplier = "1.0" + intellect * "0.015"`, `elemental_damage_multiplier = "1.0" + attunement * "0.015"`
   - `attack_speed = "1.0" + agility * "0.008"`, `base_move_speed = "5.0" + min(agility, 100) * "0.02"` (diminishing step past `100` agility: `+fx_from_str("0.005")` per point), `base_weight = "1.0" + endurance * "0.02"`, `time_scale = "1.0"`
   - `crit_chance = "0.05" + perception * "0.004"`, `crit_multiplier = "1.5" + fortune * "0.01"`, `armor_penetration_pct = perception * "0.002"`, `armor_penetration_flat = perception * "0.5"`, `cooldown_reduction = intellect * "0.003"`
   - `aoe_radius_multiplier = "1.0" + perception * "0.002"`, `projectile_speed_multiplier = "1.0" + agility * "0.002"`, `status_effect_duration = "1.0" + spirit * "0.005"`
   - `debuff_bonus_damage = cunning * "0.5"`, `ambush_damage_multiplier = "1.0" + cunning * "0.01"`, `counter_attack_chance = cunning * "0.003"`, `lifesteal_pct = "0.0"`, `spell_vamp_pct = "0.0"`
   - `evasion_rating = agility * "5.0"`, `evasion_chance = min("0.60", max("0.0", evasion_rating / (evasion_rating + "100.0")))` (e.g., `agility = 1 -> 5/105 ≈ 4.76%`, `agility = 20 -> 100/200 = 50%`, `agility >= 30 -> capped at 60%`)
   - `block_chance = vigor * "0.002"`, `block_effectiveness = "0.5"`, `thorns_damage = attunement` (**raw integer HP**, NOT Q32.32; `StatModifier` with `DefenseField::ThornsDamage` converts `fx_to_i64_floor(value)` for `FlatAdd`/`Override`), `resistances[0..15] = attunement * "0.25" + (endurance * "0.2" if idx in {0, 1, 2} else 0)`
   - `status_effect_resistance = willpower * "0.005"`, `curse_resistance = resolve * "0.005"`, `healing_received_multiplier = "1.0" + spirit * "0.005"`, `proc_chance_multiplier = "1.0" + fortune * "0.005"`, `damage_threshold = "0.0"`, `incoming_damage_amp = "1.0"`, `damage_reduction_pct = "0.0"`
4. **Stat Caps & Buff Overflow Clamping (`T1-05`):** Retain un-clamped additive/multiplicative intermediate sums during Pass 1–3, then apply final `fx_clamp` ceilings in Pass 4 so excess buffs buffer against incoming debuffs before final output clamping:
   - Ceilings & ranges: `crit_chance <= "0.75"`, `crit_multiplier` clamped to `["1.0", "5.0"]`, `armor_penetration_pct` clamped to `["0.0", "1.0"]`, `cooldown_reduction <= "0.50"`, `block_chance <= "0.75"`, `block_effectiveness <= "1.0"`, `counter_attack_chance <= "0.75"`, `evasion_chance <= "0.60"`, `damage_reduction_pct <= "0.50"`, `lifesteal_pct <= "0.25"`, `spell_vamp_pct <= "0.25"`, `status_effect_resistance <= "1.0"`, `curse_resistance <= "1.0"`, `time_scale` clamped to `["0.1", "4.0"]`, `move_speed` clamped to `["0.0", "100.0"]`.
   - Floors: `attack_speed >= "0.1"` and `weight >= "0.1"` (prevents zero/negative override lockups); all other non-resistance stats (`crit_chance`, `armor_penetration_flat`, `aoe_radius_multiplier`, `projectile_speed_multiplier`, `status_effect_duration`, `debuff_bonus_damage`, `ambush_damage_multiplier`, `hp_regen_per_tick`, `resource_regen_per_tick`, `damage_reduction_pct`, `damage_threshold`, `incoming_damage_amp`, `evasion_rating`, multipliers) clamp to minimum `"0.0"`, `thorns_damage` (`i64` raw HP) clamps to minimum `0`; `resistances[0..15]` clamp to `["-100.0", "85.0"]`.
5. **Atomic Meta Push (`GameMetaCommand`):** Emit `MeshInternalEvent::GameMetaCommand` carrying `ArpgMetaCommand::UpdateBaseStats` (including `base_move_speed`, `base_weight`, `base_hp_regen_per_tick`, `base_resource_regen_per_tick`, `base_attack_damage`, and `level`, with `game_schema_version = 7`) to the owning Arbiter (`apply_meta_command`). `cast_seq` is intentionally **excluded** from `UpdateBaseStats` because it is Arbiter-owned monotonic state and Meta MUST never overwrite or rewind a live entity's `cast_seq` during stat recompilation.

---

## 3. Immutable Base Stats (`T2-02`) & `ArpgEntityExt`

The legacy contract decision `T2-02` (base offensive stats mutability) is **settled**:

- **Base stats are immutable during Arbiter simulation.** The Arbiter MUST NOT mutate stored `ArpgEntityExt.offensive` or `ArpgEntityExt.defensive` in response to buffs, debuffs, procs, or combat math.
- **Wholesale swap only from Meta.** Meta stat pushes atomically replace the base `OffensiveStats` / `DefensiveStats` records inside `ArpgEntityExt` (a wholesale replacement, never a field mutation merged with buff deltas).
- **Buffs always layer non-destructively.** Temporary buffs and debuffs are stored solely as `ActiveStatusEffect` entries (`max_len: 12`) on `ArpgEntityExt` (exact worst-case serialized size including 2-byte `game_schema_version = 7` prefix, `character_id`, `monster_type_id`, `base_move_speed`, `base_weight`, `base_hp_regen_per_tick`, `base_resource_regen_per_tick`, `base_attack_damage`, `cast_seq`, `barrier_hp`, `active_cast` with `data_epoch`, `procs_this_tick`, and `procs_last_tick` is **`3785` bytes** `<= 4096`-byte cap of `EntityRecord.game_ext`, `DownstreamPayload::EntityDelta.game_ext_delta`, and `EntityDeltaSnapshot.game_ext_delta`). Combat NPCs and bosses use dedicated [`ArpgNpcExt`](../../../schemas/templates/arpg/stats.yaml) under `COMBAT_NPC_ARCHETYPE_ID = 100003` (`3822` bytes incl. 2-byte prefix, `active_effects` `max_len: 6`, carrying `npc_threat`, `base_attack_damage`, `cast_seq`, and `participants` `max_len: 64` at `24` B/entry with `damage_dealt` + `healing_done`). When Meta swaps base gear mid-buff via `MeshInternalEvent::GameMetaCommand` (`ArpgMetaCommand::UpdateBaseStats`), active modifiers automatically layer over the new base on the next evaluation with zero stale-state bugs, and buff expiry restores `base_move_speed` and `base_weight` simply by removing the `ActiveStatusEffect`.
- **Compact third-party observer projection (`ArpgEntityDelta`):** `filter_ext_for_observer` returns full `ArpgEntityExt` (`<= 3785` bytes incl. 2-byte prefix) for `subject_id == observer_id`, and projects third-party observers (`subject_id != observer_id`) into compact [`ArpgEntityDelta`](../../../schemas/templates/arpg/stats.yaml) (exact worst-case **`68` bytes** incl. 2-byte prefix).

### 3.1 `OffensiveStats` & `DefensiveStats`

- [`OffensiveStats`](../../../schemas/templates/arpg/stats.yaml) holds multipliers (`global_damage_multiplier`, `physical_damage_multiplier`, `spell_damage_multiplier`, `elemental_damage_multiplier`), crit/penetration fields, speed/CDR, leech (`lifesteal_pct`, `spell_vamp_pct`), `status_effect_duration`, `aoe_radius_multiplier`, `projectile_speed_multiplier`, `proc_chance_multiplier`, `debuff_bonus_damage`, `ambush_damage_multiplier`, `counter_attack_chance`, the 16-slot `conversion_table` where slots `0..=8` map to regular `DamageType`s (`Slashing..Shadow`; non-zero entries in slots `9..=15` are forbidden and ignored; `TrueDamage = 99` and `Healing = 100` bypass conversion), and `conditionals` (`max_len: 8`). It is read during Phase 1 Pre-Roll and snapshotted into `CombatContext`.
- [`DefensiveStats`](../../../schemas/templates/arpg/stats.yaml) holds the 16-slot `resistances` array indexed by `DamageType` discriminant `0..=15` (`TrueDamage = 99` and `Healing = 100` bypass resistance lookup and MUST NOT index this array), `evasion_rating`, `block_chance`, `block_effectiveness` (default `"0.5"`), `thorns_damage` (`i64` raw integer HP, NOT Q32.32), `damage_reduction_pct`, `damage_threshold` (flat post-mitigation soak, default `"0.0"`), `incoming_damage_amp` (victim-side multiplier, default `"1.0"`), `healing_received_multiplier`, `status_effect_resistance`, `curse_resistance`, and `poise`. It is read during Phase 2 Mitigation Resolution.
- `ArpgEntityExt` also carries `character_id`, `monster_type_id` (`0` for players), authoritative vitals (`hp`, `max_hp`, `barrier_hp`, `resource`, `max_resource`), `base_hp_regen_per_tick`, `base_resource_regen_per_tick`, `base_attack_damage` (canonical `defender_base_attack` for `CounterAttack`), `cast_seq` (monotonic per-entity sequence preserved across handoffs/splits/merges), `level`, `faction_id`, lifecycle flags (`is_dead`, `is_invulnerable`, `resurrect_window_ticks` — advanced inside `tick_entity` even while `EntityCore.is_active == false`; wilderness `logout_fuse_ticks` is engine-owned on `EntityCore`), `procs_this_tick` / `procs_last_tick` (per-tick proc budget state), and `cooldowns` (`ordered_map<u32, u64>`, `max_len: 32`, mapping `ability_id` to absolute expiration tick). Combat NPCs store `npc_threat` and `participants` on `ArpgNpcExt`.

---

## 4. `StatModifier` Evaluation Order

When computing effective offensive stats (Phase 1 Pre-Roll), effective defensive stats (Phase 2 Resolution), or effective core vitals/physics, the Arbiter clones the immutable base and applies all `StatModifier` entries (`max_len: 4` per effect) from `active_effects` in ascending `(effect_id, caster_id)` or deterministic list order using [`StatModifierOp`](../../../schemas/templates/arpg/stats.yaml):

| Pass | `StatModifierOp` | Tag | Rule (`ADR-0001` fixed-point ops) |
| ---: | :--- | ---: | :--- |
| 1 | `FlatAdd` | `0` | Accumulate additive deltas via `fx_add_sat` onto the matching `OffenseField`, `DefenseField`, or `CoreField` selector (`StatModifierTarget`). Also append `StatModifierTarget::AddConditional` entries (bounded to capacity). |
| 2 | `Multiplicative` | `1` | Apply multiplicative factors via `fx_mul_floor_sat` after all `FlatAdd` entries have summed. |
| 3 | `Override` | `2` | Replace the targeted field outright (for example, chrono-slow overriding `CoreField::TimeScale` to `"0.3"`). |
| 4 | Clamp | — | Re-enforce post-buff cap ceilings and non-negative / `[-100, 85]` floors via `fx_clamp` (§2) before using effective stats. |

Legacy `FlatOffense`/`FlatDefense` and `MultOffense`/`MultDefense` map directly to `StatModifierOp::FlatAdd` / `StatModifierOp::Multiplicative` paired with `StatModifierTarget::Offense` / `StatModifierTarget::Defense`.

> **Ordering guarantee:** Running `FlatAdd` before `Multiplicative` (and `Override` last) produces deterministic effective stats independent of when two additive buffs or two multiplicative buffs were applied.

---

## 5. `ActiveStatusEffect` Ticking Semantics

Each entry in `ArpgEntityExt.active_effects` carries `effect_id`, `kind` (`StatusEffectKind`: `Buff`, `Debuff`, `DamageOverTime`, `HealOverTime`, `CrowdControl`, `Stun`, `Slow`, `Stealth`, `Aura`, `Curse`, `Trigger`), `caster_id`, `remaining_ticks`, `next_pulse_tick`, `data_epoch`, `stacks`, `modifiers`, and optional opaque `pulse_payload` (`max_len: 52`, encoding the compact 50-byte [`ArpgDotPulsePayload`](../../../schemas/templates/arpg/stats.yaml) + 2-byte `game_schema_version` prefix = `52` bytes exact cap, including `caster_arbiter_id: u32`).

During **Step 6b (`tick_entity`)** of [`tick-loop.md`](../../../engine/spatial-arbiter/tick-loop.md) (executed once per 60Hz tick for **every owned entity** — both active and inactive, players and NPCs — in strictly ascending `EntityId` order):

1. Iterate `active_effects` deterministically (`DET-02`).
2. **Pulse check:** If `pulse_payload` is present and `current_tick >= next_pulse_tick`, decode `ArpgDotPulsePayload` pinned to `effect.data_epoch`, construct the Phase 2 mitigation context with `damage_origin = PeriodicEffect` (preserving `caster_id` for kill credit and `caster_arbiter_id` for single-hop best-effort remote `LeechHeal` / `ReactiveProcRequest`), resolve damage/healing on the owning entity, and advance `next_pulse_tick` by `pulse_interval_ticks`.
3. **Duration decrement:** Decrement `remaining_ticks` by `1` per 60Hz tick (saturating, per the non-dilated discrete safety/TTL ceiling rule in [`kinematic-dilation.md`](../../../engine/spatial-arbiter/kinematic-dilation.md) §5.2). When `remaining_ticks == 0`, remove the effect; no stat rollback is needed because base stats were never mutated.
4. **Epoch pinning:** Active effects execute under the `data_epoch` captured when applied, preventing mid-duration balance patches from silently altering running DoTs or HoTs.
5. **No network traffic:** Once applied, DoTs/HoTs and timed buffs tick completely locally on the owning Arbiter (`NO-IO-01`).
