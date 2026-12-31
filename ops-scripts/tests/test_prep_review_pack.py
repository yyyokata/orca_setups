"""Real temporary Git repos for A/B routing; mocks only at token/triage boundary."""
import contextlib
import http.server
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ["ORCA_LOCAL_PROFILE"] = "/nonexistent/orca-local-profile.json"
SPEC = importlib.util.spec_from_file_location('prep_review_pack', Path(__file__).parents[1] / 'prep_review_pack.py')
pack = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pack)

ANCHORS = ('common', 'subjects', 'a3', 'a4', 'tiers', 'l1', 'matrix', 'discipline')
PROTOCOL = ''.join(f'<!-- review:{name}:start -->\n{name}\n<!-- review:{name}:end -->\n' for name in ANCHORS)
SENSITIVE_ENV = ('ANTHROPIC_BASE_URL', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_API_KEY',
                 'ANTHROPIC_SMALL_FAST_MODEL', 'ANTHROPIC_DEFAULT_HAIKU_MODEL',
                 'ORCA_TRIAGE_BASE_URL', 'ORCA_TRIAGE_API_KEY', 'ORCA_TRIAGE_MODEL',
                 'ORCA_TRIAGE_DISAGREEMENT_LOG')


class RoutingAndGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / 'home'
        self.home.mkdir()
        self.protocol = self.root / 'protocol.md'
        self.protocol.write_text(PROTOCOL, encoding='utf-8')
        env = {key: '' for key in SENSITIVE_ENV}
        env.update({
            'HOME': str(self.home),
            'ORCA_LOCAL_PROFILE': str(self.root / 'missing-local-profile.json'),
            'ORCA_REVIEW_PROTOCOL': str(self.protocol),
            'ORCA_REALITY_PROFILE': str(self.root / 'missing-reality-profile.md'),
            'ORCA_REPOMAP': str(self.root / 'missing-repomap.py'),
            'STATIC_REVIEW_PYTHON': str(self.root / 'missing-static-python'),
            'STATIC_REVIEW_ROOT': str(self.root / 'missing-static-root'),
            'ORCA_PREP_SHADOW_DISABLE': '1',
        })
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, env, clear=False).start()
        patch.dict(pack._CFG, {}, clear=True).start()
        patch.object(pack, 'PROFILE_SECTIONS', {}).start()
        patch.object(pack, 'PROFILE_MATCHERS', []).start()
        patch.object(pack, 'L3_PATH_PATTERNS', ()).start()
        patch.object(pack, 'PROTOCOL_FILE', self.protocol).start()
        patch.object(pack, 'REALITY_PROFILE_FILE', self.root / 'missing-reality-profile.md').start()
        patch.object(pack, 'REPOMAP', self.root / 'missing-repomap.py').start()
        pack._V2_MODULE_CACHE.clear()
        self.addCleanup(pack._V2_MODULE_CACHE.clear)

    def git(self, repo, *args, input_text=None):
        return subprocess.run(['git', '-C', str(repo), *args], check=True, input=input_text,
                              capture_output=True, text=True, timeout=20).stdout

    def write(self, repo, name, content):
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')

    def commit(self, repo, message='snapshot'):
        self.git(repo, 'add', '-A')
        self.git(repo, 'commit', '-qm', message)
        return self.git(repo, 'rev-parse', 'HEAD').strip()

    def make_repo(self, name='plain_repo', initial=None):
        repo = self.root / name
        repo.mkdir(parents=True)
        self.git(repo, 'init', '-q')
        self.git(repo, 'config', 'user.email', 'test@example.invalid')
        self.git(repo, 'config', 'user.name', 'Review Pack Test')
        for path, content in (initial or {'base.txt': 'base\n'}).items():
            self.write(repo, path, content)
        return repo, self.commit(repo, 'base')

    def run_pack(self, repo, base, out_name, *extra, skip_static=True):
        out = self.root / 'out' / out_name
        argv = ['--repo', str(repo), '--base', base, '--out', str(out), '--json']
        if skip_static:
            argv.append('--skip-static')
        argv += [str(item) for item in extra]
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(sys, 'argv', ['prep_review_pack.py', *argv]):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                rc = pack.main(argv)
        manifest_path = out / 'manifest.json'
        manifest = json.loads(manifest_path.read_text(encoding='utf-8')) if manifest_path.is_file() else None
        return rc, manifest, out, stdout.getvalue(), stderr.getvalue()

    @contextlib.contextmanager
    def env_scenarios(self, value):
        old = os.environ.get('ORCA_PREP_V2_SCENARIOS')
        if value is None:
            os.environ.pop('ORCA_PREP_V2_SCENARIOS', None)
        else:
            os.environ['ORCA_PREP_V2_SCENARIOS'] = value
        try:
            yield
        finally:
            if old is None:
                os.environ.pop('ORCA_PREP_V2_SCENARIOS', None)
            else:
                os.environ['ORCA_PREP_V2_SCENARIOS'] = old

    def mock_triage(self, level, scenario='ops/bridge', calls=None):
        v2 = pack._load_v2_module()

        def fake(repo, base, head, rows, floor, args, keyword_hints, scenario_arg):
            if calls is not None:
                calls.append({'repo': repo, 'base': base, 'head': head, 'rows': rows, 'floor': floor,
                              'args': args, 'keyword_hints': keyword_hints, 'scenario': scenario_arg})
            result = v2._skipped_triage('mocked triage', scenario_arg)
            result.update(called=True, dpsk_votes=[{'level': level, 'triggers': [], 'reason': 'mocked'}] * 3,
                          dpsk_level=level, dpsk_median_level=level, dpsk_reason='mocked')
            return result
        return fake

    def test_v2_enabled_scenarios_env_profile_contract(self):
        cases = [
            (None, None, {'ops/bridge'}),
            (None, [], set()),
            (None, ['Torch', 'skills', ''], {'torch', 'skills'}),
            ('', ['torch'], set()),
            ('0', ['torch'], set()),
            ('OFF', None, set()),
            ('False', None, set()),
            ('None', None, set()),
            ('all', ['torch'], {'*'}),
            ('*', None, {'*'}),
            ('OPS/Bridge, torch', ['skills'], {'ops/bridge', 'torch'}),
        ]
        for env_value, cfg, expected in cases:
            with self.subTest(env=env_value, cfg=cfg):
                with self.env_scenarios(env_value), patch.dict(pack._CFG, {'v2_scenarios': cfg} if cfg is not None else {}, clear=True):
                    self.assertEqual(pack._v2_enabled_scenarios(), expected)
        # Real ORCA_LOCAL_PROFILE path loading: missing default, explicit empty disables, env overrides empty.
        for label, payload, expected in (
            ('missing', {'prep_review_pack': {}}, {'ops/bridge'}),
            ('nonempty', {'prep_review_pack': {'v2_scenarios': ['Skills']}}, {'skills'}),
            ('empty', {'prep_review_pack': {'v2_scenarios': []}}, set()),
        ):
            profile = self.root / f'profile-{label}.json'
            profile.write_text(json.dumps(payload), encoding='utf-8')
            with self.env_scenarios(None), patch.dict(os.environ, {'ORCA_LOCAL_PROFILE': str(profile)}):
                fresh_spec = importlib.util.spec_from_file_location(f'pack_profile_probe_{label}', pack.__file__)
                fresh = importlib.util.module_from_spec(fresh_spec)
                fresh_spec.loader.exec_module(fresh)
                self.assertEqual(fresh._v2_enabled_scenarios(), expected)
                if label == 'empty':
                    with self.env_scenarios('ops/bridge'):
                        self.assertEqual(fresh._v2_enabled_scenarios(), {'ops/bridge'})
                    with self.env_scenarios('off'):
                        self.assertEqual(fresh._v2_enabled_scenarios(), set())

    def test_b_line_bloat_gate_and_overrides(self):
        repo, base = self.make_repo('orca_setups')
        self.write(repo, 'ops/tool.py', 'x = 1\n' * 260)
        self.commit(repo)
        v2 = pack._load_v2_module()
        calls = []
        sentinel = self.mock_triage('L1', calls=calls)

        def no_call(*_a, **_k):
            raise AssertionError('must not run before pre-entry gate PASS')
        with patch.object(v2, 'run_dpsk_triage', side_effect=no_call), \
                patch.object(pack, 'snapshot', side_effect=no_call), \
                patch.object(pack, 'static_review', side_effect=no_call), \
                patch.object(pack, 'build_review_bundle', side_effect=no_call):
            rc, manifest, out, _, _ = self.run_pack(repo, base, 'bloat', '--scope', 'small')
        self.assertEqual((rc, manifest['gate'], manifest['effective_level'], manifest['final_level']), (2, 'REJECT_BLOAT', None, None))
        self.assertEqual((manifest['net_prod'], manifest['effective_max_net'], manifest['no_bloat_gate']), (260, 250, False))
        self.assertTrue(manifest['skip_llm_review'])
        self.assertEqual(manifest['bundle_parts'], [])
        self.assertFalse((out / 'review_bundle.md').exists())
        self.assertTrue((out / 'review-pack.md').is_file())
        self.assertEqual(calls, [])

        with patch.object(v2, 'run_dpsk_triage', side_effect=sentinel):
            rc, manifest, out, _, _ = self.run_pack(repo, base, 'max-net-pass', '--scope', 'small', '--max-net', '300')
        self.assertEqual((rc, manifest['gate'], manifest['effective_level']), (0, 'PASS', 'L1'))
        self.assertEqual((manifest['effective_max_net'], manifest['skip_llm_review']), (300, False))
        self.assertTrue((out / 'review_bundle.md').is_file())
        self.assertIn('review_bundle.md', manifest['artifacts'])
        self.assertEqual(len(calls), 1)

        calls.clear()
        with patch.object(v2, 'run_dpsk_triage', side_effect=no_call), \
                patch.object(pack, 'snapshot', side_effect=no_call), \
                patch.object(pack, 'static_review', side_effect=no_call), \
                patch.object(pack, 'build_review_bundle', side_effect=no_call):
            rc, manifest, _, _, _ = self.run_pack(repo, base, 'max-net-reject', '--scope', 'small', '--max-net', '100')
        self.assertEqual((rc, manifest['gate'], manifest['effective_max_net']), (2, 'REJECT_BLOAT', 100))
        self.assertIsNone(manifest['effective_level'])
        self.assertEqual(calls, [])

        with patch.object(v2, 'run_dpsk_triage', side_effect=sentinel):
            rc, manifest, _, _, _ = self.run_pack(repo, base, 'no-bloat', '--scope', 'small', '--no-bloat-gate')
        self.assertEqual((rc, manifest['gate'], manifest['effective_level'], manifest['effective_max_net']), (0, 'PASS', 'L1', 250))
        self.assertTrue(manifest['no_bloat_gate'])
        self.assertFalse(manifest['skip_llm_review'])

    def test_b_line_missing_scope_zero_token(self):
        repo, base = self.make_repo('orca_setups')
        self.write(repo, 'scripts/helper.py', 'VALUE = 1\n')
        self.commit(repo)
        v2 = pack._load_v2_module()

        def no_call(*_a, **_k):
            raise AssertionError('0-token gate must not run downstream work')
        with patch.object(v2, 'run_dpsk_triage', side_effect=no_call), \
                patch.object(pack, 'snapshot', side_effect=no_call), \
                patch.object(pack, 'static_review', side_effect=no_call), \
                patch.object(pack, 'build_review_bundle', side_effect=no_call):
            rc, manifest, out, _, _ = self.run_pack(repo, base, 'missing-scope')
        self.assertEqual((rc, manifest['gate'], manifest['effective_level'], manifest['final_level']), (2, 'REJECT_MISSING_SCOPE', None, None))
        self.assertTrue(manifest['skip_llm_review'])
        self.assertEqual((manifest['max_net'], manifest['effective_max_net'], manifest['no_bloat_gate']), (None, None, False))
        self.assertEqual((manifest['bundle_bytes'], manifest['bundle_parts']), (0, []))
        self.assertEqual(manifest['static_review']['status'], 'skipped')
        self.assertFalse((out / 'review_bundle.md').exists())
        self.assertIn('REJECT_MISSING_SCOPE', (out / 'review-pack.md').read_text(encoding='utf-8'))

    def test_b_line_tiny_triage_and_no_llm_fallback(self):
        repo, base = self.make_repo('orca_setups')
        self.write(repo, 'scripts/tiny.py', 'def tiny():\n    return 1\n')
        self.commit(repo)
        v2 = pack._load_v2_module()
        for name, mocked in (('mock-l2', 'L2'), ('mock-l0', 'L0')):
            with self.subTest(mocked=mocked):
                calls = []
                with patch.object(v2, 'run_dpsk_triage', side_effect=self.mock_triage(mocked, calls=calls)):
                    rc, manifest, out, _, _ = self.run_pack(repo, base, name, '--scope', 'small')
                self.assertEqual((rc, manifest['gate'], manifest['code_floor'], manifest['effective_level']), (0, 'PASS', 'L0', mocked))
                self.assertEqual((manifest['final_level'], manifest['dpsk_median_level'], len(manifest['dpsk_votes'])), (mocked, mocked, 3))
                self.assertFalse(manifest['skip_llm_review'])
                self.assertFalse(manifest['triage_fallback'])
                self.assertEqual(len(calls), 1)
                args = calls[0]
                self.assertEqual(args['scenario'], 'ops/bridge')
                self.assertEqual(args['floor']['level'], 'L0')
                self.assertEqual([r['path'] for r in args['rows']], ['scripts/tiny.py'])
                self.assertEqual((len(args['base']), len(args['head'])), (40, 40))
                self.assertTrue((out / 'review_bundle.md').is_file())
                self.assertIn('review_bundle.md', manifest['artifacts'])
        rc, manifest, _, _, _ = self.run_pack(repo, base, 'no-llm', '--scope', 'small', '--no-llm-triage')
        self.assertEqual((rc, manifest['gate'], manifest['code_floor'], manifest['effective_level']), (0, 'PASS', 'L0', 'L1'))
        self.assertEqual((manifest['triage_fallback'], manifest['fallback_floor'], manifest['dpsk_median_level']), (True, 'L1', None))
        self.assertIn('--no-llm-triage', manifest['dpsk_reason'])
        self.assertFalse(manifest['skip_llm_review'])

    def test_b_line_pure_delete_floor_l1(self):
        repo, base = self.make_repo('orca_setups', {'base.txt': 'base\n', 'scripts/old_tool.py': 'x = 1\n' * 20})
        self.git(repo, 'rm', '-q', 'scripts/old_tool.py')
        self.commit(repo, 'delete prod file')
        v2 = pack._load_v2_module()
        calls = []
        with patch.object(v2, 'run_dpsk_triage', side_effect=self.mock_triage('L0', calls=calls)):
            rc, manifest, _, _, _ = self.run_pack(repo, base, 'pure-delete', '--scope', 'small')
        self.assertEqual((rc, manifest['gate'], manifest['pure_delete']), (0, 'PASS', True))
        self.assertEqual((manifest['code_floor'], manifest['effective_level'], manifest['net_prod']), ('L1', 'L1', -20))
        self.assertEqual(len(calls), 1)

    def test_b_line_noprefix_keyword_hints_and_bundle(self):
        repo, base = self.make_repo('orca_setups')
        self.git(repo, 'config', 'diff.noprefix', 'true')
        self.write(repo, 'scripts/lock_tool.py', 'import threading\nlock = threading.Lock()\ndef run():\n    with lock:\n        return 1\n')
        self.commit(repo)
        v2 = pack._load_v2_module()
        with patch.object(v2, 'run_dpsk_triage', side_effect=self.mock_triage('L1')):
            rc, manifest, out, _, _ = self.run_pack(repo, base, 'noprefix', '--scope', 'small')
        self.assertEqual((rc, manifest['gate'], manifest['scenario'], manifest['routing_line']), (0, 'PASS', 'ops/bridge', 'v2'))
        self.assertGreaterEqual(manifest['keyword_hints_count'], 1)
        self.assertTrue(any('threading.Lock' in hint for hint in manifest['keyword_hints']))
        bundle_text = (out / 'review_bundle.md').read_text(encoding='utf-8')
        self.assertIn('diff --git a/scripts/lock_tool.py b/scripts/lock_tool.py', bundle_text)
        self.assertIn('+++ b/scripts/lock_tool.py', (out / 'diff.patch').read_text(encoding='utf-8'))

    def test_b_line_empty_conflict_and_unmerged_index(self):
        repo, base = self.make_repo('orca_setups')
        v2 = pack._load_v2_module()

        def no_call(*_a, **_k):
            raise AssertionError('rejected pre-entry gate must not run downstream work')
        with patch.object(v2, 'run_dpsk_triage', side_effect=no_call), \
                patch.object(pack, 'snapshot', side_effect=no_call), \
                patch.object(pack, 'static_review', side_effect=no_call), \
                patch.object(pack, 'build_review_bundle', side_effect=no_call):
            rc, manifest, out, _, _ = self.run_pack(repo, base, 'empty', '--scope', 'small')
        self.assertEqual((rc, manifest['gate'], manifest['effective_level'], manifest['final_level']), (2, 'REJECT_EMPTY', 'no_code_diff', 'no_code_diff'))
        self.assertTrue(manifest['skip_llm_review'])
        self.assertTrue((out / 'review-pack.md').is_file())

        self.write(repo, 'broken.txt', '<<<<<<< ours\nx\n>>>>>>> theirs\n')
        self.commit(repo)
        with patch.object(v2, 'run_dpsk_triage', side_effect=no_call), \
                patch.object(pack, 'snapshot', side_effect=no_call), \
                patch.object(pack, 'static_review', side_effect=no_call), \
                patch.object(pack, 'build_review_bundle', side_effect=no_call):
            rc, manifest, _, _, _ = self.run_pack(repo, base, 'conflict', '--scope', 'small')
        self.assertEqual((rc, manifest['gate']), (2, 'REJECT_CONFLICT'))
        self.assertTrue(manifest['skip_llm_review'])

        repo2, base2 = self.make_repo('unmerged_root/orca_setups', {'base.txt': 'old\n'})
        self.write(repo2, 'base.txt', 'new\n')
        self.commit(repo2)
        head = self.git(repo2, 'rev-parse', 'HEAD').strip()
        blob = self.git(repo2, 'rev-parse', 'HEAD:base.txt').strip()
        subprocess.run(['git', '-C', str(repo2), 'update-index', '--index-info'],
                       input=f'0 {"0" * 40}\tbase.txt\n100644 {blob} 1\tbase.txt\n100644 {blob} 2\tbase.txt\n',
                       text=True, capture_output=True, check=True, timeout=20)
        with patch.object(v2, 'run_dpsk_triage', side_effect=no_call), \
                patch.object(pack, 'snapshot', side_effect=no_call), \
                patch.object(pack, 'static_review', side_effect=no_call), \
                patch.object(pack, 'build_review_bundle', side_effect=no_call):
            rc, manifest, _, _, _ = self.run_pack(repo2, base2, 'unmerged', '--scope', 'small')
        self.assertEqual((rc, manifest['gate']), (2, 'REJECT_CONFLICT'))
        rc, manifest, _, _, _ = self.run_pack(repo2, base2, 'unmerged-explicit', '--scope', 'small', '--head', head, '--no-llm-triage')
        self.assertEqual((rc, manifest['gate']), (0, 'PASS'))

    def test_b_line_static_exit2_gate(self):
        repo, base = self.make_repo('orca_setups')
        self.write(repo, 'scripts/helper.py', 'VALUE = 1\n')
        self.commit(repo)
        skill = self.root / 'fake-static-skill'
        card = skill / 'scripts/diff/mr_fact_card.py'
        card.parent.mkdir(parents=True)
        card.touch()
        real_run = pack.run

        def fake_run(cmd, cwd, timeout=30):
            if any(str(skill) in str(arg) for arg in cmd):
                self.assertIn('-I', cmd)
                self.assertIn('-B', cmd)
                return subprocess.CompletedProcess(cmd, 2, b'bad identity', b'')
            return real_run(cmd, cwd, timeout)
        with patch.object(pack, 'STATIC_ROOT', skill), \
                patch.object(pack, 'STATIC_PYTHON', Path(sys.executable)), \
                patch.object(pack, 'run', fake_run):
            rc, manifest, out, _, _ = self.run_pack(repo, base, 'static-exit2', '--scope', 'small', skip_static=False)
        self.assertEqual((rc, manifest['gate'], manifest['static_review']['exit_code']), (2, 'REJECT_STATIC_EXIT2', 2))
        self.assertTrue(manifest['skip_llm_review'])
        self.assertEqual(manifest['bundle_parts'], [])
        self.assertFalse((out / 'review_bundle.md').exists())

    def test_b_line_bundle_render_a4_and_zero_token_observation(self):
        repo, base = self.make_repo('orca_setups')
        self.write(repo, 'README.md', 'doc only change\n')
        self.commit(repo)
        log = self.root / 'prep_v2_shadow.jsonl'
        with patch.dict(os.environ, {'ORCA_PREP_SHADOW_DISABLE': '', 'ORCA_PREP_SHADOW_LOG': str(log)}):
            rc, manifest, out, _, _ = self.run_pack(repo, base, 'bundle-render', '--scope', 'small')
        self.assertEqual((rc, manifest['gate'], manifest['routing_line'], manifest['scenario']), (0, 'PASS', 'v2', 'ops/bridge'))
        self.assertEqual((manifest['effective_level'], manifest['final_level'], manifest['code_floor']), ('L0', 'L0', 'L0'))
        self.assertFalse(manifest['skip_llm_review'])
        self.assertTrue((out / 'review_bundle.md').is_file())
        self.assertIn('review_bundle.md', manifest['artifacts'])
        self.assertGreater(manifest['bundle_bytes'], 0)
        required = ('repo', 'bundle_bytes', 'bundle_parts', 'artifacts', 'effective_level', 'level_hint',
                    'routing_line', 'scenario', 'net_prod', 'max_net', 'effective_max_net', 'no_bloat_gate',
                    'final_level', 'level', 'skip_llm_review', 'code_floor', 'keyword_hints', 'keyword_hints_count',
                    'dpsk_votes', 'dpsk_median_level', 'dpsk_reason', 'triage_fallback', 'fallback_floor',
                    'disagreement', 'seat_plan')
        for field in required:
            self.assertIn(field, manifest)
        records = [json.loads(line) for line in log.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual((record['routing_line'], record['scenario'], record['a_gate'], record['a_level']), ('v2', 'ops/bridge', 'PASS', 'L1'))
        self.assertEqual((record['b_gate'], record['b_level'], record['b_net_prod'], record['b_triage_fallback']), ('PASS', 'L0', 0, False))
        self.assertEqual(record['est_cost_a'], 1.3944)
        self.assertEqual(record['est_cost_b'], 0.5127)
        self.assertEqual(record['est_delta'], round(0.5127 - 1.3944, 4))
        for out_dir in (out,):
            with contextlib.redirect_stdout(io.StringIO()):
                render_rc = pack.main(['--render-role-only', '--out', str(out_dir), '--role', 'a4'])
            self.assertEqual(render_rc, 0)
            a4 = (out_dir / 'review-pack-a4.md').read_text(encoding='utf-8')
            self.assertIn('# A0 Review Pack', a4)
            self.assertIn('Level: L0', a4)
        # effective_level=None manifest must also render a4 without crashing.
        with patch.dict(os.environ, {'ORCA_PREP_SHADOW_DISABLE': '1'}):
            v2 = pack._load_v2_module()
            with patch.object(v2, 'run_dpsk_triage', side_effect=AssertionError('no triage')):
                rc_none, manifest_none, out_none, _, _ = self.run_pack(repo, base, 'none-render')
        self.assertEqual((rc_none, manifest_none['effective_level']), (2, None))
        with contextlib.redirect_stdout(io.StringIO()):
            render_rc = pack.main(['--render-role-only', '--out', str(out_none), '--role', 'a4'])
        self.assertEqual(render_rc, 0)
        a4_none = (out_none / 'review-pack-a4.md').read_text(encoding='utf-8')
        self.assertIn('# A0 Review Pack', a4_none)
        self.assertIn('Level: None', a4_none)

    def test_route_scenarios_table(self):
        v1_cases = [('torch', 'torch'), ('project-a', 'project-a'), ('skills', 'skills'), ('generic_repo', 'unknown')]
        for repo_name, expected in v1_cases:
            with self.subTest(repo=repo_name):
                repo, base = self.make_repo(repo_name)
                self.write(repo, 'scripts/big.py', 'value = 1\n' * 260)
                self.commit(repo)
                rc, manifest, _, _, _ = self.run_pack(repo, base, f'scenario-{repo_name}')
                self.assertEqual((rc, manifest['gate'], manifest['routing_line'], manifest['scenario']), (0, 'PASS', 'v1', expected))
                self.assertEqual(manifest['effective_level'], 'L2')
                self.assertNotIn('net_prod', manifest)
        ops_cases = [
            ('orca_setups', 'scripts/small.py', 'value = 1\n'),
            ('plain_shared', 'shared-rules/helper.py', 'value = 1\n'),
            ('plain_cron', 'cron_demo.py', 'value = 1\nvalue = 2\n'),
        ]
        for repo_name, path, content in ops_cases:
            with self.subTest(repo=repo_name, path=path):
                repo, base = self.make_repo(repo_name)
                self.write(repo, path, content)
                self.commit(repo)
                rc, manifest, _, _, _ = self.run_pack(repo, base, f'ops-{repo_name}', '--scope', 'small', '--no-llm-triage')
                self.assertEqual((rc, manifest['gate'], manifest['routing_line'], manifest['scenario']), (0, 'PASS', 'v2', 'ops/bridge'))

    def test_a_line_keeps_shadow_for_non_ops_scenarios(self):
        for repo_name in ('torch', 'project-a', 'skills'):
            with self.subTest(repo=repo_name):
                repo, base = self.make_repo(repo_name)
                self.write(repo, 'README.md', 'doc only\n')
                self.commit(repo)
                log = self.root / f'shadow-{repo_name}.jsonl'
                with patch.dict(os.environ, {'ORCA_PREP_SHADOW_DISABLE': '', 'ORCA_PREP_SHADOW_LOG': str(log), 'ORCA_PREP_SHADOW_SYNC': '1'}):
                    rc, manifest, _, _, _ = self.run_pack(repo, base, f'shadow-{repo_name}', '--scope', 'small')
                self.assertEqual((rc, manifest['gate'], manifest['routing_line'], manifest['scenario']), (0, 'PASS', 'v1', repo_name))
                records = [json.loads(line) for line in log.read_text(encoding='utf-8').splitlines()]
                self.assertEqual(len(records), 1)
                self.assertEqual((records[0]['a_gate'], records[0]['a_level'], records[0]['scenario']), ('PASS', 'L1', repo_name))
                self.assertTrue(records[0]['would_reject_missing_scope'] is False)

    def test_env_profile_priority_and_module_load_failure(self):
        ops_repo, ops_base = self.make_repo('orca_setups')
        self.write(ops_repo, 'README.md', 'doc only\n')
        self.commit(ops_repo)
        torch_repo, torch_base = self.make_repo('torch')
        self.write(torch_repo, 'README.md', 'doc only\n')
        self.commit(torch_repo)
        cases = [
            ('cfg-empty-list-ops-a', ops_repo, ops_base, [], None, 'v1', 'ops/bridge'),
            ('cfg-missing-ops-b', ops_repo, ops_base, None, None, 'v2', 'ops/bridge'),
            ('env-overrides-empty-list-ops-b', ops_repo, ops_base, [], 'ops/bridge', 'v2', 'ops/bridge'),
            ('cfg-other-ops-a', ops_repo, ops_base, ['torch'], None, 'v1', 'ops/bridge'),
            ('env-wins-ops-b', ops_repo, ops_base, ['torch'], 'ops/bridge', 'v2', 'ops/bridge'),
            ('env-off-ops-a', ops_repo, ops_base, [], 'off', 'v1', 'ops/bridge'),
            ('cfg-torch-b', torch_repo, torch_base, ['torch'], None, 'v2', 'torch'),
            ('env-off-torch-a', torch_repo, torch_base, ['torch'], 'off', 'v1', 'torch'),
            ('env-all-torch-b', torch_repo, torch_base, None, 'all', 'v2', 'torch'),
        ]
        for name, repo, base, cfg, env_value, routing, scenario in cases:
            with self.subTest(name=name):
                cfg_patch = {'v2_scenarios': cfg} if cfg is not None else {}
                with self.env_scenarios(env_value), patch.dict(pack._CFG, cfg_patch, clear=True):
                    rc, manifest, _, _, _ = self.run_pack(repo, base, name, '--scope', 'small')
                self.assertEqual((rc, manifest['gate'], manifest['routing_line'], manifest['scenario']), (0, 'PASS', routing, scenario))
        bad_syntax = self.root / 'broken_v2.py'
        bad_syntax.write_text('def broken(:\n', encoding='utf-8')
        for label, script in (('missing', self.root / 'absent_v2.py'), ('syntax', bad_syntax)):
            with self.subTest(load_failure=label):
                with self.env_scenarios(None), patch.dict(pack._CFG, {}, clear=True), patch.dict(os.environ, {'ORCA_PREP_SHADOW_SCRIPT': str(script)}):
                    rc, manifest, _, _, stderr = self.run_pack(ops_repo, ops_base, f'bad-{label}')
                self.assertEqual((rc, manifest['gate'], manifest['routing_line'], manifest['scenario']), (0, 'PASS', 'v1', 'unknown'))
                self.assertIn('WARNING: prep_review_pack v2 unavailable', stderr)


    def test_shadow_structured_fields_three_states_both_entrypoints(self):
        repo, base = self.make_repo('orca_setups')
        self.write(repo, 'scripts/helper.py', 'VALUE = 1\n')
        self.commit(repo)
        v2 = pack._load_v2_module()
        ok_payload = {'content': [{'type': 'text', 'text': '{"level":"L1","triggers":[],"reason":"mock"}'}]}

        def api_ok(*_a, **_k):
            return ok_payload

        def api_fail(*_a, **_k):
            raise RuntimeError('simulated api failure')

        channel = {'ORCA_TRIAGE_BASE_URL': 'http://127.0.0.1:1', 'ORCA_TRIAGE_API_KEY': 'test-key',
                   'ORCA_TRIAGE_MODEL': 'test-model'}
        cases = (
            ('min-level-l3', ('--min-level', 'L3'), api_ok,
             {'min_level': 'L3', 'dpsk_median_level': 'L1', 'triage_skipped_by_flag': False, 'triage_fallback': False}),
            ('no-llm', ('--no-llm-triage',), api_fail,
             {'min_level': None, 'dpsk_median_level': None, 'triage_skipped_by_flag': True, 'triage_fallback': True}),
            ('api-fail', (), api_fail,
             {'min_level': None, 'dpsk_median_level': None, 'triage_skipped_by_flag': False, 'triage_fallback': True}),
        )
        for name, flags, api, expected in cases:
            with self.subTest(entry='prep_review_pack', state=name):
                log = self.root / f'prep-{name}.jsonl'
                with patch.dict(os.environ, {**channel, 'ORCA_PREP_SHADOW_DISABLE': '',
                                             'ORCA_PREP_SHADOW_LOG': str(log)}), \
                        patch.object(v2, '_call_triage_api', side_effect=api):
                    rc, manifest, out, _, _ = self.run_pack(repo, base, f'prep-{name}', '--scope', 'small', *flags)
                self.assertEqual((rc, manifest['gate'], manifest['routing_line']), (0, 'PASS', 'v2'))
                self.assertEqual({k: manifest.get(k) for k in expected}, expected)
                record = json.loads(log.read_text(encoding='utf-8').splitlines()[0])
                record_keys = ('min_level', 'dpsk_median_level', 'triage_skipped_by_flag')
                self.assertEqual({k: record.get(k) for k in record_keys}, {k: expected[k] for k in record_keys})
                self.assertEqual(record['b_triage_fallback'], expected['triage_fallback'])
            with self.subTest(entry='v2_shadow_main', state=name):
                out = self.root / 'out' / f'v2-{name}'
                with patch.dict(os.environ, {**channel, 'ORCA_PREP_SHADOW_DISABLE': '1'}), \
                        patch.object(v2, '_call_triage_api', side_effect=api), \
                        contextlib.redirect_stdout(io.StringIO()):
                    rc = v2.main(['--repo', str(repo), '--base', base, '--out', str(out),
                                  '--scope', 'small', '--skip-static', '--json', *flags])
                manifest = json.loads((out / 'manifest.json').read_text(encoding='utf-8'))
                self.assertEqual((rc, manifest['gate']), (0, 'PASS'))
                self.assertEqual({k: manifest.get(k) for k in expected}, expected)

    def test_shadow_compare_reject_static_exit2_fields(self):
        repo, base = self.make_repo('torch')
        self.write(repo, 'scripts/helper.py', 'VALUE = 1\n')
        self.commit(repo)
        log = self.root / 'static2-shadow.jsonl'
        static2 = {'status': 'rejected', 'exit_code': 2, 'summary': 'simulated static identity mismatch'}
        env = {'ORCA_PREP_SHADOW_DISABLE': '', 'ORCA_PREP_SHADOW_LOG': str(log), 'ORCA_PREP_SHADOW_SYNC': '1'}
        with patch.dict(os.environ, env), patch.object(pack, 'static_review', return_value=static2):
            rc, manifest, _, _, _ = self.run_pack(repo, base, 'static2', '--scope', 'small', skip_static=False)
        self.assertEqual((rc, manifest['gate'], manifest['routing_line']), (2, 'REJECT_STATIC_EXIT2', 'v1'))
        record = json.loads(log.read_text(encoding='utf-8').splitlines()[0])
        self.assertEqual((record['b_gate'], record['b_triage_fallback']), ('REJECT_STATIC_EXIT2', False))
        self.assertEqual({k: record.get(k) for k in ('min_level', 'dpsk_median_level', 'triage_skipped_by_flag')},
                         {'min_level': None, 'dpsk_median_level': None, 'triage_skipped_by_flag': False})

    def test_shadow_compare_v1_nonstatic_three_states(self):
        repo, base = self.make_repo('project-a')
        self.write(repo, 'scripts/helper.py', 'VALUE = 1\n')
        self.commit(repo)
        requests = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get('Content-Length') or 0))
                requests.append(1)
                text = json.dumps({'level': 'L1', 'triggers': [], 'reason': 'mock'})
                body = json.dumps({'content': [{'type': 'text', 'text': text}]}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        stub = {'ORCA_TRIAGE_BASE_URL': f'http://127.0.0.1:{srv.server_address[1]}',
                'ORCA_TRIAGE_API_KEY': 'test-key', 'ORCA_TRIAGE_MODEL': 'test-model'}
        cases = (
            ('v1-explicit-no-llm', ('--no-llm-triage',), stub, 0,
             {'min_level': None, 'dpsk_median_level': None, 'triage_skipped_by_flag': True, 'b_triage_fallback': True}),
            ('v1-explicit-no-llm-no-creds', ('--no-llm-triage',), {}, 0,
             {'min_level': None, 'dpsk_median_level': None, 'triage_skipped_by_flag': True, 'b_triage_fallback': True}),
            ('v1-real-fallback', (), {}, 0,
             {'min_level': None, 'dpsk_median_level': None, 'triage_skipped_by_flag': False, 'b_triage_fallback': True}),
            ('v1-normal-triage', (), stub, 3,
             {'min_level': None, 'dpsk_median_level': 'L1', 'triage_skipped_by_flag': False, 'b_triage_fallback': False}),
            ('v1-no-llm-min-l3', ('--min-level', 'L3', '--no-llm-triage'), stub, 0,
             {'min_level': 'L3', 'dpsk_median_level': None, 'triage_skipped_by_flag': True, 'b_triage_fallback': True}),
        )
        for name, flags, channel, expected_requests, expected in cases:
            with self.subTest(name=name):
                log = self.root / f'{name}.jsonl'
                requests.clear()
                env = {'ORCA_PREP_SHADOW_DISABLE': '', 'ORCA_PREP_SHADOW_LOG': str(log), 'ORCA_PREP_SHADOW_SYNC': '1'}
                env.update(channel)
                with patch.dict(os.environ, env):
                    rc, manifest, _, _, _ = self.run_pack(repo, base, name, '--scope', 'small', *flags)
                self.assertEqual((rc, manifest['gate'], manifest['routing_line'], manifest['scenario']),
                                 (0, 'PASS', 'v1', 'project-a'))
                records = [json.loads(line) for line in log.read_text(encoding='utf-8').splitlines()]
                self.assertEqual(len(records), 1)
                record = records[0]
                self.assertEqual((record['a_gate'], record['b_gate']), ('PASS', 'PASS'))
                self.assertEqual({k: record.get(k) for k in expected}, expected)
                self.assertEqual(len(requests), expected_requests)

    def test_static_default_root_and_missing_entry_fail_closed(self):
        home = self.root / 'home-default'
        bot = home / '.orca' / 'bot-linked-skills'
        for slug in ('b-bot', 'a-bot'):
            card = bot / slug / 'skills' / 'python-static-review' / 'scripts' / 'diff' / 'mr_fact_card.py'
            card.parent.mkdir(parents=True)
            card.touch()
        agents = home / '.agents' / 'skills' / 'python-static-review'
        (agents / 'scripts' / 'diff').mkdir(parents=True)
        (agents / 'scripts' / 'diff' / 'mr_fact_card.py').touch()
        workspace = home / 'Workspace' / '.agents' / 'skills' / 'python-static-review'
        (workspace / 'scripts' / 'diff').mkdir(parents=True)
        (workspace / 'scripts' / 'diff' / 'mr_fact_card.py').touch()
        with patch.dict(os.environ, {'HOME': str(home)}):
            self.assertEqual(pack._default_static_root(), workspace)
        (workspace / 'scripts' / 'diff' / 'mr_fact_card.py').unlink()
        with patch.dict(os.environ, {'HOME': str(home)}):
            self.assertEqual(pack._default_static_root(), agents)
        (agents / 'scripts' / 'diff' / 'mr_fact_card.py').unlink()
        with patch.dict(os.environ, {'HOME': str(home)}):
            self.assertEqual(pack._default_static_root(), bot / 'a-bot' / 'skills' / 'python-static-review')
        venv = home / '.orca' / 'venvs' / 'static-review-env' / 'bin' / 'python'
        with patch.dict(os.environ, {'HOME': str(home)}):
            self.assertEqual(pack._default_static_python(), Path(sys.executable))
        venv.parent.mkdir(parents=True)
        venv.touch()
        with patch.dict(os.environ, {'HOME': str(home)}):
            self.assertEqual(pack._default_static_python(), venv)
        venv.unlink()
        with patch.dict(os.environ, {'HOME': str(home)}), patch.object(sys, 'executable', ''):
            self.assertEqual(pack._default_static_python(), Path('/usr/bin/python3'))
        venv.touch()
        profile = self.root / 'static-profile.json'
        profile.write_text(json.dumps({'prep_review_pack': {'static_python': str(self.root / 'cfg-py')}}), encoding='utf-8')
        with patch.dict(os.environ, {'HOME': str(home), 'STATIC_REVIEW_PYTHON': '', 'ORCA_LOCAL_PROFILE': str(profile)}):
            spec = importlib.util.spec_from_file_location('prep_static_default_probe', Path(pack.__file__))
            probe = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(probe)
            self.assertEqual(probe.STATIC_PYTHON, self.root / 'cfg-py')
            self.assertEqual(pack._load_v2_module().STATIC_PYTHON, self.root / 'cfg-py')
        pack._V2_MODULE_CACHE.clear()
        with patch.dict(os.environ, {'HOME': str(home), 'STATIC_REVIEW_PYTHON': '',
                                     'ORCA_LOCAL_PROFILE': str(self.root / 'missing-local-profile.json')}):
            self.assertEqual(pack._load_v2_module().STATIC_PYTHON, venv)
            pack._V2_MODULE_CACHE.clear()
            with patch.dict(os.environ, {'STATIC_REVIEW_PYTHON': str(self.root / 'env-py')}):
                self.assertEqual(pack._load_v2_module().STATIC_PYTHON, self.root / 'env-py')

        for repo_name, route in (('orca_setups', 'v2'), ('project-a', 'v1')):
            with self.subTest(repo=repo_name):
                repo, base = self.make_repo(repo_name)
                self.write(repo, 'scripts/helper.py', 'VALUE = 1\n')
                self.commit(repo)
                with patch.object(pack, 'STATIC_PYTHON', self.root / 'missing-py'), \
                        patch.object(pack, 'STATIC_ROOT', self.root / 'missing-root'):
                    rc, manifest, _, _, _ = self.run_pack(
                        repo, base, f'missing-static-{repo_name}', '--scope', 'small',
                        '--no-llm-triage', skip_static=False)
                self.assertEqual((rc, manifest['gate'], manifest['routing_line'], manifest['static_review']['status'],
                                  manifest['static_review']['exit_code']), (2, 'REJECT_STATIC_EXIT2', route, 'rejected', 2))
                if route == 'v2':
                    self.assertTrue(manifest['skip_llm_review'])
                self.assertIn('missing:', manifest['static_review']['summary'])
                rc, manifest, _, _, _ = self.run_pack(repo, base, f'skip-static-{repo_name}', '--scope', 'small', '--no-llm-triage')
                self.assertEqual((rc, manifest['gate'], manifest['static_review']['status']), (0, 'PASS', 'skipped'))

    def test_ops_bridge_medium_350_and_test_bloat_boundaries(self):
        v2 = pack._load_v2_module()
        self.assertEqual(v2.SCENARIO_BLOAT_THRESHOLDS, {'ops/bridge': {'medium': 350}})
        self.assertEqual(v2.BLOAT_THRESHOLDS, {'small': 250, 'medium': 800, 'large': 2000})

        def case(name, files):
            repo, base = self.make_repo(f'cases/{name}/orca_setups')
            for rel, content in files.items():
                self.write(repo, rel, content)
            self.commit(repo)
            return repo, base

        repo, base = case('prod351', {'ops/tool.py': 'x = 1\n' * 351})
        rc, manifest, _, _, _ = self.run_pack(repo, base, 'prod351', '--scope', 'medium', '--no-llm-triage')
        self.assertEqual((rc, manifest['gate'], manifest['effective_max_net']), (2, 'REJECT_BLOAT', 350))
        self.assertIn('net_prod=351', manifest['gate_reason'])
        self.assertIn('effective_max_net=350', manifest['gate_reason'])
        rc, manifest, _, _, _ = self.run_pack(repo, base, 'prod351-max-net', '--scope', 'medium',
                                              '--max-net', '400', '--no-llm-triage')
        self.assertEqual((rc, manifest['gate'], manifest['effective_max_net']), (0, 'PASS', 400))
        repo, base = case('prod350', {'ops/tool.py': 'x = 1\n' * 350})
        rc, manifest, _, _, _ = self.run_pack(repo, base, 'prod350', '--scope', 'medium', '--no-llm-triage')
        self.assertEqual((rc, manifest['gate'], manifest['effective_max_net']), (0, 'PASS', 350))

        for name, prod_lines, tests, expected_rc, expected in (
            ('test201-two', 20, {'tests/test_a.py': 'x\n' * 101, 'tests/test_b.py': 'y\n' * 100}, 2, (201, 0, 201, 2)),
            ('test200-two', 20, {'tests/test_a.py': 'x\n' * 100, 'tests/test_b.py': 'y\n' * 100}, 0, (200, 0, 200, 2)),
            ('test501-one', 20, {'tests/test_a.py': 'x\n' * 501}, 2, (501, 0, 501, 1)),
            ('test500-one', 20, {'tests/test_a.py': 'x\n' * 500}, 0, (500, 0, 500, 1)),
        ):
            with self.subTest(name=name):
                repo, base = case(name, {'ops/tool.py': 'x = 1\n' * prod_lines, **tests})
                rc, manifest, _, _, _ = self.run_pack(repo, base, name, '--scope', 'medium', '--no-llm-triage')
                self.assertEqual(rc, expected_rc)
                self.assertEqual((manifest['test_added'], manifest['test_deleted'], manifest['net_test'],
                                  manifest['new_test_files']), expected)
                if expected_rc == 2:
                    self.assertEqual(manifest['gate'], 'REJECT_BLOAT')
                    self.assertIn(f"net_test={expected[2]}", manifest['gate_reason'])
                    self.assertIn(f"new_test_files={expected[3]}", manifest['gate_reason'])
                    self.assertIn('整单减法', manifest['gate_reason'])
                else:
                    self.assertEqual(manifest['gate'], 'PASS')

    def test_ast_drift_prev_head_manifest_and_review_pack_marker(self):
        for repo_name, route in (('project-a', 'v1'), ('orca_setups', 'v2')):
            with self.subTest(repo=repo_name):
                repo, base = self.make_repo(repo_name, {'code.py': 'x = 1\n'})
                self.write(repo, 'code.py', 'x = 2\n')
                mid = self.commit(repo)
                self.write(repo, 'code.py', 'x = 2  # comment only\n')
                self.commit(repo)
                rc, manifest, out, _, _ = self.run_pack(
                    repo, base, f'ast-prev-{repo_name}', '--scope', 'small', '--no-llm-triage', '--prev-head', mid)
                self.assertEqual((rc, manifest['gate'], manifest['routing_line']), (0, 'PASS', route))
                self.assertEqual((manifest['ast_unchanged_files'], manifest['ast_no_semantic_drift']), (['code.py'], True))
                pack_text = (out / 'review-pack.md').read_text(encoding='utf-8')
                self.assertIn('AST 零语义改动文件（免全量重审）', pack_text)
                self.assertIn('code.py', pack_text.split('AST 零语义改动文件（免全量重审）')[1].splitlines()[0])
                rc, manifest, out, _, _ = self.run_pack(
                    repo, base, f'ast-base-{repo_name}', '--scope', 'small', '--no-llm-triage')
                self.assertEqual((rc, manifest['gate'], manifest['ast_no_semantic_drift']), (0, 'PASS', False))
                self.assertEqual(manifest['ast_unchanged_files'], [])
                self.assertNotIn('AST 零语义改动文件', (out / 'review-pack.md').read_text(encoding='utf-8'))

        repo, base = self.make_repo('ast_cases', {'a.py': 'x = 1\n', 'doc.md': 'base\n'})
        self.write(repo, 'a.py', 'x = 1  # c\n')
        comment = self.commit(repo)
        self.assertEqual(pack._ast_drift(repo, base, comment, 'invalid-prev-head'),
                         {'ast_unchanged_files': ['a.py'], 'ast_no_semantic_drift': True})
        self.write(repo, 'doc.md', 'changed\n')
        non_py = self.commit(repo)
        self.assertEqual(pack._ast_drift(repo, comment, non_py)['ast_no_semantic_drift'], False)
        self.write(repo, 'a.py', 'x = 2\n')
        semantic = self.commit(repo)
        self.assertEqual(pack._ast_drift(repo, non_py, semantic), {'ast_unchanged_files': [], 'ast_no_semantic_drift': False})
        self.write(repo, 'b.py', 'y = 1\n')
        added = self.commit(repo)
        self.assertEqual(pack._ast_drift(repo, semantic, added)['ast_no_semantic_drift'], False)
        self.git(repo, 'mv', 'a.py', 'renamed.py')
        renamed = self.commit(repo)
        self.assertEqual(pack._ast_drift(repo, added, renamed)['ast_no_semantic_drift'], False)
        self.write(repo, 'b.py', 'def broken(:\n')
        syntax = self.commit(repo)
        self.assertEqual(pack._ast_drift(repo, renamed, syntax), {'ast_unchanged_files': [], 'ast_no_semantic_drift': False})
        v2 = pack._load_v2_module()
        self.assertEqual(pack._cfg_section({'prep_review_pack': {'k': 1}}), {'k': 1})
        self.assertEqual(pack._cfg_section({'prep_review_pack': []}), {})
        self.assertEqual(v2._cfg_section({'prep_review_pack': {'k': 1}}), {'k': 1})
        self.assertEqual(v2._cfg_section({'prep_review_pack': []}), {})
        header = v2._core_header({'gate_reason': 'ok', 'static_review': {}, 'mode': 'full',
                                  'base_sha': 'a' * 40, 'head_sha': 'b' * 40, 'merge_base': 'a' * 40,
                                  'gate': 'PASS', 'scope': 'small', 'net_prod': 0, 'prod_added': 0,
                                  'prod_deleted': 0, 'effective_max_net': 250, 'role': 'none',
                                  'ast_unchanged_files': ['code.py']}, self.root / 'shadow-out')
        self.assertNotIn('AST 零语义改动文件', header)

    def test_tmp_path_guard_reject_and_test_compat_boundaries(self):
        repo, base = self.make_repo('project-a')
        env_keys = ('ORCA_TEST_MODE', 'PYTEST_CURRENT_TEST', 'UNITTEST')
        saved = {key: os.environ.pop(key, None) for key in env_keys}
        try:
            for flag in ('--out', '--repo'):
                for path in ('/tmp/review-r1', '/tmp/item586-iso', '/tmp/legacy-review-env'):
                    self.assertIn('物理 /tmp', pack._tmp_path_error(flag, path))
            self.assertIsNone(pack._tmp_path_error('--out', '/tmp/tmpABCDEFGH'))
            self.assertIsNone(pack._tmp_path_error('--out', '/private/tmp/tmpabcdefgh/sub'))
            self.assertIn('物理 /tmp', pack._tmp_path_error('--out', '/tmp/tmpabc'))
            for key, value in (('ORCA_TEST_MODE', '1'), ('PYTEST_CURRENT_TEST', 'test_x'), ('UNITTEST', '1')):
                with patch.dict(os.environ, {key: value}):
                    self.assertIsNone(pack._tmp_path_error('--out', '/tmp/review-r1'))
            out = self.root / 'out-tmp-guard'
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                rc = pack.main(['--repo', str(repo), '--base', base, '--out', '/tmp/review-r1',
                                '--scope', 'small', '--skip-static'])
            self.assertEqual(rc, 2)
            self.assertIn('Workspace/.tmp', stderr.getvalue())
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                rc = pack.main(['--repo', '/tmp/item586-iso', '--base', base, '--out', str(out),
                                '--scope', 'small', '--skip-static'])
            self.assertEqual(rc, 2)
            self.assertIn('Workspace/.tmp', stderr.getvalue())
            self.assertFalse(out.exists())
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


class ByteCapTests(unittest.TestCase):
    """Public contract regressions for review-pack UTF-8 byte cap and evidence entry."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / 'home'
        self.home.mkdir()
        self.protocol = self.root / 'protocol.md'
        self.protocol.write_text(PROTOCOL, encoding='utf-8')
        env = {key: '' for key in SENSITIVE_ENV}
        env.update({
            'HOME': str(self.home),
            'ORCA_LOCAL_PROFILE': str(self.root / 'missing-local-profile.json'),
            'ORCA_REVIEW_PROTOCOL': str(self.protocol),
            'ORCA_REALITY_PROFILE': str(self.root / 'missing-reality-profile.md'),
            'ORCA_REPOMAP': str(self.root / 'missing-repomap.py'),
            'STATIC_REVIEW_PYTHON': str(self.root / 'missing-static-python'),
            'STATIC_REVIEW_ROOT': str(self.root / 'missing-static-root'),
            'ORCA_PREP_SHADOW_DISABLE': '1',
            'ORCA_PREP_V2_SCENARIOS': 'none',
        })
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, env, clear=False).start()
        patch.dict(pack._CFG, {}, clear=True).start()
        patch.object(pack, 'PROFILE_SECTIONS', {}).start()
        patch.object(pack, 'PROFILE_MATCHERS', []).start()
        patch.object(pack, 'L3_PATH_PATTERNS', ()).start()
        patch.object(pack, 'PROTOCOL_FILE', self.protocol).start()
        patch.object(pack, 'REALITY_PROFILE_FILE', self.root / 'missing-reality-profile.md').start()
        patch.object(pack, 'REPOMAP', self.root / 'missing-repomap.py').start()
        pack._V2_MODULE_CACHE.clear()
        self.addCleanup(pack._V2_MODULE_CACHE.clear)

    def git(self, repo, *args):
        return subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True,
                              text=True, timeout=20).stdout

    def make_repo(self, name, files):
        repo = self.root / name
        repo.mkdir(parents=True)
        self.git(repo, 'init', '-q')
        self.git(repo, 'config', 'user.email', 'test@example.invalid')
        self.git(repo, 'config', 'user.name', 'Review Pack Test')
        for path, content in files.items():
            target = repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding='utf-8')
        self.git(repo, 'add', '-A')
        self.git(repo, 'commit', '-qm', 'base')
        base = self.git(repo, 'rev-parse', 'HEAD').strip()
        return repo, base

    def manifest(self, rows, role='none'):
        return {
            'repo': str(self.root / 'repo'),
            'mode': 'full',
            'base_sha': 'a' * 40, 'head_sha': 'b' * 40, 'merge_base': 'a' * 40,
            'scope': 'small', 'gate': 'PASS',
            'gate_reason': 'snapshot accepted; semantic review still required',
            'effective_level': 'L1', 'level_hint': {'level': 'L1'},
            'role': role, 'profile': 'none', 'prod_files_count': len(rows),
            'prod_added': 1, 'prod_deleted': 0, 'test_files_count': 0,
            'doc_files_count': 0, 'test_only': False, 'doc_only': False,
            'pure_delete': False, 'level_escalation': {},
            'static_review': {'status': 'skipped', 'reason': '--skip-static'},
            'changed_files': rows, 'bundle_parts': [], 'bundle_bytes': 0,
            'protocol': {}, 'reality_profile': {}, 'stats': {}, 'commits': '',
        }

    def test_large_multibyte_patch_capped_with_mandatory_metadata_and_all_paths(self):
        base_repo, base = self.make_repo('plain_repo', {'README.md': 'base\n'})
        files = {}
        for index in range(40):
            files[f'docs/模块_{index:02d}_说明.md'] = '多字节内容测试abc\n' * 1000
        for path, content in files.items():
            target = base_repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding='utf-8')
        self.git(base_repo, 'add', '-A')
        self.git(base_repo, 'commit', '-qm', 'head with large multibyte patch')
        head = self.git(base_repo, 'rev-parse', 'HEAD').strip()

        huge_protocol = ''.join(
            f'<!-- review:{name}:start -->\n{name}\n'
            + (('协议锚点内容' * 20000) if name == 'a4' else '')
            + f'<!-- review:{name}:end -->\n'
            for name in ANCHORS
        )
        huge_path = self.root / 'huge-protocol.md'
        huge_path.write_text(huge_protocol, encoding='utf-8')
        out = self.root / 'out' / 'large'
        argv = ['--repo', str(base_repo), '--base', base, '--head', head, '--out', str(out),
                '--role', 'a4', '--scope', 'medium', '--no-llm-triage', '--profile', 'none',
                '--protocol-file', str(huge_path), '--skip-static', '--json']
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(sys, 'argv', ['prep_review_pack.py', *argv]):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                rc = pack.main(argv)
        self.assertEqual(rc, 0, stderr.getvalue())
        manifest = json.loads((out / 'manifest.json').read_text(encoding='utf-8'))
        patch_bytes = (out / 'diff.patch').read_bytes()
        self.assertGreater(len(patch_bytes), 900000)
        raw = (out / 'review-pack.md').read_bytes()
        self.assertLessEqual(len(raw), pack.REVIEW_PACK_MAX_BYTES)
        text = raw.decode('utf-8')
        self.assertIn(f"- BASE: {manifest['base_sha']}", text)
        self.assertIn(f"- HEAD: {manifest['head_sha']}", text)
        self.assertIn(f"- Gate: **{manifest['gate']}**", text)
        self.assertIn(f"- Level: {manifest['effective_level']}", text)
        self.assertIn('scope=medium', text)
        self.assertIn('完整证据入口（同目录）', text)
        self.assertIn('review_bundle*.md', text)
        self.assertIn('diff.patch', text)
        self.assertIn('[字节上限]', text)
        self.assertIn('摘要截断；完整协议原文', text)
        self.assertEqual(len(manifest['changed_files']), 40)
        for row in manifest['changed_files']:
            self.assertIn(row['path'], text)

    def test_long_file_index_compacts_without_dropping_paths(self):
        out = self.root / 'out' / 'files'
        rows = [{'status': 'M', 'path': ('目' * 18) + f'/{index:04d}.py'} for index in range(950)]
        manifest = self.manifest(rows)
        self.assertGreater(pack._utf8_len(pack._core_header(manifest, out) + pack._files_block(manifest, out)), pack.REVIEW_PACK_MAX_BYTES)
        text = pack.render_pack(manifest, out)
        self.assertLessEqual(pack._utf8_len(text), pack.REVIEW_PACK_MAX_BYTES)
        self.assertIn('## Changed files（完整路径索引；950 项', text)
        self.assertIn('[字节上限]', text)
        self.assertNotIn('- M ', text)
        for row in rows:
            self.assertIn(row['path'], text)

    def test_mandatory_index_over_limit_reports_contract_conflict(self):
        out = self.root / 'out' / 'conflict'
        rows = [{'status': 'M', 'path': ('目' * 18) + f'/{index:04d}.py'} for index in range(1100)]
        manifest = self.manifest(rows)
        with self.assertRaises(ValueError) as ctx:
            pack.render_pack(manifest, out)
        self.assertIn('契约冲突', str(ctx.exception))
        self.assertIn('完整文件路径索引', str(ctx.exception))

    def test_small_pack_keeps_full_protocol_and_status_index(self):
        out = self.root / 'out' / 'small'
        rows = [{'status': 'M', 'path': 'src/a.py'}, {'status': 'A', 'path': 'src/b.py'}]
        manifest = self.manifest(rows, role='a4')
        protocol = {'path': str(self.protocol), 'sha256': 'abc123', 'degraded': False,
                    'sections': {name: f'协议内容-{name}\n' for name in pack.ANCHOR_ORDER['a4']}}
        text = pack.render_pack(manifest, out, protocol=protocol, profile={})
        self.assertLessEqual(pack._utf8_len(text), pack.REVIEW_PACK_MAX_BYTES)
        self.assertNotIn('[字节上限]', text)
        self.assertIn('锚点原文 100% 内联', text)
        self.assertIn('- M src/a.py', text)
        self.assertIn('- A src/b.py', text)
        self.assertIn('完整证据入口（同目录）', text)


if __name__ == '__main__':
    unittest.main()
