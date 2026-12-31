# ARPG Two-Phase Combat Resolution Pipeline

- **Status:** Normative (Open gaps: `GAP(T1-02)`, `GAP(T1-03)`, `GAP(T1-06)`)
- **Invariants:** `DET-01`, `DET-02`, `DET-03`, `MEM-01`, `MEM-02`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`CombatContext` / `DamageType` / `DamageOrigin`](../../../schemas/templates/arpg/abilities.yaml), [`OffensiveStats` / `DefensiveStats` / `OffensiveCondition` / `ArpgEntityExt`](../../../schemas/templates/arpg/stats.yaml), [`ArpgHardEvent`](../../../schemas/templates/arpg/hard_events.yaml)
- **Related Specs:** [`attributes-and-stats.md`](./attributes-and-stats.md), [`ability-framework.md`](./ability-framework.md), [`../../../engine/spatial-arbiter/tick-loop.md`](../../../engine/spatial-arbiter/tick-loop.md), [`../../../engine/spatial-arbiter/idempotency-ledger.md`](../../../engine/spatial-arbiter/idempotency-ledger.md)

Because an attacker and defender may reside on different Arbiters, ARPG combat is strictly partitioned into **Phase 1 (Pre-Roll on the attacker's Arbiter)** and **Phase 2 (Resolution on the defender's Arbiter)**. All calculations use `q32_32` (`i64` raw bits) or integer basis points/scalars with zero floating-point arithmetic (`DET-01`).

---

## 1. Phase Separation & Determinism Guarantees

- **Phase 1 (Originating Arbiter):** Evaluates effective `OffensiveStats` (base + `StatModifier` layering per [`attributes-and-stats.md`](./attributes-and-stats.md) §4), computes base damage and multipliers, executes the deterministic crit roll using `recorded_rng`, copies armor penetration and up to `4` attacker-owned `OffensiveCondition` entries, stamps `data_epoch`, `damage_origin`, and `proc_depth`, and freezes the result into a [`CombatContext`](../../../schemas/templates/arpg/abilities.yaml).
- **Transport:** The finalized `CombatContext` travels inside an `ArpgProjectilePayload`, `ArpgZonePayload`, `ArpgGlobalEventPayload`, or cross-boundary `OpaqueRelay`. Cross-Arbiter impacts MUST reserve `(impact_id, target_id)` in [`EventIdempotencyLedger`](../../../engine/spatial-arbiter/idempotency-ledger.md) (`MEM-02`).
- **Phase 2 (Target-Owning Arbiter):** NEVER re-rolls crits or offensive base multipliers. It computes effective `DefensiveStats` on the victim and executes the 11-step resolution pipeline below.
- **Ordering (`DET-02`):** Multiple impacts or affected targets within one tick resolve strictly in ascending `(impact_id)` / ascending `(EntityId)` order.

---

## 2. The 11-Step Deterministic Resolution Pipeline

When a `CombatContext` reaches a locally owned victim inside `resolve_game_action`, `resolve_internal_relay`, `on_projectile_hit`, or `on_global_event`:

| Step | Stage | Normative Rule |
| ---: | :--- | :--- |
| **1** | **Hit / Avoidance (Evasion)** | Skip if `damage_type == TrueDamage (99)` or `Healing (100)` or victim `is_dead`. Otherwise roll deterministically against effective `defensive.evasion_rating` using `recorded_rng` (`DET-03`). On dodge, abort damage steps, emit dodge telemetry (Step 11), and return no HP change. |
| **2** | **Crit Validation** | Read `context.is_critical_strike` finalized in Phase 1 (where `crit_roll` used `crit_roll_seed` / `recorded_rng` against effective `crit_chance`, multiplying damage by effective `crit_multiplier`). Phase 2 preserves this boolean for VFX, conditionals, and on-crit triggers without re-rolling. |
| **3** | **Base Damage & `CombatContext` Snapshot** | Initialize `incoming = context.base_damage` (`q32_32`). Verify `context.data_epoch == current_data_epoch` (or execute against pinned snapshot). Evaluate attacker-owned `context.conditionals` (`MultiplyDamageIfTargetHpBelow`, `MultiplyDamageIfTargetMaxHpGreater`, `AddDamageTargetMaxHpPct`) against the victim's authoritative `hp` / `max_hp` using `fx_mul_floor_sat` and `fx_div_trunc_sat`. |
| **4** | **Distance Falloff (`GAP(T1-02)`)** | Compute `distance` between attack epicenter and victim position via `fx_hypot_floor` and scale `incoming = fx_mul_floor_sat(incoming, falloff_mult)`. Exact falloff curve, normalization reference (`max_range` vs. geometry radius), outer-edge floor, and single-target applicability remain open in [`GAP(T1-02)`](../../../gaps/T1-02-arpg-distance-falloff-formula.md). |
| **5** | **Armor / Resistance Mitigation** | Skip for `TrueDamage (99)` and `Healing (100)`. Evaluate block check (`recorded_rng < effective.block_chance` reduces `incoming` using `effective.block_effectiveness`, default `"0.5"`). Lookup `effective.resistances[damage_type]`, apply `armor_penetration_pct` (`fx_mul_floor_sat(eff_res, 1 - pen_pct)`) then `armor_penetration_flat` (`fx_sub_sat`), clamp to `[-100, 85]` via `fx_clamp`, and scale `incoming` by `1 - eff_res/100` (or `1 + abs(eff_res)/100` when negative). Apply `damage_reduction_pct` last. |
| **6** | **Shield / Barrier Absorption (`GAP(T1-03)`)** | Check victim `is_invulnerable` (if true, zero damage and skip Steps 7–9). Deduct absorb shields/barriers if active. Placement of `Immunity`, `Absorption`, `Amplification`, `Reduction`, and `Threshold` modifiers in the expanded pipeline remains open in [`GAP(T1-03)`](../../../gaps/T1-03-arpg-combat-resolution-ordering.md). |
| **7** | **HP Delta** | For `Healing (100)`: scale by `effective.healing_received_multiplier` and add `fx_to_i32_floor` (or saturating `i64`) capped at `victim.max_hp`. For damage: subtract saturating integer delta from `victim.hp` (floor at `0`). Apply `context.knockback_force` to `EntityCore.knockback_vel` scaled by victim weight and direction. Apply `context.status_effect_id` (scaled by `status_effect_resistance` / `curse_resistance`) if hit was non-evaded. |
| **8** | **Life Leech / On-Hit (`GAP(T1-03)`)** | Emit healing credit derived from `context.offensive_snapshot.lifesteal_pct` (physical) or `spell_vamp_pct` (spell) back to `context.attacker_id` (local mutation or `OpaqueRelay` if remote). Whether blocked hits trigger on-hit procs and exact leech timing (post-HP vs. on-hit proc) remain open in [`GAP(T1-03)`](../../../gaps/T1-03-arpg-combat-resolution-ordering.md). |
| **9** | **Reactive Procs (`GAP(T1-06)`)** | If victim has reactive triggers (e.g., `effective.thorns_damage > 0`) AND `context.damage_origin == DirectCast` AND `context.proc_depth == 0`, enqueue an `AbilityCastPayload::InternalPreparedHit` (or `OpaqueRelay` if attacker is remote) stamped with `damage_origin = ReactiveProc` and `proc_depth = context.proc_depth + 1`. Never mutate the attacker synchronously during victim resolution. |
| **10** | **Death / Hard-Event Emission** | If `victim.hp == 0` and `!victim.is_dead`, set `victim.is_dead = true` and `EntityCore.is_active = false`. For players, initialize `resurrect_window_ticks` and append `ArpgHardEvent::PlayerDied { killer, victim }` to `ActionOutcome.hard_events`. For monsters/bosses, append `ArpgHardEvent::MonsterDied { killer, monster_id, monster_type_id, participating_entities }` (using `caster_id` when killed by a DoT). |
| **11** | **Observer Telemetry** | Append compact notification frames to `ActionOutcome.downstream_notifications` carrying damage/heal delta, `damage_type`, and outcome flags (`dodged`, `blocked`, `is_critical_strike`, `absorbed`, `killed`) for floating combat text and VFX rendering. |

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

## 4. Open Decisions & Safety Guards

- **Distance Falloff — [`GAP(T1-02)`](../../../gaps/T1-02-arpg-distance-falloff-formula.md):** Curve shape, normalization base, minimum floor, and whether falloff applies to non-AoE ranged hits.
- **Modifier Ordering & Proc Caps — [`GAP(T1-03)`](../../../gaps/T1-03-arpg-combat-resolution-ordering.md):** Full 13-step placement of `Immunity`/`Absorption`/`Amplification`/`Reduction`/`Threshold`, blocked-hit proc firing, lifesteal timing, and hard per-entity proc caps (`MEM-01`).
- **Reactive Proc Depth — [`GAP(T1-06)`](../../../gaps/T1-06-arpg-reactive-proc-cascade.md):** Whether `MAX_PROC_DEPTH = 1` is immutable or Data Epoch-configurable, full reactive proc taxonomy (thorns, on-hit, on-crit, on-block), and cross-boundary thorns-vs-thorns conformance behavior.
- **Anti-Loop Invariant:** Regardless of `GAP(T1-06)`, `ReactiveProc` impacts with `proc_depth >= 1` MUST NOT trigger further reactive thorns reflections, preventing infinite cross-Arbiter ping-pong loops.
- **Healing & Invulnerability:** `DamageType::Healing (100)` bypasses evasion, block, and resistance steps and scales solely by `healing_received_multiplier`. `is_invulnerable == true` suppresses damage deltas without suppressing telemetry.
- **No Unbounded Queues (`MEM-01`):** Follow-up `outgoing_relays` and `hard_events` emitted in Steps 8–10 obey `ActionOutcome` capacity limits; overflow increments explicit metrics rather than panicking or blocking the tick.
