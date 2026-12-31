"""Lightweight isolated tests for the Windows-boot offline prune wrapper and snapshot export.

All tests run on temporary data directories. The real host is only exercised via this
suite's synthetic temp sandbox; the process gate uses a real pgrep with a harmless
spawned process. Downstream gate tests inject a no-match pgrep probe in PATH because
the development host's Orca client processes carry orcad-remote paths in argv; the
wrapper's production process pattern is exercised separately with the real pgrep.
"""
import fcntl
import hashlib
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

OPS_DIR = Path(__file__).resolve().parents[1]
WRAPPER = OPS_DIR / "win_boot_prune_session_db.sh"
CORE = OPS_DIR / "offline_prune_session_db.py"
PROCESS_PATTERN = r"orcad|orcad-server\.js|daemon-entry\.js|journal-sql-(worker|reader)-entry\.js"

os.environ["ORCA_LOCAL_PROFILE"] = "/nonexistent/orca-local-profile.json"
_spec_cleanup = importlib.util.spec_from_file_location("cron_cleanup_chats_under_test", OPS_DIR / "cron_cleanup_chats.py")
cleanup_mod = importlib.util.module_from_spec(_spec_cleanup)
_spec_cleanup.loader.exec_module(cleanup_mod)
_spec_core = importlib.util.spec_from_file_location("offline_prune_core_under_test", CORE)
core_mod = importlib.util.module_from_spec(_spec_core)
_spec_core.loader.exec_module(core_mod)

VC_COLS = {
    "journal_items": "item_id TEXT, payload_json TEXT, original_stop_note_json TEXT, wire_json TEXT, wire_blob BLOB, detail_json TEXT, outline_source_json TEXT, output_blob BLOB, item_owner_json TEXT",
    "journal_outline_cache": "outline_json TEXT",
    "journal_item_subagent_names": "subagent_id TEXT, item_id TEXT",
    "journal_item_tombstones": "item_id TEXT",
    "journal_removed_turns": "turn_id TEXT",
    "journal_item_aliases": "provider_item_id TEXT, echo_json TEXT",
    "journal_submission_attempts": "message_id TEXT, attempt_sequence INTEGER, attempt_index INTEGER, payload_json TEXT",
    "journal_send_receipts": "message_id TEXT, payload_json TEXT",
    "journal_settlements": "settlement_id TEXT",
    "journal_input_end_observations": "source_item_key TEXT, observation_json TEXT",
    "journal_queue_cards": "message_id TEXT, payload_json TEXT, item_owner_json TEXT",
    "journal_queue_clear_members": "message_id TEXT",
    "journal_edit_leases": "owner_id TEXT, caller_key TEXT, edit_id TEXT",
    "journal_provider_activity": "fence TEXT",
    "journal_events": "sequence TEXT, changes_json TEXT",
}
SIMPLE_TABLES = (
    "journal_rewind_checkpoints journal_connector_replies agent_session_tabs agent_session_background "
    "agent_session_attachment_claims agent_session_command_receipts journal_text_tail "
    "journal_delivered_prompts journal_ended_turn_rows journal_ended_turn_counts journal_prompt_backfill"
).split()
VC_TABLES = list(VC_COLS)


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def valid_chats(old_ms):
    return [
        {"id": "home-chat", "home": True, "lastActivityAt": old_ms},
        {"id": "cand-session", "closed": True, "lastActivityAt": old_ms},
    ]


def write_valid_snapshot(path, old_ms, chats=None, bots=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"ok": True, "result": {"bots": bots or ["bot-a"], "chats": chats if chats is not None else valid_chats(old_ms)}}
    path.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
    return payload


def build_isolated_state(orca_root, old_ms, include_candidate=True):
    orca_root = Path(orca_root)
    orca_root.mkdir(parents=True, exist_ok=True)
    state = orca_root / "state"
    state.mkdir(exist_ok=True)
    (orca_root / "backups").mkdir(exist_ok=True)
    record = json.dumps({
        "createdAt": old_ms,
        "lastTurn": {"at": old_ms, "state": "completed"},
        "location": {"workspaceKind": "local"},
        "conversationName": "closed-sub",
    })
    domain = sqlite3.connect(orca_root / "agent-session-domain.db")
    for table, cols in VC_COLS.items():
        domain.execute(f'CREATE TABLE "{table}" (session_id TEXT, epoch INTEGER, {cols})')
    for table in SIMPLE_TABLES:
        domain.execute(f'CREATE TABLE "{table}" (session_id TEXT)')
    domain.execute("CREATE TABLE journal_chat_state (session_id TEXT, last_activity_at INTEGER)")
    domain.execute("CREATE TABLE agent_session_records (session_id TEXT PRIMARY KEY, record_json TEXT)")
    sessions = [("home-chat", "home")] + ([("cand-session", "closed-sub")] if include_candidate else [])
    for sid, name in sessions:
        rec = record.replace("closed-sub", name)
        domain.execute("INSERT INTO agent_session_records VALUES (?, ?)", (sid, rec))
        domain.execute("INSERT INTO journal_chat_state VALUES (?, ?)", (sid, old_ms))
    if include_candidate:
        domain.execute(
            'INSERT INTO journal_items (session_id, epoch, item_id, payload_json) VALUES (?, ?, ?, ?)',
            ("cand-session", 1, "item-1", "x" * 2048),
        )
    domain.commit()
    domain.close()
    orch = sqlite3.connect(orca_root / "orchestration.db")
    orch.execute("CREATE TABLE dispatch_contexts (id TEXT, assignee_orca_session_id TEXT, creator_orca_session_id TEXT, status TEXT)")
    orch.execute("CREATE TABLE worker_terminal_resources (owner_dispatch_id TEXT, ownership_state TEXT, release_state TEXT)")
    orch.commit()
    orch.close()
    items = sqlite3.connect(orca_root / "bot-items.sqlite")
    items.execute("CREATE TABLE items (uid TEXT, title TEXT, description TEXT, chat_id TEXT, status TEXT)")
    items.execute("CREATE TABLE item_links (item_uid TEXT, kind TEXT, ref TEXT)")
    items.execute("CREATE TABLE item_events (item_uid TEXT, data TEXT, actor TEXT)")
    items.commit()
    items.close()
    chats = valid_chats(old_ms) if include_candidate else [{"id": "home-chat", "home": True, "lastActivityAt": old_ms}]
    write_valid_snapshot(state / "bot-chats-snapshot.json", old_ms, chats=chats)


class Sandbox:
    def __init__(self, root, old_ms):
        self.root = Path(root)
        self.home = self.root / "home"
        self.home.mkdir()
        self.orca = self.root / "orca"
        self.orca.mkdir()
        self.state = self.orca / "state"
        self.state.mkdir()
        self.backups = self.orca / "backups"
        self.backups.mkdir()
        self.db = self.orca / "agent-session-domain.db"
        self.snapshot = self.state / "bot-chats-snapshot.json"
        self.log = self.state / "win-boot-prune.log"
        self.lock = self.state / "win-boot-prune.lock"
        self.old_ms = old_ms

    def env(self, min_bytes="1", pgrep_rc=1, core=None, extra=None):
        env = os.environ.copy()
        for key in ("ORCA_ROOT", "ORCA_BOT_CHATS_SNAPSHOT", "ORCA_PRUNE_LOG_FILE", "ORCA_PRUNE_LOCK_FILE",
                    "ORCA_PRUNE_CORE", "ORCA_PRUNE_MIN_BYTES", "ORCA_PRUNE_SNAPSHOT_MAX_AGE_SECONDS"):
            env.pop(key, None)
        env["HOME"] = str(self.home)
        env["ORCA_ROOT"] = str(self.orca)
        if min_bytes is not None:
            env["ORCA_PRUNE_MIN_BYTES"] = str(min_bytes)
        if core is not None:
            env["ORCA_PRUNE_CORE"] = str(core)
        if pgrep_rc is not None:
            bindir = self.root / f"bin-pgrep-{pgrep_rc}"
            bindir.mkdir(exist_ok=True)
            pgrep = bindir / "pgrep"
            pgrep.write_text(f"#!/usr/bin/env bash\nexit {pgrep_rc}\n", encoding="utf-8")
            pgrep.chmod(0o755)
            env["PATH"] = f"{bindir}:{env.get('PATH', '')}"
        if extra:
            env.update({k: str(v) for k, v in extra.items()})
        return env

    def run(self, env, *args, timeout=90):
        return subprocess.run(["bash", str(WRAPPER), *args], env=env, capture_output=True, text=True, timeout=timeout)

    def log_text(self):
        return self.log.read_text(encoding="utf-8") if self.log.exists() else ""

    def backup_names(self):
        return sorted(p.name for p in self.backups.iterdir() if p.is_dir())


def make_minimal_bin(root):
    bindir = Path(root) / "minbin"
    bindir.mkdir(parents=True, exist_ok=True)
    for tool in ("bash", "dirname", "mkdir", "date", "flock", "stat", "mktemp", "tr", "cut", "rm", "python3"):
        src = shutil.which(tool, path="/usr/bin:/bin") or shutil.which(tool)
        if not src:
            raise RuntimeError("required test tool missing: " + tool)
        (bindir / tool).symlink_to(os.path.realpath(src))
    return bindir


class SnapshotExportTests(unittest.TestCase):
    def test_collect_all_bot_chats_strict_contract_and_atomic_export(self):
        calls = []

        def runner(cmd, timeout=30, env=None):
            calls.append(cmd)
            if cmd[1:4] == ["bot", "list", "--json"]:
                return 0, json.dumps({"ok": True, "result": {"bots": [{"name": "bot-a"}, {"name": "bot-b"}]}}), ""
            if cmd[1:4] == ["bot", "chats", "--all"]:
                name = cmd[cmd.index("--bot") + 1]
                chats = {"bot-a": [{"id": "home-a", "home": True}, {"id": "closed-a", "closed": True}],
                         "bot-b": [{"id": "home-b", "home": True}, {"id": "closed-a", "closed": True}]}[name]
                return 0, json.dumps({"ok": True, "result": {"chats": chats}}), ""
            return 1, "", "unexpected command"

        result = cleanup_mod.collect_all_bot_chats("orca", {}, runner)
        self.assertEqual(calls, [
            ["orca", "bot", "list", "--json"],
            ["orca", "bot", "chats", "--all", "--bot", "bot-a", "--json"],
            ["orca", "bot", "chats", "--all", "--bot", "bot-b", "--json"],
        ])
        self.assertEqual(result["bots"], ["bot-a", "bot-b"])
        self.assertEqual([c["id"] for c in result["chats"]], ["home-a", "closed-a", "home-b"])
        self.assertEqual(result["home_ids"], {"home-a", "home-b"})
        self.assertEqual(result["closed_ids"], {"closed-a"})

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state" / "bot-chats-snapshot.json"
            info = cleanup_mod.write_bot_chats_snapshot(str(path), result["bots"], result["chats"])
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(payload, {"ok": True, "result": {"bots": ["bot-a", "bot-b"], "chats": result["chats"]}})
            self.assertEqual(info["homeChats"], 2)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(core_mod.load_chats_file(str(path)), result["chats"])
            self.assertEqual([p.name for p in path.parent.iterdir()], ["bot-chats-snapshot.json"])

    def test_collect_failure_keeps_previous_snapshot(self):
        def failing_runner(cmd, timeout=30, env=None):
            if cmd[1:4] == ["bot", "list", "--json"]:
                return 0, json.dumps({"ok": True, "result": {"bots": [{"name": "bot-a"}, {"name": "bot-b"}]}}), ""
            if cmd[cmd.index("--bot") + 1] == "bot-a":
                return 0, json.dumps({"ok": True, "result": {"chats": [{"id": "home-a", "home": True}]}}), ""
            return 1, "", "boom"

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bot-chats-snapshot.json"
            write_valid_snapshot(path, int(time.time() * 1000))
            before = sha256(path)
            summary = {}
            try:
                chats_all = cleanup_mod.collect_all_bot_chats("orca", {}, failing_runner)
            except RuntimeError:
                chats_all = None
            cleanup_mod.export_bot_chats_snapshot_once(live=True, bot_chats_all=chats_all, bot_chats_err="bot_chats_all: boom", summary=summary)
            self.assertFalse(summary["botChatsSnapshot"]["ok"])
            self.assertTrue(any("skipped" in w for w in summary["warnings"]))
            self.assertEqual(sha256(path), before)

    def test_bad_data_and_write_failure_preserve_previous_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bot-chats-snapshot.json"
            write_valid_snapshot(path, int(time.time() * 1000))
            before = sha256(path)
            cases = [
                ([], [{"id": "h", "home": True}]),
                (["bot-a"], []),
                (["bot-a"], [{"id": "x", "closed": True}]),
                (["bot-a"], [{"id": "", "home": True}]),
                (["bot-a"], "not-a-list"),
                ([], [{"id": "h", "home": True}]),
            ]
            for bots, chats in cases:
                with self.subTest(bots=bots, chats=type(chats).__name__):
                    with self.assertRaises(ValueError):
                        cleanup_mod.write_bot_chats_snapshot(str(path), bots, chats)
                    self.assertEqual(sha256(path), before)
                    self.assertEqual([p.name for p in path.parent.iterdir()], ["bot-chats-snapshot.json"])
            with mock.patch.object(cleanup_mod.os, "replace", side_effect=OSError("replace failed")):
                with self.assertRaises(OSError):
                    cleanup_mod.write_bot_chats_snapshot(str(path), ["bot-a"], [{"id": "h", "home": True}])
            self.assertEqual(sha256(path), before)
            self.assertEqual([p.name for p in path.parent.iterdir()], ["bot-chats-snapshot.json"])

    def test_live_only_hook_and_bad_payload_keeps_previous(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bot-chats-snapshot.json"
            old_ms = int(time.time() * 1000)
            write_valid_snapshot(path, old_ms)
            before = sha256(path)
            with mock.patch.dict(os.environ, {"ORCA_BOT_CHATS_SNAPSHOT": str(path)}):
                summary = {}
                cleanup_mod.export_bot_chats_snapshot_once(live=False, bot_chats_all={"bots": ["b"], "chats": [{"id": "h", "home": True}]}, bot_chats_err="", summary=summary)
                self.assertEqual(summary, {})
                self.assertEqual(sha256(path), before)
                bad_summary = {}
                cleanup_mod.export_bot_chats_snapshot_once(live=True, bot_chats_all={"bots": ["b"], "chats": []}, bot_chats_err="", summary=bad_summary)
                self.assertFalse(bad_summary["botChatsSnapshot"]["ok"])
                self.assertEqual(sha256(path), before)
                ok_summary = {}
                cleanup_mod.export_bot_chats_snapshot_once(
                    live=True,
                    bot_chats_all={"bots": ["b"], "chats": [{"id": "h", "home": True}]},
                    bot_chats_err="",
                    summary=ok_summary,
                )
                self.assertTrue(ok_summary["botChatsSnapshot"]["ok"])
                self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["result"]["bots"], ["b"])


class WrapperGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old_ms = int(time.time() * 1000) - 5 * 86400000
        self.sb = Sandbox(self.tmp.name, self.old_ms)

    def test_low_db_threshold_skips_harmlessly(self):
        self.sb.db.write_bytes(b"x" * 1024)
        write_valid_snapshot(self.sb.snapshot, self.old_ms)
        proc = self.sb.run(self.sb.env(min_bytes=None, pgrep_rc=1), "--dry-run")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("db_too_small: bytes=1024 min=2147483648", self.sb.log_text())
        self.assertEqual(self.sb.backup_names(), [])

    def test_snapshot_gate_cases_skip_harmlessly(self):
        self.sb.db.write_bytes(b"x")
        for name in ("orchestration.db", "bot-items.sqlite"):
            (self.sb.orca / name).write_bytes(b"")
        cases = [
            ("missing", lambda: self.sb.snapshot.unlink(missing_ok=True), "snapshot_missing"),
            ("stale", lambda: (write_valid_snapshot(self.sb.snapshot, self.old_ms), os.utime(self.sb.snapshot, (time.time() - 49 * 3600, time.time() - 49 * 3600))), "snapshot_stale"),
            ("bad_json", lambda: self.sb.snapshot.write_text("{broken", encoding="utf-8"), "bot_chats_unreadable"),
            ("empty", lambda: self.sb.snapshot.write_text(json.dumps({"ok": True, "result": {"bots": ["b"], "chats": []}}), encoding="utf-8"), "bot_chats_empty"),
            ("no_home", lambda: self.sb.snapshot.write_text(json.dumps({"ok": True, "result": {"bots": ["b"], "chats": [{"id": "x", "closed": True}]}}), encoding="utf-8"), "bot_chats_no_home"),
        ]
        for name, prep, expected in cases:
            with self.subTest(case=name):
                if self.sb.log.exists():
                    self.sb.log.unlink()
                prep()
                proc = self.sb.run(self.sb.env(min_bytes="1", pgrep_rc=1), "--dry-run")
                self.assertEqual(proc.returncode, 0)
                log = self.sb.log_text()
                if expected != "snapshot_missing":
                    self.assertIn("snapshot_gate_failed", log)
                self.assertIn(expected, log)
                self.assertEqual(self.sb.backup_names(), [])

    def test_real_pgrep_running_process_skips_harmlessly(self):
        self.sb.db.write_bytes(b"x" * 8)
        write_valid_snapshot(self.sb.snapshot, self.old_ms)
        dummy = subprocess.Popen(["bash", "-c", "exec -a orcad-server.js sleep 30"])
        self.addCleanup(lambda: (dummy.poll() is None and dummy.kill()) or dummy.wait())
        deadline = time.time() + 2.0
        while time.time() < deadline:
            out = subprocess.run(["pgrep", "-af", "--", PROCESS_PATTERN], capture_output=True, text=True)
            if str(dummy.pid) in out.stdout:
                break
            time.sleep(0.02)
        proc = self.sb.run(self.sb.env(min_bytes="1", pgrep_rc=None), "--dry-run")
        self.assertEqual(proc.returncode, 0)
        log = self.sb.log_text()
        self.assertIn("orcad_running:", log)
        self.assertEqual(self.sb.backup_names(), [])
        self.assertFalse((self.sb.state / "win-boot-prune.log").read_text().count("dry_run_ok"))

    def test_process_check_failure_is_not_treated_as_free(self):
        self.sb.db.write_bytes(b"x" * 8)
        write_valid_snapshot(self.sb.snapshot, self.old_ms)
        proc = self.sb.run(self.sb.env(min_bytes="1", pgrep_rc=2), "--dry-run")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("process_check_failed: rc=2", self.sb.log_text())
        self.assertEqual(self.sb.backup_names(), [])

    def test_flock_reentry_skips_harmlessly(self):
        self.sb.db.write_bytes(b"x" * 8)
        write_valid_snapshot(self.sb.snapshot, self.old_ms)
        with open(self.sb.lock, "a+", encoding="utf-8") as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            proc = self.sb.run(self.sb.env(min_bytes="1", pgrep_rc=1), "--dry-run")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("locked:", self.sb.log_text())
        self.assertEqual(self.sb.backup_names(), [])


class WrapperCoreContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old_ms = int(time.time() * 1000) - 5 * 86400000
        self.sb = Sandbox(self.tmp.name, self.old_ms)
        build_isolated_state(self.sb.orca, self.old_ms)
        self.sb.db = self.sb.orca / "agent-session-domain.db"

    def test_dry_run_passthrough_no_writes_no_backup(self):
        before_db = sha256(self.sb.db)
        before_snapshot = sha256(self.sb.snapshot)
        proc = self.sb.run(self.sb.env(min_bytes="1", pgrep_rc=1), "--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        log = self.sb.log_text()
        self.assertIn("dry_run_ok", log)
        self.assertIn("mode=dry-run", log)
        self.assertEqual(sha256(self.sb.db), before_db)
        self.assertEqual(sha256(self.sb.snapshot), before_snapshot)
        self.assertEqual(self.sb.backup_names(), [])
        self.assertFalse((self.sb.orca / "agent-session-domain.db-wal").exists())

    def test_live_execute_retains_latest_two_backups_and_protects_current(self):
        names = ["session-db-20260101-000001", "session-db-20260101-000002", "session-db-20260101-000003"]
        now = time.time()
        for idx, name in enumerate(names):
            d = self.sb.backups / name
            d.mkdir()
            (d / "marker").write_text(name, encoding="utf-8")
            os.utime(d, (now - 300 + idx * 50, now - 300 + idx * 50))
        proc = self.sb.run(self.sb.env(min_bytes="1", pgrep_rc=1))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        log = self.sb.log_text()
        self.assertIn("execute_ok", log)
        self.assertIn("integrity_ok", log)
        self.assertIn("backup_cleanup", log)
        remaining = self.sb.backup_names()
        self.assertEqual(len(remaining), 2, remaining)
        new_backups = [n for n in remaining if n not in names]
        self.assertEqual(len(new_backups), 1, remaining)
        self.assertIn(names[-1], remaining)
        self.assertNotIn(names[0], remaining)
        self.assertNotIn(names[1], remaining)
        new_backup = self.sb.backups / new_backups[0]
        self.assertTrue((new_backup / "agent-session-domain.db").is_file())
        conn = sqlite3.connect(self.sb.db)
        try:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(conn.execute("SELECT count(*) FROM agent_session_records WHERE session_id='cand-session'").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM agent_session_records WHERE session_id='home-chat'").fetchone()[0], 1)
        finally:
            conn.close()

    def _stub_core(self, payload, exit_code=0, preflight_payload=None, preflight_exit=0):
        if preflight_payload is None:
            preflight_payload = {"ok": True, "mode": "dry-run", "candidates": [{"sessionId": "stub-candidate"}],
                                 "summary": {"totalSessions": 1},
                                 "hardChecks": {"home_chat_hits": 0, "open_subchat_hits": 0, "active_item_hits": 0, "manual_other_hits": 0}}
        path = self.sb.root / "stub_core.py"
        path.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "if '--dry-run' in sys.argv[1:]:\n"
            "    payload, rc = " + repr(preflight_payload) + ", " + str(preflight_exit) + "\n"
            "else:\n"
            "    payload, rc = " + repr(payload) + ", " + str(exit_code) + "\n"
            "args_file = os.environ.get('STUB_ARGS_FILE')\n"
            "if args_file:\n"
            "    with open(args_file, 'w', encoding='utf-8') as fh:\n"
            "        fh.write(' '.join(sys.argv[1:]) + '\\n')\n"
            "print(json.dumps(payload))\n"
            "sys.exit(rc)\n",
            encoding="utf-8",
        )
        path.chmod(0o755)
        return path

    def test_execute_failure_does_not_clean_backups(self):
        names = ["session-db-20260101-000001", "session-db-20260101-000002", "session-db-20260101-000003"]
        for idx, name in enumerate(names):
            d = self.sb.backups / name
            d.mkdir()
            os.utime(d, (time.time() - 100 + idx, time.time() - 100 + idx))
        args_file = self.sb.root / "stub_args.txt"
        stub = self._stub_core({"ok": False, "errors": [{"code": "stub_failure", "message": "forced"}]}, exit_code=2)
        env = self.sb.env(min_bytes="1", pgrep_rc=1, core=stub, extra={"STUB_ARGS_FILE": args_file})
        proc = self.sb.run(env)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("execute_failed rc=2", self.sb.log_text())
        self.assertEqual(self.sb.backup_names(), names)
        args = args_file.read_text(encoding="utf-8").split()
        self.assertIn("--execute", args)
        self.assertIn("--confirm-orcad-stopped", args)
        self.assertEqual(args[args.index("--days") + 1], "3")
        self.assertEqual(args[args.index("--bot-chats-json") + 1], str(self.sb.snapshot))
        self.assertIn("--json", args)
        self.assertNotIn("--dry-run", args)
        backup_arg = args[args.index("--backup-dir") + 1]
        self.assertTrue(backup_arg.startswith(str(self.sb.backups / "session-db-")))
        space_stub = self._stub_core({"ok": False, "errors": [{"code": "insufficient_space", "message": "forced"}]}, exit_code=2)
        self.sb.log.unlink(missing_ok=True)
        proc = self.sb.run(self.sb.env(min_bytes="1", pgrep_rc=1, core=space_stub))
        self.assertEqual(proc.returncode, 0)
        log = self.sb.log_text()
        self.assertIn("core_precheck_failed", log)
        self.assertIn("insufficient_space", log)
        self.assertEqual(self.sb.backup_names(), names)

    def test_integrity_not_ok_does_not_clean_backups(self):
        names = ["session-db-20260101-000001", "session-db-20260101-000002", "session-db-20260101-000003"]
        for idx, name in enumerate(names):
            d = self.sb.backups / name
            d.mkdir()
            os.utime(d, (time.time() - 100 + idx, time.time() - 100 + idx))
        stub = self._stub_core({"ok": True, "execute": {"integrityCheckAfterVacuum": "corrupt", "backupDir": "/tmp/unused"}})
        env = self.sb.env(min_bytes="1", pgrep_rc=1, core=stub)
        proc = self.sb.run(env)
        self.assertEqual(proc.returncode, 1)
        log = self.sb.log_text()
        self.assertIn("execute_result_rejected", log)
        self.assertIn("integrity_not_ok=corrupt", log)
        self.assertEqual(self.sb.backup_names(), names)

    def test_preflight_analysis_failure_and_invalid_data_fail_closed(self):
        names = ["session-db-20260101-000001", "session-db-20260101-000002", "session-db-20260101-000003"]
        for idx, name in enumerate(names):
            d = self.sb.backups / name
            d.mkdir()
            (d / "marker").write_text(name, encoding="utf-8")
            os.utime(d, (time.time() - 100 + idx, time.time() - 100 + idx))
        cases = [
            ("analysis_failed", {"ok": False, "errors": [{"code": "stub_analysis_failure", "message": "forced"}]}, 2, 2),
            ("analysis_invalid", {"ok": True, "mode": "dry-run", "candidates": [], "summary": {"totalSessions": 1}, "hardChecks": {}}, 0, 1),
        ]
        for label, payload, exit_code, expected_rc in cases:
            with self.subTest(case=label):
                args_file = self.sb.root / f"preflight_args_{label}.txt"
                stub = self._stub_core({"ok": True}, preflight_payload=payload, preflight_exit=exit_code)
                env = self.sb.env(min_bytes="1", pgrep_rc=1, core=stub, extra={"STUB_ARGS_FILE": args_file})
                proc = self.sb.run(env)
                self.assertEqual(proc.returncode, expected_rc, proc.stdout + proc.stderr)
                log = self.sb.log_text()
                self.assertIn(label, log)
                self.assertIn("execute_result_rejected", log)
                args = args_file.read_text(encoding="utf-8").split()
                self.assertIn("--dry-run", args)
                self.assertNotIn("--execute", args)
                self.assertNotIn("--backup-dir", args)
                self.assertEqual(self.sb.backup_names(), names)
                for name in names:
                    self.assertEqual((self.sb.backups / name / "marker").read_text(encoding="utf-8"), name)

    def test_zero_candidate_live_no_backup_and_keeps_all_old_backups(self):
        root = Path(self.tmp.name) / "zero"
        root.mkdir()
        sb = Sandbox(root, self.old_ms)
        build_isolated_state(sb.orca, self.old_ms, include_candidate=False)
        names = ["session-db-20260101-000001", "session-db-20260101-000002", "session-db-20260101-000003"]
        for idx, name in enumerate(names):
            d = sb.backups / name
            d.mkdir()
            (d / "marker").write_text(name, encoding="utf-8")
            os.utime(d, (time.time() - 100 + idx, time.time() - 100 + idx))
        before_db = sha256(sb.db)
        before_snapshot = sha256(sb.snapshot)
        proc = sb.run(sb.env(min_bytes="1", pgrep_rc=1))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        log = sb.log_text()
        self.assertIn("no_candidates", log)
        self.assertIn("no backup created", log)
        self.assertNotIn("execute_ok", log)
        self.assertEqual(sb.backup_names(), names)
        for name in names:
            self.assertEqual((sb.backups / name / "marker").read_text(encoding="utf-8"), name)
        self.assertEqual(sha256(sb.db), before_db)
        self.assertEqual(sha256(sb.snapshot), before_snapshot)
        self.assertFalse((sb.orca / "agent-session-domain.db-wal").exists())
        self.assertFalse((sb.orca / "agent-session-domain.db-shm").exists())

    def test_nonlogin_minimal_path_finds_user_node_and_preserves_order(self):
        real_node = shutil.which("node") or str(Path.home() / ".local/lib/node/bin/node")
        if not Path(real_node).is_file():
            raise AssertionError("real node executable not found for minimal PATH regression")
        real_node = str(Path(real_node).resolve())
        for idx, rel in enumerate((".local/bin/node", ".local/lib/node/bin/node")):
            with self.subTest(node_dir=rel):
                root = Path(self.tmp.name) / f"f1-user-{idx}"
                root.mkdir()
                sb = Sandbox(root, self.old_ms)
                build_isolated_state(sb.orca, self.old_ms)
                node_link = sb.home / rel
                node_link.parent.mkdir(parents=True)
                node_link.symlink_to(real_node)
                minbin = make_minimal_bin(sb.root)
                env = sb.env(min_bytes="1", pgrep_rc=1)
                stub_bin = env["PATH"].split(":", 1)[0]
                env["PATH"] = f"{minbin}:{stub_bin}"
                self.assertFalse((minbin / "node").exists())
                proc = sb.run(env)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                log = sb.log_text()
                self.assertIn("preflight_ok", log)
                self.assertIn("execute_ok", log)
                conn = sqlite3.connect(sb.db)
                try:
                    self.assertEqual(conn.execute("SELECT count(*) FROM agent_session_records WHERE session_id='cand-session'").fetchone()[0], 0)
                    self.assertEqual(conn.execute("SELECT count(*) FROM agent_session_records WHERE session_id='home-chat'").fetchone()[0], 1)
                finally:
                    conn.close()
        root = Path(self.tmp.name) / "f1-order"
        root.mkdir()
        sb = Sandbox(root, self.old_ms)
        build_isolated_state(sb.orca, self.old_ms)
        node_link = sb.home / ".local/bin/node"
        node_link.parent.mkdir(parents=True)
        node_link.symlink_to(real_node)
        early = sb.root / "early-node-bin"
        early.mkdir()
        marker = sb.root / "early-node-marker.txt"
        shim = early / "node"
        shim.write_text('#!/bin/bash\nprintf "%s\\n" "early" >> "$NODE_SHIM_LOG"\nexec "$NODE_REAL_NODE" "$@"\n', encoding="utf-8")
        shim.chmod(0o755)
        minbin = make_minimal_bin(sb.root)
        env = sb.env(min_bytes="1", pgrep_rc=1, extra={"NODE_SHIM_LOG": marker, "NODE_REAL_NODE": real_node})
        stub_bin = env["PATH"].split(":", 1)[0]
        env["PATH"] = f"{early}:{minbin}:{stub_bin}"
        proc = sb.run(env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("execute_ok", sb.log_text())
        self.assertTrue(marker.exists(), "caller PATH node shim must win over appended user dirs")
        self.assertIn("early", marker.read_text(encoding="utf-8"))
        root = Path(self.tmp.name) / "f1-missing-node"
        root.mkdir()
        sb = Sandbox(root, self.old_ms)
        build_isolated_state(sb.orca, self.old_ms)
        minbin = make_minimal_bin(sb.root)
        env = sb.env(min_bytes="1", pgrep_rc=1)
        stub_bin = env["PATH"].split(":", 1)[0]
        env["PATH"] = f"{minbin}:{stub_bin}"
        proc = sb.run(env)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        log = sb.log_text()
        self.assertIn("analysis_failed", log)
        self.assertNotIn("SKIP", log)
        self.assertEqual(sb.backup_names(), [])


if __name__ == "__main__":
    unittest.main()
