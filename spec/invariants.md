# Engine-Wide Invariants & Normative Notation

Every implementation MUST satisfy every invariant listed here. Task cards reference these IDs explicitly (e.g., `invariants = ["DET-01", "MEM-01"]`).

---

## 1. Determinism (`DET`)

- **`DET-01` (No Floating Point):** `f32` and `f64` MUST NOT appear in authoritative simulation logic, schemas, or wire payloads. All fractional simulation quantities use signed Q32.32 (`q32_32`, stored as two's-complement `i64` where `1.0 == 2^32`). Per-operation rounding and saturation rules are canonical in [`ADR-0001`](decisions/0001-deterministic-fixed-point-math.md).
- **`DET-02` (Ascending Key Order):** Any iteration over authoritative entity, projectile, or event maps that can mutate state or emit messages MUST execute in strictly ascending key order. Unordered hash tables are permitted only for read-only/non-authoritative caches whose iteration order cannot alter outputs.
- **`DET-03` (Explicit Non-Determinism Boundary):** Pure simulation steps MUST NOT read wall clocks, OS entropy, or generate random UUIDs internally. Any randomness, generated IDs, or external timestamps needed inside a tick MUST be passed as recorded inputs so WAL/checkpoint replay is bit-for-bit reproducible.
- **`DET-04` (60Hz Metronome):** Spatial Arbiters always advance `current_tick` monotonically at 60Hz (16,666 µs frame budget). Under overload, Kinematic Dilation slows entity time—the tick rate never drops and frames are never skipped.

## 2. Concurrency & Purity (`NO-IO`)

- **`NO-IO-01` (No Blocking I/O in `tick()`):** The 60Hz simulation loop MUST NEVER block on disk, database, HTTP, or synchronous network calls. Asset fetches and Hard-State event publishing run off-loop via bounded non-blocking channels.
- **`NO-IO-02` (No Shared Mutable Memory):** Actors share no mutable memory across threads. No mutexes or read-write locks may be acquired inside the simulation loop; concurrency is achieved strictly via spatial jurisdiction and message passing.

## 3. Bounded Memory & Fairness (`MEM`)

- **`MEM-01` (Bounded Queues & Ledgers):** Every inbound queue (`external_inbox`, `internal_inbox`, `controller_inbox`, `stale_proposals_buffer`) and every ring bucket in the idempotency ledger MUST enforce a hard configured capacity limit.
- **`MEM-02` (Fail-Closed / No Silent Drops):** Over-capacity non-movement proposals MUST emit an explicit `ActionFailed` rejection (never silent eviction). Over-capacity idempotency ledger inserts MUST fail closed (drop impact application/relay + increment overflow metric) rather than risk double-application.
- **`MEM-03` (Per-Entity Ingress Fairness):** Every external `ActionProposal` MUST pass a per-entity token bucket before entering `external_inbox`. Movement may coalesce to latest-per-actor (newest wins); discrete actions are explicitly rate-limited.

## 4. Network & Authority (`NET`)

- **`NET-01` (Single Terminal Owner):** Every non-movement `event_id` receives exactly one terminal outcome (`DownstreamPayload::ActionAck` or `DownstreamPayload::ActionFailed`), emitted exclusively by the Arbiter owning the proposing `entity_id`. Rejecting buffered pre-promotion proposals with `RejectReason::TopologyChanged` during `AbortSplit`/`AbortMerge` or shadow expiry is a retryable routing-fence redirect, NOT a terminal gameplay mutation failure.
- **`NET-02` (Single Simulator / Fail-Closed Handoffs):** During boundary handoffs (`Prepare -> Ack -> Commit`), the sender remains the sole simulator until `commit_tick` after `Ack`. Uncommitted shadows never simulate and are garbage-collected on expiry or `AbortPendingHandoffs`.
- **`NET-03` (Authenticated Intra-Mesh RUDP & Internal TCP):** Every intra-mesh RUDP packet MUST verify `MeshAuthHeader` (auth epoch, per-sender monotonic nonce, constant-time HMAC-SHA256) prior to queue ingress, and every internal TCP link (`Controller ↔ Arbiter`, `Arbiter ↔ Arbiter` bulk TCP, `Meta ↔ Arbiter`, `Controller ↔ Meta`) MUST authenticate peers via **mTLS 1.3** using cluster-internal CA role-scoped client certificates (`ADR-0006`).
- **`NET-04` (Canonical Wire Framing):** All cross-process binary payloads MUST conform to [`ADR-0004`](decisions/0004-canonical-binary-wire-encoding.md) and [`ADR-0006`](decisions/0006-transport-and-spec-versioning.md). Malformed frames, out-of-order map keys, or invalid boolean/option tags MUST be rejected deterministically.

## 5. Architecture Boundary (`BOUND`)

- **`BOUND-01` (Engine Is Game-Blind):** Engine schemas (`spec/schemas/engine/`) and engine specs (`spec/engine/`) MUST NOT import, name, or assume game-template types (`hp`, `OffensiveStats`, `CombatContext`, `SpellData`, loot, inventory, guilds).
- **`BOUND-02` (One Home Per Fact):** Data shapes live solely in `spec/schemas/`. Behavioral Markdown specs MUST NOT declare `struct`, `enum`, or `trait` blocks.

---

## 6. Normative Pseudocode Notation

Behavioral specs in `spec/engine/` and `spec/protocols/` use this explicit, language-neutral operator notation so rounding and saturation are never ambiguous:

| Operator | Exact Semantics (`ADR-0001`) |
| :--- | :--- |
| `fx_from_i32(n)` | `i64(n) << 32` |
| `fx_to_i32_floor(a)` | `clamp(a >> 32, i32::MIN, i32::MAX)` (arithmetic shift, floor toward −∞) |
| `fx_add_sat(a, b)` | `clamp(i128(a) + i128(b), i64::MIN, i64::MAX)` |
| `fx_sub_sat(a, b)` | `clamp(i128(a) - i128(b), i64::MIN, i64::MAX)` |
| `fx_mul_floor_sat(a, b)` | `clamp((i128(a) * i128(b)) >> 32, i64::MIN, i64::MAX)` |
| `fx_div_trunc_sat(a, b)` | if `b == 0`: sign-saturate (`MAX`/`MIN`/`0`); else `clamp(trunc_div(i128(a) << 32, i128(b)), i64::MIN, i64::MAX)` |
| `fx_clamp(x, lo, hi)` | `min(max(x, lo), hi)` |
| `fx_sqrt_floor(a)` | if `a <= 0`: `0`; else `i64(isqrt(u128(a) << 32))` |
| `fx_hypot_floor(x, y)` | `clamp(isqrt(u128(i128(x)^2 + i128(y)^2)), 0, i64::MAX)` |
| `fx_pow_u8(base, exp)` | repeated `fx_mul_floor_sat` (`exp == 0 -> fx_from_i32(1)`) |
| `fx_cos_rad(theta)` / `fx_sin_rad(theta)` | range-reduced 4-term Q32.32 Taylor cosine/sine (`PI_Q32 = 13493037705`, `kinematics-collision.md` §5) |
| `u64_sub_sat(a, b)` | `if a > b { a - b } else { 0 }` |
