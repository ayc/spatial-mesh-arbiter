# GAP(T2-06): Surrogate Recovery & Event Spine (Deferred Post-v1)

- **Scope:** Engine (`spec/protocols/arbiter-crash.md`, `spec/decisions/0005-v1-arbiter-crash-model.md`)
- **Blocking v1 Engine or Boids?** **No — explicitly deferred to v2+ by `ADR-0005`.**
- **Legacy Source:** `docs/6-spec-drafts/tier-2-contracts/06-surrogate-recovery-and-event-spine.md`

## Deferred Questions (v2+ Only)

1. Warm surrogate replica WAL replication cadence and failover fencing token semantics.
2. Event-spine checkpoint retention and replay verification across cross-Arbiter handoffs.
3. Zero-rollback entity continuity guarantees during ungraceful Arbiter termination.

## Locked v1 Behavior (`ADR-0005`)

In v1, Arbiter crash recovery is **bounded loss + clean respawn**: the Mesh Controller detects missed heartbeats, re-provisions the lost `Rect`, emits `ArbiterCrashedEvent`, and clients reconnect cleanly without surrogate replay.
