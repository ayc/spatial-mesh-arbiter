# Phase 2: Ability DSL / IR Design Challenges & Status

> **Status: Non-Normative Planning.** This document tracks the 9 feasibility challenges originally raised in `ability-dsl-design-challenges.md` (exploratory working note on the `t3-46d239f0` worktree) against the locked Phase 1 baseline (`spec-v2-salvage`, `wire_protocol_version: 12`, `game_schema_versions.arpg: 7`). Normative authority stays exclusively with [`spec/`](../spec/) and [`conformance/`](../conformance/) per [`AGENTS.md`](../AGENTS.md) §1.

> **Central Feasibility Question:** *Can a portable, bounded ability model express the creative range the game needs while respecting the MMO engine's authority, determinism, and runtime constraints?*

---

## Status Summary Matrix

| Section | Challenge | Status | Phase 1 Resolution / Phase 2 Work Item |
| :--- | :--- | :--- | :--- |
| **§1** | Expressiveness vs. a maintainable language | **Open — Phase 2 (Track 2B)** | 3-layer pipeline: Markdown → reviewable bounded IR → canonical binary Game Image + tiny deterministic VM |
| **§2** | Turning prose into precise behavior | **Open — Phase 2 (Track 2B)** | Fact / default / fail-closed-question extraction + plain-English readback + generated test cases |
| **§3** | Defining the simulation/game seam | **Closed by Phase 1 (`spec-v2-salvage`, wire v12)** | [`ADR-0008`](../spec/decisions/0008-compiler-seam-and-primitive-contract.md), [`game-plugin/interface.md`](../spec/engine/game-plugin/interface.md) |
| **§4** | MMO authority, timing, and state transitions | **Closed by Phase 1 (`spec-v2-salvage`, wire v12)** | [`tick-loop.md`](../spec/engine/spatial-arbiter/tick-loop.md), [`entity-handoff.md`](../spec/protocols/entity-handoff.md), [`projectile-handoff.md`](../spec/protocols/projectile-handoff.md), [`ADR-0005`](../spec/decisions/0005-v1-arbiter-crash-model.md), [`ADR-0007`](../spec/decisions/0007-v1-composition-simplifications.md) |
| **§5** | Lifecycle, composition, and bounded work | **Partially Closed (Phase 1 caps) / Open — Phase 2 (Track 2B)** | Aggregate reactive fan-out: static `MAX_REACTION_DEPTH`, deterministic per-tick gas counter, deterministic `ActionOutcome` overflow policy |
| **§6** | Determinism and validation | **Closed for engine; Open for DSL/VM checks (Track 2B)** | Engine `q32_32` / replay / ordering closed by [`ADR-0001`](../spec/decisions/0001-deterministic-fixed-point-math.md), [`invariants.md`](../spec/invariants.md); DSL/IR semantic verifier is Track 2B |
| **§7** | Live publication and compatibility | **Closed by Phase 1 (`spec-v2-salvage`, wire v12)** | [`data-epoch-rollout.md`](../spec/protocols/data-epoch-rollout.md), [`data-epoch.md`](../spec/engine/mesh-controller/data-epoch.md), [`deployment-and-orchestration.md`](../spec/ops/deployment-and-orchestration.md) |
| **§8** | Portability and implementation choice | **Open — Phase 2 (Track 2B)** | No embedded Lua required; verify language-neutral VM parity across Rust and Blood |
| **§9** | Evidence of feasibility | **Open — Phase 2 (Track 2B/2C)** | 10-sketch vertical slice lowered to IR, executed by VM, pinned by golden trace vectors |

---

## Closed by Phase 1 (`spec-v2-salvage`, wire v12)

Legacy references in the exploratory note pointed to retired `docs-core/01-*` and `docs-core/04-*` contracts (wall-clock timeouts, string IDs, `1000`-scale ints, `StageOutcome`, `DeferredEvent`, and `04-3` post-cutover write compensation). [`ADR-0008`](../spec/decisions/0008-compiler-seam-and-primitive-contract.md) permanently supersedes and deletes those clauses.

### §3 — Defining the Simulation/Game Seam (**Closed by Phase 1**)

- **Single authoritative seam:** [`spec/engine/game-plugin/interface.md`](../spec/engine/game-plugin/interface.md) defines 14 base callbacks plus 2 Option A2 hooks (`resolve_tick_actions` at Step 5 and `resolve_post_hit_reactions` at Step 8b) using plain functions, schema records, and opaque `bytes` (`BOUND-01`). No trait objects or associated types are required.
- **Declarative outcomes:** Callbacks return bounded [`ActionOutcome`](../spec/schemas/engine/entity_core.yaml) values (13 bounded collections + `rejection`), replacing legacy `StageOutcome` / `DeferredEvent`.
- **Primitive ownership resolved (`P-01`–`P-66`):** [`ADR-0008`](../spec/decisions/0008-compiler-seam-and-primitive-contract.md) §3 maps every primitive and compiler ADR (`adr/compiler/ADR-0001`–`0007`) to either the engine or the game layer:
  - Baked into engine wire v12: `P-32` (`SpawnEntityDirective` bit-63 transient IDs + `despawn_projectiles`), `P-52` (`filter_ext_for_observer -> option<bytes>`), `P-56` (stateless `instance_id: u32` isolation), and `P-08` (`DynamicObstacle`, `MAX_DYNAMIC_OBSTACLES_PER_ARBITER = 64`, `DynamicObstacleDelta`).
  - Owned by game layer / VM: persistent relationships (`P-34`, e.g., tethers), carried-target rosters (`P-58`), respawn anchors (`SK-89`), combat math (`P-15`–`P-25`), status/CC rules, and control routing (`P-29`–`P-30`).
- **Deleted legacy clauses:** Kernel `ControlOverride` / `InputMultiplexConfig`, secondary `instance_r_tree` / Split pinning for `P-56`, `P-53` pinning/durable crash recovery, and `P-58` atomic grouped handoff blobs ([`ADR-0008`](../spec/decisions/0008-compiler-seam-and-primitive-contract.md) §4).

### §4 — MMO Authority, Timing, and State Transitions (**Closed by Phase 1**)

- **Single authority without cross-node hit transactions:** Entities are owned by one Arbiter at a time; cross-boundary interactions emit authenticated `OpaqueRelay` frames over RUDP (`NET-03`) deduplicated by `(event_id, target_id, impact_tick)` in [`EventIdempotencyLedger`](../spec/engine/spatial-arbiter/idempotency-ledger.md).
- **Handoff safety & fail-closed commit:** Sender stays sole simulator until `commit_tick` after `Ack` (`NET-02`) with `Prepare -> Ack -> Commit`, `completed_handoffs` caching (`COMPLETED_HANDOFF_CACHE_TTL_TICKS = 1200`), and `PreFreeze` outbound settlement ([`entity-handoff.md`](../spec/protocols/entity-handoff.md), [`projectile-handoff.md`](../spec/protocols/projectile-handoff.md), [`split.md`](../spec/protocols/split.md), [`merge.md`](../spec/protocols/merge.md)).
- **Crash, lease, and durability model:** Fail-stop lease expiry without readmission, monotonic never-reused IDs, fixed per-stack Event Bus topics (`sma.stack.{stack_id}.*`), broker end-offset crash drain barriers, and total-loss transient state on crash ([`ADR-0002`](../spec/decisions/0002-event-bus-redpanda.md), [`ADR-0005`](../spec/decisions/0005-v1-arbiter-crash-model.md), [`ADR-0007`](../spec/decisions/0007-v1-composition-simplifications.md), [`arbiter-crash.md`](../spec/protocols/arbiter-crash.md)). Durable item/economy transactions remain off-tick in Meta services (`HardEventRecord` / `GameMetaCommand`).
- **Commit-tick & ordering guards:** Pure 60Hz tick pipeline Steps 0–11 ([`tick-loop.md`](../spec/engine/spatial-arbiter/tick-loop.md)) prevent double-simulation (`current_tick <= last_simulated_tick`) and drain relays before Step 5 proposals (`DET-02`).

### §6 — Engine Determinism & `q32_32` (**Closed by Phase 1 for Engine; DSL/VM Verifier Open**)

- **Fixed-point arithmetic (`DET-01`):** Zero `f32`/`f64` in schemas, wire frames, or simulation. All quantities use saturating `q32_32` (`i64` raw bits) with canonical rounding/saturation operators in [`ADR-0001`](../spec/decisions/0001-deterministic-fixed-point-math.md) and [`invariants.md`](../spec/invariants.md) §6.
- **Canonical encoding & version digests (`NET-04`):** Little-endian framing, sorted unique `ordered_map` keys, strict `bool`/`option` tags, `max_len` bounds, and frozen layout digests ([`ADR-0004`](../spec/decisions/0004-canonical-binary-wire-encoding.md), [`ADR-0006`](../spec/decisions/0006-transport-and-spec-versioning.md), [`WIRE_LAYOUT_DIGESTS.json`](../spec/schemas/WIRE_LAYOUT_DIGESTS.json)).
- **Explicit non-determinism boundary (`DET-03`, `NO-IO-01`, `NO-IO-02`):** Pure `tick()` reads zero wall clocks, ambient RNG, locks, or blocking I/O. Event/impact IDs and combat rolls derive deterministically from SHA-256 domain tags ([`game-plugin/interface.md`](../spec/engine/game-plugin/interface.md) §2.1, [`combat-pipeline.md`](../spec/templates/arpg/rules/combat-pipeline.md) §1).
- **Still open in Phase 2 (Track 2B):** Compiler-side static verification of Ability IR types, references, primitive capabilities, bounds, and designer-intent match (see §1, §2, §5, §9 below).

### §7 — Live Publication and In-Flight Compatibility (**Closed by Phase 1**)

- **Off-tick fetch & atomic swap:** `ControllerCommand::PrepareDataEpoch` carries `DataEpochManifest { new_epoch, asset_uri, sha256 }` ([`envelopes.yaml`](../spec/schemas/engine/envelopes.yaml)). Arbiters fetch off-tick with 3 retries (`100 ms`, `500 ms`, `2000 ms`), verify SHA-256 + schema/fixed-point parse bounds, and swap atomically at Step 0 via a lock-free SPSC queue (cap `2`) — failing closed with `DataEpochLoadFailed` on error ([`data-epoch-rollout.md`](../spec/protocols/data-epoch-rollout.md), [`data-epoch.md`](../spec/engine/mesh-controller/data-epoch.md)).
- **In-flight pinning & retention cap:** Entities (`pinned_data_epoch`), projectiles, zones, and `GlobalEventEnvelope`s carry `data_epoch: u32`. Arbiters retain up to `MAX_RETAINED_DATA_EPOCHS = 4` active old epochs, opportunistically re-pin idle entities via `entity_retained_data_epochs` / `can_repin_data_epoch` without inspecting opaque `game_ext`, reject a 5th active epoch with `EpochRetentionFull`, and fetch missing historical bundles on demand (`FetchDataEpochManifest`).
- **Stale/future proposal handling:** Older discrete proposals fail closed with `ActionFailed(DataEpochMismatch)`; future proposals buffer up to `MAX_EVENT_AGE_TICKS` (60 ticks). Engine binary upgrades use Blue/Green stack replacement ([`deployment-and-orchestration.md`](../spec/ops/deployment-and-orchestration.md)).
- **Remaining product/content question (Track 2C):** Policy for *changing* an existing ability vs. *adding* a new ability in a higher `data_epoch` (opt-in compatibility mode vs. default fail-closed `DataEpochMismatch`) is exercised in Track 2C integration tests.

---

## Open Phase 2 Work Items (Tracks 2B & 2C)

### §1 — Bounded IR vs. the Turing-Complete YAML Trap (**Open — Track 2B**)

**Problem:** Putting arbitrary conditions, loops, mutable locals, and general control flow into YAML creates a general-purpose programming language with worse tooling and no termination guarantees. Conversely, exposing all 66 primitives (`P-01`–`P-66`, [`ability-primitives/README.md`](../docs-game-compiler/ability-primitives/README.md)) as flat commands does not define composition or keep the surface small.

**Phase 2 direction — 3-layer compilation pipeline:**
1. **Layer 1 (Authoring prose):** Designers write structured Markdown ability specs outside the simulation (no engine code, no packet framing, no Arbiter ownership concepts).
2. **Layer 2 (Reviewable bounded IR):** Offline tooling/agents lower prose into a typed, acyclic/bounded, human-reviewable IR aligned with [`03-1-compiler-ir-specification.md`](../docs-game-compiler/03-1-compiler-ir-specification.md) (structured combinators, explicit bounds, no unbounded recursion, no arbitrary host calls).
3. **Layer 3 (Canonical binary Game Image + tiny deterministic VM):** Compiler emits a canonical little-endian binary Game Image ([`04-game-image-format.md`](../docs-game-compiler/04-game-image-format.md), [`05-runtime-loading-and-activation.md`](../docs-game-compiler/05-runtime-loading-and-activation.md)) loaded via `data_epoch` and executed by a small, pure, zero-float deterministic VM behind `GamePlugin`.

**Open decisions to lock in Track 2B:**
- Exact partition of `P-01`–`P-66` into (a) core VM opcodes, (b) game-policy combinators, and (c) authoring/lowering conveniences.
- Minimum control flow and bounded state structures needed to cover the 10-sketch vertical slice without general Turing-completeness.
- IR schema versioning and forward-evolution rules when new mechanics arrive.

### §2 — Turning Prose into Precise Behavior (**Open — Track 2B**)

**Problem:** Prose omits critical semantics. "Bounce to nearby enemies" leaves range, target tie-breaking, repeat hits, damage falloff, and max bounces unspecified (contrast [`sk-09-chain-lightning.md`](../docs-game-compiler/ability-sketches/sk-09-chain-lightning.md), which requires bounded generations, a visited-target set, and deterministic tie order). Schema-valid output does not prove fidelity to designer intent.

**Phase 2 work items:**
- Structured intermediate output separating three buckets explicitly:
  1. **Designer-provided facts** (traced back to source prose clauses),
  2. **Inferred defaults** (explicitly flagged for review, never silently applied),
  3. **Fail-closed open questions** (compilation blocks until resolved).
- Plain-English **readback generator** that renders the resolved IR back into unambiguous natural language describing timing, ordering, targeting, edge cases, and failure modes.
- **Generated behavior tests** emitted alongside the IR (unit + trace-vector scaffolds covering boundary conditions, visited sets, caps, and rejection paths) for designer/reviewer approval before Game Image publication.
- Approval workflow and provenance metadata tying each published ability revision to the reviewed readback.

### §5 — Aggregate Reactive Fan-Out & Bounded Work (**Open — Track 2B**)

**Problem:** Phase 1 locks single-callback and per-entity caps (`MAX_TICK_HARD_EVENTS = 4096`, `MAX_PROCS_PER_ENTITY_PER_TICK = 4`, `MAX_PROC_DEPTH = 1` in ARPG combat, `MAX_DYNAMIC_OBSTACLES_PER_ARBITER = 64`, `ActionOutcome` collection `max_len` limits). However, abilities that spawn zones, delayed triggers, tethers, and reactive cascades ([`sk-29-blizzard.md`](../docs-game-compiler/ability-sketches/sk-29-blizzard.md), [`sk-71-sticky-bomb.md`](../docs-game-compiler/ability-sketches/sk-71-sticky-bomb.md)) can still multiply into excessive *aggregate* work inside dense encounters.

**Phase 2 work items (strictly deterministic — never wall-clock):**
- **Static `MAX_REACTION_DEPTH`:** Enforced at compile time and runtime across all reactive chains (`resolve_tick_actions`, `on_projectile_hit`, `resolve_post_hit_reactions`, and cross-seam `OpaqueRelay` triggers).
- **Deterministic per-tick gas counter:** Fixed VM instruction/event budget per entity and per tick (never wall-clock elapsed time, preserving `DET-03` and `DET-04` across hardware).
- **Deterministic `ActionOutcome` overflow policy:** Defined, testable truncation/defer/fail-closed behavior when a tick or reaction chain exhausts its gas budget or any `ActionOutcome` vector `max_len` (`entity_mutations: 256`, `spawn_entities: 16`, `despawn_entities: 64`, `despawn_projectiles: 16`, `spawn_obstacles: 16`, `remove_obstacles: 16`, `hard_events: 256`, `meta_requests: 8`), emitting explicit metrics and zero silent drops (`MEM-02`).
- **Source-loss & cleanup semantics:** Uniform contract for what happens to active zones, bombs, tethers, and delayed events when the caster dies, logs out, changes `instance_id`, or hands off across Arbiters.

### §8 — Portability & Implementation Choice (**Open — Phase 2 Track 2B**)

**Context:** Preferred direction is a **language-neutral semantic VM** without embedding Lua at runtime (even if the existing [`01-1-lua-subset-profile.md`](../docs-game-compiler/01-1-lua-subset-profile.md) remains an authoring front-end option). YAML and Protocol Buffers are transport encodings, not execution semantics.

**Phase 2 work items:**
- Specify VM instruction semantics, operand types (`q32_32`, integers, bounded arrays, entity/ID handles), error codes, and canonical binary Game Image layout independent of host language.
- Prove parity by running the **same** binary Game Image and trace vectors in:
  1. **Rust** (`reference/rust/` — blocking CI), and
  2. **Blood** (`reference/blood/` — informational CI once pinned per [`reference/blood/TOOLCHAIN.md`](../reference/blood/TOOLCHAIN.md)), verifying zero `IO`/`Net`/`Clock`/`Random` effects in the VM execution entrypoints.
- Document any Blood toolchain/stdlib blockers honestly as `GAP(...)` or toolchain notes without weakening vectors or specs.

### §9 — Evidence of Feasibility: 10-Sketch Vertical Slice (**Open — Phase 2 Tracks 2B & 2C**)

**Context:** The 125 sketches in [`docs-game-compiler/ability-sketches/README.md`](../docs-game-compiler/ability-sketches/README.md) were audited against the prior compiler profile, not against the new bounded IR / deterministic VM. Complete sketch coverage is not required before proving feasibility; instead, Track 2B proves the architecture on a high-signal **10-sketch vertical slice** spanning propagation, persistent zones, handoffs, relationships, dynamic terrain, spatial instances, containers, shared-body control, combo matrices, and Stage-2 intercepts:

| # | Sketch | Primary Stress Test | Key Engine / Seam Hooks Exercised |
| ---: | :--- | :--- | :--- |
| 1 | [`SK-09 Chain Lightning`](../docs-game-compiler/ability-sketches/sk-09-chain-lightning.md) | Bounded bounce generations, visited-target set, deterministic tie ordering, gas cap | `WorldView`, `resolve_post_hit_reactions`, `OpaqueRelay` |
| 2 | [`SK-29 Blizzard`](../docs-game-compiler/ability-sketches/sk-29-blizzard.md) | Persistent zone lifetime, pulse cadence, source-loss behavior, `data_epoch` pinning | `ZoneActor`, `instance_id`, `on_projectile_hit` |
| 3 | [`SK-71 Sticky Bomb`](../docs-game-compiler/ability-sketches/sk-71-sticky-bomb.md) | Attached delayed detonation, cross-Arbiter target handoff, manual/fuse trigger | `ZoneActor.attached_entity`, `fuse_remaining_ticks`, `despawn_projectiles` |
| 4 | [`SK-04 Tether`](../docs-game-compiler/ability-sketches/sk-04-tether.md) | Persistent two-entity relationship, break condition, cross-boundary endpoint ownership | Game-layer link in `game_ext`, `OpaqueRelay`, `tick_entity` |
| 5 | [`SK-03 Terrain Wall`](../docs-game-compiler/ability-sketches/sk-03-terrain-wall.md) | Dynamic collision injection, TTL expiry, border sync, `MAX_DYNAMIC_OBSTACLES_PER_ARBITER = 64` | `SpawnObstacleDirective`, `DynamicObstacleDelta` (`P-08`) |
| 6 | [`SK-105 Pocket Arena`](../docs-game-compiler/ability-sketches/sk-105-pocket-arena.md) | Spatial isolation without secondary R-Tree or pinning, return transition | `EntityCore.instance_id`, `GlobalEvent` filtering (`P-56`) |
| 7 | [`SK-58 Cocoon`](../docs-game-compiler/ability-sketches/sk-58-cocoon.md) | Entity suspension/container state, finite TTL watchdog, carried-target ID roster | `EntityCore.is_active`, `tick_entity`, `game_ext` (`P-53`/`P-58`) |
| 8 | [`SK-77 Cho'Gall (Two-Player Entity)`](../docs-game-compiler/ability-sketches/sk-77-two-player-entity.md) | Dual-player input routing without kernel `ControlOverride` coordinator | `GameIntent` routing in `game_ext`, `resolve_tick_actions` (`P-29`/`P-30`) |
| 9 | [`SK-120 Combo Field Matrix`](../docs-game-compiler/ability-sketches/sk-120-combo-field-matrix.md) | Reactive field-replacement matrix, aggregate fan-out, gas & overflow policy | `despawn_entities`, `spawn_zones`, `resolve_post_hit_reactions` (`adr/compiler/ADR-0005`) |
| 10 | [`SK-122 Counterspell`](../docs-game-compiler/ability-sketches/sk-122-counterspell.md) | Stage-2 pre-kinematic cast intercept before Stage-3 targeting, cost preservation | Option A2 Step 5 `resolve_tick_actions`, `P-40` cast-state window |

**Verification artifact:** Each slice sketch ships with:
1. Source prose + explicit facts / defaults / resolved questions record.
2. Reviewed IR + plain-English readback.
3. Compiled binary Game Image fragment.
4. Deterministic **golden trace vectors** pinning tick-by-tick inputs, RNG seeds, `ActionOutcome` values, gas consumption, overflow behavior, and cross-Arbiter relays.

Note that even 100% coverage of these 10 sketches (or all 125) proves boundedness and seam fit for the cataloged mechanics, not equivalence to arbitrary general-purpose scripts.
