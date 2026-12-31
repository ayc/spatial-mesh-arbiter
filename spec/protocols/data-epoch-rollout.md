# Data Epoch Rollout Protocol

- **Status:** Normative (Phase 2 — resolves legacy gaps `T2-03` & `T3-07`)
- **Authority:** [`ADR-0001`](../decisions/0001-deterministic-fixed-point-math.md), [`ADR-0003`](../decisions/0003-engine-game-boundary.md), [`ADR-0006`](../decisions/0006-transport-and-spec-versioning.md)
- **Invariants:** `DET-01`, `DET-03`, `NO-IO-01`, `NO-IO-02`, `MEM-01`, `NET-01`
- **Referenced Schemas:** [`DataEpochManifest`](../schemas/engine/envelopes.yaml), [`ControllerCommand`](../schemas/engine/envelopes.yaml), [`LiveConfig`](../schemas/engine/config.yaml)

---

## 1. Purpose & Resolved Requirements (`T2-03`, `T3-07`)

Immutable balance dictionaries, game-template assets, and `LiveConfig` parameters are versioned by a monotonically increasing **`data_epoch: u32`**. This protocol rolls out a new epoch across Arbiters, Edge Nodes, and Meta Platform **without stalling any 60Hz simulation loop** (`NO-IO-01`) and without mid-calculation version tearing (`DET-03`).

---

## 2. Operator Trigger & Controller Broadcast

1. **Asset Publication:** Operations publishes the immutable asset bundle for `new_epoch` to content storage and computes its **SHA-256** digest (`array<u8, 32>`).
2. **Operator Trigger:** An operator submits `DataEpochManifest { new_epoch, asset_uri, sha256 }` (`../schemas/engine/envelopes.yaml`) to the Mesh Controller control API (`../engine/mesh-controller/data-epoch.md`). Controller rejects non-monotonic `new_epoch <= current_epoch` deterministically.
3. **Controller Broadcast:** Mesh Controller broadcasts `ControllerCommand::PrepareDataEpoch { manifest }` over length-prefixed TCP (`ADR-0006` §2.1) to every active and warm-pool Arbiter (and notifies Edge/Meta control registries).

---

## 3. Arbiter Off-Tick Fetch, Verification & SPSC Atomic Swap

Upon receiving `ControllerCommand::PrepareDataEpoch`:

1. **Off-Tick Worker (`NO-IO-01`):** The Arbiter's `tick()` loop MUST NOT perform HTTP/disk I/O or cryptographic hashing. It forwards `manifest` to a dedicated off-tick asset loader thread/task.
2. **Download & Retry Schedule (`T3-07`):**
   - The off-tick loader fetches `manifest.asset_uri` using up to **`3` bounded retries** with backoff intervals **`100 ms`, `500 ms`, `2000 ms`**.
   - On each attempt, it verifies the exact **SHA-256** hash against `manifest.sha256` and runs full schema/fixed-point parse validation before acceptance.
   - If all retries fail or SHA-256 / parse validation fails, the loader aborts preparation for `new_epoch`, logs a critical error, and notifies the Mesh Controller (**fail closed**; never swaps corrupt or unverified data).
3. **Lock-Free SPSC Tick-Boundary Swap (`NO-IO-02`):**
   - Once verified, the off-tick loader pushes the immutable compiled dictionary for `new_epoch` into a single-producer single-consumer (**SPSC**) lock-free queue read by `tick()`.
   - At **Step 0 / tick boundary** (prior to draining `internal_inbox` and `external_inbox`), `tick()` drains the SPSC queue and atomically updates `current_data_epoch = new_epoch` (retaining the previous epoch read-only for in-flight pinned objects).
   - No locks (`NO-IO-02`) are ever acquired by `tick()`.

---

## 4. Meta / Edge Alignment & Safe Previous-Epoch Fallback

1. **Meta & Edge Pre-Warming:** Meta Platform and Edge Nodes fetch and verify `DataEpochManifest` prior to advertising `new_epoch` to new spawns (`../engine/meta-platform/spawn-handshake.md` §3).
2. **`RetryableEpochLag` on Spawn:** If Meta targets an Arbiter whose `arbiter.data_epoch + 1 == meta.data_epoch` (off-tick fetch/swap still in flight), Meta treats the condition as `RetryableEpochLag` and retries briefly rather than failing the player login.
3. **Proposal Validation (`T2-03`):**
   - If `ActionProposal.data_epoch == self.current_data_epoch`: execute normally.
   - If `ActionProposal.data_epoch > self.current_data_epoch`: if `new_epoch` is already staged in the SPSC queue, swap immediately; otherwise buffer in `stale_proposals_buffer` up to `MAX_EVENT_AGE_TICKS` (60 ticks) waiting for swap, emitting `ActionFailed` (`DataEpochMismatch`) on expiry (`MEM-02`).
   - If `ActionProposal.data_epoch < self.current_data_epoch`: reject discrete actions deterministically with `ActionFailed` (`DataEpochMismatch`)—or handle via explicit compatibility policy if configured; stale movement coalesces silently.
4. **In-Flight Pinning & Reference-Counted Epoch Retention (`MEM-01`, `DET-03`):**
   - Already-spawned entities (`EntitySnapshot.data_epoch`), `ProjectileActor`, `ZoneActor`, and scheduled `GlobalEventEnvelope` instances carry an explicit `data_epoch: u32` field (`../schemas/engine/entity_core.yaml`, `../schemas/engine/envelopes.yaml`).
   - Arbiters retain at least the active epoch and immediately preceding epoch (`current_data_epoch` and `current_data_epoch - 1`), **plus** any older epoch still pinned by live entities, active status effects, projectiles, zones, or pending global events (unpinning and freeing an older epoch only once its live reference count reaches `0`). If a transferred actor/projectile/zone arrives referencing an uncached older `data_epoch`, the off-tick loader fetches and SHA-256-verifies its `DataEpochManifest` bundle on demand (`split.md`, `entity-handoff.md`), rejecting if invalid (`DataEpochMismatch`).
