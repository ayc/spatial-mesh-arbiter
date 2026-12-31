#![forbid(unsafe_code)]

//! Per-entity proposal token bucket (`spec/engine/spatial-arbiter/ingress-and-buckets.md`).

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ProposalTokenBucket {
    capacity: u16,
    refill_per_tick: u16,
    tokens: u16,
}

impl ProposalTokenBucket {
    pub const fn new(capacity: u16, refill_per_tick: u16) -> Self {
        Self {
            capacity,
            refill_per_tick,
            tokens: capacity,
        }
    }

    pub fn refill(&mut self) {
        self.tokens = self
            .tokens
            .saturating_add(self.refill_per_tick)
            .min(self.capacity);
    }

    /// Fail-closed atomic debit: returns `false` without partial debit if tokens < cost.
    pub fn try_consume(&mut self, cost: u16) -> bool {
        if cost == 0 {
            return true;
        }
        if self.tokens >= cost {
            self.tokens -= cost;
            true
        } else {
            false
        }
    }

    pub const fn remaining(&self) -> u16 {
        self.tokens
    }
}
