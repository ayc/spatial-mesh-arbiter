# ADR-0004: Canonical Binary Wire Encoding

- **Status:** Accepted
- **Date:** 2026-12-31
- **Invariants:** `DET-01`, `NET-04`, `BOUND-01`, `BOUND-02`
- **Schema Grammar:** `spec/schemas/META.md`

---

## 1. Context

Cross-process messages must interoperate byte-for-byte between independent implementations (`reference/rust/`, `reference/blood/`, Python conformance oracle, and game clients). Language-specific serializers such as Rust `bincode` leak implicit representation choices (endianness defaults, `usize` widths, enum tag sizes, map ordering, and option encoding) and cannot serve as a language-agnostic wire contract.

## 2. Decision

All cross-process binary payloads (WebSocket, TCP, RUDP, and Event Bus records) MUST use the canonical binary encoding defined below. Schema definitions in `spec/schemas/**/*.yaml` are the single source of truth for field order, integer widths, discriminants, and length bounds.

### 2.1 Endianness & Primitive Rules

- **Byte Order:** All multi-byte integers (`u16`, `u32`, `u64`, `i32`, `i64`, `q32_32`) MUST be encoded in **Little-Endian (LE)**.
- **`q32_32`:** Raw two's-complement signed `i64` LE (8 bytes), matching `ADR-0001`.
- **`NetCoord`:** Signed `i32` LE (4 bytes) quantized using the explicit shard-configured quantization scale.
- **`bool`:** 1 byte. `0x00` = false, `0x01` = true. Any other byte value MUST be rejected with `MalformedFrame`.
- **`uuid`:** 16 raw bytes in RFC 4122 big-endian network byte order (no length prefix).
- **Floating Point:** Strictly forbidden (`DET-01`).

### 2.2 Container, Record & Enum Rules

- **`option<T>`:** 1-byte tag (`0x00` = None, `0x01` = Some followed immediately by encoded `T`). Any other tag value MUST be rejected with `MalformedFrame`.
- **`bytes`:** `u32` LE byte length prefix + raw bytes. Length MUST NOT exceed the schema's declared `max_len`.
- **`string`:** `u32` LE byte length prefix + UTF-8 bytes. Invalid UTF-8 or length exceeding schema `max_len` MUST be rejected with `MalformedFrame`.
- **`vec<T>`:** `u32` LE element count + contiguous encoded elements in sequence order. Count MUST NOT exceed schema `max_len`.
- **`array<T, N>`:** Exactly `N` contiguous encoded elements with no length prefix.
- **`ordered_map<K, V>`:** `u32` LE entry count + `(K, V)` pairs sorted in **strictly ascending key order**. Count exceeding `max_len`, duplicate keys, or out-of-order keys MUST be rejected with `MalformedFrame`.
- **`record`:** Fields encoded consecutively in the exact list order declared in YAML. No implicit padding, alignment bytes, field tags, or omitted default fields are permitted.
- **`enum`:** Explicit `u8` or `u16` LE discriminant (as declared by `tag_type` in YAML), followed immediately by the variant's declared payload fields in order. Unknown discriminants MUST be rejected with `MalformedFrame`.

### 2.3 Outer Envelope & Frame Limits

Every top-level cross-process wire message MUST be wrapped in the canonical envelope:

```text
[wire_version: u16 LE][msg_type: u16 LE][payload_len: u32 LE][payload_bytes]
```

- **Canonical `msg_type` registry:** All valid top-level `msg_type: u16` values are registered in `WireMessageType` (`spec/schemas/engine/envelopes.yaml`). Decoders MUST reject any `msg_type` not present in `WireMessageType` with `UnknownMessageType`.
- **Client ↔ Edge WebSocket limit:** Total frame size MUST NOT exceed **64 KiB (`65536` bytes)**.
- **Header integrity:** `payload_len` MUST equal the exact byte length of `payload_bytes`.

### 2.4 Forward Compatibility & Strict Rejection

Decoders MUST fail deterministically rather than ignoring invalid input or guessing defaults:

- Unsupported `wire_version` MUST fail with `UnsupportedVersion`.
- Unrecognized `msg_type` MUST fail with `UnknownMessageType`.
- Truncated input, leftover trailing bytes inside a strict record, invalid `bool`/`option` tags, unknown `enum` discriminants, invalid UTF-8, unsorted/duplicate `ordered_map` keys, or `max_len` violations MUST fail with `MalformedFrame`.
- **Opaque game extensions (`BOUND-01`):** Every non-empty engine-carried game payload (`game_ext`, `game_ext_delta`, `game_payload`, `relay_payload`, `event_payload`, `game_meta_payload`) MUST begin with a 2-byte `game_schema_version: u16` LE prefix followed by the template-defined canonical binary bytes. Engine nodes validate outer `max_len` bounds and forward blobs verbatim without decoding game-specific schemas; game templates MUST reject unsupported `game_schema_version` values deterministically (for example, engine `wire_protocol_version = 11` rejects v10 and older engine frames, and ARPG `game_schema_version = 7` rejects v6 and older game payloads). An empty (`0`-byte) `bytes` field is permitted only where a template explicitly specifies no extension payload (e.g., stateless observer deltas).

## 3. Consequences

- `tools/spec-oracle` can generate golden byte vectors directly from `spec/schemas/**/*.yaml` for every runtime to test against under the `wire` conformance profile.
- Encoders always write canonical bytes, ensuring HMAC verification (`ADR-0006`) and replay digests are identical across languages.
- Schema changes that alter field layout, discriminant IDs, or container bounds require bumping `wire_protocol_version` (engine) or `game_schema_version` (game template).

## 4. Retired Terms

`tools/spec-check` MUST flag the following terms in normative `spec/` documents outside `spec/decisions/`:

- `bincode` — Retired from `spec/` as a wire format. `bincode` remains legal inside `reference/rust/` **only** for private process-local state and MUST NOT be used for cross-language wire frames or Event Bus payloads.
