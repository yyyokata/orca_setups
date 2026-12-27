# Team Online-Reality Profile Template (co-built with Owner · SSOT)

> Purpose: the single objective fact source for the **online probability filter** in `code-review-protocol.md` A4.
> Maintenance discipline:
> 1. Whenever a review raises a `PLAUSIBLE` item, check this profile first: if it matches an existing fact, grade or filter by online probability immediately.
> 2. When a key online dimension is missing, **never erase a proven code risk by saying "probability unknown"**; ask the Owner one concrete question about the real scale/topology, and after the reply have Planner update this file in place.
> 3. Record only measured or Owner-confirmed facts. Mark unknown items "pending co-build"; never invent estimates.

This file is intentionally a **generic template**. Replace every `<placeholder>` with facts for your own services, jobs or tools. Do not copy internal business values, topology numbers or private project names into the public template.

> **Sync layering note:** this public file is the generic framework template only.
> Keep your concrete local instance (service names, topology, measured numbers,
> business facts) in your private local `shared-rules/` directory and mark it
> `ignore` in the gitignored `sync.config.local.json`. Local edits to that
> concrete instance are intentionally not mirrored here, so they never leak into
> the public repo and never create false drift alerts.

## 1. Profile template (copy one block per managed component)

### <component name / role>

- **Service class**: `<online low-latency service | stateful control plane | batch job | offline tool | static analyzer>`
- **Performance and observability contract**:
  - Primary latency/throughput target: `<P99 target, SLA tolerance, throughput unit>`
  - Trusted metric/log source: `<metric system, log source, sampling caveats>`
  - Known-untrusted or misleading telemetry: `<tool or sampling path that must not be used as evidence>`
- **Verified runtime characteristics**:
  - Normal traffic and concurrency range: `<QPS/RPS, batch size, concurrent workers, queue depth>`
  - Hot-path structure and shared resources: `<global locks, shared caches, thread pools, file locks, IPC>`
  - Data scale and memory/device-memory envelope: `<entry counts, object sizes, cache capacity, in-flight volume>`
  - Deployment topology: `<single process, multi-process roles, shards, workers, control plane / data plane>`
  - Common input distribution: `<typical mix of request types, dense/sparse ratio, optional features>`
  - Compatibility policy: `<cross-version compatibility required or explicitly waived>`
  - Optional external dependencies: `<CLIs/tools that may be absent in production and must degrade gracefully>`
- **Rare or absent scenarios (Owner-confirmed)**:
  - `<scenario>: <why it is rare/absent, and the expected review disposition>`
- **Pending dimensions to co-build**:
  - `<dimension>: <one concrete question to ask the Owner when a review hits it>`

## 2. Probability-filtering framework for A4

Use the profile to turn a verified mechanism into a practical severity, not to hide defects:

1. **Mechanism proven, trigger uncertain (`PLAUSIBLE`)**:
   - Match the trigger conditions against the component's normal traffic, concurrency, data scale, topology and input distribution.
   - If the profile shows the scenario is normal or common -> treat as high probability and grade P0/P1 according to impact.
   - If the profile confirms the scenario is absent or extremely rare -> grade P3 and do not request defensive bloat, unless the impact is a credential leak, data corruption or crash on a common path.
   - If the profile lacks the dimension -> keep the item visible, mark "pending online profile", and ask the Owner one concrete question. Never silently drop it.
2. **Mechanism and wrong output proven (`CONFIRMED`)**:
   - Still pass through the severity matrix in `code-review-protocol.md`; a legal-input counterexample does not automatically become P1/P2 if the real trigger is an explicitly absent deployment mode.
3. **Offline tools and static analyzers**:
   - They have no online SLA and no heavy native CI pipeline by default. Do not block on hypothetical CI layering, microsecond scanner timings or extremely rare syntax edges, and do not stack defensive code or test matrices for them.
4. **Control-plane / configuration services**:
   - Record whether eventual consistency, next-tick activation or restart-based recovery is acceptable; do not demand heavy barriers or cross-version migration when the Owner has explicitly waived them.
5. **Evidence discipline**:
   - Cite the profile dimension used for filtering and the source (measurement or Owner confirmation). If a review assumption conflicts with the profile, update the profile in place instead of keeping two versions.

## 3. Anti-patterns

- Copying internal business numbers or private topology into a public/generic template.
- Inventing "low probability" without a profile dimension or measurement.
- Treating a passing serial functional test as proof that a high-concurrency shared-lock path is safe.
- Letting a strong-model reviewer request heavy indexes, locks or defense layers for a scenario the profile marks as absent.
- Recording stale assumptions instead of re-measuring at observation milestones.
