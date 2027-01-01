#!/usr/bin/env python3
"""Unified review launcher (Item 610): 4-stage STAGES table + single run_stage; SQLite work_ledger only; zero JSON."""
import argparse, json, os, re, shlex, subprocess, sys
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path: sys.path.insert(0, _SCRIPT_DIR)
import work_ledger as wl
import prep_review_pack as prep
from common import protocols
ORCA_BIN = os.environ.get("ORCA_CLI_COMMAND", "orca")
REASONING_MODEL = "provider-secondary/reasoning-model[1m]"
FRONTIER_MODEL = "auto/frontier-model[1m]"
LEVELS = ("L0", "L1", "L2", "L3"); LEVEL_RANK = {name: rank for rank, name in enumerate(LEVELS)}
STAGES = {
    "find": {"role": "a3", "prep_mode": "full", "require_test_gate": True, "counts_toward_round_cap": True, "allow_exempt": False},
    "verify": {"role": "a4", "prep_mode": "full", "require_test_gate": True, "counts_toward_round_cap": True, "allow_exempt": False},
    "slim-final": {"role": "a4", "prep_mode": "full", "require_test_gate": True, "counts_toward_round_cap": False, "allow_exempt": True},
    "local-light": {"role": "a4", "prep_mode": "local-light", "require_test_gate": True, "counts_toward_round_cap": True, "allow_exempt": False},
}
ALIASES = {"start": "find", "verify": "verify", "slim-final": "slim-final", "local-light": "local-light"}
SLIM_FINAL_EXEMPT_REASON = "single-round small/L0-L1 exempt"
VERDICT_SCHEMA = '{"p0": int, "p1": int, "p2_count": int, "blocking": bool, "summary": "...", "redundant_dead_branch_only": bool (optional), "affected_lines": int (optional)}'
BLOCKING_RULE = "blocking = (p0 > 0 or p1 > 0)"
A4_EXHAUSTIVE_SCAN_GUARD = "A4 穷尽扫描硬约束：任何死分支/重复守卫/冗余兜底 P1，本轮必须对全部改动函数和同控制流穷尽扫一次并列齐全部同类实例，禁止局部一处导致多轮挤牙膏。"
A4_MICRO_ROUND_GUARD = "R2+ 微冗余死分支拦截：连续两轮仅存 <20 行同类冗余直接输出 REJECT_DESIGN，要求 A2 整单减法，不得续微补丁。"
A4_TRIGGER_PROBABILITY_GATE = "A4 触发概率硬门禁：每条阻断型 P1 必须同时写明①高频真实触发场景与②无兜底实质后果；本机内部脚本罕见 shell 语法边缘、低概率竞态/TOCTOU 与本地单测辅助代码洁癖一律直落 P2，严禁定 P1 阻断。"
LOCAL_LIGHT_ESCALATE_REDLINES = "local-light 收窄 ESCALATE_TO_L2 红线（尤其 ops/bridge 已过 bot:测试员 真机 E2E）：仅限三条唯一红线——①数据丢失/库损坏、②并发/死锁、③安全/外发越权；严禁因罕见语法边缘或单测辅助代码触发升档！"
SLIM_FINAL_ITEMS = ("(a) 整单结构精简：跨文件死代码、过度拆碎封装/冗余胶水层、重复实现；单调用方的通用基础工具应留基础层。",
    "(b) 测试精简：零散补丁式特化单测、冗余 fixture、可合并的等价用例。",
    "(c) 热路径语法级确定性开销：直接从源码语法确定的热路径冗余拷贝/分配/重复扫描/锁竞争，禁止无实证性能猜想与风格洁癖定为 P1。")
SPEC_GUARD = ("纯只读审查；严禁调用内置 Skill（code-review/enhance/simplify 等）或 Agent 隐式扇出子代理；严禁修改源码、执行外部写操作或创建任何文件（唯一写入是通过 work_ledger.py review-submit 写台账）。"
              "已提供唯一只读包 review_bundle.md（含完整 BASE..HEAD diff、全部改动符号与完整静态事实卡），请先 Read；严禁无故全量重跑 git diff/git show 或用 sed/head/cat 绕过 Read；"
              "严禁读取或写 manifest.json/verdict.json/smoke_evidence.json/slim_final_meta.json/review_dispatches.json/review_rounds.json 或任何 JSON/JSONL 产物。")
REVIEW_STEP0_INSTRUCTION = ("第 0 步（测试首检）：审查代码前，先看 review_bundle.md 第 0 节已通过测试结论与改动测试文件，确认是否覆盖本模块真实核心场景端到端验证"
    "（接近真实业务的输入 + 下游真正依赖的输出内容断言，而非仅验证不报错、文件存在或纯假数据自证）。若核心场景端到端缺失，直接以 test_rejected 打回测试轮"
    "（不计入 3 轮代码审查封顶）；仅限主链路与核心能力缺口，严禁拿罕见边角或极端输入动用打回权。")
def _level_arg(value):
    level = str(value).strip().upper()
    if level not in ("L1", "L2", "L3"): raise argparse.ArgumentTypeError(f"invalid level {value!r}; choose L1, L2, or L3")
    return level
def _safe_slug(value, fallback="x"):
    text = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(value or "")).strip("-.")
    return text[:64] or fallback
def _git(repo, *argv):
    try: p = subprocess.run(["git", "-C", str(repo), *argv], capture_output=True, text=True, timeout=15); return p.stdout.strip() if p.returncode == 0 else None
    except Exception: return None
def _rev_commit(repo, ref):
    return _git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}") or ref
def _default_out(repo_root, base_sha, head_sha, stage):
    root = os.path.expanduser(os.environ.get("ORCA_REVIEW_ARTIFACTS") or "~/.orca/review-artifacts")
    suffix = f"-{stage}" if stage in ("slim-final", "local-light") else ""
    return os.path.join(root, _safe_slug(os.path.basename(os.path.normpath(repo_root)), "repo"), f"{_safe_slug(str(base_sha)[:12], 'base')}-{_safe_slug(str(head_sha)[:12], 'head')}{suffix}")
def _db_path(args):
    raw = getattr(args, "db", None) or os.environ.get("ORCA_WORK_LEDGER_DB") or os.path.join(os.path.expanduser(os.environ.get("ORCA_ROOT") or "~/.orca"), "state", "work_ledger.sqlite")
    return os.path.abspath(os.path.expanduser(raw))
def _tmp_test_compat(path):
    if os.environ.get("ORCA_TEST_MODE") == "1": return True
    if any((os.environ.get(k) or "").strip().lower() not in ("", "0", "false", "off") for k in ("PYTEST_CURRENT_TEST", "UNITTEST")): return True
    return bool(re.match(r"^/(?:private/)?tmp/tmp[A-Za-z0-9_]{8}(?:/|$)", str(path)))
def _tmp_path_error(label, value):
    if value is None: return None
    real = os.path.realpath(os.path.abspath(str(value)))
    if (real == "/tmp" or real.startswith("/tmp/") or real == "/private/tmp" or real.startswith("/private/tmp/")) and not _tmp_test_compat(real):
        return f"BLOCKED: {label} 位于禁止的物理 /tmp 路径: {real}；请改用 Workspace/.tmp 或默认 ~/.orca/review-artifacts"
    return None
def _owner_override_active(args):
    reason = getattr(args, "owner_override", None)
    return reason is not None and bool(str(reason).strip()) and os.environ.get("ORCA_OWNER_OVERRIDE") == "1"
def _override_reason(args):
    if os.environ.get("ORCA_OWNER_OVERRIDE") != "1": return ""
    for key in ("override_round_cap_reason", "owner_override"):
        val = getattr(args, key, None)
        if val is not None and str(val).strip(): return str(val).strip()
    return ""
def _resolve_issue(conn, args):
    issue_id = getattr(args, "issue", None)
    if issue_id:
        row = conn.execute("SELECT id FROM issues WHERE id=?", (str(issue_id),)).fetchone()
        return (dict(row)["id"] if row is not None else False)
    if getattr(args, "item", None) is not None:
        try:
            issue = wl._resolve_issue_by_item(conn, args.item)
        except Exception: issue = None
        return issue["id"] if isinstance(issue, dict) else None
    return None
def _select_seats(level, stage, round_no=1, full_find=False):
    if stage in ("slim-final", "local-light"): return [(FRONTIER_MODEL, "high", "a4")]
    if stage == "verify": return [(FRONTIER_MODEL, "max" if level == "L3" else "high", "a4")]
    if stage == "find" and round_no >= 2 and not full_find: return [(FRONTIER_MODEL, "max" if level == "L3" else "high", "a4")]
    if level == "L0": return [(REASONING_MODEL, "medium", "a4")]
    if level == "L1": return [(FRONTIER_MODEL, "high", "a4")]
    if level == "L2": return [(REASONING_MODEL, "high", "a3")]
    if level == "L3": return [(REASONING_MODEL, "high", "a3"), (FRONTIER_MODEL, "high", "a3")]
    return []
def _should_route_local_light(scenario, level, gate_info):
    return scenario == "ops/bridge" and level in ("L0", "L1", "L2") and bool(gate_info.get("tester_bot_passed"))
def _passed_test_deliverables(conn, issue_id, head_sha):
    if not issue_id: return []
    try: rows = wl._all(conn, "SELECT * FROM acceptances WHERE issue_id=? AND kind='test_deliverable' ORDER BY rowid", (str(issue_id),))
    except Exception: return []
    want = str(head_sha or "").strip().lower(); out = []
    for row in rows:
        if row.get("status") != "passed": continue
        metrics = wl._json_obj(row.get("metrics_json"))
        m_head = str(metrics.get("head_sha") or "").strip().lower()
        if want and m_head != want: continue
        crit_raw = row.get("criteria") or ""
        crit_obj = wl._json_obj(crit_raw)
        out.append({"id": row.get("id"), "title": row.get("title"), "criteria": crit_obj if crit_obj else crit_raw,
                    "status": row.get("status"), "head_sha": m_head, "env": metrics.get("env"),
                    "rounds": metrics.get("rounds"), "passed": metrics.get("passed"), "failed": metrics.get("failed"),
                    "evidence_ref": row.get("evidence_ref"), "metrics": metrics})
    return out
def _test_gate(conn, args, issue_id, head_sha, cfg):
    if getattr(args, "smoke_cmd", None) is not None:
        if not str(args.smoke_cmd).strip(): return {"ok": False, "reasons": ["empty --smoke-cmd"], "tester_bot_passed": False, "test_deliverables": []}
        try:
            p = subprocess.run(args.smoke_cmd, shell=True, cwd=getattr(args, "repo", None) or None, capture_output=True, text=True, timeout=120)
            rc = p.returncode
        except Exception as exc: rc = 124 if isinstance(exc, subprocess.TimeoutExpired) else -1
        if rc != 0: return {"ok": False, "reasons": [f"smoke_cmd_failed:rc={rc}"], "tester_bot_passed": False, "test_deliverables": []}
    if getattr(args, "no_smoke_gate", False):
        reason = str(getattr(args, "exempt_reason", None) or "").strip()
        if reason not in protocols.SMOKE_EXEMPT_REASONS:
            return {"ok": False, "reasons": [f"invalid_exempt_reason:{reason!r}; allowed={sorted(protocols.SMOKE_EXEMPT_REASONS)}"], "tester_bot_passed": False, "test_deliverables": []}
        return {"ok": True, "exempt": True, "exempt_reason": reason, "reasons": [], "tester_bot_passed": False,
                "test_deliverables": _passed_test_deliverables(conn, issue_id, head_sha)}
    if not cfg["require_test_gate"]: return {"ok": True, "reasons": [], "tester_bot_passed": False, "test_deliverables": _passed_test_deliverables(conn, issue_id, head_sha)}
    if not issue_id: return {"ok": False, "reasons": ["missing_issue_for_test_deliverable_gate"], "tester_bot_passed": False, "test_deliverables": []}
    res = wl.check_test_deliverable_gate(conn, issue_id=issue_id, head_sha=head_sha)
    passed_tb = any(isinstance(c, dict) and c.get("ok") and c.get("env") == "tester_bot" for c in (res.get("acceptances") or []))
    return {"ok": bool(res.get("ok")), "reasons": list(res.get("reasons") or []), "acceptances": res.get("acceptances") or [],
            "tester_bot_passed": passed_tb, "test_deliverables": _passed_test_deliverables(conn, issue_id, head_sha)}
def _round_admission(conn, args, issue_id, override, stage=None):
    reasons = []
    status = None
    if args.round > 3 and not _owner_override_active(args): reasons.append(f"round={args.round}>3 requires --owner-override with ORCA_OWNER_OVERRIDE=1")
    if issue_id:
        status = wl.review_round_status(conn, issue_id=issue_id, round_no=args.round, window_hours=24)
        if status.get("round_cap_exceeded") and not _owner_override_active(args):
            reasons.append(f"round_cap_exceeded: window_rounds={status.get('window_rounds')} target_round={args.round} (24h cap=3); use --owner-override + --override-round-cap-reason")
        if status.get("prior_passed") and not (stage == "find" and getattr(args, "merge_check", False)):
            reasons.append(f"prior_round_passed: round R{status.get('prior_round')} already passed; do not start a new round")
        if args.round >= 2 and status.get("consecutive_micro_rounds"):
            reasons.append("REJECT_DESIGN: 连续两轮微冗余死分支（<20 行）续补丁；要求 A2 整单减法，不得续微补丁")
    return {"ok": not reasons, "reasons": reasons, "status": status}
def _latest_passed_head(conn, issue_id):
    if not issue_id: return None
    try:
        rows = wl._all(conn, "SELECT * FROM worker_runs WHERE (issue_id=? OR ticket_id IN (SELECT id FROM tickets WHERE issue_id=?)) AND review_level IS NOT NULL AND action IN ('A3','A4') AND verdict IS NOT NULL AND verdict!='running' ORDER BY started_at DESC, id DESC LIMIT 200", (str(issue_id), str(issue_id)))
    except Exception: rows = []
    for row in rows:
        if wl._review_passed_row(row) and str(row.get("head_sha") or "").strip(): return str(row["head_sha"]).strip()
    return None
def _issue_title(conn, issue_id):
    if not issue_id: return None
    try: row = conn.execute("SELECT title FROM issues WHERE id=?", (str(issue_id),)).fetchone()
    except Exception: return None
    return (str(dict(row).get("title") or "").strip() or None) if row is not None else None
def _slim_final_exempt(conn, args, issue_id, head_sha, scope, level):
    if getattr(args, "force", False): return False, "execute: force"
    if getattr(args, "multi_round", False): return False, "execute: multi-round"
    if issue_id:
        try: rows = wl._all(conn, "SELECT * FROM worker_runs WHERE issue_id=? AND stage='local-light'", (str(issue_id),))
        except Exception: rows = []
        for row in rows:
            if str(row.get("head_sha") or "") == str(head_sha or "") and wl._review_passed_row(row):
                return True, "local-light passed exempt"
    if str(scope) == "small" and level in ("L0", "L1") and args.round == 1:
        return True, SLIM_FINAL_EXEMPT_REASON
    return False, f"execute: scope={scope} level={level} round={args.round} (only single-round small/L0-L1 or passed local-light exempt)"
def _r2_patch_bloat(args, pr, conn, issue_id):
    cur_pa, cur_pd = int(pr.prod_added or 0), int(pr.prod_deleted or 0)
    prev = None
    if getattr(args, "round", 1) >= 2 and issue_id:
        try:
            rows = wl._all(conn, "SELECT * FROM worker_runs WHERE issue_id=? AND review_level IS NOT NULL AND verdict IS NOT NULL AND verdict!='running' ORDER BY started_at DESC, id DESC LIMIT 30", (str(issue_id),))
        except Exception: rows = []
        for row in rows:
            mm = wl._review_metrics(row)
            if isinstance(mm.get("prod_added"), int) or isinstance(mm.get("prod_deleted"), int):
                prev = mm; break
    if prev is not None:
        prev_pa, prev_pd = int(prev.get("prod_added") or 0), int(prev.get("prod_deleted") or 0)
        if prev.get("base_sha") == pr.base_sha:
            delta_added, delta_deleted = cur_pa - prev_pa, cur_pd - prev_pd
            delta_net = (cur_pa - cur_pd) - (prev_pa - prev_pd)
        else: delta_added, delta_deleted, delta_net = cur_pa, cur_pd, cur_pa - cur_pd
        rel_growth = round(delta_added / prev_pa, 4) if prev_pa > 0 else None
    elif getattr(args, "round", 1) >= 2:
        prev_pa, delta_added, delta_deleted, delta_net, rel_growth = 0, cur_pa, cur_pd, cur_pa - cur_pd, None
    else:
        return {"triggered": False, "delta_added": 0, "delta_deleted": 0, "delta_net": 0, "prev_prod_added": 0, "rel_growth": None, "reasons": []}
    reasons = []
    if delta_net > 60: reasons.append("A:delta_net>60")
    if prev_pa > 0 and delta_net > 20 and delta_added > 30 and delta_added / prev_pa > 0.30: reasons.append("B:delta_net>20&delta_added>30&delta_added/prev_prod_added>0.30")
    return {"triggered": bool(reasons), "delta_added": delta_added, "delta_deleted": delta_deleted, "delta_net": delta_net, "prev_prod_added": prev_pa, "rel_growth": rel_growth, "reasons": reasons}
def _r2_bloat_reminder(bloat):
    reasons = "; ".join(str(r) for r in (bloat.get("reasons") or [])) or "A/B 未命中"
    return f"R2 补丁膨胀提醒：delta_added={bloat.get('delta_added')} delta_deleted={bloat.get('delta_deleted')} delta_net={bloat.get('delta_net')} prev_prod_added={bloat.get('prev_prod_added')} rel_growth={bloat.get('rel_growth')}；命中规则：{reasons}。A4 须核查返修补丁是否过度工程或引入 >=3 处平行重复分支，按精简与正确性同权 P1 打回。"
def _worker_cmd(args, title, model, effort):
    cmd = [ORCA_BIN, "orchestration", "worker-start", "--worktree", str(getattr(args, "worktree", None) or "current")]
    if getattr(args, "repo_project", None): cmd += ["--repo", args.repo_project]
    cmd += ["--agent", "claude", "--model", model, "--effort", effort]
    if getattr(args, "item", None) is not None: cmd += ["--item", str(args.item)]
    from_handle = getattr(args, "from_handle", None) or os.environ.get("ORCA_WORKER_FROM")
    if from_handle: cmd += ["--from", str(from_handle)]
    return cmd + ["--json", "--task-title", title, "--spec-file", "-"]
def _spec_prompt(args, stage, role, level, scope, round_no, bundle_path, run_id, db_path, findings=None, wrong=False):
    pack_dir = os.path.dirname(bundle_path)
    wl_script = os.path.join(_SCRIPT_DIR, "work_ledger.py"); py = sys.executable or "python3"
    lines = [f"你是独立只读审查 Worker（stage={stage}; role={role}; level={level}; scope={scope}; round=R{round_no}）。",
        f"Review run_id: {run_id}；台账 DB: {db_path}", f"Review pack（唯一只读输入，请先 Read）: {bundle_path}", SPEC_GUARD]
    bounce_cmd = f"{shlex.quote(py)} {shlex.quote(wl_script)} --db {shlex.quote(db_path)} review-submit --run-id {shlex.quote(run_id)} --verdict test_rejected --summary '<缺何真实端到端测试与合理输入输出断言>'"
    lines += [REVIEW_STEP0_INSTRUCTION, f"若触发第 0 步测试打回，直接执行台账提交（无需 --p0/--p1/--p2/--blocking；test_rejected 不计入 3 轮代码审查封顶）：{bounce_cmd}"]
    if findings:
        for p in findings: lines.append(f"Findings（上一阶段输入，只读）: {p}")
    if stage == "slim-final":
        lines += ["本次为合入前整单纯精简终审，审查范围严格限定以下三项（不得扩展为其他审查项）：", *SLIM_FINAL_ITEMS]
    if role in ("a4", "single"):
        lines += [A4_EXHAUSTIVE_SCAN_GUARD, A4_TRIGGER_PROBABILITY_GATE, f"verdict JSON schema（字段口径，禁止落盘 JSON；仅用于 --p0/--p1/--p2/--blocking 参数）: {VERDICT_SCHEMA}；{BLOCKING_RULE}。"]
        if stage == "local-light": lines.append(LOCAL_LIGHT_ESCALATE_REDLINES)
        if round_no >= 2: lines.append(A4_MICRO_ROUND_GUARD)
        if wrong: lines.append(_r2_bloat_reminder(wrong))
    if role in ("a4", "single"):
        lines += ["结束前必须直接执行台账提交（不得写 verdict.json，不得创建任何文件）：",
                  f"{shlex.quote(py)} {shlex.quote(wl_script)} --db {shlex.quote(db_path)} review-submit --run-id {shlex.quote(run_id)} --p0 <int> --p1 <int> --p2 <int> --blocking <true|false> --summary '<中文简述>'",
                  "若仅剩同类冗余死分支且受影响行数 <20，必须同时追加 --redundant-dead-branch-only true --affected-lines <int>（否则微冗余轮次门禁无法生效）；否则省略这两个可选参数。",
                  "blocking 必须严格等于 (p0 > 0 or p1 > 0)；仅当 p0=0 且 p1=0 且 blocking=false 才判通过。唯一写入是 review-submit。"]
    else:
        find_dir = os.environ.get("ORCA_REVIEW_FINDINGS_DIR") or os.path.join(os.path.dirname(os.path.dirname(pack_dir)), "findings")
        fpath = os.path.join(find_dir, f"findings-{run_id}.md")
        lines += ["A3 Find-only：只读梳理发现并写入 findings 文件（不得进包目录，不得写 JSON）：", f"Findings 输出文件: {fpath}",
                  "结束前必须直接执行台账提交：",
                  f"{shlex.quote(py)} {shlex.quote(wl_script)} --db {shlex.quote(db_path)} review-submit --run-id {shlex.quote(run_id)} --outcome succeeded --findings-file {shlex.quote(fpath)} --summary '<中文简述>'"]
    return "\n".join(lines) + "\n"
def _launch_metrics(pr, args, stage, level, gate_info, bloat, auto_routed, action):
    return {"prep": True, "repo": pr.repo, "base_sha": pr.base_sha, "head_sha": pr.head_sha, "mode": pr.mode, "scope": args.scope,
        "gate": pr.gate, "scenario": pr.scenario, "effective_level": pr.effective_level, "final_level": level, "prod_added": pr.prod_added,
        "prod_deleted": pr.prod_deleted, "test_added": pr.test_added, "test_deleted": pr.test_deleted, "net_prod": pr.net_prod,
        "bundle_bytes": pr.bundle_bytes, "bundle_lines": pr.bundle_lines, "static_status": (pr.static_review or {}).get("status"),
        "floor": (pr.code_floor or {}).get("level"), "dpsk_median_level": pr.dpsk_median_level, "triage_fallback": pr.triage_fallback,
        "triage_skipped_by_flag": pr.triage_skipped_by_flag, "triage_called": pr.triage_called, "dpsk_reason": pr.dpsk_reason,
        "triage_error_types": pr.triage_error_types, "stage": stage, "action": action, "bundle_path": pr.bundle_path,
        "level_override": getattr(args, "level", None), "min_level": getattr(args, "min_level", None), "round": args.round,
        "owner_override": bool(_owner_override_active(args)), "override_reason": _override_reason(args),
        "exempt_reason": (gate_info or {}).get("exempt_reason"), "test_gate_exempt": bool((gate_info or {}).get("exempt")),
        "test_acceptances": (gate_info or {}).get("acceptances") or [], "r2_patch_bloat": bloat, "auto_routed_local_light": bool(auto_routed)}
def _prep(args, out_dir, mode, role, prev_head=None, single_if_light=False, system_context=None, test_deliverables=None):
    return prep.prepare_review_pack(args.repo, args.base, args.head, out=out_dir, mode=mode, scope=args.scope,
        max_net=getattr(args, "max_net", None), no_bloat_gate=bool(getattr(args, "no_bloat_gate", False)),
        min_level=getattr(args, "min_level", None), role=role, no_llm_triage=bool(getattr(args, "no_llm_triage", False)),
        triage_timeout=float(getattr(args, "triage_timeout", 60.0)), triage_model=getattr(args, "triage_model", None),
        skip_static=bool(getattr(args, "skip_static", False)), cpp_fact_card=getattr(args, "cpp_fact_card", None),
        prev_head=prev_head, system_context=system_context, single_if_light=single_if_light, test_deliverables=test_deliverables)
def run_stage(args, stage, invoked=None):
    if stage not in STAGES: print(f"ERROR: unknown stage {stage!r}", file=sys.stderr); return 2
    if getattr(args, "scope", None) not in ("small", "medium", "large"):
        print("ERROR: 必须显式提供 --scope small|medium|large（禁止猜分档或缺省）", file=sys.stderr); return 2
    cap_arg = getattr(args, "override_round_cap_reason", None)
    if cap_arg is not None and (not str(cap_arg).strip() or os.environ.get("ORCA_OWNER_OVERRIDE") != "1"):
        print("BLOCKED: --override-round-cap-reason 需非空白原因且 ORCA_OWNER_OVERRIDE=1", file=sys.stderr); return 2
    for label, value in (("--out", getattr(args, "out", None)), ("--repo", getattr(args, "repo", None))):
        err = _tmp_path_error(label, value)
        if err: print(err, file=sys.stderr); return 2
    repo_root = _git(args.repo, "rev-parse", "--show-toplevel") or os.path.abspath(args.repo)
    base_sha, head_sha = _rev_commit(args.repo, args.base), _rev_commit(args.repo, args.head)
    out_dir = os.path.abspath(os.path.expanduser(args.out)) if getattr(args, "out", None) else _default_out(repo_root, base_sha, head_sha, stage)
    repo_real, out_real = os.path.realpath(repo_root), os.path.realpath(out_dir)
    if out_real == repo_real or out_real.startswith(repo_real + os.sep):
        print(f"BLOCKED: --out 必须在仓库外（只读工作区）: {out_dir}", file=sys.stderr); return 2
    if stage == "verify":
        findings = getattr(args, "findings", None) or []
        if not findings:
            print("ERROR: verify 需要至少一个 --findings 文件", file=sys.stderr); return 2
        for fp in findings:
            if not os.path.isfile(str(fp)):
                print(f"ERROR: findings 文件不存在: {fp}", file=sys.stderr); return 2
    db_path = _db_path(args)
    if not os.path.isfile(db_path): print(f"ERROR: work_ledger.sqlite not found: {db_path}", file=sys.stderr); return 2
    cfg = STAGES[stage]; conn = wl.connect(db_path, writable=True)
    try:
        issue_id = _resolve_issue(conn, args)
        if issue_id is False: print(f"ERROR: issue not found: {args.issue}", file=sys.stderr); return 2
        with wl.tx(conn, check=False):
            gate_info = _test_gate(conn, args, issue_id, head_sha, cfg)
            round_info = _round_admission(conn, args, issue_id, _override_reason(args), stage=stage) if cfg["counts_toward_round_cap"] else {"ok": True, "reasons": [], "status": None}
        tr_status = None
        if issue_id:
            try: tr_status = wl.review_round_status(conn, issue_id=issue_id, round_no=args.round, window_hours=24)
            except Exception: tr_status = None
            if tr_status and int(tr_status.get("test_rejected_count") or 0) >= 3:
                print(f"WARNING: test_rejected_count={tr_status.get('test_rejected_count')} 连续多次打回测试，请协调者核对测试范围是否理解偏差", file=sys.stderr)
        if not gate_info.get("ok"):
            print("BLOCKED: test_deliverable gate: " + "; ".join(gate_info.get("reasons") or []), file=sys.stderr); return 2
        if not round_info.get("ok"):
            print("BLOCKED: " + "; ".join(round_info.get("reasons") or []), file=sys.stderr); return 2
        merge_check = stage == "find" and bool(getattr(args, "merge_check", False))
        prev_head = _latest_passed_head(conn, issue_id) if merge_check else None
        system_context = getattr(args, "system_context", None)
        if (system_context is None or not str(system_context).strip()) and issue_id:
            title = _issue_title(conn, issue_id); system_context = f"任务：{title}（自动填充）" if title else None
        test_deliverables = gate_info.get("test_deliverables") or []
        full_find = bool(getattr(args, "full_find", False))
        r2_find = stage == "find" and args.round >= 2 and not full_find
        explicit_level = getattr(args, "level", None)
        if r2_find: prep_role, single_if_light = "a4", False
        elif explicit_level in ("L0", "L1"): prep_role, single_if_light = "single", False
        elif stage == "find" and explicit_level is None: prep_role, single_if_light = "a3", True
        elif stage == "find": prep_role, single_if_light = "a3", False
        else: prep_role, single_if_light = "a4", False
        try: pr = _prep(args, out_dir, cfg["prep_mode"], prep_role, prev_head=prev_head, single_if_light=single_if_light, system_context=system_context, test_deliverables=test_deliverables)
        except Exception as exc: print(f"ERROR: prepare_review_pack failed: {type(exc).__name__}: {exc}", file=sys.stderr); return 2
        if pr.gate != "PASS":
            print(f"{pr.gate}: {pr.gate_reason}"); return 2
        if pr.effective_level == "no_code_diff":
            print(f"GATE {pr.gate} effective_level=no_code_diff: 0 review workers"); return 0
        if merge_check and prev_head and pr.ast_no_semantic_drift is True:
            print(f"MERGE_CHECK_SKIP: prev_head={prev_head}..{pr.head_sha} AST 零语义改动，0 review workers"); return 0
        level = args.level if getattr(args, "level", None) else pr.effective_level
        if getattr(args, "min_level", None) and LEVEL_RANK.get(level, -1) < LEVEL_RANK.get(args.min_level, -1): level = args.min_level
        if level not in LEVEL_RANK: print(f"ERROR: unknown effective_level {level!r}", file=sys.stderr); return 2
        if prep_role != "single" and level in ("L0", "L1") and not r2_find and stage != "slim-final":
            prep_role, single_if_light = "single", False
            try: pr = _prep(args, out_dir, cfg["prep_mode"], prep_role, prev_head=prev_head, single_if_light=single_if_light, system_context=system_context, test_deliverables=test_deliverables)
            except Exception as exc: print(f"ERROR: prepare_review_pack failed: {type(exc).__name__}: {exc}", file=sys.stderr); return 2
            if pr.gate != "PASS": print(f"{pr.gate}: {pr.gate_reason}"); return 2
            if pr.effective_level == "no_code_diff": print(f"GATE {pr.gate} effective_level=no_code_diff: 0 review workers"); return 0
        auto_routed = False
        if stage == "find" and invoked in ("start", "run", None) and not getattr(args, "no_auto_route", False) and _should_route_local_light(pr.scenario, level, gate_info):
            stage = "local-light"; cfg = STAGES[stage]; auto_routed = True; prep_role = "single" if level in ("L0", "L1") else "a4"
            if not getattr(args, "out", None): out_dir = _default_out(repo_root, base_sha, head_sha, stage)
            pr = _prep(args, out_dir, cfg["prep_mode"], prep_role, prev_head=prev_head, system_context=system_context, test_deliverables=test_deliverables)
            print(f"AUTO_ROUTE: find -> local-light (scenario={pr.scenario}, level={level}, tester_bot E2E passed)")
            if pr.gate != "PASS": print(f"{pr.gate}: {pr.gate_reason}"); return 2
            if pr.effective_level == "no_code_diff": print(f"GATE {pr.gate} effective_level=no_code_diff: 0 review workers"); return 0
            level = args.level if getattr(args, "level", None) else pr.effective_level
            if getattr(args, "min_level", None) and LEVEL_RANK.get(level, -1) < LEVEL_RANK.get(args.min_level, -1): level = args.min_level
        seats = _select_seats(level, stage, round_no=args.round, full_find=full_find)
        if not seats: print(f"ERROR: no seats for level={level} stage={stage}", file=sys.stderr); return 2
        role = seats[0][2]; action = "A4" if role == "a4" else "A3"
        bloat = _r2_patch_bloat(args, pr, conn, issue_id) if args.round >= 2 else {"triggered": False, "delta_added": 0, "delta_deleted": 0, "delta_net": 0, "prev_prod_added": 0, "rel_growth": None, "reasons": []}
        metrics = _launch_metrics(pr, args, stage, level, gate_info, bloat, auto_routed, action)
        if cfg["allow_exempt"] and stage == "slim-final":
            exempt, reason = _slim_final_exempt(conn, args, issue_id, head_sha, args.scope, level)
            if exempt:
                if getattr(args, "dry_run", False): print(f"DRY-RUN SLIM-FINAL: exempt reason={reason}"); return 0
                res = wl.record_review_launch_start(conn, repo=repo_root, level=level, round_no=args.round, action="A4", scope=args.scope,
                    head_sha=head_sha, stage="slim-final", issue_id=issue_id, item_id=getattr(args, "item", None), model=FRONTIER_MODEL, effort="high",
                    owner_override=bool(_owner_override_active(args)), source_channel="c2", exempt=True, metrics_json=metrics)
                if not res.get("recorded"): print(f"ERROR: slim-final exempt waiver failed: {res.get('reason')}", file=sys.stderr); return 2
                print(f"SLIM-FINAL: exempt reason={reason} status=waived entity={res.get('entity_key')}")
                return 0
        repo_name = os.path.basename(os.path.normpath(repo_root)); rc = 0
        for idx, (model, effort, seat_role) in enumerate(seats):
            action_seat = "A4" if seat_role == "a4" else "A3"
            title = f"[review:{level}][scope:{args.scope}][action:{action_seat}][round:R{args.round}][stage:{stage}] Code review ({repo_name})"
            if getattr(args, "dry_run", False):
                cmd = _worker_cmd(args, title, model, effort)
                print("DRY-RUN:", shlex.join(cmd), f"(stdin spec; stage={stage}; role={seat_role}; level={level}; backend={model}/{effort}; bundle={pr.bundle_path})")
                if bloat.get("triggered"): print("DRY-RUN R2-BLOAT:", json.dumps(bloat, ensure_ascii=False, sort_keys=True))
                continue
            seat_metrics = dict(metrics, seat_index=idx, seat_role=seat_role, model=model, effort=effort)
            res = wl.record_review_launch_start(conn, repo=repo_root, level=level, round_no=args.round, action=action_seat, scope=args.scope,
                head_sha=head_sha, stage=stage, issue_id=issue_id, item_id=getattr(args, "item", None), model=model, effort=effort,
                bot_name=("Lead" if idx == 0 else f"Lead-seat{idx + 1}"), owner_override=bool(_owner_override_active(args)),
                source_channel="c2", metrics_json=seat_metrics)
            if not res.get("recorded"):
                print(f"ERROR: pre-insert worker_runs failed: {res.get('reason')}", file=sys.stderr); return 2
            ent = str(res.get("entity_key") or ""); run_id = ent.split(":", 1)[1] if ent.startswith("worker_run:") else None
            if not run_id: print(f"ERROR: unexpected worker_runs entity {ent!r}", file=sys.stderr); return 2
            details = res.get("details") or {}; state = details.get("launch_state")
            if state in ("bound", "terminal"):
                print(f"REVIEW_LAUNCH_SKIPPED state={state} run_id={run_id} dispatch_id={details.get('dispatch_id') or '-'} status={res.get('status')}")
                continue
            if state not in ("new", "reused"):
                print(f"ERROR: unexpected review launch_state={state!r} for run_id={run_id}", file=sys.stderr); return 2
            if not getattr(args, "worktree", None):
                print("ERROR: --worktree is required for real worker-start", file=sys.stderr); return 2
            prompt = _spec_prompt(args, stage, seat_role, level, args.scope, args.round, pr.bundle_path, run_id, db_path,
                                  findings=getattr(args, "findings", None), wrong=bloat if bloat.get("triggered") else False)
            cmd = _worker_cmd(args, title, model, effort)
            try: p = subprocess.run(cmd, input=prompt, text=True, capture_output=True, timeout=180)
            except Exception as exc: print(f"ERROR: worker-start failed: {type(exc).__name__}: {exc}", file=sys.stderr); return 2
            if p.stdout: print(p.stdout, end="" if p.stdout.endswith("\n") else "\n")
            if p.stderr: print(p.stderr, end="", file=sys.stderr)
            try: payload = json.loads(p.stdout); err = None
            except Exception as exc: payload = None; err = f"non-JSON stdout: {type(exc).__name__}: {exc}"
            result = payload.get("result") if isinstance(payload, dict) else None
            if err is None and not isinstance(payload, dict): err = f"top-level {type(payload).__name__} is not object"
            if err is None and (payload.get("ok") is not True or payload.get("error") is not None): err = f"ok={payload.get('ok')!r} error={json.dumps(payload.get('error'), ensure_ascii=False, sort_keys=True)}"
            if err is None and not isinstance(result, dict): err = f"result {type(result).__name__} is not object"
            ids = {k: (result.get(k) if isinstance(result, dict) else None) for k in ("dispatchId", "taskId", "runId")}
            if err is None and not all(isinstance(v, str) and v.strip() for v in ids.values()): err = f"result dispatchId/taskId/runId must be non-empty strings; got {ids}"
            if p.returncode == 0 and err is None: wl.bind_review_dispatch(conn, run_id, ids["dispatchId"]); print(f"WORKER_LAUNCHED run_id={run_id} dispatch_id={ids['dispatchId']} stage={stage} level={level} action={seat_role}")
            else: print(f"ERROR: worker-start rc={p.returncode} dispatch_id={ids.get('dispatchId')} run_id={run_id} reason={err or 'non-zero return code'}", file=sys.stderr); rc = p.returncode or 2
        return rc
    finally:
        conn.close()
def _add_args(sp, need_stage=False):
    if need_stage: sp.add_argument("--stage", required=True, choices=sorted(protocols.REVIEW_STAGES))
    sp.add_argument("--repo", required=True); sp.add_argument("--base", required=True); sp.add_argument("--head", default="HEAD"); sp.add_argument("--out", default=None); sp.add_argument("--worktree", default=None); sp.add_argument("--repo-project", default=None)
    sp.add_argument("--item", type=int, default=None); sp.add_argument("--issue", default=None); sp.add_argument("--round", type=int, default=1); sp.add_argument("--prev-pack", default=None); sp.add_argument("--owner-override", default=None); sp.add_argument("--override-round-cap-reason", default=None)
    sp.add_argument("--full-find", action="store_true"); sp.add_argument("--merge-check", action="store_true"); sp.add_argument("--scope", choices=["small", "medium", "large"], default=None); sp.add_argument("--level", type=_level_arg, default=None); sp.add_argument("--min-level", type=_level_arg, default=None)
    sp.add_argument("--max-net", type=int, default=None); sp.add_argument("--no-bloat-gate", action="store_true"); sp.add_argument("--dry-run", action="store_true"); sp.add_argument("--smoke-cmd", default=None); sp.add_argument("--no-smoke-gate", action="store_true")
    sp.add_argument("--exempt-reason", default=None); sp.add_argument("--cpp-fact-card", default=None); sp.add_argument("--a1-prep", default=None); sp.add_argument("--db", default=None); sp.add_argument("--no-llm-triage", action="store_true"); sp.add_argument("--skip-static", action="store_true")
    sp.add_argument("--triage-model", default=None); sp.add_argument("--triage-timeout", type=float, default=60.0); sp.add_argument("--multi-round", action="store_true"); sp.add_argument("--force", action="store_true"); sp.add_argument("--findings", action="append", default=None); sp.add_argument("--escalate-from", type=_level_arg, default=None)
    sp.add_argument("--pack", default=None); sp.add_argument("--no-auto-route", action="store_true"); sp.add_argument("--from", dest="from_handle", default=None); sp.add_argument("--system-context", default=None)
def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__); sub = parser.add_subparsers(dest="cmd", required=True)
    _add_args(sub.add_parser("run"), need_stage=True)
    for name in ("start", "verify", "slim-final", "local-light"): _add_args(sub.add_parser(name))
    args = parser.parse_args(argv)
    if getattr(args, "escalate_from", None):
        base_lv = {"L1": "L2", "L2": "L3", "L3": "L3"}[args.escalate_from]
        if not getattr(args, "level", None) or LEVEL_RANK[args.level] < LEVEL_RANK[base_lv]: args.level = base_lv
    if getattr(args, "pack", None) and not getattr(args, "out", None): args.out = args.pack
    stage = args.stage if args.cmd == "run" else ALIASES[args.cmd]
    return run_stage(args, stage, invoked=args.cmd)
if __name__ == "__main__":
    sys.exit(main())
