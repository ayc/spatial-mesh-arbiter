# Schema Grammar & Binary Wire Rules (`META.md`)

`spec/schemas/**/*.yaml` is the **single authoritative source of truth** for all engine and game-template data types. `tools/spec-check` validates every schema file against this grammar, and `tools/spec-oracle` encodes/decodes canonical binary frames directly from these YAML definitions.

---

## 1. File Envelope

Every `.yaml` file under `spec/schemas/` MUST use **YAML 1.2** semantics (no duplicate keys, no anchors/aliases, no YAML floats, no unquoted leading-zero integers like `0100`).

Top-level keys (all REQUIRED unless marked optional):

```yaml
schema_version: 1              # Must match spec/VERSION schema_grammar_version
namespace: engine.primitives   # Dot-separated; engine.* may ONLY import engine.*
imports:                       # Optional list of relative paths to other schema files
  - ./primitives.yaml
types:                         # Ordered mapping of unique PascalCase type names
  TypeName: { ... }
```

- **Global uniqueness:** Type names MUST be unique within a namespace, and `engine.*` namespaces MUST NEVER import from `templates.*`.
- **No floating-point literals:** YAML float scalars (e.g., `0.2`, `1.5`) are **syntax errors** in schema files. Fixed-point defaults or constants MUST be written as quoted decimal strings (e.g., `"0.2"`, parsed via exact rational rounding per `ADR-0001`) or explicit raw `i64` bit integers (`q32_32_raw: 858993459`).
- **Hex IDs:** Any hex identifier (such as intent IDs or discriminants written in hex) MUST be quoted strings (`"0x0100"`) or plain base-10 integers without leading zeros (`256`).

---

## 2. Allowed Primitive & Container Types

| Type | Width / Representation | Binary Wire Encoding (`ADR-0004`) |
| :--- | :--- | :--- |
| `bool` | 1 byte | `0x00` = false, `0x01` = true (others → `MalformedFrame`) |
| `u8`, `u16`, `u32`, `u64` | 1, 2, 4, 8 bytes | Unsigned Little-Endian |
| `i32`, `i64` | 4, 8 bytes | Two's-complement signed Little-Endian |
| `q32_32` | 8 bytes | Signed `i64` LE raw bits (`1.0 == 4294967296`) |
| `uuid` | 16 bytes | Raw 16 bytes, RFC 4122 big-endian network order |
| `bytes` | Variable | `u32` LE byte length + raw bytes (MUST declare `max_len`) |
| `string` | Variable | `u32` LE byte length + valid UTF-8 bytes (MUST declare `max_len`) |
| `option<T>` | 1 + sizeof(T) | `0x00` (None) or `0x01` + encoded `T` (others → `MalformedFrame`) |
| `vec<T>` | Variable | `u32` LE count + contiguous `T` elements (MUST declare `max_len`) |
| `array<T, N>` | Fixed `N * sizeof(T)` | Contiguous `N` elements, no length prefix |
| `ordered_map<K, V>` | Variable | `u32` LE count + `(K, V)` pairs in **strictly ascending key order** (MUST declare `max_len`; unsorted or duplicate keys → `MalformedFrame`) |

**Forbidden types:** `f32`, `f64`, `usize`, `isize`, unordered `map`/`hashmap`, and generic type parameters (use `bytes` + explicit versioned game payload instead).

---

## 3. Type Kinds

Every entry under `types:` MUST declare `kind:` as one of four closed forms:

### 3.1 `newtype`
```yaml
EntityId:
  kind: newtype
  inner: u64
  doc: "Generational ID: [0 | 31-bit index | 32-bit generation] for persistent entities (bit 63 == 0); (1 << 63) | (arbiter_id << 32) | local_seq for transient actors (bit 63 == 1)."
```

### 3.2 `record` (Ordered Field List)
Fields MUST be a YAML **list** (never an unordered map) so wire field order is explicit and immune to key reordering:

```yaml
Vec2F:
  kind: record
  doc: "2D deterministic simulation coordinate."
  fields:
    - { name: x, type: q32_32 }
    - { name: y, type: q32_32 }
```
Optional field attributes: `max_len: <u32>` (REQUIRED on `string`, `bytes`, `vec<T>`, `ordered_map<K, V>`), `default: <literal>` (documentation/config only; **wire encoding ALWAYS writes every field explicitly**), `doc: <string>`.

### 3.3 `enum` (Tagged Union / Discriminated Enum)
Every enum MUST declare `tag_type: u8` or `u16` and an ordered `variants:` list where every variant has an explicit, unique integer `id`:

```yaml
GhostQuality:
  kind: enum
  tag_type: u8
  variants:
    - { id: 0, name: Healthy }
    - { id: 1, name: Degraded }
```
Variants with data include an ordered `fields:` list (encoded immediately after the tag, identically to a `record`):

```yaml
CollisionGeometry:
  kind: enum
  tag_type: u8
  variants:
    - id: 0
      name: Circle
      fields:
        - { name: radius, type: q32_32 }
```

### 3.4 `const_group` (Named Constants)
```yaml
LedgerLimits:
  kind: const_group
  type: u64
  values:
    - { name: MAX_EVENT_AGE_TICKS, value: 60 }
```

---

## 4. Top-Level Wire Frame & Malformed-Input Rules

Any top-level message transmitted across process boundaries is framed as:
```text
[wire_version: u16 LE][msg_type: u16 LE][payload_len: u32 LE][payload: bytes(payload_len)]
```
Decoders MUST reject frames deterministically with `MalformedFrame` / `UnsupportedVersion` / `UnknownMessageType` if:
1. `wire_version` is unsupported or `payload_len` exceeds the transport limit (64 KiB for Client↔Edge WS).
2. Decoded payload leaves unexpected trailing bytes or truncates before the last field.
3. Any `vec`, `bytes`, `string`, or `ordered_map` exceeds its schema `max_len`.
4. Any `bool` or `option` tag is not `0x00`/`0x01`, any `enum` discriminant is unknown, any `string` is invalid UTF-8, or any `ordered_map` has unsorted/duplicate keys.
