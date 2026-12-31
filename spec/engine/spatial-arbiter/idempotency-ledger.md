# Bounded Event Idempotency Ledger

- **Status:** Normative (Phase 1 Pilot)
- **Invariants:** `DET-01`, `DET-02`, `DET-03`, `MEM-01`, `MEM-02`, `NET-03`
- **Referenced Schemas:** [`LedgerInsertResult` / `MAX_EVENT_AGE_TICKS`](../../schemas/engine/primitives.yaml), [`BootConfig.idempotency_bucket_capacity`](../../schemas/engine/config.yaml)
- **Golden Vectors:** [`conformance/vectors/idempotency_ledger.json`](../../../conformance/vectors/idempotency_ledger.json)

---

## 1. Purpose

Intra-mesh reliable UDP (`RUDP`) guarantees at-least-once delivery across cell seams, retries, handoff windows, and sibling merges. `EventIdempotencyLedger` prevents duplicate application of cross-boundary relays and impacts (`opaque_relays` / `ImpactEvent`) while enforcing strictly bounded per-Arbiter memory (`MEM-01`) and fail-closed overflow protection (`MEM-02`).

Because the engine is game-blind (`BOUND-01`), the ledger stores only deduplication keys `(impact_id: uuid, target_id: EntityId)` indexed by `impact_tick: u64`—never game payloads or outcome data.

---

## 2. Structure & Configuration

| Parameter / Field | Source | Default | Meaning |
| :--- | :--- | :--- | :--- |
| `MAX_EVENT_AGE_TICKS` | `LedgerLimits` in [`primitives.yaml`](../../schemas/engine/primitives.yaml) | `60` | Fixed ring horizon (1 second at 60Hz). |
| `idempotency_bucket_capacity` | `BootConfig` in [`config.yaml`](../../schemas/engine/config.yaml) | `8192` | Maximum distinct keys stored in any single tick bucket. |
| `buckets[0..60]` | Runtime ring | Empty | Fixed array of `MAX_EVENT_AGE_TICKS` buckets; each holds `entries` (ordered unique set of `(impact_id, target_id)`) and `saturated_fail_closed: bool`. |
| `deferred_buckets` | Bounded map (`<= 15` future ticks) | Empty | Future-tick import staging map `tick -> BoundedBucket` (each capped at `idempotency_bucket_capacity` entries + `saturated_fail_closed: bool`, `MEM-01`). |
| `entity_saturation_latches` | Ordered map (`EntityId -> u64`) | Empty | Per-entity fail-closed expiry tick (`expires_at_tick`) installed on saturated single-entity handoff without latching global Arbiter buckets. |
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
    ledger.buckets[idx].entries.clear()
    ledger.buckets[idx].saturated_fail_closed = false
    // Prune expired per-entity handoff saturation latches
    remove all (eid, expires_at) from ledger.entity_saturation_latches where expires_at <= current_tick
    // Drain any bounded deferred future-tick imports that are now due (never wiped by clear above)
    for tick in ascending(keys(ledger.deferred_buckets)) where tick <= current_tick:
        staged = ledger.deferred_buckets.pop(tick)
        merge_bucket_snapshot(ledger, current_tick, tick, staged.entries, staged.saturated_fail_closed)
```

Clearing `saturated_fail_closed` on slot rotation and expiring `entity_saturation_latches` after `MAX_EVENT_AGE_TICKS` ensures that a transient overload burst at tick `T` recovers automatically at tick `T + MAX_EVENT_AGE_TICKS` without operator intervention and never spreads across unrelated Arbiters.

### 3.3 Bucket Insertion Rule (`try_insert`)

Duplicate detection **MUST** precede capacity and saturation checks. Otherwise, re-evaluating an already-applied key during saturation would misclassify a known `Duplicate` as an `Overflow` metric event.

```text
function try_insert(bucket, key: (uuid, EntityId), capacity: u32) -> LedgerInsertResult:
    // 1. Check duplicate FIRST (even when bucket is at capacity or saturated!)
    if key in bucket.entries:
        return Duplicate

    // 2. Fail closed if already saturated or full
    if bucket.saturated_fail_closed or len(bucket.entries) >= capacity:
        bucket.saturated_fail_closed = true
        return Overflow

    // 3. Record unseen key
    bucket.entries.insert(key)
    return Inserted
```

### 3.4 Live Event Recording (`try_record`)

```text
function try_record(ledger, current_tick: u64, impact_tick: u64, key: (uuid, EntityId)) -> LedgerInsertResult | Expired | DeferUntilTick:
    if impact_tick > current_tick:
        if impact_tick - current_tick > MAX_FUTURE_SKEW_TICKS:
            return Expired
        return DeferUntilTick(impact_tick)

    if current_tick - impact_tick >= MAX_EVENT_AGE_TICKS:
        return Expired

    idx = impact_tick % MAX_EVENT_AGE_TICKS
    bucket = ledger.buckets[idx]
    (_, target_id) = key

    // 1. Duplicate always beats Overflow (even under global or per-entity saturation)
    if key in bucket.entries:
        return Duplicate

    // 2. Per-entity handoff saturation latch (isolated strictly to target_id)
    if target_id in ledger.entity_saturation_latches and current_tick < ledger.entity_saturation_latches[target_id]:
        ledger.overflow_drop_count += 1
        return Overflow

    // 3. Bucket capacity / global bucket saturation
    result = try_insert(bucket, key, ledger.capacity)
    if result == Overflow:
        ledger.overflow_drop_count += 1
    return result
```

**Fail-Closed Caller Contract (`MEM-02`):**

- On `Inserted`: proceed to invoke `resolve_internal_relay` or apply the impact.
- On `Duplicate`: suppress application; emit no duplicate effect.
- On `Overflow`: **MUST NOT** apply or relay the impact. Once `saturated_fail_closed` latches `true` for a bucket, every unseen key targeting that `impact_tick` fails closed until that slot rotates at `impact_tick + MAX_EVENT_AGE_TICKS`. Known keys already in `entries` still return `Duplicate`.

---

## 4. Merge-Union Rule (Combined Scenarios H + T)

During a sibling cell merge, the loser Arbiter transfers its live ring contents to the winner as a sequence of `LedgerBucketSnapshot` records ([`handoffs.yaml`](../../schemas/engine/handoffs.yaml)), each tagged with its **absolute `tick_bucket: u64`**, its sorted `entries: vec<LedgerEntrySnapshot>` (`(event_id, target_id)`), and its `saturated_fail_closed: bool` flag.

The winner merges each snapshot deterministically:

```text
function merge_bucket_snapshot(
    ledger,
    current_tick: u64,
    bucket_tick: u64,
    entries: ordered_list<(uuid, EntityId)>,
    source_saturated: bool,
) -> MergeReport:
    // Bounded future-tick guard (MEM-01): stage into per-tick bounded deferred bucket
    // (<= MAX_FUTURE_SKEW_TICKS ticks, each capped at ledger.capacity keys + saturated flag)
    // so on_tick_start(bucket_tick) never wipes imported keys or saturation state.
    if bucket_tick > current_tick:
        if bucket_tick - current_tick > MAX_FUTURE_SKEW_TICKS:
            return MergeReport(imported=0, duplicates=0, overflows=0, saturated=false)
        staged = ledger.deferred_buckets.get_or_create(bucket_tick)
        imported = 0; duplicates = 0; overflows = 0
        for key in sort_ascending(entries):   // DET-02
            result = try_insert(staged, key, ledger.capacity)
            if result == Inserted:
                imported += 1
            else if result == Duplicate:
                duplicates += 1
            else:
                overflows += 1
                ledger.merge_overflow_drop_count += 1
        if source_saturated:
            staged.saturated_fail_closed = true
        return MergeReport(imported, duplicates, overflows, staged.saturated_fail_closed)

    if current_tick - bucket_tick >= MAX_EVENT_AGE_TICKS:
        return MergeReport(imported=0, duplicates=0, overflows=0, saturated=false)

    idx = bucket_tick % MAX_EVENT_AGE_TICKS
    bucket = ledger.buckets[idx]
    imported = 0; duplicates = 0; overflows = 0

    for key in sort_ascending(entries):   // DET-02
        result = try_insert(bucket, key, ledger.capacity)
        if result == Inserted:
            imported += 1
        else if result == Duplicate:
            duplicates += 1
        else:
            overflows += 1
            ledger.merge_overflow_drop_count += 1

    if source_saturated:
        bucket.saturated_fail_closed = true

    return MergeReport(imported, duplicates, overflows, bucket.saturated_fail_closed)
```

- **Bounded deferred future-import drain (`MEM-01`):** `deferred_buckets` holds at most `MAX_FUTURE_SKEW_TICKS` (`15`) tick slots, each capped at `ledger.capacity` keys via `try_insert`. Immediately **after** `on_tick_start(ledger, current_tick)` clears `buckets[current_tick % 60]` in Step 0, due deferred slots (`tick <= current_tick`) merge into the active ring preserving both entries and `saturated_fail_closed`.
- **Single-entity handoff import (`import_entity_snapshot_keys`):** Importing `EntitySnapshot.recent_ledger_keys` ([`entity-handoff.md`](../../protocols/entity-handoff.md)) routes every `(event_id, target_id, impact_tick)` through `merge_bucket_snapshot` (including bounded future-tick deferral). If `EntitySnapshot.recent_ledger_saturated == true` OR any imported key overflows, the receiver MUST NOT latch global Arbiter buckets; instead it installs a **per-entity** `EntitySaturationLatch` in `ledger.entity_saturation_latches`:
  ```text
  max_tick = max(current_tick, max(impact_tick for valid keys in recent_ledger_keys))
  latch_expiry = max_tick + MAX_EVENT_AGE_TICKS
  ledger.entity_saturation_latches[entity_id] = max(existing_or_0, latch_expiry)
  ```
  This protects **both active and deferred future ticks** for `entity_id` against double-application of omitted keys (> 64 impacts/sec) while guaranteeing zero cross-Arbiter bucket-saturation contagion under high handoff rates.

### 4.1 Why Latching on Merge Overflow Is Mandatory

Consider two individually valid buckets for the same `bucket_tick`, each below `capacity`, whose **union** exceeds `capacity`:

1. Neither sender nor winner had overflowed before the merge.
2. During import, the excess loser keys cannot fit and trigger `Overflow`, latching `bucket.saturated_fail_closed = true` on the winner for the remainder of that bucket's 60-tick horizon.
3. If one of those dropped keys is later replayed over RUDP while still within `MAX_EVENT_AGE_TICKS`, the latched bucket rejects it as `Overflow` (fail-closed) rather than falsely accepting it as `Inserted` and causing duplicate application.
4. Similarly, if the loser bucket was already `saturated_fail_closed`, the winner MUST preserve that latch even when `entries` contains zero unseen keys.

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
