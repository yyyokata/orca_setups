#!/usr/bin/env bash
# Disable Orca bot "look around" for all local bots and audit enabled automation baselines.
# Usage: apply-bot-baseline.sh [--dry-run|--live]   (default: --dry-run)
# Dependencies: bash, jq, orca (list commands return full arrays; no pagination flags). Warnings are read-only.
set -euo pipefail
usage() { printf 'usage: %s [--dry-run|--live]\n' "$0"; }
mode="dry-run"
while [ "$#" -gt 0 ]; do
  case "$1" in
    --dry-run) mode="dry-run" ;;
    --live) mode="live" ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'error: unknown argument: %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done
for dep in jq orca; do command -v "$dep" >/dev/null 2>&1 || { printf 'error: missing dependency: %s\n' "$dep" >&2; exit 2; }; done
call_orca() {
  local out
  if ! out="$(orca "$@")"; then printf 'error: orca %s failed\n' "$*" >&2; return 1; fi
  if ! printf '%s' "$out" | jq -e 'type == "object" and .ok == true' >/dev/null 2>&1; then
    printf 'error: orca %s returned invalid JSON or ok!=true\n' "$*" >&2; return 1
  fi
  printf '%s' "$out"
}
printf 'mode=%s\n' "$mode"
bots_json="$(call_orca bot list --json)"
printf '%s' "$bots_json" | jq -e '(.result.bots | type) == "array"' >/dev/null 2>&1 || { printf 'error: unexpected bot list schema\n' >&2; exit 1; }
bots="$(printf '%s' "$bots_json" | jq -r '.result.bots[] | .name // empty')"
bot_count=0; failed=0
while IFS= read -r bot; do
  [ -n "$bot" ] || continue
  bot_count=$((bot_count + 1))
  if [ "$mode" = "dry-run" ]; then
    printf 'DRY-RUN bot=%s action=look-around-off command="orca bot look-around set --bot %s --off"\n' "$bot" "$bot"
  elif orca bot look-around set --bot "$bot" --off >/dev/null; then
    printf 'LIVE bot=%s look-around=off\n' "$bot"
  else
    printf 'ERROR bot=%s look-around=off failed\n' "$bot" >&2; failed=1
  fi
done <<< "$bots"
printf 'bots total=%s\n' "$bot_count"
autos_json="$(call_orca automations list --json)"
printf '%s' "$autos_json" | jq -e '(.result.automations | type) == "array"' >/dev/null 2>&1 || { printf 'error: unexpected automations schema\n' >&2; exit 1; }
enabled_count="$(printf '%s' "$autos_json" | jq -r '[.result.automations[] | select(.enabled == true)] | length')"
warnings="$(printf '%s' "$autos_json" | jq -r '
  def nonempty: (if type == "string" then test("\\S") else false end);
  .result.automations[] | select(.enabled == true) | . as $a
  | ($a.bot.agentSetup.launch.model? // "") as $model
  | ($a.bot.agentSetup.launch.options.effort? // "") as $effort
  | (
      (if ($model | nonempty) then empty else ["missing-model", "field=bot.agentSetup.launch.model"] end),
      (if ($effort | nonempty) then empty else ["missing-effort", "field=bot.agentSetup.launch.options.effort"] end),
      (if (($model | nonempty) and ($model | ascii_downcase | contains("deepseek")) and ($effort | nonempty) and (($effort | ascii_downcase) as $e | ($e == "high" or $e == "low"))) then ["deepseek-deprecated-effort", "model=\($model) effort=\($effort)"] else empty end),
      (if (($a.once != null and $a.once != false) and ($a.bot.resultsTo? == "chat" or $a.bot.runsIn? == "chat")) then ["once-chat-leak", "resultsTo=\($a.bot.resultsTo? // "null") runsIn=\($a.bot.runsIn? // "null")"] else empty end)
    )
  | [.[0], ($a.name // ""), ($a.id // ""), .[1]] | @tsv')"
warn_count=0
while IFS=$'\t' read -r rule name id detail; do
  [ -n "$rule" ] || continue
  printf 'WARN rule=%s automation=%s id=%s detail=%s\n' "$rule" "$name" "$id" "$detail"
  warn_count=$((warn_count + 1))
done <<< "$warnings"
printf 'automations enabled=%s warnings=%s\n' "$enabled_count" "$warn_count"
[ "$failed" -eq 0 ] || exit 1
