# Operations & Deployment

Language-neutral deployment topologies, local development workflows, operational stack mandates, and runtime configuration registries migrated from `docs/0-getting-started/` and `docs/4-infrastructure/`.

## Contents

- [`local-dev.md`](local-dev.md) — Local toolchain prerequisites, containerized backing stack (Redpanda, Postgres, Redis), and spec/reference test loops.
- [`stack-mandates.md`](stack-mandates.md) — Language-neutral runtime, transport, and concurrency mandates with links to language implementation profiles.
- [`deployment-and-orchestration.md`](deployment-and-orchestration.md) — Kubernetes/Agones Warm Pool orchestration, network/CPU anti-patterns, and blue/green binary stack replacement.
- [`configuration-registry.md`](configuration-registry.md) — Operational guide to [`BootConfig`, `LiveConfig`, and `DilationConfig`](../schemas/engine/config.yaml) and controller/deployment tuning parameters.
- [`slo-and-observability.md`](slo-and-observability.md) — Engine SLO targets, core metrics, and operational alerts (including `DILATION_FLOOR_SUSTAINED`).
