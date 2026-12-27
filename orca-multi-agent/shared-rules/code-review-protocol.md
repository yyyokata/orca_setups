# Team Code Review Protocol (SSOT)

> Applies to all managed repositories; standards are objective and uniform. Priority: explicit user request > repository `AGENTS.md` > this protocol.

## 1. Three orthogonal review Subjects (equal weight, direct fix without extra approval)

A full review covers all 3 dimensions; **never split by legacy role and drop a dimension**. Fix findings directly without extra Owner approval.

1. **Correctness**: logic, state machines, boundaries, concurrency safety, design intent and `AGENTS.md` (cite clause and line; no generic style talk).
2. **Performance**: hot-path complexity, lock/resource contention, memory and copies, throughput and P99 (against the online profile; never invent timings).
3. **Simplification (fix directly without extra approval)** — two layers:
   - **Architecture and module ownership**: is a new module/state machine/CLI/flag/compat layer necessary, or can an existing mechanism be reused (**a self-built consumer proves wiring, not necessity**)? Delete redundant abstractions, over-engineering, wheel reinvention and 0-caller dead symbols (ask Owner only if removal cuts an explicitly named core requirement or external public contract). Added/moved/renamed files answer 3 neighborhood questions: (a) right directory (shared logic in `utils/` or common base; no neighbor overlap)? (b) name matches reality? (c) no cycles/reverse dependencies?
   - **Implementation and anti-test-bloat**: remove duplication, thin wrappers and dead code. Unit tests: (a) replace weak tests in place; (b) table-driven equivalence classes; test public contracts/state machines/concurrency/resource cleanup only; no one-bug-one-heavy-test; (c) subtraction first, no fake mocks; mark "unverified boundary" when untestable; (d) fast/slow layering (millisecond tests in Unit CI; second-level heavy tests separated).
   - **Stage boundary**: correctness may add necessary regression tests; simplification **deletes only, never adds**.

## 2. Four execution Actions and low-cost intake

Work is divided by Action; the coordinating bot orchestrates isolated workers in the worker layer. **Never subcontract across bots.** Review workers must not invoke built-in review/fan-out skills, and **`fast-model` never performs A3/A4 review, adjudication or simplification**.

- **A0/A1 · Objective collection and on-demand slicing (scripts + `fast-model:max`)**:
  - Fixed `BASE..HEAD` read-only snapshot, diff and static card. Python static review uses `STATIC_REVIEW_ROOT` and `STATIC_REVIEW_PYTHON` with `-I -B`; exit `2` rejects, exit `1` forbids negative conclusions; mechanical structure only.
  - **Rule classification and neighborhood topology**: (a) `[auto:A0]` mechanical items point to A0 rule IDs and **do not enter the A3 prompt**; (b) `[always:arch]` (first <=40 lines) contains repo-root and changed-directory `AGENTS.md` (add `tests/AGENTS.md` when tests change) plus a short directory-responsibility diagram and invariants; (c) `[on-demand]` thick docs are sliced verbatim on diff hits; otherwise emit a 1-line `title + line number`; (d) **neighborhood topology (~1–2KB)**: `repomap.py` + `changed function -> callers/callees file:line` + for added/renamed files, changed directory and `utils/`/`common/` neighbor summary; (e) A1 outputs verbatim slices only, **no paraphrase or subjective conclusions**.
- **A3 · Same-subject independent Find (strong model)**: consume A1 slices and `Read` outer functions in parallel. Required: (a) deletion/replacement behavior audit (list original invariants first); (b) cross-file call-chain tracing; (c) performance and both simplification/ownership layers.
- **A4 · Three-state verification, severity matrix and adjudication (heterogeneous strong model)**:
  - Verify each finding against source into: **`CONFIRMED`** (legal input -> wrong output + source line), **`PLAUSIBLE`** (mechanism proven, depends on online characteristics; state what is missing), **`REFUTED`** (cite counter-evidence line).
  - **Unified probability and severity filter**: look up `PLAUSIBLE` items in `production-reality-profile.md` (missing dimension must not erase the item; mark "pending online profile"); **`CONFIRMED` also passes the section 4 severity matrix**; a syntactic counterexample is not automatically P1/P2. L2/L3 also run **Gap Sweep** (missing guard, lock shrink, default flip, missing concurrency on replacement).
- **A5 · Summary and sync (`fast-model:max` / coordinator)**: output a locatable short table, attribution (`important` / `pre_existing` / `nit`) and mandatory **unverified boundary**; never rewrite A4 adjudication.

## 3. Objective review levels (L1 / L2 / L3)

| Level | Scope | Action and strong-model allocation |
|---|---|---|
| **L1** | Docs, config, isolated fixes, unit-test additions (no public interface/core-path change) | A0/A1 (light or skip) -> **1 strong reviewer** (`reasoning-model:high` or `frontier-model:high`) covers all 3 Subjects |
| **L2** | Routine feature, bugfix, Ready MR, R2+ incremental re-review | A0/A1 (`fast-model:max`) -> **strong model A (`reasoning-model:high`) full 3-Subject Find** -> **heterogeneous strong model B (`frontier-model:high`) Verify + Gap Sweep** -> A5 |
| **L3** | Public contracts, multi-module changes, concurrency/lock/lifecycle, performance-critical paths, major architecture | A0/A1 (`fast-model:max`) -> **two strong models in parallel Find** -> **strong model (`frontier-model:max` / `reasoning-model:xhigh`) Verify + Gap Sweep** -> A5 |

## 4. Severity matrix (trigger probability × severity × blast radius; all 3 Subjects equal)

Severity = **trigger probability × severity × blast radius** for all Subjects; no production/CTF standards offline.

| Level | Production online service | Offline tool / static check / internal script | Simplification (all repos, fix directly without approval) | Gate and auto-fix |
|---|---|---|---|---|
| **P0** | Crash, silent wrong result, deadlock, device-memory/handle leak, real credential/auth leak | **Common high-frequency usage** crash, repo/data corruption, credential leak | Test hook in production public header, cycle/reverse dependency | **Must fix, blocks merge** |
| **P1** | Clearly wrong logic or significant P99/throughput regression reachable by real traffic/normal config | **Common real code** high-frequency false positive/negative, or regression from this change | **Clear over-engineering / wheel reinvention, large dead code or 0-caller symbols, test bloat/fake mocks, wrong directory, line-limit breach** | **`introduced` must fix; `pre_existing` logged/cleaned, does not block** |
| **P2** | Extreme config / low-probability exception-path flaw | Rare syntax, fallback CLI edge false negative, very low-probability race/TOCTOU | Minor local duplication or small readability cleanup (may fix once) | **Does not block; never enters multi-round auto-fix** |
| **P3** | Minor style or readability suggestion | Same as left | Minor naming/comment nit | **Never blocks review or dispatches a fix** |

## 5. Rounds, scope and anti-"garbage patch" discipline

- **R1 full, R2+ incremental**: R2+ reviews only this round's diff, adjudicated items and direct regressions; net changes >30 lines or test changes refresh the static card. First line states `本次验证范围` and `整 MR 语义基准 SHA`.
- **Three-Subject equal convergence**: automated fixes cover all `introduced` **P0/P1** (correctness + performance + simplification de-bloat together; never fix only the bug and keep bloat). P2/P3 and non-P0 `pre_existing` skip R2/R3; normally <=2 rounds, hard cap 3; R1 clears `introduced` P0/P1 and native CI is green -> release.
- **Anti-garbage-patch**: never stack defensive boundary patches or specialized edge-case tests for low-probability P2/P3; if a prior round added over-defense/bloat or regressed, **revert and simplify first**.
- **Ask-Owner discipline**: ask only when an online-profile dimension is missing (affecting P1/P2) or cutting an Owner-named core requirement/external contract; send directly in conversation / Needs-you, never only in local scratch.
- Clear open external or machine-review threads on the remote before release/closure.
