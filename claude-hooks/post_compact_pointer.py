#!/usr/bin/env python3
"""SessionStart(compact) + UserPromptSubmit hook for transcript rollover enforcement.

Injects additionalContext:
  - Home Chat (compacts >= 1 or .jsonl >= 4MB): gentle reminder to finish the current
    turn and answer Owner normally; never run `orca bot new-chat` in the same turn as
    an Owner reply (idle >= 15m cron auto-rollover handles it safely, showing last 3 lines).
  - Sub-chat / Worker (compacts >= 2 or .jsonl >= 5MB; Bot sub-chat also >= 80 assistant calls):
    role-specific convergence directive with an isolated handoff card written directly;
    Repo Worker converges to a fresh Worker.
  - Otherwise on SessionStart(compact): lightweight compact pointer to the .jsonl path.

Pure Python stdlib, fail-open (exit 0 with `{}`).
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path

HOME_SIZE_BYTES = 4 * 1024 * 1024
WORKER_SIZE_BYTES = 5 * 1024 * 1024
try:
    WORKER_SIZE_BYTES = int(os.environ.get("ORCA_SUBCHAT_SIZE_BYTES") or WORKER_SIZE_BYTES)
except ValueError:
    pass
HOME_COMPACT_MIN = 1
WORKER_COMPACT_MIN = 2
SUBCHAT_CALLS_MIN = 80
try:
    _calls_min = int(os.environ.get("ORCA_SUBCHAT_CALLS_MIN") or SUBCHAT_CALLS_MIN)
    if _calls_min > 0:
        SUBCHAT_CALLS_MIN = _calls_min
except ValueError:
    pass
WORKER_CARD_DIR = "/tmp/claude-out"
HOME_TAIL_MARKER = "<!-- home-tail-carryover -->"
HANDOFF_SCRIPT = "~/.orca/bots/shared-rules/extract_handoff_card.py"
COMPACT_NEEDLE = b'"compact_boundary"'
SKILL_ROOT = "~/Workspace/performance/.claude/skills"
SKILL_RULES = (
    ("local-debug-helper", r"local-debug-helper|开发机起服|nova_serving_toolbox|构建\s*Snapshot"), ("serving-performance", r"serving-performance|实机压测|对称压测|(?<![A-Za-z0-9_-])ABBA(?![A-Za-z0-9_-])|(?<![A-Za-z0-9_])(?:GPU[467]|n017)(?![A-Za-z0-9_])"),
    ("metrics-guide", r"metrics-guide|指标前缀|线上指标|打点口径"), ("vendor-pilot-diff", r"pilot[\s_-]*diff|Pilot\s+job|test_platform|pass\s+rule|score\s+diff"),
    ("perf_platform-cli", r"(?<![A-Za-z0-9_-])perf_platform-cli(?![A-Za-z0-9_-])|(?<![A-Za-z0-9_])PilotBench(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])Perf\s+(?:Dataset|Task)(?![A-Za-z0-9_])"), ("snapshot-optimization-selector", r"snapshot-optimization|Snapshot\s*优化|Snapshot\s*开关|MLU\s+Snapshot\s+bitmap"),
    ("tune-component-a-serving", r"tune-component-a|component-a\s*调优|serving\s+tuning|maximum\s+stable\s+QPS|(?<![A-Za-z0-9_])infcli(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])Pareto(?![A-Za-z0-9_])"),
)
SKILL_RES = [(n, re.compile(p, re.I)) for n, p in SKILL_RULES]; _perf_platformPERF_RE = re.compile(r"(?<![A-Za-z0-9_])perf_platformperf(?![A-Za-z0-9_])", re.I)
_PILOTBENCH_RE = re.compile(r"(?<![A-Za-z0-9_])PilotBench(?![A-Za-z0-9_])", re.I)
_perf_platform_CLI_BASE_RE = re.compile(r"(?<![A-Za-z0-9_-])perf_platform-cli(?![A-Za-z0-9_-])|(?<![A-Za-z0-9_])Perf\s+(?:Dataset|Task)(?![A-Za-z0-9_])", re.I)
_perf_platform_PERF_INTENT_RE = re.compile(r"压测|发压|吞吐|(?<![A-Za-z0-9_])(?:P99|QPS|timelines?|OpenPerf)(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])perf[\s_-]+(?:tasks?|jobs?|runs?|datasets?)(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])perf_platform\s+Perf(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])benchmarks?(?![A-Za-z0-9_])|性能对比", re.I)
def _perf_platform_cli_allowed(text: str) -> bool:
    if _perf_platformPERF_RE.search(text):
        return False
    if _perf_platform_CLI_BASE_RE.search(text):
        return True
    return bool(_PILOTBENCH_RE.search(text) and _perf_platform_PERF_INTENT_RE.search(text))
ALL_SKILLS = tuple(n for n, _ in SKILL_RULES); SKILL_REAL = {n: os.path.realpath(f"{SKILL_ROOT}/{n}/SKILL.md") for n in ALL_SKILLS}


def _tel(action: str, detail: str = "", **extra) -> None:
    try:
        if os.environ.get("ORCA_TELEMETRY_DISABLE") == "1":
            return
        path = os.environ.get("OPS_TELEMETRY_PATH")
        if not path:
            if (
                os.environ.get("PYTEST_CURRENT_TEST")
                or os.environ.get("UNITTEST")
                or os.environ.get("ORCA_TEST_MODE")
                or "pytest" in sys.modules
                or "unittest" in sys.modules
            ):
                return
            path = os.path.expanduser("~/.orca/state/ops_telemetry.jsonl")
        ts = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        rec = {
            "ts": ts[:-2] + ":" + ts[-2:],
            "component": "post_compact_pointer",
            "action": action,
            "bytes_saved": 0,
            "exit": 0,
        }
        if detail:
            rec["detail"] = detail
        rec.update(extra)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _load_handoff_module():
    try:
        spec = importlib.util.spec_from_file_location("_pcp_handoff_card", os.path.expanduser(HANDOFF_SCRIPT))
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception:
        return None


def _is_home_carryover_only(transcript_path: str) -> bool:
    try:
        mod = _load_handoff_module()
        fn = getattr(mod, "is_home_carryover_only", None) if mod is not None else None
        return bool(fn(transcript_path)) if callable(fn) else False
    except Exception:
        return False


_TAG_LINE_RE = re.compile(r"^(?:\s*\[[^\]\n]+\])+\s*$")
_TAG_LEAD_RE = re.compile(r"^(?:\s*\[[^\]\n]+\])+\s*")
_CONT_RE = re.compile(r"^\s*This session is being continued from a previous conversation", re.I)
_META_PREFIXES = (
    "Base directory for this skill:",
    "Reload of /",
    "Skill /",
    "# Update Config Skill",
    "[Orca sent this automation run",
    "[Orca rules update:",
    "<task-notification>",
)
_FROM_HEAD_RE = re.compile(r"^\s*(?:────|----)\s+From: .*?\(([^()\n]+)\)\s*(?:────|----)\s*", re.I)
_chat_BRIDGE_HEAD_RE = re.compile(
    r"^\s*(?:────|----)\s+From:\s*chat-BRIDGE\s+\(chat-bridge\)\s+\(handoff\)\s+(?:────|----)[ \t]*(?:\r?\n|\Z)",
    re.I,
)
_READONLY_GUEST_LINE_RE = re.compile(r"^permission_mode:[ \t]*readonly_guest[ \t]*\r?$", re.M)
_WORKER_PREAMBLE = "You are working inside Orca, a multi-agent IDE. You are a dispatched worker."
_QUOTED_LINE_RE = re.compile(r"^\s*>", re.M)
_INJECT_LINE_RE = re.compile(r"^\s*(?:\[Your [^\n]*|\[Orca:[^\n]*|\[perf-skill-route\][^\n]*|──── From:[^\n]*)$", re.M)
_FENCE_RE = re.compile(r"```.*?```", re.S)
_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
# High-confidence structured review / final-verdict / retro / governance markers only.
# Generic task verbs must not be used here: they appear in ordinary Skill requests.
_TASK_REJECT_RE = re.compile(
    r"\[review:\s*(?:l[0-3]?|design|auto)\s*\]"
    r"|\baction:\s*a[34]\b"
    r"|\brole:\s*a[34]\b"
    r"|final[- ]?review|review\s*pack|纯只读|只读(?:审查|核查|诊断|源码|根因|轻量|复核|对照|方案)"
    r"|最终裁决|盲审|终裁|独立审查|审查报告|评审人收口|最终核验|裁定|强审|裁决|审查|审阅|复核|评审|评审人"
    r"|复盘|每日全天效率|整改|审计|抽查|回溯|归零|窄修|治理|收口|结项|基线重建|Rollover|清零"
    r"|续接|重启后|重启完成|精确一次|止损关闭|整单止损",
    re.I,
)
_TASK_TAG_RE = re.compile(r"\[(?:scope|tier|action|review|role|bucket|m)\s*:[^\]\n]*\]", re.I)
_REVIEW_NONE_RE = re.compile(r"\[review:\s*none\s*\]", re.I)
_LOAD_REQUEST_RE = re.compile(
    r"(?:执行|完成|进行|做|跑)[^\n]{0,80}(?:实机压测|对称(?:压测|[46四六]\s*臂)|(?<![A-Za-z0-9_-])ABBA(?![A-Za-z0-9_-])|(?<![A-Za-z0-9_])ABCCBA(?![A-Za-z0-9_])|实测|采集|清场)"
    r"|机械执行|数据采集|实机压测|远端压测|对称压测|对称\s*[46四六]\s*臂"
    r"|(?<![A-Za-z0-9_-])ABBA(?![A-Za-z0-9_-])|(?<![A-Za-z0-9_])ABCCBA(?![A-Za-z0-9_])",
    re.I,
)
_FLAME_COLLECT_RE = re.compile(r"(?:采集|抓取|导出|生成|跑)[^\n]{0,20}火焰图", re.I)
_PERF_STRONG_RE = re.compile(
    r"(?<![A-Za-z0-9_-])ABBA(?![A-Za-z0-9_-])"
    r"|(?<![A-Za-z0-9_])ABCCBA(?![A-Za-z0-9_])"
    r"|GPU\s*(?:[4-9]|1[0-9])(?![0-9])"
    r"|bench_runner"
    r"|jump-remote-session|jump_session\.py"
    r"|serving-performance"
    r"|实机压测|远端压测|实机实测|远端实测|实机采集|远端采集"
    r"|对称\s*(?:压测|[46四六]\s*臂)"
    r"|(?:[46四六]\s*臂|ABBA|ABCCBA)[^\n]{0,30}(?:实测|压测|采集|清场)"
    r"|(?:实测|压测|采集|清场)[^\n]{0,30}(?:[46四六]\s*臂|ABBA|ABCCBA)"
    r"|nsys",
    re.I,
)
_SERVING_PERF_EXTRA_RE = re.compile(r"压测[^\n]{0,80}(?:qps|p99|吞吐|profiler)", re.I)
_ARCH_DESIGN_RZ_RE = re.compile(
    r"架构[^\n]{0,16}(?:设计|方案)|方案设计|设计方案|Mermaid", re.I
)
_ARCH_SERVING_PERF_KEEP_RE = re.compile(
    r"nsys|bench_runner|jump-remote-session|jump_session\.py"
    r"|(?<![A-Za-z0-9_-])serving-performance(?![A-Za-z0-9_-])",
    re.I,
)
_ARCH_SERVING_METRICS_KEEP_RE = re.compile(
    r"(?<![A-Za-z0-9_-])metrics-guide(?![A-Za-z0-9_-])", re.I
)
_L20_RE = re.compile(r"(?<![A-Za-z0-9_])L20(?![A-Za-z0-9_])", re.I)
_L20_PERF_INTENT_RE = re.compile(
    r"压测|实测|采集|bench(?:mark|_runner)?|serving|吞吐|p99|qps|过载|延迟", re.I
)
_DRAFT_PREVIEW_RE = re.compile(r"播报|出稿|预览稿|预采包", re.I)
_LOCAL_SERVING_RE = re.compile(
    r"local-debug-helper|开发机起服|nova_serving_toolbox|构建\s*Snapshot|推理部署"
    r"|部署(?:推理|服务)|起服(?:部署|实测|压测)",
    re.I,
)
_BENCH_RUNNER_PATH = "~/Workspace/performance/common/tools/bench_runner.py"



def _strip_quoted(text: str) -> str:
    text = _REMINDER_RE.sub(" ", text)
    text = _FENCE_RE.sub(" ", text)
    text = _INJECT_LINE_RE.sub(" ", text)
    lines = [ln for ln in text.splitlines() if not _QUOTED_LINE_RE.match(ln)]
    return "\n".join(lines)


def _title_zone(text: str) -> tuple[str, str]:
    """Return (reject_zone, intent_zone) from already quote/injection-cleaned text."""
    lines = text.splitlines()
    reject_lines, intent_lines = [], []
    seen_content = False
    for raw in lines:
        line = raw.strip()
        if not line:
            if seen_content:
                break
            continue
        if _TAG_LINE_RE.match(line):
            reject_lines.append(line)
            continue
        stripped = _TAG_LEAD_RE.sub("", line).strip()
        if not stripped:
            reject_lines.append(line)
            continue
        reject_lines.append(line)
        intent_lines.append(stripped)
        seen_content = True
        if len("\n".join(intent_lines)) > 900:
            break
    return "\n".join(reject_lines).strip(), "\n".join(intent_lines).strip()


def _first_content_line(rz: str) -> str:
    for raw in rz.splitlines():
        line = _TAG_LEAD_RE.sub("", raw.strip()).strip()
        if not line or line.rstrip("：:") in ("任务", "目标", "Task"):
            continue
        return line
    return ""


def _tagged_skill_allowed(name: str, first_content: str) -> bool:
    if not first_content:
        return False
    if name == "serving-performance":
        return bool(_LOAD_REQUEST_RE.search(first_content))
    if name == "local-debug-helper":
        head = first_content.lower()
        return bool(_LOCAL_SERVING_RE.search(first_content)) or (
            "mps" in head and "numa" in head and "component-a" in head
        )
    rx = next(r for n, r in SKILL_RES if n == name)
    extra = (
        name == "metrics-guide"
        and re.search(r"(?<![A-Za-z0-9_])grafana(?![A-Za-z0-9_])", first_content.lower())
        and "模型" in first_content
    )
    if not (extra or rx.search(first_content)):
        return False
    return name != "perf_platform-cli" or _perf_platform_cli_allowed(first_content)


def _actionable_prompt(prompt: str) -> tuple[str, str] | None:
    """Return (reject_zone, intent_text) for actionable entries; ignore history/injections/meta."""
    if not isinstance(prompt, str):
        return None
    text = prompt.strip()
    if not text or _CONT_RE.match(text):
        return None
    if text.startswith(_META_PREFIXES):
        return None
    if _WORKER_PREAMBLE in text and "=== TASK ===" in text:
        task = text.split("=== TASK ===", 1)[1].strip()
        if not task:
            return None
        clean = _strip_quoted(task)
        if not clean.strip():
            return None
        rz, iz = _title_zone(clean)
        return rz, "".join((iz + "\n" + clean)[:4000])
    stripped = _strip_prompt_preambles(text)
    if not stripped:
        return None
    if _WORKER_PREAMBLE in stripped and "=== TASK ===" in stripped:
        task = stripped.split("=== TASK ===", 1)[1].strip()
        if not task:
            return None
        clean = _strip_quoted(task)
        if not clean.strip():
            return None
        rz, iz = _title_zone(clean)
        return rz, "".join((iz + "\n" + clean)[:4000])
    fm = _FROM_HEAD_RE.match(stripped)
    if fm:
        mtype = fm.group(1).strip().lower()
        if mtype != "handoff":
            return None
        if _chat_BRIDGE_HEAD_RE.match(stripped):
            zone = stripped[fm.end():]
            cut = zone.find("<<<chat_MESSAGE_BEGIN")
            if cut >= 0:
                zone = zone[:cut]
            else:
                zone = re.split(r"\r?\n[ \t]*\r?\n", zone.lstrip(), 1)[0]
            if _READONLY_GUEST_LINE_RE.search(zone):
                return None
        body = stripped[fm.end():].strip()
        if body.lower().startswith("subject:"):
            body = body.split(":", 1)[1].lstrip()
        body = body.lstrip()
        clean = _strip_quoted(body)
        if not clean.strip():
            return None
        rz, iz = _title_zone(clean)
        return rz, "".join((iz + "\n" + clean)[:4000])
    clean = _strip_quoted(stripped)
    if not clean.strip():
        return None
    rz, iz = _title_zone(clean)
    return rz, "".join((iz + "\n" + clean)[:4000])


def _l20_perf_hit(intent: str, rz: str) -> bool:
    if not _L20_RE.search(intent):
        return False
    if _L20_RE.search(rz) and _L20_PERF_INTENT_RE.search(rz):
        return True
    for line in intent.splitlines():
        if _L20_RE.search(line) and _L20_PERF_INTENT_RE.search(line):
            return True
    return False


def _match_skills(prompt: str) -> list[str]:
    ap = _actionable_prompt(prompt)
    if not ap:
        return []
    rz, intent = ap
    if _TASK_REJECT_RE.search(rz):
        return []
    if _DRAFT_PREVIEW_RE.search(rz) and not _LOAD_REQUEST_RE.search(rz):
        return []
    arch_doc = bool(_ARCH_DESIGN_RZ_RE.search(rz))
    hit_perf = (
        bool(_PERF_STRONG_RE.search(intent))
        or bool(_FLAME_COLLECT_RE.search(intent))
        or bool(_SERVING_PERF_EXTRA_RE.search(intent))
        or _l20_perf_hit(intent, rz)
    )
    head = intent[: len(rz) + 1200] if rz else intent[:1200]
    hit_local = bool(_LOCAL_SERVING_RE.search(intent)) or (
        "mps" in head.lower() and "numa" in head.lower() and "component-a" in head.lower()
    )
    hits = []
    for n, rx in SKILL_RES:
        if n == "serving-performance":
            if hit_perf:
                hits.append(n)
        elif n == "local-debug-helper":
            if hit_local:
                hits.append(n)
        else:
            extra = (
                n == "metrics-guide"
                and re.search(r"(?<![A-Za-z0-9_])grafana(?![A-Za-z0-9_])", intent.lower())
                and "模型" in intent
            )
            if extra or rx.search(intent):
                if n != "perf_platform-cli" or _perf_platform_cli_allowed(intent):
                    hits.append(n)
    if arch_doc:
        keep_perf = bool(
            _LOAD_REQUEST_RE.search(intent)
            or _FLAME_COLLECT_RE.search(intent)
            or _ARCH_SERVING_PERF_KEEP_RE.search(intent)
        )
        keep_metrics = bool(_ARCH_SERVING_METRICS_KEEP_RE.search(intent))
        hits = [
            n for n in hits
            if (n != "serving-performance" or keep_perf)
            and (n != "metrics-guide" or keep_metrics)
        ]
    if _TASK_TAG_RE.search(rz) and not _REVIEW_NONE_RE.search(rz):
        fc = _first_content_line(rz)
        hits = [n for n in hits if _tagged_skill_allowed(n, fc)]
    return hits


def _perf_hint(hits: list[str]) -> str:
    lines = [f"- {n}: {SKILL_ROOT}/{n}/SKILL.md" for n in hits]
    if "serving-performance" in hits and os.path.isfile(_BENCH_RUNNER_PATH):
        lines.append(f"- 本地压测入口（参考）: {_BENCH_RUNNER_PATH}")
    return "[perf-skill-route] 命中压测/服务 Skill，实操前先 Read：\n" + "\n".join(lines)


def _scan_read_line(line: bytes, found: set[str], names: tuple[str, ...] = ALL_SKILLS) -> None:
    if b'"tool_use"' not in line: return
    if not ((b'"Read"' in line and b"skill.md" in line.lower()) or b'"Skill"' in line): return
    try: obj = json.loads(line)
    except Exception: return
    msg = obj.get("message") if isinstance(obj, dict) else None; blocks = (msg.get("content") if isinstance(msg, dict) else None) or (obj.get("content") if isinstance(obj, dict) else None)
    for b in blocks if isinstance(blocks, list) else ():
        if not isinstance(b, dict) or b.get("type") != "tool_use": continue
        inp = b.get("input") if isinstance(b.get("input"), dict) else {}
        if b.get("name") == "Read" and isinstance(fp := inp.get("file_path"), str) and fp:
            rp = os.path.realpath(fp); found.update(n for n in names if rp == SKILL_REAL.get(n) or f"/{n}/skill.md" in fp.lower())
        elif b.get("name") == "Skill" and isinstance(s := inp.get("skill"), str) and (n := s.rsplit(":", 1)[-1].strip()) in names: found.add(n)

def _read_skills(transcript_path: str, names: tuple[str, ...] = ALL_SKILLS, *, any_one: bool = False) -> set[str]:
    found: set[str] = set()
    if not names: return found
    try:
        with open(transcript_path, "rb") as fh:
            for line in fh:
                _scan_read_line(line, found, names)
                if found and (any_one or len(found) >= len(names)): break
    except OSError: pass
    return found

def _orca_root() -> str:
    return os.path.realpath(
        os.path.expanduser(os.environ.get("ORCA_ROOT") or "~/.orca")
    )


_RELAY_JS = (
    "const{DatabaseSync}=require('node:sqlite'),db=new DatabaseSync(process.env.PCP_ORCH_DB,{readOnly:true});"
    "try{db.exec('PRAGMA query_only=ON;PRAGMA busy_timeout=1000');}catch(e){}"
    "const runs={};for(const r of db.prepare('SELECT id,coordinator_orca_session_id c FROM runs').all())if(r.id&&r.c)runs[String(r.id).trim().toLowerCase()]=String(r.c).trim().toLowerCase();"
    "const sidOf=h=>{h=String(h||'').trim().toLowerCase();return h.startsWith('orca_session_id:')?h.slice(16).trim():(h.startsWith('run:')?runs[h.slice(4).trim()]||'':'');};"
    "const re=/\\[rollover-relay(?::[^\\]]*)?\\]/;"
    "const rows=db.prepare(\"SELECT m.from_handle fh,m.to_handle th,m.subject s,m.body b FROM messages m JOIN bot_requests br ON br.message_id=m.id WHERE br.from_bot_id=br.to_bot_id AND br.from_bot_id IS NOT NULL AND br.from_bot_id!='' AND br.purpose='handoff' AND (m.body LIKE '%[rollover-relay%' OR m.subject LIKE '%[rollover-relay%') ORDER BY m.created_at DESC,m.sequence DESC\").all();"
    "const sid=String(process.env.PCP_SID||'').trim().toLowerCase();let out={};"
    "for(const r of rows){if(!re.test(String(r.s||''))&&!re.test(String(r.b||'')))continue;const old=sidOf(r.fh),nw=sidOf(r.th);if(old===sid&&nw&&nw!==old){out={new_sid:nw,subject:String(r.s||'')};break;}}"
    "process.stdout.write(JSON.stringify(out));"
)


def _relay_title_open(adb: str, cand: str) -> str | None:
    try:
        conn = sqlite3.connect(f"file:{adb}?mode=ro", uri=True, timeout=0.5)
        try:
            q = "SELECT 1 FROM agent_session_tabs WHERE lower(session_id)=? UNION ALL SELECT 1 FROM agent_session_background WHERE lower(session_id)=? LIMIT 1"
            if not conn.execute(q, (cand, cand)).fetchone(): return None
            row = conn.execute("SELECT json_extract(record_json, '$.conversationName') FROM agent_session_records WHERE lower(session_id)=? LIMIT 1", (cand,)).fetchone()
            return str(row[0]).strip() if row and row[0] else ""
        finally: conn.close()
    except Exception: return None


def _relay_cache_read(sid: str, adb: str) -> tuple[str, str] | None:
    try:
        with open(f"/tmp/claude-out/.pcp_relay_{sid[:8]}.json", encoding="utf-8") as fh: c = json.load(fh)
        ns = str(c.get("new_sid") or "").strip().lower()
        title = _relay_title_open(adb, ns) if ns and ns != sid else None
        if title is not None: return ns, title or str(c.get("subject") or "").strip() or "新子对话"
        if ns: os.remove(f"/tmp/claude-out/.pcp_relay_{sid[:8]}.json")
    except Exception: pass
    return None


def _relay_detect_open() -> tuple[str, str] | None:
    """Cold-path only: detect an open rollover-relay target for the current session (fail-open)."""
    sid = str(os.environ.get("ORCA_AGENT_SESSION_ID") or "").strip().lower()
    if not sid: return None
    root = _orca_root()
    adb = os.environ.get("ORCA_AGENT_SESSION_DB") or os.path.join(root, "agent-session-domain.db")
    odb = os.environ.get("ORCA_ORCHESTRATION_DB") or os.path.join(root, "orchestration.db")
    cached = _relay_cache_read(sid, adb)
    if cached: return cached
    node = os.environ.get("NODE_BIN") or shutil.which("node") or os.path.expanduser("~/.local/bin/node")
    if not odb or not os.path.isfile(odb) or not node or (os.path.sep in node and not os.path.isfile(node)): return None
    try:
        proc = subprocess.run([node, "-e", _RELAY_JS], capture_output=True, text=True, timeout=1.5, env=dict(os.environ, PCP_ORCH_DB=odb, PCP_SID=sid))
        found = json.loads(proc.stdout or "{}") if proc.returncode == 0 else {}
    except Exception: return None
    new_sid = str(found.get("new_sid") or "").strip().lower() if isinstance(found, dict) else ""
    if not new_sid or new_sid == sid: return None
    title = _relay_title_open(adb, new_sid)
    if title is None: return None
    res = (new_sid, title or str(found.get("subject") or "").strip() or "新子对话")
    try:
        os.makedirs("/tmp/claude-out", exist_ok=True)
        with open(f"/tmp/claude-out/.pcp_relay_{sid[:8]}.json", "w", encoding="utf-8") as fh: json.dump({"new_sid": new_sid, "subject": str(found.get("subject") or "")}, fh)
    except Exception: pass
    return res

_IDENTITY_CACHE: dict = {}


def _session_identity() -> tuple[bool, str, str]:
    """Return (is_home, bot_dir, role) via one agent_session_records PK lookup."""
    sid = str(os.environ.get("ORCA_AGENT_SESSION_ID") or "").strip()
    db = os.environ.get("ORCA_AGENT_SESSION_DB") or os.path.join(_orca_root(), "agent-session-domain.db")
    if not sid or not os.path.isfile(db): return False, "", "repo_worker"
    key = (sid, db)
    if key in _IDENTITY_CACHE: return _IDENTITY_CACHE[key]
    result: tuple[bool, str, str] = (False, "", "repo_worker")
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=0.5)
        try:
            row = conn.execute(
                "SELECT json_extract(record_json, '$.conversationName'), json_extract(record_json, '$.launchDirectory') "
                "FROM agent_session_records WHERE session_id IN (?, ?) LIMIT 1", (sid, sid.lower()),
            ).fetchone()
        finally: conn.close()
        real_dir = os.path.realpath(str(row[1])) if row and row[1] else ""
        if real_dir.startswith(os.path.join(_orca_root(), "bots") + os.sep):
            if str(row[0] or "") == "Home": result = (True, real_dir, "home")
            elif os.path.isfile(os.path.join(real_dir, "bot.json")): result = (False, real_dir, "bot_subchat")
    except Exception: pass
    _IDENTITY_CACHE[key] = result
    return result


def _home_bot_dir() -> str:
    is_home, bot_dir, _ = _session_identity()
    return bot_dir if is_home else ""


def _ensure_subchat_card(bot_dir: str, transcript_path: str, event: str) -> str:
    """Write an isolated rollover card directly via parse_transcript/render_card (throttled), or reuse it."""
    sid = str(os.environ.get("ORCA_AGENT_SESSION_ID") or "").strip()
    stem = (sid or Path(transcript_path).stem)[:8].lower()
    card_path = os.path.join(bot_dir, "memory", "handoff-cards", f"subchat-{stem}.md") if bot_dir else os.path.join(WORKER_CARD_DIR, f"handoff-worker-{stem}.md")
    try: st = os.stat(transcript_path)
    except OSError: return card_path
    if event != "SessionStart":
        try:
            with open(card_path, encoding="utf-8", errors="replace") as fh:
                m = re.match(r"^<!--\s*jsonl:(.*?)\s*\|\s*sz:(\d+)\s*\|\s*mt:(\d+)\s*-->$", fh.readline().strip())
            if m and os.path.realpath(m.group(1)) == os.path.realpath(transcript_path) and time.time() - os.path.getmtime(card_path) < 600 and st.st_size - int(m.group(2)) < 1048576: return card_path
        except OSError: pass
    try:
        mod = _load_handoff_module()
        body = mod.render_card(mod.parse_transcript(Path(transcript_path)), Path(transcript_path), scene="rollover", goal_override="", max_lines=40)
        lines = [f"<!-- jsonl:{transcript_path} | sz:{st.st_size} | mt:{st.st_mtime_ns} -->", body.rstrip("\n")]
        if bot_dir and sid:
            scratch = os.path.join(_orca_root(), "chat-scratch", hashlib.sha256(sid.encode()).hexdigest()[:32])
            if os.path.isdir(scratch): lines.append(f"- **Scratch 目录**：{scratch}")
        os.makedirs(os.path.dirname(card_path), exist_ok=True)
        mod._atomic_write(card_path, ("\n".join(lines) + "\n").encode("utf-8"))
    except Exception: pass
    return card_path


def _transcript_stats(transcript_path: str, *, skip_scan_above: int | None = None) -> tuple[int, int, int]:
    """Return (size_bytes, compact_count, assistant_calls) using a lightweight stat cache to avoid hot-path rescans."""
    if not transcript_path or not os.path.isfile(transcript_path):
        return 0, 0, 0
    try:
        st = os.stat(transcript_path)
    except OSError:
        return 0, 0, 0
    size_bytes = st.st_size
    cache_dir = WORKER_CARD_DIR
    key = re.sub(r"[^a-zA-Z0-9_-]", "", os.path.basename(transcript_path))[:48] or "x"
    cache_path = os.path.join(cache_dir, f".pcp_compact_{key}.json")
    try:
        with open(cache_path, encoding="utf-8") as cf:
            c = json.load(cf)
        if c.get("p") == transcript_path and c.get("sz") == size_bytes and c.get("mt") == st.st_mtime_ns and "c" in c:
            return size_bytes, int(c.get("n") or 0), int(c.get("c") or 0)
    except Exception:
        pass
    if skip_scan_above is not None and size_bytes >= skip_scan_above:
        return size_bytes, 0, 0
    compacts = 0
    calls = 0
    try:
        seen_ids: set = set()
        no_id = 0
        with open(transcript_path, "rb") as fh:
            for line in fh:
                wants_compact = COMPACT_NEEDLE in line and b'"subtype"' in line
                wants_call = b'"assistant"' in line and b'"type"' in line
                if not (wants_compact or wants_call):
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                if wants_compact and obj.get("subtype") == "compact_boundary":
                    compacts += 1
                if obj.get("type") == "assistant":
                    msg = obj.get("message")
                    mid = msg.get("id") if isinstance(msg, dict) else None
                    if mid:
                        try:
                            seen_ids.add(mid)
                        except TypeError:
                            no_id += 1
                    else:
                        no_id += 1
        calls = len(seen_ids) + no_id
        os.makedirs(cache_dir, exist_ok=True)
        with open(cache_path, "w", encoding="utf-8") as cf:
            json.dump({"p": transcript_path, "sz": size_bytes, "mt": st.st_mtime_ns, "n": compacts, "c": calls}, cf)
    except OSError:
        pass
    return size_bytes, compacts, calls


def _build_message(
    *,
    event: str,
    is_home: bool,
    transcript_path: str,
    size_bytes: int,
    compacts: int,
    calls: int = 0,
    is_compact_start: bool = False,
    bot_dir: str = "",
) -> tuple[str | None, str]:
    size_mb = size_bytes / (1024.0 * 1024.0)
    effective_compacts = max(compacts, 1) if is_compact_start else compacts

    if is_home and (effective_compacts >= HOME_COMPACT_MIN or size_bytes >= HOME_SIZE_BYTES):
        carryover_skip = size_bytes < HOME_SIZE_BYTES and _is_home_carryover_only(transcript_path)
        if carryover_skip:
            _tel("skip", "home_carryover_only")
        else:
            msg = (
                f"⚠️ [Home 换新提醒] Home 已达换新阈值（当前 {size_mb:.2f}MB / 压缩 {effective_compacts} 次，"
                "阈值 >=4MB 或 >=1 次压缩）。本轮请正常完整回复 Owner，**严禁在回复真人对话的同一轮调用 `orca bot new-chat`**"
                "（会当场 SIGKILL 吞掉本轮回复并留下空窗口）；空闲 >=15 分钟后将由 `cron_cleanup_chats.py` 自动安全换新并回显最后 3 句。"
            )
            if event == "SessionStart" and transcript_path:
                msg = f"[post_compact_pointer] Compaction #{effective_compacts} (`{transcript_path}`).\n" + msg
            return msg, f"home_soft:{size_mb:.1f}MB:c{effective_compacts}"

    limit_bytes = WORKER_SIZE_BYTES
    calls_trigger = bool(bot_dir) and not is_home and calls >= SUBCHAT_CALLS_MIN
    if (not is_home) and (effective_compacts >= WORKER_COMPACT_MIN or size_bytes >= limit_bytes or calls_trigger):
        card_path = _ensure_subchat_card(bot_dir, transcript_path, event)
        limit_mb = limit_bytes / (1024.0 * 1024.0)
        if bot_dir:
            relay = _relay_detect_open()
            if relay is not None:
                new_sid, new_title = relay
                new_sid8 = new_sid[:8]
                msg = (
                    f"ℹ️ [已拉起接力新子对话 · 防重入] 本子对话已交接至「{new_title}」（chat:{new_sid8}），**严禁重复拉起第二个接力新子对话**，严禁自关旧对话。若本轮仅是接力新子对话的销账回执（Re:）且无 Owner 新提问，请直接回复 NO_REPLY 静默收口；若有 Owner 新提问，正常答复后在文末 1 行提醒 Owner 点进「{new_title}」续聊即可。"
                )
                if event == "SessionStart" and transcript_path:
                    msg = f"[post_compact_pointer] Compaction #{effective_compacts} (`{transcript_path}`).\n" + msg
                return msg, f"relay_already_open:{new_sid8}"
            bot_name = "<你的Bot名>"
            try:
                with open(os.path.join(bot_dir, "bot.json"), encoding="utf-8") as fh: bdata = json.load(fh)
                if isinstance(bdata, dict) and str(bdata.get("name") or "").strip(): bot_name = str(bdata["name"]).strip()
            except Exception: pass
            sid = str(os.environ.get("ORCA_AGENT_SESSION_ID") or "").strip().lower()
            sid8 = sid[:8] if sid else "<sid8>"
            msg = (
                f"⚠️ [子对话轻量换新指令] 当前 Bot 子对话上下文已达换新阈值（{size_mb:.2f}MB / 压缩 {effective_compacts} 次 / 实测 {calls} 轮，阈值 >={limit_mb:g}MB 或 >={WORKER_COMPACT_MIN} 次压缩或 >={SUBCHAT_CALLS_MIN} 轮）。交接卡已落盘：`{card_path}`。请严格遵守 3 条硬规则：\n"
                f"1. 先执行 `orca bot item comment <n> --file {card_path}`，固化卡片与 Scratch 路径（如存在）。\n"
                f"2. **入站先销再交割 + 两步握手防 `open_bot_requests` 锁死**：先执行 `orca orchestration reply --id <msg>` 销账全部入站请求；若为 Bot 自主子对话向自己发 `--chat new --type handoff` 接力，顺手建议在自交接正文首行带 `[rollover-relay:from={sid8}]`（仅换新接力场景；普通平行拆子话题不带），并要求新会话先 `orca orchestration reply --id <msg>` 销账再续做，旧会话本轮不自关（待接棒回执后再静默关闭）；仅当无活跃 Worker 且无绑定该 `chat_id` 的启用中 `--once` wait/automation 时才可自关。\n"
                "3. **Owner 参与子对话（自动预拉接力新对话，严禁自关）**：先正常答完 Owner 本轮问题，并在**同一轮内**直接自动发起接力新子对话（零额外追问）：\n"
                f"   `orca orchestration send --to bot:{bot_name} --chat new --type handoff --subject '<延续原题的清晰标题>' --body-file <file>`\n"
                f"   要求 `--body-file` 首行含 `[rollover-relay:from={sid8}]` 且明确要求新会话先 `orca orchestration reply --id <msg>` 销账再承接，附交接卡 `{card_path}` 核心要点、关联 Item、Scratch/文件路径与下一步动作。\n"
                "   严禁本轮自关旧对话；回复 Owner 文末附 1 行清晰标出新子对话标题：`已自动为您拉起接力新子对话「<新标题>」，点过去即可接着聊；本旧对话将在确认交接就绪且空闲几分钟后自动关闭。`"
            )
        else:
            msg = (
                f"⚠️ [Worker 强收敛交割指令] 当前 Repo Worker 上下文已膨胀（{size_mb:.2f}MB / 压缩 {effective_compacts} 次，阈值 >={limit_mb:g}MB 或 >={WORKER_COMPACT_MIN} 次压缩）。交接卡已落盘：`{card_path}`。"
                "请在本轮收敛当前子步骤，基于该交接卡交割至新 Worker，禁止继续在超长历史中追加探索！"
            )
        if event == "SessionStart" and transcript_path:
            msg = f"[post_compact_pointer] Compaction #{effective_compacts} (`{transcript_path}`).\n" + msg
        return msg, f"worker_converge:{size_mb:.1f}MB:c{effective_compacts}:m{calls}"

    if event == "SessionStart":
        if compacts == 0 and not is_compact_start:
            return None, ""
        parts = [f"[post_compact_pointer] 本会话已完成第 {effective_compacts} 次上下文自动压缩（{size_mb:.2f}MB）。"]
        if transcript_path:
            parts.append(
                f"原始完整历史记录保存在 `{transcript_path}`；"
                "若摘要缺失具体行号/参数/报错细节，请用 `rg -n` 按关键词定点检索该 `.jsonl`，避免整文件重读或凭记忆猜测。"
            )
        return "\n".join(parts), f"compact_pointer:c{effective_compacts}"

    return None, ""


_PREAMBLE_PREFIXES = (
    "[Orca:", "[Orca rules update]", "[Your memory/", "[Your MEMORY.md", "[Your SOUL.md",
    "[The skills from your linked projects", "[Since your last message:",
)
_PREAMBLE_NOISE_PREFIXES = (
    "──── From:", "---- From:", "[Orca:", "[Orca sent ", "This session is being continued",
    "You are working inside Orca",
)


def _strip_orca_preambles(text: str) -> str:
    lines = text.splitlines()
    n, i = len(lines), 0

    def skip_fence(k: int) -> int:
        while k < n and not lines[k].strip():
            k += 1
        if k < n and lines[k].strip().startswith("<<<"):
            k += 1
            while k < n and lines[k].strip() != ">>>":
                k += 1
            if k < n:
                k += 1
        return k

    while i < n:
        while i < n and not lines[i].strip():
            i += 1
        if i >= n:
            return ""
        head = lines[i].strip()
        if not head.startswith(_PREAMBLE_PREFIXES):
            break
        skills = head.startswith("[The skills from your linked projects")
        soul = head.startswith("[Your SOUL.md")
        mem = head.startswith(("[Your memory/", "[Your MEMORY.md"))
        since = head.startswith("[Since your last message:")
        i += 1
        if since:
            depth = head.count("[") - head.count("]")
            j = i
            while depth > 0 and j < n:
                depth += lines[j].count("[") - lines[j].count("]")
                j += 1
            if depth > 0:
                i -= 1
                break
            i = j
        elif skills:
            while i < n and not lines[i].strip():
                i += 1
            if i < n and lines[i].strip() == "## Skills from linked projects":
                i += 1
            while i < n and not lines[i].strip():
                i += 1
            while i < n and lines[i].strip().startswith("Skills from "):
                i += 1
                while i < n and (not lines[i].strip() or lines[i].strip().startswith("- ")):
                    i += 1
                while i < n and not lines[i].strip():
                    i += 1
        elif soul:
            while i < n:
                cur = lines[i].strip()
                if cur.startswith(_PREAMBLE_PREFIXES + _PREAMBLE_NOISE_PREFIXES) or _FROM_HEAD_RE.match(cur):
                    break
                if cur.startswith("<<<"):
                    i = skip_fence(i)
                    break
                if cur == "## Never":
                    i += 1
                    while i < n and (not lines[i].strip() or lines[i].strip().startswith("- ")):
                        i += 1
                    break
                i += 1
        elif mem:
            while i < n:
                cur = lines[i].strip()
                if (not cur or cur.startswith(("Changed:", "Added:", "Removed:", "New:", "Deleted:"))
                        or re.match(r"^\(\d+ more changed", cur)):
                    i += 1
                elif cur.startswith("<<<"):
                    i = skip_fence(i)
                else:
                    break
        else:
            depth = head.count("[") - head.count("]")
            if depth > 0:
                block_start = i - 1
                in_fence = False
                while i < n and depth > 0:
                    cur = lines[i].strip()
                    if in_fence:
                        if cur == ">>>":
                            in_fence = False
                    elif cur.startswith("<<<"):
                        in_fence = True
                    else:
                        depth += cur.count("[") - cur.count("]")
                    i += 1
                if depth > 0:
                    i = block_start
                    break
            else:
                while True:
                    j = i
                    while j < n and not lines[j].strip():
                        j += 1
                    if j < n and lines[j].strip().startswith("<<<"):
                        i = skip_fence(j)
                    else:
                        break
    return "\n".join(lines[i:]).strip()


def _strip_prompt_preambles(prompt: str) -> str:
    """Strip leading Orca system preamble blocks and injected system-reminders from a prompt."""
    text = _REMINDER_RE.sub("", prompt or "").strip()
    return _strip_orca_preambles(text)


_NEEDS_YOU_MAX_ITEMS = 5
_NEEDS_YOU_TITLE_MAX = 36


def _is_owner_direct_prompt(prompt: str) -> bool:
    raw = (prompt or "").strip()
    if not raw or _CONT_RE.match(raw) or raw.startswith(_META_PREFIXES) or _WORKER_PREAMBLE in raw:
        return False
    stripped = _strip_prompt_preambles(raw)
    if not stripped or stripped.startswith(_META_PREFIXES) or _WORKER_PREAMBLE in stripped:
        return False
    if _FROM_HEAD_RE.match(stripped) or stripped.startswith(("──── From:", "---- From:")):
        return False
    if _chat_BRIDGE_HEAD_RE.match(stripped) or "<<<chat_MESSAGE_BEGIN" in stripped:
        return False
    if "ORCA:SIDE-CHAT" in stripped or "[自动换新]" in stripped:
        return False
    if stripped.startswith(("[Orca", "<task-notification>")):
        return False
    return True


def _owner_bot_id(bot_dir: str) -> str:
    if not bot_dir:
        return ""
    key = ("owner_bot_id", bot_dir)
    if key in _IDENTITY_CACHE:
        return _IDENTITY_CACHE[key]
    bot_id = ""
    try:
        with open(os.path.join(bot_dir, "bot.json"), encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            bot_id = str(data.get("id") or "").strip()
    except Exception:
        bot_id = ""
    _IDENTITY_CACHE[key] = bot_id
    return bot_id


def _needs_you_items_for_session(sid: str, bot_dir: str) -> list[tuple[object, object]]:
    db = os.environ.get("ORCA_BOT_ITEMS_DB") or os.path.join(_orca_root(), "bot-items.sqlite")
    if not db or not os.path.isfile(db):
        return []
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=0.5)
        try:
            owner_id = _owner_bot_id(bot_dir)
            if owner_id:
                rows = conn.execute(
                    "SELECT uid, number, title, chat_id FROM items "
                    "WHERE owner_bot_id = ? AND status = 'needs_you' "
                    "ORDER BY last_activity_at DESC LIMIT 20",
                    (owner_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT uid, number, title, chat_id FROM items "
                    "WHERE status = 'needs_you' ORDER BY last_activity_at DESC LIMIT 20"
                ).fetchall()
            if not rows:
                return []
            sid_l = sid.lower()
            matched: list[tuple[object, object]] = []
            for uid, number, title, chat_id in rows:
                if str(chat_id or "").strip().lower() == sid_l:
                    matched.append((number, title))
                    continue
                hit = conn.execute(
                    "SELECT json_extract(actor, '$.chatId') FROM item_events "
                    "WHERE item_uid = ? AND kind = 'status' AND json_extract(data, '$.to') = 'needs_you' "
                    "ORDER BY id DESC LIMIT 1",
                    (uid,),
                ).fetchone()
                if hit and str(hit[0] or "").strip().lower() == sid_l:
                    matched.append((number, title))
            return matched
        finally:
            conn.close()
    except Exception:
        return []


def _needs_you_guard_message(items: list[tuple[object, object]]) -> tuple[str, str]:
    shown: list[str] = []
    ids: list[str] = []
    for number, title in items[:_NEEDS_YOU_MAX_ITEMS]:
        text = " ".join(str(title or "").split())
        if len(text) > _NEEDS_YOU_TITLE_MAX:
            text = text[:_NEEDS_YOU_TITLE_MAX]
        shown.append(f"#{number} {text}" if text else f"#{number}")
        ids.append(str(number))
    msg = (
        "[needs-you-guard] 当前对话存在未销账 Needs you 事项（" + "；".join(shown) + "）："
        "若 Owner 本轮已在聊天框拍板，严禁只写评论不销卡；因 CLI 禁 `needs-you` 直跳 `waiting`，"
        "须先 `orca bot item set <id> --status in-progress` 销卡再切 `waiting`/`done`。"
    )
    return msg, "needs_you:" + ",".join(ids)


def _consume_home_tail(bot_dir: str, transcript_path: str, prompt: str) -> tuple[str | None, str]:
    """One-shot consume memory/last-home-tail.md for the new Home session."""
    tail_path = os.path.join(bot_dir, "memory", "last-home-tail.md")
    try:
        st = os.lstat(tail_path)
        if not stat.S_ISREG(st.st_mode) or not (0 < st.st_size <= 4096) or time.time() - st.st_mtime >= 86400:
            return None, ""
        with open(tail_path, encoding="utf-8", errors="replace") as fh:
            content = fh.read()
    except OSError:
        return None, ""
    lines = content.splitlines()
    first = lines[0].strip() if lines else ""
    m = re.match(r"<!--\s*old_jsonl:\s*(.*?)\s*\|.*-->", first)
    if not m or not m.group(1).strip():
        return None, ""
    old_jsonl = m.group(1).strip()
    tp_real = os.path.realpath(transcript_path) if transcript_path else ""
    same_real = bool(tp_real) and os.path.realpath(old_jsonl) == tp_real
    same_base = bool(os.path.basename(old_jsonl)) and os.path.basename(old_jsonl) == os.path.basename(transcript_path)
    if same_real or same_base:
        return None, ""
    try:
        os.replace(tail_path, os.path.join(bot_dir, "memory", "last-home-tail.consumed.md"))
    except FileNotFoundError:
        return None, ""
    body = "\n".join(lines[1:]).strip()
    if not body:
        return None, ""
    clean = _strip_prompt_preambles(prompt)
    if "ORCA:SIDE-CHAT" in clean or "[自动换新]" in clean or clean.startswith(("──── From:", "---- From:")):
        if not body.rstrip().endswith(HOME_TAIL_MARKER):
            body = body.rstrip() + "\n" + HOME_TAIL_MARKER
        note = (
            f"以上为上一轮 Home 最后 3 句人机对话。本次为换新自动唤醒，请**把上述最后 3 句连同末尾 `{HOME_TAIL_MARKER}` 标记原样输出（禁止二次压缩、改写或截断，不要 NO_REPLY）**；"
            f"仅当确有需向 Owner 汇报的唤醒事项时才在其后补充，且补充时勿在文末保留该 `{HOME_TAIL_MARKER}` 标记。"
        )
        return f"{body}\n\n{note}", "home_tail:wake"
    body = re.sub(r"(?:\r?\n)?\s*" + re.escape(HOME_TAIL_MARKER) + r"\s*$", "", body).rstrip()
    if not body:
        return None, ""
    note = "以上为上一轮 Home 最后 3 句人机对话。请先在回复开头将上述最后 3 句原样输出（禁止二次压缩、改写或截断）以衔接上一轮上下文，再直接回答 Owner 当前消息。"
    return f"{body}\n\n{note}", "home_tail:owner"


def main() -> int:
    action = "pass"
    detail = ""
    event = ""
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            print("{}")
            return 0
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            print("{}")
            return 0

        event = str(payload.get("hook_event_name") or "SessionStart").strip()
        if event not in ("SessionStart", "UserPromptSubmit"):
            print("{}")
            return 0
        source = str(payload.get("source") or "").strip() if event == "SessionStart" else ""
        if event == "SessionStart" and source and source != "compact":
            print("{}")
            return 0
        is_compact_start = event == "SessionStart" and source == "compact"

        transcript_path = str(payload.get("transcript_path") or "").strip()
        is_home, bot_dir, role = _session_identity()
        skip_above = (0 if is_compact_start else HOME_SIZE_BYTES) if is_home else (WORKER_SIZE_BYTES if event == "UserPromptSubmit" else None)
        size_bytes, compacts, calls = _transcript_stats(transcript_path, skip_scan_above=skip_above)

        msg, detail = _build_message(
            event=event,
            is_home=is_home,
            transcript_path=transcript_path,
            size_bytes=size_bytes,
            compacts=compacts,
            calls=calls,
            is_compact_start=is_compact_start,
            bot_dir=bot_dir,
        )
        if event == "UserPromptSubmit" and is_home and bot_dir:
            tail_msg, tail_detail = _consume_home_tail(bot_dir, transcript_path, str(payload.get("prompt") or ""))
            if tail_msg:
                msg = f"{msg}\n\n{tail_msg}" if msg else tail_msg
            if tail_detail:
                detail = f"{detail}|{tail_detail}" if detail else tail_detail
        prompt = payload.get("prompt")
        if event == "UserPromptSubmit" and isinstance(prompt, str) and prompt.strip() and (cands := _match_skills(prompt)):
            read = _read_skills(transcript_path, tuple(cands))
            hits = [n for n in cands if n not in read][:3]
            if hits:
                msg = (f"{msg}\n\n" if msg else "") + _perf_hint(hits)
                _tel("skill_route_inject", ",".join(hits), skills=hits)
        sid = str(os.environ.get("ORCA_AGENT_SESSION_ID") or "").strip()
        if (
            event == "UserPromptSubmit"
            and role in ("home", "bot_subchat")
            and sid
            and _is_owner_direct_prompt(prompt if isinstance(prompt, str) else "")
        ):
            ny_items = _needs_you_items_for_session(sid, bot_dir)
            if ny_items:
                ny_msg, ny_detail = _needs_you_guard_message(ny_items)
                msg = f"{msg}\n\n{ny_msg}" if msg else ny_msg
                detail = f"{detail}|{ny_detail}" if detail else ny_detail
        if not msg:
            print("{}")
            return 0

        out = {
            "hookSpecificOutput": {
                "hookEventName": event,
                "additionalContext": msg,
            }
        }
        print(json.dumps(out, ensure_ascii=False))
        action = "inject" if detail else action
        return 0
    except Exception:
        print("{}")
        return 0
    finally:
        if event == "SessionStart" or action == "inject":
            _tel(action, detail)


if __name__ == "__main__":
    sys.exit(main())
