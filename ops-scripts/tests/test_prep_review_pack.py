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
pack = importlib.util.module_from_spec(SPEC); SPEC.loader.exec_module(pack)


class ReviewPackTests(unittest.TestCase):
    TRIAGE_ENV = {'ORCA_TRIAGE_BASE_URL': 'http://127.0.0.1:9',
                  'ORCA_TRIAGE_API_KEY': 'test-key', 'ORCA_TRIAGE_MODEL': 'test-model'}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name); self.addCleanup(patch.stopall)
        patch.object(pack, 'REPOMAP', self.root / 'missing-repomap.py').start()
        self.fresh_repo('repo')
        self.write('AGENTS.md', '[always:arch] preserve API\n'); self.commit()
        self.base = self.git('rev-parse', 'HEAD').strip()

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.repo), *args], check=True, capture_output=True, text=True, timeout=15).stdout

    def write(self, name, content):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')

    def commit(self):
        self.git('add', '.'); self.git('commit', '-qm', 'snapshot')

    def build(self, *extra, skip=True):
        args = ['--repo', str(self.repo), '--base', self.base, '--out', str(self.out),
                '--json', '--disagreement-log', str(self.log), *extra]
        if skip: args.append('--skip-static')
        with contextlib.redirect_stdout(io.StringIO()): rc = pack.main(args)
        return rc, json.loads((self.out / 'manifest.json').read_text())

    def fresh_repo(self, name):
        self.repo = self.root / name; self.repo.mkdir()
        self.out = self.root / f'{name}-out'; self.log = self.root / f'{name}-log.jsonl'
        self.git('init', '-q')
        self.git('config', 'user.email', 'test@example.invalid'); self.git('config', 'user.name', 'Review Pack Test')
        self.write('base.txt', 'base\n'); self.commit()
        self.base = self.git('rev-parse', 'HEAD').strip()

    @staticmethod
    def fake_response(level='L0', triggers=None):
        return {'content': [{'type': 'text', 'text': json.dumps({'level': level, 'triggers': triggers or [], 'reason': 'test'})}]}

    def test_max_level_ignores_none_and_empty(self):
        self.assertEqual(pack.max_level(None, '', 'L1', 'L3', 'L0'), 'L3')

    def test_empty_diff_and_gate0_render(self):
        rc, m = self.build('--no-triage')
        self.assertEqual((rc, m['gate'], m['level'], m['skip_llm_review']),
                         (2, 'REJECT_EMPTY', 'no_code_diff', True))
        self.assertEqual((m['dpsk_level'], m['dpsk_votes'], m['dpsk_reason']),
                         (None, [], 'skipped: gate REJECT_EMPTY'))
        self.assertNotIn('## 〇、方案合理性前置闸门', (self.out / 'review-pack.md').read_text())

    def test_test_only_floor_and_no_downgrade(self):
        self.write('tests/batch_processor_test.cc', 'int test() { return 1; }\n')
        self.commit()
        rc, m = self.build('--no-triage')
        self.assertEqual((rc, m['gate'], m['code_floor'], m['level'], m['skip_llm_review']),
                         (0, 'PASS', 'L1', 'L1', False))
        with patch.dict('os.environ', self.TRIAGE_ENV, clear=False), patch.object(pack, '_call_triage_api', return_value=self.fake_response('L0')):
            rc, m = self.build()
        self.assertEqual((m['dpsk_level'], m['level'], len(m['dpsk_votes'])), ('L0', 'L1', 3))

    def test_keyword_scan_and_comment_exclusion(self):
        self.write('src/batch_processor.cc',
                   'void f() {\n  std::mutex m;\n  std::lock_guard<std::mutex> g(m);\n}\n')
        self.commit()
        rc, m = self.build('--no-triage')
        self.assertEqual((m['code_floor'], m['keyword_level'], m['level']), ('L0', 'L3', 'L3'))
        self.assertTrue(any('batch_processor.cc: std::mutex' in hit for hit in m['keyword_hits']))
        self.assertLessEqual(len(m['keyword_hits']), 10)
        self.base = self.git('rev-parse', 'HEAD').strip()
        self.write('src/notes.py', '# std::mutex in comment\nx = 1\n')
        self.commit()
        rc, m = self.build('--no-triage')
        self.assertEqual(m['keyword_level'], 'L0')

    def test_f01_exact_diff_header(self):
        self.write('foo.py', 'x = 1\n')
        self.write('tests/sub/foo.py', 'import threading\n')
        self.commit()
        self.base = self.git('rev-parse', 'HEAD').strip()
        self.write('foo.py', 'x = 2\n')
        self.write('tests/sub/foo.py', 'import threading\nlock = threading.Lock()\n')
        self.commit()
        rc, m = self.build('--no-triage')
        self.assertEqual((m['code_floor'], m['keyword_level'], m['level']), ('L1', 'L0', 'L1'))
        self.base = self.git('rev-parse', 'HEAD').strip()
        for name in ('src/tab\tname.py', 'src/并发.py'):
            self.write(name, 'import threading\nlock = threading.Lock()\n')
        self.write('src/old_mod.py', 'import threading\nlock = threading.Lock()\nvalue = 1\n')
        self.git('config', 'core.quotePath', 'true')
        self.commit()
        self.base = self.git('rev-parse', 'HEAD').strip()
        for name, extra in (('src/tab\tname.py', 'lock2'), ('src/并发.py', 'lock3')):
            self.write(name, f'import threading\nlock = threading.Lock()\n{extra} = threading.Lock()\n')
        self.write('docs/old_mod.md', 'import threading\nlock = threading.Lock()\nvalue = 2\nlock2 = threading.Lock()\n')
        (self.repo / 'src/old_mod.py').unlink()
        self.commit()
        rc, m = self.build('--no-triage')
        self.assertEqual(m['keyword_level'], 'L3')
        for needle in ('tab', '并发.py', 'old_mod.md'):
            self.assertTrue(any(needle in hit for hit in m['keyword_hits']), needle)

    def test_f02_default_log_outside_repo_and_repo_guard(self):
        env = {k: v for k, v in pack.os.environ.items() if k != 'ORCA_TRIAGE_DISAGREEMENT_LOG'}
        args = type('Args', (), {'disagreement_log': None})()
        with patch.object(pack, '_CFG', {}), patch.object(pack.os, 'environ', env), \
                patch.object(Path, 'home', return_value=self.root):
            self.assertEqual(pack.resolve_disagreement_log(args),
                             self.root / '.orca' / 'state' / 'triage_disagreements.jsonl')
        self.write('src/worker_cache.py', 'CACHE = {}\n\ndef put(k, v):\n    CACHE[k] = v\n')
        self.commit()
        repo_log = self.repo / 'nested' / 'disagreements.jsonl'
        with patch.dict('os.environ', self.TRIAGE_ENV, clear=False), patch.object(pack, '_call_triage_api', return_value=self.fake_response('L2', ['shared dict'])):
            rc, m = self.build('--disagreement-log', str(repo_log))
        self.assertTrue(m['disagreement'])
        self.assertFalse(repo_log.exists())

    def test_f03_chmod_only_not_no_code_diff(self):
        self.write('scripts/audit-public-safety.py', 'print("ok")\n')
        path = self.repo / 'scripts/audit-public-safety.py'; path.chmod(0o755); self.commit()
        self.base = self.git('rev-parse', 'HEAD').strip()
        path.chmod(0o644); self.commit()
        rc, m = self.build('--no-triage', '--min-level', 'L2')
        self.assertEqual(m['gate'], 'PASS')
        self.assertEqual((m['code_floor'], m['level'], m['skip_llm_review']), ('L3', 'L3', False))

    def test_f04_script_executable_help(self):
        result = subprocess.run([str(Path(__file__).parents[1] / 'prep_review_pack.py'), '--help'], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0)

    def test_f05_gate_reject_skips_triage_and_log(self):
        for name, gate in (('conflict', 'REJECT_CONFLICT'), ('empty', 'REJECT_EMPTY')):
            self.fresh_repo(f'gate-{name}')
            if name == 'conflict':
                self.write('broken.txt', '<<<<<<< ours\nx\n>>>>>>> theirs\n'); self.commit()
            with patch.dict('os.environ', self.TRIAGE_ENV, clear=False), patch.object(pack, '_call_triage_api', return_value=self.fake_response('L0')) as api:
                rc, m = self.build()
            self.assertEqual((m['gate'], api.call_count, m['dpsk_reason'], self.log.exists()),
                             (gate, 0, f'skipped: gate {gate}', False))
        self.fresh_repo('static'); self.write('base.txt', 'changed\n'); self.commit()
        for code, gate, calls in ((0, 'PASS', 3), (1, 'PASS', 3), (2, 'REJECT_STATIC_EXIT2', 0)):
            with patch.object(pack, 'static_review', return_value={'exit_code': code, 'summary': 'test'}), patch.dict('os.environ', self.TRIAGE_ENV, clear=False), patch.object(pack, '_call_triage_api', return_value=self.fake_response('L0')) as api:
                rc, m = self.build(skip=False)
            self.assertEqual((m['gate'], api.call_count, len(m['dpsk_votes'])), (gate, calls, calls))
            if code == 2:
                self.assertEqual((m['dpsk_reason'], self.log.exists()), ('skipped: gate REJECT_STATIC_EXIT2', False))
        self.fresh_repo('unmerged'); self.write('base.txt', 'changed\n'); self.commit()
        head = self.git('rev-parse', 'HEAD').strip(); blob = self.git('rev-parse', 'HEAD:base.txt').strip()
        info = ''.join(f'100644 {blob} {stage}\tbase.txt\n' for stage in (1, 2, 3))
        subprocess.run(['git', '-C', str(self.repo), 'update-index', '--index-info'], input=info,
                       text=True, capture_output=True, check=True, timeout=15)
        self.assertTrue(self.git('ls-files', '-u'))
        with patch.dict('os.environ', self.TRIAGE_ENV, clear=False), patch.object(pack, '_call_triage_api', return_value=self.fake_response('L0')) as api:
            rc, m = self.build('--head', head)
            self.assertEqual((m['gate'], api.call_count), ('PASS', 3))
            rc, m = self.build()
            self.assertEqual((m['gate'], api.call_count, m['dpsk_reason']),
                             ('REJECT_CONFLICT', 3, 'skipped: gate REJECT_CONFLICT'))
        self.assertFalse(self.log.exists())

    def test_fallback_conservative_floor(self):
        self.write('README.md', 'docs\n' * 10)
        self.commit()
        with patch.dict('os.environ', self.TRIAGE_ENV, clear=False):
            rc, m = self.build('--triage-timeout', '0.05')
        self.assertTrue(m['triage_fallback'])
        self.assertEqual((m['dpsk_level'], m['level'], len(m['dpsk_votes'])), (None, 'L1', 1))
        self.assertIsNone(m['dpsk_votes'][0]['level'])
        self.assertIn('error', m['dpsk_votes'][0])
        self.base = self.git('rev-parse', 'HEAD').strip()
        self.write('src/widget.py', 'def value():\n    return 1\n')
        self.commit()
        with patch.dict('os.environ', self.TRIAGE_ENV, clear=False):
            rc, m = self.build('--triage-timeout', '0.05')
        self.assertTrue(m['triage_fallback'])
        self.assertEqual((m['level'], len(m['dpsk_votes'])), ('L2', 3))

    def test_only_up_min_level_and_level_alias(self):
        self.write('README.md', 'docs\n' * 10)
        self.commit()
        rc, m = self.build('--no-triage')
        self.assertEqual((m['code_floor'], m['level'], m['skip_llm_review']), ('L0', 'L0', False))
        self.assertEqual(m['seat_plan'], pack.SEAT_PLAN['L0'])
        rc, m = self.build('--no-triage', '--min-level', 'L2')
        self.assertEqual((m['min_level'], m['level'], m['seat_plan']), ('L2', 'L2', pack.SEAT_PLAN['L2']))
        rc, m = self.build('--no-triage', '--level', 'L3')
        self.assertEqual((m['min_level'], m['level']), ('L3', 'L3'))
        self.base = self.git('rev-parse', 'HEAD').strip()
        self.write('tests/sample_test.py', 'def test_ok():\n    assert True\n')
        self.commit()
        rc, m = self.build('--no-triage', '--level', 'L0')
        self.assertEqual((m['code_floor'], m['level']), ('L1', 'L1'))

    def test_disagreement_log_and_three_votes(self):
        self.write('src/worker_cache.py', 'CACHE = {}\n\ndef put(k, v):\n    CACHE[k] = v\n')
        self.commit()
        with patch.dict('os.environ', self.TRIAGE_ENV, clear=False), patch.object(pack, '_call_triage_api', return_value=self.fake_response('L2', ['shared dict'])):
            rc, m = self.build()
        self.assertEqual((m['code_floor'], m['keyword_level'], m['dpsk_level'], m['level'], m['disagreement']),
                         ('L0', 'L0', 'L2', 'L2', True))
        self.assertEqual(len(m['dpsk_votes']), 3)
        self.assertTrue(all(v['level'] == 'L2' for v in m['dpsk_votes']))
        lines = self.log.read_text().strip().splitlines()
        self.assertEqual(len(lines), 1)
        record = json.loads(lines[0])
        for key in ('ts', 'repo', 'base', 'head', 'code_floor', 'keyword_level', 'keyword_hits',
                    'dpsk_level', 'dpsk_triggers', 'dpsk_reason', 'dpsk_votes', 'final_level', 'files'):
            self.assertIn(key, record)
        self.assertEqual(record['dpsk_votes'], m['dpsk_votes'])

    def test_gate0_anchor_top_and_no_duplicate(self):
        protocol = self.root / 'protocol.md'
        protocol.write_text(
            '<!-- review:gate0:start -->\n## 〇、方案合理性前置闸门（Gate 0，由外向内第一性原理）\n'
            'Gate 0: PASS | REJECT_DESIGN\n<!-- review:gate0:end -->\n'
            + ''.join(f'<!-- review:{name}:start -->\n{name}\n<!-- review:{name}:end -->\n'
                      for name in ('common', 'subjects', 'a3', 'tiers', 'matrix', 'discipline')), encoding='utf-8')
        self.write('src/widget.py', 'def value():\n    return 1\n')
        self.commit()
        rc, m = self.build('--no-triage', '--role', 'a3', '--protocol-file', str(protocol))
        self.assertFalse(m['protocol']['degraded'])
        text = (self.out / 'review-pack.md').read_text()
        heading = '## 〇、方案合理性前置闸门（Gate 0，由外向内第一性原理）'
        self.assertEqual(text.count(heading), 1)
        self.assertIn('Gate 0: PASS | REJECT_DESIGN', text)
        self.assertLess(text.index('# A0 Review Pack'), text.index(heading))
        self.assertLess(text.index(heading), text.index('## Protocol Sections'))
        missing = self.root / 'missing-gate0.md'
        missing.write_text('<!-- review:common:start -->\ncommon\n<!-- review:common:end -->\n', encoding='utf-8')
        rc, m = self.build('--no-triage', '--role', 'a3', '--protocol-file', str(missing))
        self.assertTrue(m['protocol']['degraded'])
        self.assertIn('gate0', m['protocol']['missing_anchors'])
        self.assertIn('协议原文缺失：锚点 gate0', (self.out / 'review-pack.md').read_text())

    def test_snapshot_reads_head_not_worktree(self):
        self.write('module.py', 'def clean():\n    pass\n')
        self.commit()
        self.write('AGENTS.md', 'dirty rule')
        self.write('module.py', '<<<<<<< dirty\n')
        rc, m = self.build('--no-triage')
        self.assertEqual((rc, m['gate']), (0, 'PASS'))
        self.assertNotIn('dirty', (self.out / 'architecture.md').read_text())


if __name__ == '__main__':
    unittest.main()
