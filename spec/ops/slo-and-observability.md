# SLOs, Metrics & Observability

- **Status:** Normative (Ops, Folds `T3-08` Delta)
- **Authority:** [`ADR-0005`](../decisions/0005-v1-arbiter-crash-model.md), [`ADR-0007`](../decisions/0007-v1-composition-simplifications.md), [`ADR-0008`](../decisions/0008-compiler-seam-and-primitive-contract.md)
- **Invariants:** `DET-04`, `NO-IO-01`, `MEM-01`, `MEM-02`
- **Related Specs:** [`../engine/spatial-arbiter/tick-loop.md`](../engine/spatial-arbiter/tick-loop.md), [`../engine/spatial-arbiter/kinematic-dilation.md`](../engine/spatial-arbiter/kinematic-dilation.md), [`../engine/mesh-controller/global-events.md`](../engine/mesh-controller/global-events.md), [`deployment-and-orchestration.md`](deployment-and-orchestration.md)

---

## 1. Core Engine SLO Targets

| Signal | Target / Threshold | Notes |
| :--- | :--- | :--- |
| **Tick cadence** | `60` Hz (`16666` us budget) | Every tick executes all phases (`DET-04`); no frame skipping. |
| **Arbiter lease renewal** | `< 10000` ms (`ARBITER_LEASE_DURATION_MS`) | Exceeding `10` s triggers fail-stop irreversible output fencing (`ADR-0007`). |
| **Controller dead declaration** | `12000` ms (`CONTROLLER_REASSIGN_LEASE_MS`) | `2000` ms safety margin over Arbiter fail-stop lease. |
| **Dynamic obstacle cap** | `<= 64` (`MAX_DYNAMIC_OBSTACLES_PER_ARBITER`) | Explicit reject/fail-closed on overflow (`MEM-01`, `ADR-0008` `P-08`). |
| **Monotonic ID lease headroom** | `< 2^30` (`1_073_741_824`) | Page operators before approaching `2^31` ceiling (`meta.id_leases`). |

---

## 2. Sustained Dilation Alert (`T3-08`)

Per [`global-events.md`](../engine/mesh-controller/global-events.md) §3, sustained low `dilation_factor` MUST NOT bypass `min_cell_size` or skip ticks. Instead, operators intervene when a cell remains pinned at the dilation floor:

- **Threshold:** `sustained_dilation_intervention_ticks: 1800` (`30` seconds at `60` Hz).
- **Alert ID:** `DILATION_FLOOR_SUSTAINED` (fires when `dilation_factor == live_config.dilation.minimum_dilation_factor` for `>= 1800` consecutive ticks).
- **Recommended Operator Actions:** Verify whether the cell is at `min_cell_size`, inspect `entity_count` / hotspot player clustering, and check Event Bus publisher backpressure metrics before adjusting `DilationConfig`.

---

## 3. Required Telemetry & Alerts

- **`tick_duration_us` (histogram):** Wall elapsed time outside pure `tick()` (`NO-IO-01`).
- **`dilation_factor` (gauge):** Current cell KiDi factor (mirrored to clients via `DownstreamPayload::DilationTelemetry`).
- **`overflow_drop_count` / `merge_overflow_drop_count` (counters):** Any non-zero increment pages on-call (`MEM-01`, `MEM-02`).
- **`dynamic_obstacle_count` / `dynamic_obstacle_reject_count` (gauge/counter):** Tracks `P-08` capacity utilization and fail-closed rejects.
- **`dlq_quarantined_total` & `consumer_dlq_burst`:** `>= 10` consecutive `DeadLetterRecord` entries on one partition triggers high-severity alerting.
- **`fenced_arbiter_count` (gauge):** Non-zero entries in `fenced_arbiter_ids` pending `UpdateNeighbors` cleanup (`T2-08`).
