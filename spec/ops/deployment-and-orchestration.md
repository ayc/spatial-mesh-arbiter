# Deployment & Orchestration Strategy

This document defines the infrastructure, containerization, Kubernetes/Agones orchestration, and blue/green binary rollout requirements for deploying the 60Hz Spatial Mesh Arbiter safely on cloud or bare-metal clusters.

---

## 1. Containerization Topology

Every role in the architecture runs as an isolated Linux container:

- **Spatial Arbiter:** Single-threaded, lock-free 60Hz process mapped 1:1 with a Kubernetes Pod. Holds ephemeral authoritative `SoftState` in memory.
- **Edge Node (Proxy):** Lightweight gateway/prediction pod deployed in regional edge datacenters to minimize client RTT.
- **Mesh Controller:** 3- or 5-node consensus cluster (Raft/etcd) managing the dynamic R-Tree, `SyncHeartbeat` Metronome, and Warm Pool.
- **AI Node:** Trusted gRPC sidecar ([`ai_node.proto`](../schemas/engine/ai_node.proto)) translating external planner outputs into standard proposals.
- **Meta Platform Workers:** Stateless Redpanda consumers writing durable state to Postgres and managing Redis session leases.

---

## 2. Warm Pool (Fleet) Orchestration

Standard Kubernetes Horizontal Pod Autoscaling (HPA) is incompatible with sub-second R-Tree splits (`BeginSplit`): waiting 15–30 seconds for container scheduling breaks localized load-spike mitigation. Deployments therefore maintain a pre-provisioned **Warm Pool** of idle `Ready` Arbiters.

Normative Warm Pool lifecycle states (`Ready`, `Allocated`, `Draining`, `Dead`), watermark replenishment (`warm_pool_target_size`, `warm_pool_low_watermark`, `warm_pool_critical_watermark`), conservation mode (`1.5x` split threshold), and `DrainAndShutdown` recycling are specified in [`warm-pool.md`](../engine/mesh-controller/warm-pool.md).

### Infrastructure Capacity Requirements

The Mesh Controller requests fleet scale changes through an infrastructure capacity provider (in Agones, patching the `Fleet` replica count to trigger Cluster Autoscaler). The Arbiter node pool MUST enforce:

- **Scale-up target:** `< 60` seconds for new compute nodes.
- **Scale-down cooldown:** `>= 10` minutes to prevent flapping during intermittent spikes.
- **Node taints:** `game-server=arbiter:NoSchedule` so non-Arbiter workloads cannot consume Arbiter compute.

---

## 3. Kubernetes Anti-Patterns & Mandatory Mitigations

### 3.1 Network Overlay Trap (UDP Jitter)

- **Problem:** Overlay CNIs (VXLAN/IPIP) and `kube-proxy` iptables routing inject severe latency jitter and CPU overhead into high-frequency UDP traffic (Ghosts and RUDP handoffs).
- **Mitigation:** Arbiter Pods MUST bypass software overlays using one of:
  1. **Agones** direct host-port UDP allocation (recommended).
  2. `hostNetwork: true` binding directly to the node NIC.
  3. An eBPF CNI (e.g., Cilium) configured for direct native routing.

### 3.2 CPU Throttling Trap (CFS Quotas)

- **Problem:** Linux CFS quota enforcement can forcibly sleep a container mid-window even when frame work takes `< 16.6 ms`, breaking the 60Hz `SyncHeartbeat` Metronome.
- **Mitigation:** Arbiter Pods MUST run with **Guaranteed QoS** (`requests.cpu == limits.cpu`, `requests.memory == limits.memory`) on a node pool configured with Kubernetes `--cpu-manager-policy=static` so each Arbiter's single simulation thread pins to a dedicated physical CPU core.

### 3.3 Pod Lifecycle Trap (Random Evictions)

- **Problem:** Default Kubernetes rescheduling kills active pods arbitrarily, triggering unnecessary v1 total-loss crash recovery ([`ADR-0005`](../decisions/0005-v1-arbiter-crash-model.md)).
- **Mitigation:** Only the **Mesh Controller** may retire an `Allocated` Arbiter via `DrainAndShutdown` ([`merge.md`](../protocols/merge.md)). Deployments MUST use Pod Disruption Budgets (PDBs) and Agones SDK lifecycle signaling (`Ready`, `Allocated`, `Shutdown`) to block random orchestrator eviction.

---

## 4. Recommended Infrastructure Stack

1. **Orchestrator:** Kubernetes (EKS / GKE / Bare Metal).
2. **Game Server Lifecycle:** **Agones** (`Fleet` CRD for Warm Pool, direct UDP port allocation, eviction protection).
3. **Networking:** Cilium (eBPF direct routing) or AWS VPC CNI.
4. **Compute:** High-frequency compute-optimized instances with Static CPU Manager pinning enabled.

---

## 5. Binary Deployment Strategy (Blue/Green Stack Replacement)

Live balance, `LiveConfig`, and static obstacle updates roll out with zero downtime via **Data Epochs** ([`data-epoch-rollout.md`](../protocols/data-epoch-rollout.md)).

**Binary upgrades** (engine or game-template recompilation) produce incompatible processes that cannot share a live R-Tree or exchange handoffs. Binary upgrades therefore use **blue/green stack replacement with staggered forced relog**.

### 5.1 Shared vs. Per-Version Infrastructure (`ADR-0007`)

- **Shared (long-lived across deploys):**
  - **Postgres:** Durable Meta DB (backward-compatible schema migrations run prior to booting green), including:
    - **`meta.ownership_epoch_fences`** keyed by `(stack_id, cell_id, fenced_epoch)` so every Meta Event Bus consumer worker performs fence-first lookup with identical durable cutoffs across all partitions (`new_arbiter_id = 0` is the canonical `Unassigned` sentinel when the warm pool is empty).
    - **`meta.id_leases`** leasing strictly monotonic, never-reused ID blocks (`1 <= id < 2^31`) for `'arbiter_id'`, `'cell_id'`, `'edge_node_id'`, and `'ai_node_id'` globally across Blue/Green stacks (newly elected Raft leaders discard unused block remainders and lease a fresh block). **Exhaustion alert:** page operators when any leased ID reaches **`2^30` (`1_073_741_824`)** to schedule maintenance before reaching `2^31`.
    - **`meta.dlq_pending`** tracking unresolved quarantined records keyed by `(stack_id, cell_id, ownership_epoch, event_id, consumer_group)` — plus undecodable poison sentinel `(stack_id, cell_id = 0, ownership_epoch = 0)` — so crash refund barriers query stack-wide `WHERE stack_id = $stack_id AND resolved = false` and timeout/login refund barriers (across shared Blue/Green PostgreSQL) execute the multi-stack broker-offset cut across all `'ACTIVE'` and `'DRAINING'` stacks (`crash-recovery.md` §1.1) plus global `WHERE resolved = false`.
  - **Redis:** Ephemeral session registry (6s heartbeat TTL; drained sessions expire naturally). Monotonic `edge_node_id` eliminates `SessionMapping` and `edge:{id}:heartbeat` cross-stack collisions; **`account:{account_id}:session` remains global across stacks**.
- **Per-version (ephemeral per stack):** Each deployed stack receives a strictly monotonically incremented `stack_id: u32` (stamped onto every `HardEventRecord`, `OwnershipEpochFence`, and `ArbiterCrashedEvent`), isolating its Mesh Controller, Arbiter Warm Pool, Edge Nodes, AI Nodes, Meta Platform worker deployments, and **fixed provisioned partitioned Redpanda topics**:
  - `sma.stack.{stack_id}.hard_state` (partitioned by `partition_key`; **normative `<= 64` partition ceiling**)
  - `sma.stack.{stack_id}.controller.events`
  - `sma.stack.{stack_id}.deadletter.{service}`
  - Auto-topic-creation remains disabled; Meta delivers `SpawnEntity` and `GameMetaCommand` exclusively over directly addressed authenticated Meta-to-Arbiter TCP (`WireMessageType::MESH_INTERNAL_EVENT = 20`, no shared `commands` topic). Blue/Green operators provision `sma.stack.{new_stack_id}.*` before booting green, drain old stack committed end offsets across every partition (including empty = `0`) before retiring old consumers, and retain DLQ archives per compliance policy before deleting old topics.

### 5.2 Rollout Sequence

1. **Pre-deploy:** Apply backward-compatible Postgres migrations, verify `meta.id_leases` headroom (`< 2^30`), provision `sma.stack.{new_stack_id}.*` Redpanda topics, and upload initial Data Epoch assets to CDN.
2. **Boot green:** Provision the green stack parallel to blue; verify controller quorum, Warm Pool `Ready` inventory, and Meta Redpanda consumers subscribed to `sma.stack.{new_stack_id}.*`.
3. **Flip login routing:** Direct new client logins to green Edge Nodes; place blue Edge Nodes into draining mode (reject new logins).
4. **Staggered graceful drain:** Blue Edge Nodes notify connected clients of the pending update/disconnect (ending with `EdgeEnvelope::LogoutComplete` in [`client_wire.yaml`](../schemas/engine/client_wire.yaml)) in staggered waves to avoid a thundering herd on green:
   - **Wave 1 (`t+0s`):** Safe-zone / lobby sessions.
   - **Wave 2 (`t+15s`):** Open-world non-combat sessions.
   - **Wave 3 (`t+30s`):** Active-combat sessions (grace window to finish encounter).
   - **Wave 4 (`t+60s`):** Hard disconnect for any remaining sessions.
5. **Drain confirmation & `'RETIRED'` stack gate:** Wait for blue entity count to reach `0`, stop all blue Arbiters and revoke their Redpanda producers, drain blue Meta consumers to committed `end_offset` across **every** partition of `sma.stack.{blue_stack_id}.hard_state` (including idle/empty partitions = `0`), and confirm zero unresolved `meta.dlq_pending` rows for `blue_stack_id`. Only after all four conditions hold may operators transition the blue stack from `'DRAINING'` to `'RETIRED'` (allowing future timeout/login reconciliation sweeps to omit `blue_stack_id`, `crash-recovery.md` §1.1).
6. **Teardown:** Retire blue consumers and delete blue Kubernetes resources (and old `sma.stack.{blue_stack_id}.*` topics after retention window).

### 5.3 Fail-Stop Controller Outage Runbook (`> 10s`)

Per [`ADR-0007`](../decisions/0007-v1-composition-simplifications.md) §2.1, v1 uses **fail-stop lease expiry with no readmission**:
- Standard 2–5s Raft leader elections complete inside `ARBITER_LEASE_DURATION_MS = 10000` (`10s`) with zero fencing.
- If the Mesh Controller loses quorum or becomes unreachable for **`> 10s`**, Arbiters intentionally execute irreversible output fencing shard-wide (halt ticks, drop outbound flush, close RUDP/Edge sockets, revoke Event Bus producer, wipe in-memory state) and begin attempting fresh `RegisterArbiter { arbiter_id: 0, ... }` handshakes.
- **Operator recovery steps:** (1) Restore Controller Raft quorum (observe `CONTROLLER_NEW_LEADER_GRACE_MS = 12000` after election); (2) confirm fresh `RegisterArbiterAck` mints new monotonic `arbiter_id`s and warm pool replenishes; (3) monitor Meta crash-recovery broker end-offset drain completion (`partition_end_offsets`) and refund backlog; (4) verify clients reconnect cleanly via Spawn Handshake.

### 5.4 Rollback & Independent Meta Deploys

- **Rollback:** Prior to Step 6 teardown, flip login routing back to blue, disconnect green sessions, and delete green.
- **Meta Worker Independence:** Stateless Meta workers interacting only via Redpanda and Postgres MAY roll independently via standard Kubernetes rolling updates when no wire/protocol/schema break exists.
