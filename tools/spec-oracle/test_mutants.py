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

    # Mutant 4: Q2/Q3/Q4 quadrant signs + exact Q32.32 power multiplication schedule (189598542)!
    q2 = next(t for t in trig if t["theta_rad"] == oracle.deg_to_rad(oracle.fx_from_i32(120)))
    q3 = next(t for t in trig if t["theta_rad"] == oracle.deg_to_rad(oracle.fx_from_i32(225)))
    q4 = next(t for t in trig if t["theta_rad"] == oracle.deg_to_rad(oracle.fx_from_i32(315)))
    assert q2["expected_cos"] < 0 and q2["expected_sin"] > 0
    assert q3["expected_cos"] < 0 and q3["expected_sin"] < 0
    assert q4["expected_cos"] > 0 and q4["expected_sin"] < 0

    sched = next(t for t in trig if t["theta_rad"] == 189598542)
    u = 189598542
    u2 = oracle.fx_mul_floor_sat(u, u)
    u3 = oracle.fx_mul_floor_sat(u2, u)
    alt_u5 = oracle.fx_mul_floor_sat(u3, u2)
    alt_u7 = oracle.fx_mul_floor_sat(alt_u5, u2)
    alt_sin = oracle.fx_clamp(
        oracle.fx_sub_sat(
            oracle.fx_add_sat(
                oracle.fx_sub_sat(u, oracle.fx_div_trunc_sat(u3, oracle.fx_from_i32(6))),
                oracle.fx_div_trunc_sat(alt_u5, oracle.fx_from_i32(120)),
            ),
            oracle.fx_div_trunc_sat(alt_u7, oracle.fx_from_i32(5040)),
        ),
        -oracle.ONE,
        oracle.ONE,
    )
    assert alt_sin != sched["expected_sin"], "fixed_q32_32.json failed to catch 1-ULP trig power-schedule drift"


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

    # 6. Cone radius check: point along +X (0 deg) outside radius=5 -> False
    cone_rad_fail = next(c for c in col["cone_point_cases"] if c["px"] == oracle.fx_from_i32(6))
    assert cone_rad_fail["expected"] is False


    # Mutant 4: negative Y cone & swept Circle + homing clamp mutants
    neg_y_cone = col["cone_point_cases"][-2]
    assert neg_y_cone["dir_y"] == -oracle.ONE and neg_y_cone["expected"] is True
    assert col["swept_circle_point_cases"][0]["expected"] is True
    assert col["swept_circle_point_cases"][1]["expected"] is False
    for sc in col["swept_circle_point_cases"]:
        assert oracle.swept_circle_overlaps_point(
            sc["p0x"], sc["p0y"], sc["p1x"], sc["p1y"], sc["radius"], sc["px"], sc["py"]
        ) == sc["expected"]
    for hc in col["homing_steer_cases"]:
        nvx, nvy = oracle.homing_steer_step(
            hc["vx"], hc["vy"], hc["px"], hc["py"], hc["tx"], hc["ty"], hc["max_turn_rate_rad_per_tick"]
        )
        assert (nvx, nvy) == (hc["expected_vx"], hc["expected_vy"])
    # Swept Cone/Box, projectile speed cap, zero-fuse/64-hit/direct+AoE dedupe, and Zone lifecycle
    for sc in col["swept_cone_point_cases"]:
        assert oracle.swept_cone_overlaps_point(
            sc["p0x"], sc["p0y"], sc["p1x"], sc["p1y"], sc["radius"], sc["angle_degrees"], sc["dir_x"], sc["dir_y"], sc["px"], sc["py"]
        ) == sc["expected"]
    for sb in col["swept_box_point_cases"]:
        assert oracle.swept_box_overlaps_point(
            sb["p0x"], sb["p0y"], sb["p1x"], sb["p1y"], sb["width"], sb["length"], sb["rotation_rad"], sb["px"], sb["py"]
        ) == sb["expected"]
    for sp in col["projectile_speed_cap_cases"]:
        assert oracle.validate_projectile_speed(sp["speed_per_tick"], sp["min_dim"]) == sp["expected_valid"]
    # Mutant: ignoring speed cap would accept speed_per_tick = 17 for Box min_dim = 2 (cap is 8 * min_dim = 16)!
    assert col["projectile_speed_cap_cases"][1]["expected_valid"] is False
    # Astra reproduced swept cases: narrow 10-deg cone (r=2m, 4m sweep) & thin 0.125m box (0.5m sweep) MUST hit!
    assert col["swept_cone_point_cases"][-1]["expected"] is True
    assert col["swept_box_point_cases"][-1]["expected"] is True
    # Old 0.5m floor mutant misses 0.125m box at x=0.25m when only 1 substep runs (steps = ceil(0.5/0.5) = 1 -> t=0,1!)
    assert oracle.rotated_box_overlaps_point(0, 0, oracle.fx_parse_decimal("0.125"), oracle.fx_from_i32(1), 0, oracle.fx_parse_decimal("0.25"), 0) is False
    assert oracle.rotated_box_overlaps_point(oracle.fx_parse_decimal("0.5"), 0, oracle.fx_parse_decimal("0.125"), oracle.fx_from_i32(1), 0, oracle.fx_parse_decimal("0.25"), 0) is False
    for pt in col["projectile_tick_cases"]:
        assert oracle.simulate_projectile_tick(**pt["input"]) == pt["expected"], pt["name"]
    pt_by_name = {p["name"]: p for p in col["projectile_tick_cases"]}
    assert pt_by_name["zero_fuse_no_fuse_timer_direct_and_aoe_dedupe"]["expected"]["direct_hits"] == [10]
    assert 10 not in pt_by_name["zero_fuse_no_fuse_timer_direct_and_aoe_dedupe"]["expected"]["aoe_hits"]
    assert pt_by_name["hit_cap_64_terminates_immediately"]["expected"]["hit_entities_count"] == 64
    assert pt_by_name["hit_cap_64_terminates_immediately"]["expected"]["removed"] is True
    for zt in col["zone_tick_cases"]:
        assert oracle.tick_zone_step(**zt["input"]) == zt["expected"], zt["name"]
    assert col["zone_tick_cases"][1]["expected"]["ticks_until_next_pulse_after"] == 9
    assert [oracle.validate_attach_zone(c["existing_attached_count"]) for c in col["attached_zone_cap_cases"]] == [
        "Accepted", "RejectedMaxAttachedZones"
    ]

    # Verify exact continuous swept Box (no diagonal corner tunneling!) & honest fixed-step swept Cone rule
    q = oracle.ONE
    assert oracle.swept_box_overlaps_point(0, 0, q // 32, q // 32, q // 8, q // 8, 0, 5 * q // 64, -9 * q // 256) is True
    # Fixed-step Cone (step <= min(0.0625 m, radius / 16)): dist == 0.0625 m takes 1 step (t=0, 1), demonstrating why Cone is explicitly specified as discrete fixed-step rather than analytic zero-tunneling.
    assert oracle.swept_cone_overlaps_point(0, 0, 0, q // 16, q, 10 * q, q, 0, q // 16, q // 32) is False
    assert oracle.cone_overlaps_point(0, q // 32, q, 10 * q, q, 0, q // 16, q // 32) is True

    # Mutant: ignoring max_turn_rate on clamped_positive_turn snaps directly to +Y instead of turning smoothly
    clamped_h = col["homing_steer_cases"][1]
    unconstrained = oracle.homing_steer_step(
        clamped_h["vx"], clamped_h["vy"], clamped_h["px"], clamped_h["py"], clamped_h["tx"], clamped_h["ty"], 0
    )
    assert unconstrained != (clamped_h["expected_vx"], clamped_h["expected_vy"])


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

    # Merge with empty entries + source_saturated=True preserves saturation latch
    src_sat = data["merge_preserves_source_saturation_latch"]
    assert src_sat["expected_merge_result"]["saturated"] is True
    assert src_sat["unseen_key_expected"] == "Overflow"

    # EntitySnapshot.saturation_latch_expires_at_tick isolated per-entity latch + non-extension proof!
    sat = data["entity_handoff_saturation_latch_expiry"]
    assert sat["known_key_expected"] == "Duplicate"
    assert sat["unknown_key_expected"] == "Overflow"
    assert sat["unrelated_entity_expected"] == "Inserted"
    assert sat["repeat_crossing_report"]["saturation_latch_expires_at_tick"] == 260, (
        "repeat crossing at +30 ticks must not extend saturation_latch_expires_at_tick"
    )
    assert sat["expected_import_report"]["global_latch"] is False

    # Single-entity import overflow isolation (capacity=1, tick=100, impact_tick=50/100/101 -> 110/160/161, global_latch=False)
    ov_cases = data["single_entity_overflow_isolation_cases"]
    assert [(c["impact_tick"], c["expected"]["saturation_latch_expires_at_tick"], c["expected"]["global_latch"]) for c in ov_cases] == [
        (50, 110, False),
        (100, 160, False),
        (101, 161, False),
    ]
    for c in ov_cases:
        l_check = oracle.IdempotencyLedger(horizon=c["horizon"], bucket_capacity=c["bucket_capacity"])
        rep = l_check.import_entity_snapshot_keys(
            current_tick=c["current_tick"],
            entity_id=c["entity_id"],
            keys=[tuple(k) for k in c["keys"]],
        )
        assert rep == c["expected"], c
    # Mutant: buggy max(current_tick, max_valid_tick) gives 160 instead of 110 for impact_tick=50 at current_tick=100!
    assert max(100, 50) + 60 != ov_cases[0]["expected"]["saturation_latch_expires_at_tick"]
    # Mutant: buggy global bucket latch sets saturated_fail_closed=True on single-entity overflow!
    buggy_gl = oracle.IdempotencyLedger(horizon=60, bucket_capacity=1)
    buggy_gl.merge_bucket_snapshot(100, 100, [("00000000-0000-4000-8000-000000000201", 55), ("00000000-0000-4000-8000-000000000202", 55)], latch_on_overflow=True)
    assert buggy_gl.buckets[100 % 60].saturated_fail_closed is True, "global-latch mutant should have tripped global flag"

    # EventDedupeRing multi-tick replay (100 -> 101 -> 105 -> 3699 -> 3700) & QueueFull fail-closed
    ed_rep = data["event_dedupe_ring_replay"]
    ring = oracle.EventDedupeRing(capacity=ed_rep["capacity"], ttl_ticks=ed_rep["ttl_ticks"])
    assert [ring.try_record(s["current_tick"], s["issued_tick"], s["event_id"], s["entity_id"]) for s in ed_rep["steps"]] == [
        s["expected"] for s in ed_rep["steps"]
    ]
    # Mutant: current_tick-keyed ring bucket misses duplicate replayed at tick 101!
    tick_keyed_seen: set[tuple[int, str]] = set()
    ev0 = ed_rep["steps"][0]["event_id"]
    tick_keyed_seen.add((100, ev0))
    assert (101, ev0) not in tick_keyed_seen, "tick-keyed mutant misses cross-tick replay"
    ed_cap = data["event_dedupe_ring_capacity_and_ttl"]
    small_ring = oracle.EventDedupeRing(capacity=ed_cap["capacity"], ttl_ticks=ed_cap["ttl_ticks"])
    assert [small_ring.try_record(s["current_tick"], s["issued_tick"], s["event_id"], s["entity_id"]) for s in ed_cap["steps"]] == [
        s["expected"] for s in ed_cap["steps"]
    ]

    # Transferable EventDedupeRing across handoff + issued_tick replay horizon + skew/latch checks
    ed_xf = data["event_dedupe_ring_handoff_transfer"]
    xf_ring = oracle.EventDedupeRing(capacity=16, ttl_ticks=3600)
    assert xf_ring.import_entries(ed_xf["exported_entries"], current_tick=ed_xf["import_at_tick"]) == ed_xf["expected_import_report"]
    ev_xf = ed_xf["exported_entries"][0]["event_id"]
    assert xf_ring.try_record(125, 100, ev_xf, 55) == ed_xf["post_handoff_replay_at_125"] == "Duplicate"
    assert xf_ring.try_record(3700, 100, ev_xf, 55) == ed_xf["post_ttl_replay_at_3700"] == "Expired"
    assert xf_ring.try_record(100, 116, "99999999-0000-4000-8000-0000000000f1", 55) == "ClockSkewExceeded"
    ov_ring = oracle.EventDedupeRing(capacity=1, ttl_ticks=3600)
    assert ov_ring.try_record(100, 100, "99999999-0000-4000-8000-0000000000a1", 1) == "Inserted"
    ov_rep = ov_ring.import_entries([{"event_id": "99999999-0000-4000-8000-0000000000a2", "entity_id": 2, "recorded_tick": 100}], current_tick=100)
    assert ov_rep["queue_full"] == 1 and ov_rep["ring_saturation_latch_expires_at_tick"] == 3700
    assert ov_ring.try_record(200, 200, "99999999-0000-4000-8000-0000000000a3", 3) == "QueueFull"
    # Verify on_clock_jump clears skipped ring buckets
    jmp_ledger = oracle.IdempotencyLedger(horizon=60, bucket_capacity=1)
    assert jmp_ledger.try_record(100, 100, "99999999-0000-4000-8000-0000000000b1", 1) == "Inserted"
    assert jmp_ledger.on_clock_jump(100, 200) == 60
    assert jmp_ledger.try_record(200, 200, "99999999-0000-4000-8000-0000000000b2", 1) == "Inserted"

    # outcome_code: u16 injective separation (engine RateLimited=3 -> 4 vs game code 0x0103=259!)
    oc = data["outcome_code_u16_separation"]
    assert oc["engine_rate_limited_outcome_code"] == 4
    assert oc["game_conflict_outcome_code"] == 259
    assert oc["lookup_engine_reject"] != oc["lookup_game_reject"]
    rejected_low_code = False
    try:
        oracle.encode_game_reject_outcome(3)
    except AssertionError:
        rejected_low_code = True
    assert rejected_low_code, "encode_game_reject_outcome must reject raw code < 0x0100"

    # Pass 5.8a / 5.9a: EventDedupeEntry issued_tick + outcome_code 42B wire roundtrip + max(recorded, issued) TTL
    eit = data["event_dedupe_entry_issued_tick_ttl_proof"]
    assert eit["wire_bytes"] == 42
    assert eit["replay_at_3700_expected"] == "Duplicate"
    assert eit["replay_at_3715_expected"] == "Expired"

    # Pass 5.9a: merge-overflow -> entity handoff -> global ring latch preserved on receiver
    mol = data["merge_overflow_handoff_preserves_ring_latch"]
    assert mol["merge_report_on_a"]["queue_full"] == 1
    assert mol["projected_entity_latch_601"] == 3700
    assert mol["arbiter_b_import_601"]["global_ring_latched"] is False
    assert mol["arbiter_b_601_new_cmd"] == "QueueFull"
    assert mol["arbiter_b_unrelated_999_new_cmd"] == "Inserted"
    assert mol["arbiter_c_snapshot_import"]["entity_event_dedupe_latches"] == {"601": 3700}

    # Pass 5.8a: 65-command entity handoff latches ONLY that entity; unrelated entities succeed & transfer cleanly to C
    pli = data["event_dedupe_per_entity_latch_isolation"]
    assert pli["entity_501_exported_count"] == 64
    assert pli["entity_502_latch_expiry_on_a"] is None
    assert pli["arbiter_b_import_501"]["global_ring_latched"] is False
    assert pli["arbiter_b_501_new_cmd"] == "QueueFull"
    assert pli["arbiter_b_502_new_cmd"] == "Inserted"
    assert pli["entity_502_latch_expiry_b_to_c"] is None
    assert pli["arbiter_c_502_new_cmd"] == "Inserted"

    # Pass 5.8a: Unified SMA-ZONE-HIT-V1 golden vector parity
    zvec = data["zone_hit_id_unified_vectors"]
    assert zvec["logical_ord0_arb1_zone7_impact_id"] == zvec["logical_ord0_arb2_zone99_impact_id"]
    assert zvec["logical_ord0_arb1_zone7_impact_id"] != zvec["logical_ord1_arb1_zone7_impact_id"]
    assert zvec["non_logical_impact_id"] == oracle.derive_zone_hit_id(zvec["non_logical_zone_id"], zvec["pulse_index"], zvec["victim_id"])
    assert zvec["logical_ord1_arb1_zone7_impact_id"] == oracle.derive_zone_hit_id(
        (1 << 63) | (1 << 32) | 7, zvec["pulse_index"], zvec["victim_id"],
        logical_event_id=zvec["logical_event_id"], logical_zone_ordinal=1,
    )

    # >15-tick future-skew handoff admission guard (ClockSkewExceeded, zero mutation!)
    sk = data["handoff_future_skew_rejection"]
    assert sk["expected_report"]["status"] == "ClockSkewExceeded"
    sk_l = oracle.IdempotencyLedger(horizon=60, bucket_capacity=4)
    sk_res = sk_l.import_entity_snapshot_keys(
        current_tick=sk["current_tick"],
        entity_id=99,
        keys=[
            ("12345678-0000-4000-8000-000000000010", 99, 100, 0),
            ("12345678-0000-4000-8000-000000000011", 99, sk["rejected_impact_tick"], 0),
        ],
    )
    assert sk_res["status"] == "ClockSkewExceeded"
    assert sk_l.lookup_cached_outcome(100, 100, "12345678-0000-4000-8000-000000000010", 99) is None

    # Phase 5.10: Cross-tick ActionProposal dedupe (tick 100 -> tick 101 returns 259 & Duplicate; pruned on tick 160!)
    xt = data["cross_tick_action_proposal_dedupe"]
    assert xt["insert_result"] == "Inserted"
    assert xt["lookup_at_101"] == 259
    assert xt["retry_try_record_at_101"] == "Duplicate"
    assert xt["lookup_at_159"] == 259
    assert xt["lookup_at_160_after_rotation"] is None
    xt_l = oracle.IdempotencyLedger(horizon=60, bucket_capacity=4)
    assert xt_l.insert_with_outcome(100, xt["event_id"], xt["entity_id"], outcome_code=259) == "Inserted"
    assert xt_l.lookup_cached_outcome(101, 101, xt["event_id"], xt["entity_id"]) == 259
    assert xt_l.try_record(101, 101, xt["event_id"], xt["entity_id"], outcome_code=259) == "Duplicate"
    assert xt_l.lookup_outcome(159, xt["event_id"], xt["entity_id"]) == 259
    xt_l.on_tick_start(160)
    assert xt_l.lookup_outcome(160, xt["event_id"], xt["entity_id"]) is None

    # Phase 5.11 (Astra P0-2): Future-skew deferred import at tick 100 (impact_tick=102) MUST dedupe retry at tick 101!
    fsd = data["future_skew_deferred_retry_dedupe"]
    assert fsd["lookup_at_101"] == 259 and fsd["retry_try_record_at_101"] == "Duplicate"
    fsd_l = oracle.IdempotencyLedger(horizon=60, bucket_capacity=4)
    fsd_l.merge_bucket_snapshot(
        current_tick=100,
        bucket_tick=102,
        entries=[(fsd["event_id"], fsd["entity_id"], 259)],
    )
    assert fsd_l.lookup_cached_outcome(101, 101, fsd["event_id"], fsd["entity_id"]) == 259
    assert fsd_l.try_record(101, 101, fsd["event_id"], fsd["entity_id"], outcome_code=259) == "Duplicate"
    fsd_l.on_tick_start(102)
    assert fsd_l.try_record(102, 102, fsd["event_id"], fsd["entity_id"], outcome_code=259) == "Duplicate"

    # Phase 5.11 (Astra P0-3): Merge overflow on bucket 100 latches fail-closed across tick 101 retries until tick 160!
    cmo = data["cross_tick_merge_overflow_latch"]
    assert cmo["merge_report"]["saturated"] is True
    assert cmo["dropped_key_retry_at_101"] == "Overflow"
    assert cmo["known_key_retry_at_101"] == "Duplicate"
    assert cmo["unseen_key_after_expiry_at_160"] == "Inserted"
    cmo_l = oracle.IdempotencyLedger(horizon=60, bucket_capacity=2)
    cmo_l.try_record(100, 100, "12345678-0000-4000-8000-0000000000b1", 1)
    cmo_l.merge_bucket_snapshot(
        current_tick=100,
        bucket_tick=100,
        entries=[
            ("12345678-0000-4000-8000-0000000000b2", 2),
            ("12345678-0000-4000-8000-0000000000b3", 3),
        ],
    )
    assert cmo_l.merge_overflow_latch_expires_at_tick == 160
    assert cmo_l.try_record(101, 101, "12345678-0000-4000-8000-0000000000b3", 3) == "Overflow"
    assert cmo_l.try_record(101, 101, "12345678-0000-4000-8000-0000000000b2", 2) == "Duplicate"
    cmo_l.on_tick_start(160)
    assert cmo_l.try_record(160, 160, "12345678-0000-4000-8000-0000000000b4", 4) == "Inserted"

    # Phase 5.12/5.13 (Astra P0/P1-1 / Opus P2-4): Merge overflow -> entity handoff projects merge_overflow_latch_expires_at_tick onto receiver!
    moh = data["merge_overflow_handoff_projects_latch"]
    assert moh["projected_latch_expiry"] == 160
    assert moh["receiver_import_report"]["global_latch"] is False
    assert moh["receiver_retry_entity_3_at_105"] == "Overflow"
    assert moh["receiver_unrelated_entity_99_at_105"] == "Inserted"
    assert moh["receiver_retry_entity_3_after_expiry_160"] == "Inserted"
    # Mutant proof: removing merge_overflow_latch_expires_at_tick genuinely stops projection (NOT masked by bucket.saturated_fail_closed)!
    moh_mut = oracle.IdempotencyLedger(horizon=60, bucket_capacity=2)
    assert moh_mut.try_record(100, 100, "12345678-0000-4000-8000-0000000000c1", 1, 0) == "Inserted"
    moh_mut.merge_bucket_snapshot(
        100, 100,
        [("12345678-0000-4000-8000-0000000000c2", 2, 0), ("12345678-0000-4000-8000-0000000000c3", 3, 0)],
        source_saturated=False, latch_on_overflow=True,
    )
    assert moh_mut.export_entity_snapshot_keys(104, 3)[1] == 160
    moh_mut.merge_overflow_latch_expires_at_tick = None
    assert moh_mut.export_entity_snapshot_keys(104, 3)[1] is None, "bucket.saturated_fail_closed must NOT mask merge_overflow_latch_expires_at_tick!"

    # Phase 5.13: default max_keys=64 cap (65-key export -> 64 + omission latch) & live single-bucket sat does NOT latch unrelated entity 99!
    exp65 = data["export_entity_snapshot_65_keys_cap_and_live_sat_isolation"]
    assert exp65["default_max_keys"] == 64 and exp65["exported_key_count"] == 64 and exp65["omission_latch_expiry"] == 160
    assert exp65["live_saturated_bucket_unrelated_entity_99_latch"] is None

    # Phase 5.13 (Opus P2-6): DLQ_POISON_NS UUIDv5 golden derivation
    dpv = data["dlq_poison_event_id_derivation"]
    assert dpv["namespace"] == oracle.DLQ_POISON_NS
    assert dpv["expected_event_id"] == oracle.derive_dlq_poison_event_id(
        dpv["source_topic"], dpv["source_partition"], dpv["source_offset"]
    )

    # Phase 5.13 (Astra P2-5): EventDedupeRing pre-mutation future-skew rejection (zero mutation!)
    ed_skew = oracle.EventDedupeRing(capacity=16, ttl_ticks=oracle.EVENT_DEDUPE_TTL_TICKS)
    ed_skew_rep = ed_skew.import_entity_entries(
        99,
        [
            {"event_id": "99999999-0000-4000-8000-000000099901", "entity_id": 99, "recorded_tick": 100, "issued_tick": 100, "outcome_code": 0},
            {"event_id": "99999999-0000-4000-8000-000000099902", "entity_id": 99, "recorded_tick": 100, "issued_tick": 116, "outcome_code": 0},
        ],
        current_tick=100,
    )
    assert ed_skew_rep["status"] == "ClockSkewExceeded" and len(ed_skew.entries) == 0

    # Boot-time bucket capacity guard [1, 8192]
    for bad_cap in (0, -1, 8193):
        rejected = False
        try:
            oracle.IdempotencyLedger(horizon=60, bucket_capacity=bad_cap)
        except AssertionError:
            rejected = True
        assert rejected, f"expected IdempotencyLedger to reject bucket_capacity={bad_cap}"

    # Phase 5.12 (Astra P1): on_clock_jump prunes expired deferred_buckets from active_key_index (bounded <= 75 * cap)!
    cj = data["clock_jump_prunes_deferred_index"]
    assert cj["deferred_buckets_after_jump"] == 0
    assert cj["active_key_index_after_jump"] == 0
    assert cj["active_key_index_after_full_75_fill"] == 75 <= cj["max_allowed_index_entries"]

    # Deterministic UUIDv5 ID derivation proof (including engine-initiated callback IDs!)
    did = data["deterministic_id_derivation"]
    assert did["derived_spawn_event_id"] == oracle.derive_event_id(
        b"SPAWN", "88888888-9999-4aaa-8bbb-cccccccccccc", arbiter_id=1, current_tick=600, ordinal=0
    )
    assert did["derived_impact_id"] == oracle.derive_impact_id((1 << 63) | (1 << 32) | 5, 2, 607)
    assert did["derived_callback_event_id_entity_10"] != did["derived_callback_event_id_entity_11"]

    # Future saturated entity handoff isolation proof (catches both future double-apply AND global contagion!)
    fut_sat = data["future_saturated_entity_handoff_isolation"]
    assert fut_sat["retained_key_at_101_expected"] == "Duplicate"
    assert fut_sat["omitted_key_at_101_expected"] == "Overflow"
    assert fut_sat["unrelated_entity_at_101_expected"] == "Inserted"
    assert fut_sat["after_expiry_at_161_expected"] == "Inserted"

    # Bounded deferred future bucket cap proof (MEM-01)
    def_cap = data["bounded_deferred_bucket_cap"]
    assert def_cap["expected_merge_result"]["imported"] == 3
    assert def_cap["expected_merge_result"]["overflows"] == 2
    assert def_cap["expected_merge_result"]["saturated"] is True
    assert def_cap["expected_stored_deferred_keys"] == 3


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
    # 25-tick gap clamped to 15 ticks (catches unclamped dt=25 mutant!)
    gap25 = cases[6]
    assert gap25["expected_result"] == "DegradeGhost"
    # Mutant without 15-tick clamp: 12*25/60 + 0.75 = 5.75 >= 4.0 -> would wrongly AcceptHealthy!
    unclamped_max = oracle.fx_add_sat(
        oracle.fx_div_trunc_sat(oracle.fx_mul_floor_sat(oracle.fx_from_i32(12), oracle.fx_from_i32(25)), oracle.fx_from_i32(60)),
        oracle.fx_parse_decimal("0.75"),
    )
    assert oracle.fx_parse_decimal("4.0") <= unclamped_max
    # Keyframe repair (is_keyframe=True) across wall -> AcceptSnap (catches missing keyframe bypass!)
    kf_case = cases[7]
    assert kf_case["is_keyframe"] is True and kf_case["expected_result"] == "AcceptSnap"
    no_kf_mutant = oracle.validate_ghost_update(
        kf_case["last_x"], kf_case["last_y"], kf_case["last_vx"], kf_case["last_vy"],
        kf_case["last_tick"], kf_case["new_x"], kf_case["new_y"], kf_case["new_vx"],
        kf_case["new_vy"], kf_case["source_tick"], kf_case["movement_class"],
        obstacles=[tuple(r) for r in kf_case["obstacles"]], is_keyframe=False,
    )
    assert no_kf_mutant == "DegradeGhost", "keyframe vector failed to catch missing is_keyframe bypass"
    # Stale out-of-order source_tick < last_tick even WITH is_keyframe=True -> DropStale (catches keyframe-before-stale mutant!)
    assert cases[8]["is_keyframe"] is True and cases[8]["expected_result"] == "DropStale"
    # Expired current_tick - source_tick >= 60 -> DropExpired
    assert cases[9]["is_keyframe"] is True and cases[9]["expected_result"] == "DropExpired"
    # Negative Y-axis anomaly jump -> DegradeGhost
    assert cases[10]["expected_result"] == "DegradeGhost"


def test_boids_steering_and_relay_mutants() -> None:
    boids = json.loads((VECTORS_DIR / "boids_steering.json").read_text(encoding="utf-8"))
    # Case 1: group_tag filtering (ignoring group_tag would alter desired velocity!)
    c1 = boids["steering_cases"][0]
    actual1 = oracle.boids_steer_step(c1["self_boid"], c1["neighbors"])
    assert actual1 == c1["expected_desired_velocity"]
    # Mutant: treat all neighbors as same flock
    same_flock_neighbors = [dict(n, group_tag=c1["self_boid"]["group_tag"]) for n in c1["neighbors"]]
    assert oracle.boids_steer_step(c1["self_boid"], same_flock_neighbors) != actual1, (
        "boids_steering.json failed to catch missing group_tag filter mutant"
    )
    # Case 2: coincident tie-break + max_speed clamp
    c2 = boids["steering_cases"][1]
    actual2 = oracle.boids_steer_step(c2["self_boid"], c2["neighbors"])
    assert actual2 == c2["expected_desired_velocity"]
    assert oracle.fx_hypot_floor(actual2["x"], actual2["y"]) <= oracle.BOIDS_MAX_SPEED
    # Case 3: 22-byte cross-seam OpaqueRelay parity
    rel = boids["cross_seam_relay_22b"]
    raw = bytes.fromhex(rel["expected_payload_hex"])
    assert len(raw) == 22
    decoded = oracle.decode_boids_relay_payload(raw)
    assert decoded["force"] == rel["force"]
    assert oracle.fx_mul_floor_sat(decoded["dir_x"], oracle.fx_from_i32(decoded["force"])) == rel["expected_knockback_impulse"]["x"]
    assert oracle.fx_mul_floor_sat(decoded["dir_y"], oracle.fx_from_i32(decoded["force"])) == rel["expected_knockback_impulse"]["y"]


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

    # Verify Commit.commit_tick == final_snapshot.handoff_tick, Prepare TTL == 420, and all 3 CommitAck statuses!
    for htype in ("ProjectileHandoffMessage", "EntityHandoffMessage"):
        commit = next(
            r for r in ef["valid_records"] if r["type"] == htype and r["value"]["variant"] == "Commit"
        )
        assert commit["value"]["commit_tick"] == commit["value"]["final_snapshot"]["handoff_tick"], (
            f"{htype}::Commit tick mismatch!"
        )
        prep = next(
            r for r in ef["valid_records"] if r["type"] == htype and r["value"]["variant"] == "Prepare"
        )
        assert prep["value"]["prepare_expiry_tick"] - prep["value"]["commit_tick"] == 420, (
            f"{htype}::Prepare shadow TTL must be 420 ticks"
        )
        cack_vals = {
            r["value"]["status"]
            for r in ef["valid_records"]
            if r["type"] == htype and r["value"]["variant"] == "CommitAck"
        }
        assert cack_vals == {"Committed", "NotCommitted", "Unknown"}, (
            f"{htype}::CommitAck must cover Committed, NotCommitted, and Unknown"
        )

    # Verify COMPLETE enum variant coverage across all 11 major engine wire envelopes!
    for enum_name in (
        "ControllerCommand",
        "DownstreamPayload",
        "EdgeEnvelope",
        "MeshInternalEvent",
        "ClientControlPayload",
        "ArbiterControlMessage",
        "EdgeControlMessage",
        "ProjectileHandoffMessage",
        "EntityHandoffMessage",
        "SplitHandoffMessage",
        "MergeHandoffMessage",
    ):
        covered = {r["value"]["variant"] for r in ef["valid_records"] if r["type"] == enum_name}
        expected = {v["name"] for v in codec.types[enum_name]["variants"]}
        assert covered == expected, f"missing {enum_name} vectors: {expected - covered}"

    # Verify WorldSnapshot 65,536-byte batching + 512/256 count-cap proofs
    ws_proof = ef["world_snapshot_batching_proof"]
    assert ws_proof["unchunked_wrapped_bytes"] > 65536
    assert ws_proof["expected_frame_count"] == 2
    assert ws_proof["expected_entities_per_frame"] == [15, 1]
    assert all(sz <= 65536 for sz in ws_proof["expected_wrapped_frame_bytes"])
    assert ws_proof["first_frame_first_entity_id"] == 10
    assert ws_proof["count_513_entities_proof"] == [512, 1]
    assert ws_proof["count_257_despawns_proof"] == [256, 1]

    # Verify pilot_frames.json RUDP ACK-only (seq=0, channel=1, empty) + 69B NodeKind/dest_id + inner-variant channel enforcement + key-rotation replay!
    pf = json.loads((VECTORS_DIR / "wire_frames" / "pilot_frames.json").read_text(encoding="utf-8"))
    key = bytes.fromhex(pf["authenticated_rudp_ghost_update"]["hmac_key_hex"])
    valid_msg_types = set(codec.consts["WireMessageType"].values())
    rcv_win = oracle.RudpReceiveWindow()
    oracle.verify_rudp_datagram({2: key, 3: key}, bytes.fromhex(pf["authenticated_rudp_ghost_update"]["full_datagram_hex"]), valid_msg_types, rcv_win, local_node_id=22)
    ack_hdr, ack_mt, ack_pl = oracle.verify_rudp_datagram({2: key, 3: key}, bytes.fromhex(pf["authenticated_rudp_ack_only"]["full_datagram_hex"]), valid_msg_types, rcv_win, local_node_id=22)
    assert ack_mt == 0 and ack_pl == b"" and ack_hdr["seq"] == 0 and ack_hdr["channel"] == 1 and ack_hdr["dest_id"] == 22 and ack_hdr["dest_kind"] == 0
    mal_rudp_names = {m["name"] for m in pf["malformed_rudp_datagrams"]}
    assert {
        "rudp_wrong_destination_replay",
        "rudp_wrong_dest_kind_replay",
        "rudp_edge_control_on_unreliable_channel",
        "rudp_initiate_logout_on_unreliable_channel",
        "rudp_opaque_relay_on_unreliable_channel",
        "rudp_action_ack_on_unreliable_channel",
        "rudp_non_ack_only_seq_zero",
        "rudp_ack_only_wrong_channel",
        "rudp_ack_only_nonzero_seq",
        "rudp_ack_only_nonempty_payload",
        "rudp_spawn_entity_forbidden_on_rudp",
        "rudp_game_meta_command_forbidden_on_rudp",
    } <= mal_rudp_names
    for rmc in pf["malformed_rudp_datagrams"]:
        try:
            oracle.verify_rudp_datagram({2: key, 3: key}, bytes.fromhex(rmc["hex"]), valid_msg_types, rcv_win, local_node_id=22)
            raise AssertionError(f"failed to reject {rmc['name']}")
        except oracle.WireDecodeError as exc:
            assert exc.code == rmc["expected_error"], (rmc["name"], exc.code)
    # Non-collision proof: (Edge, 5) and (Arbiter, 5) both accepted on seq=1 without colliding!
    iso_win = oracle.RudpReceiveWindow()
    relay_env = oracle.wrap_envelope(
        oracle.WIRE_VERSION,
        codec.const_value("WireMessageType", "MESH_INTERNAL_EVENT"),
        codec.encode_type("MeshInternalEvent", {"variant": "OpaqueRelay", "relay": {"source_arbiter_id": 5, "target_arbiter_id": 22, "event_id": "10000000-0000-4000-8000-000000000001", "target_id": 9, "impact_tick": 5, "payload": ""}}),
    )
    logout_env = oracle.wrap_envelope(
        oracle.WIRE_VERSION,
        codec.const_value("WireMessageType", "ACTION_PROPOSAL"),
        codec.encode_type("ActionProposal", {"event_id": "10000000-0000-4000-8000-000000000001", "entity_id": 9, "client_seq": 1, "client_tick": 5, "topology_epoch": 1, "data_epoch": 1, "action": {"variant": "InitiateLogout", "is_safe_zone": True}}),
    )
    arb5_dgram, _ = oracle.build_rudp_datagram(key, oracle.WIRE_VERSION, 1, 2, 5, 22, 1, 0, 0, relay_env, sender_kind=0, dest_kind=0)
    edge5_dgram, _ = oracle.build_rudp_datagram(key, oracle.WIRE_VERSION, 1, 2, 5, 22, 1, 0, 0, logout_env, sender_kind=1, dest_kind=0)
    oracle.verify_rudp_datagram({2: key, 3: key}, arb5_dgram, valid_msg_types, iso_win, local_node_id=22, local_node_kind=0)
    oracle.verify_rudp_datagram({2: key, 3: key}, edge5_dgram, valid_msg_types, iso_win, local_node_id=22, local_node_kind=0)
    # Key-rotation grace window proof: replaying seen epoch-2 frame while epoch-3 is active MUST still raise ReplaySeq!
    arb5_e3_dgram, _ = oracle.build_rudp_datagram(key, oracle.WIRE_VERSION, 1, 3, 5, 22, 1, 0, 0, relay_env, sender_kind=0, dest_kind=0)
    oracle.verify_rudp_datagram({2: key, 3: key}, arb5_e3_dgram, valid_msg_types, iso_win, local_node_id=22, local_node_kind=0)
    try:
        oracle.verify_rudp_datagram({2: key, 3: key}, arb5_dgram, valid_msg_types, iso_win, local_node_id=22, local_node_kind=0)
        raise AssertionError("failed to reject old-epoch replay during key-rotation grace window")
    except oracle.WireDecodeError as exc:
        assert exc.code == "ReplaySeq", exc.code
    # Non-ACK_ONLY seq==0 rejected unconditionally even with rcv_window=None!
    seq0_case = next(m for m in pf["malformed_rudp_datagrams"] if m["name"] == "rudp_non_ack_only_seq_zero")
    try:
        oracle.verify_rudp_datagram({2: key, 3: key}, bytes.fromhex(seq0_case["hex"]), valid_msg_types, None, local_node_id=22)
        raise AssertionError("failed to reject seq=0 without rcv_window")
    except oracle.WireDecodeError as exc:
        assert exc.code == "MalformedFrame", exc.code

    # Verify arpg_frames.json covers game_schema_version=7, 5/5 ArpgMetaCommand, 10/10 ArpgHardEvent, 6/6 ArpgRelayPayload, seam records & v6 rejection
    af = json.loads((VECTORS_DIR / "wire_frames" / "arpg_frames.json").read_text(encoding="utf-8"))
    assert af["game_schema_version"] == 7
    arpg_types = {r["type"] for r in af["valid_records"]}
    assert {
        "ArpgEntityExt",
        "ArpgNpcExt",
        "ArpgInteractableExt",
        "ArpgSpawnMetadata",
        "ParticipantContribution",
        "DamageComponent",
        "CombatContext",
        "ArpgCrossSeamHitPayload",
        "ArpgWorldLootExt",
        "ArpgArbiterMetaRequest",
        "ArpgClaimRelayPayload",
        "ArpgClaimResultRelayPayload",
        "ArpgStatusSpreadRelayPayload",
        "ArpgLeechHealRelayPayload",
        "ArpgReactiveProcRelayPayload",
        "ArpgRelayPayload",
        "ArpgDotPulsePayload",
        "LootDistributionMode",
        "ThreatEntry",
        "NpcThreatState",
    } <= arpg_types
    assert "PendingClaimEntry" not in arpg_types
    arpg_ext = next(r for r in af["valid_records"] if r["type"] == "ArpgEntityExt")
    assert "logout_fuse_ticks" not in arpg_ext["value"]
    assert "npc_threat" not in arpg_ext["value"]
    for req_field in (
        "character_id",
        "monster_type_id",
        "barrier_hp",
        "base_move_speed",
        "base_weight",
        "base_hp_regen_per_tick",
        "base_resource_regen_per_tick",
        "base_attack_damage",
        "cast_seq",
        "active_cast",
        "procs_this_tick",
        "procs_last_tick",
    ):
        assert req_field in arpg_ext["value"], req_field
    assert "data_epoch" in arpg_ext["value"]["active_cast"]
    npc_ext = next(r for r in af["valid_records"] if r["type"] == "ArpgNpcExt")["value"]
    assert len(npc_ext["participants"]) == 17 and "npc_threat" in npc_ext
    expected_part_order = sorted(
        npc_ext["participants"],
        key=lambda p: (-(p["damage_dealt"] + p["healing_done"]), p["entity_id"]),
    )
    assert npc_ext["participants"] == expected_part_order and npc_ext["participants"][0]["entity_id"] == 11
    # Verify 17-participant SpawnWorldLoot + ArpgWorldLootExt (no pending claim buffers) and MonsterDied(u32=65536 + sorted participants)
    wle = next(r for r in af["valid_records"] if r["type"] == "ArpgWorldLootExt")["value"]
    assert len(wle["eligible_entity_ids"]) == 17
    assert "pending_claim_resolve_tick" not in wle and "pending_claims" not in wle
    assert {"loot_distribution_mode", "assigned_character_id", "assignment_expires_at_tick"} <= set(wle.keys())
    ie_val = next(r for r in af["valid_records"] if r["type"] == "ArpgInteractableExt")["value"]
    assert "pending_claim_resolve_tick" not in ie_val and "pending_claims" not in ie_val
    dot_val = next(r for r in af["valid_records"] if r["type"] == "ArpgDotPulsePayload")["value"]
    assert dot_val["caster_arbiter_id"] == 9
    swl = next(r for r in af["valid_records"] if r["type"] == "ArpgMetaCommand" and r["value"]["variant"] == "SpawnWorldLoot")["value"]
    assert swl["entity_id"] != 0 and len(swl["eligible_entity_ids"]) == 17
    ubs = next(r for r in af["valid_records"] if r["type"] == "ArpgMetaCommand" and r["value"]["variant"] == "UpdateBaseStats")["value"]
    assert {"base_move_speed", "base_weight", "base_hp_regen_per_tick", "base_resource_regen_per_tick", "base_attack_damage", "level"} <= set(ubs.keys())
    assert "cast_seq" not in ubs
    cctx = next(r for r in af["valid_records"] if r["type"] == "CombatContext")["value"]
    assert "attacker_arbiter_id" in cctx and cctx["attacker_arbiter_id"] == 9
    pc_val = next(r for r in af["valid_records"] if r["type"] == "ParticipantContribution")["value"]
    assert "healing_done" in pc_val
    apc = next(r for r in af["valid_records"] if r["type"] == "ArpgMetaCommand" and r["value"]["variant"] == "ApplyConsumable")["value"]
    assert "expires_at_tick" in apc and "character_id" in apc
    md_evt = next(r for r in af["valid_records"] if r["type"] == "ArpgHardEvent" and r["value"]["variant"] == "MonsterDied")["value"]
    assert md_evt["monster_type_id"] == 65536 and "location" in md_evt and len(md_evt["participants"]) == 17
    assert md_evt["participants"] == expected_part_order and md_evt["participants"][0]["entity_id"] == 11
    bs_evt = next(r for r in af["valid_records"] if r["type"] == "ArpgHardEvent" and r["value"]["variant"] == "BossSpawned")["value"]
    assert bs_evt["boss_type_id"] == 70001
    for aenum in ("ArpgMetaCommand", "ArpgHardEvent", "ArpgArbiterMetaRequest", "ArpgRelayPayload", "LootDistributionMode", "FalloffCurve"):
        covered = {
            r["value"] if isinstance(r["value"], str) else r["value"]["variant"]
            for r in af["valid_records"]
            if r["type"] == aenum
        }
        expected = {v["name"] for v in codec.types[aenum]["variants"]}
        assert covered == expected, f"missing {aenum} vectors: {expected - covered}"

    vp = af["versioned_payloads"]
    for ok_key in ("versioned_entity_ext_v7", "versioned_meta_command_v7", "versioned_relay_payload_v7"):
        item = vp[ok_key]
        assert oracle.decode_arpg_versioned(codec, item["type"], bytes.fromhex(item["hex"])) == item["expected_value"]
    for bad_key in ("versioned_entity_ext_v6_rejected", "versioned_meta_command_v6_rejected", "versioned_relay_payload_v6_rejected"):
        item = vp[bad_key]
        try:
            oracle.decode_arpg_versioned(codec, item["type"], bytes.fromhex(item["hex"]))
            raise AssertionError(f"failed to reject {bad_key}")
        except oracle.WireDecodeError as exc:
            assert exc.code == item["expected_error"]


def test_handoff_and_split_merge_mutants() -> None:
    ph = json.loads((VECTORS_DIR / "protocol_handoff.json").read_text(encoding="utf-8"))
    assert ph["prepare_shadow_ttl_ticks"] == 420
    assert ph["commit_ack_retry_ticks"] == 180
    assert ph["rudp_retransmit_timeout_ticks"] == 180
    by_name = {c["name"]: c for c in ph["cases"]}
    assert all(c["expected"]["final_owner"] in {"Sender", "Receiver", "Discarded"} for c in ph["cases"]), (
        "every handoff fault case must reach a terminal disposition (no PendingCrashAdjudication!)"
    )
    assert by_name["boundary_exact_lease_commits"]["expected"]["sender_action"] == "CommitPromoted"
    assert by_name["late_ack_aborts_insufficient_lease"]["expected"]["sender_action"] == "AbortInsufficientLease"
    assert by_name["late_ack_aborts_insufficient_lease"]["expected"]["final_owner"] == "Sender"
    assert by_name["expired_shadow_live_receiver_rollback"]["expected"]["commit_ack_accepted"] is False
    assert by_name["expired_shadow_live_receiver_rollback"]["expected"]["sender_action"] == "RolledBackOnReject"
    assert by_name["unknown_handoff_live_receiver_rollback"]["expected"]["commit_ack_accepted"] is False
    assert by_name["commit_lost_receiver_dead_discarded"]["expected"]["sender_action"] == "DiscardedOnReceiverCrash"
    assert by_name["commit_lost_receiver_dead_discarded"]["expected"]["session_reconnect_required"] is True
    assert by_name["commit_lost_receiver_alive_recovers_before_expiry"]["expected"]["final_owner"] == "Receiver"
    assert by_name["commit_lost_receiver_alive_recovers_after_probe_before_expiry"]["expected"]["sender_action"] == "RolledBackOnRejectViaControllerProbe"
    assert by_name["commit_lost_receiver_alive_recovers_after_probe_before_expiry"]["expected"]["final_owner"] == "Sender"
    assert by_name["commit_lost_receiver_alive_recovers_after_expiry"]["expected"]["final_owner"] == "Sender"
    assert by_name["commit_link_severed_controller_probe_committed"]["expected"]["peer_status"] == "Committed"
    assert by_name["commit_link_severed_controller_probe_committed"]["expected"]["final_owner"] == "Receiver"
    assert by_name["commit_link_severed_controller_probe_not_committed"]["expected"]["peer_status"] == "NotCommitted"
    assert by_name["commit_link_severed_controller_probe_not_committed"]["expected"]["final_owner"] == "Sender"
    assert by_name["commit_probe_after_cache_ttl_returns_unknown"]["expected"]["peer_status"] == "Unknown"
    assert by_name["commit_probe_after_cache_ttl_returns_unknown"]["expected"]["final_owner"] == "Discarded"
    for c in ph["cases"]:
        actual = oracle.simulate_handoff_lease(
            c["source_tick"],
            c["commit_tick"],
            c["ack_arrival_tick"],
            c["commit_arrival_tick"],
            c["receiver_knows_handoff"],
            c["receiver_alive"],
            c["retry_recovery_tick"],
            c["peer_committed"],
            c.get("controller_probe_tick"),
        )
        assert actual == c["expected"], c["name"]
    for rc in ph["probe_commit_race_cases"]:
        assert oracle.simulate_handoff_probe_commit_race(**rc["input"]) == rc["expected"], rc["name"]
        assert rc["expected"]["dual_ownership"] is False
        # Mutant without atomic abort tombstone MUST exhibit dual ownership!
        bad_race = oracle.simulate_handoff_probe_commit_race(**dict(rc["input"], atomic_abort_tombstone=False))
        assert bad_race["dual_ownership"] is True, rc["name"]

    # Pass 5.8a / 5.9a: Handoff + Merge ABA-free successor composition assertions
    for sc in ph["handoff_merge_successor_cases"]:
        sc_in = dict(
            sc["input"],
            target_live_ownership={int(k): {int(ek): ev for ek, ev in v.items()} for k, v in sc["input"]["target_live_ownership"].items()},
            target_completed_handoffs={int(k): v for k, v in sc["input"]["target_completed_handoffs"].items()},
        )
        assert oracle.simulate_handoff_merge_successor_query(**sc_in) == sc["expected"], sc["name"]
        assert sc["expected"]["probed_recycled_arbiter"] is False
        assert sc["expected"]["dual_ownership"] is False
    tp = ph["merge_source_frozen_third_party_case"]
    assert oracle.simulate_merge_source_frozen_rejects_third_party(**tp["input"]) == tp["expected"]
    assert tp["expected"]["commit_ack_accepted"] is False and tp["expected"]["lost_entity"] is False
    assert tp["expected"]["dual_ownership"] is False
    bad_tp = oracle.simulate_merge_source_frozen_rejects_third_party(
        **tp["input"], prior_committed_to_retiring=True, check_cache_first_after_freeze=False
    )
    assert bad_tp["dual_ownership"] is True, "dynamic dual_ownership must catch missing cache-first check after freeze"
    for cf in ph["completed_handoffs_cache_full_cases"]:
        assert oracle.simulate_completed_handoffs_cache_full(**cf["input"]) == cf["expected"], cf["name"]
    # Phase 5.10: late direct Commit at tick 1301 (commit_tick=100) returns Unknown with dual_ownership=False!
    assert ph["completed_handoff_cache_skew_guard_ticks"] == 30
    ldc = ph["late_direct_commit_unknown_case"]
    ldc_actual = oracle._run_handoff_step2_vs_step4(**ldc["input"])
    assert ldc_actual == ldc["expected"]
    assert ldc_actual["commit_ack_status"] == "Unknown"
    assert ldc_actual["peer_status"] == "Unknown"
    assert ldc_actual["final_owner"] == "Discarded"
    assert ldc_actual["sender_owns"] is False
    assert ldc_actual["dual_ownership"] is False

    # Phase 5.11 (Astra P1-1): Delayed Ack uses effective_commit_tick = max(commit_tick, ack_arrival_tick) = 200 -> 1369 NotCommitted, 1370 Unknown!
    dack_cases = ph["delayed_ack_effective_commit_tick_cases"]
    assert len(dack_cases) == 2
    for dc in dack_cases:
        assert oracle._run_handoff_step2_vs_step4(**dc["input"]) == dc["expected"], dc["name"]
    assert dack_cases[0]["expected"]["commit_ack_status"] == "NotCommitted"
    assert dack_cases[0]["expected"]["final_owner"] == "Sender"
    assert dack_cases[1]["expected"]["commit_ack_status"] == "Unknown"
    assert dack_cases[1]["expected"]["final_owner"] == "Discarded"

    psm = json.loads((VECTORS_DIR / "protocol_split_merge.json").read_text(encoding="utf-8"))
    sm_case = psm["split_multipart_wal_cutover_barrier"]
    assert oracle.SplitMergeSimulator.run_split(**sm_case["input"]) == sm_case["expected"]
    assert sm_case["expected"]["can_promote_before_final"] is False
    assert sm_case["expected"]["last_applied_before_final_part"] == 101
    assert sm_case["expected"]["last_applied_after_final_part"] == 102
    assert sm_case["expected"]["parent_self_unfroze"] is False
    assert sm_case["expected"]["child_simulated_early"] is False
    assert sm_case["expected"]["dual_ownership_ticks"] == 0
    assert sm_case["expected"]["control_reply_to_both"] == "FinalizeSplit"
    assert sm_case["expected"]["source_frozen_received_at_controller"] is True

    # Mutant: missing SourceFrozen blocks commit even when is_tick_final arrives (Astra P0-2)!
    msf_case = psm["split_missing_source_frozen_aborts"]
    assert oracle.SplitMergeSimulator.run_split(**msf_case["input"]) == msf_case["expected"]
    assert msf_case["expected"]["raft_outcome"] == "Aborted"
    assert msf_case["expected"]["compensating_epoch"] == 9
    # Disabling the guard wrongly commits without SourceFrozen proof!
    unsafe_split = oracle.SplitMergeSimulator.run_split(**dict(msf_case["input"], require_source_frozen=False))
    assert unsafe_split["raft_outcome"] == "Committed", "mutant require_source_frozen=False should violate barrier"

    # Explicit abort with non-+1 compensating_epoch from monotonic next_topology_epoch
    ea_case = psm["split_explicit_abort_compensating_epoch"]
    assert oracle.SplitMergeSimulator.run_split(**ea_case["input"]) == ea_case["expected"]
    assert ea_case["expected"]["raft_outcome"] == "Aborted" and ea_case["expected"]["compensating_epoch"] == 8

    # Missing WAL seq_in_tick=0 + delay 650 terminates cleanly as Aborted (raft_outcome is NEVER None!)
    mw_case = psm["split_missing_wal_seq0_delay_650_aborts"]
    assert oracle.SplitMergeSimulator.run_split(**mw_case["input"]) == mw_case["expected"]
    assert mw_case["expected"]["last_applied_after_final_part"] == 101
    assert mw_case["expected"]["split_promoted_emitted_tick"] is None
    assert mw_case["expected"]["raft_outcome"] == "Aborted"

    st_case = psm["split_timeout_compensating_abort"]
    assert oracle.SplitMergeSimulator.run_split(**st_case["input"]) == st_case["expected"]
    assert st_case["expected"]["compensating_epoch"] == 6
    assert st_case["expected"]["buffered_rejected_topology_changed"] == 5
    assert st_case["expected"]["final_owner"] == "ParentArbiter"

    bo_case = psm["split_pre_promotion_buffer_overflow"]
    assert oracle.SplitMergeSimulator.run_split(**bo_case["input"]) == bo_case["expected"]
    assert bo_case["expected"]["buffered_accepted"] == 1024
    assert bo_case["expected"]["buffered_rejected_queue_full"] == 2

    mc_case = psm["merge_pre_cutover_collision_aborts_before_ready"]
    mc_in = dict(mc_case["input"], committed_handoff_seqs={int(k): v for k, v in mc_case["input"]["committed_handoff_seqs"].items()})
    assert oracle.SplitMergeSimulator.run_merge(**mc_in) == mc_case["expected"]
    assert mc_case["expected"]["merge_ready_emitted"] is False and mc_case["expected"]["abort_emitted"] is True

    ml_case = psm["merge_lawful_handoff_crossing_and_zone_transfer"]
    ml_in = dict(ml_case["input"], committed_handoff_seqs={int(k): v for k, v in ml_case["input"]["committed_handoff_seqs"].items()})
    ml_actual = oracle.SplitMergeSimulator.run_merge(**ml_in)
    assert {k: (v if k != "reconciled_handoffs" else {str(rk): rv for rk, rv in v.items()}) for k, v in ml_actual.items()} == ml_case["expected"]
    assert ml_case["expected"]["merge_ready_emitted"] is True
    assert ml_case["expected"]["reconciled_handoffs"] == {"42": 5}
    assert ml_case["expected"]["ghost_simultaneous_with_authoritative"] is False
    assert ml_case["expected"]["absorbing_own_entities_simulated_ticks"] > 0

    # Mutant: mismatched committed_handoff_seqs[eid] != winner_seq MUST abort as true collision!
    mismatch_merge = oracle.SplitMergeSimulator.run_merge(**dict(ml_in, committed_handoff_seqs={42: 4}))
    assert mismatch_merge["true_collision_entity_ids"] == [42] and mismatch_merge["raft_outcome"] == "Aborted"

    # Mutant: duplicate non-clipped static zone_id MUST fail single_owner_zone_pulse (never hardcoded True)!
    dup_zone_merge = oracle.SplitMergeSimulator.run_merge(**dict(
        ml_in,
        static_zones=[
            {"zone_id": (1 << 63) | (2 << 32) | 2, "attached_entity": None, "local_clipped_only": False},
            {"zone_id": (1 << 63) | (2 << 32) | 2, "attached_entity": None, "local_clipped_only": False},
        ],
    ))
    assert dup_zone_merge["single_owner_zone_pulse"] is False

    mt_case = psm["merge_missing_wal_timeout_and_buffer_overflow"]
    mt_in = dict(mt_case["input"], committed_handoff_seqs={int(k): v for k, v in mt_case["input"]["committed_handoff_seqs"].items()})
    assert oracle.SplitMergeSimulator.run_merge(**mt_in) == mt_case["expected"]
    assert mt_case["expected"]["raft_outcome"] == "Aborted"
    assert mt_case["expected"]["buffered_rejected_queue_full"] == 2
    assert mt_case["expected"]["compensating_epoch"] == 11

    # Two-clock host-monotonic lease proofs & mutants!
    le_case = psm["arbiter_lease_survives_5s_raft_election"]
    assert oracle.SplitMergeSimulator.run_heartbeat_lease_fence(**le_case["input"]) == le_case["expected"]
    assert le_case["expected"]["fenced_steps"] == 0 and le_case["expected"]["dual_active_ticks"] == 0

    lp_case = psm["arbiter_heartbeat_lease_self_fence_under_pause_overload_late_ack"]
    assert oracle.SplitMergeSimulator.run_heartbeat_lease_fence(**lp_case["input"]) == lp_case["expected"]
    assert lp_case["expected"]["safety_margin_ms"] == 2000
    assert lp_case["expected"]["dual_active_ticks"] == 0

    # Mutant 1: legacy tick-based fencing (use_host_monotonic_clock=False) ACTUALLY yields dual_active_ticks > 0!
    tick_fence_mutant = oracle.SplitMergeSimulator.run_heartbeat_lease_fence(**dict(lp_case["input"], use_host_monotonic_clock=False))
    assert tick_fence_mutant["dual_active_ticks"] > 0, tick_fence_mutant

    # Mutant 2: renewing from receipt time instead of send time ACTUALLY yields dual_active_ticks > 0!
    receipt_renew_mutant = oracle.SplitMergeSimulator.run_heartbeat_lease_fence(
        controller_clock_ms=0,
        arbiter_clock_ms=0,
        ack_delivery_delay_ms=2500,
        lease_duration_ms=10000,
        reassign_lease_ms=12000,
        use_host_monotonic_clock=True,
        renew_from_receipt_time=True,
    )
    assert receipt_renew_mutant["dual_active_ticks"] > 0, receipt_renew_mutant

    # Mutant 3: CLOCK_MONOTONIC freezing during VM suspend yields dual_active_ticks > 0!
    vm_freeze_mutant = oracle.SplitMergeSimulator.run_heartbeat_lease_fence(
        controller_clock_ms=0,
        arbiter_clock_ms=0,
        arbiter_pause_start_ms=5000,
        arbiter_pause_ms=20000,
        lease_duration_ms=10000,
        reassign_lease_ms=12000,
        use_host_monotonic_clock=True,
        clock_freezes_on_pause=True,
        observe_duration_ms=30000,
    )
    assert vm_freeze_mutant["dual_active_ticks"] > 0, vm_freeze_mutant

    # Sticky LeaseFenced + Step 9 pre-flush drop proofs
    st_case = psm["arbiter_lease_sticky_fence_blocks_late_ack"]
    assert oracle.SplitMergeSimulator.run_heartbeat_lease_fence(**st_case["input"]) == st_case["expected"]
    assert st_case["expected"]["final_lease_fenced"] is True
    pf_case = psm["arbiter_lease_post_entry_pre_flush_drop"]
    assert oracle.SplitMergeSimulator.run_heartbeat_lease_fence(**pf_case["input"]) == pf_case["expected"]
    assert pf_case["expected"]["dropped_outbound_flushes"] == 1
    assert pf_case["expected"]["stale_outputs_after_reassign"] == 0
    # Wide zone logical_event_id merge dedupe + mismatched SourceFrozen proof + Event Bus OwnershipEpochFence
    wzm = psm["merge_wide_zone_logical_event_dedupe"]
    assert oracle.SplitMergeSimulator.run_merge(**wzm["input"]) == wzm["expected"]
    assert len(wzm["expected"]["transferred_static_zone_ids"]) == 1 and wzm["pulses_over_600_ticks_interval_60"] == 10
    bad_sf = psm["split_mismatched_source_frozen_proof_aborts"]
    assert oracle.SplitMergeSimulator.run_split(**bad_sf["input"]) == bad_sf["expected"]
    assert bad_sf["expected"]["raft_outcome"] == "Aborted"
    ebf = psm["event_bus_ownership_fence_cases"]
    cur_map = {tuple(int(x) for x in k.split(":")): v for k, v in ebf["current_epoch_by_cell"].items()}
    assert [oracle.evaluate_event_bus_fence(fences=ebf["fences"], current_epoch_by_cell=cur_map, record=c["record"]) for c in ebf["cases"]] == [
        "Accepted", "RejectedFenced", "Accepted", "Accepted", "Accepted", "RejectedFenced", "Accepted"
    ]
    # Pass 5.8a: Early valid SourceFrozen proofs, multi-zone ordinal merge, pre-commit Merge aborts, freshness-checked readmit & exact 10s ACK fence
    for esf in psm["split_early_valid_source_frozen_proof_cases"]:
        assert oracle.SplitMergeSimulator.run_split(**esf["input"]) == esf["expected"], esf["name"]
        assert esf["expected"]["raft_outcome"] == "Committed", esf["name"]
    mzo = psm["merge_multi_zone_ordinal_preservation"]
    assert oracle.SplitMergeSimulator.run_merge(**mzo["input"]) == mzo["expected"]
    assert len(mzo["expected"]["transferred_static_zone_ids"]) == 2 and mzo["expected"]["single_owner_zone_pulse"] is True
    msk = psm["merge_pre_commit_skew_aborts"]
    assert oracle.SplitMergeSimulator.run_merge(**msk["input"]) == msk["expected"]
    assert msk["expected"]["raft_outcome"] == "Aborted" and msk["expected"]["merge_promoted_emitted"] is False
    mcf = psm["merge_pre_commit_cache_full_aborts"]
    assert oracle.SplitMergeSimulator.run_merge(**mcf["input"]) == mcf["expected"]
    assert mcf["expected"]["raft_outcome"] == "Aborted" and mcf["expected"]["pre_commit_abort_reason"] == "CacheFull"
    fsr = psm["arbiter_fail_stop_reregister_new_id"]
    assert oracle.SplitMergeSimulator.run_heartbeat_lease_fence(**fsr["input"]) == fsr["expected"]
    assert fsr["expected"]["fail_stop_wiped"] is True and fsr["expected"]["sockets_closed"] is True
    assert fsr["expected"]["producer_revoked"] is True and fsr["expected"]["reregistered_arbiter_id"] == 42
    assert fsr["expected"]["dual_active_ticks"] == 0
    fsp_stale = psm["finalize_split_stale_heartbeat_aborts_pre_commit"]
    assert oracle.SplitMergeSimulator.simulate_finalize_split_freshness_gate(**fsp_stale["input"]) == fsp_stale["expected"]
    assert fsp_stale["expected"]["raft_outcome"] == "AbortedPreCommit" and fsp_stale["expected"]["stranded_split"] is False
    fsp_ok = psm["finalize_split_fresh_heartbeat_commits"]
    assert oracle.SplitMergeSimulator.simulate_finalize_split_freshness_gate(**fsp_ok["input"]) == fsp_ok["expected"]
    assert fsp_ok["expected"]["raft_outcome"] == "Committed" and fsp_ok["expected"]["deadline_reset"] is True
    fsp_pause = psm["finalize_split_post_commit_pause_triggers_crash_recovery"]
    assert oracle.SplitMergeSimulator.simulate_finalize_split_freshness_gate(**fsp_pause["input"]) == fsp_pause["expected"]
    assert fsp_pause["expected"]["child_fail_stop_fenced"] is True
    assert fsp_pause["expected"]["recovery_via_crash_reassignment"] is True
    assert fsp_pause["expected"]["reassigned_at_ms"] == 17000
    assert fsp_pause["expected"]["fenced_epoch"] == 1
    assert fsp_pause["expected"]["new_ownership_epoch"] == 2
    assert fsp_pause["expected"]["replacement_arbiter_id"] == 3
    assert fsp_pause["expected"]["cell_state"] == "Reassigned"
    assert fsp_pause["expected"]["permanently_stranded"] is False
    # Phase 5.12: empty warm pool marks cell Unassigned (replacement_arbiter_id=0), out-of-range >=2^31 rejected,
    # and disabled crash-recovery mutant genuinely sets permanently_stranded=True!
    fsp_empty = psm["finalize_split_post_commit_pause_empty_warm_pool_unassigned"]
    assert oracle.SplitMergeSimulator.simulate_finalize_split_freshness_gate(**fsp_empty["input"]) == fsp_empty["expected"]
    assert fsp_empty["expected"]["cell_state"] == "Unassigned" and fsp_empty["expected"]["replacement_arbiter_id"] == 0
    bad_id_pool = oracle.SplitMergeSimulator.simulate_finalize_split_freshness_gate(
        **dict(fsp_pause["input"], warm_pool_ready_ids=[1 << 31])
    )
    assert bad_id_pool["cell_state"] == "Unassigned" and bad_id_pool["replacement_arbiter_id"] == 0
    # Phase 5.13 (Astra P2-2 / Opus P2-7): FIFO warm-pool replacement allows pre-registered Ready node ID 9 replacing child 20,
    # and invalid child_arbiter_id (<1 or >=2^31) is rejected!
    fifo_pool = oracle.SplitMergeSimulator.simulate_finalize_split_freshness_gate(
        **dict(fsp_pause["input"], child_arbiter_id=20, warm_pool_ready_ids=[9, 25])
    )
    assert fifo_pool["cell_state"] == "Reassigned" and fifo_pool["replacement_arbiter_id"] == 9
    for bad_child in (0, 1 << 31):
        raised = False
        try:
            oracle.SplitMergeSimulator.simulate_finalize_split_freshness_gate(
                **dict(fsp_pause["input"], child_arbiter_id=bad_child)
            )
        except ValueError:
            raised = True
        assert raised, f"expected ValueError for child_arbiter_id={bad_child}"
    stranded_mutant = oracle.SplitMergeSimulator.simulate_finalize_split_freshness_gate(
        **dict(fsp_pause["input"], execute_crash_recovery=False)
    )
    assert stranded_mutant["permanently_stranded"] is True and stranded_mutant["stranded_split"] is True

    # Phase 5.13 (Astra P2-5): Combined atomic Commit skew-rejection golden vectors in protocol_handoff.json
    ph_data = json.loads((VECTORS_DIR / "protocol_handoff.json").read_text(encoding="utf-8"))
    assert len(ph_data["atomic_commit_skew_rejection_cases"]) == 2
    for ac in ph_data["atomic_commit_skew_rejection_cases"]:
        got = oracle.simulate_handoff_commit_atomic_skew_check(**ac["input"])
        assert got == ac["expected"]
        assert got["commit_ack_status"] == "NotCommitted" and got["zero_state_mutation"] is True
        assert got["shadow_purged"] is True and got["abort_tombstone_written"] is True

    # Phase 5.11/5.12: 240-tick PreFreeze settlement budget split case (pre_freeze_start_tick=100, cutover_tick=340)
    sp240 = psm["split_240_tick_prefreeze_budget_case"]
    assert sp240["pre_freeze_start_tick"] == 100
    assert sp240["expected"]["cutover_tick"] - sp240["pre_freeze_start_tick"] == 240
    assert sp240["wal_parts_initial_count"] == 238
    assert sp240["expected"]["cutover_tick"] - sp240["expected"]["snapshot_tick"] == 240
    assert sp240["expected"]["raft_outcome"] == "Committed"
    assert sp240["expected"]["dual_ownership_ticks"] == 0

    # Phase 5.12/5.13 (Astra P1-7 / Opus P2-7): immediate claim arbitration:
    # (1) suppresses duplicate remote (event_id, target_entity_id),
    # (2) replays exact cached terminal outcome on duplicate local (proposal_event_id, entity_id),
    # (3) handles >256 claims without silent drop, and
    # (4) emits RejectReason::LedgerSaturated (code 6) on genuine bucket overflow!
    dup_claim_res = oracle.simulate_immediate_claim_arbitration(
        current_tick=100,
        target_entity_id=801,
        local_claims=[
            {"proposal_event_id": "22222222-0000-4000-8000-000000000001", "entity_id": 20, "client_seq": 1, "target_entity_id": 801, "claim_tick": 100},
            {"proposal_event_id": "22222222-0000-4000-8000-000000000001", "entity_id": 20, "client_seq": 2, "target_entity_id": 801, "claim_tick": 100},
        ],
        remote_claims=[
            {"event_id": "11111111-0000-4000-8000-000000000099", "source_arbiter_id": 2, "target_entity_id": 801, "claimant_entity_id": 10, "claim_tick": 41},
            {"event_id": "11111111-0000-4000-8000-000000000099", "source_arbiter_id": 2, "target_entity_id": 801, "claimant_entity_id": 10, "claim_tick": 41},
        ],
    )
    assert len(dup_claim_res["remote_relay_results"]) == 1 and dup_claim_res["remote_relay_results"][0]["won"] is True
    assert len(dup_claim_res["local_rejections"]) == 2 and all(r["reason_code"] == oracle.ARPG_REJECT_CONFLICT for r in dup_claim_res["local_rejections"])
    # Duplicate local WINNER replays ActionAck (outcome_code=0)!
    dup_win_res = oracle.simulate_immediate_claim_arbitration(
        current_tick=100,
        target_entity_id=802,
        local_claims=[
            {"proposal_event_id": "22222222-0000-4000-8000-000000000002", "entity_id": 21, "client_seq": 1, "target_entity_id": 802, "claim_tick": 100},
            {"proposal_event_id": "22222222-0000-4000-8000-000000000002", "entity_id": 21, "client_seq": 2, "target_entity_id": 802, "claim_tick": 100},
        ],
        remote_claims=[],
    )
    assert len(dup_win_res["local_acks"]) == 2 and len(dup_win_res["local_rejections"]) == 0
    # 260 local claims: zero silent drops!
    big_claims = [
        {"proposal_event_id": f"22222222-0000-4000-8000-00000001{i:04d}", "entity_id": 100 + i, "client_seq": 1, "target_entity_id": 803, "claim_tick": 100}
        for i in range(260)
    ]
    big_res = oracle.simulate_immediate_claim_arbitration(current_tick=100, target_entity_id=803, local_claims=big_claims, remote_claims=[])
    assert len(big_res["local_acks"]) == 1 and len(big_res["local_rejections"]) == 259
    # Genuine bucket overflow -> RejectReason::LedgerSaturated (code 6)
    ovf_res = oracle.simulate_immediate_claim_arbitration(
        current_tick=100, target_entity_id=804,
        local_claims=[
            {"proposal_event_id": "22222222-0000-4000-8000-000000000010", "entity_id": 30, "client_seq": 1, "target_entity_id": 804, "claim_tick": 100},
            {"proposal_event_id": "22222222-0000-4000-8000-000000000011", "entity_id": 31, "client_seq": 1, "target_entity_id": 804, "claim_tick": 100},
        ],
        remote_claims=[], bucket_capacity=1,
    )
    assert len(ovf_res["local_acks"]) == 1 and len(ovf_res["local_rejections"]) == 1 and ovf_res["local_rejections"][0]["reason_code"] == 6
    ex10 = psm["arbiter_exact_10000ms_ack_fences_first"]
    assert oracle.SplitMergeSimulator.run_heartbeat_lease_fence(**ex10["input"]) == ex10["expected"]
    assert ex10["expected"]["arbiter_self_fenced_at_ms"] == 10000 and ex10["expected"]["final_lease_fenced"] is True
    # Equal-sequence merge collision rejected even when committed_handoff_seqs matches!
    eq_seq_merge = oracle.SplitMergeSimulator.run_merge(
        snapshot_tick=10, cutover_tick=12, topology_epoch=3,
        absorbing_entities=[{"entity_id": 42, "handoff_seq": 5}],
        retiring_entities=[{"entity_id": 42, "handoff_seq": 5}],
        committed_handoff_seqs={42: 5}, attached_zones=[], static_zones=[],
    )
    assert eq_seq_merge["true_collision_entity_ids"] == [42] and eq_seq_merge["raft_outcome"] == "Aborted"


def test_rudp_window_mutants() -> None:
    rw = json.loads((VECTORS_DIR / "rudp_window.json").read_text(encoding="utf-8"))
    assert rw["rudp_reliable_window"] == 32
    assert rw["rudp_sender_queue_max"] == 1024
    assert rw["seq33_when_window_full"]["status"] == "WindowFullQueued"
    assert rw["selective_ack_leaving_seq1_unacked"]["promoted_seqs"] == []
    assert rw["head_ack_seq1_promotes_seq33"]["promoted_seqs"] == [33]
    assert rw["sender_queue_full_backpressure"]["status"] == "QueueFull"
    assert rw["ack_only_invariants"] == {"channel": 1, "seq": 0, "payload_len": 0}
    assert rw["ack_only_when_window_and_queue_full"]["status"] == "TransmittedControl"
    assert rw["ack_only_when_window_and_queue_full"]["seq"] == 0
    assert [x["expected"] for x in rw["unreliable_monotonic_validation"]] == [
        "Accepted", "ReplaySeq", "MalformedFrame", "ReplaySeq", "Accepted"
    ]
    assert [x["expected"] for x in rw["reliable_sliding_receive_window"]] == [
        "Accepted", "Accepted", "ReplaySeq", "Accepted", "Accepted", "ReplaySeq", "ReplaySeq", "Accepted", "ReplaySeq"
    ]
    assert rw["exponential_rto_schedule_ticks"] == [3, 6, 12, 24, 30, 30]


def test_arpg_combat_math_mutants() -> None:
    codec = oracle.SchemaCodec()
    acm = json.loads((VECTORS_DIR / "arpg_combat_math.json").read_text(encoding="utf-8"))
    assert acm["game_schema_version"] == 7
    assert "claim_window_ticks" not in acm

    # Evasion rating -> probability conversion (catches legacy direct-clamp 60%-at-1-agility bug!)
    ev_by_ag = {c["agility"]: c for c in acm["evasion_formula_cases"]}
    assert ev_by_ag[0]["expected_evasion_chance"] == 0
    assert abs(ev_by_ag[1]["expected_evasion_chance"] - oracle.fx_div_trunc_sat(oracle.fx_from_i32(5), oracle.fx_from_i32(105))) == 0
    assert ev_by_ag[1]["expected_evasion_chance"] < oracle.fx_parse_decimal("0.05")
    assert ev_by_ag[20]["expected_evasion_chance"] == oracle.fx_parse_decimal("0.50")
    assert ev_by_ag[30]["expected_evasion_chance"] == oracle.fx_div_trunc_sat(oracle.fx_from_i32(150), oracle.fx_from_i32(250))
    assert abs(ev_by_ag[30]["expected_evasion_chance"] - oracle.fx_parse_decimal("0.60")) <= 1
    assert ev_by_ag[50]["expected_evasion_chance"] == oracle.fx_parse_decimal("0.60")
    # Legacy mutant: min(0.60, agility * 5.0) erroneously returns 0.60 at agility=1!
    broken_direct_evade = min(oracle.fx_parse_decimal("0.60"), oracle.fx_from_i32(5))
    assert broken_direct_evade != ev_by_ag[1]["expected_evasion_chance"]

    base_s = acm["stat_compilation_cases"][0]
    assert oracle.compile_arpg_stats(
        base_s["level"], base_s["vigor"], base_s["agility"], base_s["endurance"], base_s["intellect"],
        base_s["perception"], base_s["willpower"], base_s["spirit"], base_s["attunement"], base_s["fortune"],
        modifiers=[tuple(m) for m in base_s["modifiers"]],
    ) == base_s["expected"]
    # Mutant: ignoring level_mult gives max_hp=720 instead of floor(720 * 1.18)=849!
    assert base_s["expected"]["max_hp"] == 849 and base_s["expected"]["max_hp"] != 720
    # thorns_damage MUST be raw integer HP (20 for attunement=20, NOT 85899345920!)
    assert base_s["expected"]["thorns_damage"] == 20
    # Mutant: linear 0.02*agility above 100 gives ~8.0 m/s instead of ~7.25 m/s!
    linear_move_mutant = oracle.fx_add_sat(oracle.fx_from_i32(5), 150 * oracle.fx_parse_decimal("0.02"))
    assert base_s["expected"]["move_speed"] < linear_move_mutant
    assert abs(base_s["expected"]["move_speed"] - oracle.fx_parse_decimal("7.25")) < 1000

    # 200M Endurance full i64 max_hp (MUST NOT saturate at i32::MAX = 2,147,483,647!)
    big_end = next(c for c in acm["stat_compilation_cases"] if c["name"] == "endurance_200m_full_i64_max_hp")
    assert big_end["expected"]["max_hp"] == 2_832_000_354 and big_end["expected"]["max_hp"] > (1 << 31) - 1
    assert big_end["expected"]["thorns_damage"] == 20

    pass4 = acm["stat_compilation_cases"][1]
    assert oracle.compile_arpg_stats(
        pass4["level"], pass4["vigor"], pass4["agility"], pass4["endurance"], pass4["intellect"],
        pass4["perception"], pass4["willpower"], pass4["spirit"], pass4["attunement"], pass4["fortune"],
        modifiers=[tuple(m) for m in pass4["modifiers"]],
    ) == pass4["expected"]
    # Mutant: eager per-modifier clamp at 0.75 before -0.35 would give 0.40 instead of ~0.70!
    eager_clamp_mutant = oracle.fx_sub_sat(oracle.fx_parse_decimal("0.75"), oracle.fx_parse_decimal("0.35"))
    assert pass4["expected"]["crit_chance"] > eager_clamp_mutant
    assert abs(pass4["expected"]["crit_chance"] - oracle.fx_parse_decimal("0.70")) < 1000

    # Negative attack_speed override floored at >= 0.1 & crit_multiplier capped at <= 5.0
    neg_case = acm["stat_compilation_cases"][2]
    assert oracle.compile_arpg_stats(
        neg_case["level"], neg_case["vigor"], neg_case["agility"], neg_case["endurance"], neg_case["intellect"],
        neg_case["perception"], neg_case["willpower"], neg_case["spirit"], neg_case["attunement"], neg_case["fortune"],
        modifiers=[tuple(m) for m in neg_case["modifiers"]],
    ) == neg_case["expected"]
    assert neg_case["expected"]["attack_speed"] == oracle.fx_parse_decimal("0.1")
    assert neg_case["expected"]["crit_multiplier"] == oracle.fx_from_i32(5)
    assert neg_case["expected"]["damage_threshold"] == 0
    assert neg_case["expected"]["incoming_damage_amp"] == 0

    # Complete stat compiler: resolve + all 16 resistances + every OffenseField/DefenseField/CoreField modifier (no KeyError!)
    all_mod_stats = oracle.compile_arpg_stats(
        10, 10, 10, 10, 10, 10, 10, 10, 10, 10,
        resolve=20, presence=10, cunning=15,
        modifiers=[
            ("FlatAdd", "curse_resistance", oracle.fx_parse_decimal("0.10")),
            ("FlatAdd", "counter_attack_chance", oracle.fx_parse_decimal("0.05")),
            ("FlatAdd", "global_damage_multiplier", oracle.fx_parse_decimal("0.25")),
            ("FlatAdd", "armor_penetration_pct", oracle.fx_parse_decimal("0.10")),
            ("FlatAdd", "armor_penetration_flat", oracle.fx_from_i32(5)),
            ("FlatAdd", "aoe_radius_multiplier", oracle.fx_parse_decimal("0.20")),
            ("FlatAdd", "projectile_speed_multiplier", oracle.fx_parse_decimal("0.15")),
            ("FlatAdd", "status_effect_duration", oracle.fx_parse_decimal("0.10")),
            ("FlatAdd", "thorns_damage", oracle.fx_from_i32(10)),
            ("FlatAdd", "ambush_damage_multiplier", oracle.fx_parse_decimal("0.30")),
            ("FlatAdd", "debuff_bonus_damage", oracle.fx_from_i32(8)),
            ("FlatAdd", "hp_regen_per_tick", oracle.fx_parse_decimal("0.50")),
            ("FlatAdd", "resource_regen_per_tick", oracle.fx_parse_decimal("0.25")),
            ("FlatAdd", "weight", oracle.fx_from_i32(2)),
            ("FlatAdd", "time_scale", oracle.fx_parse_decimal("0.10")),
            ("FlatAdd", "max_hp_bonus", oracle.fx_from_i32(50)),
            ("FlatAdd", "max_resource_bonus", oracle.fx_from_i32(25)),
            *[("FlatAdd", f"resistance_{i}", oracle.fx_from_i32(5)) for i in range(16)],
        ],
    )
    assert abs(all_mod_stats["curse_resistance"] - oracle.fx_parse_decimal("0.20")) < 1000
    assert abs(all_mod_stats["counter_attack_chance"] - oracle.fx_parse_decimal("0.095")) < 1000
    assert all_mod_stats["global_damage_multiplier"] == oracle.fx_parse_decimal("1.25")
    assert all_mod_stats["thorns_damage"] == 20  # raw integer HP: 10 (attunement) + 10 (FlatAdd)
    assert all(f"resistance_{i}" in all_mod_stats for i in range(16))

    for fc in acm["falloff_curve_cases"]:
        assert oracle.compute_falloff_multiplier(fc["curve"], fc["dist"], fc["norm_radius"]) == fc["expected_multiplier"]

    # Phase 1 pre-roll vectors: complete wire-encodable CombatContext round-trip + slot 9 ignored!
    pr = acm["preroll_cases"][0]
    assert oracle.preroll_arpg_combat_context(**pr["input"]) == pr["expected"]
    assert oracle.decode_arpg_versioned(codec, "CombatContext", bytes.fromhex(pr["wire_hex"])) == pr["expected"]
    assert pr["expected"]["impact_distance"] == 0
    assert sum(c["amount"] for c in pr["expected"]["damage_breakdown"]) == pr["expected"]["base_damage"]
    pr9 = acm["preroll_cases"][1]
    assert oracle.preroll_arpg_combat_context(**pr9["input"]) == pr9["expected"]
    assert pr9["expected"]["base_damage"] == oracle.fx_from_i32(100)
    assert pr9["expected"]["damage_breakdown"] == [{"damage_type": "Slashing", "amount": oracle.fx_from_i32(100)}]
    pr_sat = acm["preroll_cases"][2]
    assert oracle.preroll_arpg_combat_context(**pr_sat["input"]) == pr_sat["expected"]
    assert oracle.decode_arpg_versioned(codec, "CombatContext", bytes.fromhex(pr_sat["wire_hex"])) == pr_sat["expected"]
    assert pr_sat["expected"]["is_critical_strike"] is True
    assert pr_sat["expected"]["attacker_arbiter_id"] == 9
    assert pr_sat["expected"]["base_damage"] == (1 << 63) - 1
    assert [c["amount"] for c in pr_sat["expected"]["damage_breakdown"]] == [1_500_000_000 << 32, 1_500_000_000 << 32]

    by_hit = {h["name"]: h for h in acm["hit_pipeline_cases"]}
    for hc in acm["hit_pipeline_cases"]:
        assert oracle.resolve_arpg_hit_pipeline(**hc["params"]) == hc["expected"], hc["name"]
    assert by_hit["negative_resistance_minus_50_amplifies_1_5x"]["expected"]["hp_loss"] == 150
    # Phase 2 MUST NOT double-multiply crit when Phase 1 already pre-rolled base_damage=150!
    assert by_hit["phase2_preserves_phase1_crit_without_double_multiply"]["expected"]["is_critical_strike"] is True
    assert by_hit["phase2_preserves_phase1_crit_without_double_multiply"]["expected"]["hp_loss"] == 150
    # Armor pen 150% clamped to 100%: +50 resistance becomes 0, NOT -25 (hp_loss == 100, NOT 125!)
    assert by_hit["armor_pen_150_pct_clamped_to_100_pct"]["expected"]["hp_loss"] == 100
    # Full i64 HP > i32::MAX works cleanly without asserting!
    big_hp = by_hit["i64_hp_exceeding_i32_max"]["expected"]
    assert big_hp["hp_loss"] == 400 and big_hp["hp_after"] == 4_999_999_600 and big_hp["leech_hp"] == 40
    # 5-trillion-HP boss 10%-max-HP conditional hit produces exact Q32.32 wide-scaled 500_000_000_465 HP (no i32/i64 saturation!)
    boss_pct = by_hit["boss_5_trillion_hp_10pct_max_hp_conditional"]["expected"]
    assert boss_pct["hp_loss"] == 500_000_000_465
    assert boss_pct["hp_loss"] == (5_000_000_000_000 * oracle.fx_parse_decimal("0.1")) >> 32
    # TrueDamage excludes BOTH lifesteal and spell vamp!
    td_leech = by_hit["true_damage_excludes_lifesteal_and_spell_vamp"]["expected"]
    assert td_leech["hp_loss"] == 200 and td_leech["leech_hp"] == 0 and td_leech["lifesteal_hp"] == 0 and td_leech["spell_vamp_hp"] == 0
    # Multi-component damage_breakdown mitigates Slashing (50% res) & Fire (0% res) independently!
    mc_hit = by_hit["multi_component_damage_breakdown_independent_mitigation"]["expected"]
    assert mc_hit["hp_loss"] == 75
    assert mc_hit["lifesteal_hp"] == (25 * oracle.fx_parse_decimal("0.2")) >> 32
    assert mc_hit["spell_vamp_hp"] == (50 * oracle.fx_parse_decimal("0.2")) >> 32
    assert mc_hit["leech_hp"] == mc_hit["lifesteal_hp"] + mc_hit["spell_vamp_hp"]
    # Mixed-damage single DR after sum: (ONE - 1) + (ONE + 1) at 50% DR MUST yield 1 HP (per-component DR mutant yields 0 HP!)
    dr_round = by_hit["mixed_breakdown_single_dr_after_sum"]["expected"]
    assert dr_round["hp_loss"] == 1
    dr_half = oracle.fx_parse_decimal("0.5")
    per_comp_dr_mutant = (
        oracle._w_mul_floor(oracle.ONE - 1, dr_half)
        + oracle._w_mul_floor(oracle.ONE + 1, dr_half)
    ) >> 32
    assert per_comp_dr_mutant == 0 and dr_round["hp_loss"] != per_comp_dr_mutant
    # Mixed-type AddDamageTargetMaxHpPct mitigates Fire bonus by Fire res (80), TrueDamage bonus bypasses res (50), and excludes TrueDamage from leech!
    add_pct = by_hit["mixed_type_add_damage_target_max_hp_pct"]["expected"]
    assert add_pct["hp_loss"] == 180
    assert add_pct["lifesteal_hp"] == (50 * oracle.fx_parse_decimal("0.2")) >> 32
    assert add_pct["spell_vamp_hp"] == (80 * oracle.fx_parse_decimal("0.2")) >> 32
    assert add_pct["leech_hp"] == add_pct["lifesteal_hp"] + add_pct["spell_vamp_hp"]
    # Remote attacker emits LeechHeal + ReactiveProcRequest to context.attacker_arbiter_id (9), NOT intermediate projectile simulator (7)!
    rem_hit = by_hit["remote_attacker_leech_and_reactive_proc_relay"]["expected"]
    assert rem_hit["fired_procs"] == ["Thorns"]
    assert rem_hit["attacker_procs_this_tick_after"] == 4
    assert [r["relay_payload"]["variant"] for r in rem_hit["outgoing_relays"]] == ["LeechHeal", "ReactiveProcRequest"]
    assert all(r["target_arbiter_id"] == 9 for r in rem_hit["outgoing_relays"])
    # Spell vamp + independent attacker vs victim proc budgets + concrete follow-up procs & knockback
    sv_proc = by_hit["spell_vamp_and_independent_proc_budgets"]["expected"]
    assert sv_proc["spell_vamp_hp"] == 19 and sv_proc["leech_hp"] == 19  # floor(100 * fx(0.2)=858993459 / 2^32) == 19
    assert sv_proc["knockback_applied"] == oracle.fx_from_i32(5)
    assert sv_proc["fired_procs"] == ["OnHit"]
    assert sv_proc["victim_procs_this_tick_after"] == 4 and sv_proc["attacker_procs_this_tick_after"] == 1
    assert sv_proc["follow_up_procs"][0]["damage"] == oracle.fx_from_i32(20) and sv_proc["follow_up_procs"][0]["proc_depth"] == 1
    # Monster death hard event carries u32 monster_type_id=65536 + location + participants
    md_hit = by_hit["monster_death_emits_u32_monster_type_and_location"]["expected"]
    assert md_hit["emitted_hard_events"][0]["variant"] == "MonsterDied"
    assert md_hit["emitted_hard_events"][0]["monster_type_id"] == 65536
    assert md_hit["emitted_hard_events"][0]["location"] == {"x": oracle.fx_from_i32(15), "y": oracle.fx_from_i32(-8)}
    assert len(md_hit["emitted_hard_events"][0]["participants"]) == 17
    assert md_hit["emitted_hard_events"][0]["participants"][0] == {"entity_id": 99, "damage_dealt": 0, "healing_done": 2000}
    assert by_hit["barrier_full_absorption_suppresses_step11_procs_and_leech"]["expected"]["hp_loss"] == 0
    assert by_hit["barrier_full_absorption_suppresses_step11_procs_and_leech"]["expected"]["procs_fired"] == 0
    assert by_hit["barrier_partial_overflow_fires_step11_procs_on_actual_hp_loss"]["expected"]["hp_loss"] == 70
    assert by_hit["barrier_partial_overflow_fires_step11_procs_on_actual_hp_loss"]["expected"]["leech_hp"] == 7
    assert by_hit["barrier_partial_overflow_fires_step11_procs_on_actual_hp_loss"]["expected"]["fired_procs"] == ["Thorns", "OnHit"]
    # A-14: Barrier absorption applies BEFORE resistance (100 dmg, 60 barrier, 50% res -> 40 post-barrier -> 20 HP damage).
    bbr = by_hit["barrier_before_resistance_100dmg_60barrier_50res"]["expected"]
    assert bbr["absorbed"] == 60 and bbr["barrier_after"] == 0 and bbr["hp_loss"] == 20 and bbr["hp_after"] == 980
    assert by_hit["true_damage_bypasses_evasion_block_res_dr"]["expected"]["dodged"] is False
    assert by_hit["true_damage_bypasses_evasion_block_res_dr"]["expected"]["blocked"] is False
    assert by_hit["true_damage_bypasses_evasion_block_res_dr"]["expected"]["hp_loss"] == 80
    # proc_depth == 1 MUST fire 0 procs and 0 leech!
    assert by_hit["reactive_proc_depth_1_prevents_recursive_thorns"]["expected"]["reactive_proc_enqueued"] is False
    assert by_hit["reactive_proc_depth_1_prevents_recursive_thorns"]["expected"]["procs_fired"] == 0
    assert by_hit["reactive_proc_depth_1_prevents_recursive_thorns"]["expected"]["leech_hp"] == 0
    assert by_hit["max_procs_per_entity_per_tick_4_ceiling"]["expected"]["procs_fired"] == 0
    # Tick reset clears procs_this_tick when current_tick != procs_last_tick
    assert by_hit["procs_last_tick_reset_on_new_tick"]["expected"]["procs_fired"] == 1
    assert by_hit["procs_last_tick_reset_on_new_tick"]["expected"]["procs_this_tick_after"] == 1
    # Overkill 1 HP with 25% lifesteal MUST yield hp_loss=1 and leech_hp=0 (never 25!)
    overkill = by_hit["overkill_1hp_lifesteal_uses_actual_hp_loss"]["expected"]
    assert overkill["hp_loss"] == 1 and overkill["leech_hp"] == 0 and overkill["killed"] is True
    # Active deterministic SHA-256 RNG rolls for evasion, block, counter-attack (Phase 1 crit!)
    assert by_hit["active_evasion_rng_roll_dodges"]["expected"]["dodged"] is True
    assert by_hit["active_block_rng_roll_halves_damage"]["expected"]["blocked"] is True
    assert by_hit["active_block_rng_roll_halves_damage"]["expected"]["hp_loss"] == 50
    full13 = by_hit["active_crit_conditionals_falloff_amp_armor_pen_threshold_status"]["expected"]
    assert full13["is_critical_strike"] is True
    assert full13["fired_procs"] == ["CounterAttack"]
    assert full13["status_applied"] is True and full13["status_duration_ticks"] == 135
    # Verify conditional mutant: dropping conditionals changes hp_loss!
    no_cond_params = dict(by_hit["active_crit_conditionals_falloff_amp_armor_pen_threshold_status"]["params"], conditionals=[])
    assert oracle.resolve_arpg_hit_pipeline(**no_cond_params)["hp_loss"] != full13["hp_loss"]
    # Verify armor pen mutant: dropping armor_pen_pct/flat changes hp_loss!
    no_pen_params = dict(by_hit["active_crit_conditionals_falloff_amp_armor_pen_threshold_status"]["params"], armor_pen_pct=0, armor_pen_flat=0)
    assert oracle.resolve_arpg_hit_pipeline(**no_pen_params)["hp_loss"] != full13["hp_loss"]
    # Verify damage_threshold mutant: dropping damage_threshold changes hp_loss!
    no_thr_params = dict(by_hit["active_crit_conditionals_falloff_amp_armor_pen_threshold_status"]["params"], damage_threshold=0)
    assert oracle.resolve_arpg_hit_pipeline(**no_thr_params)["hp_loss"] != full13["hp_loss"]
    # Verify falloff mutant: setting falloff_curve=None changes hp_loss!
    no_fo_params = dict(by_hit["active_crit_conditionals_falloff_amp_armor_pen_threshold_status"]["params"], falloff_curve="None")
    assert oracle.resolve_arpg_hit_pipeline(**no_fo_params)["hp_loss"] != full13["hp_loss"]

    # Remote relay wire round-trip, single-hop best-effort delivery, distinct UUIDv5 domains, DoT caster_arbiter_id & budget checks
    rr = acm["remote_relay_behavioral_case"]
    for vname, hx in rr["relay_payload_hex_by_variant"].items():
        dec = oracle.decode_arpg_versioned(codec, "ArpgRelayPayload", bytes.fromhex(hx))
        assert dec["variant"] == vname
    assert rr["local_first_no_relay"]["route"] == "Local"
    assert rr["local_first_no_relay"]["emitted_relay_event_id"] is None
    assert rr["local_first_no_relay"]["stale_remote_effect_drop_total"] == 0
    leech_hop = rr["single_hop_leech_neighbor"]
    proc_hop = rr["single_hop_proc_neighbor"]
    assert leech_hop["route"] == "SingleHopNeighbor" and leech_hop["domain_tag"] == "SMA-LEECH-V1"
    assert proc_hop["route"] == "SingleHopNeighbor" and proc_hop["domain_tag"] == "SMA-PROC-V1"
    assert leech_hop["emitted_relay_event_id"] != proc_hop["emitted_relay_event_id"]
    assert leech_hop["receiver_action"] == "Applied" and proc_hop["receiver_action"] == "Applied"
    dot_rr = rr["dot_pulse_remote_leech_uses_caster_arbiter_id"]
    dot_dec = oracle.decode_arpg_versioned(codec, "ArpgDotPulsePayload", bytes.fromhex(dot_rr["dot_pulse_hex"]))
    assert dot_dec["caster_arbiter_id"] == 9 and dot_rr["outcome"]["target_arbiter_id"] == 9
    assert dot_rr["outcome"]["domain_tag"] == "SMA-LEECH-V1" and dot_rr["outcome"]["receiver_action"] == "Applied"
    assert rr["stale_owner_dropped_no_forward"]["receiver_action"] == "DroppedStaleOwner"
    assert rr["stale_owner_dropped_no_forward"]["stale_remote_effect_drop_total"] == 1
    assert rr["non_neighbor_dropped_no_relay"]["route"] == "DroppedNotNeighbor"
    assert rr["non_neighbor_dropped_no_relay"]["emitted_relay_event_id"] is None
    assert rr["non_neighbor_dropped_no_relay"]["stale_remote_effect_drop_total"] == 1
    assert rr["attacker_budget_accepts_3_of_4"]["accepted"] is True
    assert rr["attacker_budget_rejects_4_of_4"]["accepted"] is False
    assert rr["attacker_budget_resets_next_tick"]["accepted"] is True

    # Chunked 257-entity persistent global event (chunk 1 MUST be no-op; wide zone sets local_clipped_only; pulse=0 -> instant)
    for gc in acm["chunked_global_event_cases"]:
        assert oracle.execute_global_event_chunk(**gc["input"]) == gc["expected"], gc["name"]
    ge_by_name = {g["name"]: g for g in acm["chunked_global_event_cases"]}
    assert ge_by_name["persistent_257_chunk0_spawns_zone"]["expected"]["spawned_zones"] == 1
    assert ge_by_name["persistent_257_chunk1_is_noop"]["expected"] == {
        "mode": "persistent_zone", "spawned_zones": 0, "local_clipped_only": False, "hit_entity_ids": [], "noop": True
    }
    assert ge_by_name["wide_persistent_zone_sets_local_clipped_only"]["expected"]["local_clipped_only"] is True
    assert ge_by_name["pulse_interval_zero_treated_as_instant"]["expected"]["mode"] == "instant"
    assert ge_by_name["instant_257_chunk1_hits_entity"]["expected"]["hit_entity_ids"] == [257]
    wz_split = acm["wide_zone_split_replication_case"]
    assert wz_split["local_clipped_only"] is True and wz_split["merge_single_owner_zone_pulse"] is True
    assert wz_split["pulsed_on_parent"] == [100] and wz_split["pulsed_on_child"] == [200]

    # Immediate single-tick claim arbitration ("first processed wins": Step 4 remote before Step 5 local!)
    assert "claim_window_ticks" not in acm
    c_s4 = acm["claim_arbitration_cases"][0]
    assert oracle.simulate_immediate_claim_arbitration(**c_s4["input"]) == c_s4["expected"]
    assert c_s4["expected"]["winner"]["source"] == "remote"
    assert c_s4["expected"]["winner"]["source_arbiter_id"] == 2
    assert c_s4["expected"]["winner"]["claimant_entity_id"] == 20
    assert c_s4["expected"]["despawn_entity_ids"] == [500]
    assert c_s4["expected"]["inventory_sync_authoritative"] is True
    assert [r["won"] for r in c_s4["expected"]["remote_relay_results"]] == [True, False, False]
    assert [r["reject_reason_code"] for r in c_s4["expected"]["remote_relay_results"]] == [0, 259, 259]
    assert [r["reason_code"] for r in c_s4["expected"]["local_rejections"]] == [259, 259]

    c_loc = acm["claim_arbitration_cases"][1]
    assert oracle.simulate_immediate_claim_arbitration(**c_loc["input"]) == c_loc["expected"]
    assert c_loc["expected"]["winner"]["source"] == "local"
    assert c_loc["expected"]["winner"]["client_seq"] == 8
    assert [a["outcome_code"] for a in c_loc["expected"]["local_acks"]] == [0]
    assert [r["reason_code"] for r in c_loc["expected"]["local_rejections"]] == [259, 259]

    c_late = acm["claim_arbitration_cases"][2]
    assert oracle.simulate_immediate_claim_arbitration(**c_late["input"]) == c_late["expected"]
    assert c_late["expected"]["winner"] is None and c_late["expected"]["despawn_entity_ids"] == []
    assert c_late["expected"]["remote_relay_results"][0]["reject_reason_code"] == 259
    assert c_late["expected"]["local_rejections"][0]["reason_code"] == 259

    c_inel = acm["claim_arbitration_cases"][3]
    assert oracle.simulate_immediate_claim_arbitration(**c_inel["input"]) == c_inel["expected"]
    assert c_inel["expected"]["local_rejections"][0]["reason_code"] == 262
    assert c_inel["expected"]["winner"]["claimant_entity_id"] == 2
    assert c_inel["expected"]["local_acks"][0]["outcome_code"] == 0

    # Phase 5.10: remote claim issued at tick 100 and processed at tick 101 is admitted & wins!
    c_xt = acm["claim_arbitration_cases"][4]
    assert oracle.simulate_immediate_claim_arbitration(**c_xt["input"]) == c_xt["expected"]
    assert c_xt["expected"]["winner"]["source"] == "remote"
    assert c_xt["expected"]["winner"]["claimant_entity_id"] == 20
    assert c_xt["expected"]["despawn_entity_ids"] == [800]

    # Phase 5.11 (Astra P1-11): Remote claim enforces exact [0, 60) ledger window (tick 40 expired, 101/116 future rejected, 41 wins!)
    c_win = acm["claim_arbitration_cases"][5]
    assert oracle.simulate_immediate_claim_arbitration(**c_win["input"]) == c_win["expected"]
    assert c_win["expected"]["winner"]["claimant_entity_id"] == 24
    assert len(c_win["expected"]["remote_relay_results"]) == 1

    # Recovery inbox pagination (101 entries -> 100 + 1; survives claiming page-1 last entry & mandatory now_unix_s!)
    try:
        oracle.paginate_recovery_inbox([])  # type: ignore[call-arg]
        raise AssertionError("paginate_recovery_inbox must require now_unix_s")
    except TypeError:
        pass
    ip = acm["recovery_inbox_pagination_case"]
    assert ip["total_input_entries"] == 101
    assert ip["page_1_count"] == 100 and ip["page_1_next_cursor"] is not None
    assert ip["page_1_total_unclaimed"] == 101
    assert ip["page_1_first_instance_id"] is None and ip["page_1_second_instance_id"] == 90002
    assert ip["page_2_count"] == 1 and ip["page_2_next_cursor"] is None
    assert ip["page_2_total_unclaimed"] == 100
    assert ip["page_2_entry"]["entry_id"] == "55555555-0000-4000-8000-000000000101"

    # All 4 ARPG entity extension exact worst-case byte size proofs <= 4096
    sz = acm["arpg_entity_ext_byte_size_proof"]
    assert sz["raw_payload_max_bytes"] == 3783
    assert sz["total_versioned_max_bytes"] == 3785
    assert sz["total_versioned_max_bytes"] <= sz["container_cap_bytes"]
    ext_proofs = acm["entity_ext_byte_size_proofs"]
    assert set(ext_proofs.keys()) == {"ArpgEntityExt", "ArpgNpcExt", "ArpgWorldLootExt", "ArpgInteractableExt"}
    assert ext_proofs["ArpgNpcExt"]["total_versioned_max_bytes"] == 3822
    assert ext_proofs["ArpgWorldLootExt"]["total_versioned_max_bytes"] == 2129
    assert ext_proofs["ArpgInteractableExt"]["total_versioned_max_bytes"] == 21
    for ep in ext_proofs.values():
        assert ep["total_versioned_max_bytes"] <= 4096

    # Verify oracle.verify_all rejects unexpected stray vector files on disk!
    with tempfile.TemporaryDirectory() as td:
        tdir = pathlib.Path(td)
        orig_dir = oracle.VECTORS_DIR
        try:
            oracle.VECTORS_DIR = tdir
            oracle.generate_all()
            assert oracle.verify_all() == 0
            (tdir / "stray_vector.json").write_text("{}\n", encoding="utf-8")
            assert oracle.verify_all() == 1, "verify_all failed to reject unexpected stray vector file"
        finally:
            oracle.VECTORS_DIR = orig_dir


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
            "  UnbAlias:\n"
            "    kind: newtype\n"
            "    inner: bytes\n"
            "  CycleA:\n"
            "    kind: record\n"
            "    fields:\n"
            "      - { name: b, type: 'vec<CycleB>', max_len: 4 }\n"
            "  CycleB:\n"
            "    kind: record\n"
            "    fields:\n"
            "      - { name: a, type: 'option<CycleA>' }\n"
            "  BadRec:\n"
            "    kind: record\n"
            "    fields:\n"
            "      - { name: hp, type: i64 }\n"
            "      - { name: buf, type: bytes, max_len: -1 }\n"
            "      - { name: cap, type: u16, default: 70000 }\n"
            "      - { name: bad_attr, type: bytes, max_len: 16, max_lenght: 16 }\n"
            "      - { name: unb_vec, type: 'vec<string>', max_len: 8 }\n"
            "      - { name: unb_arr, type: 'array<bytes, 2>' }\n"
            "  BadConsts:\n"
            "    kind: const_group\n"
            "    type: u16\n"
            "    values:\n"
            "      - { name: TOO_BIG, value: 1000000 }\n",
            encoding="utf-8",
        )
        (eng / "yaml11.yaml").write_text(
            "schema_version: 1\n"
            "namespace: engine.y11\n"
            "types:\n"
            "  Y11Rec:\n"
            "    kind: record\n"
            "    fields:\n"
            "      - { name: flag, type: bool, default: yes }\n",
            encoding="utf-8",
        )
        errs: list[str] = []
        spec_check.validate_schema_dir(root, errs, root=root, check_size_budgets=False)
        joined = "\n".join(errs)
        assert "BOUND-01" in joined, f"missed engine hp leak: {errs}"
        assert "unbounded variable-length" in joined, f"missed unbounded newtype: {errs}"
        assert "Cyclic schema type definition" in joined, f"missed cycle detection: {errs}"
        assert "YAML 1.1" in joined, f"missed YAML 1.1 boolean 'yes': {errs}"
        assert "positive integer" in joined, f"missed max_len <= 0: {errs}"
        assert "default '70000' out of range" in joined, f"missed u16 default overflow: {errs}"
        assert "max_lenght" in joined and "unknown attribute" in joined, f"missed misspelled YAML attr: {errs}"
        assert "invalid type expression 'vec<string>'" in joined, f"missed unbounded vec<string>: {errs}"
        assert "invalid type expression 'array<bytes, 2>'" in joined, f"missed unbounded array<bytes, 2>: {errs}"
        assert "BadConsts.TOO_BIG" in joined, f"missed u16 const overflow: {errs}"

    # 1b. Canonical constants & defaults lock (catches Astra's 3 bypasses: RUDP_ACK_ONLY=99, NET_COORD_SCALE=17, external_inbox_capacity=1!)
    real_errs: list[str] = []
    idx, arpg_ver = spec_check.check_schemas(real_errs)
    assert not real_errs, real_errs
    assert arpg_ver == 7

    # 1d. Pass 5.5a CI false-negative injection suite (all 6 rules!)
    # FN-1: Snapshot ledger_buckets.max_len < 80 rejected
    import copy as _fn_copy
    snap_idx = _fn_copy.deepcopy(idx)
    snap_idx.record_fields["SplitSnapshot"]["ledger_buckets"]["max_len"] = 79
    snap_errs: list[str] = []
    spec_check.validate_split_fence_and_snapshot_caps(snap_idx, snap_errs)
    assert any("SplitSnapshot.ledger_buckets.max_len" in e for e in snap_errs), snap_errs

    # FN-2: generic cutover_tick - k fence drift rejected in BOTH split.md (-3) and merge.md (-2)
    with tempfile.TemporaryDirectory() as td:
        root = pathlib.Path(td)
        sp_dir = root / "spec" / "protocols"
        sp_dir.mkdir(parents=True)
        (sp_dir / "split.md").write_text("fence on `cutover_tick - 3`\n", encoding="utf-8")
        (sp_dir / "merge.md").write_text("fence on `cutover_tick - 2`\n", encoding="utf-8")
        sf_errs: list[str] = []
        spec_check.validate_split_fence_and_snapshot_caps(idx, sf_errs, root=root)
        assert any("split.md" in e and "cutover_tick - 3" in e for e in sf_errs), sf_errs
        assert any("merge.md" in e and "cutover_tick - 2" in e for e in sf_errs), sf_errs

    # FN-3: strict SemVer, u16 wire_protocol_version, and required u16 game_schema_versions on spec/VERSION
    ver_errs: list[str] = []
    spec_check.validate_version_manifest(
        {"spec_version": "v0.1-bad", "wire_protocol_version": 65536, "schema_grammar_version": 1},
        ver_errs,
    )
    assert any("not valid SemVer" in e for e in ver_errs), ver_errs
    assert any("wire_protocol_version" in e and "65535" in e for e in ver_errs), ver_errs
    assert any("game_schema_versions must be a non-empty mapping" in e for e in ver_errs), ver_errs

    gver_errs: list[str] = []
    spec_check.validate_version_manifest(
        {"spec_version": "0.1.0-alpha.7", "wire_protocol_version": 7, "schema_grammar_version": 1, "game_schema_versions": {"arpg": 65536}},
        gver_errs,
    )
    assert any("game_schema_versions.arpg" in e and "65535" in e for e in gver_errs), gver_errs

    # FN-4: missing scenarios_a_to_t.json fails + timeout_ms < 1000 fails
    miss_errs: list[str] = []
    spec_check.check_extra_artifacts(idx, miss_errs, expected_arpg_schema_version=7, scenarios_path=pathlib.Path("/tmp/nonexistent_scenarios_xyz.json"))
    assert any("missing" in e for e in miss_errs), miss_errs
    low_to_errs: list[str] = []
    spec_check.validate_scenarios_text(
        "scenarios.json",
        json.dumps({"scenarios": [{"id": "A", "name": "s", "profile": "mesh", "requires_game": "boids-benchmark", "setup": "ok setup", "timeout_ms": 500, "assertions": ["valid assertion text"]}]}),
        idx,
        low_to_errs,
    )
    assert any(">= 1000" in e for e in low_to_errs), low_to_errs

    # FN-5: RudpLimits / LeaseAndCutoverLimits drift (RUDP window, lease >= reassign lease, prose drift)
    pl_idx = _fn_copy.deepcopy(idx)
    for entry in pl_idx.types["RudpLimits"]["values"]:
        if entry["name"] == "RUDP_RELIABLE_WINDOW":
            entry["value"] = 16
    for entry in pl_idx.types["LeaseAndCutoverLimits"]["values"]:
        if entry["name"] == "ARBITER_LEASE_DURATION_MS":
            entry["value"] = 12000
    pl_errs: list[str] = []
    spec_check.validate_critical_constants_cross_check(pl_idx, pl_errs)
    assert any("RUDP_RELIABLE_WINDOW" in e for e in pl_errs), pl_errs
    assert any("ARBITER_LEASE_DURATION_MS" in e and "strictly <" in e for e in pl_errs), pl_errs

    # FN-5b: Pass 5.7a structural CI guards (MeshAuthHeader.dest_id removal, PREPARE_SHADOW_TTL_TICKS=60, SplitSnapshot.event_dedupe_entries shrink)
    mh_idx = _fn_copy.deepcopy(idx)
    del mh_idx.record_fields["MeshAuthHeader"]["dest_id"]
    mh_errs: list[str] = []
    spec_check.validate_critical_constants_cross_check(mh_idx, mh_errs)
    assert any("MeshAuthHeader missing required field 'dest_id'" in e for e in mh_errs), mh_errs

    pttl_idx = _fn_copy.deepcopy(idx)
    for entry in pttl_idx.types["LeaseAndCutoverLimits"]["values"]:
        if entry["name"] == "PREPARE_SHADOW_TTL_TICKS":
            entry["value"] = 60
    pttl_errs: list[str] = []
    spec_check.validate_critical_constants_cross_check(pttl_idx, pttl_errs)
    assert any("PREPARE_SHADOW_TTL_TICKS" in e and "Shadow TTL violation" in e for e in pttl_errs), pttl_errs

    ed_idx = _fn_copy.deepcopy(idx)
    ed_idx.record_fields["SplitSnapshot"]["event_dedupe_entries"]["max_len"] = 1024
    ed_errs: list[str] = []
    spec_check.validate_split_fence_and_snapshot_caps(ed_idx, ed_errs)
    assert any("SplitSnapshot.event_dedupe_entries.max_len" in e for e in ed_errs), ed_errs

    # FN-5c: Generic prose-vs-YAML constant drift verifier catches SPLIT_CUTOVER_TIMEOUT_TICKS=60 & ARBITER_LEASE_DURATION_MS=15000!
    with tempfile.TemporaryDirectory() as td:
        proot = pathlib.Path(td)
        (proot / "spec" / "protocols").mkdir(parents=True)
        (proot / "spec" / "protocols" / "fake.md").write_text(
            "Timeout is `SPLIT_CUTOVER_TIMEOUT_TICKS = 60` and lease is `ARBITER_LEASE_DURATION_MS = 15000`.\n",
            encoding="utf-8",
        )
        pc_errs: list[str] = []
        spec_check.validate_prose_constants_against_yaml(idx, pc_errs, root=proot)
        assert any("SPLIT_CUTOVER_TIMEOUT_TICKS" in e and "60" in e for e in pc_errs), pc_errs
        assert any("ARBITER_LEASE_DURATION_MS" in e and "15000" in e for e in pc_errs), pc_errs

    # FN-5b: KiDi table row mismatch & prose max_len mismatch rejected
    with tempfile.TemporaryDirectory() as td:
        froot = pathlib.Path(td)
        (froot / "spec" / "engine" / "spatial-arbiter").mkdir(parents=True)
        (froot / "conformance" / "vectors").mkdir(parents=True)
        (froot / "spec" / "protocols").mkdir(parents=True)
        (froot / "spec" / "engine" / "spatial-arbiter" / "kinematic-dilation.md").write_text(
            "| `300` | `4294967296` | ok |\n"
            "| `301` | `123` | bad |\n"
            "| `400` | `4224845382` | ok |\n"
            "| `650` | `3435973837` | ok |\n"
            "| `850` | `2173779367` | ok |\n",
            encoding="utf-8",
        )
        (froot / "conformance" / "vectors" / "dilation_curve.json").write_text(
            (VECTORS_DIR / "dilation_curve.json").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        (froot / "spec" / "protocols" / "entity-handoff.md").write_text(
            "attached_zones (`max_len: 99`)\n",
            encoding="utf-8",
        )
        k_errs: list[str] = []
        spec_check.validate_critical_constants_cross_check(idx, k_errs, root=froot)
        assert any("KiDi table for count=301" in e for e in k_errs), k_errs
        assert any("missing canonical `max_len: 8`" in e for e in k_errs), k_errs

    # FN-6: sample_abilities.json game_schema_version mismatch against spec/VERSION (v6 != v7)
    gsv_errs: list[str] = []
    spec_check.validate_sample_abilities_text(
        "sample_abilities.json",
        json.dumps({"game_schema_version": 6, "abilities": [{"ability_id": 1, "geometry": {"type": "Circle"}, "falloff_curve": "None"}], "status_effects": [{"effect_id": 1}]}),
        {"T0CombatCritical"},
        gsv_errs,
        expected_game_schema_version=7,
    )
    assert any("game_schema_version 6 != spec/VERSION ARPG game_schema_version 7" in e for e in gsv_errs), gsv_errs

    # FN-7: ArpgEntityExt byte size doc mismatch, stale ArpgMetaRequest/Intent/HardEvent counts, stale 11-step ref
    with tempfile.TemporaryDirectory() as td:
        droot = pathlib.Path(td)
        (droot / "spec" / "schemas" / "templates" / "arpg").mkdir(parents=True)
        (droot / "spec" / "templates" / "arpg" / "rules").mkdir(parents=True)
        (droot / "spec" / "templates" / "arpg" / "meta").mkdir(parents=True)
        (droot / "spec" / "schemas" / "templates" / "arpg" / "stats.yaml").write_text("doc: 1234 bytes\n", encoding="utf-8")
        (droot / "spec" / "templates" / "arpg" / "rules" / "attributes-and-stats.md").write_text("size is `3928` bytes\n", encoding="utf-8")
        (droot / "spec" / "templates" / "arpg" / "meta" / "character-and-progression.md").write_text("from the 37 in-world\n", encoding="utf-8")
        (droot / "spec" / "templates" / "arpg" / "rules" / "global-events.md").write_text("uses the 11-step pipeline\n", encoding="utf-8")
        (droot / "spec" / "MIGRATION_LEDGER.md").write_text(
            "45 ARPG intents (`0x0110`–`0x0391`); 9 `ArpgHardEvent` variants; 39 ARPG `ArpgMetaRequest` & 26 `ArpgMetaResponse`\n",
            encoding="utf-8",
        )
        ad_errs: list[str] = []
        spec_check.validate_arpg_doc_consistency(idx, ad_errs, root=droot)
        assert any("stats.yaml" in e and "3785 bytes" in e for e in ad_errs), ad_errs
        assert any("stale ArpgEntityExt size '3928'" in e for e in ad_errs), ad_errs
        assert any("ArpgMetaRequest count 37 != schema count 40" in e for e in ad_errs), ad_errs
        assert any("stale '11-step'" in e for e in ad_errs), ad_errs
        assert any("ARPG intent count/max" in e and "48 (0x03A1)" in e for e in ad_errs), ad_errs
        assert any("ArpgHardEvent count 9 != schema count 10" in e for e in ad_errs), ad_errs
        assert any("ArpgMetaRequest/Response count" in e and "40/27" in e for e in ad_errs), ad_errs

    # FN-8: Critical enum discriminant renumbering, WORLD_LOOT_ARCHETYPE_ID == 0, CombatContext.damage_breakdown, ArpgRelayPayload, ArpgRejectReason
    for mut_fn, expect_sub in (
        (
            lambda x: next(v for v in x.types["RejectReason"]["variants"] if v["name"] == "TopologyChanged").__setitem__("id", 99),
            "RejectReason::TopologyChanged",
        ),
        (
            lambda x: next(v for v in x.types["ArpgMetaErrorCode"]["variants"] if v["name"] == "InventoryFull").__setitem__("id", 99),
            "ArpgMetaErrorCode::InventoryFull",
        ),
        (
            lambda x: next(v for v in x.types["ArpgArchetypeConstants"]["values"] if v["name"] == "WORLD_LOOT_ARCHETYPE_ID").__setitem__("value", 0),
            "WORLD_LOOT_ARCHETYPE_ID",
        ),
        (
            lambda x: x.record_fields["CombatContext"].pop("damage_breakdown"),
            "CombatContext missing required field 'damage_breakdown'",
        ),
        (
            lambda x: x.record_fields["CombatContext"].pop("attacker_arbiter_id"),
            "CombatContext missing required field 'attacker_arbiter_id'",
        ),
        (
            lambda x: x.record_fields["ParticipantContribution"].pop("healing_done"),
            "ParticipantContribution missing required field 'healing_done'",
        ),
        (
            lambda x: x.enum_variants["ArpgMetaCommand"]["UpdateBaseStats"].__setitem__("cast_seq", {"name": "cast_seq", "type": "u64"}),
            "UpdateBaseStats MUST NOT contain Arbiter-owned 'cast_seq'",
        ),
        (
            lambda x: x.enum_variants["ArpgRelayPayload"].pop("LeechHeal"),
            "ArpgRelayPayload missing required variants",
        ),
        (
            lambda x: next(v for v in x.types["ArpgRejectReason"]["values"] if v["name"] == "CONFLICT").__setitem__("value", 3),
            "0x0100..=0xFFFF",
        ),
    ):
        cloned = _fn_copy.deepcopy(idx)
        mut_fn(cloned)
        e_errs: list[str] = []
        spec_check.validate_critical_enum_ids_and_arpg_constants(cloned, e_errs)
        assert any(expect_sub in e for e in e_errs), f"missed {expect_sub}: {e_errs}"

    def _mutate_idx_check(fn, expected_substr: str) -> None:
        import copy
        cloned = copy.deepcopy(idx)
        fn(cloned)
        c_errs: list[str] = []
        spec_check._check_canonical_constants_and_defaults(cloned, c_errs)
        assert any(expected_substr in e for e in c_errs), f"missed {expected_substr}: {c_errs}"

    _mutate_idx_check(
        lambda x: x.types["WireMessageType"]["values"][0].__setitem__("value", 99),
        "WireMessageType::RUDP_ACK_ONLY",
    )
    _mutate_idx_check(
        lambda x: x.types["WireQuantization"]["values"][0].__setitem__("value", 17),
        "WireQuantization::NET_COORD_SCALE",
    )
    _mutate_idx_check(
        lambda x: next(f for f in x.types["BootConfig"]["fields"] if f["name"] == "external_inbox_capacity").__setitem__("default", 1),
        "BootConfig.external_inbox_capacity",
    )
    _mutate_idx_check(
        lambda x: x.record_fields["DilationConfig"]["curve_exponent"].__setitem__("default", 4),
        "curve_exponent",
    )
    _mutate_idx_check(
        lambda x: x.types["EngineIntentId"]["values"][0].__setitem__("value", 300),
        "EngineIntentId::MOVEMENT",
    )
    _mutate_idx_check(
        lambda x: x.types["ArpgIntentId"]["values"][0].__setitem__("value", 10),
        "ArpgIntentId::ABILITY_CAST_TARGETED",
    )

    # 1c. UDP MTU budget overflow check
    import copy as _copy
    mtu_idx = _copy.deepcopy(idx)
    next(v for v in mtu_idx.types["EngineAction"]["variants"] if v["name"] == "GameIntent")["fields"][1]["max_len"] = 70000
    mtu_errs: list[str] = []
    spec_check._check_wire_size_budgets(mtu_idx, mtu_errs)
    assert any("ActionProposal" in e and "UDP" in e for e in mtu_errs), f"missed UDP MTU overflow: {mtu_errs}"

    # 2. Proto: float/double, ARPG leak, duplicate & reserved/oneof field numbers, unknown type, unclosed brace!
    proto_errs: list[str] = []
    spec_check.validate_proto_text(
        "test.proto",
        "message M {\n"
        "  double x = 1;\n"
        "  int64 hp = 2;\n"
        "  int32 dup = 2;\n"
        "  oneof u { int32 conflict = 2; MissingT bad = 19000; }\n"
        "  int32 unclosed = 4;\n",
        proto_errs,
    )
    assert any("DET-01" in e for e in proto_errs)
    assert any("BOUND-01" in e for e in proto_errs)
    assert any("duplicate Protobuf field number 2" in e for e in proto_errs), proto_errs
    assert any("19000" in e for e in proto_errs), proto_errs
    assert any("MissingT" in e for e in proto_errs), proto_errs
    assert any("unclosed Protobuf braces" in e for e in proto_errs), proto_errs

    # 3. SQL: INT2/SMALLINT on u16, tautological OR CHECK, duplicate table, unknown type, missing FK, FLOAT, trailing comma
    sql_errs: list[str] = []
    spec_check.validate_sql_text(
        "test.sql",
        "CREATE TABLE t (durability INT2 CHECK (durability <= 65535), dmg DOUBLE PRECISION, badcol FOOBAR, );\n"
        "CREATE TABLE t (x INTEGER);\n"
        "CREATE TABLE t2 (durability INTEGER CHECK (durability >= 0 OR durability <= 65535), p UUID REFERENCES nonexistent(id));\n"
        "NOT VALID SQL GARBAGE;\n",
        sql_errs,
    )
    assert any("durability" in e and "SMALLINT/INT2" in e for e in sql_errs), sql_errs
    assert any("impossible CHECK upper bound" in e for e in sql_errs), sql_errs
    assert any("conjunctive CHECK (durability >= 0 AND durability <= 65535)" in e for e in sql_errs), sql_errs
    assert any("duplicate CREATE TABLE 't'" in e for e in sql_errs), sql_errs
    assert any("FOOBAR" in e for e in sql_errs), sql_errs
    assert any("REFERENCES unknown table 'nonexistent'" in e for e in sql_errs), sql_errs
    assert any("invalid PostgreSQL DDL statement" in e for e in sql_errs), sql_errs
    assert any("DET-01" in e for e in sql_errs)
    assert any("trailing comma" in e for e in sql_errs)

    # 3b. ARPG SQL parity contracts: dropping instance_id, NOT NULL loot.drops, TEXT affix_id, missing idempotency_keys PK, missing expires_at_tick, missing social.instance_transfers, INTEGER base_item_id, missing instance_id > 0 check
    arpg_sql_errs: list[str] = []
    spec_check.validate_arpg_sql_contracts(
        "meta_services.sql",
        "CREATE TABLE inventory.item_affixes (instance_id BIGINT, affix_id TEXT NOT NULL);\n"
        "CREATE TABLE inventory.item_instances (instance_id BIGINT, base_item_id INTEGER NOT NULL);\n"
        "CREATE TABLE loot.drops (drop_id UUID, instance_id BIGINT NOT NULL, base_item_id INTEGER NOT NULL, monster_type_id INTEGER NOT NULL);\n"
        "CREATE TABLE transactions.idempotency_keys (event_id UUID NOT NULL, consumer_group TEXT NOT NULL);\n"
        "CREATE TABLE transactions.recovery_inbox (entry_id UUID, instance_id BIGINT CHECK (instance_id IS NULL OR instance_id >= 0));\n"
        "CREATE TABLE transactions.pending (tx_id UUID);\n"
        "CREATE TABLE currency.auction_listings (listing_id UUID);\n",
        arpg_sql_errs,
    )
    assert any("inventory.item_affixes.affix_id must be INTEGER" in e for e in arpg_sql_errs), arpg_sql_errs
    assert any("loot.drops.instance_id must be nullable BIGINT" in e for e in arpg_sql_errs), arpg_sql_errs
    assert any("transactions.recovery_inbox.instance_id must enforce CHECK" in e for e in arpg_sql_errs), arpg_sql_errs
    assert any("transactions.pending.instance_id" in e for e in arpg_sql_errs), arpg_sql_errs
    assert any("transactions.pending.expires_at_tick" in e for e in arpg_sql_errs), arpg_sql_errs
    assert any("transactions.idempotency_keys must exist and declare a PRIMARY KEY" in e for e in arpg_sql_errs), arpg_sql_errs
    assert any("social.instance_transfers" in e for e in arpg_sql_errs), arpg_sql_errs
    assert any("inventory.item_instances.base_item_id must be BIGINT" in e for e in arpg_sql_errs), arpg_sql_errs
    assert any("loot.drops.base_item_id must be BIGINT" in e for e in arpg_sql_errs), arpg_sql_errs
    assert any("loot.drops.monster_type_id must be BIGINT" in e for e in arpg_sql_errs), arpg_sql_errs
    assert any("currency.auction_listings.instance_id" in e for e in arpg_sql_errs), arpg_sql_errs

    # 3c. Real meta_services.sql mutant deleting PRIMARY KEY from transactions.idempotency_keys MUST fail!
    real_sql = (REPO_ROOT / "spec" / "schemas" / "templates" / "arpg" / "sql" / "meta_services.sql").read_text(encoding="utf-8")
    mut_sql = real_sql.replace("PRIMARY KEY (event_id, consumer_group)", "-- PRIMARY KEY REMOVED")
    assert mut_sql != real_sql
    pk_errs: list[str] = []
    spec_check.validate_arpg_sql_contracts("meta_services.sql", mut_sql, pk_errs)
    assert any("transactions.idempotency_keys must exist and declare a PRIMARY KEY" in e for e in pk_errs), pk_errs

    # 3d. Pass 5.8b real meta_services.sql negative mutants:
    mut_bal = real_sql.replace("CONSTRAINT positive_balance CHECK (balance >= 0)", "-- REMOVED")
    assert mut_bal != real_sql
    bal_errs: list[str] = []
    spec_check.validate_arpg_sql_contracts("meta_services.sql", mut_bal, bal_errs)
    assert any("positive_balance" in e for e in bal_errs), bal_errs

    mut_ri = real_sql.replace(
        "item_id         BIGINT NOT NULL CHECK (item_id >= 0 AND item_id <= 4294967295),",
        "item_id         INTEGER NOT NULL,",
    )
    assert mut_ri != real_sql
    ri_errs: list[str] = []
    spec_check.validate_arpg_sql_contracts("meta_services.sql", mut_ri, ri_errs)
    assert any("transactions.recovery_inbox.item_id must be BIGINT" in e for e in ri_errs), ri_errs

    mut_fence = real_sql.replace("PRIMARY KEY (stack_id, cell_id, fenced_epoch)", "-- REMOVED")
    assert mut_fence != real_sql
    fn_errs: list[str] = []
    spec_check.validate_arpg_sql_contracts("meta_services.sql", mut_fence, fn_errs)
    assert any("meta.ownership_epoch_fences" in e for e in fn_errs), fn_errs

    mut_qty = real_sql.replace(
        "quantity                   BIGINT NOT NULL DEFAULT 1 CHECK (quantity >= 0 AND quantity <= 4294967295),",
        "quantity                   INTEGER NOT NULL DEFAULT 1,",
    )
    assert mut_qty != real_sql
    qty_errs: list[str] = []
    spec_check.validate_arpg_sql_contracts("meta_services.sql", mut_qty, qty_errs)
    assert any("loot.drops.quantity must be BIGINT" in e for e in qty_errs), qty_errs

    # 4. sample_abilities.json: float, NaN, duplicate ability_id, invalid DamageType, zero-speed projectile, undefined refs
    json_errs: list[str] = []
    spec_check.validate_sample_abilities_text(
        "sample.json",
        '{"abilities": [{"ability_id": 1, "radius": 1.5}]}',
        {"T0CombatCritical"},
        json_errs,
    )
    assert any("DET-01" in e for e in json_errs)

    nan_errs: list[str] = []
    spec_check.validate_sample_abilities_text(
        "sample.json",
        '{"abilities": [{"ability_id": NaN}]}',
        {"T0CombatCritical"},
        nan_errs,
    )
    assert any("non-finite JSON constant" in e for e in nan_errs), nan_errs

    tf_tdef = idx.types["TargetFilterTag"]
    valid_tf = {e["name"]: e["value"] for e in tf_tdef["values"]}
    ref_errs: list[str] = []
    spec_check.validate_sample_abilities_text(
        "sample.json",
        json.dumps({
            "target_filter_registry": {"ALL": 0, "BOGUS": 99},
            "abilities": [{
                "ability_id": 1001,
                "targeting_mode": "DirectionalProjectile",
                "projectile_speed_q32_32": 0,
                "fuse_ticks": 0,
                "damage_type": "BogusElement",
                "geometry": {"type": "Circle"},
                "status_effect_id": 999,
                "cascade_ability_id": 8888,
                "reactive_cascades": [{"cascade_ability_id": 9999}],
                "target_filters": ["UnknownTag", 99, {"kind": "EntityTag", "value": "Structure"}, 6, "STRUCTURE"],
            }, {
                "ability_id": 1001,
                "geometry": {"type": "Circle"},
            }],
            "status_effects": [{"effect_id": 1}],
            "npc_archetypes": [{
                "archetype_id": 0,
                "npc_tier": "T0CombatCritical",
                "base_attributes": {"vigor": 1},
                "max_hp": -1,
                "move_speed_q32_32": -5,
                "aggro_radius_q32_32": 0,
                "leash_radius_q32_32": 0,
                "ability_ids": [99999],
                "orphan_ttl_ticks": 0,
            }],
        }),
        {"T0CombatCritical"},
        ref_errs,
        valid_targeting_modes={"DirectionalProjectile"},
        valid_damage_types={"Fire", "Slashing"},
        valid_target_filter_tags=valid_tf,
    )
    assert any("duplicate ability_id 1001" in e for e in ref_errs), ref_errs
    assert any("unknown damage_type 'BogusElement'" in e for e in ref_errs), ref_errs
    assert any("positive projectile_speed_q32_32" in e for e in ref_errs), ref_errs
    assert any("undefined status_effect_id 999" in e for e in ref_errs), ref_errs
    assert any("undefined cascade_ability_id 8888" in e for e in ref_errs), ref_errs
    assert any("undefined cascade_ability_id 9999" in e for e in ref_errs), ref_errs
    assert any("target_filter_registry" in e for e in ref_errs), ref_errs
    assert any("UnknownTag" in e for e in ref_errs), ref_errs
    assert any("ID 99" in e for e in ref_errs), ref_errs
    assert any("must be a canonical TargetFilterTag u16 ID or enum name" in e for e in ref_errs), ref_errs
    assert not any("target_filters ID 6 " in e or "target_filters name 'STRUCTURE'" in e for e in ref_errs), ref_errs
    assert any("archetype_id 0" in e for e in ref_errs), ref_errs
    assert any("base_attributes" in e for e in ref_errs), ref_errs
    assert any("max_hp must be a positive integer" in e for e in ref_errs), ref_errs
    assert any("undefined ability_id 99999" in e for e in ref_errs), ref_errs

    # 4b. Astra's 6 ARPG sample injections: 17 filters, HOLY+3, pierce=65536, unknown/missing falloff, fuse_ticks=4294967296, bool damage_type_id
    astra6_errs: list[str] = []
    dmg_pairs = {v["name"]: v["id"] for v in idx.types["DamageType"]["variants"]}
    spec_check.validate_sample_abilities_text(
        "astra6.json",
        json.dumps({
            "game_schema_version": 5,
            "abilities": [
                {
                    "ability_id": 1,
                    "geometry": {"type": "Circle"},
                    "damage_type": "HOLY",
                    "damage_type_id": 3,
                    "pierce": 65536,
                    "fuse_ticks": 4294967296,
                    "falloff_curve": "BogusCurve",
                    "target_filters": [0] * 17,
                },
                {
                    "ability_id": 2,
                    "geometry": {"type": "Circle"},
                    "damage_type": "FIRE",
                    "damage_type_id": True,
                },
            ],
            "status_effects": [{"effect_id": 1}],
        }),
        {"T0CombatCritical"},
        astra6_errs,
        valid_damage_types=set(dmg_pairs.keys()),
        valid_damage_type_ids=set(dmg_pairs.values()),
        expected_game_schema_version=5,
        valid_target_filter_tags=valid_tf,
        valid_damage_type_pairs=dmg_pairs,
        valid_falloff_curves={"Linear", "InverseSquare", "Step", "None"},
    )
    assert any("target_filters length 17 exceeds max_len 16" in e for e in astra6_errs), astra6_errs
    assert any("damage_type 'HOLY' pairs with damage_type_id 3 != canonical 7" in e for e in astra6_errs), astra6_errs
    assert any("pierce 65536 must be u16 integer" in e for e in astra6_errs), astra6_errs
    assert any("unknown falloff_curve 'BogusCurve'" in e for e in astra6_errs), astra6_errs
    assert any("fuse_ticks 4294967296 must be u32 integer" in e for e in astra6_errs), astra6_errs
    assert any("damage_type_id True must be a strict integer" in e for e in astra6_errs), astra6_errs
    assert any("missing required 'falloff_curve'" in e for e in astra6_errs), astra6_errs

    # 5. Prose <-> Schema symbol drift: unknown variant, unknown type, unknown dot/brace fields!
    sym_errs: list[str] = []
    spec_check.validate_prose_symbols(
        "spec/engine/fake.md",
        [
            "Use `ControllerCommand::FakeVariant`, `NonexistentType::Bogus`, `EntityCore.hp`, and `UnknownRec.field` here.",
            "Bad inline `ControllerCommand::AbortPendingHandoffs { crashed_arbiter_id, fake_epoch }` and `LfgReadyCheckPrompt { match_id }`.",
        ],
        idx,
        sym_errs,
    )
    assert any("FakeVariant" in e for e in sym_errs), sym_errs
    assert any("NonexistentType::Bogus" in e for e in sym_errs), sym_errs
    assert any("EntityCore.hp" in e for e in sym_errs), sym_errs
    assert any("UnknownRec.field" in e for e in sym_errs), sym_errs
    assert any("AbortPendingHandoffs.fake_epoch" in e for e in sym_errs), sym_errs
    assert any("LfgReadyCheckPrompt.match_id" in e for e in sym_errs), sym_errs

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

    # 7. scenarios_a_to_t.json: retired tier, invalid profile, vacuous assertion, unknown variant/type
    scen_errs: list[str] = []
    spec_check.validate_scenarios_text(
        "scenarios.json",
        json.dumps({"scenarios": [
            {"id": "A", "name": "s", "profile": "bad-prof", "requires_game": "arpg", "setup": "Tier0Passive with ControllerCommand::Bogus and FakeType::X", "assertions": ["ok"]},
            {"id": "B", "setup": "x", "assertions": []},
        ]}),
        idx,
        scen_errs,
    )
    assert any("canonical A..T" in e for e in scen_errs), scen_errs
    assert any("invalid profile 'bad-prof'" in e for e in scen_errs), scen_errs
    assert any("vacuous assertion" in e for e in scen_errs), scen_errs
    assert any("retired NPC tier" in e for e in scen_errs), scen_errs
    assert any("ControllerCommand::Bogus" in e for e in scen_errs), scen_errs
    assert any("FakeType::X" in e for e in scen_errs), scen_errs
    assert any("at least one non-empty assertion" in e for e in scen_errs), scen_errs
    assert any("integer 'timeout_ms' >= 1000" in e for e in scen_errs), scen_errs

    # 8. Pass 5.8a: Scenario I/R timeout floor, interface.md 14-callback completeness, and WIRE_LAYOUT_DIGESTS.json drift mutants!
    ir_errs: list[str] = []
    spec_check.validate_scenarios_text(
        "scenarios_ir.json",
        json.dumps({"scenarios": [
            {"id": c, "name": "s", "profile": "mesh", "requires_game": "boids-benchmark", "setup": "ok setup",
             "timeout_ms": (11999 if c == "I" else (6999 if c == "R" else 5000)),
             "assertions": ["valid assertion text"]}
            for c in [chr(x) for x in range(ord("A"), ord("T") + 1)]
        ]}),
        idx,
        ir_errs,
    )
    assert any("Scenario I timeout_ms (11999)" in e for e in ir_errs), ir_errs
    assert any("Scenario R timeout_ms (6999)" in e for e in ir_errs), ir_errs

    with tempfile.TemporaryDirectory() as td:
        croot = pathlib.Path(td)
        (croot / "spec" / "engine" / "game-plugin").mkdir(parents=True)
        (croot / "spec" / "decisions").mkdir(parents=True)
        (croot / "spec" / "engine" / "game-plugin" / "interface.md").write_text(
            "## 2. Canonical Callback Table\n"
            + "".join(f"| `{cb}()` | ctx | Pure | desc |\n" for cb in spec_check.CANONICAL_PLUGIN_CALLBACKS[:-1]),
            encoding="utf-8",
        )
        (croot / "spec" / "decisions" / "0003-engine-game-boundary.md").write_text(
            "4. **Language-neutral 11-callback seam:**\n",
            encoding="utf-8",
        )
        cb_errs: list[str] = []
        spec_check.validate_plugin_interface_callbacks(cb_errs, root=croot)
        assert any("has 15 entries" in e for e in cb_errs), cb_errs
        assert any("stale 11-callback reference" in e for e in cb_errs), cb_errs

    with tempfile.TemporaryDirectory() as td:
        droot = pathlib.Path(td)
        eng_d = droot / "schemas" / "engine"
        eng_d.mkdir(parents=True)
        (eng_d / "a.yaml").write_text(
            "schema_version: 1\n"
            "namespace: engine.test\n"
            "types:\n"
            "  Rec:\n"
            "    kind: record\n"
            "    fields:\n"
            "      - { name: a, type: u32 }\n"
            "      - { name: b, type: u32 }\n"
            "  En:\n"
            "    kind: enum\n"
            "    tag_type: u8\n"
            "    variants:\n"
            "      - { id: 0, name: Zero }\n"
            "      - { id: 1, name: One }\n",
            encoding="utf-8",
        )
        vfile = droot / "VERSION"
        vfile.write_text('spec_version: "1.0.0"\nwire_protocol_version: 1\nschema_grammar_version: 1\ngame_schema_versions:\n  demo: 1\n', encoding="utf-8")
        dfile = droot / "WIRE_LAYOUT_DIGESTS.json"
        base_digest = spec_check.compute_wire_layout_digest([eng_d / "a.yaml"])
        dfile.write_text(json.dumps({"engine": {"1": base_digest}, "games": {}}), encoding="utf-8")
        ok_errs: list[str] = []
        spec_check.validate_wire_layout_digests(ok_errs, root=droot, schemas_dir=droot / "schemas", version_file=vfile, digests_file=dfile)
        assert ok_errs == [], ok_errs
        # Mutant A: reorder fields a, b -> b, a without bumping version/digest MUST FAIL!
        (eng_d / "a.yaml").write_text(
            "schema_version: 1\n"
            "namespace: engine.test\n"
            "types:\n"
            "  Rec:\n"
            "    kind: record\n"
            "    fields:\n"
            "      - { name: b, type: u32 }\n"
            "      - { name: a, type: u32 }\n"
            "  En:\n"
            "    kind: enum\n"
            "    tag_type: u8\n"
            "    variants:\n"
            "      - { id: 0, name: Zero }\n"
            "      - { id: 1, name: One }\n",
            encoding="utf-8",
        )
        reorder_errs: list[str] = []
        spec_check.validate_wire_layout_digests(reorder_errs, root=droot, schemas_dir=droot / "schemas", version_file=vfile, digests_file=dfile)
        assert any("layout digest mismatch" in e for e in reorder_errs), reorder_errs
        # Mutant B: renumber enum variant One id 1 -> 2 without bumping version/digest MUST FAIL!
        (eng_d / "a.yaml").write_text(
            "schema_version: 1\n"
            "namespace: engine.test\n"
            "types:\n"
            "  Rec:\n"
            "    kind: record\n"
            "    fields:\n"
            "      - { name: a, type: u32 }\n"
            "      - { name: b, type: u32 }\n"
            "  En:\n"
            "    kind: enum\n"
            "    tag_type: u8\n"
            "    variants:\n"
            "      - { id: 0, name: Zero }\n"
            "      - { id: 2, name: One }\n",
            encoding="utf-8",
        )
        renum_errs: list[str] = []
        spec_check.validate_wire_layout_digests(renum_errs, root=droot, schemas_dir=droot / "schemas", version_file=vfile, digests_file=dfile)
        assert any("layout digest mismatch" in e for e in renum_errs), renum_errs

    # Mutant C (Pass 5.8b): reorder an ARPG YAML field without updating WIRE_LAYOUT_DIGESTS.json MUST FAIL!
    with tempfile.TemporaryDirectory() as td:
        import shutil
        aroot = pathlib.Path(td)
        shutil.copytree(REPO_ROOT / "spec" / "schemas", aroot / "schemas")
        ab_yaml = aroot / "schemas" / "templates" / "arpg" / "abilities.yaml"
        ab_txt = ab_yaml.read_text(encoding="utf-8")
        # Swap attacker_id and attacker_arbiter_id field lines in CombatContext
        ab_lines = ab_txt.splitlines(keepends=True)
        swapped = False
        for i in range(len(ab_lines) - 1):
            if "name: attacker_id, type: EntityId" in ab_lines[i] and "name: attacker_arbiter_id, type: u32" in ab_lines[i + 1]:
                ab_lines[i], ab_lines[i + 1] = ab_lines[i + 1], ab_lines[i]
                swapped = True
                break
        assert swapped
        ab_yaml.write_text("".join(ab_lines), encoding="utf-8")
        arpg_dig_errs: list[str] = []
        spec_check.validate_wire_layout_digests(
            arpg_dig_errs,
            root=aroot,
            schemas_dir=aroot / "schemas",
            version_file=REPO_ROOT / "spec" / "VERSION",
            digests_file=REPO_ROOT / "spec" / "schemas" / "WIRE_LAYOUT_DIGESTS.json",
        )
        assert any("'arpg' schema layout digest mismatch" in e for e in arpg_dig_errs), arpg_dig_errs

    # Mutant D (Pass 5.9a): changing a default value in engine YAML without bumping version/digest MUST FAIL!
    with tempfile.TemporaryDirectory() as td:
        import shutil
        droot = pathlib.Path(td)
        shutil.copytree(REPO_ROOT / "spec" / "schemas", droot / "schemas")
        ec_yaml = droot / "schemas" / "engine" / "entity_core.yaml"
        ec_txt = ec_yaml.read_text(encoding="utf-8")
        assert "name: handoff_seq, type: u64, default: 0" in ec_txt
        ec_yaml.write_text(ec_txt.replace("name: handoff_seq, type: u64, default: 0", "name: handoff_seq, type: u64, default: 1", 1), encoding="utf-8")
        def_errs: list[str] = []
        spec_check.validate_wire_layout_digests(
            def_errs,
            root=droot,
            schemas_dir=droot / "schemas",
            version_file=REPO_ROOT / "spec" / "VERSION",
            digests_file=REPO_ROOT / "spec" / "schemas" / "WIRE_LAYOUT_DIGESTS.json",
            enforce_historical_immutability=False,
        )
        assert any("engine schema layout digest mismatch" in e for e in def_errs), def_errs

    # Mutant E (Pass 5.9a): changing ai_node.proto bytes without bumping version/digest MUST FAIL!
    with tempfile.TemporaryDirectory() as td:
        import shutil
        proot = pathlib.Path(td)
        shutil.copytree(REPO_ROOT / "spec" / "schemas", proot / "schemas")
        pf = proot / "schemas" / "engine" / "ai_node.proto"
        pf.write_text(pf.read_text(encoding="utf-8") + "\n// layout drift mutant\n", encoding="utf-8")
        proto_errs: list[str] = []
        spec_check.validate_wire_layout_digests(
            proto_errs,
            root=proot,
            schemas_dir=proot / "schemas",
            version_file=REPO_ROOT / "spec" / "VERSION",
            digests_file=REPO_ROOT / "spec" / "schemas" / "WIRE_LAYOUT_DIGESTS.json",
            enforce_historical_immutability=False,
        )
        assert any("engine schema layout digest mismatch" in e for e in proto_errs), proto_errs

    # Mutant F (Pass 5.9a / 5.10 / 5.11): mutating or deleting a frozen historical digest MUST FAIL!
    with tempfile.TemporaryDirectory() as td:
        bad_manifest = json.loads((REPO_ROOT / "spec" / "schemas" / "WIRE_LAYOUT_DIGESTS.json").read_text(encoding="utf-8"))
        bad_manifest["engine"]["8"] = "0" * 64
        bad_manifest["engine"]["9"] = "1" * 64
        bad_manifest["engine"]["10"] = "2" * 64
        del bad_manifest["games"]["arpg"]["5"]
        del bad_manifest["games"]["arpg"]["7"]
        bm_file = pathlib.Path(td) / "WIRE_LAYOUT_DIGESTS.json"
        bm_file.write_text(json.dumps(bad_manifest), encoding="utf-8")
        hist_errs: list[str] = []
        spec_check.validate_wire_layout_digests(
            hist_errs,
            digests_file=bm_file,
            enforce_historical_immutability=True,
        )
        assert any("historical engine['8']" in e for e in hist_errs), hist_errs
        assert any("historical engine['9']" in e for e in hist_errs), hist_errs
        assert any("historical engine['10']" in e for e in hist_errs), hist_errs
        assert any("historical games.arpg['5']" in e for e in hist_errs), hist_errs
        assert any("historical games.arpg['7']" in e for e in hist_errs), hist_errs


sim_composition = _load_module("sim_composition", REPO_ROOT / "tools" / "spec-oracle" / "sim_composition.py")


def test_composition_fuzz_regression() -> None:
    import itertools

    caught = sim_composition.reproduce_5_8_bugs()
    assert len(caught) == 30, f"expected 30/30 Phase 5.8–5.20 bugs caught, got {len(caught)}: {sorted(caught)}"
    # Phase 5.18 (Astra P2-1): converge_event_bus_fences MUST be unconditionally commutative & associative
    # across pairwise shapes AND all 3! = 6 permutations of 3-row inputs!
    fence_pairs = [
        (
            {"stack_id": 1, "cell_id": 2, "fenced_epoch": 1, "max_valid_tick": 896, "new_arbiter_id": 0},
            {"stack_id": 1, "cell_id": 2, "fenced_epoch": 1, "max_valid_tick": 239, "new_arbiter_id": 3},
            (239, 3),
        ),
        (
            {"stack_id": 1, "cell_id": 2, "fenced_epoch": 1, "max_valid_tick": 896, "new_arbiter_id": 5},
            {"stack_id": 1, "cell_id": 2, "fenced_epoch": 1, "max_valid_tick": 239, "new_arbiter_id": 0},
            (239, 5),
        ),
        (
            {"stack_id": 1, "cell_id": 2, "fenced_epoch": 1, "max_valid_tick": 239, "new_arbiter_id": 3},
            {"stack_id": 1, "cell_id": 2, "fenced_epoch": 1, "max_valid_tick": 239, "new_arbiter_id": 4},
            (239, 4),
        ),
    ]
    for row_a, row_b, expected_pair in fence_pairs:
        res_ab = oracle.converge_event_bus_fences([row_a, row_b])[(1, 2, 1)]
        res_ba = oracle.converge_event_bus_fences([row_b, row_a])[(1, 2, 1)]
        assert res_ab == expected_pair and res_ba == expected_pair, (
            f"Non-commutative fence reduction: ab={res_ab}, ba={res_ba}, expected={expected_pair}"
        )
        for ordered_fences in ([row_a, row_b], [row_b, row_a]):
            assert oracle.evaluate_event_bus_fence(
                fences=ordered_fences,
                record={"stack_id": 1, "cell_id": 2, "ownership_epoch": 1, "tick": 240},
            ) == "RejectedFenced", f"Order-dependent fence failure on {ordered_fences}"
            assert oracle.evaluate_event_bus_fence(
                fences=ordered_fences,
                record={"stack_id": 1, "cell_id": 2, "ownership_epoch": 1, "tick": 239},
            ) == "Accepted", f"Order-dependent fence failure on {ordered_fences}"
    three_rows = [
        {"stack_id": 1, "cell_id": 2, "fenced_epoch": 1, "max_valid_tick": 239, "new_arbiter_id": 0},
        {"stack_id": 1, "cell_id": 2, "fenced_epoch": 1, "max_valid_tick": 240, "new_arbiter_id": 3},
        {"stack_id": 1, "cell_id": 2, "fenced_epoch": 1, "max_valid_tick": 241, "new_arbiter_id": 5},
    ]
    for perm in itertools.permutations(three_rows):
        assert oracle.converge_event_bus_fences(list(perm))[(1, 2, 1)] == (239, 5), (
            f"Non-associative 3-row fence reduction on {perm}"
        )
    sim_composition.run_spec_timing_window_check()
    sim_composition.run_option_a_plus_fuzz(num_traces=100, ticks_per_trace=260)
    sim_composition.run_no_crash_conservation_fuzz(num_traces=100, ticks_per_trace=260)


def main() -> int:
    test_rounding_and_trig_mutants()
    test_dilation_850_is_not_legacy_052()
    test_movement_drain_mutants()
    test_metronome_sign_gain_cadence_and_boundary_mutants()
    test_collision_los_and_separation_mutants()
    test_ledger_future_skew_and_merge_mutants()
    test_token_bucket_and_ghost_mutants()
    test_boids_steering_and_relay_mutants()
    test_wire_codec_and_frame_integrity()
    test_handoff_and_split_merge_mutants()
    test_rudp_window_mutants()
    test_arpg_combat_math_mutants()
    test_spec_check_catches_injected_violations()
    test_composition_fuzz_regression()
    print("test_mutants PASSED (all simulation mutants, hardened spec-check negative injections & Option A+ composition fuzz caught).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
