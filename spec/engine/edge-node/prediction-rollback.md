# Client Prediction, Rollback & Dilation Smoothing

- **Status:** Normative (Phase 2)
- **Authority:** [`ADR-0001`](../../decisions/0001-deterministic-fixed-point-math.md), [`ADR-0003`](../../decisions/0003-engine-game-boundary.md)
- **Invariants:** `DET-01`, `DET-03`, `DET-04`, `MEM-01`, `NET-01`
- **Referenced Schemas:** [`engine.client_wire`](../../schemas/engine/client_wire.yaml), [`engine.entity_core`](../../schemas/engine/entity_core.yaml), [`engine.config`](../../schemas/engine/config.yaml)

---

## 1. Purpose & Fixed-Point Parity

Both the Edge Proxy Actor and the client prediction loop run on a 60Hz cadence aligned with `WorldSnapshot.server_tick`. Because the Spatial Arbiter is the sole authority for `EntityCore` kinematics (`../spatial-arbiter/kinematics-collision.md`), Edge/client prediction is **strictly speculative**:

- All predicted position, velocity, and dilation steps MUST evaluate in Q32.32 fixed-point (`DET-01`) using the canonical operators in `../../invariants.md` §6 (`fx_add_sat`, `fx_mul_floor_sat`, `fx_clamp`, `fx_div_trunc_sat`).
- Prediction MUST never mutate authoritative state or emit `HardEventRecord` / `ActionOutcome` effects (`NET-01`).

---

## 2. `client_seq` History & Reconciliation

To support smooth local movement without waiting one datacenter + internet round-trip:

1. **Bounded Input Buffer (`MEM-01`):** For each active session, the predictor retains a bounded FIFO ring of sent `ClientMovementInput` records tagged with `(client_seq: u32, client_tick: u64, predicted_pos: Vec2F, predicted_vel: Vec2F)`. Buffer capacity MUST be capped (e.g., `128` frames / ~2.1s); oldest entries are evicted once full.
2. **Sequence Tracking:** Every `ClientMovementInput` increments `client_seq` strictly monotonically.
3. **Authoritative Ack & Pruning:** When `EdgeEnvelope::WorldSnapshot` arrives at `server_tick` containing the local player's `EntityDeltaSnapshot`:
   - The predictor reads `acked_seq = delta.last_acked_client_seq` (copied from the Arbiter's `DownstreamPayload::EntityDelta.last_acked_client_seq`).
   - All buffered inputs with `client_seq <= acked_seq` are retired.
4. **Quantization Alignment:** Because `EntityDeltaSnapshot` carries `NetVec2` (`NetCoord = i32`), the Edge Proxy Actor receives full Q32.32 `EntityCore` directly in `DownstreamPayload::EntityDelta` (`../../schemas/engine/envelopes.yaml`) and performs authoritative reconciliation at full Q32.32 precision before quantizing `WorldSnapshot` for the client.

---

## 3. Divergence Detection & Deterministic Rollback

When `DownstreamPayload::EntityDelta` (or `WorldSnapshot`) updates authoritative state for the owned `entity_id`:

1. **Compare at `server_tick`:** Compare authoritative `(position, velocity, is_active)` against the recorded prediction at the matching `acked_seq` frame.
2. **Tolerance Check:**
   - If displacement error `<= reconciliation_epsilon` (e.g., static quantization jitter within 1 `NetCoord` quantum) and `is_active` matches, accept without visual snap.
   - If error exceeds tolerance (e.g., wall collision rejection, knockback impulse, speed-cap clamp, or `is_active` transition to `false`), trigger **rollback and replay**:
     a. Reset local state to the authoritative `EntityCore` at `server_tick`.
     b. Replay every remaining unacknowledged `ClientMovementInput` with `client_seq > acked_seq` in strictly ascending `client_seq` order (`DET-02`), stepping 60Hz kinematics and static collision checks forward using `effective_time`.
     c. Publish the reconciled transform to the renderer (using visual-only client smoothing over small offsets if configured; never altering simulation coordinates).
3. **Discrete Action Rollback:** If an optimistic ability/interaction cue was started locally and `DownstreamPayload::ActionFailed` arrives (or the pending proposal times out), the Edge Proxy Actor clears the pending UI/cooldown state immediately (`proxy-actor.md` §3.4).

---

## 4. Smooth `dilation_factor` Handling (KiDi & Handoffs)

Every `EdgeEnvelope::WorldSnapshot` carries `dilation_factor: q32_32` (`../../schemas/engine/client_wire.yaml`), and `DownstreamPayload::DilationTelemetry` pushes density updates to the Edge Proxy Actor. Prediction MUST mirror Arbiter Kinematic Dilation (`../spatial-arbiter/kinematic-dilation.md`) so the client neither outruns nor lags the Arbiter:

1. **In-Cell KiDi Scaling:** Within a single cell, the predictor computes per-entity subjective time identically to the Arbiter:
   ```text
   effective_time = fx_mul_floor_sat(dilation_factor, entity_time_scale)
   ```
   Predicted displacement per 60Hz frame converts meters/second to meters/tick identically to the Arbiter (`fx_div_trunc_sat(fx_mul_floor_sat(velocity, effective_time), fx_from_i32(60))`).
2. **Smooth Across Density Changes:** Because `recalculate_dilation` is a continuous polynomial curve (`curve_exponent` in `{1, 2, 3}`) updated from `entity_count` every tick, `WorldSnapshot.dilation_factor` changes smoothly without step jumps. Predictors MUST adopt the latest `WorldSnapshot.dilation_factor` directly—never apply an uncoordinated smoothing filter that diverges from Arbiter integration.
3. **Cross-Boundary Blend Across Arbiter Handoffs:** When the entity approaches a neighboring Arbiter cell seam (within `DilationConfig.cross_boundary_blend_width_meters`, default `"4.0"`), both the Arbiter (`../spatial-arbiter/kinematics-collision.md` §2) and the Edge Proxy Actor evaluate the exact same fixed-point `compute_blend_dilation(signed_distance, dilation(low_arbiter_id), dilation(high_arbiter_id), blend_width)` formula using canonical `(low_arbiter_id -> high_arbiter_id)` seam orientation defined in [`kinematic-dilation.md`](../spatial-arbiter/kinematic-dilation.md) §4 from cached `NeighborRegion` entries.
4. **Zero-Snap Handoff Continuity:** At `EntityHandoffMessage::Commit` (`../../protocols/entity-handoff.md`), authority flips to the destination Arbiter while both Arbiters and the Edge Proxy evaluate the same blend band against the same `topology_epoch` boundary geometry. Consequently, `WorldSnapshot.dilation_factor` transitions seamlessly across the boundary with zero velocity snap.

---

## 5. Non-Owned Entity Smoothing

For other entities present in `WorldSnapshot.entities` (remote players, local NPCs, Ghosts):

- Clients interpolate between the two most recent `WorldSnapshot` frames ordered by monotonic `server_tick`.
- Short packet-loss gaps MAY dead-reckon using the entity's last `NetVec2` velocity for at most `120 ms` (`7` ticks), snapping immediately if a new snapshot diverges or the entity appears in `WorldSnapshot.despawned`.
