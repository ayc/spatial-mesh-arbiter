# GAP(T1-01): ARPG Stat Compilation Formulas & Coefficients

- **Scope:** ARPG Template (`spec/templates/arpg/` — gameplay mechanics & Meta compilation)
- **Blocking Boids Benchmark?** No (`boids-benchmark` has no RPG stats)
- **Legacy Source:** `docs/6-spec-drafts/tier-1-combat/01-stat-compilation-formulas.md`

## Open Questions

1. **Attribute Coefficient Schema (`attribute-formulas.json`):** Exact field schema, initial designer coefficients, and `q32_32` representation converting the 12 primary attributes into derived offensive/defensive multipliers.
2. **Conversion Curve Shape:** Whether primary-to-derived scaling uses linear `q32_32` coefficients, polynomial diminishing returns, or breakpoint lookup tables, and whether character level adds a separate multiplier.
3. **Secondary Attribute Formulas:** Concrete `q32_32` formulas and thresholds for the five secondary attributes (`Momentum`, `Poise`, `Echo`, `Affinity`, `Synchrony`).

## Already Locked in Normative Spec

- All ARPG stat compilation and arithmetic MUST obey `q32_32` fixed-point saturation and rounding (`ADR-0001`, `DET-01`) and remain strictly isolated inside the ARPG template (`BOUND-01`).
- The 6-step compilation pipeline, multiplicative durability penalty, and stat layering rules are specified in `spec/templates/arpg/meta/inventory-and-loot.md` and `spec/templates/arpg/rules/attributes-and-stats.md`; exact designer derivation coefficients and curve shapes remain open here.
