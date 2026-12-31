#!/usr/bin/env python3
"""
tools/spec-oracle/test_mutants.py — Verifies that generated conformance vectors
catch seeded bugs (trunc-to-zero mul/to_i32, unordered movement drain,
stale-overwrites-new movement, and naive merge-overflow without saturation).
"""

from __future__ import annotations

import json
import pathlib
import sys

VECTORS_DIR = pathlib.Path(__file__).resolve().parents[2] / "conformance" / "vectors"


def test_rounding_mutant_caught() -> None:
    data = json.loads((VECTORS_DIR / "fixed_q32_32.json").read_text(encoding="utf-8"))
    # Mutant 1: trunc-toward-zero instead of floor for to_i32_floor
    caught_to_i32 = False
    for case in data["to_i32_floor"]:
        a = case["a"]
        mutant = int(a / (1 << 32))  # truncates toward 0
        if mutant != case["expected"]:
            caught_to_i32 = True
            break
    assert caught_to_i32, "fixed_q32_32.json failed to catch trunc-to-zero to_i32 mutant"

    # Mutant 2: trunc-toward-zero instead of floor for mul_floor_sat
    caught_mul = False
    for case in data["mul_floor_sat"]:
        prod = case["a"] * case["b"]
        sign = -1 if prod < 0 else 1
        mutant = (abs(prod) >> 32) * sign
        if mutant != case["expected"]:
            caught_mul = True
            break
    assert caught_mul, "fixed_q32_32.json failed to catch trunc-to-zero mul mutant"


def test_dilation_850_is_not_legacy_052() -> None:
    data = json.loads((VECTORS_DIR / "dilation_curve.json").read_text(encoding="utf-8"))
    case_850 = next(
        c for c in data["curve_cases"] if c["entity_count"] == 850 and c["curve_exponent"] == 2
    )
    assert case_850["approx_decimal"].startswith("0.5061"), case_850


def test_movement_drain_mutant_caught() -> None:
    data = json.loads((VECTORS_DIR / "movement_drain_ordering.json").read_text(encoding="utf-8"))
    # Legacy bug: fresh chained BEFORE stale so stale overwrites fresh for actor 200!
    legacy = {}
    for item in data["external_inbox_movements"] + data["stale_buffer_movements"]:
        legacy[item["actor_id"]] = item
    assert legacy[200]["x"] != next(
        x for x in data["expected_ordered_drain"] if x["actor_id"] == 200
    )["x"], "movement_drain_ordering.json failed to catch legacy stale-overwrites-fresh bug"
    # Verify strictly ascending actor_id order
    ids = [x["actor_id"] for x in data["expected_ordered_drain"]]
    assert ids == sorted(ids), "expected_ordered_drain not sorted"


def test_ledger_h_plus_t_mutant_caught() -> None:
    data = json.loads((VECTORS_DIR / "idempotency_ledger.json").read_text(encoding="utf-8"))
    ht = data["merge_overflow_scenario_H_plus_T"]
    assert ht["expected_merge_result"]["saturated"] is True
    assert ht["replay_dropped_key_at_tick_162_expected"] == "Overflow"


def test_phase2_mutants_caught() -> None:
    # Metronome unclamped slew mutant
    metro = json.loads((VECTORS_DIR / "metronome_slew.json").read_text(encoding="utf-8"))
    first = metro["cases"][0]
    assert first["expected"]["next_offset_us"] == 50  # unclamped mutant gives 1000
    outlier = metro["cases"][2]
    assert outlier["expected"]["ignored_outlier"] is True

    # Token bucket partial-debit mutant on insufficient tokens
    tb = json.loads((VECTORS_DIR / "token_bucket.json").read_text(encoding="utf-8"))
    reject_cost2 = tb["steps"][6]
    assert reject_cost2["expected_accepted"] is False
    assert reject_cost2["expected_remaining_tokens"] == 1

    # Ghost lag-spike (dt=10 ticks) vs anomaly mutant
    ghost = json.loads((VECTORS_DIR / "ghost_classification.json").read_text(encoding="utf-8"))
    lag_case = ghost["receiver_validation_cases"][1]
    assert lag_case["expected_result"] == "AcceptHealthy"  # naive dt=1 mutant returns DegradeGhost!
    anomaly_case = ghost["receiver_validation_cases"][2]
    assert anomaly_case["expected_result"] == "DegradeGhost"

    # Unsorted ordered_map wire frame present in engine_frames.json
    ef = json.loads((VECTORS_DIR / "wire_frames" / "engine_frames.json").read_text(encoding="utf-8"))
    names = {m["name"] for m in ef["malformed_records"]}
    assert "action_outcome_unsorted_ordered_map" in names


def main() -> int:
    test_rounding_mutant_caught()
    test_dilation_850_is_not_legacy_052()
    test_movement_drain_mutant_caught()
    test_ledger_h_plus_t_mutant_caught()
    test_phase2_mutants_caught()
    print("test_mutants PASSED (all seeded bugs caught by conformance vectors).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
