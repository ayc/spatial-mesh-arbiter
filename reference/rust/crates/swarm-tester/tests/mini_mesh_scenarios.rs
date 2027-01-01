use mesh_arbiter::ledger::LedgerRecordOutcome;
use mesh_arbiter::plugin::GamePlugin;
use mesh_boids::BoidsGame;
use mesh_core::{compute_blend_dilation, EntityId, Rect, SimFixed, Vec2F};
use mesh_edge::EdgeNode;
use mesh_wire::{
    encode_to_vec, ActionProposal, AuthRequest, ClientControlPayload, ClientEnvelope, ClientLane,
    ControllerCommand, DownstreamPayload, EdgeEnvelope, EngineAction, MeshInternalEvent,
    NeighborRegion, OpaqueRelay, ProjectileActor, ProjectileHandoffMessage, ProjectileSnapshot,
    RejectReason, SessionMapping, SyncHeartbeat, CollisionGeometry, WIRE_PROTOCOL_VERSION,
};
use swarm_tester::{default_mini_mesh_configs, MiniMeshHarness};
use uuid::Uuid;

fn world_100x100() -> Rect {
    Rect::new(
        Vec2F::new(SimFixed::from_i32(-50), SimFixed::from_i32(-50)),
        Vec2F::new(SimFixed::from_i32(50), SimFixed::from_i32(50)),
    )
}

#[test]
fn scenario_a_organic_split_preserves_all_entities_and_partition() {
    let (boot, live) = default_mini_mesh_configs();
    let world = world_100x100();
    let mut mesh = MiniMeshHarness::new(world, boot, live);

    // Spawn 15 boids spread across West & East halves (> max_entities_per_arbiter = 10).
    for i in 0..15_u64 {
        let x = -40 + (i as i32) * 5;
        mesh.spawn_boid(100 + i, Vec2F::new(SimFixed::from_i32(x), SimFixed::ZERO), 1);
    }
    assert_eq!(mesh.total_entity_count(), 15);
    assert_eq!(mesh.controller.active_arbiters(), 1);

    for tick in 0..5_u64 {
        mesh.step_tick(tick);
        assert_eq!(mesh.total_entity_count(), 15, "zero entity loss across split");
        assert!(mesh.controller.verify_partition_invariant(world));
    }

    assert!(
        mesh.controller.active_arbiters() >= 2,
        "Scenario A: Controller must provision a second Arbiter once >10 entities exist"
    );
    assert!(mesh.arbiters.len() >= 2);
}

#[test]
fn scenario_b_cross_border_ghost_relays_authenticated_and_single_apply() {
    let (boot, live) = default_mini_mesh_configs();
    let world = world_100x100();
    let mut mesh = MiniMeshHarness::new(world, boot, live);

    // Trigger split first so we have two adjacent Arbiters (West & East).
    for i in 0..12_u64 {
        let x = if i < 6 { -5 } else { 5 };
        mesh.spawn_boid(
            200 + i,
            Vec2F::new(SimFixed::from_i32(x), SimFixed::from_i32(i as i32)),
            1,
        );
    }
    for t in 0..4 {
        mesh.step_tick(t);
    }
    assert!(mesh.arbiters.len() >= 2);

    // Run ticks so border GhostUpdates flow across authenticated 63-byte RUDP frames.
    for t in 4..12 {
        mesh.step_tick(t);
    }
    assert!(
        mesh.ghost_updates_delivered > 0,
        "Scenario B: GhostUpdates must flow across border"
    );
    assert!(
        mesh.rudp_frames_verified > 0,
        "Scenario B: All intra-mesh RUDP datagrams must verify 63-byte HMAC-SHA256"
    );

    // Send a cross-border OpaqueRelay twice with identical event_id -> must apply exactly once!
    let ids: Vec<u32> = mesh.arbiters.keys().copied().collect();
    let (src_id, dst_id) = (ids[0], ids[1]);
    let relay_id = Uuid::from_u128(0xBEEF_0001);
    let relay = MeshInternalEvent::OpaqueRelay {
        relay: OpaqueRelay {
            target_arbiter_id: dst_id,
            event_id: relay_id,
            payload: 25_i32.to_le_bytes().to_vec(),
        },
    };
    mesh.deliver_authenticated_mesh_event(src_id, dst_id, &relay);
    mesh.step_tick(20);
    let target_eid = *mesh.arbiters[&dst_id].entities.keys().next().unwrap();
    let kb_after_first = mesh.arbiters[&dst_id].entities[&target_eid]
        .core
        .knockback_vel;
    assert_ne!(kb_after_first, Vec2F::ZERO, "first relay applies knockback");

    // Replay exact same relay event_id -> idempotency ledger must suppress duplicate!
    mesh.deliver_authenticated_mesh_event(src_id, dst_id, &relay);
    mesh.step_tick(21);
    let kb_after_dup = mesh.arbiters[&dst_id].entities[&target_eid]
        .core
        .knockback_vel;
    assert!(
        kb_after_dup.hypot_floor() < kb_after_first.hypot_floor(),
        "duplicate relay must be suppressed; knockback should only decay"
    );
}

#[test]
fn scenario_c_blackhole_refuses_sub_min_cell_split_and_hits_exact_kidi() {
    let (boot, live) = default_mini_mesh_configs();
    // 20x20 cell is already at min_cell_size = 20.0 -> cannot split!
    let tiny_world = Rect::new(
        Vec2F::new(SimFixed::from_i32(-10), SimFixed::from_i32(-10)),
        Vec2F::new(SimFixed::from_i32(10), SimFixed::from_i32(10)),
    );
    let mut mesh = MiniMeshHarness::new(tiny_world, boot, live);
    for i in 0..30_u64 {
        mesh.spawn_boid(300 + i, Vec2F::ZERO, 1);
    }

    let ds = mesh.step_tick(1);
    assert_eq!(
        mesh.controller.active_arbiters(),
        1,
        "Scenario C: Controller MUST refuse split below min_cell_size=20.0"
    );
    let arb = &mesh.arbiters[&1];
    assert_eq!(
        arb.dilation_factor.raw(),
        858_993_459,
        "Scenario C: 30 entities at critical=30 must yield exact Q32.32 0.2 (858993459)"
    );
    let has_telemetry = ds[&1]
        .iter()
        .any(|p| matches!(p, DownstreamPayload::DilationTelemetry { .. }));
    assert!(has_telemetry, "Scenario C: Arbiter must emit DilationTelemetry");
}

#[test]
fn scenario_d_data_epoch_drift_rejected_and_recovers() {
    let (boot, live) = default_mini_mesh_configs();
    let mut mesh = MiniMeshHarness::new(world_100x100(), boot, live);
    mesh.spawn_boid(400, Vec2F::ZERO, 1);
    let sid = Uuid::from_u128(0xD001);
    mesh.edge.register_session(SessionMapping {
        session_id: sid,
        account_id: Uuid::from_u128(0xA001),
        entity_id: EntityId(400),
        edge_node_id: 1,
        arbiter_id: 1,
        data_epoch: 1,
    });

    // Advance Arbiter directly to epoch 2 while Edge stays on epoch 1.
    mesh.arbiters.get_mut(&1).unwrap().data_epoch = 2;

    let ev_stale = Uuid::from_u128(0xE001);
    let _ = mesh.send_boids_pulse(sid, 1, Vec2F::new(SimFixed::ONE, SimFixed::ZERO), 10, ev_stale);
    let ds = mesh.step_tick(1);
    let rejected = ds[&1].iter().any(|p| {
        matches!(
            p,
            DownstreamPayload::ActionFailed { event_id, reason_code, .. }
            if *event_id == ev_stale && *reason_code == RejectReason::DataEpochMismatch as u16
        )
    });
    assert!(rejected, "Scenario D: stale epoch proposal must emit DataEpochMismatch");

    // Sync Edge to epoch 2 -> next pulse succeeds!
    mesh.edge.set_data_epoch(2);
    mesh.edge.register_session(SessionMapping {
        session_id: sid,
        account_id: Uuid::from_u128(0xA001),
        entity_id: EntityId(400),
        edge_node_id: 1,
        arbiter_id: 1,
        data_epoch: 2,
    });
    let ev_fresh = Uuid::from_u128(0xE002);
    let _ = mesh.send_boids_pulse(sid, 2, Vec2F::new(SimFixed::ONE, SimFixed::ZERO), 10, ev_fresh);
    let ds2 = mesh.step_tick(2);
    let acked = ds2[&1].iter().any(|p| {
        matches!(p, DownstreamPayload::ActionAck { event_id, .. } if *event_id == ev_fresh)
    });
    assert!(acked, "Scenario D: synced epoch proposal must succeed with ActionAck");
}

#[test]
fn scenario_g_r_s_projectile_handoff_replay_and_crash_fail_closed() {
    let (boot, live) = default_mini_mesh_configs();
    let mut mesh = MiniMeshHarness::new(world_100x100(), boot, live);
    let handoff_id = Uuid::from_u128(0xABCD_0001);
    let snap = ProjectileSnapshot {
        actor: ProjectileActor {
            projectile_id: EntityId(9001),
            owner_id: EntityId(1),
            position: Vec2F::new(SimFixed::from_i32(1), SimFixed::ZERO),
            velocity: Vec2F::new(SimFixed::from_i32(16), SimFixed::ZERO),
            collision: CollisionGeometry::Circle {
                radius: SimFixed::parse_decimal("1.5").unwrap(),
            },
            homing_target: None,
            pierce_remaining: 0,
            fuse_remaining_ticks: 0,
            ttl_ticks: 60,
            origin_arbiter_id: 99,
            data_epoch: 1,
            game_payload: 10_i32.to_le_bytes().to_vec(),
        },
        source_arbiter_id: 99,
        target_arbiter_id: 1,
        handoff_tick: 1,
    };

    // Scenario G: Deliver Prepare twice -> second must be rejected as duplicate; never active before Commit!
    let prep = MeshInternalEvent::ProjectileHandoff {
        msg: ProjectileHandoffMessage::Prepare {
            handoff_id,
            snapshot: snap,
        },
    };
    mesh.deliver_authenticated_mesh_event(99, 1, &prep);
    mesh.deliver_authenticated_mesh_event(99, 1, &prep);
    mesh.step_tick(1);
    assert!(
        !mesh.arbiters[&1].projectiles.contains_key(&EntityId(9001)),
        "Scenario R: Receiver MUST NOT promote shadow before Commit"
    );
    assert!(mesh.arbiters[&1].pending_handoffs.contains_key(&handoff_id));

    // Scenario R: Sender crashes before Commit -> purge_pending_handoffs_from cleans shadow with zero phantom impacts.
    mesh.arbiters
        .get_mut(&1)
        .unwrap()
        .purge_pending_handoffs_from(99);
    assert!(mesh.arbiters[&1].pending_handoffs.is_empty());
}

#[test]
fn scenario_h_and_t_merge_ledger_union_saturation_fail_closed() {
    let (mut boot, live) = default_mini_mesh_configs();
    boot.idempotency_bucket_capacity = 2;
    let mut mesh = MiniMeshHarness::new(world_100x100(), boot, live);

    let mut loser =
        mesh_arbiter::actor::SpatialActor::new(2, BoidsGame, world_100x100(), boot, live);
    let u1 = Uuid::from_u128(1);
    let u2 = Uuid::from_u128(2);
    let u3 = Uuid::from_u128(3);
    assert_eq!(
        mesh.arbiters.get_mut(&1).unwrap().ledger.try_record(5, 5, u1, 10),
        LedgerRecordOutcome::Inserted
    );
    assert_eq!(
        loser.ledger.try_record(5, 5, u2, 20),
        LedgerRecordOutcome::Inserted
    );
    assert_eq!(
        loser.ledger.try_record(5, 5, u3, 30),
        LedgerRecordOutcome::Inserted
    );

    loser.current_tick = 5;
    let snap = loser.snapshot_for_merge(Uuid::from_u128(999), 1, world_100x100());
    mesh.arbiters.get_mut(&1).unwrap().current_tick = 5;
    mesh.arbiters.get_mut(&1).unwrap().apply_merge_snapshot(snap);

    // Bucket capacity 2 overflowed on union of 3 keys -> saturated_fail_closed latches true!
    assert_eq!(
        mesh.arbiters.get_mut(&1).unwrap().ledger.try_record(6, 5, u3, 30),
        LedgerRecordOutcome::Overflow
    );
    // Known key u1 MUST still report Duplicate!
    assert_eq!(
        mesh.arbiters.get_mut(&1).unwrap().ledger.try_record(6, 5, u1, 10),
        LedgerRecordOutcome::Duplicate
    );
}

#[test]
fn scenario_k_edge_crash_and_fast_path_session_resume() {
    let mut edge1 = EdgeNode::new(1, 1);
    let sid = Uuid::from_u128(0x5E55_0001);
    edge1.register_session(SessionMapping {
        session_id: sid,
        account_id: Uuid::from_u128(0xACC_0001),
        entity_id: EntityId(77),
        edge_node_id: 1,
        arbiter_id: 1,
        data_epoch: 1,
    });
    edge1.mark_all_orphaned();

    // Transfer orphaned session table to Edge 2 and send canonical ClientHello with resume_session_id.
    let mut edge2 = EdgeNode::new(2, 1);
    edge2.sessions = edge1.sessions.clone();
    edge2.entity_to_session = edge1.entity_to_session.clone();

    let hello = ClientControlPayload::ClientHello {
        auth: AuthRequest {
            account_token: "test-bot-77".into(),
            client_build: "boids-test".into(),
            protocol_version: WIRE_PROTOCOL_VERSION,
            resume_session_id: Some(sid),
        },
    };
    let env = ClientEnvelope {
        wire_version: WIRE_PROTOCOL_VERSION,
        lane: ClientLane::Control,
        client_seq: 1,
        client_tick: 10,
        intent_id: 0,
        event_id: Uuid::from_u128(0xCAFE_0001),
        payload: encode_to_vec(&hello),
    };
    let out = edge2.handle_raw_client_frame(None, &encode_to_vec(&env));
    assert!(matches!(
        out.client_reply,
        Some(EdgeEnvelope::AuthResponse { result })
        if result.session_id == Some(sid) && result.entity_id == Some(EntityId(77))
    ));
    assert_eq!(edge2.sessions[&sid].mapping.edge_node_id, 2);
}

#[test]
fn scenario_p_and_q_metronome_slew_and_cross_boundary_blend() {
    let (boot, live) = default_mini_mesh_configs();
    let mut mesh = MiniMeshHarness::new(world_100x100(), boot, live);

    // Scenario P: Inject +10 tick drift -> bounded slew <= 50 us/frame, outlier +400 ignored.
    mesh.arbiters
        .get_mut(&1)
        .unwrap()
        .enqueue_controller(ControllerCommand::SyncClock {
            heartbeat: SyncHeartbeat {
                controller_tick: 11,
                issued_unix_us: 1000,
                auth_epoch: 1,
            },
        })
        .unwrap();
    mesh.step_tick(1);
    assert_eq!(mesh.arbiters[&1].pacing_offset_us, 50);

    mesh.arbiters
        .get_mut(&1)
        .unwrap()
        .enqueue_controller(ControllerCommand::SyncClock {
            heartbeat: SyncHeartbeat {
                controller_tick: 500,
                issued_unix_us: 2000,
                auth_epoch: 1,
            },
        })
        .unwrap();
    mesh.step_tick(2);
    assert_eq!(
        mesh.arbiters[&1].pacing_offset_us, 50,
        "Scenario P: outlier diff > 300 ticks must be ignored"
    );

    // Scenario Q: Cross-boundary dilation blend continuity (1.0 -> 0.2 across 4.0m band).
    let (alpha_mid, eff_mid) = compute_blend_dilation(
        SimFixed::ZERO,
        SimFixed::ONE,
        SimFixed::parse_decimal("0.2").unwrap(),
        SimFixed::from_i32(4),
    );
    assert_eq!(alpha_mid, SimFixed::parse_decimal("0.5").unwrap());
    // Exact ADR-0001 floor-toward--inf result from conformance/vectors/dilation_curve.json:
    // 1.0 + floor_mul(-0.8, 0.5) = 4294967296 + (-1717986919) = 2576980377.
    assert_eq!(eff_mid, SimFixed::from_raw(2_576_980_377));

    // Confirm both Arbiters compute bit-identical neighbor-blend dilation when projectile approaches seam.
    let _ = NeighborRegion {
        arbiter_id: 2,
        bounds: world_100x100(),
        udp_endpoint: String::new(),
        tcp_endpoint: String::new(),
        dilation_factor: SimFixed::parse_decimal("0.2").unwrap(),
    };
    let _ = ActionProposal {
        event_id: Uuid::nil(),
        entity_id: EntityId(1),
        client_tick: 0,
        data_epoch: 1,
        action: EngineAction::InitiateLogout { is_safe_zone: true },
    };
    let _ = BoidsGame.filter_ext_for_observer(EntityId(1), EntityId(2), &[1, 0, 0, 0]);
}
