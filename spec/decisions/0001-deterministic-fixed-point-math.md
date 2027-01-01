# ADR-0001: Deterministic Fixed-Point Math & Pure Simulation Rules

- **Status:** Accepted
- **Date:** 2026-12-31
- **Invariants:** `DET-01`, `DET-02`, `DET-03`
- **Supersedes:** Legacy rounding claims in `docs/6-spec-drafts/_archived/01-determinism-strategy.md`

---

## 1. Context

Authoritative 60Hz simulation state must converge bit-for-bit across architectures, compilers, and implementation languages (`reference/rust/`, `reference/blood/`, Python oracle). IEEE-754 floating point (`f32`/`f64`) varies across rounding modes, fused-multiply-add contraction, NaN canonicalization, and hardware units.

Legacy documentation also incorrectly claimed that the Rust `fixed` crate truncates toward zero on negative numbers for multiplication and `to_num`. In reality, arithmetic right-shift on two's-complement `I32F32` floors toward \(-\infty\) while division truncates toward zero.

## 2. Decision

All authoritative simulation math MUST use signed **Q32.32** fixed-point (`q32_32`), represented as two's-complement `i64` raw bits where \(1.0 = 2^{32} = 4294967296\) (`0x0000_0001_0000_0000`).

Floating-point types (`f32`, `f64`) MUST NOT appear in authoritative simulation logic, schemas, wire payloads, or golden vectors (`DET-01`). Implementations MUST NOT rely on bare language operators that trap in debug mode or wrap silently in release mode.

### 2.1 Canonical Per-Operation Semantics

Every operation below is defined over exact raw `i64` bit values:

| Operator | Exact Semantics |
| :--- | :--- |
| `fx_from_i32(n)` | `i64(n) << 32` (exact; lossless for all `i32`). |
| `fx_to_i32_floor(a)` | Arithmetic right shift `a >> 32` (**floor toward \(-\infty\)**), clamped to `[i32::MIN, i32::MAX]`. Matches Rust `I32F32::to_num::<i32>()`. |
| `fx_add_sat(a, b)` | `clamp(i128(a) + i128(b), i64::MIN, i64::MAX)`. |
| `fx_sub_sat(a, b)` | `clamp(i128(a) - i128(b), i64::MIN, i64::MAX)`. |
| `fx_mul_floor_sat(a, b)` | `clamp((i128(a) * i128(b)) >> 32, i64::MIN, i64::MAX)`. Arithmetic right shift on the exact 128-bit signed product **floors toward \(-\infty\)** (matches `I32F32::saturating_mul`). |
| `fx_div_trunc_sat(a, b)` | If `b == 0`: MUST saturate (`i64::MAX` if `a > 0`, `i64::MIN` if `a < 0`, `0` if `a == 0`). Otherwise `clamp(trunc_div(i128(a) << 32, i128(b)), i64::MIN, i64::MAX)` (**truncates toward 0**). |
| `fx_clamp(x, lo, hi)` | `min(max(x, lo), hi)`. |
| `fx_sqrt_floor(a)` | If `a <= 0`: return `0`. Otherwise `i64(isqrt(u128(a) << 32))`, where `isqrt` is exact integer floor square root. |
| `fx_hypot_floor(x, y)` | Compute `dx = u128(abs(i128(x)))`, `dy = u128(abs(i128(y)))`, and return `clamp(isqrt(dx * dx + dy * dy), 0, i64::MAX)`. Note `2 * (2^63)^2 = 2^127 <= u128::MAX`, so the sum MUST NOT overflow. |
| `fx_pow_u8(base, exp)` | Repeated `fx_mul_floor_sat` (`exp == 0` returns `fx_from_i32(1)`). |

Implementations MUST NOT substitute rounding-toward-zero for `fx_mul_floor_sat` or `fx_to_i32_floor`, and MUST NOT substitute floor division for `fx_div_trunc_sat`.

### 2.2 Decimal Literal Parsing

Schema defaults and specification constants written as quoted decimal strings (e.g., `"0.2"`, `"0.05"`) MUST convert to `q32_32` via exact integer-rational **round-half-away-from-zero** with no floating-point intermediate:

- Parse the literal as exact signed rational `num / den` with `den > 0`.
- Let `mag = abs(num)`.
- Compute `q_mag = floor((mag * 2^32 + floor(den / 2)) / den)` using exact integer arithmetic (where `den = 10^k` for decimal strings, so `den` is even for all `k >= 1` and `floor(den / 2) = den / 2` is exact).
- Reapply the sign symmetrically: `raw = -q_mag` if `num < 0`, else `q_mag`.
- Clamp `raw` to `[i64::MIN, i64::MAX]`.

Reference examples:
- `"0.2"` (`2 / 10`): `floor((2 * 4294967296 + 5) / 10) = 858993459`.
- `"0.05"` (`5 / 100`): `floor((5 * 4294967296 + 50) / 100) = 214748365`.

### 2.3 Kinematic Dilation Exponent

In v1, `curve_exponent` for Kinematic Dilation MUST be restricted to a small unsigned integer `u8` in `{1, 2, 3}` (default `2`) and evaluated using `fx_pow_u8` (repeated `fx_mul_floor_sat`). Fractional exponents and transcendental `pow` functions MUST NOT be used.

### 2.4 Ascending Key Iteration Order (`DET-02`)

Every authoritative collection whose iteration can mutate simulation state or emit messages (e.g., entities, projectiles, pending events, scheduled actions) MUST iterate in **strictly ascending key order**.

This ADR mandates the ordering property, not a language-specific data structure name. Unordered hash tables are permitted only for non-authoritative caches (e.g., read-only Ghost lookup tables) whose iteration order cannot affect authoritative state or emitted messages.

### 2.5 Pure Tick Boundary (`DET-03`)

Authoritative `tick()` MUST be a pure function of its current state and explicit inputs:

- RNG rolls, generated UUIDs, and wall-clock reads MUST occur outside pure `tick()` or be supplied as explicit recorded input values for deterministic WAL replay.
- Replaying the same initial snapshot and ordered recorded inputs MUST yield bit-identical final state and emitted messages across all conforming runtimes.

## 3. Consequences

- Python (`tools/spec-oracle`), Rust (`reference/rust/`), and Blood (`reference/blood/`) share identical bit-level arithmetic vectors under `conformance/vectors/`.
- Overflow degrades safely via saturation instead of panicking or wrapping silently.
- Implementations may use language-native integer types of width ≥ 128 bits (or software 128-bit helpers) to evaluate intermediate products, quotients, and hypotenuses without precision loss.

## 4. Retired Terms

`tools/spec-check` MUST flag the following terms in normative `spec/` documents outside `spec/decisions/`:

- `is_heavy_frame` — Retired frame-skipping dilation model; replaced by continuous Kinematic Dilation at a fixed 60Hz tick (`DET-04`).
- `Tick Interleaving` — Retired alias for frame skipping under overload.
