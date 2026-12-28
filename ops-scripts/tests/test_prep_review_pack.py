"""Real temporary Git snapshots; no third-party test dependencies."""
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ["ORCA_LOCAL_PROFILE"] = "/nonexistent/orca-local-profile.json"
SPEC = importlib.util.spec_from_file_location('prep_review_pack', Path(__file__).parents[1] / 'prep_review_pack.py')
pack = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pack)


class ReviewPackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.git('init', '-q')
        self.git('config', 'user.email', 'test@example.invalid')
        self.git('config', 'user.name', 'Review Pack Test')
        self.write('AGENTS.md', '[always:arch] preserve API\n')
        self.write('base.txt', 'base\n')
        self.commit()
        self.base = self.git('rev-parse', 'HEAD').strip()
        self.out = self.root / 'out'
        self.addCleanup(patch.stopall)
        patch.object(pack, 'REPOMAP', self.root / 'missing-repomap.py').start()

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.repo), *args], check=True,
                              capture_output=True, text=True, timeout=15).stdout

    def write(self, name, content):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')

    def commit(self):
        self.git('add', '.')
        self.git('commit', '-qm', 'snapshot')

    def build(self, skip=True, **kwargs):
        args = ['--repo', str(self.repo), '--base', self.base, '--out', str(self.out), '--json']
        if skip:
            args.append('--skip-static')
        for key, value in kwargs.items():
            args.extend(['--' + key, str(value)])
        with contextlib.redirect_stdout(io.StringIO()):
            rc = pack.main(args)
        return rc, json.loads((self.out / 'manifest.json').read_text())

    def test_levels_and_incremental(self):
        for name, lines, expected in [('small.txt', 1, 'L1'), ('feature.txt', 120, 'L2'), ('core/api.py', 1, 'L3')]:
            with self.subTest(expected=expected):
                self.write(name, 'x\n' * lines)
                self.commit()
                rc, result = self.build(mode='incremental')
                self.assertEqual((rc, result['gate'], result['level_hint']['level']), (0, 'PASS', expected))
                self.assertEqual(result['mode'], 'incremental')
                self.assertEqual(len(result['base_sha']), 40)
                self.assertEqual(result['merge_base'], self.base)
                self.base = self.git('rev-parse', 'HEAD').strip()

    def test_empty_and_conflict(self):
        rc, manifest = self.build()
        self.assertEqual((rc, manifest['gate']), (2, 'REJECT_EMPTY'))
        self.assertTrue((self.out / 'review-pack.md').is_file())
        self.write('broken.txt', '<<<<<<< ours\nx\n>>>>>>> theirs\n')
        self.commit()
        rc, manifest = self.build()
        self.assertEqual((rc, manifest['gate']), (2, 'REJECT_CONFLICT'))

    def test_unmerged_index_head_only(self):
        self.write('base.txt', 'changed\n'); self.commit()
        blob = self.git('rev-parse', 'HEAD:base.txt').strip()
        subprocess.run(['git', '-C', str(self.repo), 'update-index', '--index-info'],
                       input=f'0 {"0" * 40}\tbase.txt\n100644 {blob} 1\tbase.txt\n100644 {blob} 2\tbase.txt\n',
                       text=True, capture_output=True, check=True, timeout=15)
        rc, manifest = self.build()
        self.assertEqual((rc, manifest['gate']), (2, 'REJECT_CONFLICT'))
        rc, manifest = self.build(head=self.git('rev-parse', 'HEAD').strip())
        self.assertEqual((rc, manifest['gate']), (0, 'PASS'))

    def test_arch_neighbors_and_bound(self):
        self.write('AGENTS.md', ('规范' * 1000 + '\n') * 100)
        self.write('feature/AGENTS.md', 'feature contract\n')
        self.write('feature/test_new.py', 'def test_new():\n    pass\n')
        self.write('tests/AGENTS.md', 'test contract\n')
        self.write('utils/helper.py', 'def helper():\n    pass\n')
        self.write('common/base.py', 'def base():\n    pass\n')
        self.commit()
        rc, manifest = self.build()
        self.assertEqual(rc, 0)
        self.assertLessEqual((self.out / 'review-pack.md').stat().st_size, 12 * 1024)
        arch = (self.out / 'architecture.md').read_text()
        self.assertIn('100 lines; first ≤40', arch)
        self.assertIn('tests/AGENTS.md', arch)
        self.assertIn('feature contract', arch)
        neighbors = (self.out / 'neighborhood.md').read_text()
        self.assertIn('utils/', neighbors)
        self.assertIn('helper.py', neighbors)
        self.assertIn('common/', neighbors)
        self.assertEqual(manifest['stats']['added'], 5)
        self.assertEqual(manifest['stats']['modified'], 1)

    def test_rename_delete_and_unusual_filename(self):
        self.write('rename.txt', 'unchanged\n' * 10); self.commit()
        self.base = self.git('rev-parse', 'HEAD').strip()
        self.git('mv', 'rename.txt', 'odd\tname.txt')
        self.git('rm', 'base.txt'); self.commit()
        rc, manifest = self.build()
        self.assertEqual(rc, 0)
        self.assertEqual((manifest['stats']['renamed'], manifest['stats']['deleted']), (1, 1))
        renamed = next(r for r in manifest['changed_files'] if r['kind'] == 'renamed')
        self.assertEqual((renamed['added'], renamed['deleted']), (0, 0))
        self.assertIn('odd\tname.txt', (self.out / 'neighborhood.md').read_text())

    def test_snapshot_ignores_dirty_workspace_and_missing_map(self):
        self.write('module.py', 'def clean():\n    pass\n'); self.commit()
        self.write('AGENTS.md', 'dirty rule')
        self.write('module.py', '<<<<<<< dirty\n')
        rc, manifest = self.build()
        self.assertEqual((rc, manifest['gate']), (0, 'PASS'))
        self.assertNotIn('dirty', (self.out / 'architecture.md').read_text())
        self.assertIn('repomap.py missing', (self.out / 'topology.md').read_text())

    def test_static_exit_contract(self):
        self.write('module.py', 'def clean():\n    pass\n'); self.commit()
        skill = self.root / 'skill'
        for name in ('collect_evidence.py', 'mr_fact_card.py'):
            path = skill / 'scripts/diff' / name
            path.parent.mkdir(parents=True, exist_ok=True); path.touch()
        real_run = pack.run
        def fake_run(cmd, cwd, timeout=30):
            if any(str(skill) in str(arg) for arg in cmd):
                self.assertIn('-I', cmd); self.assertIn('-B', cmd)
                return subprocess.CompletedProcess(cmd, code, b'known evidence', b'')
            return real_run(cmd, cwd, timeout)
        with patch.object(pack, 'STATIC_ROOT', skill), patch.object(pack, 'STATIC_PYTHON', Path(sys.executable)), patch.object(pack, 'run', fake_run):
            for code in (0, 1, 2):
                with self.subTest(code=code):
                    rc, manifest = self.build(skip=False)
                    self.assertEqual(manifest['static_review']['exit_code'], code)
                    self.assertEqual(rc, 2 if code == 2 else 0)
                    self.assertEqual(manifest['gate'], 'REJECT_STATIC_EXIT2' if code == 2 else 'PASS')
                    if code == 1:
                        self.assertIn('仅部分静态证据，禁下负面结论', (self.out / 'review-pack.md').read_text())
        with patch.object(pack, 'STATIC_PYTHON', self.root / 'absent'):
            rc, manifest = self.build(skip=False)
            self.assertEqual((rc, manifest['static_review']['status']), (0, 'skipped'))

    def test_unsupported_symlink_scope(self):
        skill = self.root / 'skill'
        for name in ('collect_evidence.py', 'mr_fact_card.py'):
            path = skill / 'scripts/diff' / name
            path.parent.mkdir(parents=True, exist_ok=True); path.touch()
        (self.repo / 'ext').mkdir()
        (self.repo / 'ext/link').symlink_to('../AGENTS.md')
        self.write('ext/dir_to_link/a.py', 'x = 1\n')
        self.commit()
        self.base = self.git('rev-parse', 'HEAD').strip()
        with patch.object(pack, 'STATIC_ROOT', skill), patch.object(pack, 'STATIC_PYTHON', Path(sys.executable)):
            # 1) Untouched baseline symlink + sibling prefix non-match -> PASS with skipped static_review
            self.write('ext/link_v2/mod.py', 'def f():\n    return 1\n'); self.commit()
            rc, manifest = self.build(skip=False)
            self.assertEqual((rc, manifest['gate'], manifest['static_review']['status']), (0, 'PASS', 'skipped'))
            self.assertEqual(manifest['static_review']['skipped_unsupported'], ['ext/link'])
            self.assertIn('ext/link', (self.out / 'review-pack.md').read_text())
            # 2) Direct symlink added in diff -> REJECT_STATIC_EXIT2
            self.base = self.git('rev-parse', 'HEAD').strip()
            (self.repo / 'bad.py').symlink_to('ext/link_v2/mod.py'); self.commit()
            rc, manifest = self.build(skip=False)
            self.assertEqual((rc, manifest['gate'], manifest['static_review']['exit_code']), (2, 'REJECT_STATIC_EXIT2', 2))
            self.assertIn('bad.py', manifest['gate_reason'])
            # 3) Parent dir replaced by symlink while child .py deleted -> REJECT_STATIC_EXIT2
            self.git('rm', 'bad.py'); self.commit()
            self.base = self.git('rev-parse', 'HEAD').strip()
            self.git('rm', 'ext/dir_to_link/a.py')
            (self.repo / 'ext/dir_to_link').symlink_to('../AGENTS.md'); self.commit()
            rc, manifest = self.build(skip=False)
            self.assertEqual((rc, manifest['gate'], manifest['static_review']['exit_code']), (2, 'REJECT_STATIC_EXIT2', 2))
            self.assertIn('ext/dir_to_link', manifest['gate_reason'])

    def test_repomap_timeout_and_failure(self):
        self.write('module.py', 'def clean():\n    pass\n'); self.commit()
        script = self.root / 'map.py'; script.touch()
        real_run = pack.run
        with patch.object(pack, 'REPOMAP', script):
            for failure in (subprocess.TimeoutExpired('map', 20), subprocess.CompletedProcess([], 1, b'', b'map failed')):
                def fake_run(cmd, cwd, timeout=30):
                    if script in cmd:
                        if isinstance(failure, Exception):
                            raise failure
                        return failure
                    return real_run(cmd, cwd, timeout)
                with self.subTest(failure=type(failure).__name__), patch.object(pack, 'run', fake_run):
                    rc, manifest = self.build()
                    self.assertEqual((rc, manifest['gate']), (0, 'PASS'))
                    self.assertTrue((self.out / 'topology.md').read_text())


if __name__ == '__main__':
    unittest.main()
