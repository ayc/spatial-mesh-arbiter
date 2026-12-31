---
id: CORE-01
profile: core-math
depends_on: []
blocked_by: []
invariants: ["DET-01", "NO-IO-01"]
read:
  - AGENTS.md
  - reference/rust/PROFILE.md
  - spec/decisions/0001-deterministic-fixed-point-math.md
  - spec/schemas/engine/primitives.yaml
  - spec/schemas/engine/config.yaml
  - spec/engine/spatial-arbiter/kinematic-dilation.md
  - conformance/vectors/fixed_q32_32.json
  - conformance/vectors/dilation_curve.json
write:
  - reference/rust/crates/mesh-core/src/fixed_math.rs
  - reference/rust/crates/mesh-core/src/dilation.rs
verify: "cargo test --manifest-path reference/rust/Cargo.toml -p mesh-core --test conformance_core_math && cargo clippy --manifest-path reference/rust/Cargo.toml -p mesh-core -- -D warnings && python3 tools/spec-check/check.py"
---

# CORE-01 (Rust): Q32.32 Fixed-Point Math & Kinematic Dilation

## Goal

Implement `SimFixed(pub i64)` and deterministic Kinematic Dilation (`recalculate_dilation`, `compute_blend_dilation`) in `mesh-core`, matching `ADR-0001` and every golden vector in `conformance/vectors/fixed_q32_32.json` and `conformance/vectors/dilation_curve.json`.

## Acceptance Criteria

1. **Zero Floats (`DET-01`):** No `f32`/`f64` anywhere in `fixed_math.rs` or `dilation.rs`; Clippy `disallowed-types` passes with `-D warnings`.
2. **Pure Functions (`NO-IO-01`):** No blocking I/O, locks, clocks, or RNG calls.
3. **Exact `ADR-0001` Operators:** Implement `fx_from_i32`, `fx_to_i32_floor`, `fx_add_sat`, `fx_sub_sat`, `fx_mul_floor_sat`, `fx_div_trunc_sat`, `fx_clamp`, `fx_sqrt_floor`, `fx_hypot_floor`, `fx_pow_u8`, and `fx_parse_decimal` (round-half-away-from-zero). Every vector in `fixed_q32_32.json` matches bit-for-bit.
4. **Dilation & Blend:** `recalculate_dilation` (exponents `1`, `2`, `3`) and `compute_blend_dilation` match every `expected_raw_i64`, `expected_alpha`, and `expected_effective_dilation` in `dilation_curve.json`.

## Stop Rule

If `spec/engine/spatial-arbiter/kinematic-dilation.md` is missing or any constant, rounding mode, or edge case disagrees between `spec/` and `conformance/vectors/`, **STOP** and report a `GAP(...)` instead of guessing.
