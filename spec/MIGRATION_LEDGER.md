# Legacy Specification Migration Ledger

> **Retirement Rule:** A legacy file under `docs/` MUST NOT be edited for new normative rules and MAY ONLY be deleted or retired once **every** ledger row referencing it has reached status `MIGRATED` or `RETIRED`. Until then, legacy files remain `FROZEN` (or `ARCHIVED` for `docs/6-spec-drafts/_archived/*`) and may only be consulted for subsystems not yet migrated into `spec/`.

## Status Key

| Status | Meaning |
| :--- | :--- |
| `FROZEN` | Legacy document frozen in `docs/`; not yet migrated into `spec/`. |
| `ARCHIVED` | Historical resolved draft under `docs/6-spec-drafts/_archived/`; retained for decision rationale until retired. |
| `IN_PROGRESS` | Currently being split and rewritten into `spec/` schemas/behavioral specs. |
| `MIGRATED` | Normative content fully ported into `spec/` and validated against `tools/spec-check`. |
| `RETIRED` | Superseded or obsolete; safe to delete from `docs/` once no `FROZEN` rows depend on it. |

---

## Exhaustive Legacy Inventory (`docs/**/*.md` — 58 Files)

| Legacy Path | Lines | Target Phase | Destination Path(s) | Status | Notes |
| :--- | ---: | :--- | :--- | :--- | :--- |
| `docs/0-getting-started/01-quick-start.md` | 58 | Phase 5 (Ops & Tooling) | `spec/ops/local-dev.md` | `FROZEN` | Local container stack & dev workflow; retire once `spec/ops/` covers local setup. |
| `docs/0-getting-started/02-implementation-phases.md` | 60 | Phase 1–5 (Profiles) | `reference/rust/PROFILE.md`, `spec/ops/stack-mandates.md` | `FROZEN` | Rust crate mandates move to `reference/rust/PROFILE.md`; roadmap superseded by `tasks/` cards. |
| `docs/1-architecture/01-core-concepts-and-mesh.md` | 1036 | Phase 1–3 (Engine & Protocols) | `spec/engine/spatial-arbiter/`, `spec/protocols/`, `spec/engine/meta-platform/` | `FROZEN` | Split R-Tree jurisdiction, Ghosts, idempotency ledger, spawn/logout/crash recovery, and Redpanda partitioning. |
| `docs/1-architecture/02-npc-architecture.md` | 499 | Phase 2 (Engine NPC & AI) | `spec/engine/spatial-arbiter/npc-runtime.md`, `spec/engine/ai-node/commander.md` | `FROZEN` | Two-tier NPC model, T0–T3 cadence, interest rings, Commander bindings; game archetypes move to `templates/arpg`. |
| `docs/1-architecture/03-mesh-controller.md` | 456 | Phase 2 (Controller) | `spec/engine/mesh-controller/`, `spec/protocols/split-merge.md`, `spec/protocols/data-epoch.md` | `FROZEN` | R-Tree orchestration, Metronome `SyncHeartbeat`, warm pool, split/merge, Global Event routing. |
| `docs/1-architecture/04-meta-services.md` | 2904 | Phase 3–4 (Meta & ARPG) | `spec/engine/meta-platform/`, `spec/templates/arpg/meta-services.md`, `spec/schemas/sql/` | `FROZEN` | Split engine platform (Identity/Session/Spawn/Event Bus) from ARPG services (Inventory/Loot/Economy/Social). |
| `docs/1-architecture/05-ai-node-protocol.md` | 712 | Phase 2 (AI Sidecar) | `spec/engine/ai-node/protocol.md`, `spec/schemas/engine/ai_node.proto` | `FROZEN` | Strip ARPG fields (`hp`, `resource`, `spells`) per `ADR-0003`; replace with `game_state: bytes` + opaque actions. |
| `docs/1-architecture/06-kinematic-dilation.md` | 300 | Phase 1 (Math & Arbiter) | `spec/engine/spatial-arbiter/kinematic-dilation.md`, `conformance/vectors/dilation_curve.json` | `MIGRATED` | KiDi curve, cross-boundary blend band, Q32.32 formulas, priority event interaction. |
| `docs/1-architecture/07-framework-boundary.md` | 435 | Phase 0–1 (Engine Seam) | `spec/decisions/0003-engine-game-boundary.md`, `spec/engine/game-plugin/interface.md` | `MIGRATED` | Boundary locked by `ADR-0003`; language-neutral `game-plugin` interface ported in Phase 1. |
| `docs/1-architecture/08-edge-p2p-visual-layer.md` | 402 | Phase 3 (Edge Visuals) | `spec/engine/edge-node/p2p-visual-layer.md` | `FROZEN` | Optimistic Edge-to-Edge visual hints vs. authoritative Arbiter state channel. |
| `docs/2-contracts-and-interfaces/01-client-edge-wire-protocol.md` | 775 | Phase 1 (Wire & Edge) | `spec/schemas/engine/client_edge.yaml`, `spec/engine/edge-node/wire-protocol.md` | `FROZEN` | Reconcile `ClientMovementInput`, opaque `META` lane, and `ADR-0004` canonical binary framing. |
| `docs/2-contracts-and-interfaces/02-intent-taxonomy.md` | 171 | Phase 1 (Wire & Templates) | `spec/schemas/engine/intents.yaml`, `spec/schemas/templates/arpg/intents.yaml` | `FROZEN` | Reallocate `u16` hex IDs (`"0x0000"–"0x00FF"` engine, `"0x0100"–"0xFFFF"` game) per `ADR-0003`. |
| `docs/2-contracts-and-interfaces/internal-mesh-types/01-core-primitives.md` | 1093 | Phase 1 (Schemas) | `spec/schemas/engine/*.yaml`, `spec/schemas/templates/arpg/*.yaml` | `FROZEN` | Split `SoftState` into `EntityCore` + `EntityExt`; extract `CombatContext`/`SpellData`/`PrimaryAttributes` to `templates/arpg`. |
| `docs/2-contracts-and-interfaces/internal-mesh-types/02-edge-node-envelopes.md` | 488 | Phase 1 & 4 (Edge & ARPG) | `spec/engine/edge-node/proxy-actor.md`, `spec/schemas/templates/arpg/meta.yaml` | `FROZEN` | Resolves `T2-01`: `RequestLogout` becomes `engine.logout`; 37 ARPG `MetaRequest` variants move to `templates/arpg`. |
| `docs/2-contracts-and-interfaces/internal-mesh-types/03-mesh-arbiter-state.md` | 2037 | Phase 1–2 (Arbiter & Protocols) | `spec/engine/spatial-arbiter/`, `spec/protocols/handoffs.md`, `spec/schemas/engine/arbiter.yaml` | `FROZEN` | Pure 60Hz tick loop, bounded queues/ledgers, game-blind `ProjectileActor`, split/merge/entity handoffs. |
| `docs/2-contracts-and-interfaces/internal-mesh-types/04-hard-state-events.md` | 138 | Phase 3–4 (Meta & ARPG) | `spec/engine/meta-platform/hard-state-publisher.md`, `spec/schemas/templates/arpg/hard_events.yaml` | `FROZEN` | Async Redpanda publisher + `ArbiterCrashedEvent` are engine-owned; loot/death/capture events move to `templates/arpg`. |
| `docs/2-contracts-and-interfaces/internal-mesh-types/05-architecture-summary.md` | 8 | Phase 0 (Invariants) | `spec/invariants.md` | `MIGRATED` | Distilled into `DET-*`, `NO-IO-*`, and `BOUND-*` rules in `spec/invariants.md`. |
| `docs/2-contracts-and-interfaces/internal-mesh-types/README.md` | 15 | Phase 0 (Navigation) | `spec/README.md`, `spec/schemas/META.md` | `MIGRATED` | Replaced by `spec/README.md` and `spec/schemas/META.md`. |
| `docs/3-gameplay-systems/01-rpg-mechanics.md` | 650 | Phase 4 (ARPG Template) | `spec/templates/arpg/rpg-mechanics.md`, `spec/schemas/templates/arpg/stats.yaml` | `FROZEN` | 12 primary + 5 secondary attributes, stat modifier layering, 11-step combat math. |
| `docs/3-gameplay-systems/02-ability-framework.md` | 526 | Phase 4 (ARPG Template) | `spec/templates/arpg/ability-framework.md`, `spec/schemas/templates/arpg/abilities.yaml` | `FROZEN` | `SpellData` lifecycle, damage types, projectile/zone aliases, proc cascade rules. |
| `docs/3-gameplay-systems/03-global-events.md` | 169 | Phase 2 & 4 (Engine + ARPG) | `spec/engine/mesh-controller/global-events.md`, `spec/templates/arpg/global-events.md` | `FROZEN` | Separate Controller spatial escalation/routing (engine) from ARPG AoE combat resolution (template). |
| `docs/3-gameplay-systems/04-npc-and-world-interaction.md` | 161 | Phase 4 (ARPG Template) | `spec/templates/arpg/npc-interactions.md` | `FROZEN` | ARPG NPC archetypes, threat/aggro/leash, contention locks, loot/vendor interactions. |
| `docs/3-gameplay-systems/README.md` | 16 | Phase 4 (ARPG Template) | `spec/templates/arpg/README.md` | `FROZEN` | Reframed as ARPG template index. |
| `docs/4-infrastructure/01-deployment-and-orchestration.md` | 193 | Phase 5 (Ops) | `spec/ops/deployment-and-orchestration.md` | `FROZEN` | Agones warm pool, static CPU pinning, overlay-free UDP, blue/green deployment. |
| `docs/4-infrastructure/02-configuration-registry.md` | 95 | Phase 1 & 5 (Schemas & Ops) | `spec/schemas/engine/config.yaml`, `spec/ops/configuration-registry.md` | `IN_PROGRESS` | `BootConfig` & `LiveConfig` YAML schemas migrated in Phase 1; operational guide moves in Phase 5. |
| `docs/5-testing-and-conformance/01-mini-mesh-conformance.md` | 182 | Phase 2–4 (Conformance) | `conformance/scenarios/README.md`, `spec/templates/boids-benchmark/` | `FROZEN` | Scenarios A–T, Mini-Mesh config profile, Swarm Tester harness. |
| `docs/6-spec-drafts/GAPS_CHECKLIST.md` | 98 | Phase 0–4 (Gap Triage) | `spec/gaps/README.md`, `spec/MIGRATION_LEDGER.md` | `FROZEN` | Master tracker for T0–T4 gaps; open items migrate individually into `spec/gaps/`. |
| `docs/6-spec-drafts/README.md` | 58 | Phase 0 (Gap Process) | `spec/gaps/README.md`, `AGENTS.md` | `FROZEN` | Legacy gap-draft workflow replaced by `spec/gaps/` file-existence convention. |
| `docs/6-spec-drafts/_archived/01-determinism-strategy.md` | 136 | Phase 0 (Archived) | `spec/decisions/0001-deterministic-fixed-point-math.md`, `spec/invariants.md` | `ARCHIVED` | Resolved T0-01 historical reasoning (WAL self-containment, `DET-*`). |
| `docs/6-spec-drafts/_archived/02-dilation-formula.md` | 52 | Phase 0 (Archived) | `spec/engine/spatial-arbiter/kinematic-dilation.md` | `ARCHIVED` | Resolved T0-02 historical reasoning (KiDi corrections). |
| `docs/6-spec-drafts/_archived/03-collision-algorithm.md` | 278 | Phase 0 (Archived) | `spec/engine/spatial-arbiter/physics-and-collision.md` | `ARCHIVED` | Resolved T0-03 historical reasoning (`static_grid`, knockback decay, soft collision). |
| `docs/6-spec-drafts/_archived/04-line-of-sight.md` | 31 | Phase 0 (Archived) | `spec/engine/spatial-arbiter/physics-and-collision.md` | `ARCHIVED` | Resolved T3-04 historical reasoning (`query_segment_aabb`). |
| `docs/6-spec-drafts/tier-1-combat/01-stat-compilation-formulas.md` | 55 | Phase 4 (ARPG Gaps) | `spec/gaps/arpg-stat-compilation-formulas.md` | `FROZEN` | Open gap T1-01 (`templates/arpg` scope). |
| `docs/6-spec-drafts/tier-1-combat/02-distance-falloff-formula.md` | 26 | Phase 4 (ARPG Gaps) | `spec/gaps/arpg-distance-falloff-formula.md` | `FROZEN` | Open gap T1-02 (`templates/arpg` scope). |
| `docs/6-spec-drafts/tier-1-combat/03-combat-resolution-ordering.md` | 227 | Phase 4 (ARPG Gaps) | `spec/gaps/arpg-combat-resolution-ordering.md` | `FROZEN` | Drafting gap T1-03 (`templates/arpg` scope). |
| `docs/6-spec-drafts/tier-1-combat/04-contention-lock-algorithm.md` | 35 | Phase 4 (ARPG Gaps) | `spec/gaps/arpg-contention-lock-algorithm.md` | `FROZEN` | Open gap T1-04 (`templates/arpg` scope). |
| `docs/6-spec-drafts/tier-1-combat/05-stat-caps-and-overflow.md` | 48 | Phase 4 (ARPG Gaps) | `spec/gaps/arpg-stat-caps-and-overflow.md` | `FROZEN` | Open gap T1-05 (`templates/arpg` scope). |
| `docs/6-spec-drafts/tier-1-combat/06-reactive-proc-cascade.md` | 54 | Phase 4 (ARPG Gaps) | `spec/gaps/arpg-reactive-proc-cascade.md` | `FROZEN` | Open gap T1-06 (`templates/arpg` scope). |
| `docs/6-spec-drafts/tier-2-contracts/01-meta-request-scope.md` | 32 | Phase 0 (Settled) | `spec/decisions/0003-engine-game-boundary.md` | `FROZEN` | T2-01 settled by `ADR-0003` (`engine.logout` vs. 37 ARPG `META` payloads); retire after schema migration. |
| `docs/6-spec-drafts/tier-2-contracts/02-offensive-stats-mutability.md` | 23 | Phase 4 (Settled) | `spec/templates/arpg/rpg-mechanics.md` | `FROZEN` | Resolved T2-02 (already not a gap; base stats immutable mid-tick, buffs layer at evaluation). |
| `docs/6-spec-drafts/tier-2-contracts/03-data-epoch-distribution.md` | 47 | Phase 2 (Engine Gaps) | `spec/gaps/data-epoch-distribution.md` | `FROZEN` | Open gap T2-03 (epoch trigger, Meta↔Arbiter sync, mid-resolution semantics). |
| `docs/6-spec-drafts/tier-2-contracts/04-session-lifecycle-and-auth.md` | 52 | Phase 3 (Engine Gaps) | `spec/gaps/session-lifecycle-and-auth.md` | `FROZEN` | Open gap T2-04 (token format, refresh rotation, explicit logout response flow). |
| `docs/6-spec-drafts/tier-2-contracts/05-hard-event-consumption.md` | 56 | Phase 3 (Engine Gaps) | `spec/gaps/hard-event-consumption.md` | `FROZEN` | Open gap T2-05 (offset commit timing vs. Postgres persist, retry/DLQ policy). |
| `docs/6-spec-drafts/tier-2-contracts/06-surrogate-recovery-and-event-spine.md` | 431 | Deferred (Post-v1) | `spec/decisions/0005-v1-arbiter-crash-model.md`, `spec/gaps/T2-06-surrogate-recovery.md` | `FROZEN` | Deferred post-v1 by `ADR-0005` (does not block v1 engine conformance). |
| `docs/6-spec-drafts/tier-2-contracts/07-redpanda-adoption-adr.md` | 98 | Phase 0 (Decisions) | `spec/decisions/0002-event-bus-redpanda.md` | `MIGRATED` | Promoted into `ADR-0002` (Redpanda Event Bus). |
| `docs/6-spec-drafts/tier-3-subsystems/01-projectile-simulation.md` | 50 | Phase 1 & 4 (Engine/ARPG Gaps) | `spec/gaps/projectile-simulation.md` | `FROZEN` | Open gap T3-01 (split engine turn-rate/pierce mechanics from ARPG detonation rules). |
| `docs/6-spec-drafts/tier-3-subsystems/02-ghost-movement-thresholds.md` | 30 | Phase 2 (Engine Gaps) | `spec/gaps/ghost-movement-thresholds.md` | `FROZEN` | Open gap T3-02 (`GhostMovementClass` numeric thresholds). |
| `docs/6-spec-drafts/tier-3-subsystems/03-zone-actor-pulse-mechanics.md` | 43 | Phase 2 & 4 (Engine/ARPG Gaps) | `spec/gaps/zone-actor-pulse-mechanics.md` | `FROZEN` | Open gap T3-03 (pulse entity detection & boundary crossing). |
| `docs/6-spec-drafts/tier-3-subsystems/05-threat-and-leash.md` | 34 | Phase 4 (ARPG Gaps) | `spec/gaps/arpg-threat-and-leash.md` | `FROZEN` | Open gap T3-05 (`templates/arpg` scope). |
| `docs/6-spec-drafts/tier-3-subsystems/06-npc-data-asset-format.md` | 45 | Phase 4 (ARPG Gaps) | `spec/gaps/arpg-npc-data-asset-format.md` | `FROZEN` | Open gap T3-06 (`templates/arpg` scope; engine defines only asset-envelope/tier metadata). |
| `docs/6-spec-drafts/tier-3-subsystems/07-asset-loading.md` | 32 | Phase 2 (Engine Gaps) | `spec/gaps/asset-loading-and-cdn-fallback.md` | `FROZEN` | Open gap T3-07 (checksum algorithm, retry policy, parse failure handling). |
| `docs/6-spec-drafts/tier-3-subsystems/08-dilation-global-event-interaction.md` | 54 | Phase 2 (Engine Gaps) | `spec/gaps/dilation-global-event-interaction.md` | `FROZEN` | Open gap T3-08 (sustained dilation & Global Event scheduling interaction). |
| `docs/6-spec-drafts/tier-3-subsystems/09-recovery-inbox-overflow.md` | 30 | Phase 3 (Engine/ARPG Gaps) | `spec/gaps/recovery-inbox-overflow.md` | `FROZEN` | Open gap T3-09 (`max_unclaimed_entries` bound & eviction/overflow policy). |
| `docs/6-spec-drafts/tier-3-subsystems/10-lfg-matching-lifecycle.md` | 32 | Phase 4 (ARPG Gaps) | `spec/gaps/arpg-lfg-matching-lifecycle.md` | `FROZEN` | Open gap T3-10 (`templates/arpg` scope). |
| `docs/6-spec-drafts/tier-4-testing/01-conformance-pass-fail-criteria.md` | 45 | Phase 2 (Conformance Gaps) | `spec/gaps/conformance-pass-fail-criteria.md` | `FROZEN` | Open gap T4-01 (automated assertions, tolerances, CI gates). |
| `docs/6-spec-drafts/tier-4-testing/02-swarm-tester-spec.md` | 33 | Phase 2 (Template & Testing) | `spec/templates/boids-benchmark/`, `spec/gaps/swarm-tester-spec.md` | `FROZEN` | Open gap T4-02 (Boids driver moves to `templates/boids-benchmark`). |
| `docs/6-spec-drafts/tier-4-testing/03-debug-canvas-spec.md` | 30 | Phase 5 (Tooling Gaps) | `spec/gaps/debug-canvas-spec.md` | `FROZEN` | Open gap T4-03 (debug visualization transport & UI protocol). |
| `docs/README.md` | 42 | Phase 0 (Navigation) | `spec/README.md` | `FROZEN` | Legacy documentation root index; keep until all child docs are `MIGRATED`/`RETIRED`. |
