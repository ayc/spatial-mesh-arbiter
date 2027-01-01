#![forbid(unsafe_code)]

use std::collections::BTreeMap;
use std::path::PathBuf;

use mesh_wire::{
    build_rudp_datagram, decode_strict, encode_to_vec, unwrap_envelope, verify_rudp_datagram,
    wrap_envelope, ActionOutcome, ActionProposal, ClientEnvelope, ClientLane, CollisionGeometry,
    ControllerCommand, DataEpochManifest, DilationConfig, DownstreamPayload, EdgeEnvelope,
    EngineAction, EntityCore, EntityDeltaSnapshot, EntityId, EntityRecord, GhostMovementClass,
    GhostUpdate, NetCoord, NetVec2, RudpChannel, SimFixed, Vec2F, WireDecodeError,
    RUDP_HEADER_LEN,
};
use serde_json::Value;
use uuid::Uuid;

fn vectors_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../../conformance/vectors/wire_frames")
}

fn load_json(filename: &str) -> Value {
    let path = vectors_dir().join(filename);
    let text = std::fs::read_to_string(&path)
        .unwrap_or_else(|e| panic!("failed to read {}: {e}", path.display()));
    serde_json::from_str(&text)
        .unwrap_or_else(|e| panic!("failed to parse {}: {e}", path.display()))
}

fn hex_to_bytes(hex: &str) -> Vec<u8> {
    assert_eq!(hex.len() % 2, 0, "hex string must have even length");
    (0..hex.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&hex[i..i + 2], 16).expect("valid hex byte"))
        .collect()
}

fn bytes_to_hex(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len() * 2);
    for b in bytes {
        out.push_str(&format!("{b:02x}"));
    }
    out
}

fn parse_vec2f(v: &Value) -> Vec2F {
    Vec2F {
        x: SimFixed::from_raw(v["x"].as_i64().unwrap()),
        y: SimFixed::from_raw(v["y"].as_i64().unwrap()),
    }
}

fn parse_net_vec2(v: &Value) -> NetVec2 {
    NetVec2 {
        x: NetCoord(v["x"].as_i64().unwrap() as i32),
        y: NetCoord(v["y"].as_i64().unwrap() as i32),
    }
}

fn parse_movement_class(s: &str) -> GhostMovementClass {
    match s {
        "Normal" => GhostMovementClass::Normal,
        "HighSpeed" => GhostMovementClass::HighSpeed,
        "Teleport" => GhostMovementClass::Teleport,
        other => panic!("unexpected movement_class: {other}"),
    }
}

fn parse_ghost_update(v: &Value) -> GhostUpdate {
    GhostUpdate {
        entity_id: EntityId(v["entity_id"].as_u64().unwrap()),
        source_arbiter_id: v["source_arbiter_id"].as_u64().unwrap() as u32,
        source_tick: v["source_tick"].as_u64().unwrap(),
        position: parse_vec2f(&v["position"]),
        velocity: parse_vec2f(&v["velocity"]),
        movement_class: parse_movement_class(v["movement_class"].as_str().unwrap()),
        is_keyframe: v["is_keyframe"].as_bool().unwrap(),
    }
}

fn parse_entity_core(v: &Value) -> EntityCore {
    EntityCore {
        entity_id: EntityId(v["entity_id"].as_u64().unwrap()),
        position: parse_vec2f(&v["position"]),
        velocity: parse_vec2f(&v["velocity"]),
        facing: SimFixed::from_raw(v["facing"].as_i64().unwrap()),
        knockback_vel: parse_vec2f(&v["knockback_vel"]),
        move_speed: SimFixed::from_raw(v["move_speed"].as_i64().unwrap()),
        weight: SimFixed::from_raw(v["weight"].as_i64().unwrap()),
        time_scale: SimFixed::from_raw(v["time_scale"].as_i64().unwrap()),
        radius: SimFixed::from_raw(v["radius"].as_i64().unwrap()),
        last_movement_tick: v["last_movement_tick"].as_u64().unwrap(),
        is_active: v["is_active"].as_bool().unwrap(),
        movement_class: parse_movement_class(v["movement_class"].as_str().unwrap()),
    }
}

fn parse_uuid(v: &Value) -> Uuid {
    Uuid::parse_str(v.as_str().unwrap()).unwrap()
}

fn assert_malformed<T: mesh_wire::Decode + std::fmt::Debug>(name: &str, bytes: &[u8]) {
    let err = decode_strict::<T>(bytes)
        .expect_err(&format!("expected MalformedFrame for vector '{name}'"));
    assert!(
        matches!(err, WireDecodeError::MalformedFrame(_)),
        "expected MalformedFrame for '{name}', got {err:?}"
    );
}

#[test]
fn pilot_frames_valid_records() {
    let doc = load_json("pilot_frames.json");
    for rec in doc["valid_records"].as_array().unwrap() {
        let ty = rec["type"].as_str().unwrap();
        let val = &rec["value"];
        let expected_hex = rec["hex"].as_str().unwrap();
        let expected_bytes = hex_to_bytes(expected_hex);

        match ty {
            "Vec2F" => {
                let item = parse_vec2f(val);
                let encoded = encode_to_vec(&item);
                assert_eq!(bytes_to_hex(&encoded), expected_hex, "Vec2F encode mismatch");
                let decoded: Vec2F = decode_strict(&expected_bytes).unwrap();
                assert_eq!(decoded, item);
            }
            "DilationConfig" => {
                let item = DilationConfig {
                    safe_entity_threshold: val["safe_entity_threshold"].as_u64().unwrap() as u32,
                    critical_entity_threshold: val["critical_entity_threshold"].as_u64().unwrap()
                        as u32,
                    minimum_dilation_factor: SimFixed::from_raw(
                        val["minimum_dilation_factor"].as_i64().unwrap(),
                    ),
                    curve_exponent: val["curve_exponent"].as_u64().unwrap() as u8,
                    cross_boundary_blend_width_meters: SimFixed::from_raw(
                        val["cross_boundary_blend_width_meters"].as_i64().unwrap(),
                    ),
                };
                let encoded = encode_to_vec(&item);
                assert_eq!(
                    bytes_to_hex(&encoded),
                    expected_hex,
                    "DilationConfig encode mismatch"
                );
                let decoded: DilationConfig = decode_strict(&expected_bytes).unwrap();
                assert_eq!(decoded, item);
            }
            "CollisionGeometry" => {
                let variant = val["variant"].as_str().unwrap();
                let item = match variant {
                    "Cone" => CollisionGeometry::Cone {
                        radius: SimFixed::from_raw(val["radius"].as_i64().unwrap()),
                        angle_degrees: SimFixed::from_raw(val["angle_degrees"].as_i64().unwrap()),
                        direction: parse_vec2f(&val["direction"]),
                    },
                    other => panic!("unexpected CollisionGeometry variant: {other}"),
                };
                let encoded = encode_to_vec(&item);
                assert_eq!(
                    bytes_to_hex(&encoded),
                    expected_hex,
                    "CollisionGeometry encode mismatch"
                );
                let decoded: CollisionGeometry = decode_strict(&expected_bytes).unwrap();
                assert_eq!(decoded, item);
            }
            "GhostUpdate" => {
                let item = parse_ghost_update(val);
                let encoded = encode_to_vec(&item);
                assert_eq!(
                    bytes_to_hex(&encoded),
                    expected_hex,
                    "GhostUpdate encode mismatch"
                );
                let decoded: GhostUpdate = decode_strict(&expected_bytes).unwrap();
                assert_eq!(decoded, item);
            }
            other => panic!("unexpected pilot_frames type: {other}"),
        }
    }
}

#[test]
fn pilot_frames_authenticated_rudp_ghost_update() {
    let doc = load_json("pilot_frames.json");
    let vec = &doc["authenticated_rudp_ghost_update"];

    let key = hex_to_bytes(vec["hmac_key_hex"].as_str().unwrap());
    let wire_version = vec["wire_version"].as_u64().unwrap() as u16;
    let channel = match vec["channel"].as_u64().unwrap() {
        0 => RudpChannel::Unreliable,
        1 => RudpChannel::ReliableUnordered,
        other => panic!("unexpected channel: {other}"),
    };
    let auth_epoch = vec["auth_epoch"].as_u64().unwrap() as u32;
    let sender_id = vec["sender_id"].as_u64().unwrap() as u32;
    let seq = vec["seq"].as_u64().unwrap();
    let ack_seq = vec["ack_seq"].as_u64().unwrap();
    let ack_bits = vec["ack_bits"].as_u64().unwrap() as u32;
    let msg_type = vec["envelope_msg_type"].as_u64().unwrap() as u16;

    let ghost = parse_ghost_update(&vec["payload_value"]);
    let payload = encode_to_vec(&ghost);
    let envelope = wrap_envelope(wire_version, msg_type, &payload);
    assert_eq!(
        bytes_to_hex(&envelope),
        vec["envelope_hex"].as_str().unwrap()
    );

    let datagram = build_rudp_datagram(
        &key,
        wire_version,
        channel,
        auth_epoch,
        sender_id,
        seq,
        ack_seq,
        ack_bits,
        &envelope,
    );
    assert_eq!(
        bytes_to_hex(&datagram[31..RUDP_HEADER_LEN]),
        vec["expected_hmac_tag_hex"].as_str().unwrap()
    );
    assert_eq!(
        bytes_to_hex(&datagram),
        vec["full_datagram_hex"].as_str().unwrap()
    );

    let (header, verified_env) =
        verify_rudp_datagram(&datagram, &key, wire_version, auth_epoch).unwrap();
    assert_eq!(header.wire_version, wire_version);
    assert_eq!(header.channel, channel);
    assert_eq!(header.auth_epoch, auth_epoch);
    assert_eq!(header.sender_id, sender_id);
    assert_eq!(header.seq, seq);
    assert_eq!(header.ack_seq, ack_seq);
    assert_eq!(header.ack_bits, ack_bits);
    assert_eq!(
        bytes_to_hex(&header.hmac_tag),
        vec["expected_hmac_tag_hex"].as_str().unwrap()
    );

    let (decoded_msg_type, decoded_payload) = unwrap_envelope(verified_env, wire_version).unwrap();
    assert_eq!(decoded_msg_type, msg_type);
    let decoded_ghost: GhostUpdate = decode_strict(decoded_payload).unwrap();
    assert_eq!(decoded_ghost, ghost);

    // Flipping any byte in header, tag, or payload must fail verification.
    for idx in 0..datagram.len() {
        let mut tampered = datagram.clone();
        tampered[idx] ^= 0x01;
        let res = verify_rudp_datagram(&tampered, &key, wire_version, auth_epoch);
        assert!(res.is_err(), "tampered byte at index {idx} must be rejected");
    }

    // Wrong wire version and wrong auth_epoch must fail closed.
    assert!(matches!(
        verify_rudp_datagram(&datagram, &key, wire_version + 1, auth_epoch),
        Err(WireDecodeError::UnsupportedVersion(_))
    ));
    assert!(matches!(
        verify_rudp_datagram(&datagram, &key, wire_version, auth_epoch + 1),
        Err(WireDecodeError::MalformedFrame(_))
    ));
    // Truncated datagram must fail closed.
    assert!(matches!(
        verify_rudp_datagram(&datagram[..RUDP_HEADER_LEN - 1], &key, wire_version, auth_epoch),
        Err(WireDecodeError::MalformedFrame(_))
    ));
}

#[test]
fn pilot_frames_malformed_records() {
    let doc = load_json("pilot_frames.json");
    for rec in doc["malformed_records"].as_array().unwrap() {
        let name = rec["name"].as_str().unwrap();
        let ty = rec["type"].as_str().unwrap();
        let bytes = hex_to_bytes(rec["hex"].as_str().unwrap());
        assert_eq!(rec["expected_error"].as_str().unwrap(), "MalformedFrame");

        match ty {
            "GhostUpdate" => assert_malformed::<GhostUpdate>(name, &bytes),
            "Vec2F" => assert_malformed::<Vec2F>(name, &bytes),
            other => panic!("unexpected malformed type: {other}"),
        }
    }
}

#[test]
fn engine_frames_valid_records() {
    let doc = load_json("engine_frames.json");
    for rec in doc["valid_records"].as_array().unwrap() {
        let ty = rec["type"].as_str().unwrap();
        let val = &rec["value"];
        let expected_hex = rec["hex"].as_str().unwrap();
        let expected_bytes = hex_to_bytes(expected_hex);

        match ty {
            "ClientEnvelope" => {
                let lane = match val["lane"].as_str().unwrap() {
                    "Control" => ClientLane::Control,
                    "Action" => ClientLane::Action,
                    "Meta" => ClientLane::Meta,
                    other => panic!("unexpected lane: {other}"),
                };
                let item = ClientEnvelope {
                    wire_version: val["wire_version"].as_u64().unwrap() as u16,
                    lane,
                    client_seq: val["client_seq"].as_u64().unwrap() as u32,
                    client_tick: val["client_tick"].as_u64().unwrap(),
                    intent_id: val["intent_id"].as_u64().unwrap() as u16,
                    event_id: parse_uuid(&val["event_id"]),
                    payload: hex_to_bytes(val["payload"].as_str().unwrap()),
                };
                let encoded = encode_to_vec(&item);
                assert_eq!(bytes_to_hex(&encoded), expected_hex);
                let decoded: ClientEnvelope = decode_strict(&expected_bytes).unwrap();
                assert_eq!(decoded, item);
            }
            "ActionProposal" => {
                let action_val = &val["action"];
                let action = match action_val["variant"].as_str().unwrap() {
                    "Movement" => EngineAction::Movement {
                        move_dir_x: SimFixed::from_raw(action_val["move_dir_x"].as_i64().unwrap()),
                        move_dir_y: SimFixed::from_raw(action_val["move_dir_y"].as_i64().unwrap()),
                        client_seq: action_val["client_seq"].as_u64().unwrap() as u32,
                    },
                    other => panic!("unexpected EngineAction variant: {other}"),
                };
                let item = ActionProposal {
                    event_id: parse_uuid(&val["event_id"]),
                    entity_id: EntityId(val["entity_id"].as_u64().unwrap()),
                    client_tick: val["client_tick"].as_u64().unwrap(),
                    data_epoch: val["data_epoch"].as_u64().unwrap() as u32,
                    action,
                };
                let encoded = encode_to_vec(&item);
                assert_eq!(bytes_to_hex(&encoded), expected_hex);
                let decoded: ActionProposal = decode_strict(&expected_bytes).unwrap();
                assert_eq!(decoded, item);
            }
            "ActionOutcome" => {
                let mut entity_mutations = BTreeMap::new();
                for entry in val["entity_mutations"].as_array().unwrap() {
                    let pair = entry.as_array().unwrap();
                    let k = EntityId(pair[0].as_u64().unwrap());
                    let record = EntityRecord {
                        core: parse_entity_core(&pair[1]["core"]),
                        game_ext: hex_to_bytes(pair[1]["game_ext"].as_str().unwrap()),
                    };
                    entity_mutations.insert(k, record);
                }
                let item = ActionOutcome {
                    entity_mutations,
                    spawn_projectiles: vec![],
                    spawn_zones: vec![],
                    outgoing_relays: vec![],
                    hard_events: vec![],
                    downstream_notifications: vec![],
                    global_event_requests: vec![],
                };
                let encoded = encode_to_vec(&item);
                assert_eq!(bytes_to_hex(&encoded), expected_hex);
                let decoded: ActionOutcome = decode_strict(&expected_bytes).unwrap();
                assert_eq!(decoded, item);
            }
            "EdgeEnvelope" => {
                let item = match val["variant"].as_str().unwrap() {
                    "WorldSnapshot" => {
                        let entities = val["entities"]
                            .as_array()
                            .unwrap()
                            .iter()
                            .map(|e| EntityDeltaSnapshot {
                                entity_id: EntityId(e["entity_id"].as_u64().unwrap()),
                                position: parse_net_vec2(&e["position"]),
                                velocity: parse_net_vec2(&e["velocity"]),
                                facing_quantized: e["facing_quantized"].as_i64().unwrap() as i32,
                                is_active: e["is_active"].as_bool().unwrap(),
                                game_ext_delta: hex_to_bytes(e["game_ext_delta"].as_str().unwrap()),
                            })
                            .collect();
                        let despawned = val["despawned"]
                            .as_array()
                            .unwrap()
                            .iter()
                            .map(|id| EntityId(id.as_u64().unwrap()))
                            .collect();
                        EdgeEnvelope::WorldSnapshot {
                            server_tick: val["server_tick"].as_u64().unwrap(),
                            data_epoch: val["data_epoch"].as_u64().unwrap() as u32,
                            dilation_factor: SimFixed::from_raw(
                                val["dilation_factor"].as_i64().unwrap(),
                            ),
                            entities,
                            despawned,
                        }
                    }
                    other => panic!("unexpected EdgeEnvelope variant: {other}"),
                };
                let encoded = encode_to_vec(&item);
                assert_eq!(bytes_to_hex(&encoded), expected_hex);
                let decoded: EdgeEnvelope = decode_strict(&expected_bytes).unwrap();
                assert_eq!(decoded, item);
            }
            "ControllerCommand" => {
                let item = match val["variant"].as_str().unwrap() {
                    "PrepareDataEpoch" => {
                        let m = &val["manifest"];
                        let sha_vec = hex_to_bytes(m["sha256"].as_str().unwrap());
                        let sha256: [u8; 32] = sha_vec.try_into().unwrap();
                        ControllerCommand::PrepareDataEpoch {
                            manifest: DataEpochManifest {
                                new_epoch: m["new_epoch"].as_u64().unwrap() as u32,
                                asset_uri: m["asset_uri"].as_str().unwrap().to_owned(),
                                sha256,
                            },
                        }
                    }
                    other => panic!("unexpected ControllerCommand variant: {other}"),
                };
                let encoded = encode_to_vec(&item);
                assert_eq!(bytes_to_hex(&encoded), expected_hex);
                let decoded: ControllerCommand = decode_strict(&expected_bytes).unwrap();
                assert_eq!(decoded, item);
            }
            other => panic!("unexpected engine_frames type: {other}"),
        }
    }
}

#[test]
fn engine_frames_malformed_records() {
    let doc = load_json("engine_frames.json");
    for rec in doc["malformed_records"].as_array().unwrap() {
        let name = rec["name"].as_str().unwrap();
        let ty = rec["type"].as_str().unwrap();
        let bytes = hex_to_bytes(rec["hex"].as_str().unwrap());
        assert_eq!(rec["expected_error"].as_str().unwrap(), "MalformedFrame");

        match ty {
            "ActionOutcome" => assert_malformed::<ActionOutcome>(name, &bytes),
            "DownstreamPayload" => assert_malformed::<DownstreamPayload>(name, &bytes),
            "ClientEnvelope" => assert_malformed::<ClientEnvelope>(name, &bytes),
            other => panic!("unexpected malformed type: {other}"),
        }
    }
}

#[test]
fn ordered_map_rejects_duplicate_keys() {
    let doc = load_json("engine_frames.json");
    let valid_outcome_hex = doc["valid_records"]
        .as_array()
        .unwrap()
        .iter()
        .find(|r| r["type"] == "ActionOutcome")
        .unwrap()["hex"]
        .as_str()
        .unwrap();
    let mut bytes = hex_to_bytes(valid_outcome_hex);
    // Replace the second entry's key (20) with the first entry's key (10).
    let first_key_start = 4;
    // key(8) + EntityCore(8 + 16 + 16 + 8 + 16 + 8 + 8 + 8 + 8 + 8 + 1 + 1 = 106) + len(4) + game_ext(2)
    let first_entry_len = 8 + 106 + 4 + 2;
    let second_key_start = first_key_start + first_entry_len;
    assert_eq!(&bytes[first_key_start..first_key_start + 8], &10u64.to_le_bytes());
    assert_eq!(&bytes[second_key_start..second_key_start + 8], &20u64.to_le_bytes());
    bytes[second_key_start..second_key_start + 8].copy_from_slice(&10u64.to_le_bytes());

    assert_malformed::<ActionOutcome>("duplicate_entity_mutation_key", &bytes);
}

#[test]
fn envelope_rejects_version_mismatch_and_bad_len() {
    let frame = wrap_envelope(1, 10, b"hello");
    assert_eq!(unwrap_envelope(&frame, 1).unwrap(), (10, b"hello".as_slice()));
    assert!(matches!(
        unwrap_envelope(&frame, 2),
        Err(WireDecodeError::UnsupportedVersion(1))
    ));
    let mut trailing = frame.clone();
    trailing.push(0x00);
    assert!(matches!(
        unwrap_envelope(&trailing, 1),
        Err(WireDecodeError::MalformedFrame(_))
    ));
    assert!(matches!(
        unwrap_envelope(&frame[..frame.len() - 1], 1),
        Err(WireDecodeError::MalformedFrame(_))
    ));
}
