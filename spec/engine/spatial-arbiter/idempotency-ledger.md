# Bounded Event Idempotency Ledger

- **Status:** Normative (Phase 1 Pilot)
- **Invariants:** `DET-01`, `DET-02`, `DET-03`, `MEM-01`, `MEM-02`, `NET-03`
- **Referenced Schemas:** [`LedgerInsertResult` / `MAX_EVENT_AGE_TICKS`](../../schemas/engine/primitives.yaml), [`BootConfig.idempotency_bucket_capacity`](../../schemas/engine/config.yaml)
- **Golden Vectors:** [`conformance/vectors/idempotency_ledger.json`](../../../conformance/vectors/idempotency_ledger.json)

---

## 1. Purpose

Intra-mesh reliable UDP (`RUDP`) guarantees at-least-once delivery across cell seams, retries, handoff windows, and sibling merges. `EventIdempotencyLedger` prevents duplicate application of cross-boundary relays, impacts (`opaque_relays`), `ActionProposal` discrete actions, `SpawnEntity`, `EdgeNodeDead`, and `GameMetaCommand` events while enforcing bounded per-Arbiter memory (`MEM-01`) and fail-closed overflow protection (`MEM-02`).

Because the engine is game-blind (`BOUND-01`), the ledger stores only deduplication keys `(impact_id: uuid, target_id: EntityId)` plus a 2-byte injective `outcome_code: u16` (`0` = Accepted, `1..=255` = Engine `RejectReason` discriminant + `1`, `0x0100..=0xFFFF` = Game-plugin `ActionRejection.reason_code` returned verbatim — callers MUST emit plugin codes directly in `0x0100..=0xFFFF`) indexed by `impact_tick: u64`—never game payloads. For `SpawnEntity`, `GameMetaCommand`, and `EdgeNodeDead`, see `EventDedupeRing` (§4.2) keyed strictly by `event_id` with bounded `issued_tick` skew + replay horizon and transferable `EventDedupeEntry` export/import.

---

## 2. Structure & Configuration

| Parameter / Field | Source | Default | Meaning |
| :--- | :--- | :--- | :--- |
| `MAX_EVENT_AGE_TICKS` | `LedgerLimits` in [`primitives.yaml`](../../schemas/engine/primitives.yaml) | `60` | Fixed ring horizon (1 second at 60Hz). |
| `idempotency_bucket_capacity` | `BootConfig` in [`config.yaml`](../../schemas/engine/config.yaml) | `8192` | Maximum distinct keys per tick bucket; boot validation MUST enforce `1 <= idempotency_bucket_capacity <= 8192` (matching `LedgerBucketSnapshot.entries` `max_len: 8192`). |
| `buckets[0..60]` | Runtime ring | Empty | Fixed array of `MAX_EVENT_AGE_TICKS` buckets; each holds `entries` (ordered unique set of `(impact_id, target_id)`) and `saturated_fail_closed: bool`. |
| `active_key_index` | Bounded O(1) index (`<= 75 * 8192`) | Empty | Horizon-wide secondary index mapping `(event_id, entity_id) -> (bucket_tick, outcome_code)` across all `60` active ring buckets **plus up to `15` future-skew `deferred_buckets`**; pruned atomically whenever a bucket clears on rotation or clock jump. |
| `deferred_buckets` | Bounded map (`<= 15` future ticks) | Empty | Future-tick import staging map `tick -> BoundedBucket` (each capped at `idempotency_bucket_capacity` entries + `saturated_fail_closed: bool`, `MEM-01`); entries are indexed into `active_key_index` immediately upon import so cross-tick retries during the future-skew window never double-execute. |
| `entity_saturation_latches` | Ordered map (`EntityId -> u64`) | Empty | Per-entity fail-closed expiry tick (`expires_at_tick`) installed on saturated single-entity handoff without latching global Arbiter buckets. |
| `merge_overflow_latch_expires_at_tick` | `option<u64>` | `None` | Horizon-wide fail-closed expiry tick (`max(existing, bucket_tick + MAX_EVENT_AGE_TICKS)`) installed strictly on cell-merge bucket overflow or `source_saturated` import (`latch_on_overflow = true`, never single-entity handoffs), protecting cross-tick `ActionProposal` retries (which hash to `current_tick`) against dropped keys until `bucket_tick + 60`. |
| `overflow_drop_count` | Telemetry counter (`u64`) | `0` | Incremented on each live `try_record` returning `Overflow`. |
| `merge_overflow_drop_count` | Telemetry counter (`u64`) | `0` | Incremented on each merge-imported key returning `Overflow`. |

Outcomes use `LedgerInsertResult` from [`primitives.yaml`](../../schemas/engine/primitives.yaml):

- `Inserted` (`0`) — Key was absent and stored; caller MAY apply or relay the event exactly once.
- `Duplicate` (`1`) — Key was already present; caller MUST suppress re-application without incrementing overflow counters.
- `Overflow` (`2`) — Bucket is saturated or at capacity for a new key; caller MUST fail closed (drop application/relay) and increment overflow telemetry.

---

## 3. Core Operations

### 3.1 Ring Slot Indexing & Discard Horizon

Every event carrying `impact_tick` maps to a ring slot via modulo arithmetic:

```text
idx = impact_tick % MAX_EVENT_AGE_TICKS
```

Before touching the ring, the Arbiter enforces BOTH the age discard horizon and the causal future-skew guard:

```text
const MAX_FUTURE_SKEW_TICKS: u64 = 15

// 1. Future-tick guard (prevents ring slot collision & receiver-lag double-apply):
if impact_tick > current_tick:
    if impact_tick - current_tick > MAX_FUTURE_SKEW_TICKS:
        return Expired   // Reject excessive future clock skew
    return DeferUntilTick(impact_tick)   // Hold in bounded stale buffer until current_tick >= impact_tick

// 2. Age discard horizon (impact_tick <= current_tick guaranteed here):
if current_tick - impact_tick >= MAX_EVENT_AGE_TICKS:
    return Expired   // Reject before inspecting or mutating any bucket
```

Deferring slightly ahead events (`0 < impact_tick - current_tick <= 15`) until `current_tick >= impact_tick` guarantees `impact_tick <= current_tick` at every ledger insertion. Therefore `ring[impact_tick % 60]` NEVER collides with a future tick and `on_tick_start(current_tick)` NEVER wipes a live key inserted early by a lagging receiver. An `Expired` event is silently rejected from application (it MUST NOT enter the ledger or invoke game-plugin callbacks).

### 3.2 Tick Step 0: Slot Rotation (`on_tick_start`)

At the very beginning of every 60Hz tick (Step 0, prior to draining `internal_inbox`), the Arbiter rotates and resets the slot expiring at `current_tick`:

```text
function on_tick_start(ledger, current_tick: u64):
    idx = current_tick % MAX_EVENT_AGE_TICKS
    for key in ledger.buckets[idx].entries:
        remove key from ledger.active_key_index if ledger.active_key_index[key].bucket_tick % MAX_EVENT_AGE_TICKS == idx
    ledger.buckets[idx].entries.clear()
    ledger.buckets[idx].saturated_fail_closed = false
    // Prune expired per-entity handoff saturation latches and merge overflow latch
    remove all (eid, expires_at) from ledger.entity_saturation_latches where expires_at <= current_tick
    if ledger.merge_overflow_latch_expires_at_tick != None and current_tick >= ledger.merge_overflow_latch_expires_at_tick:
        ledger.merge_overflow_latch_expires_at_tick = None
    // Drain any bounded deferred future-tick imports that are now due (never wiped by clear above)
    for tick in ascending(keys(ledger.deferred_buckets)) where tick <= current_tick:
        staged = ledger.deferred_buckets.pop(tick)
        merge_bucket_snapshot(ledger, current_tick, tick, staged.entries, staged.saturated_fail_closed)
```

Clearing `saturated_fail_closed` on slot rotation and expiring `entity_saturation_latches` after `MAX_EVENT_AGE_TICKS` ensures that a transient overload burst at tick `T` recovers automatically at tick `T + MAX_EVENT_AGE_TICKS` without operator intervention and never spreads across unrelated Arbiters. On a non-running split-child `FinalizeSplit.resume_tick` clock jump, implementations MUST explicitly clear every skipped ring bucket `(prev_tick + 1)..=resume_tick` (clearing all `60` buckets whenever `resume_tick - prev_tick >= MAX_EVENT_AGE_TICKS`) before resuming ticks so fresh impacts never collide with stale slots or return spurious `Overflow` (on Merge, the absorbing Arbiter keeps its continuous active clock uninterrupted). Note: for `ActionProposal` idempotency, the ring bucket tick is ALWAYS the executing Arbiter's **`current_tick`** (never `client_tick`).

### 3.3 Bucket Insertion Rule (`try_insert`)

Duplicate detection **MUST** precede capacity and saturation checks. Otherwise, re-evaluating an already-applied key during saturation would misclassify a known `Duplicate` as an `Overflow` metric event.

```text
function try_insert(bucket, key: (uuid, EntityId), capacity: u32, latch_on_overflow: bool = true) -> LedgerInsertResult:
    // 1. Check duplicate FIRST (even when bucket is at capacity or saturated!)
    if key in bucket.entries:
        return Duplicate

    // 2. Fail closed if already saturated or full
    if bucket.saturated_fail_closed or len(bucket.entries) >= capacity:
        if latch_on_overflow:
            bucket.saturated_fail_closed = true
        return Overflow

    // 3. Record unseen key
    bucket.entries.insert(key)
    return Inserted
```

### 3.4 Live Event Recording (`try_record`)

```text
function try_record(ledger, current_tick: u64, impact_tick: u64, key: (uuid, EntityId), outcome_code: u16 = 0) -> LedgerInsertResult | Expired | DeferUntilTick:
    if impact_tick > current_tick:
        if impact_tick - current_tick > MAX_FUTURE_SKEW_TICKS:
            return Expired
        return DeferUntilTick(impact_tick)

    if current_tick - impact_tick >= MAX_EVENT_AGE_TICKS:
        return Expired

    idx = impact_tick % MAX_EVENT_AGE_TICKS
    bucket = ledger.buckets[idx]
    (_, target_id) = key

    // 1. Horizon-wide duplicate ALWAYS beats Overflow (across active ring AND future-skew deferred_buckets!)
    if key in ledger.active_key_index:
        (btick, _) = ledger.active_key_index[key]
        if btick <= current_tick + MAX_FUTURE_SKEW_TICKS and (btick > current_tick or current_tick - btick < MAX_EVENT_AGE_TICKS):
            return Duplicate
    if key in bucket.entries:
        return Duplicate

    // 2. Per-entity handoff saturation latch (isolated strictly to target_id)
    if target_id in ledger.entity_saturation_latches and current_tick < ledger.entity_saturation_latches[target_id]:
        ledger.overflow_drop_count += 1
        return Overflow

    // 3. Horizon-wide cell-merge overflow latch (protects cross-tick ActionProposal retries against dropped keys)
    if ledger.merge_overflow_latch_expires_at_tick != None and current_tick < ledger.merge_overflow_latch_expires_at_tick:
        ledger.overflow_drop_count += 1
        return Overflow

    // 4. Bucket capacity / global bucket saturation
    result = try_insert(bucket, key, ledger.capacity)
    if result == Inserted:
        if key not in ledger.active_key_index or impact_tick >= ledger.active_key_index[key].bucket_tick:
            ledger.active_key_index[key] = (impact_tick, outcome_code)
    else if result == Overflow:
        ledger.overflow_drop_count += 1
    return result
```

**Fail-Closed Caller Contract (`MEM-02`):**

- On `Inserted`: proceed to invoke `resolve_internal_relay` or apply the impact.
- On `Duplicate`: suppress application; emit no duplicate effect.
- On `Overflow`: **MUST NOT** apply or relay the impact; for an external `ActionProposal`, emit `DownstreamPayload::ActionFailed` (`RejectReason::LedgerSaturated`, code `6`, `MEM-02`/`NET-01`). Once `saturated_fail_closed` latches `true` for a bucket, every unseen key targeting that `impact_tick` fails closed until slot rotation at `impact_tick + MAX_EVENT_AGE_TICKS`. Known keys already in `entries` still return `Duplicate`.

---

## 4. Merge-Union Rule (Combined Scenarios H + T)

During a sibling merge, the loser transfers active ring buckets plus any `deferred_buckets` (`<= 15`) as `LedgerBucketSnapshot` records ([`handoffs.yaml`](../../schemas/engine/handoffs.yaml), `max_len: 80`), each tagged with absolute `tick_bucket`, sorted `entries`, and `saturated_fail_closed`.

The winner merges each snapshot deterministically:

```text
function merge_bucket_snapshot(ledger, current_tick: u64, bucket_tick: u64, entries: ordered_list<(uuid, EntityId, u16)>, source_saturated: bool, latch_on_overflow: bool = true) -> MergeReport:
    if bucket_tick > current_tick:
        if bucket_tick - current_tick > MAX_FUTURE_SKEW_TICKS:
            return ClockSkewExceeded   // Never silently discard protective keys during Merge or Handoff!
        target = ledger.deferred_buckets.get_or_create(bucket_tick)   // Bounded future-tick staging (MEM-01)
    else if current_tick - bucket_tick >= MAX_EVENT_AGE_TICKS:
        return MergeReport(0, 0, 0, false)
    else:
        target = ledger.buckets[bucket_tick % MAX_EVENT_AGE_TICKS]

    imported = 0; duplicates = 0; overflows = 0
    for (key, outcome_code) in sort_ascending(entries):   // DET-02
        result = try_insert(target, key, ledger.capacity, latch_on_overflow)
        if result == Inserted:
            imported += 1
            // Index BOTH active ring AND deferred future-skew keys into active_key_index immediately!
            if key not in ledger.active_key_index or bucket_tick >= ledger.active_key_index[key].bucket_tick:
                ledger.active_key_index[key] = (bucket_tick, outcome_code)
        else if result == Duplicate: duplicates += 1
        else: overflows += 1; ledger.merge_overflow_drop_count += 1
    if source_saturated:
        target.saturated_fail_closed = true
    if latch_on_overflow and (overflows > 0 or source_saturated):
        ledger.merge_overflow_latch_expires_at_tick = max(ledger.merge_overflow_latch_expires_at_tick or 0, bucket_tick + MAX_EVENT_AGE_TICKS)
    return MergeReport(imported, duplicates, overflows, target.saturated_fail_closed)
```

- **Single-entity handoff export/import (`export_entity_snapshot_keys` / `import_entity_snapshot_keys`):** On **export** (`max_keys = 64`, matching `EntitySnapshot.recent_ledger_keys` `max_len: 64`), project ONLY `existing_entity_latch`, `max_omitted_impact_tick + MAX_EVENT_AGE_TICKS` (when `> 64` keys matched `entity_id`), and any active `merge_overflow_latch_expires_at_tick` (`> current_tick`) onto `EntitySnapshot.saturation_latch_expires_at_tick = max(...)` so dropped keys from a prior merge overflow or >64-key omission remain fail-closed across onward handoffs without latching unrelated receiver entities (ordinary live `try_record` bucket saturation rejects unseen keys pre-execution and does NOT project onto unrelated transferring entities). On **import**, validate **every** entry for future skew (`impact_tick - current_tick > MAX_FUTURE_SKEW_TICKS`) BEFORE mutating any state: reject at `Prepare` with `Ack { accepted: false, reject_reason: ClockSkewExceeded }`, or at `Commit` with atomic zero-mutation rollback, shadow purge + abort tombstone, and `CommitAck { status: NotCommitted }` (`entity-handoff.md` §3–§4). Otherwise call `merge_bucket_snapshot(..., source_saturated=false, latch_on_overflow=false)` preserving `outcome_code: u16` so single-entity migrations **NEVER** set or extend global `bucket.saturated_fail_closed` (`MEM-01`). Only overflowing keys contribute to `max_overflow_impact_tick` (strictly NOT `max(current_tick, max_valid_tick)`), and `source_latch_expiry > current_tick` never extends on repeat crossings without overflow:
  ```text
  max_overflow_impact_tick = max(itick for itick where rep.overflows > 0) or None
  latch_expiry = existing_entity_latch
  if source_latch_expiry != None and source_latch_expiry > current_tick:
      latch_expiry = max(latch_expiry or 0, source_latch_expiry)
  if max_overflow_impact_tick != None:
      latch_expiry = max(latch_expiry or 0, max_overflow_impact_tick + MAX_EVENT_AGE_TICKS)
  ```
- **Cached outcome lookup (`lookup_cached_outcome`):** Checked BEFORE per-entity token-bucket deduction (`ingress-and-buckets.md` §2.1 step 5). **Insertion** for `ActionProposal` selects bucket `executing_arbiter.current_tick % 60`. **Lookup** queries the horizon-wide O(1) secondary index `active_key_index: HashMap<(uuid, EntityId), (bucket_tick, outcome_code)>` (bounded by `75 * 8192`, covering all `60` active ring buckets **plus up to `15` future-skew `deferred_buckets`**, and pruned atomically on bucket rotation / clock jump), so retries arriving at `current_tick + 1..current_tick + 59` — including retries arriving while a future-skew imported entry sits in `deferred_buckets` — ALWAYS find the cached `outcome_code: u16` (`0 = Accepted`, `1..=255 = RejectReason + 1`, `0x0100..=0xFFFF = Game-plugin ActionRejection.reason_code`).

### 4.1 Merge Overflow Latch & 4.2 Transferable `EventDedupeRing`

On cell merge, two valid buckets below `capacity` may overflow their union; `latch_on_overflow=true` latches `bucket.saturated_fail_closed = true` (and preserves `source_saturated=true` even with zero unseen keys) AND advances `merge_overflow_latch_expires_at_tick = max(existing, bucket_tick + MAX_EVENT_AGE_TICKS)` so dropped keys fail closed with `Overflow` both for same-`impact_tick` relays AND for cross-tick `ActionProposal` retries hashing to `current_tick` until slot rotation at `bucket_tick + MAX_EVENT_AGE_TICKS` (while known keys in `active_key_index` still return `Duplicate`). Single-entity handoffs pass `latch_on_overflow = false` and `source_saturated = false`, so they NEVER trip `merge_overflow_latch_expires_at_tick`.

For `SpawnEntity`, `GameMetaCommand`, and `EdgeNodeDead`, Arbiter maintains a dedicated bounded transferable **`EventDedupeRing`** storing `EventDedupeEntry { event_id, entity_id, recorded_tick, issued_tick, outcome_code }` (`42` bytes per entry; `outcome_code: u16` with `0 = Accepted/Applied`, `1..=255 = Engine RejectReason or SpawnRejectReason discriminant + 1`; `EVENT_DEDUPE_CAPACITY = 8192`, `EVENT_DEDUPE_TTL_TICKS = 3600` = 60s), a global fail-closed `ring_saturation_latch_expires_at_tick: option<u64>`, and a **per-entity** map `entity_event_dedupe_latches: ordered_map<EntityId, u64>` (mirroring `entity_saturation_latches`, carried across split/merge via `SplitSnapshot`/`MergeSnapshot`/`SplitWalDelta`/`MergeWalDelta` and per-entity handoff via `EntitySnapshot.event_dedupe_latch_expires_at_tick`):
- `try_record(current_tick, issued_tick, event_id, entity_id, outcome_code = 0)`: rejects any command with `issued_tick > current_tick + MAX_FUTURE_SKEW_TICKS` (forward skew) OR `issued_tick + EVENT_DEDUPE_TTL_TICKS <= current_tick` (stale; i.e., `current_tick >= issued_tick + EVENT_DEDUPE_TTL_TICKS` on the exact TTL boundary) as `Expired` / `ClockSkewExceeded` FIRST (for `SpawnEntity`, returning `SpawnRejectReason::Expired (6)` fail-closed), evicts entries whose `expires_at_tick <= current_tick` (plus expired `entity_event_dedupe_latches`), returns `Duplicate` (with cached `outcome_code` for exact idempotent replay) if present, returns `QueueFull` (mapped to `SpawnRejectReason::Expired (6)` for `SpawnEntity`) if globally full/latched (`current_tick < ring_saturation_latch_expires_at_tick`) OR per-entity latched (`current_tick < entity_event_dedupe_latches[entity_id]`), else stores entry with `expires_at_tick = max(recorded_tick, issued_tick) + EVENT_DEDUPE_TTL_TICKS`.
- `export_for_entity(entity_id)`: exports up to `64` newest entity-scoped `EventDedupeEntry` records (preserving `issued_tick` and `outcome_code`) on `EntitySnapshot`. **Global-ring latch projection:** if `ring_saturation_latch_expires_at_tick` is active (`> current_tick`), `export_for_entity` MUST project it onto the transferring entity via **`entity_latch = max(existing_entity_latch, max_omitted_expiry_tick, ring_latch)`** (so a merge-overflowed global latch survives handoff to a receiver without latching unrelated entities on the receiver!). If zero entries overflow and neither `entity_latch` nor `ring_latch` is active, export `None`. Snapshot/merge paths export up to `8192` entries on `SplitSnapshot`/`MergeSnapshot` (`max_len: 256` per `SplitWalDelta`/`MergeWalDelta` part).
- `import_entity_entries(entity_id, entries, current_tick, entity_latch_expiry)` / `import_entries(entries, current_tick, ring_latch_expiry = None, entity_latches = None)`: **FIRST** validate every entry for future skew (`issued_tick - current_tick > MAX_FUTURE_SKEW_TICKS`) BEFORE mutating any state, returning `ClockSkewExceeded` with zero state mutation on violation (enabling atomic `Commit` rejection in `entity-handoff.md` §3–§4). Otherwise discard already-expired entries (`current_tick >= max(recorded_tick, issued_tick) + EVENT_DEDUPE_TTL_TICKS`), deduplicate existing `event_id`s, preserve FIFO expiry order by `expires_at_tick` and stored `outcome_code: u16`. On per-entity handoff (`import_entity_entries`), `entity_latch_expiry` and any per-entity capacity overflow write **strictly** to `entity_event_dedupe_latches[entity_id]` (never setting `ring_saturation_latch_expires_at_tick`!). On snapshot/merge import (`import_entries`), merge both `ring_latch_expiry` and incoming `entity_latches` (via `max` per entity), and set `ring_saturation_latch_expires_at_tick = max(existing, max_omitted_expiry_tick)` on global capacity overflow.

---

## 5. Conformance Vector Walkthrough

[`conformance/vectors/idempotency_ledger.json`](../../../conformance/vectors/idempotency_ledger.json) exercises the contract with `horizon = 60` and `bucket_capacity = 3`:

| Step | Operation | Tick / `impact_tick` | Key | Expected | Invariant Proven |
| ---: | :--- | :--- | :--- | :--- | :--- |
| 1 | `try_record` | `100` / `100` | `(…0001, 10)` | `Inserted` | First insert recorded (1/3). |
| 2 | `try_record` | `100` / `100` | `(…0001, 10)` | `Duplicate` | Duplicate suppressed. |
| 3–4 | `try_record` | `100` / `100` | `(…0002, 10)`, `(…0003, 10)` | `Inserted` | Bucket reaches capacity (3/3). |
| 5 | `try_record` | `100` / `100` | `(…0001, 10)` | `Duplicate` | **Duplicate beats Overflow** at full capacity. |
| 6 | `try_record` | `100` / `100` | `(…0004, 10)` | `Overflow` | Fail-closed latch set; unseen key dropped. |
| 7 | `try_record` | `100` / `40` | `(…0005, 10)` | `Expired` | Discard horizon (`100 - 40 >= 60`) enforced pre-ring. |
| 8–9 | `on_tick_start` + `try_record` | `160` / `160` | `(…0006, 10)` | `Inserted` | Slot `40` (`100 % 60`) cleared and recovered. |

The `merge_overflow_scenario_H_plus_T` section seeds winner tick `161` with 2 keys `(…0011, 1)` and `(…0012, 2)`, merges loser keys `(…0013, 3)` and `(…0014, 4)` in ascending order (expecting `imported=1, duplicates=0, overflows=1, saturated=true`), and verifies that replaying the dropped key `(…0014, 4)` at tick `162` returns `Overflow`.
