//! Canonical Little-Endian binary codec (`META.md`, `ADR-0004`).

use std::collections::BTreeMap;
use std::fmt;

use mesh_core::{CollisionGeometry, DilationConfig, EntityId, NetCoord, NetVec2, Rect, SimFixed, Vec2F};
use uuid::Uuid;

/// Deterministic wire decode error (`META.md` §4, `ADR-0004` §2.4).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum WireDecodeError {
    MalformedFrame(&'static str),
    UnsupportedVersion(u16),
    UnknownMessageType(u16),
}

impl fmt::Display for WireDecodeError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::MalformedFrame(msg) => write!(f, "malformed frame: {msg}"),
            Self::UnsupportedVersion(v) => write!(f, "unsupported wire version: {v}"),
            Self::UnknownMessageType(t) => write!(f, "unknown message type: {t}"),
        }
    }
}

impl std::error::Error for WireDecodeError {}

/// Append-only canonical Little-Endian encoder.
#[derive(Debug, Default, Clone)]
pub struct Encoder {
    buf: Vec<u8>,
}

impl Encoder {
    #[inline]
    pub fn new() -> Self {
        Self { buf: Vec::new() }
    }

    #[inline]
    pub fn with_capacity(cap: usize) -> Self {
        Self {
            buf: Vec::with_capacity(cap),
        }
    }

    #[inline]
    pub fn as_bytes(&self) -> &[u8] {
        &self.buf
    }

    #[inline]
    pub fn into_bytes(self) -> Vec<u8> {
        self.buf
    }

    #[inline]
    pub fn write_bool(&mut self, v: bool) {
        self.buf.push(if v { 0x01 } else { 0x00 });
    }

    #[inline]
    pub fn write_u8(&mut self, v: u8) {
        self.buf.push(v);
    }

    #[inline]
    pub fn write_u16(&mut self, v: u16) {
        self.buf.extend_from_slice(&v.to_le_bytes());
    }

    #[inline]
    pub fn write_u32(&mut self, v: u32) {
        self.buf.extend_from_slice(&v.to_le_bytes());
    }

    #[inline]
    pub fn write_u64(&mut self, v: u64) {
        self.buf.extend_from_slice(&v.to_le_bytes());
    }

    #[inline]
    pub fn write_i32(&mut self, v: i32) {
        self.buf.extend_from_slice(&v.to_le_bytes());
    }

    #[inline]
    pub fn write_i64(&mut self, v: i64) {
        self.buf.extend_from_slice(&v.to_le_bytes());
    }

    #[inline]
    pub fn write_raw_bytes(&mut self, bytes: &[u8]) {
        self.buf.extend_from_slice(bytes);
    }

    #[inline]
    pub fn write_len(&mut self, len: usize) {
        let len_u32 = u32::try_from(len).expect("wire container length exceeds u32::MAX");
        self.write_u32(len_u32);
    }

    #[inline]
    pub fn write_bytes(&mut self, bytes: &[u8]) {
        self.write_len(bytes.len());
        self.write_raw_bytes(bytes);
    }

    #[inline]
    pub fn write_string(&mut self, s: &str) {
        self.write_bytes(s.as_bytes());
    }

    #[inline]
    pub fn write_vec<T: Encode>(&mut self, items: &[T]) {
        self.write_len(items.len());
        for item in items {
            item.encode(self);
        }
    }

    #[inline]
    pub fn write_option<T: Encode>(&mut self, opt: &Option<T>) {
        match opt {
            None => self.write_u8(0x00),
            Some(v) => {
                self.write_u8(0x01);
                v.encode(self);
            }
        }
    }

    #[inline]
    pub fn write_option_bytes(&mut self, opt: &Option<Vec<u8>>) {
        match opt {
            None => self.write_u8(0x00),
            Some(bytes) => {
                self.write_u8(0x01);
                self.write_bytes(bytes);
            }
        }
    }

    #[inline]
    pub fn write_ordered_map<K: Encode + Ord, V: Encode>(&mut self, map: &BTreeMap<K, V>) {
        self.write_len(map.len());
        for (k, v) in map {
            k.encode(self);
            v.encode(self);
        }
    }
}

/// Strict bounds-checked Little-Endian cursor decoder.
#[derive(Debug, Clone)]
pub struct Decoder<'a> {
    input: &'a [u8],
    pos: usize,
}

impl<'a> Decoder<'a> {
    #[inline]
    pub fn new(input: &'a [u8]) -> Self {
        Self { input, pos: 0 }
    }

    #[inline]
    pub fn remaining(&self) -> &'a [u8] {
        &self.input[self.pos..]
    }

    #[inline]
    pub fn is_empty(&self) -> bool {
        self.pos >= self.input.len()
    }

    #[inline]
    pub fn read_raw_bytes(&mut self, len: usize) -> Result<&'a [u8], WireDecodeError> {
        let end = self
            .pos
            .checked_add(len)
            .ok_or(WireDecodeError::MalformedFrame("length overflow"))?;
        if end > self.input.len() {
            return Err(WireDecodeError::MalformedFrame("truncated input"));
        }
        let slice = &self.input[self.pos..end];
        self.pos = end;
        Ok(slice)
    }

    #[inline]
    pub fn read_array<const N: usize>(&mut self) -> Result<[u8; N], WireDecodeError> {
        let slice = self.read_raw_bytes(N)?;
        let mut out = [0u8; N];
        out.copy_from_slice(slice);
        Ok(out)
    }

    #[inline]
    pub fn read_u8(&mut self) -> Result<u8, WireDecodeError> {
        Ok(self.read_array::<1>()?[0])
    }

    #[inline]
    pub fn read_bool(&mut self) -> Result<bool, WireDecodeError> {
        match self.read_u8()? {
            0x00 => Ok(false),
            0x01 => Ok(true),
            _ => Err(WireDecodeError::MalformedFrame("invalid bool byte")),
        }
    }

    #[inline]
    pub fn read_u16(&mut self) -> Result<u16, WireDecodeError> {
        Ok(u16::from_le_bytes(self.read_array::<2>()?))
    }

    #[inline]
    pub fn read_u32(&mut self) -> Result<u32, WireDecodeError> {
        Ok(u32::from_le_bytes(self.read_array::<4>()?))
    }

    #[inline]
    pub fn read_u64(&mut self) -> Result<u64, WireDecodeError> {
        Ok(u64::from_le_bytes(self.read_array::<8>()?))
    }

    #[inline]
    pub fn read_i32(&mut self) -> Result<i32, WireDecodeError> {
        Ok(i32::from_le_bytes(self.read_array::<4>()?))
    }

    #[inline]
    pub fn read_i64(&mut self) -> Result<i64, WireDecodeError> {
        Ok(i64::from_le_bytes(self.read_array::<8>()?))
    }

    #[inline]
    pub fn read_len(&mut self, max_len: usize) -> Result<usize, WireDecodeError> {
        let raw = self.read_u32()?;
        let len = usize::try_from(raw)
            .map_err(|_| WireDecodeError::MalformedFrame("length exceeds platform usize"))?;
        if len > max_len {
            return Err(WireDecodeError::MalformedFrame("length exceeds schema max_len"));
        }
        Ok(len)
    }

    #[inline]
    pub fn read_bytes(&mut self, max_len: usize) -> Result<Vec<u8>, WireDecodeError> {
        let len = self.read_len(max_len)?;
        Ok(self.read_raw_bytes(len)?.to_vec())
    }

    #[inline]
    pub fn read_string(&mut self, max_len: usize) -> Result<String, WireDecodeError> {
        let len = self.read_len(max_len)?;
        let raw = self.read_raw_bytes(len)?;
        let s = std::str::from_utf8(raw)
            .map_err(|_| WireDecodeError::MalformedFrame("invalid utf-8 string"))?;
        Ok(s.to_owned())
    }

    #[inline]
    pub fn read_vec<T: Decode>(&mut self, max_len: usize) -> Result<Vec<T>, WireDecodeError> {
        let count = self.read_len(max_len)?;
        let mut out = Vec::with_capacity(count.min(self.remaining().len()));
        for _ in 0..count {
            out.push(T::decode(self)?);
        }
        Ok(out)
    }

    #[inline]
    pub fn read_option<T: Decode>(&mut self) -> Result<Option<T>, WireDecodeError> {
        match self.read_u8()? {
            0x00 => Ok(None),
            0x01 => Ok(Some(T::decode(self)?)),
            _ => Err(WireDecodeError::MalformedFrame("invalid option tag")),
        }
    }

    #[inline]
    pub fn read_option_bytes(&mut self, max_len: usize) -> Result<Option<Vec<u8>>, WireDecodeError> {
        match self.read_u8()? {
            0x00 => Ok(None),
            0x01 => Ok(Some(self.read_bytes(max_len)?)),
            _ => Err(WireDecodeError::MalformedFrame("invalid option tag")),
        }
    }

    /// Reads an `ordered_map<K, V>` enforcing `count <= max_len` and strictly ascending key order.
    pub fn read_ordered_map<K: Decode + Ord, V: Decode>(
        &mut self,
        max_len: usize,
    ) -> Result<BTreeMap<K, V>, WireDecodeError> {
        let count = self.read_len(max_len)?;
        let mut map: BTreeMap<K, V> = BTreeMap::new();
        for _ in 0..count {
            let key = K::decode(self)?;
            if let Some((prev, _)) = map.last_key_value() {
                if key <= *prev {
                    return Err(WireDecodeError::MalformedFrame(
                        "ordered_map keys must be strictly ascending",
                    ));
                }
            }
            let value = V::decode(self)?;
            map.insert(key, value);
        }
        Ok(map)
    }

    #[inline]
    pub fn finish(self) -> Result<(), WireDecodeError> {
        if self.is_empty() {
            Ok(())
        } else {
            Err(WireDecodeError::MalformedFrame("unexpected trailing bytes"))
        }
    }
}

/// Canonical binary encoder trait (`ADR-0004`).
pub trait Encode {
    fn encode(&self, enc: &mut Encoder);
}

/// Strict canonical binary decoder trait (`ADR-0004`).
pub trait Decode: Sized {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError>;
}

/// Convenience helper: encodes `value` into a freshly allocated canonical byte vector.
pub fn encode_to_vec<T: Encode>(value: &T) -> Vec<u8> {
    let mut enc = Encoder::new();
    value.encode(&mut enc);
    enc.into_bytes()
}

/// Strict top-level record decode: rejects truncated inputs and any trailing bytes.
pub fn decode_strict<T: Decode>(bytes: &[u8]) -> Result<T, WireDecodeError> {
    let mut dec = Decoder::new(bytes);
    let value = T::decode(&mut dec)?;
    dec.finish()?;
    Ok(value)
}

// --- Primitive implementations ---

impl Encode for bool {
    #[inline]
    fn encode(&self, enc: &mut Encoder) {
        enc.write_bool(*self);
    }
}

impl Decode for bool {
    #[inline]
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        dec.read_bool()
    }
}

impl Encode for u8 {
    #[inline]
    fn encode(&self, enc: &mut Encoder) {
        enc.write_u8(*self);
    }
}

impl Decode for u8 {
    #[inline]
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        dec.read_u8()
    }
}

impl Encode for u16 {
    #[inline]
    fn encode(&self, enc: &mut Encoder) {
        enc.write_u16(*self);
    }
}

impl Decode for u16 {
    #[inline]
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        dec.read_u16()
    }
}

impl Encode for u32 {
    #[inline]
    fn encode(&self, enc: &mut Encoder) {
        enc.write_u32(*self);
    }
}

impl Decode for u32 {
    #[inline]
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        dec.read_u32()
    }
}

impl Encode for u64 {
    #[inline]
    fn encode(&self, enc: &mut Encoder) {
        enc.write_u64(*self);
    }
}

impl Decode for u64 {
    #[inline]
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        dec.read_u64()
    }
}

impl Encode for i32 {
    #[inline]
    fn encode(&self, enc: &mut Encoder) {
        enc.write_i32(*self);
    }
}

impl Decode for i32 {
    #[inline]
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        dec.read_i32()
    }
}

impl Encode for i64 {
    #[inline]
    fn encode(&self, enc: &mut Encoder) {
        enc.write_i64(*self);
    }
}

impl Decode for i64 {
    #[inline]
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        dec.read_i64()
    }
}

impl<const N: usize> Encode for [u8; N] {
    #[inline]
    fn encode(&self, enc: &mut Encoder) {
        enc.write_raw_bytes(self);
    }
}

impl<const N: usize> Decode for [u8; N] {
    #[inline]
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        dec.read_array::<N>()
    }
}

impl Encode for Uuid {
    #[inline]
    fn encode(&self, enc: &mut Encoder) {
        enc.write_raw_bytes(self.as_bytes());
    }
}

impl Decode for Uuid {
    #[inline]
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Uuid::from_bytes(dec.read_array::<16>()?))
    }
}

impl<T: Encode> Encode for Option<T> {
    #[inline]
    fn encode(&self, enc: &mut Encoder) {
        enc.write_option(self);
    }
}

impl<T: Decode> Decode for Option<T> {
    #[inline]
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        dec.read_option()
    }
}

// --- `mesh-core` shared types ---

impl Encode for SimFixed {
    #[inline]
    fn encode(&self, enc: &mut Encoder) {
        enc.write_i64(self.raw());
    }
}

impl Decode for SimFixed {
    #[inline]
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(SimFixed::from_raw(dec.read_i64()?))
    }
}

impl Encode for EntityId {
    #[inline]
    fn encode(&self, enc: &mut Encoder) {
        enc.write_u64(self.0);
    }
}

impl Decode for EntityId {
    #[inline]
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(EntityId(dec.read_u64()?))
    }
}

impl Encode for NetCoord {
    #[inline]
    fn encode(&self, enc: &mut Encoder) {
        enc.write_i32(self.0);
    }
}

impl Decode for NetCoord {
    #[inline]
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(NetCoord(dec.read_i32()?))
    }
}

impl Encode for NetVec2 {
    #[inline]
    fn encode(&self, enc: &mut Encoder) {
        self.x.encode(enc);
        self.y.encode(enc);
    }
}

impl Decode for NetVec2 {
    #[inline]
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            x: NetCoord::decode(dec)?,
            y: NetCoord::decode(dec)?,
        })
    }
}

impl Encode for Vec2F {
    #[inline]
    fn encode(&self, enc: &mut Encoder) {
        self.x.encode(enc);
        self.y.encode(enc);
    }
}

impl Decode for Vec2F {
    #[inline]
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            x: SimFixed::decode(dec)?,
            y: SimFixed::decode(dec)?,
        })
    }
}

impl Encode for Rect {
    #[inline]
    fn encode(&self, enc: &mut Encoder) {
        self.min.encode(enc);
        self.max.encode(enc);
    }
}

impl Decode for Rect {
    #[inline]
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            min: Vec2F::decode(dec)?,
            max: Vec2F::decode(dec)?,
        })
    }
}

impl Encode for CollisionGeometry {
    fn encode(&self, enc: &mut Encoder) {
        match self {
            Self::Circle { radius } => {
                enc.write_u8(0);
                radius.encode(enc);
            }
            Self::Cone {
                radius,
                angle_degrees,
                direction,
            } => {
                enc.write_u8(1);
                radius.encode(enc);
                angle_degrees.encode(enc);
                direction.encode(enc);
            }
            Self::Box {
                width,
                length,
                rotation,
            } => {
                enc.write_u8(2);
                width.encode(enc);
                length.encode(enc);
                rotation.encode(enc);
            }
        }
    }
}

impl Decode for CollisionGeometry {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        match dec.read_u8()? {
            0 => Ok(Self::Circle {
                radius: SimFixed::decode(dec)?,
            }),
            1 => Ok(Self::Cone {
                radius: SimFixed::decode(dec)?,
                angle_degrees: SimFixed::decode(dec)?,
                direction: Vec2F::decode(dec)?,
            }),
            2 => Ok(Self::Box {
                width: SimFixed::decode(dec)?,
                length: SimFixed::decode(dec)?,
                rotation: SimFixed::decode(dec)?,
            }),
            _ => Err(WireDecodeError::MalformedFrame(
                "unknown CollisionGeometry discriminant",
            )),
        }
    }
}

impl Encode for DilationConfig {
    fn encode(&self, enc: &mut Encoder) {
        enc.write_u32(self.safe_entity_threshold);
        enc.write_u32(self.critical_entity_threshold);
        self.minimum_dilation_factor.encode(enc);
        enc.write_u8(self.curve_exponent);
        self.cross_boundary_blend_width_meters.encode(enc);
    }
}

impl Decode for DilationConfig {
    fn decode(dec: &mut Decoder<'_>) -> Result<Self, WireDecodeError> {
        Ok(Self {
            safe_entity_threshold: dec.read_u32()?,
            critical_entity_threshold: dec.read_u32()?,
            minimum_dilation_factor: SimFixed::decode(dec)?,
            curve_exponent: dec.read_u8()?,
            cross_boundary_blend_width_meters: SimFixed::decode(dec)?,
        })
    }
}
