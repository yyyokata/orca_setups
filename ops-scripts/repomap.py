#!/usr/bin/env python3
"""Lightweight zero-LLM repository structure & symbol map generator (pure Python stdlib).

Supports:
  - Python (.py) via exact `ast` parsing
  - C/C++/CUDA (.h, .hpp, .hh, .hxx, .c, .cc, .cpp, .cxx, .cu, .cuh) via lightweight regex
  - Go (.go) via lightweight regex
  - TypeScript/JavaScript (.ts, .tsx, .js, .jsx, .mjs, .cjs) via lightweight regex
  - Markdown (.md) headings (# / ##) outside fenced code blocks

Usage:
  python3 repomap.py --root <dir> [--budget-tokens 1500] [--max-files 600]
"""
import argparse
import ast
import math
import os
import re
import sys
import time
from pathlib import Path

IGNORE_DIRS = {
    ".git", ".hg", ".svn", "__pycache__", "node_modules", ".venv", "venv", "env",
    "build", "dist", "out", "target", "coverage", "htmlcov", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", ".tox", ".eggs", ".cache", ".idea", ".vscode",
    "third_party", "vendor", "deps", "submodules", "bazel-bin", "bazel-out",
    "bazel-testlogs", "cmake-build-debug", "cmake-build-release",
}

PY_EXTS = {".py"}
CPP_EXTS = {".h", ".hpp", ".hh", ".hxx", ".c", ".cc", ".cpp", ".cxx", ".cu", ".cuh"}
GO_EXTS = {".go"}
JS_EXTS = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"}
MD_EXTS = {".md"}
ALL_EXTS = PY_EXTS | CPP_EXTS | GO_EXTS | JS_EXTS | MD_EXTS

CORE_STEMS = {
    "main", "app", "cli", "index", "server", "engine", "core", "api", "router",
    "pipeline", "runner", "manager", "config", "schema", "types", "models",
    "readme", "agents", "skill",
}

MAX_FILE_BYTES = 1_000_000  # skip >1MB generated/minified files

# --- Regex patterns ---
CPP_CLASS_RE = re.compile(
    r"^\s*(?:template\s*<[^>]*>\s*)?(class|struct|enum(?:\s+class)?)\s+"
    r"(?:[A-Z0-9_]+\s+)*([A-Za-z_][A-Za-z0-9_]*)\b([^;]*?)(?:\{|:|\s*$)"
)
CPP_NS_RE = re.compile(r"^\s*namespace\s+([A-Za-z_][A-Za-z0-9_:]*)\s*\{?")
CPP_FUNC_RE = re.compile(
    r"^\s*(?:(?:inline|static|virtual|explicit|constexpr|consteval|extern|friend|__global__|__device__|__host__)\s+)*"
    r"(?:[A-Za-z_~][A-Za-z0-9_:<>,\s\*&]*?\s+)?"
    r"([A-Za-z_~][A-Za-z0-9_:~]*)\s*\(([^;{}]{0,120})\)\s*"
    r"(?:const\s*)?(?:noexcept(?:\([^)]*\))?\s*)?(?:override\s*)?(?:final\s*)?(?:->\s*[^{;]+\s*)?(?:\{|;\s*$)"
)
CPP_KEYWORDS = {
    "if", "for", "while", "switch", "catch", "return", "else", "do", "sizeof",
    "decltype", "static_assert", "typedef", "using", "delete", "new", "throw",
    "co_return", "co_await", "co_yield", "alignas", "alignof", "operator",
    "TEST", "TEST_F", "TEST_P", "TYPED_TEST", "REGISTER_OP", "TORCH_LIBRARY",
    "PYBIND11_MODULE", "C10_REGISTER_CLASS", "DEFINE_bool", "DEFINE_int32", "DEFINE_string",
}
CPP_TEST_MACRO_RE = re.compile(r"^\s*(TEST(?:_[FP])?|TYPED_TEST|BENCHMARK)\s*\(([^)]{1,80})\)")

GO_TYPE_RE = re.compile(r"^\s*type\s+([A-Za-z_][A-Za-z0-9_]*)\s+(struct|interface)\b")
GO_FUNC_RE = re.compile(r"^\s*func\s+(?:\(([^)]{1,40})\)\s*)?([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]{0,80})\)")

JS_CLASS_RE = re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?(class|interface|type)\s+([A-Za-z_$][A-Za-z0-9_$]*)")
JS_FUNC_RE = re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*\(([^)]{0,80})\)")
JS_ARROW_RE = re.compile(r"^\s*(?:export\s+)?const\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:async\s+)?\(([^)]{0,80})\)\s*(?::[^=]+)?=>")

MD_HEADING_RE = re.compile(r"^(#{1,2})\s+(.+?)\s*#*$")


def est_tokens(text: str) -> int:
    """Conservative UTF-8 token estimator (~3.2 UTF-8 bytes/token)."""
    return math.ceil(len(text.encode("utf-8")) / 3.2)


def _trim(s: str, limit: int = 56) -> str:
    s = re.sub(r"\s+", " ", s).strip()
    return (s[: limit - 1].rstrip() + "…") if len(s) > limit else s


def _fmt_py_args(args: ast.arguments) -> str:
    parts = []
    for a in args.posonlyargs:
        parts.append(a.arg)
    if args.posonlyargs:
        parts.append("/")
    for a in args.args:
        parts.append(a.arg)
    if args.vararg:
        parts.append("*" + args.vararg.arg)
    elif args.kwonlyargs:
        parts.append("*")
    for a in args.kwonlyargs:
        parts.append(a.arg)
    if args.kwarg:
        parts.append("**" + args.kwarg.arg)
    return _trim(", ".join(parts), 48)


def extract_python(path: Path) -> list:
    try:
        src = path.read_text(encoding="utf-8", errors="ignore")
        tree = ast.parse(src, filename=str(path))
    except Exception:
        return []
    out = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            bases = [_trim(ast.unparse(b), 20) for b in node.bases[:2]] if hasattr(ast, "unparse") else []
            b_str = f"({', '.join(bases)})" if bases else ""
            out.append((node.lineno, f"class {node.name}{b_str}"))
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    prefix = "async " if isinstance(item, ast.AsyncFunctionDef) else ""
                    out.append((item.lineno, f"  {prefix}def {item.name}({_fmt_py_args(item.args)})"))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            prefix = "async " if isinstance(node, ast.AsyncFunctionDef) else ""
            out.append((node.lineno, f"{prefix}def {node.name}({_fmt_py_args(node.args)})"))
    return out


def extract_cpp(path: Path) -> list:
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except Exception:
        return []
    out = []
    in_block_comment = False
    brace_depth = 0
    for idx, raw in enumerate(lines, 1):
        line = raw
        if in_block_comment:
            end = line.find("*/")
            if end == -1:
                continue
            line = line[end + 2 :]
            in_block_comment = False
        while "/*" in line:
            s = line.find("/*")
            e = line.find("*/", s + 2)
            if e == -1:
                line = line[:s]
                in_block_comment = True
                break
            line = line[:s] + " " + line[e + 2 :]
        if "//" in line:
            line = line[: line.find("//")]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        cur_depth = brace_depth
        brace_depth = max(0, brace_depth + stripped.count("{") - stripped.count("}"))

        if cur_depth > 2:
            continue

        m_test = CPP_TEST_MACRO_RE.match(stripped)
        if m_test:
            out.append((idx, f"{m_test.group(1)}({_trim(m_test.group(2), 46)})"))
            continue

        m_cls = CPP_CLASS_RE.match(stripped)
        if m_cls and not stripped.endswith(";"):
            kind, name = m_cls.group(1), m_cls.group(2)
            out.append((idx, f"{kind} {name}"))
            continue

        m_ns = CPP_NS_RE.match(stripped)
        if m_ns and cur_depth <= 1:
            out.append((idx, f"namespace {m_ns.group(1)}"))
            continue

        # Only match function/method definitions or header declarations
        if "(" in stripped and ")" in stripped and not stripped.startswith(("return ", "else ", "case ")):
            m_fn = CPP_FUNC_RE.match(stripped)
            if m_fn:
                name, params = m_fn.group(1), m_fn.group(2)
                base_name = name.split("::")[-1]
                if base_name not in CPP_KEYWORDS and not base_name.startswith("__"):
                    indent = "  " if cur_depth >= 1 and "::" not in name else ""
                    out.append((idx, f"{indent}{name}({_trim(params, 44)})"))
    non_ns = [item for item in out if not item[1].startswith("namespace ")]
    return non_ns if non_ns else out[:2]


def extract_go(path: Path) -> list:
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except Exception:
        return []
    out = []
    for idx, line in enumerate(lines, 1):
        m = GO_TYPE_RE.match(line)
        if m:
            out.append((idx, f"type {m.group(1)} {m.group(2)}"))
            continue
        m = GO_FUNC_RE.match(line)
        if m:
            recv = f"({_trim(m.group(1), 20)}) " if m.group(1) else ""
            out.append((idx, f"func {recv}{m.group(2)}({_trim(m.group(3), 44)})"))
    return out


def extract_js(path: Path) -> list:
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except Exception:
        return []
    out = []
    for idx, line in enumerate(lines, 1):
        m = JS_CLASS_RE.match(line)
        if m:
            out.append((idx, f"{m.group(1)} {m.group(2)}"))
            continue
        m = JS_FUNC_RE.match(line)
        if m:
            out.append((idx, f"function {m.group(1)}({_trim(m.group(2), 44)})"))
            continue
        m = JS_ARROW_RE.match(line)
        if m:
            out.append((idx, f"const {m.group(1)} = ({_trim(m.group(2), 40)}) =>"))
    return out


def extract_md(path: Path) -> list:
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except Exception:
        return []
    out = []
    in_fence = False
    for idx, line in enumerate(lines, 1):
        s = line.strip()
        if s.startswith("```") or s.startswith("~~~"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = MD_HEADING_RE.match(line)
        if m:
            out.append((idx, f"{m.group(1)} {_trim(m.group(2), 54)}"))
    return out


def extract_symbols(path: Path) -> list:
    ext = path.suffix.lower()
    if ext in PY_EXTS:
        return extract_python(path)
    if ext in CPP_EXTS:
        return extract_cpp(path)
    if ext in GO_EXTS:
        return extract_go(path)
    if ext in JS_EXTS:
        return extract_js(path)
    if ext in MD_EXTS:
        return extract_md(path)
    return []


def score_file(rel: Path, sym_count: int) -> tuple:
    parts = rel.parts
    depth = len(parts) - 1
    stem = rel.stem.lower()
    ext = rel.suffix.lower()
    is_test = any(p.lower() in ("test", "tests", "__tests__", "testdata") for p in parts[:-1]) or stem.startswith("test_") or stem.endswith("_test")
    is_doc = ext in MD_EXTS
    is_core = stem in CORE_STEMS
    is_header = ext in {".h", ".hpp", ".hh", ".hxx"}

    score = 100.0
    score -= depth * 12.0
    if is_core:
        score += 22.0
    if is_header:
        score += 6.0
    if is_test:
        score -= 25.0
    if is_doc:
        score -= 10.0 if not is_core else 0.0
    score += min(sym_count, 20) * 1.2
    return (-score, depth, str(rel))


def scan_repo(root: Path, allowed_exts: set, extra_ignore: set, max_files: int):
    ignore = IGNORE_DIRS | extra_ignore
    candidates = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in ignore and not d.startswith(".")
        )
        for fn in sorted(filenames):
            if fn.startswith("."):
                continue
            p = Path(dirpath) / fn
            if p.suffix.lower() not in allowed_exts:
                continue
            try:
                if p.stat().st_size > MAX_FILE_BYTES:
                    continue
            except OSError:
                continue
            candidates.append(p)
            if len(candidates) >= max_files:
                return candidates, True
    return candidates, False


def render_map(root: Path, budget_tokens: int, max_files: int, allowed_exts: set, extra_ignore: set, per_file_cap: int):
    t0 = time.perf_counter()
    files, truncated_scan = scan_repo(root, allowed_exts, extra_ignore, max_files)
    entries = []
    for p in files:
        rel = p.relative_to(root)
        syms = extract_symbols(p)
        if not syms:
            continue
        entries.append((score_file(rel, len(syms)), rel, syms))
    entries.sort(key=lambda x: x[0])

    # Reserve ~55 tokens for header + footer
    used_tokens = 55
    blocks = []
    shown_files = 0
    for _, rel, syms in entries:
        cap = per_file_cap
        # Dynamically trim symbols if remaining budget is tight
        rem = budget_tokens - used_tokens
        if rem < 25:
            break
        if rem < 80:
            cap = min(cap, 4)
        shown = syms[:cap]
        lines = [f"{rel.as_posix()}:"]
        for ln, sig in shown:
            lines.append(f"  L{ln}: {sig}")
        if len(syms) > cap:
            lines.append(f"  ... (+{len(syms) - cap} more symbols)")
        block = "\n".join(lines) + "\n"
        btok = est_tokens(block)
        if used_tokens + btok > budget_tokens:
            if shown_files == 0:
                # Guarantee at least first file trimmed to budget
                lines = [f"{rel.as_posix()}:"]
                for ln, sig in shown:
                    cand = f"  L{ln}: {sig}"
                    if used_tokens + est_tokens("\n".join(lines + [cand]) + "\n") > budget_tokens:
                        break
                    lines.append(cand)
                block = "\n".join(lines) + "\n"
                btok = est_tokens(block)
                blocks.append(block)
                used_tokens += btok
                shown_files += 1
            break
        blocks.append(block)
        used_tokens += btok
        shown_files += 1

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    body = "".join(blocks)
    omitted = len(entries) - shown_files
    scan_note = f" (capped at {max_files})" if truncated_scan else ""
    footer = f"# ... {omitted} more files with symbols omitted to fit budget.\n" if omitted > 0 else ""
    # Compute exact total token count including header/footer
    header_tpl = (
        f"# RepoMap: {root.as_posix()}\n"
        f"# scanned={len(files)}{scan_note} files | indexed={len(entries)} | shown={shown_files} | "
        f"est_tokens={{tok}}/{budget_tokens} | elapsed={elapsed_ms:.0f}ms\n\n"
    )
    probe = header_tpl.format(tok=budget_tokens) + body + footer
    exact_tok = est_tokens(probe)
    # Final safety trim if header pushed slightly over budget
    while exact_tok > budget_tokens and blocks:
        blocks.pop()
        shown_files -= 1
        omitted = len(entries) - shown_files
        body = "".join(blocks)
        footer = f"# ... {omitted} more files with symbols omitted to fit budget.\n" if omitted > 0 else ""
        header_tpl = (
            f"# RepoMap: {root.as_posix()}\n"
            f"# scanned={len(files)}{scan_note} files | indexed={len(entries)} | shown={shown_files} | "
            f"est_tokens={{tok}}/{budget_tokens} | elapsed={elapsed_ms:.0f}ms\n\n"
        )
        exact_tok = est_tokens(header_tpl.format(tok=budget_tokens) + body + footer)

    return header_tpl.format(tok=exact_tok) + body + footer


def main() -> int:
    ap = argparse.ArgumentParser(description="Zero-LLM Repository Symbol Map (pure stdlib)")
    ap.add_argument("--root", required=True, help="Repository or directory root to map")
    ap.add_argument("--budget-tokens", type=int, default=1500, help="Strict max output token budget (default 1500)")
    ap.add_argument("--max-files", type=int, default=600, help="Max source files to scan (default 600)")
    ap.add_argument("--per-file-cap", type=int, default=14, help="Max symbols per file (default 14)")
    ap.add_argument("--include-ext", default="", help="Comma-separated extension whitelist (e.g. .py,.h,.cc)")
    ap.add_argument("--exclude-dir", default="", help="Comma-separated extra directory names to ignore")
    args = ap.parse_args()

    root = Path(args.root).expanduser().resolve()
    if not root.is_dir():
        print(f"ERROR: directory not found: {root}", file=sys.stderr)
        return 2

    if args.include_ext.strip():
        exts = {e.strip().lower() if e.strip().startswith(".") else "." + e.strip().lower()
                for e in args.include_ext.split(",") if e.strip()}
    else:
        exts = ALL_EXTS
    extra_ignore = {d.strip() for d in args.exclude_dir.split(",") if d.strip()}

    out = render_map(root, max(100, args.budget_tokens), max(10, args.max_files), exts, extra_ignore, max(2, args.per_file_cap))
    sys.stdout.write(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
