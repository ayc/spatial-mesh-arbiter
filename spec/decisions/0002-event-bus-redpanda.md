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

Per [`ADR-0007`](0007-v1-composition-simplifications.md) §2.2, per-Arbiter topics are retired in favor of **fixed provisioned partitioned topics per deployment stack** (preventing topic-creation leaks and Blue/Green collisions):

| Topic Pattern | Producer | Purpose |
| :--- | :--- | :--- |
| `sma.stack.{stack_id}.hard_state` | Spatial Arbiter (off-loop publisher) | Partitioned by `partition_key` (e.g., `entity_id` / `transaction_id`; **normative `<= 64` partition ceiling** matching `ArbiterCrashedEvent.partition_end_offsets`); durable Hard-State events. |
| `sma.stack.{stack_id}.controller.events` | Mesh Controller | Control-plane lifecycle events (`ArbiterCrashedEvent`, `OwnershipEpochFence`). |
| `sma.stack.{stack_id}.deadletter.{service}` | Meta / mesh consumers | Exhausted/poison records for a specific consumer service. |

Meta delivers `MeshInternalEvent::SpawnEntity` and `MeshInternalEvent::GameMetaCommand` exclusively over **directly addressed authenticated Meta-to-Arbiter TCP** (`target_arbiter.tcp_endpoint`, 4-byte `u32` LE length prefix + `WireMessageType::MESH_INTERNAL_EVENT = 20`, with Meta durable outbox retry and Arbiter `EventDedupeRing` deduplication on `event_id`); no shared `commands` topic exists.

Broker auto-topic-creation MUST be disabled in conformance and production environments. Topics, ACLs, partition counts (`<= 64` on `sma.stack.{stack_id}.hard_state`), and retention windows MUST be provisioned explicitly before a stack boots.

On retiring cells and crashes, `OwnershipEpochFence` (`new_epoch = fenced_epoch + 1`; `new_arbiter_id = 0` `Unassigned` sentinel when warm pool is empty) is persisted synchronously in `meta.ownership_epoch_fences` via the order-independent complete-row upsert (converging both `max_valid_tick = LEAST(...)` and `new_arbiter_id`) before completing cutover so all partition consumers perform fence-first lookup keyed by `(stack_id, cell_id, fenced_epoch)`. Crash refund and cross-instance transfer crash rollback wait for the broker end-offset barrier across **every** partition of `sma.stack.{stack_id}.hard_state` (`<= 64`, including empty partitions = `0`) plus zero unresolved rows in `meta.dlq_pending` for the stack (`WHERE stack_id = $stack_id AND resolved = false`); timeout/login refund reconciliation executes the multi-stack broker-offset cut across all `'ACTIVE'` and `'DRAINING'` stacks (`safe_tick = min(controller_tick, min_live_arbiter_tick) >= tx.expires_at_tick` observed `>= CONTROLLER_REASSIGN_LEASE_MS + 1000 ms` (`13000` ms) ago in Controller monotonic time, capturing and draining `end_offset` on every partition including idle partitions) plus a global unresolved `meta.dlq_pending` barrier (`WHERE resolved = false`).

> **Note on Arbiter-side idempotency & `EventDedupeRing`:** `EventDedupeEntry` carries `outcome_code: u16` (`42` bytes on the wire), `export_for_entity` projects active global `ring_latch` onto transferring entities (`entity_latch = max(entity_latch, ring_latch)`), and `SpawnRejectReason::Expired` (`6`) fails closed without automatic instance-transfer rollback ([`ADR-0007`](0007-v1-composition-simplifications.md) §2.6, [`idempotency-ledger.md`](../engine/spatial-arbiter/idempotency-ledger.md) §4.2, [`spawn-handshake.md`](../engine/meta-platform/spawn-handshake.md) §4).

### 2.2 Delivery & Off-Loop Producer Rules

- Spatial Arbiters MUST stage per-tick Hard-State events up to the aggregate cap `MAX_TICK_HARD_EVENTS = 4096`, stamp deterministic Arbiter-local monotonic sequence numbers `1, 2, 3, ...` inside pure `tick()` (`DET-03`), and have the outer host runner execute the atomic Step-11 post-tick lease check + bounded outstanding-span check (`outstanding_hard_event_span + len(batch) <= publisher_channel_capacity`, counting both queued records and out-of-order acknowledgment gaps behind `published_hard_event_seq`) + non-blocking enqueue onto a bounded internal channel (`publisher_channel_capacity` default `16384`, reserved headroom `high_watermark = publisher_channel_capacity - MAX_TICK_HARD_EVENTS`; fail-closed `QueueFull` admission pause above `high_watermark`, fail-stop irreversible output fencing strictly BEFORE flushing outbound RUDP `ActionAck` frames if lease expired, oldest record expired, or outstanding span would overflow, `NO-IO-01`, `MEM-01`). An off-loop publisher task drains the channel (per-partition FIFO) and batches broker produce calls.
- Producers MUST enable idempotent production with `acks=all`, re-check suspend-aware `host_monotonic_ms` immediately before every broker produce call (fail-stop fencing if the oldest queued record across **all** partitions OR lease age is `>= ARBITER_LEASE_DURATION_MS`, `10000` ms), discard acked sequences `<= published_hard_event_seq` (`MEM-01`), and advance Step-0 replay-recorded `published_hard_event_seq` strictly as the **highest contiguous acknowledged prefix across all partitions** before transferring an entity's `EventDedupeEntry` records via `EntityHandoffMessage::Commit`, `SplitSourceFrozen`, or `MergeSourceFrozen`.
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
