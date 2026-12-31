# GAP(T1-03): ARPG Combat Modifier Pipeline & Proc Ordering

- **Scope:** ARPG Template (`spec/templates/arpg/` — `apply_combat_math` modifier pipeline)
- **Blocking Boids Benchmark?** No (`boids-benchmark` has no modifier pipeline or procs)
- **Legacy Source:** `docs/6-spec-drafts/tier-1-combat/03-combat-resolution-ordering.md`

## Open Questions

1. **Full Modifier Classification & Step Order:** Finalize the 13-step expansion of `apply_combat_math` placing `Immunity`, `Absorption`, `Amplification`, `Reduction`, and `Threshold` modifiers alongside evasion, falloff, conditionals, block, resistance/penetration, and HP application.
2. **Blocked-Hit On-Hit Procs & Lifesteal Timing:** Decide whether on-hit procs fire when a hit is blocked (non-zero reduced damage) and whether lifesteal resolves immediately after HP application or as an on-hit proc.
3. **Per-Entity Proc Cap:** Whether to enforce a hard maximum number of on-hit, on-crit, and on-kill procs per entity to bound per-tick work (`MEM-01`).

## Already Locked in Normative Spec

- Tick-level execution order (status ticks -> `internal_inbox` drain -> coalesced `external_inbox` drain in ascending `EntityId` order) is locked in `spec/engine/spatial-arbiter/tick-loop.md` (`DET-02`).
- Cross-Arbiter impacts deduplicate via `EventIdempotencyLedger` (`spec/engine/spatial-arbiter/idempotency-ledger.md`).
