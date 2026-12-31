# GAP(T3-10): ARPG LFG Matching Acceptance Lifecycle

- **Scope:** ARPG Template (`spec/templates/arpg/` — LFG matchmaking state machine)
- **Blocking Boids Benchmark?** No (`boids-benchmark` has no matchmaking or parties)
- **Legacy Source:** `docs/6-spec-drafts/tier-3-subsystems/10-lfg-matching-lifecycle.md`

## Open Questions

1. **Ready-Check Flow & Timeout:** Whether `LfgMatchFound` requires explicit player accept/decline confirmation (and exact timeout duration) or auto-forms the party immediately.
2. **Decline / Disconnect Handling:** Whether a single player declining or disconnecting during the acceptance window dissolves the match or re-queues only the missing slot while preserving priority.
3. **Group Binding & Transfer:** Exact sequence for binding the formed party and initiating spawn/teleport into the target instance or world coordinates.

## Already Locked in Normative Spec

- Opaque `ClientLane::Meta` transport (`ClientEnvelope` / `EdgeEnvelope::MetaResponse`) and session lifecycle rules are locked in `spec/schemas/engine/client_wire.yaml` and `spec/engine/meta-platform/session-manager.md` (`BOUND-01`).
