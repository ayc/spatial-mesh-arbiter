# GAP(T3-05): ARPG NPC Threat Table & Leash Mechanics

- **Scope:** ARPG Template (`spec/templates/arpg/` — NPC threat, aggro & leash)
- **Blocking Boids Benchmark?** No (`boids-benchmark` has no NPC threat or leashing)
- **Legacy Source:** `docs/6-spec-drafts/tier-3-subsystems/05-threat-and-leash.md`

## Open Questions

1. **Threat Generation & Decay Formulas:** Exact `q32_32` damage-to-threat and healing-to-threat multipliers, taunt flat bonuses, recent-aggro window (ticks), and per-tick threat decay rate.
2. **Leash Boundary & Return State:** Whether leash distance is measured from spawn origin or nearest patrol waypoint, and whether returning NPCs become invulnerable, reset HP immediately, and clear threat tables.
3. **Target Swap Hysteresis & Tie-Breaking:** Percentage threshold (e.g., `10%`) required to pull boss aggro from the current target and deterministic tie-breaking (`EntityId` ascending) when threat values match.

## Already Locked in Normative Spec

- Engine-level NPC runtime tiers (`Tier0`–`Tier3`), cadence throttling, and AI Node sidecar proposals are locked in `spec/engine/spatial-arbiter/npc-runtime.md` and `spec/engine/ai-node/protocol.md` (`DET-02`, `BOUND-01`).
