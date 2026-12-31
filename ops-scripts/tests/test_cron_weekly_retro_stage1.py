#!/usr/bin/env python3
"""Lightweight isolated unittest for cron_weekly_retro_stage1.py (fixture only, read-only)."""
import contextlib, copy, hashlib, importlib.util, io, json, os, sqlite3, subprocess, sys, tempfile, unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import cron_weekly_retro_stage1 as mod

CST = timezone(timedelta(hours=8))
AS_OF = '2026-12-31'
T0 = datetime(2026, 12, 31, tzinfo=CST).timestamp() - 3600
PATH_ENV_KEYS = ('PROJECT_A_REPO', 'SKILLS_REPO', 'SKILLS_WORKSPACE_ROOT', 'ORCA_SETUPS_REPO', 'PERFORMANCE_ROOT', 'PROFILE_DOC')


def make_git_repo(path, files, date=None):
    path.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        (path / name).write_text(text, encoding='utf-8')
    subprocess.run(['git', 'init', '-q'], cwd=path, check=True)
    subprocess.run(['git', 'add', '.'], cwd=path, check=True)
    env = dict(os.environ)
    if date:
        env.update({'GIT_AUTHOR_DATE': date, 'GIT_COMMITTER_DATE': date})
    subprocess.run(['git', '-c', 'user.name=Test', '-c', 'user.email=t@example.com', 'commit', '-q', '-m', 'init'], cwd=path, check=True, env=env)


def git_commit(path, name, text, date):
    (path / name).write_text(text, encoding='utf-8')
    subprocess.run(['git', 'add', '.'], cwd=path, check=True)
    env = dict(os.environ, GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
    subprocess.run(['git', '-c', 'user.name=Test', '-c', 'user.email=t@example.com', 'commit', '-q', '-m', name], cwd=path, check=True, env=env)


class WeeklyRetroTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.orca, self.claude, self.live = self.root / 'orca', self.root / 'claude', self.root / 'live'
        self.cfg = self.root / 'cfg.json'
        self._saved_env = dict(os.environ)
        self._build_fixture()
        for k in list(os.environ):
            if k.startswith('WEEKLY_RETRO_'):
                os.environ.pop(k)
        os.environ.update({'WEEKLY_RETRO_ORCA_ROOT': str(self.orca), 'WEEKLY_RETRO_CLAUDE_DIR': str(self.claude), 'WEEKLY_RETRO_LIVE_DIR': str(self.live), 'WEEKLY_RETRO_CONFIG': str(self.cfg)})

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._saved_env)
        self.tmp.cleanup()

    def _write(self, path, text, mtime=None):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def _build_fixture(self):
        r, o, c = self.root, self.orca, self.claude
        sd, bots = o / 'state', o / 'bots'
        sd.mkdir(parents=True)
        packs = r / 'packs'
        p_miss, p_over1, p_over2 = packs / 'pack_mr_101', packs / 'pack_item_7_r2', packs / 'pack_item_7_r3'
        p_multi, p_unknown, p_bare = packs / 'pack_multi_l3', packs / 'pack_unknown', packs / 'pack_bare_p2'
        self._write(p_miss / 'verdict.json', json.dumps({'p0': 0, 'p1': 0, 'blocking': False, 'p2_count': 1, 'summary': 'L1 审查通过，无阻断项；触发 ESCALATE_TO_L2'}))
        self._write(p_over1 / 'verdict.json', json.dumps({'p0': 0, 'p1': 1, 'blocking': True, 'p2_count': 2, 'summary': '本次验证范围：full；误报：已按设计，建议降级'}))
        self._write(p_over2 / 'verdict.json', json.dumps({'p0': 0, 'p1': 0, 'blocking': False, 'p2_count': 0, 'summary': '复核放行：无 ESCALATE_TO_L2'}))
        self._write(p_multi / 'verdict.json', json.dumps({'p0': 0, 'p1': 0, 'blocking': False, 'p2_count': 0, 'summary': 'L3 多席位通过；ESCALATE_TO_L2=false'}))
        self._write(p_unknown / 'verdict.json', json.dumps({'p0': 0, 'p1': 0, 'blocking': False, 'p2_count': 0, 'summary': '旧轮次通过；无需 ESCALATE_TO_L2'}))
        self._write(p_bare / 'verdict.json', json.dumps({'p0': 0, 'p1': 1, 'blocking': True, 'p2_count': 5, 'summary': '五项历史 P2 仅供 Owner 过目，无新增 P3'}))
        disp = {
            'ctx1': {'pack_dir': str(p_miss), 'role': 'reviewer', 'level': 'L1', 'round': 1, 'scope': 'medium', 'ts': T0},
            'ctx2': {'pack_dir': str(p_over1), 'role': 'a3', 'level': 'L2', 'round': 2, 'scope': 'medium', 'ts': T0 + 60},
            'ctx2b': {'pack_dir': str(p_over1), 'role': 'a4', 'level': 'L3', 'round': 2, 'scope': 'medium', 'ts': T0 + 70},
            'ctx3': {'pack_dir': str(p_over2), 'role': 'reviewer', 'level': 'L2', 'round': 3, 'scope': 'medium', 'ts': T0 + 120},
            'ctx4a': {'pack_dir': str(p_multi), 'role': 'a3', 'level': 'L3', 'round': 1, 'scope': 'medium', 'ts': T0 + 140},
            'ctx4b': {'pack_dir': str(p_multi), 'role': 'a3', 'level': 'L3', 'round': 1, 'scope': 'medium', 'ts': T0 + 150},
            'ctx4c': {'pack_dir': str(p_multi), 'role': 'a4', 'level': 'L3', 'round': 1, 'scope': 'medium', 'ts': T0 + 160},
            'ctx6': {'pack_dir': str(p_bare), 'role': 'a4', 'level': 'L2', 'round': 2, 'scope': 'medium', 'ts': T0 + 180},
        }
        self._write(sd / 'review_dispatches.json', json.dumps(disp))
        rounds = {'version': 1, 'keys': {
            'project_a/.git|item:7': [{'ts': T0 + 60, 'out_dir': str(p_over1), 'head_sha': 'b' * 40}, {'ts': T0 + 120, 'out_dir': str(p_over2), 'head_sha': 'b' * 40}],
            'lfg/.git|branch:main': [{'ts': T0 + 200 + i * 10, 'out_dir': str(p_miss), 'head_sha': ch * 40} for i, ch in enumerate('def')],
            'extra/.git|item:20': [{'ts': T0 + 170, 'out_dir': str(p_unknown), 'head_sha': '9' * 40}],
        }}
        self._write(sd / 'review_rounds.json', json.dumps(rounds))
        con = sqlite3.connect(sd / 'mr_item_ledger.sqlite')
        con.execute('CREATE TABLE mrs (repo TEXT, iid INTEGER, head_sha TEXT, state TEXT, draft INTEGER, author TEXT, title TEXT, merge_status TEXT, approval TEXT, ci_summary TEXT, unresolved_threads INTEGER, updated_at TEXT, last_synced_at TEXT, linked_item_ids TEXT)')
        con.executemany('INSERT INTO mrs VALUES (' + ','.join('?' * 14) + ')', [
            ('project_a', 101, 'a' * 40, 'open', 0, 'dev', 'Missed MR', 'unmerged', '', 'some_failed(2)', 2, '2026-12-30T10:00:00+08:00', '', '[99]'),
            ('project_a', 102, 'c' * 40, 'open', 0, 'dev', 'Flaky CI', 'unmerged', '', 'some_failed(3)', 0, '2026-12-30T11:00:00+08:00', '', '[]'),
            ('project_a', 103, 'f' * 40, 'closed', 0, 'dev', 'Old Closed MR', 'unmerged', '', 'some_failed(20)', 0, '2026-01-01T10:00:00+08:00', '2026-01-01T11:00:00+08:00', '[]'),
            ('project_a', 105, 'b' * 40, 'closed', 0, 'dev', 'Closed Same SHA', 'unmerged', '', '', 0, '2026-12-30T12:00:00+08:00', '', '[7]'),
            ('project_a', 106, 'b' * 40, 'open', 0, 'dev', 'Approved Same SHA', 'unmerged', 'yelu', '', 0, '2026-12-30T12:30:00+08:00', '', '[7]'),
        ])
        con.commit()
        con.close()
        self._write(sd / 'ci-watch.json', json.dumps({'version': 1, 'watches': {'project_a#101': {'last_status_summary': 'blocking_failed_waiting_running(1)'}, 'project_a#102': {'last_status_summary': 'terminal/failed'}}}))
        (bots / 'bot' / 'patrol' / 'scripts').mkdir(parents=True)
        (bots / 'bot-4' / 'scripts').mkdir(parents=True)
        self._write(bots / 'bot' / 'patrol' / 'packs' / 'threads-101.json', json.dumps({'data': {'merge_request': {'Number': 101}, 'repository': {'path': 'project_a'}, 'threads': [{'Status': 'open'}, {'Status': 'resolved'}]}}))
        ms = int(T0 * 1000)
        con = sqlite3.connect(o / 'bot-items.sqlite')
        con.execute('CREATE TABLE items (uid TEXT, number INTEGER, title TEXT, description TEXT, status TEXT, updated_at INTEGER)')
        con.execute('CREATE TABLE item_events (id INTEGER, item_uid TEXT, kind TEXT, actor TEXT, data TEXT, created_at INTEGER)')
        con.executemany('INSERT INTO items VALUES (?,?,?,?,?,?)', [
            ('u7', 7, '[scope:medium] Item 7 返工样本', '反复返工', 'in_progress', ms),
            ('u8', 8, 'Item 8 线上画像 P99 实机压测', '待共建', 'open', ms - 1000),
            ('u9', 9, 'Item 9 普通条目', '普通描述', 'open', ms),
            ('u10', 10, 'Item 10 普通条目', '普通描述', 'open', ms),
            ('u11', 11, 'Item 11 普通条目', '普通描述', 'open', ms),
            ('u12', 12, '[scope:small] 需求变更扩范围', '普通描述', 'in_progress', ms),
        ])
        con.executemany('INSERT INTO item_events VALUES (?,?,?,?,?,?)', [
            (1, 'u7', 'linked', 'x', json.dumps({'links': ['dispatch:d1', 'dispatch:d2', 'dispatch:d3', 'dispatch:d4']}), ms),
            (2, 'u7', 'commented', 'x', json.dumps({'text': 'R3 返工 打回'}), ms + 10),
            (3, 'u7', 'commented', 'x', json.dumps({'text': 'R4 重审'}), ms + 20),
            (4, 'u7', 'commented', 'x', json.dumps({'text': 'rework 第5次'}), ms + 30),
            (5, 'u8', 'commented', 'x', json.dumps({'text': '实机压测 P99 结论推翻旧基线'}), ms + 40),
            (6, 'u9', 'edited', 'x', json.dumps({'fields': {'title': {'from': '旧标题', 'to': '新标题 线上画像 P99 基线更新'}, 'doneMeans': {'from': '旧目标', 'to': '完成 MLU580 SLA 实机压测'}}}), ms + 50),
            (7, 'u10', 'made', 'x', json.dumps({'title': '普通', 'status': 'planned', 'doneMeans': '完成 QPS SLA 实机压测并推翻旧基线'}), ms + 60),
            (8, 'u11', 'edited', 'x', json.dumps({'fields': {'title': {'from': '旧标题 线上画像 P99', 'to': '新标题普通'}}}), ms + 70),
            (9, 'u12', 'commented', 'x', json.dumps({'text': 'R3 返工'}), ms + 80),
            (10, 'u12', 'commented', 'x', json.dumps({'text': 'R4 重审'}), ms + 90),
            (11, 'u12', 'commented', 'x', json.dumps({'text': 'rework 第3次'}), ms + 100),
        ])
        con.commit()
        con.close()
        con = sqlite3.connect(o / 'bot-work.sqlite')
        con.execute('CREATE TABLE bot_work (id INTEGER, bot_id TEXT, dispatch_id TEXT, created_at INTEGER)')
        con.executemany('INSERT INTO bot_work VALUES (?,?,?,?)', [(i, 'bot-3', f'd{i}', ms + i) for i in range(1, 5)])
        con.commit()
        con.close()
        prof = self._write(bots / 'shared-rules' / 'production-reality-profile.md', '# 线上画像\n## 一、总览\n正文\n## 二、基线缺口\n- **待共建**：P99 基线\n- **待共建**：MLU580 并发\n> 引用 待共建 不算\n', T0 - 3600)
        self._write(bots / 'shared-rules' / 'big.md', '# big\n' + 'x' * 9000 + '\n', T0 - 100)
        self._write(bots / 'shared-rules' / 'helper.py', 'print(1)\n', T0 - 100)
        perf = r / 'performance'
        self._write(perf / 'summary.md', '# L20 压测结论\nP99 吞吐 SLA 结论：提升 20%\n', T0 - 1800)
        self._write(perf / 'bench-runner' / 'summary.md', '# 噪声\nP99 不应采集\n', T0 - 1800)
        self._write(perf / 'tables.md', '# 噪声\nP99\n', T0 - 1800)
        mem = bots / 'bot-3' / 'memory'
        self._write(mem / 'note.md', '- 线上画像 P99 实机压测 结论\n', T0 - 900)
        self._write(mem / 'handoff-cards' / 'x.md', '线上画像 P99\n', T0 - 900)
        self._write(mem / 'daily-review-x.md', '线上画像 P99\n', T0 - 900)
        self._write(mem / 'archive' / 'old.md', '旧归档\n', T0 - 40 * 86400)
        self._write(mem / 'dormant.md', '休眠文档\n', T0 - 30 * 86400)
        self._write(mem / 'dup.md', '重名\n', T0 - 100)
        for b in ('bot', 'bot-2', 'bot-3', 'bot-4', 'bot-5'):
            bd = bots / b
            (bd / 'memory').mkdir(parents=True, exist_ok=True)
            (bd / 'skills').mkdir(exist_ok=True)
            self._write(bd / 'SOUL.md', '# soul\n', T0 - 100)
            self._write(bd / 'MEMORY.md', '# mem\n', T0 - 100)
        self._write(bots / 'bot-4' / 'memory' / 'dup.md', '重名\n', T0 - 100)
        self._write(bots / 'bot' / 'skills' / 'foo' / 'SKILL.md', '# skill\n')
        self._write(bots / 'bot' / 'skills' / 'stray.md', 'stray doc\n')
        self._write(bots / 'bot-3' / 'skills' / 'bar' / 'SKILL.md', '# skill\n')
        ws = r / 'skills_ws'
        (ws / 'proj-evidence-1').mkdir(parents=True)
        self._write(c / 'hooks' / 'hook.py', 'x = 1\n' * 5)
        (c / 'skills').mkdir(parents=True)
        (r / 'real_skill').mkdir()
        (c / 'skills' / 'ok').symlink_to(r / 'real_skill')
        (c / 'skills' / 'broken').symlink_to(r / 'missing_target')
        make_git_repo(r / 'project_a', {'a.py': 'x = 1\n' * 10, 'b.py': 'x = 1\n' * 10}, date='2026-12-30T12:00:00+08:00')
        make_git_repo(r / 'skills_repo', {'s.py': 'y = 2\n' * 5}, date='2026-12-30T12:00:00+08:00')
        make_git_repo(r / 'orca_setups', {'setup.py': 'z = 3\n' * 4}, date='2026-12-30T12:00:00+08:00')
        self._write(self.cfg, json.dumps({
            'window_days': 7, 'max_pack_bytes': 14000, 'skip_sections': [], 'skip_project_a': True,
            'skip_project_a_reason': '大重构（#28–#31）完成前暂跳过精简', 'keep_archive_weeks': 2,
            'paths': {'project_a_repo': str(r / 'project_a'), 'skills_repo': str(r / 'skills_repo'), 'skills_workspace_root': str(ws), 'orca_setups_repo': str(r / 'orca_setups'), 'performance_root': str(perf), 'profile_doc': str(prof)},
        }))

    def _run(self, *args):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = mod.main(list(args))
        out = buf.getvalue().strip()
        return rc, (json.loads(out) if out else None), out

    def test_01_full_synthetic_sections(self):
        out = self.root / 'out_full'
        rc, data, _ = self._run('--dry-run', '--out-dir', str(out), '--as-of', AS_OF, '--config', str(self.cfg))
        self.assertEqual(rc, 0)
        self.assertTrue(data['ok'])
        self.assertEqual(data['trimLevel'], 0)
        self.assertLessEqual(data['packBytes'], 14000)
        pack = (out / 'weekly_retro_pack.md').read_text(encoding='utf-8')
        self.assertLessEqual(len(pack.encode('utf-8')), 14000)
        self.assertEqual(sum(1 for ln in pack.splitlines() if ln.startswith('## ')), 4)
        for title in mod.TITLES.values():
            self.assertIn(title, pack)
        snap = json.loads((out / 'weekly_retro_snapshot.json').read_text(encoding='utf-8'))
        rev = snap['review']
        self.assertEqual(rev['stats']['runs'], 6)
        self.assertEqual(rev['stats']['dispatches'], 8)
        self.assertEqual(rev['stats']['levels'], {'L1': 1, 'L2': 2, 'L3': 2, 'unknown': 1})
        self.assertEqual(sum(rev['stats']['levels'].values()), rev['stats']['runs'])
        self.assertEqual(rev['stats']['escalate_to_l2'], 1)
        self.assertTrue(any('101' in c['id'] and any('CI' in s for s in c['signals']) for c in rev['missed']))
        over = rev['overstrict']
        self.assertTrue(any('误报' in c['summary'] for c in over))
        self.assertFalse(any('五项历史 P2' in c['summary'] for c in over))
        self.assertTrue(any('MR同SHA已approved' in c['signals'] for c in over if '误报' in c['summary']))
        self.assertFalse(any(s.startswith('MR同SHA已closed') or s.startswith('MR同SHA已open') for c in over for s in c['signals']))
        rw = snap['rework']
        self.assertGreaterEqual(rw['counts']['multi_round'], 2)
        keys = {s['key'] for s in rw['samples']}
        self.assertIn('item:7', keys)
        self.assertIn('item:12', keys)
        self.assertIn('mr:project_a#102', keys)
        self.assertIn('lfg', keys)
        self.assertNotIn('lfg/.git', keys)
        self.assertNotIn('mr:project_a#103', keys)
        self.assertFalse(any('Old Closed MR' in s['name'] or 'Old Closed MR' in s['summary'] for s in rw['samples']))
        self.assertFalse(any('.git' in s['repos'] for s in rw['samples']))
        by_key = {s['key']: s for s in rw['samples']}
        self.assertEqual(by_key['item:7']['repos'], 'project_a')
        self.assertEqual(by_key['lfg']['repos'], 'lfg')
        self.assertNotEqual(by_key['item:7']['bucket'], mod.BUCKETS[0][0])
        self.assertEqual(by_key['item:12']['bucket'], mod.BUCKETS[0][0])
        self.assertEqual(rw['counts']['work_rows_7d'], 4)
        pf = snap['profile']
        self.assertTrue(pf['profile']['exists'])
        self.assertEqual(len(pf['profile']['todo']), 2)
        self.assertTrue(any(c['after_profile'] for c in pf['clues']))
        self.assertTrue(any(c['source'] == 'performance' and c['path'] == 'summary.md' for c in pf['clues']))
        self.assertFalse(any('bench-runner' in c['path'] or c['path'] == 'tables.md' for c in pf['clues']))
        self.assertTrue(any(c['source'] == 'memory' and 'note.md' in c['path'] for c in pf['clues']))
        self.assertFalse(any('handoff-cards' in c['path'] or 'daily-review-' in c['path'] for c in pf['clues']))
        self.assertTrue(any(c['source'] == 'item_event' and c['path'] == '9' and '线上画像 P99' in c['snippet'] and 'MLU580' in c['snippet'] for c in pf['clues']))
        self.assertTrue(any(c['source'] == 'item_event' and c['path'] == '10' and 'QPS' in c['snippet'] and '推翻' in c['snippet'] for c in pf['clues']))
        self.assertFalse(any(c['source'] == 'item_event' and c['path'] == '11' for c in pf['clues']))
        self.assertTrue(any('推翻' in c['snippet'] for c in pf['overthrow_candidates']))
        self.assertTrue(any(c['path'] == '10' and '推翻' in c['snippet'] for c in pf['overthrow_candidates']))
        self.assertTrue(snap['assets']['project_a']['skipped'])
        self.assertGreater(snap['assets']['skills']['repo']['files'], 0)
        self.assertEqual(snap['assets']['skills']['claude_skills'], {'total': 2, 'broken': 1, 'broken_names': ['broken']})
        self.assertEqual(snap['assets']['skills']['bot_skills']['stray_root_docs'], ['bot/stray.md'])
        self.assertGreater(snap['assets']['local_setup']['groups']['hooks']['files'], 0)
        self.assertTrue(any(x['path'] == 'big.md' for x in snap['assets']['rules_memory']['shared_rules']['over_8k']))
        self.assertTrue(any(x['name'] == 'dup.md' for x in snap['assets']['rules_memory']['duplicate_names']))
        rm = snap['assets']['rules_memory']
        self.assertEqual(rm['total_lines'], rm['active']['lines'] + rm['archive']['lines'] + rm['shared_rules']['lines'])
        self.assertEqual(rm['total_files'], rm['active']['files'] + rm['archive']['files'] + rm['shared_rules']['files'])
        self.assertGreater(rm['shared_rules']['lines'], 0)
        self.assertEqual(rm['delta_label'], 'Week-0 基线')
        self.assertIn(f"| 规则与记忆 | {rm['total_files']} | {rm['total_lines']} | Week-0 基线 |", pack)
        self.assertIn('dormant.md', pack)

    def test_02_project_a_default_skip_and_include_switch(self):
        out = self.root / 'out_skip'
        rc, data, _ = self._run('--dry-run', '--out-dir', str(out), '--as-of', AS_OF, '--config', str(self.cfg))
        self.assertEqual(rc, 0)
        snap = json.loads((out / 'weekly_retro_snapshot.json').read_text(encoding='utf-8'))
        self.assertTrue(snap['assets']['project_a']['skipped'])
        self.assertIn('⏸️ 暂跳过', (out / 'weekly_retro_pack.md').read_text(encoding='utf-8'))
        out2 = self.root / 'out_inc'
        rc, data, _ = self._run('--include-project_a', '--dry-run', '--out-dir', str(out2), '--as-of', AS_OF, '--config', str(self.cfg))
        self.assertEqual(rc, 0)
        snap2 = json.loads((out2 / 'weekly_retro_snapshot.json').read_text(encoding='utf-8'))
        mt = snap2['assets']['project_a']
        self.assertFalse(mt['skipped'])
        self.assertEqual(mt['files'], 2)
        self.assertGreaterEqual(len(mt['duplicates']), 1)
        self.assertNotIn('⏸️ 暂跳过', (out2 / 'weekly_retro_pack.md').read_text(encoding='utf-8'))

    def test_03_week0_skips_review_and_project_a(self):
        out = self.root / 'out_w0'
        rc, data, _ = self._run('--week0', '--dry-run', '--out-dir', str(out), '--as-of', AS_OF, '--config', str(self.cfg))
        self.assertEqual(rc, 0)
        self.assertTrue(data['ok'])
        self.assertEqual(data['label'], 'Week-0')
        self.assertIn('review', data['skipped'])
        self.assertTrue(any(s.startswith('project_a(') for s in data['skipped']))
        snap = json.loads((out / 'weekly_retro_snapshot.json').read_text(encoding='utf-8'))
        self.assertEqual(snap['review'], {'skipped': True})
        self.assertTrue(snap['assets']['project_a']['skipped'])
        pack = (out / 'weekly_retro_pack.md').read_text(encoding='utf-8')
        self.assertIn(mod.REVIEW_SKIP_LINE, pack)
        for title in mod.TITLES.values():
            self.assertIn(title, pack)
        self.assertFalse(any(w.startswith('error:') for w in data['warnings']))
        out_skip = self.root / 'out_skip_sec'
        rc, data, _ = self._run('--skip-sections', 'rework,assets', '--dry-run', '--out-dir', str(out_skip), '--as-of', AS_OF, '--config', str(self.cfg))
        self.assertEqual(rc, 0)
        self.assertEqual(data['sections'], {'review': 'collected', 'rework': 'skipped', 'profile': 'collected', 'assets': 'skipped'})
        snap2 = json.loads((out_skip / 'weekly_retro_snapshot.json').read_text(encoding='utf-8'))
        self.assertEqual(snap2['rework'], {'skipped': True})
        self.assertEqual(snap2['assets'], {'skipped': True})

    def test_04_extreme_input_deterministic_trim(self):
        out = self.root / 'out_base'
        self._run('--dry-run', '--out-dir', str(out), '--as-of', AS_OF, '--config', str(self.cfg))
        big = json.loads((out / 'weekly_retro_snapshot.json').read_text(encoding='utf-8'))
        long = '超长中文摘要与交叉信号' * 40
        big['review']['missed'] = [{'id': f'MR project_a#{i}', 'summary': long, 'signals': ['CI blocking_failed', 'unresolved_threads=9'], 'ts': T0, 'dir': f'/tmp/p{i}'} for i in range(80)]
        big['review']['overstrict'] = [{'id': f'MR project_a#{i}', 'summary': long, 'signals': ['关键词:误报', '同SHA后续放行'], 'ts': T0, 'dir': f'/tmp/o{i}'} for i in range(80)]
        big['rework']['samples'] = [{'key': f'item:{i}', 'name': '超长返工样本' * 10, 'summary': long, 'metric': 'R=9 SHA=8 disp=12 workers=9 评论=12 CI失败=5', 'repos': 'project_a,shared-skills', 'bucket': '其他', 'score': 999 - i, 'reasons': ['强审>=2轮']} for i in range(120)]
        big['profile']['clues'] = [{'source': 'item', 'path': f'item:{i}', 'title': '画像线索' * 20, 'ts': T0, 'snippet': long, 'after_profile': True, 'overthrow': True} for i in range(120)]
        big['profile']['overthrow_candidates'] = big['profile']['clues'][:60]
        sk = big['assets']['skills']
        sk['repo']['top_files'] = [{'path': f'very/long/path/{i}.py', 'lines': 9000 + i, 'bytes': 300000 + i} for i in range(80)]
        sk['repo']['duplicates'] = [[f'dup/a{i}.py', f'dup/b{i}.py', f'dup/c{i}.py'] for i in range(40)]
        sk['repo']['dormant'] = [f'old/file{i}.md' for i in range(80)]
        sk['bot_skills']['stray_root_docs'] = [f'bot-3/stray{i}.md' for i in range(80)]
        rm = big['assets']['rules_memory']
        rm['top_big'] = [{'path': f'big/file{i}.md', 'bytes': 90000 + i} for i in range(80)]
        rm['dormant'] = [{'path': f'dormant/file{i}.md', 'days': 90 + i} for i in range(80)]
        rm['duplicate_names'] = [{'name': f'dup{i}.md', 'paths': ['a', 'b']} for i in range(80)]
        ls = big['assets']['local_setup']
        ls['top_scripts'] = [{'path': f'/x/script{i}.py', 'name': f'script{i}.py', 'lines': 5000 + i, 'bytes': 100000 + i} for i in range(80)]
        ls['suspects'] = [{'path': f'/x/shadow{i}.py', 'name': f'shadow{i}.py', 'lines': 10, 'bytes': 100, 'mtime': T0, 'reasons': ['shadow/bak', '>14d未动且非cron引用'], 'days': 99} for i in range(80)]
        md1, level1 = mod.build_pack(big, 14000)
        md2, level2 = mod.build_pack(big, 14000)
        self.assertEqual((md1, level1), (md2, level2))
        self.assertGreater(level1, 0)
        self.assertLessEqual(len(md1.encode('utf-8')), 14000)
        self.assertEqual(md1.encode('utf-8').decode('utf-8'), md1)
        self.assertTrue(md1.endswith('\n'))
        for title in mod.TITLES.values():
            self.assertIn(title, md1)
        with self.assertRaises(ValueError):
            mod.build_pack(big, 100)

    def test_05_deliver_dry_run_strips_identity_and_fixed_args(self):
        brief = self._write(self.root / 'brief.md', '# 周简报\n- 事实\n')
        injected = ['ORCA_AGENT_SESSION_ID', 'ORCA_SESSION_ID', 'ORCA_CHAT_SCRATCH_DIR', 'CLAUDECODE', 'CLAUDE_CODE_ENTRYPOINT', 'CLAUDE_CODE_SSE_PORT']
        for k in injected:
            os.environ[k] = 'secret-' + k
        with mock.patch.object(mod, 'run_cmd', side_effect=AssertionError('dry-run must not send')):
            rc, data, _ = self._run('--deliver', str(brief), '--dry-run', '--to', 'bot:Planner')
        self.assertEqual(rc, 0)
        self.assertTrue(data['ok'])
        self.assertFalse(data['sent'])
        self.assertEqual(data['mode'], 'deliver-dry-run')
        for k in injected:
            self.assertIn(k, data['strippedEnvKeys'])
        cmd = data['command']
        self.assertEqual(cmd[cmd.index('--from') + 1], 'orca:background-tasks')
        self.assertEqual(cmd[cmd.index('--chat') + 1], 'new')
        self.assertEqual(cmd[cmd.index('--type') + 1], 'handoff')
        self.assertEqual(cmd[cmd.index('--to') + 1], 'bot:Planner')
        self.assertNotRegex(' '.join(cmd), r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')
        self.assertTrue(all(data['checks'].values()))
        self.assertIn('接收新对话首轮仅输出 NO_REPLY', mod.SILENT_TAIL)

    def test_06_deliver_receipt_messageid_and_clean_env(self):
        brief = self._write(self.root / 'brief2.md', '# 周简报\n')
        os.environ['ORCA_SESSION_ID'], os.environ['CLAUDE_CODE_X'] = 's1', 'x'
        captured = {}
        def fake_run(cmd, timeout=30, env=None):
            captured['cmd'], captured['env'] = cmd, dict(env or {})
            captured['body'] = Path(cmd[cmd.index('--body-file') + 1]).read_text(encoding='utf-8')
            return 0, json.dumps({'ok': True, 'result': {'messageId': 'msg_abc123'}}), ''
        with mock.patch.object(mod, 'run_cmd', side_effect=fake_run):
            rc, data, _ = self._run('--deliver', str(brief), '--to', 'bot:Planner')
        self.assertEqual(rc, 0)
        self.assertTrue(data['ok'])
        self.assertTrue(data['sent'])
        self.assertEqual(data['messageId'], 'msg_abc123')
        self.assertNotIn('ORCA_SESSION_ID', captured['env'])
        self.assertFalse(any(k.startswith('CLAUDE_CODE_') for k in captured['env']))
        self.assertIn('TZ', captured['env'])
        self.assertIn('NO_REPLY', captured['body'])
        self.assertEqual(captured['cmd'][captured['cmd'].index('--from') + 1], 'orca:background-tasks')
        with mock.patch.object(mod, 'run_cmd', return_value=(0, json.dumps({'ok': True, 'result': {}}), '')):
            rc2, data2, _ = self._run('--deliver', str(brief), '--to', 'bot:Planner')
        self.assertEqual(rc2, 2)
        self.assertFalse(data2['ok'])
        self.assertTrue(data2['sent'])

    def test_07_readonly_sqlite_and_fixture_unchanged(self):
        files = [self.orca / 'state' / 'mr_item_ledger.sqlite', self.orca / 'bot-items.sqlite', self.orca / 'bot-work.sqlite', self.orca / 'state' / 'review_rounds.json', self.orca / 'state' / 'review_dispatches.json']
        before = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
        calls, real_connect = [], sqlite3.connect
        def spy(*a, **kw):
            calls.append((a, kw))
            return real_connect(*a, **kw)
        with mock.patch.object(mod.sqlite3, 'connect', side_effect=spy):
            rc, data, _ = self._run('--dry-run', '--out-dir', str(self.root / 'out_ro'), '--as-of', AS_OF, '--config', str(self.cfg))
        self.assertEqual(rc, 0)
        self.assertGreaterEqual(len(calls), 3)
        for a, kw in calls:
            self.assertTrue(kw.get('uri'))
            self.assertIn('mode=ro', a[0])
        after = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
        self.assertEqual(before, after)
        self.assertFalse((self.orca / 'state' / 'mr_item_ledger.sqlite-wal').exists())

    def test_08_missing_sources_degrade_to_warnings(self):
        empty = self.root / 'empty'
        empty.mkdir()
        overrides = {'WEEKLY_RETRO_ORCA_ROOT': str(empty / 'orca'), 'WEEKLY_RETRO_CLAUDE_DIR': str(empty / 'claude'), 'WEEKLY_RETRO_CONFIG': str(empty / 'no-such-config.json')}
        overrides.update({'WEEKLY_RETRO_' + k: str(empty / ('p_' + k)) for k in PATH_ENV_KEYS})
        saved = {k: os.environ.get(k) for k in overrides}
        os.environ.update(overrides)
        try:
            out = self.root / 'out_empty'
            rc, data, _ = self._run('--dry-run', '--out-dir', str(out), '--as-of', AS_OF)
        finally:
            for k, v in saved.items():
                if v is None: os.environ.pop(k, None)
                else: os.environ[k] = v
        self.assertEqual(rc, 0)
        self.assertTrue(data['ok'])
        self.assertGreaterEqual(data['warningCount'], 5)
        self.assertTrue(any(w.startswith('config_missing:') for w in data['warnings']))
        self.assertTrue(any(w.startswith('missing:') for w in data['warnings']))
        pack = (out / 'weekly_retro_pack.md').read_text(encoding='utf-8')
        for title in mod.TITLES.values():
            self.assertIn(title, pack)
        self.assertLessEqual(len(pack.encode('utf-8')), 14000)

    def test_09_live_archive_prune_and_atomic_write(self):
        self.live.mkdir(exist_ok=True)
        (self.live / 'weekly_retro_2026-12-20.json').write_text('{}', encoding='utf-8')
        (self.live / 'weekly_retro_2026-12-27.json').write_text('{}', encoding='utf-8')
        (self.live / 'weekly_retro_2026-12-28.json').write_text(json.dumps({'meta': {'as_of': '2026-12-28'}, 'assets': {'rules_memory': {'total_lines': 0}}}), encoding='utf-8')
        rc, data, _ = self._run('--live', '--as-of', AS_OF, '--config', str(self.cfg))
        self.assertEqual(rc, 0)
        self.assertEqual(data['mode'], 'live')
        self.assertTrue((self.live / 'weekly_retro_pack.md').is_file())
        self.assertTrue((self.live / 'weekly_retro_snapshot.json').is_file())
        archives = sorted(p.name for p in self.live.glob('weekly_retro_????-??-??.json'))
        self.assertEqual(archives, ['weekly_retro_2026-12-28.json', 'weekly_retro_2026-12-31.json'])
        self.assertFalse(any(p.name.startswith('.tmp_weekly_retro_') for p in self.live.iterdir()))
        snap1 = json.loads((self.live / 'weekly_retro_snapshot.json').read_text(encoding='utf-8'))
        delta1 = snap1['assets']['rules_memory']['delta_lines']
        self.assertGreater(delta1, 0)
        self.assertEqual(delta1, snap1['assets']['rules_memory']['total_lines'])
        rc2, data2, _ = self._run('--live', '--as-of', AS_OF, '--config', str(self.cfg))
        self.assertEqual(rc2, 0)
        snap2 = json.loads((self.live / 'weekly_retro_snapshot.json').read_text(encoding='utf-8'))
        self.assertTrue(snap2['assets']['rules_memory']['delta_label'].startswith('周净增 '))
        self.assertEqual(snap2['assets']['rules_memory']['delta_lines'], delta1)

    def test_10_r2_p1_regressions_table_driven(self):
        esc_cases = [
            ('无 ESCALATE_TO_L2', False), ('ESCALATE_TO_L2=false', False), ('ESCALATE_TO_L2: false', False),
            ('不需ESCALATE_TO_L2', False), ('无额外 ESCALATE_TO_L2', False), ('未触发 ESCALATE_TO_L2', False),
            ('非 ESCALATE_TO_L2', False), ('not ESCALATE_TO_L2', False), ('无新增 ESCALATE_TO_L2', False),
            ('ESCALATE_TO_L2', True), ('触发 ESCALATE_TO_L2', True), ('ESCALATE_TO_L2=true', True),
            ('需 ESCALATE_TO_L2', True), ('无阻断项，需 ESCALATE_TO_L2', True),
        ]
        for text, expected in esc_cases:
            with self.subTest(escalate=text):
                self.assertEqual(mod.has_escalate(text), expected)
        for key, expected in (('~/Workspace/project_a/.git|item:7', 'project_a'), ('lfg/.git|branch:main', 'lfg'), ('/a/b/torch.git|item:1', 'torch'), ('plain|item:2', 'plain')):
            with self.subTest(repo_key=key):
                self.assertEqual(mod.repo_name(key), expected)
        ev_cases = [
            ('edited', {'fields': {'title': {'from': '旧标题', 'to': '新标题 线上画像'}, 'doneMeans': {'from': '旧目标', 'to': '完成 MLU580 SLA'}}}, ['新标题 线上画像', 'MLU580 SLA'], ['旧标题', '旧目标']),
            ('edited', {'fields': {'title': {'from': '旧 线上画像', 'to': '普通标题'}}}, ['普通标题'], ['旧', '线上画像']),
            ('edited', {'fields': {'title': '直接字符串'}}, ['直接字符串'], []),
            ('made', {'title': '普通', 'doneMeans': '完成 QPS SLA 实机压测'}, ['QPS SLA'], []),
            ('made', {'doneMeans': {'from': '旧目标', 'to': '新目标 P99'}}, ['新目标 P99'], ['旧目标']),
            ('commented', {'text': 'R3 返工'}, ['R3 返工'], []),
            ('linked', {'links': ['dispatch:d1']}, [], ['dispatch']),
        ]
        for kind, obj, must, must_not in ev_cases:
            with self.subTest(kind=kind, obj=obj):
                text = mod.event_text(kind, obj)
                for token in must: self.assertIn(token, text)
                for token in must_not: self.assertNotIn(token, text)
        repo = self.root / 'git_window'
        make_git_repo(repo, {'old.txt': 'a\nb\nc\n'}, date='2026-12-16T12:00:00+08:00')
        git_commit(repo, 'mid.txt', 'm1\nm2\n', '2026-12-28T12:00:00+08:00')
        git_commit(repo, 'future.txt', 'f1\n', '2027-01-02T12:00:00+08:00')
        def span(as_of):
            d = datetime.strptime(as_of, '%Y-%m-%d').replace(tzinfo=CST)
            return d.timestamp() - 6 * 86400, d.timestamp() + 86400
        s31, e31 = span('2026-12-31')
        s20, e20 = span('2026-12-20')
        for label, s, e, net, dormant_in, dormant_out in (('2026-12-31', s31, e31, 2, 'old.txt', 'mid.txt'), ('2026-12-20', s20, e20, 3, 'mid.txt', 'old.txt')):
            with self.subTest(git_window=label):
                self.assertEqual(mod.git_numstat(repo, s, e), (net, 0))
                warnings = []
                gs = mod.git_stats(repo, warnings, 'git_window', s, e)
                self.assertEqual(warnings, [])
                self.assertEqual(gs['net_7d'], net)
                self.assertIn(dormant_in, gs['dormant'])
                self.assertNotIn(dormant_out, gs['dormant'])

    def test_11_assets_shared_rules_delta_and_baseline_guard(self):
        out0 = self.root / 'out_r2_base'
        rc, _, _ = self._run('--dry-run', '--out-dir', str(out0), '--as-of', AS_OF, '--config', str(self.cfg))
        self.assertEqual(rc, 0)
        snap0 = json.loads((out0 / 'weekly_retro_snapshot.json').read_text(encoding='utf-8'))
        rm0 = snap0['assets']['rules_memory']
        self.assertEqual(rm0['delta_label'], 'Week-0 基线')
        self.assertEqual(rm0['total_lines'], rm0['active']['lines'] + rm0['archive']['lines'] + rm0['shared_rules']['lines'])
        self.assertGreater(rm0['shared_rules']['lines'], 0)
        self.live.mkdir(exist_ok=True)
        baseline = rm0['total_lines'] - 5
        (self.live / 'weekly_retro_2026-12-24.json').write_text(json.dumps({'meta': {'as_of': '2026-12-24'}, 'assets': {'rules_memory': {'total_lines': baseline}}}), encoding='utf-8')
        out1 = self.root / 'out_r2_delta'
        rc, _, _ = self._run('--dry-run', '--out-dir', str(out1), '--as-of', AS_OF, '--config', str(self.cfg))
        self.assertEqual(rc, 0)
        snap1 = json.loads((out1 / 'weekly_retro_snapshot.json').read_text(encoding='utf-8'))
        rm1 = snap1['assets']['rules_memory']
        self.assertEqual(rm1['delta_lines'], 5)
        self.assertEqual(rm1['delta_label'], '周净增 +5 行')
        self.assertEqual(rm1['total_lines'], rm0['total_lines'])
        pack1 = (out1 / 'weekly_retro_pack.md').read_text(encoding='utf-8')
        self.assertIn(f"| 规则与记忆 | {rm1['total_files']} | {rm1['total_lines']} | 周净增 +5 行 |", pack1)
        same_live = self.root / 'live_same'
        same_live.mkdir()
        (same_live / f'weekly_retro_{AS_OF}.json').write_text(json.dumps({'meta': {'as_of': AS_OF}, 'assets': {'rules_memory': {'total_lines': rm0['total_lines']}}}), encoding='utf-8')
        prev_file = self.root / 'same_day_snapshot.json'
        prev_file.write_text(json.dumps({'meta': {'as_of': AS_OF}, 'assets': {'rules_memory': {'total_lines': rm0['total_lines']}}}), encoding='utf-8')
        old_live = os.environ['WEEKLY_RETRO_LIVE_DIR']
        os.environ['WEEKLY_RETRO_LIVE_DIR'] = str(same_live)
        try:
            out2 = self.root / 'out_r2_same'
            rc, _, _ = self._run('--dry-run', '--out-dir', str(out2), '--as-of', AS_OF, '--config', str(self.cfg))
            self.assertEqual(rc, 0)
            rm2 = json.loads((out2 / 'weekly_retro_snapshot.json').read_text(encoding='utf-8'))['assets']['rules_memory']
            self.assertEqual(rm2['delta_label'], 'Week-0 基线')
            self.assertIsNone(rm2['delta_lines'])
            os.environ['WEEKLY_RETRO_PREV_SNAPSHOT'] = str(prev_file)
            out3 = self.root / 'out_r2_prev_same'
            rc, _, _ = self._run('--dry-run', '--out-dir', str(out3), '--as-of', AS_OF, '--config', str(self.cfg))
            self.assertEqual(rc, 0)
            rm3 = json.loads((out3 / 'weekly_retro_snapshot.json').read_text(encoding='utf-8'))['assets']['rules_memory']
            self.assertEqual(rm3['delta_label'], 'Week-0 基线')
            self.assertIsNone(rm3['delta_lines'])
        finally:
            os.environ.pop('WEEKLY_RETRO_PREV_SNAPSHOT', None)
            os.environ['WEEKLY_RETRO_LIVE_DIR'] = old_live


    def test_12_default_out_dir_uses_workspace_tmp_env(self):
        saved = dict(os.environ)
        try:
            for env_tmp, expected in (
                (str(self.root / 'managed-tmp'), os.path.join(str(self.root / 'managed-tmp'), 'artifacts', 'weekly-retro-dryrun')),
                (None, '~/Workspace/.tmp/artifacts/weekly-retro-dryrun'),
            ):
                env = dict(saved)
                if env_tmp is None:
                    env.pop('ORCA_WORKSPACE_TMP_ROOT', None)
                else:
                    env['ORCA_WORKSPACE_TMP_ROOT'] = env_tmp
                spec = importlib.util.spec_from_file_location('weekly_retro_defaults_probe', SCRIPTS / 'cron_weekly_retro_stage1.py')
                m = importlib.util.module_from_spec(spec)
                os.environ.clear()
                os.environ.update(env)
                spec.loader.exec_module(m)
                self.assertEqual(m.DEFAULT_OUT_DIR, expected)
                self.assertEqual(m.DEFAULT_LIVE_DIR, '~/.orca/bots/bot/patrol/packs')
        finally:
            os.environ.clear()
            os.environ.update(saved)


if __name__ == '__main__':
    unittest.main()
