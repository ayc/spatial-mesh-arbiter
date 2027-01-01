# Engine Configuration Registry

All deterministic engine tuning knobs and memory guardrails are centralized in structured configuration schemas rather than hardcoded literals.

**Single Source of Truth:** Canonical field names, types, and default values for `DilationConfig`, `BootConfig`, and `LiveConfig` live in [`spec/schemas/engine/config.yaml`](../schemas/engine/config.yaml). All fractional values use quoted `q32_32` decimal strings (`DET-01`).

---

## 1. Live Configuration (`LiveConfig` & `DilationConfig`)

`LiveConfig` (including nested `DilationConfig`) is hot-patchable at runtime across running Arbiters via the **Data Epoch** pipeline ([`data-epoch.md`](../engine/mesh-controller/data-epoch.md), [`data-epoch-rollout.md`](../protocols/data-epoch-rollout.md)) and swapped atomically at the Step 0 tick boundary.

### 1.1 Interest Management, Ghosts & Separation (`LiveConfig`)

| Canonical Key (`config.yaml`) | Type | Default | Operational Role |
| :--- | :--- | :--- | :--- |
| `combat_radius` | `q32_32` | `"45.0"` | Full 60Hz interest ring radius (m); MUST be strictly `> max_spell_range`. |
| `visible_radius` | `q32_32` | `"120.0"` | Outer ambient cull distance (m). |
| `max_spell_range` | `q32_32` | `"40.0"` | Structural constraint for R-Tree `min_cell_size` (m). |
| `keyframe_interval_ticks` | `u64` | `10` | Keyframe cadence (ticks) for outer-ring and Ghost keyframes. |
| `ghost_anomaly_margin` | `q32_32` | `"0.75"` | Base dead-reckoning deviation margin (m) before swept-collision fallback. |
| `ghost_high_speed_threshold` | `q32_32` | `"15.0"` | Speed (m/s) tagging `GhostMovementClass::HighSpeed`. |
| `ghost_teleport_distance` | `q32_32` | `"25.0"` | Single-tick displacement (m) tagging `GhostMovementClass::Teleport`. |
| `ghost_degraded_ttl_ticks` | `u64` | `30` | Freeze window (ticks) for degraded Ghosts awaiting reliable correction. |
| `ghost_render_ttl_ticks` | `u64` | `120` | Hard expiry (ticks) for stale Ghosts with no fresh updates. |
| `separation_radius` | `q32_32` | `"1.5"` | Soft-collision separation radius (m). |
| `max_push_per_tick` | `q32_32` | `"0.3"` | Maximum per-tick soft-collision displacement (m). |
| `knockback_retention` | `q32_32` | `"0.85"` | Per-tick Q32.32 knockback velocity retention factor `r in (0, 1)`. |
| `logout_fuse_ticks` | `u32` | `3600` | Wilderness and Edge-crash logout fuse in fixed 60Hz ticks (60s default; tunable in sandboxes). |

### 1.2 Kinematic Dilation (`DilationConfig`)

| Canonical Key (`config.yaml`) | Type | Default | Operational Role |
| :--- | :--- | :--- | :--- |
| `safe_entity_threshold` | `u32` | `300` | Entity density below which time scale remains `"1.0"`. |
| `critical_entity_threshold` | `u32` | `1000` | Density at which `minimum_dilation_factor` is reached. |
| `minimum_dilation_factor` | `q32_32` | `"0.2"` | Hard floor for entity simulation time scale. |
| `curve_exponent` | `u8` | `2` | Dilation ramp exponent (`1`, `2`, or `3` in v1). |
| `cross_boundary_blend_width_meters` | `q32_32` | `"4.0"` | Border blend width (m) for cross-cell dilation smoothing ([`kinematic-dilation.md`](../engine/spatial-arbiter/kinematic-dilation.md)). |

---

## 2. Boot Configuration (`BootConfig`)

`BootConfig` defines immutable startup memory bounds and ingress fairness guardrails (`MEM-01`, `MEM-02`, `MEM-03`). Changing any `BootConfig` field requires restarting the Arbiter Pod.

| Canonical Key (`config.yaml`) | Type | Default | Operational Role |
| :--- | :--- | :--- | :--- |
| `proposal_bucket_capacity` | `u16` | `24` | Max burst tokens for per-entity action proposals ([`ingress-and-buckets.md`](../engine/spatial-arbiter/ingress-and-buckets.md)). |
| `proposal_bucket_refill_per_tick` | `u16` | `2` | Per-tick token refill rate (120 tokens/s at 60Hz). |
| `movement_action_token_cost` | `u16` | `1` | Token cost for continuous movement proposals (`EngineAction::Movement`). |
| `discrete_action_token_cost` | `u16` | `3` | Token cost for discrete action proposals (`EngineAction::GameIntent`). |
| `max_event_age_ticks` | `u64` | `60` | Replay horizon for [`EventIdempotencyLedger`](../engine/spatial-arbiter/idempotency-ledger.md) (1s at 60Hz). |
| `idempotency_bucket_capacity` | `u32` | `8192` | Max `(event_id, target_id)` keys per tick bucket; over-cap degrades fail-closed. |
| `external_inbox_capacity` | `u32` | `5000` | Bounded Edge/AI proposal inbox capacity. |
| `internal_inbox_capacity` | `u32` | `2000` | Bounded intra-mesh relay/handoff inbox capacity. |
| `controller_inbox_capacity` | `u32` | `256` | Bounded Mesh Controller TCP command inbox capacity. |
| `stale_proposals_capacity` | `u32` | `1000` | Bounded buffer for proposals awaiting topology/epoch sync. |

---

## 3. Control-Plane & Template Deployment Parameters

Deployment parameters outside `BootConfig`/`LiveConfig` are owned by their respective subsystems:

- **Controller Topology & Warm Pool ([`split-merge.md`](../engine/mesh-controller/split-merge.md), [`warm-pool.md`](../engine/mesh-controller/warm-pool.md)):** `split_entity_threshold` (`400`), `merge_entity_threshold` (`150`), `min_cell_size` (`"40.0"` m), `warm_pool_target_size` (`25`), `warm_pool_low_watermark` (`10`), `warm_pool_critical_watermark` (`3`), and conservation multiplier (`"1.5"`).
- **Auth & Handoff Windows ([`ADR-0006`](../decisions/0006-transport-and-spec-versioning.md), [`entity-handoff.md`](../protocols/entity-handoff.md)):** `auth_epoch_window` (`2` active epochs: `current_auth_epoch` and `current_auth_epoch - 1` accepted during rotation; older epochs rejected), `handover_buffer_ticks` (`2` ticks), `PREPARE_SHADOW_TTL_TICKS` (`420` ticks, guaranteeing `240` ticks ACK slack before the `180`-tick RUDP timeout), and engine-owned `logout_fuse_ticks` (`3600` ticks default on `LiveConfig` / `EntityCore`).
- **Game-Template Timers (`BOUND-01`):** Game-specific gameplay timers (such as ARPG `resurrect_window_ticks` or ability cooldowns) live strictly in game-template configuration, never in `engine.config`.

---

## 4. Legacy Key Compatibility Map

When migrating legacy dev configuration files from `docs/4-infrastructure/02-configuration-registry.md`, map old keys to canonical [`config.yaml`](../schemas/engine/config.yaml) keys:

| Legacy Key | Canonical Key |
| :--- | :--- |
| `keyframe_interval` | `keyframe_interval_ticks` |
| `safe_threshold` | `safe_entity_threshold` |
| `critical_threshold` | `critical_entity_threshold` |
| `min_dilation` | `minimum_dilation_factor` |
| `bucket_capacity` | `proposal_bucket_capacity` |
| `bucket_refill` | `proposal_bucket_refill_per_tick` |
| `max_event_age` | `max_event_age_ticks` |
| `idempotency_bucket_cap` | `idempotency_bucket_capacity` |
| `external_inbox_cap` | `external_inbox_capacity` |
| `internal_inbox_cap` | `internal_inbox_capacity` |
| `stale_buffer_cap` | `stale_proposals_capacity` |
