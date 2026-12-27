# Routing, Overflow, Cache Protection, and Slot Mapping

This directory collects complementary Magpie practices that make multi-provider setups cheaper and more predictable:

1. **Dual-pool concurrency governance** — gateway-enforced cap on the shared team pool with automatic overflow to the personal pool, replacing LLM-managed concurrency slots.
2. **Cache Guard** middleware to detect and contain prompt-cache collapse early.
3. **Effort slot mapping and bot tiering** — generic per-slot model/effort recommendations for direct-chat bots vs background-execution bots.

See also:

- [`prompt-cache-guide.md`](prompt-cache-guide.md) — prompt-cache hit-rate debugging and optimization guide
- [`claude-settings.example.json`](claude-settings.example.json) — sanitized Claude Code settings template wired to a local Magpie gateway

---

## 1. Dual-pool concurrency governance

### Pattern

Use two pools behind one ordered, sticky routing group:

- **Personal / primary pool (`provider-primary`)**: monthly base allowance **`$1,500`** (resets on the 1st; unused base does not carry over) plus an optional add-on pack of **`+$750`** (long-lived, carries across months), giving a practical target of about **`$2,250/month`** (~`$75/day`). Stay clear of higher-cost overage tiers.
- **Shared / team pool (`provider-secondary`)**: hosts the `reasoning-model` and the main `frontier-model`. The gateway enforces a **hard concurrency cap of `4`**; excess demand automatically overflows to the personal pool.

```json
{
  "groups": [
    {
      "id": "auto-model-a",
      "name": "Model A (auto)",
      "members": [
        "provider-secondary/model-a",
        "provider-primary/model-a"
      ],
      "routing": "order",
      "stays": "auto",
      "caps": {
        "provider-secondary/model-a": 4
      }
    }
  ]
}
```

### Semantics

| Field | Value | Meaning |
| --- | --- | --- |
| `members` | `["provider-secondary/model-a", "provider-primary/model-a"]` | Ordered candidates; the shared team pool is preferred first, the personal pool is the overflow leg |
| `routing` | `order` | Use the first healthy member; fall through to the next candidate when it is capped or unavailable |
| `stays` | `auto` | Sticky session affinity: keep a session on the member it already uses while it stays healthy, preserving prompt-cache locality |
| `caps` | `{"provider-secondary/model-a": 4}` | Maximum concurrent in-flight requests on the shared team pool; tighten this at the infrastructure layer instead of scheduling slots in LLM conversations |

### Why the cap belongs to the infrastructure layer

- **No LLM concurrency traffic cop.** Bots must not ask independent sub-conversations to exchange "stagger", "slot grant" or "wait for release" messages, and must not implement rate limiting with LLM-managed `acquire`/`release` locks. Gateway `caps` (or a stateless A0 queue based on real live OS process counts) enforce limits atomically and cannot deadlock on chat round-trips.
- **Protect shared team capacity.** A cap of `4` keeps burst traffic and worker fan-out from saturating the team pool or triggering 429s that hurt every session. When the pool is at its cap, or upstream returns 429/5xx/timeout, the router spills new or retried requests to the personal pool.
- **Preserve cache locality.** `stays=auto` keeps an established session on its current member while healthy; overflow applies only to new demand or failed attempts. Keep model IDs aligned across members (`model-a` on both providers) so clients never change model mid-session.
- **Bound worker fan-out separately.** Cap concurrent writing workers at 3–4 per repository and split by module/directory/file boundary; the gateway cap is the shared-pool backstop, not a replacement for sensible worker limits.

### Practical tuning checklist

1. Start with the shared team cap at `4`; raise it only after observing 429s, latency and team-pool headroom. Keep personal-pool spend near the ~`$75/day` reference line.
2. Verify overflow with a concurrency burst: inspect `usage.jsonl` `served`/`provider` fields or the Magpie usage UI and confirm both pools appear while the shared pool never exceeds its configured cap.
3. Confirm 429s on the shared pool do not fail requests end-to-end; the personal-pool leg should absorb them.
4. Monitor error rate and cache hit rate per `(served, effort)`; see `ops-scripts/calibrate_canary.py`.
5. Do not change model/provider mid-session from the client; route at dispatch time per session only.

---

## 2. Effort slot mapping and bot tiering

### Claude Code slot mapping (generic WSL example)

A `wsl.json`-style slot map binds each Claude Code model slot to one `<provider-group>/<model>[1m]` route plus a matching `_effort` value. Keep model IDs generic here and fill them from your own gateway catalog:

| Slot | Recommended tier | Effort | Intended use |
| --- | --- | --- | --- |
| `claude.model`, `claude.haiku`, `claude.fable`, small-fast | `fast-model` | `max` only | Background execution workers, fact collection, spec coding, summaries, mechanical tasks |
| `claude.opus` | `reasoning-model` | `high` | Direct-chat bots (for example Planner and Utility), planning, governance, long-context reasoning |
| `claude.sonnet` | `frontier-model` | `high` (explicit `max` for high-risk final adjudication) | Execution hub (for example Lead), strict contract review, A3/A4 adversarial review and T4 decisions |

Example (placeholders only):

```json
{
  "claude.model": "provider-primary/fast-model[1m]",
  "claude.model_effort": "max",
  "claude.haiku": "provider-primary/fast-model[1m]",
  "claude.haiku_effort": "max",
  "claude.opus": "provider-secondary/reasoning-model[1m]",
  "claude.opus_effort": "high",
  "claude.sonnet": "auto/frontier-model[1m]",
  "claude.sonnet_effort": "high"
}
```

- Use the loopback gateway placeholder (`http://127.0.0.1:3425`) and an environment/placeholder token; never commit real gateway hosts, private IPs, account IDs or credentials.
- When passing an explicit effort flag, use the base `[1m]` model ID (no `:max`/`:high` suffix in the model field) and set effort separately.
- Fix model and effort **per session** at dispatch. Do not switch models mid-session; a changed slot map applies only to new dispatches or the next round.

### Direct-chat bots vs background-execution bots

| Bot class | Examples | Default tier / effort | Rules |
| --- | --- | --- | --- |
| **Direct-chat bots** | Bots the Owner talks to directly (Planner, Utility) | `reasoning-model:high` (`opus` slot) | Stable, responsive conversation and judgment. Do not leave the frontier model as the passive chat default; route A3/A4/T4 work to the frontier model explicitly per task. |
| **Execution hub** | Lead, the sole execution and quality owner | `frontier-model:high` (`sonnet` slot) | Handles complex coordination, strict contracts and review adjudication; dispatches workers with explicit per-Action tiers. |
| **Background-execution bots / workers** | Coding workers, fact collectors, CI/cron helpers, summarizers | `fast-model:max` | Use strong models only for A3/A4 blind review and adjudication; pin model/effort at dispatch; never let a cheap model approve L1/L2 work alone. |
| **A0 automation** | Cron gates, CI observer, cleanup and fact-pack scripts | No LLM | Run deterministically at zero token cost; wake a model only on a real delta, redline or terminal event. |

---

## 3. Cache Guard paradigm

Cache Guard is a request-path middleware pattern (implementable as a plugin hook or a thin local gateway layer) that watches per-session prompt-cache hit rate and temporarily pauses a session when its cache keeps collapsing, instead of burning quota on full-price prompt re-processing.

### Detection model

For each text inference request with a stable **session key**:

- **Session key**: prefer an explicit session header (`x-session-id`, `x-claude-code-session-id`, `x-opencode-session`, `x-conversation-id`, etc.); otherwise fall back to body fields such as `prompt_cache_key`, `conversation_id`, `session_id`, or a session pattern inside `metadata.user_id`. Normalize long/unsafe keys with a hash prefix.
- **Input accounting**:
  - Anthropic Messages style: `input_tokens` excludes cached tokens, so total input = `input_tokens + cache_read_input_tokens + cache_creation_input_tokens`.
  - OpenAI Responses/Chat style: `input_tokens` / `prompt_tokens` already include cached tokens; read `*_details.cached_tokens` as the cache-read amount.
- **Hit rate** = `cache_read / total_input`.
- Ignore tiny requests below `minInputTokens` (default `1024`) so short one-shot calls do not poison the statistics.
- Tap streaming (`text/event-stream`) and JSON responses with zero buffering: forward bytes immediately, then update counters when the stream ends (Anthropic `message_start` + `message_delta` usage need merging; Responses/Chat usage is a single payload).

### State machine

Parameters (configurable through env vars or a JSON state file):

| Parameter | Default | Meaning |
| --- | --- | --- |
| `thresholdPercent` | `70` | A request counts as a miss when hit rate is below this percentage |
| `consecutiveMisses` | `3` | Pause the session after this many consecutive misses |
| `minInputTokens` | `1024` | Ignore requests smaller than this |
| `globalBypassUntil` | `null` | Optional epoch-ms window to disable pausing globally (expires automatically) |
| `bypasses` | `[]` | Per-session timed bypass entries `{key, id, model, until}` |

Behavior:

1. A request with hit rate ≥ threshold resets the session's consecutive-miss counter.
2. A request below threshold increments it; once `consecutiveMisses` is reached, the session is marked `paused` and persisted atomically to the state file.
3. While paused, the next request from that session is rejected locally with HTTP `412` (`Cache Guard paused` / code such as `CACHE_GUARD_PAUSED`) so the client stops burning full-price tokens. Do **not** silently disable the guard; inspect why the prefix broke.
4. Operator actions: `allowOnce` for a single request, `bypass` for a bounded window, `clear` for a single session, or setting `globalBypassUntil` (example: during controlled experiments). All actions are persisted with expiry timestamps and pruned automatically.
5. Turning the guard off in configuration clears all pause records; re-enabling starts clean.

Example state file (generic placeholders):

```json
{
  "version": 1,
  "thresholdPercent": 70,
  "consecutiveMisses": 3,
  "globalBypassUntil": null,
  "pauses": [
    {
      "key": "<normalized-session-key>",
      "id": "<request-id>",
      "model": "model-a",
      "inputTokens": 12000,
      "cacheReadTokens": 0,
      "consecutiveMisses": 3,
      "status": "paused"
    }
  ],
  "bypasses": []
}
```

### Suggested environment variables

Use a distinct prefix per provider/plugin, for example:

```text
CACHE_GUARD_FILE=~/.config/magpie/cache-guard.json
CACHE_GUARD_THRESHOLD=70
CACHE_GUARD_CONSECUTIVE_MISSES=3
CACHE_GUARD_MIN_INPUT_TOKENS=1024
```

### Operational notes

- **Pause is a symptom alarm, not a fix.** Check the checklist in `prompt-cache-guide.md`: prefix rewrites (`tools[]`/`system`), protocol translation, context-limit compaction, or non-sticky upstream replicas.
- **Keep state atomic:** write to a temporary file in the same directory with `0600`, fsync, then rename. Reload from disk when `mtime` changes so external operator edits (allow-once, bypass, clear) take effect without restarting the gateway.
- **Do not confuse with 429:** Cache Guard returns its own local status so dashboards can distinguish quota exhaustion from cache collapse.
- **Fail-open only for infrastructure errors, fail-closed for reads:** if the state file cannot be parsed, keep serving with in-memory state rather than corrupting it; never crash the gateway.
- **Observability:** export hit-rate and pause counters to logs/metrics; the daily fact-pack script (`ops-scripts/collect_daily_facts.py`) and canary checker (`ops-scripts/calibrate_canary.py`) consume `usage.jsonl` to surface regressions.
