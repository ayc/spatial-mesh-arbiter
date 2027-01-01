# Version-Line Cutover and Rollback

Keywords **MUST**, **MUST NOT**, **SHOULD**, and **MAY** are normative.

## 1. Contract Binding

Game image transitions MUST follow the canonical `spec-v2` transition contracts (replacing retired `docs-core/04-3-version-line-transition-contract.md`, preserved historically at `engine_docs@e122820`):

- **Live Game Image / data-only rollouts (`data_epoch`):** [`spec/protocols/data-epoch-rollout.md`](../spec/protocols/data-epoch-rollout.md)
- **Binary / engine or VM version-line cutover & rollback (Blue/Green stack replacement):** [`spec/ops/deployment-and-orchestration.md`](../spec/ops/deployment-and-orchestration.md) §5
- **Compiler seam & retired clauses:** [`spec/decisions/0008-compiler-seam-and-primitive-contract.md`](../spec/decisions/0008-compiler-seam-and-primitive-contract.md) (`ADR-0008` §2.1, §4 — post-cutover write compensation is permanently deleted)

## 2. Required Behavior

1. Only one authoritative version line may mutate state at a time (per `data_epoch` or per `stack_id`).
2. Cutover MUST occur at deterministic tick/epoch boundaries (Step 0 SPSC swap for `data_epoch`; staggered Blue/Green login flip + drain for binary upgrades).
3. Rollback MUST be bounded, deterministic, and idempotent-safe (prior-epoch fallback for `data_epoch`; flip login routing back to blue and disconnect green prior to teardown).
4. Rollback MUST preserve durable single-commit equivalence without post-cutover write compensation (`ADR-0008` §4).

## 3. Evidence

Transition/rollback runs MUST emit evidence verified against the active conformance suite under [`conformance/scenarios/`](../conformance/scenarios/) and [`conformance/vectors/`](../conformance/vectors/) (replacing retired `docs-core/05-1-conformance-test-matrix.md`, historical git ref `engine_docs@e122820`).
