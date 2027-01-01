# AI Node gRPC Protocol

- **Status:** Normative (Phase 2)
- **Authority:** [`ADR-0001`](../../decisions/0001-deterministic-fixed-point-math.md), [`ADR-0003`](../../decisions/0003-engine-game-boundary.md), [`ADR-0006`](../../decisions/0006-transport-and-spec-versioning.md)
- **Invariants:** `DET-01`, `MEM-01`, `MEM-02`, `NET-01`, `NET-03`, `BOUND-01`, `BOUND-02`
- **Canonical Proto Schema:** [`ai_node.proto`](../../schemas/engine/ai_node.proto) (`spatial_mesh.engine.ai.v1`)
- **Referenced YAML Schemas:** [`engine.envelopes`](../../schemas/engine/envelopes.yaml), [`engine.entity_core`](../../schemas/engine/entity_core.yaml)

---

## 1. Architecture & Trust Boundary

An **AI Node** consists of a platform-provided **AI Node Runtime** sidecar connected over gRPC (HTTP/2 + mTLS) to one or more external **AI Engine** planners (behavior trees, GOAP, scripted planners, or LLM agents).

To the Spatial Arbiter, the AI Node Runtime is an Edge-equivalent proposer (`NO-IO-01` preserves pure 60Hz Arbiter ticks):

- **AI Engine ↔ AI Node Runtime:** gRPC (`AiCommanderService` in `../../schemas/engine/ai_node.proto`).
- **AI Node Runtime ↔ Spatial Arbiter:** Authenticated intra-mesh RUDP (`MeshAuthHeader`, `ActionProposal`, `DownstreamPayload`) identical to `../edge-node/proxy-actor.md`.
- **Game Blindness (`BOUND-01`):** `ai_node.proto` carries zero RPG/game fields (`ADR-0003` §6.4). All game-template entity state and action parameters travel inside opaque `game_state: bytes` and `game_payload: bytes`.

---

## 2. RPC Contract (`AiCommanderService`)

1. **`BindCommander(BindCommanderRequest) -> BindCommanderResponse`:** Must succeed before streaming commands for `commander_entity_id`. Negotiates `api_version`, returns `assigned_engine_id`, `heartbeat_interval_ms`, `arbiter_id`, `data_epoch`, `cell_bounds: RectFixed`, and `bootstrap_state: EngineEntityState`.
2. **`StreamTacticalState(stream TacticalCommandMessage) -> stream TacticalStateMessage`:** Bidirectional hot-path stream delivering `TacticalWorldSnapshot`, `EngineActionOutcome`, `DirectiveOutcome`, `CommanderSessionEvent`, and `TopologyChangeNotice` downstream while accepting `EngineActionSubmission`, `EngineMovementCommand`, `SubordinateDirective`, and `StreamCheckpoint` upstream.
3. **`Heartbeat(HeartbeatRequest) -> HeartbeatResponse`:** Explicit liveness and `data_epoch` / `server_tick` sync check at `heartbeat_interval_ms` cadence (complementing gRPC HTTP/2 keepalives).
4. **`UnbindCommander(UnbindCommanderRequest) -> UnbindCommanderResponse`:** Voluntary graceful release of commander control; returns `released_count`.

---

## 3. Fixed-Point & Opaque Payload Rules (`DET-01`, `BOUND-01`)

- **Q32.32 Raw Bits:** `Vec2Fixed { x_raw: int64, y_raw: int64 }`, `RectFixed`, `EngineEntityState.facing_raw: int64`, and `TacticalWorldSnapshot.dilation_factor_raw: int64` MUST carry exact two's-complement Q32.32 raw `i64` values (`1.0 == 4294967296`). Floating-point representations are forbidden (`DET-01`).
- **Runtime Dequantization:** The AI Node Runtime converts between Arbiter `EntityCore` / `NetVec2` and `Vec2Fixed` so AI Engines always observe simulation-precision coordinates.
- **Opaque Game Bytes:** `EngineEntityState.game_state` and `EngineActionSubmission.game_payload` / `SubordinateDirective.game_payload` are opaque `bytes` prefixed by the template's schema version (`ADR-0004` §2.4).
- **Game Intent Mapping:** `EngineActionSubmission.intent_id` MUST be `>= "0x0100"` (`EngineIntentId.GAME_INTENT_MIN`); engine-reserved IDs (`"0x0000"–"0x00FF"`) MUST be rejected.

---

## 4. Stream Translation & Bounded Backpressure (`MEM-01`, `MEM-02`)

### 4.1 Upstream Translation

- `EngineActionSubmission` translates into `ActionProposal` (`EngineAction::GameIntent`) with unique `event_id` derived deterministically from `(commander_entity_id, actor_entity_id, action_id)`, validated through the per-entity token bucket and `validate_game_intent` before RUDP send. Every discrete submission MUST yield exactly one `EngineActionOutcome` (`NET-01`).
- `EngineMovementCommand` translates into `EngineAction::Movement` (`RudpChannel::Unreliable`) and is coalesced latest-per-entity under load (`MEM-01`).
- `SubordinateDirective` translates into `AiDirective` / `CreepDirective` (`commander.md`).

### 4.2 Bounded Backpressure

- **Downstream Stream Queue:** The AI Node Runtime MUST enforce a bounded per-stream outbound queue (`MEM-01`). If a slow AI Engine lags behind `TacticalWorldSnapshot` delivery (`StreamCheckpoint.last_server_tick`), the Runtime MAY coalesce intermediate non-bootstrap snapshots (always preserving `is_bootstrap = true` snapshots, `EngineActionOutcome`, `DirectiveOutcome`, `CommanderSessionEvent`, and `TopologyChangeNotice` in order).
- **Upstream Queue:** If an AI Engine exceeds its per-entity token bucket or bounded upstream queue capacity, the Runtime MUST reject discrete `EngineActionSubmission` messages explicitly via `EngineActionOutcome { accepted: false }` (`MEM-02`) rather than growing memory unboundedly.

---

## 5. Graceful Disconnect & Crash Degradation

1. **Graceful `UnbindCommander`:** Runtime notifies the owning Arbiter; the commander entity exits active AI control cleanly, and any active subordinate `AiDirective` overrides expire or clear per `commander.md`.
2. **Abrupt Stream Drop / Heartbeat Timeout:** If both gRPC keepalives and `Heartbeat` lapse past the configured timeout (default `30s` engine timeout or `6s` Session Manager `AiNodeRegistration` TTL), the Runtime/Session Manager marks affected sessions `ORPHANED`.
3. **Degradation to Local Arbiter T1 NPCs:** Unlike player sessions (which start a 60s wilderness logout fuse), AI-controlled NPCs MUST transition immediately to **passive / local T1 Arbiter fallback mode** (`../spatial-arbiter/npc-runtime.md`): zero velocity, non-aggressive idle or default local `tick_local_npc` FSM behavior, with zero `ActionProposal` traffic until reclaimed or `NPC_ORPHAN_TTL` (default `120s`) expires and despawns the entity.
4. **Arbiter Handoff Transparency:** On `EntityHandoffMessage` or cell split/merge, the Runtime updates its Arbiter route, emits `TopologyChangeNotice` + `CommanderSessionEvent` (`HANDOFF_STARTED` / `HANDOFF_COMPLETED`), and keeps the gRPC stream open.
