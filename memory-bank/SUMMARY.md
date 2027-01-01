# Project Status Summary

> Last Updated: 2027-01-01 (Branch: `spec-v2-salvage`)

---

## Unified Architecture (`spec-v2-salvage`)

The repository now consolidates `spec-v2` (from `origin/engine_docs`) with the preserved `docs-game-compiler/` corpus (`P-01`–`P-66`, 125 closed ability sketches) and `adr/compiler/ADR-0001`–`0007`.

**Locked seam:** [`spec/decisions/0008-compiler-seam-and-primitive-contract.md`](../spec/decisions/0008-compiler-seam-and-primitive-contract.md) (`ADR-0008`) locks `spec-v2`'s `GamePlugin` (with Option A2 hooks `resolve_tick_actions` + `resolve_post_hit_reactions`), `ActionOutcome`, `q32_32`, `u64` `EntityId`, `data_epoch` live rollout, and Blue/Green deploys (`wire_protocol_version: 12`, `game_schema_versions.arpg: 7`).

---

## Completed Milestones

- **Spec migration (`spec/`):** 100% migration from legacy `docs/` (`spec/MIGRATION_LEDGER.md`); `spec/gaps/` empty.
- **Step 2 Spec Salvage (`wire_protocol_version: 12`):**
  - `P-32`: extended `SpawnEntityDirective` (`entity_id == 0` bit-63 transient ID) + `ActionOutcome.despawn_projectiles`.
  - `P-52`: `filter_ext_for_observer -> option<bytes>` true stealth suppression.
  - `P-56`: stateless `instance_id: u32` across engine state, wire types, queries, sweeps, and interest management.
  - `P-08`: bounded `DynamicObstacle` (`MAX_DYNAMIC_OBSTACLES_PER_ARBITER = 64`), `SpawnObstacleDirective`, split/merge snapshots/WAL, and `MeshInternalEvent::DynamicObstacleDelta`.
  - Option A2 hooks: `resolve_tick_actions` (Step 5) and `resolve_post_hit_reactions` (Step 8b).
  - `ADR-0008` written and March–April deltas folded (`T2-08` `fenced_arbiter_ids` + WAL note, `T3-08` `DILATION_FLOOR_SUSTAINED` in `spec/ops/slo-and-observability.md`, `T2-07` `EventTransport` mock seam).
- **Compiler compatibility audit:** Closed (`125 Complete / 0 Supported / 0 Partial / 0 Blocked`).

---

## Next Steps

- **Step 3:** Update `tools/spec-oracle/`, regenerate `conformance/vectors/`, and align `reference/rust/` and `reference/blood/` with `wire_protocol_version: 12`.
