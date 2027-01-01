# Live Data Epoch Distribution & Atomic Swap

- **Status:** Normative (Resolves `T2-03` & `T3-07`)
- **Invariants:** `DET-01`, `DET-02`, `DET-03`, `DET-04`, `NO-IO-01`, `NO-IO-02`, `MEM-01`, `NET-04`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`DataEpochManifest` / `ControllerCommand::PrepareDataEpoch` / `ArbiterHeartbeat`](../../schemas/engine/envelopes.yaml), [`BootConfig` / `LiveConfig`](../../schemas/engine/config.yaml), [`ActionProposal`](../../schemas/engine/envelopes.yaml)
- **Related Specs:** [`../../protocols/data-epoch-rollout.md`](../../protocols/data-epoch-rollout.md), [`../spatial-arbiter/tick-loop.md`](../spatial-arbiter/tick-loop.md), [`../spatial-arbiter/ingress-and-buckets.md`](../spatial-arbiter/ingress-and-buckets.md), [`global-events.md`](global-events.md)

---

## 1. Purpose

A **Data Epoch** (`data_epoch: u32`) uniquely identifies a versioned bundle of live configuration (`LiveConfig`), static obstacle maps, and game-template data assets. Live updates must roll out across running Spatial Arbiters, Edge Nodes, and AI Nodes without restarting processes, blocking the 60Hz loop (`NO-IO-01`), or mixing incompatible balance versions mid-flight.

This specification resolves both `T2-03` (operator/CD trigger, transport URIs, checksum verification, and rollout failure handling) and `T3-07` (bounded off-tick loader retry policy, SPSC handoff queue, and atomic swap safety). Full cross-process rollout choreography lives in [`../../protocols/data-epoch-rollout.md`](../../protocols/data-epoch-rollout.md).

---

## 2. Authenticated Trigger & `DataEpochManifest` (`T2-03`)

1. **Authorized operator / CD trigger:** Only an authenticated operator CLI or CI/CD control-plane client presenting valid operator credentials (mTLS / signed admin token) may initiate a new Data Epoch on the Mesh Controller.
2. **Monotonic, sequential & retention-capped rollout rule:** The Controller MUST reject any requested `new_epoch <= current_data_epoch` (duplicate/rollback triggers require publishing a new strictly higher `new_epoch` pointing at the desired prior artifact), MUST allow **at most one active Data Epoch rollout in flight at a time**, and MUST reject `PrepareDataEpoch` with `EpochRetentionFull` if all **`MAX_RETAINED_DATA_EPOCHS = 4`** retained epoch slots on any active Arbiter remain pinned (nonzero refcount).
3. **Manifest record (`envelopes.yaml`):** The Controller broadcasts `ControllerCommand::PrepareDataEpoch { manifest }` over TCP to every `Allocated` and `Ready` Arbiter:

| Field | Type | Constraint |
| :--- | :--- | :--- |
| `new_epoch` | `u32` | Strictly increasing version identifier. |
| `asset_uri` | `string` (`max_len: 512`) | MUST use scheme `file://` (local/mounted test & staging bundles) or `https://` (authenticated/immutable CDN artifacts). Other schemes (`http://`, `ftp://`, etc.) MUST be rejected immediately. |
| `sha256` | `array<u8, 32>` | Expected raw SHA-256 digest of the downloaded asset bytes. |

---

## 3. Off-Tick Download Worker & Retry Policy (`T3-07`)

Because disk and HTTPS fetches violate `NO-IO-01`, each Arbiter delegates `PrepareDataEpoch` immediately from Step 2 of [`tick-loop.md`](../spatial-arbiter/tick-loop.md) to a dedicated **off-tick loader worker** via a non-blocking handoff. The 60Hz `tick()` loop never blocks on network or filesystem I/O.

### 3.1 Download, Retry & Backoff Schedule

The worker executes up to **3 retries** (4 total attempts: initial attempt + 3 retries) with fixed backoff intervals:

| Attempt | Wait Before Attempt | Failure Behavior |
| ---: | ---: | :--- |
| **1 (initial)** | `0 ms` | Retry on transient I/O or 5xx/timeout error. |
| **2 (retry 1)** | `100 ms` | Retry on transient error. |
| **3 (retry 2)** | `500 ms` | Retry on transient error. |
| **4 (retry 3)** | `2000 ms` | Terminal failure: abort rollout of `new_epoch`; emit error metric/alert. |

Non-retryable errors (unsupported URI scheme, SHA-256 checksum mismatch, or schema/parse error) abort immediately without wasting retry attempts.

### 3.2 Mandatory Verification Gates

Before staging any asset bundle for the simulation loop, the worker MUST verify in order:

1. **Size bound:** Enforce a deployment-configured maximum bundle byte size (`MEM-01`) during streaming read.
2. **SHA-256 checksum:** Compute SHA-256 over the exact fetched bytes and compare constant-time against `manifest.sha256`. Any mismatch rejects the bundle immediately.
3. **Canonical decode & validation:** Parse `LiveConfig` overrides (confirming `curve_exponent ∈ {1, 2, 3}`, `minimum_dilation_factor > 0`, `combat_radius <= visible_radius`, valid `q32_32` bounds), static geometry map updates, and the linked game template's opaque asset payload validator.

### 3.3 Bounded SPSC Handoff Queue (cap = 2)

Parsed, validated epoch bundles pass from the off-tick loader worker to the 60Hz Arbiter thread through a **lock-free, bounded single-producer single-consumer (SPSC) queue with capacity `2`** (`MEM-01`, `NO-IO-02`):

- No mutexes or blocking sends are permitted on either side.
- If the queue is full (2 validated epochs already awaiting drain), the producer applies non-blocking backpressure (keeping the newest staged bundle or failing enqueue explicitly and reporting a warning metric; never blocking or allocating unboundedly).

---

## 4. Atomic Swap in `tick()` & Safe Fallback

At **Step 0** of every 60Hz tick ([`tick-loop.md`](../spatial-arbiter/tick-loop.md)), the Arbiter performs a non-blocking drain of the SPSC queue and opportunistic idle-entity re-pinning:

1. **Atomic pointer/handle swap & idle re-pinning:** Replace the active epoch handle (`current_data_epoch`, `LiveConfig`, and parsed immutable game-asset handle) atomically at the Step 0 tick boundary. Without inspecting opaque `game_ext` bytes (`BOUND-01`), query `entity_retained_data_epochs(entity_id, ext)` / `can_repin_data_epoch(entity_id, ext, pinned_epoch, target_epoch)` ([`../game-plugin/interface.md`](../game-plugin/interface.md)); whenever an entity has no owned projectiles and the plugin permits re-pinning, atomically re-pin `EntityCore.pinned_data_epoch = active_data_epoch` so retained epochs drain naturally.
2. **Heartbeat confirmation:** The next `ArbiterHeartbeat` reports both `data_epoch` and `retained_data_epochs` (`max_len: 4`) back to the Mesh Controller so rollout convergence and pinned-slot occupancy are observable across the fleet.
3. **Safe fallback on failure:** If fetching, checksum verification, or parsing fails after retries exhaust, the Arbiter **MUST retain the previous active `data_epoch`** unchanged, send `ArbiterControlMessage::DataEpochLoadFailed { epoch, reason }`, emit a `data_epoch_prepare_failed` event/metric, and continue simulating at 60Hz without crash or pause.
4. **Epoch-pinned opaque game payloads & on-demand manifest fetch:**
   - Every `EntityCore` (`pinned_data_epoch`), `ActionProposal`, `ProjectileActor`, `ZoneActor`, `GlobalEventRequest`, and `GlobalEventEnvelope` carries its originating `data_epoch: u32`.
   - Proposals with `proposal.data_epoch < current_data_epoch` fail closed with `ActionFailed` (`RejectReason::DataEpochMismatch`); newer proposals buffer up to `MAX_EVENT_AGE_TICKS` per [`../spatial-arbiter/ingress-and-buckets.md`](../spatial-arbiter/ingress-and-buckets.md) §4.
   - Scheduled `GlobalEventEnvelope` entries execute under their pinned `data_epoch` using the active bundle or any retained handle in the bounded `MAX_RETAINED_DATA_EPOCHS = 4` table (§5, [`global-events.md`](global-events.md) §2.3); if an Arbiter reboots/joins missing a historical artifact, it sends `ArbiterControlMessage::FetchDataEpochManifest { epoch }`, receives `ControllerCommand::DataEpochManifestResponse { epoch, manifest }`, and fetches/verifies it off-tick (`NO-IO-01`), rejecting via `DataEpochLoadFailed` if unavailable or invalid.
   - Game-template assets inside the bundle remain opaque bytes to the engine core (`BOUND-01`); only the linked game template interprets its versioned internal payload schema (`game_schema_version`).

---

## 5. Bounded Reference-Counted Old-Epoch Retention (`MAX_RETAINED_DATA_EPOCHS = 4`)

After swapping from `previous_active_epoch` to `new_epoch` (even across non-consecutive numeric jumps such as `5 -> 7`), an Arbiter **MUST** maintain a bounded reference-counted epoch table capped at **`MAX_RETAINED_DATA_EPOCHS = 4`** retaining read-only handles for every older `data_epoch` still referenced by any live `EntityCore.pinned_data_epoch`, `ProjectileActor`, `ZoneActor`, `pending_global_events` entry, or active `SoftStateSnapshot` until all referencing actors/events complete or expire (or entities opportunistically re-pin at Step 0), then release zero-ref handles off-tick (never deallocating large bundles inside `tick()`). Arbiters report `retained_data_epochs` in `ArbiterHeartbeat`; if all `4` slots remain actively pinned, the Controller rejects new `PrepareDataEpoch` rollouts with `EpochRetentionFull`. If an incoming handoff carries a 5th epoch not yet cached, the receiver runs opportunistic Step-0 re-pinning first and rejects `Prepare` with `EpochRetentionFull` if all `4` distinct epochs remain actively pinned.
