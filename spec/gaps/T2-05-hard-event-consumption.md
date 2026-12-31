# GAP(T2-05): Hard-Event Consumer Commit & Quarantine Policy

- **Scope:** Engine (`spec/engine/meta-platform/event-bus-and-dlq.md`)
- **Blocking Boids Benchmark?** No (Boids emits no durable hard-state events)
- **Legacy Source:** `docs/6-spec-drafts/tier-2-contracts/05-hard-event-consumption.md`

## Open Questions

1. **Max Retry Count & Backoff:** Exact retry limit and backoff schedule before a failing consumer routes a record into `DeadLetterRecord` on `deadletter.<service>.<source_topic>`.
2. **Per-Service Idempotency Table Schema:** Whether the engine mandates a shared SQL `processed_events(event_id, processed_at)` helper schema or delegates dedupe table layout to each consumer service.
3. **Poison-Pill Circuit Breaker:** Whether consecutive DLQ writes pause the consumer partition or continue advancing offsets.

## Already Locked in Normative Spec

- Redpanda event bus (`ADR-0002`), at-least-once delivery, per-partition ordering, commit-after-durable-persist, and `DeadLetterRecord` wire shape (`spec/schemas/engine/envelopes.yaml`).
