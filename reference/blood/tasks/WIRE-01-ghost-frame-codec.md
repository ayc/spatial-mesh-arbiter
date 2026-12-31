---
id: WIRE-01
profile: wire
depends_on: ["CORE-01"]
blocked_by: []
invariants: ["DET-01", "NET-03", "NET-04"]
read:
  - AGENTS.md
  - reference/blood/PROFILE.md
  - spec/schemas/META.md
  - spec/schemas/engine/primitives.yaml
  - spec/decisions/0004-canonical-binary-wire-encoding.md
  - spec/decisions/0006-transport-and-spec-versioning.md
  - conformance/vectors/wire_frames/pilot_frames.json
write:
  - reference/blood/src/wire/codec.blood
  - reference/blood/src/wire/rudp_auth.blood
verify: "blood test reference/blood/tests/wire_pilot_test.blood && python3 tools/spec-check/check.py"
---

# WIRE-01 (Blood): Canonical LE Codec & 63-Byte RUDP GhostUpdate Frame

## Goal

Implement canonical little-endian binary encoding/decoding (`ADR-0004`) and the authenticated 63-byte intra-mesh RUDP datagram header (`ADR-0006`) for `Vec2F`, `DilationConfig`, `CollisionGeometry`, and `GhostUpdate`.

## Acceptance Criteria

1. **Canonical Wire Bytes:** `codec.blood` encodes/decodes all `valid_records` (`Vec2F`, `DilationConfig`, `CollisionGeometry`, `GhostUpdate`) to byte-identical hex matching `conformance/vectors/wire_frames/pilot_frames.json`.
2. **Authenticated 63-Byte RUDP (`NET-03`):** `rudp_auth.blood` builds and verifies the 63-byte `MeshAuthHeader` + `ADR-0004` outer envelope (`[wire_version: u16][msg_type: u16][payload_len: u32]`) with constant-time `HMAC-SHA256(key, header[0..31] || envelope)`, matching `authenticated_rudp_ghost_update` (`envelope_hex`, `expected_hmac_tag_hex`, `full_datagram_hex`).
3. **Deterministic Malformed Rejection (`NET-04`):** Decoders use explicit `fails { WireError }` (never runtime `requires`/`ensures` traps) and reject all `malformed_records` (invalid `bool`/`option` bytes, unknown enum discriminant, truncated input, trailing bytes, `max_len` violations, bad HMAC) with `MalformedFrame`.

## Stop Rule

If a schema field order, `max_len`, or HMAC/SHA-256 stdlib primitive is missing or contradicts `pilot_frames.json`, **STOP** and report a `GAP(...)` or Blood stdlib blocker.
