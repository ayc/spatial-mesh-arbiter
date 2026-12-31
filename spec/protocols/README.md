# Cross-Process Protocols

Normative multi-node state machines (handoffs, splits, merges, lifecycle, crash recovery, and data-epoch rollouts). Each file owns message ordering, timeouts, and failure modes across processes (budget: ≤400 lines).

## Protocol Index

| Protocol | Scope | Key Messages / ADRs |
| :--- | :--- | :--- |
| [Projectile Handoff](projectile-handoff.md) | Cross-Arbiter mid-flight `ProjectileActor` transfer | `ProjectileHandoffMessage` (`Prepare`/`Ack`/`Commit`/`Abort`), `NET-02` |
| [Entity Handoff](entity-handoff.md) | Border-crossing & sliding `EntityRecord` transfer | `EntityHandoffMessage`, Ghost promotion/demotion, Edge reroute |
| [Cell Split](split.md) | R-Tree parent → child cell split | `ControllerCommand::BeginSplit`, `SplitHandoffMessage` (`GAP(T3-03)`) |
| [Cell Merge](merge.md) | R-Tree retiring → absorbing cell merge | `ControllerCommand::BeginMerge`, `MergeHandoffMessage` (`GAP(T3-03)`) |
| [Spawn & Logout](spawn-and-logout.md) | Client ↔ Edge ↔ Meta ↔ Arbiter lifecycle | `AuthRequest`, `SpawnEntity`, `InitiateLogout`, `LogoutComplete` (`GAP(T2-04)`) |
| [Arbiter Crash Recovery](arbiter-crash.md) | v1 bounded-loss Arbiter failure recovery | `ADR-0005`, `ArbiterHeartbeat`, `ArbiterCrashedEvent` (`GAP(T2-06)`) |
| [Edge Crash Failover](edge-crash.md) | Edge Node heartbeat loss & session reclaim | `EdgeNodeRegistration`, `AuthRequest.resume_session_id`, `SessionMapping` |
| [Data Epoch Rollout](data-epoch-rollout.md) | End-to-end immutable asset epoch swap | `PrepareDataEpoch`, `DataEpochManifest`, SPSC atomic swap |
