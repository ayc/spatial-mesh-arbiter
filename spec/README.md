# Spatial Mesh Arbiter Specification

**Spatial Mesh Arbiter** is a language-agnostic specification for a lock-free, 60Hz deterministic 2D distributed multiplayer networking & spatial-simulation engine, designed to scale to 4,000+ concurrent actors per world without distributed locks or tick drops.

Game genres (such as the `boids-benchmark` stress harness or the `arpg` MMO template) plug into the engine as external templates via a clean, language-neutral plugin seam (`spec/engine/game-plugin/`).

---

## 1. Core Components & Trust Boundaries

| Component | Trust Level | Responsibility |
| :--- | :--- | :--- |
| **Client** | Zero-Trust | Renders state and submits structured intents over a single binary WebSocket. Never submits authoritative outcomes. |
| **Edge Node (Proxy)** | Trusted Gateway | Authenticates sessions, validates/rate-limits ingress, runs 60Hz local prediction/rollback, routes `SIMULATION` intents to the owning Arbiter (RUDP) and `META` payloads to Meta Services. |
| **Spatial Arbiter** | Spatial Authority | Single-threaded, lock-free 60Hz deterministic actor owning a 2D `Rect` (R-Tree leaf). Sole mutator of `EntityCore` + opaque `game_ext` inside its bounds; simulates kinematics, KiDi, Ghosts, Projectiles, and idempotency ledgers. |
| **Mesh Controller** | Control Plane | Raft-backed orchestrator over length-prefixed TCP. Drives the global 60Hz Metronome (`SyncHeartbeat`), R-Tree splits/merges, warm pools, Data Epoch rollouts, and opaque Global Event broadcasts. |
| **AI Node** | Trusted Sidecar | Bridges external AI/LLM planners over gRPC (`ai_node.proto`) into the same proposal/validation pipeline as Edge Nodes, plus Arbiter-local Commander bindings. |
| **Meta Platform** | Eventual Persistence | Session registry (Redis), generational `EntityID` allocation, Spawn Handshake, and Kafka/Redpanda Event Bus consumers + DLQ. Game-specific persistence (inventory, loot, guilds) plugs in via templates. |

---

## 2. Specification Layout

- [`spec/VERSION`](VERSION) — SemVer spec version, wire protocol version, and schema grammar version.
- [`spec/invariants.md`](invariants.md) — Numbered engine-wide mandates (`DET-*`, `NO-IO-*`, `MEM-*`, `NET-*`, `BOUND-*`) and normative pseudocode notation.
- [`spec/schemas/`](schemas/META.md) — Machine-validated YAML data contracts (`engine/` vs. `templates/arpg/`). Zero struct definitions live in Markdown.
- [`spec/engine/`](engine/) — Modular behavioral specs organized by actor/component.
- [`spec/protocols/`](protocols/) — Cross-process state machines (handoffs, splits, merges, crash recovery, data epochs).
- [`spec/templates/`](templates/) — Games built on the engine (`boids-benchmark/`, `arpg/`).
- [`spec/decisions/`](decisions/) — Accepted Architectural Decision Records (ADRs).
- [`spec/gaps/`](gaps/) — Unresolved spec questions (currently **0 open gaps**; file exists = open; deleted when resolved).
- [`spec/ops/`](ops/) — Deployment, containerization, and configuration registries.
- [`spec/MIGRATION_LEDGER.md`](MIGRATION_LEDGER.md) — File-by-file migration tracker from legacy `docs/`.

---

## 3. Conformance Profiles

Implementations (such as `reference/rust/` or `reference/blood/`) declare conformance incrementally per profile against `conformance/vectors/` and `conformance/scenarios/`:

| Profile | Proves |
| :--- | :--- |
| `core-math` | Bit-exact Q32.32 arithmetic, rounding, saturation, geometry, and dilation curves. |
| `wire` | Bit-exact canonical binary encode/decode, sorted maps, HMAC framing, and malformed-frame rejection. |
| `arbiter` | Pure 60Hz `tick()`, bounded ingress/ledger, kinematics, Ghosts, projectiles, and deterministic replay. |
| `edge` | WebSocket lanes, auth/session lifecycle, prediction/rollback, and routing convergence. |
| `controller` | R-Tree split/merge orchestration, Metronome discipline, warm pool, and crash detection. |
| `mesh` | Multi-node end-to-end Scenarios A–T (starting with `boids-benchmark`). |
| `arpg` | Full MMO-ARPG template rules, stats, combat pipeline, and Meta services. |
| `infra` | Redpanda DLQ/idempotency, Redis session orphaning, and Data Epoch CDN rollout. |
