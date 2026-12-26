# Prompt Cache Hit-Rate Debugging and Optimization Guide

Prompt caching is usually the single largest cost lever in long agent sessions. This guide is a sanitized, generic checklist for viewing cache hit rate in Magpie, diagnosing drops from `usage.jsonl`, and avoiding common pitfalls.

## 1. Where to inspect usage

### Magpie UI

Open **Settings → Usage** to see overall cache hit rate, daily token distribution, filters by provider/model/agent, and CSV export.

### Magpie CLI

Replace `<magpie>` with your Magpie CLI executable (for example `magpie` on Linux/macOS or a local Windows install path):

```bash
<magpie> usage today
<magpie> usage 7d
<magpie> usage --last 24h
<magpie> usage today --model <model-id> --provider <provider-id> --agent <agent-id>
<magpie> usage --csv today
<magpie> quota --json
<magpie> quota history --days 7
```

### Raw usage log

- Linux / macOS: `~/.config/magpie/usage.jsonl`
- Windows: `%USERPROFILE%\.config\magpie\usage.jsonl`
- WSL reading a Windows install: `/mnt/c/Users/<WIN_USER>/.config/magpie/usage.jsonl`

Key fields:

| Field | Meaning |
| --- | --- |
| `t` | Timestamp (ISO 8601 with local offset) |
| `agent`, `provider`, `served`, `model` | Client agent, upstream provider, served model/route |
| `ep` | Endpoint path used for the upstream call (detects protocol translation) |
| `session`, `native_session` | Session identifiers for grouping turns |
| `in`, `out` | Uncached input tokens and output tokens |
| `cache_read`, `cache_write` | Cache-read and cache-write tokens |
| `ttft_ms`, `ms` | Time to first token and total latency in milliseconds |
| `up_parts` | Uploaded payload size breakdown (e.g. `system`, `tools` byte counts) — useful for detecting prefix changes |
| `status` | HTTP status; `>= 400` counts as an error |

### Hit-rate formula

```text
cache_hit_rate = cache_read / (in + cache_read + cache_write)
```

For Anthropic-style usage, `in` excludes cached tokens; for OpenAI-style usage, cached tokens are normally reported separately as well — always apply the formula above to Magpie's normalized fields.

### Quick per-session analysis

```bash
python3 - <<'PY'
import json, collections
path = "~/.config/magpie/usage.jsonl"
path = __import__("os").path.expanduser(path)
by_session = collections.defaultdict(lambda: {"calls": 0, "cr": 0, "tot": 0, "zero": 0})
with open(path, encoding="utf-8", errors="replace") as f:
    for line in f:
        try:
            d = json.loads(line)
        except Exception:
            continue
        sid = d.get("session") or d.get("native_session") or "?"
        st = by_session[sid]
        st["calls"] += 1
        cr = int(d.get("cache_read") or 0)
        tot = int(d.get("in") or 0) + cr + int(d.get("cache_write") or 0)
        st["cr"] += cr
        st["tot"] += tot
        if cr == 0:
            st["zero"] += 1
for sid, st in sorted(by_session.items(), key=lambda kv: -kv[1]["calls"])[:20]:
    hit = (st["cr"] / st["tot"] * 100) if st["tot"] else 0
    print(f"{sid[:24]:24s} calls={st['calls']:4d} hit={hit:5.1f}% zero_read={st['zero']}")
PY
```

To find turns where the uploaded prefix changed, group by `session` ordered by `t` and compare `up_parts.system` / `up_parts.tools` on turns with `cache_read == 0`.

## 2. Four-item troubleshooting checklist

### 2.1 Is the context window misconfigured (e.g. locked at 128K)?

- Check `magpie model specs` and the generated provider model metadata (for example the `plugin-providers.json` under the Magpie config directory).
- A model that supports a very large context (e.g. 1M tokens) but is configured with a 128K limit will trigger `auto-compact` around 85K–105K tokens, wiping the prompt cache repeatedly.
- Fix: set `context` (and `output`, see below) to the upstream's real published limit in the provider plugin/model config, then restart or refresh models.

### 2.2 Is protocol translation causing the header not to be cached?

- Inspect the `ep` field in `usage.jsonl` for the affected requests and run `magpie provider show <provider-id>`.
- If a model natively supports one protocol (e.g. Responses API) but your upstream plugin only exposes another translated protocol (e.g. Messages), every turn may carry a fixed non-cached overhead (commonly ~10K tokens) because the translated prefix differs from the upstream's caching boundary.
- Fix: connect through a plugin/endpoint that uses the native protocol for that model, or explicitly declare the supported `protocols` and default protocol in the provider plugin config.

### 2.3 Is the client rewriting the prompt prefix mid-session?

- Sort `usage.jsonl` by `session` and `t`; look at turns where `cache_read == 0` and compare `up_parts.system` / `up_parts.tools` on the turns before and after.
- Common causes:
  - Tool lists or system prompts change dynamically mid-session (plugins loading/unloading, MCP servers reconnecting, model-picker changes).
  - Client features that inject suggestions/model catalogs into the prompt on every turn. For example, in Codex-style client configs disable optional context injections (`apps = false`, `tool_suggest = false`, `model_catalog_in_context = false`) and remove unused placeholder MCP entries; in editor integrations, disable prompt suggestions if they rewrite the thread prefix.
  - Switching models or reasoning effort mid-session resets the cache.
- Fix: freeze `tools[]` and `system` for the whole session; route/select model at session start only; remove dynamic tool sources until the session ends.

### 2.4 Upstream routing and implicit-cache characteristics

- Some providers/models use **implicit caching** (`cache_write = 0` in `usage.jsonl`). They are much more sensitive to any change in tools/system and can lose the entire cached prefix for a turn after a dynamic tool load.
- Models using a native explicit-cache Messages endpoint with stable tools/system usually keep cache hit rate high (often 95%+ to 99%+ on long sessions).
- Multi-replica routers without session stickiness periodically lose cache when consecutive requests land on different replicas. Fix by configuring sticky routing (`stays=auto` in a routing group, or a single-replica group) or by switching to a sticky upstream; measure again with `usage.jsonl`.
- Compare candidates using the scripts in `ops-scripts/` (`collect_daily_facts.py`, `calibrate_canary.py`) rather than impressions.

## 3. Common failure modes and fixes

### 3.1 Output token limit exceeds upstream maximum → HTTP 400

If a model's configured `output` exceeds the upstream hard limit (for example configuring `1_050_000` output when upstream allows at most `1_048_576` total tokens), requests can fail with `400` for certain flows that reserve output tokens. Set `output` to a safe value (commonly `128000`) in the provider model config and refresh/restart Magpie. Audit all siblings in the same model family when one is fixed.

### 3.2 Tool-call signature/turn reconstruction issues on translated protocols

When an agent loop (search/advisor-style multi-round tool calls) runs through a protocol translation layer, tool-call metadata such as thought signatures can be dropped or double-wrapped, producing upstream 400 errors. Prefer a native-protocol provider plugin, and check the translation layer's handling of multi-round tool calls before blaming the model.

### 3.3 Cache Guard `412` pauses

If you use Cache Guard (see `routing-and-cache/README.md`), a local `412` response means the session hit consecutive cache misses below the threshold. Do not simply disable the guard or sweep it under the rug:

1. Inspect the last few turns for prefix changes (`tools[]`, `system`, model switch).
2. Fix the client/config cause.
3. Use the operator allow-once/bypass action for that session, or start a fresh session after the fix.
4. Confirm cache hit rate recovers in `usage.jsonl` / Magpie UI.

## 4. Quick verification checklist

- [ ] `magpie model specs` / provider metadata shows correct `context` and `output` for the model.
- [ ] `usage.jsonl` shows the intended protocol/endpoint (`ep`) for each provider.
- [ ] `up_parts.system` and `up_parts.tools` stay constant across turns in a session.
- [ ] No mid-session model or effort changes.
- [ ] Routing group uses sticky sessions (`stays=auto`) or single-replica upstream.
- [ ] Overall and per-model cache hit rate, error rate, and TTFT remain above your thresholds (see `ops-scripts/calibrate_canary.py`).
- [ ] Any Cache Guard `412` pause has a diagnosed prefix cause and a recorded follow-up action.
