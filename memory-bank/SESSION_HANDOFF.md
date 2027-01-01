# Session Handoff

> Live checkpoint only. Branch: `spec-v2-salvage`.

---

## 2027-01-01 — Current Checkpoint (Step 3 Complete / Step 4 Salvage PR)

- **Authority order:** `AGENTS.md` + `spec/schemas/**/*.yaml` (+ `ai_node.proto`, `sql/*.sql`) → `conformance/vectors/**` → `spec/decisions/0001–0008` → `spec/{engine,protocols,templates,ops}/**`. Legacy `docs/` and `docs-core/` are retired.
- **Versions:** `spec_version: "0.1.0-alpha.12"`, `wire_protocol_version: 12`, `game_schema_versions.arpg: 7`.
- **Verified at wire v12 (`0.1.0-alpha.12`):** `spec/`, `conformance/vectors/` (16 golden vector files), and `tools/` (`spec-check/check.py`, `spec-oracle/oracle.py`, `sim_composition.py`, `test_mutants.py`).
- **Completed in Steps 2–3:**
  - Engine YAML schemas updated for `P-32` (`SpawnEntityDirective`, `despawn_projectiles`), `P-56` (`instance_id: u32`), `P-08` (`DynamicObstacle`, `SpawnObstacleDirective`, `MAX_DYNAMIC_OBSTACLES_PER_ARBITER = 64`, `DynamicObstacleDelta`, split/merge snapshots & WAL).
  - `spec/schemas/WIRE_LAYOUT_DIGESTS.json` updated with engine `"12"` digest (historical `"8"`–`"11"` preserved).
  - Normative engine/protocol/ops specs updated for `P-32`, `P-52` (`option<bytes>`), `P-56`, `P-08`, Option A2 (`resolve_tick_actions`, `resolve_post_hit_reactions`), `T2-08` (`fenced_arbiter_ids`), `T3-08` (`spec/ops/slo-and-observability.md`), and `T2-07` (`EventTransport`).
  - `spec/decisions/0008-compiler-seam-and-primitive-contract.md` (`ADR-0008`) added mapping `P-01`–`P-66` and `adr/compiler/ADR-0001`–`0007`.
  - `tools/spec-oracle/oracle.py`, `tools/spec-check/check.py`, `tools/spec-oracle/test_mutants.py`, and `conformance/vectors/wire_frames/{engine_frames,pilot_frames}.json` updated and verified at wire v12.
- **Reference slices baseline:** `reference/rust/` and `reference/blood/` remain Phase 3/4 **v1** reference slices (`WIRE_PROTOCOL_VERSION = 1`) queued for a dedicated v1→v12 catch-up PR.
- **Worktree note:** `.obsidian/workspace.json` is modified locally and excluded from commits.

## Next Recommended Work

1. Open and merge the Step 4 salvage PR targeting `engine_docs`.
2. Execute Phase 2 per [`roadmap/`](../roadmap/README.md) (non-normative Phase 2 planning: Track 2A `v1`→`wire v12` reference catch-up, Track 2B Ability DSL/IR & VM slice, Track 2C live `data_epoch` scenarios).
