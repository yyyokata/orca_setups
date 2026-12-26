# Routing, Overflow, and Cache Protection

This directory collects two complementary Magpie practices that make multi-provider setups cheaper and more predictable:

1. **Concurrency-capped primary + overflow routing** to protect a high-value quota pool.
2. **Cache Guard** middleware to detect and contain prompt-cache collapse early.

See also:

- [`prompt-cache-guide.md`](prompt-cache-guide.md) — prompt-cache hit-rate debugging and optimization guide
- [`claude-settings.example.json`](claude-settings.example.json) — sanitized Claude Code settings template wired to a local Magpie gateway

---

## 1. Concurrency cap + primary/backup overflow routing

### Pattern

Define an auto-routed group whose members are ordered from the **capped primary** to the **backup pool**, with a per-member concurrency cap on the primary:

```json
{
  "groups": [
    {
      "id": "auto-model-a",
      "name": "Model A (auto)",
      "members": [
        "provider-primary/model-a",
        "provider-secondary/model-a"
      ],
      "routing": "order",
      "stays": "auto",
      "caps": {
        "provider-primary/model-a": 12
      }
    }
  ]
}
```

### Semantics

| Field | Value | Meaning |
| --- | --- | --- |
| `members` | `["provider-primary/model-a", "provider-secondary/model-a"]` | Ordered candidates; first member is preferred |
| `routing` | `order` | Use the first healthy member; fall through to the next candidate when it is unavailable |
| `stays` | `auto` | Sticky session affinity: keep a session on the member it already uses while it stays healthy, avoiding cache-hostile provider switches |
| `caps` | `{"provider-primary/model-a": 12}` | Maximum concurrent in-flight requests per member, e.g. cap the high-value quota pool at 12 |

### Why this protects the quota pool

- The primary pool often has strict RPM/TPM limits or a shared quota with high marginal value. Capping it at `12` in-flight requests prevents burst traffic and fan-out workers from saturating it (and triggering 429s that hurt every session).
- When the primary is at its cap, or upstream returns 429/5xx/timeout, the router immediately spills new or retried requests to the backup pool instead of queuing behind the cap.
- `stays=auto` keeps an established session on its current member while healthy; overflow applies to new demand or failed attempts. That preserves prompt-cache locality for long sessions.
- Keep model IDs aligned across members (`model-a` on both providers) so clients never need to change model mid-session; only the provider leg changes.

### Practical tuning checklist

1. Set the cap to roughly `min(in-flight limit tolerated by primary RPM/TPM, typical parallel worker fan-out)`; start low (e.g. `8`–`12`) and raise after observing 429s and latency.
2. Verify overflow works with a concurrency burst: watch `usage.jsonl` `served`/`provider` fields or the Magpie usage UI and confirm both providers appear, with the primary never exceeding the configured concurrency.
3. Confirm 429s on the primary do not fail the request end-to-end; the backup leg should absorb it.
4. Monitor error rate and cache hit rate per `(served, effort)`; see `ops-scripts/calibrate_canary.py`.
5. Do not change model/provider mid-session from the client; route at dispatch time per session only.

---

## 2. Cache Guard paradigm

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
