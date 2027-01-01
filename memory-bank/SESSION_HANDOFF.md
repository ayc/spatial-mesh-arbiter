# Session Handoff

> Live checkpoint only. Branch: `spec-v2-salvage`.

---

## 2027-01-01 — Current Checkpoint (Step 2 Complete)

- **Authority order:** `AGENTS.md` + `spec/schemas/**/*.yaml` (+ `ai_node.proto`, `sql/*.sql`) → `conformance/vectors/**` → `spec/decisions/0001–0008` → `spec/{engine,protocols,templates,ops}/**`. Legacy `docs/` and `docs-core/` are retired.
- **Versions:** `spec_version: "0.1.0-alpha.12"`, `wire_protocol_version: 12`, `game_schema_versions.arpg: 7`.
- **Completed in Step 2:**
  - Engine YAML schemas updated for `P-32` (`SpawnEntityDirective`, `despawn_projectiles`), `P-56` (`instance_id: u32`), `P-08` (`DynamicObstacle`, `SpawnObstacleDirective`, `MAX_DYNAMIC_OBSTACLES_PER_ARBITER = 64`, `DynamicObstacleDelta`, split/merge snapshots & WAL).
  - `spec/schemas/WIRE_LAYOUT_DIGESTS.json` updated with engine `"12"` digest (historical `"8"`–`"11"` preserved).
  - Normative engine/protocol/ops specs updated for `P-32`, `P-52` (`option<bytes>`), `P-56`, `P-08`, Option A2 (`resolve_tick_actions`, `resolve_post_hit_reactions`), `T2-08` (`fenced_arbiter_ids`), `T3-08` (`spec/ops/slo-and-observability.md`), and `T2-07` (`EventTransport`).
  - `spec/decisions/0008-compiler-seam-and-primitive-contract.md` (`ADR-0008`) added mapping `P-01`–`P-66` and `adr/compiler/ADR-0001`–`0007`.
- **Not yet updated (Step 3):** `tools/spec-oracle/`, `conformance/vectors/`, `reference/rust/`, and `reference/blood/` still target `wire_protocol_version: 11`.
- **Worktree note:** `.obsidian/workspace.json` is modified locally and excluded from commits.

## Next Recommended Work

1. Execute Step 3: update `tools/spec-oracle/`, regenerate golden vectors, and update `reference/rust/` & `reference/blood/` for `wire_protocol_version: 12`.
