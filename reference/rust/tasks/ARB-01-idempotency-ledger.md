---
id: ARB-01
profile: arbiter
depends_on: []
blocked_by: []
invariants: ["DET-02", "DET-03", "MEM-01", "MEM-02", "NO-IO-01"]
read:
  - AGENTS.md
  - reference/rust/PROFILE.md
  - spec/invariants.md
  - spec/schemas/engine/primitives.yaml
  - spec/schemas/engine/config.yaml
  - conformance/vectors/idempotency_ledger.json
write:
  - reference/rust/crates/mesh-arbiter/src/idempotency_ledger.rs
verify: "cargo test --manifest-path reference/rust/Cargo.toml -p mesh-arbiter --test conformance_idempotency_ledger && cargo clippy --manifest-path reference/rust/Cargo.toml -p mesh-arbiter -- -D warnings && python3 tools/spec-check/check.py"
---

# ARB-01 (Rust): Bounded Event Idempotency Ledger

## Goal

Implement the 60-tick ring `EventIdempotencyLedger` (`MAX_EVENT_AGE_TICKS` / `BootConfig.max_event_age_ticks` and `BootConfig.idempotency_bucket_capacity`) with fail-closed overflow tracking and H+T split/merge bucket union saturation.

## Acceptance Criteria

1. **Bounded Ring & Purity (`MEM-01`, `NO-IO-01`):** Fixed `horizon` ring of `LedgerBucket`s using ordered/deterministic structures (`DET-02`), zero I/O, clocks, or locks.
2. **Duplicate Precedes Overflow:** `try_record` returns `Expired` if `current_tick >= impact_tick && current_tick - impact_tick >= horizon`. Otherwise `Duplicate` is checked **before** `saturated_fail_closed` or `bucket_capacity` rejection.
3. **Fail-Closed Saturation (`MEM-02`):** On capacity overflow, latch `saturated_fail_closed = true`, increment `overflow_drop_count`, and return `LedgerInsertResult::Overflow` until `on_tick_start(current_tick)` rotates and clears `current_tick % horizon`.
4. **H+T Merge-Union Saturation:** `merge_bucket_snapshot` iterates `entries` in strictly ascending `(impact_id, target_id)` order (`DET-02`), increments `merge_overflow_drop_count` on overflow, propagates `source_saturated`, and passes all `steps` and `merge_overflow_scenario_H_plus_T` in `conformance/vectors/idempotency_ledger.json`.

## Stop Rule

If any ledger field, expiry boundary (`>=` vs `>`), or merge-saturation rule is ambiguous or contradicts `conformance/vectors/idempotency_ledger.json`, **STOP** and report a `GAP(...)`.
