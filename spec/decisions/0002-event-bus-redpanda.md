# ADR-0002: Event Bus Uses Kafka-Compatible Streaming (Redpanda)

- **Status:** Accepted
- **Date:** 2026-12-31
- **Invariants:** `NO-IO-01`, `MEM-01`, `DET-03`
- **Promotes:** Legacy draft `docs/6-spec-drafts/tier-2-contracts/07-redpanda-adoption-adr.md`

---

## 1. Context

Finalized durable outcomes ("Hard-State events") must flow asynchronously from Spatial Arbiters and the Mesh Controller to Meta Platform consumers without ever blocking the 60Hz simulation loop. The system requires durable retention, consumer-group isolation, replayable offsets, and structured dead-letter handling from day one.

Because no legacy deployment exists to migrate, maintaining a dual-broker abstraction adds complexity without benefit.

## 2. Decision

The durable asynchronous Event Bus MUST use a **Kafka-compatible streaming API** (**Redpanda** in reference deployments) as the sole event-stream transport from initial implementation.

Redis remains strictly scoped to session registry and ephemeral key-value caching; Redis MUST NOT be used as the durable event stream transport.

### 2.1 Canonical Topic Layout

| Topic Pattern | Producer | Purpose |
| :--- | :--- | :--- |
| `hard_state.arbiter.{arbiter_id}` | Spatial Arbiter (off-loop publisher) | Per-Arbiter durable Hard-State events; isolates surge traffic. |
| `arbiter.{arbiter_id}.commands` | Meta / Session services | Asynchronous inbound commands targeted at an Arbiter. |
| `controller.mesh.events` | Mesh Controller | Control-plane lifecycle events (including `ArbiterCrashedEvent`). |
| `deadletter.meta.{service}.hard_state` | Meta consumers | Exhausted/poison Hard-State records for a specific consumer service. |
| `deadletter.mesh.commands` | Arbiter / mesh consumers | Exhausted/poison command records. |

Broker auto-topic-creation MUST be disabled in conformance and production environments. Topics, ACLs, partition counts, and retention windows MUST be provisioned explicitly.

### 2.2 Delivery & Off-Loop Producer Rules

- Spatial Arbiters MUST enqueue Hard-State events onto a bounded, non-blocking internal channel (`NO-IO-01`, `MEM-01`). An off-loop publisher task drains the channel and batches broker produce calls.
- Producers MUST enable idempotent production with `acks=all` to prevent silent loss or broker-side duplication within a partition.
- Event payloads MUST be encoded using canonical binary wire framing (`ADR-0004`) and carry a unique `event_id` (`uuid`).
- Ordering is guaranteed per topic partition only; consumers MUST NOT assume global cross-topic ordering.

### 2.3 Consumer Idempotency & Offset Commit Rules

- Delivery semantics are **at-least-once**.
- Consumers MUST perform **idempotent deduplication by `event_id`** as part of their durable state transition before committing the consumer-group offset.
- Consumer-group offsets MUST NOT be committed before durable side effects succeed.

### 2.4 Dead-Letter Queue (DLQ) Contract

- When a consumer exhausts its configured retry budget or encounters a poison record that cannot be decoded or applied, it MUST publish a structured `DeadLetterRecord` to the corresponding DLQ topic before advancing its offset.
- Every `DeadLetterRecord` (defined canonically in `spec/schemas/engine/envelopes.yaml`) MUST capture source metadata (`event_id`, `source_topic`, `source_partition`, `source_offset`, `consumer_service`), failure metadata (`attempt_count`, `error_code`, `error_message`, `failed_unix_us`), and the raw offending `original_payload` bytes (`max_len: 40960`, sized to hold worst-case `HardEventRecord` and `ArbiterCrashedEvent` payloads) for deterministic offline triage and replay.
- Silent dropping of unprocessable events is forbidden.

## 3. Consequences

- One broker contract governs conformance, lag monitoring, replay tooling, and future spectator/event-spine work (deferred post-v1 per `ADR-0005`).
- Broker slowdowns apply backpressure only to the bounded off-loop publisher buffer, never stalling the 60Hz Arbiter `tick()`.
- Every Meta consumer must maintain durable deduplication state keyed by `event_id` to remain safe under rebalance and crash replay.

## 4. Retired Terms

`tools/spec-check` MUST flag the following terms in normative `spec/` documents outside `spec/decisions/`:

- `Redis Streams` — Retired event-bus transport; replaced by Kafka-compatible streaming (Redpanda).
