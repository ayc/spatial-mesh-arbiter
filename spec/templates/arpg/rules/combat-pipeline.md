# ARPG Two-Phase Combat Resolution Pipeline

- **Status:** Normative (Resolves `T1-02`, `T1-03`, `T1-06`)
- **Invariants:** `DET-01`, `DET-02`, `DET-03`, `MEM-01`, `MEM-02`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`CombatContext` / `DamageType` / `DamageOrigin`](../../../schemas/templates/arpg/abilities.yaml), [`OffensiveStats` / `DefensiveStats` / `OffensiveCondition` / `ArpgEntityExt`](../../../schemas/templates/arpg/stats.yaml), [`ArpgHardEvent`](../../../schemas/templates/arpg/hard_events.yaml)
- **Related Specs:** [`attributes-and-stats.md`](./attributes-and-stats.md), [`ability-framework.md`](./ability-framework.md), [`../../../engine/spatial-arbiter/tick-loop.md`](../../../engine/spatial-arbiter/tick-loop.md), [`../../../engine/spatial-arbiter/idempotency-ledger.md`](../../../engine/spatial-arbiter/idempotency-ledger.md)

Because an attacker and defender may reside on different Arbiters, ARPG combat is strictly partitioned into **Phase 1 (Pre-Roll on the attacker's Arbiter)** and **Phase 2 (Resolution on the defender's Arbiter)**. All calculations use `q32_32` (`i64` raw bits) or integer basis points/scalars with zero floating-point arithmetic (`DET-01`).

---

## 1. Phase Separation & Determinism Guarantees

- **Phase 1 (Originating Arbiter):** Evaluates effective `OffensiveStats` (base + `StatModifier` layering per [`attributes-and-stats.md`](./attributes-and-stats.md) §4), computes base damage and multipliers, executes the deterministic crit roll using `recorded_rng`, copies armor penetration and up to `4` attacker-owned `OffensiveCondition` entries, stamps `data_epoch`, `damage_origin`, and `proc_depth`, and freezes the result into a [`CombatContext`](../../../schemas/templates/arpg/abilities.yaml).
- **Transport:** The finalized `CombatContext` travels inside an `ArpgProjectilePayload`, `ArpgZonePayload`, `ArpgGlobalEventPayload`, or cross-boundary `OpaqueRelay`. Cross-Arbiter impacts MUST reserve `(impact_id, target_id)` in [`EventIdempotencyLedger`](../../../engine/spatial-arbiter/idempotency-ledger.md) (`MEM-02`).
- **Phase 2 (Target-Owning Arbiter):** NEVER re-rolls crits or offensive base multipliers. It computes effective `DefensiveStats` on the victim and executes the deterministic **13-step resolution pipeline** below.
- **Ordering (`DET-02`):** Multiple impacts or affected targets within one tick resolve strictly in ascending `(impact_id)` / ascending `(EntityId)` order.

---

## 2. The 13-Step Deterministic Resolution Pipeline (`T1-02`, `T1-03`, `T1-06`)

When a `CombatContext` reaches a locally owned victim inside `resolve_game_action`, `resolve_internal_relay`, `on_projectile_hit`, or `on_global_event`:

| Step | Stage | Normative Rule |
| ---: | :--- | :--- |
| **1** | **Immunity Check** | Skip if victim `is_dead` (`HP == 0`) or `is_invulnerable == true` (when `damage_type != Healing`). Invulnerable hits emit Step 13 telemetry with `immune = true`, deal `0` damage, and fire **zero** procs or status effects. |
| **2** | **Hit / Avoidance (Evasion)** | Skip for `TrueDamage (99)` and `Healing (100)`. Roll deterministically against effective `defensive.evasion_rating` (`evasion_prob <= "0.60"`) using `recorded_rng` (`DET-03`). On dodge, abort downstream steps and emit dodge telemetry. |
| **3** | **Crit Validation** | Read `context.is_critical_strike` finalized in Phase 1 (where `crit_roll` scaled damage by effective `crit_multiplier`). Phase 2 preserves this flag without re-rolling. |
| **4** | **Base Damage & Conditionals** | Initialize `incoming = context.base_damage` (`q32_32`) pinned to `context.data_epoch`, then evaluate attacker `context.conditionals` (`MultiplyDamageIfTargetHpBelow`, `MultiplyDamageIfTargetMaxHpGreater`, `AddDamageTargetMaxHpPct`) via `fx_mul_floor_sat`. |
| **5** | **Distance Falloff (`T1-02`)** | Applies to AoE geometries (`Circle`, `Cone`, `Box`, zones, global events) over post-conditional `incoming`; single-target `TargetedEntity` hits skip falloff. Normalize `dist = fx_hypot_floor(epicenter - victim.pos)` against `norm_radius` (`geometry.radius` or `max_range`), clamped `t = fx_clamp(dist / norm_radius, 0, 1)`, scaling by `min_floor = "0.2"`: `Linear` `1 - 0.8*t`, `InverseSquare` `0.2 + 0.8 / (1 + 4*t*t)`, `Step` (`1.0` for `t<=0.5`, `0.5` for `t<=0.8`, `0.2` above), `None` (`1.0`). |
| **6** | **Amplification** | Apply victim-side incoming damage amplification modifiers (`fx_mul_floor_sat`, e.g., vulnerability/curse stacks). |
| **7** | **Block, Resistance & Reduction** | Skip for `TrueDamage (99)` and `Healing (100)`. Evaluate block (`recorded_rng < block_chance` multiplies by `1 - block_effectiveness`, default `0.5`). Apply `armor_penetration_pct` and `armor_penetration_flat` to `effective.resistances[damage_type]`, clamp `eff_res` to `[-100, 85]`, scale `incoming *= (1 - eff_res/100)`, then scale by `1 - damage_reduction_pct`. |
| **8** | **Damage Threshold** | Subtract flat `damage_threshold` (post-mitigation flat soak, floor `0`) so minor chip damage cannot bypass heavy plate effects. |
| **9** | **Barrier Absorption (`barrier_hp`)** | Deduct `incoming` from `victim.barrier_hp` first (`absorbed = min(victim.barrier_hp, incoming_int)`), subtracting only remaining overflow damage `hp_loss = incoming_int - absorbed` from HP. If `hp_loss == 0` (100% barrier-absorbed), skip Step 11 procs. |
| **10** | **HP Delta, Knockback & Status** | For `Healing (100)`: scale by `healing_received_multiplier`, clamp to `victim.max_hp`. Otherwise subtract `hp_loss` from `victim.hp` (floor `0`), apply `knockback_force`, and apply `status_effect_id` scaled by `status_effect_resistance` / `curse_resistance`. |
| **11** | **Lifesteal & On-Hit Procs (`MEM-01`)** | Executes **post-HP** only when `hp_loss > 0` (blocked hits with `hp_loss > 0` DO fire on-hit procs; 100%-absorbed/evaded/immune hits do NOT). Emit leech credit (`lifesteal_pct` / `spell_vamp_pct`) from actual `hp_loss`. Cap per-entity procs at **`MAX_PROCS_PER_ENTITY_PER_TICK = 4`**. |
| **12** | **Reactive Procs (`T1-06`)** | Subject to `MAX_PROC_DEPTH = 1` (immutable ceiling `<= 2`) and `per_tick_procs < 4`: reactive `Thorns`, `OnHit`, `OnCrit`, `OnBlock` fire ONLY when `context.damage_origin == DirectCast` and `context.proc_depth == 0`, enqueueing `InternalPreparedHit` (or `OpaqueRelay` cross-seam) stamped `ReactiveProc` with `proc_depth = 1`. |
| **13** | **Death, Hard Events & Telemetry** | If `victim.hp == 0` and `!victim.is_dead`: set `is_dead = true`, `EntityCore.is_active = false`, emit `PlayerDied` / `MonsterDied` into `hard_events`. Emit `downstream_notifications` carrying delta, `damage_type`, and flags (`dodged`, `blocked`, `is_critical_strike`, `absorbed`, `immune`, `killed`). |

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

- **Cascade depth cap (`T1-06`):** `MAX_PROC_DEPTH = 1` (`proc_depth == 0` required for reactive triggers; any Data Epoch config override is hard-capped at `<= 2`). All reactive proc classes (`Thorns`, `OnHit`, `OnCrit`, `OnBlock`) share this ceiling; cross-boundary thorns-vs-thorns terminates deterministically at depth `1` (`A -> B (DirectCast, 0) -> A (ReactiveProc, 1) -> STOP`).
- **Per-entity proc budget (`MEM-01`):** At most `MAX_PROCS_PER_ENTITY_PER_TICK = 4` procs emit per entity per tick; excess triggers drop fail-closed with telemetry.
- **Healing & Invulnerability:** `DamageType::Healing (100)` bypasses immunity, evasion, block, barrier, and resistance steps and scales solely by `healing_received_multiplier`. `is_invulnerable == true` suppresses damage deltas, HP loss, and procs while emitting Step 13 telemetry.
- **No Unbounded Queues (`MEM-01`):** Follow-up `outgoing_relays` and `hard_events` emitted in Steps 11–13 obey `ActionOutcome` capacity limits; overflow increments explicit metrics rather than panicking or blocking the tick.
