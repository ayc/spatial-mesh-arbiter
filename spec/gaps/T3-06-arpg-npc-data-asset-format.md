# GAP(T3-06): ARPG NPC Data Asset Format & Spawn Rules

- **Scope:** ARPG Template (`spec/templates/arpg/` — NPC asset schema & spawn definitions)
- **Blocking Boids Benchmark?** No (`boids-benchmark` spawns entities via test harness)
- **Legacy Source:** `docs/6-spec-drafts/tier-3-subsystems/06-npc-data-asset-format.md`

## Open Questions

1. **NPC Definition Schema:** Canonical file format and fields inside the Data Epoch opaque game-asset bundle for NPC archetypes, base stats, abilities, and per-archetype orphan TTLs.
2. **Spawn & Patrol Definitions:** Data schema for spawn points, wave composition, respawn timers, conditional triggers, and patrol waypoint sequences.
3. **Meta Compilation Pipeline:** How Meta Platform / asset build tools compile raw NPC definition files into the opaque `game_ext` stat blobs loaded during spawn.

## Already Locked in Normative Spec

- Engine Data Epoch transport, SHA-256 verification, and atomic off-tick SPSC swap of opaque game-asset bytes are locked in `spec/engine/mesh-controller/data-epoch.md` and `spec/protocols/data-epoch-rollout.md` (`BOUND-01`).
- Engine NPC runtime tiers and orphan TTL handling are locked in `spec/engine/spatial-arbiter/npc-runtime.md`.
