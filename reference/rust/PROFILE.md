# Rust Reference Implementation Profile (`reference/rust/`)

This profile maps the language-agnostic Spatial Mesh Arbiter specification onto idiomatic Rust while preserving bit-for-bit conformance with `conformance/vectors/**`. If any rule here conflicts with `spec/schemas/**` or `spec/decisions/**`, the specification wins (`AGENTS.md` §1).

---

## 1. Local Toolchain & Workspace

- **Toolchain:** Install via `rustup` and pin `stable` in `reference/rust/rust-toolchain.toml`. Do NOT use Homebrew LLVM/Rust packages with broken `z3` dynamic links.
- **Workspace Layout:** Cargo workspace at `reference/rust/Cargo.toml` with crates:
  - `crates/mesh-core` (`core-math`: `SimFixed`, geometry, KiDi)
  - `crates/mesh-wire` (`wire`: canonical LE codec, `ADR-0004` envelope, 63-byte RUDP auth)
  - `crates/mesh-arbiter` (`arbiter`: pure 60Hz `SpatialActor`, `EntityStore`, `EventIdempotencyLedger`)
  - `crates/mesh-plugin` (`GamePlugin` trait + `NullGame` / `BoidsGame` test fixtures)
  - `crates/mesh-edge`, `crates/mesh-controller`, `crates/mesh-arpg` (higher profiles)
- **Float Ban (`DET-01`):** Configure `reference/rust/clippy.toml` with `disallowed-types = ["f32", "f64"]` across all simulation, schema, and wire crates, enforced with `cargo clippy -- -D warnings`.

---

## 2. Spec-to-Rust Primitive Mapping

| Spec Type (`META.md`) | Rust Representation | Normative Constraints |
| :--- | :--- | :--- |
| `q32_32` | `SimFixed(pub i64)` (or wrapping `fixed::types::I32F32`) | Operators MUST enforce `ADR-0001` saturation & rounding (`fx_mul_floor_sat`, `fx_div_trunc_sat`, `fx_to_i32_floor`, `fx_sqrt_floor`, `fx_hypot_floor`, `fx_pow_u8`, `fx_parse_decimal`). Never use bare wrapping/panicking `i64` arithmetic. |
| `ordered_map<K, V>` | `std::collections::BTreeMap<K, V>` wrapped in `EntityStore<T>` | Mandatory for all authoritative collections (`DET-02`). `hashbrown::HashMap` is permitted ONLY for non-authoritative read-only caches (e.g., Ghost lookup) whose iteration order cannot alter outputs. |
| `uuid` | `uuid::Uuid` (`[u8; 16]`) | Always serialized as 16 raw RFC 4122 big-endian bytes (`ADR-0004`). |
| `bytes` / `string` | `Vec<u8>` / `String` | Enforce `max_len` bounds on ingress & decode (`MEM-01`, `NET-04`). |
| `vec<T>` / `array<T, N>` | `Vec<T>` (or `arrayvec::ArrayVec<T, N>`) / `[T; N]` | Enforce `max_len` on `vec<T>`; no length prefix on `array<T, N>`. |
| `option<T>` | `Option<T>` | Wire tag MUST be `0x00` or `0x01`; any other tag returns `MalformedFrame`. |

---

## 3. `game-plugin` Boundary (`ADR-0003`)

- Normative engine specs define the plugin seam as plain functions over records and opaque `bytes` (`spec/engine/game-plugin/interface.md`).
- As an implementation optimization, the Rust reference MAY monomorphize `SpatialActor<G: GamePlugin>` over a single `GamePlugin` trait (paired with `NullGame` and `BoidsGame` test fixtures), provided every callback strictly obeys the pure-vs-effectful contract in `spec/engine/game-plugin/interface.md`.
- Game-specific structs (`EntityExt`, `CombatContext`, `SpellData`) MUST live strictly in game crates (`mesh-arpg`, `mesh-boids`) and cross engine crates only as versioned opaque `Vec<u8>` (`BOUND-01`).

---

## 4. Canonical Wire & Intra-Mesh RUDP (`ADR-0004`, `ADR-0006`)

- **Canonical Codec:** Implement an explicit little-endian encoder/decoder (hand-written or generated from `spec/schemas/**/*.yaml`) in `mesh-wire`.
  - **NO `bincode`** on cross-process wire frames or Event Bus payloads (`bincode` is permitted ONLY for private process-local state).
  - Reject trailing bytes, truncated inputs, non-`0x00`/`0x01` `bool`/`option` tags, unknown enum discriminants, invalid UTF-8, `max_len` overflows, and unsorted/duplicate `ordered_map` keys with `MalformedFrame`.
- **Intra-Mesh RUDP:** Do **NOT** use `renet` on cross-language wire frames. Use raw `tokio::net::UdpSocket` framing the canonical 63-byte `MeshAuthHeader` (`ADR-0006`) + `hmac`/`sha2` constant-time `HMAC-SHA256` verification before any packet enters an inbound queue or retransmission buffer (`NET-03`).

---

## 5. Concurrency Purity & Approved Crates (`NO-IO-01`, `NO-IO-02`)

- **Arbiter Runtime:** Run each `SpatialActor` on a dedicated single-threaded `tokio` `current_thread` runtime (`NO-IO-01`). `std::sync::Mutex` and `std::sync::RwLock` MUST NOT be acquired inside `tick()`. Off-loop tasks (Redpanda publishing, asset HTTP fetches) communicate via bounded non-blocking `tokio::sync::mpsc` channels (`MEM-01`).
- **Approved Crates:**
  - Core & Spatial: `fixed` (optional internal), `rstar`, `arrayvec`, `hashbrown` (non-authoritative caches only), `uuid`
  - Async & Transport: `tokio`, `tokio-tungstenite` (`TCP_NODELAY=true`), `tokio-util`
  - Crypto & Bus: `hmac`, `sha2`, `rdkafka` (Redpanda Event Bus)
  - Test/Harness Only: `serde_json` (conformance vector loader only — NEVER in wire protocol)

---

## 6. Conformance Profile Targets

Implement and certify profiles strictly in incremental order against `conformance/vectors/**` and `conformance/scenarios/**`:

1. `core-math` — `SimFixed`, `CollisionGeometry`, KiDi curves & boundary blend
2. `wire` — Canonical LE codec, `ADR-0004` envelope, 63-byte RUDP HMAC, malformed rejection
3. `arbiter` — Bounded queues, `EventIdempotencyLedger`, movement drain order, pure 60Hz `tick()` replay
4. `edge` — Binary WS lanes (64 KiB cap), `ClientMovementInput` prediction/rollback, routing
5. `controller` — R-Tree splits/merges, 60Hz `SyncHeartbeat`, warm pool, crash abort (`ADR-0005`)
6. `mesh` — Multi-node end-to-end Scenarios A–T via `boids-benchmark` (plus local test-control hooks for P/Q/R)
7. `arpg` — Full MMO-ARPG template (`EntityExt`, combat math, abilities, Meta services)
