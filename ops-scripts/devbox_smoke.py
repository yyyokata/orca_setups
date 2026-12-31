#!/usr/bin/env python3
"""DevBox fixed-slot C++ smoke build/test for project-b/torch and project-c/repo-c.
Local resolves args/project/base/head/patch/recipe, then opens one SSH session; remote takes per-slot flock,
restores stale state, checks out --detach base, applies patch, builds/tests under timeout, then restores clean
master/origin/master and verifies slot + ~/Workspace top-level unchanged. Exit: 0 pass, 1 compile/test fail,
2 arg/base/patch error, 3 SSH/flock/local timeout, 4 cleanup verify fail; SIGINT/SIGTERM 130/143 after recovery.
--dry-run resolves and prints the plan locally and never opens SSH."""
from __future__ import annotations
import argparse, base64, hashlib, io, json, os, pathlib, re, secrets, shlex, signal, subprocess, sys, tarfile, tempfile, time
_SCRIPT_DIR = str(pathlib.Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path: sys.path.insert(0, _SCRIPT_DIR)
from common.fsutil import atomic_write_bytes as _atomic_write_bytes, path_within as _path_within
DEFAULT_HOST = "maintainer.0000@<devbox-ip>"
PROJECTS = {"project-b": {"prefix": "//torch/", "repo": "project-b/torch", "root": "project-b", "pkg": "torch"},
            "project-c": {"prefix": "//repo-c/", "repo": "project-c/repo-c", "root": "project-c", "pkg": "repo-c"}}
TARGET_CHARS = re.compile(r"^[A-Za-z0-9_./:@+-]+$"); PKG_SEG = re.compile(r"^[A-Za-z0-9_.+@-]+$")
SHA_LIKE = re.compile(r"^[0-9a-fA-F]{7,40}$"); SHA40 = re.compile(r"^[0-9a-f]{40}$")
REF_CHARS = re.compile(r"^[A-Za-z0-9_./^~@{}+-]+$"); RULE_RE = re.compile(r"(?m)^[ \t]*(cc_library|cc_test|cc_binary)\s*\(")
TAG_CHARS = re.compile(r"^[A-Za-z0-9_-]{1,32}$"); CPP_PATCH_EXTS = {".c", ".cc", ".cpp", ".cxx", ".h", ".hpp", ".hh", ".hxx", ".cu", ".cuh"}
CPP_SOURCE_EXTS = {".c", ".cc", ".cpp", ".cxx", ".cu"}; CPP_CARD_MAX_BYTES = 256 * 1024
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
def _check_tag(tag: str) -> str:
    if not isinstance(tag, str) or not TAG_CHARS.match(tag): raise _Fail("arg_error", 2, f"invalid internal tag: {tag!r}")
    return tag
def _valid_cpp_skill(path) -> bool: return bool(path) and (pathlib.Path(path) / "scripts/diff/collect_evidence.py").is_file()
def _resolve_cpp_skill(explicit: str | None) -> pathlib.Path:
    env, here, raw, home = os.environ.get("CPP_STATIC_REVIEW_ROOT"), pathlib.Path(__file__).resolve().parent, pathlib.Path(__file__).absolute().parent, pathlib.Path.home()
    if explicit is not None and not str(explicit).strip(): raise _Fail("arg_error", 2, "--cpp-static-skill must not be empty")
    for value, label in ((explicit, "--cpp-static-skill"), (env, "CPP_STATIC_REVIEW_ROOT")):
        if value:
            p = pathlib.Path(os.path.expanduser(value))
            if not _valid_cpp_skill(p): raise _Fail("arg_error", 2, f"invalid {label} (missing scripts/diff/collect_evidence.py): {value}")
            return p.resolve()
    cands = [here/"cpp-static-review", here/"skills/cpp-static-review", here.parent/"skills/shared-skills/cpp-static-review", raw/"cpp-static-review", raw/"skills/cpp-static-review", raw.parent/"skills/shared-skills/cpp-static-review", home/"Workspace/skills/shared-skills/cpp-static-review", home/".agents/skills/cpp-static-review", home/".claude/skills/cpp-static-review"]
    for cand in cands:
        if _valid_cpp_skill(cand): return cand.resolve()
    raise _Fail("arg_error", 2, "cpp-static-review skill not found (need scripts/diff/collect_evidence.py); pass --cpp-static-skill or CPP_STATIC_REVIEW_ROOT")
def _cpp_static_tar(patch: bytes, skill: pathlib.Path) -> bytes:
    buf = io.BytesIO()
    def add(tf, name, data): info = tarfile.TarInfo(name); info.size = len(data); info.mtime = 0; info.mode = 0o644; tf.addfile(info, io.BytesIO(data))
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        add(tf, "patch.diff", patch)
        for path in sorted((skill / "scripts").rglob("*.py")):
            if "__pycache__" not in path.parts: add(tf, "skill/" + path.relative_to(skill).as_posix(), path.read_bytes())
    return buf.getvalue()
def _cpp_change_reason(patch: bytes) -> str | None:
    if not patch.strip(): return "empty_patch"
    paths: list[str] = []
    for line in patch.decode("utf-8", "replace").splitlines():
        if line.startswith("diff --git "):
            try: parts = shlex.split(line[11:])
            except ValueError: parts = line[11:].split()
            paths += [x[2:] if x.startswith(("a/", "b/")) else x for x in parts[:2]]
        elif line.startswith(("--- a/", "+++ b/")): paths.append(line[6:].split("\t", 1)[0])
    return None if any(pathlib.Path(p).suffix.lower() in CPP_PATCH_EXTS for p in paths) else "no_cpp_changes"
def _csr_marker_payload(out: str, kind: str, tag: str) -> bytes | None:
    lines = out.splitlines(); begin, end = f"__DS_CSR_{kind}_{tag}_BEGIN__", f"__DS_CSR_{kind}_{tag}_END__"
    try: i = lines.index(begin); j = lines.index(end, i + 1)
    except ValueError: return None
    try: return base64.b64decode("".join(x.strip() for x in lines[i + 1:j]))
    except Exception: return None
def _strip_csr_lines(text: str) -> str:
    kept: list[str] = []; skipping = False
    for line in text.splitlines(keepends=True):
        if line.strip().startswith("__DS_CSR_"): skipping = not line.strip().endswith("_END__")
        elif not skipping: kept.append(line)
    return "".join(kept)
def _write_static_files(out_dir: str, status: dict, card_bytes: bytes | None) -> tuple[str, str | None]:
    os.makedirs(out_dir, exist_ok=True); card_path, status_path = os.path.join(out_dir, "cpp-fact-card.md"), os.path.join(out_dir, "cpp-static-status.json")
    if card_bytes is not None: _atomic_write_bytes(card_path, card_bytes); status["fact_card_path"] = card_path
    else:
        status["fact_card_path"] = None
        try: pathlib.Path(card_path).unlink(missing_ok=True)
        except OSError: pass
    _atomic_write_bytes(status_path, json.dumps(status, ensure_ascii=False, indent=2).encode("utf-8"))
    return status_path, status["fact_card_path"]
def _static_status(res: dict, patch: bytes, project: str) -> dict:
    return {"engine": "cpp-static-review", "status": "error", "exit_code": 1, "local_base_sha": res.get("base_sha"), "local_head_sha": res.get("head_sha"), "remote_base_sha": None, "remote_head_sha": None,
            "patch_sha256": hashlib.sha256(patch or b"").hexdigest(), "incomplete_reasons": [], "coverage": {}, "lsp_status": "unavailable", "duplicates_status": "unknown", "dead_code_counts": {}, "fact_card_path": None, "elapsed_sec": 0.0, "project": project, "targets": list(res.get("targets") or []), "reason": None}
def _finish_static(ctx: dict | None, reason: str) -> None:
    if not ctx or ctx.get("done"): return
    st = _static_status(ctx["res"], ctx["patch"], ctx["project"]); st.update(status="skipped", exit_code=0, reason=reason, incomplete_reasons=[reason], lsp_status="skipped")
    status_path, _ = _write_static_files(ctx["out"], st, None); ctx["res"]["cpp_static"] = {"status": "skipped", "exit_code": 0, "fact_card_path": None, "status_path": status_path}; ctx["done"] = True
def _process_static_success(ctx: dict, raw_out: str, elapsed: float) -> None:
    res = ctx["res"]; st = _static_status(res, ctx["patch"], ctx["project"]); meta_bytes = _csr_marker_payload(raw_out, "META", ctx["tag"]); card_bytes = _csr_marker_payload(raw_out, "CARD", ctx["tag"]); meta = None; err = None
    if meta_bytes is not None:
        try: meta = json.loads(meta_bytes.decode("utf-8"))
        except Exception: meta = None
    if not isinstance(meta, dict): meta = None; err = "static_meta_invalid" if meta_bytes is not None else "static_meta_missing"
    if meta is None:
        err = err or "static_meta_invalid"; st.update(status="error", exit_code=1, reason=err, incomplete_reasons=[err], elapsed_sec=round(elapsed, 3))
    else:
        name = meta.get("status") if meta.get("status") in ("complete", "partial", "rejected", "skipped", "error") else "error"
        ec = meta.get("exit_code"); ec = ec if isinstance(ec, int) else {"complete": 0, "partial": 1, "rejected": 2, "skipped": 0, "error": 1}.get(name, 1)
        inc = [str(x) for x in meta.get("incomplete_reasons")] if isinstance(meta.get("incomplete_reasons"), list) else []
        st.update(status=name, exit_code=int(ec), reason=meta.get("reason"), incomplete_reasons=inc, coverage=meta.get("coverage") if isinstance(meta.get("coverage"), dict) else {}, lsp_status=meta.get("lsp_status") if isinstance(meta.get("lsp_status"), str) else "unavailable", duplicates_status=meta.get("duplicates_status") if isinstance(meta.get("duplicates_status"), str) else "unknown", dead_code_counts=meta.get("dead_code_counts") if isinstance(meta.get("dead_code_counts"), dict) else {}, remote_base_sha=meta.get("remote_base_sha") or ctx.get("base_sha"), remote_head_sha=meta.get("remote_head_sha"), elapsed_sec=float(meta.get("elapsed_sec") if isinstance(meta.get("elapsed_sec"), (int, float)) else round(elapsed, 3)))
    card = None
    if card_bytes and isinstance(meta, dict) and st["status"] in ("complete", "partial") and meta.get("cli2_exit") in (0, 1):
        try: card_bytes.decode("utf-8"); card = card_bytes[:CPP_CARD_MAX_BYTES] if card_bytes.strip() else None
        except UnicodeDecodeError: pass
    truncated = bool(meta and meta.get("card_truncated")) or bool(card and len(card_bytes or b"") > CPP_CARD_MAX_BYTES)
    if truncated and "fact_card_truncated" not in st["incomplete_reasons"]: st["incomplete_reasons"].append("fact_card_truncated")
    if truncated and st["status"] == "complete": st["status"], st["exit_code"] = "partial", 1
    status_path, fact_path = _write_static_files(ctx["out"], st, card)
    res["cpp_static"] = {"status": st["status"], "exit_code": st["exit_code"], "fact_card_path": fact_path, "status_path": status_path}; ctx["done"] = True; ctx["result"] = st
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
def _run_script(project: str, infos: list[dict], steps: list[dict], run_test: bool, snapshot_cdb: bool = False) -> str:
    cfg = PROJECTS[project]; out = ["set -u", "export PATH=/opt/tiger/typhoon-blade:$PATH", "PHASE=build",
           'emit() { printf "\\n__DS_PHASE__ ${PHASE}_$1 %s\\n" "$(date +%s%N)"; }', "trap 'emit end' EXIT",
           "trap 'exit 124' TERM", "trap 'exit 130' INT", "emit start"]
    if snapshot_cdb: out.append("CDB_IDX=0"); root = cfg.get("root") or str(cfg.get("repo", "")).split("/", 1)[0]; snap = f'if [ -f "$HOME/Workspace/{root}/build64_release/compile_commands.json" ]; then cp "$HOME/Workspace/{root}/build64_release/compile_commands.json" "$CSR_TMP/cdb_part_${{CDB_IDX}}.json"; fi; CDB_IDX=$((CDB_IDX+1))'
    if project == "project-b":
        out.append('cd "$HOME/Workspace/project-b/torch/vendor/org-a_torch/csrc" || exit 2')
        for step in steps:
            if step["fallback_rc"] is not None:
                out += [step["cmds"][0], "rc=$?",
                        f"if [ $rc -eq {step['fallback_rc']} ]; then printf '\\n__DS_STEP__ fallback {step['target']}\\n'; {step['cmds'][1]}; rc=$?; fi",
                        "if [ $rc -ne 0 ]; then exit $rc; fi"] + ([snap] if snapshot_cdb else [])
            else: out += [step["cmds"][0], "rc=$?; if [ $rc -ne 0 ]; then exit $rc; fi"] + ([snap] if snapshot_cdb else [])
    else: out += [f'cd "$HOME/Workspace/{cfg["repo"]}" || exit 2', steps[0]["cmds"][0], "rc=$?; if [ $rc -ne 0 ]; then exit $rc; fi"] + ([snap] if snapshot_cdb else [])
    out += ["emit end", "PHASE=test", "emit start"]
    if run_test:
        for info in infos:
            out.append(f'_d="$HOME/Workspace/{cfg["repo"]}/{info["rel"]}"; _n={shlex.quote(info["name"])}; _e="$_d/$_n"')
            out.append(f'if [ ! -x "$_e" ]; then _e="$HOME/Workspace/{cfg["root"]}/build64_release/{info["pkg"]}/$_n"; fi')
            out += ['if [ ! -x "$_e" ]; then printf "\\n__DS_STEP__ missing_exe $_n\\n"; exit 1; fi',
                    '(cd "$_d" 2>/dev/null || cd /; "$_e")', "rc=$?; if [ $rc -ne 0 ]; then exit $rc; fi"]
    out.append("exit 0")
    return "\n".join(out)
_CPP_STATIC_TEMPLATE = r'''set -u
TAG=@@TAG@@; REPO=@@REPO@@; BASE_SHA=@@BASE_SHA@@; DEADLINE=@@DEADLINE@@; PY_PREF=@@PY_PREF@@; CLANGD_PREF=@@CLANGD_PREF@@
: "${CSR_TMP:?CSR_TMP missing}"; STATIC_START=$(date +%s%N 2>/dev/null || echo 0); PY=""
for p in "$PY_PREF" "$HOME/miniconda3/bin/python3" /usr/local/bin/python3.8; do
  if [ -x "$p" ]; then PY="$p"; break; elif [ -n "$p" ] && [ "${p#*/}" = "$p" ]; then PY=$(command -v "$p" 2>/dev/null || true); [ -n "$PY" ] && break; fi
done
[ -n "$PY" ] || PY=$(command -v python3 2>/dev/null || true)
if [ -z "$PY" ]; then
  payload="{\"status\":\"error\",\"exit_code\":1,\"reason\":\"python_not_found\",\"incomplete_reasons\":[\"python_not_found\"],\"remote_base_sha\":\"$BASE_SHA\",\"remote_head_sha\":null,\"coverage\":{},\"lsp_status\":\"unavailable\",\"duplicates_status\":\"unknown\",\"dead_code_counts\":{},\"cli1_exit\":null,\"cli2_exit\":null}"
  printf '__DS_CSR_META_%s_BEGIN__\n' "$TAG"; printf '%s' "$payload" | base64; printf '\n__DS_CSR_META_%s_END__\n' "$TAG"; exit 0
fi
"$PY" -I - "$CSR_TMP" "$REPO" "$BASE_SHA" "$DEADLINE" "$CLANGD_PREF" "$TAG" "$STATIC_START" <<'PYEOF'
import base64, glob, json, os, re, shutil, subprocess, sys, time
csr, repo_raw, base, deadline, clangd_pref, tag, start = sys.argv[1:8]; PY = sys.executable; start_ns = int(start) if start.isdigit() else 0
def read_json(path):
    try: return json.load(open(path, encoding="utf-8"))
    except Exception: return None
def dget(x, *ks):
    for k in ks: x = x.get(k) if isinstance(x, dict) else None
    return x
def emit_marker(kind, data): sys.stdout.write("__DS_CSR_%s_%s_BEGIN__\n%s__DS_CSR_%s_%s_END__\n" % (kind, tag, base64.encodebytes(data).decode("ascii"), kind, tag))
def find_clangd():
    if clangd_pref and os.path.isfile(clangd_pref) and os.access(clangd_pref, os.X_OK): return clangd_pref
    q = shutil.which(clangd_pref) if clangd_pref and "/" not in clangd_pref else None
    q = q or shutil.which("clangd") or next((p for p in ("/usr/lib/llvm-18/bin/clangd", "/usr/bin/clangd-18") if os.access(p, os.X_OK)), None)
    return q or next((p for p in sorted(glob.glob("/usr/lib/llvm-*/bin/clangd"), key=lambda p: [int(x) for x in re.findall(r"\d+", p)], reverse=True) if os.access(p, os.X_OK)), None)
def finish(force=None, rc1=None, rc2=None, head=None):
    ev, fd = os.path.join(csr, "evidence"), os.path.join(csr, "fact"); rj = lambda n, d=ev: read_json(os.path.join(d, n))
    collection, fact = rj("collection-result.json"), rj("fact-card.json", fd)
    raw_cov, raw_lsp, raw_dead, raw_dup = rj("raw/coverage.json"), rj("raw/lsp-summary.json"), rj("raw/dead-code.json"), rj("raw/duplicates.json")
    cov = dget(fact, "coverage"); cov = cov if isinstance(cov, dict) else (raw_cov if isinstance(raw_cov, dict) else {})
    lo = dget(fact, "lsp"); lo = lo if isinstance(lo, dict) else (raw_lsp if isinstance(raw_lsp, dict) else {}); lsp = lo.get("status") if isinstance(lo.get("status"), str) else "unavailable"
    du = dget(fact, "limited_rules", "duplicates"); du = du if isinstance(du, dict) else (raw_dup if isinstance(raw_dup, dict) else {}); dup = du.get("status") if isinstance(du.get("status"), str) else "unknown"
    de = dget(fact, "unused_and_check_candidates", "buckets"); de = de if isinstance(de, dict) else dget(raw_dead, "buckets")
    dead = {str(k): len(v) if isinstance(v, list) else v for k, v in (de if isinstance(de, dict) else {}).items() if isinstance(v, (list, int))}; inc, reason = [], None
    if force: status, exit_code, reason, inc = "error", 1, force, [force]
    elif rc1 not in (0, 1) or rc2 not in (0, 1):
        key, rc = ("cli1", rc1) if rc1 not in (0, 1) else ("cli2", rc2)
        if rc is None: reason = "%s_not_run" % key; status, exit_code, inc = "error", 1, reason, [reason]
        elif rc == 2: status, exit_code = "rejected", 2
        else: reason = "%s_exit_%s" % (key, rc); status, exit_code, inc = "error", 1, [reason]
    else:
        br = dget(collection, "incomplete_reasons"); br = br if isinstance(br, list) and br else (dget(fact, "incomplete_reasons") if isinstance(dget(fact, "incomplete_reasons"), list) else [])
        inc = [str(x) for x in br]; cs, fs = dget(collection, "status"), dget(fact, "status")
        ok = rc1 == 0 and rc2 == 0 and cs in (None, "complete") and fs in (None, "complete") and not inc
        status, exit_code = ("complete", 0) if ok else ("partial", 1)
        if not ok and not inc: inc = ["incomplete"]
    if status in ("rejected", "error") and not inc:
        err = rj("error.json") or rj("error.json", fd)
        if isinstance(err, dict): reason = err.get("code") or status; inc = [str(reason)] + ([str(err["message"])] if err.get("message") else [])
        else: inc = [status]
    card, truncated = None, False; cp = os.path.join(fd, "fact-card.md")
    if rc2 in (0, 1) and os.path.isfile(cp):
        try: raw = open(cp, "rb").read(); truncated = len(raw) > 262144; card = raw[:262144] if truncated else raw
        except Exception: card = None
    if truncated and "fact_card_truncated" not in inc: inc.append("fact_card_truncated")
    if truncated and status == "complete": status, exit_code = "partial", 1
    elapsed = round(max(0.0, (time.time_ns() - start_ns) / 1e9), 3) if start_ns > 0 else 0.0
    meta = {"status": status, "exit_code": exit_code, "reason": reason, "incomplete_reasons": inc, "coverage": cov, "lsp_status": lsp, "duplicates_status": dup, "dead_code_counts": dead, "collection_status": dget(collection, "status"), "fact_card_status": dget(fact, "status"), "cli1_exit": rc1, "cli2_exit": rc2, "remote_base_sha": base, "remote_head_sha": head, "elapsed_sec": elapsed, "card_truncated": truncated}
    emit_marker("META", json.dumps(meta, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    if card is not None: emit_marker("CARD", card)
clangd = find_clangd()
if not clangd: finish(force="clangd_not_found"); raise SystemExit
if not os.path.isdir(repo_raw): finish(force="repo_missing"); raise SystemExit
try: os.chdir(repo_raw); repo = os.path.realpath(repo_raw)
except OSError: finish(force="repo_realpath_fail"); raise SystemExit
env = dict(os.environ, GIT_AUTHOR_NAME="devbox-smoke", GIT_AUTHOR_EMAIL="devbox-smoke@invalid", GIT_COMMITTER_NAME="devbox-smoke", GIT_COMMITTER_EMAIL="devbox-smoke@invalid"); head = None
try:
    with open(os.path.join(csr, "static.log"), "a") as log:
        ok = all(subprocess.run(c, cwd=repo, env=env, stdout=log, stderr=log).returncode == 0 for c in (["git", "checkout", "--detach", "-q", "HEAD"], ["git", "add", "-A"], ["git", "commit", "--no-verify", "-q", "-m", "devbox-smoke-tmp"]))
        if ok: head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, env=env, capture_output=True, text=True).stdout.strip() or None
except Exception: head = None
if not head: finish(force="csr_head_commit_fail"); raise SystemExit
try:
    merged, seen, exts = [], set(), {".c", ".cc", ".cpp", ".cxx", ".cu"}
    for part in sorted(glob.glob(os.path.join(csr, "cdb_part_*.json"))):
        data = read_json(part); entries = (data.get("compile_commands") or data.get("entries") or []) if isinstance(data, dict) else data
        for e in entries if isinstance(entries, list) else []:
            if not isinstance(e, dict) or not isinstance(e.get("file"), str) or not e.get("file"): continue
            d = e.get("directory") if isinstance(e.get("directory"), str) and e.get("directory") else repo
            fp = os.path.realpath(os.path.normpath(e["file"] if os.path.isabs(e["file"]) else os.path.join(d, e["file"]))); rel = os.path.relpath(fp, repo)
            if os.path.splitext(fp)[1].lower() not in exts or fp in seen or rel == os.pardir or rel.startswith(os.pardir + os.sep): continue
            seen.add(fp); ne = dict(e); ne["file"], ne["directory"] = fp, os.path.realpath(os.path.normpath(d)); merged.append(ne)
    with open(os.path.join(csr, "merged_cdb.json"), "w", encoding="utf-8") as f: json.dump(merged, f, ensure_ascii=False, separators=(",", ":"))
except Exception: finish(force="cdb_merge_fail"); raise SystemExit
ev, fact = os.path.join(csr, "evidence"), os.path.join(csr, "fact")
cli1 = [PY, "-I", "-B", os.path.join(csr, "skill/scripts/diff/collect_evidence.py"), "--repo", repo, "--base", base, "--head", head, "--compdb", os.path.join(csr, "merged_cdb.json"), "--clangd-bin", clangd, "--output", ev, "--jobs", "8", "--request-timeout-seconds", "25", "--deadline-seconds", str(deadline), "--production-prefix", ".", "--test-prefix", "tests", "test", "--test-glob", "*_test.cc", "*_test.cpp", "*_test.cu", "test_*.cc", "test_*.cpp", "*_unittest.cc"]
with open(os.path.join(csr, "cli1.log"), "w") as log: rc1 = subprocess.run(cli1, stdout=log, stderr=subprocess.STDOUT).returncode; rc2 = None
if rc1 in (0, 1):
    cli2 = [PY, "-I", "-B", os.path.join(csr, "skill/scripts/diff/mr_fact_card.py"), "--repo", repo, "--evidence", ev, "--base", base, "--head", head, "--output", fact]
    with open(os.path.join(csr, "cli2.log"), "w") as log: rc2 = subprocess.run(cli2, stdout=log, stderr=subprocess.STDOUT).returncode
finish(rc1=rc1, rc2=rc2, head=head)
PYEOF
'''
def _cpp_static_script(project: str, tag: str, base_sha: str, deadline: int, py_pref: str | None, clangd_pref: str | None) -> str:
    cfg = PROJECTS[project]; repo_ref = '"$HOME/Workspace/' + cfg["repo"] + '"'
    return (_CPP_STATIC_TEMPLATE.replace("@@TAG@@", shlex.quote(tag)).replace("@@REPO@@", repo_ref).replace("@@BASE_SHA@@", shlex.quote(base_sha))
            .replace("@@DEADLINE@@", str(int(deadline))).replace("@@PY_PREF@@", shlex.quote(py_pref or "")).replace("@@CLANGD_PREF@@", shlex.quote(clangd_pref or "")))
_PROC_SCAN = r'''scan() { MPS=""; for d in /proc/[0-9]*; do
  p=${d#/proc/}; case "$p" in "$$"|"$PPID") continue;; esac; [ -r "$d/cmdline" ] || continue
  c=""; while IFS= read -r -d '' x; do c="$c $x"; done < "$d/cmdline" 2>/dev/null || true; case "$c" in *"RECOVER_CTL=rc_${TAG}"*) continue;; esac
  case "$c" in *"$MARK"*|*"/tmp/devbox_smoke_csr_${TAG}_"*) MPS="$MPS $p"; continue;; esac
  [ -r "$d/environ" ] || continue; e=""; while IFS= read -r -d '' x; do e="$e $x"; done < "$d/environ" 2>/dev/null || true; case "$e" in *"/tmp/devbox_smoke_csr_${TAG}_"*) MPS="$MPS $p";; esac
done; }
csr_kill() { scan; if [ -z "$MPS" ]; then return 0; fi; for p in $MPS; do kill -TERM "$p" 2>/dev/null || true; done; i=0; while [ $i -lt 150 ]; do [ $((i % 5)) -eq 0 ] && scan; [ -z "$MPS" ] && break; sleep 0.1 9>&-; i=$((i+1)); done; for p in $MPS; do kill -KILL "$p" 2>/dev/null || true; done; sleep 0.2 9>&- || true; scan; [ -z "$MPS" ]; }'''
def _remote_script(project: str, tag: str, base_sha: str, timeout: int, lock_timeout: int, run_script: str, cpp_static: dict | None = None) -> str:
    cfg = PROJECTS[project]; _check_tag(tag)
    if cpp_static is None:
        patch_vars = 'PATCH="/tmp/devbox_smoke_$$.patch"; RUNLOG="/tmp/devbox_smoke_$$.runlog"; FL=""'
        patch_read = 'cat > "$PATCH" || { rm -f "$PATCH" "$STATE"; rm -rf /tmp/devbox_smoke_csr_${TAG}* 9>&- 2>/dev/null || true; ev patch_read_fail; exit 2; }'; static_block = ""
    else:
        patch_vars = f'CSR_TMP="/tmp/devbox_smoke_csr_${{TAG}}_$$"; PATCH="$CSR_TMP/patch.diff"; RUNLOG="/tmp/devbox_smoke_$$.runlog"; FL=""\nexport CSR_TMP'
        patch_read = 'mkdir -p "$CSR_TMP" || { rm -f "$STATE"; ev patch_read_fail; exit 2; }\ntar -xzf - -C "$CSR_TMP" || { rm -rf "$CSR_TMP"; rm -f "$STATE"; ev patch_read_fail; exit 2; }'
        static_block = ""
        if cpp_static.get("run_static") and cpp_static.get("static_body"): static_block = f'STATIC_TIMEOUT={int(cpp_static.get("deadline", 90)) + 30}\nCSR_STATIC={shlex.quote(cpp_static["static_body"])}\nev static_start\nsetsid timeout --signal=TERM --kill-after=15 "$STATIC_TIMEOUT" bash -c "$CSR_STATIC" 9>&- 2>>"$CSR_TMP/static.err" & CHILD=$!\nwait "$CHILD"; SRC=$?; CHILD=""\nev static_done "rc=$SRC"\n'
    return f"""set -u
export PATH=/opt/tiger/typhoon-blade:$PATH
TAG={shlex.quote(tag)}; RUN_TAG="devbox_smoke_{project}_{tag}"; MARK="$RUN_TAG"
REPO="$HOME/Workspace/{cfg['repo']}"; WS_ROOT="$HOME/Workspace"
LOCK="/tmp/devbox_smoke_{project}.lock"; STATE="/tmp/devbox_smoke_{project}.${{TAG}}.state"; WS_SNAP="/tmp/devbox_smoke_{project}.${{TAG}}.ws"
{patch_vars}
BASE_SHA={shlex.quote(base_sha)}; TIMEOUT={int(timeout)}; LOCK_TIMEOUT={int(lock_timeout)}; RUN={shlex.quote(run_script)}
ev() {{ printf '\\n__DS__ event=%s%s\\n' "$1" "${{2:+ $2}}"; }}
{_PROC_SCAN}
cd "$REPO" || {{ ev repo_missing; exit 2; }}
state() {{ printf '%s %s %s %s\\n' "$$" "$PATCH" "$RUNLOG" "$1" > "$STATE"; }}
early() {{ if [ -n "$FL" ]; then kill "$FL" 2>/dev/null; wait "$FL" 2>/dev/null; fi; rm -rf /tmp/devbox_smoke_csr_${{TAG}}* 9>&- 2>/dev/null || true; state aborted 2>/dev/null; exit "$1"; }}
trap 'early 143' TERM; trap 'early 130' INT; trap 'early 129' HUP
state waiting
{patch_read}
exec 9>"$LOCK"; flock -w "$LOCK_TIMEOUT" 9 & FL=$!
wait "$FL"; LRC=$?; FL=""; trap - INT TERM HUP
if [ $LRC -ne 0 ]; then rm -f "$PATCH" "$STATE"; rm -rf /tmp/devbox_smoke_csr_${{TAG}}* 9>&- 2>/dev/null || true; ev lock_timeout; exit 3; fi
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
  if [ -n "${{CSR_TMP:-}}" ] && ! csr_kill; then echo "[cleanup-verify][FAIL] reason=csr_process"; ev cleanup_fail; return 1; fi
  restore 2>/dev/null; verify; vrc=$?; rm -f "$PATCH" "$RUNLOG" 9>&-; rm -rf /tmp/devbox_smoke_csr_${{TAG}}* 9>&- 2>/dev/null || true; if [ $vrc -eq 0 ]; then rm -f "$STATE" "$WS_SNAP" 9>&-; fi; return $vrc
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
{static_block}ev run_ok; exit 0
"""
def _recover_script(project: str, tag: str) -> str:
    cfg = PROJECTS[project]; _check_tag(tag)
    return f"""set -u; RECOVER_CTL=rc_{tag}
REPO="$HOME/Workspace/{cfg['repo']}"; WS_ROOT="$HOME/Workspace"
TAG={shlex.quote(tag)}
LOCK="/tmp/devbox_smoke_{project}.lock"; STATE="/tmp/devbox_smoke_{project}.{tag}.state"; WS_SNAP="/tmp/devbox_smoke_{project}.{tag}.ws"
MARK="devbox_smoke_{project}_{tag}"; RPID=""; RPATCH=""; RRUNLOG=""; RPHASE=""; MPS=""
read_state() {{ RPID=""; RPATCH=""; RRUNLOG=""; RPHASE=""; if [ -f "$STATE" ]; then read -r RPID RPATCH RRUNLOG RPHASE < "$STATE" 2>/dev/null || true; fi; case "${{RPID:-}}" in ''|*[!0-9]*) RPID="" ;; esac; }}
{_PROC_SCAN}
read_state; scan; for p in $MPS; do kill -TERM "$p" 2>/dev/null || true; done
i=0; while [ $i -lt 150 ]; do [ $((i % 5)) -eq 0 ] && scan; [ -z "$MPS" ] && break; sleep 0.1 9>&-; i=$((i+1)); done
for p in $MPS; do kill -KILL "$p" 2>/dev/null || true; done; sleep 0.2 9>&- || true
read_state; scan
rm -rf /tmp/devbox_smoke_csr_${{TAG}}* 9>&- 2>/dev/null || true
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
    out = _strip_csr_lines(out)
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
    out = _strip_csr_lines(out)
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
    ap.add_argument("--cpp-static-out", default=None); ap.add_argument("--cpp-static-skill", default=None); ap.add_argument("--cpp-static-deadline", type=int, default=90); ap.add_argument("--cpp-static-python", default=None); ap.add_argument("--cpp-static-clangd", default=None)
    args = ap.parse_args(argv)
    raw_targets = [x.strip() for item in args.target for x in item.split(",")]
    res: dict = {"status": "arg_error", "project": None if args.project == "auto" else args.project, "targets": raw_targets or args.target,
                 "base_sha": None, "head_sha": None, "patch_bytes": 0, "build_sec": None, "test_sec": None, "total_sec": 0.0, "remote_clean": "na", "exit": 2, "warnings": []}
    warnings = res["warnings"]; static_ctx: dict | None = None
    def fail(status: str, code: int, lines: list[str], excerpt: list[str] | None = None, clean: str | None = None) -> int:
        res["status"], res["exit"] = status, code; res["remote_clean"] = clean if clean is not None else res["remote_clean"]; res["error"] = lines[0] if code and lines else None
        if code != 0 and static_ctx is not None and not static_ctx.get("done"):
            _finish_static(static_ctx, "build_or_test_failed" if status in ("compile_fail", "test_fail") or (status == "timeout" and code == 1) else "local_timeout" if status == "timeout" else "interrupted" if status == "interrupted" else status)
        return _emit(res, args.json, lines, excerpt)
    try:
        if not raw_targets or any(not x for x in raw_targets): raise _Fail("arg_error", 2, "--target is required (repeatable and/or comma-separated)")
        if args.timeout <= 0 or args.lock_timeout < 0: raise _Fail("arg_error", 2, "--timeout must be >0 and --lock-timeout >=0")
        if args.cpp_static_deadline <= 0: raise _Fail("arg_error", 2, "--cpp-static-deadline must be > 0")
        if not args.host or args.host.startswith("-") or re.search(r"\s", args.host): raise _Fail("arg_error", 2, f"invalid --host: {args.host!r}")
        repo_dir = os.path.abspath(os.path.expanduser(args.repo_dir))
        if not os.path.isdir(repo_dir): raise _Fail("arg_error", 2, f"repo dir not found: {repo_dir}")
        repo = _git_out(repo_dir, "rev-parse", "--show-toplevel")
        if not repo: raise _Fail("arg_error", 2, f"not a git work tree: {repo_dir}")
        cpp_out = cpp_skill = None; static_py = (args.cpp_static_python if args.cpp_static_python is not None else os.environ.get("DEVBOX_CPP_STATIC_PYTHON")) or None; static_clangd = (args.cpp_static_clangd if args.cpp_static_clangd is not None else os.environ.get("DEVBOX_CPP_STATIC_CLANGD")) or None
        if args.cpp_static_out is not None:
            if not str(args.cpp_static_out).strip(): raise _Fail("arg_error", 2, "--cpp-static-out must not be empty")
            cpp_out = os.path.abspath(os.path.expanduser(args.cpp_static_out))
            if _path_within(cpp_out, repo_dir) or _path_within(cpp_out, repo): raise _Fail("arg_error", 2, "--cpp-static-out must not be inside --repo-dir")
            if os.path.exists(cpp_out) and not os.path.isdir(cpp_out): raise _Fail("arg_error", 2, f"--cpp-static-out is not a directory: {cpp_out}")
            cpp_skill = _resolve_cpp_skill(args.cpp_static_skill)
        infos = [_parse_target(t) for t in raw_targets]
        project = _resolve_project(repo, args.project, infos); res["project"] = project; cfg = PROJECTS[project]
        for info in infos:
            rel = info["rel"] = info["pkg"][len(cfg["pkg"]) + 1:]
            info["kind"] = _rule_kind(repo, rel, info["name"]) or ("exec" if info["name"].endswith(".bin") else "library")
        head_sha = _resolve_head(repo, args.head); base_sha = _resolve_base(repo, args.base, head_sha)
        patch, warn = _build_patch(repo, base_sha, head_sha, args.include_untracked); warnings.extend(warn)
        steps = _make_plan(project, infos, args.update_deps, args.run_test)
        res.update({"targets": raw_targets, "base_sha": base_sha, "head_sha": head_sha, "patch_bytes": len(patch)})
        cpp_reason = _cpp_change_reason(patch) if cpp_out is not None else None
        run_sh = _run_script(project, infos, steps, args.run_test, snapshot_cdb=bool(cpp_out is not None and cpp_reason is None))
        if args.dry_run:
            lines = [f"[devbox-smoke] DRY-RUN (no SSH) project={project} repo_dir={repo} host={args.host}",
                     f"base_sha={base_sha} head_sha={head_sha or 'worktree'} patch_bytes={len(patch)} update_deps={args.update_deps} run_test={args.run_test} timeout={args.timeout} lock_timeout={args.lock_timeout}",
                     f"lock=/tmp/devbox_smoke_{project}.lock patch=/tmp/devbox_smoke_$$.patch"]
            plan = {"repo_dir": repo, "host": args.host, "update_deps": args.update_deps, "run_test": args.run_test, "steps": steps}
            if cpp_out is not None:
                lines.append(f"cpp_static out={cpp_out} skill={cpp_skill} deadline={args.cpp_static_deadline}"); plan["cpp_static"] = {"out": cpp_out, "skill": str(cpp_skill), "deadline": args.cpp_static_deadline}
            for info in infos: lines.append(f"target={info['target']} kind={info['kind']}")
            for step in steps:
                for idx, cmd in enumerate(step["cmds"]): lines.append(f"cmd[{idx + 1}]={cmd}" + ("  # fallback only if rc=214" if idx == 1 else ""))
            res.update(status="dry_run", exit=0, plan=plan)
            return _emit(res, args.json, lines + ["--- run script ---"] + run_sh.splitlines())
        tag = secrets.token_hex(4); ssh_input = patch; total_timeout = args.timeout + args.lock_timeout + 30
        if cpp_out is not None:
            static_ctx = {"res": res, "patch": patch, "project": project, "out": cpp_out, "tag": tag, "base_sha": base_sha, "done": False}
            static_body = _cpp_static_script(project, tag, base_sha, args.cpp_static_deadline, static_py, static_clangd) if cpp_reason is None else None
            script = _remote_script(project, tag, base_sha, args.timeout, args.lock_timeout, run_sh, cpp_static={"run_static": cpp_reason is None, "deadline": args.cpp_static_deadline, "static_body": static_body})
            ssh_input = _cpp_static_tar(patch, cpp_skill); total_timeout += args.cpp_static_deadline + 30
        else: script = _remote_script(project, tag, base_sha, args.timeout, args.lock_timeout, run_sh)
        old_term, old_int = signal.signal(signal.SIGTERM, _sig), signal.signal(signal.SIGINT, _sig)
        stop_sig: int | None = None; timed_out = False; cp = None; static_start = time.monotonic()
        try: cp = subprocess.run(_ssh_cmd(args.host, script), input=ssh_input, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=total_timeout)
        except _Stop as exc: stop_sig = exc.signum
        except subprocess.TimeoutExpired: timed_out = True
        finally: signal.signal(signal.SIGTERM, old_term); signal.signal(signal.SIGINT, old_int)
        if timed_out or stop_sig is not None:
            ok, recout = _recover(args.host, project, tag); res["remote_clean"] = "ok" if ok else "fail"
            label = "local total timeout" if timed_out else f"signal {stop_sig}"
            lines = [f"[devbox-smoke] {label}; remote recovery: {'ok' if ok else 'FAIL'}"] + ([] if ok else recout.splitlines()[-10:])
            if ok: return fail("timeout" if timed_out else "interrupted", 3 if timed_out else 128 + stop_sig, lines)
            return fail("cleanup_fail", 4, lines)
        raw_out = cp.stdout.decode("utf-8", "replace"); out = _strip_csr_lines(raw_out) if static_ctx is not None else raw_out
        rc = cp.returncode; phases = _phases(out)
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
        if rc == 0 and "run_ok" in ev and cleanup_ok:
            lines_out = list(phases["test_lines"][-25:]) if args.run_test else []
            if static_ctx is not None:
                _finish_static(static_ctx, cpp_reason) if cpp_reason in ("empty_patch", "no_cpp_changes") else _process_static_success(static_ctx, raw_out, time.monotonic() - static_start)
                cs = res.get("cpp_static") or {}; lines_out.append(f"[devbox-smoke] cpp-static status={cs.get('status')} exit={cs.get('exit_code')} fact_card={cs.get('fact_card_path') or 'na'}")
            return fail("ok", 0, lines_out, clean="ok")
        if rc == 1 and cleanup_ok and "run_timeout" in ev: return fail("timeout", 1, [f"[devbox-smoke] remote {'test' if phases['test_start'] else 'build'} timed out after {args.timeout}s"], _error_excerpt(out), "ok")
        if rc == 1 and cleanup_ok and "run_fail" in ev: return fail("test_fail" if phases["test_start"] else "compile_fail", 1, [], _error_excerpt(out), "ok")
        if rc == 255 or not cleanup_ok:
            return fail("ssh_error", 3, [f"[devbox-smoke] SSH failed or remote script produced no cleanup/run markers (rc={rc})"], _error_excerpt(out)[-20:], "na")
        return fail("remote_error", 3, [f"[devbox-smoke] unexpected remote result rc={rc}"], _error_excerpt(out)[-20:], "ok")
    except _Fail as exc: return fail(exc.status, exc.code, [f"[devbox-smoke] {exc.message}"])
    except KeyboardInterrupt: return fail("interrupted", 130, ["[devbox-smoke] interrupted"])
if __name__ == "__main__": sys.exit(main())
