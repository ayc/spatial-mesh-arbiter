#![forbid(unsafe_code)]

use std::collections::BTreeSet;
use uuid::Uuid;

/// Outcome of inserting a dedupe key into an idempotency bucket.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LedgerRecordOutcome {
    Inserted,
    Duplicate,
    Overflow,
    Expired,
}

/// Summary returned by deterministic merge-union of a bucket snapshot.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct BucketMergeSummary {
    pub imported: usize,
    pub duplicates: usize,
    pub overflows: usize,
    pub saturated: bool,
}

#[derive(Debug, Clone)]
struct Bucket {
    capacity: usize,
    entries: BTreeSet<(Uuid, u64)>,
    saturated_fail_closed: bool,
}

impl Bucket {
    fn new(capacity: usize) -> Self {
        Self {
            capacity,
            entries: BTreeSet::new(),
            saturated_fail_closed: false,
        }
    }

    fn clear(&mut self) {
        self.entries.clear();
        self.saturated_fail_closed = false;
    }

    fn try_insert(&mut self, key: (Uuid, u64)) -> LedgerRecordOutcome {
        // Duplicate check ALWAYS precedes capacity/saturation rejection (Scenario T).
        if self.entries.contains(&key) {
            return LedgerRecordOutcome::Duplicate;
        }
        if self.saturated_fail_closed || self.entries.len() >= self.capacity {
            self.saturated_fail_closed = true;
            return LedgerRecordOutcome::Overflow;
        }
        self.entries.insert(key);
        LedgerRecordOutcome::Inserted
    }
}

/// Bounded ring-buffer idempotency ledger (`spec/engine/spatial-arbiter/idempotency-ledger.md`).
/// Implements the Scenarios H + T `saturated_fail_closed` latch on merge overflow.
#[derive(Debug, Clone)]
pub struct EventIdempotencyLedger {
    horizon: u64,
    buckets: Vec<Bucket>,
    pub overflow_drop_count: u64,
    pub merge_overflow_drop_count: u64,
}

impl EventIdempotencyLedger {
    pub fn new(horizon: u64, bucket_capacity: usize) -> Self {
        assert!(horizon > 0);
        let buckets = (0..horizon).map(|_| Bucket::new(bucket_capacity)).collect();
        Self {
            horizon,
            buckets,
            overflow_drop_count: 0,
            merge_overflow_drop_count: 0,
        }
    }

    pub fn on_tick_start(&mut self, current_tick: u64) {
        let slot = (current_tick % self.horizon) as usize;
        self.buckets[slot].clear();
    }

    pub fn try_record(
        &mut self,
        current_tick: u64,
        impact_tick: u64,
        impact_id: Uuid,
        target_id: u64,
    ) -> LedgerRecordOutcome {
        if current_tick >= impact_tick && (current_tick - impact_tick) >= self.horizon {
            return LedgerRecordOutcome::Expired;
        }
        let slot = (impact_tick % self.horizon) as usize;
        let res = self.buckets[slot].try_insert((impact_id, target_id));
        if res == LedgerRecordOutcome::Overflow {
            self.overflow_drop_count = self.overflow_drop_count.saturating_add(1);
        }
        res
    }

    pub fn merge_bucket_snapshot(
        &mut self,
        current_tick: u64,
        bucket_tick: u64,
        entries: &[(Uuid, u64)],
        source_saturated: bool,
    ) -> BucketMergeSummary {
        if current_tick >= bucket_tick && (current_tick - bucket_tick) >= self.horizon {
            return BucketMergeSummary {
                imported: 0,
                duplicates: 0,
                overflows: 0,
                saturated: false,
            };
        }
        let mut sorted: Vec<(Uuid, u64)> = entries.to_vec();
        sorted.sort();
        let slot = (bucket_tick % self.horizon) as usize;
        let bucket = &mut self.buckets[slot];
        let mut imported = 0;
        let mut duplicates = 0;
        let mut overflows = 0;
        for key in sorted {
            match bucket.try_insert(key) {
                LedgerRecordOutcome::Inserted => imported += 1,
                LedgerRecordOutcome::Duplicate => duplicates += 1,
                LedgerRecordOutcome::Overflow => {
                    overflows += 1;
                    self.merge_overflow_drop_count =
                        self.merge_overflow_drop_count.saturating_add(1);
                }
                LedgerRecordOutcome::Expired => {}
            }
        }
        if source_saturated {
            bucket.saturated_fail_closed = true;
        }
        BucketMergeSummary {
            imported,
            duplicates,
            overflows,
            saturated: bucket.saturated_fail_closed,
        }
    }

    pub fn snapshot_bucket(&self, bucket_tick: u64) -> (Vec<(Uuid, u64)>, bool) {
        let slot = (bucket_tick % self.horizon) as usize;
        let b = &self.buckets[slot];
        (b.entries.iter().copied().collect(), b.saturated_fail_closed)
    }

    /// Returns `true` if `(impact_id, target_id)` exists in any active bucket within the ring horizon.
    pub fn contains_in_horizon(&self, impact_id: Uuid, target_id: u64) -> bool {
        let key = (impact_id, target_id);
        self.buckets.iter().any(|b| b.entries.contains(&key))
    }
}
