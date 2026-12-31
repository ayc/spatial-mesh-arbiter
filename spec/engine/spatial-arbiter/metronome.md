# Global Tick Synchronization (The Metronome)

- **Status:** Normative
- **Invariants:** `DET-01`, `DET-03`, `DET-04`, `NO-IO-01`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`SyncHeartbeat` / `ControllerCommand::SyncClock`](../../schemas/engine/envelopes.yaml)
- **Related Specs:** [`tick-loop.md`](tick-loop.md), [`../mesh-controller/global-events.md`](../mesh-controller/global-events.md)

---

## 1. Purpose

Independent Spatial Arbiters run self-paced 60Hz loops across separate physical hosts whose crystal oscillators drift by tens of parts per million. To ensure cross-boundary projectile handoffs, global events (`execute_at_tick`), and Ghost timestamps share a consistent shard-wide tick horizon without snapping clocks backward or calling OS wall clocks inside pure `tick()`, Arbiters discipline their **outer loop sleep budget** using periodic `SyncHeartbeat` samples from the Mesh Controller.

---

## 2. Purity Boundary (`NO-IO-01`, `DET-03`)

- **Inside pure `tick()`:** The Arbiter MUST NEVER read monotonic or wall-clock time (`clock_gettime`, `Instant::now`, etc.) and MUST NEVER sleep. Step 2 of [`tick-loop.md`](tick-loop.md) consumes any queued `ControllerCommand::SyncClock` (`SyncHeartbeat`) purely as integer input data to compute `target_frame_pacing_offset_micros`.
- **Outside pure `tick()`:** The host runner measures `sim_elapsed_us` around each `tick()` invocation, computes `sleep_us`, and performs the OS sleep before starting the next frame.
- **No `issued_unix_us` inside math:** Drift calculation uses strictly integer tick difference `controller_tick - current_tick`; `SyncHeartbeat.issued_unix_us` is informational telemetry only.

---

## 3. Normative Constants

All metronome arithmetic uses signed integer microseconds (`i64`) and integer ticks (`i64` / `u64`) — zero floating point (`DET-01`):

| Constant | Value | Meaning |
| :--- | ---: | :--- |
| `FRAME_BUDGET_US` | `16666` µs | Nominal 60Hz frame period. |
| `SYNC_HEARTBEAT_INTERVAL_TICKS` | `6` ticks | Nominal Mesh Controller `SyncHeartbeat` broadcast cadence (`10 Hz`, every `100 ms`). |
| `METRONOME_GAIN_US_PER_TICK` | `200` µs/tick | Proportional negative-feedback gain converting tick drift to target sleep offset (converges a `±10`-tick lag in ~185 ticks `<= 300`-tick SLA at `10 Hz` cadence). |
| `METRONOME_OFFSET_CLAMP_US` | `1000` µs | Maximum absolute pacing offset (`±1000` µs, ~6% of frame budget). |
| `METRONOME_SLEW_CLAMP_US_PER_FRAME` | `50` µs/frame | Maximum change to `frame_pacing_offset_micros` per single tick. |
| `METRONOME_DECAY_US_PER_FRAME` | `10` µs/frame | Rate at which offset decays toward `0` during heartbeat loss. |
| `METRONOME_DIFF_OUTLIER_TICKS` | `300` ticks | Reject improbable one-off samples (`|diff| > 300`, 5 seconds). |
| `METRONOME_HEARTBEAT_STALE_TICKS` | `180` ticks | Heartbeat-loss decay threshold (3 seconds at 60Hz). |
| `METRONOME_HEARTBEAT_DEGRADED_TICKS` | `600` ticks | Control-plane warning threshold (10 seconds at 60Hz). |

---

## 4. Normative Algorithm

### 4.0 Initial Clock Bootstrap (New & Warm-Pool Arbiters)

When an Arbiter first transitions from `Ready` to `Allocated` (warm-pool boot or crash replacement), its initial `current_tick` is bootstrapped directly from `ControllerCommand::AssignJurisdiction.start_tick` (or from `SplitSnapshot.snapshot_tick` during a cell split) **before** its first active 60Hz tick runs. Setting `last_sync_heartbeat_tick = current_tick` at bootstrap ensures a newly allocated Arbiter starts within a few ticks of the shard clock rather than triggering the `METRONOME_DIFF_OUTLIER_TICKS` (`300`) filter.

### 4.1 `SyncHeartbeat` Ingestion (Pure Step)

When `ControllerCommand::SyncClock { heartbeat }` is drained in Step 2 of [`tick-loop.md`](tick-loop.md):

```text
function on_sync_heartbeat(state, heartbeat: SyncHeartbeat):
    // Signed integer drift:
    //   diff > 0 => Arbiter is BEHIND Controller (must speed up -> negative sleep adjustment? See §4.3)
    //   diff < 0 => Arbiter is AHEAD Controller  (must slow down -> positive sleep adjustment)
    diff = i64(heartbeat.controller_tick) - i64(state.current_tick)

    // Outlier guard: ignore corrupted or stale extreme samples.
    if abs(diff) > METRONOME_DIFF_OUTLIER_TICKS:
        state.metronome_outlier_count += 1
        return

    state.last_sync_heartbeat_tick = state.current_tick
    state.metronome_degraded = false

    // Negative sign speeds up when behind (diff > 0 lowers sleep_us); slows down when ahead (diff < 0 raises sleep_us).
    raw_target = -diff * METRONOME_GAIN_US_PER_TICK
    state.target_frame_pacing_offset_micros = clamp(
        raw_target,
        -METRONOME_OFFSET_CLAMP_US,
        METRONOME_OFFSET_CLAMP_US,
    )
```

> **Sign invariant:** Because `sleep_us = max(0, FRAME_BUDGET_US - sim_elapsed_us + frame_pacing_offset_micros)`, increasing `frame_pacing_offset_micros` slows the Arbiter down. Therefore a lagging Arbiter (`controller_tick > current_tick`, `diff > 0`) MUST compute a **negative** offset (`-diff * 200`, reducing `sleep_us`) to catch up, and a leading Arbiter (`diff < 0`) MUST compute a **positive** offset (increasing `sleep_us`) to wait. Conformance vectors in `conformance/vectors/metronome_slew.json` and closed-loop tests in `tools/spec-oracle/test_mutants.py` enforce this negative-feedback direction strictly.

### 4.2 Per-Frame Bounded Slew & Loss Decay (Pure Step)

Once per tick, update `frame_pacing_offset_micros`:

```text
function update_metronome_correction(state):
    since_last = u64_sub_sat(state.current_tick, state.last_sync_heartbeat_tick)

    if since_last > METRONOME_HEARTBEAT_STALE_TICKS:
        // Heartbeat loss (> 3s): freeze target to 0 and decay offset gently at 10 us/frame.
        state.target_frame_pacing_offset_micros = 0
        mag = abs(state.frame_pacing_offset_micros)
        step = min(mag, METRONOME_DECAY_US_PER_FRAME)
        if state.frame_pacing_offset_micros > 0:
            state.frame_pacing_offset_micros -= step
        else if state.frame_pacing_offset_micros < 0:
            state.frame_pacing_offset_micros += step
    else:
        // Normal tracking: bounded slew <= 50 us/frame toward clamped target (|target| <= 1000 us).
        delta = state.target_frame_pacing_offset_micros - state.frame_pacing_offset_micros
        slew = clamp(delta, -METRONOME_SLEW_CLAMP_US_PER_FRAME, METRONOME_SLEW_CLAMP_US_PER_FRAME)
        state.frame_pacing_offset_micros = clamp(
            state.frame_pacing_offset_micros + slew,
            -METRONOME_OFFSET_CLAMP_US,
            METRONOME_OFFSET_CLAMP_US,
        )

    if since_last > METRONOME_HEARTBEAT_DEGRADED_TICKS and not state.metronome_degraded:
        state.metronome_degraded = true
        emit_warning("sync_heartbeat_missing_10s")
```

### 4.3 Outer Host Sleep Budget

After `tick()` returns, the host runner computes:

```text
sleep_us = max(0, FRAME_BUDGET_US - sim_elapsed_us + state.frame_pacing_offset_micros)
```

- When `sim_elapsed_us >= FRAME_BUDGET_US + frame_pacing_offset_micros`, `sleep_us = 0` and the next tick begins immediately.
- `current_tick` MUST always advance monotonically by `+1` — snapping forward or jumping backward is strictly forbidden (`DET-04`).

---

## 5. Heartbeat Loss, Self-Fencing & Recovery

| Condition | Behavior |
| :--- | :--- |
| **Normal (`since_last <= 180` ticks)** | Slew at most `50 µs/frame` toward clamped target (`±1000 µs`). |
| **Short outage (`180 < since_last <= 600` ticks)** | Hold target at `0`; decay offset linearly at `10 µs/frame` back to nominal `16666 µs` pacing. |
| **Extended outage (`since_last > 600` ticks)** | Emit single degraded control-plane warning; continue self-paced **only** while TCP lease remains valid (e.g., Scenario P isolates `SyncHeartbeat` loss). |
| **Recovery** | First valid non-outlier `SyncHeartbeat` clears `metronome_degraded` and resumes normal slew tracking. |

### 5.1 Mandatory Heartbeat-Lease Self-Fencing

To prevent split-brain crash replacement during network isolation or GC pauses:

- `ARBITER_SELF_FENCE_TICKS = 180` (3s) and `CONTROLLER_REASSIGN_LEASE_TICKS = 240` (4s, 60-tick safety margin).
- Every Arbiter tracks `lease_expires_tick = last_controller_heartbeat_ack_tick + ARBITER_SELF_FENCE_TICKS`, renewed strictly on `ControllerCommand::HeartbeatAck` (separate from pacing-only `SyncClock` so one-way blackholes still fence).
- When `current_tick >= lease_expires_tick`, the isolated Arbiter MUST transition immediately to **`SelfFenced`**: halt authoritative simulation, stop emitting deltas, hard events, and handoffs, and reject ingress (`ActionFailed` / `RejectReason::TopologyChanged`) until re-admitted or terminated.
- Controller MUST NOT declare the Arbiter dead or reassign its cell until `>= CONTROLLER_REASSIGN_LEASE_TICKS` (`240` ticks) have elapsed since the last acknowledged heartbeat lease.

---

## 6. Conformance Targets

White-box Scenario P ([`ADR-0006`](../../decisions/0006-transport-and-spec-versioning.md) §2.4) verifies:

1. **Steady-state accuracy:** `|controller_tick - current_tick| <= 1` tick for at least `99%` of samples over a 5-minute window.
2. **Step convergence:** From an induced `±10` tick drift, converge to `|diff| <= 1` tick within `5s` (300 ticks).
3. **Strict monotonicity:** `current_tick` increments by exact `+1` every frame (zero backward jumps, zero multi-tick snaps).
4. **Hard bounds:** Per-frame slew `<= 50 µs/frame`; `|frame_pacing_offset_micros| <= 1000 µs` at all times.
5. **No clock calls in `tick()`:** Replay tests run deterministically with injected `SyncHeartbeat` messages and zero OS time reads.
