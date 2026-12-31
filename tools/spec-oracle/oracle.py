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
     (ADR-0004 + ADR-0006 63-byte RUDP HMAC-SHA256 framing, strict ordered_map uniqueness).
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
from dataclasses import dataclass, field
from typing import Any

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SCHEMAS_DIR = REPO_ROOT / "spec" / "schemas"
VECTORS_DIR = REPO_ROOT / "conformance" / "vectors"
VERSION_FILE = REPO_ROOT / "spec" / "VERSION"
WIRE_VERSION = int(yaml.safe_load(VERSION_FILE.read_text(encoding="utf-8"))["wire_protocol_version"])

I64_MIN = -(1 << 63)
I64_MAX = (1 << 63) - 1
I32_MIN = -(1 << 31)
I32_MAX = (1 << 31) - 1
ONE = 1 << 32
PI_Q32 = 13493037705
HALF_PI_Q32 = 6746518852
TWO_PI_Q32 = 26986075409
MAX_FUTURE_SKEW_TICKS = 15
FRAME_BUDGET_US = 16666
SYNC_HEARTBEAT_INTERVAL_TICKS = 6  # 10 Hz canonical cadence (metronome.md §3)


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

@dataclass
class LedgerBucket:
    capacity: int
    entries: set[tuple[str, int]] = field(default_factory=set)
    saturated_fail_closed: bool = False

    def clear(self) -> None:
        self.entries.clear()
        self.saturated_fail_closed = False

    def try_insert(self, key: tuple[str, int]) -> str:
        # Duplicate check ALWAYS precedes capacity/saturation rejection.
        if key in self.entries:
            return "Duplicate"
        if self.saturated_fail_closed or len(self.entries) >= self.capacity:
            self.saturated_fail_closed = True
            return "Overflow"
        self.entries.add(key)
        return "Inserted"


class IdempotencyLedger:
    def __init__(self, horizon: int = 60, bucket_capacity: int = 4) -> None:
        self.horizon = horizon
        self.bucket_capacity = bucket_capacity
        self.buckets = [LedgerBucket(bucket_capacity) for _ in range(horizon)]
        # Bounded per-tick future staging buckets (at most MAX_FUTURE_SKEW_TICKS=15 slots, MEM-01)
        self.deferred_buckets: dict[int, LedgerBucket] = {}
        # Per-entity fail-closed saturation latches (entity_id -> expires_at_tick)
        self.entity_saturation_latches: dict[int, int] = {}
        self.overflow_drop_count = 0
        self.merge_overflow_drop_count = 0

    def on_tick_start(self, current_tick: int) -> None:
        self.buckets[current_tick % self.horizon].clear()
        # Prune expired per-entity handoff saturation latches (idempotency-ledger.md §3.2)
        expired_entities = [eid for eid, exp in self.entity_saturation_latches.items() if exp <= current_tick]
        for eid in expired_entities:
            del self.entity_saturation_latches[eid]
        # Drain bounded deferred future imports AFTER clearing the expiring slot
        due_ticks = sorted(t for t in self.deferred_buckets if t <= current_tick)
        for btick in due_ticks:
            staged = self.deferred_buckets.pop(btick)
            self.merge_bucket_snapshot(
                current_tick, btick, sorted(staged.entries), source_saturated=staged.saturated_fail_closed
            )

    def try_record(self, current_tick: int, impact_tick: int, impact_id: str, target_id: int) -> str:
        if impact_tick > current_tick:
            if (impact_tick - current_tick) > MAX_FUTURE_SKEW_TICKS:
                return "Expired"
            return "DeferUntilTick"
        if (current_tick - impact_tick) >= self.horizon:
            return "Expired"
        bucket = self.buckets[impact_tick % self.horizon]
        key = (impact_id, target_id)
        # 1. Duplicate ALWAYS precedes per-entity or bucket saturation rejection
        if key in bucket.entries:
            return "Duplicate"
        # 2. Per-entity handoff saturation latch (isolated strictly to target_id)
        exp = self.entity_saturation_latches.get(target_id)
        if exp is not None and current_tick < exp:
            self.overflow_drop_count += 1
            return "Overflow"
        # 3. Bucket capacity / global bucket saturation
        res = bucket.try_insert(key)
        if res == "Overflow":
            self.overflow_drop_count += 1
        return res

    def merge_bucket_snapshot(
        self,
        current_tick: int,
        bucket_tick: int,
        entries: list[tuple[str, int]],
        source_saturated: bool = False,
    ) -> dict[str, Any]:
        # Bounded future-tick guard: stage into per-tick bounded deferred bucket (<=15 ticks, <=capacity each)
        if bucket_tick > current_tick:
            if (bucket_tick - current_tick) > MAX_FUTURE_SKEW_TICKS:
                return {"imported": 0, "duplicates": 0, "overflows": 0, "saturated": False, "deferred": False}
            staged = self.deferred_buckets.setdefault(bucket_tick, LedgerBucket(self.bucket_capacity))
            assert len(self.deferred_buckets) <= MAX_FUTURE_SKEW_TICKS
            imported = duplicates = overflows = 0
            for key in sorted(entries):
                res = staged.try_insert(key)
                if res == "Inserted":
                    imported += 1
                elif res == "Duplicate":
                    duplicates += 1
                else:
                    overflows += 1
                    self.merge_overflow_drop_count += 1
            if source_saturated:
                staged.saturated_fail_closed = True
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
        for key in sorted(entries):
            res = bucket.try_insert(key)
            if res == "Inserted":
                imported += 1
            elif res == "Duplicate":
                duplicates += 1
            else:
                overflows += 1
                self.merge_overflow_drop_count += 1
        if source_saturated:
            bucket.saturated_fail_closed = True
        return {
            "imported": imported,
            "duplicates": duplicates,
            "overflows": overflows,
            "saturated": bucket.saturated_fail_closed,
            "deferred": False,
        }

    def import_entity_snapshot_keys(
        self,
        current_tick: int,
        entity_id: int,
        keys: list[tuple[str, int, int]],
        recent_ledger_saturated: bool = False,
    ) -> dict[str, Any]:
        """Import EntitySnapshot.recent_ledger_keys + isolated per-entity saturation latch (idempotency-ledger.md §4)."""
        by_tick: dict[int, list[tuple[str, int]]] = {}
        max_valid_tick = current_tick
        for eid, tid, itick in keys:
            if itick <= current_tick + MAX_FUTURE_SKEW_TICKS and (itick > current_tick or (current_tick - itick) < self.horizon):
                if itick > max_valid_tick:
                    max_valid_tick = itick
            by_tick.setdefault(itick, []).append((eid, tid))
        had_overflow = False
        for itick in sorted(by_tick):
            rep = self.merge_bucket_snapshot(current_tick, itick, by_tick[itick], source_saturated=False)
            if rep["overflows"] > 0:
                had_overflow = True
        latch_expiry: int | None = None
        if recent_ledger_saturated or had_overflow:
            latch_expiry = max(self.entity_saturation_latches.get(entity_id, 0), max_valid_tick + self.horizon)
            self.entity_saturation_latches[entity_id] = latch_expiry
        return {"entity_id": entity_id, "latch_expires_at_tick": latch_expiry, "had_overflow": had_overflow}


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
) -> str:
    """Receiver-side T3-02 validation matching ghosts.md §3 verbatim (including keyframe repair & static_grid sweep)."""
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
    seq: int,
    ack_seq: int,
    ack_bits: int,
    payload: bytes,
) -> tuple[bytes, bytes]:
    prefix = struct.pack("<HBIIQQI", wire_version, channel, auth_epoch, sender_id, seq, ack_seq, ack_bits)
    assert len(prefix) == 31
    tag = hmac.new(key, prefix + payload, hashlib.sha256).digest()
    return prefix + tag + payload, tag


def verify_rudp_datagram(
    keys_by_epoch: dict[int, bytes],
    raw: bytes,
    valid_msg_types: set[int],
    seen_seqs: set[tuple[int, int, int]] | None = None,
    expected_wire_version: int = WIRE_VERSION,
) -> tuple[dict[str, int], int, bytes]:
    """Authenticate and validate a 63-byte-header RUDP datagram + 8-byte ADR-0004 envelope."""
    if len(raw) < 71:
        raise WireDecodeError("MalformedFrame", f"datagram too short ({len(raw)} < 71 bytes)")
    prefix = raw[:31]
    tag = raw[31:63]
    envelope = raw[63:]
    wire_version, channel, auth_epoch, sender_id, seq, ack_seq, ack_bits = struct.unpack("<HBIIQQI", prefix)
    if wire_version != expected_wire_version:
        raise WireDecodeError("UnsupportedVersion", f"wire_version {wire_version} != {expected_wire_version}")
    if channel not in (0, 1):
        raise WireDecodeError("MalformedFrame", f"invalid RUDP channel {channel}")
    key = keys_by_epoch.get(auth_epoch)
    if key is None:
        raise WireDecodeError("UnknownAuthEpoch", f"auth_epoch {auth_epoch} outside active 2-epoch window")
    expected_tag = hmac.new(key, prefix + envelope, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected_tag):
        raise WireDecodeError("BadHmac", "HMAC-SHA256 tag mismatch")
    if seen_seqs is not None:
        seq_key = (sender_id, channel, seq)
        if seq_key in seen_seqs:
            raise WireDecodeError("ReplaySeq", f"duplicate sequence {seq} on sender={sender_id} ch={channel}")
        seen_seqs.add(seq_key)
    env_ver, msg_type, payload_len = struct.unpack("<HHI", envelope[:8])
    if env_ver != expected_wire_version:
        raise WireDecodeError("UnsupportedVersion", f"envelope wire_version {env_ver} != {expected_wire_version}")
    if msg_type not in valid_msg_types:
        raise WireDecodeError("UnknownMessageType", f"unregistered WireMessageType {msg_type}")
    payload = envelope[8:]
    if len(payload) != payload_len:
        raise WireDecodeError("MalformedFrame", f"payload_len {payload_len} != actual {len(payload)}")
    header = {
        "wire_version": wire_version,
        "channel": channel,
        "auth_epoch": auth_epoch,
        "sender_id": sender_id,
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
    """Deterministically chunk WorldSnapshot frames so every ADR-0004 wrapped WS frame <= max_frame_bytes."""
    edge_msg_type = codec.const_value("WireMessageType", "EDGE_ENVELOPE")
    frames: list[dict[str, Any]] = []
    idx = 0
    remaining_despawned = list(despawned)
    while idx < len(entities) or remaining_despawned or not frames:
        batch_ents: list[dict[str, Any]] = []
        batch_desp: list[int] = []
        while idx < len(entities):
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
        while remaining_despawned:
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

    # EntitySnapshot.recent_ledger_saturated isolated per-entity latch proof (zero cross-entity contagion!)
    sat_ledger = IdempotencyLedger(horizon=60, bucket_capacity=3)
    sat_import = sat_ledger.import_entity_snapshot_keys(
        current_tick=200,
        entity_id=55,
        keys=[("00000000-0000-4000-8000-0000000000aa", 55, 199)],
        recent_ledger_saturated=True,
    )
    sat_known = sat_ledger.try_record(200, 199, "00000000-0000-4000-8000-0000000000aa", 55)
    sat_unknown = sat_ledger.try_record(200, 199, "00000000-0000-4000-8000-0000000000bb", 55)
    sat_unrelated_entity = sat_ledger.try_record(200, 199, "00000000-0000-4000-8000-0000000000bc", 56)
    assert sat_known == "Duplicate" and sat_unknown == "Overflow" and sat_unrelated_entity == "Inserted"

    # Future saturated entity handoff isolation proof (import at tick 100 for future tick 101, advance to 101 & 161)
    fut_sat_ledger = IdempotencyLedger(horizon=60, bucket_capacity=3)
    fut_sat_import = fut_sat_ledger.import_entity_snapshot_keys(
        current_tick=100,
        entity_id=77,
        keys=[("00000000-0000-4000-8000-0000000000cc", 77, 101)],
        recent_ledger_saturated=True,
    )
    fut_sat_ledger.on_tick_start(101)
    fut_sat_retained = fut_sat_ledger.try_record(101, 101, "00000000-0000-4000-8000-0000000000cc", 77)
    fut_sat_omitted = fut_sat_ledger.try_record(101, 101, "00000000-0000-4000-8000-0000000000dd", 77)
    fut_sat_unrelated = fut_sat_ledger.try_record(101, 101, "00000000-0000-4000-8000-0000000000ee", 88)
    fut_sat_ledger.on_tick_start(161)
    fut_sat_after_expiry = fut_sat_ledger.try_record(161, 161, "00000000-0000-4000-8000-0000000000ff", 77)
    assert fut_sat_retained == "Duplicate" and fut_sat_omitted == "Overflow"
    assert fut_sat_unrelated == "Inserted" and fut_sat_after_expiry == "Inserted"

    # Bounded deferred future bucket cap proof (MEM-01: deferred bucket enforces capacity=3)
    def_cap_ledger = IdempotencyLedger(horizon=60, bucket_capacity=3)
    def_cap_res = def_cap_ledger.merge_bucket_snapshot(
        current_tick=100,
        bucket_tick=104,
        entries=[
            (f"00000000-0000-4000-8000-00000000010{i}", 90 + i) for i in range(5)
        ],
    )
    assert def_cap_res["imported"] == 3 and def_cap_res["overflows"] == 2 and def_cap_res["saturated"] is True
    assert len(def_cap_ledger.deferred_buckets[104].entries) == 3

    emit(
        "idempotency_ledger.json",
        {
            "schema_version": 1,
            "profile": "arbiter",
            "generated_by": "tools/spec-oracle/oracle.py",
            "horizon": 60,
            "max_future_skew_ticks": MAX_FUTURE_SKEW_TICKS,
            "bucket_capacity": 3,
            "steps": steps,
            "merge_overflow_scenario_H_plus_T": {
                "winner_initial_tick": 161,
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
                "expected_merge_result": src_sat_merge,
                "unseen_key_expected": src_sat_unseen,
            },
            "future_tick_merge_deferral": {
                "import_at_tick": 100,
                "bucket_tick": 103,
                "key": ["00000000-0000-4000-8000-000000000099", 77],
                "expected_import_result": fut_merge_res,
                "replay_after_on_tick_start_103_expected": fut_replay_at_103,
            },
            "entity_handoff_recent_ledger_saturated": {
                "current_tick": 200,
                "entity_id": 55,
                "unrelated_entity_id": 56,
                "expected_import_report": sat_import,
                "known_key_expected": sat_known,
                "unknown_key_expected": sat_unknown,
                "unrelated_entity_expected": sat_unrelated_entity,
            },
            "future_saturated_entity_handoff_isolation": {
                "import_at_tick": 100,
                "entity_id": 77,
                "unrelated_entity_id": 88,
                "future_impact_tick": 101,
                "expected_import_report": fut_sat_import,
                "retained_key_at_101_expected": fut_sat_retained,
                "omitted_key_at_101_expected": fut_sat_omitted,
                "unrelated_entity_at_101_expected": fut_sat_unrelated,
                "after_expiry_at_161_expected": fut_sat_after_expiry,
            },
            "bounded_deferred_bucket_cap": {
                "import_at_tick": 100,
                "bucket_tick": 104,
                "submitted_keys": 5,
                "bucket_capacity": 3,
                "expected_merge_result": def_cap_res,
                "expected_stored_deferred_keys": 3,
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
        "movement_class": "HighSpeed",
        "group_tag": 7,
        "is_keyframe": True,
    }
    ghost_payload = codec.encode_type("GhostUpdate", ghost_val)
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
        seq=99,
        ack_seq=95,
        ack_bits=0x0000_000F,
        payload=ghost_envelope,
    )
    # RUDP ReliableUnordered ACK-only frame (WireMessageType::RUDP_ACK_ONLY = 0, empty payload)
    ack_only_msg_type = codec.const_value("WireMessageType", "RUDP_ACK_ONLY")
    ack_only_envelope = wrap_envelope(wire_version=WIRE_VERSION, msg_type=ack_only_msg_type, payload=b"")
    ack_only_datagram, ack_only_tag = build_rudp_datagram(
        key=test_key,
        wire_version=WIRE_VERSION,
        channel=1,  # ReliableUnordered
        auth_epoch=3,
        sender_id=11,
        seq=12,
        ack_seq=44,
        ack_bits=0x0000_0015,
        payload=ack_only_envelope,
    )
    # Verify both valid RUDP datagrams pass authenticator
    seen_seqs: set[tuple[int, int, int]] = set()
    verify_rudp_datagram({2: test_key, 3: test_key}, rudp_datagram, valid_msg_types, seen_seqs)
    verify_rudp_datagram({2: test_key, 3: test_key}, ack_only_datagram, valid_msg_types, seen_seqs)

    # Malformed / auth-rejection RUDP datagram vectors
    bad_hmac_raw = rudp_datagram[:31] + bytes([rudp_datagram[31] ^ 0x01]) + rudp_datagram[32:]
    unknown_type_env = wrap_envelope(wire_version=WIRE_VERSION, msg_type=9999, payload=b"")
    unknown_type_dgram, _ = build_rudp_datagram(
        key=test_key, wire_version=WIRE_VERSION, channel=1, auth_epoch=3, sender_id=11, seq=13, ack_seq=44, ack_bits=0, payload=unknown_type_env
    )
    expired_epoch_dgram, _ = build_rudp_datagram(
        key=test_key, wire_version=WIRE_VERSION, channel=0, auth_epoch=1, sender_id=11, seq=100, ack_seq=95, ack_bits=0, payload=ghost_envelope
    )
    malformed_rudp_cases = [
        {"name": "rudp_bad_hmac_bit_flip", "hex": bad_hmac_raw.hex(), "expected_error": "BadHmac"},
        {"name": "rudp_replay_duplicate_seq", "hex": rudp_datagram.hex(), "expected_error": "ReplaySeq"},
        {"name": "rudp_unknown_wire_message_type", "hex": unknown_type_dgram.hex(), "expected_error": "UnknownMessageType"},
        {"name": "rudp_expired_auth_epoch", "hex": expired_epoch_dgram.hex(), "expected_error": "UnknownAuthEpoch"},
    ]
    for rmc in malformed_rudp_cases:
        try:
            verify_rudp_datagram({2: test_key, 3: test_key}, bytes.fromhex(rmc["hex"]), valid_msg_types, seen_seqs)
            raise AssertionError(f"verify_rudp_datagram failed to reject {rmc['name']}")
        except WireDecodeError as exc:
            assert exc.code == rmc["expected_error"], (rmc["name"], exc.code)

    malformed_cases = [
        {
            "name": "ghost_invalid_bool_byte",
            "type": "GhostUpdate",
            "hex": (ghost_payload[:-1] + b"\x02").hex(),
            "expected_error": "MalformedFrame",
        },
        {
            "name": "ghost_unknown_enum_discriminant",
            "type": "GhostUpdate",
            "hex": (ghost_payload[:-6] + b"\x09" + ghost_payload[-5:]).hex(),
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
                "sender_id": 11,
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
                "sender_id": 11,
                "seq": 12,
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
        {"last_x": 0, "last_y": 0, "last_vx": fx_from_i32(6), "last_vy": 0, "last_tick": 100, "new_x": fx_parse_decimal("2.5"), "new_y": 0, "new_vx": fx_from_i32(6), "new_vy": 0, "source_tick": 101, "movement_class": "Normal", "is_keyframe": True, "obstacles": [list(r) for r in wall]},
    ]
    for gv in ghost_val_cases:
        obs = [tuple(r) for r in gv["obstacles"]]
        gv["expected_result"] = validate_ghost_update(
            gv["last_x"], gv["last_y"], gv["last_vx"], gv["last_vy"], gv["last_tick"],
            gv["new_x"], gv["new_y"], gv["new_vx"], gv["new_vy"], gv["source_tick"], gv["movement_class"],
            obstacles=obs, is_keyframe=gv["is_keyframe"],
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
        "session_id": "88888888-9999-4aaa-8bbb-cccccccccccc",
        "last_acked_client_seq": 42,
        "handoff_seq": 2,
        "logout_fuse_ticks": None,
    }
    sample_core_2 = dict(
        sample_core,
        entity_id=20,
        group_tag=2,
        npc_tier="T1LaneCreep",
        edge_node_id=None,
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
        "pierce_remaining": 1,
        "hit_entities": [],
        "fuse_remaining_ticks": 0,
        "ttl_ticks": 90,
        "origin_arbiter_id": 1,
        "impact_sequence": 0,
        "data_epoch": 2,
        "game_payload": "0100cafe",
    }
    sample_zone_actor = {
        "zone_id": (1 << 63) | (1 << 32) | 9,
        "owner_id": 10,
        "attached_entity": None,
        "position": {"x": fx_from_i32(30), "y": fx_from_i32(20)},
        "collision": {"variant": "Circle", "radius": fx_from_i32(5)},
        "pulse_interval_ticks": 30,
        "ticks_until_next_pulse": 15,
        "remaining_duration_ticks": 180,
        "impact_sequence": 2,
        "data_epoch": 2,
        "game_payload": "0100beef",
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
    sample_entity_snap_prepare = {
        "record": {"core": sample_core, "game_ext": "0100aabb"},
        "source_arbiter_id": 1,
        "target_arbiter_id": 2,
        "handoff_tick": 605,
        "data_epoch": 2,
        "recent_ledger_keys": [
            {"event_id": "11111111-2222-4333-8444-555555555555", "target_id": 10, "impact_tick": 604}
        ],
        "recent_ledger_saturated": False,
    }
    sample_entity_snap_commit = dict(sample_entity_snap_prepare, handoff_tick=607)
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
        {"variant": "ClientHello", "auth": {"account_token": "tok_abc123", "client_build": "0.1.0-alpha.3", "protocol_version": WIRE_VERSION, "resume_session_id": None}},
        {"variant": "AuthRefresh", "refresh_token": "ref_xyz789"},
        {"variant": "Ping", "client_time_us": 1700000000100000, "seq": 7},
        {"variant": "Telemetry", "report": {"client_seq": 42, "rtt_ms": 28, "jitter_ms": 4, "fps": 60, "packet_loss_permille": 5, "platform_tag": "macos-arm64"}},
        {"variant": "RequestLogout", "client_seq": 43},
    ]
    action_prop_val = {
        "event_id": "11111111-2222-4333-8444-555555555555",
        "entity_id": (1 << 32) | 7,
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
    }
    outcome_rejected_val = {
        "rejection": {"reason_code": 11, "detail": "pulse_on_cooldown"},
        "entity_mutations": [],
        "spawn_projectiles": [],
        "spawn_zones": [],
        "outgoing_relays": [],
        "hard_events": [],
        "downstream_notifications": [],
        "global_event_requests": [],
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
        {"variant": "EntityDespawn", "observer_entity_id": 10, "entity_id": 99},
        {"variant": "ActionAck", "event_id": "11111111-2222-4333-8444-555555555555", "accepted_tick": 601},
        {"variant": "ActionFailed", "event_id": "11111111-2222-4333-8444-555555555555", "reason_code": 11, "detail": "pulse_on_cooldown"},
        {"variant": "GameNotification", "notification": {"target_entity": 10, "payload": "0100cafe"}},
        {"variant": "DilationTelemetry", "dilation_factor": fx_parse_decimal("0.8"), "entity_count": 450},
        {
            "variant": "TopologyUpdate",
            "target_entity_id": 10,
            "topology_epoch": 5,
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
            },
        },
        {"variant": "AuthRefreshRequired", "expires_in_ms": 30000},
        {"variant": "Pong", "client_time_us": 1700000000100000, "server_time_us": 1700000000112000, "server_tick": 601, "seq": 7},
        {"variant": "Ack", "ack": {"event_id": "11111111-2222-4333-8444-555555555555", "client_seq": 42, "server_tick": 601}},
        {"variant": "Reject", "reject": {"event_id": "11111111-2222-4333-8444-555555555555", "client_seq": 42, "reason": "GameRuleRejected", "detail": "pulse_on_cooldown"}},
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
        "dilation": dilation_val,
    }
    sample_global_event_req = {
        "event_id": "10000000-0000-4000-8000-000000000003",
        "caster_id": 10,
        "center": {"x": 0, "y": 0},
        "collision": {"variant": "Circle", "radius": fx_from_i32(80)},
        "lead_time_ticks": 15,
        "data_epoch": 2,
        "payload": "0100cafe",
    }
    sample_arbiter_hb = {
        "arbiter_id": 2,
        "topology_epoch": 5,
        "current_tick": 608,
        "entity_count": 42,
        "projectile_count": 5,
        "dilation_factor": ONE,
        "tick_duration_us": 4200,
        "data_epoch": 2,
        "bounds": sample_right_bounds,
    }
    all_controller_cmds = [
        {"variant": "AssignJurisdiction", "topology_epoch": 4, "start_tick": 600, "bounds": sample_left_bounds, "neighbors": [sample_neighbor]},
        {"variant": "UpdateNeighbors", "topology_epoch": 5, "cutover_tick": 610, "neighbors": [sample_neighbor]},
        {"variant": "BeginSplit", "split_id": "10000000-0000-4000-8000-000000000001", "topology_epoch": 5, "child_arbiter_id": 2, "child_tcp_endpoint": "10.0.0.2:7001", "parent_bounds": sample_left_bounds, "child_bounds": sample_right_bounds},
        {"variant": "BeginMerge", "merge_id": "10000000-0000-4000-8000-000000000002", "topology_epoch": 6, "absorbing_arbiter_id": 1, "absorbing_tcp_endpoint": "10.0.0.1:7001", "merged_bounds": sample_bounds},
        {"variant": "ExecuteGlobalEvent", "event": {"event_id": "10000000-0000-4000-8000-000000000003", "caster_id": 10, "execute_at_tick": 620, "center": {"x": 0, "y": 0}, "collision": {"variant": "Circle", "radius": fx_from_i32(80)}, "data_epoch": 2, "payload": "0100cafe"}},
        {"variant": "PrepareDataEpoch", "manifest": {"new_epoch": 3, "asset_uri": "https://cdn.example.invalid/epochs/v3.bin", "sha256": "aa" * 32}},
        {"variant": "UpdateLiveConfig", "config": sample_live_config},
        {"variant": "RotateAuthKey", "auth_epoch": 4, "key": "bb" * 32},
        {"variant": "SyncClock", "heartbeat": {"controller_tick": 605, "issued_unix_us": 1700000000000000, "auth_epoch": 4}},
        {"variant": "DrainAndShutdown", "reason": 0},
        {"variant": "AbortPendingHandoffs", "crashed_arbiter_id": 7},
        {"variant": "CommitSplit", "split_id": "10000000-0000-4000-8000-000000000001", "topology_epoch": 5, "cutover_tick": 612},
        {"variant": "FinalizeSplit", "split_id": "10000000-0000-4000-8000-000000000001"},
        {"variant": "CommitMerge", "merge_id": "10000000-0000-4000-8000-000000000002", "topology_epoch": 6, "cutover_tick": 630},
        {"variant": "FinalizeMerge", "merge_id": "10000000-0000-4000-8000-000000000002", "topology_epoch": 6},
        {"variant": "EdgeNodeDead", "event_id": "10000000-0000-4000-8000-000000000015", "edge_node_id": 3, "affected_entities": [10, 20]},
    ]
    # Cover ALL 5 ArbiterControlMessage variants & ALL 2 EdgeControlMessage variants!
    all_arbiter_ctrl_msgs = [
        {"variant": "RegisterArbiter", "arbiter_id": 2, "udp_endpoint": "10.0.0.2:7000", "tcp_endpoint": "10.0.0.2:7001", "data_epoch": 2},
        {"variant": "Heartbeat", "heartbeat": sample_arbiter_hb},
        {"variant": "SplitReady", "split_id": "10000000-0000-4000-8000-000000000001", "arbiter_id": 2, "last_applied_tick": 609},
        {"variant": "MergeReady", "merge_id": "10000000-0000-4000-8000-000000000002", "arbiter_id": 1, "last_applied_tick": 629},
        {"variant": "GlobalEventRequest", "request": sample_global_event_req},
    ]
    all_edge_ctrl_msgs = [
        {"variant": "ClaimSessionRoute", "entity_id": 10, "session_id": "88888888-9999-4aaa-8bbb-cccccccccccc", "edge_node_id": 4, "topology_epoch": 5},
        {"variant": "ReleaseSessionRoute", "entity_id": 10, "session_id": "88888888-9999-4aaa-8bbb-cccccccccccc", "edge_node_id": 3},
    ]
    ledger_bucket_val = {
        "tick_bucket": 605,
        "entries": [{"event_id": "33333333-4444-4555-8666-777777777777", "target_id": 20}],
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
        "ledger_entries": [{"event_id": "33333333-4444-4555-8666-777777777777", "target_id": 10, "impact_tick": 608}],
        "saturated_ledger_ticks": [],
        "entity_saturation_latches": [sample_sat_latch],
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
    }
    opaque_relay_val = {
        "target_arbiter_id": 2,
        "event_id": "33333333-4444-4555-8666-777777777777",
        "target_id": 20,
        "impact_tick": 605,
        "payload": "0100beef",
    }
    # Cover ALL 5 ProjectileHandoffMessage variants & ALL 5 EntityHandoffMessage variants (PREPARE_SHADOW_TTL=240)!
    all_proj_handoff_msgs = [
        {"variant": "Prepare", "handoff_id": "44444444-5555-4666-8777-888888888888", "handoff_seq": 1, "topology_epoch": 4, "source_tick": 605, "commit_tick": 607, "prepare_expiry_tick": 847, "snapshot": sample_proj_snap_prepare},
        {"variant": "Ack", "handoff_id": "44444444-5555-4666-8777-888888888888", "handoff_seq": 1, "commit_tick": 607, "accepted": True},
        {"variant": "Commit", "handoff_id": "44444444-5555-4666-8777-888888888888", "handoff_seq": 1, "commit_tick": 607, "final_snapshot": sample_proj_snap_commit},
        {"variant": "Abort", "handoff_id": "44444444-5555-4666-8777-888888888888", "handoff_seq": 1, "reason": 1},
        {"variant": "CommitAck", "handoff_id": "44444444-5555-4666-8777-888888888888", "handoff_seq": 1},
    ]
    all_ent_handoff_msgs = [
        {"variant": "Prepare", "handoff_id": "55555555-6666-4777-8888-999999999999", "handoff_seq": 2, "topology_epoch": 4, "source_tick": 605, "commit_tick": 607, "prepare_expiry_tick": 847, "snapshot": sample_entity_snap_prepare},
        {"variant": "Ack", "handoff_id": "55555555-6666-4777-8888-999999999999", "handoff_seq": 2, "commit_tick": 607, "accepted": True},
        {"variant": "Commit", "handoff_id": "55555555-6666-4777-8888-999999999999", "handoff_seq": 2, "commit_tick": 607, "final_snapshot": sample_entity_snap_commit},
        {"variant": "Abort", "handoff_id": "55555555-6666-4777-8888-999999999999", "handoff_seq": 2, "reason": 1},
        {"variant": "CommitAck", "handoff_id": "55555555-6666-4777-8888-999999999999", "handoff_seq": 2},
    ]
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
    merge_chunk_val = {
        "variant": "SnapshotChunk",
        "chunk": {
            "transfer_id": "77777777-8888-4999-8aaa-bbbbbbbbbbbb",
            "chunk_index": 1,
            "total_chunks": 2,
            "chunk_bytes": "cafebabe",
        },
    }
    # Cover ALL 9 MeshInternalEvent variants!
    all_mesh_internal_events = [
        {"variant": "GhostUpdate", "update": ghost_val},
        {"variant": "ProjectileHandoff", "msg": all_proj_handoff_msgs[2]},
        {"variant": "EntityHandoff", "msg": all_ent_handoff_msgs[2]},
        {"variant": "SplitHandoff", "msg": split_chunk_val},
        {"variant": "MergeHandoff", "msg": merge_chunk_val},
        {"variant": "OpaqueRelay", "relay": opaque_relay_val},
        {"variant": "SpawnEntity", "event_id": "77777777-8888-4999-8aaa-bbbbbbbbbb01", "snapshot": sample_soft_snapshot},
        {"variant": "RequestGhostKeyframe", "entity_id": 10, "requester_arbiter_id": 2},
        {"variant": "UpdateEntityStats", "entity_id": 10, "data_epoch": 2, "game_ext_patch": "0100beef"},
    ]
    session_map_val = {
        "session_id": "88888888-9999-4aaa-8bbb-cccccccccccc",
        "account_id": "99999999-aaaa-4bbb-8ccc-dddddddddddd",
        "entity_id": 10,
        "edge_node_id": 3,
        "arbiter_id": 1,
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
        encode_roundtrip("SplitSnapshot", split_snapshot_val),
        encode_roundtrip("SplitWalDelta", split_wal_val),
        encode_roundtrip("MergeSnapshot", merge_snapshot_val),
        encode_roundtrip("MergeWalDelta", merge_wal_val),
        encode_roundtrip("OpaqueRelay", opaque_relay_val),
        encode_roundtrip("LedgerBucketSnapshot", ledger_bucket_val),
        *[encode_roundtrip("ProjectileHandoffMessage", pm) for pm in all_proj_handoff_msgs],
        *[encode_roundtrip("EntityHandoffMessage", em) for em in all_ent_handoff_msgs],
        encode_roundtrip("SplitHandoffMessage", split_chunk_val),
        encode_roundtrip("SplitHandoffMessage", split_wal_chunk_val),
        encode_roundtrip("MergeHandoffMessage", merge_chunk_val),
        *[encode_roundtrip("MeshInternalEvent", mie) for mie in all_mesh_internal_events],
        encode_roundtrip("SessionMapping", session_map_val),
        encode_roundtrip("EdgeNodeRegistration", {"edge_node_id": 3, "tcp_endpoint": "10.0.1.3:7101", "udp_endpoint": "10.0.1.3:7100", "ws_public_endpoint": "wss://edge3.example.invalid/ws", "capacity_sessions": 4000}),
        encode_roundtrip("AiNodeRegistration", {"ai_node_id": 1, "grpc_endpoint": "10.0.2.1:50051", "max_commanders": 64}),
        encode_roundtrip("CommanderBinding", {"commander_id": 900, "ai_node_id": 1, "arbiter_id": 1, "region": sample_bounds, "bound_tick": 500}),
        encode_roundtrip("CreepDirective", {"entity_id": 20, "directive": ai_directive_val}),
        encode_roundtrip("ArbiterCrashedEvent", {"event_id": "cccccccc-dddd-4eee-8fff-000000000001", "crashed_arbiter_id": 7, "lost_bounds": sample_right_bounds, "last_known_tick": 605, "detected_unix_us": 1700000000500000, "affected_entities": [10, 20]}),
        encode_roundtrip("EntityStateUpdate", {"entity_id": 10, "core_delta": sample_core, "game_ext_delta": "0100aa"}),
        encode_roundtrip("SoftStateSnapshot", sample_soft_snapshot),
        encode_roundtrip("NpcDecision", {"entity_id": 20, "desired_velocity": {"x": fx_from_i32(4), "y": 0}, "facing": 0, "updated_game_ext": "010001000000", "action_intent_id": 256, "action_payload": "0100"}),
        encode_roundtrip("AiDirective", ai_directive_val),
        encode_roundtrip("DeadLetterRecord", dlq_val),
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
        + struct.pack("<IIIIII", 0, 0, 0, 0, 0, 0)
    )
    duplicate_key_outcome_bytes = (
        b"\x00"  # rejection = None
        + struct.pack("<I", 2)
        + codec.encode_type("EntityId", 10)
        + codec.encode_type("EntityRecord", {"core": sample_core, "game_ext": "0100aabb"})
        + codec.encode_type("EntityId", 10)
        + codec.encode_type("EntityRecord", {"core": sample_core, "game_ext": "0100ccdd"})
        + struct.pack("<IIIIII", 0, 0, 0, 0, 0, 0)
    )
    invalid_utf8_failed = (
        struct.pack("<B", 3)
        + uuid.UUID("11111111-2222-4333-8444-555555555555").bytes
        + struct.pack("<H", 4)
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
    arpg_ext_val = {
        "hp": 1000,
        "max_hp": 1200,
        "resource": 250,
        "max_resource": 300,
        "level": 42,
        "faction_id": 1,
        "is_dead": False,
        "offensive": sample_offensive,
        "defensive": {
            "resistances": [fx_parse_decimal("0.2")] + [0] * 15,
            "evasion_rating": fx_parse_decimal("10.0"),
            "block_chance": fx_parse_decimal("0.1"),
            "block_effectiveness": fx_parse_decimal("0.5"),
            "thorns_damage": 15,
            "damage_reduction_pct": fx_parse_decimal("0.05"),
            "healing_received_multiplier": ONE,
            "status_effect_resistance": 0,
            "curse_resistance": 0,
            "poise": fx_parse_decimal("50.0"),
        },
        "active_effects": [],
        "cooldowns": [[101, 1500], [202, 1800]],
        "secondary": {
            "momentum": fx_parse_decimal("0.25"),
            "poise": fx_parse_decimal("50.0"),
            "echo": 0,
            "affinity": fx_parse_decimal("1.0"),
            "synchrony": 0,
        },
        "is_invulnerable": False,
        "resurrect_window_ticks": None,
    }
    sample_combat_ctx = {
        "data_epoch": 2,
        "attacker_id": 10,
        "ability_id": 1001,
        "offensive_snapshot": sample_offensive,
        "base_damage": fx_from_i32(150),
        "damage_type": "Fire",
        "crit_roll_seed": 42424242,
        "knockback_force": fx_from_i32(4),
        "armor_penetration_pct": fx_parse_decimal("0.1"),
        "armor_penetration_flat": fx_from_i32(5),
        "is_critical_strike": True,
        "status_effect_id": 101,
        "damage_origin": "DirectCast",
        "proc_depth": 0,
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
    arpg_meta_val = {
        "variant": "LfgEnqueue",
        "activity": {"variant": "Dungeon", "dungeon_id": 7},
        "role": "Tank",
    }
    arpg_hard_val = {
        "variant": "PendingTransactionResult",
        "tx_id": "22222222-3333-4444-8555-666666666666",
        "character_id": "77777777-8888-4999-8aaa-bbbbbbbbbbbb",
        "status": "Confirmed",
        "reason": "ok",
    }
    arpg_dot_pulse_val = {
        "ability_id": 1004,
        "base_damage": 120,
        "damage_type_id": 1,
        "caster_damage_multiplier": fx_parse_decimal("1.25"),
        "armor_penetration_pct": fx_parse_decimal("0.1"),
        "armor_penetration_flat": 5,
        "is_crit": False,
        "crit_multiplier": fx_parse_decimal("1.5"),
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
    arpg_valid = [
        encode_roundtrip("ArpgEntityExt", arpg_ext_val),
        encode_roundtrip("ArpgEntityDelta", arpg_delta_val),
        encode_roundtrip("ArpgDotPulsePayload", arpg_dot_pulse_val),
        encode_roundtrip("ArpgProjectilePayload", arpg_proj_payload_val),
        encode_roundtrip("ArpgCrossSeamHitPayload", arpg_cross_seam_val),
        encode_roundtrip("ArpgZonePayload", arpg_zone_payload_val),
        encode_roundtrip("ArpgGlobalEventPayload", arpg_global_payload_val),
        encode_roundtrip("AbilityCastPayload", arpg_cast_val),
        encode_roundtrip("ArpgMetaRequest", arpg_meta_val),
        encode_roundtrip("ArpgHardEvent", arpg_hard_val),
    ]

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
            "valid_records": arpg_valid,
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
        rel = path.relative_to(REPO_ROOT).as_posix()
        if not path.exists():
            drifted.append(f"{rel}: missing on disk")
            continue
        actual_text = path.read_text(encoding="utf-8")
        if actual_text != expected_text:
            drifted.append(f"{rel}: byte mismatch vs oracle (run `python3 tools/spec-oracle/oracle.py generate`)")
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
