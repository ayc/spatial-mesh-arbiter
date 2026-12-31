# Meta Crash Recovery & Failover

- **Status:** Normative (Phase 2)
- **Authority:** [`ADR-0002`](../../decisions/0002-event-bus-redpanda.md), [`ADR-0005`](../../decisions/0005-v1-arbiter-crash-model.md)
- **Invariants:** `NO-IO-01`, `NET-01`, `NET-02`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`ArbiterCrashedEvent`](../../schemas/engine/envelopes.yaml), [`SessionMapping`](../../schemas/engine/envelopes.yaml)
- **Protocol Definitions:** [`arbiter-crash.md`](../../protocols/arbiter-crash.md), [`edge-crash.md`](../../protocols/edge-crash.md)

---

## 1. v1 Arbiter Crash Model (`ADR-0005`)

In **v1**, Spatial Arbiter crashes are modeled strictly as **bounded-loss (total soft-state loss)** events (`ADR-0005`). Rolling off-host checkpoints and hot-standby surrogate takeovers are permanently out of v1 scope per [`ADR-0005`](../../decisions/0005-v1-arbiter-crash-model.md).

### 1.1 Meta Platform Responsibilities on `ArbiterCrashedEvent`

When the Mesh Controller detects missed `ArbiterHeartbeat` frames and publishes `ArbiterCrashedEvent` to `controller.mesh.events` (`ADR-0002`):

1. **Idempotent Consumption:** Meta Platform's crash-recovery consumer deduplicates by `ArbiterCrashedEvent.event_id` and commits its Redpanda offset only after durable state updates succeed (`event-bus-and-dlq.md`).
2. **Stale `SessionMapping` Teardown:** Meta queries/invalidates all active `SessionMapping` entries referencing `crashed_arbiter_id` (and `affected_entities`), preventing stale reconnect attempts from routing to the dead node.
3. **Game-Template Durable Reconciliation (`BOUND-01`):** Meta notifies template-level durable reconciliation handlers (e.g., pending durable transactions or deferred claims linked to `crashed_arbiter_id` / `last_known_tick`) using opaque `handle_hard_event` hooks so economic/persistent invariants hold despite ephemeral soft-state loss.
4. **Clean Reconnect & Respawn:** Affected players disconnect cleanly and re-enter via the standard Spawn Handshake (`spawn-handshake.md`) at a persistent safe location once the Mesh Controller re-provisions the lost `Rect`.

Full cross-process steps (Controller `AbortPendingHandoffs`, Ghost cleanup, and warm-pool replacement) are normative in [`../../protocols/arbiter-crash.md`](../../protocols/arbiter-crash.md).

---

## 2. Edge Node Crash Failover

Unlike Arbiter crashes, an Edge Node crash preserves all authoritative entity state on the owning Spatial Arbiter:

1. **Detection (`session-manager.md`):** Redis heartbeat expiry (`6s` TTL / `3` missed `2s` beats) marks the Edge Node dead and bulk-transitions its `SessionMapping` records to `Orphaned`.
2. **Arbiter Pause / Fuse:** Meta notifies affected Arbiters via `ControllerCommand::EdgeNodeDead` so they halt wasted downstream `DownstreamPayload` traffic to the dead Edge Node and arm the `60s` wilderness logout fuse (or passive fallback for AI-Node-driven `T0CombatCritical` commander entities).
3. **Fast-Path `ResumeSession`:** When the client reconnects with `AuthRequest { resume_session_id: Some(session_id) }` to a healthy Edge Node within the `300s` orphan grace window, Meta validates the `Orphaned` mapping, updates `SessionMapping.edge_node_id`, and instructs the owning Arbiter to switch downstream RUDP routing and emit a fresh bootstrap `WorldSnapshot`.

Full client/Edge/Arbiter failover sequencing is normative in [`../../protocols/edge-crash.md`](../../protocols/edge-crash.md).

---

## 3. Out-of-Scope Surrogate Recovery (`T2-06` Permanently Closed Under `ADR-0005`)

Warm surrogate WAL replication, `QUARANTINED` cell takeover, and zero-rollback entity continuity across Arbiter crashes are permanently excluded from v1 by [`ADR-0005`](../../decisions/0005-v1-arbiter-crash-model.md) §2.2 and MUST NOT be implemented in v1. Introducing surrogate recovery in a future major version requires an accepted superseding ADR (`ADR-0007+`).
