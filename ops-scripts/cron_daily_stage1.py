#!/usr/bin/env python3
"""Zero-token local cron for Daily Review Stage 1 + Stage 2 draft/publish gates (Item 374 v3)."""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any

SSOT_LIMITS: dict[str, int] = {
    'soul_max_bytes': 8192,
    'memory_md_max_bytes': 8192,
    'memory_dir_max_files': 10,
    'memory_file_max_bytes': 8192,
    'memory_dir_max_bytes': 51200,
    'empty_stub_max_bytes': 512,
    'shared_rules_file_warn_bytes': 12288,
    'shared_rules_file_max_bytes': 16384,
    'shared_rules_total_max_bytes': 92160,
    'dup_paragraph_min_chars': 120,
}

def _load_local_profile() -> dict[str, Any]:
    path = os.environ.get('ORCA_LOCAL_PROFILE') or os.path.expanduser('~/.orca/local-profile.json')
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}
_PROFILE = _load_local_profile(); _CFG = _PROFILE.get('stage1') if isinstance(_PROFILE.get('stage1'), dict) else {}; _BOTS_MAP = _PROFILE.get('bots') if isinstance(_PROFILE.get('bots'), dict) else {}; HOME = str(_PROFILE.get('home') or os.path.expanduser('~')); ORCA_ROOT = os.environ.get('ORCA_ROOT') or str(_PROFILE.get('orca_root') or os.path.join(HOME, '.orca'))
UTILITY_BOT_DIR = os.environ.get('ORCA_UTILITY_BOT_DIR') or str(_PROFILE.get('utility_bot_dir') or os.path.join(ORCA_ROOT, 'bots', 'utility')); DEFAULT_LOG_FILE = os.environ.get('ORCA_STAGE1_LOG', str(_CFG.get('log_file') or os.path.join(UTILITY_BOT_DIR, 'memory', 'archive', 'cron-stage1.log'))); DEFAULT_LOCK_FILE = '/tmp/orca-cron-daily-stage1.lock'; DEFAULT_PUBLISH_LOCK_FILE = '/tmp/orca-cron-daily-stage2-publish.lock'
ARCHIVE_DIR = os.environ.get('ORCA_ARCHIVE_DIR') or str(_CFG.get('archive_dir') or os.path.join(UTILITY_BOT_DIR, 'memory', 'archive')); RELAY_HEALTH_PATH = os.environ.get('RELAY_HEALTH_PATH', str(_CFG.get('relay_health_path') or os.path.join(HOME, '.orca-relay', 'health.json'))); NODE_BIN = os.environ.get('NODE_BIN') or shutil.which('node') or os.path.expanduser('~/.local/bin/node')
REPORT_SCRIPT = os.environ.get('DAILY_TOPDOWN_REPORT_SCRIPT', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'daily_topdown_report.mjs')); DRAFT_DIR = os.environ.get('ORCA_DAILY_REVIEW_DRAFT_DIR') or '/tmp'; ORCA_FROM_HANDLE = "cron-daily-stage1"; BACKGROUND_SENDER = "orca:background-tasks"
ORCA_CALLER_IDENTITY_ENV_KEYS = frozenset({'ORCA_AGENT_SESSION_ID', 'ORCA_SESSION_ID', 'ORCA_TERMINAL_HANDLE', 'ORCA_AGENT_PANE', 'ORCA_PANE_KEY', 'ORCA_AGENT_LAUNCH', 'ORCA_AGENT_LAUNCH_TOKEN', 'ORCA_AGENT_SESSION_TOOL_TOKEN', 'ORCA_SHARED_TOOL_PROCESS_PROVIDER', 'HERMES_SESSION_ID', 'HERMES_SESSION_CHAT_ID', 'ORCA_STRUCTURED_SESSION', 'ORCA_BOT_TOOLS_TOKEN', 'ORCA_CHAT_SCRATCH_DIR', 'CLAUDECODE'})
ORCA_CALLER_IDENTITY_ENV_PREFIXES = ("CLAUDE_CODE_",); _TARGET_ROLES = _CFG.get('target_roles') if isinstance(_CFG.get('target_roles'), list) else ['planner', 'lead']; _DEFAULT_ROLE_BOTS = {'planner': 'Planner', 'lead': 'Lead', 'utility': 'Utility', 'worker': 'Coder'}; TARGET_BOTS = tuple((str(_BOTS_MAP.get(role) or _DEFAULT_ROLE_BOTS.get(str(role)) or role) for role in _TARGET_ROLES))
UTILITY_BOT = os.environ.get('ORCA_UTILITY_BOT') or str(_BOTS_MAP.get('utility') or _DEFAULT_ROLE_BOTS['utility']); CST = dt.timezone(dt.timedelta(hours=8)); DATE_RE = re.compile('^\\d{4}-\\d{2}-\\d{2}$'); (REPORT_TIMEOUT_S, SEND_TIMEOUT_S) = (180, 30); (BRIEF_TARGET_BYTES, BRIEF_MAX_BYTES) = (12 * 1024, 14000); (REPORT_ATTEMPTS, SEND_ATTEMPTS) = (3, 3)
SAFE_PATH_DIRS = [os.path.join(ORCA_ROOT, 'cli', 'bin'), os.path.join(HOME, '.local', 'bin'), os.path.join(HOME, '.local', 'lib', 'node', 'bin'), '/usr/local/bin', '/usr/bin', '/bin']; BRIEF_SECTIONS = ('## 一、整体成本', '## 二、逐 Action 指标去黑盒', '## 三、工作质量与效果', '## 四、事后回溯与成对 A→B', '## 五、SSOT 4 步回执', '## 六、今日改进清单（数据驱动）'); SECTION6_HEADERS = ('触发数据证据（精确数字）', '根因', '改进方案 & 锁定目标 A/B 指标', '执行分层与状态')
STAGE_LABELS = {'plan': '规划', 'code': '编码', 'apply': '落地(Apply)', 'ab': '效果实测(A/B)', 'verified': '已闭环(A/B达标)', 'canceled': '已取消'}; CLOSED_STAGES = ('verified', 'canceled'); (BIND_START, BIND_END) = ('<!-- GATE:BIND_START -->', '<!-- GATE:BIND_END -->'); (RED, REPEAT_MARK, DEGRADED_MARK) = ('🔴', '⚠️ 连续2日未见效', 'stage1_status=degraded')
TODO_RE = re.compile('\\{\\{[^}\\n]*\\}\\}|\\bTODO\\b|\\bTBD\\b|待填充|待补充'); DELIVERY_MARKER_RE = re.compile('<!--\\s*stage1-delivery\\s+([a-z]+)\\s+([A-Za-z0-9_\\-]+)\\s*-->')
B_SUMMARY_HEADING = '### B 类待拍板方案摘要'; B_SUMMARY_SPEC_RE = re.compile('B\\s*类[^\\n]{0,40}?Spec\\s*[（(]([^）)\\n]+)[）)]', re.I)

def _resolve_cfg_path(kind: str, env: dict[str, str] | None=None) -> str:
    e = env if env is not None else os.environ; root = e.get('ORCA_ROOT') or ORCA_ROOT
    if kind == 'ledger_script':
        return e.get('IMPROVEMENT_LEDGER_SCRIPT') or os.environ.get('IMPROVEMENT_LEDGER_SCRIPT') or (os.path.join(root, 'bots', 'shared-rules', 'improvement_ledger.py') if os.path.isfile(os.path.join(root, 'bots', 'shared-rules', 'improvement_ledger.py')) else os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'shared-rules', 'improvement_ledger.py')))
    if kind == 'ledger_json':
        return e.get('IMPROVEMENT_LEDGER_JSON') or os.path.join(root, 'state', 'improvement_ledger.json')
    if kind == 'items_db':
        return e.get('ORCA_ITEMS_DB') or e.get('IMPROVEMENT_LEDGER_ITEMS_DB') or os.path.join(root, 'bot-items.sqlite')
    return e.get('ORCA_ORCHESTRATION_DB') or os.path.join(root, 'orchestration.db')

def build_cron_env(strip_session_id: bool=True) -> dict[str, str]:
    env = dict(os.environ); env.setdefault('HOME', HOME); env.setdefault('TZ', 'Asia/Shanghai'); merged: list[str] = []
    for d in SAFE_PATH_DIRS + [p for p in env.get('PATH', '').split(':') if p]:
        if d not in merged:
            merged.append(d)
    env['PATH'] = ':'.join(merged); orca_bin = env.get('ORCA_CLI_COMMAND') or os.path.join(ORCA_ROOT, 'cli', 'bin', 'orca'); env['ORCA_CLI_COMMAND'] = orca_bin if os.path.exists(orca_bin) else 'orca'
    if strip_session_id:
        for key in list(env):
            if key in ORCA_CALLER_IDENTITY_ENV_KEYS or key.startswith(ORCA_CALLER_IDENTITY_ENV_PREFIXES):
                env.pop(key, None)
    return env

def get_orca_bin(env: dict[str, str]) -> str:
    return env.get('ORCA_CLI_COMMAND') or os.path.join(ORCA_ROOT, 'cli', 'bin', 'orca')

def run_cmd(cmd: list[str], timeout: int=90, env: dict[str, str] | None=None) -> tuple[int, str, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env); return (p.returncode, p.stdout, p.stderr)
    except Exception as exc:
        return (-1, '', str(exc))

def _retry_delays(env: dict[str, str] | None=None) -> list[float]:
    raw = (env or os.environ).get('ORCA_STAGE1_RETRY_DELAYS')
    if raw is None:
        return [1.0, 2.0]
    out: list[float] = []
    for part in str(raw).split(','):
        try:
            out.append(max(0.0, float(part.strip())))
        except Exception:
            out.append(0.0)
    return out or [0.0, 0.0]

def _sleep_before_next(delays: list[float], i: int) -> float:
    d = delays[min(i, len(delays) - 1)] if delays else 0.0
    if d > 0:
        time.sleep(d)
    return d

def collect_relay_health(path: str=RELAY_HEALTH_PATH, *, now_ts: float | None=None) -> dict[str, Any]:
    now = now_ts if now_ts is not None else dt.datetime.now(tz=dt.timezone.utc).timestamp(); out: dict[str, Any] = {'status': 'ok', 'path': path, 'detail': '', 'updated_at': None, 'age_seconds': None, 'bridge_phase': None, 'tunnel_state': None, 'tunnel_alive': None, 'channels': {}}
    disabled_path = os.path.join(os.path.dirname(path), 'disabled')
    if os.path.exists(disabled_path):
        return {**out, 'status': 'disabled', 'detail': f'relay disabled via {disabled_path}'}
    if not os.path.exists(path):
        return {**out, 'status': 'missing', 'detail': 'health.json not found'}
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
    except Exception as exc:
        return {**out, 'status': 'corrupt', 'detail': f'unreadable/invalid JSON: {exc}'}
    if not isinstance(data, dict):
        return {**out, 'status': 'corrupt', 'detail': f'unexpected JSON type: {type(data).__name__}'}
    out['updated_at'] = data.get('updated_at')
    if isinstance(data.get('updated_at_ts'), (int, float)):
        out['age_seconds'] = round(now - float(data['updated_at_ts']), 1)
    (bridge, tunnel) = (data.get('bridge') if isinstance(data.get('bridge'), dict) else {}, data.get('tunnel') if isinstance(data.get('tunnel'), dict) else {}); out.update(bridge_phase=bridge.get('phase'), tunnel_state=tunnel.get('state'), tunnel_alive=tunnel.get('alive'))
    for (name, info) in (data.get('channels') if isinstance(data.get('channels'), dict) else {}).items():
        if isinstance(info, dict):
            (l2h, h2p) = (info.get('local_to_hub') if isinstance(info.get('local_to_hub'), dict) else {}, info.get('hub_to_peer') if isinstance(info.get('hub_to_peer'), dict) else {}); out['channels'][str(name)] = {'local_to_hub_status': l2h.get('status'), 'hub_to_peer_status': h2p.get('status'), 'hub_to_peer_unacked': h2p.get('unacked_count')}
    return out

def format_relay_appendix(relay: dict[str, Any], generated_at: str) -> str:
    lines = ['', '---', '', '## 附录：Relay 健康（cron_daily_stage1.py）', '', f'- 生成时间：{generated_at} (Asia/Shanghai)']
    if relay.get('status') == 'ok':
        age = relay.get('age_seconds'); lines.append(f"- 状态：ok；updated_at={relay.get('updated_at')} 距今={(f'{age}s' if age is not None else 'N/A')}；bridge.phase={relay.get('bridge_phase')}；tunnel.state={relay.get('tunnel_state')} alive={relay.get('tunnel_alive')}")
        for (name, info) in sorted((relay.get('channels') or {}).items()):
            lines.append(f"- channel `{name}`: local_to_hub={info.get('local_to_hub_status')} hub_to_peer={info.get('hub_to_peer_status')} unacked={info.get('hub_to_peer_unacked')}")
        if not relay.get('channels'):
            lines.append('- channels：无记录')
    elif relay.get('status') == 'disabled':
        lines.append('- 状态：disabled（已按标记停用中继，保留配置便于重启）')
    else:
        lines += [f"- 状态：**{str(relay.get('status')).upper()}**（{relay.get('path')}）；{relay.get('detail') or 'unavailable'}", '- 注意：中继健康状态缺失或损坏，请人工核查。']
    return '\n'.join(lines + [''])


_SSOT_TABLE_SEP_LINE_RE = re.compile(r'^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)*\|?\s*$')
_SSOT_FENCE_LINE_RE = re.compile(r'^\s*`{3,}[A-Za-z0-9_+-]*\s*$')

def _ssot_red_item(key: str, scope: str, kind: str, path: str, actual: int, limit: int, summary: str) -> dict[str, Any]:
    return {'key': key, 'scope': scope, 'kind': kind, 'path': path, 'actual': int(actual), 'limit': int(limit), 'summary': summary}

def _ssot_bot_name(bot_dir: str, fallback: str) -> str:
    try:
        with open(os.path.join(bot_dir, 'bot.json'), 'r', encoding='utf-8') as fh:
            data = json.load(fh)
        name = data.get('name') if isinstance(data, dict) else None
        return name.strip() if isinstance(name, str) and name.strip() else fallback
    except Exception:
        return fallback

def _ssot_dup_paragraphs(md_texts: dict[str, str]) -> list[dict[str, Any]]:
    min_chars = SSOT_LIMITS['dup_paragraph_min_chars']
    seen: dict[str, dict[str, Any]] = {}
    for rel_path in sorted(md_texts):
        text = md_texts[rel_path] or ''
        for block in re.split(r'\n\s*\n', text):
            kept = [ln for ln in block.splitlines() if not _SSOT_TABLE_SEP_LINE_RE.match(ln) and not _SSOT_FENCE_LINE_RE.match(ln)]
            norm = re.sub(r'\s+', ' ', ' '.join(kept)).strip()
            if len(norm) < min_chars:
                continue
            h = hashlib.sha256(norm.encode('utf-8')).hexdigest()[:8]
            rec = seen.setdefault(h, {'hash8': h, 'files': set(), 'chars': len(norm), 'preview': norm[:80]})
            rec['files'].add(rel_path)
    out = []
    for rec in seen.values():
        if len(rec['files']) >= 2:
            out.append({'hash8': rec['hash8'], 'files': sorted(rec['files']), 'chars': rec['chars'], 'preview': rec['preview']})
    out.sort(key=lambda r: r['hash8'])
    return out

def scan_ssot_disk(env: dict[str, str] | None=None) -> dict[str, Any]:
    e = env if env is not None else os.environ
    bots_root = os.path.join(e.get('ORCA_ROOT') or ORCA_ROOT, 'bots')
    L = SSOT_LIMITS
    red_items: list[dict[str, Any]] = []
    soft_warns: list[dict[str, Any]] = []
    file_bytes: dict[str, int] = {}
    md_texts: dict[str, str] = {}
    bots: list[dict[str, Any]] = []
    (soul_memory_files, soul_memory_bytes, memory_root_files, memory_root_bytes) = (0, 0, 0, 0)

    def read_md(rel: str, path: str) -> None:
        try:
            with open(path, 'r', encoding='utf-8', errors='replace') as fh:
                md_texts[rel] = fh.read()
        except OSError:
            pass

    try:
        bot_entries = sorted(os.scandir(bots_root), key=lambda ent: ent.name)
    except OSError:
        bot_entries = []
    for entry in bot_entries:
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        if not os.path.isfile(os.path.join(entry.path, 'bot.json')):
            continue
        scope = entry.name
        bot: dict[str, Any] = {'dir': scope, 'name': _ssot_bot_name(entry.path, scope), 'soul': None, 'memoryMd': None, 'memoryFiles': [], 'memoryRootFiles': 0, 'memoryRootBytes': 0, 'redKeys': []}
        for (fname, kind, limit_key) in (('SOUL.md', 'soul_size', 'soul_max_bytes'), ('MEMORY.md', 'memory_md_size', 'memory_md_max_bytes')):
            path = os.path.join(entry.path, fname)
            if not os.path.isfile(path):
                continue
            try:
                sz = os.stat(path).st_size
            except OSError:
                continue
            rel = f'{scope}/{fname}'
            file_bytes[rel] = sz
            soul_memory_files += 1
            soul_memory_bytes += sz
            if fname == 'SOUL.md':
                bot['soul'] = sz
            else:
                bot['memoryMd'] = sz
            read_md(rel, path)
            lim = L[limit_key]
            if sz > lim:
                red_items.append(_ssot_red_item(f'{scope}:{fname}', scope, kind, path, sz, lim, f'{fname} {sz}B > {lim}B'))
        mem_dir = os.path.join(entry.path, 'memory')
        mem_files: list[dict[str, Any]] = []
        mem_total = 0
        try:
            mem_entries = sorted(os.scandir(mem_dir), key=lambda ent: ent.name)
        except OSError:
            mem_entries = []
        for me in mem_entries:
            name = me.name
            if name.startswith('.') or re.match(r'^last-home-tail.*\.md$', name):
                continue
            try:
                if not me.is_file(follow_symlinks=False):
                    continue
                sz = me.stat(follow_symlinks=False).st_size
            except OSError:
                continue
            mem_files.append({'name': name, 'bytes': sz})
            mem_total += sz
            rel = f'{scope}/memory/{name}'
            file_bytes[rel] = sz
            if name.endswith('.md'):
                read_md(rel, me.path)
                if sz <= L['empty_stub_max_bytes']:
                    red_items.append(_ssot_red_item(f'{scope}:memory/{name}:empty_stub', scope, 'empty_stub', me.path, sz, L['empty_stub_max_bytes'], f'memory/{name} {sz}B <= {L["empty_stub_max_bytes"]}B'))
            if sz > L['memory_file_max_bytes']:
                red_items.append(_ssot_red_item(f'{scope}:memory/{name}:size', scope, 'memory_file_size', me.path, sz, L['memory_file_max_bytes'], f'memory/{name} {sz}B > {L["memory_file_max_bytes"]}B'))
        bot['memoryFiles'] = mem_files
        bot['memoryRootFiles'] = len(mem_files)
        bot['memoryRootBytes'] = mem_total
        memory_root_files += len(mem_files)
        memory_root_bytes += mem_total
        if len(mem_files) > L['memory_dir_max_files']:
            red_items.append(_ssot_red_item(f'{scope}:memory:file_count', scope, 'memory_file_count', mem_dir, len(mem_files), L['memory_dir_max_files'], f'memory/ 根目录 {len(mem_files)} 文件 > {L["memory_dir_max_files"]}'))
        if mem_total > L['memory_dir_max_bytes']:
            red_items.append(_ssot_red_item(f'{scope}:memory:total_bytes', scope, 'memory_total_bytes', mem_dir, mem_total, L['memory_dir_max_bytes'], f'memory/ 根目录 {mem_total}B > {L["memory_dir_max_bytes"]}B'))
        bots.append(bot)
    sr_dir = os.path.join(bots_root, 'shared-rules')
    sr_files: list[dict[str, Any]] = []
    sr_total = 0
    try:
        sr_entries = sorted(os.scandir(sr_dir), key=lambda ent: ent.name)
    except OSError:
        sr_entries = []
    for se in sr_entries:
        name = se.name
        if name.startswith('.') or not name.endswith('.md'):
            continue
        try:
            if not se.is_file(follow_symlinks=False):
                continue
            sz = se.stat(follow_symlinks=False).st_size
        except OSError:
            continue
        sr_files.append({'name': name, 'bytes': sz})
        sr_total += sz
        rel = f'shared-rules/{name}'
        file_bytes[rel] = sz
        read_md(rel, se.path)
        if sz > L['shared_rules_file_max_bytes']:
            red_items.append(_ssot_red_item(f'shared-rules:{name}:size', 'shared-rules', 'shared_rules_file_size', se.path, sz, L['shared_rules_file_max_bytes'], f'shared-rules/{name} {sz}B > {L["shared_rules_file_max_bytes"]}B'))
        elif sz > L['shared_rules_file_warn_bytes']:
            soft_warns.append(_ssot_red_item(f'shared-rules:{name}:size', 'shared-rules', 'shared_rules_file_size', se.path, sz, L['shared_rules_file_warn_bytes'], f'shared-rules/{name} {sz}B > {L["shared_rules_file_warn_bytes"]}B (soft; hard {L["shared_rules_file_max_bytes"]}B)'))
        if sz <= L['empty_stub_max_bytes']:
            red_items.append(_ssot_red_item(f'shared-rules:{name}:empty_stub', 'shared-rules', 'empty_stub', se.path, sz, L['empty_stub_max_bytes'], f'shared-rules/{name} {sz}B <= {L["empty_stub_max_bytes"]}B'))
    if sr_total > L['shared_rules_total_max_bytes']:
        red_items.append(_ssot_red_item('shared-rules:total_bytes', 'shared-rules', 'shared_rules_total_bytes', sr_dir, sr_total, L['shared_rules_total_max_bytes'], f'shared-rules/ 总字节 {sr_total}B > {L["shared_rules_total_max_bytes"]}B'))
    red_items.sort(key=lambda r: r['key'])
    soft_warns.sort(key=lambda r: r['key'])
    for bot in bots:
        bot['redKeys'] = [r['key'] for r in red_items if r['scope'] == bot['dir']]
    dup_paragraphs = _ssot_dup_paragraphs(md_texts)
    totals = {'botCount': len(bots), 'soulMemoryFiles': soul_memory_files, 'soulMemoryBytes': soul_memory_bytes, 'memoryRootFiles': memory_root_files, 'memoryRootBytes': memory_root_bytes, 'sharedRulesFiles': len(sr_files), 'sharedRulesBytes': sr_total, 'totalBytes': soul_memory_bytes + memory_root_bytes + sr_total, 'redCount': len(red_items), 'softWarnCount': len(soft_warns), 'dupCount': len(dup_paragraphs), 'fileBytesMap': dict(sorted(file_bytes.items()))}
    return {'bots': bots, 'sharedRules': {'files': sr_files, 'fileCount': len(sr_files), 'totalBytes': sr_total}, 'redItems': red_items, 'softWarns': soft_warns, 'dupParagraphs': dup_paragraphs, 'totals': totals}

def _ssot_summary_line(t: dict[str, Any]) -> str:
    return f"- 汇总：活跃 Bot {t.get('botCount', 0)} 个；SOUL+MEMORY {t.get('soulMemoryFiles', 0)} 文件 {t.get('soulMemoryBytes', 0)}B；memory/ 根目录 {t.get('memoryRootFiles', 0)} 文件 {t.get('memoryRootBytes', 0)}B；shared-rules/ {t.get('sharedRulesFiles', 0)} 文件 {t.get('sharedRulesBytes', 0)}B；合计 {t.get('totalBytes', 0)}B；超限项 {t.get('redCount', 0)} 项；软警 {t.get('softWarnCount', 0)} 项；跨文件重复段 {t.get('dupCount', 0)} 段。"

def _ssot_detail_lines(scan: dict[str, Any], *, include_files: bool=False) -> list[str]:
    t = scan.get('totals') or {}
    bots = scan.get('bots') or []
    sr = scan.get('sharedRules') or {}
    lines = ['', '### 逐 Bot', '']
    if bots:
        lines.append(_table(['目录', '名称', 'SOUL', 'MEMORY', 'memory/文件数', 'memory/字节', '超限键'], [[b.get('dir'), b.get('name'), '-' if b.get('soul') is None else f"{b.get('soul')}B", '-' if b.get('memoryMd') is None else f"{b.get('memoryMd')}B", b.get('memoryRootFiles', 0), b.get('memoryRootBytes', 0), '、'.join(b.get('redKeys') or []) or '-'] for b in bots]))
    else:
        lines.append('- 无活跃 Bot')
    if include_files:
        fmap = t.get('fileBytesMap') or {}
        lines += ['', '### 逐文件（fileBytesMap）', ''] + ([_table(['rel_path', 'bytes'], [[k, v] for (k, v) in sorted(fmap.items())])] if fmap else ['- 无文件'])
    lines += ['', '### shared-rules 统计', ''] + ([_table(['文件', '字节'], [[f.get('name'), f.get('bytes')] for f in sr.get('files')])] if sr.get('files') else ['- 无 shared-rules/*.md 文件'])
    keys = ('key', 'scope', 'kind', 'actual', 'limit', 'path', 'summary')
    for (title, items, headers, rows, empty) in (
        ('### 超限项（redItems）', scan.get('redItems') or [], list(keys), lambda xs: [[r.get(k) for k in keys] for r in xs], '- 无超限项'),
        ('### 软警（softWarns）', scan.get('softWarns') or [], list(keys), lambda xs: [[r.get(k) for k in keys] for r in xs], '- 无软警'),
        ('### 跨文件重复段（dupParagraphs）', scan.get('dupParagraphs') or [], ['hash8', 'chars', 'files', 'preview'], lambda xs: [[d.get('hash8'), d.get('chars'), ', '.join(d.get('files') or []), d.get('preview')] for d in xs], '- 无跨文件重复段'),
    ):
        lines += ['', title, ''] + ([_table(headers, rows(items))] if items else [empty])
    return lines

def format_ssot_appendix(ssot_scan: dict[str, Any], timestamp: str) -> str:
    lines = ['', '---', '', '## 附录：SSOT 磁盘客观扫描（cron_daily_stage1.py）', '', f'- 生成时间：{timestamp} (Asia/Shanghai)', _ssot_summary_line(ssot_scan.get('totals') or {})]
    lines += _ssot_detail_lines(ssot_scan)
    return '\n'.join(lines + [''])

def append_text(path: str, text: str) -> None:
    prefix = ''
    try:
        if os.path.getsize(path) > 0:
            with open(path, 'rb') as fh:
                fh.seek(-1, os.SEEK_END); prefix = '\n' if fh.read(1) != b'\n' else ''
    except OSError:
        pass
    with open(path, 'a', encoding='utf-8') as fh:
        fh.write(prefix + text)

def reply_path_for(date_str: str, bot: str) -> str:
    return os.path.join(ARCHIVE_DIR, f'stage1-reply-{date_str}-{bot}.md')

def build_handoff_body(bot: str, date_str: str, facts_path: str, reply_path: str, *, report_ok: bool=True, report_error: str='') -> str:
    facts = f'事实包（已生成，请完整读取关键结论，不要只看开头）：\n{facts_path}\n\n' if report_ok else f"事实包（本次自动采集降级 stage1_status=degraded，不阻断自省征集；请直接调用工具核查当日真实 Item 与记录）：\n原目标路径：{facts_path}\n失败摘要：{(report_error or 'unknown error').strip()[:200]}\n\n"
    return f"{bot}，你好：\n\n请参与 {date_str} 每日复盘 Stage 1 事实征集（本地 0-Token cron 于 09:20 触发）。\n\n{facts}硬性要求：\n1. 必须实际调用工具核对当日真实 Item、返工、逃逸、事故与流程失误（至少查阅当日 Item 列表/关键记录/事实包证据），严禁 0 工具重复事实卡或空泛套话，也不要只报喜不报忧。\n2. 请在 09:30 前把 ≤8 行自省回复直接写入以下文件：\n   {reply_path}\n   （{'、'.join(TARGET_BOTS)}各自只写自己的文件；不要发邮件回复，不要额外唤醒{UTILITY_BOT}；写完即可关闭本征集子对话。）\n3. 回复至少覆盖：① 当日有效交付 vs 返工/逃逸/流程失误（含真实 Item 证据）；② 模型强度与 Output 体感；③ 排队卡点/对话噪音/文档膨胀来源；④ 明日最值得落地的 1~2 项改进。\n\n主题：{date_str} 每日复盘事实征集 [Stage1]\n"

def validate_send_receipt(rc: int, out: str, err: str) -> tuple[bool, str]:
    if rc != 0:
        return (False, f'rc={rc}: {(err or out).strip()[:300]}')
    try:
        parsed = json.loads(out) if out and out.strip() else None
    except Exception:
        return (False, f"invalid JSON output: {(out or '').strip()[:200]}")
    if not isinstance(parsed, dict):
        return (False, f"missing JSON object output: {(out or '').strip()[:200]}")
    if parsed.get('ok') is not True:
        e = parsed.get('error'); msg = f"{e.get('code') or ''}: {e.get('message') or ''}".strip(': ') if isinstance(e, dict) else str(e or parsed); return (False, f'not ok: {msg[:300]}')
    res = parsed.get('result')
    if not isinstance(res, dict):
        return (False, 'missing result object')
    mid = res.get('messageId'); return (True, f'messageId={mid.strip()}') if isinstance(mid, str) and mid.strip() else (False, 'missing result.messageId')

def _receipt_message_id(out: str) -> str:
    try:
        parsed = json.loads(out) if out and out.strip() else None; v = parsed['result']['messageId'] if isinstance(parsed, dict) and isinstance(parsed.get('result'), dict) else ''; return v.strip() if isinstance(v, str) else ''
    except Exception:
        return ''

def _send_meta(target: dict[str, Any], attempts: list[dict[str, Any]], message_id: str, to_addr: str, subject: str, new_chat: bool) -> None:
    target.update(attempts=attempts, messageId=message_id, **{'from': BACKGROUND_SENDER}, to=to_addr, subject=subject, newChat=bool(new_chat))

def send_handoff(orca_bin: str, to_addr: str, subject: str, body: str, *, new_chat: bool, env: dict[str, str], retries: int=SEND_ATTEMPTS, meta: dict[str, Any] | None=None) -> tuple[bool, str]:
    tagged = subject if subject.startswith(f'[{ORCA_FROM_HANDLE}]') else f'[{ORCA_FROM_HANDLE}] {subject}'; (fd, tmp) = tempfile.mkstemp(prefix='orca_cron_stage1_', suffix='.md'); attempts: list[dict[str, Any]] = []
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            fh.write(body)
        cmd = [orca_bin, 'orchestration', 'send', "--from", BACKGROUND_SENDER, '--to', to_addr, '--type', 'handoff', '--subject', tagged, '--body-file', tmp, '--json'] + (['--chat', 'new'] if new_chat else []); (delays, last) = (_retry_delays(env), 'send not attempted')
        for i in range(max(1, retries)):
            (started, t0) = (dt.datetime.now(tz=CST).isoformat(timespec='seconds'), time.monotonic()); (rc, out, err) = run_cmd(cmd, timeout=SEND_TIMEOUT_S, env=env); (ok, detail) = validate_send_receipt(rc, out, err)
            rec = {'attempt': i + 1, 'startedAt': started, 'durationMs': int((time.monotonic() - t0) * 1000), 'rc': rc, 'ok': ok, 'detail': detail[:300], 'messageId': _receipt_message_id(out) if ok else ''}; attempts.append(rec)
            if ok:
                if meta is not None:
                    _send_meta(meta, attempts, rec['messageId'], to_addr, tagged, new_chat)
                return (True, detail)
            last = detail
            if i + 1 < max(1, retries):
                rec['sleepMs'] = int(_sleep_before_next(delays, i) * 1000)
        if meta is not None:
            _send_meta(meta, attempts, '', to_addr, tagged, new_chat)
        return (False, last)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)

def default_target_date(now_cst: dt.datetime) -> str:
    return (now_cst - dt.timedelta(days=1)).strftime('%Y-%m-%d')

def validate_date_window(date_str: str, now_cst: dt.datetime) -> None:
    if not DATE_RE.match(date_str):
        raise ValueError(f'invalid date_str: {date_str!r}')
    (target, today, earliest) = (dt.datetime.strptime(date_str, '%Y-%m-%d').date(), now_cst.date(), (now_cst - dt.timedelta(days=7)).date())
    if target > today:
        raise ValueError(f'date {date_str} is in the future (today={today})')
    if target < earliest:
        raise ValueError(f'date {date_str} is older than the 7-day queryable window (earliest={earliest})')

def resolve_target_date(date_str: str | None, now_cst: dt.datetime | None=None) -> str:
    now = now_cst or dt.datetime.now(tz=CST); now = now.replace(tzinfo=CST) if now.tzinfo is None else now.astimezone(CST); resolved = date_str or default_target_date(now); validate_date_window(resolved, now); return resolved

def _write_text_atomic(path: str, text: str) -> None:
    parent = os.path.dirname(os.path.abspath(path)) or '.'; os.makedirs(parent, exist_ok=True); (fd, tmp) = tempfile.mkstemp(prefix='.tmp_stage1_', dir=parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            fh.write(text); fh.flush(); os.fsync(fh.fileno())
        os.chmod(tmp, 420); os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise

def write_pair_atomic(path_a: str, text_a: str, path_b: str, text_b: str) -> None:
    for p in (path_a, path_b):
        os.makedirs(os.path.dirname(os.path.abspath(p)) or '.', exist_ok=True)
    staged: list[tuple[str, str, bytes | None]] = []
    try:
        for (path, text) in ((path_a, text_a), (path_b, text_b)):
            (parent, backup) = (os.path.dirname(os.path.abspath(path)) or '.', None)
            if os.path.isfile(path):
                with open(path, 'rb') as fh:
                    backup = fh.read()
            (fd, tmp) = tempfile.mkstemp(prefix='.tmp_pair_', dir=parent)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as fh:
                    fh.write(text); fh.flush(); os.fsync(fh.fileno())
                os.chmod(tmp, 420)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                raise
            staged.append((path, tmp, backup))
        replaced: list[tuple[str, bytes | None]] = []
        try:
            for (path, tmp, backup) in staged:
                os.replace(tmp, path); replaced.append((path, backup))
        except BaseException:
            for (path, backup) in reversed(replaced):
                with contextlib.suppress(Exception):
                    if backup is None and os.path.exists(path):
                        os.unlink(path)
                    elif backup is not None:
                        _write_text_atomic(path, backup.decode('utf-8', 'ignore'))
            raise
    finally:
        for (_, tmp, _) in staged:
            with contextlib.suppress(OSError):
                if os.path.exists(tmp):
                    os.unlink(tmp)

def format_log_entry(summary: dict[str, Any]) -> str:
    parts = [f"mode={summary.get('mode')}", f"ok={summary.get('ok')}", f"date={summary.get('date')}"]; parts += [f'{k}={summary[k]}' for k in ('stage1_status', 'reportStatus', 'sendCount', 'reportCalls') if summary.get(k) is not None]; lines = [f"[{summary.get('timestamp')}] [cron_daily_stage1] " + ' '.join(parts)]
    for r in summary.get('sends') or []:
        lines.append(f"  SEND to={r.get('to')} kind={r.get('kind', 'handoff')} ok={r.get('ok')} deduped={r.get('deduped', False)} detail={str(r.get('detail') or '')[:160]}")
    if summary.get('mode') == 'dry-run':
        lines += [f"  PLAN (dry-run, not sent) from={p.get('from', BACKGROUND_SENDER)} to={p.get('to')} type={p.get('type')} chat={p.get('chat')} subject={p.get('subject')}" for p in summary.get('plannedRecipients') or []]
    if summary.get('draft') or summary.get('mode') == 'draft':
        lines.append(f"  DRAFT brief={summary.get('briefDraftPath')} bytes={summary.get('briefBytes')} full={summary.get('fullDraftPath')}")
    for g in summary.get('gates') or []:
        lines.append(f"  GATE {g.get('gate')} ok={g.get('ok')} errors={len(g.get('errors') or [])}"); lines += [f'    - {err}' for err in (g.get('errors') or [])[:12]]
    if summary.get('published'):
        lines.append(f"  PUBLISHED brief={summary.get('archiveBriefPath')} full={summary.get('archiveFullPath')} escalationRequired={summary.get('escalationRequired')}")
    lines += [f'  WARNING: {w}' for w in summary.get('warnings') or []] + [f'  ERROR: {e}' for e in summary.get('errors') or []]; return '\n'.join(lines) + '\n'

def write_log_if_needed(log_text: str, log_file: str) -> None:
    try:
        os.makedirs(os.path.dirname(os.path.abspath(log_file)) or '.', exist_ok=True); append_text(log_file, log_text)
    except Exception:
        pass

def _tel(action: str, code: int=0) -> None:
    try:
        ts = dt.datetime.now().astimezone().isoformat(timespec='seconds'); p = os.environ.get('OPS_TELEMETRY_PATH') or os.path.expanduser('~/.orca/state/ops_telemetry.jsonl'); os.makedirs(os.path.dirname(p) or '.', exist_ok=True)
        with open(p, 'a', encoding='utf-8') as f:
            f.write(json.dumps({'ts': ts, 'component': 'cron_daily_stage1', 'action': action, 'bytes_saved': 0, 'exit': int(code)}, ensure_ascii=False) + '\n')
    except Exception:
        pass

def parse_ledger_ts(value: Any) -> dt.datetime | None:
    text = str(value or '').strip()
    if not text:
        return None
    try:
        t = dt.datetime.fromisoformat(text.replace('Z', '+00:00')); return (t.replace(tzinfo=CST) if t.tzinfo is None else t).astimezone(CST)
    except Exception:
        return None

def load_ledger_data(path: str | None=None, env: dict[str, str] | None=None) -> tuple[dict[str, Any] | None, str | None]:
    p = path or _resolve_cfg_path('ledger_json', env)
    if not os.path.isfile(p):
        return (None, f'ledger_unavailable: {p} not found')
    try:
        with open(p, 'r', encoding='utf-8') as fh:
            raw = json.load(fh)
    except Exception as exc:
        return (None, f'ledger_unavailable: cannot read {p}: {exc}')
    items = raw.get('items') if isinstance(raw, dict) else raw if isinstance(raw, list) else None; return ({'path': p, 'items': items, 'raw': raw}, None) if isinstance(items, list) else (None, f'ledger_invalid_schema: {p} items is not a list')

def ledger_field_errors(items: list[Any]) -> list[str]:
    errs: list[str] = []; seen: set[int] = set()
    for (idx, it) in enumerate(items):
        if not isinstance(it, dict):
            errs.append(f'ledger_item_invalid:index={idx}'); continue
        raw_id = it.get('id'); label = f'#{raw_id}' if raw_id is not None else f'index={idx}'
        try:
            id_int = int(raw_id) if raw_id is not None and (not isinstance(raw_id, bool)) else None
        except Exception:
            id_int = None
        if id_int is None:
            errs.append(f'ledger_item_missing_field:{label}:id')
        elif id_int in seen:
            errs.append(f'ledger_item_duplicate_id:#{id_int}')
        else:
            seen.add(id_int)
        if not str(it.get('title') or '').strip():
            errs.append(f'ledger_item_missing_field:{label}:title')
        if str(it.get('stage') or '') not in STAGE_LABELS:
            errs.append(f'ledger_item_missing_field:{label}:stage')
        if parse_ledger_ts(it.get('updated_at')) is None:
            errs.append(f'ledger_item_missing_field:{label}:updated_at')
    return errs

def select_ledger_items_for_date(items: list[Any], date_str: str) -> tuple[list[dict[str, Any]], list[str]]:
    selected_by_id: dict[int, dict[str, Any]] = {}; errs: list[str] = []
    for (idx, it) in enumerate(items):
        if not isinstance(it, dict):
            continue
        ts = parse_ledger_ts(it.get('updated_at')); stage = str(it.get('stage') or '')
        is_date = ts is not None and ts.strftime('%Y-%m-%d') == date_str
        if not (is_date or stage not in CLOSED_STAGES):
            continue
        try:
            iid = int(it.get('id'))
        except Exception:
            errs.append(f'ledger_item_missing_field:index={idx}:id'); continue
        if iid not in selected_by_id:
            selected_by_id[iid] = dict(it, _iid=iid)
    selected = [selected_by_id[iid] for iid in sorted(selected_by_id)]
    return (selected, errs)

def load_ledger_module(env: dict[str, str] | None=None) -> tuple[Any | None, str | None]:
    script = _resolve_cfg_path('ledger_script', env)
    if not os.path.isfile(script):
        return (None, f'ledger_module_unavailable: {script} not found')
    try:
        spec = importlib.util.spec_from_file_location('item374_improvement_ledger', script)
        if spec is None or spec.loader is None:
            return (None, f'ledger_module_unavailable: cannot load {script}')
        mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); return (mod, None) if callable(getattr(mod, 'validate_ab_metrics', None)) else (None, f'ledger_module_unavailable: validate_ab_metrics missing in {script}')
    except Exception as exc:
        return (None, f'ledger_module_unavailable: {script}: {exc}')

def _sqlite_rows_readonly(path: str, sql: str, args: tuple[Any, ...]=()) -> list[tuple[Any, ...]]:
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    with contextlib.closing(sqlite3.connect(f'file:{path}?mode=ro', uri=True, timeout=2.0)) as con:
        with contextlib.suppress(sqlite3.Error):
            con.execute('PRAGMA query_only=ON')
        return [tuple(r) for r in con.execute(sql, args).fetchall()]

def check_item_credential(num: int, env: dict[str, str] | None=None) -> tuple[bool, str]:
    db = _resolve_cfg_path('items_db', env)
    try:
        rows = _sqlite_rows_readonly(db, 'SELECT number, status FROM items WHERE number=? LIMIT 1', (int(num),))
    except Exception as exc:
        return (False, f'item_db_unavailable:{db}:{str(exc)[:120]}')
    if not rows:
        return (False, f'item_not_found:#{num}')
    return (False, f'item_canceled:#{num}') if str(rows[0][1] or '').strip().lower() == 'canceled' else (True, 'ok')

NODE_MSG_LOOKUP_TIMEOUT_S = 5
_NODE_MSG_LOOKUP_JS = r'''
const { DatabaseSync } = require("node:sqlite");
let db;
try {
  db = new DatabaseSync(process.argv[1], { readOnly: true });
  const row = db.prepare("SELECT id FROM messages WHERE id = ? LIMIT 1").get(process.argv[2]);
  process.stdout.write(row ? "FOUND\n" : "NOT_FOUND\n");
} catch (err) {
  process.stderr.write(String((err && err.message) || err));
  process.exitCode = 2;
} finally {
  if (db) { try { db.close(); } catch (_) {} }
}
'''

def _node_bin_path() -> str:
    return shutil.which('node') or os.path.expanduser('~/.local/bin/node')

def _check_msg_credential_node(db: str, msg_id: str, py_error: str='') -> tuple[bool, str]:
    node = _node_bin_path()
    prefix = f'msg_node_db_unavailable:{db}:python={py_error[:100]}'
    if not node or not os.path.isfile(node) or not os.access(node, os.X_OK):
        return (False, f'{prefix}:node_not_found:{node}')
    try:
        proc = subprocess.run([node, '--no-warnings', '-e', _NODE_MSG_LOOKUP_JS, db, msg_id], capture_output=True, text=True, timeout=NODE_MSG_LOOKUP_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return (False, f'{prefix}:node_timeout:{NODE_MSG_LOOKUP_TIMEOUT_S}s')
    except Exception as exc:
        return (False, f'{prefix}:node_failed:{str(exc)[:120]}')
    out = (proc.stdout or '').strip()
    if proc.returncode == 0 and out == 'FOUND':
        return (True, 'ok')
    if proc.returncode == 0 and out == 'NOT_FOUND':
        return (False, f'msg_not_found:{msg_id}')
    detail = ((proc.stderr or '') + ' ' + (proc.stdout or '')).strip().replace('\n', ' ')[:160]
    return (False, f'{prefix}:node_rc={proc.returncode}:{detail}')

def check_msg_credential(msg_id: str, env: dict[str, str] | None=None) -> tuple[bool, str]:
    db = _resolve_cfg_path('orch_db', env)
    try:
        rows = _sqlite_rows_readonly(db, 'SELECT id FROM messages WHERE id=? LIMIT 1', (str(msg_id),))
    except sqlite3.DatabaseError as exc:
        return _check_msg_credential_node(db, str(msg_id), str(exc))
    except Exception as exc:
        return (False, f'msg_db_unavailable:{db}:{str(exc)[:120]}')
    return (True, 'ok') if rows else (False, f'msg_not_found:{msg_id}')

def run_report_with_retries(cmd: list[str], *, env: dict[str, str], check, timeout: int=REPORT_TIMEOUT_S) -> tuple[bool, str, list[dict[str, Any]], str]:
    (delays, attempts, last_out) = (_retry_delays(env), [], '')
    for i in range(REPORT_ATTEMPTS):
        (started, t0) = (dt.datetime.now(tz=CST).isoformat(timespec='seconds'), time.monotonic()); (rc, out, err) = run_cmd(cmd, timeout=timeout, env=env); last_out = out or ''; (ok, detail) = check(rc, out, err); rec = {'attempt': i + 1, 'startedAt': started, 'durationMs': int((time.monotonic() - t0) * 1000), 'rc': rc, 'ok': bool(ok), 'detail': '' if ok else str(detail or (err or out).strip())[:400]}
        attempts.append(rec)
        if ok:
            return (True, '', attempts, last_out)
        if i + 1 < REPORT_ATTEMPTS:
            rec['sleepMs'] = int(_sleep_before_next(delays, i) * 1000)
    return (False, (attempts[-1]['detail'] if attempts else 'report failed') or 'report failed', attempts, last_out)

def _status_sidecar_path(date_str: str, archive_dir: str=ARCHIVE_DIR) -> str:
    return os.path.join(archive_dir, f'daily-stage1-status-{date_str}.json')

def read_status_sidecar(date_str: str, archive_dir: str=ARCHIVE_DIR) -> dict[str, Any]:
    try:
        with open(_status_sidecar_path(date_str, archive_dir), 'r', encoding='utf-8') as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def write_status_sidecar(date_str: str, payload: dict[str, Any], archive_dir: str=ARCHIVE_DIR) -> str:
    p = _status_sidecar_path(date_str, archive_dir); merged = dict(read_status_sidecar(date_str, archive_dir)); merged.update(payload); _write_text_atomic(p, json.dumps(merged, ensure_ascii=False, indent=2) + '\n'); return p

def _degraded_banner(reason: str) -> str:
    short = re.sub('\\s+', ' ', str(reason or 'unknown error')).strip()[:200]; return f'> 🔴 {DEGRADED_MARK}：Stage1 上游 daily_topdown_report.mjs 经 {REPORT_ATTEMPTS} 次有界退避重试耗尽（{short}）。主报告头红标保留，发布门禁通过时自动进入升级复核分支，禁止静默跳过。'

def _facts_degraded(date_str: str, archive_dir: str=ARCHIVE_DIR) -> tuple[bool, str]:
    p = os.path.join(archive_dir, f'daily-facts-{date_str}.md')
    try:
        with open(p, 'r', encoding='utf-8', errors='replace') as fh:
            head = fh.read(4096)
        if DEGRADED_MARK in head or ('Stage1 上游' in head and 'degraded' in head):
            return (True, f'facts_degraded:{p}')
    except OSError:
        pass
    return (False, '')

def _status_sidecar_degraded(date_str: str, archive_dir: str=ARCHIVE_DIR) -> tuple[bool, str]:
    return (True, f'status_sidecar_degraded:{_status_sidecar_path(date_str, archive_dir)}') if str(read_status_sidecar(date_str, archive_dir).get('stage1_status') or '').lower() == 'degraded' else (False, '')

def _fetch_report_json_for_draft(env: dict[str, str], date_str: str, report_script: str, draft_dir: str) -> tuple[bool, str, list[dict[str, Any]], dict[str, Any] | None, str]:
    os.makedirs(draft_dir, exist_ok=True); (fd, tmp_md) = tempfile.mkstemp(prefix=f'.daily-report-{date_str}-', suffix='.md', dir=draft_dir); os.close(fd)
    try:
        if not os.path.isfile(report_script):
            return (False, f'script not found: {report_script}', [], None, '')

        def check(rc: int, out: str, err: str) -> tuple[bool, str]:
            if rc != 0:
                return (False, f'rc={rc}: {(err or out).strip()[:300]}')
            md_ok = os.path.isfile(tmp_md) and os.path.getsize(tmp_md) > 0; parsed_ok = False
            if out and out.strip().startswith('{'):
                with contextlib.suppress(Exception):
                    parsed_ok = isinstance(json.loads(out), dict)
            if md_ok and parsed_ok:
                return (True, '')
            return (False, 'report facts markdown missing or empty' if not md_ok else 'report stdout missing valid JSON object')
        (ok, err, attempts, last_out) = run_report_with_retries([NODE_BIN, report_script, '--date', date_str, '--out', tmp_md, '--json'], env=env, check=check)
        if not ok:
            return (False, err, attempts, None, '')
        parsed_json = None
        with contextlib.suppress(Exception):
            if last_out and last_out.strip().startswith('{'):
                maybe = json.loads(last_out); parsed_json = maybe if isinstance(maybe, dict) else None
        if parsed_json is None:
            return (False, 'report stdout missing valid JSON object', attempts, None, '')
        try:
            with open(tmp_md, 'r', encoding='utf-8', errors='replace') as fh:
                md_text = fh.read()
        except Exception:
            md_text = ''
        if not md_text.strip():
            return (False, 'report facts markdown missing or empty', attempts, None, '')
        return (True, '', attempts, parsed_json, md_text)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp_md)

def _md_cell(v: Any) -> str:
    return re.sub('\\s+', ' ', str(v if v is not None else '')).replace('|', '/').strip()

def _usd(v: Any) -> str:
    try:
        return f'${float(v):,.2f}'
    except Exception:
        return _md_cell(v)

def _num(v: Any, digits: int=0) -> str:
    try:
        f = float(v); return f'{int(round(f)):,}' if digits == 0 else f'{f:,.{digits}f}'
    except Exception:
        return _md_cell(v)

def _pct(v: Any, digits: int=1) -> str:
    try:
        return f'{float(v) * 100:.{digits}f}%'
    except Exception:
        return _md_cell(v)

def _table(headers: list[str], rows: list[list[Any]]) -> str:
    lines = ['| ' + ' | '.join((_md_cell(h) for h in headers)) + ' |', '|' + '|'.join(['---'] * len(headers)) + '|']
    for row in rows:
        cells = [_md_cell(c) for c in row] + [''] * max(0, len(headers) - len(row)); lines.append('| ' + ' | '.join(cells[:len(headers)]) + ' |')
    return '\n'.join(lines)

def _report_summary_bits(data: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    top = data.get('top') if isinstance(data.get('top'), dict) else {}; return {k: top.get(k) for k in ('cost', 'calls', 'cacheHitRate', 'badCalls', 'retry', 'err', 'rejected', 'tokens', 'sessions')} | {'mappedRows': top.get('mappedRows') or (data.get('attribution') or {}).get('mapped')}

def _render_brief_report_sections(data: dict[str, Any] | None) -> tuple[str, str, str]:
    if not isinstance(data, dict):
        return ('## 一、整体成本\n\n- 数据不可用（Stage1 报告未产出可解析 JSON）；{{TODO:由 Stage2 核对原始事实包后补齐 Total USD、调用、缓存与桶/角色精确数字。}}\n', '## 二、逐 Action 指标去黑盒\n\n{{TODO:逐 Action 指标表不可用；请从同日 -full.md 原始事实包补齐角色/Action 成本、API 轮次、Read 重读与工具构成。}}\n', '## 三、工作质量与效果\n\n{{TODO:补工作质量与效果（审/编比、返工、静默假绿抽查、失败率、归因映射率）；Phase1 报告无 qualitySummary，禁止臆造。}}\n')
    b = _report_summary_bits(data); total = float(b.get('cost') or 0) or 1.0; s1 = ['## 一、整体成本', '', f"- Total USD（唯一主轴）：`{_usd(b.get('cost'))}`；调用 {_num(b.get('calls'))}；缓存命中 {_pct(b.get('cacheHitRate'), 2)}；失败/重试 {_num(b.get('badCalls'))}/{_num(b.get('retry'))}；tokens {_num(b.get('tokens'))}。", '']
    for (title, obj) in (('桶', data.get('buckets')), ('角色（Top 8，完整见 -full.md）', data.get('roles'))):
        items = sorted(((k, v) for (k, v) in obj.items() if isinstance(v, dict)), key=lambda kv: float(kv[1].get('cost') or 0), reverse=True) if isinstance(obj, dict) else []; rows = [[n, _usd(i.get('cost')), f"{float(i.get('cost') or 0) / total * 100:.1f}%", _num(i.get('calls')), _num(i.get('sessions'))] for (n, i) in items[:8 if title.startswith('角色') else 99]]
        if rows:
            s1 += [_table([title, '费用 (USD)', '占比', '调用', '会话'], rows), '']
    s1.append('{{TODO:解释整体成本相对 $300/天 红线差距与 Top 驱动（必须引用上面精确数字，不得空泛）。}}'); s2 = ['## 二、逐 Action 指标去黑盒', '']; rows = []
    for it in (data.get('actionAnatomy') if isinstance(data.get('actionAnatomy'), list) else [])[:6]:
        if isinstance(it, dict):
            ops = it.get('topOps'); ops = ', '.join((str(x) for x in ops[:4])) if isinstance(ops, list) else ops; rows.append([_md_cell(it.get('role')), _num(it.get('sessions')), _usd(it.get('cost')), _usd(it.get('avgUsd')), _num(it.get('avgApiCalls'), 1), _pct(it.get('repeatReadRate'), 1), _md_cell(ops)])
    if rows:
        s2 += [_table(['角色/Action', '会话', '费用 USD', '均USD/场', '均API轮', 'Read重读率', 'Top 操作'], rows), '']
    s2.append('{{TODO:逐 Action 去黑盒结论（协调/播报/A1-A4 内部分解、坏重读与重复工具调用原因，引用精确数字；完整表见 -full.md）。}}'); s3 = ['## 三、工作质量与效果', '']; qs = data.get('qualitySummary'); s3.append('- 质量摘要（API qualitySummary）：`' + _md_cell(json.dumps(qs, ensure_ascii=False)[:800]) + '`' if isinstance(qs, dict) and qs else '- Phase1 报告尚无 `qualitySummary`（待 Item371 合并后 Phase2 接入）；以下只列已有可核验信号，禁止臆造质量数字。')
    (tel, eff, attrib) = (data.get('telemetry') if isinstance(data.get('telemetry'), dict) else {}, data.get('effectiveness') if isinstance(data.get('effectiveness'), dict) else {}, data.get('attribution') if isinstance(data.get('attribution'), dict) else {}); ad = eff.get('antiDecay') if isinstance(eff.get('antiDecay'), dict) else {}
    s3 += ['- 已有信号：telemetry 失败记录 `%s` 条；antiDecay 红灯项 `%s` 项；归因映射率 `%s`（%s/%s）；DB 错误 `%s` 条。' % (len(tel.get('failures') if isinstance(tel.get('failures'), list) else []), sum((1 for v in ad.values() if isinstance(v, dict) and v.get('redLight'))), _pct(attrib.get('mappingRate'), 1), _num(attrib.get('mapped')), _num(attrib.get('rows')), len(data.get('dbErrors') or [])), '{{TODO:填工作质量与效果（审/编比、返工、静默假绿/未验证边界抽查 ≥2 单、失败/重试率）并给出真实证据。}}']
    return ('\n'.join(s1) + '\n', '\n'.join(s2) + '\n', '\n'.join(s3) + '\n')

_ARROW_RE = re.compile(r'\s*(?:→|->)\s*')
_BRIEF_OUTCOME_FALLBACK_RE = re.compile(
    r'\$\s*\d|\d+(?:\.\d+)?\s*(?:USD|美元|元|tokens?)(?![A-Za-z0-9])'
    r'|\d+(?:\.\d+)?\s*(?:ms|毫秒|sec(?:onds?)?|s|秒|min(?:utes?)?|分钟|小时|h)(?![A-Za-z0-9])'
    r'|\d+(?:\.\d+)?\s*(?:KB|MB|GB|B|M|字节)(?![A-Za-z0-9])'
    r'|\d+(?:\.\d+)?\s*%[^\n]{0,8}(?:一致|匹配|成功|命中|通过|达标|全|纯读|覆盖|省|降|增|提升|提高|减少|缩短|下降|降低|节省|回落|收窄|压降|增加)'
    r'|(?:一致|匹配|成功|命中|通过|达标|省|降|增|提升|提高|减少|缩短|下降|降低|节省|回落|收窄|压降|增加)[^\n]{0,8}\d+(?:\.\d+)?\s*%'
    r'|(?:^|[^\w])\d+(?:\.\d+)?\s*%'
    r'|零(?:缺陷|返工|漏检|误杀|误报|误触|超时|回归|异常|错|污染|泄露|截断|越权|额外工具)'
    r'|(?:漏网|漏检|误杀|误报|误触|报错|错误|失败|超时|fallback|逃逸|FN|FP|P0|P1|P2|回归|返工|僵尸|未关|超标|违规|截断|异常|污染|泄露|偏差|缺口|缺陷|问题|盲区|冗余)\s*[:=<>≤≥]?\s*\d+'
    r'|\d+\s*(?:个|条|次|项|例|单|%|B|KB|MB|GB|s|ms)?\s*(?:漏网|漏检|误杀|误报|误触|报错|错误|失败|超时|fallback|逃逸|回归|返工|僵尸|未关|超标|违规|截断|异常|污染|泄露|偏差|缺口|缺陷|问题|盲区|冗余|越权)'
    r'|\d+\s*/\s*\d+\s*(?:一次|全部|均|全)?\s*(?:通过|提交|成功|一致|命中|合格)'
    r'|\d+\s*/\s*\d+\s*=\s*\d+(?:\.\d+)?%?'
    r'|(?<![A-Za-z0-9_])\d+\s*/\s*0(?![0-9.])'
    r'|(?:达标|未达|低于|高于|<=|>=|<|>)\s*\d+(?:\.\d+)?',
    re.I,
)
_BRIEF_COUNT_ONLY_FALLBACK_RE = re.compile(r'(?:(?:调用|拦截|工具调用|规则拦截|轮次|API\s*调用|tool\s*calls?)\s*(?:次数|轮数|数|量)?\s*[:=：]?\s*\d+(?:\.\d+)?\s*(?:次|轮|回合|turns?)?|turns?\s*[:=：]\s*\d+(?:\.\d+)?)', re.I)
_BRIEF_EMPTY_FALLBACK_RE = re.compile(r'无变更空跑|空跑|无实盘样本|零实盘样本|无样本|未观测到样本|零样本|零实盘|零单|\d+\s*/\s*0(?![0-9.])')
_BRIEF_USES_A_RE = re.compile(r'(?:沿用|复用|照搬|套用|借用|引用|使用|用)\s*A\s*侧|(?:同|等于|等同)\s*A\s*侧|A\s*侧(?:指标|结果|耗时|数据)?(?:沿用|复用|照搬|套用|借用|引用|不变|相同)', re.I)

def _cut_bytes(text: str, max_bytes: int) -> str:
    raw = str(text or '').encode('utf-8')
    if len(raw) <= max_bytes:
        return str(text or '')
    if max_bytes <= 0:
        return ''
    if max_bytes < 4:
        return raw[:max_bytes].decode('utf-8', 'ignore')
    return raw[:max_bytes - 3].decode('utf-8', 'ignore').rstrip() + '…'

def _strip_ab_next_step(text: Any) -> str:
    return str(text or '').split('；下一步：', 1)[0].strip()

def _brief_ab_row_error(cell: Any, mod: Any=None) -> str:
    s = _strip_ab_next_step(_md_cell(cell))
    if not s or s in {'-', '—', '已闭环', '无'}:
        return 'missing_paired_ab'
    left, right = _split_ab_summary_sides(s, mod)
    if not left or not right:
        return 'missing_paired_ab'
    labeled_sep = bool(re.search(r'(?<![A-Za-z0-9_])B\s*[\(:：（]', s)) or bool(re.search(r'\s+(?:vs\.?|对比)\s+', s, re.I))
    if not labeled_sep and len(re.findall(r'→|->', s)) > 1:
        return 'missing_paired_ab'
    if not re.search(r'\d', left) or not re.search(r'\d', right):
        return 'missing_paired_ab'
    outcome_re = getattr(mod, 'OUTCOME_METRIC_RE', None) or _BRIEF_OUTCOME_FALLBACK_RE
    count_re = getattr(mod, 'COUNT_ONLY_RE', None) or _BRIEF_COUNT_ONLY_FALLBACK_RE
    empty_re = getattr(mod, 'EMPTY_RUN_RE', None) or _BRIEF_EMPTY_FALLBACK_RE
    b_clean = count_re.sub('', right)
    if not outcome_re.search(b_clean):
        return 'b_side_missing_outcome_metric'
    if empty_re.search(right):
        return 'empty_run_zero_sample'
    if _BRIEF_USES_A_RE.search(right):
        return 'b_side_uses_a_side_metric'
    return ''

def _split_ab_segments(side: str) -> list[str]:
    segs: list[str] = []; buf: list[str] = []; depth = 0; i = 0
    while i < len(side):
        ch = side[i]
        if ch in '([（【{':
            depth += 1; buf.append(ch); i += 1; continue
        if ch in ')]）】}':
            depth = max(0, depth - 1); buf.append(ch); i += 1; continue
        is_sep = False
        if depth == 0 and ch in ',，;；、|':
            prev = side[i - 1] if i > 0 else ''; nxt = side[i + 1] if i + 1 < len(side) else ''
            is_sep = not (ch in ',，' and prev.isdigit() and nxt.isdigit())
        elif depth == 0 and ch == '/':
            prev = side[i - 1] if i > 0 else ''; nxt = side[i + 1] if i + 1 < len(side) else ''
            is_sep = not (prev.isdigit() and nxt.isdigit())
        if is_sep:
            seg = ''.join(buf).strip()
            if seg:
                segs.append(seg)
            buf = []; i += 1; continue
        buf.append(ch); i += 1
    seg = ''.join(buf).strip()
    if seg:
        segs.append(seg)
    return segs

def _seg_score(seg: str, mod: Any=None) -> int:
    if not re.search(r'\d', seg) or '→' in seg or '->' in seg or TODO_RE.search(seg):
        return -99
    score = 0
    if re.search(r'[$¥]|USD|美元|元|刀|tokens?', seg, re.I):
        score += 5
    if re.search(r'\d+(?:\.\d+)?\s*(?:ms|毫秒|sec(?:onds?)?|s|秒|min(?:utes?)?|分钟|小时|h)(?![A-Za-z0-9])', seg, re.I):
        score += 5
    if re.search(r'\d+(?:\.\d+)?\s*(?:KB|MB|GB|B|M|字节)(?![A-Za-z0-9])', seg):
        score += 4
    if re.search(r'(?:降|降低|下降|减少|缩短|提升|提高|增加|省|省下|压降|削减|降幅|回落|收窄|提升至|降至|降到)[^\n]{0,10}\d+(?:\.\d+)?\s*%|-\d+(?:\.\d+)?%', seg):
        score += 4
    if re.search(r'%', seg):
        score += 2
    if re.search(r'漏网|漏检|误杀|误报|误触|报错|错误|失败|超时|fallback|逃逸|回归|返工|缺陷|问题|污染|泄露|截断|违规|越权|P0|P1|P2|通过|成功|一致|达标|命中|零|归零|全拦|召回|超标|异常', seg, re.I):
        score += 3
    if re.search(r'\d+\s*/\s*\d+', seg):
        score += 2
    outcome_re = getattr(mod, 'OUTCOME_METRIC_RE', None) or _BRIEF_OUTCOME_FALLBACK_RE
    count_re = getattr(mod, 'COUNT_ONLY_RE', None) or _BRIEF_COUNT_ONLY_FALLBACK_RE
    if outcome_re.search(count_re.sub('', seg)):
        score += 6
    if re.search(r'^\s*(?:均\s*)?\d+(?:\.\d+)?\s*(?:c|次|轮|calls?)\s*$', seg, re.I) and not re.search(r'[$¥%]|漏|误|超时|失败|成功|通过|一致|达标|KB|MB|GB|ms|秒', seg, re.I):
        score -= 4
    if re.search(r'待|未达|目标|Item\s*\d|转\s*Item|观察', seg):
        score -= 1
    return score

def _compact_ab_side(side: str, budget: int, mod: Any=None) -> str:
    side = _md_cell(side)
    if len(side.encode('utf-8')) <= budget:
        return side
    segs = _split_ab_segments(side); cands = [(i, _seg_score(seg, mod), seg) for (i, seg) in enumerate(segs)]
    cands = [c for c in cands if c[1] > -90 and re.search(r'\d', c[2])]
    if not cands:
        return _cut_bytes(side, budget)
    cands.sort(key=lambda x: (-x[1], x[0])); chosen: list[tuple[int, str]] = []; used = 0
    for (i, sc, seg) in cands:
        if sc < 0 and chosen:
            continue
        seg_b = seg.encode('utf-8'); sep_cost = 1 if chosen else 0
        if used + sep_cost + len(seg_b) <= budget:
            chosen.append((i, seg)); used += sep_cost + len(seg_b)
        elif not chosen:
            chosen.append((i, _cut_bytes(seg, budget))); used = budget; break
    if not chosen:
        return _cut_bytes(side, budget)
    chosen.sort(key=lambda x: x[0])
    return _cut_bytes('/'.join((s for (_, s) in chosen)), budget)

def _side_with_digit(compacted: str, raw: str, budget: int) -> str:
    if re.search(r'\d', compacted):
        return compacted
    raw_cut = _cut_bytes(raw, budget)
    if re.search(r'\d', raw_cut):
        return raw_cut
    m = re.search(r'\d', raw)
    if not m:
        return compacted
    start = max(0, m.start() - max(0, budget // 2)); window = _cut_bytes(raw[start:], budget)
    return window if re.search(r'\d', window) else _cut_bytes(raw[m.start():], budget)

def _split_ab_summary_sides(raw: str, mod: Any=None) -> tuple[str, str]:
    splitter = getattr(mod, 'split_ab_metrics', None)
    if callable(splitter):
        try:
            left, right = splitter(raw)
            if left and right:
                return (left.strip(), right.strip())
        except Exception:
            pass
    m = _ARROW_RE.search(raw)
    if m:
        return (raw[:m.start()].strip(), raw[m.end():].strip())
    m = re.search(r'\s+(?:vs\.?|对比)\s+', raw, re.I)
    if m:
        return (raw[:m.start()].strip(), raw[m.end():].strip())
    return ('', '')

def _join_ab_summary(left: str, right: str, labeled: bool) -> str:
    if labeled:
        return f'A(改前): {left}→B(改后): {right}'
    return f'{left}→{right}'

def _compact_ab_summary(ab_metrics: Any, mod: Any=None, max_bytes: int=200) -> str:
    raw = _md_cell(ab_metrics)
    if not raw:
        return ''
    (left_raw, right_raw) = _split_ab_summary_sides(raw, mod)
    if not left_raw or not right_raw:
        return _cut_bytes(raw, max_bytes)
    left_stripped = re.sub(r'^\s*A\s*[（(][^）)]*[）)]\s*[:：]?\s*', '', left_raw, flags=re.I).strip() or left_raw
    right_stripped = re.sub(r'^\s*B\s*[（(][^）)]*[）)]\s*[:：]?\s*', '', right_raw, flags=re.I).strip() or right_raw
    left = left_stripped if re.search(r'\d', left_stripped) else left_raw
    right = right_stripped if re.search(r'\d', right_stripped) else right_raw
    labeled = any(x in left_raw or x in right_raw for x in ('→', '->'))
    overhead = len('A(改前): '.encode('utf-8')) + len('B(改后): '.encode('utf-8')) if labeled else 0
    avail = max(40, max_bytes - len('→'.encode('utf-8')) - overhead)
    l_b = len(left.encode('utf-8')); r_b = len(right.encode('utf-8'))
    if l_b + r_b <= avail:
        summary = _join_ab_summary(left, right, labeled)
        return summary if len(summary.encode('utf-8')) <= max_bytes else _cut_bytes(summary, max_bytes)
    total = max(1, l_b + r_b); lbudget = min(max(40, int(avail * l_b / total)), avail - 40); rbudget = avail - lbudget
    l = _side_with_digit(_compact_ab_side(left, lbudget, mod), left_raw, lbudget); r = _side_with_digit(_compact_ab_side(right, rbudget, mod), right_raw, rbudget)
    summary = _join_ab_summary(l, r, labeled)
    if _brief_ab_row_error(summary, mod):
        for seg in sorted(_split_ab_segments(right), key=lambda s: _seg_score(s, mod), reverse=True):
            if not re.search(r'\d', seg):
                continue
            cand = _join_ab_summary(l, _cut_bytes(seg, rbudget), labeled)
            if not _brief_ab_row_error(cand, mod):
                summary = cand; break
    return _cut_bytes(summary, max_bytes)

def _ledger_yesterday_section(selected: list[dict[str, Any]], all_count: int, date_str: str, ledger_path: str, field_errors: list[str], mod: Any=None) -> str:
    n = len(selected); closed = sum((1 for it in selected if str(it.get('stage')) in CLOSED_STAGES)); verified = sum((1 for it in selected if str(it.get('stage')) == 'verified')); canceled = sum((1 for it in selected if str(it.get('stage')) == 'canceled')); lines = ['## 四、事后回溯与成对 A→B', '', f'- 唯一台账：`{ledger_path}`（只读 SSOT；旧手写复盘台账已停读停写）；全量 {all_count} 条。']
    if field_errors:
        lines.append(f'- 台账字段契约告警：{len(field_errors)} 项（发布门禁 G2 将逐项阻断）；示例：`{field_errors[0]}`。')
    if n == 0:
        return '\n'.join(lines + [f'- 昨日（{date_str}）提交及当前未闭环活跃项空集：N=0；闭环率：0/0；契约：按 `updated_at` CST 日期或未闭环活跃口径核对为 0 条，禁止虚构条目、删除痕迹或拿其他日期数字冒充样本。', '', '{{TODO:说明昨日空集原因与今日改进/回溯计划（不得伪造 A→B 样本）。}}']) + '\n'
    lines += [f'- 昨日（{date_str}）提交及当前未闭环活跃项：{n} 项；闭环率：{closed}/{n}（verified={verified}；canceled={canceled}；其他={n - closed}）。', '']; rows = []
    for it in selected:
        stage = str(it.get('stage') or '')
        if stage in ('verified', 'ab'):
            cell = _compact_ab_summary(it.get('ab_metrics') or '', mod=mod)
            if stage == 'ab':
                nxt = _md_cell(it.get('next_check') or '')
                if nxt and not TODO_RE.search(nxt):
                    cell = f'{cell}；下一步：{_cut_bytes(nxt, 60)}' if cell else _cut_bytes(nxt, 80)
            cell = cell or '-'
        else:
            cell = _md_cell(it.get('next_check') or '') or '-'
        rows.append([f"#{it['_iid']}", it.get('title') or '', f"`{stage}`（{STAGE_LABELS.get(stage, '未知状态')}）", cell])
    lines += [_table(['台账 #', '标题', '状态', '成对 A→B（改前→改后）/ 下一步'], rows), '', '{{TODO:事后回溯结论：逐项说明未闭环项下一步与成对 A→B 是否达标/反效果（完整成对 A→B 原文与全量静态台账见同日 -full.md；严禁以调用次数或倍数冒充结果）。}}']; return '\n'.join(lines) + '\n'

def _ssot_reds_compact(red_items: list[dict[str, Any]], limit: int=5) -> str:
    keys = [str(r.get('key')) for r in red_items[:limit]]
    if not keys:
        return '无'
    return '、'.join(keys) + (f' 等 {len(red_items)} 项' if len(red_items) > limit else '')

def _ssot_scan_facts(ssot_scan: dict[str, Any] | None) -> str:
    scan = ssot_scan or {}
    t = scan.get('totals') or {}
    reds = scan.get('redItems') or []
    return f"活跃 Bot {t.get('botCount', 0)} 个：SOUL+MEMORY {t.get('soulMemoryFiles', 0)}文件{t.get('soulMemoryBytes', 0)}B，memory/ 根目录{t.get('memoryRootFiles', 0)}文件{t.get('memoryRootBytes', 0)}B；shared-rules/ {t.get('sharedRulesFiles', 0)}文件{t.get('sharedRulesBytes', 0)}B；超限项{t.get('redCount', 0)}项（{_ssot_reds_compact(reds)}）"

def _ssot_section(all_count: int, n: int, ssot_scan: dict[str, Any]) -> str:
    scan = ssot_scan or {}
    t = scan.get('totals') or {}
    reds = scan.get('redItems') or []
    scopes = sorted({str(r.get('scope')) for r in reds if r.get('scope')})
    scan_text = f'只读扫描唯一改进台账 {all_count} 条（昨日提交及未闭环活跃项 {n} 条）与报告/事实包；SSOT 磁盘：{_ssot_scan_facts(scan)}'
    if int(t.get('redCount', 0) or 0) > 0:
        cleanup = f"{{{{TODO:超限 scope：{'、'.join(scopes) or '见 redItems'}（共 {t.get('redCount', 0)} 项）；当轮清零或显著下降，或绑定真实活跃 Item #n 后收口（不得伪造清理）。}}}}"
    else:
        cleanup = '{{TODO:本轮磁盘超限项 0 项；填写当场复核/清理动作与结果（没做不得编非零）}}'
    rows = [['扫描', scan_text], ['代码优先过筛', '{{TODO:填代码/Hook 优先过筛结果（精确数字与去向；可代码解决禁止写入 .md）}}'], ['反向减法字节', '{{TODO:填真实反向减法字节数；若真实为 0 必须写 0（原因）}}'], ['清理动作', cleanup]]
    return '## 五、SSOT 4 步回执\n\n' + _table(['步骤', '回执'], rows) + '\n'

def _format_ssot_full_section(ssot_scan: dict[str, Any] | None, ssot_baseline: dict[str, Any] | None=None) -> str:
    scan = ssot_scan or {}
    lines = ['## SSOT 磁盘客观扫描明细（0-Token）', '', _ssot_summary_line(scan.get('totals') or {})]
    if isinstance(ssot_baseline, dict) and ssot_baseline:
        bt = ssot_baseline.get('totals') or {}
        lines.append(f"- 同日 Stage1 基线：scannedAt={ssot_baseline.get('scannedAt') or '-'}；合计 {bt.get('totalBytes', '-')}B；超限项 {bt.get('redCount', '-')} 项。")
    else:
        lines.append('- 同日 Stage1 基线：无（sidecar 未含 ssotScanBaseline）。')
    lines += _ssot_detail_lines(scan, include_files=True)
    return '\n'.join(lines) + '\n'

def _b_clean_text(text: Any, limit: int=220) -> str:
    s = _md_cell(text).replace(RED, '').replace('⚠️', '').strip(' :：|-—*')
    return _cut_bytes(s, limit)

def _b_fields_from_row(cells: list[str]) -> dict[str, str]:
    status = cells[3] if len(cells) > 3 else (cells[-1] if cells else ''); m = B_SUMMARY_SPEC_RE.search(status) or B_SPEC_RE.search(status)
    title = _b_clean_text(m.group(1) if m else (cells[2] if len(cells) > 2 else status), 120)
    evidence = _b_clean_text(cells[0] if cells else '', 160); root = _b_clean_text(cells[1] if len(cells) > 1 else '', 120); plan = _b_clean_text(cells[2] if len(cells) > 2 else '', 220)
    scope = _b_clean_text(f'触发：{evidence}；根因：{root}', 260) if (evidence or root) else (title or '见上表对应改进项')
    return {'title': title or 'B 类方案', 'scope': scope, 'mechanism': plan or title or '见上表改进方案与目标', 'rollback': '未上线，待拍板后实施；回滚为保持现状不启用，按上表触发数据持续复核风险。'}

def _render_b_class_summary_block(items: list[list[str]], *, limit: int=220) -> str:
    if not items:
        return ''
    lines = [B_SUMMARY_HEADING, '']
    for (idx, cells) in enumerate(items):
        f = _b_fields_from_row([str(c) for c in cells])
        if limit < 220:
            f = {k: _b_clean_text(v, max(30, limit if k != 'title' else max(24, limit // 2))) for (k, v) in f.items()}
        title = f['title'] or f'B 类方案 {idx + 1}'; scope = f['scope'] or '见上表对应改进项'; mech = f['mechanism'] or '见上表改进方案与目标'; roll = f['rollback'] or '未上线，拍板后实施；回滚为不启用新方案。'
        lines += [f'- **{title}**', f'  - 改动范围：{scope}', f'  - 核心机制/取舍：{mech}', f'  - 回滚/风险点：{roll}']
    return '\n'.join(lines) + '\n'

def _insert_after_bind_end(text: str, block: str) -> str:
    out: list[str] = []; inserted = False
    for ln in text.splitlines():
        out.append(ln)
        if not inserted and BIND_END in ln:
            if block.strip():
                out.append(''); out += block.rstrip('\n').splitlines()
            inserted = True
    res = '\n'.join(out)
    return res + ('\n' if text.endswith('\n') else '')

def _extract_b_class_items(section6_text: str) -> list[list[str]]:
    items: list[list[str]] = []; lines = section6_text.splitlines()
    for tbl in _parse_tables(lines, 0, len(lines)):
        for (_, cells) in tbl['rows']:
            if not cells or all((not c.strip() for c in cells)):
                continue
            if TODO_RE.search(' '.join(cells)):
                continue
            status = cells[3] if len(cells) > 3 else cells[-1]
            if re.search(r'B\s*类', status) or B_SUMMARY_SPEC_RE.search(status):
                items.append(cells)
    return items

def _ensure_b_class_summary(brief_text: str, max_bytes: int=BRIEF_MAX_BYTES) -> tuple[str, bool]:
    if B_SUMMARY_HEADING in brief_text or BIND_END not in brief_text:
        return (brief_text, False)
    sec6 = '\n'.join(section_lines(brief_text, BRIEF_SECTIONS[5])); items = _extract_b_class_items(sec6)
    if not items:
        return (brief_text, False)
    for limit in (220, 160, 110, 80, 50):
        block = _render_b_class_summary_block(items, limit=limit); candidate = _insert_after_bind_end(brief_text, block)
        if len(candidate.encode('utf-8')) <= max_bytes:
            return (candidate, True)
    return (brief_text, False)

def _section6_section() -> str:
    headers = '| ' + ' | '.join(SECTION6_HEADERS) + ' |'; todo = '| {{TODO:触发数据证据（精确数字，必须属于本行）}} | {{TODO:根因}} | {{TODO:改进方案 & 锁定目标 A/B 指标}} | {{TODO:执行分层与状态（A类 Item #n / msg_<hex> / 当场已闭环(...)；B类 待Owner确认Spec(...)；逃生阀 观测免立项(...)）}} |'; return f'## 六、今日改进清单（数据驱动）\n\n{BIND_START}\n{headers}\n|---|---|---|---|\n{todo}\n{BIND_END}\n'

def _draft_header(date_str: str, degraded: bool, degraded_reason: str, report_attempts: list[dict[str, Any]], reused_stage1: bool=False) -> list[str]:
    if degraded:
        return [f'# {date_str} 每日复盘（精简主报骨架 · 0-Token 预填）', '', _degraded_banner(degraded_reason), f'> {REPEAT_MARK}：首日 degraded 自动进入Planner联合复盘升级分支。', '']
    if reused_stage1:
        return [f'# {date_str} 每日复盘（精简主报骨架 · 0-Token 预填）', '', '> 09:20 晨间数据采集成功（已复用当日 Stage1 事实包与原始 JSON，本次未重复采集）；本稿为 0-Token 骨架，填充后必须过 `--publish` 六门禁。', '']
    return [f'# {date_str} 每日复盘（精简主报骨架 · 0-Token 预填）', '', f'> 晨间数据采集成功（本次 draft 补采，报告调用 {len(report_attempts)} 次，上限 {REPORT_ATTEMPTS}）；本稿为 0-Token 骨架，填充后必须过 `--publish` 六门禁。', '']

def build_brief_draft(date_str: str, report_data: dict[str, Any] | None, report_md: str, report_attempts: list[dict[str, Any]], ledger_data: dict[str, Any] | None, ledger_err: str | None, degraded: bool, degraded_reason: str, env: dict[str, str], reused_stage1: bool=False, ssot_scan: dict[str, Any] | None=None) -> tuple[str, int, list[str]]:
    scan = ssot_scan if ssot_scan is not None else scan_ssot_disk(env); (lines, warnings) = (_draft_header(date_str, degraded, degraded_reason, report_attempts, reused_stage1=reused_stage1), []); lines += list(_render_brief_report_sections(report_data)); items: list[Any]; (all_count, ledger_path, field_errors) = (0, _resolve_cfg_path('ledger_json', env), [])
    if ledger_data is None:
        field_errors.append(ledger_err or 'ledger_unavailable')
    else:
        items = ledger_data.get('items') or []; (all_count, ledger_path, field_errors) = (len(items), ledger_data.get('path') or ledger_path, ledger_field_errors(items))
    (ledger_mod, _) = load_ledger_module(env); (selected, sel_errs) = select_ledger_items_for_date(items, date_str); lines += [_ledger_yesterday_section(selected, all_count, date_str, ledger_path, field_errors + sel_errs, mod=ledger_mod), _ssot_section(all_count, len(selected), scan), _section6_section()]; text = '\n'.join(lines); text = text if text.endswith('\n') else text + '\n'; size = len(text.encode('utf-8'))
    if size > BRIEF_TARGET_BYTES:
        warnings.append(f'brief_over_target: {size}B > {BRIEF_TARGET_BYTES}B (hard limit {BRIEF_MAX_BYTES}B)')
    return (text, size, warnings)

def build_full_draft(date_str: str, report_data: dict[str, Any] | None, report_md: str, report_attempts: list[dict[str, Any]], ledger_data: dict[str, Any] | None, ledger_err: str | None, degraded: bool, degraded_reason: str, env: dict[str, str], archive_dir: str=ARCHIVE_DIR, report_json_path: str | None=None, reused_stage1: bool=False, ssot_scan: dict[str, Any] | None=None, ssot_baseline: dict[str, Any] | None=None) -> str:
    scan = ssot_scan if ssot_scan is not None else scan_ssot_disk(env); lines = [f'# {date_str} 每日复盘 Full 原始证据稿（0-Token）', '']
    if degraded:
        lines += [_degraded_banner(degraded_reason), '']
    elif reused_stage1:
        lines += ['> 09:20 晨间数据采集成功（已复用当日 Stage1 事实包与原始 JSON，本次未重复采集）。', '']
    else:
        lines += [f'> 晨间数据采集成功；报告调用 {len(report_attempts)} 次（上限 {REPORT_ATTEMPTS}）。', '']
    lines += ['## 上游调用时间线', '']
    if reused_stage1:
        lines.append('- 已复用 09:20 Stage1 产物（本次 draft 未调用 node 采集）。')
    elif report_attempts:
        lines.append(_table(['attempt', 'startedAt', 'durationMs', 'rc', 'status', 'sleepMs', 'detail'], [[a.get('attempt'), a.get('startedAt'), a.get('durationMs'), a.get('rc'), 'ok' if a.get('ok') else 'fail', a.get('sleepMs', 0), a.get('detail', '')] for a in report_attempts]))
    else:
        lines.append('- report script missing; no call attempted.')
    lines.append('')
    if isinstance(report_data, dict):
        b = _report_summary_bits(report_data)
        lines += ['## 原始 Top 摘要（report JSON）', '', _table(['Total USD', 'calls', 'cacheHitRate', 'badCalls', 'retry', 'err', 'rejected', 'tokens', 'mappedRows'], [[_usd(b.get('cost')), _num(b.get('calls')), _pct(b.get('cacheHitRate'), 2), _num(b.get('badCalls')), _num(b.get('retry')), _num(b.get('err')), _num(b.get('rejected')), _num(b.get('tokens')), _num(b.get('mappedRows'))]]), '']
        for (title, key) in (('High Cost Sessions', 'highCostSessions'), ('Top Items', 'topItems'), ('Automation Top', 'automationTop'), ('Coordinator Top', 'coordinatorTop'), ('Unknown Top', 'unknownTop')):
            arr = report_data.get(key)
            if isinstance(arr, list) and arr:
                lines += [f'### {title}（原始 Top-N）', '', _table(['row（完整 JSON）'], [[json.dumps(x, ensure_ascii=False, sort_keys=True)] for x in arr]), '']
    json_path = report_json_path or os.path.join(archive_dir, f'daily-report-{date_str}.json')
    lines += ['## 原始报告 JSON（全量）', '', f'- 独立归档：`{json_path}`（不在本稿内嵌全量 JSON）', '']
    lines += ['## 完整静态台账（唯一 SSOT，只读）', '']
    if ledger_data is None:
        lines.append(f'- ledger unavailable: {ledger_err}')
    else:
        items = ledger_data.get('items') or []; lines += [f"- path: `{ledger_data.get('path')}`; total={len(items)}", '']; rows = [[json.dumps(it, ensure_ascii=False)] if not isinstance(it, dict) else [it.get(k) for k in ('id', 'item_id', 'stage', 'updated_at', 'title', 'plan_note', 'code_note', 'apply_note', 'ab_metrics', 'next_check', 'reviewed_by')] for it in items]
        lines.append(_table(['id', 'item_id', 'stage', 'updated_at', 'title', 'plan_note', 'code_note', 'apply_note', 'ab_metrics', 'next_check', 'reviewed_by'], rows))
    lines += ['', _format_ssot_full_section(scan, ssot_baseline).rstrip('\n')]
    lines += ['', '## 原始事实包（daily_topdown_report.mjs 输出）', '', report_md.strip() if report_md.strip() else '（无 markdown 输出；见上方 report JSON 摘要）', '']; return '\n'.join(lines)

def _is_json_dict(path: str) -> bool:
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            return isinstance(json.load(fh), dict)
    except Exception:
        return False

def _stage1_artifacts_reusable(date_str: str, archive_dir: str=ARCHIVE_DIR) -> tuple[bool, str, dict[str, Any], str, str]:
    sidecar_path = _status_sidecar_path(date_str, archive_dir); sidecar = read_status_sidecar(date_str, archive_dir); facts_path = os.path.join(archive_dir, f'daily-facts-{date_str}.md'); json_path = os.path.join(archive_dir, f'daily-report-{date_str}.json'); status = str(sidecar.get('stage1_status') or '').lower()
    if status != 'ok':
        return (False, f'sidecar_not_ok:{sidecar_path}:stage1_status={status or "missing"}', sidecar, facts_path, json_path)
    try:
        if not os.path.isfile(facts_path) or os.path.getsize(facts_path) <= 0:
            return (False, f'facts_missing_or_empty:{facts_path}', sidecar, facts_path, json_path)
    except OSError as exc:
        return (False, f'facts_unreadable:{facts_path}:{exc}', sidecar, facts_path, json_path)
    (fdeg, freason) = _facts_degraded(date_str, archive_dir)
    if fdeg:
        return (False, f'reuse_blocked:{freason}', sidecar, facts_path, json_path)
    if not os.path.isfile(json_path):
        return (False, f'report_json_missing:{json_path}', sidecar, facts_path, json_path)
    if not _is_json_dict(json_path):
        return (False, f'report_json_invalid:{json_path}', sidecar, facts_path, json_path)
    return (True, '', sidecar, facts_path, json_path)

def _normalize_report_json_pointer(full_text: str, date_str: str, archive_json_path: str) -> str:
    if not archive_json_path:
        return full_text
    expected = f'daily-report-{date_str}.json'
    lines = full_text.splitlines(keepends=True)
    h2 = extract_h2_headings(full_text)
    ranges = []
    for (i, (idx, title)) in enumerate(h2):
        if title == '原始报告 JSON（全量）':
            ranges.append((idx + 1, h2[i + 1][0] if i + 1 < len(h2) else len(lines)))
    if not ranges:
        ranges = [(0, len(lines))]
    for (start, end) in ranges:
        for i in range(start, end):
            raw = lines[i]
            body = raw.rstrip('\r\n')
            m = _REPORT_JSON_POINTER_RE.match(body)
            if m and os.path.basename(m.group(1).strip()) == expected:
                lines[i] = f'- 独立归档：`{archive_json_path}`（不在本稿内嵌全量 JSON）' + raw[len(body):]
                return ''.join(lines)
    return full_text

_REPORT_JSON_POINTER_RE = re.compile(r'^\s*-\s*独立归档[：:]\s*`([^`\n]+)`', re.M)

def _extract_report_json_pointer(full_text: str, date_str: str) -> str:
    if not full_text:
        return ''
    expected = f'daily-report-{date_str}.json'
    section = '\n'.join(section_lines(full_text, '## 原始报告 JSON（全量）'))
    for text in (section, full_text):
        for m in _REPORT_JSON_POINTER_RE.finditer(text):
            candidate = m.group(1).strip()
            if os.path.basename(candidate) == expected:
                return candidate
    return ''

def execute_draft(*, env: dict[str, str], date_str: str | None=None, now_cst: dt.datetime | None=None, draft_dir: str | None=None, archive_dir: str=ARCHIVE_DIR, report_script: str=REPORT_SCRIPT, ledger_json: str | None=None, force_refresh: bool=False) -> dict[str, Any]:
    now = now_cst or dt.datetime.now(tz=CST); now = now.replace(tzinfo=CST) if now.tzinfo is None else now.astimezone(CST); (date_str, ddir) = (resolve_target_date(date_str, now), draft_dir or DRAFT_DIR); os.makedirs(ddir, exist_ok=True); (brief_path, full_path) = (os.path.join(ddir, f'daily-review-brief-draft-{date_str}.md'), os.path.join(ddir, f'daily-review-full-draft-{date_str}.md'))
    reused_stage1 = False; reuse_reason = ''; attempts: list[dict[str, Any]] = []; report_data: dict[str, Any] | None = None; report_md = ''; report_ok = False; report_error = ''; report_json_path = ''; facts_path = os.path.join(archive_dir, f'daily-facts-{date_str}.md')
    if force_refresh:
        reuse_reason = 'force_refresh'
    else:
        (reusable, reuse_reason, _sidecar, reuse_facts, reuse_json) = _stage1_artifacts_reusable(date_str, archive_dir)
        if reusable:
            try:
                with open(reuse_json, 'r', encoding='utf-8') as fh:
                    parsed = json.load(fh)
                with open(reuse_facts, 'r', encoding='utf-8', errors='replace') as fh:
                    reuse_md = fh.read()
                if isinstance(parsed, dict) and reuse_md.strip():
                    (report_ok, report_data, report_md, facts_path, report_json_path, reused_stage1) = (True, parsed, reuse_md, reuse_facts, reuse_json, True)
                else:
                    reuse_reason = 'stage1_reuse_unreadable'
            except Exception as exc:
                reuse_reason = f'stage1_reuse_unreadable: {exc}'
    if not reused_stage1:
        (report_ok, report_error, attempts, report_data, report_md) = _fetch_report_json_for_draft(env, date_str, report_script, ddir)
        if report_ok and isinstance(report_data, dict) and report_md.strip():
            report_json_path = os.path.join(ddir, f'daily-report-{date_str}.json')
            try:
                _write_text_atomic(report_json_path, json.dumps(report_data, ensure_ascii=False, indent=2, sort_keys=True) + '\n')
            except Exception as exc:
                report_ok = False; report_error = f'draft_report_json_write_failed: {exc}'; report_json_path = ''
        else:
            report_ok = False; report_json_path = ''
            if not report_error:
                report_error = 'report json missing or invalid'
    (existing_sidecar_deg, sidecar_reason) = _status_sidecar_degraded(date_str, archive_dir); (facts_deg, facts_reason) = _facts_degraded(date_str, archive_dir)
    reasons = ([report_error or 'report failed after bounded retries'] if not report_ok else []) + ([sidecar_reason] if existing_sidecar_deg else []) + ([facts_reason] if facts_deg else []); (degraded, degraded_reason) = (bool(reasons), '; '.join(reasons)); (ledger_data, ledger_err) = load_ledger_data(ledger_json, env)
    draft_sidecar = read_status_sidecar(date_str, archive_dir); ssot_baseline = draft_sidecar.get('ssotScanBaseline') if isinstance(draft_sidecar.get('ssotScanBaseline'), dict) else {}; ssot_scan = scan_ssot_disk(env)
    (brief_text, brief_bytes, warnings) = build_brief_draft(date_str, report_data, report_md, attempts, ledger_data, ledger_err, degraded, degraded_reason, env, reused_stage1=reused_stage1, ssot_scan=ssot_scan)
    full_text = build_full_draft(date_str, report_data, report_md, attempts, ledger_data, ledger_err, degraded, degraded_reason, env, archive_dir=archive_dir, report_json_path=report_json_path or os.path.join(archive_dir, f'daily-report-{date_str}.json'), reused_stage1=reused_stage1, ssot_scan=ssot_scan, ssot_baseline=ssot_baseline); pair_error = ''
    try:
        write_pair_atomic(full_path, full_text, brief_path, brief_text)
    except Exception as exc:
        pair_error = f'draft_pair_write_failed: {exc}'
    summary: dict[str, Any] = {'timestamp': now.strftime('%Y-%m-%d %H:%M:%S'), 'mode': 'draft', 'date': date_str, 'ok': not bool(pair_error), 'drafted': not bool(pair_error), 'stage1_status': 'degraded' if degraded else 'ok', 'degraded': degraded, 'reusedStage1': reused_stage1, 'reuseReason': '' if reused_stage1 else reuse_reason, 'reportStatus': 'ok' if report_ok else 'degraded', 'reportError': '' if report_ok else report_error, 'reportAttempts': attempts, 'reportCalls': 0 if reused_stage1 else len(attempts), 'reportTimeline': attempts, 'reportJsonPath': report_json_path if report_ok else '', 'factsPath': facts_path if reused_stage1 else '', 'draftDir': ddir, 'briefDraftPath': brief_path, 'fullDraftPath': full_path, 'briefBytes': brief_bytes, 'briefTargetBytes': BRIEF_TARGET_BYTES, 'briefMaxBytes': BRIEF_MAX_BYTES, 'archiveWrites': 0, 'sends': [], 'sendCount': 0, 'warnings': warnings, 'errors': [pair_error] if pair_error else [] if report_ok else [f'report_degraded: {report_error}']}
    _tel('draft_degraded' if degraded else 'draft_ok', 0 if not pair_error else 1); return summary

def _split_md_row(line: str) -> list[str]:
    s = line.strip(); return [c.strip() for c in (s[1:] if s.startswith('|') else s)[:-1 if s.endswith('|') else None].split('|')]

def _is_sep_row(cells: list[str]) -> bool:
    return bool(cells) and all((re.fullmatch(':?-{2,}:?', c.strip()) is not None for c in cells))

def extract_h2_headings(text: str) -> list[tuple[int, str]]:
    (out, in_fence) = ([], False)
    for (idx, line) in enumerate(text.splitlines()):
        if line.strip().startswith('```'):
            in_fence = not in_fence
        elif not in_fence and line.startswith('## '):
            out.append((idx, line[3:].strip()))
    return out

def section_lines(text: str, heading: str) -> list[str]:
    (lines, h2) = (text.splitlines(), extract_h2_headings(text))
    for (i, (idx, title)) in enumerate(h2):
        if title == heading[3:].strip():
            return lines[idx + 1:h2[i + 1][0]] if i + 1 < len(h2) else lines[idx + 1:]
    return []

def _parse_tables(lines: list[str], start_idx: int, end_idx: int) -> list[dict[str, Any]]:
    (tables, i) = ([], start_idx)
    while i < end_idx:
        if not lines[i].lstrip().startswith('|'):
            i += 1; continue
        (tbl_start, headers, rows) = (i, None, [])
        while i < end_idx and lines[i].lstrip().startswith('|'):
            cells = _split_md_row(lines[i])
            if _is_sep_row(cells):
                i += 1; continue
            if headers is None:
                headers = cells
            else:
                rows.append((i + 1, cells))
            i += 1
        tables.append({'start': tbl_start, 'header': headers or [], 'rows': rows})
    return tables

def _find_anchor_block(text: str) -> tuple[int, int] | None:
    lines = text.splitlines(); start = next((i for (i, ln) in enumerate(lines) if BIND_START in ln), None)
    if start is None:
        return None
    end = next((i for i in range(start + 1, len(lines)) if BIND_END in lines[i]), None); return (start + 1, end) if end is not None else None

def _parse_anchor_tables(text: str) -> tuple[list[dict[str, Any]], str | None]:
    block = _find_anchor_block(text); return ([], 'binding_anchor_missing') if block is None else (_parse_tables(text.splitlines(), block[0], block[1]), None)
ITEM_CRED_RE = re.compile('Item\\s*#(\\d+)', re.I); MSG_CRED_RE = re.compile('msg_([0-9a-fA-F]{4,})'); CLOSED_CRED_RE = re.compile('当场已闭环\\s*[（(]([^）)]*)[）)]'); B_SPEC_RE = re.compile('待\\s*Owner\\s*确认\\s*Spec\\s*[（(]([^）)]*)[）)]', re.I); ESCAPE_CRED_RE = re.compile('观测免立项\\s*[（(]([^）)]*)[）)]'); LAYER_TAGS = {'A类': 'A', 'B类': 'B', '逃生阀': 'E'}

def _valid_reason(reason: str) -> bool:
    r = re.sub('\\s+', ' ', str(reason or '')).strip(); return len(r) >= 2 and (not TODO_RE.search(r)) and (r.lower() not in {'todo', 'tbd', '无', '待补', '待补充', '待定'})

def _extract_layer(status_cell: str) -> tuple[str | None, str | None]:
    found = [(tag, code) for (tag, code) in LAYER_TAGS.items() if tag in status_cell]
    if not found:
        return (None, 'red_missing_layer')
    return (None, 'red_ambiguous_layer') if len({c for (_, c) in found}) > 1 else (found[0][1], None)

def _normalize_root(text: str) -> str:
    return re.sub('[0-9\\s\\W_]+', '', str(text or ''), flags=re.UNICODE)[:48]

def _credential_identity(cells: list[str], layer: str | None) -> str:
    status = cells[3] if len(cells) > 3 else ''
    if layer == 'A':
        if (m := ITEM_CRED_RE.search(status)): return f'item:{int(m.group(1))}'
        if (m := MSG_CRED_RE.search(status)): return 'msg:msg_' + m.group(1).lower()
        if (m := CLOSED_CRED_RE.search(status)) and _valid_reason(m.group(1)): return 'closed:' + (_normalize_root(m.group(1)) or m.group(1).strip())
    elif layer in ('B', 'E'):
        (rx, tag) = (B_SPEC_RE, 'spec') if layer == 'B' else (ESCAPE_CRED_RE, 'escape'); m = rx.search(status)
        if m and _valid_reason(m.group(1)): return f'{tag}:' + (_normalize_root(m.group(1)) or m.group(1).strip())
    root = cells[1] if len(cells) > 1 else ''; r = _normalize_root(root) or _normalize_root(cells[0] if cells else '')
    return ('root:' + r) if r else ''

def _analyze_red_row(cells: list[str], layer: str | None, status: str, env: dict[str, str] | None) -> tuple[list[str], dict[str, Any]]:
    errs: list[str] = []; info: dict[str, Any] = {'layer': layer, 'credential': '', 'stableId': ''}
    if layer == 'A':
        items = [int(m.group(1)) for m in ITEM_CRED_RE.finditer(status)]; msgs = ['msg_' + m.group(1).lower() for m in MSG_CRED_RE.finditer(status)]; closed = [m.group(1) for m in CLOSED_CRED_RE.finditer(status)]
        if not (items or msgs or closed):
            return (['red_missing_valid_credential:A类 requires Item #n / msg_<hex> / 当场已闭环(...)'], info)
        valid = False
        for (kind, vals, checker) in (('item', items, check_item_credential), ('msg', msgs, check_msg_credential)):
            for val in vals if not errs else []:
                (ok, detail) = checker(val, env)
                if ok:
                    valid = True
                    if not info['credential']:
                        info.update(credential=f'Item #{val}' if kind == 'item' else val, stableId=f'{kind}:{val}')
                else:
                    errs.append(f'invalid_credential:{detail}'); break
        for reason in closed if not errs else []:
            if _valid_reason(reason):
                valid = True
                if not info['credential']:
                    info['credential'] = f'当场已闭环({reason.strip()})'
            else:
                errs.append('invalid_credential:当场已闭环缺少有效说明'); break
        if not valid and (not errs):
            errs.append('red_missing_valid_credential:A类 cred unverified')
    elif layer in ('B', 'E'):
        (spec_re, label) = (B_SPEC_RE, '待Owner确认Spec') if layer == 'B' else (ESCAPE_CRED_RE, '观测免立项'); req = 'B类 requires 待Owner确认Spec(...)' if layer == 'B' else '逃生阀 requires 观测免立项(...)'; vals = [m.group(1) for m in spec_re.finditer(status)]
        if not vals:
            other = ITEM_CRED_RE.search(status) or MSG_CRED_RE.search(status) or CLOSED_CRED_RE.search(status) or (ESCAPE_CRED_RE if layer == 'B' else B_SPEC_RE).search(status); errs.append(f'red_credential_layer_mismatch:{req}' if other else f'red_missing_valid_credential:{req}')
        elif not any((_valid_reason(x) for x in vals)):
            errs.append(f'invalid_credential:{label}缺少有效说明')
        else:
            info['credential'] = f'{label}({vals[0].strip()})'
    if not info['stableId']: info['stableId'] = _credential_identity(cells, layer)
    return (errs, info)

def _read_utf8_bytes(path: str, label: str, errors: list[str]) -> tuple[str, bytes]:
    try:
        with open(path, 'rb') as fh:
            raw = fh.read()
        return (raw.decode('utf-8'), raw)
    except FileNotFoundError:
        errors.append(f'{label}_missing:{path}')
    except UnicodeDecodeError as exc:
        errors.append(f'{label}_invalid_utf8:{exc}')
    except Exception as exc:
        errors.append(f'{label}_unreadable:{exc}')
    return ('', b'')

def _g1_checks(brief_text: str, brief_bytes: int) -> list[str]:
    errors: list[str] = []
    if brief_text:
        (titles, expected) = ([t for (_, t) in extract_h2_headings(brief_text)], [h[3:].strip() for h in BRIEF_SECTIONS])
        if titles != expected:
            (missing, extra) = ([t for t in expected if t not in titles], [t for t in titles if t not in expected])
            if missing:
                errors.append('h2_missing:' + ','.join(missing))
            if extra:
                errors.append('h2_extra:' + ','.join(extra))
            if not missing and (not extra):
                errors.append('h2_order_mismatch')
        m = TODO_RE.search(brief_text)
        if m:
            errors.append(f'todo_residue:{_md_cell(m.group(0))}')
        if brief_bytes > BRIEF_MAX_BYTES:
            errors.append(f'brief_too_large:{brief_bytes}>{BRIEF_MAX_BYTES}')
    return errors

def gate_g1(brief_path: str, full_path: str) -> tuple[dict[str, Any], str, str]:
    errors: list[str] = []; (brief_text, brief_raw) = _read_utf8_bytes(brief_path, 'brief', errors); (full_text, _) = _read_utf8_bytes(full_path, 'full', errors); brief_bytes = len(brief_raw); errors += _g1_checks(brief_text, brief_bytes)
    return ({'gate': 'G1', 'ok': not errors, 'errors': errors, 'briefBytes': brief_bytes, 'briefMaxBytes': BRIEF_MAX_BYTES}, brief_text, full_text)

_G1_READ_ERROR_PREFIXES = ('brief_missing:', 'brief_unreadable:', 'brief_invalid_utf8:', 'full_missing:', 'full_unreadable:', 'full_invalid_utf8:')

def _g1_recheck_after_brief_edit(original_errors: list[str], brief_text: str) -> list[str]:
    kept = [e for e in original_errors if str(e).startswith(_G1_READ_ERROR_PREFIXES)]
    return kept + _g1_checks(brief_text, len(brief_text.encode('utf-8')))

def gate_g2(brief_text: str, date_str: str, ledger_data: dict[str, Any] | None, ledger_err: str | None) -> dict[str, Any]:
    errors: list[str] = []; expected_ids: list[int] = []; expected_stage: dict[int, str] = {}; expected_closed = 0
    if ledger_data is None:
        errors.append(ledger_err or 'ledger_unavailable')
    else:
        items = ledger_data.get('items') or []; errors += ledger_field_errors(items); (selected, sel_errs) = select_ledger_items_for_date(items, date_str); errors += sel_errs; expected_ids = [int(it['_iid']) for it in selected]; expected_stage = {int(it['_iid']): str(it.get('stage') or '') for it in selected}; expected_closed = sum((1 for st in expected_stage.values() if st in CLOSED_STAGES))
    sel_lines = section_lines(brief_text, BRIEF_SECTIONS[3]); sel_text = '\n'.join(sel_lines); closures = list(re.finditer('闭环率\\s*[:：]?\\s*(\\d+)\\s*/\\s*(\\d+)', sel_text))
    if not closures:
        errors.append('closure_summary_missing:section4 requires 闭环率：closed/N')
    for m in closures:
        if (int(m.group(1)), int(m.group(2))) != (expected_closed, len(expected_ids)):
            errors.append(f'closure_rate_mismatch:reported={m.group(1)}/{m.group(2)} expected={expected_closed}/{len(expected_ids)}')
    rows_by_id: dict[int, list[tuple[int, list[str]]]] = {}
    for tbl in _parse_tables(sel_lines, 0, len(sel_lines)):
        for (line_no, cells) in tbl['rows']:
            m = re.search('#(\\d+)', cells[0]) if cells else None
            if m:
                rows_by_id.setdefault(int(m.group(1)), []).append((line_no, cells))
    if not expected_ids:
        if not re.search('空集|N\\s*[:=]\\s*0|0\\s*项|无[^\\n]{0,12}(?:提交|动作|记录)', sel_text):
            errors.append('empty_set_contract_missing:section4 must state N=0 空集契约')
        errors += [f'unexpected_ledger_item:#{rid}' for rid in sorted(rows_by_id)]
    for rid in expected_ids:
        entries = rows_by_id.get(rid, [])
        if not entries:
            errors.append(f'missing_ledger_item:#{rid}'); continue
        if len(entries) > 1:
            errors.append(f'duplicate_ledger_item:#{rid}')
        for (line_no, cells) in entries:
            status = cells[2] if len(cells) >= 3 else cells[-1] if cells else ''; found = {tok for tok in STAGE_LABELS if re.search('(?<![A-Za-z0-9_])' + re.escape(tok) + '(?![A-Za-z0-9_])', status)}; found |= {tok for (tok, label) in STAGE_LABELS.items() if label in status or label.split('(')[0] in status}; exp = expected_stage.get(rid, '')
            if not found:
                errors.append(f'ledger_status_missing:#{rid}:line={line_no} expected={exp}')
            elif exp not in found:
                errors.append(f"ledger_status_mismatch:#{rid}:reported={','.join(sorted(found))} expected={exp}")
            elif len(found) > 1:
                errors.append(f"ledger_status_ambiguous:#{rid}:{','.join(sorted(found))}")
    errors += [f'unexpected_ledger_item:#{rid}' for rid in rows_by_id if rid not in expected_ids]; return {'gate': 'G2', 'ok': not errors, 'errors': errors, 'expectedCount': len(expected_ids), 'expectedIds': expected_ids, 'expectedClosed': expected_closed}

def gate_g3(brief_text: str, env: dict[str, str] | None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    errors: list[str] = []; red_rows: list[dict[str, Any]] = []; (tables, anchor_err) = _parse_anchor_tables(brief_text)
    if anchor_err:
        errors.append(anchor_err)
    elif not tables:
        errors.append('section6_table_missing')
    lines_all = brief_text.splitlines(); block = _find_anchor_block(brief_text); anchor_table_lines = {idx + 1 for idx in range(block[0], block[1]) if lines_all[idx].lstrip().startswith('|')} if block else set()
    for (idx, line) in enumerate(lines_all, 1):
        if RED in line and idx not in anchor_table_lines and (not (DEGRADED_MARK in line and (not line.lstrip().startswith('|')))):
            errors.append(f'red_outside_four_col_table:line={idx}')
    expected_headers = [re.sub('\\s+', ' ', h).strip() for h in SECTION6_HEADERS]
    for tbl in tables:
        headers = [re.sub('\\s+', ' ', c).strip() for c in tbl.get('header') or []]
        if headers != expected_headers:
            errors.append(f'section6_header_mismatch:got={headers}')
        for (line_no, cells) in tbl['rows']:
            if not cells or all((not c.strip() for c in cells)):
                continue
            if len(cells) != 4:
                errors.append(f'row_column_count:line={line_no}:{len(cells)}!=4'); continue
            for (ci, cell) in enumerate(cells):
                if not cell.strip():
                    errors.append(f'row_empty_cell:line={line_no}:col={ci + 1}')
                if TODO_RE.search(cell):
                    errors.append(f'row_todo_residue:line={line_no}:col={ci + 1}')
            if not any((RED in c for c in cells)):
                continue
            if not re.search('\\d', cells[0]):
                errors.append(f'red_missing_numeric_evidence:line={line_no}')
            (layer, layer_err) = _extract_layer(cells[3]); (rerrs, info) = ([layer_err], {}) if layer_err else _analyze_red_row(cells, layer, cells[3], env); errors += [f'{e}:line={line_no}' for e in rerrs]; red_rows.append({'line': line_no, 'cells': cells, 'layer': layer, 'credential': info.get('credential', ''), 'stableId': info.get('stableId', '')})
    return ({'gate': 'G3', 'ok': not errors, 'errors': errors, 'redCount': len(red_rows)}, red_rows)
PAIR_CANDIDATE_RE = re.compile('(?<![A-Za-z0-9_])A\\s*[（(].*?(?:→|->|vs\\.?|对比)\\s*B\\s*[（(:：]', re.I)

def _scan_ab_text(text: str, source: str, validate_fn) -> list[str]:
    errors: list[str] = []
    for (idx, line) in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        if line.lstrip().startswith('|'):
            for (ci, cell) in enumerate(_split_md_row(line)):
                cell = _strip_ab_next_step(cell)
                if PAIR_CANDIDATE_RE.search(cell):
                    codes = validate_fn(cell)
                    if codes:
                        errors.append(f"{source}:{idx}:col={ci + 1}:{','.join(codes)}")
        else:
            m = PAIR_CANDIDATE_RE.search(line)
            if m:
                codes = validate_fn(_strip_ab_next_step(line[m.start():]))
                if codes:
                    errors.append(f"{source}:{idx}:{','.join(codes)}")
    return errors

def _g4_view(text: str, skip_titles: set[str], *, ledger_table: bool=False) -> str:
    lines = text.splitlines(); out = list(lines); h2 = extract_h2_headings(text)
    for (i, (idx, title)) in enumerate(h2):
        end = h2[i + 1][0] if i + 1 < len(h2) else len(out)
        if title.startswith('原始事实包'):
            out[idx + 1:] = [''] * max(0, len(out) - idx - 1); break
        if title in skip_titles or title.endswith('今日改进清单（数据驱动）'):
            out[idx + 1:end] = [''] * max(0, end - idx - 1)
        elif ledger_table and title.startswith('完整静态台账'):
            for tbl in _parse_tables(lines, idx + 1, end):
                headers = [str(c).strip() for c in tbl.get('header') or []]; si = headers.index('stage') if 'stage' in headers else 2; ai = next((headers.index(x) for x in ('ab_metrics', 'ab') if x in headers), None)
                for (line_no, cells) in tbl['rows']:
                    st = cells[si].strip() if si < len(cells) else ''; out[line_no - 1] = '' if st not in ('ab', 'verified') else ('| ' + cells[ai] + ' |' if ai is not None and ai < len(cells) else out[line_no - 1])
    return '\n'.join(out)

def gate_g4(brief_text: str, full_text: str, ledger_data: dict[str, Any] | None, env: dict[str, str] | None, date_str: str | None=None) -> dict[str, Any]:
    (mod, mod_err) = load_ledger_module(env)
    if mod is None:
        return {'gate': 'G4', 'ok': False, 'errors': [mod_err or 'ledger_module_unavailable']}
    errors: list[str] = []; validate_fn = mod.validate_ab_metrics; by_id: dict[int, dict[str, Any]] = {}
    if ledger_data is not None:
        for it in ledger_data.get('items') or []:
            if not isinstance(it, dict):
                continue
            with contextlib.suppress(Exception):
                by_id.setdefault(int(it.get('id')), it)
            if str(it.get('stage') or '') in ('ab', 'verified'):
                codes = validate_fn(str(it.get('ab_metrics') or ''))
                if codes:
                    errors.append(f"ledger:#{it.get('id')}:{','.join(codes)}")
    raw_full = {'上游调用时间线', '原始 Top 摘要（report JSON）', '原始报告 JSON（全量）', '原始事实包（daily_topdown_report.mjs 输出）'}
    errors += _scan_ab_text(_g4_view(brief_text, set()), 'brief', validate_fn) + _scan_ab_text(_g4_view(full_text, raw_full, ledger_table=True), 'full', validate_fn)
    sel_lines = section_lines(brief_text, BRIEF_SECTIONS[3]); rows_by_id: dict[int, list[list[str]]] = {}
    for tbl in _parse_tables(sel_lines, 0, len(sel_lines)):
        for (_, cells) in tbl['rows']:
            m = re.search(r'#(\d+)', cells[0]) if cells else None
            if m:
                rows_by_id.setdefault(int(m.group(1)), []).append(cells)
    missing_s4: set[int] = set()
    for rid in sorted(rows_by_id):
        it = by_id.get(rid)
        if not it or str(it.get('stage') or '') not in ('ab', 'verified'):
            continue
        for cells in rows_by_id[rid]:
            cell = cells[3] if len(cells) >= 4 else ''
            if _brief_ab_row_error(cell, mod):
                missing_s4.add(rid); break
    if date_str and ledger_data is not None and isinstance(ledger_data.get('items'), list):
        (selected, _sel_errs) = select_ledger_items_for_date(ledger_data['items'], date_str)
        for it in selected:
            rid = int(it['_iid'])
            if str(it.get('stage') or '') in ('ab', 'verified') and rid not in rows_by_id:
                missing_s4.add(rid)
    errors += [f'brief_s4_ab_missing:#{rid}' for rid in sorted(missing_s4)]
    return {'gate': 'G4', 'ok': not errors, 'errors': errors}
SSOT_STEPS = ('扫描', '代码优先过筛', '反向减法字节', '清理动作')

def _extract_ssot_value(label: str, sel_lines: list[str]) -> tuple[bool, str]:
    candidates: list[str] = []
    for (i, raw) in enumerate(sel_lines):
        line = raw.strip()
        if label not in line:
            continue
        if line.startswith('|'):
            cells = _split_md_row(line)
            if _is_sep_row(cells) or (i + 1 < len(sel_lines) and sel_lines[i + 1].strip().startswith('|') and _is_sep_row(_split_md_row(sel_lines[i + 1]))):
                continue
            for (ci, cell) in enumerate(cells):
                if label in cell:
                    rest = cell.replace(label, '', 1).strip(' :：|-—*'); parts = ([rest] if rest else []) + ([cells[ci + 1]] if ci + 1 < len(cells) else []); candidates.append(cells[1].strip() if ci == 0 and len(cells) > 1 else ' '.join(parts).strip()); break
        else:
            after = line.split(label, 1)[1].strip(' :：|-—*')
            if after or line.startswith(label) or line.startswith('-' + label) or line.startswith('*' + label):
                candidates.append(after)
    nonempty = [c for c in candidates if c]
    if not candidates:
        return (False, f'ssot_step_missing:{label}')
    if not nonempty:
        return (False, f'ssot_step_empty:{label}')
    value = nonempty[0]
    if TODO_RE.search(value):
        return (False, f'ssot_step_todo:{label}')
    if not re.sub('[\\s\\-—*|]+', '', value):
        return (False, f'ssot_step_empty:{label}')
    if label == '反向减法字节':
        if not re.search('\\d', value):
            return (False, 'ssot_reverse_bytes_missing_number')
        if any((int(x) == 0 for x in re.findall('\\d+', value))):
            desc = re.sub('[0-9\\s\\W_]+', '', value, flags=re.UNICODE).replace('字节', '').replace('B', '')
            if len(desc) < 1:
                return (False, 'ssot_zero_subtraction_needs_explanation')
    return (True, value)

_SSOT_SCAN_COUNT_RE = r'(\d[\d,]*(?:\s*(?:→|->)\s*\d[\d,]*)?)'
_SSOT_SCAN_BYTES_RE = r'(\d[\d,]*(?:\s*(?:B|字节))?(?:\s*(?:→|->)\s*\d[\d,]*(?:\s*(?:B|字节))?)?)'
_SSOT_SCAN_FIELD_SPECS = (
    ('soul_memory', re.compile(r'SOUL\s*\+\s*MEMORY\s*[:：]?\s*' + _SSOT_SCAN_COUNT_RE + r'\s*文件\s*' + _SSOT_SCAN_BYTES_RE, re.I), ('soul_memory_files', 'soul_memory_bytes')),
    ('memory_root', re.compile(r'memory/\s*根目录\s*[:：]?\s*' + _SSOT_SCAN_COUNT_RE + r'\s*文件\s*' + _SSOT_SCAN_BYTES_RE, re.I), ('memory_root_files', 'memory_root_bytes')),
    ('shared_rules', re.compile(r'shared-rules/\s*[:：]?\s*' + _SSOT_SCAN_COUNT_RE + r'\s*文件\s*' + _SSOT_SCAN_BYTES_RE, re.I), ('shared_rules_files', 'shared_rules_bytes')),
)
_SSOT_SCAN_RED_RE = re.compile(r'超限项\s*[:：]?\s*' + _SSOT_SCAN_COUNT_RE + r'\s*项', re.I)
_SSOT_BYTE_KINDS = frozenset({'soul_size', 'memory_md_size', 'memory_total_bytes', 'memory_file_size', 'shared_rules_total_bytes', 'shared_rules_file_size'})
_SSOT_COUNT_KINDS = frozenset({'memory_file_count'})
_SSOT_ACTIVE_STATUSES = frozenset({'planned', 'working', 'waiting', 'needs_you'})

def _parse_ssot_int(raw: str) -> int | None:
    s = str(raw or '').strip()
    if not s:
        return None
    s = re.split(r'\s*(?:→|->)\s*', s)[-1].strip()
    m = re.search(r'\d[\d,]*', s)
    if not m:
        return None
    try:
        return int(m.group(0).replace(',', ''))
    except ValueError:
        return None

def _ssot_claimed_bytes(value: str) -> int:
    s = str(value or '')
    if re.search(r'(?:→|->)', s):
        s = re.split(r'\s*(?:→|->)\s*', s)[-1]
    m = re.search(r'(\d[\d,]*)\s*(KB|MB|B|字节)?', s, re.I)
    if not m:
        return 0
    n = int(m.group(1).replace(',', ''))
    unit = (m.group(2) or '').upper()
    return n * 1024 if unit == 'KB' else n * 1024 * 1024 if unit == 'MB' else n

def _ssot_red_map(red_items: Any) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if isinstance(red_items, dict):
        for (k, v) in red_items.items():
            if isinstance(v, dict):
                out[str(k)] = v
    elif isinstance(red_items, list):
        for v in red_items:
            if isinstance(v, dict) and v.get('key') is not None:
                out[str(v['key'])] = v
    return out

def _ssot_item_status(num: int, env: dict[str, str] | None) -> str:
    db = _resolve_cfg_path('items_db', env)
    try:
        rows = _sqlite_rows_readonly(db, 'SELECT number, status FROM items WHERE number=? LIMIT 1', (int(num),))
    except Exception:
        return 'db_unavailable'
    if not rows:
        return 'not_found'
    return str(rows[0][1] or '').strip().lower() or 'unknown'

def _ssot_scope_aliases(live_scan: dict[str, Any]) -> dict[str, list[str]]:
    aliases: dict[str, list[str]] = {'shared-rules': ['shared-rules', '共享规范']}
    for b in live_scan.get('bots') or []:
        scope = str(b.get('dir') or '')
        if not scope:
            continue
        names = [scope]
        name = str(b.get('name') or '').strip()
        if name and name != scope:
            names.append(name)
        aliases[scope] = names
    return aliases

def _ssot_alias_hit(alias: str, text: str) -> bool:
    if re.fullmatch(r'[A-Za-z0-9_-]+', alias):
        return re.search(r'(?<![A-Za-z0-9_-])' + re.escape(alias) + r'(?![A-Za-z0-9_-])', text) is not None
    return alias in text

def gate_g5(brief_text: str, *, date_str: str | None=None, env: dict[str, str] | None=None, archive_dir: str=ARCHIVE_DIR) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    values: dict[str, str] = {}
    sel_lines = section_lines(brief_text, BRIEF_SECTIONS[4])
    for label in SSOT_STEPS:
        (ok, value) = _extract_ssot_value(label, sel_lines)
        if ok:
            values[label] = value
        else:
            errors.append(value)
    live_scan = scan_ssot_disk(env)
    totals = live_scan.get('totals') or {}
    claimed_bytes = _ssot_claimed_bytes(values.get('反向减法字节', ''))
    baseline: dict[str, Any] = {}
    if date_str:
        sidecar = read_status_sidecar(date_str, archive_dir)
        if isinstance(sidecar.get('ssotScanBaseline'), dict):
            baseline = sidecar['ssotScanBaseline']
    actual_gross_deleted: int | None = None
    if '扫描' in values:
        scan_cell = values['扫描']
        parsed: dict[str, int] = {}
        for (base, rx, (k_files, k_bytes)) in _SSOT_SCAN_FIELD_SPECS:
            m = rx.search(scan_cell)
            if not m:
                errors.append(f'ssot_scan_field_missing:{base}')
                continue
            v_files = _parse_ssot_int(m.group(1))
            v_bytes = _parse_ssot_int(m.group(2))
            if v_files is None:
                errors.append(f'ssot_scan_field_missing:{base}_files')
            else:
                parsed[k_files] = v_files
            if v_bytes is None:
                errors.append(f'ssot_scan_field_missing:{base}_bytes')
            else:
                parsed[k_bytes] = v_bytes
        m_red = _SSOT_SCAN_RED_RE.search(scan_cell)
        v_red = _parse_ssot_int(m_red.group(1)) if m_red else None
        if v_red is None:
            errors.append('ssot_scan_field_missing:red_count')
        else:
            parsed['red_count'] = v_red
        actual_map = {'soul_memory_files': totals.get('soulMemoryFiles', 0), 'soul_memory_bytes': totals.get('soulMemoryBytes', 0), 'memory_root_files': totals.get('memoryRootFiles', 0), 'memory_root_bytes': totals.get('memoryRootBytes', 0), 'shared_rules_files': totals.get('sharedRulesFiles', 0), 'shared_rules_bytes': totals.get('sharedRulesBytes', 0), 'red_count': totals.get('redCount', 0)}
        for (field, reported) in parsed.items():
            actual = int(actual_map.get(field, 0) or 0)
            if reported != actual:
                errors.append(f'ssot_disk_mismatch:{field}:reported={reported}:actual={actual}')
    base_files = baseline.get('fileBytesMap') if isinstance(baseline, dict) else None
    if isinstance(base_files, dict):
        live_files = totals.get('fileBytesMap') or {}
        gross = 0
        for (path, base_sz) in base_files.items():
            try:
                bsz = int(base_sz)
            except Exception:
                continue
            try:
                lsz = int(live_files.get(path, 0))
            except Exception:
                lsz = 0
            gross += max(0, bsz - lsz)
        actual_gross_deleted = gross
        if claimed_bytes > 0 and gross == 0:
            errors.append(f'ssot_fake_subtraction:claimed={claimed_bytes}:actual_deleted=0')
    cleanup_val = values.get('清理动作', '')
    cleanup_has_clean = bool(cleanup_val) and (not TODO_RE.search(cleanup_val)) and re.search('归档|清理', cleanup_val) is not None
    base_reds = _ssot_red_map(baseline.get('redItems')) if isinstance(baseline, dict) else {}
    unresolved: list[dict[str, Any]] = []
    for red in live_scan.get('redItems') or []:
        key = str(red.get('key'))
        kind = str(red.get('kind') or '')
        cur_actual = int(red.get('actual') or 0)
        cleared = False
        if kind != 'empty_stub' and key in base_reds:
            try:
                base_actual = int(base_reds[key].get('actual'))
            except Exception:
                base_actual = None
            if base_actual is not None and cur_actual < base_actual:
                decline = base_actual - cur_actual
                if kind in _SSOT_COUNT_KINDS:
                    significant = decline >= 2
                elif kind in _SSOT_BYTE_KINDS:
                    significant = decline >= max(2048, int(base_actual * 0.15))
                else:
                    significant = False
                if significant and (claimed_bytes > 0 or (actual_gross_deleted or 0) > 0 or cleanup_has_clean):
                    cleared = True
        if not cleared:
            unresolved.append(red)
    if unresolved:
        aliases = _ssot_scope_aliases(live_scan)
        sec5_text = '\n'.join(sel_lines)
        bound_nums: dict[str, list[int]] = {}
        for sent in re.split(r'[。；;\n|]', sec5_text):
            segs = [c.strip() for c in re.split(r'[，,]', sent) if c.strip()]
            if not segs:
                continue
            sent_hits = {s for (s, al) in aliases.items() if any(_ssot_alias_hit(a, sent) for a in al)}
            if len(sent_hits) == 1:
                bound_nums.setdefault(next(iter(sent_hits)), []).extend(int(m.group(1)) for m in ITEM_CRED_RE.finditer(sent))
                continue
            recent: list[str] = []
            for seg in segs:
                hits = [s for (s, al) in aliases.items() if any(_ssot_alias_hit(a, seg) for a in al)]
                nums = sorted({int(m.group(1)) for m in ITEM_CRED_RE.finditer(seg)})
                if len(set(hits)) == 1:
                    if nums:
                        bound_nums.setdefault(hits[0], []).extend(nums)
                        recent = []
                    else:
                        recent.append(hits[0])
                elif hits:
                    recent = [] if nums else recent + hits
                elif nums:
                    uniq = set(recent)
                    if len(uniq) == 1:
                        bound_nums.setdefault(next(iter(uniq)), []).extend(nums)
                    recent = []
        by_scope: dict[str, list[dict[str, Any]]] = {}
        for red in unresolved:
            by_scope.setdefault(str(red.get('scope') or ''), []).append(red)
        status_cache: dict[int, str] = {}
        for (scope, scope_reds) in sorted(by_scope.items()):
            nums = sorted(set(bound_nums.get(scope, [])))
            if not nums:
                for red in scope_reds:
                    errors.append(f"ssot_red_unbound:{scope}:{red.get('key')}")
                continue
            for num in nums:
                if num not in status_cache:
                    status_cache[num] = _ssot_item_status(num, env)
                status = status_cache[num]
                if status not in _SSOT_ACTIVE_STATUSES:
                    errors.append(f'ssot_bound_item_inactive:#{num}:{status}')
    prev_source = ''
    if date_str:
        try:
            prev_date = (dt.date.fromisoformat(date_str) - dt.timedelta(days=1)).isoformat()
        except ValueError:
            prev_date = ''
        prev_reds: dict[str, dict[str, Any]] = {}
        if prev_date:
            prev_side = read_status_sidecar(prev_date, archive_dir)
            snap = prev_side.get('ssotPublishSnapshot')
            pbase = prev_side.get('ssotScanBaseline')
            if isinstance(snap, dict) and 'redItems' in snap:
                prev_reds = _ssot_red_map(snap.get('redItems'))
                prev_source = 'ssotPublishSnapshot'
            elif isinstance(pbase, dict) and 'redItems' in pbase:
                prev_reds = _ssot_red_map(pbase.get('redItems'))
                prev_source = 'ssotScanBaseline'
            else:
                warnings.append('ssot_prev_snapshot_missing')
        else:
            warnings.append('ssot_prev_snapshot_missing')
        for red in live_scan.get('redItems') or []:
            key = str(red.get('key'))
            if key not in prev_reds:
                continue
            try:
                prev_actual = int(prev_reds[key].get('actual'))
                cur_actual = int(red.get('actual') or 0)
            except Exception:
                continue
            if cur_actual >= prev_actual:
                errors.append(f'ssot_consecutive_2d_stalled:{key}:{prev_actual}->{cur_actual}')
    errors = list(dict.fromkeys(errors))
    warnings = list(dict.fromkeys(warnings))
    return {'gate': 'G5', 'ok': not errors, 'errors': errors, 'warnings': warnings, 'steps': values, 'liveScan': live_scan, 'claimedBytes': claimed_bytes, 'actualGrossDeleted': actual_gross_deleted, 'prevSnapshotSource': prev_source}

def _extract_delivery_markers(text: str) -> dict[str, str]:
    return {m.group(1): m.group(2) for m in DELIVERY_MARKER_RE.finditer(text or '')}

def _row_red_ids(cells: list[str]) -> set[str]:
    layer = _extract_layer(cells[3])[0] if len(cells) >= 4 else None
    if layer is not None:
        sid = _credential_identity(cells, layer); return {sid} if sid else set()
    row_text = ' | '.join(cells); ids = {f'item:{int(m.group(1))}' for m in ITEM_CRED_RE.finditer(row_text)} | {f'msg:msg_{m.group(1).lower()}' for m in MSG_CRED_RE.finditer(row_text)}
    if not ids and len(cells) > 1 and (root := 'root:' + _normalize_root(cells[1])) != 'root:': ids.add(root)
    return ids

def _extract_prev_red_ids(text: str) -> set[str]:
    ids: set[str] = set(); (tables, _) = _parse_anchor_tables(text)
    if tables:
        for tbl in tables:
            for (_, cells) in tbl['rows']:
                if any((RED in c for c in cells)): ids |= _row_red_ids(cells)
        return ids
    for line in text.splitlines():
        if RED not in line: continue
        if line.lstrip().startswith('|'): ids |= _row_red_ids(_split_md_row(line))
        else: ids |= {f'item:{int(m.group(1))}' for m in ITEM_CRED_RE.finditer(line)} | {f'msg:msg_{m.group(1).lower()}' for m in MSG_CRED_RE.finditer(line)}
    return ids

def _detect_degraded(date_str: str, brief_text: str, full_text: str, archive_dir: str) -> list[str]:
    reasons = []; pat = 'stage1_status\\s*[:=]\\s*degraded|stage1_status[^\\n]{0,16}degraded'
    if re.search(pat, brief_text, re.I):
        reasons.append('brief_marker')
    if re.search(pat, full_text, re.I):
        reasons.append('full_marker')
    for fn in (_status_sidecar_degraded, _facts_degraded):
        (deg, why) = fn(date_str, archive_dir)
        if deg:
            reasons.append(why)
    return reasons

def _insert_top_line_after_h1(text: str, line: str) -> str:
    lines = text.splitlines()
    for (i, ln) in enumerate(lines):
        if ln.startswith('# '):
            lines.insert(i + 1, line); return '\n'.join(lines) + '\n'
    return line + '\n' + text

def _apply_g6_marks(brief_text: str, full_text: str, red_rows: list[dict[str, Any]], repeated_ids: set[str], degraded_reasons: list[str]) -> tuple[str, str]:
    degraded = bool(degraded_reasons); lines = brief_text.splitlines()
    for rr in red_rows:
        idx = int(rr['line']) - 1
        if rr.get('stableId') in repeated_ids and 0 <= idx < len(lines) and lines[idx].lstrip().startswith('|'):
            cells = _split_md_row(lines[idx])
            if cells and REPEAT_MARK not in cells[-1]:
                cells[-1] = cells[-1].strip() + f'；{REPEAT_MARK}'; lines[idx] = '| ' + ' | '.join(cells) + ' |'
    brief_out = '\n'.join(lines) + ('\n' if brief_text.endswith('\n') else ''); suffix = f"{REPEAT_MARK}（复用唯一台账/历史报告稳定标识：{', '.join(sorted(repeated_ids))}）" if repeated_ids else f'{REPEAT_MARK}（首日即 degraded 自动进入升级分支）' if degraded else ''; banner = '；'.join((x for x in [f"🔴 {DEGRADED_MARK}（Stage1 上游重试耗尽：{'; '.join(degraded_reasons)[:160]}）" if degraded else '', suffix] if x))

    def mark(text: str) -> str:
        if not banner:
            return text
        blines = text.splitlines()
        if degraded:
            for (i, ln) in enumerate(blines):
                if DEGRADED_MARK in ln and (not ln.lstrip().startswith('|')):
                    if suffix and REPEAT_MARK not in ln:
                        blines[i] = ln.rstrip() + '；' + suffix
                    return '\n'.join(blines) + '\n'
        return _insert_top_line_after_h1(text, '> ' + banner)
    return (mark(brief_out), mark(full_text))

def _resolve_publish_paths(args_brief: str | None, args_full: str | None, publish_arg: str | None, date_str: str, draft_dir: str) -> tuple[str, str]:

    def derive(path: str, full_side: bool) -> str:
        (d, b) = os.path.split(path)
        if full_side:
            if 'brief-draft' in b:
                return os.path.join(d, b.replace('brief-draft', 'full-draft'))
            if 'brief' in b:
                return os.path.join(d, b.replace('brief', 'full'))
            m = re.match('^(daily-review-\\d{4}-\\d{2}-\\d{2})\\.md$', b); return os.path.join(d, f'{m.group(1)}-full.md' if m else f'daily-review-full-draft-{date_str}.md')
        if 'full-draft' in b:
            return os.path.join(d, b.replace('full-draft', 'brief-draft'))
        if 'full' in b:
            return os.path.join(d, b.replace('full', 'brief'))
        m = re.match('^(daily-review-\\d{4}-\\d{2}-\\d{2})-full\\.md$', b); return os.path.join(d, f'{m.group(1)}.md' if m else f'daily-review-brief-draft-{date_str}.md')
    if args_brief and args_full:
        return (args_brief, args_full)
    if args_brief:
        return (args_brief, derive(args_brief, True))
    if args_full:
        return (derive(args_full, False), args_full)
    if publish_arg:
        path = os.path.abspath(os.path.expanduser(publish_arg)); m = re.search('(\\d{4}-\\d{2}-\\d{2})', os.path.basename(path))
        if m and m.group(1) != date_str:
            raise ValueError(f'draft_date_mismatch: draft={m.group(1)} target={date_str}; pass --date {m.group(1)}')
        return (derive(path, False), path) if 'full' in os.path.basename(path) else (path, derive(path, True))
    return (os.path.join(draft_dir, f'daily-review-brief-draft-{date_str}.md'), os.path.join(draft_dir, f'daily-review-full-draft-{date_str}.md'))

def execute_publish(*, brief_path: str | None=None, full_path: str | None=None, date_str: str | None=None, env: dict[str, str] | None=None, dry_run: bool=False, now_cst: dt.datetime | None=None, archive_dir: str=ARCHIVE_DIR, ledger_json: str | None=None) -> dict[str, Any]:
    env = env if env is not None else build_cron_env(strip_session_id=True); now = now_cst or dt.datetime.now(tz=CST); now = now.replace(tzinfo=CST) if now.tzinfo is None else now.astimezone(CST); timestamp = now.strftime('%Y-%m-%d %H:%M:%S')

    def err_summary(status: str, code: int, errors: list[str], date: str='') -> dict[str, Any]:
        return {'timestamp': timestamp, 'mode': 'publish', 'date': date, 'ok': False, 'exitCode': code, 'status': status, 'errors': errors, 'sends': [], 'sendCount': 0, 'published': False, 'gates': []}
    try:
        date_str = resolve_target_date(date_str, now)
    except ValueError as exc:
        return err_summary('invalid_date', 2, [str(exc)], date_str or '')
    if brief_path is None or full_path is None:
        try:
            (brief_path, full_path) = _resolve_publish_paths(brief_path, full_path, None if brief_path or full_path else '', date_str, DRAFT_DIR)
        except ValueError as exc:
            return err_summary('invalid_path', 2, [str(exc)], date_str)
    (brief_path, full_path) = (os.path.abspath(brief_path), os.path.abspath(full_path)); (ledger_data, ledger_err) = load_ledger_data(ledger_json, env); gates: list[dict[str, Any]] = []; (g1, brief_text, full_text) = gate_g1(brief_path, full_path); (aug_brief, b_added) = _ensure_b_class_summary(brief_text) if brief_text else (brief_text, False)
    if b_added:
        brief_text = aug_brief; g1_errs = _g1_recheck_after_brief_edit(g1.get('errors') or [], brief_text); g1 = {'gate': 'G1', 'ok': not g1_errs, 'errors': g1_errs, 'briefBytes': len(brief_text.encode('utf-8')), 'briefMaxBytes': BRIEF_MAX_BYTES}
    gates += [g1, gate_g2(brief_text, date_str, ledger_data, ledger_err)]; (g3, red_rows) = gate_g3(brief_text, env)
    g5 = gate_g5(brief_text, date_str=date_str, env=env, archive_dir=archive_dir); g5_live_scan = g5.get('liveScan') if isinstance(g5.get('liveScan'), dict) else {}; g5_warnings = list(g5.get('warnings') or []); g5_public = {k: v for (k, v) in g5.items() if k != 'liveScan'}
    gates += [g3, gate_g4(brief_text, full_text, ledger_data, env, date_str=date_str), g5_public]; degraded_reasons = _detect_degraded(date_str, brief_text, full_text, archive_dir); prev_date = (dt.date.fromisoformat(date_str) - dt.timedelta(days=1)).isoformat(); prev_path = os.path.join(archive_dir, f'daily-review-{prev_date}.md'); prev_ids: set[str] = set(); g6_warnings: list[str] = []
    try:
        if os.path.isfile(prev_path):
            with open(prev_path, 'r', encoding='utf-8', errors='replace') as fh:
                prev_ids = _extract_prev_red_ids(fh.read())
        else:
            g6_warnings.append(f'prev_archive_missing:{prev_path}')
    except Exception as exc:
        g6_warnings.append(f'prev_archive_unreadable:{exc}')
    repeated_ids = {rr.get('stableId') for rr in red_rows if rr.get('stableId') in prev_ids}; (degraded, escalation_required) = (bool(degraded_reasons), bool(repeated_ids or degraded_reasons)); (brief_out, full_out) = _apply_g6_marks(brief_text, full_text, red_rows, repeated_ids, degraded_reasons)
    g6_errors = [f"brief_over_limit_after_marking:{len(brief_out.encode('utf-8'))}>{BRIEF_MAX_BYTES}"] if len(brief_out.encode('utf-8')) > BRIEF_MAX_BYTES else []; gates.append({'gate': 'G6', 'ok': not g6_errors, 'errors': g6_errors, 'degraded': degraded, 'degradedReasons': degraded_reasons, 'repeatedRedIds': sorted(repeated_ids), 'escalationRequired': escalation_required, 'warnings': g6_warnings})
    failed = [g for g in gates if not g.get('ok')]
    summary: dict[str, Any] = {'timestamp': timestamp, 'mode': 'publish', 'date': date_str, 'dryRun': bool(dry_run), 'briefPath': brief_path, 'fullPath': full_path, 'gates': gates, 'stage1_status': 'degraded' if degraded else 'ok', 'degraded': degraded, 'repeatedRedIds': sorted(repeated_ids), 'escalationRequired': escalation_required, 'sends': [], 'sendCount': 0, 'published': False, 'ok': False, 'warnings': g5_warnings + g6_warnings, 'errors': []}
    if failed:
        summary.update(ok=False, status='gate_failed', failedGates=[g['gate'] for g in failed], errors=[f"{g['gate']}: {e}" for g in failed for e in g.get('errors') or []], exitCode=1); _tel('publish_gate_failed', 1); return summary
    if dry_run:
        summary.update(ok=True, status='dry_run_pass', exitCode=0, wouldArchiveBrief=os.path.join(archive_dir, f'daily-review-{date_str}.md'), wouldArchiveFull=os.path.join(archive_dir, f'daily-review-{date_str}-full.md')); _tel('publish_dry_run', 0); return summary
    os.makedirs(archive_dir, exist_ok=True); (arch_brief, arch_full) = (os.path.join(archive_dir, f'daily-review-{date_str}.md'), os.path.join(archive_dir, f'daily-review-{date_str}-full.md')); existing_markers: dict[str, str] = {}
    for p in (arch_brief, arch_full):
        try:
            with open(p, 'r', encoding='utf-8', errors='replace') as fh:
                existing_markers.update(_extract_delivery_markers(fh.read()))
        except OSError:
            pass
    archive_json_path = os.path.join(archive_dir, f'daily-report-{date_str}.json'); explicit_pointer = _extract_report_json_pointer(full_text, date_str); json_source = ''
    if explicit_pointer:
        pointer_path = os.path.abspath(os.path.expanduser(explicit_pointer))
        if os.path.basename(pointer_path) == f'daily-report-{date_str}.json' and os.path.isfile(pointer_path) and _is_json_dict(pointer_path):
            json_source = pointer_path
        else:
            summary['warnings'].append(f'report_json_source_missing:{explicit_pointer}')
    else:
        legacy_sources = [archive_json_path, os.path.join(os.path.dirname(full_path), f'daily-report-{date_str}.json'), os.path.join(os.path.dirname(brief_path), f'daily-report-{date_str}.json'), os.path.join(DRAFT_DIR, f'daily-report-{date_str}.json')]
        for cand in legacy_sources:
            if os.path.isfile(cand) and _is_json_dict(cand):
                json_source = cand; break
    if json_source:
        full_out = _normalize_report_json_pointer(full_out, date_str, archive_json_path)
        if os.path.abspath(json_source) != os.path.abspath(archive_json_path):
            try:
                with open(json_source, 'r', encoding='utf-8') as fh:
                    json_text = fh.read()
                _write_text_atomic(archive_json_path, json_text if json_text.endswith('\n') else json_text + '\n')
            except Exception as exc:
                summary.update(ok=False, status='archive_write_failed', errors=[f'report_json_archive_write_failed: {exc}'], exitCode=1); _tel('publish_archive_failed', 1); return summary
        summary['reportJsonPath'] = archive_json_path
    else:
        summary['reportJsonPath'] = ''
        if not explicit_pointer:
            summary['warnings'].append(f'report_json_archive_missing:{archive_json_path}')
    carried = ''.join((f'\n<!-- stage1-delivery {k} {v} -->' for (k, v) in sorted(existing_markers.items())))
    if carried and 'stage1-delivery' not in full_out:
        full_out = full_out.rstrip('\n') + '\n' + carried.strip('\n') + '\n'
    try:
        write_pair_atomic(arch_brief, brief_out, arch_full, full_out)
    except Exception as exc:
        summary.update(ok=False, status='archive_write_failed', errors=[f'archive_pair_write_failed: {exc}'], exitCode=1); _tel('publish_archive_failed', 1); return summary
    summary.update(published=True, archiveBriefPath=arch_brief, archiveFullPath=arch_full)
    ssot_snapshot = {'date': date_str, 'scannedAt': timestamp, 'totals': g5_live_scan.get('totals') or {}, 'redItems': {str(r.get('key')): {'actual': r.get('actual'), 'limit': r.get('limit'), 'scope': r.get('scope')} for r in g5_live_scan.get('redItems') or []}}
    try:
        write_status_sidecar(date_str, {'ssotPublishSnapshot': ssot_snapshot}, archive_dir)
    except Exception as exc:
        summary.update(ok=False, status='snapshot_write_failed', exitCode=1); summary['errors'].append(f'ssot_snapshot_write_failed: {exc}'); _tel('publish_snapshot_failed', 1); return summary
    (orca_bin, delivery_error, markers_written, full_archive_text) = (get_orca_bin(env), False, dict(existing_markers), full_out)

    def persist_marker(kind: str, message_id: str) -> None:
        nonlocal full_archive_text
        if kind in markers_written and markers_written[kind] or not message_id:
            return
        markers_written[kind] = message_id; full_archive_text = full_archive_text.rstrip('\n') + f'\n<!-- stage1-delivery {kind} {message_id} -->\n'; _write_text_atomic(arch_full, full_archive_text)

    def deliver(kind: str, to: str, subject: str, body: str, new_chat: bool=False) -> None:
        nonlocal delivery_error
        if existing_markers.get(kind):
            summary['sends'].append({'kind': kind, 'to': to, 'ok': True, 'deduped': True, 'newChat': bool(new_chat), 'messageId': existing_markers[kind], 'detail': f'deduped marker messageId={existing_markers[kind]}'}); return
        meta: dict[str, Any] = {}; (ok, detail) = send_handoff(orca_bin, to, subject, body, new_chat=new_chat, env=env, meta=meta); summary['sends'].append({'kind': kind, 'to': to, 'ok': ok, 'deduped': False, 'newChat': bool(new_chat), 'detail': detail, 'messageId': meta.get('messageId', ''), 'attempts': meta.get('attempts', [])})
        if ok:
            summary['sendCount'] += 1
            try:
                persist_marker(kind, meta.get('messageId', ''))
            except Exception as exc:
                delivery_error = True; summary['errors'].append(f'{kind}_marker_write_failed: {exc}')
        else:
            delivery_error = True; summary['errors'].append(f'{kind}_send_failed: {detail}')
    brief_tail = f"\n\n---\n> 完整证据归档：`{arch_full}`\n> [系统投递：本场每日复盘主报已由后台独立出稿并过六门禁；接收子对话首轮仅输出 NO_REPLY 静默呈现。Owner 后续追问、讨论或拍板 B 类方案时全工具正常响应。]"
    deliver('home', f'bot:{UTILITY_BOT}', f'{date_str} 每日复盘晨报', brief_out.rstrip() + brief_tail, new_chat=True)
    if escalation_required:
        deliver('escalation', 'bot:Planner', f'{date_str} 每日复盘红灯升级（联合复核根因）', f"{date_str} 每日复盘触发升级（{REPEAT_MARK}）：degraded={degraded} ({'; '.join(degraded_reasons) or 'none'})；repeated={', '.join(sorted(repeated_ids)) or 'none'}；主报：{arch_brief}；完整证据：{arch_full}。请联合复核根因并确认 A/B 类整改（不建第二本台账，复用唯一改进台账/历史报告）。")
    if delivery_error:
        summary.update(ok=False, status='send_failed', exitCode=2); _tel('publish_send_failed', 2)
    else:
        summary.update(ok=True, status='published', exitCode=0); _tel('publish_ok', 0)
    return summary

def execute_stage1(*, live: bool, env: dict[str, str], date_str: str | None=None, now_cst: dt.datetime | None=None, archive_dir: str=ARCHIVE_DIR, relay_health_path: str=RELAY_HEALTH_PATH, report_script: str=REPORT_SCRIPT) -> dict[str, Any]:
    now = now_cst or dt.datetime.now(tz=CST); now = now.replace(tzinfo=CST) if now.tzinfo is None else now.astimezone(CST); (date_str, timestamp) = (resolve_target_date(date_str, now), now.strftime('%Y-%m-%d %H:%M:%S')); facts_path = os.path.join(archive_dir, f'daily-facts-{date_str}.md'); report_json_path = os.path.join(archive_dir, f'daily-report-{date_str}.json'); relay = collect_relay_health(relay_health_path, now_ts=now.timestamp())
    summary: dict[str, Any] = {'timestamp': timestamp, 'mode': 'live' if live else 'dry-run', 'date': date_str, 'ok': True, 'stage1_status': 'skipped_dry_run' if not live else 'ok', 'sendCount': 0, 'factsPath': facts_path, 'reportJsonPath': '', 'reportStatus': 'skipped_dry_run' if not live else 'pending', 'reportAttempts': [], 'reportCalls': 0, 'reportTimeline': [], 'relay': relay, 'sends': [], 'warnings': [], 'errors': []}
    if relay.get('status') not in ('ok', 'disabled'):
        summary['warnings'].append(f"relay_health_{relay.get('status')}: {relay.get('detail')}")
    if not live:
        summary['plannedRecipients'] = [{'from': BACKGROUND_SENDER, 'to': f'bot:{bot}', 'type': 'handoff', 'chat': 'new', 'subject': f'{date_str} 每日复盘事实征集 [Stage1]', 'replyPath': reply_path_for(date_str, bot)} for bot in TARGET_BOTS]; return summary
    os.makedirs(archive_dir, exist_ok=True); ssot_scan = scan_ssot_disk(env); (report_ok, report_error, attempts, report_json_written) = (False, '', [], False)
    if not os.path.isfile(report_script):
        report_error = f'script not found: {report_script}'
    else:

        def check(rc: int, out: str, err: str) -> tuple[bool, str]:
            if rc != 0:
                return (False, f'rc={rc}: {(err or out).strip()[:300]}')
            if not os.path.isfile(facts_path) or os.path.getsize(facts_path) <= 0:
                return (False, 'output missing or empty')
            parsed_ok = False
            if out and out.strip().startswith('{'):
                with contextlib.suppress(Exception):
                    parsed_ok = isinstance(json.loads(out), dict)
            return (True, '') if parsed_ok else (False, 'report stdout missing valid JSON object')
        (report_ok, report_error, attempts, last_out) = run_report_with_retries([NODE_BIN, report_script, '--date', date_str, '--out', facts_path, '--json'], env=env, check=check); summary.update(reportAttempts=attempts, reportCalls=len(attempts), reportTimeline=attempts)
        if report_ok:
            parsed_report = None
            with contextlib.suppress(Exception):
                if last_out and last_out.strip().startswith('{'):
                    maybe = json.loads(last_out); parsed_report = maybe if isinstance(maybe, dict) else None
            if parsed_report is None:
                report_ok = False; report_error = 'report stdout missing valid JSON object'
            else:
                try:
                    _write_text_atomic(report_json_path, last_out.strip() + '\n'); report_json_written = True
                except Exception as exc:
                    report_ok = False; report_error = f'report_json_write_failed: {exc}'
    if report_json_written:
        summary['reportJsonPath'] = report_json_path
    if not report_ok:
        summary.update(ok=False, reportStatus='degraded', stage1_status='degraded'); summary['errors'].append(f'report_failed: {report_error}'); timeline = f'## 上游调用时间线\n\n{json.dumps(attempts, ensure_ascii=False, indent=2)}\n' if attempts else ''
        try:
            _write_text_atomic(facts_path, f'# {date_str} 每日复盘事实包（{DEGRADED_MARK}）\n\n{_degraded_banner(report_error)}\n\n{timeline}' + format_relay_appendix(relay, timestamp) + format_ssot_appendix(ssot_scan, timestamp))
        except Exception as exc:
            summary['errors'].append(f'degraded_facts_write_failed: {exc}')
    else:
        summary.update(reportStatus='ok', stage1_status='ok')
        try:
            append_text(facts_path, format_relay_appendix(relay, timestamp) + format_ssot_appendix(ssot_scan, timestamp))
        except Exception as exc:
            summary.update(ok=False); summary['errors'].append(f'appendix_write_failed: {exc}')
    ssot_baseline_payload = {'scannedAt': timestamp, 'totals': ssot_scan['totals'], 'redItems': ssot_scan['redItems'], 'fileBytesMap': ssot_scan['totals']['fileBytesMap']}
    write_status_sidecar(date_str, {'date': date_str, 'timestamp': timestamp, 'stage1_status': 'ok' if report_ok else 'degraded', 'reportStatus': 'ok' if report_ok else 'degraded', 'reportAttempts': attempts, 'reportCalls': len(attempts), 'error': '' if report_ok else report_error, 'factsPath': facts_path, 'reportJsonPath': report_json_path if report_json_written else '', 'ssotScanBaseline': ssot_baseline_payload}, archive_dir)
    (ledger_script, ledger_json) = (_resolve_cfg_path('ledger_script', env), _resolve_cfg_path('ledger_json', env))
    if os.path.isfile(ledger_script) and os.path.isfile(ledger_json):
        (rc_l, out_l, err_l) = run_cmd([sys.executable, ledger_script, 'render'], timeout=15, env=env)
        if rc_l != 0:
            summary['warnings'].append(f'improvement_ledger_render_failed: rc={rc_l}: {(err_l or out_l).strip()[:200]}')
    (orca_bin, subject) = (get_orca_bin(env), f'{date_str} 每日复盘事实征集 [Stage1]'); sidecar = read_status_sidecar(date_str, archive_dir); sent_handoffs = sidecar.get('sentHandoffs') if isinstance(sidecar.get('sentHandoffs'), dict) else {}
    for bot in TARGET_BOTS:
        (rpath, prev_mid) = (reply_path_for(date_str, bot), sent_handoffs.get(bot) if isinstance(sent_handoffs, dict) else '')
        if isinstance(prev_mid, str) and prev_mid.strip():
            summary['sends'].append({'bot': bot, 'to': f'bot:{bot}', 'ok': True, 'deduped': True, 'messageId': prev_mid, 'detail': f'deduped marker messageId={prev_mid}', 'replyPath': rpath}); summary['sendCount'] += 1; continue
        meta: dict[str, Any] = {}; (ok, detail) = send_handoff(orca_bin, f'bot:{bot}', subject, build_handoff_body(bot, date_str, facts_path, rpath, report_ok=report_ok, report_error=report_error), new_chat=True, env=env, meta=meta)
        summary['sends'].append({'bot': bot, 'to': f'bot:{bot}', 'ok': ok, 'deduped': False, 'messageId': meta.get('messageId', ''), 'detail': detail, 'attempts': meta.get('attempts', []), 'replyPath': rpath})
        if ok:
            summary['sendCount'] += 1
            if meta.get('messageId'):
                sent_handoffs[bot] = meta['messageId']
                try:
                    write_status_sidecar(date_str, {'sentHandoffs': sent_handoffs}, archive_dir)
                except Exception as exc:
                    summary['warnings'].append(f'sent_marker_write_failed[{bot}]: {exc}')
        else:
            summary['ok'] = False; summary['errors'].append(f'handoff_failed[{bot}]: {detail}')
    if summary['sendCount'] != len(TARGET_BOTS) or not report_ok:
        summary['ok'] = False
    return summary

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__); mode_group = parser.add_mutually_exclusive_group(); mode_group.add_argument('--dry-run', action='store_true', help='Read-only preview (default)'); mode_group.add_argument('--live', action='store_true', help='Generate facts and send handoffs'); parser.add_argument('--draft', action='store_true', help='Emit full/brief skeleton drafts (0 Token)')
    parser.add_argument('--publish', nargs='?', const='', default=None, metavar='DRAFT_PATH', help='Run six publish gates'); parser.add_argument('--brief', default=None); parser.add_argument('--full', default=None); parser.add_argument('--draft-dir', default=None); parser.add_argument('--date', default=None, help='YYYY-MM-DD (default: yesterday Asia/Shanghai)'); parser.add_argument('--force-refresh', action='store_true', help='Ignore same-day Stage1 artifacts and re-run collection')
    parser.add_argument('--log-file', default=DEFAULT_LOG_FILE); parser.add_argument('--lock-file', default=DEFAULT_LOCK_FILE); parser.add_argument('--publish-lock-file', default=None, help='Stage2 publish lock (default derived from --lock-file)'); parser.add_argument('--json', action='store_true'); args = parser.parse_args()
    if args.draft and args.publish is not None:
        sys.stderr.write('--draft and --publish are mutually exclusive\n'); return 2
    if args.live and (args.draft or args.publish is not None):
        sys.stderr.write('--live cannot be combined with --draft/--publish\n'); return 2
    if args.date and (not DATE_RE.match(args.date)):
        sys.stderr.write(f'invalid --date: {args.date!r}\n'); return 2
    env = build_cron_env(strip_session_id=True); is_publish = args.publish is not None; lock_fp = None
    if not args.draft:
        lock_path = (args.publish_lock_file or ((args.lock_file + '.publish') if args.lock_file != DEFAULT_LOCK_FILE else DEFAULT_PUBLISH_LOCK_FILE)) if is_publish else args.lock_file
        os.makedirs(os.path.dirname(lock_path) or '/tmp', exist_ok=True); lock_fp = open(lock_path, 'a+', encoding='utf-8')
        try: fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock_fp.close(); lock_fp = None
            if is_publish:
                ts = dt.datetime.now(tz=CST).strftime('%Y-%m-%d %H:%M:%S'); summary = {'timestamp': ts, 'mode': 'publish', 'date': args.date or '', 'ok': False, 'exitCode': 3, 'status': 'lock_busy', 'retryable': True, 'errors': [f'publish_lock_busy: another instance holds {lock_path}'], 'sends': [], 'sendCount': 0, 'published': False, 'gates': []}
                sys.stdout.write(json.dumps(summary, ensure_ascii=False, indent=2) + '\n' if args.json else format_log_entry(summary)); _tel('publish_lock_busy', 3); return 3
            msg = f"[{dt.datetime.now(tz=CST).strftime('%Y-%m-%d %H:%M:%S')}] [cron_daily_stage1] skipped: another instance holds {lock_path}\n"; sys.stdout.write(msg)
            if args.live: write_log_if_needed(msg, args.log_file)
            _tel('skip', 0); return 0
    try:
        now_cst = dt.datetime.now(tz=CST)
        try:
            if args.draft:
                summary = execute_draft(env=env, date_str=args.date, now_cst=now_cst, draft_dir=args.draft_dir or DRAFT_DIR, archive_dir=ARCHIVE_DIR, force_refresh=bool(args.force_refresh)); code = 0 if summary.get('drafted') else 1
            elif args.publish is not None:
                ddir = args.draft_dir or DRAFT_DIR
                try:
                    date_for_paths = resolve_target_date(args.date, now_cst)
                except ValueError as exc:
                    summary = {'timestamp': now_cst.strftime('%Y-%m-%d %H:%M:%S'), 'mode': 'publish', 'date': args.date or '', 'ok': False, 'exitCode': 2, 'status': 'invalid_date', 'errors': [str(exc)], 'sends': [], 'sendCount': 0, 'published': False, 'gates': []}; code = 2
                else:
                    try:
                        (bp, fp) = _resolve_publish_paths(args.brief, args.full, args.publish, date_for_paths, ddir)
                    except ValueError as exc:
                        summary = {'timestamp': now_cst.strftime('%Y-%m-%d %H:%M:%S'), 'mode': 'publish', 'date': date_for_paths, 'ok': False, 'exitCode': 2, 'status': 'invalid_path', 'errors': [str(exc)], 'sends': [], 'sendCount': 0, 'published': False, 'gates': []}; code = 2
                    else:
                        summary = execute_publish(brief_path=bp, full_path=fp, date_str=args.date, env=env, dry_run=bool(args.dry_run), now_cst=now_cst, archive_dir=ARCHIVE_DIR); code = int(summary.get('exitCode', 0 if summary.get('ok') else 1))
            else:
                summary = execute_stage1(live=bool(args.live), env=env, date_str=args.date, now_cst=now_cst); code = 0 if summary['ok'] else 1
        except Exception as exc:
            mode = 'draft' if args.draft else 'publish' if args.publish is not None else 'live' if args.live else 'dry-run'; msg = f"[{dt.datetime.now(tz=CST).strftime('%Y-%m-%d %H:%M:%S')}] [cron_daily_stage1] mode={mode} ok=False fatal: {exc}\n"; sys.stdout.write(msg)
            if args.live:
                write_log_if_needed(msg, args.log_file)
            _tel('error', 1); return 1
        log_text = format_log_entry(summary); sys.stdout.write(json.dumps(summary, ensure_ascii=False, indent=2) + '\n' if args.json else log_text)
        if args.live:
            write_log_if_needed(log_text, args.log_file)
        _tel('dry_run' if not args.live and (not args.draft) and (args.publish is None) else 'draft' if args.draft else 'publish' if args.publish is not None else 'ok' if summary.get('ok') else 'error', code); return code
    finally:
        if lock_fp is not None:
            with contextlib.suppress(OSError): fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
            lock_fp.close()
if __name__ == '__main__':
    sys.exit(main())
