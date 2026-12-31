#!/usr/bin/env python3
"""DevBox fixed-slot C++ smoke build/test for project-b/torch and project-c/repo-c.
Local resolves args/project/base/head/patch/recipe, then opens one SSH session; remote takes per-slot flock,
restores stale state, checks out --detach base, applies patch, builds/tests under timeout, then restores clean
master/origin/master and verifies slot + ~/Workspace top-level unchanged. Exit: 0 pass, 1 compile/test fail,
2 arg/base/patch error, 3 SSH/flock/local timeout, 4 cleanup verify fail; SIGINT/SIGTERM 130/143 after recovery.
--dry-run resolves and prints the plan locally and never opens SSH."""
from __future__ import annotations
import argparse, json, os, pathlib, re, secrets, shlex, signal, subprocess, sys, time
DEFAULT_HOST = "maintainer.0000@<devbox-ip>"
PROJECTS = {"project-b": {"prefix": "//torch/", "repo": "project-b/torch", "root": "project-b", "pkg": "torch"},
            "project-c": {"prefix": "//repo-c/", "repo": "project-c/repo-c", "root": "project-c", "pkg": "repo-c"}}
TARGET_CHARS = re.compile(r"^[A-Za-z0-9_./:@+-]+$"); PKG_SEG = re.compile(r"^[A-Za-z0-9_.+@-]+$")
SHA_LIKE = re.compile(r"^[0-9a-fA-F]{7,40}$"); SHA40 = re.compile(r"^[0-9a-f]{40}$")
REF_CHARS = re.compile(r"^[A-Za-z0-9_./^~@{}+-]+$"); RULE_RE = re.compile(r"(?m)^[ \t]*(cc_library|cc_test|cc_binary)\s*\(")
START = time.monotonic()
class _Fail(Exception):
    def __init__(self, status: str, code: int, message: str):
        super().__init__(message); self.status, self.code, self.message = status, code, message
class _Stop(Exception):
    def __init__(self, signum: int):
        super().__init__(signum); self.signum = signum
def _sig(signum, _frame): raise _Stop(signum)
def _git(repo: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True)
def _git_out(repo: str, *args: str) -> str | None:
    p = _git(repo, *args)
    return p.stdout.decode("utf-8", "replace").strip() if p.returncode == 0 else None
def _parse_target(raw: str) -> dict:
    if not TARGET_CHARS.match(raw) or raw.count(":") != 1 or not raw.startswith("//"):
        raise _Fail("arg_error", 2, f"invalid target (charset //pkg:name): {raw!r}")
    pkg, name = raw[2:].split(":"); segs = pkg.split("/")
    if not pkg or not name or name in (".", "..") or any(not s or s in (".", "..") or not PKG_SEG.match(s) for s in segs) or not PKG_SEG.match(name):
        raise _Fail("arg_error", 2, f"invalid target path/name: {raw!r}")
    return {"target": raw, "pkg": pkg, "name": name}
def _resolve_project(repo: str, requested: str, infos: list[dict]) -> str:
    ok = lambda proj: all(i["target"].startswith(PROJECTS[proj]["prefix"]) for i in infos)
    if requested != "auto":
        if not ok(requested): raise _Fail("arg_error", 2, f"targets must match {PROJECTS[requested]['prefix']} for project {requested}")
        return requested
    url = (_git_out(repo, "remote", "get-url", "origin") or "").rstrip("/"); url = url[:-4] if url.endswith(".git") else url
    detected = "project-b" if re.search(r"(?:^|[:/])org-a/torch$", url) else "project-c" if re.search(r"(?:^|[:/])org-a/repo-c$", url) else None
    if detected:
        if not ok(detected): raise _Fail("arg_error", 2, f"target prefix does not match detected project {detected} ({PROJECTS[detected]['prefix']})")
        return detected
    for proj in ("project-b", "project-c"):
        if ok(proj): return proj
    raise _Fail("arg_error", 2, "cannot resolve project (origin URL and target prefixes do not match project-b/project-c)")
def _resolve_head(repo: str, head: str | None) -> str | None:
    if head is None: return None
    if head.startswith("-") or not REF_CHARS.match(head): raise _Fail("arg_error", 2, f"invalid --head: {head!r}")
    out = _git_out(repo, "rev-parse", "--verify", "--quiet", head + "^{commit}")
    if not out or not SHA40.match(out): raise _Fail("arg_error", 2, f"cannot resolve --head: {head!r}")
    return out
def _resolve_base(repo: str, base_arg: str, head_sha: str | None) -> str:
    target = head_sha or "HEAD"
    if base_arg == "auto":
        out = _git_out(repo, "merge-base", "origin/master", target)
        if not out or not SHA40.match(out): raise _Fail("base_error", 2, "cannot resolve base via git merge-base origin/master HEAD")
        return out
    if base_arg.startswith("-") or not REF_CHARS.match(base_arg): raise _Fail("arg_error", 2, f"invalid --base: {base_arg!r}")
    if SHA_LIKE.match(base_arg): out = _git_out(repo, "rev-parse", "--verify", "--quiet", base_arg + "^{commit}")
    else:
        out = _git_out(repo, "merge-base", base_arg, target)
        if not out or not SHA40.match(out): out = _git_out(repo, "rev-parse", "--verify", "--quiet", base_arg + "^{commit}")
    if not out or not SHA40.match(out): raise _Fail("base_error", 2, f"cannot resolve --base: {base_arg!r}")
    return out
def _build_patch(repo: str, base_sha: str, head_sha: str | None, include_untracked: bool) -> tuple[bytes, list[str]]:
    p = _git(repo, "diff", "--binary", base_sha, *([head_sha] if head_sha else []))
    if p.returncode != 0: raise _Fail("patch_error", 2, "git diff failed: " + p.stderr.decode("utf-8", "replace").strip())
    patch, warnings = p.stdout, []
    u = _git(repo, "ls-files", "--others", "--exclude-standard")
    if u.returncode != 0: raise _Fail("patch_error", 2, "git ls-files --others failed")
    untracked = [x for x in u.stdout.decode("utf-8", "surrogateescape").splitlines() if x]
    if not include_untracked and untracked:
        sus = [f for f in untracked if os.path.basename(f) == "BUILD" or f.endswith((".cc", ".cpp", ".cxx", ".c", ".h", ".hpp", ".hh", ".hxx", ".cu", ".cuh"))]
        if sus:
            shown = ", ".join(sus[:10]) + (f" (+{len(sus) - 10} more)" if len(sus) > 10 else ""); warnings.append(f"untracked source/header/BUILD files not included (use --include-untracked): {shown}")
    if include_untracked:
        for rel in untracked:
            try: data = pathlib.Path(repo, rel).read_bytes()
            except OSError as exc: raise _Fail("patch_error", 2, f"cannot read untracked file {rel}: {exc}")
            if len(data) > 1024 * 1024: raise _Fail("patch_error", 2, f"untracked file exceeds 1MB: {rel}")
            if b"\x00" in data: raise _Fail("patch_error", 2, f"untracked binary file rejected: {rel}")
            try: data.decode("utf-8")
            except UnicodeDecodeError: raise _Fail("patch_error", 2, f"untracked binary/non-UTF-8 file rejected: {rel}")
            d = _git(repo, "diff", "--no-index", "--binary", "--", "/dev/null", rel)
            if d.returncode not in (0, 1): raise _Fail("patch_error", 2, f"git diff --no-index failed for {rel}")
            patch += d.stdout
            if d.stdout and not patch.endswith(b"\n"): patch += b"\n"
    return patch, warnings
def _rule_kind(repo: str, rel: str, name: str) -> str | None:
    try: text = pathlib.Path(repo, rel, "BUILD").read_text(encoding="utf-8", errors="replace")
    except OSError: return None
    for m in RULE_RE.finditer(text):
        i = j = m.end(); depth, quote = 1, ""
        while j < len(text) and depth:
            c = text[j]
            if quote:
                if c == "\\": j += 1
                elif c == quote: quote = ""
            elif c in "\"'": quote = c
            elif c == "#": nl = text.find("\n", j); j = len(text) if nl == -1 else nl; continue
            elif c == "(": depth += 1
            elif c == ")": depth -= 1
            j += 1
        nm = re.search(r"\bname\s*=\s*[\"']([^\"']+)[\"']", text[i:j - 1])
        if nm and nm.group(1) == name: return "library" if m.group(1) == "cc_library" else "exec"
    return None
def _direct_cmd(target: str, update_deps: bool) -> str:
    cmd = ('COMPUTE_PLATFORM=CPU TORCH_ROOT="$HOME/Workspace/project-b/torch" blade build ' + shlex.quote(target)
           + ' --disable-buildcloud --toolchain=x86_64-clang1101 -p=release --cxxflags=" -std=c++17 -march=skylake -O3"'
           ' --filterflags="-lssl -lcrypto -lcrypt -levent -lz -lbz2 -lmsgpack -luuid -Wno-unused-but-set-parameter"'
           ' --enable-bpt --cuflags="-std=c++17 " --abi-compatible-rule=bpt.compatible')
    return cmd + (" --update-deps" if update_deps else "")
def _project_c_cmd(targets: list[str], update_deps: bool) -> str:
    cmd = ("ENABLE_BPT=1 PILOT_ON_CPU=true PILOT_ON_GPU=false TF_VERSION=TF2_5_0 blade build " + " ".join(shlex.quote(t) for t in targets)
           + ' --toolchain=x86_64-clang1101 --cxxflags="-std=c++14 -Wno-error -Wno-c++11-narrowing" --disable-buildcloud')
    return cmd + (" --update-deps" if update_deps else "")
def _make_plan(project: str, infos: list[dict], update_deps: bool, run_test: bool) -> list[dict]:
    steps = []
    for info in infos:
        if run_test and info["kind"] != "exec": raise _Fail("arg_error", 2, f"target {info['target']} is {info['kind']} (no executable); --run-test refused")
        if project == "project-b":
            if info["kind"] == "exec":
                primary = "COMPUTE_PLATFORM=CPU bash blade.sh " + ("" if update_deps else "-d ") + "-c build -t " + shlex.quote(info["target"])
                steps.append({"target": info["target"], "kind": "exec", "cmds": [primary, _direct_cmd(info["target"], update_deps)], "fallback_rc": 214})
            else: steps.append({"target": info["target"], "kind": "library", "cmds": [_direct_cmd(info["target"], update_deps)], "fallback_rc": None})
    if project == "project-c":
        steps.append({"target": ",".join(i["target"] for i in infos), "kind": "project-c", "cmds": [_project_c_cmd([i["target"] for i in infos], update_deps)], "fallback_rc": None})
    return steps
def _run_script(project: str, infos: list[dict], steps: list[dict], run_test: bool) -> str:
    cfg = PROJECTS[project]; out = ["set -u", "export PATH=/opt/tiger/typhoon-blade:$PATH", "PHASE=build",
           'emit() { printf "\\n__DS_PHASE__ ${PHASE}_$1 %s\\n" "$(date +%s%N)"; }', "trap 'emit end' EXIT",
           "trap 'exit 124' TERM", "trap 'exit 130' INT", "emit start"]
    if project == "project-b":
        out.append('cd "$HOME/Workspace/project-b/torch/vendor/org-a_torch/csrc" || exit 2')
        for step in steps:
            if step["fallback_rc"] is not None:
                out += [step["cmds"][0], "rc=$?",
                        f"if [ $rc -eq {step['fallback_rc']} ]; then printf '\\n__DS_STEP__ fallback {step['target']}\\n'; {step['cmds'][1]}; rc=$?; fi",
                        "if [ $rc -ne 0 ]; then exit $rc; fi"]
            else: out += [step["cmds"][0], "rc=$?; if [ $rc -ne 0 ]; then exit $rc; fi"]
    else: out += [f'cd "$HOME/Workspace/{cfg["repo"]}" || exit 2', steps[0]["cmds"][0], "rc=$?; if [ $rc -ne 0 ]; then exit $rc; fi"]
    out += ["emit end", "PHASE=test", "emit start"]
    if run_test:
        for info in infos:
            out.append(f'_d="$HOME/Workspace/{cfg["repo"]}/{info["rel"]}"; _n={shlex.quote(info["name"])}; _e="$_d/$_n"')
            out.append(f'if [ ! -x "$_e" ]; then _e="$HOME/Workspace/{cfg["root"]}/build64_release/{info["pkg"]}/$_n"; fi')
            out += ['if [ ! -x "$_e" ]; then printf "\\n__DS_STEP__ missing_exe $_n\\n"; exit 1; fi',
                    '(cd "$_d" 2>/dev/null || cd /; "$_e")', "rc=$?; if [ $rc -ne 0 ]; then exit $rc; fi"]
    out.append("exit 0")
    return "\n".join(out)
def _remote_script(project: str, tag: str, base_sha: str, timeout: int, lock_timeout: int, run_script: str) -> str:
    cfg = PROJECTS[project]
    return f"""set -u
export PATH=/opt/tiger/typhoon-blade:$PATH
TAG={shlex.quote(tag)}; RUN_TAG="devbox_smoke_{project}_{tag}"
REPO="$HOME/Workspace/{cfg['repo']}"; WS_ROOT="$HOME/Workspace"
LOCK="/tmp/devbox_smoke_{project}.lock"; STATE="/tmp/devbox_smoke_{project}.${{TAG}}.state"; WS_SNAP="/tmp/devbox_smoke_{project}.${{TAG}}.ws"
PATCH="/tmp/devbox_smoke_$$.patch"; RUNLOG="/tmp/devbox_smoke_$$.runlog"; FL=""
BASE_SHA={shlex.quote(base_sha)}; TIMEOUT={int(timeout)}; LOCK_TIMEOUT={int(lock_timeout)}; RUN={shlex.quote(run_script)}
ev() {{ printf '\\n__DS__ event=%s%s\\n' "$1" "${{2:+ $2}}"; }}
cd "$REPO" || {{ ev repo_missing; exit 2; }}
state() {{ printf '%s %s %s %s\\n' "$$" "$PATCH" "$RUNLOG" "$1" > "$STATE"; }}
early() {{ if [ -n "$FL" ]; then kill "$FL" 2>/dev/null; wait "$FL" 2>/dev/null; fi; state aborted 2>/dev/null; exit "$1"; }}
trap 'early 143' TERM; trap 'early 130' INT; trap 'early 129' HUP
state waiting
cat > "$PATCH" || {{ rm -f "$PATCH" "$STATE"; ev patch_read_fail; exit 2; }}
exec 9>"$LOCK"; flock -w "$LOCK_TIMEOUT" 9 & FL=$!
wait "$FL"; LRC=$?; FL=""; trap - INT TERM HUP
if [ $LRC -ne 0 ]; then rm -f "$PATCH" "$STATE"; ev lock_timeout; exit 3; fi
git() {{ command git "$@" 9>&-; }}
bg() {{ setsid "$@" 9>&- & CHILD=$!; wait "$CHILD"; local rc=$?; CHILD=""; return $rc; }}
restore() {{ ( cd "$REPO" && git checkout --force -q master && git reset --hard -q origin/master && git clean -fd -q; for b in $(git for-each-ref --format='%(refname:short)' refs/heads | grep -vx master); do git branch -D "$b" >/dev/null 2>&1 || true; done ) 9>&-; }}
verify() {{
  local ok=1 why=""; cd "$REPO" 2>/dev/null || {{ echo "[cleanup-verify][FAIL] reason=cd"; ev cleanup_fail; return 1; }}
  [ -z "$(git status --short 2>/dev/null)" ] || {{ ok=0; why="$why dirty"; }}; [ "$(git for-each-ref --format='%(refname:short)' refs/heads | tr '\\n' ',' 9>&-)" = "master," ] || {{ ok=0; why="$why branches"; }}
  [ "$(git symbolic-ref --short -q HEAD 2>/dev/null)" = master ] || {{ ok=0; why="$why head_branch"; }}; [ "$(git rev-parse HEAD 2>/dev/null)" = "$(git rev-parse origin/master 2>/dev/null)" ] || {{ ok=0; why="$why head_ne_origin"; }}
  ( ls -1 "$WS_ROOT" 2>/dev/null | LC_ALL=C sort > "${{WS_SNAP}}.now" ) 9>&-; cmp -s "$WS_SNAP" "${{WS_SNAP}}.now" 9>&- || {{ ok=0; why="$why ws_set"; }}; rm -f "${{WS_SNAP}}.now" 9>&-
  if [ $ok -eq 1 ]; then echo "[cleanup-verify][OK]"; ev cleanup_ok; else echo "[cleanup-verify][FAIL] reason=${{why# }}"; ev cleanup_fail; fi
  [ $ok -eq 1 ]
}}
cleanup() {{
  if [ -n "${{CHILD:-}}" ]; then kill -TERM -- "-$CHILD" 2>/dev/null || kill -TERM "$CHILD" 2>/dev/null || true; i=0; while kill -0 "$CHILD" 2>/dev/null && [ $i -lt 50 ]; do sleep 0.1 9>&-; i=$((i+1)); done; kill -KILL -- "-$CHILD" 2>/dev/null || kill -KILL "$CHILD" 2>/dev/null || true; wait "$CHILD" 2>/dev/null || true; CHILD=""; fi
  restore 2>/dev/null; verify; vrc=$?; rm -f "$PATCH" "$RUNLOG" 9>&-; if [ $vrc -eq 0 ]; then rm -f "$STATE" "$WS_SNAP" 9>&-; fi; return $vrc
}}
finish() {{ rc=$?; trap - EXIT; trap '' INT TERM HUP; cleanup; vrc=$?; if [ $vrc -ne 0 ]; then exit 4; fi; exit $rc; }}
trap finish EXIT; trap 'exit 130' INT; trap 'exit 143' TERM; trap 'exit 129' HUP
state held
( ls -1 "$WS_ROOT" | LC_ALL=C sort > "$WS_SNAP" ) 9>&-
stale=""
[ -z "$(git status --porcelain 2>/dev/null)" ] || stale="dirty"
[ "$(git symbolic-ref --short -q HEAD 2>/dev/null)" = master ] || stale="$stale branch"
[ "$(git rev-parse HEAD 2>/dev/null)" = "$(git rev-parse origin/master 2>/dev/null)" ] || stale="$stale head"
[ "$(git for-each-ref --format='%(refname:short)' refs/heads | tr '\\n' ',' 9>&-)" = "master," ] || stale="$stale branches"
if [ -n "$stale" ]; then ev stale_restore "reason=${{stale// /,}}"; restore; fi
if [ "$(git rev-parse HEAD 2>/dev/null)" != "$BASE_SHA" ]; then
  git cat-file -e "${{BASE_SHA}}^{{commit}}" 2>/dev/null || {{ bg git fetch --no-tags origin "$BASE_SHA" >/dev/null 2>&1 || bg git fetch --no-tags origin >/dev/null 2>&1; }}
  git cat-file -e "${{BASE_SHA}}^{{commit}}" 2>/dev/null || {{ ev base_missing "sha=$BASE_SHA"; exit 2; }}; bg git checkout --detach --force -q "$BASE_SHA" || {{ ev base_checkout_fail; exit 2; }}
fi
if [ -s "$PATCH" ]; then bg git apply --whitespace=nowarn --binary "$PATCH" || {{ ev patch_fail; exit 2; }}; fi
ev started
setsid timeout --signal=TERM --kill-after=15 "$TIMEOUT" bash -c "$RUN" >"$RUNLOG" 2>&1 9>&- & CHILD=$!
wait "$CHILD"; RRC=$?; CHILD=""; cat "$RUNLOG" 9>&-
if [ $RRC -eq 124 ] || [ $RRC -eq 137 ]; then ev run_timeout "rc=$RRC"; exit 1; fi
if [ $RRC -ne 0 ]; then ev run_fail "rc=$RRC"; exit 1; fi
ev run_ok; exit 0
"""
def _recover_script(project: str, tag: str) -> str:
    cfg = PROJECTS[project]
    return f"""set -u
REPO="$HOME/Workspace/{cfg['repo']}"; WS_ROOT="$HOME/Workspace"
LOCK="/tmp/devbox_smoke_{project}.lock"; STATE="/tmp/devbox_smoke_{project}.{tag}.state"; WS_SNAP="/tmp/devbox_smoke_{project}.{tag}.ws"
MARK="devbox_smoke_{project}_{tag}"; RPID=""; RPATCH=""; RRUNLOG=""; RPHASE=""; MPS=""
read_state() {{ RPID=""; RPATCH=""; RRUNLOG=""; RPHASE=""; if [ -f "$STATE" ]; then read -r RPID RPATCH RRUNLOG RPHASE < "$STATE" 2>/dev/null || true; fi; case "${{RPID:-}}" in ''|*[!0-9]*) RPID="" ;; esac; }}
scan() {{ MPS=""; for d in /proc/[0-9]*; do p=${{d#/proc/}}; case "$p" in "$$"|"$PPID") continue;; esac; [ -r "$d/cmdline" ] || continue; c=""; while IFS= read -r -d '' x; do c="$c $x"; done < "$d/cmdline" 2>/dev/null || true; case "$c" in *"$MARK"*) MPS="$MPS $p";; esac; done; }}
read_state; scan; for p in $MPS; do kill -TERM "$p" 2>/dev/null || true; done
i=0; while [ $i -lt 150 ]; do [ $((i % 5)) -eq 0 ] && scan; [ -z "$MPS" ] && break; sleep 0.1 9>&-; i=$((i+1)); done
for p in $MPS; do kill -KILL "$p" 2>/dev/null || true; done; sleep 0.2 9>&- || true
read_state; scan
rm_own() {{ [ -z "$RPATCH" ] || rm -f "$RPATCH" 9>&-; [ -z "$RRUNLOG" ] || rm -f "$RRUNLOG" 9>&-; rm -f "$STATE" "$WS_SNAP" "${{WS_SNAP}}.now" 9>&-; }}
if [ -n "$MPS" ]; then echo "[cleanup-verify][FAIL] reason=orphan_pid"; echo "__DS_RECOVER__ cleanup=fail"; exit 4; fi
if [ ! -f "$STATE" ] || [ "$RPHASE" = waiting ] || [ "$RPHASE" = aborted ]; then rm_own; echo "[cleanup-verify][OK] note=phase_${{RPHASE:-none}}"; echo "__DS_RECOVER__ cleanup=ok"; exit 0; fi
exec 9>"$LOCK"
if ! flock -w 20 9; then echo "[cleanup-verify][FAIL] reason=lock_timeout"; echo "__DS_RECOVER__ cleanup=fail"; exit 4; fi
git() {{ command git "$@" 9>&-; }}
cd "$REPO" || {{ echo "[cleanup-verify][FAIL] reason=cd"; echo "__DS_RECOVER__ cleanup=fail"; exit 4; }}
git checkout --force -q master; git reset --hard -q origin/master; git clean -fd -q
for b in $(git for-each-ref --format='%(refname:short)' refs/heads | grep -vx master 9>&-); do git branch -D "$b" >/dev/null 2>&1 || true; done
ok=1; why=""
[ -z "$(git status --short 2>/dev/null)" ] || {{ ok=0; why="$why dirty"; }}; [ "$(git for-each-ref --format='%(refname:short)' refs/heads | tr '\\n' ',' 9>&-)" = "master," ] || {{ ok=0; why="$why branches"; }}
[ "$(git symbolic-ref --short -q HEAD 2>/dev/null)" = master ] || {{ ok=0; why="$why head_branch"; }}; [ "$(git rev-parse HEAD 2>/dev/null)" = "$(git rev-parse origin/master 2>/dev/null)" ] || {{ ok=0; why="$why head_ne_origin"; }}
if [ -f "$WS_SNAP" ]; then ( ls -1 "$WS_ROOT" 2>/dev/null | LC_ALL=C sort > "$WS_SNAP.now" ) 9>&-; cmp -s "$WS_SNAP" "$WS_SNAP.now" 9>&- || {{ ok=0; why="$why ws_set"; }}; rm -f "$WS_SNAP.now" 9>&-; fi
if [ $ok -ne 1 ]; then echo "[cleanup-verify][FAIL] reason=${{why# }}"; echo "__DS_RECOVER__ cleanup=fail"; exit 4; fi
rm_own
echo "[cleanup-verify][OK]"; echo "__DS_RECOVER__ cleanup=ok"
"""
def _ssh_cmd(host: str, script: str) -> list[str]: return ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=15", "-o", "ConnectTimeout=15", host, "bash -c " + shlex.quote(script)]
def _recover(host: str, project: str, tag: str) -> tuple[bool, str]:
    try:
        p = subprocess.run(_ssh_cmd(host, _recover_script(project, tag)), input=b"", stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
        out = p.stdout.decode("utf-8", "replace")
        return p.returncode == 0 and "[cleanup-verify][OK]" in out, out
    except Exception as exc: return False, str(exc)
def _phases(out: str) -> dict:
    res: dict = {"build_sec": None, "test_sec": None, "test_start": False, "test_lines": []}
    stamps: dict = {}; lines = out.splitlines(); rx = re.compile(r"__DS_PHASE__ (build|test)_(start|end) (\d+)"); test_idx = None
    for idx, line in enumerate(lines):
        m = rx.search(line)
        if m:
            stamps[m.group(1, 2)] = int(m.group(3))
            if m.group(1, 2) == ("test", "start"): res["test_start"], test_idx = True, idx
    for ph in ("build", "test"):
        a, b = stamps.get((ph, "start")), stamps.get((ph, "end"))
        if a is not None and b is not None and b >= a: res[ph + "_sec"] = (b - a) / 1e9
    if res["test_sec"] is None and res["build_sec"] is not None: res["test_sec"] = 0.0
    if test_idx is not None:
        for line in lines[test_idx + 1:]:
            if rx.search(line): break
            if line and not line.startswith("__DS") and not line.startswith("[cleanup-verify]"): res["test_lines"].append(line)
    return res
def _error_excerpt(out: str) -> list[str]:
    lines = [l for l in out.splitlines() if not l.startswith("__DS") and not l.startswith("[cleanup-verify]")]
    for i, line in enumerate(lines):
        if re.search(r"(?:^|\s)(?:fatal )?error:", line, re.I) or "Blade(error)" in line: return lines[max(0, i - 2):max(0, i - 2) + 35]
    return lines[-35:]
def _summary(res: dict) -> str:
    fmt = lambda v: "na" if v is None else f"{v:.2f}"
    clean = lambda x: "".join(c if 32 <= ord(c) < 127 and c != " " else "?" for c in str(x))
    tlist = [clean(x) for x in (res.get("targets") or [])]
    base, head = clean((res.get("base_sha") or "na")[:12]), clean((res.get("head_sha") or "worktree")[:12])
    tmpl = (f"status={res['status']} project={res.get('project') or 'na'} targets={{t}} base={base} head={head} "
            f"build_sec={fmt(res.get('build_sec'))} test_sec={fmt(res.get('test_sec'))} total_sec={res['total_sec']:.2f} "
            f"remote_clean={res.get('remote_clean') or 'na'} exit={res['exit']}")
    t = ",".join(tlist)
    if len(tmpl.replace("{t}", t).encode()) > 398:
        budget = max(8, 398 - len(tmpl.replace("{t}", "").encode())); suffix = f"...(+{len(tlist)})"
        t = t[:max(1, budget - len(suffix))] + suffix
        while len(tmpl.replace("{t}", t).encode()) > 398 and len(t) > 1: t = t[:-1]
    return tmpl.replace("{t}", t)
def _telemetry(status: str, project: str | None, targets: list, duration: float, code: int) -> None:
    try:
        if os.environ.get("ORCA_TELEMETRY_DISABLE") == "1": return
        p = os.environ.get("OPS_TELEMETRY_PATH")
        if not p:
            if any(os.environ.get(k) for k in ("PYTEST_CURRENT_TEST", "UNITTEST", "ORCA_TEST_MODE")) or "pytest" in sys.modules or "unittest" in sys.modules: return
            p = os.path.expanduser("~/.orca/state/ops_telemetry.jsonl")
        ts = time.strftime("%Y-%m-%dT%H:%M:%S%z"); rec = {"ts": ts[:-2] + ":" + ts[-2:], "component": "devbox_smoke", "action": "smoke", "status": status, "project": project, "targets": list(targets), "duration_sec": round(duration, 2), "exit": int(code)}
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        f = open(p, "a", encoding="utf-8"); f.write(json.dumps(rec, ensure_ascii=False) + "\n"); f.close()
    except Exception: pass
def _emit(res: dict, as_json: bool, human_lines: list[str] | None = None, excerpt: list[str] | None = None) -> int:
    res["total_sec"] = round(time.monotonic() - START, 2)
    if as_json and excerpt: res["error_excerpt"] = excerpt[:35]
    res["summary"] = _summary(res)
    for w in res.get("warnings") or []: print(f"[devbox-smoke][WARN] {w}", file=sys.stderr)
    _telemetry(res["status"], res.get("project"), res.get("targets") or [], res["total_sec"], res["exit"])
    if as_json:
        print(json.dumps(res, ensure_ascii=False, separators=(",", ":")))
        return res["exit"]
    for line in (excerpt or [])[:35]: print(line)
    for line in human_lines or []: print(line)
    print(res["summary"])
    return res["exit"]
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="DevBox fixed-slot C++ smoke build/test")
    ap.add_argument("--repo-dir", default="."); ap.add_argument("--project", choices=["auto", "project-b", "project-c"], default="auto")
    ap.add_argument("--target", action="append", default=[]); ap.add_argument("--run-test", action="store_true")
    ap.add_argument("--base", default="auto"); ap.add_argument("--head", default=None); ap.add_argument("--include-untracked", action="store_true")
    ap.add_argument("--update-deps", action="store_true"); ap.add_argument("--timeout", type=int, default=180); ap.add_argument("--lock-timeout", type=int, default=120)
    ap.add_argument("--host", default=os.environ.get("DEVBOX_SSH_HOST") or DEFAULT_HOST); ap.add_argument("--json", action="store_true"); ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    raw_targets = [x.strip() for item in args.target for x in item.split(",")]
    res: dict = {"status": "arg_error", "project": None if args.project == "auto" else args.project, "targets": raw_targets or args.target,
                 "base_sha": None, "head_sha": None, "patch_bytes": 0, "build_sec": None, "test_sec": None, "total_sec": 0.0, "remote_clean": "na", "exit": 2, "warnings": []}
    warnings = res["warnings"]
    def fail(status: str, code: int, lines: list[str], excerpt: list[str] | None = None, clean: str | None = None) -> int:
        res["status"], res["exit"] = status, code; res["remote_clean"] = clean if clean is not None else res["remote_clean"]; res["error"] = lines[0] if code and lines else None
        return _emit(res, args.json, lines, excerpt)
    try:
        if not raw_targets or any(not x for x in raw_targets): raise _Fail("arg_error", 2, "--target is required (repeatable and/or comma-separated)")
        if args.timeout <= 0 or args.lock_timeout < 0: raise _Fail("arg_error", 2, "--timeout must be >0 and --lock-timeout >=0")
        if not args.host or args.host.startswith("-") or re.search(r"\s", args.host): raise _Fail("arg_error", 2, f"invalid --host: {args.host!r}")
        repo_dir = os.path.abspath(os.path.expanduser(args.repo_dir))
        if not os.path.isdir(repo_dir): raise _Fail("arg_error", 2, f"repo dir not found: {repo_dir}")
        repo = _git_out(repo_dir, "rev-parse", "--show-toplevel")
        if not repo: raise _Fail("arg_error", 2, f"not a git work tree: {repo_dir}")
        infos = [_parse_target(t) for t in raw_targets]
        project = _resolve_project(repo, args.project, infos); res["project"] = project; cfg = PROJECTS[project]
        for info in infos:
            rel = info["rel"] = info["pkg"][len(cfg["pkg"]) + 1:]
            info["kind"] = _rule_kind(repo, rel, info["name"]) or ("exec" if info["name"].endswith(".bin") else "library")
        head_sha = _resolve_head(repo, args.head); base_sha = _resolve_base(repo, args.base, head_sha)
        patch, warn = _build_patch(repo, base_sha, head_sha, args.include_untracked); warnings.extend(warn)
        steps = _make_plan(project, infos, args.update_deps, args.run_test)
        res.update({"targets": raw_targets, "base_sha": base_sha, "head_sha": head_sha, "patch_bytes": len(patch)})
        run_sh = _run_script(project, infos, steps, args.run_test)
        if args.dry_run:
            lines = [f"[devbox-smoke] DRY-RUN (no SSH) project={project} repo_dir={repo} host={args.host}",
                     f"base_sha={base_sha} head_sha={head_sha or 'worktree'} patch_bytes={len(patch)} update_deps={args.update_deps} run_test={args.run_test} timeout={args.timeout} lock_timeout={args.lock_timeout}",
                     f"lock=/tmp/devbox_smoke_{project}.lock patch=/tmp/devbox_smoke_$$.patch"]
            for info in infos: lines.append(f"target={info['target']} kind={info['kind']}")
            for step in steps:
                for idx, cmd in enumerate(step["cmds"]): lines.append(f"cmd[{idx + 1}]={cmd}" + ("  # fallback only if rc=214" if idx == 1 else ""))
            res.update(status="dry_run", exit=0, plan={"repo_dir": repo, "host": args.host, "update_deps": args.update_deps, "run_test": args.run_test, "steps": steps})
            return _emit(res, args.json, lines + ["--- run script ---"] + run_sh.splitlines())
        tag = secrets.token_hex(4); script = _remote_script(project, tag, base_sha, args.timeout, args.lock_timeout, run_sh)
        old_term, old_int = signal.signal(signal.SIGTERM, _sig), signal.signal(signal.SIGINT, _sig)
        stop_sig: int | None = None; timed_out = False; cp = None
        try: cp = subprocess.run(_ssh_cmd(args.host, script), input=patch, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=args.timeout + args.lock_timeout + 30)
        except _Stop as exc: stop_sig = exc.signum
        except subprocess.TimeoutExpired: timed_out = True
        finally: signal.signal(signal.SIGTERM, old_term); signal.signal(signal.SIGINT, old_int)
        if timed_out or stop_sig is not None:
            ok, recout = _recover(args.host, project, tag); res["remote_clean"] = "ok" if ok else "fail"
            label = "local total timeout" if timed_out else f"signal {stop_sig}"
            lines = [f"[devbox-smoke] {label}; remote recovery: {'ok' if ok else 'FAIL'}"] + ([] if ok else recout.splitlines()[-10:])
            if ok: return fail("timeout" if timed_out else "interrupted", 3 if timed_out else 128 + stop_sig, lines)
            return fail("cleanup_fail", 4, lines)
        out = cp.stdout.decode("utf-8", "replace"); rc = cp.returncode; phases = _phases(out)
        res["build_sec"], res["test_sec"] = phases["build_sec"], phases["test_sec"]
        ev = {e[0]: e[1].strip() for e in re.findall(r"^__DS__ event=(\S+)(.*)$", out, re.M)}
        cleanup_ok = ("cleanup_ok" in ev) or ("[cleanup-verify][OK]" in out); clean = "ok" if cleanup_ok else "na"
        if rc == 4 or "cleanup_fail" in ev or "[cleanup-verify][FAIL]" in out:
            return fail("cleanup_fail", 4, ["[devbox-smoke] remote cleanup verification FAILED; inspect slot manually"], _error_excerpt(out), "fail")
        if "lock_timeout" in ev: return fail("lock_timeout", 3, [f"[devbox-smoke] lock wait exceeded {args.lock_timeout}s on /tmp/devbox_smoke_{project}.lock"], clean="na")
        if "stale_restore" in ev: warnings.append("stale dirty slot state restored to clean master/origin/master: " + ev["stale_restore"])
        if "base_missing" in ev or "base_checkout_fail" in ev: return fail("base_error", 2, [f"[devbox-smoke] base {base_sha} unavailable on remote (missing after fetch or checkout failed; unpushed local ancestor?); pass --base with a remote ancestor ref/SHA"], clean=clean)
        if "patch_fail" in ev or "patch_read_fail" in ev: return fail("patch_error", 2, ["[devbox-smoke] git apply failed on remote"], _error_excerpt(out)[-20:], clean)
        if "repo_missing" in ev: return fail("base_error", 2, ["[devbox-smoke] remote fixed-slot repo missing"], clean="na")
        if rc == 0 and "run_ok" in ev and cleanup_ok: return fail("ok", 0, phases["test_lines"][-25:] if args.run_test else [], clean="ok")
        if rc == 1 and cleanup_ok and "run_timeout" in ev: return fail("timeout", 1, [f"[devbox-smoke] remote {'test' if phases['test_start'] else 'build'} timed out after {args.timeout}s"], _error_excerpt(out), "ok")
        if rc == 1 and cleanup_ok and "run_fail" in ev: return fail("test_fail" if phases["test_start"] else "compile_fail", 1, [], _error_excerpt(out), "ok")
        if rc == 255 or not cleanup_ok:
            return fail("ssh_error", 3, [f"[devbox-smoke] SSH failed or remote script produced no cleanup/run markers (rc={rc})"], _error_excerpt(out)[-20:], "na")
        return fail("remote_error", 3, [f"[devbox-smoke] unexpected remote result rc={rc}"], _error_excerpt(out)[-20:], "ok")
    except _Fail as exc: return fail(exc.status, exc.code, [f"[devbox-smoke] {exc.message}"])
    except KeyboardInterrupt: return fail("interrupted", 130, ["[devbox-smoke] interrupted"])
if __name__ == "__main__": sys.exit(main())
