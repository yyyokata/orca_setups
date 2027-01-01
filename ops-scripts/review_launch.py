#!/usr/bin/env python3
"""Single review launcher: `start` runs prep_review_pack + static seats; `verify` runs A4 verdict."""
import argparse, datetime, fcntl, json, os, re, shlex, shutil, subprocess, sys, tempfile, time, uuid
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
import work_ledger_client as wlc
PREP_SCRIPT = os.environ.get("ORCA_PREP_SCRIPT", os.path.expanduser("~/.orca/bots/shared-rules/prep_review_pack.py"))
DISPATCH_REG = os.environ.get("ORCA_REVIEW_DISPATCHES") or os.path.join(wlc.resolve_orca_root(), "state", "review_dispatches.json")
ORCA_BIN = os.environ.get("ORCA_CLI_COMMAND", "orca")
REASONING_MODEL = "provider-secondary/reasoning-model[1m]"
FRONTIER_MODEL = "auto/frontier-model[1m]"
FAST_MODEL = "provider-primary/fast-model[1m]"
A1_LINES_THRESH = 500; A1_FILES_THRESH = 8; A1_BUNDLE_THRESH = 65536; A1_TIMEOUT_SEC = 90  # Item 284: sync before worker launch; keep prep+A1 < caller 120s Bash timeout; 27KB prompt measured 43-86s on r7/r8
A1_PROMPT_BYTES = 30 * 1024; A1_DIFF_BYTES = 16 * 1024; A1_FACTS_BYTES = 10 * 1024
A1_MPRE_BYTES = 4 * 1024; A1_FACTS_TAIL_BYTES = 3 * 1024
A1_PROMPT_HEAD = "你是 A1 预整理助手，仅做客观事实整理，不做主观裁决。仅输出四节 Markdown：1) 文件/模块改动地图；2) 关键改动符号与 1 跳调用影响面；3) 高风险优先核查点；4) 未验证边界。严禁输出 P0/P1 评级、阻断或放行结论、修复建议。\n\n"
VERDICT_SCHEMA = '{"p0": int, "p1": int, "blocking": bool, "p2_count": int, "summary": "...", "redundant_dead_branch_only": bool (optional), "affected_lines": int (optional)}'
A4_EXHAUSTIVE_SCAN_GUARD = "A4 穷尽扫描硬约束：任何死分支/重复守卫/冗余兜底 P1，本轮必须对全部改动函数和同控制流穷尽扫一次并列齐全部同类实例，禁止局部一处导致多轮挤牙膏。"
A4_MICRO_ROUND_GUARD = "R2+ 微冗余死分支拦截：连续两轮仅存 <20 行同类冗余直接输出 REJECT_DESIGN，要求 A2 整单减法，不得续微补丁。"
MIN_LEVEL_HELP = "One-way floor (L1/L2/L3); 非 L3 高危触发单严禁无故 --min-level L3 覆写 A0/fast-model 自动定档或手动强审"
SLIM_FINAL_STAGE = "slim-final"
SLIM_FINAL_EXEMPT_REASON = "single-round small/L0-L1 exempt"
SLIM_FINAL_VERDICT_SCHEMA = '{"p0": int, "p1": int, "blocking": bool, "p2_count": int, "summary": "...", "stage": "slim-final"}'
SLIM_FINAL_ITEMS = (
    "(a) 整单结构精简：跨文件死代码、过度拆碎封装/冗余胶水层、重复实现；"
    "写死底线「单调用方的通用基础工具应留基础层，不得误判为过度封装」。",
    "(b) 测试精简：零散补丁式特化单测、冗余 fixture、可合并的等价用例。",
    "(c) 热路径语法级确定性开销：直接从源码语法确定的热路径冗余拷贝/分配/重复扫描/锁竞争，"
    "禁止无实证性能猜想与风格/注释洁癖定为 P1。",
)
BLOCKING_RULE = "blocking = (p0 > 0 or p1 > 0 or ESCALATE_TO_L2 or REJECT_DESIGN)"
LEVELS = ("L0", "L1", "L2", "L3"); LEVEL_RANK = {name: idx for idx, name in enumerate(LEVELS)}
ROUND_CAP = 3; ROUND_WINDOW = 24 * 3600; ROUND_RETENTION = 7 * 24 * 3600
ITEM_RE = re.compile(r"(?:^|[^a-z0-9])item[-_ ]?(\d+)(?=$|[^0-9])", re.IGNORECASE)
def _level_arg(value):
    level = str(value).strip().upper()
    if level not in ("L1", "L2", "L3"):
        raise argparse.ArgumentTypeError(f"invalid level {value!r}; choose L1, L2, or L3")
    return level
SPEC_GUARD = ("纯只读审查；严禁调用内置 `Skill`（`code-review`/`enhance`/`simplify` 等）或 `Agent` 隐式扇出子代理；请先用 `Read` 读取下方 Review pack 再直接核查源码，严禁修改源码或执行外部写操作。"
              "已提供 `review_bundle.md`（含完整 diff、改动函数体与 1 跳调用方），请先 Read；严禁无故全量重跑 `git diff`、`git show <rev>:<path>` 或用 `sed/head/cat` 绕过 Read 读大文件；严禁读取 `evidence.json`/`fact-card.json`/`name_events.jsonl` 等原始静态大 JSON；仅在 bundle 标明省略处按需做局部 `Read(offset, limit)` 或单文件 pathspec 核验。")
DIFF_RERUN_GUARD = ("硬约束（已打包 BASE..HEAD）：禁止重跑整包 `git diff` / `git show`；"
                    "完整 diff 已在同目录 `review_bundle*.md`、`diff.patch` 及 `a1-brief.md`（A1 已生成时）就绪；"
                    "未覆盖上下文仅允许 `Read` 带 offset/limit 定点查证。")
def _spec_guard(a1_inject=False):
    return SPEC_GUARD + ("另已提供 `a1-brief.md`（A1 预整理 brief），请一并 Read。" if a1_inject else "")
def _safe_slug_part(value, fallback="x"):
    text = re.sub(r"[^A-Za-z0-9_-]+", "-", str(value or "")).strip("-_")
    return text[:64] or fallback
def _default_artifact_out(repo_root, base_sha, head_sha):
    repo_name = _safe_slug_part(os.path.basename(os.path.normpath(str(repo_root))), "repo")
    slug = f"{_safe_slug_part(str(base_sha)[:12], 'base')}-{_safe_slug_part(str(head_sha)[:12], 'head')}"
    return os.path.join(os.path.expanduser("~/.orca/review-artifacts"), repo_name, slug)
def _default_slim_final_artifact_out(repo_root, base_sha, head_sha):
    return _default_artifact_out(repo_root, base_sha, head_sha) + "-slim-final"
def _git(repo, *argv):
    try: p = subprocess.run(["git", "-C", repo, *argv], capture_output=True, text=True, timeout=10); return p.stdout.strip() if p.returncode == 0 else None
    except Exception: return None
def _rev_commit(repo, ref): return _git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}") or ref
def _ref_branch(full):
    if full.startswith("refs/heads/"): return full[11:]
    rest = full[13:] if full.startswith("refs/remotes/") else None
    return None if rest is None or "/" not in rest or rest.endswith("/HEAD") else rest.split("/", 1)[1]
def _round_key(args, rid, head_sha):
    if args.item is not None: return f"{rid}|item:{args.item}"
    for text in (args.out, args.prev_pack, args.repo):
        m = ITEM_RE.search(str(text)) if text else None
        if m: return f"{rid}|item:{m.group(1)}"
    full = _git(args.repo, "rev-parse", "--symbolic-full-name", args.head) or ""; branch = _ref_branch(full)
    if branch: return f"{rid}|branch:{branch}"
    if full.startswith("refs/"): return f"{rid}|ref:{full}"
    head_ref = _git(args.repo, "symbolic-ref", "-q", "--short", "HEAD")
    if head_ref and _git(args.repo, "rev-parse", "--verify", "HEAD") == head_sha: return f"{rid}|branch:{head_ref}"
    base_branch = _ref_branch(_git(args.repo, "rev-parse", "--symbolic-full-name", args.base) or "")
    raw = _git(args.repo, "for-each-ref", f"--points-at={head_sha}", "--format=%(refname)%09%(symref)", "refs/heads", "refs/remotes") or ""
    cands = {b for ref, _, sym in (ln.partition("\t") for ln in raw.splitlines()) if not sym and (b := _ref_branch(ref)) and b != base_branch}
    return f"{rid}|branch:{next(iter(cands))}" if len(cands) == 1 else f"{rid}|detached:{head_sha}"
def _resolve_target(args, default_out_fn=_default_artifact_out):
    repo = args.repo; common = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    common_dir = os.path.realpath(common if common and os.path.isabs(common) else os.path.join(repo, common) if common else repo)
    repo_root = _git(repo, "rev-parse", "--show-toplevel") or repo; base_sha = _rev_commit(repo, args.base); head_sha = _rev_commit(repo, args.head)
    out_dir = args.out if args.out is not None else default_out_fn(repo_root, base_sha, head_sha)
    return {"repo_root": repo_root, "common_dir": common_dir, "base_sha": base_sha, "head_sha": head_sha, "out_dir": out_dir, "round_key": _round_key(args, common_dir, head_sha)}
def _tmp_test_compat(path):
    if os.environ.get("ORCA_TEST_MODE") == "1": return True
    if any((os.environ.get(k) or "").strip().lower() not in ("", "0", "false", "off")
           for k in ("PYTEST_CURRENT_TEST", "UNITTEST")): return True
    return bool(re.match(r"^/(?:private/)?tmp/tmp[A-Za-z0-9_]{8}(?:/|$)", path))
def _tmp_path_error(label, value):
    if value is None: return None
    real = os.path.realpath(os.path.abspath(str(value)))
    if (real == "/tmp" or real.startswith("/tmp/") or real == "/private/tmp" or real.startswith("/private/tmp/")) and not _tmp_test_compat(real):
        return f"BLOCKED: {label} 位于禁止的物理 /tmp 路径: {real}；请改用 Workspace/.tmp 或默认 ~/.orca/review-artifacts"
    return None
def _verdict_passed(v):
    return isinstance(v, dict) and v.get("p0") == 0 and v.get("p1") == 0 and not v.get("blocking")
def _owner_override_active(args):
    reason = getattr(args, "owner_override", None)
    return reason is not None and bool(str(reason).strip()) and os.environ.get("ORCA_OWNER_OVERRIDE") == "1"
def _override_reason(args):
    if os.environ.get("ORCA_OWNER_OVERRIDE") != "1": return ""
    cap = getattr(args, "override_round_cap_reason", None)
    if cap is not None and str(cap).strip(): return str(cap).strip()
    owner = getattr(args, "owner_override", None)
    return str(owner).strip() if owner is not None and str(owner).strip() else ""
def _validate_args(args):
    if not args.scope: return "ERROR: 必须显式提供 --scope small|medium|large（不得以 --max-net/--no-bloat-gate 或缺省代替；无标输入请报告缺失，禁止猜分档）"
    env_ok = os.environ.get("ORCA_OWNER_OVERRIDE") == "1"
    owner = getattr(args, "owner_override", None)
    owner_reason = str(owner).strip() if owner is not None else ""
    if args.round > 3 and owner is None: return f"BLOCKED: round={args.round} > 3，需 --owner-override"
    if owner is not None and (not owner_reason or not env_ok): return "BLOCKED: --owner-override 需非空白原因且 ORCA_OWNER_OVERRIDE=1"
    if args.round >= 2 and not _owner_override_active(args) and not args.prev_pack: return "BLOCKED: round>=2 必须提供 --prev-pack"
    cap = getattr(args, "override_round_cap_reason", None)
    if cap is not None:
        if not str(cap).strip(): return "BLOCKED: --override-round-cap-reason 不能为空白"
        if not env_ok: return "BLOCKED: --override-round-cap-reason 需 ORCA_OWNER_OVERRIDE=1"
    return None
def _prev_pack_error(args):
    if args.round < 2 or _owner_override_active(args): return None
    v = _load_verdict(os.path.join(args.prev_pack, "verdict.json"))
    if v is None: return "BLOCKED: prev-pack verdict.json 缺失/非法/缺字段"
    if getattr(args, "merge_check", False): return None
    return "BLOCKED: prev verdict 为 0 P0/0 P1 且 blocking=false，禁止为 P2/P3 自动续审" if _verdict_passed(v) else None
def _write_json(path, obj):
    d = os.path.dirname(path) or "."; os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(path) + ".", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f: json.dump(obj, f, ensure_ascii=False, indent=2); f.flush(); os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)
def _file_sig(path):
    try:
        st = os.stat(path)
        return [st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino]
    except OSError:
        return None
def _admit_round(target, override, record):
    key, head, out_real = target["round_key"], target["head_sha"], os.path.realpath(target["out_dir"])
    path = os.environ.get("ORCA_REVIEW_ROUNDS") or os.path.join(wlc.resolve_orca_root(), "state", "review_rounds.json")
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True); fd = os.open(path + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            with open(path, encoding="utf-8") as f: data = json.load(f)
            if not isinstance(data, dict) or not isinstance(data.get("keys"), dict): raise ValueError("bad schema")
            keys = data["keys"]
        except FileNotFoundError: keys = {}
        except Exception: return "BLOCKED: review_rounds.json 损坏或格式非法，拒绝绕过轮次锁"
        now = time.time(); pruned = False
        for k in list(keys):
            recs = keys[k] if isinstance(keys[k], list) else []
            kept = [r for r in recs if isinstance(r, dict) and isinstance(r.get("ts"), (int, float)) and now - r["ts"] <= ROUND_RETENTION]
            pruned = pruned or len(kept) != len(recs); keys[k] = kept
        keys = {k: v for k, v in keys.items() if v}
        recs = keys.get(key) or []; window = [r for r in recs if now - r["ts"] < ROUND_WINDOW]
        idem = any(r.get("out_dir") == out_real and r.get("head_sha") == head for r in window)
        if not idem and len(window) >= ROUND_CAP and not override:
            dirs = ", ".join(sorted({str(r.get("out_dir")) for r in window}))
            return f"BLOCKED: round cap {ROUND_CAP}/{ROUND_CAP} reached for key={key} within 24h (out_dirs=[{dirs}]); use --override-round-cap-reason or escalate"
        if record:
            changed = pruned
            if not idem: keys[key] = list(recs) + [{"ts": now, "out_dir": out_real, "head_sha": head}]; changed = True
            if changed: _write_json(path, {"version": 1, "keys": keys})
            if override: _tel("review_round_override", status="ok", reason=override, exit_code=0, key=key, head=head, out_dir=out_real, rounds=len(window))
        return None
    finally: os.close(fd)
def _select_seats(level, round_, full_find):
    if round_ >= 2 and not full_find: return [(FRONTIER_MODEL, "max" if level == "L3" else "high", "a4")]
    return {"L0": [(REASONING_MODEL, "medium", "a4")], "L1": [(FRONTIER_MODEL, "high", "a4")], "L2": [(REASONING_MODEL, "high", "a3")], "L3": [(REASONING_MODEL, "high", "a3"), (FRONTIER_MODEL, "high", "a3")]}.get(level)
def _tel(action, status="ok", reason="", exit_code=0, **fields):
    try:
        p = os.environ.get("OPS_TELEMETRY_PATH")
        if not p: return
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        ts = datetime.datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S%z"); rec = {"ts": ts[:-2] + ":" + ts[-2:], "component": "review_launch", "action": action, "status": status, "reason": reason, "exit": int(exit_code)}
        rec.update(fields)
        with open(p, "a", encoding="utf-8") as f: f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception: pass


def _ledger_sync_launch(ctx, *, role, level, round_, scope, dispatch_id, stage="", verdict=None, exempt=False,
                        review_none=False, acceptance_id=None):
    if not ctx or ctx.get("dry_run"): return None
    stage_tag = stage or role
    try:
        db = wlc.resolve_db_path()
        if not db or not os.path.isfile(db): return None
        wl = wlc.load_work_ledger()
        if wl is None:
            wlc.emit_telemetry("review_launch", "work_ledger_sync", "error", "work_ledger_unavailable")
            return None
        args = ctx["args"]; manifest = ctx.get("manifest") or {}
        item = getattr(args, "item", None)
        repo = str(manifest.get("repo") or ctx.get("repo") or "")
        head_sha = str(manifest.get("head_sha") or ctx.get("head_sha") or "")
        mr_iid = ctx.get("mr_iid") or manifest.get("mr_iid") or getattr(args, "mr_iid", None)
        effective_verdict = verdict if isinstance(verdict, dict) else None
        conn = wl.connect(db, writable=True)
        try:
            res = wl.record_review_launch_start(
                conn, repo=repo, mr_iid=int(mr_iid) if mr_iid not in (None, "") else None,
                level=level, round_no=round_, action=role.upper(), scope=scope, head_sha=head_sha,
                stage=stage_tag, dispatch_id=dispatch_id, model=ctx.get("model") or "",
                effort=ctx.get("effort"), owner_override=bool(ctx.get("owner_override")),
                dry_run=False, source_channel="c2", item_id=item, acceptance_id=acceptance_id,
                exempt=bool(exempt), review_none=bool(review_none), verdict=effective_verdict)
            wlc.emit_telemetry("review_launch", "work_ledger_sync", "ok",
                               f"stage={stage_tag};recorded={bool(res.get('recorded'))};dispatch={dispatch_id or ''}")
            return res
        finally:
            conn.close()
    except Exception as exc:
        wlc.emit_telemetry("review_launch", "work_ledger_sync", "error", f"{type(exc).__name__}: {exc}"[:300])
        return None


def _ledger_sync_completion(*, dispatch_id, verdict, outcome="succeeded", report_path=None, task_id=None,
                            acceptance_id=None, expect=None):
    try:
        db = wlc.resolve_db_path()
        if not db or not os.path.isfile(db):
            return None
        wl = wlc.load_work_ledger()
        if wl is None:
            wlc.emit_telemetry("review_launch", "work_ledger_completion", "error", "work_ledger_unavailable")
            return None
        conn = wl.connect(db, writable=True)
        try:
            res = wl.record_worker_done(conn, dispatch_id=dispatch_id, outcome=outcome, report_path=report_path,
                                        verdict_data=verdict, task_id=task_id, acceptance_id=acceptance_id,
                                        source_channel="c2", expect=expect)
            status = "ok" if res.get("recorded") and not (res.get("details") or {}).get("stale_acceptance") else "error"
            reason = res.get("reason") or ("stale_review_completion" if (res.get("details") or {}).get("stale_acceptance") else "")
            wlc.emit_telemetry("review_launch", "work_ledger_completion", status,
                               f"dispatch={dispatch_id};recorded={bool(res.get('recorded'))};reason={reason}")
            return res
        finally:
            conn.close()
    except Exception as exc:
        wlc.emit_telemetry("review_launch", "work_ledger_completion", "error", f"{type(exc).__name__}: {exc}"[:300])
        return None
def _bundle_parts(out, m=None):
    try: m = m or json.load(open(os.path.join(out, "manifest.json"), encoding="utf-8"))
    except Exception: m = {}
    return [p for p in (m.get("bundle_parts") or []) if isinstance(p, str) and os.path.isfile(p)] or ([b] if os.path.isfile(b := os.path.join(out, "review_bundle.md")) else [])
def _pack_inputs(out, a1_inject):
    ps = _bundle_parts(out); res = ([f"Review bundle: {ps[0]}"] + [f"Review bundle shard: {p}" for p in ps[1:]]) if ps else []
    if a1_inject and os.path.isfile(os.path.join(out, "a1-brief.md")): res.append(f"A1 brief: {os.path.join(out, 'a1-brief.md')}")
    return res
def _diff_guard(out, a1_inject=False):
    parts = _bundle_parts(out)
    bundle_actual = "、".join(f"`{p}`" for p in parts) if parts else f"`{os.path.join(out, 'review_bundle*.md')}`"
    a1_path = os.path.join(out, "a1-brief.md")
    a1_actual = f"`{a1_path}`" if a1_inject and os.path.isfile(a1_path) else "（本轮未生成/未注入）"
    return [DIFF_RERUN_GUARD, f"实际证据路径：review_bundle={bundle_actual}；a1-brief={a1_actual}；diff=`{os.path.join(out, 'diff.patch')}`。"]
def _cut_utf8(s, n):
    return s.encode("utf-8")[:max(0, n)].decode("utf-8", "ignore")
def _a1_facts(facts, cap):
    m3 = facts.find("\n## 3. "); m4 = facts.find("\n## 4. ", max(0, m3))
    if m3 < 0 or m4 < 0: return _cut_utf8(facts, cap)
    tail3 = _cut_utf8(facts[m3:m4], min(A1_FACTS_TAIL_BYTES, cap))
    tail4 = _cut_utf8(facts[m4:], min(A1_FACTS_TAIL_BYTES, max(0, cap - len(tail3.encode("utf-8")))))
    head2 = _cut_utf8(facts[:m3], max(0, cap - len(tail3.encode("utf-8")) - len(tail4.encode("utf-8"))))
    return head2 + tail3 + tail4
def _a1_prep(args, m, mode):
    cf = m.get("changed_files") or []
    changed_files = len(cf); changed_lines = sum(int(r.get("added") or 0) + int(r.get("deleted") or 0) for r in cf); bundle_bytes = int(m.get("bundle_bytes") or 0)
    stats_ = {"changed_lines": changed_lines, "changed_files": changed_files, "bundle_bytes": bundle_bytes}
    if mode not in ("auto", "on", "shadow", "off"): mode = "off"
    ok = args.round == 1 and m.get("gate") == "PASS" and m.get("effective_level") != "no_code_diff"
    reason = f"gate={m.get('gate')}/level={m.get('effective_level')}/round={args.round}" if not ok else ("mode=off" if mode == "off" else f"below threshold (lines={changed_lines}/{A1_LINES_THRESH}, files={changed_files}/{A1_FILES_THRESH}, bundle={bundle_bytes}/{A1_BUNDLE_THRESH})")
    triggered = ok and mode != "off" and (mode == "on" or changed_lines >= A1_LINES_THRESH or changed_files >= A1_FILES_THRESH or bundle_bytes > A1_BUNDLE_THRESH)
    if not triggered:
        if args.dry_run: print(f"DRY-RUN A1: skip mode={mode} reason={reason} {stats_}")
        else: _tel("a1_fast_prep", status="skip", reason=reason, exit_code=0, **stats_)
        return {"status": "dry-run" if args.dry_run else "skip", "inject": False}
    if args.dry_run:
        print(f"DRY-RUN A1: would call claude -p --model {FAST_MODEL} --effort max --no-session-persistence --tools '' timeout={A1_TIMEOUT_SEC}s mode={mode} out={os.path.join(args.out, 'a1-brief.md')} {stats_}")
        return {"status": "dry-run", "inject": False}
    msum = {k: m.get(k) for k in ("base_sha", "head_sha", "mode", "scope", "gate", "effective_level", "stats")}
    cfs = sorted(cf, key=lambda r: int(r.get("added") or 0) + int(r.get("deleted") or 0), reverse=True)
    msum["changed_files"] = [{"path": r.get("path"), "status": r.get("status"), "added": r.get("added"), "deleted": r.get("deleted")} for r in cfs[:12]]
    if len(cfs) > 12: msum["changed_files_truncated"] = len(cfs) - 12
    msuf = f"\n\nREVIEW BUNDLE (truncated; diff≤{A1_DIFF_BYTES // 1024}KB, facts≤{A1_FACTS_BYTES // 1024}KB):\n"
    mpre = "MANIFEST SUMMARY:\n" + json.dumps(msum, ensure_ascii=False) + msuf
    if len(mpre.encode("utf-8")) > A1_MPRE_BYTES:
        msum.pop("changed_files", None); msum["changed_files_truncated"] = changed_files
        mpre = "MANIFEST SUMMARY:\n" + json.dumps(msum, ensure_ascii=False) + msuf
    raw = ""
    for p in _bundle_parts(args.out, m):
        with open(p, "rb") as f: raw += f.read().decode("utf-8", "replace")
    cut = raw.find("\n## 2. "); cut = raw.find("## 2. ") if cut < 0 else cut
    diff_part, facts_part = (raw[:cut], raw[cut:]) if cut >= 0 else (raw, "")
    rem = max(0, A1_PROMPT_BYTES - len(A1_PROMPT_HEAD.encode("utf-8")) - len(mpre.encode("utf-8")))
    diff_cap = min(A1_DIFF_BYTES, max(0, rem - A1_FACTS_BYTES))
    facts_cap = min(A1_FACTS_BYTES, max(0, rem - diff_cap))
    prompt = A1_PROMPT_HEAD + mpre + _cut_utf8(diff_part, diff_cap) + _a1_facts(facts_part, facts_cap)
    prompt_bytes = len(prompt.encode("utf-8"))
    t0 = time.monotonic(); rc = -1; out_text = ""; err = ""
    try:
        env = dict(os.environ, CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")  # skip generate_session_title call
        p = subprocess.run(["claude", "-p", "--model", FAST_MODEL, "--effort", "max", "--no-session-persistence", "--tools", ""], input=prompt, text=True, capture_output=True, timeout=A1_TIMEOUT_SEC, env=env)
        rc = p.returncode; out_text = (p.stdout or "").strip()
    except subprocess.TimeoutExpired: err = f"timeout>{A1_TIMEOUT_SEC}s"
    except OSError as exc: err = f"{type(exc).__name__}: {exc}"
    dur = round(time.monotonic() - t0, 2)
    if rc == 0 and len(out_text.encode("utf-8")) >= 80:
        os.makedirs(args.out, exist_ok=True)
        brief = out_text.encode("utf-8")[:16383].decode("utf-8", "ignore")
        with open(os.path.join(args.out, "a1-brief.md"), "w", encoding="utf-8") as f: f.write(brief + "\n")
        status = "shadow" if mode == "shadow" else "ok"
        _tel("a1_fast_prep", status=status, reason="", exit_code=rc, output_bytes=len(brief.encode("utf-8")), duration_sec=dur, prompt_bytes=prompt_bytes, **stats_)
        return {"status": status, "inject": status == "ok"}
    reason = (err or f"rc={rc} output_bytes={len(out_text.encode('utf-8'))} (min=80)")[:300]
    _tel("a1_fast_prep", status="fallback", reason=reason, exit_code=rc, duration_sec=dur, prompt_bytes=prompt_bytes, **stats_)
    return {"status": "fallback", "inject": False}
def _triage(scope):
    if scope == "small": return "直接筛掉全部 P2/P3（不输出、不展开、不修、不进 R2/R3）"
    return "仅本次引入 P0/P1 阻断；P2/P3 最多保留 ≤5 条单行清单供 Owner 过目，严禁进入 R2/R3 自动返审"
def _render_a4(pack):
    env = dict(os.environ, ORCA_PREP_SHADOW_DISABLE="1")
    p = subprocess.run(["python3", PREP_SCRIPT, "--render-role-only", "--out", pack, "--role", "a4"], text=True, capture_output=True, env=env)
    if p.returncode != 0:
        print(p.stderr or p.stdout, end="", file=sys.stderr); return None
    return os.path.join(pack, "review-pack-a4.md")
def _read_manifest(path):
    if not path: return None
    p = path if os.path.isfile(path) else os.path.join(path, "manifest.json")
    try:
        with open(p, encoding="utf-8") as f: m = json.load(f)
    except Exception: return None
    return m if isinstance(m, dict) else None
def _load_prev_manifest(prev_pack):
    m = _read_manifest(prev_pack)
    return m if m is not None and m.get("prod_added") is not None else None
def _prev_pack_head(args):
    m = _read_manifest(getattr(args, "prev_pack", None))
    sha = m.get("head_sha") if isinstance(m, dict) else None
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-fA-F]{7,64}", sha.strip()): return None
    return _git(args.repo, "rev-parse", "--verify", "--end-of-options", sha.strip() + "^{commit}") or None
def _micro_dead_branch(v):
    return (isinstance(v, dict) and type(v.get("p0")) is int and v["p0"] == 0
            and type(v.get("p1")) is int and v["p1"] > 0
            and v.get("redundant_dead_branch_only") is True
            and type(v.get("affected_lines")) is int and v["affected_lines"] < 20)
def _consecutive_micro_rounds(prev_pack):
    if not prev_pack: return False
    prev_dir = os.path.dirname(prev_pack) if os.path.isfile(prev_pack) else prev_pack
    if not _micro_dead_branch(_load_verdict(os.path.join(prev_dir, "verdict.json"))): return False
    pm = _read_manifest(prev_pack)
    pp = pm.get("prev_pack") if pm else None
    if not isinstance(pp, str) or not pp.strip(): return False
    pp = pp if os.path.isabs(pp) else os.path.join(prev_dir, pp)
    pp_dir = os.path.dirname(pp) if os.path.isfile(pp) else pp
    return _micro_dead_branch(_load_verdict(os.path.join(pp_dir, "verdict.json")))
def _r2_patch_bloat(args, m):
    cur_pa = int(m.get("prod_added") or 0); cur_pd = int(m.get("prod_deleted") or 0)
    prev = _load_prev_manifest(getattr(args, "prev_pack", None))
    if prev is not None:
        prev_pa = int(prev.get("prod_added") or 0); prev_pd = int(prev.get("prod_deleted") or 0)
        if prev.get("base_sha") == m.get("base_sha"):
            delta_added = cur_pa - prev_pa; delta_deleted = cur_pd - prev_pd
            delta_net = (cur_pa - cur_pd) - (prev_pa - prev_pd)
        else:
            delta_added = cur_pa; delta_deleted = cur_pd; delta_net = cur_pa - cur_pd
        rel_growth = round(delta_added / prev_pa, 4) if prev_pa > 0 else None
    elif m.get("mode") == "incremental":
        prev_pa = 0
        delta_added = cur_pa; delta_deleted = cur_pd; delta_net = cur_pa - cur_pd
        rel_growth = None
    else:
        return {"triggered": False, "delta_added": 0, "delta_deleted": 0, "delta_net": 0, "prev_prod_added": 0, "rel_growth": None, "reasons": []}
    reasons = []
    if delta_net > 60: reasons.append("A:delta_net>60")
    if prev_pa > 0 and delta_net > 20 and delta_added > 30 and delta_added / prev_pa > 0.30:
        reasons.append("B:delta_net>20&delta_added>30&delta_added/prev_prod_added>0.30")
    return {"triggered": bool(reasons), "delta_added": delta_added, "delta_deleted": delta_deleted, "delta_net": delta_net, "prev_prod_added": prev_pa, "rel_growth": rel_growth, "reasons": reasons}
def _r2_bloat_line(bloat):
    return (f"DRY-RUN R2-BLOAT: triggered={bloat.get('triggered')} delta_added={bloat.get('delta_added')} "
            f"delta_deleted={bloat.get('delta_deleted')} delta_net={bloat.get('delta_net')} "
            f"prev_prod_added={bloat.get('prev_prod_added')} rel_growth={bloat.get('rel_growth')} reasons={bloat.get('reasons')}")
def _r2_bloat_reminder(bloat):
    reasons = "; ".join(str(r) for r in (bloat.get("reasons") or [])) or "A/B 未命中"
    return (f"R2 补丁膨胀提醒：delta_added={bloat.get('delta_added')} delta_deleted={bloat.get('delta_deleted')} "
            f"delta_net={bloat.get('delta_net')} prev_prod_added={bloat.get('prev_prod_added')} "
            f"rel_growth={bloat.get('rel_growth')}；命中规则：{reasons}。"
            "A4 除核查上轮 P0/P1 是否闭环外，须专项核查返修补丁是否过度工程或引入 >=3 处平行重复分支/路径，"
            "按精简与正确性同权 P1 打回。")
def _completion_line(token):
    return "完成接线命令（写完结果后、结束前必须运行，不得跳过）: " + shlex.join([sys.executable or "python3", os.path.abspath(__file__), "complete", "--token", token])
def _spec_text(pack_path, role, idx, scope, round_, a1_inject=False, completion_token=None):
    out = os.path.dirname(pack_path)
    lines = _diff_guard(out, a1_inject) + [_spec_guard(a1_inject), f"Review pack: {pack_path}", f"Round: R{round_}; role: {role}; scope: {scope}", f"P2/P3 分流：{_triage(scope)}。"] + _pack_inputs(out, a1_inject)
    if round_ >= 2 and role == "a4":
        try:
            with open(os.path.join(out, "manifest.json"), encoding="utf-8") as f: m = json.load(f)
        except Exception: m = {}
        bloat = m.get("r2_patch_bloat") if isinstance(m, dict) else None
        if isinstance(bloat, dict) and bloat.get("triggered"):
            lines.append(_r2_bloat_reminder(bloat))
    if role == "a4":
        lines.append(A4_EXHAUSTIVE_SCAN_GUARD)
        lines.append("verdict.json 可选字段（兼容旧缺省）：redundant_dead_branch_only: bool、affected_lines: int。")
        if round_ >= 2: lines.append(A4_MICRO_ROUND_GUARD)
        lines.append(f"结束必须写 {os.path.join(out, 'verdict.json')}：{VERDICT_SCHEMA}；{BLOCKING_RULE}。")
    else:
        lines.append(f"结束必须写发现报告到 {os.path.join(out, f'findings-{idx}.md')}。")
    if completion_token:
        lines.append(_completion_line(completion_token))
    return "\n".join(lines) + "\n"
def _verify_spec(pack, pack_path, findings, escalate_from, round_, scope, a1_inject=False, level=None, base_level=None, completion_token=None):
    lines = _diff_guard(pack, a1_inject) + [_spec_guard(a1_inject), f"Review pack: {pack_path}", f"Round: R{round_}; role: a4 (verify); scope: {scope}", f"P2/P3 分流：{_triage(scope)}。"] + _pack_inputs(pack, a1_inject)
    lines += [f"Findings: {p}" for p in findings]
    if level:
        src = (f"；单向升档自 pack effective_level={base_level}" if base_level and base_level != level
               else (f"；pack effective_level={base_level}" if base_level else ""))
        lines.append(f"Review level: {level}（verify 最终有效档位{src}；[review:{level}]）")
    if escalate_from: lines.append(f"Escalate from: {escalate_from}")
    lines.append(A4_EXHAUSTIVE_SCAN_GUARD)
    lines.append("verdict.json 可选字段（兼容旧缺省）：redundant_dead_branch_only: bool、affected_lines: int。")
    if round_ >= 2: lines.append(A4_MICRO_ROUND_GUARD)
    lines.append(f"结束必须写 {os.path.join(pack, 'verdict.json')}：{VERDICT_SCHEMA}；{BLOCKING_RULE}。")
    if completion_token:
        lines.append(_completion_line(completion_token))
    return "\n".join(lines) + "\n"
def _load_verdict(path):
    try:
        with open(path, encoding="utf-8") as f: v = json.load(f)
    except Exception: return None
    return v if isinstance(v, dict) and all(k in v for k in ("p0", "p1", "blocking")) else None
def _register(dispatch_id, entry):
    path = DISPATCH_REG
    try:
        with open(path, encoding="utf-8") as f: reg = json.load(f)
        if not isinstance(reg, dict): reg = {}
    except Exception: reg = {}
    reg.pop(dispatch_id, None); reg[dispatch_id] = entry; reg = dict(list(reg.items())[-200:])
    _write_json(path, reg)
def _worker_cmd(title, spec, model, effort, args):
    cmd = [ORCA_BIN, "orchestration", "worker-start", "--worktree", args.worktree]
    if args.repo_project: cmd += ["--repo", args.repo_project]
    cmd += ["--agent", "claude", "--model", model, "--effort", effort]
    if args.item is not None: cmd += ["--item", str(args.item)]
    return cmd + ["--task-title", title, "--spec-file", spec]
def _launch(cmd, dry_run, pack_dir, role, level, round_, scope, ledger_ctx=None, stage="", completion_token=None):
    if dry_run:
        print("DRY-RUN:", shlex.join(cmd)); return 0
    verdict_path = os.path.join(str(pack_dir), "verdict.json")
    verdict_sig = _file_sig(verdict_path) if completion_token else None
    p = subprocess.run(cmd, text=True, capture_output=True)
    if p.stdout: print(p.stdout, end="" if p.stdout.endswith("\n") else "\n")
    if p.stderr: print(p.stderr, end="", file=sys.stderr)
    m = re.search(r"dispatchId=(\S+)", p.stdout or "")
    dispatch_id = m.group(1) if m else None
    if m:
        entry = {"pack_dir": str(pack_dir), "role": role, "level": level, "round": round_, "scope": scope, "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")}
        if completion_token and p.returncode == 0:
            ctx = ledger_ctx or {}; manifest = ctx.get("manifest") or {}; cargs = ctx.get("args")
            entry.update({"completion_token": str(completion_token), "stage": stage,
                          "head_sha": str(manifest.get("head_sha") or ctx.get("head_sha") or ""),
                          "verdict_path": verdict_path, "verdict_sig_before": verdict_sig,
                          "item": getattr(cargs, "item", None)})
        _register(dispatch_id, entry)
    if p.returncode == 0 and ledger_ctx is not None:
        _ledger_sync_launch(ledger_ctx, role=role, level=level, round_=round_, scope=scope, dispatch_id=dispatch_id, stage=stage)
    return p.returncode
def _run_smoke_gate(args, out_dir):
    epath = os.path.join(out_dir, "smoke_evidence.json")
    try: g = subprocess.run(["git", "-C", args.repo, "rev-parse", "--verify", f"{args.head}^{{commit}}"], capture_output=True, text=True, timeout=10); cur = g.stdout.strip() if g.returncode == 0 else ""
    except Exception: cur = ""
    if args.smoke_cmd is not None:
        if not args.smoke_cmd.strip(): print("[smoke-gate][BLOCK] empty --smoke-cmd", file=sys.stderr); sys.exit(2)
        try:
            p = subprocess.run(args.smoke_cmd, shell=True, cwd=args.repo, capture_output=True, text=True, timeout=120); rc, so, se = p.returncode, p.stdout or "", p.stderr or ""
        except Exception as exc:
            rc, so, se = (124 if isinstance(exc, subprocess.TimeoutExpired) else -1), "", str(exc)
        rec = {"cmd": args.smoke_cmd, "exit_code": rc, "head_sha": cur, "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"), "stdout_tail": so[-500:], "stderr_tail": se[-500:]}
        _write_json(epath, rec)
        if rc != 0 or not cur: print(f"[smoke-gate][BLOCK] smoke-cmd rc={rc} head_sha={cur or 'invalid'} evidence={epath}", file=sys.stderr); sys.exit(2)
        print(f"[smoke-gate][OK] smoke-cmd rc=0 head_sha={cur} evidence={epath}"); return
    if args.round != 1 or args.no_smoke_gate: return
    try: ev = json.load(open(epath, encoding="utf-8"))
    except Exception: ev = {}
    if isinstance(ev, dict) and ev.get("exit_code") == 0 and cur and ev.get("head_sha") == cur: print(f"[smoke-gate][OK] evidence={epath} head_sha={cur}"); return
    print(f"[smoke-gate][BLOCK] missing/stale smoke_evidence.json expected_sha={cur or 'invalid'} evidence={epath}", file=sys.stderr); sys.exit(2)
def _cmd_start(args):
    for label, value in (("--repo", args.repo), ("--out", getattr(args, "out", None))):
        path_err = _tmp_path_error(label, value)
        if path_err: print(path_err, file=sys.stderr); return 2
    # Stage 0: pure-memory argument validation.
    err = _validate_args(args)
    if err: print(err, file=sys.stderr); return 2
    if args.round >= 2 and not _owner_override_active(args) and _consecutive_micro_rounds(args.prev_pack):
        print("REJECT_DESIGN: 连续两轮微冗余死分支（<20 行）续补丁；要求 A2 整单减法，不得续微补丁", file=sys.stderr); return 2
    # Stage 1: resolve target once from args.repo (never query args.worktree).
    target = _resolve_target(args); args.out = out_dir = target["out_dir"]; override = _override_reason(args)
    prev_head = _prev_pack_head(args)
    # Stage 2: read-only pre-admission before makedirs/smoke/prep/A1.
    err = _prev_pack_error(args) or (_admit_round(target, override, record=False) if not args.dry_run else None)
    if err: print(err, file=sys.stderr); return 2
    # Stage 3: collect evidence and select seats.
    os.makedirs(out_dir, exist_ok=True); _run_smoke_gate(args, out_dir)
    prep_role = "a4" if args.round >= 2 and not args.full_find else "a3"
    prep = ["python3", PREP_SCRIPT, "--repo", args.repo, "--base", args.base, "--head", args.head, "--out", out_dir, "--role", prep_role, "--scope", args.scope]
    prep += (["--prev-head", prev_head] if prev_head else []) + (["--min-level", args.min_level] if args.min_level else []) + (["--max-net", str(args.max_net)] if args.max_net is not None else []) + (["--no-bloat-gate"] if args.no_bloat_gate else [])
    if args.cpp_fact_card is not None: prep += ["--cpp-fact-card", args.cpp_fact_card]
    p = subprocess.run(prep, text=True, capture_output=True)
    if p.stdout: print(p.stdout, end="" if p.stdout.endswith("\n") else "\n")
    if p.stderr: print(p.stderr, end="", file=sys.stderr)
    if p.returncode != 0: return p.returncode
    mpath = os.path.join(out_dir, "manifest.json")
    try:
        with open(mpath, encoding="utf-8") as f: m = json.load(f)
    except Exception as exc:
        print(f"ERROR: manifest.json 不可读: {exc}", file=sys.stderr); return 2
    if m.get("scope") != args.scope: print(f"ERROR: manifest scope={m.get('scope')!r} 与 --scope {args.scope} 不一致", file=sys.stderr); return 2
    if args.round >= 2:
        if args.prev_pack: m["prev_pack"] = os.path.abspath(args.prev_pack)
        if (getattr(args, "merge_check", False) and prev_head and m.get("gate") == "PASS"
                and m.get("ast_no_semantic_drift") is True
                and _verdict_passed(_load_verdict(os.path.join(args.prev_pack, "verdict.json")) if args.prev_pack else None)):
            _write_json(mpath, m)
            print(f"SKIP_AST_NO_SEMANTIC_DRIFT: prev_head={prev_head}..{args.head} AST 零语义改动，0 review workers"); return 0
        bloat = _r2_patch_bloat(args, m); m["r2_patch_bloat"] = bloat; _write_json(mpath, m)
        if args.dry_run: print(_r2_bloat_line(bloat))
        else:
            _tel("r2_patch_bloat", status="triggered" if bloat["triggered"] else "skip",
                 reason=",".join(bloat["reasons"]), exit_code=0, **{k: bloat[k] for k in ("triggered", "delta_added", "delta_deleted", "delta_net", "prev_prod_added", "rel_growth", "reasons")})
    level, gate = m.get("effective_level"), m.get("gate")
    if gate != "PASS" or level == "no_code_diff": print(f"GATE {gate} effective_level={level}: 0 review workers"); return 0
    if args.min_level and LEVEL_RANK.get(level, -1) < LEVEL_RANK[args.min_level]: print(f"ERROR: prep effective_level={level!r} 低于 --min-level {args.min_level}（单向升档未生效）", file=sys.stderr); return 2
    a1 = _a1_prep(args, m, args.a1_prep or os.environ.get("ORCA_A1_PREP_MODE") or "auto")  # Item 297: default auto (non-blocking, fallback on error); rollback via --a1-prep off|shadow or ORCA_A1_PREP_MODE=off|shadow
    if a1.get("status") not in ("skip", "dry-run"):
        m["a1_prep"] = a1["status"]; _write_json(mpath, m)
    seats = _select_seats(level, args.round, args.full_find)
    if seats is None: print(f"ERROR: unknown effective_level {level!r}", file=sys.stderr); return 2
    scope = args.scope; repo_name = os.path.basename(os.path.normpath(args.repo)); rc = 0
    a4_pack = os.path.join(out_dir, "review-pack.md")
    if prep_role != "a4" and any(role == "a4" for _, _, role in seats):
        a4_pack = _render_a4(out_dir)
        if not a4_pack: return 2
    # Stage 4: atomic round admission before specs/workers.
    if not args.dry_run:
        err = _admit_round(target, override, record=True)
        if err: print(err, file=sys.stderr); return 2
    for idx, (model, effort, role) in enumerate(seats):
        token = uuid.uuid4().hex
        spec = os.path.join(out_dir, f"spec-r{args.round}-{role}-{idx}.md")
        with open(spec, "w", encoding="utf-8") as f: f.write(_spec_text(a4_pack if role == "a4" else os.path.join(out_dir, "review-pack.md"), role, idx, scope, args.round, a1.get("inject", False), completion_token=token))
        title = f"[review:{level}][scope:{scope}][action:{role.upper()}][round:R{args.round}] Code review ({repo_name})"
        ctx = {"args": args, "manifest": m, "repo": target["repo_root"], "head_sha": target["head_sha"], "model": model, "effort": effort, "dry_run": bool(args.dry_run), "owner_override": bool(_owner_override_active(args))}
        rc = _launch(_worker_cmd(title, spec, model, effort, args), args.dry_run, out_dir, role, level, args.round, scope, ledger_ctx=ctx, stage="start", completion_token=token) or rc
    return rc
def _cmd_verify(args):
    try:
        with open(os.path.join(args.pack, "manifest.json"), encoding="utf-8") as f: m = json.load(f)
    except Exception as exc: print(f"ERROR: manifest.json 不可读: {exc}", file=sys.stderr); return 2
    if not isinstance(m, dict): print("ERROR: manifest.json 非 JSON 对象", file=sys.stderr); return 2
    scope = m.get("scope")
    if scope not in ("small", "medium", "large"): print(f"ERROR: manifest.json 缺少显式有效 scope（实际={scope!r}），无标输入请报告缺失，禁止猜分档", file=sys.stderr); return 2
    for p in args.findings:
        if not os.path.isfile(p): print(f"ERROR: findings 文件不存在: {p}", file=sys.stderr); return 2
    base_level = m.get("effective_level")
    if base_level not in LEVEL_RANK: print(f"ERROR: manifest.json effective_level 非法或缺失: {base_level!r}", file=sys.stderr); return 2
    rank = LEVEL_RANK[base_level]
    if args.escalate_from: rank = max(rank, min(len(LEVELS) - 1, LEVEL_RANK[args.escalate_from] + 1))
    if args.min_level: rank = max(rank, LEVEL_RANK[args.min_level])
    level = LEVELS[rank]; model, effort = (FRONTIER_MODEL, "max") if level == "L3" else (FRONTIER_MODEL, "high")
    pack_path = _render_a4(args.pack)
    if not pack_path: return 2
    spec = os.path.join(args.pack, f"spec-verify-r{args.round}.md")
    token = uuid.uuid4().hex
    with open(spec, "w", encoding="utf-8") as f: f.write(_verify_spec(args.pack, pack_path, args.findings, args.escalate_from, args.round, scope, m.get("a1_prep") == "ok", level, base_level, completion_token=token))
    repo_name = os.path.basename(os.path.normpath(args.pack)); title = f"[review:{level}][scope:{scope}][action:A4][round:R{args.round}] Verify review ({repo_name})"
    ctx = {"args": args, "manifest": m, "repo": m.get("repo") or "", "head_sha": m.get("head_sha") or "", "model": model, "effort": effort, "dry_run": bool(args.dry_run), "owner_override": bool(_owner_override_active(args))}
    return _launch(_worker_cmd(title, spec, model, effort, args), args.dry_run, args.pack, "a4", level, args.round, scope, ledger_ctx=ctx, stage="verify", completion_token=token)
def _slim_final_exempt(scope, level, multi_round, force):
    reasons = []
    if scope != "small": reasons.append(f"scope={scope} (only small can exempt)")
    if level not in ("L0", "L1"): reasons.append(f"effective_level={level} (L2/L3 must run)")
    if multi_round: reasons.append("multi-round")
    if force: reasons.append("force")
    return (True, SLIM_FINAL_EXEMPT_REASON) if not reasons else (False, "execute: " + "; ".join(reasons))
def _slim_final_out_error(repo_root, out_dir, base_sha, head_sha, dry_run=False):
    out_real = os.path.realpath(os.path.abspath(out_dir)); repo_real = os.path.realpath(os.path.abspath(repo_root))
    if out_real == repo_real or out_real.startswith(repo_real + os.sep):
        return f"BLOCKED: --out 必须在仓库外（只读工作区）: {out_dir}"
    start_real = os.path.realpath(os.path.abspath(_default_artifact_out(repo_root, base_sha, head_sha)))
    if out_real == start_real or start_real.startswith(out_real + os.sep):
        return f"BLOCKED: --out 不得与 start 默认轮次产物目录冲突（start_default={start_real}）: {out_dir}"
    if os.path.isfile(out_real): return f"BLOCKED: --out 指向已有文件: {out_dir}"
    if os.path.isdir(out_real) and os.listdir(out_real):
        meta_path = os.path.join(out_real, "slim_final_meta.json")
        if not os.path.isfile(meta_path):
            return f"BLOCKED: --out 目录非空且非 slim-final 产物目录（禁止覆盖既有轮次产物）: {out_dir}"
        try:
            with open(meta_path, encoding="utf-8") as f: old = json.load(f)
        except Exception:
            return f"BLOCKED: --out 中 slim_final_meta.json 不可读（拒绝覆盖）: {out_dir}"
        if not isinstance(old, dict) or old.get("stage") != SLIM_FINAL_STAGE or old.get("base_sha") != base_sha or old.get("head_sha") != head_sha:
            return f"BLOCKED: --out 已是其他基线/HEAD 的 slim-final 目录（禁止混写）: {out_dir}"
        if dry_run:
            if old.get("dry_run") is not True:
                return f"BLOCKED: --dry-run 拒绝覆写已有真实 slim-final meta（dry_run={old.get('dry_run')!r}）: {out_dir}"
            verdict_path = os.path.join(out_real, "verdict.json")
            if os.path.isfile(verdict_path):
                try:
                    with open(verdict_path, encoding="utf-8") as f: old_verdict = json.load(f)
                except Exception:
                    return f"BLOCKED: --dry-run 拒绝覆写不可读的既有 verdict.json: {out_dir}"
                if not isinstance(old_verdict, dict) or old_verdict.get("dry_run") is not True:
                    return f"BLOCKED: --dry-run 拒绝覆写已有真实 verdict.json: {out_dir}"
    return None
def _slim_final_spec(pack_path, scope, level, a1_inject=False, completion_token=None):
    out = os.path.dirname(pack_path)
    lines = _diff_guard(out, a1_inject) + [
        _spec_guard(a1_inject), f"Review pack: {pack_path}",
        f"Stage: slim-final; role: a4 (single-seat final simplification); scope: {scope}; effective_level: {level}",
        "本次为合入前整单纯精简终审，审查范围严格限定以下三项（不得扩展为其他审查项）：",
        *SLIM_FINAL_ITEMS,
        f"P2/P3 分流：{_triage(scope)}。",
        A4_EXHAUSTIVE_SCAN_GUARD,
    ] + _pack_inputs(out, a1_inject)
    lines.append(f"结束必须写 {os.path.join(out, 'verdict.json')}：{SLIM_FINAL_VERDICT_SCHEMA}；{BLOCKING_RULE}；stage 固定为 \"slim-final\"。")
    if completion_token:
        lines.append(_completion_line(completion_token))
    return "\n".join(lines) + "\n"
def _slim_final_triage_evidence(m, dry_run, prep):
    dry_skip = bool(dry_run and "--no-llm-triage" in prep)
    votes = m.get("dpsk_votes") if isinstance(m.get("dpsk_votes"), list) else []
    vote_levels = [v.get("level") for v in votes if isinstance(v, dict) and v.get("level")]
    fallback = bool(m.get("triage_fallback"))
    if dry_skip:
        mode, called = "skipped_zero_llm_dry_run", False
    elif vote_levels and not fallback:
        mode, called = "actual_llm_triage", True
    elif votes:
        mode, called = "llm_triage_failed_fallback", True
    elif fallback:
        mode, called = "fallback_no_llm_result", False
    else:
        mode, called = "skipped", False
    return {
        "mode": mode, "llm_triage_called": called, "dry_run_zero_llm": dry_skip,
        "routing_line": m.get("routing_line"), "scenario": m.get("scenario"),
        "code_floor": m.get("code_floor"), "effective_level": m.get("effective_level"),
        "dpsk_level": m.get("dpsk_level"), "dpsk_median_level": m.get("dpsk_median_level"),
        "dpsk_votes_count": len(votes), "vote_levels": vote_levels,
        "triage_fallback": fallback, "fallback_floor": m.get("fallback_floor"),
        "dpsk_reason": m.get("dpsk_reason"),
    }
def _cmd_slim_final(args):
    for label, value in (("--repo", args.repo), ("--out", getattr(args, "out", None))):
        path_err = _tmp_path_error(label, value)
        if path_err: print(path_err, file=sys.stderr); return 2
    if not args.scope: print("ERROR: 必须显式提供 --scope small|medium|large（禁止猜分档）", file=sys.stderr); return 2
    target = _resolve_target(args, default_out_fn=_default_slim_final_artifact_out)
    args.out = out_dir = target["out_dir"]; base_sha, head_sha = target["base_sha"], target["head_sha"]
    err = _slim_final_out_error(target["repo_root"], out_dir, base_sha, head_sha, dry_run=bool(args.dry_run))
    if err: print(err, file=sys.stderr); return 2
    prev_meta = {}
    old_meta_path = os.path.join(out_dir, "slim_final_meta.json")
    if os.path.isfile(old_meta_path):
        try:
            with open(old_meta_path, encoding="utf-8") as f: prev_meta = json.load(f)
        except Exception:
            prev_meta = {}
    # prep's static checker refuses an existing static-card output path. Once _slim_final_out_error has
    # confirmed same stage/BASE/HEAD ownership and dry-run protection, every rerun in this directory
    # (dry-run -> real, worker retry, exempt -> --force, failed prep/validation) must clear the old
    # ordinary static-card directory before prep. A symlink is never followed.
    stale_static = os.path.join(out_dir, "static-card")
    if (isinstance(prev_meta, dict) and prev_meta.get("stage") == SLIM_FINAL_STAGE
            and prev_meta.get("base_sha") == base_sha and prev_meta.get("head_sha") == head_sha
            and os.path.isdir(stale_static) and not os.path.islink(stale_static)):
        shutil.rmtree(stale_static, ignore_errors=True)
    # Real runs use the normal prep triage path; --dry-run keeps zero-LLM by passing --no-llm-triage
    # and records that the resulting level is deterministic/fallback evidence rather than actual triage.
    prep = ["python3", PREP_SCRIPT, "--repo", args.repo, "--base", args.base, "--head", args.head,
            "--out", out_dir, "--mode", "full", "--role", "a4", "--scope", args.scope]
    prep += (["--min-level", args.min_level] if args.min_level else []) + (["--max-net", str(args.max_net)] if args.max_net is not None else []) + (["--no-bloat-gate"] if args.no_bloat_gate else [])
    if args.cpp_fact_card is not None: prep += ["--cpp-fact-card", args.cpp_fact_card]
    if args.dry_run: prep.append("--no-llm-triage")
    repo_name = os.path.basename(os.path.normpath(target["repo_root"])) or "repo"
    def persist_failure(decision, prep_rc, error, **extra):
        reason = extra.pop("reason", decision)
        meta = {
            "stage": SLIM_FINAL_STAGE, "decision": decision, "exempt": False, "reason": reason,
            "scope": args.scope, "effective_level": None, "multi_round": bool(args.multi_round), "force": bool(args.force),
            "dry_run": bool(args.dry_run), "base_sha": base_sha, "head_sha": head_sha, "repo": target["repo_root"],
            "out_dir": os.path.realpath(os.path.abspath(out_dir)), "prev_pack": args.prev_pack,
            "prep": {"script": PREP_SCRIPT, "args": prep, "mode": "full", "role": "a4",
                     "gate": extra.pop("gate", None), "effective_level": None,
                     "routing_line": extra.pop("routing_line", None), "scenario": extra.pop("scenario", None),
                     "manifest": os.path.join(out_dir, "manifest.json"), "cpp_fact_card": args.cpp_fact_card,
                     "max_net": args.max_net, "no_bloat_gate": bool(args.no_bloat_gate)},
            "seat": None, "spec": None, "launched": False, "worker_rc": None, "a1_prep": None,
            "verdict_path": os.path.join(out_dir, "verdict.json"),
            "prep_rc": prep_rc, "error": error, **extra,
        }
        try:
            os.makedirs(out_dir, exist_ok=True)
            _write_json(os.path.join(out_dir, "slim_final_meta.json"), meta)
        except OSError as exc:
            print(f"WARNING: 无法写入失败元数据 slim_final_meta.json: {exc}", file=sys.stderr)
    p = subprocess.run(prep, text=True, capture_output=True, env=dict(os.environ, ORCA_PREP_SHADOW_DISABLE="1"))
    if p.stdout: print(p.stdout, end="" if p.stdout.endswith("\n") else "\n")
    if p.stderr: print(p.stderr, end="", file=sys.stderr)
    if p.returncode != 0:
        persist_failure("prep_failed", p.returncode, (p.stderr or p.stdout or "").strip()[-2000:],
                        reason=f"prep_failed: rc={p.returncode}")
        return p.returncode
    mpath = os.path.join(out_dir, "manifest.json")
    try:
        with open(mpath, encoding="utf-8") as f: m = json.load(f)
    except Exception as exc:
        msg = f"manifest.json 不可读: {exc}"; print(f"ERROR: {msg}", file=sys.stderr)
        persist_failure("validation_failed", 0, msg, reason=f"validation_failed: {msg}")
        return 2
    if not isinstance(m, dict):
        msg = "manifest.json 非 JSON 对象"; print(f"ERROR: {msg}", file=sys.stderr)
        persist_failure("validation_failed", 0, msg, reason=f"validation_failed: {msg}")
        return 2
    def fail_validation(msg):
        print(f"ERROR: {msg}", file=sys.stderr)
        persist_failure("validation_failed", 0, msg, reason=f"validation_failed: {msg}",
                        gate=m.get("gate"), routing_line=m.get("routing_line"), scenario=m.get("scenario"))
        return 2
    if m.get("scope") != args.scope: return fail_validation(f"manifest scope={m.get('scope')!r} 与 --scope {args.scope} 不一致")
    if m.get("gate") != "PASS": return fail_validation(f"prep gate={m.get('gate')!r} 非 PASS")
    level = m.get("effective_level")
    if level not in LEVEL_RANK: return fail_validation(f"prep effective_level 非法或缺失: {level!r}")
    if args.min_level and LEVEL_RANK[level] < LEVEL_RANK[args.min_level]:
        return fail_validation(f"prep effective_level={level!r} 低于 --min-level {args.min_level}（单向升档未生效）")
    triage = _slim_final_triage_evidence(m, bool(args.dry_run), prep)
    exempt, reason = _slim_final_exempt(args.scope, level, args.multi_round, args.force)
    os.makedirs(out_dir, exist_ok=True)
    meta = {
        "stage": SLIM_FINAL_STAGE, "decision": "exempt" if exempt else "execute", "exempt": exempt, "reason": reason,
        "scope": args.scope, "effective_level": level, "multi_round": bool(args.multi_round), "force": bool(args.force),
        "dry_run": bool(args.dry_run), "base_sha": base_sha, "head_sha": head_sha, "repo": target["repo_root"],
        "out_dir": os.path.realpath(os.path.abspath(out_dir)), "prev_pack": args.prev_pack,
        "triage": triage,
        "decision_basis": ("dry-run: --no-llm-triage skipped zero-LLM; level uses prep deterministic/fallback evidence, no actual LLM triage called"
                           if args.dry_run else f"real prep triage mode={triage['mode']}"),
        "prep": {"script": PREP_SCRIPT, "args": prep, "mode": m.get("mode"), "role": m.get("role"),
                 "gate": m.get("gate"), "effective_level": level, "routing_line": m.get("routing_line"),
                 "scenario": m.get("scenario"), "manifest": mpath, "cpp_fact_card": args.cpp_fact_card,
                 "max_net": args.max_net, "no_bloat_gate": bool(args.no_bloat_gate),
                 "manifest_max_net": m.get("max_net"), "effective_max_net": m.get("effective_max_net"),
                 "net_prod": m.get("net_prod")},
        "seat": None, "spec": None, "launched": False, "worker_rc": None, "a1_prep": None,
        "verdict_path": os.path.join(out_dir, "verdict.json"),
    }
    if args.dry_run:
        print(f"DRY-RUN SLIM-FINAL: triage={triage['mode']} zero_llm=true (--no-llm-triage); no actual LLM triage called; "
              f"routing_line={triage['routing_line']} scenario={triage['scenario']} code_floor={triage['code_floor']} "
              f"effective_level={level} fallback_floor={triage['fallback_floor']} reason={triage['dpsk_reason']}")
    else:
        print(f"SLIM-FINAL: triage={triage['mode']} routing_line={triage['routing_line']} scenario={triage['scenario']} "
              f"votes={triage['dpsk_votes_count']} vote_levels={triage['vote_levels']} effective_level={level} "
              f"fallback_floor={triage['fallback_floor']} reason={triage['dpsk_reason']}")
    if exempt:
        verdict = {"p0": 0, "p1": 0, "blocking": False, "p2_count": 0,
                   "summary": SLIM_FINAL_EXEMPT_REASON, "stage": SLIM_FINAL_STAGE,
                   "exempt": True, "reason": SLIM_FINAL_EXEMPT_REASON}
        if args.dry_run: verdict["dry_run"] = True
        _write_json(meta["verdict_path"], verdict)
        _write_json(os.path.join(out_dir, "slim_final_meta.json"), meta)
        if not args.dry_run:
            ctx = {"args": args, "manifest": m, "repo": target["repo_root"], "head_sha": head_sha, "model": FRONTIER_MODEL, "effort": "high", "dry_run": False, "owner_override": False}
            _ledger_sync_launch(ctx, role="a4", level=level, round_=1, scope=args.scope, dispatch_id=None, stage=SLIM_FINAL_STAGE, verdict=verdict, exempt=True)
        print(f"{'DRY-RUN ' if args.dry_run else ''}SLIM-FINAL: exempt reason={SLIM_FINAL_EXEMPT_REASON} scope={args.scope} effective_level={level} verdict={meta['verdict_path']}")
        return 0
    a1 = _a1_prep(argparse.Namespace(**{**vars(args), "round": 1}), m, args.a1_prep or "off")
    if a1.get("status") not in ("skip", "dry-run"):
        m["a1_prep"] = a1["status"]; _write_json(mpath, m)
    meta["a1_prep"] = a1
    pack_path = os.path.join(out_dir, "review-pack.md")
    spec = os.path.join(out_dir, "spec-slim-final-0.md")
    token = uuid.uuid4().hex
    with open(spec, "w", encoding="utf-8") as f: f.write(_slim_final_spec(pack_path, args.scope, level, a1.get("inject", False), completion_token=token))
    meta["spec"] = spec; meta["seat"] = {"role": "a4", "model": FRONTIER_MODEL, "effort": "high", "count": 1}
    title = f"[review:{level}][scope:{args.scope}][action:A4][slim-final] Final simplification review ({repo_name})"
    cmd = _worker_cmd(title, spec, FRONTIER_MODEL, "high", args)
    if not args.dry_run and os.path.isfile(meta["verdict_path"]): os.unlink(meta["verdict_path"])
    print(f"{'DRY-RUN ' if args.dry_run else ''}SLIM-FINAL: execute reason={reason} seat=gpt:high model={FRONTIER_MODEL} effort=high count=1 spec={spec}")
    try:
        ctx = {"args": args, "manifest": m, "repo": target["repo_root"], "head_sha": head_sha, "model": FRONTIER_MODEL, "effort": "high", "dry_run": bool(args.dry_run), "owner_override": False}
        rc = _launch(cmd, args.dry_run, out_dir, "a4", level, 1, args.scope, ledger_ctx=ctx, stage=SLIM_FINAL_STAGE, completion_token=token)
    except OSError as exc:
        print(f"ERROR: worker-start 启动失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        meta["worker_error"] = f"{type(exc).__name__}: {exc}"
        _write_json(os.path.join(out_dir, "slim_final_meta.json"), meta)
        return 2
    meta["launched"] = not args.dry_run; meta["worker_rc"] = None if args.dry_run else rc
    _write_json(os.path.join(out_dir, "slim_final_meta.json"), meta)
    return rc
def _cmd_complete(args):
    token = str(args.token or "")
    try:
        with open(DISPATCH_REG, encoding="utf-8") as f: reg = json.load(f)
    except Exception: reg = {}
    found = None
    if token and isinstance(reg, dict):
        for did, ent in reg.items():
            if isinstance(ent, dict) and ent.get("completion_token") == token:
                found = (did, ent); break
    if found is None:
        _tel("review_complete", status="error", reason="invalid_token", exit_code=2)
        print("ERROR: invalid completion token", file=sys.stderr); return 2
    dispatch_id, ent = found
    role = str(ent.get("role") or "")
    verdict = None
    if role == "a4":
        vpath = ent.get("verdict_path") or os.path.join(str(ent.get("pack_dir") or ""), "verdict.json")
        sig_now = _file_sig(vpath)
        if sig_now is None or sig_now == ent.get("verdict_sig_before"):
            _tel("review_complete", status="error", reason="stale_or_missing_verdict", exit_code=2, dispatch=dispatch_id)
            print(f"ERROR: verdict.json 缺失或未在本轮更新（旧结果不得归属本轮）: {vpath}", file=sys.stderr); return 2
        verdict = _load_verdict(vpath)
        if verdict is None:
            _tel("review_complete", status="error", reason="verdict_invalid", exit_code=2, dispatch=dispatch_id)
            print(f"ERROR: verdict.json 非法或缺字段: {vpath}", file=sys.stderr); return 2
    expect = {"head_sha": ent.get("head_sha") or "", "round": ent.get("round"), "stage": ent.get("stage") or "",
              "role": role.upper(), "level": ent.get("level") or ""}
    res = _ledger_sync_completion(dispatch_id=dispatch_id, verdict=verdict, outcome=args.outcome or "succeeded",
                                  report_path=args.report_path, task_id=args.task_id, acceptance_id=args.acceptance_id, expect=expect)
    if res is None:
        print("WARN: work ledger unavailable; completion not recorded", file=sys.stderr); return 0
    reason = res.get("reason") or ""
    if reason in ("run_not_found", "review_identity_conflict"):
        _tel("review_complete", status="error", reason=reason, exit_code=2, dispatch=dispatch_id)
        print(f"ERROR: completion rejected reason={reason} dispatch={dispatch_id}", file=sys.stderr); return 2
    if (res.get("details") or {}).get("stale_acceptance"):
        _tel("review_complete", status="error", reason="stale_review_completion", exit_code=2, dispatch=dispatch_id)
        print(f"ERROR: stale review completion dispatch={dispatch_id}", file=sys.stderr); return 2
    _tel("review_complete", status="ok", reason=reason or "ok", exit_code=0, dispatch=dispatch_id)
    print(f"COMPLETE: dispatch={dispatch_id} verdict={res.get('verdict')} reason={reason or 'ok'} recorded={bool(res.get('recorded'))}")
    return 0
def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start")
    s.add_argument("--repo", required=True); s.add_argument("--base", required=True)
    s.add_argument("--head", default="HEAD"); s.add_argument("--out", default=None)
    s.add_argument("--worktree", required=True); s.add_argument("--repo-project", default=None)
    s.add_argument("--item", type=int, default=None); s.add_argument("--round", type=int, default=1)
    s.add_argument("--prev-pack", default=None); s.add_argument("--owner-override", default=None)
    s.add_argument("--override-round-cap-reason", default=None); s.add_argument("--full-find", action="store_true")
    s.add_argument("--merge-check", action="store_true")
    s.add_argument("--scope", choices=["small", "medium", "large"], default=None); s.add_argument("--a1-prep", choices=["auto", "on", "shadow", "off"], default=None)
    s.add_argument("--min-level", type=_level_arg, default=None, help=MIN_LEVEL_HELP)
    s.add_argument("--max-net", type=int, default=None); s.add_argument("--no-bloat-gate", action="store_true")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--smoke-cmd", default=None); s.add_argument("--no-smoke-gate", action="store_true")
    s.add_argument("--cpp-fact-card", default=None)
    v = sub.add_parser("verify")
    v.add_argument("--pack", required=True); v.add_argument("--findings", action="append", required=True)
    v.add_argument("--worktree", required=True); v.add_argument("--repo-project", default=None)
    v.add_argument("--item", type=int, default=None); v.add_argument("--escalate-from", type=_level_arg, default=None)
    v.add_argument("--min-level", type=_level_arg, default=None, help=MIN_LEVEL_HELP)
    v.add_argument("--round", type=int, default=1); v.add_argument("--dry-run", action="store_true")
    sf = sub.add_parser("slim-final")
    sf.add_argument("--repo", required=True); sf.add_argument("--base", required=True)
    sf.add_argument("--head", default="HEAD"); sf.add_argument("--out", default=None)
    sf.add_argument("--worktree", required=True); sf.add_argument("--repo-project", default=None)
    sf.add_argument("--item", type=int, default=None); sf.add_argument("--prev-pack", default=None)
    sf.add_argument("--scope", choices=["small", "medium", "large"], default=None)
    sf.add_argument("--min-level", type=_level_arg, default=None, help=MIN_LEVEL_HELP)
    sf.add_argument("--max-net", type=int, default=None); sf.add_argument("--no-bloat-gate", action="store_true")
    sf.add_argument("--multi-round", action="store_true"); sf.add_argument("--force", action="store_true")
    sf.add_argument("--cpp-fact-card", default=None)
    sf.add_argument("--a1-prep", choices=["auto", "on", "shadow", "off"], default=None)
    sf.add_argument("--dry-run", action="store_true")
    c = sub.add_parser("complete")
    c.add_argument("--token", required=True); c.add_argument("--outcome", default="succeeded")
    c.add_argument("--report-path", default=None); c.add_argument("--task-id", default=None); c.add_argument("--acceptance-id", default=None)
    args = parser.parse_args(argv)
    if args.cmd == "start": return _cmd_start(args)
    if args.cmd == "complete": return _cmd_complete(args)
    return _cmd_slim_final(args) if args.cmd == "slim-final" else _cmd_verify(args)
if __name__ == "__main__":
    sys.exit(main())
