use mesh_arbiter::ghost_validator::{
    classify_ghost_movement, validate_ghost_update, GhostClass, GhostValidationOutcome,
};
use mesh_arbiter::ledger::{EventIdempotencyLedger, LedgerRecordOutcome};
use mesh_arbiter::metronome::metronome_step;
use mesh_arbiter::movement::{drain_movements_ordered, PendingMovement};
use mesh_arbiter::token_bucket::ProposalTokenBucket;
use mesh_core::{SimFixed, Vec2F};
use serde::Deserialize;
use std::path::PathBuf;
use uuid::Uuid;

fn vectors_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../../conformance/vectors")
}

#[derive(Deserialize)]
struct LedgerStep {
    op: String,
    current_tick: u64,
    impact_tick: Option<u64>,
    impact_id: Option<String>,
    target_id: Option<u64>,
    expected: Option<String>,
}
#[derive(Deserialize)]
struct MergeResultExpected {
    imported: usize,
    duplicates: usize,
    overflows: usize,
    saturated: bool,
}
#[derive(Deserialize)]
struct MergeScenarioHT {
    winner_initial_tick: u64,
    winner_keys: Vec<(String, u64)>,
    loser_keys: Vec<(String, u64)>,
    expected_merge_result: MergeResultExpected,
    replay_dropped_key_at_tick_162_expected: String,
}
#[derive(Deserialize)]
struct LedgerVectors {
    horizon: u64,
    bucket_capacity: usize,
    steps: Vec<LedgerStep>,
    #[serde(rename = "merge_overflow_scenario_H_plus_T")]
    merge_ht: MergeScenarioHT,
}

fn parse_outcome(s: &str) -> LedgerRecordOutcome {
    match s {
        "Inserted" => LedgerRecordOutcome::Inserted,
        "Duplicate" => LedgerRecordOutcome::Duplicate,
        "Overflow" => LedgerRecordOutcome::Overflow,
        "Expired" => LedgerRecordOutcome::Expired,
        other => panic!("unknown ledger outcome {other}"),
    }
}

#[test]
fn conformance_idempotency_ledger() {
    let raw = std::fs::read_to_string(vectors_dir().join("idempotency_ledger.json")).unwrap();
    let v: LedgerVectors = serde_json::from_str(&raw).unwrap();
    let mut ledger = EventIdempotencyLedger::new(v.horizon, v.bucket_capacity);

    for step in v.steps {
        match step.op.as_str() {
            "try_record" => {
                let uid = Uuid::parse_str(step.impact_id.as_deref().unwrap()).unwrap();
                let got = ledger.try_record(
                    step.current_tick,
                    step.impact_tick.unwrap(),
                    uid,
                    step.target_id.unwrap(),
                );
                assert_eq!(got, parse_outcome(step.expected.as_deref().unwrap()));
            }
            "on_tick_start" => ledger.on_tick_start(step.current_tick),
            other => panic!("unknown op {other}"),
        }
    }

    for (u, t) in &v.merge_ht.winner_keys {
        let uid = Uuid::parse_str(u).unwrap();
        assert_eq!(
            ledger.try_record(
                v.merge_ht.winner_initial_tick,
                v.merge_ht.winner_initial_tick,
                uid,
                *t
            ),
            LedgerRecordOutcome::Inserted
        );
    }
    let loser: Vec<(Uuid, u64)> = v
        .merge_ht
        .loser_keys
        .iter()
        .map(|(u, t)| (Uuid::parse_str(u).unwrap(), *t))
        .collect();
    let merge_res = ledger.merge_bucket_snapshot(
        v.merge_ht.winner_initial_tick,
        v.merge_ht.winner_initial_tick,
        &loser,
        false,
    );
    assert_eq!(merge_res.imported, v.merge_ht.expected_merge_result.imported);
    assert_eq!(merge_res.duplicates, v.merge_ht.expected_merge_result.duplicates);
    assert_eq!(merge_res.overflows, v.merge_ht.expected_merge_result.overflows);
    assert_eq!(merge_res.saturated, v.merge_ht.expected_merge_result.saturated);

    let (drop_u, drop_t) = &v.merge_ht.loser_keys[1];
    let replay_got = ledger.try_record(
        v.merge_ht.winner_initial_tick + 1,
        v.merge_ht.winner_initial_tick,
        Uuid::parse_str(drop_u).unwrap(),
        *drop_t,
    );
    assert_eq!(
        replay_got,
        parse_outcome(&v.merge_ht.replay_dropped_key_at_tick_162_expected)
    );
}

#[derive(Deserialize)]
struct MoveItem {
    actor_id: u64,
    origin_tick: u64,
    arrival_tick: u64,
    x: i64,
}
#[derive(Deserialize)]
struct MoveVectors {
    stale_buffer_movements: Vec<MoveItem>,
    external_inbox_movements: Vec<MoveItem>,
    expected_ordered_drain: Vec<MoveItem>,
}

#[test]
fn conformance_movement_drain_ordering() {
    let raw = std::fs::read_to_string(vectors_dir().join("movement_drain_ordering.json")).unwrap();
    let v: MoveVectors = serde_json::from_str(&raw).unwrap();
    let conv = |items: Vec<MoveItem>| -> Vec<PendingMovement> {
        items
            .into_iter()
            .map(|m| PendingMovement {
                actor_id: m.actor_id,
                origin_tick: m.origin_tick,
                arrival_tick: m.arrival_tick,
                x: SimFixed::from_raw(m.x),
            })
            .collect()
    };
    let got = drain_movements_ordered(
        &conv(v.stale_buffer_movements),
        &conv(v.external_inbox_movements),
    );
    assert_eq!(got, conv(v.expected_ordered_drain));
}

#[derive(Deserialize)]
struct MetroExpected {
    next_offset_us: i64,
    ignored_outlier: bool,
    degraded_warning: bool,
}
#[derive(Deserialize)]
struct MetroCase {
    local_tick: u64,
    controller_tick: Option<u64>,
    prev_offset_us: i64,
    ticks_since_heartbeat: u64,
    expected: MetroExpected,
}
#[derive(Deserialize)]
struct MetroVectors {
    cases: Vec<MetroCase>,
}

#[test]
fn conformance_metronome_slew() {
    let raw = std::fs::read_to_string(vectors_dir().join("metronome_slew.json")).unwrap();
    let v: MetroVectors = serde_json::from_str(&raw).unwrap();
    for c in v.cases {
        let got = metronome_step(
            c.local_tick,
            c.controller_tick,
            c.prev_offset_us,
            c.ticks_since_heartbeat,
        );
        assert_eq!(got.next_offset_us, c.expected.next_offset_us);
        assert_eq!(got.ignored_outlier, c.expected.ignored_outlier);
        assert_eq!(got.degraded_warning, c.expected.degraded_warning);
    }
}

#[derive(Deserialize)]
struct TbStep {
    refill_before_consume: bool,
    cost: u16,
    expected_accepted: bool,
    expected_remaining_tokens: u16,
}
#[derive(Deserialize)]
struct TbVectors {
    capacity: u16,
    refill_per_tick: u16,
    steps: Vec<TbStep>,
}

#[test]
fn conformance_token_bucket() {
    let raw = std::fs::read_to_string(vectors_dir().join("token_bucket.json")).unwrap();
    let v: TbVectors = serde_json::from_str(&raw).unwrap();
    let mut tb = ProposalTokenBucket::new(v.capacity, v.refill_per_tick);
    for s in v.steps {
        if s.refill_before_consume {
            tb.refill();
        }
        assert_eq!(tb.try_consume(s.cost), s.expected_accepted);
        assert_eq!(tb.remaining(), s.expected_remaining_tokens);
    }
}

#[derive(Deserialize)]
struct GhostClassCase {
    delta_x: i64,
    delta_y: i64,
    vel_x: i64,
    vel_y: i64,
    discrete_teleport: bool,
    expected_class: String,
}
#[derive(Deserialize)]
struct GhostValCase {
    last_x: i64,
    last_y: i64,
    last_vx: i64,
    last_vy: i64,
    last_tick: u64,
    new_x: i64,
    new_y: i64,
    source_tick: u64,
    movement_class: String,
    expected_result: String,
}
#[derive(Deserialize)]
struct GhostVectors {
    ghost_high_speed_threshold: i64,
    ghost_teleport_distance: i64,
    ghost_anomaly_margin: i64,
    source_classification_cases: Vec<GhostClassCase>,
    receiver_validation_cases: Vec<GhostValCase>,
}

fn parse_ghost_class(s: &str) -> GhostClass {
    match s {
        "Normal" => GhostClass::Normal,
        "HighSpeed" => GhostClass::HighSpeed,
        "Teleport" => GhostClass::Teleport,
        other => panic!("unknown ghost class {other}"),
    }
}

fn parse_ghost_val(s: &str) -> GhostValidationOutcome {
    match s {
        "AcceptHealthy" => GhostValidationOutcome::AcceptHealthy,
        "AcceptSnap" => GhostValidationOutcome::AcceptSnap,
        "DegradeGhost" => GhostValidationOutcome::DegradeGhost,
        other => panic!("unknown ghost val {other}"),
    }
}

#[test]
fn conformance_ghost_classification() {
    let raw = std::fs::read_to_string(vectors_dir().join("ghost_classification.json")).unwrap();
    let v: GhostVectors = serde_json::from_str(&raw).unwrap();
    let hs = SimFixed::from_raw(v.ghost_high_speed_threshold);
    let td = SimFixed::from_raw(v.ghost_teleport_distance);
    let margin = SimFixed::from_raw(v.ghost_anomaly_margin);

    for c in v.source_classification_cases {
        let got = classify_ghost_movement(
            Vec2F::new(SimFixed::from_raw(c.delta_x), SimFixed::from_raw(c.delta_y)),
            Vec2F::new(SimFixed::from_raw(c.vel_x), SimFixed::from_raw(c.vel_y)),
            c.discrete_teleport,
            hs,
            td,
        );
        assert_eq!(got, parse_ghost_class(&c.expected_class));
    }
    for c in v.receiver_validation_cases {
        let got = validate_ghost_update(
            Vec2F::new(SimFixed::from_raw(c.last_x), SimFixed::from_raw(c.last_y)),
            Vec2F::new(SimFixed::from_raw(c.last_vx), SimFixed::from_raw(c.last_vy)),
            c.last_tick,
            Vec2F::new(SimFixed::from_raw(c.new_x), SimFixed::from_raw(c.new_y)),
            c.source_tick,
            parse_ghost_class(&c.movement_class),
            margin,
        );
        assert_eq!(got, parse_ghost_val(&c.expected_result));
    }
}
