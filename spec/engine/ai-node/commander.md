# AI Node Registration & Commander Pattern

- **Status:** Normative (Phase 2)
- **Authority:** [`ADR-0003`](../../decisions/0003-engine-game-boundary.md)
- **Invariants:** `DET-02`, `DET-03`, `NO-IO-01`, `MEM-01`, `BOUND-01`, `BOUND-02`
- **Referenced Schemas:** [`engine.envelopes`](../../schemas/engine/envelopes.yaml), [`engine.entity_core`](../../schemas/engine/entity_core.yaml), [`ai_node.proto`](../../schemas/engine/ai_node.proto)

---

## 1. Two-Tier Static NPC Model

Every NPC archetype is assigned a static `NpcTier` (`../../schemas/engine/entity_core.yaml`) at design time (`../spatial-arbiter/npc-runtime.md`):

- Arbiter-local entities across `T0CombatCritical` (`0`), `T1LaneCreep` (`1`), `T2Ambient` (`2`), and `T3SocialStatic` (`3`) execute strictly inside the Arbiter's 60Hz `tick()` loop via sub-rate scheduling and `tick_local_npc`.
- Designated AI-Node-driven commanders (typically `T0CombatCritical` bosses or `T3SocialStatic` conversational services) are driven externally by an AI Engine through an AI Node Runtime (`protocol.md`).
- **No Runtime Promotion/Demotion:** Arbiters MUST NEVER promote an Arbiter-local NPC into an AI Node session or demote an AI-Node-driven commander into a permanent local archetype at runtime (except temporary passive/local fallback during AI Node disconnect).

---

## 2. `AiNodeRegistration` & `CommanderBinding`

### 2.1 AI Node Registration

Each AI Node Runtime registers in the Meta Session Manager (`../meta-platform/session-manager.md`) using `AiNodeRegistration` (`../../schemas/engine/envelopes.yaml`):

- `ai_node_id: u32` — Unique node identifier in the dedicated `'ai_node_id'` lease namespace of `meta.id_leases` (distinct from `'edge_node_id'`, per [`session-manager.md`](../meta-platform/session-manager.md) §3).
- `grpc_endpoint: string` (`max_len: 256`) — Internal mTLS gRPC endpoint.
- `max_commanders: u32` — Bounded concurrent external commander capacity (`MEM-01`).

AI Node Runtimes maintain the same 2s heartbeat / 6s TTL liveness contract as Edge Nodes.

### 2.2 Commander Binding (`CommanderBinding`)

When a commander entity spawns or an AI Engine claims it via `BindCommander`, the owning Arbiter establishes a local `CommanderBinding`:

- `commander_id: EntityId` — Authoritative entity issuing directives.
- `ai_node_id: u32` — Authorized hosting AI Node Runtime.
- `arbiter_id: u32` — Owning Spatial Arbiter (bindings are **strictly Arbiter-local**).
- `region: Rect` — Spatial jurisdiction envelope within which directives apply.
- `bound_tick: u64` — Authoritative Arbiter tick when the binding activated.

If a subordinate entity crosses out of `arbiter_id` via `EntityHandoffMessage`, its active override is cleared and it reverts to local `tick_local_npc` behavior (`../spatial-arbiter/npc-runtime.md`).

---

## 3. T3 Macro Cadence & Directive Issuance

External commander AI Engines operate on a relaxed macro decision cadence (typically `50–100 ms` or slower, decoupled from the 60Hz tick) by issuing `SubordinateDirective` messages over `StreamTacticalState`:

1. The AI Node Runtime validates the stream session (`commander_entity_id` bound to this `ai_node_id`) and translates `SubordinateDirective` into an `AiDirective` / `CreepDirective` (`../../schemas/engine/entity_core.yaml`):
   - `directive_id: uuid` — Unique idempotency/correlation key.
   - `commander_id: EntityId`
   - `target_entities: vec<EntityId>` (`max_len: 256`)
   - `issued_tick: u64`
   - `ttl_ticks: u32` — Explicit finite lifetime in ticks.
   - `payload: bytes` (`max_len: 4096`) — Opaque game-template directive parameters (`BOUND-01`).
2. `ttl_ticks` MUST be bounded and nonzero for active overrides; `0` (or `DIRECTIVE_KIND_CLEAR_OVERRIDE`) clears active overrides immediately.

---

## 4. Arbiter-Side Jurisdiction Validation & Expiry

When the Spatial Arbiter evaluates a commander directive inside `tick()`, it MUST validate all rules deterministically (`DET-02`, `DET-03`) without performing I/O (`NO-IO-01`):

1. **Commander Alive & Active:** `commander_id` exists in the Arbiter's local entity table and `EntityCore.is_active == true`.
2. **Active Binding:** A matching `CommanderBinding` exists with `binding.arbiter_id == self.arbiter_id` and authorized `ai_node_id`.
3. **Target Ordering (`DET-02`):** `target_entities` MUST be processed in strictly ascending `EntityId` order (capped at `256` per directive).
4. **Local Ownership & Spatial Range:** For each target `EntityId`:
   - The Arbiter MUST have authoritative jurisdiction over the target (`EntityCore.is_active == true`, not a Ghost). Non-local or Ghost targets are skipped deterministically.
   - The target's `position` MUST lie within `binding.region` (and any game-enforced range check).
5. **Directive Application & Explicit `ttl_ticks`:** Validated targets receive `CreepDirective` with `expires_at_tick = directive.issued_tick + ttl_ticks` (aligned with `npc-runtime.md` §4.2: `u64_sub_sat(current_tick, directive.issued_tick) >= directive.ttl_ticks`). While `current_tick < expires_at_tick`, `tick_local_npc` reads the active `AiDirective` via `world.get_ai_directive(entity_id)`; once `current_tick >= expires_at_tick`, the override expires deterministically and the subordinate reverts to default local FSM behavior.
6. **Commander Death / Unbind Cleanup:** When `commander_id` transitions to `is_active == false`, despawns, or unbinds, the Arbiter MUST immediately clear `CommanderBinding` and all subordinate overrides referencing `commander_id` on the same tick.
7. **AI Node Crash Grace Window:** If the commander's AI Node disconnects or crashes (`protocol.md` §5), subordinate entities keep their current valid `AiDirective` until `expires_at_tick` (`ttl_ticks` elapses), then revert cleanly to local `T1LaneCreep` behavior.
