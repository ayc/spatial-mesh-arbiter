use mesh_core::{
    circle_overlaps_point, compute_blend_dilation, query_segment_aabb, recalculate_dilation,
    soft_separation_push, DilationConfig, Rect, SimFixed, Vec2F,
};
use serde::Deserialize;
use std::path::PathBuf;

fn vectors_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../../../conformance/vectors")
}

#[derive(Deserialize)]
struct DecimalCase {
    input: String,
    raw_i64: i64,
}
#[derive(Deserialize)]
struct UnaryI32Case {
    a: i64,
    expected: i32,
}
#[derive(Deserialize)]
struct UnaryCase {
    a: i64,
    expected: i64,
}
#[derive(Deserialize)]
struct BinaryCase {
    a: i64,
    b: i64,
    expected: i64,
}
#[derive(Deserialize)]
struct HypotCase {
    x: i64,
    y: i64,
    expected: i64,
}
#[derive(Deserialize)]
struct FixedVectors {
    decimal_parse: Vec<DecimalCase>,
    to_i32_floor: Vec<UnaryI32Case>,
    add_sat: Vec<BinaryCase>,
    sub_sat: Vec<BinaryCase>,
    mul_floor_sat: Vec<BinaryCase>,
    div_trunc_sat: Vec<BinaryCase>,
    sqrt_floor: Vec<UnaryCase>,
    hypot_floor: Vec<HypotCase>,
}

#[test]
fn conformance_fixed_q32_32() {
    let raw = std::fs::read_to_string(vectors_dir().join("fixed_q32_32.json")).unwrap();
    let v: FixedVectors = serde_json::from_str(&raw).unwrap();

    for c in v.decimal_parse {
        assert_eq!(SimFixed::parse_decimal(&c.input).unwrap().raw(), c.raw_i64, "decimal {}", c.input);
    }
    for c in v.to_i32_floor {
        assert_eq!(SimFixed::from_raw(c.a).to_i32_floor(), c.expected, "to_i32_floor {}", c.a);
    }
    for c in v.add_sat {
        assert_eq!(SimFixed::from_raw(c.a).add_sat(SimFixed::from_raw(c.b)).raw(), c.expected);
    }
    for c in v.sub_sat {
        assert_eq!(SimFixed::from_raw(c.a).sub_sat(SimFixed::from_raw(c.b)).raw(), c.expected);
    }
    for c in v.mul_floor_sat {
        assert_eq!(SimFixed::from_raw(c.a).mul_floor_sat(SimFixed::from_raw(c.b)).raw(), c.expected);
    }
    for c in v.div_trunc_sat {
        assert_eq!(SimFixed::from_raw(c.a).div_trunc_sat(SimFixed::from_raw(c.b)).raw(), c.expected);
    }
    for c in v.sqrt_floor {
        assert_eq!(SimFixed::from_raw(c.a).sqrt_floor().raw(), c.expected);
    }
    for c in v.hypot_floor {
        assert_eq!(SimFixed::hypot_floor(SimFixed::from_raw(c.x), SimFixed::from_raw(c.y)).raw(), c.expected);
    }
}

#[derive(Deserialize)]
struct CurveCase {
    entity_count: u32,
    safe_entity_threshold: u32,
    critical_entity_threshold: u32,
    minimum_dilation_factor: i64,
    curve_exponent: u8,
    expected_raw_i64: i64,
}
#[derive(Deserialize)]
struct BlendCase {
    signed_distance: i64,
    source_dilation: i64,
    dest_dilation: i64,
    blend_width: i64,
    expected_alpha: i64,
    expected_effective_dilation: i64,
}
#[derive(Deserialize)]
struct DilationVectors {
    curve_cases: Vec<CurveCase>,
    cross_boundary_blend_cases: Vec<BlendCase>,
}

#[test]
fn conformance_dilation_curve() {
    let raw = std::fs::read_to_string(vectors_dir().join("dilation_curve.json")).unwrap();
    let v: DilationVectors = serde_json::from_str(&raw).unwrap();

    for c in v.curve_cases {
        let cfg = DilationConfig {
            safe_entity_threshold: c.safe_entity_threshold,
            critical_entity_threshold: c.critical_entity_threshold,
            minimum_dilation_factor: SimFixed::from_raw(c.minimum_dilation_factor),
            curve_exponent: c.curve_exponent,
            cross_boundary_blend_width_meters: SimFixed::from_i32(4),
        };
        assert_eq!(recalculate_dilation(c.entity_count, &cfg).raw(), c.expected_raw_i64);
    }
    for c in v.cross_boundary_blend_cases {
        let (alpha, eff) = compute_blend_dilation(
            SimFixed::from_raw(c.signed_distance),
            SimFixed::from_raw(c.source_dilation),
            SimFixed::from_raw(c.dest_dilation),
            SimFixed::from_raw(c.blend_width),
        );
        assert_eq!(alpha.raw(), c.expected_alpha);
        assert_eq!(eff.raw(), c.expected_effective_dilation);
    }
}

#[derive(Deserialize)]
struct CircleCase {
    cx: i64,
    cy: i64,
    radius: i64,
    px: i64,
    py: i64,
    expected: bool,
}
#[derive(Deserialize)]
struct LosCase {
    p0x: i64,
    p0y: i64,
    p1x: i64,
    p1y: i64,
    min_x: i64,
    min_y: i64,
    max_x: i64,
    max_y: i64,
    expected_blocked: bool,
}
#[derive(Deserialize)]
struct RawVec2 {
    x: i64,
    y: i64,
}
#[derive(Deserialize)]
struct SepCase {
    ax: i64,
    ay: i64,
    weight_a: i64,
    bx: i64,
    by: i64,
    weight_b: i64,
    separation_radius: i64,
    max_push_per_tick: i64,
    expected_push_a: RawVec2,
    expected_push_b: RawVec2,
}
#[derive(Deserialize)]
struct CollisionVectors {
    circle_point_cases: Vec<CircleCase>,
    segment_aabb_los_cases: Vec<LosCase>,
    soft_separation_cases: Vec<SepCase>,
}

#[test]
fn conformance_collision_geometry() {
    let raw = std::fs::read_to_string(vectors_dir().join("collision_geometry.json")).unwrap();
    let v: CollisionVectors = serde_json::from_str(&raw).unwrap();

    for c in v.circle_point_cases {
        let got = circle_overlaps_point(
            Vec2F::new(SimFixed::from_raw(c.cx), SimFixed::from_raw(c.cy)),
            SimFixed::from_raw(c.radius),
            Vec2F::new(SimFixed::from_raw(c.px), SimFixed::from_raw(c.py)),
        );
        assert_eq!(got, c.expected);
    }
    for c in v.segment_aabb_los_cases {
        let got = query_segment_aabb(
            Vec2F::new(SimFixed::from_raw(c.p0x), SimFixed::from_raw(c.p0y)),
            Vec2F::new(SimFixed::from_raw(c.p1x), SimFixed::from_raw(c.p1y)),
            &Rect::new(
                Vec2F::new(SimFixed::from_raw(c.min_x), SimFixed::from_raw(c.min_y)),
                Vec2F::new(SimFixed::from_raw(c.max_x), SimFixed::from_raw(c.max_y)),
            ),
        );
        assert_eq!(got, c.expected_blocked);
    }
    for c in v.soft_separation_cases {
        let (pa, pb) = soft_separation_push(
            Vec2F::new(SimFixed::from_raw(c.ax), SimFixed::from_raw(c.ay)),
            SimFixed::from_raw(c.weight_a),
            Vec2F::new(SimFixed::from_raw(c.bx), SimFixed::from_raw(c.by)),
            SimFixed::from_raw(c.weight_b),
            SimFixed::from_raw(c.separation_radius),
            SimFixed::from_raw(c.max_push_per_tick),
        );
        assert_eq!(pa.x.raw(), c.expected_push_a.x);
        assert_eq!(pa.y.raw(), c.expected_push_a.y);
        assert_eq!(pb.x.raw(), c.expected_push_b.x);
        assert_eq!(pb.y.raw(), c.expected_push_b.y);
    }
}
