#!/usr/bin/env python3
"""
tools/spec-oracle/test_mutants.py — Behavioral mutant & validator proof suite.

Verifies two critical properties:
  1. Every conformance vector catches realistic implementation bugs (mutants):
     - trunc-to-zero Q32.32 rounding
     - positive-feedback & under-gained metronome loops (closed-loop 300-tick SLA proof)
     - wrong heartbeat-loss decay rate (50 vs 10 us/frame)
     - unnormalized soft separation & missing coincident tie-break
     - inclusive max-edge LOS slab bug & unrotated Box collision bug
     - missing lazy token-bucket refill & partial debit on insufficient tokens
     - Ghost lag-spike dt=1 bug & wrong 1.5m vs 0.75m margin
     - Ledger missing future-skew guard & naive merge-overflow without saturation latch
     - Unsorted & duplicate ordered_map wire keys
  2. `tools/spec-check/check.py` catches injected schema, proto, SQL, JSON, prose-symbol,
     and orphan-gap violations (zero silent passes).
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import sys
import tempfile

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
VECTORS_DIR = REPO_ROOT / "conformance" / "vectors"

# Load oracle and spec-check modules directly by path.
def _load_module(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


oracle = _load_module("spec_oracle", REPO_ROOT / "tools" / "spec-oracle" / "oracle.py")
spec_check = _load_module("spec_check", REPO_ROOT / "tools" / "spec-check" / "check.py")


# ---------------------------------------------------------------------------
# 1. Conformance Vector Mutant Proof Tests
# ---------------------------------------------------------------------------

def test_rounding_and_trig_mutants() -> None:
    data = json.loads((VECTORS_DIR / "fixed_q32_32.json").read_text(encoding="utf-8"))

    # Mutant 1: trunc-toward-zero for to_i32_floor
    assert any(int(c["a"] / (1 << 32)) != c["expected"] for c in data["to_i32_floor"]), (
        "fixed_q32_32.json failed to catch trunc-to-zero to_i32 mutant"
    )

    # Mutant 2: trunc-toward-zero for mul_floor_sat
    def _trunc_mul(a: int, b: int) -> int:
        prod = a * b
        sign = -1 if prod < 0 else 1
        return (abs(prod) >> 32) * sign

    assert any(_trunc_mul(c["a"], c["b"]) != c["expected"] for c in data["mul_floor_sat"]), (
        "fixed_q32_32.json failed to catch trunc-to-zero mul mutant"
    )

    # Verify Q32.32 trig vectors exist and cos(0)==1, sin(pi/2)==1, cos(pi)==-1
    trig = data["trig_rad"]
    assert trig[0]["expected_cos"] == oracle.ONE
    assert trig[1]["expected_sin"] == oracle.ONE
    assert trig[2]["expected_cos"] == -oracle.ONE


def test_dilation_850_is_not_legacy_052() -> None:
    data = json.loads((VECTORS_DIR / "dilation_curve.json").read_text(encoding="utf-8"))
    case_850 = next(
        c for c in data["curve_cases"] if c["entity_count"] == 850 and c["curve_exponent"] == 2
    )
    assert case_850["approx_decimal"].startswith("0.5061"), case_850


def test_movement_drain_mutants() -> None:
    data = json.loads((VECTORS_DIR / "movement_drain_ordering.json").read_text(encoding="utf-8"))
    legacy = {}
    for item in data["external_inbox_movements"] + data["stale_buffer_movements"]:
        legacy[item["actor_id"]] = item
    expected_200 = next(x for x in data["expected_ordered_drain"] if x["actor_id"] == 200)
    assert legacy[200]["x"] != expected_200["x"], "failed to catch stale-overwrites-fresh mutant"
    ids = [x["actor_id"] for x in data["expected_ordered_drain"]]
    assert ids == sorted(ids), "expected_ordered_drain not ascending"


def test_metronome_sign_gain_and_decay_mutants() -> None:
    metro = json.loads((VECTORS_DIR / "metronome_slew.json").read_text(encoding="utf-8"))

    # 1. Closed-loop proof: canonical -200 us/tick converges within <= 300 ticks.
    conv = metro["convergence_300_tick_sla"]
    assert conv["converged_at_controller_step"] is not None
    assert conv["converged_at_controller_step"] <= 300
    assert abs(conv["final_tick_diff"]) <= 1

    # 2. Mutant: positive-feedback sign bug (+200 us/tick) MUST DIVERGE!
    pos_mutant = oracle.simulate_metronome_convergence(initial_lag_ticks=10, max_ticks=300, gain_us_per_tick=+200)
    assert pos_mutant["converged_at_controller_step"] is None
    assert pos_mutant["final_tick_diff"] > 15, f"expected divergence, got {pos_mutant}"

    # 3. Mutant: under-gained -50 us/tick (too slow to meet 300-tick SLA from 10-tick lag)
    weak_mutant = oracle.simulate_metronome_convergence(initial_lag_ticks=10, max_ticks=300, gain_us_per_tick=-50)
    assert weak_mutant["converged_at_controller_step"] is None or weak_mutant["converged_at_controller_step"] > 300

    # 4. Step vectors catch unclamped slew, wrong sign, outlier, and 50 vs 10 us/frame decay
    assert metro["cases"][0]["expected"]["next_offset_us"] == -50
    assert metro["cases"][2]["expected"]["ignored_outlier"] is True
    assert metro["cases"][4]["prev_offset_us"] == -50
    assert metro["cases"][4]["expected"]["next_offset_us"] == -40  # 10 us/frame decay, not 50!


def test_collision_los_and_separation_mutants() -> None:
    col = json.loads((VECTORS_DIR / "collision_geometry.json").read_text(encoding="utf-8"))

    # 1. Mutant: inclusive max-edge LOS slab test fails max_x=6 grazing vectors
    def _inclusive_los_mutant(c: dict) -> bool:
        tmin, tmax = 0, oracle.ONE
        for p0, p1, bmin, bmax in (
            (c["p0x"], c["p1x"], c["min_x"], c["max_x"]),
            (c["p0y"], c["p1y"], c["min_y"], c["max_y"]),
        ):
            d = oracle.fx_sub_sat(p1, p0)
            if d == 0:
                if p0 < bmin or p0 > bmax:
                    return False
            else:
                t1 = oracle.fx_div_trunc_sat(oracle.fx_sub_sat(bmin, p0), d)
                t2 = oracle.fx_div_trunc_sat(oracle.fx_sub_sat(bmax, p0), d)
                lo, hi = (t1, t2) if t1 <= t2 else (t2, t1)
                tmin = max(tmin, lo)
                tmax = min(tmax, hi)
                if tmin > tmax:
                    return False
        return True

    assert any(_inclusive_los_mutant(c) != c["expected_blocked"] for c in col["segment_aabb_los_cases"]), (
        "collision_geometry.json failed to catch inclusive max-edge LOS mutant"
    )

    # 2. Mutant: unrotated Box ignores rotation_rad
    assert any(
        oracle.rotated_box_overlaps_point(
            c["ox"], c["oy"], c["width"], c["length"], 0, c["px"], c["py"]
        ) != c["expected"]
        for c in col["rotated_box_point_cases"]
    ), "collision_geometry.json failed to catch unrotated Box mutant"

    # 3. Mutant: unnormalized separation (legacy overlap * share without / sep_radius)
    eq_case = col["soft_separation_cases"][1]  # dist=1.0, sep=1.5, wa=wb=2 -> normalized ~0.1667, unnormalized=0.25
    unnorm_mag = oracle.fx_mul_floor_sat(
        oracle.fx_sub_sat(eq_case["separation_radius"], eq_case["ax"]),
        oracle.fx_parse_decimal("0.5"),
    )
    assert unnorm_mag != eq_case["expected_push_a"]["x"], (
        "collision_geometry.json failed to catch unnormalized separation mutant"
    )

    # 4. Mutant: coincident entities returning (0, 0) instead of deterministic X-axis split
    coinc = col["soft_separation_cases"][3]
    assert coinc["expected_push_a"]["x"] > 0 and coinc["expected_push_b"]["x"] < 0


def test_ledger_future_skew_and_merge_mutants() -> None:
    data = json.loads((VECTORS_DIR / "idempotency_ledger.json").read_text(encoding="utf-8"))
    defer_step = next(s for s in data["steps"] if s.get("impact_tick") == 102)
    assert defer_step["expected"] == "DeferUntilTick"
    far_future = next(s for s in data["steps"] if s.get("impact_tick") == 120)
    assert far_future["expected"] == "Expired"

    ht = data["merge_overflow_scenario_H_plus_T"]
    assert ht["expected_merge_result"]["saturated"] is True
    assert ht["replay_dropped_key_at_tick_162_expected"] == "Overflow"


def test_token_bucket_and_ghost_mutants() -> None:
    tb = json.loads((VECTORS_DIR / "token_bucket.json").read_text(encoding="utf-8"))
    # Step 4: tick=2, cost=3 when tokens=1 -> reject & retain 1 token (catches partial-debit mutant)
    assert tb["steps"][4]["expected_accepted"] is False
    assert tb["steps"][4]["expected_remaining_tokens"] == 1
    # Step 6: tick=10 lazy refill from tick=3 (+14 capped to 6), cost=1 -> 5 (catches missing lazy refill)
    assert tb["steps"][6]["expected_accepted"] is True
    assert tb["steps"][6]["expected_remaining_tokens"] == 5

    ghost = json.loads((VECTORS_DIR / "ghost_classification.json").read_text(encoding="utf-8"))
    # Lag spike dt=10 -> AcceptHealthy (catches dt=1 mutant)
    assert ghost["receiver_validation_cases"][1]["expected_result"] == "AcceptHealthy"
    # 1.2m jump on Normal 6 m/s (1 tick) -> DegradeGhost with 0.75m margin (catches legacy 1.5m margin mutant!)
    jump_12 = ghost["receiver_validation_cases"][2]
    assert jump_12["expected_result"] == "DegradeGhost"
    legacy_margin_res = oracle.validate_ghost_update(
        jump_12["last_x"], jump_12["last_y"], jump_12["last_vx"], jump_12["last_vy"],
        jump_12["last_tick"], jump_12["new_x"], jump_12["new_y"], jump_12["new_vx"],
        jump_12["new_vy"], jump_12["source_tick"], jump_12["movement_class"],
        anomaly_margin=oracle.fx_parse_decimal("1.5"),
    )
    assert legacy_margin_res != jump_12["expected_result"]


def test_wire_codec_duplicate_ordered_map_rejection() -> None:
    codec = oracle.SchemaCodec()
    # Encoder MUST reject duplicate keys in ordered_map!
    try:
        codec.encode_type("ordered_map<u32, u64>", [[10, 100], [10, 200]], max_len=32)
        raise AssertionError("SchemaCodec.encode_type failed to reject duplicate ordered_map keys")
    except ValueError as exc:
        assert "duplicate" in str(exc).lower()

    ef = json.loads((VECTORS_DIR / "wire_frames" / "engine_frames.json").read_text(encoding="utf-8"))
    names = {m["name"] for m in ef["malformed_records"]}
    assert "action_outcome_unsorted_ordered_map" in names
    assert "action_outcome_duplicate_ordered_map_key" in names


# ---------------------------------------------------------------------------
# 2. spec-check Negative Injection Proof Tests
# ---------------------------------------------------------------------------

def test_spec_check_catches_injected_violations() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = pathlib.Path(td)
        eng = root / "engine"
        eng.mkdir()
        (eng / "bad.yaml").write_text(
            "schema_version: 1\n"
            "namespace: engine.bad\n"
            "types:\n"
            "  BadRec:\n"
            "    kind: record\n"
            "    fields:\n"
            "      - { name: hp, type: i64 }\n"
            "      - { name: buf, type: bytes, max_len: -1 }\n"
            "  BadConsts:\n"
            "    kind: const_group\n"
            "    type: u16\n"
            "    values:\n"
            "      - { name: TOO_BIG, value: 1000000 }\n",
            encoding="utf-8",
        )
        errs: list[str] = []
        spec_check.validate_schema_dir(root, errs, root=root, check_size_budgets=False)
        joined = "\n".join(errs)
        assert "BOUND-01" in joined, f"missed engine hp leak: {errs}"
        assert "positive integer" in joined, f"missed max_len <= 0: {errs}"
        assert "out of range" in joined, f"missed u16 const overflow: {errs}"

    # Proto float/double + ARPG leak rejection
    proto_errs: list[str] = []
    spec_check.validate_proto_text("test.proto", "message M { double x = 1; int64 hp = 2; }", proto_errs)
    assert any("DET-01" in e for e in proto_errs) and any("BOUND-01" in e for e in proto_errs)

    # SQL SMALLINT u16, FLOAT, and trailing comma rejection
    sql_errs: list[str] = []
    spec_check.validate_sql_text(
        "test.sql",
        "CREATE TABLE t (base_item_id SMALLINT, dmg DOUBLE PRECISION, );",
        sql_errs,
    )
    assert any("SMALLINT" in e for e in sql_errs)
    assert any("DET-01" in e for e in sql_errs)
    assert any("trailing comma" in e for e in sql_errs)

    # sample_abilities.json float literal rejection
    json_errs: list[str] = []
    spec_check.validate_sample_abilities_text(
        "sample.json",
        '{"abilities": [{"ability_id": 1, "radius": 1.5}]}',
        {"T0CombatCritical"},
        json_errs,
    )
    assert any("DET-01" in e for e in json_errs)

    # Prose <-> Schema symbol drift rejection
    real_errs: list[str] = []
    idx = spec_check.check_schemas(real_errs)
    assert not real_errs
    sym_errs: list[str] = []
    spec_check.validate_prose_symbols(
        "spec/engine/fake.md",
        ["Use `ControllerCommand::FakeVariant` and `EntityCore.hp` here."],
        idx,
        sym_errs,
    )
    assert any("FakeVariant" in e for e in sym_errs)
    assert any("EntityCore.hp" in e for e in sym_errs)

    # Two-way gap bijection rejection (orphan gap)
    gap_errs: list[str] = []
    spec_check.validate_gaps({"T1-01"}, {"T1-01"}, {"T1-01", "T9-99"}, gap_errs)
    assert any("Orphan gap file" in e and "T9-99" in e for e in gap_errs)


def main() -> int:
    test_rounding_and_trig_mutants()
    test_dilation_850_is_not_legacy_052()
    test_movement_drain_mutants()
    test_metronome_sign_gain_and_decay_mutants()
    test_collision_los_and_separation_mutants()
    test_ledger_future_skew_and_merge_mutants()
    test_token_bucket_and_ghost_mutants()
    test_wire_codec_duplicate_ordered_map_rejection()
    test_spec_check_catches_injected_violations()
    print("test_mutants PASSED (all simulation mutants & spec-check negative injections caught).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
