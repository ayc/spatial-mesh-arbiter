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

### 5.1 Shared vs. Per-Version Infrastructure

- **Shared (long-lived across deploys):**
  - **Postgres:** Durable Meta DB (backward-compatible schema migrations run prior to booting green), including the shared **`ownership_epoch_fences`** table keyed by `(stack_id, cell_id, fenced_epoch)` so every Meta Event Bus consumer worker across all partitions observes identical durable fences and blue/green stacks never collide on `(cell_id, ownership_epoch)`.
  - **Redpanda:** Event Bus topics shared across stacks; blue and green Meta workers MUST share the **same stable logical `consumer_group`** across deploys so `transactions.idempotency_keys (event_id, consumer_group)` deduplicates replays seamlessly rather than re-applying events under version-suffixed group names.
  - **Redis:** Ephemeral session registry (6s heartbeat TTL; drained sessions expire naturally).
- **Per-version (ephemeral per stack):** Each deployed stack receives a strictly monotonically incremented `stack_id: u32` (stamped onto every `HardEventRecord` and `OwnershipEpochFence`) isolating its Mesh Controller, Arbiter Warm Pool, Edge Nodes, AI Nodes, and Meta Platform worker deployments.

### 5.2 Rollout Sequence

1. **Pre-deploy:** Apply backward-compatible Postgres migrations and upload initial Data Epoch assets to CDN.
2. **Boot green:** Provision the green stack parallel to blue; verify controller quorum, Warm Pool `Ready` inventory, and Meta Redpanda consumers joined to the stable logical `consumer_group`.
3. **Flip login routing:** Direct new client logins to green Edge Nodes; place blue Edge Nodes into draining mode (reject new logins).
4. **Staggered graceful drain:** Blue Edge Nodes notify connected clients of the pending update/disconnect (ending with `EdgeEnvelope::LogoutComplete` in [`client_wire.yaml`](../schemas/engine/client_wire.yaml)) in staggered waves to avoid a thundering herd on green:
   - **Wave 1 (`t+0s`):** Safe-zone / lobby sessions.
   - **Wave 2 (`t+15s`):** Open-world non-combat sessions.
   - **Wave 3 (`t+30s`):** Active-combat sessions (grace window to finish encounter).
   - **Wave 4 (`t+60s`):** Hard disconnect for any remaining sessions.
5. **Drain confirmation:** Wait for blue entity count to reach `0` and blue Meta consumers to flush remaining `HardEventRecord` offsets.
6. **Teardown:** Delete blue Kubernetes resources while keeping the stable logical `consumer_group` active for green.

### 5.3 Rollback & Independent Meta Deploys

- **Rollback:** Prior to Step 6 teardown, flip login routing back to blue, disconnect green sessions, and delete green.
- **Meta Worker Independence:** Stateless Meta workers interacting only via Redpanda and Postgres MAY roll independently via standard Kubernetes rolling updates when no wire/protocol/schema break exists.
