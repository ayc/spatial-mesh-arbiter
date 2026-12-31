# Local Development & Testing Workflow

This guide defines the local environment, backing containers, and verification loops for developing and validating Spatial Mesh Arbiter specifications and reference implementations.

---

## 1. Prerequisites

1. **Python 3.12+ (with PyYAML):** Required to run [`tools/spec-check/check.py`](../../tools/spec-check/check.py) and [`tools/spec-oracle/oracle.py`](../../tools/spec-oracle/oracle.py).
2. **Docker / OrbStack:** Required for the local containerized backing stack (OrbStack is recommended on Apple Silicon `arm64`).
3. **Reference Implementation Toolchains:**
   - **Rust:** Install via `rustup` (`stable`, pinned in `reference/rust/rust-toolchain.toml`). Optional dev helpers: `cargo-watch`, `watchexec`, `bacon`. See [`reference/rust/PROFILE.md`](../../reference/rust/PROFILE.md).
   - **Blood (informational):** Pinned per `reference/blood/TOOLCHAIN.md`. See [`reference/blood/PROFILE.md`](../../reference/blood/PROFILE.md).

---

## 2. Spec & Oracle Validation Loop

Before running or modifying any implementation code, validate schemas, invariants, Markdown budgets, and golden vectors:

```bash
python3 tools/spec-check/check.py
python3 tools/spec-oracle/oracle.py verify
python3 tools/spec-oracle/test_mutants.py
```

---

## 3. Fast Local Implementation Loops

### Rust Workspace (`reference/rust/`)

Run fast compile, unit/conformance, and float-ban lint checks inside `reference/rust/`:

```bash
cargo check --workspace
cargo test --workspace
cargo clippy --workspace --all-targets -- -D warnings
```

For rapid edit-compile-restart cycles on individual binaries, run `cargo watch` against the target package (e.g., `mesh-controller`, `spatial-arbiter`, `edge-node`).

### Blood Tests (`reference/blood/`)

Run pure simulation tests in `reference/blood/` with `blood test` against `reference/blood/tests/` (non-blocking CI).

---

## 4. Containerized Integration ("Mesh in a Box")

For multi-node topology, R-Tree splitting/merging, session lifecycle, and Event Bus integration testing, run a local Docker Compose stack providing:

1. **Redpanda (`redpandadata/redpanda`):** Kafka-compatible Event Bus for durable `HardEventRecord` streams and dead-letter topics ([`ADR-0002`](../decisions/0002-event-bus-redpanda.md)).
2. **Postgres:** Meta Platform durable state store (accounts, characters, transactional outbox).
3. **Redis (`redis:alpine`):** Ephemeral session registry enforcing the 6-second session orphan heartbeat TTL ([`session-manager.md`](../engine/meta-platform/session-manager.md)).
4. **Local Asset Origin (`nginx:alpine` or mounted `file://`):** Serves signed/checksummed Data Epoch asset bundles for [`data-epoch-rollout.md`](../protocols/data-epoch-rollout.md).
5. **Mesh Services:** Mesh Controller, Edge Node(s), and replicated Spatial Arbiter containers registering via routable hostnames/endpoints rather than ad-hoc discovery.

### Local Warm Pool Lifecycle

1. Arbiter containers boot in `Ready` state and open a framed TCP control connection to the Mesh Controller ([`warm-pool.md`](../engine/mesh-controller/warm-pool.md)).
2. The Controller allocates Arbiters (`Allocated`) via `ControllerCommand::AssignJurisdiction`.
3. Only `Allocated` Arbiters run the 60Hz simulation loop under the Controller's `SyncHeartbeat` Metronome.

---

## 5. Conformance Scenarios & Debug Visualization

Before merging networking, topology, or runtime changes, verify the conformance suite documented in [`conformance/scenarios/README.md`](../../conformance/scenarios/README.md) (Scenarios A–T), including white-box test-control scenarios P, Q, and R ([`ADR-0006`](../decisions/0006-transport-and-spec-versioning.md)).

- **Live 2D Debug Canvas (`GAP(T4-03)`):** Read-only telemetry streaming and interactive 2D visualization overlays for local/staging mesh inspection remain open in [`spec/gaps/T4-03-debug-canvas-spec.md`](../gaps/T4-03-debug-canvas-spec.md).
