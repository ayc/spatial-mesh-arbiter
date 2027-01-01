# Spatial Mesh Arbiter

A language-agnostic, lock-free, deterministic 60Hz distributed multiplayer networking and spatial simulation engine specification, executable conformance oracle, protocol composition verifier, and reference implementation workspace.

Designed for massive-scale (4,000+ player) real-time environments, Spatial Mesh Arbiter solves the "Blackhole" density problem — extreme player concentration in a single area — using dynamic R-Tree spatial partitioning, deterministic kinematic dilation, and a strict single-authority actor model without distributed locks or rollback/time-travel buffers.

---

## Current Versions

- **Wire Protocol Version:** `12` ([`spec/VERSION`](spec/VERSION))
- **ARPG Template Schema Version:** `7` ([`spec/VERSION`](spec/VERSION))
- **Frozen Wire Layout Digests:** [`spec/schemas/WIRE_LAYOUT_DIGESTS.json`](spec/schemas/WIRE_LAYOUT_DIGESTS.json)

---

## Authority Order

When two sources disagree, the higher-ranked source wins (see [`AGENTS.md`](AGENTS.md)):

1. **`spec/schemas/**/*.yaml`** (+ `ai_node.proto`, `sql/*.sql`) — Canonical binary data contracts (machine-validated by `tools/spec-check`).
2. **`conformance/vectors/**`** — Canonical byte-exact golden outputs (generated and verified by `tools/spec-oracle`).
3. **`spec/decisions/NNNN-*.md`** — Locked Architectural Decision Records (`ADR-0001`–`ADR-0008`).
4. **`spec/engine/**`, `spec/protocols/**`, `spec/templates/**`, `spec/ops/**`** — Normative engine behavior, cross-process protocols, game templates, and operations.
5. **`spec/gaps/**`** — Open unresolved questions (currently empty; legacy `docs/` reached 100% migration coverage in [`spec/MIGRATION_LEDGER.md`](spec/MIGRATION_LEDGER.md) and is preserved on the `docs` and `engine_docs` branches).

---

## Hard Engineering Invariants

- **Deterministic Fixed-Point Math (`DET-01`):** No `f32`/`f64` anywhere in simulation logic, schemas, or wire frames. All spatial math uses saturating `q32_32` (`i64` raw bits) per [`ADR-0001`](spec/decisions/0001-deterministic-fixed-point-math.md).
- **Pure 60Hz Tick (`NO-IO-01`):** The Spatial Arbiter `tick()` loop never blocks on I/O, acquires shared locks, reads wall clocks directly, or draws unrecorded entropy.
- **Ordered Authority (`DET-02`):** Authoritative entity, projectile, zone, and mutation iteration strictly uses ascending key order.
- **Bounded Memory & Fail-Closed (`MEM-01`):** Every ingress queue, replay cache, idempotency ring ledger, and off-loop Event Bus publisher channel enforces explicit hard capacity caps and fail-closed / explicit-reject semantics (zero silent drops).
- **Game-Blind Engine (`BOUND-01`):** `spec/engine/**` and `spec/schemas/engine/**` never reference game-specific concepts. Games (including any language-agnostic compiled Game Image / Ability DSL VM per [`ADR-0008`](spec/decisions/0008-compiler-seam-and-primitive-contract.md)) plug in strictly through the `GamePlugin` seam ([`spec/engine/game-plugin/interface.md`](spec/engine/game-plugin/interface.md), [`ADR-0003`](spec/decisions/0003-engine-game-boundary.md), Option A2 hooks).

---

## 6-Domain Reading Map

Start here depending on the subsystem you are reading or implementing:

| Domain | Scope | Canonical Entrypoints |
| :--- | :--- | :--- |
| **1. Mesh** | Dynamic R-Tree partitioning, warm pool, split/merge, global event scheduling | [`spec/engine/mesh-controller/`](spec/engine/mesh-controller/), [`spec/protocols/split.md`](spec/protocols/split.md), [`spec/protocols/merge.md`](spec/protocols/merge.md), [`spec/protocols/entity-handoff.md`](spec/protocols/entity-handoff.md) |
| **2. Simulation** | Pure 60Hz tick loop, Q32.32 kinematics/LOS/dynamic obstacles, KiDi, projectiles/zones, local NPCs | [`spec/decisions/0001-deterministic-fixed-point-math.md`](spec/decisions/0001-deterministic-fixed-point-math.md), [`spec/engine/spatial-arbiter/`](spec/engine/spatial-arbiter/), [`spec/engine/ai-node/`](spec/engine/ai-node/) |
| **3. Replication** | Canonical binary framing, RUDP + HMAC-SHA256, Ghosts, interest rings, Edge proxy & P2P visuals | [`spec/decisions/0004-canonical-binary-wire-encoding.md`](spec/decisions/0004-canonical-binary-wire-encoding.md), [`spec/decisions/0006-transport-and-spec-versioning.md`](spec/decisions/0006-transport-and-spec-versioning.md), [`spec/engine/edge-node/`](spec/engine/edge-node/), [`spec/engine/spatial-arbiter/interest-management.md`](spec/engine/spatial-arbiter/interest-management.md) |
| **4. Durability** | Per-stack Event Bus, DLQ, fail-stop crash recovery, ownership-epoch fences, Blue/Green stack deploys | [`spec/decisions/0002-event-bus-redpanda.md`](spec/decisions/0002-event-bus-redpanda.md), [`spec/decisions/0005-v1-arbiter-crash-model.md`](spec/decisions/0005-v1-arbiter-crash-model.md), [`spec/engine/meta-platform/`](spec/engine/meta-platform/), [`spec/protocols/arbiter-crash.md`](spec/protocols/arbiter-crash.md), [`spec/ops/deployment-and-orchestration.md`](spec/ops/deployment-and-orchestration.md) |
| **5. Game Interface** | Language-neutral `GamePlugin` seam, Option A2 hooks, `data_epoch` live delivery, ARPG reference template | [`spec/decisions/0003-engine-game-boundary.md`](spec/decisions/0003-engine-game-boundary.md), [`spec/decisions/0008-compiler-seam-and-primitive-contract.md`](spec/decisions/0008-compiler-seam-and-primitive-contract.md), [`spec/engine/game-plugin/interface.md`](spec/engine/game-plugin/interface.md), [`spec/protocols/data-epoch-rollout.md`](spec/protocols/data-epoch-rollout.md), [`spec/templates/`](spec/templates/) |
| **6. Game Authoring** | Language-agnostic Ability DSL / Lua-subset compiler, IR, Game Image format, primitives `P-01`–`P-66`, 125 sketches | [`docs-game-compiler/README.md`](docs-game-compiler/README.md), [`docs-game-compiler/03-1-compiler-ir-specification.md`](docs-game-compiler/03-1-compiler-ir-specification.md), [`docs-game-compiler/ability-primitives/`](docs-game-compiler/ability-primitives/), [`adr/compiler/`](adr/compiler/) |

---

## Repository Map

| Path | Purpose |
| :--- | :--- |
| [`spec/schemas/`](spec/schemas/) | Machine-checked YAML wire/data contracts (`META.md` defines grammar & binary layout), `ai_node.proto`, and PostgreSQL DDL |
| [`spec/engine/`](spec/engine/) | Game-agnostic engine specs (`spatial-arbiter`, `mesh-controller`, `edge-node`, `ai-node`, `meta-platform`, `game-plugin`) |
| [`spec/protocols/`](spec/protocols/) | Cross-process state machines (`entity-handoff`, `split`, `merge`, `arbiter-crash`, `edge-crash`, `spawn-and-logout`, `data-epoch-rollout`) |
| [`spec/decisions/`](spec/decisions/) | Locked Architectural Decision Records (`ADR-0001`–`ADR-0008`) |
| [`spec/templates/`](spec/templates/) | Reference game templates built on `GamePlugin` (`boids-benchmark`, `arpg`) |
| [`spec/ops/`](spec/ops/) | Deployment, Blue/Green stack orchestration, and observability specs (`slo-and-observability.md`) |
| [`docs-game-compiler/`](docs-game-compiler/) | Game compiler specs, Lua-IR design, primitives `P-01`–`P-66`, and 125 ability sketches |
| [`adr/compiler/`](adr/compiler/) | Accepted compiler ADRs (`ADR-0001`–`ADR-0007`), mapped to engine seam in `spec/decisions/0008-*` |
| [`conformance/`](conformance/) | Language-agnostic byte-exact golden vectors (`vectors/`) and integration scenarios A–T (`scenarios/`) |
| [`tools/`](tools/) | Spec linter (`spec-check/check.py`), reference math/wire oracle (`spec-oracle/oracle.py`), protocol composition simulator (`sim_composition.py`), and mutation proof suite (`test_mutants.py`) |
| [`reference/`](reference/) | Reference implementation workspaces (`rust/`, `blood/`), each with a language `PROFILE.md` and task cards |
| [`roadmap/`](roadmap/) | Non-normative Phase 2 planning (v12 reference catch-up, Ability DSL/VM challenges, hot-swap scenarios) |
| [`AGENTS.md`](AGENTS.md) | Canonical entrypoint and workflow rules for human and AI contributors |

---

## Verification & Tooling

All specification and conformance checks run locally with Python 3 (zero external service dependencies):

```bash
# 1. Validate all YAML schemas, proto, SQL, wire budgets, prose symbols & cross-references
PYTHONDONTWRITEBYTECODE=1 python3 tools/spec-check/check.py

# 2. Verify all 16 golden conformance vector suites match the reference oracle byte-for-byte
PYTHONDONTWRITEBYTECODE=1 python3 tools/spec-oracle/oracle.py verify

# 3. Run the protocol composition simulator (30 historical bug proofs, 39 timing cases,
#    1,000 interleaved traces & 1,000 strict conservation traces)
PYTHONDONTWRITEBYTECODE=1 python3 tools/spec-oracle/sim_composition.py --mode all --traces 1000 --ticks 260

# 4. Run the behavioral mutant & validator negative-injection proof suite
PYTHONDONTWRITEBYTECODE=1 python3 tools/spec-oracle/test_mutants.py
```

---

## Reference Implementations

> **Baseline status:** `spec/`, `conformance/vectors/`, and `tools/` are verified at **wire protocol v12 (`0.1.0-alpha.12`)**. Both `reference/rust/` and `reference/blood/` are Phase 3/4 **v1** reference slices (`WIRE_PROTOCOL_VERSION = 1`) queued for a dedicated v1→v12 catch-up PR.

- **Rust:** [`reference/rust/`](reference/rust/) — see [`reference/rust/PROFILE.md`](reference/rust/PROFILE.md) and [`reference/rust/tasks/`](reference/rust/tasks/)
- **Blood:** [`reference/blood/`](reference/blood/) — see [`reference/blood/PROFILE.md`](reference/blood/PROFILE.md) and [`reference/blood/tasks/`](reference/blood/tasks/)
