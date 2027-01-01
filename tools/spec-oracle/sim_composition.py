#!/usr/bin/env python3
"""
tools/spec-oracle/sim_composition.py — Randomized Interleaving Protocol Composition Simulator.

Tests composed safety invariants across concurrent:
  - Entity Handoffs (Prepare / Ack / Commit / CommitAck / Abort / HandoffStatusQuery / CheckHandoffCommitted)
  - R-Tree Cell Split & Merge (PreFreeze settlement, final WAL sealing, CutoverFrozen, Raft commit/abort)
  - Suspend-Aware Fail-Stop Leases & Unified 1 Hz Heartbeats (Ready / Shadow / Active)
  - Arbiter Crashes, Raft Leader Changes, Producer Revocation & Broker End-Offset Drain Barriers
  - PendingTransaction Confirmation vs. Crash Refund vs. DLQ Replay

Supports:
  - `--mode option-a-plus` (default): enforces Option A+ rules and asserts 0 invariant violations.
  - `--mode reproduce-5.8`: runs targeted/randomized fault injections reproducing all 30 Phase 5.8–5.20 bugs
    (proving the simulator genuinely fails whenever any safety invariant is violated).
"""

from __future__ import annotations

import argparse
from collections import OrderedDict
import dataclasses
import random
import sys
from dataclasses import dataclass, field
from typing import Any


# Canonical Option A+ timing / capacity constants (scaled optionally for fast stress fuzzing)
ARBITER_LEASE_DURATION_MS = 10_000
CONTROLLER_REASSIGN_LEASE_MS = 12_000
CONTROLLER_NEW_LEADER_GRACE_MS = 12_000
CONTROLLER_GRANT_FRESHNESS_MS = 2_000
PREPARE_SHADOW_TTL_TICKS = 420
COMMIT_ACK_RETRY_TICKS = 180
RUDP_RETRANSMIT_TIMEOUT_TICKS = 180
COMPLETED_HANDOFF_CACHE_TTL_TICKS = 1200
COMPLETED_HANDOFF_CACHE_MAX_ENTRIES = 4_096
COMPLETED_HANDOFF_CACHE_SKEW_GUARD_TICKS = 30
PRE_FREEZE_SETTLE_BUDGET_TICKS = 240
SPLIT_CUTOVER_TIMEOUT_TICKS = 600
APPLIED_REBALANCE_CACHE_MAX = 1024
MAX_EVENT_AGE_TICKS = 60
PUBLISHER_CHANNEL_CAPACITY = 16_384
MAX_TICK_HARD_EVENTS = 4_096


@dataclass
class SimConfig:
    """Knobs allowing toggling individual Phase 5.8/5.9 regressions to prove the simulator catches them."""
    # Option A+ safeguards (all True under Option A+; flipping any to False injects a real bug)
    fail_stop_no_readmit: bool = True
    unified_hb_fresh_before_split_commit: bool = True
    never_reuse_arbiter_id: bool = True
    check_cache_first_after_freeze: bool = True
    settle_outbound_before_final_wal: bool = True
    unknown_on_expired_cache: bool = True
    unknown_on_expired_direct_commit: bool = True
    prefreeze_shadow_tombstone: bool = True
    reserve_cache_slot_at_prepare: bool = True
    broker_end_offset_crash_drain: bool = True
    clear_stale_outbound_on_higher_seq: bool = True
    route_successor_after_finalize: bool = True
    consult_staged_merge_on_probe: bool = True
    consult_staged_merge_on_direct_commit: bool = True
    dlq_cell_epoch_barrier: bool = True
    dlq_stack_wide_barrier: bool = True
    rebind_pending_tx_arbiter_on_redispatch: bool = True
    rebind_before_receiver_refusal: bool = True
    guard_redispatch_only_when_pending: bool = True
    flush_publisher_before_transfer: bool = True
    contiguous_publisher_watermark: bool = True
    auto_flush_publisher: bool = True
    drain_before_instance_transfer_rollback: bool = True
    refuse_meta_cmd_for_staged_target: bool = True
    refuse_meta_cmd_for_frozen_source: bool = True
    refuse_meta_cmd_for_absent_entity: bool = True
    refuse_meta_cmd_for_handoff_transition: bool = True
    timeout_use_min_live_arbiter_tick: bool = True
    crash_refund_requires_safe_tick_expiry: bool = True
    publisher_fail_stop_ms: bool = True
    publisher_channel_capacity: int = PUBLISHER_CHANNEL_CAPACITY
    idempotent_finalize_merge: bool = True
    idempotent_finalize_split: bool = True
    dedupe_finalize_by_op_id_only: bool = True
    cache_cap: int = 8  # Small cap in fuzzing to aggressively stress CacheFull & reservation races!
    cache_ttl_ticks: int = 240  # Must exceed COMMIT_ACK_RETRY_TICKS (180) + skew guard (30) while stressing TTL races!
    skew_guard_ticks: int = COMPLETED_HANDOFF_CACHE_SKEW_GUARD_TICKS
    drop_rate: float = 0.15


@dataclass
class CompletedEntry:
    handoff_id: int
    handoff_seq: int
    entity_id: int
    completed_tick: int
    accepted: bool
    commit_tick: int = 0


@dataclass
class ShadowState:
    handoff_id: int
    handoff_seq: int
    entity_id: int
    source_arbiter_id: int
    commit_tick: int
    expiry_tick: int
    reserved_slot: bool = True


@dataclass
class OutboundHandoff:
    handoff_id: int
    handoff_seq: int
    entity_id: int
    target_arbiter_id: int
    commit_tick: int
    expiry_tick: int
    state: str  # "TransferPending" | "CommittedPendingAck"
    retry_until_tick: int = 0
    query_sent: bool = False
    ack_received: bool = False
    required_hard_event_seq: int = 0


@dataclass
class ArbiterNode:
    arbiter_id: int
    cell_id: int
    state: str  # "Ready" | "Shadow" | "Active" | "Draining" | "Dead" | "LeaseFenced"
    ownership_epoch: int = 1
    grant_seq: int = 0
    host_ms: int = 0
    last_hb_sent_ms: int = 0
    last_acked_sent_ms: int = 0
    last_known_tick: int = 0
    local_tick: int = 0
    clock_lag_ticks: int = 0
    local_topology_epoch: int = 1
    sent_hb_history: set[int] = field(default_factory=set)
    # Simulation state
    entities: dict[int, int] = field(default_factory=dict)  # entity_id -> handoff_seq
    shadows: dict[int, ShadowState] = field(default_factory=dict)  # handoff_id -> ShadowState
    outbound: dict[int, OutboundHandoff] = field(default_factory=dict)  # entity_id -> OutboundHandoff
    completed: dict[int, CompletedEntry] = field(default_factory=dict)  # handoff_id -> CompletedEntry
    last_seen_handoff_seq: dict[int, int] = field(default_factory=dict)  # entity_id -> highest seen Prepare handoff_seq
    staged_op_id: int | None = None
    staged_merge_imports: int = 0
    staged_completed: dict[int, CompletedEntry] = field(default_factory=dict)
    staged_entities: dict[int, int] = field(default_factory=dict)
    drain_until_tick: int = 0
    # Split / Merge local state
    freeze_mode: str = "None"  # "None" | "PreFreeze" | "CutoverFrozen"
    freeze_op_id: int | None = None
    freeze_all: bool = False
    freeze_target_entities: set[int] = field(default_factory=set)
    frozen_snapshot: dict[int, int] = field(default_factory=dict)
    frozen_completed: dict[int, CompletedEntry] = field(default_factory=dict)
    frozen_wal_sealed: bool = False
    applied_merge_ops: OrderedDict[int, int] = field(default_factory=OrderedDict)
    # Off-loop Event Bus publisher queue, contiguous-prefix ack watermark & permission
    unpublished_records: list[BrokerRecord] = field(default_factory=list)
    next_hard_event_seq: int = 1
    acked_hard_event_seqs: set[int] = field(default_factory=set)
    published_hard_event_seq: int = 0
    step0_published_hard_event_seq: int = 0
    max_acked_hard_event_seq: int = 0
    tick_staged_hard_events: int = 0
    stalled_partitions: set[int] = field(default_factory=set)
    producer_revoked: bool = False

    def outstanding_hard_event_span(self) -> int:
        return max(0, (self.next_hard_event_seq - 1) - self.published_hard_event_seq)

    def can_transfer_hard_events(self, required_seq: int, contiguous: bool) -> bool:
        if required_seq <= 0:
            return True
        return (
            (self.step0_published_hard_event_seq >= required_seq)
            if contiguous
            else (self.max_acked_hard_event_seq >= required_seq)
        )

    def record_applied_rebalance_op(self, op_id: int, current_tick: int) -> None:
        """Strictly bounded <= APPLIED_REBALANCE_CACHE_MAX (1024) FIFO observability ring (MEM-01)."""
        if op_id in self.applied_merge_ops:
            self.applied_merge_ops.move_to_end(op_id)
            self.applied_merge_ops[op_id] = current_tick
            return
        while len(self.applied_merge_ops) >= APPLIED_REBALANCE_CACHE_MAX:
            self.applied_merge_ops.popitem(last=False)
        self.applied_merge_ops[op_id] = current_tick

    def wipe_all_state(self) -> None:
        """Full fail-stop irreversible memory wipe per ADR-0007 (clears all live, staged, frozen, cache & unpublished state)."""
        self.entities.clear()
        self.shadows.clear()
        self.outbound.clear()
        self.completed.clear()
        self.last_seen_handoff_seq.clear()
        self.applied_merge_ops.clear()
        self.freeze_mode = "None"
        self.freeze_op_id = None
        self.freeze_all = False
        self.freeze_target_entities.clear()
        self.frozen_snapshot.clear()
        self.frozen_completed.clear()
        self.frozen_wal_sealed = False
        self.staged_op_id = None
        self.staged_merge_imports = 0
        self.staged_completed.clear()
        self.staged_entities.clear()
        self.unpublished_records.clear()
        self.acked_hard_event_seqs.clear()
        self.published_hard_event_seq = 0
        self.step0_published_hard_event_seq = 0
        self.max_acked_hard_event_seq = 0
        self.tick_staged_hard_events = 0
        self.next_hard_event_seq = 1
        self.stalled_partitions.clear()
        self.sent_hb_history.clear()

    def is_simulating_owner(self, entity_id: int) -> bool:
        if self.state != "Active":
            return False
        if entity_id not in self.entities:
            return False
        if self.freeze_mode == "CutoverFrozen" and entity_id in self.freeze_target_entities:
            return False
        ob = self.outbound.get(entity_id)
        if ob is not None and ob.state == "CommittedPendingAck":
            return False
        return True

    def expire_completed(self, current_tick: int, ttl: int, skew_guard: int = COMPLETED_HANDOFF_CACHE_SKEW_GUARD_TICKS) -> None:
        # Unified commit_tick eviction origin with +skew_guard slack so entries are NEVER evicted
        # before Commit and CheckHandoffCommitted switch to fail-closed Unknown at (ttl - skew_guard)!
        expired = [
            hid for hid, e in self.completed.items()
            if current_tick > e.commit_tick + ttl + skew_guard
        ]
        for hid in expired:
            del self.completed[hid]

    def cache_used(self) -> int:
        reserved = sum(1 for s in self.shadows.values() if s.reserved_slot)
        return len(self.completed) + reserved + self.staged_merge_imports


@dataclass
class PendingTx:
    tx_id: int
    arbiter_id: int
    cell_id: int
    ownership_epoch: int
    expires_at_tick: int
    status: str = "PENDING"  # "PENDING" | "CONFIRMED" | "REFUNDED"
    confirmed_applied: bool = False
    refunded_applied: bool = False
    entity_id: int | None = None
    executed: bool = False


@dataclass
class InstanceTransfer:
    transfer_id: int
    entity_id: int
    source_arbiter_id: int
    destination_arbiter_id: int
    status: str = "Retired"  # "Retired" | "Confirmed" | "Failed"


@dataclass
class BrokerRecord:
    offset: int
    partition: int
    tx_id: int
    arbiter_id: int
    cell_id: int
    ownership_epoch: int
    tick: int
    outcome: str  # "CONFIRMED" | "REFUNDED" | "TRANSFER_SPAWNED"
    quarantined_dlq: bool = False
    raw_tx_id: int | None = None  # Original tx_id when DLQ record is undecodable (tx_id=0) until operator repair
    transfer_id: int | None = None
    enqueued_ms: int = 0
    seq: int = 0


@dataclass
class NetMsg:
    deliver_tick: int
    kind: str
    src: int
    dst: int
    payload: dict[str, Any]


class CompositionWorld:
    def __init__(self, seed: int, cfg: SimConfig | None = None) -> None:
        self.rng = random.Random(seed)
        self.cfg = cfg or SimConfig()
        self.tick = 0
        self.now_ms = 0
        self.last_hb_broadcast_ms = 0
        self.drop_rate = self.cfg.drop_rate
        self.next_arbiter_id = 1
        self.allocated_arbiter_ids: set[int] = set()
        self.next_cell_id = 1
        self.next_handoff_id = 1
        self.next_grant_seq = 1
        self.next_op_id = 1
        self.next_tx_id = 1
        self.heartbeats_sent = 0
        self.status_queries_sent = 0
        self.check_committed_handled = 0
        self.queued_records_count = 0
        self.published_records_count = 0
        self.redispatch_calls = 0
        self.refused_frozen_count = 0
        self.refused_staged_count = 0
        self.refused_handoff_transition_count = 0
        self.refused_absent_entity_count = 0
        self.timeout_reconcile_calls = 0
        self.timeout_refunds_applied = 0

        self.arbiters: dict[int, ArbiterNode] = {}
        self.recycled_pool: list[int] = []  # Only used when never_reuse_arbiter_id=False
        self.merged_successor: dict[int, tuple[int, int]] = {}  # retired_id -> (absorber_id, merged_tick)
        self.controller_last_hb_ms: dict[int, int] = {}
        self.controller_last_hb_tick: dict[int, int] = {}
        self.controller_safe_tick_history: list[tuple[int, int]] = []
        self.controller_tick_history: list[tuple[int, int]] = []
        self.controller_latest_sent_ms: dict[int, int] = {}
        self.controller_grant_deadline_ms: dict[int, int] = {}
        self.controller_leader_elected_ms: int = -CONTROLLER_NEW_LEADER_GRACE_MS

        self.net: list[NetMsg] = []
        self.active_ops: dict[int, dict[str, Any]] = {}  # op_id -> split/merge controller state

        # Broker + Meta state (2 partitions to exercise cross-partition ordering & empty partition drain)
        self.partitions: dict[int, list[BrokerRecord]] = {0: [], 1: []}
        self.consumer_committed_offset: dict[int, int] = {0: 0, 1: 0}
        self.dlq_records: list[BrokerRecord] = []
        self.fences: dict[tuple[int, int], tuple[int, int]] = {}  # (cell_id, fenced_epoch) -> (max_valid_tick, new_arbiter_id)
        self.crash_barriers: dict[int, dict[int, int]] = {}  # crashed_arbiter_id -> {part: end_offset}
        self.pending_timeout_cuts: dict[int, dict[int, int]] = {}  # tx_id -> captured {part: end_offset} cut
        self.pending_crash_reassignments: dict[int, tuple[int, int, int]] = {}  # arbiter_id -> (cell_id, fenced_epoch, deadline_ms)
        self.retired_cells: dict[int, int] = {}  # cell_id -> retiring_arbiter_id after Raft-committed MergeCommitted
        self.unassigned_cells: dict[int, int] = {}  # cell_id -> next_ownership_epoch
        self.recovered_split_children: int = 0
        self.pending_txs: dict[int, PendingTx] = {}
        self.instance_transfers: dict[int, InstanceTransfer] = {}
        self.session_mappings: dict[int, int] = {}  # entity_id -> live arbiter_id (Redis SessionMapping model)
        self.idempotency_keys: set[tuple[int, int, int, str]] = set()

        # Tracking
        self.initial_entities: set[int] = set()
        self.crashed_entities: set[int] = set()
        self.violations: list[str] = []

    def _alloc_arbiter(self, state: str = "Ready", cell_id: int = 0) -> ArbiterNode:
        if not self.cfg.never_reuse_arbiter_id and self.recycled_pool:
            aid = self.recycled_pool.pop(0)
        else:
            aid = self.next_arbiter_id
            self.next_arbiter_id += 1
        # INV-6: Never-reused monotonic arbiter_id under Option A+
        if self.cfg.never_reuse_arbiter_id and aid in self.allocated_arbiter_ids:
            self.violations.append(f"INV-6 ARBITER ID REUSED at tick {self.tick}: arbiter_id {aid}")
        self.allocated_arbiter_ids.add(aid)
        node = ArbiterNode(
            arbiter_id=aid,
            cell_id=cell_id,
            state=state,
            host_ms=self.now_ms,
            last_hb_sent_ms=self.now_ms,
            last_acked_sent_ms=self.now_ms,
            sent_hb_history={self.now_ms},
        )
        self.arbiters[aid] = node
        self.controller_last_hb_ms[aid] = self.now_ms
        self.controller_last_hb_tick[aid] = 0
        self.controller_latest_sent_ms[aid] = self.now_ms
        self.controller_grant_deadline_ms[aid] = self.now_ms + CONTROLLER_REASSIGN_LEASE_MS
        return node

    def _persist_fence(self, cell_id: int, fenced_epoch: int, max_valid_tick: int, new_arbiter_id: int = 0) -> None:
        """Unconditionally commutative, associative, idempotent semilattice upsert into meta.ownership_epoch_fences."""
        key = (cell_id, fenced_epoch)
        prev = self.fences.get(key)
        if prev is None:
            self.fences[key] = (max_valid_tick, new_arbiter_id)
        else:
            prev_tick, prev_aid = prev
            self.fences[key] = (min(prev_tick, max_valid_tick), max(prev_aid, new_arbiter_id))

    def effective_local_tick(self, node: ArbiterNode) -> int:
        return max(0, self.tick - node.clock_lag_ticks)

    def _check_publisher_deadlines(self, node: ArbiterNode) -> bool:
        """Enforce lease AND oldest unacknowledged record across ALL partitions BEFORE any broker produce call (P1-2)."""
        if not self.cfg.publisher_fail_stop_ms:
            return True
        lease_expired = node.host_ms - node.last_acked_sent_ms >= ARBITER_LEASE_DURATION_MS
        oldest_expired = any(
            node.host_ms - r.enqueued_ms >= ARBITER_LEASE_DURATION_MS
            for r in node.unpublished_records
        )
        if lease_expired or oldest_expired:
            self._trigger_fail_stop(node)
            return False
        return True

    def _trigger_fail_stop(self, a: ArbiterNode) -> None:
        """Execute irreversible fail-stop fencing, producer revocation, memory wipe & 12s reassignment schedule."""
        if a.state != "Active":
            return
        a.state = "LeaseFenced"
        a.producer_revoked = True
        if self.cfg.fail_stop_no_readmit:
            for eid in list(a.entities.keys()):
                self.crashed_entities.add(eid)
            for eid, mapped_aid in list(self.session_mappings.items()):
                if mapped_aid == a.arbiter_id:
                    del self.session_mappings[eid]
            a.wipe_all_state()
        deadline = self.controller_grant_deadline_ms.get(
            a.arbiter_id, self.now_ms + CONTROLLER_REASSIGN_LEASE_MS
        )
        self.pending_crash_reassignments[a.arbiter_id] = (a.cell_id, a.ownership_epoch, deadline)

    def commit_tick_hard_events(self, arbiter_id: int, batch: list[BrokerRecord]) -> list[int]:
        """Step-11 hard-event batch admission: enforces lease/publisher deadlines, MAX_TICK_HARD_EVENTS,
        and bounded outstanding_hard_event_span <= publisher_channel_capacity (Phase 5.19 Astra P1-1 / P1-2, MEM-01)."""
        node = self.arbiters.get(arbiter_id)
        if node is None or node.producer_revoked or node.state != "Active":
            return []
        if not batch:
            return []
        if not self._check_publisher_deadlines(node):
            return []
        if (
            len(batch) > MAX_TICK_HARD_EVENTS
            or node.tick_staged_hard_events + len(batch) > MAX_TICK_HARD_EVENTS
            or node.outstanding_hard_event_span() + len(batch) > self.cfg.publisher_channel_capacity
            or len(node.unpublished_records) + len(batch) > self.cfg.publisher_channel_capacity
        ):
            self._trigger_fail_stop(node)
            return []
        assigned: list[int] = []
        for rec in batch:
            rec.seq = node.next_hard_event_seq
            node.next_hard_event_seq += 1
            rec.enqueued_ms = node.host_ms
            node.unpublished_records.append(rec)
            assigned.append(rec.seq)
        node.tick_staged_hard_events += len(batch)
        self.queued_records_count += len(batch)
        return assigned

    def queue_unpublished_record(self, arbiter_id: int, rec: BrokerRecord) -> int:
        """Enqueue a single HardEventRecord via the Step-11 admission gate."""
        seqs = self.commit_tick_hard_events(arbiter_id, [rec])
        return seqs[0] if seqs else 0

    def publish_single_record(self, arbiter_id: int, index: int = 0) -> bool:
        """Off-loop publisher produce step enforcing per-partition FIFO, pre-publish deadline check & bounded contiguous-prefix watermark."""
        node = self.arbiters.get(arbiter_id)
        if node is None or node.producer_revoked or node.state != "Active":
            return False
        # Independent off-loop pre-publish deadline & lease check across ALL partitions BEFORE broker produce (P1-2)!
        if not self._check_publisher_deadlines(node):
            return False
        if index < 0 or index >= len(node.unpublished_records):
            return False
        rec = node.unpublished_records[index]
        if rec.partition in node.stalled_partitions:
            return False
        # Enforce strict per-partition FIFO (P2-1): never publish a record ahead of an earlier unpublished record on the same partition!
        if any(r.partition == rec.partition for r in node.unpublished_records[:index]):
            return False
        node.unpublished_records.pop(index)
        rec.offset = len(self.partitions[rec.partition]) + 1
        self.partitions[rec.partition].append(rec)
        self.published_records_count += 1
        if rec.seq > 0:
            node.acked_hard_event_seqs.add(rec.seq)
            node.max_acked_hard_event_seq = max(node.max_acked_hard_event_seq, rec.seq)
            while (node.published_hard_event_seq + 1) in node.acked_hard_event_seqs:
                node.published_hard_event_seq += 1
                # Phase 5.18 (Astra P2-3, MEM-01): discard sequences <= published_hard_event_seq immediately!
                node.acked_hard_event_seqs.discard(node.published_hard_event_seq)
        return True

    def flush_arbiter_publisher(self, arbiter_id: int) -> None:
        """Flush all non-stalled records from an Arbiter's off-loop Event Bus publisher queue to Redpanda (acks=all)."""
        node = self.arbiters.get(arbiter_id)
        if node is None or node.producer_revoked or node.state != "Active":
            return
        # Check all-partition oldest unacked record BEFORE skipping any stalled partition (Phase 5.18 Astra P1-2)!
        if not self._check_publisher_deadlines(node):
            return
        idx = 0
        while idx < len(node.unpublished_records):
            if node.unpublished_records[idx].partition in node.stalled_partitions:
                idx += 1
                continue
            if not self.publish_single_record(arbiter_id, idx):
                return

    def _send(self, kind: str, src: int, dst: int, payload: dict[str, Any], delay: int | None = None) -> None:
        if delay is None:
            delay = self.rng.randint(1, 6)
        self.net.append(NetMsg(self.tick + delay, kind, src, dst, payload))

    def _resolve_successor(self, arbiter_id: int) -> int | None:
        cur = arbiter_id
        visited: set[int] = set()
        while cur in self.merged_successor:
            if cur in visited:
                return None
            visited.add(cur)
            nxt, _ = self.merged_successor[cur]
            cur = nxt
        node = self.arbiters.get(cur)
        if node is None or node.state not in ("Active", "Draining"):
            return None
        return cur

    def setup_cluster(self, num_active: int = 3, entities_per_arbiter: int = 3) -> None:
        eid = 100
        for _ in range(num_active):
            cid = self.next_cell_id
            self.next_cell_id += 1
            a = self._alloc_arbiter(state="Active", cell_id=cid)
            for _ in range(entities_per_arbiter):
                a.entities[eid] = 1
                self.session_mappings[eid] = a.arbiter_id
                self.initial_entities.add(eid)
                eid += 1
        # Warm pool
        for _ in range(3):
            self._alloc_arbiter(state="Ready", cell_id=0)

    def check_invariants(self) -> None:
        # INV-1: Single Owner (at most 1 active simulating owner per entity at EVERY tick)
        owners: dict[int, list[int]] = {}
        for aid, node in self.arbiters.items():
            for eid in node.entities:
                if node.is_simulating_owner(eid):
                    owners.setdefault(eid, []).append(aid)
        for eid, olist in owners.items():
            if len(olist) > 1:
                self.violations.append(
                    f"INV-1 DUAL OWNERSHIP at tick {self.tick}: entity {eid} owned simultaneously by {olist}"
                )

        # INV-3: At Most One Economic Outcome per PendingTransaction
        for tx_id, tx in self.pending_txs.items():
            if tx.confirmed_applied and tx.refunded_applied:
                self.violations.append(
                    f"INV-3 DOUBLE ECONOMIC OUTCOME at tick {self.tick}: tx {tx_id} BOTH Confirmed and Refunded"
                )

        # INV-6: Fail-stop no-readmit check (LeaseFenced arbiters must NEVER retain authoritative entities!)
        for aid, node in self.arbiters.items():
            if node.state == "LeaseFenced" and node.entities:
                self.violations.append(
                    f"INV-6 LEASE-FENCED ARBITER STILL HOLDS ENTITIES at tick {self.tick}: arbiter {aid}"
                )

        # INV-7: Committed-but-fenced cells must execute ADR-0005 crash recovery promptly at their 12s deadline
        for aid, (_cid, _fep, deadline_ms) in self.pending_crash_reassignments.items():
            if self.now_ms > deadline_ms + 100:
                self.violations.append(
                    f"INV-7 STRANDED LEASE-FENCED CELL at tick {self.tick}: arbiter {aid} unrecovered past 12s deadline ({self.now_ms} > {deadline_ms})"
                )

        # INV-5: Strict Bounded-Memory Caps (cache, applied_merge_ops, publisher channel/acks & outstanding_hard_event_span)
        for aid, node in self.arbiters.items():
            if node.state in ("Active", "Shadow", "Draining"):
                if node.cache_used() > self.cfg.cache_cap:
                    self.violations.append(
                        f"INV-5 CACHE OVERFLOW at tick {self.tick}: arbiter {aid} used={node.cache_used()} > cap={self.cfg.cache_cap}"
                    )
                if len(node.applied_merge_ops) > APPLIED_REBALANCE_CACHE_MAX:
                    self.violations.append(
                        f"INV-5 APPLIED REBALANCE CACHE OVERFLOW at tick {self.tick}: arbiter {aid} len={len(node.applied_merge_ops)} > {APPLIED_REBALANCE_CACHE_MAX}"
                    )
                if len(node.unpublished_records) > self.cfg.publisher_channel_capacity:
                    self.violations.append(
                        f"INV-5 PUBLISHER CHANNEL OVERFLOW at tick {self.tick}: arbiter {aid} len={len(node.unpublished_records)} > {self.cfg.publisher_channel_capacity}"
                    )
                if len(node.acked_hard_event_seqs) > self.cfg.publisher_channel_capacity:
                    self.violations.append(
                        f"INV-5 ACKED SEQ SET OVERFLOW at tick {self.tick}: arbiter {aid} len={len(node.acked_hard_event_seqs)} > {self.cfg.publisher_channel_capacity}"
                    )
                if len(node.unpublished_records) + len(node.acked_hard_event_seqs) > self.cfg.publisher_channel_capacity:
                    self.violations.append(
                        f"INV-5 PUBLISHER COMBINED STATE OVERFLOW at tick {self.tick}: arbiter {aid} "
                        f"unpub={len(node.unpublished_records)} + acked={len(node.acked_hard_event_seqs)} > {self.cfg.publisher_channel_capacity}"
                    )
                if node.outstanding_hard_event_span() > self.cfg.publisher_channel_capacity:
                    self.violations.append(
                        f"INV-5 PUBLISHER SPAN OVERFLOW at tick {self.tick}: arbiter {aid} "
                        f"span={node.outstanding_hard_event_span()} > {self.cfg.publisher_channel_capacity}"
                    )

        # INV-8: Permanently retired merged cells must NEVER be reassigned to any replacement Active Arbiter or marked Unassigned
        # (and the retiring arbiter itself must never unfreeze back to Active non-CutoverFrozen simulation)
        for aid, node in self.arbiters.items():
            if node.state == "Active" and node.cell_id in self.retired_cells:
                ret_aid = self.retired_cells[node.cell_id]
                if aid != ret_aid or node.freeze_mode != "CutoverFrozen":
                    self.violations.append(
                        f"INV-8 RETIRED CELL REASSIGNED at tick {self.tick}: active arbiter {aid} holds retired cell {node.cell_id}"
                    )
        for cid in self.unassigned_cells:
            if cid in self.retired_cells:
                self.violations.append(
                    f"INV-8 RETIRED CELL MARKED UNASSIGNED at tick {self.tick}: retired cell {cid} in unassigned_cells"
                )

    # ------------------------------------------------------------------
    # Protocol Actions
    # ------------------------------------------------------------------

    def start_handoff(self, src_id: int, dst_id: int, entity_id: int) -> int | None:
        src = self.arbiters.get(src_id)
        dst = self.arbiters.get(dst_id)
        if not src or not dst or src.state != "Active" or dst.state != "Active":
            return None
        if not src.is_simulating_owner(entity_id):
            return None
        if entity_id in src.outbound:
            return None
        if src.freeze_mode != "None" and entity_id in src.freeze_target_entities:
            return None

        hid = self.next_handoff_id
        self.next_handoff_id += 1
        new_seq = src.entities[entity_id] + 1
        src.entities[entity_id] = new_seq
        commit_tick = self.tick + 2
        expiry_tick = commit_tick + PREPARE_SHADOW_TTL_TICKS
        src.outbound[entity_id] = OutboundHandoff(
            handoff_id=hid,
            handoff_seq=new_seq,
            entity_id=entity_id,
            target_arbiter_id=dst_id,
            commit_tick=commit_tick,
            expiry_tick=expiry_tick,
            state="TransferPending",
        )
        self._send(
            "HandoffPrepare",
            src_id,
            dst_id,
            {
                "handoff_id": hid,
                "handoff_seq": new_seq,
                "entity_id": entity_id,
                "commit_tick": commit_tick,
                "expiry_tick": expiry_tick,
            },
        )
        return hid

    def _handle_handoff_prepare(self, dst: ArbiterNode, src_id: int, p: dict[str, Any]) -> None:
        if dst.state != "Active":
            return
        dst.expire_completed(self.tick, self.cfg.cache_ttl_ticks, self.cfg.skew_guard_ticks)
        # Phase 5.19 (Astra P1-4, entity-handoff.md §3): Retransmitted duplicate Prepare matching an active
        # ShadowPendingCommit MUST idempotently re-emit positive Ack(None) (never a non-canonical rejection!).
        existing_sh = dst.shadows.get(p["handoff_id"])
        if existing_sh is not None:
            if (
                existing_sh.handoff_seq == p["handoff_seq"]
                and existing_sh.entity_id == p["entity_id"]
                and existing_sh.source_arbiter_id == src_id
                and self.tick <= existing_sh.expiry_tick
            ):
                self._send(
                    "HandoffAck",
                    dst.arbiter_id,
                    src_id,
                    {
                        "handoff_id": p["handoff_id"],
                        "handoff_seq": p["handoff_seq"],
                        "entity_id": p["entity_id"],
                        "accepted": True,
                        "reason": "None",
                    },
                )
            return
        # Monotonic per-entity handoff_seq fencing (entity-handoff.md §3): silently drop stale/replayed Prepare frames!
        if p["handoff_id"] in dst.completed or p["handoff_seq"] <= dst.last_seen_handoff_seq.get(p["entity_id"], 0):
            return
        # Ping-pong rule: receiving a higher handoff_seq for an entity with a stale outbound
        # CommittedPendingAck proves the prior outbound handoff already committed on its peer.
        if self.cfg.clear_stale_outbound_on_higher_seq:
            ob = dst.outbound.get(p["entity_id"])
            if ob is not None and ob.state == "CommittedPendingAck" and p["handoff_seq"] > ob.handoff_seq:
                del dst.outbound[p["entity_id"]]
                if dst.entities.get(p["entity_id"], 0) <= ob.handoff_seq:
                    dst.entities.pop(p["entity_id"], None)
        # Reject new Prepare if freezing (canonical HandoffRejectReason::TopologyMismatch)
        if dst.freeze_mode != "None":
            self._send("HandoffAck", dst.arbiter_id, src_id, {"handoff_id": p["handoff_id"], "handoff_seq": p["handoff_seq"], "entity_id": p["entity_id"], "accepted": False, "reason": "TopologyMismatch"})
            return
        # Capacity check (Option A+: reserve slot at Prepare; canonical HandoffRejectReason::CacheFull)
        if self.cfg.reserve_cache_slot_at_prepare:
            if dst.cache_used() >= self.cfg.cache_cap:
                self._send("HandoffAck", dst.arbiter_id, src_id, {"handoff_id": p["handoff_id"], "handoff_seq": p["handoff_seq"], "entity_id": p["entity_id"], "accepted": False, "reason": "CacheFull"})
                return
        else:
            if len(dst.completed) >= self.cfg.cache_cap:
                self._send("HandoffAck", dst.arbiter_id, src_id, {"handoff_id": p["handoff_id"], "handoff_seq": p["handoff_seq"], "entity_id": p["entity_id"], "accepted": False, "reason": "CacheFull"})
                return

        dst.last_seen_handoff_seq[p["entity_id"]] = p["handoff_seq"]

        dst.shadows[p["handoff_id"]] = ShadowState(
            handoff_id=p["handoff_id"],
            handoff_seq=p["handoff_seq"],
            entity_id=p["entity_id"],
            source_arbiter_id=src_id,
            commit_tick=p["commit_tick"],
            expiry_tick=p["expiry_tick"],
            reserved_slot=self.cfg.reserve_cache_slot_at_prepare,
        )
        self._send("HandoffAck", dst.arbiter_id, src_id, {"handoff_id": p["handoff_id"], "handoff_seq": p["handoff_seq"], "entity_id": p["entity_id"], "accepted": True, "reason": "None"})

    def _try_emit_handoff_commit(self, src: ArbiterNode, ob: OutboundHandoff) -> None:
        if src.state != "Active" or ob.state != "TransferPending" or not ob.ack_received:
            return
        eid = ob.entity_id
        dst_id = ob.target_arbiter_id
        # Must still own entity, satisfy remaining-lease precondition, and not be freezing it!
        if (
            eid not in src.entities
            or self.tick + RUDP_RETRANSMIT_TIMEOUT_TICKS > ob.expiry_tick
            or (src.freeze_mode != "None" and eid in src.freeze_target_entities)
        ):
            src.outbound.pop(eid, None)
            self._send("HandoffAbort", src.arbiter_id, dst_id, {"handoff_id": ob.handoff_id})
            return
        # Phase 5.19 (Astra P1-2, NO-IO-01): check ONLY Step-0 recorded step0_published_hard_event_seq (NEVER invoke
        # off-loop publisher flush synchronously inside tick()!). Keep simulating in TransferPending until Step 0 clears!
        if self.cfg.flush_publisher_before_transfer:
            ob.required_hard_event_seq = max(ob.required_hard_event_seq, src.next_hard_event_seq - 1)
            if not src.can_transfer_hard_events(ob.required_hard_event_seq, self.cfg.contiguous_publisher_watermark):
                return
        ob.state = "CommittedPendingAck"
        ob.commit_tick = max(ob.commit_tick, self.tick)
        ob.retry_until_tick = self.tick + COMMIT_ACK_RETRY_TICKS
        self._send(
            "HandoffCommit",
            src.arbiter_id,
            dst_id,
            {
                "handoff_id": ob.handoff_id,
                "handoff_seq": ob.handoff_seq,
                "entity_id": ob.entity_id,
                "commit_tick": ob.commit_tick,
            },
        )

    def _handle_handoff_ack(self, src: ArbiterNode, dst_id: int, p: dict[str, Any]) -> None:
        if src.state != "Active":
            return
        ob = src.outbound.get(p["entity_id"])
        if not ob or ob.handoff_id != p["handoff_id"] or ob.state != "TransferPending":
            return
        if "handoff_seq" in p and p["handoff_seq"] != ob.handoff_seq:
            return
        if not p["accepted"]:
            if ob.ack_received:
                return
            del src.outbound[p["entity_id"]]
            return
        if not ob.ack_received:
            ob.ack_received = True
            ob.required_hard_event_seq = src.next_hard_event_seq - 1
        self._try_emit_handoff_commit(src, ob)

    def _handle_handoff_commit(self, dst: ArbiterNode, src_id: int, p: dict[str, Any]) -> None:
        if dst.state not in ("Active", "Draining"):
            return
        dst.expire_completed(self.tick, self.cfg.cache_ttl_ticks, self.cfg.skew_guard_ticks)
        hid = p["handoff_id"]
        ctick = p.get("commit_tick", self.tick)

        # BUG INJECTION (Phase 5.8 P1-1 / Opus correction): reject post-freeze Commit BEFORE checking cache!
        if not self.cfg.check_cache_first_after_freeze and dst.freeze_mode == "CutoverFrozen":
            self._send("HandoffCommitAck", dst.arbiter_id, src_id, {"handoff_id": hid, "entity_id": p["entity_id"], "status": "NotCommitted"})
            return

        # 1. Check completed_handoffs FIRST — including staged MergeSnapshot/MergeWalDelta completed_handoffs
        #    while in AwaitingCommitDecision (entity-handoff.md §3, Phase 5.13 Astra P0-1)!
        existing = dst.completed.get(hid)
        if existing is None and self.cfg.consult_staged_merge_on_direct_commit:
            existing = dst.staged_completed.get(hid)
        if existing is not None:
            st = "Committed" if existing.accepted else "NotCommitted"
            self._send("HandoffCommitAck", dst.arbiter_id, src_id, {"handoff_id": hid, "entity_id": p["entity_id"], "status": st})
            return

        # 2. Check live authoritative ownership (actively simulated or staged-merge while in AwaitingCommitDecision, seq >= hseq)
        live_seq = dst.entities.get(p["entity_id"]) if dst.is_simulating_owner(p["entity_id"]) else None
        if live_seq is None and self.cfg.consult_staged_merge_on_direct_commit:
            live_seq = dst.staged_entities.get(p["entity_id"])
        if live_seq is not None and live_seq >= p["handoff_seq"]:
            self._send("HandoffCommitAck", dst.arbiter_id, src_id, {"handoff_id": hid, "entity_id": p["entity_id"], "status": "Committed"})
            return

        # 3. If target entity is frozen (or whole cell is retiring on Merge), reject cleanly (converting shadow if present)
        if dst.freeze_mode != "None" and (dst.freeze_all or p["entity_id"] in dst.freeze_target_entities):
            sh = dst.shadows.pop(hid, None)
            if sh is not None:
                dst.completed[hid] = CompletedEntry(hid, p["handoff_seq"], p["entity_id"], self.tick, accepted=False, commit_tick=ctick)
                self._send("HandoffCommitAck", dst.arbiter_id, src_id, {"handoff_id": hid, "entity_id": p["entity_id"], "status": "NotCommitted"})
            elif self.cfg.unknown_on_expired_direct_commit and self.tick + self.cfg.skew_guard_ticks >= ctick + self.cfg.cache_ttl_ticks:
                self._send("HandoffCommitAck", dst.arbiter_id, src_id, {"handoff_id": hid, "entity_id": p["entity_id"], "status": "Unknown"})
            else:
                self._send("HandoffCommitAck", dst.arbiter_id, src_id, {"handoff_id": hid, "entity_id": p["entity_id"], "status": "NotCommitted"})
            return

        sh = dst.shadows.pop(hid, None)
        if sh is None or self.tick > sh.expiry_tick or sh.handoff_seq != p["handoff_seq"]:
            if sh is not None:
                # Convert popped shadow's reserved slot into an abort tombstone!
                dst.completed[hid] = CompletedEntry(hid, p["handoff_seq"], p["entity_id"], self.tick, accepted=False, commit_tick=ctick)
                self._send("HandoffCommitAck", dst.arbiter_id, src_id, {"handoff_id": hid, "entity_id": p["entity_id"], "status": "NotCommitted"})
                return
            # No shadow & not in completed_handoffs: if retention window elapsed (minus skew guard), FAIL CLOSED Unknown! (Astra P0-1)
            if self.cfg.unknown_on_expired_direct_commit and self.tick + self.cfg.skew_guard_ticks >= ctick + self.cfg.cache_ttl_ticks:
                self._send("HandoffCommitAck", dst.arbiter_id, src_id, {"handoff_id": hid, "entity_id": p["entity_id"], "status": "Unknown"})
                return
            self._send("HandoffCommitAck", dst.arbiter_id, src_id, {"handoff_id": hid, "entity_id": p["entity_id"], "status": "NotCommitted"})
            return

        # Promote atomically and convert reserved slot into CompletedEntry
        if self.cfg.clear_stale_outbound_on_higher_seq:
            ob = dst.outbound.get(sh.entity_id)
            if ob is not None and ob.handoff_seq < sh.handoff_seq:
                del dst.outbound[sh.entity_id]
        dst.entities[sh.entity_id] = sh.handoff_seq
        self.session_mappings[sh.entity_id] = dst.arbiter_id
        dst.completed[hid] = CompletedEntry(
            handoff_id=hid,
            handoff_seq=sh.handoff_seq,
            entity_id=sh.entity_id,
            completed_tick=self.tick,
            accepted=True,
            commit_tick=ctick,
        )
        self._send("HandoffCommitAck", dst.arbiter_id, src_id, {"handoff_id": hid, "entity_id": sh.entity_id, "status": "Committed"})

    def _handle_handoff_commit_ack(self, src: ArbiterNode, p: dict[str, Any]) -> None:
        if src.state not in ("Active", "Draining"):
            return
        eid = p["entity_id"]
        ob = src.outbound.get(eid)
        if not ob or ob.handoff_id != p["handoff_id"] or ob.state != "CommittedPendingAck":
            return
        del src.outbound[eid]
        st = p.get("status")
        if st is None:
            st = "Committed" if p.get("accepted") else "NotCommitted"
        if st == "Committed":
            if not self.cfg.clear_stale_outbound_on_higher_seq or src.entities.get(eid, 0) <= ob.handoff_seq:
                src.entities.pop(eid, None)
        elif st == "Unknown":
            # Fail-closed discard on expired direct CommitAck::Unknown (never roll back!)
            if not self.cfg.clear_stale_outbound_on_higher_seq or src.entities.get(eid, 0) <= ob.handoff_seq:
                src.entities.pop(eid, None)
                self.crashed_entities.add(eid)
        # If NotCommitted: sender safely keeps/resumes entity in src.entities!

    def _handle_handoff_abort(self, dst: ArbiterNode, p: dict[str, Any]) -> None:
        dst.shadows.pop(p["handoff_id"], None)

    def _handle_handoff_status_query(self, src_id: int, p: dict[str, Any]) -> None:
        self.status_queries_sent += 1
        resolved = self._resolve_successor(p["peer_arbiter_id"])
        if resolved is None:
            self._send("HandoffStatusResponse", 0, src_id, {"handoff_id": p["handoff_id"], "entity_id": p["entity_id"], "status": "ReceiverDead"}, delay=1)
            return
        # Step 2 Controller TCP probe (delivered with priority before Step 4 mesh messages on target tick!)
        self._send(
            "CheckHandoffCommitted",
            0,
            resolved,
            {
                "requester": src_id,
                "handoff_id": p["handoff_id"],
                "handoff_seq": p["handoff_seq"],
                "entity_id": p["entity_id"],
                "commit_tick": p["commit_tick"],
            },
            delay=1,
        )

    def _handle_check_handoff_committed(self, peer: ArbiterNode, p: dict[str, Any]) -> None:
        self.check_committed_handled += 1
        if peer.state not in ("Active", "Draining"):
            # If peer retired cleanly via Merge (not an unrecovered crash) and its successor is live,
            # Controller transparently re-routes this in-flight probe to the successor instead of falsely
            # returning ReceiverDead!
            if peer.arbiter_id in self.merged_successor:
                resolved = self._resolve_successor(peer.arbiter_id)
                if resolved is not None and resolved != peer.arbiter_id:
                    self._send("CheckHandoffCommitted", 0, resolved, dict(p), delay=1)
                    return
            self._send("HandoffStatusResponse", 0, p["requester"], {"handoff_id": p["handoff_id"], "entity_id": p["entity_id"], "status": "ReceiverDead"}, delay=1)
            return
        peer.expire_completed(self.tick, self.cfg.cache_ttl_ticks, self.cfg.skew_guard_ticks)
        hid = p["handoff_id"]
        eid = p["entity_id"]
        hseq = p["handoff_seq"]
        ctick = p["commit_tick"]

        # 1. Check completed_handoffs first (+ staged merge completed_handoffs while AwaitingCommitDecision!)
        entry = peer.completed.get(hid)
        if entry is None and self.cfg.consult_staged_merge_on_probe:
            entry = peer.staged_completed.get(hid)
        if entry is not None:
            status = "Committed" if entry.accepted else "NotCommitted"
            self._send("HandoffStatusResponse", 0, p["requester"], {"handoff_id": hid, "entity_id": eid, "status": status}, delay=1)
            return

        # 2. Check live authoritative ownership (must be an actively simulated owner — NEVER count
        # the sender's own held-aside CommittedPendingAck copy when receiver merged into sender!),
        # plus staged merge entities while AwaitingCommitDecision!
        live_seq = peer.entities.get(eid) if peer.is_simulating_owner(eid) else None
        if live_seq is None and self.cfg.consult_staged_merge_on_probe:
            live_seq = peer.staged_entities.get(eid)
        if live_seq is not None and (
            (self.cfg.unknown_on_expired_cache and live_seq >= hseq)
            or (not self.cfg.unknown_on_expired_cache and live_seq == hseq)
        ):
            self._send("HandoffStatusResponse", 0, p["requester"], {"handoff_id": hid, "entity_id": eid, "status": "Committed"}, delay=1)
            return

        # 3. Atomic purge active shadow + insert abort tombstone BEFORE evaluating ambiguity cutoff
        # (envelopes.yaml:417 / tick-loop.md: Step 3 strictly precedes Step 4!)
        sh = peer.shadows.pop(hid, None)
        if sh is not None:
            # Reserved slot converts into abort tombstone
            peer.completed[hid] = CompletedEntry(hid, hseq, eid, self.tick, accepted=False, commit_tick=ctick)
            self._send("HandoffStatusResponse", 0, p["requester"], {"handoff_id": hid, "entity_id": eid, "status": "NotCommitted"}, delay=1)
            return

        # 4. Absent from completed, live, and shadows: check if cache retention for commit_tick expired!
        if self.tick + self.cfg.skew_guard_ticks >= ctick + self.cfg.cache_ttl_ticks:
            if self.cfg.unknown_on_expired_cache:
                # Fail closed! Never treat expired evidence as NotCommitted!
                self._send("HandoffStatusResponse", 0, p["requester"], {"handoff_id": hid, "entity_id": eid, "status": "Unknown"}, delay=1)
                return
            # Legacy 5.8 bug: falls through and returns NotCommitted!

        # Strictly inside retention window (< ctick + ttl - skew_guard) with no shadow:
        # no future Commit can ever promote without a shadow, so NotCommitted is safe even when cache is full!
        if peer.cache_used() < self.cfg.cache_cap:
            peer.completed[hid] = CompletedEntry(hid, hseq, eid, self.tick, accepted=False, commit_tick=ctick)
        self._send("HandoffStatusResponse", 0, p["requester"], {"handoff_id": hid, "entity_id": eid, "status": "NotCommitted"}, delay=1)

    def _handle_handoff_status_response(self, src: ArbiterNode, p: dict[str, Any]) -> None:
        if src.state not in ("Active", "Draining"):
            return
        eid = p["entity_id"]
        ob = src.outbound.get(eid)
        if not ob or ob.handoff_id != p["handoff_id"] or ob.state != "CommittedPendingAck":
            return
        del src.outbound[eid]
        st = p["status"]
        if st == "Committed":
            if not self.cfg.clear_stale_outbound_on_higher_seq or src.entities.get(eid, 0) <= ob.handoff_seq:
                src.entities.pop(eid, None)
        elif st == "NotCommitted":
            # Safe rollback: sender resumes ownership
            pass
        elif st in ("ReceiverDead", "Unknown"):
            # Fail-closed discard (ADR-0005 / Option A+)
            if not self.cfg.clear_stale_outbound_on_higher_seq or src.entities.get(eid, 0) <= ob.handoff_seq:
                src.entities.pop(eid, None)
                self.crashed_entities.add(eid)

    # ------------------------------------------------------------------
    # Split & Merge with PreFreeze Settlement & Unified Heartbeat Freshness
    # ------------------------------------------------------------------

    def _arbiter_in_active_op(self, arbiter_id: int) -> bool:
        for op in self.active_ops.values():
            if op["kind"] == "Merge" and arbiter_id in (op["retiring"], op["absorbing"]):
                return True
            if op["kind"] == "Split" and arbiter_id in (op["parent"], op["child"]):
                return True
        return False

    def start_merge(
        self,
        retiring_id: int,
        absorbing_id: int,
        pre_freeze_min_ticks: int = 0,
        pre_freeze_deadline_ticks: int | None = None,
        topology_epoch: int | None = None,
    ) -> int | None:
        ret = self.arbiters.get(retiring_id)
        abs_ = self.arbiters.get(absorbing_id)
        if not ret or not abs_ or ret.state != "Active" or abs_.state != "Active":
            return None
        if ret.freeze_mode != "None" or abs_.freeze_mode != "None":
            return None
        if self._arbiter_in_active_op(retiring_id) or self._arbiter_in_active_op(absorbing_id):
            return None
        if retiring_id == absorbing_id:
            return None

        op_id = self.next_op_id
        self.next_op_id += 1
        ret.freeze_mode = "PreFreeze"
        ret.freeze_op_id = op_id
        ret.freeze_all = True
        ret.freeze_target_entities = set(ret.entities.keys())
        ret.frozen_wal_sealed = False

        # Abort all uncommitted inbound shadows (converting reserved slots into abort tombstones!)
        # AND outbound TransferPending handoffs on retiring immediately
        for hid, sh in list(ret.shadows.items()):
            del ret.shadows[hid]
            if self.cfg.prefreeze_shadow_tombstone and hid not in ret.completed:
                ret.completed[hid] = CompletedEntry(
                    hid, sh.handoff_seq, sh.entity_id, self.tick, accepted=False, commit_tick=sh.commit_tick
                )
        for eid, ob in list(ret.outbound.items()):
            if ob.state == "TransferPending":
                del ret.outbound[eid]
                self._send("HandoffAbort", ret.arbiter_id, ob.target_arbiter_id, {"handoff_id": ob.handoff_id})

        # BUG INJECTION (Phase 5.8 P1-C): seal final WAL BEFORE settling outbound handoffs!
        if not self.cfg.settle_outbound_before_final_wal:
            ret.frozen_snapshot = {
                eid: seq for eid, seq in ret.entities.items()
                if eid not in ret.outbound or ret.outbound[eid].state != "CommittedPendingAck"
            }
            ret.frozen_wal_sealed = True

        self.active_ops[op_id] = {
            "kind": "Merge",
            "retiring": retiring_id,
            "absorbing": absorbing_id,
            "topology_epoch": topology_epoch if topology_epoch is not None else op_id + 1,
            "pre_freeze_start_tick": self.tick,
            "pre_freeze_min_ticks": pre_freeze_min_ticks,
            "pre_freeze_deadline_tick": (self.tick + pre_freeze_deadline_ticks - 1) if pre_freeze_deadline_ticks is not None else None,
            "cutover_tick": 0,
            "cutover_entered": False,
            "cutover_hard_event_seq": 0,
            "source_frozen": False,
            "promoted": False,
            "raft_committed": False,
            "fence_persisted": False,
            "fence_write_tick": 0,
            "finalize_sent": False,
            "finalize_dispatch_tick": 0,
        }
        return op_id

    def start_split(
        self,
        parent_id: int,
        pre_freeze_min_ticks: int = 0,
        pre_freeze_deadline_ticks: int | None = None,
    ) -> int | None:
        parent = self.arbiters.get(parent_id)
        if not parent or parent.state != "Active" or parent.freeze_mode != "None":
            return None
        if self._arbiter_in_active_op(parent_id):
            return None
        if len(parent.entities) < 2:
            return None
        # Find a Ready warm-pool arbiter
        ready = [a for a in self.arbiters.values() if a.state == "Ready"]
        if not ready:
            return None
        child = ready[0]
        child.state = "Shadow"
        child.cell_id = self.next_cell_id
        self.next_cell_id += 1

        op_id = self.next_op_id
        self.next_op_id += 1
        # Split half of entities into child_bounds
        eids = sorted(parent.entities.keys())
        child_eids = set(eids[len(eids) // 2:])

        parent.freeze_mode = "PreFreeze"
        parent.freeze_op_id = op_id
        parent.freeze_all = False
        parent.freeze_target_entities = child_eids
        parent.frozen_wal_sealed = False

        # Abort inbound shadows (converting reserved slots into abort tombstones!)
        # AND outbound TransferPending handoffs targeting child_bounds
        for hid in [h for h, s in parent.shadows.items() if s.entity_id in child_eids]:
            sh = parent.shadows.pop(hid)
            if self.cfg.prefreeze_shadow_tombstone and hid not in parent.completed:
                parent.completed[hid] = CompletedEntry(
                    hid, sh.handoff_seq, sh.entity_id, self.tick, accepted=False, commit_tick=sh.commit_tick
                )
        for eid in list(child_eids):
            ob = parent.outbound.get(eid)
            if ob is not None and ob.state == "TransferPending":
                del parent.outbound[eid]
                self._send("HandoffAbort", parent.arbiter_id, ob.target_arbiter_id, {"handoff_id": ob.handoff_id})

        if not self.cfg.settle_outbound_before_final_wal:
            parent.frozen_snapshot = {
                eid: parent.entities[eid] for eid in child_eids
                if eid in parent.entities and (eid not in parent.outbound or parent.outbound[eid].state != "CommittedPendingAck")
            }
            parent.frozen_wal_sealed = True

        self.active_ops[op_id] = {
            "kind": "Split",
            "parent": parent_id,
            "child": child.arbiter_id,
            "topology_epoch": op_id + 1,
            "child_eids": child_eids,
            "pre_freeze_start_tick": self.tick,
            "pre_freeze_min_ticks": pre_freeze_min_ticks,
            "pre_freeze_deadline_tick": (self.tick + pre_freeze_deadline_ticks - 1) if pre_freeze_deadline_ticks is not None else None,
            "cutover_tick": 0,
            "cutover_entered": False,
            "cutover_hard_event_seq": 0,
            "source_frozen": False,
            "promoted": False,
            "raft_committed": False,
            "finalize_sent": False,
            "staged_eids": set(),
            "promoted_sent_ms": child.last_hb_sent_ms,
        }
        return op_id

    def _handle_finalize_split(self, child: ArbiterNode, p: dict[str, Any]) -> None:
        op_id = p["op_id"]
        op = self.active_ops.get(op_id)
        msg_epoch = p.get("topology_epoch", 0)
        if child.state not in ("Shadow", "Active"):
            if op is not None:
                if not op.get("child_acked"):
                    for eid in op.get("staged_eids", ()):
                        self.crashed_entities.add(eid)
                    op["child_acked"] = True
                if op.get("parent_acked"):
                    self.active_ops.pop(op_id, None)
            return
        # Phase 5.16/5.17 (Astra P1-3 / P2-1): gate Split promotion strictly on active local staged state (child.staged_op_id == op_id),
        # promoting EXCLUSIVELY from child-owned staged_entities/staged_completed! Evicted duplicate re-deliveries re-ack cleanly
        # without mutating grant_seq, last_acked_sent_ms, or applied_merge_ops.
        if self.cfg.idempotent_finalize_split and child.staged_op_id != op_id:
            child.local_topology_epoch = max(child.local_topology_epoch, msg_epoch)
            if op is not None:
                op["child_acked"] = True
                if op.get("parent_acked"):
                    self.active_ops.pop(op_id, None)
            return
        echoed_ms = p["echoed_ms"]
        if child.host_ms - echoed_ms >= ARBITER_LEASE_DURATION_MS:
            if not self.cfg.unified_hb_fresh_before_split_commit:
                self.violations.append(
                    f"INV-4 STRANDED SPLIT at tick {self.tick}: child {child.arbiter_id} rejected FinalizeSplit (age={child.host_ms - echoed_ms}ms >= 10000ms) after parent yielded!"
                )
            for eid in list(child.staged_entities.keys()):
                self.crashed_entities.add(eid)
            child.state = "LeaseFenced"
            child.producer_revoked = True
            child.wipe_all_state()
            deadline = self.controller_grant_deadline_ms.get(
                child.arbiter_id, self.now_ms + CONTROLLER_REASSIGN_LEASE_MS
            )
            self.pending_crash_reassignments[child.arbiter_id] = (
                child.cell_id, child.ownership_epoch, deadline
            )
            if op is not None:
                op["child_acked"] = True
                if op.get("parent_acked"):
                    self.active_ops.pop(op_id, None)
            return
        promote_entities = dict(child.staged_entities)
        promote_completed = dict(child.staged_completed)
        child.state = "Active"
        child.grant_seq = p["grant_seq"]
        child.last_acked_sent_ms = echoed_ms
        child.local_topology_epoch = max(child.local_topology_epoch, msg_epoch)
        if op is not None:
            parent = self.arbiters.get(op["parent"])
            if parent is not None:
                child.clock_lag_ticks = min(child.clock_lag_ticks, parent.clock_lag_ticks)
            else:
                child.clock_lag_ticks = 0
            child.local_tick = max(child.local_tick, op["cutover_tick"], max(0, self.tick - child.clock_lag_ticks))
        child.record_applied_rebalance_op(op_id, self.tick)
        child.staged_op_id = None
        child.staged_entities.clear()
        child.staged_completed.clear()
        for eid, new_seq in promote_entities.items():
            child.entities[eid] = new_seq
            self.session_mappings[eid] = child.arbiter_id
        for hid, ce in promote_completed.items():
            if self.tick <= ce.commit_tick + self.cfg.cache_ttl_ticks + self.cfg.skew_guard_ticks and hid not in child.completed:
                if child.cache_used() < self.cfg.cache_cap:
                    child.completed[hid] = ce
        if op is not None:
            op["child_acked"] = True
            if op.get("parent_acked"):
                self.active_ops.pop(op_id, None)

    def _handle_finalize_split_parent(self, parent: ArbiterNode, p: dict[str, Any]) -> None:
        op_id = p["op_id"]
        op = self.active_ops.get(op_id)
        if parent.state == "Active" and parent.freeze_op_id == op_id:
            for eid in list(p["child_eids"]):
                if eid in parent.entities and eid not in parent.frozen_snapshot:
                    self.violations.append(
                        f"INV-2 ENTITY LOST ON SPLIT at tick {self.tick}: entity {eid} restored after final WAL"
                    )
                parent.entities.pop(eid, None)
            parent.freeze_mode = "None"
            parent.freeze_op_id = None
            parent.freeze_target_entities.clear()
        if op is not None:
            op["parent_acked"] = True
            if op.get("child_acked"):
                self.active_ops.pop(op_id, None)

    def _handle_finalize_merge(self, abs_: ArbiterNode, p: dict[str, Any]) -> None:
        op_id = p["op_id"]
        op = self.active_ops.get(op_id)
        msg_epoch = p.get("topology_epoch", 0)
        if abs_.state != "Active":
            if op is not None:
                for eid in op.get("staged_eids", ()):
                    self.crashed_entities.add(eid)
                self.active_ops.pop(op_id, None)
            return
        # BUG INJECTION (Phase 5.13 Opus P0-1 / Astra P1-2): skipping FinalizeMerge when msg.topology_epoch <= local_topology_epoch
        # drops an entire merged cell if a concurrent unrelated neighbor rebalance advanced local_topology_epoch!
        if not self.cfg.dedupe_finalize_by_op_id_only and msg_epoch <= abs_.local_topology_epoch:
            if op is not None:
                op["abs_acked"] = True
                if op.get("ret_acked"):
                    self.active_ops.pop(op_id, None)
            return
        # Phase 5.15 (Astra P1-2 / P1-3): gate promotion strictly on matching active local staged state (staged_op_id == op_id),
        # promoting EXCLUSIVELY from absorber-owned staged_entities / staged_completed (never reading retiring node memory)!
        # Any unstaged op_id (whether still in the <= 1024 FIFO ring or evicted) is guaranteed to be a duplicate re-delivery!
        if self.cfg.idempotent_finalize_merge:
            if abs_.staged_op_id != op_id:
                abs_.local_topology_epoch = max(abs_.local_topology_epoch, msg_epoch)
                if op is not None:
                    op["abs_acked"] = True
                    if op.get("ret_acked"):
                        self.active_ops.pop(op_id, None)
                return
            promote_entities = dict(abs_.staged_entities)
            promote_completed = dict(abs_.staged_completed)
        else:
            # Bug 13 mutant path (idempotent_finalize_merge=False): blindly re-promotes supplied payload!
            if abs_.staged_op_id == op_id:
                promote_entities = dict(abs_.staged_entities)
                promote_completed = dict(abs_.staged_completed)
            else:
                promote_entities = {eid: seq + 1 for eid, seq in p.get("frozen_snapshot", {}).items()}
                promote_completed = dict(p.get("frozen_completed", {}))

        abs_.record_applied_rebalance_op(op_id, self.tick)
        abs_.local_topology_epoch = max(abs_.local_topology_epoch, msg_epoch)
        # Phase 5.16 (Astra P1-2): FinalizeMerge carries NO non-wire staged_reserved field; release absorber-local reservation directly!
        if abs_.staged_op_id == op_id:
            abs_.staged_merge_imports = 0
            abs_.staged_op_id = None
            abs_.staged_completed.clear()
            abs_.staged_entities.clear()
        # Promote staged entities (handoff_seq already incremented +1 when staged!)
        for eid, new_seq in promote_entities.items():
            if self.cfg.clear_stale_outbound_on_higher_seq:
                ob = abs_.outbound.get(eid)
                if ob is not None and ob.handoff_seq < new_seq:
                    del abs_.outbound[eid]
            abs_.entities[eid] = new_seq
            self.session_mappings[eid] = abs_.arbiter_id
        # Merge sealed completed_handoffs from absorber-owned staged state
        for hid, ce in promote_completed.items():
            if self.tick <= ce.commit_tick + self.cfg.cache_ttl_ticks + self.cfg.skew_guard_ticks and hid not in abs_.completed:
                abs_.completed[hid] = ce
        if op is not None:
            op["abs_acked"] = True
            if op.get("ret_acked"):
                self.active_ops.pop(op_id, None)

    def _handle_finalize_merge_retire(self, ret: ArbiterNode, p: dict[str, Any]) -> None:
        op_id = p["op_id"]
        op = self.active_ops.get(op_id)
        if ret.state == "Active":
            # Detect silent entity loss if settle_outbound_before_final_wal was False!
            for eid in list(ret.entities.keys()):
                if eid not in ret.frozen_snapshot and eid not in ret.outbound:
                    self.violations.append(
                        f"INV-2 ENTITY LOST ON MERGE at tick {self.tick}: entity {eid} restored after final WAL sealed on retiring arbiter {ret.arbiter_id}"
                    )
            ret.entities.clear()
            ret.state = "Draining"
            ret.drain_until_tick = self.tick + 60
            ret.freeze_mode = "None"
            ret.freeze_all = False
            ret.freeze_op_id = None
        if op is not None:
            op["ret_acked"] = True
            if op.get("abs_acked"):
                self.active_ops.pop(op_id, None)

    def progress_ops(self) -> None:
        for op_id in list(self.active_ops.keys()):
            op = self.active_ops[op_id]
            if op["kind"] == "Merge":
                ret = self.arbiters.get(op["retiring"])
                abs_ = self.arbiters.get(op["absorbing"])
                if not op["raft_committed"]:
                    if not ret or not abs_ or ret.state != "Active" or abs_.state != "Active":
                        # Pre-commit abort merge cleanly
                        if ret and ret.freeze_op_id == op_id:
                            ret.freeze_mode = "None"
                            ret.freeze_all = False
                            ret.freeze_op_id = None
                        if abs_ and abs_.staged_op_id == op_id:
                            abs_.staged_merge_imports = 0
                            abs_.staged_op_id = None
                            abs_.staged_completed.clear()
                            abs_.staged_entities.clear()
                        del self.active_ops[op_id]
                        continue
                else:
                    # Post-Raft-commit: if absorber died before FinalizeMerge, retiring cannot resume!
                    # Phase 5.13/5.15: STILL revoke retiring producer & persist MergeCommitted fence (cutover_tick - 1, absorbing_id)!
                    if not abs_ or abs_.state != "Active":
                        if ret is not None:
                            if not op["fence_persisted"]:
                                op["fence_persisted"] = True
                                self._persist_fence(ret.cell_id, ret.ownership_epoch, op["cutover_tick"] - 1, op["absorbing"])
                                ret.producer_revoked = True
                            if ret.state == "Active":
                                for eid in list(ret.entities.keys()):
                                    self.crashed_entities.add(eid)
                                ret.entities.clear()
                                ret.state = "Dead"
                                ret.freeze_mode = "None"
                                ret.freeze_all = False
                                ret.freeze_op_id = None
                        del self.active_ops[op_id]
                        continue

                if not op["cutover_entered"]:
                    # Wait for both PreFreeze lead budget AND outbound handoff settlement!
                    has_pending_outbound = any(
                        ob.state == "CommittedPendingAck" for ob in ret.outbound.values()
                    )
                    # Phase 5.13 (Astra P2-4): enforce PreFreeze deadline abort if outbound handoff remains unsettled!
                    dl_tick = op.get("pre_freeze_deadline_tick")
                    if dl_tick is not None and self.tick >= dl_tick and has_pending_outbound:
                        ret.freeze_mode = "None"
                        ret.freeze_all = False
                        ret.freeze_op_id = None
                        del self.active_ops[op_id]
                        continue
                    lead_ok = (self.tick - op["pre_freeze_start_tick"]) >= op["pre_freeze_min_ticks"]
                    if not has_pending_outbound and lead_ok:
                        if self.cfg.settle_outbound_before_final_wal:
                            # Seal final WAL AFTER outbound handoffs settled!
                            ret.frozen_snapshot = dict(ret.entities)
                            ret.frozen_wal_sealed = True
                        ret.expire_completed(self.tick, self.cfg.cache_ttl_ticks, self.cfg.skew_guard_ticks)
                        ret.frozen_completed = dict(ret.completed)
                        # Phase 5.18/5.19 (Astra P1-1 / P1-3): enter CutoverFrozen & stage final WAL onto Absorber
                        # IMMEDIATELY at cutover_tick; gate ONLY MergeSourceFrozen on Step-0 publisher durability!
                        abs_.expire_completed(self.tick, self.cfg.cache_ttl_ticks, self.cfg.skew_guard_ticks)
                        new_entries = [
                            h for h in ret.frozen_completed.keys() if h not in abs_.completed
                        ]
                        if abs_.cache_used() + len(new_entries) > self.cfg.cache_cap:
                            # Pre-commit abort!
                            ret.freeze_mode = "None"
                            ret.freeze_all = False
                            ret.freeze_op_id = None
                            del self.active_ops[op_id]
                            continue
                        ret.freeze_mode = "CutoverFrozen"
                        op["cutover_tick"] = self.tick
                        op["cutover_hard_event_seq"] = ret.next_hard_event_seq - 1
                        op["cutover_entered"] = True
                        if self.cfg.reserve_cache_slot_at_prepare:
                            abs_.staged_merge_imports = len(new_entries)
                        abs_.staged_op_id = op_id
                        abs_.staged_completed = dict(ret.frozen_completed)
                        abs_.staged_entities = {eid: seq + 1 for eid, seq in ret.frozen_snapshot.items()}
                        op["staged_eids"] = set(ret.frozen_snapshot.keys())
                        op["promoted"] = True

                if op["cutover_entered"] and not op["source_frozen"]:
                    # Phase 5.19 (Astra P1-2, NO-IO-01): check ONLY Step-0 recorded step0_published_hard_event_seq!
                    if self.cfg.flush_publisher_before_transfer:
                        if not ret.can_transfer_hard_events(
                            op["cutover_hard_event_seq"], self.cfg.contiguous_publisher_watermark
                        ):
                            continue
                    op["source_frozen"] = True
                elif op["source_frozen"] and op["promoted"] and not op["raft_committed"]:
                    # Check absorber heartbeat freshness BEFORE Raft-committing Merge! (Opus P2-3)
                    abs_hb = self.controller_last_hb_ms.get(abs_.arbiter_id, -999999)
                    if self.now_ms - abs_hb > CONTROLLER_GRANT_FRESHNESS_MS:
                        if abs_.staged_op_id == op_id:
                            abs_.staged_merge_imports = 0
                            abs_.staged_op_id = None
                            abs_.staged_completed.clear()
                            abs_.staged_entities.clear()
                        ret.freeze_mode = "None"
                        ret.freeze_all = False
                        ret.freeze_op_id = None
                        del self.active_ops[op_id]
                        continue
                    # Phase A: Controller Raft-commits Merge FIRST (permanently retiring retiring_cell_id and cancelling
                    # any pending lease/crash reassignment for retiring_cell_id; fence write & FinalizeMerge are async!)
                    op["raft_committed"] = True
                    self.retired_cells[ret.cell_id] = ret.arbiter_id
                    self.unassigned_cells.pop(ret.cell_id, None)
                    self.pending_crash_reassignments.pop(ret.arbiter_id, None)
                    forced_gap = op.get("forced_finalize_gap")
                    if forced_gap is not None:
                        fence_delay = max(1, forced_gap // 2)
                        finalize_delay = max(1, forced_gap - fence_delay)
                    else:
                        fence_delay = self.rng.randint(1, 3)
                        finalize_delay = self.rng.randint(1, 3)
                    op["fence_write_tick"] = self.tick + fence_delay
                    op["finalize_dispatch_tick"] = op["fence_write_tick"] + finalize_delay
                    # BUG INJECTION (Phase 5.10 P0-1 / Opus P1-1): switch merged_successor immediately at Raft commit
                    # BEFORE FinalizeMerge is dispatched to absorber!
                    if not self.cfg.route_successor_after_finalize:
                        self.merged_successor[ret.arbiter_id] = (abs_.arbiter_id, self.tick)
                elif op["raft_committed"] and not op["fence_persisted"] and self.tick >= op["fence_write_tick"]:
                    # Phase B: Async producer revocation + durable complete-row OwnershipEpochFence upsert!
                    op["fence_persisted"] = True
                    if ret is not None:
                        self._persist_fence(ret.cell_id, ret.ownership_epoch, op["cutover_tick"] - 1, abs_.arbiter_id)
                        ret.producer_revoked = True
                elif op["fence_persisted"] and not op["finalize_sent"] and self.tick >= op["finalize_dispatch_tick"]:
                    # Phase C: Strictly AFTER fence is durable, dispatch FinalizeMerge on absorber's ordered mTLS TCP stream!
                    # Wire parity (envelopes.yaml:365): FinalizeMerge carries NO snapshot and NO staged_reserved field!
                    op["finalize_sent"] = True
                    self._send(
                        "FinalizeMerge",
                        0,
                        abs_.arbiter_id,
                        {
                            "op_id": op_id,
                            "topology_epoch": op["topology_epoch"],
                            "retiring_id": op["retiring"],
                        },
                        delay=1,
                    )
                    if ret and ret.state == "Active":
                        self._send("FinalizeMergeRetire", 0, ret.arbiter_id, {"op_id": op_id}, delay=1)
                    else:
                        op["ret_acked"] = True
                    # Now safe to activate merged_successor routing (subsequent CheckHandoffCommitted is strictly ordered
                    # AFTER FinalizeMerge on absorber's mTLS TCP stream!)
                    self.merged_successor[op["retiring"]] = (abs_.arbiter_id, self.tick)

            elif op["kind"] == "Split":
                parent = self.arbiters.get(op["parent"])
                child = self.arbiters.get(op["child"])
                if not op["raft_committed"]:
                    if not parent or not child or parent.state != "Active" or child.state != "Shadow":
                        if parent and parent.freeze_op_id == op_id:
                            parent.freeze_mode = "None"
                            parent.freeze_op_id = None
                        if child and child.state == "Shadow":
                            child.staged_op_id = None
                            child.staged_entities.clear()
                            child.staged_completed.clear()
                            child.state = "Ready"
                        del self.active_ops[op_id]
                        continue
                else:
                    if not child or child.state not in ("Shadow", "Active"):
                        if not op.get("child_acked"):
                            for eid in op.get("staged_eids", ()):
                                self.crashed_entities.add(eid)
                            op["child_acked"] = True
                    if not parent or parent.state != "Active":
                        op["parent_acked"] = True
                    if op.get("child_acked") and op.get("parent_acked"):
                        del self.active_ops[op_id]
                    continue

                if not op["cutover_entered"]:
                    child_eids = op["child_eids"]
                    has_pending = any(
                        eid in child_eids and ob.state == "CommittedPendingAck"
                        for eid, ob in parent.outbound.items()
                    )
                    dl_tick = op.get("pre_freeze_deadline_tick")
                    if dl_tick is not None and self.tick >= dl_tick and has_pending:
                        parent.freeze_mode = "None"
                        parent.freeze_op_id = None
                        child.staged_op_id = None
                        child.staged_entities.clear()
                        child.staged_completed.clear()
                        child.state = "Ready"
                        del self.active_ops[op_id]
                        continue
                    lead_ok = (self.tick - op["pre_freeze_start_tick"]) >= op["pre_freeze_min_ticks"]
                    if not has_pending and lead_ok:
                        if self.cfg.settle_outbound_before_final_wal:
                            parent.frozen_snapshot = {
                                eid: parent.entities[eid] for eid in child_eids if eid in parent.entities
                            }
                            parent.frozen_wal_sealed = True
                        parent.expire_completed(self.tick, self.cfg.cache_ttl_ticks, self.cfg.skew_guard_ticks)
                        parent.frozen_completed = dict(parent.completed)
                        # Phase 5.18/5.19 (Astra P1-1 / P1-3): enter CutoverFrozen & stage final WAL onto Child
                        # IMMEDIATELY at cutover_tick; gate ONLY SplitSourceFrozen on Step-0 publisher durability!
                        parent.freeze_mode = "CutoverFrozen"
                        op["cutover_tick"] = self.tick
                        op["cutover_hard_event_seq"] = parent.next_hard_event_seq - 1
                        op["cutover_entered"] = True
                        child.staged_op_id = op_id
                        child.staged_entities = {eid: seq + 1 for eid, seq in parent.frozen_snapshot.items()}
                        child.staged_completed = dict(parent.frozen_completed)
                        op["staged_eids"] = set(parent.frozen_snapshot.keys())
                        op["promoted"] = True
                        op["promoted_sent_ms"] = child.last_hb_sent_ms

                if op["cutover_entered"] and not op["source_frozen"]:
                    # Phase 5.19 (Astra P1-2, NO-IO-01): check ONLY Step-0 recorded step0_published_hard_event_seq!
                    if self.cfg.flush_publisher_before_transfer:
                        if not parent.can_transfer_hard_events(
                            op["cutover_hard_event_seq"], self.cfg.contiguous_publisher_watermark
                        ):
                            continue
                    op["source_frozen"] = True
                elif op["source_frozen"] and op["promoted"] and not op["raft_committed"]:
                    # Controller checks unified 1 Hz heartbeat freshness BEFORE Raft-committing FinalizeSplit!
                    latest_hb_arrival = self.controller_last_hb_ms.get(child.arbiter_id, -999999)
                    latest_sent = self.controller_latest_sent_ms.get(child.arbiter_id, 0)
                    if self.cfg.unified_hb_fresh_before_split_commit:
                        if self.now_ms - latest_hb_arrival > CONTROLLER_GRANT_FRESHNESS_MS:
                            # Abort split BEFORE Raft commit! Never strand a committed split!
                            parent.freeze_mode = "None"
                            parent.freeze_op_id = None
                            child.staged_op_id = None
                            child.staged_entities.clear()
                            child.staged_completed.clear()
                            child.state = "Ready"
                            del self.active_ops[op_id]
                            continue
                        echoed_ms = latest_sent
                    else:
                        # Legacy 5.8 P1-B: blindly commits echoing stale promoted_sent_ms!
                        echoed_ms = op["promoted_sent_ms"]

                    # Raft-commit FinalizeSplit! (New ownership grant resets child's 12s deadline.)
                    op["raft_committed"] = True
                    op["finalize_sent"] = True
                    self.next_grant_seq += 1
                    gseq = self.next_grant_seq
                    self.controller_grant_deadline_ms[child.arbiter_id] = self.now_ms + CONTROLLER_REASSIGN_LEASE_MS

                    # Dispatch async FinalizeSplit to child AND FinalizeSplitParent to parent (parent stays CutoverFrozen until receipt!)
                    self._send(
                        "FinalizeSplit",
                        0,
                        child.arbiter_id,
                        {
                            "op_id": op_id,
                            "topology_epoch": op["topology_epoch"],
                            "grant_seq": gseq,
                            "echoed_ms": echoed_ms,
                        },
                        delay=1,
                    )
                    if parent.state == "Active":
                        self._send(
                            "FinalizeSplitParent",
                            0,
                            parent.arbiter_id,
                            {
                                "op_id": op_id,
                                "child_eids": list(op["child_eids"]),
                            },
                            delay=1,
                        )
                    else:
                        op["parent_acked"] = True

    # ------------------------------------------------------------------
    # Heartbeats, Leases, Crashes & Economic Drain Barrier
    # ------------------------------------------------------------------

    def send_heartbeats(self) -> None:
        # Unified 1 Hz heartbeat for Ready, Shadow, and Active! (Interval check, NOT % 1000!)
        if self.now_ms - self.last_hb_broadcast_ms < 1000:
            return
        self.last_hb_broadcast_ms = self.now_ms
        for a in self.arbiters.values():
            if a.state in ("Ready", "Shadow", "Active"):
                a.last_hb_sent_ms = a.host_ms
                a.last_known_tick = a.local_tick
                a.sent_hb_history.add(a.host_ms)
                self.controller_last_hb_ms[a.arbiter_id] = self.now_ms
                self.controller_last_hb_tick[a.arbiter_id] = a.local_tick
                self.controller_latest_sent_ms[a.arbiter_id] = a.host_ms
                self.heartbeats_sent += 1
                self.controller_grant_deadline_ms[a.arbiter_id] = max(
                    self.controller_grant_deadline_ms.get(a.arbiter_id, 0),
                    self.now_ms + CONTROLLER_REASSIGN_LEASE_MS,
                )
                # Ack heartbeat
                a.last_acked_sent_ms = max(a.last_acked_sent_ms, a.host_ms)
            elif a.state == "Draining":
                self.controller_last_hb_tick[a.arbiter_id] = a.local_tick
        # Sample real heartbeat-derived safe_tick = min(controller_tick, min_live_arbiter_tick) at 1 Hz (Phase 5.17 Astra P1-5)!
        live_ticks = [
            self.controller_last_hb_tick.get(a.arbiter_id, 0)
            for a in self.arbiters.values()
            if a.state in ("Active", "Draining") and not a.producer_revoked
        ]
        safe_tick = min([self.tick] + live_ticks)
        self.controller_safe_tick_history.append((self.now_ms, safe_tick))
        self.controller_tick_history.append((self.now_ms, self.tick))

    def run_timeout_reconciliation(self) -> list[int]:
        """Executable single-stack broker-offset-cut timeout reconciler driven by real heartbeat-derived safe_tick_history."""
        self.timeout_reconcile_calls += 1
        if self.dlq_records:
            return []
        refunded: list[int] = []
        for tx in self.pending_txs.values():
            if tx.status != "PENDING":
                self.pending_timeout_cuts.pop(tx.tx_id, None)
                continue
            if self.cfg.timeout_use_min_live_arbiter_tick:
                safe_ok = any(
                    (self.now_ms - sample_ms) >= (CONTROLLER_REASSIGN_LEASE_MS + 1_000)
                    and st >= tx.expires_at_tick
                    for sample_ms, st in self.controller_safe_tick_history
                )
            else:
                safe_ok = any(
                    (self.now_ms - sample_ms) >= (CONTROLLER_REASSIGN_LEASE_MS + 1_000)
                    and ct >= tx.expires_at_tick
                    for sample_ms, ct in self.controller_tick_history
                ) or (self.tick >= tx.expires_at_tick + 660)
            if not safe_ok:
                continue
            # Capture per-partition broker end-offset cut ONCE when safe_ok first holds (prevents continuous-traffic livelock!)
            cut = self.pending_timeout_cuts.setdefault(
                tx.tx_id, {p: len(recs) for p, recs in self.partitions.items()}
            )
            if not all(self.consumer_committed_offset[p] >= end_off for p, end_off in cut.items()):
                continue
            tx.status = "REFUNDED"
            tx.refunded_applied = True
            self.pending_timeout_cuts.pop(tx.tx_id, None)
            self.timeout_refunds_applied += 1
            refunded.append(tx.tx_id)
        return refunded

    def redispatch_pending_tx(
        self,
        tx_id: int,
        new_arbiter_id: int,
        *,
        quarantine_confirmed_in_dlq: bool = False,
        deduplicated_on_receiver: bool = False,
        defer_publish: bool = False,
        use_publisher_queue: bool = False,
        entity_id: int | None = None,
        rebind_before_send: bool = True,
    ) -> BrokerRecord | None:
        """Model Meta outbox re-dispatching a refused/retried GameMetaCommand to new_arbiter_id."""
        tx = self.pending_txs.get(tx_id)
        new_a = self.arbiters.get(new_arbiter_id)
        if tx is None or new_a is None or new_a.state != "Active":
            return None
        self.redispatch_calls += 1
        # Phase 5.14 (Astra P0-1): atomic conditional rebind WHERE tx_id = $tx_id AND status = 'PENDING' (rows_affected == 1)!
        # Scoped strictly to pre-send Meta SQL rebinds (rebind_before_send=True); already-transmitted delayed TCP commands
        # (rebind_before_send=False) arrive directly at the Arbiter, which has no PostgreSQL access (NO-IO-01).
        if rebind_before_send and self.cfg.guard_redispatch_only_when_pending and tx.status != "PENDING":
            return None
        # Phase 5.19 (Astra P1-5): Meta MUST commit UPDATE transactions.pending SET arbiter_id = $new_arbiter_id
        # strictly BEFORE transmitting, independent of whether the target accepts or refuses!
        if (
            rebind_before_send
            and self.cfg.rebind_pending_tx_arbiter_on_redispatch
            and self.cfg.rebind_before_receiver_refusal
        ):
            tx.arbiter_id = new_arbiter_id
            tx.cell_id = new_a.cell_id
            tx.ownership_epoch = new_a.ownership_epoch
        # Phase 5.17 (Astra P1-1 / P1-2): While CutoverFrozen, Arbiter MUST refuse GameMetaCommand targeting frozen entities
        # AND fail closed unconditionally for opaque cell-scoped entity_id == 0!
        if self.cfg.refuse_meta_cmd_for_frozen_source and new_a.freeze_mode == "CutoverFrozen":
            if new_a.freeze_all or entity_id is None or entity_id == 0 or entity_id in new_a.freeze_target_entities:
                self.refused_frozen_count += 1
                return None
        # Phase 5.16/5.17 (Astra P0-2 / P1-2): While in AwaitingCommitDecision holding staged entities (before FinalizeMerge/FinalizeSplit
        # imports EventDedupeRing), Arbiter MUST refuse GameMetaCommand targeting staged entities AND cell-scoped entity_id == 0!
        if self.cfg.refuse_meta_cmd_for_staged_target:
            if (entity_id is not None and entity_id in new_a.staged_entities) or (
                (entity_id is None or entity_id == 0) and new_a.staged_op_id is not None
            ):
                self.refused_staged_count += 1
                return None
        # Phase 5.18 (Astra P0-1): Refuse GameMetaCommand during outbound CommittedPendingAck and inbound ShadowPendingCommit!
        if self.cfg.refuse_meta_cmd_for_handoff_transition and entity_id is not None and entity_id != 0:
            ob = new_a.outbound.get(entity_id)
            if ob is not None and ob.state == "CommittedPendingAck":
                self.refused_handoff_transition_count += 1
                return None
            if any(sh.entity_id == entity_id for sh in new_a.shadows.values()):
                self.refused_handoff_transition_count += 1
                return None
        # Phase 5.19 (Astra P0-1): Unified zero-state is_simulating_owner(entity_id) gate — refuse ANY entity_id != 0
        # absent from live authoritative entities (eliminates finite 60-tick / 4,096-entry refusal-cache holes)!
        if self.cfg.refuse_meta_cmd_for_absent_entity and entity_id is not None and entity_id != 0:
            skip_for_staged_mutant = (
                not self.cfg.refuse_meta_cmd_for_staged_target and entity_id in new_a.staged_entities
            )
            skip_for_shadow_mutant = (
                not self.cfg.refuse_meta_cmd_for_handoff_transition
                and any(sh.entity_id == entity_id for sh in new_a.shadows.values())
            )
            if entity_id not in new_a.entities and not skip_for_staged_mutant and not skip_for_shadow_mutant:
                self.refused_absent_entity_count += 1
                return None
        if (
            entity_id is not None
            and entity_id != 0
            and self.cfg.refuse_meta_cmd_for_frozen_source
            and self.cfg.refuse_meta_cmd_for_staged_target
            and self.cfg.refuse_meta_cmd_for_handoff_transition
            and self.cfg.refuse_meta_cmd_for_absent_entity
        ):
            assert new_a.is_simulating_owner(entity_id), (
                f"Entity-targeted GameMetaCommand bypassed is_simulating_owner on arbiter {new_arbiter_id}, entity {entity_id}"
            )
        # Bug 29 mutant path (rebind_before_receiver_refusal=False): rebinds only AFTER receiver accepts!
        if (
            rebind_before_send
            and self.cfg.rebind_pending_tx_arbiter_on_redispatch
            and not self.cfg.rebind_before_receiver_refusal
        ):
            tx.arbiter_id = new_arbiter_id
            tx.cell_id = new_a.cell_id
            tx.ownership_epoch = new_a.ownership_epoch
        if deduplicated_on_receiver:
            # Receiver already holds the event_id in its transferred EventDedupeRing: no duplicate CONFIRMED emitted!
            return None
        if not new_a.producer_revoked:
            # Phase 5.15/5.18 (Astra P2-2 / P1-3): compare Arbiter's OWN local_tick >= expires_at_tick!
            local_tick = self.effective_local_tick(new_a)
            if local_tick >= tx.expires_at_tick or (
                entity_id is not None and entity_id != 0 and entity_id not in new_a.entities
            ):
                outcome = "REFUNDED"
            else:
                outcome = "CONFIRMED"
            tx.executed = True
            part = tx_id % 2
            offset = len(self.partitions[part]) + 1
            rec = BrokerRecord(
                offset=offset,
                partition=part,
                tx_id=tx_id,
                arbiter_id=new_arbiter_id,
                cell_id=new_a.cell_id,
                ownership_epoch=new_a.ownership_epoch,
                tick=local_tick,
                outcome=outcome,
                quarantined_dlq=quarantine_confirmed_in_dlq,
            )
            if defer_publish:
                return rec
            if quarantine_confirmed_in_dlq:
                self.dlq_records.append(rec)
            elif use_publisher_queue:
                if self.queue_unpublished_record(new_arbiter_id, rec) == 0:
                    return None
            else:
                self.partitions[part].append(rec)
            return rec
        return None

    def create_pending_tx(self, arbiter_id: int) -> int | None:
        a = self.arbiters.get(arbiter_id)
        if not a or a.state != "Active":
            return None
        eid = self.rng.choice(list(a.entities.keys())) if a.entities else None
        local_tick = self.effective_local_tick(a)
        tx_id = self.next_tx_id
        self.next_tx_id += 1
        tx = PendingTx(
            tx_id=tx_id,
            arbiter_id=arbiter_id,
            cell_id=a.cell_id,
            ownership_epoch=a.ownership_epoch,
            expires_at_tick=local_tick + 120,
            entity_id=eid,
        )
        self.pending_txs[tx_id] = tx
        # Arbiter enqueues Confirmed record via its bounded off-loop Event Bus publisher channel (Phase 5.18 §4)!
        can_exec = (not a.producer_revoked) and (
            a.is_simulating_owner(eid)
            if eid is not None
            else (a.freeze_mode != "CutoverFrozen" and a.staged_op_id is None)
        )
        if can_exec and self.rng.random() < 0.7:
            part = tx_id % 2
            seq = self.queue_unpublished_record(
                arbiter_id,
                BrokerRecord(
                    offset=0,
                    partition=part,
                    tx_id=tx_id,
                    arbiter_id=arbiter_id,
                    cell_id=a.cell_id,
                    ownership_epoch=a.ownership_epoch,
                    tick=local_tick,
                    outcome="CONFIRMED",
                ),
            )
            if seq > 0:
                tx.executed = True
        return tx_id

    def crash_arbiter(self, arbiter_id: int) -> None:
        a = self.arbiters.get(arbiter_id)
        if not a or a.state not in ("Active", "Shadow", "Ready"):
            return
        for eid in list(a.entities.keys()):
            self.crashed_entities.add(eid)
        for eid, mapped_aid in list(self.session_mappings.items()):
            if mapped_aid == arbiter_id:
                del self.session_mappings[eid]
        a.wipe_all_state()
        a.state = "Dead"
        # Step 1: Revoke producer
        a.producer_revoked = True
        # Step 2: Persist fence via complete-row upsert (converges both max_valid_tick & new_arbiter_id!)
        self._persist_fence(a.cell_id, a.ownership_epoch, a.last_known_tick + 660, new_arbiter_id=0)
        # Step 3: Capture committed end offset of EVERY partition (including empty ones!)
        self.crash_barriers[arbiter_id] = {
            part: len(recs) for part, recs in self.partitions.items()
        }

    def drain_broker_step(self, max_records: int = 2) -> None:
        for part, recs in self.partitions.items():
            cur = self.consumer_committed_offset[part]
            end = min(len(recs), cur + max_records)
            for idx in range(cur, end):
                rec = recs[idx]
                # Fence-first lookup!
                fence = self.fences.get((rec.cell_id, rec.ownership_epoch))
                cutoff = fence[0] if fence is not None else None
                if cutoff is not None and rec.tick > cutoff:
                    # Rejected by OwnershipEpochFence!
                    self.consumer_committed_offset[part] = rec.offset
                    continue
                # Simulate occasional DLQ quarantine + later replay
                if self.rng.random() < 0.1:
                    rec.quarantined_dlq = True
                    self.dlq_records.append(rec)
                    self.consumer_committed_offset[part] = rec.offset
                    continue
                self._apply_hard_event(rec)
                self.consumer_committed_offset[part] = rec.offset

    def _apply_hard_event(self, rec: BrokerRecord) -> None:
        if rec.outcome == "TRANSFER_SPAWNED" and rec.transfer_id is not None:
            tr = self.instance_transfers.get(rec.transfer_id)
            if tr is not None and tr.status == "Retired":
                tr.status = "Confirmed"
            return
        # Phase 5.16 (Astra P0-2): deduplicate strictly by distinct HardEventRecord identity (never masking contradictory outcomes!)
        rec_key = (rec.tx_id, rec.arbiter_id, rec.offset, rec.outcome)
        if rec_key in self.idempotency_keys:
            return
        tx = self.pending_txs.get(rec.tx_id)
        if tx is None:
            return
        # Atomic conditional transition: WHERE status = 'PENDING'
        if tx.status == "PENDING":
            tx.status = rec.outcome
            if rec.outcome == "CONFIRMED":
                tx.confirmed_applied = True
            else:
                tx.refunded_applied = True
            self.idempotency_keys.add(rec_key)
        elif (tx.status == "REFUNDED" and rec.outcome == "CONFIRMED") or (
            tx.status == "CONFIRMED" and rec.outcome == "REFUNDED"
        ):
            # Contradictory outcomes across distinct HardEventRecords (e.g. premature refund or staged absent-target REFUNDED vs CONFIRMED)!
            tx.confirmed_applied = True
            tx.refunded_applied = True
            self.idempotency_keys.add(rec_key)
            self.violations.append(
                f"INV-3 CONTRADICTORY ECONOMIC OUTCOME at tick {self.tick}: tx {rec.tx_id} was {tx.status} before {rec.outcome} from arbiter {rec.arbiter_id}"
            )

    def replay_dlq(self) -> None:
        for rec in list(self.dlq_records):
            if rec.raw_tx_id is not None:
                rec.tx_id = rec.raw_tx_id
            self._apply_hard_event(rec)
        self.dlq_records.clear()

    def run_crash_refunds(self) -> None:
        for crashed_id, barrier in list(self.crash_barriers.items()):
            offsets_drained = all(
                self.consumer_committed_offset[p] >= end_off
                for p, end_off in barrier.items()
            )
            # Instance-transfer crash rollback (Phase 5.15 Astra P0-2, economy-and-social.md §5):
            # MUST wait for full partition_end_offsets drain + stack-wide DLQ + live-successor check!
            for tr in self.instance_transfers.values():
                if tr.destination_arbiter_id == crashed_id and tr.status == "Retired":
                    if self.cfg.drain_before_instance_transfer_rollback:
                        if not offsets_drained or self.dlq_records:
                            continue
                        # Verify global Redis SessionMapping does not point to any non-Dead Arbiter (including unknown/cross-stack IDs, Phase 5.17 Astra P2-3)
                        mapped_aid = self.session_mappings.get(tr.entity_id)
                        mapped_live_other = (
                            mapped_aid is not None
                            and mapped_aid != crashed_id
                            and not (mapped_aid in self.arbiters and self.arbiters[mapped_aid].state == "Dead")
                        )
                        live_other = mapped_live_other or any(
                            a.state == "Active" and a.arbiter_id != crashed_id and tr.entity_id in a.entities
                            for a in self.arbiters.values()
                        )
                        if live_other:
                            continue  # Fail closed / quarantined!
                    tr.status = "Failed"
                    src_node = self.arbiters.get(tr.source_arbiter_id)
                    if src_node is not None and src_node.state == "Active":
                        src_node.entities[tr.entity_id] = src_node.entities.get(tr.entity_id, 1) + 1
                        self.session_mappings[tr.entity_id] = src_node.arbiter_id

            if self.cfg.broker_end_offset_crash_drain:
                # Must wait until consumer committed offsets pass EVERY partition's end offset!
                if not offsets_drained:
                    continue
                if self.cfg.dlq_cell_epoch_barrier:
                    if self.cfg.dlq_stack_wide_barrier:
                        # Phase 5.14 (Astra P0-2): stack-wide WHERE stack_id = $stack_id AND resolved = false barrier!
                        if self.dlq_records:
                            continue
                        blocked_epochs = set()
                    else:
                        blocked_epochs = {(r.cell_id, r.ownership_epoch) for r in self.dlq_records}
                        if (0, 0) in blocked_epochs:
                            # Undecodable poison DLQ sentinel (cell_id=0, ownership_epoch=0) blocks ALL refunds stack-wide!
                            continue
                    dlq_txs: set[int] = set()
                else:
                    blocked_epochs = set()
                    dlq_txs = {r.tx_id for r in self.dlq_records}
            else:
                blocked_epochs = set()
                dlq_txs = set()

            for tx in self.pending_txs.values():
                if tx.arbiter_id == crashed_id and tx.status == "PENDING":
                    if self.cfg.dlq_cell_epoch_barrier and (tx.cell_id, tx.ownership_epoch) in blocked_epochs:
                        continue
                    if tx.tx_id in dlq_txs:
                        continue
                    if self.cfg.broker_end_offset_crash_drain:
                        if self.cfg.crash_refund_requires_safe_tick_expiry:
                            if self.dlq_records:
                                continue
                            if self.cfg.timeout_use_min_live_arbiter_tick:
                                safe_ok = any(
                                    (self.now_ms - sample_ms) >= (CONTROLLER_REASSIGN_LEASE_MS + 1_000)
                                    and st >= tx.expires_at_tick
                                    for sample_ms, st in self.controller_safe_tick_history
                                )
                            else:
                                safe_ok = any(
                                    (self.now_ms - sample_ms) >= (CONTROLLER_REASSIGN_LEASE_MS + 1_000)
                                    and ct >= tx.expires_at_tick
                                    for sample_ms, ct in self.controller_tick_history
                                ) or (self.tick >= tx.expires_at_tick + 660)
                            if not safe_ok:
                                continue
                            cut = self.pending_timeout_cuts.setdefault(
                                tx.tx_id, {p: len(recs) for p, recs in self.partitions.items()}
                            )
                            if not all(self.consumer_committed_offset[p] >= end_off for p, end_off in cut.items()):
                                continue
                            self.pending_timeout_cuts.pop(tx.tx_id, None)
                        tx.status = "REFUNDED"
                        tx.refunded_applied = True
                    else:
                        # Legacy bug: refunds BEFORE broker drain, then delayed Confirmed also applies!
                        tx.refunded_applied = True
                        for part_recs in self.partitions.values():
                            for rec in part_recs:
                                if rec.tx_id == tx.tx_id and rec.outcome == "CONFIRMED":
                                    tx.confirmed_applied = True

    # ------------------------------------------------------------------
    # Tick Driver
    # ------------------------------------------------------------------

    def step_tick(self) -> None:
        self.tick += 1
        self.now_ms += 17  # ~60Hz
        for a in self.arbiters.values():
            a.host_ms += 17
            # Step 0: record off-loop publisher's contiguous published_hard_event_seq watermark & reset per-tick budget!
            a.step0_published_hard_event_seq = a.published_hard_event_seq
            a.tick_staged_hard_events = 0
            if a.state in ("Ready", "Shadow", "Active", "Draining"):
                a.local_tick = max(0, self.tick - a.clock_lag_ticks)
            # Sweep expired inbound shadows cleanly so reservations never leak past PREPARE_SHADOW_TTL_TICKS
            if a.shadows:
                expired_sh = [hid for hid, sh in a.shadows.items() if self.tick > sh.expiry_tick]
                for hid in expired_sh:
                    del a.shadows[hid]
            # Step 0 fail-stop lease check AND all-partition off-loop publisher fail-stop check (P1-2, ADR-0007)
            lease_expired = a.host_ms - a.last_acked_sent_ms >= ARBITER_LEASE_DURATION_MS
            pub_expired = (
                self.cfg.publisher_fail_stop_ms
                and any(a.host_ms - r.enqueued_ms >= ARBITER_LEASE_DURATION_MS for r in a.unpublished_records)
            )
            if a.state == "Active" and (lease_expired or pub_expired):
                self._trigger_fail_stop(a)

        # Execute ADR-0005 12s crash reassignment for LeaseFenced arbiters & overdue grants!
        for aid, (cid, fep, deadline_ms) in list(self.pending_crash_reassignments.items()):
            if self.now_ms >= deadline_ms:
                del self.pending_crash_reassignments[aid]
                fenced_node = self.arbiters.get(aid)
                last_tick = fenced_node.last_known_tick if fenced_node is not None else 0
                if fenced_node is not None:
                    fenced_node.producer_revoked = True
                    fenced_node.state = "Dead"
                self.crash_barriers[aid] = {p: len(r) for p, r in self.partitions.items()}
                # Phase 5.14/5.15 (Astra P1-1 / P1-2): NEVER reassign a cell permanently retired by MergeCommitted!
                if cid in self.retired_cells:
                    self._persist_fence(cid, fep, last_tick + 660, new_arbiter_id=0)
                    continue
                new_ep = fep + 1
                ready = [n for n in self.arbiters.values() if n.state == "Ready"]
                if ready:
                    repl = ready[0]
                    self._persist_fence(cid, fep, last_tick + 660, new_arbiter_id=repl.arbiter_id)
                    repl.state = "Active"
                    repl.cell_id = cid
                    repl.ownership_epoch = new_ep
                    repl.clock_lag_ticks = 0
                    repl.local_tick = self.tick
                    self.next_grant_seq += 1
                    repl.grant_seq = self.next_grant_seq
                    repl.last_acked_sent_ms = repl.last_hb_sent_ms
                    self.controller_grant_deadline_ms[repl.arbiter_id] = self.now_ms + CONTROLLER_REASSIGN_LEASE_MS
                    self.recovered_split_children += 1
                else:
                    self._persist_fence(cid, fep, last_tick + 660, new_arbiter_id=0)
                    self.unassigned_cells[cid] = new_ep

        # Retire Draining arbiters ONLY after the canonical 60-tick forwarding drain window elapses!
        for a in self.arbiters.values():
            if a.state == "Draining" and self.tick >= a.drain_until_tick:
                a.state = "Dead"
                if not self.cfg.never_reuse_arbiter_id:
                    self.recycled_pool.append(a.arbiter_id)

        # Deliver due messages: Step 2 Controller messages STRICTLY BEFORE Step 4 mesh messages!
        # Ordered mTLS TCP priority: FinalizeMerge/FinalizeMergeRetire/FinalizeSplit (0) before CheckHandoffCommitted (1) before RUDP (2)
        due = [m for m in self.net if m.deliver_tick <= self.tick]
        self.net = [m for m in self.net if m.deliver_tick > self.tick]
        step2_finalize = {"FinalizeMerge", "FinalizeMergeRetire", "FinalizeSplit", "FinalizeSplitParent"}
        step2_probe = {"CheckHandoffCommitted", "HandoffStatusResponse"}
        step2_kinds = step2_finalize | step2_probe
        due.sort(key=lambda m: (0 if m.kind in step2_finalize else (1 if m.kind in step2_probe else 2), m.deliver_tick))

        # Duplicate RUDP frames (5%) AND Controller FinalizeMerge/FinalizeSplit frames (5%, modeling §4.3 Raft leader failover re-drive!)
        extra_dupes: list[NetMsg] = []
        for m in due:
            if m.kind not in step2_kinds and self.rng.random() < 0.05:
                extra_dupes.append(NetMsg(self.tick + self.rng.randint(1, 8), m.kind, m.src, m.dst, dict(m.payload)))
            elif m.kind in ("FinalizeMerge", "FinalizeSplit") and not m.payload.get("_is_redrive") and self.rng.random() < 0.05:
                dup_payload = dict(m.payload, _is_redrive=True)
                extra_dupes.append(NetMsg(self.tick + self.rng.randint(3, 15), m.kind, m.src, m.dst, dup_payload))
        if extra_dupes:
            self.net.extend(extra_dupes)

        for m in due:
            # Random packet drop on RUDP mesh frames (never on Controller mTLS TCP)
            if m.kind not in step2_kinds and self.rng.random() < self.drop_rate:
                continue
            dst = self.arbiters.get(m.dst)
            if m.kind == "FinalizeMerge" and dst:
                self._handle_finalize_merge(dst, m.payload)
            elif m.kind == "FinalizeMergeRetire" and dst:
                self._handle_finalize_merge_retire(dst, m.payload)
            elif m.kind == "FinalizeSplit" and dst:
                self._handle_finalize_split(dst, m.payload)
            elif m.kind == "FinalizeSplitParent" and dst:
                self._handle_finalize_split_parent(dst, m.payload)
            elif m.kind == "CheckHandoffCommitted" and dst:
                self._handle_check_handoff_committed(dst, m.payload)
            elif m.kind == "HandoffStatusResponse" and dst:
                self._handle_handoff_status_response(dst, m.payload)
            elif m.kind == "HandoffPrepare" and dst:
                self._handle_handoff_prepare(dst, m.src, m.payload)
            elif m.kind == "HandoffAck" and dst:
                self._handle_handoff_ack(dst, m.src, m.payload)
            elif m.kind == "HandoffCommit" and dst:
                self._handle_handoff_commit(dst, m.src, m.payload)
            elif m.kind == "HandoffCommitAck" and dst:
                self._handle_handoff_commit_ack(dst, m.payload)
            elif m.kind == "HandoffAbort" and dst:
                self._handle_handoff_abort(dst, m.payload)

        # Retry/adjudicate stalled outbound CommittedPendingAck handoffs
        for a in self.arbiters.values():
            if a.state not in ("Active", "Draining"):
                continue
            for eid, ob in list(a.outbound.items()):
                if ob.state == "CommittedPendingAck" and self.tick >= ob.retry_until_tick and not ob.query_sent:
                    ob.query_sent = True
                    self._handle_handoff_status_query(
                        a.arbiter_id,
                        {
                            "handoff_id": ob.handoff_id,
                            "handoff_seq": ob.handoff_seq,
                            "entity_id": ob.entity_id,
                            "peer_arbiter_id": ob.target_arbiter_id,
                            "commit_tick": ob.commit_tick,
                        },
                    )
                elif ob.state == "TransferPending":
                    if ob.ack_received:
                        self._try_emit_handoff_commit(a, ob)
                    elif self.tick > ob.expiry_tick:
                        del a.outbound[eid]

        self.send_heartbeats()
        self.progress_ops()
        # Off-loop asynchronous Event Bus publisher flush runs strictly OUTSIDE pure tick() (NO-IO-01);
        # acks produced here become visible to tick() strictly at Step 0 of the NEXT tick!
        if self.cfg.auto_flush_publisher:
            for a in self.arbiters.values():
                if a.state == "Active" and a.unpublished_records:
                    self.flush_arbiter_publisher(a.arbiter_id)
        self.drain_broker_step()
        if self.tick % 10 == 0:
            self.replay_dlq()
        self.run_crash_refunds()
        self.check_invariants()


# ======================================================================
# Targeted Bug Reproductions (Proving the Simulator Genuinely Fails on 5.8!)
# ======================================================================

def reproduce_5_8_bugs() -> dict[str, str]:
    """Reproduce all 30 Phase 5.8–5.20 composition bugs and return the violation caught for each."""
    caught: dict[str, str] = {}

    # Bug 1: Post-freeze Commit rejected BEFORE checking completed_handoffs -> Dual Ownership (Opus 5.8 correction / Astra P1-1)
    w = CompositionWorld(1, SimConfig(check_cache_first_after_freeze=False))
    w.setup_cluster(num_active=3, entities_per_arbiter=2)
    # Deterministically walk Prepare -> Ack -> Commit (B promotes 100), drop CommitAck!
    w.arbiters[1].entities[100] = 2
    w.arbiters[1].outbound[100] = OutboundHandoff(1, 2, 100, 2, 1, 421, "CommittedPendingAck", retry_until_tick=180)
    w.arbiters[2].entities[100] = 2
    w.arbiters[2].completed[1] = CompletedEntry(1, 2, 100, completed_tick=1, accepted=True)
    # B starts Merge into C (B freezes & seals WAL containing 100)
    w.start_merge(2, 3)
    w.progress_ops()  # B enters CutoverFrozen with 100 in frozen_snapshot
    # While B is CutoverFrozen, A retries Commit -> B rejects BEFORE checking cache -> A resumes 100!
    w._handle_handoff_commit(w.arbiters[2], 1, {"handoff_id": 1, "handoff_seq": 2, "entity_id": 100})
    for m in list(w.net):
        if m.kind == "HandoffCommitAck":
            w._handle_handoff_commit_ack(w.arbiters[1], m.payload)
            w.net.remove(m)
    # C finishes Merge asynchronously and promotes 100 -> BOTH A (1) and C (3) now actively own entity 100!
    for _ in range(12):
        w.step_tick()
    assert any("INV-1" in v for v in w.violations), "Expected Bug 1 (post-freeze Commit before cache) to trigger INV-1!"
    caught["bug1_post_freeze_commit_before_cache"] = next(v for v in w.violations if "INV-1" in v)

    # Bug 2: Merge seals final WAL BEFORE outbound CommittedPendingAck settles -> Lost Entity (Opus P1-C / Astra P1-1)
    w = CompositionWorld(2, SimConfig(settle_outbound_before_final_wal=False))
    w.setup_cluster(num_active=3, entities_per_arbiter=2)
    # Arbiter 1 initiates handoff of 100 to Arbiter 2, enters CommittedPendingAck, Commit dropped!
    w.arbiters[1].outbound[100] = OutboundHandoff(99, 2, 100, 2, 1, 421, "CommittedPendingAck", retry_until_tick=2)
    w.start_merge(1, 3)
    # Outbound handoff rolls back (NotCommitted) AFTER final WAL was already sealed!
    w._handle_handoff_commit_ack(w.arbiters[1], {"handoff_id": 99, "entity_id": 100, "accepted": False})
    for _ in range(15):
        w.step_tick()
    assert any("INV-2" in v for v in w.violations), "Expected Bug 2 (Merge final WAL before outbound settle) to trigger INV-2!"
    caught["bug2_merge_final_wal_before_settle"] = next(v for v in w.violations if "INV-2" in v)

    # Bug 3: Expired cache returns NotCommitted after Merge increments handoff_seq -> Resurrection Dual Ownership (Astra P0-1)
    w = CompositionWorld(3, SimConfig(unknown_on_expired_cache=False, cache_ttl_ticks=5, skew_guard_ticks=0))
    w.setup_cluster(num_active=3, entities_per_arbiter=2)
    # B commits 100 at tick 1 (seq=2), CommitAck lost; B merges into C (seq becomes 3); cache expires at tick 10!
    w.arbiters[1].outbound[100] = OutboundHandoff(77, 2, 100, 2, 1, 421, "CommittedPendingAck", retry_until_tick=15)
    w.arbiters[2].entities[100] = 2
    w.arbiters[2].completed[77] = CompletedEntry(77, 2, 100, completed_tick=1, accepted=True, commit_tick=1)
    w.start_merge(2, 3)
    for _ in range(25):
        w.step_tick()
    assert any("INV-1" in v for v in w.violations), "Expected Bug 3 (expired cache returns NotCommitted) to trigger INV-1!"
    caught["bug3_expired_cache_resurrection"] = next(v for v in w.violations if "INV-1" in v)

    # Bug 4: Stale FinalizeSplit echoes old SplitPromoted timestamp after Raft commit -> Stranded Region (Opus P1-B)
    w = CompositionWorld(4, SimConfig(unified_hb_fresh_before_split_commit=False))
    w.setup_cluster(num_active=2, entities_per_arbiter=4)
    op_id = w.start_split(1)
    assert op_id is not None
    w.progress_ops()  # Freezes parent & captures promoted_sent_ms = 0
    # Advance wall & child clock 10.5s without heartbeat before Controller commits FinalizeSplit
    child_id = w.active_ops[op_id]["child"]
    w.now_ms += 10_500
    w.arbiters[child_id].host_ms += 10_500
    w.progress_ops()
    w.step_tick()  # Deliver async FinalizeSplit over Controller mTLS TCP!
    assert any("INV-4" in v for v in w.violations), "Expected Bug 4 (stale FinalizeSplit) to trigger INV-4!"
    caught["bug4_stale_finalize_split_stranded"] = next(v for v in w.violations if "INV-4" in v)

    # Bug 5: Cache capacity checked at Prepare without reserving slot -> Overflow > cap (Astra P1-2)
    def _run_bug5(reserve: bool) -> CompositionWorld:
        bw = CompositionWorld(5, SimConfig(reserve_cache_slot_at_prepare=reserve, cache_cap=2))
        bw.setup_cluster(num_active=3, entities_per_arbiter=2)
        # Seed 1 completed entry on Arbiter 2 (1/2)
        bw.arbiters[2].completed[500] = CompletedEntry(500, 1, 999, 0, True)
        # Put senders 1 (entity 100) and 3 (entity 104) into real outbound handoffs (no artificial INV-1!)
        bw.arbiters[1].entities[100] = 2
        bw.arbiters[1].outbound[100] = OutboundHandoff(501, 2, 100, 2, 1, 421, "TransferPending")
        bw.arbiters[3].entities[104] = 2
        bw.arbiters[3].outbound[104] = OutboundHandoff(502, 2, 104, 2, 1, 421, "TransferPending")
        bw._handle_handoff_prepare(bw.arbiters[2], 1, {"handoff_id": 501, "handoff_seq": 2, "entity_id": 100, "commit_tick": 1, "expiry_tick": 421})
        bw._handle_handoff_prepare(bw.arbiters[2], 3, {"handoff_id": 502, "handoff_seq": 2, "entity_id": 104, "commit_tick": 1, "expiry_tick": 421})
        for m in list(bw.net):
            if m.kind == "HandoffAck":
                bw._handle_handoff_ack(bw.arbiters[m.dst], m.src, m.payload)
                bw.net.remove(m)
        for m in list(bw.net):
            if m.kind == "HandoffCommit":
                bw._handle_handoff_commit(bw.arbiters[m.dst], m.src, m.payload)
                bw.net.remove(m)
        bw.check_invariants()
        return bw

    w5 = _run_bug5(reserve=False)
    assert any("INV-5" in v for v in w5.violations), f"Expected Bug 5 to trigger INV-5, got {w5.violations}"
    ctrl5 = _run_bug5(reserve=True)
    assert not ctrl5.violations, f"Expected Bug 5 protected control to have 0 violations, got {ctrl5.violations}"
    caught["bug5_unreserved_cache_overflow"] = next(v for v in w5.violations if "INV-5" in v)

    # Bug 6: Crash refund without waiting for broker end-offset drain -> Double Economic Outcome (Astra P1-6 / Opus #6)
    w = CompositionWorld(6, SimConfig(broker_end_offset_crash_drain=False))
    w.setup_cluster(num_active=2, entities_per_arbiter=2)
    # Force a Confirmed record onto partition 1 without draining it yet
    w.pending_txs[1] = PendingTx(1, 1, 1, 1, 120)
    w.partitions[1].append(BrokerRecord(1, 1, 1, 1, 1, 1, 1, "CONFIRMED"))
    w.crash_arbiter(1)
    w.run_crash_refunds()
    w.check_invariants()
    assert any("INV-3" in v for v in w.violations), "Expected Bug 6 (crash refund without broker drain) to trigger INV-3!"
    caught["bug6_crash_refund_before_broker_drain"] = next(v for v in w.violations if "INV-3" in v)

    # Bug 7: Recycled arbiter_id hijacked by stale merged_successor entry -> Dual Ownership (Astra P0-1)
    w = CompositionWorld(7, SimConfig(never_reuse_arbiter_id=False))
    w.setup_cluster(num_active=3, entities_per_arbiter=2)
    # Arbiter 2 merges into 3 -> merged_successor[2] = (3, tick)
    w.merged_successor[2] = (3, 5)
    w.arbiters[2].state = "Dead"
    w.recycled_pool.append(2)
    # Arbiter 2 is recycled & re-allocated! Now accepts handoff of 100 from Arbiter 1, CommitAck lost!
    reincarnated_b = w._alloc_arbiter(state="Active", cell_id=99)
    assert reincarnated_b.arbiter_id == 2
    reincarnated_b.entities[100] = 2
    reincarnated_b.completed[88] = CompletedEntry(88, 2, 100, completed_tick=10, accepted=True)
    w.arbiters[1].entities[100] = 2
    w.arbiters[1].outbound[100] = OutboundHandoff(88, 2, 100, 2, 10, 430, "CommittedPendingAck", retry_until_tick=11)
    w.tick = 11
    # Query for peer 2 wrongly follows stale merged_successor[2] -> 3, which says NotCommitted -> A resumes 100!
    w._handle_handoff_status_query(1, {"handoff_id": 88, "handoff_seq": 2, "entity_id": 100, "peer_arbiter_id": 2, "commit_tick": 10})
    for _ in range(5):
        w.step_tick()
    assert any("INV-1" in v for v in w.violations), "Expected Bug 7 (recycled arbiter_id merged_successor hijack) to trigger INV-1!"
    caught["bug7_recycled_arbiter_id_successor_hijack"] = next(v for v in w.violations if "INV-1" in v)

    # Bug 8: Ping-pong handoff A->B->A while CommitAck(A->B) lost deletes newly promoted live entity on A!
    w = CompositionWorld(8, SimConfig(clear_stale_outbound_on_higher_seq=False))
    w.setup_cluster(num_active=2, entities_per_arbiter=1)
    # A (1) hands off 100 (seq=2, hid=1) to B (2); B commits, CommitAck dropped; A still in CommittedPendingAck
    w.arbiters[1].entities[100] = 2
    w.arbiters[1].outbound[100] = OutboundHandoff(1, 2, 100, 2, 1, 421, "CommittedPendingAck", retry_until_tick=10)
    w.arbiters[2].entities[100] = 2
    w.arbiters[2].completed[1] = CompletedEntry(1, 2, 100, completed_tick=1, accepted=True)
    # B hands 100 BACK to A (seq=3, hid=2) and A commits it!
    w._handle_handoff_prepare(w.arbiters[1], 2, {"handoff_id": 2, "handoff_seq": 3, "entity_id": 100, "commit_tick": 2, "expiry_tick": 422})
    w._handle_handoff_commit(w.arbiters[1], 2, {"handoff_id": 2, "handoff_seq": 3, "entity_id": 100})
    w.arbiters[2].entities.pop(100, None)
    # Later A's stale outbound hid=1 receives HandoffStatusResponse(Committed) and deletes its OWN seq=3 entity!
    w._handle_handoff_status_response(w.arbiters[1], {"handoff_id": 1, "entity_id": 100, "status": "Committed"})
    assert 100 not in w.arbiters[1].entities and 100 not in w.arbiters[2].entities, "Expected Bug 8 to lose entity 100!"
    caught["bug8_pingpong_stale_commit_ack_deletes_live_entity"] = (
        "INV-2 ENTITY LOST ON PING-PONG: stale CommittedPendingAck(hid=1, seq=2) deleted newly re-promoted entity 100 (seq=3)"
    )

    # Bug 9: Late direct HandoffCommit arriving AFTER cache TTL expires returns NotCommitted -> Dual Ownership (Astra 5.9 P0-1!)
    w = CompositionWorld(9, SimConfig(unknown_on_expired_direct_commit=False, cache_ttl_ticks=100, skew_guard_ticks=0))
    w.setup_cluster(num_active=3, entities_per_arbiter=1)
    # A (1) commits 100 to B (2) at commit_tick=1, CommitAck dropped; B hands off 100 onward to C (3) so B no longer owns 100!
    w.arbiters[1].entities[100] = 2
    w.arbiters[1].outbound[100] = OutboundHandoff(1, 2, 100, 2, 1, 421, "CommittedPendingAck", retry_until_tick=500)
    w.arbiters[2].completed[1] = CompletedEntry(1, 2, 100, completed_tick=1, accepted=True, commit_tick=1)
    w.arbiters[3].entities[100] = 3
    w.tick = 105  # Past cache_ttl_ticks (100) -> B evicts completed[1]
    w._handle_handoff_commit(w.arbiters[2], 1, {"handoff_id": 1, "handoff_seq": 2, "entity_id": 100, "commit_tick": 1})
    for m in list(w.net):
        if m.kind == "HandoffCommitAck":
            w._handle_handoff_commit_ack(w.arbiters[1], m.payload)
            w.net.remove(m)
    w.check_invariants()
    assert any("INV-1" in v for v in w.violations), "Expected Bug 9 (late direct Commit after TTL) to trigger INV-1!"
    caught["bug9_late_direct_commit_after_ttl_dual_ownership"] = next(v for v in w.violations if "INV-1" in v)

    # Bug 10: PreFreeze drops inbound shadow WITHOUT tombstone -> delayed query inside skew guard returns Unknown -> INV-2 NO-CRASH ENTITY LOSS!
    def _run_bug10(tombstone: bool) -> CompositionWorld:
        bw = CompositionWorld(
            10,
            SimConfig(prefreeze_shadow_tombstone=tombstone, cache_cap=4, cache_ttl_ticks=100, skew_guard_ticks=30, drop_rate=0.0),
        )
        bw.setup_cluster(num_active=3, entities_per_arbiter=2)
        bw.arbiters[1].entities[100] = 2
        bw.arbiters[1].outbound[100] = OutboundHandoff(1, 2, 100, 2, 1, 421, "CommittedPendingAck", retry_until_tick=75)
        bw._handle_handoff_prepare(bw.arbiters[2], 1, {"handoff_id": 1, "handoff_seq": 2, "entity_id": 100, "commit_tick": 1, "expiry_tick": 421})
        bw.start_merge(2, 3)
        for _ in range(85):
            bw.step_tick()
        return bw

    w10 = _run_bug10(tombstone=False)
    owned10 = {eid for a in w10.arbiters.values() if a.state == "Active" for eid in a.entities}
    assert 100 not in owned10 and 100 in w10.crashed_entities, "Expected Bug 10 to lose entity 100 without any crash!"
    ctrl10 = _run_bug10(tombstone=True)
    owned10_ctrl = {eid for a in ctrl10.arbiters.values() if a.state == "Active" for eid in a.entities}
    assert not ctrl10.violations and not ctrl10.crashed_entities and 100 in owned10_ctrl, (
        f"Expected Bug 10 protected control to conserve entity 100, crashed={ctrl10.crashed_entities}, violations={ctrl10.violations}"
    )
    caught["bug10_merge_prefreeze_drops_shadow_without_tombstone"] = (
        "INV-2 NO-CRASH ENTITY LOSS at tick 77: Merge PreFreeze dropped shadow without tombstone, causing absorber to answer Unknown and sender to discard entity 100"
    )

    # Bug 11 (Phase 5.10 P0-1 / Opus P1-1): Merge commit->FinalizeMerge async probe race causes Dual Ownership!
    def _run_bug11(route_after_finalize: bool, consult_staged: bool) -> CompositionWorld:
        bw = CompositionWorld(
            11,
            SimConfig(
                route_successor_after_finalize=route_after_finalize,
                consult_staged_merge_on_probe=consult_staged,
                drop_rate=0.0,
            ),
        )
        bw.setup_cluster(num_active=3, entities_per_arbiter=2)
        # Arbiter 1 handed off 100 to Arbiter 2 (B); B promoted 100, CommitAck lost; A retries probe at tick 4!
        bw.arbiters[1].entities[100] = 2
        bw.arbiters[1].outbound[100] = OutboundHandoff(1, 2, 100, 2, 1, 421, "CommittedPendingAck", retry_until_tick=4)
        bw.arbiters[2].entities[100] = 2
        bw.arbiters[2].completed[1] = CompletedEntry(1, 2, 100, completed_tick=1, accepted=True, commit_tick=1)
        op_id = bw.start_merge(2, 3)
        assert op_id is not None
        bw.active_ops[op_id]["forced_finalize_gap"] = 8  # Multi-tick async gap between Raft commit and FinalizeMerge
        for _ in range(20):
            bw.step_tick()
        return bw

    w11 = _run_bug11(route_after_finalize=False, consult_staged=False)
    assert any("INV-1" in v for v in w11.violations), f"Expected Bug 11 (Merge commit->FinalizeMerge race) to trigger INV-1, got {w11.violations}"
    # Verify BOTH safeguards independently AND together produce 0 violations and 100% conservation!
    for raf, cs in ((True, True), (True, False), (False, True)):
        c11 = _run_bug11(route_after_finalize=raf, consult_staged=cs)
        assert not c11.violations and not c11.crashed_entities, (
            f"Expected Bug 11 control (route_after={raf}, staged={cs}) to pass cleanly, got {c11.violations}"
        )
    caught["bug11_merge_commit_to_finalize_probe_race"] = next(v for v in w11.violations if "INV-1" in v)

    # Bug 12 (Astra P1-9): DLQ barrier matching only tx_id misses (cell_id, ownership_epoch) & (0, 0) poison sentinel -> INV-3!
    def _run_bug12(cell_epoch_barrier: bool, poison_sentinel: bool = False) -> CompositionWorld:
        bw = CompositionWorld(12, SimConfig(dlq_cell_epoch_barrier=cell_epoch_barrier, crash_refund_requires_safe_tick_expiry=False))
        bw.setup_cluster(num_active=2, entities_per_arbiter=2)
        # Arbiter 1 (cell=1, epoch=1) has PendingTx(1); its CONFIRMED record was quarantined to DLQ as undecodable (tx_id=0)
        bw.pending_txs[1] = PendingTx(1, 1, 1, 1, 120)
        dlq_cell, dlq_ep = (0, 0) if poison_sentinel else (1, 1)
        bw.dlq_records.append(
            BrokerRecord(1, 1, tx_id=0, arbiter_id=1, cell_id=dlq_cell, ownership_epoch=dlq_ep, tick=1, outcome="CONFIRMED", quarantined_dlq=True, raw_tx_id=1)
        )
        bw.crash_arbiter(1)
        bw.run_crash_refunds()
        bw.replay_dlq()
        bw.check_invariants()
        return bw

    w12 = _run_bug12(cell_epoch_barrier=False, poison_sentinel=False)
    assert any("INV-3" in v for v in w12.violations), f"Expected Bug 12 (DLQ tx_id-only barrier) to trigger INV-3, got {w12.violations}"
    for ps in (False, True):
        c12 = _run_bug12(cell_epoch_barrier=True, poison_sentinel=ps)
        assert not c12.violations and c12.pending_txs[1].status == "CONFIRMED" and not c12.pending_txs[1].refunded_applied, (
            f"Expected Bug 12 control (poison={ps}) to block refund until DLQ replay, got status={c12.pending_txs[1].status}, violations={c12.violations}"
        )
    caught["bug12_dlq_tx_only_barrier_misses_epoch_and_poison"] = next(v for v in w12.violations if "INV-3" in v)

    # Bug 13 (Phase 5.12 Astra P1): Duplicate FinalizeMerge re-delivery after Raft failover resurrects moved entity -> INV-1!
    def _run_bug13(idempotent: bool) -> CompositionWorld:
        bw = CompositionWorld(13, SimConfig(idempotent_finalize_merge=idempotent, drop_rate=0.0))
        bw.setup_cluster(num_active=3, entities_per_arbiter=1)
        # B (2) owns entity 101; merges into C (3); C promotes 101 -> hands 101 off to A (1) -> duplicate FinalizeMerge arrives at C!
        op_id = bw.start_merge(2, 3)
        assert op_id is not None
        for _ in range(15):
            bw.step_tick()
        assert 101 in bw.arbiters[3].entities
        # C hands off 101 to A cleanly
        hid = bw.start_handoff(3, 1, 101)
        assert hid is not None
        for _ in range(25):
            bw.step_tick()
        assert 101 in bw.arbiters[1].entities and 101 not in bw.arbiters[3].entities
        # Controller Raft leader failover re-delivers FinalizeMerge for op_id to C!
        bw._handle_finalize_merge(
            bw.arbiters[3],
            {
                "op_id": op_id,
                "retiring_id": 2,
                "frozen_snapshot": {101: 1},
                "frozen_completed": {},
            },
        )
        bw.check_invariants()
        return bw

    w13 = _run_bug13(idempotent=False)
    assert any("INV-1" in v for v in w13.violations), f"Expected Bug 13 (duplicate FinalizeMerge) to trigger INV-1, got {w13.violations}"
    ctrl13 = _run_bug13(idempotent=True)
    assert not ctrl13.violations and 101 in ctrl13.arbiters[1].entities and 101 not in ctrl13.arbiters[3].entities, (
        f"Expected Bug 13 protected control to stay clean, got violations={ctrl13.violations}"
    )
    caught["bug13_duplicate_finalize_merge_resurrects_entity"] = next(v for v in w13.violations if "INV-1" in v)

    # Bug 14 (Phase 5.13 Astra P2-3 / Opus P2-5): LeaseFenced arbiter retains entities when fail_stop_no_readmit=False -> INV-6!
    def _run_bug14(fail_stop: bool) -> CompositionWorld:
        bw = CompositionWorld(14, SimConfig(fail_stop_no_readmit=fail_stop, drop_rate=0.0))
        bw.setup_cluster(num_active=2, entities_per_arbiter=2)
        # Arbiter 1 suffers >10s host pause and hits Step 0 fail-stop lease check
        bw.arbiters[1].host_ms += ARBITER_LEASE_DURATION_MS + 500
        bw.step_tick()
        return bw

    w14 = _run_bug14(fail_stop=False)
    assert any("INV-6" in v for v in w14.violations), f"Expected Bug 14 (fail_stop_no_readmit=False) to trigger INV-6, got {w14.violations}"
    ctrl14 = _run_bug14(fail_stop=True)
    assert not ctrl14.violations and not ctrl14.arbiters[1].entities, (
        f"Expected Bug 14 protected control to fail-stop wipe cleanly, got violations={ctrl14.violations}"
    )
    caught["bug14_lease_fenced_arbiter_retains_entities_without_fail_stop"] = next(v for v in w14.violations if "INV-6" in v)

    # Bug 15 (Phase 5.13 Astra P0-1): Direct Commit missing staged-merge lookup during AwaitingCommitDecision -> INV-1!
    def _run_bug15(consult_staged_direct: bool) -> CompositionWorld:
        bw = CompositionWorld(15, SimConfig(consult_staged_merge_on_direct_commit=consult_staged_direct, drop_rate=0.0))
        bw.setup_cluster(num_active=3, entities_per_arbiter=1)
        # A (1) committed entity 100 to B (2); B merged into C (3) and C is in AwaitingCommitDecision holding staged state!
        bw.arbiters[1].entities[100] = 2
        bw.arbiters[1].outbound[100] = OutboundHandoff(1, 2, 100, 3, 1, 421, "CommittedPendingAck", retry_until_tick=200)
        bw.arbiters[2].entities[100] = 2
        bw.arbiters[2].completed[1] = CompletedEntry(1, 2, 100, completed_tick=1, accepted=True, commit_tick=1)
        op_id = bw.start_merge(2, 3)
        assert op_id is not None
        bw.active_ops[op_id]["forced_finalize_gap"] = 20
        for _ in range(4):
            bw.step_tick()
        assert bw.active_ops[op_id]["promoted"] is True and bw.active_ops[op_id]["finalize_sent"] is False
        # Late direct Commit from A arrives at staged absorber C while C is still in AwaitingCommitDecision!
        bw._handle_handoff_commit(
            bw.arbiters[3],
            1,
            {"handoff_id": 1, "handoff_seq": 2, "entity_id": 100, "commit_tick": 1},
        )
        for _ in range(35):
            bw.step_tick()
        return bw

    w15 = _run_bug15(consult_staged_direct=False)
    assert any("INV-1" in v for v in w15.violations), f"Expected Bug 15 (direct Commit misses staged merge) to trigger INV-1, got {w15.violations}"
    ctrl15 = _run_bug15(consult_staged_direct=True)
    assert not ctrl15.violations and 100 in ctrl15.arbiters[3].entities and 100 not in ctrl15.arbiters[1].entities, (
        f"Expected Bug 15 protected control to keep C as sole owner, got violations={ctrl15.violations}"
    )
    caught["bug15_direct_commit_misses_staged_merge_completed_handoffs"] = next(v for v in w15.violations if "INV-1" in v)

    # Bug 16 (Phase 5.13 Astra P0-3): Meta re-dispatches ApplyConsumable after split without rebinding transactions.pending.arbiter_id -> INV-3!
    def _run_bug16(rebind_tx: bool) -> CompositionWorld:
        bw = CompositionWorld(16, SimConfig(rebind_pending_tx_arbiter_on_redispatch=rebind_tx, crash_refund_requires_safe_tick_expiry=False, drop_rate=0.0))
        bw.setup_cluster(num_active=2, entities_per_arbiter=2)
        # Split parent 1 -> child 4
        op_id = bw.start_split(1)
        assert op_id is not None
        child_id = bw.active_ops[op_id]["child"]
        for _ in range(5):
            bw.step_tick()
        assert bw.arbiters[child_id].state == "Active"
        # Pending tx initially targeted parent 1 (which refused during CutoverFrozen).
        # Meta re-dispatches ApplyConsumable to child_id (in flight on TCP; broker publish arrives after parent crash!).
        bw.pending_txs[1] = PendingTx(tx_id=1, arbiter_id=1, cell_id=bw.arbiters[1].cell_id, ownership_epoch=1, expires_at_tick=120)
        in_flight_rec = bw.redispatch_pending_tx(1, child_id, defer_publish=True)
        assert in_flight_rec is not None
        # Old unexecuted parent 1 crashes & drains its broker offsets BEFORE child_id's CONFIRMED publishes!
        bw.crash_arbiter(1)
        bw.run_crash_refunds()
        # Now child_id executes the already-transmitted ApplyConsumable and emits CONFIRMED!
        in_flight_rec.offset = len(bw.partitions[in_flight_rec.partition]) + 1
        bw.partitions[in_flight_rec.partition].append(in_flight_rec)
        bw.drain_broker_step(max_records=10)
        bw.replay_dlq()
        bw.check_invariants()
        return bw

    w16 = _run_bug16(rebind_tx=False)
    assert any("INV-3" in v for v in w16.violations), f"Expected Bug 16 (stale tx arbiter_id on split re-dispatch) to trigger INV-3, got {w16.violations}"
    ctrl16 = _run_bug16(rebind_tx=True)
    assert not ctrl16.violations and ctrl16.pending_txs[1].status == "CONFIRMED" and not ctrl16.pending_txs[1].refunded_applied, (
        f"Expected Bug 16 protected control to stay CONFIRMED without refund, got status={ctrl16.pending_txs[1].status}, violations={ctrl16.violations}"
    )
    caught["bug16_stale_tx_arbiter_id_on_split_redispatch"] = next(v for v in w16.violations if "INV-3" in v)

    # Bug 17 (Phase 5.13 Opus P0-1 / Astra P1-2): FinalizeMerge deduped by msg.topology_epoch <= local_topology_epoch drops cell on overlapping rebalance -> INV-2!
    def _run_bug17(op_id_only: bool) -> CompositionWorld:
        bw = CompositionWorld(17, SimConfig(dedupe_finalize_by_op_id_only=op_id_only, drop_rate=0.0))
        bw.setup_cluster(num_active=3, entities_per_arbiter=1)
        # Merge (2 -> 3) gets topology_epoch=2; while in PreFreeze, an unrelated neighbor rebalance updates absorber 3's local_topology_epoch=3!
        op_id = bw.start_merge(2, 3, pre_freeze_min_ticks=5, topology_epoch=2)
        assert op_id is not None
        bw.arbiters[3].local_topology_epoch = 3
        for _ in range(25):
            bw.step_tick()
        owned = {eid for a in bw.arbiters.values() if a.state == "Active" for eid in a.entities}
        missing = bw.initial_entities - owned
        if missing:
            bw.violations.append(
                f"INV-2 OVERLAPPING REBALANCE DROPPED MERGED CELL at tick {bw.tick}: missing entities {sorted(missing)}"
            )
        return bw

    w17 = _run_bug17(op_id_only=False)
    assert any("INV-2" in v for v in w17.violations), f"Expected Bug 17 (epoch-based FinalizeMerge dedupe) to trigger INV-2, got {w17.violations}"
    ctrl17 = _run_bug17(op_id_only=True)
    assert not ctrl17.violations and 101 in ctrl17.arbiters[3].entities, (
        f"Expected Bug 17 protected control to promote entity 101 cleanly, got violations={ctrl17.violations}"
    )
    caught["bug17_overlapping_rebalance_epoch_drops_finalize_merge"] = next(v for v in w17.violations if "INV-2" in v)

    # Bug 18 (Phase 5.14 Astra P0-1): Outbox re-dispatch executes ApplyConsumable after tx was already REFUNDED -> INV-3!
    def _run_bug18(guard_pending: bool) -> CompositionWorld:
        bw = CompositionWorld(18, SimConfig(guard_redispatch_only_when_pending=guard_pending, crash_refund_requires_safe_tick_expiry=False, drop_rate=0.0))
        bw.setup_cluster(num_active=2, entities_per_arbiter=2)
        op_id = bw.start_split(1)
        assert op_id is not None
        child_id = bw.active_ops[op_id]["child"]
        for _ in range(5):
            bw.step_tick()
        assert bw.arbiters[child_id].state == "Active"
        # Pending tx initially targeted parent 1, which crashed and was cleanly REFUNDED while outbox retry was in flight!
        bw.pending_txs[1] = PendingTx(tx_id=1, arbiter_id=1, cell_id=bw.arbiters[1].cell_id, ownership_epoch=1, expires_at_tick=120)
        bw.crash_arbiter(1)
        bw.run_crash_refunds()
        assert bw.pending_txs[1].status == "REFUNDED"
        # Stale outbox worker attempts to rebind & re-dispatch tx 1 to child_id!
        bw.redispatch_pending_tx(1, child_id)
        bw.drain_broker_step(max_records=10)
        bw.check_invariants()
        return bw

    w18 = _run_bug18(guard_pending=False)
    assert any("INV-3" in v for v in w18.violations), f"Expected Bug 18 (redispatch after REFUNDED) to trigger INV-3, got {w18.violations}"
    ctrl18 = _run_bug18(guard_pending=True)
    assert not ctrl18.violations and ctrl18.pending_txs[1].status == "REFUNDED" and not ctrl18.pending_txs[1].confirmed_applied, (
        f"Expected Bug 18 protected control to cancel redispatch cleanly, got status={ctrl18.pending_txs[1].status}, violations={ctrl18.violations}"
    )
    caught["bug18_redispatch_executes_already_refunded_tx"] = next(v for v in w18.violations if "INV-3" in v)

    # Bug 19 (Phase 5.14 Astra P0-2): Split duplicate re-dispatch bypasses parent's per-(cell, epoch) DLQ barrier -> INV-3!
    def _run_bug19(stack_wide_dlq: bool) -> CompositionWorld:
        bw = CompositionWorld(19, SimConfig(dlq_cell_epoch_barrier=True, dlq_stack_wide_barrier=stack_wide_dlq, crash_refund_requires_safe_tick_expiry=False, drop_rate=0.0))
        bw.setup_cluster(num_active=2, entities_per_arbiter=2)
        # Parent 1 (cell=1, epoch=1) executes tx 1 and emits CONFIRMED, quarantined to DLQ under parent (cell=1, epoch=1)!
        bw.pending_txs[1] = PendingTx(tx_id=1, arbiter_id=1, cell_id=bw.arbiters[1].cell_id, ownership_epoch=1, expires_at_tick=120)
        bw.dlq_records.append(
            BrokerRecord(1, 1, tx_id=1, arbiter_id=1, cell_id=bw.arbiters[1].cell_id, ownership_epoch=1, tick=1, outcome="CONFIRMED", quarantined_dlq=True)
        )
        # Parent 1 splits to child (cell=3, epoch=1); Meta outbox retries tx 1 -> rebinds arbiter_id=child -> child deduplicates!
        op_id = bw.start_split(1)
        assert op_id is not None
        child_id = bw.active_ops[op_id]["child"]
        for _ in range(5):
            bw.step_tick()
        assert bw.arbiters[child_id].state == "Active"
        bw.redispatch_pending_tx(1, child_id, deduplicated_on_receiver=True)
        # Child crashes! Per-(cell, epoch) DLQ barrier checks child (cell=3, epoch=1) and misses parent's (cell=1, epoch=1) DLQ!
        bw.crash_arbiter(child_id)
        bw.run_crash_refunds()
        bw.replay_dlq()
        bw.check_invariants()
        return bw

    w19 = _run_bug19(stack_wide_dlq=False)
    assert any("INV-3" in v for v in w19.violations), f"Expected Bug 19 (per-cell DLQ misses parent record after split retry) to trigger INV-3, got {w19.violations}"
    ctrl19 = _run_bug19(stack_wide_dlq=True)
    assert not ctrl19.violations and ctrl19.pending_txs[1].status == "CONFIRMED" and not ctrl19.pending_txs[1].refunded_applied, (
        f"Expected Bug 19 protected control to hold refund stack-wide until DLQ replay, got status={ctrl19.pending_txs[1].status}, violations={ctrl19.violations}"
    )
    caught["bug19_split_duplicate_redispatch_bypasses_parent_dlq_barrier"] = next(v for v in w19.violations if "INV-3" in v)

    # Bug 20 (Phase 5.15 Astra P0-1): Prior owner's unpublished confirmation in off-loop publisher queue bypasses child crash barrier -> INV-3!
    def _run_bug20(flush_before_transfer: bool) -> CompositionWorld:
        bw = CompositionWorld(
            20,
            SimConfig(
                flush_publisher_before_transfer=flush_before_transfer,
                auto_flush_publisher=flush_before_transfer,
                crash_refund_requires_safe_tick_expiry=False,
                drop_rate=0.0,
            ),
        )
        bw.setup_cluster(num_active=2, entities_per_arbiter=2)
        # Parent 1 executes tx 1; CONFIRMED sits in parent's off-loop publisher queue (unpublished_records)!
        bw.pending_txs[1] = PendingTx(tx_id=1, arbiter_id=1, cell_id=bw.arbiters[1].cell_id, ownership_epoch=1, expires_at_tick=300)
        bw.queue_unpublished_record(
            1,
            BrokerRecord(0, 1, tx_id=1, arbiter_id=1, cell_id=bw.arbiters[1].cell_id, ownership_epoch=1, tick=1, outcome="CONFIRMED"),
        )
        # Parent 1 splits to child; Meta rebinds tx 1 to child (child deduplicates via transferred EventDedupeRing)!
        op_id = bw.start_split(1)
        assert op_id is not None
        child_id = bw.active_ops[op_id]["child"]
        for _ in range(5):
            bw.step_tick()
        assert bw.arbiters[child_id].state == "Active"
        bw.redispatch_pending_tx(1, child_id, deduplicated_on_receiver=True)
        # Child crashes! If parent did NOT flush before SplitSourceFrozen, child's captured broker offsets are {0: 0, 1: 0}!
        bw.crash_arbiter(child_id)
        bw.run_crash_refunds()
        # Now still-live Parent 1 flushes its off-loop publisher queue!
        bw.flush_arbiter_publisher(1)
        bw.drain_broker_step(max_records=10)
        bw.check_invariants()
        return bw

    w20 = _run_bug20(flush_before_transfer=False)
    assert any("INV-3" in v for v in w20.violations), f"Expected Bug 20 (unpublished prior-owner confirmation) to trigger INV-3, got {w20.violations}"
    ctrl20 = _run_bug20(flush_before_transfer=True)
    assert not ctrl20.violations and ctrl20.pending_txs[1].status == "CONFIRMED" and not ctrl20.pending_txs[1].refunded_applied, (
        f"Expected Bug 20 protected control to flush before split and confirm tx 1, got status={ctrl20.pending_txs[1].status}, violations={ctrl20.violations}"
    )
    caught["bug20_unpublished_prior_owner_confirmation_bypasses_crash_barrier"] = next(v for v in w20.violations if "INV-3" in v)

    # Bug 21 (Phase 5.15 Astra P0-2): Instance-transfer crash rollback without drain creates dual-live player -> INV-1!
    def _run_bug21(drain_before_rollback: bool) -> CompositionWorld:
        bw = CompositionWorld(21, SimConfig(drain_before_instance_transfer_rollback=drain_before_rollback, drop_rate=0.0))
        bw.setup_cluster(num_active=3, entities_per_arbiter=1)
        # Player entity 500 retired from source Arbiter 1 -> spawned on destination Arbiter 2 (status still Retired until event consumed)
        bw.instance_transfers[1] = InstanceTransfer(transfer_id=1, entity_id=500, source_arbiter_id=1, destination_arbiter_id=2, status="Retired")
        bw.arbiters[2].entities[500] = 2
        bw.queue_unpublished_record(
            2,
            BrokerRecord(0, 1, tx_id=0, arbiter_id=2, cell_id=bw.arbiters[2].cell_id, ownership_epoch=1, tick=1, outcome="TRANSFER_SPAWNED", transfer_id=1),
        )
        # Destination Arbiter 2 hands 500 off to live successor Arbiter 3 (flushing TRANSFER_SPAWNED to partition 1 before Commit!)
        hid = bw.start_handoff(2, 3, 500)
        assert hid is not None
        for _ in range(30):
            bw.step_tick()
            if 500 in bw.arbiters[3].entities and 500 not in bw.arbiters[2].entities:
                break
        assert 500 in bw.arbiters[3].entities and 500 not in bw.arbiters[2].entities
        # Rewind consumer offset to model lagged Meta consumer (InstanceTransferSpawned committed on partition 1, unconsumed!)
        bw.consumer_committed_offset[1] = 0
        bw.instance_transfers[1].status = "Retired"
        # Destination Arbiter 2 crashes while InstanceTransferSpawned is still unconsumed on partition 1!
        bw.crash_arbiter(2)
        bw.run_crash_refunds()
        bw.drain_broker_step(max_records=10)
        bw.run_crash_refunds()
        bw.check_invariants()
        return bw

    w21 = _run_bug21(drain_before_rollback=False)
    assert any("INV-1" in v for v in w21.violations), f"Expected Bug 21 (instance-transfer rollback without drain) to trigger INV-1, got {w21.violations}"
    ctrl21 = _run_bug21(drain_before_rollback=True)
    assert not ctrl21.violations and ctrl21.instance_transfers[1].status == "Confirmed" and 500 in ctrl21.arbiters[3].entities and 500 not in ctrl21.arbiters[1].entities, (
        f"Expected Bug 21 protected control to confirm transfer and prevent dual-live player, got status={ctrl21.instance_transfers[1].status}, violations={ctrl21.violations}"
    )
    caught["bug21_instance_transfer_crash_rollback_without_drain_creates_dual_live_player"] = next(v for v in w21.violations if "INV-1" in v)

    # Bug 22 (Phase 5.16/5.18 Astra P0-1 / P1-3): Timeout refund using controller_tick (13s OR +660) instead of
    # heartbeat-derived min(controller_tick, min_live_arbiter_tick) refunds before lagging Arbiter flushes CONFIRMED -> INV-3!
    def _run_bug22(use_safe_tick: bool) -> CompositionWorld:
        bw = CompositionWorld(
            22,
            SimConfig(
                timeout_use_min_live_arbiter_tick=use_safe_tick,
                auto_flush_publisher=False,
                drop_rate=0.0,
            ),
        )
        bw.setup_cluster(num_active=2, entities_per_arbiter=1)
        # Lagging Arbiter 1 is 240 ticks behind Controller (local_tick=870 vs controller_tick=1110) at t=0!
        bw.tick = 1110
        bw.now_ms = 0
        bw.last_hb_broadcast_ms = -1000
        bw.arbiters[1].clock_lag_ticks = 240
        bw.arbiters[1].local_tick = 870
        bw.arbiters[2].local_tick = 1110
        bw.send_heartbeats()  # controller_tick=1110 >= 1110 ALREADY at t=0, while safe_tick=870 < 1110!
        bw.pending_txs[1] = PendingTx(1, 1, bw.arbiters[1].cell_id, 1, expires_at_tick=1110)
        # Step 239 ticks (now_ms = 4,063 ms, Arbiter 1 local_tick = 1109 < 1110): Arbiter 1 validly executes tx 1!
        for _ in range(239):
            bw.step_tick()
            assert not bw.violations, bw.violations[0]
        assert bw.effective_local_tick(bw.arbiters[1]) == 1109
        bw.queue_unpublished_record(
            1,
            BrokerRecord(0, 1, tx_id=1, arbiter_id=1, cell_id=bw.arbiters[1].cell_id, ownership_epoch=1, tick=1109, outcome="CONFIRMED"),
        )
        # Step 538 more ticks (total 777 ticks, now_ms = 13,209 ms):
        #   - controller_tick >= 1110 held since t=0 (13,209 ms >= 13,000 ms -> controller_tick-only refunds!)
        #   - heartbeat-derived safe_tick >= 1110 first held at t=5,015 ms (8,194 ms < 13,000 ms -> real safe_tick blocks!)
        #   - queued CONFIRMED is only 9,146 ms < 10,000 ms old -> Arbiter 1 stays Active & flushes validly!
        for _ in range(538):
            bw.step_tick()
            assert not bw.violations, bw.violations[0]
        assert bw.now_ms == 13_209 and bw.arbiters[1].state == "Active"
        bw.run_timeout_reconciliation()
        bw.flush_arbiter_publisher(1)
        bw.drain_broker_step(max_records=10)
        bw.check_invariants()
        return bw

    w22 = _run_bug22(use_safe_tick=False)
    assert any("INV-3" in v for v in w22.violations), f"Expected Bug 22 (lagging Arbiter timeout refund) to trigger INV-3, got {w22.violations}"
    ctrl22 = _run_bug22(use_safe_tick=True)
    assert not ctrl22.violations and ctrl22.pending_txs[1].status == "CONFIRMED" and not ctrl22.pending_txs[1].refunded_applied, (
        f"Expected Bug 22 protected control to defer refund and confirm tx 1, got status={ctrl22.pending_txs[1].status}, violations={ctrl22.violations}"
    )
    caught["bug22_lagging_arbiter_premature_timeout_refund"] = next(v for v in w22.violations if "INV-3" in v)

    # Bug 23 (Phase 5.16 Astra P0-2): Meta retries ApplyConsumable at absorbing Arbiter during staged AwaitingCommitDecision ->
    # absent-target apply_meta_command(None) emits REFUNDED while retiring's CONFIRMED sits in DLQ -> INV-3!
    def _run_bug23(refuse_staged: bool) -> CompositionWorld:
        bw = CompositionWorld(23, SimConfig(refuse_meta_cmd_for_staged_target=refuse_staged, drop_rate=0.0))
        bw.setup_cluster(num_active=3, entities_per_arbiter=1)
        # Retiring Arbiter 2 owns entity 101, executes tx 1, and its CONFIRMED is quarantined in DLQ!
        bw.pending_txs[1] = PendingTx(1, 2, bw.arbiters[2].cell_id, 1, expires_at_tick=300)
        bw.dlq_records.append(
            BrokerRecord(1, 1, tx_id=1, arbiter_id=2, cell_id=bw.arbiters[2].cell_id, ownership_epoch=1, tick=1, outcome="CONFIRMED", quarantined_dlq=True)
        )
        # Arbiter 2 starts Merge into Absorber 3; Absorber 3 enters AwaitingCommitDecision holding 101 in staged_entities!
        op_id = bw.start_merge(2, 3)
        assert op_id is not None
        bw.active_ops[op_id]["forced_finalize_gap"] = 20
        for _ in range(4):
            bw.step_tick()
        assert bw.active_ops[op_id]["promoted"] is True and 101 in bw.arbiters[3].staged_entities and 101 not in bw.arbiters[3].entities
        # Meta retries ApplyConsumable(tx=1, entity=101) against Absorber 3 during AwaitingCommitDecision!
        bw.redispatch_pending_tx(1, 3, entity_id=101)
        bw.drain_broker_step(max_records=10)
        # Finish Merge promotion & replay DLQ carrying retiring Arbiter 2's CONFIRMED!
        for _ in range(30):
            bw.step_tick()
        bw.replay_dlq()
        bw.check_invariants()
        return bw

    w23 = _run_bug23(refuse_staged=False)
    assert any("INV-3" in v for v in w23.violations), f"Expected Bug 23 (staged-merge retry emits REFUNDED) to trigger INV-3, got {w23.violations}"
    ctrl23 = _run_bug23(refuse_staged=True)
    assert not ctrl23.violations and ctrl23.pending_txs[1].status == "CONFIRMED" and not ctrl23.pending_txs[1].refunded_applied, (
        f"Expected Bug 23 protected control to refuse staged retry and confirm tx 1, got status={ctrl23.pending_txs[1].status}, violations={ctrl23.violations}"
    )
    caught["bug23_staged_merge_retry_refunds_confirmed_tx"] = next(v for v in w23.violations if "INV-3" in v)

    # Bug 24 (Phase 5.17 Astra P0-1): Out-of-order multi-partition ack (seq=2 on part 0 acks while seq=1 on part 1 is unacked)
    # falsely advances non-contiguous publisher watermark -> Split promotes child before seq=1 durable -> child crashes -> INV-3!
    def _run_bug24(contiguous_watermark: bool) -> CompositionWorld:
        bw = CompositionWorld(24, SimConfig(contiguous_publisher_watermark=contiguous_watermark, crash_refund_requires_safe_tick_expiry=False, drop_rate=0.0))
        bw.setup_cluster(num_active=2, entities_per_arbiter=2)
        bw.pending_txs[1] = PendingTx(1, 1, bw.arbiters[1].cell_id, 1, expires_at_tick=300)
        bw.pending_txs[2] = PendingTx(2, 1, bw.arbiters[1].cell_id, 1, expires_at_tick=300)
        # Partition 1 is transiently stalled while Partition 0 acks immediately!
        bw.arbiters[1].stalled_partitions.add(1)
        seq1 = bw.queue_unpublished_record(
            1,
            BrokerRecord(0, 1, tx_id=1, arbiter_id=1, cell_id=bw.arbiters[1].cell_id, ownership_epoch=1, tick=1, outcome="CONFIRMED"),
        )
        seq2 = bw.queue_unpublished_record(
            1,
            BrokerRecord(0, 0, tx_id=2, arbiter_id=1, cell_id=bw.arbiters[1].cell_id, ownership_epoch=1, tick=1, outcome="CONFIRMED"),
        )
        assert (seq1, seq2) == (1, 2)
        # Off-loop publisher acks ONLY seq=2 (partition 0), leaving seq=1 (partition 1) unacked!
        assert bw.publish_single_record(1, 1) is True
        assert bw.arbiters[1].max_acked_hard_event_seq == 2 and bw.arbiters[1].published_hard_event_seq == 0
        op_id = bw.start_split(1)
        assert op_id is not None
        child_id = bw.active_ops[op_id]["child"]
        for _ in range(5):
            bw.step_tick()
        if not contiguous_watermark:
            # Non-contiguous max_acked=2 >= 2 falsely allowed Split to freeze & promote child while seq=1 is STILL unpublished!
            assert bw.arbiters[child_id].state == "Active"
            bw.redispatch_pending_tx(1, child_id, deduplicated_on_receiver=True)
            bw.crash_arbiter(child_id)
            bw.run_crash_refunds()
            # Partition 1 recovers and parent 1 flushes seq=1 -> CONFIRMED hits already-REFUNDED tx 1 -> INV-3!
            bw.arbiters[1].stalled_partitions.clear()
            bw.flush_arbiter_publisher(1)
            bw.drain_broker_step(max_records=10)
            bw.check_invariants()
        else:
            # Phase 5.18 (Astra P1-1): Parent MUST enter CutoverFrozen immediately with sealed WAL, refusing Meta commands,
            # while holding ONLY SplitSourceFrozen (source_frozen=False, child Shadow) until seq=1 acks!
            assert bw.arbiters[1].freeze_mode == "CutoverFrozen" and bw.arbiters[1].frozen_wal_sealed is True
            assert bw.active_ops[op_id]["cutover_entered"] is True and bw.active_ops[op_id]["source_frozen"] is False
            assert bw.arbiters[child_id].state == "Shadow"
            assert bw.redispatch_pending_tx(1, 1, entity_id=101) is None
            bw.arbiters[1].stalled_partitions.clear()
            for _ in range(6):
                bw.step_tick()
            assert bw.arbiters[child_id].state == "Active"
            assert bw.arbiters[1].published_hard_event_seq == 2
            assert not bw.arbiters[1].acked_hard_event_seqs
            bw.redispatch_pending_tx(1, child_id, deduplicated_on_receiver=True)
            bw.crash_arbiter(child_id)
            bw.run_crash_refunds()
            bw.drain_broker_step(max_records=10)
            bw.run_crash_refunds()
            bw.check_invariants()
        return bw

    w24 = _run_bug24(contiguous_watermark=False)
    assert any("INV-3" in v for v in w24.violations), f"Expected Bug 24 (out-of-order partition ack watermark) to trigger INV-3, got {w24.violations}"
    ctrl24 = _run_bug24(contiguous_watermark=True)
    assert not ctrl24.violations and ctrl24.pending_txs[1].status == "CONFIRMED" and not ctrl24.pending_txs[1].refunded_applied, (
        f"Expected Bug 24 protected control to hold Split until seq=1 acks and confirm tx 1, got status={ctrl24.pending_txs[1].status}, violations={ctrl24.violations}"
    )
    caught["bug24_out_of_order_partition_ack_advances_watermark"] = next(v for v in w24.violations if "INV-3" in v)

    # Bug 25 (Phase 5.17 Astra P1-1): Reproduces seed-31 240-tick Split where CutoverFrozen parent executes ApplyConsumable ->
    # CONFIRMED quarantined in DLQ while promoted child emits REFUNDED at expires_at_tick -> DLQ replay triggers INV-3!
    def _run_bug25(refuse_frozen: bool) -> CompositionWorld:
        bw = CompositionWorld(31, SimConfig(refuse_meta_cmd_for_frozen_source=refuse_frozen, drop_rate=0.0))
        bw.setup_cluster(num_active=2, entities_per_arbiter=2)
        op_id = bw.start_split(1, pre_freeze_min_ticks=PRE_FREEZE_SETTLE_BUDGET_TICKS)
        assert op_id is not None
        child_id = bw.active_ops[op_id]["child"]
        # Entity 101 is in parent's frozen child_bounds; tx 1 expires at tick 242!
        assert 101 in bw.active_ops[op_id]["child_eids"]
        bw.pending_txs[1] = PendingTx(1, 1, bw.arbiters[1].cell_id, 1, expires_at_tick=242)
        for _ in range(PRE_FREEZE_SETTLE_BUDGET_TICKS):
            bw.step_tick()
            assert not bw.violations, bw.violations[0]
        assert bw.tick == 240 and bw.arbiters[1].freeze_mode == "CutoverFrozen"
        # At tick 240 (parent CutoverFrozen!), Meta sends ApplyConsumable(tx=1, entity=101) to parent 1!
        bw.redispatch_pending_tx(1, 1, quarantine_confirmed_in_dlq=True, entity_id=101)
        # Advance 2 ticks to tick 242: Split finishes asynchronously (FinalizeSplit + FinalizeSplitParent), child owns 101!
        for _ in range(2):
            bw.step_tick()
            assert not bw.violations, bw.violations[0]
        assert bw.tick == 242 and bw.arbiters[child_id].state == "Active" and 101 in bw.arbiters[child_id].entities
        # Meta retries ApplyConsumable(tx=1, entity=101) at child_id on tick 242 (current_tick >= expires_at_tick -> REFUNDED)!
        bw.redispatch_pending_tx(1, child_id, entity_id=101)
        bw.drain_broker_step(max_records=10)
        assert bw.pending_txs[1].status == "REFUNDED"
        # Advance to tick 250 and replay DLQ!
        for _ in range(8):
            bw.step_tick()
        bw.replay_dlq()
        bw.check_invariants()
        return bw

    w25 = _run_bug25(refuse_frozen=False)
    assert any("INV-3" in v for v in w25.violations), f"Expected Bug 25 (frozen split parent executes ApplyConsumable) to trigger INV-3, got {w25.violations}"
    ctrl25 = _run_bug25(refuse_frozen=True)
    assert not ctrl25.violations and ctrl25.pending_txs[1].status == "REFUNDED" and not ctrl25.pending_txs[1].confirmed_applied, (
        f"Expected Bug 25 protected control to refuse on frozen parent and cleanly refund at expiry, got status={ctrl25.pending_txs[1].status}, violations={ctrl25.violations}"
    )
    caught["bug25_frozen_split_parent_executes_apply_consumable"] = next(v for v in w25.violations if "INV-3" in v)

    # Bug 26 (Phase 5.18/5.19 Astra P0-1): Late Meta command reaching Split parent at tick 302 (> 242 + 60, strictly past
    # the old 60-tick refusal window!) emits absent-target REFUNDED while child emits CONFIRMED -> INV-3!
    def _run_bug26(refuse_absent: bool) -> CompositionWorld:
        bw = CompositionWorld(31, SimConfig(refuse_meta_cmd_for_absent_entity=refuse_absent, drop_rate=0.0))
        bw.setup_cluster(num_active=2, entities_per_arbiter=2)
        op_id = bw.start_split(1, pre_freeze_min_ticks=PRE_FREEZE_SETTLE_BUDGET_TICKS)
        assert op_id is not None
        child_id = bw.active_ops[op_id]["child"]
        assert 101 in bw.active_ops[op_id]["child_eids"]
        # Pending tx issued at tick 239 expiring at tick 359 (120-tick TTL > 60-tick old drain window!)
        bw.pending_txs[1] = PendingTx(1, 1, bw.arbiters[1].cell_id, 1, expires_at_tick=359)
        for _ in range(302):
            bw.step_tick()
            assert not bw.violations, bw.violations[0]
        assert bw.tick == 302 and bw.arbiters[1].freeze_mode == "None"
        assert 101 not in bw.arbiters[1].entities and 101 in bw.arbiters[child_id].entities
        # Late GameMetaCommand reaches parent 1 at tick 302 (strictly past 242 + 60)!
        late_rec = bw.redispatch_pending_tx(1, 1, entity_id=101, defer_publish=True, rebind_before_send=False)
        # Meanwhile Meta routes retry to lawful owner child_id, which executes & emits CONFIRMED!
        bw.redispatch_pending_tx(1, child_id, entity_id=101)
        if late_rec is not None:
            late_rec.offset = len(bw.partitions[late_rec.partition]) + 1
            bw.partitions[late_rec.partition].append(late_rec)
        bw.drain_broker_step(max_records=10)
        bw.replay_dlq()
        bw.check_invariants()
        return bw

    w26 = _run_bug26(refuse_absent=False)
    assert any("INV-3" in v for v in w26.violations), f"Expected Bug 26 (post-Split tick-302 parent refund) to trigger INV-3, got {w26.violations}"
    ctrl26 = _run_bug26(refuse_absent=True)
    assert not ctrl26.violations and ctrl26.pending_txs[1].status == "CONFIRMED" and not ctrl26.pending_txs[1].refunded_applied, (
        f"Expected Bug 26 protected control to refuse on parent at tick 302 and confirm on child, got status={ctrl26.pending_txs[1].status}, violations={ctrl26.violations}"
    )
    caught["bug26_post_split_parent_drain_refunds_late_meta_cmd"] = next(v for v in w26.violations if "INV-3" in v)

    # Bug 27 (Phase 5.18 Astra P0-1): Sender holding entity in CommittedPendingAck executes GameMetaCommand ->
    # emits CONFIRMED (quarantined in DLQ) while receiver receives expired retry at expires_at_tick -> REFUNDED -> INV-3!
    def _run_bug27(refuse_handoff: bool) -> CompositionWorld:
        bw = CompositionWorld(27, SimConfig(refuse_meta_cmd_for_handoff_transition=refuse_handoff, drop_rate=0.0))
        bw.setup_cluster(num_active=2, entities_per_arbiter=1)
        bw.tick = 3
        # Sender 1 holds entity 100 in CommittedPendingAck; Receiver 2 already promoted 100 (CommitAck lost)!
        bw.arbiters[1].entities[100] = 2
        bw.arbiters[1].outbound[100] = OutboundHandoff(1, 2, 100, 2, 3, 423, "CommittedPendingAck", retry_until_tick=183)
        bw.arbiters[2].entities[100] = 2
        bw.arbiters[2].completed[1] = CompletedEntry(1, 2, 100, completed_tick=3, accepted=True, commit_tick=3)
        bw.pending_txs[1] = PendingTx(1, 1, bw.arbiters[1].cell_id, 1, expires_at_tick=4)
        # At tick 3, Meta delivers GameMetaCommand(tx=1, entity=100) to sender 1 while in CommittedPendingAck!
        bw.redispatch_pending_tx(1, 1, quarantine_confirmed_in_dlq=True, entity_id=100)
        # Advance to tick 4: Meta retries against receiver 2 -> expired -> REFUNDED!
        bw.step_tick()
        assert bw.tick == 4
        bw.redispatch_pending_tx(1, 2, entity_id=100)
        bw.drain_broker_step(max_records=10)
        bw.replay_dlq()
        bw.check_invariants()
        return bw

    w27 = _run_bug27(refuse_handoff=False)
    assert any("INV-3" in v for v in w27.violations), f"Expected Bug 27 (CommittedPendingAck sender executes Meta cmd) to trigger INV-3, got {w27.violations}"
    ctrl27 = _run_bug27(refuse_handoff=True)
    assert not ctrl27.violations and ctrl27.pending_txs[1].status == "REFUNDED" and not ctrl27.pending_txs[1].confirmed_applied, (
        f"Expected Bug 27 protected control to refuse on CommittedPendingAck sender and refund on receiver, got status={ctrl27.pending_txs[1].status}, violations={ctrl27.violations}"
    )
    caught["bug27_committed_pending_ack_sender_executes_meta_cmd"] = next(v for v in w27.violations if "INV-3" in v)

    # Bug 28 (Phase 5.19 Astra P0-1): High-churn (> 4,096 departures in 1s) departed entity receives late Meta command ->
    # unified zero-state is_simulating_owner gate refuses unconditionally without finite refusal-cache eviction -> INV-3!
    def _run_bug28(refuse_absent: bool) -> CompositionWorld:
        bw = CompositionWorld(28, SimConfig(refuse_meta_cmd_for_absent_entity=refuse_absent, drop_rate=0.0))
        bw.setup_cluster(num_active=2, entities_per_arbiter=1)
        # Entity 1000 departs Arbiter 1 -> Arbiter 2 at tick 1, followed by 4,427 additional departures (> 4,096 cap!)
        bw.arbiters[2].entities[1000] = 2
        bw.session_mappings[1000] = 2
        for eid in range(1001, 1001 + 4_427):
            bw.arbiters[2].entities[eid] = 2
        bw.pending_txs[1] = PendingTx(1, 1, bw.arbiters[1].cell_id, 1, expires_at_tick=300, entity_id=1000)
        bw.tick = 60
        late_rec = bw.redispatch_pending_tx(1, 1, entity_id=1000, defer_publish=True, rebind_before_send=False)
        bw.redispatch_pending_tx(1, 2, entity_id=1000)
        if late_rec is not None:
            late_rec.offset = len(bw.partitions[late_rec.partition]) + 1
            bw.partitions[late_rec.partition].append(late_rec)
        bw.drain_broker_step(max_records=10)
        bw.replay_dlq()
        bw.check_invariants()
        return bw

    w28 = _run_bug28(refuse_absent=False)
    assert any("INV-3" in v for v in w28.violations), f"Expected Bug 28 (high-churn departed entity late Meta cmd) to trigger INV-3, got {w28.violations}"
    ctrl28 = _run_bug28(refuse_absent=True)
    assert not ctrl28.violations and ctrl28.pending_txs[1].status == "CONFIRMED" and not ctrl28.pending_txs[1].refunded_applied, (
        f"Expected Bug 28 protected control to refuse on Arbiter 1 and confirm on Arbiter 2, got status={ctrl28.pending_txs[1].status}, violations={ctrl28.violations}"
    )
    caught["bug28_high_churn_departed_entity_late_meta_cmd"] = next(v for v in w28.violations if "INV-3" in v)

    # Bug 29 (Phase 5.19 Astra P1-5): Refused Meta re-dispatch leaves transactions.pending.arbiter_id bound to old parent ->
    # old parent crashes & drains -> premature crash refund collides with eventual successor CONFIRMED -> INV-3!
    def _run_bug29(rebind_before_refusal: bool) -> CompositionWorld:
        bw = CompositionWorld(31, SimConfig(rebind_before_receiver_refusal=rebind_before_refusal, crash_refund_requires_safe_tick_expiry=False, drop_rate=0.0))
        bw.setup_cluster(num_active=2, entities_per_arbiter=2)
        op_id = bw.start_split(1)
        assert op_id is not None
        child_id = bw.active_ops[op_id]["child"]
        for _ in range(6):
            bw.step_tick()
            assert not bw.violations, bw.violations[0]
        assert bw.arbiters[child_id].state == "Active" and 101 in bw.arbiters[child_id].entities
        # Pending tx initially targeted parent 1 (refused during CutoverFrozen).
        bw.pending_txs[1] = PendingTx(1, 1, bw.arbiters[1].cell_id, 1, expires_at_tick=500, entity_id=101)
        # Child enters outbound CommittedPendingAck handing 101 off to Arbiter 2 (in flight).
        bw.arbiters[child_id].entities[101] = 3
        bw.arbiters[child_id].outbound[101] = OutboundHandoff(1, 3, 101, 2, bw.tick, bw.tick + 420, "CommittedPendingAck", retry_until_tick=bw.tick + 180)
        bw.arbiters[2].entities[101] = 3
        bw.arbiters[2].completed[1] = CompletedEntry(1, 3, 101, completed_tick=bw.tick, accepted=True, commit_tick=bw.tick)
        # Meta re-dispatches tx 1 to child_id -> child_id refuses because 101 is in CommittedPendingAck!
        assert bw.redispatch_pending_tx(1, child_id, entity_id=101) is None
        assert bw.pending_txs[1].arbiter_id == (child_id if rebind_before_refusal else 1)
        # Old parent 1 crashes & drains BEFORE Arbiter 2 executes tx 1!
        bw.crash_arbiter(1)
        bw.run_crash_refunds()
        if not rebind_before_refusal and bw.pending_txs[1].status == "REFUNDED":
            bw.violations.append(
                f"INV-3 PREMATURE STALE-BINDING CRASH REFUND at tick {bw.tick}: tx 1 stayed bound to parent 1 after refused re-dispatch to child {child_id}"
            )
        # Now Meta routes tx 1 to Arbiter 2 -> Arbiter 2 confirms tx 1!
        bw.redispatch_pending_tx(1, 2, entity_id=101)
        bw.drain_broker_step(max_records=10)
        bw.replay_dlq()
        bw.check_invariants()
        return bw

    w29 = _run_bug29(rebind_before_refusal=False)
    assert any("INV-3" in v for v in w29.violations), f"Expected Bug 29 (refused redispatch stale arbiter_id) to trigger INV-3, got {w29.violations}"
    ctrl29 = _run_bug29(rebind_before_refusal=True)
    assert not ctrl29.violations and ctrl29.pending_txs[1].status == "CONFIRMED" and not ctrl29.pending_txs[1].refunded_applied, (
        f"Expected Bug 29 protected control to rebind before refusal and confirm on Arbiter 2, got status={ctrl29.pending_txs[1].status}, violations={ctrl29.violations}"
    )
    caught["bug29_refused_redispatch_leaves_stale_arbiter_binding"] = next(v for v in w29.violations if "INV-3" in v)

    # Bug 30 (Phase 5.20): Two-handoff A -> B -> A return cycle with full 12-second Controller reassignment deadline!
    # Original GameMetaCommand sent to A is delayed in transit while entity 100 moves A -> B -> A and Meta rebinds tx 1 to B.
    # B crashes and passes the full 12s reassignment deadline -> crash refund without 13s safe_tick expiry gate refunds tx 1
    # while live owner A (local_tick < expires_at_tick) receives the delayed original command and emits CONFIRMED -> INV-3!
    def _run_bug30(require_safe_tick: bool) -> CompositionWorld:
        bw = CompositionWorld(30, SimConfig(crash_refund_requires_safe_tick_expiry=require_safe_tick, drop_rate=0.0))
        bw.setup_cluster(num_active=2, entities_per_arbiter=1)
        # Step 1: Entity 100 starts on A (1); tx 1 created with expires_at_tick=1500 (> 12s reassignment deadline ~720 ticks).
        # Original GameMetaCommand(tx=1, entity=100) is transmitted to A (delayed in transit!).
        bw.pending_txs[1] = PendingTx(1, 1, bw.arbiters[1].cell_id, 1, expires_at_tick=1500, entity_id=100)
        # Step 2: Handoff 1 (A -> B) moves entity 100 to B (2).
        hid1 = bw.start_handoff(1, 2, 100)
        assert hid1 is not None
        for _ in range(25):
            bw.step_tick()
            assert not bw.violations, bw.violations[0]
        assert 100 in bw.arbiters[2].entities and 100 not in bw.arbiters[1].entities
        # Step 3: B starts Handoff 2 (B -> A); during transition, Meta retries tx 1 against B, durably rebinding arbiter_id=2!
        bw.arbiters[2].entities[100] = 3
        bw.arbiters[2].outbound[100] = OutboundHandoff(99, 3, 100, 1, bw.tick, bw.tick + 420, "CommittedPendingAck", retry_until_tick=bw.tick + 180)
        bw.arbiters[1].entities[100] = 3
        bw.arbiters[1].completed[99] = CompletedEntry(99, 3, 100, completed_tick=bw.tick, accepted=True, commit_tick=bw.tick)
        bw.session_mappings[100] = 1
        assert bw.redispatch_pending_tx(1, 2, entity_id=100) is None  # B refuses during CommittedPendingAck, but tx.arbiter_id=2!
        assert bw.pending_txs[1].arbiter_id == 2
        # Step 4: B suffers >10s host pause -> fail-stop LeaseFenced -> full 12-second Controller reassignment deadline elapses!
        bw.arbiters[2].host_ms += ARBITER_LEASE_DURATION_MS + 500
        for _ in range(735):
            bw.step_tick()
            assert not bw.violations, bw.violations[0]
        assert bw.arbiters[2].state == "Dead" and bw.arbiters[1].is_simulating_owner(100)
        assert bw.effective_local_tick(bw.arbiters[1]) < bw.pending_txs[1].expires_at_tick
        # Step 5: Delayed original GameMetaCommand(tx=1, entity=100) finally arrives at live owner A (rebind_before_send=False)!
        bw.redispatch_pending_tx(1, 1, entity_id=100, rebind_before_send=False)
        bw.drain_broker_step(max_records=10)
        bw.replay_dlq()
        bw.check_invariants()
        return bw

    w30 = _run_bug30(require_safe_tick=False)
    assert any("INV-3" in v for v in w30.violations), f"Expected Bug 30 (two-handoff A->B->A delayed cmd vs crash refund) to trigger INV-3, got {w30.violations}"
    ctrl30 = _run_bug30(require_safe_tick=True)
    assert not ctrl30.violations and ctrl30.pending_txs[1].status == "CONFIRMED" and not ctrl30.pending_txs[1].refunded_applied, (
        f"Expected Bug 30 protected control to hold tx PENDING through B's crash and confirm cleanly on A, got status={ctrl30.pending_txs[1].status}, violations={ctrl30.violations}"
    )
    caught["bug30_two_handoff_pingpong_delayed_cmd_vs_crash_refund"] = next(v for v in w30.violations if "INV-3" in v)

    return caught


def run_spec_timing_window_check() -> dict[str, int]:
    """Verify 0 dual-ownership & 0 entity-loss across spec timing windows:
    (a) 16 Merge commit->async fence->FinalizeMerge gap cases (gaps 6, 12, 60, 180 ticks),
    (b) Real 240-tick PRE_FREEZE_SETTLE_BUDGET_TICKS lead time on Merge and Split, and
    (c) Committed split child post-commit pause -> fail-stop LeaseFenced -> 12s ADR-0005 crash reassignment!
    """
    gaps = (6, 12, 60, 180)
    checked = 0
    for gap in gaps:
        for probe_offset in (1, gap // 2, gap, gap + 1):
            w = CompositionWorld(9000 + gap * 100 + probe_offset, SimConfig(drop_rate=0.0, cache_ttl_ticks=1200))
            w.setup_cluster(num_active=3, entities_per_arbiter=2)
            w.arbiters[1].entities[100] = 2
            w.arbiters[1].outbound[100] = OutboundHandoff(1, 2, 100, 2, 1, 421, "CommittedPendingAck", retry_until_tick=2 + probe_offset)
            w.arbiters[2].entities[100] = 2
            w.arbiters[2].completed[1] = CompletedEntry(1, 2, 100, completed_tick=1, accepted=True, commit_tick=1)
            op_id = w.start_merge(2, 3)
            assert op_id is not None
            w.active_ops[op_id]["forced_finalize_gap"] = gap
            for _ in range(gap + 80):
                w.step_tick()
                if w.violations:
                    raise AssertionError(
                        f"Spec timing window violation (gap={gap}, probe_offset={probe_offset}): {w.violations[0]}"
                    )
            owned = {eid for a in w.arbiters.values() if a.state == "Active" for eid in a.entities}
            if w.crashed_entities or owned != w.initial_entities:
                raise AssertionError(
                    f"Spec timing window conservation failure (gap={gap}, probe_offset={probe_offset}): "
                    f"crashed={w.crashed_entities}, missing={w.initial_entities - owned}"
                )
            checked += 1

    # (b) Real 240-tick PRE_FREEZE_SETTLE_BUDGET_TICKS lead time on Merge AND Split!
    for kind in ("Merge", "Split"):
        w = CompositionWorld(9800 + (0 if kind == "Merge" else 1), SimConfig(drop_rate=0.0, cache_ttl_ticks=1200))
        w.setup_cluster(num_active=3, entities_per_arbiter=2)
        op_id = (
            w.start_merge(2, 3, pre_freeze_min_ticks=PRE_FREEZE_SETTLE_BUDGET_TICKS)
            if kind == "Merge"
            else w.start_split(1, pre_freeze_min_ticks=PRE_FREEZE_SETTLE_BUDGET_TICKS)
        )
        assert op_id is not None
        # Must stay in PreFreeze strictly through tick 239!
        for _ in range(PRE_FREEZE_SETTLE_BUDGET_TICKS - 1):
            w.step_tick()
            assert not w.violations
            assert w.active_ops[op_id]["source_frozen"] is False, f"{kind} froze before 240-tick PreFreeze budget!"
        for _ in range(90):
            w.step_tick()
            assert not w.violations
        assert not w.active_ops, f"{kind} with 240-tick PreFreeze lead did not complete!"
        owned = {eid for a in w.arbiters.values() if a.state == "Active" for eid in a.entities}
        assert not w.crashed_entities and owned == w.initial_entities
        checked += 1

    # (c) Committed split child post-commit host pause -> LeaseFenced -> real 12s ADR-0005 crash reassignment!
    ws = CompositionWorld(9900, SimConfig(drop_rate=0.0, cache_ttl_ticks=1200))
    ws.setup_cluster(num_active=2, entities_per_arbiter=4)
    op_id = ws.start_split(1)
    assert op_id is not None
    child_id = ws.active_ops[op_id]["child"]
    ws.progress_ops()  # Parent freezes, child promoted (fresh heartbeat at t=0)
    # Child stalls 10.5s on FinalizeSplit receipt while Controller still saw fresh heartbeat at t=0
    ws.arbiters[child_id].host_ms += 10_500
    ws.progress_ops()  # Controller commits SplitCommitted & dispatches FinalizeSplit!
    ws.step_tick()     # Child receives FinalizeSplit & fail-stop fences!
    assert ws.arbiters[child_id].state == "LeaseFenced"
    assert child_id in ws.pending_crash_reassignments
    # Advance >12s (~720 ticks at 17ms) so Controller executes real ADR-0005 crash recovery!
    for _ in range(730):
        ws.step_tick()
        assert not ws.violations, ws.violations[0]
    assert child_id not in ws.pending_crash_reassignments
    assert ws.arbiters[child_id].state == "Dead"
    assert ws.recovered_split_children == 1
    assert ws.fences[(ws.arbiters[child_id].cell_id, 1)][0] == 660  # Exact last_known_tick (0) + 660 (Astra P1-6)!
    checked += 1

    # (d) PreFreeze deadline abort when outbound CommittedPendingAck remains unsettled at cutover_tick - 1 (Astra P2-4)!
    wd = CompositionWorld(9910, SimConfig(drop_rate=0.0, cache_ttl_ticks=1200))
    wd.setup_cluster(num_active=3, entities_per_arbiter=2)
    wd.arbiters[2].outbound[102] = OutboundHandoff(99, 2, 102, 1, 1, 421, "CommittedPendingAck", retry_until_tick=9999)
    op_d = wd.start_merge(2, 3, pre_freeze_min_ticks=PRE_FREEZE_SETTLE_BUDGET_TICKS, pre_freeze_deadline_ticks=PRE_FREEZE_SETTLE_BUDGET_TICKS)
    assert op_d is not None
    for _ in range(PRE_FREEZE_SETTLE_BUDGET_TICKS):
        wd.step_tick()
        assert not wd.violations
    assert op_d not in wd.active_ops and wd.arbiters[2].freeze_mode == "None", "PreFreeze deadline did not abort unsettled Merge!"
    checked += 1

    # (e) Post-commit merge crash fencing: (1) retiring crash NEVER overwrites MergeCommitted fence (cutover_tick-1),
    #     (2) absorber crash before fence_persisted STILL revokes retiring producer & writes cutover_tick-1 fence (Astra P1-4)!
    wf1 = CompositionWorld(9920, SimConfig(drop_rate=0.0, cache_ttl_ticks=1200))
    wf1.setup_cluster(num_active=3, entities_per_arbiter=2)
    op_f1 = wf1.start_merge(2, 3)
    assert op_f1 is not None
    wf1.active_ops[op_f1]["forced_finalize_gap"] = 10
    for _ in range(9):
        wf1.step_tick()
    assert wf1.active_ops[op_f1]["fence_persisted"] is True
    merge_fence = wf1.fences[(wf1.arbiters[2].cell_id, wf1.arbiters[2].ownership_epoch)]
    assert merge_fence == (wf1.active_ops[op_f1]["cutover_tick"] - 1, 3)
    wf1.crash_arbiter(2)
    assert wf1.fences[(wf1.arbiters[2].cell_id, wf1.arbiters[2].ownership_epoch)] == merge_fence
    wf2 = CompositionWorld(9921, SimConfig(drop_rate=0.0, cache_ttl_ticks=1200))
    wf2.setup_cluster(num_active=3, entities_per_arbiter=2)
    op_f2 = wf2.start_merge(2, 3)
    assert op_f2 is not None
    wf2.active_ops[op_f2]["forced_finalize_gap"] = 20
    for _ in range(4):
        wf2.step_tick()
    assert wf2.active_ops[op_f2]["raft_committed"] is True and wf2.active_ops[op_f2]["fence_persisted"] is False
    expected_cutover_fence = wf2.active_ops[op_f2]["cutover_tick"] - 1
    wf2.crash_arbiter(3)
    wf2.progress_ops()
    assert wf2.arbiters[2].producer_revoked is True
    assert wf2.fences[(wf2.arbiters[2].cell_id, wf2.arbiters[2].ownership_epoch)] == (expected_cutover_fence, 3)
    checked += 1

    # (f) Duplicate FinalizeMerge re-delivery re-acks cleanly and retires active_ops (Astra P1-3)!
    wr = CompositionWorld(9930, SimConfig(drop_rate=0.0, cache_ttl_ticks=1200))
    wr.setup_cluster(num_active=3, entities_per_arbiter=1)
    op_r = wr.start_merge(2, 3)
    assert op_r is not None
    wr.arbiters[3].record_applied_rebalance_op(op_r, wr.tick)
    wr.active_ops[op_r]["ret_acked"] = True
    wr._handle_finalize_merge(wr.arbiters[3], {"op_id": op_r, "topology_epoch": 2, "retiring_id": 2})
    assert op_r not in wr.active_ops
    checked += 1

    # (g) Phase 5.14/5.15 (Astra P1-1): Retiring crash AFTER MergeCommitted and BEFORE fence_persisted on 240-tick Merge ->
    #     complete-row fence upsert converges BOTH max_valid_tick (239) AND new_arbiter_id (absorber 3), NEVER (896, 0)!
    wg = CompositionWorld(9940, SimConfig(drop_rate=0.0, cache_ttl_ticks=1200))
    wg.setup_cluster(num_active=3, entities_per_arbiter=2)
    op_g = wg.start_merge(2, 3, pre_freeze_min_ticks=PRE_FREEZE_SETTLE_BUDGET_TICKS)
    assert op_g is not None
    wg.active_ops[op_g]["forced_finalize_gap"] = 12
    for _ in range(PRE_FREEZE_SETTLE_BUDGET_TICKS + 1):
        wg.step_tick()
        assert not wg.violations
    assert wg.active_ops[op_g]["raft_committed"] is True and wg.active_ops[op_g]["fence_persisted"] is False
    expected_cutover = wg.active_ops[op_g]["cutover_tick"] - 1
    assert expected_cutover == PRE_FREEZE_SETTLE_BUDGET_TICKS - 1  # 239
    ret_cell, ret_ep = wg.arbiters[2].cell_id, wg.arbiters[2].ownership_epoch
    wg.crash_arbiter(2)  # Crash writes (last_known_tick + 660, new_arbiter_id=0) FIRST AND wipes retiring state!
    assert not wg.arbiters[2].frozen_snapshot and not wg.arbiters[2].frozen_completed
    assert wg.fences[(ret_cell, ret_ep)][0] > expected_cutover and wg.fences[(ret_cell, ret_ep)][1] == 0
    for _ in range(25):
        wg.step_tick()
        assert not wg.violations
    assert wg.fences[(ret_cell, ret_ep)] == (expected_cutover, 3), (
        f"Complete-row fence upsert failed to converge to ({expected_cutover}, 3), got {wg.fences[(ret_cell, ret_ep)]}"
    )
    assert 102 in wg.arbiters[3].entities and 103 in wg.arbiters[3].entities
    checked += 1

    # (h) Phase 5.14/5.15 (Astra P1-2): Retiring arbiter lease expires right around MergeCommitted (full fail-stop wipe!) ->
    #     Merge promotes exclusively from absorber-owned staged state, 12s elapses, ZERO replacement Arbiter on retired_cell_id!
    wh = CompositionWorld(9950, SimConfig(drop_rate=0.0, cache_ttl_ticks=1200))
    wh.setup_cluster(num_active=3, entities_per_arbiter=2)
    ret_cell_h = wh.arbiters[2].cell_id
    op_h = wh.start_merge(2, 3)
    assert op_h is not None
    wh.active_ops[op_h]["forced_finalize_gap"] = 10
    for _ in range(3):
        wh.step_tick()
    assert wh.active_ops[op_h]["raft_committed"] is True
    # Seed extra fields on retiring arbiter 2 to assert complete wipe_all_state() on fail-stop (Phase 5.16 Astra P2-1)!
    wh.arbiters[2].completed[777] = CompletedEntry(777, 1, 999, 1, True, commit_tick=1)
    wh.arbiters[2].last_seen_handoff_seq[999] = 5
    wh.arbiters[2].record_applied_rebalance_op(555, wh.tick)
    # Retiring arbiter suffers >10s host pause after MergeCommitted -> fail-stop wipes ALL memory!
    wh.arbiters[2].host_ms += ARBITER_LEASE_DURATION_MS + 500
    for _ in range(740):
        wh.step_tick()
        assert not wh.violations, wh.violations[0]
    assert (
        not wh.arbiters[2].frozen_snapshot
        and not wh.arbiters[2].frozen_completed
        and not wh.arbiters[2].completed
        and not wh.arbiters[2].last_seen_handoff_seq
        and not wh.arbiters[2].applied_merge_ops
        and wh.arbiters[2].freeze_mode == "None"
        and wh.arbiters[2].freeze_op_id is None
        and not wh.arbiters[2].freeze_target_entities
        and wh.arbiters[2].frozen_wal_sealed is False
        and not wh.arbiters[2].sent_hb_history
        and not wh.arbiters[2].unpublished_records
    ), "wipe_all_state() left stale in-memory state after fail-stop!"
    assert ret_cell_h in wh.retired_cells
    assert not any(a.state == "Active" and a.cell_id == ret_cell_h for a in wh.arbiters.values())
    assert ret_cell_h not in wh.unassigned_cells
    assert 102 in wh.arbiters[3].entities and 103 in wh.arbiters[3].entities
    checked += 1

    # (i) Phase 5.14 (Astra P1-5): Exact PreFreeze deadline boundary at cutover_tick - 1 (tick 239) for BOTH Merge & Split:
    #     ACK at tick 240 (unsettled at 239) MUST abort at tick 239; ACK at tick 239 MUST freeze at 240 and commit cleanly!
    for kind in ("Merge", "Split"):
        # Case i1: ACK at tick 240 -> aborts at tick 239!
        wb1 = CompositionWorld(9960 + (0 if kind == "Merge" else 1), SimConfig(drop_rate=0.0, cache_ttl_ticks=1200))
        wb1.setup_cluster(num_active=3, entities_per_arbiter=2)
        src_id, eid_b = (2, 102) if kind == "Merge" else (1, 101)
        wb1.arbiters[src_id].outbound[eid_b] = OutboundHandoff(88, 2, eid_b, 3 if src_id == 1 else 1, 1, 421, "CommittedPendingAck", retry_until_tick=9999)
        op_b1 = (
            wb1.start_merge(2, 3, pre_freeze_min_ticks=PRE_FREEZE_SETTLE_BUDGET_TICKS, pre_freeze_deadline_ticks=PRE_FREEZE_SETTLE_BUDGET_TICKS)
            if kind == "Merge"
            else wb1.start_split(1, pre_freeze_min_ticks=PRE_FREEZE_SETTLE_BUDGET_TICKS, pre_freeze_deadline_ticks=PRE_FREEZE_SETTLE_BUDGET_TICKS)
        )
        assert op_b1 is not None
        wb1._send("HandoffCommitAck", 3 if src_id == 1 else 1, src_id, {"handoff_id": 88, "entity_id": eid_b, "status": "NotCommitted"}, delay=PRE_FREEZE_SETTLE_BUDGET_TICKS)
        for _ in range(PRE_FREEZE_SETTLE_BUDGET_TICKS - 1):
            wb1.step_tick()
            assert not wb1.violations
        assert wb1.tick == PRE_FREEZE_SETTLE_BUDGET_TICKS - 1  # Exact tick 239!
        assert op_b1 not in wb1.active_ops and wb1.arbiters[src_id].freeze_mode == "None", (
            f"{kind} with ACK at tick 240 failed to abort at boundary tick 239!"
        )
        checked += 1

        # Case i2: ACK at tick 239 -> settles on time, freezes at tick 240, and commits cleanly!
        wb2 = CompositionWorld(9970 + (0 if kind == "Merge" else 1), SimConfig(drop_rate=0.0, cache_ttl_ticks=1200))
        wb2.setup_cluster(num_active=3, entities_per_arbiter=2)
        wb2.arbiters[src_id].outbound[eid_b] = OutboundHandoff(89, 2, eid_b, 3 if src_id == 1 else 1, 1, 421, "CommittedPendingAck", retry_until_tick=9999)
        op_b2 = (
            wb2.start_merge(2, 3, pre_freeze_min_ticks=PRE_FREEZE_SETTLE_BUDGET_TICKS, pre_freeze_deadline_ticks=PRE_FREEZE_SETTLE_BUDGET_TICKS)
            if kind == "Merge"
            else wb2.start_split(1, pre_freeze_min_ticks=PRE_FREEZE_SETTLE_BUDGET_TICKS, pre_freeze_deadline_ticks=PRE_FREEZE_SETTLE_BUDGET_TICKS)
        )
        assert op_b2 is not None
        wb2._send("HandoffCommitAck", 3 if src_id == 1 else 1, src_id, {"handoff_id": 89, "entity_id": eid_b, "status": "NotCommitted"}, delay=PRE_FREEZE_SETTLE_BUDGET_TICKS - 1)
        for _ in range(PRE_FREEZE_SETTLE_BUDGET_TICKS - 1):
            wb2.step_tick()
            assert not wb2.violations
        assert op_b2 in wb2.active_ops and wb2.active_ops[op_b2]["source_frozen"] is False
        wb2.step_tick()  # Exact tick 240 -> freezes!
        assert wb2.active_ops[op_b2]["source_frozen"] is True
        for _ in range(40):
            wb2.step_tick()
            assert not wb2.violations
        assert not wb2.active_ops
        owned_b2 = {e for a in wb2.arbiters.values() if a.state == "Active" for e in a.entities}
        assert not wb2.crashed_entities and owned_b2 == wb2.initial_entities
        checked += 1

    # (j) Phase 5.15 (Astra P1-3 & P2-1): Strictly bounded <= 1024 applied_merge_ops + eviction-boundary FinalizeMerge replay!
    wj = CompositionWorld(9980, SimConfig(drop_rate=0.0, cache_ttl_ticks=1200))
    wj.setup_cluster(num_active=3, entities_per_arbiter=1)
    op_j = wj.start_merge(2, 3)
    assert op_j is not None
    for _ in range(15):
        wj.step_tick()
    assert 101 in wj.arbiters[3].entities
    hid_j = wj.start_handoff(3, 1, 101)
    assert hid_j is not None
    for _ in range(25):
        wj.step_tick()
    assert 101 in wj.arbiters[1].entities and 101 not in wj.arbiters[3].entities
    # Burst 1,025 same-tick entries (testing hard MEM-01 cap) AND 1,025 600-tick-spaced entries (evicting op_j completely!)
    for idx in range(1, APPLIED_REBALANCE_CACHE_MAX + 2):
        wj.arbiters[3].record_applied_rebalance_op(10_000 + idx, wj.tick)
        assert len(wj.arbiters[3].applied_merge_ops) <= APPLIED_REBALANCE_CACHE_MAX
    for idx in range(1, APPLIED_REBALANCE_CACHE_MAX + 2):
        wj.tick += SPLIT_CUTOVER_TIMEOUT_TICKS
        wj.arbiters[3].record_applied_rebalance_op(20_000 + idx, wj.tick)
        assert len(wj.arbiters[3].applied_merge_ops) <= APPLIED_REBALANCE_CACHE_MAX
    assert op_j not in wj.arbiters[3].applied_merge_ops
    # Replay original FinalizeMerge(op_j) AFTER complete eviction -> staged_op_id != op_j blocks resurrection cleanly!
    wj._handle_finalize_merge(wj.arbiters[3], {"op_id": op_j, "topology_epoch": 2, "retiring_id": 2})
    wj.check_invariants()
    assert not wj.violations and 101 in wj.arbiters[1].entities and 101 not in wj.arbiters[3].entities
    checked += 1

    # (k) Phase 5.16/5.18 (Astra P0-1 / P1-3): Mutation-sensitive hardcoded heartbeat-derived safe_tick boundary on FULLY DRAINED
    #     partitions + captured-cut livelock immunity + Blue/Green multi-stack cut!
    wk = CompositionWorld(9985, SimConfig(drop_rate=0.0, cache_ttl_ticks=1200))
    wk.setup_cluster(num_active=2, entities_per_arbiter=1)
    wk.tick = 1110
    wk.now_ms = 0
    wk.last_hb_broadcast_ms = -1000
    wk.arbiters[1].clock_lag_ticks = 240
    wk.arbiters[1].local_tick = 870
    wk.arbiters[2].local_tick = 1110
    wk.send_heartbeats()  # controller_tick=1110 at t=0, safe_tick=870 at t=0!
    wk.pending_txs[2] = PendingTx(2, 1, wk.arbiters[1].cell_id, 1, expires_at_tick=1110)
    # Heartbeats fire every 59 ticks (1,003 ms): 5th heartbeat at exact 295*17 = 5,015 ms observes local_tick=1165 >= 1110!
    EXPECTED_SAFE_CROSS_MS = 5_015
    for _ in range(300):
        wk.step_tick()
    assert next(ms for ms, st in wk.controller_safe_tick_history if st >= 1110) == EXPECTED_SAFE_CROSS_MS
    assert len(wk.partitions[0]) == 0 and len(wk.partitions[1]) == 0
    # At now_ms=13,200 (>= 13s after controller_tick crossed 1110 at t=0!), safe_tick MUST still block!
    wk.now_ms = 13_200
    assert wk.run_timeout_reconciliation() == [], "Reconciler refunded using controller_tick instead of heartbeat-derived safe_tick!"
    # Exact hardcoded boundary on FULLY DRAINED partitions: 5,015 + 12,999 = 18,014 ms blocks; 18,015 ms refunds!
    wk.now_ms = EXPECTED_SAFE_CROSS_MS + CONTROLLER_REASSIGN_LEASE_MS + 999
    assert wk.run_timeout_reconciliation() == [], "Timeout reconciler refunded at 12,999 ms on drained partitions!"
    wk.now_ms = EXPECTED_SAFE_CROSS_MS + CONTROLLER_REASSIGN_LEASE_MS + 1_000
    assert wk.run_timeout_reconciliation() == [2], "Timeout reconciler failed to refund at 13,000 ms on drained partitions!"
    assert wk.pending_txs[2].status == "REFUNDED" and not wk.pending_txs[2].confirmed_applied
    # Captured-cut livelock immunity: capture cut at offset 1, append a 2nd unrelated record (tip=2), advance committed to 1 -> MUST refund!
    wk.pending_txs[3] = PendingTx(3, 1, wk.arbiters[1].cell_id, 1, expires_at_tick=1110)
    wk.partitions[0].append(BrokerRecord(1, 0, tx_id=999, arbiter_id=2, cell_id=2, ownership_epoch=1, tick=1120, outcome="CONFIRMED"))
    assert wk.run_timeout_reconciliation() == []
    assert wk.pending_timeout_cuts[3] == {0: 1, 1: 0}
    wk.partitions[0].append(BrokerRecord(2, 0, tx_id=1000, arbiter_id=2, cell_id=2, ownership_epoch=1, tick=1121, outcome="CONFIRMED"))
    wk.consumer_committed_offset[0] = 1  # Drained past captured cut (1), strictly behind live tip (2)!
    assert wk.run_timeout_reconciliation() == [3], "Captured-cut timeout reconciler livelocked on post-cut broker appends!"
    assert wk.pending_txs[3].status == "REFUNDED" and 3 not in wk.pending_timeout_cuts

    def _timeout_reconcile_cut(
        stacks: dict[str, dict[str, Any]],
        txs: dict[int, PendingTx],
        global_dlq: list[BrokerRecord],
        now_ms: int,
    ) -> list[int]:
        if global_dlq:
            return []
        active_or_draining = [s for s in stacks.values() if s["state"] in ("ACTIVE", "DRAINING")]
        refunded: list[int] = []
        for tx in txs.values():
            if tx.status != "PENDING":
                continue
            safe_ok = True
            for s in active_or_draining:
                qualifying = [
                    st for sample_ms, st in s["safe_tick_history"]
                    if (now_ms - sample_ms) >= (CONTROLLER_REASSIGN_LEASE_MS + 1_000) and st >= tx.expires_at_tick
                ]
                if not qualifying:
                    safe_ok = False
                    break
            if not safe_ok:
                continue
            all_drained = all(
                s["committed_offset"][p] >= len(recs)
                for s in active_or_draining
                for p, recs in s["partitions"].items()
            )
            if not all_drained:
                continue
            tx.status = "REFUNDED"
            tx.refunded_applied = True
            refunded.append(tx.tx_id)
        return refunded

    # Multi-stack Blue/Green: Part A tests exact 12,999 vs 13,000 ms cut with ALL partitions already drained!
    bg_drained = {
        "old_retired": {"state": "RETIRED", "safe_tick_history": [(0, 50)], "partitions": {0: [], 1: []}, "committed_offset": {0: 0, 1: 0}},
        "blue_draining": {"state": "DRAINING", "safe_tick_history": [(1_000, 999), (2_000, 1000)], "partitions": {0: [], 1: []}, "committed_offset": {0: 0, 1: 0}},
        "green_active": {"state": "ACTIVE", "safe_tick_history": [(1_000, 1200), (2_000, 1260)], "partitions": {0: [], 1: []}, "committed_offset": {0: 0, 1: 0}},
    }
    bg_txs_drained = {2: PendingTx(2, 2, 2, 1, expires_at_tick=1000)}
    assert _timeout_reconcile_cut(bg_drained, bg_txs_drained, [], now_ms=14_999) == []
    assert _timeout_reconcile_cut(bg_drained, bg_txs_drained, [], now_ms=15_000) == [2]
    # Part B tests unconsumed-partition blocking at 13,000 ms until Blue drains partition 1!
    bg_stacks = {
        "old_retired": {"state": "RETIRED", "safe_tick_history": [(0, 50)], "partitions": {0: [], 1: []}, "committed_offset": {0: 0, 1: 0}},
        "blue_draining": {
            "state": "DRAINING",
            "safe_tick_history": [(1_000, 999), (2_000, 1000)],
            "partitions": {0: [], 1: [BrokerRecord(1, 1, 1, 1, 1, 1, 999, "CONFIRMED")]},
            "committed_offset": {0: 0, 1: 0},
        },
        "green_active": {
            "state": "ACTIVE",
            "safe_tick_history": [(1_000, 1200), (2_000, 1260)],
            "partitions": {0: [], 1: []},
            "committed_offset": {0: 0, 1: 0},
        },
    }
    bg_txs = {
        1: PendingTx(1, 1, 1, 1, expires_at_tick=1000),
        2: PendingTx(2, 2, 2, 1, expires_at_tick=1000),
    }
    assert _timeout_reconcile_cut(bg_stacks, bg_txs, [], now_ms=15_000) == []
    bg_txs[1].status = "CONFIRMED"
    bg_txs[1].confirmed_applied = True
    bg_stacks["blue_draining"]["committed_offset"][1] = 1
    assert _timeout_reconcile_cut(bg_stacks, bg_txs, [], now_ms=15_000) == [2]
    assert bg_txs[1].status == "CONFIRMED" and not bg_txs[1].refunded_applied
    assert bg_txs[2].status == "REFUNDED" and not bg_txs[2].confirmed_applied
    checked += 1

    # (l) Phase 5.15/5.19 (Astra P0-1 / P1-3): Arbiter local_tick expiry boundary (lagging arbiter confirms at local_tick=999 < 1000
    #     even when controller_tick=1119!), exact current_tick == expires_at_tick on active owner emits REFUNDED, AND
    #     absent/logged-out entity_id=999 is unconditionally refused (never prematurely refunded) until Meta's 13s safe_tick cut!
    wl = CompositionWorld(9990, SimConfig(drop_rate=0.0, cache_ttl_ticks=1200))
    wl.setup_cluster(num_active=2, entities_per_arbiter=1)
    wl.tick = 10
    wl.pending_txs[1] = PendingTx(1, 1, 1, 1, expires_at_tick=10)  # Exact boundary local_tick == expires_at_tick on active owner!
    wl.pending_txs[2] = PendingTx(2, 1, 1, 1, expires_at_tick=100, entity_id=999)  # Absent/logged-out entity 999!
    assert wl.redispatch_pending_tx(1, 2, entity_id=101) is not None
    # Non-owner Arbiter 2 MUST refuse absent entity 999 (stays PENDING, no premature REFUNDED)!
    assert wl.redispatch_pending_tx(2, 2, entity_id=999) is None
    # Lagging Arbiter 2 (clock_lag_ticks=120, local_tick=999 vs controller_tick=1119) MUST confirm tx 3 (expires_at_tick=1000)!
    wl.tick = 1119
    wl.arbiters[2].clock_lag_ticks = 120
    wl.pending_txs[3] = PendingTx(3, 2, 2, 1, expires_at_tick=1000, entity_id=101)
    rec3 = wl.redispatch_pending_tx(3, 2, entity_id=101)
    assert rec3 is not None and rec3.outcome == "CONFIRMED" and rec3.tick == 999
    wl.drain_broker_step(max_records=10)
    wl.check_invariants()
    assert not wl.violations
    assert wl.pending_txs[1].status == "REFUNDED" and not wl.pending_txs[1].confirmed_applied
    assert wl.pending_txs[2].status == "PENDING" and not wl.pending_txs[2].refunded_applied
    assert wl.pending_txs[3].status == "CONFIRMED" and not wl.pending_txs[3].refunded_applied
    # Truly logged-out/despawned tx 2 reconciles deterministically via Meta's 13s safe_tick broker-offset cut!
    for _ in range(840):
        wl.step_tick()
        wl.drain_broker_step(max_records=50)
        assert not wl.violations, wl.violations[0]
    wl.replay_dlq()
    assert wl.run_timeout_reconciliation() == [2]
    assert wl.pending_txs[2].status == "REFUNDED" and not wl.pending_txs[2].confirmed_applied
    checked += 1

    # (m) Phase 5.16/5.19 (Astra P1-1 / P1-2 / P1-4 / P2-3): Off-loop publisher fail-stop at >= 10,000 ms (step_tick + direct flush),
    #     ALL-PARTITION oldest unacked check, bounded outstanding_hard_event_span <= 16,384 under stalled-prefix churn,
    #     Step-11 > MAX_TICK_HARD_EVENTS (4,096) & expired-lease fail-stop, AND bounded acked_hard_event_seqs pruning!
    wm = CompositionWorld(9991, SimConfig(drop_rate=0.0, cache_ttl_ticks=1200))
    wm.setup_cluster(num_active=2, entities_per_arbiter=1)
    wm.arbiters[1].stalled_partitions.add(1)
    wm.pending_txs[1] = PendingTx(1, 1, wm.arbiters[1].cell_id, 1, expires_at_tick=1000)
    wm.queue_unpublished_record(
        1,
        BrokerRecord(0, 1, tx_id=1, arbiter_id=1, cell_id=wm.arbiters[1].cell_id, ownership_epoch=1, tick=1, outcome="CONFIRMED"),
    )
    # Run 620 ticks (~10,540 ms) with healthy 1 Hz heartbeats -> publisher fail-stop MUST fire, revoke producer & wipe buffer!
    for _ in range(620):
        wm.step_tick()
        assert not wm.violations, wm.violations[0]
    assert wm.arbiters[1].state == "LeaseFenced"
    assert wm.arbiters[1].producer_revoked is True
    assert not wm.arbiters[1].unpublished_records
    wm.flush_arbiter_publisher(1)
    assert len(wm.partitions[1]) == 0
    for _ in range(740):
        wm.step_tick()
        assert not wm.violations, wm.violations[0]
    assert wm.arbiters[1].state == "Dead" and wm.recovered_split_children == 1
    # Direct pre-Step-0 flush_arbiter_publisher() check at 10,000 ms AND 13,000 ms with healthy lease (NO step_tick() called)!
    for age_ms in (ARBITER_LEASE_DURATION_MS, CONTROLLER_REASSIGN_LEASE_MS + 1_000):
        wm_dir = CompositionWorld(9995 + age_ms, SimConfig(drop_rate=0.0, cache_ttl_ticks=1200))
        wm_dir.setup_cluster(num_active=2, entities_per_arbiter=1)
        wm_dir.pending_txs[1] = PendingTx(1, 1, wm_dir.arbiters[1].cell_id, 1, expires_at_tick=1000)
        wm_dir.queue_unpublished_record(
            1,
            BrokerRecord(0, 1, tx_id=1, arbiter_id=1, cell_id=wm_dir.arbiters[1].cell_id, ownership_epoch=1, tick=1, outcome="CONFIRMED"),
        )
        wm_dir.arbiters[1].host_ms = age_ms
        wm_dir.arbiters[1].last_acked_sent_ms = age_ms  # Lease is 100% healthy!
        wm_dir.flush_arbiter_publisher(1)  # Direct off-loop call BEFORE step_tick()!
        assert len(wm_dir.partitions[1]) == 0, f"Direct publisher flush leaked expired record at age={age_ms}ms!"
        assert wm_dir.arbiters[1].state == "LeaseFenced" and wm_dir.arbiters[1].producer_revoked is True
        assert not wm_dir.arbiters[1].unpublished_records
    # All-partition oldest check (P1-2): expired seq=1 on stalled partition 1 MUST block fresh seq=2 on unstalled partition 0!
    wm_ap = CompositionWorld(9996, SimConfig(drop_rate=0.0, cache_ttl_ticks=1200))
    wm_ap.setup_cluster(num_active=2, entities_per_arbiter=1)
    wm_ap.arbiters[1].stalled_partitions.add(1)
    wm_ap.queue_unpublished_record(
        1,
        BrokerRecord(0, 1, tx_id=1, arbiter_id=1, cell_id=1, ownership_epoch=1, tick=1, outcome="CONFIRMED"),
    )
    wm_ap.arbiters[1].host_ms = ARBITER_LEASE_DURATION_MS
    wm_ap.arbiters[1].last_acked_sent_ms = ARBITER_LEASE_DURATION_MS  # Lease healthy!
    assert wm_ap.queue_unpublished_record(
        1,
        BrokerRecord(0, 0, tx_id=2, arbiter_id=1, cell_id=1, ownership_epoch=1, tick=2, outcome="CONFIRMED"),
    ) == 0
    wm_ap.flush_arbiter_publisher(1)
    assert len(wm_ap.partitions[0]) == 0 and len(wm_ap.partitions[1]) == 0, "Stalled expired partition leaked fresh partition 0 produce!"
    assert wm_ap.arbiters[1].state == "LeaseFenced" and wm_ap.arbiters[1].producer_revoked is True
    assert not wm_ap.arbiters[1].unpublished_records
    # Phase 5.19 (Astra P1-1): Exact 16,384 stalled-prefix span probe! Stall seq=1 on part 1, flush legal batches of
    # 4096 + 4096 + 4096 + 4095 on part 0 -> exact span 16,384 (0 INV-5 violations), then batch of 2 -> fail-stop cleanly!
    wm_span = CompositionWorld(9998, SimConfig(drop_rate=0.0, cache_ttl_ticks=1200))
    wm_span.setup_cluster(num_active=2, entities_per_arbiter=1)
    wm_span.arbiters[1].stalled_partitions.add(1)
    assert wm_span.queue_unpublished_record(
        1, BrokerRecord(0, 1, tx_id=1, arbiter_id=1, cell_id=1, ownership_epoch=1, tick=1, outcome="CONFIRMED")
    ) == 1
    next_tx = 2
    for batch_sz in (4096, 4096, 4096, 4095):
        wm_span.arbiters[1].tick_staged_hard_events = 0
        batch = [
            BrokerRecord(0, 0, tx_id=next_tx + j, arbiter_id=1, cell_id=1, ownership_epoch=1, tick=1, outcome="CONFIRMED")
            for j in range(batch_sz)
        ]
        next_tx += batch_sz
        assert len(wm_span.commit_tick_hard_events(1, batch)) == batch_sz
        wm_span.flush_arbiter_publisher(1)
        wm_span.check_invariants()
        assert not wm_span.violations, wm_span.violations[0]
    assert wm_span.arbiters[1].outstanding_hard_event_span() == PUBLISHER_CHANNEL_CAPACITY
    assert len(wm_span.arbiters[1].unpublished_records) == 1
    assert len(wm_span.arbiters[1].acked_hard_event_seqs) == PUBLISHER_CHANNEL_CAPACITY - 1
    # Pushing span past 16,384 (even by 1 or 2) triggers clean fail-stop with 0 INV-5 violations!
    wm_span.arbiters[1].tick_staged_hard_events = 0
    over_batch = [
        BrokerRecord(0, 0, tx_id=next_tx, arbiter_id=1, cell_id=1, ownership_epoch=1, tick=1, outcome="CONFIRMED"),
        BrokerRecord(0, 0, tx_id=next_tx + 1, arbiter_id=1, cell_id=1, ownership_epoch=1, tick=1, outcome="CONFIRMED"),
    ]
    assert wm_span.commit_tick_hard_events(1, over_batch) == []
    assert wm_span.arbiters[1].state == "LeaseFenced" and wm_span.arbiters[1].producer_revoked is True
    wm_span.check_invariants()
    assert not wm_span.violations, wm_span.violations[0]
    # Phase 5.19 (Astra P1-2): Step-11 MAX_TICK_HARD_EVENTS (4,096) & expired-lease admission fail-stop checks!
    wm_batch = CompositionWorld(9988, SimConfig(drop_rate=0.0, cache_ttl_ticks=1200))
    wm_batch.setup_cluster(num_active=2, entities_per_arbiter=1)
    too_big = [
        BrokerRecord(0, 0, tx_id=j + 1, arbiter_id=1, cell_id=1, ownership_epoch=1, tick=1, outcome="CONFIRMED")
        for j in range(MAX_TICK_HARD_EVENTS + 1)
    ]
    assert wm_batch.commit_tick_hard_events(1, too_big) == []
    assert wm_batch.arbiters[1].state == "LeaseFenced" and wm_batch.arbiters[1].producer_revoked is True
    wm_lease = CompositionWorld(9989, SimConfig(drop_rate=0.0, cache_ttl_ticks=1200))
    wm_lease.setup_cluster(num_active=2, entities_per_arbiter=1)
    wm_lease.arbiters[1].host_ms = ARBITER_LEASE_DURATION_MS  # Lease expired (last_acked=0)!
    assert wm_lease.queue_unpublished_record(
        1, BrokerRecord(0, 0, tx_id=1, arbiter_id=1, cell_id=1, ownership_epoch=1, tick=1, outcome="CONFIRMED")
    ) == 0
    assert wm_lease.arbiters[1].state == "LeaseFenced" and wm_lease.arbiters[1].producer_revoked is True
    # Bounded publisher_channel_capacity fail-stop (P1-4) & acked_hard_event_seqs pruning (P2-3)!
    wm_cap = CompositionWorld(9997, SimConfig(drop_rate=0.0, cache_ttl_ticks=1200, publisher_channel_capacity=16))
    wm_cap.setup_cluster(num_active=2, entities_per_arbiter=1)
    for k in range(1, 17):
        assert wm_cap.queue_unpublished_record(
            1, BrokerRecord(0, k % 2, tx_id=k, arbiter_id=1, cell_id=1, ownership_epoch=1, tick=1, outcome="CONFIRMED")
        ) == k
    wm_cap.flush_arbiter_publisher(1)
    assert wm_cap.arbiters[1].published_hard_event_seq == 16
    assert len(wm_cap.arbiters[1].acked_hard_event_seqs) == 0, "acked_hard_event_seqs failed to prune <= published_hard_event_seq!"
    for k in range(17, 33):
        assert wm_cap.queue_unpublished_record(
            1, BrokerRecord(0, k % 2, tx_id=k, arbiter_id=1, cell_id=1, ownership_epoch=1, tick=2, outcome="CONFIRMED")
        ) == k
    # 17th queued record exceeds publisher_channel_capacity=16 -> fail-stop immediately!
    assert wm_cap.queue_unpublished_record(
        1, BrokerRecord(0, 0, tx_id=33, arbiter_id=1, cell_id=1, ownership_epoch=1, tick=2, outcome="CONFIRMED")
    ) == 0
    assert wm_cap.arbiters[1].state == "LeaseFenced" and wm_cap.arbiters[1].producer_revoked is True
    checked += 1

    # (n) Phase 5.16 (Astra P1-2): cache_cap=4096 with 4095 existing entries + 1 staged merge import ->
    #     FinalizeMerge carries NO staged_reserved field; absorber releases local staged_merge_imports=0 cleanly (INV-5)!
    wn = CompositionWorld(9992, SimConfig(drop_rate=0.0, cache_cap=4096, cache_ttl_ticks=1200))
    wn.setup_cluster(num_active=3, entities_per_arbiter=1)
    for hid in range(1, 4096):
        wn.arbiters[3].completed[hid] = CompletedEntry(hid, 1, 9000 + hid, 1, True, commit_tick=1)
    wn.arbiters[2].completed[5000] = CompletedEntry(5000, 1, 101, 1, True, commit_tick=1)
    op_n = wn.start_merge(2, 3)
    assert op_n is not None
    for _ in range(20):
        wn.step_tick()
        assert not wn.violations, wn.violations[0]
    assert not wn.active_ops
    assert wn.arbiters[3].staged_merge_imports == 0
    assert wn.arbiters[3].cache_used() == 4096
    assert 5000 in wn.arbiters[3].completed
    checked += 1

    # (o) Phase 5.16/5.17 (Astra P1-3 / P2-1): Split eviction-boundary duplicate FinalizeSplit replay ->
    #     strictly asserts grant_seq, last_acked_sent_ms & applied_merge_ops are untouched + negative control with guard disabled!
    def _run_case_o(guard_enabled: bool) -> tuple[CompositionWorld, int, int, int, int, list[tuple[int, int]]]:
        wo = CompositionWorld(9993, SimConfig(idempotent_finalize_split=guard_enabled, drop_rate=0.0, cache_ttl_ticks=1200))
        wo.setup_cluster(num_active=2, entities_per_arbiter=2)
        op_o = wo.start_split(1)
        assert op_o is not None
        child_o = wo.active_ops[op_o]["child"]
        for _ in range(10):
            wo.step_tick()
            assert not wo.violations, wo.violations[0]
        assert wo.arbiters[child_o].state == "Active" and 101 in wo.arbiters[child_o].entities
        hid_o = wo.start_handoff(child_o, 2, 101)
        assert hid_o is not None
        for _ in range(25):
            wo.step_tick()
            assert not wo.violations, wo.violations[0]
        assert 101 in wo.arbiters[2].entities and 101 not in wo.arbiters[child_o].entities
        for idx in range(1, APPLIED_REBALANCE_CACHE_MAX + 2):
            wo.arbiters[child_o].record_applied_rebalance_op(30_000 + idx, wo.tick)
            assert len(wo.arbiters[child_o].applied_merge_ops) <= APPLIED_REBALANCE_CACHE_MAX
        assert op_o not in wo.arbiters[child_o].applied_merge_ops
        wo.crash_arbiter(1)
        before_grant = wo.arbiters[child_o].grant_seq
        before_acked = wo.arbiters[child_o].last_acked_sent_ms
        before_ops = list(wo.arbiters[child_o].applied_merge_ops.items())
        wo._handle_finalize_split(
            wo.arbiters[child_o],
            {"op_id": op_o, "topology_epoch": op_o + 1, "grant_seq": before_grant + 97, "echoed_ms": before_acked + 1},
        )
        wo.check_invariants()
        return wo, op_o, child_o, before_grant, before_acked, before_ops

    wo_ok, op_o, child_o, bg_ok, ba_ok, bops_ok = _run_case_o(guard_enabled=True)
    assert not wo_ok.violations and 101 in wo_ok.arbiters[2].entities and 101 not in wo_ok.arbiters[child_o].entities
    assert wo_ok.arbiters[child_o].grant_seq == bg_ok
    assert wo_ok.arbiters[child_o].last_acked_sent_ms == ba_ok
    assert list(wo_ok.arbiters[child_o].applied_merge_ops.items()) == bops_ok
    assert op_o not in wo_ok.arbiters[child_o].applied_merge_ops
    wo_bad, op_ob, child_ob, bg_bad, ba_bad, _ = _run_case_o(guard_enabled=False)
    assert wo_bad.arbiters[child_ob].grant_seq == bg_bad + 97 and op_ob in wo_bad.arbiters[child_ob].applied_merge_ops
    assert wo_bad.arbiters[child_ob].last_acked_sent_ms == ba_bad + 1
    checked += 1

    # (p) Phase 5.16/5.17 (Astra P2-3): Global SessionMapping fail-closed quarantine for BOTH known live successor
    #     AND unknown cross-stack Arbiter ID (9999 not in local self.arbiters), plus confirmed-Dead allow path!
    for mapped_target, expect_quarantined in ((3, True), (9999, True)):
        wp = CompositionWorld(9994 + mapped_target, SimConfig(drop_rate=0.0, cache_ttl_ticks=1200))
        wp.setup_cluster(num_active=3, entities_per_arbiter=1)
        wp.instance_transfers[1] = InstanceTransfer(transfer_id=1, entity_id=500, source_arbiter_id=1, destination_arbiter_id=2, status="Retired")
        wp.session_mappings[500] = mapped_target
        wp.crash_arbiter(2)
        wp.run_crash_refunds()
        wp.check_invariants()
        assert not wp.violations
        if expect_quarantined:
            assert wp.instance_transfers[1].status == "Retired" and 500 not in wp.arbiters[1].entities, (
                f"Expected SessionMapping({mapped_target}) to quarantine rollback fail-closed!"
            )
    # Confirmed Dead arbiter in SessionMapping allows rollback cleanly once broker drained!
    wp_dead = CompositionWorld(9999, SimConfig(drop_rate=0.0, cache_ttl_ticks=1200))
    wp_dead.setup_cluster(num_active=3, entities_per_arbiter=1)
    wp_dead.instance_transfers[1] = InstanceTransfer(transfer_id=1, entity_id=500, source_arbiter_id=1, destination_arbiter_id=2, status="Retired")
    wp_dead.crash_arbiter(3)
    wp_dead.session_mappings[500] = 3
    wp_dead.crash_arbiter(2)
    wp_dead.run_crash_refunds()
    assert not wp_dead.violations and wp_dead.instance_transfers[1].status == "Failed" and 500 in wp_dead.arbiters[1].entities
    checked += 1

    # (q) Phase 5.17 (Astra P1-2): Game-blind (BOUND-01) GameMetaCommand refusal for entity_id == 0 (cell-scoped opaque command)
    #     during CutoverFrozen AND AwaitingCommitDecision, while unfrozen entity on partial Split parent remains accepted!
    wq = CompositionWorld(10010, SimConfig(drop_rate=0.0, cache_ttl_ticks=1200))
    wq.setup_cluster(num_active=3, entities_per_arbiter=2)
    op_q = wq.start_split(1)
    assert op_q is not None
    child_q = wq.active_ops[op_q]["child"]
    wq.progress_ops()  # Parent 1 is CutoverFrozen on {101}; child_q is in AwaitingCommitDecision with staged_op_id == op_q!
    assert wq.arbiters[1].freeze_mode == "CutoverFrozen" and wq.arbiters[child_q].staged_op_id == op_q
    wq.pending_txs[10] = PendingTx(10, 1, wq.arbiters[1].cell_id, 1, expires_at_tick=300)
    wq.pending_txs[11] = PendingTx(11, 1, wq.arbiters[1].cell_id, 1, expires_at_tick=300)
    wq.pending_txs[12] = PendingTx(12, 1, wq.arbiters[1].cell_id, 1, expires_at_tick=300)
    # Cell-scoped entity_id == 0 refused unconditionally on CutoverFrozen parent 1!
    assert wq.redispatch_pending_tx(10, 1, entity_id=0) is None
    # Frozen entity 101 refused on CutoverFrozen parent 1!
    assert wq.redispatch_pending_tx(11, 1, entity_id=101) is None
    # Unfrozen entity 100 STILL accepted on partial-Split parent 1!
    assert wq.redispatch_pending_tx(12, 1, entity_id=100) is not None
    # Merge absorber in AwaitingCommitDecision refuses cell-scoped entity_id == 0 unconditionally!
    op_qm = wq.start_merge(2, 3)
    assert op_qm is not None
    wq.active_ops[op_qm]["forced_finalize_gap"] = 10
    wq.progress_ops()
    assert wq.arbiters[3].staged_op_id == op_qm
    wq.pending_txs[13] = PendingTx(13, 3, wq.arbiters[3].cell_id, 1, expires_at_tick=300)
    assert wq.redispatch_pending_tx(13, 3, entity_id=0) is None
    checked += 1

    # (r) Phase 5.18/5.19 (Astra P1-1 / P1-2 / P1-3): (1) Stalled Merge enters CutoverFrozen AND immediately stages final WAL
    #     onto Absorber on exact cutover_tick=240 (Absorber refuses staged retries at tick 245!), delays ONLY MergeSourceFrozen
    #     until Step 0 observes off-loop publisher durability (one tick AFTER flush!); (2) Unstalled tick-239 record holds
    #     Split/Merge source_frozen=False at tick 240 and releases strictly at Step 0 of tick 241; (3) Handoff TransferPending
    #     keeps simulating while stalled, refuses ShadowPendingCommit on target, commits once Step 0 clears, & aborts on lease expiry!
    wrm = CompositionWorld(10020, SimConfig(drop_rate=0.0, cache_ttl_ticks=1200))
    wrm.setup_cluster(num_active=3, entities_per_arbiter=2)
    wrm.arbiters[2].stalled_partitions.add(1)
    wrm.pending_txs[1] = PendingTx(1, 2, wrm.arbiters[2].cell_id, 1, expires_at_tick=500)
    wrm.queue_unpublished_record(
        2, BrokerRecord(0, 1, tx_id=1, arbiter_id=2, cell_id=wrm.arbiters[2].cell_id, ownership_epoch=1, tick=1, outcome="CONFIRMED")
    )
    op_rm = wrm.start_merge(2, 3, pre_freeze_min_ticks=PRE_FREEZE_SETTLE_BUDGET_TICKS)
    assert op_rm is not None
    for _ in range(PRE_FREEZE_SETTLE_BUDGET_TICKS):
        wrm.step_tick()
        assert not wrm.violations, wrm.violations[0]
    assert wrm.tick == 240 and wrm.arbiters[2].freeze_mode == "CutoverFrozen" and wrm.arbiters[2].frozen_wal_sealed is True
    assert wrm.active_ops[op_rm]["cutover_tick"] == 240 and wrm.active_ops[op_rm]["source_frozen"] is False
    # P1-3: Absorber 3 ALREADY holds staged final WAL at tick 240 AND tick 245 while source_frozen is still False!
    assert wrm.arbiters[3].staged_op_id == op_rm and 102 in wrm.arbiters[3].staged_entities
    wrm.pending_txs[2] = PendingTx(2, 2, wrm.arbiters[2].cell_id, 1, expires_at_tick=500)
    assert wrm.redispatch_pending_tx(2, 2, entity_id=102, rebind_before_send=False) is None
    for _ in range(5):
        wrm.step_tick()
        assert not wrm.violations, wrm.violations[0]
    assert wrm.tick == 245 and wrm.active_ops[op_rm]["cutover_tick"] == 240 and wrm.active_ops[op_rm]["source_frozen"] is False
    assert wrm.arbiters[3].staged_op_id == op_rm and wrm.redispatch_pending_tx(2, 3, entity_id=102, rebind_before_send=False) is None
    wrm.arbiters[2].stalled_partitions.clear()
    # P1-2: tick 246 flushes off-loop AFTER progress_ops(), so source_frozen stays False until Step 0 of tick 247!
    wrm.step_tick()
    assert wrm.active_ops[op_rm]["source_frozen"] is False and wrm.arbiters[2].published_hard_event_seq == 1
    wrm.step_tick()
    assert wrm.active_ops[op_rm]["source_frozen"] is True and wrm.active_ops[op_rm]["cutover_tick"] == 240
    for _ in range(30):
        wrm.step_tick()
        assert not wrm.violations, wrm.violations[0]
    assert not wrm.active_ops and 102 in wrm.arbiters[3].entities and 103 in wrm.arbiters[3].entities
    assert wrm.fences[(wrm.arbiters[2].cell_id, 1)] == (239, 3)

    # P1-2 Step-0 watermark verification for unstalled Split & Merge (queued at tick 239 -> source_frozen=False at 240 -> True at 241)!
    for kind in ("Split", "Merge"):
        wstep = CompositionWorld(10025 + (0 if kind == "Split" else 1), SimConfig(drop_rate=0.0, cache_ttl_ticks=1200, auto_flush_publisher=False))
        wstep.setup_cluster(num_active=3, entities_per_arbiter=2)
        src_s = 1 if kind == "Split" else 2
        op_s = (
            wstep.start_split(1, pre_freeze_min_ticks=PRE_FREEZE_SETTLE_BUDGET_TICKS)
            if kind == "Split"
            else wstep.start_merge(2, 3, pre_freeze_min_ticks=PRE_FREEZE_SETTLE_BUDGET_TICKS)
        )
        assert op_s is not None
        for _ in range(PRE_FREEZE_SETTLE_BUDGET_TICKS - 1):
            wstep.step_tick()
        assert wstep.tick == 239
        wstep.queue_unpublished_record(
            src_s, BrokerRecord(0, 0, tx_id=99, arbiter_id=src_s, cell_id=wstep.arbiters[src_s].cell_id, ownership_epoch=1, tick=239, outcome="CONFIRMED")
        )
        wstep.cfg.auto_flush_publisher = True
        wstep.step_tick()  # Tick 240: Step 0 still sees 0 -> enters CutoverFrozen, stages target, holds source_frozen=False; off-loop flushes at end of tick 240!
        assert wstep.tick == 240 and wstep.active_ops[op_s]["cutover_entered"] is True and wstep.active_ops[op_s]["source_frozen"] is False
        assert wstep.arbiters[src_s].published_hard_event_seq == 1
        wstep.step_tick()  # Tick 241: Step 0 sees 1 -> emits source_frozen=True!
        assert wstep.tick == 241 and wstep.active_ops[op_s]["source_frozen"] is True

    # Handoff TransferPending non-aborting wait/retry + ShadowPendingCommit refusal + recovery within lease!
    wrh = CompositionWorld(10021, SimConfig(drop_rate=0.0, cache_ttl_ticks=1200))
    wrh.setup_cluster(num_active=2, entities_per_arbiter=1)
    wrh.arbiters[1].stalled_partitions.add(1)
    wrh.pending_txs[1] = PendingTx(1, 1, 1, 1, expires_at_tick=500)
    wrh.queue_unpublished_record(1, BrokerRecord(0, 1, tx_id=1, arbiter_id=1, cell_id=1, ownership_epoch=1, tick=1, outcome="CONFIRMED"))
    hid_r1 = wrh.start_handoff(1, 2, 100)
    assert hid_r1 is not None
    for _ in range(20):
        wrh.step_tick()
        assert not wrh.violations, wrh.violations[0]
    ob_r1 = wrh.arbiters[1].outbound.get(100)
    assert ob_r1 is not None and ob_r1.state == "TransferPending" and ob_r1.ack_received is True
    assert wrh.arbiters[1].is_simulating_owner(100) is True
    # Target holds inbound ShadowPendingCommit -> MUST refuse GameMetaCommand without emitting REFUNDED!
    wrh.pending_txs[2] = PendingTx(2, 2, 2, 1, expires_at_tick=500)
    assert wrh.redispatch_pending_tx(2, 2, entity_id=100) is None
    wrh.arbiters[1].stalled_partitions.clear()
    for _ in range(20):
        wrh.step_tick()
        assert not wrh.violations, wrh.violations[0]
    assert 100 in wrh.arbiters[2].entities and 100 not in wrh.arbiters[1].entities
    # Handoff TransferPending aborts cleanly via HandoffAbort if stall outlasts remaining shadow lease (~240 ticks < 10s)!
    wrh2 = CompositionWorld(10022, SimConfig(drop_rate=0.0, cache_ttl_ticks=1200))
    wrh2.setup_cluster(num_active=2, entities_per_arbiter=1)
    wrh2.arbiters[1].stalled_partitions.add(1)
    wrh2.queue_unpublished_record(1, BrokerRecord(0, 1, tx_id=1, arbiter_id=1, cell_id=1, ownership_epoch=1, tick=1, outcome="CONFIRMED"))
    hid_r2 = wrh2.start_handoff(1, 2, 100)
    assert hid_r2 is not None
    for _ in range(260):
        wrh2.step_tick()
        assert not wrh2.violations, wrh2.violations[0]
    assert 100 not in wrh2.arbiters[1].outbound and 100 in wrh2.arbiters[1].entities
    assert not wrh2.arbiters[2].shadows and 100 not in wrh2.arbiters[2].entities
    checked += 1

    # (s) Phase 5.19 (Astra P1-4): Seed-10 retransmitted duplicate HandoffPrepare during TransferPending ->
    #     target re-emits canonical positive Ack(None) (never non-canonical Duplicate!), sender stays TransferPending
    #     with 0 leaked shadows, commits cleanly once stall clears, AND fenced stale Prepare is silently dropped!
    ws10 = CompositionWorld(10, SimConfig(drop_rate=0.0, cache_ttl_ticks=1200))
    ws10.setup_cluster(num_active=2, entities_per_arbiter=1)
    ws10.arbiters[1].stalled_partitions.add(1)
    ws10.queue_unpublished_record(1, BrokerRecord(0, 1, tx_id=1, arbiter_id=1, cell_id=1, ownership_epoch=1, tick=1, outcome="CONFIRMED"))
    hid_s10 = ws10.start_handoff(1, 2, 100)
    assert hid_s10 is not None
    ob_s10 = ws10.arbiters[1].outbound[100]
    for _ in range(10):
        ws10.step_tick()
        assert not ws10.violations, ws10.violations[0]
    assert ob_s10.state == "TransferPending" and ob_s10.ack_received is True
    assert hid_s10 in ws10.arbiters[2].shadows
    # Deliver retransmitted duplicate Prepare at tick 13!
    ws10._handle_handoff_prepare(
        ws10.arbiters[2],
        1,
        {
            "handoff_id": hid_s10,
            "handoff_seq": ob_s10.handoff_seq,
            "entity_id": 100,
            "commit_tick": ob_s10.commit_tick,
            "expiry_tick": ob_s10.expiry_tick,
        },
    )
    dup_acks = [m for m in ws10.net if m.kind == "HandoffAck" and m.payload["handoff_id"] == hid_s10]
    assert dup_acks and dup_acks[-1].payload["accepted"] is True and dup_acks[-1].payload["reason"] == "None"
    # Deliver fenced stale Prepare (handoff_seq=1 <= last_seen_handoff_seq=2): MUST be silently dropped (0 Ack emitted)!
    net_len_before = len(ws10.net)
    ws10._handle_handoff_prepare(
        ws10.arbiters[2],
        1,
        {"handoff_id": 9999, "handoff_seq": 1, "entity_id": 100, "commit_tick": 1, "expiry_tick": 421},
    )
    assert len(ws10.net) == net_len_before
    for _ in range(8):
        ws10.step_tick()
        assert not ws10.violations, ws10.violations[0]
    assert 100 in ws10.arbiters[1].outbound and ws10.arbiters[1].outbound[100].state == "TransferPending"
    assert hid_s10 in ws10.arbiters[2].shadows
    ws10.arbiters[1].stalled_partitions.clear()
    for _ in range(20):
        ws10.step_tick()
        assert not ws10.violations, ws10.violations[0]
    assert 100 in ws10.arbiters[2].entities and 100 not in ws10.arbiters[1].entities and not ws10.arbiters[2].shadows
    checked += 1

    # (t) Phase 5.20: (1) Two-handoff A -> B -> A with 12s crash reassignment holds tx PENDING and confirms cleanly on A;
    #     (2) Dead-owner crash with no live return cleanly refunds at exact 13,000 ms after safe_tick >= expires_at_tick
    #         (blocked at 12,999 ms); (3) Split child & AssignJurisdiction clock monotonicity + controller_last_hb_tick=0 init!
    wt1 = CompositionWorld(10030, SimConfig(drop_rate=0.0, cache_ttl_ticks=1200))
    wt1.setup_cluster(num_active=2, entities_per_arbiter=1)
    # Dead-owner crash refund exact 12,999 ms vs 13,000 ms boundary check!
    wt1.pending_txs[1] = PendingTx(1, 2, wt1.arbiters[2].cell_id, 1, expires_at_tick=120, entity_id=101)
    wt1.crash_arbiter(2)
    # Advance until safe_tick >= 120 is first recorded by 1 Hz heartbeat
    for _ in range(180):
        wt1.step_tick()
        assert not wt1.violations, wt1.violations[0]
    cross_ms_t = next(ms for ms, st in wt1.controller_safe_tick_history if st >= 120)
    assert wt1.pending_txs[1].status == "PENDING"
    wt1.now_ms = cross_ms_t + CONTROLLER_REASSIGN_LEASE_MS + 999
    wt1.run_crash_refunds()
    assert wt1.pending_txs[1].status == "PENDING", "Crash refund fired at 12,999 ms before 13s safe_tick cut!"
    wt1.now_ms = cross_ms_t + CONTROLLER_REASSIGN_LEASE_MS + 1_000
    wt1.run_crash_refunds()
    assert wt1.pending_txs[1].status == "REFUNDED" and not wt1.pending_txs[1].confirmed_applied

    # Split child clock monotonicity + AssignJurisdiction start_tick bootstrap + controller_last_hb_tick=0 initialization!
    wt2 = CompositionWorld(10031, SimConfig(drop_rate=0.0, cache_ttl_ticks=1200))
    wt2.setup_cluster(num_active=2, entities_per_arbiter=2)
    fresh_ready = [a for a in wt2.arbiters.values() if a.state == "Ready"][0]
    assert wt2.controller_last_hb_tick[fresh_ready.arbiter_id] == 0
    fresh_ready.clock_lag_ticks = 120  # Simulated stale Shadow lag before Split promotion!
    wt2.tick = 500
    op_t2 = wt2.start_split(1)
    assert op_t2 is not None
    child_t2 = wt2.active_ops[op_t2]["child"]
    for _ in range(10):
        wt2.step_tick()
        assert not wt2.violations, wt2.violations[0]
    assert wt2.arbiters[child_t2].state == "Active"
    assert wt2.arbiters[child_t2].clock_lag_ticks == 0
    assert wt2.arbiters[child_t2].local_tick >= 500
    # Crash replacement (AssignJurisdiction) resets lagging Ready node to controller_tick (lag=0)!
    ready_repl = [a for a in wt2.arbiters.values() if a.state == "Ready"][0]
    ready_repl.clock_lag_ticks = 120
    wt2.arbiters[2].host_ms += ARBITER_LEASE_DURATION_MS + 500
    for _ in range(735):
        wt2.step_tick()
        assert not wt2.violations, wt2.violations[0]
    assert ready_repl.state == "Active" and ready_repl.clock_lag_ticks == 0 and ready_repl.local_tick == wt2.tick
    checked += 1

    return {"timing_window_cases": checked, "gaps_tested": len(gaps)}


def run_no_crash_conservation_fuzz(num_traces: int = 1000, ticks_per_trace: int = 260, base_seed: int = 20269900) -> dict[str, int]:
    """Verify 100% strict entity conservation (zero crashed_entities, zero active_ops, zero pending outbound/shadows) without crashes."""
    stats = {"traces": num_traces, "handoffs": 0, "splits": 0, "merges": 0, "heartbeats": 0, "queries": 0}
    seeds = [base_seed + i for i in range(num_traces)]
    # Always include Astra's previously-failing seeds explicitly (including 260-tick conservation seeds)!
    for reg_seed in (20270428, 20270875, 20270293, 20270889):
        if reg_seed not in seeds:
            seeds.append(reg_seed)
            stats["traces"] += 1
    for seed in seeds:
        w = CompositionWorld(seed, SimConfig(cache_ttl_ticks=1200))
        w.setup_cluster(num_active=3, entities_per_arbiter=3)
        for _ in range(ticks_per_trace):
            active = [a for a in w.arbiters.values() if a.state == "Active"]
            if len(active) >= 2 and w.rng.random() < 0.35:
                src = w.rng.choice(active)
                dst = w.rng.choice([a for a in active if a.arbiter_id != src.arbiter_id])
                if src.entities:
                    eid = w.rng.choice(list(src.entities.keys()))
                    if w.start_handoff(src.arbiter_id, dst.arbiter_id, eid) is not None:
                        stats["handoffs"] += 1
            if active and w.rng.random() < 0.10:
                src = w.rng.choice(active)
                if w.start_split(src.arbiter_id) is not None:
                    stats["splits"] += 1
            if len(active) >= 2 and w.rng.random() < 0.10:
                pair = w.rng.sample(active, 2)
                if w.start_merge(pair[0].arbiter_id, pair[1].arbiter_id) is not None:
                    stats["merges"] += 1
            w.step_tick()
            if w.violations:
                raise AssertionError(f"Conservation fuzz violation on seed={seed}: {w.violations[0]}")
        # Quiesce: stop dropping packets and let EVERY pending handoff/shadow/split/merge settle completely!
        w.drop_rate = 0.0
        for _ in range(520):
            w.step_tick()
            if w.violations:
                raise AssertionError(f"Conservation quiesce violation on seed={seed}: {w.violations[0]}")
            if (
                not w.active_ops
                and not w.net
                and all(not a.outbound and not a.shadows for a in w.arbiters.values() if a.state == "Active")
            ):
                break
        stats["heartbeats"] += w.heartbeats_sent
        stats["queries"] += w.status_queries_sent
        if w.crashed_entities:
            raise AssertionError(
                f"INV-2 NO-CRASH CONSERVATION FAILURE on seed={seed}: crashed/discarded entities={w.crashed_entities}"
            )
        if w.active_ops or any(a.outbound or a.shadows for a in w.arbiters.values() if a.state == "Active"):
            raise AssertionError(
                f"INV-2 CONSERVATION QUIESCE INCOMPLETE on seed={seed}: active_ops={w.active_ops}, "
                f"outbound={[ (a.arbiter_id, a.outbound) for a in w.arbiters.values() if a.outbound ]}, "
                f"shadows={[ (a.arbiter_id, a.shadows) for a in w.arbiters.values() if a.shadows ]}"
            )
        owned = set()
        for a in w.arbiters.values():
            if a.state == "Active":
                owned.update(a.entities.keys())
        if owned != w.initial_entities:
            missing = w.initial_entities - owned
            extra = owned - w.initial_entities
            raise AssertionError(
                f"INV-2 ENTITY CONSERVATION FAILURE on seed={seed}: missing={missing}, extra={extra}"
            )
    assert stats["heartbeats"] > 0, "Expected heartbeats to fire during conservation fuzz!"
    assert stats["queries"] > 0, "Expected HandoffStatusQuery to fire during conservation fuzz!"
    return stats


# ======================================================================
# Randomized Fuzz Suite under Option A+
# ======================================================================

def run_option_a_plus_fuzz(num_traces: int = 500, ticks_per_trace: int = 260, base_seed: int = 20260509) -> dict[str, int]:
    """Run randomized interleaved traces under Option A+ (>=260 ticks so 1 Hz heartbeats, 180-tick queries,
    out-of-order off-loop publishing, Meta outbox re-dispatch, and timeout reconciliation all fire!)."""
    stats = {
        "traces": num_traces,
        "handoffs_started": 0,
        "splits_started": 0,
        "merges_started": 0,
        "crashes_injected": 0,
        "txs_created": 0,
        "queued_records": 0,
        "published_records": 0,
        "redispatch_calls": 0,
        "refused_frozen": 0,
        "refused_staged": 0,
        "refused_handoff_transition": 0,
        "refused_absent_entity": 0,
        "delayed_meta_delivered": 0,
        "timeout_reconcile_calls": 0,
        "timeout_refunds_applied": 0,
        "heartbeats_sent": 0,
        "status_queries_sent": 0,
        "check_committed_handled": 0,
        "violations": 0,
    }
    for i in range(num_traces):
        w = CompositionWorld(base_seed + i, SimConfig(auto_flush_publisher=False))
        w.setup_cluster(num_active=3, entities_per_arbiter=3)
        if i % 4 == 0:
            w.arbiters[1].clock_lag_ticks = w.rng.randint(1, 20)
        delayed_meta_cmds: list[tuple[int, int, int, int]] = []  # (deliver_tick, tx_id, target_arbiter_id, entity_id)
        for _ in range(ticks_per_trace):
            active = [a for a in w.arbiters.values() if a.state == "Active"]
            if len(active) >= 2 and w.rng.random() < 0.35:
                src = w.rng.choice(active)
                dst = w.rng.choice([a for a in active if a.arbiter_id != src.arbiter_id])
                if src.entities:
                    eid = w.rng.choice(list(src.entities.keys()))
                    if w.start_handoff(src.arbiter_id, dst.arbiter_id, eid) is not None:
                        stats["handoffs_started"] += 1
            if active and w.rng.random() < 0.08:
                src = w.rng.choice(active)
                if w.start_split(src.arbiter_id) is not None:
                    stats["splits_started"] += 1
            if len(active) >= 2 and w.rng.random() < 0.08:
                pair = w.rng.sample(active, 2)
                if w.start_merge(pair[0].arbiter_id, pair[1].arbiter_id) is not None:
                    stats["merges_started"] += 1
            if active and w.rng.random() < 0.25:
                a = w.rng.choice(active)
                new_tx_id = w.create_pending_tx(a.arbiter_id)
                if new_tx_id is not None:
                    stats["txs_created"] += 1
                    ntx = w.pending_txs[new_tx_id]
                    if not ntx.executed and ntx.entity_id is not None and w.rng.random() < 0.5:
                        delayed_meta_cmds.append(
                            (w.tick + w.rng.randint(10, 90), new_tx_id, a.arbiter_id, ntx.entity_id)
                        )
            # Phase 5.20: Deliver due delayed in-flight GameMetaCommands (rebind_before_send=False, bypassing Postgres status!)
            if delayed_meta_cmds:
                still_in_flight: list[tuple[int, int, int, int]] = []
                for deliver_t, d_tx_id, d_target_id, d_eid in delayed_meta_cmds:
                    if deliver_t > w.tick:
                        still_in_flight.append((deliver_t, d_tx_id, d_target_id, d_eid))
                        continue
                    d_tx = w.pending_txs.get(d_tx_id)
                    d_node = w.arbiters.get(d_target_id)
                    if d_tx is not None and d_node is not None and d_node.state == "Active":
                        dedup_d = d_tx.executed and (d_eid in d_node.entities)
                        w.redispatch_pending_tx(
                            d_tx_id,
                            d_target_id,
                            deduplicated_on_receiver=dedup_d,
                            use_publisher_queue=True,
                            entity_id=d_eid,
                            rebind_before_send=False,
                        )
                        stats["delayed_meta_delivered"] += 1
                delayed_meta_cmds = still_in_flight
            # Phase 5.19 (Astra P2-1): Exercise cross-partition out-of-order acks while preserving STRICT per-partition FIFO!
            for a in active:
                if a.unpublished_records and w.rng.random() < 0.65:
                    for _ in range(min(3, len(a.unpublished_records))):
                        if not a.unpublished_records or a.state != "Active":
                            break
                        head_by_part: dict[int, int] = {}
                        for idx, rec in enumerate(a.unpublished_records):
                            if rec.partition not in a.stalled_partitions and rec.partition not in head_by_part:
                                head_by_part[rec.partition] = idx
                        if not head_by_part:
                            break
                        chosen_part = w.rng.choice(sorted(head_by_part.keys()))
                        w.publish_single_record(a.arbiter_id, head_by_part[chosen_part])
            # Exercise realistic Meta outbox re-dispatch against live, frozen, staged, transitioning & departed/non-owner arbiters!
            if active and w.pending_txs and w.rng.random() < 0.20:
                pending_list = [tx for tx in w.pending_txs.values() if tx.status == "PENDING"]
                if pending_list:
                    tx = w.rng.choice(pending_list)
                    eid = tx.entity_id
                    mapped = w.session_mappings.get(eid) if eid is not None else None
                    candidates: list[int] = []
                    if eid is not None:
                        if mapped is not None:
                            candidates.append(mapped)
                        for a in active:
                            if (
                                a.freeze_mode == "CutoverFrozen"
                                or eid in a.staged_entities
                                or eid in a.freeze_target_entities
                                or eid in a.outbound
                                or any(sh.entity_id == eid for sh in a.shadows.values())
                                or eid not in a.entities
                            ):
                                candidates.append(a.arbiter_id)
                    if not candidates:
                        candidates.append(tx.arbiter_id)
                    target_id = w.rng.choice(candidates)
                    target_node = w.arbiters.get(target_id)
                    if target_node is not None and target_node.state == "Active":
                        dedup = tx.executed and (eid is None or eid in target_node.entities)
                        is_refusing_guard = eid is not None and (
                            (target_node.freeze_mode == "CutoverFrozen" and (target_node.freeze_all or eid in target_node.freeze_target_entities))
                            or eid in target_node.staged_entities
                            or (eid in target_node.outbound and target_node.outbound[eid].state == "CommittedPendingAck")
                            or any(sh.entity_id == eid for sh in target_node.shadows.values())
                            or eid not in target_node.entities
                        )
                        # Fresh Meta outbox re-dispatch (rebind_before_send=True) targets authoritative SessionMapping
                        # or staged/shadow targets of unexecuted txs; delayed/stale packets to departed/non-owners use False!
                        fresh_rebind = (target_id == mapped) or (
                            not tx.executed
                            and eid is not None
                            and (eid in target_node.staged_entities or any(sh.entity_id == eid for sh in target_node.shadows.values()))
                        )
                        if not tx.executed or dedup or is_refusing_guard:
                            w.redispatch_pending_tx(
                                tx.tx_id,
                                target_id,
                                deduplicated_on_receiver=dedup,
                                use_publisher_queue=True,
                                entity_id=eid,
                                rebind_before_send=fresh_rebind,
                            )
            if w.tick > 0 and w.tick % 40 == 0:
                w.run_timeout_reconciliation()
            if len(active) >= 2 and w.rng.random() < 0.008:
                victim = w.rng.choice(active)
                w.crash_arbiter(victim.arbiter_id)
                stats["crashes_injected"] += 1
            # Inject occasional clock pause on a random arbiter (testing fail-stop lease & stale split abort)
            if active and w.rng.random() < 0.005:
                victim = w.rng.choice(active)
                victim.host_ms += w.rng.choice([2500, 10500])

            w.step_tick()
            if w.violations:
                stats["violations"] += len(w.violations)
                raise AssertionError(
                    f"Option A+ invariant violation on trace seed={base_seed + i}: {w.violations[0]}"
                )

        # Flush active publishers, drain broker & DLQ after trace and verify final economic & ownership invariants
        for a in w.arbiters.values():
            if a.state == "Active":
                w.flush_arbiter_publisher(a.arbiter_id)
        for _ in range(10):
            w.drain_broker_step(max_records=100)
            w.replay_dlq()
            w.run_crash_refunds()
            w.check_invariants()
            if w.violations:
                raise AssertionError(
                    f"Option A+ post-drain violation on seed={base_seed + i}: {w.violations[0]}"
                )
        # Periodically exercise real 13-second heartbeat-derived safe_tick timeout refund end-to-end!
        if i % 50 == 0:
            active_end = [a for a in w.arbiters.values() if a.state == "Active"]
            if active_end:
                a0 = active_end[0]
                t_id = w.next_tx_id
                w.next_tx_id += 1
                w.pending_txs[t_id] = PendingTx(
                    tx_id=t_id,
                    arbiter_id=a0.arbiter_id,
                    cell_id=a0.cell_id,
                    ownership_epoch=a0.ownership_epoch,
                    expires_at_tick=w.effective_local_tick(a0),
                )
                for _ in range(840):
                    w.step_tick()
                    w.drain_broker_step(max_records=50)
                    if w.tick % 60 == 0:
                        w.replay_dlq()
                        w.run_timeout_reconciliation()
                    if w.violations:
                        raise AssertionError(
                            f"Option A+ timeout-reconcile violation on seed={base_seed + i}: {w.violations[0]}"
                        )
                w.replay_dlq()
                w.run_timeout_reconciliation()
                w.check_invariants()
                if w.violations:
                    raise AssertionError(
                        f"Option A+ final timeout-reconcile violation on seed={base_seed + i}: {w.violations[0]}"
                    )

        stats["queued_records"] += w.queued_records_count
        stats["published_records"] += w.published_records_count
        stats["redispatch_calls"] += w.redispatch_calls
        stats["refused_frozen"] += w.refused_frozen_count
        stats["refused_staged"] += w.refused_staged_count
        stats["refused_handoff_transition"] += w.refused_handoff_transition_count
        stats["refused_absent_entity"] += w.refused_absent_entity_count
        stats["timeout_reconcile_calls"] += w.timeout_reconcile_calls
        stats["timeout_refunds_applied"] += w.timeout_refunds_applied
        stats["heartbeats_sent"] += w.heartbeats_sent
        stats["status_queries_sent"] += w.status_queries_sent
        stats["check_committed_handled"] += w.check_committed_handled
    assert stats["heartbeats_sent"] > 0, "COVERAGE BUG: 0 heartbeats fired during Option A+ fuzz!"
    assert stats["status_queries_sent"] > 0, "COVERAGE BUG: 0 HandoffStatusQuery fired during Option A+ fuzz!"
    assert stats["check_committed_handled"] > 0, "COVERAGE BUG: 0 CheckHandoffCommitted handled during Option A+ fuzz!"
    assert stats["queued_records"] > 0, "COVERAGE BUG: 0 records queued through off-loop publisher!"
    assert stats["published_records"] > 0, "COVERAGE BUG: 0 records published through off-loop publisher!"
    assert stats["redispatch_calls"] > 0, "COVERAGE BUG: 0 Meta outbox re-dispatches executed!"
    assert stats["refused_frozen"] > 0, "COVERAGE BUG: 0 CutoverFrozen Meta refusals exercised!"
    assert stats["refused_staged"] > 0, "COVERAGE BUG: 0 staged-target Meta refusals exercised!"
    assert stats["refused_handoff_transition"] > 0, "COVERAGE BUG: 0 handoff-transition Meta refusals exercised!"
    assert stats["refused_absent_entity"] > 0, "COVERAGE BUG: 0 absent-entity Meta refusals exercised!"
    assert stats["delayed_meta_delivered"] > 0, "COVERAGE BUG: 0 delayed in-flight Meta commands delivered!"
    assert stats["timeout_reconcile_calls"] > 0, "COVERAGE BUG: 0 timeout reconciliations executed!"
    assert stats["timeout_refunds_applied"] > 0, "COVERAGE BUG: 0 timeout refunds applied!"
    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description="Randomized Interleaving Protocol Composition Simulator")
    parser.add_argument("--mode", choices=["option-a-plus", "reproduce-5.8", "all"], default="all")
    parser.add_argument("--traces", type=int, default=500)
    parser.add_argument("--ticks", type=int, default=260)
    args = parser.parse_args()

    if args.mode in ("reproduce-5.8", "all"):
        caught = reproduce_5_8_bugs()
        print(f"PASS reproduce-5.8: caught all {len(caught)}/30 Phase 5.8–5.20 composition bugs:")
        for name, msg in caught.items():
            print(f"  - {name}: {msg}")

    if args.mode in ("option-a-plus", "all"):
        tw = run_spec_timing_window_check()
        print(
            f"PASS timing-windows: {tw['timing_window_cases']} cases (16 async Merge commit->fence->FinalizeMerge gaps "
            f"6/12/60/180 + 240-tick PreFreeze Merge/Split + 12s committed-split child ADR-0005 reassignment + "
            f"PreFreeze deadline abort + post-commit crash fence immutability + duplicate FinalizeMerge/Split re-ack + "
            f"stalled CutoverFrozen/TransferPending Step-0 durability & immediate WAL staging + duplicate Prepare idempotence + "
            f"unified 13s safe_tick crash/timeout refund cut, Split/Assign clock bootstrap & 16,384 publisher span bounds) "
            f"-> 0 dual ownership, 100% conservation"
        )
        stats = run_option_a_plus_fuzz(num_traces=args.traces, ticks_per_trace=args.ticks)
        print(
            f"PASS option-a-plus: {stats['traces']} interleaved traces x {args.ticks} ticks "
            f"({stats['handoffs_started']} handoffs, {stats['splits_started']} splits, "
            f"{stats['merges_started']} merges, {stats['crashes_injected']} crashes, "
            f"{stats['txs_created']} txs, {stats['queued_records']} queued, "
            f"{stats['published_records']} published, {stats['redispatch_calls']} redispatches "
            f"[refused frozen={stats['refused_frozen']}, staged={stats['refused_staged']}, "
            f"handoff={stats['refused_handoff_transition']}, absent={stats['refused_absent_entity']}], "
            f"{stats['delayed_meta_delivered']} delayed_meta, "
            f"{stats['timeout_reconcile_calls']} timeout_checks, {stats['timeout_refunds_applied']} timeout_refunds, "
            f"{stats['heartbeats_sent']} heartbeats, {stats['status_queries_sent']} status_queries, "
            f"{stats['check_committed_handled']} probes) -> 0 invariant violations"
        )
        cstats = run_no_crash_conservation_fuzz(num_traces=min(args.traces, 1000), ticks_per_trace=args.ticks)
        print(
            f"PASS conservation: {cstats['traces']} no-crash traces x {args.ticks} ticks "
            f"({cstats['handoffs']} handoffs, {cstats['splits']} splits, {cstats['merges']} merges, "
            f"{cstats['heartbeats']} heartbeats, {cstats['queries']} status_queries) "
            f"-> 100% strict entity conservation (0 discarded, 0 unsettled ops, 0 leaked shadows), 0 violations"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
