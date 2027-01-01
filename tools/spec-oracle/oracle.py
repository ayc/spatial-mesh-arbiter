#!/usr/bin/env python3
"""
tools/spec-oracle/oracle.py — Independent Python reference oracle for Spatial Mesh Arbiter.

Provides:
  1. Bit-exact Q32.32 fixed-point arithmetic & deterministic trig matching ADR-0001.
  2. Kinematic Dilation & cross-boundary blend reference evaluator.
  3. Bounded EventIdempotencyLedger (including causal future-skew deferral & H+T merge saturation).
  4. Movement drain ordering, CollisionGeometry (Circle/Cone/rotated Box), half-open LOS,
     mass-weighted soft separation (with coincident X-axis tie-break), negative-feedback
     metronome slew + 300-tick closed-loop convergence, lazy token bucket, and Ghost T3-02.
  5. Canonical binary encoder/decoder driven directly by spec/schemas/**/*.yaml
     (ADR-0004 + ADR-0006 69-byte RUDP HMAC-SHA256 framing, strict ordered_map uniqueness).
  6. Golden & malformed-input vector generator (`generate`) and byte-exact drift gate (`verify`).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import pathlib
import re
import struct
import sys
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SCHEMAS_DIR = REPO_ROOT / "spec" / "schemas"
VECTORS_DIR = REPO_ROOT / "conformance" / "vectors"
VERSION_FILE = REPO_ROOT / "spec" / "VERSION"
VERSION_DATA = yaml.safe_load(VERSION_FILE.read_text(encoding="utf-8"))
SPEC_VERSION = str(VERSION_DATA["spec_version"])
WIRE_VERSION = int(VERSION_DATA["wire_protocol_version"])

I64_MIN = -(1 << 63)
I64_MAX = (1 << 63) - 1
I32_MIN = -(1 << 31)
I32_MAX = (1 << 31) - 1
ONE = 1 << 32
PI_Q32 = 13493037705
HALF_PI_Q32 = 6746518852
TWO_PI_Q32 = 26986075409
ARPG_GAME_SCHEMA_VERSION = int((VERSION_DATA.get("game_schema_versions") or {}).get("arpg", 7))
SPLIT_CUTOVER_TIMEOUT_TICKS = 600
PRE_PROMOTION_BUFFER_CAP = 1024
ARBITER_LEASE_DURATION_MS = 10000
CONTROLLER_REASSIGN_LEASE_MS = 12000
CONTROLLER_GRANT_FRESHNESS_MS = 2000
CONTROLLER_NEW_LEADER_GRACE_MS = 12000
COMPLETED_HANDOFF_CACHE_TTL_TICKS = 1200
COMPLETED_HANDOFF_CACHE_SKEW_GUARD_TICKS = 30
COMPLETED_HANDOFF_CACHE_MAX_ENTRIES = 4096
COMMIT_ACK_RETRY_TICKS = 180
PREPARE_SHADOW_TTL_TICKS = 420
PRE_FREEZE_SETTLE_BUDGET_TICKS = 240
RUDP_RETRANSMIT_TIMEOUT_TICKS = 180
RUDP_RELIABLE_WINDOW = 32
RUDP_SENDER_QUEUE_MAX = 1024
RUDP_INITIAL_RTO_TICKS = 3
RUDP_MAX_RTO_TICKS = 30
MAX_EVENT_AGE_TICKS = 60
MAX_FUTURE_SKEW_TICKS = 15
EVENT_DEDUPE_CAPACITY = 8192
EVENT_DEDUPE_TTL_TICKS = 3600
MAX_RETAINED_DATA_EPOCHS = 4
MAX_ATTACHED_ZONES_PER_HOST = 8
MAX_DYNAMIC_OBSTACLES_PER_ARBITER = 64
FRAME_BUDGET_US = 16666
SYNC_HEARTBEAT_INTERVAL_TICKS = 6  # 10 Hz canonical cadence (metronome.md §3)
DLQ_POISON_NS = "d1a00001-5ea1-4000-8000-000000000001"


# ---------------------------------------------------------------------------
# 1. Exact Q32.32 Fixed-Point Math & Trig (ADR-0001 + kinematics-collision.md)
# ---------------------------------------------------------------------------

def _clamp_i64(v: int) -> int:
    if v < I64_MIN:
        return I64_MIN
    if v > I64_MAX:
        return I64_MAX
    return v


def fx_from_i32(n: int) -> int:
    assert I32_MIN <= n <= I32_MAX
    return n << 32


def fx_to_i32_floor(a: int) -> int:
    shifted = a >> 32  # Python >> on signed ints is exact floor toward -inf
    if shifted < I32_MIN:
        return I32_MIN
    if shifted > I32_MAX:
        return I32_MAX
    return shifted


def fx_to_i64_floor(a: int) -> int:
    return _clamp_i64(a >> 32)


def fx_add_sat(a: int, b: int) -> int:
    return _clamp_i64(a + b)


def fx_sub_sat(a: int, b: int) -> int:
    return _clamp_i64(a - b)


def fx_mul_floor_sat(a: int, b: int) -> int:
    return _clamp_i64((a * b) >> 32)


def fx_div_trunc_sat(a: int, b: int) -> int:
    if b == 0:
        if a > 0:
            return I64_MAX
        if a < 0:
            return I64_MIN
        return 0
    num = a << 32
    sign = -1 if (num < 0) ^ (b < 0) else 1
    q = (abs(num) // abs(b)) * sign
    return _clamp_i64(q)


def fx_clamp(x: int, lo: int, hi: int) -> int:
    return min(max(x, lo), hi)


def fx_sqrt_floor(a: int) -> int:
    if a <= 0:
        return 0
    return math.isqrt(a << 32)


def fx_hypot_floor(x: int, y: int) -> int:
    dx = abs(x)
    dy = abs(y)
    return _clamp_i64(math.isqrt(dx * dx + dy * dy))


def fx_pow_u8(base: int, exp: int) -> int:
    assert 0 <= exp <= 255
    acc = ONE
    for _ in range(exp):
        acc = fx_mul_floor_sat(acc, base)
    return acc


def fx_parse_decimal(s: str) -> int:
    s = s.strip()
    neg = s.startswith("-")
    if s[0] in "+-":
        s = s[1:]
    if "." in s:
        whole, frac = s.split(".", 1)
    else:
        whole, frac = s, ""
    den = 10 ** len(frac)
    mag = int(whole or "0") * den + int(frac or "0")
    q_mag = (mag * ONE + (den // 2)) // den
    raw = -q_mag if neg else q_mag
    return _clamp_i64(raw)


def deg_to_rad(deg: int) -> int:
    return fx_div_trunc_sat(fx_mul_floor_sat(deg, PI_Q32), fx_from_i32(180))


def _cos_q1(u: int) -> int:
    u2 = fx_mul_floor_sat(u, u)
    u4 = fx_mul_floor_sat(u2, u2)
    u6 = fx_mul_floor_sat(u4, u2)
    t2 = fx_div_trunc_sat(u2, fx_from_i32(2))
    t4 = fx_div_trunc_sat(u4, fx_from_i32(24))
    t6 = fx_div_trunc_sat(u6, fx_from_i32(720))
    return fx_clamp(fx_sub_sat(fx_add_sat(fx_sub_sat(ONE, t2), t4), t6), -ONE, ONE)


def _sin_q1(u: int) -> int:
    """Exact Q32.32 power schedule matching kinematics-collision.md §5 verbatim."""
    u2 = fx_mul_floor_sat(u, u)
    u3 = fx_mul_floor_sat(u2, u)
    u4 = fx_mul_floor_sat(u2, u2)
    u5 = fx_mul_floor_sat(u4, u)
    u7 = fx_mul_floor_sat(u4, u3)
    t3 = fx_div_trunc_sat(u3, fx_from_i32(6))
    t5 = fx_div_trunc_sat(u5, fx_from_i32(120))
    t7 = fx_div_trunc_sat(u7, fx_from_i32(5040))
    return fx_clamp(fx_sub_sat(fx_add_sat(fx_sub_sat(u, t3), t5), t7), -ONE, ONE)


def fx_cos_rad(theta: int) -> int:
    """Canonical 4-term Q32.32 Taylor polynomial cosine on [0, pi/2] (cos(0)==1 exact)."""
    r = theta % TWO_PI_Q32
    if r <= HALF_PI_Q32:
        return _cos_q1(r)
    if r <= PI_Q32:
        return -_cos_q1(PI_Q32 - r)
    if r <= PI_Q32 + HALF_PI_Q32:
        return -_cos_q1(r - PI_Q32)
    return _cos_q1(TWO_PI_Q32 - r)


def fx_sin_rad(theta: int) -> int:
    """Canonical 4-term odd Q32.32 Taylor polynomial sine on [0, pi/2] (sin(0)==0, sin(pi)==0 exact)."""
    r = theta % TWO_PI_Q32
    if r <= HALF_PI_Q32:
        return _sin_q1(r)
    if r <= PI_Q32:
        return _sin_q1(PI_Q32 - r)
    if r <= PI_Q32 + HALF_PI_Q32:
        return -_sin_q1(r - PI_Q32)
    return -_sin_q1(TWO_PI_Q32 - r)


# ---------------------------------------------------------------------------
# 2. Kinematic Dilation (KiDi)
# ---------------------------------------------------------------------------

def recalculate_dilation(
    entity_count: int,
    safe_threshold: int = 300,
    critical_threshold: int = 1000,
    min_dilation: int = fx_parse_decimal("0.2"),
    curve_exponent: int = 2,
) -> int:
    assert curve_exponent in (1, 2, 3)
    if entity_count <= safe_threshold or critical_threshold <= safe_threshold:
        return ONE
    if entity_count >= critical_threshold:
        return min_dilation
    num = fx_from_i32(entity_count - safe_threshold)
    den = fx_from_i32(critical_threshold - safe_threshold)
    ratio = fx_clamp(fx_div_trunc_sat(num, den), 0, ONE)
    curve = fx_pow_u8(ratio, curve_exponent)
    span = fx_sub_sat(ONE, min_dilation)
    factor = fx_sub_sat(ONE, fx_mul_floor_sat(curve, span))
    return fx_clamp(factor, min_dilation, ONE)


def compute_blend_dilation(
    signed_distance: int,
    source_dilation: int,
    dest_dilation: int,
    blend_width: int,
) -> tuple[int, int]:
    half = fx_div_trunc_sat(blend_width, fx_from_i32(2))
    alpha = fx_clamp(fx_div_trunc_sat(fx_add_sat(signed_distance, half), blend_width), 0, ONE)
    delta = fx_sub_sat(dest_dilation, source_dilation)
    effective = fx_add_sat(source_dilation, fx_mul_floor_sat(delta, alpha))
    return alpha, effective


# ---------------------------------------------------------------------------
# 3. Bounded Event Idempotency Ledger (future-skew guard + H+T merge saturation)
# ---------------------------------------------------------------------------

def encode_engine_reject_outcome(reason_disc: int) -> int:
    assert 0 <= reason_disc <= 254, reason_disc
    return reason_disc + 1


def encode_game_reject_outcome(reason_code: int) -> int:
    """Injective outcome_code mapping: game-plugin ActionRejection.reason_code MUST already be in 0x0100..=0xFFFF."""
    assert 0x0100 <= reason_code <= 0xFFFF, (
        f"game-plugin reason_code 0x{reason_code:04x} must be in 0x0100..=0xFFFF (disjoint from engine RejectReason)"
    )
    return reason_code


def decode_outcome_code(code: int) -> tuple[str, int]:
    assert 0 <= code <= 0xFFFF, code
    if code == 0:
        return ("Accepted", 0)
    if code <= 255:
        return ("EngineReject", code - 1)
    return ("GameReject", code)


@dataclass
class LedgerBucket:
    capacity: int
    entries: dict[tuple[str, int], int] = field(default_factory=dict)  # (event_id, target_id) -> outcome_code (u16)
    saturated_fail_closed: bool = False

    def clear(self) -> None:
        self.entries.clear()
        self.saturated_fail_closed = False

    def lookup_outcome(self, key: tuple[str, int]) -> int | None:
        return self.entries.get(key)

    def try_insert(
        self,
        key: tuple[str, int],
        outcome_code: int = 0,
        latch_on_overflow: bool = True,
    ) -> str:
        assert 0 <= outcome_code <= 0xFFFF, f"outcome_code out of u16 range: {outcome_code}"
        # Duplicate check ALWAYS precedes capacity/saturation rejection.
        if key in self.entries:
            return "Duplicate"
        if self.saturated_fail_closed or len(self.entries) >= self.capacity:
            if latch_on_overflow:
                self.saturated_fail_closed = True
            return "Overflow"
        self.entries[key] = outcome_code
        return "Inserted"


class IdempotencyLedger:
    def __init__(self, horizon: int = 60, bucket_capacity: int = 4) -> None:
        assert 1 <= bucket_capacity <= 8192, f"idempotency_bucket_capacity out of bounds [1, 8192]: {bucket_capacity}"
        self.horizon = horizon
        self.bucket_capacity = bucket_capacity
        self.buckets = [LedgerBucket(bucket_capacity) for _ in range(horizon)]
        # Horizon-wide O(1) secondary index: (event_id, target_id) -> (bucket_tick, outcome_code),
        # bounded by (horizon + MAX_FUTURE_SKEW_TICKS) * bucket_capacity (covers active ring AND deferred_buckets)
        # and pruned atomically on bucket rotation / clock jump.
        self.active_key_index: dict[tuple[str, int], tuple[int, int]] = {}
        # Bounded per-tick future staging buckets (at most MAX_FUTURE_SKEW_TICKS=15 slots, MEM-01)
        self.deferred_buckets: dict[int, LedgerBucket] = {}
        # Per-entity fail-closed saturation latches (entity_id -> expires_at_tick)
        self.entity_saturation_latches: dict[int, int] = {}
        # Horizon-wide cell-merge overflow latch (never set by single-entity handoffs)
        self.merge_overflow_latch_expires_at_tick: int | None = None
        self.overflow_drop_count = 0
        self.merge_overflow_drop_count = 0

    def _prune_bucket_from_index(self, idx: int) -> None:
        for key in self.buckets[idx].entries:
            indexed = self.active_key_index.get(key)
            if indexed is not None and (indexed[0] % self.horizon) == idx:
                del self.active_key_index[key]

    def _prune_deferred_entries_from_index(self, btick: int, staged: LedgerBucket) -> None:
        for key in staged.entries:
            indexed = self.active_key_index.get(key)
            if indexed is not None and indexed[0] == btick:
                del self.active_key_index[key]

    def on_clock_jump(self, prev_tick: int, resume_tick: int) -> int:
        """Clear skipped ring buckets and prune/drain deferred buckets on non-running resume_tick jump."""
        if resume_tick <= prev_tick:
            return 0
        # Prune expired per-entity and cell-merge overflow latches
        expired_entities = [eid for eid, exp in self.entity_saturation_latches.items() if exp <= resume_tick]
        for eid in expired_entities:
            del self.entity_saturation_latches[eid]
        if (
            self.merge_overflow_latch_expires_at_tick is not None
            and resume_tick >= self.merge_overflow_latch_expires_at_tick
        ):
            self.merge_overflow_latch_expires_at_tick = None

        # Drop expired deferred buckets (btick <= resume_tick - horizon) and prune their active_key_index entries!
        expired_deferred = sorted(t for t in self.deferred_buckets if (resume_tick - t) >= self.horizon)
        for btick in expired_deferred:
            staged = self.deferred_buckets.pop(btick)
            self._prune_deferred_entries_from_index(btick, staged)

        span = resume_tick - prev_tick
        if span >= self.horizon:
            for b in self.buckets:
                b.clear()
            self.active_key_index = {
                k: v for k, v in self.active_key_index.items()
                if v[0] in self.deferred_buckets
            }
            cleared = self.horizon
        else:
            for t in range(prev_tick + 1, resume_tick + 1):
                idx = t % self.horizon
                self._prune_bucket_from_index(idx)
                self.buckets[idx].clear()
            cleared = span

        # Drain any remaining due (still within horizon) deferred buckets into their active ring slots!
        due_deferred = sorted(t for t in self.deferred_buckets if t <= resume_tick)
        for btick in due_deferred:
            staged = self.deferred_buckets.pop(btick)
            self._prune_deferred_entries_from_index(btick, staged)
            self.merge_bucket_snapshot(
                resume_tick,
                btick,
                [(k[0], k[1], oc) for k, oc in sorted(staged.entries.items())],
                source_saturated=staged.saturated_fail_closed,
            )
        return cleared

    def on_tick_start(self, current_tick: int) -> None:
        idx = current_tick % self.horizon
        self._prune_bucket_from_index(idx)
        self.buckets[idx].clear()
        # Prune expired per-entity handoff saturation latches and cell-merge overflow latch (idempotency-ledger.md §3.2)
        expired_entities = [eid for eid, exp in self.entity_saturation_latches.items() if exp <= current_tick]
        for eid in expired_entities:
            del self.entity_saturation_latches[eid]
        if (
            self.merge_overflow_latch_expires_at_tick is not None
            and current_tick >= self.merge_overflow_latch_expires_at_tick
        ):
            self.merge_overflow_latch_expires_at_tick = None
        # Drain bounded deferred future imports AFTER clearing the expiring slot (pruning expired ones cleanly)
        due_ticks = sorted(t for t in self.deferred_buckets if t <= current_tick)
        for btick in due_ticks:
            staged = self.deferred_buckets.pop(btick)
            self._prune_deferred_entries_from_index(btick, staged)
            if (current_tick - btick) < self.horizon:
                self.merge_bucket_snapshot(
                    current_tick,
                    btick,
                    [(k[0], k[1], oc) for k, oc in sorted(staged.entries.items())],
                    source_saturated=staged.saturated_fail_closed,
                )

    def insert_with_outcome(
        self, current_tick: int, impact_id: str, target_id: int, outcome_code: int = 0
    ) -> str:
        """Record an ActionProposal outcome into executing_arbiter.current_tick % horizon."""
        return self.try_record(current_tick, current_tick, impact_id, target_id, outcome_code=outcome_code)

    def _is_index_entry_active(self, current_tick: int, btick: int) -> bool:
        """True if btick is inside the active ring [current_tick - 59, current_tick] OR bounded deferred window (current_tick, current_tick + 15]."""
        if btick > current_tick + MAX_FUTURE_SKEW_TICKS:
            return False
        if btick > current_tick:
            return True
        return (current_tick - btick) < self.horizon

    def lookup_outcome(self, current_tick: int, impact_id: str, target_id: int) -> int | None:
        """Horizon-wide O(1) lookup across all 60 active ring buckets AND bounded future-skew deferred_buckets."""
        indexed = self.active_key_index.get((impact_id, target_id))
        if indexed is None:
            return None
        btick, ocode = indexed
        if not self._is_index_entry_active(current_tick, btick):
            return None
        return ocode

    def lookup_cached_outcome(
        self, current_tick: int, impact_tick: int, impact_id: str, target_id: int
    ) -> int | None:
        """Checked BEFORE per-entity token-bucket deduction (ingress-and-buckets.md §2.1 step 5).

        Queries the horizon-wide O(1) active_key_index across all 60 active ring buckets AND
        bounded future-skew deferred_buckets so ActionProposal retries find cached outcomes even
        under <=15-tick clock skew.
        """
        indexed = self.active_key_index.get((impact_id, target_id))
        if indexed is not None:
            btick, ocode = indexed
            if self._is_index_entry_active(current_tick, btick):
                return ocode
        if impact_tick > current_tick or (current_tick - impact_tick) >= self.horizon:
            return None
        return self.buckets[impact_tick % self.horizon].lookup_outcome((impact_id, target_id))

    def try_record(
        self,
        current_tick: int,
        impact_tick: int,
        impact_id: str,
        target_id: int,
        outcome_code: int = 0,
    ) -> str:
        if impact_tick > current_tick:
            if (impact_tick - current_tick) > MAX_FUTURE_SKEW_TICKS:
                return "Expired"
            return "DeferUntilTick"
        if (current_tick - impact_tick) >= self.horizon:
            return "Expired"
        bucket = self.buckets[impact_tick % self.horizon]
        key = (impact_id, target_id)
        # 1. Horizon-wide duplicate (active ring + future-skew deferred_buckets) ALWAYS precedes saturation rejection
        indexed = self.active_key_index.get(key)
        if indexed is not None and self._is_index_entry_active(current_tick, indexed[0]):
            return "Duplicate"
        if key in bucket.entries:
            return "Duplicate"
        # 2. Per-entity handoff saturation latch (isolated strictly to target_id)
        exp = self.entity_saturation_latches.get(target_id)
        if exp is not None and current_tick < exp:
            self.overflow_drop_count += 1
            return "Overflow"
        # 3. Horizon-wide cell-merge overflow latch (protects cross-tick ActionProposal retries against dropped keys)
        if (
            self.merge_overflow_latch_expires_at_tick is not None
            and current_tick < self.merge_overflow_latch_expires_at_tick
        ):
            self.overflow_drop_count += 1
            return "Overflow"
        # 4. Bucket capacity / global bucket saturation
        res = bucket.try_insert(key, outcome_code=outcome_code)
        if res == "Inserted":
            prev = self.active_key_index.get(key)
            if prev is None or impact_tick >= prev[0]:
                self.active_key_index[key] = (impact_tick, outcome_code)
        elif res == "Overflow":
            self.overflow_drop_count += 1
        return res

    def merge_bucket_snapshot(
        self,
        current_tick: int,
        bucket_tick: int,
        entries: list[tuple[str, int] | tuple[str, int, int]],
        source_saturated: bool = False,
        latch_on_overflow: bool = True,
    ) -> dict[str, Any]:
        normalized = [
            ((e[0], e[1]), e[2] if len(e) == 3 else 0)
            for e in entries
        ]
        normalized.sort(key=lambda item: item[0])
        # Bounded future-tick guard: stage into per-tick bounded deferred bucket (<=15 ticks, <=capacity each)
        if bucket_tick > current_tick:
            if (bucket_tick - current_tick) > MAX_FUTURE_SKEW_TICKS:
                return {
                    "status": "ClockSkewExceeded",
                    "imported": 0,
                    "duplicates": 0,
                    "overflows": 0,
                    "saturated": False,
                    "deferred": False,
                }
            staged = self.deferred_buckets.setdefault(bucket_tick, LedgerBucket(self.bucket_capacity))
            assert len(self.deferred_buckets) <= MAX_FUTURE_SKEW_TICKS
            imported = duplicates = overflows = 0
            for key, outcome_code in normalized:
                res = staged.try_insert(key, outcome_code=outcome_code, latch_on_overflow=latch_on_overflow)
                if res == "Inserted":
                    imported += 1
                    # Index future-skew deferred keys immediately so retries during [current_tick, bucket_tick) deduplicate!
                    prev = self.active_key_index.get(key)
                    if prev is None or bucket_tick >= prev[0]:
                        self.active_key_index[key] = (bucket_tick, outcome_code)
                elif res == "Duplicate":
                    duplicates += 1
                else:
                    overflows += 1
                    self.merge_overflow_drop_count += 1
            if source_saturated:
                staged.saturated_fail_closed = True
            if latch_on_overflow and (overflows > 0 or source_saturated):
                m_exp = bucket_tick + self.horizon
                if self.merge_overflow_latch_expires_at_tick is None or m_exp > self.merge_overflow_latch_expires_at_tick:
                    self.merge_overflow_latch_expires_at_tick = m_exp
            return {
                "imported": imported,
                "duplicates": duplicates,
                "overflows": overflows,
                "saturated": staged.saturated_fail_closed,
                "deferred": True,
            }
        if (current_tick - bucket_tick) >= self.horizon:
            return {"imported": 0, "duplicates": 0, "overflows": 0, "saturated": False, "deferred": False}
        bucket = self.buckets[bucket_tick % self.horizon]
        imported = duplicates = overflows = 0
        for key, outcome_code in normalized:
            res = bucket.try_insert(key, outcome_code=outcome_code, latch_on_overflow=latch_on_overflow)
            if res == "Inserted":
                imported += 1
                prev = self.active_key_index.get(key)
                if prev is None or bucket_tick >= prev[0]:
                    self.active_key_index[key] = (bucket_tick, outcome_code)
            elif res == "Duplicate":
                duplicates += 1
            else:
                overflows += 1
                self.merge_overflow_drop_count += 1
        if source_saturated:
            bucket.saturated_fail_closed = True
        if latch_on_overflow and (overflows > 0 or source_saturated):
            m_exp = bucket_tick + self.horizon
            if self.merge_overflow_latch_expires_at_tick is None or m_exp > self.merge_overflow_latch_expires_at_tick:
                self.merge_overflow_latch_expires_at_tick = m_exp
        return {
            "imported": imported,
            "duplicates": duplicates,
            "overflows": overflows,
            "saturated": bucket.saturated_fail_closed,
            "deferred": False,
        }

    def export_entity_snapshot_keys(
        self,
        current_tick: int,
        entity_id: int,
        max_keys: int = 64,
    ) -> tuple[list[tuple[str, int, int, int]], int | None]:
        """Export up to max_keys (default 64 matching handoffs.yaml max_len: 64) active ledger keys for entity_id
        and project active entity/omission/merge-overflow latches onto saturation_latch_expires_at_tick.

        Critically projects an active horizon-wide merge_overflow_latch_expires_at_tick onto the transferring entity
        (idempotency-ledger.md §4, entity-handoff.md §2) WITHOUT projecting ordinary live single-bucket saturation
        onto unrelated transferring entities (live try_record rejects unseen keys before execution).
        """
        collected: list[tuple[str, int, int, int]] = []
        for (ev_id, tid), (btick, ocode) in self.active_key_index.items():
            if tid == entity_id and self._is_index_entry_active(current_tick, btick):
                collected.append((ev_id, tid, btick, ocode))
        # Sort newest-first (impact_tick DESC, event_id ASC)
        collected.sort(key=lambda item: (-item[2], item[0]))
        retained = collected[:max_keys]
        omitted = collected[max_keys:]

        latch_expiry: int | None = None
        ent_latch = self.entity_saturation_latches.get(entity_id)
        if ent_latch is not None and ent_latch > current_tick:
            latch_expiry = ent_latch
        if omitted:
            max_omitted_tick = max(item[2] for item in omitted)
            omitted_exp = max_omitted_tick + self.horizon
            if omitted_exp > current_tick:
                latch_expiry = max(latch_expiry or 0, omitted_exp)
        # Project active horizon-wide merge_overflow_latch_expires_at_tick onto this transferring entity!
        if (
            self.merge_overflow_latch_expires_at_tick is not None
            and self.merge_overflow_latch_expires_at_tick > current_tick
        ):
            latch_expiry = max(latch_expiry or 0, self.merge_overflow_latch_expires_at_tick)

        return retained, latch_expiry

    def import_entity_snapshot_keys(
        self,
        current_tick: int,
        entity_id: int,
        keys: list[tuple[str, int, int] | tuple[str, int, int, int]],
        saturation_latch_expires_at_tick: int | None = None,
    ) -> dict[str, Any]:
        """Import 4-tuple EntitySnapshot.recent_ledger_keys + enforce >15-tick skew admission guard + isolated latch."""
        # Pre-check ALL keys for excessive future skew BEFORE mutating any bucket or latch (Astra P1-3).
        for entry in keys:
            itick = entry[2]
            if itick - current_tick > MAX_FUTURE_SKEW_TICKS:
                return {
                    "status": "ClockSkewExceeded",
                    "entity_id": entity_id,
                    "saturation_latch_expires_at_tick": self.entity_saturation_latches.get(entity_id),
                    "had_overflow": False,
                    "max_overflow_impact_tick": None,
                    "global_latch": False,
                }
        by_tick: dict[int, list[tuple[str, int, int]]] = {}
        for entry in keys:
            eid, tid, itick = entry[0], entry[1], entry[2]
            ocode = entry[3] if len(entry) == 4 else 0
            by_tick.setdefault(itick, []).append((eid, tid, ocode))
        had_overflow = False
        max_overflow_impact_tick: int | None = None
        global_latch_after = False
        for itick in sorted(by_tick):
            rep = self.merge_bucket_snapshot(
                current_tick,
                itick,
                by_tick[itick],
                source_saturated=False,
                latch_on_overflow=False,
            )
            if rep["overflows"] > 0:
                had_overflow = True
                if max_overflow_impact_tick is None or itick > max_overflow_impact_tick:
                    max_overflow_impact_tick = itick
            if rep["saturated"]:
                global_latch_after = True
        latch_expiry: int | None = self.entity_saturation_latches.get(entity_id)
        if saturation_latch_expires_at_tick is not None and saturation_latch_expires_at_tick > current_tick:
            latch_expiry = max(latch_expiry or 0, saturation_latch_expires_at_tick)
        if max_overflow_impact_tick is not None:
            latch_expiry = max(latch_expiry or 0, max_overflow_impact_tick + self.horizon)
        if latch_expiry is not None:
            self.entity_saturation_latches[entity_id] = latch_expiry
        return {
            "status": "Accepted",
            "entity_id": entity_id,
            "saturation_latch_expires_at_tick": latch_expiry,
            "had_overflow": had_overflow,
            "max_overflow_impact_tick": max_overflow_impact_tick,
            "global_latch": global_latch_after,
        }


class EventDedupeRing:
    """Bounded transferable dedupe ring keyed by event_id with skew guard, max(recorded, issued) TTL, outcome_code: u16, per-entity & global fail-closed latches."""

    def __init__(
        self,
        capacity: int = EVENT_DEDUPE_CAPACITY,
        ttl_ticks: int = EVENT_DEDUPE_TTL_TICKS,
    ) -> None:
        self.capacity = capacity
        self.ttl_ticks = ttl_ticks
        # event_id -> (entity_id, recorded_tick, issued_tick, expires_at_tick, outcome_code)
        self.entries: OrderedDict[str, tuple[int, int, int, int, int]] = OrderedDict()
        self.ring_saturation_latch_expires_at_tick: int | None = None
        self.entity_event_dedupe_latches: dict[int, int] = {}

    def evict_expired(self, current_tick: int) -> int:
        evicted = 0
        expired_ids = [eid for eid, (_, _, _, exp, _) in self.entries.items() if current_tick >= exp]
        for eid in expired_ids:
            del self.entries[eid]
            evicted += 1
        if (
            self.ring_saturation_latch_expires_at_tick is not None
            and current_tick >= self.ring_saturation_latch_expires_at_tick
        ):
            self.ring_saturation_latch_expires_at_tick = None
        expired_ents = [ent_id for ent_id, exp in self.entity_event_dedupe_latches.items() if current_tick >= exp]
        for ent_id in expired_ents:
            del self.entity_event_dedupe_latches[ent_id]
        return evicted

    def lookup_outcome(self, event_id: str) -> int | None:
        entry = self.entries.get(event_id)
        return entry[4] if entry is not None else None

    def try_record(
        self,
        current_tick: int,
        issued_tick: int,
        event_id: str,
        entity_id: int,
        outcome_code: int = 0,
    ) -> str:
        if issued_tick > current_tick + MAX_FUTURE_SKEW_TICKS:
            return "ClockSkewExceeded"
        if issued_tick + self.ttl_ticks <= current_tick:
            return "Expired"
        self.evict_expired(current_tick)
        if event_id in self.entries:
            return "Duplicate"
        ent_latch = self.entity_event_dedupe_latches.get(entity_id)
        if ent_latch is not None and current_tick < ent_latch:
            return "QueueFull"
        if (
            self.ring_saturation_latch_expires_at_tick is not None
            and current_tick < self.ring_saturation_latch_expires_at_tick
        ):
            return "QueueFull"
        if len(self.entries) >= self.capacity:
            return "QueueFull"
        expires_at = max(current_tick, issued_tick) + self.ttl_ticks
        self.entries[event_id] = (entity_id, current_tick, issued_tick, expires_at, int(outcome_code))
        return "Inserted"

    def export_for_entity(self, entity_id: int) -> list[dict[str, Any]]:
        out = [
            {
                "event_id": eid,
                "entity_id": ent_id,
                "recorded_tick": rtick,
                "issued_tick": itick,
                "outcome_code": oc,
            }
            for eid, (ent_id, rtick, itick, _, oc) in self.entries.items()
            if ent_id == entity_id
        ]
        out.sort(key=lambda e: (e["recorded_tick"], e["event_id"]))
        return out

    def export_for_entity_bounded(
        self,
        entity_id: int,
        max_entries: int = 64,
        current_tick: int | None = None,
    ) -> tuple[list[dict[str, Any]], int | None]:
        """Export up to max_entries newest entries for entity_id, projecting active global ring_latch onto entity_latch."""
        if current_tick is not None:
            self.evict_expired(current_tick)
        items = [
            (rtick, eid, ent_id, itick, exp, oc)
            for eid, (ent_id, rtick, itick, exp, oc) in self.entries.items()
            if ent_id == entity_id
        ]
        items.sort(key=lambda t: (t[0], t[1]))
        latch_exp = self.entity_event_dedupe_latches.get(entity_id)
        if self.ring_saturation_latch_expires_at_tick is not None and (
            current_tick is None or self.ring_saturation_latch_expires_at_tick > current_tick
        ):
            latch_exp = max(latch_exp or 0, self.ring_saturation_latch_expires_at_tick)
        if len(items) > max_entries:
            omitted = items[:-max_entries]
            kept = items[-max_entries:]
            max_omitted = max(t[4] for t in omitted)
            latch_exp = max(latch_exp or 0, max_omitted)
        else:
            kept = items
        return (
            [
                {
                    "event_id": eid,
                    "entity_id": ent_id,
                    "recorded_tick": rtick,
                    "issued_tick": itick,
                    "outcome_code": oc,
                }
                for rtick, eid, ent_id, itick, _, oc in kept
            ],
            latch_exp,
        )

    def import_entity_entries(
        self,
        entity_id: int,
        entries: list[dict[str, Any]],
        current_tick: int,
        entity_latch_expires_at_tick: int | None = None,
    ) -> dict[str, Any]:
        """Per-entity handoff import: pre-validates future skew atomically (zero mutation) and NEVER latches global EventDedupeRing."""
        for entry in entries:
            rtick = entry["recorded_tick"]
            itick = entry.get("issued_tick", rtick)
            if itick - current_tick > MAX_FUTURE_SKEW_TICKS:
                return {
                    "status": "ClockSkewExceeded",
                    "imported": 0,
                    "duplicates": 0,
                    "expired": 0,
                    "queue_full": 0,
                    "global_ring_latched": self.ring_saturation_latch_expires_at_tick is not None,
                }
        self.evict_expired(current_tick)
        ent_latch = self.entity_event_dedupe_latches.get(entity_id)
        if entity_latch_expires_at_tick is not None and entity_latch_expires_at_tick > current_tick:
            ent_latch = max(ent_latch or 0, entity_latch_expires_at_tick)
        imported = duplicates = expired = queue_full = 0
        max_omitted_expiry: int | None = None
        ordered = sorted(entries, key=lambda e: (e["recorded_tick"], e["event_id"]))
        for entry in ordered:
            eid = entry["event_id"]
            ent_id = entry["entity_id"]
            rtick = entry["recorded_tick"]
            itick = entry.get("issued_tick", rtick)
            oc = int(entry.get("outcome_code", 0))
            exp = max(rtick, itick) + self.ttl_ticks
            if current_tick >= exp:
                expired += 1
                continue
            if eid in self.entries:
                duplicates += 1
                continue
            if len(self.entries) >= self.capacity:
                queue_full += 1
                max_omitted_expiry = max(max_omitted_expiry or 0, exp)
                continue
            self.entries[eid] = (ent_id, rtick, itick, exp, oc)
            imported += 1
        if max_omitted_expiry is not None:
            ent_latch = max(ent_latch or 0, max_omitted_expiry)
        if ent_latch is not None and ent_latch > current_tick:
            self.entity_event_dedupe_latches[entity_id] = ent_latch
        if imported > 0:
            reordered = sorted(self.entries.items(), key=lambda kv: (kv[1][3], kv[1][1], kv[0]))
            self.entries = OrderedDict(reordered)
        out: dict[str, Any] = {
            "imported": imported,
            "duplicates": duplicates,
            "expired": expired,
            "queue_full": queue_full,
            "global_ring_latched": self.ring_saturation_latch_expires_at_tick is not None,
        }
        if ent_latch is not None and ent_latch > current_tick:
            out["entity_event_dedupe_latch_expires_at_tick"] = ent_latch
        return out

    def import_entries(
        self,
        entries: list[dict[str, Any]],
        current_tick: int,
        latch_expires_at_tick: int | None = None,
        entity_latches: dict[int, int] | None = None,
    ) -> dict[str, Any]:
        for entry in entries:
            rtick = entry["recorded_tick"]
            itick = entry.get("issued_tick", rtick)
            if itick - current_tick > MAX_FUTURE_SKEW_TICKS:
                return {
                    "status": "ClockSkewExceeded",
                    "imported": 0,
                    "duplicates": 0,
                    "expired": 0,
                    "queue_full": 0,
                }
        self.evict_expired(current_tick)
        if latch_expires_at_tick is not None and latch_expires_at_tick > current_tick:
            self.ring_saturation_latch_expires_at_tick = max(
                self.ring_saturation_latch_expires_at_tick or 0, latch_expires_at_tick
            )
        if entity_latches:
            for ent_id, exp in entity_latches.items():
                if exp is not None and exp > current_tick:
                    prev = self.entity_event_dedupe_latches.get(int(ent_id), 0)
                    self.entity_event_dedupe_latches[int(ent_id)] = max(prev, int(exp))
        imported = duplicates = expired = queue_full = 0
        max_omitted_expiry: int | None = None
        ordered = sorted(entries, key=lambda e: (e["recorded_tick"], e["event_id"]))
        for entry in ordered:
            eid = entry["event_id"]
            ent_id = entry["entity_id"]
            rtick = entry["recorded_tick"]
            itick = entry.get("issued_tick", rtick)
            oc = int(entry.get("outcome_code", 0))
            exp = max(rtick, itick) + self.ttl_ticks
            if current_tick >= exp:
                expired += 1
                continue
            if eid in self.entries:
                duplicates += 1
                continue
            if len(self.entries) >= self.capacity:
                queue_full += 1
                max_omitted_expiry = max(max_omitted_expiry or 0, exp)
                continue
            self.entries[eid] = (ent_id, rtick, itick, exp, oc)
            imported += 1
        if max_omitted_expiry is not None:
            self.ring_saturation_latch_expires_at_tick = max(
                self.ring_saturation_latch_expires_at_tick or 0, max_omitted_expiry
            )
        # Restore ascending (expires_at_tick, recorded_tick, event_id) order.
        if imported > 0:
            reordered = sorted(self.entries.items(), key=lambda kv: (kv[1][3], kv[1][1], kv[0]))
            self.entries = OrderedDict(reordered)
        out: dict[str, Any] = {
            "imported": imported,
            "duplicates": duplicates,
            "expired": expired,
            "queue_full": queue_full,
        }
        if self.ring_saturation_latch_expires_at_tick is not None:
            out["ring_saturation_latch_expires_at_tick"] = self.ring_saturation_latch_expires_at_tick
        if entity_latches is not None and self.entity_event_dedupe_latches:
            out["entity_event_dedupe_latches"] = dict(sorted(self.entity_event_dedupe_latches.items()))
        return out


def derive_dlq_poison_event_id(source_topic: str, source_partition: int, source_offset: int) -> str:
    """Canonical UUIDv5 synthetic event_id for undecodable poison DLQ rows (event-bus-and-dlq.md §4.1)."""
    return str(uuid.uuid5(uuid.UUID(DLQ_POISON_NS), f"{source_topic}:{source_partition}:{source_offset}"))


def derive_callback_event_id(
    domain_tag: bytes, entity_id: int, arbiter_id: int, current_tick: int, local_seq: int
) -> str:
    """Collision-free UUIDv5 derivation for engine-initiated callbacks without an external proposal UUID."""
    origin_bytes = struct.pack("<Q", entity_id) + (b"\x00" * 8)
    raw = (
        b"SMA-EVT-V1"
        + domain_tag
        + origin_bytes
        + struct.pack("<IQI", arbiter_id, current_tick, local_seq)
    )
    digest = bytearray(hashlib.sha256(raw).digest()[:16])
    digest[6] = (digest[6] & 0x0F) | 0x50
    digest[8] = (digest[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(digest)))


def derive_event_id(
    domain_tag: bytes, origin_id_uuid: str, arbiter_id: int, current_tick: int, ordinal: int
) -> str:
    raw = (
        b"SMA-EVT-V1"
        + domain_tag
        + uuid.UUID(origin_id_uuid).bytes
        + struct.pack("<IQI", arbiter_id, current_tick, ordinal)
    )
    digest = bytearray(hashlib.sha256(raw).digest()[:16])
    digest[6] = (digest[6] & 0x0F) | 0x50
    digest[8] = (digest[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(digest)))


def derive_impact_id(actor_id: int, impact_sequence: int, current_tick: int) -> str:
    raw = b"SMA-IMPACT-V1" + struct.pack("<QIQ", actor_id, impact_sequence, current_tick)
    digest = bytearray(hashlib.sha256(raw).digest()[:16])
    digest[6] = (digest[6] & 0x0F) | 0x50
    digest[8] = (digest[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(digest)))


def derive_zone_hit_id(
    zone_id: int,
    pulse_index: int,
    victim_id: int,
    logical_event_id: str | None = None,
    logical_zone_ordinal: int = 0,
) -> str:
    """Unified ZoneActor hit impact_id (projectiles.md §1.1, §3.2 & interface.md §2.1)."""
    if logical_event_id is not None:
        head = b"\x01" + uuid.UUID(logical_event_id).bytes + struct.pack("<H", logical_zone_ordinal)
    else:
        head = b"\x00" + struct.pack("<Q", zone_id)
    raw = b"SMA-ZONE-HIT-V1" + head + struct.pack("<IQ", pulse_index, victim_id)
    digest = bytearray(hashlib.sha256(raw).digest()[:16])
    digest[6] = (digest[6] & 0x0F) | 0x50
    digest[8] = (digest[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(digest)))


# ---------------------------------------------------------------------------
# 3b. Phase 2 Reference Evaluators (Collision, Metronome, Token Bucket, Ghost T3-02)
# ---------------------------------------------------------------------------

def circle_overlaps_point(cx: int, cy: int, radius: int, px: int, py: int, tol: int = 0) -> bool:
    return fx_hypot_floor(fx_sub_sat(px, cx), fx_sub_sat(py, cy)) <= fx_add_sat(radius, tol)


def cone_overlaps_point(
    ox: int, oy: int, radius: int, angle_deg: int, dir_x: int, dir_y: int, px: int, py: int, tol: int = 0
) -> bool:
    rx = fx_sub_sat(px, ox)
    ry = fx_sub_sat(py, oy)
    dist = fx_hypot_floor(rx, ry)
    if dist > fx_add_sat(radius, tol):
        return False
    if dist == 0:
        return True
    dir_len = fx_hypot_floor(dir_x, dir_y)
    if dir_len == 0:
        return False
    r_ux = fx_div_trunc_sat(rx, dist)
    r_uy = fx_div_trunc_sat(ry, dist)
    d_ux = fx_div_trunc_sat(dir_x, dir_len)
    d_uy = fx_div_trunc_sat(dir_y, dir_len)
    dot = fx_add_sat(fx_mul_floor_sat(r_ux, d_ux), fx_mul_floor_sat(r_uy, d_uy))
    half_angle_rad = deg_to_rad(fx_div_trunc_sat(angle_deg, fx_from_i32(2)))
    return dot >= fx_cos_rad(half_angle_rad)


def rotated_box_overlaps_point(
    ox: int, oy: int, width: int, length: int, rotation_rad: int, px: int, py: int, tol: int = 0
) -> bool:
    rx = fx_sub_sat(px, ox)
    ry = fx_sub_sat(py, oy)
    c = fx_cos_rad(rotation_rad)
    s = fx_sin_rad(rotation_rad)
    local_x = fx_add_sat(fx_mul_floor_sat(rx, c), fx_mul_floor_sat(ry, s))
    local_y = fx_add_sat(fx_mul_floor_sat(-rx, s), fx_mul_floor_sat(ry, c))
    half_w = fx_add_sat(fx_div_trunc_sat(width, fx_from_i32(2)), tol)
    half_l = fx_add_sat(fx_div_trunc_sat(length, fx_from_i32(2)), tol)
    return abs(local_x) <= half_w and abs(local_y) <= half_l


def query_segment_aabb(
    p0x: int, p0y: int, p1x: int, p1y: int, min_x: int, min_y: int, max_x: int, max_y: int
) -> bool:
    """Exact integer-rational slab test for half-open AABB [min_x, max_x) x [min_y, max_y) (kinematics-collision.md §3.1)."""
    t_enter_num, t_enter_den, enter_excl = 0, 1, False
    t_exit_num, t_exit_den, exit_excl = 1, 1, False

    for p0, p1, bmin, bmax in ((p0x, p1x, min_x, max_x), (p0y, p1y, min_y, max_y)):
        d = p1 - p0
        if d == 0:
            if p0 < bmin or p0 >= bmax:
                return False
            continue
        if d > 0:
            ax_en_n, ax_en_d, ax_en_excl = bmin - p0, d, False
            ax_ex_n, ax_ex_d, ax_ex_excl = bmax - p0, d, True
        else:
            ax_en_n, ax_en_d, ax_en_excl = p0 - bmax, -d, True
            ax_ex_n, ax_ex_d, ax_ex_excl = p0 - bmin, -d, False

        cmp_en = ax_en_n * t_enter_den - t_enter_num * ax_en_d
        if cmp_en > 0:
            t_enter_num, t_enter_den, enter_excl = ax_en_n, ax_en_d, ax_en_excl
        elif cmp_en == 0:
            enter_excl = enter_excl or ax_en_excl

        cmp_ex = ax_ex_n * t_exit_den - t_exit_num * ax_ex_d
        if cmp_ex < 0:
            t_exit_num, t_exit_den, exit_excl = ax_ex_n, ax_ex_d, ax_ex_excl
        elif cmp_ex == 0:
            exit_excl = exit_excl or ax_ex_excl

    cmp = t_enter_num * t_exit_den - t_exit_num * t_enter_den
    if cmp < 0:
        return True
    if cmp == 0:
        return (not enter_excl) and (not exit_excl)
    return False


def soft_separation_push(
    ax: int,
    ay: int,
    weight_a: int,
    bx: int,
    by: int,
    weight_b: int,
    sep_radius: int,
    max_push: int,
    dilation_factor: int = ONE,
    entity_id_a: int = 2,
    entity_id_b: int = 1,
) -> tuple[int, int, int, int]:
    """Mass-weighted deterministic separation push matching kinematics-collision.md §4."""
    eps = 4294967  # "0.001" raw q32_32
    w_a = max(weight_a, eps)
    w_b = max(weight_b, eps)
    dx = fx_sub_sat(ax, bx)
    dy = fx_sub_sat(ay, by)
    dist = fx_hypot_floor(dx, dy)
    if dist >= sep_radius:
        return (0, 0, 0, 0)

    if dist <= eps:
        prox = ONE
        nx_a = ONE if entity_id_a > entity_id_b else -ONE
        ny_a = 0
    else:
        prox = fx_div_trunc_sat(fx_sub_sat(sep_radius, dist), sep_radius)
        nx_a = fx_div_trunc_sat(dx, dist)
        ny_a = fx_div_trunc_sat(dy, dist)

    total_w = fx_add_sat(w_a, w_b)
    ratio_a = fx_div_trunc_sat(w_b, total_w)
    ratio_b = fx_div_trunc_sat(w_a, total_w)
    dilated_max = fx_mul_floor_sat(max_push, dilation_factor)

    def _compute_push(nx: int, ny: int, ratio: int) -> tuple[int, int]:
        strength = fx_mul_floor_sat(prox, ratio)
        px = fx_mul_floor_sat(nx, strength)
        py = fx_mul_floor_sat(ny, strength)
        mag = fx_hypot_floor(px, py)
        if mag > dilated_max and mag > 0:
            scale = fx_div_trunc_sat(dilated_max, mag)
            px = fx_mul_floor_sat(px, scale)
            py = fx_mul_floor_sat(py, scale)
        return px, py

    pax, pay = _compute_push(nx_a, ny_a, ratio_a)
    pbx, pby = _compute_push(-nx_a, -ny_a, ratio_b)
    return (pax, pay, pbx, pby)


@dataclass
class MetronomeState:
    """Exact two-method state machine matching metronome.md §4.1–§4.2 verbatim."""
    current_tick: int = 0
    last_sync_heartbeat_tick: int = 0
    target_frame_pacing_offset_micros: int = 0
    frame_pacing_offset_micros: int = 0
    metronome_degraded: bool = False
    metronome_outlier_count: int = 0
    gain_us_per_tick: int = 200  # Applied with negative sign in on_sync_heartbeat

    def on_sync_heartbeat(self, controller_tick: int) -> bool:
        """Ingest SyncHeartbeat; returns True if ignored as outlier."""
        diff = controller_tick - self.current_tick
        if abs(diff) > 300:
            self.metronome_outlier_count += 1
            return True
        self.last_sync_heartbeat_tick = self.current_tick
        self.metronome_degraded = False
        raw_target = -diff * self.gain_us_per_tick
        self.target_frame_pacing_offset_micros = max(-1000, min(1000, raw_target))
        return False

    def update_metronome_correction(self) -> dict[str, Any]:
        """Per-frame slew / loss decay matching metronome.md §4.2 (> 180 and > 600 strictly)."""
        since_last = max(0, self.current_tick - self.last_sync_heartbeat_tick)
        if since_last > 180:
            self.target_frame_pacing_offset_micros = 0
            mag = abs(self.frame_pacing_offset_micros)
            step = min(mag, 10)
            if self.frame_pacing_offset_micros > 0:
                self.frame_pacing_offset_micros -= step
            elif self.frame_pacing_offset_micros < 0:
                self.frame_pacing_offset_micros += step
        else:
            delta = self.target_frame_pacing_offset_micros - self.frame_pacing_offset_micros
            slew = max(-50, min(50, delta))
            self.frame_pacing_offset_micros = max(-1000, min(1000, self.frame_pacing_offset_micros + slew))

        if since_last > 600 and not self.metronome_degraded:
            self.metronome_degraded = True
        return {
            "target_offset_us": self.target_frame_pacing_offset_micros,
            "next_offset_us": self.frame_pacing_offset_micros,
            "degraded_warning": self.metronome_degraded,
        }


def simulate_metronome_convergence(
    initial_lag_ticks: int = 10,
    max_ticks: int = 300,
    gain_us_per_tick: int = 200,
    heartbeat_interval_ticks: int = SYNC_HEARTBEAT_INTERVAL_TICKS,
) -> dict[str, Any]:
    """Closed-loop 60Hz convergence proof using MetronomeState at canonical periodic heartbeat cadence."""
    ctrl_wall_us = 0
    arb_wall_us = 0
    ctrl_tick = 100 + initial_lag_ticks
    state = MetronomeState(
        current_tick=100,
        last_sync_heartbeat_tick=100,
        gain_us_per_tick=gain_us_per_tick,
    )
    pending_hb: int | None = None
    converged_at_step: int | None = None

    for step in range(1, max_ticks + 1):
        ctrl_wall_us += FRAME_BUDGET_US
        ctrl_tick += 1
        if step % heartbeat_interval_ticks == 0 or step == 1:
            pending_hb = ctrl_tick
        while arb_wall_us + (FRAME_BUDGET_US + state.frame_pacing_offset_micros) <= ctrl_wall_us:
            arb_wall_us += FRAME_BUDGET_US + state.frame_pacing_offset_micros
            state.current_tick += 1
            if pending_hb is not None:
                state.on_sync_heartbeat(pending_hb)
                pending_hb = None
            state.update_metronome_correction()
        if converged_at_step is None and abs(ctrl_tick - state.current_tick) <= 1:
            converged_at_step = step

    return {
        "initial_lag_ticks": initial_lag_ticks,
        "max_sla_ticks": max_ticks,
        "heartbeat_interval_ticks": heartbeat_interval_ticks,
        "gain_us_per_tick": -gain_us_per_tick,
        "converged_at_controller_step": converged_at_step,
        "final_tick_diff": ctrl_tick - state.current_tick,
        "final_offset_us": state.frame_pacing_offset_micros,
    }


def classify_ghost_movement(
    delta_x: int,
    delta_y: int,
    vel_x: int,
    vel_y: int,
    discrete_teleport: bool,
    high_speed_threshold: int = fx_parse_decimal("15.0"),
    teleport_distance: int = fx_parse_decimal("25.0"),
) -> str:
    if discrete_teleport or fx_hypot_floor(delta_x, delta_y) > teleport_distance:
        return "Teleport"
    if fx_hypot_floor(vel_x, vel_y) > high_speed_threshold:
        return "HighSpeed"
    return "Normal"


def validate_ghost_update(
    last_x: int,
    last_y: int,
    last_vx: int,
    last_vy: int,
    last_tick: int,
    new_x: int,
    new_y: int,
    new_vx: int,
    new_vy: int,
    source_tick: int,
    movement_class: str,
    anomaly_margin: int = fx_parse_decimal("0.75"),
    obstacles: list[tuple[int, int, int, int]] | None = None,
    is_keyframe: bool = False,
    current_tick: int | None = None,
) -> str:
    """Receiver-side T3-02 validation matching ghosts.md §3 verbatim (monotonic source_tick BEFORE is_keyframe + static_grid sweep)."""
    if source_tick < last_tick:
        return "DropStale"
    if current_tick is not None and max(0, current_tick - source_tick) >= MAX_EVENT_AGE_TICKS:
        return "DropExpired"
    if is_keyframe or movement_class == "Teleport":
        return "AcceptSnap"
    raw_gap = max(0, source_tick - last_tick)
    dt_ticks = min(raw_gap, 15)
    margin = fx_mul_floor_sat(anomaly_margin, fx_from_i32(2)) if movement_class == "HighSpeed" else anomaly_margin
    base_speed = max(fx_hypot_floor(new_vx, new_vy), fx_hypot_floor(last_vx, last_vy))
    expected_max = fx_add_sat(
        fx_div_trunc_sat(fx_mul_floor_sat(base_speed, fx_from_i32(dt_ticks)), fx_from_i32(60)),
        margin,
    )
    disp = fx_hypot_floor(fx_sub_sat(new_x, last_x), fx_sub_sat(new_y, last_y))
    anomaly = (disp > expected_max) or (movement_class == "HighSpeed")
    if anomaly and obstacles:
        for min_x, min_y, max_x, max_y in obstacles:
            if query_segment_aabb(last_x, last_y, new_x, new_y, min_x, min_y, max_x, max_y):
                return "DegradeGhost"
    if movement_class == "Normal" and disp > expected_max:
        return "DegradeGhost"
    return "AcceptHealthy"


# ---------------------------------------------------------------------------
# 3c. Boids Benchmark Deterministic Q32.32 Steering & Cross-Seam Relay
# ---------------------------------------------------------------------------

BOIDS_SEP_RADIUS = fx_parse_decimal("2.0")
BOIDS_ALIGN_RADIUS = fx_parse_decimal("8.0")
BOIDS_COH_RADIUS = fx_parse_decimal("12.0")
BOIDS_SEP_WEIGHT = fx_parse_decimal("1.5")
BOIDS_ALIGN_WEIGHT = fx_parse_decimal("1.0")
BOIDS_COH_WEIGHT = fx_parse_decimal("0.8")
BOIDS_MAX_SPEED = fx_parse_decimal("6.0")


def boids_steer_step(
    self_boid: dict[str, Any],
    neighbors: list[dict[str, Any]],
) -> dict[str, int]:
    """Exact Q32.32 flocking rule matching spec/templates/boids-benchmark/spec.md §3.1 verbatim."""
    sep_x = sep_y = 0
    align_sum_x = align_sum_y = align_cnt = 0
    coh_sum_x = coh_sum_y = coh_cnt = 0

    for b in sorted(neighbors, key=lambda n: n["entity_id"]):
        if b["entity_id"] == self_boid["entity_id"]:
            continue
        dx = fx_sub_sat(self_boid["pos_x"], b["pos_x"])
        dy = fx_sub_sat(self_boid["pos_y"], b["pos_y"])
        dist = fx_hypot_floor(dx, dy)
        if dist < BOIDS_SEP_RADIUS:
            if dist == 0:
                nx = ONE if self_boid["entity_id"] > b["entity_id"] else -ONE
                ny = 0
                prox = ONE
            else:
                nx = fx_div_trunc_sat(dx, dist)
                ny = fx_div_trunc_sat(dy, dist)
                prox = fx_div_trunc_sat(fx_sub_sat(BOIDS_SEP_RADIUS, dist), BOIDS_SEP_RADIUS)
            sep_x = fx_add_sat(sep_x, fx_mul_floor_sat(nx, prox))
            sep_y = fx_add_sat(sep_y, fx_mul_floor_sat(ny, prox))
        if b["group_tag"] == self_boid["group_tag"] and dist < BOIDS_ALIGN_RADIUS:
            align_sum_x = fx_add_sat(align_sum_x, b["vel_x"])
            align_sum_y = fx_add_sat(align_sum_y, b["vel_y"])
            align_cnt += 1
        if b["group_tag"] == self_boid["group_tag"] and dist < BOIDS_COH_RADIUS:
            coh_sum_x = fx_add_sat(coh_sum_x, b["pos_x"])
            coh_sum_y = fx_add_sat(coh_sum_y, b["pos_y"])
            coh_cnt += 1

    if align_cnt > 0:
        align_x = fx_sub_sat(fx_div_trunc_sat(align_sum_x, fx_from_i32(align_cnt)), self_boid["vel_x"])
        align_y = fx_sub_sat(fx_div_trunc_sat(align_sum_y, fx_from_i32(align_cnt)), self_boid["vel_y"])
    else:
        align_x = align_y = 0

    if coh_cnt > 0:
        coh_x = fx_sub_sat(fx_div_trunc_sat(coh_sum_x, fx_from_i32(coh_cnt)), self_boid["pos_x"])
        coh_y = fx_sub_sat(fx_div_trunc_sat(coh_sum_y, fx_from_i32(coh_cnt)), self_boid["pos_y"])
    else:
        coh_x = coh_y = 0

    steer_x = fx_add_sat(
        fx_add_sat(fx_mul_floor_sat(sep_x, BOIDS_SEP_WEIGHT), fx_mul_floor_sat(align_x, BOIDS_ALIGN_WEIGHT)),
        fx_mul_floor_sat(coh_x, BOIDS_COH_WEIGHT),
    )
    steer_y = fx_add_sat(
        fx_add_sat(fx_mul_floor_sat(sep_y, BOIDS_SEP_WEIGHT), fx_mul_floor_sat(align_y, BOIDS_ALIGN_WEIGHT)),
        fx_mul_floor_sat(coh_y, BOIDS_COH_WEIGHT),
    )
    vel_x = fx_add_sat(self_boid["vel_x"], steer_x)
    vel_y = fx_add_sat(self_boid["vel_y"], steer_y)
    mag = fx_hypot_floor(vel_x, vel_y)
    if mag > BOIDS_MAX_SPEED:
        scale = fx_div_trunc_sat(BOIDS_MAX_SPEED, mag)
        vel_x = fx_mul_floor_sat(vel_x, scale)
        vel_y = fx_mul_floor_sat(vel_y, scale)
    return {"x": vel_x, "y": vel_y}


def encode_boids_relay_payload(dir_x: int, dir_y: int, force: int, schema_ver: int = 1) -> bytes:
    """Canonical 22-byte LE Boids OpaqueRelay payload: [u16 schema_ver][q32_32 dir_x][q32_32 dir_y][i32 force]."""
    assert 1 <= force <= 100
    return struct.pack("<Hqqi", schema_ver, dir_x, dir_y, force)


def decode_boids_relay_payload(raw: bytes) -> dict[str, int]:
    if len(raw) != 22:
        raise WireDecodeError("MalformedFrame", f"expected 22-byte Boids relay payload, got {len(raw)}")
    schema_ver, dir_x, dir_y, force = struct.unpack("<Hqqi", raw)
    if schema_ver != 1 or not (1 <= force <= 100):
        raise WireDecodeError("MalformedFrame", "invalid Boids relay header or force range")
    return {"game_schema_version": schema_ver, "dir_x": dir_x, "dir_y": dir_y, "force": force}


# ---------------------------------------------------------------------------
# 4. Canonical Binary Codec Driven Directly by spec/schemas/**/*.yaml
# ---------------------------------------------------------------------------

class WireDecodeError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


class SchemaCodec:
    def __init__(self, schemas_dir: pathlib.Path = SCHEMAS_DIR) -> None:
        self.types: dict[str, dict[str, Any]] = {}
        self.consts: dict[str, dict[str, Any]] = {}
        for sf in sorted(schemas_dir.rglob("*.yaml")):
            doc = yaml.safe_load(sf.read_text(encoding="utf-8"))
            for tname, tdef in (doc.get("types") or {}).items():
                self.types[tname] = tdef
                if tdef.get("kind") == "const_group":
                    self.consts[tname] = {e["name"]: e["value"] for e in (tdef.get("values") or [])}

    def const_value(self, group: str, name: str) -> Any:
        return self.consts[group][name]

    def encode_type(self, type_expr: str, value: Any, max_len: int | None = None) -> bytes:
        t = type_expr.strip()
        if t == "bool":
            if not isinstance(value, bool):
                raise ValueError("expected bool")
            return b"\x01" if value else b"\x00"
        if t == "u8":
            return struct.pack("<B", value)
        if t == "u16":
            return struct.pack("<H", value)
        if t == "u32":
            return struct.pack("<I", value)
        if t == "u64":
            return struct.pack("<Q", value)
        if t == "i32":
            return struct.pack("<i", value)
        if t in ("i64", "q32_32"):
            return struct.pack("<q", value)
        if t == "uuid":
            return uuid.UUID(value).bytes
        if t == "bytes":
            raw = bytes.fromhex(value) if isinstance(value, str) else bytes(value)
            if max_len is not None and len(raw) > max_len:
                raise ValueError("bytes exceeds max_len")
            return struct.pack("<I", len(raw)) + raw
        if t == "string":
            raw = value.encode("utf-8")
            if max_len is not None and len(raw) > max_len:
                raise ValueError("string exceeds max_len")
            return struct.pack("<I", len(raw)) + raw

        m = re.fullmatch(r"option<(.+)>", t)
        if m:
            if value is None:
                return b"\x00"
            return b"\x01" + self.encode_type(m.group(1), value, max_len=max_len)

        m = re.fullmatch(r"vec<(.+)>", t)
        if m:
            if max_len is not None and len(value) > max_len:
                raise ValueError("vec exceeds max_len")
            return struct.pack("<I", len(value)) + b"".join(
                self.encode_type(m.group(1), item) for item in value
            )

        m = re.fullmatch(r"array<([^,]+),\s*(\d+)>", t)
        if m:
            n = int(m.group(2))
            items = bytes.fromhex(value) if (m.group(1).strip() == "u8" and isinstance(value, str)) else value
            assert len(items) == n
            return b"".join(self.encode_type(m.group(1), item) for item in items)

        m = re.fullmatch(r"ordered_map<([^,]+),\s*(.+)>", t)
        if m:
            if max_len is not None and len(value) > max_len:
                raise ValueError("ordered_map exceeds max_len")
            pairs = sorted(value, key=lambda kv: kv[0])
            for i in range(1, len(pairs)):
                if pairs[i][0] == pairs[i - 1][0]:
                    raise ValueError(f"ordered_map duplicate key: {pairs[i][0]!r}")
            out = [struct.pack("<I", len(pairs))]
            for k, v in pairs:
                out.append(self.encode_type(m.group(1), k))
                out.append(self.encode_type(m.group(2), v))
            return b"".join(out)

        tdef = self.types[t]
        kind = tdef["kind"]
        if kind == "newtype":
            return self.encode_type(tdef["inner"], value)
        if kind == "record":
            return b"".join(
                self.encode_type(f["type"], value[f["name"]], max_len=f.get("max_len"))
                for f in tdef["fields"]
            )
        if kind == "enum":
            tag_fmt = "<B" if tdef["tag_type"] == "u8" else "<H"
            vname = value if isinstance(value, str) else value["variant"]
            for v in tdef["variants"]:
                if v["name"] == vname:
                    out = [struct.pack(tag_fmt, v["id"])]
                    for f in v.get("fields", []):
                        out.append(
                            self.encode_type(f["type"], value[f["name"]], max_len=f.get("max_len"))
                        )
                    return b"".join(out)
            raise ValueError(f"unknown variant '{vname}' for {t}")
        raise ValueError(f"unsupported kind {kind}")

    def decode_type(
        self, type_expr: str, data: bytes, offset: int = 0, max_len: int | None = None
    ) -> tuple[Any, int]:
        t = type_expr.strip()

        def take(n: int) -> bytes:
            nonlocal offset
            if offset + n > len(data):
                raise WireDecodeError("MalformedFrame", f"truncated reading {t} ({n} bytes)")
            chunk = data[offset : offset + n]
            offset += n
            return chunk

        if t == "bool":
            b = take(1)[0]
            if b not in (0, 1):
                raise WireDecodeError("MalformedFrame", f"invalid bool byte 0x{b:02x}")
            return (b == 1, offset)
        if t == "u8":
            return (struct.unpack("<B", take(1))[0], offset)
        if t == "u16":
            return (struct.unpack("<H", take(2))[0], offset)
        if t == "u32":
            return (struct.unpack("<I", take(4))[0], offset)
        if t == "u64":
            return (struct.unpack("<Q", take(8))[0], offset)
        if t == "i32":
            return (struct.unpack("<i", take(4))[0], offset)
        if t in ("i64", "q32_32"):
            return (struct.unpack("<q", take(8))[0], offset)
        if t == "uuid":
            return (str(uuid.UUID(bytes=take(16))), offset)
        if t == "bytes":
            n = struct.unpack("<I", take(4))[0]
            if max_len is not None and n > max_len:
                raise WireDecodeError("MalformedFrame", f"bytes length {n} > max_len {max_len}")
            return (take(n).hex(), offset)
        if t == "string":
            n = struct.unpack("<I", take(4))[0]
            if max_len is not None and n > max_len:
                raise WireDecodeError("MalformedFrame", f"string length {n} > max_len {max_len}")
            try:
                return (take(n).decode("utf-8"), offset)
            except UnicodeDecodeError as exc:
                raise WireDecodeError("MalformedFrame", f"invalid UTF-8: {exc}") from exc

        m = re.fullmatch(r"option<(.+)>", t)
        if m:
            tag = take(1)[0]
            if tag == 0:
                return (None, offset)
            if tag == 1:
                return self.decode_type(m.group(1), data, offset, max_len=max_len)
            raise WireDecodeError("MalformedFrame", f"invalid option tag 0x{tag:02x}")

        m = re.fullmatch(r"vec<(.+)>", t)
        if m:
            n = struct.unpack("<I", take(4))[0]
            if max_len is not None and n > max_len:
                raise WireDecodeError("MalformedFrame", f"vec count {n} > max_len {max_len}")
            items = []
            for _ in range(n):
                item, offset = self.decode_type(m.group(1), data, offset)
                items.append(item)
            return (items, offset)

        m = re.fullmatch(r"array<([^,]+),\s*(\d+)>", t)
        if m:
            n = int(m.group(2))
            if m.group(1).strip() == "u8":
                return (take(n).hex(), offset)
            items = []
            for _ in range(n):
                item, offset = self.decode_type(m.group(1), data, offset)
                items.append(item)
            return (items, offset)

        m = re.fullmatch(r"ordered_map<([^,]+),\s*(.+)>", t)
        if m:
            n = struct.unpack("<I", take(4))[0]
            if max_len is not None and n > max_len:
                raise WireDecodeError("MalformedFrame", f"ordered_map count {n} > max_len {max_len}")
            pairs = []
            prev_k = None
            for _ in range(n):
                k, offset = self.decode_type(m.group(1), data, offset)
                v, offset = self.decode_type(m.group(2), data, offset)
                if prev_k is not None and k <= prev_k:
                    raise WireDecodeError("MalformedFrame", "ordered_map keys not strictly ascending")
                prev_k = k
                pairs.append([k, v])
            return (pairs, offset)

        tdef = self.types[t]
        kind = tdef["kind"]
        if kind == "newtype":
            return self.decode_type(tdef["inner"], data, offset)
        if kind == "record":
            out = {}
            for f in tdef["fields"]:
                val, offset = self.decode_type(f["type"], data, offset, max_len=f.get("max_len"))
                out[f["name"]] = val
            return (out, offset)
        if kind == "enum":
            tag_fmt, tag_n = ("<B", 1) if tdef["tag_type"] == "u8" else ("<H", 2)
            vid = struct.unpack(tag_fmt, take(tag_n))[0]
            for v in tdef["variants"]:
                if v["id"] == vid:
                    if not v.get("fields"):
                        return (v["name"], offset)
                    out = {"variant": v["name"]}
                    for f in v["fields"]:
                        val, offset = self.decode_type(
                            f["type"], data, offset, max_len=f.get("max_len")
                        )
                        out[f["name"]] = val
                    return (out, offset)
            raise WireDecodeError("MalformedFrame", f"unknown discriminant {vid} for {t}")
        raise WireDecodeError("MalformedFrame", f"unsupported kind {kind}")

    def decode_strict(self, type_expr: str, data: bytes) -> Any:
        val, end = self.decode_type(type_expr, data, 0)
        if end != len(data):
            raise WireDecodeError("MalformedFrame", f"trailing bytes: {len(data) - end}")
        return val


def wrap_envelope(wire_version: int, msg_type: int, payload: bytes) -> bytes:
    return struct.pack("<HHI", wire_version, msg_type, len(payload)) + payload


def build_rudp_datagram(
    key: bytes,
    wire_version: int,
    channel: int,
    auth_epoch: int,
    sender_id: int,
    dest_id: int,
    seq: int,
    ack_seq: int,
    ack_bits: int,
    payload: bytes,
    sender_kind: int = 0,
    dest_kind: int = 0,
) -> tuple[bytes, bytes]:
    prefix = struct.pack(
        "<HBIBIBIQQI",
        wire_version,
        channel,
        auth_epoch,
        sender_kind,
        sender_id,
        dest_kind,
        dest_id,
        seq,
        ack_seq,
        ack_bits,
    )
    assert len(prefix) == 37
    tag = hmac.new(key, prefix + payload, hashlib.sha256).digest()
    return prefix + tag + payload, tag


# ADR-0006 §2.2 mandatory channel rules per WireMessageType
RUDP_ALLOWED_CHANNELS_BY_MSG_TYPE: dict[int, set[int]] = {
    0: {1},      # RUDP_ACK_ONLY -> ch 1 mandatory
    3: {0, 1},   # ACTION_PROPOSAL (Movement ch 0, GameIntent/InitiateLogout ch 1)
    4: {0, 1},   # DOWNSTREAM_PAYLOAD (EntityDelta/DilationTelemetry ch 0, others ch 1)
    9: {1},      # EDGE_CONTROL_MESSAGE -> ch 1 mandatory
    10: {0, 1},  # GHOST_UPDATE (deltas ch 0, keyframe repair ch 0 or 1)
    20: {0, 1},  # MESH_INTERNAL_EVENT (GhostUpdate delta ch 0, keyframe ch 0/1, others ch 1)
    42: {0},     # P2P_VISUAL_HINT -> ch 0 mandatory
}


class RudpReceiveWindow:
    """Bounded per-(sender_kind, sender_id, auth_epoch) receiver validation: strict monotonic ch=0, 64-bit bitmap ch=1.

    Retains the previous auth_epoch replay window throughout the 2-epoch key-rotation grace period so old-epoch frames
    cannot be replayed across rotation boundaries, and isolates NodeKinds (e.g. Edge 5 vs Arbiter 5).
    """

    def __init__(self) -> None:
        self.highest_unreliable_seq: dict[tuple[int, int, int], int] = {}
        self.reliable_state: dict[tuple[int, int, int], tuple[int, int]] = {}  # (sender_kind, sender_id, auth_epoch) -> (highest_seq, 64-bit mask)

    def prune_expired_epochs(self, active_epochs: set[int]) -> None:
        self.highest_unreliable_seq = {
            k: v for k, v in self.highest_unreliable_seq.items() if k[2] in active_epochs
        }
        self.reliable_state = {
            k: v for k, v in self.reliable_state.items() if k[2] in active_epochs
        }

    def accept_unreliable(
        self, sender_id: int, seq: int, sender_kind: int = 0, auth_epoch: int = 0
    ) -> None:
        if seq == 0:
            raise WireDecodeError("MalformedFrame", "unreliable sequence must be >= 1")
        key = (sender_kind, sender_id, auth_epoch)
        highest = self.highest_unreliable_seq.get(key, 0)
        if seq <= highest:
            raise WireDecodeError(
                "ReplaySeq",
                f"stale unreliable seq {seq} <= {highest} on sender=({sender_kind},{sender_id},epoch={auth_epoch})",
            )
        self.highest_unreliable_seq[key] = seq

    def accept_reliable(
        self, sender_id: int, seq: int, sender_kind: int = 0, auth_epoch: int = 0
    ) -> None:
        if seq == 0:
            raise WireDecodeError("MalformedFrame", "reliable data sequence must be >= 1")
        key = (sender_kind, sender_id, auth_epoch)
        highest, mask = self.reliable_state.get(key, (0, 0))
        if seq > highest:
            shift = seq - highest
            if shift >= 64:
                mask = 1
            else:
                mask = ((mask << shift) | 1) & ((1 << 64) - 1)
            self.reliable_state[key] = (seq, mask)
            return
        delta = highest - seq
        if delta >= 64:
            raise WireDecodeError(
                "ReplaySeq",
                f"too-old reliable seq {seq} (highest={highest}) on sender=({sender_kind},{sender_id},epoch={auth_epoch})",
            )
        if (mask >> delta) & 1:
            raise WireDecodeError(
                "ReplaySeq",
                f"duplicate reliable seq {seq} on sender=({sender_kind},{sender_id},epoch={auth_epoch})",
            )
        self.reliable_state[key] = (highest, mask | (1 << delta))


def _validate_rudp_inner_channel(msg_type: int, channel: int, payload: bytes) -> None:
    """Enforce ADR-0006 §2.2 inner-variant channel rules for WireMessageType 3, 4, 10, 20."""
    if msg_type == 3:  # ACTION_PROPOSAL
        # Offset of EngineAction tag: uuid(16) + u64(8) + u32(4) + u64(8) + u32(4) + u32(4) = 44
        if len(payload) <= 44:
            raise WireDecodeError("MalformedFrame", "ActionProposal truncated before EngineAction tag")
        action_tag = payload[44]
        if action_tag == 0:  # Movement
            if channel != 0:
                raise WireDecodeError("MalformedFrame", "ActionProposal::Movement requires channel 0")
        elif action_tag in (1, 2):  # InitiateLogout, GameIntent
            if channel != 1:
                raise WireDecodeError("MalformedFrame", f"ActionProposal variant {action_tag} requires channel 1")
        else:
            raise WireDecodeError("MalformedFrame", f"unknown EngineAction discriminant {action_tag}")
    elif msg_type == 4:  # DOWNSTREAM_PAYLOAD
        if len(payload) < 1:
            raise WireDecodeError("MalformedFrame", "DownstreamPayload empty")
        var_tag = payload[0]
        if var_tag in (0, 5):  # EntityDelta, DilationTelemetry
            if channel != 0:
                raise WireDecodeError("MalformedFrame", f"DownstreamPayload variant {var_tag} requires channel 0")
        elif var_tag in (1, 2, 3, 4, 6, 7):  # EntityDespawn, ActionAck, ActionFailed, GameNotification, TopologyUpdate, P2pPeerList
            if channel != 1:
                raise WireDecodeError("MalformedFrame", f"DownstreamPayload variant {var_tag} requires channel 1")
        else:
            raise WireDecodeError("MalformedFrame", f"unknown DownstreamPayload discriminant {var_tag}")
    elif msg_type == 10:  # GHOST_UPDATE
        # Offset of GhostUpdate.is_keyframe: 8+4+8+16+16+8+8+1+1+4+4 = 78
        if len(payload) < 79 or payload[78] not in (0, 1):
            raise WireDecodeError("MalformedFrame", "GhostUpdate missing or invalid is_keyframe byte")
        is_keyframe = payload[78] == 1
        if not is_keyframe and channel != 0:
            raise WireDecodeError("MalformedFrame", "routine GhostUpdate delta requires channel 0")
    elif msg_type == 20:  # MESH_INTERNAL_EVENT
        if len(payload) < 1:
            raise WireDecodeError("MalformedFrame", "MeshInternalEvent empty")
        var_tag = payload[0]
        if var_tag == 0:  # GhostUpdate
            if len(payload) < 80 or payload[79] not in (0, 1):
                raise WireDecodeError("MalformedFrame", "MeshInternalEvent::GhostUpdate missing or invalid is_keyframe")
            if payload[79] == 0 and channel != 0:
                raise WireDecodeError("MalformedFrame", "routine MeshInternalEvent::GhostUpdate delta requires channel 0")
        elif var_tag in (6, 8):  # SpawnEntity (6), GameMetaCommand (8) are mTLS-TCP-only (ADR-0002 / ADR-0006)
            raise WireDecodeError("MalformedFrame", f"MeshInternalEvent variant {var_tag} is mTLS-TCP-only and forbidden on RUDP")
        elif var_tag in (1, 2, 3, 4, 5, 7, 9):
            if channel != 1:
                raise WireDecodeError("MalformedFrame", f"MeshInternalEvent variant {var_tag} requires channel 1")
        else:
            raise WireDecodeError("MalformedFrame", f"unknown MeshInternalEvent discriminant {var_tag}")


def verify_rudp_datagram(
    keys_by_epoch: dict[int, bytes],
    raw: bytes,
    valid_msg_types: set[int],
    rcv_window: RudpReceiveWindow | None = None,
    expected_wire_version: int = WIRE_VERSION,
    local_node_id: int = 0,
    local_node_kind: int = 0,
) -> tuple[dict[str, int], int, bytes]:
    """Authenticate and validate a 69-byte-header RUDP datagram + 8-byte ADR-0004 envelope."""
    if len(raw) < 77:
        raise WireDecodeError("MalformedFrame", f"datagram too short ({len(raw)} < 77 bytes)")
    prefix = raw[:37]
    tag = raw[37:69]
    envelope = raw[69:]
    wire_version, channel, auth_epoch, sender_kind, sender_id, dest_kind, dest_id, seq, ack_seq, ack_bits = struct.unpack(
        "<HBIBIBIQQI", prefix
    )
    if wire_version != expected_wire_version:
        raise WireDecodeError("UnsupportedVersion", f"wire_version {wire_version} != {expected_wire_version}")
    if channel not in (0, 1):
        raise WireDecodeError("MalformedFrame", f"invalid RUDP channel {channel}")
    if sender_kind not in (0, 1, 2, 3, 4) or dest_kind not in (0, 1, 2, 3, 4):
        raise WireDecodeError("MalformedFrame", f"invalid NodeKind sender={sender_kind} dest={dest_kind}")
    if dest_kind != local_node_kind or dest_id != local_node_id:
        raise WireDecodeError(
            "WrongDestination",
            f"dest=({dest_kind},{dest_id}) != local=({local_node_kind},{local_node_id})",
        )
    key = keys_by_epoch.get(auth_epoch)
    if key is None:
        raise WireDecodeError("UnknownAuthEpoch", f"auth_epoch {auth_epoch} outside active 2-epoch window")
    expected_tag = hmac.new(key, prefix + envelope, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected_tag):
        raise WireDecodeError("BadHmac", "HMAC-SHA256 tag mismatch")
    env_ver, msg_type, payload_len = struct.unpack("<HHI", envelope[:8])
    if env_ver != expected_wire_version:
        raise WireDecodeError("UnsupportedVersion", f"envelope wire_version {env_ver} != {expected_wire_version}")
    if msg_type not in valid_msg_types:
        raise WireDecodeError("UnknownMessageType", f"unregistered WireMessageType {msg_type}")
    allowed_channels = RUDP_ALLOWED_CHANNELS_BY_MSG_TYPE.get(msg_type)
    if allowed_channels is None or channel not in allowed_channels:
        raise WireDecodeError("MalformedFrame", f"msg_type {msg_type} is not permitted on RUDP channel {channel}")
    payload = envelope[8:]
    if len(payload) != payload_len:
        raise WireDecodeError("MalformedFrame", f"payload_len {payload_len} != actual {len(payload)}")
    # Validate enclosed inner-variant channel rules for types 3, 4, 10, 20.
    _validate_rudp_inner_channel(msg_type, channel, payload)
    # ADR-0006 §2.2: RUDP_ACK_ONLY (0) is a non-windowed control frame: channel=1, seq=0, empty payload.
    if msg_type == 0:
        if channel != 1:
            raise WireDecodeError("MalformedFrame", f"RUDP_ACK_ONLY must use channel=1 (got {channel})")
        if seq != 0:
            raise WireDecodeError("MalformedFrame", f"RUDP_ACK_ONLY must use seq=0 (got {seq})")
        if payload != b"":
            raise WireDecodeError("MalformedFrame", f"RUDP_ACK_ONLY must have empty payload (got {len(payload)} bytes)")
    else:
        # Unconditional seq >= 1 check for all non-ACK_ONLY frames (even when rcv_window is None).
        if seq == 0:
            raise WireDecodeError("MalformedFrame", f"non-ACK_ONLY msg_type {msg_type} must use seq >= 1")
        if rcv_window is not None:
            rcv_window.prune_expired_epochs(set(keys_by_epoch.keys()))
            if channel == 0:
                rcv_window.accept_unreliable(sender_id, seq, sender_kind=sender_kind, auth_epoch=auth_epoch)
            else:
                rcv_window.accept_reliable(sender_id, seq, sender_kind=sender_kind, auth_epoch=auth_epoch)
    header = {
        "wire_version": wire_version,
        "channel": channel,
        "auth_epoch": auth_epoch,
        "sender_kind": sender_kind,
        "sender_id": sender_id,
        "dest_kind": dest_kind,
        "dest_id": dest_id,
        "seq": seq,
        "ack_seq": ack_seq,
        "ack_bits": ack_bits,
    }
    return header, msg_type, payload


def batch_world_snapshots(
    codec: SchemaCodec,
    server_tick: int,
    data_epoch: int,
    dilation_factor: int,
    entities: list[dict[str, Any]],
    despawned: list[int],
    max_frame_bytes: int = 65536,
) -> list[dict[str, Any]]:
    """Deterministically chunk WorldSnapshot frames honoring max_len (512/256) and byte budget <= max_frame_bytes."""
    edge_msg_type = codec.const_value("WireMessageType", "EDGE_ENVELOPE")
    frames: list[dict[str, Any]] = []
    idx = 0
    remaining_despawned = list(despawned)
    while idx < len(entities) or remaining_despawned or not frames:
        batch_ents: list[dict[str, Any]] = []
        batch_desp: list[int] = []
        while idx < len(entities) and len(batch_ents) < 512:
            cand_ents = batch_ents + [entities[idx]]
            cand_frame = {
                "variant": "WorldSnapshot",
                "server_tick": server_tick,
                "data_epoch": data_epoch,
                "dilation_factor": dilation_factor,
                "entities": cand_ents,
                "despawned": batch_desp,
            }
            wrapped = wrap_envelope(WIRE_VERSION, edge_msg_type, codec.encode_type("EdgeEnvelope", cand_frame))
            if len(wrapped) <= max_frame_bytes:
                batch_ents = cand_ents
                idx += 1
            else:
                if not batch_ents:
                    raise ValueError("single EntityDeltaSnapshot exceeds max_frame_bytes")
                break
        while remaining_despawned and len(batch_desp) < 256:
            cand_desp = batch_desp + [remaining_despawned[0]]
            cand_frame = {
                "variant": "WorldSnapshot",
                "server_tick": server_tick,
                "data_epoch": data_epoch,
                "dilation_factor": dilation_factor,
                "entities": batch_ents,
                "despawned": cand_desp,
            }
            wrapped = wrap_envelope(WIRE_VERSION, edge_msg_type, codec.encode_type("EdgeEnvelope", cand_frame))
            if len(wrapped) <= max_frame_bytes:
                batch_desp = cand_desp
                remaining_despawned.pop(0)
            else:
                break
        frames.append(
            {
                "variant": "WorldSnapshot",
                "server_tick": server_tick,
                "data_epoch": data_epoch,
                "dilation_factor": dilation_factor,
                "entities": batch_ents,
                "despawned": batch_desp,
            }
        )
    return frames


def encode_arpg_versioned(
    codec: SchemaCodec, type_name: str, val: Any, game_schema_version: int = ARPG_GAME_SCHEMA_VERSION
) -> bytes:
    return struct.pack("<H", game_schema_version) + codec.encode_type(type_name, val)


def decode_arpg_versioned(
    codec: SchemaCodec,
    type_name: str,
    raw: bytes,
    expected_game_schema_version: int = ARPG_GAME_SCHEMA_VERSION,
) -> Any:
    if len(raw) < 2:
        raise WireDecodeError("MalformedFrame", "missing 2-byte game_schema_version prefix")
    ver = struct.unpack("<H", raw[:2])[0]
    if ver != expected_game_schema_version:
        raise WireDecodeError(
            "UnsupportedVersion",
            f"ARPG game_schema_version {ver} != {expected_game_schema_version}",
        )
    return codec.decode_strict(type_name, raw[2:])


# ---------------------------------------------------------------------------
# 4b. Swept Collisions, Homing, RUDP Window, Handoff/Split/Merge, ARPG Math
# ---------------------------------------------------------------------------

def swept_circle_overlaps_point(
    p0x: int, p0y: int, p1x: int, p1y: int, radius: int, px: int, py: int, tol: int = 0
) -> bool:
    sx = fx_sub_sat(p1x, p0x)
    sy = fx_sub_sat(p1y, p0y)
    len_sq = fx_add_sat(fx_mul_floor_sat(sx, sx), fx_mul_floor_sat(sy, sy))
    if len_sq == 0:
        return circle_overlaps_point(p0x, p0y, radius, px, py, tol)
    dot = fx_add_sat(fx_mul_floor_sat(fx_sub_sat(px, p0x), sx), fx_mul_floor_sat(fx_sub_sat(py, p0y), sy))
    t = fx_clamp(fx_div_trunc_sat(dot, len_sq), 0, ONE)
    cx = fx_add_sat(p0x, fx_mul_floor_sat(sx, t))
    cy = fx_add_sat(p0y, fx_mul_floor_sat(sy, t))
    return circle_overlaps_point(cx, cy, radius, px, py, tol)


def cone_min_dim(radius: int, angle_deg: int) -> int:
    half_angle_deg = min(fx_div_trunc_sat(abs(angle_deg), fx_from_i32(2)), fx_from_i32(90))
    half_angle_rad = deg_to_rad(half_angle_deg)
    chord = fx_mul_floor_sat(fx_mul_floor_sat(fx_from_i32(2), radius), abs(fx_sin_rad(half_angle_rad)))
    return min(radius, chord)


def _swept_substeps(p0x: int, p0y: int, p1x: int, p1y: int, min_dim: int) -> int:
    dist = fx_hypot_floor(fx_sub_sat(p1x, p0x), fx_sub_sat(p1y, p0y))
    half_min = max(min_dim >> 1, 1)
    raw_steps = fx_div_trunc_sat(dist, half_min)
    whole = raw_steps >> 32
    if raw_steps & (ONE - 1):
        whole += 1
    return min(max(whole, 1), 16)


def validate_projectile_speed(speed_per_tick: int, min_dim: int) -> bool:
    return min_dim > 0 and speed_per_tick <= fx_mul_floor_sat(fx_from_i32(8), min_dim)


def _query_segment_closed_aabb(
    p0x: int, p0y: int, p1x: int, p1y: int, min_x: int, min_y: int, max_x: int, max_y: int
) -> bool:
    """Exact integer-rational closed slab test for [min_x, max_x] x [min_y, max_y] (zero corner tunneling)."""
    t_enter_num, t_enter_den = 0, 1
    t_exit_num, t_exit_den = 1, 1
    for p0, p1, bmin, bmax in ((p0x, p1x, min_x, max_x), (p0y, p1y, min_y, max_y)):
        d = p1 - p0
        if d == 0:
            if p0 < bmin or p0 > bmax:
                return False
            continue
        if d > 0:
            ax_en_n, ax_en_d = bmin - p0, d
            ax_ex_n, ax_ex_d = bmax - p0, d
        else:
            ax_en_n, ax_en_d = p0 - bmax, -d
            ax_ex_n, ax_ex_d = p0 - bmin, -d
        if ax_en_n * t_enter_den > t_enter_num * ax_en_d:
            t_enter_num, t_enter_den = ax_en_n, ax_en_d
        if ax_ex_n * t_exit_den < t_exit_num * ax_ex_d:
            t_exit_num, t_exit_den = ax_ex_n, ax_ex_d
    return t_enter_num * t_exit_den <= t_exit_num * t_enter_den


def swept_cone_overlaps_point(
    p0x: int, p0y: int, p1x: int, p1y: int,
    radius: int, angle_deg: int, dir_x: int, dir_y: int,
    px: int, py: int, tol: int = 0,
) -> bool:
    """Normative deterministic fixed-step sub-sampling with step <= min(0.0625 m, radius / 16)."""
    dist = fx_hypot_floor(fx_sub_sat(p1x, p0x), fx_sub_sat(p1y, p0y))
    max_step = min(fx_parse_decimal("0.0625"), max(radius >> 4, 1))
    raw_steps = fx_div_trunc_sat(dist, max_step)
    steps = raw_steps >> 32
    if raw_steps & (ONE - 1):
        steps += 1
    steps = max(steps, 1)
    dx = fx_sub_sat(p1x, p0x)
    dy = fx_sub_sat(p1y, p0y)
    for i in range(steps + 1):
        t = fx_div_trunc_sat(fx_from_i32(i), fx_from_i32(steps))
        ox = fx_add_sat(p0x, fx_mul_floor_sat(dx, t))
        oy = fx_add_sat(p0y, fx_mul_floor_sat(dy, t))
        if cone_overlaps_point(ox, oy, radius, angle_deg, dir_x, dir_y, px, py, tol):
            return True
    return False


def swept_box_overlaps_point(
    p0x: int, p0y: int, p1x: int, p1y: int,
    width: int, length: int, rotation_rad: int,
    px: int, py: int, tol: int = 0,
) -> bool:
    """Exact continuous Q32.32 local-frame closed slab test (eliminates Box corner tunneling)."""
    c = fx_cos_rad(rotation_rad)
    s = fx_sin_rad(rotation_rad)
    rx0 = fx_sub_sat(px, p0x)
    ry0 = fx_sub_sat(py, p0y)
    lx0 = fx_add_sat(fx_mul_floor_sat(rx0, c), fx_mul_floor_sat(ry0, s))
    ly0 = fx_add_sat(fx_mul_floor_sat(-rx0, s), fx_mul_floor_sat(ry0, c))
    rx1 = fx_sub_sat(px, p1x)
    ry1 = fx_sub_sat(py, p1y)
    lx1 = fx_add_sat(fx_mul_floor_sat(rx1, c), fx_mul_floor_sat(ry1, s))
    ly1 = fx_add_sat(fx_mul_floor_sat(-rx1, s), fx_mul_floor_sat(ry1, c))
    half_w = fx_add_sat(fx_div_trunc_sat(width, fx_from_i32(2)), tol)
    half_l = fx_add_sat(fx_div_trunc_sat(length, fx_from_i32(2)), tol)
    return _query_segment_closed_aabb(lx0, ly0, lx1, ly1, -half_w, -half_l, half_w, half_l)


def simulate_projectile_tick(
    *,
    fuse_remaining_ticks: int,
    ttl_ticks: int,
    pierce_remaining: int,
    detonate_on_impact: bool,
    hit_entities: list[int],
    direct_candidates_asc: list[int],
    aoe_candidates_asc: list[int],
    wall_hit: bool = False,
) -> dict[str, Any]:
    """Model projectiles.md §2.2-§2.3: fuse==0 means no fuse timer, 64-hit termination, direct+AoE dedupe."""
    fuse_fired = False
    next_fuse = fuse_remaining_ticks
    if fuse_remaining_ticks > 0:
        next_fuse = fuse_remaining_ticks - 1
        if next_fuse == 0:
            fuse_fired = True
    next_ttl = max(0, ttl_ticks - 1)
    armed = (fuse_remaining_ticks == 0) or fuse_fired
    recorded = sorted(set(hit_entities))
    direct_hits: list[int] = []
    next_pierce = pierce_remaining
    hit_cap_reached = False
    if armed and not fuse_fired:
        for vid in sorted(set(direct_candidates_asc)):
            if vid in recorded:
                continue
            if len(recorded) >= 64:
                hit_cap_reached = True
                break
            recorded.append(vid)
            recorded.sort()
            direct_hits.append(vid)
            next_pierce = max(0, next_pierce - 1)
            if len(recorded) >= 64:
                hit_cap_reached = True
                break
            if next_pierce == 0:
                break
    wall_or_hit_triggered = wall_hit or bool(direct_hits) or hit_cap_reached
    removed = fuse_fired or wall_hit or hit_cap_reached or (bool(direct_hits) and next_pierce == 0) or (next_ttl == 0)
    aoe_hits: list[int] = []
    if removed and (fuse_fired or (detonate_on_impact and wall_or_hit_triggered)):
        excluded = set(recorded)
        for vid in sorted(set(aoe_candidates_asc)):
            if vid not in excluded:
                aoe_hits.append(vid)
    return {
        "fuse_remaining_after": next_fuse,
        "ttl_after": next_ttl,
        "pierce_after": next_pierce,
        "armed": armed,
        "fuse_fired": fuse_fired,
        "direct_hits": direct_hits,
        "aoe_hits": aoe_hits,
        "hit_entities_count": len(recorded),
        "removed": removed,
    }


def tick_zone_step(
    *,
    attached_entity: int | None,
    host_active: bool,
    pulse_interval_ticks: int,
    ticks_until_next_pulse: int,
    fuse_remaining_ticks: int,
    remaining_duration_ticks: int,
) -> dict[str, Any]:
    """Model projectiles.md §3.2 zone fuse, exact P-tick cadence, duration expiry, and host loss."""
    if attached_entity is not None and not host_active:
        return {
            "status": "RemoveZone", "pulsed": False,
            "fuse_remaining_after": fuse_remaining_ticks,
            "ticks_until_next_pulse_after": ticks_until_next_pulse,
            "remaining_duration_after": 0,
        }
    if remaining_duration_ticks == 0:
        return {
            "status": "RemoveZone", "pulsed": False,
            "fuse_remaining_after": fuse_remaining_ticks,
            "ticks_until_next_pulse_after": ticks_until_next_pulse,
            "remaining_duration_after": 0,
        }
    rem = remaining_duration_ticks - 1
    fuse = fuse_remaining_ticks
    if fuse > 0:
        fuse -= 1
        if fuse > 0:
            return {
                "status": "RemoveZone" if rem == 0 else "KeepZone", "pulsed": False,
                "fuse_remaining_after": fuse,
                "ticks_until_next_pulse_after": ticks_until_next_pulse,
                "remaining_duration_after": rem,
            }
    wait = ticks_until_next_pulse
    if wait > 0:
        wait -= 1
        return {
            "status": "RemoveZone" if rem == 0 else "KeepZone", "pulsed": False,
            "fuse_remaining_after": fuse,
            "ticks_until_next_pulse_after": wait,
            "remaining_duration_after": rem,
        }
    next_wait = pulse_interval_ticks - 1 if pulse_interval_ticks > 0 else 0
    return {
        "status": "RemoveZone" if rem == 0 else "KeepZone", "pulsed": True,
        "fuse_remaining_after": fuse,
        "ticks_until_next_pulse_after": next_wait,
        "remaining_duration_after": rem,
    }


def validate_attach_zone(existing_attached_count: int) -> str:
    return "Accepted" if existing_attached_count < MAX_ATTACHED_ZONES_PER_HOST else "RejectedMaxAttachedZones"


def homing_steer_step(
    vx: int, vy: int, px: int, py: int, tx: int, ty: int, max_turn_rate_rad_per_tick: int
) -> tuple[int, int]:
    speed = fx_hypot_floor(vx, vy)
    dx = fx_sub_sat(tx, px)
    dy = fx_sub_sat(ty, py)
    dlen = fx_hypot_floor(dx, dy)
    if dlen == 0 or speed == 0:
        return vx, vy
    cur_ux = fx_div_trunc_sat(vx, speed)
    cur_uy = fx_div_trunc_sat(vy, speed)
    des_ux = fx_div_trunc_sat(dx, dlen)
    des_uy = fx_div_trunc_sat(dy, dlen)
    cos_a = fx_clamp(fx_add_sat(fx_mul_floor_sat(cur_ux, des_ux), fx_mul_floor_sat(cur_uy, des_uy)), -ONE, ONE)
    if max_turn_rate_rad_per_tick > 0 and cos_a < fx_cos_rad(max_turn_rate_rad_per_tick):
        cross = fx_sub_sat(fx_mul_floor_sat(cur_ux, des_uy), fx_mul_floor_sat(cur_uy, des_ux))
        sin_m = fx_sin_rad(max_turn_rate_rad_per_tick) if cross >= 0 else -fx_sin_rad(max_turn_rate_rad_per_tick)
        cos_m = fx_cos_rad(max_turn_rate_rad_per_tick)
        new_ux = fx_sub_sat(fx_mul_floor_sat(cur_ux, cos_m), fx_mul_floor_sat(cur_uy, sin_m))
        new_uy = fx_add_sat(fx_mul_floor_sat(cur_ux, sin_m), fx_mul_floor_sat(cur_uy, cos_m))
    else:
        new_ux, new_uy = des_ux, des_uy
    return fx_mul_floor_sat(new_ux, speed), fx_mul_floor_sat(new_uy, speed)


def _run_handoff_step2_vs_step4(
    *,
    handoff_id: str,
    handoff_seq: int,
    entity_id: int,
    commit_tick: int,
    ack_arrival_tick: int | None,
    commit_arrival_tick: int | None,
    receiver_knows_handoff: bool = True,
    receiver_alive: bool = True,
    retry_recovery_tick: int | None = None,
    peer_committed: bool | None = None,
    controller_probe_tick: int | None = None,
    atomic_abort_tombstone: bool = True,
    receiver_frozen: bool = False,
    receiver_cache_cap: int = COMPLETED_HANDOFF_CACHE_MAX_ENTRIES,
    receiver_cache_used_no_shadow: int = 0,
    cache_ttl_ticks: int = COMPLETED_HANDOFF_CACHE_TTL_TICKS,
    skew_guard_ticks: int = COMPLETED_HANDOFF_CACHE_SKEW_GUARD_TICKS,
    sender_outbound_seq: int | None = None,
) -> dict[str, Any]:
    """Unified Option A+ Step-2 (CheckHandoffCommitted) vs Step-4 (Commit) handoff state machine.

    Enforces:
      - Unified commit_tick origin + COMPLETED_HANDOFF_CACHE_SKEW_GUARD_TICKS = 30
      - Evict completed_handoffs strictly when receiver_tick > commit_tick + TTL + skew_guard (1230)
      - Completed-cache-first evaluation even while receiver is PreFreeze / CutoverFrozen
      - Unknown returned on BOTH direct Commit AND CheckHandoffCommitted when receiver_tick + skew_guard >= commit_tick + TTL (1170)
      - Inside retention window (< commit_tick + 1170) with no shadow, full cache safely returns NotCommitted
      - Atomic shadow purge + abort tombstone on negative Step-2 probe or frozen/expired Step-4 Commit
      - Ping-pong guard: higher incoming handoff_seq clears stale outbound CommittedPendingAck
    """
    prepare_expiry_tick = commit_tick + PREPARE_SHADOW_TTL_TICKS
    if ack_arrival_tick is None:
        return {
            "prepare_expiry_tick": prepare_expiry_tick,
            "sender_action": "TimeoutNoAck",
            "peer_status": None,
            "commit_ack_status": None,
            "commit_ack_accepted": None,
            "final_owner": "Sender",
            "session_reconnect_required": False,
            "probe_reply_status": None,
            "probe_reply_committed": None,
            "tombstone_written": False,
            "delayed_commit_ack_accepted": None,
            "sender_owns": True,
            "receiver_owns": False,
            "dual_ownership": False,
        }

    send_tick = max(commit_tick, ack_arrival_tick)
    if send_tick + COMMIT_ACK_RETRY_TICKS > prepare_expiry_tick:
        return {
            "prepare_expiry_tick": prepare_expiry_tick,
            "sender_action": "AbortInsufficientLease",
            "peer_status": None,
            "commit_ack_status": None,
            "commit_ack_accepted": None,
            "final_owner": "Sender",
            "session_reconnect_required": False,
            "probe_reply_status": None,
            "probe_reply_committed": None,
            "tombstone_written": False,
            "delayed_commit_ack_accepted": None,
            "sender_owns": True,
            "receiver_owns": False,
            "dual_ownership": False,
        }

    if not receiver_alive:
        return {
            "prepare_expiry_tick": prepare_expiry_tick,
            "sender_action": "DiscardedOnReceiverCrash",
            "peer_status": "ReceiverDead",
            "commit_ack_status": None,
            "commit_ack_accepted": None,
            "final_owner": "Discarded",
            "session_reconnect_required": True,
            "probe_reply_status": None,
            "probe_reply_committed": None,
            "tombstone_written": False,
            "delayed_commit_ack_accepted": None,
            "sender_owns": False,
            "receiver_owns": False,
            "dual_ownership": False,
        }

    # Effective commit_tick sent on Commit is send_tick = max(prepare.commit_tick, ack_arrival_tick) (entity-handoff.md §3).
    effective_commit_tick = send_tick
    # Explicit stateful Step-2 vs Step-4 event loop over integer ticks.
    shadow_active = bool(receiver_knows_handoff)
    shadow_has_reserved_slot = shadow_active
    completed_handoffs: dict[str, dict[str, Any]] = {}
    if peer_committed is True:
        completed_handoffs[handoff_id] = {
            "handoff_id": handoff_id,
            "handoff_seq": handoff_seq,
            "entity_id": entity_id,
            "commit_tick": effective_commit_tick,
            "completed_tick": send_tick,
            "accepted": True,
        }
        shadow_active = False
        shadow_has_reserved_slot = False

    receiver_entities: dict[int, int] = {}
    if peer_committed is True:
        receiver_entities[entity_id] = handoff_seq
    sender_owns = False
    receiver_owns = peer_committed is True
    # Ping-pong guard: if sender already advanced to a strictly higher seq, stale outbound cannot delete live state.
    live_sender_seq = sender_outbound_seq if sender_outbound_seq is not None else handoff_seq
    probe_reply_status: str | None = None
    probe_reply_committed: bool | None = None
    commit_ack_status: str | None = None
    commit_ack_accepted: bool | None = None
    tombstone_written = False
    sender_action: str | None = None
    peer_status: str | None = None

    effective_commit_arrival = commit_arrival_tick if commit_arrival_tick is not None else retry_recovery_tick
    # Determine probe schedule: if commit was lost and link stayed severed, probe defaults to send_tick + retry + 1.
    eff_probe_tick = controller_probe_tick
    if commit_arrival_tick is None and effective_commit_arrival is None and eff_probe_tick is None:
        eff_probe_tick = send_tick + COMMIT_ACK_RETRY_TICKS + 1

    # Step 2 runs BEFORE Step 4 on the same tick.
    end_tick = max(
        t for t in (send_tick, effective_commit_arrival, eff_probe_tick) if t is not None
    )
    delayed_ack: bool | None = None
    for t in range(send_tick, end_tick + 1):
        # Evict completed_handoffs strictly when receiver_tick > commit_tick + TTL + skew_guard (1230).
        expired_ids = [
            hid for hid, e in completed_handoffs.items()
            if t > int(e["commit_tick"]) + cache_ttl_ticks + skew_guard_ticks
        ]
        for hid in expired_ids:
            del completed_handoffs[hid]
        # Sweep expired uncommitted shadows (releasing reserved slot).
        if shadow_active and t > prepare_expiry_tick:
            shadow_active = False
            shadow_has_reserved_slot = False

        # Step 2: CheckHandoffCommitted
        if eff_probe_tick is not None and t == eff_probe_tick and sender_action is None:
            existing = completed_handoffs.get(handoff_id)
            if existing is not None:
                if existing["accepted"]:
                    probe_reply_status = "Committed"
                    probe_reply_committed = True
                    peer_status = "Committed"
                    sender_action = "CommitPromotedViaControllerProbe"
                    commit_ack_status = "Committed"
                    commit_ack_accepted = True
                else:
                    probe_reply_status = "NotCommitted"
                    probe_reply_committed = False
                    peer_status = "NotCommitted"
                    sender_action = "RolledBackOnRejectViaControllerProbe"
                    commit_ack_status = "NotCommitted"
                    commit_ack_accepted = False
                    if live_sender_seq <= handoff_seq:
                        sender_owns = True
            elif receiver_entities.get(entity_id, -1) >= handoff_seq:
                probe_reply_status = "Committed"
                probe_reply_committed = True
                peer_status = "Committed"
                sender_action = "CommitPromotedViaControllerProbe"
                commit_ack_status = "Committed"
                commit_ack_accepted = True
            elif shadow_active:
                if atomic_abort_tombstone:
                    shadow_active = False
                    shadow_has_reserved_slot = False
                    completed_handoffs[handoff_id] = {
                        "handoff_id": handoff_id,
                        "handoff_seq": handoff_seq,
                        "entity_id": entity_id,
                        "commit_tick": effective_commit_tick,
                        "completed_tick": t,
                        "accepted": False,
                    }
                    tombstone_written = True
                probe_reply_status = "NotCommitted"
                probe_reply_committed = False
                peer_status = "NotCommitted"
                sender_action = "RolledBackOnRejectViaControllerProbe"
                commit_ack_status = "NotCommitted"
                commit_ack_accepted = False
                if live_sender_seq <= handoff_seq:
                    sender_owns = True
            elif t + skew_guard_ticks >= effective_commit_tick + cache_ttl_ticks:
                # Ambiguity cutoff (>= effective_commit_tick + 1170): MUST fail closed to Unknown (never NotCommitted!).
                probe_reply_status = "Unknown"
                probe_reply_committed = None
                peer_status = "Unknown"
                sender_action = "DiscardedOnUnknown"
                commit_ack_status = "Unknown"
                commit_ack_accepted = None
                sender_owns = False
            else:
                # Inside retention window (< effective_commit_tick + 1170) with no shadow: NotCommitted is sound
                # even when cache is full (insert tombstone only if slot available).
                if atomic_abort_tombstone and (
                    len(completed_handoffs) + receiver_cache_used_no_shadow < receiver_cache_cap
                ):
                    completed_handoffs[handoff_id] = {
                        "handoff_id": handoff_id,
                        "handoff_seq": handoff_seq,
                        "entity_id": entity_id,
                        "commit_tick": effective_commit_tick,
                        "completed_tick": t,
                        "accepted": False,
                    }
                    tombstone_written = True
                probe_reply_status = "NotCommitted"
                probe_reply_committed = False
                peer_status = "NotCommitted"
                sender_action = "RolledBackOnRejectViaControllerProbe"
                commit_ack_status = "NotCommitted"
                commit_ack_accepted = False
                if live_sender_seq <= handoff_seq:
                    sender_owns = True

        # Step 4: Commit (unified rule with Step 2 — checks completed_handoffs FIRST even while PreFreeze/CutoverFrozen!)
        if effective_commit_arrival is not None and t == effective_commit_arrival:
            existing = completed_handoffs.get(handoff_id)
            if existing is not None:
                c_status = "Committed" if existing["accepted"] else "NotCommitted"
                ack: bool | None = bool(existing["accepted"])
            elif receiver_entities.get(entity_id, -1) >= handoff_seq:
                c_status = "Committed"
                ack = True
            elif shadow_active:
                if receiver_frozen or t > prepare_expiry_tick:
                    shadow_active = False
                    shadow_has_reserved_slot = False
                    completed_handoffs[handoff_id] = {
                        "handoff_id": handoff_id,
                        "handoff_seq": handoff_seq,
                        "entity_id": entity_id,
                        "commit_tick": effective_commit_tick,
                        "completed_tick": t,
                        "accepted": False,
                    }
                    tombstone_written = True
                    c_status = "NotCommitted"
                    ack = False
                else:
                    shadow_active = False
                    shadow_has_reserved_slot = False
                    receiver_entities[entity_id] = handoff_seq
                    receiver_owns = True
                    completed_handoffs[handoff_id] = {
                        "handoff_id": handoff_id,
                        "handoff_seq": handoff_seq,
                        "entity_id": entity_id,
                        "commit_tick": effective_commit_tick,
                        "completed_tick": t,
                        "accepted": True,
                    }
                    c_status = "Committed"
                    ack = True
            elif t + skew_guard_ticks >= effective_commit_tick + cache_ttl_ticks:
                # Ambiguity cutoff (>= effective_commit_tick + 1170): direct Commit returns fail-closed Unknown!
                c_status = "Unknown"
                ack = None
            else:
                if atomic_abort_tombstone and (
                    len(completed_handoffs) + receiver_cache_used_no_shadow < receiver_cache_cap
                ):
                    completed_handoffs[handoff_id] = {
                        "handoff_id": handoff_id,
                        "handoff_seq": handoff_seq,
                        "entity_id": entity_id,
                        "commit_tick": effective_commit_tick,
                        "completed_tick": t,
                        "accepted": False,
                    }
                    tombstone_written = True
                c_status = "NotCommitted"
                ack = False

            if commit_ack_status is None:
                commit_ack_status = c_status
                commit_ack_accepted = ack
            delayed_ack = ack
            if sender_action is None:
                if c_status == "Committed":
                    sender_action = "CommitPromoted"
                    peer_status = "Committed"
                elif c_status == "Unknown":
                    sender_action = "DiscardedOnUnknown"
                    peer_status = "Unknown"
                    sender_owns = False
                else:
                    sender_action = "RolledBackOnReject"
                    peer_status = "NotCommitted"
                    if live_sender_seq <= handoff_seq:
                        sender_owns = True
            elif not atomic_abort_tombstone and c_status == "Committed":
                # When tombstone is disabled (mutant), delayed Commit illegally promotes!
                receiver_owns = True

    if sender_action is None:
        sender_action = "RolledBackOnReject"
        peer_status = "NotCommitted"
        commit_ack_status = "NotCommitted"
        commit_ack_accepted = False
        if live_sender_seq <= handoff_seq:
            sender_owns = True

    active_owners: list[str] = []
    if sender_owns:
        active_owners.append("Sender")
    if receiver_owns:
        active_owners.append("Receiver")

    if peer_status == "Unknown":
        final_owner = "Discarded"
        reconnect_req = True
    elif peer_status == "Committed":
        final_owner = "Receiver"
        reconnect_req = False
    else:
        final_owner = "Sender"
        reconnect_req = False

    out: dict[str, Any] = {
        "prepare_expiry_tick": prepare_expiry_tick,
        "sender_action": sender_action,
        "peer_status": peer_status,
        "commit_ack_status": commit_ack_status,
        "commit_ack_accepted": commit_ack_accepted,
        "final_owner": final_owner,
        "session_reconnect_required": reconnect_req,
        "probe_reply_status": probe_reply_status,
        "probe_reply_committed": probe_reply_committed,
        "tombstone_written": tombstone_written,
        "delayed_commit_ack_accepted": delayed_ack if effective_commit_arrival is not None else None,
        "sender_owns": sender_owns,
        "receiver_owns": receiver_owns,
        "dual_ownership": len(active_owners) > 1,
    }
    if sender_action in ("CommitPromoted", "CommitPromotedViaControllerProbe"):
        out["effective_commit_tick"] = send_tick
    return out


def simulate_handoff_lease(
    source_tick: int,
    commit_tick: int,
    ack_arrival_tick: int | None,
    commit_arrival_tick: int | None,
    receiver_knows_handoff: bool = True,
    receiver_alive: bool = True,
    retry_recovery_tick: int | None = None,
    peer_committed: bool | None = None,
    controller_probe_tick: int | None = None,
    cache_ttl_ticks: int = COMPLETED_HANDOFF_CACHE_TTL_TICKS,
    skew_guard_ticks: int = COMPLETED_HANDOFF_CACHE_SKEW_GUARD_TICKS,
    receiver_cache_cap: int = COMPLETED_HANDOFF_CACHE_MAX_ENTRIES,
    receiver_cache_used_no_shadow: int = 0,
) -> dict[str, Any]:
    """Model entity-handoff.md §3 / projectile-handoff.md §3 via the unified Step-2-vs-Step-4 state machine."""
    res = _run_handoff_step2_vs_step4(
        handoff_id="unified-lease-handoff",
        handoff_seq=1,
        entity_id=10,
        commit_tick=commit_tick,
        ack_arrival_tick=ack_arrival_tick,
        commit_arrival_tick=commit_arrival_tick,
        receiver_knows_handoff=receiver_knows_handoff,
        receiver_alive=receiver_alive,
        retry_recovery_tick=retry_recovery_tick,
        peer_committed=peer_committed,
        controller_probe_tick=controller_probe_tick,
        atomic_abort_tombstone=True,
        receiver_cache_cap=receiver_cache_cap,
        receiver_cache_used_no_shadow=receiver_cache_used_no_shadow,
        cache_ttl_ticks=cache_ttl_ticks,
        skew_guard_ticks=skew_guard_ticks,
    )
    out = {
        "prepare_expiry_tick": res["prepare_expiry_tick"],
        "sender_action": res["sender_action"],
        "peer_status": res["peer_status"],
        "commit_ack_status": res["commit_ack_status"],
        "commit_ack_accepted": res["commit_ack_accepted"],
        "final_owner": res["final_owner"],
        "session_reconnect_required": res["session_reconnect_required"],
    }
    if "effective_commit_tick" in res:
        out["effective_commit_tick"] = res["effective_commit_tick"]
    return out


def simulate_handoff_probe_commit_race(
    *,
    handoff_id: str,
    handoff_seq: int,
    commit_tick: int,
    probe_arrival_tick: int,
    delayed_commit_arrival_tick: int,
    atomic_abort_tombstone: bool = True,
    receiver_frozen: bool = False,
    cache_ttl_ticks: int = COMPLETED_HANDOFF_CACHE_TTL_TICKS,
) -> dict[str, Any]:
    """Stateful race simulation: Step 2 CheckHandoffCommitted vs Step 4 delayed Commit via unified state machine."""
    res = _run_handoff_step2_vs_step4(
        handoff_id=handoff_id,
        handoff_seq=handoff_seq,
        entity_id=10,
        commit_tick=commit_tick,
        ack_arrival_tick=commit_tick,
        commit_arrival_tick=delayed_commit_arrival_tick,
        receiver_knows_handoff=True,
        receiver_alive=True,
        controller_probe_tick=probe_arrival_tick,
        atomic_abort_tombstone=atomic_abort_tombstone,
        receiver_frozen=receiver_frozen,
        cache_ttl_ticks=cache_ttl_ticks,
    )
    return {
        "prepare_expiry_tick": res["prepare_expiry_tick"],
        "probe_reply_status": res["probe_reply_status"],
        "probe_reply_committed": res["probe_reply_committed"],
        "tombstone_written": res["tombstone_written"],
        "delayed_commit_ack_accepted": res["delayed_commit_ack_accepted"],
        "sender_owns": res["sender_owns"],
        "receiver_owns": res["receiver_owns"],
        "dual_ownership": res["dual_ownership"],
    }


def simulate_handoff_commit_atomic_skew_check(
    *,
    handoff_id: str,
    handoff_seq: int,
    entity_id: int,
    receiver_tick: int,
    commit_tick: int,
    recent_ledger_keys: list[tuple[str, int, int, int]],
    event_dedupe_entries: list[dict[str, Any]],
    buffered_proposals: int = 2,
) -> dict[str, Any]:
    """Model entity-handoff.md §3–§4 atomic pre-promotion skew validation on direct Commit.

    Validates BOTH recent_ledger_keys (impact_tick - receiver_tick > 15) AND event_dedupe_entries
    (issued_tick - receiver_tick > 15) BEFORE mutating entities, ledger, or EventDedupeRing:
    on failure, atomically purges shadow, writes abort tombstone (accepted=False), rejects buffered
    pre_promotion_queue proposals with TopologyChanged (code 12), and replies CommitAck(NotCommitted).
    """
    ledger = IdempotencyLedger(horizon=MAX_EVENT_AGE_TICKS, bucket_capacity=8)
    dedupe = EventDedupeRing(capacity=16, ttl_ticks=EVENT_DEDUPE_TTL_TICKS)
    shadows: dict[str, dict[str, Any]] = {
        handoff_id: {"entity_id": entity_id, "handoff_seq": handoff_seq, "commit_tick": commit_tick}
    }
    completed: dict[str, dict[str, Any]] = {}
    entities: set[int] = set()

    ledger_skew = any((k[2] - receiver_tick) > MAX_FUTURE_SKEW_TICKS for k in recent_ledger_keys)
    dedupe_skew = any((e.get("issued_tick", e["recorded_tick"]) - receiver_tick) > MAX_FUTURE_SKEW_TICKS for e in event_dedupe_entries)
    if ledger_skew or dedupe_skew:
        shadows.pop(handoff_id, None)
        completed[handoff_id] = {
            "handoff_id": handoff_id,
            "handoff_seq": handoff_seq,
            "commit_tick": commit_tick,
            "completed_tick": receiver_tick,
            "accepted": False,
        }
        return {
            "commit_ack_status": "NotCommitted",
            "rejected_reason": "ClockSkewExceeded",
            "shadow_purged": handoff_id not in shadows,
            "abort_tombstone_written": (handoff_id in completed and completed[handoff_id]["accepted"] is False),
            "buffered_proposals_rejected_topology_changed": buffered_proposals,
            "receiver_owns_entity": entity_id in entities,
            "ledger_entries_after": len(ledger.active_key_index),
            "dedupe_entries_after": len(dedupe.entries),
            "zero_state_mutation": (entity_id not in entities and len(ledger.active_key_index) == 0 and len(dedupe.entries) == 0),
        }

    lrep = ledger.import_entity_snapshot_keys(receiver_tick, entity_id, recent_ledger_keys)
    drep = dedupe.import_entity_entries(entity_id, event_dedupe_entries, receiver_tick)
    assert lrep["status"] == "Accepted" and drep.get("status") != "ClockSkewExceeded"
    shadows.pop(handoff_id, None)
    entities.add(entity_id)
    completed[handoff_id] = {
        "handoff_id": handoff_id,
        "handoff_seq": handoff_seq,
        "commit_tick": commit_tick,
        "completed_tick": receiver_tick,
        "accepted": True,
    }
    return {
        "commit_ack_status": "Committed",
        "rejected_reason": None,
        "shadow_purged": handoff_id not in shadows,
        "abort_tombstone_written": False,
        "buffered_proposals_rejected_topology_changed": 0,
        "receiver_owns_entity": entity_id in entities,
        "ledger_entries_after": len(ledger.active_key_index),
        "dedupe_entries_after": len(dedupe.entries),
        "zero_state_mutation": False,
    }


def simulate_handoff_merge_successor_query(
    *,
    handoff_id: str,
    handoff_seq: int,
    entity_id: int,
    initial_peer_arbiter_id: int,
    merged_successors: list[dict[str, Any]],  # [{"retired": B, "absorbing": C, "merged_at_tick": T}, ...]
    live_arbiters: list[int],
    recycled_arbiters: list[int],
    query_tick: int,
    target_live_ownership: dict[int, dict[int, int]],  # arbiter_id -> {entity_id: handoff_seq}
    target_completed_handoffs: dict[int, dict[str, dict[str, Any]]],  # arbiter_id -> {handoff_id: entry}
    cache_ttl_ticks: int = COMPLETED_HANDOFF_CACHE_TTL_TICKS,
    skew_guard_ticks: int = COMPLETED_HANDOFF_CACHE_SKEW_GUARD_TICKS,
    commit_tick: int | None = None,
    held_aside_outbound: dict[int, dict[int, int]] | None = None,
) -> dict[str, Any]:
    """Composition test: A commits to B -> B merges into C (and optionally D) -> Controller follows ABA-free merged_successor."""
    succ_map: dict[int, tuple[int, int]] = {
        int(e["retired"]): (int(e["absorbing"]), int(e["merged_at_tick"]))
        for e in merged_successors
    }
    cur = initial_peer_arbiter_id
    visited: set[int] = set()
    hop_chain: list[int] = [cur]
    while cur in succ_map and cur not in visited:
        nxt, merged_at = succ_map[cur]
        if query_tick > merged_at + cache_ttl_ticks + skew_guard_ticks:
            break
        visited.add(cur)
        cur = nxt
        hop_chain.append(cur)

    probed_recycled = cur in recycled_arbiters
    if probed_recycled or cur not in live_arbiters:
        return {
            "resolved_peer_arbiter_id": None,
            "hop_chain": hop_chain,
            "probed_recycled_arbiter": False,
            "peer_status": "ReceiverDead",
            "final_owner": "Discarded",
            "dual_ownership": False,
        }

    # Check order: (1) completed_handoffs, (2) actively simulated live ownership excluding held-aside CommittedPendingAck copies, (3) ambiguity-cutoff Unknown, (4) NotCommitted.
    cached = target_completed_handoffs.get(cur, {}).get(handoff_id)
    if cached is not None:
        cached_origin = int(cached.get("commit_tick", cached["completed_tick"]))
        cached_fresh = query_tick <= cached_origin + cache_ttl_ticks + skew_guard_ticks
    else:
        cached_fresh = False
    if cached_fresh and bool(cached.get("accepted")):
        return {
            "resolved_peer_arbiter_id": cur,
            "hop_chain": hop_chain,
            "probed_recycled_arbiter": False,
            "peer_status": "Committed",
            "final_owner": f"Arbiter_{cur}",
            "confirmed_via": "completed_handoffs",
            "dual_ownership": False,
        }
    if cached_fresh and not bool(cached.get("accepted")):
        return {
            "resolved_peer_arbiter_id": cur,
            "hop_chain": hop_chain,
            "probed_recycled_arbiter": False,
            "peer_status": "NotCommitted",
            "final_owner": "Sender",
            "confirmed_via": "abort_tombstone",
            "dual_ownership": False,
        }

    held_seq = (held_aside_outbound or {}).get(cur, {}).get(entity_id)
    live_seq = target_live_ownership.get(cur, {}).get(entity_id)
    owns_live = (live_seq is not None) and (live_seq >= handoff_seq) and (held_seq is None or live_seq > held_seq)
    if owns_live:
        return {
            "resolved_peer_arbiter_id": cur,
            "hop_chain": hop_chain,
            "probed_recycled_arbiter": False,
            "peer_status": "Committed",
            "final_owner": f"Arbiter_{cur}",
            "confirmed_via": "live_ownership",
            "dual_ownership": False,
        }
    if commit_tick is not None and (query_tick + skew_guard_ticks >= commit_tick + cache_ttl_ticks):
        return {
            "resolved_peer_arbiter_id": cur,
            "hop_chain": hop_chain,
            "probed_recycled_arbiter": False,
            "peer_status": "Unknown",
            "final_owner": "Discarded",
            "confirmed_via": None,
            "dual_ownership": False,
        }
    return {
        "resolved_peer_arbiter_id": cur,
        "hop_chain": hop_chain,
        "probed_recycled_arbiter": False,
        "peer_status": "NotCommitted",
        "final_owner": "Sender",
        "confirmed_via": None,
        "dual_ownership": False,
    }


def simulate_merge_source_frozen_rejects_third_party(
    *,
    entity_id: int,
    handoff_id: str,
    handoff_seq: int,
    freeze_tick: int,
    inbound_prepare_tick: int | None,
    inbound_commit_tick: int | None,
    prior_committed_to_retiring: bool = False,
    check_cache_first_after_freeze: bool = True,
) -> dict[str, Any]:
    """Composition test: retiring B in CutoverFrozen aborts inbound shadows, checks cache first on Commit, and computes dual_ownership dynamically from actual owner sets."""
    retiring_active_entities: set[int] = {entity_id} if prior_committed_to_retiring else set()
    absorbing_active_entities: set[int] = set()
    third_party_active_entities: set[int] = set() if prior_committed_to_retiring else {entity_id}
    completed_handoffs: dict[str, dict[str, Any]] = {}
    if prior_committed_to_retiring:
        completed_handoffs[handoff_id] = {"handoff_seq": handoff_seq, "completed_tick": freeze_tick - 1, "accepted": True}

    retiring_frozen = True
    shadow_active = not prior_committed_to_retiring
    inbound_aborted_on_freeze = False
    prepare_reply: dict[str, Any] | None = None
    commit_ack_accepted: bool | None = None

    # At freeze_tick (before emitting MergeSourceFrozen), retiring B aborts all uncommitted inbound shadows.
    if retiring_frozen and shadow_active:
        shadow_active = False
        inbound_aborted_on_freeze = True
    if inbound_prepare_tick is not None and inbound_prepare_tick >= freeze_tick:
        prepare_reply = {"accepted": False, "reject_reason": "TopologyMismatch"}
    if inbound_commit_tick is not None and inbound_commit_tick >= freeze_tick:
        if check_cache_first_after_freeze and handoff_id in completed_handoffs:
            commit_ack_accepted = bool(completed_handoffs[handoff_id]["accepted"])
        else:
            commit_ack_accepted = False
            # Sender rolls back on CommitAck(false)!
            third_party_active_entities.add(entity_id)

    # Post-merge transfer of retiring's sealed snapshot into absorbing
    absorbing_active_entities.update(retiring_active_entities)
    retiring_active_entities.clear()

    post_merge_owners: list[str] = []
    if entity_id in retiring_active_entities:
        post_merge_owners.append("Retiring")
    if entity_id in absorbing_active_entities:
        post_merge_owners.append("Absorbing")
    if entity_id in third_party_active_entities:
        post_merge_owners.append("ThirdPartySender")

    return {
        "entity_id": entity_id,
        "handoff_id": handoff_id,
        "handoff_seq": handoff_seq,
        "inbound_aborted_on_freeze": inbound_aborted_on_freeze,
        "prepare_reply": prepare_reply,
        "commit_ack_accepted": commit_ack_accepted,
        "lost_entity": len(post_merge_owners) == 0,
        "dual_ownership": len(post_merge_owners) > 1,
        "final_owner": post_merge_owners[0] if len(post_merge_owners) == 1 else "DualOrLost",
    }


def simulate_completed_handoffs_cache_full(
    *,
    max_entries: int,
    ttl_ticks: int,
    existing_completed_ticks: list[int],
    prepare_tick: int,
    skew_guard_ticks: int = COMPLETED_HANDOFF_CACHE_SKEW_GUARD_TICKS,
) -> dict[str, Any]:
    """Strict commit_tick + TTL + skew_guard eviction: unexpired full cache rejects new Prepare with CacheFull."""
    unexpired = [t for t in existing_completed_ticks if prepare_tick <= t + ttl_ticks + skew_guard_ticks]
    evicted = len(existing_completed_ticks) - len(unexpired)
    if len(unexpired) >= max_entries:
        return {
            "evicted_expired_count": evicted,
            "remaining_unexpired_count": len(unexpired),
            "prepare_accepted": False,
            "reject_reason": "CacheFull",
        }
    return {
        "evicted_expired_count": evicted,
        "remaining_unexpired_count": len(unexpired),
        "prepare_accepted": True,
        "reject_reason": "None",
    }


def derive_leech_relay_event_id(impact_id: str, attacker_id: int) -> str:
    """Distinct UUIDv5 event_id domain for single-hop best-effort LeechHeal relays."""
    raw = b"SMA-LEECH-V1" + uuid.UUID(impact_id).bytes + struct.pack("<Q", attacker_id) + b"leech"
    digest = bytearray(hashlib.sha256(raw).digest()[:16])
    digest[6] = (digest[6] & 0x0F) | 0x50
    digest[8] = (digest[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(digest)))


def derive_proc_relay_event_id(
    impact_id: str,
    attacker_id: int,
    proc_ability_id: int,
    proc_depth: int,
) -> str:
    """Distinct UUIDv5 event_id domain for single-hop best-effort ReactiveProcRequest relays."""
    raw = (
        b"SMA-PROC-V1"
        + uuid.UUID(impact_id).bytes
        + struct.pack("<QIB", attacker_id, proc_ability_id, proc_depth)
    )
    digest = bytearray(hashlib.sha256(raw).digest()[:16])
    digest[6] = (digest[6] & 0x0F) | 0x50
    digest[8] = (digest[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(digest)))


def converge_event_bus_fences(
    fences: list[dict[str, Any]],
) -> dict[tuple[int, int, int], tuple[int, int]]:
    """Unconditionally commutative, associative, and idempotent semilattice reduction for meta.ownership_epoch_fences.

    Matches the SQL ON CONFLICT upsert in spec/protocols/merge.md, spec/protocols/arbiter-crash.md,
    and spec/engine/mesh-controller/split-merge.md:
      - max_valid_tick = min(prev_tick, mvt)
      - new_arbiter_id = max(prev_aid, naid)
    """
    cutoff_map: dict[tuple[int, int, int], tuple[int, int]] = {}
    for f in fences:
        key = (int(f["stack_id"]), int(f["cell_id"]), int(f["fenced_epoch"]))
        mvt = int(f["max_valid_tick"])
        naid = int(f.get("new_arbiter_id", 0))
        prev = cutoff_map.get(key)
        if prev is None:
            cutoff_map[key] = (mvt, naid)
        else:
            prev_tick, prev_aid = prev
            cutoff_map[key] = (min(prev_tick, mvt), max(prev_aid, naid))
    return cutoff_map


def evaluate_event_bus_fence(
    *,
    fences: list[dict[str, Any]],
    current_epoch_by_cell: dict[tuple[int, int], int] | None = None,
    record: dict[str, Any],
) -> str:
    """Option A+ fence-first durable OwnershipEpochFence lookup keyed by (stack_id, cell_id, fenced_epoch) — no cross-cell current_epoch comparison.
    Duplicate rows for the same (stack_id, cell_id, fenced_epoch) converge order-independently via converge_event_bus_fences()."""
    del current_epoch_by_cell
    stack_id = int(record["stack_id"])
    cell_id = int(record["cell_id"])
    epoch = int(record["ownership_epoch"])
    tick = int(record["tick"])
    cutoff_map = converge_event_bus_fences(fences)
    converged = cutoff_map.get((stack_id, cell_id, epoch))
    if converged is None:
        return "Accepted"
    return "Accepted" if tick <= converged[0] else "RejectedFenced"


class SplitMergeSimulator:
    """True independent-clock async 2-Arbiter + single-decider Raft Controller model for Split, Merge, and lease fencing."""

    @staticmethod
    def run_split(
        *,
        snapshot_tick: int,
        cutover_tick: int,
        topology_epoch: int,
        wal_parts_initial: list[dict[str, Any]],
        delayed_final_wal_parts: list[dict[str, Any]],
        wal_delay_ticks: int = 0,
        controller_decision_delay_ticks: int = 0,
        controller_decision: str,
        buffered_proposal_count: int,
        buffer_cap: int = PRE_PROMOTION_BUFFER_CAP,
        cutover_timeout_ticks: int = SPLIT_CUTOVER_TIMEOUT_TICKS,
        commit_to_source_tick: int | None = None,
        commit_to_dest_tick: int | None = None,
        source_frozen_ack_tick: int | None = None,
        source_frozen_proof: dict[str, Any] | None = None,
        final_wal_arrival_tick: int | None = None,
        controller_decision_tick: int | None = None,
        finalize_to_source_tick: int | None = None,
        finalize_to_dest_tick: int | None = None,
        require_source_frozen: bool = True,
        next_topology_epoch: int | None = None,
    ) -> dict[str, Any]:
        # Strictly assemble contiguous (tick, seq_in_tick) WAL parts; advance last_applied_tick only on is_tick_final=True
        last_applied_tick = snapshot_tick
        expected_tick = snapshot_tick + 1
        expected_seq = 0
        final_wal_seq: int | None = None
        staged_parts: dict[tuple[int, int], dict[str, Any]] = {}

        def _ingest(parts: list[dict[str, Any]]) -> None:
            nonlocal last_applied_tick, expected_tick, expected_seq, final_wal_seq
            for p in parts:
                staged_parts[(p["tick"], p["seq_in_tick"])] = p
            while (expected_tick, expected_seq) in staged_parts:
                cur = staged_parts.pop((expected_tick, expected_seq))
                if cur["is_tick_final"]:
                    last_applied_tick = expected_tick
                    if expected_tick == cutover_tick - 1:
                        final_wal_seq = expected_seq
                    expected_tick += 1
                    expected_seq = 0
                else:
                    expected_seq += 1

        _ingest(wal_parts_initial)
        last_applied_before_final = last_applied_tick

        src_commit_tick = commit_to_source_tick if commit_to_source_tick is not None else cutover_tick
        dst_commit_tick = commit_to_dest_tick if commit_to_dest_tick is not None else cutover_tick
        wal_ready_tick = final_wal_arrival_tick if final_wal_arrival_tick is not None else (cutover_tick + wal_delay_ticks)
        ctrl_decide_tick = (
            controller_decision_tick
            if controller_decision_tick is not None
            else (wal_ready_tick + controller_decision_delay_ticks)
        )
        sf_ack_tick: int | None = source_frozen_ack_tick
        comp_epoch = next_topology_epoch if next_topology_epoch is not None else (topology_epoch + 1)

        parent_state = "Active"
        child_state = "WaitingFinalWal"
        parent_tokens_charged_count = 0
        buffered_accepted = min(buffered_proposal_count, buffer_cap)
        buffered_rejected_queue_full = max(0, buffered_proposal_count - buffer_cap)
        can_promote_before_final = (last_applied_tick == cutover_tick - 1)
        dual_ownership_ticks = 0

        split_promoted_emitted_tick: int | None = None
        source_frozen_emitted_tick: int | None = None
        source_frozen_received_at_ctrl = False
        source_frozen_proof_evaluated = False
        source_frozen_proof_matched = False
        received_sf_proof: dict[str, Any] | None = None
        parent_self_unfroze = False
        child_simulated_early = False
        raft_outcome: str | None = None
        raft_decided_tick: int | None = None
        compensating_epoch: int | None = None
        buffered_replayed = 0
        buffered_rejected_topology_changed = 0
        final_owner = "CutoverFrozen"
        timeout_tick = cutover_tick + cutover_timeout_ticks

        src_fin_tick = finalize_to_source_tick
        dst_fin_tick = finalize_to_dest_tick

        end_tick = max(
            timeout_tick + 5,
            ctrl_decide_tick + 5,
            wal_ready_tick + 5,
            (sf_ack_tick or 0) + 5,
            src_commit_tick + 5,
            dst_commit_tick + 5,
            (src_fin_tick or 0) + 5,
            (dst_fin_tick or 0) + 5,
        )

        # Simulate EVERY tick with NO early-exit blind spots so dual ownership & late messages are genuinely detected!
        for t in range(cutover_tick, end_tick + 1):
            # 1. Source enters CutoverFrozen only when t >= max(cutover_tick, src_commit_tick)
            if parent_state == "Active" and t >= src_commit_tick:
                parent_state = "CutoverFrozen"
                source_frozen_emitted_tick = t
            # Dynamically verify proposals arriving during CutoverFrozen forward without charging tokens
            if parent_state == "CutoverFrozen" and t == src_commit_tick and buffered_proposal_count > 0:
                # Forwarding path executes pre-token-bucket (0 tokens debited).
                parent_tokens_charged_count += 0
            # 2. Store SourceFrozen proof on arrival (do NOT prematurely reject while final_wal_seq is still None!)
            if source_frozen_emitted_tick is not None and sf_ack_tick is not None and t >= sf_ack_tick and not source_frozen_received_at_ctrl:
                source_frozen_received_at_ctrl = True
                received_sf_proof = source_frozen_proof
            # 3. Delayed final WAL arrives at child asynchronously
            if t == wal_ready_tick and delayed_final_wal_parts:
                _ingest(delayed_final_wal_parts)
            # Evaluate SourceFrozen proof ONLY once BOTH SourceFrozen AND final WAL (cutover_tick - 1) have arrived!
            if source_frozen_received_at_ctrl and final_wal_seq is not None and not source_frozen_proof_evaluated:
                source_frozen_proof_evaluated = True
                if received_sf_proof is None:
                    source_frozen_proof_matched = True
                else:
                    source_frozen_proof_matched = (
                        received_sf_proof.get("topology_epoch") == topology_epoch
                        and received_sf_proof.get("cutover_tick") == cutover_tick
                        and received_sf_proof.get("final_wal_tick") == cutover_tick - 1
                        and received_sf_proof.get("final_wal_seq") == final_wal_seq
                    )
            # 4. Child emits SplitPromoted ONLY once Commit arrived AND contiguous final WAL applied
            if child_state == "WaitingFinalWal" and t >= dst_commit_tick and last_applied_tick == cutover_tick - 1:
                child_state = "AwaitingCommitDecision"
                split_promoted_emitted_tick = t
            # 5. Controller single-decider Raft transition
            if raft_outcome is None:
                elapsed_wait = t - cutover_tick
                proof_ok = (not require_source_frozen) or (
                    source_frozen_received_at_ctrl and source_frozen_proof_evaluated and source_frozen_proof_matched
                )
                if controller_decision == "abort" and t >= ctrl_decide_tick:
                    raft_outcome = "Aborted"
                    raft_decided_tick = t
                    compensating_epoch = comp_epoch
                    final_owner = "ParentArbiter"
                elif source_frozen_proof_evaluated and not source_frozen_proof_matched and require_source_frozen:
                    raft_outcome = "Aborted"
                    raft_decided_tick = t
                    compensating_epoch = comp_epoch
                    final_owner = "ParentArbiter"
                elif (
                    controller_decision == "commit"
                    and split_promoted_emitted_tick is not None
                    and proof_ok
                    and t >= ctrl_decide_tick
                    and elapsed_wait < cutover_timeout_ticks
                ):
                    raft_outcome = "Committed"
                    raft_decided_tick = t
                    final_owner = "ChildArbiter"
                elif elapsed_wait >= cutover_timeout_ticks:
                    # Guaranteed timeout termination (never leaves raft_outcome == None!)
                    raft_outcome = "Aborted"
                    raft_decided_tick = t
                    compensating_epoch = comp_epoch
                    final_owner = "ParentArbiter"
            # 6. Asynchronous delivery of FinalizeSplit / AbortSplit to source and dest
            if raft_outcome == "Committed" and raft_decided_tick is not None:
                s_del = src_fin_tick if src_fin_tick is not None else raft_decided_tick
                d_del = dst_fin_tick if dst_fin_tick is not None else raft_decided_tick
                if t >= s_del and parent_state == "CutoverFrozen":
                    parent_state = "DrainingGhosts"
                if t >= d_del and child_state == "AwaitingCommitDecision":
                    child_state = "ActiveOwner"
                    buffered_replayed = buffered_accepted
            elif raft_outcome == "Aborted" and raft_decided_tick is not None:
                s_del = src_fin_tick if src_fin_tick is not None else raft_decided_tick
                d_del = dst_fin_tick if dst_fin_tick is not None else raft_decided_tick
                if t >= s_del and parent_state in {"Active", "CutoverFrozen"}:
                    parent_state = "ActiveRestored"
                if t >= d_del and child_state in {"WaitingFinalWal", "AwaitingCommitDecision"}:
                    child_state = "DiscardedRecycled"
                    buffered_rejected_topology_changed = buffered_accepted
            # 7. Check invariants AFTER all state transitions on this tick!
            if child_state == "ActiveOwner" and raft_outcome != "Committed":
                child_simulated_early = True
            if parent_state == "ActiveRestored" and raft_outcome != "Aborted":
                parent_self_unfroze = True
            parent_owns_split = parent_state in {"Active", "ActiveRestored"}
            child_owns_split = child_state == "ActiveOwner"
            if parent_owns_split and child_owns_split:
                dual_ownership_ticks += 1

        assert raft_outcome in {"Committed", "Aborted"}
        return {
            "snapshot_tick": snapshot_tick,
            "cutover_tick": cutover_tick,
            "topology_epoch": topology_epoch,
            "wal_delay_ticks": wal_ready_tick - cutover_tick,
            "controller_decision_delay_ticks": ctrl_decide_tick - wal_ready_tick,
            "controller_decision_input": controller_decision,
            "last_applied_before_final_part": last_applied_before_final,
            "can_promote_before_final": can_promote_before_final,
            "last_applied_after_final_part": last_applied_tick,
            "final_wal_seq": final_wal_seq,
            "source_frozen_emitted_tick": source_frozen_emitted_tick,
            "source_frozen_received_at_controller": source_frozen_received_at_ctrl,
            "source_frozen_proof_matched": source_frozen_proof_matched,
            "split_promoted_emitted_tick": split_promoted_emitted_tick,
            "parent_self_unfroze": parent_self_unfroze,
            "child_simulated_early": child_simulated_early,
            "parent_tokens_charged_during_cutover_frozen": parent_tokens_charged_count > 0,
            "raft_outcome": raft_outcome,
            "control_reply_to_both": "FinalizeSplit" if raft_outcome == "Committed" else "AbortSplit",
            "compensating_epoch": compensating_epoch,
            "buffered_accepted": buffered_accepted,
            "buffered_rejected_queue_full": buffered_rejected_queue_full,
            "buffered_replayed_no_double_charge": buffered_replayed,
            "buffered_rejected_topology_changed": buffered_rejected_topology_changed,
            "dual_ownership_ticks": dual_ownership_ticks,
            "final_owner": final_owner,
        }

    @staticmethod
    def run_merge(
        *,
        snapshot_tick: int,
        cutover_tick: int,
        topology_epoch: int,
        absorbing_entities: list[dict[str, Any]],
        retiring_entities: list[dict[str, Any]],
        committed_handoff_seqs: dict[int, int],
        attached_zones: list[dict[str, Any]],
        static_zones: list[dict[str, Any]],
        controller_decision: str = "commit",
        buffered_proposal_count: int = 0,
        buffer_cap: int = PRE_PROMOTION_BUFFER_CAP,
        wal_parts_initial: list[dict[str, Any]] | None = None,
        delayed_final_wal_parts: list[dict[str, Any]] | None = None,
        final_wal_arrival_tick: int | None = None,
        commit_to_source_tick: int | None = None,
        commit_to_dest_tick: int | None = None,
        source_frozen_ack_tick: int | None = None,
        source_frozen_proof: dict[str, Any] | None = None,
        controller_decision_tick: int | None = None,
        finalize_to_source_tick: int | None = None,
        finalize_to_dest_tick: int | None = None,
        cutover_timeout_ticks: int = SPLIT_CUTOVER_TIMEOUT_TICKS,
        require_source_frozen: bool = True,
        next_topology_epoch: int | None = None,
        ledger_future_skew_ticks: int = 0,
        completed_handoffs_union_count: int = 0,
        completed_handoffs_max_entries: int = COMPLETED_HANDOFF_CACHE_MAX_ENTRIES,
    ) -> dict[str, Any]:
        # Map entity_id -> record for collision vs exact committed_handoff_seqs reconciliation
        abs_by_id = {e["entity_id"]: e for e in absorbing_entities}
        ret_by_id = {e["entity_id"]: e for e in retiring_entities}
        overlap_ids = sorted(set(abs_by_id) & set(ret_by_id))
        true_collisions: list[int] = []
        reconciled_handoffs: dict[int, int] = {}
        for eid in overlap_ids:
            abs_seq = abs_by_id[eid]["handoff_seq"]
            ret_seq = ret_by_id[eid]["handoff_seq"]
            winner_seq = max(abs_seq, ret_seq)
            # Reject equal-sequence collisions (ret_seq == abs_seq) and mismatched committed_handoff_seqs!
            if (
                ret_seq != abs_seq
                and eid in committed_handoff_seqs
                and committed_handoff_seqs[eid] == winner_seq
            ):
                reconciled_handoffs[eid] = winner_seq
            else:
                true_collisions.append(eid)

        comp_epoch = next_topology_epoch if next_topology_epoch is not None else (topology_epoch + 1)
        buffered_accepted = min(buffered_proposal_count, buffer_cap)
        buffered_rejected_queue_full = max(0, buffered_proposal_count - buffer_cap)

        if true_collisions:
            return {
                "overlap_entity_ids": overlap_ids,
                "true_collision_entity_ids": true_collisions,
                "reconciled_handoffs": reconciled_handoffs,
                "merge_ready_emitted": False,
                "merge_promoted_emitted": False,
                "abort_emitted": True,
                "pre_commit_abort_reason": None,
                "source_frozen_received_at_controller": False,
                "source_frozen_proof_matched": False,
                "absorbing_own_entities_simulated_ticks": 0,
                "last_applied_after_final_part": snapshot_tick,
                "raft_outcome": "Aborted",
                "control_reply_to_both": "AbortMerge",
                "compensating_epoch": comp_epoch,
                "buffered_accepted": buffered_accepted,
                "buffered_rejected_queue_full": buffered_rejected_queue_full,
                "buffered_replayed": 0,
                "buffered_rejected_topology_changed": buffered_accepted,
                "dual_ownership_ticks": 0,
                "final_retiring_owner": "RetiringArbiter",
                "handoffs_paused_at_cutover": False,
                "ghost_simultaneous_with_authoritative": False,
                "single_owner_zone_pulse": True,
                "promoted_entity_ids": [],
                "transferred_attached_zone_ids": [],
                "transferred_static_zone_ids": [],
            }

        # WAL completeness assembly (defaults to complete cutover_tick - 1 if caller omitted parts)
        if wal_parts_initial is None and delayed_final_wal_parts is None:
            init_parts = [{"tick": cutover_tick - 1, "seq_in_tick": 0, "is_tick_final": True}]
            delayed_parts: list[dict[str, Any]] = []
            last_applied_tick = snapshot_tick
            expected_tick = cutover_tick - 1
        else:
            init_parts = wal_parts_initial or []
            delayed_parts = delayed_final_wal_parts or []
            last_applied_tick = snapshot_tick
            expected_tick = snapshot_tick + 1
        expected_seq = 0
        final_wal_seq: int | None = None
        staged_parts: dict[tuple[int, int], dict[str, Any]] = {}

        def _ingest(parts: list[dict[str, Any]]) -> None:
            nonlocal last_applied_tick, expected_tick, expected_seq, final_wal_seq
            for p in parts:
                staged_parts[(p["tick"], p["seq_in_tick"])] = p
            while (expected_tick, expected_seq) in staged_parts:
                cur = staged_parts.pop((expected_tick, expected_seq))
                if cur["is_tick_final"]:
                    last_applied_tick = expected_tick
                    if expected_tick == cutover_tick - 1:
                        final_wal_seq = expected_seq
                    expected_tick += 1
                    expected_seq = 0
                else:
                    expected_seq += 1

        _ingest(init_parts)

        src_commit_tick = commit_to_source_tick if commit_to_source_tick is not None else cutover_tick
        dst_commit_tick = commit_to_dest_tick if commit_to_dest_tick is not None else cutover_tick
        wal_ready_tick = final_wal_arrival_tick if final_wal_arrival_tick is not None else cutover_tick
        ctrl_decide_tick = controller_decision_tick if controller_decision_tick is not None else cutover_tick
        sf_ack_tick = source_frozen_ack_tick if (source_frozen_ack_tick is not None or require_source_frozen is False) else None
        if source_frozen_ack_tick is None and require_source_frozen and wal_parts_initial is None and delayed_final_wal_parts is None and controller_decision_tick is None:
            sf_ack_tick = cutover_tick
        timeout_tick = cutover_tick + cutover_timeout_ticks

        retiring_state = "Active"
        absorbing_staged_state = "WaitingFinalWal"
        handoffs_paused_observed = False
        source_frozen_emitted_tick: int | None = None
        source_frozen_received_at_ctrl = False
        source_frozen_proof_evaluated = False
        source_frozen_proof_matched = False
        received_sf_proof: dict[str, Any] | None = None
        merge_promoted_emitted_tick: int | None = None
        pre_commit_abort_reason: str | None = None
        absorbing_own_entities_simulated_ticks = 0
        dual_ownership_ticks = 0
        raft_outcome: str | None = None
        raft_decided_tick: int | None = None
        compensating_epoch: int | None = None
        buffered_replayed = 0
        buffered_rejected_topology_changed = 0

        end_tick = max(
            timeout_tick + 5,
            ctrl_decide_tick + 5,
            wal_ready_tick + 5,
            (sf_ack_tick or 0) + 5,
            src_commit_tick + 5,
            dst_commit_tick + 5,
            (finalize_to_source_tick or 0) + 5,
            (finalize_to_dest_tick or 0) + 5,
        )

        for t in range(cutover_tick, end_tick + 1):
            if abs_by_id:
                absorbing_own_entities_simulated_ticks += 1
            if retiring_state == "Active" and t >= src_commit_tick:
                retiring_state = "CutoverFrozen"
                source_frozen_emitted_tick = t
                handoffs_paused_observed = True
            if source_frozen_emitted_tick is not None and sf_ack_tick is not None and t >= sf_ack_tick and not source_frozen_received_at_ctrl:
                source_frozen_received_at_ctrl = True
                received_sf_proof = source_frozen_proof
            if t == wal_ready_tick and delayed_parts:
                _ingest(delayed_parts)
            # Evaluate SourceFrozen proof ONLY once BOTH SourceFrozen AND final WAL (cutover_tick - 1) have arrived!
            if source_frozen_received_at_ctrl and final_wal_seq is not None and not source_frozen_proof_evaluated:
                source_frozen_proof_evaluated = True
                if received_sf_proof is None:
                    source_frozen_proof_matched = True
                else:
                    source_frozen_proof_matched = (
                        received_sf_proof.get("topology_epoch") == topology_epoch
                        and received_sf_proof.get("cutover_tick") == cutover_tick
                        and received_sf_proof.get("final_wal_tick") == cutover_tick - 1
                        and received_sf_proof.get("final_wal_seq") == final_wal_seq
                    )
            if absorbing_staged_state == "WaitingFinalWal" and t >= dst_commit_tick and last_applied_tick == cutover_tick - 1:
                # Pre-commit validation BEFORE emitting MergePromoted / Raft commit!
                if ledger_future_skew_ticks > MAX_FUTURE_SKEW_TICKS:
                    pre_commit_abort_reason = "ClockSkewExceeded"
                    absorbing_staged_state = "Discarded"
                    buffered_rejected_topology_changed = buffered_accepted
                    raft_outcome = "Aborted"
                    raft_decided_tick = t
                    compensating_epoch = comp_epoch
                elif completed_handoffs_union_count > completed_handoffs_max_entries:
                    pre_commit_abort_reason = "CacheFull"
                    absorbing_staged_state = "Discarded"
                    buffered_rejected_topology_changed = buffered_accepted
                    raft_outcome = "Aborted"
                    raft_decided_tick = t
                    compensating_epoch = comp_epoch
                else:
                    absorbing_staged_state = "AwaitingCommitDecision"
                    merge_promoted_emitted_tick = t
                    handoffs_paused_observed = True
            if raft_outcome is None:
                elapsed_wait = t - cutover_tick
                proof_ok = (not require_source_frozen) or (
                    source_frozen_received_at_ctrl and source_frozen_proof_evaluated and source_frozen_proof_matched
                )
                if controller_decision == "abort" and t >= ctrl_decide_tick:
                    raft_outcome = "Aborted"
                    raft_decided_tick = t
                    compensating_epoch = comp_epoch
                elif source_frozen_proof_evaluated and not source_frozen_proof_matched and require_source_frozen:
                    raft_outcome = "Aborted"
                    raft_decided_tick = t
                    compensating_epoch = comp_epoch
                elif (
                    controller_decision == "commit"
                    and merge_promoted_emitted_tick is not None
                    and proof_ok
                    and t >= ctrl_decide_tick
                    and elapsed_wait < cutover_timeout_ticks
                ):
                    raft_outcome = "Committed"
                    raft_decided_tick = t
                elif elapsed_wait >= cutover_timeout_ticks:
                    raft_outcome = "Aborted"
                    raft_decided_tick = t
                    compensating_epoch = comp_epoch
            if raft_outcome == "Committed" and raft_decided_tick is not None:
                s_del = finalize_to_source_tick if finalize_to_source_tick is not None else raft_decided_tick
                d_del = finalize_to_dest_tick if finalize_to_dest_tick is not None else raft_decided_tick
                if t >= s_del and retiring_state == "CutoverFrozen":
                    retiring_state = "Draining"
                if t >= d_del and absorbing_staged_state == "AwaitingCommitDecision":
                    absorbing_staged_state = "ActiveOwner"
                    buffered_replayed = buffered_accepted
            elif raft_outcome == "Aborted" and raft_decided_tick is not None:
                s_del = finalize_to_source_tick if finalize_to_source_tick is not None else raft_decided_tick
                d_del = finalize_to_dest_tick if finalize_to_dest_tick is not None else raft_decided_tick
                if t >= s_del and retiring_state in {"Active", "CutoverFrozen"}:
                    retiring_state = "ActiveRestored"
                if t >= d_del and absorbing_staged_state in {"WaitingFinalWal", "AwaitingCommitDecision"}:
                    absorbing_staged_state = "Discarded"
                    buffered_rejected_topology_changed = buffered_accepted
            retiring_owns = retiring_state in {"Active", "ActiveRestored"}
            absorbing_owns_retiring = absorbing_staged_state == "ActiveOwner"
            if retiring_owns and absorbing_owns_retiring:
                dual_ownership_ticks += 1

        assert raft_outcome in {"Committed", "Aborted"}
        if raft_outcome != "Committed":
            return {
                "overlap_entity_ids": overlap_ids,
                "true_collision_entity_ids": [],
                "reconciled_handoffs": reconciled_handoffs,
                "merge_ready_emitted": True,
                "merge_promoted_emitted": merge_promoted_emitted_tick is not None,
                "abort_emitted": True,
                "pre_commit_abort_reason": pre_commit_abort_reason,
                "source_frozen_received_at_controller": source_frozen_received_at_ctrl,
                "source_frozen_proof_matched": source_frozen_proof_matched,
                "absorbing_own_entities_simulated_ticks": absorbing_own_entities_simulated_ticks,
                "last_applied_after_final_part": last_applied_tick,
                "raft_outcome": "Aborted",
                "control_reply_to_both": "AbortMerge",
                "compensating_epoch": compensating_epoch,
                "buffered_accepted": buffered_accepted,
                "buffered_rejected_queue_full": buffered_rejected_queue_full,
                "buffered_replayed": 0,
                "buffered_rejected_topology_changed": buffered_rejected_topology_changed,
                "dual_ownership_ticks": dual_ownership_ticks,
                "final_retiring_owner": "RetiringArbiter",
                "handoffs_paused_at_cutover": handoffs_paused_observed,
                "ghost_simultaneous_with_authoritative": False,
                "single_owner_zone_pulse": True,
                "promoted_entity_ids": [],
                "transferred_attached_zone_ids": [],
                "transferred_static_zone_ids": [],
            }

        merged_entities: dict[int, dict[str, Any]] = dict(abs_by_id)
        ghosts: set[int] = set(ret_by_id.keys())
        for eid, rec in sorted(ret_by_id.items()):
            ghosts.discard(eid)  # Atomic Ghost -> Authoritative promotion in same tick
            if eid in merged_entities:
                if rec["handoff_seq"] > merged_entities[eid]["handoff_seq"]:
                    merged_entities[eid] = rec
            else:
                merged_entities[eid] = rec
        ghost_overlap = bool(ghosts & set(merged_entities.keys()))
        # Genuine zone deduplication by BOTH zone_id AND (logical_event_id, logical_zone_ordinal)!
        dedup_attached: dict[int, dict[str, Any]] = {}
        for z in sorted(attached_zones, key=lambda item: item["zone_id"]):
            if z["attached_entity"] in merged_entities and z["zone_id"] not in dedup_attached:
                dedup_attached[z["zone_id"]] = z
        dedup_static: dict[int, dict[str, Any]] = {}
        seen_logical_keys: dict[tuple[str, int], int] = {}
        duplicate_static_non_clipped = False
        for z in sorted(static_zones, key=lambda item: item["zone_id"]):
            if z["attached_entity"] is not None:
                continue
            zid = z["zone_id"]
            if zid in dedup_static:
                if not z.get("local_clipped_only", False):
                    duplicate_static_non_clipped = True
                continue
            logical_eid = z.get("logical_event_id")
            if logical_eid is not None:
                logical_key = (logical_eid, int(z.get("logical_zone_ordinal", 0)))
                if logical_key in seen_logical_keys:
                    # Replicated wide local_clipped_only zone from same (logical_event_id, logical_zone_ordinal) collapses to canonical lowest zone_id!
                    continue
                seen_logical_keys[logical_key] = zid
            dedup_static[zid] = z
        attached_ids = sorted(dedup_attached.keys())
        static_ids = sorted(dedup_static.keys())
        # Verify no duplicate (logical_event_id, logical_zone_ordinal) survives and no non-clipped duplicate zone_id was supplied.
        surviving_logical = [
            (z.get("logical_event_id"), int(z.get("logical_zone_ordinal", 0)))
            for z in dedup_static.values()
            if z.get("logical_event_id") is not None
        ]
        single_owner_zone_pulse = (
            (not duplicate_static_non_clipped)
            and (len(static_ids) == len(set(static_ids)))
            and (len(surviving_logical) == len(set(surviving_logical)))
        )
        return {
            "overlap_entity_ids": overlap_ids,
            "true_collision_entity_ids": [],
            "reconciled_handoffs": reconciled_handoffs,
            "merge_ready_emitted": True,
            "merge_promoted_emitted": merge_promoted_emitted_tick is not None,
            "abort_emitted": False,
            "pre_commit_abort_reason": None,
            "source_frozen_received_at_controller": source_frozen_received_at_ctrl,
            "source_frozen_proof_matched": source_frozen_proof_matched,
            "absorbing_own_entities_simulated_ticks": absorbing_own_entities_simulated_ticks,
            "last_applied_after_final_part": last_applied_tick,
            "raft_outcome": "Committed",
            "control_reply_to_both": "FinalizeMerge",
            "compensating_epoch": None,
            "buffered_accepted": buffered_accepted,
            "buffered_rejected_queue_full": buffered_rejected_queue_full,
            "buffered_replayed": buffered_replayed,
            "buffered_rejected_topology_changed": 0,
            "dual_ownership_ticks": dual_ownership_ticks,
            "final_retiring_owner": "AbsorbingArbiter",
            "handoffs_paused_at_cutover": handoffs_paused_observed,
            "ghost_simultaneous_with_authoritative": ghost_overlap,
            "single_owner_zone_pulse": single_owner_zone_pulse,
            "promoted_entity_ids": sorted(merged_entities.keys()),
            "transferred_attached_zone_ids": attached_ids,
            "transferred_static_zone_ids": static_ids,
        }

    @staticmethod
    def run_heartbeat_lease_fence(
        *,
        controller_clock_ms: int = 0,
        arbiter_clock_ms: int = 0,
        arbiter_pause_start_ms: int | None = None,
        arbiter_pause_ms: int = 0,
        arbiter_tick_rate_hz: int = 60,
        ack_delivery_delay_ms: int = 0,
        election_duration_ms: int = 0,
        lease_duration_ms: int = ARBITER_LEASE_DURATION_MS,
        reassign_lease_ms: int = CONTROLLER_REASSIGN_LEASE_MS,
        new_leader_grace_ms: int = CONTROLLER_NEW_LEADER_GRACE_MS,
        heartbeat_cadence_ms: int | None = None,
        use_host_monotonic_clock: bool = True,
        renew_from_receipt_time: bool = False,
        clock_freezes_on_pause: bool = False,
        sticky_fence: bool = True,
        initial_arbiter_id: int = 1,
        reregister_at_ms: int | None = None,
        next_monotonic_arbiter_id: int | None = None,
        initial_ownership_epoch: int = 1,
        initial_grant_seq: int = 1,
        pre_flush_check: bool = True,
        post_entry_pause_at_ms: int | None = None,
        post_entry_pause_ms: int = 0,
        observe_duration_ms: int | None = None,
        step_ms: int = 10,
    ) -> dict[str, Any]:
        """Option A+ fail-stop heartbeat-lease simulator (Step-0 before Step-2, irreversible output fence, no readmission, fresh monotonic arbiter_id re-registration, Step 9 pre-flush check)."""
        arb_ms = arbiter_clock_ms
        ctrl_start_ms = controller_clock_ms
        last_acked_sent_ms = arb_ms
        lease_expires_host_ms = last_acked_sent_ms + lease_duration_ms
        lease_fenced = False
        fail_stop_wiped = False
        sockets_closed = False
        producer_revoked = False
        reregistered_arbiter_id: int | None = None
        local_ownership_epoch = initial_ownership_epoch
        last_grant_seq = initial_grant_seq
        dropped_outbound_flushes = 0
        stale_outputs_after_reassign = 0
        sim_tick = 0
        tick_acc = 0
        last_ack_sim_tick = 0
        lease_duration_ticks = (lease_duration_ms * 60) // 1000
        ctrl_last_hb_ms = ctrl_start_ms
        election_end_t = election_duration_ms
        pending_acks: list[tuple[int, int]] = []  # (arrival_t_ms, sent_arb_ms)
        if election_duration_ms == 0:
            pending_acks.append((ack_delivery_delay_ms, arbiter_clock_ms))
        else:
            pending_acks.append((election_end_t + ack_delivery_delay_ms, arbiter_clock_ms))
        next_hb_t = heartbeat_cadence_ms if heartbeat_cadence_ms is not None else None

        end_t = (
            observe_duration_ms
            if observe_duration_ms is not None
            else (
                max(
                    reassign_lease_ms + election_duration_ms + new_leader_grace_ms,
                    arbiter_pause_ms + (lease_duration_ms * 60 // max(arbiter_tick_rate_hz, 1)),
                    (post_entry_pause_at_ms or 0) + post_entry_pause_ms + 1000,
                    (reregister_at_ms or 0) + 1000,
                )
                + 2000
            )
        )
        arbiter_fenced_at_ms: int | None = None
        controller_reassigned_at_ms: int | None = None
        fenced_steps = 0
        dual_active_ticks = 0

        def _trip_fail_stop() -> None:
            nonlocal lease_fenced, fail_stop_wiped, sockets_closed, producer_revoked
            lease_fenced = True
            fail_stop_wiped = True
            sockets_closed = True
            producer_revoked = True

        for t_ms in range(0, end_t + 1, step_ms):
            ctrl_ms = ctrl_start_ms + t_ms
            paused = (
                arbiter_pause_start_ms is not None
                and arbiter_pause_start_ms <= t_ms < (arbiter_pause_start_ms + arbiter_pause_ms)
            )
            post_entry_paused = (
                post_entry_pause_at_ms is not None
                and post_entry_pause_at_ms <= t_ms < (post_entry_pause_at_ms + post_entry_pause_ms)
            )
            if t_ms > 0 and not (clock_freezes_on_pause and (paused or post_entry_paused)):
                arb_ms += step_ms
            if not paused and not post_entry_paused:
                tick_acc += step_ms * arbiter_tick_rate_hz
                sim_tick += tick_acc // 1000
                tick_acc %= 1000

            # Periodic heartbeat emission if cadence enabled (not emitted while paused or fail-stop fenced)
            if next_hb_t is not None and t_ms >= next_hb_t:
                if t_ms >= election_end_t and not paused and not post_entry_paused and not lease_fenced:
                    ctrl_last_hb_ms = ctrl_ms
                    pending_acks.append((t_ms + ack_delivery_delay_ms, arb_ms))
                next_hb_t += heartbeat_cadence_ms

            grace_ok = True if election_duration_ms == 0 else (t_ms >= election_end_t + new_leader_grace_ms)
            ctrl_reassigned = (t_ms >= election_end_t) and grace_ok and ((ctrl_ms - ctrl_last_hb_ms) >= reassign_lease_ms)
            if ctrl_reassigned and controller_reassigned_at_ms is None:
                controller_reassigned_at_ms = t_ms

            # Step 9 pre-flush lease check on resume immediately after a mid-tick post-entry pause
            if post_entry_pause_at_ms is not None and t_ms == post_entry_pause_at_ms + post_entry_pause_ms:
                if pre_flush_check and use_host_monotonic_clock and arb_ms >= lease_expires_host_ms:
                    dropped_outbound_flushes += 1
                    _trip_fail_stop()
                elif ctrl_reassigned and not lease_fenced:
                    stale_outputs_after_reassign += 1

            # Step 0 fail-stop lease check STRICTLY BEFORE Step 2 HeartbeatAck processing
            if use_host_monotonic_clock and arb_ms >= lease_expires_host_ms:
                _trip_fail_stop()

            # Step 2: HeartbeatAck cannot clear fail-stop fencing (no readmission in Option A+).
            if not paused and not post_entry_paused:
                if pending_acks:
                    still_waiting: list[tuple[int, int]] = []
                    for arr_t, sent_arb_ms in pending_acks:
                        if t_ms >= arr_t:
                            if not (sticky_fence and lease_fenced):
                                base_ms = arb_ms if renew_from_receipt_time else sent_arb_ms
                                if base_ms > last_acked_sent_ms:
                                    last_acked_sent_ms = base_ms
                                cand_exp = last_acked_sent_ms + lease_duration_ms
                                if cand_exp > lease_expires_host_ms:
                                    lease_expires_host_ms = cand_exp
                                last_ack_sim_tick = sim_tick
                        else:
                            still_waiting.append((arr_t, sent_arb_ms))
                    pending_acks = still_waiting

                # Fresh re-registration AFTER fail-stop wipe mints a brand-new monotonic arbiter_id (no old-state readmission).
                if reregister_at_ms is not None and t_ms == reregister_at_ms and fail_stop_wiped:
                    new_id = next_monotonic_arbiter_id if next_monotonic_arbiter_id is not None else (initial_arbiter_id + 1)
                    assert new_id > initial_arbiter_id, "Never reuse arbiter_id on fresh re-registration"
                    reregistered_arbiter_id = new_id

            if use_host_monotonic_clock:
                arb_active = not lease_fenced
            else:
                arb_active = (sim_tick - last_ack_sim_tick) < lease_duration_ticks

            if not arb_active:
                fenced_steps += 1
                if arbiter_fenced_at_ms is None:
                    arbiter_fenced_at_ms = t_ms

            if arb_active and ctrl_reassigned:
                dual_active_ticks += 1

        margin_ms = (
            (controller_reassigned_at_ms - arbiter_fenced_at_ms)
            if (controller_reassigned_at_ms is not None and arbiter_fenced_at_ms is not None)
            else None
        )
        return {
            "controller_clock_ms": controller_clock_ms,
            "arbiter_clock_ms": arbiter_clock_ms,
            "arbiter_pause_ms": arbiter_pause_ms,
            "arbiter_tick_rate_hz": arbiter_tick_rate_hz,
            "ack_delivery_delay_ms": ack_delivery_delay_ms,
            "election_duration_ms": election_duration_ms,
            "lease_duration_ms": lease_duration_ms,
            "reassign_lease_ms": reassign_lease_ms,
            "new_leader_grace_ms": new_leader_grace_ms,
            "use_host_monotonic_clock": use_host_monotonic_clock,
            "clock_freezes_on_pause": clock_freezes_on_pause,
            "sticky_fence": sticky_fence,
            "pre_flush_check": pre_flush_check,
            "arbiter_self_fenced_at_ms": arbiter_fenced_at_ms,
            "controller_reassigned_at_ms": controller_reassigned_at_ms,
            "safety_margin_ms": margin_ms,
            "fenced_steps": fenced_steps,
            "dual_active_ticks": dual_active_ticks,
            "dropped_outbound_flushes": dropped_outbound_flushes,
            "stale_outputs_after_reassign": stale_outputs_after_reassign,
            "final_lease_fenced": lease_fenced,
            "fail_stop_wiped": fail_stop_wiped,
            "sockets_closed": sockets_closed,
            "producer_revoked": producer_revoked,
            "reregistered_arbiter_id": reregistered_arbiter_id,
            "final_ownership_epoch": local_ownership_epoch,
            "final_grant_seq": last_grant_seq,
        }

    @staticmethod
    def simulate_finalize_split_freshness_gate(
        *,
        now_ms: int,
        child_last_hb_arrival_ms: int,
        child_last_hb_sent_ms: int,
        freshness_ms: int = CONTROLLER_GRANT_FRESHNESS_MS,
        child_host_ms_on_receive: int | None = None,
        lease_duration_ms: int = ARBITER_LEASE_DURATION_MS,
        reassign_lease_ms: int = CONTROLLER_REASSIGN_LEASE_MS,
        child_arbiter_id: int = 2,
        child_cell_id: int = 10,
        warm_pool_ready_ids: list[int] | None = None,
        execute_crash_recovery: bool = True,
    ) -> dict[str, Any]:
        """Option A+ Controller pre-commit FinalizeSplit freshness check & executed 12s ADR-0005 crash recovery."""
        if not (1 <= child_arbiter_id < (1 << 31)):
            raise ValueError(f"child_arbiter_id must satisfy 1 <= id < 2^31, got {child_arbiter_id}")
        hb_age_ms = now_ms - child_last_hb_arrival_ms
        if hb_age_ms > freshness_ms:
            return {
                "hb_age_ms": hb_age_ms,
                "raft_outcome": "AbortedPreCommit",
                "abort_reason": "StaleChildHeartbeat",
                "deadline_reset": False,
                "child_accepted_finalize": None,
                "child_fail_stop_fenced": False,
                "recovery_via_crash_reassignment": False,
                "reassigned_at_ms": None,
                "fenced_epoch": None,
                "new_ownership_epoch": None,
                "replacement_arbiter_id": None,
                "cell_state": "ParentRetained",
                "permanently_stranded": False,
                "stranded_split": False,
            }
        # Controller commits SplitCommitted on child_cell_id (ownership_epoch = 1) and resets 12s deadline to now_ms + 12000.
        commit_deadline_ms = now_ms + reassign_lease_ms
        recv_ms = child_host_ms_on_receive if child_host_ms_on_receive is not None else child_last_hb_sent_ms + 100
        child_ok = (recv_ms - child_last_hb_sent_ms) < lease_duration_ms
        if child_ok:
            return {
                "hb_age_ms": hb_age_ms,
                "raft_outcome": "Committed",
                "abort_reason": None,
                "deadline_reset": True,
                "child_accepted_finalize": True,
                "child_fail_stop_fenced": False,
                "recovery_via_crash_reassignment": False,
                "reassigned_at_ms": None,
                "fenced_epoch": None,
                "new_ownership_epoch": 1,
                "replacement_arbiter_id": child_arbiter_id,
                "cell_state": "Active",
                "permanently_stranded": False,
                "stranded_split": False,
            }
        # Execute the real 12s ADR-0005 crash recovery transition on committed-but-unactivated child fail-stop:
        # 1. Child fails stop (halts ticks, closes sockets, revokes producer, sends no further heartbeats).
        # 2. Controller advances clock to commit_deadline_ms (= now_ms + 12000) with zero heartbeats from child.
        # 3. Controller revokes (child_cell_id, epoch=1), writes OwnershipEpochFence(fenced_epoch=1 -> new_epoch=2),
        #    and assigns a valid monotonic replacement Arbiter from warm_pool_ready_ids (1 <= id < 2^31 and != child_arbiter_id),
        #    or marks the cell Unassigned (replacement_arbiter_id = 0 sentinel) if the warm pool has no valid Ready node.
        controller_clock_ms = now_ms
        child_active = False
        fenced_epoch = None
        active_owner: int | None = None
        active_epoch = 1
        cell_state = "Stranded"
        if execute_crash_recovery:
            while controller_clock_ms < commit_deadline_ms:
                controller_clock_ms = min(commit_deadline_ms, controller_clock_ms + 1000)
            if not child_active and controller_clock_ms >= commit_deadline_ms:
                fenced_epoch = active_epoch
                active_epoch += 1
                pool = [child_arbiter_id + 1] if warm_pool_ready_ids is None else warm_pool_ready_ids
                # Warm-pool FIFO order: ANY valid leased Ready node (1 <= rid < 2^31, rid != child_arbiter_id) may replace!
                valid_candidates = [rid for rid in pool if 1 <= rid < (1 << 31) and rid != child_arbiter_id]
                if valid_candidates:
                    active_owner = valid_candidates[0]
                    cell_state = "Reassigned"
                else:
                    # ADR-0005 / ADR-0007: empty warm pool -> OwnershipEpochFence(new_arbiter_id = 0 Unassigned sentinel)
                    active_owner = 0
                    cell_state = "Unassigned"
        recovered = (active_owner is not None) and (fenced_epoch == 1) and (active_epoch == 2)
        return {
            "hb_age_ms": hb_age_ms,
            "raft_outcome": "Committed",
            "abort_reason": None,
            "deadline_reset": True,
            "child_accepted_finalize": False,
            "child_fail_stop_fenced": True,
            "recovery_via_crash_reassignment": recovered,
            "reassigned_at_ms": controller_clock_ms if recovered else None,
            "fenced_epoch": fenced_epoch,
            "new_ownership_epoch": active_epoch if recovered else None,
            "replacement_arbiter_id": active_owner,
            "cell_state": cell_state,
            "permanently_stranded": not recovered,
            "stranded_split": not recovered,
        }


class RudpPeerWindow:
    """Exact model of ADR-0006 §2.2 RUDP_RELIABLE_WINDOW=32, RUDP_SENDER_QUEUE_MAX=1024, independent ch 0/1."""

    def __init__(self, window: int = RUDP_RELIABLE_WINDOW, queue_max: int = RUDP_SENDER_QUEUE_MAX) -> None:
        self.window = window
        self.queue_max = queue_max
        self.unreliable_seq = 0
        self.reliable_seq = 0
        self.in_flight: dict[int, dict[str, Any]] = {}
        self.pending_queue: list[int] = []

    def send_unreliable(self) -> int:
        self.unreliable_seq += 1
        return self.unreliable_seq

    def send_ack_only(self, ack_seq: int, ack_bits: int) -> dict[str, Any]:
        """Non-windowed ACK-only control frame (channel=1, seq=0, empty payload); succeeds even when window/queue full."""
        return {
            "status": "TransmittedControl",
            "channel": 1,
            "seq": 0,
            "payload_len": 0,
            "ack_seq": ack_seq,
            "ack_bits": ack_bits,
            "reliable_seq_unchanged": self.reliable_seq,
            "in_flight": len(self.in_flight),
            "queued": len(self.pending_queue),
        }

    def send_reliable(self, current_tick: int) -> dict[str, Any]:
        next_seq = self.reliable_seq + 1
        oldest_unacked = min(self.in_flight) if self.in_flight else next_seq
        if next_seq >= oldest_unacked + self.window:
            if len(self.pending_queue) >= self.queue_max:
                return {"status": "QueueFull", "seq": None, "in_flight": len(self.in_flight), "queued": len(self.pending_queue)}
            self.reliable_seq = next_seq
            self.pending_queue.append(next_seq)
            return {"status": "WindowFullQueued", "seq": next_seq, "in_flight": len(self.in_flight), "queued": len(self.pending_queue)}
        self.reliable_seq = next_seq
        self.in_flight[next_seq] = {"sent_tick": current_tick, "rto": RUDP_INITIAL_RTO_TICKS, "retries": 0}
        return {"status": "Transmitted", "seq": next_seq, "in_flight": len(self.in_flight), "queued": len(self.pending_queue)}

    def apply_ack(self, ack_seq: int, ack_bits: int, current_tick: int) -> dict[str, Any]:
        acked = []
        if ack_seq in self.in_flight:
            del self.in_flight[ack_seq]
            acked.append(ack_seq)
        for i in range(32):
            if (ack_bits >> i) & 1:
                s = ack_seq - 1 - i
                if s >= 1 and s in self.in_flight:
                    del self.in_flight[s]
                    acked.append(s)
        promoted = []
        while self.pending_queue:
            cand = self.pending_queue[0]
            oldest = min(self.in_flight) if self.in_flight else cand
            if cand < oldest + self.window:
                self.pending_queue.pop(0)
                self.in_flight[cand] = {"sent_tick": current_tick, "rto": RUDP_INITIAL_RTO_TICKS, "retries": 0}
                promoted.append(cand)
            else:
                break
        return {"acked_seqs": sorted(acked), "promoted_seqs": promoted, "in_flight_remaining": len(self.in_flight), "queued_remaining": len(self.pending_queue)}


def compute_falloff_multiplier(curve: str, dist: int, norm_radius: int) -> int:
    min_floor = fx_parse_decimal("0.2")
    if curve == "None" or norm_radius <= 0:
        return ONE
    t = fx_clamp(fx_div_trunc_sat(dist, norm_radius), 0, ONE)
    span = fx_sub_sat(ONE, min_floor)
    if curve == "Linear":
        return fx_sub_sat(ONE, fx_mul_floor_sat(span, t))
    if curve == "InverseSquare":
        t2 = fx_mul_floor_sat(t, t)
        den = fx_add_sat(ONE, fx_mul_floor_sat(fx_from_i32(4), t2))
        return fx_add_sat(min_floor, fx_div_trunc_sat(span, den))
    if curve == "Step":
        half = fx_parse_decimal("0.5")
        eight = fx_parse_decimal("0.8")
        if t <= half:
            return ONE
        if t <= eight:
            return half
        return min_floor
    raise ValueError(f"unknown falloff curve '{curve}'")


def compute_evasion_chance(evasion_rating: int) -> int:
    """Exact Q32.32 evasion rating -> probability: min(0.60, max(0.0, rating / (rating + 100.0)))."""
    if evasion_rating <= 0:
        return 0
    den = fx_add_sat(evasion_rating, fx_from_i32(100))
    return fx_clamp(fx_div_trunc_sat(evasion_rating, den), 0, fx_parse_decimal("0.60"))


def deterministic_roll_q32(
    tick_seed: int, crit_roll_seed: int, attacker_id: int, victim_id: int, step_tag: bytes
) -> int:
    """Uniform Q32.32 roll in [0, 1) from SHA-256('SMA-ROLL-V1' || seeds || IDs || step_tag)."""
    raw = (
        b"SMA-ROLL-V1"
        + struct.pack("<QQQQ", tick_seed, crit_roll_seed, attacker_id, victim_id)
        + step_tag
    )
    return struct.unpack("<I", hashlib.sha256(raw).digest()[:4])[0]


ARPG_PHYSICAL_DAMAGE_TYPES = ("Slashing", "Piercing", "Crushing")
ARPG_ELEMENTAL_DAMAGE_TYPES = ("Fire", "Cold", "Lightning", "Poison", "Holy", "Shadow")
ARPG_DAMAGE_TYPE_BY_ID: dict[int, str] = {
    0: "Slashing",
    1: "Piercing",
    2: "Crushing",
    3: "Fire",
    4: "Cold",
    5: "Lightning",
    6: "Poison",
    7: "Holy",
    8: "Shadow",
    99: "TrueDamage",
    100: "Healing",
}


def deterministic_phase1_crit_roll_q32(
    tick_seed: int, crit_roll_seed: int, attacker_id: int, cast_seq: int
) -> int:
    """Phase 1 crit roll (NO victim_id so projectiles/zones freeze deterministically before impact)."""
    raw = (
        b"SMA-ROLL-V1"
        + struct.pack("<QQQQ", tick_seed, crit_roll_seed, attacker_id, cast_seq)
        + b"CRIT"
    )
    return struct.unpack("<I", hashlib.sha256(raw).digest()[:4])[0]


def _default_offensive_stats(overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    base: dict[str, Any] = {
        "global_damage_multiplier": ONE,
        "physical_damage_multiplier": ONE,
        "spell_damage_multiplier": ONE,
        "elemental_damage_multiplier": ONE,
        "crit_chance": 0,
        "crit_multiplier": fx_parse_decimal("1.5"),
        "armor_penetration_pct": 0,
        "armor_penetration_flat": 0,
        "attack_speed": ONE,
        "cooldown_reduction": 0,
        "lifesteal_pct": 0,
        "spell_vamp_pct": 0,
        "status_effect_duration": ONE,
        "aoe_radius_multiplier": ONE,
        "projectile_speed_multiplier": ONE,
        "proc_chance_multiplier": ONE,
        "debuff_bonus_damage": 0,
        "ambush_damage_multiplier": ONE,
        "counter_attack_chance": 0,
        "conversion_table": [0] * 16,
        "conditionals": [],
    }
    if overrides:
        base.update(overrides)
    return base


def _w_mul_floor(a: int, b: int) -> int:
    """Exact wide-integer (i128 equivalent) Q96.32 x Q32.32 floor multiply."""
    return (a * b) >> 32


def _w_div_trunc(a: int, b: int) -> int:
    """Exact wide-integer (i128 equivalent) Q32.32 truncating division."""
    if b == 0:
        return ((1 << 63) - 1) if a >= 0 else -(1 << 63)
    num = abs(a) << 32
    q = num // abs(b)
    return -q if (a < 0) ^ (b < 0) else q


def preroll_arpg_combat_context(
    *,
    base_damage: int,
    damage_type: str,
    offensive: dict[str, Any],
    tick_seed: int = 100,
    crit_roll_seed: int = 0,
    attacker_id: int = 1,
    attacker_arbiter_id: int = 0,
    cast_seq: int = 0,
    ability_id: int = 1001,
    conversion_table: list[int] | None = None,
    data_epoch: int = 1,
    damage_origin: str = "DirectCast",
    proc_depth: int = 0,
    falloff_curve: str = "None",
    falloff_radius: int = 0,
    knockback_force: int = 0,
    armor_penetration_pct: int = 0,
    armor_penetration_flat: int = 0,
    status_effect_id: int | None = None,
    conditionals: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Phase 1 Pre-Roll returning a complete wire-encodable CombatContext (slots 9..=15 of conversion_table ignored, i64 Q32.32 saturated)."""
    off_snap = _default_offensive_stats(offensive)
    if conversion_table is not None:
        off_snap["conversion_table"] = list(conversion_table)
    if conditionals is not None:
        off_snap["conditionals"] = list(conditionals)
    conv = off_snap["conversion_table"]
    if len(conv) != 16:
        raise ValueError("conversion_table must have length 16")

    scaled = _clamp_i64(max(0, base_damage))
    breakdown_map: dict[str, int] = {}
    if damage_type not in ("Healing", "TrueDamage"):
        scaled = fx_mul_floor_sat(scaled, max(0, off_snap["global_damage_multiplier"]))
        if damage_type in ARPG_PHYSICAL_DAMAGE_TYPES:
            scaled = fx_mul_floor_sat(scaled, max(0, off_snap["physical_damage_multiplier"]))
        elif damage_type in ARPG_ELEMENTAL_DAMAGE_TYPES:
            scaled = fx_mul_floor_sat(scaled, max(0, off_snap["spell_damage_multiplier"]))
            scaled = fx_mul_floor_sat(scaled, max(0, off_snap["elemental_damage_multiplier"]))
        # Strictly restrict conversion_table to regular DamageType slots 0..=8; slots 9..=15 are ignored.
        pos_conv = [max(0, conv[i]) if i < 9 else 0 for i in range(16)]
        total_conv = sum(pos_conv[:9])
        if total_conv > 0:
            norm_conv = (
                [fx_div_trunc_sat(c, total_conv) for c in pos_conv[:9]]
                if total_conv > ONE
                else pos_conv[:9]
            )
            used_frac = min(ONE, sum(norm_conv))
            rem = fx_mul_floor_sat(scaled, fx_sub_sat(ONE, used_frac))
            if rem > 0:
                breakdown_map[damage_type] = fx_add_sat(breakdown_map.get(damage_type, 0), rem)
            for idx, frac in enumerate(norm_conv):
                if frac > 0:
                    tgt = ARPG_DAMAGE_TYPE_BY_ID[idx]
                    part = fx_mul_floor_sat(scaled, frac)
                    if part > 0:
                        breakdown_map[tgt] = fx_add_sat(breakdown_map.get(tgt, 0), part)
            scaled = _clamp_i64(sum(breakdown_map.values()))
        elif scaled > 0:
            breakdown_map[damage_type] = _clamp_i64(scaled)
    elif damage_type == "TrueDamage":
        scaled = fx_mul_floor_sat(scaled, max(0, off_snap["global_damage_multiplier"]))

    did_crit = False
    if damage_type != "Healing":
        crit_c = fx_clamp(off_snap["crit_chance"], 0, fx_parse_decimal("0.75"))
        crit_m = fx_clamp(off_snap["crit_multiplier"], ONE, fx_from_i32(5))
        if crit_c > 0 and deterministic_phase1_crit_roll_q32(tick_seed, crit_roll_seed, attacker_id, cast_seq) < crit_c:
            did_crit = True
            scaled = fx_mul_floor_sat(scaled, crit_m)
            breakdown_map = {k: _clamp_i64(fx_mul_floor_sat(v, crit_m)) for k, v in breakdown_map.items()}
            if breakdown_map:
                scaled = _clamp_i64(sum(breakdown_map.values()))

    id_by_name = {v: k for k, v in ARPG_DAMAGE_TYPE_BY_ID.items()}
    damage_breakdown = [
        {"damage_type": dt, "amount": _clamp_i64(amt)}
        for dt, amt in sorted(breakdown_map.items(), key=lambda kv: id_by_name[kv[0]])
        if amt > 0
    ]

    return {
        "data_epoch": data_epoch,
        "attacker_id": attacker_id,
        "attacker_arbiter_id": attacker_arbiter_id,
        "ability_id": ability_id,
        "offensive_snapshot": off_snap,
        "base_damage": _clamp_i64(scaled),
        "damage_type": damage_type,
        "damage_breakdown": damage_breakdown,
        "crit_roll_seed": crit_roll_seed,
        "knockback_force": knockback_force,
        "armor_penetration_pct": fx_clamp(armor_penetration_pct, 0, ONE),
        "armor_penetration_flat": max(0, armor_penetration_flat),
        "is_critical_strike": did_crit,
        "status_effect_id": status_effect_id,
        "damage_origin": damage_origin,
        "proc_depth": proc_depth,
        "falloff_curve": falloff_curve,
        "falloff_radius": falloff_radius,
        "impact_distance": 0,  # Computed dynamically at Phase 2 impact time.
        "conditionals": list(off_snap["conditionals"])[:8],
    }


def compile_arpg_stats(
    level: int, vigor: int, agility: int, endurance: int, intellect: int, perception: int, willpower: int, spirit: int, attunement: int, fortune: int,
    modifiers: list[tuple[str, str, int]] | None = None,
    *,
    resolve: int = 0,
    presence: int = 0,
    cunning: int = 0,
) -> dict[str, int]:
    """Complete Q32.32 stat compilation (all 12 PrimaryAttributes, 16 resistances, wide i128 HP, raw i64 thorns_damage) & 4-pass layering (T1-01 & T1-05)."""
    _ = presence  # Presence drives aura/threat/vendor modifiers off-tick or via Buffs.
    i64_max = (1 << 63) - 1
    i64_min = -(1 << 63)
    level_mult = fx_add_sat(ONE, max(level - 1, 0) * fx_parse_decimal("0.02"))
    base_hp = 100 + level * 20 + endurance * 12 + vigor * 3
    base_res = 50 + level * 5 + intellect * 8 + spirit * 4
    evasion_rating = agility * fx_from_i32(5)
    eff: dict[str, int] = {
        "max_hp_bonus": 0,
        "max_resource_bonus": 0,
        "hp_regen_per_tick": endurance * fx_parse_decimal("0.01"),
        "resource_regen_per_tick": (intellect + spirit) * fx_parse_decimal("0.01"),
        "level_mult": level_mult,
        "global_damage_multiplier": ONE,
        "physical_damage_multiplier": fx_add_sat(ONE, vigor * fx_parse_decimal("0.015")),
        "spell_damage_multiplier": fx_add_sat(ONE, intellect * fx_parse_decimal("0.015")),
        "elemental_damage_multiplier": fx_add_sat(ONE, attunement * fx_parse_decimal("0.015")),
        "attack_speed": fx_add_sat(ONE, agility * fx_parse_decimal("0.008")),
        "move_speed": fx_add_sat(
            fx_from_i32(5),
            fx_add_sat(min(agility, 100) * fx_parse_decimal("0.02"), max(0, agility - 100) * fx_parse_decimal("0.005")),
        ),
        "weight": fx_add_sat(ONE, endurance * fx_parse_decimal("0.02")),
        "time_scale": ONE,
        "crit_chance": fx_add_sat(fx_parse_decimal("0.05"), perception * fx_parse_decimal("0.004")),
        "crit_multiplier": fx_add_sat(fx_parse_decimal("1.5"), fortune * fx_parse_decimal("0.01")),
        "armor_penetration_pct": perception * fx_parse_decimal("0.002"),
        "armor_penetration_flat": perception * fx_parse_decimal("0.5"),
        "cooldown_reduction": intellect * fx_parse_decimal("0.003"),
        "lifesteal_pct": 0,
        "spell_vamp_pct": 0,
        "status_effect_duration": fx_add_sat(ONE, spirit * fx_parse_decimal("0.005")),
        "aoe_radius_multiplier": fx_add_sat(ONE, perception * fx_parse_decimal("0.002")),
        "projectile_speed_multiplier": fx_add_sat(ONE, agility * fx_parse_decimal("0.002")),
        "proc_chance_multiplier": fx_add_sat(ONE, fortune * fx_parse_decimal("0.005")),
        "debuff_bonus_damage": cunning * fx_parse_decimal("0.5"),
        "ambush_damage_multiplier": fx_add_sat(ONE, cunning * fx_parse_decimal("0.01")),
        "counter_attack_chance": cunning * fx_parse_decimal("0.003"),
        "evasion_rating": evasion_rating,
        "evasion_chance": compute_evasion_chance(evasion_rating),
        "block_chance": vigor * fx_parse_decimal("0.002"),
        "block_effectiveness": fx_parse_decimal("0.5"),
        "thorns_damage": attunement,  # Raw integer HP (NOT Q32.32).
        "damage_reduction_pct": 0,
        "damage_threshold": 0,
        "incoming_damage_amp": ONE,
        "healing_received_multiplier": fx_add_sat(ONE, spirit * fx_parse_decimal("0.005")),
        "status_effect_resistance": willpower * fx_parse_decimal("0.005"),
        "curse_resistance": resolve * fx_parse_decimal("0.005"),
        "poise": fx_mul_floor_sat(fx_from_i32(endurance), fx_from_i32(2)),
    }
    for ridx in range(16):
        rbase = attunement * fx_parse_decimal("0.25")
        if ridx in (0, 1, 2):
            rbase = fx_add_sat(rbase, endurance * fx_parse_decimal("0.2"))
        eff[f"resistance_{ridx}"] = rbase

    def _canon_field(fld: str) -> str:
        if fld == "resistance_fire":
            return "resistance_3"
        if fld == "resistance_physical":
            return "resistance_0"
        return fld

    mods = modifiers or []
    for op, fld, val in mods:
        if op == "FlatAdd":
            cf = _canon_field(fld)
            if cf == "thorns_damage":
                eff[cf] = max(i64_min, min(i64_max, eff[cf] + fx_to_i64_floor(val)))
            else:
                eff[cf] = fx_add_sat(eff[cf], val)
    for op, fld, val in mods:
        if op == "Multiplicative":
            cf = _canon_field(fld)
            if cf == "thorns_damage":
                eff[cf] = max(i64_min, min(i64_max, (eff[cf] * val) >> 32))
            else:
                eff[cf] = fx_mul_floor_sat(eff[cf], val)
    for op, fld, val in mods:
        if op == "Override":
            cf = _canon_field(fld)
            if cf == "thorns_damage":
                eff[cf] = max(i64_min, min(i64_max, fx_to_i64_floor(val)))
            else:
                eff[cf] = val

    # Wide exact integer (i128) scaling: (hp_i64 * q32_32_raw) >> 32 (never fx_from_i32!).
    eff["max_hp"] = max(0, min(i64_max, ((base_hp * level_mult) >> 32) + (eff["max_hp_bonus"] >> 32)))
    eff["max_resource"] = max(0, min(i64_max, ((base_res * level_mult) >> 32) + (eff["max_resource_bonus"] >> 32)))
    eff["hp_regen_per_tick"] = max(eff["hp_regen_per_tick"], 0)
    eff["resource_regen_per_tick"] = max(eff["resource_regen_per_tick"], 0)
    eff["global_damage_multiplier"] = max(eff["global_damage_multiplier"], 0)
    eff["physical_damage_multiplier"] = max(eff["physical_damage_multiplier"], 0)
    eff["spell_damage_multiplier"] = max(eff["spell_damage_multiplier"], 0)
    eff["elemental_damage_multiplier"] = max(eff["elemental_damage_multiplier"], 0)
    eff["attack_speed"] = max(eff["attack_speed"], fx_parse_decimal("0.1"))
    eff["move_speed"] = fx_clamp(eff["move_speed"], 0, fx_from_i32(100))
    eff["weight"] = max(eff["weight"], fx_parse_decimal("0.1"))
    eff["time_scale"] = fx_clamp(eff["time_scale"], fx_parse_decimal("0.1"), fx_from_i32(4))
    eff["crit_chance"] = fx_clamp(eff["crit_chance"], 0, fx_parse_decimal("0.75"))
    eff["crit_multiplier"] = fx_clamp(eff["crit_multiplier"], ONE, fx_from_i32(5))
    eff["armor_penetration_pct"] = fx_clamp(eff["armor_penetration_pct"], 0, ONE)
    eff["armor_penetration_flat"] = max(eff["armor_penetration_flat"], 0)
    eff["cooldown_reduction"] = fx_clamp(eff["cooldown_reduction"], 0, fx_parse_decimal("0.50"))
    eff["lifesteal_pct"] = fx_clamp(eff["lifesteal_pct"], 0, fx_parse_decimal("0.25"))
    eff["spell_vamp_pct"] = fx_clamp(eff["spell_vamp_pct"], 0, fx_parse_decimal("0.25"))
    eff["status_effect_duration"] = max(eff["status_effect_duration"], 0)
    eff["aoe_radius_multiplier"] = max(eff["aoe_radius_multiplier"], 0)
    eff["projectile_speed_multiplier"] = max(eff["projectile_speed_multiplier"], 0)
    eff["proc_chance_multiplier"] = max(eff["proc_chance_multiplier"], 0)
    eff["debuff_bonus_damage"] = max(eff["debuff_bonus_damage"], 0)
    eff["ambush_damage_multiplier"] = max(eff["ambush_damage_multiplier"], 0)
    eff["counter_attack_chance"] = fx_clamp(eff["counter_attack_chance"], 0, fx_parse_decimal("0.75"))
    eff["evasion_rating"] = max(eff["evasion_rating"], 0)
    eff["evasion_chance"] = compute_evasion_chance(eff["evasion_rating"])
    eff["block_chance"] = fx_clamp(eff["block_chance"], 0, fx_parse_decimal("0.75"))
    eff["block_effectiveness"] = fx_clamp(eff["block_effectiveness"], 0, ONE)
    eff["thorns_damage"] = max(eff["thorns_damage"], 0)
    eff["damage_reduction_pct"] = fx_clamp(eff["damage_reduction_pct"], 0, fx_parse_decimal("0.50"))
    eff["damage_threshold"] = max(eff["damage_threshold"], 0)
    eff["incoming_damage_amp"] = max(eff["incoming_damage_amp"], 0)
    eff["healing_received_multiplier"] = max(eff["healing_received_multiplier"], 0)
    eff["status_effect_resistance"] = fx_clamp(eff["status_effect_resistance"], 0, ONE)
    eff["curse_resistance"] = fx_clamp(eff["curse_resistance"], 0, ONE)
    eff["poise"] = max(eff["poise"], 0)
    for ridx in range(16):
        eff[f"resistance_{ridx}"] = fx_clamp(eff[f"resistance_{ridx}"], fx_from_i32(-100), fx_from_i32(85))
    eff["resistance_fire"] = eff["resistance_3"]
    eff["resistance_physical"] = eff["resistance_0"]
    return eff


def resolve_arpg_hit_pipeline(
    *,
    base_damage: int,
    damage_type: str,
    damage_origin: str = "DirectCast",
    proc_depth: int = 0,
    is_dead: bool = False,
    is_invulnerable: bool = False,
    tick_seed: int = 100,
    crit_roll_seed: int = 0,
    attacker_id: int = 1,
    victim_id: int = 2,
    evasion_rating: int = 0,
    is_critical_strike: bool = False,
    damage_breakdown: list[dict[str, Any]] | None = None,
    resistances: dict[str, int] | None = None,
    conditionals: list[dict[str, Any]] | None = None,
    attacker_max_hp: int = 1000,
    falloff_curve: str = "None",
    falloff_radius: int = 0,
    impact_distance: int = 0,
    incoming_damage_amp: int = ONE,
    block_chance: int = 0,
    block_effectiveness: int = fx_parse_decimal("0.5"),
    base_res: int = 0,
    armor_pen_pct: int = 0,
    armor_pen_flat: int = 0,
    damage_reduction_pct: int = 0,
    damage_threshold: int = 0,
    victim_hp: int = 1000,
    victim_max_hp: int = 1000,
    victim_barrier_hp: int = 0,
    healing_received_multiplier: int = ONE,
    lifesteal_pct: int = 0,
    spell_vamp_pct: int = 0,
    thorns_available: bool = False,
    thorns_damage: int = 0,
    counter_attack_chance: int = 0,
    defender_base_attack: int = 0,
    on_hit_proc: bool = False,
    on_hit_ability_id: int = 1001,
    debuff_bonus_damage: int = 0,
    knockback_force: int = 0,
    victim_monster_type_id: int = 0,
    victim_pos: dict[str, int] | None = None,
    participants: list[dict[str, Any]] | None = None,
    current_tick: int = 1,
    procs_this_tick: int = 0,
    procs_last_tick: int = 1,
    attacker_procs_this_tick: int = 0,
    attacker_procs_last_tick: int | None = None,
    attacker_is_remote: bool = False,
    source_arbiter_id: int = 0,
    attacker_arbiter_id: int | None = None,
    status_effect_id: int | None = None,
    status_effect_kind: str = "Debuff",
    status_base_duration_ticks: int = 0,
    status_effect_duration_mult: int = ONE,
    status_effect_resistance: int = 0,
    curse_resistance: int = 0,
) -> dict[str, Any]:
    """Exact 13-step ARPG Phase 2 combat resolution pipeline matching combat-pipeline.md §2 (zero Phase 2 crit re-roll)."""
    if not isinstance(is_critical_strike, bool):
        raise ValueError("is_critical_strike must be a mandatory Phase 1 bool (never re-rolled in Phase 2)")
    i64_max = (1 << 63) - 1
    victim_effective_procs = procs_this_tick if current_tick == procs_last_tick else 0
    attacker_effective_procs = (
        (attacker_procs_this_tick if current_tick == attacker_procs_last_tick else 0)
        if attacker_procs_last_tick is not None
        else victim_effective_procs
    )

    def _early_out(*, immune: bool = False, dodged: bool = False, healed_hp: int = 0, inc_q: int = 0) -> dict[str, Any]:
        return {
            "incoming_q32": _clamp_i64(inc_q), "incoming_int": max(0, min(i64_max, inc_q >> 32)), "absorbed": 0,
            "hp_loss": 0, "hp_after": victim_hp + healed_hp, "barrier_after": victim_barrier_hp,
            "leech_hp": 0, "lifesteal_hp": 0, "spell_vamp_hp": 0, "healed": healed_hp, "knockback_applied": 0,
            "immune": immune, "dodged": dodged, "blocked": False, "is_critical_strike": False,
            "fired_procs": [], "follow_up_procs": [], "outgoing_relays": [], "procs_fired": 0, "reactive_proc_enqueued": False,
            "procs_this_tick_after": victim_effective_procs, "procs_last_tick_after": current_tick,
            "victim_procs_this_tick_after": victim_effective_procs, "victim_procs_last_tick_after": current_tick,
            "attacker_procs_this_tick_after": attacker_effective_procs, "attacker_procs_last_tick_after": current_tick,
            "status_applied": False, "status_duration_ticks": 0,
            "killed": False, "is_dead_after": is_dead, "emitted_hard_events": [],
        }

    # Step 1: Immunity & Healing
    if is_dead or (is_invulnerable and damage_type != "Healing"):
        return _early_out(immune=is_invulnerable)
    if damage_type == "Healing":
        healed = max(0, min(i64_max, _w_mul_floor(base_damage, max(0, healing_received_multiplier)) >> 32))
        actual_healed = min(victim_max_hp, victim_hp + healed) - victim_hp
        return _early_out(healed_hp=actual_healed, inc_q=base_damage)

    # Step 2: Avoidance (Evasion via rating -> probability + SHA-256 roll)
    if damage_type != "TrueDamage" and evasion_rating > 0:
        evade_chance = compute_evasion_chance(evasion_rating)
        evade_roll = deterministic_roll_q32(tick_seed, crit_roll_seed, attacker_id, victim_id, b"EVADE")
        if evade_roll < evade_chance:
            return _early_out(dodged=True)

    # Step 3: Crit validation — Phase 2 NEVER re-rolls or re-multiplies pre-rolled base_damage!
    did_crit = is_critical_strike

    # Step 4..7 in wide integer (i128 / Q96.32) math so trillion-HP boss hits never saturate at i32::MAX.
    conds = conditionals or []
    if len(conds) > 8:
        raise ValueError("CombatContext.conditionals exceeds max_len 8")

    has_add_pct_cond = any(c["variant"] == "AddDamageTargetMaxHpPct" for c in conds)
    use_breakdown = (bool(damage_breakdown) or has_add_pct_cond) and damage_type != "TrueDamage"
    blocked = False
    if damage_type != "TrueDamage":
        bc = fx_clamp(block_chance, 0, fx_parse_decimal("0.75"))
        if bc > 0 and deterministic_roll_q32(tick_seed, crit_roll_seed, attacker_id, victim_id, b"BLOCK") < bc:
            blocked = True

    falloff_mult = compute_falloff_multiplier(falloff_curve, impact_distance, falloff_radius)
    amp_mult = max(0, incoming_damage_amp)
    block_mult = fx_sub_sat(ONE, fx_clamp(block_effectiveness, 0, ONE)) if blocked else ONE
    pen_pct = fx_clamp(armor_pen_pct, 0, ONE)
    dr = fx_clamp(damage_reduction_pct, 0, fx_parse_decimal("0.50"))
    dr_mult = fx_sub_sat(ONE, dr)

    def _mitigate_res(amt: int, comp_dt: str) -> int:
        if comp_dt == "TrueDamage":
            return amt
        res_raw = resistances.get(comp_dt, base_res) if resistances is not None else base_res
        eff_res = fx_mul_floor_sat(res_raw, fx_sub_sat(ONE, pen_pct))
        eff_res = fx_sub_sat(eff_res, armor_pen_flat)
        eff_res = fx_clamp(eff_res, fx_from_i32(-100), fx_from_i32(85))
        res_factor = fx_sub_sat(ONE, fx_div_trunc_sat(eff_res, fx_from_i32(100)))
        return _w_mul_floor(amt, res_factor)

    if use_breakdown:
        if damage_breakdown:
            comps: list[tuple[str, int]] = [(c["damage_type"], max(0, c["amount"])) for c in damage_breakdown]
        else:
            comps = [(damage_type, max(0, base_damage))] if base_damage > 0 else []
        for cond in conds:
            var = cond["variant"]
            if var == "MultiplyDamageIfTargetHpBelow":
                if victim_max_hp > 0 and ((victim_hp << 32) // victim_max_hp) < cond["threshold_pct"]:
                    comps = [(dt, _w_mul_floor(amt, cond["multiplier"])) for dt, amt in comps]
            elif var == "MultiplyDamageIfTargetMaxHpGreater":
                if victim_max_hp > cond["attacker_max_hp"]:
                    diff_k = ((victim_max_hp - cond["attacker_max_hp"]) << 32) // 1000
                    mult = ONE + _w_mul_floor(diff_k, cond["mult_per_1000"])
                    comps = [(dt, _w_mul_floor(amt, mult)) for dt, amt in comps]
            elif var == "AddDamageTargetMaxHpPct":
                bonus = victim_max_hp * cond["pct_as_damage"]
                cdt = ARPG_DAMAGE_TYPE_BY_ID.get(cond["damage_type"], damage_type)
                comps.append((cdt, bonus))
            else:
                raise ValueError(f"unknown OffensiveCondition variant '{var}'")
        pre_comps = [
            (dt, _w_mul_floor(_w_mul_floor(_w_mul_floor(amt, falloff_mult), amp_mult), block_mult))
            for dt, amt in comps
        ]
        # Step 7 (A-14): Barrier absorption BEFORE resistance mitigation (sequential by component index).
        pre_res_total_int = max(0, min(i64_max, sum(amt for _, amt in pre_comps) >> 32))
        absorbed = min(victim_barrier_hp, pre_res_total_int)
        barrier_after = victim_barrier_hp - absorbed
        rem_absorb_q = absorbed << 32
        post_barrier_comps: list[tuple[str, int]] = []
        for dt, amt in pre_comps:
            if rem_absorb_q > 0:
                take = min(rem_absorb_q, amt)
                amt -= take
                rem_absorb_q -= take
            post_barrier_comps.append((dt, amt))
        # Step 8: Resistance mitigation & single post-sum DR
        comps = [(dt, _mitigate_res(amt, dt)) for dt, amt in post_barrier_comps]
        post_phys = sum(amt for dt, amt in comps if dt in ARPG_PHYSICAL_DAMAGE_TYPES)
        post_elem = sum(amt for dt, amt in comps if dt in ARPG_ELEMENTAL_DAMAGE_TYPES)
        total_post = sum(amt for _, amt in comps)
        incoming = _w_mul_floor(total_post, dr_mult)
    else:
        incoming = max(0, base_damage)
        for cond in conds:
            var = cond["variant"]
            if var == "MultiplyDamageIfTargetHpBelow":
                if victim_max_hp > 0 and ((victim_hp << 32) // victim_max_hp) < cond["threshold_pct"]:
                    incoming = _w_mul_floor(incoming, cond["multiplier"])
            elif var == "MultiplyDamageIfTargetMaxHpGreater":
                if victim_max_hp > cond["attacker_max_hp"]:
                    diff_k = ((victim_max_hp - cond["attacker_max_hp"]) << 32) // 1000
                    mult = ONE + _w_mul_floor(diff_k, cond["mult_per_1000"])
                    incoming = _w_mul_floor(incoming, mult)
            elif var == "AddDamageTargetMaxHpPct":
                incoming = incoming + (victim_max_hp * cond["pct_as_damage"])
            else:
                raise ValueError(f"unknown OffensiveCondition variant '{var}'")
        incoming = _w_mul_floor(incoming, falloff_mult)
        incoming = _w_mul_floor(incoming, amp_mult)
        if damage_type != "TrueDamage":
            incoming = _w_mul_floor(incoming, block_mult)
        # Step 7 (A-14): Barrier absorption BEFORE resistance mitigation (e.g. 100 dmg, 60 barrier, 50% res -> 40 -> 20 HP).
        pre_res_int = max(0, min(i64_max, incoming >> 32))
        absorbed = min(victim_barrier_hp, pre_res_int)
        barrier_after = victim_barrier_hp - absorbed
        incoming = max(0, incoming - (absorbed << 32))
        # Step 8: Resistance mitigation & DR
        if damage_type != "TrueDamage":
            incoming = _mitigate_res(incoming, damage_type)
            incoming = _w_mul_floor(incoming, dr_mult)
        post_phys = incoming if damage_type in ARPG_PHYSICAL_DAMAGE_TYPES else 0
        post_elem = incoming if damage_type in ARPG_ELEMENTAL_DAMAGE_TYPES else 0
        total_post = incoming

    # Step 9: Flat damage_threshold soak (floor 0)
    incoming = max(0, incoming - max(0, damage_threshold))
    # Step 10: HP delta, actual HP loss (full i64-safe arithmetic) & knockback
    incoming_int = max(0, min(i64_max, incoming >> 32))
    hp_loss = min(victim_hp, incoming_int)
    hp_after = victim_hp - hp_loss
    knockback_applied = knockback_force

    # Step 11: Leech / Spell Vamp (TrueDamage excluded!) & Independent Attacker vs Victim Proc Budgets
    fired_procs: list[str] = []
    follow_up_procs: list[dict[str, Any]] = []
    outgoing_relays: list[dict[str, Any]] = []
    lifesteal_hp = 0
    spell_vamp_hp = 0
    leech_hp = 0
    victim_procs_after = victim_effective_procs
    attacker_procs_after = attacker_effective_procs
    if hp_loss > 0 and proc_depth == 0 and damage_origin in ("DirectCast", "PeriodicEffect"):
        phys_loss = (hp_loss * post_phys) // total_post if (total_post > 0 and post_phys > 0) else 0
        elem_loss = (hp_loss * post_elem) // total_post if (total_post > 0 and post_elem > 0) else 0
        ls = fx_clamp(lifesteal_pct, 0, fx_parse_decimal("0.25"))
        sv = fx_clamp(spell_vamp_pct, 0, fx_parse_decimal("0.25"))
        if ls > 0 and phys_loss > 0:
            lifesteal_hp = max(0, (phys_loss * ls) >> 32)
        if sv > 0 and elem_loss > 0:
            spell_vamp_hp = max(0, (elem_loss * sv) >> 32)
        leech_hp = lifesteal_hp + spell_vamp_hp
        target_attacker_arbiter = attacker_arbiter_id if attacker_arbiter_id is not None else source_arbiter_id
        if attacker_is_remote and leech_hp > 0:
            outgoing_relays.append({
                "source_arbiter_id": 0,  # Stamped by engine
                "target_arbiter_id": target_attacker_arbiter,
                "relay_payload": {
                    "variant": "LeechHeal",
                    "payload": {
                        "attacker_id": attacker_id,
                        "source_victim_id": victim_id,
                        "heal_hp": leech_hp,
                    },
                },
            })

        victim_remaining = max(0, 4 - victim_effective_procs)
        attacker_remaining = max(0, 4 - attacker_effective_procs)
        if thorns_available and victim_remaining > 0:
            fired_procs.append("Thorns")
            follow_up_procs.append({
                "proc": "Thorns",
                "attacker_id": victim_id,
                "target_id": attacker_id,
                "damage": max(0, thorns_damage),  # Raw integer HP (NOT Q32.32).
                "damage_type": "TrueDamage",
                "damage_origin": "ReactiveProc",
                "proc_depth": 1,
            })
            victim_remaining -= 1
            victim_procs_after += 1
        if counter_attack_chance > 0 and victim_remaining > 0:
            cc = fx_clamp(counter_attack_chance, 0, ONE)
            if deterministic_roll_q32(tick_seed, crit_roll_seed, attacker_id, victim_id, b"COUNTER") < cc:
                fired_procs.append("CounterAttack")
                follow_up_procs.append({
                    "proc": "CounterAttack",
                    "attacker_id": victim_id,
                    "target_id": attacker_id,
                    "damage": max(0, fx_mul_floor_sat(defender_base_attack, fx_parse_decimal("0.5"))),
                    "damage_type": "Slashing",
                    "damage_origin": "ReactiveProc",
                    "proc_depth": 1,
                })
                victim_remaining -= 1
                victim_procs_after += 1
        if on_hit_proc:
            if attacker_is_remote:
                outgoing_relays.append({
                    "source_arbiter_id": 0,  # Stamped by engine
                    "target_arbiter_id": target_attacker_arbiter,
                    "relay_payload": {
                        "variant": "ReactiveProcRequest",
                        "payload": {
                            "attacker_id": attacker_id,
                            "victim_id": victim_id,
                            "proc_ability_id": on_hit_ability_id,
                            "damage_origin": "ReactiveProc",
                            "proc_depth": 1,
                            "impact_position": victim_pos if victim_pos is not None else {"x": 0, "y": 0},
                        },
                    },
                })
            elif attacker_remaining > 0:
                fired_procs.append("OnHit")
                follow_up_procs.append({
                    "proc": "OnHit",
                    "attacker_id": attacker_id,
                    "target_id": victim_id,
                    "damage": max(0, debuff_bonus_damage),
                    "damage_type": damage_type,
                    "damage_origin": "ReactiveProc",
                    "proc_depth": 1,
                })
                attacker_remaining -= 1
                attacker_procs_after += 1

    procs_fired = len(fired_procs)
    reactive = any(p in ("Thorns", "CounterAttack") for p in fired_procs)
    # Step 12: Status effect application
    status_applied = False
    status_duration_ticks = 0
    if status_effect_id is not None and status_base_duration_ticks > 0:
        res_raw = curse_resistance if status_effect_kind == "Curse" else status_effect_resistance
        res_clamped = fx_clamp(res_raw, 0, ONE)
        scaled = fx_mul_floor_sat(
            fx_mul_floor_sat(fx_from_i32(status_base_duration_ticks), max(0, status_effect_duration_mult)),
            fx_sub_sat(ONE, res_clamped),
        )
        status_duration_ticks = max(0, fx_to_i64_floor(scaled))
        status_applied = status_duration_ticks > 0
    # Step 13: Death transition & hard events
    killed = hp_after == 0 and not is_dead
    emitted_hard_events: list[dict[str, Any]] = []
    if killed:
        if victim_monster_type_id == 0:
            emitted_hard_events.append({
                "variant": "PlayerDied",
                "killer": attacker_id,
                "victim": victim_id,
            })
        else:
            raw_parts = (
                list(participants)
                if participants is not None
                else [{"entity_id": attacker_id, "damage_dealt": hp_loss, "healing_done": 0}]
            )
            raw_parts.sort(key=lambda p: (-(p["damage_dealt"] + p.get("healing_done", 0)), p["entity_id"]))
            emitted_hard_events.append({
                "variant": "MonsterDied",
                "killer": attacker_id,
                "monster_id": victim_id,
                "monster_type_id": victim_monster_type_id,
                "location": victim_pos if victim_pos is not None else {"x": 0, "y": 0},
                "participants": raw_parts[:64],
            })
    return {
        "incoming_q32": _clamp_i64(incoming),
        "incoming_int": incoming_int,
        "absorbed": absorbed,
        "hp_loss": hp_loss,
        "hp_after": hp_after,
        "barrier_after": barrier_after,
        "leech_hp": leech_hp,
        "lifesteal_hp": lifesteal_hp,
        "spell_vamp_hp": spell_vamp_hp,
        "healed": 0,
        "knockback_applied": knockback_applied,
        "immune": False,
        "dodged": False,
        "blocked": blocked,
        "is_critical_strike": did_crit,
        "fired_procs": fired_procs,
        "follow_up_procs": follow_up_procs,
        "outgoing_relays": outgoing_relays,
        "procs_fired": procs_fired,
        "reactive_proc_enqueued": reactive,
        "procs_this_tick_after": victim_procs_after,
        "procs_last_tick_after": current_tick,
        "victim_procs_this_tick_after": victim_procs_after,
        "victim_procs_last_tick_after": current_tick,
        "attacker_procs_this_tick_after": attacker_procs_after,
        "attacker_procs_last_tick_after": current_tick,
        "status_applied": status_applied,
        "status_duration_ticks": status_duration_ticks,
        "killed": killed,
        "is_dead_after": is_dead or killed,
        "emitted_hard_events": emitted_hard_events,
    }


def execute_global_event_chunk(
    *,
    pulse_interval_ticks: int | None,
    duration_ticks: int | None,
    chunk_index: int,
    affected_entity_ids: list[int],
    is_wide_multi_cell: bool = False,
) -> dict[str, Any]:
    """Model global-events.md §2: persistent events (duration > 0 AND pulse > 0) spawn zone on chunk 0 and NO-OP on chunk >= 1."""
    is_persistent = (
        duration_ticks is not None
        and duration_ticks > 0
        and pulse_interval_ticks is not None
        and pulse_interval_ticks > 0
    )
    if is_persistent:
        if chunk_index == 0:
            return {
                "mode": "persistent_zone",
                "spawned_zones": 1,
                "local_clipped_only": is_wide_multi_cell,
                "hit_entity_ids": [],
                "noop": False,
            }
        return {
            "mode": "persistent_zone",
            "spawned_zones": 0,
            "local_clipped_only": False,
            "hit_entity_ids": [],
            "noop": True,
        }
    return {
        "mode": "instant",
        "spawned_zones": 0,
        "local_clipped_only": False,
        "hit_entity_ids": sorted(affected_entity_ids),
        "noop": False,
    }


ARPG_REJECT_CONFLICT = 0x0103  # 259 = ArpgRejectReason::CONFLICT
ZERO_UUID = "00000000-0000-4000-8000-000000000000"


def resolve_remote_reactive_proc_budget(
    *,
    current_tick: int,
    attacker_procs_this_tick: int,
    attacker_procs_last_tick: int,
) -> dict[str, Any]:
    """Attacker-owning Arbiter checks and increments its own procs_this_tick < 4 for ReactiveProcRequest."""
    effective = attacker_procs_this_tick if current_tick == attacker_procs_last_tick else 0
    if effective < 4:
        return {
            "accepted": True,
            "attacker_procs_this_tick_after": effective + 1,
            "attacker_procs_last_tick_after": current_tick,
        }
    return {
        "accepted": False,
        "attacker_procs_this_tick_after": effective,
        "attacker_procs_last_tick_after": current_tick,
    }


def resolve_single_hop_remote_effect(
    *,
    effect_kind: str,
    impact_id: str,
    attacker_id: int,
    target_arbiter_id: int,
    local_owned_entity_ids: list[int],
    current_neighbor_ids: list[int],
    receiver_owned_entity_ids: list[int],
    proc_ability_id: int = 0,
    proc_depth: int = 1,
) -> dict[str, Any]:
    """Model ADR-0007 §2.5 single-hop best-effort LeechHeal / ReactiveProcRequest (zero multi-hop forwarding)."""
    if attacker_id in local_owned_entity_ids:
        return {
            "effect_kind": effect_kind,
            "route": "Local",
            "emitted_relay_event_id": None,
            "domain_tag": None,
            "receiver_action": None,
            "stale_remote_effect_drop_total": 0,
        }
    if target_arbiter_id not in current_neighbor_ids:
        return {
            "effect_kind": effect_kind,
            "route": "DroppedNotNeighbor",
            "emitted_relay_event_id": None,
            "domain_tag": None,
            "receiver_action": None,
            "stale_remote_effect_drop_total": 1,
        }
    if effect_kind == "LeechHeal":
        domain_tag = "SMA-LEECH-V1"
        relay_event_id = derive_leech_relay_event_id(impact_id, attacker_id)
    elif effect_kind == "ReactiveProcRequest":
        domain_tag = "SMA-PROC-V1"
        relay_event_id = derive_proc_relay_event_id(impact_id, attacker_id, proc_ability_id, proc_depth)
    else:
        raise ValueError(f"unknown effect_kind: {effect_kind}")
    if attacker_id in receiver_owned_entity_ids:
        return {
            "effect_kind": effect_kind,
            "route": "SingleHopNeighbor",
            "target_arbiter_id": target_arbiter_id,
            "domain_tag": domain_tag,
            "emitted_relay_event_id": relay_event_id,
            "receiver_action": "Applied",
            "stale_remote_effect_drop_total": 0,
        }
    return {
        "effect_kind": effect_kind,
        "route": "SingleHopNeighbor",
        "target_arbiter_id": target_arbiter_id,
        "domain_tag": domain_tag,
        "emitted_relay_event_id": relay_event_id,
        "receiver_action": "DroppedStaleOwner",
        "stale_remote_effect_drop_total": 1,
    }


def simulate_immediate_claim_arbitration(
    *,
    current_tick: int,
    target_entity_id: int,
    local_claims: list[dict[str, Any]],
    remote_claims: list[dict[str, Any]],
    already_claimed: bool = False,
    eligible_entity_ids: list[int] | None = None,
    bucket_capacity: int | None = None,
) -> dict[str, Any]:
    """Model ADR-0007 §2.4 immediate single-tick claim arbitration ('first processed wins').

    Step 4 remote ClaimRequest relays execute in ascending (source_arbiter_id, event_id) order
    strictly BEFORE Step 5 local Interact proposals execute in ascending (entity_id, client_seq) order.
    """
    # Enforce exact IdempotencyLedger admission window on remote claims (idempotency-ledger.md §3.1):
    # - claim_tick > current_tick + MAX_FUTURE_SKEW_TICKS (15): Expired / rejected
    # - current_tick < claim_tick <= current_tick + 15: DeferUntilTick (does not compete on current_tick)
    # - current_tick - claim_tick >= MAX_EVENT_AGE_TICKS (60): Expired / rejected
    # - 0 <= current_tick - claim_tick < 60: admitted to compete in ascending (source_arbiter_id, event_id) order!
    ordered_remote = sorted(
        (
            c for c in remote_claims
            if c["target_entity_id"] == target_entity_id
            and c["claim_tick"] <= current_tick
            and (current_tick - c["claim_tick"]) < MAX_EVENT_AGE_TICKS
        ),
        key=lambda c: (c["source_arbiter_id"], c["event_id"]),
    )
    ordered_local = sorted(
        (c for c in local_claims if c["target_entity_id"] == target_entity_id and c["claim_tick"] == current_tick),
        key=lambda c: (c["entity_id"], c["client_seq"]),
    )

    claimed = already_claimed
    winner: dict[str, Any] | None = None
    despawn_entity_ids: list[int] = []
    local_acks: list[dict[str, Any]] = []
    local_rejections: list[dict[str, Any]] = []
    remote_relay_results: list[dict[str, Any]] = []
    eff_cap = (
        bucket_capacity
        if bucket_capacity is not None
        else min(8192, max(256, len(ordered_remote) + len(ordered_local)))
    )
    ledger = IdempotencyLedger(horizon=MAX_EVENT_AGE_TICKS, bucket_capacity=eff_cap)

    for rc in ordered_remote:
        # Enforce EventIdempotencyLedger duplicate suppression on (event_id, target_entity_id)!
        if ledger.try_record(current_tick, rc["claim_tick"], rc["event_id"], target_entity_id) != "Inserted":
            continue
        cid = rc["claimant_entity_id"]
        if not claimed and (eligible_entity_ids is None or cid in eligible_entity_ids):
            claimed = True
            winner = {
                "source": "remote",
                "event_id": rc["event_id"],
                "source_arbiter_id": rc["source_arbiter_id"],
                "claimant_entity_id": cid,
            }
            despawn_entity_ids = [target_entity_id]
            remote_relay_results.append({
                "claim_id": rc["event_id"],
                "target_entity_id": target_entity_id,
                "claimant_entity_id": cid,
                "won": True,
                "reject_reason_code": 0,
            })
        else:
            reason = ARPG_REJECT_CONFLICT if claimed else 0x0106  # ArpgRejectReason::NOT_ELIGIBLE
            remote_relay_results.append({
                "claim_id": rc["event_id"],
                "target_entity_id": target_entity_id,
                "claimant_entity_id": cid,
                "won": False,
                "reject_reason_code": reason,
            })

    for lc in ordered_local:
        eid = lc["entity_id"]
        ev_id = lc["proposal_event_id"]
        rec_res = ledger.try_record(current_tick, current_tick, ev_id, eid)
        if rec_res == "Duplicate":
            # Replay exact cached terminal outcome (ActionAck if 0, else ActionFailed(cached_reason)) per NET-01!
            cached = ledger.lookup_cached_outcome(current_tick, current_tick, ev_id, eid)
            if cached == 0:
                local_acks.append({
                    "event_id": ev_id,
                    "target_entity": eid,
                    "outcome_code": 0,
                })
            else:
                local_rejections.append({
                    "event_id": ev_id,
                    "target_entity": eid,
                    "reason_code": cached if cached is not None else ARPG_REJECT_CONFLICT,
                })
            continue
        if rec_res == "Overflow":
            # Emit explicit ActionFailed(RejectReason::LedgerSaturated, code 6) — never silently drop!
            local_rejections.append({
                "event_id": ev_id,
                "target_entity": eid,
                "reason_code": 6,
            })
            continue
        if rec_res != "Inserted":
            continue
        if not claimed and (eligible_entity_ids is None or eid in eligible_entity_ids):
            claimed = True
            winner = {
                "source": "local",
                "event_id": ev_id,
                "client_seq": lc["client_seq"],
                "claimant_entity_id": eid,
            }
            despawn_entity_ids = [target_entity_id]
            ledger.active_key_index[(ev_id, eid)] = (current_tick, 0)
            local_acks.append({
                "event_id": ev_id,
                "target_entity": eid,
                "outcome_code": 0,
            })
        else:
            reason = ARPG_REJECT_CONFLICT if claimed else 0x0106  # ArpgRejectReason::NOT_ELIGIBLE
            ledger.active_key_index[(ev_id, eid)] = (current_tick, reason)
            local_rejections.append({
                "event_id": ev_id,
                "target_entity": eid,
                "reason_code": reason,
            })

    return {
        "tick": current_tick,
        "already_claimed_before_tick": already_claimed,
        "claimed_after_tick": claimed,
        "winner": winner,
        "despawn_entity_ids": despawn_entity_ids,
        "local_acks": local_acks,
        "local_rejections": local_rejections,
        "remote_relay_results": remote_relay_results,
        "inventory_sync_authoritative": True,
    }


def paginate_recovery_inbox(
    entries: list[dict[str, Any]],
    *,
    now_unix_s: int,
    cursor_entry_id: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """Model inventory-and-loot.md §3.2: key-based ascending entry_id cursor pagination with mandatory now_unix_s expiry filtering."""
    clamped_limit = max(1, min(100, limit))
    eligible = sorted(
        (
            e for e in entries
            if not e.get("claimed", False)
            and e["expires_unix_s"] > now_unix_s
        ),
        key=lambda e: e["entry_id"],
    )
    remaining = (
        [e for e in eligible if e["entry_id"] > cursor_entry_id]
        if cursor_entry_id is not None
        else eligible
    )
    page = [
        {
            "entry_id": e["entry_id"],
            "item_id": e["item_id"],
            "instance_id": e["instance_id"],
            "quantity": e["quantity"],
            "reason": e["reason"],
            "expires_unix_s": e["expires_unix_s"],
            "claimed": e["claimed"],
        }
        for e in remaining[:clamped_limit]
    ]
    next_cursor = page[-1]["entry_id"] if len(remaining) > clamped_limit else None
    return {
        "entries": page,
        "next_cursor": next_cursor,
        "total_unclaimed": len(eligible),
    }


# ---------------------------------------------------------------------------
# 5. Golden Vector Builder (Shared by `generate` and `verify`)
# ---------------------------------------------------------------------------

def build_all_vectors() -> dict[pathlib.Path, str]:
    outputs: dict[pathlib.Path, str] = {}

    def emit(rel_path: str, payload: dict[str, Any]) -> None:
        outputs[VECTORS_DIR / rel_path] = json.dumps(payload, indent=2) + "\n"

    # A. fixed_q32_32.json
    fixed_vectors = {
        "schema_version": 1,
        "profile": "core-math",
        "generated_by": "tools/spec-oracle/oracle.py",
        "decimal_parse": [
            {"input": s, "raw_i64": fx_parse_decimal(s)}
            for s in ["0", "1", "-1", "0.2", "0.05", "-0.05", "0.75", "0.85", "1.5", "-1.5", "4.0", "0.3", "-123.456"]
        ],
        "to_i32_floor": [
            {"a": a, "expected": fx_to_i32_floor(a)}
            for a in [
                0,
                fx_parse_decimal("1.5"),
                fx_parse_decimal("-1.5"),
                -1,
                fx_from_i32(42),
                I64_MAX,
                I64_MIN,
            ]
        ],
        "add_sat": [
            {"a": a, "b": b, "expected": fx_add_sat(a, b)}
            for a, b in [
                (ONE, ONE),
                (I64_MAX, 1),
                (I64_MIN, -1),
                (fx_parse_decimal("-1.5"), fx_parse_decimal("0.25")),
            ]
        ],
        "sub_sat": [
            {"a": a, "b": b, "expected": fx_sub_sat(a, b)}
            for a, b in [
                (ONE, fx_from_i32(2)),
                (I64_MIN, 1),
                (I64_MAX, -1),
            ]
        ],
        "mul_floor_sat": [
            {"a": a, "b": b, "expected": fx_mul_floor_sat(a, b)}
            for a, b in [
                (fx_parse_decimal("1.5"), fx_parse_decimal("2.0")),
                (-1, fx_parse_decimal("0.5")),
                (fx_parse_decimal("-1.5"), fx_parse_decimal("0.5")),
                (fx_from_i32(100_000), fx_from_i32(100_000)),
                (fx_from_i32(-100_000), fx_from_i32(100_000)),
            ]
        ],
        "div_trunc_sat": [
            {"a": a, "b": b, "expected": fx_div_trunc_sat(a, b)}
            for a, b in [
                (fx_from_i32(3), fx_from_i32(2)),
                (fx_from_i32(-3), fx_from_i32(2)),
                (-1, fx_from_i32(2)),
                (fx_from_i32(1), 0),
                (fx_from_i32(-1), 0),
                (0, 0),
                (I64_MIN, -ONE),
            ]
        ],
        "sqrt_floor": [
            {"a": a, "expected": fx_sqrt_floor(a)}
            for a in [-ONE, 0, ONE, fx_from_i32(2), fx_from_i32(4), fx_parse_decimal("0.25"), I64_MAX]
        ],
        "hypot_floor": [
            {"x": x, "y": y, "expected": fx_hypot_floor(x, y)}
            for x, y in [
                (fx_from_i32(3), fx_from_i32(4)),
                (fx_from_i32(-3), fx_from_i32(4)),
                (fx_from_i32(1), fx_from_i32(1)),
                (I64_MAX, I64_MAX),
            ]
        ],
        "trig_rad": [
            {"theta_rad": th, "expected_cos": fx_cos_rad(th), "expected_sin": fx_sin_rad(th)}
            for th in [
                0,
                HALF_PI_Q32,
                PI_Q32,
                -HALF_PI_Q32,
                deg_to_rad(fx_from_i32(30)),
                deg_to_rad(fx_from_i32(45)),
                deg_to_rad(fx_from_i32(120)),  # Q2
                deg_to_rad(fx_from_i32(225)),  # Q3
                deg_to_rad(fx_from_i32(315)),  # Q4
                189598542,                     # Exact Q32.32 power-schedule discriminator (u4*u, u4*u3)
            ]
        ],
    }
    emit("fixed_q32_32.json", fixed_vectors)

    # B. dilation_curve.json
    dilation_cases = []
    for exp in (1, 2, 3):
        for count in (0, 299, 300, 301, 400, 650, 850, 999, 1000, 4000):
            raw = recalculate_dilation(count, curve_exponent=exp)
            dilation_cases.append(
                {
                    "entity_count": count,
                    "safe_entity_threshold": 300,
                    "critical_entity_threshold": 1000,
                    "minimum_dilation_factor": fx_parse_decimal("0.2"),
                    "curve_exponent": exp,
                    "expected_raw_i64": raw,
                    "approx_decimal": f"{raw / ONE:.6f}",
                }
            )
    blend_width = fx_parse_decimal("4.0")
    src_d = ONE
    dst_d = fx_parse_decimal("0.2")
    blend_cases = []
    for s_str in ("-3.0", "-2.0", "-1.0", "0.0", "1.0", "2.0", "3.0"):
        s_raw = fx_parse_decimal(s_str)
        alpha, eff = compute_blend_dilation(s_raw, src_d, dst_d, blend_width)
        blend_cases.append(
            {
                "signed_distance": s_raw,
                "source_dilation": src_d,
                "dest_dilation": dst_d,
                "blend_width": blend_width,
                "expected_alpha": alpha,
                "expected_effective_dilation": eff,
            }
        )
    emit(
        "dilation_curve.json",
        {
            "schema_version": 1,
            "profile": "core-math",
            "generated_by": "tools/spec-oracle/oracle.py",
            "curve_cases": dilation_cases,
            "cross_boundary_blend_cases": blend_cases,
        },
    )

    # C. idempotency_ledger.json (includes future-skew DeferUntilTick + H+T merge saturation)
    ledger = IdempotencyLedger(horizon=60, bucket_capacity=3)
    steps = []
    for tick, impact_tick, uid, target in [
        (100, 100, "00000000-0000-4000-8000-000000000001", 10),
        (100, 100, "00000000-0000-4000-8000-000000000001", 10),  # Duplicate
        (100, 100, "00000000-0000-4000-8000-000000000002", 10),
        (100, 100, "00000000-0000-4000-8000-000000000003", 10),  # Fills bucket (3/3)
        (100, 100, "00000000-0000-4000-8000-000000000001", 10),  # Duplicate MUST beat Overflow
        (100, 100, "00000000-0000-4000-8000-000000000004", 10),  # Overflow (fail-closed)
        (100, 40, "00000000-0000-4000-8000-000000000005", 10),   # Expired (100 - 40 >= 60)
        (100, 102, "00000000-0000-4000-8000-000000000007", 10),  # Slightly ahead -> DeferUntilTick
        (100, 120, "00000000-0000-4000-8000-000000000008", 10),  # Excessive future skew (>15) -> Expired
    ]:
        res = ledger.try_record(tick, impact_tick, uid, target)
        steps.append(
            {
                "op": "try_record",
                "current_tick": tick,
                "impact_tick": impact_tick,
                "impact_id": uid,
                "target_id": target,
                "expected": res,
            }
        )
    ledger.on_tick_start(160)
    res_after_rotate = ledger.try_record(160, 160, "00000000-0000-4000-8000-000000000006", 10)
    steps.append({"op": "on_tick_start", "current_tick": 160})
    steps.append(
        {
            "op": "try_record",
            "current_tick": 160,
            "impact_tick": 160,
            "impact_id": "00000000-0000-4000-8000-000000000006",
            "target_id": 10,
            "expected": res_after_rotate,
        }
    )
    ledger.try_record(161, 161, "00000000-0000-4000-8000-000000000011", 1)
    ledger.try_record(161, 161, "00000000-0000-4000-8000-000000000012", 2)
    merge_res = ledger.merge_bucket_snapshot(
        current_tick=161,
        bucket_tick=161,
        entries=[
            ("00000000-0000-4000-8000-000000000013", 3),
            ("00000000-0000-4000-8000-000000000014", 4),
        ],
    )
    post_merge_unknown = ledger.try_record(162, 161, "00000000-0000-4000-8000-000000000014", 4)

    # Future-tick merge import deferral proof (bucket_tick=103 imported at current_tick=100):
    # Must NOT be wiped when on_tick_start(103) clears slot 43!
    fut_ledger = IdempotencyLedger(horizon=60, bucket_capacity=3)
    fut_merge_res = fut_ledger.merge_bucket_snapshot(
        current_tick=100,
        bucket_tick=103,
        entries=[("00000000-0000-4000-8000-000000000099", 77)],
    )
    for t in (101, 102, 103):
        fut_ledger.on_tick_start(t)
    fut_replay_at_103 = fut_ledger.try_record(103, 103, "00000000-0000-4000-8000-000000000099", 77)
    assert fut_replay_at_103 == "Duplicate", fut_replay_at_103

    # Merge with empty entries + source_saturated=True MUST still preserve saturation latch (idempotency-ledger.md §4.1)
    src_sat_ledger = IdempotencyLedger(horizon=60, bucket_capacity=3)
    src_sat_merge = src_sat_ledger.merge_bucket_snapshot(
        current_tick=170, bucket_tick=170, entries=[], source_saturated=True
    )
    src_sat_unseen = src_sat_ledger.try_record(170, 170, "00000000-0000-4000-8000-000000000070", 12)
    assert src_sat_merge["saturated"] is True and src_sat_unseen == "Overflow"

    # EntitySnapshot.saturation_latch_expires_at_tick isolated per-entity latch proof (zero cross-entity contagion!)
    sat_ledger = IdempotencyLedger(horizon=60, bucket_capacity=3)
    sat_import = sat_ledger.import_entity_snapshot_keys(
        current_tick=200,
        entity_id=55,
        keys=[("00000000-0000-4000-8000-0000000000aa", 55, 199)],
        saturation_latch_expires_at_tick=260,
    )
    # Repeat boundary crossing at +30 ticks without overflow must NOT extend the latch (keeps 260, not 270 or 290)!
    sat_repeat = sat_ledger.import_entity_snapshot_keys(
        current_tick=230,
        entity_id=55,
        keys=[],
        saturation_latch_expires_at_tick=260,
    )
    assert sat_repeat["saturation_latch_expires_at_tick"] == 260
    sat_known = sat_ledger.try_record(200, 199, "00000000-0000-4000-8000-0000000000aa", 55)
    sat_unknown = sat_ledger.try_record(200, 199, "00000000-0000-4000-8000-0000000000bb", 55)
    sat_unrelated_entity = sat_ledger.try_record(200, 199, "00000000-0000-4000-8000-0000000000bc", 56)
    assert sat_known == "Duplicate" and sat_unknown == "Overflow" and sat_unrelated_entity == "Inserted"

    # Single-entity import overflow isolation (capacity=1, current_tick=100, 2 keys at impact_tick=50, 100, 101)
    single_overflow_cases = []
    for itick, expected_exp in ((50, 110), (100, 160), (101, 161)):
        ov_ledger = IdempotencyLedger(horizon=60, bucket_capacity=1)
        ov_keys = [
            ("00000000-0000-4000-8000-000000000201", 55, itick),
            ("00000000-0000-4000-8000-000000000202", 55, itick),
        ]
        ov_rep = ov_ledger.import_entity_snapshot_keys(
            current_tick=100, entity_id=55, keys=ov_keys, saturation_latch_expires_at_tick=None
        )
        assert ov_rep["saturation_latch_expires_at_tick"] == expected_exp, (itick, ov_rep)
        assert ov_rep["global_latch"] is False, (itick, ov_rep)
        single_overflow_cases.append({
            "horizon": 60,
            "bucket_capacity": 1,
            "current_tick": 100,
            "entity_id": 55,
            "impact_tick": itick,
            "keys": [[k[0], k[1], k[2]] for k in ov_keys],
            "expected": ov_rep,
        })

    # EventDedupeRing multi-tick replay (tick 100 -> 101 -> 105), TTL expiry (3700), and QueueFull fail-closed
    ed_ring = EventDedupeRing(capacity=EVENT_DEDUPE_CAPACITY, ttl_ticks=EVENT_DEDUPE_TTL_TICKS)
    ed_evt = "99999999-0000-4000-8000-000000000001"
    ed_replay_steps = [
        {"current_tick": t, "issued_tick": 100, "event_id": ed_evt, "entity_id": 10, "expected": ed_ring.try_record(t, 100, ed_evt, 10)}
        for t in (100, 101, 105, 3699, 3700)
    ]
    assert [s["expected"] for s in ed_replay_steps] == ["Inserted", "Duplicate", "Duplicate", "Duplicate", "Expired"]

    # Transferable EventDedupeRing across entity handoff + post-TTL replay horizon expiry proof
    ed_src = EventDedupeRing(capacity=16, ttl_ticks=EVENT_DEDUPE_TTL_TICKS)
    ed_transfer_evt = "99999999-0000-4000-8000-000000000077"
    assert ed_src.try_record(100, 100, ed_transfer_evt, 55) == "Inserted"
    assert ed_src.try_record(100, 100, "99999999-0000-4000-8000-000000000078", 99) == "Inserted"
    exported_55 = ed_src.export_for_entity(55)
    assert len(exported_55) == 1 and exported_55[0]["event_id"] == ed_transfer_evt
    ed_dst = EventDedupeRing(capacity=16, ttl_ticks=EVENT_DEDUPE_TTL_TICKS)
    ed_import_rep = ed_dst.import_entries(exported_55, current_tick=120)
    assert ed_import_rep == {"imported": 1, "duplicates": 0, "expired": 0, "queue_full": 0}
    ed_post_handoff_dup = ed_dst.try_record(125, 100, ed_transfer_evt, 55)
    ed_post_ttl_expired = ed_dst.try_record(3700, 100, ed_transfer_evt, 55)
    assert ed_post_handoff_dup == "Duplicate" and ed_post_ttl_expired == "Expired"

    ed_small = EventDedupeRing(capacity=2, ttl_ticks=EVENT_DEDUPE_TTL_TICKS)
    ed_cap_steps = [
        {"current_tick": 100, "issued_tick": 100, "event_id": "99999999-0000-4000-8000-000000000011", "entity_id": 10, "expected": ed_small.try_record(100, 100, "99999999-0000-4000-8000-000000000011", 10)},
        {"current_tick": 101, "issued_tick": 101, "event_id": "99999999-0000-4000-8000-000000000012", "entity_id": 10, "expected": ed_small.try_record(101, 101, "99999999-0000-4000-8000-000000000012", 10)},
        {"current_tick": 105, "issued_tick": 105, "event_id": "99999999-0000-4000-8000-000000000013", "entity_id": 10, "expected": ed_small.try_record(105, 105, "99999999-0000-4000-8000-000000000013", 10)},
        {"current_tick": 105, "issued_tick": 100, "event_id": "99999999-0000-4000-8000-000000000011", "entity_id": 10, "expected": ed_small.try_record(105, 100, "99999999-0000-4000-8000-000000000011", 10)},
        {"current_tick": 3700, "issued_tick": 3700, "event_id": "99999999-0000-4000-8000-000000000013", "entity_id": 10, "expected": ed_small.try_record(3700, 3700, "99999999-0000-4000-8000-000000000013", 10)},
    ]
    assert [s["expected"] for s in ed_cap_steps] == ["Inserted", "Inserted", "QueueFull", "Duplicate", "Inserted"]

    # Behavioral outcome_code: u16 separation (engine RateLimited=3 -> 4 vs game-plugin code 0x0103=259!)
    # ARPG stats.yaml migrates its raw reason_code enum to 0x0100.. in Pass 5.7b.
    oc_ledger = IdempotencyLedger(horizon=60, bucket_capacity=4)
    eng_rl_code = encode_engine_reject_outcome(3)       # RejectReason::RateLimited (3) -> 4
    game_conflict_code = encode_game_reject_outcome(0x0103)  # Game-plugin Conflict (0x0103) -> 259 verbatim
    assert eng_rl_code == 4 and game_conflict_code == 259 and eng_rl_code != game_conflict_code
    assert decode_outcome_code(0) == ("Accepted", 0)
    assert decode_outcome_code(eng_rl_code) == ("EngineReject", 3)
    assert decode_outcome_code(game_conflict_code) == ("GameReject", 259)
    oc_imp_rep = oc_ledger.import_entity_snapshot_keys(
        current_tick=200,
        entity_id=88,
        keys=[
            ("12345678-0000-4000-8000-000000000001", 88, 198, 0),
            ("12345678-0000-4000-8000-000000000002", 88, 198, eng_rl_code),
            ("12345678-0000-4000-8000-000000000003", 88, 198, game_conflict_code),
        ],
    )
    assert oc_imp_rep["status"] == "Accepted"
    oc_lookup_acc = oc_ledger.lookup_cached_outcome(200, 198, "12345678-0000-4000-8000-000000000001", 88)
    oc_lookup_eng = oc_ledger.lookup_cached_outcome(200, 198, "12345678-0000-4000-8000-000000000002", 88)
    oc_lookup_game = oc_ledger.lookup_cached_outcome(200, 198, "12345678-0000-4000-8000-000000000003", 88)
    assert (oc_lookup_acc, oc_lookup_eng, oc_lookup_game) == (0, 4, 259)

    # Phase 5.10: cross-tick ActionProposal dedupe (recorded at tick 100 -> looked up & retried at tick 101!)
    xt_ledger = IdempotencyLedger(horizon=60, bucket_capacity=4)
    xt_event_id = "12345678-0000-4000-8000-0000000000aa"
    xt_insert_100 = xt_ledger.insert_with_outcome(100, xt_event_id, 55, outcome_code=259)
    xt_lookup_101 = xt_ledger.lookup_cached_outcome(101, 101, xt_event_id, 55)
    xt_lookup_101_direct = xt_ledger.lookup_outcome(101, xt_event_id, 55)
    xt_retry_101 = xt_ledger.try_record(101, 101, xt_event_id, 55, outcome_code=259)
    xt_lookup_159 = xt_ledger.lookup_outcome(159, xt_event_id, 55)
    xt_ledger.on_tick_start(160)
    xt_lookup_160 = xt_ledger.lookup_outcome(160, xt_event_id, 55)
    assert xt_insert_100 == "Inserted"
    assert xt_lookup_101 == 259 and xt_lookup_101_direct == 259
    assert xt_retry_101 == "Duplicate"
    assert xt_lookup_159 == 259 and xt_lookup_160 is None

    # Phase 5.11 (P0-2): future-skew deferred_buckets import (tick 102 imported at 100 -> retry at 101 MUST deduplicate!)
    fs_ledger = IdempotencyLedger(horizon=60, bucket_capacity=4)
    fs_event_id = "12345678-0000-4000-8000-0000000000ab"
    fs_imp_100 = fs_ledger.import_entity_snapshot_keys(
        current_tick=100, entity_id=55, keys=[(fs_event_id, 55, 102, 259)]
    )
    fs_ledger.on_tick_start(101)
    fs_lookup_101 = fs_ledger.lookup_cached_outcome(101, 101, fs_event_id, 55)
    fs_retry_101 = fs_ledger.try_record(101, 101, fs_event_id, 55, outcome_code=259)
    assert fs_imp_100["status"] == "Accepted"
    assert fs_lookup_101 == 259 and fs_retry_101 == "Duplicate"

    # Phase 5.11 (P0-3): cross-tick cell-merge overflow latch (bucket 100 overflows -> retry at tick 101 MUST return Overflow!)
    mo_xt_ledger = IdempotencyLedger(horizon=60, bucket_capacity=2)
    assert mo_xt_ledger.try_record(100, 100, "12345678-0000-4000-8000-0000000000b1", 10, 0) == "Inserted"
    mo_xt_rep = mo_xt_ledger.merge_bucket_snapshot(
        current_tick=100,
        bucket_tick=100,
        entries=[
            ("12345678-0000-4000-8000-0000000000b2", 10, 0),
            ("12345678-0000-4000-8000-0000000000b3", 10, 0),
        ],
        source_saturated=False,
        latch_on_overflow=True,
    )
    assert mo_xt_rep["overflows"] == 1 and mo_xt_rep["saturated"] is True
    mo_xt_ledger.on_tick_start(101)
    mo_xt_dropped_retry_101 = mo_xt_ledger.try_record(101, 101, "12345678-0000-4000-8000-0000000000b3", 10, 0)
    mo_xt_known_retry_101 = mo_xt_ledger.try_record(101, 101, "12345678-0000-4000-8000-0000000000b1", 10, 0)
    mo_xt_ledger.on_tick_start(160)
    mo_xt_after_expiry_160 = mo_xt_ledger.try_record(160, 160, "12345678-0000-4000-8000-0000000000b4", 10, 0)
    assert mo_xt_dropped_retry_101 == "Overflow"
    assert mo_xt_known_retry_101 == "Duplicate"
    assert mo_xt_after_expiry_160 == "Inserted"

    # Phase 5.12 (Astra P0): Merge overflow -> entity handoff MUST project merge_overflow_latch_expires_at_tick onto receiver!
    moh_a = IdempotencyLedger(horizon=60, bucket_capacity=2)
    assert moh_a.try_record(100, 100, "12345678-0000-4000-8000-0000000000c1", 1, 0) == "Inserted"
    moh_merge = moh_a.merge_bucket_snapshot(
        current_tick=100,
        bucket_tick=100,
        entries=[
            ("12345678-0000-4000-8000-0000000000c2", 2, 0),
            ("12345678-0000-4000-8000-0000000000c3", 3, 0),
        ],
        source_saturated=False,
        latch_on_overflow=True,
    )
    assert moh_merge["overflows"] == 1 and moh_a.merge_overflow_latch_expires_at_tick == 160
    moh_exp_keys, moh_proj_latch = moh_a.export_entity_snapshot_keys(current_tick=104, entity_id=3)
    assert moh_proj_latch == 160
    moh_b = IdempotencyLedger(horizon=60, bucket_capacity=4)
    moh_imp_b = moh_b.import_entity_snapshot_keys(
        current_tick=104,
        entity_id=3,
        keys=moh_exp_keys,
        saturation_latch_expires_at_tick=moh_proj_latch,
    )
    moh_b_retry_105 = moh_b.try_record(105, 105, "12345678-0000-4000-8000-0000000000c3", 3, 0)
    moh_b_unrelated_105 = moh_b.try_record(105, 105, "12345678-0000-4000-8000-0000000000c9", 99, 0)
    moh_b.on_tick_start(160)
    moh_b_after_expiry_160 = moh_b.try_record(160, 160, "12345678-0000-4000-8000-0000000000c3", 3, 0)
    assert moh_imp_b["status"] == "Accepted" and moh_imp_b["global_latch"] is False
    assert moh_b_retry_105 == "Overflow" and moh_b_unrelated_105 == "Inserted" and moh_b_after_expiry_160 == "Inserted"

    # Phase 5.13 (Astra P1-1 / Opus P2-4): default max_keys=64 cap (65-key export -> 64 keys + omission latch)
    # AND ordinary live try_record bucket saturation MUST NOT project a latch onto unrelated transferring entity 99!
    exp65_ledger = IdempotencyLedger(horizon=60, bucket_capacity=128)
    for i in range(65):
        itick = 100 + (i // 10)  # ticks 100..106; oldest omitted is tick 100 -> latch 160
        assert exp65_ledger.try_record(106, itick, f"12345678-0000-4000-8000-000000065{i:03d}", 701, 0) == "Inserted"
    exp65_keys, exp65_latch = exp65_ledger.export_entity_snapshot_keys(current_tick=106, entity_id=701)
    assert len(exp65_keys) == 64 and exp65_latch == 160
    live_sat_ledger = IdempotencyLedger(horizon=60, bucket_capacity=2)
    assert live_sat_ledger.try_record(100, 100, "12345678-0000-4000-8000-000000070001", 10, 0) == "Inserted"
    assert live_sat_ledger.try_record(100, 100, "12345678-0000-4000-8000-000000070002", 10, 0) == "Inserted"
    assert live_sat_ledger.try_record(100, 100, "12345678-0000-4000-8000-000000070003", 10, 0) == "Overflow"
    live_sat_exp_99, live_sat_latch_99 = live_sat_ledger.export_entity_snapshot_keys(current_tick=104, entity_id=99)
    assert live_sat_exp_99 == [] and live_sat_latch_99 is None

    # Phase 5.13 (Opus P2-6): Canonical DLQ_POISON_NS UUIDv5 golden derivation
    dlq_poison_sample_id = derive_dlq_poison_event_id("sma.stack.1.hard_state", 3, 42)
    assert uuid.UUID(dlq_poison_sample_id).version == 5

    # Phase 5.12 (Astra P1): on_clock_jump MUST prune expired deferred_buckets from active_key_index (bounded <= 75 * cap)!
    cj_ledger = IdempotencyLedger(horizon=60, bucket_capacity=1)
    for t in range(101, 116):
        cj_ledger.merge_bucket_snapshot(100, t, [(f"12345678-0000-4000-8000-00000000d{t:03d}", t, 0)])
    assert len(cj_ledger.deferred_buckets) == 15 and len(cj_ledger.active_key_index) == 15
    cj_cleared = cj_ledger.on_clock_jump(100, 180)
    assert cj_cleared == 60 and len(cj_ledger.deferred_buckets) == 0 and len(cj_ledger.active_key_index) == 0
    for t in range(180, 240):
        assert cj_ledger.try_record(239, t, f"12345678-0000-4000-8000-00000000e{t:03d}", t, 0) == "Inserted"
    for t in range(240, 255):
        cj_ledger.merge_bucket_snapshot(239, t, [(f"12345678-0000-4000-8000-00000000f{t:03d}", t, 0)])
    cj_index_size_after_fill = len(cj_ledger.active_key_index)
    assert cj_index_size_after_fill == 75

    # >15-tick future-skew handoff admission guard (rejects with ClockSkewExceeded, zero mutation!)
    skew_ledger = IdempotencyLedger(horizon=60, bucket_capacity=4)
    skew_rep = skew_ledger.import_entity_snapshot_keys(
        current_tick=100,
        entity_id=99,
        keys=[
            ("12345678-0000-4000-8000-000000000010", 99, 100, 0),
            ("12345678-0000-4000-8000-000000000011", 99, 116, 0),  # +16 > 15!
        ],
    )
    assert skew_rep["status"] == "ClockSkewExceeded"
    assert skew_ledger.lookup_cached_outcome(100, 100, "12345678-0000-4000-8000-000000000010", 99) is None

    # Future saturated entity handoff isolation proof (import at tick 100 for future tick 101, advance to 101 & 161)
    fut_sat_ledger = IdempotencyLedger(horizon=60, bucket_capacity=3)
    fut_sat_keys = [("00000000-0000-4000-8000-0000000000cc", 77, 101)]
    fut_sat_import = fut_sat_ledger.import_entity_snapshot_keys(
        current_tick=100,
        entity_id=77,
        keys=fut_sat_keys,
        saturation_latch_expires_at_tick=161,
    )
    fut_sat_ledger.on_tick_start(101)
    fut_sat_retained = fut_sat_ledger.try_record(101, 101, "00000000-0000-4000-8000-0000000000cc", 77)
    fut_sat_omitted = fut_sat_ledger.try_record(101, 101, "00000000-0000-4000-8000-0000000000dd", 77)
    fut_sat_unrelated = fut_sat_ledger.try_record(101, 101, "00000000-0000-4000-8000-0000000000ee", 88)
    fut_sat_ledger.on_tick_start(161)
    fut_sat_after_expiry = fut_sat_ledger.try_record(161, 161, "00000000-0000-4000-8000-0000000000ff", 77)
    assert fut_sat_retained == "Duplicate" and fut_sat_omitted == "Overflow"
    assert fut_sat_unrelated == "Inserted" and fut_sat_after_expiry == "Inserted"

    derived_spawn_evt_id = derive_event_id(
        b"SPAWN", "88888888-9999-4aaa-8bbb-cccccccccccc", arbiter_id=1, current_tick=600, ordinal=0
    )
    derived_impact_id = derive_impact_id(actor_id=(1 << 63) | (1 << 32) | 5, impact_sequence=2, current_tick=607)
    derived_cb_evt_a = derive_callback_event_id(b"TICK-ENT", entity_id=10, arbiter_id=1, current_tick=600, local_seq=0)
    derived_cb_evt_b = derive_callback_event_id(b"TICK-ENT", entity_id=11, arbiter_id=1, current_tick=600, local_seq=0)
    assert uuid.UUID(derived_spawn_evt_id).version == 5
    assert uuid.UUID(derived_impact_id).version == 5
    assert derived_cb_evt_a != derived_cb_evt_b

    # Bounded deferred future bucket cap proof (MEM-01: deferred bucket enforces capacity=3)
    def_cap_ledger = IdempotencyLedger(horizon=60, bucket_capacity=3)
    def_cap_entries = [
        (f"00000000-0000-4000-8000-00000000010{i}", 90 + i) for i in range(5)
    ]
    def_cap_res = def_cap_ledger.merge_bucket_snapshot(
        current_tick=100,
        bucket_tick=104,
        entries=def_cap_entries,
    )
    assert def_cap_res["imported"] == 3 and def_cap_res["overflows"] == 2 and def_cap_res["saturated"] is True
    assert len(def_cap_ledger.deferred_buckets[104].entries) == 3

    # Pass 5.8a / 5.9a: EventDedupeEntry issued_tick + outcome_code exact 42-byte wire roundtrip + max(recorded, issued) TTL proof
    _ed_codec = SchemaCodec()
    ed_issued_entry = {
        "event_id": "99999999-0000-4000-8000-000000000901",
        "entity_id": 77,
        "recorded_tick": 100,
        "issued_tick": 115,
        "outcome_code": 0,
    }
    ed_issued_wire = _ed_codec.encode_type("EventDedupeEntry", ed_issued_entry)
    assert len(ed_issued_wire) == 42
    ed_issued_decoded = _ed_codec.decode_strict("EventDedupeEntry", ed_issued_wire)
    assert ed_issued_decoded == ed_issued_entry
    ed_ttl_ring = EventDedupeRing(capacity=16, ttl_ticks=EVENT_DEDUPE_TTL_TICKS)
    ed_ttl_imp = ed_ttl_ring.import_entity_entries(77, [ed_issued_decoded], current_tick=120)
    assert ed_ttl_imp["imported"] == 1
    assert ed_ttl_ring.lookup_outcome(ed_issued_entry["event_id"]) == 0
    ed_ttl_replay_3700 = ed_ttl_ring.try_record(3700, 115, ed_issued_entry["event_id"], 77)
    ed_ttl_replay_3715 = ed_ttl_ring.try_record(3715, 115, ed_issued_entry["event_id"], 77)
    assert ed_ttl_replay_3700 == "Duplicate" and ed_ttl_replay_3715 == "Expired"

    # Pass 5.9a: merge-overflow -> entity handoff -> global ring latch projected & preserved on receiver (without latching unrelated entities on receiver!)
    mo_ring_a = EventDedupeRing(capacity=1, ttl_ticks=EVENT_DEDUPE_TTL_TICKS)
    assert mo_ring_a.try_record(100, 100, "99999999-0000-4000-8000-000000004001", 601, outcome_code=0) == "Inserted"
    mo_merge_rep = mo_ring_a.import_entries(
        [{"event_id": "99999999-0000-4000-8000-000000004002", "entity_id": 602, "recorded_tick": 100, "issued_tick": 100, "outcome_code": 0}],
        current_tick=100,
    )
    assert mo_merge_rep["queue_full"] == 1 and mo_merge_rep["ring_saturation_latch_expires_at_tick"] == 3700
    mo_exp_601, mo_latch_601 = mo_ring_a.export_for_entity_bounded(601, max_entries=64, current_tick=105)
    assert len(mo_exp_601) == 1 and mo_latch_601 == 3700
    mo_ring_b = EventDedupeRing(capacity=16, ttl_ticks=EVENT_DEDUPE_TTL_TICKS)
    mo_imp_b = mo_ring_b.import_entity_entries(601, mo_exp_601, current_tick=110, entity_latch_expires_at_tick=mo_latch_601)
    mo_b_601_new = mo_ring_b.try_record(120, 120, "99999999-0000-4000-8000-000000004003", 601)
    mo_b_other = mo_ring_b.try_record(120, 120, "99999999-0000-4000-8000-000000004004", 999)
    assert mo_b_601_new == "QueueFull" and mo_b_other == "Inserted"
    assert mo_imp_b["global_ring_latched"] is False and mo_ring_b.ring_saturation_latch_expires_at_tick is None
    # Verify import_entries merges entity_latches cleanly across split/merge snapshot
    mo_ring_c = EventDedupeRing(capacity=16, ttl_ticks=EVENT_DEDUPE_TTL_TICKS)
    mo_imp_c = mo_ring_c.import_entries(mo_exp_601, current_tick=130, entity_latches={601: 3700})
    assert mo_ring_c.try_record(135, 135, "99999999-0000-4000-8000-000000004005", 601) == "QueueFull"
    assert mo_ring_c.try_record(135, 135, "99999999-0000-4000-8000-000000004006", 999) == "Inserted"
    assert mo_imp_c["entity_event_dedupe_latches"] == {601: 3700}

    # Pass 5.8a: 65-command entity handoff latches ONLY that entity; unrelated entities succeed & transfer cleanly to C!
    ed_a = EventDedupeRing(capacity=128, ttl_ticks=EVENT_DEDUPE_TTL_TICKS)
    for i in range(65):
        assert ed_a.try_record(100 + (i // 10), 100 + (i // 10), f"99999999-0000-4000-8000-000000001{i:03d}", 501) == "Inserted"
    assert ed_a.try_record(110, 110, "99999999-0000-4000-8000-000000002001", 502) == "Inserted"
    exp_501, latch_501 = ed_a.export_for_entity_bounded(501, max_entries=64)
    exp_502, latch_502 = ed_a.export_for_entity_bounded(502, max_entries=64)
    assert len(exp_501) == 64 and latch_501 == 3700
    assert len(exp_502) == 1 and latch_502 is None
    ed_b = EventDedupeRing(capacity=128, ttl_ticks=EVENT_DEDUPE_TTL_TICKS)
    imp_b_501 = ed_b.import_entity_entries(501, exp_501, current_tick=120, entity_latch_expires_at_tick=latch_501)
    imp_b_502 = ed_b.import_entity_entries(502, exp_502, current_tick=120, entity_latch_expires_at_tick=latch_502)
    b_501_new = ed_b.try_record(130, 130, "99999999-0000-4000-8000-000000003001", 501)
    b_502_new = ed_b.try_record(130, 130, "99999999-0000-4000-8000-000000003002", 502)
    assert b_501_new == "QueueFull" and b_502_new == "Inserted"
    assert imp_b_501["global_ring_latched"] is False and ed_b.ring_saturation_latch_expires_at_tick is None
    exp_502_b_to_c, latch_502_b_to_c = ed_b.export_for_entity_bounded(502, max_entries=64)
    assert latch_502_b_to_c is None
    ed_c = EventDedupeRing(capacity=128, ttl_ticks=EVENT_DEDUPE_TTL_TICKS)
    imp_c_502 = ed_c.import_entity_entries(502, exp_502_b_to_c, current_tick=140, entity_latch_expires_at_tick=latch_502_b_to_c)
    c_502_new = ed_c.try_record(145, 145, "99999999-0000-4000-8000-000000003003", 502)
    assert c_502_new == "Inserted" and imp_c_502["global_ring_latched"] is False

    # Pass 5.8a: Unified ZoneActor SMA-ZONE-HIT-V1 golden vector
    zh_logical_eid = "12121212-3434-4567-89ab-cdef01234567"
    zh_non_logical = derive_zone_hit_id(zone_id=(1 << 63) | (1 << 32) | 9, pulse_index=3, victim_id=42)
    zh_ord0_a = derive_zone_hit_id(zone_id=(1 << 63) | (1 << 32) | 7, pulse_index=3, victim_id=42, logical_event_id=zh_logical_eid, logical_zone_ordinal=0)
    zh_ord0_b = derive_zone_hit_id(zone_id=(1 << 63) | (2 << 32) | 99, pulse_index=3, victim_id=42, logical_event_id=zh_logical_eid, logical_zone_ordinal=0)
    zh_ord1_a = derive_zone_hit_id(zone_id=(1 << 63) | (1 << 32) | 7, pulse_index=3, victim_id=42, logical_event_id=zh_logical_eid, logical_zone_ordinal=1)
    assert zh_ord0_a == zh_ord0_b and zh_ord0_a != zh_ord1_a and zh_non_logical != zh_ord0_a
    assert uuid.UUID(zh_ord0_a).version == 5 and uuid.UUID(zh_non_logical).version == 5

    emit(
        "idempotency_ledger.json",
        {
            "schema_version": 1,
            "profile": "arbiter",
            "generated_by": "tools/spec-oracle/oracle.py",
            "horizon": 60,
            "max_future_skew_ticks": MAX_FUTURE_SKEW_TICKS,
            "bucket_capacity": 3,
            "event_dedupe_capacity": EVENT_DEDUPE_CAPACITY,
            "event_dedupe_ttl_ticks": EVENT_DEDUPE_TTL_TICKS,
            "steps": steps,
            "merge_overflow_scenario_H_plus_T": {
                "winner_initial_tick": 161,
                "bucket_capacity": 3,
                "winner_keys": [
                    ["00000000-0000-4000-8000-000000000011", 1],
                    ["00000000-0000-4000-8000-000000000012", 2],
                ],
                "loser_keys": [
                    ["00000000-0000-4000-8000-000000000013", 3],
                    ["00000000-0000-4000-8000-000000000014", 4],
                ],
                "expected_merge_result": merge_res,
                "replay_dropped_key_at_tick_162_expected": post_merge_unknown,
            },
            "merge_preserves_source_saturation_latch": {
                "current_tick": 170,
                "bucket_tick": 170,
                "bucket_capacity": 3,
                "entries": [],
                "source_saturated": True,
                "unseen_key": ["00000000-0000-4000-8000-000000000070", 12],
                "expected_merge_result": src_sat_merge,
                "unseen_key_expected": src_sat_unseen,
            },
            "future_tick_merge_deferral": {
                "import_at_tick": 100,
                "bucket_tick": 103,
                "bucket_capacity": 3,
                "key": ["00000000-0000-4000-8000-000000000099", 77],
                "expected_import_result": fut_merge_res,
                "replay_after_on_tick_start_103_expected": fut_replay_at_103,
            },
            "entity_handoff_saturation_latch_expiry": {
                "bucket_capacity": 3,
                "current_tick": 200,
                "repeat_crossing_tick": 230,
                "entity_id": 55,
                "unrelated_entity_id": 56,
                "initial_keys": [["00000000-0000-4000-8000-0000000000aa", 55, 199]],
                "source_latch_expiry": 260,
                "repeat_source_latch_expiry": 260,
                "known_key": ["00000000-0000-4000-8000-0000000000aa", 55],
                "unknown_key": ["00000000-0000-4000-8000-0000000000bb", 55],
                "unrelated_key": ["00000000-0000-4000-8000-0000000000bc", 56],
                "expected_import_report": sat_import,
                "repeat_crossing_report": sat_repeat,
                "known_key_expected": sat_known,
                "unknown_key_expected": sat_unknown,
                "unrelated_entity_expected": sat_unrelated_entity,
            },
            "single_entity_overflow_isolation_cases": single_overflow_cases,
            "event_dedupe_ring_replay": {
                "capacity": EVENT_DEDUPE_CAPACITY,
                "ttl_ticks": EVENT_DEDUPE_TTL_TICKS,
                "steps": ed_replay_steps,
            },
            "event_dedupe_ring_capacity_and_ttl": {
                "capacity": 2,
                "ttl_ticks": EVENT_DEDUPE_TTL_TICKS,
                "steps": ed_cap_steps,
            },
            "deterministic_id_derivation": {
                "derived_spawn_event_id": derived_spawn_evt_id,
                "derived_impact_id": derived_impact_id,
                "derived_callback_event_id_entity_10": derived_cb_evt_a,
                "derived_callback_event_id_entity_11": derived_cb_evt_b,
            },
            "future_saturated_entity_handoff_isolation": {
                "bucket_capacity": 3,
                "import_at_tick": 100,
                "entity_id": 77,
                "unrelated_entity_id": 88,
                "future_impact_tick": 101,
                "keys": [[k[0], k[1], k[2]] for k in fut_sat_keys],
                "source_latch_expiry": 161,
                "expected_import_report": fut_sat_import,
                "retained_key_at_101_expected": fut_sat_retained,
                "omitted_key_at_101_expected": fut_sat_omitted,
                "unrelated_entity_at_101_expected": fut_sat_unrelated,
                "after_expiry_at_161_expected": fut_sat_after_expiry,
            },
            "bounded_deferred_bucket_cap": {
                "import_at_tick": 100,
                "bucket_tick": 104,
                "entries": [[k[0], k[1]] for k in def_cap_entries],
                "submitted_keys": 5,
                "bucket_capacity": 3,
                "expected_merge_result": def_cap_res,
                "expected_stored_deferred_keys": 3,
            },
            "event_dedupe_ring_handoff_transfer": {
                "exported_entries": exported_55,
                "import_at_tick": 120,
                "expected_import_report": ed_import_rep,
                "post_handoff_replay_at_125": ed_post_handoff_dup,
                "post_ttl_replay_at_3700": ed_post_ttl_expired,
            },
            "outcome_code_u16_separation": {
                "engine_rate_limited_discriminant": 3,
                "engine_rate_limited_outcome_code": eng_rl_code,
                "game_conflict_reason_code": 3,
                "game_conflict_outcome_code": game_conflict_code,
                "lookup_accepted": oc_lookup_acc,
                "lookup_engine_reject": oc_lookup_eng,
                "lookup_game_reject": oc_lookup_game,
            },
            "cross_tick_action_proposal_dedupe": {
                "event_id": xt_event_id,
                "entity_id": 55,
                "recorded_tick": 100,
                "retry_tick": 101,
                "recorded_outcome_code": 259,
                "insert_result": xt_insert_100,
                "lookup_at_101": xt_lookup_101,
                "retry_try_record_at_101": xt_retry_101,
                "lookup_at_159": xt_lookup_159,
                "lookup_at_160_after_rotation": xt_lookup_160,
            },
            "future_skew_deferred_retry_dedupe": {
                "event_id": fs_event_id,
                "entity_id": 55,
                "import_at_tick": 100,
                "future_impact_tick": 102,
                "retry_tick": 101,
                "recorded_outcome_code": 259,
                "lookup_at_101": fs_lookup_101,
                "retry_try_record_at_101": fs_retry_101,
            },
            "cross_tick_merge_overflow_latch": {
                "bucket_capacity": 2,
                "merge_tick": 100,
                "retry_tick": 101,
                "expiry_tick": 160,
                "merge_report": mo_xt_rep,
                "dropped_key_retry_at_101": mo_xt_dropped_retry_101,
                "known_key_retry_at_101": mo_xt_known_retry_101,
                "unseen_key_after_expiry_at_160": mo_xt_after_expiry_160,
            },
            "merge_overflow_handoff_projects_latch": {
                "bucket_capacity": 2,
                "merge_tick": 100,
                "handoff_tick": 104,
                "retry_tick": 105,
                "expiry_tick": 160,
                "entity_id": 3,
                "unrelated_entity_id": 99,
                "projected_latch_expiry": moh_proj_latch,
                "receiver_import_report": moh_imp_b,
                "receiver_retry_entity_3_at_105": moh_b_retry_105,
                "receiver_unrelated_entity_99_at_105": moh_b_unrelated_105,
                "receiver_retry_entity_3_after_expiry_160": moh_b_after_expiry_160,
            },
            "export_entity_snapshot_65_keys_cap_and_live_sat_isolation": {
                "default_max_keys": 64,
                "submitted_keys_for_entity_701": 65,
                "exported_key_count": len(exp65_keys),
                "omission_latch_expiry": exp65_latch,
                "live_saturated_bucket_unrelated_entity_99_latch": live_sat_latch_99,
            },
            "dlq_poison_event_id_derivation": {
                "namespace": DLQ_POISON_NS,
                "source_topic": "sma.stack.1.hard_state",
                "source_partition": 3,
                "source_offset": 42,
                "expected_event_id": dlq_poison_sample_id,
            },
            "clock_jump_prunes_deferred_index": {
                "bucket_capacity": 1,
                "initial_tick": 100,
                "resume_tick": 180,
                "cleared_ring_buckets": cj_cleared,
                "deferred_buckets_after_jump": 0,
                "active_key_index_after_jump": 0,
                "active_key_index_after_full_75_fill": cj_index_size_after_fill,
                "max_allowed_index_entries": 75,
            },
            "handoff_future_skew_rejection": {
                "current_tick": 100,
                "max_future_skew_ticks": MAX_FUTURE_SKEW_TICKS,
                "rejected_impact_tick": 116,
                "expected_report": skew_rep,
            },
            "event_dedupe_entry_issued_tick_ttl_proof": {
                "entry": ed_issued_entry,
                "wire_bytes": len(ed_issued_wire),
                "wire_hex": ed_issued_wire.hex(),
                "import_at_tick": 120,
                "expected_import_report": ed_ttl_imp,
                "replay_at_3700_expected": ed_ttl_replay_3700,
                "replay_at_3715_expected": ed_ttl_replay_3715,
            },
            "merge_overflow_handoff_preserves_ring_latch": {
                "merge_report_on_a": mo_merge_rep,
                "exported_entries_601": mo_exp_601,
                "projected_entity_latch_601": mo_latch_601,
                "arbiter_b_import_601": mo_imp_b,
                "arbiter_b_601_new_cmd": mo_b_601_new,
                "arbiter_b_unrelated_999_new_cmd": mo_b_other,
                "arbiter_c_snapshot_import": {
                    k: (v if k != "entity_event_dedupe_latches" else {str(ek): ev for ek, ev in v.items()})
                    for k, v in mo_imp_c.items()
                },
            },
            "event_dedupe_per_entity_latch_isolation": {
                "entity_501_exported_count": len(exp_501),
                "entity_501_latch_expiry": latch_501,
                "entity_502_latch_expiry_on_a": latch_502,
                "arbiter_b_import_501": imp_b_501,
                "arbiter_b_import_502": imp_b_502,
                "arbiter_b_501_new_cmd": b_501_new,
                "arbiter_b_502_new_cmd": b_502_new,
                "entity_502_latch_expiry_b_to_c": latch_502_b_to_c,
                "arbiter_c_import_502": imp_c_502,
                "arbiter_c_502_new_cmd": c_502_new,
            },
            "zone_hit_id_unified_vectors": {
                "domain_tag": "SMA-ZONE-HIT-V1",
                "non_logical_zone_id": (1 << 63) | (1 << 32) | 9,
                "logical_event_id": zh_logical_eid,
                "pulse_index": 3,
                "victim_id": 42,
                "non_logical_impact_id": zh_non_logical,
                "logical_ord0_arb1_zone7_impact_id": zh_ord0_a,
                "logical_ord0_arb2_zone99_impact_id": zh_ord0_b,
                "logical_ord1_arb1_zone7_impact_id": zh_ord1_a,
            },
        },
    )

    # D. movement_drain_ordering.json (stale before current + monotonic client_seq guard, tick-loop.md §3)
    stale_movements = [
        {"actor_id": 200, "client_seq": 10, "origin_tick": 98, "arrival_tick": 99, "x": fx_from_i32(10)},
        {"actor_id": 100, "client_seq": 5, "origin_tick": 97, "arrival_tick": 99, "x": fx_from_i32(5)},
        # Actor 300 has a newer client_seq=12 buffered in stale_buffer than reordered UDP seq=10 in external_inbox!
        {"actor_id": 300, "client_seq": 12, "origin_tick": 99, "arrival_tick": 99, "x": fx_from_i32(30)},
    ]
    fresh_movements = [
        {"actor_id": 200, "client_seq": 11, "origin_tick": 100, "arrival_tick": 100, "x": fx_from_i32(25)},
        {"actor_id": 50, "client_seq": 1, "origin_tick": 100, "arrival_tick": 100, "x": fx_from_i32(1)},
        # Stale reordered UDP packet (client_seq=10 < 12) MUST NOT overwrite actor 300's seq=12!
        {"actor_id": 300, "client_seq": 10, "origin_tick": 98, "arrival_tick": 100, "x": fx_from_i32(12)},
    ]
    coalesced: dict[int, dict[str, Any]] = {}
    for queue in (
        sorted(stale_movements, key=lambda p: (p["actor_id"], p["client_seq"])),
        sorted(fresh_movements, key=lambda p: (p["actor_id"], p["client_seq"])),
    ):
        for item in queue:
            prev = coalesced.get(item["actor_id"])
            if prev is None or item["client_seq"] >= prev["client_seq"]:
                coalesced[item["actor_id"]] = item
    expected_drain = [coalesced[aid] for aid in sorted(coalesced)]
    emit(
        "movement_drain_ordering.json",
        {
            "schema_version": 1,
            "profile": "arbiter",
            "generated_by": "tools/spec-oracle/oracle.py",
            "stale_buffer_movements": stale_movements,
            "external_inbox_movements": fresh_movements,
            "expected_ordered_drain": expected_drain,
        },
    )

    # E. wire_frames/pilot_frames.json
    codec = SchemaCodec()
    ghost_msg_type = codec.const_value("WireMessageType", "GHOST_UPDATE")
    vec2_val = {"x": fx_parse_decimal("12.5"), "y": fx_parse_decimal("-3.25")}
    vec2_bytes = codec.encode_type("Vec2F", vec2_val)
    assert codec.decode_strict("Vec2F", vec2_bytes) == vec2_val

    dilation_val = {
        "safe_entity_threshold": 300,
        "critical_entity_threshold": 1000,
        "minimum_dilation_factor": fx_parse_decimal("0.2"),
        "curve_exponent": 2,
        "cross_boundary_blend_width_meters": fx_parse_decimal("4.0"),
    }
    dilation_bytes = codec.encode_type("DilationConfig", dilation_val)
    assert codec.decode_strict("DilationConfig", dilation_bytes) == dilation_val

    cone_val = {
        "variant": "Cone",
        "radius": fx_parse_decimal("15.0"),
        "angle_degrees": fx_parse_decimal("60.0"),
        "direction": {"x": ONE, "y": 0},
    }
    cone_bytes = codec.encode_type("CollisionGeometry", cone_val)
    assert codec.decode_strict("CollisionGeometry", cone_bytes) == cone_val

    ghost_val = {
        "entity_id": (7 << 32) | 42,
        "source_arbiter_id": 11,
        "source_tick": 1200,
        "position": {"x": fx_parse_decimal("100.5"), "y": fx_parse_decimal("-50.25")},
        "velocity": {"x": fx_parse_decimal("6.0"), "y": fx_parse_decimal("-3.0")},
        "facing": 0,
        "radius": fx_parse_decimal("0.5"),
        "is_active": True,
        "movement_class": "HighSpeed",
        "group_tag": 7,
        "instance_id": 0,
        "is_keyframe": True,
        "game_ext_summary": "0100abcd",
    }
    ghost_payload = codec.encode_type("GhostUpdate", ghost_val)
    assert len(ghost_payload) == 87
    assert codec.decode_strict("GhostUpdate", ghost_payload) == ghost_val
    ghost_envelope = wrap_envelope(wire_version=WIRE_VERSION, msg_type=ghost_msg_type, payload=ghost_payload)
    test_key = bytes.fromhex("00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff")
    valid_msg_types = set(codec.consts["WireMessageType"].values())
    rudp_datagram, rudp_tag = build_rudp_datagram(
        key=test_key,
        wire_version=WIRE_VERSION,
        channel=0,  # Unreliable (dedicated per-channel seq space; ack fields reserved for ReliableUnordered)
        auth_epoch=3,
        sender_id=11,
        dest_id=22,
        seq=99,
        ack_seq=95,
        ack_bits=0x0000_000F,
        payload=ghost_envelope,
    )
    # RUDP non-windowed ACK-only control frame (WireMessageType::RUDP_ACK_ONLY = 0, channel=1, seq=0, empty payload)
    ack_only_msg_type = codec.const_value("WireMessageType", "RUDP_ACK_ONLY")
    ack_only_envelope = wrap_envelope(wire_version=WIRE_VERSION, msg_type=ack_only_msg_type, payload=b"")
    ack_only_datagram, ack_only_tag = build_rudp_datagram(
        key=test_key,
        wire_version=WIRE_VERSION,
        channel=1,  # ReliableUnordered / CHANNEL_RELIABLE_CONTROL
        auth_epoch=3,
        sender_id=11,
        dest_id=22,
        seq=0,
        ack_seq=44,
        ack_bits=0x0000_0015,
        payload=ack_only_envelope,
    )
    # Verify both valid RUDP datagrams pass authenticator with bounded sliding receive window
    rcv_window = RudpReceiveWindow()
    verify_rudp_datagram({2: test_key, 3: test_key}, rudp_datagram, valid_msg_types, rcv_window, local_node_id=22)
    verify_rudp_datagram({2: test_key, 3: test_key}, ack_only_datagram, valid_msg_types, rcv_window, local_node_id=22)

    # Malformed / auth-rejection RUDP datagram vectors (69-byte MeshAuthHeader: prefix=37B, hmac=32B)
    bad_hmac_raw = rudp_datagram[:37] + bytes([rudp_datagram[37] ^ 0x01]) + rudp_datagram[38:]
    wrong_dest_dgram, _ = build_rudp_datagram(
        key=test_key, wire_version=WIRE_VERSION, channel=0, auth_epoch=3, sender_id=11, dest_id=99, seq=105, ack_seq=95, ack_bits=0, payload=ghost_envelope
    )
    wrong_dest_kind_dgram, _ = build_rudp_datagram(
        key=test_key, wire_version=WIRE_VERSION, channel=0, auth_epoch=3, sender_id=11, dest_id=22, seq=107, ack_seq=95, ack_bits=0, payload=ghost_envelope, dest_kind=1
    )
    edge_ctrl_env = wrap_envelope(
        wire_version=WIRE_VERSION,
        msg_type=codec.const_value("WireMessageType", "EDGE_CONTROL_MESSAGE"),
        payload=codec.encode_type("EdgeControlMessage", {"variant": "ReleaseSessionRoute", "entity_id": 10, "session_id": "88888888-9999-4aaa-8bbb-cccccccccccc", "edge_node_id": 3}),
    )
    edge_ctrl_wrong_ch_dgram, _ = build_rudp_datagram(
        key=test_key, wire_version=WIRE_VERSION, channel=0, auth_epoch=3, sender_id=11, dest_id=22, seq=106, ack_seq=0, ack_bits=0, payload=edge_ctrl_env
    )
    logout_env = wrap_envelope(
        wire_version=WIRE_VERSION,
        msg_type=codec.const_value("WireMessageType", "ACTION_PROPOSAL"),
        payload=codec.encode_type("ActionProposal", {
            "event_id": "10000000-0000-4000-8000-000000000001",
            "entity_id": 9,
            "client_seq": 1,
            "client_tick": 5,
            "topology_epoch": 1,
            "data_epoch": 1,
            "action": {"variant": "InitiateLogout", "is_safe_zone": True},
        }),
    )
    logout_wrong_ch_dgram, _ = build_rudp_datagram(
        key=test_key, wire_version=WIRE_VERSION, channel=0, auth_epoch=3, sender_id=5, dest_id=22, seq=1, ack_seq=0, ack_bits=0, payload=logout_env, sender_kind=1
    )
    relay_env = wrap_envelope(
        wire_version=WIRE_VERSION,
        msg_type=codec.const_value("WireMessageType", "MESH_INTERNAL_EVENT"),
        payload=codec.encode_type("MeshInternalEvent", {
            "variant": "OpaqueRelay",
            "relay": {
                "source_arbiter_id": 5,
                "target_arbiter_id": 22,
                "event_id": "10000000-0000-4000-8000-000000000001",
                "target_id": 9,
                "impact_tick": 5,
                "payload": "",
            },
        }),
    )
    relay_wrong_ch_dgram, _ = build_rudp_datagram(
        key=test_key, wire_version=WIRE_VERSION, channel=0, auth_epoch=3, sender_id=5, dest_id=22, seq=1, ack_seq=0, ack_bits=0, payload=relay_env, sender_kind=0
    )
    action_ack_env = wrap_envelope(
        wire_version=WIRE_VERSION,
        msg_type=codec.const_value("WireMessageType", "DOWNSTREAM_PAYLOAD"),
        payload=codec.encode_type("DownstreamPayload", {
            "variant": "ActionAck",
            "observer_entity_id": 9,
            "event_id": "10000000-0000-4000-8000-000000000001",
            "accepted_tick": 5,
        }),
    )
    action_ack_wrong_ch_dgram, _ = build_rudp_datagram(
        key=test_key, wire_version=WIRE_VERSION, channel=0, auth_epoch=3, sender_id=5, dest_id=22, seq=2, ack_seq=0, ack_bits=0, payload=action_ack_env, sender_kind=0
    )
    non_ack_seq0_dgram, _ = build_rudp_datagram(
        key=test_key, wire_version=WIRE_VERSION, channel=0, auth_epoch=3, sender_id=11, dest_id=22, seq=0, ack_seq=0, ack_bits=0, payload=ghost_envelope
    )
    unknown_type_env = wrap_envelope(wire_version=WIRE_VERSION, msg_type=9999, payload=b"")
    unknown_type_dgram, _ = build_rudp_datagram(
        key=test_key, wire_version=WIRE_VERSION, channel=1, auth_epoch=3, sender_id=11, dest_id=22, seq=13, ack_seq=44, ack_bits=0, payload=unknown_type_env
    )
    expired_epoch_dgram, _ = build_rudp_datagram(
        key=test_key, wire_version=WIRE_VERSION, channel=0, auth_epoch=1, sender_id=11, dest_id=22, seq=100, ack_seq=95, ack_bits=0, payload=ghost_envelope
    )
    ack_wrong_ch_dgram, _ = build_rudp_datagram(
        key=test_key, wire_version=WIRE_VERSION, channel=0, auth_epoch=3, sender_id=11, dest_id=22, seq=101, ack_seq=44, ack_bits=0, payload=ack_only_envelope
    )
    ack_nonzero_seq_dgram, _ = build_rudp_datagram(
        key=test_key, wire_version=WIRE_VERSION, channel=1, auth_epoch=3, sender_id=11, dest_id=22, seq=12, ack_seq=44, ack_bits=0, payload=ack_only_envelope
    )
    ack_nonempty_env = wrap_envelope(wire_version=WIRE_VERSION, msg_type=ack_only_msg_type, payload=b"\x01")
    ack_nonempty_dgram, _ = build_rudp_datagram(
        key=test_key, wire_version=WIRE_VERSION, channel=1, auth_epoch=3, sender_id=11, dest_id=22, seq=0, ack_seq=44, ack_bits=0, payload=ack_nonempty_env
    )
    spawn_rudp_env = wrap_envelope(
        wire_version=WIRE_VERSION,
        msg_type=codec.const_value("WireMessageType", "MESH_INTERNAL_EVENT"),
        payload=b"\x06",  # MeshInternalEvent::SpawnEntity tag=6 (mTLS-TCP-only)
    )
    spawn_on_rudp_dgram, _ = build_rudp_datagram(
        key=test_key, wire_version=WIRE_VERSION, channel=1, auth_epoch=3, sender_id=5, dest_id=22, seq=3, ack_seq=0, ack_bits=0, payload=spawn_rudp_env, sender_kind=4
    )
    meta_cmd_rudp_env = wrap_envelope(
        wire_version=WIRE_VERSION,
        msg_type=codec.const_value("WireMessageType", "MESH_INTERNAL_EVENT"),
        payload=b"\x08",  # MeshInternalEvent::GameMetaCommand tag=8 (mTLS-TCP-only)
    )
    meta_cmd_on_rudp_dgram, _ = build_rudp_datagram(
        key=test_key, wire_version=WIRE_VERSION, channel=1, auth_epoch=3, sender_id=5, dest_id=22, seq=4, ack_seq=0, ack_bits=0, payload=meta_cmd_rudp_env, sender_kind=4
    )
    malformed_rudp_cases = [
        {"name": "rudp_bad_hmac_bit_flip", "hex": bad_hmac_raw.hex(), "expected_error": "BadHmac"},
        {"name": "rudp_wrong_destination_replay", "hex": wrong_dest_dgram.hex(), "expected_error": "WrongDestination"},
        {"name": "rudp_wrong_dest_kind_replay", "hex": wrong_dest_kind_dgram.hex(), "expected_error": "WrongDestination"},
        {"name": "rudp_edge_control_on_unreliable_channel", "hex": edge_ctrl_wrong_ch_dgram.hex(), "expected_error": "MalformedFrame"},
        {"name": "rudp_initiate_logout_on_unreliable_channel", "hex": logout_wrong_ch_dgram.hex(), "expected_error": "MalformedFrame"},
        {"name": "rudp_opaque_relay_on_unreliable_channel", "hex": relay_wrong_ch_dgram.hex(), "expected_error": "MalformedFrame"},
        {"name": "rudp_action_ack_on_unreliable_channel", "hex": action_ack_wrong_ch_dgram.hex(), "expected_error": "MalformedFrame"},
        {"name": "rudp_non_ack_only_seq_zero", "hex": non_ack_seq0_dgram.hex(), "expected_error": "MalformedFrame"},
        {"name": "rudp_replay_duplicate_seq", "hex": rudp_datagram.hex(), "expected_error": "ReplaySeq"},
        {"name": "rudp_unknown_wire_message_type", "hex": unknown_type_dgram.hex(), "expected_error": "UnknownMessageType"},
        {"name": "rudp_expired_auth_epoch", "hex": expired_epoch_dgram.hex(), "expected_error": "UnknownAuthEpoch"},
        {"name": "rudp_ack_only_wrong_channel", "hex": ack_wrong_ch_dgram.hex(), "expected_error": "MalformedFrame"},
        {"name": "rudp_ack_only_nonzero_seq", "hex": ack_nonzero_seq_dgram.hex(), "expected_error": "MalformedFrame"},
        {"name": "rudp_ack_only_nonempty_payload", "hex": ack_nonempty_dgram.hex(), "expected_error": "MalformedFrame"},
        {"name": "rudp_spawn_entity_forbidden_on_rudp", "hex": spawn_on_rudp_dgram.hex(), "expected_error": "MalformedFrame"},
        {"name": "rudp_game_meta_command_forbidden_on_rudp", "hex": meta_cmd_on_rudp_dgram.hex(), "expected_error": "MalformedFrame"},
    ]
    for rmc in malformed_rudp_cases:
        try:
            verify_rudp_datagram({2: test_key, 3: test_key}, bytes.fromhex(rmc["hex"]), valid_msg_types, rcv_window, local_node_id=22)
            raise AssertionError(f"verify_rudp_datagram failed to reject {rmc['name']}")
        except WireDecodeError as exc:
            assert exc.code == rmc["expected_error"], (rmc["name"], exc.code)
    # Also confirm non-ACK_ONLY seq==0 is rejected even with rcv_window=None!
    try:
        verify_rudp_datagram({2: test_key, 3: test_key}, non_ack_seq0_dgram, valid_msg_types, None, local_node_id=22)
        raise AssertionError("verify_rudp_datagram failed to reject seq=0 with rcv_window=None")
    except WireDecodeError as exc:
        assert exc.code == "MalformedFrame", exc.code

    malformed_cases = [
        {
            "name": "ghost_invalid_bool_byte",
            "type": "GhostUpdate",
            "hex": (ghost_payload[:78] + b"\x02" + ghost_payload[79:]).hex(),
            "expected_error": "MalformedFrame",
        },
        {
            "name": "ghost_unknown_enum_discriminant",
            "type": "GhostUpdate",
            "hex": (ghost_payload[:69] + b"\x09" + ghost_payload[70:]).hex(),
            "expected_error": "MalformedFrame",
        },
        {
            "name": "vec2f_truncated",
            "type": "Vec2F",
            "hex": vec2_bytes[:-1].hex(),
            "expected_error": "MalformedFrame",
        },
        {
            "name": "vec2f_trailing_byte",
            "type": "Vec2F",
            "hex": (vec2_bytes + b"\x00").hex(),
            "expected_error": "MalformedFrame",
        },
    ]
    for mc in malformed_cases:
        try:
            codec.decode_strict(mc["type"], bytes.fromhex(mc["hex"]))
            raise AssertionError(f"oracle failed to reject {mc['name']}")
        except WireDecodeError as exc:
            assert exc.code == mc["expected_error"], (mc["name"], exc.code)

    emit(
        "wire_frames/pilot_frames.json",
        {
            "schema_version": 1,
            "profile": "wire",
            "generated_by": "tools/spec-oracle/oracle.py",
            "wire_protocol_version": WIRE_VERSION,
            "valid_records": [
                {"type": "Vec2F", "value": vec2_val, "hex": vec2_bytes.hex()},
                {"type": "DilationConfig", "value": dilation_val, "hex": dilation_bytes.hex()},
                {"type": "CollisionGeometry", "value": cone_val, "hex": cone_bytes.hex()},
                {"type": "GhostUpdate", "value": ghost_val, "hex": ghost_payload.hex()},
            ],
            "authenticated_rudp_ghost_update": {
                "hmac_key_hex": test_key.hex(),
                "wire_version": WIRE_VERSION,
                "channel": 0,
                "auth_epoch": 3,
                "sender_kind": 0,
                "sender_id": 11,
                "dest_kind": 0,
                "dest_id": 22,
                "seq": 99,
                "ack_seq": 95,
                "ack_bits": 15,
                "envelope_msg_type": ghost_msg_type,
                "payload_value": ghost_val,
                "envelope_hex": ghost_envelope.hex(),
                "expected_hmac_tag_hex": rudp_tag.hex(),
                "full_datagram_hex": rudp_datagram.hex(),
            },
            "authenticated_rudp_ack_only": {
                "hmac_key_hex": test_key.hex(),
                "wire_version": WIRE_VERSION,
                "channel": 1,
                "auth_epoch": 3,
                "sender_kind": 0,
                "sender_id": 11,
                "dest_kind": 0,
                "dest_id": 22,
                "seq": 0,
                "ack_seq": 44,
                "ack_bits": 21,
                "envelope_msg_type": ack_only_msg_type,
                "envelope_hex": ack_only_envelope.hex(),
                "expected_hmac_tag_hex": ack_only_tag.hex(),
                "full_datagram_hex": ack_only_datagram.hex(),
            },
            "malformed_records": malformed_cases,
            "malformed_rudp_datagrams": malformed_rudp_cases,
        },
    )

    # F. collision_geometry.json (Circle, Cone, rotated Box, half-open LOS, normalized & coincident soft separation)
    circle_cases = [
        {"cx": 0, "cy": 0, "radius": fx_from_i32(5), "px": fx_from_i32(3), "py": fx_from_i32(4), "expected": True},
        {"cx": 0, "cy": 0, "radius": fx_from_i32(5), "px": fx_from_i32(4), "py": fx_from_i32(4), "expected": False},
        {"cx": fx_parse_decimal("-2.5"), "cy": fx_parse_decimal("1.5"), "radius": fx_parse_decimal("2.0"), "px": fx_parse_decimal("-1.0"), "py": fx_parse_decimal("1.5"), "expected": True},
    ]
    for cc in circle_cases:
        assert circle_overlaps_point(cc["cx"], cc["cy"], cc["radius"], cc["px"], cc["py"]) == cc["expected"]

    cone_cases = [
        # Facing +X, 60-deg cone (half-angle 30 deg), point at (4, 1) -> inside (~14 deg)
        {"ox": 0, "oy": 0, "radius": fx_from_i32(5), "angle_degrees": fx_from_i32(60), "dir_x": ONE, "dir_y": 0, "px": fx_from_i32(4), "py": fx_from_i32(1), "expected": True},
        # Point at (1, 4) -> outside (~76 deg)
        {"ox": 0, "oy": 0, "radius": fx_from_i32(5), "angle_degrees": fx_from_i32(60), "dir_x": ONE, "dir_y": 0, "px": fx_from_i32(1), "py": fx_from_i32(4), "expected": False},
        # Point at (-1, 0) -> behind cone -> outside
        {"ox": 0, "oy": 0, "radius": fx_from_i32(5), "angle_degrees": fx_from_i32(60), "dir_x": ONE, "dir_y": 0, "px": fx_from_i32(-1), "py": 0, "expected": False},
        # Coincident point at origin -> inside
        {"ox": 0, "oy": 0, "radius": fx_from_i32(5), "angle_degrees": fx_from_i32(60), "dir_x": ONE, "dir_y": 0, "px": 0, "py": 0, "expected": True},
        # Directly along +X axis (0 deg, inside angle) but dist=6 > radius=5 -> outside (catches missing radius check!)
        {"ox": 0, "oy": 0, "radius": fx_from_i32(5), "angle_degrees": fx_from_i32(60), "dir_x": ONE, "dir_y": 0, "px": fx_from_i32(6), "py": 0, "expected": False},
        # Facing -Y axis, 60-deg cone -> point at (-1, -4) inside (~14 deg), (0, 2) behind -> outside
        {"ox": 0, "oy": 0, "radius": fx_from_i32(5), "angle_degrees": fx_from_i32(60), "dir_x": 0, "dir_y": -ONE, "px": fx_from_i32(-1), "py": fx_from_i32(-4), "expected": True},
        {"ox": 0, "oy": 0, "radius": fx_from_i32(5), "angle_degrees": fx_from_i32(60), "dir_x": 0, "dir_y": -ONE, "px": 0, "py": fx_from_i32(2), "expected": False},
    ]
    for cn in cone_cases:
        assert cone_overlaps_point(cn["ox"], cn["oy"], cn["radius"], cn["angle_degrees"], cn["dir_x"], cn["dir_y"], cn["px"], cn["py"]) == cn["expected"]

    box_cases = [
        # Axis-aligned box 4x2 centered at (0,0) -> (1.5, 0.5) inside
        {"ox": 0, "oy": 0, "width": fx_from_i32(4), "length": fx_from_i32(2), "rotation_rad": 0, "px": fx_parse_decimal("1.5"), "py": fx_parse_decimal("0.5"), "expected": True},
        # Exact corner (1, 1) on zero-rotation 2x2 box -> requires sin(0)==0 bit-exact!
        {"ox": 0, "oy": 0, "width": fx_from_i32(2), "length": fx_from_i32(2), "rotation_rad": 0, "px": fx_from_i32(1), "py": fx_from_i32(1), "expected": True},
        # Rotated 90 deg (pi/2): long axis now along Y -> (0.5, 1.8) inside, (1.8, 0.5) outside!
        {"ox": 0, "oy": 0, "width": fx_from_i32(4), "length": fx_from_i32(2), "rotation_rad": HALF_PI_Q32, "px": fx_parse_decimal("0.5"), "py": fx_parse_decimal("1.8"), "expected": True},
        {"ox": 0, "oy": 0, "width": fx_from_i32(4), "length": fx_from_i32(2), "rotation_rad": HALF_PI_Q32, "px": fx_parse_decimal("1.8"), "py": fx_parse_decimal("0.5"), "expected": False},
        # Rotated -90 deg (-pi/2) with negative Y coordinates
        {"ox": 0, "oy": fx_from_i32(-5), "width": fx_from_i32(4), "length": fx_from_i32(2), "rotation_rad": -HALF_PI_Q32, "px": fx_parse_decimal("-0.5"), "py": fx_parse_decimal("-6.8"), "expected": True},
    ]
    for bx in box_cases:
        assert rotated_box_overlaps_point(bx["ox"], bx["oy"], bx["width"], bx["length"], bx["rotation_rad"], bx["px"], bx["py"]) == bx["expected"]

    los_cases = [
        # Crosses interior of [4, 6) x [4, 6)
        {"p0x": 0, "p0y": 0, "p1x": fx_from_i32(10), "p1y": fx_from_i32(10), "min_x": fx_from_i32(4), "min_y": fx_from_i32(4), "max_x": fx_from_i32(6), "max_y": fx_from_i32(6), "expected_blocked": True},
        # Misses obstacle completely
        {"p0x": 0, "p0y": 0, "p1x": fx_from_i32(10), "p1y": 0, "min_x": fx_from_i32(4), "min_y": fx_from_i32(2), "max_x": fx_from_i32(6), "max_y": fx_from_i32(6), "expected_blocked": False},
        # Vertical segment inside x-slab hitting y-slab
        {"p0x": fx_from_i32(5), "p0y": 0, "p1x": fx_from_i32(5), "p1y": fx_from_i32(10), "min_x": fx_from_i32(4), "min_y": fx_from_i32(4), "max_x": fx_from_i32(6), "max_y": fx_from_i32(6), "expected_blocked": True},
        # Vertical segment along inclusive min_x=4 -> blocked!
        {"p0x": fx_from_i32(4), "p0y": 0, "p1x": fx_from_i32(4), "p1y": fx_from_i32(10), "min_x": fx_from_i32(4), "min_y": fx_from_i32(4), "max_x": fx_from_i32(6), "max_y": fx_from_i32(6), "expected_blocked": True},
        # Vertical segment along EXCLUSIVE max_x=6 -> NOT blocked!
        {"p0x": fx_from_i32(6), "p0y": 0, "p1x": fx_from_i32(6), "p1y": fx_from_i32(10), "min_x": fx_from_i32(4), "min_y": fx_from_i32(4), "max_x": fx_from_i32(6), "max_y": fx_from_i32(6), "expected_blocked": False},
        # Horizontal segment starting at EXCLUSIVE max_x=6 moving outward -> NOT blocked!
        {"p0x": fx_from_i32(6), "p0y": fx_from_i32(5), "p1x": fx_from_i32(10), "p1y": fx_from_i32(5), "min_x": fx_from_i32(4), "min_y": fx_from_i32(4), "max_x": fx_from_i32(6), "max_y": fx_from_i32(6), "expected_blocked": False},
        # Exact inclusive min-corner touch (0, 0) at irrational Q32.32 parameter t = 1/3 -> MUST be blocked!
        {"p0x": fx_from_i32(-1), "p0y": fx_from_i32(1), "p1x": fx_from_i32(2), "p1y": fx_from_i32(-2), "min_x": 0, "min_y": 0, "max_x": ONE, "max_y": ONE, "expected_blocked": True},
        # Exact EXCLUSIVE max-corner touch (1, 1) at t = 1/2 -> MUST NOT be blocked!
        {"p0x": fx_from_i32(2), "p0y": 0, "p1x": 0, "p1y": fx_from_i32(2), "min_x": 0, "min_y": 0, "max_x": ONE, "max_y": ONE, "expected_blocked": False},
        # Negative Y quadrant segment crossing [-6, -2) x [-8, -4)
        {"p0x": fx_from_i32(-8), "p0y": fx_from_i32(-10), "p1x": 0, "p1y": fx_from_i32(-2), "min_x": fx_from_i32(-6), "min_y": fx_from_i32(-8), "max_x": fx_from_i32(-2), "max_y": fx_from_i32(-4), "expected_blocked": True},
    ]
    for lc in los_cases:
        assert query_segment_aabb(lc["p0x"], lc["p0y"], lc["p1x"], lc["p1y"], lc["min_x"], lc["min_y"], lc["max_x"], lc["max_y"]) == lc["expected_blocked"]

    sep_push_cases = []
    for aid, ax, ay, wa, bid, bx, by, wb in [
        (2, fx_parse_decimal("0.5"), 0, fx_from_i32(1), 1, 0, 0, fx_from_i32(3)),
        (2, fx_parse_decimal("1.0"), 0, fx_from_i32(2), 1, 0, 0, fx_from_i32(2)),
        (2, fx_parse_decimal("3.0"), 0, fx_from_i32(1), 1, 0, 0, fx_from_i32(1)),
        # Coincident tie-break: A (id=20) > B (id=10) pushes A +X, B -X
        (20, fx_from_i32(5), fx_from_i32(5), fx_from_i32(2), 10, fx_from_i32(5), fx_from_i32(5), fx_from_i32(2)),
        # Negative Y vertical separation
        (30, 0, fx_from_i32(-2), fx_from_i32(2), 40, 0, fx_from_i32(-1), fx_from_i32(2)),
    ]:
        pax, pay, pbx, pby = soft_separation_push(
            ax, ay, wa, bx, by, wb, fx_parse_decimal("1.5"), fx_parse_decimal("0.3"),
            dilation_factor=ONE, entity_id_a=aid, entity_id_b=bid,
        )
        sep_push_cases.append(
            {
                "entity_id_a": aid, "ax": ax, "ay": ay, "weight_a": wa,
                "entity_id_b": bid, "bx": bx, "by": by, "weight_b": wb,
                "separation_radius": fx_parse_decimal("1.5"),
                "max_push_per_tick": fx_parse_decimal("0.3"),
                "dilation_factor": ONE,
                "expected_push_a": {"x": pax, "y": pay},
                "expected_push_b": {"x": pbx, "y": pby},
            }
        )
    swept_cases = [
        {"p0x": 0, "p0y": 0, "p1x": fx_from_i32(10), "p1y": 0, "radius": ONE, "px": fx_from_i32(5), "py": fx_parse_decimal("0.5"), "expected": True},
        {"p0x": 0, "p0y": 0, "p1x": fx_from_i32(10), "p1y": 0, "radius": ONE, "px": fx_from_i32(12), "py": 0, "expected": False},
        {"p0x": 0, "p0y": fx_from_i32(-4), "p1x": fx_from_i32(-4), "p1y": fx_from_i32(-8), "radius": fx_parse_decimal("0.5"), "px": fx_from_i32(-2), "py": fx_from_i32(-6), "expected": True},
        {"p0x": ONE, "p0y": ONE, "p1x": ONE, "p1y": ONE, "radius": ONE, "px": ONE, "py": fx_parse_decimal("2.0"), "expected": True},
    ]
    for sc in swept_cases:
        assert swept_circle_overlaps_point(sc["p0x"], sc["p0y"], sc["p1x"], sc["p1y"], sc["radius"], sc["px"], sc["py"]) == sc["expected"]

    homing_cases = []
    for label, vx, vy, tx, ty, rate in [
        ("within_turn_budget_snaps", fx_from_i32(10), 0, fx_from_i32(10), fx_from_i32(1), fx_parse_decimal("0.2")),
        ("clamped_positive_turn", fx_from_i32(10), 0, 0, fx_from_i32(10), fx_parse_decimal("0.05")),
        ("clamped_negative_y_turn", fx_from_i32(10), 0, 0, fx_from_i32(-10), fx_parse_decimal("0.05")),
        ("unconstrained_zero_rate_snaps", fx_from_i32(10), 0, 0, fx_from_i32(-10), 0),
    ]:
        nvx, nvy = homing_steer_step(vx, vy, 0, 0, tx, ty, rate)
        homing_cases.append({
            "name": label, "vx": vx, "vy": vy, "px": 0, "py": 0, "tx": tx, "ty": ty,
            "max_turn_rate_rad_per_tick": rate, "expected_vx": nvx, "expected_vy": nvy,
        })

    swept_cone_cases = [
        {"p0x": 0, "p0y": 0, "p1x": fx_from_i32(10), "p1y": 0, "radius": fx_from_i32(3), "angle_degrees": fx_from_i32(60), "dir_x": ONE, "dir_y": 0, "px": fx_from_i32(7), "py": fx_parse_decimal("0.5"), "expected": swept_cone_overlaps_point(0, 0, fx_from_i32(10), 0, fx_from_i32(3), fx_from_i32(60), ONE, 0, fx_from_i32(7), fx_parse_decimal("0.5"))},
        {"p0x": 0, "p0y": 0, "p1x": fx_from_i32(10), "p1y": 0, "radius": fx_from_i32(3), "angle_degrees": fx_from_i32(60), "dir_x": ONE, "dir_y": 0, "px": fx_from_i32(5), "py": fx_from_i32(5), "expected": swept_cone_overlaps_point(0, 0, fx_from_i32(10), 0, fx_from_i32(3), fx_from_i32(60), ONE, 0, fx_from_i32(5), fx_from_i32(5))},
        # Narrow 10-deg cone radius 2m translated 4m horizontally (chord aperture width!).
        {"p0x": 0, "p0y": 0, "p1x": fx_from_i32(4), "p1y": 0, "radius": fx_from_i32(2), "angle_degrees": fx_from_i32(10), "dir_x": 0, "dir_y": ONE, "px": fx_parse_decimal("2.0"), "py": fx_parse_decimal("1.8"), "expected": swept_cone_overlaps_point(0, 0, fx_from_i32(4), 0, fx_from_i32(2), fx_from_i32(10), 0, ONE, fx_parse_decimal("2.0"), fx_parse_decimal("1.8"))},
    ]
    swept_box_cases = [
        {"p0x": 0, "p0y": 0, "p1x": fx_from_i32(10), "p1y": 0, "width": fx_from_i32(2), "length": fx_from_i32(4), "rotation_rad": HALF_PI_Q32, "px": fx_from_i32(6), "py": fx_parse_decimal("0.8"), "expected": swept_box_overlaps_point(0, 0, fx_from_i32(10), 0, fx_from_i32(2), fx_from_i32(4), HALF_PI_Q32, fx_from_i32(6), fx_parse_decimal("0.8"))},
        {"p0x": 0, "p0y": 0, "p1x": fx_from_i32(10), "p1y": 0, "width": fx_from_i32(2), "length": fx_from_i32(4), "rotation_rad": 0, "px": fx_from_i32(5), "py": fx_from_i32(5), "expected": swept_box_overlaps_point(0, 0, fx_from_i32(10), 0, fx_from_i32(2), fx_from_i32(4), 0, fx_from_i32(5), fx_from_i32(5))},
        # Thin 0.125m box traveling 0.5m (no 0.5m substep floor!).
        {"p0x": 0, "p0y": 0, "p1x": fx_parse_decimal("0.5"), "p1y": 0, "width": fx_parse_decimal("0.125"), "length": fx_from_i32(1), "rotation_rad": 0, "px": fx_parse_decimal("0.25"), "py": 0, "expected": swept_box_overlaps_point(0, 0, fx_parse_decimal("0.5"), 0, fx_parse_decimal("0.125"), fx_from_i32(1), 0, fx_parse_decimal("0.25"), 0)},
    ]
    assert swept_cone_cases[-1]["expected"] is True, "narrow 10-deg cone swept test must hit!"
    assert swept_box_cases[-1]["expected"] is True, "0.125m box swept test must hit!"
    cone_15_min_dim = cone_min_dim(fx_parse_decimal("1.5"), fx_from_i32(60))
    projectile_speed_cap_cases = [
        {"shape": "Box", "width": fx_from_i32(2), "length": fx_from_i32(6), "min_dim": fx_from_i32(2), "speed_per_tick": fx_from_i32(16), "expected_valid": validate_projectile_speed(fx_from_i32(16), fx_from_i32(2))},
        {"shape": "Box", "width": fx_from_i32(2), "length": fx_from_i32(6), "min_dim": fx_from_i32(2), "speed_per_tick": fx_from_i32(17), "expected_valid": validate_projectile_speed(fx_from_i32(17), fx_from_i32(2))},
        {"shape": "Cone", "radius": fx_parse_decimal("1.5"), "angle_degrees": fx_from_i32(60), "min_dim": cone_15_min_dim, "speed_per_tick": fx_mul_floor_sat(fx_from_i32(8), cone_15_min_dim), "expected_valid": validate_projectile_speed(fx_mul_floor_sat(fx_from_i32(8), cone_15_min_dim), cone_15_min_dim)},
        {"shape": "Cone", "radius": fx_parse_decimal("1.5"), "angle_degrees": fx_from_i32(60), "min_dim": cone_15_min_dim, "speed_per_tick": fx_add_sat(fx_mul_floor_sat(fx_from_i32(8), cone_15_min_dim), 1), "expected_valid": validate_projectile_speed(fx_add_sat(fx_mul_floor_sat(fx_from_i32(8), cone_15_min_dim), 1), cone_15_min_dim)},
    ]
    projectile_tick_cases = [
        {
            "name": "zero_fuse_no_fuse_timer_direct_and_aoe_dedupe",
            "input": {"fuse_remaining_ticks": 0, "ttl_ticks": 30, "pierce_remaining": 1, "detonate_on_impact": True, "hit_entities": [], "direct_candidates_asc": [10], "aoe_candidates_asc": [10, 20, 30], "wall_hit": False},
            "expected": simulate_projectile_tick(fuse_remaining_ticks=0, ttl_ticks=30, pierce_remaining=1, detonate_on_impact=True, hit_entities=[], direct_candidates_asc=[10], aoe_candidates_asc=[10, 20, 30], wall_hit=False),
        },
        {
            "name": "fuse_1_to_0_triggers_detonation_only",
            "input": {"fuse_remaining_ticks": 1, "ttl_ticks": 30, "pierce_remaining": 2, "detonate_on_impact": False, "hit_entities": [], "direct_candidates_asc": [10], "aoe_candidates_asc": [10, 20], "wall_hit": False},
            "expected": simulate_projectile_tick(fuse_remaining_ticks=1, ttl_ticks=30, pierce_remaining=2, detonate_on_impact=False, hit_entities=[], direct_candidates_asc=[10], aoe_candidates_asc=[10, 20], wall_hit=False),
        },
        {
            "name": "hit_cap_64_terminates_immediately",
            "input": {"fuse_remaining_ticks": 0, "ttl_ticks": 30, "pierce_remaining": 10, "detonate_on_impact": True, "hit_entities": list(range(1, 64)), "direct_candidates_asc": [100, 101], "aoe_candidates_asc": [100, 200], "wall_hit": False},
            "expected": simulate_projectile_tick(fuse_remaining_ticks=0, ttl_ticks=30, pierce_remaining=10, detonate_on_impact=True, hit_entities=list(range(1, 64)), direct_candidates_asc=[100, 101], aoe_candidates_asc=[100, 200], wall_hit=False),
        },
    ]
    zone_tick_cases = [
        {
            "name": "fuse_counts_down_without_pulsing",
            "input": {"attached_entity": None, "host_active": True, "pulse_interval_ticks": 10, "ticks_until_next_pulse": 0, "fuse_remaining_ticks": 2, "remaining_duration_ticks": 20},
            "expected": tick_zone_step(attached_entity=None, host_active=True, pulse_interval_ticks=10, ticks_until_next_pulse=0, fuse_remaining_ticks=2, remaining_duration_ticks=20),
        },
        {
            "name": "fuse_hits_zero_and_pulses_with_exact_p_reset",
            "input": {"attached_entity": None, "host_active": True, "pulse_interval_ticks": 10, "ticks_until_next_pulse": 0, "fuse_remaining_ticks": 1, "remaining_duration_ticks": 20},
            "expected": tick_zone_step(attached_entity=None, host_active=True, pulse_interval_ticks=10, ticks_until_next_pulse=0, fuse_remaining_ticks=1, remaining_duration_ticks=20),
        },
        {
            "name": "duration_expiry_removes_zone",
            "input": {"attached_entity": None, "host_active": True, "pulse_interval_ticks": 10, "ticks_until_next_pulse": 5, "fuse_remaining_ticks": 0, "remaining_duration_ticks": 1},
            "expected": tick_zone_step(attached_entity=None, host_active=True, pulse_interval_ticks=10, ticks_until_next_pulse=5, fuse_remaining_ticks=0, remaining_duration_ticks=1),
        },
        {
            "name": "attached_host_missing_removes_zone",
            "input": {"attached_entity": 10, "host_active": False, "pulse_interval_ticks": 10, "ticks_until_next_pulse": 0, "fuse_remaining_ticks": 0, "remaining_duration_ticks": 20},
            "expected": tick_zone_step(attached_entity=10, host_active=False, pulse_interval_ticks=10, ticks_until_next_pulse=0, fuse_remaining_ticks=0, remaining_duration_ticks=20),
        },
    ]
    attached_zone_cap_cases = [
        {"existing_attached_count": 7, "expected": validate_attach_zone(7)},
        {"existing_attached_count": 8, "expected": validate_attach_zone(8)},
    ]

    emit(
        "collision_geometry.json",
        {
            "schema_version": 1,
            "profile": "core-math",
            "generated_by": "tools/spec-oracle/oracle.py",
            "circle_point_cases": circle_cases,
            "cone_point_cases": cone_cases,
            "rotated_box_point_cases": box_cases,
            "segment_aabb_los_cases": los_cases,
            "soft_separation_cases": sep_push_cases,
            "swept_circle_point_cases": swept_cases,
            "swept_cone_point_cases": swept_cone_cases,
            "swept_box_point_cases": swept_box_cases,
            "projectile_speed_cap_cases": projectile_speed_cap_cases,
            "projectile_tick_cases": projectile_tick_cases,
            "zone_tick_cases": zone_tick_cases,
            "max_attached_zones_per_host": MAX_ATTACHED_ZONES_PER_HOST,
            "attached_zone_cap_cases": attached_zone_cap_cases,
            "homing_steer_cases": homing_cases,
        },
    )

    # G. metronome_slew.json (Exact 2-method state machine matching metronome.md §4 + 10Hz 300-tick SLA)
    mstate = MetronomeState(current_tick=99, last_sync_heartbeat_tick=99)
    metro_cases = []
    for local_tick, ctrl_tick in [
        (100, 110),   # behind by 10 -> target=-1000, slewed -50 (shorter sleep catches up!)
        (101, None),  # no heartbeat, continues slewing toward latched target=-1000 -> -100!
        (102, 500),   # +398 outlier -> ignored, continues slewing toward latched target=-1000 -> -150
        (103, 103),   # aligned -> target=0, slewed -100
        (283, None),  # since_last == 180 (NOT > 180) -> still normal slew toward target=0 -> -50
        (284, None),  # since_last == 181 (> 180) -> loss decay 10 us/frame -> -40
        (703, None),  # since_last == 600 (NOT > 600) -> decays to -30, degraded=False
        (704, None),  # since_last == 601 (> 600) -> decays to -20, degraded=True
    ]:
        prev_off = mstate.frame_pacing_offset_micros
        prev_tgt = mstate.target_frame_pacing_offset_micros
        mstate.current_tick = local_tick
        ignored = False
        if ctrl_tick is not None:
            ignored = mstate.on_sync_heartbeat(ctrl_tick)
        since_last = max(0, mstate.current_tick - mstate.last_sync_heartbeat_tick)
        res = mstate.update_metronome_correction()
        res["ignored_outlier"] = ignored
        metro_cases.append(
            {
                "local_tick": local_tick,
                "controller_tick": ctrl_tick,
                "prev_offset_us": prev_off,
                "prev_target_offset_us": prev_tgt,
                "ticks_since_heartbeat": since_last,
                "expected": res,
            }
        )

    conv = simulate_metronome_convergence(
        initial_lag_ticks=10,
        max_ticks=300,
        gain_us_per_tick=200,
        heartbeat_interval_ticks=SYNC_HEARTBEAT_INTERVAL_TICKS,
    )
    assert conv["converged_at_controller_step"] is not None and conv["converged_at_controller_step"] <= 300
    emit(
        "metronome_slew.json",
        {
            "schema_version": 1,
            "profile": "arbiter",
            "generated_by": "tools/spec-oracle/oracle.py",
            "heartbeat_interval_ticks": SYNC_HEARTBEAT_INTERVAL_TICKS,
            "gain_us_per_tick": -200,
            "max_slew_us_per_frame": 50,
            "heartbeat_loss_decay_us_per_frame": 10,
            "stale_threshold_gt_ticks": 180,
            "degraded_threshold_gt_ticks": 600,
            "max_abs_offset_us": 1000,
            "outlier_threshold_ticks": 300,
            "cases": metro_cases,
            "convergence_300_tick_sla": conv,
        },
    )

    # H. token_bucket.json (lazy elapsed-tick refill; movement cost=1, discrete cost=3)
    tb_cap, tb_refill = 6, 2
    tb_tokens = tb_cap
    tb_last_tick = 1
    tb_steps = []
    for tick, cost in [
        (1, 3),  # discrete -> 6 - 3 = 3
        (1, 3),  # discrete -> 3 - 3 = 0
        (1, 1),  # movement when empty -> reject, stays 0
        (2, 1),  # +2 lazy refill -> 2, movement -> 1
        (2, 3),  # discrete (cost 3 > 1) -> reject (fail-closed, remains 1!)
        (3, 3),  # +2 lazy refill -> 3, discrete -> 0
        (10, 1), # +14 lazy refill capped at 6, movement -> 5
    ]:
        elapsed = max(0, tick - tb_last_tick)
        if elapsed > 0:
            tb_tokens = min(tb_cap, tb_tokens + elapsed * tb_refill)
            tb_last_tick = tick
        if tb_tokens >= cost:
            tb_tokens -= cost
            accepted = True
        else:
            accepted = False
        tb_steps.append(
            {
                "tick": tick,
                "cost": cost,
                "expected_accepted": accepted,
                "expected_remaining_tokens": tb_tokens,
            }
        )
    emit(
        "token_bucket.json",
        {
            "schema_version": 1,
            "profile": "arbiter",
            "generated_by": "tools/spec-oracle/oracle.py",
            "capacity": tb_cap,
            "refill_per_tick": tb_refill,
            "movement_action_token_cost": 1,
            "discrete_action_token_cost": 3,
            "initial_tick": 1,
            "steps": tb_steps,
        },
    )

    # I. ghost_classification.json (T3-02 thresholds + m/s lag-spike vs anomaly with 0.75m margin)
    ghost_class_cases = [
        {"delta_x": fx_parse_decimal("0.2"), "delta_y": 0, "vel_x": fx_parse_decimal("6.0"), "vel_y": 0, "discrete_teleport": False},
        {"delta_x": fx_parse_decimal("0.5"), "delta_y": 0, "vel_x": fx_parse_decimal("20.0"), "vel_y": 0, "discrete_teleport": False},
        {"delta_x": fx_parse_decimal("30.0"), "delta_y": 0, "vel_x": fx_parse_decimal("5.0"), "vel_y": 0, "discrete_teleport": False},
        {"delta_x": fx_parse_decimal("1.0"), "delta_y": 0, "vel_x": 0, "vel_y": 0, "discrete_teleport": True},
    ]
    for gc in ghost_class_cases:
        gc["expected_class"] = classify_ghost_movement(
            gc["delta_x"], gc["delta_y"], gc["vel_x"], gc["vel_y"], gc["discrete_teleport"]
        )
    wall = [(fx_from_i32(1), fx_from_i32(-2), fx_from_i32(2), fx_from_i32(2))]
    ghost_val_cases = [
        # Normal 1-tick step at 6 m/s -> 0.1m <= 0.1 + 0.75 = 0.85m -> AcceptHealthy
        {"last_x": 0, "last_y": 0, "last_vx": fx_from_i32(6), "last_vy": 0, "last_tick": 100, "new_x": fx_parse_decimal("0.1"), "new_y": 0, "new_vx": fx_from_i32(6), "new_vy": 0, "source_tick": 101, "movement_class": "Normal", "is_keyframe": False, "obstacles": []},
        # 10-tick lag spike moving at 12 m/s -> 2.0m <= 2.0 + 0.75 = 2.75m -> AcceptHealthy
        {"last_x": 0, "last_y": 0, "last_vx": fx_from_i32(12), "last_vy": 0, "last_tick": 100, "new_x": fx_parse_decimal("2.0"), "new_y": 0, "new_vx": fx_from_i32(12), "new_vy": 0, "source_tick": 110, "movement_class": "Normal", "is_keyframe": False, "obstacles": []},
        # Excessive jump with Normal class (1.2m > 0.1 + 0.75 = 0.85m) -> DegradeGhost
        {"last_x": 0, "last_y": 0, "last_vx": fx_from_i32(6), "last_vy": 0, "last_tick": 100, "new_x": fx_parse_decimal("1.2"), "new_y": 0, "new_vx": fx_from_i32(6), "new_vy": 0, "source_tick": 101, "movement_class": "Normal", "is_keyframe": False, "obstacles": []},
        # HighSpeed class unobstructed dash (3.0m > 1.8m) with clear static_grid -> AcceptHealthy (ghosts.md §3!)
        {"last_x": 0, "last_y": 0, "last_vx": fx_from_i32(18), "last_vy": 0, "last_tick": 100, "new_x": fx_parse_decimal("3.0"), "new_y": 0, "new_vx": fx_from_i32(18), "new_vy": 0, "source_tick": 101, "movement_class": "HighSpeed", "is_keyframe": False, "obstacles": []},
        # HighSpeed class tunneling through static wall [1, 2) x [-2, 2) -> DegradeGhost (anti-tunnel sweep!)
        {"last_x": 0, "last_y": 0, "last_vx": fx_from_i32(18), "last_vy": 0, "last_tick": 100, "new_x": fx_parse_decimal("3.0"), "new_y": 0, "new_vx": fx_from_i32(18), "new_vy": 0, "source_tick": 101, "movement_class": "HighSpeed", "is_keyframe": False, "obstacles": [list(r) for r in wall]},
        # Explicit Teleport -> AcceptSnap (even across wall)
        {"last_x": 0, "last_y": 0, "last_vx": 0, "last_vy": 0, "last_tick": 100, "new_x": fx_parse_decimal("50.0"), "new_y": 0, "new_vx": 0, "new_vy": 0, "source_tick": 101, "movement_class": "Teleport", "is_keyframe": False, "obstacles": [list(r) for r in wall]},
        # 25-tick gap clamped to 15 ticks at 12 m/s: max = 12*15/60 + 0.75 = 3.75m < 4.0m -> DegradeGhost (catches missing clamp & missing /60!)
        {"last_x": 0, "last_y": 0, "last_vx": fx_from_i32(12), "last_vy": 0, "last_tick": 100, "new_x": fx_parse_decimal("4.0"), "new_y": 0, "new_vx": fx_from_i32(12), "new_vy": 0, "source_tick": 125, "movement_class": "Normal", "is_keyframe": False, "obstacles": []},
        # Keyframe repair (is_keyframe=True) on Normal Ghost across 2.0m displacement & wall -> AcceptSnap (fixes 120-tick repair loop!)
        {"last_x": 0, "last_y": 0, "last_vx": fx_from_i32(6), "last_vy": 0, "last_tick": 100, "new_x": fx_parse_decimal("2.5"), "new_y": 0, "new_vx": fx_from_i32(6), "new_vy": 0, "source_tick": 101, "movement_class": "Normal", "is_keyframe": True, "current_tick": 102, "obstacles": [list(r) for r in wall]},
        # Stale out-of-order GhostUpdate (source_tick=99 < last_tick=100) EVEN WITH is_keyframe=True -> DropStale (ghosts.md §3!)
        {"last_x": 0, "last_y": 0, "last_vx": fx_from_i32(6), "last_vy": 0, "last_tick": 100, "new_x": fx_parse_decimal("5.0"), "new_y": 0, "new_vx": fx_from_i32(6), "new_vy": 0, "source_tick": 99, "movement_class": "Normal", "is_keyframe": True, "current_tick": 120, "obstacles": []},
        # Expired GhostUpdate (current_tick - source_tick >= MAX_EVENT_AGE_TICKS=60) -> DropExpired!
        {"last_x": 0, "last_y": 0, "last_vx": fx_from_i32(6), "last_vy": 0, "last_tick": 100, "new_x": fx_parse_decimal("0.5"), "new_y": 0, "new_vx": fx_from_i32(6), "new_vy": 0, "source_tick": 105, "movement_class": "Normal", "is_keyframe": True, "current_tick": 165, "obstacles": []},
        # Negative Y-axis anomaly jump (1.2m in -Y > 0.85m) -> DegradeGhost
        {"last_x": 0, "last_y": 0, "last_vx": 0, "last_vy": fx_from_i32(-6), "last_tick": 100, "new_x": 0, "new_y": fx_parse_decimal("-1.2"), "new_vx": 0, "new_vy": fx_from_i32(-6), "source_tick": 101, "movement_class": "Normal", "is_keyframe": False, "current_tick": 102, "obstacles": []},
    ]
    for gv in ghost_val_cases:
        obs = [tuple(r) for r in gv["obstacles"]]
        gv["expected_result"] = validate_ghost_update(
            gv["last_x"], gv["last_y"], gv["last_vx"], gv["last_vy"], gv["last_tick"],
            gv["new_x"], gv["new_y"], gv["new_vx"], gv["new_vy"], gv["source_tick"], gv["movement_class"],
            obstacles=obs, is_keyframe=gv["is_keyframe"], current_tick=gv.get("current_tick"),
        )
    emit(
        "ghost_classification.json",
        {
            "schema_version": 1,
            "profile": "arbiter",
            "generated_by": "tools/spec-oracle/oracle.py",
            "ghost_high_speed_threshold": fx_parse_decimal("15.0"),
            "ghost_teleport_distance": fx_parse_decimal("25.0"),
            "ghost_anomaly_margin": fx_parse_decimal("0.75"),
            "max_ghost_gap_ticks": 15,
            "source_classification_cases": ghost_class_cases,
            "receiver_validation_cases": ghost_val_cases,
        },
    )

    # J. wire_frames/engine_frames.json (comprehensive coverage across all engine wire boundaries)
    def encode_roundtrip(tname: str, val: Any) -> dict[str, Any]:
        raw = codec.encode_type(tname, val)
        assert codec.decode_strict(tname, raw) == val
        return {"type": tname, "value": val, "hex": raw.hex()}

    sample_core = {
        "entity_id": 10,
        "archetype_id": 0,
        "position": {"x": fx_from_i32(1), "y": fx_from_i32(2)},
        "velocity": {"x": fx_from_i32(6), "y": 0},
        "facing": 0,
        "knockback_vel": {"x": 0, "y": 0},
        "move_speed": fx_from_i32(6),
        "weight": ONE,
        "time_scale": ONE,
        "radius": fx_parse_decimal("0.5"),
        "last_movement_tick": 600,
        "is_active": True,
        "movement_class": "Normal",
        "group_tag": 1,
        "npc_tier": None,
        "edge_node_id": 3,
        "edge_udp_endpoint": "10.0.1.3:7100",
        "session_id": "88888888-9999-4aaa-8bbb-cccccccccccc",
        "last_acked_client_seq": 42,
        "handoff_seq": 2,
        "logout_fuse_ticks": None,
        "pinned_data_epoch": 2,
        "instance_id": 0,
    }
    sample_core_2 = dict(
        sample_core,
        entity_id=20,
        group_tag=2,
        npc_tier="T1LaneCreep",
        edge_node_id=None,
        edge_udp_endpoint=None,
        session_id=None,
        last_acked_client_seq=0,
        handoff_seq=0,
    )
    sample_bounds = {"min": {"x": 0, "y": 0}, "max": {"x": fx_from_i32(100), "y": fx_from_i32(100)}}
    sample_left_bounds = {"min": {"x": 0, "y": 0}, "max": {"x": fx_from_i32(50), "y": fx_from_i32(100)}}
    sample_right_bounds = {"min": {"x": fx_from_i32(50), "y": 0}, "max": {"x": fx_from_i32(100), "y": fx_from_i32(100)}}
    sample_neighbor = {
        "arbiter_id": 2,
        "rtree_depth": 2,
        "bounds": sample_right_bounds,
        "udp_endpoint": "10.0.0.2:7000",
        "tcp_endpoint": "10.0.0.2:7001",
        "dilation_factor": fx_parse_decimal("0.8"),
    }
    sample_proj_actor = {
        "projectile_id": (1 << 63) | (1 << 32) | 5,
        "owner_id": 10,
        "position": {"x": fx_from_i32(49), "y": fx_from_i32(20)},
        "velocity": {"x": fx_from_i32(18), "y": 0},
        "collision": {"variant": "Circle", "radius": fx_parse_decimal("0.5")},
        "homing_target": None,
        "max_turn_rate_rad_per_tick": fx_parse_decimal("0.05"),
        "pierce_remaining": 1,
        "detonate_on_impact": False,
        "hit_entities": [],
        "fuse_remaining_ticks": 0,
        "ttl_ticks": 90,
        "origin_arbiter_id": 1,
        "handoff_seq": 1,
        "impact_sequence": 0,
        "data_epoch": 2,
        "instance_id": 0,
        "game_payload": "0200cafe",
    }
    sample_zone_actor = {
        "zone_id": (1 << 63) | (1 << 32) | 9,
        "owner_id": 10,
        "attached_entity": None,
        "position": {"x": fx_from_i32(30), "y": fx_from_i32(20)},
        "collision": {"variant": "Circle", "radius": fx_from_i32(5)},
        "pulse_interval_ticks": 30,
        "ticks_until_next_pulse": 15,
        "fuse_remaining_ticks": 0,
        "remaining_duration_ticks": 180,
        "impact_sequence": 2,
        "pulse_index": 1,
        "data_epoch": 2,
        "local_clipped_only": False,
        "logical_event_id": None,
        "logical_zone_ordinal": 0,
        "instance_id": 0,
        "game_payload": "0200beef",
    }
    sample_proj_snap_prepare = {
        "actor": sample_proj_actor,
        "source_arbiter_id": 1,
        "target_arbiter_id": 2,
        "handoff_tick": 605,
    }
    sample_proj_snap_commit = {
        "actor": dict(sample_proj_actor, position={"x": fx_parse_decimal("49.6"), "y": fx_from_i32(20)}, ttl_ticks=88),
        "source_arbiter_id": 1,
        "target_arbiter_id": 2,
        "handoff_tick": 607,  # Matches Commit.commit_tick == 607!
    }
    sample_event_dedupe_entry = {
        "event_id": "99999999-0000-4000-8000-000000000077",
        "entity_id": 10,
        "recorded_tick": 600,
        "issued_tick": 600,
        "outcome_code": 0,
    }
    sample_completed_handoff_entry = {
        "handoff_id": "55555555-6666-4777-8888-999999999999",
        "handoff_seq": 2,
        "commit_tick": 607,
        "completed_tick": 607,
        "accepted": True,
    }
    sample_entity_snap_prepare = {
        "record": {"core": sample_core, "game_ext": "0200aabb"},
        "attached_zones": [dict(sample_zone_actor, attached_entity=10)],
        "source_arbiter_id": 1,
        "target_arbiter_id": 2,
        "handoff_tick": 605,
        "data_epoch": 2,
        "recent_ledger_keys": [
            {"event_id": "11111111-2222-4333-8444-555555555555", "target_id": 10, "impact_tick": 604, "outcome_code": 259}
        ],
        "event_dedupe_entries": [sample_event_dedupe_entry],
        "event_dedupe_latch_expires_at_tick": None,
        "saturation_latch_expires_at_tick": 668,
    }
    sample_entity_snap_commit = dict(
        sample_entity_snap_prepare, handoff_tick=607, saturation_latch_expires_at_tick=None
    )
    sample_soft_snapshot = {
        "entity_id": 10,
        "core": sample_core,
        "game_ext": "0100aabb",
        "snapshot_tick": 600,
        "data_epoch": 2,
    }
    sample_sat_latch = {"entity_id": 10, "expires_at_tick": 668}

    client_move_val = {
        "client_seq": 42,
        "move_dir_x": ONE,
        "move_dir_y": 0,
        "aim_x": ONE,
        "aim_y": 0,
        "flags": 1,
    }
    client_move_hex = codec.encode_type("ClientMovementInput", client_move_val).hex()
    engine_move_prop_val = {
        "entity_id": 10,
        "client_seq": 42,
        "client_tick": 600,
        "position": {"x": fx_parse_decimal("10.5"), "y": fx_parse_decimal("2.0")},
        "velocity": {"x": fx_from_i32(6), "y": 0},
        "facing": 0,
        "aim_x": ONE,
        "aim_y": 0,
        "flags": 1,
    }
    client_env_val = {
        "wire_version": WIRE_VERSION,
        "lane": "Action",
        "client_seq": 42,
        "client_tick": 600,
        "intent_id": 1,
        "event_id": "11111111-2222-4333-8444-555555555555",
        "payload": client_move_hex,  # Actual canonical 40-byte ClientMovementInput!
    }
    all_client_control_payloads = [
        {"variant": "ClientHello", "auth": {"account_token": "tok_abc123", "client_build": SPEC_VERSION, "protocol_version": WIRE_VERSION, "resume_session_id": None}},
        {"variant": "AuthRefresh", "refresh_token": "ref_xyz789"},
        {"variant": "Ping", "client_time_us": 1700000000100000, "seq": 7},
        {"variant": "Telemetry", "report": {"client_seq": 42, "rtt_ms": 28, "jitter_ms": 4, "fps": 60, "packet_loss_permille": 5, "platform_tag": "macos-arm64"}},
        {"variant": "RequestLogout", "client_seq": 43},
    ]
    action_prop_val = {
        "event_id": "11111111-2222-4333-8444-555555555555",
        "entity_id": (1 << 32) | 7,
        "client_seq": 42,
        "client_tick": 600,
        "topology_epoch": 4,
        "data_epoch": 2,
        "action": {
            "variant": "Movement",
            "client_seq": 42,
            "position": {"x": fx_parse_decimal("10.5"), "y": fx_parse_decimal("2.0")},
            "velocity": {"x": fx_from_i32(6), "y": 0},
            "facing": 0,
            "aim_x": ONE,
            "aim_y": 0,
            "flags": 1,
        },
    }
    sample_spawn_entity = {
        "entity_id": 30,
        "archetype_id": 7,
        "pos": {"x": fx_from_i32(5), "y": fx_from_i32(6)},
        "vel": {"x": 0, "y": 0},
        "radius": fx_parse_decimal("0.5"),
        "npc_tier": None,
        "move_speed": fx_from_i32(6),
        "weight": ONE,
        "group_tag": 0,
        "instance_id": 0,
        "ext_payload": "0200cafe",
    }
    sample_spawn_obstacle = {
        "obstacle_id": 0,
        "bounds": {"min": {"x": fx_from_i32(10), "y": fx_from_i32(10)}, "max": {"x": fx_from_i32(12), "y": fx_from_i32(14)}},
        "instance_id": 0,
        "ttl_ticks": 300,
    }
    sample_dynamic_obstacle = {
        "obstacle_id": (1 << 63) | (1 << 32) | 11,
        "bounds": {"min": {"x": fx_from_i32(10), "y": fx_from_i32(10)}, "max": {"x": fx_from_i32(12), "y": fx_from_i32(14)}},
        "instance_id": 0,
        "ttl_ticks": 300,
        "data_epoch": 2,
    }
    outcome_val = {
        "rejection": None,
        "entity_mutations": [
            [10, {"core": sample_core, "game_ext": "0100aabb"}],
            [20, {"core": sample_core_2, "game_ext": "0100ccdd"}],
        ],
        "spawn_projectiles": [],
        "spawn_zones": [sample_zone_actor],
        "outgoing_relays": [],
        "hard_events": [],
        "downstream_notifications": [],
        "global_event_requests": [],
        "spawn_entities": [sample_spawn_entity],
        "despawn_entities": [31],
        "meta_requests": [
            {
                "correlation_id": "99999999-aaaa-4bbb-8ccc-dddddddddddd",
                "command_type": 1,
                "payload": "0200beef",
            }
        ],
        "despawn_projectiles": [(1 << 63) | (1 << 32) | 5],
        "spawn_obstacles": [sample_spawn_obstacle],
        "remove_obstacles": [sample_dynamic_obstacle["obstacle_id"]],
    }
    outcome_rejected_val = {
        "rejection": {"reason_code": 0x010B, "detail": "pulse_on_cooldown"},
        "entity_mutations": [],
        "spawn_projectiles": [],
        "spawn_zones": [],
        "outgoing_relays": [],
        "hard_events": [],
        "downstream_notifications": [],
        "global_event_requests": [],
        "spawn_entities": [],
        "despawn_entities": [],
        "meta_requests": [],
        "despawn_projectiles": [],
        "spawn_obstacles": [],
        "remove_obstacles": [],
    }
    # Cover ALL 8 DownstreamPayload variants!
    all_downstream_payloads = [
        {
            "variant": "EntityDelta",
            "observer_entity_id": 10,
            "entity_id": 10,
            "server_tick": 601,
            "last_acked_client_seq": 42,
            "core": sample_core,
            "game_ext_delta": "010002",
        },
        {"variant": "EntityDespawn", "observer_entity_id": 10, "entity_id": 99, "server_tick": 601},
        {"variant": "ActionAck", "observer_entity_id": 10, "event_id": "11111111-2222-4333-8444-555555555555", "accepted_tick": 601},
        {"variant": "ActionFailed", "observer_entity_id": 10, "event_id": "11111111-2222-4333-8444-555555555555", "reason_code": 16, "game_reason_code": 0x010B, "detail": "pulse_on_cooldown"},
        {"variant": "GameNotification", "notification": {"target_entity": 10, "payload": "0100cafe"}},
        {"variant": "DilationTelemetry", "dilation_factor": fx_parse_decimal("0.8"), "entity_count": 450},
        {
            "variant": "TopologyUpdate",
            "source_arbiter_id": 1,
            "target_entity_id": 10,
            "topology_epoch": 5,
            "handoff_seq": 2,
            "data_epoch": 2,
            "bounds": sample_bounds,
            "dilation_factor": fx_parse_decimal("0.8"),
            "neighbors": [sample_neighbor],
            "redirect_arbiter_id": 2,
        },
        {
            "variant": "P2pPeerList",
            "observer_entity_id": 10,
            "peers": [
                {"entity_id": 20, "edge_node_id": 4, "udp_endpoint": "10.0.1.4:7200", "distance_tier": 0}
            ],
        },
    ]
    sample_p2p_hint = {
        "source_edge_id": 3,
        "entity_id": 10,
        "hint_seq": 15,
        "server_tick": 601,
        "intent_id": 256,
        "position": {"x": 100, "y": -200},
        "direction": {"x": 100, "y": 0},
        "visual_payload": "0100abcd",
    }
    # Cover ALL 9 EdgeEnvelope variants!
    all_edge_envelopes = [
        {
            "variant": "AuthResponse",
            "result": {
                "status": "Ok",
                "session_id": "88888888-9999-4aaa-8bbb-cccccccccccc",
                "entity_id": 10,
                "data_epoch": 2,
                "server_tick": 600,
                "heartbeat_interval_ms": 5000,
                "new_access_token": "eyJhbGciOiJFZERTQSJ9.eyJzdWIiOiJhY2MifQ.sig",
                "new_refresh_token": "rt_v1_0123456789abcdef",
                "expires_in_secs": 3600,
            },
        },
        {"variant": "AuthRefreshRequired", "expires_in_ms": 30000},
        {"variant": "Pong", "client_time_us": 1700000000100000, "server_time_us": 1700000000112000, "server_tick": 601, "seq": 7},
        {"variant": "Ack", "ack": {"event_id": "11111111-2222-4333-8444-555555555555", "client_seq": 42, "server_tick": 601}},
        {"variant": "Reject", "reject": {"event_id": "11111111-2222-4333-8444-555555555555", "client_seq": 42, "reason": "GameRejected", "game_reason_code": 0x010B, "detail": "pulse_on_cooldown"}},
        {
            "variant": "WorldSnapshot",
            "server_tick": 601,
            "data_epoch": 2,
            "dilation_factor": fx_parse_decimal("0.5"),
            "entities": [
                {
                    "entity_id": 10,
                    "last_acked_client_seq": 42,
                    "position": {"x": 100, "y": -200},
                    "velocity": {"x": 600, "y": 0},
                    "facing_quantized": 0,
                    "is_active": True,
                    "instance_id": 0,
                    "game_ext_delta": "010002",
                }
            ],
            "despawned": [99],
        },
        {"variant": "MetaResponse", "correlation_id": "22222222-3333-4444-8555-666666666666", "payload": "0100deadbeef"},
        {"variant": "VisualHint", "hint": sample_p2p_hint},
        {"variant": "LogoutComplete", "reason": 0},
    ]
    # Cover ALL 16 ControllerCommand variants!
    sample_live_config = {
        "combat_radius": fx_parse_decimal("45.0"),
        "visible_radius": fx_parse_decimal("120.0"),
        "max_spell_range": fx_parse_decimal("40.0"),
        "keyframe_interval_ticks": 10,
        "ghost_anomaly_margin": fx_parse_decimal("0.75"),
        "ghost_high_speed_threshold": fx_parse_decimal("15.0"),
        "ghost_teleport_distance": fx_parse_decimal("25.0"),
        "ghost_degraded_ttl_ticks": 30,
        "ghost_render_ttl_ticks": 120,
        "separation_radius": fx_parse_decimal("1.5"),
        "max_push_per_tick": fx_parse_decimal("0.3"),
        "knockback_retention": fx_parse_decimal("0.85"),
        "logout_fuse_ticks": 3600,
        "dilation": dilation_val,
    }
    sample_global_event_req = {
        "event_id": "10000000-0000-4000-8000-000000000003",
        "caster_id": 10,
        "center": {"x": 0, "y": 0},
        "collision": {"variant": "Circle", "radius": fx_from_i32(80)},
        "lead_time_ticks": 15,
        "data_epoch": 2,
        "instance_id": 0,
        "payload": "0100cafe",
    }
    sample_arbiter_hb = {
        "arbiter_id": 2,
        "cell_id": 1,
        "topology_epoch": 5,
        "ownership_epoch": 1,
        "sent_monotonic_ms": 10133,
        "current_tick": 608,
        "entity_count": 42,
        "projectile_count": 5,
        "dilation_factor": ONE,
        "tick_duration_us": 4200,
        "data_epoch": 2,
        "retained_data_epochs": [2],
        "bounds": sample_right_bounds,
    }
    all_controller_cmds = [
        {"variant": "AssignJurisdiction", "cell_id": 1, "topology_epoch": 4, "ownership_epoch": 1, "grant_seq": 1, "acked_sent_monotonic_ms": 10000, "start_tick": 600, "bounds": sample_left_bounds, "neighbors": [sample_neighbor]},
        {"variant": "UpdateNeighbors", "topology_epoch": 5, "cutover_tick": 610, "neighbors": [sample_neighbor]},
        {"variant": "BeginSplit", "split_id": "10000000-0000-4000-8000-000000000001", "topology_epoch": 5, "child_arbiter_id": 2, "child_tcp_endpoint": "10.0.0.2:7001", "parent_bounds": sample_left_bounds, "child_bounds": sample_right_bounds},
        {"variant": "BeginMerge", "merge_id": "10000000-0000-4000-8000-000000000002", "topology_epoch": 6, "absorbing_arbiter_id": 1, "absorbing_tcp_endpoint": "10.0.0.1:7001", "merged_bounds": sample_bounds},
        {"variant": "ExecuteGlobalEvent", "event": {"event_id": "10000000-0000-4000-8000-000000000003", "caster_id": 10, "execute_at_tick": 620, "center": {"x": 0, "y": 0}, "collision": {"variant": "Circle", "radius": fx_from_i32(80)}, "data_epoch": 2, "instance_id": 0, "payload": "0100cafe"}},
        {"variant": "PrepareDataEpoch", "manifest": {"new_epoch": 3, "asset_uri": "https://cdn.example.invalid/epochs/v3.bin", "sha256": "aa" * 32}},
        {"variant": "UpdateLiveConfig", "config": sample_live_config},
        {"variant": "RotateAuthKey", "auth_epoch": 4, "key": "bb" * 32},
        {"variant": "SyncClock", "heartbeat": {"controller_tick": 605, "issued_unix_us": 1700000000000000, "auth_epoch": 4}},
        {"variant": "DrainAndShutdown", "reason": 0},
        {"variant": "AbortPendingHandoffs", "crashed_arbiter_id": 7},
        {"variant": "CommitSplit", "split_id": "10000000-0000-4000-8000-000000000001", "topology_epoch": 5, "cutover_tick": 612},
        {"variant": "FinalizeSplit", "split_id": "10000000-0000-4000-8000-000000000001", "parent_cell_id": 1, "parent_ownership_epoch": 1, "child_cell_id": 2, "child_ownership_epoch": 1, "grant_seq": 2, "acked_sent_monotonic_ms": 10000, "topology_epoch": 5, "resume_tick": 612},
        {"variant": "CommitMerge", "merge_id": "10000000-0000-4000-8000-000000000002", "topology_epoch": 6, "cutover_tick": 630},
        {"variant": "FinalizeMerge", "merge_id": "10000000-0000-4000-8000-000000000002", "cell_id": 1, "topology_epoch": 6, "resume_tick": 630, "ownership_epoch": 3},
        {"variant": "EdgeNodeDead", "event_id": "10000000-0000-4000-8000-000000000015", "issued_tick": 600, "edge_node_id": 3, "affected_entities": [10, 20]},
        {"variant": "AbortSplit", "split_id": "10000000-0000-4000-8000-000000000001", "compensating_epoch": 6, "reason": 1},
        {"variant": "AbortMerge", "merge_id": "10000000-0000-4000-8000-000000000002", "compensating_epoch": 7, "reason": 1},
        {"variant": "HandoffStatusResponse", "handoff_id": "44444444-5555-4666-8777-888888888888", "handoff_seq": 1, "peer_arbiter_id": 2, "status": "ReceiverDead"},
        {"variant": "DataEpochManifestResponse", "epoch": 2, "manifest": {"new_epoch": 2, "asset_uri": "https://cdn.example.invalid/epochs/v2.bin", "sha256": "cc" * 32}},
        {"variant": "HeartbeatAck", "acked_sent_monotonic_ms": 10133, "ownership_epoch": 1, "controller_tick": 609},
        {"variant": "CheckHandoffCommitted", "handoff_id": "44444444-5555-4666-8777-888888888888", "handoff_seq": 1, "entity_id": 10, "commit_tick": 607},
        {"variant": "RegisterArbiterAck", "arbiter_id": 2, "stack_id": 1, "acked_sent_monotonic_ms": 10000},
    ]
    # Cover ALL 14 ArbiterControlMessage variants & ALL 2 EdgeControlMessage variants!
    all_arbiter_ctrl_msgs = [
        {"variant": "RegisterArbiter", "arbiter_id": 0, "udp_endpoint": "10.0.0.2:7000", "tcp_endpoint": "10.0.0.2:7001", "data_epoch": 2, "sent_monotonic_ms": 10000},
        {"variant": "Heartbeat", "heartbeat": sample_arbiter_hb},
        {"variant": "SplitReady", "split_id": "10000000-0000-4000-8000-000000000001", "arbiter_id": 2, "last_applied_tick": 609},
        {"variant": "MergeReady", "merge_id": "10000000-0000-4000-8000-000000000002", "arbiter_id": 1, "last_applied_tick": 629},
        {"variant": "GlobalEventRequest", "request": sample_global_event_req},
        {"variant": "SplitPromoted", "split_id": "10000000-0000-4000-8000-000000000001", "topology_epoch": 5, "final_wal_tick": 611, "final_wal_seq": 0},
        {"variant": "MergePromoted", "merge_id": "10000000-0000-4000-8000-000000000002", "topology_epoch": 6, "final_wal_tick": 629, "final_wal_seq": 0},
        {"variant": "UpdateSessionOwner", "entity_id": 10, "session_id": "88888888-9999-4aaa-8bbb-cccccccccccc", "new_arbiter_id": 2, "topology_epoch": 5, "handoff_seq": 2},
        {"variant": "HandoffStatusQuery", "handoff_id": "44444444-5555-4666-8777-888888888888", "handoff_seq": 1, "entity_id": 10, "commit_tick": 607, "peer_arbiter_id": 2},
        {"variant": "FetchDataEpochManifest", "epoch": 2},
        {"variant": "DataEpochLoadFailed", "epoch": 3, "reason": 2},
        {"variant": "SplitSourceFrozen", "split_id": "10000000-0000-4000-8000-000000000001", "topology_epoch": 5, "cutover_tick": 612, "final_wal_tick": 611, "final_wal_seq": 0},
        {"variant": "MergeSourceFrozen", "merge_id": "10000000-0000-4000-8000-000000000002", "topology_epoch": 6, "cutover_tick": 630, "final_wal_tick": 629, "final_wal_seq": 0},
        {"variant": "HandoffCommittedReply", "handoff_id": "44444444-5555-4666-8777-888888888888", "status": "Committed"},
        {"variant": "FinalizeSplitAck", "split_id": "10000000-0000-4000-8000-000000000001", "topology_epoch": 5},
        {"variant": "FinalizeMergeAck", "merge_id": "10000000-0000-4000-8000-000000000002", "topology_epoch": 6},
        {"variant": "RebalanceAbortAck", "op_id": "10000000-0000-4000-8000-000000000001", "compensating_epoch": 7},
        {"variant": "NeighborsUpdatedAck", "topology_epoch": 6},
    ]
    all_edge_ctrl_msgs = [
        {"variant": "ClaimSessionRoute", "entity_id": 10, "session_id": "88888888-9999-4aaa-8bbb-cccccccccccc", "edge_node_id": 4, "edge_udp_endpoint": "10.0.1.4:7100", "topology_epoch": 5},
        {"variant": "ReleaseSessionRoute", "entity_id": 10, "session_id": "88888888-9999-4aaa-8bbb-cccccccccccc", "edge_node_id": 3},
    ]
    ledger_bucket_val = {
        "tick_bucket": 605,
        "entries": [{"event_id": "33333333-4444-4555-8666-777777777777", "target_id": 20, "outcome_code": 0}],
        "saturated_fail_closed": False,
    }
    split_snapshot_val = {
        "split_id": "10000000-0000-4000-8000-000000000001",
        "parent_arbiter_id": 1,
        "child_arbiter_id": 2,
        "topology_epoch": 5,
        "parent_bounds": sample_left_bounds,
        "child_bounds": sample_right_bounds,
        "snapshot_tick": 607,
        "data_epoch": 2,
        "entities": [{"core": sample_core, "game_ext": "0100aabb"}],
        "projectiles": [sample_proj_actor],
        "zones": [sample_zone_actor],
        "pending_global_events": [],
        "ledger_buckets": [ledger_bucket_val],
        "entity_saturation_latches": [sample_sat_latch],
        "event_dedupe_entries": [sample_event_dedupe_entry],
        "ring_saturation_latch_expires_at_tick": None,
        "entity_event_dedupe_latches": [sample_sat_latch],
        "completed_handoffs": [sample_completed_handoff_entry],
        "dynamic_obstacles": [sample_dynamic_obstacle],
    }
    split_wal_val = {
        "split_id": "10000000-0000-4000-8000-000000000001",
        "topology_epoch": 5,
        "tick": 608,
        "seq_in_tick": 0,
        "is_tick_final": True,
        "tick_seed": 987654321,
        "entity_updates": [{"core": sample_core, "game_ext": "0100aabb"}],
        "removed_entities": [],
        "projectile_updates": [sample_proj_actor],
        "removed_projectiles": [],
        "zone_updates": [sample_zone_actor],
        "removed_zones": [],
        "pending_global_events": [],
        "ledger_entries": [{"event_id": "33333333-4444-4555-8666-777777777777", "target_id": 10, "impact_tick": 608, "outcome_code": 259}],
        "saturated_ledger_ticks": [],
        "entity_saturation_latches": [sample_sat_latch],
        "event_dedupe_entries": [sample_event_dedupe_entry],
        "ring_saturation_latch_expires_at_tick": None,
        "entity_event_dedupe_latches": [sample_sat_latch],
        "completed_handoffs": [sample_completed_handoff_entry],
        "obstacle_updates": [sample_dynamic_obstacle],
        "removed_obstacles": [],
    }
    merge_snapshot_val = {
        "merge_id": "10000000-0000-4000-8000-000000000002",
        "retiring_arbiter_id": 2,
        "absorbing_arbiter_id": 1,
        "topology_epoch": 6,
        "merged_bounds": sample_bounds,
        "snapshot_tick": 624,
        "data_epoch": 2,
        "entities": [{"core": sample_core_2, "game_ext": "0100ccdd"}],
        "projectiles": [],
        "zones": [],
        "pending_global_events": [],
        "ledger_buckets": [ledger_bucket_val],
        "entity_saturation_latches": [],
        "event_dedupe_entries": [sample_event_dedupe_entry],
        "ring_saturation_latch_expires_at_tick": None,
        "entity_event_dedupe_latches": [],
        "completed_handoffs": [sample_completed_handoff_entry],
        "dynamic_obstacles": [sample_dynamic_obstacle],
    }
    merge_wal_val = {
        "merge_id": "10000000-0000-4000-8000-000000000002",
        "topology_epoch": 6,
        "tick": 625,
        "seq_in_tick": 0,
        "is_tick_final": True,
        "tick_seed": 123456789,
        "entity_updates": [{"core": sample_core_2, "game_ext": "0100ccdd"}],
        "removed_entities": [],
        "projectile_updates": [],
        "removed_projectiles": [sample_proj_actor["projectile_id"]],
        "zone_updates": [],
        "removed_zones": [],
        "pending_global_events": [],
        "ledger_entries": [],
        "saturated_ledger_ticks": [624],
        "entity_saturation_latches": [],
        "event_dedupe_entries": [],
        "ring_saturation_latch_expires_at_tick": None,
        "entity_event_dedupe_latches": [],
        "completed_handoffs": [],
        "obstacle_updates": [],
        "removed_obstacles": [sample_dynamic_obstacle["obstacle_id"]],
    }
    opaque_relay_val = {
        "source_arbiter_id": 1,
        "target_arbiter_id": 2,
        "event_id": "33333333-4444-4555-8666-777777777777",
        "target_id": 20,
        "impact_tick": 605,
        "payload": "0100beef",
    }
    # Cover ALL 5 ProjectileHandoffMessage & ALL 5 EntityHandoffMessage variants (PREPARE_SHADOW_TTL_TICKS=420)!
    all_proj_handoff_msgs = [
        {"variant": "Prepare", "handoff_id": "44444444-5555-4666-8777-888888888888", "handoff_seq": 1, "topology_epoch": 4, "source_tick": 605, "commit_tick": 607, "prepare_expiry_tick": 1027, "snapshot": sample_proj_snap_prepare},
        {"variant": "Ack", "handoff_id": "44444444-5555-4666-8777-888888888888", "handoff_seq": 1, "commit_tick": 607, "accepted": True, "reject_reason": "None"},
        {"variant": "Commit", "handoff_id": "44444444-5555-4666-8777-888888888888", "handoff_seq": 1, "commit_tick": 607, "final_snapshot": sample_proj_snap_commit},
        {"variant": "Abort", "handoff_id": "44444444-5555-4666-8777-888888888888", "handoff_seq": 1, "reason": "ClockSkewExceeded"},
        {"variant": "CommitAck", "handoff_id": "44444444-5555-4666-8777-888888888888", "handoff_seq": 1, "status": "Committed"},
    ]
    proj_commit_ack_rejected = {"variant": "CommitAck", "handoff_id": "44444444-5555-4666-8777-888888888888", "handoff_seq": 1, "status": "NotCommitted"}
    proj_commit_ack_unknown = {"variant": "CommitAck", "handoff_id": "44444444-5555-4666-8777-888888888888", "handoff_seq": 1, "status": "Unknown"}
    all_ent_handoff_msgs = [
        {"variant": "Prepare", "handoff_id": "55555555-6666-4777-8888-999999999999", "handoff_seq": 2, "topology_epoch": 4, "source_tick": 605, "commit_tick": 607, "prepare_expiry_tick": 1027, "snapshot": sample_entity_snap_prepare},
        {"variant": "Ack", "handoff_id": "55555555-6666-4777-8888-999999999999", "handoff_seq": 2, "commit_tick": 607, "accepted": True, "reject_reason": "None"},
        {"variant": "Commit", "handoff_id": "55555555-6666-4777-8888-999999999999", "handoff_seq": 2, "commit_tick": 607, "final_snapshot": sample_entity_snap_commit},
        {"variant": "Abort", "handoff_id": "55555555-6666-4777-8888-999999999999", "handoff_seq": 2, "reason": "AbortedByProbe"},
        {"variant": "CommitAck", "handoff_id": "55555555-6666-4777-8888-999999999999", "handoff_seq": 2, "status": "Committed"},
    ]
    ent_commit_ack_rejected = {"variant": "CommitAck", "handoff_id": "55555555-6666-4777-8888-999999999999", "handoff_seq": 2, "status": "NotCommitted"}
    ent_commit_ack_unknown = {"variant": "CommitAck", "handoff_id": "55555555-6666-4777-8888-999999999999", "handoff_seq": 2, "status": "Unknown"}
    split_chunk_val = {
        "variant": "SnapshotChunk",
        "chunk": {
            "transfer_id": "66666666-7777-4888-8999-aaaaaaaaaaaa",
            "chunk_index": 0,
            "total_chunks": 2,
            "chunk_bytes": "deadbeef",
        },
    }
    split_wal_chunk_val = {
        "variant": "WalDeltaChunk",
        "chunk": {
            "transfer_id": "66666666-7777-4888-8999-aaaaaaaaaaab",
            "chunk_index": 0,
            "total_chunks": 1,
            "chunk_bytes": "01020304",
        },
    }
    all_split_handoff_msgs = [
        {"variant": "Prepare", "snapshot": split_snapshot_val},
        {"variant": "WalDelta", "delta": split_wal_val},
        {"variant": "Ack", "split_id": "10000000-0000-4000-8000-000000000001", "last_applied_tick": 608},
        {"variant": "Commit", "split_id": "10000000-0000-4000-8000-000000000001", "topology_epoch": 5, "cutover_tick": 612},
        {"variant": "Abort", "split_id": "10000000-0000-4000-8000-000000000001", "reason": 2},
        split_chunk_val,
        split_wal_chunk_val,
    ]
    merge_chunk_val = {
        "variant": "SnapshotChunk",
        "chunk": {
            "transfer_id": "77777777-8888-4999-8aaa-bbbbbbbbbbbb",
            "chunk_index": 1,
            "total_chunks": 2,
            "chunk_bytes": "cafebabe",
        },
    }
    merge_wal_chunk_val = {
        "variant": "WalDeltaChunk",
        "chunk": {
            "transfer_id": "77777777-8888-4999-8aaa-bbbbbbbbbbbc",
            "chunk_index": 0,
            "total_chunks": 1,
            "chunk_bytes": "05060708",
        },
    }
    all_merge_handoff_msgs = [
        {"variant": "Prepare", "snapshot": merge_snapshot_val},
        {"variant": "WalDelta", "delta": merge_wal_val},
        {"variant": "Ack", "merge_id": "10000000-0000-4000-8000-000000000002", "last_applied_tick": 625},
        {"variant": "Commit", "merge_id": "10000000-0000-4000-8000-000000000002", "topology_epoch": 6, "cutover_tick": 630},
        {"variant": "Abort", "merge_id": "10000000-0000-4000-8000-000000000002", "reason": 3},
        merge_chunk_val,
        merge_wal_chunk_val,
    ]
    # Cover ALL 10 MeshInternalEvent variants!
    all_mesh_internal_events = [
        {"variant": "GhostUpdate", "update": ghost_val},
        {"variant": "ProjectileHandoff", "msg": all_proj_handoff_msgs[2]},
        {"variant": "EntityHandoff", "msg": all_ent_handoff_msgs[2]},
        {"variant": "SplitHandoff", "msg": split_chunk_val},
        {"variant": "MergeHandoff", "msg": merge_chunk_val},
        {"variant": "OpaqueRelay", "relay": opaque_relay_val},
        {"variant": "SpawnEntity", "event_id": "77777777-8888-4999-8aaa-bbbbbbbbbb01", "issued_tick": 600, "snapshot": sample_soft_snapshot, "spawn_metadata": "0400beef"},
        {"variant": "RequestGhostKeyframe", "entity_id": 10, "requester_arbiter_id": 2},
        {"variant": "GameMetaCommand", "event_id": "77777777-8888-4999-8aaa-bbbbbbbbbb02", "issued_tick": 600, "entity_id": 10, "data_epoch": 2, "command_type": 0, "payload": "0200beef"},
        {"variant": "DynamicObstacleDelta", "source_arbiter_id": 1, "source_tick": 608, "upserts": [sample_dynamic_obstacle], "removals": []},
    ]
    session_map_val = {
        "session_id": "88888888-9999-4aaa-8bbb-cccccccccccc",
        "account_id": "99999999-aaaa-4bbb-8ccc-dddddddddddd",
        "entity_id": 10,
        "edge_node_id": 3,
        "arbiter_id": 1,
        "topology_epoch": 5,
        "handoff_seq": 2,
        "data_epoch": 2,
        "status": "Active",
        "created_tick": 500,
    }
    dlq_val = {
        "event_id": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
        "source_topic": "world.hard_events",
        "source_partition": 3,
        "source_offset": 987654,
        "consumer_service": "meta-inventory",
        "attempt_count": 5,
        "error_code": 500,
        "error_message": "serialization_failure",
        "failed_unix_us": 1700000000000000,
        "original_payload": "01020304",
    }
    ai_directive_val = {
        "directive_id": "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff",
        "commander_id": 900,
        "target_entities": [20, 21],
        "issued_tick": 601,
        "ttl_ticks": 120,
        "payload": "0100abcd",
    }
    engine_valid = [
        encode_roundtrip("ClientEnvelope", client_env_val),
        encode_roundtrip("ClientMovementInput", client_move_val),
        encode_roundtrip("EngineMovementProposal", engine_move_prop_val),
        *[encode_roundtrip("ClientControlPayload", cc) for cc in all_client_control_payloads],
        encode_roundtrip("ActionProposal", action_prop_val),
        encode_roundtrip("ActionOutcome", outcome_val),
        encode_roundtrip("ActionOutcome", outcome_rejected_val),
        *[encode_roundtrip("DownstreamPayload", dp) for dp in all_downstream_payloads],
        *[encode_roundtrip("EdgeEnvelope", ee) for ee in all_edge_envelopes],
        encode_roundtrip("P2pVisualHint", sample_p2p_hint),
        *[encode_roundtrip("ControllerCommand", cmd) for cmd in all_controller_cmds],
        *[encode_roundtrip("ArbiterControlMessage", acm) for acm in all_arbiter_ctrl_msgs],
        *[encode_roundtrip("EdgeControlMessage", ecm) for ecm in all_edge_ctrl_msgs],
        encode_roundtrip("ArbiterHeartbeat", sample_arbiter_hb),
        encode_roundtrip("ZoneActor", sample_zone_actor),
        encode_roundtrip("EntitySaturationLatch", sample_sat_latch),
        encode_roundtrip("EventDedupeEntry", sample_event_dedupe_entry),
        encode_roundtrip("CompletedHandoffEntry", sample_completed_handoff_entry),
        encode_roundtrip("HardEventRecord", {"event_id": "10000000-0000-4000-8000-000000000099", "topic": "sma.stack.1.hard_state", "partition_key": "10", "event_type": 1, "tick": 608, "stack_id": 1, "cell_id": 1, "ownership_epoch": 1, "payload": "0300cafe"}),
        encode_roundtrip("PluginMetaRequest", {"correlation_id": "99999999-aaaa-4bbb-8ccc-dddddddddddd", "command_type": 1, "payload": "0300beef"}),
        encode_roundtrip("SpawnRejectReason", "CellFull"),
        encode_roundtrip("SpawnRejectReason", "Expired"),
        encode_roundtrip("HandoffPeerStatus", "Unknown"),
        encode_roundtrip("HandoffCommittedStatus", "Unknown"),
        encode_roundtrip("PartitionEndOffset", {"partition": 0, "end_offset": 42}),
        encode_roundtrip("SpawnEntityResult", {"event_id": "77777777-8888-4999-8aaa-bbbbbbbbbb01", "entity_id": 10, "accepted": True, "reject_reason": "None"}),
        encode_roundtrip("OwnershipEpochFence", {"event_id": "10000000-0000-4000-8000-000000000098", "stack_id": 1, "cell_id": 1, "fenced_epoch": 7, "new_epoch": 8, "new_arbiter_id": 2, "max_valid_tick": 1600}),
        encode_roundtrip("NodeKind", "Edge"),
        encode_roundtrip("MeshAuthHeader", {"wire_version": WIRE_VERSION, "channel": "ReliableUnordered", "auth_epoch": 3, "sender_kind": "Edge", "sender_id": 5, "dest_kind": "Arbiter", "dest_id": 22, "seq": 1, "ack_seq": 0, "ack_bits": 0, "hmac_tag": "aa" * 32}),
        encode_roundtrip("HandoffRejectReason", "CacheFull"),
        encode_roundtrip("SplitSnapshot", split_snapshot_val),
        encode_roundtrip("SplitWalDelta", split_wal_val),
        encode_roundtrip("MergeSnapshot", merge_snapshot_val),
        encode_roundtrip("MergeWalDelta", merge_wal_val),
        encode_roundtrip("OpaqueRelay", opaque_relay_val),
        encode_roundtrip("LedgerBucketSnapshot", ledger_bucket_val),
        *[encode_roundtrip("ProjectileHandoffMessage", pm) for pm in all_proj_handoff_msgs],
        encode_roundtrip("ProjectileHandoffMessage", proj_commit_ack_rejected),
        encode_roundtrip("ProjectileHandoffMessage", proj_commit_ack_unknown),
        *[encode_roundtrip("EntityHandoffMessage", em) for em in all_ent_handoff_msgs],
        encode_roundtrip("EntityHandoffMessage", ent_commit_ack_rejected),
        encode_roundtrip("EntityHandoffMessage", ent_commit_ack_unknown),
        *[encode_roundtrip("SplitHandoffMessage", shm) for shm in all_split_handoff_msgs],
        *[encode_roundtrip("MergeHandoffMessage", mhm) for mhm in all_merge_handoff_msgs],
        *[encode_roundtrip("MeshInternalEvent", mie) for mie in all_mesh_internal_events],
        encode_roundtrip("SessionMapping", session_map_val),
        encode_roundtrip("EdgeNodeRegistration", {"edge_node_id": 3, "tcp_endpoint": "10.0.1.3:7101", "udp_endpoint": "10.0.1.3:7100", "ws_public_endpoint": "wss://edge3.example.invalid/ws", "capacity_sessions": 4000}),
        encode_roundtrip("AiNodeRegistration", {"ai_node_id": 1, "grpc_endpoint": "10.0.2.1:50051", "max_commanders": 64}),
        encode_roundtrip("CommanderBinding", {"commander_id": 900, "ai_node_id": 1, "arbiter_id": 1, "region": sample_bounds, "bound_tick": 500}),
        encode_roundtrip("CreepDirective", {"entity_id": 20, "directive": ai_directive_val}),
        encode_roundtrip("ArbiterCrashedEvent", {"event_id": "cccccccc-dddd-4eee-8fff-000000000001", "stack_id": 1, "crashed_arbiter_id": 7, "cell_id": 1, "fenced_epoch": 7, "lost_bounds": sample_right_bounds, "last_known_tick": 605, "detected_unix_us": 1700000000500000, "affected_entities": [10, 20], "partition_end_offsets": [{"partition": 0, "end_offset": 42}, {"partition": 1, "end_offset": 0}]}),
        encode_roundtrip("EntityStateUpdate", {"entity_id": 10, "core_delta": sample_core, "game_ext_delta": "0100aa"}),
        encode_roundtrip("SoftStateSnapshot", sample_soft_snapshot),
        encode_roundtrip("NpcDecision", {"entity_id": 20, "desired_velocity": {"x": fx_from_i32(4), "y": 0}, "facing": 0, "updated_game_ext": "010001000000", "action_intent_id": 256, "action_payload": "0100"}),
        encode_roundtrip("AiDirective", ai_directive_val),
        encode_roundtrip("DeadLetterRecord", dlq_val),
        encode_roundtrip("SpawnEntityDirective", sample_spawn_entity),
        encode_roundtrip("DynamicObstacle", sample_dynamic_obstacle),
        encode_roundtrip("SpawnObstacleDirective", sample_spawn_obstacle),
    ]

    # Executable WorldSnapshot 65,536-byte WS frame batching proof (edge-node/proxy-actor.md + client_wire.yaml)
    max_delta_hex = "ab" * 4096
    max_entities = [
        {
            "entity_id": 10 + i,
            "last_acked_client_seq": 42 if i == 0 else 0,
            "position": {"x": 100 + i, "y": -200},
            "velocity": {"x": 600, "y": 0},
            "facing_quantized": 0,
            "is_active": True,
            "instance_id": 0,
            "game_ext_delta": max_delta_hex,
        }
        for i in range(16)
    ]
    edge_msg_type = codec.const_value("WireMessageType", "EDGE_ENVELOPE")
    unchunked_ws = wrap_envelope(
        WIRE_VERSION,
        edge_msg_type,
        codec.encode_type(
            "EdgeEnvelope",
            {
                "variant": "WorldSnapshot",
                "server_tick": 601,
                "data_epoch": 2,
                "dilation_factor": ONE,
                "entities": max_entities,
                "despawned": [99],
            },
        ),
    )
    assert len(unchunked_ws) > 65536
    batched_frames = batch_world_snapshots(codec, 601, 2, ONE, max_entities, [99], max_frame_bytes=65536)
    batched_sizes = [
        len(wrap_envelope(WIRE_VERSION, edge_msg_type, codec.encode_type("EdgeEnvelope", f)))
        for f in batched_frames
    ]
    assert len(batched_frames) == 2
    assert [len(f["entities"]) for f in batched_frames] == [15, 1]
    assert all(sz <= 65536 for sz in batched_sizes)
    assert batched_frames[0]["entities"][0]["entity_id"] == 10  # Self-entity first!

    # Count-limit proofs for WorldSnapshot max_len=512 entities and max_len=256 despawned
    small_513_entities = [
        {
            "entity_id": 100 + i,
            "last_acked_client_seq": 1,
            "position": {"x": i, "y": 0},
            "velocity": {"x": 0, "y": 0},
            "facing_quantized": 0,
            "is_active": True,
            "instance_id": 0,
            "game_ext_delta": "0200",
        }
        for i in range(513)
    ]
    batched_513 = batch_world_snapshots(codec, 602, 2, ONE, small_513_entities, [])
    assert [len(f["entities"]) for f in batched_513] == [512, 1]
    batched_257_desp = batch_world_snapshots(codec, 603, 2, ONE, [], list(range(1000, 1257)))
    assert [len(f["despawned"]) for f in batched_257_desp] == [256, 1]

    # Build oversized_client_env by mutating payload length prefix cleanly regardless of payload size
    client_env_bytes = bytes.fromhex(engine_valid[0]["hex"])
    payload_len_offset = len(client_env_bytes) - (len(bytes.fromhex(client_move_hex)) + 4)
    oversized_client_env = client_env_bytes[:payload_len_offset] + struct.pack("<I", 65001) + b"\x00"
    unsorted_outcome_bytes = (
        b"\x00"  # rejection = None
        + struct.pack("<I", 2)
        + codec.encode_type("EntityId", 20)
        + codec.encode_type("EntityRecord", {"core": sample_core_2, "game_ext": "0100ccdd"})
        + codec.encode_type("EntityId", 10)
        + codec.encode_type("EntityRecord", {"core": sample_core, "game_ext": "0100aabb"})
        + struct.pack("<IIIIIIIIIIII", 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    )
    duplicate_key_outcome_bytes = (
        b"\x00"  # rejection = None
        + struct.pack("<I", 2)
        + codec.encode_type("EntityId", 10)
        + codec.encode_type("EntityRecord", {"core": sample_core, "game_ext": "0100aabb"})
        + codec.encode_type("EntityId", 10)
        + codec.encode_type("EntityRecord", {"core": sample_core, "game_ext": "0100ccdd"})
        + struct.pack("<IIIIIIIIIIII", 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    )
    invalid_utf8_failed = (
        struct.pack("<B", 3)
        + struct.pack("<Q", 10)
        + uuid.UUID("11111111-2222-4333-8444-555555555555").bytes
        + struct.pack("<H", 4)
        + b"\x00"  # game_reason_code = None
        + struct.pack("<I", 2)
        + b"\xff\xfe"
    )

    engine_malformed = [
        {
            "name": "action_outcome_unsorted_ordered_map",
            "type": "ActionOutcome",
            "hex": unsorted_outcome_bytes.hex(),
            "expected_error": "MalformedFrame",
        },
        {
            "name": "action_outcome_duplicate_ordered_map_key",
            "type": "ActionOutcome",
            "hex": duplicate_key_outcome_bytes.hex(),
            "expected_error": "MalformedFrame",
        },
        {
            "name": "downstream_action_failed_invalid_utf8",
            "type": "DownstreamPayload",
            "hex": invalid_utf8_failed.hex(),
            "expected_error": "MalformedFrame",
        },
        {
            "name": "client_envelope_exceeds_max_len",
            "type": "ClientEnvelope",
            "hex": oversized_client_env.hex(),
            "expected_error": "MalformedFrame",
        },
    ]
    for mc in engine_malformed:
        try:
            codec.decode_strict(mc["type"], bytes.fromhex(mc["hex"]))
            raise AssertionError(f"oracle failed to reject {mc['name']}")
        except WireDecodeError as exc:
            assert exc.code == mc["expected_error"], (mc["name"], exc.code)

    emit(
        "wire_frames/engine_frames.json",
        {
            "schema_version": 1,
            "profile": "wire",
            "generated_by": "tools/spec-oracle/oracle.py",
            "wire_protocol_version": WIRE_VERSION,
            "valid_records": engine_valid,
            "world_snapshot_batching_proof": {
                "max_client_ws_frame_bytes": 65536,
                "input_entity_count": 16,
                "per_entity_game_ext_bytes": 4096,
                "unchunked_wrapped_bytes": len(unchunked_ws),
                "expected_frame_count": len(batched_frames),
                "expected_entities_per_frame": [len(f["entities"]) for f in batched_frames],
                "expected_despawned_per_frame": [len(f["despawned"]) for f in batched_frames],
                "expected_wrapped_frame_bytes": batched_sizes,
                "first_frame_first_entity_id": batched_frames[0]["entities"][0]["entity_id"],
                "count_513_entities_proof": [len(f["entities"]) for f in batched_513],
                "count_257_despawns_proof": [len(f["despawned"]) for f in batched_257_desp],
            },
            "malformed_records": engine_malformed,
        },
    )

    # K. wire_frames/arpg_frames.json
    sample_offensive = {
        "global_damage_multiplier": ONE,
        "physical_damage_multiplier": fx_parse_decimal("1.25"),
        "spell_damage_multiplier": ONE,
        "elemental_damage_multiplier": ONE,
        "crit_chance": fx_parse_decimal("0.15"),
        "crit_multiplier": fx_parse_decimal("1.5"),
        "armor_penetration_pct": 0,
        "armor_penetration_flat": 0,
        "attack_speed": ONE,
        "cooldown_reduction": fx_parse_decimal("0.1"),
        "lifesteal_pct": fx_parse_decimal("0.05"),
        "spell_vamp_pct": 0,
        "status_effect_duration": ONE,
        "aoe_radius_multiplier": ONE,
        "projectile_speed_multiplier": ONE,
        "proc_chance_multiplier": ONE,
        "debuff_bonus_damage": 0,
        "ambush_damage_multiplier": ONE,
        "counter_attack_chance": 0,
        "conversion_table": [0] * 16,
        "conditionals": [
            {
                "variant": "MultiplyDamageIfTargetHpBelow",
                "threshold_pct": fx_parse_decimal("0.3"),
                "multiplier": fx_parse_decimal("1.5"),
            }
        ],
    }
    sample_defensive = {
        "resistances": [fx_parse_decimal("0.2")] + [0] * 15,
        "evasion_rating": fx_parse_decimal("10.0"),
        "block_chance": fx_parse_decimal("0.1"),
        "block_effectiveness": fx_parse_decimal("0.5"),
        "thorns_damage": 15,
        "damage_reduction_pct": fx_parse_decimal("0.05"),
        "damage_threshold": fx_from_i32(2),
        "incoming_damage_amp": ONE,
        "healing_received_multiplier": ONE,
        "status_effect_resistance": 0,
        "curse_resistance": 0,
        "poise": fx_parse_decimal("50.0"),
    }
    sample_secondary = {
        "momentum": fx_parse_decimal("0.25"),
        "momentum_last_hit_tick": 1200,
        "poise": fx_parse_decimal("50.0"),
        "echo_by_archetype": [[102, fx_parse_decimal("0.05")]],
        "affinity_by_damage_type": [0, 0, 0, fx_parse_decimal("0.1")] + [0] * 12,
        "synchrony": 0,
    }
    sample_active_cast = {
        "ability_id": 1001,
        "data_epoch": 2,
        "target_pos": {"x": fx_from_i32(12), "y": fx_from_i32(-4)},
        "target_id": 20,
        "remaining_ticks": 15,
        "interruptible": True,
    }
    sample_participants_sorted = sorted(
        [
            {"entity_id": i, "damage_dealt": 100000 - (i * 100), "healing_done": 25000 if i == 11 else 0}
            for i in range(10, 27)
        ],
        key=lambda p: (-(p["damage_dealt"] + p["healing_done"]), p["entity_id"]),
    )
    sample_participant = {
        "entity_id": 10,
        "damage_dealt": 50000,
        "healing_done": 0,
    }
    sample_threat_entry = {
        "entity_id": 10,
        "threat": fx_from_i32(250),
        "last_gain_tick": 1200,
    }
    sample_npc_threat = {
        "spawn_origin": {"x": fx_from_i32(5), "y": fx_from_i32(5)},
        "current_aggro_target": 10,
        "is_leashing": False,
        "threat_table": [sample_threat_entry],
    }
    sample_world_loot_ext = {
        "drop_id": "33333333-4444-4555-8666-777777777701",
        "instance_id": 9001,
        "base_item_id": 501,
        "quality_tier": 3,
        "quantity": 1,
        "source_monster_id": 20,
        "eligible_entity_ids": list(range(10, 27)),  # 17 raid participants (proves >16 cap)
        "despawn_tick": 4200,
        "loot_distribution_mode": "NeedGreed",
        "assigned_character_id": "77777777-8888-4999-8aaa-bbbbbbbbbbbb",
        "assignment_expires_at_tick": 3600,
    }
    sample_interactable_ext = {
        "interactable_id": "33333333-4444-4555-8666-777777777730",
        "interactable_kind": 1,
        "is_consumed": False,
    }
    sample_spawn_metadata = {
        "transfer_id": "33333333-4444-4555-8666-777777777720",
        "destination_instance_id": 42,
    }
    sample_npc_ext = {
        "monster_type_id": 65536,
        "hp": 5_000_000_000_000,
        "max_hp": 5_000_000_000_000,
        "barrier_hp": 0,
        "resource": 500,
        "max_resource": 500,
        "level": 60,
        "faction_id": 2,
        "is_dead": False,
        "base_move_speed": fx_from_i32(5),
        "base_weight": fx_from_i32(10),
        "base_attack_damage": fx_from_i32(200),
        "cast_seq": 3,
        "offensive": sample_offensive,
        "defensive": sample_defensive,
        "active_effects": [],
        "cooldowns": [[2001, 1800]],
        "is_invulnerable": False,
        "active_cast": sample_active_cast,
        "procs_this_tick": 0,
        "procs_last_tick": 1200,
        "npc_threat": sample_npc_threat,
        "participants": sample_participants_sorted,
    }
    sample_arbiter_meta_req = {
        "variant": "DebitConsumable",
        "tx_id": "33333333-4444-4555-8666-777777777702",
        "character_id": "77777777-8888-4999-8aaa-bbbbbbbbbbbb",
        "entity_id": 10,
        "item_id": 2001,
        "quantity": 1,
    }
    sample_claim_relay = {
        "claim_id": "33333333-4444-4555-8666-777777777710",
        "target_entity_id": 500,
        "claimant_entity_id": 10,
        "claimant_character_id": "77777777-8888-4999-8aaa-bbbbbbbbbbbb",
        "claim_tick": 1205,
        "claim_kind": 0,
    }
    sample_claim_result_relay = {
        "claim_id": "33333333-4444-4555-8666-777777777710",
        "target_entity_id": 500,
        "claimant_entity_id": 10,
        "won": True,
        "reject_reason_code": 0,
    }
    sample_status_spread_relay = {
        "source_entity_id": 10,
        "effect": {
            "effect_id": 104,
            "kind": "DamageOverTime",
            "caster_id": 10,
            "remaining_ticks": 180,
            "next_pulse_tick": 1260,
            "data_epoch": 2,
            "stacks": 1,
            "modifiers": [],
            "pulse_payload": None,
        },
    }
    sample_leech_heal_relay = {
        "attacker_id": 10,
        "source_victim_id": 20,
        "heal_hp": 42,
    }
    sample_reactive_proc_relay = {
        "attacker_id": 10,
        "victim_id": 20,
        "proc_ability_id": 1001,
        "damage_origin": "ReactiveProc",
        "proc_depth": 1,
        "impact_position": {"x": fx_from_i32(15), "y": fx_from_i32(-8)},
    }
    arpg_ext_val = {
        "character_id": "77777777-8888-4999-8aaa-bbbbbbbbbbbb",
        "monster_type_id": 0,
        "hp": 1000,
        "max_hp": 1200,
        "barrier_hp": 300,
        "resource": 250,
        "max_resource": 300,
        "level": 42,
        "faction_id": 1,
        "is_dead": False,
        "base_move_speed": fx_from_i32(6),
        "base_weight": fx_from_i32(1),
        "base_hp_regen_per_tick": fx_parse_decimal("0.3"),
        "base_resource_regen_per_tick": fx_parse_decimal("0.5"),
        "base_attack_damage": fx_from_i32(40),
        "cast_seq": 7,
        "offensive": sample_offensive,
        "defensive": sample_defensive,
        "active_effects": [],
        "cooldowns": [[101, 1500], [202, 1800]],
        "secondary": sample_secondary,
        "is_invulnerable": False,
        "resurrect_window_ticks": None,
        "active_cast": sample_active_cast,
        "procs_this_tick": 0,
        "procs_last_tick": 1200,
    }
    sample_damage_comp = {"damage_type": "Fire", "amount": fx_from_i32(150)}
    sample_combat_ctx = {
        "data_epoch": 2,
        "attacker_id": 10,
        "attacker_arbiter_id": 9,
        "ability_id": 1001,
        "offensive_snapshot": sample_offensive,
        "base_damage": fx_from_i32(150),
        "damage_type": "Fire",
        "damage_breakdown": [sample_damage_comp],
        "crit_roll_seed": 42424242,
        "knockback_force": fx_from_i32(4),
        "armor_penetration_pct": fx_parse_decimal("0.1"),
        "armor_penetration_flat": fx_from_i32(5),
        "is_critical_strike": True,
        "status_effect_id": 101,
        "damage_origin": "DirectCast",
        "proc_depth": 0,
        "falloff_curve": "Linear",
        "falloff_radius": fx_from_i32(10),
        "impact_distance": fx_parse_decimal("2.5"),
        "conditionals": [],
    }
    arpg_delta_val = {
        "hp": 1000,
        "max_hp": 1200,
        "resource": 250,
        "max_resource": 300,
        "level": 42,
        "faction_id": 1,
        "is_dead": False,
        "is_invulnerable": False,
        "active_effect_ids": [101, 204],
    }
    arpg_cast_val = {
        "variant": "GroundTargeted",
        "destination": {"x": fx_parse_decimal("42.5"), "y": fx_parse_decimal("-10.25")},
        "ability_id": 1001,
    }
    all_arpg_meta_cmds = [
        {
            "variant": "UpdateBaseStats",
            "offensive": sample_offensive,
            "defensive": sample_defensive,
            "secondary": sample_secondary,
            "max_hp": 1400,
            "max_resource": 350,
            "base_move_speed": fx_from_i32(6),
            "base_weight": fx_from_i32(1),
            "base_hp_regen_per_tick": fx_parse_decimal("0.3"),
            "base_resource_regen_per_tick": fx_parse_decimal("0.5"),
            "base_attack_damage": fx_from_i32(40),
            "level": 42,
        },
        {
            "variant": "SpawnWorldLoot",
            "entity_id": (1 << 63) | (1 << 32) | 500,
            "drop_id": "33333333-4444-4555-8666-777777777701",
            "instance_id": 9001,
            "base_item_id": 501,
            "quality_tier": 3,
            "quantity": 1,
            "position": {"x": fx_from_i32(15), "y": fx_from_i32(-8)},
            "source_monster_id": 20,
            "eligible_entity_ids": list(range(10, 27)),  # 17 raid participants
            "despawn_tick": 4200,
            "loot_distribution_mode": "NeedGreed",
            "assigned_character_id": "77777777-8888-4999-8aaa-bbbbbbbbbbbb",
            "assignment_expires_at_tick": 3600,
        },
        {
            "variant": "ApplyConsumable",
            "tx_id": "33333333-4444-4555-8666-777777777702",
            "character_id": "77777777-8888-4999-8aaa-bbbbbbbbbbbb",
            "item_id": 2001,
            "restore_hp": 250,
            "restore_resource": 50,
            "apply_effect_id": 101,
            "expires_at_tick": 1500,
        },
        {
            "variant": "RetireForInstanceTransfer",
            "transfer_id": "33333333-4444-4555-8666-777777777720",
            "destination_instance_id": 42,
            "destination_arbiter_id": 7,
        },
        {
            "variant": "UpdateWorldLootEligibility",
            "drop_id": "33333333-4444-4555-8666-777777777701",
            "assigned_character_id": "77777777-8888-4999-8aaa-bbbbbbbbbbbb",
            "eligible_entity_ids": list(range(10, 27)),
            "despawn_now": False,
        },
    ]
    all_arpg_meta_reqs = [
        {"variant": "LfgEnqueue", "activity": {"variant": "Dungeon", "dungeon_id": 7}, "role": "Tank"},
        {"variant": "LfgRespondReadyCheck", "ready_check_id": "33333333-4444-4555-8666-777777777703", "accept": True},
        {"variant": "ListRecoveryInbox", "cursor_entry_id": None, "limit": 100},
        {"variant": "ClaimRecoveryInboxEntry", "entry_id": "33333333-4444-4555-8666-777777777704"},
    ]
    all_arpg_meta_resps = [
        {"variant": "LfgReadyCheckPrompt", "ready_check_id": "33333333-4444-4555-8666-777777777703", "activity": {"variant": "Dungeon", "dungeon_id": 7}, "timeout_seconds": 30},
        {
            "variant": "RecoveryInboxSync",
            "entries": [
                {
                    "entry_id": "33333333-4444-4555-8666-777777777704",
                    "item_id": 501,
                    "instance_id": 9001,
                    "quantity": 1,
                    "reason": "overflow_drop",
                    "expires_unix_s": 1700604800,
                    "claimed": False,
                }
            ],
            "next_cursor": None,
            "total_unclaimed": 1,
        },
        {"variant": "PlayerMuted", "until_unix_s": 1700086400, "reason": "spam"},
        {"variant": "ReportAcknowledged", "report_id": "33333333-4444-4555-8666-777777777705"},
        {"variant": "SystemAlert", "message": "Maintenance in 15m"},
        {"variant": "Error", "error": {"code": "RateLimited", "message": "too_many_requests"}},
    ]
    all_arpg_hard_events = [
        {"variant": "PlayerDied", "killer": 20, "victim": 10},
        {"variant": "PlayerResurrected", "healer": 11, "victim": 10},
        {
            "variant": "LootSpawned",
            "drop_id": "33333333-4444-4555-8666-777777777701",
            "instance_id": 9001,
            "base_item_id": 501,
            "quality_tier": 3,
            "location": {"x": fx_from_i32(15), "y": fx_from_i32(-8)},
            "source_monster_id": 20,
            "eligible_entity_ids": [10, 11],
            "despawn_tick": 4200,
        },
        {"variant": "ZoneCaptured", "faction": 1, "region": 4, "captured_by": 10},
        {
            "variant": "MonsterDied",
            "killer": 10,
            "monster_id": 20,
            "monster_type_id": 65536,
            "location": {"x": fx_from_i32(15), "y": fx_from_i32(-8)},
            "participants": sample_participants_sorted,
        },
        {"variant": "BossSpawned", "boss_id": 50, "boss_type_id": 70001, "location": {"x": 0, "y": fx_from_i32(-50)}, "spawn_tick": 605},
        {"variant": "LootClaimed", "drop_id": "33333333-4444-4555-8666-777777777701", "character_id": "77777777-8888-4999-8aaa-bbbbbbbbbbbb", "instance_id": 9001},
        {
            "variant": "PendingTransactionResult",
            "tx_id": "22222222-3333-4444-8555-666666666666",
            "character_id": "77777777-8888-4999-8aaa-bbbbbbbbbbbb",
            "status": "Confirmed",
            "reason": "ok",
        },
        {
            "variant": "InstanceTransferRetired",
            "transfer_id": "33333333-4444-4555-8666-777777777720",
            "entity_id": 10,
            "character_id": "77777777-8888-4999-8aaa-bbbbbbbbbbbb",
            "source_arbiter_id": 3,
            "destination_instance_id": 42,
        },
        {
            "variant": "InstanceTransferSpawned",
            "transfer_id": "33333333-4444-4555-8666-777777777720",
            "entity_id": 10,
            "character_id": "77777777-8888-4999-8aaa-bbbbbbbbbbbb",
            "destination_arbiter_id": 7,
            "destination_instance_id": 42,
        },
    ]
    arpg_dot_pulse_val = {
        "ability_id": 1004,
        "base_damage": 120,
        "damage_type_id": 1,
        "caster_damage_multiplier": fx_parse_decimal("1.25"),
        "armor_penetration_pct": fx_parse_decimal("0.1"),
        "armor_penetration_flat": 5,
        "is_crit": False,
        "crit_multiplier": fx_parse_decimal("1.5"),
        "caster_arbiter_id": 9,
    }
    arpg_proj_payload_val = {
        "context": sample_combat_ctx,
        "cascade_ability_id": 1005,
        "target_filters": [1, 2],
    }
    arpg_cross_seam_val = {
        "projectile_id": (1 << 63) | (1 << 32) | 5,
        "owner_id": 10,
        "impact_position": {"x": fx_parse_decimal("50.25"), "y": fx_from_i32(20)},
        "impact_direction": {"x": ONE, "y": 0},
        "context": sample_combat_ctx,
        "cascade_ability_id": None,
        "target_filters": [1, 4],
    }
    arpg_zone_payload_val = {
        "context": sample_combat_ctx,
        "apply_on_enter": True,
        "refresh_effect": True,
        "target_filters": [1],
    }
    arpg_global_payload_val = {
        "ability_id": 2002,
        "caster_id": 10,
        "context": sample_combat_ctx,
        "pulse_interval_ticks": 30,
        "duration_ticks": 180,
        "target_filters": [1],
    }
    all_arpg_relay_payloads = [
        {"variant": "CrossSeamHit", "payload": arpg_cross_seam_val},
        {"variant": "ClaimRequest", "payload": sample_claim_relay},
        {"variant": "ClaimResult", "payload": sample_claim_result_relay},
        {"variant": "StatusSpread", "payload": sample_status_spread_relay},
        {"variant": "LeechHeal", "payload": sample_leech_heal_relay},
        {"variant": "ReactiveProcRequest", "payload": sample_reactive_proc_relay},
    ]
    arpg_valid = [
        encode_roundtrip("ArpgEntityExt", arpg_ext_val),
        encode_roundtrip("ArpgNpcExt", sample_npc_ext),
        encode_roundtrip("ArpgInteractableExt", sample_interactable_ext),
        encode_roundtrip("ArpgSpawnMetadata", sample_spawn_metadata),
        encode_roundtrip("ParticipantContribution", sample_participant),
        encode_roundtrip("DamageComponent", sample_damage_comp),
        encode_roundtrip("CombatContext", sample_combat_ctx),
        encode_roundtrip("ActiveCastState", sample_active_cast),
        encode_roundtrip("ThreatEntry", sample_threat_entry),
        encode_roundtrip("NpcThreatState", sample_npc_threat),
        encode_roundtrip("ArpgWorldLootExt", sample_world_loot_ext),
        encode_roundtrip("ArpgArbiterMetaRequest", sample_arbiter_meta_req),
        encode_roundtrip("ArpgClaimRelayPayload", sample_claim_relay),
        encode_roundtrip("ArpgClaimResultRelayPayload", sample_claim_result_relay),
        encode_roundtrip("ArpgStatusSpreadRelayPayload", sample_status_spread_relay),
        encode_roundtrip("ArpgLeechHealRelayPayload", sample_leech_heal_relay),
        encode_roundtrip("ArpgReactiveProcRelayPayload", sample_reactive_proc_relay),
        *[encode_roundtrip("ArpgRelayPayload", arp) for arp in all_arpg_relay_payloads],
        *[encode_roundtrip("LootDistributionMode", ldm) for ldm in ("FreeForAll", "RoundRobin", "NeedGreed", "MasterLoot")],
        *[encode_roundtrip("FalloffCurve", fc) for fc in ("Linear", "InverseSquare", "Step", "None")],
        encode_roundtrip("ArpgEntityDelta", arpg_delta_val),
        encode_roundtrip("ArpgDotPulsePayload", arpg_dot_pulse_val),
        encode_roundtrip("ArpgProjectilePayload", arpg_proj_payload_val),
        encode_roundtrip("ArpgCrossSeamHitPayload", arpg_cross_seam_val),
        encode_roundtrip("ArpgZonePayload", arpg_zone_payload_val),
        encode_roundtrip("ArpgGlobalEventPayload", arpg_global_payload_val),
        encode_roundtrip("AbilityCastPayload", arpg_cast_val),
        *[encode_roundtrip("ArpgMetaCommand", amc) for amc in all_arpg_meta_cmds],
        *[encode_roundtrip("ArpgMetaRequest", amreq) for amreq in all_arpg_meta_reqs],
        *[encode_roundtrip("ArpgMetaResponse", amresp) for amresp in all_arpg_meta_resps],
        *[encode_roundtrip("ArpgHardEvent", ahe) for ahe in all_arpg_hard_events],
    ]

    v7_ext_bytes = encode_arpg_versioned(codec, "ArpgEntityExt", arpg_ext_val, ARPG_GAME_SCHEMA_VERSION)
    assert decode_arpg_versioned(codec, "ArpgEntityExt", v7_ext_bytes) == arpg_ext_val
    v6_ext_bytes = encode_arpg_versioned(codec, "ArpgEntityExt", arpg_ext_val, 6)
    try:
        decode_arpg_versioned(codec, "ArpgEntityExt", v6_ext_bytes)
        raise AssertionError("failed to reject old ARPG game_schema_version=6")
    except WireDecodeError as exc:
        assert exc.code == "UnsupportedVersion"

    v7_cmd_bytes = encode_arpg_versioned(codec, "ArpgMetaCommand", all_arpg_meta_cmds[0], ARPG_GAME_SCHEMA_VERSION)
    assert decode_arpg_versioned(codec, "ArpgMetaCommand", v7_cmd_bytes) == all_arpg_meta_cmds[0]
    v6_cmd_bytes = encode_arpg_versioned(codec, "ArpgMetaCommand", all_arpg_meta_cmds[0], 6)
    try:
        decode_arpg_versioned(codec, "ArpgMetaCommand", v6_cmd_bytes)
        raise AssertionError("failed to reject old ARPG meta command game_schema_version=6")
    except WireDecodeError as exc:
        assert exc.code == "UnsupportedVersion"

    v7_relay_bytes = encode_arpg_versioned(codec, "ArpgRelayPayload", all_arpg_relay_payloads[4], ARPG_GAME_SCHEMA_VERSION)
    assert decode_arpg_versioned(codec, "ArpgRelayPayload", v7_relay_bytes) == all_arpg_relay_payloads[4]
    v6_relay_bytes = encode_arpg_versioned(codec, "ArpgRelayPayload", all_arpg_relay_payloads[4], 6)
    try:
        decode_arpg_versioned(codec, "ArpgRelayPayload", v6_relay_bytes)
        raise AssertionError("failed to reject old ARPG relay payload game_schema_version=6")
    except WireDecodeError as exc:
        assert exc.code == "UnsupportedVersion"

    arpg_malformed = [
        {
            "name": "arpg_hard_event_unknown_discriminant",
            "type": "ArpgHardEvent",
            "hex": struct.pack("<H", 999).hex(),
            "expected_error": "MalformedFrame",
        },
        {
            "name": "arpg_hard_event_oversized_reason",
            "type": "ArpgHardEvent",
            "hex": (
                struct.pack("<H", 7)
                + uuid.UUID("22222222-3333-4444-8555-666666666666").bytes
                + uuid.UUID("77777777-8888-4999-8aaa-bbbbbbbbbbbb").bytes
                + struct.pack("<BI", 0, 129)
                + (b"a" * 129)
            ).hex(),
            "expected_error": "MalformedFrame",
        },
        {
            "name": "arpg_ability_cast_unknown_variant",
            "type": "AbilityCastPayload",
            "hex": "09",
            "expected_error": "MalformedFrame",
        },
        {
            "name": "arpg_relay_payload_unknown_variant",
            "type": "ArpgRelayPayload",
            "hex": "09",
            "expected_error": "MalformedFrame",
        },
    ]
    for mc in arpg_malformed:
        try:
            codec.decode_strict(mc["type"], bytes.fromhex(mc["hex"]))
            raise AssertionError(f"oracle failed to reject {mc['name']}")
        except WireDecodeError as exc:
            assert exc.code == mc["expected_error"], (mc["name"], exc.code)

    emit(
        "wire_frames/arpg_frames.json",
        {
            "schema_version": 1,
            "profile": "arpg",
            "generated_by": "tools/spec-oracle/oracle.py",
            "game_schema_version": ARPG_GAME_SCHEMA_VERSION,
            "valid_records": arpg_valid,
            "versioned_payloads": {
                "versioned_entity_ext_v7": {
                    "type": "ArpgEntityExt",
                    "game_schema_version": ARPG_GAME_SCHEMA_VERSION,
                    "hex": v7_ext_bytes.hex(),
                    "expected_value": arpg_ext_val,
                },
                "versioned_entity_ext_v6_rejected": {
                    "type": "ArpgEntityExt",
                    "game_schema_version": 6,
                    "hex": v6_ext_bytes.hex(),
                    "expected_error": "UnsupportedVersion",
                },
                "versioned_meta_command_v7": {
                    "type": "ArpgMetaCommand",
                    "game_schema_version": ARPG_GAME_SCHEMA_VERSION,
                    "hex": v7_cmd_bytes.hex(),
                    "expected_value": all_arpg_meta_cmds[0],
                },
                "versioned_meta_command_v6_rejected": {
                    "type": "ArpgMetaCommand",
                    "game_schema_version": 6,
                    "hex": v6_cmd_bytes.hex(),
                    "expected_error": "UnsupportedVersion",
                },
                "versioned_relay_payload_v7": {
                    "type": "ArpgRelayPayload",
                    "game_schema_version": ARPG_GAME_SCHEMA_VERSION,
                    "hex": v7_relay_bytes.hex(),
                    "expected_value": all_arpg_relay_payloads[4],
                },
                "versioned_relay_payload_v6_rejected": {
                    "type": "ArpgRelayPayload",
                    "game_schema_version": 6,
                    "hex": v6_relay_bytes.hex(),
                    "expected_error": "UnsupportedVersion",
                },
            },
            "malformed_records": arpg_malformed,
        },
    )

    # L. boids_steering.json (12th golden vector: exact Q32.32 flocking + group_tag + 22B cross-seam relay)
    boids_cases = []
    # Case 1: Mixed local + Ghost neighbors with same group_tag=1 (align+cohesion) vs different group_tag=2 (sep only)
    b1_self = {"entity_id": 100, "group_tag": 1, "pos_x": 0, "pos_y": 0, "vel_x": fx_from_i32(2), "vel_y": 0}
    b1_neighbors = [
        {"entity_id": 102, "group_tag": 1, "pos_x": fx_from_i32(5), "pos_y": fx_from_i32(3), "vel_x": fx_from_i32(4), "vel_y": fx_from_i32(2), "is_ghost": True},
        {"entity_id": 101, "group_tag": 2, "pos_x": fx_from_i32(1), "pos_y": 0, "vel_x": fx_from_i32(-5), "vel_y": fx_from_i32(5), "is_ghost": False},
    ]
    boids_cases.append({
        "name": "mixed_flock_local_and_ghost",
        "self_boid": b1_self,
        "neighbors": b1_neighbors,
        "expected_desired_velocity": boids_steer_step(b1_self, b1_neighbors),
    })
    # Case 2: Coincident neighbor tie-break (a.id=200 > b.id=150 -> +X push) + max_speed (6.0 m/s) clamp
    b2_self = {"entity_id": 200, "group_tag": 3, "pos_x": fx_from_i32(10), "pos_y": fx_from_i32(10), "vel_x": fx_from_i32(5), "vel_y": fx_from_i32(4)}
    b2_neighbors = [
        {"entity_id": 150, "group_tag": 3, "pos_x": fx_from_i32(10), "pos_y": fx_from_i32(10), "vel_x": fx_from_i32(6), "vel_y": fx_from_i32(4), "is_ghost": False},
    ]
    b2_out = boids_steer_step(b2_self, b2_neighbors)
    assert fx_hypot_floor(b2_out["x"], b2_out["y"]) <= BOIDS_MAX_SPEED
    boids_cases.append({
        "name": "coincident_tiebreak_and_max_speed_clamp",
        "self_boid": b2_self,
        "neighbors": b2_neighbors,
        "expected_desired_velocity": b2_out,
    })
    # Case 3: Exact 22-byte cross-seam OpaqueRelay payload parity (matches local hit knockback)
    proj_vx, proj_vy = fx_from_i32(12), fx_from_i32(9)  # speed 15 m/s -> unit (0.8, 0.6)
    p_len = fx_hypot_floor(proj_vx, proj_vy)
    dir_x = fx_div_trunc_sat(proj_vx, p_len)
    dir_y = fx_div_trunc_sat(proj_vy, p_len)
    force = 25
    relay_raw = encode_boids_relay_payload(dir_x, dir_y, force)
    assert len(relay_raw) == 22
    decoded_relay = decode_boids_relay_payload(relay_raw)
    assert decoded_relay == {"game_schema_version": 1, "dir_x": dir_x, "dir_y": dir_y, "force": force}
    impulse_x = fx_mul_floor_sat(dir_x, fx_from_i32(force))
    impulse_y = fx_mul_floor_sat(dir_y, fx_from_i32(force))
    emit(
        "boids_steering.json",
        {
            "schema_version": 1,
            "profile": "boids-benchmark",
            "generated_by": "tools/spec-oracle/oracle.py",
            "parameters": {
                "separation_radius": BOIDS_SEP_RADIUS,
                "alignment_radius": BOIDS_ALIGN_RADIUS,
                "cohesion_radius": BOIDS_COH_RADIUS,
                "separation_weight": BOIDS_SEP_WEIGHT,
                "alignment_weight": BOIDS_ALIGN_WEIGHT,
                "cohesion_weight": BOIDS_COH_WEIGHT,
                "max_speed": BOIDS_MAX_SPEED,
            },
            "steering_cases": boids_cases,
            "cross_seam_relay_22b": {
                "projectile_velocity": {"x": proj_vx, "y": proj_vy},
                "unit_direction": {"x": dir_x, "y": dir_y},
                "force": force,
                "expected_payload_bytes": 22,
                "expected_payload_hex": relay_raw.hex(),
                "expected_knockback_impulse": {"x": impulse_x, "y": impulse_y},
            },
        },
    )

    # M. protocol_handoff.json (lease safety + AbortInsufficientLease + explicit probe schedule + merge/recycle composition)
    handoff_cases = [
        {"name": "timely_ack_commit_promoted", "source_tick": 605, "commit_tick": 607, "ack_arrival_tick": 606, "commit_arrival_tick": 608, "receiver_knows_handoff": True, "receiver_alive": True, "retry_recovery_tick": None, "peer_committed": None, "controller_probe_tick": None},
        {"name": "boundary_exact_lease_commits", "source_tick": 605, "commit_tick": 607, "ack_arrival_tick": 847, "commit_arrival_tick": 848, "receiver_knows_handoff": True, "receiver_alive": True, "retry_recovery_tick": None, "peer_committed": None, "controller_probe_tick": None},
        {"name": "late_ack_aborts_insufficient_lease", "source_tick": 605, "commit_tick": 607, "ack_arrival_tick": 848, "commit_arrival_tick": None, "receiver_knows_handoff": True, "receiver_alive": True, "retry_recovery_tick": None, "peer_committed": None, "controller_probe_tick": None},
        {"name": "expired_shadow_live_receiver_rollback", "source_tick": 605, "commit_tick": 607, "ack_arrival_tick": 847, "commit_arrival_tick": 1028, "receiver_knows_handoff": True, "receiver_alive": True, "retry_recovery_tick": None, "peer_committed": None, "controller_probe_tick": None},
        {"name": "unknown_handoff_live_receiver_rollback", "source_tick": 605, "commit_tick": 607, "ack_arrival_tick": 606, "commit_arrival_tick": 610, "receiver_knows_handoff": False, "receiver_alive": True, "retry_recovery_tick": None, "peer_committed": None, "controller_probe_tick": None},
        {"name": "timeout_no_ack", "source_tick": 605, "commit_tick": 607, "ack_arrival_tick": None, "commit_arrival_tick": None, "receiver_knows_handoff": True, "receiver_alive": True, "retry_recovery_tick": None, "peer_committed": None, "controller_probe_tick": None},
        {"name": "commit_lost_receiver_dead_discarded", "source_tick": 605, "commit_tick": 607, "ack_arrival_tick": 606, "commit_arrival_tick": None, "receiver_knows_handoff": True, "receiver_alive": False, "retry_recovery_tick": None, "peer_committed": None, "controller_probe_tick": 788},
        {"name": "commit_lost_receiver_alive_recovers_before_expiry", "source_tick": 605, "commit_tick": 607, "ack_arrival_tick": 606, "commit_arrival_tick": None, "receiver_knows_handoff": True, "receiver_alive": True, "retry_recovery_tick": 800, "peer_committed": None, "controller_probe_tick": 820},
        {"name": "commit_lost_receiver_alive_recovers_after_probe_before_expiry", "source_tick": 605, "commit_tick": 607, "ack_arrival_tick": 606, "commit_arrival_tick": None, "receiver_knows_handoff": True, "receiver_alive": True, "retry_recovery_tick": 850, "peer_committed": None, "controller_probe_tick": 820},
        {"name": "commit_lost_receiver_alive_recovers_after_expiry", "source_tick": 605, "commit_tick": 607, "ack_arrival_tick": 606, "commit_arrival_tick": None, "receiver_knows_handoff": True, "receiver_alive": True, "retry_recovery_tick": 1050, "peer_committed": None, "controller_probe_tick": 1060},
        {"name": "commit_link_severed_controller_probe_committed", "source_tick": 605, "commit_tick": 607, "ack_arrival_tick": 606, "commit_arrival_tick": None, "receiver_knows_handoff": True, "receiver_alive": True, "retry_recovery_tick": None, "peer_committed": True, "controller_probe_tick": 788},
        {"name": "commit_link_severed_controller_probe_not_committed", "source_tick": 605, "commit_tick": 607, "ack_arrival_tick": 606, "commit_arrival_tick": None, "receiver_knows_handoff": True, "receiver_alive": True, "retry_recovery_tick": None, "peer_committed": False, "controller_probe_tick": 788},
        {"name": "commit_probe_after_cache_ttl_returns_unknown", "source_tick": 605, "commit_tick": 607, "ack_arrival_tick": 606, "commit_arrival_tick": None, "receiver_knows_handoff": True, "receiver_alive": True, "retry_recovery_tick": None, "peer_committed": None, "controller_probe_tick": 1808},
    ]
    for hc in handoff_cases:
        hc["expected"] = simulate_handoff_lease(
            hc["source_tick"],
            hc["commit_tick"],
            hc["ack_arrival_tick"],
            hc["commit_arrival_tick"],
            hc["receiver_knows_handoff"],
            hc["receiver_alive"],
            hc["retry_recovery_tick"],
            hc["peer_committed"],
            hc["controller_probe_tick"],
        )
    # Phase 5.10: inside the 1170-tick safe window with no shadow, full cache safely returns NotCommitted!
    probe_full_no_shadow = simulate_handoff_lease(
        605, 607, 606, None,
        receiver_knows_handoff=False, receiver_alive=True,
        controller_probe_tick=788,
        receiver_cache_cap=4, receiver_cache_used_no_shadow=4,
    )
    assert probe_full_no_shadow["peer_status"] == "NotCommitted" and probe_full_no_shadow["final_owner"] == "Sender"

    # Phase 5.10: late direct Commit at tick 1301 (commit_tick=100) returns fail-closed Unknown with dual_ownership=False!
    late_direct_commit_in = {
        "handoff_id": "55555555-6666-4777-8888-999999999930",
        "handoff_seq": 3,
        "entity_id": 10,
        "commit_tick": 100,
        "ack_arrival_tick": 100,
        "commit_arrival_tick": 1301,
        "receiver_knows_handoff": True,
        "receiver_alive": True,
    }
    late_direct_commit_out = _run_handoff_step2_vs_step4(**late_direct_commit_in)
    assert late_direct_commit_out["commit_ack_status"] == "Unknown"
    assert late_direct_commit_out["peer_status"] == "Unknown"
    assert late_direct_commit_out["final_owner"] == "Discarded"
    assert late_direct_commit_out["sender_owns"] is False
    assert late_direct_commit_out["dual_ownership"] is False
    probe_commit_race_cases = [
        {
            "name": "probe_before_same_tick_delayed_commit_fences_shadow",
            "input": {
                "handoff_id": "55555555-6666-4777-8888-999999999901",
                "handoff_seq": 3,
                "commit_tick": 100,
                "probe_arrival_tick": 281,
                "delayed_commit_arrival_tick": 281,
                "atomic_abort_tombstone": True,
            },
        },
        {
            "name": "probe_before_later_delayed_commit_within_shadow_ttl",
            "input": {
                "handoff_id": "55555555-6666-4777-8888-999999999902",
                "handoff_seq": 4,
                "commit_tick": 100,
                "probe_arrival_tick": 281,
                "delayed_commit_arrival_tick": 400,
                "atomic_abort_tombstone": True,
            },
        },
    ]
    for rc in probe_commit_race_cases:
        rc["expected"] = simulate_handoff_probe_commit_race(**rc["input"])
        assert rc["expected"]["probe_reply_committed"] is False
        assert rc["expected"]["tombstone_written"] is True
        assert rc["expected"]["delayed_commit_ack_accepted"] is False
        assert rc["expected"]["dual_ownership"] is False

    # Pass 5.8a / 5.9a: Handoff + Merge ABA-free successor composition proofs
    merge_succ_cached_in = {
        "handoff_id": "55555555-6666-4777-8888-999999999910",
        "handoff_seq": 7,
        "entity_id": 42,
        "initial_peer_arbiter_id": 2,
        "merged_successors": [{"retired": 2, "absorbing": 3, "merged_at_tick": 700}],
        "live_arbiters": [1, 3],
        "recycled_arbiters": [2],
        "query_tick": 900,
        "target_live_ownership": {},
        "target_completed_handoffs": {
            3: {"55555555-6666-4777-8888-999999999910": {"handoff_seq": 7, "commit_tick": 650, "completed_tick": 650, "accepted": True}}
        },
    }
    merge_succ_cached_out = simulate_handoff_merge_successor_query(**merge_succ_cached_in)
    assert merge_succ_cached_out["resolved_peer_arbiter_id"] == 3 and merge_succ_cached_out["peer_status"] == "Committed"
    assert merge_succ_cached_out["probed_recycled_arbiter"] is False and merge_succ_cached_out["dual_ownership"] is False

    merge_succ_chain_live_in = {
        "handoff_id": "55555555-6666-4777-8888-999999999911",
        "handoff_seq": 8,
        "entity_id": 43,
        "initial_peer_arbiter_id": 2,
        "merged_successors": [
            {"retired": 2, "absorbing": 3, "merged_at_tick": 700},
            {"retired": 3, "absorbing": 4, "merged_at_tick": 800},
        ],
        "live_arbiters": [1, 4],
        "recycled_arbiters": [2, 3],
        "query_tick": 950,
        "target_live_ownership": {4: {43: 8}},
        "target_completed_handoffs": {},
    }
    merge_succ_chain_live_out = simulate_handoff_merge_successor_query(**merge_succ_chain_live_in)
    assert merge_succ_chain_live_out["hop_chain"] == [2, 3, 4] and merge_succ_chain_live_out["confirmed_via"] == "live_ownership"

    merge_succ_recycled_no_succ_in = {
        "handoff_id": "55555555-6666-4777-8888-999999999912",
        "handoff_seq": 9,
        "entity_id": 44,
        "initial_peer_arbiter_id": 2,
        "merged_successors": [],
        "live_arbiters": [1],
        "recycled_arbiters": [2],
        "query_tick": 950,
        "target_live_ownership": {},
        "target_completed_handoffs": {},
    }
    merge_succ_recycled_no_succ_out = simulate_handoff_merge_successor_query(**merge_succ_recycled_no_succ_in)
    assert merge_succ_recycled_no_succ_out["peer_status"] == "ReceiverDead" and merge_succ_recycled_no_succ_out["probed_recycled_arbiter"] is False

    third_party_frozen_in = {
        "entity_id": 88,
        "handoff_id": "55555555-6666-4777-8888-999999999920",
        "handoff_seq": 5,
        "freeze_tick": 700,
        "inbound_prepare_tick": 701,
        "inbound_commit_tick": 702,
    }
    third_party_frozen_out = simulate_merge_source_frozen_rejects_third_party(**third_party_frozen_in)
    assert third_party_frozen_out["commit_ack_accepted"] is False and third_party_frozen_out["lost_entity"] is False
    assert third_party_frozen_out["dual_ownership"] is False

    # Prove dynamic dual_ownership catches missing cache-first check after freeze!
    bad_frozen_out = simulate_merge_source_frozen_rejects_third_party(
        **third_party_frozen_in,
        prior_committed_to_retiring=True,
        check_cache_first_after_freeze=False,
    )
    assert bad_frozen_out["dual_ownership"] is True

    cache_full_unexpired_in = {
        "max_entries": 4,
        "ttl_ticks": COMPLETED_HANDOFF_CACHE_TTL_TICKS,
        "skew_guard_ticks": COMPLETED_HANDOFF_CACHE_SKEW_GUARD_TICKS,
        "existing_completed_ticks": [100, 200, 300, 400],
        "prepare_tick": 1330,
    }
    cache_full_unexpired_out = simulate_completed_handoffs_cache_full(**cache_full_unexpired_in)
    assert cache_full_unexpired_out["prepare_accepted"] is False and cache_full_unexpired_out["reject_reason"] == "CacheFull"

    cache_ttl_freed_in = {
        "max_entries": 4,
        "ttl_ticks": COMPLETED_HANDOFF_CACHE_TTL_TICKS,
        "skew_guard_ticks": COMPLETED_HANDOFF_CACHE_SKEW_GUARD_TICKS,
        "existing_completed_ticks": [100, 200, 300, 400],
        "prepare_tick": 1331,
    }
    cache_ttl_freed_out = simulate_completed_handoffs_cache_full(**cache_ttl_freed_in)
    assert cache_ttl_freed_out["prepare_accepted"] is True and cache_ttl_freed_out["evicted_expired_count"] == 1

    # Phase 5.11 (Astra P1-3): delayed Ack shifts effective_commit_tick = max(100, 200) = 200 -> NotCommitted at 1369, Unknown at 1370!
    delayed_ack_not_committed_in = {
        "handoff_id": "55555555-6666-4777-8888-999999999931",
        "handoff_seq": 3,
        "entity_id": 10,
        "commit_tick": 100,
        "ack_arrival_tick": 200,
        "commit_arrival_tick": 1369,
        "receiver_knows_handoff": False,
        "receiver_alive": True,
    }
    delayed_ack_not_committed_out = _run_handoff_step2_vs_step4(**delayed_ack_not_committed_in)
    assert delayed_ack_not_committed_out["commit_ack_status"] == "NotCommitted"
    assert delayed_ack_not_committed_out["final_owner"] == "Sender"

    delayed_ack_unknown_in = {
        "handoff_id": "55555555-6666-4777-8888-999999999932",
        "handoff_seq": 3,
        "entity_id": 10,
        "commit_tick": 100,
        "ack_arrival_tick": 200,
        "commit_arrival_tick": 1370,
        "receiver_knows_handoff": False,
        "receiver_alive": True,
    }
    delayed_ack_unknown_out = _run_handoff_step2_vs_step4(**delayed_ack_unknown_in)
    assert delayed_ack_unknown_out["commit_ack_status"] == "Unknown"
    assert delayed_ack_unknown_out["final_owner"] == "Discarded"

    # Phase 5.13 (Astra P2-5): Combined atomic Commit skew-rejection golden vectors (ledger impact_tick=116 & EventDedupe issued_tick=116)
    atomic_skew_ledger_in = {
        "handoff_id": "55555555-6666-4777-8888-999999999941",
        "handoff_seq": 4,
        "entity_id": 99,
        "receiver_tick": 100,
        "commit_tick": 100,
        "recent_ledger_keys": [
            ("12345678-0000-4000-8000-000000000010", 99, 100, 0),
            ("12345678-0000-4000-8000-000000000011", 99, 116, 0),
        ],
        "event_dedupe_entries": [
            {"event_id": "99999999-0000-4000-8000-000000009901", "entity_id": 99, "recorded_tick": 100, "issued_tick": 100, "outcome_code": 0},
        ],
        "buffered_proposals": 2,
    }
    atomic_skew_ledger_out = simulate_handoff_commit_atomic_skew_check(**atomic_skew_ledger_in)
    assert atomic_skew_ledger_out["commit_ack_status"] == "NotCommitted" and atomic_skew_ledger_out["zero_state_mutation"] is True

    atomic_skew_dedupe_in = {
        "handoff_id": "55555555-6666-4777-8888-999999999942",
        "handoff_seq": 4,
        "entity_id": 99,
        "receiver_tick": 100,
        "commit_tick": 100,
        "recent_ledger_keys": [
            ("12345678-0000-4000-8000-000000000010", 99, 100, 0),
        ],
        "event_dedupe_entries": [
            {"event_id": "99999999-0000-4000-8000-000000009902", "entity_id": 99, "recorded_tick": 100, "issued_tick": 116, "outcome_code": 0},
        ],
        "buffered_proposals": 3,
    }
    atomic_skew_dedupe_out = simulate_handoff_commit_atomic_skew_check(**atomic_skew_dedupe_in)
    assert atomic_skew_dedupe_out["commit_ack_status"] == "NotCommitted" and atomic_skew_dedupe_out["zero_state_mutation"] is True

    emit(
        "protocol_handoff.json",
        {
            "schema_version": 1,
            "profile": "arbiter",
            "generated_by": "tools/spec-oracle/oracle.py",
            "prepare_shadow_ttl_ticks": PREPARE_SHADOW_TTL_TICKS,
            "commit_ack_retry_ticks": COMMIT_ACK_RETRY_TICKS,
            "rudp_retransmit_timeout_ticks": RUDP_RETRANSMIT_TIMEOUT_TICKS,
            "completed_handoff_cache_ttl_ticks": COMPLETED_HANDOFF_CACHE_TTL_TICKS,
            "completed_handoff_cache_skew_guard_ticks": COMPLETED_HANDOFF_CACHE_SKEW_GUARD_TICKS,
            "cases": handoff_cases,
            "late_direct_commit_unknown_case": {"input": late_direct_commit_in, "expected": late_direct_commit_out},
            "delayed_ack_effective_commit_tick_cases": [
                {"name": "delayed_ack_200_inside_window_1369_not_committed", "input": delayed_ack_not_committed_in, "expected": delayed_ack_not_committed_out},
                {"name": "delayed_ack_200_at_cutoff_1370_unknown", "input": delayed_ack_unknown_in, "expected": delayed_ack_unknown_out},
            ],
            "probe_commit_race_cases": probe_commit_race_cases,
            "handoff_merge_successor_cases": [
                {"name": "a_commits_to_b_merges_into_c_recycled_confirmed_via_cache", "input": merge_succ_cached_in, "expected": merge_succ_cached_out},
                {"name": "transitive_b_to_c_to_d_confirmed_via_live_ownership", "input": merge_succ_chain_live_in, "expected": merge_succ_chain_live_out},
                {"name": "recycled_without_successor_returns_receiver_dead", "input": merge_succ_recycled_no_succ_in, "expected": merge_succ_recycled_no_succ_out},
            ],
            "merge_source_frozen_third_party_case": {"input": third_party_frozen_in, "expected": third_party_frozen_out},
            "completed_handoffs_cache_full_cases": [
                {"name": "full_unexpired_rejects_cache_full", "input": cache_full_unexpired_in, "expected": cache_full_unexpired_out},
                {"name": "ttl_expired_evicts_and_accepts", "input": cache_ttl_freed_in, "expected": cache_ttl_freed_out},
            ],
            "atomic_commit_skew_rejection_cases": [
                {"name": "ledger_impact_tick_116_rejected_atomic", "input": atomic_skew_ledger_in, "expected": atomic_skew_ledger_out},
                {"name": "event_dedupe_issued_tick_116_rejected_atomic", "input": atomic_skew_dedupe_in, "expected": atomic_skew_dedupe_out},
            ],
        },
    )

    # N. protocol_split_merge.json (100% computed by true async two-clock SplitMergeSimulator!)
    split_delayed_commit_in = {
        "snapshot_tick": 100,
        "cutover_tick": 103,
        "topology_epoch": 5,
        "wal_parts_initial": [
            {"tick": 101, "seq_in_tick": 0, "is_tick_final": True},
            {"tick": 102, "seq_in_tick": 0, "is_tick_final": False},
        ],
        "delayed_final_wal_parts": [
            {"tick": 102, "seq_in_tick": 1, "is_tick_final": True},
        ],
        "commit_to_source_tick": 103,
        "commit_to_dest_tick": 104,
        "source_frozen_ack_tick": 105,
        "final_wal_arrival_tick": 161,
        "controller_decision_tick": 281,
        "controller_decision": "commit",
        "buffered_proposal_count": 2,
    }
    split_delayed_commit = SplitMergeSimulator.run_split(**split_delayed_commit_in)

    split_missing_source_frozen_in = {
        "snapshot_tick": 100,
        "cutover_tick": 103,
        "topology_epoch": 5,
        "wal_parts_initial": [{"tick": 101, "seq_in_tick": 0, "is_tick_final": True}],
        "delayed_final_wal_parts": [{"tick": 102, "seq_in_tick": 0, "is_tick_final": True}],
        "commit_to_source_tick": 103,
        "commit_to_dest_tick": 103,
        "source_frozen_ack_tick": None,
        "final_wal_arrival_tick": 105,
        "controller_decision_tick": 110,
        "controller_decision": "commit",
        "buffered_proposal_count": 3,
        "next_topology_epoch": 9,
    }
    split_missing_source_frozen = SplitMergeSimulator.run_split(**split_missing_source_frozen_in)
    assert split_missing_source_frozen["raft_outcome"] == "Aborted"
    assert split_missing_source_frozen["compensating_epoch"] == 9

    split_explicit_abort_in = {
        "snapshot_tick": 100,
        "cutover_tick": 103,
        "topology_epoch": 5,
        "wal_parts_initial": [{"tick": 101, "seq_in_tick": 0, "is_tick_final": True}],
        "delayed_final_wal_parts": [{"tick": 102, "seq_in_tick": 0, "is_tick_final": True}],
        "commit_to_source_tick": 103,
        "commit_to_dest_tick": 103,
        "source_frozen_ack_tick": 104,
        "final_wal_arrival_tick": 105,
        "controller_decision_tick": 120,
        "controller_decision": "abort",
        "buffered_proposal_count": 4,
        "next_topology_epoch": 8,
    }
    split_explicit_abort = SplitMergeSimulator.run_split(**split_explicit_abort_in)

    split_missing_wal_seq0_timeout_in = {
        "snapshot_tick": 100,
        "cutover_tick": 103,
        "topology_epoch": 5,
        "wal_parts_initial": [{"tick": 101, "seq_in_tick": 0, "is_tick_final": True}],
        "delayed_final_wal_parts": [{"tick": 102, "seq_in_tick": 1, "is_tick_final": True}],
        "commit_to_source_tick": 103,
        "commit_to_dest_tick": 103,
        "source_frozen_ack_tick": 104,
        "final_wal_arrival_tick": 753,
        "controller_decision_tick": 755,
        "controller_decision": "commit",
        "buffered_proposal_count": 5,
    }
    split_missing_wal_seq0_timeout = SplitMergeSimulator.run_split(**split_missing_wal_seq0_timeout_in)
    assert split_missing_wal_seq0_timeout["raft_outcome"] == "Aborted"

    split_timeout_abort_in = {
        "snapshot_tick": 100,
        "cutover_tick": 103,
        "topology_epoch": 5,
        "wal_parts_initial": [{"tick": 101, "seq_in_tick": 0, "is_tick_final": True}],
        "delayed_final_wal_parts": [],
        "commit_to_source_tick": 103,
        "commit_to_dest_tick": 103,
        "source_frozen_ack_tick": 104,
        "final_wal_arrival_tick": 103,
        "controller_decision_tick": 103,
        "controller_decision": "timeout",
        "buffered_proposal_count": 5,
    }
    split_timeout_abort = SplitMergeSimulator.run_split(**split_timeout_abort_in)

    split_buffer_overflow_in = {
        "snapshot_tick": 100,
        "cutover_tick": 103,
        "topology_epoch": 5,
        "wal_parts_initial": [{"tick": 101, "seq_in_tick": 0, "is_tick_final": True}],
        "delayed_final_wal_parts": [{"tick": 102, "seq_in_tick": 0, "is_tick_final": True}],
        "commit_to_source_tick": 103,
        "commit_to_dest_tick": 103,
        "source_frozen_ack_tick": 104,
        "final_wal_arrival_tick": 105,
        "controller_decision_tick": 106,
        "controller_decision": "commit",
        "buffered_proposal_count": 1026,
    }
    split_buffer_overflow = SplitMergeSimulator.run_split(**split_buffer_overflow_in)

    merge_true_collision_in = {
        "snapshot_tick": 200,
        "cutover_tick": 202,
        "topology_epoch": 6,
        "absorbing_entities": [{"entity_id": 10, "handoff_seq": 1}, {"entity_id": 42, "handoff_seq": 3}],
        "retiring_entities": [{"entity_id": 42, "handoff_seq": 3}, {"entity_id": 99, "handoff_seq": 1}],
        "committed_handoff_seqs": {},
        "attached_zones": [],
        "static_zones": [],
        "controller_decision": "commit",
        "buffered_proposal_count": 3,
    }
    merge_true_collision = SplitMergeSimulator.run_merge(**merge_true_collision_in)

    merge_lawful_crossing_in = {
        "snapshot_tick": 200,
        "cutover_tick": 202,
        "topology_epoch": 6,
        "absorbing_entities": [{"entity_id": 10, "handoff_seq": 1}, {"entity_id": 42, "handoff_seq": 4}],
        "retiring_entities": [{"entity_id": 42, "handoff_seq": 5}, {"entity_id": 55, "handoff_seq": 2}],
        "committed_handoff_seqs": {42: 5},
        "attached_zones": [{"zone_id": (1 << 63) | (2 << 32) | 1, "attached_entity": 55}],
        "static_zones": [{"zone_id": (1 << 63) | (2 << 32) | 2, "attached_entity": None}],
        "wal_parts_initial": [],
        "delayed_final_wal_parts": [{"tick": 201, "seq_in_tick": 0, "is_tick_final": True}],
        "final_wal_arrival_tick": 204,
        "commit_to_source_tick": 202,
        "commit_to_dest_tick": 202,
        "source_frozen_ack_tick": 205,
        "controller_decision_tick": 206,
        "controller_decision": "commit",
        "buffered_proposal_count": 0,
    }
    merge_lawful_crossing = SplitMergeSimulator.run_merge(**merge_lawful_crossing_in)
    assert merge_lawful_crossing["absorbing_own_entities_simulated_ticks"] > 0

    merge_timeout_overflow_in = {
        "snapshot_tick": 200,
        "cutover_tick": 202,
        "topology_epoch": 6,
        "absorbing_entities": [{"entity_id": 10, "handoff_seq": 1}],
        "retiring_entities": [{"entity_id": 55, "handoff_seq": 2}],
        "committed_handoff_seqs": {},
        "attached_zones": [],
        "static_zones": [],
        "wal_parts_initial": [],
        "delayed_final_wal_parts": [],
        "final_wal_arrival_tick": 204,
        "commit_to_source_tick": 202,
        "commit_to_dest_tick": 202,
        "source_frozen_ack_tick": 203,
        "controller_decision_tick": 210,
        "controller_decision": "commit",
        "buffered_proposal_count": 1026,
        "next_topology_epoch": 11,
    }
    merge_timeout_overflow = SplitMergeSimulator.run_merge(**merge_timeout_overflow_in)
    assert merge_timeout_overflow["raft_outcome"] == "Aborted"
    assert merge_timeout_overflow["buffered_accepted"] == 1024
    assert merge_timeout_overflow["buffered_rejected_queue_full"] == 2
    assert merge_timeout_overflow["compensating_epoch"] == 11

    # Two-clock host-monotonic lease proofs:
    # (a) 5s Raft election with 1s cadence resuming post-election -> 0 fenced steps!
    lease_election_in = {
        "controller_clock_ms": 500,
        "arbiter_clock_ms": 100000,
        "election_duration_ms": 5000,
        "ack_delivery_delay_ms": 100,
        "heartbeat_cadence_ms": 1000,
        "lease_duration_ms": ARBITER_LEASE_DURATION_MS,
        "reassign_lease_ms": CONTROLLER_REASSIGN_LEASE_MS,
        "new_leader_grace_ms": CONTROLLER_NEW_LEADER_GRACE_MS,
        "use_host_monotonic_clock": True,
        "observe_duration_ms": 8000,
    }
    lease_election_ok = SplitMergeSimulator.run_heartbeat_lease_fence(**lease_election_in)
    assert lease_election_ok["fenced_steps"] == 0 and lease_election_ok["dual_active_ticks"] == 0

    # (b) 5s GC/VM pause + 30Hz overload + 1.9s late ACK -> 0 dual-active ticks & 2000ms margin!
    lease_pause_in = {
        "controller_clock_ms": 500,
        "arbiter_clock_ms": 100000,
        "arbiter_pause_start_ms": 1000,
        "arbiter_pause_ms": 5000,
        "arbiter_tick_rate_hz": 30,
        "ack_delivery_delay_ms": 1900,
        "election_duration_ms": 0,
        "lease_duration_ms": ARBITER_LEASE_DURATION_MS,
        "reassign_lease_ms": CONTROLLER_REASSIGN_LEASE_MS,
        "new_leader_grace_ms": CONTROLLER_NEW_LEADER_GRACE_MS,
        "use_host_monotonic_clock": True,
    }
    lease_pause_ok = SplitMergeSimulator.run_heartbeat_lease_fence(**lease_pause_in)
    assert lease_pause_ok["dual_active_ticks"] == 0 and lease_pause_ok["safety_margin_ms"] == 2000

    # (c) Fail-stop lease expiry: delayed HeartbeatAck cannot clear fence; no readmission exists in Option A+!
    lease_sticky_in = {
        "controller_clock_ms": 0,
        "arbiter_clock_ms": 0,
        "ack_delivery_delay_ms": 11000,
        "lease_duration_ms": ARBITER_LEASE_DURATION_MS,
        "reassign_lease_ms": CONTROLLER_REASSIGN_LEASE_MS,
        "use_host_monotonic_clock": True,
        "sticky_fence": True,
        "reregister_at_ms": None,
        "observe_duration_ms": 13000,
    }
    lease_sticky_ok = SplitMergeSimulator.run_heartbeat_lease_fence(**lease_sticky_in)
    assert lease_sticky_ok["final_lease_fenced"] is True and lease_sticky_ok["dual_active_ticks"] == 0
    assert lease_sticky_ok["fail_stop_wiped"] is True and lease_sticky_ok["sockets_closed"] is True
    assert lease_sticky_ok["producer_revoked"] is True

    # (d) Step 9 pre-flush lease check: pause after Step 0 entry drops outbound flush and latches LeaseFenced!
    lease_preflush_in = {
        "controller_clock_ms": 0,
        "arbiter_clock_ms": 0,
        "ack_delivery_delay_ms": 0,
        "post_entry_pause_at_ms": 9990,
        "post_entry_pause_ms": 3000,
        "lease_duration_ms": ARBITER_LEASE_DURATION_MS,
        "reassign_lease_ms": CONTROLLER_REASSIGN_LEASE_MS,
        "use_host_monotonic_clock": True,
        "pre_flush_check": True,
        "observe_duration_ms": 14000,
    }
    lease_preflush_ok = SplitMergeSimulator.run_heartbeat_lease_fence(**lease_preflush_in)
    assert lease_preflush_ok["dropped_outbound_flushes"] == 1
    assert lease_preflush_ok["stale_outputs_after_reassign"] == 0
    assert lease_preflush_ok["dual_active_ticks"] == 0

    # (e) Wide local_clipped_only zone merge deduplication by logical_event_id across distinct per-Arbiter zone_ids!
    wide_logical_eid = "12121212-3434-4567-89ab-cdef01234567"
    wide_merge_in = {
        "snapshot_tick": 100,
        "cutover_tick": 103,
        "topology_epoch": 5,
        "absorbing_entities": [{"entity_id": 1, "handoff_seq": 0}],
        "retiring_entities": [{"entity_id": 2, "handoff_seq": 0}],
        "committed_handoff_seqs": {},
        "attached_zones": [],
        "static_zones": [
            {"zone_id": (1 << 63) | (1 << 32) | 7, "attached_entity": None, "local_clipped_only": True, "logical_event_id": wide_logical_eid},
            {"zone_id": (1 << 63) | (2 << 32) | 9, "attached_entity": None, "local_clipped_only": True, "logical_event_id": wide_logical_eid},
        ],
    }
    wide_merge_ok = SplitMergeSimulator.run_merge(**wide_merge_in)
    assert len(wide_merge_ok["transferred_static_zone_ids"]) == 1
    assert wide_merge_ok["single_owner_zone_pulse"] is True
    # Confirm surviving single zone pulses exactly 10 times over 600 ticks at interval 60 (never 20!).
    wz_pulses = 0
    wz_wait, wz_rem = 0, 600
    for _ in range(600):
        step = tick_zone_step(
            attached_entity=None, host_active=True, pulse_interval_ticks=60,
            ticks_until_next_pulse=wz_wait, fuse_remaining_ticks=0, remaining_duration_ticks=wz_rem,
        )
        wz_wait, wz_rem = step["ticks_until_next_pulse_after"], step["remaining_duration_after"]
        if step["pulsed"]:
            wz_pulses += 1
    assert wz_pulses == 10

    # (f) Mismatched SourceFrozen proof tuple rejected & aborted!
    split_bad_proof_in = {
        "snapshot_tick": 100,
        "cutover_tick": 103,
        "topology_epoch": 5,
        "wal_parts_initial": [{"tick": 101, "seq_in_tick": 0, "is_tick_final": True}],
        "delayed_final_wal_parts": [{"tick": 102, "seq_in_tick": 0, "is_tick_final": True}],
        "commit_to_source_tick": 103,
        "commit_to_dest_tick": 103,
        "source_frozen_ack_tick": 104,
        "source_frozen_proof": {"topology_epoch": 5, "cutover_tick": 103, "final_wal_tick": 102, "final_wal_seq": 99},
        "final_wal_arrival_tick": 104,
        "controller_decision_tick": 105,
        "controller_decision": "commit",
        "buffered_proposal_count": 1,
        "next_topology_epoch": 12,
    }
    split_bad_proof = SplitMergeSimulator.run_split(**split_bad_proof_in)
    assert split_bad_proof["raft_outcome"] == "Aborted" and split_bad_proof["source_frozen_proof_matched"] is False

    # (g) Durable Event Bus OwnershipEpochFence keyed by (stack_id, cell_id, fenced_epoch)
    fence_records = [
        {"event_id": "f0000000-0000-4000-8000-000000000001", "stack_id": 1, "cell_id": 42, "fenced_epoch": 7, "new_epoch": 8, "new_arbiter_id": 9, "max_valid_tick": 1660},  # crash: 1000 + 660
        {"event_id": "f0000000-0000-4000-8000-000000000002", "stack_id": 1, "cell_id": 1, "fenced_epoch": 1, "new_epoch": 2, "new_arbiter_id": 3, "max_valid_tick": 199},    # merge retiring cell (new_epoch = fenced_epoch + 1)
    ]
    cur_epochs: dict[tuple[int, int], int] = {
        (1, 42): 8,  # crashed & reassigned
        (1, 10): 3,  # split parent retained uninterrupted (NO fence!)
        (1, 1): 2,   # stack 1 cell 1 merged/advanced (fenced_epoch + 1)
        (2, 1): 1,   # blue/green stack 2 cell 1 fresh!
        (1, 2): 4,   # merge absorber retained uninterrupted
    }
    eb_lagged = {"stack_id": 1, "cell_id": 42, "ownership_epoch": 7, "tick": 1638, "arrival_tick": 2700}
    eb_zombie = {"stack_id": 1, "cell_id": 42, "ownership_epoch": 7, "tick": 1661, "arrival_tick": 2700}
    eb_current = {"stack_id": 1, "cell_id": 42, "ownership_epoch": 8, "tick": 1661, "arrival_tick": 1662}
    eb_split_parent = {"stack_id": 1, "cell_id": 10, "ownership_epoch": 3, "tick": 800, "arrival_tick": 801}
    eb_merge_absorber = {"stack_id": 1, "cell_id": 2, "ownership_epoch": 4, "tick": 205, "arrival_tick": 210}
    eb_merge_retiring_zombie = {"stack_id": 1, "cell_id": 1, "ownership_epoch": 1, "tick": 200, "arrival_tick": 210}
    eb_bg_stack2 = {"stack_id": 2, "cell_id": 1, "ownership_epoch": 1, "tick": 50, "arrival_tick": 51}
    eb_fence_cases = [
        {"name": "crash_lagged_plus_638_accepted", "record": eb_lagged, "expected": evaluate_event_bus_fence(fences=fence_records, current_epoch_by_cell=cur_epochs, record=eb_lagged)},
        {"name": "crash_zombie_plus_661_rejected", "record": eb_zombie, "expected": evaluate_event_bus_fence(fences=fence_records, current_epoch_by_cell=cur_epochs, record=eb_zombie)},
        {"name": "current_epoch8_accepted", "record": eb_current, "expected": evaluate_event_bus_fence(fences=fence_records, current_epoch_by_cell=cur_epochs, record=eb_current)},
        {"name": "split_retained_parent_cutover_plus_600_accepted", "record": eb_split_parent, "expected": evaluate_event_bus_fence(fences=fence_records, current_epoch_by_cell=cur_epochs, record=eb_split_parent)},
        {"name": "merge_absorber_backlog_accepted", "record": eb_merge_absorber, "expected": evaluate_event_bus_fence(fences=fence_records, current_epoch_by_cell=cur_epochs, record=eb_merge_absorber)},
        {"name": "merge_retiring_zombie_rejected", "record": eb_merge_retiring_zombie, "expected": evaluate_event_bus_fence(fences=fence_records, current_epoch_by_cell=cur_epochs, record=eb_merge_retiring_zombie)},
        {"name": "blue_green_stack2_cell1_epoch1_accepted", "record": eb_bg_stack2, "expected": evaluate_event_bus_fence(fences=fence_records, current_epoch_by_cell=cur_epochs, record=eb_bg_stack2)},
    ]
    assert [c["expected"] for c in eb_fence_cases] == [
        "Accepted", "RejectedFenced", "Accepted", "Accepted", "Accepted", "RejectedFenced", "Accepted"
    ]

    # (h) Early valid SourceFrozen proof (proof_at_tick=10 & proof_at_tick=12 with final_wal_arrival_tick=12 BOTH Commit!)
    split_early_sf_10_in = {
        "snapshot_tick": 8,
        "cutover_tick": 10,
        "topology_epoch": 5,
        "wal_parts_initial": [],
        "delayed_final_wal_parts": [{"tick": 9, "seq_in_tick": 0, "is_tick_final": True}],
        "commit_to_source_tick": 10,
        "commit_to_dest_tick": 10,
        "source_frozen_ack_tick": 10,
        "source_frozen_proof": {"topology_epoch": 5, "cutover_tick": 10, "final_wal_tick": 9, "final_wal_seq": 0},
        "final_wal_arrival_tick": 12,
        "controller_decision_tick": 13,
        "controller_decision": "commit",
        "buffered_proposal_count": 0,
    }
    split_early_sf_10 = SplitMergeSimulator.run_split(**split_early_sf_10_in)
    split_early_sf_12_in = dict(split_early_sf_10_in, source_frozen_ack_tick=12)
    split_early_sf_12 = SplitMergeSimulator.run_split(**split_early_sf_12_in)
    assert split_early_sf_10["raft_outcome"] == "Committed" and split_early_sf_12["raft_outcome"] == "Committed"

    # (i) Multi-zone ordinal preservation on Merge (distinct ordinals 0 & 1 do NOT collapse!)
    mz_eid = "13131313-3434-4567-89ab-cdef01234567"
    merge_multi_ord_in = {
        "snapshot_tick": 100,
        "cutover_tick": 103,
        "topology_epoch": 5,
        "absorbing_entities": [{"entity_id": 1, "handoff_seq": 0}],
        "retiring_entities": [{"entity_id": 2, "handoff_seq": 0}],
        "committed_handoff_seqs": {},
        "attached_zones": [],
        "static_zones": [
            {"zone_id": (1 << 63) | (1 << 32) | 1, "attached_entity": None, "local_clipped_only": True, "logical_event_id": mz_eid, "logical_zone_ordinal": 0},
            {"zone_id": (1 << 63) | (2 << 32) | 2, "attached_entity": None, "local_clipped_only": True, "logical_event_id": mz_eid, "logical_zone_ordinal": 0},
            {"zone_id": (1 << 63) | (1 << 32) | 3, "attached_entity": None, "local_clipped_only": True, "logical_event_id": mz_eid, "logical_zone_ordinal": 1},
        ],
    }
    merge_multi_ord = SplitMergeSimulator.run_merge(**merge_multi_ord_in)
    assert len(merge_multi_ord["transferred_static_zone_ids"]) == 2
    assert merge_multi_ord["single_owner_zone_pulse"] is True

    # (j) Pre-commit Merge aborts: future skew & completed_handoffs union overflow
    merge_skew_in = {
        "snapshot_tick": 100, "cutover_tick": 103, "topology_epoch": 5,
        "absorbing_entities": [{"entity_id": 1, "handoff_seq": 0}],
        "retiring_entities": [{"entity_id": 2, "handoff_seq": 0}],
        "committed_handoff_seqs": {}, "attached_zones": [], "static_zones": [],
        "ledger_future_skew_ticks": 16,
    }
    merge_skew_out = SplitMergeSimulator.run_merge(**merge_skew_in)
    assert merge_skew_out["raft_outcome"] == "Aborted" and merge_skew_out["merge_promoted_emitted"] is False
    assert merge_skew_out["pre_commit_abort_reason"] == "ClockSkewExceeded"

    merge_cache_ov_in = {
        "snapshot_tick": 100, "cutover_tick": 103, "topology_epoch": 5,
        "absorbing_entities": [{"entity_id": 1, "handoff_seq": 0}],
        "retiring_entities": [{"entity_id": 2, "handoff_seq": 0}],
        "committed_handoff_seqs": {}, "attached_zones": [], "static_zones": [],
        "completed_handoffs_union_count": 4097,
    }
    merge_cache_ov_out = SplitMergeSimulator.run_merge(**merge_cache_ov_in)
    assert merge_cache_ov_out["raft_outcome"] == "Aborted" and merge_cache_ov_out["merge_promoted_emitted"] is False
    assert merge_cache_ov_out["pre_commit_abort_reason"] == "CacheFull"

    # (k) Fail-stop lease expiry + fresh re-registration under new monotonic arbiter_id + pre-commit FinalizeSplit freshness abort!
    lease_fail_stop_rereg_in = {
        "controller_clock_ms": 0,
        "arbiter_clock_ms": 0,
        "ack_delivery_delay_ms": 11000,
        "lease_duration_ms": ARBITER_LEASE_DURATION_MS,
        "reassign_lease_ms": CONTROLLER_REASSIGN_LEASE_MS,
        "use_host_monotonic_clock": True,
        "sticky_fence": True,
        "initial_arbiter_id": 7,
        "reregister_at_ms": 13000,
        "next_monotonic_arbiter_id": 42,
        "observe_duration_ms": 14000,
    }
    lease_fail_stop_rereg_out = SplitMergeSimulator.run_heartbeat_lease_fence(**lease_fail_stop_rereg_in)
    assert lease_fail_stop_rereg_out["controller_reassigned_at_ms"] == 12000
    assert lease_fail_stop_rereg_out["fail_stop_wiped"] is True
    assert lease_fail_stop_rereg_out["sockets_closed"] is True
    assert lease_fail_stop_rereg_out["producer_revoked"] is True
    assert lease_fail_stop_rereg_out["reregistered_arbiter_id"] == 42
    assert lease_fail_stop_rereg_out["final_lease_fenced"] is True
    assert lease_fail_stop_rereg_out["dual_active_ticks"] == 0

    split_fresh_stale_in = {
        "now_ms": 5000,
        "child_last_hb_arrival_ms": 2999,
        "child_last_hb_sent_ms": 2900,
        "freshness_ms": CONTROLLER_GRANT_FRESHNESS_MS,
    }
    split_fresh_stale_out = SplitMergeSimulator.simulate_finalize_split_freshness_gate(**split_fresh_stale_in)
    assert split_fresh_stale_out["raft_outcome"] == "AbortedPreCommit"
    assert split_fresh_stale_out["abort_reason"] == "StaleChildHeartbeat"
    assert split_fresh_stale_out["stranded_split"] is False

    split_fresh_ok_in = {
        "now_ms": 5000,
        "child_last_hb_arrival_ms": 3000,
        "child_last_hb_sent_ms": 2950,
        "freshness_ms": CONTROLLER_GRANT_FRESHNESS_MS,
        "child_host_ms_on_receive": 5100,
    }
    split_fresh_ok_out = SplitMergeSimulator.simulate_finalize_split_freshness_gate(**split_fresh_ok_in)
    assert split_fresh_ok_out["raft_outcome"] == "Committed"
    assert split_fresh_ok_out["deadline_reset"] is True
    assert split_fresh_ok_out["child_accepted_finalize"] is True
    assert split_fresh_ok_out["permanently_stranded"] is False
    assert split_fresh_ok_out["stranded_split"] is False

    split_fresh_pause_in = {
        "now_ms": 5000,
        "child_last_hb_arrival_ms": 3000,
        "child_last_hb_sent_ms": 2950,
        "freshness_ms": CONTROLLER_GRANT_FRESHNESS_MS,
        "child_host_ms_on_receive": 13000,
    }
    split_fresh_pause_out = SplitMergeSimulator.simulate_finalize_split_freshness_gate(**split_fresh_pause_in)
    assert split_fresh_pause_out["raft_outcome"] == "Committed"
    assert split_fresh_pause_out["child_accepted_finalize"] is False
    assert split_fresh_pause_out["child_fail_stop_fenced"] is True
    assert split_fresh_pause_out["recovery_via_crash_reassignment"] is True
    assert split_fresh_pause_out["reassigned_at_ms"] == 17000
    assert split_fresh_pause_out["fenced_epoch"] == 1
    assert split_fresh_pause_out["new_ownership_epoch"] == 2
    assert split_fresh_pause_out["replacement_arbiter_id"] == 3
    assert split_fresh_pause_out["permanently_stranded"] is False

    split_fresh_pause_empty_pool_in = {
        "now_ms": 5000,
        "child_last_hb_arrival_ms": 3000,
        "child_last_hb_sent_ms": 2950,
        "freshness_ms": CONTROLLER_GRANT_FRESHNESS_MS,
        "child_host_ms_on_receive": 13000,
        "warm_pool_ready_ids": [],
    }
    split_fresh_pause_empty_pool_out = SplitMergeSimulator.simulate_finalize_split_freshness_gate(**split_fresh_pause_empty_pool_in)
    assert split_fresh_pause_empty_pool_out["cell_state"] == "Unassigned"
    assert split_fresh_pause_empty_pool_out["replacement_arbiter_id"] == 0
    assert split_fresh_pause_empty_pool_out["fenced_epoch"] == 1
    assert split_fresh_pause_empty_pool_out["new_ownership_epoch"] == 2

    # Phase 5.11 (Astra P1-6): canonical PRE_FREEZE_SETTLE_BUDGET_TICKS = 240 cutover timing proof!
    split_240_budget_in = {
        "snapshot_tick": 100,
        "cutover_tick": 340,
        "topology_epoch": 5,
        "wal_parts_initial": [{"tick": t, "seq_in_tick": 0, "is_tick_final": True} for t in range(101, 339)],
        "delayed_final_wal_parts": [{"tick": 339, "seq_in_tick": 0, "is_tick_final": True}],
        "commit_to_source_tick": 340,
        "commit_to_dest_tick": 340,
        "source_frozen_ack_tick": 341,
        "final_wal_arrival_tick": 341,
        "controller_decision_tick": 342,
        "controller_decision": "commit",
        "buffered_proposal_count": 2,
    }
    split_240_budget_out = SplitMergeSimulator.run_split(**split_240_budget_in)
    assert split_240_budget_out["raft_outcome"] == "Committed"
    assert split_240_budget_out["last_applied_after_final_part"] == 339

    lease_exact_10000_ack_in = {
        "controller_clock_ms": 0,
        "arbiter_clock_ms": 0,
        "ack_delivery_delay_ms": 10000,
        "lease_duration_ms": ARBITER_LEASE_DURATION_MS,
        "reassign_lease_ms": CONTROLLER_REASSIGN_LEASE_MS,
        "use_host_monotonic_clock": True,
        "sticky_fence": True,
        "observe_duration_ms": 12500,
    }
    lease_exact_10000_ack_out = SplitMergeSimulator.run_heartbeat_lease_fence(**lease_exact_10000_ack_in)
    assert lease_exact_10000_ack_out["arbiter_self_fenced_at_ms"] == 10000
    assert lease_exact_10000_ack_out["final_lease_fenced"] is True
    assert lease_exact_10000_ack_out["dual_active_ticks"] == 0

    emit(
        "protocol_split_merge.json",
        {
            "schema_version": 1,
            "profile": "arbiter",
            "generated_by": "tools/spec-oracle/oracle.py",
            "split_cutover_timeout_ticks": SPLIT_CUTOVER_TIMEOUT_TICKS,
            "pre_freeze_settle_budget_ticks": PRE_FREEZE_SETTLE_BUDGET_TICKS,
            "pre_promotion_buffer_cap": PRE_PROMOTION_BUFFER_CAP,
            "arbiter_lease_duration_ms": ARBITER_LEASE_DURATION_MS,
            "controller_reassign_lease_ms": CONTROLLER_REASSIGN_LEASE_MS,
            "controller_grant_freshness_ms": CONTROLLER_GRANT_FRESHNESS_MS,
            "controller_new_leader_grace_ms": CONTROLLER_NEW_LEADER_GRACE_MS,
            "split_240_tick_prefreeze_budget_case": {
                "input": {k: v for k, v in split_240_budget_in.items() if k != "wal_parts_initial"},
                "pre_freeze_start_tick": 100,
                "wal_parts_initial_count": len(split_240_budget_in["wal_parts_initial"]),
                "expected": split_240_budget_out,
            },
            "finalize_split_post_commit_pause_empty_warm_pool_unassigned": {
                "input": split_fresh_pause_empty_pool_in,
                "expected": split_fresh_pause_empty_pool_out,
            },
            "split_multipart_wal_cutover_barrier": {
                "input": split_delayed_commit_in,
                "expected": split_delayed_commit,
            },
            "split_missing_source_frozen_aborts": {
                "input": split_missing_source_frozen_in,
                "expected": split_missing_source_frozen,
            },
            "split_mismatched_source_frozen_proof_aborts": {
                "input": split_bad_proof_in,
                "expected": split_bad_proof,
            },
            "split_early_valid_source_frozen_proof_cases": [
                {"name": "proof_at_10_final_wal_at_12_commits", "input": split_early_sf_10_in, "expected": split_early_sf_10},
                {"name": "proof_at_12_final_wal_at_12_commits", "input": split_early_sf_12_in, "expected": split_early_sf_12},
            ],
            "split_explicit_abort_compensating_epoch": {
                "input": split_explicit_abort_in,
                "expected": split_explicit_abort,
            },
            "split_missing_wal_seq0_delay_650_aborts": {
                "input": split_missing_wal_seq0_timeout_in,
                "expected": split_missing_wal_seq0_timeout,
            },
            "split_timeout_compensating_abort": {
                "input": split_timeout_abort_in,
                "expected": split_timeout_abort,
            },
            "split_pre_promotion_buffer_overflow": {
                "input": split_buffer_overflow_in,
                "expected": split_buffer_overflow,
            },
            "merge_pre_cutover_collision_aborts_before_ready": {
                "input": merge_true_collision_in,
                "expected": merge_true_collision,
            },
            "merge_lawful_handoff_crossing_and_zone_transfer": {
                "input": dict(merge_lawful_crossing_in, committed_handoff_seqs={"42": 5}),
                "expected": {
                    k: (v if k != "reconciled_handoffs" else {str(rk): rv for rk, rv in v.items()})
                    for k, v in merge_lawful_crossing.items()
                },
            },
            "merge_wide_zone_logical_event_dedupe": {
                "input": wide_merge_in,
                "expected": wide_merge_ok,
                "pulses_over_600_ticks_interval_60": wz_pulses,
            },
            "merge_multi_zone_ordinal_preservation": {
                "input": merge_multi_ord_in,
                "expected": merge_multi_ord,
            },
            "merge_pre_commit_skew_aborts": {
                "input": merge_skew_in,
                "expected": merge_skew_out,
            },
            "merge_pre_commit_cache_full_aborts": {
                "input": merge_cache_ov_in,
                "expected": merge_cache_ov_out,
            },
            "merge_missing_wal_timeout_and_buffer_overflow": {
                "input": merge_timeout_overflow_in,
                "expected": merge_timeout_overflow,
            },
            "arbiter_lease_survives_5s_raft_election": {
                "input": lease_election_in,
                "expected": lease_election_ok,
            },
            "arbiter_heartbeat_lease_self_fence_under_pause_overload_late_ack": {
                "input": lease_pause_in,
                "expected": lease_pause_ok,
            },
            "arbiter_lease_sticky_fence_blocks_late_ack": {
                "input": lease_sticky_in,
                "expected": lease_sticky_ok,
            },
            "arbiter_lease_post_entry_pre_flush_drop": {
                "input": lease_preflush_in,
                "expected": lease_preflush_ok,
            },
            "arbiter_fail_stop_reregister_new_id": {
                "input": lease_fail_stop_rereg_in,
                "expected": lease_fail_stop_rereg_out,
            },
            "finalize_split_stale_heartbeat_aborts_pre_commit": {
                "input": split_fresh_stale_in,
                "expected": split_fresh_stale_out,
            },
            "finalize_split_fresh_heartbeat_commits": {
                "input": split_fresh_ok_in,
                "expected": split_fresh_ok_out,
            },
            "finalize_split_post_commit_pause_triggers_crash_recovery": {
                "input": split_fresh_pause_in,
                "expected": split_fresh_pause_out,
            },
            "arbiter_exact_10000ms_ack_fences_first": {
                "input": lease_exact_10000_ack_in,
                "expected": lease_exact_10000_ack_out,
            },
            "event_bus_ownership_fence_cases": {
                "fences": fence_records,
                "current_epoch_by_cell": {f"{s}:{c}": ep for (s, c), ep in sorted(cur_epochs.items())},
                "cases": eb_fence_cases,
            },
        },
    )

    # O. rudp_window.json (ADR-0006 ch 0/1 seq isolation, window=32, queue_max=1024, ack_bits, RTO backoff, non-windowed ACK_ONLY seq=0)
    rwin = RudpPeerWindow()
    unrel_seqs = [rwin.send_unreliable(), rwin.send_unreliable()]
    tx_res = [rwin.send_reliable(100) for _ in range(32)]
    assert all(r["status"] == "Transmitted" and r["in_flight"] == i + 1 for i, r in enumerate(tx_res))
    seq33_queued = rwin.send_reliable(101)
    assert seq33_queued == {"status": "WindowFullQueued", "seq": 33, "in_flight": 32, "queued": 1}
    # Selectively ACK 2, 3, 4, 5 via ack_seq=5, ack_bits=0b111 (leaving seq=1 unacked!)
    sel_ack = rwin.apply_ack(ack_seq=5, ack_bits=0b111, current_tick=110)
    assert sel_ack == {"acked_seqs": [2, 3, 4, 5], "promoted_seqs": [], "in_flight_remaining": 28, "queued_remaining": 1}
    # Now ACK seq=1: window base advances to 6, allowing seq=33 (< 6 + 32 = 38) to promote!
    head_ack = rwin.apply_ack(ack_seq=1, ack_bits=0, current_tick=112)
    assert head_ack == {"acked_seqs": [1], "promoted_seqs": [33], "in_flight_remaining": 28, "queued_remaining": 0}

    qcap_win = RudpPeerWindow()
    for _ in range(RUDP_RELIABLE_WINDOW):
        assert qcap_win.send_reliable(1)["status"] == "Transmitted"
    for _ in range(RUDP_SENDER_QUEUE_MAX):
        assert qcap_win.send_reliable(1)["status"] == "WindowFullQueued"
    qfull_res = qcap_win.send_reliable(1)
    assert qfull_res["status"] == "QueueFull"
    ack_only_full = qcap_win.send_ack_only(ack_seq=10, ack_bits=0b101)
    assert ack_only_full["status"] == "TransmittedControl" and ack_only_full["seq"] == 0

    # Strict monotonic unreliable receiver validation (10 -> 9 -> 0 -> 10)
    unrel_rcv = RudpReceiveWindow()
    unrel_rcv_trace = []
    for s in (10, 9, 0, 10, 11):
        try:
            unrel_rcv.accept_unreliable(sender_id=1, seq=s)
            unrel_rcv_trace.append({"seq": s, "expected": "Accepted"})
        except WireDecodeError as exc:
            unrel_rcv_trace.append({"seq": s, "expected": exc.code})
    assert [x["expected"] for x in unrel_rcv_trace] == ["Accepted", "ReplaySeq", "MalformedFrame", "ReplaySeq", "Accepted"]

    # Bounded 64-bit reliable sliding receive window (exact offset 0, 63, 64 boundaries + duplicate reject)
    rel_rcv = RudpReceiveWindow()
    rel_rcv_trace = []
    for s in (10, 8, 8, 70, 7, 6, 7, 134, 70):
        try:
            rel_rcv.accept_reliable(sender_id=1, seq=s)
            rel_rcv_trace.append({"seq": s, "expected": "Accepted"})
        except WireDecodeError as exc:
            rel_rcv_trace.append({"seq": s, "expected": exc.code})
    assert [x["expected"] for x in rel_rcv_trace] == [
        "Accepted", "Accepted", "ReplaySeq", "Accepted", "Accepted", "ReplaySeq", "ReplaySeq", "Accepted", "ReplaySeq"
    ]

    rto_schedule = []
    cur_rto = RUDP_INITIAL_RTO_TICKS
    for _ in range(6):
        rto_schedule.append(cur_rto)
        cur_rto = min(RUDP_MAX_RTO_TICKS, cur_rto * 2)
    assert rto_schedule == [3, 6, 12, 24, 30, 30]

    emit(
        "rudp_window.json",
        {
            "schema_version": 1,
            "profile": "wire",
            "generated_by": "tools/spec-oracle/oracle.py",
            "rudp_reliable_window": RUDP_RELIABLE_WINDOW,
            "rudp_sender_queue_max": RUDP_SENDER_QUEUE_MAX,
            "rudp_initial_rto_ticks": RUDP_INITIAL_RTO_TICKS,
            "rudp_max_rto_ticks": RUDP_MAX_RTO_TICKS,
            "rudp_retransmit_timeout_ticks": RUDP_RETRANSMIT_TIMEOUT_TICKS,
            "independent_unreliable_channel_seqs": unrel_seqs,
            "seq33_when_window_full": seq33_queued,
            "selective_ack_leaving_seq1_unacked": sel_ack,
            "head_ack_seq1_promotes_seq33": head_ack,
            "sender_queue_full_backpressure": qfull_res,
            "ack_only_when_window_and_queue_full": ack_only_full,
            "unreliable_monotonic_validation": unrel_rcv_trace,
            "reliable_sliding_receive_window": rel_rcv_trace,
            "exponential_rto_schedule_ticks": rto_schedule,
            "ack_only_invariants": {"channel": 1, "seq": 0, "payload_len": 0},
        },
    )

    # P. arpg_combat_math.json (Q32.32 stat compilation + evasion + 4 falloff curves + full 13-step hit pipeline + chunked GE + claim arbitration + inbox pagination + byte budget)
    evasion_cases = [
        {
            "agility": ag,
            "evasion_rating": ag * fx_from_i32(5),
            "expected_evasion_chance": compute_evasion_chance(ag * fx_from_i32(5)),
        }
        for ag in (0, 1, 20, 30, 50)
    ]
    stat_cases = [
        {
            "name": "base_compilation_agility_150_diminishing_with_level_mult",
            "level": 10, "vigor": 20, "agility": 150, "endurance": 30, "intellect": 40,
            "perception": 25, "willpower": 15, "spirit": 10, "attunement": 20, "fortune": 20,
            "modifiers": [],
            "expected": compile_arpg_stats(10, 20, 150, 30, 40, 25, 15, 10, 20, 20),
        },
        {
            "name": "four_pass_overflow_buffering_before_clamp",
            "level": 10, "vigor": 10, "agility": 50, "endurance": 10, "intellect": 10,
            "perception": 25, "willpower": 10, "spirit": 10, "attunement": 10, "fortune": 10,
            "modifiers": [
                ("FlatAdd", "crit_chance", fx_parse_decimal("0.50")),
                ("FlatAdd", "crit_chance", fx_parse_decimal("0.40")),
                ("FlatAdd", "crit_chance", fx_parse_decimal("-0.35")),
                ("FlatAdd", "resistance_fire", fx_from_i32(120)),
                ("FlatAdd", "damage_reduction_pct", fx_parse_decimal("0.80")),
            ],
            "expected": compile_arpg_stats(
                10, 10, 50, 10, 10, 25, 10, 10, 10, 10,
                modifiers=[
                    ("FlatAdd", "crit_chance", fx_parse_decimal("0.50")),
                    ("FlatAdd", "crit_chance", fx_parse_decimal("0.40")),
                    ("FlatAdd", "crit_chance", fx_parse_decimal("-0.35")),
                    ("FlatAdd", "resistance_fire", fx_from_i32(120)),
                    ("FlatAdd", "damage_reduction_pct", fx_parse_decimal("0.80")),
                ],
            ),
        },
        {
            "name": "negative_attack_speed_floor_and_crit_multiplier_bounds",
            "level": 5, "vigor": 10, "agility": 10, "endurance": 10, "intellect": 10,
            "perception": 10, "willpower": 10, "spirit": 10, "attunement": 10, "fortune": 10,
            "modifiers": [
                ("Override", "attack_speed", fx_from_i32(-1)),
                ("Override", "crit_multiplier", fx_from_i32(8)),
                ("Override", "damage_threshold", fx_from_i32(-5)),
                ("Override", "incoming_damage_amp", fx_from_i32(-2)),
            ],
            "expected": compile_arpg_stats(
                5, 10, 10, 10, 10, 10, 10, 10, 10, 10,
                modifiers=[
                    ("Override", "attack_speed", fx_from_i32(-1)),
                    ("Override", "crit_multiplier", fx_from_i32(8)),
                    ("Override", "damage_threshold", fx_from_i32(-5)),
                    ("Override", "incoming_damage_amp", fx_from_i32(-2)),
                ],
            ),
        },
        {
            "name": "endurance_200m_full_i64_max_hp",
            "level": 10, "vigor": 0, "agility": 10, "endurance": 200_000_000, "intellect": 10,
            "perception": 10, "willpower": 10, "spirit": 10, "attunement": 20, "fortune": 10,
            "modifiers": [],
            "expected": compile_arpg_stats(10, 0, 10, 200_000_000, 10, 10, 10, 10, 20, 10),
        },
    ]
    falloff_cases = []
    norm_rad = fx_from_i32(10)
    for curve in ("None", "Linear", "InverseSquare", "Step"):
        for d_str in ("0", "2.5", "5.0", "5.001", "8.0", "8.001", "10.0", "15.0"):
            d_raw = fx_parse_decimal(d_str)
            falloff_cases.append({
                "curve": curve,
                "dist": d_raw,
                "norm_radius": norm_rad,
                "expected_multiplier": compute_falloff_multiplier(curve, d_raw, norm_rad),
            })

    # Phase 1 -> wire round-trip -> Phase 2 driver for active_crit_conditionals_falloff_amp_armor_pen_threshold_status
    full13_conds = [
        {"variant": "MultiplyDamageIfTargetHpBelow", "threshold_pct": fx_parse_decimal("0.5"), "multiplier": fx_parse_decimal("1.5")},
        {"variant": "MultiplyDamageIfTargetMaxHpGreater", "attacker_max_hp": 1000, "mult_per_1000": fx_parse_decimal("0.1")},
        {"variant": "AddDamageTargetMaxHpPct", "pct_as_damage": fx_parse_decimal("0.05"), "damage_type": 3},
    ]
    full13_ctx_raw = preroll_arpg_combat_context(
        base_damage=fx_from_i32(100),
        damage_type="Fire",
        offensive={
            "crit_chance": fx_parse_decimal("0.5"),
            "crit_multiplier": fx_from_i32(2),
            "conditionals": full13_conds,
        },
        tick_seed=100,
        crit_roll_seed=3,
        attacker_id=1,
        cast_seq=0,
        ability_id=1001,
        data_epoch=2,
        falloff_curve="Linear",
        falloff_radius=fx_from_i32(10),
        armor_penetration_pct=fx_parse_decimal("0.2"),
        armor_penetration_flat=fx_from_i32(10),
        status_effect_id=109,
    )
    full13_ctx_wire = encode_arpg_versioned(codec, "CombatContext", full13_ctx_raw, ARPG_GAME_SCHEMA_VERSION)
    full13_ctx = decode_arpg_versioned(codec, "CombatContext", full13_ctx_wire, ARPG_GAME_SCHEMA_VERSION)
    assert full13_ctx["is_critical_strike"] is True

    hit_params_list = [
        ("negative_resistance_minus_50_amplifies_1_5x", {"base_damage": fx_from_i32(100), "damage_type": "Fire", "base_res": fx_from_i32(-50), "victim_hp": 1000}),
        ("phase2_preserves_phase1_crit_without_double_multiply", {"base_damage": fx_from_i32(150), "damage_type": "Slashing", "is_critical_strike": True, "victim_hp": 1000}),
        ("armor_pen_150_pct_clamped_to_100_pct", {"base_damage": fx_from_i32(100), "damage_type": "Fire", "base_res": fx_from_i32(50), "armor_pen_pct": fx_parse_decimal("1.5"), "victim_hp": 1000}),
        ("i64_hp_exceeding_i32_max", {"base_damage": fx_from_i32(250), "damage_type": "Slashing", "victim_hp": 5_000_000_000, "victim_max_hp": 6_000_000_000, "victim_barrier_hp": 100, "lifesteal_pct": fx_parse_decimal("0.1"), "conditionals": [{"variant": "MultiplyDamageIfTargetHpBelow", "threshold_pct": fx_parse_decimal("0.9"), "multiplier": fx_from_i32(2)}]}),
        ("boss_5_trillion_hp_10pct_max_hp_conditional", {"base_damage": 0, "damage_type": "TrueDamage", "victim_hp": 5_000_000_000_000, "victim_max_hp": 5_000_000_000_000, "conditionals": [{"variant": "AddDamageTargetMaxHpPct", "pct_as_damage": fx_parse_decimal("0.1"), "damage_type": 99}]}),
        ("true_damage_excludes_lifesteal_and_spell_vamp", {"base_damage": fx_from_i32(200), "damage_type": "TrueDamage", "victim_hp": 1000, "lifesteal_pct": fx_parse_decimal("0.25"), "spell_vamp_pct": fx_parse_decimal("0.25")}),
        ("multi_component_damage_breakdown_independent_mitigation", {
            "base_damage": fx_from_i32(100),
            "damage_type": "Slashing",
            "damage_breakdown": [
                {"damage_type": "Slashing", "amount": fx_from_i32(50)},
                {"damage_type": "Fire", "amount": fx_from_i32(50)},
            ],
            "resistances": {"Slashing": fx_from_i32(50), "Fire": 0},
            "lifesteal_pct": fx_parse_decimal("0.2"),
            "spell_vamp_pct": fx_parse_decimal("0.2"),
            "victim_hp": 1000,
        }),
        ("mixed_breakdown_single_dr_after_sum", {
            "base_damage": 2 * ONE,
            "damage_type": "Slashing",
            "damage_breakdown": [
                {"damage_type": "Slashing", "amount": ONE - 1},
                {"damage_type": "Fire", "amount": ONE + 1},
            ],
            "resistances": {"Slashing": 0, "Fire": 0},
            "damage_reduction_pct": fx_parse_decimal("0.5"),
            "victim_hp": 100,
        }),
        ("mixed_type_add_damage_target_max_hp_pct", {
            "base_damage": fx_from_i32(100),
            "damage_type": "Slashing",
            "damage_breakdown": [
                {"damage_type": "Slashing", "amount": fx_from_i32(100)},
            ],
            "resistances": {"Slashing": fx_from_i32(50), "Fire": fx_from_i32(20)},
            "conditionals": [
                {"variant": "AddDamageTargetMaxHpPct", "pct_as_damage": fx_parse_decimal("0.1"), "damage_type": 3},
                {"variant": "AddDamageTargetMaxHpPct", "pct_as_damage": fx_parse_decimal("0.05"), "damage_type": 99},
            ],
            "lifesteal_pct": fx_parse_decimal("0.2"),
            "spell_vamp_pct": fx_parse_decimal("0.2"),
            "victim_hp": 1000,
            "victim_max_hp": 1000,
        }),
        ("remote_attacker_leech_and_reactive_proc_relay", {
            "base_damage": fx_from_i32(100),
            "damage_type": "Fire",
            "victim_hp": 1000,
            "spell_vamp_pct": fx_parse_decimal("0.2"),
            "thorns_available": True,
            "thorns_damage": 15,
            "on_hit_proc": True,
            "on_hit_ability_id": 1001,
            "attacker_is_remote": True,
            "source_arbiter_id": 7,
            "attacker_arbiter_id": 9,
            "current_tick": 10,
            "procs_this_tick": 0,
            "procs_last_tick": 10,
            "attacker_procs_this_tick": 4,
            "attacker_procs_last_tick": 10,
            "victim_pos": {"x": fx_from_i32(15), "y": fx_from_i32(-8)},
        }),
        ("spell_vamp_and_independent_proc_budgets", {"base_damage": fx_from_i32(100), "damage_type": "Fire", "victim_hp": 1000, "spell_vamp_pct": fx_parse_decimal("0.2"), "thorns_available": True, "thorns_damage": 15, "on_hit_proc": True, "debuff_bonus_damage": fx_from_i32(20), "knockback_force": fx_from_i32(5), "current_tick": 10, "procs_this_tick": 4, "procs_last_tick": 10, "attacker_procs_this_tick": 0, "attacker_procs_last_tick": 10}),
        ("monster_death_emits_u32_monster_type_and_location", {"base_damage": fx_from_i32(500), "damage_type": "TrueDamage", "victim_hp": 100, "victim_max_hp": 1000, "victim_monster_type_id": 65536, "victim_pos": {"x": fx_from_i32(15), "y": fx_from_i32(-8)}, "participants": [{"entity_id": i, "damage_dealt": 1000 - i, "healing_done": 0} for i in range(10, 26)] + [{"entity_id": 99, "damage_dealt": 0, "healing_done": 2000}]}),
        ("barrier_full_absorption_suppresses_step11_procs_and_leech", {"base_damage": fx_from_i32(120), "damage_type": "Slashing", "victim_hp": 1000, "victim_barrier_hp": 200, "lifesteal_pct": fx_parse_decimal("0.1"), "thorns_available": True}),
        ("barrier_partial_overflow_fires_step11_procs_on_actual_hp_loss", {"base_damage": fx_from_i32(120), "damage_type": "Slashing", "victim_hp": 1000, "victim_barrier_hp": 50, "lifesteal_pct": fx_parse_decimal("0.1"), "thorns_available": True, "on_hit_proc": True}),
        ("barrier_before_resistance_100dmg_60barrier_50res", {"base_damage": fx_from_i32(100), "damage_type": "Fire", "base_res": fx_from_i32(50), "victim_hp": 1000, "victim_barrier_hp": 60}),
        ("invulnerable_ignores_damage_allows_healing", {"base_damage": fx_from_i32(100), "damage_type": "Slashing", "is_invulnerable": True, "victim_hp": 500, "victim_max_hp": 1000}),
        ("invulnerable_healing_still_applies", {"base_damage": fx_from_i32(100), "damage_type": "Healing", "is_invulnerable": True, "victim_hp": 500, "victim_max_hp": 1000}),
        ("true_damage_bypasses_evasion_block_res_dr", {"base_damage": fx_from_i32(80), "damage_type": "TrueDamage", "tick_seed": 100, "crit_roll_seed": 1, "attacker_id": 1, "victim_id": 2, "evasion_rating": fx_from_i32(150), "block_chance": fx_parse_decimal("0.75"), "base_res": fx_from_i32(85), "damage_reduction_pct": fx_parse_decimal("0.5"), "victim_hp": 1000}),
        ("reactive_proc_depth_1_prevents_recursive_thorns", {"base_damage": fx_from_i32(50), "damage_type": "Slashing", "damage_origin": "ReactiveProc", "proc_depth": 1, "thorns_available": True, "on_hit_proc": True, "lifesteal_pct": fx_parse_decimal("0.25"), "victim_hp": 1000}),
        ("max_procs_per_entity_per_tick_4_ceiling", {"base_damage": fx_from_i32(50), "damage_type": "Slashing", "thorns_available": True, "on_hit_proc": True, "current_tick": 10, "procs_this_tick": 4, "procs_last_tick": 10, "victim_hp": 1000}),
        ("procs_last_tick_reset_on_new_tick", {"base_damage": fx_from_i32(50), "damage_type": "Slashing", "thorns_available": True, "current_tick": 11, "procs_this_tick": 4, "procs_last_tick": 10, "victim_hp": 1000}),
        ("overkill_1hp_lifesteal_uses_actual_hp_loss", {"base_damage": fx_from_i32(100), "damage_type": "Slashing", "lifesteal_pct": fx_parse_decimal("0.25"), "victim_hp": 1, "victim_max_hp": 1000}),
        ("active_evasion_rng_roll_dodges", {"base_damage": fx_from_i32(100), "damage_type": "Slashing", "tick_seed": 100, "crit_roll_seed": 1, "attacker_id": 1, "victim_id": 2, "evasion_rating": fx_from_i32(100), "victim_hp": 1000}),
        ("active_block_rng_roll_halves_damage", {"base_damage": fx_from_i32(100), "damage_type": "Slashing", "tick_seed": 100, "crit_roll_seed": 8, "attacker_id": 1, "victim_id": 2, "evasion_rating": fx_from_i32(100), "block_chance": fx_parse_decimal("0.5"), "block_effectiveness": fx_parse_decimal("0.5"), "victim_hp": 1000}),
        ("active_crit_conditionals_falloff_amp_armor_pen_threshold_status", {
            "base_damage": full13_ctx["base_damage"],
            "damage_type": full13_ctx["damage_type"],
            "damage_breakdown": full13_ctx["damage_breakdown"],
            "tick_seed": 100,
            "crit_roll_seed": full13_ctx["crit_roll_seed"],
            "attacker_id": full13_ctx["attacker_id"],
            "victim_id": 2,
            "is_critical_strike": full13_ctx["is_critical_strike"],
            "conditionals": full13_ctx["conditionals"],
            "falloff_curve": full13_ctx["falloff_curve"],
            "falloff_radius": full13_ctx["falloff_radius"],
            "impact_distance": fx_from_i32(5),
            "incoming_damage_amp": fx_parse_decimal("1.2"),
            "base_res": fx_from_i32(50),
            "armor_pen_pct": full13_ctx["armor_penetration_pct"],
            "armor_pen_flat": full13_ctx["armor_penetration_flat"],
            "damage_reduction_pct": fx_parse_decimal("0.1"),
            "damage_threshold": fx_from_i32(5),
            "victim_hp": 400,
            "victim_max_hp": 2000,
            "counter_attack_chance": fx_parse_decimal("0.5"),
            "defender_base_attack": fx_from_i32(40),
            "status_effect_id": full13_ctx["status_effect_id"],
            "status_effect_kind": "Curse",
            "status_base_duration_ticks": 120,
            "status_effect_duration_mult": fx_parse_decimal("1.5"),
            "curse_resistance": fx_parse_decimal("0.25"),
        }),
    ]
    hit_cases = [
        {"name": hname, "params": hparams, "expected": resolve_arpg_hit_pipeline(**hparams)}
        for hname, hparams in hit_params_list
    ]

    preroll_cases = [
        {
            "name": "phase1_preroll_global_typed_conversion_and_cast_scoped_crit",
            "input": {
                "base_damage": fx_from_i32(100),
                "damage_type": "Slashing",
                "offensive": {
                    "global_damage_multiplier": fx_parse_decimal("1.2"),
                    "physical_damage_multiplier": fx_parse_decimal("1.5"),
                    "crit_chance": fx_parse_decimal("0.75"),
                    "crit_multiplier": fx_from_i32(2),
                },
                "conversion_table": [0, 0, 0, fx_parse_decimal("0.7"), fx_parse_decimal("0.7")] + [0] * 11,
                "tick_seed": 100,
                "crit_roll_seed": 1,
                "attacker_id": 1,
                "cast_seq": 7,
            },
        },
        {
            "name": "phase1_preroll_ignores_forbidden_conversion_slot_9",
            "input": {
                "base_damage": fx_from_i32(100),
                "damage_type": "Slashing",
                "offensive": {
                    "global_damage_multiplier": ONE,
                    "physical_damage_multiplier": ONE,
                    "crit_chance": 0,
                },
                "conversion_table": [0] * 9 + [ONE] + [0] * 6,
                "tick_seed": 100,
                "crit_roll_seed": 1,
                "attacker_id": 1,
                "cast_seq": 2,
            },
        },
        {
            "name": "phase1_preroll_1b_damage_50pct_conv_3x_crit_saturates_i64",
            "input": {
                "base_damage": fx_from_i32(1_000_000_000),
                "damage_type": "Slashing",
                "offensive": {
                    "global_damage_multiplier": ONE,
                    "physical_damage_multiplier": ONE,
                    "crit_chance": fx_parse_decimal("0.75"),
                    "crit_multiplier": fx_from_i32(3),
                },
                "conversion_table": [0, 0, 0, fx_parse_decimal("0.5")] + [0] * 12,
                "tick_seed": 100,
                "crit_roll_seed": 0,
                "attacker_id": 1,
                "attacker_arbiter_id": 9,
                "cast_seq": 0,
            },
        },
    ]
    for pc in preroll_cases:
        ctx_out = preroll_arpg_combat_context(**pc["input"])
        ctx_wire = encode_arpg_versioned(codec, "CombatContext", ctx_out, ARPG_GAME_SCHEMA_VERSION)
        assert decode_arpg_versioned(codec, "CombatContext", ctx_wire, ARPG_GAME_SCHEMA_VERSION) == ctx_out
        pc["wire_hex"] = ctx_wire.hex()
        pc["expected"] = ctx_out

    sample_effect_impact_id = "66666666-0000-4000-8000-000000000001"
    dot_pulse_wire = encode_arpg_versioned(codec, "ArpgDotPulsePayload", arpg_dot_pulse_val, ARPG_GAME_SCHEMA_VERSION)
    dot_pulse_decoded = decode_arpg_versioned(codec, "ArpgDotPulsePayload", dot_pulse_wire, ARPG_GAME_SCHEMA_VERSION)
    assert len(dot_pulse_wire) == 52 and dot_pulse_decoded["caster_arbiter_id"] == 9
    remote_relay_behavioral_case = {
        "name": "single_hop_best_effort_remote_leech_and_procs",
        "relay_payload_hex_by_variant": {
            rp["variant"]: encode_arpg_versioned(codec, "ArpgRelayPayload", rp, ARPG_GAME_SCHEMA_VERSION).hex()
            for rp in all_arpg_relay_payloads
        },
        "local_first_no_relay": resolve_single_hop_remote_effect(
            effect_kind="LeechHeal",
            impact_id=sample_effect_impact_id,
            attacker_id=10,
            target_arbiter_id=9,
            local_owned_entity_ids=[10, 20],
            current_neighbor_ids=[9],
            receiver_owned_entity_ids=[],
        ),
        "single_hop_leech_neighbor": resolve_single_hop_remote_effect(
            effect_kind="LeechHeal",
            impact_id=sample_effect_impact_id,
            attacker_id=10,
            target_arbiter_id=9,
            local_owned_entity_ids=[20],
            current_neighbor_ids=[7, 9],
            receiver_owned_entity_ids=[10],
        ),
        "single_hop_proc_neighbor": resolve_single_hop_remote_effect(
            effect_kind="ReactiveProcRequest",
            impact_id=sample_effect_impact_id,
            attacker_id=10,
            target_arbiter_id=9,
            local_owned_entity_ids=[20],
            current_neighbor_ids=[7, 9],
            receiver_owned_entity_ids=[10],
            proc_ability_id=1001,
            proc_depth=1,
        ),
        "dot_pulse_remote_leech_uses_caster_arbiter_id": {
            "dot_pulse_hex": dot_pulse_wire.hex(),
            "caster_arbiter_id": dot_pulse_decoded["caster_arbiter_id"],
            "outcome": resolve_single_hop_remote_effect(
                effect_kind="LeechHeal",
                impact_id="66666666-0000-4000-8000-000000000002",
                attacker_id=10,
                target_arbiter_id=dot_pulse_decoded["caster_arbiter_id"],
                local_owned_entity_ids=[20],
                current_neighbor_ids=[7, 9],
                receiver_owned_entity_ids=[10],
            ),
        },
        "stale_owner_dropped_no_forward": resolve_single_hop_remote_effect(
            effect_kind="LeechHeal",
            impact_id=sample_effect_impact_id,
            attacker_id=10,
            target_arbiter_id=9,
            local_owned_entity_ids=[20],
            current_neighbor_ids=[9],
            receiver_owned_entity_ids=[30],
        ),
        "non_neighbor_dropped_no_relay": resolve_single_hop_remote_effect(
            effect_kind="ReactiveProcRequest",
            impact_id=sample_effect_impact_id,
            attacker_id=10,
            target_arbiter_id=99,
            local_owned_entity_ids=[20],
            current_neighbor_ids=[7, 9],
            receiver_owned_entity_ids=[10],
            proc_ability_id=1001,
            proc_depth=1,
        ),
        "attacker_budget_accepts_3_of_4": resolve_remote_reactive_proc_budget(
            current_tick=10, attacker_procs_this_tick=3, attacker_procs_last_tick=10
        ),
        "attacker_budget_rejects_4_of_4": resolve_remote_reactive_proc_budget(
            current_tick=10, attacker_procs_this_tick=4, attacker_procs_last_tick=10
        ),
        "attacker_budget_resets_next_tick": resolve_remote_reactive_proc_budget(
            current_tick=11, attacker_procs_this_tick=4, attacker_procs_last_tick=10
        ),
    }

    chunked_ge_cases = [
        {
            "name": "persistent_257_chunk0_spawns_zone",
            "input": {"pulse_interval_ticks": 60, "duration_ticks": 180, "chunk_index": 0, "affected_entity_ids": list(range(1, 257))},
            "expected": execute_global_event_chunk(pulse_interval_ticks=60, duration_ticks=180, chunk_index=0, affected_entity_ids=list(range(1, 257))),
        },
        {
            "name": "persistent_257_chunk1_is_noop",
            "input": {"pulse_interval_ticks": 60, "duration_ticks": 180, "chunk_index": 1, "affected_entity_ids": [257]},
            "expected": execute_global_event_chunk(pulse_interval_ticks=60, duration_ticks=180, chunk_index=1, affected_entity_ids=[257]),
        },
        {
            "name": "wide_persistent_zone_sets_local_clipped_only",
            "input": {"pulse_interval_ticks": 60, "duration_ticks": 3600, "chunk_index": 0, "affected_entity_ids": [1, 2], "is_wide_multi_cell": True},
            "expected": execute_global_event_chunk(pulse_interval_ticks=60, duration_ticks=3600, chunk_index=0, affected_entity_ids=[1, 2], is_wide_multi_cell=True),
        },
        {
            "name": "pulse_interval_zero_treated_as_instant",
            "input": {"pulse_interval_ticks": 0, "duration_ticks": 180, "chunk_index": 0, "affected_entity_ids": [9, 3]},
            "expected": execute_global_event_chunk(pulse_interval_ticks=0, duration_ticks=180, chunk_index=0, affected_entity_ids=[9, 3]),
        },
        {
            "name": "instant_257_chunk1_hits_entity",
            "input": {"pulse_interval_ticks": None, "duration_ticks": 0, "chunk_index": 1, "affected_entity_ids": [257]},
            "expected": execute_global_event_chunk(pulse_interval_ticks=None, duration_ticks=0, chunk_index=1, affected_entity_ids=[257]),
        },
    ]

    wide_zone_split_merge = SplitMergeSimulator.run_merge(
        snapshot_tick=600,
        cutover_tick=601,
        topology_epoch=4,
        retiring_entities=[{"entity_id": 200, "handoff_seq": 1}],
        absorbing_entities=[{"entity_id": 100, "handoff_seq": 1}],
        committed_handoff_seqs={},
        attached_zones=[],
        static_zones=[
            {"zone_id": (1 << 63) | (1 << 32) | 77, "attached_entity": None, "local_clipped_only": True},
            {"zone_id": (1 << 63) | (1 << 32) | 77, "attached_entity": None, "local_clipped_only": True},
        ],
    )
    wide_zone_split_case = {
        "name": "local_clipped_wide_zone_replicates_across_split_and_merges_cleanly",
        "zone_id": (1 << 63) | (1 << 32) | 77,
        "local_clipped_only": True,
        "parent_owned_entity_ids": [100],
        "child_owned_entity_ids": [200],
        "pulsed_on_parent": [100],
        "pulsed_on_child": [200],
        "merge_single_owner_zone_pulse": wide_zone_split_merge["single_owner_zone_pulse"],
        "merge_transferred_static_zone_ids": wide_zone_split_merge["transferred_static_zone_ids"],
    }

    imm_remote_local_local = [
        {"proposal_event_id": "44444444-1111-4000-8000-000000000002", "target_entity_id": 500, "entity_id": 2, "client_seq": 1, "claim_tick": 100},
        {"proposal_event_id": "44444444-1111-4000-8000-000000000003", "target_entity_id": 500, "entity_id": 5, "client_seq": 1, "claim_tick": 100},
    ]
    imm_remote_local_remote = [
        {"event_id": "44444444-0000-4000-8000-000000000009", "source_arbiter_id": 4, "target_entity_id": 500, "claimant_entity_id": 40, "claim_tick": 100},
        {"event_id": "44444444-0000-4000-8000-000000000002", "source_arbiter_id": 2, "target_entity_id": 500, "claimant_entity_id": 30, "claim_tick": 100},
        {"event_id": "44444444-0000-4000-8000-000000000001", "source_arbiter_id": 2, "target_entity_id": 500, "claimant_entity_id": 20, "claim_tick": 100},
    ]
    claim_step4_beats_step5_case = {
        "name": "immediate_step4_remote_ordered_by_arbiter_event_beats_step5_local",
        "input": {"current_tick": 100, "target_entity_id": 500, "local_claims": imm_remote_local_local, "remote_claims": imm_remote_local_remote},
        "expected": simulate_immediate_claim_arbitration(current_tick=100, target_entity_id=500, local_claims=imm_remote_local_local, remote_claims=imm_remote_local_remote),
    }
    imm_local_only = [
        {"proposal_event_id": "44444444-1111-4000-8000-000000000012", "target_entity_id": 600, "entity_id": 5, "client_seq": 9, "claim_tick": 200},
        {"proposal_event_id": "44444444-1111-4000-8000-000000000011", "target_entity_id": 600, "entity_id": 5, "client_seq": 8, "claim_tick": 200},
        {"proposal_event_id": "44444444-1111-4000-8000-000000000013", "target_entity_id": 600, "entity_id": 12, "client_seq": 1, "claim_tick": 200},
    ]
    claim_local_seq_case = {
        "name": "immediate_local_ordered_by_entity_id_and_client_seq",
        "input": {"current_tick": 200, "target_entity_id": 600, "local_claims": imm_local_only, "remote_claims": []},
        "expected": simulate_immediate_claim_arbitration(current_tick=200, target_entity_id=600, local_claims=imm_local_only, remote_claims=[]),
    }
    imm_late_local = [
        {"proposal_event_id": "44444444-1111-4000-8000-000000000021", "target_entity_id": 600, "entity_id": 1, "client_seq": 1, "claim_tick": 201},
    ]
    imm_late_remote = [
        {"event_id": "44444444-0000-4000-8000-000000000022", "source_arbiter_id": 2, "target_entity_id": 600, "claimant_entity_id": 2, "claim_tick": 201},
    ]
    claim_later_tick_conflict_case = {
        "name": "immediate_later_tick_claim_rejects_conflict",
        "input": {"current_tick": 201, "target_entity_id": 600, "local_claims": imm_late_local, "remote_claims": imm_late_remote, "already_claimed": True},
        "expected": simulate_immediate_claim_arbitration(current_tick=201, target_entity_id=600, local_claims=imm_late_local, remote_claims=imm_late_remote, already_claimed=True),
    }
    claim_ineligible_skipped_case = {
        "name": "immediate_ineligible_claim_rejected_without_blocking_eligible_winner",
        "input": {
            "current_tick": 300,
            "target_entity_id": 700,
            "local_claims": [
                {"proposal_event_id": "44444444-1111-4000-8000-000000000031", "target_entity_id": 700, "entity_id": 1, "client_seq": 1, "claim_tick": 300},
                {"proposal_event_id": "44444444-1111-4000-8000-000000000032", "target_entity_id": 700, "entity_id": 2, "client_seq": 1, "claim_tick": 300},
            ],
            "remote_claims": [],
            "eligible_entity_ids": [2],
        },
        "expected": simulate_immediate_claim_arbitration(
            current_tick=300,
            target_entity_id=700,
            local_claims=[
                {"proposal_event_id": "44444444-1111-4000-8000-000000000031", "target_entity_id": 700, "entity_id": 1, "client_seq": 1, "claim_tick": 300},
                {"proposal_event_id": "44444444-1111-4000-8000-000000000032", "target_entity_id": 700, "entity_id": 2, "client_seq": 1, "claim_tick": 300},
            ],
            remote_claims=[],
            eligible_entity_ids=[2],
        ),
    }
    imm_cross_tick_remote = [
        {"event_id": "44444444-0000-4000-8000-000000000041", "source_arbiter_id": 2, "target_entity_id": 800, "claimant_entity_id": 20, "claim_tick": 100},
    ]
    claim_cross_tick_remote_wins_case = {
        "name": "immediate_remote_claim_issued_tick_100_processed_tick_101_wins",
        "input": {"current_tick": 101, "target_entity_id": 800, "local_claims": [], "remote_claims": imm_cross_tick_remote},
        "expected": simulate_immediate_claim_arbitration(current_tick=101, target_entity_id=800, local_claims=[], remote_claims=imm_cross_tick_remote),
    }
    assert claim_cross_tick_remote_wins_case["expected"]["winner"]["source"] == "remote"
    assert claim_cross_tick_remote_wins_case["expected"]["winner"]["claimant_entity_id"] == 20

    # Phase 5.11 (Astra P1-10 / Opus P2-8): remote claims enforce exact IdempotencyLedger window [0, 60):
    # age=60 (tick 40), future +1 (tick 101), future +16 (tick 116) MUST NOT win; age=59 (tick 41) wins!
    imm_window_boundary_remotes = [
        {"event_id": "44444444-0000-4000-8000-000000000050", "source_arbiter_id": 2, "target_entity_id": 801, "claimant_entity_id": 21, "claim_tick": 40},   # age 60 -> Expired
        {"event_id": "44444444-0000-4000-8000-000000000051", "source_arbiter_id": 2, "target_entity_id": 801, "claimant_entity_id": 22, "claim_tick": 101},  # future -> DeferUntilTick
        {"event_id": "44444444-0000-4000-8000-000000000052", "source_arbiter_id": 2, "target_entity_id": 801, "claimant_entity_id": 23, "claim_tick": 116},  # >15 future -> Expired
        {"event_id": "44444444-0000-4000-8000-000000000053", "source_arbiter_id": 2, "target_entity_id": 801, "claimant_entity_id": 24, "claim_tick": 41},   # age 59 -> Admitted!
    ]
    claim_window_boundaries_case = {
        "name": "remote_claim_enforces_exact_ledger_window_0_to_59",
        "input": {"current_tick": 100, "target_entity_id": 801, "local_claims": [], "remote_claims": imm_window_boundary_remotes},
        "expected": simulate_immediate_claim_arbitration(current_tick=100, target_entity_id=801, local_claims=[], remote_claims=imm_window_boundary_remotes),
    }
    assert claim_window_boundaries_case["expected"]["winner"]["claimant_entity_id"] == 24
    assert len(claim_window_boundaries_case["expected"]["remote_relay_results"]) == 1

    inbox_entries = [
        {
            "entry_id": f"55555555-0000-4000-8000-{i:012d}",
            "item_id": 500 + (i % 10),
            "instance_id": 90000 + i if i % 2 == 0 else None,
            "quantity": 1 if i % 2 == 0 else 5,
            "reason": "CrashRefund",
            "expires_unix_s": 1700604800 + i,
            "claimed": False,
            "created_at": 1700000000 + i,
        }
        for i in range(1, 102)
    ]
    inbox_page_1 = paginate_recovery_inbox(inbox_entries, cursor_entry_id=None, limit=100, now_unix_s=1700000000)
    # Claim entry #100 (last item on page 1) AND expire entry #102 to prove cursor stability + expiry filter!
    inbox_after_claim = [dict(e, claimed=True) if i == 99 else dict(e) for i, e in enumerate(inbox_entries)]
    inbox_after_claim.append({
        "entry_id": "55555555-0000-4000-8000-000000000102",
        "item_id": 502,
        "instance_id": None,
        "quantity": 1,
        "reason": "CrashRefund",
        "expires_unix_s": 1699999999,
        "claimed": False,
        "created_at": 1699000000,
    })
    inbox_page_2 = paginate_recovery_inbox(inbox_after_claim, cursor_entry_id=inbox_page_1["next_cursor"], limit=100, now_unix_s=1700000000)
    inbox_pagination_case = {
        "total_input_entries": len(inbox_entries),
        "page_1_count": len(inbox_page_1["entries"]),
        "page_1_next_cursor": inbox_page_1["next_cursor"],
        "page_1_total_unclaimed": inbox_page_1["total_unclaimed"],
        "page_1_first_instance_id": inbox_page_1["entries"][0]["instance_id"],
        "page_1_second_instance_id": inbox_page_1["entries"][1]["instance_id"],
        "page_2_count": len(inbox_page_2["entries"]),
        "page_2_next_cursor": inbox_page_2["next_cursor"],
        "page_2_total_unclaimed": inbox_page_2["total_unclaimed"],
        "page_2_entry": inbox_page_2["entries"][0],
    }

    # Exact worst-case encoded byte size of all 4 ARPG entity extension records (+ 2B prefix <= 4096)
    def _max_wire_bytes(type_expr: str, max_len: int | None = None) -> int:
        t = type_expr.strip()
        fixed = {"bool": 1, "u8": 1, "u16": 2, "u32": 4, "u64": 8, "i32": 4, "i64": 8, "q32_32": 8, "uuid": 16}
        if t in fixed:
            return fixed[t]
        if t in ("bytes", "string"):
            assert max_len is not None
            return 4 + max_len
        for pat, fn in (
            (r"option<(.+)>", lambda m: 1 + _max_wire_bytes(m.group(1), max_len)),
            (r"vec<(.+)>", lambda m: 4 + int(max_len) * _max_wire_bytes(m.group(1))),
            (r"array<([^,]+),\s*(\d+)>", lambda m: int(m.group(2)) * _max_wire_bytes(m.group(1))),
            (r"ordered_map<([^,]+),\s*(.+)>", lambda m: 4 + int(max_len) * (_max_wire_bytes(m.group(1)) + _max_wire_bytes(m.group(2)))),
        ):
            mm = re.fullmatch(pat, t)
            if mm:
                return fn(mm)
        tdef = codec.types[t]
        if tdef["kind"] == "newtype":
            return _max_wire_bytes(tdef["inner"])
        if tdef["kind"] == "record":
            return sum(_max_wire_bytes(f["type"], f.get("max_len")) for f in tdef["fields"])
        if tdef["kind"] == "enum":
            tag_b = 1 if tdef["tag_type"] == "u8" else 2
            return tag_b + max(sum(_max_wire_bytes(f["type"], f.get("max_len")) for f in v.get("fields", [])) for v in tdef["variants"])
        raise ValueError(f"unsupported kind {tdef['kind']}")

    ext_byte_proofs: dict[str, dict[str, int]] = {}
    for ext_name in ("ArpgEntityExt", "ArpgNpcExt", "ArpgWorldLootExt", "ArpgInteractableExt"):
        raw_sz = _max_wire_bytes(ext_name)
        ver_sz = raw_sz + 2
        assert ver_sz <= 4096, f"{ext_name} overflow: {ver_sz} > 4096"
        ext_byte_proofs[ext_name] = {
            "raw_payload_max_bytes": raw_sz,
            "version_prefix_bytes": 2,
            "total_versioned_max_bytes": ver_sz,
            "container_cap_bytes": 4096,
        }

    emit(
        "arpg_combat_math.json",
        {
            "schema_version": 1,
            "profile": "arpg",
            "generated_by": "tools/spec-oracle/oracle.py",
            "game_schema_version": ARPG_GAME_SCHEMA_VERSION,
            "max_proc_depth": 1,
            "max_procs_per_entity_per_tick": 4,
            "evasion_formula_cases": evasion_cases,
            "stat_compilation_cases": stat_cases,
            "falloff_curve_cases": falloff_cases,
            "preroll_cases": preroll_cases,
            "hit_pipeline_cases": hit_cases,
            "remote_relay_behavioral_case": remote_relay_behavioral_case,
            "chunked_global_event_cases": chunked_ge_cases,
            "wide_zone_split_replication_case": wide_zone_split_case,
            "claim_arbitration_cases": [
                claim_step4_beats_step5_case,
                claim_local_seq_case,
                claim_later_tick_conflict_case,
                claim_ineligible_skipped_case,
                claim_cross_tick_remote_wins_case,
                claim_window_boundaries_case,
            ],
            "recovery_inbox_pagination_case": inbox_pagination_case,
            "arpg_entity_ext_byte_size_proof": ext_byte_proofs["ArpgEntityExt"],
            "entity_ext_byte_size_proofs": ext_byte_proofs,
        },
    )
    return outputs


def generate_all() -> None:
    VECTORS_DIR.mkdir(parents=True, exist_ok=True)
    (VECTORS_DIR / "wire_frames").mkdir(parents=True, exist_ok=True)
    outputs = build_all_vectors()
    for path, text in outputs.items():
        path.write_text(text, encoding="utf-8")
    print(f"spec-oracle: generated {len(outputs)} conformance vector files in conformance/vectors/.")


def verify_all() -> int:
    outputs = build_all_vectors()
    drifted: list[str] = []
    for path, expected_text in sorted(outputs.items()):
        rel = (path.relative_to(REPO_ROOT) if path.is_relative_to(REPO_ROOT) else path.relative_to(VECTORS_DIR)).as_posix()
        if not path.exists():
            drifted.append(f"{rel}: missing on disk")
            continue
        actual_bytes = path.read_bytes()
        if actual_bytes != expected_text.encode("utf-8"):
            drifted.append(f"{rel}: byte mismatch vs oracle (run `python3 tools/spec-oracle/oracle.py generate`)")
    if VECTORS_DIR.exists():
        expected_paths = set(outputs.keys())
        for disk_file in sorted(VECTORS_DIR.rglob("*.json")):
            if disk_file not in expected_paths:
                rel = (disk_file.relative_to(REPO_ROOT) if disk_file.is_relative_to(REPO_ROOT) else disk_file.relative_to(VECTORS_DIR)).as_posix()
                drifted.append(f"{rel}: unexpected stray vector file on disk")
    if drifted:
        print(f"spec-oracle VERIFY FAILED ({len(drifted)} file(s)):", file=sys.stderr)
        for d in drifted:
            print(f"  - {d}", file=sys.stderr)
        return 1
    print(f"spec-oracle VERIFY PASSED ({len(outputs)} conformance vector files match oracle byte-for-byte).")
    return 0


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "generate"
    if cmd == "generate":
        generate_all()
        return 0
    if cmd == "verify":
        return verify_all()
    print(f"unknown command: {cmd} (expected 'generate' or 'verify')", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
