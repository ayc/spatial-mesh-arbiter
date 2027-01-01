# Phase 2A: Reference Implementation Catch-Up (`v1` → `wire v12`)

> **Status: Non-Normative Planning.** Bounded task-card breakdown for migrating `reference/rust/` (7 workspace crates) and `reference/blood/` from `WIRE_PROTOCOL_VERSION = 1` to `wire_protocol_version: 12` (`0.1.0-alpha.12`, ARPG `game_schema_version: 7`). Authoritative shapes and expected bytes remain [`spec/schemas/`](../spec/schemas/) and [`conformance/vectors/`](../conformance/vectors/).

---

## Current Baseline

- `spec/`, `tools/`, and all 16 golden vector files under `conformance/vectors/` are verified at **wire v12 (`0.1.0-alpha.12`)**.
- `reference/rust/crates/mesh-wire/src/framing.rs` sets `WIRE_PROTOCOL_VERSION: u16 = 1` (workspace members: `mesh-core`, `mesh-wire`, `mesh-arbiter`, `mesh-controller`, `mesh-edge`, `mesh-boids`, `swarm-tester`).
- `reference/rust/crates/mesh-arbiter/src/plugin.rs` still exposes the legacy 9-callback `GamePlugin` trait (`filter_ext_for_observer -> Vec<u8>`, no Option A2 hooks, no `instance_id` / `DynamicObstacle` / `despawn_projectiles`).
- `reference/blood/src/wire/codec.blood` sets `WIRE_PROTOCOL_VERSION: u16 = 1`; the `blood` CLI is not installed locally ([`reference/blood/TOOLCHAIN.md`](../reference/blood/TOOLCHAIN.md)).
- [`.github/workflows/spec-ci.yml`](../.github/workflows/spec-ci.yml) currently runs only Python spec/oracle/simulator jobs (no `cargo test` job yet).

---

## Rust Task Cards (`reference/rust/` — 7 Crates)

Execute in dependency order. Each card must preserve `DET-01` (zero `f32`/`f64`, Clippy-enforced), `DET-02` (ascending key iteration), `NO-IO-01` (pure `tick()`), and `BOUND-01` (game-blind engine crates).

| Card | Crates | Scope | Depends On | Key Verify Target |
| :--- | :--- | :--- | :--- | :--- |
| **RUST-V12-01** | `mesh-core` | Verify/align `q32_32` saturation & rounding (`ADR-0001`), geometry sweeps (including Box slab / Cone / LOS with `instance_id` filter contract), KiDi curves & boundary blend, and Boids steering | — | `fixed_q32_32.json`, `dilation_curve.json`, `collision_geometry.json`, `boids_steering.json` |
| **RUST-V12-02** | `mesh-wire` | Bump `WIRE_PROTOCOL_VERSION` `1 -> 12` (reject `<= 11`); align canonical LE codec, 63-byte RUDP `MeshAuthHeader` + constant-time HMAC-SHA256 (`ADR-0006`), `instance_id: u32` across entity/ghost/projectile/zone/global-event/spawn/delta types, `DynamicObstacle` & `SpawnObstacleDirective` (`MAX_DYNAMIC_OBSTACLES_PER_ARBITER = 64`), `DynamicObstacleDelta`, `SpawnEntityDirective` (`npc_tier`, `move_speed`, `weight`, `group_tag`, `instance_id`), `ActionOutcome.despawn_projectiles`/`spawn_obstacles`/`remove_obstacles`, split/merge snapshot & WAL obstacle fields, `DataEpochManifest` / `retained_data_epochs` (`max_len: 4`), and `fenced_arbiter_ids` | `RUST-V12-01` | `wire_frames/pilot_frames.json`, `wire_frames/engine_frames.json`, `rudp_window.json`, `WIRE_LAYOUT_DIGESTS.json` `engine["12"]` |
| **RUST-V12-03** | `mesh-arbiter` | Align `GamePlugin` with [`game-plugin/interface.md`](../spec/engine/game-plugin/interface.md) (14 base callbacks + 2 Option A2 hooks): `filter_ext_for_observer -> Option<Vec<u8>>` (`P-52` stealth despawn & `P2pPeerList` omission), `resolve_tick_actions` (Step 5 batched pre-kinematic hook), `resolve_post_hit_reactions` (Step 8b post-hit hook), `entity_retained_data_epochs` / `can_repin_data_epoch`, `instance_id` filtering (`P-56`), `SpawnEntityDirective` bit-63 auto-allocation (`entity_id == 0`, `P-32`) + `despawn_projectiles`, `DynamicObstacle` union into `static_grid`, Step 6b TTL decrement & fail-closed cap `64` (`P-08`), `EventDedupeRing`, and Step-0/Step-11 fail-stop lease gates (`ADR-0007`) | `RUST-V12-02` | `idempotency_ledger.json`, `movement_drain_ordering.json`, `metronome_slew.json`, `token_bucket.json`, `ghost_classification.json`, `protocol_handoff.json`, `protocol_split_merge.json` |
| **RUST-V12-04** | `mesh-edge` | Align WS/RUDP framing with `WIRE_PROTOCOL_VERSION = 12`, `filter_ext_for_observer -> None` → `EntityDespawn` & `P2pPeerList` omission, `instance_id` interest filtering, `data_epoch` alignment/rejection | `RUST-V12-02`, `RUST-V12-03` | `cargo test -p mesh-edge` |
| **RUST-V12-05** | `mesh-controller` | Align split/merge snapshot & WAL obstacle fields (`T2-08`), `GlobalEventRequest` / `GlobalEventEnvelope` `instance_id`, `PrepareDataEpoch` / `FetchDataEpochManifest` / `EpochRetentionFull` (`MAX_RETAINED_DATA_EPOCHS = 4`), `fenced_arbiter_ids`, and fail-stop monotonic `arbiter_id` registration | `RUST-V12-02`, `RUST-V12-03` | `cargo test -p mesh-controller` |
| **RUST-V12-06** | `mesh-boids` | Update `BoidsGame` implementation to the v12 `GamePlugin` trait (Option A2 delegation, `Option<Vec<u8>>` observer filter, `instance_id: 0`, `entity_retained_data_epochs` / `can_repin_data_epoch`) | `RUST-V12-03` | `boids_steering.json`, `cargo test -p mesh-boids` |
| **RUST-V12-07** | `swarm-tester` | Update mini-mesh harness to wire v12, add `/test-control` hooks per [`conformance/scenarios/README.md`](../conformance/scenarios/README.md), verify Scenarios A–T (excluding ARPG-only I/J/O until ARPG harness lands) | `RUST-V12-04`, `RUST-V12-05`, `RUST-V12-06` | `cargo test -p swarm-tester` |
| **RUST-V12-08** | ARPG vector test harness (`mesh-arpg` or test fixture under `reference/rust/`) | Implement canonical `game_schema_version: 7` codec & 13-step [`combat-pipeline.md`](../spec/templates/arpg/rules/combat-pipeline.md) verification including **barrier-before-resistance** (`barrier_hp` drained pre-resistance in Step 7, `A-14`), wide `i128` HP scaling, Phase 1 `is_critical_strike`, `TrueDamage` leech exclusion, `MAX_PROC_DEPTH = 1`, and `MAX_PROCS_PER_ENTITY_PER_TICK = 4` | `RUST-V12-02` | `arpg_combat_math.json`, `wire_frames/arpg_frames.json` |
| **RUST-V12-09** | `.github/workflows/spec-ci.yml` | Add blocking CI job running `cargo fmt --check`, `cargo clippy --workspace --all-targets -- -D warnings` (enforcing `f32`/`f64` ban), and `cargo test --workspace` once `RUST-V12-01`–`08` are green | `RUST-V12-01`–`08` | GitHub Actions green on push/PR |

---

## Blood Task Cards (`reference/blood/` — Informational / Non-Blocking)

Per [`reference/blood/PROFILE.md`](../reference/blood/PROFILE.md) and [`reference/blood/TOOLCHAIN.md`](../reference/blood/TOOLCHAIN.md), Blood stays **non-blocking** until a pinned `anomalyco/blood` compiler is installed locally. Do not delete open task cards under `reference/blood/tasks/` until `blood check` and `blood test` pass.

| Card | Files | Scope | Depends On |
| :--- | :--- | :--- | :--- |
| **BLOOD-V12-01** | `TOOLCHAIN.md` | Install and pin exact `anomalyco/blood` release version + commit hash; run existing `CORE-01` & `WIRE-01` tests and record any compiler/stdlib gaps | Local Blood toolchain |
| **BLOOD-V12-02** | `src/core/{int128,fixed_math,dilation}.blood` | Verify bit-exact parity with `fixed_q32_32.json` & `dilation_curve.json`; confirm empty `needs` (zero IO/Clock/Random effects) | `BLOOD-V12-01` |
| **BLOOD-V12-03** | `src/wire/{codec,rudp_auth}.blood` | Bump `WIRE_PROTOCOL_VERSION` `1 -> 12`; align `GhostUpdate` (`instance_id: u32`, `game_ext_summary`) and 63-byte RUDP HMAC header with `wire_frames/pilot_frames.json` (v12) and `engine_frames.json` | `BLOOD-V12-02` |
| **BLOOD-V12-04** | `src/arbiter/{ledger,tick}.blood` | Align pure `tick()` replay and `EventIdempotencyLedger` with v12 Option A2 signatures (plain module functions, no trait objects) and `Option` observer filter (`P-52`) | `BLOOD-V12-03` |

---

## Golden Vector Coverage Checklist (All 16 Files)

| # | Conformance Vector File | Target Card |
| ---: | :--- | :--- |
| 1 | `conformance/vectors/fixed_q32_32.json` | `RUST-V12-01`, `BLOOD-V12-02` |
| 2 | `conformance/vectors/dilation_curve.json` | `RUST-V12-01`, `BLOOD-V12-02` |
| 3 | `conformance/vectors/collision_geometry.json` | `RUST-V12-01` |
| 4 | `conformance/vectors/boids_steering.json` | `RUST-V12-01`, `RUST-V12-06` |
| 5 | `conformance/vectors/wire_frames/pilot_frames.json` | `RUST-V12-02`, `BLOOD-V12-03` |
| 6 | `conformance/vectors/wire_frames/engine_frames.json` | `RUST-V12-02`, `BLOOD-V12-03` |
| 7 | `conformance/vectors/wire_frames/arpg_frames.json` | `RUST-V12-08` |
| 8 | `conformance/vectors/rudp_window.json` | `RUST-V12-02` |
| 9 | `conformance/vectors/idempotency_ledger.json` | `RUST-V12-03`, `BLOOD-V12-04` |
| 10 | `conformance/vectors/movement_drain_ordering.json` | `RUST-V12-03` |
| 11 | `conformance/vectors/metronome_slew.json` | `RUST-V12-03` |
| 12 | `conformance/vectors/token_bucket.json` | `RUST-V12-03` |
| 13 | `conformance/vectors/ghost_classification.json` | `RUST-V12-03` |
| 14 | `conformance/vectors/protocol_handoff.json` | `RUST-V12-03` |
| 15 | `conformance/vectors/protocol_split_merge.json` | `RUST-V12-03`, `RUST-V12-05` |
| 16 | `conformance/vectors/arpg_combat_math.json` | `RUST-V12-08` |

---

## Global Verification Gate (Per Card)

Every PR executing a card above runs:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 tools/spec-check/check.py
PYTHONDONTWRITEBYTECODE=1 python3 tools/spec-oracle/oracle.py verify
# Once Rust crate cards are updated:
(cd reference/rust && cargo clippy --workspace --all-targets -- -D warnings && cargo test --workspace)
```
