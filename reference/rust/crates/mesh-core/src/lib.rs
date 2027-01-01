#![forbid(unsafe_code)]

//! `mesh-core` — Deterministic Q32.32 fixed-point math, geometry, and Kinematic Dilation (KiDi).
//! Conforms to `ADR-0001` and `spec/schemas/engine/{primitives,config}.yaml`.

/// Generational entity identifier: `[32-bit index | 32-bit generation]`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Default)]
pub struct EntityId(pub u64);

/// Quantized 32-bit wire coordinate.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Default)]
pub struct NetCoord(pub i32);

/// Compact 2D wire vector.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct NetVec2 {
    pub x: NetCoord,
    pub y: NetCoord,
}

/// Signed Q32.32 deterministic fixed-point scalar (`1.0 == 1_i64 << 32`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Default)]
pub struct SimFixed(pub i64);

impl SimFixed {
    pub const ZERO: Self = Self(0);
    pub const ONE: Self = Self(1_i64 << 32);
    pub const MIN: Self = Self(i64::MIN);
    pub const MAX: Self = Self(i64::MAX);

    #[inline]
    pub const fn from_raw(raw: i64) -> Self {
        Self(raw)
    }

    #[inline]
    pub const fn raw(self) -> i64 {
        self.0
    }

    #[inline]
    pub const fn from_i32(n: i32) -> Self {
        Self((n as i64) << 32)
    }

    /// Floors toward negative infinity (`ADR-0001` `fx_to_i32_floor`).
    #[inline]
    pub const fn to_i32_floor(self) -> i32 {
        (self.0 >> 32) as i32
    }

    #[inline]
    pub const fn add_sat(self, rhs: Self) -> Self {
        Self(self.0.saturating_add(rhs.0))
    }

    #[inline]
    pub const fn sub_sat(self, rhs: Self) -> Self {
        Self(self.0.saturating_sub(rhs.0))
    }

    /// Exact 128-bit multiply followed by arithmetic shift `>> 32` (floor toward -inf) + saturation.
    #[inline]
    pub fn mul_floor_sat(self, rhs: Self) -> Self {
        let prod = (self.0 as i128) * (rhs.0 as i128);
        let shifted = prod >> 32;
        Self(clamp_i128_to_i64(shifted))
    }

    /// Exact 128-bit division truncating toward zero, saturating on `/ 0` and overflow.
    #[inline]
    pub fn div_trunc_sat(self, rhs: Self) -> Self {
        if rhs.0 == 0 {
            return if self.0 > 0 {
                Self::MAX
            } else if self.0 < 0 {
                Self::MIN
            } else {
                Self::ZERO
            };
        }
        let num = (self.0 as i128) << 32;
        let den = rhs.0 as i128;
        let q = num / den;
        Self(clamp_i128_to_i64(q))
    }

    #[inline]
    pub fn clamp(self, lo: Self, hi: Self) -> Self {
        Self(self.0.clamp(lo.0, hi.0))
    }

    #[inline]
    pub fn pow_u8(self, exp: u8) -> Self {
        let mut acc = Self::ONE;
        for _ in 0..exp {
            acc = acc.mul_floor_sat(self);
        }
        acc
    }

    /// Exact floored square root: `floor(sqrt(a) * 2^32)`, returning `0` for `a <= 0`.
    #[inline]
    pub fn sqrt_floor(self) -> Self {
        if self.0 <= 0 {
            return Self::ZERO;
        }
        let shifted = (self.0 as u128) << 32;
        Self(isqrt_u128(shifted) as i64)
    }

    /// Exact floored Euclidean norm without 128-bit intermediate overflow (`ADR-0001`).
    #[inline]
    pub fn hypot_floor(x: Self, y: Self) -> Self {
        let dx = x.0.unsigned_abs() as u128;
        let dy = y.0.unsigned_abs() as u128;
        let sum_sq = dx * dx + dy * dy;
        let root = isqrt_u128(sum_sq);
        if root >= i64::MAX as u128 {
            Self::MAX
        } else {
            Self(root as i64)
        }
    }

    /// Exact rational decimal parser (round half away from zero per `ADR-0001` §2.2).
    pub fn parse_decimal(s: &str) -> Result<Self, &'static str> {
        let s = s.trim();
        if s.is_empty() {
            return Err("empty decimal string");
        }
        let (neg, rest) = if let Some(r) = s.strip_prefix('-') {
            (true, r)
        } else if let Some(r) = s.strip_prefix('+') {
            (false, r)
        } else {
            (false, s)
        };
        let (whole_str, frac_str) = match rest.split_once('.') {
            Some((w, f)) => (w, f),
            None => (rest, ""),
        };
        if whole_str.is_empty() && frac_str.is_empty() {
            return Err("invalid decimal");
        }
        let whole: u128 = if whole_str.is_empty() {
            0
        } else {
            whole_str.parse().map_err(|_| "invalid whole digits")?
        };
        let frac: u128 = if frac_str.is_empty() {
            0
        } else {
            frac_str.parse().map_err(|_| "invalid frac digits")?
        };
        let mut den: u128 = 1;
        for _ in 0..frac_str.len() {
            den = den.checked_mul(10).ok_or("too many fractional digits")?;
        }
        let mag = whole
            .checked_mul(den)
            .and_then(|v| v.checked_add(frac))
            .ok_or("decimal overflow")?;
        let scaled = mag
            .checked_mul(1_u128 << 32)
            .and_then(|v| v.checked_add(den / 2))
            .ok_or("scaled decimal overflow")?;
        let q_mag = scaled / den;
        let raw_i128 = if neg { -(q_mag as i128) } else { q_mag as i128 };
        Ok(Self(clamp_i128_to_i64(raw_i128)))
    }
}

#[inline]
const fn clamp_i128_to_i64(v: i128) -> i64 {
    if v < i64::MIN as i128 {
        i64::MIN
    } else if v > i64::MAX as i128 {
        i64::MAX
    } else {
        v as i64
    }
}

/// Exact integer square root for `u128`.
#[inline]
pub fn isqrt_u128(n: u128) -> u128 {
    if n < 2 {
        return n;
    }
    let shift = (128 - n.leading_zeros()).div_ceil(2);
    let mut x = 1_u128 << shift;
    loop {
        let next = (x + n / x) >> 1;
        if next >= x {
            return x;
        }
        x = next;
    }
}

/// 2D deterministic Q32.32 coordinate or velocity vector.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct Vec2F {
    pub x: SimFixed,
    pub y: SimFixed,
}

impl Vec2F {
    pub const ZERO: Self = Self {
        x: SimFixed::ZERO,
        y: SimFixed::ZERO,
    };

    #[inline]
    pub const fn new(x: SimFixed, y: SimFixed) -> Self {
        Self { x, y }
    }

    #[inline]
    pub const fn add_sat(self, rhs: Self) -> Self {
        Self {
            x: self.x.add_sat(rhs.x),
            y: self.y.add_sat(rhs.y),
        }
    }

    #[inline]
    pub const fn sub_sat(self, rhs: Self) -> Self {
        Self {
            x: self.x.sub_sat(rhs.x),
            y: self.y.sub_sat(rhs.y),
        }
    }

    #[inline]
    pub fn scale_floor_sat(self, s: SimFixed) -> Self {
        Self {
            x: self.x.mul_floor_sat(s),
            y: self.y.mul_floor_sat(s),
        }
    }

    #[inline]
    pub fn hypot_floor(self) -> SimFixed {
        SimFixed::hypot_floor(self.x, self.y)
    }
}

/// Axis-aligned bounding rectangle (`min` inclusive, `max` exclusive).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct Rect {
    pub min: Vec2F,
    pub max: Vec2F,
}

impl Rect {
    #[inline]
    pub const fn new(min: Vec2F, max: Vec2F) -> Self {
        Self { min, max }
    }

    #[inline]
    pub fn contains(&self, p: Vec2F) -> bool {
        p.x >= self.min.x && p.x < self.max.x && p.y >= self.min.y && p.y < self.max.y
    }

    #[inline]
    pub fn width(&self) -> SimFixed {
        self.max.x.sub_sat(self.min.x)
    }

    #[inline]
    pub fn height(&self) -> SimFixed {
        self.max.y.sub_sat(self.min.y)
    }

    #[inline]
    pub fn intersects(&self, other: &Rect) -> bool {
        self.min.x < other.max.x
            && self.max.x > other.min.x
            && self.min.y < other.max.y
            && self.max.y > other.min.y
    }
}

/// Deterministic 2D collision shape (`spec/schemas/engine/primitives.yaml`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CollisionGeometry {
    Circle {
        radius: SimFixed,
    },
    Cone {
        radius: SimFixed,
        angle_degrees: SimFixed,
        direction: Vec2F,
    },
    Box {
        width: SimFixed,
        length: SimFixed,
        rotation: SimFixed,
    },
}

/// Live-tunable Kinematic Dilation (KiDi) parameters (`spec/schemas/engine/config.yaml`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct DilationConfig {
    pub safe_entity_threshold: u32,
    pub critical_entity_threshold: u32,
    pub minimum_dilation_factor: SimFixed,
    pub curve_exponent: u8,
    pub cross_boundary_blend_width_meters: SimFixed,
}

impl Default for DilationConfig {
    fn default() -> Self {
        Self {
            safe_entity_threshold: 300,
            critical_entity_threshold: 1000,
            minimum_dilation_factor: SimFixed::parse_decimal("0.2").unwrap(),
            curve_exponent: 2,
            cross_boundary_blend_width_meters: SimFixed::from_i32(4),
        }
    }
}

/// Evaluates the normative KiDi curve (`spec/engine/spatial-arbiter/kinematic-dilation.md`).
pub fn recalculate_dilation(entity_count: u32, cfg: &DilationConfig) -> SimFixed {
    debug_assert!(matches!(cfg.curve_exponent, 1..=3));
    if entity_count <= cfg.safe_entity_threshold
        || cfg.critical_entity_threshold <= cfg.safe_entity_threshold
    {
        return SimFixed::ONE;
    }
    if entity_count >= cfg.critical_entity_threshold {
        return cfg.minimum_dilation_factor;
    }
    let num = SimFixed::from_i32((entity_count - cfg.safe_entity_threshold) as i32);
    let den = SimFixed::from_i32(
        (cfg.critical_entity_threshold - cfg.safe_entity_threshold) as i32,
    );
    let ratio = num.div_trunc_sat(den).clamp(SimFixed::ZERO, SimFixed::ONE);
    let curve = ratio.pow_u8(cfg.curve_exponent);
    let span = SimFixed::ONE.sub_sat(cfg.minimum_dilation_factor);
    let factor = SimFixed::ONE.sub_sat(curve.mul_floor_sat(span));
    factor.clamp(cfg.minimum_dilation_factor, SimFixed::ONE)
}

/// Evaluates cross-boundary dilation blend `(alpha, effective_dilation)`.
pub fn compute_blend_dilation(
    signed_distance: SimFixed,
    source_dilation: SimFixed,
    dest_dilation: SimFixed,
    blend_width: SimFixed,
) -> (SimFixed, SimFixed) {
    let half = blend_width.div_trunc_sat(SimFixed::from_i32(2));
    let alpha = signed_distance
        .add_sat(half)
        .div_trunc_sat(blend_width)
        .clamp(SimFixed::ZERO, SimFixed::ONE);
    let delta = dest_dilation.sub_sat(source_dilation);
    let effective = source_dilation.add_sat(delta.mul_floor_sat(alpha));
    (alpha, effective)
}

/// Deterministic circle-point containment check.
#[inline]
pub fn circle_overlaps_point(center: Vec2F, radius: SimFixed, point: Vec2F) -> bool {
    point.sub_sat(center).hypot_floor() <= radius
}

/// Deterministic Q32.32 slab test; returns `true` if segment `[p0, p1]` hits AABB `rect`.
pub fn query_segment_aabb(p0: Vec2F, p1: Vec2F, rect: &Rect) -> bool {
    let mut tmin = SimFixed::ZERO;
    let mut tmax = SimFixed::ONE;
    for (s0, s1, bmin, bmax) in [
        (p0.x, p1.x, rect.min.x, rect.max.x),
        (p0.y, p1.y, rect.min.y, rect.max.y),
    ] {
        let d = s1.sub_sat(s0);
        if d == SimFixed::ZERO {
            if s0 < bmin || s0 > bmax {
                return false;
            }
        } else {
            let t1 = bmin.sub_sat(s0).div_trunc_sat(d);
            let t2 = bmax.sub_sat(s0).div_trunc_sat(d);
            let (lo, hi) = if t1 <= t2 { (t1, t2) } else { (t2, t1) };
            if lo > tmin {
                tmin = lo;
            }
            if hi < tmax {
                tmax = hi;
            }
            if tmin > tmax {
                return false;
            }
        }
    }
    true
}

/// Mass-weighted deterministic soft separation push along `(pos_a - pos_b)`.
pub fn soft_separation_push(
    pos_a: Vec2F,
    weight_a: SimFixed,
    pos_b: Vec2F,
    weight_b: SimFixed,
    sep_radius: SimFixed,
    max_push: SimFixed,
) -> (Vec2F, Vec2F) {
    let delta = pos_a.sub_sat(pos_b);
    let dist = delta.hypot_floor();
    if dist >= sep_radius || dist == SimFixed::ZERO {
        return (Vec2F::ZERO, Vec2F::ZERO);
    }
    let overlap = sep_radius.sub_sat(dist);
    let nx = delta.x.div_trunc_sat(dist);
    let ny = delta.y.div_trunc_sat(dist);
    let total_w = weight_a.add_sat(weight_b);
    let half = SimFixed::from_raw(1_i64 << 31);
    let (share_a, share_b) = if total_w <= SimFixed::ZERO {
        (half, half)
    } else {
        (
            weight_b.div_trunc_sat(total_w),
            weight_a.div_trunc_sat(total_w),
        )
    };
    let mag_a = overlap.mul_floor_sat(share_a).min(max_push);
    let mag_b = overlap.mul_floor_sat(share_b).min(max_push);
    let push_a = Vec2F::new(nx.mul_floor_sat(mag_a), ny.mul_floor_sat(mag_a));
    let push_b = Vec2F::new(
        SimFixed::ZERO.sub_sat(nx.mul_floor_sat(mag_b)),
        SimFixed::ZERO.sub_sat(ny.mul_floor_sat(mag_b)),
    );
    (push_a, push_b)
}
