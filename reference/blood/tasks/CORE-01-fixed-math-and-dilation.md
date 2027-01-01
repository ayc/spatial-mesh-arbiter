---
id: CORE-01
profile: core-math
depends_on: []
blocked_by: []
invariants: ["DET-01", "DET-03", "NO-IO-01"]
read:
  - AGENTS.md
  - reference/blood/PROFILE.md
  - spec/decisions/0001-deterministic-fixed-point-math.md
  - spec/schemas/engine/primitives.yaml
  - spec/schemas/engine/config.yaml
  - spec/engine/spatial-arbiter/kinematic-dilation.md
  - conformance/vectors/fixed_q32_32.json
  - conformance/vectors/dilation_curve.json
write:
  - reference/blood/src/core/int128.blood
  - reference/blood/src/core/fixed_math.blood
  - reference/blood/src/core/dilation.blood
verify: "blood test reference/blood/tests/core_math_test.blood && python3 tools/spec-check/check.py"
---

# CORE-01 (Blood): Software 128-Bit Q32.32 Math & Kinematic Dilation

## Goal

Implement software 128-bit (`i64` hi/lo) arithmetic, `SimFixed` (`q32_32`), `recalculate_dilation`, and `compute_blend_dilation` in Blood with compile-time effect purity.

## Acceptance Criteria

1. **Zero Effects (`NO-IO-01`, `DET-03`):** All math and dilation functions declare empty `needs` (zero `IO`, `Net`, `Clock`, or `Random` effects). Zero `f32`/`f64` (`DET-01`).
2. **Explicit Saturation (No Trap Reliance):** Guard `i64` addition/subtraction/negation before execution so overflow saturates cleanly per `ADR-0001` instead of triggering Blood overflow traps or `requires`/`ensures` runtime traps.
3. **Software 128-Bit & Vectors:** `int128.blood` + `fixed_math.blood` implement `fx_from_i32`, `fx_to_i32_floor`, `fx_add_sat`, `fx_sub_sat`, `fx_mul_floor_sat`, `fx_div_trunc_sat`, `fx_clamp`, `fx_sqrt_floor`, `fx_hypot_floor`, `fx_pow_u8`, and `fx_parse_decimal`, matching every bit of `conformance/vectors/fixed_q32_32.json`.
4. **Dilation Vectors:** `dilation.blood` matches every `curve_cases` and `cross_boundary_blend_cases` entry in `conformance/vectors/dilation_curve.json`.

## Stop Rule

If `spec/engine/spatial-arbiter/kinematic-dilation.md` is missing, a spec/vector mismatch appears, or a Blood compiler/stdlib bug blocks 128-bit arithmetic, **STOP** and report a `GAP(...)` or toolchain blocker.
