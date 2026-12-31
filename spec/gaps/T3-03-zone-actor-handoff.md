# GAP(T3-03): Zone Actor Cross-Arbiter Handoff Schedule

- **Scope:** Engine (`spec/engine/spatial-arbiter/projectiles.md`, `spec/protocols/split.md`, `spec/protocols/merge.md`)
- **Blocking Boids Benchmark?** No (Boids does not spawn `ZoneActor` instances)
- **Legacy Source:** `docs/6-spec-drafts/tier-3-subsystems/03-zone-actor-pulse-mechanics.md`

## Open Questions

1. **Attached-Zone Cross-Boundary Handoff:** When a `ZoneActor` has `attached_entity: Some(entity_id)` and that entity crosses an Arbiter boundary via `EntityHandoffMessage`, whether the zone transfers atomically inside `EntitySnapshot` or via a separate `ZoneHandoffMessage`.
2. **Static Overlapping Zone Geometry:** When a split line bisects an active static `ZoneActor`'s `CollisionGeometry`, whether both Arbiters evaluate pulses independently or only the center-owning Arbiter escalates pulses via `OpaqueRelay` / `GlobalEventEnvelope`.

## Already Locked in Normative Spec

- `ZoneActor` fields (`pulse_interval_ticks`, `ticks_until_next_pulse`, `remaining_duration_ticks`), split/merge snapshot transfer (`SplitSnapshot.zones`, `MergeSnapshot.zones`), and independent per-pulse ascending-`EntityId` geometric overlap checks.
