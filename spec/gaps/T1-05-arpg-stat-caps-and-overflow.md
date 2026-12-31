# GAP(T1-05): ARPG Stat Caps & Buff Overflow Clamping

- **Scope:** ARPG Template (`spec/templates/arpg/` — buff evaluation & clamping)
- **Blocking Boids Benchmark?** No (`boids-benchmark` has no stats or buffs)
- **Legacy Source:** `docs/6-spec-drafts/tier-1-combat/05-stat-caps-and-overflow.md`

## Open Questions

1. **Post-Buff Cap Re-Enforcement:** Confirm whether percentage stat caps (crit `75%`, CDR `50%`, block `75%`, evasion `60%`, damage reduction `50%`, lifesteal `25%`, spell vamp `25%`) are re-clamped after active buff evaluation, or only at base compilation.
2. **Excess Buff Banking vs. Discard:** Whether buff points above a cap are discarded immediately or remain in the modifier sum to offset incoming debuffs before final clamping.
3. **Negative Stat Floors:** Define minimum floors for non-resistance stats (`crit_chance`, `move_speed`, `damage_reduction_pct`), specifically whether `0` is a global floor or only resistance floors at `-100`.

## Already Locked in Normative Spec

- All fixed-point stat clamping MUST use `fx_clamp` / `q32_32` saturation (`ADR-0001`, `DET-01`), isolating RPG stat types strictly within `spec/templates/arpg/` (`BOUND-01`).
