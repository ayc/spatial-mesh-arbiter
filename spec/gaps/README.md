# Open Specification Gaps

**Rule:** A gap is open **if and only if** its file exists in this directory (`spec/gaps/<ID>-<slug>.md`).

- Implementation agents MUST NEVER implement from a gap file.
- Every unresolved spot in `spec/` carries a `GAP(<ID>)` marker verified by `tools/spec-check`.
- Closing a gap updates the canonical schema/spec + conformance vectors, removes all `GAP(<ID>)` markers, and deletes the gap file in the same PR.
