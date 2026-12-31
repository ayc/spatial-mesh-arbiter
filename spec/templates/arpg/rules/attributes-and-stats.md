# ARPG Attributes, Stats & Status Effect Layering

- **Status:** Normative (Open gaps: `GAP(T1-01)`, `GAP(T1-05)`)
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
| `echo` | Bestiary mastery accumulating against repeatedly defeated monster types (bonus damage, mitigation, drop rate); decays when hunting ceases. |
| `affinity` | Cumulative specialization per `DamageType` granting subtle matching damage and resistance bonuses. |
| `synchrony` | Group cohesion bonus accumulated while remaining in the same party composition; resets on roster changes. |

Hidden non-attribute systems (*Karma*, *Soul Weight*, *Rhythm* ability combos, and *Adaptive Resistance*) are likewise kept out of tooltips and configured off-tick via Data Epoch assets.

---

## 2. Stat Compilation Pipeline (Meta → Arbiter)

The Spatial Arbiter has zero knowledge of inventory graphs, rarities, or affix tiers. Compilation runs off-tick in the Meta Platform:

1. **Trigger:** Equipment swap, level-up, durability threshold crossing, or loot claim in Meta.
2. **Attribute Aggregation:** Sum base allocation plus all equipped item Major/Minor affixes into `PrimaryAttributes`.
3. **Derived Conversion (`GAP(T1-01)`):** Convert each Minor Attribute into offensive, defensive, vital, and utility stats, then add direct derived affixes. Exact conversion formulas, curve shapes (linear vs. diminishing returns vs. breakpoints), level multipliers, and `SecondaryAttributes` threshold formulas remain open in [`GAP(T1-01)`](../../../gaps/T1-01-arpg-stat-compilation-formulas.md).
4. **Cap Enforcement (`GAP(T1-05)`):** Clamp compiled derived stats using `fx_clamp` in `q32_32`. Concrete cap ceilings (e.g., crit, CDR, block, evasion, damage reduction, lifesteal, spell vamp), post-buff re-enforcement, excess buff banking vs. discard, and negative stat floors remain open in [`GAP(T1-05)`](../../../gaps/T1-05-arpg-stat-caps-and-overflow.md).
5. **Atomic Push:** Emit an update command carrying flat `OffensiveStats`, `DefensiveStats`, `SecondaryAttributes`, and core vitals/physics bonuses to the owning Arbiter.

---

## 3. Immutable Base Stats (`T2-02`) & `ArpgEntityExt`

The legacy contract decision `T2-02` (base offensive stats mutability) is **settled**:

- **Base stats are immutable during Arbiter simulation.** The Arbiter MUST NOT mutate stored `ArpgEntityExt.offensive` or `ArpgEntityExt.defensive` in response to buffs, debuffs, procs, or combat math.
- **Wholesale swap only from Meta.** Meta stat pushes atomically replace the base `OffensiveStats` / `DefensiveStats` records inside `ArpgEntityExt` (a wholesale replacement, never a field mutation merged with buff deltas).
- **Buffs always layer non-destructively.** Temporary buffs and debuffs are stored solely as `ActiveStatusEffect` entries (`max_len: 12`) on `ArpgEntityExt` (exact worst-case serialized size including 2-byte `game_schema_version` prefix is **`3617` bytes** `<= 4096`-byte cap of `EntityRecord.game_ext`, `DownstreamPayload::EntityDelta.game_ext_delta`, and `EntityDeltaSnapshot.game_ext_delta`). When Meta swaps base gear mid-buff via `MeshInternalEvent::UpdateEntityStats`, active modifiers automatically layer over the new base on the next evaluation with zero stale-state bugs, and buff expiry requires only removing the `ActiveStatusEffect`.
- **Compact third-party observer projection (`ArpgEntityDelta`):** `filter_ext_for_observer` returns full `ArpgEntityExt` (`<= 3617` bytes incl. 2-byte prefix) for `subject_id == observer_id`, and projects third-party observers (`subject_id != observer_id`) into compact [`ArpgEntityDelta`](../../../schemas/templates/arpg/stats.yaml) (exact worst-case **`68` bytes** incl. 2-byte prefix).

### 3.1 `OffensiveStats` & `DefensiveStats`

- [`OffensiveStats`](../../../schemas/templates/arpg/stats.yaml) holds multipliers (`global_damage_multiplier`, `physical_damage_multiplier`, `spell_damage_multiplier`, `elemental_damage_multiplier`), crit/penetration fields, speed/CDR, leech (`lifesteal_pct`, `spell_vamp_pct`), `status_effect_duration`, `aoe_radius_multiplier`, `projectile_speed_multiplier`, `proc_chance_multiplier`, `debuff_bonus_damage`, `ambush_damage_multiplier`, `counter_attack_chance`, the 16-slot `conversion_table` indexed by `DamageType` discriminant `0..=15` (`TrueDamage = 99` and `Healing = 100` bypass conversion and MUST NOT index this array), and `conditionals` (`max_len: 8`). It is read during Phase 1 Pre-Roll and snapshotted into `CombatContext`.
- [`DefensiveStats`](../../../schemas/templates/arpg/stats.yaml) holds the 16-slot `resistances` array indexed by `DamageType` discriminant `0..=15` (`TrueDamage = 99` and `Healing = 100` bypass resistance lookup and MUST NOT index this array), `evasion_rating`, `block_chance`, `block_effectiveness` (default `"0.5"`), `thorns_damage` (`i64`), `damage_reduction_pct`, `healing_received_multiplier`, `status_effect_resistance`, `curse_resistance`, and `poise`. It is read during Phase 2 Mitigation Resolution.
- `ArpgEntityExt` also carries authoritative vitals (`hp`, `max_hp`, `resource`, `max_resource`), `level`, `faction_id`, lifecycle flags (`is_dead`, `is_invulnerable`, `resurrect_window_ticks` — advanced inside `tick_entity` even while `EntityCore.is_active == false`; wilderness `logout_fuse_ticks` is engine-owned on `EntityCore`), and `cooldowns` (`ordered_map<u32, u64>`, `max_len: 32`, mapping `ability_id` to absolute expiration tick).

---

## 4. `StatModifier` Evaluation Order

When computing effective offensive stats (Phase 1 Pre-Roll), effective defensive stats (Phase 2 Resolution), or effective core vitals/physics, the Arbiter clones the immutable base and applies all `StatModifier` entries (`max_len: 4` per effect) from `active_effects` in ascending `(effect_id, caster_id)` or deterministic list order using [`StatModifierOp`](../../../schemas/templates/arpg/stats.yaml):

| Pass | `StatModifierOp` | Tag | Rule (`ADR-0001` fixed-point ops) |
| ---: | :--- | ---: | :--- |
| 1 | `FlatAdd` | `0` | Accumulate additive deltas via `fx_add_sat` onto the matching `OffenseField`, `DefenseField`, or `CoreField` selector (`StatModifierTarget`). Also append `StatModifierTarget::AddConditional` entries (bounded to capacity). |
| 2 | `Multiplicative` | `1` | Apply multiplicative factors via `fx_mul_floor_sat` after all `FlatAdd` entries have summed. |
| 3 | `Override` | `2` | Replace the targeted field outright (for example, chrono-slow overriding `CoreField::TimeScale` to `"0.3"`). |
| 4 | Clamp | — | Apply `fx_clamp` bounds per `GAP(T1-05)` before using effective stats. |

Legacy `FlatOffense`/`FlatDefense` and `MultOffense`/`MultDefense` map directly to `StatModifierOp::FlatAdd` / `StatModifierOp::Multiplicative` paired with `StatModifierTarget::Offense` / `StatModifierTarget::Defense`.

> **Ordering guarantee:** Running `FlatAdd` before `Multiplicative` (and `Override` last) produces deterministic effective stats independent of when two additive buffs or two multiplicative buffs were applied.

---

## 5. `ActiveStatusEffect` Ticking Semantics

Each entry in `ArpgEntityExt.active_effects` carries `effect_id`, `kind` (`StatusEffectKind`: `Buff`, `Debuff`, `DamageOverTime`, `HealOverTime`, `CrowdControl`, `Stun`, `Slow`, `Stealth`, `Aura`, `Curse`, `Trigger`), `caster_id`, `remaining_ticks`, `next_pulse_tick`, `data_epoch`, `stacks`, `modifiers`, and optional opaque `pulse_payload` (`max_len: 64`, encoding the compact 46-byte [`ArpgDotPulsePayload`](../../../schemas/templates/arpg/stats.yaml) + 2-byte `game_schema_version` prefix = `48 <= 64` bytes).

During **Step 6b (`tick_entity`)** of [`tick-loop.md`](../../../engine/spatial-arbiter/tick-loop.md) (executed once per 60Hz tick for every active owned player and NPC in strictly ascending `EntityId` order):

1. Iterate `active_effects` deterministically (`DET-02`).
2. **Pulse check:** If `pulse_payload` is present and `current_tick >= next_pulse_tick`, decode `ArpgDotPulsePayload` pinned to `effect.data_epoch`, construct the Phase 2 mitigation context with `damage_origin = PeriodicEffect` (preserving `caster_id` for kill credit), resolve damage/healing on the owning entity, and advance `next_pulse_tick` by `pulse_interval_ticks`.
3. **Duration decrement:** Decrement `remaining_ticks` by `1` per 60Hz tick (saturating, per the non-dilated discrete safety/TTL ceiling rule in [`kinematic-dilation.md`](../../../engine/spatial-arbiter/kinematic-dilation.md) §5.2). When `remaining_ticks == 0`, remove the effect; no stat rollback is needed because base stats were never mutated.
4. **Epoch pinning:** Active effects execute under the `data_epoch` captured when applied, preventing mid-duration balance patches from silently altering running DoTs or HoTs.
5. **No network traffic:** Once applied, DoTs/HoTs and timed buffs tick completely locally on the owning Arbiter (`NO-IO-01`).
