# Spatial Mesh Arbiter Conformance Scenarios (A–T)

This directory defines the language-agnostic integration conformance suite (Scenarios **A–T**), resolving legacy gaps `T4-01` (machine-verifiable pass/fail criteria) and `T4-02` (Headless Swarm Tester driver contract, paired with [`boids-benchmark`](../../spec/templates/boids-benchmark/spec.md)).

## 1. Conformance Profiles

| Profile | Required Vectors / Scenarios | Target Implementations |
| :--- | :--- | :--- |
| `core-math` | `fixed_q32_32.json`, `dilation_curve.json`, `collision_geometry.json`, `boids_steering.json` | Rust, Blood, any language |
| `wire` | `wire_frames/pilot_frames.json`, `wire_frames/engine_frames.json`, `wire_frames/arpg_frames.json`, `rudp_window.json` | Rust, Blood, any language |
| `arbiter` | `idempotency_ledger.json`, `movement_drain_ordering.json`, `metronome_slew.json`, `token_bucket.json`, `ghost_classification.json`, `protocol_handoff.json`, `protocol_split_merge.json` | Rust, Blood (pure `tick()`) |
| `mesh` (Boids) | Engine Scenarios **A, B, C, D, E, F, G, H, K, L, M, N, P, Q, R, S, T** | Rust full reference mesh |
| `arpg` | Adds ARPG Meta/Combat Scenarios **I, J, O** + `arpg_combat_math.json` + `wire_frames/arpg_frames.json` | Rust ARPG template |

## 2. Mini-Mesh Local Sandbox Config

To trigger R-Tree splits, handoffs, merges, logout expiry, Ghost propagation, and Kinematic Dilation within fast conformance timeouts, runs override `BootConfig` / `LiveConfig` / Controller limits as follows:

- `max_entities_per_arbiter`: `10`
- `min_cell_size_meters`: `"20.0"` (`q32_32`)
- `keyframe_interval_ticks`: `10`
- `merge_hysteresis_ticks`: `120` (2s override matching `split-merge.md` naming, Scenario H)
- `logout_fuse_ticks`: `180` (3s override on `LiveConfig.logout_fuse_ticks`, Scenario L)
- `orphan_ttl_override_ticks`: `300` (5s orphan session expiry override, Scenario L)
- `dilation.safe_entity_threshold`: `10` (local Mini-Mesh override)
- `dilation.critical_entity_threshold`: `30` (local Mini-Mesh override)
- `dilation.minimum_dilation_factor`: `"0.2"`
- `dilation.curve_exponent`: `2`

## 3. Machine-Verifiable Instrumentation & `/test-control` Hook

Implementations running the `mesh` profile MUST expose a local-only (loopback `127.0.0.1`, disabled in production builds) HTTP/JSON test-control and metrics endpoint:

- `GET /metrics/snapshot` — Returns JSON counters & gauges: `current_tick`, `entity_count`, `projectile_count`, `dilation_factor_raw`, `pacing_offset_us`, `data_epoch`, `ledger_overflow_drops`, `merge_overflow_drops`, `queue_full_rejects`, `ghost_updates_received`, `cross_border_opaque_relays_applied`, `active_arbiters`, `bounds`.
- `POST /test-control/inject` — Deterministic fault injection for Scenarios D, E, F, G, H, L, P, Q, R, S, T:
  - `delay_topology_ms`, `drop_sync_heartbeat_for_ms`, `inject_sync_tick_delta`, `override_edge_data_epoch`, `pause_controller_rpc`, `force_crash_after_prepare`, `trigger_merge_hysteresis`, `compress_orphan_ttl_ms`
  - `duplicate_prepare` (Scenario G: inject duplicate/stale `ProjectileHandoffMessage::Prepare` frames)
  - `replay_relay` (Scenario H: replay delayed `OpaqueRelay` packets within `<= 30` ticks of merge cutover)
  - `flood_ledger` (Scenario T: flood one `impact_tick` bucket beyond `idempotency_bucket_capacity`)
  - `trace_impacts` (Scenarios B, G, Q: capture ordered per-`event_id` impact & relay application trace)

## 4. Swarm Tester Driver (`T4-02` Resolution)

The headless Swarm Tester connects to Edge Nodes over canonical WebSocket binary frames (`spec/schemas/engine/client_wire.yaml`):
1. Authenticates via `ClientControlPayload::ClientHello` using deterministic test tokens (`test-bot-<id>`).
2. Runs Boids steering or scripted Scenario A–T trajectories at 60Hz (`EngineIntentId::MOVEMENT = 1`) plus discrete game intents (`>= 256`).
3. Asserts every predicate in [`scenarios_a_to_t.json`](./scenarios_a_to_t.json) within its declared `timeout_ms` window and exits non-zero on any failed assertion or nondeterministic replay divergence.
