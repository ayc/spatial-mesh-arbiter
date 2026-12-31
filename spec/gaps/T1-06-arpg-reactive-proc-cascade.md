# GAP(T1-06): ARPG Reactive Proc & Cascade Depth Ceiling

- **Scope:** ARPG Template (`spec/templates/arpg/` — reactive proc cascades)
- **Blocking Boids Benchmark?** No (`boids-benchmark` has no reactive procs)
- **Legacy Source:** `docs/6-spec-drafts/tier-1-combat/06-reactive-proc-cascade.md`

## Open Questions

1. **Global vs. Configurable `MAX_PROC_DEPTH`:** Whether `MAX_PROC_DEPTH = 1` (`proc_depth == 0` guard) is an immutable ARPG template constant or a hot-patchable Data Epoch parameter.
2. **Reactive Proc Taxonomy:** Complete list of reactive proc categories (thorns, on-hit, on-crit, on-block) and whether all categories share the same `proc_depth` ceiling.
3. **Cross-Boundary Cascade Verification:** Confirm conformance test expectations when Entity A (Arbiter 1) and Entity B (Arbiter 2) both carry reactive thorns.

## Already Locked in Normative Spec

- Cross-Arbiter deferred impacts route through `internal_inbox` and deduplicate via `EventIdempotencyLedger` (`spec/engine/spatial-arbiter/idempotency-ledger.md`, `MEM-01`).
