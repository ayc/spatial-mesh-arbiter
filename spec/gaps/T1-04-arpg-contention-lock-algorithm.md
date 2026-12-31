# GAP(T1-04): ARPG World Interaction Contention Lock Algorithm

- **Scope:** ARPG Template (`spec/templates/arpg/` — loot & objective interaction locks)
- **Blocking Boids Benchmark?** No (`boids-benchmark` has no interactable world objects)
- **Legacy Source:** `docs/6-spec-drafts/tier-1-combat/04-contention-lock-algorithm.md`

## Open Questions

1. **Deterministic Winner Tie-Breaker:** When multiple proposals contend for the same single-winner object in the same tick, whether winner selection uses ascending `EntityId` drain order or a deterministic hash of `(entity_id, target_id, current_tick)`.
2. **Lock Duration & Cross-Boundary Contention:** Whether the lock spans one tick or an interaction cast window, and whether cross-boundary objects near a cell seam require an `internal_inbox` claim relay.
3. **Party Loot Mode Interaction:** Confirm whether `NeedGreed` and `MasterLoot` bypass the Arbiter contention lock and delegate distribution to Meta Platform.

## Already Locked in Normative Spec

- External proposals drain deterministically in ascending `EntityId` order per `spec/engine/spatial-arbiter/tick-loop.md` (`DET-02`).
- Every discrete non-movement proposal receives exactly one terminal outcome (`ActionApplied` or `ActionFailed`) from the owning Arbiter (`NET-01`).
