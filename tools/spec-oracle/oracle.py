#!/usr/bin/env python3
"""
tools/spec-oracle/oracle.py — Independent Python reference oracle for Spatial Mesh Arbiter.

Provides:
  1. Bit-exact Q32.32 fixed-point arithmetic matching ADR-0001.
  2. Kinematic Dilation & cross-boundary blend reference evaluator.
  3. Bounded EventIdempotencyLedger (including combined H+T merge-union saturation).
  4. Movement drain ordering reference (newest wins + ascending EntityId drain).
  5. Canonical binary encoder/decoder driven directly by spec/schemas/**/*.yaml
     (ADR-0004 + ADR-0006 63-byte RUDP HMAC-SHA256 framing).
  6. Golden & malformed-input vector generator writing conformance/vectors/*.json.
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

I64_MIN = -(1 << 63)
I64_MAX = (1 << 63) - 1
I32_MIN = -(1 << 31)
I32_MAX = (1 << 31) - 1
ONE = 1 << 32


# ---------------------------------------------------------------------------
# 1. Exact Q32.32 Fixed-Point Math (ADR-0001)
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
    # Exact arbitrary-precision product; arithmetic right-shift floors toward -inf.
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
# 3. Bounded Event Idempotency Ledger (including H+T merge saturation)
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
        self.buckets = [LedgerBucket(bucket_capacity) for _ in range(horizon)]
        self.overflow_drop_count = 0
        self.merge_overflow_drop_count = 0

    def on_tick_start(self, current_tick: int) -> None:
        self.buckets[current_tick % self.horizon].clear()

    def try_record(self, current_tick: int, impact_tick: int, impact_id: str, target_id: int) -> str:
        if current_tick >= impact_tick and (current_tick - impact_tick) >= self.horizon:
            return "Expired"
        res = self.buckets[impact_tick % self.horizon].try_insert((impact_id, target_id))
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
        if current_tick >= bucket_tick and (current_tick - bucket_tick) >= self.horizon:
            return {"imported": 0, "duplicates": 0, "overflows": 0, "saturated": False}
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
        }


# ---------------------------------------------------------------------------
# 3b. Phase 2 Reference Evaluators (Collision, Metronome, Token Bucket, Ghost T3-02)
# ---------------------------------------------------------------------------

def circle_overlaps_point(cx: int, cy: int, radius: int, px: int, py: int) -> bool:
    return fx_hypot_floor(fx_sub_sat(px, cx), fx_sub_sat(py, cy)) <= radius


def query_segment_aabb(
    p0x: int, p0y: int, p1x: int, p1y: int, min_x: int, min_y: int, max_x: int, max_y: int
) -> bool:
    """Deterministic Q32.32 slab test; returns True if segment [p0, p1] hits AABB [min, max]."""
    tmin = 0
    tmax = ONE
    for p0, p1, bmin, bmax in ((p0x, p1x, min_x, max_x), (p0y, p1y, min_y, max_y)):
        d = fx_sub_sat(p1, p0)
        if d == 0:
            if p0 < bmin or p0 > bmax:
                return False
        else:
            t1 = fx_div_trunc_sat(fx_sub_sat(bmin, p0), d)
            t2 = fx_div_trunc_sat(fx_sub_sat(bmax, p0), d)
            lo, hi = (t1, t2) if t1 <= t2 else (t2, t1)
            if lo > tmin:
                tmin = lo
            if hi < tmax:
                tmax = hi
            if tmin > tmax:
                return False
    return True


def soft_separation_push(
    ax: int, ay: int, weight_a: int, bx: int, by: int, weight_b: int, sep_radius: int, max_push: int
) -> tuple[int, int, int, int]:
    """Mass-weighted deterministic separation push along (A - B)."""
    dx = fx_sub_sat(ax, bx)
    dy = fx_sub_sat(ay, by)
    dist = fx_hypot_floor(dx, dy)
    if dist >= sep_radius or dist == 0:
        return (0, 0, 0, 0)
    overlap = fx_sub_sat(sep_radius, dist)
    nx = fx_div_trunc_sat(dx, dist)
    ny = fx_div_trunc_sat(dy, dist)
    total_w = fx_add_sat(weight_a, weight_b)
    if total_w <= 0:
        share_a = fx_parse_decimal("0.5")
        share_b = fx_parse_decimal("0.5")
    else:
        share_a = fx_div_trunc_sat(weight_b, total_w)
        share_b = fx_div_trunc_sat(weight_a, total_w)
    mag_a = min(fx_mul_floor_sat(overlap, share_a), max_push)
    mag_b = min(fx_mul_floor_sat(overlap, share_b), max_push)
    return (
        fx_mul_floor_sat(nx, mag_a),
        fx_mul_floor_sat(ny, mag_a),
        -fx_mul_floor_sat(nx, mag_b),
        -fx_mul_floor_sat(ny, mag_b),
    )


def metronome_step(
    local_tick: int,
    controller_tick: int | None,
    current_offset_us: int,
    ticks_since_heartbeat: int,
) -> dict[str, Any]:
    """Bounded slew (<=50 us/frame), clamp (<=1000 us), outlier filter (>300 ticks)."""
    degraded = ticks_since_heartbeat >= 600
    ignored_outlier = False
    if controller_tick is None:
        desired = 0 if ticks_since_heartbeat >= 180 else current_offset_us
    else:
        diff = controller_tick - local_tick
        if abs(diff) > 300:
            ignored_outlier = True
            desired = current_offset_us
        else:
            desired = max(-1000, min(1000, diff * 200))
    delta = max(-50, min(50, desired - current_offset_us))
    next_offset = max(-1000, min(1000, current_offset_us + delta))
    return {
        "next_offset_us": next_offset,
        "ignored_outlier": ignored_outlier,
        "degraded_warning": degraded,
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
    source_tick: int,
    movement_class: str,
    anomaly_margin: int = fx_parse_decimal("1.5"),
) -> str:
    if movement_class == "Teleport":
        return "AcceptSnap"
    dt_ticks = min(max(source_tick - last_tick, 1), 15)
    margin = fx_add_sat(anomaly_margin, anomaly_margin) if movement_class == "HighSpeed" else anomaly_margin
    step_per_tick = fx_div_trunc_sat(fx_hypot_floor(last_vx, last_vy), fx_from_i32(60))
    expected_max = fx_add_sat(fx_mul_floor_sat(step_per_tick, fx_from_i32(dt_ticks)), margin)
    disp = fx_hypot_floor(fx_sub_sat(new_x, last_x), fx_sub_sat(new_y, last_y))
    return "AcceptHealthy" if disp <= expected_max else "DegradeGhost"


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
        for sf in sorted(schemas_dir.rglob("*.yaml")):
            doc = yaml.safe_load(sf.read_text(encoding="utf-8"))
            for tname, tdef in (doc.get("types") or {}).items():
                self.types[tname] = tdef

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


# ---------------------------------------------------------------------------
# 5. Golden Vector Generation
# ---------------------------------------------------------------------------

def generate_all() -> None:
    VECTORS_DIR.mkdir(parents=True, exist_ok=True)
    (VECTORS_DIR / "wire_frames").mkdir(parents=True, exist_ok=True)

    # A. fixed_q32_32.json
    fixed_vectors = {
        "schema_version": 1,
        "profile": "core-math",
        "generated_by": "tools/spec-oracle/oracle.py",
        "decimal_parse": [
            {"input": s, "raw_i64": fx_parse_decimal(s)}
            for s in ["0", "1", "-1", "0.2", "0.05", "-0.05", "1.5", "-1.5", "4.0", "0.3", "-123.456"]
        ],
        "to_i32_floor": [
            {"a": a, "expected": fx_to_i32_floor(a)}
            for a in [
                0,
                fx_parse_decimal("1.5"),
                fx_parse_decimal("-1.5"),  # -2 (floor toward -inf, catches trunc-to-zero bug!)
                -1,                        # -1 (floor toward -inf!)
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
                (-1, fx_parse_decimal("0.5")),        # -1 (floor toward -inf, catches trunc-to-zero!)
                (fx_parse_decimal("-1.5"), fx_parse_decimal("0.5")),
                (fx_from_i32(100_000), fx_from_i32(100_000)),  # saturates to I64_MAX
                (fx_from_i32(-100_000), fx_from_i32(100_000)), # saturates to I64_MIN
            ]
        ],
        "div_trunc_sat": [
            {"a": a, "b": b, "expected": fx_div_trunc_sat(a, b)}
            for a, b in [
                (fx_from_i32(3), fx_from_i32(2)),
                (fx_from_i32(-3), fx_from_i32(2)),
                (-1, fx_from_i32(2)),                 # 0 (trunc toward 0, differs from mul!)
                (fx_from_i32(1), 0),                  # I64_MAX
                (fx_from_i32(-1), 0),                 # I64_MIN
                (0, 0),                               # 0
                (I64_MIN, -ONE),                      # I64_MAX saturation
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
                (I64_MAX, I64_MAX),  # saturates cleanly without 128-bit overflow
            ]
        ],
    }
    (VECTORS_DIR / "fixed_q32_32.json").write_text(
        json.dumps(fixed_vectors, indent=2) + "\n", encoding="utf-8"
    )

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
    (VECTORS_DIR / "dilation_curve.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "profile": "core-math",
                "generated_by": "tools/spec-oracle/oracle.py",
                "curve_cases": dilation_cases,
                "cross_boundary_blend_cases": blend_cases,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    # C. idempotency_ledger.json (including H+T merge-union saturation)
    ledger = IdempotencyLedger(horizon=60, bucket_capacity=3)
    steps = []
    for tick, impact_tick, uid, target in [
        (100, 100, "00000000-0000-4000-8000-000000000001", 10),
        (100, 100, "00000000-0000-4000-8000-000000000001", 10),  # Duplicate
        (100, 100, "00000000-0000-4000-8000-000000000002", 10),
        (100, 100, "00000000-0000-4000-8000-000000000003", 10),  # Fills bucket (3/3)
        (100, 100, "00000000-0000-4000-8000-000000000001", 10),  # Duplicate MUST beat Overflow!
        (100, 100, "00000000-0000-4000-8000-000000000004", 10),  # Overflow (fail-closed)
        (100, 40, "00000000-0000-4000-8000-000000000005", 10),   # Expired (100 - 40 >= 60)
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
    # Advance to tick 160 -> rotates slot 40 (100 % 60 == 40) -> recovers!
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
    # Combined Scenarios H + T: winner has 2 keys in tick 161, loser merges 2 new keys -> capacity 3 overflows!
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
    (VECTORS_DIR / "idempotency_ledger.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "profile": "arbiter",
                "generated_by": "tools/spec-oracle/oracle.py",
                "horizon": 60,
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
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    # D. movement_drain_ordering.json (catches legacy 03-mesh-arbiter-state.md:427 stale-overwrites-new & HashMap order bugs)
    stale_movements = [
        {"actor_id": 200, "origin_tick": 98, "arrival_tick": 99, "x": fx_from_i32(10)},
        {"actor_id": 100, "origin_tick": 97, "arrival_tick": 99, "x": fx_from_i32(5)},
    ]
    fresh_movements = [
        {"actor_id": 200, "origin_tick": 100, "arrival_tick": 100, "x": fx_from_i32(25)},
        {"actor_id": 50, "origin_tick": 100, "arrival_tick": 100, "x": fx_from_i32(1)},
    ]
    # Canonical rule: coalesce stale FIRST, then fresh (so newest origin_tick/arrival wins),
    # then drain in strictly ascending actor_id order (DET-02).
    coalesced: dict[int, dict[str, Any]] = {}
    for item in stale_movements + fresh_movements:
        prev = coalesced.get(item["actor_id"])
        if prev is None or (item["origin_tick"], item["arrival_tick"]) >= (
            prev["origin_tick"],
            prev["arrival_tick"],
        ):
            coalesced[item["actor_id"]] = item
    expected_drain = [coalesced[aid] for aid in sorted(coalesced)]
    (VECTORS_DIR / "movement_drain_ordering.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "profile": "arbiter",
                "generated_by": "tools/spec-oracle/oracle.py",
                "stale_buffer_movements": stale_movements,
                "external_inbox_movements": fresh_movements,
                "expected_ordered_drain": expected_drain,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    # E. wire_frames/pilot_frames.json (canonical LE bytes + 63-byte RUDP HMAC GhostUpdate + malformed inputs)
    codec = SchemaCodec()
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
        "velocity": {"x": fx_parse_decimal("0.25"), "y": fx_parse_decimal("-0.5")},
        "movement_class": "HighSpeed",
        "is_keyframe": True,
    }
    ghost_payload = codec.encode_type("GhostUpdate", ghost_val)
    assert codec.decode_strict("GhostUpdate", ghost_payload) == ghost_val
    ghost_envelope = wrap_envelope(wire_version=1, msg_type=10, payload=ghost_payload)
    test_key = bytes.fromhex("00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff")
    rudp_datagram, rudp_tag = build_rudp_datagram(
        key=test_key,
        wire_version=1,
        channel=0,  # Unreliable
        auth_epoch=3,
        sender_id=11,
        seq=99,
        ack_seq=95,
        ack_bits=0x0000_000F,
        payload=ghost_envelope,
    )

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
            "hex": (ghost_payload[:-2] + b"\x09" + ghost_payload[-1:]).hex(),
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
    # Verify oracle itself rejects every malformed case with expected_error!
    for mc in malformed_cases:
        try:
            codec.decode_strict(mc["type"], bytes.fromhex(mc["hex"]))
            raise AssertionError(f"oracle failed to reject {mc['name']}")
        except WireDecodeError as exc:
            assert exc.code == mc["expected_error"], (mc["name"], exc.code)

    (VECTORS_DIR / "wire_frames" / "pilot_frames.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "profile": "wire",
                "generated_by": "tools/spec-oracle/oracle.py",
                "valid_records": [
                    {"type": "Vec2F", "value": vec2_val, "hex": vec2_bytes.hex()},
                    {"type": "DilationConfig", "value": dilation_val, "hex": dilation_bytes.hex()},
                    {"type": "CollisionGeometry", "value": cone_val, "hex": cone_bytes.hex()},
                    {"type": "GhostUpdate", "value": ghost_val, "hex": ghost_payload.hex()},
                ],
                "authenticated_rudp_ghost_update": {
                    "hmac_key_hex": test_key.hex(),
                    "wire_version": 1,
                    "channel": 0,
                    "auth_epoch": 3,
                    "sender_id": 11,
                    "seq": 99,
                    "ack_seq": 95,
                    "ack_bits": 15,
                    "envelope_msg_type": 10,
                    "payload_value": ghost_val,
                    "envelope_hex": ghost_envelope.hex(),
                    "expected_hmac_tag_hex": rudp_tag.hex(),
                    "full_datagram_hex": rudp_datagram.hex(),
                },
                "malformed_records": malformed_cases,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    # F. collision_geometry.json (Circle overlap, query_segment_aabb LoS, mass-weighted soft separation)
    circle_cases = [
        {"cx": 0, "cy": 0, "radius": fx_from_i32(5), "px": fx_from_i32(3), "py": fx_from_i32(4), "expected": True},
        {"cx": 0, "cy": 0, "radius": fx_from_i32(5), "px": fx_from_i32(4), "py": fx_from_i32(4), "expected": False},
        {"cx": fx_parse_decimal("-2.5"), "cy": fx_parse_decimal("1.5"), "radius": fx_parse_decimal("2.0"), "px": fx_parse_decimal("-1.0"), "py": fx_parse_decimal("1.5"), "expected": True},
    ]
    for cc in circle_cases:
        assert circle_overlaps_point(cc["cx"], cc["cy"], cc["radius"], cc["px"], cc["py"]) == cc["expected"]

    los_cases = [
        # Segment crosses obstacle [4,4]-[6,6]
        {"p0x": 0, "p0y": 0, "p1x": fx_from_i32(10), "p1y": fx_from_i32(10), "min_x": fx_from_i32(4), "min_y": fx_from_i32(4), "max_x": fx_from_i32(6), "max_y": fx_from_i32(6), "expected_blocked": True},
        # Segment misses obstacle
        {"p0x": 0, "p0y": 0, "p1x": fx_from_i32(10), "p1y": 0, "min_x": fx_from_i32(4), "min_y": fx_from_i32(2), "max_x": fx_from_i32(6), "max_y": fx_from_i32(6), "expected_blocked": False},
        # Vertical segment inside x-slab hitting y-slab
        {"p0x": fx_from_i32(5), "p0y": 0, "p1x": fx_from_i32(5), "p1y": fx_from_i32(10), "min_x": fx_from_i32(4), "min_y": fx_from_i32(4), "max_x": fx_from_i32(6), "max_y": fx_from_i32(6), "expected_blocked": True},
    ]
    for lc in los_cases:
        assert query_segment_aabb(lc["p0x"], lc["p0y"], lc["p1x"], lc["p1y"], lc["min_x"], lc["min_y"], lc["max_x"], lc["max_y"]) == lc["expected_blocked"]

    sep_push_cases = []
    for ax, ay, wa, bx, by, wb in [
        (fx_parse_decimal("0.5"), 0, fx_from_i32(1), 0, 0, fx_from_i32(3)),
        (fx_parse_decimal("1.0"), 0, fx_from_i32(2), 0, 0, fx_from_i32(2)),
        (fx_parse_decimal("3.0"), 0, fx_from_i32(1), 0, 0, fx_from_i32(1)),
    ]:
        pax, pay, pbx, pby = soft_separation_push(
            ax, ay, wa, bx, by, wb, fx_parse_decimal("1.5"), fx_parse_decimal("0.3")
        )
        sep_push_cases.append(
            {
                "ax": ax, "ay": ay, "weight_a": wa,
                "bx": bx, "by": by, "weight_b": wb,
                "separation_radius": fx_parse_decimal("1.5"),
                "max_push_per_tick": fx_parse_decimal("0.3"),
                "expected_push_a": {"x": pax, "y": pay},
                "expected_push_b": {"x": pbx, "y": pby},
            }
        )
    (VECTORS_DIR / "collision_geometry.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "profile": "core-math",
                "generated_by": "tools/spec-oracle/oracle.py",
                "circle_point_cases": circle_cases,
                "segment_aabb_los_cases": los_cases,
                "soft_separation_cases": sep_push_cases,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    # G. metronome_slew.json (Scenario P deterministic slew & outlier filter)
    metro_cases = []
    offset = 0
    for local_tick, ctrl_tick, since_hb in [
        (100, 110, 0),    # +10 ticks -> desired +1000, slewed +50
        (101, 111, 0),    # slewed +100
        (102, 500, 0),    # +398 outlier -> ignored, stays +100
        (103, 103, 0),    # aligned -> desired 0, slewed +50
        (104, None, 180), # 3s loss -> decays to 0
        (105, None, 600), # 10s loss -> degraded warning
    ]:
        res = metronome_step(local_tick, ctrl_tick, offset, since_hb)
        metro_cases.append(
            {
                "local_tick": local_tick,
                "controller_tick": ctrl_tick,
                "prev_offset_us": offset,
                "ticks_since_heartbeat": since_hb,
                "expected": res,
            }
        )
        offset = res["next_offset_us"]
    (VECTORS_DIR / "metronome_slew.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "profile": "arbiter",
                "generated_by": "tools/spec-oracle/oracle.py",
                "max_slew_us_per_frame": 50,
                "max_abs_offset_us": 1000,
                "outlier_threshold_ticks": 300,
                "cases": metro_cases,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    # H. token_bucket.json (per-entity proposal rate limiting)
    tb_cap, tb_refill = 4, 1
    tb_tokens = tb_cap
    tb_steps = []
    for tick, do_refill, cost in [
        (1, False, 1),
        (1, False, 1),
        (1, False, 1),
        (1, False, 1),
        (1, False, 1),  # empty -> reject!
        (2, True, 1),   # refill +1 -> 1, accept -> 0
        (3, True, 2),   # refill +1 -> 1, cost 2 -> reject (fail-closed, remains 1!)
        (4, True, 2),   # refill +1 -> 2, cost 2 -> accept -> 0
        (10, True, 0),  # cap check
    ]:
        if do_refill:
            tb_tokens = min(tb_cap, tb_tokens + tb_refill)
        if cost == 0:
            accepted = True
        elif tb_tokens >= cost:
            tb_tokens -= cost
            accepted = True
        else:
            accepted = False
        tb_steps.append(
            {
                "tick": tick,
                "refill_before_consume": do_refill,
                "cost": cost,
                "expected_accepted": accepted,
                "expected_remaining_tokens": tb_tokens,
            }
        )
    (VECTORS_DIR / "token_bucket.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "profile": "arbiter",
                "generated_by": "tools/spec-oracle/oracle.py",
                "capacity": tb_cap,
                "refill_per_tick": tb_refill,
                "steps": tb_steps,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    # I. ghost_classification.json (T3-02 thresholds + lag-spike vs teleport validation)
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
    ghost_val_cases = [
        # Normal 1-tick step within margin
        {"last_x": 0, "last_y": 0, "last_vx": fx_from_i32(6), "last_vy": 0, "last_tick": 100, "new_x": fx_parse_decimal("0.1"), "new_y": 0, "source_tick": 101, "movement_class": "Normal"},
        # 10-tick lag spike moving at 12 u/s -> 2.0u + 1.5u margin = 3.5u -> AcceptHealthy!
        {"last_x": 0, "last_y": 0, "last_vx": fx_from_i32(12), "last_vy": 0, "last_tick": 100, "new_x": fx_parse_decimal("2.0"), "new_y": 0, "source_tick": 110, "movement_class": "Normal"},
        # Excessive jump with Normal class -> DegradeGhost!
        {"last_x": 0, "last_y": 0, "last_vx": fx_from_i32(6), "last_vy": 0, "last_tick": 100, "new_x": fx_parse_decimal("10.0"), "new_y": 0, "source_tick": 101, "movement_class": "Normal"},
        # Explicit Teleport -> AcceptSnap!
        {"last_x": 0, "last_y": 0, "last_vx": 0, "last_vy": 0, "last_tick": 100, "new_x": fx_parse_decimal("50.0"), "new_y": 0, "source_tick": 101, "movement_class": "Teleport"},
    ]
    for gv in ghost_val_cases:
        gv["expected_result"] = validate_ghost_update(
            gv["last_x"], gv["last_y"], gv["last_vx"], gv["last_vy"], gv["last_tick"],
            gv["new_x"], gv["new_y"], gv["source_tick"], gv["movement_class"],
        )
    (VECTORS_DIR / "ghost_classification.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "profile": "arbiter",
                "generated_by": "tools/spec-oracle/oracle.py",
                "ghost_high_speed_threshold": fx_parse_decimal("15.0"),
                "ghost_teleport_distance": fx_parse_decimal("25.0"),
                "ghost_anomaly_margin": fx_parse_decimal("1.5"),
                "max_ghost_gap_ticks": 15,
                "source_classification_cases": ghost_class_cases,
                "receiver_validation_cases": ghost_val_cases,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    # J. wire_frames/engine_frames.json (Phase 2 engine wire schemas + ordered_map/max_len/UTF-8 malformed tests)
    client_env_val = {
        "wire_version": 1,
        "lane": "Action",
        "client_seq": 42,
        "client_tick": 600,
        "intent_id": 1,
        "event_id": "11111111-2222-4333-8444-555555555555",
        "payload": "deadbeef",
    }
    client_env_bytes = codec.encode_type("ClientEnvelope", client_env_val)
    assert codec.decode_strict("ClientEnvelope", client_env_bytes) == client_env_val

    action_prop_val = {
        "event_id": "11111111-2222-4333-8444-555555555555",
        "entity_id": (1 << 32) | 7,
        "client_tick": 600,
        "data_epoch": 2,
        "action": {
            "variant": "Movement",
            "move_dir_x": ONE,
            "move_dir_y": -fx_parse_decimal("0.5"),
            "client_seq": 42,
        },
    }
    action_prop_bytes = codec.encode_type("ActionProposal", action_prop_val)
    assert codec.decode_strict("ActionProposal", action_prop_bytes) == action_prop_val

    sample_core = {
        "entity_id": 10,
        "position": {"x": fx_from_i32(1), "y": fx_from_i32(2)},
        "velocity": {"x": 0, "y": 0},
        "facing": 0,
        "knockback_vel": {"x": 0, "y": 0},
        "move_speed": fx_from_i32(6),
        "weight": ONE,
        "time_scale": ONE,
        "radius": fx_parse_decimal("0.5"),
        "last_movement_tick": 600,
        "is_active": True,
        "movement_class": "Normal",
    }
    sample_core_2 = dict(sample_core, entity_id=20)
    outcome_val = {
        "entity_mutations": [
            [10, {"core": sample_core, "game_ext": "aabb"}],
            [20, {"core": sample_core_2, "game_ext": "ccdd"}],
        ],
        "spawn_projectiles": [],
        "spawn_zones": [],
        "outgoing_relays": [],
        "hard_events": [],
        "downstream_notifications": [],
        "global_event_requests": [],
    }
    outcome_bytes = codec.encode_type("ActionOutcome", outcome_val)
    assert codec.decode_strict("ActionOutcome", outcome_bytes) == outcome_val

    # Build an unsorted ordered_map mutant by swapping the two entries manually!
    unsorted_outcome_bytes = (
        struct.pack("<I", 2)
        + codec.encode_type("EntityId", 20)
        + codec.encode_type("EntityRecord", {"core": sample_core_2, "game_ext": "ccdd"})
        + codec.encode_type("EntityId", 10)
        + codec.encode_type("EntityRecord", {"core": sample_core, "game_ext": "aabb"})
        + struct.pack("<IIIIII", 0, 0, 0, 0, 0, 0)
    )

    # Invalid UTF-8 in DownstreamPayload::ActionFailed
    invalid_utf8_failed = (
        struct.pack("<B", 3)  # ActionFailed variant id=3
        + uuid.UUID("11111111-2222-4333-8444-555555555555").bytes
        + struct.pack("<H", 4)
        + struct.pack("<I", 2)
        + b"\xff\xfe"
    )
    # Oversized ClientEnvelope.payload (> 65000 max_len)
    oversized_client_env = client_env_bytes[:-8] + struct.pack("<I", 65001) + b"\x00"

    edge_ws_val = {
        "variant": "WorldSnapshot",
        "server_tick": 601,
        "data_epoch": 2,
        "dilation_factor": fx_parse_decimal("0.5"),
        "entities": [
            {
                "entity_id": 10,
                "position": {"x": 100, "y": -200},
                "velocity": {"x": 10, "y": 0},
                "facing_quantized": 0,
                "is_active": True,
                "game_ext_delta": "0102",
            }
        ],
        "despawned": [99],
    }
    edge_ws_bytes = codec.encode_type("EdgeEnvelope", edge_ws_val)
    assert codec.decode_strict("EdgeEnvelope", edge_ws_bytes) == edge_ws_val

    ctrl_epoch_val = {
        "variant": "PrepareDataEpoch",
        "manifest": {
            "new_epoch": 3,
            "asset_uri": "https://cdn.example.invalid/epochs/v3.bin",
            "sha256": "aa" * 32,
        },
    }
    ctrl_epoch_bytes = codec.encode_type("ControllerCommand", ctrl_epoch_val)
    assert codec.decode_strict("ControllerCommand", ctrl_epoch_bytes) == ctrl_epoch_val

    engine_malformed = [
        {
            "name": "action_outcome_unsorted_ordered_map",
            "type": "ActionOutcome",
            "hex": unsorted_outcome_bytes.hex(),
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

    (VECTORS_DIR / "wire_frames" / "engine_frames.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "profile": "wire",
                "generated_by": "tools/spec-oracle/oracle.py",
                "valid_records": [
                    {"type": "ClientEnvelope", "value": client_env_val, "hex": client_env_bytes.hex()},
                    {"type": "ActionProposal", "value": action_prop_val, "hex": action_prop_bytes.hex()},
                    {"type": "ActionOutcome", "value": outcome_val, "hex": outcome_bytes.hex()},
                    {"type": "EdgeEnvelope", "value": edge_ws_val, "hex": edge_ws_bytes.hex()},
                    {"type": "ControllerCommand", "value": ctrl_epoch_val, "hex": ctrl_epoch_bytes.hex()},
                ],
                "malformed_records": engine_malformed,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    # K. wire_frames/arpg_frames.json (canonical LE round-trip for ARPG template schemas)
    arpg_ext_val = {
        "hp": 1000,
        "max_hp": 1200,
        "resource": 250,
        "max_resource": 300,
        "level": 42,
        "faction_id": 1,
        "is_dead": False,
        "offensive": {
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
        },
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
        "logout_fuse_ticks": 600,
    }
    arpg_ext_bytes = codec.encode_type("ArpgEntityExt", arpg_ext_val)
    assert codec.decode_strict("ArpgEntityExt", arpg_ext_bytes) == arpg_ext_val

    arpg_cast_val = {
        "variant": "GroundTargeted",
        "destination": {"x": fx_parse_decimal("42.5"), "y": fx_parse_decimal("-10.25")},
        "ability_id": 1001,
    }
    arpg_cast_bytes = codec.encode_type("AbilityCastPayload", arpg_cast_val)
    assert codec.decode_strict("AbilityCastPayload", arpg_cast_bytes) == arpg_cast_val

    arpg_meta_val = {
        "variant": "LfgEnqueue",
        "activity": {"variant": "Dungeon", "dungeon_id": 7},
        "role": "Tank",
    }
    arpg_meta_bytes = codec.encode_type("ArpgMetaRequest", arpg_meta_val)
    assert codec.decode_strict("ArpgMetaRequest", arpg_meta_bytes) == arpg_meta_val

    arpg_hard_val = {
        "variant": "PendingTransactionResult",
        "tx_id": "22222222-3333-4444-8555-666666666666",
        "character_id": "77777777-8888-4999-8aaa-bbbbbbbbbbbb",
        "status": "Confirmed",
        "reason": "ok",
    }
    arpg_hard_bytes = codec.encode_type("ArpgHardEvent", arpg_hard_val)
    assert codec.decode_strict("ArpgHardEvent", arpg_hard_bytes) == arpg_hard_val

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

    (VECTORS_DIR / "wire_frames" / "arpg_frames.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "profile": "arpg",
                "generated_by": "tools/spec-oracle/oracle.py",
                "valid_records": [
                    {"type": "ArpgEntityExt", "value": arpg_ext_val, "hex": arpg_ext_bytes.hex()},
                    {"type": "AbilityCastPayload", "value": arpg_cast_val, "hex": arpg_cast_bytes.hex()},
                    {"type": "ArpgMetaRequest", "value": arpg_meta_val, "hex": arpg_meta_bytes.hex()},
                    {"type": "ArpgHardEvent", "value": arpg_hard_val, "hex": arpg_hard_bytes.hex()},
                ],
                "malformed_records": arpg_malformed,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print("spec-oracle: generated 11 conformance vector files in conformance/vectors/.")


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "generate"
    if cmd == "generate":
        generate_all()
        return 0
    print(f"unknown command: {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
