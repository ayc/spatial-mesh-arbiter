# ARPG Two-Phase Combat Resolution Pipeline

- **Status:** Normative (Resolves `T1-02`, `T1-03`, `T1-06`)
- **Invariants:** `DET-01`, `DET-02`, `DET-03`, `MEM-01`, `MEM-02`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`CombatContext` / `DamageType` / `DamageOrigin`](../../../schemas/templates/arpg/abilities.yaml), [`OffensiveStats` / `DefensiveStats` / `OffensiveCondition` / `ArpgEntityExt`](../../../schemas/templates/arpg/stats.yaml), [`ArpgHardEvent`](../../../schemas/templates/arpg/hard_events.yaml)
- **Related Specs:** [`attributes-and-stats.md`](./attributes-and-stats.md), [`ability-framework.md`](./ability-framework.md), [`../../../engine/spatial-arbiter/tick-loop.md`](../../../engine/spatial-arbiter/tick-loop.md), [`../../../engine/spatial-arbiter/idempotency-ledger.md`](../../../engine/spatial-arbiter/idempotency-ledger.md)

Because an attacker and defender may reside on different Arbiters, ARPG combat is strictly partitioned into **Phase 1 (Pre-Roll on the attacker's Arbiter)** and **Phase 2 (Resolution on the defender's Arbiter)**. All calculations use `q32_32` (`i64` raw bits) or integer basis points/scalars with zero floating-point arithmetic (`DET-01`).

---

## 1. Phase Separation & Determinism Guarantees

- **Phase 1 (Originating Arbiter Pre-Roll):** Evaluates effective `OffensiveStats` (base + `StatModifier` layering per [`attributes-and-stats.md`](./attributes-and-stats.md) §4) and freezes a [`CombatContext`](../../../schemas/templates/arpg/abilities.yaml) stamped with `data_epoch`, `damage_origin`, and `proc_depth`:
  1. Start from `SpellData.base_damage` (`q32_32`).
  2. Multiply by `global_damage_multiplier` and typed multiplier: `physical_damage_multiplier` for `Slashing`/`Piercing`/`Crushing`; `spell_damage_multiplier * elemental_damage_multiplier` for elemental/spell types (`Fire`, `Cold`, `Lightning`, `Poison`, `Holy`, `Shadow`). (`TrueDamage` and `Healing` bypass conversion and elemental multipliers.)
  3. Apply single-pass `conversion_table` strictly over regular slots `0..=8` (`Slashing..Shadow`) with total conversion clamped `<= "1.0"` (if the sum exceeds `"1.0"`, normalize each fraction proportionally so total damage is conserved). Non-zero conversion entries in slots `9..=15` are **forbidden** and MUST be ignored so slot 9 can never destroy damage. Emit the resulting shares into `CombatContext.damage_breakdown: vec<DamageComponent>` (`max_len: 9`).
  4. Roll Phase 1 crit using `SHA-256(b"SMA-ROLL-V1" || u64_le(tick_seed) || u64_le(crit_roll_seed) || u64_le(attacker_id) || u64_le(cast_seq) || b"CRIT")` (**no `victim_id`**, so projectiles and zones freeze deterministically before victims are known). If crit succeeds, set `is_critical_strike = true` and multiply `base_damage` and each `damage_breakdown` component by `fx_clamp(crit_multiplier, "1.0", "5.0")` **once in Phase 1**.
  5. Copy `armor_penetration_pct` (clamped `["0.0", "1.0"]`), `armor_penetration_flat`, `falloff_curve`, `falloff_radius`, `knockback_force`, and up to `8` attacker `OffensiveCondition` entries. Do **not** pre-freeze `impact_distance` for projectiles or zones: compute `impact_distance = fx_hypot_floor(victim_pos - origin_or_center)` dynamically at Phase 2 impact time.
- **Transport:** The finalized `CombatContext` travels inside an `ArpgProjectilePayload`, `ArpgZonePayload`, `ArpgGlobalEventPayload`, or `ArpgRelayPayload::CrossSeamHit` inside `OpaqueRelay.payload`. Cross-Arbiter impacts MUST reserve `(impact_id, target_id)` in [`EventIdempotencyLedger`](../../../engine/spatial-arbiter/idempotency-ledger.md) (`MEM-02`).
- **Phase 2 (Target-Owning Arbiter):** NEVER re-rolls crits (`is_critical_strike` is a mandatory Phase 1 boolean), NEVER re-multiplies `base_damage` by `crit_multiplier`, and NEVER re-applies offensive base multipliers. It computes effective `DefensiveStats` on the victim and executes the deterministic **13-step resolution pipeline** below.
- **Deterministic RNG Roll (`DET-03`):** Phase 1 `"CRIT"` hashes `(tick_seed, crit_roll_seed, attacker_id, cast_seq, b"CRIT")`. Phase 2 victim-scoped checks (`"EVADE"`, `"BLOCK"`, `"COUNTER"`) compute `digest = SHA-256(b"SMA-ROLL-V1" || u64_le(tick_seed) || u64_le(crit_roll_seed) || u64_le(attacker_id) || u64_le(victim_id) || step_tag)` and take `u32_le(digest[0..4])` as the 32 fractional bits of a uniform `q32_32` roll in `[0, 1)`; the roll succeeds iff `roll < chance_q32_32`.
- **Ordering (`DET-02`):** Multiple impacts or affected targets within one tick resolve strictly in ascending `(impact_id)` / ascending `(EntityId)` order.

---

## 2. The 13-Step Deterministic Resolution Pipeline (`T1-02`, `T1-03`, `T1-06`)

When a `CombatContext` reaches a locally owned victim inside `resolve_game_action`, `resolve_internal_relay`, `on_projectile_hit`, or `on_global_event`:

| Step | Stage | Normative Rule |
| ---: | :--- | :--- |
| **1** | **Immunity & Healing** | Skip if victim `is_dead` (`HP == 0`) or `is_invulnerable == true` (when `damage_type != Healing`). For `Healing (100)`: scale by `healing_received_multiplier`, clamp to `victim.max_hp`, and return immediately. Invulnerable non-healing hits emit Step 13 telemetry with `immune = true`, deal `0` damage, and fire **zero** procs or status effects. |
| **2** | **Avoidance (Evasion)** | Skip for `TrueDamage (99)`. Convert effective `defensive.evasion_rating` to probability `evasion_chance = min("0.60", max("0.0", rating / (rating + "100.0")))` and evaluate the deterministic `"EVADE"` SHA-256 roll (`DET-03`). On dodge, abort downstream steps and emit dodge telemetry. |
| **3** | **Crit Validation** | Read mandatory boolean `context.is_critical_strike` finalized in Phase 1 (where the `"CRIT"` SHA-256 roll already scaled `context.base_damage` and `context.damage_breakdown` by `fx_clamp(crit_multiplier, "1.0", "5.0")`). Phase 2 preserves this flag and MUST **never** re-roll or re-multiply by `crit_multiplier`. |
| **4** | **Base Damage & Conditionals** | Initialize wide (`i128`) fixed-point damage `incoming` (`Q96.32`) from `context.damage_breakdown` (or single `context.base_damage` if empty), pinned to `context.data_epoch`, then evaluate all attacker `context.conditionals` (`max_len: 8`) in **ascending array index order** using exact wide-integer (`i128`) math (never `fx_from_i32`): `MultiplyDamageIfTargetHpBelow` multiplies when `hp / max_hp < threshold_pct`; `MultiplyDamageIfTargetMaxHpGreater` multiplies by `1 + ((target_max - attacker_max) / 1000) * mult_per_1000` when `target_max > attacker_max`; `AddDamageTargetMaxHpPct` adds `(target_max_i64 * pct_as_damage_raw)` into wide `Q96.32` (so 10%-max-HP hits with `fx("0.1") = 429496730` on a 5-trillion-HP boss yield exact `500_000_000_465` HP damage without `i32`/`i64` saturation). |
| **5** | **Distance Falloff (`T1-02`)** | Applies via `context.falloff_curve`, `context.falloff_radius`, and dynamic Phase 2 `impact_distance = distance(origin_or_center, victim_pos)` over post-conditional `incoming` (`None` or `falloff_radius <= 0` yields `1.0`). Clamp `t = fx_clamp(impact_distance / falloff_radius, 0, 1)`, scaling by `min_floor = "0.2"`: `Linear` `1 - 0.8*t`, `InverseSquare` `0.2 + 0.8 / (1 + 4*t*t)`, `Step` (`1.0` for `t<=0.5`, `0.5` for `t<=0.8`, `0.2` above), `None` (`1.0`). |
| **6** | **Incoming Amplification** | Apply victim-side `defensive.incoming_damage_amp` (default `"1.0"`, floored at `"0.0"`) via wide-integer scaling (e.g., vulnerability/curse stacks). |
| **7** | **Block, Resistance & Reduction** | Skip for `TrueDamage (99)`. Evaluate `"BLOCK"` SHA-256 roll against `block_chance` (multiplies by `1 - block_effectiveness`, default `"0.5"`). Clamp `pen_pct = fx_clamp(armor_penetration_pct, "0.0", "1.0")` (`100%` cap so `150%` pen never inverts positive resistance negative). When `context.damage_breakdown` is non-empty, mitigate each converted `DamageComponent` independently against `effective.resistances[component.damage_type]` using `pen_pct` and `armor_penetration_flat` (clamping `eff_res` to `[-100, 85]`, scaling by `1 - eff_res/100`) and sum post-mitigation components; otherwise mitigate `incoming` against `effective.resistances[context.damage_type]`. Then scale by `1 - damage_reduction_pct` (capped at `"0.50"`). |
| **8** | **Damage Threshold** | Subtract flat `defensive.damage_threshold` (post-mitigation flat soak, floor `"0.0"`) so minor chip damage cannot bypass heavy plate effects. |
| **9** | **Barrier Absorption (`barrier_hp`)** | Convert `incoming_int = clamp(incoming_wide >> 32, 0, i64::MAX)` using wide `i128` arithmetic (supporting full `i64` HP `> i32::MAX` and trillion-HP boss hits), drain `absorbed = min(victim.barrier_hp, incoming_int)`, and compute **actual** `hp_loss = min(victim.hp, incoming_int - absorbed)` so overkill never inflates leech (e.g., `100` damage into `1` HP yields `hp_loss = 1`, `25%` lifesteal yields `0`). |
| **10** | **HP Delta & Knockback** | Subtract `hp_loss` from `victim.hp` (`hp_after = victim.hp - hp_loss`, floor `0`) and apply `knockback_applied` / `impact_force` sourced directly from `context.knockback_force`. |
| **11** | **Leech & Reactive Procs (`T1-06`, `MEM-01`)** | Track **independent** per-tick proc budgets for attacker (`OnHit`) and victim (`Thorns`, `CounterAttack`), resetting each entity's counter to `0` when `current_tick != procs_last_tick`. Executes strictly when `hp_loss > 0` AND `context.proc_depth == 0` AND `context.damage_origin` is `DirectCast` or `PeriodicEffect` (blocked hits with `hp_loss > 0` DO fire; 100%-absorbed/evaded/immune/`proc_depth >= 1` hits yield `procs_fired = 0` and `leech_hp = 0`). **Leech eligibility:** `lifesteal_pct` applies ONLY to physical damage (`Slashing`, `Piercing`, `Crushing`), `spell_vamp_pct` applies ONLY to elemental/spell damage (`Fire..Shadow`), and **neither** applies to `TrueDamage` (for mixed `damage_breakdown`, partition `hp_loss` proportionally across post-mitigation physical vs elemental shares, excluding `TrueDamage`). For remote attackers, victim emits `ArpgRelayPayload::LeechHeal` back to `OpaqueRelay.source_arbiter_id` so the attacker's Arbiter applies healing authoritatively. Victim's Arbiter enforces ONLY the victim's own `procs_this_tick < 4` budget for defensive procs (`Thorns` -> raw integer HP `defensive.thorns_damage` as `TrueDamage`; `CounterAttack` -> `fx_mul_floor_sat(base_attack_damage, "0.5")` as `Slashing`, where `defender_base_attack` comes from `ArpgEntityExt.base_attack_damage` or `ArpgNpcExt.base_attack_damage`). For local attackers, check attacker `procs_this_tick < 4` for `OnHit`; for remote attackers, emit `ArpgRelayPayload::ReactiveProcRequest` back to `source_arbiter_id`, which authoritatively checks and increments the attacker's `procs_this_tick < 4` budget. |
| **12** | **Status Effect Application** | If `context.status_effect_id` is present, scale base duration by attacker `status_effect_duration` and victim `(1 - res)` (`curse_resistance` for `Curse`, else `status_effect_resistance`, clamped `[0, 1]`); insert/refresh `ActiveStatusEffect` iff `applied_ticks > 0`. |
| **13** | **Death, Hard Events & Telemetry** | If `victim.hp == 0` and `!victim.is_dead`: set `is_dead = true`, `EntityCore.is_active = false`, emit `PlayerDied` (for `monster_type_id == 0`) or `MonsterDied` (populating `monster_type_id: u32`, authoritative `location: Vec2F`, and `participants: vec<ParticipantContribution>` `max_len: 64` from `ArpgNpcExt`) into `hard_events`. Emit `downstream_notifications` carrying delta, `damage_type`, `knockback_applied`, and flags (`dodged`, `blocked`, `is_critical_strike`, `absorbed`, `immune`, `killed`). |

---

## 3. Fixed-Point Mitigation Formula Sketch

The canonical mitigation math uses only [`invariants.md`](../../../invariants.md) §6 operators (`DET-01`):

```text
ONE     = fx_from_i32(1)
HUNDRED = fx_from_i32(100)
NEG_100 = fx_from_i32(-100)
POS_85  = fx_from_i32(85)

if damage_type != TRUE_DAMAGE && damage_type != HEALING:
    pen_pct = fx_clamp(context.armor_penetration_pct, ZERO, ONE)
    eff_res = fx_mul_floor_sat(base_res, fx_sub_sat(ONE, pen_pct))
    eff_res = fx_sub_sat(eff_res, context.armor_penetration_flat)
    eff_res = fx_clamp(eff_res, NEG_100, POS_85)
    factor  = fx_sub_sat(ONE, fx_div_trunc_sat(eff_res, HUNDRED))
    incoming = fx_mul_floor_sat(incoming, factor)
```

Notice that when `eff_res < 0`, subtracting a negative fraction produces `factor > 1.0`, amplifying damage identically to adding `abs(eff_res) / 100`.

---

## 4. Bounds & Anti-Loop Invariants (`T1-06`, `MEM-01`)

- **Cascade depth cap (`T1-06`):** `MAX_PROC_DEPTH = 1` (`proc_depth == 0` required for reactive triggers; any Data Epoch config override is hard-capped at `<= 2`). All reactive proc classes (`Thorns`, `OnHit`, `OnCrit`, `OnBlock`, `CounterAttack`) share this ceiling; cross-boundary thorns-vs-thorns terminates deterministically at depth `1` (`A -> B (DirectCast, 0) -> A (ReactiveProc, 1) -> STOP`, `procs_fired == 0`).
- **Per-entity proc budget (`MEM-01`):** At most `MAX_PROCS_PER_ENTITY_PER_TICK = 4` procs emit per entity per tick, tracked via `ArpgEntityExt.{procs_this_tick, procs_last_tick}` (reset to `0` when `current_tick != procs_last_tick`); excess triggers drop fail-closed with telemetry.
- **Healing & Invulnerability:** `DamageType::Healing (100)` bypasses immunity, evasion, block, barrier, and resistance steps and scales solely by `healing_received_multiplier`. `is_invulnerable == true` suppresses damage deltas, HP loss, and procs while emitting Step 13 telemetry.
- **No Unbounded Queues (`MEM-01`):** Follow-up `outgoing_relays` and `hard_events` emitted in Steps 11–13 obey `ActionOutcome` capacity limits; overflow increments explicit metrics rather than panicking or blocking the tick.
