# ARPG Two-Phase Combat Resolution Pipeline

- **Status:** Normative (Resolves `T1-02`, `T1-03`, `T1-06`)
- **Invariants:** `DET-01`, `DET-02`, `DET-03`, `MEM-01`, `MEM-02`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`CombatContext` / `DamageType` / `DamageOrigin`](../../../schemas/templates/arpg/abilities.yaml), [`OffensiveStats` / `DefensiveStats` / `OffensiveCondition` / `ArpgEntityExt`](../../../schemas/templates/arpg/stats.yaml), [`ArpgHardEvent`](../../../schemas/templates/arpg/hard_events.yaml)
- **Related Specs:** [`attributes-and-stats.md`](./attributes-and-stats.md), [`ability-framework.md`](./ability-framework.md), [`../../../engine/spatial-arbiter/tick-loop.md`](../../../engine/spatial-arbiter/tick-loop.md), [`../../../engine/spatial-arbiter/idempotency-ledger.md`](../../../engine/spatial-arbiter/idempotency-ledger.md)

Because an attacker and defender may reside on different Arbiters, ARPG combat is strictly partitioned into **Phase 1 (Pre-Roll on the attacker's Arbiter)** and **Phase 2 (Resolution on the defender's Arbiter)**. All calculations use `q32_32` (`i64` raw bits) or integer basis points/scalars with zero floating-point arithmetic (`DET-01`).

---

## 1. Phase Separation & Determinism Guarantees

- **Phase 1 (Originating Arbiter):** Evaluates effective `OffensiveStats` (base + `StatModifier` layering per [`attributes-and-stats.md`](./attributes-and-stats.md) §4), computes base damage and multipliers, executes the deterministic crit roll using `SHA-256("SMA-ROLL-V1" || tick_seed || crit_roll_seed || attacker_id || victim_id || "CRIT")`, copies armor penetration, falloff fields (`falloff_curve`, `falloff_radius`, `impact_distance`), and up to `8` attacker-owned `OffensiveCondition` entries, stamps `data_epoch`, `damage_origin`, and `proc_depth`, and freezes the result into a [`CombatContext`](../../../schemas/templates/arpg/abilities.yaml).
- **Transport:** The finalized `CombatContext` travels inside an `ArpgProjectilePayload`, `ArpgZonePayload`, `ArpgGlobalEventPayload`, or cross-boundary `OpaqueRelay`. Cross-Arbiter impacts MUST reserve `(impact_id, target_id)` in [`EventIdempotencyLedger`](../../../engine/spatial-arbiter/idempotency-ledger.md) (`MEM-02`).
- **Phase 2 (Target-Owning Arbiter):** NEVER re-rolls crits or offensive base multipliers. It computes effective `DefensiveStats` on the victim and executes the deterministic **13-step resolution pipeline** below.
- **Deterministic RNG Roll (`DET-03`):** Every probabilistic combat check (`"EVADE"`, `"BLOCK"`, `"CRIT"`, `"COUNTER"`) computes `digest = SHA-256(b"SMA-ROLL-V1" || u64_le(tick_seed) || u64_le(crit_roll_seed) || u64_le(attacker_id) || u64_le(victim_id) || step_tag)` and takes `u32_le(digest[0..4])` as the 32 fractional bits of a uniform `q32_32` roll in `[0, 1)`; the roll succeeds iff `roll < chance_q32_32`.
- **Ordering (`DET-02`):** Multiple impacts or affected targets within one tick resolve strictly in ascending `(impact_id)` / ascending `(EntityId)` order.

---

## 2. The 13-Step Deterministic Resolution Pipeline (`T1-02`, `T1-03`, `T1-06`)

When a `CombatContext` reaches a locally owned victim inside `resolve_game_action`, `resolve_internal_relay`, `on_projectile_hit`, or `on_global_event`:

| Step | Stage | Normative Rule |
| ---: | :--- | :--- |
| **1** | **Immunity & Healing** | Skip if victim `is_dead` (`HP == 0`) or `is_invulnerable == true` (when `damage_type != Healing`). For `Healing (100)`: scale by `healing_received_multiplier`, clamp to `victim.max_hp`, and return immediately. Invulnerable non-healing hits emit Step 13 telemetry with `immune = true`, deal `0` damage, and fire **zero** procs or status effects. |
| **2** | **Avoidance (Evasion)** | Skip for `TrueDamage (99)`. Convert effective `defensive.evasion_rating` to probability `evasion_chance = min("0.60", max("0.0", rating / (rating + "100.0")))` and evaluate the deterministic `"EVADE"` SHA-256 roll (`DET-03`). On dodge, abort downstream steps and emit dodge telemetry. |
| **3** | **Crit Validation** | Read `context.is_critical_strike` finalized in Phase 1 (where the `"CRIT"` SHA-256 roll scaled damage by effective `crit_multiplier` clamped to `["1.0", "5.0"]`). Phase 2 preserves this flag without re-rolling. |
| **4** | **Base Damage & Conditionals** | Initialize `incoming = context.base_damage` (`q32_32`) pinned to `context.data_epoch`, then evaluate all attacker `context.conditionals` (`max_len: 8`) in **ascending array index order**: `MultiplyDamageIfTargetHpBelow` multiplies when `hp / max_hp < threshold_pct`; `MultiplyDamageIfTargetMaxHpGreater` multiplies by `1 + ((target_max - attacker_max) / 1000) * mult_per_1000` when `target_max > attacker_max`; `AddDamageTargetMaxHpPct` adds `target_max * pct_as_damage`. |
| **5** | **Distance Falloff (`T1-02`)** | Applies via `context.falloff_curve`, `context.falloff_radius`, and `context.impact_distance` over post-conditional `incoming` (`None` or `falloff_radius <= 0` yields `1.0`). Clamp `t = fx_clamp(impact_distance / falloff_radius, 0, 1)`, scaling by `min_floor = "0.2"`: `Linear` `1 - 0.8*t`, `InverseSquare` `0.2 + 0.8 / (1 + 4*t*t)`, `Step` (`1.0` for `t<=0.5`, `0.5` for `t<=0.8`, `0.2` above), `None` (`1.0`). |
| **6** | **Incoming Amplification** | Apply victim-side `defensive.incoming_damage_amp` (default `"1.0"`, floored at `"0.0"`) via `fx_mul_floor_sat` (e.g., vulnerability/curse stacks). |
| **7** | **Block, Resistance & Reduction** | Skip for `TrueDamage (99)`. Evaluate `"BLOCK"` SHA-256 roll against `block_chance` (multiplies by `1 - block_effectiveness`, default `"0.5"`). Apply `armor_penetration_pct` and `armor_penetration_flat` to `effective.resistances[damage_type]`, clamp `eff_res` to `[-100, 85]`, scale `incoming *= (1 - eff_res/100)`, then scale by `1 - damage_reduction_pct` (capped at `"0.50"`). |
| **8** | **Damage Threshold** | Subtract flat `defensive.damage_threshold` (post-mitigation flat soak, floor `"0.0"`) so minor chip damage cannot bypass heavy plate effects. |
| **9** | **Barrier Absorption (`barrier_hp`)** | Convert `incoming_int = max(0, fx_to_i32_floor(incoming))`, drain `absorbed = min(victim.barrier_hp, incoming_int)`, and compute **actual** `hp_loss = min(victim.hp, incoming_int - absorbed)` so overkill never inflates leech (e.g., `100` damage into `1` HP yields `hp_loss = 1`, `25%` lifesteal yields `0`). |
| **10** | **HP Delta & Knockback** | Subtract `hp_loss` from `victim.hp` (`hp_after = victim.hp - hp_loss`, floor `0`) and apply `knockback_force`. |
| **11** | **Leech & Reactive Procs (`T1-06`, `MEM-01`)** | Reset `effective_procs = (procs_this_tick if current_tick == procs_last_tick else 0)`. Executes strictly when `hp_loss > 0` AND `context.proc_depth == 0` AND `effective_procs < 4` AND `context.damage_origin` is `DirectCast` or `PeriodicEffect` (blocked hits with `hp_loss > 0` DO fire; 100%-absorbed/evaded/immune/`proc_depth >= 1` hits yield `procs_fired = 0` and `leech_hp = 0`). Emit leech from actual `hp_loss`, fire concrete reactive procs (`Thorns`, `CounterAttack`, `OnHit`) stamped `ReactiveProc` with `proc_depth = 1` up to `MAX_PROCS_PER_ENTITY_PER_TICK = 4`, and update `procs_this_tick` / `procs_last_tick`. |
| **12** | **Status Effect Application** | If `context.status_effect_id` is present, scale base duration by attacker `status_effect_duration` and victim `(1 - res)` (`curse_resistance` for `Curse`, else `status_effect_resistance`, clamped `[0, 1]`); insert/refresh `ActiveStatusEffect` iff `applied_ticks > 0`. |
| **13** | **Death, Hard Events & Telemetry** | If `victim.hp == 0` and `!victim.is_dead`: set `is_dead = true`, `EntityCore.is_active = false`, emit `PlayerDied` / `MonsterDied` (populating `monster_type_id` from `ArpgEntityExt`) into `hard_events`. Emit `downstream_notifications` carrying delta, `damage_type`, and flags (`dodged`, `blocked`, `is_critical_strike`, `absorbed`, `immune`, `killed`). |

---

## 3. Fixed-Point Mitigation Formula Sketch

The canonical mitigation math uses only [`invariants.md`](../../../invariants.md) §6 operators (`DET-01`):

```text
ONE     = fx_from_i32(1)
HUNDRED = fx_from_i32(100)
NEG_100 = fx_from_i32(-100)
POS_85  = fx_from_i32(85)

if damage_type != TRUE_DAMAGE && damage_type != HEALING:
    eff_res = fx_mul_floor_sat(base_res, fx_sub_sat(ONE, context.armor_penetration_pct))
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
