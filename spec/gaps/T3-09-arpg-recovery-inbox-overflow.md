# GAP(T3-09): ARPG Recovery Inbox Overflow & Expiry Rules

- **Scope:** ARPG Template (`spec/templates/arpg/` — Meta inventory & Recovery Inbox)
- **Blocking Boids Benchmark?** No (`boids-benchmark` has no inventory or Recovery Inbox)
- **Legacy Source:** `docs/6-spec-drafts/tier-3-subsystems/09-recovery-inbox-overflow.md`

## Open Questions

1. **Claim-When-Full Behavior:** What happens when a player claims a Recovery Inbox item (crash refund, deferred loot, auction purchase, GM comp) while inventory is full (keep in inbox, force-overflow slot, or block claim).
2. **Inbox Capacity & Expiry Interaction:** Maximum per-character inbox entry cap (`MEM-01`) and whether the 30-day retention timer pauses or expires if an item remains unclaimable due to a full inventory.
3. **Client Notification:** How Meta responses notify the client when new claimable Recovery Inbox entries arrive.

## Already Locked in Normative Spec

- Opaque `ClientLane::Meta` routing and `EdgeEnvelope::MetaResponse` framing are locked in `spec/schemas/engine/client_wire.yaml` and `spec/engine/edge-node/wire-protocol.md` (`BOUND-01`).
- Redpanda `HardEventRecord` durability and transactional `PendingTransaction` outbox rules are locked in `spec/engine/meta-platform/event-bus-and-dlq.md`.
