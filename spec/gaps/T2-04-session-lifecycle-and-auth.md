# GAP(T2-04): Session Token Format & Refresh Rotation

- **Scope:** Engine (`spec/engine/edge-node/wire-protocol.md`, `spec/engine/meta-platform/session-manager.md`)
- **Blocking Boids Benchmark?** No (conformance/local harnesses use test tokens)
- **Legacy Source:** `docs/6-spec-drafts/tier-2-contracts/04-session-lifecycle-and-auth.md`

## Open Questions

1. **Token Encoding & Signing:** Exact format of `AuthRequest.account_token` and `ClientControlPayload::AuthRefresh.refresh_token` (e.g., Ed25519-signed JWT vs. opaque HMAC session ticket).
2. **Edge Validation Path:** Local public-key verification vs. Meta Platform introspection cache and revocation propagation.
3. **Refresh Token Rotation:** Rotate on every refresh with single-use revocation, or fixed reuse window? Maximum chain lifetime before full re-authentication?

## Already Locked in Normative Spec

- Wire auth messages (`ClientHello`, `AuthRefresh`, `AuthResponse`, `AuthRefreshRequired`, `LogoutComplete`) are canonical in `spec/schemas/engine/client_wire.yaml`.
- Access TTL = 3600s, refresh TTL = 604800s, max concurrent sessions = 1 per account, login rate limit = 10/min, session orphan heartbeat TTL = 6s.
