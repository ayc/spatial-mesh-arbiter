#!/usr/bin/env python3
"""
tools/spec-oracle/test_mutants.py — Behavioral mutant & validator proof suite.

Verifies two critical properties:
  1. Every conformance vector catches realistic implementation bugs (mutants):
     - trunc-to-zero Q32.32 rounding
     - phase-shifted sin(theta)=cos(theta-pi/2) bug (sin(0)!=0 breaking 2x2 Box corner (1,1))
     - positive-feedback & under-gained metronome loops at canonical 10Hz periodic cadence
     - wrong heartbeat-loss decay rate (50 vs 10 us/frame) & >= vs > 180/600 boundary bug
     - unnormalized soft separation & missing coincident tie-break
     - inclusive max-edge LOS slab bug, premature Q32.32 division corner-touch LOS bug, & unrotated Box bug
     - missing lazy token-bucket refill & partial debit on insufficient tokens
     - Ghost lag-spike dt=1 bug, legacy 1.5m margin, & unobstructed vs wall-blocked HighSpeed sweep
     - Ledger missing future-skew guard on both try_record and merge_bucket_snapshot,
       naive merge-overflow without saturation latch, & EntitySnapshot.recent_ledger_saturated latch
     - Movement drain stale-overwrites-fresh & older client_seq overwriting newer client_seq
     - Unsorted & duplicate ordered_map wire keys, plus real 40B ClientMovementInput & Commit handoff_tick parity
  2. `tools/spec-check/check.py` catches injected schema, default-range, wire-budget, proto,
     SQL, sample_abilities.json, scenarios_a_to_t.json, prose-symbol, inline-brace, and gap violations.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import sys
import tempfile

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
VECTORS_DIR = REPO_ROOT / "conformance" / "vectors"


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

    # Mutant 3: phase-shifted sin(theta) = cos(theta - pi/2) gives sin(0) != 0!
    trig = data["trig_rad"]
    assert trig[0]["expected_cos"] == oracle.ONE
    assert trig[0]["expected_sin"] == 0, f"sin(0) must be bit-exact 0, got {trig[0]['expected_sin']}"
    assert trig[2]["expected_cos"] == -oracle.ONE
    assert trig[2]["expected_sin"] == 0, f"sin(pi) must be bit-exact 0, got {trig[2]['expected_sin']}"
    mutant_sin0 = oracle.fx_cos_rad(oracle.fx_sub_sat(0, oracle.HALF_PI_Q32))
    assert mutant_sin0 != trig[0]["expected_sin"], "failed to catch cos(theta-pi/2) sin(0) bug"


def test_dilation_850_is_not_legacy_052() -> None:
    data = json.loads((VECTORS_DIR / "dilation_curve.json").read_text(encoding="utf-8"))
    case_850 = next(
        c for c in data["curve_cases"] if c["entity_count"] == 850 and c["curve_exponent"] == 2
    )
    assert case_850["approx_decimal"].startswith("0.5061"), case_850


def test_movement_drain_mutants() -> None:
    data = json.loads((VECTORS_DIR / "movement_drain_ordering.json").read_text(encoding="utf-8"))

    # Mutant 1: draining external_inbox before stale_buffer lets stale overwrite fresh (actor 200)
    legacy = {}
    for item in data["external_inbox_movements"] + data["stale_buffer_movements"]:
        legacy[item["actor_id"]] = item
    expected_200 = next(x for x in data["expected_ordered_drain"] if x["actor_id"] == 200)
    assert legacy[200]["x"] != expected_200["x"], "failed to catch stale-overwrites-fresh mutant"

    # Mutant 2: unconditional overwrite in Step C lets reordered older client_seq=10 clobber seq=12 (actor 300)!
    uncond = {}
    for item in data["stale_buffer_movements"] + data["external_inbox_movements"]:
        uncond[item["actor_id"]] = item
    expected_300 = next(x for x in data["expected_ordered_drain"] if x["actor_id"] == 300)
    assert expected_300["client_seq"] == 12
    assert uncond[300]["client_seq"] != expected_300["client_seq"], (
        "failed to catch unconditional overwrite clobbering newer client_seq"
    )

    ids = [x["actor_id"] for x in data["expected_ordered_drain"]]
    assert ids == sorted(ids), "expected_ordered_drain not ascending"


def test_metronome_sign_gain_cadence_and_boundary_mutants() -> None:
    metro = json.loads((VECTORS_DIR / "metronome_slew.json").read_text(encoding="utf-8"))

    # 1. Closed-loop proof at real 10Hz periodic cadence (every 6 ticks): converges within <= 300 ticks!
    conv = metro["convergence_300_tick_sla"]
    assert conv["heartbeat_interval_ticks"] == 6
    assert conv["converged_at_controller_step"] is not None
    assert conv["converged_at_controller_step"] <= 300
    assert abs(conv["final_tick_diff"]) <= 1

    # 2. Mutant: positive-feedback sign bug (gain_us_per_tick=-200 -> negated=+200) MUST DIVERGE!
    pos_mutant = oracle.simulate_metronome_convergence(
        initial_lag_ticks=10, max_ticks=300, gain_us_per_tick=-200, heartbeat_interval_ticks=6
    )
    assert pos_mutant["converged_at_controller_step"] is None
    assert pos_mutant["final_tick_diff"] > 15, f"expected divergence, got {pos_mutant}"

    # 3. Mutant: under-gained 50 us/tick (too slow to meet 300-tick SLA from 10-tick lag)
    weak_mutant = oracle.simulate_metronome_convergence(
        initial_lag_ticks=10, max_ticks=300, gain_us_per_tick=50, heartbeat_interval_ticks=6
    )
    assert weak_mutant["converged_at_controller_step"] is None or weak_mutant["converged_at_controller_step"] > 300

    # 4. Exact boundary checks: > 180 (not >= 180) and > 600 (not >= 600), continuous slew between heartbeats!
    cases = metro["cases"]
    assert cases[0]["expected"]["next_offset_us"] == -50
    assert cases[1]["controller_tick"] is None and cases[1]["expected"]["next_offset_us"] == -100  # continuous per-frame slew
    assert cases[2]["expected"]["ignored_outlier"] is True
    assert cases[4]["ticks_since_heartbeat"] == 180 and cases[4]["expected"]["next_offset_us"] == -50  # 180 is NOT stale
    assert cases[5]["ticks_since_heartbeat"] == 181 and cases[5]["expected"]["next_offset_us"] == -40  # 181 decays by 10 us/frame
    assert cases[6]["ticks_since_heartbeat"] == 600 and cases[6]["expected"]["degraded_warning"] is False
    assert cases[7]["ticks_since_heartbeat"] == 601 and cases[7]["expected"]["degraded_warning"] is True


def test_collision_los_and_separation_mutants() -> None:
    col = json.loads((VECTORS_DIR / "collision_geometry.json").read_text(encoding="utf-8"))

    # 1. Mutant: inclusive max-edge LOS slab test fails max_x=6 & max-corner (1,1) vectors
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

    # 2. Mutant: premature Q32.32 division LOS test misses exact inclusive corner (0,0) at t=1/3!
    def _q32_trunc_los_mutant(c: dict) -> bool:
        t_enter, t_exit = 0, oracle.ONE
        dx = oracle.fx_sub_sat(c["p1x"], c["p0x"])
        dy = oracle.fx_sub_sat(c["p1y"], c["p0y"])
        for p0, d, bmin, bmax in ((c["p0x"], dx, c["min_x"], c["max_x"]), (c["p0y"], dy, c["min_y"], c["max_y"])):
            if d == 0:
                if p0 < bmin or p0 >= bmax:
                    return False
            else:
                t0 = oracle.fx_div_trunc_sat(oracle.fx_sub_sat(bmin, p0), d)
                t1 = oracle.fx_div_trunc_sat(oracle.fx_sub_sat(bmax, p0), d)
                lo, hi = (t0, t1) if t0 <= t1 else (t1, t0)
                t_enter = max(t_enter, lo)
                t_exit = min(t_exit, hi)
                if t_enter > t_exit:
                    return False
        def _in(t: int) -> bool:
            px = oracle.fx_add_sat(c["p0x"], oracle.fx_mul_floor_sat(dx, t))
            py = oracle.fx_add_sat(c["p0y"], oracle.fx_mul_floor_sat(dy, t))
            return (c["min_x"] <= px < c["max_x"]) and (c["min_y"] <= py < c["max_y"])
        tm = oracle.fx_div_trunc_sat(oracle.fx_add_sat(t_enter, t_exit), oracle.fx_from_i32(2))
        return _in(tm) or _in(t_enter) or _in(t_exit)

    assert any(_q32_trunc_los_mutant(c) != c["expected_blocked"] for c in col["segment_aabb_los_cases"]), (
        "collision_geometry.json failed to catch Q32.32 premature-division corner-touch LOS mutant"
    )

    # 3. Mutant: unrotated Box ignores rotation_rad AND phase-shifted sin(0)!=0 breaks 2x2 corner (1,1)
    assert any(
        oracle.rotated_box_overlaps_point(
            c["ox"], c["oy"], c["width"], c["length"], 0, c["px"], c["py"]
        ) != c["expected"]
        for c in col["rotated_box_point_cases"]
    ), "collision_geometry.json failed to catch unrotated Box mutant"

    corner_case = col["rotated_box_point_cases"][1]
    assert corner_case["expected"] is True
    bad_s = oracle.fx_cos_rad(oracle.fx_sub_sat(0, oracle.HALF_PI_Q32))
    bad_local_x = oracle.fx_add_sat(oracle.fx_mul_floor_sat(corner_case["px"], oracle.ONE), oracle.fx_mul_floor_sat(corner_case["py"], bad_s))
    bad_local_y = oracle.fx_add_sat(oracle.fx_mul_floor_sat(-corner_case["px"], bad_s), oracle.fx_mul_floor_sat(corner_case["py"], oracle.ONE))
    assert not (abs(bad_local_x) <= oracle.ONE and abs(bad_local_y) <= oracle.ONE), (
        "corner_case failed to catch sin(0) != 0 Box corner bug"
    )

    # 4. Mutant: unnormalized separation
    eq_case = col["soft_separation_cases"][1]
    unnorm_mag = oracle.fx_mul_floor_sat(
        oracle.fx_sub_sat(eq_case["separation_radius"], eq_case["ax"]),
        oracle.fx_parse_decimal("0.5"),
    )
    assert unnorm_mag != eq_case["expected_push_a"]["x"]

    # 5. Coincident deterministic X-axis split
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

    # Future-tick merge import deferral proof (catches naive direct-into-future-slot mutant wiped by on_tick_start!)
    fut = data["future_tick_merge_deferral"]
    assert fut["expected_import_result"]["deferred"] is True
    assert fut["replay_after_on_tick_start_103_expected"] == "Duplicate"
    # Execute naive mutant directly without future-tick guard:
    naive = oracle.IdempotencyLedger(horizon=60, bucket_capacity=3)
    naive.buckets[103 % 60].try_insert(tuple(fut["key"]))
    naive.on_tick_start(103)
    assert naive.try_record(103, 103, fut["key"][0], fut["key"][1]) == "Inserted", (
        "naive future-slot mutant should have been wiped (proving our deferral vector catches it)"
    )

    # EntitySnapshot.recent_ledger_saturated fail-closed latch proof
    sat = data["entity_handoff_recent_ledger_saturated"]
    assert sat["known_key_expected"] == "Duplicate"
    assert sat["unknown_key_expected"] == "Overflow"


def test_token_bucket_and_ghost_mutants() -> None:
    tb = json.loads((VECTORS_DIR / "token_bucket.json").read_text(encoding="utf-8"))
    assert tb["steps"][4]["expected_accepted"] is False
    assert tb["steps"][4]["expected_remaining_tokens"] == 1
    assert tb["steps"][6]["expected_accepted"] is True
    assert tb["steps"][6]["expected_remaining_tokens"] == 5

    ghost = json.loads((VECTORS_DIR / "ghost_classification.json").read_text(encoding="utf-8"))
    cases = ghost["receiver_validation_cases"]
    # Lag spike dt=10 -> AcceptHealthy
    assert cases[1]["expected_result"] == "AcceptHealthy"
    # Normal 1.2m jump -> DegradeGhost (catches legacy 1.5m margin mutant!)
    jump_12 = cases[2]
    assert jump_12["expected_result"] == "DegradeGhost"
    legacy_margin_res = oracle.validate_ghost_update(
        jump_12["last_x"], jump_12["last_y"], jump_12["last_vx"], jump_12["last_vy"],
        jump_12["last_tick"], jump_12["new_x"], jump_12["new_y"], jump_12["new_vx"],
        jump_12["new_vy"], jump_12["source_tick"], jump_12["movement_class"],
        anomaly_margin=oracle.fx_parse_decimal("1.5"),
    )
    assert legacy_margin_res != jump_12["expected_result"]
    # Unobstructed HighSpeed dash (3.0m) -> AcceptHealthy; wall-blocked HighSpeed dash -> DegradeGhost!
    assert cases[3]["expected_result"] == "AcceptHealthy"
    assert cases[4]["expected_result"] == "DegradeGhost"
    assert cases[5]["expected_result"] == "AcceptSnap"


def test_wire_codec_and_frame_integrity() -> None:
    codec = oracle.SchemaCodec()
    try:
        codec.encode_type("ordered_map<u32, u64>", [[10, 100], [10, 200]], max_len=32)
        raise AssertionError("SchemaCodec.encode_type failed to reject duplicate ordered_map keys")
    except ValueError as exc:
        assert "duplicate" in str(exc).lower()

    ef = json.loads((VECTORS_DIR / "wire_frames" / "engine_frames.json").read_text(encoding="utf-8"))
    names = {m["name"] for m in ef["malformed_records"]}
    assert "action_outcome_unsorted_ordered_map" in names
    assert "action_outcome_duplicate_ordered_map_key" in names

    # Verify ClientEnvelope.payload actually decodes as ClientMovementInput (not dummy deadbeef!)
    ce = next(r for r in ef["valid_records"] if r["type"] == "ClientEnvelope")
    assert ce["value"]["wire_version"] == oracle.WIRE_VERSION
    decoded_move = codec.decode_strict("ClientMovementInput", bytes.fromhex(ce["value"]["payload"]))
    assert decoded_move["client_seq"] == ce["value"]["client_seq"]

    # Verify Commit.commit_tick == final_snapshot.handoff_tick on both Projectile & Entity Commit frames!
    for htype in ("ProjectileHandoffMessage", "EntityHandoffMessage"):
        commit = next(
            r for r in ef["valid_records"] if r["type"] == htype and r["value"]["variant"] == "Commit"
        )
        assert commit["value"]["commit_tick"] == commit["value"]["final_snapshot"]["handoff_tick"], (
            f"{htype}::Commit tick mismatch!"
        )

    # Verify ALL 16 ControllerCommand variants are covered in engine_frames.json!
    ctrl_variants = {
        r["value"]["variant"] for r in ef["valid_records"] if r["type"] == "ControllerCommand"
    }
    schema_ctrl_variants = {v["name"] for v in codec.types["ControllerCommand"]["variants"]}
    assert ctrl_variants == schema_ctrl_variants, f"missing ControllerCommand vectors: {schema_ctrl_variants - ctrl_variants}"


# ---------------------------------------------------------------------------
# 2. spec-check Negative Injection Proof Tests (Covering Every Hardened Gate)
# ---------------------------------------------------------------------------

def test_spec_check_catches_injected_violations() -> None:
    # 1. Schema: BOUND-01 leak, max_len <= 0, const_group overflow, AND field default out-of-range!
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
            "      - { name: cap, type: u16, default: 70000 }\n"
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
        assert "default '70000' out of range" in joined, f"missed u16 default overflow: {errs}"
        assert "BadConsts.TOO_BIG" in joined, f"missed u16 const overflow: {errs}"

    # 2. Proto: float/double, ARPG leak, AND duplicate field numbers!
    proto_errs: list[str] = []
    spec_check.validate_proto_text(
        "test.proto",
        "message M {\n  double x = 1;\n  int64 hp = 2;\n  int32 dup = 2;\n}\n",
        proto_errs,
    )
    assert any("DET-01" in e for e in proto_errs)
    assert any("BOUND-01" in e for e in proto_errs)
    assert any("duplicate Protobuf field number 2" in e for e in proto_errs), proto_errs

    # 3. SQL: SMALLINT on u16 (incl. durability), impossible SMALLINT CHECK > 32767, FLOAT, trailing comma
    sql_errs: list[str] = []
    spec_check.validate_sql_text(
        "test.sql",
        "CREATE TABLE t (durability SMALLINT CHECK (durability <= 65535), dmg DOUBLE PRECISION, );",
        sql_errs,
    )
    assert any("durability" in e and "SMALLINT" in e for e in sql_errs)
    assert any("impossible CHECK upper bound" in e for e in sql_errs)
    assert any("DET-01" in e for e in sql_errs)
    assert any("trailing comma" in e for e in sql_errs)

    # 4. sample_abilities.json: float literal, zero-speed DirectionalProjectile (using targeting_mode!),
    #    undefined status_effect_id, undefined cascade_ability_id, and raw-string target_filters!
    json_errs: list[str] = []
    spec_check.validate_sample_abilities_text(
        "sample.json",
        '{"abilities": [{"ability_id": 1, "radius": 1.5}]}',
        {"T0CombatCritical"},
        json_errs,
    )
    assert any("DET-01" in e for e in json_errs)

    ref_errs: list[str] = []
    spec_check.validate_sample_abilities_text(
        "sample.json",
        json.dumps({
            "abilities": [{
                "ability_id": 1001,
                "targeting_mode": "DirectionalProjectile",
                "projectile_speed_q32_32": 0,
                "geometry": {"type": "Circle"},
                "status_effect_id": 999,
                "reactive_cascades": [{"cascade_ability_id": 9999}],
                "target_filters": ["TAG_RAW_STRING"],
            }],
            "status_effects": [{"effect_id": 1}],
        }),
        {"T0CombatCritical"},
        ref_errs,
        valid_targeting_modes={"DirectionalProjectile"},
    )
    assert any("positive projectile_speed_q32_32" in e for e in ref_errs), ref_errs
    assert any("undefined status_effect_id 999" in e for e in ref_errs), ref_errs
    assert any("undefined cascade_ability_id 9999" in e for e in ref_errs), ref_errs
    assert any("structured object" in e for e in ref_errs), ref_errs

    # 5. Prose <-> Schema symbol drift + inline brace field literal verification!
    real_errs: list[str] = []
    idx = spec_check.check_schemas(real_errs)
    assert not real_errs, real_errs
    sym_errs: list[str] = []
    spec_check.validate_prose_symbols(
        "spec/engine/fake.md",
        [
            "Use `ControllerCommand::FakeVariant` and `EntityCore.hp` here.",
            "Bad inline `ControllerCommand::AbortPendingHandoffs { crashed_arbiter_id, fake_epoch }`.",
        ],
        idx,
        sym_errs,
    )
    assert any("FakeVariant" in e for e in sym_errs), sym_errs
    assert any("EntityCore.hp" in e for e in sym_errs), sym_errs
    assert any("AbortPendingHandoffs.fake_epoch" in e for e in sym_errs), sym_errs

    # 6. Malformed gap filename + orphan gap bijection
    with tempfile.TemporaryDirectory() as td:
        gdir = pathlib.Path(td)
        (gdir / "not-a-valid-gap.md").write_text("# bad\n", encoding="utf-8")
        g_errs: list[str] = []
        spec_check.check_gaps(set(), set(), g_errs, gaps_dir=gdir)
        assert any("malformed gap filename" in e for e in g_errs), g_errs

    gap_errs: list[str] = []
    spec_check.validate_gaps({"T1-01"}, {"T1-01"}, {"T1-01", "T9-99"}, gap_errs)
    assert any("Orphan gap file" in e and "T9-99" in e for e in gap_errs)

    # 7. scenarios_a_to_t.json retired tier & unknown variant detection
    scen_errs: list[str] = []
    spec_check.validate_scenarios_text(
        "scenarios.json",
        json.dumps({"scenarios": [{"id": "A", "setup": "Tier0Passive with ControllerCommand::Bogus", "assertions": []}]}),
        idx,
        scen_errs,
    )
    assert any("canonical A..T" in e for e in scen_errs), scen_errs
    assert any("retired NPC tier" in e for e in scen_errs), scen_errs
    assert any("ControllerCommand::Bogus" in e for e in scen_errs), scen_errs


def main() -> int:
    test_rounding_and_trig_mutants()
    test_dilation_850_is_not_legacy_052()
    test_movement_drain_mutants()
    test_metronome_sign_gain_cadence_and_boundary_mutants()
    test_collision_los_and_separation_mutants()
    test_ledger_future_skew_and_merge_mutants()
    test_token_bucket_and_ghost_mutants()
    test_wire_codec_and_frame_integrity()
    test_spec_check_catches_injected_violations()
    print("test_mutants PASSED (all simulation mutants & hardened spec-check negative injections caught).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
