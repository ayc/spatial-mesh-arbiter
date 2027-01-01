# Event Bus Partitioning, Consumers & DLQ

- **Status:** Normative (Phase 2)
- **Authority:** [`ADR-0002`](../../decisions/0002-event-bus-redpanda.md), [`ADR-0004`](../../decisions/0004-canonical-binary-wire-encoding.md)
- **Invariants:** `NO-IO-01`, `MEM-01`, `MEM-02`, `DET-03`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`HardEventRecord`](../../schemas/engine/entity_core.yaml), [`DeadLetterRecord`](../../schemas/engine/envelopes.yaml), [`ArbiterCrashedEvent`](../../schemas/engine/envelopes.yaml), [`OwnershipEpochFence`](../../schemas/engine/envelopes.yaml)

---

## 1. Redpanda Topic Architecture (`ADR-0002`)

The durable asynchronous Event Bus uses a **Kafka-compatible streaming API (Redpanda)**. Broker auto-topic-creation MUST be disabled; all topics, ACLs, and retention policies MUST be provisioned explicitly:

| Topic Pattern | Partition Key | Producer | Purpose |
| :--- | :--- | :--- | :--- |
| `hard_state.arbiter.{arbiter_id}` | `HardEventRecord.partition_key` | Arbiter off-tick publisher | Per-Arbiter durable `HardEventRecord` stream; isolates hotspot surge traffic. |
| `arbiter.{arbiter_id}.commands` | `entity_id` / `event_id` | Meta Platform | Asynchronous inbound control/spawn commands targeted at an Arbiter. |
| `controller.mesh.events` | `crashed_arbiter_id` | Mesh Controller | Control-plane lifecycle events (including `ArbiterCrashedEvent`). |
| `deadletter.meta.{service}.hard_state` | `DeadLetterRecord.event_id` | Meta consumers | Quarantined poison/exhausted records for `consumer_service`. |
| `deadletter.mesh.commands` | `DeadLetterRecord.event_id` | Arbiter / mesh consumers | Quarantined poison/exhausted mesh command records. |

All Event Bus payloads MUST be encoded using canonical binary framing (`ADR-0004`) and carry a unique `event_id: uuid`. Ordering is guaranteed **per topic partition only**.

---

## 2. Non-Blocking Arbiter Publisher (`NO-IO-01`, `MEM-01`)

1. **Bounded Outbound Channel:** Inside `tick()`, `ActionOutcome.hard_events` (`vec<HardEventRecord>`, `max_len: 256`) is pushed onto a **bounded, non-blocking** in-memory channel to an off-loop publisher worker. The 60Hz loop MUST NEVER block on broker network I/O or disk fsync (`NO-IO-01`).
2. **Saturation Policy (`MEM-02`):** If the bounded publisher channel reaches capacity under extreme outage, `tick()` MUST NOT block or silently drop durable `HardEventRecord`s: the off-loop publisher spills pending batches to a bounded durable local outbox (capped on disk) and triggers a fail-closed admission pause rejecting further irreversible external commands with `ActionFailed` (`RejectReason::QueueFull`) until backlog drains below watermark.
3. **Idempotent Producer:** The off-loop publisher drains batches and produces to `hard_state.arbiter.{arbiter_id}` with broker idempotence enabled and `acks=all`.

---

## 3. At-Least-Once Consumer Durability

Meta Platform services consume `hard_state.arbiter.{arbiter_id}` and `controller.mesh.events` using consumer groups with **at-least-once** delivery:

1. **Commit-After-Persist:** A consumer MUST NOT commit its Kafka/Redpanda offset before the corresponding durable Postgres transaction commits.
2. **Shared SQL Idempotency Table (`T2-05` Resolution):** Every consumer service executes `INSERT INTO transactions.idempotency_keys (event_id, consumer_group, processed_at) VALUES ($1, $2, now()) ON CONFLICT (event_id, consumer_group) DO NOTHING` atomically inside its durable Postgres transaction; if zero rows insert, treat as an at-least-once replay and commit offset without re-applying.
3. **Game Plugin Dispatch & Durable `OwnershipEpochFence` Cutoff (`BOUND-01`):** Consumers MUST NOT blindly reject `record.ownership_epoch < current_cell_ownership_epoch` (which would drop valid lagged pre-crash or pre-merge backlog). Instead, durable fences are keyed by **`(stack_id, cell_id, fenced_epoch)`** and persisted in PostgreSQL table **`ownership_epoch_fences`** (readable by ALL Meta Event Bus consumer workers across partitions so blue/green stacks never collide on `(cell_id, ownership_epoch)` and every worker observes identical fences!). Controller emits `OwnershipEpochFence { event_id, stack_id, cell_id, fenced_epoch, new_epoch, new_arbiter_id, max_valid_tick }` to `controller.mesh.events` **after** revoking the previous owner's broker producer epoch/credentials (`cutover_tick - 1` for retiring Merge cell or readmission; `last_observed_heartbeat_tick + 660` ticks for crash reassignment, covering lagging catch-up up to 638 ticks during a 10s lease; **never** fencing a Split parent, which retains `(parent_cell_id, parent_ownership_epoch)` while its child starts fresh on `(child_cell_id, child_ownership_epoch = 1)`). Historical records from `e < current_epoch` with `record.tick <= max_valid_tick[stack_id][cell_id][e]` are **ACCEPTED**; post-cutoff zombie writes with `record.tick > max_valid_tick[stack_id][cell_id][e]` are **REJECTED/fenced** before persisting durable writes. Engine-owned lifecycle events (such as `ArbiterCrashedEvent` and `OwnershipEpochFence`) are handled by Meta Platform (`crash-recovery.md`). Game-owned `HardEventRecord` payloads (`event_type`, `payload: bytes`) are dispatched opaquely to `handle_hard_event(event_type, payload)` (`../game-plugin/interface.md`).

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
2. **Non-Blocking Quarantine Advance:** After exhausting retries (or decoding failure), the consumer MUST publish `DeadLetterRecord` to the DLQ topic, flush/ack broker delivery, **commit and advance** the source partition offset (preventing one malformed/poison record from stalling unrelated accounts on that partition), and increment `dlq_quarantined_total`.
3. **Consecutive-DLQ Alerting:** Emitting `>= 10` consecutive `DeadLetterRecord` entries on a single partition fires a high-severity operational alert (`consumer_dlq_burst`) for operator inspection without halting partition consumption unless explicitly tripped by operator intervention.
