# Operational Stack Mandates

This document defines the language-neutral runtime, transport, and architectural mandates required by every conforming Spatial Mesh Arbiter deployment. Language-specific crates, compilers, and workspace layouts live in [`reference/rust/PROFILE.md`](../../reference/rust/PROFILE.md) and [`reference/blood/PROFILE.md`](../../reference/blood/PROFILE.md).

---

## 1. Core Simulation & Math Mandates

- **Deterministic Fixed-Point (`DET-01`):** All authoritative simulation coordinates, velocities, collision geometry, and dilation math MUST use `q32_32` (`i64` raw bits, `1.0 == 2^32`) with exact saturation and rounding per [`ADR-0001`](../decisions/0001-deterministic-fixed-point-math.md). `f32`/`f64` are strictly forbidden.
- **Ordered Authority (`DET-02`):** Authoritative entity, projectile, zone, and event collections MUST iterate in strictly ascending key order. Unordered hash tables are permitted only for non-authoritative read-only caches whose iteration order cannot alter outputs.
- **Bounded Memory (`MEM-01`, `MEM-02`):** Every ingress queue and idempotency ledger bucket MUST enforce compile/boot-time hard capacities (`BootConfig`) with fail-closed / explicit-reject behavior (no silent drops).
- **Engine Game-Blindness (`BOUND-01`):** Engine processes transport game-template state and actions solely as versioned opaque `bytes` payloads ([`ADR-0003`](../decisions/0003-engine-game-boundary.md)).

---

## 2. Transport, Wire & Event Bus Mandates

- **Canonical Binary Wire (`NET-04`):** All cross-process frames MUST use the canonical little-endian binary encoding and outer envelope defined in [`ADR-0004`](../decisions/0004-canonical-binary-wire-encoding.md) and [`spec/schemas/META.md`](../schemas/META.md).
- **Segmented Transport Bindings (`ADR-0006`):**
  - **Client ↔ Edge:** Single binary WebSocket (`TCP_NODELAY=true`), hard 64 KiB (`65536` bytes) frame cap, 5s ping / 15s idle timeout.
  - **Controller ↔ Arbiter:** TCP with 4-byte `u32` LE length prefix + canonical envelope.
  - **Edge ↔ Arbiter & Arbiter ↔ Arbiter:** Raw UDP carrying the canonical 67-byte `MeshAuthHeader` + constant-time `HMAC-SHA256` verification before queue ingress (`NET-03`).
- **Meta Event Bus (`ADR-0002`):** **Redpanda** (Kafka API) provides durable, at-least-once delivery for asynchronous `HardEventRecord` streams, partitioned by `entity_id` with DLQ routing ([`event-bus-and-dlq.md`](../engine/meta-platform/event-bus-and-dlq.md)).
- **Asset Distribution (`NO-IO-01`):** Data Epoch bundles (`https://` or `file://`) are fetched and SHA-256 verified by an off-tick worker and handed to the 60Hz loop via a lock-free bounded SPSC queue (`cap = 2`, [`data-epoch.md`](../engine/mesh-controller/data-epoch.md)).

---

## 3. Concurrency & Runtime Purity (`NO-IO-01`, `NO-IO-02`)

- **Arbiter Isolation:** Each Spatial Arbiter runs on a dedicated single-threaded event loop with zero shared mutable memory across threads.
- **Lock-Free Tick Loop:** `tick()` MUST NEVER acquire mutexes/read-write locks, block on disk/DB/HTTP/network calls, read wall clocks directly (`DET-03`), or draw unrecorded entropy.
- **Async Off-Loop Channels:** Interactions with Redpanda producers and asset download workers pass exclusively through bounded non-blocking queues.

---

## 4. Operational "Never" List

1. **NEVER** use `f32` or `f64` in any coordinate, collision, dilation, or schema field (`DET-01`).
2. **NEVER** acquire shared locks or perform blocking I/O inside the Arbiter's 60Hz `tick()` loop (`NO-IO-01`, `NO-IO-02`).
3. **NEVER** query a global database from an Arbiter; emit `HardEventRecord` messages to the Redpanda Event Bus off-loop (`ADR-0002`).
4. **NEVER** consume a durable resource in Meta Platform without recording a `PendingTransaction` in the same database transaction.
5. **NEVER** attempt WAL-based state recovery for a crashed v1 Spatial Arbiter; Arbiter crashes are total-loss events handled via [`ADR-0005`](../decisions/0005-v1-arbiter-crash-model.md) and [`arbiter-crash.md`](../protocols/arbiter-crash.md).
6. **NEVER** weaken `conformance/vectors/**` or `spec/invariants.md` to accommodate a language runtime limitation.
