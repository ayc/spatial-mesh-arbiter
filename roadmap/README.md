# Phase 2 Roadmap

> **Status: Non-Normative Planning.** This directory tracks Phase 2 execution planning, open design work, and task breakdowns. It grants zero normative authority. If anything here disagrees with `spec/`, `conformance/`, or `AGENTS.md`, the authoritative sources win per [`AGENTS.md`](../AGENTS.md) §1:
>
> 1. `spec/schemas/**/*.yaml` (+ `ai_node.proto`, `sql/*.sql`)
> 2. `conformance/vectors/**`
> 3. `spec/decisions/0001`–`0008`
> 4. `spec/{engine,protocols,templates,ops}/**`
> 5. `spec/gaps/**` (open questions only; never implement from a gap file)

## Baseline (Phase 1 Closed on `spec-v2-salvage`)

- **Spec version:** `0.1.0-alpha.12` ([`spec/VERSION`](../spec/VERSION))
- **Engine wire protocol:** `12` ([`spec/schemas/WIRE_LAYOUT_DIGESTS.json`](../spec/schemas/WIRE_LAYOUT_DIGESTS.json) `engine["12"]`)
- **ARPG template schema:** `7` ([`spec/schemas/WIRE_LAYOUT_DIGESTS.json`](../spec/schemas/WIRE_LAYOUT_DIGESTS.json) `games.arpg["7"]`)
- **Engine seam & primitives locked:** [`ADR-0008`](../spec/decisions/0008-compiler-seam-and-primitive-contract.md) bakes in `P-32` (transient bit-63 entity spawns + `despawn_projectiles`), `P-52` (`filter_ext_for_observer -> option<bytes>`), `P-56` (stateless `instance_id: u32`), `P-08` (`DynamicObstacle`, cap `64`), and Option A2 batched/post-hit hooks (`resolve_tick_actions`, `resolve_post_hit_reactions`).
- **Verified in CI:** `tools/spec-check/check.py`, `tools/spec-oracle/oracle.py verify` (16 golden vector files), `tools/spec-oracle/test_mutants.py`, and `tools/spec-oracle/sim_composition.py` ([`.github/workflows/spec-ci.yml`](../.github/workflows/spec-ci.yml)).
- **Current lag:** Both `reference/rust/` and `reference/blood/` remain Phase 3/4 **v1** reference slices (`WIRE_PROTOCOL_VERSION = 1`).

---

## Ordered Phase 2 Tracks

Tracks are ordered so reference runtimes match the frozen wire v12 contract before executing compiled Ability DSL / IR artifacts and multi-node hot-swap scenarios.

| Track | Scope | Primary Doc | Depends On |
| :--- | :--- | :--- | :--- |
| **Track 2A** | Reference Implementation Catch-Up (`reference/rust/` & `reference/blood/` `v1` → `wire v12`) | [`phase-2-reference-v12-catchup.md`](phase-2-reference-v12-catchup.md) | Phase 1 (`spec-v2-salvage`, wire v12) |
| **Track 2B** | Language-Agnostic Ability DSL / IR & Deterministic VM Vertical Slice | [`phase-2-ability-dsl-challenges.md`](phase-2-ability-dsl-challenges.md) | Track 2A (`mesh-core`, `mesh-wire`, `mesh-arbiter` at v12) |
| **Track 2C** | Live `data_epoch` Hot-Swap & Multi-Arbiter Integration Scenarios | [`../conformance/scenarios/README.md`](../conformance/scenarios/README.md), [`../spec/protocols/data-epoch-rollout.md`](../spec/protocols/data-epoch-rollout.md) | Tracks 2A & 2B |

---

## Track Details & Exit Criteria

### Track 2A — Reference Implementation Catch-Up (`v1` → `wire v12`)

Migrate all 7 crates in `reference/rust/` and the `reference/blood/` pure slices from `WIRE_PROTOCOL_VERSION = 1` to `wire_protocol_version: 12` (`0.1.0-alpha.12`) using bounded task cards in [`phase-2-reference-v12-catchup.md`](phase-2-reference-v12-catchup.md).

**Exit criteria:**
- `WIRE_PROTOCOL_VERSION = 12` across `reference/rust/` and `reference/blood/` (`v11` and older rejected deterministically).
- All 16 golden conformance vector files under `conformance/vectors/` pass in Rust (including `arpg_combat_math.json` barrier-before-resistance and `wire_frames/{engine,pilot,arpg}_frames.json`).
- `mesh-arbiter` implements `instance_id: u32`, `DynamicObstacle` (cap `64`), `SpawnEntityDirective` bit-63 IDs + `despawn_projectiles`, `filter_ext_for_observer -> Option<Vec<u8>>`, and Option A2 hooks (`resolve_tick_actions`, `resolve_post_hit_reactions`).
- `cargo test` and `cargo clippy -- -D warnings` (with `f32`/`f64` banned per [`reference/rust/PROFILE.md`](../reference/rust/PROFILE.md)) run as blocking CI checks in [`.github/workflows/spec-ci.yml`](../.github/workflows/spec-ci.yml); `reference/blood/` remains non-blocking informational CI per [`reference/blood/PROFILE.md`](../reference/blood/PROFILE.md).
- `PYTHONDONTWRITEBYTECODE=1 python3 tools/spec-check/check.py` passes.

### Track 2B — Language-Agnostic Ability DSL / IR & Deterministic VM Vertical Slice

Resolve the remaining open design challenges (§1, §2, §5, §8, §9 in [`phase-2-ability-dsl-challenges.md`](phase-2-ability-dsl-challenges.md)) without turning YAML into a Turing-complete scripting language.

**Exit criteria:**
- Frozen 3-layer authoring pipeline: Markdown prose → reviewable, bounded Ability IR → canonical binary Game Image executed by a small deterministic VM plugged into `GamePlugin` ([`spec/engine/game-plugin/interface.md`](../spec/engine/game-plugin/interface.md)).
- Prose-to-IR workflow explicitly separates designer-provided facts, inferred defaults, and fail-closed open questions, producing plain-English readbacks and generated tests.
- Bounded aggregate reaction enforcement implemented with static `MAX_REACTION_DEPTH`, deterministic per-tick gas counter (never wall-clock), and deterministic `ActionOutcome` overflow policy.
- Vertical slice of 10 sketches (`SK-09`, `SK-29`, `SK-71`, `SK-04`, `SK-03`, `SK-105`, `SK-58`, `SK-77`, `SK-120`, and `SK-122` Stage-2 counterspell intercept) lowered to the IR, executed through the VM, and pinned by byte-exact golden trace vectors.
- Portability verified against at least two runtime implementations (Rust, and Blood once a pinned toolchain is installed per [`reference/blood/TOOLCHAIN.md`](../reference/blood/TOOLCHAIN.md)) matching the golden trace vectors with zero float usage (`DET-01`) and zero tick-path I/O (`NO-IO-01`).

### Track 2C — Live `data_epoch` Hot-Swap & Multi-Arbiter Integration Scenarios

Exercise compiled Game Image delivery, pinning, handoff safety, and cross-node ability execution end-to-end across a multi-Arbiter mini-mesh (`conformance/scenarios/`).

**Exit criteria:**
- Automated integration scenarios covering live `PrepareDataEpoch` off-tick fetch (3 retries: `100 ms` / `500 ms` / `2000 ms`), SHA-256 verification, lock-free SPSC Step-0 swap, and fail-closed `DataEpochLoadFailed` fallback ([`spec/protocols/data-epoch-rollout.md`](../spec/protocols/data-epoch-rollout.md)).
- In-flight epoch pinning & `MAX_RETAINED_DATA_EPOCHS = 4` tests: existing projectiles/zones/entities keep their originating `data_epoch`, idle entities re-pin via `entity_retained_data_epochs` / `can_repin_data_epoch`, and a 5th active epoch rejects with `EpochRetentionFull`.
- Cross-Arbiter ability scenarios verifying `OpaqueRelay` idempotency, `instance_id` pocket-arena transitions, `DynamicObstacleDelta` border sync, `filter_ext_for_observer -> None` stealth despawn, and mid-handoff `SK-71` / `SK-04` lifecycle behavior across `swarm-tester`.
- Existing Scenarios A–T ([`conformance/scenarios/scenarios_a_to_t.json`](../conformance/scenarios/scenarios_a_to_t.json)) stay green with zero regressions.
