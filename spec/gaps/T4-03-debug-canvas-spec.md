# GAP(T4-03): Real-Time 2D Debug Canvas Protocol & UI Spec

- **Scope:** Tooling / Conformance Observability (`conformance/scenarios/`, local dev tooling)
- **Blocking Boids Benchmark?** No (headless conformance scenarios A–T assert programmatically without a GUI)
- **Legacy Source:** `docs/6-spec-drafts/tier-4-testing/03-debug-canvas-spec.md`

## Open Questions

1. **Telemetry Stream & Transport:** Read-only transport and message format for streaming live R-Tree cell bounds, `EntityCore` positions, border Ghost zones, projectile tracks, and per-cell `dilation_factor` from Controller/Arbiters without perturbing the 60Hz `tick()` loop (`NO-IO-01`).
2. **Visualization Layers & Controls:** Required visual overlays (cell boundaries, `combat_radius`/`visible_radius` rings, cross-boundary dilation blend bands, handoff state) and interactive controls (pan/zoom, entity inspection, replay scrubbing).
3. **Deployment Scope & Framework:** Whether the debug canvas runs strictly as an out-of-process local/staging web or native viewer consuming read-only snapshots.

## Already Locked in Normative Spec

- Pure 60Hz Arbiters MUST NOT perform blocking I/O or acquire shared locks (`NO-IO-01`, `NO-IO-02`).
- Headless conformance Scenarios A–T and local `/test-control` replay/fault hooks are locked in `conformance/scenarios/README.md` and `spec/decisions/0006-transport-and-spec-versioning.md`.
