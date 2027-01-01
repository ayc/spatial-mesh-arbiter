#![forbid(unsafe_code)]

//! Deterministic movement drain ordering (`spec/engine/spatial-arbiter/tick-loop.md`).
//! Fixes legacy `03-mesh-arbiter-state.md:427`: stale proposals coalesce BEFORE fresh
//! proposals, newer `(origin_tick, arrival_tick)` wins, and output drains in ascending `actor_id`.

use mesh_core::SimFixed;
use std::collections::BTreeMap;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PendingMovement {
    pub actor_id: u64,
    pub origin_tick: u64,
    pub arrival_tick: u64,
    pub x: SimFixed,
}

pub fn drain_movements_ordered(
    stale_buffer: &[PendingMovement],
    external_inbox: &[PendingMovement],
) -> Vec<PendingMovement> {
    let mut coalesced: BTreeMap<u64, PendingMovement> = BTreeMap::new();
    for item in stale_buffer.iter().chain(external_inbox.iter()) {
        match coalesced.get(&item.actor_id) {
            None => {
                coalesced.insert(item.actor_id, *item);
            }
            Some(prev) => {
                if (item.origin_tick, item.arrival_tick) >= (prev.origin_tick, prev.arrival_tick) {
                    coalesced.insert(item.actor_id, *item);
                }
            }
        }
    }
    coalesced.into_values().collect()
}
