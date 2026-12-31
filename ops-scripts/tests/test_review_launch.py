"""Public contract regressions for review_launch generated worker specs."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
REVIEW_LAUNCH = SCRIPTS / 'review_launch.py'
PREP = SCRIPTS / 'prep_review_pack.py'
ANCHORS = ('common', 'subjects', 'a3', 'a4', 'tiers', 'l1', 'matrix', 'discipline')
PROTOCOL = ''.join(f'<!-- review:{name}:start -->\n{name}\n<!-- review:{name}:end -->\n' for name in ANCHORS)
SENSITIVE_ENV = ('ANTHROPIC_BASE_URL', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_API_KEY',
                 'ANTHROPIC_SMALL_FAST_MODEL', 'ANTHROPIC_DEFAULT_HAIKU_MODEL',
                 'ORCA_TRIAGE_BASE_URL', 'ORCA_TRIAGE_API_KEY', 'ORCA_TRIAGE_MODEL',
                 'ORCA_TRIAGE_DISAGREEMENT_LOG')


class ReviewLaunchTemplateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / 'home'
        self.home.mkdir()
        self.protocol = self.root / 'protocol.md'
        self.protocol.write_text(PROTOCOL, encoding='utf-8')
        self.repo = self.root / 'plain_repo'
        self.repo.mkdir()
        self.git('init', '-q')
        self.git('config', 'user.email', 'test@example.invalid')
        self.git('config', 'user.name', 'Review Launch Test')
        (self.repo / 'README.md').write_text('base\n', encoding='utf-8')
        self.git('add', '-A')
        self.git('commit', '-qm', 'base')
        self.base = self.git('rev-parse', 'HEAD').strip()
        (self.repo / 'README.md').write_text('changed\n', encoding='utf-8')
        self.git('add', '-A')
        self.git('commit', '-qm', 'head')
        self.head = self.git('rev-parse', 'HEAD').strip()
        env = dict(os.environ)
        env.update({key: '' for key in SENSITIVE_ENV})
        env.update({
            'HOME': str(self.home),
            'ORCA_PREP_SCRIPT': str(PREP),
            'ORCA_REVIEW_DISPATCHES': str(self.root / 'review_dispatches.json'),
            'ORCA_LOCAL_PROFILE': str(self.root / 'missing-local-profile.json'),
            'ORCA_REVIEW_PROTOCOL': str(self.protocol),
            'ORCA_REALITY_PROFILE': str(self.root / 'missing-reality-profile.md'),
            'ORCA_REPOMAP': str(self.root / 'missing-repomap.py'),
            'STATIC_REVIEW_PYTHON': str(self.root / 'missing-static-python'),
            'STATIC_REVIEW_ROOT': str(self.root / 'missing-static-root'),
            'ORCA_PREP_SHADOW_DISABLE': '1',
            'ORCA_PREP_V2_SCENARIOS': 'none',
            'ORCA_A1_PREP_MODE': 'off',
        })
        self.env = env
        self.smoke_cmd = "python3 -c \"import pathlib; assert pathlib.Path('README.md').read_text().strip() == 'changed'\""

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.repo), *args], check=True,
                              capture_output=True, text=True, timeout=20).stdout

    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(REVIEW_LAUNCH), *args], env=self.env,
                              capture_output=True, text=True, timeout=120)

    def assert_guard_top(self, spec_path, out_dir, role_line):
        text = Path(spec_path).read_text(encoding='utf-8')
        lines = text.splitlines()
        self.assertIn('禁止重跑整包 `git diff` / `git show`', lines[0])
        self.assertIn('`review_bundle*.md`', lines[0])
        self.assertIn('`diff.patch`', lines[0])
        self.assertIn('`a1-brief.md`', lines[0])
        self.assertIn('`Read`', lines[0])
        self.assertIn('offset/limit', lines[0])
        self.assertTrue(lines[1].startswith('实际证据路径：'))
        self.assertIn('review_bundle=', lines[1])
        self.assertIn('a1-brief=', lines[1])
        self.assertIn(f'diff=`{out_dir}/diff.patch`', lines[1])
        self.assertTrue(lines[2].startswith('纯只读审查'))
        self.assertIn(role_line, text)
        self.assertIn('Review pack:', text)

    def test_start_r1_a4_generated_spec_starts_with_diff_rerun_guard(self):
        out = self.root / 'out-r1-a4'
        proc = self.run_cli('start', '--repo', str(self.repo), '--base', self.base,
                            '--head', self.head, '--out', str(out), '--worktree', str(self.repo),
                            '--scope', 'medium', '--min-level', 'L1', '--round', '1',
                            '--dry-run', '--a1-prep', 'off', '--smoke-cmd', self.smoke_cmd)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn('[smoke-gate][OK]', proc.stdout)
        self.assertIn('DRY-RUN:', proc.stdout)
        self.assertIn('orchestration worker-start', proc.stdout)
        spec = out / 'spec-r1-a4-0.md'
        self.assertTrue(spec.is_file())
        self.assert_guard_top(spec, out, 'Round: R1; role: a4; scope: medium')

    def test_start_r1_a3_generated_spec_starts_with_diff_rerun_guard(self):
        out = self.root / 'out-r1-a3'
        proc = self.run_cli('start', '--repo', str(self.repo), '--base', self.base,
                            '--head', self.head, '--out', str(out), '--worktree', str(self.repo),
                            '--scope', 'medium', '--min-level', 'L2', '--round', '1',
                            '--dry-run', '--a1-prep', 'off', '--smoke-cmd', self.smoke_cmd)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn('DRY-RUN:', proc.stdout)
        self.assertIn('orchestration worker-start', proc.stdout)
        spec = out / 'spec-r1-a3-0.md'
        self.assertTrue(spec.is_file())
        self.assert_guard_top(spec, out, 'Round: R1; role: a3; scope: medium')

    def test_start_r1_smoke_gate_blocks_before_prep_on_failing_smoke_cmd(self):
        out = self.root / 'out-smoke-block'
        proc = self.run_cli('start', '--repo', str(self.repo), '--base', self.base,
                            '--head', self.head, '--out', str(out), '--worktree', str(self.repo),
                            '--scope', 'small', '--round', '1', '--dry-run',
                            '--smoke-cmd', "python3 -c \"raise SystemExit(7)\"")
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn('[smoke-gate][BLOCK] smoke-cmd rc=7', proc.stderr)
        self.assertFalse((out / 'review-pack.md').exists())
        self.assertFalse(list(out.glob('spec-r1-*.md')))
        evidence = json.loads((out / 'smoke_evidence.json').read_text(encoding='utf-8'))
        self.assertEqual(evidence['exit_code'], 7)
        self.assertEqual(evidence['head_sha'], self.head)

    def test_start_r2_plus_generated_spec_and_verify_spec_keep_guard(self):
        prev = self.root / 'out-r1-prev'
        first = self.run_cli('start', '--repo', str(self.repo), '--base', self.base,
                             '--head', self.head, '--out', str(prev), '--worktree', str(self.repo),
                             '--scope', 'medium', '--min-level', 'L1', '--round', '1',
                             '--dry-run', '--a1-prep', 'off', '--no-smoke-gate')
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        (prev / 'verdict.json').write_text(json.dumps(
            {'p0': 1, 'p1': 0, 'blocking': True, 'p2_count': 0, 'summary': 'blocking'}), encoding='utf-8')
        out_r2 = self.root / 'out-r2'
        proc = self.run_cli('start', '--repo', str(self.repo), '--base', self.base,
                            '--head', self.head, '--out', str(out_r2), '--worktree', str(self.repo),
                            '--scope', 'medium', '--min-level', 'L1', '--round', '2',
                            '--prev-pack', str(prev), '--dry-run', '--a1-prep', 'off',
                            '--smoke-cmd', self.smoke_cmd)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn('DRY-RUN:', proc.stdout)
        self.assertIn('orchestration worker-start', proc.stdout)
        spec_r2 = out_r2 / 'spec-r2-a4-0.md'
        self.assertTrue(spec_r2.is_file())
        self.assert_guard_top(spec_r2, out_r2, 'Round: R2; role: a4; scope: medium')

        findings = self.root / 'findings.md'
        findings.write_text('P1 issue\n', encoding='utf-8')
        verify = self.run_cli('verify', '--pack', str(prev), '--findings', str(findings),
                              '--worktree', str(self.repo), '--round', '2', '--dry-run')
        self.assertEqual(verify.returncode, 0, verify.stdout + verify.stderr)
        self.assertIn('DRY-RUN:', verify.stdout)
        self.assertIn('orchestration worker-start', verify.stdout)
        spec_verify = prev / 'spec-verify-r2.md'
        self.assertTrue(spec_verify.is_file())
        self.assert_guard_top(spec_verify, prev, 'Round: R2; role: a4 (verify); scope: medium')


if __name__ == '__main__':
    unittest.main()
