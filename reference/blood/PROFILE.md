# Blood Reference Implementation Profile (`reference/blood/`)

This profile maps the Spatial Mesh Arbiter specification onto **Blood** (`https://blood-lang.org/`, `https://github.com/anomalyco/blood`). Where any Blood idiom conflicts with `spec/schemas/**`, `conformance/vectors/**`, or `spec/decisions/**`, the specification wins (`AGENTS.md` §1).

---

## 1. Maturity, Toolchain & CI Policy

- **Pre-Alpha Maturity:** Blood is early pre-alpha with rapid breaking releases and an evolving standard library.
- **Compiler Pinning:** Once installed locally, pin the exact compiler version and git commit hash in `reference/blood/TOOLCHAIN.md`. Do NOT float against unpinned nightly builds.
- **Non-Blocking CI:** Blood CI checks are **informational / non-blocking** and MUST NEVER cause normative `spec/` rules, schemas, or golden conformance vectors to be weakened.
- **Target Profile Order:** Prove pure simulation profiles first—`core-math` → `wire` → `arbiter` (pure `tick()` replay)—before attempting UDP/TCP/WebSocket networking or multi-node `mesh` profiles.

---

## 2. `q32_32` Arithmetic & Software 128-Bit Math (`DET-01`)

- Blood native integers stop at 64 bits (`i64` / `u64`) and **trap on signed/unsigned overflow by default**.
- Implement `SimFixed` as a record wrapping raw `i64` bits (`1.0 == 4294967296`) backed by an explicit software 128-bit module (`i64` / `u64` hi/lo split) for intermediate multiplication, division, integer square root (`isqrt`), and hypotenuse (`hypot`).
- Every operator MUST match `ADR-0001` and `conformance/vectors/fixed_q32_32.json` bit-for-bit:
  - `fx_mul_floor_sat`: exact 128-bit product, arithmetic right-shift by 32 (**floor toward −∞**), clamped to `[i64::MIN, i64::MAX]`.
  - `fx_div_trunc_sat`: explicit `b == 0` sign-saturation (`MAX`/`MIN`/`0`), else 128-bit **truncating division toward 0**, clamped to `[i64::MIN, i64::MAX]`.
  - `fx_to_i32_floor`: arithmetic shift `a >> 32` (**floor toward −∞**), clamped to `[i32::MIN, i32::MAX]`.
  - `fx_add_sat` / `fx_sub_sat`: overflow-checked `i64` bounds **before** adding/subtracting so Blood never traps on saturation edges.
- Bare `f32`/`f64` types are strictly forbidden (`DET-01`).

---

## 3. Data Structures & `game-plugin` Seam (`DET-02`, `BOUND-01`)

| Spec Type (`META.md`) | Blood Representation | Normative Constraints |
| :--- | :--- | :--- |
| `ordered_map<K, V>` | Sorted array-map or B-tree module | Must iterate in strictly ascending key order (`DET-02`). Reject unsorted/duplicate keys on wire decode. |
| `uuid` | Fixed 16-byte array (`[u8; 16]`) | RFC 4122 big-endian network order (`ADR-0004`). |
| `bytes` / `string` | Byte buffer / UTF-8 validated buffer | Enforce schema `max_len` explicitly (`MEM-01`, `NET-04`). |
| `option<T>` / `enum` | Tagged union / discriminated record | Explicit `u8`/`u16` wire discriminants; `0x00`/`0x01` only for `bool` & `option<T>`. |

- **`game-plugin` Seam (`ADR-0003`):** Because Blood lacks Rust-style associated types and `dyn` trait objects, bind game templates (`boids-benchmark`, later `arpg`) using **plain module functions over schema records and opaque byte buffers** matching `spec/engine/game-plugin/interface.md`.

---

## 4. Effect System Superpower (`NO-IO-01`, `DET-03`)

Blood's typed effect system (`needs { ... }` and `fails { ... }`) is used as a **compile-time purity proof**:

- Pure simulation entry points—`recalculate_dilation`, `compute_blend_dilation`, `EventIdempotencyLedger` transitions, and Arbiter `tick()`—MUST declare **zero** `IO`, `Net`, `Fs`, `Clock`, or `Random` effects (empty `needs` clause).
- Let the Blood compiler reject any accidental wall-clock read, OS RNG draw, socket call, or filesystem access inside `tick()` statically (`NO-IO-01`, `DET-03`).
- Wire decoders and bounded validators use explicit `fails { WireError }` signatures to return `MalformedFrame`, `UnsupportedVersion`, or `UnknownMessageType` deterministically (`NET-04`).

---

## 5. Contracts & Refinement Types Warning

- In Blood, `requires` / `ensures` clauses and refinement types are **runtime traps** (`RequiresViolation`), not formal proofs or silent clamps.
- **NEVER** rely on `requires`/`ensures` to sanitize untrusted wire bytes or clamp fixed-point overflow—that would crash the Arbiter instead of saturating or returning `MalformedFrame`.
- Implement explicit saturation (`ADR-0001`) and explicit error-returning validation (`ADR-0004`) in code; use `requires`/`ensures` only for internal post-validation invariants in tests.

---

## 6. Layout, Verification & Stop Rule

- **Layout:** `reference/blood/src/core/`, `reference/blood/src/wire/`, `reference/blood/src/arbiter/`, and `reference/blood/tests/` (using `.blood` source files).
- **Verification:** Run `blood test` on task-specific test files alongside `python3 tools/spec-check/check.py`.
- **Stop Rule:** If a missing stdlib primitive (e.g., SHA-256 or JSON test-vector loading) or a Blood compiler bug blocks progress, **stop** and report a `GAP(...)` or toolchain blocker—never weaken a conformance vector or spec invariant.
