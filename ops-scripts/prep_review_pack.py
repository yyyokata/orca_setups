#!/usr/bin/env python3
"""Read-only, zero-LLM BASE..HEAD review evidence and pre-entry gate (stdlib)."""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

def _load_local_profile():
    path = os.environ.get('ORCA_LOCAL_PROFILE') or os.path.expanduser('~/.orca/local-profile.json')
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


_PROFILE = _load_local_profile()
_CFG = _PROFILE.get('prep_review_pack') if isinstance(_PROFILE.get('prep_review_pack'), dict) else {}
REPOMAP = Path(os.environ.get(
    'ORCA_REPOMAP', str(_CFG.get('repomap') or Path(__file__).resolve().with_name('repomap.py'))))
STATIC_PYTHON = Path(os.environ.get(
    'STATIC_REVIEW_PYTHON', str(_CFG.get('static_python') or '/tmp/static-review-env/bin/python')))
STATIC_ROOT = Path(os.environ.get(
    'STATIC_REVIEW_ROOT', str(_CFG.get('static_root') or Path.home() / '.agents' / 'skills' / 'static-review')))
PACK_LIMIT = 12 * 1024


def run(cmd, cwd, timeout=30):
    return subprocess.run([str(x) for x in cmd], cwd=cwd, capture_output=True,
                          timeout=timeout, check=False)


def git(repo, *args):
    result = run(['git', '--no-pager', '-C', repo, *args], cwd=repo)
    if result.returncode:
        raise ValueError(result.stderr.decode('utf-8', 'replace').strip())
    return result.stdout


def text(data):
    return data.decode('utf-8', 'replace')


def clip(value, limit):
    raw = value.encode('utf-8')
    return raw[:limit].decode('utf-8', 'ignore') if len(raw) > limit else value


def changed_files(repo, base, head):
    names = git(repo, 'diff', '--no-ext-diff', '--no-textconv', '--name-status', '-z', '-M', base, head, '--').split(b'\0')
    rows = []
    i = 0
    while i < len(names) and names[i]:
        status = text(names[i]); i += 1
        old = text(names[i]); i += 1
        path = old
        if status.startswith(('R', 'C')):
            path = text(names[i]); i += 1
        kind = {'A': 'added', 'D': 'deleted', 'R': 'renamed'}.get(status[0], 'modified')
        rows.append({'path': path, 'old_path': old if path != old else None,
                     'status': status, 'kind': kind})
    nums = git(repo, 'diff', '--no-ext-diff', '--no-textconv', '--numstat', '-z', '-M', base, head, '--').split(b'\0')
    counts = {}
    i = 0
    while i < len(nums) and nums[i]:
        a, d, path = nums[i].split(b'\t', 2); i += 1
        if not path:  # NUL rename form: counts<TAB><NUL>old<NUL>new<NUL>
            path = nums[i + 1]; i += 2
        counts[text(path)] = (int(a) if a != b'-' else 0, int(d) if d != b'-' else 0, a == b'-')
    for row in rows:
        a, d, binary = counts.get(row['path'], (0, 0, False))
        row.update(added=a, deleted=d, binary=binary)
    adds = sum(a for a, _, _ in counts.values())
    deletes = sum(d for _, d, _ in counts.values())
    stats = {k: sum(r['kind'] == k for r in rows)
             for k in ('added', 'modified', 'renamed', 'deleted')}
    stats.update(files=len(rows), added_lines=adds, deleted_lines=deletes,
                 changed_lines=adds + deletes, net_lines=adds - deletes)
    return rows, stats


def is_test(path):
    return bool(re.search(r'(^|/)tests?/|(^|/)test_|_test\.', path))


def level_hint(rows, stats):
    risks = sorted({p for r in rows for p in Path(r['path']).parts
                    if not is_test(r['path']) and
                    re.search(r'^(core|public|common|utils|include|api|interfaces?|locks?|concurrency|concurrent|threading|lifecycle|runtime|engine)([_.-]|$)', p, re.I)})
    if risks or stats['files'] > 15 or stats['changed_lines'] > 800:
        level = 'L3'
    elif stats['files'] > 4 or stats['changed_lines'] > 100:
        level = 'L2'
    else:
        level = 'L1'
    return {'level': level, 'reasons': [f"{stats['files']} files, +{stats['added_lines']}/-{stats['deleted_lines']} lines (net {stats['net_lines']})",
                                      'non-test risk paths: ' + (', '.join(risks) or 'none')],
            'advisory_only': True}


def snapshot(repo, head, dest):
    """Materialize exact tracked regular blobs, never checkout or execute target code."""
    entries = []
    unsupported = []
    for record in git(repo, 'ls-tree', '-rz', '--full-tree', head).split(b'\0'):
        if not record:
            continue
        meta, path = record.split(b'\t', 1)
        mode, kind, sha = meta.split()
        if kind != b'blob' or mode == b'120000':
            unsupported.append(text(path)); continue
        entries.append((mode, sha, text(path)))
    batch = subprocess.run(['git', '-C', str(repo), 'cat-file', '--batch'],
                           input=b''.join(sha + b'\n' for _, sha, _ in entries),
                           capture_output=True, timeout=120, check=True, cwd=dest)
    data = batch.stdout
    pos = 0
    for mode, _, name in entries:
        end = data.index(b'\n', pos)
        size = int(data[pos:end].split()[-1]); pos = end + 1
        path = dest / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data[pos:pos + size]); pos += size + 1
        path.chmod(int(mode, 8) & 0o777)
    return unsupported


def architecture(source, rows):
    paths = set()
    root_rule = 'AGENTS.md' if (source / 'AGENTS.md').is_file() else 'CLAUDE.md'
    paths.add(root_rule)
    for row in rows:
        for name in (row['path'], row['old_path']):
            if not name:
                continue
            parent = Path(name).parent
            while parent != Path('.'):
                paths.add((parent / 'AGENTS.md').as_posix()); parent = parent.parent
    if any(is_test(r['path']) for r in rows):
        paths.add('tests/AGENTS.md')
    blocks = []
    for name in sorted(paths):
        path = source / name
        if path.is_file():
            lines = path.read_text(encoding='utf-8', errors='replace').splitlines()
            blocks.append(f'### {name} ({len(lines)} lines; first ≤40)\n' + '\n'.join(lines[:40]))
    return '\n\n'.join(blocks) or '(no applicable AGENTS.md / CLAUDE.md in HEAD)'


def neighborhood(source, rows):
    dirs = set()
    for row in rows:
        if row['kind'] not in ('added', 'renamed'):
            continue
        parent = Path(row['path']).parent
        dirs.add(parent)
        for ancestor in [parent, *parent.parents]:
            for name in ('utils', 'common'):
                if (source / ancestor / name).is_dir():
                    dirs.add(ancestor / name)
    # Also discover shared utilities elsewhere in the tracked repository tree.
    if dirs:
        dirs.update(p.relative_to(source) for p in source.rglob('*')
                    if p.is_dir() and p.name in ('utils', 'common'))
    blocks = []
    for directory in sorted(dirs):
        path = source / directory
        files = sorted(p.name + ('/' if p.is_dir() else '') for p in path.iterdir()) if path.is_dir() else []
        blocks.append(f'{directory.as_posix()}/ ({len(files)} entries): ' + ', '.join(files[:40]) +
                      (f' … +{len(files)-40}' if len(files) > 40 else ''))
    return '\n'.join(blocks) or '(not triggered: no added/renamed file)'


def topology(source, rows):
    if not REPOMAP.is_file():
        return 'skipped: repomap.py missing'
    blocks = []
    directories = sorted({Path(r['path']).parent for r in rows})
    for directory in directories[:6]:
        if not (source / directory).is_dir():
            continue
        try:
            result = run([sys.executable, '-I', '-B', REPOMAP, '--root', source / directory,
                          '--budget-tokens', '500', '--max-files', '120'], source, timeout=20)
            output = text(result.stdout if result.returncode == 0 else result.stderr)
            # repomap reports time and temporary source paths: strip nondeterministic telemetry.
            output = output.replace(str(source), 'HEAD')
            output = re.sub(r' \| elapsed=\d+ms', '', output)
            blocks.append(f'{directory.as_posix()}:\n' + output)
        except (OSError, subprocess.TimeoutExpired) as exc:
            blocks.append(f'{directory.as_posix()}: degraded: {type(exc).__name__}')
    if len(directories) > 6:
        blocks.append(f'{len(directories)-6} directories omitted; inspect diff.patch / HEAD paths')
    return '\n'.join(blocks) or '(no surviving changed directory)'


def static_review(repo, source, out, base, head, rows, skip, unsupported):
    entry = STATIC_ROOT / 'scripts/diff/collect_evidence.py'
    card = STATIC_ROOT / 'scripts/diff/mr_fact_card.py'
    if skip or not any((r['path'].endswith('.py') or (r['old_path'] or '').endswith('.py')) for r in rows):
        return {'status': 'skipped', 'reason': '--skip-static or no Python changes'}
    if not STATIC_PYTHON.is_file() or not entry.is_file() or not card.is_file():
        return {'status': 'skipped', 'reason': 'analysis Python / complete skill entry missing'}
    if unsupported:
        return {'status': 'rejected', 'exit_code': 2, 'summary': 'unsupported HEAD symlink/submodule: ' + ', '.join(unsupported)}
    evidence, facts = out / 'static-evidence', out / 'static-card'
    stages = []
    for script, args in [(entry, ['--source', source, '--output', evidence]),
                         (card, ['--evidence', evidence, '--output', facts])]:
        command = [STATIC_PYTHON, '-I', '-B', script, '--repo', repo,
                   '--base', base, '--head', head, '--source-root', '.', *args]
        try:
            result = run(command, source.parent, timeout=300)
            rc, stdout, stderr = result.returncode, text(result.stdout), text(result.stderr)
        except (OSError, subprocess.TimeoutExpired) as exc:
            rc, stdout, stderr = 1, '', str(exc)
        log = out / (script.stem + '.log')
        log.write_text(stdout + '\n' + stderr, encoding='utf-8')
        stages.append({'entry': str(script), 'exit_code': rc, 'log': str(log)})
        if rc == 2:
            break
    rc = 2 if any(s['exit_code'] == 2 for s in stages) else (1 if any(s['exit_code'] != 0 for s in stages) else 0)
    return {'status': 'complete' if rc == 0 else 'partial' if rc == 1 else 'rejected',
            'exit_code': rc, 'stages': stages, 'output_paths': [str(evidence), str(facts)],
            'summary': ('限定静态流程完整；不证明无缺陷' if rc == 0 else
                        '仅部分静态证据，禁下负面结论' if rc == 1 else '身份/契约失配，拒收')}


def render_pack(manifest, out, arch='', topo='', neighbors=''):
    core = (f"# A0 Review Pack\n本次验证范围：{manifest['mode']} BASE..HEAD；整 MR 语义基准 SHA：{manifest['base_sha']}\n"
            f"- BASE: {manifest['base_sha']}\n- HEAD: {manifest['head_sha']}\n- merge-base: {manifest['merge_base']}\n"
            f"- Gate: **{manifest['gate']}** — {clip(manifest['gate_reason'], 1000)}\n"
            f"- Level hint (advisory): {manifest['level_hint']['level']} — {'; '.join(manifest['level_hint']['reasons'])}\n"
            f"- Static: {clip(json.dumps(manifest['static_review'], ensure_ascii=False), 1800)}\n"
            '- 恢复建议：空 diff 请重新选择 BASE/HEAD；冲突请先解决并提交；static exit 2 请修复身份/契约后重采。\n'
            '- 未验证边界：静态拓扑不是调用绑定证明；未运行目标代码/CI，不代替 A3/A4 语义审查。\n'
            f"- 完整产物：{out / 'manifest.json'}；{out / 'diff.patch'}；{out / 'architecture.md'}；{out / 'topology.md'}；{out / 'neighborhood.md'}\n")
    sections = []
    for title, content, cap, artifact in [('[always:arch]', arch, 4200, 'architecture.md'),
                                        ('邻域拓扑', topo, 2000, 'topology.md'),
                                        ('新增/改名邻域 3 问目录证据', neighbors, 1000, 'neighborhood.md')]:
        if content:
            excerpt = clip(content, cap)
            suffix = f'\n[有序截断；完整原文：{out / artifact}]' if excerpt != content else ''
            sections.append(f'\n## {title}\n{excerpt}{suffix}\n')
    files = '\n'.join(f"- {r['status']} {r['path']}" for r in manifest['changed_files'])
    sections.append('\n## Changed files\n' + clip(files, 1200) + f'\n完整清单：{out / "manifest.json"}\n')
    result = core + ''.join(sections)
    if len(result.encode('utf-8')) > PACK_LIMIT:
        suffix = f'\n[总大小硬截断；完整区段：{out / "manifest.json"} 及上述原文文件]\n'
        result = clip(result, PACK_LIMIT - len(suffix.encode('utf-8'))) + suffix
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True, type=Path)
    parser.add_argument('--base', required=True)
    parser.add_argument('--head', default='HEAD')
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--mode', choices=['full', 'incremental'], default='full')
    parser.add_argument('--skip-static', action='store_true')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--repomap', type=Path, default=None,
                        help='Override repomap.py path (default: env ORCA_REPOMAP or sibling)')
    parser.add_argument('--static-python', type=Path, default=None,
                        help='Override analysis Python path (default: env STATIC_REVIEW_PYTHON)')
    parser.add_argument('--static-root', type=Path, default=None,
                        help='Override static-review skill root (default: env STATIC_REVIEW_ROOT)')
    args = parser.parse_args(argv)
    global REPOMAP, STATIC_PYTHON, STATIC_ROOT
    if args.repomap is not None:
        REPOMAP = args.repomap.expanduser()
    if args.static_python is not None:
        STATIC_PYTHON = args.static_python.expanduser()
    if args.static_root is not None:
        STATIC_ROOT = args.static_root.expanduser()
    repo, out = args.repo.expanduser().resolve(), args.out.expanduser().resolve()
    try:
        root = Path(text(git(repo, 'rev-parse', '--show-toplevel')).strip()).resolve()
        if out == root or root in out.parents:
            raise ValueError('--out must be outside the repository (read-only workspace)')
        repo = root
        base = text(git(repo, 'rev-parse', '--verify', '--end-of-options', args.base + '^{commit}')).strip()
        head = text(git(repo, 'rev-parse', '--verify', '--end-of-options', args.head + '^{commit}')).strip()
        merge = text(git(repo, 'merge-base', base, head)).strip()
        rows, stats = changed_files(repo, base, head)
        patch = git(repo, 'diff', '--no-ext-diff', '--no-textconv', '--binary', '-M', base, head, '--')
        gate, reason = 'PASS', 'snapshot accepted; semantic review still required'
        if not rows:
            gate, reason = 'REJECT_EMPTY', 'BASE..HEAD contains no changed files'
        elif ((args.head == 'HEAD' and git(repo, 'ls-files', '-u')) or
              re.search(rb'^[+ ]\s*(?:<<<<<<<|>>>>>>>)', patch, re.M)):
            gate, reason = 'REJECT_CONFLICT', 'unmerged index or conflict markers in HEAD diff'
        out.mkdir(parents=True, exist_ok=True)
        (out / 'diff.patch').write_bytes(patch)
        arch = topo = neighbors = ''
        static = {'status': 'skipped', 'reason': 'pre-entry gate rejected'}
        if gate == 'PASS':
            with tempfile.TemporaryDirectory(prefix='review-head-', dir=out) as tmp:
                source = Path(tmp)
                unsupported = snapshot(repo, head, source)
                arch, topo, neighbors = architecture(source, rows), topology(source, rows), neighborhood(source, rows)
                static = static_review(repo, source, out, base, head, rows, args.skip_static, unsupported)
            if static.get('exit_code') == 2:
                gate, reason = 'REJECT_STATIC_EXIT2', static['summary']
        for name, content in [('architecture.md', arch), ('topology.md', topo), ('neighborhood.md', neighbors)]:
            (out / name).write_text(content, encoding='utf-8')
        manifest = {'base_sha': base, 'head_sha': head, 'merge_base': merge, 'mode': args.mode,
                    'gate': gate, 'gate_reason': reason, 'level_hint': level_hint(rows, stats),
                    'stats': stats, 'changed_files': rows, 'static_review': static,
                    'artifacts': {n: str(out / n) for n in ('manifest.json', 'review-pack.md', 'diff.patch',
                                                         'architecture.md', 'topology.md', 'neighborhood.md')}}
        (out / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        (out / 'review-pack.md').write_text(render_pack(manifest, out, arch, topo, neighbors), encoding='utf-8')
        print(json.dumps(manifest, ensure_ascii=False) if args.json else f'{gate}: {out / "review-pack.md"}')
        return 0 if gate == 'PASS' else 2
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
