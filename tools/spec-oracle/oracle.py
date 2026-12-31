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
    print("spec-oracle: generated 5 conformance vector files in conformance/vectors/.")


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "generate"
    if cmd == "generate":
        generate_all()
        return 0
    print(f"unknown command: {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
