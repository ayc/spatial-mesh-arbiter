# Event Bus Partitioning, Consumers & DLQ

- **Status:** Normative (Phase 2)
- **Authority:** [`ADR-0002`](../../decisions/0002-event-bus-redpanda.md), [`ADR-0004`](../../decisions/0004-canonical-binary-wire-encoding.md)
- **Invariants:** `NO-IO-01`, `MEM-01`, `MEM-02`, `DET-03`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`HardEventRecord`](../../schemas/engine/entity_core.yaml), [`DeadLetterRecord`](../../schemas/engine/envelopes.yaml), [`ArbiterCrashedEvent`](../../schemas/engine/envelopes.yaml), [`OwnershipEpochFence`](../../schemas/engine/envelopes.yaml)

---

## 1. Redpanda Topic Architecture (`ADR-0002`, `ADR-0007`)

The durable asynchronous Event Bus uses a **Kafka-compatible streaming API (Redpanda)**. Broker auto-topic-creation MUST be disabled; all topics, ACLs, and retention policies MUST be provisioned explicitly per deployment stack (retiring per-Arbiter topic proliferation/leaks):

| Topic Pattern | Partition Key | Producer | Purpose |
| :--- | :--- | :--- | :--- |
| `sma.stack.{stack_id}.hard_state` | `HardEventRecord.partition_key` (e.g. `entity_id` / `transaction_id`) | Arbiter off-tick publisher | Fixed provisioned partitioned durable `HardEventRecord` stream per stack (**normative `<= 64` partition ceiling** matching `ArbiterCrashedEvent.partition_end_offsets`). |
| `sma.stack.{stack_id}.controller.events` | `cell_id` / `crashed_arbiter_id` | Mesh Controller | Control-plane lifecycle events (`ArbiterCrashedEvent`, `OwnershipEpochFence`). |
| `sma.stack.{stack_id}.deadletter.{service}` | `DeadLetterRecord.event_id` | Meta / mesh consumers | Quarantined poison/exhausted records for `consumer_service`. |

Meta delivers `MeshInternalEvent::SpawnEntity` and `MeshInternalEvent::GameMetaCommand` exclusively over **directly addressed mTLS 1.3 authenticated Meta-to-Arbiter TCP** (`target_arbiter.tcp_endpoint`, cluster-internal CA role-scoped client certs per `NET-03` / `ADR-0006` §2.1, 4-byte `u32` LE length prefix + `WireMessageType::MESH_INTERNAL_EVENT = 20`, **rejected on RUDP**, with Meta durable outbox retry and Arbiter `EventDedupeRing` deduplication on `event_id`). No shared `commands` topic is used.

All Event Bus payloads MUST be encoded using canonical binary framing (`ADR-0004`) and carry a unique `event_id: uuid`. Ordering is guaranteed **per topic partition only**.

---

## 2. Non-Blocking Arbiter Publisher (`NO-IO-01`, `MEM-01`)

1. **Bounded Outbound Channel & Aggregate Per-Tick Budget:** During Steps 2–9 of `tick()`, each pure callback's `ActionOutcome.hard_events` (`vec<HardEventRecord>`, `max_len: 256` per callback) is appended to a per-tick staged batch subject to the aggregate per-tick hard cap **`MAX_TICK_HARD_EVENTS = 4096`** (`MEM-01`), then pushed non-blockingly in Step 11 onto a **bounded** in-memory channel (`publisher_channel_capacity`, default `16384`) to an off-loop publisher worker strictly **before** flushing any outbound RUDP `ActionAck` / `EntityDelta` frames to sockets. The 60Hz loop MUST NEVER block on broker network I/O or disk fsync (`NO-IO-01`).
2. **Saturation Headroom & Pre-Publish Deadline Fencing (`NO-IO-01`, `MEM-02`, `ADR-0007`):** Configure the bounded in-memory channel with reserved single-tick headroom **`high_watermark = publisher_channel_capacity - MAX_TICK_HARD_EVENTS`** (`capacity - 4096`). When queue depth reaches `high_watermark`, the outer host runner samples `publisher_backpressured = true` at Step 0 (recorded in the deterministic replay log, `DET-03`), triggering a fail-closed admission pause that rejects new irreversible external commands with `ActionFailed` (`RejectReason::QueueFull`) while still admitting the in-flight tick's already-produced staged batch (up to `MAX_TICK_HARD_EVENTS`) into the reserved headroom without blocking or dropping. If an extreme burst of autonomous callbacks ever exceeds `MAX_TICK_HARD_EVENTS` or absolute `publisher_channel_capacity` so the tick's batch cannot be enqueued non-blockingly — OR if broker `acks=all` durability for any queued `HardEventRecord` remains unconfirmed for **`>= ARBITER_LEASE_DURATION_MS` (`10000` ms)** — the Arbiter MUST immediately execute **fail-stop irreversible output fencing** strictly **before** flushing any outbound RUDP `ActionAck` / `EntityDelta` frames (halting ticks, dropping staged outbound frames, closing sockets, revoking its producer, discarding unpublished buffers, wiping soft state, and re-registering under a brand-new `arbiter_id`). **Independent off-loop pre-publish deadline check:** immediately before EVERY broker produce call, the off-loop publisher worker itself MUST re-read suspend-aware `host_monotonic_ms` and verify `host_monotonic_ms - rec.enqueued_ms < ARBITER_LEASE_DURATION_MS` AND `host_monotonic_ms - last_acked_sent_monotonic_ms < ARBITER_LEASE_DURATION_MS`; if either expired between ticks, the publisher MUST drop the batch, close/revoke its producer immediately, and signal fail-stop fencing!
3. **Idempotent Producer, Contiguous-Prefix Watermark & Prior-Owner Transfer Durability Barrier:** The off-loop publisher assigns each emitted `HardEventRecord` a strictly monotonic Arbiter-local sequence `1, 2, 3, ...`, drains batches, and produces to `sma.stack.{stack_id}.hard_state` (partitioned by `partition_key`) with broker idempotence enabled and `acks=all`. Because Redpanda guarantees ordering per partition only (`ADR-0002` §2.2), the publisher MUST track in-flight sequences across **all** partitions and advance the atomic non-blocking **`published_hard_event_seq`** strictly as the **highest *contiguous* acknowledged prefix across all partitions** (`next_unacked_seq - 1`, i.e., EVERY emitted record `1 <= k <= published_hard_event_seq` on every partition has received broker `acks=all`; an out-of-order ack for sequence `2` on partition 0 MUST NOT advance `published_hard_event_seq` past an unacknowledged sequence `1` on partition 1!). The host runner samples `published_hard_event_seq` once before Step 1 and records it in the tick replay log (`DET-03`, `../spatial-arbiter/tick-loop.md` §2). Before transferring an entity's `EventDedupeEntry` records via `EntityHandoffMessage::Commit`, `SplitSourceFrozen`, or `MergeSourceFrozen`, the source Arbiter MUST observe recorded `published_hard_event_seq >= required_hard_event_seq`, guaranteeing every prior `HardEventRecord` across all partitions is durably committed on the broker before the destination acquires authority!

---

## 3. At-Least-Once Consumer Durability

Meta Platform services consume `sma.stack.{stack_id}.hard_state` and `sma.stack.{stack_id}.controller.events` using consumer groups with **at-least-once** delivery:

1. **Commit-After-Persist:** A consumer MUST NOT commit its Kafka/Redpanda offset before the corresponding durable Postgres transaction commits.
2. **Shared SQL Idempotency Table (`T2-05` Resolution):** Every consumer service executes `INSERT INTO transactions.idempotency_keys (event_id, consumer_group, processed_at) VALUES ($1, $2, now()) ON CONFLICT (event_id, consumer_group) DO NOTHING` atomically inside its durable Postgres transaction; if zero rows insert, treat as an at-least-once replay and commit offset without re-applying.
3. **Game Plugin Dispatch & Fence-First `OwnershipEpochFence` Lookup (`BOUND-01`, `ADR-0007` §2.3):** Controller **synchronously persists** `OwnershipEpochFence { event_id, stack_id, cell_id, fenced_epoch, new_epoch: fenced_epoch + 1, new_arbiter_id, max_valid_tick }` in PostgreSQL table **`meta.ownership_epoch_fences`** (keyed by `(stack_id, cell_id, fenced_epoch)`) and publishes it to `sma.stack.{stack_id}.controller.events` **before** completing crash or merge cutover so every partition consumer worker observes consistent fences immediately (`cutover_tick - 1` for retiring Merge cell; `last_known_tick + 660` ticks for crash reassignment; **never** fencing a Split parent). Consumers perform **fence-first lookup** keyed strictly by `(stack_id, record.cell_id, record.ownership_epoch)` with **no** cross-cell `current_epoch` comparison: if no fence exists for that tuple, accept; if a fence exists, accept historical backlog with `record.tick <= fence.max_valid_tick` and reject post-cutoff zombie writes with `record.tick > fence.max_valid_tick`. Engine-owned lifecycle events (`ArbiterCrashedEvent`, `OwnershipEpochFence`) are handled by Meta Platform (`crash-recovery.md`). Game-owned `HardEventRecord` payloads (`event_type`, `payload: bytes`) are dispatched opaquely to `handle_hard_event(event_type, payload)` (`../game-plugin/interface.md`).

---

## 4. `DeadLetterRecord` Quarantine Contract

Silent dropping of unprocessable Event Bus records is forbidden (`MEM-02`, `ADR-0002` §2.4). When a consumer encounters a poison/malformed payload or exhausts its retry budget, it MUST publish `DeadLetterRecord` (`../../schemas/engine/envelopes.yaml`) to the service's DLQ topic **before** advancing its consumer offset:

- `event_id: uuid` — Original `HardEventRecord.event_id` (or synthetic UUID if undecodable).
- `source_topic: string` (`max_len: 128`) — Origin topic name.
- `source_partition: i32`, `source_offset: i64` — Exact broker partition and offset coordinates (`ADR-0002` §2.4).
- `consumer_service: string` (`max_len: 64`) — Failing consumer group/service identifier.
- `attempt_count: u16` — Number of processing attempts prior to quarantine.
- `error_code: u16`, `error_message: string` (`max_len: 256`), `failed_unix_us: u64`.
- `original_payload: bytes` (`max_len: 40960`) — Exact raw failing record bytes (sized to carry worst-case `HardEventRecord` and `ArbiterCrashedEvent` frames) for deterministic offline triage and replay.

### 4.1 Bounded Retry Schedule & Non-Blocking DLQ Policy (`T2-05` Resolution)

1. **Retry Budget & Backoff:** Failing transient persistence errors execute **`1` initial attempt + `4` retries** (`5` total attempts, `attempt_count = 1..=5`) separated by **`4` exponential backoff intervals**: **`100 ms`, `500 ms`, `2 s`, `5 s`**. Non-retryable poison/schema-decode errors route to DLQ immediately (`attempt_count = 1`).
2. **Non-Blocking Quarantine Advance:** After exhausting retries (or decoding failure), the consumer MUST publish `DeadLetterRecord` to the DLQ topic, insert a durable row into **`meta.dlq_pending`** keyed on `(stack_id, cell_id, ownership_epoch, event_id, consumer_group)` (with `resolved = false`; crash-refund barriers query stack-wide `WHERE stack_id = $stack_id AND resolved = false` — covering both prior cells/epochs after split/merge/handoff re-dispatch and `(stack_id, 0, 0)` sentinels — while timeout/login refund barriers use the executable multi-stack broker-offset cut in `crash-recovery.md` §1.1 plus global `WHERE resolved = false` across shared PostgreSQL; **if a poison record is too malformed to decode `(cell_id, ownership_epoch)`, insert sentinel `(cell_id = 0, ownership_epoch = 0)`** with deterministic synthetic `event_id = UUIDv5(DLQ_POISON_NS, source_topic || ":" || source_partition || ":" || source_offset)` where `DLQ_POISON_NS = d1a00001-5ea1-4000-8000-000000000001` (live leased `cell_id >= 1` and active `ownership_epoch >= 1`), blocking crash and timeout/login refunds until operator resolution!), flush/ack broker delivery, **commit and advance** the source partition offset (preventing one malformed/poison record from stalling unrelated accounts on that partition), and increment `dlq_quarantined_total`.
3. **Consecutive-DLQ Alerting:** Emitting `>= 10` consecutive `DeadLetterRecord` entries on a single partition fires a high-severity operational alert (`consumer_dlq_burst`) for operator inspection without halting partition consumption unless explicitly tripped by operator intervention.
