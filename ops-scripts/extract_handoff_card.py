#!/usr/bin/env python3
"""Zero-token structured Handoff Card extractor from a Claude Code .jsonl transcript.

Usage:
  python3 extract_handoff_card.py --jsonl <path> [--goal '...'] [--scene rollover] [--max-lines 40]

Pure Python stdlib. Streams line-by-line so large transcripts (>30MB) finish in <1s.
Guaranteed output <= --max-lines (default 40).
"""
import argparse
import json
import os
import re
import sys
from collections import OrderedDict
from pathlib import Path

VERIFY_CMD_RE = re.compile(
    r"\b(pytest|py\.test|unittest|ctest|ninja|cargo\s+(?:test|check|clippy|build)|"
    r"go\s+test|npm\s+(?:test|run\s+(?:test|build))|audit-public-safety|"
    r"collect_daily_facts|pre_bash_guard|pre_read_guard|post_compact_pointer|"
    r"repomap|extract_handoff_card|git\s+diff\s+--exit-code|gh\s+pr\s+checks)\b",
    re.I,
)
COMMIT_SHA_RE = re.compile(r"\[([A-Za-z0-9_./-]+)\s+([0-9a-f]{7,40})\]")
FAIL_HINT_RE = re.compile(r"(Exit code [1-9]|FAILED|AssertionError|Traceback|ERROR:|exit=[1-9])")


def _clean_one_line(text: str, limit: int = 110) -> str:
    s = re.sub(r"\s+", " ", (text or "")).strip()
    if len(s) > limit:
        return s[: limit - 1].rstrip() + "…"
    return s


def _extract_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for blk in content:
            if isinstance(blk, dict):
                if blk.get("type") == "text" and isinstance(blk.get("text"), str):
                    parts.append(blk["text"])
                elif isinstance(blk.get("content"), str):
                    parts.append(blk["content"])
        return "\n".join(parts)
    return ""


def _strip_system_tags(text: str) -> str:
    t = re.sub(r"<system-reminder>.*?</system-reminder>", "", text, flags=re.S)
    t = re.sub(r"<[^>]+>", "", t)
    return t.strip()


def parse_transcript(jsonl_path: Path) -> dict:
    session_id = jsonl_path.stem
    cwd = ""
    git_branch = ""
    compacts = 0
    user_turns = 0
    first_user_goal = ""
    edited_files = OrderedDict()  # path -> count
    seen_tool_ids = set()
    commits = []  # (branch, sha)
    pending_bash = {}  # tool_use_id -> cmd
    passed_checks = []  # (seq, cmd_short, hint)
    failed_checks = []  # (seq, cmd_short, hint)
    seq = 0
    last_assistant_texts = []

    with jsonl_path.open("r", encoding="utf-8", errors="ignore") as fp:
        for raw_line in fp:
            if not raw_line.strip():
                continue
            if '"compact_boundary"' in raw_line:
                try:
                    obj = json.loads(raw_line)
                    if obj.get("subtype") == "compact_boundary":
                        compacts += 1
                        continue
                except Exception:
                    pass
            try:
                obj = json.loads(raw_line)
            except Exception:
                continue

            if not cwd and isinstance(obj.get("cwd"), str) and obj["cwd"]:
                cwd = obj["cwd"]
            if isinstance(obj.get("gitBranch"), str) and obj["gitBranch"]:
                git_branch = obj["gitBranch"]

            msg = obj.get("message")
            if not isinstance(msg, dict):
                continue
            role = msg.get("role")
            content = msg.get("content")

            if role == "user":
                has_human_text = False
                if isinstance(content, str) and _strip_system_tags(content):
                    has_human_text = True
                elif isinstance(content, list):
                    for blk in content:
                        if not isinstance(blk, dict):
                            continue
                        if blk.get("type") == "text" and _strip_system_tags(blk.get("text") or ""):
                            has_human_text = True
                        elif blk.get("type") == "tool_result":
                            tid = blk.get("tool_use_id")
                            res_txt = _extract_text(blk.get("content"))
                            is_err = bool(blk.get("is_error"))
                            if tid and tid in pending_bash:
                                cmd = pending_bash.pop(tid)
                                for m in COMMIT_SHA_RE.finditer(res_txt):
                                    commits.append((m.group(1), m.group(2)[:10]))
                                if VERIFY_CMD_RE.search(cmd):
                                    seq += 1
                                    short_cmd = _clean_one_line(cmd, 68)
                                    bad = is_err or bool(FAIL_HINT_RE.search(res_txt))
                                    snippet = _clean_one_line(
                                        (res_txt.strip().splitlines()[-1] if res_txt.strip() else ""),
                                        60,
                                    )
                                    if bad:
                                        failed_checks.append((seq, short_cmd, snippet or "failed"))
                                    else:
                                        passed_checks.append((seq, short_cmd, snippet or "ok"))
                if has_human_text:
                    txt = _strip_system_tags(_extract_text(content))
                    if txt and not txt.startswith("This session is being continued"):
                        user_turns += 1
                        if not first_user_goal:
                            for ln in txt.splitlines():
                                ln = ln.strip().lstrip("#>-* ")
                                if len(ln) >= 6:
                                    first_user_goal = _clean_one_line(ln, 110)
                                    break

            elif role == "assistant" and isinstance(content, list):
                turn_txt = []
                for blk in content:
                    if not isinstance(blk, dict):
                        continue
                    btype = blk.get("type")
                    if btype == "text" and isinstance(blk.get("text"), str):
                        t = blk["text"].strip()
                        if t:
                            turn_txt.append(t)
                    elif btype == "tool_use":
                        tid = blk.get("id")
                        if tid:
                            if tid in seen_tool_ids:
                                continue
                            seen_tool_ids.add(tid)
                        name = blk.get("name", "")
                        inp = blk.get("input") or {}
                        if name in ("Edit", "Write", "NotebookEdit"):
                            fp_val = inp.get("file_path") or inp.get("notebook_path")
                            if isinstance(fp_val, str) and fp_val:
                                edited_files[fp_val] = edited_files.get(fp_val, 0) + 1
                        elif name == "Bash":
                            cmd = inp.get("command")
                            if isinstance(cmd, str) and tid:
                                pending_bash[tid] = cmd
                if turn_txt:
                    last_assistant_texts.append("\n".join(turn_txt))
                    if len(last_assistant_texts) > 3:
                        last_assistant_texts.pop(0)

    return {
        "session_id": session_id,
        "cwd": cwd or "(unknown)",
        "git_branch": git_branch,
        "compacts": compacts,
        "user_turns": user_turns,
        "first_user_goal": first_user_goal or "(请补充一句话任务目标)",
        "edited_files": list(edited_files.items()),
        "commits": commits[-5:],
        "passed_checks": passed_checks[-5:],
        "failed_checks": failed_checks[-5:],
        "last_assistant_texts": last_assistant_texts,
    }


def _shorten_path(p: str, cwd: str) -> str:
    home = str(Path.home())
    if cwd and cwd != "(unknown)" and p.startswith(cwd.rstrip("/") + "/"):
        return p[len(cwd.rstrip("/")) + 1 :]
    if p.startswith(home + "/"):
        return "~/" + p[len(home) + 1 :]
    return p


def _extract_bullets(texts: list, limit: int = 3) -> list:
    bullets = []
    for txt in reversed(texts):
        for ln in txt.splitlines():
            s = ln.strip()
            if not s or s.startswith("```") or s.startswith("|"):
                continue
            if s.startswith(("- ", "* ", "1. ", "2. ", "3. ")) or "结论" in s or "禁止" in s or "保留" in s:
                cleaned = _clean_one_line(s.lstrip("-*0123456789. "), 105)
                if len(cleaned) >= 8 and cleaned not in bullets:
                    bullets.append(cleaned)
                    if len(bullets) >= limit:
                        return bullets
    if not bullets and texts:
        last_ln = _clean_one_line(texts[-1].splitlines()[-1], 105)
        if last_ln:
            bullets.append(last_ln)
    return bullets


def render_card(data: dict, jsonl_path: Path, scene: str, goal_override: str, max_lines: int) -> str:
    goal = _clean_one_line(goal_override, 115) if goal_override else data["first_user_goal"]
    cwd = data["cwd"]
    lines = [
        f"## Handoff Card ({scene})",
        f"- **目标**：{goal}",
        f"- **会话概况**：`{data['session_id'][:16]}` · `cwd={_shorten_path(cwd, '')}` · 压缩=`{data['compacts']}次` · 用户轮次=`{data['user_turns']}`",
    ]

    # Edited files & commits
    files = data["edited_files"]
    if files:
        shown = [f"`{_shorten_path(p, cwd)}`" + (f"(×{c})" if c > 1 else "") for p, c in files[-8:]]
        extra = f"（共 {len(files)} 个，示最近 8 个）" if len(files) > 8 else ""
        lines.append(f"- **已改文件**{extra}：{', '.join(shown)}")
    else:
        lines.append("- **已改文件**：无（纯只读/探测会话）")

    if data["commits"]:
        c_str = ", ".join(f"`{br}@{sha}`" for br, sha in data["commits"][-3:])
        lines.append(f"- **Commit / 分支**：{c_str}")
    elif data["git_branch"]:
        lines.append(f"- **Commit / 分支**：`{data['git_branch']}`（本次对话未见新 commit）")
    else:
        lines.append("- **Commit / 分支**：`uncommitted / non-git`")

    # Verification status
    lines.append("- **验证状态**：")
    if data["passed_checks"]:
        for _, cmd, hint in data["passed_checks"][-3:]:
            lines.append(f"  - 已通过：`{cmd}` → {hint}")
    else:
        lines.append("  - 已通过：（未在 Bash 历史中自动识别到标准测试命令，请按需补充）")

    last_pass_seq = data["passed_checks"][-1][0] if data["passed_checks"] else 0
    unresolved_fails = [(s, c, h) for s, c, h in data["failed_checks"] if s > last_pass_seq]
    if unresolved_fails:
        for _, cmd, hint in unresolved_fails[-3:]:
            lines.append(f"  - 失败/阻塞：`{cmd}` → {hint}")
    elif data["failed_checks"]:
        _, cmd, hint = data["failed_checks"][-1]
        lines.append(f"  - 失败/阻塞：当前无未决失败（历史曾失败 1 条 `{cmd[:45]}`，后续已有更新验证通过）")
    else:
        lines.append("  - 失败/阻塞：无")

    # Key decisions / do-not-regress points
    bullets = _extract_bullets(data["last_assistant_texts"], limit=3)
    lines.append("- **关键决策 / 禁止回退点**（交接前请人工核对）：")
    if bullets:
        for b in bullets:
            lines.append(f"  - {b}")
    else:
        lines.append("  - （请补充关键约束、已排除方案与禁止回退点）")

    # Exact next step
    lines.append("- **精确下一步动作**：")
    if unresolved_fails:
        _, last_cmd, last_err = unresolved_fails[-1]
        lines.append(f"  1. 先定位并修复失败验证 `{last_cmd}`（{last_err}），再推进后续项。")
    else:
        lines.append("  1. （请填写接棒后首条可执行动作：目标文件 / 命令 / 验收标准）")

    # Raw context pointer
    lines.append(
        f"- **原始上下文指针**：`{jsonl_path}`（缺细节用 `rg -n '<关键词>' '{jsonl_path}'` 定点查，禁整读）"
    )

    if len(lines) > max_lines:
        keep_tail = lines[-1]
        lines = lines[: max_lines - 2] + ["- …（已按上限截断，详见原始 .jsonl）", keep_tail]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="Zero-token Handoff Card extractor from Claude Code .jsonl")
    ap.add_argument("--jsonl", required=True, help="Path to Claude Code session .jsonl transcript")
    ap.add_argument("--goal", default="", help="Optional explicit one-line goal override")
    ap.add_argument(
        "--scene",
        default="rollover",
        choices=["rollover", "cross-bot", "worker-relay"],
        help="Handoff scenario tag",
    )
    ap.add_argument("--max-lines", type=int, default=40, help="Hard line cap (default 40)")
    args = ap.parse_args()

    jp = Path(args.jsonl).expanduser().resolve()
    if not jp.is_file():
        print(f"ERROR: jsonl not found: {jp}", file=sys.stderr)
        return 2

    data = parse_transcript(jp)
    card = render_card(data, jp, args.scene, args.goal, max(12, args.max_lines))
    print(card)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
